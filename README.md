# danbo — local Danbooru index

A local unlimited-tag Danbooru search: every query runs against your own SQLite
archive, so there is no tag cap, no page cap, no query timeout and no account
tier. Rebuilt from a fresh schema after the original project's code was lost.

## What it is

- **`danbooru.db`** — SQLite archive of post metadata + FTS5 tag index
- **`crawl.py`** — resumable id-band crawler against the public API
- **`search.py`** — query parser + rank-first search + CDN URL derivation
- **`tags.py`** — autocomplete dictionary builder (API list + local recount)
- **`app.py`** — the web UI/API, stdlib only, no external dependencies
- **`start.sh`** — start / stop / status

## Run it

```bash
cd /srv/hermes-workspace/danbo

./start.sh status      # what's running, how big the archive is, token state
./start.sh app         # start just the web UI
./start.sh restart     # bounce the UI
./start.sh crawl       # start/resume the crawler in the background
```

The UI listens on `127.0.0.1:8790` and **requires the token** from `.env`:

```
http://127.0.0.1:8790/?k=<DANBO_TOKEN>
```

`/healthz` is deliberately unauthenticated so a watchdog can probe it without
the token. Everything else (UI, `/api/*`, `/img`) is gated.

## Search syntax

| Input | Meaning |
|---|---|
| `1girl blue_eyes` | AND (space) |
| `1girl -solo` | exclude |
| `rating:s` | rating filter (`g s q e`), `rating:!e` to exclude |
| `score:>500` | score comparison |
| `artist:foo` | category-restricted tag |
| `order:new` / `favorites` dropdown | sort |

Sort defaults to **top scored**. (The earlier build shipped defaulting to
newest, which made every tag search look wrong to the owner — do not regress it.)

## Design decisions, and why

These come from the failures recorded in the original build, kept here so they
are not rediscovered:

**Rank-first search, not sort-all.** Letting SQLite sort every match took
17–36s on a common tag and 1579ms for `1girl` at 137k posts. Instead we walk the
score index in order, test FTS membership per row, and stop at the limit:
**1579ms → 3ms**, identical results. A cheap existence pre-check keeps an
*absent* tag from walking the whole index (that was 4559ms → 0ms).
`search.py` reports which strategy ran, and the UI shows it, so a silent
regression is visible.

**Store the tag string once.** An early schema with three separate URL columns
projected 52 GB. This one stores `tags` once and derives every CDN URL from
`md5` + `ext` at query time: ~1.6 KB/post measured, ~20 GB projected for the
full archive, against 64 GB free.

**External-content FTS5.** A contentless FTS table cannot delete without the
original text, which breaks `INSERT OR REPLACE`. Sync triggers against
`posts.tags` handle insert/update/delete correctly.

**FTS5 negation is infix** — `<expr> NOT <term>`. `AND NOT` is a syntax error.

**Coverage bands.** Progress is committed after every batch, and a band is only
marked complete at the bottom of its window. A partial band is re-done on the
next run instead of being recorded as finished, so holes cannot be silent. The
crawler logs `bands complete` for exactly this reason.

**Setsid, never bare nohup.** `nohup cmd &` survives SIGHUP but dies on SIGTERM
to the process group — which is what an agent or cron shell sends on exit. That
killed the original post-crawl pipeline silently with an empty log.

**Port-based process checks.** `pgrep -f <script>` self-matches when the
invoking command line contains the pattern, which made the old `status` lie and
killed two shells.

**Pinned interpreter.** Bare `python3` resolves differently for cron vs an
interactive shell; the original app once died with `ModuleNotFoundError` for
weeks because of it.

**Autocomplete tier quotas.** Ranking exact > prefix > substring in one
`ORDER BY` lets 40 small prefix matches crowd out the intended tag — typing
`miku` hid `hatsune_miku` behind `mikuri_*`. Each tier gets a reserved share of
the result budget.

**Category is an integer, not a string.** The tags API returns
`category: 4`, not `"character"`. A dict keyed by strings silently collapsed
every tag to general and made `artist:`/`character:` autocomplete return
nothing. `cat_of()` normalises both forms.

**Offset paging never reaches the popular head.** The tag list is ordered by
tag *id*, so page 1–1000 (the 1M cap) is mostly obscure tags: `1girl`,
`solo` and `hatsune_miku` were absent from all 1,000,000 rows. `enrich()`
therefore does two extra passes — a bulk `search[name_comma]=` lookup for every
tag in the archive, plus three pages of `search[order]=count` for the global
head. Without this, autocomplete ranks real tags below junk.

**Global counts rank, local counts describe.** `post_count` is the API's
global count and drives autocomplete ordering; `local_count` is how many posts
of that tag are in this archive. Storing only one of them conflated "popular on
Danbooru" with "popular in my partial crawl", which buried `hatsune_miku`.

**Stats off the request path.** Recomputing counts per request caused a 14s
page load. They refresh in a background thread every 5 minutes.

**Rank-first applies to every indexed sort, not just score.** Date, favourites
and id sorts all went through `TEMP B-TREE FOR ORDER BY`, sorting every match:
14–16s each. Walking the index that already provides the order fixed all of
them (date 15481ms → 12ms, id 14625ms → 12ms). `INDEXED_ORDERS` lists them.

**Favourites needs its own index.** `fav` hit 124s because there was no index on
`posts.favs` at all — "walk the favs index" silently became a full scan plus
sort. `idx_posts_favs(favs DESC, id DESC)` took 17s to build and made it 14ms.

**Random samples the FTS index, never the id range.** `ORDER BY RANDOM()` over a
full match set cost 22s. An id-range window is also wrong here: the archive is
sparse and clustered, so windows landed in crawled-out gaps and returned 0 rows.
Anchor the band on a real post id, pull rowids straight from `posts_fts` (~1ms),
then fetch by PK and re-shuffle to undo the PK ordering. Cost: ~1ms.

**The viewer stage must not flex-collapse.** `.vstage` was `flex:1; min-height:0`
inside the scrolling column, so it resolved to **0×0** — images loaded fine
(254×360 natural, `complete:true`) but had no box to render into. That was the
"images don't display on mobile" report. Use `flex:0 0 auto; min-height:38vh`
with `max-height:56vh` on the media.

**Video needs `206`, not `200`.** The proxy buffered the whole file and answered
200 with the full 11 MB body, ignoring `Range`. Mobile Safari/Chrome will not
start or seek a `<video>` without partial responses: pass `Range` through to the
CDN and forward `Accept-Ranges`/`Content-Range`/`206`. The element also needs
`playsinline`, `muted`, `preload="metadata"`, and a poster.

**A tile must open its OWN list.** `openView(id, ctx)` filtered `posts` by
`_ctx`, so clicking a related thumbnail replaced the array while `renderView()`
re-rendered the same index — the click silently did nothing. Keep a per-context
list map (`viewPosts`/`recPosts`) and open from that.

**Danbooru tags its own broken sources.** `bad_id` (453k posts here) and
`bad_link` (35k) mark sources that are invalid — usually a dead domain that was
re-registered. Never make those clickable even if the host looks legitimate.

**Never auto-link a post's `source`.** Danbooru's source field is the *artist's
original page*, frequently 15+ years old. Measured on this archive: **82% are
plain http**, and the top hosts are dead Japanese services (`geocities.jp`,
`nifty.com`, `fc2.com`, `biwa.ne.jp`, `freett.com`) whose domains were
re-registered by squatters and now redirect to spam, scams and malware. The UI
therefore shows the hostname as plain grey text and only renders a link when the
host is on `SAFE_SOURCE_HOSTS` (pixiv, x/twitter, bsky, deviantart, yande.re,
…). Never turn this into a blanket `href` again — that is what made the owner's
tap open a spam site.

**The Danbooru post link is `danbooru.donmai.us`.** Not `danbooru.com` — that
domain is not the site.

**Images must go through /img.** The UI once built `p.thumb + "?k=token"`, but
`p.thumb` is already a complete CDN URL, so it became `...jpg&k=...` and the CDN
answered 404 for every thumbnail. Always `'/img?u=' + encodeURIComponent(url) + K`.

## Media cache, history, favourite preservation

The archive stores **metadata only**; every thumb/sample/original is fetched live
from `cdn.donmai.us`. When a post is deleted upstream those URLs 404 and the
media is gone. Three things close that gap (`mediacache.py`, `cache.sql`):

**Cache on view.** Anything opened is copied to `media/<kind>/<xx>/<yy>/<md5>.<ext>`.
First view serves from the CDN and copies in a background thread; later views
serve from disk. Never blocks a response. Verified by requesting a deliberately
dead CDN URL for a cached post and getting back the stored bytes, hash-identical.

**Viewing history.** `view_history` records first/last seen and a view count;
surfaced in the bottom-nav History tab, newest first.

**Favourite preservation.** Favouriting immediately stores the **original**
(highest quality) plus a JSON payload snapshot in `preserved_favorites`. If the
CDN later 404s/410s that post, `_proxy` serves our copy instead — a deleted
favourite keeps displaying. Responses carry `X-Danbo-Cache: hit` so this is
observable rather than assumed.

**Eviction is FIFO, not LRU** (owner's choice): oldest-cached first, capped at
`DANBO_CACHE_CAP` (default 8 GB). `POST /api/cache/evict?dry=1` previews it.
**Preserved favourites are exempt** — never evict the copy that favouriting
exists to guarantee.

**Never fabricate media.** A dead URL for a post we have nothing cached for
returns 404. Only a preserved favourite may fall back to a local copy.

## Known limits

- **The tag dictionary caps at 1,000,000 from the API.** Danbooru returns HTTP
  410 past `page=1000` and id-cursor paging does not work on tags (ids are
  sparse). `tags.py from-posts` therefore merges a full recount from the local
  archive; it reports how many archive tags were missing from the API list
  (currently 0). The gap is only for tags with zero posts in this archive.
- **Popularity ranking is global, not per-tag.** `suggest()` orders by
  `post_count`, which comes from the dictionary, not from this archive's own
  counts.
- **No boot persistence yet.** See below.

## Persistence — current state

`start.sh` keeps the app and crawler alive while the meeting runs, and the
crawler is resumable across restarts. But **automatic start on boot is not
installed**, because the `hermes` account cannot create it:

- no `sudo` (the "no new privileges" flag is set)
- crontab is not writable (`/var/spool/cron/crontabs` is root-owned, no entry)
- no systemd user session (`systemctl --user` → "Failed to connect to bus")

To make it survive a reboot, one of these is needed from an admin:

```bash
# as root — a systemd unit is the cleanest
cat >/etc/systemd/system/danbo.service <<'EOF'
[Unit]
Description=danbo local Danbooru index
After=network-online.target

[Service]
Type=simple
User=hermes
WorkingDirectory=/srv/hermes-workspace/danbo
EnvironmentFile=/srv/hermes-workspace/danbo/.env
ExecStart=/usr/bin/python3 -u /srv/hermes-workspace/danbo/app.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload && systemctl enable --now danbo
```

Or, without systemd, root can add the boot hook to cron:

```bash
echo '@reboot hermes /srv/hermes-workspace/danbo/start.sh start >> /srv/hermes-workspace/danbo/logs/cron.log 2>&1' \
  >> /etc/cron.d/danbo
```

Until then: after a reboot, run `./start.sh start` by hand.
