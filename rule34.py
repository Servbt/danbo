"""Rule34 (rule34.xxx) search adapter.

A booru, so the shape is close to Danbooru — but it differs in ways that matter:

- The API is key-gated. Since Aug 2025 every request needs `api_key` and
  `user_id`, which live in .env and are never sent to the browser. Without a
  key the host answers `"Missing authentication..."` with HTTP 200, so a
  response must be checked for a JSON list before it is trusted.
- Paging is by `pid` (0-based page index), not an offset.
- Post searches require credentials. Public autocomplete supplies ranked tags
  and counts independently of the post search API.
- The CDN serves images without a Referer, unlike Pixiv.

No crawling and no local storage: this is a search pass-through.
"""

import json
import threading
from collections import OrderedDict
import re
import os
import time
import urllib.parse
import urllib.request

import r34tagcache as TC

BASE = "https://api.rule34.xxx/index.php"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"

# The documented ceiling is 60 requests per 60 seconds. This adapter is called
# once per scroll, well under that, but the cap is recorded here so any future
# bulk use has to think about it.
MAX_PAGE = 500

# rule34 sorts via an inline tag: sort:score:desc. Values it does not support
# (random) are left off, which returns its own default order.
SORTS = {
    "score": "sort:score:desc",
    # TIME-SORT: rule34 silently ignores sort:date and sort:change — both
    # directions return the same unordered set. The working field is
    # sort:updated, which orders by the post's change (upload) timestamp.
    "date": "sort:updated:desc",
    "date_asc": "sort:updated:asc",
    "id": "sort:id:desc",
    "old": "sort:id:asc",
    "fav": "sort:score:desc",
    # rule34 random IS supported: sort:random. An empty string here silently
    # fell through to its default newest-first order, which made Random look
    # like "newest id".
    "random": "sort:random",
    "": "",
}


class Rule34Error(RuntimeError):
    pass


# rule34 tag types -> this app's category names (same vocabulary as Danbooru).
# 0 general, 1 artist, 3 copyright, 4 character, 5 meta.
TAG_TYPES = {0: "general", 1: "artist", 3: "copyright", 4: "character",
             5: "meta", 6: "deprecated"}

_CAT_CACHE = {}
_CAT_TIMES = []
_BULK_DONE = {"at": 0, "next_pid": 0}
_BULK_TTL = 1800
_CAT_PER_MIN = 12   # sub-budget; the API allows 60/min overall
_MAX_TAG_LOOKUPS = 2  # per search: the query tag plus one wildcard
_CAT_ORDER = ["artist", "copyright", "character", "meta", "general"]


# Words that are almost never artists. Anything in here is looked up last, so the
# budget goes to names that plausibly ARE artists/copyrights/characters.
_COMMON_GENERAL = {
    "1girl", "1boy", "2girls", "2boys", "3girls", "multiple_girls",
    "multiple_boys", "solo", "solo_focus", "female", "male", "duo",
    "absurdres", "highres", "commentary", "commentary_request", "translation_request",
    "blue_eyes", "red_eyes", "green_eyes", "brown_eyes", "yellow_eyes",
    "purple_eyes", "grey_eyes", "orange_eyes", "heterochromia",
    "blonde_hair", "brown_hair", "black_hair", "white_hair", "red_hair",
    "blue_hair", "pink_hair", "purple_hair", "green_hair", "grey_hair",
    "silver_hair", "orange_hair", "multicolored_hair", "gradient_hair",
    "long_hair", "short_hair", "medium_hair", "twintails", "ponytail",
    "braid", "bangs", "ahoge", "hair_ornament", "hairband", "hairclip",
    "large_breasts", "small_breasts", "medium_breasts", "huge_breasts",
    "flat_chest", "cleavage", "nipples", "pussy", "penis", "cum",
    "spread_legs", "lying", "standing", "sitting", "kneeling",
    "looking_at_viewer", "looking_away", "looking_back", "smile", "blush",
    "open_mouth", "closed_mouth", "parted_lips", "tongue", "teeth",
    "simple_background", "white_background", "transparent_background",
    "clothes", "nude", "naked", "dress", "skirt", "shirt", "panties",
    "thighhighs", "pantyhose", "gloves", "boots", "jewelry", "earrings",
    "video", "animated", "sound", "webm", "mp4",
}


def _bulk_load(pages=3, timeout=20):
    """Fill _CAT_CACHE from bulk tag pages. Cheap: ~1000 tags per request.

    Returns True if every page succeeded.
    """
    import re as _re
    if _BULK_DONE["at"] and (time.time() - _BULK_DONE["at"]) < _BULK_TTL:
        return True
    k, u = _creds()
    ok = True
    for pg in range(pages):
        pid = _BULK_DONE["next_pid"] + pg
        q = urllib.parse.urlencode([
            ("page", "dapi"), ("s", "tag"), ("q", "index"),
            ("limit", 1000), ("pid", pid),
            ("api_key", k), ("user_id", u)])
        try:
            req = urllib.request.Request(BASE + "?" + q,
                                         headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                text = r.read().decode("utf-8", "replace")
        except Exception:
            ok = False
            break
        found = 0
        for m in _re.finditer(
                r'<tag type="(\d+)"[^>]*count="(\d+)"[^>]*name="([^"]+)"', text):
            _CAT_CACHE[m.group(3)] = TAG_TYPES.get(int(m.group(1)), "general")
            found += 1
        if not found:
            break
    if ok:
        _BULK_DONE["at"] = time.time()
    return ok


# Media-type tags. These describe the FILE, not the picture, which is what
# Danbooru's meta category covers; rule34 lumps them in with general.
_MEDIA_TAGS = {
    "animated", "video", "sound", "audio", "webm", "mp4", "gif", "flash",
    "2d_animation", "3d_animation", "animated_gif", "sound_effects",
    "no_sound", "silent", "loop", "highres", "absurdres", "lowres",
    "transparent_background", "commentary", "commentary_request",
    "translation_request", "english_commentary", "japanese_commentary",
    "artist_logo", "artist_name", "watermark", "oeis", "restricted_palette",
}


def media_as_meta(name, cat):
    """Reclassify file/format tags as meta, matching the Danbooru side."""
    if cat == "general" and name.lower() in _MEDIA_TAGS:
        return "meta"
    return cat


def _worth_lookup(name):
    """True when a category lookup could plausibly return something other than
    general. Avoids burning the rate-limit budget on anatomy/pose tags."""
    low = name.lower()
    if low in _COMMON_GENERAL:
        return False
    if low.isdigit():
        return False
    # a leading digit run is a year/count, not a name
    if low[:1].isdigit():
        return False
    # pure general vocabulary is multiword with underscores AND very common;
    # identity tags are usually one unusual token or a disambiguated name.
    return True


def _identity_score(name):
    """Lower sorts first. Rough likelihood of being an artist/copyright tag."""
    low = name.lower()
    score = 0
    if low in _COMMON_GENERAL:
        score += 100
    if "_" in name:
        score += 20          # general tags are usually multiword
    if "(" in name or ")" in name:
        score += 10          # disambiguated: often characters, worth asking
    score -= min(len(name), 20) // 4   # unusual short tokens: artist-ish
    return score


def _rl_allow():
    """Token bucket for the tag endpoint.

    The API allows 60 requests/minute ACROSS ALL endpoints. Category lookups are
    a display nicety, so they are kept on a strict sub-budget (12/minute) that
    always leaves room for the searches themselves. Exceeding it just means more
    tags render as 'general' until the window slides.
    """
    now = time.time()
    cutoff = now - 60
    while _CAT_TIMES and _CAT_TIMES[0] < cutoff:
        _CAT_TIMES.pop(0)
    if len(_CAT_TIMES) >= _CAT_PER_MIN:
        return False
    _CAT_TIMES.append(now)
    return True


def tag_categories(names, timeout=15, hints=None, budget=None):
    """Category per tag name. Unknown tags fall back to general.

    Cached for the process lifetime: categories never change and a page repeats
    many tags. Lookups are rate-limited so this can never starve search.
    """
    import re as _re
    # QUERY-HINT: the searched tags are the strongest identity signal available,
    # so they are resolved first and unconditionally.
    hinted = [h for h in (hints or []) if h and h not in _CAT_CACHE]
    cand = [n for n in dict.fromkeys(names)
            if n and n not in _CAT_CACHE and _worth_lookup(n)]
    if cand or hinted:
        _bulk_load()
    # keep the query tags at the front of the work list
    ordered = [h for h in hinted if h not in _CAT_CACHE]
    ordered += [n for n in cand if n not in _CAT_CACHE and n not in ordered]
    cand = ordered

    # Query tags first, then the rest by heuristic. Sorting the whole list here
    # would bury the query tag (it scored below common words like 'straight'),
    # spending the single lookup on the wrong tag.
    cand = ordered + sorted(
        [n for n in cand if n not in ordered], key=_identity_score)

    # HYDRATE-BUDGET: callers that resolve a whole post (the viewer) pass a
    # larger budget than the default used for inline search pages.
    limit = _MAX_TAG_LOOKUPS if budget is None else max(1, int(budget))
    for name in cand[:limit]:
        if not _rl_allow():
            break
        k, u = _creds()
        q = urllib.parse.urlencode([
            ("page", "dapi"), ("s", "tag"), ("q", "index"),
            ("limit", 1), ("name", name),
            ("api_key", k), ("user_id", u)])
        try:
            req = urllib.request.Request(BASE + "?" + q,
                                         headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                text = r.read().decode("utf-8", "replace")
            m = _re.search(r'<tag type="(\d+)"[^>]*name="([^"]+)"', text)
            _CAT_CACHE[name] = (TAG_TYPES.get(int(m.group(1)), "general")
                                if m else "general")
        except Exception:
            # Includes 429. Do not cache a guess; a later search retries.
            break
    return {n: _CAT_CACHE.get(n, "general") for n in names}


def order_tags(tags, cats):
    """Sort tags the way the Danbooru viewer does, keeping the rest stable."""
    rank = {c: i for i, c in enumerate(_CAT_ORDER)}
    idx = {t: i for i, t in enumerate(tags)}
    return sorted(tags, key=lambda t: (rank.get(cats.get(t), len(_CAT_ORDER)),
                                       idx[t]))


def _creds():
    k = (os.environ.get("RULE34_API_KEY") or "").strip()
    u = (os.environ.get("RULE34_USER_ID") or "").strip()
    if not k or not u:
        raise Rule34Error("RULE34_API_KEY / RULE34_USER_ID not configured")
    return k, u


_responses = OrderedDict()
_response_lock = threading.Lock()


def search(tags, page=0, limit=42, sort="", timeout=25):
    """Search posts. `page` is 0-based; upstream calls it `pid`."""
    k, u = _creds()
    tag_q = tags
    extra = SORTS.get((sort or "").lower(), "")
    if extra:
        tag_q = (tags + " " + extra).strip()
    p = max(0, min(int(page), MAX_PAGE))
    limit = max(1, min(int(limit), 100))
    q = urllib.parse.urlencode({
        "page": "dapi", "s": "post", "q": "index", "json": "1",
        "limit": limit, "pid": p, "tags": tag_q,
        "api_key": k, "user_id": u,
    }, safe="")
    req = urllib.request.Request(BASE + "?" + q, headers={"User-Agent": UA})

    # RETRY-EMPTY: throttling shows up as an empty body, not an HTTP error.
    # Windowed sorts share the same upstream date pages. Keep only validated
    # responses in RAM and reapply the local category cache on every request.
    cache_key = (tag_q, p, limit)
    reusable = "sort:random" not in tag_q
    with _response_lock:
        hit = _responses.get(cache_key) if reusable else None
    raw = hit[1] if hit and time.monotonic()-hit[0]<45 else b""
    cached = bool(raw)
    last_err = None
    if not cached:
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    raw = r.read()
            except Exception as e:
                last_err = e
                raw = b""
            if raw.strip():
                break
            if attempt < 2:
                time.sleep(1.2 * (attempt + 1))

    if not raw.strip():
        # EMPTY-VS-THROTTLE: rule34 answers 200 with an empty body in two very
        # different cases — it is throttling us, or the tag simply does not exist
        # on rule34. Reporting both as "rate limited" is actively misleading: a
        # search for `etna_(disgaea)` (Danbooru's disambiguated spelling; rule34
        # just calls it `etna`) looked like a rate limit and sent the reader to
        # retry a query that can never match.
        #
        # Disambiguated tags are the common cause, so name that when present.
        looks_disambiguated = re.search(r"\w+\(\w+\)", tags or "") is not None
        if last_err is None:
            if looks_disambiguated:
                raise Rule34Error(
                    "no results — rule34 rarely uses bracketed tag names like "
                    "'name_(series)'; try the plain name instead")
            raise Rule34Error(
                "rule34 returned an empty response (rate limited or no such "
                "tag — wait a moment and try again)")
        raise Rule34Error(f"rule34 request failed: {last_err}")

    try:
        data = json.loads(raw)
    except ValueError:
        # A keyed endpoint returning non-JSON is a block page or an error
        # string; never treat it as "no results".
        head = raw[:120].decode("utf-8", "replace")
        raise Rule34Error("unexpected response from rule34: " + head)

    if isinstance(data, dict):
        raise Rule34Error(str(data.get("error") or "unexpected response"))
    if not isinstance(data, list):
        raise Rule34Error("unexpected response type")

    posts = [x for x in (_post(r) for r in data) if x]
    if reusable and not cached and len(raw)<1024*1024:
        with _response_lock:
            _responses[cache_key] = (time.monotonic(),raw)
            while len(_responses)>32:
                _responses.popitem(last=False)

    # VIEWER-SORTS: attach categories only. The client orders tags with one
    # ORDER map for both sources, so sorting here would apply a second, different
    # ordering and make rule34 general tags diverge from Danbooru's.
    # USE-TAGCACHE: categories come from the persistent local cache, which is
    # filled by a background harvester and targeted gap-fills. This replaces
    # guessing a handful of tags per request, which left most identity tags as
    # 'general' and made artist/character grouping look broken.
    all_tags = [t for x in posts for t in x["tags"]]
    if all_tags:
        uniq = list(dict.fromkeys(all_tags))
        cats = TC.lookup(uniq)
        # PERSIST-QUEUE: anything still unresolved goes to the background worker
        # rather than being silently dropped. A tag-rich post becomes fully
        # grouped shortly after opening, and stays correct on later views.
        try:
            unresolved = [t for t in uniq if cats.get(t, "general") == "general"
                          and t.lower() not in TC.MEDIA_TAGS]
            if unresolved:
                TC.queue_misses(unresolved)
        except Exception:
            pass
        for x in posts:
            x["tagcats"] = [media_as_meta(t, cats.get(t, "general"))
                            for t in x["tags"]]

    return {"posts": posts, "returned": len(posts), "total": None,
            "page": p, "source": "rule34"}


def _post(r):
    """Map a rule34 row to this app's post shape."""
    try:
        pid = int(r.get("id"))
    except (TypeError, ValueError):
        return None
    tag_str = (r.get("tags") or "").strip()
    return {
        "id": "r34" + str(pid),     # prefixed so it never collides with booru ids
        "src_id": pid,
        "source": "rule34",
        "title": "",
        "author": (r.get("owner") or ""),
        "author_id": None,
        "ext": (r.get("image") or "").rsplit(".", 1)[-1].lower()[:5] or "jpg",
        "rating": {"safe": "g", "questionable": "q", "explicit": "e"}.get(
            (r.get("rating") or "").lower(), "q"),
        "score": int(r.get("score") or 0),
        "favs": 0,
        "w": int(r.get("width") or 0),
        "h": int(r.get("height") or 0),
        "pages": 1,
        "tags": tag_str.split() if tag_str else [],
        "thumb": r.get("preview_url") or "",
        "sample": r.get("sample_url") or r.get("preview_url") or "",
        "original": r.get("file_url") or "",
        "page": f"https://rule34.xxx/index.php?page=post&s=view&id={pid}",
        # rule34 reports the upload time as `change`; keep both so the time
        # window filter and the viewer can use it.
        "created_at": str(r.get("change") or ""),
        "_change": int(r.get("change") or 0),
        "is_manga": False,
    }


# DATE-RANGE: rule34 has no date: search tag (date:>=<ts> errors). id ranges
# exist but ids do not map cleanly to time — id 19200000 turned out to be NEWER
# than 19300000 — so binary searching them would be unreliable and expensive.
#
# What does work: with sort:updated:desc the newest posts come first, so a page
# is already time-ordered and a timestamp cutoff applies cleanly. For ranges
# wider than one page the adapter pages forward until it passes the cutoff.
#
# AI filtering is exact and server-side: -ai_generated took a 100-post sample
# with 53 AI matches down to zero, so it is a query tag, not a client-side guess.
RANGES = {
    # 1d is the value the shared #age control sends (Danbooru's age:1d);
    # 24h is kept as an alias.
    "1d": 86400,
    "24h": 86400,
    "1w": 7 * 86400,
    "1m": 30 * 86400,
    "3m": 90 * 86400,
    "1y": 365 * 86400,
}

# Tag names that mean AI-generated on rule34.
AI_TAGS = ("ai_generated", "ai-assist", "ai_generated_assist", "ai_assisted")


def _with_filters(tags, exclude_ai):
    """Append the AI exclusions to a rule34 query."""
    parts = [tags.strip()] if tags and tags.strip() else []
    if exclude_ai:
        for t in AI_TAGS:
            parts.append("-" + t)
    return " ".join(p for p in parts if p)


def search_range(tags, page=0, limit=42, sort="", exclude_ai=False,
                 window="", timeout=25):
    """Search with an optional AI exclusion and a relative time window.

    window is one of RANGES (24h, 1w, 1m, 3m, 1y) or "" for no limit.
    """
    import time as _t
    q_tags = _with_filters(tags, exclude_ai)

    # RANGE-KEEPS-SORT: paging the window needs date order so the cutoff can end
    # the scan; the result then gets the sort the caller actually asked for.
    # Random has no meaningful order to apply afterwards, so it stays newest-first.
    asked = sort or ""
    eff_sort = "date" if window else asked
    if window and asked == "random":
        asked = ""

    if not window:
        return search(q_tags, page=page, limit=limit, sort=eff_sort,
                      timeout=timeout)

    # An unrecognised window must not silently become "now", which would filter
    # out every post. Fall back to no limit instead.
    span = RANGES.get(window)
    if not span:
        return search(q_tags, page=page, limit=limit, sort=eff_sort,
                      timeout=timeout)
    cutoff = int(_t.time()) - span
    out, seen, pages = [], set(), 0
    p = max(0, int(page))
    # RANGE-POOL: sorting the newest `limit` rows of a window by score is not
    # "top scored in that window" — the best-scoring posts may be further back.
    # Collect a deeper pool so the sort has real candidates, still bounded.
    want = limit if (not asked or asked == "date") else min(limit * 4, 400)
    # Adjacent result pages slice the same ranked group without overlap.
    group = max(1, want // limit)
    offset = (p % group) * limit
    p -= p % group
    while len(out) < want and pages < group and p <= MAX_PAGE:
        d = search(q_tags, page=p, limit=limit, sort=eff_sort, timeout=timeout)
        batch = d.get("posts") or []
        if not batch:
            break
        pages += 1
        for x in batch:
            ch = x.get("_change") or 0
            if ch and ch < cutoff:
                continue
            if x["id"] in seen:
                continue
            seen.add(x["id"])
            out.append(x)
            if len(out) >= want:
                break
        oldest = min((x["_change"] for x in batch if x.get("_change")), default=0)
        if oldest and oldest < cutoff:
            break
        p += 1

    keep = out

    # RANGE-KEEPS-SORT: order the collected window by what was requested. Only
    # rows already inside the window are considered, so this reorders a bounded
    # set rather than re-querying.
    if asked and asked != "date":
        if asked == "score":
            keep.sort(key=lambda x: (-(x.get("score") or 0), -(x.get("src_id") or 0)))
        elif asked == "fav":
            keep.sort(key=lambda x: (-(x.get("favs") or 0), -(x.get("src_id") or 0)))
        elif asked in ("old", "date_asc"):
            keep.sort(key=lambda x: (x.get("src_id") or 0))
        elif asked in ("new", "id"):
            keep.sort(key=lambda x: -(x.get("src_id") or 0))

    keep = keep[offset:offset+limit]
    return {"posts": keep, "returned": len(keep), "total": None,
            "page": page, "source": "rule34", "window": window,
            "exclude_ai": bool(exclude_ai), "sorted_by": asked or "date"}


def suggest(word, limit=10, timeout=4):
    """Preserve Rule34's autocomplete ranking, display labels and insertion values."""
    word = word.strip()
    if not word:
        return []
    query = urllib.parse.urlencode({"q": word})
    request = urllib.request.Request(
        "https://api.rule34.xxx/autocomplete.php?" + query, headers={"User-Agent": UA})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        items = json.load(response)
    if not isinstance(items, list):
        raise Rule34Error("Unexpected autocomplete response")
    suggestions = []
    for item in items[:limit]:
        if not isinstance(item, dict) or not isinstance(item.get("value"), str):
            raise Rule34Error("Invalid autocomplete entry")
        name = item["value"]
        label = item.get("label")
        suggestions.append({"name": name, "label": label if isinstance(label, str) else name})
    return suggestions
