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
import sqlite3
import sys
import time

DB = "/srv/hermes-workspace/danbo/danbooru.db"
BAND = 50000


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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--repair-counts", action="store_true")
    ap.add_argument("--show-complete", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    con = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True, timeout=60
                          ) if not a.repair_counts else sqlite3.connect(
                              a.db, timeout=60)
    con.execute("PRAGMA busy_timeout=30000")
    rows = collect(con)
    drift = [r for r in rows if r["drift"]]

    if a.json:
        print(json.dumps({"bands": len(rows), "drift": drift}, indent=2))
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

    if not a.repair_counts:
        print("\n  report only — nothing written")
        con.close()
        return 0

    now = int(time.time())
    with con:
        for r in drift:
            # Counter correction ONLY. `complete` and `last_id` are left alone:
            # a wrong count does not, by itself, prove the band was misverified,
            # and resetting it would discard a genuine verification.
            con.execute("UPDATE coverage SET fetched=?, updated_at=? "
                        "WHERE band_lo=?", (r["actual"], now, r["band_lo"]))
    after = collect(con)
    still = [r for r in after if r["drift"]]
    print(f"\n  repaired {len(drift)} counter(s); remaining drift: {len(still)}")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
