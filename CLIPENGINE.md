# ClipEngine (local prototype, week 1)

One command turns a long podcast / stream VOD into ranked, captioned 9:16 clips that are
checked against a campaign brief (Content Rewards / Whop style):

```bash
bin/clipengine run "https://www.youtube.com/watch?v=VIDEO_ID" --brief briefs/founder-podcast-b2b.yaml
bin/clipengine run ~/videos/episode.mp4 --brief briefs/streamer-ishowspeed-expedia.yaml -n 8
```

Each run writes `out/<title>-<time>/`:

| file | what |
|---|---|
| `clips/clip_NN.mp4` | 1080x1920, 30 fps, H.264 + AAC, -14 LUFS, karaoke captions, hook title on top |
| `clips/clip_NN.ass`, `.hook.png`, `.jpg` | caption track, hook overlay, thumbnail |
| `scores.json` | every pick: score, heuristic features, LLM sub-scores + reason, hook, post caption, source timestamps, layout plan, runners-up, stage timings |
| `compliance.json` / `compliance.md` | PASS / FAIL / WARN / MANUAL checklist per clip against the brief |
| `review.html` | open in any browser: video players, score bars, badges, copy-caption button, transcript |

Everything runs on your machine: no accounts, no cloud APIs, no uploads, $0.

ClipEngine started as a local clone of [mutonby/openshorts](https://github.com/mutonby/openshorts) (MIT core) and
still reuses its torch-free modules: `subtitles.py` (karaoke ASS captions), `hooks.py` (hook PNG), `ffmpeg_utils.py`
and `fonts/`. The rest of OpenShorts (its SaaS server, React dashboard, cloud and render services, ~120k lines) was
removed on the `v3-standout` branch because nothing in ClipEngine used it.

## Pipeline

1. **ingest** (`ingest.py`): yt-dlp download ≤1080p (YouTube heatmap + chapters kept from `info.json`). VODs longer than
   75 min download only the hot windows found by the Clipwright planner (`hotwindows.py`: heatmap peaks, chat spikes,
   chapters), **restricted to the brief's `source.allowed_ranges`**. When a VOD has neither chat replay nor a heatmap
   (Twitch today), an **audio pre-scan** (`prescan.py`) downloads only the audio of the allowed span in 6 parallel
   chunks, scores every 30 s for loudness spikes + YAMNet laughter + crowd/screams, and picks the windows. Video
   sections download as stream copies (YouTube: yt-dlp, offset corrected for the keyframe lead; Twitch: parallel HLS
   segments with the exact segment start). Parts are cached by window range; `CLIPENGINE_MAX_WINDOWS=N` keeps the top N. Chat replay via chat-downloader for Twitch / past YouTube lives. A local file picks up a sibling
   `<name>.info.json` if you saved one with `yt-dlp --write-info-json`.
2. **transcribe** (`transcribe.py`): faster-whisper `small.en`, CPU int8, word timestamps, VAD; cached per source. On a YouTube link, official or auto-generated json3 captions are used first when they exist (`yt_captions.py`), so Whisper is skipped; off with `CLIPENGINE_YT_CAPTIONS=0`.
3. **signals** (`signals.py`): per-second loudness z-score, YouTube "most replayed" heatmap, chat-rate z-score,
   laughter/reaction cues.
4. **candidates** (`candidates.py`): every window that starts on a sentence start and ends on a sentence end, at
   lengths spread across the brief's min-max.
5. **rank** (`rank.py`), v2: heuristic score (hook words, questions, numbers, "you", contrarian openers, no dangling
   "and/so/but" start, clean ending, pace, dead air, energy, heatmap, chat, **laughter and crowd/applause from YAMNet**)
   → NMS to a shortlist of 16 → **Swiss-system pairwise tournament** with the local LLM: 4 rounds × 8 pairings, every
   pairing asked in both A/B orders (a split decision is a tie, which cancels position bias), then a Bradley-Terry fit.
   The LLM sees `[laughs]` / `[crowd cheers]` tags where YAMNet heard them. final = 0.6·tournament + 0.4·heuristic.
   **Deterministic**: temperature 0, top_k 1, seed 42 (and a fixed CTranslate2 seed for whisper's fallback sampling).
   No Ollama → heuristic-only (`--no-llm` to force). After ranking, windows that look like a frozen ad slate or BRB card are skipped (`frozen.py`, fail-open; off with `CLIPENGINE_FROZEN_CHECK=0`).
6. **hooks**: the LLM (optionally a bigger one: `--hook-llm clipengine-qwen2.5-7b`) writes 3 hooks per pick, steered to
   the playbook pattern **named person + concrete act or number** (names come from `campaign.talent` and the title).
   A library of 10 public hook formats (`hook_formats.json`, from @usevolume's Dec 2026 post) is also given as
   few-shot examples; moments whose opening lines match a format get a small heuristic bonus, and the matched
   format is stored on the clip so the bandit can learn which ones pay off. Off with `CLIPENGINE_HOOK_PATTERNS=0`.
   Each option must pass the guard: numbers must appear in the clip with the same unit or noun (`$3B` needs
   "3 billion"); **time words** (days, years, overnight…) and **claim words** (fired, quit, sold, million, first,
   never, doubled…) must be said in the clip; no fragments ("Amjad Masad 160"), no "…", no invented quotes. Options are
   ranked by a pattern score (name +2, number +2, act verb +1, 4-8 words +1, vague words like reveals/shares/secret/something −1.5).
   On-screen profanity is rejected ("big ass baseball"). A sponsor read ("link in the description", "you'll get") gets
   a −0.35 ranking penalty and a compliance WARN.
   The review page shows all 3 options plus a free-text box (see "Picking hooks").
7. **reframe** (`reframe.py`): one ffmpeg decode feeds `scdet` (exact cut times) and a 4 fps sample stream →
   BlazeFace short-range per frame, and **OpenCV YuNet (small faces, MIT model) when BlazeFace finds nothing** (wide
   shots: on the Replit interview it found faces in 202 of the 378 frames BlazeFace missed) → faces tracked per shot →
   active speaker by mouth-region motion with hysteresis → `track` / `split` / person boxes / `fit` (blurred backdrop).
   **Streamer `facecam` layout**: a small (<16 % of frame height), still face in a side third of the frame is read as a
   webcam overlay → webcam panel 1080×720 on top, gameplay 1080×1200 below (`clip.layout: facecam` forces it).
   Each segment also records head rectangles in output pixels.
8. **render** (`render.py`): one ffmpeg pass per clip: crops → concat → captions → hook PNG → loudnorm -14 LUFS → x264.
   **Hook position** (`clip.hook_position`): `auto` tries top / high / upper-third / middle / just-above-captions and
   picks the slot that covers the least head area over time (captions and the split / facecam seams are off limits);
   or force `top`, `high`, `upper-third`, `middle`, `low` or a pixel y.
9. **compliance** (`compliance.py`) and **review** (`review.py`).

## Measured (build box: 8 vCPU, 16 GB, no GPU)

| Run | Wall time | Stages |
|---|---|---|
| v1, Replit 38-min interview, cold | 300 s | ingest 11, transcribe 141, rank 58 (3B scores), hooks 26, reframe 17, render 36, compliance 6 |
| v1, same, warm (transcript cached) | 135 s | |
| v2, same, warm, 7B hooks | 373 s | signals+YAMNet 6.5, rank 88 (tournament, 62 calls, 10 A/B flips), hooks 98, 6× (reframe 3-4 + render 7-15 + compliance 1) |
| v2, Kai Cenat Twitch VOD 5h29m, 3 hot windows, cold | 895 s | audio pre-scan 3 h audio ≈ 3 min + 40 s; video ingest 539 s (Twitch CDN ~0.5 MB/s here); transcribe 3×(12-41 s); rank 64; hooks 109 |
| v2, same VOD, warm | 450 s | rank 67, hooks 258 (one 7B call hung 160 s; now capped at 60 s) |
| re-render one picked hook | ≈ 8 s | `clipengine rerender <run> --picks picks.json` |

Tournament top 5 was identical across three Replit runs; places 6-8 can swap because the shortlist differs slightly
after the sponsor-read penalty (that is a data change, not randomness). 7B hooks were word-for-word identical across runs.

## v3 standout features (branch `v3-standout`, see docs/PLAN_V3.md)

| Feature | Command / switch | What it does |
|---|---|---|
| Crowd avoidance | on by default (`CLIPENGINE_CROWD=0` off); `campaign.clippers` in the brief | Models what every other clipper will cut (heatmap peaks, loud stretches, chat spikes, the opening, the title's words). Picks a portfolio: at most a few crowded **SPRINT** moments (post them first) plus **DEEP CUT** moments strong on their own words. |
| Originality check | `clipengine originality RUN` (also runs after every `run`) | Scores each clip against the 2026 platform rules (own voice, context, fresh trim and hook, captions, reframing, deep cut), warns when the same cut was already rendered for another campaign, and says what to add. |
| Your voice take | `clipengine take RUN clip_01 --audio take.m4a [--mode pre/post/over] [--text "..."]`, or **Record** in the review page (`clipengine-ui`) | Mixes 3-20 s of you into the clip on a frozen frame (or ducked over the opening) with a MY TAKE label and your words as a caption. The strongest originality signal. |
| Per-account cuts | `clipengine accounts RUN clip_01 --accounts main,alt,third` | A different sentence-boundary trim, caption look, hook line and zoom setting per account, so no file is posted twice. |
| Vision check | on when a local vision model or a budget exists (`--no-vision` off) | A 2x2 contact sheet of each top pick goes to `qwen3-vl:4b` / `gemma4:e4b` (free) or Gemini Flash-Lite (budget-capped); sinks clips that look dead with the sound off. |
| Hard spending cap | `CLIPENGINE_BUDGET_USD=5`, `clipengine budget` | Paid calls are off until you set a cap. Each call is estimated first and refused if it could pass the cap; real spend goes to `work/spend.json`. |
| Payout planner | `clipengine plan RUN... --accounts main:tiktok,main:youtube,alt:tiktok` | Expected $ per post (view floor, per-clip cap, your median views), accounts and times (3-5 a day, gap between posts, sprint first), submit-by times; writes `post_plan.md/.json/.ics`. |

## Picking hooks

```bash
bin/clipengine serve out/<run-dir>          # http://127.0.0.1:8765/review.html  (local only, Ctrl+C to stop)
```

Each clip card lists the 3 hook options (with their pattern score) and a free-text box. "Use this hook" re-renders
that clip in place (~8 s), re-runs the compliance checks, updates `scores.json` / `compliance.*` and writes the choice
to `picks.json`. A custom hook that fails the grounding guard is still rendered, with a warning. Opened as a plain file
the page collects picks and offers "Download picks.json"; apply them with
`bin/clipengine rerender out/<run-dir> --picks picks.json` (or `--rank 2 --title "..."`).

## Compliance checks (brief YAML → checklist)

| check | status if it fails | source |
|---|---|---|
| length within `clip.min_seconds..max_seconds` | FAIL | "missed brief detail (length)" |
| aspect 9:16, height ≥ 1920, fps ≥ brief | FAIL | platform/brief format |
| audio present; loudness in range (ebur128) | FAIL / WARN | |
| burned captions present, first caption ≤ 2 s | FAIL / WARN | most briefs require captions |
| hook text on screen from 0 s, ≤ `max_hook_words` | FAIL / WARN | "missed brief detail (hook)" |
| face or action (motion / cut) in the first 1.5 s | WARN | retention rule of thumb |
| banned words / banned topics (gambling, politics, drugs …) in audio, hook and caption | FAIL | brand safety |
| profanity (`allow` / `warn` / `fail`) | WARN / FAIL | |
| someone else's sponsor read in the clip ("link in the description", "you'll get", "just dropped"…; also a −0.35 ranking penalty) | WARN | brand safety |
| required spoken brand/topic mention | WARN or FAIL (brief) | "missed brief detail (brand mention)" |
| required @mentions and #hashtags in the post caption | FAIL | "missed brief detail (tag)" |
| FTC disclosure (#ad / #sponsored …) in caption | FAIL | "missing FTC disclosure" |
| footage inside `source.allowed_ranges` (e.g. "2:46:29-end") | FAIL | e.g. Expedia x IShowSpeed |
| same footage already cut for **another** campaign (local ledger `work/ledger.json`: source-range overlap or frame dHash) | FAIL | "reused edits across campaigns" |
| post only on the brief's platforms (X not counted, etc.) | MANUAL | |
| submit within 30 min of publishing | MANUAL + `clipengine posted` logs the deadline | CR terms §7.12 |
| one campaign per post | MANUAL | CR terms §7.11 |
| account linked, paid-partnership toggle, geo (% US), analytics proof | MANUAL (from `manual_checks`) | |

The ranked clips are generated to pass by construction (caption is built from the brief), so FAILs mostly come
from banned words in the speech, wrong footage ranges, reuse across campaigns, or clips you edit afterwards. Check any
clip, including ones edited in CapCut:

```bash
bin/clipengine lint my_edit.mp4 --brief briefs/founder-podcast-b2b.yaml \
  --caption "He almost sold the company #ad @atlasai #atlasai #founder #startups" --title "He almost sold the company"
bin/clipengine posted clip_01.mp4 --run out/<run-dir> --platform tiktok   # prints "submit by 10:42 PM CST"
bin/clipengine review out/<run-dir>                                        # rebuild review.html
```

Example briefs in `briefs/`: `streamer-ishowspeed-expedia.yaml` (modeled on the Expedia x IShowSpeed / Reach campaign:
$1/1k, 10k-view minimum, $500 cap, TikTok/IG/YT only, footage from 2:46:29 on), `founder-podcast-b2b.yaml` (modeled
on $2-$5/1k B2B founder campaigns such as Atlas AI at $4/1k, brand-safe, profanity = FAIL), and
`demo-replit-podcast.yaml` (used for the test run). Tags in the first two are placeholders: copy the real ones from
the live campaign page.

## Long VODs (2-12 h streams)

```bash
CLIPENGINE_MAX_WINDOWS=4 bin/clipengine run "https://www.twitch.tv/videos/<id>" --brief briefs/streamer-ishowspeed-expedia.yaml
```

- Signals, best first: YouTube "most replayed" heatmap, chat-replay spikes, then the audio pre-scan (Twitch: the
  chat-downloader 0.2.8 replay endpoint currently fails with a GraphQL `KeyError 'data'`, so Twitch uses the pre-scan).
- Only windows inside `source.allowed_ranges` are downloaded; `CLIPENGINE_MAX_WINDOWS` keeps the top-scored N.
- Twitch sections are fetched as HLS segments (8 parallel, resumable) and remuxed; the part offset is the exact
  segment start, so source timestamps and the footage-range check stay exact. YouTube sections use yt-dlp stream copy.
- On the build box the Twitch CDN gave only ~0.5-0.8 MB/s for 1080p60 (≈ 5 min per 280-s window); a home
  connection is usually much faster. `CLIPENGINE_DL_WORKERS` sets parallel windows.
- `briefs/test-long-vod-kai.yaml` is the test copy of the IShowSpeed-style brief used for the Kai Cenat VOD run.

## Setup on Windows 11 + WSL2 (16 GB laptop, no GPU needed)

```powershell
# PowerShell (admin), once
wsl --install -d Ubuntu-24.04
```

Then inside Ubuntu:

```bash
sudo apt update && sudo apt install -y ffmpeg git curl zstd python3-venv unzip
curl -fsSL https://deno.land/install.sh | sh    # JS runtime yt-dlp now wants for YouTube
curl -LsSf https://astral.sh/uv/install.sh | sh && source ~/.bashrc

# keep the project on the Linux filesystem (~/), not /mnt/c: it is ~10x faster
git clone https://github.com/mutonby/openshorts ~/clipengine   # or copy this folder over (it has the ClipEngine changes)
cd ~/clipengine
uv venv .venv-ce --python 3.12
uv pip install --python .venv-ce/bin/python -r requirements-clipengine.txt

mkdir -p models
MP=https://storage.googleapis.com/mediapipe-models
curl -L -o models/yamnet.tflite $MP/audio_classifier/yamnet/float32/latest/yamnet.tflite        # laughter/applause
curl -L -o models/face_detection_yunet_2023mar.onnx \
  https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx  # small faces
curl -L -o models/blaze_face_short_range.tflite \
  https://storage.googleapis.com/mediapipe-models/face_detector/blaze_face_short_range/float16/latest/blaze_face_short_range.tflite
curl -L -o models/efficientdet_lite0.tflite \
  https://storage.googleapis.com/mediapipe-models/object_detector/efficientdet_lite0/float16/latest/efficientdet_lite0.tflite

# Local LLM (optional but recommended). Either install Ollama for Windows (it serves WSL on 127.0.0.1:11434)
# or inside WSL:
curl -fsSL https://ollama.com/install.sh | sh
ollama serve > /tmp/ollama.log 2>&1 &        # skip if the Windows app is running
ollama pull qwen3:4b                           # ~2.5 GB, tournament judge (picked first when installed)
ollama pull qwen3:8b                           # optional, ~5.2 GB: better hooks
ollama pull qwen3-vl:4b                        # optional, ~3.3 GB: free vision check of the top picks
# Older picks still work: CLIPENGINE_LLM=qwen2.5:3b, CLIPENGINE_HOOK_LLM=qwen2.5:7b
# (Offline alternative used on the build box: `ollama create clipengine-qwen2.5-3b -f models/Modelfile.qwen3b`
#  with a local qwen2.5-3b-instruct-q4_k_m.gguf; edit the FROM path in the Modelfile.)

bin/clipengine run "https://www.youtube.com/watch?v=3FgPLbfs_oY" --brief briefs/demo-replit-podcast.yaml
explorer.exe "$(wslpath -w out)"               # open the output folder in Windows; double-click review.html
```

WSL2 memory: the default cap is 50% of RAM (8 GB on a 16 GB laptop), which is enough (whisper small ~1.5 GB, Qwen 3B
~2.5 GB). If you also run Chrome + OBS, add `C:\Users\<you>\.wslconfig` with `[wsl2]` `memory=10GB`.

Useful flags: `--hook-llm MODEL`, `--rounds 4` (tournament rounds), `--whisper base.en` (≈30% faster, a bit less accurate), `--no-llm`, `-n 10`, `--shortlist 24`,
`--no-chat`, `--out DIR`. Env: `CLIPENGINE_WORK`, `CLIPENGINE_OUT`, `OLLAMA_HOST`, `CLIPENGINE_LLM`, `WHISPER_THREADS`, `CLIPENGINE_YT_CAPTIONS`, `CLIPENGINE_FROZEN_CHECK`, `CLIPENGINE_HOOK_PATTERNS`, `CLIPENGINE_HOOK_FORMAT_BONUS`.

## Using the app

After setup you can skip the command line.

**From Windows:** copy the three files in `windows/` (`ClipEngine.bat`, `ClipEngine.ico`, `make-shortcut.ps1`) into `C:\Users\prash\ClipEngine\`, then run this once in PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File C:\Users\prash\ClipEngine\make-shortcut.ps1
```

That puts a ClipEngine icon on your Desktop (`C:\Users\prash\OneDrive\Desktop`). Double-click it: a browser tab opens at http://127.0.0.1:8765. Paste a video link, pick a campaign, and press Make Clips. Past runs appear in the sidebar; click one to open its review page (hook picking and re-render work there). The window stays minimized in the background while the local server is up.

**From Ubuntu:**

```bash
cd ~/clipengine && bin/clipengine-ui
```

Then open http://127.0.0.1:8765. The app binds to your laptop only and never posts or uploads anything.

The command line still works the same as before:

```bash
bin/clipengine run "VIDEO_LINK" --brief briefs/founder-podcast-b2b.yaml
```

## Licences and rules

- Ideas from other local clippers are reimplemented here in original code; AGPL-3.0 projects (including NeonClipping) are not copied in.
- No Ultralytics / YOLO (AGPL-3.0); faces and people via mediapipe (Apache-2.0) and OpenCV YuNet (MIT); laughter via
  YAMNet (Apache-2.0). faster-whisper MIT, Qwen2.5-3B
  Qwen Research licence (fine for personal use; check before commercial redistribution), yt-dlp Unlicense.
- OpenShorts core is MIT; its `cloud/` dir was commercial and has been removed (`NOTICE` still mentions it).
- Only clip footage a campaign has licensed to you, and download within YouTube's terms for that purpose. The tool
  never posts or submits anything; you post and submit yourself.
