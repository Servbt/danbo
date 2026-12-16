"""Small offline regressions for crawler UPSERT and external-content FTS sync."""
import hashlib
import pathlib
import sqlite3
import tempfile
import unittest
import unittest.mock

import crawl


class UpsertFTSTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.db = sqlite3.connect(pathlib.Path(self.directory.name) / "posts.db",
                                  isolation_level=None)
        self.db.executescript(pathlib.Path(__file__).with_name("schema.sql").read_text())
        self.db.execute("PRAGMA recursive_triggers=OFF")
        self.assertEqual(self.db.execute("PRAGMA recursive_triggers").fetchone()[0], 0)

    def tearDown(self):
        self.db.close()
        self.directory.cleanup()

    def matches(self, term):
        return [row[0] for row in self.db.execute(
            "SELECT rowid FROM posts_fts WHERE posts_fts MATCH ? ORDER BY rowid", (term,))]

    def assert_fts_valid(self):
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        self.db.execute("INSERT INTO posts_fts(posts_fts, rank) VALUES('integrity-check', 1)")
        self.assertFalse(self.db.in_transaction)

    def test_changed_tags_and_flags_update_one_post_and_remove_stale_matches(self):
        original = {"id": 7, "tag_string": "old_tag common", "is_pending": False}
        self.assertEqual(crawl.upsert(self.db, [original]), 1)
        self.assertEqual(crawl.upsert(self.db, [original]), 1)
        self.assert_fts_valid()

        changed = {"id": 7, "tag_string": "new_tag common", "is_pending": True,
                   "is_deleted": True, "score": 9, "fav_count": 3}
        self.assertEqual(crawl.upsert(self.db, [changed]), 1)
        self.assertEqual(crawl.upsert(self.db, [changed]), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM posts").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM posts_fts_docsize").fetchone()[0], 1)
        self.assertEqual(self.matches("old_tag"), [])
        self.assertEqual(self.matches("new_tag"), [7])
        self.assertEqual(self.matches("common"), [7])
        self.assertEqual(self.db.execute(
            "SELECT pending,deleted,score,favs FROM posts WHERE id=7").fetchone(), (1, 1, 9, 3))
        self.assert_fts_valid()

        restored = {"id": 7, "tag_string": "restored_tag", "is_pending": False,
                    "is_deleted": False}
        crawl.upsert(self.db, [restored])
        self.assertEqual(self.matches("new_tag"), [])
        self.assertEqual(self.matches("restored_tag"), [7])
        self.assertEqual(self.db.execute(
            "SELECT pending,deleted FROM posts WHERE id=7").fetchone(), (0, 0))
        self.assert_fts_valid()

    def test_all_ingested_fields_are_updated_with_existing_normalization(self):
        crawl.upsert(self.db, [{"id": 11, "tag_string": "before"}])
        post = {"id": 11, "created_at": "2026-11-13T12:00:00Z", "md5": "abcd",
                "file_ext": "webm", "file_size": 123456, "image_width": 640,
                "image_height": 480, "rating": "s", "score": -2, "fav_count": 8,
                "is_pending": True, "is_deleted": False, "source": "x" * 600,
                "tag_string": "after"}
        crawl.upsert(self.db, [post])
        self.assertEqual(self.db.execute("SELECT * FROM posts WHERE id=11").fetchone(),
            (11, crawl.ts(post["created_at"]), "abcd", "webm", 123456, 640, 480,
             "s", -2, 8, 1, 0, "x" * 512, "after"))
        self.assertEqual(self.matches("before"), [])
        self.assertEqual(self.matches("after"), [11])
        self.assert_fts_valid()

    def test_batch_failure_rolls_back_post_and_fts_changes_and_releases_transaction(self):
        crawl.upsert(self.db, [{"id": 1, "tag_string": "original_tag"}])
        self.db.executescript("""
            CREATE TRIGGER reject_post_two BEFORE INSERT ON posts WHEN new.id=2
            BEGIN SELECT RAISE(ABORT, 'deliberate batch failure'); END;
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "deliberate batch failure"):
            crawl.upsert(self.db, [{"id": 1, "tag_string": "changed_tag"},
                                   {"id": 2, "tag_string": "rejected_tag"}])
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.db.execute("SELECT id,tags FROM posts").fetchall(),
                         [(1, "original_tag")])
        self.assertEqual(self.matches("original_tag"), [1])
        self.assertEqual(self.matches("changed_tag"), [])
        self.assertEqual(self.matches("rejected_tag"), [])
        self.assert_fts_valid()
        self.assertEqual(crawl.upsert(self.db, [{"id": 3, "tag_string": "next_tag"}]), 1)
        self.assert_fts_valid()

    def test_existing_caller_transaction_is_not_rolled_back_when_begin_fails(self):
        self.db.execute("BEGIN")
        self.db.execute("INSERT INTO posts(id,created_at,tags) VALUES(1,0,'caller_tag')")
        with self.assertRaisesRegex(sqlite3.OperationalError, "within a transaction"):
            crawl.upsert(self.db, [{"id": 2, "tag_string": "not_inserted"}])
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(self.db.execute("SELECT id FROM posts").fetchall(), [(1,)])
        self.db.rollback()
        self.assertEqual(self.db.execute("SELECT count(*) FROM posts").fetchone()[0], 0)
        self.assert_fts_valid()

    def test_empty_or_missing_ids_do_not_start_a_transaction(self):
        self.assertEqual(crawl.upsert(self.db, []), 0)
        self.assertEqual(crawl.upsert(self.db, [{}, {"id": 0}]), 0)
        self.assertFalse(self.db.in_transaction)
        self.assert_fts_valid()


class Md5RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.db = sqlite3.connect(pathlib.Path(self.directory.name) / "posts.db",
                                  isolation_level=None)
        self.db.executescript(pathlib.Path(__file__).with_name("schema.sql").read_text())

    def tearDown(self):
        self.db.close()
        self.directory.cleanup()

    payload = bytes.fromhex("47494638396101000100800000000000ffffff2c00000000010001000002024401003b")
    post = {"id": 5, "source": "https://i.pximg.net/test.gif", "file_size": len(payload), "file_ext": "gif"}

    def test_recover_source_md5_is_hash_of_matching_media(self):
        with unittest.mock.patch.object(crawl, "_download_source_bytes", return_value=self.payload):
            self.assertEqual(crawl.recover_source_md5(self.post), hashlib.md5(self.payload).hexdigest())

    def test_rejects_invalid_sources_before_network_io(self):
        with unittest.mock.patch("urllib.request.build_opener") as opener:
            for change in ({"md5": "abcd"}, {"source": "nil"}, {"source": "https://example.com/a.gif"},
                           {"source": "https://i.pximg.net@localhost/test.gif"},
                           {"source": "https://i.pximg.net.example.com/a.gif"},
                           {"source": "http://i.pximg.net/a.gif"}, {"source": "https://i.pximg.net/a.png"},
                           {"file_size": None}, {"file_size": 0}, {"file_size": crawl._MAX_SOURCE + 1}):
                self.assertIsNone(crawl.recover_source_md5(dict(self.post, **change)), change)
            opener.assert_not_called()

    def test_rejects_bad_http_responses_and_limits_reads(self):
        with unittest.mock.patch("urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.headers = {"Content-Type": "text/html"}
            self.assertIsNone(crawl.recover_source_md5(self.post))
            response.headers = {"Content-Type": "image/gif", "Content-Length": "9999"}
            self.assertIsNone(crawl.recover_source_md5(self.post))
            response.headers = {"Content-Type": "image/gif"}
            response.status = 206
            self.assertIsNone(crawl.recover_source_md5(self.post))
            response.read.assert_not_called()
            response.status = 200
            response.read.return_value = self.payload
            self.assertEqual(crawl.recover_source_md5(self.post), hashlib.md5(self.payload).hexdigest())
            response.read.assert_called_once_with(len(self.payload) + 1)
            self.assertIsNone(opener.call_args.args[0].redirect_request())

    def test_rejects_html_truncated_wrong_format_and_error(self):
        for data in (b"<html>".ljust(len(self.payload)), self.payload[:-1], self.payload + b"x",
                     b"\xff\xd8\xff\xda".ljust(len(self.payload) - 2) + b"\xff\xd9"):
            with unittest.mock.patch.object(crawl, "_download_source_bytes", return_value=data):
                self.assertIsNone(crawl.recover_source_md5(self.post))
        with unittest.mock.patch.object(crawl, "_download_source_bytes", side_effect=OSError):
            self.assertIsNone(crawl.recover_source_md5(self.post))

    def test_recover_batch_returns_only_fixed_ids(self):
        bad = {"id": 6, "md5": None, "source": "nil"}
        with unittest.mock.patch.object(crawl, "_download_source_bytes", return_value=self.payload):
            recovered = crawl.recover_batch([self.post, bad])
        self.assertEqual(set(recovered), {5})

    def test_upsert_writes_recovered_md5_before_commit(self):
        post = {"id": 99, "tag_string": "x", "source": "https://i.pximg.net/a.jpg"}
        with unittest.mock.patch.object(crawl, "recover_source_md5",
                                        return_value="deadbeef0000000000000000000000ff"):
            crawl.upsert(self.db, [post])
        self.assertEqual(self.db.execute("SELECT md5 FROM posts WHERE id=99").fetchone()[0],
                         "deadbeef0000000000000000000000ff")


if __name__ == "__main__":
    unittest.main()
