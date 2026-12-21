# Posting hub: publishing clips to many accounts

ClipEngine can post finished clips to Instagram (Reels), Facebook Pages (Reels), TikTok and YouTube (Shorts),
for as many accounts as you connect, on a schedule, at a calm pace. Everything goes through each platform's
**official publishing API**, with a sign-in the account owner grants on the platform's own page.

Open it from the app: `bin/clipengine-ui`, then **Posting hub** (or go to `http://127.0.0.1:8765/hub`).

## Why not a farm of emulated phones?

The idea was to run many virtual Android phones, log each one into a different Instagram / TikTok / Facebook /
YouTube account, and post from the apps so the accounts don't get linked or flagged.

Running an Android emulator is easy. Using a fleet of them to run accounts is a different matter:

* **Every platform forbids it.** Instagram's terms: "You can't attempt to create accounts or access or collect
  information in unauthorized ways. This includes creating accounts or collecting information in an automated way
  without our express permission." TikTok's Community Guidelines count accounts "operated (1) in bulk, (2) through
  unauthorized automation" as spam. YouTube's spam policy covers "coordinated networks of channels" and "technical
  manipulation ... designed to bypass abuse detection".
* **Its whole purpose is to hide that accounts belong together**, which is exactly the behaviour these rules target.
  Platforms look at device signals, emulator traits, IP addresses and posting patterns. When one account in a
  linked set is caught, the rest usually go with it, and campaign payouts on those accounts are lost.
* **It's fragile.** App updates, new device checks and captchas break UI automation every few weeks.

So ClipEngine doesn't drive apps, spoof devices or store passwords. The official APIs already cover what a clipping
agency needs: many accounts (yours and your clients'), scheduling, captions and hashtags per account, and posting
from one place. Each account's link to ClipEngine is visible to its owner and can be revoked from the platform.

## What each platform's API allows

| | Instagram (Reels) | Facebook Page (Reels) | TikTok | YouTube (Shorts) |
|---|---|---|---|---|
| Account type | Professional (Business or Creator) linked to a Facebook Page | A Page you manage | Any account that signs in | Any channel |
| API | Instagram Graph API content publishing | Pages Reels Publishing API | Content Posting API (Direct Post or upload to inbox) | YouTube Data API v3 `videos.insert` |
| Platform limit | 50 published posts per account per rolling 24 h (`content_publishing_limit`; one Meta page says 100) | 30 Reels per Page per rolling 24 h | about 15 posts per creator per day, shared by all apps; 6 requests a minute per token | 100 uploads a day per Google project (default quota) |
| Hub ceiling / default | 10 / 3 a day | 10 / 3 a day | 6 / 3 a day | 10 / 3 a day per channel, 90 a day per project |
| Before going live | App Review for `instagram_content_publish` (Advanced Access) and Business Verification to post for accounts that aren't on your app | App Review for `pages_manage_posts` (Advanced Access) for Pages you don't own through the app | App review; **until TikTok audits the app, Direct Posts are private (SELF_ONLY) and at most 5 accounts can post per 24 h** | OAuth consent screen verification; Google has historically kept uploads from unaudited projects private, so test with one upload first |
| Video | 9:16 MP4, 3 s - 15 min | 9:16, 3-90 s, 24-60 fps, H.264/H.265, AAC | MP4/MOV/WebM, up to the creator's max length | Vertical and 3 min or less shows as a Short |

The hub stays well under every platform limit on purpose: the ceilings above can't be raised from the app.

**Your own accounts work right away.** All three developer consoles let an app run in a test/development mode for
accounts that have a role on the app (Meta admins, developers and testers; TikTok sandbox users; Google test users).
That covers your own accounts and a few clients' without any review. You need app review only to connect accounts
that aren't added to the app.

**TikTok tip:** until your TikTok app passes the audit, use **draft mode** (the default). The video lands in the
creator's TikTok inbox and they tap the notification to post it from the app, with any sound, effects and
visibility they like. Direct Post works without the audit too, but only as "Only me".

## Setting up (once per platform)

The redirect URIs below assume the app runs on port 8765 (the default). The hub shows the exact one to copy.

### Meta (Instagram + Facebook Pages)
1. Make sure each Instagram account is a professional account (Business or Creator) linked to a Facebook Page.
2. At <https://developers.facebook.com/apps/> create an app (type Business) and add **Facebook Login for Business**.
3. Request these permissions: `pages_show_list`, `pages_read_engagement`, `pages_manage_posts`, `instagram_basic`,
   `instagram_content_publish`, `business_management`.
4. Add `http://localhost:8765/hub/callback/meta/` as a valid OAuth redirect URI.
5. Copy the App ID and App secret into the hub, press **Connect account** and sign in with Facebook. Every Page you
   pick, and the Instagram account linked to it, shows up as an account.
6. To post for people who aren't admins, developers or testers on your app: complete Business Verification and
   App Review for Advanced Access to the permissions above.

### TikTok
1. At <https://developers.tiktok.com/apps/> create an app with **Login Kit** and the **Content Posting API**
   (turn on Direct Post if you want it). Platform: Desktop.
2. Scopes: `user.info.basic`, `video.upload`, `video.publish`.
3. Redirect URI: `http://localhost:8765/hub/callback/tiktok/` (TikTok's desktop flow accepts localhost with a
   port; you can also register `http://localhost:*/hub/callback/tiktok/`).
4. Copy the Client key and Client secret into the hub and press **Connect account**.
5. For public Direct Posts, apply for the Content Posting API audit; the hub already shows the posting screen
   TikTok's guidelines ask for (creator name, privacy with no default, comment/duet/stitch, commercial content
   disclosure and the Music Usage Confirmation).

### Google (YouTube)
1. In <https://console.cloud.google.com/> create a project and enable **YouTube Data API v3**.
2. Set up the OAuth consent screen (External). While it is in Testing, add the Google accounts that own your
   channels as test users. Google expires Testing refresh tokens after 7 days, so publish the consent screen (and
   verify it) for a lasting connection.
3. Create an **OAuth client ID** of type **Desktop app** and copy its ID and secret into the hub.
4. Press **Connect account**; for a Brand Account channel, pick that channel on Google's screen.
5. In the channel's settings in the hub, answer **Made for kids?** (YouTube requires the owner to declare it).

If a sign-in tab doesn't come back to ClipEngine, copy the address it ended on into **The sign-in page didn't come
back here?** in the hub.

## Using it

1. **Try it first:** press **Add demo accounts**. They post to a built-in copy of the four APIs (nothing leaves
   your computer) so you can see the whole flow: schedule, post, status, links.
2. **Dry run** is on for everything at first, and every newly connected account starts in dry run too. A dry run
   sends the post through the same code against the mock APIs and lists each API call it would make. Turn it off
   per account once a dry run looks right.
3. **Settings per account:** brand, posts a day, hours between posts, caption template, title template, hashtags,
   YouTube visibility and made-for-kids, TikTok draft or direct, Instagram "also show in feed".
   Caption fields: `{caption}` `{title}` `{hashtags}` `{campaign}` `{brand}` `{account}`. Campaign hashtags from
   the brief are added in front of the account's own.
4. **Schedule:** pick a run, a clip and a version (the video editor's exports are versions), tick accounts, pick
   *next free time*, *now* or a time. Or import a run's `post_plan.json` from `clipengine plan`.
5. **Queue:** shows each post's status (queued, posting, posted, in TikTok inbox, dry run passed, failed, needs a
   choice), the link once it's live, the error if it failed, and the API calls made (tokens hidden). Due posts go
   out while the app is open; or run `clipengine hub worker` in a terminal.

### Rules the hub keeps for you
* At most *posts a day* per account in any rolling 24 hours, at least *hours between* apart, at the usual posting
  times (09:30, 12:00, 17:30, 20:30, 22:00) unless you pick one.
* **One file, one brand.** A brand can cross-post its own file to its own Instagram, Facebook, TikTok and YouTube.
  A second brand needs its own cut (`clipengine accounts RUN CLIP --accounts main,alt`), because the same file on
  unrelated accounts is what platforms treat as reposting and spam. The same file is never posted twice on one account.
* Clips that fail the campaign's compliance check, aren't vertical, or are too long for the platform aren't queued.
* If the file changes after it was queued, the post stops so you can check it.
* Retries: network errors and platform hiccups are retried after 5, 20 and 60 minutes; a platform's daily limit
  waits 6 hours; an expired sign-in asks you to reconnect.

### Command line
```bash
clipengine hub demo                                  # add demo accounts
clipengine hub accounts                              # list accounts and their ids
clipengine hub schedule out/RUN clip_01 --accounts main:instagram,main:youtube --when auto
clipengine hub queue
clipengine hub worker                                # post due jobs until Ctrl+C
clipengine hub dry-run off                           # real posts (accounts in dry run stay in dry run)
clipengine hub mock --port 8799                      # the mock APIs as a local server, for testing
```

## Where things are kept
`~/.clipengine/hub/` (or `CLIPENGINE_HUB_DIR`): `hub.json` (accounts and settings), `secrets.json` (app secrets
and account tokens, encrypted with `hub.key` when the `cryptography` package is installed; otherwise plain JSON
with file mode 0600 and a warning in the hub), `queue.db` (the queue). None of it is in the repo.
The local app only answers on 127.0.0.1/localhost, refuses requests from other websites, and never sends tokens to
the page.

## Not done yet
* Instagram carousels and Stories, Facebook Stories, TikTok photo posts, YouTube thumbnails and playlists.
* Pulling views back from the APIs into the learning ledger automatically (`stats_pull.py` still takes CSVs).
* Webhooks (TikTok status, Meta) instead of polling.
* Testing against the real APIs: the code follows the published docs and is tested against a mock of them; the
  first real post on each platform should be a private or test post.

## Sources (checked December 2026)
* Instagram content publishing: <https://developers.facebook.com/docs/instagram-platform/content-publishing/>
* Instagram publishing limit: <https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/content_publishing_limit>
* Facebook Reels publishing: <https://developers.facebook.com/docs/video-api/guides/reels-publishing>
* TikTok Content Posting API: <https://developers.tiktok.com/docs/en/content-posting-api-get-started>,
  Direct Post reference: <https://developers.tiktok.com/docs/en/content-posting-api-reference-direct-post>,
  upload to inbox: <https://developers.tiktok.com/docs/en/content-posting-api-get-started-upload-content>,
  media transfer: <https://developers.tiktok.com/docs/en/content-posting-api-media-transfer-guide>,
  sharing guidelines: <https://developers.tiktok.com/doc/content-sharing-guidelines>,
  desktop login: <https://developers.tiktok.com/docs/en/login-kit-desktop>
* YouTube `videos.insert`: <https://developers.google.com/youtube/v3/docs/videos/insert>,
  quota: <https://developers.google.com/youtube/v3/determine_quota_cost>
* Instagram Terms of Use: <https://help.instagram.com/581066165581870>
* TikTok Integrity and Authenticity guidelines: <https://www.tiktok.com/community-guidelines/en/integrity-authenticity/>
* YouTube spam policy: <https://support.google.com/youtube/answer/2801973>
