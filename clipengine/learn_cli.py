"""CLI for the learning loop: ledger, stat pulls, bandit beliefs, smarter mix, campaign scout, and dry-run demos."""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

from . import bandit as B, ledger as L, scout as S, stats_pull as P


def _table(rows: list[dict], cols: list[str]) -> str:
    w = {c: max(len(c), *(len(str(r.get(c, "") if r.get(c) is not None else "")) for r in rows)) if rows else len(c) for c in cols}
    out = ["  ".join(c.ljust(w[c]) for c in cols), "  ".join("-" * w[c] for c in cols)]
    for r in rows:
        out.append("  ".join(str(r.get(c) if r.get(c) is not None else "").ljust(w[c]) for c in cols))
    return "\n".join(out)


def print_beliefs(bl: dict) -> None:
    print(f"beliefs from {bl['n_rewards']} scored clips (P(best) = share of posterior draws where the arm wins)")
    for dim, arms in bl["dims"].items():
        print(f"  {dim}")
        for x in arms:
            bar = "#" * int(round(x["p_best"] * 30))
            print(f"    {x['arm']:<12} {x['wins']:>3}/{x['trials']:<3} mean {x['mean']:.2f}  P(best) {x['p_best']:.2f} {bar}")


def cmd_ledger(a) -> int:
    con = L.connect(a.db)
    if a.action == "add":
        cid = L.add_clip(con, path=a.path, source=a.source, campaign=a.campaign, hook_text=a.hook,
                         duration=a.duration, hook_style=a.hook_style, caption_style=a.caption_style,
                         context_card=a.context_card, start_mode="picked", length_mode="full", variant_id="A",
                         lane=a.lane, take_mode=a.take or "none", account=a.account)
        print(cid)
    elif a.action == "post":
        print(L.log_post(con, a.clip, a.url, a.platform, account=a.account))
    elif a.action == "stat":
        r = L.find_clip(con, a.clip)
        if not r:
            print(f"no clip matches {a.clip}", file=sys.stderr)
            return 1
        L.add_result(con, r["id"], a.views, a.watch_pct, a.likes, None, None, a.payout, "manual")
        print("ok")
    elif a.action == "import":
        text = sys.stdin.read() if a.csv == "-" else Path(a.csv).read_text()
        print(json.dumps(L.import_csv(con, text)))
    else:
        rows = L.latest(con, posted_only=not a.all)
        print(json.dumps(L.summary(con)))
        print(_table(rows, ["id", "account", "length_bucket", "lane", "take_mode", "variant_id", "hook_style",
                            "platform", "views", "watch_pct", "payout", "url"]))
    return 0


def cmd_mix(a) -> int:
    from . import mix as M
    if a.action == "demo":
        from . import mix_sim as MS
        d = Path(a.db or (Path(L.WORK) / "mix-demo"))
        d.mkdir(parents=True, exist_ok=True)
        dbs = [d / "mix.db", d / "fixed.db"]
        for x in dbs:
            x.unlink(missing_ok=True)
        print(MS.text(MS.run(str(dbs[0]), str(dbs[1]), a.rounds, seed=a.seed)))
        print(f"\n(demo ledgers in {d}; your real ledger was not touched)")
        return 0
    con = L.connect(a.db)
    rep = M.report(L.latest(con), a.campaign, a.account, n=a.n)
    print(json.dumps(rep, indent=1) if a.json else M.format_report(rep))
    return 0


def cmd_pull(a) -> int:
    con = L.connect(a.db)
    print(json.dumps(P.pull_all(con), indent=1))
    return 0


def cmd_bandit(a) -> int:
    con = L.connect(a.db)
    if a.action == "suggest":
        print(json.dumps(B.suggest(con, seed=a.seed), indent=1))
    else:
        print_beliefs(B.beliefs(con))
    return 0


def cmd_scout(a) -> int:
    con = L.connect(a.db)
    if a.action == "fetch":
        camps, how = S.fetch_cr()
        S.save(camps)
        print(f"{len(camps)} campaigns from contentrewards.com/c/discover ({how})", file=sys.stderr)
    elif a.action == "import":
        text = sys.stdin.read() if a.csv == "-" else Path(a.csv).read_text()
        camps = S.from_csv(text)
        old = {c.name: c for c in S.load()}
        old.update({c.name: c for c in camps})
        S.save(list(old.values()))
        print(f"{len(camps)} campaigns imported", file=sys.stderr)
    camps = S.load()
    rows = S.rank(camps, a.platform, con)[: a.top]
    for r in rows:
        r["platforms"] = "|".join(r["platforms"])
        r["why"] = "; ".join(r["why"])
        r["name"] = r["name"][:38]
    print(_table(rows, ["ev", "pay_if_approved", "cpm", "budget_left", "creators", "days_left", "platforms", "name", "why"]))
    return 0


def demo(db: str, rounds: int = 12, per_round: int = 6, seed: int = 3, quiet: bool = False) -> dict:
    """Dry run with a FAKE world where 'question' hooks, 'trim' length and the 'series' card truly do better.
    Each round: the bandit suggests A/B for `per_round` moments, the fake world returns views, the ledger
    records them, and the next round uses the updated beliefs."""
    rng = random.Random(seed)
    con = L.connect(db)
    truth = {dim: {a: 1.0 for a in arms} for dim, arms in B.ARMS.items()}
    truth["hook_style"].update({"name+number": 1.0, "question": 1.6, "contrarian": 1.1, "statement": 0.8})
    truth["start_mode"].update({"picked": 1.0, "late": 1.05})
    truth["length_mode"].update({"full": 1.0, "trim": 1.35})
    truth["caption_style"].update({"default": 1.0, "hormozi": 1.1, "pill": 1.0, "oneword": 0.9})
    truth["context_card"].update({"none": 1.0, "series": 1.25})
    history = []
    for rd in range(rounds):
        share = {"question": 0, "trim": 0, "series": 0, "n": 0}
        for m in range(per_round):
            moment_q = rng.lognormvariate(0, 0.8)  # some moments are just better
            for spec in B.suggest(con, seed=rng.randrange(1 << 30)):
                cid = L.add_clip(con, path=f"/fake/r{rd}m{m}{spec['variant_id']}.mp4", source="fake", campaign="demo",
                                 moment_id=f"r{rd}m{m}", duration=40 if spec["length_mode"] == "full" else 28,
                                 hook_text="demo", url=f"https://youtube.com/shorts/r{rd:02d}m{m}{spec['variant_id']}xxxxxxx"[:40],
                                 platform="youtube", posted_at=L.now(),
                                 **{k: spec[k] for k in B.ARMS}, variant_id=spec["variant_id"])
                mult = 1.0
                for dim in B.ARMS:
                    mult *= truth[dim][spec[dim]]
                views = int(4000 * moment_q * mult * rng.lognormvariate(0, 0.35))
                L.add_result(con, cid, views=views, watch_pct=round(min(95, 30 * mult * rng.uniform(.8, 1.2)), 1),
                             payout=round(views / 1000 * 0.57, 2), source="fake")
                share["question"] += spec["hook_style"] == "question"
                share["trim"] += spec["length_mode"] == "trim"
                share["series"] += spec["context_card"] == "series"
                share["n"] += 1
        bl = B.beliefs(con)
        top = {d: bl["dims"][d][0] for d in B.ARMS}
        row = {"round": rd + 1, "clips": share["n"] * (rd + 1),
               "pct_question": round(100 * share["question"] / share["n"]),
               "pct_trim": round(100 * share["trim"] / share["n"]),
               "pct_series_card": round(100 * share["series"] / share["n"]),
               "leader_hook": f"{top['hook_style']['arm']} ({top['hook_style']['p_best']:.2f})",
               "leader_length": f"{top['length_mode']['arm']} ({top['length_mode']['p_best']:.2f})",
               "leader_card": f"{top['context_card']['arm']} ({top['context_card']['p_best']:.2f})"}
        history.append(row)
    if not quiet:
        print("FAKE world truth: question hooks x1.6, trim x1.35, series card x1.25 (others ~x1)\n")
        print(_table(history, list(history[0])))
        print()
        print_beliefs(B.beliefs(con))
    return {"history": history, "beliefs": B.beliefs(con)}


def cmd_demo(a) -> int:
    db = a.db or str(Path(L.WORK) / "learning-demo.db")
    Path(db).unlink(missing_ok=True)
    demo(db, a.rounds, a.per_round, a.seed)
    print(f"\n(demo ledger: {db}; your real ledger was not touched)")
    return 0


def add_parsers(sp) -> None:
    lg = sp.add_parser("ledger", help="results ledger: add | post | stat | import | list")
    lg.add_argument("action", choices=["add", "post", "stat", "import", "list"])
    lg.add_argument("--db")
    lg.add_argument("--clip", help="clip id, path, file name (clip_01_A.mp4) or url")
    lg.add_argument("--url")
    lg.add_argument("--platform")
    lg.add_argument("--views")
    lg.add_argument("--watch-pct")
    lg.add_argument("--likes")
    lg.add_argument("--payout")
    lg.add_argument("--csv", help="CSV file for import ('-' = stdin): clip|url, views, watch_pct, likes, payout, ...")
    lg.add_argument("--path")
    lg.add_argument("--source")
    lg.add_argument("--campaign")
    lg.add_argument("--hook")
    lg.add_argument("--duration", type=float)
    lg.add_argument("--hook-style")
    lg.add_argument("--caption-style", default="default")
    lg.add_argument("--context-card", default="none")
    lg.add_argument("--all", action="store_true", help="list unposted clips too")
    lg.add_argument("--account", help="the account the clip was posted from (the smarter mix learns per account)")
    lg.add_argument("--lane", choices=["sprint", "deep"])
    lg.add_argument("--take", choices=["none", "pre", "post", "over"])
    lg.set_defaults(f=cmd_ledger)
    pu = sp.add_parser("pull", help="pull stats for posted clips (YouTube Data API v3 / Instagram Graph API; skips without keys)")
    pu.add_argument("--db")
    pu.set_defaults(f=cmd_pull)
    bd = sp.add_parser("bandit", help="what the learning loop believes (show) or the next A/B settings (suggest)")
    bd.add_argument("action", choices=["show", "suggest"], nargs="?", default="show")
    bd.add_argument("--db")
    bd.add_argument("--seed", type=int)
    bd.set_defaults(f=cmd_bandit)
    sc = sp.add_parser("scout", help="rank campaigns by expected $ per clip: rank | import --csv | fetch (opt-in)")
    sc.add_argument("action", choices=["rank", "import", "fetch"], nargs="?", default="rank")
    sc.add_argument("--csv")
    sc.add_argument("--platform", choices=["tiktok", "youtube", "instagram", "x", "facebook"])
    sc.add_argument("--top", type=int, default=15)
    sc.add_argument("--db")
    sc.set_defaults(f=cmd_scout)
    mx = sp.add_parser("mix", help="smarter mix: which clip length, lane and take style earn the most (show | demo)")
    mx.add_argument("action", choices=["show", "demo"], nargs="?", default="show")
    mx.add_argument("--account", help="show what it learned for one account")
    mx.add_argument("--campaign", help="show what it learned for one campaign")
    mx.add_argument("-n", type=int, default=6, help="clips in the next-run preview")
    mx.add_argument("--json", action="store_true")
    mx.add_argument("--db", help="ledger (show) or demo folder (demo)")
    mx.add_argument("--rounds", type=int, default=12, help="demo rounds")
    mx.add_argument("--seed", type=int, default=5, help="demo seed")
    mx.set_defaults(f=cmd_mix)
    de = sp.add_parser("learn-demo", help="dry run of the learning loop on fake results (separate demo DB)")
    de.add_argument("--db")
    de.add_argument("--rounds", type=int, default=12)
    de.add_argument("--per-round", type=int, default=6)
    de.add_argument("--seed", type=int, default=3)
    de.set_defaults(f=cmd_demo)
