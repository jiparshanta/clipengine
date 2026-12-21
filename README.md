# ClipEngine

Turns long streams, podcasts and videos into ranked 9:16 clips for paid clipping campaigns, on your own computer.
Local and free by default (faster-whisper or YouTube captions, Ollama models, ffmpeg). Paid models are off until you set a
spending cap.

What makes it different from the generic clip tools (see `docs/PLAN_V3.md`):

- **Crowd avoidance**: it predicts which moments every other clipper will cut and plans around them.
- **Originality check**: each clip is scored against the 2026 platform rules on reused content, with fixes.
- **Your own voice take**: record a few seconds in the review page and it is mixed in with a MY TAKE caption.
- **Per-account cuts**: a different trim, caption look and hook per account, so no file is posted twice.
- **Payout planner**: expected $ per post, which account posts what and when, as a calendar file.
- **Hard spending cap** on every paid model call.
- **Video editor**: a timeline editor in the local app to finish any clip by hand: trim, split, reorder, mix clips,
  19 free fonts and 14 caption looks, word-by-word caption fixes, text and picture overlays, transitions, speed,
  framing, filters, music with ducking, any aspect ratio. Exports as a new version of the clip (`docs/EDITOR.md`,
  screenshot in `samples/editor.png`).
- **Posting hub**: connect Instagram, Facebook Page, TikTok and YouTube accounts through their official APIs, then
  schedule clip versions to them with per-account captions, hashtags and a pace well under each platform's limits;
  dry run and demo accounts to try it safely (`docs/PUBLISHING.md`, screenshot in `samples/hub.png`).
- **Campaign sniper**: watches a campaign's YouTube channel, Drive folder, rules Doc, feed or page, and starts clipping
  a new source video minutes after it goes up; flags rule changes as a diff and holds runs until you've looked.
  Official APIs and robots.txt only, demo campaign included (`docs/SNIPER.md`, screenshot in `samples/sniper.png`).

## Quick start

```bash
pip install -r requirements-clipengine.txt
ollama pull qwen3:4b && ollama pull qwen3:8b      # free local ranking and hooks
ollama pull qwen3-vl:4b                            # optional: free vision check

bin/clipengine run "<video url or file>" --brief briefs/<campaign>.yaml -n 6
bin/clipengine-ui                                   # review page: pick hooks, record your take, open the video editor
```

## Standout commands

```bash
bin/clipengine originality out/<run>                         # score + fixes for every clip
bin/clipengine take out/<run> clip_01 --audio take.m4a --mode pre --text "why this matters"
bin/clipengine accounts out/<run> clip_01 --accounts main,alt,third
bin/clipengine plan out/<run> --accounts main:tiktok,main:youtube,alt:tiktok --per-day 4
bin/clipengine budget                                             # paid spend so far and what is left
bin/clipengine hub schedule out/<run> clip_01 --accounts main:instagram,main:youtube   # posting hub queue
bin/clipengine sniper add "Pod" --brief briefs/<campaign>.yaml --source https://www.youtube.com/@creator   # watch drops
```

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `CLIPENGINE_CROWD` | `1` | crowd avoidance on or off |
| `CLIPENGINE_CROWD_LAMBDA` | `0.25` | how hard crowded moments are pushed down (a brief's `campaign.clippers` overrides it) |
| `CLIPENGINE_DEEP_SLOTS` | `4` | candidate slots kept for deep cuts |
| `CLIPENGINE_VISION` | `auto` | `auto`, `local`, `gemini` or `0` |
| `CLIPENGINE_VISION_MODEL` | first installed of `qwen3-vl:4b`, `gemma4:e4b`, ... | local vision model |
| `CLIPENGINE_VISION_WEIGHT` | `0.15` | how much the vision check moves the order |
| `CLIPENGINE_BUDGET_USD` | `0` | all-time cap on paid calls; `0` means no paid calls |
| `CLIPENGINE_SPEND_FILE` | `work/spend.json` | where spend is recorded |
| `CLIPENGINE_CLOUD_MODEL` | `gemini-3.5-flash-lite` | paid model used under the cap |
| `GEMINI_API_KEY` | | needed only for paid calls |
| `CLIPENGINE_HUB_DIR` | `~/.clipengine/hub` | posting hub accounts, encrypted tokens and queue |
| `CLIPENGINE_HUB_WORKER` | `1` | post due jobs while the app is open (`0`: use `clipengine hub worker` instead) |
| `CLIPENGINE_SNIPER_DIR` | `~/.clipengine/sniper` | campaign sniper state and Google API key |
| `CLIPENGINE_SNIPER_WORKER` | `1` | check campaign sources while the app is open (`0`: use `clipengine sniper watch`) |
| `CLIPENGINE_GOOGLE_API_KEY` | | free key for YouTube Data API + Drive API sources (or save it on /sniper) |
| `CLIPENGINE_YT_DAILY_UNITS` | `3000` | most of YouTube's free daily quota the sniper may use |
| `CLIPENGINE_EDITOR_HANDLE` | `20` | seconds of source the editor keeps before and after a clip, for extending trims |

## Docs

- `CLIPENGINE.md`: pipeline, briefs, compliance, Windows + WSL2 setup
- `docs/PLAN_V3.md`: market research, the angle, features and what is next
- `docs/EDITOR.md`: the video editor, its project format and what it does not do yet
- `docs/SNIPER.md`: the campaign sniper, where campaigns drop source videos, its manners and the Google API key
- `docs/PUBLISHING.md`: the posting hub, each platform's API rules and limits, setup, and why there is no phone farm
- `USAGE-learning-loop.md`: logging posts and learning from views
- `README_V2.md`: the Gemini-scored v2 pipeline in `v2/`

## Tests

```bash
python -m pytest clipengine/tests -q
python -m pytest v2/tests -q
```

ClipEngine reuses MIT-licensed parts of OpenShorts; see `LICENSE` and `NOTICE`.
