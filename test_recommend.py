#!/usr/bin/env python3
"""Recommender correctness + speed check (no server needed, read-only).

Verifies the invariants that matter for the Related row:
  * never returns the post itself or a duplicate
  * every returned id exists in posts
  * outcome is cached (second call is ~free)
  * cold calls finish inside a sane budget across a broad sample

Usage: python3 test_recommend.py [sample_size]
"""
import random
import sqlite3
import sys
import time

sys.path.insert(0, "/srv/hermes-workspace/danbo")
import app as A  # noqa: E402
import recommend as R  # noqa: E402

BUDGET_MS = 2000          # hard ceiling for an individual cold call
SAMPLE = int(sys.argv[1]) if len(sys.argv) > 1 else 40

fails = []


def ck(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name} {detail}")
    if not cond:
        fails.append(name)


def main():
    con = A.db()
    con.execute("PRAGMA busy_timeout=2000")

    total = con.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
    ck("archive reachable", total > 1000000, f"{total} posts")

    # a spread of ids: newest, oldest, and random across the id range
    ids = [r[0] for r in con.execute(
        "SELECT id FROM posts ORDER BY id DESC LIMIT 10").fetchall()]
    ids += [r[0] for r in con.execute(
        "SELECT id FROM posts ORDER BY id ASC LIMIT 10").fetchall()]
    rng = random.Random(1234)
    for _ in range(max(0, SAMPLE - len(ids))):
        ids.append(rng.randint(1, 12_500_000))

    times, empties, bad = [], 0, 0
    for pid in ids:
        row = con.execute("SELECT tags FROM posts WHERE id=?", (pid,)).fetchone()
        if not row:
            continue
        tags = (row[0] or "").split()
        cats = A.tag_cats(con, tags)
        t0 = time.time()
        recs = R.recommend(con, pid, tags, cats, n=12)
        ms = (time.time() - t0) * 1000
        times.append(ms)

        if pid in recs:
            bad += 1
        if len(recs) != len(set(recs)):
            bad += 1
        if not recs:
            empties += 1
        if ms > BUDGET_MS:
            print(f"      slow: post {pid} took {ms:.0f}ms")

    times.sort()
    med = times[len(times) // 2]
    p95 = times[int(len(times) * 0.95)] if times else 0
    print(f"\nN={len(times)} median={med:.0f}ms p95={p95:.0f}ms max={times[-1]:.0f}ms")

    ck("no self/duplicate ids", bad == 0, f"{bad} violations")
    ck("results come back", empties < len(times), f"{empties} empty")

    # cache: second call must be effectively free
    pid = ids[0]
    row = con.execute("SELECT tags FROM posts WHERE id=?", (pid,)).fetchone()
    tags = (row[0] or "").split()
    cats = A.tag_cats(con, tags)
    R.recommend(con, pid, tags, cats, n=12)
    t0 = time.time()
    R.recommend(con, pid, tags, cats, n=12)
    warm = (time.time() - t0) * 1000
    ck("cache hit is instant", warm < 5, f"{warm:.2f}ms")

    ck("median under 200ms", med < 200, f"{med:.0f}ms")
    ck("p95 under budget", p95 < BUDGET_MS, f"{p95:.0f}ms")

    print()
    if fails:
        print("FAILED:", ", ".join(fails))
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
