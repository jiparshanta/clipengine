"""Payout planner: which clip goes to which account, when, and what it is likely worth.

Clipping pays per view with a floor and a cap, so the money is in the shape of the views, not the average:

* below the campaign's minimum (e.g. 10k views) a clip pays $0;
* above the per-clip cap (e.g. $25) more views pay nothing extra;
* short-form views are heavy-tailed (most clips get a few thousand, a few get 100k+).

So expected $ per clip = E[ payout(V) ] with V lognormal around your median views, payout(v) = 0 below the
floor, min(cap, realized_rate x v / 1000) above it. Originality and lane move the median: a crowded "sprint" moment
is worth more only if it goes out first, a re-upload-risk clip gets less reach. Once the smarter mix (mix.py) has
results, the median is also scaled by how clips of this length and lane do on each account, so a clip goes to the
account where its kind earns most.

The plan then spreads clips over your accounts: only platforms the campaign pays for, at most N posts per account
per day (3 to 5 is the usual safe pace), a minimum gap between posts, sprint clips first, never the same file on
two accounts (per-account cuts from `clipengine accounts` are used when they exist), and a submit-by time 30
minutes (the brief's window) after each post. Output: post_plan.md, post_plan.json and post_plan.ics (calendar
reminders), all local files. Nothing is posted or submitted for you.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import statistics
from dataclasses import dataclass
from pathlib import Path

from .scout import MEDIAN_VIEWS, P_APPROVE, REALIZATION

SIGMA = 1.2          # spread of log-views (fitted from the ledger when it has >= 8 clips with stats)
SLOTS = ("12:00", "17:30", "20:30", "09:30", "22:00")   # posting times, in order of preference (local time)


@dataclass
class Account:
    name: str
    platform: str
    per_day: int = 4


def parse_accounts(spec: str, per_day: int = 4) -> list[Account]:
    """'main:tiktok,main:youtube,alt:instagram' -> accounts (one per name+platform)."""
    out = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        name, _, plat = part.partition(":")
        out.append(Account(name.strip(), (plat or "tiktok").strip().lower(), per_day))
    return out


def _phi(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def expected_payout(median_views: float, cpm: float, floor_views: float | None = None, cap: float | None = None,
                    sigma: float = SIGMA, realization: float = REALIZATION, n: int = 400) -> dict:
    """E[payout] with V ~ lognormal(median, sigma), by quantiles (deterministic). Also P(V >= floor)."""
    if not cpm or median_views <= 0:
        return {"ev": 0.0, "p_floor": 0.0, "p_cap": 0.0}
    rate = cpm * realization / 1000.0
    mu = math.log(median_views)
    tot, hit_cap = 0.0, 0
    for i in range(n):
        q = (i + 0.5) / n
        # inverse normal CDF by bisection (no scipy needed)
        lo, hi = -8.0, 8.0
        for _ in range(50):
            mid = (lo + hi) / 2
            if _phi(mid) < q:
                lo = mid
            else:
                hi = mid
        v = math.exp(mu + sigma * (lo + hi) / 2)
        if floor_views and v < floor_views:
            continue
        p = rate * v
        if cap and p >= cap:
            p, hit_cap = cap, hit_cap + 1
        tot += p
    p_floor = 1.0 if not floor_views else 1 - _phi((math.log(floor_views) - mu) / sigma)
    return {"ev": round(tot / n, 2), "p_floor": round(p_floor, 3), "p_cap": round(hit_cap / n, 3)}


def _latest(con) -> list[dict]:
    from .ledger import latest
    try:
        return latest(con)
    except Exception:
        return []


def ledger_views(con, platform: str | None = None) -> tuple[float, float]:
    """(median views, sigma of log views) from your own posted clips; falls back to the defaults."""
    if con is None:
        return MEDIAN_VIEWS, SIGMA
    from .ledger import latest
    vs = [r["views"] for r in latest(con) if r.get("views") and (not platform or r.get("platform") == platform)]
    if len(vs) < 5:
        return MEDIAN_VIEWS, SIGMA
    med = statistics.median(vs)
    sig = statistics.pstdev([math.log(v) for v in vs if v > 0]) if len(vs) >= 8 else SIGMA
    return float(med), max(0.6, min(2.0, sig or SIGMA))


def reach_factor(row: dict) -> float:
    """Originality and lane move expected reach. Conservative, documented multipliers."""
    o = (row.get("originality") or {}).get("score")
    f = 1.0 if o is None else 0.6 + 0.5 * (o / 100)          # 0.6 (re-upload risk) .. 1.1 (your own take)
    lane = (row.get("crowd") or {}).get("lane")
    if lane == "sprint":
        f *= 1.15   # proven moment, but only if it goes out early (scheduled first)
    return round(f, 3)


def approval(row: dict) -> float:
    st = (row.get("compliance") or {}).get("status")
    base = {"PASS": 1.0, "WARN": 0.8, "MANUAL": 0.85}.get(st, 0.0)
    return base


def candidates(run_dirs: list[Path], con=None, p_approve: float | None = None) -> list[dict]:
    """Every postable clip from the runs, with its campaign terms and per-platform expected $."""
    out = []
    for rd in run_dirs:
        rd = Path(rd)
        d = json.loads((rd / "scores.json").read_text())
        camp = (d.get("brief") or {}).get("campaign") or {}
        window = ((d.get("brief") or {}).get("submission") or {}).get("window_minutes", 30)
        for row in d["clips"]:
            if (row.get("compliance") or {}).get("status") == "FAIL":
                continue
            vs = row.get("versions") or []
            cur = vs[row.get("version", len(vs)) - 1]["path"] if vs else row["path"]
            out.append({"run": str(rd), "name": Path(row["path"]).stem, "path": cur, "title": row.get("title"),
                        "caption": row.get("caption"), "campaign": camp.get("name") or d.get("campaign"),
                        "platforms": [p.lower() for p in camp.get("platforms") or []],
                        "cpm": camp.get("cpm_usd"), "floor": camp.get("min_payout_views"),
                        "cap": camp.get("max_payout_usd"), "window": window,
                        "moment": f"{d.get('source_id')}@{row.get('source_start')}",
                        "lane": (row.get("crowd") or {}).get("lane"),
                        "length_bucket": _bucket_of(row),
                        "originality": (row.get("originality") or {}).get("score"),
                        "reach": reach_factor(row),
                        "p_ok": approval(row) * (P_APPROVE if p_approve is None else p_approve),
                        "exports": {x["account"]: x["path"] for x in row.get("account_exports") or []
                                    if Path(x.get("path", "")).exists()}})
    return out


def _bucket_of(row: dict) -> str:
    vs = row.get("versions") or []
    st = (vs[row.get("version", len(vs)) - 1].get("state") or {}) if vs else {}
    d = (st["end"] - st["start"]) if "start" in st and "end" in st else row.get("duration") or 0
    d += ((row.get("take") or {}).get("take_seconds") or 0) if (row.get("take") or {}).get("mode") in ("pre", "post") else 0
    return "short" if d <= 30 else ("mid" if d <= 50 else "long")


def _slot_times(day: dt.date, tz) -> list[dt.datetime]:
    out = []
    for s in SLOTS:
        h, m = map(int, s.split(":"))
        out.append(dt.datetime.combine(day, dt.time(h, m), tzinfo=tz))
    return sorted(out)


def plan(cands: list[dict], accounts: list[Account], start: dt.datetime, days: int = 3, min_gap_h: float = 2.5,
         con=None) -> dict:
    """Greedy schedule by expected $ (sprint clips first). Returns {posts, skipped, total_ev}."""
    tz = start.tzinfo
    views = {a.platform: ledger_views(con, a.platform) for a in accounts}
    from . import mix as MX
    learned = MX.rewards(_latest(con)) if con is not None else []
    options = []
    for c in cands:
        for a in accounts:
            if c["platforms"] and a.platform not in c["platforms"]:
                continue
            med, sig = views[a.platform]
            # no pay rate in the brief: still rank and schedule, by expected views at a $1 placeholder rate
            # how this clip's length and lane have done on this account (1.0 until the smarter mix knows)
            fit = MX.fit(learned, a.name, c.get("length_bucket"), c.get("lane"))
            e = expected_payout(med * c["reach"] * fit, c["cpm"] or 1.0, c["floor"], c["cap"], sig)
            ev = round(e["ev"] * c["p_ok"], 2)
            options.append({"c": c, "a": a, "ev": ev, "fit": fit, "known": bool(c["cpm"]),
                            **{k: e[k] for k in ("p_floor", "p_cap")}})
    options.sort(key=lambda o: (o["c"]["lane"] != "sprint", -o["ev"]))
    path_owner: dict[str, str] = {}          # file -> account name (one person may cross-post to their own platforms)
    moment_accts: dict[str, set] = {}        # moment -> {(account, platform)}
    busy: dict[str, list[dt.datetime]] = {}
    posts, skipped = [], []
    for o in options:
        c, a = o["c"], o["a"]
        path = c["exports"].get(a.name)
        unique_cut = path is not None
        path = path or c["path"]
        accts = moment_accts.setdefault(c["moment"], set())
        if (a.name, a.platform) in accts or path_owner.get(path, a.name) != a.name:
            continue  # one post per moment per account and platform; a file never goes to two accounts
        if not unique_cut and any(n != a.name for n, _ in accts):
            continue  # without a per-account cut, the moment stays on one account
        if o["ev"] <= 0:
            skipped.append({"clip": c["name"], "account": a.name, "platform": a.platform,
                            "why": "expected $0 (views unlikely to reach the campaign's floor)"})
            continue
        slot = _next_slot(busy.setdefault(f"{a.name}:{a.platform}", []), start, days, a.per_day, min_gap_h, tz)
        if slot is None:
            skipped.append({"clip": c["name"], "account": a.name, "platform": a.platform, "why": "no free slot"})
            continue
        busy[f"{a.name}:{a.platform}"].append(slot)
        path_owner[path] = a.name
        accts.add((a.name, a.platform))
        posts.append({"post_at": slot.isoformat(timespec="minutes"),
                      "submit_by": (slot + dt.timedelta(minutes=c["window"])).isoformat(timespec="minutes"),
                      "account": a.name, "platform": a.platform, "clip": c["name"], "file": path,
                      "unique_cut": unique_cut, "campaign": c["campaign"], "lane": c["lane"],
                      "originality": c["originality"], "fit": o["fit"],
                      "ev_usd": o["ev"] if o["known"] else None, "p_floor": o["p_floor"],
                      "p_cap": o["p_cap"], "caption": c["caption"], "moment": c["moment"]})
    posts.sort(key=lambda p: p["post_at"])
    return {"posts": posts, "skipped": skipped, "total_ev": round(sum(p["ev_usd"] or 0 for p in posts), 2),
            "unpriced": sum(1 for p in posts if p["ev_usd"] is None),
            "assumptions": {"realization": REALIZATION, "median_views_by_platform": {k: v[0] for k, v in views.items()},
                            "sigma": {k: v[1] for k, v in views.items()}}}


def _next_slot(taken: list, start: dt.datetime, days: int, per_day: int, gap_h: float, tz):
    for d in range(days):
        day = (start + dt.timedelta(days=d)).date()
        today = [t for t in taken if t.date() == day]
        if len(today) >= per_day:
            continue
        for s in _slot_times(day, tz):
            if s < start:
                continue
            if all(abs((s - t).total_seconds()) >= gap_h * 3600 for t in taken):
                return s
    return None


def to_markdown(p: dict) -> str:
    lines = [f"# Post plan · expected ${p['total_ev']:.2f}", "",
             "Expected $ uses your ledger's median views per platform (or the default), the campaign's floor and cap, "
             f"and a {p['assumptions']['realization']:.0%} realized rate. It is a planning number, not a promise.", "",
             *(["Fit = how clips of this length and lane have done on that account (the smarter mix); it scales the "
                "expected views.", ""] if any(x.get("fit", 1.0) != 1.0 for x in p["posts"]) else []),
             *([f"{p['unpriced']} post(s) have no pay rate in their brief (add campaign.cpm_usd): they are ordered by "
                "expected views and show n/a.", ""] if p.get("unpriced") else []),
             "| Post at | Submit by | Account | Clip | Lane | Originality | Fit | Exp. $ | Reach floor |",
             "|---|---|---|---|---|---|---|---|---|"]
    for x in p["posts"]:
        pa, sb = dt.datetime.fromisoformat(x["post_at"]), dt.datetime.fromisoformat(x["submit_by"])
        sb_s = sb.strftime("%H:%M") if sb.date() == pa.date() else sb.strftime("%a %b %d %H:%M")
        lines.append(f"| {pa.strftime('%a %b %d %H:%M')} | {sb_s} | {x['account']} ({x['platform']}) | "
                     f"{x['clip']}{' (own cut)' if x['unique_cut'] else ''} | {x['lane'] or '-'} | "
                     f"{x['originality'] if x['originality'] is not None else '-'} | x{x.get('fit', 1.0):.2f} | "
                     f"{'n/a' if x['ev_usd'] is None else format(x['ev_usd'], '.2f')} | {x['p_floor']:.0%} |")
    if p["skipped"]:
        lines += ["", "Not scheduled:", ""] + [f"- {s['clip']} on {s['account']} ({s['platform']}): {s['why']}"
                                               for s in p["skipped"][:30]]
    lines += ["", "After posting each clip, run `clipengine posted <clip> --run <run_dir> --url <post url>` and submit it "
              "to the campaign before the submit-by time."]
    return "\n".join(lines) + "\n"


def to_ics(p: dict) -> str:
    def ts(s):
        return dt.datetime.fromisoformat(s).astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    ev = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//ClipEngine//post plan//EN"]
    for i, x in enumerate(p["posts"]):
        summary = f"Post {x['clip']} on {x['account']} ({x['platform']})"
        desc = (f"{x['campaign']}. Submit by {x['submit_by'][11:16]}. File: {Path(x['file']).name}. "
                + (f"Expected ${x['ev_usd']:.2f}." if x["ev_usd"] is not None else "")).replace(",", "\\,").replace(";", "\\;")
        ev += ["BEGIN:VEVENT", f"UID:clipengine-{i}-{ts(x['post_at'])}@local", f"DTSTAMP:{ts(x['post_at'])}",
               f"DTSTART:{ts(x['post_at'])}", f"DTEND:{ts(x['submit_by'])}",
               f"SUMMARY:{summary.replace(',', chr(92) + ',')}", f"DESCRIPTION:{desc}",
               "BEGIN:VALARM", "TRIGGER:-PT5M", "ACTION:DISPLAY", f"DESCRIPTION:{summary}", "END:VALARM", "END:VEVENT"]
    ev.append("END:VCALENDAR")
    return "\r\n".join(ev) + "\r\n"


def write(p: dict, out_dir: Path) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    files = {"json": out_dir / "post_plan.json", "md": out_dir / "post_plan.md", "ics": out_dir / "post_plan.ics"}
    files["json"].write_text(json.dumps(p, indent=1))
    files["md"].write_text(to_markdown(p))
    files["ics"].write_bytes(to_ics(p).encode())  # keep the CRLF line ends calendars expect
    return {k: str(v) for k, v in files.items()}
