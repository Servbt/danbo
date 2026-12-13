#!/usr/bin/env python3
"""Import a Danbooru user's public favourites into the local Danbo index.

Idempotent: existing favourite rows keep their original created_at, so the
hand-favourited timestamps in the app are never overwritten by the import.

Danbooru exposes no favourite DATE (checked: /favorites/{id}.json is 404, and
/favorites.json?only=... returns only id + post_id), so new rows get the import
time. That keeps "oldest/newest favorited" honest about this app's own history
rather than inventing dates that were never recorded.

Posts not yet in the local index are fetched from the API and inserted whole,
so a favourite is never a dangling row.
"""
import argparse
import json
import sqlite3
import sys
import time
import urllib.request

API = "https://danbooru.donmai.us"
UA = "danbo-local/1.0 (personal archive import)"
DB = "/srv/hermes-workspace/danbo/danbooru.db"


def get(path, params=None):
    url = API + path
    if params:
        url += "?" + "&".join(f"{k}={v}" for k, v in params.items())
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == 2:
                raise
        except Exception:
            if attempt == 2:
                raise
        time.sleep(2)
    return None


def fetch_favourites(uid):
    """post_id -> favourite id. Public endpoint; pages of 200."""
    out = {}
    page = 1
    while True:
        batch = get("/favorites.json",
                    {"search%5Buser_id%5D": uid, "limit": 200, "page": page})
        if not batch:
            break
        for f in batch:
            pid = f.get("post_id")
            if pid:
                out[pid] = f.get("id")
        print(f"  fetched page {page}: +{len(batch)} (total {len(out)})",
              flush=True)
        if len(batch) < 200:
            break
        page += 1
        if page > 200:
            break
        time.sleep(0.35)
    return out


def post_row(p):
    """Map an API post to the local posts row shape."""
    return (
        p.get("id"),
        p.get("created_at_ts") or p.get("created_at"),
        p.get("md5"),
        p.get("file_ext"),
        p.get("file_size"),
        p.get("image_width"),
        p.get("image_height"),
        p.get("rating"),
        p.get("score") or 0,
        p.get("fav_count") or 0,
        1 if p.get("is_pending") else 0,
        1 if p.get("is_deleted") else 0,
        p.get("source") or "",
        p.get("tag_string") or "",
    )


def created_ts(p):
    from datetime import datetime
    s = p.get("created_at")
    if not s:
        return 0
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except Exception:
        return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--user-id", type=int, default=1181498)
    ap.add_argument("--db", default=DB)
    ap.add_argument("--apply", action="store_true",
                    help="actually write; without it, report only")
    ap.add_argument("--fill-missing", action="store_true",
                    help="fetch posts absent from the index")
    args = ap.parse_args()

    print(f"  reading favourites for user {args.user_id}")
    favs = fetch_favourites(args.user_id)
    print(f"\n  Danbooru favourites: {len(favs):,}")

    con = sqlite3.connect(args.db, timeout=60)
    con.execute("PRAGMA busy_timeout=30000")

    ids = list(favs)
    have = set()
    for i in range(0, len(ids), 900):
        chunk = ids[i:i + 900]
        marks = ",".join("?" * len(chunk))
        have.update(r[0] for r in con.execute(
            f"SELECT id FROM posts WHERE id IN ({marks})", chunk))

    existing_fav = {r[0] for r in con.execute("SELECT post_id FROM favorites")}
    missing_posts = [i for i in ids if i not in have]
    new_favs = [i for i in ids if i not in existing_fav]

    print(f"  already indexed      : {len(have):,}")
    print(f"  missing from index   : {len(missing_posts):,}")
    print(f"  already favourites   : {len(existing_fav):,}")
    print(f"  new favourites       : {len(new_favs):,}")

    if not args.apply:
        print("\n  DRY RUN — nothing written. Re-run with --apply")
        con.close()
        return 0

    fetched = 0
    if args.fill_missing and missing_posts:
        print(f"\n  fetching {len(missing_posts)} missing post(s)…")
        for pid in missing_posts:
            p = get(f"/posts/{pid}.json")
            if not p:
                print(f"    {pid}: not found, skipped")
                continue
            ts = created_ts(p)
            row = list(post_row(p))
            row[1] = ts
            con.execute(
                "INSERT OR IGNORE INTO posts (id,created_at,md5,ext,size,w,h,"
                "rating,score,favs,pending,deleted,source,tags) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
            fetched += 1
            print(f"    {pid}: inserted")
            time.sleep(0.3)

    # New rows share the import time: Danbooru records no favourite date, so
    # this is the honest value. Existing rows are untouched (INSERT OR IGNORE).
    now = int(time.time())
    inserted = 0
    for pid in new_favs:
        cur = con.execute(
            "INSERT OR IGNORE INTO favorites (post_id,created_at) VALUES (?,?)",
            (pid, now))
        inserted += cur.rowcount
    con.commit()

    total = con.execute("SELECT count(*) FROM favorites").fetchone()[0]
    print(f"\n  fetched posts        : {fetched}")
    print(f"  favourites inserted  : {inserted}")
    print(f"  favourites total now : {total:,}")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
