"""Online, restartable build of the compact projection for tagged searches."""
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import storageguard

FIELDS = 'id,score,favs,created_at,rating,ext'


def build(db, batch=20000):
    with closing(sqlite3.connect(db, timeout=15, isolation_level=None)) as c:
        storageguard.require_safe(c, str(db))
        values = ','.join('new.'+k for k in FIELDS.split(','))
        c.executescript(f"""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS post_rank(
            id INTEGER PRIMARY KEY, score INTEGER, favs INTEGER,
            created_at INTEGER, rating TEXT, ext TEXT);
        CREATE TRIGGER IF NOT EXISTS rank_insert AFTER INSERT ON posts BEGIN
          INSERT OR REPLACE INTO post_rank VALUES({values});
        END;
        CREATE TRIGGER IF NOT EXISTS rank_update AFTER UPDATE OF {FIELDS} ON posts BEGIN
          DELETE FROM post_rank WHERE id=old.id;
          INSERT INTO post_rank VALUES({values});
        END;
        CREATE TRIGGER IF NOT EXISTS rank_delete AFTER DELETE ON posts BEGIN
          DELETE FROM post_rank WHERE id=old.id;
        END;
        COMMIT;
        """)
        hi = c.execute("SELECT max(id) FROM posts").fetchone()[0] or 0
        row = c.execute("SELECT v FROM meta WHERE k='rank_progress'").fetchone()
        start = int(row[0]) if row else 0
        while start < hi:
            storageguard.require_safe(c, str(db))
            stop = min(start+batch,hi)
            # Read before taking the write lock. Triggers maintain concurrent edits.
            version = c.execute('PRAGMA data_version').fetchone()
            rows = c.execute(f"SELECT {FIELDS} FROM posts WHERE id>? AND id<=?",(start,stop)).fetchall()
            c.execute("BEGIN IMMEDIATE")
            if c.execute('PRAGMA data_version').fetchone()!=version:
                c.rollback()
                time.sleep(.05)
                continue
            c.executemany("INSERT OR IGNORE INTO post_rank VALUES(?,?,?,?,?,?)",rows)
            c.execute("INSERT OR REPLACE INTO meta VALUES('rank_progress',?)",(str(stop),))
            c.commit()
            start = stop
            if start % 2000000 == 0: print('processed through',start,flush=True)
            time.sleep(.02)
        storageguard.require_safe(c, str(db))
        c.execute("BEGIN")
        if c.execute("SELECT count(*) FROM posts").fetchone()!=c.execute("SELECT count(*) FROM post_rank").fetchone():
            raise RuntimeError("Incomplete rank table")
        c.commit()
        c.execute("INSERT OR REPLACE INTO meta VALUES('rank_ready','1')")
        print("ready",hi)


if __name__ == '__main__':
    build(Path(os.environ['DANBO_DB']).resolve())
