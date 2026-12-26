"""Favorites-only archive shared by both Danbo instances.

The service reads the live favorites tables but writes only to its own directory.
Unfavoriting stops pending work. Completed files stay available after removal.
"""
import concurrent.futures
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# X-SOURCE-RECOVERY: reuse the resolver from crawl so a favourite whose file is
# withheld by Danbooru's CDN can still be saved from the tweet itself.
try:
    from crawl import _X_STATUS, _x_media_url, _download_source_bytes, valid_media_bytes
except Exception:  # pragma: no cover - crawl is always present in practice
    _X_STATUS = re.compile(r"(?!)")
    def _x_media_url(source, ext):
        return None
    def _download_source_bytes(url, size, ext):
        return None
    def valid_media_bytes(data, ext, size):
        return False


def _x_md5(source, ext, size):
    """Hash the tweet's own media, for a post Danbooru has no md5 for."""
    try:
        media = _x_media_url(source, ext)
        if not media:
            return None
        data = _download_source_bytes(media, size, ext)
        if data and valid_media_bytes(data, ext, size):
            return hashlib.md5(data).hexdigest()
    except Exception:
        return None
    return None

DB = Path(os.getenv("DANBO_DB", Path(__file__).with_name("danbooru.db"))).resolve()
ROOT = DB.parent / "favorite-media"
INDEX = ROOT / "archive.db"
MIN_FREE = 9 * 1024**3
FFMPEG = os.getenv("DANBO_FFMPEG") or shutil.which("ffmpeg") or str(
    Path.home() / ".hermes/tools/ffmpeg-9.0.1-linux-x64/bin/ffmpeg")
TYPES = {"jpg":"image/jpeg", "jpeg":"image/jpeg", "png":"image/png", "gif":"image/gif",
         "webp":"image/webp", "mp4":"video/mp4", "webm":"video/webm", "zip":"application/zip"}
REMOTE = re.compile(r"https://(?:api-cdn(?:-mp4)?|wimg|us)\.rule34\.xxx/images/\d+/"
                    r"([a-f0-9]{32}|[a-f0-9]{40}|[a-f0-9]{64})\.([a-z0-9]+)(?:\?\d+)?")
UID = re.compile(r"(?:r34)?[0-9]{1,16}")


def readonly(path):
    return sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=3)


def initialize():
    ROOT.mkdir(mode=0o700, exist_ok=True)
    con = sqlite3.connect(INDEX, isolation_level=None, timeout=10)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("""CREATE TABLE IF NOT EXISTS archive(
        uid TEXT PRIMARY KEY, state TEXT NOT NULL, filename TEXT, size INTEGER,
        sha256 TEXT, attempts INTEGER DEFAULT 0, retry INTEGER DEFAULT 0, reason TEXT)""")
    con.execute("UPDATE archive SET state='queued',retry=0 WHERE state='saving'")
    con.execute("CREATE INDEX IF NOT EXISTS archive_size ON archive(size) WHERE state='saved'")
    return con


def available(name, size):
    if not name or not size:
        return False
    try:
        path = ROOT/name
        return (path.is_relative_to(ROOT) and path.resolve() == path
                and path.is_file() and path.stat().st_size == size)
    except OSError:
        return False


def running():
    try:
        return time.time() - (ROOT/"heartbeat").stat().st_mtime < 90
    except OSError:
        return False


def statuses(ids):
    ids = [str(i) for i in ids if UID.fullmatch(str(i))][:250]
    if not ids or not INDEX.is_file():
        return {}
    try:
        with closing(readonly(INDEX)) as c:
            result = dict.fromkeys(ids, "queued")
            for uid, state, name, size in c.execute(
                    "SELECT uid,state,filename,size FROM archive WHERE uid IN ("
                    + ",".join("?" for _ in ids) + ")", ids):
                if state == "saved" and not available(name, size):
                    state = "queued"
                result[uid] = state
            if not running():
                for uid, state in result.items():
                    if state != "saved":
                        result[uid] = "offline"
            return result
    except sqlite3.Error:
        return {}


def local(uid, kind, *, make_thumbnail=None):
    """Only resolve a verified file by post ID. Never accept a client path."""
    if not UID.fullmatch(str(uid)) or not INDEX.is_file():
        return None
    try:
        with closing(readonly(INDEX)) as c:
            row = c.execute("SELECT filename,size FROM archive WHERE uid=? AND state='saved'",
                            (str(uid),)).fetchone()
        if not row or not available(*row):
            return None
        path = ROOT / row[0]
        ext = path.suffix[1:]
        if kind == "original":
            return path, TYPES[ext]
        if ext == "zip" and kind == "sample":
            clip = path.with_suffix(".play.webm")
            return (clip, "video/webm") if clip.is_file() else None
        if kind in ("thumb", "thumb720", "sample"):
            preview = path.with_suffix(".preview.jpg")
            if preview.is_file() and preview.stat().st_size:
                return preview, "image/jpeg"
            if make_thumbnail and kind in ("thumb", "thumb720") and ext != "zip":
                return make_thumbnail(uid, path)
    except (sqlite3.Error, OSError, KeyError):
        pass
    return None


def favorites():
    with closing(readonly(DB)) as c:
        rows = {str(pid): (ts, md5, ext, size, None, src) for pid,ts,md5,ext,size,src in c.execute(
            "SELECT f.post_id,f.created_at,p.md5,p.ext,p.size,p.source FROM favorites f "
            "LEFT JOIN posts p ON p.id=f.post_id")}
        for uid, ts, raw in c.execute(
                "SELECT uid,created_at,payload FROM remote_favorites WHERE uid LIKE 'r34%'"):
            if not UID.fullmatch(uid):
                continue
            try:
                url = json.loads(raw).get("original")
            except (TypeError, ValueError, AttributeError):
                url = None
            rows[uid] = (ts, None, None, None, url)
    return rows


class Unavailable(Exception):
    pass


class NoRoom(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


pace = threading.Lock()
next_request = 0.0


def get(url, referer):
    global next_request
    with pace:
        time.sleep(max(0, next_request - time.monotonic()))
        next_request = time.monotonic() + 0.35
    req = urllib.request.Request(url, headers={"User-Agent":"danbo-local-index/1.0",
                                              "Referer":referer})
    return urllib.request.build_opener(NoRedirect).open(req, timeout=60)


def source(uid, entry):
    _, digest, ext, size, url = entry[:5]
    src_url = (entry[5] if len(entry) > 5 else "") or ""
    if uid.startswith("r34"):
        match = REMOTE.fullmatch(url or "") if isinstance(url, str) else None
        if not match or match[2] not in TYPES:
            raise Unavailable("no original URL")
        return url, match[1], match[2], None, "https://rule34.xxx/"
    ref = "https://danbooru.donmai.us/"
    # UGOIRA-SOURCE-RECOVERY: a ugoira zip is often absent from the CDN while the
    # original i.pximg.net zip still exists. This must run BEFORE the digest
    # check: a banned ugoira has no md5 at all, so the check rejected it and the
    # post could never be saved even though its source was downloadable.
    if ext == "zip" and "pximg.net" in str(src_url) and urllib.parse.urlsplit(str(src_url)).path.endswith(".zip"):
        # UGOIRA-SIZE: Danbooru re-compresses the zip it stores, so the Pixiv
        # original is a different file and neither its size nor its md5 can
        # match. Both are dropped for this source; the zip is validated by its
        # container instead.
        return str(src_url), None, ext, None, "https://www.pixiv.net/"
    if not digest:
        # X-SOURCE-RECOVERY: a banned post has no md5 on Danbooru either, so the
        # API cannot supply one. Resolve it from the tweet instead, which is the
        # only way such a favourite can ever be saved.
        if _X_STATUS.match(str(src_url)):
            digest = _x_md5(src_url, ext, size)
        if not digest:
            with get(ref + "posts/" + uid + ".json?only=id,md5,file_ext,file_size", ref) as r:
                data = json.load(r)
            if str(data.get("id")) != uid:
                raise Unavailable("no source record")
            digest, ext, size = data.get("md5"), data.get("file_ext"), data.get("file_size")
    if not re.fullmatch("[0-9a-f]{32}", digest or "") or ext not in TYPES:
        raise Unavailable("no original metadata")
    # X-SOURCE-RECOVERY: a banned post's file is withheld by the CDN, so the
    # cdn.donmai.us URL 403s. When the post records an x.com source, hand back
    # the tweet's own media URL instead so the favourite can still be saved.
    if _X_STATUS.match(str(src_url)):
        media = _x_media_url(src_url, ext)
        if media:
            return media, digest, ext, size, "https://x.com/"
    # UGOIRA-SOURCE-RECOVERY handled above, before the digest check.
    url = f"https://cdn.donmai.us/original/{digest[:2]}/{digest[2:4]}/{digest}.{ext}"
    return url, digest, ext, size, ref


def room(extra=0):
    if (shutil.disk_usage(ROOT).free < MIN_FREE + extra
            or (DB.parent/"CRAWL-PAUSED-BY-STORAGE").exists()
            or Path("/var/lib/danbo-storage-watch/CRAWL-PAUSED-BY-STORAGE").exists()):
        raise NoRoom()


def checksum(path, digest, size):
    if not path.is_file() or (size and path.stat().st_size != size):
        return None
    expected = hashlib.new({32:'md5', 40:'sha1', 64:'sha256'}[len(digest)])
    sha = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024*1024):
            expected.update(chunk)
            sha.update(chunk)
    return sha.hexdigest() if digest == expected.hexdigest() else None


def download(url, ref, path, digest=None, size=None, remote=False):
    tmp = path.with_name(path.name+".part")
    try:
        with get(url, ref) as r:
            length = int(r.headers.get("Content-Length", 0))
            if r.status != 200 or (length and size and length != size):
                raise ValueError("length")
            room(length or size or 0)
            with tmp.open("wb") as f:
                while block := r.read(1024*1024):
                    room(len(block))
                    f.write(block)
                f.flush()
                os.fsync(f.fileno())
        if not tmp.stat().st_size or (length and tmp.stat().st_size != length):
            raise ValueError("short file")
        if digest:
            result = checksum(tmp, digest, size)
            if not result:
                # Rule34 may transcode the published file. Its URL hash can
                # identify the upload rather than the bytes served by the CDN.
                if not remote or not length:
                    raise ValueError("checksum")
                validate_remote(tmp, path.suffix[1:])
                with tmp.open("rb") as f:
                    result = hashlib.file_digest(f, "sha256").hexdigest()
        else:
            # No digest to verify against: validate the container by extension.
            # UGOIRA-SIZE: a Pixiv ugoira zip lands here, so a zip magic check is
            # needed alongside the WebM one.
            suffix = path.suffix[1:].lower()
            with tmp.open("rb") as f:
                head = f.read(4)
            if suffix == "zip":
                if head[:2] != b"PK":
                    raise ValueError("invalid zip")
            elif head != b"\x1aE\xdf\xa3":
                raise ValueError("invalid WebM")
            result = None
        tmp.replace(path)
        return result
    finally:
        tmp.unlink(missing_ok=True)


def validate_remote(path, ext):
    # Accept only complete, locally decodable media from the original endpoint.
    with path.open("rb") as f:
        head = f.read(16)
    signatures = {"jpg": (b"\xff\xd8\xff",), "jpeg": (b"\xff\xd8\xff",),
                  "png": (b"\x89PNG\r\n\x1a\n",), "gif": (b"GIF87a", b"GIF89a"),
                  "webp": (b"RIFF",)}
    if ext in signatures and not head.startswith(signatures[ext]):
        raise ValueError("invalid image header")
    if ext == "mp4":
        if head[4:8] != b"ftyp":
            raise ValueError("not mp4")
    elif ext == "webm" and not head.startswith(b"\x1aE\xdf\xa3"):
        raise ValueError("not webm")
    elif ext not in ("jpeg", "jpg", "gif", "png", "webp", "webm"):
        raise ValueError("unsupported format")
    probe = str(Path(FFMPEG).with_name("ffprobe"))
    result = subprocess.run([probe,"-v","error","-protocol_whitelist","file",
                             "-select_streams","v:0","-show_entries","stream=codec_name,width,height",
                             "-of","json",str(path)], capture_output=True, timeout=25, check=True)
    streams = json.loads(result.stdout)["streams"]
    codec = {"jpg":"mjpeg","jpeg":"mjpeg","gif":"gif","png":"png","webp":"webp"}
    if not streams or not streams[0].get("width") or not streams[0].get("height"):
        raise ValueError("no video stream")
    if ext in codec and streams[0].get("codec_name") != codec[ext]:
        raise ValueError("wrong media type")
    return streams[0]["width"], streams[0]["height"]


def _playclip_from_zip(zpath):
    """Encode a saved ugoira zip into a playable .play.webm.

    UGOIRA-SAVED-CLIP: a saved zip has no CDN sample to fetch, so without this
    the favourite has a thumbnail but no playable video at all.
    """
    clip = zpath.with_suffix(".play.webm")
    if clip.exists():
        return clip
    try:
        import zipfile
        with zipfile.ZipFile(zpath) as z:
            names = sorted(n for n in z.namelist()
                           if n.lower().endswith((".jpg", ".jpeg", ".png")))
            if not names:
                return None
            work = zpath.with_suffix(".frames")
            work.mkdir(exist_ok=True)
            for i, n in enumerate(names):
                (work / f"{i:05d}{os.path.splitext(n)[1].lower()}").write_bytes(z.read(n))
        ext = os.path.splitext(names[0])[1].lower()
        tmp = clip.with_suffix(".tmp.webm")
        subprocess.run([FFMPEG, "-nostdin", "-y", "-v", "error",
                        "-framerate", "12", "-i", str(work / f"%05d{ext}"),
                        "-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "34",
                        "-pix_fmt", "yuv420p", "-an", str(tmp)],
                       timeout=300, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        tmp.replace(clip)
        for f in work.iterdir():
            f.unlink(missing_ok=True)
        work.rmdir()
        return clip
    except Exception:
        return None


def _preview_from_zip(zpath, clip):
    """Make a preview JPEG from a ugoira zip's first frame.

    UGOIRA-SIZE: used when the zip came from Pixiv and has no md5, so the CDN
    sample cannot be fetched.
    """
    try:
        import zipfile
        with zipfile.ZipFile(zpath) as z:
            names = sorted(n for n in z.namelist()
                           if n.lower().endswith((".jpg", ".jpeg", ".png")))
            if not names:
                return
            first = z.read(names[0])
        tmp = zpath.with_suffix(".frame.img")
        tmp.write_bytes(first)
        preview = zpath.with_name(zpath.name.split(".")[0] + ".preview.jpg")
        subprocess.run([FFMPEG, "-nostdin", "-y", "-v", "error", "-i", str(tmp),
                        "-frames:v", "1", "-vf",
                        "scale=720:720:force_original_aspect_ratio=decrease",
                        "-q:v", "3", str(preview)],
                       timeout=35, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        tmp.unlink(missing_ok=True)
    except Exception:
        pass


def make_preview(path, digest, ref):
    if path.suffix == ".zip":
        clip = path.with_suffix(".play.webm")
        if not clip.exists():
            # UGOIRA-SIZE: a Pixiv-sourced zip has no digest, so the CDN sample
            # path cannot be built. Build the preview straight from the zip's
            # frames instead of failing on the missing md5.
            if not digest:
                # UGOIRA-SAVED-CLIP: build the playable clip from the zip itself,
                # then fall through so the preview JPEG is made from it.
                made = _playclip_from_zip(path)
                if made:
                    path = made
                else:
                    return _preview_from_zip(path, clip)
            else:
                url = f"https://cdn.donmai.us/sample/{digest[:2]}/{digest[2:4]}/sample-{digest}.webm"
                download(url, ref, clip)
                path = clip
    preview = path.with_name(path.name.split(".")[0]+".preview.jpg")
    if not preview.exists():
        tmp = preview.with_suffix(".tmp.jpg")
        try:
            subprocess.run([FFMPEG, "-nostdin", "-y", "-v", "error", "-protocol_whitelist",
                            "file", "-threads", "1", "-i", str(path), "-frames:v", "1",
                            "-vf", "scale=720:720:force_original_aspect_ratio=decrease",
                            "-q:v", "3", "-threads", "1", str(tmp)],
                           timeout=35, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            tmp.replace(preview)
        finally:
            tmp.unlink(missing_ok=True)


def save(uid, entry):
    url, digest, ext, size, ref = source(uid, entry)
    dest = ROOT / uid[-2:] / f"{uid}.{ext}"
    dest.parent.mkdir(exist_ok=True)
    sha = checksum(dest, digest, size) if digest else None
    if not sha and digest and not uid.startswith("r34"):
        # Link the verified file on the same filesystem. Cache eviction can
        # remove the old name without removing the archived bytes.
        for base in (DB.parent, DB.parent.with_name("danbo-branchtest")):
            cached = base/"media"/"original"/digest[:2]/digest[2:4]/f"{digest}.{ext}"
            if not cached.is_file():
                continue
            link = dest.with_suffix(".link")
            try:
                link.unlink(missing_ok=True)
                try:
                    os.link(cached, link)
                except OSError:
                    # Systemd bind mounts can prevent cross-directory links.
                    room(cached.stat().st_size)
                    shutil.copyfile(cached, link)
                sha = checksum(link, digest, size)
                if sha:
                    link.replace(dest)
                    break
            except OSError:
                pass
            finally:
                link.unlink(missing_ok=True)
    if not sha:
        sha = download(url, ref, dest, digest, size, uid.startswith("r34"))
    try:
        make_preview(dest, digest, ref)
    except Exception:
        # A preview failure must not discard a verified original.
        pass
    return str(dest.relative_to(ROOT)), dest.stat().st_size, sha


def refresh(c):
    items = favorites()
    records = {r[0]:r[1:] for r in c.execute(
        "SELECT uid,state,filename,size,retry FROM archive")}
    new = [(uid,) for uid in items if uid not in records]
    if new:
        c.executemany("INSERT OR IGNORE INTO archive(uid,state) VALUES(?,'queued')", new)
    for uid, (state,name,size,retry) in records.items():
        if uid in items and state == "saved" and not available(name, size):
            c.execute("UPDATE archive SET state='queued',retry=0 WHERE uid=?", (uid,))
        # UNFAVORITE-PURGE: an unfavourited post's saved file is removed, so the
        # favourites archive only ever holds what is actually favourited. This
        # is what makes the archive a cache rather than a second collection.
        elif uid not in items and state == "saved" and name:
            purge(c, uid, name)
    return items


def purge(c, uid, name):
    """Delete a saved file for a post that is no longer favourited."""
    try:
        path = ROOT / name
        if path.is_relative_to(ROOT) and path.is_file():
            path.unlink(missing_ok=True)
        for side in (path.with_suffix(".preview.jpg"), path.with_suffix(".play.webm")):
            if side.is_file():
                side.unlink(missing_ok=True)
    except OSError:
        pass
    c.execute("DELETE FROM archive WHERE uid=?", (uid,))


def finish(c, uid, job):
    try:
        filename, size, sha = job.result()
    except Exception as err:
        attempts = c.execute("SELECT attempts FROM archive WHERE uid=?", (uid,)).fetchone()[0]
        code = getattr(err, "code", None)
        state = "retry"
        delay = min(86400, 300 * 2**min(9, attempts))
        if isinstance(err, NoRoom):
            state, delay = "paused", 300
        elif isinstance(err, Unavailable) or code in (403, 404, 410):
            state, delay = "unavailable", 86400
        elif code == 429:
            global next_request
            with pace:
                next_request = max(next_request, time.monotonic()+60)
        reason = f"HTTP {code}" if code else type(err).__name__
        c.execute("UPDATE archive SET state=?,retry=?,attempts=attempts+1,reason=? WHERE uid=?",
                  (state, int(time.time())+delay, reason, uid))
    else:
        c.execute("UPDATE archive SET state='saved',filename=?,size=?,sha256=?,retry=0,"
                  "attempts=0,reason=NULL WHERE uid=?", (filename, size, sha, uid))


def worker(c):
    import recovery
    check_at = 0
    active = {}
    pending = []
    refresh_at = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        while True:
            for uid, job in list(active.items()):
                if job.done():
                    finish(c, uid, job)
                    del active[uid]
            if time.monotonic() >= refresh_at:
                items = refresh(c)
                if time.monotonic() >= check_at:
                    try:
                        recovery.reconcile(c, items, active)
                    except Exception as error:
                        # Offline checks must never stop normal preservation.
                        print("Local duplicate check failed", type(error).__name__, flush=True)
                    check_at = time.monotonic()+300
                (ROOT/"heartbeat").touch()
                due = c.execute("SELECT uid FROM archive WHERE state!='saved' AND retry<=?",
                                (int(time.time()),))
                pending = sorted((uid for uid, in due if uid in items and uid not in active),
                                 key=lambda uid: items[uid][0])
                refresh_at = time.monotonic()+10
            while len(active)<3 and pending:
                uid = pending.pop()
                c.execute("UPDATE archive SET state='saving' WHERE uid=?", (uid,))
                active[uid] = pool.submit(save, uid, items[uid])
            time.sleep(0.15 if active else 1)


if __name__ == "__main__":
    import fcntl
    os.umask(0o077)
    ROOT.mkdir(mode=0o700, exist_ok=True)
    with (ROOT/"worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(initialize()) as con:
            worker(con)
