"""Sniper state: one SQLite file under ~/.clipengine/sniper (override with CLIPENGINE_SNIPER_DIR), outside the repo.

campaigns  a brief plus how to treat new videos (auto start or ask, filters, hold runs when rules change)
sources    the places one campaign drops videos or rules, with polling state (ETag, next check, back-off)
items      every video ever seen for a campaign (deduplicated across its sources)
rules      text snapshots of rules docs/pages; a new snapshot that differs from the last is a rule change
runs       one `clipengine run` per new video: queued, needs_ok, waiting_rules, running, done, failed, skipped, ...
events     what happened, newest first, for the page
suggestions folders, channels and docs linked from a campaign's docs that you might want to watch too
settings   the Google API key (file mode 0600) and other small values
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from . import sources as S

_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns(
  id TEXT PRIMARY KEY, name TEXT NOT NULL, brief TEXT, n INTEGER, flags TEXT DEFAULT '[]',
  caption TEXT DEFAULT 'hormozi', mode TEXT DEFAULT 'auto', max_age_h REAL DEFAULT 48, backfill INTEGER DEFAULT 1,
  include TEXT DEFAULT '', exclude TEXT DEFAULT '', min_minutes REAL, max_minutes REAL,
  hold_on_rules INTEGER DEFAULT 1, rules_pending INTEGER DEFAULT 0, paused INTEGER DEFAULT 0, demo INTEGER DEFAULT 0,
  created REAL);
CREATE TABLE IF NOT EXISTS sources(
  id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, kind TEXT NOT NULL, url TEXT NOT NULL, ref TEXT, meta TEXT DEFAULT '{}',
  interval_s INTEGER, etag TEXT, last_modified TEXT, last_check REAL, next_check REAL DEFAULT 0,
  status TEXT DEFAULT 'new', last_error TEXT, fails INTEGER DEFAULT 0, baseline_done INTEGER DEFAULT 0,
  items_seen INTEGER DEFAULT 0, created REAL, UNIQUE(campaign_id, url));
CREATE TABLE IF NOT EXISTS items(
  campaign_id TEXT, key TEXT, source_id TEXT, url TEXT, title TEXT, published REAL, duration REAL, first_seen REAL,
  PRIMARY KEY(campaign_id, key));
CREATE TABLE IF NOT EXISTS rules(
  id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT, source_id TEXT, at REAL, sha TEXT, text TEXT, diff TEXT,
  label TEXT, acked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY, campaign_id TEXT, item_key TEXT, url TEXT, title TEXT, status TEXT, reason TEXT,
  created REAL, started REAL, finished REAL, cmd TEXT, log_tail TEXT, run_dir TEXT, exit_code INTEGER,
  found_after_s REAL, backfill INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, campaign_id TEXT, source_id TEXT, kind TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS suggestions(
  campaign_id TEXT, url TEXT, label TEXT, dismissed INTEGER DEFAULT 0, at REAL, PRIMARY KEY(campaign_id, url));
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS quota(day TEXT PRIMARY KEY, units INTEGER);
"""

CAPTIONS = ("default", "hormozi", "pill", "lime", "oneword", "cine", "clean")
FLAGS = ("--hook-overlay", "--punch-ins", "--silence-cut", "--variants", "--no-llm", "--no-vision")
ACTIVE = ("queued", "needs_ok", "waiting_rules", "running")


def home() -> Path:
    d = Path(os.environ.get("CLIPENGINE_SNIPER_DIR") or (Path.home() / ".clipengine" / "sniper"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def connect(path: Path | None = None) -> sqlite3.Connection:
    con = sqlite3.connect(str(path or home() / "sniper.db"), timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _d(r) -> dict | None:
    return dict(r) if r is not None else None


# ------------------------------------------------------------------ settings
def google_key(con) -> str | None:
    env = os.environ.get("CLIPENGINE_GOOGLE_API_KEY")
    if env:
        return env.strip()
    f = home() / "google_api_key"
    return f.read_text().strip() or None if f.exists() else None


def set_google_key(key: str | None) -> None:
    f = home() / "google_api_key"
    if not key:
        f.unlink(missing_ok=True)
        return
    if not re.fullmatch(r"[\w-]{20,60}", key.strip()):
        raise ValueError("that doesn't look like a Google API key (it starts with AIza and has no spaces)")
    f.write_text(key.strip())
    os.chmod(f, 0o600)


def get_setting(con, k: str, default=None):
    r = con.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return json.loads(r["v"]) if r else default


def set_setting(con, k: str, v) -> None:
    with _lock:
        con.execute("INSERT OR REPLACE INTO settings(k, v) VALUES(?, ?)", (k, json.dumps(v)))
        con.commit()


YT_DAILY = int(os.environ.get("CLIPENGINE_YT_DAILY_UNITS") or 3000)   # of YouTube's 10,000 free units a day


def _day(now: float) -> str:
    # YouTube's quota resets at midnight Pacific; UTC-8 is close enough for a safety margin
    return time.strftime("%Y-%m-%d", time.gmtime(now - 8 * 3600))


def quota_used(con, now: float | None = None) -> int:
    r = con.execute("SELECT units FROM quota WHERE day=?", (_day(now or time.time()),)).fetchone()
    return r["units"] if r else 0


def add_quota(con, units: int, now: float | None = None) -> None:
    if units:
        with _lock:
            con.execute("INSERT INTO quota(day, units) VALUES(?, ?) ON CONFLICT(day) DO UPDATE SET units=units+?",
                        (_day(now or time.time()), units, units))
            con.commit()


# ------------------------------------------------------------------ campaigns
def _clean_campaign(d: dict, briefs_dir: Path | None) -> dict:
    out = {}
    if "name" in d:
        out["name"] = str(d["name"] or "").strip()[:80] or "Campaign"
    if "brief" in d:
        b = str(d["brief"] or "").strip()
        if b:
            p = Path(b)
            if not p.is_absolute() and briefs_dir is not None:
                p = briefs_dir / p.name
            if p.suffix not in (".yaml", ".yml"):
                raise ValueError("the brief must be a .yaml file")
            if not p.exists():
                raise ValueError(f"no brief called {p.name}")
            b = str(p)
        out["brief"] = b or None
    if "n" in d:
        out["n"] = max(1, min(30, int(d["n"]))) if d["n"] not in (None, "") else None
    if "flags" in d:
        out["flags"] = json.dumps([f for f in (d["flags"] or []) if f in FLAGS])
    if "caption" in d:
        out["caption"] = d["caption"] if d["caption"] in CAPTIONS else "hormozi"
    if "mode" in d:
        if d["mode"] not in ("auto", "ask"):
            raise ValueError("mode is auto or ask")
        out["mode"] = d["mode"]
    for k, lo, hi in (("max_age_h", 0, 24 * 60), ("min_minutes", 0, 24 * 60), ("max_minutes", 0, 24 * 60)):
        if k in d:
            out[k] = None if d[k] in (None, "") else max(lo, min(hi, float(d[k])))
    if "backfill" in d:
        out["backfill"] = max(0, min(10, int(d["backfill"] or 0)))
    for k in ("include", "exclude"):
        if k in d:
            v = str(d[k] or "").strip()[:300]
            if v:
                try:
                    re.compile(v, re.I)
                except re.error as e:
                    raise ValueError(f"{k} isn't a valid pattern: {e}") from e
            out[k] = v
    for k in ("hold_on_rules", "paused", "demo"):
        if k in d:
            out[k] = 1 if d[k] else 0
    return out


def add_campaign(con, d: dict, briefs_dir: Path | None = None, now: float | None = None) -> dict:
    vals = {"name": "Campaign", **_clean_campaign({"name": d.get("name"), **d}, briefs_dir)}
    cid = new_id("cmp")
    with _lock:
        cols = ["id", "created", *vals]
        con.execute(f"INSERT INTO campaigns({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                    [cid, now or time.time(), *vals.values()])
        con.commit()
    event(con, cid, None, "campaign", f"started watching for '{vals['name']}'")
    return campaign(con, cid)


def update_campaign(con, cid: str, d: dict, briefs_dir: Path | None = None) -> dict:
    vals = _clean_campaign(d, briefs_dir)
    if vals:
        with _lock:
            con.execute(f"UPDATE campaigns SET {','.join(k + '=?' for k in vals)} WHERE id=?", [*vals.values(), cid])
            con.commit()
    return campaign(con, cid)


def campaign(con, cid: str) -> dict | None:
    c = _d(con.execute("SELECT * FROM campaigns WHERE id=?", (cid,)).fetchone())
    if c:
        c["flags"] = json.loads(c["flags"] or "[]")
    return c


def campaigns(con) -> list[dict]:
    return [campaign(con, r["id"]) for r in con.execute("SELECT id FROM campaigns ORDER BY created")]


def remove_campaign(con, cid: str) -> None:
    with _lock:
        for t in ("sources", "items", "rules", "events", "suggestions"):
            con.execute(f"DELETE FROM {t} WHERE campaign_id=?", (cid,))
        con.execute("UPDATE runs SET status='canceled', reason='campaign removed' WHERE campaign_id=? AND status IN "
                    "('queued','needs_ok','waiting_rules')", (cid,))
        con.execute("DELETE FROM campaigns WHERE id=?", (cid,))
        con.commit()


# ------------------------------------------------------------------ sources
def add_source(con, cid: str, url: str, interval_min: float | None = None, now: float | None = None) -> dict:
    if not campaign(con, cid):
        raise ValueError("no such campaign")
    kind, ref = S.classify(url)
    if kind == "web":
        url = ref["url"]
    default, floor = S.INTERVALS[kind]
    iv = default if interval_min in (None, "") else max(floor, int(float(interval_min) * 60))
    sid = new_id("src")
    with _lock:
        try:
            con.execute("INSERT INTO sources(id, campaign_id, kind, url, ref, interval_s, next_check, created) "
                        "VALUES(?,?,?,?,?,?,?,?)", (sid, cid, kind, url.strip(), json.dumps(ref), iv, 0,
                                                    now or time.time()))
        except sqlite3.IntegrityError as e:
            raise ValueError("this campaign already watches that address") from e
        con.execute("UPDATE suggestions SET dismissed=1 WHERE campaign_id=? AND url=?", (cid, url.strip()))
        con.commit()
    event(con, cid, sid, "source", f"watching {kind_label(kind)} {short(url)} every {iv // 60} min")
    return source(con, sid)


def kind_label(kind: str) -> str:
    return {"youtube": "YouTube", "drive": "Drive folder", "gdoc": "Google Doc", "web": "page"}.get(kind, kind)


def short(url: str, n: int = 60) -> str:
    u = re.sub(r"^https?://(www\.)?", "", url)
    return u if len(u) <= n else u[:n - 1] + "…"


def source(con, sid: str) -> dict | None:
    s = _d(con.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone())
    if s:
        s["ref"], s["meta"] = json.loads(s["ref"] or "{}"), json.loads(s["meta"] or "{}")
    return s


def sources_of(con, cid: str | None = None) -> list[dict]:
    q = "SELECT id FROM sources" + (" WHERE campaign_id=?" if cid else "") + " ORDER BY created"
    return [source(con, r["id"]) for r in con.execute(q, (cid,) if cid else ())]


def update_source(con, sid: str, **kw) -> None:
    for k in ("ref", "meta"):
        if k in kw and not isinstance(kw[k], str):
            kw[k] = json.dumps(kw[k])
    with _lock:
        con.execute(f"UPDATE sources SET {','.join(k + '=?' for k in kw)} WHERE id=?", [*kw.values(), sid])
        con.commit()


def remove_source(con, sid: str) -> None:
    with _lock:
        con.execute("DELETE FROM sources WHERE id=?", (sid,))
        con.commit()


# ------------------------------------------------------------------ events, runs, rules
def event(con, cid: str | None, sid: str | None, kind: str, text: str, now: float | None = None) -> None:
    with _lock:
        con.execute("INSERT INTO events(at, campaign_id, source_id, kind, text) VALUES(?,?,?,?,?)",
                    (now or time.time(), cid, sid, kind, text[:500]))
        con.execute("DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 1000)")
        con.commit()


def events(con, limit: int = 100, cid: str | None = None) -> list[dict]:
    q = "SELECT * FROM events" + (" WHERE campaign_id=?" if cid else "") + " ORDER BY id DESC LIMIT ?"
    return [dict(r) for r in con.execute(q, (cid, limit) if cid else (limit,))]


def run(con, rid: str) -> dict | None:
    r = _d(con.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone())
    if r:
        r["cmd"] = json.loads(r["cmd"]) if r.get("cmd") else None
    return r


def runs(con, limit: int = 100, cid: str | None = None) -> list[dict]:
    q = "SELECT id FROM runs" + (" WHERE campaign_id=?" if cid else "") + " ORDER BY created DESC LIMIT ?"
    return [run(con, r["id"]) for r in con.execute(q, (cid, limit) if cid else (limit,))]


def set_run(con, rid: str, **kw) -> None:
    if "cmd" in kw and not isinstance(kw["cmd"], str):
        kw["cmd"] = json.dumps(kw["cmd"])
    with _lock:
        con.execute(f"UPDATE runs SET {','.join(k + '=?' for k in kw)} WHERE id=?", [*kw.values(), rid])
        con.commit()


def add_run(con, cid: str, it: S.Item, status: str, reason: str = "", now: float | None = None,
            backfill: bool = False) -> dict:
    now = now or time.time()
    rid = new_id("run")
    found = None if it.published is None else max(0.0, now - it.published)
    with _lock:
        con.execute("INSERT INTO runs(id, campaign_id, item_key, url, title, status, reason, created, found_after_s, "
                    "backfill) VALUES(?,?,?,?,?,?,?,?,?,?)", (rid, cid, it.key, it.url, it.title, status, reason, now,
                                                            found, 1 if backfill else 0))
        con.commit()
    return run(con, rid)


def last_rules(con, sid: str) -> dict | None:
    return _d(con.execute("SELECT * FROM rules WHERE source_id=? ORDER BY id DESC LIMIT 1", (sid,)).fetchone())


def rule_changes(con, cid: str, limit: int = 10) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT id, source_id, at, diff, label, acked FROM rules WHERE campaign_id=? "
                                         "AND diff IS NOT NULL ORDER BY id DESC LIMIT ?", (cid, limit))]


def suggestions(con, cid: str) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT url, label, at FROM suggestions WHERE campaign_id=? AND dismissed=0 "
                                         "ORDER BY at DESC LIMIT 20", (cid,))]
