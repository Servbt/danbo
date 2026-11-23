"""Small live ingestion test: ONE page (<=200 posts) from unfinished coverage.

Uses the existing guarded path (crawl.upsert -> storageguard). Does NOT mark a
band complete — a single sample proves nothing about range coverage.

Bounded and reversible-by-nature: it only adds rows for ids that did not exist.
"""
import os, sqlite3, sys, time

sys.path.insert(0, '/srv/hermes-workspace/danbo')
os.chdir('/srv/hermes-workspace/danbo')
import crawl  # noqa: E402
import storageguard as SG  # noqa: E402

DB = os.environ.get('DANBO_DB', '/srv/hermes-workspace/danbo/danbooru.db')
BAND = int(os.environ.get('DANBO_BAND', '50000'))
CAP = 200

print(f'runtime sqlite : {sqlite3.sqlite_version}')
print(f'observation    : {SG.WAL_OBSERVATION_SUPPORTED}')

con = sqlite3.connect(DB, timeout=30, isolation_level=None)
hi = con.execute('select max(id) from posts').fetchone()[0] or 0
done = {r[0] for r in con.execute('select band_lo from coverage where complete=1')}
unfinished = [b for b in range(1, hi + 1, BAND) if b not in done]
band = max(unfinished)
lo, hi_edge = band, min(band + BAND - 1, hi)
print(f'target band    : {lo:,}..{hi_edge:,}')

# start from saved progress if this band is partial
row = con.execute('select fetched,last_id from coverage where band_lo=?', (band,)).fetchone()
cursor = row[1] if row and row[1] else hi_edge
print(f'band cursor    : {cursor:,} (fetched so far: {row[0] if row else 0:,})')

before_posts = con.execute('select count(*) from posts').fetchone()[0]
before_wal = os.path.getsize(DB + '-wal') if os.path.exists(DB + '-wal') else 0
before_cov = row[0] if row else 0

# guard pre-check, exactly as the crawler's write path does
reason = SG.refuse_reason(con)
if reason:
    print(f'GUARD REFUSAL  : {reason}')
    print('RESULT: ABORTED — no writes performed')
    con.close()
    sys.exit(20)

t0 = time.time()
batch = crawl.fetch_range(lo, cursor)
elapsed = time.time() - t0
print(f'fetched        : {len(batch)} posts in {elapsed:.2f}s')

if not batch:
    print('RESULT: EMPTY — nothing to ingest, band left unchanged')
    con.close()
    sys.exit(0)

sample = batch[:CAP]
if len(batch) > CAP:
    sample = batch[:CAP]
    print(f'capped to      : {len(sample)} posts')

t1 = time.time()
n = crawl.upsert(con, sample)
write_ms = (time.time() - t1) * 1000
print(f'upserted       : {n} rows in {write_ms:.0f}ms')

after_posts = con.execute('select count(*) from posts').fetchone()[0]
after_wal = os.path.getsize(DB + '-wal') if os.path.exists(DB + '-wal') else 0

# record progress WITHOUT marking the band complete
new_last = min(p['id'] for p in sample) - 1 if sample else cursor
con.execute(
    'INSERT INTO coverage(band_lo,fetched,last_id,complete,updated_at) VALUES (?,?,?,0,?) '
    'ON CONFLICT(band_lo) DO UPDATE SET fetched=coverage.fetched+?, last_id=?, updated_at=?',
    (band, n, new_last, int(time.time()), n, new_last, int(time.time())))

cov = con.execute('select fetched,last_id,complete from coverage where band_lo=?', (band,)).fetchone()
print(f'posts in db    : {before_posts:,} -> {after_posts:,} (+{after_posts - before_posts:,})')
print(f'band coverage  : fetched {before_cov:,} -> {cov[0]:,}, last_id {cov[1]:,}, complete={cov[2]} (NOT marked complete)')
print(f'WAL bytes      : {before_wal:,} -> {after_wal:,}')

# integrity signals
print(f'quick_check(1) : {con.execute("pragma quick_check(1)").fetchone()[0]}')
orphan = con.execute(
    "SELECT count(*) FROM (SELECT rowid FROM posts_fts WHERE posts_fts MATCH '1girl' LIMIT 200) f "
    "WHERE NOT EXISTS (SELECT 1 FROM posts p WHERE p.id=f.rowid)").fetchone()[0]
print(f'fts orphan     : {orphan} of 200 sampled')

newest = con.execute('select id from posts order by id desc limit 1').fetchone()[0]
print(f'newest id      : {newest:,}')
con.close()
print('RESULT: OK')
