# Campaign sniper

Clipping budgets are first come, first served, and the first day or two after a new source video goes up is when a
clip has the fewest rivals. The sniper watches the places a campaign drops new source videos and starts
`clipengine run` on each new one as soon as it shows up, so your clips are rendered while other clippers are still
noticing the upload.

Open it at **/sniper** in `bin/clipengine-ui` (the "Campaign sniper" tab), or use `clipengine sniper ...`.

## Where campaigns put new source videos

| Where | How the sniper reads it | Needs |
|---|---|---|
| YouTube channel or playlist (`/@handle`, `/channel/UC…`, `?list=…`) | YouTube Data API v3 (`playlistItems`, then `videos` for length and live state) | Google API key |
| Link-shared Google Drive folder (+2 levels of subfolders) | Drive API v3 `files.list`; Google Docs in it are read as rules | Google API key |
| Link-shared Google Doc (the campaign's rules / "Available content") | Drive API v3 export as text; video links in it are queued, folder and channel links become suggestions | Google API key |
| RSS / Atom feed | plain HTTP, through robots.txt, with ETag / If-Modified-Since | nothing |
| Public web page | plain HTTP, through robots.txt; its text is tracked as rules and video links on it are queued | nothing |

What the sniper never does:

* **Whop, TikTok, Instagram, Facebook, X, Discord**: refused. Whop's terms forbid automated access and it has no API
  for clippers (its Ad Campaigns API is for paid ads, with the owner's key). A Whop Content Rewards campaign puts its
  footage and guidelines in a Doc or Drive link in "Available content", and owners edit that doc later instead of the
  campaign, so add that link instead.
* **YouTube's RSS feed**: YouTube's robots.txt disallows `/feeds/videos.xml`, so YouTube is read through its official
  API only.
* No logins, no cookies, nothing behind a sign-in (a page that bounces to a login page stops the source), no
  private or local addresses, no detection evasion: every request says it is ClipEngine and links to this repo.

## Manners

* robots.txt is read once a day per site (RFC 9309: missing allows, a server error blocks for now).
* At least 15 minutes between checks of a page or feed, 10 of a Doc, 5 of a YouTube channel or Drive folder; the
  defaults are 30 / 30 / 10 / 10 minutes, with ±10% spread. 20 s between two requests to the same website, 1 s to
  Google's APIs.
* Conditional GET everywhere it is offered; an unchanged feed or channel costs one cheap request.
* 429 / 503 honour Retry-After; other errors back off (2×, 4×, … up to a day); 401/403/404 and robots refusals stop the
  source until you press "Check now".
* YouTube quota: at most 3,000 of the free 10,000 daily units (`CLIPENGINE_YT_DAILY_UNITS`). A channel checked every
  10 minutes uses about 150 a day.

## What happens to a new video

1. The first check of a source is a baseline: what is already there is noted, and only the newest video younger than
   "ignore videos older than" is clipped (`backfill`, 1 by default, counted for the whole campaign).
2. A video seen before by any source of the campaign is ignored (a Doc linking the episode the channel posted is one
   video).
3. Filters: older than the age limit, title include / skip patterns, shorter or longer than limits → kept as
   "skipped" with the reason (press "Retry" to clip it anyway).
4. A YouTube video that is still live or only scheduled waits until it has ended.
5. Otherwise a run is queued: started right away (auto) or "needs your OK" (ask).
6. If the campaign's rules changed and you haven't looked yet, new runs are held. The page shows the change as a
   diff; "I've looked" releases them. Rules sources are checked first in each round, so a rule change and the
   video it came with are seen together.

Runs go one at a time with your campaign's brief, clip count, caption look and options. They wait while a run you
started from the main page is going (and the main page refuses a run while the sniper is clipping). Drive videos are
downloaded through the Drive API into `work/sniper/downloads` first. The page shows how long after upload each video
was found and how long after that its clips were ready, and links to the review page.

Paid model calls inside a run go through `clipengine/llm.py` as always, so `CLIPENGINE_BUDGET_USD` still caps them
(nothing is paid when no cap is set). The sniper itself makes no paid calls.

## Google API key (free)

1. In the Google Cloud console create a project, then enable **YouTube Data API v3** and **Google Drive API**.
2. Credentials → Create credentials → API key. Restrict it to those two APIs.
3. Paste it on the /sniper page, or `clipengine sniper key AIza…`, or set `CLIPENGINE_GOOGLE_API_KEY`.

The key is stored in `~/.clipengine/sniper/google_api_key` (mode 0600), never sent to the page, and masked in logs.
An API key only reads things shared with "anyone with the link"; private folders stay private.

## Command line

```bash
clipengine sniper add "Founder pod" --brief briefs/founder-podcast-b2b.yaml \
    --source https://www.youtube.com/@creator --source https://docs.google.com/document/d/<id>/edit
clipengine sniper source "Founder pod" https://drive.google.com/drive/folders/<id> --every 10
clipengine sniper list            # sources, status, next check
clipengine sniper check           # check everything now (and start the next run in the foreground)
clipengine sniper watch           # keep checking (if the browser app isn't open)
clipengine sniper runs            # what was found and what happened
clipengine sniper ack "Founder pod"   # show a rule change and release the runs it held
clipengine sniper approve|skip|retry|cancel <run id>
clipengine sniper demo && clipengine sniper drop && clipengine sniper check   # the pretend campaign
```

State lives in `~/.clipengine/sniper/sniper.db` (`CLIPENGINE_SNIPER_DIR`). `CLIPENGINE_SNIPER_WORKER=0` stops the
background checker inside the app.

## Demo

"Try the demo campaign" adds a pretend podcast with a YouTube channel, a rules Doc and a Drive folder, all answered
offline by `clipengine/sniper/mock.py`. "Drop a new demo video" uploads a new episode (and every second time edits the
rules). Demo runs never download or clip anything: they show the command they would start.
