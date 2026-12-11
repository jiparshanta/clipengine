"""Virality scoring: transcript/audio heuristics fused with a local LLM judge.

1. Heuristic score for every sentence-aligned candidate (cheap, all of them).
2. Non-max suppression -> a shortlist.
3. Local LLM (Ollama, OpenAI-style JSON) rates each shortlisted clip and writes
   a grounded hook title. If Ollama is unreachable, the heuristic score and a
   template hook are used instead (the run never fails on the LLM).
4. final = w_llm * llm_norm + (1 - w_llm) * heuristic_norm
Hooks are grounded: numbers and quoted phrases in a hook must appear in the clip
transcript (ported from Clipwright's invented-quote guard).
"""
from __future__ import annotations

import json
import os
import re
import time

import httpx
import numpy as np

from .candidates import text_of
from .util import log

OLLAMA = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")
MAX_HOOK_WORDS = 9
DEFAULT_MODEL = os.environ.get("CLIPENGINE_LLM", "clipengine-qwen2.5-3b")

STRONG = set("""never always secret mistake mistakes biggest worst best wrong truth million millions billion billions
fired quit crazy insane nobody everyone actually hate love scared fear money rich broke free dead die died kill
shocking honest honestly problem lie lied lying failed fail failure success successful wealthy poor war crisis
impossible stupid smart genius regret warning dangerous huge massive tiny exactly real fake banned illegal
cheap expensive debt rule rules hack trick lesson lessons""".split())
CONTRARIAN = ["actually", "the truth is", "nobody", "most people", "everyone thinks", "the problem is", "here's the thing",
              "the reason", "the secret", "what nobody", "unpopular", "wrong", "mistake", "you don't need", "stop "]
DANGLING = {"and", "but", "so", "because", "which", "that", "it", "it's", "this", "he", "she", "they", "them",
            "those", "these", "also", "or", "then", "yeah", "yes", "no", "um", "uh", "like", "right", "okay", "well"}
FILLER = {"um", "uh", "like", "you know", "kind of", "sort of"}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", re.sub(r"\s+", " ", s.lower())).strip()


def _words(s: str) -> list[str]:
    return re.findall(r"[a-z0-9$%']+", s.lower())


# ---------------------------------------------------------------- heuristics
def heuristic(c: dict, sents: list, sig: dict, words_in: list, hm_max: float) -> dict:
    text = text_of(sents, c)
    first = sents[c["s0"]]["text"]
    opening = " ".join(w["word"] for w in words_in[:14])
    toks = _words(text)
    otoks = _words(opening)
    L = c["end"] - c["start"]
    f = {}
    q = "?" in first or "?" in opening
    nums = bool(re.search(r"\d|\$|%|\b(?:million|billion|thousand|hundred)\b", opening.lower()))
    strong = sum(1 for t in otoks if t in STRONG)
    contra = any(p in opening.lower() for p in CONTRARIAN)
    you = sum(1 for t in otoks if t in ("you", "your", "you're"))
    f["hook"] = min(1.0, 0.25 * q + 0.25 * nums + 0.15 * min(strong, 2) + 0.25 * contra + 0.1 * min(you, 2))
    first_tok = (otoks[0] if otoks else "")
    f["standalone"] = 0.0 if first_tok in DANGLING else 1.0
    last = sents[c["s1"]]["text"].strip()
    f["ending"] = 1.0 if re.search(r"[.!?]['\")]*$", last) else 0.4
    wps = len(toks) / max(L, 1)
    f["pace"] = float(np.clip(1 - abs(wps - 3.0) / 1.5, 0, 1))
    gaps = [b["start"] - a["end"] for a, b in zip(words_in, words_in[1:])]
    f["dead_air"] = float(np.clip((max(gaps) if gaps else 0) - 1.0, 0, 3) / 3)
    a, b = int(c["start"]), max(int(c["start"]) + 1, int(c["end"]))
    ez = sig["energy_z"][a:b]
    f["energy"] = float(np.clip(np.mean(np.sort(ez)[-3:]) / 3.0, 0, 1)) if len(ez) else 0.0
    hm = sig["heatmap"][a:b]
    f["heatmap"] = float(np.mean(hm) / hm_max) if (len(hm) and hm_max > 0) else 0.0
    cz = sig["chat_z"][a:b]
    f["chat"] = float(np.clip(np.max(cz) / 4.0, 0, 1)) if len(cz) else 0.0
    f["reaction"] = float(min(1.0, sig["reaction"][a:b].sum())) if b > a else 0.0
    lg = sig.get("laugh", np.zeros(0))[a:b]
    f["laughter"] = float(np.clip(np.max(lg) * 1.5, 0, 1)) if len(lg) else 0.0
    cr = sig.get("crowd", np.zeros(0))[a:b]
    f["crowd"] = float(np.clip(np.max(cr) * 1.5, 0, 1)) if len(cr) else 0.0
    f["ad_read"] = 1.0 if len(AD_RE.findall(text)) >= 2 else (0.5 if AD_RE.search(text) else 0.0)
    f["strong_density"] = float(min(1.0, sum(1 for t in toks if t in STRONG) / max(len(toks), 1) * 25))
    f["length"] = float(np.clip(1 - abs(L - 38) / 40, 0.3, 1))
    w = {"hook": 0.20, "standalone": 0.14, "ending": 0.06, "pace": 0.05, "dead_air": -0.10, "energy": 0.08,
         "heatmap": 0.15, "chat": 0.13, "reaction": 0.03, "laughter": 0.09, "crowd": 0.04, "ad_read": -0.35, "strong_density": 0.06,
         "length": 0.04}
    from . import hook_formats as HF
    fmt_bonus, fmt_id = HF.bonus(HF.opening_text(first, opening))
    f["format_hit"] = 1.0 if fmt_id else 0.0
    score = sum(w[k] * f[k] for k in w) + fmt_bonus
    out = {"heuristic": round(score, 4), "features": {k: round(v, 3) for k, v in f.items()}, "text": text}
    if fmt_id:
        out["opening_format"] = fmt_id
    return out


AD_RE = re.compile(r"\b(sponsor(?:ed)?|brought to you by|link (?:is )?in (?:the )?(?:description|bio)|promo code|use code|"
                   r"discount code|free trial|sign up (?:for free|today)|check (?:them|it) out|partnered with|"
                   r"today's video is|download (?:it|the app)|for free at|dot com slash|you'll get|this is your chance|"
                   r"no (?:coding )?experience (?:required|needed)|click (?:the )?link|link below|get started|"
                   r"head (?:over )?to|just dropped)\b", re.I)


def annotate(words_in: list, sig: dict, thr: float = 0.3) -> str:
    """Clip text with [laughs] / [crowd cheers] where YAMNet heard them, so the LLM judge 'hears' the room."""
    lg, cr = sig.get("laugh"), sig.get("crowd")
    if lg is None or not words_in:
        return ""
    out, marked = [], set()
    for w in words_in:
        out.append(w.get("raw") or (" " + w["word"]))
        sec = int(w["end"])
        for arr, tag in ((lg, " [laughs]"), (cr, " [crowd cheers]")):
            if arr is not None and sec < len(arr) and arr[sec] >= thr and (tag, sec // 3) not in marked:
                out.append(tag)
                marked.add((tag, sec // 3))
    return "".join(out).strip()


# ---------------------------------------------------------------- LLM (deterministic)
SEED = 42

PAIR_PROMPT = """You are a short-form video editor. Pick which of two clips will get MORE views as a TikTok / YouTube Short.
Judge: does the first sentence stop the scroll, is it understandable with zero context, does it pay off
(story, concrete number, conflict, funny moment, strong opinion)? [laughs] / [crowd cheers] mark real audio reactions.
Clip A:
<A>
{a}
</A>
Clip B:
<B>
{b}
</B>
Return JSON: {{"winner": "A" or "B"}}"""

HOOK_PROMPT = """You write the on-screen hook text at the top of viral TikTok / YouTube Shorts clips.
People in this video: {names}

Example
Transcript: "...we had six months of cash left, and I told the team we're going to bet everything on the agent. If it
didn't work, there was no company. Everyone stayed. A year later we're at 150 million in revenue..."
Hooks: ["Amjad Masad bet Replit on one product", "Replit had six months of cash left", "Why his whole team stayed"]

Now this clip
Transcript:
<transcript>
{text}
</transcript>

Write 3 different hooks for THIS clip, each a complete short sentence with a verb (4 to 8 words, sentence case).
Best pattern: a NAMED PERSON + a CONCRETE ACT or NUMBER that is said in the clip. Second best: "Why you..." / "How to...".
Rules: every act, time span and number must be said in this transcript (never invent, round or combine numbers);
no time words like days or years unless the clip says them; no hashtags, emojis, quotes, "..." or vague words like
reveals, shares, secret, insights, journey, success, unique.
{formats}
Return JSON: {{"hooks": [str, str, str], "why": "one sentence: why this clip works"}}"""


def ollama_ok(model: str) -> bool:
    try:
        r = httpx.get(f"{OLLAMA}/api/tags", timeout=3)
        names = [m.get("name", "") for m in r.json().get("models", [])]
        return any(n == model or n.split(":")[0] == model.split(":")[0] for n in names)
    except Exception:
        return False


# Newer small models first (used only once you `ollama pull` them), then the 2025 Qwen 2.5 builds.
# qwen3:4b ranks as well as 8B models on CPU; gemma4:e4b and qwen3:8b write better hooks (see docs/PLAN_V3.md).
RANK_PREFS = ["qwen3:4b", "gemma4:e4b", "clipengine-qwen2.5-3b", "qwen2.5:3b", "clipengine-qwen2.5-7b", "qwen2.5:7b",
              "llama3.2:3b"]
HOOK_PREFS = ["qwen3:8b", "gemma4:e4b", "clipengine-qwen2.5-7b", "qwen2.5:7b", "qwen3:4b", "clipengine-qwen2.5-3b",
              "qwen2.5:3b", "llama3.2:3b"]


def no_think(model: str) -> dict:
    """Qwen3 models 'think' before answering by default: slow on CPU and it eats num_predict. Turn it off for them
    only (older Ollama builds and other models never see the field)."""
    return {"think": False} if (model or "").lower().startswith(("qwen3", "clipengine-qwen3")) else {}


def ollama_models() -> list[str] | None:
    """Model names on the Ollama server ClipEngine talks to, or None when the server is unreachable."""
    try:
        r = httpx.get(f"{OLLAMA}/api/tags", timeout=3)
        return [m.get("name", "") for m in r.json().get("models", [])]
    except Exception:
        return None


def resolve_model(wanted: str | None, prefs: list[str], models: list[str] | None = None) -> tuple[str | None, str | None]:
    """(model to use, warning). Uses `wanted` when present, else the first installed model from `prefs`
    (all fit a 16 GB laptop). Warns when the server is down or has no usable model, never silently."""
    models = ollama_models() if models is None else models
    if models is None:
        return None, f"Local AI model not reachable at {OLLAMA}: hooks and ranking used simple rules. Start Ollama inside WSL."
    names = set(models) | {m.split(":")[0] for m in models if m.endswith(":latest")}
    for m in ([wanted] if wanted else []) + prefs:
        if m in names or f"{m}:latest" in names:
            return m, None
    if not models:
        return None, (f"Ollama at {OLLAMA} has no models: hooks and ranking used simple rules. "
                      f"Run: ollama pull qwen3:4b && ollama pull qwen3:8b")
    return models[0], None


def _chat(model: str, prompt: str, temperature: float = 0.0, timeout: float = 180, num_predict: int = 160,
          seed: int = SEED) -> dict:
    r = httpx.post(f"{OLLAMA}/api/chat", timeout=timeout, json={
        "model": model, "stream": False, "format": "json", **no_think(model),
        "options": {"temperature": temperature, "seed": seed, "top_k": 1 if temperature == 0 else 40,
                    "num_predict": num_predict, "num_ctx": 4096},
        "messages": [{"role": "user", "content": prompt}]})
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"])


QUOTE_RE = re.compile(r"[\"“‘']([^\"“”‘’]{12,}?)[\"”’']")


UNIT = {"m": "million", "mm": "million", "million": "million", "b": "billion", "bn": "billion", "billion": "billion",
        "k": "thousand", "thousand": "thousand", "%": "percent", "percent": "percent", "x": "x", "t": "trillion",
        "trillion": "trillion"}


def _number_supported(num: str, unit: str, toks: list[str]) -> bool:
    """A number in a hook must appear in the clip with the same unit / the same noun nearby."""
    want = UNIT.get(unit)
    for i, t in enumerate(toks):
        m = re.match(r"\$?(\d[\d.]*)([a-z%]*)$", t)
        if not m or m.group(1).rstrip(".") != num:
            continue
        near = [m.group(2)] + toks[i + 1:i + 5]
        if not unit:
            return True
        if want:
            if any(UNIT.get(x) == want for x in near[:3]):
                return True
            continue
        if any(x[:4] == unit[:4] for x in near + toks[max(0, i - 4):i]):
            return True
    return False


def grounding_problems(title: str, transcript: str, context: str = "") -> list[str]:
    probs = []
    src = _norm(transcript + " " + context)
    raw = transcript.replace(",", "")  # numbers must come from the clip itself, never the video title
    for q in QUOTE_RE.findall(title):
        if len(q.split()) >= 3 and _norm(q) not in src:
            probs.append(f"invented quote: {q[:40]}")
    toks = re.findall(r"\$?\d[\d,.]*[a-z%]*|[a-z%]+", transcript.lower().replace(",", ""))
    for m in re.finditer(r"\$?(\d[\d,.]*)[\s-]*([A-Za-z%]+)?", title.replace(",", "")):
        num, unit = m.group(1).rstrip("."), (m.group(2) or "").lower()
        if not _number_supported(num, unit, toks):
            probs.append(f"number not in transcript: {m.group(0).strip()}")
    content = [w for w in _words(title) if len(w) >= 5]
    if content and not any(w in src for w in content):
        probs.append("no overlap with transcript")
    if len(title.split()) > MAX_HOOK_WORDS:
        probs.append("too long")
    return probs


def template_title(sents: list, c: dict) -> str:
    best, best_s = sents[c["s0"]]["text"], -1
    for s in sents[c["s0"]:c["s1"] + 1]:
        t = s["text"]
        n = len(t.split())
        if 4 <= n <= 16:
            sc = ("?" in t) * 2 + bool(re.search(r"\d", t)) * 2 + sum(1 for w in _words(t) if w in STRONG)
            if sc > best_s:
                best, best_s = t, sc
    w = best.split()
    t = " ".join(w[:9]).rstrip(",;:")
    return t + ("…" if len(w) > 9 else "")


def clean_title(t: str) -> str:
    t = re.sub(r"[#\"“”]|[\U0001F300-\U0001FAFF]", "", str(t or "")).strip()
    return re.sub(r"\s+", " ", t)[:80]


def _pair(model: str, a: str, b: str) -> float | None:
    """1.0 if A wins, 0.0 if B wins, None on error."""
    try:
        d = _chat(model, PAIR_PROMPT.format(a=a[:1400], b=b[:1400]), num_predict=16)
        w = str(d.get("winner", "")).strip().upper()[:1]
        return 1.0 if w == "A" else 0.0 if w == "B" else None
    except Exception:
        return None


def bradley_terry(n: int, comps: list, iters: int = 200) -> np.ndarray:
    """MM fit of Bradley-Terry strengths; every item gets one virtual tie against a unit-strength
    dummy so unbeaten / winless items stay finite."""
    p = np.ones(n)
    for _ in range(iters):
        W = np.full(n, 0.5)
        den = 1.0 / (p + 1.0)  # dummy games
        for i, j, r in comps:
            W[i] += r
            W[j] += 1 - r
            den[i] += 1.0 / (p[i] + p[j])
            den[j] += 1.0 / (p[i] + p[j])
        p_new = W / den
        if np.allclose(p_new, p, rtol=1e-6):
            break
        p = p_new
    return np.log(p)


def tournament(short: list, model: str, rounds: int = 4, both_orders: bool = True) -> dict:
    """Swiss-system pairwise tournament. Each pairing is asked in both orders (A/B swapped) to cancel
    position bias; a split decision counts as a tie. Deterministic: temperature 0, fixed seed."""
    n = len(short)
    wins = [0.0] * n
    played, comps = set(), []
    calls, inconsistent, errors = 0, 0, 0
    for rnd in range(rounds):
        order = sorted(range(n), key=lambda i: (-wins[i], -short[i]["heuristic"], i))
        used, pairs = set(), []
        for i in order:
            if i in used:
                continue
            for j in order:
                if j != i and j not in used and (min(i, j), max(i, j)) not in played:
                    pairs.append((i, j))
                    used |= {i, j}
                    break
        for i, j in pairs:
            played.add((min(i, j), max(i, j)))
            r1 = _pair(model, short[i]["text_llm"], short[j]["text_llm"])
            calls += 1
            r2 = None
            if both_orders:
                r2 = _pair(model, short[j]["text_llm"], short[i]["text_llm"])
                calls += 1
                r2 = None if r2 is None else 1.0 - r2
            rs = [r for r in (r1, r2) if r is not None]
            errors += (r1 is None) + (both_orders and r2 is None)
            if not rs:
                continue
            if len(rs) == 2 and rs[0] != rs[1]:
                inconsistent += 1
            res = float(np.mean(rs))
            wins[i] += res
            wins[j] += 1 - res
            comps.append((i, j, res))
        log(f"  tournament round {rnd + 1}/{rounds}: {len(pairs)} pairings")
    bt = bradley_terry(n, comps)
    return {"wins": wins, "bt": bt, "comparisons": comps, "calls": calls, "position_flips": inconsistent,
            "errors": errors}


# ---------------------------------------------------------------- hooks
TIME_WORDS = {"second", "seconds", "minute", "minutes", "hour", "hours", "day", "days", "week", "weeks", "month",
              "months", "year", "years", "decade", "decades", "overnight", "instantly", "today", "yesterday",
              "tonight", "forever"}
CLAIM_WORDS = {"million", "millions", "billion", "billions", "trillion", "thousand", "fired", "quit", "quits", "banned",
               "sued", "arrested", "broke", "bankrupt", "richest", "first", "only", "never", "always", "everyone",
               "nobody", "record", "viral", "died", "cried", "crying", "threatened", "sold", "bought", "hired",
               "rejected", "failed", "lied", "stole", "cheated", "doubled", "tripled", "killed", "won", "lost",
               "beat", "hacked", "leaked", "exposed", "cancelled", "canceled", "jail", "prison", "dropped", "dropout"}
VAGUE = {"reveals", "shares", "secret", "secrets", "insights", "journey", "unique", "success", "story", "amazing",
         "incredible", "shocking", "insane", "unbelievable", "discusses", "talks", "explains",
         "something", "stuff", "things", "thing"}


def _stem(w: str) -> str:
    w = w.lower().strip("'")
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > 4 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def unsupported_words(hook: str, transcript: str) -> list[str]:
    """Time and claim words in a hook must be said in the clip (stem match)."""
    src = {_stem(w) for w in _words(transcript)}
    bad = []
    for w in _words(hook):
        if (w in TIME_WORDS or w in CLAIM_WORDS) and _stem(w) not in src:
            bad.append(w)
    return bad


def profane(h: str) -> bool:
    from .compliance import PROFANITY
    toks = set(_words(h))
    return bool(toks & (set(PROFANITY) | {"ass", "damn", "hell"}))


def hook_problems(h: str, transcript: str, context: str = "", names: list[str] | None = None) -> list[str]:
    probs = grounding_problems(h, transcript, context)
    bad = unsupported_words(h, transcript)
    if bad:
        probs.append("unsupported time/claim words: " + ", ".join(bad))
    if len(h.split()) < 4:
        probs.append("too short")
    if profane(h):
        probs.append("profanity (brand-unsafe on screen)")
    if "..." in h or "…" in h:
        probs.append("fragment")
    name_toks = {t for n in (names or []) for t in _words(n)}
    core = [w for w in _words(h) if not re.match(r"[\d$%]", w) and w not in name_toks]
    if len(core) < 3:
        probs.append("fragment (needs an act, not just a name and a number)")
    return probs



def hook_pattern_score(h: str, names: list[str], transcript: str) -> float:
    """Playbook pattern: named person + concrete act or number. Higher is better."""
    low = h.lower()
    toks = _words(h)
    sc = 0.0
    if any(n and n.lower() in low for n in names):
        sc += 2.0
    if re.search(r"\d", h):
        sc += 2.0
    if any(t.endswith("ed") or t in CLAIM_WORDS for t in toks[1:]):
        sc += 1.0
    if 4 <= len(toks) <= 8:
        sc += 1.0
    if low.startswith(("why ", "how ")):
        sc += 0.5
    sc -= 1.5 * sum(1 for t in toks if t in VAGUE)
    return round(sc, 2)


def canon_names(h: str, names: list[str]) -> str:
    """Fix casing: sentence case first letter, names as written in the brief/title."""
    for n in sorted(names, key=len, reverse=True):
        h = re.sub(r"(?i)\b" + re.escape(n) + r"\b", n, h)
    return h[:1].upper() + h[1:] if h else h


def llm_hooks(c: dict, title: str, names: list[str], model: str) -> dict:
    """Up to 3 grounded hook options, best first (pattern score)."""
    who = ", ".join(names) or re.sub(r"\$?\d[\d,.]*\w*", "", title)[:120]
    from . import hook_formats as HF
    prompt = HOOK_PROMPT.format(names=who, text=c["text"][:1600], formats=HF.fewshot_block())
    rejected, ok, why = [], [], ""
    for temp, seed in ((0.0, SEED), (0.7, SEED + 1)):
        try:
            # the retry gets a slightly different prompt: an exact repeat hits llama-server's full prompt cache,
            # which hung one 7B call for the whole timeout; 60 s caps a runaway call (normal: ~10-20 s)
            p2 = prompt if temp == 0.0 else prompt + "\nGive three different hooks from the first answer."
            d = _chat(model, p2, temp, num_predict=150, seed=seed, timeout=60)
            why = why or str(d.get("why", ""))[:200]
            hooks = d.get("hooks") or []
            if isinstance(hooks, str):
                hooks = [hooks]
            for h in hooks:
                h = canon_names(clean_title(h).rstrip("."), names)
                if not h or h.lower() in {o["text"].lower() for o in ok}:
                    continue
                probs = hook_problems(h, c["text"], title + " " + " ".join(names), names)
                if probs:
                    rejected.append({"hook": h, "problems": probs})
                else:
                    opt = {"text": h, "source": "llm", "pattern": hook_pattern_score(h, names, c["text"])}
                    opt["hook_format"] = HF.format_id(h)
                    ok.append(opt)
        except Exception as e:
            rejected.append({"error": f"{type(e).__name__}: {e}"[:160]})
        if len(ok) >= 3:
            break
    ok.sort(key=lambda o: -o["pattern"])
    return {"options": ok[:3], "rejected": rejected, "why": why}


def score_all(cands: list, sents_by_part: dict, sig_by_part: dict, words_by_part: dict, title: str,
              shortlist: int = 16, use_llm: bool = True, model: str = DEFAULT_MODEL, w_llm: float = 0.6,
              hm_max: float = 0.0, rounds: int = 4, crowd_ctx: dict | None = None) -> tuple[list, dict]:
    """crowd_ctx = {"duration": source seconds, "offsets": {part: offset}, "clippers": int|None} turns on crowd
    avoidance (crowd.py): every candidate gets herd / crowd_p / craft, a few shortlist slots go to deep cuts the
    heuristic shortlist would miss, and the shortlist gets a blue_score next to its score."""
    from . import crowd as CR
    from .candidates import nms, overlap_frac
    for c in cands:
        p = c["part"]
        ws = [w for w in words_by_part[p] if w["start"] >= c["start"] - 0.01 and w["end"] <= c["end"] + 0.01]
        c.update(heuristic(c, sents_by_part[p], sig_by_part[p], ws, hm_max))
        c["text_llm"] = annotate(ws, sig_by_part[p]) or c["text"]
    crowd_meta = None
    if crowd_ctx is not None and CR.enabled() and cands:
        crowd_meta = CR.annotate(cands, title, crowd_ctx.get("duration") or 0, crowd_ctx.get("offsets"))
        deep_slots = min(int(CR._f("CLIPENGINE_DEEP_SLOTS", 4)), max(0, shortlist // 3))
        short = nms(cands, "heuristic", max_overlap=0.2, limit=max(1, shortlist - deep_slots))
        added = 0
        in_short = {id(c) for c in short}
        for c in CR.deep_pool([c for c in cands if id(c) not in in_short], len(cands)):
            if added >= deep_slots:
                break
            if all(c.get("part", 0) != s.get("part", 0) or overlap_frac(c, s) <= 0.2 for s in short):
                c["deep_slot"] = True
                short.append(c)
                added += 1
        crowd_meta["deep_slots_added"] = added
    else:
        short = nms(cands, "heuristic", max_overlap=0.2, limit=shortlist)
    meta = {"llm_used": False, "llm_model": None, "llm_seconds": 0.0, "method": "heuristic"}
    hs = np.array([c["heuristic"] for c in short]) if short else np.zeros(0)
    hn = (hs - hs.min()) / (hs.max() - hs.min() + 1e-9) if len(hs) else hs
    for c, h in zip(short, hn):
        c["heuristic_norm"] = round(float(h), 4)
        c["score"] = round(float(h), 4)
    if use_llm and len(short) > 1 and ollama_ok(model):
        t0 = time.time()
        T = tournament(short, model, rounds=rounds)
        bt = T["bt"]
        btn = (bt - bt.min()) / (bt.max() - bt.min() + 1e-9)
        for i, c in enumerate(short):
            c["llm_detail"] = {"wins": round(T["wins"][i], 2), "games": sum(1 for x in T["comparisons"] if i in x[:2]),
                               "bt": round(float(bt[i]), 3), "llm": round(float(btn[i]), 4)}
            c["score"] = round(w_llm * float(btn[i]) + (1 - w_llm) * c["heuristic_norm"], 4)
        meta.update(llm_used=True, llm_model=model, method=f"swiss tournament x{rounds}, both orders, BT fit",
                    llm_calls=T["calls"], position_flips=T["position_flips"], llm_errors=T["errors"],
                    llm_seconds=round(time.time() - t0, 1), seed=SEED, temperature=0)
    elif use_llm:
        log(f"Ollama model '{model}' not reachable at {OLLAMA}: using heuristic-only scoring")
    if crowd_meta is not None:
        lam = CR.penalty(crowd_ctx.get("clippers"))
        CR.adjust(short, lam, crowd_meta["coverage"])
        meta["crowd"] = {**crowd_meta, "lambda": round(lam, 3)}
    short.sort(key=lambda c: (-c["score"], c["start"]))
    return short, meta


RUBRIC_PROMPT = """You judge on-screen hooks for a short vertical clip (TikTok / Reels / Shorts, 2026).
Clip transcript:
\"\"\"{text}\"\"\"
Hooks:
{hooks}
Score EVERY hook 0-99 on four things:
- hook: would it stop a thumb scrolling in the first 2 seconds? (curiosity gap, named person, concrete number or act)
- flow: does the clip actually deliver what the hook promises, in this order? (bait that the clip never pays off = low)
- value: does the viewer get a real payoff (a surprise, a lesson, a strong reaction)?
- trend: does it fit what performs on short-form now (named person + concrete act or number, plain words, 4-8 words)?
Return JSON: {{"scores": [{{"i": 1, "hook": 0, "flow": 0, "value": 0, "trend": 0, "reason": "at most 12 words"}}, ...]}}"""


def parse_rubric(raw: str) -> list[dict]:
    """The scores list; tolerant of a reply cut off mid-way (keeps every complete score object)."""
    try:
        d = json.loads(raw)
        return [x for x in d.get("scores", []) if isinstance(x, dict)]
    except (json.JSONDecodeError, AttributeError):
        out = []
        for m in re.finditer(r"\{[^{}]*\}", raw):
            try:
                x = json.loads(m.group(0))
            except json.JSONDecodeError:
                continue
            if isinstance(x, dict) and "i" in x:
                out.append(x)
        return out


def short_reason(text, max_words: int = 14) -> str:
    """First sentence, at most `max_words` words (the 7B model ignores length limits)."""
    t = re.split(r"(?<=[.!?])\s", str(text or "").strip(), maxsplit=1)[0]
    w = t.split()
    return " ".join(w[:max_words]).rstrip(",;:") + ("…" if len(w) > max_words else "")


def heuristic_rubric(opt: dict) -> dict:
    """No-LLM stand-in for the rubric so every option still carries scores (from the pattern score)."""
    p = max(0.0, min(1.0, (opt.get("pattern", 0) + 1.5) / 7.5))
    v = int(round(30 + 60 * p))
    return {"hook": v, "flow": 60, "value": 50, "trend": v, "total": round((v * 2 + 110) / 4, 1),
            "reason": "heuristic (no LLM): pattern score", "by": "heuristic"}


def rubric_score(c: dict, opts: list, model: str | None) -> None:
    """Adds opt['rubric'] = {hook, flow, value, trend 0-99, total, reason} to every option (one LLM call per clip),
    then re-orders options by 0.7*rubric + 0.3*pattern. Falls back to the heuristic rubric on any error."""
    if not opts:
        return
    if model:
        try:
            hooks = "\n".join(f"{i}. {o['text']}" for i, o in enumerate(opts, 1))
            r = httpx.post(f"{OLLAMA}/api/chat", timeout=120, json={
                "model": model, "stream": False, "format": "json", **no_think(model),
                "options": {"temperature": 0, "seed": SEED, "top_k": 1, "num_predict": 80 + 110 * len(opts), "num_ctx": 4096},
                "messages": [{"role": "user", "content": RUBRIC_PROMPT.format(text=c["text"][:1500], hooks=hooks)}]})
            r.raise_for_status()
            got = {int(x.get("i", 0)): x for x in parse_rubric(r.json()["message"]["content"])}
            for i, o in enumerate(opts, 1):
                x = got.get(i)
                if not x:
                    o["rubric"] = heuristic_rubric(o)
                    continue
                vals = {k: max(0, min(99, int(float(x.get(k, 0) or 0)))) for k in ("hook", "flow", "value", "trend")}
                o["rubric"] = {**vals, "total": round(sum(vals.values()) / 4, 1),
                               "reason": short_reason(x.get("reason", "")), "by": model}
        except Exception as e:
            log(f"  hook rubric failed ({type(e).__name__}): heuristic rubric")
            for o in opts:
                o["rubric"] = heuristic_rubric(o)
    else:
        for o in opts:
            o["rubric"] = heuristic_rubric(o)
    pats = [o.get("pattern", 0) for o in opts]
    lo, hi = min(pats), max(pats)
    for o in opts:
        pn = (o.get("pattern", 0) - lo) / (hi - lo) if hi > lo else 0.5
        o["final"] = round(0.7 * o["rubric"]["total"] / 99 + 0.3 * pn, 4)
    opts.sort(key=lambda o: -o["final"])


def write_hooks(picks: list, sents_by_part: dict, title: str, use_llm: bool, model: str = DEFAULT_MODEL,
                max_words: int = 9, names: list[str] | None = None) -> float:
    global MAX_HOOK_WORDS
    MAX_HOOK_WORDS = max_words
    names = names or []
    t0 = time.time()
    ok = use_llm and ollama_ok(model)
    for c in picks:
        h = llm_hooks(c, title, names, model) if ok else {"options": [], "rejected": [], "why": ""}
        opts = h["options"]
        tmpl = template_title(sents_by_part[c["part"]], c)
        if (len(opts) < 3 and (not opts or not profane(tmpl))) and tmpl.lower() not in {o["text"].lower() for o in opts}:
            from . import hook_formats as HF
            opts.append({"text": tmpl, "source": "template", "pattern": hook_pattern_score(tmpl, names, c["text"]),
                         "hook_format": HF.format_id(tmpl)})
        if os.environ.get("CLIPENGINE_HOOK_RUBRIC", "1") != "0":
            rubric_score(c, opts, model if ok else None)
        c["hook_options"] = opts
        c["hook_rejected"] = h["rejected"]
        c["why"] = h["why"]
        c["title"] = opts[0]["text"]
        c["title_source"] = opts[0]["source"]
        log(f"  hooks: " + " | ".join(o["text"] + (f" [{o['rubric']['total']:.0f}]" if "rubric" in o else "") for o in opts))
    return round(time.time() - t0, 1)
