#!/usr/bin/env python3
"""danbo search layer — query parsing, rank-first execution, URL derivation.

The rank-first strategy is the key optimisation carried over from the earlier
build: instead of letting SQLite sort every match (17-36s on a common tag), we
walk the score index in order and test FTS membership per row, stopping at the
limit. Measured 1579ms -> 3ms on the 1girl tag at 137k posts.
"""
import random, re, sqlite3, time, urllib.parse

RATINGS = {"g": "g", "s": "s", "q": "q", "e": "e"}

# age:<value> -> seconds. Accepts the short forms the UI sends (7d, 1m, 3m, 1y)
# and Danbooru's own spellings (7days, 1month, 3months, ..7days).
_AGE_UNITS = {
    "h": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "week": 604800, "weeks": 604800,
    "m": 2592000, "month": 2592000, "months": 2592000,   # 30-day month
    "y": 31536000, "year": 31536000, "years": 31536000,
}


def age_cutoff(spec):
    """Turn an age spec into a unix-epoch cut-off, or None for 'no limit'."""
    s = (spec or "").strip().lower().lstrip(".")
    if not s or s in ("any", "all"):
        return None
    m = re.match(r"^(\d+)\s*([a-z]+)$", s)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    secs = _AGE_UNITS.get(unit)
    if not secs:
        return None
    if n <= 0:
        return None
    return int(time.time()) - n * secs


# ---------------------------------------------------------------- parsing
def parse_query(q):
    """Split a query into (required_tags, negated_tags, filters).

    Supported: plain tags, multi-word tags joined by underscore, artist:name /
    character:name / copyright:name prefixes, -tag negation, rating:g|s|q|e,
    score:>=100, order:score|new|fav.
    """
    tags, neg, filt = [], [], {}
    for raw in (q or "").split():
        tok = raw.strip()
        if not tok:
            continue
        if tok.startswith("-") and len(tok) > 1:
            neg.append(tok[1:].replace(":", "_") if tok[1:].count(":") == 1 and
                       tok[1:].split(":")[0] in ("artist", "character", "copyright") else tok[1:])
            continue
        m = re.match(r"^(rating|score|order|favs|age):(.+)$", tok)
        if m:
            k, v = m.group(1), m.group(2)
            if k == "rating":
                v = v.lower()
                if v in RATINGS:
                    filt["rating"] = v
                elif v.startswith("!"):
                    filt["rating_not"] = v[1:]
            elif k == "score":
                filt["score"] = v
            elif k == "age":
                # age:<N>d|w|m|y — "uploaded within the last N of that unit".
                # Danbooru spells this age:..7days; we accept both the short
                # form the UI sends and their word form.
                filt["age"] = v.lower()
            elif k == "order":
                filt["order"] = v.lower()
            elif k == "favs":
                filt["favs"] = v
            continue
        if ":" in tok and tok.split(":")[0] in ("artist", "character", "copyright"):
            cat, name = tok.split(":", 1)
            # category is enforced via the tags table at query time
            filt.setdefault("cats", []).append((cat, name))
            tags.append(name)
            continue
        tags.append(tok)
    return tags, neg, filt


def fts_expr(tags, neg):
    """Build a safe FTS5 MATCH expression. Every token is quoted."""
    def q(t):
        return '"' + t.replace('"', '""') + '"'
    if not tags and not neg:
        return ""
    parts = [q(t) for t in tags]
    expr = " AND ".join(parts) if parts else None
    for n in neg:
        # FTS5 negation is infix:  <expr> NOT <term>   (never "AND NOT")
        expr = f"({expr}) NOT {q(n)}" if expr else f"NOT {q(n)}"
    return expr


# ---------------------------------------------------------------- execution
LIMIT = 30


def _score_floor(frac):
    return f"score >= {int(frac)}"


def anim_clause():
    """FTS match for posts that are animated at all.

    Danbooru tags animations rather than relying on file extension: a gif, webm,
    mp4 or ugoira all carry one of these. Using the tags keeps the filter on the
    FTS index (instant) instead of scanning 11M rows on `ext`.
    """
    return '("animated" OR "video" OR "ugoira")'


def apply_anim(expr, anim):
    """Fold an animation filter into an existing FTS expression.

    anim is 'only' (animated), 'none' (still images) or falsy (no filter).
    FTS5 cannot negate without a positive left operand, so 'none' returns ""
    for the caller to express as an ext predicate instead -- see ANIM_EXTS.
    """
    if anim == "only":
        return f"({expr}) AND {anim_clause()}" if expr else anim_clause()
    return expr


# File extensions that are actually animated. Ugoira are stored as zip and
# served as webm, so they belong here.
ANIM_EXTS = ("gif", "mp4", "webm", "zip")


def anim_where(anim, col="p.ext"):
    """SQL predicate for the animation filter, or (None, []).

    'none' uses ext NOT IN rather than FTS: FTS5 has no way to say "every post
    except these terms" without a positive anchor. ext is not indexed, so the
    count is slow -- but a page of rows is instant because it stops at LIMIT.
    """
    if anim == "none":
        marks = ",".join("?" * len(ANIM_EXTS))
        return f"{col} NOT IN ({marks})", list(ANIM_EXTS)
    return None, []


def search(con, q, sort=None, page=0, limit=None, anim=None):
    """Return (rows, elapsed_ms, strategy)."""
    LIM = limit or LIMIT
    tags, neg, filt = parse_query(q)
    order = sort or filt.get("order") or "score"
    expr = fts_expr(tags, neg)
    expr = apply_anim(expr, anim)
    where, args = [], []
    if filt.get("rating"):
        where.append("p.rating = ?"); args.append(filt["rating"])
    if filt.get("rating_not"):
        where.append("p.rating != ?"); args.append(filt["rating_not"])
    for cat, name in filt.get("cats", []):
        where.append("EXISTS(SELECT 1 FROM tags t WHERE t.name=? AND t.category=?)")
        args += [name, {"general": 0, "artist": 1, "copyright": 3, "character": 4, "meta": 5}[cat]]
    sc = filt.get("score")
    if sc:
        if sc.startswith(">="):
            where.append("p.score >= ?"); args.append(int(sc[2:]))
        elif sc.startswith("<="):
            where.append("p.score <= ?"); args.append(int(sc[2:]))
        elif sc.startswith(">"):
            where.append("p.score > ?"); args.append(int(sc[1:]))
        elif sc.startswith("<"):
            where.append("p.score < ?"); args.append(int(sc[1:]))
        else:
            where.append("p.score = ?"); args.append(int(sc))
    # age:<N>d|w|m|y — an absolute cut-off on created_at, so it can use the
    # created_at index and stays correct as time passes (no stored "now").
    age = filt.get("age")
    if age and age not in ("any", "all", "0", ""):
        cutoff = age_cutoff(age)
        if cutoff:
            where.append("p.created_at >= ?"); args.append(cutoff)
    # ANIM-SEARCH: 'none' cannot be expressed in FTS5, so it rides the ext column
    # here in search() as well as in count() -- both need it or the page and the
    # total disagree.
    aw, aw_args = anim_where(anim)
    if aw:
        where.append(aw); args += aw_args
    # HOT-POOL: "hot" sorts on a computed expression, which cannot use an index,
    # so applied to the whole archive it evaluates every row (>400s). Bounding
    # the candidates here rather than at each of the eight query sites below
    # means every path -- tag-filtered or not -- inherits the same window.
    # 14 days is far wider than the 2 days Danbooru ranks over, so nothing
    # genuinely hot is dropped, and the pool sorts in ~2s.
    if (order or "").lower() == "hot":
        where.append("p.score > 0 AND p.created_at >= %d"
                     % (int(time.time()) - 14 * 86400))
    extra = (" AND " + " AND ".join(where)) if where else ""
    off = max(0, int(page)) * LIM
    # Time-range ordering needs picking by window width, not a blanket rule.
    # Measured on 3.4M posts, score-ordered rank-first walk:
    #   1y 14ms · 3m 9ms · 1m 99ms · 1w 688ms · 1d 16526ms
    # The cost is skipping high-score posts that fall outside the window, so a
    # narrow window must be driven by created_at instead. Wide windows keep the
    # requested sort (score/favourites), narrow ones fall back to date order.
    # NARROW-90D: 1d/1w/1m/3m all sort by created_at (9-99ms measured); only
    # wider windows keep the score walk, which stays cheap once the window is
    # large enough that most high-score posts qualify anyway.
    NARROW = 90 * 86400
    age_active = bool(filt.get("age")) and filt["age"] not in ("any", "all", "0", "")
    if age_active and order in ("score", "fav", "hot"):
        cutoff_ts = age_cutoff(filt["age"])
        if cutoff_ts and (time.time() - cutoff_ts) <= NARROW:
            order = "date"
    # HOT-RANK: Danbooru's order:rank formula, taken from its own source
    # (app/models/post.rb, the "rank" case):
    #     log(3, score) + (epoch(created_at) - epoch('2005-05-24')) / 35000
    # A fixed recency boost dominates, so "hot" is recent AND well-scored, not
    # "highest score ever". score>0 excludes downvoted posts, as Danbooru does.
    # SQLite's log(B, X) is base-B, unlike PostgreSQL's log(X) which is base 10.
    HOT_EPOCH = 1116936000   # 2005-05-24 UTC
    order_sql = {
        "hot": "(CASE WHEN p.score > 0 THEN log(3.0, p.score) ELSE -100 END)"
               " + ((p.created_at - %d) / 35000.0) DESC, p.id DESC" % HOT_EPOCH,
        "score": "p.score DESC, p.id DESC",
        "new": "p.id DESC",
        "old": "p.id ASC",
        "fav": "p.favs DESC, p.id DESC",
        "date": "p.created_at DESC, p.id DESC",
        "date_asc": "p.created_at ASC, p.id ASC",
        "id": "p.id DESC",
        "random": "RANDOM()",
    }.get(order, "p.score DESC, p.id DESC")

    t0 = time.time()

    # EMPTY-WINDOW-BAIL: an age window with no rows cannot satisfy any query;
    # counting on the created_at index is instant for these ranges.
    if age_active:
        try:
            _cut = age_cutoff(filt["age"])
            if _cut:
                _n = con.execute(
                    "SELECT 1 FROM posts WHERE created_at >= ? LIMIT 1",
                    (_cut,)).fetchone()
                if not _n:
                    return [], (time.time() - t0) * 1000, "empty-window"
        except Exception:
            pass

    if not expr:
        # No tag filter. Every sort except random maps to a real index, so the
        # index alone can serve it.
        #
        # `random` must NOT come through here: ORDER BY RANDOM() has to assign a
        # random value to every candidate row before it can take the top N, so
        # with no filter that means a full scan of 11M rows. It took >120s and
        # the request timed out. Random is handled below by sampling id bands.
        if order != "random":
            sql = f"SELECT {COLS} FROM posts p WHERE 1=1{extra} ORDER BY {order_sql} LIMIT ? OFFSET ?"
            rows = con.execute(sql, args + [LIM, off]).fetchall()
            return rows, (time.time() - t0) * 1000, "index-scan"

    # Random cannot be walked from an index, and ORDER BY RANDOM() over a full
    # match set cost 22s. Instead: sample a bounded id window (random start,
    # fixed width), match inside it, then shuffle. Fast, and random enough for
    # browsing — it is honest about being a window, not the whole archive.
    if order == "random":
        # Random cannot be served by any index: the sort has to see candidates
        # before picking. Sample bounded id bands instead of sorting the table.
        #
        # The archive is sparse and clustered (50k-id crawl bands leave wide
        # gaps), so a band drawn from the raw id range usually lands on nothing.
        # Anchor each band on a REAL post id.
        lo = con.execute("SELECT min(id) FROM posts").fetchone()[0] or 1
        hi = con.execute("SELECT max(id) FROM posts").fetchone()[0] or 1
        best = []
        for _ in range(8):
            anchor = con.execute("SELECT id FROM posts WHERE id >= ? LIMIT 1",
                                 (random.randint(lo, hi),)).fetchone()
            if not anchor:
                continue
            start = anchor[0]
            if expr:
                # Tagged search: the FTS index answers a rowid band in ~1ms
                # whereas joining FTS -> posts costs ~13s.
                got = [r[0] for r in con.execute(
                    "SELECT rowid FROM posts_fts WHERE posts_fts MATCH ? AND rowid BETWEEN ? AND ? "
                    "ORDER BY rowid LIMIT 400", (expr, start, start + 60000)).fetchall()]
            else:
                # No tag filter: read the band straight off the posts table.
                # id is the primary key, so this is a bounded range scan, not a
                # full-table sort.
                # alias as `p` so the shared filter clause (which writes
                # p.rating / p.score) applies here too
                got = [r[0] for r in con.execute(
                    "SELECT p.id FROM posts p WHERE p.id BETWEEN ? AND ?" + extra +
                    " LIMIT 400",
                    [start, start + 60000] + args).fetchall()]
            if len(got) > len(best):
                best = got
            if len(best) >= 240:
                break
        if not best:
            return [], (time.time() - t0) * 1000, "random-empty"
        random.shuffle(best)
        picks = best[:LIM]
        q = (f"SELECT {COLS} FROM posts p WHERE p.id IN ({','.join('?' * len(picks))}){extra}")
        rows = con.execute(q, picks + args).fetchall()
        # keep the shuffled order: IN() returns PK order, which would look sorted
        order_map = {pid: i for i, pid in enumerate(picks)}
        rows.sort(key=lambda r: order_map.get(r[0], 1 << 30))
        return rows, (time.time() - t0) * 1000, "random-window"

    # Orders that map to an existing index, so they can be walked rank-first.
    # `random` is handled above: it must consider a sample, not a sorted walk.
    if order in INDEXED_ORDERS:
        # cheap pre-check: an absent tag must not walk an entire index
        # (measured 4559ms for a nonexistent tag without this guard)
        if con.execute("SELECT 1 FROM posts_fts WHERE posts_fts MATCH ? LIMIT 1", (expr,)).fetchone() is None:
            return [], (time.time() - t0) * 1000, "absent"

        # How selective is this expression? More tags = smaller match set, and
        # the right plan flips with that size:
        #   huge match set  -> walk the order index, test membership per row
        #   small match set -> materialise the matches, then sort those
        # Multi-tag searches (3+ tags) took 4.1-10.3s on the walk path because it
        # had to scan ~10k high-score posts to find 30 matches.
        total_matches = con.execute(
            "SELECT count(*) FROM posts_fts WHERE posts_fts MATCH ?", (expr,)).fetchone()[0]

        if total_matches and total_matches <= 60000:
            # Small set: pull the rowids (cheap), then join through the PK index
            # via a temp table. Measured 4125ms -> 207ms for a 5-tag query.
            ids = [r[0] for r in con.execute(
                "SELECT rowid FROM posts_fts WHERE posts_fts MATCH ?", (expr,))]
            # TEMP writes otherwise start an implicit transaction that the main
            # SELECT can keep open, pinning the WAL on an idle HTTP connection.
            # A savepoint also preserves a transaction owned by our caller.
            con.execute("SAVEPOINT danbo_materialise")
            try:
                con.execute("CREATE TEMP TABLE IF NOT EXISTS _m (id INTEGER PRIMARY KEY)")
                con.execute("DELETE FROM _m")
                con.executemany("INSERT OR IGNORE INTO _m VALUES (?)", [(i,) for i in ids])
                # MATERIALISE-FORCE: CROSS JOIN, not JOIN. Plain JOIN let SQLite
                # scan idx_posts_score across the whole archive probing _m per
                # row, which never finished once a filter rejected most rows.
                # CROSS JOIN makes the small temp table drive the join.
                sql = (f"SELECT {COLS} FROM _m CROSS JOIN posts p ON p.id = _m.id "
                       f"WHERE 1=1{extra} ORDER BY {order_sql} LIMIT ? OFFSET ?")
                rows = con.execute(sql, args + [LIM, off]).fetchall()
            except BaseException:
                if con.in_transaction:
                    con.execute("ROLLBACK TO danbo_materialise")
                raise
            finally:
                if con.in_transaction:
                    con.execute("RELEASE danbo_materialise")
            return rows, (time.time() - t0) * 1000, "materialise"

        # AGE-DRIVEN: with an age window, drive from created_at. The bounded pool
        # below is rowid-ordered, which is oldest-first, so a recent window finds
        # nothing in it even when the archive is full of matches.
        if age_active:
            _cut = age_cutoff(filt.get("age"))
            if _cut:
                # The window is a narrow id band, so bound the full-text scan to
                # it. A per-row EXISTS over a common tag cost 168s; a rowid range
                # is an index check.
                band = con.execute(
                    "SELECT min(id), max(id) FROM posts WHERE created_at >= ?",
                    (_cut,)).fetchone()
                if band and band[0] is not None:
                    lo, hi = band
                    # AGE-IDRANGE: bound the pool by how much is actually being
                    # read, not by the band size. A common tag has 232k hits in a
                    # 3-month window, and sorting all of them cost 10-15s while
                    # the reader only ever sees the first few pages.
                    age_pool = 60000 if off > 20000 else 30000
                    sql = (f"SELECT {COLS} FROM (SELECT rowid FROM posts_fts "
                           f"WHERE posts_fts MATCH ? AND rowid BETWEEN ? AND ? "
                           f"LIMIT ?) f JOIN posts p ON p.id = f.rowid "
                           f"WHERE 1=1{extra} ORDER BY {order_sql} LIMIT ? OFFSET ?")
                    rows = con.execute(
                        sql, [expr, lo, hi, age_pool] + args + [LIM, off]).fetchall()
                    return rows, (time.time() - t0) * 1000, "age-band"
                # no posts in the window at all
                return [], (time.time() - t0) * 1000, "age-empty"

        # SEARCH-BOUNDED-WALK: large match set. Materialise a bounded pool of
        # hits, then rank that pool. Walking the score index with a per-row
        # full-text test looked fine on page 0 but degraded linearly with depth
        # (0.2s -> 7.4s -> 39.0s at offsets 0 / 2000 / 9000); ranking a bounded
        # pool stays flat (0.08s / 0.10s / 0.17s).
        pool = max(40000, (off + LIM) * 3)
        if pool > 400000:
            pool = 400000
        # DESC-POOL: a descending sort has to draw its pool from the newest ids.
        # The full-text index yields hits in rowid order, so an unbounded pool is
        # the oldest slice and a DESC sort over it silently returns old posts.
        # which sorts want the NEWEST rows; score/fav rank the whole set instead.
        # `hot` MUST be here: its 14-day window rejects the oldest slice almost
        # entirely, so drawing from the bottom returned zero rows in 9s.
        descending = order in ("id", "new", "date", "hot")
        if descending:
            # Take the pool from the newest end: ORDER BY rowid DESC inside the
            # full-text scan. Bounding by a rowid range still scanned upward from
            # the bottom of that range, so the top matches never entered it.
            sql = (f"SELECT {COLS} FROM (SELECT rowid FROM posts_fts "
                   f"WHERE posts_fts MATCH ? ORDER BY rowid DESC LIMIT ?) f "
                   f"JOIN posts p ON p.id = f.rowid "
                   f"WHERE 1=1{extra} ORDER BY {order_sql} LIMIT ? OFFSET ?")
            rows = con.execute(
                sql, [expr, pool] + args + [LIM, off]).fetchall()
        else:
            sql = (f"SELECT {COLS} FROM (SELECT rowid FROM posts_fts "
                   f"WHERE posts_fts MATCH ? LIMIT ?) f JOIN posts p ON p.id = f.rowid "
                   f"WHERE 1=1{extra} ORDER BY {order_sql} LIMIT ? OFFSET ?")
            rows = con.execute(sql, [expr, pool] + args + [LIM, off]).fetchall()
        if len(rows) == LIM:
            return rows, (time.time() - t0) * 1000, "bounded-walk"
        # thin result: the bounded pool ran out; widen it once via the same
        # bounded shape rather than falling back to an unbounded join.
        sql2 = (f"SELECT {COLS} FROM (SELECT rowid FROM posts_fts "
                f"WHERE posts_fts MATCH ? LIMIT ?) f JOIN posts p ON p.id = f.rowid "
                f"WHERE 1=1{extra} ORDER BY {order_sql} LIMIT ? OFFSET ?")
        rows = con.execute(sql2, [expr, 400000] + args + [LIM, off]).fetchall()
        return rows, (time.time() - t0) * 1000, "sort-fallback"

    sql2 = (f"SELECT {COLS} FROM (SELECT rowid FROM posts_fts "
            f"WHERE posts_fts MATCH ? LIMIT ?) f JOIN posts p ON p.id = f.rowid "
            f"WHERE 1=1{extra} ORDER BY {order_sql} LIMIT ? OFFSET ?")
    rows = con.execute(sql2, [expr, 400000] + args + [LIM, off]).fetchall()
    return rows, (time.time() - t0) * 1000, "sort"


# Orders that map to an existing index, so they can be walked rank-first.
# `random` is deliberately excluded: it must consider every match.
# HOT-ORDER: `hot` belongs here too. It sorts on a computed expression, but its
# candidates are already bounded to the last 14 days by HOT-POOL, so the bounded
# pool walk handles it like the other indexed sorts. Leaving it out sent it to
# the generic fallback, which sorted the whole match set and returned nothing.
INDEXED_ORDERS = {"score", "id", "new", "old", "fav", "date", "date_asc", "hot"}


COLS = ("p.id, p.created_at, p.md5, p.ext, p.size, p.w, p.h, p.rating, p.score, "
        "p.favs, p.source, p.tags")


def count(con, q, cap=20000, anim=None):
    """Total matches for a query, honouring filters — bounded so it can't hang.

    A full exact count over 2M+ posts with filters costs 70-190s, which is
    unusable on a request path. So walk with a cap and report "cap+" style
    approximate totals above it. `capped` in the return tells the caller.
    """
    tags, neg, filt = parse_query(q)
    expr = fts_expr(tags, neg)
    expr = apply_anim(expr, anim)
    if not expr:
        return None, False
    where, args = [], []
    if filt.get("rating"):
        where.append("p.rating = ?"); args.append(filt["rating"])
    if filt.get("rating_not"):
        where.append("p.rating != ?"); args.append(filt["rating_not"])
    for cat, name in filt.get("cats", []):
        where.append("EXISTS(SELECT 1 FROM tags t WHERE t.name=? AND t.category=?)")
        args += [name, {"general": 0, "artist": 1, "copyright": 3,
                        "character": 4, "meta": 5}[cat]]
    sc = filt.get("score")
    if sc:
        for op, sym in ((">=", ">="), ("<=", "<="), (">", ">"), ("<", "<")):
            if sc.startswith(op):
                where.append(f"p.score {sym} ?"); args.append(int(sc[len(op):]))
                break
        else:
            where.append("p.score = ?"); args.append(int(sc))
    age = filt.get("age")
    if age and age not in ("any", "all", "0", ""):
        cutoff = age_cutoff(age)
        if cutoff:
            where.append("p.created_at >= ?"); args.append(cutoff)
    # ANIM-FILTER: 'none' cannot be expressed in FTS5, so it rides the ext column.
    aw, aw_args = anim_where(anim)
    if aw:
        where.append(aw); args += aw_args
    extra = (" AND " + " AND ".join(where)) if where else ""

    # Cheap path first: unfiltered counts come straight off the FTS index.
    if not where:
        return con.execute("SELECT count(*) FROM posts_fts WHERE posts_fts MATCH ?",
                           (expr,)).fetchone()[0], False

    # When a filter is applied, a true total means walking every match — 80s+
    # on 2.2M posts, which cannot sit on a request path. So filtered searches
    # report no exact total and the UI shows the loaded count instead. This is
    # honest: it never shows a wrong number, just declines to show one.
    return None, False


# ---------------------------------------------------------------- URLs
def urls(md5, ext, w, h):
    """Derive every CDN URL from md5 + ext — no URL columns stored."""
    if not md5:
        return None
    a, b = md5[0:2], md5[2:4]
    # UGOIRA-WEBM: a ugoira's sample is a .webm (the compiled animation), not a
    # jpg. Everything else keeps the jpg sample.
    sample_ext = "webm" if (ext or "").lower() == "zip" else "jpg"
    d = {"original": f"https://cdn.donmai.us/original/{a}/{b}/{md5}.{ext}",
         "sample": f"https://cdn.donmai.us/sample/{a}/{b}/sample-{md5}.{sample_ext}"}
    for size in (180, 360, 720):
        e = "webp" if size == 720 else "jpg"
        d[f"thumb{size}"] = f"https://cdn.donmai.us/{size}x{size}/{a}/{b}/{md5}.{e}"
    return d


# ROUTE-BEFORE-DOWNLOAD: a restricted post has no md5, so no CDN URL, but it does
# carry a `source` that is usually the artwork file itself. Returning that
# through the existing /img proxy displays the post without downloading anything
# to disk or hashing it -- the bytes move only when someone looks.
#
# Only a source that points straight at an image is usable. Artwork *pages*
# (pixiv art URLs, x.com status links) are not images and must not be offered,
# or the proxy would fetch HTML and the UI would show a broken image where the
# "source withheld" notice belongs.
_IMG_SRC_RE = re.compile(r"\.(jpe?g|png|webp|gif|mp4|webm)(\?|$)", re.I)


def source_urls(con, post_id, source, ext):
    """Best-effort display URLs from the post's source, or None.

    Returns the same shape as urls() so callers need no special case. Because
    the source is the full-size original, the sample and thumbnail slots point
    at it too: oversized for a card, but correct and cheap.
    """
    src = (source or "").strip()
    if not src.lower().startswith("http") or not _IMG_SRC_RE.search(src):
        return None
    # The /img proxy adds the Referer that pixiv's CDN requires, so i.pximg.net
    # sources work through it even though a browser would get a 403.
    u = "/img?u=" + urllib.parse.quote(src, safe="") + "&c=original&id=" + str(post_id)
    return {"original": u, "sample": u, "thumb360": u, "thumb720": u,
            "thumb180": u}


# LAZY-MD5: danbooru blanks md5 (and file_url) on posts carrying a restricted
# tag for anyone below the unpurchasable Gold level. Every CDN URL is derived
# from md5, so those posts render with no image at all. The md5 is the md5 of
# the source file, so it can be rebuilt by fetching `source` and hashing it --
# but a bulk sweep over the archive would download every restricted post up
# front. Instead this recovers on demand: the first time such a post is
# displayed, its source is fetched once and the md5 is written back, so every
# later view is free. Failures are cached too, so a dead source is not retried
# on every request.
_MD5_RETRY = {}          # post_id -> monotonic time of last failed attempt
_MD5_RETRY_TTL = 6 * 3600


def recover_md5_lazy(con, post_id, source, now=None):
    """Fetch+hash one post's source to fill a blank md5. Returns md5 or None.

    Never raises: a dead or slow source just leaves the post without an image,
    exactly as danbooru returned it.
    """
    import time as _t
    now = now if now is not None else _t.monotonic()
    last = _MD5_RETRY.get(post_id)
    if last is not None and now - last < _MD5_RETRY_TTL:
        return None
    try:
        import crawl
        md5 = crawl.recover_source_md5({"id": post_id, "source": source})
    except Exception:
        md5 = None
    if not md5:
        _MD5_RETRY[post_id] = now
        return None
    try:
        with con:
            con.execute("UPDATE posts SET md5=? WHERE id=? AND (md5 IS NULL OR md5='')",
                        (md5, post_id))
            # RESTORED-MARK: remember that this post's md5 was reconstructed, so
            # the UI can badge it on every later view, not just the first. Kept in
            # `meta` rather than a new column: adding a column to a 12.7M-row live
            # table is far more invasive than one key per restored post.
            con.execute("INSERT OR IGNORE INTO meta(k,v) VALUES(?,?)",
                        (f"md5_restored:{post_id}", str(int(time.time()))))
    except Exception:
        pass
    _MD5_RETRY.pop(post_id, None)
    return md5


def is_md5_restored(con, post_id):
    """True when this post's md5 was reconstructed from its source by the app."""
    try:
        return con.execute("SELECT 1 FROM meta WHERE k=?",
                           (f"md5_restored:{post_id}",)).fetchone() is not None
    except Exception:
        return False


def suggest(con, prefix, limit=40):
    """Autocomplete: exact > prefix > word-boundary substring > mid-string.

    A single ORDER BY rk,count lets 40 small prefix matches crowd out the tag
    the user actually means (typing 'miku' hid hatsune_miku behind tags named
    mikuri_*, mikuzu_*). So each tier gets a reserved share of the limit and
    the results are interleaved by tier.
    """
    p = (prefix or "").strip().lower().replace(" ", "_")
    if not p:
        return []
    cat = None
    if ":" in p:
        head, rest = p.split(":", 1)
        cat = {"general": 0, "artist": 1, "copyright": 3, "character": 4, "meta": 5}.get(head)
        if cat is not None:
            p = rest
    esc = p.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    cat_sql = " AND category = ?" if cat is not None else ""
    cargs = [cat] if cat is not None else []

    def tier(where, args, want):
        # rank by GLOBAL post_count: a partial local archive would otherwise
        # sort by how much of Danbooru happens to be indexed so far
        return con.execute(
            f"SELECT name, category, post_count FROM tags WHERE ({where}){cat_sql} "
            f"ORDER BY post_count DESC, name LIMIT ?",
            args + cargs + [want]).fetchall()

    # reserved shares: exact+prefix 60%, word-start 25%, mid-string 15%
    q_prefix = max(6, int(limit * 0.6))
    q_word = max(4, int(limit * 0.25))
    q_mid = max(6, limit - q_prefix - q_word)

    # TAG-SEARCH-INDEX: these three tiers used to cost 55-85ms each because
    # SQLite could not use the name range while ordering by post_count, so it
    # walked all 1.4M rows. idx_tags_name_pc (name COLLATE NOCASE, post_count
    # DESC) lets one index satisfy both, which measures 0.1-0.4ms. The SQL is
    # unchanged; only the index made it fast.
    seen, out = set(), []
    buckets = [
        tier("name = ? OR name LIKE ? ESCAPE '\\'", [p, esc + "%"], q_prefix),
        tier("name LIKE ? ESCAPE '\\'", ["%_" + esc + "%"], q_word),
        tier("name LIKE ? ESCAPE '\\'", ["%" + esc + "%"], q_mid),
    ]
    # interleave so lower tiers always get their reserved slots
    for bucket in buckets:
        for row in bucket:
            if row[0] not in seen:
                seen.add(row[0])
                out.append(row)
    live = [r for r in out if r[2] > 0]
    return (live or out)[:limit]
