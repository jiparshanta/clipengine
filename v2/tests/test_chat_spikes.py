import json

import pytest

from v2.pipeline import chat_spikes as cs


def test_parse_all_supported_shapes(tmp_path):
    plain = [{"t": 1.5, "text": "hi"}, {"time_in_seconds": 3, "message": "LOL"}]
    tdl = {"comments": [{"content_offset_seconds": 12, "message": {"body": "PogChamp"}}]}
    assert cs.parse_chat(plain) == [(1.5, "hi"), (3.0, "LOL")]
    assert cs.parse_chat(tdl) == [(12.0, "PogChamp")]
    yt_line = {"replayChatItemAction": {"videoOffsetTimeMsec": "61500", "actions": [{"addChatItemAction": {"item": {
        "liveChatTextMessageRenderer": {"message": {"runs": [{"text": "no way"}]}}}}}]}}
    p = tmp_path / "live_chat.json"
    p.write_text(json.dumps(yt_line) + "\n" + json.dumps({"t": 70, "text": "x"}) + "\n")
    msgs = cs.load_chat(p)
    assert (61.5, "no way") in msgs and (70.0, "x") in msgs


def _counts_with_spike():
    counts = [2] * 60          # 10 minutes of a steady 2 msgs / 10 s
    counts[40] = 9             # 4.5x
    counts[41] = 12            # 6x, adjacent: merged
    counts[50] = 6             # 3x exactly: not a spike (needs MORE than 3x)
    return counts


def test_find_spikes_over_3x_rolling_average():
    spikes = cs.find_spikes(_counts_with_spike(), factor=3.0)
    assert len(spikes) == 1
    s = spikes[0]
    assert (s["start"], s["end"], s["messages"]) == (400, 420, 21)
    assert s["peak_ratio"] > 4.5


def test_no_spikes_in_warmup_or_below_min_messages():
    counts = [0] * 30
    counts[3] = 40      # inside the first minute
    counts[20] = 4      # 4x the floor but under min_msgs
    assert cs.find_spikes(counts) == []


def test_window_boost_scales_with_peak_and_allows_reaction_lag():
    spikes = [{"start": 400, "end": 420, "peak_ratio": 6.0, "messages": 21}]
    assert cs.window_boost(330, 395, spikes, boost=0.5) == (1.0, 6.0)        # chat reacts within 8 s of the end
    assert cs.window_boost(100, 160, spikes, boost=0.5) == (0.0, 0.0)
    assert cs.window_boost(380, 460, [{**spikes[0], "peak_ratio": 3.3}], boost=0.5)[0] == pytest.approx(0.55)


def test_spikes_from_log_uses_offset():
    msgs = [(600 + i * 5.0, "m") for i in range(120)] + [(600 + 400 + i * 0.3, "W") for i in range(30)]
    spikes = cs.spikes_from_log(msgs, duration=600, offset=600)
    assert spikes and 995 <= spikes[0]["start"] <= 1010
