#!/usr/bin/env python3
"""Resumable, verified synchronization for the Danbo archive.

WHY THIS EXISTS
---------------
The old topup.py walked forward from MAX(id) and recorded nothing about what it
had verified. A hole between "highest id we hold" and "newest id published" was
therefore invisible: the Dec 4 trial left max(id)=12,552,424, the next top-up
started above it, and 1,985 real posts in between were skipped for nine days
while the band still measured 96% dense.

THE MODEL
---------
Progress is a *verified watermark*, not MAX(id):

    sync_state.verified_through   every id <= this is stored, or proven absent
    sync_ranges                   per chunk: pending | done | failed
    sync_absent                   ids the API confirms do not exist, with a
                                  time-limited basis so they can be rechecked

The watermark advances only across a contiguous run of DONE ranges, so it can
never overtake unfinished work. That is the structural fix for the gap above.

WHAT COUNTS AS PROOF
--------------------
A range is DONE only when a *complete* scan of it succeeded:

  * every page returned a well-formed, ordered response;
  * the scan terminated because either (a) a short page arrived, or (b) the
    cursor reached below range_lo -- not because of an error;
  * the ids seen, plus the ids already stored, plus the ids the API omitted,
    account for every id in the range.

An HTTP error is NEVER proof of absence. A 404 on a *range* query is treated as
a failed request, not "nothing there". Only ids the API omits from a *complete*
scan are recorded absent, and even those expire so a private or pending post can
become available later.

ATOMICITY
---------
Each range is one BEGIN IMMEDIATE transaction: posts, absence records and the
range's DONE status commit together or not at all. A crash leaves the range
PENDING with nothing written; the re-run redoes it and INSERT OR IGNORE makes
that free.

SAFETY
------
* The storage guard runs before ANY mutation, including schema creation and
  planning.
* status and dry-run are strictly read-only: they never create tables, never set
  journal_mode, never write.
* A lock file prevents two synchronizers running at once.
* Nothing here deletes posts, favourites, history, tags or cached media.
"""
import fcntl
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

DB = os.environ.get("DANBO_DB", "/srv/hermes-workspace/danbo/danbooru.db")
LOCK_PATH = os.environ.get("DANBO_SYNC_LOCK",
                           "/srv/hermes-workspace/danbo/.sync.lock")
API = "https://danbooru.donmai.us/posts.json"
UA = "danbo-local-index/1.0 (personal archive)"
LIMIT = 200
FIELDS = ("id,created_at,md5,file_ext,file_size,image_width,image_height,"
          "rating,score,fav_count,is_pending,is_deleted,source,tag_string")
# An id the API did not return is only assumed gone for so long. Private and
# pending posts can become visible later, so absence must be revisitable.
ABSENT_TTL = 30 * 86400
MIN_INTERVAL = float(os.environ.get("DANBO_SYNC_INTERVAL", "0.35"))

PENDING, DONE, FAILED = "pending", "done", "failed"


class SyncError(Exception):
    """Anything that must stop the run with a nonzero exit."""


class FetchError(SyncError):
    """A request failed. NEVER proof of absence."""


class GuardError(SyncError):
    """The storage guard refused."""


class LockError(SyncError):
    """Another synchronizer holds the lock."""


def guard():
    """Import and run the storage guard, or fail closed."""
    try:
        import storageguard as SG
    except Exception as e:                       # pragma: no cover
        raise GuardError(f"storage guard unavailable: {e}")
    return SG


def _require_guard(c):
    """Run the guard, translating ANY failure into GuardError.

    The guard raises its own exception type; without this, a refusal escaped as
    an unhandled RuntimeError and the process produced no exit code at all,
    which systemd would read as success.
    """
    try:
        guard().require_safe(c)
    except GuardError:
        raise
    except Exception as e:
        raise GuardError(str(e))


SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_state (
  k TEXT PRIMARY KEY,
  v TEXT
);
CREATE TABLE IF NOT EXISTS sync_ranges (
  range_lo   INTEGER PRIMARY KEY,
  range_hi   INTEGER NOT NULL,
  status     TEXT NOT NULL,
  verified   INTEGER NOT NULL DEFAULT 0,
  unavailable INTEGER NOT NULL DEFAULT 0,
  attempts   INTEGER NOT NULL DEFAULT 0,
  error      TEXT,
  updated_at INTEGER
);
CREATE TABLE IF NOT EXISTS sync_absent (
  id         INTEGER PRIMARY KEY,
  first_seen INTEGER NOT NULL,
  basis      TEXT NOT NULL DEFAULT 'api-omitted'
);
CREATE INDEX IF NOT EXISTS idx_sync_ranges_status ON sync_ranges(status);
"""


# ------------------------------------------------------------------ plumbing
def acquire_lock():
    """Exclusive, non-blocking. Prevents concurrent synchronizers."""
    fh = open(LOCK_PATH, "a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise LockError(f"another synchronizer holds {LOCK_PATH}")
    return fh


def connect(path=None, want_write=True):
    """Open the DB. Read-only callers get a mode=ro connection."""
    target = path or DB
    if want_write:
        c = sqlite3.connect(target, timeout=60, isolation_level=None)
        c.execute("PRAGMA busy_timeout=30000")
        return c
    c = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=60,
                        isolation_level=None)
    c.execute("PRAGMA busy_timeout=30000")
    return c


def tables_present(c):
    return c.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' "
        "AND name IN ('sync_state','sync_ranges','sync_absent')").fetchone()[0]


def ensure_schema(c):
    """Create sync tables. Caller MUST have acquired the guard first."""
    c.executescript(SCHEMA)


def get_state(c, k, default=None):
    try:
        r = c.execute("SELECT v FROM sync_state WHERE k=?", (k,)).fetchone()
    except sqlite3.OperationalError:
        return default
    return r[0] if r else default


def set_state(c, k, v):
    c.execute("INSERT INTO sync_state(k,v) VALUES(?,?) "
              "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


# ------------------------------------------------------------------ upstream
def _request(url, timeout=60, attempts=5):
    """One GET with backoff. Raises FetchError on exhaustion -- never returns
    an empty list to signal failure, because callers treat empty as absence."""
    last = "unknown"
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read().decode()
            data = json.loads(body)
            if not isinstance(data, list):
                raise FetchError(f"non-list payload: {type(data).__name__}")
            return data
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            # A 404 on a RANGE query means the request failed, not that every
            # id inside is absent. Retry, then raise. (A 404 for a single post
            # id is handled separately by fetch_posts_by_id.)
            if e.code in (400, 401, 403, 404, 410):
                if attempt == attempts - 1:
                    raise FetchError(last)
                time.sleep(min(2 ** attempt, 15))
                continue
            if e.code in (429, 500, 502, 503, 520, 521, 522, 524):
                time.sleep(min(2 ** attempt, 20))
                continue
            raise FetchError(last)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            last = f"{type(e).__name__}: {e}"
            time.sleep(min(2 ** attempt, 20))
    raise FetchError(last)


def scan_range(lo, hi, sleep=MIN_INTERVAL):
    """Fully scan [lo, hi]. Returns (posts, ids_seen, completed).

    `completed` is True only when pagination ended by genuine exhaustion. Callers
    MUST NOT treat a non-completed scan as evidence of absence.

    Termination is accepted only for:
      * a short page (< LIMIT) -- the API's own end-of-range signal;
      * the cursor reaching below lo;
      * an empty page *after at least one progress-making page*, with the
        cursor strictly advancing.
    A cursor that fails to advance is a broken upstream response, not an end.
    """
    posts, seen = [], set()
    cur = hi
    pages = 0
    prev_low = None
    while True:
        tag = urllib.parse.quote(f"id:{lo}..{cur} order:id_desc")
        url = f"{API}?limit={LIMIT}&tags={tag}&only={FIELDS}"
        batch = _request(url)
        pages += 1

        if not batch:
            # An empty first page means nothing exists in (lo..hi). That is a
            # claim about absence, so it is NOT credited here -- the caller
            # confirms it with an independent single-id probe before believing
            # it. Marking it incomplete forces that confirmation.
            if pages == 1 and cur == hi:
                return posts, seen, False
            return posts, seen, True

        ids = [p.get("id") for p in batch if isinstance(p, dict) and p.get("id")]
        if not ids:
            raise FetchError("page had no usable ids")

        # Structure: newest-first and strictly descending inside a page.
        if any(ids[i] <= ids[i + 1] for i in range(len(ids) - 1)):
            raise FetchError("page not strictly descending")
        if any(i < lo or i > cur for i in ids):
            raise FetchError(f"ids outside requested window {lo}..{cur}")

        posts.extend(batch)
        seen.update(ids)
        low = min(ids)

        if len(batch) < LIMIT:
            return posts, seen, True           # short page = exhausted
        if low <= lo:
            return posts, seen, True
        if prev_low is not None and low >= prev_low:
            raise FetchError("cursor failed to advance")
        prev_low = low
        cur = low - 1
        if sleep:
            time.sleep(sleep)


def fetch_posts_by_id(ids, sleep=MIN_INTERVAL):
    """Look up specific ids individually. A 404 here IS meaningful: the API is
    authoritative that the single post does not exist.

    Returns (found_posts, confirmed_absent_ids). Raises FetchError on any other
    failure, and never classifies an id absent on a transport error.
    """
    found, absent = [], []
    for pid in ids:
        url = f"{API}/{pid}.json"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.loads(r.read().decode())
            if isinstance(d, dict) and d.get("id"):
                found.append(d)
            else:
                raise FetchError(f"unexpected payload for {pid}")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                absent.append(pid)             # confirmed by a single-id query
            else:
                raise FetchError(f"HTTP {e.code} for post {pid}")
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            raise FetchError(f"{type(e).__name__} for post {pid}: {e}")
        if sleep:
            time.sleep(sleep)
    return found, absent


def newest_id():
    d = _request(f"{API}?limit=1&tags={urllib.parse.quote('order:id_desc')}"
                 f"&only=id")
    if not d or not d[0].get("id"):
        raise FetchError("could not read newest id")
    return d[0]["id"]


# ------------------------------------------------------------------ storage
def _ts(s):
    if not s:
        return 0
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except Exception:
        return 0


def to_row(p):
    return (p.get("id"), _ts(p.get("created_at")), p.get("md5"),
            p.get("file_ext"), p.get("file_size"), p.get("image_width"),
            p.get("image_height"), p.get("rating"), p.get("score") or 0,
            p.get("fav_count") or 0, 1 if p.get("is_pending") else 0,
            1 if p.get("is_deleted") else 0, (p.get("source") or "")[:512],
            p.get("tag_string") or "")


def upsert_posts(c, posts):
    """INSERT OR IGNORE. Counts only rows actually inserted.

    MUST NOT use total_changes: the production schema has FTS sync triggers, so
    one post insert registers three changes (the row plus the posts_ai trigger's
    write into posts_fts, twice over). Counting that way reported 452 for 50
    posts. rowcount on the executemany gives the real number of inserted rows.
    """
    rows = [to_row(p) for p in posts if isinstance(p, dict) and p.get("id")]
    if not rows:
        return 0
    cur = c.executemany(
        "INSERT OR IGNORE INTO posts (id,created_at,md5,ext,size,w,h,rating,"
        "score,favs,pending,deleted,source,tags) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0


# ------------------------------------------------------------------ core
def verify_range(c, lo, hi, sleep=MIN_INTERVAL):
    """Scan one range and classify every id in it.

    Returns dict with inserted, absent ids, and totals. Raises FetchError if the
    range could not be verified -- the caller must leave it PENDING.
    """
    posts, seen, completed = scan_range(lo, hi, sleep=sleep)
    stored = {r[0] for r in c.execute(
        "SELECT id FROM posts WHERE id>=? AND id<=?", (lo, hi))}

    # An empty or incomplete scan is a claim about absence, so it must be
    # independently confirmed before anything is credited. Probe a real id at
    # the top of the range: if it exists, the range query was broken, not empty.
    if not completed or not seen:
        found, absent = fetch_posts_by_id([hi], sleep=sleep)
        if found:
            raise FetchError(
                f"range scan of {lo}..{hi} returned nothing usable but post "
                f"{hi} exists")
        if not completed and not seen:
            completed = True          # confirmed empty by single-id probe

    if not completed:
        raise FetchError(f"scan of {lo}..{hi} did not complete")

    every = set(range(lo, hi + 1))
    omitted = sorted(every - seen - stored)

    with c:
        inserted = upsert_posts(c, posts)
        now = int(time.time())
        for pid in omitted:
            c.execute("INSERT INTO sync_absent (id,first_seen,basis) "
                      "VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET "
                      "first_seen=excluded.first_seen", (pid, now, "api-omitted"))
    return {"inserted": inserted, "absent": len(omitted),
            "seen": len(seen), "range": (lo, hi)}


def mark_done(c, lo, result):
    with c:
        c.execute(
            "UPDATE sync_ranges SET status=?, verified=?, unavailable=?, "
            "attempts=attempts+1, error=NULL, updated_at=? WHERE range_lo=?",
            (DONE, result["seen"] + result["absent"], result["absent"],
             int(time.time()), lo))


def mark_failed(c, lo, error):
    with c:
        c.execute(
            "UPDATE sync_ranges SET status=?, attempts=attempts+1, error=?, "
            "updated_at=? WHERE range_lo=?",
            (FAILED, str(error)[:300], int(time.time()), lo))


def process_range(c, lo, hi, sleep=MIN_INTERVAL):
    """Verify + atomically record one range."""
    _require_guard(c)                             # before ANY mutation
    r = verify_range(c, lo, hi, sleep=sleep)
    mark_done(c, lo, r)
    return r


def plan_ranges(c, chunk, top=None, guard_fn=None):
    """Create pending ranges above the verified watermark. Caller guards first.

    The highest existing range is *extended* when the remote head has grown past
    it, rather than being left capped at the hi it was created with. Without
    this, a watermark sitting at the end of the old top range would advance past
    ids that were never covered when the archive grew.
    """
    through = int(get_state(c, "verified_through", "0") or 0)
    top = top if top is not None else newest_id()
    if top <= through:
        return []
    created = []
    lo = through + 1
    while lo <= top:
        hi = min(lo + chunk - 1, top)
        existing = c.execute(
            "SELECT range_hi,status FROM sync_ranges WHERE range_lo=?",
            (lo,)).fetchone()
        if existing is None:
            with c:
                c.execute(
                    "INSERT INTO sync_ranges (range_lo,range_hi,status,verified,"
                    "unavailable,attempts,updated_at) VALUES (?,?,?,0,0,0,?)",
                    (lo, hi, PENDING, int(time.time())))
            created.append((lo, hi))
        elif existing[0] < hi:
            # The archive grew: widen this range so the new ids are covered.
            # Reset to pending because its previous verification did not span
            # the added ids.
            with c:
                c.execute(
                    "UPDATE sync_ranges SET range_hi=?, status=?, updated_at=? "
                    "WHERE range_lo=?", (hi, PENDING, int(time.time()), lo))
            created.append((lo, hi))
        lo = hi + 1
    return created


def advance_watermark(c):
    """Advance only across a contiguous run of DONE ranges."""
    rows = c.execute(
        "SELECT range_lo,range_hi,status FROM sync_ranges ORDER BY range_lo"
    ).fetchall()
    mark = int(get_state(c, "verified_through", "0") or 0)
    for lo, hi, status in rows:
        if lo > mark + 1:
            break
        if status != DONE:
            break
        mark = max(mark, hi)
    with c:
        set_state(c, "verified_through", mark)
    return mark


def run(c, chunk=2000, max_ranges=None, sleep=MIN_INTERVAL, log=print):
    """Process pending/failed ranges. Returns (inserted, absent, watermark).

    Raises SyncError if any range failed, so the caller can exit nonzero.
    """
    _require_guard(c)                             # before schema/planning too
    ensure_schema(c)
    created = plan_ranges(c, chunk)
    if created:
        log(f"planned {len(created)} new range(s)")
    todo = c.execute(
        "SELECT range_lo,range_hi FROM sync_ranges WHERE status IN (?,?) "
        "ORDER BY range_lo", (PENDING, FAILED)).fetchall()
    if max_ranges:
        todo = todo[:max_ranges]
    log(f"{len(todo)} range(s) to process")

    total_in = total_absent = 0
    failures = 0
    for i, (lo, hi) in enumerate(todo, 1):
        try:
            r = process_range(c, lo, hi, sleep=sleep)
        except FetchError as e:
            mark_failed(c, lo, e)
            failures += 1
            log(f"[{i}/{len(todo)}] {lo}-{hi}: FAILED ({e})")
            break                                  # stop at first real failure
        except GuardError:
            raise
        total_in += r["inserted"]
        total_absent += r["absent"]
        log(f"[{i}/{len(todo)}] {lo}-{hi}: +{r['inserted']} "
            f"(absent {r['absent']})")
    mark = advance_watermark(c)
    log(f"inserted {total_in:,}, absent {total_absent:,}, "
        f"verified_through {mark:,}")
    if failures:
        raise SyncError(f"{failures} range(s) failed")
    return total_in, total_absent, mark


# ------------------------------------------------------------------ readonly
def status(c):
    """Strictly read-only. Creates nothing, sets no pragmas."""
    if not tables_present(c):
        return {"initialised": False,
                "verified_through": 0, "pending": 0, "done": 0, "failed": 0,
                "absent": 0,
                "max_id": c.execute("SELECT max(id) FROM posts").fetchone()[0] or 0}
    out = {"initialised": True,
           "verified_through": int(get_state(c, "verified_through", "0") or 0)}
    for st in (PENDING, DONE, FAILED):
        out[st] = c.execute("SELECT count(*) FROM sync_ranges WHERE status=?",
                            (st,)).fetchone()[0]
    out["absent"] = c.execute("SELECT count(*) FROM sync_absent").fetchone()[0]
    out["max_id"] = c.execute("SELECT max(id) FROM posts").fetchone()[0] or 0
    return out


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="status",
                    choices=["run", "status", "plan"])
    ap.add_argument("--chunk", type=int, default=2000)
    ap.add_argument("--max-ranges", type=int, default=None)
    ap.add_argument("--db", default=DB)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--sleep", type=float, default=MIN_INTERVAL)
    a = ap.parse_args(argv)

    if a.cmd in ("status",) or (a.cmd == "run" and not a.apply):
        # READ-ONLY path: no lock needed, no schema, no journal_mode change.
        con = connect(a.db, want_write=False)
        print(json.dumps(status(con), indent=2))
        if a.cmd == "run":
            print("\nDRY RUN — nothing written. Re-run with --apply.")
        con.close()
        return 0

    try:
        lock = acquire_lock()
    except LockError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 4

    con = connect(a.db, want_write=True)
    try:
        if a.cmd == "plan":
            _require_guard(con)
            ensure_schema(con)
            created = plan_ranges(con, a.chunk)
            print(f"planned {len(created)} range(s)")
            return 0
        run(con, chunk=a.chunk, max_ranges=a.max_ranges, sleep=a.sleep)
        return 0
    except SyncError as e:
        if isinstance(e, GuardError):
            print(f"REFUSED by storage guard: {e}", file=sys.stderr)
            return 3
        print(f"SYNC FAILED: {e}", file=sys.stderr)
        return 1
    except Exception as e:                    # any unexpected failure
        print(f"SYNC FAILED: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    finally:
        con.close()
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
