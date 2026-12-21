"""Offline preservation checks. No external media or production files."""
from concurrent.futures import Future
from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

import app
import favorite_store as fs


class Content(io.BytesIO):
    status = 200

    def __init__(self, data):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}


class FavoritesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.db = home/"test.db"
        self.root = home/"favorite-media"
        self.patch(patch.multiple(fs, ROOT=self.root, INDEX=self.root/"archive.db",
                                  DB=self.db, MIN_FREE=0))
        self.patch(patch.multiple(app, DB=str(self.db), TOKEN="test"))
        self.patch(patch.object(fs, "room"))
        self.patch(patch.object(fs, "make_preview"))
        self.data = b"fixture-original-contents"
        self.md5 = hashlib.md5(self.data).hexdigest()
        self.url = f"https://api-cdn-mp4.rule34.xxx/images/1/{self.md5}.mp4"
        self.fetch = self.patch(patch.object(fs, "get", side_effect=lambda *a: Content(self.data)))
        with closing(sqlite3.connect(self.db)) as c:
            for schema in ["schema", "favorites", "remote_favs", "cache", "follows", "remote_history"]:
                c.executescript(Path(__file__).with_name(schema+".sql").read_text(encoding="utf8"))
            c.execute("INSERT INTO posts(id,created_at,md5,size,ext,tags) VALUES(1,1,?,?,'jpg','test')",
                      (self.md5, len(self.data)))
            c.execute("INSERT INTO favorites VALUES(1,2)")
            c.execute("INSERT INTO remote_favorites VALUES('r341','rule34',3,?)",
                      (json.dumps({"original": self.url}),))
            c.commit()
        self.c = fs.initialize()
        self.addCleanup(self.c.close)
        self.items = fs.refresh(self.c)
        (self.root/"heartbeat").touch()

    def patch(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def archive(self, uid):
        result = Future()
        result.set_result(fs.save(uid, self.items[uid]))
        fs.finish(self.c, uid, result)

    def test_offline_playback_and_ranges(self):
        for uid in ("1", "r341"):
            self.archive(uid)
        self.assertEqual(fs.statuses(["1","r341"]), {"1":"saved","r341":"saved"})
        self.assertNotEqual(fs.local("1","original")[0], fs.local("r341","original")[0])
        self.patch(patch.object(app.H, "_proxy", side_effect=AssertionError("unexpected network")))
        self.patch(patch.object(app.H, "log_message"))
        srv = app.ThreadingHTTPServer(("127.0.0.1",0),app.H)
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever,daemon=True).start()
        self.addCleanup(srv.shutdown)
        base = "http://127.0.0.1:"+str(srv.server_port)
        for uid in ("1","r341"):
            path = f"/img?id={uid}&c=original&u=deleted"
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(base+path)
            self.assertEqual(error.exception.code,401)
            with urllib.request.urlopen(base+path+"&k=test") as r:
                self.assertEqual(r.read(),self.data)
            req = urllib.request.Request(base+path+"&k=test",headers={"Range":"bytes=1-5"})
            with urllib.request.urlopen(req) as r:
                self.assertEqual(r.status,206)
                self.assertEqual(r.read(),self.data[1:6])
        with urllib.request.urlopen(base+"/api/favorite-status?ids=1,r341&k=test") as r:
            self.assertEqual(json.load(r), {"1":"saved","r341":"saved"})

    def test_reuse_even_across_mounts(self):
        p = self.db.parent/"media"/"original"/self.md5[:2]/self.md5[2:4]/(self.md5+".jpg")
        p.parent.mkdir(parents=True)
        p.write_bytes(self.data)
        with patch.object(os,"link",side_effect=OSError("cross-device")):
            self.archive("1")
        self.fetch.assert_not_called()
        p.unlink()
        self.assertEqual(fs.local("1","original")[0].read_bytes(),self.data)

    def test_reject_mismatched_file_and_retry(self):
        self.fetch.side_effect=lambda *a: Content(b"x"*len(self.data))
        with self.assertRaises(ValueError):
            self.archive("1")
        self.assertFalse(list(self.root.glob("*/*.part")))
        self.assertIsNone(fs.local("1","original"))
        f = Future()
        f.set_exception(ValueError("corrupt"))
        fs.finish(self.c,"1",f)
        self.assertEqual(fs.statuses(["1"])["1"],"retry")
        self.fetch.side_effect=lambda *a: Content(self.data)
        self.archive("1")
        self.assertEqual(fs.statuses(["1"])["1"],"saved")
        fs.local("1","original")[0].unlink()
        fs.refresh(self.c)
        self.assertEqual(fs.statuses(["1"])["1"],"queued")

    def test_unfavorite_purges_file(self):
        # UNFAVORITE-PURGE: an unfavourited post's file is deleted, so the
        # favourites archive only holds what is currently favourited.
        self.archive("1")
        saved = fs.local("1","original")[0]
        self.assertTrue(saved.is_file())
        with closing(sqlite3.connect(self.db)) as c:
            c.execute("DELETE FROM favorites")
            c.execute("DELETE FROM remote_favorites")
            c.commit()
        self.assertFalse(fs.refresh(self.c))
        self.assertFalse(saved.exists())
        self.assertIsNone(fs.local("1","original"))

    def test_no_untrusted_fetch(self):
        for url in ("http://localhost/private",self.url.replace(".xxx/",".xxx.example/"),
                    self.url.replace("/images/","/thumbnails/"),self.url+"?next=other"):
            with self.assertRaises(fs.Unavailable):
                fs.source("r341",(1,None,None,None,url))
        self.fetch.assert_not_called()

    def test_offline_and_paused_indicators(self):
        f = Future()
        f.set_exception(fs.NoRoom())
        fs.finish(self.c,"1",f)
        self.assertEqual(fs.statuses(["1"])["1"],"paused")
        (self.root/"heartbeat").unlink()
        self.assertEqual(fs.statuses(["1"])["1"],"offline")


if __name__ == "__main__":
    unittest.main()
