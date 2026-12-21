import json

import httpx
import pytest

from clipengine import llm as L
from clipengine import vision as VI


@pytest.fixture
def spend(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIPENGINE_SPEND_FILE", str(tmp_path / "spend.json"))
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("CLIPENGINE_BUDGET_USD", raising=False)
    return tmp_path / "spend.json"


def _gemini(payload, usage=(700, 40), status=200, seen=None):
    def handler(req):
        if seen is not None:
            seen.append(req)
        return httpx.Response(status, json={
            "candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}],
            "usageMetadata": {"promptTokenCount": usage[0], "candidatesTokenCount": usage[1]}})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_prices_and_unknown_models_billed_high():
    assert L.cost("gemini-3.5-flash-lite", 1_000_000, 0) == 0.30
    assert L.price("gemini-3.5-flash-lite-001") == (0.30, 2.50)
    assert L.price("some-new-model") == max(L.PRICES.values(), key=sum)


def test_paid_calls_off_without_a_budget(spend):
    with pytest.raises(L.BudgetExceeded, match="CLIPENGINE_BUDGET_USD"):
        L.gemini_json("hi", client=_gemini({"a": 1}))
    assert not spend.exists()


def test_records_real_spend_and_stops_at_the_cap(spend, monkeypatch):
    monkeypatch.setenv("CLIPENGINE_BUDGET_USD", "0.001")
    seen = []
    out = L.gemini_json("rate this", [b"\xff\xd8jpeg"], client=_gemini({"visual": 7}, seen=seen), max_out=100)
    assert out == {"visual": 7}
    body = json.loads(seen[0].content)
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert seen[0].headers["x-goog-api-key"] == "test-key" and "inline_data" in body["contents"][0]["parts"][1]
    s = L.summary()
    assert abs(L.spent() - L.cost(L.DEFAULT_CLOUD, 700, 40)) < 1e-9 and s["this_month"]["calls"] == 1
    # the cap is a total: once the next call could pass it, nothing is sent
    monkeypatch.setenv("CLIPENGINE_BUDGET_USD", "0.0003")
    seen.clear()
    with pytest.raises(L.BudgetExceeded, match="cap"):
        L.gemini_json("again", client=_gemini({"visual": 1}, seen=seen))
    assert seen == []


def test_http_errors_and_bad_json_fall_back(spend, monkeypatch):
    monkeypatch.setenv("CLIPENGINE_BUDGET_USD", "5")
    with pytest.raises(L.LLMUnavailable):
        L.gemini_json("x", client=_gemini({}, status=429))
    bad = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={
        "candidates": [{"content": {"parts": [{"text": "not json"}]}}], "usageMetadata": {}})))
    with pytest.raises(L.LLMUnavailable):
        L.gemini_json("x", client=bad)
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(L.LLMUnavailable, match="GEMINI_API_KEY"):
        L.gemini_json("x")


def test_ollama_json_sends_images_and_turns_off_qwen3_thinking():
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200, json={"message": {"content": json.dumps({"visual": 5})}})
    c = httpx.Client(transport=httpx.MockTransport(handler))
    assert L.ollama_json("qwen3-vl:4b", "p", [b"img"], client=c) == {"visual": 5}
    assert seen[0]["think"] is False and seen[0]["messages"][0]["images"]
    L.ollama_json("gemma4:e4b", "p", client=c)
    assert "think" not in seen[1]


def test_pick_provider(spend, monkeypatch):
    monkeypatch.setenv("CLIPENGINE_VISION", "auto")
    assert VI.pick_provider(["qwen2.5:3b", "gemma4:e4b"]) == ("local", "gemma4:e4b")
    assert VI.pick_provider(["qwen2.5:3b"]) is None  # no vision model, no budget
    monkeypatch.setenv("CLIPENGINE_BUDGET_USD", "2")
    assert VI.pick_provider(["qwen2.5:3b"]) == ("gemini", L.DEFAULT_CLOUD)
    monkeypatch.setenv("CLIPENGINE_VISION", "local")
    assert VI.pick_provider([]) is None
    monkeypatch.setenv("CLIPENGINE_VISION", "0")
    assert VI.pick_provider(["qwen3-vl:4b"]) is None


def test_rerank_nudges_scores_and_fails_open(monkeypatch):
    ranked = [{"part": 0, "start": 0, "end": 30, "score": 0.80, "text": "a"},
              {"part": 0, "start": 40, "end": 70, "score": 0.78, "text": "b"},
              {"part": 0, "start": 80, "end": 99, "score": 0.10, "text": "c"}]
    verdicts = iter([{"visual": 1, "mute_hook": 0}, {"visual": 10, "mute_hook": 9}])
    monkeypatch.setattr(L, "ollama_json", lambda *a, **k: next(verdicts))
    meta = VI.rerank(ranked, {0: "x.mp4"}, k=2, provider=("local", "qwen3-vl:4b"), sheet_fn=lambda *a: b"jpg")
    assert meta["used"] and meta["clips"] == 2
    assert [c["text"] for c in ranked] == ["b", "a", "c"]  # the dead-looking clip dropped below the lively one
    assert ranked[0]["vision"]["v"] > 0.9 and "vision" not in ranked[2]

    def boom(*a, **k):
        raise RuntimeError("ffmpeg missing")
    before = [dict(c) for c in ranked]
    meta = VI.rerank(ranked, {0: "x.mp4"}, k=2, provider=("local", "m"), sheet_fn=boom)
    assert not meta["used"] and meta["errors"] and [c["score"] for c in ranked] == [c["score"] for c in before]


def test_rerank_ignores_a_bad_weight_setting(monkeypatch):
    monkeypatch.setenv("CLIPENGINE_VISION_WEIGHT", "abc")
    monkeypatch.setattr(L, "ollama_json", lambda *a, **k: {"visual": 10, "mute_hook": 10})
    ranked = [{"part": 0, "start": 0, "end": 30, "score": 0.5, "text": "a"}]
    meta = VI.rerank(ranked, {0: "x.mp4"}, k=1, provider=("local", "m"), sheet_fn=lambda *a: b"jpg")
    assert meta["used"] and meta["weight"] == 0.15 and ranked[0]["score"] == pytest.approx(0.575)


def test_rerank_stops_at_budget(monkeypatch):
    calls = []

    def over(*a, **k):
        calls.append(1)
        raise L.BudgetExceeded("cap")
    monkeypatch.setattr(L, "gemini_json", over)
    ranked = [{"part": 0, "start": i, "end": i + 20, "score": 0.5} for i in range(4)]
    meta = VI.rerank(ranked, {0: "x"}, k=4, provider=("gemini", "m"), sheet_fn=lambda *a: b"j")
    assert len(calls) == 1 and not meta["used"]


@pytest.mark.skipif(__import__("shutil").which("ffmpeg") is None, reason="needs ffmpeg")
def test_contact_sheet_is_a_2x2_jpeg(tmp_path):
    import subprocess
    v = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=10", "-t", "4",
                    "-pix_fmt", "yuv420p", str(v)], check=True)
    data = VI.contact_sheet(str(v), 0.0, 4.0, tile=96)
    from PIL import Image
    import io
    assert data[:2] == b"\xff\xd8" and Image.open(io.BytesIO(data)).size == (192, 192)
