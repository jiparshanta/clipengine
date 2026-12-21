"""CLI commands added in v3: take, accounts, originality (and plan / budget, see payout.py and llm.py)."""
from __future__ import annotations

import json
from pathlib import Path


def cmd_take(a) -> int:
    from .take import apply_to_run
    mode = a.mode
    if mode == "auto":
        mode, why = _learned_take(Path(a.run_dir), getattr(a, "account", None))
        print(f"take style: {mode} ({why})")
    info = apply_to_run(Path(a.run_dir), a.clip, a.audio, mode, a.text)
    print(f"added your {info['take_seconds']:.1f}s take ({info['mode']}): {Path(info['path']).name}, "
          f"{info['duration']:.1f}s long")
    if info.get("warning"):
        print("warning: " + info["warning"])
    from .review import build
    build(Path(a.run_dir))
    return 0


def _learned_take(run_dir: Path, account: str | None) -> tuple[str, str]:
    """The take style the smarter mix has learned earns most here (campaign of this run, account if given)."""
    from . import ledger as LG, mix as MX
    try:
        camp = json.loads((run_dir / "scores.json").read_text()).get("campaign")
    except Exception:
        camp = None
    if not LG.db_path().exists():
        return "pre", "no results ledger yet, so the default"
    con = LG.connect()
    try:
        return MX.take_mode(LG.latest(con), camp, account)
    finally:
        con.close()


def cmd_accounts(a) -> int:
    from .originality import export_accounts
    accts = [x.strip() for x in a.accounts.split(",") if x.strip()]
    if len(accts) < 2:
        print("give at least two accounts, e.g. --accounts main,alt")
        return 2
    plans = export_accounts(Path(a.run_dir), a.clip, accts, render=not a.dry_run)
    for p in plans:
        e = p["edits"]
        desc = ", ".join(f"{k}={v}" for k, v in e.items()) or "original cut and look"
        print(f"{p['account']:<14} {p['cut'][0]:>5.1f}s -> {p['cut'][1]:>5.1f}s  {desc}")
        if p.get("note"):
            print(f"{'':<14} note: {p['note']}")
        if not a.dry_run:
            print(f"{'':<14} {p['path']}")
    return 0


def cmd_originality(a) -> int:
    from . import ledger as LG
    from .originality import annotate_run
    con = None if a.no_ledger else LG.connect()
    res = annotate_run(Path(a.run_dir), con)
    d = json.loads((Path(a.run_dir) / "scores.json").read_text())
    for row, o in zip(d["clips"], res):
        print(f"{Path(row['path']).name:<16} {o['score']:>3}/100  {o['level']}")
        for w in o["warnings"]:
            print(f"{'':<16} ! {w}")
        for it in o["items"]:
            if it["ok"] is False:
                print(f"{'':<16} + {it['label']}: {it['fix']}")
    from .review import build
    build(Path(a.run_dir))
    return 0


def cmd_budget(a) -> int:
    from . import llm as L
    s = L.summary()
    if s["cap_usd"] <= 0:
        print("Paid models are off (CLIPENGINE_BUDGET_USD is not set). Everything runs on free local models.")
    else:
        print(f"Cap ${s['cap_usd']:.2f} total · spent ${s['spent_usd']:.4f} · left ${s['remaining_usd']:.4f}")
    m = s["this_month"]
    print(f"This month: {m['calls']} paid call(s), ${m['usd']:.4f} at list price (free-tier calls cost nothing).")
    for c in s["recent"]:
        print(f"  {c['at']}  {c['model']:<24} {c['in']:>6} in {c['out']:>5} out  ${c['usd']:.5f}  {c.get('purpose', '')}")
    return 0


def cmd_plan(a) -> int:
    import datetime as dt
    from . import ledger as LG
    from . import payout as P
    accts = P.parse_accounts(a.accounts, a.per_day)
    if not accts:
        print("give your accounts, e.g. --accounts main:tiktok,main:youtube,alt:instagram")
        return 2
    con = None if a.no_ledger else LG.connect()
    start = dt.datetime.fromisoformat(a.start) if a.start else dt.datetime.now()
    if start.tzinfo is None:  # naive = this computer's local time
        start = start.astimezone()
    runs = [Path(r) for r in a.run_dirs]
    p = P.plan(P.candidates(runs, con), accts, start, a.days, a.gap, con)
    files = P.write(p, Path(a.out) if a.out else runs[-1])
    print(P.to_markdown(p))
    print("wrote " + ", ".join(files.values()))
    return 0


def add_parsers(sp) -> None:
    pl = sp.add_parser("plan", help="plan which clip goes to which account and when, with expected $ per post")
    pl.add_argument("run_dirs", nargs="+")
    pl.add_argument("--accounts", required=True, help="name:platform list, e.g. main:tiktok,main:youtube,alt:tiktok")
    pl.add_argument("--per-day", type=int, default=4, help="max posts per account per day (3 to 5 is a safe pace)")
    pl.add_argument("--days", type=int, default=3)
    pl.add_argument("--gap", type=float, default=2.5, help="minimum hours between posts on one account")
    pl.add_argument("--start", help="ISO time to start from (default now)")
    pl.add_argument("--out", help="folder for post_plan.* (default: the last run dir)")
    pl.add_argument("--no-ledger", action="store_true")
    pl.set_defaults(f=cmd_plan)
    b = sp.add_parser("budget", help="show paid-model spend against the hard cap (CLIPENGINE_BUDGET_USD)")
    b.set_defaults(f=cmd_budget)
    t = sp.add_parser("take", help="add your own recorded voice take to a clip (the strongest originality signal)")
    t.add_argument("run_dir")
    t.add_argument("clip", help="clip name, e.g. clip_01")
    t.add_argument("--audio", required=True, help="your recorded take (wav, m4a, mp3, webm...), 1 to 20 seconds")
    t.add_argument("--mode", choices=["auto", "pre", "post", "over"], default="auto",
                   help="pre: freeze frame + your take before the clip; post: after; over: over the opening; "
                        "auto (default): the style the smarter mix learned earns most, or pre until it knows")
    t.add_argument("--account", help="the account this version is for (auto mode uses what it learned there)")
    t.add_argument("--text", help="what you say, burned in as a caption during the take")
    t.set_defaults(f=cmd_take)
    ac = sp.add_parser("accounts", help="render a different cut of one clip for each of your accounts")
    ac.add_argument("run_dir")
    ac.add_argument("clip")
    ac.add_argument("--accounts", required=True, help="comma-separated account names, first = original cut")
    ac.add_argument("--dry-run", action="store_true", help="print the plan without rendering")
    ac.set_defaults(f=cmd_accounts)
    o = sp.add_parser("originality", help="score each clip of a run against 2026 originality rules and say how to raise it")
    o.add_argument("run_dir")
    o.add_argument("--no-ledger", action="store_true")
    o.set_defaults(f=cmd_originality)
