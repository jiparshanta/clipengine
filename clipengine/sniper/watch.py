"""One sniper tick: poll every source that is due, record new videos and rule changes, queue runs, start the next run.

New video, in order:
1. the first check of a source is a baseline: what is already there is marked seen, and only the newest
   `backfill` videos younger than `max_age_h` are queued (so adding a campaign doesn't start 30 runs);
2. a video the campaign has seen before (from any of its sources) is ignored;
3. filters: older than max_age_h, title include / exclude patterns, shorter or longer than the limits -> skipped
   (kept on the page with the reason);
4. a YouTube video that is still live or only scheduled waits for a later check;
5. otherwise a run is queued: straight away in `auto` mode, as "needs your OK" in `ask` mode, and held as
   "waiting for rules" while the campaign has a rule change you haven't looked at (hold_on_rules).

Runs go one at a time (a run uses the whole CPU) and wait while a run you started from the main page is going.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import random
import re
import subprocess
import threading
import time
from pathlib import Path

from . import sources as S, store as T
from .fetch import Fetcher, SourceError

MAX_BACKOFF = 24 * 3600
BACKFILL = "the newest video when you started watching"
LOG_TAIL = 6000


def _diff(old: str, new: str, n: int = 60) -> str:
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), "before", "now", lineterm="", n=1))
    return "\n".join(lines[2:2 + n] + (["…"] if len(lines) > 2 + n else []))


def _passes(c: dict, it: S.Item, now: float) -> str | None:
    """None if the campaign wants this video, else why not."""
    age = S.age_h(it, now)
    if c.get("max_age_h") and age is not None and age > c["max_age_h"]:
        return f"posted {age:.0f} h ago (older than {c['max_age_h']:g} h)"
    if c.get("include") and not re.search(c["include"], it.title or "", re.I):
        return f"title doesn't match '{c['include']}'"
    if c.get("exclude") and re.search(c["exclude"], it.title or "", re.I):
        return f"title matches '{c['exclude']}'"
    if it.duration is not None:
        mins = it.duration / 60
        if c.get("min_minutes") and mins < c["min_minutes"]:
            return f"{mins:.0f} min, shorter than {c['min_minutes']:g}"
        if c.get("max_minutes") and mins > c["max_minutes"]:
            return f"{mins:.0f} min, longer than {c['max_minutes']:g}"
    return None


def _new_status(c: dict) -> tuple[str, str]:
    if c.get("rules_pending") and c.get("hold_on_rules"):
        return "waiting_rules", "the campaign's rules changed; look at the change, then the run starts"
    if c.get("mode") == "ask":
        return "needs_ok", "waiting for your OK"
    return "queued", ""


def record_items(con, c: dict, src: dict, items: list[S.Item], baseline: bool, now: float) -> list[dict]:
    """Store unseen items and queue runs. Returns the runs created."""
    created, fresh = [], []
    seen_keys = {r["key"] for r in con.execute("SELECT key FROM items WHERE campaign_id=?", (c["id"],))}
    for it in items:
        if it.key in seen_keys or not it.ready:
            continue
        seen_keys.add(it.key)
        fresh.append(it)
    if not fresh:
        return created
    with T._lock:
        for it in fresh:
            con.execute("INSERT OR IGNORE INTO items(campaign_id, key, source_id, url, title, published, duration, "
                        "first_seen) VALUES(?,?,?,?,?,?,?,?)", (c["id"], it.key, src["id"], it.url, it.title,
                                                                it.published, it.duration, now))
        con.commit()
    if baseline:   # `backfill` counts for the whole campaign, so 3 sources don't queue the same episode 3 times
        left = (c.get("backfill") or 0) - con.execute("SELECT COUNT(*) FROM runs WHERE campaign_id=? AND backfill=1",
                                                      (c["id"],)).fetchone()[0]
        take = [it for it in sorted(fresh, key=lambda i: -(i.published or 0))
                if _passes(c, it, now) is None and it.published is not None][:max(0, left)]
        T.event(con, c["id"], src["id"], "baseline",
                f"{T.kind_label(src['kind'])} {T.short(src['url'], 40)}: {len(fresh)} video(s) already there"
                + (f", clipping the newest {len(take)}" if take else ""), now)
    else:
        take = []
        for it in fresh:
            why = _passes(c, it, now)
            if why:
                T.add_run(con, c["id"], it, "skipped", why, now)
                T.event(con, c["id"], src["id"], "skipped", f"skipped '{it.title or it.url}': {why}", now)
            else:
                take.append(it)
    for it in take:
        st, why = _new_status(c)
        why = why or (BACKFILL if baseline else "")
        r = T.add_run(con, c["id"], it, st, why, now, backfill=baseline)
        created.append(r)
        age = S.age_h(it, now)
        when = "" if age is None else (f", posted {age * 60:.0f} min ago" if age < 1.5 else
                                       f", posted {age:.0f} h ago" if age < 48 else f", posted {age / 24:.0f} days ago")
        T.event(con, c["id"], src["id"], "new", f"new video '{it.title or it.url}'{when}"
                + {"queued": " — clipping it", "needs_ok": " — waiting for your OK",
                   "waiting_rules": " — held until you look at the rule change"}[st], now)
    return created


def record_rules(con, c: dict, src: dict, text: str, label: str, now: float) -> bool:
    """Snapshot rules text; True if it changed since the last snapshot of this source."""
    sha = hashlib.sha256(text.encode()).hexdigest()[:16]
    last = T.last_rules(con, src["id"])
    if last and last["sha"] == sha:
        return False
    diff = _diff(last["text"] or "", text) if last else None
    with T._lock:
        con.execute("INSERT INTO rules(campaign_id, source_id, at, sha, text, diff, label) VALUES(?,?,?,?,?,?,?)",
                    (c["id"], src["id"], now, sha, text[:200_000], diff, label))
        con.execute("DELETE FROM rules WHERE source_id=? AND id NOT IN (SELECT id FROM rules WHERE source_id=? "
                    "ORDER BY id DESC LIMIT 20)", (src["id"], src["id"]))
        if diff is not None and c.get("hold_on_rules"):
            con.execute("UPDATE campaigns SET rules_pending=1 WHERE id=?", (c["id"],))
        con.commit()
    if diff is not None:
        added = sum(1 for ln in diff.splitlines() if ln.startswith("+"))
        removed = sum(1 for ln in diff.splitlines() if ln.startswith("-"))
        T.event(con, c["id"], src["id"], "rules", f"rules changed in {label}: +{added} / -{removed} lines"
                + (" — new runs wait until you look" if c.get("hold_on_rules") else ""), now)
        return True
    return False


def poll_source(con, f: Fetcher, src: dict, now: float | None = None) -> dict:
    now = now or time.time()
    c = T.campaign(con, src["campaign_id"])
    key = T.google_key(con)
    if c.get("demo"):
        from .mock import DEMO_KEY
        key = DEMO_KEY
    if src["kind"] == "drive":   # a Doc this campaign already watches on its own isn't read twice
        src["meta"]["skip_docs"] = [s["ref"].get("doc") for s in T.sources_of(con, c["id"]) if s["kind"] == "gdoc"]
    res = {"source": src["id"], "new_runs": 0, "rules_changed": False, "error": None}
    try:
        if src["kind"] == "youtube" and T.quota_used(con, now) >= T.YT_DAILY:
            raise SourceError(f"today's YouTube API allowance ({T.YT_DAILY} units) is used up; checking again "
                              "tomorrow", retry_after=6 * 3600)
        p = S.poll(f, src["kind"], src["ref"], src["meta"], key, src.get("etag"), src.get("last_modified"))
        if src["kind"] == "youtube" and not p.not_modified:
            seen = {r["key"] for r in con.execute("SELECT key FROM items WHERE campaign_id=?", (c["id"],))}
            p.units += S.youtube_details(f, key, [i for i in p.items if i.key not in seen])
        T.add_quota(con, p.units, now)
        baseline = not src["baseline_done"]
        made = [] if p.not_modified else record_items(con, c, src, p.items, baseline, now)
        res["new_runs"] = len(made)
        if p.rules is not None:
            res["rules_changed"] = record_rules(con, T.campaign(con, c["id"]), src, p.rules, p.rules_label, now)
        for url, label in p.suggestions:
            with T._lock:
                con.execute("INSERT OR IGNORE INTO suggestions(campaign_id, url, label, at) VALUES(?,?,?,?)",
                            (c["id"], url, label, now))
                con.commit()
        already = {s["url"] for s in T.sources_of(con, c["id"])}
        with T._lock:
            for u in already:
                con.execute("UPDATE suggestions SET dismissed=1 WHERE campaign_id=? AND url=?", (c["id"], u))
            con.commit()
        n_items = con.execute("SELECT COUNT(*) FROM items WHERE source_id=?", (src["id"],)).fetchone()[0]
        T.update_source(con, src["id"], meta=p.meta, etag=p.etag if not p.not_modified else src.get("etag"),
                        last_modified=p.last_modified if not p.not_modified else src.get("last_modified"),
                        last_check=now, next_check=now + src["interval_s"] * random.uniform(0.9, 1.1),
                        status="ok", last_error=None, fails=0, baseline_done=1, items_seen=n_items)
    except SourceError as e:
        res["error"] = str(e)
        fails = (src.get("fails") or 0) + 1
        if e.permanent:
            T.update_source(con, src["id"], status="paused", last_error=str(e), last_check=now, fails=fails)
            T.event(con, c["id"], src["id"], "error", f"paused {T.short(src['url'], 40)}: {e}", now)
        else:
            wait = e.retry_after or min(MAX_BACKOFF, src["interval_s"] * 2 ** min(fails, 8))
            T.update_source(con, src["id"], status="error", last_error=str(e), last_check=now, fails=fails,
                            next_check=now + max(wait, src["interval_s"]))
            if fails in (1, 3) or fails % 10 == 0:
                T.event(con, c["id"], src["id"], "error",
                        f"couldn't read {T.short(src['url'], 40)} ({e}); trying again in {wait / 60:.0f} min", now)
    except Exception as e:   # a parsing bug must not kill the watcher
        res["error"] = f"{type(e).__name__}: {e}"
        T.update_source(con, src["id"], status="error", last_error=res["error"][:300], last_check=now,
                        fails=(src.get("fails") or 0) + 1, next_check=now + src["interval_s"])
    return res


def due_sources(con, now: float) -> list[dict]:
    rows = con.execute("SELECT s.id FROM sources s JOIN campaigns c ON c.id=s.campaign_id WHERE c.paused=0 AND "
                       "s.status!='paused' AND COALESCE(s.next_check,0)<=? ORDER BY s.next_check", (now,))
    order = {"gdoc": 0, "web": 1, "drive": 2, "youtube": 3}   # rules first, so a rule change holds this tick's runs
    return sorted((T.source(con, r["id"]) for r in rows), key=lambda s: order.get(s["kind"], 9))


def check_now(con, sid: str) -> None:
    """Make a source due now (and un-pause it, so a fixed key or address is tried again)."""
    T.update_source(con, sid, next_check=0, status="new" if not T.source(con, sid)["baseline_done"] else "ok")


def ack_rules(con, cid: str, now: float | None = None) -> int:
    """You looked at the rule change: release the runs it held. Returns how many."""
    c = T.campaign(con, cid)
    with T._lock:
        con.execute("UPDATE campaigns SET rules_pending=0 WHERE id=?", (cid,))
        con.execute("UPDATE rules SET acked=1 WHERE campaign_id=?", (cid,))
        st = "needs_ok" if c["mode"] == "ask" else "queued"
        n = con.execute("UPDATE runs SET status=?, reason=? WHERE campaign_id=? AND status='waiting_rules'",
                        (st, "waiting for your OK" if st == "needs_ok" else "", cid)).rowcount
        con.commit()
    T.event(con, cid, None, "rules", f"rule change looked at; {n} held run(s) released", now)
    return n


def act(con, rid: str, action: str) -> dict:
    r = T.run(con, rid)
    if not r:
        raise ValueError("no such run")
    if action == "approve" and r["status"] in ("needs_ok", "waiting_rules", "skipped"):
        T.set_run(con, rid, status="queued", reason="")
    elif action == "skip" and r["status"] in ("queued", "needs_ok", "waiting_rules"):
        T.set_run(con, rid, status="skipped", reason="skipped by you")
    elif action == "retry" and r["status"] in ("failed", "canceled", "dry_run", "skipped", "done"):
        T.set_run(con, rid, status="queued", reason="", exit_code=None, log_tail=None, started=None, finished=None)
    elif action == "cancel" and r["status"] == "running":
        RUNNER.cancel(rid)
    else:
        raise ValueError(f"can't {action} a run that is {r['status']}")
    return T.run(con, rid)


def clip_once(con, cid: str, url: str, now: float | None = None) -> dict:
    """Queue one video by hand (a link from the campaign's chat, say)."""
    vk = S.video_key(url.strip())
    if not vk:
        raise ValueError("paste a YouTube video, a Drive file or a direct .mp4 link")
    c = T.campaign(con, cid)
    it = S.Item(vk[0], vk[1], title=T.short(vk[1], 50))
    with T._lock:
        con.execute("INSERT OR IGNORE INTO items(campaign_id, key, url, title, first_seen) VALUES(?,?,?,?,?)",
                    (cid, it.key, it.url, it.title, now or time.time()))
        con.commit()
    st, why = ("queued", "") if not (c.get("rules_pending") and c.get("hold_on_rules")) else _new_status(c)
    return T.add_run(con, cid, it, st, why, now)


# ------------------------------------------------------------------ runner
def _detect_run_dir(log: str) -> str | None:
    found = None
    for line in log.splitlines():
        s = line.strip()
        if s.startswith("review page:"):
            found = str(Path(s.split(":", 1)[1].strip()).parent)
        elif s.startswith("out:") or s.startswith("output:"):
            found = s.split(":", 1)[1].strip()
    return found


class Runner:
    """Starts queued runs one at a time in a background process."""

    def __init__(self):
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.rid: str | None = None

    def busy(self) -> bool:
        with self.lock:
            return self.proc is not None and self.proc.poll() is None

    def cancel(self, rid: str) -> None:
        with self.lock:
            proc = self.proc if self.rid == rid else None
        if proc and proc.poll() is None:
            try:
                os.killpg(proc.pid, 15)
            except (OSError, ProcessLookupError):
                proc.terminate()

    def command(self, c: dict, src: str, launcher: Path) -> list[str]:
        cmd = [str(launcher), "run", src, "--no-chat"]
        if c.get("brief"):
            cmd += ["--brief", c["brief"]]
        if c.get("n"):
            cmd += ["-n", str(c["n"])]
        cmd += [f for f in c.get("flags") or [] if f in T.FLAGS]
        cmd += ["--caption-preset", c.get("caption") if c.get("caption") in T.CAPTIONS else "hormozi"]
        return cmd

    def start_next(self, con, launcher: Path, repo: Path, other_busy=None, downloader=None, wait: bool = False) -> str | None:
        """Start the oldest queued run if nothing is running. Returns its id. `wait` runs it in the foreground."""
        if self.busy() or (other_busy and other_busy()):
            return None
        row = con.execute("SELECT r.id FROM runs r JOIN campaigns c ON c.id=r.campaign_id WHERE r.status='queued' "
                          "AND c.paused=0 ORDER BY r.created LIMIT 1").fetchone()
        if not row:
            return None
        r = T.run(con, row["id"])
        c = T.campaign(con, r["campaign_id"])
        now = time.time()
        if c.get("demo"):   # the demo campaign never downloads or clips anything
            T.set_run(con, r["id"], status="dry_run", started=now, finished=now,
                      cmd=self.command(c, r["url"], launcher), reason="demo campaign: shows the command it would run")
            T.event(con, c["id"], None, "run", f"demo: would clip '{r['title'] or r['url']}' now")
            return r["id"]
        src = r["url"]
        if r["item_key"].startswith("drive:"):
            try:
                src = (downloader or download_drive)(con, r["item_key"][6:])
            except Exception as e:
                T.set_run(con, r["id"], status="failed", started=now, finished=time.time(),
                          reason=f"couldn't download from Drive: {e}"[:300])
                T.event(con, c["id"], None, "run", f"couldn't download '{r['title']}': {e}"[:300])
                return r["id"]
        cmd = self.command(c, src, launcher)
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        try:
            proc = subprocess.Popen(cmd, cwd=str(repo), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    bufsize=1, env=env, start_new_session=True)
        except OSError as e:
            T.set_run(con, r["id"], status="failed", reason=f"couldn't start clipengine: {e}", finished=now)
            return r["id"]
        with self.lock:
            self.proc, self.rid = proc, r["id"]
        T.set_run(con, r["id"], status="running", started=now, cmd=cmd, reason="")
        T.event(con, c["id"], None, "run", f"clipping '{r['title'] or r['url']}'")
        th = threading.Thread(target=self._pump, args=(proc, r["id"], c["id"]), daemon=True)
        th.start()
        if wait:
            th.join()
        return r["id"]

    def _pump(self, proc, rid: str, cid: str) -> None:
        con = T.connect()
        chunks: list[str] = []
        last = 0.0
        try:
            for line in proc.stdout:
                chunks.append(line)
                if time.time() - last > 2:
                    T.set_run(con, rid, log_tail="".join(chunks)[-LOG_TAIL:])
                    last = time.time()
        except (OSError, ValueError):
            pass
        code = proc.wait()
        log = "".join(chunks)
        out = _detect_run_dir(log)
        st = "done" if code == 0 else ("canceled" if code in (-15, 143) else "failed")
        T.set_run(con, rid, status=st, finished=time.time(), exit_code=code, log_tail=log[-LOG_TAIL:], run_dir=out,
                  reason="" if st == "done" else ("canceled by you" if st == "canceled" else f"clipengine exited {code}"))
        r = T.run(con, rid)
        took = (r["finished"] - r["created"]) / 60
        T.event(con, cid, None, "run", (f"clips ready for '{r['title']}' {took:.0f} min after it was found"
                                        if st == "done" else f"run for '{r['title']}' {st}"))
        con.close()
        with self.lock:
            if self.rid == rid:
                self.proc, self.rid = None, None


RUNNER = Runner()


def download_drive(con, file_id: str, transport=None) -> str:
    """Fetch one Drive video through the Drive API (files.get alt=media) into work/sniper/downloads."""
    import urllib.request
    from ..util import WORK
    from .fetch import UA
    key = T.google_key(con)
    if not key:
        raise RuntimeError("needs the Google API key")
    d = WORK / "sniper" / "downloads"
    d.mkdir(parents=True, exist_ok=True)
    dest = d / f"{file_id}.mp4"
    if dest.exists() and dest.stat().st_size > 0:
        return str(dest)
    tmp = dest.with_suffix(".part")
    req = urllib.request.Request(S.drive_download_url(file_id, key), headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as fh:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            fh.write(chunk)
    os.replace(tmp, dest)
    return str(dest)


# ------------------------------------------------------------------ tick + worker
def tick(con, fetcher: Fetcher | None = None, now: float | None = None, launcher: Path | None = None,
         repo: Path | None = None, other_busy=None, start_runs: bool = True, wait_run: bool = False) -> dict:
    from ..util import REPO
    f = fetcher or _shared_fetcher()
    out = {"polled": [], "started": None}
    for src in due_sources(con, now or time.time()):
        out["polled"].append(poll_source(con, f, src, now))
    if start_runs:
        repo = repo or REPO
        for _ in range(20):   # demo runs finish at once, so keep going until a real run starts or none is left
            rid = RUNNER.start_next(con, launcher or (repo / "bin" / "clipengine"), repo, other_busy, wait=wait_run)
            out["started"] = rid or out["started"]
            if not rid or T.run(con, rid)["status"] != "dry_run":
                break
    return out


_fetcher: dict = {"f": None}


def _shared_fetcher() -> Fetcher:
    if _fetcher["f"] is None:
        from . import mock
        _fetcher["f"] = Fetcher(transport=mock.routing_transport())
    return _fetcher["f"]


_worker = {"thread": None, "stop": None}


def start_worker(interval: float = 30.0, other_busy=None) -> None:
    """Check due sources every `interval` s in a daemon thread. CLIPENGINE_SNIPER_WORKER=0 turns it off."""
    if os.environ.get("CLIPENGINE_SNIPER_WORKER", "1") == "0":
        return
    if _worker["thread"] and _worker["thread"].is_alive():
        return
    stop = threading.Event()

    def loop():
        con = T.connect()
        while not stop.is_set():
            try:
                tick(con, other_busy=other_busy)
            except Exception:
                pass
            stop.wait(interval)

    th = threading.Thread(target=loop, name="clipengine-sniper", daemon=True)
    _worker.update(thread=th, stop=stop)
    th.start()


def stop_worker() -> None:
    if _worker["stop"]:
        _worker["stop"].set()


def summary(con) -> dict:
    counts = {r["status"]: r["n"] for r in con.execute("SELECT status, COUNT(*) n FROM runs GROUP BY status")}
    return {"campaigns": con.execute("SELECT COUNT(*) FROM campaigns").fetchone()[0],
            "sources": con.execute("SELECT COUNT(*) FROM sources").fetchone()[0], "runs": counts,
            "quota_today": T.quota_used(con), "quota_cap": T.YT_DAILY, "running": RUNNER.rid}


def as_json(obj) -> str:
    return json.dumps(obj, default=str)
