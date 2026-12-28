"""Offline source recovery through the real HTTP handler and browsing cache."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import io
import json
from pathlib import Path
import shutil
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from unittest.mock import patch
import zipfile
import zlib

import app
import crawl
from crawl import _download_source_bytes as real_download
import favorite_store as fs
import mediacache as mc
import search


GIF = bytes.fromhex("47494638396101000100800000000000ffffff2c00000000010001000002024401003b")
DIGEST = hashlib.md5(GIF).hexdigest()
SOURCE = "https://i.pximg.net/archive.gif"
URLS = search.urls(DIGEST, "gif", 1, 1)


def public_response(body, mime="text/html"):
    response = io.BytesIO(body)
    response.status = 200
    response.headers = {"Content-Type": mime, "Content-Length": str(len(body))}
    return response


def fanbox_response(body, *, restricted=False, fee=0):
    post = dict(id="123", isRestricted=restricted, feeRequired=fee, body=body)
    return public_response(json.dumps({"body":{"post":post}}).encode(), "application/json")


class SourceMediaTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        db = home / "test.db"
        self.enterContext(patch.multiple(app, DB=str(db), TOKEN="test", AUDIT_DB=home/"audit.db"))
        self.enterContext(patch.multiple(mc, DB=str(db), MEDIA=str(home/"media")))
        self.enterContext(patch.multiple(fs, ROOT=home/"archive", INDEX=home/"archive.db", DB=db))
        self.enterContext(patch.object(search, "_MD5_RETRY", {}))
        self.enterContext(patch.object(crawl, "_page_cache", {}))
        self.con = sqlite3.connect(db, isolation_level=None)
        self.addCleanup(self.con.close)
        for schema in ["schema", "favorites", "cache", "follows"]:
            self.con.executescript(Path(schema+".sql").read_text(encoding="utf8"))
        self.con.execute("INSERT INTO posts(id,created_at,source,size,ext,w,h,tags) "
                         "VALUES(1,0,?,?,'gif',1,1,'fixture')", (SOURCE, len(GIF)))
        self.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.H)
        threading.Thread(target=self.server.serve_forever, args=(.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.cdn = self.enterContext(patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError(
            "fixture", 404, "gone", {}, None)))
        self.fetch = self.enterContext(patch.object(crawl, "_download_source_bytes", return_value=GIF))

    def get(self, route, **headers):
        client = http.client.HTTPConnection(*self.server.server_address, timeout=6)
        try:
            client.request("GET", route+"&k=test", headers=headers)
            r = client.getresponse()
            return r.status, r.headers, r.read()
        finally:
            client.close()

    def media(self, kind, **headers):
        return self.get("/img?" + urllib.parse.urlencode(
            dict(id=1, u=URLS[kind], c=kind)), **headers)

    def record_audit(self, src, status, url=None, age=0):
        self.con.execute("UPDATE posts SET source=?", (src,))
        audit = sqlite3.connect(app.AUDIT_DB,isolation_level=None)
        self.addCleanup(audit.close)
        audit.executescript("CREATE TABLE results(id INTEGER PRIMARY KEY,status,checked_at);"
                            "CREATE TABLE routes(id INTEGER PRIMARY KEY,source_key,url,poster);")
        audit.execute("INSERT INTO results VALUES(1,?,?)",(status,int(time.time())-age))
        audit.execute("INSERT INTO routes VALUES(1,?,?,NULL)",
                      (crawl.audit_key(src,"gif",1,1,len(GIF)),url))
        return audit

    def test_checked_source_bypasses_queue_and_page_lookup(self):
        url = "https://downloads.fanbox.cc/images/post/123/example.gif"
        self.record_audit("https://artist.fanbox.cc/posts/123","available",url)
        with patch.object(app,"enqueue_source") as queue, patch("urllib.request.build_opener") as opener:
            post = json.loads(self.get("/api/post?id=1")[2])
            self.assertEqual(post["original"],"audit")
            self.assertFalse(post["checking"] or post["restored"])
            queue.assert_not_called()
            upstream = opener.return_value.open
            upstream.assert_not_called()
            upstream.return_value = public_response(GIF,"image/gif")
            self.assertEqual(self.get("/img?id=1&u=audit&c=original")[2],GIF)
            self.assertEqual(upstream.call_args.args[0].full_url,url)
            self.con.execute("UPDATE posts SET source='https://artist.fanbox.cc/posts/999'")
            self.assertEqual(self.get("/img?id=1&u=audit&c=original")[0],404)
            upstream.assert_called_once()
        self.assertIsNone(mc.local_path(1,"original"))

    def test_old_status_only_rows_use_direct_url_or_public_page_without_queue(self):
        audit = self.record_audit(SOURCE,"available")
        audit.execute("DELETE FROM routes")
        with patch.object(app,"enqueue_source") as queue, patch("urllib.request.build_opener") as opener:
            self.assertEqual(json.loads(self.get("/api/post?id=1")[2])["original"],"audit")
            self.con.execute("UPDATE posts SET source='https://misskey.io/notes/example'")
            self.assertEqual(json.loads(self.get("/api/post?id=1")[2])["original"],"public-preview")
            queue.assert_not_called()
            opener.assert_not_called()

    def test_checked_preview_is_not_promoted_to_original(self):
        self.record_audit("https://fantia.jp/posts/123","preview_only",
                          "https://c.fantia.jp/uploads/post/file/123/cover.gif")
        post = json.loads(self.get("/api/post?id=1")[2])
        self.assertTrue(post["public_preview"])
        self.assertFalse(post["checking"] or post.get("source_copy"))

    def test_audit_negative_retry_and_expiry(self):
        audit = self.record_audit(SOURCE,"missing")
        with patch.object(app,"enqueue_source",return_value=True) as queue:
            post = json.loads(self.get("/api/post?id=1")[2])
            self.assertEqual(post["audit_status"],"missing")
            self.assertFalse(post["checking"] or post["original"])
            queue.assert_not_called()
            self.assertTrue(json.loads(self.get("/api/post?id=1&retry=1")[2])["checking"])
            audit.execute("UPDATE results SET status='temporary',checked_at=checked_at-901")
            self.assertTrue(json.loads(self.get("/api/post?id=1")[2])["checking"])
            audit.execute("UPDATE results SET status='missing',checked_at=checked_at-86400")
            self.assertTrue(json.loads(self.get("/api/post?id=1")[2])["checking"])
            self.con.execute("UPDATE posts SET md5=?", (DIGEST,))
            self.assertEqual(json.loads(self.get("/api/post?id=1")[2])["original"],URLS["original"])
            self.assertEqual(queue.call_count,3)

    def test_lazy_download_is_kept_for_viewer_and_grid(self):
        gate = threading.Event()
        def delayed(*args):
            gate.wait(3)
            return GIF
        self.fetch.side_effect = delayed
        try:
            for _ in range(2):
                post = json.loads(self.get("/api/post?id=1")[2])
                self.assertTrue(post["checking"])
            self.assertEqual(json.loads(self.get("/api/grid-updates?ids=1")[2])["pending"], [1])
        finally:
            gate.set()
        for _ in range(100):
            result = json.loads(self.get("/api/grid-updates?ids=1")[2])
            if not result["pending"]:
                break
            time.sleep(.01)
        self.assertEqual(result["posts"][0]["original"], URLS["original"])
        self.assertEqual(self.media("original")[2], GIF)
        status, headers, data = self.media("thumb720")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("image/") and data)
        self.fetch.assert_called_once()
        self.cdn.assert_not_called()

    def test_known_digest_cdn_miss_concurrent_requests_share_source(self):
        self.con.execute("UPDATE posts SET md5=?", (DIGEST,))
        with ThreadPoolExecutor(2) as pool:
            thumb, original = pool.map(self.media, ["thumb720", "original"])
        self.assertEqual(thumb[0], 200)
        self.assertEqual(original[2], GIF)
        self.fetch.assert_called_once()
        self.assertFalse(search.is_md5_restored(self.con, 1))
        code, headers, data = self.media("original", Range="bytes=2-8")
        self.assertEqual((code, headers["Content-Range"], data), (206, f"bytes 2-8/{len(GIF)}", GIF[2:9]))
        self.assertEqual(self.media("original", Range="bytes=-4")[2], GIF[-4:])
        self.assertEqual(self.media("original", Range="bytes=999-")[0], 416)

    def test_cached_image_without_source_still_has_a_thumbnail(self):
        self.con.execute("UPDATE posts SET md5=?,source=''", (DIGEST,))
        mc.store(1, "original", DIGEST, "gif", GIF, "image/gif")
        self.assertEqual(self.media("original")[2], GIF)
        status, headers, body = self.media("thumb720")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("image/") and body)
        self.fetch.assert_not_called()

    def test_saved_image_without_a_preview_or_hash(self):
        with fs.initialize() as archive:
            (fs.ROOT / "1.gif").write_bytes(GIF)
            archive.execute("INSERT INTO archive(uid,state,filename,size) VALUES('1','saved','1.gif',?)",
                            (len(GIF),))
        archive.close()
        self.assertEqual(self.get("/img?id=1&c=original&u=saved")[2], GIF)
        for kind in ("thumb720", "thumb"):
            status, headers, body = self.get("/img?id=1&u=saved&c=" + kind)
            self.assertEqual(status, 200)
            self.assertTrue(headers["Content-Type"].startswith("image/") and body)
        self.cdn.assert_not_called()
        self.fetch.assert_not_called()

    def test_viewer_promotes_existing_job_without_duplicating_it(self):
        jobs = []
        with patch.object(app._workers, "submit", side_effect=jobs.append), \
             patch.object(app._viewer_worker, "submit", side_effect=lambda job: jobs.insert(0,job)), \
             patch.object(search, "recover_md5_lazy", return_value=None) as recover:
            app.enqueue_source(1, SOURCE)
            app.enqueue_source(2, SOURCE)
            app.enqueue_source(2, SOURCE, priority=True)
            for job in jobs:
                job()
            self.assertEqual([call.args[1] for call in recover.call_args_list], [2, 1])

    def test_busy_grid_reserves_viewer_and_wakes_waiting_client(self):
        release = threading.Event()
        full = threading.Event()
        opened = threading.Event()
        started = []
        def check(con,pid,src,**kwargs):
            if pid == 1:
                opened.set()
                return
            started.append(pid)
            if len(started) == 6:
                full.set()
            release.wait(4)
        with patch.object(search, "recover_md5_lazy", side_effect=check):
            try:
                for pid in range(2,8):
                    app.enqueue_source(pid,SOURCE if pid < 6 else "https://x.com/user/status/1")
                self.assertTrue(full.wait(2))
                app.enqueue_source(1,SOURCE)
                app.enqueue_source(1,SOURCE,priority=True)
                self.assertTrue(opened.wait(1))
                with ThreadPoolExecutor(1) as pool:
                    waiting = pool.submit(self.get,"/api/grid-updates?ids=2&wait=1")
                    time.sleep(.08)
                    self.assertFalse(waiting.done())
                    release.set()
                    self.assertEqual(json.loads(waiting.result(timeout=1)[2])["pending"],[])
            finally:
                release.set()
                with app._grid_ready:
                    self.assertTrue(app._grid_ready.wait_for(lambda: not app._jobs,timeout=2))

    def test_changed_direct_image_reuses_first_download_without_archiving(self):
        src = "https://i.pximg.net/img-original/img/2019/02/20/21/01/16/123_p0.gif"
        self.con.execute("UPDATE posts SET source=?,size=100", (src,))
        self.fetch.side_effect = real_download
        with patch("urllib.request.build_opener") as opener:
            upstream = opener.return_value.open
            upstream.return_value = public_response(GIF, "image/gif")
            self.assertIsNone(search.recover_md5_lazy(self.con,1,src,cache=mc.store))
            self.assertEqual(self.get("/img?id=1&c=original&u=source-copy")[2],GIF)
            upstream.assert_called_once()
        self.assertIsNone(mc.local_path(1,"original"))
        self.assertIsNone(self.con.execute("SELECT md5 FROM posts").fetchone()[0])

    def test_plurk_matches_second_attachment_and_shares_album_lookup(self):
        src = "https://www.plurk.com/p/abc123"
        self.con.execute("UPDATE posts SET source=?", (src,))
        html = (b'<meta property="og:image" content="https://s.plurk.com/icon.png">'
                b'<a class="ex_link pictureservices" href="https://images.plurk.com/first.gif"></a>'
                b'<a href="https://images.plurk.com/second.gif" class="pictureservices"></a>')
        self.fetch.side_effect = [None, GIF]
        with patch("urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = public_response(html)
            self.assertEqual(search.recover_md5_lazy(self.con,1,src,cache=mc.store),DIGEST)
            self.assertEqual(self.fetch.call_args.args[0],"https://images.plurk.com/second.gif")
            self.assertIsNone(crawl.public_preview(src))
            opener.return_value.open.assert_called_once()
            self.assertIsInstance(opener.call_args.args[0],crawl._NoRedirect)
        self.assertEqual(self.media("original")[2],GIF)

    def test_pixiv_changed_file_has_thumbnail_and_separate_viewer_copy(self):
        src = "https://i.pximg.net/img-original/img/2019/02/20/21/01/16/73292823_p0.jpg"
        self.con.execute("UPDATE posts SET source=?,ext='jpg',size=1380923", (src,))
        self.fetch.return_value = None
        self.assertIsNone(search.recover_md5_lazy(self.con, 1, src))
        jpg = b"\xff\xd8\xff\xda" + b"fixture" + b"\xff\xd9"
        with patch("urllib.request.build_opener") as opener:
            upstream = opener.return_value.open
            upstream.return_value = public_response(jpg, "image/jpeg")
            post = json.loads(self.get("/api/post?id=1")[2])
            self.assertEqual(post["source_copy"], "Pixiv")
            self.assertTrue(post["public_source"] and post["public_preview"])
            self.assertFalse(post["restored"] or post["checking"])
            self.assertEqual(self.get("/img?id=1&c=thumb720&u=source-copy")[0], 200)
            self.assertEqual(self.get("/img?id=1&c=original&u=source-copy")[2], jpg)
            upstream.assert_called_once()
            self.assertEqual(upstream.call_args.args[0].get_header("Referer"), "https://www.pixiv.net/")
        self.assertEqual(self.con.execute("SELECT md5,size FROM posts").fetchone(), (None,1380923))
        self.assertIsNone(mc.local_path(1,"original"))

    def test_pixiv_known_digest_can_fall_back_after_cdn_failure(self):
        src = "https://i.pximg.net/img-original/img/2019/12/12/10/08/35/78255685_p0.jpg"
        self.con.execute("UPDATE posts SET source=?,ext='jpg',md5=?", (src,DIGEST))
        self.assertTrue(json.loads(self.get("/api/post?id=1")[2])["public_source"])
        self.assertEqual(json.loads(self.get("/api/source-preview?id=1")[2])["source_copy"], "Pixiv")
        for url in (src.replace("net/", "net.example.com/"), src.replace("net/", "net@localhost/")):
            self.assertIsNone(crawl.source_copy(url, "jpg", 1, 1))
        self.assertIsNone(crawl.source_copy(src, "mp4", 1, 1))

    def test_direct_cdn_migration_uses_same_path_for_recovery_and_display(self):
        pix = "/img-original/img/2016/07/11/01/17/31/57848849_p2.jpg"
        tumblr = "/" + "a"*32 + "/tumblr_example_1280.png"
        yande = "/image/" + "b"*32 + ".png"
        nijie = "/03/nijie/18/21/187721/illust/267833_1_abc.jpg"
        for src, provider, target in [
                ("http://i2.pixiv.net"+pix, "Pixiv", "https://i.pximg.net"+pix),
                ("http://24.media.tumblr.com"+tumblr, "Tumblr", "https://64.media.tumblr.com"+tumblr),
                ("https://yande.re"+yande, "Yande.re", "https://files.yande.re"+yande),
                ("http://pic.nijie.net"+nijie, "Nijie", "https://pic.nijie.net"+nijie)]:
            ext = src[-3:]
            with self.subTest(src=src):
                self.assertTrue(crawl.supported_source(src))
                self.assertEqual(crawl.source_copy(src, ext, 1, 1), (provider, target))
                crawl.recover_source_media(dict(source=src, file_size=10, file_ext=ext, resolve_page=True))
                self.assertEqual(self.fetch.call_args.args, (target, 10, ext))
                self.assertIsNone(crawl.direct_image(src.replace(".net/", ".net@localhost/").replace(
                    ".com/", ".com@localhost/").replace(".re/", ".re@localhost/")))
        self.assertEqual(app.pixiv_artwork_url("http://i2.pixiv.net"+pix),
                         "https://www.pixiv.net/artworks/57848849#2")

    def test_pixiv_album_keeps_requested_page_and_reuses_lookup(self):
        src = "http://i1.pixiv.net/img11/img/example/123_big_p10.jpg"
        base = "https://i.pximg.net/img-original/img/2014/04/01/00/00/00/"
        payload = dict(body=[dict(urls=dict(original=base+name),width=10,height=20)
                             for name in ("123_p0.jpg", "123_p10.jpg", "789_p1.jpg")])
        with patch("urllib.request.build_opener") as opener:
            upstream = opener.return_value.open
            upstream.return_value = public_response(json.dumps(payload).encode(), "application/json")
            self.assertFalse(app.source_rendition(src,"jpg",10,20))
            upstream.assert_not_called()
            self.assertEqual(crawl.source_copy(src,"jpg",10,20), ("Pixiv",base+"123_p10.jpg"))
            self.assertIsNone(crawl.source_copy("https://www.pixiv.net/en/artworks/123","jpg",10,20))
            self.assertIsNone(crawl.source_copy("https://www.pixiv.net/artworks/123#1","jpg",10,20))
            self.assertEqual(crawl.source_copy("http://img01.pixiv.net/img/abc/123.jpg","jpg",10,20),
                             ("Pixiv",base+"123_p0.jpg"))
            upstream.assert_called_once()
            self.assertEqual(upstream.call_args.args[0].full_url,"https://www.pixiv.net/ajax/illust/123/pages")

    def test_tumblr_public_cover_allows_only_same_post_slug(self):
        src = "https://artist.tumblr.com/post/123"
        url = "https://64.media.tumblr.com/" + "b"*32 + "/abc-123/s1280x1920/abc.jpg"
        html = ('<meta property="og:image" content="'+url+'">').encode()
        def redirect(location):
            return urllib.error.HTTPError(src,301,"Moved",{"Location":location},None)
        with patch("urllib.request.build_opener") as opener:
            upstream = opener.return_value.open
            upstream.side_effect = [redirect(src+"/title"), public_response(html)]
            self.assertEqual(crawl.public_preview("https://www.tumblr.com/artist/123"),url)
            self.assertEqual(upstream.call_args.args[0].full_url,src+"/title")
            self.assertFalse(crawl.public_page(src)[2])
            for dest in ["https://www.tumblr.com/login_required/artist/123",src+"/../456",src+"4/title"]:
                crawl._page_cache.clear()
                upstream.side_effect = [redirect(dest)]
                self.assertIsNone(crawl.public_preview(src))

    def test_bilibili_only_matches_attachments_of_requested_post(self):
        src = "https://www.bilibili.com/opus/123"
        url = "http://i0.hdslb.com/bfs/new_dyn/abc.gif"
        images = [dict(src=url,width="1",height="1"),dict(src=url.replace("abc","def"),width="2",height="2"),
                  dict(src=url.replace(".com/",".com.evil.org/"),width="1",height="1")]
        modules = dict(module_dynamic=dict(major=dict(draw=dict(items=images))))
        def response(ident, code=0):
            data = dict(code=code, data=dict(item=dict(id_str=ident,modules=modules)))
            return public_response(json.dumps(data).encode(),"application/json; charset=utf-8")
        self.con.execute("UPDATE posts SET source=?", (src,))
        with patch("urllib.request.build_opener") as opener:
            upstream = opener.return_value.open
            upstream.side_effect = [response("123"), response("123"), response("125",-352)]
            self.assertEqual(search.recover_md5_lazy(self.con,1,src,cache=mc.store),DIGEST)
            self.fetch.assert_called_once_with(url.replace("http:","https:"),len(GIF),"gif")
            for ident in ("124","125"):
                self.assertIsNone(crawl.source_copy("https://t.bilibili.com/"+ident,"gif",1,1))
        self.assertEqual(self.media("original")[2],GIF)

    def test_pawoo_public_local_attachment_only(self):
        src = "https://pawoo.net/@test/123"
        url = "https://img.pawoo.net/media_attachments/files/123/456/original/abc.jpg"
        with patch("urllib.request.build_opener") as opener:
            for visibility,user,target in [("private","test",url),("public","other",url),
                                           ("public","test",url.replace("img.pawoo.net","localhost")),
                                           ("public","test",url)]:
                crawl._page_cache.clear()
                data = dict(id="123",visibility=visibility,account=dict(acct=user),
                            media_attachments=[dict(type="image",url=target)])
                opener.return_value.open.return_value = public_response(json.dumps(data).encode(),"application/json")
                expected = ("Pawoo",url) if (visibility,user,target)==("public","test",url) else None
                self.assertEqual(crawl.source_copy(src,"jpg",1,1),expected)

    def test_fanbox_album_matches_dimensions_and_reuses_public_metadata(self):
        src = "https://www.fanbox.cc/@test-user/posts/123?ref=home"
        self.assertEqual(crawl.public_page(src)[0], "https://test-user.fanbox.cc/posts/123")
        self.con.execute("UPDATE posts SET source=?", (src,))
        base = "https://downloads.fanbox.cc/images/post/123/"
        files = dict(a=dict(originalUrl=base+"a.gif",width=2,height=2),
                     b=dict(originalUrl=base+"b.gif",width=1,height=1))
        with patch("urllib.request.build_opener") as opener:
            upstream = opener.return_value.open
            upstream.return_value = fanbox_response(dict(imageMap=files))
            self.assertFalse(app.source_rendition(src, "gif", 1, 1))
            upstream.assert_not_called()
            self.assertEqual(search.recover_md5_lazy(self.con, 1, src, cache=mc.store), DIGEST)
            self.fetch.assert_called_once_with(base+"b.gif", len(GIF), "gif")
            self.assertEqual(crawl.source_copy(src, "gif", 1, 1), ("Fanbox",base+"b.gif"))
            self.assertIsNone(crawl.source_copy(src, "gif", None, None))
            upstream.assert_called_once()
            self.assertEqual(upstream.call_args.args[0].full_url, "https://api.fanbox.cc/post.info?postId=123")
        self.assertEqual(self.media("original")[2], GIF)

    def test_fanbox_restricted_or_unrelated_files_are_excluded(self):
        page = crawl.public_page("https://test.fanbox.cc/posts/123")
        base = "https://downloads.fanbox.cc/files/post/123/a.gif"
        body = dict(files=[dict(url=base)])
        with patch("urllib.request.build_opener") as opener:
            for response in [fanbox_response(body, restricted=True), fanbox_response(body, fee=100),
                             fanbox_response(dict(images=[dict(originalUrl=base.replace("123", "456")),
                                                          dict(originalUrl=base.replace(".cc/", ".cc.example.org/"))]))]:
                crawl._page_cache.clear()
                opener.return_value.open.return_value = response
                self.assertFalse(crawl.fanbox_files(page))

    def test_fanbox_display_copy_video_supports_seeking(self):
        src = "https://test.fanbox.cc/posts/123"
        self.con.execute("UPDATE posts SET source=?,ext='mp4'", (src,))
        url = "https://downloads.fanbox.cc/files/post/123/movie.mp4"
        part = public_response(b"ftyp", "video/mp4; charset=UTF-8")
        part.status = 206
        part.headers["Content-Range"] = "bytes 4-7/120000000"
        with patch("urllib.request.build_opener") as opener:
            upstream = opener.return_value.open
            upstream.side_effect = [fanbox_response(dict(fileMap=dict(a=dict(url=url)))), part]
            self.assertEqual(json.loads(self.get("/api/source-preview?id=1")[2])["source_copy"], "Fanbox")
            code, headers, data = self.get("/img?id=1&c=original&u=source-copy", Range="bytes=4-7")
            self.assertEqual((code, headers["Content-Range"], data), (206, "bytes 4-7/120000000", b"ftyp"))
            self.assertEqual(upstream.call_args.args[0].get_header("Range"), "bytes=4-7")
            self.assertEqual(upstream.call_args.args[0].get_header("Referer"), "https://www.fanbox.cc/")
        self.assertIsNone(mc.local_path(1,"original"))

    def test_mislabeled_fantia_cover_is_validated_and_served_as_jpeg(self):
        self.con.execute("UPDATE posts SET source='https://fantia.jp/posts/123'")
        html = b'<meta property="og:image" content="https://c.fantia.jp/uploads/post/file/123/ogp.png">'
        jpg = b"\xff\xd8\xff\xda"+b"fixture"+b"\xff\xd9"
        with patch("urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = [public_response(html),public_response(jpg,"image/png")]
            code,headers,data = self.get("/img?id=1&c=thumb720&u=public-preview")
            self.assertEqual((code,headers["Content-Type"],data),(200,"image/jpeg",jpg))
            self.assertIsNone(mc.local_path(1,"original"))

    def test_bluesky_matches_fullsize_by_blob_size_and_checks_author(self):
        did = "did:plc:test"
        src = "https://bsky.app/profile/"+did+"/post/key"
        urls = ["https://cdn.bsky.app/img/feed_fullsize/plain/"+did+"/baf"+str(i) for i in range(2)]
        images = [dict(fullsize=url,aspectRatio=dict(width=1,height=1)) for url in urls]
        blobs = [dict(image={"ref":{"$link":"baf"+str(i)},"size":n}) for i,n in enumerate([123,456])]
        post = dict(author=dict(did=did,handle="artist.test"),uri="at://"+did+"/app.bsky.feed.post/key",
                    embed={"$type":"app.bsky.embed.images#view","images":images},record=dict(embed=dict(images=blobs)))
        def response():
            return public_response(json.dumps(dict(thread=dict(post=post))).encode(),"application/json")
        with patch("urllib.request.build_opener") as opener:
            upstream = opener.return_value.open
            upstream.return_value = response()
            self.assertEqual(crawl.source_copy(src,"jpg",1,1,size=456),("Bluesky",urls[1]))
            self.assertIsNone(crawl.source_copy(src,"jpg",1,1))
            upstream.assert_called_once()
            upstream.return_value = response()
            self.assertIsNone(crawl.source_copy(src.replace(did,"other.test"),"jpg",1,1,size=456))
            crawl._page_cache.clear()
            images[1]["fullsize"] = "https://example.org/baf1"
            upstream.return_value = response()
            self.assertIsNone(crawl.source_copy(src,"jpg",1,1,size=456))

    def test_nijie_link_is_specific_and_does_not_start_source_fetch(self):
        src = "http://nijie.info/view.php?id=123"
        self.con.execute("UPDATE posts SET source=?", (src,))
        with patch.object(app,"enqueue_source") as queue:
            post = json.loads(self.get("/api/post?id=1")[2])
            self.assertEqual(post["source_page"], "https://nijie.info/view.php?id=123")
            self.assertTrue(post["source_safe"] and post["unsupported_source"])
            self.assertFalse(post["checking"] or post["original"])
            queue.assert_not_called()
        self.assertFalse(app.source_safe(src, ["bad_link"]))
        for url in (src+"&redirect=foo",src.replace("info/", "info.example.org/"),
                    src.replace("info/", "info@localhost/"),"https://nijie.info/",
                    "https://baraag.net/@user/123"):
            self.assertFalse(app.source_safe(url))
            self.assertFalse(app.nijie_page(url))

    def test_torot_public_cover_requires_matching_post(self):
        src = "https://torot.net/log/123"
        url = "https://torot.net/images/thumb_l_image_123_2.jpg"
        html = ('<meta property="og:image" content="'+url+'">').encode()
        with patch("urllib.request.build_opener") as opener:
            opener.return_value.open.side_effect = [public_response(html),public_response(html)]
            self.assertTrue(crawl.supported_source(src))
            self.assertFalse(crawl.supported_source("https://torot.net/account"))
            self.assertIsNone(crawl.recover_source_media(dict(source=src,resolve_page=True,file_ext="jpg",file_size=10)))
            self.assertEqual(crawl.public_preview(src),url)
            self.assertIsNone(crawl.public_preview("https://torot.net/log/124"))
            self.fetch.assert_not_called()

    def test_yande_post_id_and_archive_size(self):
        src = "https://yande.re/post/show/123"
        url = "https://files.yande.re/image/"+"a"*32+"/yande.re%20123%20test.gif"
        data = [dict(id=123,status="active",file_url=url,file_size=len(GIF))]
        with patch("urllib.request.build_opener") as opener:
            for pid in (123,124):
                opener.return_value.open.return_value = public_response(json.dumps(data).encode(),"application/json")
                self.assertEqual(crawl.source_copy(src.replace("123",str(pid)),"gif",1,1),
                                 ("Yande.re",url) if pid==123 else None)

    def test_fantia_cover_only_is_never_the_original(self):
        src = "https://fantia.jp/posts/123"
        self.con.execute("UPDATE posts SET source=?", (src,))
        html = (b'<meta property="og:image" content="https://c.fantia.jp/uploads/post/file/222/other.gif">'
                b'<meta content="https://c.fantia.jp/uploads/post/file/123/blurred_ogp_test.gif" property="og:image">')
        with patch("urllib.request.build_opener") as opener:
            upstream = opener.return_value.open
            upstream.side_effect = [public_response(html),public_response(GIF,"image/gif")]
            self.assertTrue(json.loads(self.get("/api/post?id=1")[2])["checking"])
            for _ in range(100):
                result = json.loads(self.get("/api/grid-updates?ids=1")[2])
                if not result["pending"]:
                    break
                time.sleep(.01)
            self.assertTrue(result["posts"][0]["public_preview"])
            post = json.loads(self.get("/api/post?id=1")[2])
            self.assertTrue(post["public_preview"] and post["source_safe"])
            self.assertFalse(post["restored"] or post["checking"])
            for kind in ("thumb720","original"):
                self.assertEqual(self.get("/img?id=1&c="+kind+"&u=public-preview")[2],GIF)
            self.assertEqual(upstream.call_count,2)
            self.assertTrue(upstream.call_args.args[0].full_url.endswith("/123/blurred_ogp_test.gif"))
        self.fetch.assert_not_called()
        self.assertIsNone(self.con.execute("SELECT md5 FROM posts").fetchone()[0])
        self.assertFalse(search.is_md5_restored(self.con,1))
        self.assertIsNone(mc.local_path(1,"original"))

    def test_public_preview_rejects_unrelated_assets_and_html(self):
        with patch("urllib.request.build_opener") as opener:
            for url in ("https://fantia.jp.example.org/posts/1","https://www.plurk.com@localhost/p/1",
                        "https://example.org/1.jpg","https://c.fantia.jp@localhost/test.gif"):
                self.assertIsNone(crawl.public_preview(url))
            opener.assert_not_called()
            opener.return_value.open.side_effect = [
                public_response(b'<meta property="og:image" content="https://cdn.bsky.app/img/avatar_thumbnail/plain/x">'),
                public_response(b'<meta property="og:image" content="https://images.plurk.com.example.net/test.gif">'),
                public_response(b'<html>login</html>', "image/jpeg")]
            self.assertIsNone(crawl.public_preview("https://bsky.app/profile/example.org/post/abc"))
            self.assertIsNone(crawl.public_preview("https://www.plurk.com/p/example"))
            self.con.execute("UPDATE posts SET source='https://c.fantia.jp/uploads/post/file/123/test.jpg'")
            self.assertEqual(self.get("/img?id=1&c=original&u=public-preview")[0],502)
            self.assertIsNone(mc.local_path(1,"original"))

    def test_reencoded_x_video_is_display_only_with_poster_and_seeking(self):
        src = "https://twitter.com/example/status/123"
        video = "https://video.twimg.com/ext_tw_video/123/vid/1280x720/file.mp4"
        poster = "https://pbs.twimg.com/ext_tw_video_thumb/123/img/thumb.jpg"
        self.con.execute("UPDATE posts SET source=?,ext='mp4',w=1280,h=720,size=3615683", (src,))
        self.fetch.return_value = None  # CDN length differs from the archived file.
        self.enterContext(patch.object(crawl, "_x_cache", {}))
        def response(data, status, headers):
            r = io.BytesIO(data)
            r.status = status
            r.headers = dict(headers, **{"Content-Length":str(len(data))})
            return r
        payload = {"tweetID":"123", "media_extended":[dict(url=video, thumbnail_url=poster)]}
        with patch("urllib.request.build_opener") as opener:
            upstream = opener.return_value.open
            upstream.side_effect = [
                urllib.error.HTTPError("fixture",404,"gone",{},None),
                response(json.dumps(payload).encode(),200,{}),
                response(b"poster",200,{"Content-Type":"image/jpeg"}),
                response(b"ftyp",206,{"Content-Type":"video/mp4","Content-Range":"bytes 4-7/3604604"})]
            self.assertTrue(json.loads(self.get("/api/post?id=1")[2])["checking"])
            for _ in range(100):
                update = json.loads(self.get("/api/grid-updates?ids=1")[2])
                if not update["pending"]:
                    break
                time.sleep(.01)
            self.assertEqual(update["posts"][0]["x_source"], video)
            self.assertEqual(json.loads(self.get("/api/x-source?id=1")[2])["original"], "x-source")
            post = json.loads(self.get("/api/post?id=1")[2])
            self.assertFalse(post["checking"] or post["restored"])
            self.assertEqual(self.get("/img?id=1&u=x-source&c=thumb720")[2], b"poster")
            self.assertEqual(upstream.call_args.args[0].full_url, poster)
            code, headers, data = self.get("/img?id=1&u=x-source&c=original",Range="bytes=4-7")
            self.assertEqual((code,headers["Content-Range"],data),(206,"bytes 4-7/3604604",b"ftyp"))
            self.assertEqual(upstream.call_args.args[0].full_url,video)
            self.assertEqual(upstream.call_args.args[0].get_header("Range"),"bytes=4-7")
        self.assertEqual(self.con.execute("SELECT md5,size FROM posts").fetchone(),(None,3615683))
        self.assertFalse(search.is_md5_restored(self.con,1))
        self.assertIsNone(mc.local_path(1,"original"))
        self.cdn.assert_not_called()

    def test_known_digest_rejects_different_same_size_file_and_does_not_cache_error(self):
        self.con.execute("UPDATE posts SET md5=?", (DIGEST,))
        self.fetch.return_value = GIF.replace(b"89a", b"87a")
        for _ in range(2):
            code, headers, _ = self.media("original")
            self.assertEqual((code, headers["Cache-Control"]), (404, "no-store"))
        self.assertIsNone(mc.local_path(1, "original"))
        self.fetch.assert_called_once()

    def test_successful_proxy_reuses_full_response_only(self):
        self.con.execute("UPDATE posts SET md5=?", (DIGEST,))
        self.cdn.side_effect = None
        for code, block in [(206, GIF[:4]), (200, GIF)]:
            response = io.BytesIO(block)
            response.status = code
            response.headers = {"Content-Type": "image/gif"}
            self.cdn.return_value = response
            self.assertEqual(self.media("original", **({"Range":"bytes=0-3"} if code==206 else {}))[2], block)
            if code == 206:
                self.assertIsNone(mc.local_path(1, "original"))
        for _ in range(100):
            if mc.local_path(1, "original"):
                break
            time.sleep(.01)
        self.assertEqual(self.media("original")[2], GIF)
        self.assertEqual(self.cdn.call_count, 2)
        self.fetch.assert_not_called()

    def test_zip_without_hash_has_playable_route_and_checks_host(self):
        self.con.execute("UPDATE posts SET ext='zip',source='https://i.pximg.net/frames.zip?original'")
        post = json.loads(self.get("/api/post?id=1")[2])
        self.assertEqual((post["thumb"], post["sample"], post["checking"]), ("source", "source.webm", False))
        self.assertFalse(app.pixiv_zip("https://example.org/pximg.net/frames.zip"))
        self.assertFalse(app.pixiv_zip("https://i.pximg.net@example.org/frames.zip"))
        self.fetch.assert_not_called()

    @unittest.skipUnless(shutil.which(app.FFMPEG), "requires ffmpeg")
    def test_animation_preview_and_playback_reuse_zip(self):
        self.con.execute("UPDATE posts SET ext='zip',source='https://i.pximg.net/frames.zip'")
        def chunk(name, data):
            return struct.pack(">I", len(data))+name+data+struct.pack(">I", zlib.crc32(name+data))
        png = (b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR", struct.pack(">IIBBBBB",16,16,8,2,0,0,0))
               +chunk(b"IDAT", zlib.compress(bytes(49*16)))+chunk(b"IEND", b""))
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, "w") as z:
            for i in range(3):
                z.writestr(f"{i}.png", png)
        with patch("urllib.request.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(raw.getvalue())
            thumb = self.get("/img?id=1&c=thumb720&u=source")
            self.assertEqual((thumb[0], thumb[2][:3]), (200, b"\xff\xd8\xff"))
            video = self.get("/img?id=1&c=sample&u=source.webm", Range="bytes=0-15")
            self.assertEqual((video[0], video[2][4:8]), (206, b"ftyp"))
            opener.return_value.open.assert_called_once()
            self.cdn.assert_not_called()


class AttachmentsTest(unittest.TestCase):
    def test_concurrent_status_checks_share_one_lookup_even_on_failure(self):
        def slow(m):
            time.sleep(.05)
            return ()
        with patch.object(crawl,"_x_cache",{}), patch.object(crawl,"_fetch_x",side_effect=slow) as fetch:
            with ThreadPoolExecutor(4) as pool:
                results = list(pool.map(crawl._x_media_url,["https://x.com/user/status/1"]*4,["jpg"]*4))
            self.assertEqual(results,[None]*4)
            fetch.assert_called_once()

    def test_display_copy_requires_unambiguous_attachment_and_safe_hosts(self):
        src = "https://x.com/example/status/123"
        a = "https://pbs.twimg.com/media/a.jpg"
        b = "https://pbs.twimg.com/media/b.jpg"
        items = [(a,"",320,240),(b,"",640,480)]
        with patch.object(crawl, "_x_attachments",return_value=items):
            self.assertIsNone(crawl.x_display(src,"jpg",20,20))
            self.assertEqual(crawl.x_display(src,"jpg",640,480),(b+"?name=orig",b+"?name=small"))
            self.assertEqual(crawl.x_display(src+"/photo/1","jpg",640,480)[0],a+"?name=orig")
            items[0] = (a,"",640,480)
            self.assertIsNone(crawl.x_display(src,"jpg",640,480))
            items[:] = [("https://video.twimg.com.example.org/a.mp4",a,10,10)]
            self.assertIsNone(crawl.x_display(src,"mp4",10,10))
            items[:] = [("https://video.twimg.com/a.mp4","https://example.org/image.jpg",10,10)]
            self.assertEqual(crawl.x_display(src,"mp4",10,10)[1],"")

    def test_x_index_and_original_size(self):
        urls = ("https://pbs.twimg.com/media/first.jpg", "https://pbs.twimg.com/media/second?format=jpg&name=small")
        with patch.object(crawl, "_x_items", return_value=urls):
            candidates = list(crawl._source_urls("https://x.com/user/status/123/photo/2?s=9", "jpg"))
            self.assertEqual(candidates, [urls[1].replace("small","orig"), urls[1]])
            self.assertEqual(list(crawl._source_urls("https://twitter.com/user/status/123/photo/4","jpg")), [])

    def test_x_unindexed_tries_next_matching_attachment(self):
        urls = ("https://pbs.twimg.com/media/first.gif", "https://pbs.twimg.com/media/second.gif")
        post = dict(source="https://x.com/user/status/123", file_ext="gif", file_size=len(GIF))
        def download(url, *args):
            return GIF if "second" in url else None
        with patch.object(crawl, "_x_items", return_value=urls), \
             patch.object(crawl, "_download_source_bytes", side_effect=download):
            self.assertEqual(crawl.recover_source_media(post), (DIGEST, GIF))

    def test_status_metadata_reused_and_untrusted_hosts_skipped(self):
        with patch.object(crawl, "_x_cache", {}), patch("urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = json.dumps({"code": 200, "tweet":{"media":{"all":[
                {"url":"https://pbs.twimg.com.example.org/media/file.jpg"},
                {"url":"https://pbs.twimg.com/media/right.jpg"}]}}}).encode()
            for suffix in ["", "/photo/2"]:
                url = crawl._x_media_url("https://x.com/user/status/123"+suffix, "jpg")
                self.assertEqual(url, "https://pbs.twimg.com/media/right.jpg?name=orig")
            opener.return_value.open.assert_called_once()
