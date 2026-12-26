#!/usr/bin/env python3
"""Tests for lazy md5 recovery (search.recover_md5_lazy).

Covers: recovers once and persists, does not re-fetch a recovered post, caches
failures so a dead source is not retried every request, never raises, and does
not overwrite an md5 that is already present.
"""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import crawl
import search


class LazyMd5Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "test.db"
        self.con = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(self.con.close)
        self.con.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf8"))
        retry = patch.object(search, "_MD5_RETRY", {})
        retry.start()
        self.addCleanup(retry.stop)
        self.calls = []

    def _post(self, pid, md5=None, source="https://i.pximg.net/x.jpg"):
        self.con.execute(
            "INSERT INTO posts (id,created_at,md5,ext,size,w,h,rating,score,"
            "favs,pending,deleted,source,tags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, 0, md5, "jpg", 1, 1, 1, "s", 1, 0, 0, 0, source, "a"))

    def _fake_recover(self, value):
        def f(post):
            self.calls.append(post.get("id"))
            return (value, b"fixture") if value else None
        mock = patch.object(crawl, "recover_source_media", side_effect=f)
        mock.start()
        self.addCleanup(mock.stop)

    def test_recovers_and_persists(self):
        self._post(1)
        self._fake_recover("abc123")
        got = search.recover_md5_lazy(self.con, 1, "https://i.pximg.net/x.jpg")
        self.assertEqual(got, "abc123")
        row = self.con.execute("SELECT md5 FROM posts WHERE id=1").fetchone()
        self.assertEqual(row[0], "abc123")

    def test_second_call_does_not_refetch(self):
        self._post(2)
        self._fake_recover("def456")
        search.recover_md5_lazy(self.con, 2, "https://i.pximg.net/x.jpg")
        search.recover_md5_lazy(self.con, 2, "https://i.pximg.net/x.jpg")
        md5 = self.con.execute("SELECT md5 FROM posts WHERE id=2").fetchone()[0]
        self.assertEqual(md5, "def456")
        self.assertEqual(len(self.calls), 1)

    def test_failure_is_cached(self):
        self._post(3)
        self._fake_recover(None)
        self.assertIsNone(
            search.recover_md5_lazy(self.con, 3, "https://i.pximg.net/x.jpg"))
        # within the TTL a second call must not hit the network again
        self.assertIsNone(
            search.recover_md5_lazy(self.con, 3, "https://i.pximg.net/x.jpg"))
        self.assertEqual(len(self.calls), 1, "dead source retried too eagerly")

    def test_failure_retried_after_ttl(self):
        self._post(4)
        self._fake_recover(None)
        t0 = 1000.0
        search.recover_md5_lazy(self.con, 4, "https://i.pximg.net/x.jpg", now=t0)
        search.recover_md5_lazy(self.con, 4, "https://i.pximg.net/x.jpg",
                                now=t0 + search._MD5_RETRY_TTL + 1)
        self.assertEqual(len(self.calls), 2, "should retry after the TTL")

    def test_never_raises_on_exception(self):
        self._post(5)
        with patch.object(crawl, "recover_source_media", side_effect=RuntimeError("network down")):
            self.assertIsNone(search.recover_md5_lazy(self.con, 5, "https://i.pximg.net/x.jpg"))

    def test_real_recovery_rejects_html_and_preserves_blank_hash(self):
        self._post(11)
        data = b"<html>not a media response</html>"
        self.con.execute("UPDATE posts SET size=? WHERE id=11", (len(data),))
        with patch.object(crawl, "_download_source_bytes", return_value=data) as fetch:
            self.assertIsNone(search.recover_md5_lazy(self.con, 11, "https://i.pximg.net/x.jpg"))
            fetch.assert_called_once()
        self.assertIsNone(self.con.execute("SELECT md5 FROM posts WHERE id=11").fetchone()[0])
        self.assertFalse(search.is_md5_restored(self.con, 11))

    def test_metadata_change_during_download_rejects_candidate(self):
        self._post(12)
        def changed(post):
            self.con.execute("UPDATE posts SET md5='authoritative' WHERE id=12")
            return "b" * 32, b"fixture"
        with patch.object(crawl, "recover_source_media", side_effect=changed):
            self.assertIsNone(search.recover_md5_lazy(self.con, 12, "https://i.pximg.net/x.jpg"))
        self.assertFalse(search.is_md5_restored(self.con, 12))
        self.assertEqual(self.con.execute("SELECT md5 FROM posts WHERE id=12").fetchone()[0], "authoritative")

    def test_failed_marker_insert_rolls_back_candidate(self):
        self._post(13)
        self._fake_recover("a" * 32)
        self.con.execute("DROP TABLE meta")
        self.assertIsNone(search.recover_md5_lazy(self.con, 13, "https://i.pximg.net/x.jpg"))
        self.assertIsNone(self.con.execute("SELECT md5 FROM posts WHERE id=13").fetchone()[0])
        self.assertFalse(self.con.in_transaction)

    def test_does_not_overwrite_existing_md5(self):
        self._post(6, md5="keepme")
        self._fake_recover("newmd5")
        # callers only reach here when urls() returned nothing, but the guard
        # must still refuse to clobber a real md5
        search.recover_md5_lazy(self.con, 6, "https://i.pximg.net/x.jpg")
        md5 = self.con.execute("SELECT md5 FROM posts WHERE id=6").fetchone()[0]
        self.assertEqual(md5, "keepme")
        self.assertFalse(search.is_md5_restored(self.con, 6))

    def test_urls_built_after_recovery(self):
        self._post(7)
        self._fake_recover("0123456789abcdef0123456789abcdef")
        md5 = search.recover_md5_lazy(self.con, 7, "https://i.pximg.net/x.jpg")
        ur = search.urls(md5, "jpg", 1, 1)
        self.assertIn("01/23/0123456789abcdef0123456789abcdef.jpg", ur["original"])
        self.assertTrue(ur["thumb360"].startswith("https://cdn.donmai.us/"))

    def test_recovery_records_candidate_marker(self):
        self._post(8)
        self.assertFalse(search.is_md5_restored(self.con, 8))
        self._fake_recover("aaaa1122")
        search.recover_md5_lazy(self.con, 8, "https://i.pximg.net/x.jpg")
        self.assertTrue(search.is_md5_restored(self.con, 8))

    def test_restored_mark_survives_a_later_process(self):
        self._post(9)
        self._fake_recover("bbbb3344")
        search.recover_md5_lazy(self.con, 9, "https://i.pximg.net/x.jpg")
        other = sqlite3.connect(self.db)
        self.addCleanup(other.close)
        self.assertTrue(search.is_md5_restored(other, 9))

    def test_never_restored_post_is_not_marked(self):
        self._post(10, md5="already")
        self.assertFalse(search.is_md5_restored(self.con, 10))


if __name__ == "__main__":
    unittest.main(verbosity=2)
