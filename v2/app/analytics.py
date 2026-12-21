"""SQLite `analytics.db`: every run, scored clip and rendered variant, plus the posts you publish and the retention
metrics you log for them (3-second hold, average % viewed, views, payout). Feeds `feedback.py`."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, source_ref TEXT, source_title TEXT, campaign_id TEXT, niche TEXT,
  created_at TEXT, seconds REAL, errors TEXT
);
CREATE TABLE IF NOT EXISTS clips (
  clip_id TEXT PRIMARY KEY, run_id TEXT REFERENCES runs(run_id) ON DELETE CASCADE, candidate_id TEXT,
  tension_score REAL, setup_start REAL, climax_start REAL, payoff_end REAL, hook_headline TEXT,
  loop_possible INTEGER, rendered INTEGER, proof_types TEXT, scout_features_json TEXT, model TEXT
);
CREATE TABLE IF NOT EXISTS variants (
  variant_id TEXT PRIMARY KEY, clip_id TEXT REFERENCES clips(clip_id) ON DELETE CASCADE,
  kind TEXT CHECK(kind IN ('A_result_first','B_headline','C_cold_open')), path TEXT, duration REAL,
  ffmpeg_ok INTEGER, compliance TEXT
);
CREATE TABLE IF NOT EXISTS posts (
  post_id INTEGER PRIMARY KEY AUTOINCREMENT, variant_id TEXT REFERENCES variants(variant_id) ON DELETE CASCADE,
  platform TEXT, url TEXT, posted_at TEXT
);
CREATE TABLE IF NOT EXISTS metrics (
  metric_id INTEGER PRIMARY KEY AUTOINCREMENT, post_id INTEGER REFERENCES posts(post_id) ON DELETE CASCADE,
  captured_at TEXT, views INTEGER, hold_3s_pct REAL, avg_pct_viewed REAL, likes INTEGER, shares INTEGER,
  payout_usd REAL
);
CREATE INDEX IF NOT EXISTS ix_clips_run ON clips(run_id);
CREATE INDEX IF NOT EXISTS ix_variants_clip ON variants(clip_id);
CREATE INDEX IF NOT EXISTS ix_posts_variant ON posts(variant_id);
CREATE INDEX IF NOT EXISTS ix_metrics_post ON metrics(post_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect(path: str | Path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(SCHEMA)
    try:
        yield con
        con.commit()
    finally:
        con.close()


def record_run(path: str | Path, res, brief) -> None:
    """Upsert a finished `orchestrate.RunResult`."""
    src = res.source
    with connect(path) as con:
        con.execute("INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?,?,?,?)",
                    (res.run_id, src.ref if src else "", src.title if src else "", brief.campaign_id, brief.niche,
                     _now(), round(res.seconds, 1), json.dumps(res.errors)))
        for c in res.clips:
            cid = f"{res.run_id}/{c['clip_id']}"
            con.execute("INSERT OR REPLACE INTO clips VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (cid, res.run_id, c["candidate_id"], c["tension_score"], c["setup_start"], c["climax_start"],
                         c["payoff_end"], c["hook_headline"], int(bool(c["loop_possible"])), int(bool(c["rendered"])),
                         ",".join(sorted({q["overlay_type"] for q in c["visual_proof_cues"]})),
                         json.dumps(c["scout"].get("features", {})), c.get("model", "")))
            for v in c.get("variants", []):
                con.execute("INSERT OR REPLACE INTO variants VALUES (?,?,?,?,?,?,?)",
                            (f"{cid}/{v['kind']}", cid, v["kind"], v["path"], v["duration"], int(bool(v["ffmpeg_ok"])),
                             json.dumps(v.get("compliance") or {})))


def add_post(path, variant_id: str, platform: str, url: str = "", posted_at: str | None = None) -> int:
    with connect(path) as con:
        if not con.execute("SELECT 1 FROM variants WHERE variant_id=?", (variant_id,)).fetchone():
            raise KeyError(f"unknown variant {variant_id}")
        cur = con.execute("INSERT INTO posts (variant_id, platform, url, posted_at) VALUES (?,?,?,?)",
                          (variant_id, platform.lower().strip(), url.strip(), posted_at or _now()))
        return int(cur.lastrowid)


def _num(x, cast=float):
    if x is None or x == "":
        return None
    return cast(x)


def add_metric(path, post_id: int, *, views=None, hold_3s_pct=None, avg_pct_viewed=None, likes=None, shares=None,
               payout_usd=None, captured_at: str | None = None) -> int:
    for name, v in (("hold_3s_pct", hold_3s_pct), ("avg_pct_viewed", avg_pct_viewed)):
        if v not in (None, "") and not 0 <= float(v) <= 100:
            raise ValueError(f"{name} must be a percentage 0-100")
    with connect(path) as con:
        if not con.execute("SELECT 1 FROM posts WHERE post_id=?", (post_id,)).fetchone():
            raise KeyError(f"unknown post {post_id}")
        cur = con.execute("INSERT INTO metrics (post_id, captured_at, views, hold_3s_pct, avg_pct_viewed, likes, shares,"
                          " payout_usd) VALUES (?,?,?,?,?,?,?,?)",
                          (post_id, captured_at or _now(), _num(views, int), _num(hold_3s_pct), _num(avg_pct_viewed),
                           _num(likes, int), _num(shares, int), _num(payout_usd)))
        return int(cur.lastrowid)


def runs(path, limit: int = 50) -> list[dict]:
    with connect(path) as con:
        return [dict(r) for r in con.execute(
            "SELECT r.*, (SELECT COUNT(*) FROM clips c WHERE c.run_id=r.run_id) AS n_clips,"
            " (SELECT COUNT(*) FROM clips c WHERE c.run_id=r.run_id AND c.rendered=1) AS n_rendered"
            " FROM runs r ORDER BY created_at DESC LIMIT ?", (limit,))]


def posts(path, variant_id: str | None = None) -> list[dict]:
    """Posts with their LATEST metric row."""
    q = ("SELECT p.*, m.views, m.hold_3s_pct, m.avg_pct_viewed, m.likes, m.shares, m.payout_usd, m.captured_at"
         " FROM posts p LEFT JOIN metrics m ON m.metric_id = (SELECT MAX(metric_id) FROM metrics WHERE post_id=p.post_id)")
    args: tuple = ()
    if variant_id:
        q += " WHERE p.variant_id=?"
        args = (variant_id,)
    with connect(path) as con:
        return [dict(r) for r in con.execute(q + " ORDER BY p.post_id DESC", args)]


def performance_rows(path, campaign_id: str | None = None) -> list[dict]:
    """One row per post (latest metric) joined with its variant and clip: the input of feedback.py."""
    q = ("SELECT v.kind, c.tension_score, c.hook_headline, c.proof_types, c.loop_possible, r.campaign_id, r.niche,"
         " p.platform, m.views, m.hold_3s_pct, m.avg_pct_viewed, m.payout_usd"
         " FROM posts p JOIN variants v ON v.variant_id=p.variant_id JOIN clips c ON c.clip_id=v.clip_id"
         " JOIN runs r ON r.run_id=c.run_id"
         " LEFT JOIN metrics m ON m.metric_id = (SELECT MAX(metric_id) FROM metrics WHERE post_id=p.post_id)")
    args: tuple = ()
    if campaign_id:
        q += " WHERE r.campaign_id=?"
        args = (campaign_id,)
    with connect(path) as con:
        return [dict(r) for r in con.execute(q, args)]
