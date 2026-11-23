"""Test the proposed policy: bound WAL *bytes* and require elapsed-time stalls,
instead of refusing on a transient frame count.

Scenario A: transient burst (what actually happened) -> must NOT pause.
Scenario B: persistent reader blockage (checkpoint cannot drain) -> MUST pause.
"""
import sqlite3, tempfile, pathlib, time, sys

SCHEMA = '/srv/hermes-workspace/danbo/schema.sql'
PAGE = 4096

# proposed policy constants
WAL_GROWTH_CEILING_MB = 512      # finite upper bound on allowed WAL growth
STALL_MINUTES = 30               # genuine stall = no checkpoint progress this long
FREE_FLOOR_GIB = 8.0             # unchanged


def new_db():
    tmp = tempfile.TemporaryDirectory(prefix='policy-')
    db = pathlib.Path(tmp.name) / 't.db'
    con = sqlite3.connect(db, timeout=10, isolation_level=None)
    con.executescript(pathlib.Path(SCHEMA).read_text())
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('PRAGMA wal_autocheckpoint=1000')   # same as production
    return tmp, db, con


def observe(con):
    row = con.execute('PRAGMA wal_checkpoint(NOOP)').fetchone()
    return row[1] or 0, row[2] or 0


def wal_bytes(db):
    p = pathlib.Path(str(db) + '-wal')
    return p.stat().st_size if p.exists() else 0


def decide(pending, wb, stalled_minutes):
    """Proposed: pause only on big WAL, free floor, or a REAL elapsed stall."""
    if wb >= WAL_GROWTH_CEILING_MB * 1024 * 1024:
        return 'pause', f'WAL {wb/1e6:.0f}MB >= {WAL_GROWTH_CEILING_MB}MB ceiling'
    if stalled_minutes >= STALL_MINUTES:
        return 'pause', f'no checkpoint progress for {stalled_minutes}min'
    return 'allow', f'pending={pending} wal={wb/1e6:.0f}MB (transient)'


print('=== A: transient batch burst (no blocking reader) ===')
tmp, db, con = new_db()
worst = (0, 0)
for batch in range(30):
    for i in range(200):                      # same 200-post batch as crawl.py
        con.execute("INSERT INTO posts(id,created_at,tags) VALUES (?,0,'x')",
                    (batch * 200 + i,))
    log_f, ckpt = observe(con)
    pend = max(0, log_f - ckpt)
    wb = wal_bytes(db)
    if pend > worst[0]:
        worst = (pend, wb)
print(f'  peak pending observed : {worst[0]} frames ({worst[0]*PAGE/1024/1024:.1f} MiB)')
print(f'  peak WAL              : {worst[1]/1e6:.1f} MB')
act, why = decide(worst[0], worst[1], 0)
print(f'  OLD policy (20000 frames) -> ', 'PAUSE' if worst[0] > 20000 else 'allow')
print(f'  NEW policy                -> ', act.upper(), f'({why})')
a_ok = act == 'allow'
con.close(); tmp.cleanup()

print()
print('=== B: persistent reader blockage ===')
tmp, db, con = new_db()
reader = sqlite3.connect(db, timeout=10, isolation_level=None)
reader.execute('BEGIN'); reader.execute('SELECT count(*) FROM posts').fetchone()
for batch in range(60):                       # keep writing behind the reader
    for i in range(200):
        con.execute("INSERT INTO posts(id,created_at,tags) VALUES (?,0,'y')",
                    (batch * 200 + i,))
    if batch % 10 == 0:
        con.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
log_f, ckpt = observe(con)
pend = max(0, log_f - ckpt)
wb = wal_bytes(db)
print(f'  pending with reader blocked : {pend} frames ({pend*PAGE/1024/1024:.1f} MiB)')
print(f'  WAL                         : {wb/1e6:.1f} MB')
# simulate elapsed stall: checkpointed not advancing for 31 min
act_s, why_s = decide(pend, wb, 31)
print(f'  NEW policy @31min stall     -> ', act_s.upper(), f'({why_s})')
# and ceiling alone
act_c, why_c = decide(pend, WAL_GROWTH_CEILING_MB * 1024 * 1024, 0)
print(f'  NEW policy @ceiling         -> ', act_c.upper(), f'({why_c})')
b_ok = act_s == 'pause' and act_c == 'pause'
reader.rollback(); reader.close(); con.close(); tmp.cleanup()

print()
print(f'RESULT: {"PASS" if a_ok and b_ok else "FAIL"} '
      f'(transient allowed={a_ok}, blockage paused={b_ok})')
sys.exit(0 if (a_ok and b_ok) else 1)
