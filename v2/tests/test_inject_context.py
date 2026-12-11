import json

import pytest
from PIL import Image

from v2.pipeline import inject_context as ic
from v2.schemas import Candidate, ClipScore

W = 1080


@pytest.mark.parametrize("kind,query", [("stat_card", "$40M exit in 2 years"), ("chart_card", "revenue 40 to 400"),
                                        ("headline_card", "The deal nobody saw coming"),
                                        ("tweet_card", "@founder: we were 3 days from shutting down"),
                                        ("logo_card", "Stripe"), ("image", "the original prototype")])
def test_every_overlay_type_renders_a_dark_card(tmp_path, kind, query):
    png, w, h = ic.render_cue(kind, query, tmp_path / f"{kind}.png", assets=tmp_path)
    im = Image.open(png)
    assert im.mode == "RGBA" and im.size == (w, h)
    assert 200 <= w <= W - 80 and 60 <= h <= 700           # fits the 9:16 frame with margins
    r, g, b, a = im.getpixel((w // 2, min(h - 5, 30)))
    assert a > 200 and max(r, g, b) < 60                   # dark-mode body, nearly opaque


def test_long_text_wraps_inside_the_card(tmp_path):
    png, w, h = ic.headline_card("one two three four five six seven", tmp_path / "h.png")
    assert w <= 1080 - 60 and h < 500                       # 960 card + its soft shadow margin


def test_stat_card_splits_number_from_label():
    assert ic.split_number("$40M exit in 2 years")[0] == "$40M"
    assert ic.split_number("no numbers here")[0] is None


def test_image_card_uses_local_asset(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    Image.new("RGB", (640, 360), (200, 40, 40)).save(assets / "original_prototype.jpg")
    assert ic.find_asset("the original prototype", assets).name == "original_prototype.jpg"
    png, w, h = ic.render_cue("image", "the original prototype", tmp_path / "img.png", assets=assets)
    im = Image.open(png).convert("RGB")
    assert any(im.getpixel((x, h // 2))[0] > 150 for x in range(0, w, 10))     # the photo is in the card


def test_build_overlays_writes_manifest_with_2_5s_cards(tmp_path):
    cand = Candidate(id="c01_0", start=0, end=80, scout_score=1)
    sc = ClipScore.from_gemini({"tension_score": 8.6, "setup_start": 2, "climax_start": 30, "payoff_end": 60,
                                "hook_headline": "It went from 40 to 400",
                                "visual_proof_cues": [{"timestamp": 31, "query": "40 to 400 users", "overlay_type": "chart_card"},
                                                      {"timestamp": 45, "query": "  ", "overlay_type": "stat_card"}],
                                "loop_possible": False, "loop_bridge_note": "", "reasoning": "", "pinned_comment_bait": "Was he right to walk away?", "caption_copy": {"tiktok": "He walked away #startup #founder", "reels": "He walked away. #startup", "shorts": "He walked away #shorts", "x": "He walked away."}}, cand)
    ov = ic.build_overlays(sc, tmp_path / "ov", seconds=2.5)
    assert len(ov.items) == 1                                # the empty query is skipped
    it = ov.items[0]
    assert it.seconds == 2.5 and it.t_source == 31 and it.y == 230 and it.x == (W - it.w) // 2
    assert json.loads((tmp_path / "ov" / "overlays.json").read_text())["items"][0]["overlay_type"] == "chart_card"
