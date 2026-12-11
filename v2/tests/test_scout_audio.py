from pathlib import Path

import pytest

from v2.pipeline import scout_audio
from v2.schemas import CampaignBrief, SourceInfo

from ._synth import podcast, write_wav


@pytest.fixture(scope="module")
def synth(tmp_path_factory):
    d = tmp_path_factory.mktemp("scout")
    x = podcast(calm_before=25, calm_after=15)
    wav = write_wav(d / "pod.wav", x)
    feats = scout_audio.analyze(wav, d / "pod.features.npz", with_laughter=False)
    return wav, feats, podcast.heated


def test_features_find_switches_and_pause(synth):
    wav, f, (h0, h1) = synth
    import soundfile as sf
    assert abs(f.seconds - sf.info(str(wav)).duration) < 1.5
    sw_in = f.switches[int(h0):int(h1)].sum()
    sw_out = f.switches[: int(h0)].sum()
    assert sw_in >= 10 and sw_in > 4 * max(1, sw_out)          # the two-voice argument is full of turn changes
    assert f.pauses[int(h0):int(h1) + 2].sum() >= 1             # the 1.5 s pause before the loud line
    assert f.dead[int(h1):int(h1) + 20].mean() > 0.5            # 20 s of dead air after it
    assert f.excess[int(h0):int(h1)].mean() > f.excess[: int(h0)].mean() + 3


def test_top_window_covers_the_heated_part(synth, settings):
    wav, f, (h0, h1) = synth
    cands = scout_audio.score_windows(f, settings)
    assert 1 <= len(cands) <= settings.scout_top_k
    top = max(cands, key=lambda c: c.scout_score)
    assert 60 - 4 <= top.duration <= 90 + 8                     # 60-90 s (+ snapping to a turn edge)
    overlap = min(top.end, h1) - max(top.start, h0)
    assert overlap > 0.6 * (h1 - h0)
    assert "speaker" in " ".join(top.reasons) or "energy" in " ".join(top.reasons)
    for i, a in enumerate(cands):                               # greedy non-overlapping picks
        for b in cands[i + 1:]:
            ov = max(0.0, min(a.end, b.end) - max(a.start, b.start))
            assert ov <= settings.scout_max_overlap * min(a.duration, b.duration) + 1e-6
    assert [c.start for c in cands] == sorted(c.start for c in cands)          # written in time order
    assert [c.id for c in cands] == [f"c{k + 1:02d}_{int(c.start)}" for k, c in enumerate(cands)]


def test_dead_air_window_ranks_low(synth, settings):
    wav, f, (h0, h1) = synth
    cands = scout_audio.score_windows(f, settings, lengths=[60])
    dead_heavy = [c for c in cands if c.start <= h1 and c.end >= h1 + 20 and c.start >= h1 - 10]
    top = max(cands, key=lambda c: c.scout_score)
    assert all(c.id != top.id for c in dead_heavy)


def test_offset_allowed_ranges_and_chat_boost(synth, settings):
    wav, f, (h0, h1) = synth
    cands = scout_audio.score_windows(f, settings, offset=1000, allowed=[(1000 + h1 + 20, None)])
    assert cands and all(c.start >= 1000 + h1 + 20 for c in cands)
    late = 1000 + 340
    boosted = scout_audio.score_windows(f, settings, offset=1000, allowed=[(1000 + h1 + 20, None)],
                                        spikes=[{"start": late, "end": late + 10, "peak_ratio": 6.0, "messages": 50}])
    hit = [c for c in boosted if c.start <= late <= c.end]
    assert hit and hit[0].features["chat_boost"] > 0 and any("chat spike x6.0" in r for r in hit[0].reasons)


def test_scout_writes_candidates_json(synth, settings, tmp_path):
    wav, f, _ = synth
    src = SourceInfo(ref=str(wav), kind="file", workdir=str(tmp_path), wav=str(wav), duration=f.seconds)
    out = tmp_path / "candidates.json"
    cands = scout_audio.scout(src, CampaignBrief(max_clip_seconds=60), settings, out=out)
    back = scout_audio.read_candidates(out)
    assert [c.model_dump() for c in back] == [c.model_dump() for c in cands]
    assert all(c.duration <= 75 + 8 for c in cands)             # brief max + 15 s headroom for the scorer
