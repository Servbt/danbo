"""Offline tests for compact ranking, queued jobs and paging."""
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import app
import build_rank
import rule34
import search


class SearchSpeed(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / 'fixture.db'
        self.c = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(self.c.close)
        self.c.executescript(Path('schema.sql').read_text(encoding='utf8'))
        self.c.executemany("INSERT INTO posts(id,created_at,score,favs,tags,rating,ext) "
                           "VALUES(?,?,?,?,?,?,?)",
                           [(i,int(time.time())-i*60,i%7,i%9,'sky' if i%2 else 'sky blue',
                             'g' if i%3 else 's','png') for i in range(1,80)])
        build_rank.build(self.db,25)
        app._pages.clear()
        rule34._responses.clear()

    def test_rank_matches_full_sort_and_pages(self):
        for order,sql in [('id','id DESC'), ('old','id'), ('date','created_at DESC,id DESC'),
                          ('date_asc','created_at,id'), ('score','score DESC,id DESC'),
                          ('fav','favs DESC,id DESC')]:
            for restriction,where in [('', ''), (' age:1w rating:g', " AND rating='g'")]:
                expected = self.c.execute("SELECT id FROM posts WHERE tags='sky blue'"+where+
                                          " ORDER BY "+sql+" LIMIT 10 OFFSET 10").fetchall()
                rows,_,strategy=search.search(self.c,'sky blue'+restriction,sort=order,page=1,limit=10)
                self.assertEqual(strategy,'compact')
                self.assertEqual([(r[0],) for r in rows], expected)
        self.assertTrue(search.search(self.c,'sky',sort='hot',limit=5)[0])

    def test_concurrent_table_maintenance(self):
        self.c.execute("DELETE FROM posts WHERE id=2")
        self.c.execute("UPDATE posts SET score=200 WHERE id=1")
        self.c.execute("INSERT INTO posts(id,created_at,score,tags) VALUES(120,1,190,'sky')")
        build_rank.build(self.db)
        self.assertEqual(self.c.execute("SELECT id FROM post_rank WHERE id=2").fetchall(),[])
        self.assertEqual([r[0] for r in search.search(self.c,'sky',sort='score',limit=2)[0]], [1,120])

    def test_cache_and_random_bypass(self):
        with patch.object(search,'search',wraps=search.search) as run:
            for sort in ['score','score','fav','random','random']:
                app.search_page(self.c,'sky',sort,0,10,None)
            self.assertEqual(run.call_count,4)
            with patch.object(app.time,'monotonic',return_value=time.monotonic()+60):
                app.search_page(self.c,'sky','score',0,10,None)
            self.assertEqual(run.call_count,5)

    def test_delayed_recovery_does_not_hold_response(self):
        ran, release = threading.Event(), threading.Event()
        def slow(*args, **kwargs):
            ran.set()
            release.wait(3)
        self.c.execute("UPDATE posts SET source='https://i.pximg.net/1.png' WHERE id=1")
        row=self.c.execute("SELECT "+search.COLS+" FROM posts p WHERE id=1").fetchone()
        with patch.object(app,'DB',str(self.db)), patch.object(search,'recover_md5_lazy',side_effect=slow) as call:
            try:
                start=time.monotonic()
                for _ in range(2):
                    self.assertTrue(app.post_payload(self.c,row,set(),light=True)['checking'])
                self.assertTrue(ran.wait(1))
                self.assertLess(time.monotonic()-start,1.5)
                self.assertEqual(call.call_count,1)
            finally:
                release.set()
                for _ in range(50):
                    if not app._jobs: break
                    time.sleep(.01)

    def test_window_pages_reuse_results_and_defer_tags(self):
        responses=[io.BytesIO(json.dumps([dict(id=i,score=i,change=int(time.time()),tags='sky')
                                         for i in range(j,j+10)]).encode()) for j in range(1,41,10)]
        with patch.object(rule34,'_creds',return_value=('a','b')), \
             patch.object(rule34.urllib.request,'urlopen',side_effect=responses) as url, \
             patch.object(rule34.TC,'resolve',side_effect=AssertionError('synchronous tag request')), \
             patch.object(rule34.TC,'lookup',return_value={}),patch.object(rule34.TC,'queue_misses') as queue:
            pages=[rule34.search_range('sky',page=i,sort='score',window='1w',limit=10) for i in range(4)]
            self.assertEqual([p['score'] for page in pages for p in page['posts']],list(range(40,0,-1)))
            self.assertTrue(queue.called)
            self.assertEqual(url.call_count,4)

    def test_first_thumbnails_arrive_before_count_finishes(self):
        import urllib.request
        self.c.execute("UPDATE posts SET md5=?",("a"*32,))
        gate = threading.Event()
        def delayed(*args, **kwargs):
            gate.wait(5)
            return 79, False
        with patch.object(app, "DB", str(self.db)), patch.object(app, "TOKEN","demo"), \
             patch.object(search, "count", side_effect=delayed):
            server = app.ThreadingHTTPServer(("127.0.0.1",0), app.H)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = "http://127.0.0.1:%s/api/search?k=demo&q=sky&sort=id&n=30" % server.server_port
            try:
                with urllib.request.urlopen(base+"&progressive=1", timeout=2) as stream:
                    urls = json.loads(stream.readline())["previews"]
                    self.assertEqual(len(urls),12)
                    gate.set()
                    data=json.loads(stream.readline())
                    self.assertEqual(stream.read(),b'')
                    self.assertEqual(data["total"],79)
                    self.assertEqual([u[0] for u in urls],[p["id"] for p in data["posts"][:12]])
                with urllib.request.urlopen(base, timeout=2) as response:
                    self.assertEqual(json.load(response)["posts"],data["posts"])
            finally:
                gate.set()
