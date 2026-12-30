"""Finding a cover for a followed tag must stay a short read, whatever the tag."""
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import app

HERE = Path(__file__).parent
POSTS = 20000
PER_POST = ("SELECT md5, ext, w, h FROM posts p WHERE EXISTS(SELECT 1 FROM posts_fts f "
            "WHERE f.rowid=p.id AND posts_fts MATCH ?) ORDER BY p.id DESC LIMIT 1")


class FollowCoverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.db = str(Path(cls.folder.name) / "danbooru.db")
        with closing(sqlite3.connect(cls.db)) as c, c:
            c.execute("PRAGMA journal_mode=WAL")
            for name in ("schema.sql", "favorites.sql", "follows.sql"):
                c.executescript((HERE / name).read_text(encoding="utf-8"))
            c.executemany(
                "INSERT INTO posts(id,created_at,md5,ext,size,w,h,rating,score,favs,source,tags) "
                "VALUES(?,?,?,'jpg',1,800,600,'g',1,1,'',?)",
                ((i, i, f"{i:032x}", "1girl" + (" old_artist" if i in (7, 90) else "")
                  + (" fate/stay_night" if i % 50 == 0 else "") + (" artist_(name)" if i == 500 else "")
                  + (" don't" if i == 600 else "")) for i in range(1, POSTS+1)))

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_same_picture_as_asking_every_post(self):
        with closing(sqlite3.connect(self.db)) as c:
            for name in ("1girl", "old_artist", "fate/stay_night", "artist_(name)", "don't", "nobody"):
                self.assertEqual(app.newest_with_tag(c, name), c.execute(PER_POST, (f'"{name}"',)).fetchone(), name)
            self.assertEqual(app.newest_with_tag(c, "old_artist")[0], f"{90:032x}")

    def test_a_tag_nobody_has_does_not_walk_the_archive(self):
        with closing(sqlite3.connect(self.db)) as c:
            def steps(run):
                n = [0]
                c.set_progress_handler(lambda: n.__setitem__(0, n[0]+1), 100)
                run()
                c.set_progress_handler(None, 0)
                return n[0]
            for name in ("nobody", "old_artist", "1girl"):
                self.assertLess(steps(lambda: app.newest_with_tag(c, name)), 5, name)
            self.assertGreater(steps(lambda: c.execute(PER_POST, ('"nobody"',)).fetchone()), 500)

    def test_the_worker_saves_covers(self):
        class Stop(BaseException):
            pass

        def out_of_work(_):
            raise Stop
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO favorites VALUES(500, 1)")
        with patch.object(app, "DB", self.db), patch.object(app.COVER_WAKE, "wait", out_of_work):
            app.close_db()
            app._cover_table()
            app.COVER_QUEUE.update({"nobody", "old_artist", "artist_(name)"})
            with self.assertRaises(Stop):
                app._cover_worker()
            app.close_db()
        with closing(sqlite3.connect(self.db)) as c:
            saved = dict(c.execute("SELECT name,thumb FROM follow_cover"))
        self.assertEqual(saved["nobody"], "")
        self.assertIn(f"{90:032x}", saved["old_artist"])
        self.assertIn(f"{500:032x}", saved["artist_(name)"])


if __name__ == "__main__":
    unittest.main()
