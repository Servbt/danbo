#!/usr/bin/env python3
"""danbo crawler — id-band based, resumable, rate-limit aware.

Design carried over from the earlier build's failures:
  * bands of BAND size; progress committed after every batch (mid-range resume)
  * fleet-wide cool-down on 429/challenge: ALL workers pause together
  * a band is only marked complete at the bottom of its window (no holes)
  * coverage recorded per band so holes are detectable, not silent
  * setsid-detached children in the launcher (see start.sh), never bare nohup
"""
import json, os, sqlite3, sys, time, threading, urllib.parse, urllib.request, urllib.error, random
import storageguard as SG

API = "https://danbooru.donmai.us/posts.json"
FIELDS = ("id,created_at,md5,file_ext,file_size,image_width,image_height,rating,"
          "score,fav_count,is_pending,is_deleted,source,tag_string")
BAND = int(os.environ.get("DANBO_BAND", "50000"))
LIMIT = 200
UA = "danbo-local-index/1.0 (personal archive)"

_db_path = os.environ.get("DANBO_DB", "/srv/hermes-workspace/danbo/danbooru.db")


# ---------------------------------------------------------------- cool-down
class Cooldown:
    """Shared across workers: when one is challenged, all pause together."""
    def __init__(self):
        self.until = 0.0
        self.step = 30.0
        self.lock = threading.Lock()

    def hit(self):
        with self.lock:
            self.until = max(self.until, time.time() + self.step)
            self.step = min(self.step * 2, 240.0)

    def ok(self):
        with self.lock:
            self.step = 30.0

    def wait(self):
        while True:
            with self.lock:
                left = self.until - time.time()
            if left <= 0:
                return
            time.sleep(min(left, 5))


COOL = Cooldown()


def fetch_range(lo, hi):
    """Fetch one window (lo, hi] newest-first. Returns list of post dicts."""
    url = f"{API}?limit={LIMIT}&tags={urllib.parse.quote(f'id:{lo}..{hi} order:id_desc')}&only={FIELDS}"
    for attempt in range(6):
        COOL.wait()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            raw = urllib.request.urlopen(req, timeout=60).read()
            COOL.ok()
            return json.loads(raw)
        except urllib.error.HTTPError as e:
            body = e.read()[:200]
            if e.code in (429, 503, 502, 520, 521, 522, 524):
                COOL.hit()
                time.sleep(random.uniform(1, 4))
                continue
            if e.code == 404:
                return []
            raise RuntimeError(f"HTTP {e.code}: {body!r}")
        except (json.JSONDecodeError, ValueError):
            # Cloudflare challenge page surfacing as a parse error — same treatment
            COOL.hit()
            time.sleep(random.uniform(1, 4))
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(min(2 ** attempt, 30))
    raise RuntimeError(f"gave up on {lo}..{hi} after retries")


def ts(iso):
    if not iso:
        return 0
    # 2026-11-13T11:16:34.989-05:00
    s = iso.replace("Z", "+00:00")
    try:
        import datetime as dt
        return int(dt.datetime.fromisoformat(s).timestamp())
    except Exception:
        return 0


def connect():
    c = sqlite3.connect(_db_path, timeout=60, isolation_level=None)
    c.execute("PRAGMA journal_mode=WAL")   # set once here, never per-worker mid-flight
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA temp_store=MEMORY")
    c.execute("PRAGMA cache_size=-65536")
    return c


def post_rows(posts):
    return [(
        p.get("id"), ts(p.get("created_at")), p.get("md5"), p.get("file_ext"),
        p.get("file_size"), p.get("image_width"), p.get("image_height"),
        p.get("rating"), p.get("score") or 0, p.get("fav_count") or 0,
        1 if p.get("is_pending") else 0, 1 if p.get("is_deleted") else 0,
        (p.get("source") or "")[:512], p.get("tag_string") or "",
    ) for p in posts if p.get("id")]


def upsert(c, posts):
    rows = post_rows(posts)
    if not rows:
        return 0
    # Storage guard runs BEFORE any transaction opens, so a refusal leaves no
    # work in flight and the caller can stop cleanly and resume later.
    SG.require_safe(c)
    c.execute("BEGIN IMMEDIATE")
    try:
        # A real UPDATE fires posts_au, which removes the old FTS terms before
        # inserting the new ones. REPLACE skips the DELETE trigger unless
        # recursive_triggers is enabled and can leave stale search entries.
        c.executemany(
            "INSERT INTO posts "
            "(id,created_at,md5,ext,size,w,h,rating,score,favs,pending,deleted,source,tags) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "created_at=excluded.created_at,md5=excluded.md5,ext=excluded.ext,"
            "size=excluded.size,w=excluded.w,h=excluded.h,rating=excluded.rating,"
            "score=excluded.score,favs=excluded.favs,pending=excluded.pending,"
            "deleted=excluded.deleted,source=excluded.source,tags=excluded.tags",
            rows,
        )
        c.execute("COMMIT")
    except BaseException:
        if c.in_transaction:
            c.rollback()
        raise
    return len(rows)


def crawl_band(c, lo, hi):
    """Newest-first through (lo, hi]; commit progress after every batch."""
    cur = hi
    fetched = 0
    while cur > lo:
        batch = fetch_range(lo, cur)
        if not batch:
            break
        n = upsert(c, batch)
        fetched += n
        lowest = min(p["id"] for p in batch)
        c.execute("INSERT INTO coverage(band_lo,fetched,last_id,complete,updated_at) VALUES (?,?,?,0,?) "
                  "ON CONFLICT(band_lo) DO UPDATE SET fetched=coverage.fetched+?, last_id=?, updated_at=?",
                  (lo, n, lowest, int(time.time()), n, lowest, int(time.time())))
        if len(batch) < LIMIT:
            break                      # short page = window exhausted
        nxt = lowest - 1
        if nxt >= cur:
            break
        cur = nxt
    c.execute("UPDATE coverage SET complete=1, updated_at=? WHERE band_lo=?", (int(time.time()), lo))
    return fetched


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "crawl"
    if mode == "crawl" and len(sys.argv) <= 2 and os.environ.get("DANBO_LO", "1") == "1" and BAND == 50000:
        from topup import main as sync_all
        return sync_all([])
    c = connect()
    if mode == "init":
        c.executescript(open(os.path.join(os.path.dirname(__file__), "schema.sql")).read())
        print("schema ready:", _db_path)
        return
    if mode == "crawl":
        hi = int(sys.argv[2]) if len(sys.argv) > 2 else int(
            json.loads(urllib.request.urlopen(
                urllib.request.Request(f"{API}?limit=1&tags=order:id_desc", headers={"User-Agent": UA}),
                timeout=30).read())[0]["id"])
        lo_bound = int(os.environ.get("DANBO_LO", "1"))
        bands = [(b, min(b + BAND - 1, hi)) for b in range(lo_bound, hi + 1, BAND)]
        done = {r[0] for r in c.execute("SELECT band_lo FROM coverage WHERE complete=1")}
        todo = [(lo, h) for lo, h in bands if lo not in done]
        print(f"target max id {hi}; {len(bands)} bands; {len(todo)} to do", flush=True)
        t0 = time.time(); total = 0
        for i, (lo, h) in enumerate(todo, 1):
            n = crawl_band(c, lo, h)
            total += n
            el = time.time() - t0
            rate = total / el if el else 0
            print(f"[{i}/{len(todo)}] band {lo}-{h}: +{n} (total {total}, {rate:.0f}/s)", flush=True)
        print(f"done: {total} posts in {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
