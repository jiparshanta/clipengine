"""Originality: what makes a clip count as *your* work on 2026 platforms, and per-account unique cuts.

Platform rules this maps to (see docs/PLAN_V3.md for sources):

* YouTube (Shorts recommendations from Oct 1 2026, judged per channel): added value means your own voice,
  storytelling or a distinct point of view. Minor edits, template bulk changes and AI voice-over that only
  describes the action do not count.
* TikTok: unoriginal / re-uploaded content is not eligible for the For You feed.
* Instagram (2026): aggregator accounts lose recommendations; original creators are protected.
* Campaigns (Whop / Content Rewards style): "reused edit across campaigns" and look-alike submissions from the
  same source are common rejection reasons.

So this module does three honest things, none of them tricks to fool a fingerprint:

1. check(row, prior) scores one rendered clip against that list and says exactly what would raise it.
2. prior_renders() looks in the ledger for earlier renders of the same moment (same source, overlapping
   time) so a reused trim or hook is caught before a campaign rejects it.
3. account_edits() plans a genuinely different edit of one moment per account (different sentence-boundary
   trim, caption preset and position, hook line, zoom punches), so you never post the same file twice.
   export_accounts() renders them with the chat-edit renderer (clipedit.render_state).

The biggest single item is your own voice take (take.py): a few seconds of you saying why the moment matters.
"""
from __future__ import annotations

import json
import re
import zlib
from pathlib import Path

ITEMS = [  # id, weight, label, fix
    ("own_voice", 30, "Your own voice take (your point of view on the moment)",
     "Record 5 to 10 seconds on why this moment matters and run: clipengine take RUN clip_NN --audio my_take.m4a"),
    ("context", 15, "Context for the viewer (hook overlay, context card or your take)",
     "Turn on the hook overlay (--hook-overlay) or a series context card"),
    ("fresh_trim", 15, "A cut nobody posted from you before (new trim of this moment)",
     "Re-trim it: clipengine accounts RUN clip_NN gives each account its own sentence-boundary cut"),
    ("fresh_hook", 10, "A hook line you have not used on this moment before",
     "Pick another hook on the review page or write your own"),
    ("captions", 10, "Burned-in captions written for this clip", "Keep captions on (the brief may require them)"),
    ("reframed", 10, "Reframed for vertical (tracked speaker, split or facecam), not a letterboxed re-upload",
     "Use layout track or split instead of fit"),
    ("deep_cut", 10, "A moment other clippers are less likely to post",
     "Prefer DEEP CUT picks; crowded SPRINT moments need to go out first"),
]
TRIM_SAME = 0.92   # IoU at or above this = the same cut
MOMENT_SAME = 0.5  # IoU at or above this = the same moment


def iou(a0: float, a1: float, b0: float, b1: float) -> float:
    inter = max(0.0, min(a1, b1) - max(a0, b0))
    union = max(a1, b1) - min(a0, b0)
    return inter / union if union > 0 else 0.0


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def prior_renders(con, source: str, s0: float, s1: float, exclude_run: str | None = None) -> list[dict]:
    """Earlier ledger renders of the same moment (same source, time overlap >= MOMENT_SAME), other runs only."""
    if con is None:
        return []
    rows = con.execute("SELECT * FROM clips WHERE source = ?", (source,)).fetchall()
    out = []
    for r in rows:
        r = dict(r)
        if exclude_run and r.get("run_dir") == exclude_run:
            continue
        if r.get("start_s") is None or r.get("end_s") is None:
            continue
        ov = iou(s0, s1, r["start_s"], r["end_s"])
        if ov >= MOMENT_SAME:
            r["iou"] = round(ov, 3)
            out.append(r)
    return out


def check(row: dict, prior: list[dict] | None = None, campaign: str | None = None) -> dict:
    """Originality checklist for one rendered clip row (scores.json). Returns {score 0-100, level, items, warnings}."""
    prior = prior or []
    s0, s1 = row.get("source_start", 0.0), row.get("source_end", 0.0)
    segs = row.get("layout") or []
    layouts = {s.get("layout") for s in segs}
    hook = _norm(row.get("title"))
    same_cut = [p for p in prior if iou(s0, s1, p["start_s"], p["end_s"]) >= TRIM_SAME]
    same_hook = [p for p in prior if hook and _norm(p.get("hook_text")) == hook]
    crowd = row.get("crowd") or {}
    ok = {
        "own_voice": bool(row.get("take")),
        "context": bool(row.get("hook")) or bool(row.get("card")) or bool(row.get("take")),
        "fresh_trim": not same_cut,
        "fresh_hook": not same_hook,
        "captions": bool(row.get("ass")),
        "reframed": bool(layouts) and not layouts <= {"fit"},
        "deep_cut": crowd.get("lane") == "deep" if crowd else None,
    }
    items, score, total = [], 0, 0
    for k, w, label, fix in ITEMS:
        v = ok[k]
        if v is None:  # unknown (crowd avoidance was off): count half
            score += w / 2
        elif v:
            score += w
        total += w
        items.append({"id": k, "ok": v, "weight": w, "label": label, "fix": None if v else fix})
    score = round(100 * score / total)
    warnings = []
    other_campaign = [p for p in same_cut if campaign and p.get("campaign") and p["campaign"] != campaign]
    if other_campaign:
        warnings.append(f"This exact cut was already rendered for campaign '{other_campaign[0]['campaign']}'. "
                        "Campaigns reject an edit reused across campaigns: re-trim it or record a new take.")
    elif same_cut:
        warnings.append(f"You rendered this same cut {len(same_cut)} time(s) before. Post each cut once, on one account.")
    level = "original" if score >= 70 else ("thin" if score >= 45 else "re-upload risk")
    return {"score": score, "level": level, "items": items, "warnings": warnings,
            "prior_same_moment": len(prior), "prior_same_cut": len(same_cut)}


# ---------------------------------------------------------------- per-account unique cuts

PRESET_ROTATION = ("hormozi", "pill", "clean", "lime", "cine", "oneword", "default")
POSITIONS = ("bottom", "middle")


def boundaries(words: list[dict], start: float, end: float) -> tuple[list[float], list[float]]:
    """Possible new starts (first word after a sentence end) and new ends (sentence ends + small tail),
    relative to the clip start, inside the clip."""
    ws = [w for w in words if start - 0.01 <= w["start"] <= end + 0.01]
    starts, ends = [0.0], [round(end - start, 2)]
    for a, b in zip(ws, ws[1:]):
        if re.search(r"[.!?]['\")]*$", a["word"].strip()):
            starts.append(round(max(0.0, b["start"] - 0.12 - start), 2))
            ends.append(round(min(end, a["end"] + 0.3) - start, 2))
    return sorted(set(starts)), sorted(set(ends))


def _distinct(cut, chosen, min_diff):
    return all(abs(cut[0] - c[0]) >= min_diff or abs(cut[1] - c[1]) >= min_diff for c in chosen)


def plan_cuts(words: list[dict], start: float, end: float, k: int, min_len: float, min_diff: float = 1.0) -> list:
    """k (trim_start, new_length) cuts of one clip, each different from the others by >= min_diff seconds at the
    start or the end, all at sentence boundaries when there are any. Cut 0 is the original."""
    L = end - start
    starts, ends = boundaries(words, start, end)
    starts = [s for s in starts if s <= L * 0.45]
    ends = [e for e in ends if e >= L * 0.55]
    combos = [(s, e) for s in starts for e in ends if e - s >= min_len]
    combos.sort(key=lambda c: -(c[1] - c[0]))   # longer (fuller) cuts first
    chosen = [(0.0, round(L, 2))]
    for c in combos:
        if len(chosen) >= k:
            break
        if _distinct(c, chosen, min_diff):
            chosen.append(c)
    # no sentence boundaries left: shave word-aligned seconds off alternately at the start and the end
    step = 0
    wstarts = [round(w["start"] - start, 2) for w in words if start < w["start"] < end]
    while len(chosen) < k and step < 12:
        step += 1
        cut = min(L - min_len, 1.2 * step)
        if cut <= 0:
            break
        if step % 2:
            s = next((x for x in wstarts if x >= cut), cut)
            c = (round(s, 2), round(L, 2))
        else:
            c = (0.0, round(L - cut, 2))
        if c[1] - c[0] >= min_len and _distinct(c, chosen, min_diff):
            chosen.append(c)
    return chosen[:k]


def account_edits(row: dict, words: list[dict], accounts: list[str], min_len: float = 15.0,
                  base_preset: str | None = None) -> list[dict]:
    """One clipedit edit dict per account. Account 0 keeps the original cut and look; every other account gets its
    own trim, caption preset and position, hook line and zoom setting. Deterministic per (clip, account)."""
    cuts = plan_cuts(words, row["start"], row["end"], len(accounts), min_len)
    hooks = [o["text"] for o in (row.get("hook_options") or []) if o.get("text")]
    if row.get("title") and row["title"] not in hooks:
        hooks.insert(0, row["title"])
    base_preset = (base_preset or ((row.get("caption_overrides") or {}).get("_preset"))
                   or (row.get("variant") or {}).get("caption_style") or "default")
    presets = [p for p in PRESET_ROTATION if p != base_preset]
    out = []
    for i, acct in enumerate(accounts):
        if i == 0:
            out.append({"account": acct, "edits": {}, "cut": [0.0, cuts[0][1]]})
            continue
        h = zlib.crc32(f"{row.get('name', '')}|{acct}".encode())
        cut = cuts[i] if i < len(cuts) else cuts[-1]
        e = {"caption_preset": presets[(h + i) % len(presets)], "caption_position": POSITIONS[i % 2],
             "punch_ins": bool(i % 2)}
        if cut[0] > 0:
            e["trim_start"] = cut[0]
        if cut[1] < row["end"] - row["start"] - 0.05:
            e["end_at"] = cut[1]
        if len(hooks) > 1:
            e["hook_text"] = hooks[i % len(hooks)]
            e["hook_overlay"] = True
        out.append({"account": acct, "edits": e, "cut": list(cut), "same_as_original": i >= len(cuts)})
    return out


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_") or "account"


def export_accounts(run_dir: Path, clip: str, accounts: list[str], render: bool = True) -> list[dict]:
    """Render one unique version of `clip` per account into clips/accounts/<account>/<clip>.mp4 and record the plan
    in scores.json (row['account_exports'])."""
    from . import clipedit as CE
    from .edit import _brief
    from .util import write_json
    run_dir = Path(run_dir)
    d = json.loads((run_dir / "scores.json").read_text())
    row = CE._find(d, clip)
    opts = d.get("render_opts") or {}
    brief = _brief(d)
    st = CE._state(row, opts)
    st0 = dict(st, start=row["start"], end=row["end"])  # plans start from the original cut
    words = CE._clip_words(row, st0)
    plans = account_edits(row, words, accounts, float(brief["clip"].get("min_seconds", 15)))
    name = Path(row["path"]).stem
    for p in plans:
        out = run_dir / "clips" / "accounts" / _safe(p["account"]) / f"{name}.mp4"
        p["path"] = str(out)
        if p.get("same_as_original"):
            p["note"] = "not enough distinct cuts in this clip for another account; skip posting it there"
        if render:
            out.parent.mkdir(parents=True, exist_ok=True)
            if not p["edits"]:
                import shutil
                shutil.copyfile(row["path"], out)
            else:
                CE.render_state(d, row, CE.new_state(st0, p["edits"]), out, brief, opts)
    row["account_exports"] = plans
    write_json(run_dir / "scores.json", d)
    if render:
        _ledger_accounts(row, plans)
    return plans


def _ledger_accounts(row: dict, plans: list[dict]) -> None:
    """Record each account's cut in the results ledger (when there is one), tagged with the account, so the smarter
    mix can learn per account. The ledger's newest match wins for a bare file name, so posts are credited right."""
    try:
        from . import ledger as LG
        if not LG.db_path().exists():
            return
        con = LG.connect()
        try:
            take = ((row.get("take") or {}).get("mode")) or "none"
            for p in plans:
                if p.get("same_as_original"):
                    continue
                cut = p.get("cut") or [row["start"], row["end"]]
                LG.add_version(con, str(row["path"]), str(p["path"]), account=p["account"], take_mode=take,
                               duration=round(float(cut[1]) - float(cut[0]), 2))
        finally:
            con.close()
    except Exception:
        pass


def recheck(row: dict, d: dict, run_dir: Path) -> dict:
    """Recompute one row's originality after an edit, still counting earlier renders from the ledger (read only:
    no ledger file means nothing to compare against)."""
    con = None
    try:
        from . import ledger as LG
        if LG.db_path().exists():
            con = LG.connect()
    except Exception:
        con = None
    try:
        prior = prior_renders(con, d.get("source_id") or "", row.get("source_start", 0), row.get("source_end", 0),
                              exclude_run=str(Path(run_dir).resolve()))
    except Exception:
        prior = []
    finally:
        if con is not None:
            con.close()
    row["originality"] = check(row, prior, d.get("campaign"))
    return row["originality"]


def annotate_run(run_dir: Path, con=None) -> list[dict]:
    """Recompute row['originality'] for every clip of a run (uses the ledger when given)."""
    from .util import write_json
    run_dir = Path(run_dir)
    d = json.loads((run_dir / "scores.json").read_text())
    for row in d["clips"]:
        prior = prior_renders(con, d.get("source_id") or "", row.get("source_start", 0), row.get("source_end", 0),
                              exclude_run=str(run_dir))
        row["originality"] = check(row, prior, d.get("campaign"))
    write_json(run_dir / "scores.json", d)
    return [r["originality"] for r in d["clips"]]
