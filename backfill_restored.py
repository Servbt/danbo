#!/usr/bin/env python3
"""Backfill restored-md5 markers for posts recovered before markers existed.

WHY
---
crawl.upsert() has always rebuilt the md5 danbooru blanks for restricted posts,
but until recently it did not record that it had done so. Those posts carry a
real md5 and display fine, yet show no "R" badge because there is no marker.

HOW IT IDENTIFIES THEM
-----------------------
A post is recovered when the API returns a blank md5 but the archive holds one.
That is exactly the set crawl.recover_batch() fixed. The check is per-post and
authoritative: it asks the API rather than guessing from tags, because the
restricted-tag list is not published and changes.

COST
----
One API request per candidate. Candidates are restricted-tag posts only, which
is a small fraction of the archive, but the candidate query itself needs a scan.
Run with --limit to bound a session; it is resumable via the marker table.

    python3 backfill_restored.py --dry-run --limit 50
    python3 backfill_restored.py --apply --limit 500
"""
import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request

DB = os.environ.get("DANBO_DB", "/srv/hermes-workspace/danbo/danbooru.db")
API = "https://danbooru.donmai.us/posts"
UA = "danbo-local-index/1.0 (personal archive)"
DELAY = 0.25
# Tags danbooru uses to blank md5 for non-Gold accounts. Used only to NARROW the
# candidate set; the API check below is what actually decides.
RESTRICTED = ("loli", "shota", "toddlercon")


def candidates(con, limit=None):
    """Posts with a local md5, a restricted tag, and no marker yet."""
    like = " OR ".join("(' '||tags||' ') LIKE ?" for _ in RESTRICTED)
    params = [f"% {t} %" for t in RESTRICTED]
    sql = (f"SELECT id, md5 FROM posts WHERE md5 IS NOT NULL AND md5!='' "
           f"AND ({like}) "
           f"AND NOT EXISTS (SELECT 1 FROM meta m WHERE m.k='md5_restored:'||posts.id) "
           f"ORDER BY id DESC")
    if limit:
        sql += f" LIMIT {int(limit)}"
    return con.execute(sql, params).fetchall()


def api_md5(pid):
    """The md5 danbooru returns for this post, or None if blank/absent."""
    url = f"{API}/{pid}.json?only=id,md5"
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.loads(r.read().decode())
            return d.get("md5") or None
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep(1 + attempt)
        except Exception:
            time.sleep(1 + attempt)
    return "ERROR"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--db", default=DB)
    a = ap.parse_args()

    con = sqlite3.connect(a.db, timeout=60)
    con.execute("PRAGMA busy_timeout=30000")
    rows = candidates(con, a.limit)
    print(f"  {len(rows)} candidate(s) with a local md5 and a restricted tag")
    if not rows:
        return 0

    found, errors = [], 0
    for i, (pid, local) in enumerate(rows, 1):
        remote = api_md5(pid)
        if remote == "ERROR":
            errors += 1
            continue
        if remote is None:
            found.append(pid)          # API blanks it; we hold it -> recovered
        time.sleep(DELAY)
        if i % 25 == 0:
            print(f"    [{i}/{len(rows)}] recovered so far: {len(found)}")

    print(f"\n  recovered: {len(found)}   api errors: {errors}")
    if not found:
        return 0
    if not a.apply:
        print("  (dry run) re-run with --apply to write markers")
        return 0

    now = int(time.time())
    with con:
        con.executemany("INSERT OR IGNORE INTO meta(k,v) VALUES(?,?)",
                        [(f"md5_restored:{pid}", str(now)) for pid in found])
    print(f"  wrote {len(found)} marker(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
