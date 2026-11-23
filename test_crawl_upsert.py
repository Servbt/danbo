"""Small offline regressions for crawler UPSERT and external-content FTS sync."""
import pathlib
import sqlite3
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
