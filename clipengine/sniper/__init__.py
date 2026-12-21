"""Campaign sniper: watch the places a clipping campaign drops new source videos, and start ClipEngine on each new
video as soon as it shows up. See docs/SNIPER.md.

Modules
* `fetch`   polite HTTP: honest user agent, robots.txt, conditional GET, a gap per host, back-off, blocked hosts.
* `sources` what a source URL is (YouTube channel or playlist, RSS/Atom feed, Google Drive folder, Google Doc,
            public page) and how to read new videos and campaign rules out of it.
* `store`   SQLite state under ~/.clipengine/sniper (campaigns, sources, seen videos, rule snapshots, runs, events).
* `watch`   one tick: poll the sources that are due, record new videos and rule changes, queue and start runs.
* `mock`    a built-in campaign that drops a new video when you ask (demo + tests). Nothing real is touched.
* `api`     the /sniper page's routes in the local app; `cli` the `clipengine sniper ...` commands.
"""
