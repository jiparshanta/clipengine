"""The caption / text fonts the editor offers: every .ttf/.otf in fonts/ (all OFL or Apache-2.0, see the
licence files next to them). Names are read from each file's own name table, so a font dropped into fonts/
shows up in the picker with no code change, and libass finds it by the same full name."""
from __future__ import annotations

import struct
from functools import lru_cache
from pathlib import Path

from .util import FONTS

# Friendly grouping for the picker; anything not listed lands in "Other".
CATEGORY = {
    "Anton": "Bold condensed", "Bebas Neue": "Bold condensed", "Kanit ExtraBold": "Bold condensed",
    "Montserrat ExtraBold": "Bold wide", "Poppins Black": "Bold wide", "Poppins ExtraBold": "Bold wide",
    "Archivo Black": "Bold wide", "Russo One": "Bold wide", "Rubik Mono One": "Bold wide",
    "Bangers": "Fun", "Luckiest Guy": "Fun", "Lilita One": "Fun", "Titan One": "Fun", "Paytone One": "Fun",
    "Bungee": "Fun", "Permanent Marker": "Handwritten", "Pacifico": "Handwritten",
    "Noto Serif Bold": "Serif", "Mukta ExtraBold": "Devanagari + Latin",
}


def _names(path: Path) -> dict:
    """{family, full, style, weight} from the font's 'name' and 'OS/2' tables (no fontTools needed)."""
    data = path.read_bytes()
    n = struct.unpack(">H", data[4:6])[0]
    tables = {}
    for i in range(n):
        tag, _, off, ln = struct.unpack(">4sIII", data[12 + 16 * i:28 + 16 * i])
        tables[tag] = (off, ln)
    out, weight = {}, 400
    if b"OS/2" in tables:
        off = tables[b"OS/2"][0]
        weight = struct.unpack(">H", data[off + 4:off + 6])[0]
    off = tables[b"name"][0]
    _, count, str_off = struct.unpack(">HHH", data[off:off + 6])
    for i in range(count):
        pid, eid, lang, nid, ln, so = struct.unpack(">HHHHHH", data[off + 6 + 12 * i:off + 18 + 12 * i])
        if nid not in (1, 2, 4, 16, 17):
            continue
        raw = data[off + str_off + so:off + str_off + so + ln]
        try:
            s = raw.decode("utf-16-be") if pid in (0, 3) else raw.decode("latin-1")
        except UnicodeDecodeError:
            continue
        # prefer Windows English, keep the first otherwise
        if nid not in out or (pid == 3 and lang == 0x409):
            out[nid] = s
    family = out.get(16) or out.get(1) or path.stem
    return {"family": family, "full": out.get(4) or family, "style": out.get(17) or out.get(2) or "Regular",
            "weight": weight}


@lru_cache(maxsize=1)
def catalog(fonts_dir: str | None = None) -> list[dict]:
    """[{name, file, family, style, weight, category, license}] sorted by category then name.
    `name` is what goes into the ASS style / caption font_name (the full name, which libass matches)."""
    root = Path(fonts_dir) if fonts_dir else FONTS
    rows = []
    for p in sorted(list(root.glob("*.ttf")) + list(root.glob("*.otf"))):
        try:
            nm = _names(p)
        except Exception:
            continue
        name = nm["full"] if nm["style"].lower() not in ("regular", "") else nm["family"]
        stem = p.stem.split("-")[0]
        lic = next((x.name for x in root.glob(f"{stem}-*.txt")), None)
        rows.append({"name": name, "file": p.name, "family": nm["family"], "style": nm["style"],
                     "weight": nm["weight"], "category": CATEGORY.get(name, "Other"), "license": lic})
    order = ["Bold condensed", "Bold wide", "Fun", "Handwritten", "Serif", "Devanagari + Latin", "Other"]
    rows.sort(key=lambda r: (order.index(r["category"]) if r["category"] in order else 99, r["name"]))
    return rows


def names() -> set[str]:
    return {r["name"] for r in catalog()}


def file_for(name: str) -> str | None:
    for r in catalog():
        if r["name"] == name:
            return r["file"]
    return None


def register_with_subtitles() -> None:
    """Teach subtitles.line_fitter the real widths of every bundled font, so captions in any picked font are
    split into one-line blocks the same way Anton and Montserrat are."""
    import subtitles
    for r in catalog():
        subtitles._FONT_FILES.setdefault(r["name"], r["file"])
