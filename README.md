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
| `CLIPENGINE_EDITOR_HANDLE` | `20` | seconds of source the editor keeps before and after a clip, for extending trims |

## Docs

- `CLIPENGINE.md`: pipeline, briefs, compliance, Windows + WSL2 setup
- `docs/PLAN_V3.md`: market research, the angle, features and what is next
- `docs/EDITOR.md`: the video editor, its project format and what it does not do yet
- `USAGE-learning-loop.md`: logging posts and learning from views
- `README_V2.md`: the Gemini-scored v2 pipeline in `v2/`

## Tests

```bash
python -m pytest clipengine/tests -q
python -m pytest v2/tests -q
```

ClipEngine reuses MIT-licensed parts of OpenShorts; see `LICENSE` and `NOTICE`.
