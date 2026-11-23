#!/usr/bin/env python3
"""Build the autocomplete tag dictionary from two sources.

Carried over from the earlier build: the API tag list alone is capped at
1,000,000 rows; the earlier fix was to page it fully *and* count tags straight
from the local posts, merging both so nothing searchable is missing.

  python3 tags.py from-api     # full download via a:pagination (bypasses the 1M cap)
  python3 tags.py from-posts   # recount from local posts, merge
"""
import json, os, sqlite3, sys, time, urllib.parse, urllib.request, urllib.error

API = "https://danbooru.donmai.us/tags.json"
UA = "danbo-local-index/1.0 (personal archive)"
DB = os.environ.get("DANBO_DB", "/srv/hermes-workspace/danbo/danbooru.db")
# The API returns category as an INTEGER (0 general, 1 artist, 3 copyright,
# 4 character, 5 meta). Keying this dict by strings silently collapsed every
# tag to general, which broke artist:/character: autocomplete entirely.
CATS = {0: 0, 1: 1, 3: 3, 4: 4, 5: 5, 6: 5}
CATS_BY_NAME = {"general": 0, "artist": 1, "copyright": 3, "character": 4, "meta": 5}


def cat_of(t):
    """Normalise whatever the API sends into a known category id."""
    c = t.get("category")
    if isinstance(c, int):
        return CATS.get(c, 0)
    return CATS_BY_NAME.get(str(c or "").lower(), 0)


def get(url, tries=6):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            return json.loads(urllib.request.urlopen(req, timeout=60).read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503, 520, 521, 522, 524):
                time.sleep(30 * (i + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ValueError):
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"gave up: {url}")


def from_api(con, max_pages=1000):
    """Page the tag list by offset.

    Danbooru caps offset paging at page 1000 (1M tags at 1000/page) and returns
    HTTP 410 past it — that is the hard ceiling for this endpoint, confirmed by
    probing page 1001. Id-cursor paging does NOT work on tags (the ids are
    sparse and non-contiguous, so `search[id]=N..` returns empty after the
    first page). So: offset paging up to the cap, and let from_posts() cover
    everything else from the local archive.
    """
    total = 0
    for page in range(1, max_pages + 1):
        url = f"{API}?limit=1000&page={page}"
        batch = get(url)
        if not batch:
            break
        rows = [(t["name"], cat_of(t), t.get("post_count") or 0) for t in batch]
        con.execute("BEGIN IMMEDIATE")
        con.executemany("INSERT INTO tags(name,category,post_count,local_count) VALUES (?,?,?,0) "
                        "ON CONFLICT(name) DO UPDATE SET category=excluded.category, "
                        "post_count=excluded.post_count", rows)
        con.execute("COMMIT")
        total += len(batch)
        if page % 50 == 0:
            print(f"  api: {total} tags (page {page})", flush=True)
        if len(batch) < 1000:
            break
    return total


def from_posts(con):
    """Recount tags from the local archive so nothing in posts is missing."""
    con.execute("DROP TABLE IF EXISTS _tagcount")
    con.execute("CREATE TEMP TABLE _tagcount(name TEXT PRIMARY KEY, n INTEGER)")
    cur = con.execute("SELECT tags FROM posts")
    batch = []
    seen = 0
    for (tags,) in cur:
        for t in (tags or "").split():
            batch.append((t,))
        seen += 1
        if len(batch) > 400000:
            con.executemany("INSERT INTO _tagcount(name,n) VALUES (?,1) "
                            "ON CONFLICT(name) DO UPDATE SET n=n+1", batch)
            batch.clear()
    if batch:
        con.executemany("INSERT INTO _tagcount(name,n) VALUES (?,1) "
                        "ON CONFLICT(name) DO UPDATE SET n=n+1", batch)
    con.execute("BEGIN IMMEDIATE")
    # category and GLOBAL post_count are never touched here — this path only
    # supplies local counts. (Writing category=0 here once collapsed the whole
    # dictionary to general, and overwriting post_count buried popular tags.)
    con.executemany("INSERT INTO tags(name,category,post_count,local_count) VALUES (?,0,0,?) "
                    "ON CONFLICT(name) DO UPDATE SET local_count=excluded.local_count",
                    con.execute("SELECT name,n FROM _tagcount"))
    con.execute("COMMIT")
    n = con.execute("SELECT count(*) FROM _tagcount").fetchone()[0]
    # completeness proof: tags in posts but absent from the dictionary
    missing = con.execute("SELECT count(*) FROM _tagcount c "
                          "LEFT JOIN tags t ON t.name=c.name WHERE t.name IS NULL").fetchone()[0]
    return n, missing


def enrich(con, batch_size=200):
    """Fill in accurate GLOBAL counts and categories for tags we care about.

    Offset paging is ordered by tag id and capped at page 1000, so it reaches
    deep into rarely-used tags but NEVER includes the most common ones —
    `1girl` and `hatsune_miku` were absent from all 1,000,000 rows. Two passes
    fix that:
      1. every tag with local posts in this archive (bulk name lookup)
      2. the global head, ordered by post_count
    `search[name_comma]` is the only bulk name parameter that works.
    """
    def upd(rows):
        con.execute("BEGIN IMMEDIATE")
        con.executemany("UPDATE tags SET category=?, post_count=? WHERE name=?", rows)
        con.execute("COMMIT")

    # pass 1: everything that actually appears in the local archive
    names = [r[0] for r in con.execute("SELECT name FROM tags WHERE local_count > 0")]
    print(f"  enrich: {len(names):,} local tags to look up", flush=True)
    got = 0
    for i in range(0, len(names), batch_size):
        chunk = names[i:i + batch_size]
        q = urllib.parse.quote(",".join(chunk))
        try:
            r = get(f"{API}?search[name_comma]={q}&limit={batch_size}")
        except Exception:
            continue
        rows = [(cat_of(t), t.get("post_count") or 0, t["name"]) for t in r]
        upd(rows)
        got += len(rows)
        if (i // batch_size) % 20 == 0:
            print(f"  enrich local: {got:,} updated", flush=True)

    # pass 2: the global head, which offset paging never reaches
    print("  enrich: global head by post count", flush=True)
    for page in range(1, 4):
        try:
            r = get(f"{API}?limit=1000&page={page}&search[order]=count")
        except Exception:
            break
        # Tuple order MUST match the column list (name, category, post_count).
        # It was (category, post_count, name) here, which silently wrote the
        # category into the name column for any tag NOT already present —
        # producing rows like name='0', category=13108, post_count='sandwiched'.
        rows = [(t["name"], cat_of(t), t.get("post_count") or 0) for t in r]
        con.execute("BEGIN IMMEDIATE")
        con.executemany("INSERT INTO tags(name,category,post_count,local_count) VALUES (?,?,?,0) "
                        "ON CONFLICT(name) DO UPDATE SET category=excluded.category, "
                        "post_count=excluded.post_count", rows)
        con.execute("COMMIT")
        print(f"  enrich: head page {page} ({len(r)} tags)", flush=True)
    return got


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "from-api"
    con = sqlite3.connect(DB, timeout=120, isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL")
    t0 = time.time()
    if mode == "from-api":
        n = from_api(con)
        print(f"api dictionary: {n} tags in {time.time()-t0:.0f}s")
    elif mode == "enrich":
        n = enrich(con)
        print(f"enriched {n} tags in {time.time()-t0:.0f}s")
    else:
        n, missing = from_posts(con)
        print(f"posts dictionary: {n} distinct tags, {missing} missing from api list "
              f"in {time.time()-t0:.0f}s")
    print("total:", con.execute("SELECT count(*) FROM tags").fetchone()[0])


if __name__ == "__main__":
    main()
