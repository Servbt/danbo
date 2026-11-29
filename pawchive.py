"""Pawchive (pawchive.pw) creator lookup.

Pawchive archives FurAffinity and Patreon creator posts. It is NOT a booru: there
are no tags, only creators and their posts, so it is used for "show me this
artist's work" rather than tag search.

API, verified against the live service:
  GET /api/v1/creators?q=<name>   -> creator rows (id, name, public_id, favorited)
  GET /api/v1/posts?user=<id>     -> that creator's posts

IMPORTANT, from their own error page: media is served only to requests with an
identifiable user agent. Sending a browser UA earns 403. The limits they state
are one request per second and five active downloads, so this module is
throttled and serialised accordingly, and the UA below identifies the app.

Image URLs are <server>/data<path>; the bare <server><path> form 404s.
"""

import json
import threading
import time
import urllib.parse
import urllib.request

BASE = "https://pawchive.pw"
# Identifiable, with a contact route, as their policy asks. Not a browser string.
UA = "DanboArchive/1.0 (personal art browser; +https://github.com/Servbt/danbo)"

MIN_INTERVAL = 1.0        # they ask for no more than 1 request/second
_LOCK = threading.Lock()
_LAST = [0.0]


def _throttle():
    """Serialise calls and keep them at least MIN_INTERVAL apart."""
    with _LOCK:
        wait = MIN_INTERVAL - (time.time() - _LAST[0])
        if wait > 0:
            time.sleep(wait)
        _LAST[0] = time.time()


def _get(path, timeout=25):
    _throttle()
    req = urllib.request.Request(BASE + path,
                                 headers={"User-Agent": UA,
                                          "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def find_creators(name, limit=8, timeout=25):
    """Search creators by name. Returns lightweight rows for the UI."""
    if not name or not name.strip():
        return []
    q = urllib.parse.urlencode({"q": name.strip(), "limit": max(1, min(limit, 20))})
    try:
        rows = _get("/api/v1/creators?" + q, timeout=timeout)
    except Exception:
        return []
    out = []
    for r in rows if isinstance(rows, list) else []:
        out.append({
            "id": str(r.get("id") or ""),
            "name": r.get("name") or r.get("public_id") or "",
            "public_id": r.get("public_id") or "",
            "service": r.get("service") or "",
            "favorited": int(r.get("favorited") or 0),
            "updated": r.get("updated") or 0,
            "imported": bool(r.get("ever_imported")),
        })
    # MATCH-FIRST: an exact name or public_id match beats a popular stranger.
    want = name.strip().lower().replace(" ", "")
    def rank(c):
        n = (c["name"] or "").lower().replace(" ", "")
        pid = (c["public_id"] or "").lower().replace(" ", "")
        exact = 0 if (n == want or pid == want) else 1
        return (exact, not c["imported"], -c["favorited"])
    out.sort(key=rank)
    return out


def _media_url(f):
    """Build a fetchable media URL from a post's file/attachment object."""
    if not f:
        return ""
    server = (f.get("server") or "").rstrip("/")
    path = f.get("path") or ""
    if not server or not path:
        return ""
    # their CDN exposes the file under /data<path>; <server><path> 404s
    return f"{server}/data{path}"


def creator_posts(creator_name, limit=24, timeout=25):
    """Recent posts for a creator NAME, mapped to this app's post shape.

    Takes the name rather than the id because the endpoint filters by q=<name>;
    the numeric id parameters are ignored by the service.
    """
    if not creator_name:
        return []
    # q= is the actual creator filter on this endpoint. ?user=, ?creator= and
    # ?user_id= are all silently ignored — every one of them returned the same
    # global 50-post page, which made every artist look identical.
    q = urllib.parse.urlencode({"q": str(creator_name), "limit": max(1, min(limit, 50))})
    try:
        rows = _get("/api/v1/posts?" + q, timeout=timeout)
    except Exception:
        return []

    posts = []
    for r in rows if isinstance(rows, list) else []:
        pid = str(r.get("id") or "")
        if not pid:
            continue
        main = _media_url(r.get("file") or {})
        atts = [_media_url(a) for a in (r.get("attachments") or [])]
        atts = [a for a in atts if a]
        # A post with no media is a text/commission notice; skip those in a
        # picture grid rather than showing an empty tile.
        cover = main or (atts[0] if atts else "")
        if not cover:
            continue
        ext = cover.rsplit(".", 1)[-1].lower()[:4] if "." in cover else "jpg"
        posts.append({
            "id": "pw" + pid,
            "src_id": pid,
            "source": "pawchive",
            "title": (r.get("title") or "").strip(),
            "author": "",
            "author_id": str(r.get("user") or ""),
            "service": r.get("service") or "",
            "ext": ext,
            "rating": "g",          # pawchive exposes no rating
            "score": 0,
            "favs": 0,
            "w": 0, "h": 0,
            "pages": 1 + len(atts),
            "tags": [],
            "thumb": cover,
            "sample": cover,
            "original": cover,
            "page": f"https://pawchive.pw/post/{pid}",
            "created_at": r.get("published") or "",
            "is_manga": False,
            "attachments": atts,
            "_text": (r.get("substring") or "")[:400],
        })
    return posts[:limit]


def resolve(name, limit=24):
    """Name -> {creators, posts} for the artist-elsewhere button."""
    creators = find_creators(name)
    if not creators:
        return {"creators": [], "posts": [], "creator": None}
    best = creators[0]
    posts = creator_posts(best["name"] or best["public_id"], limit=limit)
    # name the posts with the creator we resolved, so the viewer can show it
    for p in posts:
        p["author"] = best["name"]
    return {"creators": creators, "posts": posts, "creator": best}
