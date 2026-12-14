"""Temporary cache tests use a private DB, archive and byte-sized budget."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import favorite_store as fs
import mediacache as mc


class CacheLimitTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.db = base / "test.db"
        self.media = base / "media"
        archive = base / "favorite-media"
        for override in [patch.multiple(mc, DB=str(self.db), MEDIA=str(self.media), CACHE_CAP=8),
                         patch.multiple(fs, DB=self.db, ROOT=archive, INDEX=archive / "archive.db")]:
            override.start()
            self.addCleanup(override.stop)
        mc.init()
        with closing(sqlite3.connect(self.db)) as c:
            c.executescript(Path(__file__).with_name("favorites.sql").read_text(encoding="utf8"))

    def put(self, i, kind="original", data=b"test"):
        return mc.store(i, kind, f"{i:032x}", "mp4", data, "video/mp4")

    def test_fifo_counts_converted_video(self):
        self.put(1)
        self.put(2, "ugoira")
        self.assertEqual(mc.evict(0, dry_run=True)["bytes"], 8)
        self.assertTrue(mc.local_path(1, "original"))
        self.assertFalse(self.put(4, data=b"012345678"))
        self.put(3)
        self.assertIsNone(mc.local_path(1, "original"))
        self.assertTrue(mc.local_path(2, "ugoira"))
        self.assertEqual(mc.cache_stats()["bytes"], 8)

    def test_concurrent_admission_and_duplicate_requests(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.put, [1, 1, 2, 3, 4, 5, 6, 6]))
        self.assertEqual(mc.cache_stats()["bytes"], 8)
        self.assertEqual(sum(p.stat().st_size for p in self.media.rglob("*") if p.is_file()), 8)

    def test_preserve_only_copies_until_archive_ready(self):
        self.put(1)
        self.put(2)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO favorites VALUES(1,1)")
            c.execute("INSERT INTO preserved_favorites VALUES(2,1,'{}','original',1)")
        self.assertFalse(self.put(3))
        with closing(fs.initialize()) as c:
            c.execute("INSERT INTO archive(uid,state,filename,size) VALUES('1','saved','1.mp4',4)")
        self.assertFalse(self.put(3))
        original = fs.ROOT / "1.mp4"
        original.write_bytes(b"keep")
        self.assertTrue(self.put(3))
        self.assertEqual(original.read_bytes(), b"keep")
        self.assertIsNone(mc.local_path(1, "original"))
        self.assertTrue(mc.local_path(2, "original"))

    def test_invalid_path_cannot_touch_archive(self):
        fs.ROOT.mkdir()
        original = fs.ROOT / "1.mp4"
        original.write_bytes(b"keep")
        self.put(1)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE media_cache SET path='../favorite-media/1.mp4'")
        self.assertIsNone(mc.local_path(1, "original"))
        self.assertIn("error", mc.evict(0))
        self.assertEqual(original.read_bytes(), b"keep")
