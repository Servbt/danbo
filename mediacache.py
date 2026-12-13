#!/usr/bin/env python3
"""Local media cache + view history + favourite preservation.

The archive holds metadata only, so every image/video is fetched live from
cdn.donmai.us. If Danbooru deletes a post those URLs die and the media is gone.
This keeps a copy of anything actually viewed, keeps favourites at the best
quality available, and records viewing history.

Design notes:
  * Files live under media/<kind>/<xx>/<yy>/<md5>.<ext> so the directory tree
    never grows into one giant folder.
  * Cache-on-view never blocks the response: if the file is missing it is
    fetched in the background and the user is served straight from the CDN.
  * Favourites are preserved even if the post row is pruned: the payload is
    snapshotted into preserved_favorites.
  * Nothing here ever deletes a favourite or a follow.
"""
import hashlib, json, os, sqlite3, threading, time, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
MEDIA = os.environ.get("DANBO_MEDIA", os.path.join(HERE, "media"))
DB = os.environ.get("DANBO_DB", os.path.join(HERE, "danbooru.db"))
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
    c.executescript(open(os.path.join(HERE, "cache.sql")).read())
    c.close()


def _rel_path(kind, md5, ext):
    return os.path.join(kind, md5[0:2], md5[2:4], f"{md5}.{ext.lstrip('.')}")


def local_path(post_id, kind, fallback_kinds=None):
    """Disk path for a cached kind, or None if not cached.

    `fallback_kinds` lets a missing sample fall back to the preserved original
    (or thumb), which is what keeps a deleted post's favourite still displaying.
    """
    kinds = [kind] + [k for k in (fallback_kinds or []) if k != kind]
    try:
        c = _con()
        for k in kinds:
            r = c.execute("SELECT path FROM media_cache WHERE post_id=? AND kind=?",
                          (post_id, k)).fetchone()
            if not r:
                continue
            p = os.path.join(MEDIA, r[0])
            if os.path.exists(p) and os.path.getsize(p) > 0:
                c.close()
                return p
        c.close()
        return None
    except Exception:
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
        md5 = hashlib.md5(url.encode()).hexdigest() if "md5=" not in url else url.split("md5=")[1]
        # derive a stable name from the url's own md5 when present
        import re
        m = re.search(r"([0-9a-f]{32})", url)
        stem = m.group(1) if m else hashlib.sha256(url.encode()).hexdigest()[:32]
        ext = os.path.splitext(url.split("?")[0])[1] or ".bin"
        rel = _rel_path(kind, stem, ext[1:])
        dest = os.path.join(MEDIA, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        tmp = dest + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
        sha = hashlib.sha256(data).hexdigest()
        c = _con()
        c.execute("INSERT INTO media_cache(post_id,kind,path,bytes,mime,sha256,created_at) "
                  "VALUES (?,?,?,?,?,?,?) ON CONFLICT(post_id,kind) DO UPDATE SET "
                  "path=excluded.path, bytes=excluded.bytes, mime=excluded.mime, "
                  "sha256=excluded.sha256, created_at=excluded.created_at",
                  (post_id, kind, rel, len(data), ctype, sha, int(time.time())))
        c.commit()
        c.close()
        evict_if_needed()
        return True, len(data)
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

# ------------------------------------------------------------------ eviction
# First-in-first-out by the time the file was cached, capped by total bytes.
# Deliberate policy: FIFO, not LRU (the owner asked for first-in-last-out), so
# old rows go before recent ones regardless of how often they're re-read.
# EXEMPTIONS: a preserved favourite is never evicted — that copy is the whole
# point of favouriting, and losing it silently would be a data loss.
CACHE_CAP = int(os.environ.get("DANBO_CACHE_CAP", str(8 * 1024 ** 3)))  # 8 GB


def evict(cap=None, dry_run=False):
    cap = cap or CACHE_CAP
    out = {"removed": 0, "bytes": 0, "total_before": 0, "total_after": 0, "cap": cap}
    try:
        c = _con()
        total = c.execute("SELECT coalesce(sum(bytes),0) FROM media_cache").fetchone()[0]
        out["total_before"] = total
        if total <= cap:
            out["total_after"] = total
            c.close()
            return out
        # oldest first, skipping anything belonging to a preserved favourite
        rows = c.execute(
            "SELECT m.post_id, m.kind, m.path, m.bytes FROM media_cache m "
            "LEFT JOIN preserved_favorites p ON p.post_id = m.post_id "
            "WHERE p.post_id IS NULL "
            "ORDER BY m.created_at ASC, m.post_id ASC").fetchall()
        freed = 0
        for post_id, kind, rel, nbytes in rows:
            if total - freed <= cap:
                break
            p = os.path.join(MEDIA, rel)
            if not dry_run:
                try:
                    os.remove(p)
                except FileNotFoundError:
                    pass
                except OSError:
                    continue
                c.execute("DELETE FROM media_cache WHERE post_id=? AND kind=?", (post_id, kind))
            freed += nbytes
            out["removed"] += 1
        if not dry_run:
            c.commit()
        out["bytes"] = freed
        out["total_after"] = total - freed
        c.close()
    except Exception as e:
        out["error"] = str(e)
    return out


def evict_if_needed():
    """Called after a cache write; cheap no-op while under the cap."""
    try:
        c = _con()
        total = c.execute("SELECT coalesce(sum(bytes),0) FROM media_cache").fetchone()[0]
        c.close()
        if total > CACHE_CAP:
            return evict()
    except Exception:
        pass
    return None
