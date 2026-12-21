# ClipEngine v2: Quant Clipping Engine — Architecture

Status: **Phase 1 (audit + plan). No v2 code is written yet.** Branch: `v2-quant-pipeline` (cut from `main` @ `1dc8085`).

v2 is a new, self-contained package at `v2/` that sits beside v1. Nothing under `clipengine/` or the
OpenShorts root files is edited; v2 imports a handful of v1 modules read-only (listed in §2). `bin/clipengine`,
`bin/clipengine-ui`, the review page, the ledger, the bandit and every v1 test keep working unchanged.

---

## 1. Audit: what v1 does today

The repo is a local fork of OpenShorts (MIT). Two codebases live in it:

* **OpenShorts root** (`main.py`, `app.py`, `gemini_worker.py`, `clip_selection.py`, …, ~160k lines incl. tests and
  the React `dashboard/`). Torch + Ultralytics (AGPL) + Gemini SaaS app. **Not used by ClipEngine** and not touched by v2.
* **ClipEngine v1** (`clipengine/`, ~5.8k lines, CPU-only, $0, local Ollama). This is the product v2 upgrades.

| Stage | v1 module | How it works now |
|---|---|---|
| Ingest | `ingest.py`, `hotwindows.py`, `hls.py`, `prescan.py` | yt-dlp ≤1080p. Sources > 75 min download only "hot windows" (YouTube heatmap, chat spikes, chapters, or an audio pre-scan of 30 s blocks with YAMNet laughter/crowd). Twitch windows fetched as parallel HLS segments with exact offsets. Each piece is a `Part(path, offset, duration)`. **Live streams are rejected**; **Kick is not handled**; no `--start/--end`. |
| Transcribe | `transcribe.py`, `yt_captions.py` | faster-whisper `small.en` CPU int8 with word timestamps, cached per part; YouTube json3 captions used first when present. |
| Signals | `signals.py` | Per-second loudness z-score, heatmap, chat-rate z-score, YAMNet laughter/crowd. |
| Candidates | `candidates.py` | Sentence-aligned windows at lengths spread across the brief's min/max. |
| Rank | `rank.py` | Text heuristics → NMS shortlist of 16 → Swiss pairwise tournament with a local Qwen (Ollama), Bradley-Terry fit, deterministic. **Text-only: the model never sees or hears the clip.** |
| Hooks | `rank.py`, `hook_formats.py`, `variants.py` | 3 grounded hook options per pick (numbers/claims must be said in the clip), 10 public hook formats as few-shot. |
| Reframe | `reframe.py` | One ffmpeg decode → scdet cuts + 4 fps samples → BlazeFace/YuNet faces → active speaker by mouth motion with hysteresis → `track` / `split` / `facecam` / `fit` segments. |
| Render | `render.py` | One ffmpeg pass per clip: crops → concat → karaoke ASS captions → hook PNG → `loudnorm` −14 LUFS → x264 1080×1920@30. Optional punch-ins, silence cut. |
| Compliance | `compliance.py`, `ledger.py` (reuse ledger) | Brief YAML → PASS/FAIL/WARN/MANUAL per clip (length, format, loudness, captions, banned words, FTC tags, allowed ranges, cross-campaign reuse via dHash). |
| Operator | `cli.py`, `webui.py`, `review.py`, `edit.py`, `clipedit.py` | CLI, local web UI on 127.0.0.1:8765 (stdlib HTTP server), review.html with hook picking + 8 s re-render, chat edits with versions. |
| Learning | `ledger.py`, `bandit.py`, `stats_pull.py`, `scout.py` | SQLite `work/learning.db`, factored Thompson-sampling bandit over hook style / length / caption style, YouTube + Instagram official-API stat pulls, campaign $/clip scout. |

### What v1 does well (v2 reuses it)

1. **Reframing** (`reframe.plan` + `segment_filter`): real active-speaker detection, facecam detection for streamers,
   stable crops. This is the "smart 9:16 active-speaker framing" the v2 spec asks for. v2 calls it, it does not rewrite it.
2. **Render core** (`render.py`): proven one-pass ffmpeg graph with ASS captions and loudnorm. v2 builds its three
   hook variants as extra filter stages around the same segment crops.
3. **Grounding guard** (`rank.hook_problems`, `grounding_problems`): stops invented numbers/quotes in hooks. v2 runs
   every Gemini `hook_headline` through it (an ungrounded headline is a compliance risk on paid campaigns).
4. **Long-VOD economics** (`hotwindows`, `hls`, `prescan`): never downloads a 6 h VOD to find 5 minutes of gold.
5. **Compliance checks** (`compliance.py`): every v2 variant goes through the same brief checklist.
6. **Transcription** (`transcribe.py`): v2 still needs word timestamps for captions, cold-open sentence boundaries and
   the grounding guard, but only for the 15–20 scout windows, not the whole source.
7. **Ledger + bandit**: v2's analytics rows can also be written to the v1 ledger so the bandit keeps learning.

### What v2 changes and why

| Gap in v1 | v2 answer |
|---|---|
| Ranking is text-only (a scream or a chart on screen ranks low) | `score_multimodal.py`: Gemini watches and hears each candidate window |
| Hooks are one overlay style per clip | `split_hooks.py`: 3 structurally different openings per clip (result-first, headline card, cold open) |
| No on-screen proof when a speaker cites a stat/company | `inject_context.py`: timed proof cards |
| No Kick, no live, no time-range trim | `ingest.py` + `live.py` |
| Learning tracks views/payout but not 3 s hold or % viewed per hook variant | `app/analytics.py` + `retention_report.md` fed back into the scorer prompt |

---

## 2. v2 directory structure

```
v2/
  __init__.py
  run.py                  # `python -m v2.run ...` entry point (thin; delegates to app/cli.py)
  config.py               # Settings dataclass, loads .env via python-dotenv, every knob in one place
  log.py                  # structured JSON-lines logging (stage, run_id, clip_id, elapsed_ms)
  schemas.py              # Pydantic v2 models shared by every stage (see §3)
  pipeline/
    __init__.py
    ingest.py             # sources → Source(parts, wav_16k_mono, meta, brief)
    live.py               # --live: streamlink | ffmpeg -f segment → 15-min chunks, watcher triggers the pipeline
    scout_audio.py        # zero-cost local pre-filter → candidates.json (top 15–20 windows of 60–90 s)
    chat_spikes.py        # optional: chat log JSON → per-second velocity, >3x rolling-average boost
    transcribe.py         # adapter: v1 faster-whisper on candidate windows only
    score_multimodal.py   # Gemini video+audio scoring, strict schema, ≥7.5 filter; MockScorer when no key
    inject_context.py     # visual-proof cues → PNG cards + overlay_manifest.json
    split_hooks.py        # 3 hook variants per clip ≥8.0
    ffmpeg_cmd.py         # pure functions that BUILD ffmpeg/streamlink argv lists (unit-tested, no I/O)
    sfx.py                # procedural whoosh/rewind SFX generated with ffmpeg (no licensed audio files)
    orchestrate.py        # stage runner: caching per stage, resumable, writes run manifest
  app/
    __init__.py
    cli.py                # argparse: run, live, batch, dashboard, metrics, report
    dashboard.py          # FastAPI app (127.0.0.1 only) + Jinja-free static HTML/JS
    static/index.html     # queue, side-by-side A/B/C players, scores, metrics form, Feedback Export
    analytics.py          # SQLite analytics.db (schema §6), optional sync into v1 ledger
    feedback.py           # retention_report.md generator + prompt-context block for the scorer
    queue.py              # file-backed job queue (v2/queue/*.json), one worker thread
  queue/                  # runtime only, gitignored (live_chunks/, jobs/)
  tests/
    fixtures/             # tiny synthetic audio + chat JSON + a mocked Gemini response
    test_scout_audio.py
    test_chat_spikes.py
    test_schemas.py
    test_ffmpeg_cmd.py
    test_ingest_urls.py   # URL classification, Kick URL forms, time-range args (no network)
    test_inject_context.py
    test_e2e_dryrun.py    # synthetic 3-min video → mocked Gemini → 3 variants render, ffmpeg exit 0
  requirements.txt
  .env.example
README_V2.md              # setup, .env, daily operator commands
ARCHITECTURE.md           # this file
```

Output goes to `output/<run_id>/` (already gitignored) instead of v1's `out/`:

```
output/<run_id>/
  source.json  candidates.json  scores.json  overlay_manifest.json  run.log.jsonl
  overlays/cue_*.png
  clips/<clip_id>_A_result_first.mp4  <clip_id>_B_headline.mp4  <clip_id>_C_cold_open.mp4  (+ .jpg thumbs)
  compliance.json  compliance.md
```

---

## 3. Data contracts (`v2/schemas.py`)

```python
class CampaignBrief(BaseModel):          # campaign_brief.json (v1 brief YAML also accepted and converted)
    campaign_id: str; niche: str                      # e.g. "tech_ai"
    watermark_text: str | None; required_tags: list[str] = []
    max_clip_seconds: float = 90; min_clip_seconds: float = 20
    aspect_ratio: Literal["9:16", "1:1", "4:5", "16:9"] = "9:16"
    allowed_ranges: list[str] = []                    # "2:46:29-end", same syntax as v1
    banned_words: list[str] = []; platforms: list[str] = []

class Candidate(BaseModel):              # one row of candidates.json
    id: str; start: float; end: float; scout_score: float
    features: dict[str, float]           # energy_z, laugh_p, speaker_switches, pause_drama, chat_boost
    reasons: list[str]

class VisualProofCue(BaseModel):
    timestamp: float                     # seconds on the source timeline
    query: str                           # "Nvidia market cap 2026", "@elonmusk tweet", ...
    overlay_type: Literal["stat_card", "headline_card", "logo_card", "image", "tweet_card", "chart_card"]

class ClipScore(BaseModel):              # Gemini response_schema, validated again locally
    candidate_id: str
    tension_score: float = Field(ge=1, le=10)
    setup_start: float; climax_start: float; payoff_end: float   # setup_start < climax_start < payoff_end
    hook_headline: str                   # validator: ≤ 7 words, grounded (v1 guard)
    visual_proof_cues: list[VisualProofCue]
    loop_bridge_note: str; loop_possible: bool
    reasoning: str                       # one line, for the dashboard
```

Validators enforce: timestamps inside the candidate window, ordering, ≤7-word headline, cues inside
`[setup_start, payoff_end]`. A response that fails validation gets **one** repair pass through the lightweight
model; if it still fails the candidate is dropped and logged, never guessed.

---

## 4. Module design

### 4.1 `ingest.py` — source and campaign intake

| Input | How |
|---|---|
| YouTube URL | yt-dlp (reuses v1 `_download` format string and hot-window plan for long videos) |
| Twitch VOD (`twitch.tv/videos/<id>`) | yt-dlp; long ranges via v1 `hls.download_section` (8 parallel segments, exact offset) |
| Kick VOD (`kick.com/video/<uuid>`, `kick.com/<user>/videos/<uuid>`) | yt-dlp Kick extractor with `--impersonate chrome` (needs `curl_cffi`) to pass Cloudflare's 403; fallback adds `--add-header` Referer/Origin `https://kick.com` and a desktop UA. If yt-dlp still 403s, the HLS playlist URL from the Kick API response is fetched through `hls.download_section` with the same headers. |
| X video / X Spaces URL | yt-dlp. **Spaces are audio-only**: the pipeline marks the source `audio_only=True` and split_hooks renders a waveform-on-dark-card background instead of a crop. |
| Local `.mp4` / folder | single file, or every video in a folder (a Google Drive **sync** folder works this way). A `drive.google.com` share link is not supported in this phase (would need Drive API or gdown + OAuth); flagged in §9. |
| `--start / --end` | yt-dlp `--download-sections "*START-END"` (+ `--force-keyframes-at-cuts` off by default; offset corrected like v1). For local files: `ffmpeg -ss/-to` stream copy. |

Always produces `audio_16k_mono.wav` (`ffmpeg -ac 1 -ar 16000 -c:a pcm_s16le`) next to each part, and loads
`campaign_brief.json` (or a v1 `briefs/*.yaml`, converted) into `CampaignBrief`.

### 4.2 `live.py` — rolling-chunk live mode (`--live`)

```
streamlink --stdout --twitch-disable-ads <channel_url> best
  | ffmpeg -i pipe:0 -c copy -f segment -segment_time 900 -reset_timestamps 1 -strftime 1
           v2/queue/live_chunks/<channel>_%Y%m%d-%H%M%S.mp4
```

* A watcher polls the folder; a chunk is "complete" once ffmpeg has opened the next one (or the file is unchanged for
  10 s after the stream ends). Each complete chunk is pushed onto the job queue and goes through the normal pipeline
  (scout → score → render) while recording continues. One scoring worker, so chunks queue rather than overlap.
* Twitch and Kick both via streamlink plugins. Kick's plugin has broken before when Kick changed its API; if streamlink
  fails, fall back to `yt-dlp -o - <live_url>` piped into the same ffmpeg segmenter.
* Chunk boundaries can split a moment: each chunk also gets the last 60 s of the previous one prepended at scout time
  (overlap window), and duplicate candidates are removed by timestamp.
* Disk guard: stop recording below `LIVE_MIN_FREE_GB` (default 5) and delete processed chunks after `LIVE_KEEP_HOURS`.

### 4.3 `scout_audio.py` — local, zero-cost pre-filter

Runs on the 16 kHz WAV only; a 3 h source should scout in a few minutes on CPU.

| Feature | Method |
|---|---|
| High-energy vocal spikes | RMS energy (librosa, 25 ms frames) inside VAD speech frames, rolling z-score over 120 s |
| Laughter / crowd bursts | v1 YAMNet events (`clipengine.signals.audio_events`) when the model file exists; otherwise a librosa fallback (spectral flatness + onset-rate bursts in non-speech frames) |
| Rapid speaker switches | Change-point count on MFCC means between VAD speech segments (cheap diarisation proxy, no pyannote) |
| Dramatic pauses | webrtcvad: silences 0.8–3 s that sit between two high-energy speech runs |
| Chat spikes (optional) | `chat_spikes.py` boost (4.4) |

Windows of 60–90 s slide in 5 s steps; score = weighted sum of feature z-scores; NMS (no overlap > 30 %);
top `SCOUT_TOP_K` (default 18) → `candidates.json`. Weights live in `config.py` so `retention_report.md` findings can
tune them later. `pydub` is **not** used: it imports `audioop`, which was removed in Python 3.13 (this repo targets
3.11–3.13); librosa + soundfile + numpy cover the same ground.

### 4.4 `chat_spikes.py` — chat-velocity signal (optional, modular)

* Accepts chat JSON from **chat-downloader** (v1 already uses it), **TwitchDownloaderCLI** (`comments[].content_offset_seconds`)
  and a plain `[{t, text}]` list; format auto-detected.
* Messages per second → 30 s rolling mean; a second is a spike when velocity > `3.0 ×` the rolling average of the
  previous 5 min (threshold configurable). Hype tokens (v1 `hotwindows.HYPE`: KEKW, W, POG, LUL…) count 1.5×.
* Output: per-second boost series; `scout_audio` multiplies window scores by `1 + CHAT_BOOST * spike_fraction`.
* Reason it is a file input: v1 notes that chat-downloader 0.2.8's Twitch replay endpoint currently fails
  (`KeyError 'data'`), and Kick has no public replay API, so the operator supplies the log.

### 4.5 `score_multimodal.py` — the video brain (Gemini)

**Model check (done in this audit, 11 Dec 2026):**

| Spec name | Real? | Notes |
|---|---|---|
| `gemini-4-hydrogen` | **Yes.** Announced by Google on 12 Nov 2026; Google DeepMind's model card lists text, image, **audio and video** input, 1M-token context, available in the Gemini API. Reported price $1.50 / 1M input, $7.50 / 1M output. | Newer than the cached Gemini API models list I could read (2 Nov), which showed `gemini-4-argon` as the only Gemini 4 model, so I could not see whether Hydrogen is labelled stable or preview. Phase 2 makes the model a config value and checks it with `client.models.get()` at startup. |
| `gemini-3.5-flash-lite` | **Yes.** Stable on the Gemini API models page; text, image, video, audio, PDF in; structured output supported. | Used for the repair/format pass and as the cheap scorer fallback. |

**Default changed 21 Dec 2026 (spend guard):** the scorer default is now `gemini-3.5-flash-lite` → `gemini-3.1-flash-lite`,
and every call goes through the spending cap in `clipengine/llm.py` (see README_V2.md, "Spending cap").
`gemini-4-argon` was retired on 15 Dec 2026, so it is no longer a fallback. Hydrogen stays available by setting
`V2_SCORER_MODEL=gemini-4-hydrogen`. Formatter `gemini-3.5-flash-lite` → `gemini-3.1-flash-lite`.

SDK: `google-genai` 3.x (current: 3.9.0; root `requirements.txt` pins 1.75.0 for the OpenShorts app, which v2 leaves alone
by keeping its own `v2/requirements.txt`). Calls use `client.models.generate_content` with
`config={"response_mime_type": "application/json", "response_schema": ClipScore}` — the same structured-output path
`gemini_worker.py` already uses — so the SDK returns a validated object. (Google's newer docs show
`client.interactions.create`; the wrapper isolates this behind one function so switching is one edit.)

Per candidate:
1. Cut the window to a small proxy locally: `ffmpeg -ss -to`, 480p, 1 fps-friendly, AAC mono 64k (a 90 s clip ≈ 2–4 MB).
2. Send inline (< 20 MB) or via the Files API, with `media_resolution=low` (≈ 66 tokens/frame instead of 258).
3. Prompt includes: the brief's niche, the v1 grounding rules, the scoring rubric (penalise slow setups; reward conflict,
   contrarian claims, stakes, emotional shift), and — once it exists — the "what performed" block from
   `retention_report.md`.
4. Validate → repair once with flash-lite → drop if still invalid. Keep `tension_score ≥ 7.5`; render variants only
   for `≥ 8.0` (7.5–7.99 are kept in `scores.json` and shown in the dashboard but not rendered; see §9).
5. Cache by `sha1(model, prompt_version, window_file_hash)` so reruns cost $0.

Rough cost: 18 windows × 90 s at low resolution plus audio is on the order of $0.20–0.60 of input per long VOD at the
reported Hydrogen price, before output tokens. Concurrency capped (`GEMINI_MAX_CONCURRENCY`, default 4) with v1-style
retry/backoff.

**Mock mode:** no `GEMINI_API_KEY`, no spending cap set, or `V2_MOCK_GEMINI=1` → `MockScorer` builds deterministic `ClipScore`s from the
scout features and transcript (headline from the highest-energy sentence, cues from numbers/proper nouns in the text).
The end-to-end test and the dashboard demo run entirely on this.

### 4.6 `inject_context.py` — anti-slop visual proof

* **Default: generated cards only** (Pillow, 1080-wide, dark `#0E0F12` panel, 28 px radius, soft drop shadow, one accent
  highlight bar, Montserrat ExtraBold / Archivo Black from v1 `fonts/`, plus Inter (OFL) added to `fonts/` for body text). Types: `stat_card` (big number + label), `headline_card`, `tweet_card`
  (handle + quoted text, clearly styled as a recreation, never a fake screenshot), `chart_card` (simple bar/line drawn
  from numbers the speaker said).
* Every number on a card must pass the v1 grounding check against the transcript: cards show **what was said**, not
  facts fetched from the web, so a card can never contradict the speaker or invent a stat.
* **Optional image provider** (off by default): a pluggable `ImageProvider` interface. Shipped implementations:
  `LocalFolderProvider` (operator drops logos/screenshots into `assets/proof/` named by keyword). A web-image search
  provider is left as an interface only: pulling arbitrary images/screenshots from the web raises copyright and
  brand-safety problems on paid campaigns. See §9.
* Output: `overlay_manifest.json` = `[{png, t_start, t_end (t_start + 2.5), x, y, w, h, anim: "pop"|"slide"}]`, placed in the
  upper third by default and moved by v1's `choose_hook_y` head-avoidance so it never covers a face or captions.

### 4.7 `split_hooks.py` — programmatic 3-hook renderer

Shared base: v1 `reframe.plan()` segments for the 9:16 crop, v1 ASS karaoke captions (restyled preset "v2-clean": Inter
SemiBold (OFL, added to `fonts/`), white with soft shadow, one-word accent, no bounce), proof overlays from the manifest, optional watermark/tag
from the brief, `loudnorm=I=-14:TP=-1.5:LRA=11`.

| Variant | Timeline | Extra filters |
|---|---|---|
| `A_result_first` | `[climax_start, climax_start+2.5]` → whoosh/rewind transition (0.35 s, reverse + blur + SFX) → `[setup_start, payoff_end]` | `concat` of two trims; SFX mixed with `amix`; captions re-timed per piece |
| `B_headline` | `[setup_start, payoff_end]` | first 3 s: dark headline card (`hook_headline`) over the picture with `zoompan`-free slow zoom (`scale` + `crop` with `t`-based 1.00→1.05) for smooth sub-pixel motion |
| `C_cold_open` | `[first_tension_sentence_start, payoff_end]` | the first sentence that starts at/after `setup_start` and isn't throat-clearing ("so", "um", "yeah so", "welcome back", greetings…) per transcript; cut on a word boundary |

* **Loop trim (optional, `--loop`)**: when `loop_possible`, trim the tail to end on a word boundary whose last 150 ms
  crossfade into the first 150 ms (`acrossfade`), so the platform loop sounds seamless.
* All commands come from `ffmpeg_cmd.py` as argv lists (no shell strings), which is what the unit tests check.
* Output: three `.mp4` per clip + thumbnails; each variant runs through v1 `compliance.check_clip`.
* Audio-only sources (X Spaces): picture = dark card with speaker label + `showwaves` waveform; captions carry the clip.

### 4.8 `orchestrate.py`

`ingest → (transcribe candidates) → scout → score → inject → split → compliance`, each stage writing its JSON and
skipping if a valid output already exists (resume after a crash or a rate limit). One `run_id` per source.

---

## 5. Operator layer (`v2/app/`)

### CLI

```bash
python -m v2.run --url "https://youtu.be/..." --niche tech_ai --campaign whop_01
python -m v2.run --url "https://www.twitch.tv/videos/123" --start 2:10:00 --end 2:40:00 --brief briefs/x.json
python -m v2.run --url "https://kick.com/<user>/videos/<uuid>" --campaign kick_test
python -m v2.run --live --url "https://www.twitch.tv/<channel>" --campaign live_01
python -m v2.run --batch queue.txt            # one URL (+ optional flags) per line
python -m v2.run --file ~/Videos/ep12.mp4 --mock   # force mocked Gemini
python -m v2.run dashboard                     # http://127.0.0.1:8770
python -m v2.run report                        # writes retention_report.md
```

### Dashboard: **FastAPI + one static HTML page** (recommended over Streamlit)

Reasons: `fastapi`/`uvicorn` are already in the repo, three `<video>` players side by side with synced scrubbing are
trivial in HTML and awkward in Streamlit, it matches v1's local-only web UI style, and it serves files from
`output/` without copying. Binds to 127.0.0.1 only; never posts or uploads anything (same rule as v1).

Screens: **Queue** (paste URLs, drop a `campaign_brief.json`, see job states and live chunks) · **Clips** (per clip: A/B/C
players, `tension_score`, setup/climax/payoff timestamps, headline, proof cues, compliance badges) · **Metrics** (log
per variant: platform, post URL, 3-second hold %, average % viewed, views, payout) · **Feedback Export** button.

### `analytics.db` (SQLite)

```
runs(run_id, source_ref, campaign_id, niche, created_at)
clips(clip_id, run_id, candidate_id, tension_score, setup_start, climax_start, payoff_end, hook_headline,
      loop_possible, scout_features_json)
variants(variant_id, clip_id, kind CHECK(kind IN ('A_result_first','B_headline','C_cold_open')), path, duration)
posts(post_id, variant_id, platform, url, posted_at)
metrics(post_id, captured_at, views, hold_3s_pct, avg_pct_viewed, likes, shares, payout_usd)
```

Optional `--sync-ledger` also writes each post/metric into v1 `work/learning.db` so the existing bandit learns from v2.

### `retention_report.md` (Feedback Export)

Per hook variant and per tension band (7.5–8, 8–9, 9–10): median hold-3s, median % viewed, median views, payout/clip,
with sample sizes; best headline word patterns; which proof-card types appear in the top quartile. Ends with a short
`## Scorer guidance` block that `score_multimodal.py` pastes into its prompt (capped at ~300 words, plain numbers only,
no free text from posts).

---

## 6. Dependencies

### `v2/requirements.txt` (Python 3.11–3.13)

```
google-genai>=3.9,<4          # Gemini SDK (structured output, Files API)
pydantic>=2.14,<3             # schemas + validation
python-dotenv>=1.2            # .env
yt-dlp>=2026.12.6             # ingest (YouTube / Twitch / Kick / X); keep updated
curl_cffi>=0.17               # yt-dlp --impersonate chrome (Kick Cloudflare 403s)
streamlink>=8.6               # live Twitch / Kick
librosa>=1.0                  # audio features
soundfile>=0.12               # WAV I/O for librosa
webrtcvad-wheels>=2.0.14      # VAD (maintained fork with prebuilt wheels)
numpy>=2.0
pillow>=10.0                  # proof cards, headline cards
fastapi>=0.136                # dashboard
uvicorn>=0.46
python-multipart>=0.0.27      # brief upload form
httpx>=0.27                   # Kick API fallback, image provider
pytest>=8                     # tests
# reused from v1 (requirements-clipengine.txt): faster-whisper, mediapipe, opencv-python-headless, pyyaml
```

`pydub` is deliberately left out (needs `audioop`, removed in Python 3.13).

### System

| Tool | Version | Why |
|---|---|---|
| `ffmpeg` / `ffprobe` | ≥ 6.1 with libx264, libass, libfreetype (Ubuntu 24.04 `apt install ffmpeg` has all three) | cut, render, loudnorm, segmenter, SFX |
| `yt-dlp` | pip (above); + `deno` for YouTube JS challenges (already in v1 setup) | downloads |
| `streamlink` | pip (above) | live mode |
| models | v1's `models/*.tflite`, YuNet `.onnx` (already documented in CLIPENGINE.md) | reframe, laughter |

### `.env` keys (`v2/.env.example`)

`GEMINI_API_KEY`, `CLIPENGINE_BUDGET_USD=0`, `V2_SCORER_MODEL=gemini-3.5-flash-lite`, `V2_FORMATTER_MODEL=gemini-3.5-flash-lite`, `V2_MAX_OUTPUT_TOKENS=8192`,
`V2_MOCK_GEMINI=0`, `V2_TENSION_KEEP=7.5`, `V2_TENSION_RENDER=8.0`, `SCOUT_TOP_K=18`, `SCOUT_MIN_S=60`,
`SCOUT_MAX_S=90`, `CHAT_SPIKE_FACTOR=3.0`, `GEMINI_MAX_CONCURRENCY=4`, `LIVE_SEGMENT_SECONDS=900`,
`LIVE_MIN_FREE_GB=5`, `V2_OUTPUT_DIR=output`, `V2_DASHBOARD_PORT=8770`, `KICK_USER_AGENT`.

---

## 7. Testing plan (Phase 4)

* **Unit**: scout features on synthetic audio (tone bursts = spikes, silence gaps = pauses, alternating timbres =
  switches); chat-spike detection on a fixture with a known 4× burst; `ClipScore` validation (bad ordering, 9-word
  headline, cue outside window, ungrounded number); every `ffmpeg_cmd` builder (exact argv for A/B/C, loudnorm,
  segmenter, yt-dlp section/impersonate args, Kick URL forms).
* **E2E dry run**: generate a 3-minute test video with ffmpeg (`testsrc2` + `sine` with bursts) → ingest → scout →
  MockScorer → inject → split → assert three `.mp4` per qualifying clip in `output/`, each 1080×1920, has audio, ffmpeg exit 0,
  loudness within ±1.5 LU of −14. Runs with no network and no API key.
* v1's own `clipengine/tests` are run before and after to prove nothing regressed.

---

## 8. Phases after approval

| Phase | Scope | Checkpoint |
|---|---|---|
| 2 | `v2/pipeline/*`, `schemas.py`, `config.py`, `log.py` | none (autonomous) |
| 3 | `v2/app/*`, dashboard, analytics, report | none |
| 4 | tests, e2e dry run, `README_V2.md`, `.env.example` | none |
| 5 | `.gitignore` audit (no secrets, no `.mp4`/`.wav`/`.db`), summary | **your yes before push + PR** |

`.gitignore` additions planned: `v2/queue/`, `output/` (exists), `*.wav`, `analytics.db`, `v2/.env`, `.venv-ce/`.

---

## 9. Open decisions (defaults I will use unless you say otherwise)

1. **Clips scoring 7.5–7.99**: kept and listed, not rendered (only ≥ 8.0 gets the 3 variants, as specified).
2. **Proof images**: generated cards only by default, plus a local `assets/proof/` folder you can fill. No automatic web
   image/screenshot scraping (copyright and brand-safety risk on paid campaigns).
3. **Google Drive**: local/synced Drive folders yes; Drive share links later (needs Drive OAuth).
4. **Dashboard**: FastAPI + HTML, not Streamlit.
5. **Transcription**: v1 faster-whisper on candidate windows only (Gemini could transcribe, but local is $0 and gives
   word timestamps the captions need).
6. **Gemini model names**: as you specified, both exist; they are config values with the fallback chain in §4.5.
7. **Licences**: v2 adds only permissive deps (librosa ISC, streamlink BSD-2, webrtcvad-wheels MIT, curl_cffi MIT,
   google-genai Apache-2.0). Nothing AGPL, consistent with v1's rule.

---

## 10. As built: where the code differs from this plan

Phases 2–4 follow the plan above. These points changed during the build; the code and `README_V2.md` are the reference.

* **Fonts:** cards and headlines use Anton, Archivo Black and Montserrat ExtraBold from v1 `fonts/`. Inter was not added, and captions use v1's own caption style rather than a new "v2-clean" preset.
* **Kick links:** `kick.com/video/<uuid>` (no channel) is rewritten to `kick.com/vod/videos/<uuid>`, the form yt-dlp expects; a refusal after impersonation stops the run with a 403 message.
* **Output layout:** each run writes to `output/<run_id>/` (stage files at the top, variants under `clips/`).
* **Proof cards** sit at y=230 on the 1080x1920 frame, clear of the headline band and the captions.
* **Variant A** is capped at the brief's `max_clip_seconds`, counting the 2.5 s preview and the rewind.
* **Variant C compliance:** v1's hook check expects a headline card, which C leaves out by design, so for C that check reads MANUAL ("check the first 3 s by eye") instead of FAIL.
* **Speaker switches:** a peak in the MFCC distance between consecutive 1 s blocks of speech (Euclidean), not diarization.
* **Loudness:** single-pass `loudnorm` landed short clips near −11.5 LUFS, so each render is measured and, when more than 1 LU off −14, corrected by a linear second pass with the video stream copied.
* **Queue:** file-backed jobs ordered by a `seq` field (nanosecond time), since several submissions can share a second.
* **Dashboard:** localhost only; requests that change data need an `X-V2: 1` header (a simple CSRF guard), and media paths are checked against traversal.
* **Feedback report:** uses medians rather than means, so one viral post doesn't skew a group; variants with fewer than `--min-posts` (3) posts are left out of comparisons.
* **Not built yet:** `--sync-ledger` (writing v2 posts into v1's `work/learning.db`) and Google Drive share links. A synced Drive folder works through `--folder`.
* **System packages:** mediapipe needs `libegl1` and `libgles2` on Linux.

## 11. Addendum: sourcing, franken-clips and monetization (as built)

Built on the same branch after the Phase 1 plan; v1 is untouched.

* **Comment engineering:** `score_multimodal` (prompt v2.2) returns `pinned_comment_bait` and `caption_copy`; bad copy goes to the same one-shot repair as bad timestamps. `split_hooks` writes `<clip>.post_kit.json` beside each mp4.
* **Brands:** `v2/monetization/brands.py` + `brand_profiles.yaml` (pydantic-validated). A profile fills the brief's watermark and caption style and sets the card style through a context variable, so concurrent renders don't share it.
* **Localization:** `v2/sourcing/localize.py`. One text call per clip (scorer model, formatter repair), lines kept 1:1 with the source segments, then split into cues timed by the original word timestamps. Cues are mapped onto each variant's output timeline (rewind pieces carry none). `.srt` and `.ass` are written; the `.ass` is burned in place of the source-language captions.
* **Alpha monitor:** `v2/sourcing/alpha_monitor.py`. RSS/Atom are parsed with the standard library; YouTube, Twitch and Kick channels are listed with `yt-dlp --flat-playlist -J`; X Spaces are probed one link at a time. Fetchers are injectable, so tests run offline. Jobs carry `origin: alpha:<source>`.
* **Franken-clips:** `v2/pipeline/franken_clip.py`. The storyboard schema is validated in code (known ids, beats ≥3 s, receipt 2.5-6 s, 40-55 s total, with a ≤6 s miss fixed by moving the payoff end). Beats render through the same `VariantSpec` path as normal clips, then one concat graph adds the watermark once, a whoosh at each seam and loudnorm; the −14 LUFS second pass is shared with `split_hooks`.
* **Pitch packs:** `v2/monetization/trojan_horse.py`. Runs `orchestrate` with no brand and no watermark, copies the top 3 B variants into `pitch_packs/<slug>/`, and writes the DM and email. Model copy that misses a timestamp, contains a link or uses hype words is replaced by a plain template. The pack is files only (`sent: false`); no code path sends it.
* **Queue:** jobs have a `kind` (`run`, `franken`, `pitch`), `options` and `origin`; the dashboard and CLI submit all three.
* **Not built:** posting to any platform or sending any message. Those stay manual.
