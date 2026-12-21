import pytest

from v2.pipeline import ffmpeg_cmd as fc


def test_ytdlp_kick_impersonates_and_sends_headers():
    cmd = fc.ytdlp_cmd("https://kick.com/vod/videos/abc", "out.%(ext)s", kind="kick", section=(60, 150.5),
                       user_agent="UA")
    assert cmd[cmd.index("--impersonate") + 1] == "chrome"
    assert "Referer:https://kick.com/" in cmd and "Origin:https://kick.com" in cmd
    assert cmd[cmd.index("--download-sections") + 1] == "*60.000-150.500"
    assert cmd[cmd.index("--user-agent") + 1] == "UA"
    assert "--no-playlist" in cmd and cmd[-1] == "https://kick.com/vod/videos/abc"


def test_ytdlp_youtube_has_no_kick_headers_and_audio_only_format():
    cmd = fc.ytdlp_cmd("https://youtu.be/x", "o.%(ext)s", kind="youtube", audio_only=True)
    assert "--impersonate" not in cmd and "--merge-output-format" not in cmd
    assert cmd[cmd.index("-f") + 1].startswith("ba")


def test_wav_cmd_is_16k_mono_pcm():
    cmd = fc.wav_cmd("in.mp4", "out.wav", 10, 70)
    assert cmd[cmd.index("-ss") + 1] == "10.000" and cmd[cmd.index("-t") + 1] == "60.000"
    assert cmd[cmd.index("-ar") + 1] == "16000" and cmd[cmd.index("-ac") + 1] == "1"
    assert "pcm_s16le" in cmd


def test_live_commands():
    sl = fc.streamlink_cmd("https://www.twitch.tv/chan", "best", kind="twitch")
    assert sl[:2] == ["streamlink", "--stdout"] and "--twitch-disable-ads" in sl and sl[-2:] == ["https://www.twitch.tv/chan", "best"]
    seg = fc.segmenter_cmd("/q/live_chunks/chan_%Y%m%d-%H%M%S.mp4", 900)
    assert seg[seg.index("-segment_time") + 1] == "900" and "-strftime" in seg and seg[seg.index("-i") + 1] == "pipe:0"
    y = fc.ytdlp_live_stdout_cmd("https://kick.com/chan", kind="kick")
    assert y[y.index("-o") + 1] == "-" and "--impersonate" in y


@pytest.mark.parametrize("s,want", [("1:02:03.5", 3723.5), ("62:03", 3723.0), ("3723", 3723.0), (90, 90.0),
                                    ("", None), (None, None), ("end", None)])
def test_parse_hms(s, want):
    assert fc.parse_hms(s) == want


def test_parse_hms_rejects_garbage():
    with pytest.raises(ValueError):
        fc.parse_hms("1h2m")


PIECES_A = [(30.0, 32.5, "climax"), (30.0, 32.5, "rewind"), (0.0, 50.0, "body")]


def test_output_duration_and_map_time():
    assert fc.output_duration(PIECES_A) == pytest.approx(2.5 + 1.25 + 50)
    assert fc.map_time(31.0, PIECES_A) == pytest.approx(1.0)           # first appearance: the climax hook
    assert fc.map_time(10.0, PIECES_A) == pytest.approx(3.75 + 10.0)   # in the body, after hook + rewind
    assert fc.map_time(60.0, PIECES_A) is None


def test_shots_split_at_layout_segments_and_rewind_reverses():
    segs = [{"t0": 0.0, "t1": 31.0, "layout": "track"}, {"t0": 31.0, "t1": 60.0, "layout": "fit"}]
    shots = fc.shots_for_pieces(PIECES_A, segs)
    roles = [(s.role, s.seg["layout"], round(s.t0, 1), round(s.t1, 1)) for s in shots]
    assert roles[0:2] == [("climax", "track", 30.0, 31.0), ("climax", "fit", 31.0, 32.5)]
    assert roles[2:4] == [("rewind", "fit", 31.0, 32.5), ("rewind", "track", 30.0, 31.0)]   # played backwards
    assert roles[4:] == [("body", "track", 0.0, 31.0), ("body", "fit", 31.0, 50.0)]
    assert sum(s.out_duration for s in shots) == pytest.approx(fc.output_duration(PIECES_A))


def _fake_segment_filter(seg, W, H, lin, lout, k):
    return f"[{lin}]scale=1080:1920[{lout}]"


def test_variant_graph_has_every_layer(tmp_path):
    spec = fc.VariantSpec(src="in.mp4", src_w=1920, src_h=1080, input_start=100, input_duration=60,
                          pieces=PIECES_A, segments=[{"t0": 0, "t1": 60, "layout": "fit"}], out="o.mp4",
                          ass=str(tmp_path / "c'aps.ass"), fonts_dir="/f", headline_png="h.png", zoom_to=1.05,
                          overlays=[fc.TimedOverlay("p.png", 10.0, 2.5, 100, 230)], sfx="w.wav",
                          watermark_png="wm.png", loop_fade=True)
    cmd = fc.variant_cmd(spec, segment_filter=_fake_segment_filter)
    g = fc.filter_graph(cmd)
    assert "reverse,setpts=0.5*PTS" in g                       # rewind
    assert "loudnorm=I=-14" in g                               # -14 LUFS
    assert "min(t\\,3.000)" in g                               # slow zoom over the first 3 s
    assert "subtitles='" in g and "\\'" in g                   # escaped caption path
    assert "setpts=PTS-STARTPTS+10.000/TB" in g                # proof card timed on the output timeline
    assert "afade=t=out" in g                                  # loop fade
    assert cmd.count("-i") == 5                                # source, whoosh, headline, card, watermark
    assert cmd[cmd.index("-t", cmd.index("-filter_complex")) + 1] == f"{2.5 + 1.25 + 50:.3f}"
    assert cmd[-1] == "o.mp4"


def test_variant_without_audio_uses_silence():
    spec = fc.VariantSpec(src="in.mp4", src_w=1280, src_h=720, input_start=0, input_duration=30,
                          pieces=[(0.0, 20.0, "body")], segments=[], out="o.mp4", has_audio=False)
    g = fc.filter_graph(fc.variant_cmd(spec, segment_filter=_fake_segment_filter))
    assert "anullsrc" in g and "[0:a]" not in g


def test_variant_rejects_empty():
    spec = fc.VariantSpec(src="in.mp4", src_w=1, src_h=1, input_start=0, input_duration=1, pieces=[], segments=[],
                          out="o.mp4")
    with pytest.raises(ValueError):
        fc.variant_cmd(spec, segment_filter=_fake_segment_filter)


def test_loudnorm_second_pass_commands():
    stderr = ('[Parsed_loudnorm_0 @ 0x1] \n{\n\t"input_i" : "-11.52",\n\t"input_tp" : "-0.90",\n\t"input_lra" : "3.10",\n'
              '\t"input_thresh" : "-21.70",\n\t"output_i" : "-14.01",\n\t"target_offset" : "0.01"\n}\n')
    m = fc.parse_loudnorm_json(stderr)
    assert m["input_i"] == "-11.52"
    assert fc.parse_loudnorm_json("no json here") is None
    cmd = fc.loudnorm_fix_cmd("in.mp4", "out.mp4", m)
    af = cmd[cmd.index("-af") + 1]
    assert "measured_I=-11.52" in af and "linear=true" in af and "I=-14" in af
    assert cmd[cmd.index("-c:v") + 1] == "copy"
    mc = fc.loudness_measure_cmd("x.mp4")
    assert "print_format=json" in mc[mc.index("-af") + 1]
