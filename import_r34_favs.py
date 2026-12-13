#!/usr/bin/env python3
"""Import Rule34 favourites from an exported id list into remote_favorites.

Rule34's API has no favourites endpoint, and the site's favourites page needs a
logged-in session, so the ids come from a browser-side export. Everything else
(post data, tags, urls) is fetched through the API, which does work with the
configured key.

Rule34 records no per-item favourite date in any reachable place, so rows get
the import time. Existing rows keep theirs (INSERT OR IGNORE).

These are REMOTE items: they show in Favourites immediately but are not part of
the local tag index, so they are not tag-searchable offline. That is how Rule34
items are held throughout this app, not a limitation of this import.
"""
import argparse
import json
import sqlite3
import sys
import time
import urllib.parse
import urllib.request

DB = "/srv/hermes-workspace/danbo/danbooru.db"
API = "https://api.rule34.xxx/index.php"
UA = "danbo-local/1.0 (personal archive import)"


def load_creds(env_path="/srv/hermes-workspace/danbo/.env"):
    k = u = ""
    with open(env_path) as fh:
        for line in fh:
            line = line.strip()
            if line.startswith("RULE34_API_KEY="):
                k = line.split("=", 1)[1].strip().strip('"').strip("'")
            elif line.startswith("RULE34_USER_ID="):
                u = line.split("=", 1)[1].strip().strip('"').strip("'")
    return k, u


def fetch_post(pid, key, uid):
    """Rule34 has no per-id endpoint, so search by id and take the match."""
    q = urllib.parse.urlencode({
        "page": "dapi", "s": "post", "q": "index", "json": "1",
        "limit": 100, "id": pid, "api_key": key, "user_id": uid,
    }, safe="")
    req = urllib.request.Request(API + "?" + q, headers={"User-Agent": UA})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read().decode().strip()
            if not body:
                return None
            d = json.loads(body)
            if not isinstance(d, list):
                return None
            for p in d:
                if int(p.get("id", 0)) == int(pid):
                    return p
            return None
        except Exception:
            if attempt == 2:
                return None
            time.sleep(2)
    return None


def payload_for(p):
    """Build the same shape remote_favorites already uses."""
    pid = int(p.get("id"))
    tag_str = (p.get("tags") or "").strip()
    return {
        "id": f"r34{pid}",
        "src_id": pid,
        "source": "rule34",
        "title": "",
        "author": p.get("owner") or "",
        "author_id": None,
        "ext": (p.get("image") or "").rsplit(".", 1)[-1].lower()[:5] or "jpg",
        "rating": {"safe": "g", "questionable": "q", "explicit": "e"}.get(
            (p.get("rating") or "").lower(), "q"),
        "score": int(p.get("score") or 0),
        "favs": 0,
        "w": int(p.get("width") or 0),
        "h": int(p.get("height") or 0),
        "pages": 1,
        "tags": tag_str.split() if tag_str else [],
        "thumb": p.get("preview_url") or "",
        "sample": p.get("sample_url") or p.get("preview_url") or "",
        "original": p.get("file_url") or "",
        "page": f"https://rule34.xxx/index.php?page=post&s=view&id={pid}",
        "created_at": int(p.get("change") or 0),
        "source": p.get("source") or "",
        "is_manga": False,
        "tagcats": {},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ids_file")
    ap.add_argument("--db", default=DB)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    ids = json.load(open(args.ids_file))
    ids = sorted({int(i) for i in ids})
    print(f"  ids in file: {len(ids)}")

    key, uid = load_creds()
    if not key:
        print("  FAILED — no RULE34_API_KEY in .env")
        return 1

    con = sqlite3.connect(args.db, timeout=60)
    con.execute("PRAGMA busy_timeout=30000")
    have = {r[0] for r in con.execute(
        "SELECT uid FROM remote_favorites WHERE source='rule34'")}
    todo = [i for i in ids if f"r34{i}" not in have]
    print(f"  already favourited: {len(ids) - len(todo)}")
    print(f"  to import         : {len(todo)}")

    if not args.apply:
        print("\n  DRY RUN — nothing written. Re-run with --apply")
        con.close()
        return 0

    now = int(time.time())
    ok = miss = 0
    for n, pid in enumerate(todo, 1):
        p = fetch_post(pid, key, uid)
        if not p:
            print(f"    [{n}/{len(todo)}] {pid}: NOT FOUND on rule34")
            miss += 1
            time.sleep(0.5)
            continue
        pl = payload_for(p)
        con.execute(
            "INSERT OR IGNORE INTO remote_favorites "
            "(uid,source,created_at,payload) VALUES (?,?,?,?)",
            (pl["id"], "rule34", now, json.dumps(pl)))
        ok += 1
        if n % 10 == 0 or n == len(todo):
            print(f"    [{n}/{len(todo)}] imported {ok}, missing {miss}",
                  flush=True)
        con.commit()
        time.sleep(0.45)     # be polite: 97 requests

    total = con.execute(
        "SELECT count(*) FROM remote_favorites WHERE source='rule34'"
    ).fetchone()[0]
    print(f"\n  imported : {ok}")
    print(f"  not found: {miss}")
    print(f"  rule34 favourites now: {total}")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
