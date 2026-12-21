"""`clipengine hub ...`: the posting hub from the command line (the web page is at /hub in clipengine-ui)."""
from __future__ import annotations

import datetime as dt
import time
from pathlib import Path


def _fmt(t: float) -> str:
    return dt.datetime.fromtimestamp(t).strftime("%a %b %d %H:%M")


def cmd(a) -> int:
    from . import queue as Q, store
    if a.hub_cmd == "accounts":
        accts = store.accounts()
        if not accts:
            print("No accounts. Open the posting hub (bin/clipengine-ui, then /hub) to connect some, or run "
                  "`clipengine hub demo`.")
        for x in accts:
            st = x["settings"]
            print(f"{x['id']:<16} {x['platform']:<10} {x['brand']:<14} {x['name']:<28} {st['per_day']}/day "
                  f"{st['gap_h']:g}h{'  DRY RUN' if st['dry_run'] or store.global_dry_run() else ''}"
                  f"{'  demo' if x.get('demo') else ''}")
        return 0
    if a.hub_cmd == "demo":
        from .api import add_demo_accounts
        print(f"added {len(add_demo_accounts())} demo accounts (they post to the built-in mock only)")
        return 0
    if a.hub_cmd == "dry-run":
        if a.state:
            store.set_global_dry_run(a.state == "on")
        print("dry run is", "ON (nothing is posted)" if store.global_dry_run() else "OFF (posts are real)")
        return 0
    con = Q.connect()
    try:
        if a.hub_cmd == "schedule":
            ids = []
            for s in a.accounts.split(","):
                s = s.strip()
                hit = [x for x in store.accounts() if s in (x["id"], f"{x['brand']}:{x['platform']}")]
                if not hit:
                    print(f"no account matches {s!r} (use an id or brand:platform; see `clipengine hub accounts`)")
                    return 2
                ids += [x["id"] for x in hit]
            clip = Q.clip_info(Path(a.run_dir), Path(a.clip).stem, a.version)
            tt = None
            if a.tiktok_privacy:
                tt = {"privacy_level": a.tiktok_privacy, "consent": a.tiktok_consent, "allow_comment": a.allow_comment,
                      "allow_duet": False, "allow_stitch": False}
            res = Q.schedule(con, clip, ids, a.when, tt)
            for j in res["jobs"]:
                print(f"queued   {j['platform']:<10} {_fmt(j['post_at'])}  {j['id']}{'  (dry run)' if j['dry_run'] else ''}")
            for s in res["skipped"]:
                print(f"skipped  {s['account']}: {s['why']}")
            return 0
        if a.hub_cmd == "queue":
            for j in Q.list_jobs(con, a.limit):
                print(f"{_fmt(j['post_at'])}  {j['status']:<13} {j['platform']:<10} {j['clip']} v{j['version']}  "
                      f"{j['url'] or ''}{j['last_error'] or ''}")
            return 0
        if a.hub_cmd == "tick":
            for j in Q.tick(con):
                print(f"{j['status']:<13} {j['platform']:<10} {j['clip']}  {j['url'] or j['note'] or j['last_error'] or ''}")
            return 0
        if a.hub_cmd == "worker":
            print(f"posting due jobs every {a.every:g}s (Ctrl+C to stop)")
            while True:
                for j in Q.tick(con):
                    print(f"{_fmt(time.time())}  {j['status']:<13} {j['platform']:<10} {j['clip']}  "
                          f"{j['url'] or j['note'] or j['last_error'] or ''}", flush=True)
                time.sleep(a.every)
    except (KeyError, ValueError) as e:
        print(str(e).strip("'\""))
        return 2
    except KeyboardInterrupt:
        return 0
    finally:
        con.close()
    if a.hub_cmd == "mock":
        from .mock import serve
        srv, _ = serve(a.port)
        print(f"mock platform APIs on http://127.0.0.1:{srv.server_address[1]}  "
              f"(CLIPENGINE_HUB_API_BASE=http://127.0.0.1:{srv.server_address[1]})")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    return 2


def add_parsers(sp) -> None:
    h = sp.add_parser("hub", help="posting hub: connected accounts, the posting queue, the worker")
    hs = h.add_subparsers(dest="hub_cmd", required=True)
    hs.add_parser("accounts", help="list connected accounts")
    hs.add_parser("demo", help="add pretend accounts that post to the built-in mock")
    d = hs.add_parser("dry-run", help="show or set the global dry run switch")
    d.add_argument("state", nargs="?", choices=["on", "off"])
    s = hs.add_parser("schedule", help="queue one clip version on accounts")
    s.add_argument("run_dir")
    s.add_argument("clip", help="clip name, e.g. clip_01")
    s.add_argument("--accounts", required=True, help="account ids or brand:platform, comma-separated")
    s.add_argument("--version", type=int)
    s.add_argument("--when", default="auto", help="auto (default), now, or a local time like 2026-12-20T17:30")
    s.add_argument("--tiktok-privacy", choices=["PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR",
                                                "SELF_ONLY"], help="needed for TikTok accounts in direct-post mode")
    s.add_argument("--tiktok-consent", action="store_true",
                   help="you agree to TikTok's Music Usage Confirmation (needed for direct posts)")
    s.add_argument("--allow-comment", action="store_true")
    q = hs.add_parser("queue", help="show the queue")
    q.add_argument("--limit", type=int, default=50)
    hs.add_parser("tick", help="post everything that is due now, once")
    w = hs.add_parser("worker", help="keep posting due jobs (the web app does this too while it is open)")
    w.add_argument("--every", type=float, default=30)
    m = hs.add_parser("mock", help="run the mock platform APIs as a local server (for testing)")
    m.add_argument("--port", type=int, default=8799)
    h.set_defaults(f=cmd)
