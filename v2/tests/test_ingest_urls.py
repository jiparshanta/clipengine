import pytest

from v2.pipeline import ingest

UUID = "3f2a9c1e-7b4d-4e8a-9c0f-1a2b3c4d5e6f"


@pytest.mark.parametrize("url,kind", [
    ("https://www.youtube.com/watch?v=abc", "youtube"), ("https://youtu.be/abc", "youtube"),
    ("https://m.youtube.com/watch?v=abc", "youtube"), ("https://www.twitch.tv/videos/123", "twitch"),
    ("https://kick.com/video/" + UUID, "kick"), ("https://x.com/i/spaces/1abc", "x"),
    ("https://twitter.com/u/status/1", "x"), ("https://vimeo.com/1", "url"), ("/tmp/a.mp4", "file"),
    ("C:/clips/a.mp4", "file"),
])
def test_classify(url, kind):
    assert ingest.classify(url) == kind


def test_kick_vod_urls():
    a = f"https://kick.com/video/{UUID.upper()}"
    b = f"https://kick.com/somestreamer/videos/{UUID}?t=10"
    assert ingest.kick_vod_id(a) == UUID and ingest.kick_vod_id(b) == UUID
    assert ingest.normalize_kick_url(a) == f"https://kick.com/vod/videos/{UUID}"   # yt-dlp KickVODIE form
    assert ingest.normalize_kick_url(b) == b                                        # already supported
    assert ingest.kick_vod_id("https://kick.com/somestreamer") is None


@pytest.mark.parametrize("url,live", [
    ("https://www.twitch.tv/somechannel", True), ("https://www.twitch.tv/videos/123", False),
    ("https://www.twitch.tv/directory", False), ("https://kick.com/somechannel", True),
    ("https://kick.com/video/" + UUID, False), ("https://www.youtube.com/@chan/live", False),
])
def test_live_channel_detection(url, live):
    assert ingest.is_live_channel_url(url) is live


def test_section_offset_accounts_for_keyframe_lead():
    assert ingest.section_offset(600, 90, 94.5) == pytest.approx(595.5)
    assert ingest.section_offset(600, 90, 130) == pytest.approx(590)      # capped at 10 s
    assert ingest.section_offset(600, 90, 94.5, exact=True) == 600
    assert ingest.section_offset(600, 90, 89) == 600


def test_merge_windows_shares_downloads():
    got = ingest.merge_windows([(100, 175), (160, 240), (1000, 1075), (250, 300)], pad=2, gap=20)
    assert got == [(98, 302), (998, 1077)]


def test_ingest_rejects_reversed_range(settings):
    with pytest.raises(ingest.IngestError):
        ingest.ingest("/nope.mp4", settings, "1:00", "0:30")
