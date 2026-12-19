"""Emoji for burned captions. libass cannot draw colour emoji, so each emoji is a small PNG laid over the video:
drawn from a colour emoji font when the computer has one, else taken from the pictures in fonts/emoji/."""
from __future__ import annotations

import re
from pathlib import Path

from .util import FONTS

BUNDLED = FONTS / "emoji"
FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/noto-emoji/NotoColorEmoji.ttf",
    "/usr/share/fonts/google-noto-emoji/NotoColorEmoji.ttf",
    "/mnt/c/Windows/Fonts/seguiemj.ttf",
    "C:\\Windows\\Fonts\\seguiemj.ttf",
    "/System/Library/Fonts/Apple Color Emoji.ttc",
]
# word (lower case, no punctuation) -> emoji, for "auto emoji"
AUTO = {
    "fire": "🔥", "lit": "🔥", "hot": "🔥", "crazy": "🤯", "craziest": "🤯", "believe": "😳", "believes": "😳", "insane": "🤯", "mind": "🤯", "wild": "🤯",
    "funny": "😂", "laugh": "😂", "lol": "😂", "hilarious": "🤣", "joke": "😂", "cry": "😭", "sad": "😭",
    "scared": "😱", "scary": "😱", "shocked": "😱", "omg": "😱", "wow": "😮", "money": "💰", "cash": "💰",
    "rich": "🤑", "million": "💰", "millions": "💰", "billion": "💰", "dollars": "💸", "paid": "💸", "pay": "💸",
    "free": "🆓", "rocket": "🚀", "launch": "🚀", "growth": "📈", "grow": "📈", "up": "⬆️", "down": "⬇️",
    "love": "❤️", "heart": "❤️", "broke": "💔", "cool": "😎", "think": "🤔", "thinking": "🤔", "idea": "💡",
    "smart": "🧠", "brain": "🧠", "strong": "💪", "gym": "💪", "please": "🙏", "thanks": "🙏", "yes": "✅",
    "right": "✅", "correct": "✅", "no": "❌", "wrong": "❌", "never": "❌", "warning": "⚠️", "danger": "🚨",
    "stop": "🛑", "look": "👀", "watch": "👀", "see": "👀", "dead": "💀", "died": "💀", "party": "🎉",
    "win": "🏆", "won": "🏆", "winner": "🏆", "first": "🥇", "best": "⭐", "star": "⭐", "magic": "✨",
    "time": "⏰", "wait": "⏳", "goal": "🎯", "target": "🎯", "key": "🔑", "secret": "🤫", "music": "🎵",
    "game": "🎮", "gaming": "🎮", "pizza": "🍕", "coffee": "☕", "home": "🏠", "house": "🏠", "car": "🚗",
    "travel": "✈️", "world": "🌍", "phone": "📱", "computer": "💻", "ai": "🤖", "robot": "🤖", "king": "👑",
    "queen": "👑", "diamond": "💎", "goat": "🐐", "deal": "🤝", "clown": "🤡", "sleep": "😴", "tired": "😴",
    "cold": "🥶", "boom": "💥", "power": "⚡", "fast": "⚡", "camera": "📸", "movie": "🎬", "why": "❓",
    "what": "❓", "seriously": "😳", "literally": "😳", "perfect": "🤌", "chef": "🤌", "idk": "🤷",
}
_cache: dict[str, Path | None] = {}


def key(e: str) -> str:
    return "-".join(f"{ord(c):x}" for c in e if ord(c) not in (0xFE0F, 0x200D))


def is_emoji(s: str) -> bool:
    return bool(s) and len(s) <= 8 and not re.search(r"[A-Za-z0-9<>{}\\]", s) and any(ord(c) > 0x2000 for c in s)


def auto_for(word: str) -> str | None:
    return AUTO.get(re.sub(r"[^a-z0-9']", "", word.lower()))


def png(e: str, cache_dir: Path) -> Path | None:
    """A transparent PNG of the emoji, 96 px wide, or None if neither a font nor the bundled set has it."""
    k = key(e)
    if k in _cache:
        return _cache[k]
    cache_dir = Path(cache_dir)
    out = cache_dir / f"{k}.png"
    if out.exists():
        _cache[k] = out
        return out
    res = None
    try:
        from PIL import Image, ImageDraw, ImageFont
        for fp in FONT_CANDIDATES:
            if not Path(fp).exists():
                continue
            try:
                f = ImageFont.truetype(fp, 109)  # colour bitmap fonts only come at their native size
            except OSError:
                continue
            im = Image.new("RGBA", (160, 140), (0, 0, 0, 0))
            ImageDraw.Draw(im).text((4, 4), e, font=f, embedded_color=True)
            bb = im.getbbox()
            if bb and im.crop(bb).convert("L").getextrema()[1] > 0:
                im = im.crop(bb)
                cache_dir.mkdir(parents=True, exist_ok=True)
                im.resize((96, max(1, round(96 * im.height / im.width))), Image.LANCZOS).save(out)
                res = out
                break
    except Exception:
        res = None
    if res is None and (BUNDLED / f"{k}.png").exists():
        res = BUNDLED / f"{k}.png"
    _cache[k] = res
    return res
