#!/usr/bin/env python3
"""Recover md5 that danbooru censors for non-Gold accounts.

danbooru returns a blank md5 (and file_url) for posts carrying a restricted tag
(loli/shota/toddlercon) from anyone below the (currently unpurchasable) Gold
level. search.urls() builds every CDN image URL from md5, so a blank md5 means
the post displays with no image. This script re-derives the md5 from each
post's `source` -- the md5 of the source file itself -- and writes it back.

Anonymous: no API key or account needed. Idempotent and resumable -- re-running
only touches posts that still have a blank md5.

Usage:
    DANBO_DB=/path/to/danbooru.db python recover_md5.py            # dry run
    DANBO_DB=/path/to/danbooru.db python recover_md5.py --apply    # write
"""
import argparse
import os
import sqlite3
import sys
import time

import crawl

DB_PATH = os.environ.get(
    "DANBO_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "danbooru.db"))
BATCH = 200
MIN_DELAY = 0.05


def find_candidates(con):
    """id, source for every post whose md5 is blank but source is http(s)."""
    return con.execute(
        "SELECT id, source FROM posts "
        "WHERE (md5 IS NULL OR md5='') AND source LIKE 'http%' "
        "ORDER BY id").fetchall()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true",
                    help="write recovered md5 back to the DB (default is dry run)")
    args = ap.parse_args()

    if not os.path.exists(DB_PATH):
        print(f"no DB at {DB_PATH}", file=sys.stderr)
        return 1

    con = sqlite3.connect(DB_PATH, timeout=60)
    try:
        candidates = find_candidates(con)
        print(f"{len(candidates)} posts with blank md5")
        if not args.apply:
            print("(dry run) re-run with --apply to write recovered md5")

        done, last = 0, 0.0
        for pid, source in candidates:
            now = time.monotonic()
            if now - last < MIN_DELAY:
                time.sleep(MIN_DELAY - (now - last))
            last = time.monotonic()

            md5 = crawl.recover_source_md5({"id": pid, "source": source})
            if not md5:
                continue
            if args.apply:
                con.execute("UPDATE posts SET md5=? WHERE id=?", (md5, pid))
            done += 1
            print(f"  id={pid} md5={md5}")

        if args.apply:
            con.commit()
        print(f"recovered {done}/{len(candidates)} md5")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
