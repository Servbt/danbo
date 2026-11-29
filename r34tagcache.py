"""Persistent cache of rule34 tag categories.

Why this exists: rule34 reports a tag's type (artist/copyright/character/meta)
only on its tag endpoint, never in post results. Resolving a post's ~50-100 tags
one request at a time is impossible inside the API's 60 requests/minute limit —
an attempt to do so either starved the feature (92 of 100 tags left as
'general') or got the whole site rate-limited with a 429.

So categories are harvested in bulk into a local table instead:
  - the tag endpoint returns 1000 tags per request when unfiltered
  - a background worker walks those pages slowly and stores what it finds
  - post views then resolve categories from SQLite, costing no API calls

A tag that is genuinely unknown stays 'general', which is the same answer
rule34 gives for tags it has no type for.
"""

import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request

BASE = "https://api.rule34.xxx/index.php"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")

TAG_TYPES = {0: "general", 1: "artist", 3: "copyright", 4: "character",
             5: "meta", 6: "deprecated"}

# Same set used by rule34.py for file/format tags that rule34 files as general
# but Danbooru treats as meta. Kept here so cache reads apply it too.
MEDIA_TAGS = {
    "animated", "video", "sound", "audio", "webm", "mp4", "gif", "flash",
    "2d_animation", "3d_animation", "animated_gif", "sound_effects",
    "no_sound", "silent", "loop", "highres", "absurdres", "lowres",
    "transparent_background", "commentary", "commentary_request",
    "translation_request", "english_commentary", "japanese_commentary",
    "artist_logo", "artist_name", "watermark", "oeis", "restricted_palette",
}

_LOCK = threading.Lock()
_WORKER = {"started": False, "pid": 0, "done": False}
_STATE = {"rows": 0, "pages": 0, "last_error": ""}


def db_path():
    return os.environ.get("DANBO_DB") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "danbooru.db")


def _creds():
    k = (os.environ.get("RULE34_API_KEY") or "").strip()
    u = (os.environ.get("RULE34_USER_ID") or "").strip()
    return k, u


def ensure_table(con=None):
    own = con is None
    if own:
        con = sqlite3.connect(db_path(), timeout=20)
    con.execute(
        "CREATE TABLE IF NOT EXISTS r34_tagcat("
        " name TEXT PRIMARY KEY, cat TEXT NOT NULL, count INTEGER, seen INTEGER)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_r34cat_cat ON r34_tagcat(cat)")
    if own:
        con.commit()
        con.close()


def lookup(names):
    """Category per tag name from the LOCAL cache only. No API calls."""
    if not names:
        return {}
    out = {}
    try:
        con = sqlite3.connect(db_path(), timeout=20)
        try:
            uniq = list(dict.fromkeys(n for n in names if n))
            for i in range(0, len(uniq), 400):
                chunk = uniq[i:i + 400]
                q = ("SELECT name, cat FROM r34_tagcat WHERE name IN ("
                     + ",".join("?" * len(chunk)) + ")")
                for name, cat in con.execute(q, chunk):
                    out[name] = cat
        finally:
            con.close()
    except Exception:
        pass

    resolved = {}
    for n in names:
        cat = out.get(n, "general")
        if cat == "general" and n.lower() in MEDIA_TAGS:
            cat = "meta"
        resolved[n] = cat
    return resolved


# TARGETED: bulk pages are id-ordered and will not contain a given post's tags.
# Fill the specific gaps the UI asked for, bounded per call and rate-limited.
_SLOTS = []
_SLOT_PER_MIN = 25   # gap-fills per minute; leaves room for search
_RECENT_MISS = {}       # name -> monotonic time of last unsuccessful lookup


def _allow():
    now = time.time()
    while _SLOTS and _SLOTS[0] < now - 60:
        _SLOTS.pop(0)
    if len(_SLOTS) >= _SLOT_PER_MIN:
        return False
    _SLOTS.append(now)
    return True


def _fetch_one(name, timeout=15):
    k, u = _creds()
    q = urllib.parse.urlencode([
        ("page", "dapi"), ("s", "tag"), ("q", "index"),
        ("limit", 1), ("name", name),
        ("api_key", k), ("user_id", u)])
    req = urllib.request.Request(BASE + "?" + q, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read().decode("utf-8", "replace")
    m = re.search(r'<tag type="(\d+)"[^>]*name="([^"]+)"', text)
    if not m:
        return None
    return TAG_TYPES.get(int(m.group(1)), "general")


def resolve(names, max_lookups=8, retry_after=600):
    """Cache lookup, then fill at most max_lookups gaps from the API.

    Names that already missed recently are not retried, so a popular page of
    unknown tags cannot burn the budget every time it is opened.
    """
    found = lookup(names)
    missing = [n for n in dict.fromkeys(names)
               if n and found.get(n, "general") == "general"
               and n not in MEDIA_TAGS
               and (time.time() - _RECENT_MISS.get(n, 0)) > retry_after]
    # prefer short, unusual tokens: those are the identity tags far more often
    missing.sort(key=lambda n: (len(n), n))
    done = 0
    for name in missing:
        if done >= max_lookups or not _allow():
            break
        try:
            cat = _fetch_one(name)
        except Exception:
            _RECENT_MISS[name] = time.time()
            continue
        done += 1
        if cat is None:
            _RECENT_MISS[name] = time.time()
            continue
        found[name] = cat
        try:
            con = sqlite3.connect(db_path(), timeout=20)
            try:
                con.execute(
                    "INSERT INTO r34_tagcat(name, cat, count, seen) VALUES(?,?,?,?) "
                    "ON CONFLICT(name) DO UPDATE SET cat=excluded.cat, seen=excluded.seen",
                    (name, cat, 0, int(time.time())))
                con.commit()
            finally:
                con.close()
        except Exception:
            pass
    for n in names:
        if found.get(n) == "general" and n.lower() in MEDIA_TAGS:
            found[n] = "meta"
    return found


def _harvest_page(pid, timeout=25):
    k, u = _creds()
    if not k or not u:
        raise RuntimeError("RULE34_API_KEY / RULE34_USER_ID not configured")
    q = urllib.parse.urlencode([
        ("page", "dapi"), ("s", "tag"), ("q", "index"),
        ("limit", 1000), ("pid", pid),
        ("api_key", k), ("user_id", u)])
    req = urllib.request.Request(BASE + "?" + q, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read().decode("utf-8", "replace")
    rows = []
    for m in re.finditer(
            r'<tag type="(\d+)"[^>]*count="(\d+)"[^>]*name="([^"]+)"', text):
        rows.append((m.group(3), TAG_TYPES.get(int(m.group(1)), "general"),
                     int(m.group(2))))
    return rows


def harvest(max_pages=60, delay=1.2, stop_on_empty=True):
    """Walk tag pages slowly, storing what we find. Safe to run repeatedly.

    Default delay keeps this near 50 requests/minute, under the 60/min ceiling,
    and it is a background job rather than something a request waits on.
    """
    ensure_table()
    now = int(time.time())
    seen_total = 0
    for n in range(max_pages):
        pid = _WORKER["pid"]
        try:
            rows = _harvest_page(pid)
        except Exception as e:
            _STATE["last_error"] = str(e)
            _STATE["done"] = True
            return _STATE
        if not rows:
            if stop_on_empty:
                _WORKER["done"] = True
                _STATE["done"] = True
            return _STATE
        con = sqlite3.connect(db_path(), timeout=30)
        try:
            con.executemany(
                "INSERT INTO r34_tagcat(name, cat, count, seen) VALUES(?,?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET cat=excluded.cat, "
                "count=excluded.count, seen=excluded.seen",
                [(r[0], r[1], r[2], now) for r in rows])
            con.commit()
        finally:
            con.close()
        seen_total += len(rows)
        _WORKER["pid"] = pid + 1
        _STATE["rows"] = seen_total
        _STATE["pages"] = n + 1
        time.sleep(delay)
    return _STATE


def start_worker(max_pages=60):
    """Kick the harvester off in the background (once per process)."""
    with _LOCK:
        if _WORKER["started"]:
            return False
        _WORKER["started"] = True

    def run():
        try:
            harvest(max_pages=max_pages)
        except Exception as e:
            _STATE["last_error"] = str(e)

    threading.Thread(target=run, name="r34-tagcat", daemon=True).start()
    return True


def stats():
    try:
        con = sqlite3.connect(db_path(), timeout=10)
        try:
            total = con.execute("SELECT count(*) FROM r34_tagcat").fetchone()[0]
            by = dict(con.execute(
                "SELECT cat, count(*) FROM r34_tagcat GROUP BY cat"))
        finally:
            con.close()
        return {"cached": total, "by_category": by, "harvest": _STATE}
    except Exception as e:
        return {"cached": 0, "error": str(e), "harvest": _STATE}
