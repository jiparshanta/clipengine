"""Thompson-sampling bandit over clip features, learned from the results ledger.

One Beta-Bernoulli Thompson sampler (mabwiser) per feature dimension (factored, so ~5x fewer clips are
needed than one bandit over every combination). The reward is a paired comparison:

* the dimension(s) where two variants of the same moment differ: the one with more views wins (1), the
  other 0; a tie gives nothing. This cancels the "the moment itself was good" effect.
* every other dimension (and clips without a scored sibling): 1 if views beat the campaign median.

suggest() samples each dimension (explore/exploit) and returns two variant specs that differ in the
dimension we are least sure about, so every posted pair is also an experiment.
"""
from __future__ import annotations

import random
from statistics import median

from . import hook_formats as HF, ledger as L

ARMS = {
    "hook_style": ["name+number", "question", "contrarian", "statement"],
    "start_mode": ["picked", "late"],
    "length_mode": ["full", "trim"],
    "caption_style": ["default", "hormozi", "pill", "oneword"],
    "context_card": ["none", "series"],
    # last: many arms, so it does not monopolize the B-flip while the smaller dims are still unknown
    "hook_format": HF.ids(),
}
DEFAULT = {"hook_style": "name+number", "hook_format": HF.NONE, "start_mode": "picked", "length_mode": "full",
           "caption_style": "default", "context_card": "none"}


def rewards(rows: list[dict]) -> list[tuple[dict, dict]]:
    """[(clip_row, {dim: 0|1})] from latest stats; rows without views are ignored.

    For a dimension where a clip DIFFERS from its scored sibling (same moment), the reward is the paired
    comparison (more views = 1, tie = no reward): a clean A/B test of that dimension. For dimensions both
    variants share, the reward is whether the clip beat the campaign median (noisier, but still signal)."""
    scored = [r for r in rows if r.get("views") is not None]
    by_moment: dict[str, list] = {}
    for r in scored:
        if r.get("moment_id"):
            by_moment.setdefault(r["moment_id"], []).append(r)
    vs_by_campaign: dict = {}
    for r in scored:
        vs_by_campaign.setdefault(r.get("campaign"), []).append(r["views"])
    med_all = median([r["views"] for r in scored]) if scored else 0
    out = []
    for r in scored:
        vs = vs_by_campaign.get(r.get("campaign")) or []
        ref = median(vs) if len(vs) >= 3 else med_all
        base = int(r["views"] > ref)
        sib = [s for s in by_moment.get(r.get("moment_id"), []) if s["id"] != r["id"]] if r.get("moment_id") else []
        ys = {}
        for dim in ARMS:
            diff = [s for s in sib if s.get(dim) != r.get(dim)]
            if diff:
                other = max(s["views"] for s in diff)
                if r["views"] != other:
                    ys[dim] = int(r["views"] > other)
            else:
                ys[dim] = base
        out.append((r, ys))
    return out


def _counts(data, dim: str, arms) -> dict:
    st = {a: [0, 0] for a in arms}
    for r, ys in data:
        if r.get(dim) in st and dim in ys:
            st[r[dim]][0] += 1
            st[r[dim]][1] += ys[dim]
    return st


def beliefs(con=None, rows: list[dict] | None = None) -> dict:
    """Per dimension and arm: trials, wins, posterior mean (1+w)/(2+n), and P(this arm is best) estimated
    by 4000 posterior draws."""
    rows = rows if rows is not None else L.latest(con)
    data = rewards(rows)
    rng = random.Random(7)
    out = {}
    for dim, arms in ARMS.items():
        st = _counts(data, dim, arms)
        best = {a: 0 for a in arms}
        for _ in range(4000):
            draws = {a: rng.betavariate(1 + w, 1 + n - w) for a, (n, w) in st.items()}
            best[max(draws, key=draws.get)] += 1
        out[dim] = [{"arm": a, "trials": n, "wins": w, "mean": round((1 + w) / (2 + n), 3),
                     "p_best": round(best[a] / 4000, 3)} for a, (n, w) in st.items()]
        out[dim].sort(key=lambda x: -x["p_best"])
    return {"n_rewards": len(data), "dims": out}


def suggest(con=None, rows: list[dict] | None = None, seed: int | None = None, allowed: dict | None = None) -> list[dict]:
    """Two variant specs for the next moment. A = Thompson sample on every dimension. B = A with the most
    uncertain dimension (highest p_best entropy) switched to that dimension's runner-up sample."""
    rows = rows if rows is not None else L.latest(con)
    data = rewards(rows)
    seed = random.randrange(1 << 30) if seed is None else seed
    allowed = allowed or {}
    a, second = {}, {}
    rng = random.Random(seed)
    for dim, arms in ARMS.items():
        arms = [x for x in arms if x in allowed.get(dim, arms)] or arms
        st = _counts(data, dim, arms)
        if any(n for n, _ in st.values()):
            # mabwiser Thompson sampling: one posterior draw per arm, pick the max
            from mabwiser.mab import MAB, LearningPolicy
            mab = MAB(arms, LearningPolicy.ThompsonSampling(), seed=rng.randrange(1 << 30))
            pairs = [(r[dim], ys[dim]) for r, ys in data if r.get(dim) in st and dim in ys]
            mab.fit([d for d, _ in pairs], [y for _, y in pairs])
            exp = mab.predict_expectations()   # sampled values, one per arm
        else:
            exp = {x: rng.random() for x in arms}
        order = sorted(arms, key=lambda x: -exp[x])
        a[dim] = order[0]
        second[dim] = order[1] if len(order) > 1 else order[0]
    bl = beliefs(rows=rows)["dims"]

    def unsure(dim):
        # Scale by the uniform-prior ceiling (1 - 1/n) so an 11-arm dim with no
        # leader is not treated as more unknown than a 2-arm dim at 50/50.
        arms = allowed.get(dim) or ARMS[dim]
        ps = [x["p_best"] for x in bl[dim] if x["arm"] in arms]
        if not ps:
            return 0.0
        prior = 1.0 / len(ps)
        return (1 - max(ps)) / (1 - prior) if prior < 1 else 0.0
    dims = [d for d in ARMS if second[d] != a[d]]
    flip = max(dims, key=unsure) if dims else None
    b = dict(a)
    if flip:
        b[flip] = second[flip]
    return [dict(a, variant_id="A"), dict(b, variant_id="B", tests=flip)]
