#!/usr/bin/env python3
"""Top up the archive with newly published posts.

The band crawler runs backwards through history, so it never sees new uploads.
This walks forward from the highest id we already hold and inserts everything
above it, then optionally sweeps any bands the crawler hasn't reached.

Measured cost of the forward pass: a few seconds — Danbooru publishes roughly
6-7k posts/day and one page is 200.
"""
import json, os, sqlite3, sys, time, urllib.parse, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crawl

DB = os.environ.get("DANBO_DB", "/srv/hermes-workspace/danbo/danbooru.db")
API = "https://danbooru.donmai.us/posts.json"


def newest_remote():
    url = f"{API}?limit=1&tags={urllib.parse.quote('order:id_desc')}"
    req = urllib.request.Request(url, headers={"User-Agent": crawl.UA})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())[0]["id"]


def main():
    con = crawl.connect()
    t0 = time.time()
    before = con.execute("SELECT count(*) FROM posts").fetchone()[0]
    have = con.execute("SELECT max(id) FROM posts").fetchone()[0] or 0
    remote = newest_remote()
    print(f"local max id {have} · remote max id {remote}", flush=True)

    if remote <= have:
        print("already current — nothing to do")
    else:
        added = 0
        hi = remote
        # walk down from the remote head to what we already hold
        while hi > have:
            batch = crawl.fetch_range(have, hi)
            if not batch:
                break
            added += crawl.upsert(con, batch)
            lowest = min(p["id"] for p in batch)
            print(f"  +{len(batch)} (lowest {lowest})", flush=True)
            if len(batch) < crawl.LIMIT:
                break
            hi = lowest - 1
        print(f"new posts: {added:,}", flush=True)

    # Keep the tag dictionary honest: recount only the new tags, never wipe
    # categories or global counts (that was a real corruption bug once).
    try:
        import tags as T
        n, missing = T.from_posts(con)
        print(f"tags recounted: {n:,} (missing from api list: {missing})", flush=True)
    except Exception as e:
        print("tag recount skipped:", e, flush=True)

    after = con.execute("SELECT count(*) FROM posts").fetchone()[0]
    print(f"total {after:,} (+{after-before:,}) in {time.time()-t0:.1f}s", flush=True)
    con.close()


if __name__ == "__main__":
    main()
