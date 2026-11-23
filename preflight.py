import os, sqlite3, sys, json

DB = '/srv/hermes-workspace/danbo/danbooru.db'
BAND = int(os.environ.get('DANBO_BAND', '50000'))
LO = int(os.environ.get('DANBO_LO', '1'))

con = sqlite3.connect(DB, timeout=20, isolation_level=None)
hi = con.execute('select max(id) from posts').fetchone()[0] or 0

total_bands = len(range(LO, hi + 1, BAND))
done = {r[0] for r in con.execute('select band_lo from coverage where complete=1')}
partial = con.execute(
    'select band_lo, fetched, last_id from coverage where complete=0 order by band_lo').fetchall()

posts = con.execute('select count(*) from posts').fetchone()[0]
print(f'posts            : {posts:,}')
print(f'max id (hi)      : {hi:,}')
print(f'band size        : {BAND:,}')
print(f'bounds           : {LO:,} .. {hi:,}')
print(f'bands total      : {total_bands}')
print(f'bands complete   : {len(done)}')
print(f'unfinished bands : {total_bands - len(done)}')
print(f'partial bands    : {len(partial)}')
for b, f, last in partial[:5]:
    y = min(b + BAND - 1, hi)
    print(f'   band {b:,}..{y:,}  fetched={f:,}  last_id={last}')

# which unfinished band is highest (crawler works newest-first)
unfinished = [b for b in range(LO, hi + 1, BAND) if b not in done]
if unfinished:
    b = max(unfinished)
    print(f'\nhighest unfinished band: {b:,}..{min(b+BAND-1, hi):,}')
    row = con.execute('select fetched,last_id,complete from coverage where band_lo=?', (b,)).fetchone()
    print(f'   coverage row: fetched={row[0] if row else 0} last_id={row[1] if row else None} complete={row[2] if row else 0}')

print('\n=== WAL/journal state ===')
print('journal_mode:', con.execute('pragma journal_mode').fetchone()[0])
for suf in ('-wal', '-shm'):
    p = DB + suf
    print(f'{os.path.basename(p):24s}', f'{os.path.getsize(p):,}' if os.path.exists(p) else 'absent')
print('db size      :', f'{os.path.getsize(DB):,}')
con.close()
