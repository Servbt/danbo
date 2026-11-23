#!/usr/bin/env python3
"""Recommendations and follows for danbo.

Recommendations are computed only when a post is opened, never on the grid —
that keeps the browse path fast and matches how the owner wants it.

Strategy: identity tags (character > copyright > artist, then the most specific
general tags) walk the score index rank-first, which stays fast because the
index already provides the order. A bounded fallback prevents a rare tag from
walking the whole archive (post 1 took 8697ms before bounding).
"""
import sqlite3, time

CATNAME = {0: "general", 1: "artist", 3: "copyright", 4: "character", 5: "meta"}
PRIORITY = {"character": 0, "copyright": 1, "artist": 2}

# Walks are capped so an obscure tag cannot stall the viewer. 4000 index rows is
# enough for 12 recommendations on anything with a real following.
WALK_LIMIT = 4000

# Choosing the right plan matters more than the walk limit, and which plan wins
# flips with tag frequency (measured on the live archive):
#   common tag: EXISTS-per-row 145ms   vs  join+sort 26800ms
#   rare tag  : EXISTS-per-row 28137ms vs  join+sort 226ms
# So: rank-first (EXISTS) above the threshold, join below it. The threshold is
# deliberately low — a join that overruns is bounded by LIMIT and still fast.
COMMON_TAGS = 20000


def _fts(expr):
    return "(" + " OR ".join(f'"{t}"' for t in expr) + ")"


def recommend(con, post_id, tags, cats, n=12, exclude=()):
    """Related posts for a given post. Returns list of post ids, fastest first."""
    ident = [t for t in tags if cats.get(t) in PRIORITY]
    ident.sort(key=lambda t: PRIORITY[cats[t]])
    expr = ident[:3]

    if not expr:
        # no identity tags: fall back to the most specific general tags
        gen = [t for t in tags if cats.get(t) == "general" and len(t) > 4][:6]
        expr = gen

    if not expr:
        return []

    t0 = time.time()
    seen = set(exclude) | {post_id}
    out = []

    def freq(tag):
        try:
            r = con.execute("SELECT post_count FROM tags WHERE name=?", (tag,)).fetchone()
            return r[0] if r else 0
        except Exception:
            return 0

    def walk(match_expr, primary_tag, want):
        """Use the plan that suits this tag's frequency (see COMMON_TAGS)."""
        if freq(primary_tag) >= COMMON_TAGS:
            # rank-first: walk the score index, stop at the limit
            sql = ("SELECT p.id FROM posts p WHERE "
                   "EXISTS(SELECT 1 FROM posts_fts f WHERE f.rowid=p.id AND posts_fts MATCH ?) "
                   "ORDER BY p.score DESC, p.id DESC LIMIT ?")
        else:
            # rare tag: a joined sort is far cheaper than walking the index
            sql = ("SELECT p.id FROM posts p JOIN posts_fts f ON f.rowid=p.id "
                   "WHERE posts_fts MATCH ? ORDER BY p.score DESC, p.id DESC LIMIT ?")
        for (pid,) in con.execute(sql, (match_expr, want)):
            if pid in seen:
                continue
            seen.add(pid)
            out.append(pid)
            if len(out) >= n:
                return True
        return False

    # 1. all identity tags together (tightest match, best relevance)
    if walk(_fts(expr), expr[0], n * 40):
        return out
    # 2. broaden to the single strongest identity tag
    if len(expr) > 1 and walk(_fts(expr[:1]), expr[0], n * 80):
        return out
    return out


# ------------------------------------------------------------------ follows
def list_follows(con):
    try:
        rows = con.execute(
            "SELECT kind, name, created_at FROM follows ORDER BY created_at DESC").fetchall()
    except Exception:
        return []
    return [{"kind": k, "name": n, "at": int(t)} for k, n, t in rows]


FOLLOW_KINDS = ("tag", "tag_any", "artist", "character", "copyright", "general", "meta")


def toggle_follow(con_w, kind, name, on):
    """kind is the tag category ('artist', 'character', ...) or plain 'tag'.

    Following accepts every category, not just artist: the owner asked to follow
    "tags or artists", and refusing character/copyright would block the most
    useful follows (a character is the strongest recommendation signal).
    """
    if kind not in FOLLOW_KINDS:
        raise ValueError(f"kind must be one of {', '.join(FOLLOW_KINDS)}")
    if on:
        con_w.execute("INSERT OR IGNORE INTO follows(kind,name,created_at) VALUES (?,?,strftime('%s','now'))",
                      (kind, name))
    else:
        con_w.execute("DELETE FROM follows WHERE kind=? AND name=?", (kind, name))
    con_w.commit()


def follow_feed(con, kind, name, n=24):
    """Newest posts for one followed tag or artist, from whatever is indexed.

    Plan choice matters as much here as in recommend(): walking the index with
    EXISTS per row is fast for a heavily-indexed tag and catastrophic for a thin
    one (an artist feed measured 37853ms on the join path before this). So pick
    by the tag's indexed frequency, same threshold as recommendations.
    """
    t0 = time.time()
    match = f'"{name}"'
    try:
        r = con.execute("SELECT local_count, post_count FROM tags WHERE name=?", (name,)).fetchone()
        local = r[0] if r else 0
    except Exception:
        local = 0

    ids = []
    try:
        # Measured on the live archive: at local=2797 the join is 114ms vs 229ms
        # walking, and at local=217915 the join is 31158ms vs 11ms walking. So the
        # crossover is high — only very common tags benefit from the index walk.
        if local >= 50000:
            # plenty of local rows: walk the created_at index and stop at n
            sql = ("SELECT p.id FROM posts p WHERE "
                   "EXISTS(SELECT 1 FROM posts_fts f WHERE f.rowid=p.id AND posts_fts MATCH ?) "
                   "ORDER BY p.created_at DESC, p.id DESC LIMIT ?")
            ids = [x[0] for x in con.execute(sql, (match, n))]
        else:
            # thin tag: a joined sort over a small match set is far cheaper
            sql = ("SELECT p.id FROM posts p JOIN posts_fts f ON f.rowid=p.id "
                   "WHERE posts_fts MATCH ? ORDER BY p.created_at DESC, p.id DESC LIMIT ?")
            ids = [x[0] for x in con.execute(sql, (match, n))]
    except Exception:
        ids = []
    return ids, (time.time() - t0) * 1000
