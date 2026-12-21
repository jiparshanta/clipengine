"""Smarter mix: learn which clip length, lane and voice-take style earn the most, then lean future runs toward them.

bandit.py tests one setting at a time with A/B variants (hook style, caption, card...). This module learns the three
choices that shape a whole run, from every clip in the ledger that has results:

    length_bucket  short (<= 30 s) | mid (30-50 s) | long (> 50 s)
    lane           sprint (a crowded moment, posted fast) | deep (a deep cut other clippers miss)
    take_mode      none | pre | post | over (your own voice take, see take.py)

How a clip is scored ("did it earn?")
* Money first. Within one campaign on one platform, when most scored clips have a payout, a clip is scored by where
  its payout ranks in that group (0 = the worst, 1 = the best, ties share a rank, so all the $0 clips under the
  floor rank together at the bottom). Otherwise views stand in for money. A rank uses more of the signal than
  "beat the median" and is not thrown by one viral outlier.
* Two files of the same moment on the same platform that differ in a choice (the clip and its take version) are a
  clean comparison: the one that earned more wins that choice, whatever the medians say.

How it learns
* One Beta Thompson sampler per choice, fed the scores above as fractional wins.
* Partial pooling: an account (or a campaign) starts from what all your clips say, worth POOL clips of evidence,
  and its own results move it from there. One lucky clip on a new account does not flip its mix.
* "Views vs usual" (lift) is the typical views of an arm against the typical views (geometric mean) of its own
  campaign and platform, shrunk toward the wider level the same way, so x1.30 means about 30 % more views than your
  usual there.

How it shifts the next run (only once MIN_SCORED clips have results, and never with CLIPENGINE_MIX=0)
* Each clip slot draws its length from the posteriors, so a winning length gets most slots and the others still get
  tried now and then. A slot that draws a shorter length trims the clip at a sentence end (never below the brief's
  minimum); a clip is never stretched.
* The sprint / deep split: each slot draws a lane; the number of sprint draws becomes the portfolio's sprint quota.
* The take command's default mode (auto) draws pre, post or over the same way.
* The payout planner multiplies a clip's expected views on an account by how its length and lane do there.

Stdlib only; nothing here posts, signs in or calls a model.
"""
from __future__ import annotations

import math
import os
import random

DIMS = {
    "length_bucket": ["short", "mid", "long"],
    "lane": ["sprint", "deep"],
    "take_mode": ["none", "pre", "post", "over"],
}
LABELS = {
    "length_bucket": "Clip length",
    "lane": "Lane",
    "take_mode": "Your voice take",
    "short": "short (30 s or less)", "mid": "mid (30 to 50 s)", "long": "long (over 50 s)",
    "sprint": "sprint (crowded, post fast)", "deep": "deep cut",
    "none": "no take", "pre": "take before", "post": "take after", "over": "take over the opening",
}
BUCKET_MAX = {"short": 30.0, "mid": 50.0, "long": None}
MIN_SCORED = 8        # scored clips before the mix changes a run
POOL = 6.0            # clips of evidence a narrower scope borrows from the wider one
LIFT_K = 4.0          # same, for the views-vs-usual multiplier
PAYOUT_SHARE = 0.6    # share of a group's scored clips with a payout before money is the yardstick
SPRINT_CAP = 0.6      # at most this share of a run's slots go to crowded moments
DRAWS = 2000


def enabled() -> bool:
    return os.environ.get("CLIPENGINE_MIX", "1").strip().lower() not in {"0", "false", "no", "off"}


def _bucket(r: dict) -> str | None:
    if r.get("length_bucket") in DIMS["length_bucket"]:
        return r["length_bucket"]
    d = r.get("duration")
    if d is None:
        return None
    return "short" if d <= 30 else ("mid" if d <= 50 else "long")


def _norm(r: dict) -> dict:
    r = dict(r)
    r["length_bucket"] = _bucket(r)
    r["take_mode"] = r.get("take_mode") or "none"
    if r.get("lane") not in DIMS["lane"]:
        r["lane"] = None
    return r


def _scored(rows: list[dict]) -> list[dict]:
    return [_norm(r) for r in rows if r.get("views") is not None or r.get("payout") is not None]


def rewards(rows: list[dict]) -> list[tuple[dict, dict]]:
    """[(row, {dim: reward 0..1})] for every clip with results. Adds row['basis'] ('payout' | 'views'), row['value'] and
    row['ref_views'] (typical views of its campaign + platform, the 'usual' for lift)."""
    scored = _scored(rows)
    groups: dict = {}
    for r in scored:
        groups.setdefault((r.get("campaign"), r.get("platform")), []).append(r)
    all_views = [r["views"] for r in scored if r.get("views") is not None]
    typ_all = _typical(all_views)
    out = []
    for key, g in groups.items():
        paid = [r for r in g if r.get("payout") is not None]
        basis = "payout" if len(g) >= 3 and len(paid) >= PAYOUT_SHARE * len(g) else "views"
        use = paid if basis == "payout" else [r for r in g if r.get("views") is not None]
        vals = [r["payout"] if basis == "payout" else r["views"] for r in use]
        ranks = _pct_rank(vals) if len(vals) >= 3 else [None] * len(vals)
        gv = [r["views"] for r in g if r.get("views") is not None]
        ref_views = _typical(gv) if len(gv) >= 3 else typ_all
        for r, v, rk in zip(use, vals, ranks):
            if rk is None and basis == "views" and len(all_views) >= 3:   # small group: rank among all clips
                rk = sum((x < v) + 0.5 * (x == v) for x in all_views) / len(all_views) - 0.5 / len(all_views)
                rk = max(0.0, min(1.0, rk * len(all_views) / max(1, len(all_views) - 1)))
            r["basis"], r["value"], r["ref_views"], r["_rank"] = basis, v, ref_views, rk
    by_moment: dict = {}
    for r in scored:
        if r.get("moment_id") and "value" in r:
            by_moment.setdefault((r["moment_id"], r.get("platform")), []).append(r)
    for r in scored:
        if "value" not in r or r["_rank"] is None:
            continue
        base = round(r["_rank"], 4)
        sib = [s for s in by_moment.get((r.get("moment_id"), r.get("platform")), []) if s is not r] \
            if r.get("moment_id") else []
        ys = {}
        for dim in DIMS:
            if r.get(dim) is None:
                continue
            diff = [s for s in sib if s.get(dim) is not None and s.get(dim) != r.get(dim)]
            if diff:
                mine, other = _pair(r, max(diff, key=lambda s: _pair(s, r)[0]))
                if mine != other:
                    ys[dim] = int(mine > other)
            else:
                ys[dim] = base
        out.append((r, ys))
    return out


def _typical(views: list[float]) -> float:
    """Typical views: the geometric mean, so 'vs usual' multipliers of all options average out to about x1."""
    if not views:
        return 0.0
    return math.exp(sum(math.log(v + 1.0) for v in views) / len(views)) - 1.0


def _pct_rank(vals: list[float]) -> list[float]:
    """0 for the lowest value, 1 for the highest; ties share the mean rank."""
    n = len(vals)
    order = sorted(range(n), key=lambda i: vals[i])
    out = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        for k in range(i, j + 1):
            out[order[k]] = (i + j) / 2 / (n - 1)
        i = j + 1
    return out


def _pair(a: dict, b: dict) -> tuple[float, float]:
    """Compare two files of one moment: by payout when both have one and either is above $0, else by views."""
    if a.get("payout") is not None and b.get("payout") is not None and (a["payout"] or b["payout"]):
        return a["payout"], b["payout"]
    return float(a.get("views") or 0), float(b.get("views") or 0)


# ---------------------------------------------------------------- scopes and posteriors
def chain(campaign: str | None = None, account: str | None = None) -> list[dict]:
    """Broad to narrow: everything, then the campaign, then the account (inside the campaign when both are given)."""
    out = [{}]
    if campaign:
        out.append({"campaign": campaign})
    if account:
        out.append(dict(out[-1], account=account))
    return out


def _match(r: dict, f: dict) -> bool:
    return all(r.get(k) == v for k, v in f.items())


def posterior(data, dim: str, scopes: list[dict], arms: list[str] | None = None) -> dict:
    """{arm: {alpha, beta, n (narrowest scope), n_all, wins, lift, avg_views, avg_payout}} with partial pooling."""
    arms = arms or DIMS[dim]
    post = {a: [1.0, 1.0] for a in arms}
    lift = {a: 0.0 for a in arms}       # log lift
    stats = {}
    for i, f in enumerate(scopes):
        cnt = {a: [0, 0] for a in arms}
        logs = {a: [] for a in arms}
        rows = {a: [] for a in arms}
        for r, ys in data:
            a = r.get(dim)
            if a in cnt and dim in ys and _match(r, f):
                cnt[a][0] += 1
                cnt[a][1] += ys[dim]
                rows[a].append(r)
                if r.get("views") is not None and r.get("ref_views"):
                    logs[a].append(math.log((r["views"] + 1.0) / (r["ref_views"] + 1.0)))
        for a in arms:
            n, w = cnt[a]
            if i == 0:
                post[a] = [1.0 + w, 1.0 + n - w]
                lift[a] = sum(logs[a]) / (len(logs[a]) + LIFT_K)
            else:
                m = post[a][0] / sum(post[a])
                post[a] = [POOL * m + w, POOL * (1 - m) + n - w]
                lift[a] = (sum(logs[a]) + LIFT_K * lift[a]) / (len(logs[a]) + LIFT_K)
            vs = [r["views"] for r in rows[a] if r.get("views") is not None]
            ps = [r["payout"] for r in rows[a] if r.get("payout") is not None]
            stats[a] = {"n": n, "wins": w, "n_all": stats.get(a, {}).get("n_all", n),
                        "avg_views": round(sum(vs) / len(vs)) if vs else None,
                        "avg_payout": round(sum(ps) / len(ps), 2) if ps else None}
    return {a: dict(stats[a], alpha=round(post[a][0], 3), beta=round(post[a][1], 3),
                    lift=round(min(2.5, max(0.4, math.exp(lift[a]))), 2)) for a in arms}


def _p_best(post: dict, rng: random.Random) -> dict:
    best = {a: 0 for a in post}
    for _ in range(DRAWS):
        d = {a: rng.betavariate(p["alpha"], p["beta"]) for a, p in post.items()}
        best[max(d, key=d.get)] += 1
    return {a: round(best[a] / DRAWS, 3) for a in post}


def sample(post: dict, rng: random.Random, allowed: list[str] | None = None) -> str:
    arms = [a for a in post if not allowed or a in allowed] or list(post)
    d = {a: rng.betavariate(post[a]["alpha"], post[a]["beta"]) for a in arms}
    return max(d, key=d.get)


# ---------------------------------------------------------------- the next run
def plan_run(rows: list[dict], n: int, campaign: str | None = None, account: str | None = None,
             seed: int | None = None, data=None) -> dict:
    """The mix for a run of n clips: a length per slot, the sprint quota and the take mode to suggest.
    {'active': False, 'reason': ...} until there is enough data (then the run is exactly as before)."""
    data = rewards(rows) if data is None else data
    if not enabled():
        return {"active": False, "reason": "turned off (CLIPENGINE_MIX=0)"}
    if len(data) < MIN_SCORED:
        return {"active": False, "n_scored": len(data), "min_scored": MIN_SCORED,
                "reason": f"needs results on {MIN_SCORED} clips first ({len(data)} so far)"}
    rng = random.Random(random.randrange(1 << 30) if seed is None else seed)
    sc = chain(campaign, account)
    pl = posterior(data, "length_bucket", sc)
    pn = posterior(data, "lane", sc)
    pt = posterior(data, "take_mode", sc)
    lengths = [sample(pl, rng) for _ in range(max(0, n))]
    lane_known = sum(p["n_all"] for p in pn.values()) > 0
    sprint = None
    if lane_known and n > 0:
        sprint = min(sum(sample(pn, rng) == "sprint" for _ in range(n)), math.ceil(SPRINT_CAP * n))
    take_known = any(p["n_all"] for a, p in pt.items() if a != "none")
    take = sample(pt, rng, allowed=["pre", "post", "over"]) if take_known else None
    counts = {b: lengths.count(b) for b in DIMS["length_bucket"] if lengths.count(b)}
    why = ["lengths: " + ", ".join(f"{k} {v}" for k, v in counts.items())]
    if sprint is not None:
        why.append(f"lanes: {sprint} sprint, {n - sprint} deep")
    if take:
        why.append(f"suggested take: {take}")
    return {"active": True, "n_scored": len(data), "scope": {"campaign": campaign, "account": account},
            "lengths": lengths, "sprint_max": sprint, "take_mode": take, "why": "; ".join(why)}


def take_mode(rows: list[dict], campaign: str | None = None, account: str | None = None,
              seed: int | None = None, default: str = "pre") -> tuple[str, str]:
    """(mode, why) for `clipengine take --mode auto`."""
    data = rewards(rows)
    if not enabled() or len(data) < MIN_SCORED:
        return default, "not enough results yet, so the default"
    post = posterior(data, "take_mode", chain(campaign, account))
    if not any(p["n_all"] for a, p in post.items() if a != "none"):
        return default, "no takes with results yet, so the default"
    m = sample(post, random.Random(seed), allowed=["pre", "post", "over"])
    return m, f"learned from {sum(p['n_all'] for p in post.values())} clips (x{post[m]['lift']:.2f} views vs usual)"


def apply_length(c: dict, sents: list[dict], bucket: str, min_len: float) -> tuple[float, float, str]:
    """Trim pick c to the slot's length at a sentence end. Returns (start, end, bucket actually used)."""
    from . import variants as VR
    start, end = c["start"], c["end"]
    mx = BUCKET_MAX.get(bucket)
    if mx and end - start > mx:
        start, end, _, lm = VR.window(c, sents, {"length_mode": "trim"}, min_len, trim_to=mx)
    d = end - start
    return start, end, ("short" if d <= 30 else ("mid" if d <= 50 else "long"))


def fit(data, account: str | None, length_bucket: str | None, lane: str | None) -> float:
    """Views multiplier for a clip of this length and lane on this account (1.0 without enough data)."""
    if not data or len(data) < MIN_SCORED or not enabled():
        return 1.0
    sc = chain(None, account)
    f = 1.0
    if length_bucket in DIMS["length_bucket"]:
        f *= posterior(data, "length_bucket", sc)[length_bucket]["lift"]
    if lane in DIMS["lane"]:
        f *= posterior(data, "lane", sc)[lane]["lift"]
    return round(min(2.0, max(0.5, f)), 3)


# ---------------------------------------------------------------- what it learned (CLI + UI)
def report(rows: list[dict], campaign: str | None = None, account: str | None = None, n: int = 6,
           seed: int = 11) -> dict:
    data = rewards(rows)
    rng = random.Random(seed)
    sc = chain(campaign, account)
    dims = {}
    for dim in DIMS:
        post = posterior(data, dim, sc)
        pb = _p_best(post, rng)
        arms = [dict(post[a], arm=a, label=LABELS[a], p_best=pb[a], mean=round(post[a]["alpha"] / (post[a]["alpha"] + post[a]["beta"]), 3))
                for a in DIMS[dim]]
        arms.sort(key=lambda x: -x["p_best"])
        dims[dim] = {"label": LABELS[dim], "arms": arms, "clips": sum(x["n"] for x in arms)}
    accounts = sorted({r.get("account") for r, _ in data if r.get("account")})
    campaigns = sorted({r.get("campaign") for r, _ in data if r.get("campaign")})
    per_account = []
    for acct in accounts:
        line = {"account": acct, "clips": sum(1 for r, _ in data if r.get("account") == acct)}
        for dim in DIMS:
            post = posterior(data, dim, chain(campaign, acct))
            pb = _p_best(post, rng)
            top = max(pb, key=pb.get)
            line[dim] = {"arm": top, "label": LABELS[top], "p_best": pb[top], "lift": post[top]["lift"]}
        per_account.append(line)
    bases = {}
    for r, _ in data:
        bases[r["basis"]] = bases.get(r["basis"], 0) + 1
    return {"n_scored": len(data), "min_scored": MIN_SCORED, "active": enabled() and len(data) >= MIN_SCORED,
            "scope": {"campaign": campaign, "account": account}, "basis": bases, "dims": dims,
            "accounts": accounts, "campaigns": campaigns, "per_account": per_account,
            "next": _preview(dims, len(data), n)}


def _shares(n: int, weights: dict) -> dict:
    """Split n slots by weight (largest remainder), so a 6-clip preview reads 4 / 1 / 1, not 3.6 / 1.3 / 1.1."""
    raw = {k: n * w for k, w in weights.items()}
    out = {k: int(v) for k, v in raw.items()}
    for k in sorted(raw, key=lambda k: -(raw[k] - out[k]))[: n - sum(out.values())]:
        out[k] += 1
    return out


def _preview(dims: dict, n_scored: int, n: int) -> dict:
    """What a run of n clips will look like on average: each option gets slots in proportion to its chance of
    earning the most (a real run draws them, so it varies a little around this)."""
    if not enabled():
        return {"active": False, "reason": "turned off (CLIPENGINE_MIX=0)"}
    if n_scored < MIN_SCORED:
        return {"active": False, "reason": f"needs results on {MIN_SCORED} clips first ({n_scored} so far)"}
    pb = {dim: {a["arm"]: a["p_best"] for a in d["arms"]} for dim, d in dims.items()}
    ln = _shares(n, pb["length_bucket"])
    lengths = [b for b in DIMS["length_bucket"] for _ in range(ln[b])]
    sprint = None
    if dims["lane"]["clips"]:
        sprint = min(_shares(n, pb["lane"])["sprint"], math.ceil(SPRINT_CAP * n))
    takes = {a["arm"]: a for a in dims["take_mode"]["arms"] if a["arm"] != "none"}
    take = max(takes, key=lambda k: takes[k]["p_best"]) if any(t["n"] for t in takes.values()) else None
    return {"active": True, "lengths": lengths, "sprint_max": sprint, "take_mode": take,
            "why": "about " + ", ".join(f"{v} {k}" for k, v in ln.items() if v)
                   + (f"; {sprint} sprint, {n - sprint} deep" if sprint is not None else "")
                   + (f"; suggested take: {take}" if take else "")}


def format_report(rep: dict) -> str:
    sc = rep["scope"]
    where = " / ".join(x for x in (sc.get("campaign"), sc.get("account")) if x) or "all accounts and campaigns"
    lines = [f"Smarter mix: {rep['n_scored']} clips with results ({where})"]
    if rep["basis"]:
        lines.append("judged by " + ", ".join(f"{k} on {v}" for k, v in sorted(rep["basis"].items())))
    for dim, d in rep["dims"].items():
        lines += ["", f"{d['label']}  ({d['clips']} clips)",
                  f"  {'option':<26}{'clips':>6}{'avg views':>11}{'avg $':>8}{'vs usual':>10}{'P(best)':>9}"]
        for a in d["arms"]:
            lines.append(f"  {a['label']:<26}{a['n']:>6}{(a['avg_views'] if a['avg_views'] is not None else '-'):>11}"
                         f"{(('%.2f' % a['avg_payout']) if a['avg_payout'] is not None else '-'):>8}"
                         f"{'x%.2f' % a['lift']:>10}{a['p_best']:>9.2f}")
    if rep["per_account"]:
        lines += ["", "By account (leader, P(best), views vs usual)"]
        for p in rep["per_account"]:
            lines.append(f"  {p['account']:<14}{p['clips']:>4} clips  " + "  ".join(
                f"{DIMS_SHORT[dim]}: {p[dim]['arm']} {p[dim]['p_best']:.2f} x{p[dim]['lift']:.2f}" for dim in DIMS))
    nx = rep["next"]
    lines += ["", "Next run: " + (nx["why"] if nx.get("active") else "unchanged, " + nx["reason"])]
    return "\n".join(lines)


DIMS_SHORT = {"length_bucket": "length", "lane": "lane", "take_mode": "take"}


def for_run(n: int, campaign: str | None, account: str | None = None, off: bool = False, seed: int | None = None,
            db=None) -> dict:
    """The mix for a pipeline run, read from the ledger (missing ledger or --no-mix: inactive, run unchanged)."""
    if off:
        return {"active": False, "reason": "turned off for this run (--no-mix)"}
    from . import ledger as L
    path = db or L.db_path()
    try:
        from pathlib import Path
        if not Path(path).exists():
            return {"active": False, "reason": "no results ledger yet"}
        con = L.connect(path)
        try:
            rows = L.latest(con)
        finally:
            con.close()
    except Exception as e:  # never let learning break a run
        return {"active": False, "reason": f"ledger unreadable ({type(e).__name__})"}
    return plan_run(rows, n, campaign, account, seed=seed)
