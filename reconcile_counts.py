#!/usr/bin/env python3
"""Reconcile coverage counters with reality. Never invents completeness.

THE PROBLEM
-----------
`coverage.fetched` was written incrementally by the old crawler
(`fetched = fetched + n` per batch). Any run that revisited a band inflated it,
because INSERT OR IGNORE suppressed the duplicate rows but not the counter. Four
bands are affected, the worst reporting 165,262 posts inside a 50,000-id band.

WHY DENSITY IS NOT COMPLETENESS
-------------------------------
Marking a band complete because it holds >90% of its id range is unsound: band
12,700,001 measured 96% and was still missing 1,985 consecutive real posts.
A count can never prove nothing was skipped.

SEMANTICS PRESERVED FROM THE EXISTING SCHEMA
--------------------------------------------
`coverage.last_id` is the LOWEST id confirmed inside the band, per schema.sql and
crawl.py -- not the highest. This tool keeps that meaning.

TWO SEPARATE FACTS
------------------
  coverage.fetched  -- rows actually stored in the band (a local fact)
  sync_ranges       -- whether every id was verified (a proof; sync.py's job)

Modes:
  --report           show drift; writes nothing (default)
  --repair-counts    correct `fetched` only. Does NOT touch `complete`.
  --show-complete    list bands whose complete flag disagrees with the count,
                     for a human to decide; marks nothing.

Read-only unless --repair-counts is given.
"""
import argparse
import json
from contextlib import closing, nullcontext
import sync
import sys
import time

DB = sync.DB
BAND = sync.BAND


def collect(con):
    rows = con.execute(
        "SELECT band_lo,fetched,last_id,complete FROM coverage "
        "ORDER BY band_lo").fetchall()
    out = []
    for lo, fetched, last_id, complete in rows:
        actual = con.execute(
            "SELECT count(*) FROM posts WHERE id>=? AND id<?",
            (lo, lo + BAND)).fetchone()[0]
        out.append({"band_lo": lo, "fetched": fetched, "actual": actual,
                    "drift": actual - fetched, "last_id": last_id,
                    "complete": complete})
    return out


def repair(con):
    # Recount inside the transaction rather than trusting an earlier report.
    repaired = 0
    for lo, in con.execute("SELECT band_lo FROM coverage").fetchall():
        actual, previous = con.execute(
            "SELECT (SELECT count(*) FROM posts WHERE id BETWEEN ? AND ?), fetched "
            "FROM coverage WHERE band_lo=?", (lo, lo+BAND-1, lo)).fetchone()
        if actual == previous:
            continue
        with sync.transaction(con):
            con.execute("UPDATE coverage SET fetched=(SELECT count(*) FROM posts "
                        "WHERE id BETWEEN ? AND ?), updated_at=? WHERE band_lo=?",
                        (lo, lo+BAND-1, int(time.time()), lo))
        repaired += 1
    return repaired


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--repair-counts", action="store_true")
    ap.add_argument("--show-complete", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    if a.report and a.repair_counts:
        ap.error("Choose either report or repair")
    lock = sync.acquire_lock(a.db) if a.repair_counts else nullcontext()
    with lock, closing(sync.connect(a.db, want_write=a.repair_counts)) as con:
        repaired = repair(con) if a.repair_counts else 0
        rows = collect(con)
    drift = [r for r in rows if r["drift"]]

    if a.json:
        print(json.dumps({"repaired": repaired, "bands": len(rows), "drift": drift}, indent=2))
    else:
        print(f"  bands            : {len(rows):,}")
        print(f"  bands with drift : {len(drift):,}")
        if drift:
            drift.sort(key=lambda r: -abs(r["drift"]))
            print("\n  largest drift:")
            for r in drift[:10]:
                print(f"    lo={r['band_lo']:>10,} stored={r['actual']:>6,} "
                      f"reported={r['fetched']:>7,} drift={r['drift']:+,} "
                      f"complete={r['complete']}")
        if a.show_complete:
            # Report, do not decide. A count cannot establish completeness, so
            # disagreeing flags are shown for a human to resolve.
            suspect = [r for r in drift if r["complete"]]
            print(f"\n  complete flag disagrees with count: {len(suspect)}")
            for r in suspect:
                print(f"    lo={r['band_lo']:>10,} drift={r['drift']:+,}")

    if a.repair_counts and not a.json:
        print(f"  repaired {repaired} counter(s); remaining drift: {len(drift)}")
    return int(a.repair_counts and bool(drift))


if __name__ == "__main__":
    sys.exit(main())
