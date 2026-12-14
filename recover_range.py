#!/usr/bin/env python3
"""Recover a specific missing ID range, verifying against the API.

Built for the known hole 12746670..12748654, but the range is a parameter.

Rules this follows:
  * Only inserts rows for ids in the requested range, so no existing record is
    touched. Existing posts, favorites, history, tags and media are untouched --
    the INSERT is a plain insert of ids that are provably absent locally.
  * Uses crawl.upsert, so the storage guard (SG.require_safe) runs before any
    transaction opens, exactly as a normal crawl does.
  * Commits per page, so an interruption leaves a valid partial state and a
    re-run resumes rather than restarting.
  * Verifies against the API afterwards: every id the API exposes in the range
    must be present locally before the caller is told the range is complete.
    Ids the API does not expose are reported as unavailable, not as failures.

Read-only unless --apply.
"""
import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, "/srv/hermes-workspace/danbo")
import crawl

DB = os.environ.get("DANBO_DB", "/srv/hermes-workspace/danbo/danbooru.db")
API = "https://danbooru.donmai.us/posts.json"
FIELDS = ("id,created_at,md5,file_ext,file_size,image_width,image_height,"
          "rating,score,fav_count,is_pending,is_deleted,source,tag_string")


def api_ids(lo, hi):
    """Every id the API exposes in [lo, hi]."""
    out = set()
    cur = hi
    while cur >= lo:
        q = urllib.parse.quote(f"id:{lo}..{cur} order:id_desc")
        url = f"{API}?limit=200&tags={q}&only={FIELDS}"
        req = urllib.request.Request(url, headers={"User-Agent": crawl.UA})
        for attempt in range(4):
            try:
                d = json.loads(urllib.request.urlopen(req, timeout=60).read())
                break
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(3)
        if not d:
            break
        out.update(p["id"] for p in d if p.get("id"))
        low = min(p["id"] for p in d)
        if len(d) < 200:
            break
        cur = low - 1
        time.sleep(0.5)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lo", type=int, required=True)
    ap.add_argument("--hi", type=int, required=True)
    ap.add_argument("--db", default=DB)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    lo, hi = args.lo, args.hi

    con = crawl.connect()
    have = {r[0] for r in con.execute(
        "SELECT id FROM posts WHERE id>=? AND id<=?", (lo, hi))}
    want = set(range(lo, hi + 1))
    missing = sorted(want - have)
    print(f"  range        : {lo:,}..{hi:,} ({len(want):,} ids)")
    print(f"  stored       : {len(have):,}")
    print(f"  missing      : {len(missing):,}")

    if not missing:
        print("  nothing to do")
        con.close()
        return 0

    # What the API actually offers for the missing ids.
    print("  probing API …")
    available = api_ids(lo, hi) & set(missing)
    print(f"  API exposes  : {len(available):,}")
    print(f"  unavailable  : {len(missing) - len(available):,} (deleted/private)")

    if not args.apply:
        print("\n  DRY RUN — nothing written. Re-run with --apply")
        con.close()
        return 0

    inserted = 0
    failed = 0
    cur = hi
    pages = 0
    while cur >= lo:
        batch = crawl.fetch_range(lo, cur)
        if not batch:
            break
        # Only ids in the hole, so nothing existing is rewritten.
        batch = [p for p in batch if p.get("id") in available]
        if batch:
            try:
                inserted += crawl.upsert(con, batch)
            except Exception as e:
                failed += len(batch)
                print(f"  upsert failed on page {pages}: {e}")
                break
        pages += 1
        low = min(p["id"] for p in batch) if batch else cur
        print(f"  page {pages}: +{len(batch)} (lowest {low:,})", flush=True)
        if len(batch) < crawl.LIMIT:
            break
        cur = low - 1
        time.sleep(0.5)

    con.commit()

    # Verify against the API, not against our own belief.
    final = {r[0] for r in con.execute(
        "SELECT id FROM posts WHERE id>=? AND id<=?", (lo, hi))}
    still = available - final
    print(f"\n  inserted        : {inserted:,}")
    print(f"  failed          : {failed:,}")
    print(f"  unavailable     : {len(missing) - len(available):,}")
    print(f"  still missing   : {len(still):,}")
    if still:
        print(f"  NOT COMPLETE — sample: {sorted(still)[:5]}")
        con.close()
        return 3
    print("  VERIFIED COMPLETE against API")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
