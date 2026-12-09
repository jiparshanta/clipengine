"""Volume hook-format library: match opening speech, prompt the title writer, label clips.

The 10 formats and their example hooks come from @usevolume's public December 2026
post (https://x.com/usevolume/status/2128536227683119473). Off with
CLIPENGINE_HOOK_PATTERNS=0. The bonus size is CLIPENGINE_HOOK_FORMAT_BONUS
(default 0.08). A live refresh of Volume's library pages is not included:
their terms forbid extracting underlying data, even though robots.txt allows
the public /working pages.
"""
from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).with_name("hook_formats.json")
NONE = "none"
DEFAULT_BONUS = 0.08
# Specific-first so "POV: how to ..." is POV, not how-to, etc.
ORDER = (
    "pov_you", "day_n", "before_after", "ranking", "nobody_tells_you",
    "for_under", "if_you", "why_do_people", "how_to", "i_did_this",
)


def enabled() -> bool:
    return os.environ.get("CLIPENGINE_HOOK_PATTERNS", "1").strip().lower() not in {"0", "false", "no", "off"}


def bonus_value() -> float:
    raw = os.environ.get("CLIPENGINE_HOOK_FORMAT_BONUS", str(DEFAULT_BONUS))
    try:
        return max(0.0, min(0.25, float(raw)))
    except ValueError:
        return DEFAULT_BONUS


@lru_cache(maxsize=1)
def _data() -> dict:
    return json.loads(DATA.read_text())


def patterns() -> list[dict]:
    by_id = {p["id"]: p for p in _data()["patterns"]}
    return [by_id[i] for i in ORDER if i in by_id]


def ids() -> list[str]:
    return [NONE] + [p["id"] for p in patterns()]


def _compile(p: dict) -> list[re.Pattern]:
    return [re.compile(t) for t in p.get("triggers") or []]


def match(text: str) -> dict | None:
    """First matching pattern, or None. Empty / disabled -> None."""
    if not enabled() or not (text or "").strip():
        return None
    for p in patterns():
        for rx in _compile(p):
            if rx.search(text):
                return p
    return None


def format_id(text: str) -> str:
    p = match(text)
    return p["id"] if p else NONE


def opening_text(first: str = "", opening: str = "") -> str:
    """The start of the clip used for format matching (first sentence + first words)."""
    return " ".join(x for x in (opening, first) if x).strip()


def bonus(text: str) -> tuple[float, str | None]:
    """(score add-on, pattern id or None). Zero when disabled or no match."""
    p = match(text)
    if not p:
        return 0.0, None
    return bonus_value(), p["id"]


def fewshot_block() -> str:
    """Prompt appendix with templates and example hooks. Empty when disabled."""
    if not enabled():
        return ""
    lines = [
        "",
        "Prefer one of these high-performing hook formats when it honestly fits the transcript.",
        "Do not invent facts, numbers or situations just to force a format.",
        "Formats (with real examples):",
    ]
    for p in patterns():
        lines.append(f"- {p['template']}")
        for ex in p.get("examples") or []:
            lines.append(f"  e.g. {ex}")
    return "\n".join(lines)


def pick_option(options: list[dict], fallback: str, want: str | None) -> str | None:
    """Hook text from options that matches `want`, or None if none do / want is none."""
    if not want or want == NONE:
        return None
    for o in options or []:
        if format_id(o.get("text") or "") == want:
            return o["text"]
    if format_id(fallback) == want:
        return fallback
    return None
