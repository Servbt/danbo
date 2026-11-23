"""Pixiv search adapter.

Pixiv's public search endpoint returns JSON without authentication. Two things
differ from the Danbooru side of this app:

1. Results are ARTWORKS, not posts. One artwork can have several pages, and a
   work is either an illustration or a manga. There is no tag id space here —
   tags come back as plain strings, so no local dictionary lookup is possible.
2. Images live on i.pximg.net, which is hotlink-protected: a request without a
   `Referer: https://www.pixiv.net/` header gets 403. All imagery is served
   through this app's /img proxy, so the header is added there, never in the
   browser.

Only search, paging and metadata are implemented. Nothing here authenticates,
downloads originals, or bypasses age gating beyond passing the request's own
`mode` through.
"""

import json
import urllib.parse
import urllib.request

BASE = "https://www.pixiv.net"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")
REFERER = "https://www.pixiv.net/"

# Pixiv's search pages are 1-based and 60 results each. Asking for a huge page
# number is a cheap way to make them do a lot of work for nothing, so cap it.
MAX_PAGE = 200
PER_PAGE = 60


class PixivError(RuntimeError):
    pass


def _get_json(path, timeout=25):
    req = urllib.request.Request(
        BASE + path,
        headers={"User-Agent": UA, "Referer": REFERER,
                 "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    try:
        return json.loads(raw)
    except ValueError as e:
        raise PixivError(f"non-JSON response: {e}")


def search(word, page=0, mode="all", sort="date_desc", timeout=25):
    """Search artworks.

    page is 0-based in this app and 1-based upstream.
    mode: all | safe | r18
    sort: date_desc | date_asc | popular_desc
    Returns dicts in a shape the UI already understands.
    """
    import urllib.parse as up
    p = max(0, min(int(page), MAX_PAGE - 1))
    q = up.urlencode({
        "word": word,
        "p": p + 1,
        "mode": mode,
        "order": "popular_d" if sort == "popular_desc" else "date_d",
        "s_mode": "s_tag_full",
        "type": "all",
    })
    data = _get_json("/ajax/search/artworks/" + up.quote(word) + "?" + q, timeout)
    if data.get("error"):
        raise PixivError(str(data.get("message") or "search failed"))

    body = data.get("body") or {}
    rows = ((body.get("illustManga") or {}).get("data") or [])
    total = ((body.get("illustManga") or {}).get("total"))

    posts = []
    for r in rows:
        try:
            posts.append(_post(r))
        except Exception:
            continue
    return {"posts": posts, "returned": len(posts), "total": total,
            "page": p, "source": "pixiv"}


def _post(r):
    """Map one Pixiv artwork row to this app's post shape."""
    pid = str(r.get("id"))
    # `url` is a square 1200 thumbnail; the same path holds other sizes.
    thumb = r.get("url") or ""
    # Large view for the viewer: swap the size segment of the same image.
    big = thumb.replace("/c/250x250_80_a2/", "/c/540x540_70/") if thumb else ""
    return {
        "id": "px" + pid,          # prefixed so it can never collide with a booru id
        "src_id": pid,
        "source": "pixiv",
        "title": r.get("title") or "",
        "author": r.get("userName") or "",
        "author_id": r.get("userId"),
        "ext": "jpg",
        "rating": "r18" if r.get("xRestrict") else "g",
        "score": int(r.get("bookmarkCount") or 0),
        "favs": int(r.get("bookmarkCount") or 0),
        "w": int(r.get("width") or 0),
        "h": int(r.get("height") or 0),
        "pages": int(r.get("pageCount") or 1),
        "tags": r.get("tags") or [],
        "thumb": thumb,
        "sample": big or thumb,
        "original": "",
        "page": f"{BASE}/artworks/{pid}",
        "created_at": r.get("createDate") or "",
        "is_manga": r.get("illustType") in (1, 3),
    }


def suggest(word, limit=10, timeout=15):
    """Tag suggestions. Pixiv exposes these on the autocomplete endpoint."""
    import urllib.parse as up
    q = up.urlencode({"word": word})
    data = _get_json("/ajax/search/tags/autocomplete?" + q, timeout)
    body = data.get("body") or {}
    tags = body.get("tags") or []
    out = []
    for t in tags[:limit]:
        name = t.get("tag") if isinstance(t, dict) else str(t)
        if name:
            out.append({"name": name, "category": "general", "count": 0})
    return out
