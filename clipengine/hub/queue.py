"""The posting queue: schedule clip versions onto accounts, keep each account at a calm pace, post when due.

Pacing (per account): at most `per_day` posts in any rolling 24 hours (capped well under the platform's own limit,
see store.LIMITS), at least `gap_h` hours between posts, at the usual posting times (payout.SLOTS) unless you
pick a time. YouTube uploads also stay under the Google project's daily upload quota across all channels.

Originality rules (same as the payout planner): a video file goes to one brand only. A brand may cross-post its own
file to its own Instagram, Facebook, TikTok and YouTube; a second brand needs its own cut (`clipengine accounts`).
The same file is never queued twice on one account.

Statuses: queued -> posting -> posted | sent_to_inbox | dry_run_ok | failed; or cancelled / blocked (needs a choice).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from . import store
from .platforms import PUBLISHERS, PostError, check_video, refresh

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL, platform TEXT NOT NULL, brand TEXT,
  run TEXT, clip TEXT, version INTEGER, file TEXT NOT NULL, sha TEXT NOT NULL,
  caption TEXT, title TEXT, options TEXT, post_at REAL NOT NULL, status TEXT NOT NULL,
  attempts INTEGER DEFAULT 0, last_error TEXT, remote_id TEXT, url TEXT, note TEXT,
  dry_run INTEGER DEFAULT 0, demo INTEGER DEFAULT 0, log TEXT, created REAL, updated REAL, finished REAL);
CREATE INDEX IF NOT EXISTS jobs_due ON jobs(status, post_at);
CREATE INDEX IF NOT EXISTS jobs_acct ON jobs(account_id, post_at);
"""
ACTIVE = ("queued", "posting", "posted", "sent_to_inbox", "blocked")   # count toward pace and duplicate checks
BACKOFF = (300, 1200, 3600)    # seconds before retries 1, 2, 3
MAX_ATTEMPTS = 4
SLOTS = ("09:30", "12:00", "17:30", "20:30", "22:00")

_lock = threading.RLock()


def connect(path: Path | None = None) -> sqlite3.Connection:
    con = sqlite3.connect(str(path or (store.hub_dir() / "queue.db")), timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


# ------------------------------------------------------------------ captions
_FIELD = re.compile(r"\{(\w+)\}")


def render_template(tpl: str, values: dict) -> str:
    """{caption} {title} {hashtags} {campaign} {brand} {account}; unknown names are left out. No attribute access."""
    out = _FIELD.sub(lambda m: str(values.get(m.group(1), "") or ""), tpl or "")
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def norm_hashtags(s: str) -> str:
    tags = [t.strip().lstrip("#") for t in re.split(r"[\s,]+", s or "") if t.strip().lstrip("#")]
    seen, out = set(), []
    for t in tags:
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append("#" + t)
    return " ".join(out)


def build_text(account: dict, clip: dict) -> tuple[str, str]:
    st = account["settings"]
    vals = {"caption": clip.get("caption") or "", "title": clip.get("title") or "",
            "campaign": clip.get("campaign") or "", "brand": account.get("brand") or "", "account": account["name"],
            "hashtags": norm_hashtags(" ".join(filter(None, [clip.get("hashtags") or "", st.get("hashtags") or ""])))}
    caption = render_template(st.get("caption_template") or "{caption}", vals)
    title = render_template(st.get("title_template") or "{title}", vals)
    return caption, title


# ------------------------------------------------------------------ pacing
def _taken(con, account_id: str) -> list[float]:
    return [r[0] for r in con.execute(
        f"SELECT post_at FROM jobs WHERE account_id=? AND status IN ({','.join('?' * len(ACTIVE))})",
        (account_id, *ACTIVE))]


def pace_problem(con, account: dict, at: float, ignore_job: str | None = None) -> str | None:
    """Why posting on `account` at `at` would break its pace, or None."""
    st = account["settings"]
    rows = con.execute(
        f"SELECT id, post_at FROM jobs WHERE account_id=? AND status IN ({','.join('?' * len(ACTIVE))})",
        (account["id"], *ACTIVE)).fetchall()
    times = [r["post_at"] for r in rows if r["id"] != ignore_job]
    gap = st["gap_h"] * 3600
    near = [t for t in times if abs(t - at) < gap]
    if near:
        return f"{account['name']} already has a post within {st['gap_h']:g} h of that time"
    # every rolling 24 h window that contains `at` must hold at most per_day posts
    all_t = sorted(times + [at])
    for s in (x for x in all_t if at - 86400 < x <= at):
        if sum(1 for x in all_t if s <= x < s + 86400) > st["per_day"]:
            return f"{account['name']} would go over {st['per_day']} posts in 24 hours"
    if account["platform"] == "youtube" and not account.get("demo"):
        day0 = at - 86400
        n = con.execute("SELECT COUNT(*) FROM jobs WHERE platform='youtube' AND demo=0 AND post_at>? AND post_at<=? "
                        f"AND status IN ({','.join('?' * len(ACTIVE))})", (day0, at, *ACTIVE)).fetchone()[0]
        if n >= store.YOUTUBE_PROJECT_DAILY:
            return "the Google project's daily upload quota would be used up"
    return None


def next_slot(con, account: dict, after: float | None = None, days: int = 14, tz=None) -> float | None:
    """The first usual posting time from `after` on that keeps the account's pace."""
    after = after or time.time()
    tz = tz or dt.datetime.now().astimezone().tzinfo
    start = dt.datetime.fromtimestamp(after, tz)
    for d in range(days):
        day = (start + dt.timedelta(days=d)).date()
        for s in SLOTS:
            h, m = map(int, s.split(":"))
            at = dt.datetime.combine(day, dt.time(h, m), tzinfo=tz).timestamp()
            if at < after:
                continue
            if pace_problem(con, account, at) is None:
                return at
    return None


# ------------------------------------------------------------------ scheduling
def clip_info(run_dir: Path, clip: str, version: int | None = None) -> dict:
    """The file and text for one clip version from a run's scores.json."""
    d = json.loads((Path(run_dir) / "scores.json").read_text())
    row = next((r for r in d.get("clips", []) if Path(r.get("path", "")).stem == clip or r.get("name") == clip), None)
    if row is None:
        raise KeyError(f"no clip {clip!r} in this run")
    vs = row.get("versions") or [{"v": 1, "path": row["path"]}]
    v = int(version or row.get("version") or len(vs))
    if not 1 <= v <= len(vs):
        raise KeyError(f"clip {clip} has no version {v}")
    path = Path(vs[v - 1]["path"])
    if not path.is_absolute():
        path = Path(run_dir) / path
    camp = ((d.get("brief") or {}).get("campaign") or {})
    tags = camp.get("hashtags") or camp.get("required_hashtags") or []
    if isinstance(tags, str):
        tags = tags.split()
    return {"run": str(run_dir), "clip": clip, "version": v, "file": path, "title": row.get("title") or clip,
            "caption": row.get("caption") or row.get("title") or "", "hashtags": " ".join(tags),
            "campaign": camp.get("name") or d.get("campaign") or "",
            "compliance": (row.get("compliance") or {}).get("status"),
            "exports": {x.get("account"): x.get("path") for x in row.get("account_exports") or []}}


def _probe(path: Path) -> dict:
    try:
        from ..util import ffprobe
        return ffprobe(path)
    except Exception:
        return {}


def schedule(con, clip: dict, account_ids: list[str], when: str | float | None = "auto",
             tiktok: dict | None = None, dry_run: bool | None = None) -> dict:
    """Queue one clip version on each account. Returns {"jobs": [...], "skipped": [{"account", "why"}]}.
    `when`: "auto" (next free slot per account), "now", an ISO time, or epoch seconds."""
    if clip.get("compliance") == "FAIL":
        raise ValueError("This clip failed the campaign's compliance check; fix it before posting")
    jobs, skipped = [], []
    info = None
    with _lock:
        for aid in account_ids:
            a = store.get_account(aid)
            st = a["settings"]
            # a brand's own cut from `clipengine accounts`, if one exists for this brand
            f = Path(clip["exports"].get(a["brand"]) or clip["file"])
            if not f.is_file():
                skipped.append({"account": a["name"], "why": f"file not found: {f.name}"})
                continue
            sha = file_sha(f)
            other = con.execute(
                f"SELECT brand, account_id FROM jobs WHERE sha=? AND status IN ({','.join('?' * len(ACTIVE))})",
                (sha, *ACTIVE)).fetchall()
            if any(r["account_id"] == aid for r in other):
                skipped.append({"account": a["name"], "why": "this exact file is already queued or posted here"})
                continue
            if any(r["brand"] != a["brand"] for r in other):
                skipped.append({"account": a["name"], "why": "this exact file already went to another brand; make a "
                                "separate cut for this brand first (clipengine accounts RUN CLIP --accounts ...)"})
                continue
            info = info if (info is not None and f == Path(clip["file"])) else _probe(f)
            probs = check_video(a["platform"], info)
            if probs:
                skipped.append({"account": a["name"], "why": "; ".join(probs)})
                continue
            opts = {k: st.get(k) for k in ("share_to_feed", "youtube_privacy", "made_for_kids", "synthetic_media",
                                           "tiktok_mode")}
            opts["duration"] = info.get("duration")
            opts["ceiling"] = store.LIMITS[a["platform"]]["ceiling"]
            status = "queued"
            note = None
            if a["platform"] == "tiktok" and st["tiktok_mode"] == "direct":
                err = _tiktok_choice(tiktok or {})
                if err:
                    skipped.append({"account": a["name"], "why": err})
                    continue
                opts.update({k: (tiktok or {}).get(k) for k in ("privacy_level", "allow_comment", "allow_duet",
                                                                 "allow_stitch", "brand_content", "brand_organic",
                                                                 "is_aigc")})
            if a["platform"] == "youtube" and st.get("made_for_kids") is None:
                status, note = "blocked", "Set 'made for kids' for this channel, then press Retry"
            caption, title = build_text(a, clip)
            opts["title"] = title
            at = _resolve_when(con, a, when)
            if isinstance(at, str):
                skipped.append({"account": a["name"], "why": at})
                continue
            now = time.time()
            jid = uuid.uuid4().hex[:12]
            dry = bool(store.global_dry_run() or st["dry_run"]) if dry_run is None else bool(dry_run)
            con.execute("INSERT INTO jobs (id, account_id, platform, brand, run, clip, version, file, sha, caption, "
                        "title, options, post_at, status, note, dry_run, demo, log, created, updated) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (jid, aid, a["platform"], a["brand"], clip["run"], clip["clip"], clip["version"], str(f), sha,
                         caption, title, json.dumps(opts), at, status, note, int(dry), int(bool(a.get("demo"))), "[]",
                         now, now))
            jobs.append(jid)
        con.commit()
    return {"jobs": [job_row(con, j) for j in jobs], "skipped": skipped}


def _tiktok_choice(t: dict) -> str | None:
    """TikTok's Direct Post guidelines: the poster picks privacy (no default) and confirms the music usage
    declaration; branded content can't be private."""
    if t.get("privacy_level") not in ("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY"):
        return "pick who can see the TikTok post"
    if not t.get("consent"):
        return "agree to TikTok's Music Usage Confirmation to post directly"
    if t.get("brand_content") and t["privacy_level"] == "SELF_ONLY":
        return "branded content can't be private on TikTok"
    return None


def _resolve_when(con, account: dict, when) -> float | str:
    if when in (None, "", "auto"):
        at = next_slot(con, account)
        return at if at is not None else "no free posting time in the next 14 days at this pace"
    if when == "now":
        at = time.time()
    elif isinstance(when, (int, float)):
        at = float(when)
    else:
        try:
            d = dt.datetime.fromisoformat(str(when))
        except ValueError:
            return f"can't read the time {when!r}"
        if d.tzinfo is None:
            d = d.astimezone()
        at = d.timestamp()
    prob = pace_problem(con, account, at)
    if prob:
        nxt = next_slot(con, account, at)
        when_s = dt.datetime.fromtimestamp(nxt).strftime("%a %H:%M") if nxt else "none in 14 days"
        return f"{prob} (next free time: {when_s})"
    return at


def import_plan(con, plan_path: Path, tiktok: dict | None = None) -> dict:
    """Queue a payout plan (post_plan.json from `clipengine plan`). Plan accounts map to hub accounts by brand
    and platform; plan times are kept when they fit the pace, otherwise the next free slot is used."""
    p = json.loads(Path(plan_path).read_text())
    accts = store.accounts()
    out = {"jobs": [], "skipped": []}
    for post in p.get("posts", []):
        a = next((x for x in accts if x["brand"] == store._slug(post["account"]) and x["platform"] == post["platform"]),
                 None)
        if not a:
            out["skipped"].append({"account": f"{post['account']} ({post['platform']})",
                                   "why": "no connected account with this brand and platform"})
            continue
        f = Path(post["file"])
        clip = {"run": str(f.parent.parent if f.parent.name == "clips" else f.parent), "clip": post["clip"],
                "version": None, "file": f, "title": post.get("clip"), "caption": post.get("caption") or "",
                "hashtags": "", "campaign": post.get("campaign") or "", "exports": {}}
        at = dt.datetime.fromisoformat(post["post_at"]).timestamp()
        if at < time.time():
            at = "auto"
        r = schedule(con, clip, [a["id"]], at, tiktok)
        if r["skipped"] and at != "auto":
            r = schedule(con, clip, [a["id"]], "auto", tiktok)
        out["jobs"] += r["jobs"]
        out["skipped"] += r["skipped"]
    return out


def job_row(con, jid: str) -> dict:
    r = con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    if not r:
        raise KeyError(f"no job {jid!r}")
    d = dict(r)
    d["options"] = json.loads(d["options"] or "{}")
    d["log"] = json.loads(d["log"] or "[]")
    d["file_name"] = Path(d["file"]).name
    d.pop("sha", None)
    return d


def list_jobs(con, limit: int = 200) -> list[dict]:
    ids = [r[0] for r in con.execute(
        "SELECT id FROM jobs ORDER BY CASE WHEN status IN ('queued','posting','blocked') THEN 0 ELSE 1 END, "
        "post_at DESC LIMIT ?", (limit,))]
    return [job_row(con, j) for j in ids]


def act(con, jid: str, action: str) -> dict:
    j = job_row(con, jid)
    with _lock:
        if action == "cancel":
            if j["status"] not in ("queued", "blocked", "failed"):
                raise ValueError(f"can't cancel a job that is {j['status']}")
            _set(con, jid, status="cancelled")
        elif action in ("retry", "now"):
            if j["status"] not in ("queued", "blocked", "failed", "dry_run_ok", "cancelled"):
                raise ValueError(f"can't do that to a job that is {j['status']}")
            a = store.get_account(j["account_id"])
            at = time.time() if action == "now" else max(time.time(), j["post_at"])
            prob = pace_problem(con, a, at, ignore_job=jid)
            if prob:
                raise ValueError(prob)
            opts = j["options"]
            if a["platform"] == "youtube":
                opts["made_for_kids"] = a["settings"].get("made_for_kids")
                if opts["made_for_kids"] is None:
                    raise ValueError("set 'made for kids' for this channel first")
            dry = bool(store.global_dry_run() or a["settings"]["dry_run"])
            _set(con, jid, status="queued", post_at=at, attempts=0, last_error=None, options=json.dumps(opts),
                 dry_run=int(dry), note=None)
        else:
            raise ValueError(f"unknown action {action!r}")
    return job_row(con, jid)


def _set(con, jid: str, **kw) -> None:
    kw["updated"] = time.time()
    con.execute(f"UPDATE jobs SET {', '.join(k + '=?' for k in kw)} WHERE id=?", (*kw.values(), jid))
    con.commit()


# ------------------------------------------------------------------ the worker
def _transport_for(job: dict):
    """Demo accounts share one mock (so their history adds up like a real account's); a dry run gets a fresh,
    empty mock every time; everything else is real HTTPS."""
    from .mock import Mock
    from .transport import MockTransport, Transport
    if job["demo"]:
        return MockTransport()
    if job["dry_run"]:
        return MockTransport(Mock(tiktok_privacy=("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR",
                                                  "SELF_ONLY")))
    return Transport()


def tick(con, now: float | None = None, transport_factory=None, sleep=time.sleep, poll: dict | None = None,
         ledger_db=None) -> list[dict]:
    """Post every due job, one per account at a time. Returns the finished job rows."""
    now = now or time.time()
    done = []
    with _lock:
        due = con.execute("SELECT id FROM jobs WHERE status='queued' AND post_at<=? ORDER BY post_at",
                          (now,)).fetchall()
        claimed, busy = [], set()
        for (jid,) in due:
            j = job_row(con, jid)
            if j["account_id"] in busy:
                continue
            try:
                a = store.get_account(j["account_id"])
            except KeyError:
                _set(con, jid, status="failed", last_error="the account was removed", finished=time.time())
                continue
            if not a["settings"]["enabled"]:
                continue
            cur = con.execute("UPDATE jobs SET status='posting', updated=? WHERE id=? AND status='queued'",
                              (time.time(), jid))
            if cur.rowcount:
                busy.add(j["account_id"])
                claimed.append((jid, a))
        con.commit()
    for jid, a in claimed:
        done.append(_post_one(con, jid, a, transport_factory or _transport_for, sleep, poll or {}, ledger_db))
    return done


def _post_one(con, jid: str, a: dict, transport_factory, sleep, poll: dict, ledger_db) -> dict:
    j = job_row(con, jid)
    t = transport_factory(j)
    if (j["dry_run"] or j["demo"]) and not poll:
        poll = {"poll_every": 0.3}   # the mock finishes "processing" at once; don't wait like for a real upload
    try:
        f = Path(j["file"])
        if not f.is_file():
            raise PostError(f"the clip file is gone: {f.name}")
        if file_sha(f) != con.execute("SELECT sha FROM jobs WHERE id=?", (jid,)).fetchone()[0]:
            raise PostError("the clip file changed after it was queued; schedule it again")
        token = _token(a, j, t)
        opts = dict(j["options"])
        res = PUBLISHERS[a["platform"]](t, a, token, f, j["caption"] or "", opts, sleep=sleep, **poll)
        status = "dry_run_ok" if j["dry_run"] else res["state"]
        note = res.get("note")
        if j["dry_run"]:
            note = f"Dry run: {len(t.calls)} API calls checked against the mock, nothing was posted"
        elif j["demo"]:
            note = f"Demo: {note or 'posted'} on the built-in mock; nothing left this computer"
        real_url = None if (j["dry_run"] or j["demo"]) else res.get("url")
        _set(con, jid, status=status, remote_id=res.get("remote_id"), url=real_url,
             note=note, log=json.dumps(t.calls[-40:]), finished=time.time(), last_error=None)
        if status == "posted" and res.get("url") and not j["demo"]:
            _ledger(j, res["url"], a["platform"], ledger_db, a.get("name"))
    except PostError as e:
        attempts = j["attempts"] + 1
        log = json.dumps(t.calls[-40:])
        if e.code == "needs_choice":
            _set(con, jid, status="blocked", note=str(e), attempts=attempts, log=log)
        elif e.retryable and attempts < MAX_ATTEMPTS:
            wait = e.retry_after or BACKOFF[min(attempts - 1, len(BACKOFF) - 1)]
            _set(con, jid, status="queued", post_at=time.time() + wait, attempts=attempts, last_error=str(e), log=log)
        else:
            msg = str(e) + (" (reconnect this account)" if e.reconnect else "")
            _set(con, jid, status="failed", attempts=attempts, last_error=msg, log=log, finished=time.time())
    except Exception as e:   # a bug or an unexpected answer: fail this job, keep the worker alive
        _set(con, jid, status="failed", attempts=j["attempts"] + 1, last_error=f"{type(e).__name__}: {e}"[:400],
             log=json.dumps(t.calls[-40:]), finished=time.time())
    return job_row(con, jid)


def _token(a: dict, j: dict, t) -> dict:
    if j["dry_run"] and not j["demo"]:
        return {"access_token": "dry-run-token"}   # a dry run never touches the real token
    tok = store.get_token(a["id"])
    if not tok.get("access_token"):
        raise PostError("this account is not connected", reconnect=True)
    new = refresh(a["platform"], store.get_app(store.APP_OF[a["platform"]]), tok, t)
    if new:
        store.set_token(a["id"], new)
        tok = new
    return tok


def _ledger(j: dict, url: str, platform: str, ledger_db, account: str | None = None) -> None:
    """Record the post in the learning ledger, with the account it went out on (the smarter mix learns per
    account). The full path is tried first: a per-account cut has the same file name as the original."""
    try:
        from .. import ledger as L
        con = L.connect(ledger_db)
        try:
            ref = j["file"] if L.find_clip(con, j["file"]) is not None else Path(j["file"]).name
            L.log_post(con, ref, url, platform, account=account)
        finally:
            con.close()
    except Exception:
        pass   # the clip may not be in the learning ledger; posting still counts


# ------------------------------------------------------------------ background worker
_worker = {"thread": None, "stop": None}


def start_worker(interval: float = 20.0) -> None:
    """Run tick() every `interval` seconds in a daemon thread (once per process). CLIPENGINE_HUB_WORKER=0 turns
    it off (tests, or when `clipengine hub worker` runs elsewhere)."""
    import os
    if os.environ.get("CLIPENGINE_HUB_WORKER", "1") == "0":
        return
    if _worker["thread"] and _worker["thread"].is_alive():
        return
    stop = threading.Event()

    def loop():
        con = connect()
        while not stop.is_set():
            try:
                tick(con)
            except Exception:
                pass
            stop.wait(interval)

    th = threading.Thread(target=loop, name="clipengine-hub", daemon=True)
    _worker.update(thread=th, stop=stop)
    th.start()


def tick_soon() -> None:
    """Post what is due now, in the background (a real upload can take minutes)."""
    def run():
        con = connect()
        try:
            tick(con)
        finally:
            con.close()
    threading.Thread(target=run, name="clipengine-hub-tick", daemon=True).start()


def stop_worker() -> None:
    if _worker["stop"]:
        _worker["stop"].set()
