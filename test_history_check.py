"""Offline tests with independent SQLite fixtures and no network."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import history_check as hc


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        self.db = folder / "live.db"
        self.backup = folder / "backup.db"
        self.checksum = folder / "backup.db.sha256"
        archive = folder / "favorite-media"
        archive.mkdir()
        self.output = archive / "history.json"
        with closing(sqlite3.connect(self.db)) as c:
            c.executescript("""
                CREATE TABLE favorites(post_id INTEGER PRIMARY KEY);
                CREATE TABLE posts(id INTEGER PRIMARY KEY,md5 TEXT);
                INSERT INTO favorites VALUES (8),(12345),(12346),(18888),(99999);
                INSERT INTO posts VALUES (8,'existing'), (12345,NULL),(12346,'wrong'),(18888,'');
            """)
        with closing(sqlite3.connect(archive/"archive.db")) as c:
            c.executescript("""
                CREATE TABLE archive(uid TEXT, state TEXT);
                INSERT INTO archive VALUES ('8','saved'),('12345','saved'),('12346','unavailable');
            """)
        with closing(sqlite3.connect(self.backup)) as c, c:
            c.executescript("""
                PRAGMA page_size=1024;
                CREATE TABLE posts(id INTEGER PRIMARY KEY,md5 TEXT,ext TEXT,size INT,
                                   w INT,h INT,source TEXT,tags TEXT);
                CREATE INDEX idx_posts_w ON posts(w);
            """)
            c.executemany("INSERT INTO posts VALUES(?,?,?,1234,400,350,?,?)",
                          ((pid, f"{pid:032x}", "jpg", "x"*1500 if pid == 12345 else None,
                            "tag "*40) for pid in range(8, 20000)))
        digest = hashlib.sha256(self.backup.read_bytes()).hexdigest()
        self.checksum.write_text(digest+"  backup.db\n")

    def run_check(self):
        hc.check(self.db, self.backup, self.checksum, self.output)

    def test_only_missing_and_unarchived_favorites_are_selected(self):
        self.run_check()
        result = json.loads(self.output.read_text())
        self.assertEqual(result["version"], 1)
        posts = result["posts"]
        self.assertEqual(set(posts), {"12345", "12346", "18888"})
        self.assertEqual(posts["12345"]["source"], "x"*1500)
        self.assertIsNone(posts["18888"]["source"])
        self.assertEqual(posts["12346"]["md5"], f"{12346:032x}")
        self.assertNotIn("tags", posts["12346"])

    def test_wrong_checksum_preserves_output(self):
        self.output.write_text("old")
        self.checksum.write_text("0"*64)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.run_check()
        self.assertEqual(self.output.read_text(), "old")

    def test_budget_exceeded_leaves_no_output(self):
        with patch.object(hc, "MAX_SCRATCH", 1024):
            with self.assertRaisesRegex(ValueError, "budget"):
                self.run_check()
        self.assertFalse(self.output.exists())
