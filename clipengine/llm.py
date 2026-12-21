"""Model router with a hard spending cap.

Free first, paid only where it beats free, and never past the cap:

    tier 0  rules (rank.heuristic)                         free, always on
    tier 1  local text model via Ollama (tournament, hooks) free; qwen2.5 / qwen3 / gemma4 small models
    tier 2  local vision model via Ollama (vision.py)       free; qwen3-vl:4b or gemma4:e4b
    tier 3  Gemini Flash-Lite (vision.py, top picks only)   ~$0.004 per clip window at list price, free tier exists

Paid calls go through `gemini_json`, which:
  * refuses to run unless CLIPENGINE_BUDGET_USD is set above 0 (default 0 = no paid calls at all),
  * estimates the worst-case cost of the call first and refuses if spent + estimate would pass the cap,
  * records the real cost from the API's token counts in work/spend.json (per month, list prices),
  * raises BudgetExceeded / LLMUnavailable so the caller falls back to the free tier.

The prices are list prices per 1M tokens (Dec 2026). Calls on the Gemini free tier cost nothing but are still
counted, so the cap stays conservative.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
import threading
from pathlib import Path

import httpx

from .util import WORK

PRICES = {  # USD per 1M tokens: (input, output). Unknown models are billed at the most expensive known price.
    "gemini-3.1-flash-lite": (0.25, 1.50),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-4-hydrogen": (1.50, 7.50),
}
DEFAULT_CLOUD = os.environ.get("CLIPENGINE_CLOUD_MODEL", "gemini-3.5-flash-lite")
IMAGE_TOKENS = 560      # conservative per-image estimate (a 2x2 contact sheet at low media resolution is less)
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
_lock = threading.Lock()


class LLMUnavailable(RuntimeError):
    pass


class BudgetExceeded(LLMUnavailable):
    pass


def price(model: str) -> tuple[float, float]:
    if model in PRICES:
        return PRICES[model]
    for k, v in PRICES.items():  # versioned names like gemini-3.5-flash-lite-001
        if model.startswith(k):
            return v
    return max(PRICES.values(), key=lambda p: p[0] + p[1])


def cost(model: str, tokens_in: int, tokens_out: int) -> float:
    pi, po = price(model)
    return (tokens_in * pi + tokens_out * po) / 1e6


def cap() -> float:
    try:
        return max(0.0, float(os.environ.get("CLIPENGINE_BUDGET_USD", "0") or 0))
    except ValueError:
        return 0.0


def spend_path() -> Path:
    return Path(os.environ.get("CLIPENGINE_SPEND_FILE") or (WORK / "spend.json"))


def _month() -> str:
    return dt.date.today().strftime("%Y-%m")


def load_spend() -> dict:
    p = spend_path()
    try:
        d = json.loads(p.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        d = {}
    d.setdefault("total_usd", 0.0)
    d.setdefault("months", {})
    d.setdefault("calls", [])
    return d


def _save(d: dict) -> None:
    p = spend_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1))
    tmp.replace(p)


def spent() -> float:
    """All-time spend: the $10-20 budget is a total, not a monthly allowance."""
    return float(load_spend()["total_usd"])


def remaining() -> float:
    return max(0.0, cap() - spent())


def check(model: str, tokens_in: int, max_out: int) -> float:
    """Worst-case cost of a call; raises BudgetExceeded if it could pass the cap."""
    est = cost(model, tokens_in, max_out)
    c = cap()
    if c <= 0:
        raise BudgetExceeded("paid models are off: set CLIPENGINE_BUDGET_USD (e.g. 5) to allow them")
    if spent() + est > c:
        raise BudgetExceeded(f"budget cap ${c:.2f} reached (spent ${spent():.4f}, this call up to ${est:.4f})")
    return est


def record(model: str, tokens_in: int, tokens_out: int, purpose: str = "") -> float:
    usd = cost(model, tokens_in, tokens_out)
    with _lock:
        d = load_spend()
        d["total_usd"] = round(d["total_usd"] + usd, 6)
        m = d["months"].setdefault(_month(), {"usd": 0.0, "calls": 0})
        m["usd"] = round(m["usd"] + usd, 6)
        m["calls"] += 1
        d["calls"] = (d["calls"] + [{"at": dt.datetime.now().isoformat(timespec="seconds"), "model": model,
                                     "in": tokens_in, "out": tokens_out, "usd": round(usd, 6),
                                     "purpose": purpose[:40]}])[-500:]
        _save(d)
    return usd


def summary() -> dict:
    d = load_spend()
    return {"cap_usd": cap(), "spent_usd": round(d["total_usd"], 4), "remaining_usd": round(remaining(), 4),
            "this_month": d["months"].get(_month(), {"usd": 0.0, "calls": 0}), "recent": d["calls"][-5:]}


def gemini_key() -> str | None:
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")


def gemini_json(prompt: str, images: list[bytes] | None = None, model: str | None = None, max_out: int = 256,
                purpose: str = "", timeout: float = 60, client: httpx.Client | None = None) -> dict:
    """One JSON-mode Gemini call under the budget cap. images = JPEG bytes. Returns the parsed JSON."""
    model = model or DEFAULT_CLOUD
    key = gemini_key()
    if not key:
        raise LLMUnavailable("no GEMINI_API_KEY set")
    images = images or []
    est_in = len(prompt) // 3 + IMAGE_TOKENS * len(images) + 50
    check(model, est_in, max_out)
    parts = [{"text": prompt}] + [{"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(b).decode()}}
                                  for b in images]
    body = {"contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"temperature": 0, "maxOutputTokens": max_out, "responseMimeType": "application/json",
                                 "mediaResolution": "MEDIA_RESOLUTION_LOW"}}
    http = client or httpx.Client(timeout=timeout)
    try:
        r = http.post(GEMINI_URL.format(model=model), headers={"x-goog-api-key": key}, json=body)
    finally:
        if client is None:
            http.close()
    if r.status_code != 200:
        raise LLMUnavailable(f"Gemini {model} returned HTTP {r.status_code}")
    d = r.json()
    u = d.get("usageMetadata") or {}
    t_in = int(u.get("promptTokenCount") or est_in)
    t_out = int(u.get("candidatesTokenCount") or 0) + int(u.get("thoughtsTokenCount") or 0)
    record(model, t_in, t_out, purpose)
    try:
        text = "".join(p.get("text", "") for p in d["candidates"][0]["content"]["parts"])
        return json.loads(text)
    except (KeyError, IndexError, json.JSONDecodeError) as e:
        raise LLMUnavailable(f"Gemini {model} gave no JSON: {type(e).__name__}") from e


def ollama_json(model: str, prompt: str, images: list[bytes] | None = None, num_predict: int = 200,
                timeout: float = 180, client: httpx.Client | None = None) -> dict:
    """One local JSON-mode call (free). Vision models take images as base64 in the message."""
    from .rank import OLLAMA, SEED, no_think
    msg = {"role": "user", "content": prompt}
    if images:
        msg["images"] = [base64.b64encode(b).decode() for b in images]
    body = {"model": model, "stream": False, "format": "json", **no_think(model),
            "options": {"temperature": 0, "seed": SEED, "num_predict": num_predict, "num_ctx": 4096},
            "messages": [msg]}
    http = client or httpx.Client(timeout=timeout)
    try:
        r = http.post(f"{OLLAMA}/api/chat", json=body)
    finally:
        if client is None:
            http.close()
    if r.status_code != 200:
        raise LLMUnavailable(f"Ollama {model} returned HTTP {r.status_code}")
    try:
        return json.loads(r.json()["message"]["content"])
    except (KeyError, json.JSONDecodeError) as e:
        raise LLMUnavailable(f"Ollama {model} gave no JSON") from e
