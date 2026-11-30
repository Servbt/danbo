#!/usr/bin/env python3
"""rule34video.com search.

rule34video has no JSON API — the site is a server-rendered video listing, so
this parses the search pages directly. Two things that shape the design:

  * Results are videos, not images. There is no local mirror, so a card carries a
    page URL and a thumbnail; the actual stream is only resolved in the viewer.
  * Search is by title/tag text and page N is the path segment `/search/<q>/N/`.
    Upstream is 1-based, this module is 0-based like the rest of the app.

The parser is deliberately tolerant: it keys off `data-video-card-id`, which the
theme uses for its own popup wiring. If that attribute disappears the search
reports no results instead of inventing cards from unrelated markup.
"""
import html as _html
import re
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://rule34video.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
TIMEOUT = 30
PER_PAGE = 24            # the site serves 24 cards per page

# One card: <div class="item thumb video_1" data-video-card-id="3111167"> ...
_CARD = re.compile(r'data-video-card-id="(\d+)"', re.I)
_HREF = re.compile(r'<a[^>]+href="(https://rule34video\.com/video/(\d+)/[^"]*)"[^>]*>', re.I)
_TITLE = re.compile(r'<a[^>]+href="[^"]*/video/\d+/[^"]*"[^>]+title="([^"]*)"', re.I)
_IMG = re.compile(r'<img[^>]+src="([^"]+/contents/videos_screenshots/[^"]+)"', re.I)
_PREVIEW = re.compile(r'data-preview="([^"]+)"', re.I)
_DURATION = re.compile(r'class="[^"]*duration[^"]*"[^>]*>\s*([0-9:]+)', re.I)


class Rule34VideoError(Exception):
    pass


def _get(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise Rule34VideoError(f"rule34video returned HTTP {e.code}")
    except Exception as e:
        raise Rule34VideoError(f"rule34video request failed: {e}")


def _slug(q):
    """rule34video uses a hyphenated path slug: 'hatsune miku' -> hatsune-miku."""
    s = re.sub(r"[^a-z0-9]+", "-", (q or "").strip().lower()).strip("-")
    return s


def _card(block):
    """Turn one card's HTML into this app's post shape."""
    m_id = _CARD.search(block)
    if not m_id:
        return None
    vid = int(m_id.group(1))

    m_href = _HREF.search(block)
    page = m_href.group(1) if m_href else f"{BASE}/video/{vid}/"

    m_title = _TITLE.search(block)
    title = _html.unescape(m_title.group(1)).strip() if m_title else ""

    m_img = _IMG.search(block)
    thumb = m_img.group(1) if m_img else ""
    # the listing sometimes points at data-rd-jpg for a smaller copy
    m_rd = re.search(r'data-rd-jpg="([^"]+)"', block, re.I)
    thumb = m_rd.group(1) if m_rd else thumb

    m_prev = _PREVIEW.search(block)
    preview = m_prev.group(1) if m_prev else ""

    m_dur = _DURATION.search(block)
    duration = m_dur.group(1) if m_dur else ""

    return {
        "id": "rv" + str(vid),       # prefixed so it never collides with booru ids
        "src_id": vid,
        "source": "rule34video",
        "title": title,
        "author": "",
        "author_id": None,
        "ext": "mp4",
        "rating": "q",               # the site itself carries no rating field
        "score": 0,
        "favs": 0,
        "w": 0, "h": 0,
        "pages": 1,
        "tags": [t for t in re.split(r"[ _]+", title.lower()) if t][:40],
        "tagcats": [],
        "is_manga": False,
        "duration": duration,
        "page": page,                # the site's own watch page
        "thumb": thumb,
        "sample": preview or thumb,
        "original": preview or "",   # stream resolved on open, not on the grid
        "preview": preview,
        "remote": True,
    }


def search(query, page=0, limit=None, sort="", timeout=None):
    """Search rule34video. `page` is 0-based; the site's paths are 1-based."""
    slug = _slug(query)
    if not slug:
        return {"posts": [], "total": 0, "capped": False, "page": page,
                "source": "rule34video"}
    p = max(0, int(page))
    url = f"{BASE}/search/{slug}/" + (f"{p + 1}/" if p else "")
    body = _get(url)

    # The results container is unique; parse only inside it so sidebar category
    # links (which are also "items") never become fake videos.
    start = body.find('id="custom_list_videos_videos_list_search_items"')
    region = body[start:] if start > 0 else body

    # Split on the card boundary so each block contains exactly one video.
    parts = re.split(r'(?=<div class="item thumb[^"]*"\s+data-video-card-id=)', region)
    posts = []
    seen = set()
    for part in parts:
        card = _card(part[:6000])
        if not card or card["src_id"] in seen:
            continue
        seen.add(card["src_id"])
        posts.append(card)

    lim = int(limit) if limit else PER_PAGE
    posts = posts[:max(1, min(lim, PER_PAGE))]

    # A full page implies more may exist; the app uses `capped` only as a hint.
    return {
        "posts": posts,
        "total": None,
        "capped": len(posts) >= PER_PAGE,
        "page": p,
        "source": "rule34video",
    }
