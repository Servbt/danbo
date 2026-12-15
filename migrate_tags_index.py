#!/usr/bin/env python3
"""Add the index that makes tag autocomplete fast.

WHY
---
suggest() runs three tiers of `name LIKE 'x%' ORDER BY post_count DESC`. With
only idx_tags_count, SQLite could not use the name range while ordering by
post_count, so it walked all 1.4M rows: 55-85ms per tier, ~150-200ms for a
whole suggest() on common tags like long_hair or 1girl.

idx_tags_name_pc (name COLLATE NOCASE, post_count DESC) lets one index satisfy
both the prefix range and the ranking. Measured 0.1-0.4ms, with identical
results. COLLATE NOCASE matches LIKE's default case-insensitivity.

    python3 migrate_tags_index.py --dry-run
    python3 migrate_tags_index.py --apply
"""
import argparse
import os
import sqlite3
import sys
import time

DB = os.environ.get("DANBO_DB", "/srv/hermes-workspace/danbo/danbooru.db")
DDL = ("CREATE INDEX IF NOT EXISTS idx_tags_name_pc "
       "ON tags(name COLLATE NOCASE, post_count DESC)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--db", default=DB)
    a = ap.parse_args()

    if not os.path.exists(a.db):
        print(f"no DB at {a.db}", file=sys.stderr)
        return 1

    con = sqlite3.connect(a.db, timeout=60)
    con.execute("PRAGMA busy_timeout=30000")
    tags = con.execute("SELECT count(*) FROM tags").fetchone()[0]
    have = con.execute("SELECT count(*) FROM sqlite_master "
                       "WHERE name='idx_tags_name_pc'").fetchone()[0]
    print(f"  tags rows            : {tags:,}")
    print(f"  idx_tags_name_pc     : {'present' if have else 'missing'}")

    if not a.apply:
        print("\n  dry run — would create idx_tags_name_pc")
        con.close()
        return 0

    t0 = time.time()
    con.execute(DDL)
    con.commit()
    print(f"  index built in {time.time() - t0:.1f}s")

    plan = con.execute(
        "EXPLAIN QUERY PLAN SELECT name FROM tags "
        "WHERE name LIKE 'long_hair%' ESCAPE '\\' "
        "ORDER BY post_count DESC, name LIMIT 24").fetchall()
    uses = any("idx_tags_name_pc" in str(p) for p in plan)
    print(f"  planner uses it      : {uses}")
    con.close()
    return 0 if uses else 1


if __name__ == "__main__":
    sys.exit(main())
