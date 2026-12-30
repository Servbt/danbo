#!/usr/bin/env python3
"""danbo web UI — stdlib only, no external deps.

Feature set rebuilt from the owner's previous UI:
  * sort by upload date / id / score / favourites, ascending and descending
  * post viewer: click any image -> large view, prev/next, thumbnail filmstrip,
    clickable tags that run a search, keyboard + swipe paging
  * personal favourites in SQLite, shared across phone and desktop
  * top-scored default (the old build shipped newest, which looked wrong)
  * images go through /img so the ?k= token actually gates them
"""
import gzip, hashlib, json, os, random, re, shutil, sqlite3, subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request, zipfile, zlib
import random as RND
from collections import OrderedDict
import select
import socket
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import HTTPException
from contextlib import closing
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import search as S
import pixiv as PIX
import pixivfeed as PXF
import rule34 as R34
import r34tagcache as TC
import recommend as R
import mediacache as MC
import favorite_store as FS
import recovery
import crawl

DB = os.environ.get("DANBO_DB", os.path.join(HERE, "danbooru.db"))
TOKEN = os.environ.get("DANBO_TOKEN", "")
PORT = int(os.environ.get("DANBO_PORT", "8790"))
UA = "danbo-local-index/1.0"

_local = threading.local()
AUDIT_DB = Path.home() / ".local/state/danbo-source-audit/results.db"

CATNAME = {0: "general", 1: "artist", 3: "copyright", 4: "character", 5: "meta"}


def danbooru_suggest(word):
    """Use Danbooru's ranking and canonical values for the local post search."""
    category, separator, term = word.partition(":")
    if not separator:
        category, term = "", word
    elif category not in CATNAME.values():
        # Local search operators have their own syntax.
        return []
    if not term:
        return []
    query = urllib.parse.urlencode({
        "search[query]": term, "search[type]": "tag_query", "limit": 20,
    })
    request = urllib.request.Request(
        "https://danbooru.donmai.us/autocomplete.json?" + query,
        headers={"User-Agent": UA})
    with urllib.request.urlopen(request, timeout=4) as response:
        items = json.load(response)
    if not isinstance(items, list):
        raise ValueError("Unexpected Danbooru autocomplete response")
    suggestions = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("value"), str):
            raise ValueError("Invalid Danbooru autocomplete entry")
        kind = CATNAME.get(item.get("category"))
        if not kind or (category and kind != category):
            continue
        suggestions.append({"name": item["value"], "cat": kind,
                            "count": item.get("post_count", 0), "alias": item.get("antecedent")})
    return suggestions


def db():
    c = getattr(_local, "c", None)
    if c is None:
        c = sqlite3.connect(DB, timeout=30, isolation_level=None)
        try:
            c.execute("PRAGMA temp_store=MEMORY")
        except BaseException:
            c.close()
            raise
        _local.c = c
    return c


def close_db():
    """Release the request's connection before an HTTP keep-alive wait."""
    audit = getattr(_local, "audit", None)
    if audit is not None:
        del _local.audit
        audit.close()
    c = getattr(_local, "c", None)
    if c is not None:
        del _local.c
        try:
            if c.in_transaction:
                c.rollback()
        finally:
            c.close()


STATS = {"posts": 0, "tags": 0, "size": 0, "favs": 0, "at": 0}


def read_stats():
    with closing(sqlite3.connect(DB, timeout=30)) as c:
        vals = dict(
            posts=c.execute("SELECT count(*) FROM posts").fetchone()[0],
            tags=c.execute("SELECT count(*) FROM tags").fetchone()[0],
            size=os.path.getsize(DB), at=time.time())
        try:
            vals["favs"] = c.execute("SELECT count(*) FROM favorites").fetchone()[0]
        except Exception:
            vals["favs"] = 0
        return vals


def refresh_stats():
    while True:
        try:
            STATS.update(read_stats())
        except Exception:
            pass
        time.sleep(120)      # background: never recomputed on the request path


def fav_ids(con):
    try:
        return {r[0] for r in con.execute("SELECT post_id FROM favorites")}
    except Exception:
        return set()


def follow_set(con):
    """Followed identities as 'category:name' strings, for quick membership tests."""
    try:
        rows = con.execute("SELECT kind, name FROM follows").fetchall()
        return {f"{k}:{n}" for k, n in rows}
    except Exception:
        return set()


def tag_cats(con, tags):
    """name -> category for a list of tags, as human-readable names."""
    if not tags:
        return {}
    try:
        rows = con.execute(
            f"SELECT name, category FROM tags WHERE name IN ({','.join('?' * len(tags))})",
            tags).fetchall()
        return {n: CATNAME.get(c, "general") for n, c in rows}
    except Exception:
        return {}


def source_host(src):
    """Hostname of a post's source, or '' for text-only sources."""
    if not src:
        return ""
    try:
        u = urllib.parse.urlparse(src if "://" in src else "http://" + src)
        return (u.hostname or "").lower()
    except Exception:
        return ""


# Sources on Danbooru are the ARTIST'S ORIGINAL page, often 15+ years old.
# Measured on this archive: 82% are plain http, and the top hosts are dead
# Japanese services (geocities.jp, nifty.com, fc2.com) whose domains have since
# been re-registered by squatters and now redirect to spam/malware. So a source
# is never auto-linked: the UI shows the hostname as plain text, and only known
# image hosts become clickable.
SAFE_SOURCE_HOSTS = (
    "pixiv.net", "pximg.net", "twitter.com", "x.com", "deviantart.com",
    "artstation.com", "tumblr.com", "patreon.com", "fanbox.cc", "nicovideo.jp",
    "seiga.nicovideo.jp", "yande.re", "safebooru.org", "gelbooru.com",
    "danbooru.donmai.us", "sakugabooru.com", "booru.org", "medibang.com",
    "skeb.jp", "misskey.io", "mastodon.social", "bsky.app", "lofter.com",
    "weibo.com", "bilibili.com", "pinterest.com", "newgrounds.com",
)


def nijie_page(src):
    """Link only to a specific work. Leave age confirmation to the site."""
    match = re.fullmatch(r"https?://(?:www\.)?nijie\.info/view\.php\?id=([1-9][0-9]{0,15})",
                         (src or "").strip())
    return "https://nijie.info/view.php?id=" + match[1] if match else ""


def source_safe(src, tags=None):
    """True only when the host is allowlisted AND Danbooru hasn't flagged it.

    Danbooru tags broken sources explicitly: `bad_id` (453k posts here) and
    `bad_link` (35k) mean the source is invalid, often because the domain died
    and was re-registered. Treating those as openable is how a stale 2005 URL
    turns into a squatting/spam redirect.
    """
    if tags:
        bad = {"bad_id", "bad_link", "bad_source", "bad_twitter_link", "bad_pixiv_link"}
        if bad.intersection(tags):
            return False
    h = source_host(src)
    if nijie_page(src) or crawl.public_page(src) or crawl.public_preview(src, cached_only=True):
        return True
    return bool(h) and any(h == d or h.endswith("." + d) for d in SAFE_SOURCE_HOSTS)


PIXIV_IMG = re.compile(
    r"^https?://i\.pximg\.net/(?:img-original|img-master|c/\d+x\d+[^/]*)/(?:img/)?"
    r"(?:[^/]+/)*?(\d+)_p(\d+)(?:_[a-z0-9]+)?\.[a-z0-9]+$", re.I)


def pixiv_artwork_url(src):
    """Artwork page for a Pixiv CDN image URL, or '' if it is not one.

    i.pximg.net is Pixiv's image host; a link to it is a raw file behind a
    hotlink check, not something a person wants to open. The artwork id and page
    are in the filename (333821_p0.gif -> /artworks/333821), so map it back.
    """
    src = (src or "").strip()
    ref = crawl.attachment_ref(src)
    if ref and ref[0] == "Pixiv":
        return "https://www.pixiv.net/artworks/" + ref[1] + (f"#{ref[2]}" if ref[2] else "")
    direct = crawl.direct_image(src)
    m = PIXIV_IMG.match(direct[1] if direct else src)
    if not m:
        return ""
    art, page = m.group(1), int(m.group(2))
    if page <= 0:
        return f"https://www.pixiv.net/artworks/{art}"
    return f"https://www.pixiv.net/artworks/{art}#{page}"


_pages = OrderedDict()
_totals = OrderedDict()
_ranked = OrderedDict()              # (query, sort...) -> (time, ranking), see S.search
_RANKED_SECONDS = 600                # long enough to scroll through one search
_TOTAL_SECONDS = 900                 # counting 1girl takes a second, and barely changes
_grid_lock = threading.Lock()
_jobs = set()
_waiting = OrderedDict()
_grid_ready = threading.Condition(_grid_lock)
_active_sites = {}
_workers = ThreadPoolExecutor(max_workers=6, thread_name_prefix="grid")
_viewer_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="viewer")
_source_slots = threading.BoundedSemaphore(3)
_source_locks = [threading.Lock() for _ in range(1024)]


def ranked_rows(con, query, sort, page, per, anim, reusable):
    """One page of a search, from the ranking an earlier page already made."""
    key, off = (DB, query, sort, per, anim), page*per
    # The first page is always looked up again, so a new search shows new posts.
    # The pages after it continue that same ranking, without repeats or gaps.
    if page and reusable:
        with _grid_lock:
            at, known = _ranked.get(key, (0, None))
        if known and time.monotonic()-at < _RANKED_SECONDS:
            first = off-known["start"]
            if first >= 0 and (known["ended"] or first+per <= len(known["ids"])):
                return S.rows_for(con, known["ids"][first:first+per]), "compact"
    ahead = {}
    rows, _, strategy = S.search(con, query, sort=sort, page=page, limit=per, anim=anim, ahead=ahead,
                                 posts=STATS.get("posts"))
    if ahead and reusable:
        with _grid_lock:
            _ranked[key] = (time.monotonic(), ahead)
            _ranked.move_to_end(key)
            while len(_ranked)>64:
                _ranked.popitem(last=False)
    return rows, strategy


def search_page(con, query, sort, page, per, anim, preview=None, before_count=None):
    key = (DB, query, sort, page, per, anim)
    reusable = sort != "random" and "order:random" not in query
    if reusable:
        with _grid_lock:
            hit = _pages.get(key)
            if hit and time.monotonic()-hit[0] < 45:
                _pages.move_to_end(key)
                return hit[1]
    rows, strategy = ranked_rows(con, query, sort, page, per, anim, reusable)
    if preview and rows:
        preview(rows[:12])
    total, capped = None, False
    if query.strip() or anim:
        count_key = (DB, query, anim)
        with _grid_lock:
            previous = _totals.get(count_key)
        if previous and time.monotonic()-previous[0]<_TOTAL_SECONDS:
            total, capped = previous[1:]
        else:
            if before_count:
                before_count(rows, strategy)
            try:
                total, capped = S.count(con, query, anim=anim)
            except sqlite3.Error as e:
                if getattr(e,"sqlite_errorcode",None) == sqlite3.SQLITE_INTERRUPT:
                    raise
            else:
                if strategy=="compact":
                    with _grid_lock:
                        _totals[count_key] = (time.monotonic(), total, capped)
                        while len(_totals)>128:
                            _totals.popitem(last=False)
    result = (rows, strategy, total, capped)
    if reusable and strategy in ("compact", "index-scan"):
        with _grid_lock:
            _pages[key] = (time.monotonic(), result)
            while len(_pages)>96:
                _pages.popitem(last=False)
    return result


def pixiv_zip(source):
    return (source.startswith("https://i.pximg.net/") and
            urllib.parse.urlsplit(source).path.endswith(".zip"))


def animation_zip(pid, source, work):
    """Share one Pixiv download between a thumbnail and playback."""
    saved = FS.local(str(pid), "original")
    if saved and saved[1] == "application/zip":
        return saved[0]
    if not pixiv_zip(source):
        raise ValueError("unsupported animation source")
    stem = hashlib.sha256(source.encode()).hexdigest()[:32]
    key = "ugoira-zip-" + stem
    with _source_locks[pid % len(_source_locks)]:
        cached = MC.local_path(key, "ugoira")
        if cached:
            return cached
        path = os.path.join(work, "ugoira.zip")
        req = urllib.request.Request(source, headers={"User-Agent": UA, "Referer": "https://www.pixiv.net/"})
        with _source_slots, urllib.request.build_opener(crawl._NoRedirect()).open(req, timeout=30) as r:
            with open(path, "wb") as f:
                shutil.copyfileobj(r, f)
        if not zipfile.is_zipfile(path):
            raise ValueError("invalid animation archive")
        if os.path.getsize(path) <= min(MC.MAX_ORIGINAL, MC.CACHE_CAP):
            try:
                with open(path, "rb") as f:
                    MC.store(key, "ugoira", stem, "zip", f.read(), "application/zip")
            except (OSError, sqlite3.Error):
                pass
        return path


def source_file(pid, kind, url, fetch):
    """Resolve only the archived post's own media, never a caller-supplied source."""
    if kind not in ("original", "thumb720", "thumb"):
        return None
    row = db().execute("SELECT md5,ext,source FROM posts WHERE id=?", (pid,)).fetchone()
    if not row:
        return None
    digest, ext, source = row
    if (not digest or ext == "zip" or ext not in FS.TYPES
            or url != S.urls(digest, ext, 0, 0)["thumb360" if kind == "thumb" else kind]):
        return None
    with _source_locks[pid % len(_source_locks)]:
        path = MC.local_path(pid, "original")
        if not path and fetch and source:
            with _source_slots:
                if not S.recover_md5_lazy(db(), pid, source, cache=MC.store, expected=digest):
                    return None
            path = MC.local_path(pid, "original")
        if not path or os.path.basename(path) != f"{digest}.{ext}":
            return None
        if kind == "original":
            return path, FS.TYPES[ext]
        return local_thumbnail(pid, path, digest)


def saved_thumbnail(uid, path):
    """Build a missing archive preview without changing the permanent files."""
    stem = hashlib.sha256(("preview:" + str(path)).encode()).hexdigest()[:32]
    with _source_locks[int(uid.removeprefix("r34")) % len(_source_locks)]:
        return local_thumbnail(uid, path, stem)


def local_thumbnail(pid, path, digest):
    """Use the local original even when there is no source link or saved preview.
    The caller holds the per-post lock so a grid and filmstrip share one encode.
    """
    ext = os.path.splitext(path)[1][1:].lower()
    if ext not in FS.TYPES or ext == "zip":
        return None
    preview = MC.local_path(pid, "thumb720")
    if not preview:
        try:
            with _source_slots:
                result = subprocess.run(
                    [FFMPEG, "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                     "-threads", "1", "-i", path, "-frames:v", "1",
                     "-vf", "scale=720:720:force_original_aspect_ratio=decrease",
                     "-threads", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=12, check=True)
            if MC.store(pid, "thumb720", digest, "jpg", result.stdout, "image/jpeg"):
                preview = MC.local_path(pid, "thumb720")
        except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError):
            pass
    if preview:
        return preview, "image/webp" if preview.endswith(".webp") else "image/jpeg"
    if FS.TYPES[ext].startswith("image/") and os.path.isfile(path) and os.path.getsize(path) <= 2 * 1024 * 1024:
        return path, FS.TYPES[ext]
    return None


def source_rendition(source, ext, w, h, size=None, *, cached_only=True):
    """Keep display-only renditions and public covers separate from originals."""
    copy = crawl.source_copy(source, ext, w, h, cached_only=cached_only, size=size)
    if copy:
        return {"public_preview": True, "source_copy": copy[0], "original": "source-copy",
                "sample": "", "thumb360": "source-copy", "thumb720": "source-copy"}
    if ext in ("png", "jpg", "jpeg", "webp", "gif") and crawl.public_preview(source, cached_only=cached_only):
        return {"public_preview": True, "original": "public-preview", "sample": "",
                "thumb360": "public-preview", "thumb720": "public-preview"}
    media = crawl.x_display(source or "", ext, w, h, cached_only=cached_only)
    if not media:
        return {}
    url, poster = media
    return {"x_source": url, "original": "x-source", "sample": "",
            "thumb360": "x-source" if poster else "", "thumb720": "x-source" if poster else ""}


def audit_result(pid, source, ext, w, h, size):
    """One read-only connection per HTTP request. Never wait on the worker."""
    try:
        if not hasattr(_local, "audit"):
            _local.audit = sqlite3.connect(AUDIT_DB.as_uri()+"?mode=ro", uri=True, timeout=0)
        row = _local.audit.execute(
            "SELECT status,checked_at,source_key,url,poster FROM results LEFT JOIN routes USING(id) "
            "WHERE id=? AND checked_at IS NOT NULL", (pid,)).fetchone()
    except sqlite3.Error:
        return None
    if not row:
        return None
    status, checked, key, url, poster = row
    ttl = {"available": 7*86400, "preview_only": 86400, "missing": 86400,
           "temporary": 900, "blocked": 900}.get(status, 0)
    if not ttl or not 0 <= time.time()-checked < ttl:
        return None
    if key is not None and key != crawl.audit_key(source, ext, w, h, size):
        return None
    if key is None and status not in ("available", "preview_only"):
        return None
    for link in (url, poster):
        if not link:
            continue
        try:
            parts = urllib.parse.urlsplit(link)
            if parts.scheme != "https" or parts.netloc not in crawl._MEDIA_HOSTS:
                return None
        except ValueError:
            return None
    # The first run recorded only status. Rebuild direct file URLs from the
    # current catalog without an API call, using the same rules as the probe.
    if (not url and status == "available" and not crawl.direct_image(source)
            and source.startswith(crawl._MEDIA_PREFIXES)):
        url = next(crawl._source_urls(source, crawl._format(ext)), None)
    return status, url, poster


def audit_rendition(pid, source, ext, w, h, size):
    result = audit_result(pid, source, ext, w, h, size)
    if not result:
        return None
    status, url, poster = result
    if status in ("missing", "temporary", "blocked"):
        return {"audit_status": status}
    preview = status == "preview_only"
    if not url:
        # Direct files and results collected before the worker saved routes.
        direct = source_rendition(source, ext, w, h, size)
        if direct:
            return dict(direct, audit_status=status)
        if not preview and crawl._X_STATUS.match(source):
            return dict(audit_status=status, x_source=f"/img?u=x-source&id={pid}&c=original",
                        original="x-source", thumb360="x-source", thumb720="x-source")
        if not preview and (crawl.attachment_ref(source) or ".fanbox.cc/" in source):
            return dict(audit_status=status, public_preview=True, source_copy=source_host(source),
                        original="source-copy", thumb360="source-copy", thumb720="source-copy")
        if crawl.public_page(source):
            return dict(audit_status=status, public_preview=True, original="public-preview",
                        thumb360="public-preview", thumb720="public-preview")
        return None
    thumb = "audit" if poster or preview or ext not in ("mp4","webm") else ""
    if not thumb and ".fanbox.cc/" in source:
        thumb = "public-preview"
    data = dict(audit_status=status, original="audit", thumb360=thumb, thumb720=thumb)
    if crawl._X_STATUS.match(source) and not preview:
        return dict(data, x_source=url)
    data["public_preview"] = True
    if not preview:
        ref = crawl.attachment_ref(source)
        data["source_copy"] = ref[0] if ref else source_host(source)
    return data


def _check_source(viewer=False):
    with _grid_ready:
        while True:
            for pid, (source, site, urgent) in _waiting.items():
                if urgent == viewer and (viewer or _active_sites.get(site, 0) < 4):
                    break
            else:
                if not any(entry[2] == viewer for entry in _waiting.values()):
                    return  # A viewer promoted an already queued grid check.
                _grid_ready.wait()
                continue
            del _waiting[pid]
            _active_sites[site] = _active_sites.get(site, 0) + 1
            break
    try:
        with _source_locks[pid % len(_source_locks)]:
            recovered = S.recover_md5_lazy(db(), pid, source, cache=MC.store)
        if recovered:
            with _grid_lock:
                _pages.clear()
    finally:
        close_db()
        with _grid_ready:
            _jobs.discard(pid)
            _active_sites[site] -= 1
            if not _active_sites[site]:
                del _active_sites[site]
            _grid_ready.notify_all()


def enqueue_source(pid, source, priority=False):
    with _grid_ready:
        if pid in _jobs:
            if not priority or pid not in _waiting or _waiting[pid][2]:
                return True
        elif len(_jobs) >= (132 if priority else 128):
            return False
        host = source_host(source)
        site = host.rsplit(".", 2)[-2:] if host else []
        site = ".".join(site)
        if site in ("pixiv.net", "pximg.net"):
            site = "pixiv"
        elif site in ("twitter.com", "x.com", "fxtwitter.com", "vxtwitter.com"):
            site = "x"
        _jobs.add(pid)
        _waiting[pid] = (source, site, priority)
        if priority:
            _waiting.move_to_end(pid, last=False)
        _grid_ready.notify_all()
    pool = _viewer_worker if priority else _workers
    pool.submit(lambda: _check_source(priority))
    return True


def post_payload(con, r, favs, big=False, follows=None, light=False, priority=False, retry=False):
    """One post's full payload, including per-tag categories and all URLs."""
    md5 = r[2]
    saved = not md5 and FS.local(str(r[0]), "original")
    checking = False
    source = (r[10] or "").strip()
    ugoira = r[3] == "zip" and pixiv_zip(source)
    ur = S.urls(md5, r[3], r[5], r[6]) or {}
    needs_source = not saved and not md5 and not ugoira
    unsupported = needs_source and not crawl.supported_source(source)
    if needs_source and not unsupported:
        # Another post from this tweet can have a matching original. Try that
        # exact attachment first even if the status metadata is already cached.
        if not retry:
            ur = audit_rendition(r[0], source, r[3], r[5], r[6], r[4]) or {}
        if not ur and not retry and S.source_failed(r[0], r[10]):
            ur = source_rendition(source, r[3], r[5], r[6], r[4])
        if not ur:
            if retry:
                S._MD5_RETRY.pop((r[0], r[10], None), None)
            checking = enqueue_source(r[0], r[10], priority)
    marked = S.is_md5_restored(con, r[0])
    restored = recovery.badge(con, r[0], md5, r[3], r[4], r[5], r[6], marked, r[0] in favs)
    if saved:
        # UGOIRA-SAVED-SAMPLE: a saved zip only has a playable clip if a
        # .play.webm was actually produced. Claiming "saved.webm" regardless made
        # the player request a file that does not exist and report the video as
        # unavailable.
        sample = "saved"
        if r[3] == "zip":
            sample = "saved.webm" if FS.local(str(r[0]), "sample") else "saved"
        ur = {"original": "saved", "thumb720": "saved", "thumb360": "saved",
              "sample": sample}
    if ugoira and (not ur or ur.get("sample") == "saved"):
        ur.update(thumb720="source", thumb360="source", sample="source.webm")
    tags = [] if light else (r[11] or "").split()
    cats = tag_cats(con, tags)
    fset = follows if follows is not None else set()
    return {
        "id": r[0], "created_at": r[1], "score": r[8], "rating": r[7] or "g",
        "favs": r[9], "w": r[5], "h": r[6], "size": r[4], "ext": r[3],
        "source": r[10] or "", "tags": tags,
        "source_host": source_host(r[10] or ""),
        **({"unsupported_source": True} if unsupported and source else {}),
        "source_safe": source_safe(r[10] or "", tags),
        # PIXIV-SOURCE-LINK-PAYLOAD: when the source is a bare Pixiv CDN image,
        # give the UI the artwork page instead so the link is worth clicking.
        "source_page": pixiv_artwork_url(source) or nijie_page(source),
        **({"x_source": ur["x_source"]} if "x_source" in ur else {}),
        **({"audit_status": ur["audit_status"]} if "audit_status" in ur else {}),
        **({"public_source": True} if crawl.public_page(source) or crawl.attachment_ref(source)
           or crawl.direct_image(source) or crawl.public_preview(source, cached_only=True) else {}),
        **({"source_copy": ur["source_copy"]} if ur.get("source_copy") else {}),
        **({"public_preview": True} if ur.get("public_preview") else {}),
        "restored": restored, "recovery_candidate": marked, "checking": checking,
        "tagcats": [cats.get(t, "general") for t in tags],
        "thumb": ur.get("thumb720" if big else "thumb360") or ur.get("thumb180") or "",
        **({"thumb360": ur.get("thumb360") or ""} if big else {}),
        "thumb720": ur.get("thumb720") or "",
        "sample": ur.get("sample") or ur.get("thumb720") or "",
        "original": ur.get("original") or "",
        "page": f"https://danbooru.donmai.us/posts/{r[0]}",
        "fav": r[0] in favs,
        "follows": sorted(f"{c}:{t}" for t, c in cats.items() if f"{c}:{t}" in fset),
    }


_PAGE_CACHE = {"mtime": 0, "html": "", "etag": "", "gzip": b""}

# Sites the UI can switch between. "danbo" is the local archive; "rule34" is a
# remote booru. Both speak the same UI contract so the whole app runs unchanged
# against either — the search box, filters, paging and viewer stay the same.
# R34VIDEO-NOCYCLE: rule34video is an outbound link, not an in-app search world.
# UGOIRA-TRANSCODE: ffmpeg turns VP9 ugoira webm into H.264, which iOS can play.
# env -i in start.sh leaves a minimal PATH, so resolve the bundled ffmpeg by
# absolute path first and fall back to PATH lookup.
_FF_CANDIDATES = [
    os.path.expanduser("~/.hermes/tools/ffmpeg-9.0.1-linux-x64/bin/ffmpeg"),
    "/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg",
]
FFMPEG = os.environ.get("DANBO_FFMPEG") or next(
    (c for c in _FF_CANDIDATES if os.path.exists(c)), "ffmpeg")

SRC_SWITCH = {"danbo", "rule34"}


def _coerce_ts(v):
    """Best-effort epoch from a stored date value. 0 when unparseable."""
    if v is None or v == "":
        return 0
    try:
        return int(float(v))
    except (TypeError, ValueError):
        pass
    try:
        import datetime as _dt
        txt = str(v).replace("Z", "+00:00")
        return int(_dt.datetime.fromisoformat(txt).timestamp())
    except Exception:
        return 0


def pick_source(p):
    """Validate ?src=. Anything unknown falls back to the local archive."""
    v = (p.get("src", ["danbo"])[0] or "danbo").strip().lower()
    return v if v in SRC_SWITCH else "danbo"

# ---------------------------------------------------------------------------
# Follow-cover cache
#
# A cover is the newest post carrying a tag. Getting it means an FTS match, and
# for a rare tag that scan can take over a minute (nepopan: 78s measured). It
# used to run inline in /api/follows, so a single rare follow made every page
# load crawl. Covers are decorative: keep them in a small table, serve whatever
# is known immediately, and warm the rest off the request path.
# ---------------------------------------------------------------------------
COVER_QUEUE = set()
COVER_LOCK = threading.Lock()
COVER_WAKE = threading.Event()

def _cover_table():
    con = db()
    if True:
        con.execute(
            "CREATE TABLE IF NOT EXISTS follow_cover("
            " name TEXT PRIMARY KEY, thumb TEXT, updated INTEGER)")

def newest_with_tag(con, name):
    """Newest post carrying a tag, as (md5, ext, w, h), or None.

    The text index is read first, newest match first. Asking it once per post
    instead walked all 12.8M posts for a tag with no matches, and that one read
    kept the write-ahead log from draining until the daily sync was refused.
    """
    return con.execute(
        "SELECT p.md5, p.ext, p.w, p.h FROM posts_fts f CROSS JOIN posts p ON p.id=f.rowid "
        "WHERE posts_fts MATCH ? ORDER BY f.rowid DESC LIMIT 1", (f'"{name}"',)).fetchone()


def _cover_worker():
    """Warm missing covers one at a time, never blocking a request."""
    while True:
        with COVER_LOCK:
            name = None
            if COVER_QUEUE:
                # Cheapest first: a tag with many local posts matches quickly,
                # a rare one costs a long FTS scan. Without this the queue
                # head-of-line blocks on the single slowest follow.
                best = None
                try:
                    con = db()
                    if True:
                        for cand in list(COVER_QUEUE):
                            r = con.execute(
                                "SELECT COALESCE(local_count,0) FROM tags WHERE name=?",
                                (cand,)).fetchone()
                            score = r[0] if r else 0
                            if best is None or score > best[1]:
                                best = (cand, score)
                except Exception:
                    best = None
                name = (best[0] if best else COVER_QUEUE.pop())
                COVER_QUEUE.discard(name)
        if not name:
            COVER_WAKE.wait(30)
            COVER_WAKE.clear()
            continue
        try:
            # FOLLOW-COVER-CONN: a fresh connection per item. The thread-local
            # connection was being closed underneath the worker ("Cannot operate
            # on a closed database"), which silently killed every cover.
            con = sqlite3.connect(DB, timeout=60, isolation_level=None)
            try:
                # FOLLOW-COVER-FAVS: prefer a post the owner actually favourited
                # that carries this tag -- a familiar image identifies the artist
                # better than whatever happened to be uploaded most recently.
                # Favourites are ~1,900 rows, so read them once and match in
                # Python; a LIKE join against the 12M-row posts table took
                # minutes and timed out.
                thumb = ""
                try:
                    # FOLLOW-COVER-FAVS: read the favourite ids first, then fetch
                    # just those posts by primary key. Joining favorites to posts
                    # with a LIKE ran for minutes because SQLite scanned posts
                    # first; this is ~0.5s for the whole set.
                    ids = [r[0] for r in con.execute(
                        "SELECT post_id FROM favorites").fetchall()]
                    favs = []
                    if ids:
                        q = ("SELECT id, md5, ext, w, h, tags FROM posts WHERE id IN ("
                             + ",".join("?" * len(ids)) + ")")
                        for r in con.execute(q, ids):
                            if name in (r[5] or "").split():
                                favs.append(r)
                except Exception:
                    favs = []
                if favs:
                    # Randomised per artist so the strip does not look static,
                    # but stable within a page load.
                    pick = random.choice(favs)
                    thumb = (S.urls(pick[1], pick[2], pick[3], pick[4]) or {}).get("thumb360", "")
                if not thumb:
                    row = newest_with_tag(con, name)
                    if row:
                        thumb = (S.urls(row[0], row[1], row[2], row[3]) or {}).get("thumb360", "")
                con.execute(
                    "INSERT INTO follow_cover(name, thumb, updated) VALUES(?,?,?) "
                    "ON CONFLICT(name) DO UPDATE SET thumb=excluded.thumb, updated=excluded.updated",
                    (name, thumb, int(time.time())))
            finally:
                con.close()
        except Exception as e:
            print(f"cover worker {name!r} failed: {e}", flush=True)

def start_cover_worker():
    _cover_table()
    threading.Thread(target=_cover_worker, name="follow-covers", daemon=True).start()



def page_html():
    """Serve page.html, re-reading when its mtime changes so edits go live on reload."""
    path = os.path.join(HERE, "page.html")
    try:
        m = os.path.getmtime(path)
        if _PAGE_CACHE["mtime"] != m:
            with open(path, "r", encoding="utf-8") as f:
                _PAGE_CACHE["html"] = f.read()
            _PAGE_CACHE["etag"] = hashlib.sha256(_PAGE_CACHE["html"].encode()).hexdigest()[:24]
            _PAGE_CACHE["gzip"] = gzip.compress(_PAGE_CACHE["html"].encode(), 9)
            _PAGE_CACHE["mtime"] = m
        return _PAGE_CACHE["html"]
    except Exception as e:
        return f"<h1>page.html missing</h1><pre>{e}</pre>"


def _fixed(url, path=None):
    """True when the address names the exact bytes, so they can never change.

    The image hosts put the file's hash in its address. `path` is our own copy:
    it only counts when it is that file, not a stand-in for one that is gone.
    """
    m = re.search(r"[0-9a-f]{32,40}", urllib.parse.urlsplit(url or "").path)
    return bool(m) and (path is None or os.path.basename(path).startswith(m[0]))


# Saving a copy waits for the database's write lock and adds up the whole cache.
# On the request thread that held up the next picture on the same connection.
_saver = ThreadPoolExecutor(max_workers=1, thread_name_prefix="save")
_save_lock = threading.Lock()
_save_bytes = 0
_SAVE_LIMIT = 256 * 1024 * 1024      # waiting copies held in memory


def save_later(post_id, kind, stem, ext, data, ctype):
    """Store a fetched file in the browsing cache without anyone waiting for it."""
    global _save_bytes
    with _save_lock:
        if _save_bytes and _save_bytes+len(data) > _SAVE_LIMIT:
            return                   # only a cache: the next view can save it
        _save_bytes += len(data)

    def job():
        global _save_bytes
        try:
            MC.store(post_id, kind, stem, ext, data, ctype)
        except (OSError, sqlite3.Error, ValueError):
            pass
        finally:
            with _save_lock:
                _save_bytes -= len(data)
    _saver.submit(job)


def _media_cache_header(ctype, fixed=False):
    """Cache policy for served media.

    A file whose address is its hash is kept for good (see _fixed).


    UGOIRA-CACHE: a transcoded video is regenerated when the encoder changes, but
    a 24h max-age meant a browser kept the old broken file and never asked again.
    Video gets a short TTL so a fixed transcode actually reaches the client;
    images keep the long one.
    """
    if fixed:
        return "public, max-age=31536000, immutable"
    if (ctype or "").startswith("video/"):
        return "public, max-age=300"
    return "public, max-age=86400"


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Headers and body are separate writes. Without this the system holds a small
    # body back until the headers are acknowledged, up to 40ms per picture.
    disable_nagle_algorithm = True

    def handle_one_request(self):
        try:
            return super().handle_one_request()
        finally:
            close_db()

    def log_message(self, fmt, *a):
        if os.environ.get("DANBO_VERBOSE"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % a))

    def _send(self, code, body, ctype="application/json", extra=None, cache=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if code >= 400:
            self.send_header("Cache-Control", "no-store")
        elif cache:
            self.send_header("Cache-Control", cache)
        elif "json" in ctype:
            self.send_header("Cache-Control", "no-store")
        elif ctype.startswith("text/html"):
            self.send_header("Cache-Control", "no-store")   # UI edits go live on reload
        else:
            self.send_header("Cache-Control", "max-age=3600")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # The client hung up mid-transfer — routine on mobile, especially
                # when a video is paused or the page is closed. Swallowing it keeps
                # a closed tab from spraying tracebacks; it must never take the
                # process down.
                pass

    def _auth(self, p):
        if not TOKEN:
            return True
        if p.get("k", [""])[0] == TOKEN:
            return True
        # TOKEN-COOKIE: a link with ?k= is awkward to keep clicking, and the
        # bare hostname 401s. Accept the token from a cookie too, which the
        # ?k= visit sets, so one click is enough from then on.
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, val = part.strip().partition("=")
            if name == "danbo_k" and val == TOKEN:
                return True
        return False

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        p = urllib.parse.parse_qs(u.query)
        if u.path == "/healthz":
            return self._send(200, b"ok", "text/plain")
        if not self._auth(p):
            return self._send(401, json.dumps({"error": "unauthorized — append ?k=<token>"}))
        if u.path == "/":
            # TOKEN-COOKIE: remember the token from ?k= so later visits to the
            # bare hostname work without the query string.
            extra = {}
            if TOKEN and p.get("k", [""])[0] == TOKEN:
                extra["Set-Cookie"] = (
                    f"danbo_k={TOKEN}; Path=/; Max-Age=31536000; "
                    "Secure; SameSite=Lax")
            html = page_html()
            # PAGE-ETAG: still checked on every visit, so UI edits go live on
            # reload, but an unchanged page is not sent again. Cloudflare drops the
            # tag from pages it compresses or rewrites, hence no-transform, and the
            # compressing is done here.
            cache = "no-cache, no-transform"
            extra["ETag"] = f'W/"{_PAGE_CACHE["etag"]}"'
            extra["Vary"] = "Accept-Encoding"
            seen = self.headers.get("If-None-Match") or ""
            if _PAGE_CACHE["etag"] and _PAGE_CACHE["etag"] in seen:
                self.send_response(304)
                for k, v in {"Cache-Control": cache, **extra}.items():
                    self.send_header(k, v)
                self.end_headers()
                return
            if _PAGE_CACHE["gzip"] and "gzip" in (self.headers.get("Accept-Encoding") or ""):
                html = _PAGE_CACHE["gzip"]
                extra["Content-Encoding"] = "gzip"
            return self._send(200, html, "text/html; charset=utf-8",
                              extra=extra, cache=cache)
        if u.path == "/api/stats":
            return self._send(200, json.dumps(STATS))

        if u.path == "/api/source-audit":
            path = AUDIT_DB
            try:
                with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1)) as audit:
                    audit.row_factory = sqlite3.Row
                    if "id" in p:
                        item = audit.execute("SELECT * FROM results WHERE id=?", (p["id"][0],)).fetchone()
                        return self._send(200 if item else 404, json.dumps(dict(item) if item else {}))
                    progress = dict(audit.execute("SELECT * FROM progress").fetchone())
                    progress["counts"] = dict(audit.execute("SELECT status,count(*) FROM results GROUP BY status"))
                    return self._send(200, json.dumps(progress), cache="no-store")
            except (sqlite3.Error, TypeError):
                return self._send(503, json.dumps({"error": "Audit not ready"}))

        # ---- favourites ----
        if u.path == "/api/grid-updates":
            ids = [int(i) for i in p.get("ids", [""])[0].split(",")[:100]
                   if re.fullmatch("[0-9]{1,16}", i)]
            updates = []
            with _grid_ready:
                if ids and p.get("wait") == ["1"]:
                    _grid_ready.wait_for(lambda: not _jobs.issuperset(ids), timeout=1.5)
                pending = _jobs.intersection(ids)
            con = db()
            for pid in ids:
                if pid in pending:
                    continue  # The hash can be committed just before the original is cached.
                row = con.execute("SELECT md5,ext,w,h,source,size FROM posts WHERE id=?", (pid,)).fetchone()
                if row:
                    urls = S.urls(*row[:4]) or source_rendition(row[4], *row[1:4], row[5])
                    if urls:
                        updates.append(dict(id=pid, **urls))
            return self._send(200, json.dumps(dict(posts=updates, pending=list(pending))))
        if u.path == "/api/recovery/favorites":
            try:
                reports = recovery.review(db())
            except (sqlite3.Error, OSError):
                reports = None
            if reports is None:
                return self._send(503, json.dumps({"error": "Archive unavailable"}))
            return self._send(200, json.dumps({"posts": reports}))
        if u.path == "/api/recovery":
            pid = p.get("id", [""])[0]
            if not re.fullmatch(r"[1-9][0-9]{0,15}", pid):
                return self._send(400, json.dumps({"error": "Invalid post ID"}))
            try:
                report = recovery.describe(db(), int(pid))
            except (sqlite3.Error, OSError):
                return self._send(503, json.dumps({"error": "Recovery check unavailable"}))
            if not report:
                return self._send(404, json.dumps({"error": "Unknown post"}))
            return self._send(200, json.dumps(report))
        if u.path == "/api/favorite-status":
            ids = p.get("ids", [""])[0].split(",")
            return self._send(200, json.dumps(FS.statuses(ids)))
        if u.path == "/api/fav":
            try:
                raw_id = p.get("id", ["0"])[0]
                # Remote ids are prefixed strings (r34..., px...). They are not
                # local post ids, so they get their own table rather than
                # failing int() or colliding with a local row.
                if not raw_id.lstrip("-").isdigit():
                    source = p.get("source", [""])[0] or (
                        "rule34" if raw_id.startswith("r34") else
                        "pixiv" if raw_id.startswith("px") else "remote")
                    on = p.get("on", ["1"])[0] in ("1", "true", "yes")
                    payload = p.get("payload", [""])[0]
                    with closing(sqlite3.connect(DB, timeout=20)) as con:
                        con.execute("""CREATE TABLE IF NOT EXISTS remote_favorites(
                            uid TEXT PRIMARY KEY, source TEXT NOT NULL,
                            created_at INTEGER NOT NULL, payload TEXT)""")
                        if on:
                            con.execute(
                                "INSERT OR REPLACE INTO remote_favorites(uid, source, created_at, payload)"
                                " VALUES (?,?,?,?)",
                                (raw_id, source, int(time.time()), payload))
                        else:
                            con.execute("DELETE FROM remote_favorites WHERE uid=?", (raw_id,))
                        con.commit()
                        n = con.execute("SELECT count(*) FROM remote_favorites").fetchone()[0]
                    return self._send(200, json.dumps({"ok": True, "on": on, "remote": n}))
                pid = int(raw_id)
                on = p.get("on", ["1"])[0] in ("1", "true", "yes")
                with closing(sqlite3.connect(DB, timeout=20)) as con:
                    if on:
                        con.execute("INSERT OR IGNORE INTO favorites(post_id, created_at) VALUES (?,?)",
                                    (pid, int(time.time())))
                    else:
                        con.execute("DELETE FROM favorites WHERE post_id=?", (pid,))
                    con.commit()
                    n = con.execute("SELECT count(*) FROM favorites").fetchone()[0]
                STATS["favs"] = n
                # Preserving a favourite is the durable copy: grab the best
                # quality media now so it survives the post being deleted.
                if on and not FS.INDEX.exists():
                    try:
                        r = db().execute(f"SELECT {S.COLS} FROM posts p WHERE p.id=?",
                                         (pid,)).fetchone()
                        if r:
                            payload = post_payload(db(), r, fav_ids(db()), big=True,
                                                   follows=follow_set(db()))
                            ur = S.urls(r[2], r[3], r[5], r[6]) or {}
                            MC.preserve_favorite(pid, payload, ur)
                    except Exception:
                        pass
                return self._send(200, json.dumps({"ok": True, "id": pid, "fav": on, "total": n}))
            except Exception as e:
                return self._send(200, json.dumps({"ok": False, "error": str(e)}))

        # ---- search / favourites list ----
        # Pixiv is a different source with its own tag space, so it gets its own
        # endpoint rather than being mixed into the booru search results.
        if u.path == "/api/remote-favs":
            try:
                with closing(sqlite3.connect(DB, timeout=20)) as con:
                    con.execute("""CREATE TABLE IF NOT EXISTS remote_favorites(
                        uid TEXT PRIMARY KEY, source TEXT NOT NULL,
                        created_at INTEGER NOT NULL, payload TEXT)""")
                    rows = con.execute(
                        "SELECT uid, source, created_at, payload FROM remote_favorites"
                        " ORDER BY created_at DESC").fetchall()
                return self._send(200, json.dumps({"favs": [
                    {"uid": r[0], "source": r[1], "created_at": r[2],
                     "payload": (json.loads(r[3]) if r[3] else None)}
                    for r in rows]}))
            except Exception as e:
                return self._send(200, json.dumps({"favs": [], "error": str(e)}))

        if u.path == "/api/pixiv-feed":
            # PIXIV-FEED-EP: recent works from configured public artists. Cached
            # server-side because each refresh costs one request per artist plus
            # one per work, so it must never sit on a scroll path.
            try:
                force = p.get("force", ["0"])[0] in ("1", "true")
                try:
                    per = int(p.get("n", ["12"])[0] or 12)
                except ValueError:
                    per = 12
                d = PXF.feed(force=force, per_artist=per)
                return self._send(200, json.dumps(d))
            except Exception as e:
                return self._send(200, json.dumps(
                    {"posts": [], "returned": 0, "error": str(e),
                     "source": "pixiv"}))

        if u.path == "/api/rule34":
            try:
                query = p.get("q", [""])[0].strip()
                if not query:
                    return self._send(200, json.dumps(
                        {"posts": [], "returned": 0, "total": None,
                         "page": 0, "source": "rule34"}))
                page = int(p.get("page", ["0"])[0] or 0)
                limit = max(10, min(int(p.get("n", ["42"])[0] or 42), 100))
                t0 = time.time()
                d = R34.search(query, page=page, limit=limit)
                d["ms"] = round((time.time() - t0) * 1000, 1)
                return self._send(200, json.dumps(d))
            except Exception as e:
                # Surface the real reason (usually a missing/invalid key) rather
                # than an empty grid the user would read as "no results".
                return self._send(200, json.dumps(
                    {"posts": [], "returned": 0, "error": str(e),
                     "source": "rule34"}))

        if u.path == "/api/pixiv":
            try:
                query = p.get("q", [""])[0].strip()
                if not query:
                    return self._send(200, json.dumps(
                        {"posts": [], "returned": 0, "total": 0, "page": 0,
                         "source": "pixiv"}))
                page = int(p.get("page", ["0"])[0] or 0)
                mode = p.get("mode", ["all"])[0] or "all"
                sort = p.get("sort", ["date_desc"])[0] or "date_desc"
                t0 = time.time()
                d = PIX.search(query, page=page, mode=mode, sort=sort)
                d["ms"] = round((time.time() - t0) * 1000, 1)
                return self._send(200, json.dumps(d))
            except Exception as e:
                return self._send(200, json.dumps(
                    {"posts": [], "returned": 0, "error": str(e),
                     "source": "pixiv"}))

        if u.path in ("/api/search", "/api/favs"):
            streaming = False
            # Cloudflare leaves a streamed answer uncompressed, so do it here:
            # a page of results is 66KB as text and 8KB packed.
            packer = (zlib.compressobj(6, zlib.DEFLATED, 31)
                      if "gzip" in (self.headers.get("Accept-Encoding") or "") else None)

            def chunk(data, last=False):
                raw = (json.dumps(data)+"\n").encode()
                if packer:
                    raw = packer.compress(raw) + packer.flush(
                        zlib.Z_FINISH if last else zlib.Z_SYNC_FLUSH)
                self.wfile.write(("%x\r\n" % len(raw)).encode()+raw+b"\r\n")

            def begin():
                nonlocal streaming
                if streaming:
                    return
                self.send_response(200)
                self.send_header("Content-Type","application/x-ndjson")
                self.send_header("Transfer-Encoding","chunked")
                self.send_header("Cache-Control","private, no-store, no-transform")
                if packer:
                    self.send_header("Content-Encoding","gzip")
                self.end_headers()
                streaming = True

            def preview(rows):
                urls = [(r[0], S.urls(r[2],r[3],r[5],r[6])["thumb720"])
                        for r in rows if r[2]]
                if urls:
                    begin()
                    chunk({"previews":urls})

            def finish(data):
                if streaming:
                    chunk(data, last=True)
                    self.wfile.write(b"0\r\n\r\n")
                else:
                    self._send(200,json.dumps(data))
            try:
                query = p.get("q", [""])[0]
                # An explicit `order:` in the query wins over the dropdown, which
                # always sends a value. Without this the typed sort was ignored:
                # `order:new` was parsed but never applied, so results came back
                # in no order at all.
                sort = (p.get("sort", [""])[0] or "").lower()
                page = int(p.get("page", ["0"])[0] or 0)
                try:
                    per = max(10, min(int(p.get("n", ["30"])[0] or 30), 100))
                except ValueError:
                    per = 30
                # Favourites are a local concept with a merged store, so they are
                # served identically whichever world the search is pointed at.
                # Only /api/search is delegated to rule34.
                if pick_source(p) == "rule34" and u.path != "/api/favs":
                    # Same response contract as the local search so the client
                    # cannot tell the two apart, apart from the source field.
                    t0 = time.time()
                    # RANGE-EP: AI exclusion and relative time windows are
                    # rule34-only concepts (its tag vocabulary), so they are
                    # passed through to the adapter rather than the booru path.
                    ex_ai = p.get("noai", ["0"])[0] in ("1", "true")
                    window = (p.get("range", [""])[0] or "").strip().lower()
                    # RATING-REMOTE: the UI speaks Danbooru codes (g/s/q/e);
                    # rule34 wants safe/questionable/explicit.
                    rmap = {"g": "safe", "s": "sensitive", "q": "questionable",
                            "e": "explicit"}
                    rcode = (p.get("rating", [""])[0] or "").strip().lower()
                    if rcode in rmap:
                        query = (query + " rating:" + rmap[rcode]).strip()
                    d = R34.search_range(query, page=page, limit=per, sort=sort,
                                         exclude_ai=ex_ai, window=window)
                    d["ms"] = round((time.time() - t0) * 1000, 1)
                    return self._send(200, json.dumps(d))

                t0 = time.time()
                con = db()
                favs = fav_ids(con)
                light = p.get("light", ["1"])[0] != "0"
                fs = set() if light else follow_set(con)
                shown = False

                def answer(rows, strat, total, capped):
                    payload = []
                    for r in rows:
                        if r and r[0] == "__remote__":
                            pl = dict(r[1])
                            pl["fav"] = True
                            pl["remote"] = True
                            payload.append(pl)
                            continue
                        pl = post_payload(con, r, favs, follows=fs, light=light)
                        if light:
                            pl.pop("tags", None)
                            pl.pop("tagcats", None)
                            pl.pop("source", None)
                            pl.pop("source_host", None)
                            pl.pop("source_safe", None)
                            pl.pop("follows", None)
                        payload.append(pl)
                    return {
                        "posts": payload, "returned": len(payload), "page": page,
                        "total": total, "capped": capped,
                        "ms": (time.time() - t0) * 1000, "strategy": strat,
                        "archive": STATS.get("posts", 0), "stats": STATS}

                def before_count(rows, strat):
                    # POSTS-FIRST: counting a very common tag takes longer than
                    # finding a page of it, so the total follows on its own line.
                    nonlocal shown
                    begin()
                    chunk({**answer(rows, strat, None, False), "counting": True})
                    shown = True
                # ANIM-DEBUG: log the filter params per search request. Without
                # this, a report of "the filter does nothing" cannot be told
                # apart from the browser never sending the param.
                print(f"SEARCH src={pick_source(p)} q={query!r} "
                      f"anim={p.get('anim', ['-'])[0]!r} "
                      f"sort={p.get('sort', ['-'])[0]!r}",
                      flush=True)
                # Initialise both before branching: a value assigned only inside
                # one branch is how the favourites view crashed with
                # "cannot access local variable 'capped'".
                total, capped = None, False
                if u.path == "/api/favs":
                    rows, total = self._fav_rows(con, query, page, per, sort=sort)
                    strat = "favorites"
                    capped = False        # favourites are counted exactly
                else:
                    anim = (p.get("anim", [""])[0] or "").lower()
                    if anim not in ("only", "none"):
                        anim = None
                    steps = p.get("progressive", [""])[0] if self.command == "GET" else ""
                    def disconnected():
                        # A client can change filters mid-query. Never consume a
                        # pipelined HTTP request while checking for a closed socket.
                        try:
                            if select.select([self.connection], [], [], 0)[0]:
                                return not self.connection.recv(1, socket.MSG_PEEK)
                        except OSError:
                            return True
                        return False

                    con.set_progress_handler(disconnected, 50000)
                    try:
                        rows, strat, total, capped = search_page(
                            con, query, sort, page, per, anim,
                            preview if steps in ("1", "2") else None,
                            before_count if steps == "2" else None)
                    finally:
                        con.set_progress_handler(None, 0)
                if shown:
                    return finish({"total": total, "capped": capped})
                return finish(answer(rows, strat, total, capped))
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
                return
            except Exception as e:
                return finish({"error": str(e), "posts": [], "returned": 0,
                                                   "page": 0, "ms": 0, "strategy": "error",
                                                   "archive": STATS.get("posts", 0)})

        # ---- single post (post view deep link) ----
        if u.path == "/api/post":
            try:
                raw = p.get("id", ["0"])[0]
                # REMOTE-POST: grid payloads are light (tags/tagcats stripped),
                # so the viewer hydrates through this endpoint. A rule34 id is a
                # prefixed string that cannot int() and has no local row, which
                # meant remote posts reached the viewer with no tag categories at
                # all — so no artist/character grouping. Return the full remote
                # record instead, categories included.
                if not raw.lstrip("-").isdigit():
                    with closing(sqlite3.connect(DB, timeout=20)) as con:
                        row = con.execute(
                            "SELECT payload FROM remote_favorites WHERE uid=?",
                            (raw,)).fetchone()
                    if row and row[0]:
                        pj = json.loads(row[0])
                        pj["id"] = raw
                        pj["remote"] = True
                        pj["fav"] = True
                        self._record_remote_view(raw, pj)
                        return self._send(200, json.dumps(pj))
                    # Not a stored favourite: re-fetch it so the viewer still
                    # works. The prefixed source tells us where to ask.
                    src = ("rule34" if raw.startswith("r34") else
                           "pixiv" if raw.startswith("px") else "")
                    num = raw[3:] if src == "rule34" else raw[2:]
                    if src == "rule34" and num.isdigit():
                        d = R34.search(f"id:{num}", limit=1)
                        if d["posts"]:
                            self._record_remote_view(raw, d["posts"][0])
                            return self._send(200, json.dumps(d["posts"][0]))
                    return self._send(404, json.dumps(
                        {"error": "remote post not available"}))
                pid = int(raw)
                con = db()
                r = con.execute(f"SELECT {S.COLS} FROM posts p WHERE p.id=?", (pid,)).fetchone()
                if not r:
                    return self._send(404, json.dumps({"error": "not found"}))
                payload = post_payload(con, r, fav_ids(con), big=True,
                                       follows=follow_set(con), priority=True, retry=p.get("retry")==["1"])
                # Viewing is what triggers cache-on-view and the history entry.
                MC.record_view(pid, payload)
                return self._send(200, json.dumps(payload))
            except Exception as e:
                return self._send(200, json.dumps({"error": str(e)}))

        # ---- viewing history + cache stats ----
        if u.path == "/api/remote-history":
            try:
                limit = max(1, min(int(p.get("limit", ["100"])[0] or 100), 300))
                with closing(sqlite3.connect(DB, timeout=20)) as con:
                    try:
                        rows = con.execute(
                            "SELECT uid, source, last_seen, views, payload"
                            " FROM remote_history ORDER BY last_seen DESC LIMIT ?",
                            (limit,)).fetchall()
                    except Exception:
                        rows = []
                out = []
                for uid, src, seen, views, payload in rows:
                    try:
                        pj = json.loads(payload or "{}")
                    except Exception:
                        pj = {}
                    pj["id"] = uid          # uid is authoritative
                    pj["remote"] = True
                    pj["_history"] = {"id": uid, "last_seen": seen, "views": views,
                                      "source": src}
                    out.append(pj)
                return self._send(200, json.dumps({"posts": out,
                                                   "returned": len(out)}))
            except Exception as e:
                return self._send(200, json.dumps({"posts": [], "error": str(e)}))

        if u.path == "/api/history":
            try:
                h = MC.history(int(p.get("limit", ["100"])[0] or 100))
                con = db()
                favs = fav_ids(con)
                fs = follow_set(con)
                out = []
                for item in h:
                    r = con.execute(f"SELECT {S.COLS} FROM posts p WHERE p.id=?",
                                    (item["id"],)).fetchone()
                    if r:
                        pl = post_payload(con, r, favs, follows=fs)
                        pl["_history"] = item
                        out.append(pl)
                return self._send(200, json.dumps({"posts": out, "history": h}))
            except Exception as e:
                return self._send(200, json.dumps({"posts": [], "error": str(e)}))

        if u.path == "/api/cache":
            st = MC.cache_stats()
            st["cap"] = MC.CACHE_CAP
            return self._send(200, json.dumps(st))

        if u.path == "/api/cache/evict":
            # dry=1 previews what FIFO would drop without touching disk
            dry = p.get("dry", ["0"])[0] in ("1", "true", "yes")
            return self._send(200, json.dumps(MC.evict(dry_run=dry)))

        # ---- recommendations: computed only when a post is opened ----
        if u.path == "/api/recs":
            try:
                raw = p.get("id", ["0"])[0]
                srcw = (p.get("src", [""])[0] or "").lower()
                # Recommendations are computed from local tag affinity by post id.
                # A remote id cannot be looked up that way; answer with an empty
                # set and a reason rather than raising int().
                if not raw.lstrip("-").isdigit():
                    if srcw == "rule34" or raw.startswith("r34"):
                        # R34-RECS-DANBO: recommendations always come from the
                        # local Danbooru index, even for a Rule34 post. The post
                        # itself is not in that index, so it is matched on its
                        # own tags.
                        #
                        # recommend() cannot help here: it only anchors on
                        # identity tags (character/copyright/artist), and a
                        # Rule34 post is usually general tags only. Its general
                        # fallback also skips any tag over MAX_JOIN_TAG, and tags
                        # like 1girl/long_hair are in the millions, so every
                        # candidate was skipped and the result was empty.
                        #
                        # Instead rank a BOUNDED pool: take the narrowest tags,
                        # let FTS return a capped set, then order that set. This
                        # is the same shape that made deep search pages flat.
                        tl = [t for t in (p.get("tags", [""])[0] or "").split()
                              if t and t.isascii() and len(t) > 3][:6]
                        if not tl:
                            return self._send(200, json.dumps(
                                {"posts": [], "ms": 0,
                                 "error": "no usable tags for related posts"}))
                        t0 = time.time()
                        con = db()
                        expr = S.fts_expr(tl, [])
                        pool = con.execute(
                            "SELECT rowid FROM posts_fts WHERE posts_fts MATCH ? "
                            "ORDER BY rowid DESC LIMIT 4000", (expr,)).fetchall()
                        if not pool:
                            return self._send(200, json.dumps(
                                {"posts": [], "ms": 0,
                                 "error": "no danbooru posts match those tags"}))
                        wanted = [r[0] for r in pool]
                        marks = ",".join("?" * len(wanted))
                        rows = con.execute(
                            f"SELECT {S.COLS} FROM posts p WHERE p.id IN ({marks}) "
                            f"ORDER BY p.score DESC, p.id DESC LIMIT 13",
                            wanted).fetchall()
                        favs = fav_ids(con)
                        fs = follow_set(con)
                        out = [post_payload(con, rr, favs, follows=fs)
                               for rr in rows]
                        return self._send(200, json.dumps(
                            {"posts": out, "ms": (time.time() - t0) * 1000}))
                    return self._send(200, json.dumps(
                        {"posts": [], "ms": 0,
                         "error": "related is only available for local posts"}))
                pid = int(raw)
                con = db()
                r = con.execute(f"SELECT {S.COLS} FROM posts p WHERE p.id=?", (pid,)).fetchone()
                if not r:
                    return self._send(200, json.dumps({"posts": [], "ms": 0}))
                t0 = time.time()
                tags = (r[11] or "").split()
                cats = tag_cats(con, tags)
                ids = R.recommend(con, pid, tags, cats, n=12)
                favs = fav_ids(con)
                fs = follow_set(con)
                out = []
                for rid in ids:
                    rr = con.execute(f"SELECT {S.COLS} FROM posts p WHERE p.id=?", (rid,)).fetchone()
                    if rr:
                        out.append(post_payload(con, rr, favs, follows=fs))
                return self._send(200, json.dumps(
                    {"posts": out, "ms": (time.time() - t0) * 1000}))
            except Exception as e:
                return self._send(200, json.dumps({"posts": [], "error": str(e), "ms": 0}))

        # ---- follows ----
        if u.path == "/api/follow":
            try:
                kind = p.get("kind", ["tag"])[0]
                name = p.get("name", [""])[0].strip()
                on = p.get("on", ["1"])[0] in ("1", "true", "yes")
                if not name:
                    return self._send(200, json.dumps({"ok": False, "error": "name required"}))
                with closing(sqlite3.connect(DB, timeout=20)) as con_w:
                    R.toggle_follow(con_w, kind, name, on)
                    n = con_w.execute("SELECT count(*) FROM follows").fetchone()[0]
                return self._send(200, json.dumps({"ok": True, "kind": kind, "name": name,
                                                   "on": on, "total": n}))
            except Exception as e:
                return self._send(200, json.dumps({"ok": False, "error": str(e)}))

        if u.path == "/api/followfeed":
            # FOLLOW-FEED-EP: posts from every followed tag, merged and paged.
            try:
                page = int(p.get("page", ["0"])[0] or 0)
            except ValueError:
                page = 0
            try:
                per = max(10, min(int(p.get("n", ["100"])[0] or 100), 100))
            except ValueError:
                per = 100
            try:
                con = db()
                items = R.list_follows(con)
                names = [it.get("name") for it in items if it.get("name")]
                if not names:
                    return self._send(200, json.dumps(
                        {"posts": [], "total": 0, "end": True}))
                # Quote each name so underscores and parentheses are treated as
                # literal tokens rather than FTS syntax.
                expr = " OR ".join('"' + n.replace('"', '""') + '"' for n in names)
                off = max(0, page) * per
                # FOLLOWFEED-SORTS: same sort vocabulary as /api/search.
                sort = (p.get("sort", [""])[0] or "").strip().lower()
                order_sql = {
                    "score": "p.score DESC, p.id DESC",
                    "date": "p.created_at DESC, p.id DESC",
                    "new": "p.id DESC",
                    "date_asc": "p.created_at ASC, p.id ASC",
                    "old": "p.id ASC",
                    "fav": "p.favs DESC, p.id DESC",
                    "id": "p.id DESC",
                }.get(sort, "p.created_at DESC, p.id DESC")
                # Bounded: an unbounded OR over many follows would sort the whole
                # match set before taking a page.
                pool = max(80000, (off + per) * 3)
                if sort == "random":
                    # RANDOM cannot be walked from an index; sampling the whole
                    # match set would be a full sort. Draw a bounded pool and
                    # shuffle it, same approach as /api/search.
                    pool_sql = (f"SELECT {S.COLS} FROM (SELECT rowid FROM posts_fts "
                                f"WHERE posts_fts MATCH ? ORDER BY rowid DESC LIMIT ?) f "
                                f"JOIN posts p ON p.id = f.rowid")
                    cand = con.execute(pool_sql, [expr, pool]).fetchall()
                    RND.shuffle(cand)
                    rows = cand[:per]
                else:
                    # ascending sorts need the oldest ids in the pool
                    ascending = order_sql.endswith("ASC")
                    dirn = "ASC" if ascending else "DESC"
                    sql = (f"SELECT {S.COLS} FROM (SELECT rowid FROM posts_fts "
                           f"WHERE posts_fts MATCH ? ORDER BY rowid {dirn} LIMIT ?) f "
                           f"JOIN posts p ON p.id = f.rowid "
                           f"ORDER BY {order_sql} LIMIT ? OFFSET ?")
                    rows = con.execute(sql, [expr, pool, per, off]).fetchall()
                favs = fav_ids(con)
                fs = follow_set(con)
                out = [post_payload(con, r, favs, follows=fs) for r in rows]
                return self._send(200, json.dumps({
                    "posts": out,
                    "total": None,
                    "end": len(out) < per,
                    "page": page,
                }))
            except Exception as e:
                return self._send(200, json.dumps(
                    {"posts": [], "error": str(e), "end": True}))

        if u.path == "/api/follows":
            try:
                con = db()
                items = R.list_follows(con)
                # Cover + count per follow. This used to call follow_feed(), which
                # scans the whole feed per follow — 14.4s for 3 follows, which
                # blocked startup and left the loading reticle spinning forever.
                # One cheap indexed lookup is enough for a cover thumbnail.
                for it in items:
                    try:
                        c = con.execute(
                            "SELECT post_count, local_count FROM tags WHERE name=?",
                            (it["name"],)).fetchone()
                        it["count"] = c[0] if c else 0
                        if not it.get("cover"):
                            # An FTS scan for a RARE tag can take over a minute
                            # (nepopan measured 78s), which blocked startup and
                            # made every refresh crawl. Covers are decorative, so
                            # they come from a cache and are filled in the
                            # background — startup never waits on a search.
                            # FOLLOW-COVER-TTL: covers are now a random favourite
                            # per artist, so a permanent cache would freeze the
                            # first pick forever. Expire after an hour and let
                            # the worker choose again.
                            cached = con.execute(
                                "SELECT thumb, updated FROM follow_cover WHERE name=?",
                                (it["name"],)).fetchone()
                            fresh = (cached and cached[0]
                                     and (time.time() - (cached[1] or 0)) < 3600)
                            if fresh:
                                it["cover"] = cached[0]
                            else:
                                if cached and cached[0]:
                                    it["cover"] = cached[0]   # show the old one while refreshing
                                with COVER_LOCK:
                                    COVER_QUEUE.add(it["name"])
                                COVER_WAKE.set()
                    except Exception:
                        pass
                return self._send(200, json.dumps({"follows": items}))
            except Exception as e:
                return self._send(200, json.dumps({"follows": [], "error": str(e)}))

        if u.path == "/api/follow-feed":
            try:
                kind = p.get("kind", ["tag"])[0]
                name = p.get("name", [""])[0]
                con = db()
                ids, ms = R.follow_feed(con, kind, name, n=24)
                favs = fav_ids(con)
                fs = follow_set(con)
                out = []
                for rid in ids:
                    rr = con.execute(f"SELECT {S.COLS} FROM posts p WHERE p.id=?", (rid,)).fetchone()
                    if rr:
                        out.append(post_payload(con, rr, favs, follows=fs))
                return self._send(200, json.dumps(
                    {"posts": out, "name": name, "kind": kind, "ms": ms}))
            except Exception as e:
                return self._send(200, json.dumps({"posts": [], "error": str(e), "ms": 0}))

        if u.path == "/api/suggest":
            word = p.get("q", [""])[0]
            if pick_source(p) == "rule34":
                try:
                    suggestions = R34.suggest(word)
                except (OSError, HTTPException, ValueError, R34.Rule34Error):
                    suggestions = []
            else:
                # SUGGEST-LOCAL-FIRST: the local archive answers in 0.5-65ms,
                # while danbooru's autocomplete costs a ~70ms round-trip on every
                # keystroke and is the real cause of the laggy feel. Local is the
                # primary source now; the API is only consulted when the local
                # index has nothing useful, so a tag we have never seen can still
                # be suggested.
                try:
                    rows = S.suggest(db(), word)
                except sqlite3.Error:
                    rows = []
                suggestions = [{"name": name, "cat": CATNAME.get(category, "general"),
                                "count": count}
                               for name, category, count in rows]
                if not suggestions:
                    try:
                        suggestions = danbooru_suggest(word)
                    except (OSError, HTTPException, ValueError):
                        suggestions = []
            return self._send(200, json.dumps(suggestions))
        if u.path in ("/api/x-source", "/api/source-preview"):
            pid = p.get("id", [""])[0]
            if not re.fullmatch("[0-9]{1,16}", pid):
                return self._send(400, "{}")
            row = db().execute("SELECT source,ext,w,h,size FROM posts WHERE id=?", (pid,)).fetchone()
            with _source_slots:
                media = source_rendition(*row, cached_only=False) if row else {}
            return self._send(200 if media else 404, json.dumps(media))
        if u.path == "/img":
            _url = p.get("u", [""])[0]
            _kind = p.get("c", [""])[0]
            _pid = p.get("id", [""])[0]
            if _url in ("x-source", "public-preview", "source-copy", "audit"):
                return self._source_media(_pid, _kind, self.headers.get("Range"), _url)
            saved = FS.local(_pid, _kind, make_thumbnail=saved_thumbnail)
            if saved:
                path, mime = saved
                if mime == "video/webm" and _kind == "sample":
                    if self._ugoira_mp4(_pid, _url, self.headers.get("Range"), path):
                        return
                if self._serve_file(path, self.headers.get("Range"), mime):
                    return
            if _url in ("saved", "saved.webm"):
                return self._send(404, b"", "text/plain")
            # UGOIRA-IMG-HOOK: a ugoira's playable source is VP9 webm, which iOS
            # will not play reliably. Serve an H.264 copy instead; fall through to
            # the normal proxy if conversion is not possible.
            if _kind == "sample" and _url == "source.webm":
                if self._ugoira_from_source(_pid, self.headers.get("Range")):
                    return
                return self._send(404, b"", "text/plain")
            if _kind == "sample" and _url.startswith("https://cdn.donmai.us/") and _url.endswith(".webm"):
                _mp4 = self._ugoira_mp4(_pid, _url, self.headers.get("Range"))
                if _mp4 is not None:
                    return _mp4
                # UGOIRA-SOURCE-FALLBACK: Danbooru does not always hold the
                # compiled webm (deleted or never generated), so the CDN 404s and
                # the post looks unplayable even though the Pixiv source zip is
                # available. Build the webm from that zip instead of giving up.
                _mp4 = self._ugoira_from_source(_pid, self.headers.get("Range"))
                if _mp4 is not None:
                    return _mp4
            return self._img(_url, _kind, _pid, self.headers.get("Range"))
        return self._send(404, json.dumps({"error": "not found"}))

    def _record_remote_view(self, uid, payload):
        """REMOTE-HISTORY: remote ids cannot go in view_history (it is keyed by
        integer and joined to local posts), so they get their own table."""
        try:
            now = int(time.time())
            with closing(sqlite3.connect(DB, timeout=20)) as con:
                con.execute(
                    "CREATE TABLE IF NOT EXISTS remote_history("
                    " uid TEXT PRIMARY KEY, source TEXT NOT NULL,"
                    " first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL,"
                    " views INTEGER NOT NULL DEFAULT 1, payload TEXT)")
                con.execute(
                    "INSERT INTO remote_history(uid,source,first_seen,last_seen,views,payload)"
                    " VALUES (?,?,?,?,1,?)"
                    " ON CONFLICT(uid) DO UPDATE SET last_seen=excluded.last_seen,"
                    " views=views+1, payload=excluded.payload",
                    (uid, payload.get("source") or "remote", now, now,
                     json.dumps(payload)))
                con.commit()
        except Exception:
            pass

    def _fav_rows(self, con, query, page, per, sort=""):
        """Favourites, newest-favourited first, optionally narrowed by a tag query.

        MERGE-REMOTE-FAVS: two stores feed this list. Local favourites are ids in
        `favorites` resolved against `posts`; remote favourites are already-full
        JSON rows in `remote_favorites`. They are interleaved by favourited time
        so the list reads newest-first regardless of source, then paged together.
        """
        tries = {}
        try:
            for r in con.execute("SELECT post_id, created_at FROM favorites"):
                tries[r[0]] = r[1] or 0
        except Exception:
            tries = {}

        remote = []
        try:
            for r in con.execute(
                    "SELECT uid, created_at, payload FROM remote_favorites"):
                remote.append((r[0], r[1] or 0, r[2]))
        except Exception:
            remote = []

        tags, neg, filt = S.parse_query(query)
        expr = S.fts_expr(tags, neg)
        wanted = [t.lower() for t in tags]

        # --- local matches -------------------------------------------------
        local_hits = []
        for pid, ts in tries.items():
            if expr:
                ok = con.execute(
                    "SELECT 1 FROM posts_fts WHERE rowid=? AND posts_fts MATCH ?",
                    (pid, expr)).fetchone()
                if not ok:
                    continue
            local_hits.append((pid, ts, "local"))

        # --- remote matches ------------------------------------------------
        remote_hits = []
        for uid, ts, payload in remote:
            if wanted:
                try:
                    pj = json.loads(payload or "{}")
                except Exception:
                    pj = {}
                have = [str(t).lower() for t in (pj.get("tags") or [])]
                blob = " ".join(have)
                if not all(w in blob for w in wanted):
                    continue
            remote_hits.append((uid, ts, payload))

        merged = [(ts, "local", pid) for pid, ts, _ in local_hits]
        merged += [(ts, "remote", (uid, payload)) for uid, ts, payload in remote_hits]

        # FAV-SORTS: the favourites set is small, so every sort option is honoured
        # here instead of silently falling back to favourited time. Local rows
        # need their post columns, which are fetched below, so ordering keys are
        # gathered first.
        so = (sort or "").lower()
        if so == "random":
            random.shuffle(merged)
        elif so in ("favtime_asc", "favtime"):
            # FAV-TIME-ASC: the order posts were originally favourited, earliest
            # first. The default list is already favourited-descending via the
            # _ts key captured alongside each entry, so ascending is that key
            # reversed -- no post columns needed, and remote favourites keep
            # interleaving correctly with local ones.
            merged.sort(key=lambda x: x[0])
        elif so in ("favtime_new", "favtime_desc"):
            # FAV-TIME-NEW: newest favourited first. This is the default order,
            # named explicitly so the UI can select it when opening Favourites.
            merged.sort(key=lambda x: x[0], reverse=True)
        elif so in ("score", "fav", "date", "date_asc", "id", "old"):
            table = "post_rank" if con.execute(
                "SELECT 1 FROM meta WHERE k='rank_ready' AND v='1'").fetchone() else "posts"
            keys = {("l",pid):(score,favs,created) for pid,score,favs,created in con.execute(
                f"SELECT f.post_id,p.score,p.favs,p.created_at FROM favorites f "
                f"LEFT JOIN {table} p ON p.id=f.post_id")}
            for _ts, kind, item in merged:
                if kind == "remote":
                    uid, payload = item
                    try:
                        pj = json.loads(payload or "{}")
                    except Exception:
                        pj = {}
                    keys[("r", uid)] = (int(pj.get("score") or 0),
                                        int(pj.get("favs") or 0),
                                        _coerce_ts(pj.get("created_at")))
            def _key(entry):
                _ts, kind, item = entry
                k = ("l", item) if kind == "local" else ("r", item[0])
                score, favs, created = keys.get(k, (0, 0, 0))
                if so == "score":
                    return (-(score or 0),)
                if so == "fav":
                    return (-(favs or 0),)
                if so in ("date", "id"):
                    return (-(created or 0),)
                return (created or 0,)
            merged.sort(key=_key)
        else:
            merged.sort(key=lambda x: x[0], reverse=True)

        total = len(merged)
        window = merged[page * per:(page + 1) * per]

        rows = []
        for _ts, kind, item in window:
            if kind == "local":
                r = con.execute(f"SELECT {S.COLS} FROM posts p WHERE p.id=?", (item,)).fetchone()
                if r:
                    rows.append(r)
            else:
                uid, payload = item
                try:
                    pj = json.loads(payload or "{}")
                except Exception:
                    pj = {}
                # uid is authoritative: it is the primary key and what deletion
                # matches on. A payload id that disagrees would make the row
                # impossible to remove from the UI.
                pj["id"] = uid
                # A sentinel row shape the caller recognises: remote favourites
                # are already payloads, not database rows to be expanded.
                rows.append(("__remote__", pj))
        return rows, total

    def _source_media(self, pid, kind, rng, marker):
        # Use the recorded source only. No user URL, redirect, archive writes
        # or original cache entries for a possibly re-encoded source.
        if kind not in ("thumb", "thumb720", "original") or not re.fullmatch("[0-9]{1,16}", pid):
            return self._send(400, b"", "text/plain")
        row = db().execute("SELECT source,ext,w,h,size FROM posts WHERE id=?", (pid,)).fetchone()
        if not row or not row[0]:
            return self._send(404, b"", "text/plain")
        if marker == "public-preview" or (marker == "source-copy" and row[1] == "mp4" and kind != "original"):
            with _source_slots:
                preview = crawl.public_preview(row[0])
            if not preview:
                return self._send(404, b"", "text/plain")
            return self._public_image(preview)
        if marker == "audit":
            result = audit_result(pid, *row)
            if not result or not result[1]:
                return self._send(404, b"", "text/plain")
            status, url, poster = result
            video = status == "available" and row[1] in ("mp4","webm")
            if kind != "original":
                if video and not poster:
                    return self._send(404, b"", "text/plain")
                url = poster or url
                video = False
            if not video:
                if status == "preview_only" and urllib.parse.urlsplit(url).netloc in crawl._PUBLIC_HOSTS:
                    return self._public_image(url)
                return self._public_image(url, source_copy=True, compact=kind != "original", audited=True)
        elif marker == "source-copy":
            with _source_slots:
                copy = crawl.source_copy(*row[:4], size=row[4])
            if not copy:
                return self._send(404, b"", "text/plain")
            url = copy[1]
            if row[1] != "mp4":
                return self._public_image(url, source_copy=True, compact=kind != "original")
            video = True
        else:
            with _source_slots:
                media = crawl.x_display(*row[:4])
            url = media[0 if kind == "original" else 1] if media else None
            if not url:
                return self._send(404, b"", "text/plain")
            video = url.startswith("https://video.twimg.com/")
        headers = {"User-Agent": UA, "Referer": crawl._MEDIA_HOSTS[urllib.parse.urlsplit(url).netloc]}
        if rng and re.fullmatch(r"bytes=\d*-\d*", rng):
            headers["Range"] = rng
        req = urllib.request.Request(url, headers=headers, method=self.command)
        try:
            with urllib.request.build_opener(crawl._NoRedirect()).open(req, timeout=15) as r:
                mime = r.headers.get("Content-Type", "").split(";")[0].lower()
                length = int(r.headers.get("Content-Length", -1))
                allowed = ("video/mp4", "video/webm") if video else (
                    "image/jpeg", "image/png", "image/webp", "image/gif")
                if r.status not in (200, 206) or mime not in allowed or length <= 0:
                    return self._send(502, b"", "text/plain")
                self.send_response(r.status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(length))
                self.send_header("Cache-Control", "private, max-age=300")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Accept-Ranges", "bytes")
                if r.headers.get("Content-Range"):
                    self.send_header("Content-Range", r.headers["Content-Range"])
                self.end_headers()
                if self.command != "HEAD":
                    try:
                        shutil.copyfileobj(r, self.wfile)
                    except (OSError, HTTPException):
                        self.close_connection = True
        except urllib.error.HTTPError as e:
            return self._send(e.code if e.code in (404, 410, 416) else 502, b"", "text/plain")
        except (OSError, HTTPException, ValueError):
            return self._send(502, b"", "text/plain")

    def _public_image(self, url, source_copy=False, compact=False, audited=False):
        # Display copies have their own cache key. They must never satisfy a
        # favorite archive check, even when the post and preview sizes agree.
        host = urllib.parse.urlsplit(url).netloc
        allowed = crawl._MEDIA_HOSTS if audited else (crawl._COPY_HOSTS if source_copy else crawl._PUBLIC_HOSTS)
        if host not in allowed:
            return self._send(404, b"", "text/plain")
        stem = crawl.preview_stem(url)
        key = "preview-" + stem
        kind = "sample" if source_copy else "thumb720"
        def serve(path):
            if compact:
                preview = local_thumbnail(key, path, stem)
                if preview:
                    return self._serve_file(preview[0], None, preview[1])
            return self._serve_file(path, None, FS.TYPES[os.path.splitext(path)[1][1:]])
        with _source_locks[int(stem[:4], 16) % len(_source_locks)]:
            if compact:
                preview = MC.local_path(key, "thumb720")
                if preview:
                    return self._serve_file(preview, None, "image/jpeg")
            path = MC.local_path(key, kind)
            if path:
                return serve(path)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": crawl._MEDIA_HOSTS[host]})
                with _source_slots, urllib.request.build_opener(crawl._NoRedirect()).open(req, timeout=10) as r:
                    mime = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
                    ext = {"image/jpeg":"jpg", "image/gif":"gif", "image/png":"png", "image/webp":"webp"}.get(mime)
                    limit = crawl._MAX_SOURCE if source_copy else 24 * 1024 * 1024
                    size = int(r.headers.get("Content-Length", 0))
                    if r.status != 200 or not ext or size > limit:
                        return self._send(502, b"", "text/plain")
                    data = r.read(limit + 1)
                if crawl.mislabeled_fantia_jpeg(url, mime, data):
                    ext, mime = "jpg", "image/jpeg"
                if len(data) > limit or not crawl.valid_media_bytes(data, ext, size or len(data)):
                    return self._send(502, b"", "text/plain")
            except (OSError, HTTPException, ValueError):
                return self._send(502, b"", "text/plain")
            try:
                if MC.store(key, kind, stem, ext, data, mime) and compact:
                    path = MC.local_path(key, kind)
                    if path:
                        return serve(path)
            except (OSError, sqlite3.Error, ValueError):
                pass
        return self._send(200, data, mime, {"X-Content-Type-Options":"nosniff"}, cache="private, max-age=300")

    def _img(self, url, kind, pid, rng=None):
        """Serve from the local cache when present, else proxy one CDN request.

        Keeps images working after Danbooru deletes a post: once viewed (or
        favourited) the bytes are ours. Range passes through for video.
        """
        try:
            post_id = int(pid) if pid else 0
        except ValueError:
            post_id = 0
        kind = kind or "thumb"
        if post_id:
            path = MC.local_path(post_id, kind)
            if not path and kind == "thumb":
                # Reuse a generated HD preview in the filmstrip.
                generated = MC.local_path(post_id, "thumb720")
                if generated and generated.endswith(".jpg"):
                    return self._serve_local(post_id, "thumb720", rng)
            if not path and kind not in ("thumb", "thumb720"):
                # Not cached under this kind. If this post is a preserved
                # favourite, fall back to the best copy we hold — that is what
                # keeps a Danbooru-deleted favourite displaying.
                path = MC.best_for(post_id) if MC.is_preserved(post_id) else None
            if path:
                return self._serve_local(post_id, kind, rng, url=url)
            if kind in ("thumb", "thumb720") and url in ("", "source"):
                made = self._ugoira_thumb(post_id, kind, rng)
                if made is not None:
                    return made
                return self._send(404, b"", "text/plain")
            if kind in ("thumb", "thumb720") and S.is_md5_restored(db(), post_id):
                local = source_file(post_id, kind, url, fetch=False)
                if local:
                    return self._serve_file(local[0], rng, local[1])
        return self._proxy(url, rng, post_id, kind)

    def _serve_local(self, post_id, kind, rng=None, gone=None, url=None):
        """Serve our own copy of an asset, with Range support."""
        path = MC.local_path(post_id, kind)
        if not path and kind in ("thumb", "thumb720"):
            # A grid image must never fall back to a preserved video or ZIP.
            # The browser retries the small preview if the HD request fails.
            if kind == "thumb" and MC.is_preserved(post_id):
                path = MC.local_path(post_id, "thumb720", ["sample", "original"])
                if path and not path.lower().endswith((".jpg", ".jpeg", ".webp", ".png", ".gif")):
                    path = None
        elif not path and MC.is_preserved(post_id):
            path = MC.best_for(post_id)
        if not path:
            return self._send(gone or 404, b"", "text/plain")
        ext = os.path.splitext(path)[1][1:].lower()
        if not self._serve_file(path, rng, FS.TYPES.get(ext, "application/octet-stream"),
                                fixed=_fixed(url, path)):
            return self._send(gone or 404, b"", "text/plain")

    def _ugoira_thumb(self, post_id, kind, rng=None):
        """Make a grid thumbnail from a ugoira's source zip first frame.

        UGOIRA-THUMB-FALLBACK: when Danbooru has no preview for the post, the
        card would otherwise be blank. The first frame of the source animation is
        the natural thumbnail, so extract and cache it.
        """
        try:
            pid = int(post_id)
        except (TypeError, ValueError):
            return None
        try:
            with closing(sqlite3.connect(DB, timeout=20)) as con:
                row = con.execute("SELECT source, ext FROM posts WHERE id=?",
                                  (pid,)).fetchone()
            if not row or row[1] != "zip":
                return None
            source = (row[0] or "").strip()
            if not pixiv_zip(source):
                return None
            key = "ugoira-thumb-" + hashlib.sha256(source.encode()).hexdigest()[:32]
            cached = MC.local_path(key, "ugoira")
            if cached:
                return self._serve_file(cached, rng, "image/jpeg")
            with tempfile.TemporaryDirectory() as work:
                zpath = animation_zip(pid, source, work)
                with zipfile.ZipFile(zpath) as z:
                    names = sorted(n for n in z.namelist()
                                   if n.lower().endswith((".jpg", ".jpeg", ".png")))
                    if not names:
                        return None
                    first = z.read(names[0])
                # FFmpeg interprets .img as GEM even for a valid PNG or JPEG.
                raw = os.path.join(work, "first" + os.path.splitext(names[0])[1].lower())
                with open(raw, "wb") as f:
                    f.write(first)
                out = os.path.join(work, "thumb.jpg")
                width = "720" if kind == "thumb720" else "360"
                subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-i", raw,
                                "-vf", f"scale={width}:-2", "-frames:v", "1",
                                "-q:v", "4", "-f", "image2", out],
                               check=True, timeout=60,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                with open(out, "rb") as f:
                    data = f.read()
                if data:
                    try:
                        MC.store(key, "ugoira", key[13:], "jpg", data, "image/jpeg")
                    except (OSError, sqlite3.Error):
                        pass
                    self._send(200, data, "image/jpeg",
                               {"X-Danbo-Cache": "generated"}, cache="public, max-age=86400")
                    return True
        except Exception as e:
            print(f"ugoira thumb fallback failed for {post_id}: {e}", flush=True)
            return None

    def _ugoira_from_source(self, post_id, rng=None):
        """Build a playable mp4 from a ugoira's Pixiv source zip.

        UGOIRA-SOURCE-FALLBACK: the CDN webm is not always present, but the post
        still records the original i.pximg.net zip. That zip holds the frame
        sequence, so it can be encoded directly. Cached like any other ugoira
        transcode, so the cost is paid once per post.
        """
        try:
            pid = int(post_id)
        except (TypeError, ValueError):
            return None
        try:
            with closing(sqlite3.connect(DB, timeout=20)) as con:
                row = con.execute("SELECT source, ext FROM posts WHERE id=?",
                                  (pid,)).fetchone()
            if not row or row[1] != "zip":
                return None
            source = (row[0] or "").strip()
            # The recorded source may carry a query string (?original), so test
            # the PATH for the .zip suffix rather than the whole URL.
            if not pixiv_zip(source):
                return None
            key = "ugoira-src-" + hashlib.sha256(source.encode()).hexdigest()[:32]
            cached = MC.local_path(key, "ugoira")
            if cached:
                return self._serve_file(cached, rng, "video/mp4")
            with tempfile.TemporaryDirectory() as work:
                zpath = animation_zip(pid, source, work)
                seq = os.path.join(work, "seq")
                os.makedirs(seq)
                with zipfile.ZipFile(zpath) as z:
                    names = sorted(n for n in z.namelist()
                                   if n.lower().endswith((".jpg", ".jpeg", ".png")))
                    if not names:
                        return None
                    # Number frames directly, without extracting archive paths.
                    ext = os.path.splitext(names[0])[1].lower()
                    for i, name in enumerate(names):
                        with z.open(name) as frame, open(os.path.join(seq, f"{i:05d}{ext}"), "wb") as dest:
                            shutil.copyfileobj(frame, dest)
                tmp = os.path.join(work, "converted.mp4")
                cmd = [FFMPEG, "-y", "-loglevel", "error",
                       "-framerate", "12", "-i", os.path.join(seq, f"%05d{ext}"),
                       # UGOIRA-FULLRANGE: JPEG frames are full-range, so ffmpeg
                       # emits yuvj420p and many players (Windows, some mobile)
                       # show a black frame. Force tv-range yuv420p instead.
                       "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p",
                       "-c:v", "libx264", "-profile:v", "baseline", "-level", "3.1",
                       "-pix_fmt", "yuv420p", "-color_range", "tv",
                       "-colorspace", "bt709", "-color_primaries", "bt709",
                       "-color_trc", "bt709",
                       "-movflags", "+faststart", "-an",
                       "-f", "mp4", tmp]
                subprocess.run(cmd, check=True, timeout=300,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if os.path.getsize(tmp) <= min(MC.MAX_ORIGINAL, MC.CACHE_CAP):
                    try:
                        with open(tmp, "rb") as f:
                            MC.store(key, "ugoira", key[11:], "mp4", f.read(), "video/mp4")
                    except (OSError, sqlite3.Error):
                        pass
                return self._serve_file(tmp, rng, "video/mp4")
        except Exception as e:
            print(f"ugoira source fallback failed for {post_id}: {e}", flush=True)
            return None

    def _ugoira_mp4(self, post_id, url, rng=None, archived=None):
        """Serve an H.264 copy of a ugoira webm, transcoding once and caching.

        UGOIRA-TRANSCODE: Danbooru compiles ugoira to VP9 webm, which iOS handles
        unreliably. H.264 Constrained Baseline plays everywhere. Returns None if
        it cannot be produced, so the caller can fall back to the original.
        """
        try:
            stem = hashlib.sha256((str(archived) if archived else url).encode()).hexdigest()[:32]
            key = "ugoira-" + stem
            cached = MC.local_path(key, "ugoira")
            if cached:
                return self._serve_file(cached, rng, "video/mp4")
            with tempfile.TemporaryDirectory() as work:
                src_path = str(archived) if archived else os.path.join(work, "source.webm")
                if not archived:
                    req = urllib.request.Request(url, headers={"User-Agent": UA})
                    with urllib.request.urlopen(req, timeout=12) as r, open(src_path, "wb") as f:
                        shutil.copyfileobj(r, f)
                tmp = os.path.join(work, "converted.mp4")
                cmd = [FFMPEG, "-y", "-loglevel", "error", "-i", src_path,
                       # UGOIRA-EVEN-DIMS: H.264 requires even dimensions and some
                       # ugoira are 700x525, which fails to encode at all.
                       # UGOIRA-FULLRANGE: force tv-range yuv420p so players that
                       # reject yuvj420p do not show a black frame.
                       "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p",
                       "-c:v", "libx264", "-profile:v", "baseline", "-level", "3.1",
                       "-pix_fmt", "yuv420p", "-color_range", "tv",
                       "-movflags", "+faststart", "-an",
                       "-f", "mp4", tmp]
                subprocess.run(cmd, check=True, timeout=180,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if os.path.getsize(tmp) <= min(MC.MAX_ORIGINAL, MC.CACHE_CAP):
                    try:
                        with open(tmp, "rb") as f:
                            MC.store(key, "ugoira", stem, "mp4", f.read(), "video/mp4")
                    except (OSError, sqlite3.Error):
                        pass
                return self._serve_file(tmp, rng, "video/mp4")
        except Exception as e:
            # surface the reason once, rather than silently falling back forever
            print(f"ugoira transcode failed for {post_id}: {e}", flush=True)
            return None

    def _serve_file(self, path, rng, ctype, fixed=False):
        """Serve a local file with Range support."""
        try:
            size = os.path.getsize(path)
            start, end = 0, size - 1
            code = 200
            if rng:
                m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng)
                if m:
                    if m.group(1):
                        start = int(m.group(1))
                        if m.group(2):
                            end = min(int(m.group(2)), size - 1)
                    else:
                        start = max(0, size - int(m.group(2) or 0))
                    if start > end or start >= size:
                        self._send(416, b"", "text/plain", extra={"Content-Range": f"bytes */{size}"})
                        return True
                    code = 206
            length = end - start + 1
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", _media_cache_header(ctype, fixed))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Danbo-Cache", "hit")
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return True
            with open(path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            return True
        except (ConnectionResetError, BrokenPipeError):
            return True
        except Exception:
            return False

    def _cdn_miss(self, post_id, kind, url, rng, status):
        if url.startswith("https://cdn.donmai.us/"):
            local = source_file(post_id, kind, url, fetch=True)
            if local:
                return self._serve_file(local[0], rng, local[1])
            if kind in ("thumb", "thumb720") and self._ugoira_thumb(post_id, kind, rng):
                return
        return self._serve_local(post_id, kind, rng, gone=status)

    def _proxy(self, url, rng=None, post_id=0, kind="thumb"):
        """Stream a CDN asset, honouring Range requests.

        Mobile browsers will not play <video> without 206 partial responses, and
        they abort/seek constantly. Buffering the whole MP4 and returning 200
        (11 MB for a typical clip) meant video simply never started on a phone.

        PROXY-STREAM: large files are passed on as they arrive. They used to be
        fetched to the end first, again for every seek, however little of the
        clip was watched. Small ones are still read whole, so a failure halfway
        can fall back to another copy instead of leaving a broken picture.

        If the CDN says the asset is gone (404/410) and this post is a preserved
        favourite, serve our own copy instead — a deleted post keeps displaying.
        """
        # Explicit allowlist, never a wildcard: /img must not become a proxy
        # for arbitrary hosts. Each entry carries the Referer that host needs.
        if url.startswith("https://cdn.donmai.us/"):
            referer = "https://danbooru.donmai.us/"
        elif url.startswith("https://i.pximg.net/"):
            # pximg is hotlink-protected: without this Referer it returns 403.
            referer = "https://www.pixiv.net/"
        elif (url.startswith("https://rule34video.com/contents/")
              or url.startswith("https://rule34video.com/get_file/")
              or url.startswith("https://rule34video.com/videos/")):
            # R34VIDEO-SOURCE: same origin for thumbnails, preview clips and
            # streams; it serves without a Referer.
            referer = "https://rule34video.com/"
        elif (url.startswith("https://api-cdn.rule34.xxx/")
              # videos live on a separate host; without it every mp4 was a 400
              or url.startswith("https://api-cdn-mp4.rule34.xxx/")
              or url.startswith("https://wimg.rule34.xxx/")
              or url.startswith("https://us.rule34.xxx/")):
            # rule34's CDN serves without a Referer.
            referer = "https://rule34.xxx/"
        else:
            return self._send(400, b"bad url", "text/plain")
        headers = {"User-Agent": UA, "Referer": referer}
        if rng:
            headers["Range"] = rng
        started = False
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=12 if url.startswith("https://cdn.donmai.us/") else 45) as r:
                status = r.status
                ctype = r.headers.get("Content-Type", "image/jpeg")
                clen = r.headers.get("Content-Length") or ""
                crange = r.headers.get("Content-Range")
                accept = r.headers.get("Accept-Ranges")
                media = ctype.startswith(("image/", "video/"))
                # Cache the completed response instead of starting a duplicate
                # request for every cold load. A video range is never a complete
                # original.
                keep = bool(post_id and kind in MC.KINDS and status == 200 and not rng and not crange
                            and ctype.startswith(("image/", "video/", "application/zip")))
                extra = {"Accept-Ranges": accept or "bytes"}
                if crange:
                    extra["Content-Range"] = crange
                cache = _media_cache_header(ctype, _fixed(url)) if media else "max-age=3600"
                code = status if status in (200, 206) else 200
                if media and clen.isdigit() and int(clen) > 256 * 1024:
                    started = True
                    data = self._pass_on(r, code, ctype, int(clen), extra, cache,
                                         keep and int(clen) <= min(MC.MAX_ORIGINAL, MC.CACHE_CAP))
                    if data is None:
                        return
                else:
                    data = r.read()
        except urllib.error.HTTPError as e:
            # Gone upstream: fall back to the preserved favourite copy.
            if post_id and (e.code in (403, 404, 410, 429) or e.code >= 500):
                return self._cdn_miss(post_id, kind, url, rng, e.code)
            # 416 = range not satisfiable; pass it through with its own headers
            extra = {}
            cr = e.headers.get("Content-Range")
            if cr:
                extra["Content-Range"] = cr
            return self._send(e.code, b"", "text/plain", extra)
        except Exception:
            if started:
                self.close_connection = True      # too late for another answer
                return
            if post_id:
                return self._cdn_miss(post_id, kind, url, rng, 502)
            return self._send(502, b"", "text/plain")

        if not started and post_id and url.startswith("https://cdn.donmai.us/") and (
                not data or ctype.startswith(("text/", "application/json"))):
            return self._cdn_miss(post_id, kind, url, rng, 502)
        if not started:
            self._send(code, data, ctype, extra, cache=cache)
        if keep:
            match = re.search(r"[0-9a-f]{32}", url)
            stem = match[0] if match else hashlib.sha256(url.encode()).hexdigest()[:32]
            ext = os.path.splitext(urllib.parse.urlsplit(url).path)[1] or ".bin"
            save_later(post_id, kind, stem, ext, data, ctype)

    def _pass_on(self, r, code, ctype, length, extra, cache, keep):
        """Send a response on while it arrives. Returns its bytes if they are to be
        kept and all came through, else None."""
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", cache)
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command == "HEAD":
            return None
        kept, left = [], length
        while left > 0:
            block = r.read(min(65536, left))
            if not block:
                break
            left -= len(block)
            if keep:
                kept.append(block)
            try:
                self.wfile.write(block)
            except OSError:
                # Closed or skipped ahead. Stop here, so the rest is not fetched.
                self.close_connection = True
                return None
        if left:
            self.close_connection = True          # cut short: the client must see that
            return None
        return b"".join(kept) if keep else None


def main():
    for f in ("favorites.sql", "follows.sql", "cache.sql", "remote_favs.sql",
              "remote_history.sql"):
        try:
            with closing(sqlite3.connect(DB, timeout=30)) as c:
                with open(os.path.join(HERE, f), encoding="utf-8") as schema:
                    c.executescript(schema.read())
        except Exception as e:
            print(f"{f} init failed:", e, flush=True)
    threading.Thread(target=refresh_stats, daemon=True).start()
    try:
        start_cover_worker()
    except Exception as e:
        print("cover worker failed:", e, flush=True)
    try:
        # Fill the rule34 tag-category cache slowly in the background. Post views
        # then resolve artist/character from SQLite instead of spending API calls.
        TC.ensure_table()
        TC.start_worker(max_pages=40)
    except Exception as e:
        print("tagcat worker failed:", e, flush=True)
    MC.reuse_connections()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
    srv.daemon_threads = True
    print(f"danbo on http://127.0.0.1:{PORT}  db={DB}  token={'set' if TOKEN else 'none'}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
