"""Results ledger (SQLite): every clip we render, its features, where it was posted, and its stats over time.

The learning loop reads this: bandit.py turns results into beliefs about which hook style, hook format, length,
caption style and context card win, and mix.py learns which clip length, lane (sprint / deep) and voice-take style
earn the most, per account and campaign. Local file only (work/learning.db, or CLIPENGINE_LEDGER_DB).
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import sqlite3
import uuid
from pathlib import Path

from .util import WORK

FEATURES = ("hook_style", "hook_format", "start_mode", "length_mode", "caption_style", "context_card")

SCHEMA = """
CREATE TABLE IF NOT EXISTS clips (
  id TEXT PRIMARY KEY,
  path TEXT,
  run_dir TEXT,
  source TEXT,
  moment_id TEXT,              -- same picked moment => same moment_id across its variants
  start_s REAL, end_s REAL,    -- moment timestamps in the source
  duration REAL,
  hook_text TEXT,
  hook_style TEXT,             -- name+number | question | contrarian | statement | cold-open ...
  hook_format TEXT,            -- Volume format id (pov_you, how_to, ...) or 'none'
  length_bucket TEXT,          -- short (<=30s) | mid (30-50s) | long (>50s)
  caption_style TEXT,          -- caption preset id
  context_card TEXT,           -- 'none' | 'series'
  start_mode TEXT,             -- 'picked' (as ranked) | 'late' (open on the 2nd sentence, cold-open style)
  length_mode TEXT,            -- 'full' | 'trim' (cut to <=30s at a sentence end)
  variant_id TEXT,             -- A / B ...
  lane TEXT,                   -- 'sprint' (crowded moment) | 'deep' (deep cut) | NULL (crowd avoidance off)
  take_mode TEXT,              -- your voice take: 'none' | 'pre' | 'post' | 'over'
  account TEXT,                -- account name it was posted from (posting hub, per-account cut or `ledger post --account`)
  parent_id TEXT,              -- the clip this file is a version of (a take, a per-account cut)
  campaign TEXT,
  platform TEXT,
  url TEXT,
  posted_at TEXT,
  created_at TEXT,
  extra TEXT                   -- JSON
);
CREATE TABLE IF NOT EXISTS results (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  clip_id TEXT REFERENCES clips(id),
  views INTEGER, watch_pct REAL, likes INTEGER, comments INTEGER, shares INTEGER,
  payout REAL,
  source TEXT,                 -- youtube_api | instagram_api | manual | csv
  pulled_at TEXT
);
CREATE INDEX IF NOT EXISTS results_clip ON results(clip_id, pulled_at);
"""


def db_path() -> Path:
    return Path(os.environ.get("CLIPENGINE_LEDGER_DB") or (WORK / "learning.db"))


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    p = Path(path) if path else db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p))
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(clips)")}
    added = [c for c in ("hook_format", "lane", "take_mode", "account", "parent_id") if c not in cols]
    for c in added:  # ledgers made by older versions
        con.execute(f"ALTER TABLE clips ADD COLUMN {c} TEXT")
    if added:
        con.commit()
    return con


def now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def length_bucket(seconds: float) -> str:
    return "short" if seconds <= 30 else ("mid" if seconds <= 50 else "long")


def add_clip(con, **f) -> str:
    cid = f.pop("id", None) or uuid.uuid4().hex[:12]
    if "duration" in f and "length_bucket" not in f and f["duration"] is not None:
        f["length_bucket"] = length_bucket(float(f["duration"]))
    extra = f.pop("extra", None)
    cols = {k: v for k, v in f.items() if k in _CLIP_COLS}
    cols.update(id=cid, created_at=f.get("created_at") or now(), extra=json.dumps(extra) if extra else None)
    q = f"INSERT OR REPLACE INTO clips ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
    con.execute(q, list(cols.values()))
    con.commit()
    return cid


_CLIP_COLS = {"path", "run_dir", "source", "moment_id", "start_s", "end_s", "duration", "hook_text", "hook_style",
              "hook_format", "length_bucket", "caption_style", "context_card", "start_mode", "length_mode", "variant_id", "campaign", "platform", "url",
              "posted_at", "created_at", "lane", "take_mode", "account", "parent_id"}


def find_clip(con, ref: str):
    """By id, exact path, path suffix (clip_01.mp4 / run/clips/clip_01_B.mp4) or url. A suffix that matches a
    per-account cut and the original (same file name in another folder) prefers the newest match."""
    r = con.execute("SELECT * FROM clips WHERE id=? OR path=? OR url=?", (ref, ref, ref)).fetchone()
    if r:
        return r
    rows = con.execute("SELECT * FROM clips WHERE path LIKE ? ORDER BY created_at DESC", ("%" + ref,)).fetchall()
    return rows[0] if rows else None


def log_post(con, ref: str, url: str, platform: str | None = None, posted_at: str | None = None,
             account: str | None = None) -> str:
    r = find_clip(con, ref)
    if not r:
        raise KeyError(f"no clip in the ledger matches {ref!r}")
    platform = platform or guess_platform(url)
    con.execute("UPDATE clips SET url=?, platform=?, posted_at=?, account=COALESCE(?, account) WHERE id=?",
                (url, platform, posted_at or now(), account, r["id"]))
    con.commit()
    return r["id"]


def add_version(con, parent_ref: str, path: str, **f) -> str | None:
    """Record a new file made from a ledger clip (your voice take, a per-account cut) as its own clip row: same
    moment and features as its parent, plus what changed. Returns None when the parent is not in the ledger."""
    p = find_clip(con, parent_ref)
    if not p:
        return None
    old = con.execute("SELECT id FROM clips WHERE path=?", (str(path),)).fetchone()
    base = {k: p[k] for k in _CLIP_COLS if k in p.keys() and k not in ("path", "url", "posted_at", "created_at",
                                                                        "length_bucket")}
    base.update(f, path=str(path), parent_id=p["id"])
    if old:
        base["id"] = old["id"]
    return add_clip(con, **base)


def guess_platform(url: str) -> str | None:
    u = (url or "").lower()
    for k, v in (("youtube.com", "youtube"), ("youtu.be", "youtube"), ("instagram.com", "instagram"),
                 ("tiktok.com", "tiktok"), ("x.com", "x"), ("twitter.com", "x"), ("facebook.com", "facebook")):
        if k in u:
            return v
    return None


def add_result(con, clip_id: str, views=None, watch_pct=None, likes=None, comments=None, shares=None, payout=None,
               source="manual", pulled_at=None) -> None:
    con.execute("INSERT INTO results (clip_id, views, watch_pct, likes, comments, shares, payout, source, pulled_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (clip_id, _int(views), _float(watch_pct), _int(likes), _int(comments), _int(shares), _float(payout),
                 source, pulled_at or now()))
    con.commit()


def _int(v):
    if v in (None, ""):
        return None
    return int(float(str(v).replace(",", "")))


def _float(v):
    if v in (None, ""):
        return None
    return float(str(v).replace(",", "").replace("$", "").replace("%", ""))


def import_csv(con, text: str) -> dict:
    """CSV with a header. Rows are matched to clips by `clip` (id / path / file name) or `url`.
    Columns used: views, watch_pct, likes, comments, shares, payout, pulled_at, platform, posted_at, account.
    A url on a matched clip that has none is recorded as its post."""
    n, missing = 0, []
    for row in csv.DictReader(io.StringIO(text)):
        row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        ref = row.get("clip") or row.get("clip_id") or row.get("url")
        r = find_clip(con, ref) if ref else None
        if not r and row.get("url"):
            r = find_clip(con, row["url"])
        if not r:
            missing.append(ref)
            continue
        if row.get("url") and not r["url"]:
            log_post(con, r["id"], row["url"], row.get("platform") or None, row.get("posted_at") or None,
                     row.get("account") or None)
        elif row.get("account") and not r["account"]:
            con.execute("UPDATE clips SET account=? WHERE id=?", (row["account"], r["id"]))
        add_result(con, r["id"], row.get("views"), row.get("watch_pct"), row.get("likes"), row.get("comments"),
                   row.get("shares"), row.get("payout"), "csv", row.get("pulled_at") or None)
        n += 1
    return {"imported": n, "unmatched": missing}


def latest(con, posted_only: bool = True) -> list[dict]:
    """One row per clip with its newest result (views etc. may be None if never pulled)."""
    q = """SELECT c.*, r.views, r.watch_pct, r.likes, r.comments, r.shares, r.payout, r.pulled_at, r.source AS stat_source
           FROM clips c LEFT JOIN results r ON r.id = (
             SELECT id FROM results WHERE clip_id = c.id ORDER BY pulled_at DESC, id DESC LIMIT 1)"""
    if posted_only:
        q += " WHERE c.url IS NOT NULL"
    q += " ORDER BY c.created_at DESC"
    return [dict(r) for r in con.execute(q).fetchall()]


def summary(con) -> dict:
    rows = latest(con, posted_only=False)
    posted = [r for r in rows if r["url"]]
    with_stats = [r for r in posted if r["views"] is not None]
    views = sorted(r["views"] for r in with_stats)
    return {"clips": len(rows), "posted": len(posted), "with_stats": len(with_stats),
            "total_views": sum(views), "median_views": views[len(views) // 2] if views else None,
            "total_payout": round(sum(r["payout"] or 0 for r in with_stats), 2)}
