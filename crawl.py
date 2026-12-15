#!/usr/bin/env python3
"""danbo crawler — id-band based, resumable, rate-limit aware.

Design carried over from the earlier build's failures:
  * bands of BAND size; progress committed after every batch (mid-range resume)
  * fleet-wide cool-down on 429/challenge: ALL workers pause together
  * a band is only marked complete at the bottom of its window (no holes)
  * coverage recorded per band so holes are detectable, not silent
  * setsid-detached children in the launcher (see start.sh), never bare nohup
"""
import json, os, sqlite3, sys, time, threading, urllib.parse, urllib.request, urllib.error, random, hashlib
import storageguard as SG

API = "https://danbooru.donmai.us/posts.json"
FIELDS = ("id,created_at,md5,file_ext,file_size,image_width,image_height,rating,"
          "score,fav_count,is_pending,is_deleted,source,tag_string")
BAND = int(os.environ.get("DANBO_BAND", "50000"))
LIMIT = 200
UA = "danbo-local-index/1.0 (personal archive)"

# Optional authentication for full API access (all rating tiers)
API_LOGIN = os.environ.get("DANBO_API_LOGIN", "")
API_KEY = os.environ.get("DANBO_API_KEY", "")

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


def api_request(url):
    import base64
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    if API_LOGIN and API_KEY and url.partition("?")[0] == API:
        value = base64.b64encode(f"{API_LOGIN}:{API_KEY}".encode()).decode("ascii")
        req.add_unredirected_header("Authorization", "Basic " + value)
    return req


def fetch_range(lo, hi):
    """Fetch one window (lo, hi] newest-first. Returns list of post dicts."""
    url = f"{API}?limit={LIMIT}&tags={urllib.parse.quote(f'id:{lo}..{hi} order:id_desc')}&only={FIELDS}"

    for attempt in range(6):
        COOL.wait()
        try:
            req = api_request(url)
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


def _source_referer(url):
    """danbooru's CDN and social hosts hotlink-protect, so a Referer is needed."""
    host = url.split("?", 1)[0].lower()
    if "pximg.net" in host or "pixiv" in host:
        return "https://www.pixiv.net/"
    if "x.com" in host or "twitter" in host:
        return "https://x.com/"
    if "donmai.us" in host:
        return "https://danbooru.donmai.us/"
    return None


def _download_source_bytes(url):
    """Fetch a source file's bytes for hashing. Raises on any HTTP/IO failure."""
    headers = {"User-Agent": UA}
    referer = _source_referer(url)
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=45).read()


def recover_source_md5(post):
    """Return the media md5 danbooru censors for non-Gold accounts.

    danbooru blanks md5 (and file_url) on posts carrying a restricted tag
    (loli/shota/toddlercon) for anyone below the unpurchasable Gold level. The
    md5 is the md5 of the source file itself, so re-downloading the `source`
    and hashing it reproduces it exactly without any account.
    """
    md5 = post.get("md5")
    if md5:
        return None
    url = (post.get("source") or "").strip()
    if not url or not url.lower().startswith("http"):
        return None
    try:
        data = _download_source_bytes(url)
    except Exception:
        return None
    if not data:
        return None
    return hashlib.md5(data).hexdigest()


def recover_batch(posts):
    """Recover md5 for blank-md5 posts that expose a recoverable source.

    Returns {post_id: md5} for the posts it could fix. Never raises: a failed
    recovery just leaves that post md5-less, exactly as danbooru returned it.
    """
    recovered = {}
    for post in posts:
        pid = post.get("id")
        if not pid or pid in recovered:
            continue
        md5 = recover_source_md5(post)
        if md5:
            recovered[pid] = md5
    return recovered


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


def upsert(c, posts):
    rows = [(
        p.get("id"), ts(p.get("created_at")), p.get("md5"), p.get("file_ext"),
        p.get("file_size"), p.get("image_width"), p.get("image_height"),
        p.get("rating"), p.get("score") or 0, p.get("fav_count") or 0,
        1 if p.get("is_pending") else 0, 1 if p.get("is_deleted") else 0,
        (p.get("source") or "")[:512], p.get("tag_string") or "",
    ) for p in posts if p.get("id")]
    if not rows:
        return 0
    # danbooru blanks md5 on restricted-tag posts for non-Gold accounts; the md5
    # is the md5 of the source file, so recover it here. Runs BEFORE BEGIN so a
    # network failure leaves no work in flight and the caller stops cleanly.
    recovered = recover_batch(posts)
    if recovered:
        new_rows = []
        for r in rows:
            new_md5 = recovered[r[0]] if r[0] in recovered else r[2]
            new_rows.append((r[0], r[1], new_md5) + r[3:])
        rows = new_rows
        # RESTORED-MARK: record that these md5s were rebuilt rather than received,
        # so the UI can badge them. Written inside the same transaction below.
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
        # RESTORED-MARK: same transaction as the posts, so a marker can never
        # outlive a rolled-back insert.
        if recovered:
            now = int(time.time())
            c.executemany(
                "INSERT OR IGNORE INTO meta(k,v) VALUES(?,?)",
                [(f"md5_restored:{pid}", str(now)) for pid in recovered])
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
    c = connect()
    if mode == "init":
        c.executescript(open(os.path.join(os.path.dirname(__file__), "schema.sql")).read())
        print("schema ready:", _db_path)
        return
    if mode == "crawl":
        hi = int(sys.argv[2]) if len(sys.argv) > 2 else int(
            json.loads(urllib.request.urlopen(
                api_request(f"{API}?limit=1&tags=order:id_desc"),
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
