"""Recovery regression tests. No live files, hosts, or application credentials."""
import hashlib
import json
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
import mediacache as mc
import recovery as rec


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.root = home / "favorite-media"
        db = home / "test.db"
        self.stub(patch.multiple(fs, ROOT=self.root, INDEX=self.root/"archive.db", DB=db))
        self.stub(patch.multiple(mc, DB=str(db), MEDIA=str(home/"media")))
        self.stub(patch.multiple(app, DB=str(db), TOKEN="fixture"))
        self.probe = self.stub(patch.object(fs, "validate_remote", return_value=(320, 200)))
        self.stub(patch.object(fs, "get", side_effect=AssertionError("No remote sources")))
        self.c = sqlite3.connect(db, isolation_level=None)
        self.addCleanup(self.c.close)
        for name in ("schema", "favorites", "remote_favs", "cache", "follows"):
            self.c.executescript(Path(__file__).with_name(name+".sql").read_text(encoding="utf8"))
        self.data = b"offline media fixture"
        self.md5 = hashlib.md5(self.data).hexdigest()
        self.sha = hashlib.sha256(self.data).hexdigest()
        self.c.execute("INSERT INTO posts(id,created_at,ext,size,w,h,tags) "
                       "VALUES(1,1,'jpg',?,320,200,'red green blue')", (len(self.data),))
        self.c.execute("INSERT INTO favorites VALUES(1,1)")
        self.c.execute("INSERT INTO remote_favorites VALUES('r342','rule34',2,?)",
                       (json.dumps({"tags":["yellow","red","green"]}),))
        self.archive = fs.initialize()
        self.addCleanup(self.archive.close)
        self.items = fs.refresh(self.archive)
        self.archive.execute("UPDATE archive SET state='unavailable'")
        self.path = self.root / "42" / "r342.jpeg"
        self.path.parent.mkdir()
        self.path.write_bytes(self.data)
        self.archive.execute("UPDATE archive SET state='saved',filename=?,size=?,sha256=? "
                             "WHERE uid='r342'", ("42/r342.jpeg",len(self.data),self.sha))

    def stub(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def payload(self):
        row = self.c.execute("SELECT "+app.S.COLS+" FROM posts p WHERE p.id=1").fetchone()
        return app.post_payload(self.c, row, {1}, follows=set())

    def history(self, **details):
        (self.root/"history.json").write_text(json.dumps({"version":1,"posts":{"1":details}}))

    def test_metadata_and_common_tags_never_authorize_substitution(self):
        self.history(size=len(self.data),ext="jpeg",w=320,h=200,source="old")
        report = rec.describe(self.c, 1)
        self.assertEqual(report["history"], "metadata")
        self.assertEqual(report["state"], "possible_match")
        self.assertEqual(report["matches"], [dict(uid="r342", source="Rule34", common_tags=2, exact=False)])
        rec.reconcile(self.archive,self.items,{})
        self.assertFalse(fs.local("1","original"))
        self.assertFalse(self.payload()["original"])
        self.assertFalse(self.payload()["restored"])

    def test_exact_history_match_links_without_overwriting(self):
        self.history(md5=self.md5,ext="jpeg",w=320,h=200)
        self.assertTrue(rec.describe(self.c, 1)["matches"][0]["exact"])
        rec.reconcile(self.archive,self.items,{"1"})
        self.assertFalse(fs.local("1","original"))
        rec.reconcile(self.archive,self.items,{})
        self.assertEqual(fs.local("1","original")[0],self.path)
        self.assertEqual(self.payload()["original"], "saved")
        self.assertTrue(self.payload()["restored"])
        self.assertEqual(rec.describe(self.c,1)["state"], "restored")
        self.assertEqual(rec.review(self.c),[])
        self.assertIsNone(self.c.execute("SELECT md5 FROM posts WHERE id=1").fetchone()[0])
        self.assertEqual(self.path.read_bytes(),self.data)

    def test_incompatible_history_no_auto_link(self):
        self.c.execute("UPDATE posts SET md5=?", (self.md5,))
        self.history(md5=self.md5,w=123)
        self.assertEqual(rec.describe(self.c,1)["history"],"conflict")
        rec.reconcile(self.archive,self.items,{})
        self.assertIsNone(fs.local("1","original"))

    def test_wrong_dimensions_wrong_hash_and_tampered_file(self):
        self.probe.return_value=(200,320)
        self.assertFalse(rec.describe(self.c,1)["matches"])
        rec._inspect.cache_clear()
        self.probe.return_value=(320,200)
        self.c.execute("UPDATE posts SET md5=?", ("f"*32,))
        self.assertFalse(rec.describe(self.c,1)["matches"])
        self.c.execute("UPDATE posts SET md5=?", (self.md5,))
        self.path.write_bytes(b"!"*len(self.data))
        rec.reconcile(self.archive,self.items,{})
        self.assertIsNone(fs.local("1","original"))
        self.assertFalse(rec.describe(self.c,1)["matches"])

    def test_legacy_marker_and_404_are_not_evidence(self):
        self.c.execute("INSERT INTO meta VALUES('md5_restored:1','1')")
        self.c.execute("UPDATE posts SET md5=?", ("a"*32,))
        self.archive.execute("UPDATE archive SET reason='HTTP 404' WHERE uid='1'")
        self.assertFalse(self.payload()["restored"])
        self.assertTrue(self.payload()["recovery_candidate"])
        self.assertEqual(rec.describe(self.c,1)["state"], "not_found")

    def test_verification_requires_cached_original_not_thumbnail(self):
        self.c.execute("INSERT INTO meta VALUES('md5_restored:1','1')")
        self.c.execute("UPDATE posts SET md5=?", (self.md5,))
        mc.store(1,"thumb",self.md5,"jpg",self.data,"image/jpeg")
        self.assertFalse(self.payload()["restored"])
        mc.store(1,"original",self.md5,"jpg",self.data,"image/jpeg")
        self.assertTrue(self.payload()["restored"])
        self.assertEqual(rec.describe(self.c,1)["state"], "restored")
        Path(mc.local_path(1,"original")).unlink()
        self.assertFalse(self.payload()["restored"])

    def test_diagnostics_and_error_status(self):
        self.path.unlink()
        self.assertEqual(rec.describe(self.c,1)["state"],"missing_source")
        self.c.execute("UPDATE posts SET source='https://example.invalid/post/1'")
        self.assertEqual(rec.describe(self.c,1)["state"],"missing_file")
        self.archive.execute("UPDATE archive SET state='retry' WHERE uid='1'")
        self.assertEqual(rec.describe(self.c,1)["state"],"download_failed")

    def test_authenticated_routes(self):
        server = app.ThreadingHTTPServer(("127.0.0.1",0),app.H)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        url="http://127.0.0.1:"+str(server.server_port)+"/api/recovery"
        for query, code in [("?id=1",401),("/favorites",401),("?id=0&k=fixture",400),
                            ("?id=99&k=fixture",404),("?id=../../file&k=fixture",400)]:
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(url+query)
            self.assertEqual(err.exception.code,code)
        for query in ("?id=1&k=fixture","/favorites?k=fixture"):
            with urllib.request.urlopen(url+query) as r:
                self.assertEqual(r.headers["Cache-Control"],"no-store")
                body=r.read().decode()
                self.assertNotIn(self.sha,body)
                self.assertNotIn("r342.jpeg",body)
                result=json.loads(body)
                if "posts" in result:
                    result=result["posts"][0]
                self.assertEqual(result["match_count"],1)
