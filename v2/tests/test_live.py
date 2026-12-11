import json
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pytest

from v2.pipeline import live, orchestrate
from v2.schemas import CampaignBrief, Candidate

from .conftest import needs


def stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y%m%d-%H%M%S")


def test_helpers(tmp_path):
    assert live.channel_slug("https://www.twitch.tv/some_channel") == "some_channel"
    assert live.channel_slug("https://kick.com/") == "live"
    pat = live.chunk_pattern(tmp_path, "https://kick.com/abc")
    assert pat.endswith("abc_%Y%m%d-%H%M%S.mp4")
    ts = int(time.time())
    p = tmp_path / f"abc_{stamp(ts)}.mp4"
    assert live.chunk_start(p) == pytest.approx(ts)
    assert live.chunk_start(tmp_path / "abc.mp4") is None
    files = [tmp_path / "a_20261211-010000.mp4", tmp_path / "a_20261211-011500.mp4"]
    assert live.finished_chunks(files, recorder_alive=True) == files[:1]      # newest still being written
    assert live.finished_chunks(files, recorder_alive=False) == files
    lst = live.concat_list(files[0], 900.0, files[1], 60)
    assert lst.splitlines() == ["ffconcat version 1.0", f"file '{files[0].as_posix()}'", "inpoint 840.000",
                                f"file '{files[1].as_posix()}'"]
    assert "inpoint" not in live.concat_list(files[0], 30.0, files[1], 60)    # previous chunk too short to overlap


def test_run_live_processes_each_finished_chunk_in_order(settings, monkeypatch):
    settings.live_chunks.mkdir(parents=True, exist_ok=True)
    url = "https://www.twitch.tv/chan"

    class FakeRecorder:
        def __init__(self, url, settings, quality):
            self.polls = 0

        def start(self):
            now = time.time()
            for k in range(3):
                (settings.live_chunks / f"chan_{stamp(now + 2 * k)}.mp4").write_bytes(b"x" * 10)

        def alive(self):
            self.polls += 1
            return self.polls < 3

        def maybe_fallback(self, n):
            return False

        def stop(self):
            pass

    monkeypatch.setattr(live, "Recorder", FakeRecorder)
    calls = []
    done = live.run_live(url, CampaignBrief(), settings, poll_s=0.02,
                         process=lambda chunk, prev: calls.append((chunk.name, prev.name if prev else None)) or {"chunk": chunk.name})
    names = sorted(p.name for p in settings.live_chunks.glob("chan_*.mp4"))
    assert [c[0] for c in calls] == names                          # every chunk once, oldest first
    assert [c[1] for c in calls] == [None] + names[:-1]            # each sees the previous chunk for the overlap
    state = json.loads((settings.live_chunks / "chan_state.json").read_text())
    assert state["processed"] == names and len(done) == 3


@needs("ffmpeg")
def test_process_chunk_joins_overlap_and_skips_covered_windows(settings, monkeypatch, tmp_path):
    settings.live_chunks.mkdir(parents=True, exist_ok=True)
    settings.live_overlap_s = 3
    t0 = int(time.time()) - 100
    paths = []
    for k in range(2):
        p = settings.live_chunks / f"chan_{stamp(t0 + 10 * k)}.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=size=320x180:rate=30:duration=10", "-f", "lavfi", "-i", "sine=f=440:d=10",
                        "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-c:a", "aac", "-shortest", str(p)],
                       check=True)
        paths.append(p)
    seen = {}

    def fake_run(opts, settings_):
        seen["opts"] = opts
        r = orchestrate.RunResult(run_id=opts.run_id, run_dir=tmp_path)
        r.candidates = [Candidate(id="c01_4", start=4.0, end=9.0, scout_score=1)]
        return r

    monkeypatch.setattr(orchestrate, "run", fake_run)
    state = {"processed": [], "covered": [(t0 + 7.0, t0 + 9.5)]}
    info = live._process_chunk(paths[1], paths[0], CampaignBrief(), settings, state)
    from v2.pipeline.ingest import ffprobe
    scan = Path(seen["opts"].ref)
    assert scan.name.endswith("_scan.mp4") and 12 <= ffprobe(scan)["duration"] <= 13.6      # 3 s overlap + 10 s
    offset_wall = t0 + 10 - 3
    assert seen["opts"].skip_spans == [(pytest.approx(0.0), pytest.approx(2.5))]
    assert state["covered"][-1] == (pytest.approx(offset_wall + 4.0), pytest.approx(offset_wall + 9.0))
    assert info["run_id"] == f"live_{paths[1].stem}"
