"""`clipengine sniper ...`: the campaign sniper from the command line (the page is /sniper in clipengine-ui)."""
from __future__ import annotations

import datetime as dt
import time
from pathlib import Path


def _t(t: float | None) -> str:
    return dt.datetime.fromtimestamp(t).strftime("%b %d %H:%M") if t else "-"


def _find(con, ref: str) -> dict | None:
    from . import store as T
    for c in T.campaigns(con):
        if ref in (c["id"], c["name"]) or c["name"].lower().startswith(ref.lower()):
            return c
    return None


def cmd(a) -> int:
    from . import mock as M, store as T, watch as W
    con = T.connect()
    try:
        if a.sniper_cmd == "add":
            c = T.add_campaign(con, {"name": a.name, "brief": a.brief, "n": a.n, "mode": "ask" if a.ask else "auto",
                                     "max_age_h": a.max_age, "include": a.include or "", "exclude": a.exclude or ""})
            for u in a.sources or []:
                s = T.add_source(con, c["id"], u)
                print(f"watching {T.kind_label(s['kind'])}: {s['url']} every {s['interval_s'] // 60} min")
            print(f"campaign {c['id']} '{c['name']}' added. Keep `clipengine sniper watch` or clipengine-ui open.")
            return 0
        if a.sniper_cmd == "source":
            c = _find(con, a.campaign)
            if not c:
                print(f"no campaign matches {a.campaign!r}")
                return 2
            s = T.add_source(con, c["id"], a.url, a.every)
            print(f"watching {T.kind_label(s['kind'])}: {s['url']} every {s['interval_s'] // 60} min")
            return 0
        if a.sniper_cmd == "list":
            for c in T.campaigns(con):
                print(f"{c['id']}  {c['name']}{'  (demo)' if c['demo'] else ''}{'  PAUSED' if c['paused'] else ''}"
                      f"{'  RULES CHANGED' if c['rules_pending'] else ''}  mode={c['mode']}  "
                      f"brief={Path(c['brief']).name if c['brief'] else '-'}")
                for s in T.sources_of(con, c["id"]):
                    print(f"   {s['id']}  {T.kind_label(s['kind']):<12} {s['status']:<7} seen {s['items_seen']:<4} "
                          f"last {_t(s['last_check'])}  next {_t(s['next_check'])}  {s['url']}"
                          + (f"\n      ! {s['last_error']}" if s["last_error"] else ""))
            if not T.campaigns(con):
                print("No campaigns. `clipengine sniper add NAME --source URL` or `clipengine sniper demo`.")
            return 0
        if a.sniper_cmd == "runs":
            for r in T.runs(con, a.limit):
                print(f"{_t(r['created'])}  {r['status']:<13} {r['id']}  {r['title'] or r['url']}"
                      + (f"  ({r['reason']})" if r["reason"] else "") + (f"\n   -> {r['run_dir']}" if r["run_dir"] else ""))
            return 0
        if a.sniper_cmd in ("approve", "skip", "retry", "cancel"):
            r = W.act(con, a.run_id, a.sniper_cmd)
            print(f"{r['id']} is now {r['status']}")
            return 0
        if a.sniper_cmd == "ack":
            c = _find(con, a.campaign)
            if not c:
                print(f"no campaign matches {a.campaign!r}")
                return 2
            for rc in T.rule_changes(con, c["id"]):
                if not rc["acked"]:
                    print(f"--- {rc['label']} ({_t(rc['at'])})\n{rc['diff']}\n")
            print(f"released {W.ack_rules(con, c['id'])} held run(s)")
            return 0
        if a.sniper_cmd == "remove":
            c = _find(con, a.campaign)
            if not c:
                print(f"no campaign matches {a.campaign!r}")
                return 2
            T.remove_campaign(con, c["id"])
            print(f"removed {c['name']}")
            return 0
        if a.sniper_cmd == "key":
            if a.clear:
                T.set_google_key(None)
            elif a.value:
                T.set_google_key(a.value)
            print("Google API key:", "set" if T.google_key(con) else "not set")
            return 0
        if a.sniper_cmd == "demo":
            c = M.add_demo(con)
            print(f"demo campaign {c['id']} ready (pretend sources, nothing is downloaded or clipped). "
                  "`clipengine sniper drop` adds a new demo video; `clipengine sniper check` looks now.")
            return 0
        if a.sniper_cmd == "drop":
            print("dropped:", "; ".join(M.world().advance()["dropped"]))
            for c in T.campaigns(con):
                if c["demo"]:
                    for s in T.sources_of(con, c["id"]):
                        W.check_now(con, s["id"])
            return 0
        if a.sniper_cmd == "check":
            for s in T.sources_of(con):
                if s["status"] != "paused" or a.all:
                    W.check_now(con, s["id"])
            res = W.tick(con, start_runs=not a.no_run, wait_run=True)
            for p in res["polled"]:
                s = T.source(con, p["source"])
                print(f"{T.kind_label(s['kind']):<12} {s['url'][:70]:<70} new runs {p['new_runs']}"
                      + ("  RULES CHANGED" if p["rules_changed"] else "") + (f"  ! {p['error']}" if p["error"] else ""))
            if res["started"]:
                print(f"started run {res['started']}")
            return 0
        if a.sniper_cmd == "watch":
            print(f"watching (Ctrl+C to stop); checking every {a.every:g} s for due sources")
            try:
                while True:
                    res = W.tick(con)
                    for p in res["polled"]:
                        if p["new_runs"] or p["rules_changed"] or p["error"]:
                            s = T.source(con, p["source"])
                            print(f"[{time.strftime('%H:%M')}] {T.kind_label(s['kind'])} {s['url'][:60]}: "
                                  f"{p['new_runs']} new" + (" · rules changed" if p["rules_changed"] else "")
                                  + (f" · {p['error']}" if p["error"] else ""), flush=True)
                    if res["started"]:
                        r = T.run(con, res["started"])
                        print(f"[{time.strftime('%H:%M')}] {r['status']}: {r['title'] or r['url']}", flush=True)
                    time.sleep(a.every)
            except KeyboardInterrupt:
                print("\nstopped")
            return 0
    finally:
        con.close()
    return 1


def add_parsers(sp) -> None:
    p = sp.add_parser("sniper", help="watch campaign sources and clip new source videos the moment they appear")
    s = p.add_subparsers(dest="sniper_cmd", required=True)
    x = s.add_parser("add", help="add a campaign (a brief + where its source videos show up)")
    x.add_argument("name")
    x.add_argument("--brief", help="campaign brief YAML")
    x.add_argument("--source", dest="sources", action="append", help="YouTube channel/playlist, Drive folder, Google Doc, feed or page "
                                                     "(repeat for more)")
    x.add_argument("-n", type=int, help="clips per video")
    x.add_argument("--ask", action="store_true", help="wait for your OK instead of clipping right away")
    x.add_argument("--max-age", type=float, default=48, help="ignore videos older than this many hours (default 48)")
    x.add_argument("--include", help="only titles matching this pattern")
    x.add_argument("--exclude", help="skip titles matching this pattern")
    x = s.add_parser("source", help="add a source to a campaign")
    x.add_argument("campaign")
    x.add_argument("url")
    x.add_argument("--every", type=float, help="minutes between checks (a floor per kind applies)")
    s.add_parser("list", help="campaigns and sources")
    x = s.add_parser("runs", help="recent runs")
    x.add_argument("--limit", type=int, default=30)
    for name in ("approve", "skip", "retry", "cancel"):
        s.add_parser(name, help=f"{name} a run").add_argument("run_id")
    x = s.add_parser("ack", help="show a campaign's rule change and release the runs it held")
    x.add_argument("campaign")
    x = s.add_parser("remove", help="stop watching a campaign")
    x.add_argument("campaign")
    x = s.add_parser("key", help="set or clear the Google API key (YouTube Data API + Drive API)")
    x.add_argument("value", nargs="?")
    x.add_argument("--clear", action="store_true")
    s.add_parser("demo", help="add the pretend demo campaign")
    s.add_parser("drop", help="demo: drop a new pretend video (and sometimes a rule change)")
    x = s.add_parser("check", help="check every source now")
    x.add_argument("--all", action="store_true", help="also retry stopped sources")
    x.add_argument("--no-run", action="store_true", help="don't start a run")
    x = s.add_parser("watch", help="keep checking in the foreground (instead of keeping clipengine-ui open)")
    x.add_argument("--every", type=float, default=30.0)
    p.set_defaults(f=cmd)
