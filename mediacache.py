#!/usr/bin/env python3
"""Shared, bounded browsing cache and view history.

The favorites worker keeps permanent originals separately in favorite-media.
Keep cache-only favorites protected until the worker has a durable original.
"""
from contextlib import closing
from pathlib import Path
import re
import tempfile

import favorite_store as FS
import hashlib, json, os, sqlite3, threading, time, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("DANBO_DB", os.path.join(HERE, "danbooru.db"))
MEDIA = os.environ.get("DANBO_MEDIA", os.path.join(os.path.dirname(os.path.realpath(DB)), "media"))
CACHE_CAP = int(os.environ.get("DANBO_CACHE_CAP", 2 * 1024**3))
KINDS = {"thumb", "thumb720", "sample", "original"}
UA = "danbo-local-index/1.0"
MAX_ORIGINAL = 120 * 1024 * 1024      # don't hoard huge videos on a view
_inflight = set()
_lock = threading.Lock()


def _con():
    c = sqlite3.connect(DB, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    return c


def init():
    os.makedirs(MEDIA, exist_ok=True)
    c = _con()
    c.executescript(Path(HERE, "cache.sql").read_text(encoding="utf8"))
    c.close()


def _rel_path(kind, md5, ext):
    return os.path.join(kind, md5[0:2], md5[2:4], f"{md5}.{ext.lstrip('.')}")


def _cache_path(rel):
    root = Path(MEDIA).absolute()
    path = root / rel
    if (root.resolve() != root or path.resolve() != path or
            not path.is_relative_to(root) or path.is_relative_to(FS.ROOT) or
            not re.fullmatch(r"(thumb720|thumb|sample|original|ugoira)/[a-f0-9]{2}/[a-f0-9]{2}/[a-f0-9]{32}[.][a-zA-Z0-9]{1,10}",
                             Path(rel).as_posix())):
        raise ValueError("invalid cache path")
    return path


def local_path(post_id, kind, fallback_kinds=None):
    """Disk path for a cached kind, or None if not cached.

    `fallback_kinds` lets a missing sample fall back to the preserved original
    (or thumb), which is what keeps a deleted post's favourite still displaying.
    """
    kinds = [kind] + [k for k in (fallback_kinds or []) if k != kind]
    try:
        with closing(_con()) as c:
            for k in kinds:
                r = c.execute("SELECT path FROM media_cache WHERE post_id=? AND kind=?",
                              (post_id, k)).fetchone()
                if r:
                    path = _cache_path(r[0])
                    if path.is_file() and path.stat().st_size > 0:
                        return str(path)
    except (ValueError, OSError, sqlite3.Error):
        pass
    return None


def best_for(post_id):
    """Prefer original, then sample, then thumb — used when the CDN is gone."""
    return local_path(post_id, "original", ["sample", "thumb720", "thumb"])


def is_preserved(post_id):
    """True when this post is a favourite we committed to keeping."""
    try:
        c = _con()
        r = c.execute("SELECT 1 FROM preserved_favorites WHERE post_id=?",
                      (post_id,)).fetchone()
        c.close()
        return bool(r)
    except Exception:
        return False


def fetch_to_cache(post_id, kind, url, mime_hint=""):
    """Download url and record it. Returns (ok, bytes)."""
    if kind not in KINDS:
        return False, 0
    key = (post_id, kind)
    with _lock:
        if key in _inflight:
            return False, 0
        _inflight.add(key)
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Referer": "https://danbooru.donmai.us/"})
        with urllib.request.urlopen(req, timeout=60) as r:
            ctype = r.headers.get("Content-Type", mime_hint) or ""
            data = r.read(MAX_ORIGINAL + 1)
        if not data or len(data) > MAX_ORIGINAL:
            return False, 0
        m = re.search(r"([0-9a-f]{32})", url)
        stem = m.group(1) if m else hashlib.sha256(url.encode()).hexdigest()[:32]
        ext = os.path.splitext(url.split("?")[0])[1] or ".bin"
        if store(post_id, kind, stem, ext, data, ctype):
            return True, len(data)
        return False, 0
    except Exception:
        return False, 0
    finally:
        with _lock:
            _inflight.discard(key)


def cache_async(post_id, kind, url):
    """Fire-and-forget: never block the request path."""
    if not url or local_path(post_id, kind):
        return
    t = threading.Thread(target=fetch_to_cache, args=(post_id, kind, url), daemon=True)
    t.start()


def record_view(post_id, payload=None):
    """Bump view history; snapshot the payload for favourites."""
    try:
        now = int(time.time())
        c = _con()
        c.execute("INSERT INTO view_history(post_id,first_seen,last_seen,views) "
                  "VALUES (?,?,?,1) ON CONFLICT(post_id) DO UPDATE SET "
                  "last_seen=?, views=views+1", (post_id, now, now, now))
        fav = c.execute("SELECT 1 FROM favorites WHERE post_id=?", (post_id,)).fetchone()
        if fav and payload:
            c.execute("INSERT INTO preserved_favorites(post_id,fav_at,payload,media_kinds,complete) "
                      "VALUES (?,?,?,?,0) ON CONFLICT(post_id) DO UPDATE SET payload=excluded.payload",
                      (post_id, now, json.dumps(payload), ""))
        c.commit()
        c.close()
    except Exception:
        pass


def preserve_favorite(post_id, payload, urls):
    """Keep a favourite at the best quality we can: original, else sample, else thumb.

    Runs in the background — a favourite tap must return immediately.
    """
    def work():
        try:
            c = _con()
            c.execute("INSERT INTO preserved_favorites(post_id,fav_at,payload,media_kinds,complete) "
                      "VALUES (?,?,?,?,0) ON CONFLICT(post_id) DO UPDATE SET payload=excluded.payload",
                      (post_id, int(time.time()), json.dumps(payload), ""))
            c.commit()
            c.close()
        except Exception:
            pass
        kinds = []
        # prefer original for favourites (this is the copy that must survive)
        for kind in ("original", "sample", "thumb"):
            u = (urls or {}).get(kind)
            if not u:
                continue
            ok, n = fetch_to_cache(post_id, kind, u)
            if ok:
                kinds.append(kind)
            if kinds:            # one good copy is enough
                break
        try:
            c = _con()
            c.execute("UPDATE preserved_favorites SET media_kinds=?, complete=? WHERE post_id=?",
                      (",".join(kinds), 1 if kinds else 0, post_id))
            c.commit()
            c.close()
        except Exception:
            pass

    threading.Thread(target=work, daemon=True).start()


def history(limit=100):
    try:
        c = _con()
        rows = c.execute("SELECT post_id, first_seen, last_seen, views FROM view_history "
                         "ORDER BY last_seen DESC LIMIT ?", (limit,)).fetchall()
        c.close()
        return [{"id": r[0], "first": r[1], "last": r[2], "views": r[3]} for r in rows]
    except Exception:
        return []


def cache_stats():
    try:
        c = _con()
        n, b = c.execute("SELECT count(*), coalesce(sum(bytes),0) FROM media_cache").fetchone()
        favs = c.execute("SELECT count(*), coalesce(sum(complete),0) FROM preserved_favorites").fetchone()
        hist = c.execute("SELECT count(*) FROM view_history").fetchone()[0]
        c.close()
        return {"files": n, "bytes": b, "preserved_favorites": favs[0],
                "preserved_complete": favs[1], "history": hist}
    except Exception:
        return {"files": 0, "bytes": 0, "preserved_favorites": 0, "preserved_complete": 0, "history": 0}


def _trim(c, cap, dry_run=False):
    total = c.execute("SELECT coalesce(sum(bytes),0) FROM media_cache").fetchone()[0]
    out = dict(removed=0, bytes=0, total_before=total, total_after=total, cap=cap)
    if total <= cap:
        return out
    rows = c.execute("""
        SELECT m.post_id,m.kind,m.path,m.bytes,
               (p.post_id IS NOT NULL OR f.post_id IS NOT NULL)
        FROM media_cache m
        LEFT JOIN preserved_favorites p ON p.post_id=m.post_id
        LEFT JOIN favorites f ON f.post_id=m.post_id
        ORDER BY m.created_at,m.rowid""")
    for pid, kind, rel, size, favorite in rows:
        if out["total_after"] <= cap:
            break
        if favorite and kind != "ugoira" and not FS.local(pid, "original"):
            continue
        path = _cache_path(rel)
        if not dry_run:
            other = c.execute("SELECT 1 FROM media_cache WHERE path=? AND "
                              "(post_id!=? OR kind!=?) LIMIT 1", (rel, pid, kind)).fetchone()
            if not other:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    continue
            c.execute("DELETE FROM media_cache WHERE post_id=? AND kind=?", (pid, kind))
        out["removed"] += 1
        out["bytes"] += size
        out["total_after"] -= size
    return out


def store(post_id, kind, stem, ext, data, mime):
    """Serialize admission and FIFO eviction across both servers sharing the DB."""
    if not data or len(data) > min(MAX_ORIGINAL, CACHE_CAP):
        return False
    rel = _rel_path(kind, stem, ext)
    dest = _cache_path(rel)
    sha = hashlib.sha256(data).hexdigest()
    with closing(_con()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT path FROM media_cache WHERE post_id=? AND kind=?",
                        (post_id, kind)).fetchone()
        if row and _cache_path(row[0]).is_file():
            return True
        if c.execute("SELECT 1 FROM media_cache WHERE path=? LIMIT 1", (rel,)).fetchone() and dest.exists():
            return False
        c.execute("DELETE FROM media_cache WHERE post_id=? AND kind=?", (post_id, kind))
        budget = CACHE_CAP - len(data)
        if _trim(c, budget)["total_after"] > budget:
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        c.execute("INSERT INTO media_cache(post_id,kind,path,bytes,mime,sha256,created_at) "
                  "VALUES (?,?,?,?,?,?,?)", (post_id, kind, rel, len(data), mime, sha, int(time.time())))
        tmp = tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".part", delete=False)
        try:
            with tmp:
                tmp.write(data)
            os.replace(tmp.name, dest)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        try:
            c.commit()
        except sqlite3.Error:
            dest.unlink(missing_ok=True)
            raise
        return True


def evict(cap=None, dry_run=False):
    cap = CACHE_CAP if cap is None else cap
    try:
        with closing(_con()) as c, c:
            c.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
            return _trim(c, cap, dry_run)
    except Exception as e:
        return {"cap": cap, "error": str(e)}
