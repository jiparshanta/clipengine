# Smarter mix

ClipEngine learns which **clip length**, **lane** (sprint or deep cut) and **voice-take style** earn the most for you,
per account and per campaign, and leans each new run toward them while still trying the others now and then.

It is the "bandit on lanes and takes" idea from `docs/PLAN_V3.md`. The older A/B bandit (`bandit.py`, `--variants`)
still tests hook style, captions and the intro card one pair at a time; the mix works on every normal run.

## What it learns from

Everything comes from the results ledger (`work/learning.db`). A clip counts once it has views or a payout:

| Where the result comes from | What it records |
|---|---|
| `bin/clipengine run` | every clip, its length, its lane (sprint / deep) and, with `--account`, the account it is for |
| `bin/clipengine take` / the review page's "Your take" | the take version as its own clip, with its take style |
| `bin/clipengine accounts` | each account's own cut, tagged with that account |
| Posting hub | which account each file went out on (the full path, so an account's cut is credited, not the original) |
| `ledger post --account`, `ledger stat`, `ledger import --csv` (an `account` column works), `pull` | posts and stats |

## How it decides what earned

* **Money first.** Inside one campaign on one platform, when most clips have a payout, each clip is scored by where
  its payout ranks (0 = worst, 1 = best; every $0 clip under the floor ties at the bottom). Without payouts, views
  rank instead.
* **Clean comparisons.** A clip and its take version (same moment, same platform) are compared directly: the one
  that earned more wins the take style.
* **Partial pooling.** An account or campaign starts from what all your clips say (worth 6 clips of evidence) and
  its own results move it from there. One viral clip does not flip an account; 20 consistent ones do.
* **Views vs usual** is the typical views of an option against your typical views on that campaign and platform,
  so x1.30 means about 30 % more.

## What it changes

Nothing until **8 clips have results**. Then:

* **Lengths.** Each clip slot draws short (30 s or less), mid (30 to 50 s) or long (over 50 s) from what has earned
  most. A slot that draws a shorter length trims the pick at a sentence end, never under the brief's minimum. Clips
  are never stretched. The run log and `scores.json` (`mix`) say what was chosen.
* **Sprint / deep split.** The number of crowded "sprint" moments in the portfolio follows what lanes have earned
  (at most 60 % of the clips).
* **Take style.** `clipengine take` defaults to `--mode auto`, which picks the style that has earned most (pre until
  it knows). The review page preselects it.
* **Post plan.** `clipengine plan` scales each clip's expected views by how its length and lane do on each account
  (the Fit column), so a short clip goes to the account where short clips earn.

Turn it off for one run with `--no-mix`, everywhere with `CLIPENGINE_MIX=0`. Use `--account NAME` on `run` and
`take` to use what it learned for that account.

## See it

* UI: **Learning** tab, "Smarter mix" panel, with an account and campaign filter.
* CLI: `bin/clipengine mix show [--account main] [--campaign X]`.
* Dry run on a fake world (separate demo ledgers, nothing real touched): `bin/clipengine mix demo`.
  Sample output: `samples/mix-demo.txt`. On 9 seeds of that world the mix earned 2 to 18 % more than a fixed mix
  over 12 rounds, and always found that the TikTok account wanted short clips.

Stdlib only (no new dependency); nothing here posts, signs in or calls a model.
