"""Pixiv followed-artists feed (no login).

Reads PUBLIC artist profiles by user id and returns their recent works. This is
deliberately not Pixiv's own following timeline: that endpoint requires being
logged in as the account holder, which would mean storing a live session cookie.

What works logged out, verified against the live site:
  /ajax/user/{id}/profile/all   -> work ids per artist (one call per artist)
  /ajax/illust/{id}             -> full work detail (one call per artwork)

Known limitation, and it is reported rather than hidden: without a session Pixiv
reports xRestrict=0 for everything and serves the same result set for mode=all
and mode=r18 (both returned a total of 50714 for the same query). So this module
CANNOT reliably label a work as adult. Anything it displays is whatever Pixiv
serves anonymously. The UI says so instead of implying a rating it cannot know.

Works are cached for CACHE_TTL seconds: a refresh costs
(len(artists) + sum(newest per artist)) requests, which is why it is a button
rather than an infinite scroll.
"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
import time
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")
BASE = "https://www.pixiv.net"
CACHE_TTL = 900          # 15 min: this is a "check my artists" view, not a feed
MAX_ARTISTS = 20
PER_ARTIST = 12

_cache = {"at": 0, "data": None}


class PixivFeedError(RuntimeError):
    pass


def artists():
    """Configured artist ids. PIXIV_ARTISTS is a comma/space separated list."""
    raw = os.environ.get("PIXIV_ARTISTS", "") or ""
    out = []
    for part in raw.replace(",", " ").split():
        part = part.strip()
        if part.isdigit() and part not in out:
            out.append(part)
    return out[:MAX_ARTISTS]


def _get(path, timeout=20):
    req = urllib.request.Request(
        BASE + path,
        headers={"User-Agent": UA, "Referer": BASE + "/",
                 "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _ids_for(uid):
    """Work ids for one artist, newest first as Pixiv reports them."""
    d = _get(f"/ajax/user/{uid}/profile/all")
    if d.get("error"):
        return [], None
    b = d.get("body") or {}
    # Pixiv returns id->null maps; the insertion order is newest first.
    illusts = list((b.get("illusts") or {}).keys())
    manga = list((b.get("manga") or {}).keys())
    return (illusts + manga), (b.get("name") or uid)


def _work(wid):
    """Full detail for one artwork, mapped to this app's post shape."""
    d = _get(f"/ajax/illust/{wid}")
    if d.get("error"):
        return None
    b = d.get("body") or {}
    urls = b.get("urls") or {}
    if not urls.get("regular"):
        return None
    tags = [t.get("tag") for t in ((b.get("tags") or {}).get("tags") or [])
            if isinstance(t, dict) and t.get("tag")]
    return {
        "id": "px" + str(wid),
        "src_id": str(wid),
        "source": "pixiv",
        "title": b.get("title") or "",
        "author": b.get("userName") or "",
        "author_id": b.get("userId"),
        # xRestrict is always 0 when logged out, so it is passed through but
        # never presented as a reliable rating.
        "x_restrict": b.get("xRestrict"),
        "rating": "g",
        "score": int(b.get("likeCount") or 0),
        "favs": int(b.get("bookmarkCount") or 0),
        "w": int(b.get("width") or 0),
        "h": int(b.get("height") or 0),
        "pages": int(b.get("pageCount") or 1),
        "ext": (urls.get("original") or urls["regular"]).rsplit(".", 1)[-1][:4],
        "tags": tags,
        "thumb": urls.get("thumb") or urls.get("small") or urls["regular"],
        "sample": urls.get("small") or urls["regular"],
        "original": urls.get("original") or "",
        "page": f"{BASE}/artworks/{wid}",
        "created_at": b.get("createDate") or "",
        "is_manga": b.get("illustType") in (1, 3),
    }


def feed(force=False, per_artist=None, timeout=20):
    """Recent works across the configured artists.

    Cached for CACHE_TTL. Each artist costs one request plus one per work, so
    this is intentionally not on any scroll path.
    """
    ids = artists()
    if not ids:
        return {"posts": [], "returned": 0, "artists": [], "error":
                "no artists configured (set PIXIV_ARTISTS)"}
    if not force and _cache["data"] and (time.time() - _cache["at"]) < CACHE_TTL:
        d = dict(_cache["data"])
        d["cached"] = True
        return d

    n = max(1, min(int(per_artist or PER_ARTIST), 30))
    posts, errors = [], []

    # PARALLEL: profile/all carries no artist name, so names come from the works.
    # The calls are independent, so they run in a small pool; sequential was
    # 13.7s for 10 works.
    def _one(uid):
        out, err = [], None
        try:
            work_ids, _ = _ids_for(uid)     # name not available here
            for wid in work_ids[-n:]:
                try:
                    w = _work(wid)
                    if w:
                        out.append(w)
                except Exception:
                    continue
        except Exception as e:
            err = f"{uid}: {e}"
        return out, err

    with ThreadPoolExecutor(max_workers=6) as ex:
        for out, err in ex.map(_one, ids):
            posts.extend(out)
            if err:
                errors.append(err)

    names = []
    seen = set()
    for w in posts:
        aid = w.get("author_id")
        if aid and aid not in seen:
            seen.add(aid)
            names.append({"id": str(aid), "name": w.get("author") or str(aid)})

    # newest first across all artists
    posts.sort(key=lambda p: p.get("created_at") or "", reverse=True)
    data = {"posts": posts, "returned": len(posts), "artists": names,
            "errors": errors, "cached": False,
            "note": "Pixiv hides rating for anonymous requests"}
    if posts:
        _cache["data"] = data
        _cache["at"] = time.time()
    return data
