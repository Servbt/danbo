#!/usr/bin/env python3
"""Resumable Danbo synchronization. See SYNC.md for deployment and recovery.

The immutable baseline acknowledges existing, unaudited data. Only later ranges
move verified_through. History has its own descending cursor. All three paths
(daily, history and rechecks) share one writer lock and one insertion routine.
"""
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DB = os.environ.get("DANBO_DB", "/srv/hermes-workspace/danbo/danbooru.db")
API = "https://danbooru.donmai.us/posts.json"
UA = "danbo-local-index/1.0 (personal archive)"
LIMIT = 200
BAND = 50000
FIELDS = ("id,created_at,md5,file_ext,file_size,image_width,image_height,"
          "rating,score,fav_count,is_pending,is_deleted,source,tag_string")
ABSENT_TTL = 30 * 86400
MIN_INTERVAL = 0.35
PENDING, DONE, FAILED = "pending", "done", "failed"


class SyncError(Exception):
    """Stop this invocation without consuming an unfinished range."""


class FetchError(SyncError):
    pass


class GuardError(SyncError):
    pass


class LockError(SyncError):
    pass


def _require_guard(c):
    try:
        import storageguard
        storageguard.require_safe(c, c.execute("PRAGMA database_list").fetchone()[2])
    except Exception as exc:
        raise GuardError(str(exc)) from exc


@contextmanager
def transaction(c):
    # Connections are in autocommit mode. 'with c' alone would not start a
    # transaction. Recheck the guard after network I/O, just before writing.
    _require_guard(c)
    c.execute("BEGIN IMMEDIATE")
    try:
        yield
        c.execute("COMMIT")
    except BaseException:
        if c.in_transaction:
            c.execute("ROLLBACK")
        raise


def acquire_lock(path=DB):
    # Both maintenance tools must use the same lock, including across worktrees.
    target = Path(path).resolve().with_name(".sync.lock")
    fh = open(os.environ.get("DANBO_SYNC_LOCK", target), "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        fh.close()
        raise LockError("Could not acquire synchronizer lock") from exc
    return fh


def connect(path=None, want_write=True):
    target = Path(path or DB).resolve().as_uri()
    mode = "rw" if want_write else "ro"
    return sqlite3.connect(f"{target}?mode={mode}", uri=True, timeout=30,
                           isolation_level=None)


SCHEMA = """
CREATE TABLE IF NOT EXISTS sync_state (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS sync_ranges (
  range_lo INTEGER PRIMARY KEY, range_hi INTEGER NOT NULL, status TEXT NOT NULL,
  verified INTEGER NOT NULL DEFAULT 0, unavailable INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0, error TEXT, updated_at INTEGER
);
CREATE TABLE IF NOT EXISTS sync_absent (
  id INTEGER PRIMARY KEY, first_seen INTEGER NOT NULL, basis TEXT NOT NULL,
  checked_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_ranges_status ON sync_ranges(status);
CREATE INDEX IF NOT EXISTS idx_sync_due ON sync_absent(checked_at);
"""


def tables_present(c):
    return c.execute("SELECT count(*) FROM sqlite_master WHERE type='table' "
                     "AND name IN ('sync_state','sync_ranges','sync_absent')").fetchone()[0] == 3


def get_state(c, key, default=None):
    row = c.execute("SELECT v FROM sync_state WHERE k=?", (key,)).fetchone()
    return int(row[0]) if row else default


def set_state(c, key, value):
    c.execute("INSERT INTO sync_state(k,v) VALUES(?,?) "
              "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, str(value)))


def initialize(c):
    """One explicit cutover, never reseed from max(id) after a crash."""
    with transaction(c):
        if tables_present(c):
            if get_state(c, "baseline_id") is None:
                raise SyncError("Unrecognized pre-release ledger. Review before migration.")
            return
        # executescript would implicitly commit our open transaction.
        for sql in SCHEMA.split(";"):
            if sql.strip():
                c.execute(sql)
        baseline = c.execute("SELECT coalesce(max(id),0) FROM posts").fetchone()[0]
        set_state(c, "baseline_id", baseline)
        set_state(c, "history_next", baseline)
        set_state(c, "verified_through", 0)


def frontier(c):
    if not tables_present(c) or get_state(c, "baseline_id") is None:
        raise SyncError("Run init --apply once before synchronization")
    return max(get_state(c, "baseline_id"), get_state(c, "verified_through"))


class Client:
    """Pace *every* HTTP attempt across pages, probes, retries and chunks."""

    def __init__(self, interval=MIN_INTERVAL):
        self.interval = max(MIN_INTERVAL, interval)
        self.next_request = 0.0

    def request(self, url, *, individual=False):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        for attempt in range(5):
            wait = self.next_request - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.next_request = time.monotonic() + self.interval
            try:
                with urllib.request.urlopen(req, timeout=60) as response:
                    if response.status != 200 or response.geturl() != url:
                        raise FetchError("Unexpected HTTP response or redirect")
                    data = json.loads(response.read())
                    if data is None:
                        raise FetchError("Unexpected null response")
                    return data
            except urllib.error.HTTPError as exc:
                with exc:
                    if individual and exc.code == 404:
                        try:
                            error = json.loads(exc.read(65536))
                        except (ValueError, HTTPException, OSError) as bad:
                            raise FetchError("Malformed individual 404") from bad
                        if (isinstance(error, dict) and error.get("success") is False
                                and error.get("error") == "ActiveRecord::RecordNotFound"):
                            return None
                        raise FetchError("Unrecognized individual 404")
                    if exc.code != 429 and not 500 <= exc.code <= 599:
                        raise FetchError(f"HTTP {exc.code}") from exc
                    reason = f"HTTP {exc.code}"
                    delay = (exc.headers or {}).get("Retry-After", "")
                    if delay.isdigit():
                        self.next_request = max(self.next_request, time.monotonic() + int(delay))
            except (ValueError, HTTPException, OSError) as exc:
                reason = type(exc).__name__
            self.next_request = max(self.next_request, time.monotonic() + 2 ** attempt)
        raise FetchError(f"Request retries exhausted: {reason}")

    def newest_id(self):
        data = self.request(f"{API}?limit=1&tags=order%3Aid_desc&only=id")
        if not isinstance(data, list) or len(data) != 1:
            raise FetchError("Missing newest ID")
        return post_id(data[0])

    def scan(self, lo, hi):
        posts = {}
        cursor = hi
        while cursor >= lo:
            tags = urllib.parse.quote(f"id:{lo}..{cursor} order:id_desc")
            page = self.request(f"{API}?limit={LIMIT}&tags={tags}&only={FIELDS}")
            if not isinstance(page, list) or len(page) > LIMIT:
                raise FetchError("Invalid post list")
            for post in page:
                pid = validate(post)
                if not lo <= pid <= cursor:
                    raise FetchError("Out-of-order, duplicate or out-of-range ID")
                posts[pid] = post
                cursor = pid - 1
            if len(page) < LIMIT:
                break
        # Even a valid short or empty page is not evidence of absence.
        return posts

    def resolve(self, ids):
        found, absent = {}, set()
        for pid in sorted(ids):
            url = f"https://danbooru.donmai.us/posts/{pid}.json?only={FIELDS}"
            post = self.request(url, individual=True)
            if post is None:
                absent.add(pid)
            elif validate(post) != pid:
                raise FetchError(f"Wrong post returned for {pid}")
            else:
                found[pid] = post
        return found, absent


def post_id(post):
    if not isinstance(post, dict) or type(post.get("id")) is not int or post["id"] <= 0:
        raise FetchError("Missing or invalid post ID")
    return post["id"]


def validate(post):
    pid = post_id(post)
    if not isinstance(post.get("tag_string"), str):
        raise FetchError(f"Missing tag data for {pid}")
    try:
        datetime.fromisoformat(post["created_at"])
    except (TypeError, KeyError, ValueError) as exc:
        raise FetchError(f"Invalid timestamp for {pid}") from exc
    return pid


def to_row(p):
    return (p["id"], int(datetime.fromisoformat(p["created_at"]).timestamp()),
            p.get("md5"), p.get("file_ext"), p.get("file_size"), p.get("image_width"),
            p.get("image_height"), p.get("rating"), p.get("score") or 0,
            p.get("fav_count") or 0, int(bool(p.get("is_pending"))),
            int(bool(p.get("is_deleted"))), (p.get("source") or "")[:512],
            p["tag_string"])


def stored_ids(c, lo, hi):
    return {r[0] for r in c.execute("SELECT id FROM posts WHERE id BETWEEN ? AND ?", (lo, hi))}


def persist(c, posts, absent, now):
    """Called inside the range transaction. Never overwrite an archived post."""
    counts = Counter()
    bands = set()
    inserted = 0
    for post in posts.values():
        cur = c.execute(
            "INSERT INTO posts(id,created_at,md5,ext,size,w,h,rating,score,favs,"
            "pending,deleted,source,tags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO NOTHING", to_row(post))
        if cur.rowcount:
            inserted += 1
            counts.update(post["tag_string"].split())
            bands.add(((post["id"] - 1) // BAND) * BAND + 1)
    # Increment only for newly inserted posts. Preserve API categories and
    # global counts; FTS indexing remains the production trigger's job.
    c.executemany("INSERT INTO tags(name,local_count) VALUES (?,?) "
                  "ON CONFLICT(name) DO UPDATE SET local_count=local_count+excluded.local_count",
                  counts.items())
    for low in sorted(bands):
        count, first = c.execute("SELECT count(*),min(id) FROM posts WHERE id BETWEEN ? AND ?",
                                 (low, low + BAND - 1)).fetchone()
        c.execute("INSERT INTO coverage(band_lo,fetched,last_id,complete,updated_at) "
                  "VALUES (?,?,?,0,?) ON CONFLICT(band_lo) DO UPDATE SET "
                  "fetched=excluded.fetched,last_id=excluded.last_id,updated_at=excluded.updated_at",
                  (low, count, first, now))
    c.executemany("DELETE FROM sync_absent WHERE id=?", ((pid,) for pid in posts))
    c.executemany(
        "INSERT INTO sync_absent(id,first_seen,basis,checked_at) "
        "SELECT ?,?,'individual-404',? WHERE NOT EXISTS(SELECT 1 FROM posts WHERE id=?) "
        "ON CONFLICT(id) DO UPDATE SET checked_at=excluded.checked_at,basis=excluded.basis",
        ((pid, now, now, pid) for pid in absent))
    return inserted


def plan_ranges(c, chunk, top):
    """Append disjoint ranges. A published plan keeps its original boundaries."""
    if chunk <= 0:
        raise ValueError("chunk must be positive")
    with transaction(c):
        lo = frontier(c) + 1
        for start, end in c.execute("SELECT range_lo,range_hi FROM sync_ranges "
                                    "WHERE range_hi>=? ORDER BY range_lo", (lo,)):
            if start != lo or end < start:
                raise SyncError("Inconsistent range plan")
            lo = end + 1
        c.executemany("INSERT INTO sync_ranges(range_lo,range_hi,status,updated_at) "
                      "VALUES(?,?,'pending',?)",
                      ((i, min(i+chunk-1, top), int(time.time()))
                       for i in range(lo, top+1, chunk)))


def process_range(c, lo, hi, client, *, historical=False):
    _require_guard(c)
    stored = stored_ids(c, lo, hi)
    missing = set(range(lo, hi+1)) - stored
    posts = {}
    if missing and not historical:
        posts = client.scan(lo, hi)
    found, absent = client.resolve(missing - posts.keys())
    posts.update(found)
    if (stored | posts.keys() | absent) != set(range(lo, hi+1)):
        raise FetchError("Unresolved IDs remain")
    with transaction(c):
        now = int(time.time())
        inserted = persist(c, posts, absent, now)
        # Recheck the invariant under the write lock before advancing.
        have = stored_ids(c, lo, hi)
        if len(have | absent) != hi - lo + 1:
            raise SyncError("Missing posts after insertion")
        if historical:
            if get_state(c, "history_next") != hi:
                raise SyncError("Historical cursor changed")
            set_state(c, "history_next", lo-1)
        else:
            if frontier(c) + 1 != lo:
                raise SyncError("Non-contiguous forward progress")
            changed = c.execute(
                "UPDATE sync_ranges SET status='done',verified=?,unavailable=?,"
                "attempts=attempts+1,error=NULL,updated_at=? "
                "WHERE range_lo=? AND range_hi=? AND status IN ('pending','failed')",
                (hi-lo+1, len(absent-have), now, lo, hi))
            if changed.rowcount != 1:
                raise SyncError("Range no longer pending")
            set_state(c, "verified_through", hi)
    return inserted, len(absent-have)


def recheck(c, client, limit):
    """Revisit a bounded batch after daily ingestion. Failed reads stay due."""
    if not limit:
        return 0
    due = [r[0] for r in c.execute(
        "SELECT id FROM sync_absent WHERE checked_at<=? ORDER BY checked_at,id LIMIT ?",
        (int(time.time())-ABSENT_TTL, limit))]
    if not due:
        return 0
    _require_guard(c)
    found, absent = client.resolve(due)
    with transaction(c):
        inserted = persist(c, found, absent, int(time.time()))
        c.executemany("DELETE FROM sync_absent WHERE id=? AND EXISTS "
                      "(SELECT 1 FROM posts WHERE id=?)", ((i, i) for i in due))
    return inserted


def run(c, client, chunk=2000, max_ranges=None, recheck_limit=100):
    frontier(c)
    _require_guard(c)
    plan_ranges(c, chunk, client.newest_id())
    todo = c.execute("SELECT range_lo,range_hi FROM sync_ranges "
                     "WHERE status IN ('pending','failed') ORDER BY range_lo LIMIT ?",
                     (max_ranges if max_ranges is not None else -1,)).fetchall()
    total = 0
    for lo, hi in todo:
        try:
            inserted, unavailable = process_range(c, lo, hi, client)
        except FetchError as exc:
            with transaction(c):
                c.execute("UPDATE sync_ranges SET status='failed',attempts=attempts+1,"
                          "error=?,updated_at=? WHERE range_lo=?",
                          (str(exc)[:300], int(time.time()), lo))
            raise
        total += inserted
        print(f"{lo}..{hi}: inserted={inserted} unavailable={unavailable}", flush=True)
    recovered = recheck(c, client, recheck_limit)
    print(f"New posts: {total}, recovered: {recovered}, frontier: {frontier(c)}")


def history(c, client, chunk, max_ranges):
    frontier(c)
    for _ in range(max_ranges):
        hi = get_state(c, "history_next")
        if not hi:
            break
        lo = max(1, hi-chunk+1)
        inserted, unavailable = process_range(c, lo, hi, client, historical=True)
        print(f"History {lo}..{hi}: recovered={inserted} unavailable={unavailable}", flush=True)


def status(c):
    out = {"initialized": tables_present(c),
           "max_id": c.execute("SELECT coalesce(max(id),0) FROM posts").fetchone()[0]}
    if out["initialized"]:
        for key in ("baseline_id", "verified_through", "history_next"):
            out[key] = get_state(c, key)
        for st in (PENDING, DONE, FAILED):
            out[st] = c.execute("SELECT count(*) FROM sync_ranges WHERE status=?", (st,)).fetchone()[0]
        out["unavailable"] = c.execute("SELECT count(*) FROM sync_absent").fetchone()[0]
        out["due"] = c.execute("SELECT count(*) FROM sync_absent WHERE checked_at<=?",
                               (int(time.time())-ABSENT_TTL,)).fetchone()[0]
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="status",
                    choices=["init", "status", "run", "history", "plan"])
    ap.add_argument("--chunk", type=int, default=2000)
    ap.add_argument("--max-ranges", type=int)
    ap.add_argument("--recheck-limit", type=int, default=100)
    ap.add_argument("--db", default=DB)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--sleep", type=float, default=MIN_INTERVAL)
    a = ap.parse_args(argv)
    if a.chunk < 1 or a.recheck_limit < 0 or (a.max_ranges is not None and a.max_ranges < 1):
        ap.error("Invalid work limits")
    try:
        if a.cmd == "status" or not a.apply:
            with closing(connect(a.db, want_write=False)) as con:
                print(json.dumps(status(con), indent=2))
            return 0
        client = Client(a.sleep)
        with acquire_lock(a.db), closing(connect(a.db)) as con:
            if a.cmd == "init":
                initialize(con)
            elif a.cmd == "plan":
                frontier(con)
                _require_guard(con)
                plan_ranges(con, a.chunk, client.newest_id())
            elif a.cmd == "history":
                history(con, client, a.chunk, a.max_ranges or 1)
            else:
                run(con, client, a.chunk, a.max_ranges, a.recheck_limit)
        return 0
    except Exception as exc:
        print(f"Sync failed: {exc}", file=sys.stderr)
        if isinstance(exc, GuardError):
            return 3
        if isinstance(exc, LockError):
            return 4
        return 1


if __name__ == "__main__":
    sys.exit(main())
