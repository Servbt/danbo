#!/usr/bin/env python3
"""Tests for lazy md5 recovery (search.recover_md5_lazy).

Covers: recovers once and persists, does not re-fetch a recovered post, caches
failures so a dead source is not retried every request, never raises, and does
not overwrite an md5 that is already present.
"""
import importlib
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, "/srv/hermes-workspace/danbo")


def fresh_db():
    d = tempfile.mkdtemp()
    p = os.path.join(d, "t.db")
    c = sqlite3.connect(p)
    c.executescript(open("/srv/hermes-workspace/danbo/schema.sql").read())
    c.commit()
    c.close()
    return p


class LazyMd5Tests(unittest.TestCase):
    def setUp(self):
        self.db = fresh_db()
        self.con = sqlite3.connect(self.db, timeout=30, isolation_level=None)
        self.con.execute("PRAGMA busy_timeout=20000")
        if "search" in sys.modules:
            del sys.modules["search"]
        self.S = importlib.import_module("search")
        self.S._MD5_RETRY.clear()
        self.calls = []

    def tearDown(self):
        self.con.close()

    def _post(self, pid, md5=None, source="https://i.pximg.net/x.jpg"):
        self.con.execute(
            "INSERT INTO posts (id,created_at,md5,ext,size,w,h,rating,score,"
            "favs,pending,deleted,source,tags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, 0, md5, "jpg", 1, 1, 1, "s", 1, 0, 0, 0, source, "a"))

    def _fake_recover(self, value):
        def f(post):
            self.calls.append(post.get("id"))
            return value
        import crawl
        crawl.recover_source_md5 = f

    def test_recovers_and_persists(self):
        self._post(1)
        self._fake_recover("abc123")
        got = self.S.recover_md5_lazy(self.con, 1, "https://i.pximg.net/x.jpg")
        self.assertEqual(got, "abc123")
        row = self.con.execute("SELECT md5 FROM posts WHERE id=1").fetchone()
        self.assertEqual(row[0], "abc123")

    def test_second_call_does_not_refetch(self):
        self._post(2)
        self._fake_recover("def456")
        self.S.recover_md5_lazy(self.con, 2, "https://i.pximg.net/x.jpg")
        # the post now has an md5, so callers build urls() and never call again
        md5 = self.con.execute("SELECT md5 FROM posts WHERE id=2").fetchone()[0]
        self.assertEqual(md5, "def456")
        self.assertEqual(len(self.calls), 1)

    def test_failure_is_cached(self):
        self._post(3)
        self._fake_recover(None)
        self.assertIsNone(
            self.S.recover_md5_lazy(self.con, 3, "https://i.pximg.net/x.jpg"))
        # within the TTL a second call must not hit the network again
        self.assertIsNone(
            self.S.recover_md5_lazy(self.con, 3, "https://i.pximg.net/x.jpg"))
        self.assertEqual(len(self.calls), 1, "dead source retried too eagerly")

    def test_failure_retried_after_ttl(self):
        self._post(4)
        self._fake_recover(None)
        t0 = 1000.0
        self.S.recover_md5_lazy(self.con, 4, "https://x/y.jpg", now=t0)
        self.S.recover_md5_lazy(self.con, 4, "https://x/y.jpg",
                                now=t0 + self.S._MD5_RETRY_TTL + 1)
        self.assertEqual(len(self.calls), 2, "should retry after the TTL")

    def test_never_raises_on_exception(self):
        self._post(5)
        import crawl
        def boom(post):
            raise RuntimeError("network down")
        crawl.recover_source_md5 = boom
        self.assertIsNone(
            self.S.recover_md5_lazy(self.con, 5, "https://i.pximg.net/x.jpg"))

    def test_does_not_overwrite_existing_md5(self):
        self._post(6, md5="keepme")
        self._fake_recover("newmd5")
        # callers only reach here when urls() returned nothing, but the guard
        # must still refuse to clobber a real md5
        self.S.recover_md5_lazy(self.con, 6, "https://i.pximg.net/x.jpg")
        md5 = self.con.execute("SELECT md5 FROM posts WHERE id=6").fetchone()[0]
        self.assertEqual(md5, "keepme")

    def test_urls_built_after_recovery(self):
        self._post(7)
        self._fake_recover("0123456789abcdef0123456789abcdef")
        md5 = self.S.recover_md5_lazy(self.con, 7, "https://i.pximg.net/x.jpg")
        ur = self.S.urls(md5, "jpg", 1, 1)
        self.assertIn("01/23/0123456789abcdef0123456789abcdef.jpg", ur["original"])
        self.assertTrue(ur["thumb360"].startswith("https://cdn.donmai.us/"))

    def test_recovery_marks_the_post_restored(self):
        self._post(8)
        self.assertFalse(self.S.is_md5_restored(self.con, 8))
        self._fake_recover("aaaa1122")
        self.S.recover_md5_lazy(self.con, 8, "https://i.pximg.net/x.jpg")
        self.assertTrue(self.S.is_md5_restored(self.con, 8))

    def test_restored_mark_survives_a_later_process(self):
        self._post(9)
        self._fake_recover("bbbb3344")
        self.S.recover_md5_lazy(self.con, 9, "https://i.pximg.net/x.jpg")
        # a fresh module (as after a restart) must still report the badge
        del sys.modules["search"]
        S2 = importlib.import_module("search")
        self.assertTrue(S2.is_md5_restored(self.con, 9))

    def test_never_restored_post_is_not_marked(self):
        self._post(10, md5="already")
        self.assertFalse(self.S.is_md5_restored(self.con, 10))


if __name__ == "__main__":
    unittest.main(verbosity=2)
