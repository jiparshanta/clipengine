"""Dry run of the smarter mix on a FAKE world (`clipengine mix demo`). Separate demo ledger; nothing real is touched.

The fake world has three accounts that want different things, so you can watch the mix find them:

    main   TikTok      short clips do best (x1.5), long ones badly (x0.7)
    alt    YouTube     long clips do best (x1.35)
    reels  Instagram   short and mid about even, long worse
    every account      deep cuts beat crowded sprint moments (x1.25); a take after the clip (post) beats the rest

Payouts follow a campaign's rules: $0 below 5,000 views, $1.20 per 1,000 views above, at most $25 a clip.
Each round every account gets 4 clips. The same moments and luck are replayed for a "fixed" policy that never
learns (the run's usual length spread, ~30 % sprint, takes recorded before the clip half the time), so the
difference in money is down to the mix alone.
"""
from __future__ import annotations

import random

from . import ledger as L, mix as M

ACCOUNTS = {"main": "tiktok", "alt": "youtube", "reels": "instagram"}
TRUTH = {
    "length_bucket": {"main": {"short": 1.5, "mid": 1.0, "long": 0.7},
                      "alt": {"short": 0.9, "mid": 1.0, "long": 1.35},
                      "reels": {"short": 1.15, "mid": 1.1, "long": 0.8}},
    "lane": {"sprint": 1.0, "deep": 1.25},
    "take_mode": {"none": 1.0, "pre": 1.1, "post": 1.4, "over": 0.95},
}
SECONDS = {"short": 26, "mid": 41, "long": 62}
FLOOR, RATE, CAP = 5000, 1.20, 25.0
FIXED_LENGTHS = ["short", "mid", "mid", "long"]   # what a plain run tends to produce


def payout(views: int) -> float:
    return 0.0 if views < FLOOR else round(min(CAP, views / 1000 * RATE), 2)


def _world_views(acct: str, choice: dict, moment_q: float, noise: float) -> int:
    m = TRUTH["length_bucket"][acct][choice["length_bucket"]] * TRUTH["lane"][choice["lane"]] \
        * TRUTH["take_mode"][choice["take_mode"]]
    return int(6000 * moment_q * m * noise)


def _choices(policy: str, con, acct: str, rd: int, rng: random.Random, per: int) -> list[dict]:
    if policy == "fixed":
        sprint = round(per * 0.3)
        return [{"length_bucket": FIXED_LENGTHS[i % len(FIXED_LENGTHS)], "lane": "sprint" if i < sprint else "deep",
                 "take_mode": "pre" if rng.random() < 0.5 else "none"} for i in range(per)]
    plan = M.plan_run(L.latest(con), per, campaign="demo", account=acct, seed=rd * 101 + list(ACCOUNTS).index(acct))
    if not plan["active"]:   # before there is enough data, the mix leaves runs as they were
        return _choices("fixed", con, acct, rd, rng, per)
    sprint = plan["sprint_max"] if plan["sprint_max"] is not None else round(per * 0.3)
    take = plan["take_mode"] or "pre"
    return [{"length_bucket": plan["lengths"][i], "lane": "sprint" if i < sprint else "deep",
             "take_mode": take if rng.random() < 0.5 else "none"} for i in range(per)]


def run(db_mix: str, db_fixed: str, rounds: int = 10, per: int = 4, seed: int = 5) -> dict:
    cons = {"mix": L.connect(db_mix), "fixed": L.connect(db_fixed)}
    money = {"mix": [], "fixed": []}
    history = []
    for rd in range(rounds):
        world = random.Random(seed * 1000 + rd)       # same moments and luck for both policies
        luck = [(world.lognormvariate(0, 0.7), world.lognormvariate(0, 0.3)) for _ in range(len(ACCOUNTS) * per)]
        row = {"round": rd + 1}
        for policy, con in cons.items():
            prng = random.Random(seed * 7 + rd * 31)   # same draws for both until the mix steers
            earned, k = 0.0, 0
            picks = {a: [] for a in ACCOUNTS}
            for acct, plat in ACCOUNTS.items():
                for i, ch in enumerate(_choices(policy, con, acct, rd, prng, per)):
                    q, noise = luck[k]
                    k += 1
                    v = _world_views(acct, ch, q, noise)
                    p = payout(v)
                    cid = L.add_clip(con, path=f"/fake/{policy}/r{rd:02d}/{acct}_{i}.mp4", source="fake", campaign="demo",
                                     moment_id=f"r{rd}{acct}{i}", duration=SECONDS[ch["length_bucket"]], hook_text="demo",
                                     lane=ch["lane"], take_mode=ch["take_mode"], account=acct, platform=plat,
                                     url=f"https://example.invalid/{policy}/r{rd}/{acct}/{i}", posted_at=L.now())
                    L.add_result(con, cid, views=v, payout=p, source="fake")
                    earned += p
                    picks[acct].append(ch)
            money[policy].append(round(earned, 2))
            if policy == "mix":
                n = sum(len(v) for v in picks.values())
                row["main_short_%"] = round(100 * sum(c["length_bucket"] == "short" for c in picks["main"]) / per)
                row["alt_long_%"] = round(100 * sum(c["length_bucket"] == "long" for c in picks["alt"]) / per)
                row["deep_%"] = round(100 * sum(c["lane"] == "deep" for v in picks.values() for c in v) / n)
                row["take_post_%"] = round(100 * sum(c["take_mode"] == "post" for v in picks.values() for c in v)
                                           / max(1, sum(c["take_mode"] != "none" for v in picks.values() for c in v)))
        row["mix_$"], row["fixed_$"] = money["mix"][-1], money["fixed"][-1]
        history.append(row)
    rep = M.report(L.latest(cons["mix"]), campaign="demo")
    for c in cons.values():
        c.close()
    return {"history": history, "total_mix": round(sum(money["mix"]), 2), "total_fixed": round(sum(money["fixed"]), 2),
            "report": rep}


def table(rows: list[dict]) -> str:
    cols = list(rows[0])
    w = {c: max(len(c), *(len(str(r[c])) for r in rows)) for c in cols}
    out = ["  ".join(c.rjust(w[c]) for c in cols)]
    out += ["  ".join(str(r[c]).rjust(w[c]) for c in cols) for r in rows]
    return "\n".join(out)


def text(res: dict) -> str:
    up = (res["total_mix"] / res["total_fixed"] - 1) * 100 if res["total_fixed"] else 0
    return "\n".join([
        "FAKE world: main (TikTok) wants short clips, alt (YouTube) wants long ones, reels (Instagram) short/mid;",
        "deep cuts beat sprint moments everywhere; a take after the clip beats the other take styles.",
        "The mix stays out of the way until 8 clips have results, then learns per account.", "",
        table(res["history"]), "",
        f"Total payout over {len(res['history'])} rounds: mix ${res['total_mix']:.2f} vs fixed ${res['total_fixed']:.2f} "
        f"({up:+.0f} %)", "", M.format_report(res["report"])])
