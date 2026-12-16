"""Read-only local recovery checks. Only the archive worker can link verified copies."""
from contextlib import closing
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import zipfile

import favorite_store as fs
import mediacache as mc

MD5 = re.compile(r"[0-9a-f]{32}")


def _format(ext):
    return "jpg" if ext == "jpeg" else ext


def _history(uid, current):
    """Return only compatible metadata from the checksum-verified offline export."""
    try:
        with (fs.ROOT / "history.json").open(encoding="utf8") as stream:
            export = json.load(stream)
        old = export["posts"].get(uid) if export["version"] == 1 else None
        if not isinstance(old, dict):
            return "none", current
        fields = ("md5", "size", "w", "h", "ext")
        for k in fields:
            value = old.get(k)
            if value and current.get(k) and _format(current[k]) != _format(value):
                return "conflict", current
        if old.get("md5") and not MD5.fullmatch(old["md5"]):
            return "conflict", current
        merged = {k: current.get(k) or old.get(k) for k in fields}
        return ("hash" if old.get("md5") else "metadata"), merged
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        return "none", current


@lru_cache(maxsize=512)
def _inspect(path, stamp, ext, sha):
    """Cache successful probes by file identity, timestamps, size and stored checksum."""
    if ext == "zip":
        # Ugoira originals contain frames, never extract files from the archive.
        with zipfile.ZipFile(path) as frames:
            if not frames.namelist() or not all(
                    n.lower().endswith((".jpg", ".jpeg", ".png")) for n in frames.namelist()):
                return None
            with frames.open(frames.namelist()[0]) as first:
                if not first.read(8).startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
                    return None
        dimensions = None
    else:
        dimensions = fs.validate_remote(path, ext)
    strong, identity = hashlib.sha256(), hashlib.md5()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            strong.update(chunk)
            identity.update(chunk)
    if strong.hexdigest() == sha and _stamp(path) == stamp:
        return identity.hexdigest(), dimensions
    return None


def _stamp(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size


def _verified(path, root, size, sha, target):
    """Return the actual digest only if the file and expected media metadata agree."""
    try:
        if (not path.is_file() or path.resolve() != path or not path.is_relative_to(root)
                or not size or (target["size"] and size != target["size"])):
            return None
        ext = _format(path.suffix[1:].lower())
        if ext not in fs.TYPES or ext != _format(target["ext"]):
            return None
        stamp = _stamp(path)
        if stamp[-1] != size:
            return None
        probe = _inspect(path, stamp, ext, sha)
        if probe:
            digest, dims = probe
            if dims and any(target[k] and target[k] != v for k, v in zip(("w","h"), dims)):
                return None
            return digest
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, zipfile.BadZipFile):
        pass
    return None


def _archive(uid):
    if fs.INDEX.is_file():
        with closing(fs.readonly(fs.INDEX)) as a:
            return a.execute("SELECT state,reason,filename,size,sha256 FROM archive WHERE uid=?",
                             (uid,)).fetchone()


def _verified_original(con, uid, target, archive):
    """The old md5_restored marker alone is never proof of a recovery."""
    if archive and archive[0] == "saved":
        name, size, sha = archive[2:]
        digest = _verified(fs.ROOT / name, fs.ROOT, size, sha, target) if name else None
        return bool(digest and (not target["md5"] or digest == target["md5"]))
    if not target["md5"]:
        return False
    row = con.execute("SELECT path,bytes,sha256 FROM media_cache WHERE post_id=? AND kind='original'",
                      (uid,)).fetchone()
    if row:
        root = Path(mc.MEDIA).absolute()
        return _verified(root / row[0], root, row[1], row[2], target) == target["md5"]
    return False


def badge(con, pid, md5, ext, size, w, h, marked, favorite):
    """Keep the grid cheap. Only investigate legacy candidates or an archive alias."""
    if not (marked or favorite or not md5):
        return False
    try:
        record = _archive(str(pid))
        alias = record and record[0] == "saved" and record[2] and Path(record[2]).stem != str(pid)
        if marked or alias or (not md5 and record and record[0] == "saved"):
            return _verified_original(con, str(pid), dict(md5=md5, ext=ext, size=size, w=w, h=h), record)
    except sqlite3.Error:
        pass
    return False


def _tags(con, uid):
    if uid.isdigit():
        row = con.execute("SELECT tags FROM posts WHERE id=?", (uid,)).fetchone()
        return set(row[0].split()) if row else set()
    row = con.execute("SELECT payload FROM remote_favorites WHERE uid=?", (uid,)).fetchone()
    try:
        tags = json.loads(row[0]).get("tags", []) if row else []
        return set(tags.split() if isinstance(tags, str) else tags)
    except (ValueError, TypeError, AttributeError):
        return set()


def _matches(con, uid, target, tags):
    """Only inspect archived originals of the exact byte length, never an entire gallery."""
    if not target["size"] or not fs.INDEX.is_file():
        return []
    expected = target["md5"]
    if not expected and not (target["w"] and target["h"]):
        return []
    with closing(fs.readonly(fs.INDEX)) as a:
        rows = a.execute("SELECT uid,filename,sha256 FROM archive "
                         "WHERE state='saved' AND size=? AND uid!=? ORDER BY uid LIMIT 32",
                         (target["size"], uid)).fetchall()
    matches = []
    for other, filename, sha in rows:
        if not fs.UID.fullmatch(other) or not filename:
            continue
        if not expected and target["ext"] == "zip":
            continue
        digest = _verified(fs.ROOT / filename, fs.ROOT, target["size"], sha, target)
        if not digest or (expected and digest != expected):
            continue
        matches.append(dict(uid=other, source="Rule34" if other.startswith("r34") else "Danbooru",
                            common_tags=len(tags & _tags(con, other)), exact=bool(expected)))
    return sorted(matches, key=lambda m: -m["common_tags"])


def describe(con, pid):
    """Diagnostics expose no filesystem paths, URLs, hashes or raw server errors."""
    uid = str(pid)
    row = con.execute("SELECT md5,ext,size,w,h,source,deleted,tags FROM posts WHERE id=?",
                      (uid,)).fetchone()
    if not row:
        return None
    md5, ext, size, w, h, source, deleted, tags = row
    current = dict(md5=md5, ext=ext, size=size, w=w, h=h)
    history, target = _history(uid, current)
    record = _archive(uid)
    state, reason, name = record[:3] if record else (None, None, None)
    marked = bool(con.execute("SELECT 1 FROM meta WHERE k=?", ("md5_restored:"+uid,)).fetchone())
    result = dict(history=history, matches=[], match_count=0, restored=False)

    def answer(status, message):
        return dict(result, state=status, message=message, restored=status == "restored")

    if state == "saved" and not fs.available(name, record[3]):
        return answer("missing_file", "The archived file is missing or incomplete. A new copy is needed.")
    if state == "saved":
        if md5 and not marked and Path(name).stem == uid:
            return answer("saved", "Original saved.")
        if _verified_original(con, uid, current, record):
            return answer("restored", "Original verified in your archive.")
        return answer("unverified", "A local file exists, but it couldn’t be verified against this post.")
    if marked and _verified_original(con, uid, current, None):
        return answer("restored", "Original verified in the temporary cache. Favorite it to keep a copy."
                      if not record else "Original verified in the temporary cache. Archive save pending.")
    matches = _matches(con, uid, target, set(tags.split()))
    if matches:
        if history == "conflict":
            for match in matches:
                match["exact"] = False
        result.update(matches=matches[:3], match_count=len(matches))
        if matches[0]["exact"]:
            return answer("possible_match", "A saved copy matches the original file hash.")
        return answer("possible_match", "Same file size, dimensions and format. Identity unconfirmed.")
    if reason in ("HTTP 404", "HTTP 410"):
        return answer("not_found", "The source returned " + reason + ". No verified local copy found.")
    if state == "paused":
        return answer("pending", "Archiving is paused until storage is available.")
    if state == "retry" or (reason or "").startswith("HTTP "):
        return answer("download_failed", "The last download failed. The archive will retry.")
    if deleted:
        return answer("missing_file", "Marked deleted upstream. No verified local copy found.")
    if marked:
        return answer("unverified", "A file reference was found. The original hasn’t been verified yet.")
    if not md5:
        if not (source or "").strip().lower().startswith(("http://", "https://")):
            return answer("missing_source", "No source link or verified original is available.")
        return answer("missing_file", "A source link exists, but the original file is unavailable.")
    if state in ("queued", "saving"):
        return answer("pending", "Saving the original.")
    if state == "unavailable":
        return answer("missing_file", "No original was available at the last archive check.")
    return answer("available", "The post has a file reference.")


def review(con):
    """List unresolved Danbo favorites independently of pagination and gallery filters."""
    if not fs.INDEX.is_file():
        return None
    with closing(fs.readonly(fs.INDEX)) as archive:
        records = archive.execute(
            "SELECT uid,filename,size FROM archive WHERE state='saved' AND uid NOT LIKE 'r34%'").fetchall()
    saved = {uid for uid, name, size in records if fs.available(name, size)}
    ids = con.execute("SELECT post_id FROM favorites ORDER BY created_at DESC").fetchall()
    reports = []
    for pid, in ids:
        if str(pid) in saved:
            continue
        report = describe(con, pid)
        if report is None:
            report = dict(state="missing_file", message="Post metadata is missing.", matches=[])
        if report["state"] not in ("saved", "available"):
            reports.append(dict(id=pid, **report))
    reports.sort(key=lambda r: not r["matches"])
    return reports


def reconcile(archive, items, active):
    """Link exact local copies in the worker. Never overwrite a saved row or use a guess."""
    pending = archive.execute("SELECT uid FROM archive WHERE state IN ('queued','retry','unavailable')"
                              " AND uid NOT LIKE 'r34%'").fetchall()
    with closing(fs.readonly(fs.DB)) as con:
        for uid, in pending:
            if uid not in items or uid in active or not uid.isdigit():
                continue
            row = con.execute("SELECT md5,ext,size,w,h FROM posts WHERE id=?", (uid,)).fetchone()
            if not row:
                continue
            history, target = _history(uid, dict(zip(("md5","ext","size","w","h"), row)))
            if history == "conflict" or not MD5.fullmatch(target["md5"] or ""):
                continue
            matches = _matches(con, uid, target, set())
            if not matches or not matches[0]["exact"]:
                continue
            # Both records reference one durable file. Unfavoriting retains saved files.
            archive.execute("""
                UPDATE archive SET state='saved', (filename,size,sha256)=(
                  SELECT filename,size,sha256 FROM archive WHERE uid=? AND state='saved'),
                  retry=0,attempts=0,reason=NULL
                WHERE uid=? AND state IN ('queued','retry','unavailable')
            """, (matches[0]["uid"], uid))
