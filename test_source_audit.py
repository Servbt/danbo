import io
import sqlite3
import tempfile
import unittest
import urllib.error
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import crawl
import source_audit as audit


class AuditTest(unittest.TestCase):
    def test_bounded_probe(self):
        url = "https://i.pximg.net/file.jpg"
        for content, expected, preview in [(b"\xff\xd8\xff","available",False),
                                           (b"<html>", "unresolved",False),
                                           (b"\xff\xd8\xff","preview_only",True)]:
            response = io.BytesIO(content+b"x"*4096)
            response.status = 200
            response.headers = {"Content-Type":"image/jpeg"}
            with patch.object(audit.Paced,"open",return_value=response) as op, \
                 patch.object(response,"read",wraps=response.read) as read:
                self.assertEqual(audit.probe(url,preview),(expected,200))
                self.assertEqual(op.call_args.args[0].get_header("Range"),"bytes=0-63")
                read.assert_called_once_with(64)
        for code, status in [(404,"missing"),(403,"blocked"),(429,"temporary"),(503,"temporary")]:
            with patch.object(audit.Paced,"open",side_effect=urllib.error.HTTPError(url,code,"",{},None)):
                self.assertEqual(audit.probe(url,False),(status,code))
        self.assertEqual(audit.probe("https://example.org/image.jpg",False),("unresolved",None))

    def test_resume_and_retry_without_changing_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            path = home/"catalog.db"
            with closing(sqlite3.connect(path)) as db:
                db.executescript("""
                    CREATE TABLE posts(id INTEGER PRIMARY KEY,source,ext,w,h,size,md5);
                    CREATE TABLE media_cache(post_id,kind,path);
                    INSERT INTO posts VALUES(1,'https://i.pximg.net/file.jpg','jpg',1,1,123,NULL),
                    (2,'https://example.org/2.jpg','jpg',1,1,123,NULL),
                    (3,'https://i.pximg.net/3.jpg','jpg',1,1,123,'known');
                """)
            before = path.read_bytes()
            with patch.object(audit,"STATE",home),patch.object(crawl,"source_opener"), \
                 patch.object(audit,"check",side_effect=[("temporary",503),("available",206)]) as check, \
                 patch.object(audit.time,"sleep"),patch.object(audit.time,"time",side_effect=iter(range(0,100000000,1000))):
                audit.run(path)
                audit.run(path)
                self.assertEqual(check.call_count,2)
                with closing(audit.state()) as db:
                    self.assertEqual(db.execute("SELECT id,status,attempts FROM results").fetchall(),
                                     [(1,"available",2)])
            self.assertEqual(path.read_bytes(),before)
            self.assertFalse((home/"media").exists())

    def test_fantia_mislabeled_jpeg_is_only_a_preview(self):
        url = "https://c.fantia.jp/uploads/post/file/123/ogp.png"
        for link,expected in [(url,"preview_only"),("https://i.pximg.net/file.png","unresolved")]:
            r = io.BytesIO(b"\xff\xd8\xff"+b"x"*80)
            r.status = 206
            r.headers = {"Content-Type":"image/png","Content-Range":"bytes 0-63/35000"}
            with patch.object(audit.Paced,"open",return_value=r):
                self.assertEqual(audit.probe(link,True),(expected,206))

    def test_unindexed_x_album_uses_unique_length_and_shares_probes(self):
        urls = ["https://pbs.twimg.com/media/%d.jpg"%i for i in range(3)]
        files = [(url,"",100,100) for url in urls]
        def response(n):
            r = io.BytesIO(b"\xff\xd8\xff"+b"x"*61)
            r.status = 206
            r.headers = {"Content-Type":"image/jpeg","Content-Range":f"bytes 0-63/{n}"}
            return r
        with patch.object(crawl,"_x_attachments",return_value=files), patch.object(audit,"_albums",{}), \
             patch.object(audit.Paced,"open",side_effect=[response(300),response(400),response(300)]) as op:
            row = ("https://x.com/user/status/123","jpg",100,100)
            result = audit.check_with_route(row+(400,))
            self.assertEqual(result[0],"available")
            self.assertEqual(result[3],urls[1]+"?name=orig")
            self.assertEqual(result[4],urls[1]+"?name=small")
            self.assertEqual(audit.check_with_route(row+(300,))[0],"unresolved")
            self.assertEqual(audit.check_with_route(row+(500,))[0],"unresolved")
            self.assertEqual(op.call_count,3)
