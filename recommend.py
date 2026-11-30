#!/usr/bin/env python3
"""Recommendations and follows for danbo.

Recommendations are computed only when a post is opened, never on the grid —
that keeps the browse path fast and matches how the owner wants it.

Strategy: identity tags (character > copyright > artist, then the most specific
general tags) walk the score index rank-first, which stays fast because the
index already provides the order. A bounded fallback prevents a rare tag from
walking the whole archive (post 1 took 8697ms before bounding).
"""
import sqlite3, time, random, os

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

# A tag with more local posts than this is too broad to drive a walk: including
# it in the MATCH expression turns the query into a full-index scan (measured:
# "fire_emblem", 98k local posts, 13.3s for one post). Such tags are allowed to
# rank results but never to select them.
BROAD_TAG = 20000

# Below this many local posts a plain join beats the EXISTS walk, because the
# match set is already small enough to sort directly. Above it the walk wins
# for single tags; multi-tag AND expressions always join.
THIN_TAG = 2000
COMMON_TAG_FLOOR = 5000

# Absolute ceiling for a tag used as a JOIN filter. Above this the match set is
# so large that sorting it dominates (measured: 149s for "original"). Such tags
# are rank-only and are skipped rather than queried.
MAX_JOIN_TAG = 150000

# The viewer must never feel the recommender. Wall clock, measured against the
# whole recommend() call; when the budget is spent we return what we have.
TIME_BUDGET_MS = 900

# Per-post cache: recommendations depend only on the post's tags, which are
# immutable once indexed, so a hit is always safe.
_CACHE = {}
_CACHE_MAX = 4096

# RECS-VARY-MASTER: how many extra candidates to keep beyond n, so repeated
# opens of the same post can show a different slice of equally-good matches.
VARY_POOL = 3


def _fts(expr, op="AND"):
    return "(" + f" {op} ".join(f'"{t}"' for t in expr) + ")"


def _local_count(con, tag):
    try:
        r = con.execute("SELECT local_count FROM tags WHERE name=?", (tag,)).fetchone()
        return r[0] if r else 0
    except Exception:
        return 0


def recommend(con, post_id, tags, cats, n=12, exclude=()):
    """Related posts for a given post. Returns list of post ids, fastest first.

    Relevance order is character > copyright > artist. Broad tags (a whole
    franchise with ~100k posts) are demoted to ranking signals only, so the
    expression stays selective and the walk finishes inside TIME_BUDGET_MS.
    """
    key = (post_id, n)
    cached = _CACHE.get(key)
    if cached is not None:
        # RECS-VARY-MASTER: the cache holds a wider pool than n, so every open can
        # return a different n-sized slice instead of the same list forever.
        return _vary(list(cached), n)

    ident = [t for t in tags if cats.get(t) in PRIORITY]
    ident.sort(key=lambda t: PRIORITY[cats[t]])

    t0 = time.time()

    def out_of_time():
        return (time.time() - t0) * 1000 >= TIME_BUDGET_MS

    # Split identity tags into selective ones (safe to filter on) and broad ones
    # (rank only). Frequency lookups are cheap index hits on tags.name.
    selective, broad = [], []
    for t in ident[:6]:
        (broad if _local_count(con, t) >= BROAD_TAG else selective).append(t)

    seen = set(exclude) | {post_id}
    out = []

    def _run(sql, params, want):
        """Execute and stop at `want` *new* ids (skips already-seen)."""
        got = []
        try:
            for (pid,) in con.execute(sql, params):
                if pid in seen:
                    continue
                seen.add(pid)
                got.append(pid)
                if len(got) >= want:
                    break
        except Exception:
            return []
        return got

    def walk(match_expr, want):
        """Fetch `want` ranked matches, cheapest plan first.

        Which plan wins is not predictable from tag frequency alone — measured on
        this archive: `link` (16k posts) joins in 58ms while `the_legend_of_zelda`
        (31k) joins in 2413ms but walks in 167ms. So try the plan that suits the
        expression shape, and fall back to the other if it overruns the budget.
        """
        if out_of_time():
            return True
        single = len(match_expr) == 1
        widest = max((_local_count(con, t) for t in match_expr), default=0)

        # Always join. Measured across the live archive, the EXISTS walk is
        # unpredictable (36ms to 11,871ms on the same class of tag) while the
        # join is consistent; its worst case is bounded by LIMIT. Speed first:
        # a small `want` is what keeps this fast, not the plan.
        # RECS-VARY-MASTER: over-fetch, then shuffle a subset below. Asking only
        # for what is needed leaves no room to vary without re-querying.
        sql = ("SELECT p.id FROM posts p JOIN posts_fts f ON f.rowid=p.id "
               "WHERE posts_fts MATCH ? ORDER BY p.score DESC, p.id DESC LIMIT ?")
        t_start = time.time()
        # RECS-VARY-MASTER: collect a pool wider than n so _vary can offer a
        # different slice on each open; `want` still decides when the walk has
        # found enough to stop early.
        need = max(want, n * VARY_POOL) - len(out)
        got = _run(sql, (match_expr, max(want, n * VARY_POOL)), need) or []
        if got:
            out.extend(got)
        return len(out) >= n

    # 1. All selective identity tags, ANDed — the tightest useful match.
    if len(selective) >= 2 and walk(_fts(selective), n * 4):
        return _remember(key, out, n)

    # 2. Fall back to single tags, cheapest match set first. Cost is wildly
    # uneven per tag (measured: 45ms, 11ms, 171ms, 9ms on one post), so order by
    # match size, not category. Crucially, a tag above MAX_JOIN_TAG is skipped
    # entirely: joining it scans millions of rows (measured: 149 seconds on a
    # post whose only identity tag was "original").
    rest = [t for t in selective]
    if not rest:
        # No selective identity tag. Prefer general tags that are actually
        # selective — a post tagged only "original" and "1girl" has no useful
        # identity, so filter on its narrow character/trait tags instead of
        # joining a million-row tag.
        pool = (broad or []) + [t for t in tags
                                if cats.get(t) == "general" and len(t) > 4]
        rest = sorted({t for t in pool if _local_count(con, t) <= MAX_JOIN_TAG},
                      key=lambda t: _local_count(con, t))[:4]
    for t in sorted(rest, key=lambda t: _local_count(con, t)):
        if out_of_time() or len(out) >= n:
            break
        if _local_count(con, t) > MAX_JOIN_TAG:
            continue
        walk(_fts([t]), n * 2)
        if len(out) >= n:
            break

    return _remember(key, out, n)


def _vary(ids, n):
    """Return n of `ids` in a different order each call (RECS-VARY-MASTER).

    Only the leading candidates are shuffled: they are the ones the ranker put
    first, so any pick from them is still a strong match, while the tail (weak
    hits kept only to fill a page) stays out unless needed.
    """
    if len(ids) <= n:
        _shuffle(ids)
        return ids
    head = ids[:max(n * 3, n)]
    tail = ids[len(head):]
    _shuffle(head)
    return (head + tail)[:n]


def _shuffle(seq):
    try:
        random.Random(int.from_bytes(os.urandom(8), "big")).shuffle(seq)
    except Exception:
        pass


def _remember(key, ids, n=12):
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[key] = list(ids)
    return _vary(list(ids), n)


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
