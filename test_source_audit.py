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
