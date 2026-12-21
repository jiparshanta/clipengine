"""Cross-language arbitrage: `--translate-to <lang>`.

For every rendered clip, the transcript lines between setup and payoff go to the scorer model
(`V2_SCORER_MODEL`, default `gemini-3.5-flash-lite`) with one instruction: rewrite each line as natural, punchy SPOKEN <lang> that a native
creator would say, short enough to read in the time the speaker takes to say the original. The answer is a strict
JSON list (same line ids, same count) so nothing drifts out of sync.

Timing follows the speaker's cadence: each translated line is split into short cues, and each cue is placed where
the same share of the original line was actually spoken (word timestamps), so pauses and fast bursts carry over.
Cues are then mapped onto each variant's output timeline and written as `.srt` and `.ass` next to the mp4; the
`.ass` track is also what gets burned into the video (instead of the source-language karaoke captions).

Works in both directions: non-English source -> English, or English -> a regional language. Whisper switches to its
multilingual model for these runs (an `.en` model cannot transcribe other languages).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ValidationError

from .. import log
from ..config import Settings
from ..pipeline import llm
from ..pipeline.score_multimodal import lang_name
from ..pipeline.transcribe import words_between

LOCALIZE_VERSION = "l1"
CJK = re.compile(r"[぀-ヿ㐀-鿿가-힯]")
LANG_RE = re.compile(r"^[a-z]{2,3}(-[A-Za-z]{2,4})?$")


class TLine(BaseModel):
    id: int
    text: str


class Translation(BaseModel):
    lines: list[TLine]


@dataclass
class Cue:
    start: float        # seconds (source timeline until mapped, then output timeline)
    end: float
    text: str


def check_lang(code: str) -> str:
    code = (code or "").strip()
    if not LANG_RE.match(code):
        raise ValueError(f"--translate-to wants a language code like en, es, pt-BR, hi, ne (got {code!r})")
    return code


def chars_per_second(lang: str) -> float:
    return 7.0 if lang.split("-")[0] in ("zh", "ja", "ko") else 17.0


# --------------------------------------------------------------------------- lines in
def source_lines(transcript: dict, a: float, b: float) -> list[dict]:
    """Transcript segments overlapping [a, b] as {id, start, end, text, words}."""
    out = []
    for s in transcript.get("segments", []):
        if s["end"] > a and s["start"] < b:
            ws = [w for w in s.get("words", []) if w["word"].strip() and w["end"] > a and w["start"] < b]
            text = " ".join(w["word"].strip() for w in ws) if ws else (s.get("text") or "").strip()
            if text:
                st = max(a, ws[0]["start"] if ws else s["start"])
                en = min(b, ws[-1]["end"] if ws else s["end"])
                out.append({"id": len(out), "start": round(st, 3), "end": round(max(en, st + 0.3), 3), "text": text,
                            "words": ws})
    return out


def build_prompt(lines: list[dict], target: str, *, topic: str = "", talent: list[str] | None = None) -> str:
    cps = chars_per_second(target)
    rows = [{"id": l["id"], "seconds": round(l["end"] - l["start"], 1),
             "max_chars": max(8, int((l["end"] - l["start"]) * cps)), "text": l["text"]} for l in lines]
    parts = [f"You localize short-form video subtitles into {lang_name(target)}.",
             f"Rewrite every line as natural, punchy SPOKEN {lang_name(target)}: how a native creator would say it out "
             "loud, not a literal word-for-word translation. Keep the meaning, the tone and the attitude; drop filler "
             "words (um, like, you know); keep names, numbers, brands and product names exactly.",
             "Each line has `seconds` (how long the speaker takes) and `max_chars`: stay at or under max_chars so it "
             "can be read in time. Never merge, split, drop or reorder lines: return exactly one line per id.",
             "Do not add facts, jokes or claims that are not in the original."]
    if topic:
        parts.append(f"Context: {topic[:300]}")
    if talent:
        parts.append("Names that may appear: " + ", ".join(talent))
    parts += ["", "Return JSON: {\"lines\": [{\"id\": <same id>, \"text\": <translated line>}, ...]}", "",
              "Lines:", json.dumps(rows, ensure_ascii=False, indent=1)]
    return "\n".join(parts)


def _validate(raw: dict, lines: list[dict]) -> dict[int, str]:
    t = Translation.model_validate(raw)
    got = {l.id: re.sub(r"\s+", " ", l.text).strip() for l in t.lines}
    want = {l["id"] for l in lines}
    if set(got) != want:
        raise ValueError(f"line ids {sorted(got)} do not match {sorted(want)}")
    empty = [i for i, x in got.items() if not x]
    if empty:
        raise ValueError(f"empty translation for line(s) {empty}")
    return got


def translate_lines(lines: list[dict], target: str, settings: Settings, *, cache: Path | None = None,
                    topic: str = "", talent: list[str] | None = None, client: llm.TextLLM | None = None) -> dict[int, str]:
    if not lines:
        return {}
    key = hashlib.sha1(json.dumps([LOCALIZE_VERSION, target, [(l["id"], l["text"]) for l in lines]]).encode()).hexdigest()[:10]
    if cache and cache.exists():
        d = json.loads(cache.read_text())
        if d.get("key") == key:
            return {int(k): v for k, v in d["lines"].items()}
    c = client or llm.make(settings)
    if c is None:
        got = {l["id"]: mock_translate(l["text"], target) for l in lines}
        model = "mock"
    else:
        prompt = build_prompt(lines, target, topic=topic, talent=talent)
        model, raw = c.json(prompt, Translation, models=c.scorer_models(), temperature=0.5, purpose="v2 translate")
        try:
            got = _validate(raw, lines)
        except (ValidationError, ValueError) as e:
            log.warn(f"translation did not validate ({str(e)[:200]}); asking {settings.formatter_model} to fix it")
            fix = (f"This translation JSON failed validation: {str(e)[:400]}\nReturn the same translation with exactly "
                   f"these ids: {[l['id'] for l in lines]}, each with non-empty text, as JSON "
                   f"{{\"lines\": [{{\"id\", \"text\"}}]}}.\n\nOriginal lines:\n"
                   + json.dumps([{"id": l["id"], "text": l["text"]} for l in lines], ensure_ascii=False)
                   + "\n\nTranslation JSON:\n" + json.dumps(raw, ensure_ascii=False))
            model, raw = c.json(fix, Translation, models=c.formatter_models(), temperature=0.0,
                                purpose="v2 translate repair")
            got = _validate(raw, lines)
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"key": key, "target": target, "model": model, "lines": got}, ensure_ascii=False,
                                    indent=1))
    return got


def mock_translate(text: str, target: str) -> str:
    """Offline stand-in: marks the line so tests and dry runs can see the subtitle track is the translated one."""
    return f"[{target}] {text}"


# --------------------------------------------------------------------------- timing
def split_text(text: str, max_chars: int = 32) -> list[str]:
    """Short subtitle chunks, broken at spaces (CJK: by characters)."""
    text = text.strip()
    if len(text) <= max_chars:
        return [text] if text else []
    if CJK.search(text) and " " not in text:
        return [text[i:i + max_chars // 2] for i in range(0, len(text), max_chars // 2)]
    out, cur = [], ""
    for w in text.split():
        if cur and len(cur) + 1 + len(w) > max_chars:
            out.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        out.append(cur)
    # avoid a lonely last word
    if len(out) >= 2 and len(out[-1].split()) == 1 and len(out[-2]) + 1 + len(out[-1]) <= max_chars + 8:
        last = out.pop()
        out[-1] = f"{out[-1]} {last}"
    return out


def _cadence(line: dict):
    """Maps a fraction (0..1) of the line's text to the time that share of the original was spoken."""
    ws = line.get("words") or []
    if not ws:
        a, b = line["start"], line["end"]
        return lambda f: a + f * (b - a)
    lens = [max(1, len(w["word"].strip())) for w in ws]
    total = float(sum(lens))
    bounds, acc = [], 0.0
    for w, n in zip(ws, lens):
        bounds.append((acc / total, (acc + n) / total, w["start"], w["end"]))
        acc += n

    def at(f: float) -> float:
        f = min(1.0, max(0.0, f))
        for f0, f1, t0, t1 in bounds:
            if f <= f1 + 1e-9:
                return t0 + (t1 - t0) * ((f - f0) / (f1 - f0) if f1 > f0 else 0.0)
        return bounds[-1][3]
    return at


def cues_for(lines: list[dict], translated: dict[int, str], max_chars: int = 32, min_cue: float = 0.6) -> list[Cue]:
    """Translated lines -> short cues on the SOURCE timeline, timed to the original speech."""
    cues: list[Cue] = []
    for l in lines:
        txt = translated.get(l["id"], "").strip()
        if not txt:
            continue
        chunks = split_text(txt, max_chars)
        at = _cadence(l)
        total = float(sum(len(c) for c in chunks)) or 1.0
        acc = 0.0
        for c in chunks:
            f0, f1 = acc / total, (acc + len(c)) / total
            acc += len(c)
            a, b = at(f0), at(f1)
            if b - a < min_cue:
                b = a + min_cue
            cues.append(Cue(round(a, 3), round(b, 3), c))
    # no overlaps: a cue ends where the next begins
    cues.sort(key=lambda c: c.start)
    for i in range(len(cues) - 1):
        if cues[i].end > cues[i + 1].start:
            cues[i].end = max(cues[i].start + 0.2, cues[i + 1].start)
    return cues


def cues_on_output(cues: list[Cue], pieces) -> list[Cue]:
    """Source-timeline cues -> output-timeline cues for one variant (rewind pieces carry no subtitles)."""
    out, acc = [], 0.0
    for p in pieces:
        s0, s1, role = (p.src_start, p.src_end, p.role) if hasattr(p, "src_start") else p
        if role == "rewind":
            acc += (s1 - s0) / 2.0
            continue
        for c in cues:
            a, b = max(c.start, s0), min(c.end, s1)
            if b - a >= 0.2:
                out.append(Cue(round(acc + a - s0, 3), round(acc + b - s0, 3), c.text))
        acc += s1 - s0
    return out


# --------------------------------------------------------------------------- writers
def _ts_srt(t: float) -> str:
    ms = int(round(max(0.0, t) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _ts_ass(t: float) -> str:
    cs = int(round(max(0.0, t) * 100))
    h, cs = divmod(cs, 360_000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def write_srt(cues: list[Cue], out: Path) -> Path:
    blocks = [f"{i}\n{_ts_srt(c.start)} --> {_ts_srt(c.end)}\n{c.text}\n" for i, c in enumerate(cues, 1)]
    out.write_text("\n".join(blocks), encoding="utf-8")
    return out


def _ass_text(t: str) -> str:
    return t.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", "\\N")


def _ass_color(hexc: str) -> str:
    h = hexc.lstrip("#")
    return f"&H00{h[4:6]}{h[2:4]}{h[0:2]}".upper()


def write_ass(cues: list[Cue], out: Path, style: dict | None = None) -> Path:
    st = {"font_name": "Montserrat ExtraBold", "font_size": 64, "font_color": "#FFFFFF", "border_color": "#000000",
          "border_width": 4, "uppercase": False, **(style or {})}
    size = int(st["font_size"]) if int(st["font_size"]) > 30 else int(st["font_size"]) * 1920 // 288   # v1 sizes are for PlayResY 288
    head = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
            "MarginL, MarginR, MarginV, Encoding\n"
            f"Style: Default,{st['font_name']},{size},{_ass_color(st['font_color'])},&H000000FF,"
            f"{_ass_color(st['border_color'])},&H64000000,0,0,0,0,100,100,0,0,1,{int(st['border_width'])},1,2,80,80,470,1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    lines = []
    for c in cues:
        txt = c.text.upper() if st.get("uppercase") else c.text
        lines.append(f"Dialogue: 0,{_ts_ass(c.start)},{_ts_ass(c.end)},Default,,0,0,0,,{_ass_text(txt)}")
    out.write_text(head + "\n".join(lines) + "\n", encoding="utf-8")
    return out


# --------------------------------------------------------------------------- pipeline hook
class Localizer:
    """One per run. `for_clip()` translates a clip once and returns the `captions_override` split_hooks calls for
    each variant."""

    def __init__(self, target: str, settings: Settings, run_dir: Path, *, topic: str = "",
                 talent: list[str] | None = None, client: llm.TextLLM | None = None):
        self.target = check_lang(target)
        self.s = settings
        self.dir = run_dir / "localize"
        self.topic = topic
        self.talent = talent or []
        self.client = client

    def clip_cues(self, name: str, transcript: dict, a: float, b: float) -> list[Cue]:
        lines = source_lines(transcript, a, b)
        tr = translate_lines(lines, self.target, self.s, cache=self.dir / f"{name}.{self.target}.json",
                             topic=self.topic, talent=self.talent, client=self.client)
        return cues_for(lines, tr)

    def for_clip(self, name: str, transcript: dict, a: float, b: float, caption_style: dict | None = None):
        cues = self.clip_cues(name, transcript, a, b)

        def override(pieces, total: float, work: Path, kind: str):
            oc = [c for c in cues_on_output(cues, pieces) if c.start < total]
            if not oc:
                return None, {}
            srt = write_srt(oc, work / f"{kind}.{self.target}.srt")
            ass = write_ass(oc, work / f"{kind}.{self.target}.ass", _sub_style(caption_style))
            return ass, {"srt": str(srt), "ass": str(ass), "lang": self.target}
        return override


def _sub_style(cap: dict | None) -> dict | None:
    """Brand caption looks carry over (font, colours); karaoke-only fields do not apply to subtitle lines."""
    if not cap:
        return None
    return {k: cap[k] for k in ("font_name", "font_color", "border_color", "uppercase") if k in cap}
