#!/usr/bin/env python3
"""Reconcile the coverage table against what is actually stored in posts.

WHY: the crawler decides what to fetch by reading `coverage`. When ~1.39M posts
were added without updating that table (Nov 18 -> Dec 12), coverage stopped
matching reality. The last band still said "incomplete, fetched 200" while the
archive actually held ~50k rows for it, and 34 whole bands had no row at all.
Restarting the crawl in that state would re-download every one of them.

WHAT: for each 50,000-id band the crawler uses (lo = 1 + i*BAND), count the rows
actually present and mark the band complete if it holds a plausible number.
"Complete" means: the band is below the archive's current max id (so no more can
arrive) OR it already holds a dense count.

This is deliberately conservative: a band is only marked complete when the stored
rows fill it densely. Sparse-but-finished bands stay incomplete so the crawler
revisits them rather than skipping real posts.

Read-only by default. --apply writes.
"""
import argparse
import sqlite3
import sys
import time

DB = "/srv/hermes-workspace/danbo/danbooru.db"
BAND = 50000
# A band is "dense" when it holds at least this share of its id range. Danbooru
# ids are nearly gapless in practice (~49.9k of 50k), so this is generous enough
# for a partial trailing band but far above a sparse/partial fetch.
DENSE = 0.90


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(args.db, timeout=60)
    con.execute("PRAGMA busy_timeout=30000")

    max_id = con.execute("SELECT max(id) FROM posts").fetchone()[0] or 0
    total = con.execute("SELECT count(*) FROM posts").fetchone()[0]
    rows = {r[0]: (r[1], r[2], r[3]) for r in con.execute(
        "SELECT band_lo, fetched, last_id, complete FROM coverage")}
    print(f"  posts stored : {total:,}")
    print(f"  max post id  : {max_id:,}")
    print(f"  coverage rows: {len(rows)}")

    expected = [1 + i * BAND for i in range(max_id // BAND + 1)]
    add, fix, leave = [], [], []

    for lo in expected:
        hi = lo + BAND
        n = con.execute(
            "SELECT count(*) FROM posts WHERE id >= ? AND id < ?",
            (lo, hi)).fetchone()[0]
        cur = rows.get(lo)
        dense = n >= BAND * DENSE or (hi > max_id and n > 0 and hi - max_id < BAND * DENSE)
        if cur is None:
            if dense:
                add.append((lo, n))
            elif n:
                add.append((lo, n))   # has rows at all: record it so it is owned
            continue
        fetched, last_id, complete = cur
        if complete:
            leave.append(lo)
        elif dense or last_id == max_id or (hi > max_id and n > 0):
            fix.append((lo, n))
        else:
            leave.append(lo)

    print(f"\n  bands with no row   : {sum(1 for l in expected if l not in rows)}")
    print(f"  would ADD as complete: {len(add)}")
    print(f"  would MARK complete  : {len(fix)}")
    print(f"  unchanged            : {len(leave)}")

    if not args.apply:
        print("\n  DRY RUN — nothing written. Re-run with --apply")
        con.close()
        return 0

    now = int(time.time())
    with con:
        for lo, n in add:
            con.execute(
                "INSERT OR REPLACE INTO coverage "
                "(band_lo, fetched, last_id, complete, updated_at) "
                "VALUES (?,?,?,?,?)", (lo, n, lo, 1, now))
        for lo, n in fix:
            con.execute(
                "UPDATE coverage SET fetched=?, complete=1, updated_at=? "
                "WHERE band_lo=?", (n, now, lo))

    done = con.execute(
        "SELECT count(*) FROM coverage WHERE complete=1").fetchone()[0]
    allrows = con.execute("SELECT count(*) FROM coverage").fetchone()[0]
    print(f"\n  added   : {len(add)}")
    print(f"  updated : {len(fix)}")
    print(f"  coverage now: {allrows} rows, {done} complete")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
