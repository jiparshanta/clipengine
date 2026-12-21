"""Audio-first scout: find the 15-20 best 60-90 s windows in a long source without calling an LLM.

The scout reads the 16 kHz mono WAV from `ingest` in 10-minute blocks (a 6 h VOD never sits in memory as one
array) and builds per-second signals:

* **energy spikes**: loudness of each second above the speaker's rolling 5-minute median (dB over baseline);
* **laughter / crowd**: YAMNet (v1 `clipengine.signals.audio_events`, needs `models/yamnet.tflite`); without
  the model this signal is zero and the scout says so in the log;
* **speaker switches**: a cheap change detector, not diarization: a peak in the MFCC timbre distance between
  consecutive 1 s blocks of speech counts as a switch. Rapid back-and-forth = argument / banter;
* **dramatic pauses**: 0.7-3 s of silence after sustained speech, followed by speech that is louder than before;
* **dead air**: seconds inside silences longer than 3 s (penalised);
* optional **chat spikes** (`chat_spikes.py`) add a flat boost to windows that contain one.

Each feature is turned into a percentile rank over all candidate windows, weighted (`SCOUT_W_*` in `.env`)
and summed. Windows snap to speech boundaries and are picked greedily with at most 30 % overlap.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .. import log
from ..config import Settings
from ..schemas import Candidate, CampaignBrief, SourceInfo

SR = 16000
HOP = 1600                  # 100 ms analysis frame
FPS = SR // HOP             # frames per second (10)
BLOCK_S = 600               # read the WAV in 10-minute blocks


@dataclass
class AudioFeatures:
    """Per-second signals on the WAV timeline (second 0 = sample 0 of the WAV)."""
    seconds: int
    db: np.ndarray            # loudest 100 ms frame of each second, dBFS
    excess: np.ndarray        # dB above the rolling speech baseline (>= 0)
    speech: np.ndarray        # fraction of the second that is speech (0..1)
    laugh: np.ndarray         # max(laughter, 0.6 * crowd) probability (0..1)
    switches: np.ndarray      # speaker-switch events starting in this second
    pauses: np.ndarray        # dramatic-pause events ending in this second
    dead: np.ndarray          # 1 if this second is inside a > 3 s silence
    turn_starts: np.ndarray   # start times (s) of speech turns, for snapping windows
    turn_ends: np.ndarray
    has_laugh_model: bool = False

    def save(self, path: Path) -> None:
        np.savez_compressed(path, **{k: v for k, v in self.__dict__.items() if isinstance(v, np.ndarray)},
                            seconds=self.seconds, has_laugh_model=self.has_laugh_model)

    @classmethod
    def load(cls, path: Path) -> "AudioFeatures":
        z = np.load(path)
        d = {k: z[k] for k in z.files}
        d["seconds"] = int(d["seconds"])
        d["has_laugh_model"] = bool(d["has_laugh_model"])
        return cls(**d)


# --------------------------------------------------------------------------- frame analysis
def _vad_fraction(block_i16: np.ndarray, aggressiveness: int = 2) -> np.ndarray:
    """Fraction of 30 ms webrtcvad speech frames inside every 100 ms analysis frame."""
    import webrtcvad
    vad = webrtcvad.Vad(aggressiveness)
    n30 = 480
    m = len(block_i16) // n30
    flags = np.zeros(m, dtype=np.float32)
    buf = block_i16[: m * n30].tobytes()
    for i in range(m):
        try:
            flags[i] = 1.0 if vad.is_speech(buf[i * 960:(i + 1) * 960], SR) else 0.0
        except Exception:  # webrtcvad rejects odd frames at the very end
            flags[i] = 0.0
    nf = len(block_i16) // HOP
    t30 = (np.arange(m) * n30 + n30 / 2) // HOP
    out = np.zeros(nf, dtype=np.float32)
    cnt = np.zeros(nf, dtype=np.float32)
    ok = t30 < nf
    np.add.at(out, t30[ok].astype(int), flags[ok])
    np.add.at(cnt, t30[ok].astype(int), 1.0)
    return np.where(cnt > 0, out / np.maximum(cnt, 1), 0.0)


def _frames(block: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(dBFS per 100 ms frame, speech fraction per frame, 12 MFCCs per frame)."""
    import librosa
    nf = len(block) // HOP
    x = block[: nf * HOP].reshape(nf, HOP)
    rms = np.sqrt(np.mean(x.astype(np.float64) ** 2, axis=1) + 1e-12)
    db = 20 * np.log10(rms + 1e-9)
    i16 = np.clip(block * 32767, -32768, 32767).astype(np.int16)
    sp = _vad_fraction(i16)
    mf = librosa.feature.mfcc(y=block[: nf * HOP].astype(np.float32), sr=SR, n_mfcc=13, n_fft=1024, hop_length=HOP,
                              center=False)
    mf = mf[1:, :].T  # drop c0 (loudness)
    if len(mf) < nf:
        mf = np.vstack([mf, np.zeros((nf - len(mf), mf.shape[1] if mf.size else 12))])
    return db.astype(np.float32), sp[:nf].astype(np.float32), mf[:nf].astype(np.float32)


def _rolling_median(x: np.ndarray, win: int, mask: np.ndarray | None = None) -> np.ndarray:
    """Centered rolling median, ignoring masked-out values (computed every 10 s, then held)."""
    n = len(x)
    out = np.zeros(n, dtype=np.float32)
    step = 10
    for c in range(0, n, step):
        a, b = max(0, c - win // 2), min(n, c + win // 2 + 1)
        seg = x[a:b] if mask is None else x[a:b][mask[a:b]]
        out[c:c + step] = np.median(seg) if len(seg) else (np.median(x[a:b]) if b > a else 0.0)
    return out


def _turns(speech_frames: np.ndarray, min_len_f: int = 4, bridge_f: int = 2) -> list[tuple[int, int]]:
    """Speech turns as (start_frame, end_frame) from per-frame speech fractions; gaps of <= bridge_f frames merge."""
    on = speech_frames >= 0.5
    turns: list[list[int]] = []
    i, n = 0, len(on)
    while i < n:
        if on[i]:
            j = i
            while j < n and on[j]:
                j += 1
            if turns and i - turns[-1][1] <= bridge_f:
                turns[-1][1] = j
            else:
                turns.append([i, j])
            i = j
        else:
            i += 1
    return [(a, b) for a, b in turns if b - a >= min_len_f]


def analyze(wav: str | Path, cache: Path | None = None, *, with_laughter: bool = True) -> AudioFeatures:
    """Compute per-second features for a 16 kHz mono WAV (cached as .npz next to it)."""
    import soundfile as sf
    if cache and cache.exists():
        return AudioFeatures.load(cache)
    info = sf.info(str(wav))
    if info.samplerate != SR or info.channels != 1:
        raise ValueError(f"{wav}: expected 16 kHz mono, got {info.samplerate} Hz x{info.channels}")
    dbs, sps, mfs = [], [], []
    laugh_parts = []
    has_model = False
    if with_laughter:
        from clipengine.util import MODELS
        has_model = (MODELS / "yamnet.tflite").exists()
        if not has_model:
            log.warn("models/yamnet.tflite not found: laughter/crowd signal disabled (see CLIPENGINE.md to download)")
    for block in sf.blocks(str(wav), blocksize=SR * BLOCK_S, dtype="float32", always_2d=False):
        if len(block) < HOP:
            continue
        db, sp, mf = _frames(block)
        dbs.append(db)
        sps.append(sp)
        mfs.append(mf)
        if has_model:
            from clipengine.signals import audio_events
            secs = int(np.ceil(len(block) / SR))
            try:
                ev = audio_events(block, secs, SR)
                laugh_parts.append(np.maximum(ev["laugh"], 0.6 * ev["crowd"]).astype(np.float32))
            except Exception as e:  # mediapipe needs libEGL etc.; the scout still works without laughter
                log.warn(f"laughter model failed ({type(e).__name__}: {e}); laughter signal disabled")
                has_model, laugh_parts = False, []
    if not dbs:
        raise ValueError(f"{wav}: no audio")
    db = np.concatenate(dbs)
    sp = np.concatenate(sps)
    mf = np.concatenate(mfs)
    nfr = len(db)
    S = int(np.ceil(nfr / FPS))

    def per_sec(x: np.ndarray, how: str) -> np.ndarray:
        pad = np.full(S * FPS - len(x), np.nan, dtype=np.float32)
        m = np.concatenate([x, pad]).reshape(S, FPS)
        return (np.nanmax(m, axis=1) if how == "max" else np.nanmean(m, axis=1)).astype(np.float32)

    db_s = per_sec(db, "max")
    sp_s = per_sec(sp, "mean")
    speechy = sp_s >= 0.3
    base = _rolling_median(db_s, 300, speechy)
    excess = np.clip(db_s - base, 0, 30).astype(np.float32)
    excess[~speechy & (excess < 6)] = 0.0  # loud non-speech bursts still count (laughs, bangs); quiet hum doesn't

    # --- speaker switches: timbre change between consecutive 1 s blocks of speech (change detection,
    # not diarization). A peak in the block-to-block MFCC distance on speech seconds counts as a switch.
    tr = _turns(sp)
    switches = np.zeros(S, dtype=np.float32)
    pauses = np.zeros(S, dtype=np.float32)
    dead = np.zeros(S, dtype=np.float32)
    mfz = (mf - mf.mean(axis=0)) / (mf.std(axis=0) + 1e-6)
    w = (sp >= 0.5).astype(np.float32)
    pad = S * FPS - nfr
    wz = np.concatenate([w, np.zeros(pad, np.float32)]).reshape(S, FPS)
    mz = np.concatenate([mfz, np.zeros((pad, mfz.shape[1]), np.float32)]).reshape(S, FPS, -1)
    cnt = wz.sum(axis=1)
    sec_vec = (mz * wz[:, :, None]).sum(axis=1) / np.maximum(cnt, 1)[:, None]
    ok = cnt >= 4  # at least 400 ms of speech in the second
    dist = np.zeros(S, dtype=np.float32)
    for k in range(1, S):
        if ok[k] and ok[k - 1]:
            dist[k] = float(np.linalg.norm(sec_vec[k] - sec_vec[k - 1]))
    valid = dist[dist > 0]
    thr = max(2.0 * float(np.median(valid)), float(np.percentile(valid, 85))) if len(valid) >= 20 else 2.5
    for k in range(1, S - 1):
        if dist[k] > thr and dist[k] >= dist[k - 1] and dist[k] >= dist[k + 1]:
            switches[k] = 1.0
    run_start = tr[0][0] if tr else 0
    for k in range(1, len(tr)):
        (a0, b0), (a1, b1) = tr[k - 1], tr[k]
        gap = (a1 - b0) / FPS
        if gap > 0.6:
            sustained = (b0 - run_start) / FPS
            before = float(np.mean(db[max(run_start, b0 - 3 * FPS):b0])) if b0 > run_start else -90.0
            after = float(np.mean(db[a1:min(nfr, a1 + 3 * FPS)])) if b1 > a1 else -90.0
            if 0.7 <= gap <= 3.0 and sustained >= 4.0 and after >= before + 2.0:
                pauses[min(S - 1, a1 // FPS)] += 1
            if gap > 3.0:
                dead[b0 // FPS:min(S, a1 // FPS + 1)] = 1.0
            run_start = a1
    if tr:  # silence before the first / after the last turn
        if tr[0][0] / FPS > 3.0:
            dead[: tr[0][0] // FPS] = 1.0
        if (nfr - tr[-1][1]) / FPS > 3.0:
            dead[tr[-1][1] // FPS:] = 1.0
    else:
        dead[:] = 1.0

    laugh = np.zeros(S, dtype=np.float32)
    if laugh_parts:
        lp = np.concatenate(laugh_parts)[:S]
        laugh[: len(lp)] = lp
    feats = AudioFeatures(seconds=S, db=db_s, excess=excess, speech=sp_s, laugh=laugh, switches=switches,
                          pauses=pauses, dead=dead,
                          turn_starts=np.array([a / FPS for a, _ in tr], dtype=np.float32),
                          turn_ends=np.array([b / FPS for _, b in tr], dtype=np.float32), has_laugh_model=has_model)
    if cache:
        feats.save(cache)
    return feats


# --------------------------------------------------------------------------- windows
def _cum(x: np.ndarray) -> np.ndarray:
    return np.concatenate([[0.0], np.cumsum(x, dtype=np.float64)])


def _rank(x: np.ndarray) -> np.ndarray:
    """Percentile rank 0..1 (ties averaged). A constant feature ranks 0 everywhere, so it adds nothing."""
    if len(x) == 0 or float(np.max(x) - np.min(x)) < 1e-9:
        return np.zeros(len(x))
    order = x.argsort(kind="mergesort")
    r = np.empty(len(x))
    r[order] = np.arange(len(x))
    # average ties
    _, inv, counts = np.unique(x, return_inverse=True, return_counts=True)
    sums = np.zeros(len(counts))
    np.add.at(sums, inv, r)
    return (sums / counts)[inv] / max(1, len(x) - 1)


def _snap(t: float, edges: np.ndarray, radius: float) -> float:
    if len(edges) == 0:
        return t
    i = int(np.argmin(np.abs(edges - t)))
    return float(edges[i]) if abs(edges[i] - t) <= radius else t


def _overlap(a: tuple[float, float], b: tuple[float, float]) -> float:
    inter = max(0.0, min(a[1], b[1]) - max(a[0], b[0]))
    return inter / max(1e-6, min(a[1] - a[0], b[1] - b[0]))


def score_windows(f: AudioFeatures, settings: Settings, *, offset: float = 0.0, lengths: list[float] | None = None,
                  allowed: list[tuple[float, float | None]] | None = None, spikes: list[dict] | None = None,
                  max_len: float | None = None) -> list[Candidate]:
    """Rank all windows and return the top-K non-overlapping ones on the source timeline (wav time + offset)."""
    from .chat_spikes import window_boost
    S = f.seconds
    lo, hi = settings.scout_min_s, settings.scout_max_s
    if max_len:
        hi = min(hi, max(20.0, max_len))
        lo = min(lo, hi)
    if lengths is None:
        lengths = sorted({round(lo), round((lo + hi) / 2), round(hi)})
    lengths = [L for L in lengths if L <= S] or [float(S)]
    step = max(1, int(settings.scout_step_s))
    c_ex, c_sp = _cum(f.excess), _cum((f.excess >= 6).astype(np.float32))
    c_la, c_sw = _cum(np.where(f.laugh >= 0.3, f.laugh, 0.0)), _cum(f.switches)
    c_pa, c_de = _cum(f.pauses), _cum(f.dead)
    rows = []
    for L in lengths:
        L = int(L)
        for s in range(0, max(1, S - L + 1), step):
            e = s + L
            src_a, src_b = offset + s, offset + e
            if allowed and not any(a <= src_a and (b is None or src_b <= b) for a, b in allowed):
                continue
            mins = L / 60.0
            rows.append((s, e,
                         (c_ex[e] - c_ex[s]) / L + 0.15 * (c_sp[e] - c_sp[s]),   # energy
                         c_la[e] - c_la[s],                                       # laughter seconds
                         (c_sw[e] - c_sw[s]) / mins,                              # switches / min
                         c_pa[e] - c_pa[s],                                       # dramatic pauses
                         (c_de[e] - c_de[s]) / L,                                 # dead-air fraction
                         (c_ex[e] - c_ex[s]) / L, c_sp[e] - c_sp[s]))             # for the reasons
    if not rows:
        return []
    R = np.array(rows, dtype=np.float64)
    score = (settings.w_energy * _rank(R[:, 2]) + settings.w_laugh * _rank(R[:, 3]) +
             settings.w_switch * _rank(R[:, 4]) + settings.w_pause * _rank(R[:, 5]) -
             settings.w_dead_air * R[:, 6])
    boosts = np.zeros(len(R))
    peaks = np.zeros(len(R))
    if spikes:
        for i, (s, e) in enumerate(R[:, :2]):
            boosts[i], peaks[i] = window_boost(offset + s, offset + e, spikes, settings.chat_boost)
        score = score + boosts
    order = np.argsort(-score, kind="mergesort")
    picked: list[Candidate] = []
    spans: list[tuple[float, float]] = []
    starts, ends = f.turn_starts, f.turn_ends
    for i in order:
        s, e = float(R[i, 0]), float(R[i, 1])
        # snap to speech boundaries: begin on a turn start, end on a turn end (within 4 s), keep length sane
        s2 = _snap(s, starts, 4.0)
        e2 = _snap(e, ends, 4.0)
        if not (lo - 6 <= e2 - s2 <= hi + 6):
            s2, e2 = s, e
        span = (s2, e2)
        if any(_overlap(span, p) > settings.scout_max_overlap for p in spans):
            continue
        spans.append(span)
        en, la, sw, pa, de, ex, spk = R[i, 2:9]
        reasons = []
        if spk >= 3:
            reasons.append(f"energy spikes ({int(spk)} s at +6 dB or more over baseline)")
        if la >= 1:
            reasons.append(f"laughter/crowd ~{la:.0f}s")
        if sw >= 6:
            reasons.append(f"fast back-and-forth ({sw:.0f} switches/min)")
        if pa >= 1:
            reasons.append(f"{int(pa)} dramatic pause{'s' if pa >= 2 else ''}")
        if de >= 0.15:
            reasons.append(f"{de:.0%} dead air")
        if boosts[i] > 0:
            reasons.append(f"chat spike x{peaks[i]:.1f}")
        picked.append(Candidate(
            id="", start=round(offset + s2, 2), end=round(offset + e2, 2), scout_score=round(float(score[i]), 4),
            features={"energy": round(float(en), 3), "excess_db": round(float(ex), 2), "spike_s": float(spk), "laugh_s": round(float(la), 2), "switches_pm": round(float(sw), 2),
                      "pauses": float(pa), "dead_air": round(float(de), 3), "chat_boost": round(float(boosts[i]), 3)},
            reasons=reasons or ["steady talk"]))
        if len(picked) >= settings.scout_top_k:
            break
    picked.sort(key=lambda c: c.start)
    for k, c in enumerate(picked):
        c.id = f"c{k + 1:02d}_{int(c.start)}"
    return picked


def scout(src: SourceInfo, brief: CampaignBrief, settings: Settings, *, spikes: list[dict] | None = None,
          out: Path | None = None) -> list[Candidate]:
    """Analyse the source WAV and write `candidates.json` (returns the candidates)."""
    from clipengine import compliance
    if not src.wav:
        raise ValueError("source has no WAV (run ingest first)")
    wav = Path(src.wav)
    with log.stage("scout_audio", wav=wav.name):
        feats = analyze(wav, wav.with_suffix(".features.npz"))
        allowed = compliance.ranges(brief.to_v1()) or None
        cands = score_windows(feats, settings, offset=src.wav_offset, allowed=allowed, spikes=spikes,
                              max_len=brief.max_clip_seconds + 15)
    log.event(f"scout picked {len(cands)} windows", n=len(cands), laugh_model=feats.has_laugh_model)
    if out:
        write_candidates(out, cands)
    return cands


def write_candidates(path: Path, cands: list[Candidate]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([c.model_dump() for c in cands], indent=2))


def read_candidates(path: Path) -> list[Candidate]:
    return [Candidate.model_validate(d) for d in json.loads(Path(path).read_text())]
