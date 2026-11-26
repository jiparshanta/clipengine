# Compliance report: TEST long-VOD run (IShowSpeed-style rules)

- CPM $1.0/1k, payout from 10,000 views, cap $500/clip
- Brief: `/workspace/clipengine/briefs/test-long-vod-kai.yaml`

| # | Clip | Score | Result | Fails | Warns |
|---|---|---|---|---|---|
| 1 | clip_01.mp4 | 0.8388 | PASS | 0 | 1 |
| 2 | clip_02.mp4 | 0.7148 | PASS | 0 | 0 |
| 3 | clip_03.mp4 | 0.6894 | PASS | 0 | 0 |
| 4 | clip_04.mp4 | 0.5738 | PASS | 0 | 0 |
| 5 | clip_05.mp4 | 0.5634 | PASS | 0 | 0 |
| 6 | clip_06.mp4 | 0.5547 | PASS | 0 | 1 |

## #1 clip_01.mp4: PASS
Hook: Kai and Ciao level 21

- **PASS** Length 15-60s: 40.2s
- **PASS** Aspect 9:16: 1080x1920
- **PASS** Height >= 1920px: 1920px
- **PASS** Frame rate >= 30: 30.00 fps
- **PASS** Loudness -18..-8 LUFS: -17.3 LUFS
- **PASS** Burned-in captions from the first 2s: 34 caption events, first at 0.12s
- **PASS** Hook text on screen in first 3s: "Kai and Ciao level 21" (5 words, 0-40.16s)
- **PASS** Face or action in first 1.5s: face in 100% of frames, motion 28.5, cut=False
- **PASS** No banned words (audio, hook, caption): none found
- **PASS** No banned topics: gambling, drugs: none found
- **WARN** Profanity: fuck
- **PASS** Caption tags: @expedia: ok
- **PASS** Caption hashtags: #expedia #kaicenat: ok
- **PASS** FTC disclosure (#ad or #sponsored or #expediapartner, plus platform paid-partnership toggle): #ad
- **PASS** Footage inside allowed range(s): 2:00:00-5:00:00: clip covers source 15116.5-15156.7s
- **PASS** Edit not reused in another campaign: no match in local ledger
- **MANUAL** Post only on: tiktok, instagram, youtube: views on other platforms are not paid; X/Twitter NOT counted
- **MANUAL** Submit within 30 min of publishing: run `clipengine posted clip_01.mp4 --run <dir>` right after publishing to log the deadline
- **MANUAL** Submit this post to one campaign only
- **MANUAL** Your TikTok/IG/YT account is linked and verified on Content Rewards before posting
- **MANUAL** Platform paid-partnership / branded-content toggle switched ON
- **MANUAL** Account audience: check the campaign's geo rule (many briefs want >=50% US viewers)
- **MANUAL** Keep analytics proof (screenshot of views + audience country) for payout review
- **MANUAL** Do not co-post as a Collab; post from your own account only

## #2 clip_02.mp4: PASS
Hook: Kai's team one-tapping them

- **PASS** Length 15-60s: 21.7s
- **PASS** Aspect 9:16: 1080x1920
- **PASS** Height >= 1920px: 1920px
- **PASS** Frame rate >= 30: 30.00 fps
- **PASS** Loudness -18..-8 LUFS: -14.4 LUFS
- **PASS** Burned-in captions from the first 2s: 48 caption events, first at 0.12s
- **PASS** Hook text on screen in first 3s: "Kai's team one-tapping them" (4 words, 0-21.66s)
- **PASS** Face or action in first 1.5s: face in 100% of frames, motion 10.3, cut=False
- **PASS** No banned words (audio, hook, caption): none found
- **PASS** No banned topics: gambling, drugs: none found
- **PASS** Profanity: none found
- **PASS** Caption tags: @expedia: ok
- **PASS** Caption hashtags: #expedia #kaicenat: ok
- **PASS** FTC disclosure (#ad or #sponsored or #expediapartner, plus platform paid-partnership toggle): #ad
- **PASS** Footage inside allowed range(s): 2:00:00-5:00:00: clip covers source 14276.1-14297.8s
- **PASS** Edit not reused in another campaign: no match in local ledger
- **MANUAL** Post only on: tiktok, instagram, youtube: views on other platforms are not paid; X/Twitter NOT counted
- **MANUAL** Submit within 30 min of publishing: run `clipengine posted clip_02.mp4 --run <dir>` right after publishing to log the deadline
- **MANUAL** Submit this post to one campaign only
- **MANUAL** Your TikTok/IG/YT account is linked and verified on Content Rewards before posting
- **MANUAL** Platform paid-partnership / branded-content toggle switched ON
- **MANUAL** Account audience: check the campaign's geo rule (many briefs want >=50% US viewers)
- **MANUAL** Keep analytics proof (screenshot of views + audience country) for payout review
- **MANUAL** Do not co-post as a Collab; post from your own account only

## #3 clip_03.mp4: PASS
Hook: Kai clears his inventory

- **PASS** Length 15-60s: 55.9s
- **PASS** Aspect 9:16: 1080x1920
- **PASS** Height >= 1920px: 1920px
- **PASS** Frame rate >= 30: 30.00 fps
- **PASS** Loudness -18..-8 LUFS: -13.4 LUFS
- **PASS** Burned-in captions from the first 2s: 23 caption events, first at 0.12s
- **PASS** Hook text on screen in first 3s: "Kai clears his inventory" (4 words, 0-55.87s)
- **PASS** Face or action in first 1.5s: face in 100% of frames, motion 15.8, cut=True
- **PASS** No banned words (audio, hook, caption): none found
- **PASS** No banned topics: gambling, drugs: none found
- **PASS** Profanity: none found
- **PASS** Caption tags: @expedia: ok
- **PASS** Caption hashtags: #expedia #kaicenat: ok
- **PASS** FTC disclosure (#ad or #sponsored or #expediapartner, plus platform paid-partnership toggle): #ad
- **PASS** Footage inside allowed range(s): 2:00:00-5:00:00: clip covers source 17667.1-17723.0s
- **PASS** Edit not reused in another campaign: no match in local ledger
- **MANUAL** Post only on: tiktok, instagram, youtube: views on other platforms are not paid; X/Twitter NOT counted
- **MANUAL** Submit within 30 min of publishing: run `clipengine posted clip_03.mp4 --run <dir>` right after publishing to log the deadline
- **MANUAL** Submit this post to one campaign only
- **MANUAL** Your TikTok/IG/YT account is linked and verified on Content Rewards before posting
- **MANUAL** Platform paid-partnership / branded-content toggle switched ON
- **MANUAL** Account audience: check the campaign's geo rule (many briefs want >=50% US viewers)
- **MANUAL** Keep analytics proof (screenshot of views + audience country) for payout review
- **MANUAL** Do not co-post as a Collab; post from your own account only

## #4 clip_04.mp4: PASS
Hook: Kai mentions Fire or Battlefield

- **PASS** Length 15-60s: 23.4s
- **PASS** Aspect 9:16: 1080x1920
- **PASS** Height >= 1920px: 1920px
- **PASS** Frame rate >= 30: 30.00 fps
- **PASS** Loudness -18..-8 LUFS: -14.6 LUFS
- **PASS** Burned-in captions from the first 2s: 21 caption events, first at 0.12s
- **PASS** Hook text on screen in first 3s: "Kai mentions Fire or Battlefield" (5 words, 0-23.39s)
- **PASS** Face or action in first 1.5s: face in 100% of frames, motion 29.2, cut=True
- **PASS** No banned words (audio, hook, caption): none found
- **PASS** No banned topics: gambling, drugs: none found
- **PASS** Profanity: none found
- **PASS** Caption tags: @expedia: ok
- **PASS** Caption hashtags: #expedia #kaicenat: ok
- **PASS** FTC disclosure (#ad or #sponsored or #expediapartner, plus platform paid-partnership toggle): #ad
- **PASS** Footage inside allowed range(s): 2:00:00-5:00:00: clip covers source 14297.6-14321.0s
- **PASS** Edit not reused in another campaign: no match in local ledger
- **MANUAL** Post only on: tiktok, instagram, youtube: views on other platforms are not paid; X/Twitter NOT counted
- **MANUAL** Submit within 30 min of publishing: run `clipengine posted clip_04.mp4 --run <dir>` right after publishing to log the deadline
- **MANUAL** Submit this post to one campaign only
- **MANUAL** Your TikTok/IG/YT account is linked and verified on Content Rewards before posting
- **MANUAL** Platform paid-partnership / branded-content toggle switched ON
- **MANUAL** Account audience: check the campaign's geo rule (many briefs want >=50% US viewers)
- **MANUAL** Keep analytics proof (screenshot of views + audience country) for payout review
- **MANUAL** Do not co-post as a Collab; post from your own account only

## #5 clip_05.mp4: PASS
Hook: Kai bets on four

- **PASS** Length 15-60s: 20.7s
- **PASS** Aspect 9:16: 1080x1920
- **PASS** Height >= 1920px: 1920px
- **PASS** Frame rate >= 30: 30.00 fps
- **PASS** Loudness -18..-8 LUFS: -13.8 LUFS
- **PASS** Burned-in captions from the first 2s: 32 caption events, first at 0.12s
- **PASS** Hook text on screen in first 3s: "Kai bets on four" (4 words, 0-20.73s)
- **PASS** Face or action in first 1.5s: face in 100% of frames, motion 1.6, cut=False
- **PASS** No banned words (audio, hook, caption): none found
- **PASS** No banned topics: gambling, drugs: none found
- **PASS** Profanity: none found
- **PASS** Caption tags: @expedia: ok
- **PASS** Caption hashtags: #expedia #kaicenat: ok
- **PASS** FTC disclosure (#ad or #sponsored or #expediapartner, plus platform paid-partnership toggle): #ad
- **PASS** Footage inside allowed range(s): 2:00:00-5:00:00: clip covers source 17870.8-17891.5s
- **PASS** Edit not reused in another campaign: no match in local ledger
- **MANUAL** Post only on: tiktok, instagram, youtube: views on other platforms are not paid; X/Twitter NOT counted
- **MANUAL** Submit within 30 min of publishing: run `clipengine posted clip_05.mp4 --run <dir>` right after publishing to log the deadline
- **MANUAL** Submit this post to one campaign only
- **MANUAL** Your TikTok/IG/YT account is linked and verified on Content Rewards before posting
- **MANUAL** Platform paid-partnership / branded-content toggle switched ON
- **MANUAL** Account audience: check the campaign's geo rule (many briefs want >=50% US viewers)
- **MANUAL** Keep analytics proof (screenshot of views + audience country) for payout review
- **MANUAL** Do not co-post as a Collab; post from your own account only

## #6 clip_06.mp4: PASS
Hook: Kai likes the emote

- **PASS** Length 15-60s: 39.3s
- **PASS** Aspect 9:16: 1080x1920
- **PASS** Height >= 1920px: 1920px
- **PASS** Frame rate >= 30: 30.00 fps
- **PASS** Loudness -18..-8 LUFS: -17.9 LUFS
- **PASS** Burned-in captions from the first 2s: 28 caption events, first at 0.12s
- **PASS** Hook text on screen in first 3s: "Kai likes the emote" (4 words, 0-39.28s)
- **PASS** Face or action in first 1.5s: face in 100% of frames, motion 4.7, cut=False
- **PASS** No banned words (audio, hook, caption): none found
- **PASS** No banned topics: gambling, drugs: none found
- **WARN** Profanity: shit
- **PASS** Caption tags: @expedia: ok
- **PASS** Caption hashtags: #expedia #kaicenat: ok
- **PASS** FTC disclosure (#ad or #sponsored or #expediapartner, plus platform paid-partnership toggle): #ad
- **PASS** Footage inside allowed range(s): 2:00:00-5:00:00: clip covers source 17750.1-17789.4s
- **PASS** Edit not reused in another campaign: no match in local ledger
- **MANUAL** Post only on: tiktok, instagram, youtube: views on other platforms are not paid; X/Twitter NOT counted
- **MANUAL** Submit within 30 min of publishing: run `clipengine posted clip_06.mp4 --run <dir>` right after publishing to log the deadline
- **MANUAL** Submit this post to one campaign only
- **MANUAL** Your TikTok/IG/YT account is linked and verified on Content Rewards before posting
- **MANUAL** Platform paid-partnership / branded-content toggle switched ON
- **MANUAL** Account audience: check the campaign's geo rule (many briefs want >=50% US viewers)
- **MANUAL** Keep analytics proof (screenshot of views + audience country) for payout review
- **MANUAL** Do not co-post as a Collab; post from your own account only

Content Rewards: posts older than 30 min can't be submitted, rejected posts can't be resubmitted, and too many rejected submissions pause your account. Fix every FAIL before posting.
