"""Read historical metadata for missing Danbo favorites, without restoring over the DB.

Use a standalone SQLite backup and its uncompressed SHA-256. For zstd backups,
the temporary file is sparse on Linux. Keep table branches and candidate leaves,
then check the exact page paths before letting SQLite read any requested values.
No URLs are opened. Candidate metadata is never written to posts or the archive.
"""
import argparse
from bisect import bisect_left
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile

MAX_SCRATCH = 256 * 1024**2
FIELDS = ("md5", "ext", "size", "w", "h", "source")


def readonly(path, immutable=False):
    uri = path.resolve().as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")
    return closing(sqlite3.connect(uri, uri=True))


def targets(db):
    with readonly(db.parent / "favorite-media" / "archive.db") as archive:
        saved = {uid for uid, in archive.execute("SELECT uid FROM archive WHERE state='saved'")}
    with readonly(db) as live:
        return sorted(pid for pid, md5 in live.execute(
            "SELECT f.post_id,p.md5 FROM favorites f LEFT JOIN posts p ON p.id=f.post_id")
            if not md5 or str(pid) not in saved)


def number(page, offset, length=4):
    return int.from_bytes(page[offset:offset+length], "big")


def varint(page, offset):
    value = 0
    for i in range(8):
        byte = page[offset+i]
        value = (value << 7) | (byte & 127)
        if byte < 128:
            return value, offset+i+1
    return (value << 8) | page[offset+8], offset+9


def candidate(page, ids):
    # Table branch pages and likely leaf pages. The exact walk below requests
    # missed leaves too, e.g. an absent ID in a gap between two pages.
    if page[0] != 13:
        return page[0] == 5
    n = number(page, 3, 2)
    if not n or 8+2*n > len(page):
        return False

    def rowid(i):
        _, pos = varint(page, number(page, 8+2*i, 2))
        return varint(page, pos)[0]

    # Overflow data can also start with the leaf magic byte.
    try:
        first = rowid(0)
        if first <= 1024:
            return True
        idx = bisect_left(ids, first)
        return idx < len(ids) and ids[idx] <= rowid(n-1)
    except IndexError:
        return False


def missing_pages(file, present, size, usable, root, ids=None):
    """Walk SQLite table b-trees. Read all schema keys or the requested post IDs."""
    missing = set()
    visited = set()

    def read(pg):
        if pg in visited or pg < 1:
            raise ValueError("Invalid SQLite page reference")
        visited.add(pg)
        if pg not in present:
            missing.add(pg)
            return None
        file.seek((pg-1)*size)
        return file.read(size)

    def visit(pg, keys):
        page = read(pg)
        if page is None:
            return
        hdr = 100 if pg == 1 else 0
        kind = page[hdr]
        n = number(page, hdr+3, 2)
        if kind == 5:  # Interior table page. Each key is a left child's maximum.
            for i in range(n):
                pos = number(page, hdr+12+2*i, 2)
                child = number(page, pos)
                if keys is None:
                    visit(child, None)
                else:
                    split = bisect_left(keys, varint(page, pos+4)[0]+1)
                    if split:
                        visit(child, keys[:split])
                        keys = keys[split:]
                    if not keys:
                        return
            visit(number(page, hdr+8), keys)
            return
        if kind != 13:
            raise ValueError("Expected an ordinary SQLite rowid table")
        for i in range(n):
            length, pos = varint(page, number(page, hdr+8+2*i, 2))
            key, start = varint(page, pos)
            if length <= usable-35 or (keys is not None and key not in keys):
                continue
            # SQLite stores a prefix in the table leaf and links overflow pages.
            minimum = (usable-12)*32//255 - 23
            local = minimum + (length-minimum) % (usable-4)
            if local > usable-35:
                local = minimum
            overflow = number(page, start+local)
            while overflow:
                block = read(overflow)
                if block is None:
                    break
                overflow = number(block, 0)
    visit(root, ids)
    return missing


@contextmanager
def stream(backup):
    if backup.suffix != ".zst":
        with backup.open("rb") as f:
            yield f
        return
    with subprocess.Popen(["zstd", "-dc", "--", str(backup)], stdout=subprocess.PIPE) as proc:
        with proc.stdout as f:
            yield f
        if proc.wait():
            raise ValueError("zstd decompression failed")


def extract(backup, checksum, ids, scratch):
    expected = checksum.read_text().split()[0].lower()
    present = set()
    missing = None
    root = None
    # Avoid repeated unbounded scans on malformed inputs or unusually long
    # backwards overflow chains. Most backups need just the initial pass.
    for attempt in range(4):
        digest = hashlib.sha256()
        with stream(backup) as src, scratch.open("r+b" if attempt else "w+b") as dst:
            header = src.read(100)
            if not header.startswith(b"SQLite format 3\x00"):
                raise ValueError("Invalid backup header")
            size = number(header, 16, 2)
            size = 65536 if size == 1 else size
            if not 512 <= size <= 65536 or size & (size-1):
                raise ValueError("Invalid SQLite page size")
            usable = size-header[20]
            block = header + src.read(1024**2-len(header))
            pg = 0
            while block:
                if len(block) % size:
                    raise ValueError("Partial SQLite page")
                digest.update(block)
                for offset in range(0, len(block), size):
                    pg += 1
                    if missing is not None:
                        if pg not in missing:
                            continue
                    elif pg != 1 and not candidate(block[offset:offset+size], ids):
                        continue
                    if (len(present)+1)*max(4096, size) > MAX_SCRATCH:
                        raise ValueError("Historical lookup scratch budget exceeded")
                    dst.seek((pg-1)*size)
                    dst.write(block[offset:offset+size])
                    present.add(pg)
                block = src.read(1024**2)
            if digest.hexdigest() != expected:
                raise ValueError("Backup SHA-256 mismatch")
            dst.truncate(pg*size)
            if missing and not missing <= present:
                raise ValueError("Incomplete backup")
            missing = missing_pages(dst, present, size, usable, 1)
            if missing:
                continue
            if root is None:
                with readonly(scratch, immutable=True) as c:
                    root, = c.execute("SELECT rootpage FROM sqlite_schema WHERE name='posts' "
                                      "AND type='table'").fetchone()
            missing = missing_pages(dst, present, size, usable, root, ids)
            if not missing:
                break
    else:
        raise ValueError("Backup needs too many additional passes")
    with readonly(scratch, immutable=True) as c:
        posts = {}
        for pid in ids:
            row = c.execute(f"SELECT {','.join(FIELDS)} FROM posts WHERE rowid=? AND id=?",
                            (pid, pid)).fetchone()
            if row is not None:
                posts[str(pid)] = dict(zip(FIELDS, row))
        return posts


def check(db, backup, checksum, output):
    if output.suffix != ".json" or output.resolve() in (
            db.resolve(), backup.resolve(), checksum.resolve()):
        raise ValueError("Use a separate JSON output file")
    ids = targets(db)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        posts = extract(backup, checksum, ids, Path(temp)/"lookup.db")
        with tempfile.NamedTemporaryFile(dir=temp, mode="w", delete=False) as file:
            json.dump({"version": 1, "posts": posts}, file)
        os.replace(file.name, output)
    print(f"Backup verified. Found {len(posts)} of {len(ids)} historical records, "
          f"{sum(bool(p['md5']) for p in posts.values())} with a file hash.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=os.getenv("DANBO_DB", "danbooru.db"))
    for name in ("backup", "checksum", "output"):
        parser.add_argument("--"+name, type=Path, required=True)
    check(**vars(parser.parse_args()))
