"""Feedback Export: turn the metrics in analytics.db into `retention_report.md`.

The report has a human part (tables by hook variant, tension band, proof cards and loop) and a
`## Scorer guidance` section that `score_multimodal.load_retention_notes` puts into the next scoring prompt. The
guidance only states what the data shows with enough posts behind it (`min_posts`), so a handful of uploads never
swings the scorer."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, median

from . import analytics

VARIANT_LABEL = {"A_result_first": "A result-first", "B_headline": "B headline", "C_cold_open": "C cold open"}


def _band(t: float | None) -> str:
    if t is None:
        return "?"
    return "9-10" if t >= 9 else "8-9" if t >= 8 else "7.5-8" if t >= 7.5 else "<7.5"


def _med(rows: list[dict], key: str) -> float | None:
    vals = [r[key] for r in rows if r.get(key) is not None]
    return round(float(median(vals)), 1) if vals else None


def _fmt(v, suffix: str = "") -> str:
    return "n/a" if v is None else f"{v:,.1f}{suffix}" if isinstance(v, float) else f"{v:,}{suffix}"


def group_stats(rows: list[dict], key) -> list[dict]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        groups[key(r)].append(r)
    out = []
    for g, rs in groups.items():
        measured = [r for r in rs if r.get("views") is not None]
        out.append({"group": g, "posts": len(rs), "measured": len(measured),
                    "hold_3s": _med(measured, "hold_3s_pct"), "avg_viewed": _med(measured, "avg_pct_viewed"),
                    "views": round(median([r["views"] for r in measured])) if measured else None,
                    "payout": round(sum(r["payout_usd"] or 0 for r in measured) / len(measured), 2) if measured else None})
    return sorted(out, key=lambda s: (-(s["hold_3s"] or -1), s["group"]))


def _money(v) -> str:
    return "n/a" if v is None else f"${v:,.2f}"


def _table(title: str, stats: list[dict]) -> list[str]:
    lines = [f"### {title}", "", "| | Posts | Measured | Median 3 s hold | Median % viewed | Median views | Payout per post |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for s in stats:
        lines.append(f"| {s['group']} | {s['posts']} | {s['measured']} | {_fmt(s['hold_3s'], '%')} | "
                     f"{_fmt(s['avg_viewed'], '%')} | {_fmt(s['views'])} | "
                     f"{_money(s['payout'])} |")
    return lines + [""]


def guidance(rows: list[dict], min_posts: int = 3, margin: float = 3.0) -> list[str]:
    """Plain sentences for the scoring prompt. A comparison is only stated when both sides have `min_posts` measured
    posts and differ by at least `margin` points."""
    out: list[str] = []
    m = [r for r in rows if r.get("hold_3s_pct") is not None]

    def cmp(label_a, rows_a, label_b, rows_b, metric="hold_3s_pct", what="3-second hold"):
        rows_a = [r for r in rows_a if r.get(metric) is not None]
        rows_b = [r for r in rows_b if r.get(metric) is not None]
        if len(rows_a) < min_posts or len(rows_b) < min_posts:
            return
        a, b = mean(r[metric] for r in rows_a), mean(r[metric] for r in rows_b)
        if abs(a - b) >= margin:
            hi, lo = (label_a, label_b) if a > b else (label_b, label_a)
            out.append(f"- {hi} beat {lo} on {what} ({max(a, b):.0f}% vs {min(a, b):.0f}%, "
                       f"{len(rows_a)}+{len(rows_b)} posts).")

    by_kind = defaultdict(list)
    for r in m:
        by_kind[r["kind"]].append(r)
    kinds = sorted([k for k in by_kind if len(by_kind[k]) >= min_posts],
                   key=lambda k: -mean(x["hold_3s_pct"] for x in by_kind[k]))
    if len(kinds) >= 2 and mean(x["hold_3s_pct"] for x in by_kind[kinds[0]]) - \
            mean(x["hold_3s_pct"] for x in by_kind[kinds[1]]) >= margin:
        best = kinds[0]
        out.append(f"- The {VARIANT_LABEL.get(best, best)} hook holds viewers best so far "
                   f"({mean(x['hold_3s_pct'] for x in by_kind[best]):.0f}% 3-second hold). Favour moments whose "
                   + {"A_result_first": "climax is strong enough to show first and still make people want the setup.",
                      "B_headline": "story can be promised in a short headline before anything happens on screen.",
                      "C_cold_open": "first spoken line already hooks, with no warm-up."}.get(best, "hook lands early."))
    high = [r for r in m if (r["tension_score"] or 0) >= 8.5]
    low = [r for r in m if (r["tension_score"] or 0) < 8.5]
    cmp("Clips scored 8.5 or higher", high, "clips scored under 8.5", low, "avg_pct_viewed", "average % viewed")
    if len(high) >= min_posts and len(low) >= min_posts and \
            mean(r["avg_pct_viewed"] or 0 for r in high) + margin < mean(r["avg_pct_viewed"] or 0 for r in low):
        out.append("- High tension scores are not translating into watch time: be stricter about 9+ and require a "
                   "visible payoff inside the window.")
    proof = [r for r in m if r.get("proof_types")]
    plain = [r for r in m if not r.get("proof_types")]
    cmp("Clips with proof cards", proof, "clips without", plain)
    loop = [r for r in m if r.get("loop_possible")]
    noloop = [r for r in m if not r.get("loop_possible")]
    cmp("Loopable clips", loop, "non-loopable clips", noloop, "avg_pct_viewed", "average % viewed")
    if len(m) >= 4 * min_posts:
        top = sorted(m, key=lambda r: -(r["views"] or 0))[: max(1, len(m) // 4)]
        kinds = defaultdict(int)
        for r in top:
            for t in (r.get("proof_types") or "").split(","):
                if t:
                    kinds[t] += 1
        if kinds:
            common = ", ".join(f"{k} ({n}/{len(top)})" for k, n in sorted(kinds.items(), key=lambda kv: -kv[1])[:3])
            out.append(f"- Proof-card types in the top quarter by views: {common}.")
    weak = [r for r in m if r["hold_3s_pct"] < 50 and r.get("hook_headline")]
    if len(weak) >= min_posts:
        sample = "; ".join(f'"{r["hook_headline"]}"' for r in weak[:3])
        out.append(f"- These headlines lost half the audience in 3 seconds, avoid their pattern: {sample}.")
    return out


def build_report(db_path: str | Path, campaign_id: str | None = None, min_posts: int = 3) -> str:
    rows = analytics.performance_rows(db_path, campaign_id)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    scope = f"campaign `{campaign_id}`" if campaign_id else "all campaigns"
    measured = [r for r in rows if r.get("views") is not None]
    lines = [f"# Retention report", "", f"Generated {now} from analytics.db, {scope}: {len(rows)} posts, "
             f"{len(measured)} with metrics.", ""]
    if not measured:
        lines += ["No metrics logged yet. Log views, 3-second hold and average % viewed for your posts in the "
                  "dashboard, then export again.", "", "## Scorer guidance", "", "(no data yet)", ""]
        return "\n".join(lines)
    total_views = sum(r["views"] or 0 for r in measured)
    total_pay = sum(r["payout_usd"] or 0 for r in measured)
    lines += [f"Total views {total_views:,}, payout ${total_pay:,.2f}, median 3-second hold "
              f"{_fmt(_med(measured, 'hold_3s_pct'), '%')}, median % viewed {_fmt(_med(measured, 'avg_pct_viewed'), '%')}.",
              "", "## Breakdown", ""]
    lines += _table("By hook variant", group_stats(rows, lambda r: VARIANT_LABEL.get(r["kind"], r["kind"])))
    lines += _table("By tension score", group_stats(rows, lambda r: _band(r["tension_score"])))
    lines += _table("By proof cards", group_stats(rows, lambda r: r["proof_types"] or "none"))
    lines += _table("By loop", group_stats(rows, lambda r: "loop" if r["loop_possible"] else "no loop"))
    lines += _table("By platform", group_stats(rows, lambda r: r["platform"] or "?"))
    g = guidance(rows, min_posts=min_posts)
    words, capped = 0, []
    for line in g:  # the prompt gets at most ~300 words of guidance
        words += len(line.split())
        if words > 300:
            break
        capped.append(line)
    g = capped
    lines += ["## Scorer guidance", ""]
    lines += g or [f"- Not enough measured posts yet for a reliable pattern (need {min_posts}+ per group)."]
    lines.append("")
    return "\n".join(lines)


def export(db_path: str | Path, out_path: str | Path, campaign_id: str | None = None, min_posts: int = 3) -> Path:
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_report(db_path, campaign_id, min_posts))
    return out
