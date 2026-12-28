"""One resumable, status-only pass over supported missing Danbooru posts.

Run with python3 source_audit.py /path/to/danbooru.db as the gallery user.
The catalog and media stores are read-only. Only the separate audit DB changes.
"""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import closing
from pathlib import Path
from http.client import HTTPException
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict

import crawl

STATE = Path.home() / ".local/state/danbo-source-audit"
_local = threading.local()
_lock = threading.Lock()
_due = {}
_open = crawl.source_opener


def pace(host):
    while True:
        with _lock:
            now = time.monotonic()
            delay = max(_due.get(host, 0), _due.get("*", 0)) - now
            if delay <= 0:
                _due[host] = now + 1
                _due["*"] = now + .4
                return
        time.sleep(delay)


class Paced:
    """Apply the same limits to discovery APIs and media probes."""
    def open(self, req, timeout):
        host = urllib.parse.urlsplit(req.full_url).hostname
        pace(host)
        try:
            return _open().open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            _local.error = exc.code
            if exc.code in (429, 503):
                seconds = exc.headers.get("Retry-After", "")
                pause = max(120, int(seconds)) if seconds.isdigit() else 120
                with _lock:
                    _due[host] = max(_due[host], time.monotonic()+pause)
            raise
        except (OSError, HTTPException):
            _local.error = 0
            raise


def signature(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data[4:8] == b"ftyp":
        return "mp4"
    if data.startswith(b"\x1aE\xdf\xa3"):
        return "webm"
    if data.startswith(b"PK\x03\x04"):
        return "zip"


def probe(url, preview):
    _local.length = None
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in crawl._MEDIA_HOSTS:
        return "unresolved", None
    req = urllib.request.Request(url, headers={"User-Agent": crawl.UA,
        "Referer": crawl._MEDIA_HOSTS[parts.netloc], "Range": "bytes=0-63"})
    try:
        with Paced().open(req, timeout=10) as res:
            header = res.read(64)
            kind = signature(header)
            mime = res.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if preview and crawl.mislabeled_fantia_jpeg(url, mime, header):
                mime = "image/jpeg"
            if (res.status not in (200, 206) or not kind or
                    mime not in (crawl._MEDIA_TYPES[kind], "application/octet-stream")
                    or (preview and kind not in ("jpg","png","gif","webp"))):
                return "unresolved", res.status
            _local.url = url
            total = (res.headers.get("Content-Range", "").partition("/")[2] if res.status == 206
                     else res.headers.get("Content-Length", ""))
            if total.isdigit():
                _local.length = int(total)
            return ("preview_only" if preview else "available"), res.status
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code in (404,410):
            return "missing", exc.code
        return failure(exc.code)


def failure(code):
    if code in (401,403,451):
        return "blocked", code
    if code in (0,408,429) or (code and code >= 500):
        return "temporary", code or None
    return "unresolved", code


_albums = OrderedDict()


def check_album(items, size):
    """Compare total byte counts from small probes. Never select by album order."""
    if not size or not 2 <= len(items) <= 12:
        return "unresolved", None
    key = tuple(url for url, _ in items)
    def fetch():
        lengths = []
        for url in key:
            status, code = probe(url, False)
            if status != "available" or not _local.length:
                return ()
            lengths.append((_local.length, code))
        return tuple(lengths)
    lengths = crawl._cached_lookup(key, fetch, False, cache=_albums)
    _local.url = _local.poster = None
    matches = [(pair, code) for pair, (length, code) in zip(items, lengths) if length == size]
    if len(matches) != 1:
        return failure(_local.error)
    (_local.url, _local.poster), code = matches[0]
    return "available", code


def check(row):
    source, ext, w, h, size = row
    source = (source or "").strip()
    ext = crawl._format(ext)
    _local.error = None
    try:
        copy = crawl.source_copy(source, ext, w, h, size=size)
        if copy:
            return probe(copy[1], False)
        page = crawl.public_page(source)
        ref = crawl.attachment_ref(source)
        if ref or (page and ".fanbox.cc/" in page[0]):
            files = crawl.attachment_files(ref) if ref else crawl.fanbox_files(page)
            files = crawl.matching_files(files, ext, w, h)
            matches = [f for f in files if size and f[3] == size]
            if len(matches) == 1:
                return probe(matches[0][0], False)
            if len(files) > 1:
                result = check_album([(f[0], None) for f in files], size)
                if result[0] == "available":
                    return result
            if ref:
                return failure(_local.error)
        if page:
            images = crawl.page_images(page)
            if len(images) == 1:
                return probe(images[0], not page[2])
            if page[2] and len(images) > 1:
                return check_album([(url, None) for url in images], size)
            return failure(_local.error)
        if crawl._X_STATUS.match(source):
            media = crawl.x_display(source, ext, w, h)
            if not media:
                candidates = crawl.x_candidates(source, ext, cached_only=True)
                if len(candidates) > 1:
                    return check_album([(url, poster) for url, poster, _, _ in candidates], size)
                return failure(_local.error)
            _local.poster = media[1]
            result = probe(media[0], False)
            if result[0] == "missing" and media[1]:
                return probe(media[1], True)
            return result
        url = next(crawl._source_urls(source, ext), None)
        if url:
            return probe(url, False)
        preview = crawl.public_preview(source)
        return probe(preview, True) if preview else failure(_local.error)
    except (OSError, HTTPException):
        return "temporary", None
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return "unresolved", None


def check_with_route(row):
    _local.url = _local.poster = None
    status, code = check(row)
    url = _local.url
    # Direct files are already in the catalog. Keep only the resolved pointer
    # for indirect links, never response bodies or request headers.
    if crawl.direct_image(row[0].strip()):
        url = None
    poster = _local.poster if url and status == "available" else None
    return status, code, crawl.audit_key(*row), url, poster


def readonly(path):
    return sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=20)


def state():
    return sqlite3.connect(STATE / "results.db", timeout=30, isolation_level="DEFERRED")


def discover(path):
    """Checkpoint the cursor and each batch together. Never hold a catalog read during HTTP."""
    with closing(readonly(path)) as db, closing(state()) as out:
        end = out.execute("SELECT remaining_through_id FROM progress").fetchone()[0]
        if not end:
            return
        archive = path.parent / "favorite-media"
        saved = set()
        if (archive/"archive.db").exists():
            with closing(readonly(archive/"archive.db")) as a:
                for uid, name in a.execute("SELECT uid,filename FROM archive WHERE filename IS NOT NULL"):
                    if str(uid).isdigit() and name and (archive/name).is_file():
                        saved.add(int(uid))
        cached = {str(key) for key, rel in db.execute(
            "SELECT post_id,path FROM media_cache WHERE kind IN ('original','sample')")
            if (path.parent/"media"/rel).is_file()}
        while end:
            low = max(0, end-50000)
            batch = []
            for pid, source in db.execute("SELECT id,source FROM posts WHERE id>? AND id<=? "
                                          "AND coalesce(md5,'')=''", (low,end)):
                source = (source or "").strip()
                if pid in saved or str(pid) in cached or not crawl.supported_source(source):
                    continue
                direct = crawl.direct_image(source)
                if direct and "preview-"+crawl.preview_stem(direct[1]) in cached:
                    continue
                batch.append((pid,))
            with out:
                out.executemany("INSERT OR IGNORE INTO results(id) VALUES(?)", batch)
                out.execute("UPDATE progress SET remaining_through_id=?", (low,))
            end = low



def run(path):
    crawl.source_opener = Paced
    with closing(readonly(path)) as db, closing(state()) as out:
        out.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS progress(started_at INTEGER,remaining_through_id INTEGER,finished_at INTEGER);
            CREATE TABLE IF NOT EXISTS results(id INTEGER PRIMARY KEY,status TEXT DEFAULT 'queued',
                checked_at INTEGER,http_code INTEGER,attempts INTEGER DEFAULT 0,next_try INTEGER DEFAULT 0);
            CREATE INDEX IF NOT EXISTS queue ON results(next_try,id DESC);
            CREATE INDEX IF NOT EXISTS counts ON results(status);
            CREATE TABLE IF NOT EXISTS routes(id INTEGER PRIMARY KEY,source_key BLOB,url TEXT,poster TEXT);
        """)
        if not out.execute("SELECT 1 FROM progress").fetchone():
            with out:
                out.execute("INSERT INTO progress VALUES(?,?,NULL)",
                            (int(time.time()),db.execute("SELECT max(id) FROM posts").fetchone()[0]))
        with ThreadPoolExecutor(1) as scanner, ThreadPoolExecutor(3) as probes:
            scan = scanner.submit(discover, path)
            pending = {}
            while True:
                if scan.done():
                    scan.result()
                if len(pending) < 3:
                    rows = out.execute("SELECT id,attempts FROM results WHERE next_try<=? "
                                       "ORDER BY next_try,id DESC LIMIT 6", (int(time.time()),)).fetchall()
                    for pid, attempts in rows:
                        if pid in pending.values():
                            continue
                        row = db.execute("SELECT source,ext,w,h,size FROM posts WHERE id=? "
                                         "AND coalesce(md5,'')=''", (pid,)).fetchone()
                        if not row or not crawl.supported_source((row[0] or "").strip()):
                            with out:
                                out.execute("UPDATE results SET status='skipped',next_try=NULL WHERE id=?", (pid,))
                            continue
                        pending[probes.submit(check_with_route, row)] = pid
                        if len(pending) == 3:
                            break
                if not pending:
                    due = out.execute("SELECT min(next_try) FROM results").fetchone()[0]
                    if due is None and scan.done():
                        scan.result()
                        if out.execute("SELECT 1 FROM results WHERE next_try IS NOT NULL LIMIT 1").fetchone():
                            continue
                        with out:
                            out.execute("UPDATE progress SET finished_at=coalesce(finished_at,?)", (int(time.time()),))
                        return
                    time.sleep(1 if not due else min(30,max(1,due-time.time())))
                    continue
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                with out:
                    for task in done:
                        status, code, key, url, poster = task.result()
                        out.execute("INSERT OR REPLACE INTO routes VALUES(?,?,?,?)",
                                    (pending[task], key, url, poster))
                        now = int(time.time())
                        out.execute("""UPDATE results SET status=?,http_code=?,checked_at=?,
                            next_try=CASE WHEN ?='temporary' AND attempts<2 THEN ?+900*(attempts+1) END,
                            attempts=attempts+1 WHERE id=?""", (status,code,now,status,now,pending.pop(task)))


if __name__ == "__main__":
    import fcntl
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE/"lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(Path(sys.argv[1]).resolve(strict=True))
