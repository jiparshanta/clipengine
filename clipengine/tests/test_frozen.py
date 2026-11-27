"""Frozen-screen check: a still slate is dropped, a moving picture is kept."""
import subprocess

import pytest

from clipengine import frozen as F


def _write(path, lavfi_v, seconds=3):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", lavfi_v,
         "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
         "-t", str(seconds), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)],
        check=True,
    )


def test_solid_color_is_frozen(tmp_path):
    src = tmp_path / "still.mp4"
    _write(src, "color=c=red:s=320x240:r=30")
    share = F.frozen_share(str(src), 0.0, 3.0)
    assert share is not None and share >= 0.9
    assert F.is_frozen(str(src), 0.0, 3.0) is True


def test_moving_bar_is_not_frozen(tmp_path):
    src = tmp_path / "move.mp4"
    # ffmpeg testsrc has a moving bar and a ticking clock, so consecutive frames differ.
    _write(src, "testsrc=size=320x240:rate=30")
    share = F.frozen_share(str(src), 0.0, 3.0)
    assert share is not None and share < 0.5
    assert F.is_frozen(str(src), 0.0, 3.0) is False


def test_fail_open_and_env_off(tmp_path, monkeypatch):
    assert F.is_frozen("/no/such/file.mp4", 0.0, 3.0) is False
    src = tmp_path / "still.mp4"
    _write(src, "color=c=blue:s=160x120:r=30")
    monkeypatch.setenv("CLIPENGINE_FROZEN_CHECK", "0")
    assert F.enabled() is False
    assert F.is_frozen(str(src), 0.0, 3.0) is False
    monkeypatch.delenv("CLIPENGINE_FROZEN_CHECK", raising=False)
    assert F.enabled() is True
