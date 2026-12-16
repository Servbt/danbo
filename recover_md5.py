#!/usr/bin/env python3
"""Check candidate hashes for posts missing original metadata.

Only matching media format and byte length qualify. A candidate does not
prove the original has been saved.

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
MIN_DELAY = 0.05


def find_candidates(con):
    """Metadata for every post whose md5 is blank but source is http(s)."""
    return con.execute(
        "SELECT id, source, ext, size FROM posts "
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
        for pid, source, ext, size in candidates:
            now = time.monotonic()
            if now - last < MIN_DELAY:
                time.sleep(MIN_DELAY - (now - last))
            last = time.monotonic()

            md5 = crawl.recover_source_md5({"id": pid, "source": source,
                                             "file_ext": ext, "file_size": size})
            if not md5:
                continue
            if args.apply and not crawl.store_candidate(con, pid, md5, source, ext, size):
                continue
            done += 1
            print(f"  id={pid} md5={md5}")

        print(f"candidates {done}/{len(candidates)} md5")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
