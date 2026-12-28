#!/usr/bin/env python3
"""danbo crawler — id-band based, resumable, rate-limit aware.

Design carried over from the earlier build's failures:
  * bands of BAND size; progress committed after every batch (mid-range resume)
  * fleet-wide cool-down on 429/challenge: ALL workers pause together
  * a band is only marked complete at the bottom of its window (no holes)
  * coverage recorded per band so holes are detectable, not silent
  * setsid-detached children in the launcher (see start.sh), never bare nohup
"""
import json, os, re, sqlite3, sys, time, threading, urllib.parse, urllib.request, urllib.error, random, hashlib
import storageguard as SG
from collections import OrderedDict
from html.parser import HTMLParser
from http.client import HTTPException
from functools import lru_cache

API = "https://danbooru.donmai.us/posts.json"
FIELDS = ("id,created_at,md5,file_ext,file_size,image_width,image_height,rating,"
          "score,fav_count,is_pending,is_deleted,source,tag_string")
BAND = int(os.environ.get("DANBO_BAND", "50000"))
LIMIT = 200
UA = "danbo-local-index/1.0 (personal archive)"

# Optional authentication for full API access (all rating tiers)
API_LOGIN = os.environ.get("DANBO_API_LOGIN", "")
API_KEY = os.environ.get("DANBO_API_KEY", "")

_db_path = os.environ.get("DANBO_DB", "/srv/hermes-workspace/danbo/danbooru.db")


# ---------------------------------------------------------------- cool-down
class Cooldown:
    """Shared across workers: when one is challenged, all pause together."""
    def __init__(self):
        self.until = 0.0
        self.step = 30.0
        self.lock = threading.Lock()

    def hit(self):
        with self.lock:
            self.until = max(self.until, time.time() + self.step)
            self.step = min(self.step * 2, 240.0)

    def ok(self):
        with self.lock:
            self.step = 30.0

    def wait(self):
        while True:
            with self.lock:
                left = self.until - time.time()
            if left <= 0:
                return
            time.sleep(min(left, 5))


COOL = Cooldown()


def api_request(url):
    import base64
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    if API_LOGIN and API_KEY and url.partition("?")[0] == API:
        value = base64.b64encode(f"{API_LOGIN}:{API_KEY}".encode()).decode("ascii")
        req.add_unredirected_header("Authorization", "Basic " + value)
    return req


def fetch_range(lo, hi):
    """Fetch one window (lo, hi] newest-first. Returns list of post dicts."""
    url = f"{API}?limit={LIMIT}&tags={urllib.parse.quote(f'id:{lo}..{hi} order:id_desc')}&only={FIELDS}"

    for attempt in range(6):
        COOL.wait()
        try:
            req = api_request(url)
            raw = urllib.request.urlopen(req, timeout=60).read()
            COOL.ok()
            return json.loads(raw)
        except urllib.error.HTTPError as e:
            body = e.read()[:200]
            if e.code in (429, 503, 502, 520, 521, 522, 524):
                COOL.hit()
                time.sleep(random.uniform(1, 4))
                continue
            if e.code == 404:
                return []
            raise RuntimeError(f"HTTP {e.code}: {body!r}")
        except (json.JSONDecodeError, ValueError):
            # Cloudflare challenge page surfacing as a parse error — same treatment
            COOL.hit()
            time.sleep(random.uniform(1, 4))
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(min(2 ** attempt, 30))
    raise RuntimeError(f"gave up on {lo}..{hi} after retries")


# Source URLs are user-provided data. Only consider known direct media hosts.
_MEDIA_HOSTS = {"pbs.twimg.com": "https://x.com/",
                # X-SOURCE-RECOVERY: videos are served from video.twimg.com, not
                # pbs.twimg.com, so video posts need their own allowed host.
                "video.twimg.com": "https://x.com/",
                "cdn.donmai.us": "https://danbooru.donmai.us/"}
_PUBLIC_HOSTS = {
    "torot.net": "https://torot.net/",
    "64.media.tumblr.com": "https://www.tumblr.com/",
    "images.plurk.com": "https://www.plurk.com/",
    "c.fantia.jp": "https://fantia.jp/",
    "media.misskeyusercontent.jp": "https://misskey.io/",
    "pixiv.pximg.net": "https://www.fanbox.cc/",
    "cdn.bsky.app": "https://bsky.app/",
    "cdna.artstation.com": "https://www.artstation.com/",
    "cdnb.artstation.com": "https://www.artstation.com/",
    "cdn.poipiku.com": "https://poipiku.com/",
}
_COPY_HOSTS = {
    "cdn.bsky.app": "https://bsky.app/",
    "64.media.tumblr.com": "https://www.tumblr.com/",
    "i.pximg.net": "https://www.pixiv.net/",
    "downloads.fanbox.cc": "https://www.fanbox.cc/",
    "files.yande.re": "https://yande.re/",
    "pic.nijie.net": "https://nijie.info/",
    "img.pawoo.net": "https://pawoo.net/",
    **{f"i{i}.hdslb.com": "https://www.bilibili.com/" for i in range(3)},
}
_MEDIA_HOSTS.update(_PUBLIC_HOSTS)
_MEDIA_HOSTS.update(_COPY_HOSTS)
_MEDIA_TYPES = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif",
                "webp": "image/webp", "webm": "video/webm", "mp4": "video/mp4",
                "zip": "application/zip"}
_MAX_SOURCE = 64 * 1024 * 1024
_MEDIA_PREFIXES = tuple("https://" + host + "/" for host in _MEDIA_HOSTS if host != "torot.net")


def _format(ext):
    ext = (ext or "").lower()
    return "jpg" if ext == "jpeg" else ext


def valid_media_bytes(data, ext, size):
    """Check the expected format, length and container before deriving a candidate hash."""
    if not data or len(data) != size:
        return False
    ext = _format(ext)
    if ext == "jpg":
        return data.startswith(b"\xff\xd8\xff") and b"\xff\xda" in data and data.endswith(b"\xff\xd9")
    if ext == "png":
        return (data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
                and b"IDAT" in data and data.endswith(b"\0\0\0\0IEND\xaeB\x60\x82"))
    if ext == "gif":
        return data.startswith((b"GIF87a", b"GIF89a")) and b"," in data and data.endswith(b";")
    if ext == "webp":
        return (data.startswith(b"RIFF") and data[8:15] == b"WEBPVP8"
                and int.from_bytes(data[4:8], "little") + 8 == size)
    if ext == "webm":
        return data.startswith(b"\x1aE\xdf\xa3") and b"webm" in data[:128] and b"\x1fC\xb6u" in data
    if ext == "mp4":
        return data[4:8] == b"ftyp" and b"moov" in data and b"mdat" in data
    if ext == "zip":
        return data.startswith(b"PK\x03\x04") and b"PK\x05\x06" in data[-65557:]
    return False


def mislabeled_fantia_jpeg(url, mime, data):
    """Some public Fantia covers are served as image/png after JPEG conversion."""
    return (mime == "image/png" and data.startswith(b"\xff\xd8\xff")
            and re.fullmatch(r"https://c\.fantia\.jp/uploads/post/file/[0-9]+/[\w.-]+",
                             url.partition("?")[0]) is not None)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def source_opener():
    """The standalone audit adds request pacing here in its own process."""
    return urllib.request.build_opener(_NoRedirect())


# Each supported public page has an explicit URL shape and allowed media paths.
# Open Graph covers need not depict the archived attachment. Only sites that
# publish attachment URLs participate in byte-for-byte recovery.
_PAGE_RULES = (
    (r"torot\.net/log/(\d+)", r"torot\.net/images/thumb_l_image_{id}_\d+\.jpg", False),
    (r"[a-zA-Z0-9-]+\.tumblr\.com/post/\d+(?:/[\w-]+)?",
     r"64\.media\.tumblr\.com/(?:[a-f0-9]{32}/)?(?:tumblr_[\w-]+|[a-f0-9-]+/s\d+x\d+/[a-f0-9]+)\.(?:jpe?g|png|gif|webp)", False),
    (r"(?:www\.)?plurk\.com/p/[A-Za-z0-9]+", r"images\.plurk\.com/[A-Za-z0-9]+\.\w+", True),
    (r"fantia\.jp/posts/(\d+)", r"c\.fantia\.jp/uploads/post/file/{id}/[\w.-]+", False),
    (r"misskey\.io/notes/[A-Za-z0-9]+", r"media\.misskeyusercontent\.jp/io/[\w.-]+", True),
    (r"[\w-]+\.fanbox\.cc/(?:@[\w-]+/)?posts/(\d+)",
     r"pixiv\.pximg\.net/(?:c/[\w-]+/)?fanbox/public/images/post/{id}/cover/[\w.-]+", False),
    (r"bsky\.app/profile/[\w.:-]+/post/[\w-]+", r"cdn\.bsky\.app/img/feed_(?:fullsize|thumbnail)/plain/[\w.:%@/-]+", False),
    (r"(?:www\.)?artstation\.com/artwork/[\w-]+", r"cdn[ab]\.artstation\.com/p/assets/images/[\w./-]+", False),
)
_page_cache = OrderedDict()
_page_lock = threading.Lock()
_page_fetch = [threading.Lock() for _ in range(32)]


@lru_cache(maxsize=2048)
def public_page(source):
    """Only request the canonical public post, without auth or tracking parameters."""
    if not source or not source.startswith(("https://", "http://")):
        return None
    path = re.split(r"[?#]", source.split("://", 1)[1], 1)[0].rstrip("/")
    creator = re.fullmatch(r"(?:www\.)?fanbox\.cc/@([a-zA-Z0-9_-]+)/posts/(\d+)", path, re.ASCII)
    if creator:
        path = f"{creator[1]}.fanbox.cc/posts/{creator[2]}"
    blog = re.fullmatch(r"(?:www\.)?tumblr\.com/([a-zA-Z0-9-]+)/(\d+)(?:/[\w-]+)?", path, re.ASCII)
    if blog:
        path = f"{blog[1]}.tumblr.com/post/{blog[2]}"
    for pattern, media, exact in _PAGE_RULES:
        match = re.fullmatch(pattern, path, re.ASCII)
        if match:
            if path.startswith("plurk.com/"):
                path = "www." + path
            return "https://" + path, media.replace("{id}", match[1] if match.groups() else ""), exact
    return None


class _PublicImages(HTMLParser):
    def __init__(self, pattern):
        super().__init__()
        self.allowed = re.compile("https://" + pattern, re.ASCII)
        self.links = {}
        self.covers = {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and "pictureservices" in (a.get("class") or "").split():
            target, url = self.links, a.get("href")
        elif tag == "meta" and (a.get("property") or a.get("name")) in ("og:image", "og:image:secure_url", "twitter:image"):
            target, url = self.covers, a.get("content")
        else:
            return
        if (url and len(url) <= 2048 and len(target) < 12 and not re.search(r"[\s\\#]", url)
                and self.allowed.fullmatch(url.partition("?")[0]) and "/../" not in url):
            target[url] = None


def _cached_lookup(url, fetch, cached_only, *, cache=None, ttl=1800):
    """Bounded, shared lookup for rows pointing at the same album."""
    if cache is None:
        cache = _page_cache
    def cached():
        with _page_lock:
            hit = cache.get(url)
            if hit and hit[0] > time.monotonic():
                return hit[1]
    images = cached()
    if cached_only or images is not None:
        return images or ()
    with _page_fetch[hash(url) % len(_page_fetch)]:
        images = cached()
        if images is not None:
            return images
        try:
            images = fetch()
        except (OSError, HTTPException, ValueError, AssertionError, AttributeError, TypeError, KeyError, IndexError):
            images = ()
        with _page_lock:
            cache[url] = (time.monotonic() + (ttl if images else 60), images)
            if len(cache) > 512:
                cache.popitem(last=False)
        return images


def page_images(page, *, cached_only=False):
    url, pattern, _ = page
    def fetch():
        headers = {"User-Agent": UA, "Accept": "text/html"}
        opener = source_opener()
        try:
            result = opener.open(urllib.request.Request(url, headers=headers), timeout=6)
        except urllib.error.HTTPError as err:
            # Tumblr appends a title slug. Follow only that exact post, once.
            dest = err.headers.get("Location", "").partition("?")[0]
            err.close()
            if (err.code != 301 or ".tumblr.com/post/" not in url
                    or not re.fullmatch(re.escape(url) + r"/[a-zA-Z0-9_-]+", dest)):
                return ()
            result = opener.open(urllib.request.Request(dest, headers=headers), timeout=6)
        with result as response:
            if response.status == 200 and response.headers.get("Content-Type", "").split(";")[0] == "text/html":
                parser = _PublicImages(pattern)
                parser.feed(response.read(1 << 20).decode("utf-8", "replace"))
                return tuple(parser.links or parser.covers)
        return ()
    return _cached_lookup(url, fetch, cached_only)


def fanbox_files(page, *, cached_only=False):
    """Only public attachments explicitly returned by the anonymous post API."""
    post_id = page[0].rsplit("/", 1)[-1]
    api = "https://api.fanbox.cc/post.info?postId=" + post_id
    def fetch():
        req = urllib.request.Request(api, headers={"User-Agent": UA, "Accept": "application/json",
            "Origin": "https://www.fanbox.cc", "Referer": "https://www.fanbox.cc/"})
        with source_opener().open(req, timeout=6) as r:
            payload = json.loads(r.read(2 << 20)).get("body") or {}
        post = payload.get("post", payload)
        if (str(post.get("id")) != post_id or post.get("isRestricted") is not False
                or post.get("feeRequired") != 0):
            return ()
        body = post.get("body") or {}
        items = list(body.get("images") or []) + list(body.get("files") or [])
        for key in ("imageMap", "fileMap"):
            items.extend((body.get(key) or {}).values())
        files = []
        allowed = re.compile(r"https://downloads\.fanbox\.cc/(?:images|files)/post/" + post_id +
                             r"/[a-zA-Z0-9_-]+\.(?:png|jpe?g|gif|webp|mp4)(?:\?[^\s#\\]+)?")
        for item in items[:100]:
            url = item.get("originalUrl") or item.get("url") or ""
            if allowed.fullmatch(url):
                files.append((url, item.get("width"), item.get("height"), item.get("size")))
        return tuple(files)
    return _cached_lookup(api, fetch, cached_only)


def matching_files(files, ext, w, h):
    files = [f for f in files if _media_ext(urllib.parse.urlsplit(f[0])) == _format(ext)]
    if len(files) > 1 and w and h:
        files = [f for f in files if not (f[1] and f[2]) or f[1:3] == (w, h)]
    return files


_PIXIV_PATH = re.compile(
    r"https?://(?:i\.pximg\.net|i[1-4]\.pixiv\.net)/"
    r"(img-original/img/(?:\d+/){6}(\d+)_p(\d+)\.(?:jpg|jpeg|png|gif|webp))"
    r"(?:\?[^\s#\\]+)?", re.ASCII)


@lru_cache(maxsize=2048)
def direct_image(source):
    """Keep the page index and timestamp when migrating retired Pixiv CDNs."""
    m = _PIXIV_PATH.fullmatch(source)
    if m:
        return "Pixiv", "https://i.pximg.net/" + m[1]
    m = re.fullmatch(r"https?://(?:\d{1,2}\.)?media\.tumblr\.com/"
                     r"((?:[a-f0-9]{32}/)?tumblr_[\w-]+\.(?:jpe?g|png|gif|webp))", source, re.ASCII)
    if m:
        return "Tumblr", "https://64.media.tumblr.com/" + m[1]
    m = re.fullmatch(r"https?://(?:files\.)?yande\.re/image/([a-f0-9]{32}"
                     r"(?:/[\w%.-]+)?\.(?:jpe?g|png|gif|webp))", source, re.ASCII)
    if m:
        return "Yande.re", "https://files.yande.re/image/" + m[1]
    m = re.fullmatch(r"https?://(pic\.nijie\.net/\d+/nijie/[\w/-]+/illust/"
                     r"[\w-]+\.(?:jpe?g|png|gif|webp))", source, re.ASCII)
    if m:
        return "Nijie", "https://" + m[1]


@lru_cache(maxsize=2048)
def attachment_ref(source):
    """Build API requests from identifiers only, never from an arbitrary host."""
    path = re.split(r"[?#]", source, 1)[0].rstrip("/")
    m = re.fullmatch(r"https?://(?:img\d{1,3}|i[1-4])\.pixiv\.net/(?:img\d{1,3}/)?img/[\w-]+/"
                     r"(\d+)(?:_big)?(?:_p(\d{1,4}))?\.(?:jpe?g|png|gif)", path, re.ASCII)
    if m:
        return "Pixiv", m[1], int(m[2] or 0)
    m = re.fullmatch(r"https?://(?:www\.)?pixiv\.net/(?:[a-z]{2}/)?artworks/(\d+)", path, re.ASCII)
    if m:
        page = source.partition("#")[2]
        return "Pixiv", m[1], int(page) if re.fullmatch("[0-9]{1,4}", page) else None
    if re.fullmatch(r"https?://(?:www\.)?pixiv\.net/member_illust\.php", path):
        ids = urllib.parse.parse_qs(urllib.parse.urlsplit(source).query).get("illust_id", [])
        if len(ids) == 1 and re.fullmatch("[0-9]+", ids[0]):
            return "Pixiv", ids[0], None
    m = re.fullmatch(r"https?://(?:www\.bilibili\.com/opus|t\.bilibili\.com)/(\d+)", path, re.ASCII)
    if m:
        return "Bilibili", m[1], None
    m = re.fullmatch(r"https?://(?:www\.)?yande\.re/post/show/(\d+)(?:/[\w%-]+)?", path, re.ASCII)
    if m:
        return "Yande.re", m[1], None
    m = re.fullmatch(r"https?://pawoo\.net/@([\w.-]+)/(\d+)", path, re.ASCII)
    if m:
        return "Pawoo", m[2], m[1]


def attachment_files(ref, *, cached_only=False):
    name, ident, selector = ref
    api, origin = {
        "Yande.re": (f"https://yande.re/post.json?tags=id%3A{ident}", "https://yande.re/"),
        "Pixiv": (f"https://www.pixiv.net/ajax/illust/{ident}/pages", "https://www.pixiv.net/"),
        "Pawoo": (f"https://pawoo.net/api/v1/statuses/{ident}", "https://pawoo.net/"),
        "Bilibili": (f"https://api.bilibili.com/x/polymer/web-dynamic/v1/detail?id={ident}",
                      "https://www.bilibili.com/"),
    }[name]

    def fetch():
        req = urllib.request.Request(api, headers={"User-Agent": UA, "Accept": "application/json",
                                                   "Referer": origin})
        with source_opener().open(req, timeout=6) as r:
            if r.status != 200 or "application/json" not in r.headers.get("Content-Type", ""):
                return ()
            data = json.loads(r.read(2 << 20))
        files = []
        if name == "Yande.re":
            if not isinstance(data, list) or len(data) != 1:
                return ()
            item = data[0]
            url = item.get("file_url") or ""
            if (str(item.get("id")) != ident or item.get("status") != "active" or len(url) > 2048
                    or not re.fullmatch(r"https://files\.yande\.re/image/[a-f0-9]{32}/yande\.re%20"
                                        + ident + r"(?:%20[\w%.-]+)?\.(?:jpe?g|png|gif|webp)", url, re.ASCII)):
                return ()
            files.append((url, item.get("width"), item.get("height"), item.get("file_size")))
        elif name == "Pixiv":
            if data.get("error"):
                return ()
            for item in (data.get("body") or [])[:500]:
                m = _PIXIV_PATH.fullmatch(item["urls"]["original"])
                if m and m[2] == ident:
                    files.append(("https://i.pximg.net/" + m[1], item.get("width"), item.get("height"), None))
        elif name == "Bilibili":
            if data.get("code") != 0:
                return ()
            item = data["data"]["item"]
            if str(item["id_str"]) != ident:
                return ()
            draw = item["modules"]["module_dynamic"]["major"]["draw"]
            for image in draw["items"][:32]:
                url = image["src"].replace("http://", "https://", 1)
                if re.fullmatch(r"https://i[0-2]\.hdslb\.com/bfs/(?:new_dyn|album)/[a-f0-9]+\.(?:png|jpe?g|webp|gif)", url):
                    files.append((url, int(image["width"]), int(image["height"]), None))
        else:
            if (str(data["id"]) != ident or data["visibility"] != "public"
                    or data["account"]["acct"].lower() != selector.lower()):
                return ()
            for image in data["media_attachments"][:8]:
                url = image.get("url") or ""
                if image["type"] == "image" and re.fullmatch(
                        r"https://img\.pawoo\.net/media_attachments/files/(?:[0-9]+/)+original/[\w-]+\.(?:png|jpe?g|webp|gif)", url):
                    dims = (image.get("meta") or {}).get("original") or {}
                    files.append((url, dims.get("width"), dims.get("height"), None))
        return tuple(files)

    key = api + "#" + selector.lower() if name == "Pawoo" else api
    files = _cached_lookup(key, fetch, cached_only)
    if name == "Pixiv" and selector is not None:
        return tuple(f for f in files if int(_PIXIV_PATH.fullmatch(f[0])[3]) == selector)
    return files


def bluesky_file(page, w, h, size=None, *, cached_only=False):
    """Bind each public image to its post and blob, including multi-image embeds."""
    _, _, _, _, actor, _, key = page[0].split("/")
    uri = f"at://{actor}/app.bsky.feed.post/{key}"
    api = "https://public.api.bsky.app/xrpc/app.bsky.feed.getPostThread?" + urllib.parse.urlencode(
        {"uri":uri, "depth":0, "parentHeight":0})

    def fetch():
        req = urllib.request.Request(api, headers={"User-Agent": UA, "Accept":"application/json"})
        with source_opener().open(req, timeout=6) as r:
            post = json.loads(r.read(1 << 20))["thread"]["post"]
        author = post["author"]
        did = author["did"]
        if (actor not in (did, author["handle"]) or not re.fullmatch(r"did:plc:[a-z0-9]+", did)
                or post["uri"] != f"at://{did}/app.bsky.feed.post/{key}"):
            return ()
        view = post["embed"]
        record = post["record"]["embed"]
        if view.get("$type") == "app.bsky.embed.recordWithMedia#view":
            view, record = view["media"], record["media"]
        if view.get("$type") != "app.bsky.embed.images#view":
            return ()
        images = []
        for item, raw in zip(view["images"][:4], record["images"]):
            blob = raw["image"]
            cid = blob["ref"]["$link"]
            link = item["fullsize"]
            if (not re.fullmatch("[a-z0-9]+", cid)
                    or link not in (f"https://cdn.bsky.app/img/feed_fullsize/plain/{did}/{cid}",
                                    f"https://cdn.bsky.app/img/feed_fullsize/plain/{did}/{cid}@jpeg")):
                return ()
            dims = item.get("aspectRatio") or {}
            images.append((link, dims.get("width"), dims.get("height"), blob.get("size")))
        return tuple(images) if len(images) == len(record["images"]) == len(view["images"]) else ()

    files = _cached_lookup(api, fetch, cached_only)
    exact = [f for f in files if size and f[3] == size]
    if len(exact) == 1:
        return exact[0][0]
    if len(files) > 1:
        files = [f for f in files if w and h and f[1:3] == (w,h)]
    return files[0][0] if len(files) == 1 else None


def source_copy(source, ext, w, h, *, cached_only=False, size=None):
    """An identifiable source rendition may differ from the archived bytes."""
    if not source:
        return None
    source = source.strip()
    if _format(ext) in ("jpg", "png", "gif", "webp"):
        direct = direct_image(source)
        if direct:
            return direct
        ref = attachment_ref(source)
        if ref:
            files = matching_files(attachment_files(ref, cached_only=cached_only), ext, w, h)
            if len(files) == 1:
                return ref[0], files[0][0]
            return None
    page = public_page(source)
    if (page and page[0].startswith("https://bsky.app/") and
            _format(ext) in ("jpg","png","gif","webp")):
        image = bluesky_file(page, w, h, size, cached_only=cached_only)
        if image:
            return "Bluesky", image
    if page and ".fanbox.cc/" in page[0]:
        files = matching_files(fanbox_files(page, cached_only=cached_only), ext, w, h)
        if len(files) == 1:
            return "Fanbox", files[0][0]
    return None


def public_preview(source, *, cached_only=False):
    """Return a single unambiguous public image or cover, never an arbitrary album item."""
    page = public_page(source)
    if page:
        images = page_images(page, cached_only=cached_only)
        return images[0] if len(images) == 1 else None
    if source and source.startswith("https://"):
        try:
            parts = urllib.parse.urlsplit(source)
            if parts.netloc in _PUBLIC_HOSTS and _media_ext(parts) in ("jpg", "png", "gif", "webp"):
                return source
        except ValueError:
            pass
    return None


_X_STATUS = re.compile(r"^https?://(?:www\.|mobile\.)?(?:x|twitter|fxtwitter|vxtwitter)\.com/"
                       r"(?P<user>[A-Za-z0-9_]{1,15}|i/web)/status/(?P<id>\d+)"
                       r"(?:/(?:photo|video)/(?P<index>[1-4]))?(?=[/?#]|$)", re.I)
_x_cache = OrderedDict()


def supported_source(source):
    return source.startswith(_MEDIA_PREFIXES) or bool(
        _X_STATUS.match(source) or public_page(source) or direct_image(source) or attachment_ref(source))


def _x_attachments(m, cached_only=False):
    """Keep attachment order, dimensions and posters, but never cache tweet text."""
    return _cached_lookup(m["id"], lambda: _fetch_x(m), cached_only, cache=_x_cache, ttl=3600)


def _fetch_x(m):
    key = m["id"]
    user = "i" if m["user"] == "i/web" else m["user"]
    # A public status may return NOT_FOUND on one embed service while its
    # media still works. Both services are only used to discover CDN URLs.
    for host in ("api.fxtwitter.com", "api.vxtwitter.com"):
        req = urllib.request.Request(f"https://{host}/{user}/status/{key}",
                                     headers={"User-Agent": UA, "Accept": "application/json"})
        try:
            with source_opener().open(req, timeout=5) as r:
                if r.status != 200:
                    continue
                payload = json.loads(r.read(1 << 20))
            if host == "api.fxtwitter.com":
                tweet = payload.get("tweet") or {}
                if payload.get("code") != 200 or str(tweet.get("id", key)) != key:
                    continue
                media = (tweet.get("media") or {}).get("all")
            else:
                if str(payload.get("tweetID")) != key:
                    continue
                media = payload.get("media_extended")
            items = []
            for item in (media or [])[:4]:
                size = item.get("size") or {}
                items.append((item.get("url") or "", item.get("thumbnail_url") or "",
                              item.get("width") or size.get("width"),
                              item.get("height") or size.get("height")))
            if items:
                return tuple(items)
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return ()


def _x_items(m):
    return tuple(item[0] for item in _x_attachments(m))


def x_candidates(source, ext, *, cached_only=False):
    m = _X_STATUS.match(source.strip())
    if not m:
        return []
    items = _x_attachments(m, cached_only)
    if m["index"]:
        i = int(m["index"]) - 1
        items = items[i:i+1]
    video = ext in ("mp4", "webm")
    candidates = []
    for url, poster, width, height in items:
        if not isinstance(url, str):
            continue
        if video:
            if not url.startswith("https://video.twimg.com/") or _media_ext(urllib.parse.urlsplit(url)) != "mp4":
                continue
            if not isinstance(poster, str) or not poster.startswith("https://pbs.twimg.com/"):
                poster = ""
        else:
            if not url.startswith("https://pbs.twimg.com/media/"):
                continue
            parts = urllib.parse.urlsplit(url)
            fmt = _media_ext(parts)
            if fmt not in ("jpg", "png", "webp", "gif"):
                continue
            url = next(_source_urls(url, fmt))
            poster = url.replace("name=orig", "name=small")
        candidates.append((url, poster, width, height))
    return candidates


def x_display(source, ext, w, h, *, cached_only=False):
    """A public rendition for display only. Never guess between similar images."""
    candidates = x_candidates(source, ext, cached_only=cached_only)
    if len(candidates) > 1:
        candidates = [c for c in candidates if w and h and c[2:] == (w, h)]
    if len(candidates) == 1:
        return candidates[0][:2]
    return None


def _media_ext(parts):
    if parts.netloc == "pbs.twimg.com":
        fmt = urllib.parse.parse_qs(parts.query).get("format", [""])[0]
        if fmt:
            return _format(fmt)
    return _format(os.path.splitext(parts.path)[1][1:].partition(":")[0])


def _source_urls(source, ext):
    """Prefer the specified attachment. Otherwise try each matching file."""
    m = _X_STATUS.match(source)
    urls = _x_items(m) if m else (source,)
    if m and m["index"]:
        i = int(m["index"]) - 1
        urls = urls[i:i+1]
    for url in urls:
        parts = urllib.parse.urlsplit(url)
        if m and parts.netloc not in ("pbs.twimg.com", "video.twimg.com"):
            continue
        if parts.scheme != "https" or parts.netloc not in _MEDIA_HOSTS or _media_ext(parts) != ext:
            continue
        if parts.netloc == "pbs.twimg.com" and parts.path.startswith("/media/"):
            query = dict(urllib.parse.parse_qsl(parts.query), name="orig")
            original = parts._replace(path=parts.path.partition(":")[0],
                                      query=urllib.parse.urlencode(query)).geturl()
            if original != url:
                yield original
        yield url


def _x_media_url(source, ext):
    if _X_STATUS.match(source):
        return next(_source_urls(source, ext), None)


def preview_stem(url):
    return hashlib.sha256(("public:" + url).encode()).hexdigest()[:32]


def audit_key(source, ext, w, h, size):
    return hashlib.sha256(json.dumps([(source or "").strip(), ext, w, h, size]).encode()).digest()


def _download_source_bytes(url, size, ext, *, copy_cache=None):
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme != "https" or parts.netloc not in _MEDIA_HOSTS
            or _media_ext(parts) != ext):
        return None
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": _MEDIA_HOSTS[parts.netloc]})
    with urllib.request.build_opener(_NoRedirect()).open(req, timeout=12) as r:
        mime = r.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        length = r.headers.get("Content-Length")
        if r.status != 200 or mime not in (_MEDIA_TYPES[ext], "application/octet-stream"):
            return None
        length = int(length) if length is not None else None
        if length is not None and length != size and not copy_cache:
            return None
        # Leave very large changed files to the viewer instead of tying up
        # the grid worker. Preserve the existing limit for exact originals.
        limit = max(size, 8 << 20)
        if copy_cache and mime == _MEDIA_TYPES[ext] and (length is None or 0 < length <= limit):
            data = r.read((length or limit) + 1)
            if len(data) > limit or (length is not None and len(data) != length):
                return None
            if len(data) != size and valid_media_bytes(data, ext, length or len(data)):
                # Preserve a changed image in the display cache only. The next
                # thumbnail request can use it without repeating this download.
                stem = preview_stem(url)
                copy_cache("preview-" + stem, "sample", stem, ext, data, mime)
                return None
            return data
        return r.read(size + 1) if length in (None, size) else None


def recover_source_media(post):
    """Keep the bytes for the viewer. A known digest must match exactly."""
    try:
        url = (post.get("source") or "").strip()
        size = post.get("file_size")
        ext = _format(post.get("file_ext"))
        direct = direct_image(url)
        if direct:
            url = direct[1]
        page = public_page(url) if post.get("resolve_page") else None
        ref = attachment_ref(url) if post.get("resolve_page") else None
        if ref or (page and ".fanbox.cc/" in page[0]):
            available = attachment_files(ref) if ref else fanbox_files(page)
            files = matching_files(available, ext, post.get("width"), post.get("height"))
            images = [u for u, _, _, n in files if not n or n == size][:32]
            if page and (len(files) != 1 or ext == "mp4"):
                page_images(page)  # Cover for ambiguous albums or a video poster.
        elif page:
            if page[0].startswith("https://bsky.app/") and bluesky_file(page, post.get("width"), post.get("height"), size):
                return None  # CDN renditions can be transcoded. Display only.
            images = page_images(page)
            if not page[2]:
                return None
        if ext not in _MEDIA_TYPES or type(size) is not int or not 0 < size <= _MAX_SOURCE:
            return None
        candidates = ((u for u in images if _media_ext(urllib.parse.urlsplit(u)) == ext)
                      if page or ref else _source_urls(url, ext))
        for candidate in candidates:
            try:
                if direct and post.get("copy_cache") and candidate == direct[1]:
                    data = _download_source_bytes(candidate, size, ext, copy_cache=post["copy_cache"])
                else:
                    data = _download_source_bytes(candidate, size, ext)
            except urllib.error.HTTPError as e:
                if e.code in (403, 404, 410):
                    continue
                raise
            if valid_media_bytes(data, ext, size):
                digest = hashlib.md5(data).hexdigest()
                if not post.get("md5") or digest == post["md5"]:
                    return digest, data
    except Exception:
        # An unavailable source must not stall metadata ingestion.
        return None
    return None


def recover_source_md5(post):
    if not post.get("md5"):
        match = recover_source_media(post)
        return match[0] if match else None


def store_candidate(con, pid, md5, source, ext, size):
    """Commit the candidate and marker together, only if its metadata is still current."""
    con.execute("SAVEPOINT candidate")
    try:
        changed = con.execute("UPDATE posts SET md5=? WHERE id=? AND (md5 IS NULL OR md5='') "
                              "AND source=? AND ext=? AND size=?", (md5, pid, source, ext, size)).rowcount
        if changed:
            con.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)",
                        (f"md5_restored:{pid}", str(int(time.time()))))
    except BaseException:
        con.execute("ROLLBACK TO candidate")
        raise
    finally:
        con.execute("RELEASE candidate")
    return bool(changed)


def recover_batch(posts):
    """Recover md5 for blank-md5 posts that expose a recoverable source.

    Returns {post_id: md5} for the posts it could fix. Never raises: a failed
    recovery just leaves that post md5-less, exactly as danbooru returned it.
    """
    recovered = {}
    for post in posts:
        pid = post.get("id")
        if not pid or pid in recovered:
            continue
        md5 = recover_source_md5(post)
        if md5:
            recovered[pid] = md5
    return recovered


def ts(iso):
    if not iso:
        return 0
    # 2026-11-13T11:16:34.989-05:00
    s = iso.replace("Z", "+00:00")
    try:
        import datetime as dt
        return int(dt.datetime.fromisoformat(s).timestamp())
    except Exception:
        return 0


def connect():
    c = sqlite3.connect(_db_path, timeout=60, isolation_level=None)
    c.execute("PRAGMA journal_mode=WAL")   # set once here, never per-worker mid-flight
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA temp_store=MEMORY")
    c.execute("PRAGMA cache_size=-65536")
    return c


def upsert(c, posts):
    rows = [(
        p.get("id"), ts(p.get("created_at")), p.get("md5"), p.get("file_ext"),
        p.get("file_size"), p.get("image_width"), p.get("image_height"),
        p.get("rating"), p.get("score") or 0, p.get("fav_count") or 0,
        1 if p.get("is_pending") else 0, 1 if p.get("is_deleted") else 0,
        (p.get("source") or "")[:512], p.get("tag_string") or "",
    ) for p in posts if p.get("id")]
    if not rows:
        return 0
    # Fetch outside the write transaction. A marker records a candidate only.
    recovered = recover_batch(posts)
    if recovered:
        rows = [(r[0], r[1], recovered.get(r[0], r[2])) + r[3:] for r in rows]
    # Storage guard runs BEFORE any transaction opens, so a refusal leaves no
    # work in flight and the caller can stop cleanly and resume later.
    SG.require_safe(c)
    c.execute("BEGIN IMMEDIATE")
    try:
        # A real UPDATE fires posts_au, which removes the old FTS terms before
        # inserting the new ones. REPLACE skips the DELETE trigger unless
        # recursive_triggers is enabled and can leave stale search entries.
        c.executemany(
            "INSERT INTO posts "
            "(id,created_at,md5,ext,size,w,h,rating,score,favs,pending,deleted,source,tags) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "created_at=excluded.created_at,md5=excluded.md5,ext=excluded.ext,"
            "size=excluded.size,w=excluded.w,h=excluded.h,rating=excluded.rating,"
            "score=excluded.score,favs=excluded.favs,pending=excluded.pending,"
            "deleted=excluded.deleted,source=excluded.source,tags=excluded.tags",
            rows,
        )
        # RESTORED-MARK: same transaction as the posts, so a marker can never
        # outlive a rolled-back insert.
        if recovered:
            now = int(time.time())
            c.executemany(
                "INSERT OR IGNORE INTO meta(k,v) VALUES(?,?)",
                [(f"md5_restored:{pid}", str(now)) for pid in recovered])
        c.execute("COMMIT")
    except BaseException:
        if c.in_transaction:
            c.rollback()
        raise
    return len(rows)


def crawl_band(c, lo, hi):
    """Newest-first through (lo, hi]; commit progress after every batch."""
    cur = hi
    fetched = 0
    while cur > lo:
        batch = fetch_range(lo, cur)
        if not batch:
            break
        n = upsert(c, batch)
        fetched += n
        lowest = min(p["id"] for p in batch)
        c.execute("INSERT INTO coverage(band_lo,fetched,last_id,complete,updated_at) VALUES (?,?,?,0,?) "
                  "ON CONFLICT(band_lo) DO UPDATE SET fetched=coverage.fetched+?, last_id=?, updated_at=?",
                  (lo, n, lowest, int(time.time()), n, lowest, int(time.time())))
        if len(batch) < LIMIT:
            break                      # short page = window exhausted
        nxt = lowest - 1
        if nxt >= cur:
            break
        cur = nxt
    c.execute("UPDATE coverage SET complete=1, updated_at=? WHERE band_lo=?", (int(time.time()), lo))
    return fetched


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "crawl"
    c = connect()
    if mode == "init":
        c.executescript(open(os.path.join(os.path.dirname(__file__), "schema.sql")).read())
        print("schema ready:", _db_path)
        return
    if mode == "crawl":
        hi = int(sys.argv[2]) if len(sys.argv) > 2 else int(
            json.loads(urllib.request.urlopen(
                api_request(f"{API}?limit=1&tags=order:id_desc"),
                timeout=30).read())[0]["id"])
        lo_bound = int(os.environ.get("DANBO_LO", "1"))
        bands = [(b, min(b + BAND - 1, hi)) for b in range(lo_bound, hi + 1, BAND)]
        done = {r[0] for r in c.execute("SELECT band_lo FROM coverage WHERE complete=1")}
        todo = [(lo, h) for lo, h in bands if lo not in done]
        print(f"target max id {hi}; {len(bands)} bands; {len(todo)} to do", flush=True)
        t0 = time.time(); total = 0
        for i, (lo, h) in enumerate(todo, 1):
            n = crawl_band(c, lo, h)
            total += n
            el = time.time() - t0
            rate = total / el if el else 0
            print(f"[{i}/{len(todo)}] band {lo}-{h}: +{n} (total {total}, {rate:.0f}/s)", flush=True)
        print(f"done: {total} posts in {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
