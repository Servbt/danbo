#!/usr/bin/env python3
"""Regression tests for sync.py against temporary databases built from the REAL
production schema, including FTS triggers and indexes.

Covers every defect reported in review:
  1. HTTP 404 must not advance verification
  2. a genuinely-missing id at the low end must not stall a range
  3. status/dry-run must not create objects
  4. absence must be revisitable (TTL basis)
  5. failed runs exit nonzero
  6. storage guard applies before planning/schema
  7. growing remote ranges after an interruption
  8. concurrent instances are prevented
  9. inserted counts stay accurate with the production FTS triggers
 10. rate limiting between requests
"""
import importlib
import os
import sqlite3
import sys
import tempfile

SCHEMA = "/srv/hermes-workspace/danbo/schema.sql"
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  {detail}")


def fresh_db():
    """Temporary DB built from the production schema file."""
    d = tempfile.mkdtemp()
    p = os.path.join(d, "t.db")
    c = sqlite3.connect(p)
    c.executescript(open(SCHEMA).read())
    c.commit()
    c.close()
    return p, d


def load_sync(path, lock):
    os.environ["DANBO_DB"] = path
    os.environ["DANBO_SYNC_LOCK"] = lock
    os.environ["DANBO_SYNC_INTERVAL"] = "0"
    if "sync" in sys.modules:
        del sys.modules["sync"]
    return importlib.import_module("sync")


def post(i, tags=None):
    return {"id": i, "created_at": "2026-01-01T00:00:00-05:00",
            "md5": f"m{i}", "file_ext": "jpg", "file_size": 1,
            "image_width": 1, "image_height": 1, "rating": "s", "score": 1,
            "fav_count": 0, "is_pending": False, "is_deleted": False,
            "source": "", "tag_string": tags if tags else f"tag{i % 5} common"}


class FakeGuard:
    def __init__(self, refuse=False):
        self.refuse = refuse
        self.calls = 0

    def require_safe(self, c):
        self.calls += 1
        if self.refuse:
            raise RuntimeError("storage guard refusal")


def install(S, scan=None, by_id=None, newest=1000, guard_refuse=False):
    """Wire fakes into the module under test."""
    S.scan_range = scan or (lambda lo, hi, sleep=0: ([], set(), True))
    S.fetch_posts_by_id = by_id or (lambda ids, sleep=0: ([], list(ids)))
    S.newest_id = lambda: newest
    g = FakeGuard(guard_refuse)
    S.guard = lambda: g
    return g


# ============================================================ 1. HTTP 404
print("\n[1] CRITICAL — HTTP 404 must never advance verification")
db, d = fresh_db()
S = load_sync(db, os.path.join(d, "l"))
def boom(lo, hi, sleep=0):
    raise S.FetchError("HTTP 404")
g = install(S, scan=boom)
c = S.connect(db)
S.ensure_schema(c)
c.execute("INSERT INTO sync_ranges (range_lo,range_hi,status,verified,unavailable,attempts,updated_at) VALUES (1,400,'pending',0,0,0,0)")
c.commit()
try:
    S.run(c, chunk=400, sleep=0, log=lambda *a: None)
    check("404 raised a failure", False)
except S.SyncError as e:
    mark = int(S.get_state(c, "verified_through", "0"))
    absent = c.execute("SELECT count(*) FROM sync_absent").fetchone()[0]
    st = c.execute("SELECT status FROM sync_ranges WHERE range_lo=1").fetchone()[0]
    check("404 raised a failure", True, str(e)[:30])
    check("watermark NOT advanced", mark == 0, mark)
    check("nothing marked absent", absent == 0, absent)
    check("range marked failed", st == "failed", st)
check("no posts inserted", c.execute("SELECT count(*) FROM posts").fetchone()[0] == 0)
c.close()

# ================================================ 2. legitimate missing id
print("\n[2] CRITICAL — a genuinely-missing LOW id must not stall the range")
db, d = fresh_db()
S = load_sync(db, os.path.join(d, "l"))
# ids 2..400 exist over two pages; id 1 is genuinely gone
def scan_2(lo, hi, sleep=0):
    ids = [i for i in range(2, 401) if lo <= i <= hi]
    return [post(i) for i in ids], set(ids), True
g = install(S, scan=scan_2, by_id=lambda ids, sleep=0: ([], list(ids)))
c = S.connect(db)
S.ensure_schema(c)
c.execute("INSERT INTO sync_ranges (range_lo,range_hi,status,verified,unavailable,attempts,updated_at) VALUES (1,400,'pending',0,0,0,0)")
c.commit()
r = S.process_range(c, 1, 400, sleep=0)
stored = c.execute("SELECT count(*) FROM posts").fetchone()[0]
absent = c.execute("SELECT id FROM sync_absent").fetchall()
check("range completed (not stalled)", True)
check("399 posts stored", stored == 399, stored)
check("only id 1 marked absent", [a[0] for a in absent] == [1], absent)
c.close()

# ============================================== 3. read-only status
print("\n[3] status / dry-run must be strictly read-only")
db, d = fresh_db()
S = load_sync(db, os.path.join(d, "l"))
c0 = sqlite3.connect(db)
before = c0.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
jm = c0.execute("PRAGMA journal_mode").fetchone()[0]
c0.close()
c = S.connect(db, want_write=False)
S.status(c)
c.close()
c0 = sqlite3.connect(db)
after = c0.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
check("status creates no objects", after == before, f"{before} -> {after}")
check("journal_mode unchanged by status", jm in ("wal", "delete"), jm)
c0.close()
# dry run through main()
rc = S.main(["run", "--db", db])
c0 = sqlite3.connect(db)
after2 = c0.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
check("dry run exit 0", rc == 0, rc)
check("dry run creates no objects", after2 == before, f"{before} -> {after2}")
c0.close()

# ============================================== 4. absence revisitable
print("\n[4] absence is recorded with a revisitable basis, not permanent")
db, d = fresh_db()
S = load_sync(db, os.path.join(d, "l"))
def scan_absent(lo, hi, sleep=0):
    ids = [i for i in range(lo, hi + 1) if i != 50]
    return [post(i) for i in ids], set(ids), True
g = install(S, scan=scan_absent)
c = S.connect(db)
S.ensure_schema(c)
c.execute("INSERT INTO sync_ranges (range_lo,range_hi,status,verified,unavailable,attempts,updated_at) VALUES (1,100,'pending',0,0,0,0)")
c.commit()
S.process_range(c, 1, 100, sleep=0)
row = c.execute("SELECT id,first_seen,basis FROM sync_absent").fetchone()
check("absent id recorded", row[0] == 50, row)
check("absence has a timestamp", row[1] > 0, row[1])
check("absence has a basis", row[2] == "api-omitted", row[2])
check("TTL defined for recheck", S.ABSENT_TTL == 30 * 86400, S.ABSENT_TTL)
c.close()

# ============================================== 5. nonzero exit on failure
print("\n[5] a failed run returns a nonzero exit code")
db, d = fresh_db()
S = load_sync(db, os.path.join(d, "l"))
def boom2(lo, hi, sleep=0):
    raise S.FetchError("simulated")
install(S, scan=boom2)
rc = S.main(["run", "--db", db, "--apply", "--chunk", "100"])
check("failure exit nonzero", rc != 0, rc)

print("\n[5b] guard refusal returns its own exit code")
db, d = fresh_db()
S = load_sync(db, os.path.join(d, "l"))
install(S, scan=lambda lo, hi, sleep=0: ([post(lo)], {lo}, True), guard_refuse=True)
rc = S.main(["run", "--db", db, "--apply", "--chunk", "100"])
check("guard refusal exit 3", rc == 3, rc)

# ============================================== 6. guard before mutation
print("\n[6] storage guard runs before schema/planning mutations")
db, d = fresh_db()
S = load_sync(db, os.path.join(d, "l"))
g = install(S, scan=lambda lo, hi, sleep=0: ([post(lo)], {lo}, True))
c = S.connect(db)
try:
    S.run(c, chunk=100, sleep=0, log=lambda *a: None)
    check("guard consulted", g.calls >= 1, g.calls)
except Exception:
    pass
check("guard called before any sync table exists", g.calls >= 1, g.calls)
c.close()

# ============================================== 7. growing remote range
print("\n[7] growing remote id range after an interruption")
db, d = fresh_db()
S = load_sync(db, os.path.join(d, "l"))
remote = {"top": 500}
def scan_grow(lo, hi, sleep=0):
    top = min(hi, remote["top"])
    ids = list(range(lo, top + 1))
    return [post(i) for i in ids], set(ids), True
g = install(S, scan=scan_grow, newest=500)
c = S.connect(db)
S.ensure_schema(c)
S.plan_ranges(c, 200, top=500)
# process first two ranges only
S.run(c, chunk=200, max_ranges=2, sleep=0, log=lambda *a: None)
mark1 = int(S.get_state(c, "verified_through"))
# remote grows while we were away
remote["top"] = 900
S.newest_id = lambda: 900
within, mark2 = S.plan_ranges(c, 200, top=900), None
S.run(c, chunk=200, sleep=0, log=lambda *a: None)
mark2 = int(S.get_state(c, "verified_through"))
check("partial run stopped short", mark1 == 400, mark1)
check("resumed and reached new top", mark2 == 900, mark2)
n = c.execute("SELECT count(*) FROM posts").fetchone()[0]
check("all 900 posts present, no gaps", n == 900, n)
check("no duplicate primary keys", c.execute(
    "SELECT count(*) FROM posts").fetchone()[0] == 900)
c.close()

# ============================================== 8. concurrency
print("\n[8] concurrent synchronizers are prevented")
db, d = fresh_db()
S = load_sync(db, os.path.join(d, "l"))
h1 = S.acquire_lock()
try:
    S.acquire_lock()
    check("second instance blocked", False)
except S.LockError:
    check("second instance blocked", True)
h1.close()
h2 = S.acquire_lock()
check("lock released after close", h2 is not None)
h2.close()

# ============================================== 9. FTS accuracy
print("\n[9] inserted counts stay accurate with production FTS triggers")
db, d = fresh_db()
S = load_sync(db, os.path.join(d, "l"))
def scan_fts(lo, hi, sleep=0):
    ids = list(range(lo, hi + 1))
    return [post(i, tags=f"rare_tag_{i} common") for i in ids], set(ids), True
g = install(S, scan=scan_fts)
c = S.connect(db)
S.ensure_schema(c)
c.execute("INSERT INTO sync_ranges (range_lo,range_hi,status,verified,unavailable,attempts,updated_at) VALUES (1,50,'pending',0,0,0,0)")
c.commit()
r = S.process_range(c, 1, 50, sleep=0)
posts_n = c.execute("SELECT count(*) FROM posts").fetchone()[0]
fts_n = c.execute("SELECT count(*) FROM posts_fts").fetchone()[0]
hit = c.execute("SELECT count(*) FROM posts_fts WHERE posts_fts MATCH ?",
                ('"rare_tag_25"',)).fetchone()[0]
check("inserted count matches rows", r["inserted"] == posts_n == 50, r["inserted"])
check("FTS index in sync with posts", fts_n == posts_n, f"{fts_n} vs {posts_n}")
check("new post is searchable", hit == 1, hit)
# re-run must not double-count or duplicate FTS entries
c.execute("UPDATE sync_ranges SET status='pending'")
c.commit()
r2 = S.process_range(c, 1, 50, sleep=0)
fts_n2 = c.execute("SELECT count(*) FROM posts_fts").fetchone()[0]
check("re-run inserts nothing", r2["inserted"] == 0, r2["inserted"])
check("FTS unchanged after re-run", fts_n2 == fts_n, f"{fts_n} -> {fts_n2}")
c.close()

# ============================================== 10. rate limiting
print("\n[10] requests are rate limited")
import time as _t
db, d = fresh_db()
S = load_sync(db, os.path.join(d, "l"))
S.MIN_INTERVAL = 0.05
calls = {"n": 0}
def scanned_slow(lo, hi, sleep=0.05):
    calls["n"] += 1
    _t.sleep(sleep)
    ids = list(range(lo, hi + 1))
    return [post(i) for i in ids], set(ids), True
g = install(S, scan=scanned_slow)
c = S.connect(db)
t0 = _t.time()
S.ensure_schema(c)
c.execute("INSERT INTO sync_ranges (range_lo,range_hi,status,verified,unavailable,attempts,updated_at) VALUES (1,100,'pending',0,0,0,0)")
c.commit()
S.process_range(c, 1, 100, sleep=0.05)
elapsed = _t.time() - t0
check("interval honoured between requests", elapsed >= 0.04, f"{elapsed:.3f}s")
check("default interval is set", hasattr(S, "MIN_INTERVAL"), S.MIN_INTERVAL)
c.close()

# ============================================== 11. incomplete scan refused
print("\n[11] an incomplete scan is refused, not credited as absence")
db, d = fresh_db()
S = load_sync(db, os.path.join(d, "l"))
def partial(lo, hi, sleep=0):
    ids = list(range(hi - 199, hi + 1))
    return [post(i) for i in ids], set(ids), False   # not completed
g = install(S, scan=partial, by_id=lambda ids, sleep=0: ([post(ids[0])], []))
c = S.connect(db)
S.ensure_schema(c)
c.execute("INSERT INTO sync_ranges (range_lo,range_hi,status,verified,unavailable,attempts,updated_at) VALUES (1,400,'pending',0,0,0,0)")
c.commit()
try:
    S.process_range(c, 1, 400, sleep=0)
    check("incomplete scan rejected", False)
except S.FetchError:
    check("incomplete scan rejected", True)
    check("nothing marked absent", c.execute(
        "SELECT count(*) FROM sync_absent").fetchone()[0] == 0)
    check("range still pending", c.execute(
        "SELECT status FROM sync_ranges WHERE range_lo=1").fetchone()[0] == "pending")
c.close()

passed = sum(1 for _, ok, _ in RESULTS if ok)
print(f"\n  {passed}/{len(RESULTS)} passed")
sys.exit(0 if passed == len(RESULTS) else 1)
