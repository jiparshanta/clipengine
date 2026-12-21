"""Brand profiles (v2/monetization/brand_profiles.yaml): loading, validation, placement and the card style they set."""
from pathlib import Path

import pytest

from v2.monetization import brands
from v2.pipeline import inject_context as ic
from v2.schemas import CampaignBrief

REPO = Path(__file__).resolve().parents[2]
SHIPPED = REPO / "v2" / "monetization" / "brand_profiles.yaml"


def test_shipped_profiles_load():
    profs = brands.load_profiles(SHIPPED)
    assert {"founder_war_stories", "ai_cyber_alpha", "campaign_burner_1"} <= set(profs)
    for p in profs.values():
        assert p.caption_style()["font_name"]
        assert p.card_style().accent[3] == 255


def test_watermark_positions():
    profs = brands.load_profiles(SHIPPED)
    assert profs["founder_war_stories"].watermark_xy(300, 56) == (40, 1800)
    assert profs["ai_cyber_alpha"].watermark_xy(300, 56) == (1080 - 300 - 40, 120)
    assert profs["campaign_burner_1"].watermark_xy(300, 56) == (1080 - 300 - 40, 1800)


@pytest.mark.parametrize("bad", [
    "x:\n  accent: blue\n",                       # not a hex color
    "x:\n  caption_preset: no_such_preset\n",
    "x:\n  watermark_position: middle\n",
    "x:\n  unknown_key: 1\n",
    "'bad name!':\n  accent: '#FFFFFF'\n",
])
def test_invalid_profiles_are_rejected(tmp_path, bad):
    p = tmp_path / "b.yaml"
    p.write_text(bad)
    with pytest.raises(Exception):
        brands.load_profiles(p)


def test_get_profile_unknown_name_lists_known(tmp_path):
    with pytest.raises(KeyError, match="founder_war_stories"):
        brands.get_profile("nope", SHIPPED)
    assert brands.get_profile(None, SHIPPED) is None


def test_apply_to_brief_fills_only_what_is_empty():
    prof = brands.load_profiles(SHIPPED)["founder_war_stories"]
    b = brands.apply_to_brief(CampaignBrief(campaign_id="c", required_tags=["#ad"]), prof)
    assert b.brand_profile == "founder_war_stories"
    assert b.watermark_text == prof.watermark_text
    assert b.required_tags[0] == "#ad"
    kept = brands.apply_to_brief(CampaignBrief(campaign_id="c", watermark_text="@mine"), prof)
    assert kept.watermark_text == "@mine"


def test_card_style_is_scoped_to_the_context(tmp_path):
    prof = brands.load_profiles(SHIPPED)["ai_cyber_alpha"]
    default = ic._st().accent
    with ic.use_style(prof.card_style()):
        assert ic._st().accent[:3] == (0x39, 0xFF, 0x88)
        png, w, h = ic.headline_card("Brand check", tmp_path / "h.png")
    assert ic._st().accent == default
    from PIL import Image
    im = Image.open(png).convert("RGBA")
    # the accent bar sits top-left inside the card
    px = im.getpixel((24 + ic.PAD + 40, 24 + 30))
    assert px[:3] == (0x39, 0xFF, 0x88)
