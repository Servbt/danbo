#!/usr/bin/env python3
"""Resume the public Danbooru metadata sync from committed ID ranges."""
import argparse
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import time

import requests

import crawl
import storageguard


BAND = 50_000
PAGE = 200
DB = Path(os.environ.get('DANBO_DB', Path(__file__).with_name('danbooru.db')))
WATCH = Path('/var/lib/danbo-storage-watch/status.json')
INSERT = '''INSERT INTO posts
    (id,created_at,md5,ext,size,w,h,rating,score,favs,pending,deleted,source,tags)
    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING'''


def utc():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class Source:
    def __init__(self):
        self.http = requests.Session()
        self.http.headers.update({'User-Agent': crawl.UA})
        self.last_request = 0.0

    def query(self, tags, fields, limit):
        params = {'tags': tags, 'only': fields, 'limit': limit}
        for attempt in range(6):
            time.sleep(max(0, self.last_request + 0.25 - time.monotonic()))
            self.last_request = time.monotonic()
            wait = min(60, 2 ** (attempt + 1))
            try:
                response = self.http.get(crawl.API, params=params, timeout=(8, 35))
                if response.status_code not in (429, 500, 502, 503, 504, 520, 521, 522, 524):
                    response.raise_for_status()
                    data = response.json()
                    if not isinstance(data, list) or len(data) > limit:
                        raise ValueError('Unexpected Danbooru page')
                    return data
                retry = response.headers.get('Retry-After', '')
                if retry.isdigit():
                    wait = max(wait, int(retry))
                print(f'Danbooru HTTP {response.status_code}; retry in {wait}s', flush=True)
            except (requests.Timeout, requests.ConnectionError):
                if attempt == 5:
                    raise
            if attempt < 5:
                time.sleep(wait)
        raise RuntimeError('Danbooru unavailable; range was not advanced')

    def newest(self):
        rows = self.query('status:any order:id_desc', 'id', 1)
        if not rows or not isinstance(rows[0]['id'], int) or rows[0]['id'] <= 0:
            raise ValueError('Missing source high-water mark')
        return rows[0]['id']

    def posts(self, ids):
        expression = (f'{ids[0]}..{ids[-1]}' if ids[-1] - ids[0] + 1 == len(ids)
                      else ','.join(map(str, ids)))
        rows = self.query('id:' + expression + ' status:any', crawl.FIELDS, PAGE)
        returned = [p['id'] for p in rows]
        if len(set(returned)) != len(returned) or not set(returned).issubset(ids):
            raise ValueError('Source returned unexpected or repeated IDs')
        if any('tag_string' not in p or not p.get('created_at') for p in rows):
            raise ValueError('Source did not return the requested post metadata')
        return rows


def guard(con):
    storageguard.require_safe(con, str(DB))
    status = json.loads(WATCH.read_text())
    if not (status.get('measurement_ok') and status.get('level') in ('ok', 'warn')
            and 0 <= time.time() - status['checked_epoch'] <= 900):
        raise RuntimeError('Watchdog stale or unhealthy; sync stopped')
    if storageguard.wal_bytes(str(DB)) >= 2048 * 1024**2:
        raise RuntimeError('WAL reached 2 GiB; sync stopped')


@contextmanager
def transaction(con):
    guard(con)
    con.execute('BEGIN IMMEDIATE')
    try:
        yield
        con.execute('COMMIT')
    except BaseException:
        if con.in_transaction:
            con.rollback()
        raise


def value(con, key):
    row = con.execute('SELECT v FROM meta WHERE k=?', ('sync.' + key,)).fetchone()
    return row[0] if row else None


def save(con, key, val):
    con.execute('INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v',
                ('sync.' + key, str(val)))


def band_start(post_id):
    return max(0, post_id - 1) // BAND * BAND + 1


def prepare(con):
    with transaction(con):
        con.execute('''CREATE TABLE IF NOT EXISTS sync_bands (
            lo INTEGER PRIMARY KEY, checked_through INTEGER NOT NULL,
            requested INTEGER NOT NULL, inserted INTEGER NOT NULL, checked_at TEXT NOT NULL)''')
        if value(con, 'recent_floor') is None:
            local = con.execute('SELECT max(id) FROM posts').fetchone()[0] or 0
            save(con, 'recent_floor', band_start(local))


def stored_ids(con, ids):
    if not ids:
        return set()
    marks = ','.join('?' for _ in ids)
    return {r[0] for r in con.execute('SELECT id FROM posts WHERE id IN (' + marks + ')', ids)}


def commit_page(con, lo, previous, end, requested, posts):
    with transaction(con):
        row = con.execute('SELECT checked_through FROM sync_bands WHERE lo=?', (lo,)).fetchone()
        if (row[0] if row else lo - 1) != previous:
            raise RuntimeError('Coverage changed concurrently')
        keys = [p['id'] for p in posts]
        existing = stored_ids(con, keys)
        new = [p for p in posts if p['id'] not in existing]
        con.executemany(INSERT, crawl.post_rows(new))
        counts = Counter(tag for p in new for tag in set((p.get('tag_string') or '').split()))
        con.executemany('''INSERT INTO tags(name,local_count) VALUES(?,?)
            ON CONFLICT(name) DO UPDATE SET local_count=tags.local_count+excluded.local_count''', counts.items())
        if stored_ids(con, keys) != set(keys):
            raise RuntimeError('At least one upstream post was not stored')
        con.execute('''INSERT INTO sync_bands VALUES(?,?,?,?,?) ON CONFLICT(lo) DO UPDATE SET
            checked_through=excluded.checked_through, requested=requested+excluded.requested,
            inserted=inserted+excluded.inserted, checked_at=excluded.checked_at''',
                    (lo, end, requested, len(new), utc()))


def verify_band(con, source, lo, hi):
    row = con.execute('SELECT checked_through FROM sync_bands WHERE lo=?', (lo,)).fetchone()
    previous = row[0] if row else lo - 1
    if previous >= hi:
        return
    # Materialize only one small range. No reader snapshot is held during network I/O.
    present = {r[0] for r in con.execute('SELECT id FROM posts WHERE id BETWEEN ? AND ?',
                                        (previous + 1, hi))}
    missing = [i for i in range(previous + 1, hi + 1) if i not in present]
    if not missing:
        commit_page(con, lo, previous, hi, 0, [])
    for offset in range(0, len(missing), PAGE):
        ids = missing[offset:offset + PAGE]
        last = hi if offset + PAGE >= len(missing) else missing[offset + PAGE] - 1
        posts = source.posts(ids)
        commit_page(con, lo, previous, last, len(ids), posts)
        previous = last
    print(f'Range verified {lo}..{hi}: {len(missing)} missing IDs checked upstream', flush=True)


def sync(con, source, target):
    floor = int(value(con, 'recent_floor'))
    with transaction(con):
        save(con, 'target', target)
    # New posts become searchable first. Each range advances only inside the post transaction.
    for lo in range(band_start(target), floor - 1, -BAND):
        verify_band(con, source, lo, min(lo + BAND - 1, target))
    with transaction(con):
        save(con, 'recent_through', target)
        save(con, 'last_recent_utc', utc())
    for lo in range(min(floor - BAND, band_start(target)), 0, -BAND):
        verify_band(con, source, lo, min(lo + BAND - 1, target))
    checked = dict(con.execute('SELECT lo,checked_through FROM sync_bands'))
    expected = range(1, target + 1, BAND)
    if any(checked.get(lo, 0) < min(lo + BAND - 1, target) for lo in expected):
        raise RuntimeError('Coverage verification failed')
    with transaction(con):
        save(con, 'verified_through', target)
        save(con, 'last_success_utc', utc())
    print(f'Full coverage verified through {target} at {value(con, "last_success_utc")}', flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--status', action='store_true')
    args = parser.parse_args(argv)
    if args.status:
        with closing(sqlite3.connect(DB.as_uri() + '?mode=ro', uri=True)) as con:
            if hasattr(con, 'setconfig'):
                con.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            print(json.dumps(dict(con.execute("SELECT k,v FROM meta WHERE k LIKE 'sync.%'")), indent=2))
        return
    if sqlite3.sqlite_version != '3.54.1' or not storageguard.WAL_OBSERVATION_SUPPORTED:
        raise RuntimeError('Use the installed SQLite 3.54.1 runtime with working NOOP counters')
    with open(DB.parent / '.danbo-sync.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(crawl.connect()) as con:
            prepare(con)
            source = Source()
            with source.http:
                target = source.newest()
                sync(con, source, target)
                final_head = source.newest()
                if final_head > target:
                    sync(con, source, final_head)


if __name__ == '__main__':
    main()
