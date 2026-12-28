"""The faster paths must give the same answers as the slow ones they replace."""
import http.client
import http.server
import json
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
import zlib
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import app
import mediacache as MC
import search

HERE = Path(__file__).parent
MD5 = "0123456789abcdef0123456789abcdef"
BIG = bytes(range(256)) * 4096          # 1 MB, over the size that is passed on live


class Host(http.server.BaseHTTPRequestHandler):
    """Stands in for the image host."""
    protocol_version = "HTTP/1.1"
    connections, requests, sent, hang_up = 0, 0, 0, False

    def log_message(self, *args):
        pass

    def setup(self):
        Host.connections += 1
        super().setup()

    def do_GET(self):
        Host.requests += 1
        if "missing" in self.path:
            self.send_response(404)
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"gone")
            return
        body = BIG if "big" in self.path else b"small picture"
        length, start = len(body), 0
        if "cut" in self.path:
            length += 1000              # promises more than it sends
            self.close_connection = True
        wanted = self.headers.get("Range")
        if wanted:
            start = int(wanted.split("=")[1].split("-")[0])
        self.send_response(206 if wanted else 200)
        if wanted:
            self.send_header("Content-Range", f"bytes {start}-{length-1}/{length}")
        self.send_header("Content-Type", "video/mp4" if ".mp4" in self.path else "image/jpeg")
        self.send_header("Content-Length", str(length-start))
        self.end_headers()
        self.wfile.write(body[start:])
        if Host.hang_up:
            self.close_connection = True


def serve(handler):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, args=(.01,), daemon=True).start()
    return server


class MediaTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        db = str(Path(folder.name)/"t.db")
        with closing(sqlite3.connect(db)) as con:
            for name in ("schema", "favorites", "cache", "follows"):
                con.executescript((HERE/(name+".sql")).read_text(encoding="utf-8"))
        Host.connections = Host.requests = 0
        Host.hang_up = False
        host, site = serve(Host), serve(app.H)
        for server in (host, site):
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        self.port = site.server_port
        make = http.client.HTTPConnection
        opener = urllib.request.build_opener(MC._PooledHTTPS())
        MC._found.clear()
        for p in (patch.object(app, "DB", db), patch.object(MC, "DB", db), patch.object(app, "TOKEN", "t"),
                  patch.object(MC, "MEDIA", Path(folder.name)/"media"),
                  patch.object(MC.http.client, "HTTPSConnection",
                               lambda name, timeout, context: make("127.0.0.1", host.server_port, timeout=timeout)),
                  patch.object(app.urllib.request, "urlopen", opener.open)):
            self.enterContext(p)

    def get(self, name, post=1, **headers):
        url = f"https://cdn.donmai.us/original/{name}"
        query = urllib.parse.urlencode({"k": "t", "id": post, "c": "original", "u": url})
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(con.close)
        con.request("GET", "/img?"+query, headers=headers)
        reply = con.getresponse()
        return reply, reply.read()

    def saved(self, post):
        for _ in range(200):
            if MC.local_path(post, "original"):
                return True
            time.sleep(.01)

    def test_connections_are_reused(self):
        for post in range(1, 9):
            reply, body = self.get(f"{post}{MD5[1:]}.jpg", post)
            self.assertEqual((reply.status, body), (200, b"small picture"))
        self.assertEqual((Host.connections, Host.requests), (1, 8))

    def test_connection_the_host_closed_is_replaced(self):
        Host.hang_up = True             # closes without saying so first
        for post in range(1, 5):
            self.assertEqual(self.get(f"{post}{MD5[1:]}.jpg", post)[1], b"small picture")

    def test_error_reply_is_still_an_error(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(urllib.request.Request("https://cdn.donmai.us/missing.jpg"), timeout=5)
        self.assertEqual(caught.exception.code, 404)

    def test_large_picture_arrives_whole_and_is_saved(self):
        reply, body = self.get(f"{MD5}-big.jpg")
        self.assertEqual((reply.status, body == BIG), (200, True))
        self.assertIn("immutable", reply.headers["Cache-Control"])
        self.assertTrue(self.saved(1))
        self.assertEqual(self.get(f"{MD5}-big.jpg")[1], BIG)
        self.assertEqual(Host.requests, 1)

    def test_video_range_is_passed_on_and_not_saved(self):
        reply, body = self.get(f"{MD5}-big.mp4", Range="bytes=1000-")
        self.assertEqual((reply.status, body == BIG[1000:]), (206, True))
        self.assertEqual(reply.headers["Content-Range"], f"bytes 1000-{len(BIG)-1}/{len(BIG)}")
        time.sleep(.1)
        self.assertIsNone(MC.local_path(1, "original"))

    def test_file_cut_short_is_not_passed_off_as_whole(self):
        with self.assertRaises((http.client.IncompleteRead, ConnectionError)):
            self.get(f"{MD5}-big-cut.jpg")
        time.sleep(.1)
        self.assertIsNone(MC.local_path(1, "original"))

    def test_saved_file_that_is_removed_is_fetched_again(self):
        self.get(f"{MD5}.jpg")
        self.assertTrue(self.saved(1))
        Path(MC.local_path(1, "original")).unlink()
        self.assertIsNone(MC.local_path(1, "original"))
        self.assertEqual(self.get(f"{MD5}.jpg")[1], b"small picture")

    def test_address_without_a_hash_is_not_kept_for_good(self):
        self.assertNotIn("immutable", self.get("picture.jpg")[0].headers["Cache-Control"])
        self.assertFalse(app._fixed(f"https://cdn.donmai.us/{MD5}.jpg", "/media/other.jpg"))

    def test_unchanged_page_is_not_sent_again(self):
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(con.close)
        con.request("GET", "/?k=t")
        reply = con.getresponse()
        self.assertGreater(len(reply.read()), 1000)
        for tag, status in ((reply.headers["ETag"], 304), ('W/"older"', 200)):
            con.request("GET", "/?k=t", headers={"If-None-Match": tag})
            again = con.getresponse()
            again.read()
            self.assertEqual(again.status, status)
        con.request("GET", "/?k=t", headers={"Accept-Encoding": "gzip"})
        packed = con.getresponse()
        self.assertEqual(packed.headers["Content-Encoding"], "gzip")
        self.assertEqual(zlib.decompress(packed.read(), 31).decode(), app.page_html())


class SearchTest(unittest.TestCase):
    """On an archive where one tag is on most posts."""
    POSTS = 60000

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(cls.folder.cleanup)
        cls.db = str(Path(cls.folder.name)/"t.db")
        with closing(sqlite3.connect(cls.db)) as con:
            con.executescript((HERE/"schema.sql").read_text(encoding="utf-8"))
            con.executescript((HERE/"favorites.sql").read_text(encoding="utf-8"))
            con.executescript((HERE/"follows.sql").read_text(encoding="utf-8"))
            con.execute("PRAGMA synchronous=OFF")
            con.executemany(
                "INSERT INTO posts(id,created_at,md5,ext,score,favs,rating,tags,size,w,h) VALUES(?,?,?,'jpg',?,?,'g',?,1,1,1)",
                ((i, i*7 % 5003, "%032x" % i, i*31 % 997, i*17 % 991,
                  " ".join(["everywhere"]*(i % 10 != 3)+["rare"]*(i % 5000 == 0)+["half"]*(i % 2))) for i in range(1, cls.POSTS+1)))
            con.execute("CREATE TABLE post_rank(id INTEGER PRIMARY KEY,score,favs,created_at,rating,ext)")
            con.execute("INSERT INTO post_rank SELECT id,score,favs,created_at,rating,ext FROM posts")
            con.execute("INSERT OR REPLACE INTO meta VALUES('rank_ready','1')")
            con.executemany("INSERT INTO tags(name,post_count) VALUES(?,?)",
                            [("everywhere", cls.POSTS*9//10), ("half", cls.POSTS//2), ("rare", 12)])
            con.commit()

    def setUp(self):
        self.con = sqlite3.connect(self.db)
        self.addCleanup(self.con.close)
        for cache in (app._pages, app._totals, app._ranked):
            cache.clear()

    def full(self, tag, order):
        return [r[0] for r in self.con.execute(
            f"SELECT id FROM posts WHERE ' '||tags||' ' LIKE ? ORDER BY {order}", (f"% {tag} %",))]

    def test_every_page_matches_a_full_sort(self):
        orders = {"score": "score DESC,id DESC", "fav": "favs DESC,id DESC", "date": "created_at DESC,id DESC"}
        for tag in ("everywhere", "half", "rare"):
            for sort, order in orders.items():
                expected = self.full(tag, order)
                app._ranked.clear()
                for page in (0, 1, 2, 3, 7, 4):
                    with patch.dict(app.STATS, posts=self.POSTS):
                        rows, _ = app.ranked_rows(self.con, tag, sort, page, 20, None, True)
                    self.assertEqual([r[0] for r in rows], expected[page*20:page*20+20], (tag, sort, page))

    def test_common_tag_is_found_without_ranking_every_match(self):
        with patch.object(search, "RANK_SECONDS", 1):
            ahead = {}
            rows = search.search(self.con, "everywhere", "score", 0, 20, ahead=ahead, posts=self.POSTS)[0]
            self.assertEqual([r[0] for r in rows], self.full("everywhere", "score DESC,id DESC")[:20])
            self.assertEqual(len(ahead["ids"]), 40)

    def test_wrong_estimate_falls_back_to_ranking(self):
        self.con.execute("UPDATE tags SET post_count=? WHERE name='rare'", (self.POSTS,))
        with patch.object(search, "RANK_SECONDS", 1):
            rows = search.search(self.con, "rare", "score", 0, 10, posts=self.POSTS)[0]
        self.assertEqual([r[0] for r in rows], self.full("rare", "score DESC,id DESC")[:10])

    def test_slow_lookups_fall_back_to_ranking(self):
        with patch.object(search, "RANK_SECONDS", 1e-6), patch.object(search, "LOOKUP_SECONDS", 0), \
             patch.object(search.time, "monotonic", side_effect=iter(range(1000))):
            ahead = {}
            rows = search.search(self.con, "everywhere", "score", 0, 100, ahead=ahead, posts=self.POSTS)[0]
        self.assertEqual([r[0] for r in rows], self.full("everywhere", "score DESC,id DESC")[:100])
        self.assertEqual(len(ahead["ids"]), 1000, "ranked, not looked up")

    def test_scrolling_ranks_once(self):
        with patch.object(app.S, "search", wraps=search.search) as called:
            for page in range(5):
                app.ranked_rows(self.con, "half", "fav", page, 20, None, True)
            self.assertEqual(called.call_count, 1)
            app.ranked_rows(self.con, "half", "fav", 0, 20, None, True)
            self.assertEqual(called.call_count, 2, "a new search must look again")

    def test_posts_come_before_the_total_and_compressed(self):
        server = serve(app.H)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        counted = threading.Event()
        real = search.count

        def slow(*args, **kwargs):
            counted.wait(5)
            return real(*args, **kwargs)

        with patch.object(app, "DB", self.db), patch.object(app, "TOKEN", ""), patch.object(app.S, "count", slow):
            con = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            self.addCleanup(con.close)
            con.request("GET", "/api/search?q=half&sort=score&n=20&progressive=2", headers={"Accept-Encoding": "gzip"})
            reply = con.getresponse()
            self.assertEqual(reply.headers["Content-Encoding"], "gzip")
            unpack, text = zlib.decompressobj(31), b""
            while text.count(b"\n") < 2:
                text += unpack.decompress(reply.read1())
            previews, posts = map(json.loads, text.splitlines())
            self.assertEqual((len(previews["previews"]), len(posts["posts"]), posts["counting"]), (12, 20, True))
            counted.set()
            total = json.loads(unpack.decompress(reply.read()) + unpack.flush())
            self.assertEqual(total["total"], real(self.con, "half")[0])
            # Known totals come with the posts, and pages in the old format are complete.
            app._pages.clear()
            con.request("GET", "/api/search?q=half&sort=score&n=20&progressive=1")
            lines = con.getresponse().read().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[1])["total"], total["total"])


if __name__ == "__main__":
    unittest.main()
