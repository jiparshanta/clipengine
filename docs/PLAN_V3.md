# ClipEngine v3: the standout plan

**Angle in one line:** clip what the crowd won't, make every clip unmistakably yours, and spend money only where it
beats free.

## 1. What the market looks like (Dec 2026)

| Finding | Why it matters | Source |
|---|---|---|
| Campaigns pay about $1 per 1,000 views (range $0.50-2), with per-clip caps, and want proof submitted within about 30 minutes of posting. Content Rewards takes a 10% fee. | The first post on a moment wins; every clipper is racing for the same minutes. | aishorto.com, Whop clipping guide |
| Top rejection reasons: missed brief details, no ad disclosure, the same edit reused across campaigns, no proof. | Compliance is cheap to automate and expensive to get wrong. | aishorto.com |
| YouTube's Shorts originality change (Oct 1, 2026) credits your own voice, storytelling and point of view; template edits and AI voice-over that only describes the action do not count. | Pure re-cuts are losing reach and monetisation; a human take is now the moat. | ppc.land |
| TikTok: unoriginal content is not eligible for the For You feed. Instagram (2026): aggregator accounts lose recommendations; Content Protection matching arrived Nov 17. | Posting one file to several accounts is now detected. | tubefilter.com, cut.pro |
| What gets past duplicate detection: a different trim, opening frame, first caption line and crop. Mirroring and speed tricks are myths. | Per-account cuts should change exactly those things. | openclip.app |
| Virality scores in the big tools do not predict real views. | Learn from your own posted results, not a vendor score. | bigvu.tv |
| Competitors cost $6-24 a month (Ssemble, Opus Clip, Vizard, Choppity); recommended pace is 3-5 posts a day per account. | Everyone has the same auto-clipper, which is why everyone cuts the same moments. | ssemble.com |
| Shorts around 13 s or around 60 s do well; the first 3 seconds decide the swipe. | Hook and trim matter more than length targets. | vidiq.com |
| Local models: qwen3-vl:4b (about 3.3 GB, runs on CPU; transcript plus frames beat transcript alone by about a quarter in reports), gemma4 e2b/e4b (multimodal), qwen3:4b/8b; Parakeet TDT 0.6B v3 for speech. | Free models are now good enough for ranking, hooks and a sound-off check. | ollama.com, huggingface.co |
| Gemini 3.5 Flash-Lite: $0.30 in / $2.50 out per 1M tokens with a free tier; 3.1 Flash-Lite $0.25 / $1.50; the v2 default Hydrogen is $1.50 / $7.50. | Flash-Lite costs about a tenth of Hydrogen for scoring. | ai.google.dev pricing |

## 2. The insight: the crowd is the problem, so model the crowd

Every clipper on a campaign uses the same signals (YouTube's most-replayed heatmap, the loudest minute, the chat spike,
the first ten minutes, the title's words), so they cut the same 5-10 moments. On a campaign with 50 clippers, the
most-replayed moment gets posted 30 times and the platforms treat 29 of those as duplicates. The open water is:

1. **Moments nobody else will cut** that are still strong on their own words (deep cuts).
2. **Speed on the few crowded moments** worth racing for (sprints, posted first).
3. **A human layer** (your voice, your context line) that the originality rules reward and template tools can't fake.
4. **Different files per account**, so no account is ever a duplicate of another.
5. **Discipline on money**: free models by default, a hard cap on paid ones, and expected payout to decide what to post.

## 3. What was built on `v3-standout`

| Feature | Files | Tests |
|---|---|---|
| **Crowd avoidance**: a herd score per moment (heatmap 35%, energy 20%, chat 20%, laughs 10%, early position 10%, title overlap 5%), a penalty that grows with the number of clippers, reserved deep-cut slots, and a portfolio of a few SPRINT moments plus DEEP CUTs. Badges in the review page. | `clipengine/crowd.py`, `rank.py`, `cli.py`, `review.py`, briefs gain `campaign.clippers` | `test_crowd.py` (12) |
| **Originality check**: a 0-100 score against the 2026 rules (own voice 30, context 15, fresh trim 15, fresh hook 10, captions 10, reframing 10, deep cut 10), a "reused" warning when the same cut was rendered for another campaign, and the fixes to make. | `clipengine/originality.py`, `standout_cli.py` | `test_originality.py` (12) |
| **Your voice take**: record 3-20 s in the review page (or pass a file); it is placed before, after or ducked over the clip with a MY TAKE label and your words as a caption. Re-applied after later edits. | `clipengine/take.py`, `webui.py`, `review.py`, `clipedit.py` | in `test_originality.py` |
| **Per-account cuts**: different sentence-boundary trims, caption preset and position, hook line and zoom per account. | `originality.py` | in `test_originality.py` |
| **Model router with a hard cap**: paid calls are off until `CLIPENGINE_BUDGET_USD` is set; each call is estimated first and refused if it could pass the cap; spend is logged. Local models are tried first. | `clipengine/llm.py` | `test_llm_vision.py` (9) |
| **Vision check**: a 2x2 contact sheet of each top pick is judged by a free local vision model (or Flash-Lite under the cap) for how it looks with the sound off. | `clipengine/vision.py`, `cli.py` | `test_llm_vision.py` |
| **Payout planner**: expected $ per post from the brief's rate, cap and view floor and your own median views, adjusted for originality, lane and compliance; a schedule across accounts and platforms (3-5 a day, gaps, sprint first) with submit-by times, written as Markdown, JSON and a calendar file. | `clipengine/payout.py` | `test_payout.py` (8) |
| **Newer free models first**: qwen3:4b ranks, qwen3:8b or gemma4:e4b writes hooks; older qwen2.5 still works. | `rank.py` | existing tests |

Main suite: 100 tests before, 141 now (1 skipped). v2 suite unchanged and green.

### Removed, and why

Prashant asked to drop parts that aren't needed. On this branch only:

- The OpenShorts SaaS app (`app.py`, `main.py`, the Gemini worker and editor, about 120k lines): ClipEngine never
  imported it, and it carried cloud, billing and deployment code that doesn't belong in a local tool.
- `dashboard/` (React), `remotion/`, `render-service/`, `osrender/`, `cli/`, `integrations/`, `ops/`, `skills/`,
  `examples/n8n`: front ends and services for that SaaS app.
- OpenShorts docs, tests, Docker files, requirement locks, manifests and watermark assets: they described and tested
  the removed code.

Kept: the modules ClipEngine imports (`subtitles.py`, `hooks.py`, `ffmpeg_utils.py`, `gpu_decode.py`,
`hook_placement.py`, `layout_ranges.py`, `transcribe_backends.py`, `frame_sampler.py`), `fonts/`, `models/`,
`v2/`, `LICENSE` and `NOTICE`.

## 4. Models and costs

| Job | Pick | Cost |
|---|---|---|
| Speech to text | YouTube captions when present; faster-whisper `small.en` on CPU; Parakeet TDT 0.6B v3 on a GPU | free |
| Ranking tournament | `qwen3:4b` (Ollama), thinking off | free |
| Hooks | `qwen3:8b` or `gemma4:e4b` | free |
| Vision (sound-off check) | `qwen3-vl:4b`, fallback `gemma4:e4b` | free |
| Paid tie-breaks, only under the cap | `gemini-3.5-flash-lite` | about $0.001 per contact sheet, about $0.004 per 75 s window, about $0.03 per source for the top 8 windows |
| v2 scorer | set `V2_SCORER_MODEL=gemini-3.5-flash-lite` instead of Hydrogen | about $0.03 per source instead of about $0.27 |

A $10 cap covers roughly 300 sources of Flash-Lite scoring. The cap is all-time, so it can't be exceeded by accident.

## 5. The money path

1. Pick campaigns where your lane is open: few clippers, a clear brief, a fair per-clip cap.
2. Run ClipEngine: post SPRINT clips first, then DEEP CUTs.
3. Add a 5-10 s voice take to the best 2-3 clips; aim for originality 70+.
4. Post per-account cuts on the schedule `clipengine plan` writes; submit proof before the submit-by time.
5. Log results (`clipengine posted`, stats pull); the ledger's median views feed the next plan.

## 6. Planned next

1. **Campaign sniper**: a watchlist of campaign pages and creator uploads that starts a run as soon as a new source
   appears (first-mover advantage on sprint moments).
2. **Live mode**: clip a stream while it is still live, from chat spikes and the rolling transcript.
3. **Bandit on lanes and takes**: let the Thompson bandit learn the sprint/deep split and which take style earns most.
4. **Official-API posting**, opt-in and per account, with the disclosure tag set automatically.
5. **v2 spend guard**: route v2's Gemini calls through `clipengine/llm.py` and default it to Flash-Lite.

## 7. Try it

```bash
git checkout v3-standout
pip install -r requirements-clipengine.txt
ollama pull qwen3:4b && ollama pull qwen3:8b && ollama pull qwen3-vl:4b
bin/clipengine run "<campaign source>" --brief briefs/<campaign>.yaml -n 6
bin/clipengine-ui                                      # review, record a take
bin/clipengine originality out/<run>
bin/clipengine plan out/<run> --accounts main:tiktok,main:youtube,alt:tiktok
```

### Needs checking on your machine

- The Gemini call shape (the `mediaResolution` field) with a real key and a small cap.
- Ollama `think: false` with qwen3, and qwen3-vl on real footage.
- MediaPipe reframing (not installed in the build box) and microphone recording in your browser.
