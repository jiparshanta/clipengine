# ClipEngine v2: quant clipping pipeline

v2 turns a long video or a live stream into ranked 9:16 shorts, each in three hook variants, and learns from how the posted clips perform. It lives in `v2/` and reuses v1 (`clipengine/`) read-only: reframing, compliance checks, hook placement and audio signals. Nothing in v1 changed. The design and the reasons behind it are in [ARCHITECTURE.md](ARCHITECTURE.md).

```
ingest ─► scout_audio ─► score_multimodal ─► inject_context ─► split_hooks ─► analytics.db
  │          ▲   (top 15–20 windows,     (Gemini: tension 1–10,   (dark proof     (A / B / C variants,
  │          │    60–90 s, zero cost)     setup/climax/payoff,      cards, 2.5 s)    9:16, −14 LUFS)
  └─► chat_spikes (optional: chat >3x its rolling average boosts a window)
```

## Setup

System: Python 3.11–3.13, `ffmpeg` and `ffprobe` on PATH, and `libegl1` + `libgles2` (mediapipe needs them for v1 reframing).

```bash
python -m venv .venv-ce && . .venv-ce/bin/activate
pip install -r requirements-clipengine.txt -r v2/requirements.txt
cp v2/.env.example .env        # then set GEMINI_API_KEY and CLIPENGINE_BUDGET_USD
```

With no `GEMINI_API_KEY`, no spending cap (`CLIPENGINE_BUDGET_USD` unset or 0), or with `--mock` / `V2_MOCK_GEMINI=true`, the scorer is a deterministic mock, so the whole pipeline runs offline at no cost. Use it to check a setup before spending API calls.

### Spending cap

Every Gemini call in v2 (scoring, JSON repairs, storyboards, translations, pitch DMs) goes through the same cap as v1 (`clipengine/llm.py`):

- `CLIPENGINE_BUDGET_USD` is an all-time total in USD, shared by v1 and v2 and recorded in `work/spend.json`. Check it with `bin/clipengine budget`.
- Before each call the worst-case cost (prompt and media tokens in, `V2_MAX_OUTPUT_TOKENS` out, at list price) is reserved; calls already running count too, so 4 windows scored in parallel cannot pass the cap together. The real cost from the answer's token counts is recorded after.
- The default model is `gemini-3.5-flash-lite` (fallback `gemini-3.1-flash-lite`). If you choose a dearer scorer and it no longer fits, the call moves to the next cheaper fallback.
- When nothing fits, nothing is sent: the log says `spending cap: ...`, the remaining windows are scored by the free offline scorer (model `mock` in `scores.json`), storyboards use the free storyboard, pitch DMs use the template, and translated captions fall back to the original language.

## Running

```bash
# one source
python -m v2.run --url "https://www.youtube.com/watch?v=..." --niche tech_ai --campaign briefs/my_campaign.json
python -m v2.run --file talk.mp4 --campaign my_campaign --watermark @myclips

# a Twitch or Kick VOD, only one stretch of it
python -m v2.run --url https://www.twitch.tv/videos/123 --start 1:20:00 --end 2:05:00 --chat auto
python -m v2.run --url https://kick.com/<channel>/videos/<uuid> --start 3600 --end 7200

# batch: a folder (a synced Google Drive folder works) or a text file of sources
python -m v2.run --folder ~/Drive/raw_vods --campaign my_campaign
python -m v2.run --batch sources.txt --campaign my_campaign
```

`sources.txt` takes one URL or path per line, optionally followed by `--start`, `--end` and `--chat`:

```
https://www.youtube.com/watch?v=abc
https://www.twitch.tv/videos/123 --start 1:00:00 --end 2:00:00 --chat auto
/videos/podcast_ep12.mp4
```

Useful flags: `--no-render` (scout and score only), `--max-render N` (render the best N clips), `--no-resume` (redo every stage), `--transcript file.json` (skip Whisper), `--json` (print the run manifest), `-v`.

Sources: YouTube, X, Twitch and Kick VODs, any other yt-dlp URL, local files and folders. Kick links (`/video/<uuid>` included) go through browser impersonation, because Kick answers a plain client with 403; if it still refuses, the run stops with a 403 message that says what to update.

### Campaign brief

`--brief` (or `--campaign` given a file path) reads `campaign_brief.json`; v1 brief YAMLs in `briefs/` also work. `--campaign` given a plain name just labels the run with that campaign id. `--niche` and `--watermark` override the brief.

```json
{
  "campaign_id": "acme_q1",
  "niche": "tech_ai",
  "watermark_text": "@acmeclips",
  "required_tags": ["#ad", "@acme"],
  "min_clip_seconds": 20,
  "max_clip_seconds": 60,
  "allowed_ranges": ["0:10:00-end"],
  "banned_words": ["giveaway"],
  "platforms": ["tiktok", "instagram", "youtube"],
  "talent": ["Jane Doe"]
}
```

### What a run writes

Each run gets `output/<run_id>/`:

| File | What it holds |
|---|---|
| `source.json`, `campaign_brief.json` | what was ingested and the brief used |
| `candidates.json` | the scout's top windows with their features and reasons |
| `scores.json`, `scores/` | Gemini's scores per window (cached, so a rerun costs nothing) |
| `overlays/`, `overlay_manifest.json` | the proof cards and when each one shows |
| `clips/*_A_result_first.mp4`, `_B_headline.mp4`, `_C_cold_open.mp4` | the three variants (clips scoring 8.0+), with a thumbnail each |
| `run.json`, `run.log.jsonl` | the manifest and a structured log |

Windows below 7.5 are dropped. Kept windows from 7.5 up are listed; those from 8.0 up are rendered. Both thresholds are in `.env`.

The variants: **A** opens on 2.5 s of the climax, rewinds, then plays the clip from setup to payoff; **B** plays setup to payoff with the hook headline card and a slow zoom over the first 3 s; **C** cuts the intro and starts on the sentence leading into the climax. All three get the active-speaker 9:16 reframe, captions, proof cards and the watermark, and clips the scorer marks as loopable get a loop trim. Each is checked by v1's compliance pass and normalised to −14 LUFS (a measured second pass corrects any file more than 1 LU off).

Proof cards: stat, headline, tweet and chart cards are drawn locally. Logo and image cues use a file from `assets/proof/` whose name matches the cue (for example `assets/proof/openai.png` for "OpenAI revenue"). Nothing is scraped from the web, so put approved logos and screenshots there yourself; a cue with no matching file falls back to a text card.

## Comment engineering and post kits

Every clip's score now carries `pinned_comment_bait` (one question, at most 25 words, that invites a reply) and `caption_copy` (TikTok, Reels and Shorts up to 100 characters, X up to 280). Next to each rendered mp4, `<clip>.post_kit.json` holds the headline, the four captions with the brief's required tags added, the pinned comment and the source timestamps, ready to paste.

## Brand profiles

`v2/monetization/brand_profiles.yaml` defines `founder_war_stories`, `ai_cyber_alpha` and `campaign_burner_1`: font, accent colour, watermark text and position, and caption style. Use one with `--brand <name>` on a run (or the Brand select in the dashboard); `python -m v2.run brands` lists them and any font files that are missing.

## Translated subtitles

```bash
python -m v2.run --url <video> --campaign c1 --translate-to es [--source-lang de]
```

The scorer model rewrites each spoken line as natural, punchy speech in the target language, sized to how long the speaker takes to say it. Each line is then split into short cues timed to the original words, so the subtitles follow the speaker's cadence. Each variant gets `<variant>.<lang>.srt` and `.ass` beside it, and the `.ass` track is the one burned in. Without an API key the mock marks lines as `[es] ...` so a dry run shows the track is the translated one.

## Hidden Alpha Radar (watchlist)

```bash
cp v2/sourcing/sources.example.yaml sources.yaml       # git-ignored; put your feeds and channels in it
python -m v2.run monitor --watchlist sources.yaml --dry-run    # what would be queued
python -m v2.run monitor --watchlist sources.yaml --run        # poll every 15 minutes and work the queue
```

Sources can be RSS/Atom feeds, YouTube channels, Twitch or Kick channels (past broadcasts) and X Spaces links. Each poll queues items it has not seen, with the source's campaign, niche, brand and translation settings. Live or upcoming items wait until their replay is up; items older than `max_age_hours` and audio-only enclosures are skipped. The first poll of a new source queues only its newest `backfill` items, so adding a channel doesn't queue its whole back catalogue. State is kept in `v2/queue/alpha/state.json`.

## Franken-clips (multi-source storyboards)

```bash
python -m v2.run franken --topic "The 2022 prediction that came true" \
  --source "a=https://www.youtube.com/watch?v=...@12:30-14:00|2022 claim" \
  --source "b=https://www.youtube.com/watch?v=...@3:10-4:20|2026 interview" \
  --receipt "Company X triples revenue|Dec 2026|Example News" --brand founder_war_stories
```

Or `--request storyboard.json` with the same fields. Two to four source excerpts and up to three receipts go to the scorer model, which returns a storyboard: `setup_clip`, `receipt_overlay`, up to two bridge clips, `payoff_clip` and `transition_type` (cut or whoosh). Cuts are snapped to word boundaries, the total is held to 40-55 seconds, and the receipt is drawn as a headline card over a blurred still. The beats are stitched into one 1080x1920 video at −14 LUFS with a whoosh at each seam when chosen. Output: `output/franken/<run_id>/franken.mp4`, `franken.post_kit.json` and `storyboard.json`.

## Trojan Horse pitch packs

```bash
python -m v2.monetization.trojan_horse --url "<podcast episode, channel or feed URL>" --target-name "Jane Example" --sender "Your name"
```

Takes the newest finished episode, renders the top 3 clips without any watermark or brand, and writes `pitch_packs/<target>/`: the three mp4s (with thumbnails and post kits), `pitch_dm.txt` (a short DM and an email version that cite each clip's timestamp and offer a monthly retainer, with no invented numbers, links or hype words) and `pitch_pack.json`. **Nothing is sent.** You read the pack and send it yourself. `pitch_packs/` is git-ignored.

## Live mode

```bash
python -m v2.run --live --url https://www.twitch.tv/<channel> --campaign my_campaign --max-hours 4
```

streamlink pipes the stream into ffmpeg, which writes 15-minute chunks to `v2/queue/live_chunks/`. Each finished chunk is scored and rendered while recording continues; consecutive chunks overlap by 60 seconds so a moment on a boundary isn't lost. If streamlink's plugin breaks, the recorder falls back to yt-dlp. Recording stops when free disk drops below `LIVE_MIN_FREE_GB`, and chunks older than `LIVE_KEEP_HOURS` are removed.

## Chat spikes

`--chat auto` fetches a public Twitch or YouTube chat replay; `--chat log.json` reads a file. Accepted logs: a plain list of `{"t", "text"}`, chat-downloader output, TwitchDownloaderCLI JSON, yt-dlp `live_chat.json`, or JSON lines of any of those. A window where chat runs above 3x its rolling average gets a scout boost (`CHAT_SPIKE_FACTOR`, `CHAT_BOOST`).

## Dashboard

```bash
python -m v2.run dashboard            # http://127.0.0.1:8770
```

It runs on localhost only and works the queue in the background.

- **Queue:** submit sources, watch each job's stage, cancel, and see live chunks.
- **Clips:** per run, each clip's tension score, headline, setup/climax/payoff timestamps and proof cues, with A, B and C playing side by side ("Play A/B/C together"), the compliance result, and a form to log where a variant was posted.
- **Brand / translation:** the Queue form has a Brand select and translate-to and source-language fields.
- **Franken-Clip:** a storyboard builder (2-4 source rows with time ranges, receipts, brand, transition, length) and the finished franken-clips with their beats table and post kit.
- **Pitch packs:** URL, target name and your name, then **Generate Trojan Horse Pitch Pack**; finished packs show the clips and `pitch_dm.txt`. Nothing is sent from the dashboard.
- **Metrics:** log views, 3-second hold, average % viewed and payout per post, then **Feedback Export**.

## Analytics and the feedback loop

Every run is recorded in `analytics.db` (SQLite): runs, clips, variants, posts and metrics. From the CLI:

```bash
python -m v2.run post <run_id>/<clip_id>/B_headline --platform tiktok --url https://...
python -m v2.run metrics <post_id> --views 12000 --hold 71 --viewed 48 --payout 18.50
python -m v2.run report --campaign acme_q1      # same as Feedback Export
python -m v2.run jobs                           # queue status
```

Feedback Export writes `output/retention_report.md`: medians by hook variant, tension band, proof cards, loop and platform, then a short "Scorer guidance" section (which variant wins, whether high tension really holds better, which headlines lost viewers). The scorer reads that section on the next run, so what performs shapes what gets picked. Variants with fewer than 3 posts are left out of the comparisons (`--min-posts`).

## Tests

```bash
pytest v2/tests -q
```

The suite covers the scout, the schemas, the ffmpeg command builders, URL handling, chat spikes, proof cards, the hook renderer, the Gemini client (fallback, retry, repair, cache), live chunking, brand profiles, comment copy, translated subtitles, the watchlist monitor, franken-clip storyboards and renders, pitch packs, the app layer, and a mocked-Gemini end-to-end dry run that renders all three variants with no ffmpeg errors and checks loudness. It needs ffmpeg but no API key and no network.

## Settings

All settings are environment variables, read from `.env` at the repo root or `v2/.env`. `v2/.env.example` lists every one with its default.
