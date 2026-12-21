# ClipEngine learning loop (v1): ledger, A/B variants + bandit, campaign scout

Everything runs locally. Nothing posts, uploads, or logs in anywhere. The UI stays on 127.0.0.1.

## The loop

1. **Make variants.** `bin/clipengine run <url|file> --brief briefs/x.yaml --variants`
   renders two versions of every picked moment (`clip_01_A.mp4` and `clip_01_B.mp4`). The bandit picks
   the settings, and B differs from A in the one setting the loop is least sure about:
   - hook style: name+number, question, contrarian or statement (picked from the hook options)
   - start: as picked, or "late" (opens on the 2nd sentence, cold-open style)
   - length: full, or trimmed to 30 s or less at a sentence end
   - caption style: default, hormozi, pill or oneword
   - context card: none, or "series" (a 1.2 s branded intro card, so the post is an edited piece instead of a pure re-upload)
   Every clip is recorded in the ledger (`work/learning.db`) with its moment and features.
2. **Post the clips yourself**, then log each URL:
   `bin/clipengine ledger post --clip clip_01_A.mp4 --url https://youtube.com/shorts/...`
   You can also do this in the UI's **Learning** tab.
3. **Add stats.** There are three ways:
   - `bin/clipengine pull` uses the YouTube Data API v3 and the Instagram Graph API. Each one is skipped quietly until its keys exist.
   - `bin/clipengine ledger stat --clip clip_01_A.mp4 --views 5400 --watch-pct 41 --payout 2.10`
   - `bin/clipengine ledger import --csv stats.csv`, where the header is `clip` or `url`, then `views,watch_pct,likes,payout`. This also works for TikTok, which has no stats API for apps it hasn't audited.
4. **See what it learned.** Run `bin/clipengine bandit show`, or open the Learning tab. The next `--variants` run uses the updated beliefs automatically.

The **smarter mix** (`docs/MIX.md`) learns from the same ledger which clip length, lane and voice-take style earn the
most per account, and steers every run, not just `--variants` runs: `bin/clipengine mix show`.

How it learns: there is one Thompson-sampling bandit (mabwiser) per setting. When A and B of the same moment differ in a setting, the one with more views wins that setting. That's a clean A/B test, because the moment is the same. Every other setting is scored by whether the clip beat its campaign's median views.

Dry run on fake data, which uses a separate DB: `bin/clipengine learn-demo`. Sample output is in `samples/learning-demo.txt`.

## Keys (optional, later)

Put the keys in `work/learning.env` (git-ignored) or in environment variables:

```
YOUTUBE_API_KEY=...        # Google Cloud project with "YouTube Data API v3" enabled (free quota 10k units/day)
IG_USER_ID=...             # Instagram professional account id
IG_ACCESS_TOKEN=...        # from a Meta developer app with instagram_basic + instagram_manage_insights
```

The YouTube Data API returns views, likes and comments only. Watch % needs the YouTube Analytics API with OAuth, which is a later step.

## Campaign scout

- `bin/clipengine scout fetch` makes one polite read of the public page https://contentrewards.com/c/discover. That page is in their sitemap and allowed by robots.txt. It doesn't use their `/api/`, which robots.txt disallows, and it never touches whop.com, whose terms ban automated access. Results are cached for 1 hour, and the page shows about 20–25 campaigns.
- `bin/clipengine scout import --csv camps.csv` imports any campaigns you copy from other boards. Columns: `name,platforms,cpm,budget_left,max_payout,min_payout,creators,requires_application,type,url,days_left`.
- `bin/clipengine scout --platform youtube` ranks campaigns by expected $ per posted clip:
  approval chance (0.27, or ×0.6 if an application is needed) × min(cap, listed CPM × 0.46 realized × expected views) × budget factor.
  Expected views are the median from your own ledger once you have 5 or more clips on that platform; until then it uses 5,592.

## Clip quality flags (step 4)

- `--silence-cut` runs auto-editor (Unlicense) on each finished clip and removes gaps longer than 0.35 s, keeping 0.12 s margins. Captions are already burned into the picture, so they stay in sync. In the sample podcast it cut 1.3–1.5 s from each clip.
- `--caption-preset hormozi|pill|lime|oneword|cine|clean` uses the OpenShorts presets. `hormozi` now really reveals words as they're spoken, because `reveal` and `shadow` are passed through to the burn.
- Hook rubric: the local LLM scores every hook option 0–99 on hook, flow, value and trend, with a short reason. Options are ranked by 0.7 × rubric + 0.3 × pattern score, and the scores are saved in `scores.json` under `hook_options[].rubric`. With no LLM, a heuristic rubric is used. Set `CLIPENGINE_HOOK_RUBRIC=0` to turn it off.
- **The hook title is OFF on screen by default.** Hooks are still scored and become the post title or caption. Use `--hook-overlay`, or tick "Hook title on screen" in the UI, to burn the title in.
- `--punch-ins` adds short 10% zoom punch-ins (0.12 s ease) on key words: numbers, strong words, names, long content words. There's at most one every 6 s, at least 3.5 s apart, and only on single-person shots. Captions don't zoom.
- Framing fix: a wide two-person interview shot was being mistaken for a streamer webcam layout. The webcam layout is now only used when there's one small face with no full body around it. Otherwise the framing follows whoever is speaking.
- The review page's "Use this hook" now targets the right A/B variant, by file name. When the title isn't burned in, it only updates the post caption. When it is, it re-renders with the same caption style, punch-ins, silence cut and intro card.
- In the UI, "cut dead air" and "punch-ins" are ticked by default; "A/B variants" and "hook title on screen" are not.
