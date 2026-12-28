#!/usr/bin/env python3
"""Search compact sort keys when built, with a legacy fallback for new databases."""
import random, re, sqlite3, time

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


AHEAD = 10               # pages ranked at once
WALKED = {"score": "idx_posts_score", "date": "idx_posts_new", "date_asc": "idx_posts_new"}
RANK_SECONDS = 0.15e-6   # to rank one match, on 12.8 million posts
LOOKUP_SECONDS = 40e-6   # to look one post up at best; far more while the disk is cold


def rows_for(con, ids):
    """Full rows for these ids, in the same order."""
    if not ids:
        return []
    positions = {pid: i for i, pid in enumerate(ids)}
    rows = con.execute(f"SELECT {COLS} FROM posts p WHERE p.id IN ("
                       + ",".join("?"*len(ids))+")", ids).fetchall()
    rows.sort(key=lambda r: positions[r[0]])
    return rows


def walk_order(con, tags, neg, expr, order, order_sql, need, posts):
    """The first `need` or more matches of a very common search, or None when
    ranking every match is cheaper.

    COMMON-WALK: 1girl is on two posts out of three. Ranking all nine million
    takes over a second, while going down the score index and asking each post
    whether it matches finds a page within a few hundred. The rarer the search,
    the further that goes and the less there is to rank, so it is only for the
    most common ones. How long a lookup takes depends on what the disk has at
    hand, so it gets a third of the time ranking would need, and stops as soon as
    it looks like needing more.
    """
    if order not in WALKED or not tags or not posts:
        return None
    names = tags + neg
    # The counts are for the whole site, so compare them with the newest id.
    newest = con.execute("SELECT max(id) FROM posts").fetchone()[0] or 1
    counts = dict(con.execute(
        "SELECT name, post_count FROM tags WHERE name IN ("
        + ",".join("?"*len(names)) + ")", names))
    part = {name: min(1.0, counts.get(name, 0) / newest) for name in names}
    share = 1.0
    for name in names:
        share *= part[name] if name in tags else 1-part[name]
    budget = min(part[name] for name in tags) * posts * RANK_SECONDS / 3
    if order != "score":
        budget *= 2                    # ranking by date takes twice as long
    if not share or need / share * LOOKUP_SECONDS > budget:
        return None
    # Twice what was asked for, so scrolling on does not start over every page.
    ids, began = [], time.monotonic()
    for seen, (pid, hit) in enumerate(con.execute(
            "SELECT p.id, EXISTS(SELECT 1 FROM posts_fts WHERE posts_fts MATCH ? AND rowid=p.id) "
            f"FROM posts p INDEXED BY {WALKED[order]} ORDER BY {order_sql}", (expr,)), 1):
        if hit:
            ids.append(pid)
            if len(ids) >= need*2:
                break
        if seen % 32 == 0:
            spent = time.monotonic() - began
            if spent > budget or (len(ids) < need and seen >= 64
                                  and spent * need > budget * len(ids)):
                break
    return ids if len(ids) >= need else None


def search(con, q, sort=None, page=0, limit=None, anim=None, ahead=None, posts=None):
    """Return (rows, elapsed_ms, strategy).

    `ahead`, when given, is a dict that receives the ranking around this page:
    ids, the offset of the first one, and whether the results end with them. The
    caller can take the following pages from it with rows_for().
    `posts` is how many posts there are, if known: see walk_order.
    """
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
    age_active = bool(age_cutoff(age))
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

    # Rank compact metadata first. Never load full tags or source URLs for
    # discarded hits. The legacy path below works before the online build finishes.
    if con.execute("SELECT 1 FROM meta WHERE k='rank_ready' AND v='1'").fetchone():
        descending = order not in ("old", "date_asc")
        if not extra:
            ids = walk_order(con, tags, neg, expr, order, order_sql, off+LIM, posts)
            if ids is not None:
                if ahead is not None:
                    ahead.update(ids=ids, start=0, ended=False)
                return rows_for(con, ids[off:off+LIM]), (time.time()-t0)*1000, "compact"
        # RANK-AHEAD: these sorts read every match whatever the limit, so ten pages
        # cost the same as one. Scrolling used to repeat the whole ranking per page.
        take, start = LIM, off
        if order in ("id", "new", "old") and not extra:
            sql = "SELECT rowid FROM posts_fts WHERE posts_fts MATCH ? ORDER BY rowid "
            sql += "DESC" if descending else "ASC"
            bind = [expr]
        else:
            # Narrow the FTS range while retaining the exact date predicate.
            cut = age_cutoff(age)
            if order == "hot":
                cut = max(cut or 0, int(time.time()) - 14*86400 - 1)
            band, bind = "", [expr]
            if cut:
                lo, hi = con.execute("SELECT min(id),max(id) FROM posts WHERE created_at>=?", (cut,)).fetchone()
                if lo is None:
                    return [], (time.time()-t0)*1000, "empty-window"
                band = " AND posts_fts.rowid BETWEEN ? AND ?"
                bind.extend([lo, hi])
            rank = order_sql
            if order in ("id", "new", "old"):
                rank = "posts_fts.rowid " + ("DESC" if descending else "ASC")
            if ahead is not None:
                # Matches are read oldest first, so by newest each one is the best so
                # far and has to be sorted in. There, keeping more is not free.
                take = LIM * (2 if order == "date" and page < 2 else AHEAD)
                start = off - off % take
            sql = ("SELECT p.id FROM posts_fts CROSS JOIN post_rank p ON p.id=posts_fts.rowid "
                   "WHERE posts_fts MATCH ?" + band + extra + " ORDER BY " + rank)
            bind.extend(args)
        ids = [r[0] for r in con.execute(sql+" LIMIT ? OFFSET ?", bind+[take,start])]
        if ahead is not None and take > LIM:
            ahead.update(ids=ids, start=start, ended=len(ids) < take)
            ids = ids[off-start:off-start+LIM]
        return rows_for(con, ids), (time.time()-t0)*1000, "compact"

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


# Remember failed source checks so rendering a page does not repeat them.
_MD5_RETRY = {}          # (post id, source, digest) -> monotonic time of last failure
_MD5_RETRY_TTL = 6 * 3600
# X-SOURCE-RECOVERY: fxtwitter rate-limits bursts, and a throttled lookup looks
# exactly like a dead tweet. A 6h lockout would strand posts that would succeed
# moments later, so an X failure is retried after a short cooldown instead.
_X_RETRY_TTL = 60


def source_failed(post_id, source):
    return (post_id, source, None) in _MD5_RETRY


def recover_md5_lazy(con, post_id, source, now=None, *, cache=None, expected=None):
    """Resolve a candidate only for the current post, without overwriting a known hash."""
    now = now if now is not None else time.monotonic()
    src = source or ""
    is_x = ("twitter.com/" in src) or ("x.com/" in src) or ("twimg.com/" in src)
    import crawl
    ttl = _X_RETRY_TTL if is_x or crawl.public_page(src) or crawl.attachment_ref(src) else _MD5_RETRY_TTL
    key = (post_id, source, expected)
    last = _MD5_RETRY.get(key)
    if last is not None and now - last < ttl:
        return None
    try:
        sql = "SELECT ext,size,w,h FROM posts WHERE id=? AND source=? AND coalesce(md5,'')=?"
        args = (post_id, source, expected or "")
        row = con.execute(sql, args).fetchone()
        if not row:
            return None
        ext, size, w, h = row
        match = crawl.recover_source_media({"id": post_id, "source": source, "md5": expected,
                                          "file_ext": ext, "file_size": size, "resolve_page": True,
                                          "width": w, "height": h, "copy_cache": cache if not expected else None})
        if match:
            md5, data = match
            if expected:
                if md5 != expected or con.execute(sql, args).fetchone() != row:
                    return None
            elif not crawl.store_candidate(con, post_id, md5, source, ext, size):
                return None
            _MD5_RETRY.pop(key, None)
            if cache:
                try:
                    cache(post_id, "original", md5, ext, data, crawl._MEDIA_TYPES[crawl._format(ext)])
                except (OSError, ValueError, sqlite3.Error):
                    pass  # The CDN may still work if the browsing cache is full.
            return md5
    except Exception:
        pass
    if len(_MD5_RETRY) >= 4096:
        _MD5_RETRY.pop(next(iter(_MD5_RETRY), None), None)
    _MD5_RETRY[key] = now
    return None


def is_md5_restored(con, post_id):
    """A candidate was recorded. This alone does not verify a recovered file."""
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
