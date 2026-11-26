import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from clipengine.hotwindows import (
    bucket_chat, even_windows, fmt_hms, heatmap_windows, merge_and_pad,
    parse_range, parse_ranges, parse_timestamp, plan_windows, prepare_chat_env, score_spikes, section_arg,
)

FIXTURE = Path(__file__).parent / "fixtures" / "chat_spike.jsonl"


def load_fixture():
    import json
    msgs = []
    for line in FIXTURE.read_text().splitlines():
        if line.strip():
            msgs.append(json.loads(line))
    return msgs


def test_parse_timestamps_and_ranges():
    assert parse_timestamp("90") == 90
    assert parse_timestamp("3:12") == 3 * 60 + 12
    assert parse_timestamp("3:12:00") == 3 * 3600 + 12 * 60
    a, b = parse_range("3:12:00-3:18:00")
    assert (a, b) == (3 * 3600 + 12 * 60, 3 * 3600 + 18 * 60)
    ranges = parse_ranges("3:12:00-3:18:00\n5:01:00-5:07:00")
    assert len(ranges) == 2
    assert parse_ranges("1:00-8:00")[0] == (60, 480)
    try:
        parse_range("8:00-1:00")
        assert False
    except ValueError:
        pass


def test_section_arg_for_ytdlp():
    assert section_arg(3 * 3600 + 12 * 60, 3 * 3600 + 18 * 60) == "*3:12:00-3:18:00"
    assert section_arg(0, 300) == "*0:00:00-0:05:00"
    assert fmt_hms(3723) == "1:02:03"


def test_spike_scoring_on_fixture_chat():
    msgs = load_fixture()
    duration = 20 * 60  # 20 minutes
    counts, hype = bucket_chat(msgs, duration, bucket=60)
    # quiet for 10 min, then a burst of LUL/KEKW around minute 12-13
    assert sum(counts[:10]) < sum(counts[11:14])
    spikes = score_spikes(counts, hype, roll=10, min_score=1.75, bucket=60)
    assert spikes, "expected a chat spike"
    starts = [s["start"] for s in spikes]
    assert any(11 * 60 <= s <= 14 * 60 for s in starts)
    assert any("hype" in s["reasons"] or s["hype"] > 0 for s in spikes)


def test_merge_and_pad_keeps_top_k_and_bounds():
    duration = 3600
    raw = [
        {"start": 100, "end": 130, "score": 3, "reasons": ["chat spike"]},
        {"start": 140, "end": 160, "score": 2, "reasons": ["hype"]},  # merge with previous (gap 10s)
        {"start": 2000, "end": 2060, "score": 5, "reasons": ["most replayed"]},
        {"start": 3000, "end": 3010, "score": 1.1, "reasons": ["even sample"]},
    ]
    out = merge_and_pad(raw, duration, min_len=180, max_len=480, top_k=2, pad=20, gap=45)
    assert len(out) == 2
    assert all(180 - 1e-6 <= w["end"] - w["start"] <= 480 + 1e-6 for w in out)
    assert all(0 <= w["start"] < w["end"] <= duration for w in out)
    # highest score kept, windows ordered by start
    assert out == sorted(out, key=lambda w: w["start"])
    scores = [w["score"] for w in out]
    assert 5 in scores and 3 in scores


def test_plan_manual_skips_scan():
    plan = plan_windows(10 * 3600, ranges="3:12:00-3:18:00\n3:14:00-3:20:00")
    assert plan["mode"] == "manual"
    # overlapping manual ranges merge to one ~3-8 min window
    assert 1 <= len(plan["windows"]) <= 2
    assert all(w["end"] - w["start"] >= 180 for w in plan["windows"])


def test_fallback_even_windows_when_no_signals():
    plan = plan_windows(12 * 3600, signals={})
    assert plan["mode"] == "fallback"
    assert "fallback" in plan["signals"]
    assert 1 <= len(plan["windows"]) <= 12
    ev = even_windows(3600, n=4, length=300)
    assert len(ev) == 4
    assert ev[0]["start"] == 0 and ev[-1]["end"] == 3600


def test_heatmap_peaks_become_windows():
    # 10 points, one obvious peak
    hm = [{"start_time": i * 60, "end_time": i * 60 + 60, "value": 0.1} for i in range(10)]
    hm[7]["value"] = 1.0
    out = heatmap_windows(hm, 600)
    assert out and any(abs(w["start"] - 7 * 60) < 1 for w in out)


def test_prepare_chat_env_uses_writable_data_tmp(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIPENGINE_WORK", str(tmp_path))
    d = prepare_chat_env()
    assert d == str(tmp_path / "tmp" / "chat")
    assert Path(d).is_dir()
    probe = Path(d) / "probe.txt"
    probe.write_text("ok")
    assert probe.read_text() == "ok"
    import os
    assert os.environ["HOME"] == d
    assert os.environ["XDG_CACHE_HOME"] == str(tmp_path / "tmp" / "chat" / ".cache")
    assert Path(os.environ["XDG_CACHE_HOME"]).is_dir()
