"""Rule34 (rule34.xxx) search adapter.

A booru, so the shape is close to Danbooru — but it differs in ways that matter:

- The API is key-gated. Since Aug 2025 every request needs `api_key` and
  `user_id`, which live in .env and are never sent to the browser. Without a
  key the host answers `"Missing authentication..."` with HTTP 200, so a
  response must be checked for a JSON list before it is trusted.
- Paging is by `pid` (0-based page index), not an offset.
- Tags are plain strings with no local dictionary and no counts.
- The CDN serves images without a Referer, unlike Pixiv.

No crawling and no local storage: this is a search pass-through.
"""

import json
import os
import urllib.parse
import urllib.request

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
    "date": "sort:date:desc",
    "date_asc": "sort:date:asc",
    "id": "sort:id:desc",
    "old": "sort:id:asc",
    "fav": "sort:score:desc",
    "random": "",
    "": "",
}


class Rule34Error(RuntimeError):
    pass


def _creds():
    k = (os.environ.get("RULE34_API_KEY") or "").strip()
    u = (os.environ.get("RULE34_USER_ID") or "").strip()
    if not k or not u:
        raise Rule34Error("RULE34_API_KEY / RULE34_USER_ID not configured")
    return k, u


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
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()

    try:
        data = json.loads(raw)
    except ValueError:
        # A keyed endpoint returning non-JSON is a block page or an error
        # string; never treat it as "no results".
        head = raw[:120].decode("utf-8", "replace")
        raise Rule34Error("non-JSON response: " + head)

    if isinstance(data, dict):
        raise Rule34Error(str(data.get("error") or "unexpected response"))
    if not isinstance(data, list):
        raise Rule34Error("unexpected response type")

    posts = [x for x in (_post(r) for r in data) if x]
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
        "created_at": "",
        "is_manga": False,
    }


def suggest(word, limit=10, timeout=15):
    """Tag suggestions by name prefix. rule34 returns XML even for json=1."""
    import re as _re
    k, u = _creds()
    q = urllib.parse.urlencode({
        "page": "dapi", "s": "tag", "q": "index",
        "name_pattern": (word or "") + "%", "limit": limit,
        "api_key": k, "user_id": u,
    })
    req = urllib.request.Request(BASE + "?" + q, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read().decode("utf-8", "replace")
    out = []
    for m in _re.finditer(r'<tag[^>]*name="([^"]+)"[^>]*count="(\d+)"[^>]*>', text):
        out.append({"name": m.group(1), "category": "general",
                    "count": int(m.group(2))})
    if not out:
        for m in _re.finditer(r'<tag[^>]*count="(\d+)"[^>]*name="([^"]+)"', text):
            out.append({"name": m.group(2), "category": "general",
                        "count": int(m.group(1))})
    return out[:limit]
