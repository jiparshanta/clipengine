"""Campaign scout: rank clipping campaigns by EXPECTED dollars per posted clip.

Sources
* CSV / paste-in (default, works for any board): see `clipengine scout import --help` for columns.
* `scout fetch` (opt-in): ONE polite GET of the public Content Rewards discover page
  (https://contentrewards.com/c/discover). That page is listed in their sitemap and allowed by their
  robots.txt; their /api/ paths are disallowed and are never touched. No login, no cookies, at most one
  fetch per hour (cached). whop.com itself forbids automated access in its ToS, so whop.com is never fetched.
  The page server-renders only the ~20-25 campaigns it shows; paste the rest via CSV.

Model (Nov 25 2026 numbers from the full-on verdict; every constant is overridable):
  ev = P(approve) x min(cap, realized_rate/1000 x expected_views) x budget_factor
  realized_rate = listed CPM x 0.46   (Clipfarm: $0.57 actually paid vs ~$1.24 listed per 1k)
  expected_views = your ledger's median views on that platform (>=5 clips) else 5,592
  P(approve) = 0.27 (x0.6 when the campaign needs an application)
  budget_factor = min(1, budget left per competing creator / payout)  and x0.5 when <2 days of runway
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .util import WORK

CR_URL = "https://contentrewards.com/c/discover"
UA = "ClipEngine-scout/1.0 (personal campaign ranking; one request per hour max)"
CACHE = WORK / "scout"

REALIZATION = 0.46
MEDIAN_VIEWS = 5592
P_APPROVE = 0.27


@dataclass
class Campaign:
    name: str
    brand: str = ""
    url: str = ""
    platforms: list = field(default_factory=list)
    cpm: float = 0.0               # listed $ per 1k views
    budget_total: float | None = None
    budget_left: float | None = None
    max_payout: float | None = None  # per-clip cap ($)
    min_payout: float | None = None
    creators: int | None = None
    requires_application: bool = False
    type: str = "cpm"              # cpm | pool | retainer
    rules: str = ""
    days_left: float | None = None
    pool_typical: float | None = None  # pool campaigns: $ a typical (non-top-5) creator gets
    source: str = "csv"


# ---------- parsing ----------

def _num(v):
    if v in (None, ""):
        return None
    s = str(v).strip().replace(",", "").replace("$", "")
    m = re.match(r"^(-?\d+(?:\.\d+)?)\s*([kKmM]?)", s)
    if not m:
        return None
    x = float(m.group(1))
    return x * {"k": 1e3, "m": 1e6}.get(m.group(2).lower(), 1)


def _bool(v) -> bool:
    return str(v or "").strip().lower() in ("1", "y", "yes", "true", "required")


def from_csv(text: str) -> list[Campaign]:
    """Columns (header row, case-insensitive; unknown columns ignored):
    name, brand, url, platforms (tiktok|youtube|instagram), cpm, budget_total, budget_left, max_payout,
    min_payout, creators, requires_application, type, rules, days_left"""
    out = []
    for row in csv.DictReader(io.StringIO(text.strip())):
        r = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
        if not r.get("name"):
            continue
        out.append(Campaign(name=r["name"], brand=r.get("brand", ""), url=r.get("url", ""),
                            platforms=[p.strip().lower() for p in re.split(r"[|,;/ ]+", r.get("platforms") or r.get("platform") or "") if p.strip()],
                            cpm=_num(r.get("cpm")) or 0.0, budget_total=_num(r.get("budget_total")),
                            budget_left=_num(r.get("budget_left")), max_payout=_num(r.get("max_payout")),
                            min_payout=_num(r.get("min_payout")), creators=int(_num(r.get("creators")) or 0) or None,
                            requires_application=_bool(r.get("requires_application")), type=(r.get("type") or "cpm").lower(),
                            rules=r.get("rules", ""), days_left=_num(r.get("days_left"))))
    return out


def parse_cr_html(html: str) -> list[Campaign]:
    """Campaign cards embedded in the server-rendered discover page (Next.js flight data)."""
    u = html.replace("\\\\", "\x00").replace('\\"', '"').replace("\x00", "\\")
    dec = json.JSONDecoder()
    seen = {}
    for m in re.finditer(r'\{"campaign":\{', u):
        try:
            o, _ = dec.raw_decode(u, m.start())
        except ValueError:
            continue
        c, met = o.get("campaign") or {}, o.get("metrics") or {}
        if not c.get("id") or c["id"] in seen:
            continue
        rate = _num((c.get("ratePer1kLabel") or "").replace("$$", "$")) or 0.0
        days = None
        pts = [p for p in met.get("chartPoints") or [] if p.get("bucket")]
        spent, left = c.get("budgetSpentRaw"), c.get("availableBudgetRaw")
        launched = c.get("launchedAtMs")
        if spent and left is not None and launched:
            age = max(1.0, (time.time() * 1000 - launched) / 86400000)
            burn = spent / age
            days = round(left / burn, 1) if burn > 0 else None
        seen[c["id"]] = Campaign(
            name=(c.get("title") or "").replace("$$", "$"), brand=c.get("brand") or "", url=f"{CR_URL}/{c['id']}",
            platforms=list(c.get("platforms") or []), cpm=rate, budget_total=c.get("budgetTotalRaw"),
            budget_left=left, max_payout=(c["maxPayoutCents"] / 100) if c.get("maxPayoutCents") else None,
            creators=c.get("creatorCountRaw") or met.get("creatorCount"),
            requires_application=bool(c.get("requiresApplication")), type=c.get("type") or "cpm",
            rules=(c.get("description") or "")[:300], days_left=days, source="contentrewards")
        ps = c.get("poolSplit") or {}
        if c.get("type") == "pool" and c.get("poolCents") and ps.get("creatorCount"):
            seen[c["id"]].pool_typical = round(c["poolCents"] / 100 * ps.get("otherShareBps", 0) / 1e4
                                               / max(1, ps["creatorCount"] - 5), 2)
            seen[c["id"]].creators = max(seen[c["id"]].creators or 0, ps["creatorCount"])
        if c.get("type") == "pool" and c.get("poolCents"):
            seen[c["id"]].budget_total = seen[c["id"]].budget_total or c["poolCents"] / 100
            seen[c["id"]].budget_left = seen[c["id"]].budget_left if left is not None else c["poolCents"] / 100
    return list(seen.values())


# ---------- polite fetch ----------

def robots_allows(url: str, get_text=None) -> bool:
    from urllib.robotparser import RobotFileParser
    rp = RobotFileParser()
    base = re.match(r"^(https?://[^/]+)", url).group(1)
    txt = get_text(base + "/robots.txt") if get_text else _get(base + "/robots.txt")
    rp.parse(txt.splitlines())
    return rp.can_fetch(UA, url)


def _get(url: str) -> str:
    import httpx
    r = httpx.get(url, headers={"User-Agent": UA}, timeout=30, follow_redirects=True)
    r.raise_for_status()
    return r.text


def fetch_cr(max_age_s: int = 3600, get_text=None) -> tuple[list[Campaign], str]:
    CACHE.mkdir(parents=True, exist_ok=True)
    f = CACHE / "cr-discover.html"
    if f.exists() and time.time() - f.stat().st_mtime < max_age_s:
        return parse_cr_html(f.read_text(errors="replace")), f"cached copy from {int((time.time() - f.stat().st_mtime) / 60)} min ago"
    if not robots_allows(CR_URL, get_text):
        raise PermissionError("robots.txt disallows the discover page now; use CSV import instead")
    html = get_text(CR_URL) if get_text else _get(CR_URL)
    f.write_text(html)
    return parse_cr_html(html), "fetched now"


# ---------- ranking ----------

def ledger_views(con, platform: str) -> float | None:
    if con is None:
        return None
    from . import ledger as L
    vs = sorted(r["views"] for r in L.latest(con) if r.get("views") is not None
                and (r.get("platform") or L.guess_platform(r["url"])) == platform)
    return vs[len(vs) // 2] if len(vs) >= 5 else None


def expected(c: Campaign, platform: str | None = None, views: float | None = None, p_approve: float = P_APPROVE,
             realization: float = REALIZATION) -> dict:
    why = []
    if platform and c.platforms and platform not in c.platforms:
        return {"ev": 0.0, "pay_if_approved": 0.0, "p_approve": 0.0, "budget_factor": 0.0, "views_assumed": None,
                "why": [f"not paid on {platform}"]}
    v = views or MEDIAN_VIEWS
    pa = p_approve * (0.6 if c.requires_application else 1.0)
    if c.requires_application:
        why.append("needs application (x0.6)")
    if c.type == "pool":
        # pool split by share of views: assume you get an average creator's share of what is left
        if c.pool_typical is not None:
            pay = c.pool_typical
            why.append(f"pool: typical non-top-5 creator share ~${pay:.2f} for the whole campaign")
        else:
            pot = (c.budget_left or c.budget_total or 0)
            pay = 0.4 * pot / max(1, (c.creators or 50) + 1)  # top 5 take ~60% in observed splits
            why.append(f"pool: ~${pay:.2f} estimated typical share")
        return {"ev": round(pay * p_approve, 3), "pay_if_approved": round(pay, 2), "p_approve": round(p_approve, 3),
                "budget_factor": 1.0, "views_assumed": None, "why": why + ["pool total is per creator, not per clip"]}
    else:
        pay = realization * c.cpm * v / 1000.0
        if c.max_payout:
            if pay > c.max_payout:
                why.append(f"capped at ${c.max_payout:.0f}")
            pay = min(pay, c.max_payout)
        if c.min_payout and pay < c.min_payout:
            why.append(f"below ${c.min_payout:.2f} minimum payout at {v:.0f} views")
            pay = 0.0
    bf = 1.0
    if c.budget_left is not None:
        per = c.budget_left / max(1, (c.creators or 0) + 1)
        if pay > 0:
            bf = min(1.0, per / pay)
        if c.budget_left <= 0:
            bf = 0.0
        if bf < 1:
            why.append(f"budget thin: ${per:.0f} left per creator")
    if c.days_left is not None and c.days_left < 2:
        bf *= 0.5
        why.append(f"~{c.days_left:.1f} days of budget left")
    ev = pa * pay * bf
    return {"ev": round(ev, 3), "pay_if_approved": round(pay, 2), "p_approve": round(pa, 3),
            "budget_factor": round(bf, 3), "views_assumed": int(v), "why": why}


def rank(camps: list[Campaign], platform: str | None = None, con=None, **kw) -> list[dict]:
    views = ledger_views(con, platform) if platform else None
    rows = [{**asdict(c), **expected(c, platform, views, **kw)} for c in camps]
    rows.sort(key=lambda r: -r["ev"])
    return rows


def save(camps: list[Campaign], path: Path | None = None) -> Path:
    path = path or (CACHE / "campaigns.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"saved": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                                "campaigns": [asdict(c) for c in camps]}, indent=1))
    return path


def load(path: Path | None = None) -> list[Campaign]:
    path = path or (CACHE / "campaigns.json")
    if not path.exists():
        return []
    return [Campaign(**c) for c in json.loads(path.read_text()).get("campaigns", [])]
