# CLAUDE.md

Guidance for Claude Code when working in this repository.

## What this is

ClipEngine: a local, CPU-first pipeline that turns long videos into ranked 9:16 clips for paid clipping campaigns.
`clipengine/` is the main pipeline (v1 + v3 standout features); `v2/` is the separate Gemini-scored pipeline.
Root modules `subtitles.py`, `hooks.py`, `ffmpeg_utils.py` and `fonts/` are reused from OpenShorts (MIT).

## Commands

```bash
python -m pytest clipengine/tests -q     # main suite (some tests need ffmpeg on PATH)
python -m pytest v2/tests -q             # v2 suite
bin/clipengine run <url|file> --brief briefs/x.yaml -n 6
bin/clipengine-ui                        # review page on 127.0.0.1 only
```

## Layout

- `cli.py` run pipeline: ingest, transcribe, candidates, `rank.py` (heuristic, then Ollama tournament),
  `crowd.py` (crowd avoidance), `vision.py`, render, `compliance.py`, `originality.py`, `review.py`.
- `take.py` voice takes, `originality.py` per-account cuts, `payout.py` posting plan, `llm.py` model router and
  spending cap, `ledger.py` SQLite learning ledger, `bandit.py` Thompson sampling.
- `editor.py` video editor: project JSON (segments, captions, overlays, look, audio), validation, ffmpeg graph,
  export as a clip version; `editor_api.py` its HTTP routes; `webui_static/editor.*` the page; `fontlib.py` the
  font picker (every OFL / Apache font in `fonts/`, with its licence file next to it). See `docs/EDITOR.md`.
- `standout_cli.py` holds the take / accounts / originality commands; `docs/PLAN_V3.md` explains why they exist.
- `hub/` posting hub (official APIs only): `store.py` accounts, app credentials, encrypted tokens and pacing limits
  (~/.clipengine/hub); `platforms.py` OAuth + publish for Instagram, Facebook Page, TikTok, YouTube; `queue.py` SQLite
  queue, pacing, one-file-one-brand rule, retries, dry run, worker; `mock.py` the four APIs mocked (dry runs, demo
  accounts, tests); `api.py` the /hub routes; `webui_static/hub.*` the page. See `docs/PUBLISHING.md`.

- `sniper/` campaign sniper: `fetch.py` polite HTTP (robots.txt, per-host gap, conditional GET, blocked hosts, login
  walls), `sources.py` YouTube Data API / Drive API / Doc export / feed / page readers, `store.py` SQLite under
  ~/.clipengine/sniper, `watch.py` tick (new videos, filters, rule-change holds) and the one-at-a-time runner,
  `mock.py` the offline demo campaign, `api.py` the /sniper routes, `cli.py`. See `docs/SNIPER.md`.

## Rules

- Local and free first. Any paid model call goes through `clipengine/llm.py` so the cap in `CLIPENGINE_BUDGET_USD`
  applies; with no cap set, paid calls must not happen.
- The posting hub never automates apps, emulates phones, spoofs devices or stores passwords; it posts only through
  each platform's official API with an OAuth token, stays under `store.LIMITS` ceilings, and starts in dry run.
- The sniper reads only public sources, through official APIs or robots.txt, with its own user agent; it never signs
  in, never fetches whop.com / TikTok / Instagram / Discord, and never tries to look like a browser.
- Everything degrades gracefully: missing Ollama, vision model, mediapipe or API key means a warning, not a crash.
- The repo is public: no hosts, IPs, server paths, account names, earnings or customer data in code, docs or commits.
- Keep both test suites green; add tests with every feature.
