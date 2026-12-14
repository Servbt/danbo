"""Offline integration tests against the archive schema and HTTP boundary."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
from urllib.parse import parse_qs, urlsplit

import sync as s
import reconcile_counts


def post(i):
    return dict(id=i, tag_string=f"tag_{i} common", created_at="2026-01-01T00:00:00Z",
                score=5, file_ext="jpg", rating="g")


class Response(io.BytesIO):
    status = 200

    def __init__(self, url, data):
        super().__init__(data if isinstance(data, bytes) else json.dumps(data).encode())
        self.url = url

    def geturl(self):
        return self.url


def http_error(url, code=404, body=None):
    if body is None:
        body = b'{"success":false,"error":"ActiveRecord::RecordNotFound"}'
    return urllib.error.HTTPError(url, code, "fixture", {}, io.BytesIO(body))


class SyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "fixture.db"
        self.c = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(self.c.close)
        self.c.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
        self.c.execute("CREATE TABLE favorites(post_id INTEGER PRIMARY KEY)")
        self.start(patch.dict(os.environ, DANBO_SYNC_LOCK=str(self.db)+".lock"))
        self.original_guard = s._require_guard
        self.guard = self.start(patch.object(s, "_require_guard"))
        self.http = self.start(patch("urllib.request.urlopen", side_effect=self.respond))
        self.now = 100.0
        self.start(patch("time.monotonic", side_effect=lambda: self.now))
        self.start(patch("time.sleep", side_effect=self.sleep))
        self.requests = []
        self.top = 400
        self.missing = set()
        self.omitted = set()
        self.client = s.Client()

    def start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def sleep(self, seconds):
        self.now += seconds

    def respond(self, req, timeout):
        self.assertFalse(self.c.in_transaction, "network during write transaction")
        url = req.full_url
        self.requests.append((url, self.now))
        parts = urlsplit(url)
        self.assertEqual(parts.netloc, "danbooru.donmai.us")
        params = parse_qs(parts.query)
        if parts.path == "/posts.json":
            tags = params["tags"][0]
            if tags == "order:id_desc":
                return Response(url, [{"id": self.top}])
            lo, hi = map(int, tags.split()[0].removeprefix("id:").split(".."))
            ids = [i for i in range(hi, lo-1, -1) if i not in self.missing | self.omitted]
            return Response(url, [post(i) for i in ids[:int(params["limit"][0])]])
        self.assertRegex(parts.path, r"^/posts/[0-9]+\.json$")
        pid = int(parts.path.split("/")[-1].split(".")[0])
        if pid in self.missing:
            raise http_error(url)
        return Response(url, post(pid))

    def cli(self, *args):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return s.main([*args, "--db", str(self.db)])

    def scalar(self, sql):
        return self.c.execute(sql).fetchone()[0]

    def seed(self, high=400):
        s.initialize(self.c)
        s.plan_ranges(self.c, high, high)

    def check_pending(self):
        state = s.status(self.c)
        self.assertEqual(state["verified_through"], 0)
        self.assertEqual(state["unavailable"], 0)
        self.assertEqual(state["done"], 0)
        self.assertEqual(state["max_id"], 0)

    def test_range_404_fails_closed_then_resumes(self):
        self.seed()
        self.http.side_effect = lambda req, timeout: (
            self.respond(req, timeout) if "limit=1&" in req.full_url
            else self.fail_request(req))
        self.assertEqual(self.cli("run", "--apply"), 1)
        self.check_pending()
        self.assertEqual(s.status(self.c)["failed"], 1)
        self.http.side_effect = self.respond
        self.assertEqual(self.cli("run", "--apply"), 0)
        self.assertEqual(s.status(self.c)["verified_through"], 400)

    @staticmethod
    def fail_request(req):
        raise http_error(req.full_url)

    def test_empty_page_and_highest_404_cannot_hide_other_posts(self):
        self.seed()
        self.missing = {400}
        self.omitted = set(range(1, 400))
        self.assertEqual(s.process_range(self.c, 1, 400, self.client), (399, 1))
        self.assertEqual(len(self.requests), 401)
        self.assertEqual(self.scalar("SELECT id FROM sync_absent"), 400)
        self.assertEqual(self.scalar("SELECT count(*) FROM posts"), 399)

    def test_genuinely_empty_range_requires_independent_confirmation(self):
        self.seed(3)
        self.missing = {1, 2, 3}
        self.assertEqual(s.process_range(self.c, 1, 3, self.client), (0, 3))
        self.assertEqual(len(self.requests), 4)

    def test_missing_low_id_and_pagination(self):
        self.seed()
        self.missing = {1}
        self.assertEqual(s.process_range(self.c, 1, 400, self.client), (399, 1))
        self.assertEqual(self.scalar("SELECT id FROM sync_absent"), 1)
        self.assertIn("id%3A1..200", self.requests[1][0])
        self.assertEqual(s.status(self.c)["verified_through"], 400)

    def test_individual_ambiguous_or_failed(self):
        self.seed(1)
        for failure in [http_error("mock", 403), http_error("mock", 404, b"html"),
                        http_error("mock", 404, b'{"error":"gateway"}'),
                        Response(s.API, {}), TimeoutError("offline")]:
            with self.subTest(failure=failure):
                self.http.side_effect = [Response("https://danbooru.donmai.us/posts.json?"
                                                 f"limit=200&tags=id%3A1..1%20order%3Aid_desc&only={s.FIELDS}", []),
                                         *([failure] * 5)]
                with self.assertRaises(s.FetchError):
                    s.process_range(self.c, 1, 1, self.client)
                self.check_pending()

    def test_invalid_payloads(self):
        self.seed(3)
        for payload in [None, {}, b'[{"id":', [post(3), None], [post(3), post(3)],
                        [post(1), post(2)], [post(4)], [{"id": 3}], [post(True)]]:
            with self.subTest(data=payload):
                self.http.side_effect = lambda req, timeout: Response(req.full_url, payload)
                with self.assertRaises(s.FetchError):
                    s.process_range(self.c, 1, 3, self.client)
                self.check_pending()

    def test_wrong_id_or_null_in_probe(self):
        self.seed(1)
        for payload in [post(2), None]:
            self.http.side_effect = lambda req, timeout: Response(
                req.full_url, [] if "/posts.json?" in req.full_url else payload)
            with self.assertRaises(s.FetchError):
                s.process_range(self.c, 1, 1, self.client)
            self.check_pending()

    def test_interrupted_second_page_then_retry(self):
        self.seed()
        def interrupt(req, timeout):
            if "1..200" in req.full_url:
                raise TimeoutError("timeout")
            return self.respond(req, timeout)
        self.http.side_effect = interrupt
        self.assertEqual(self.cli("run", "--apply"), 1)
        self.check_pending()
        self.http.side_effect = self.respond
        self.assertEqual(self.cli("run", "--apply"), 0)
        self.assertEqual(self.scalar("SELECT count(*) FROM posts"), 400)

    def test_rollback_at_done_and_watermark(self):
        self.seed(3)
        self.missing = {2}
        for target in ["UPDATE ON sync_ranges", "UPDATE ON sync_state"]:
            self.c.execute(f"CREATE TRIGGER fail BEFORE {target} "
                           "BEGIN SELECT RAISE(ABORT,'fixture'); END")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture"):
                s.process_range(self.c, 1, 3, self.client)
            self.assertFalse(self.c.in_transaction)
            self.check_pending()
            for table in ("tags", "coverage", "posts_fts"):
                self.assertEqual(self.scalar(f"SELECT count(*) FROM {table}"), 0)
            self.c.execute("DROP TRIGGER fail")
        self.assertEqual(s.process_range(self.c, 1, 3, self.client), (2, 1))

    def test_fts_tags_favorites_counts_and_duplicate(self):
        self.seed(50)
        self.c.execute("INSERT INTO tags VALUES('common',4,900,0)")
        self.c.execute("INSERT INTO favorites VALUES(25)")
        self.c.execute("INSERT INTO coverage VALUES(1,888,1,1,0)")
        self.assertEqual(s.process_range(self.c, 1, 50, self.client), (50, 0))
        self.assertEqual(self.scalar("SELECT count(*) FROM posts_fts WHERE posts_fts MATCH '\"tag_25\"'"), 1)
        self.assertEqual(self.scalar("SELECT post_id FROM favorites"), 25)
        self.assertEqual(self.c.execute("SELECT fetched,last_id,complete FROM coverage").fetchone(),
                         (50, 1, 1))
        with s.transaction(self.c):
            self.assertEqual(s.persist(self.c, {1: post(1)}, set(), 0), 0)
        self.assertEqual(self.c.execute("SELECT category,post_count,local_count FROM tags "
                                        "WHERE name='common'").fetchone(), (4, 900, 50))
        self.assertEqual(self.scalar("SELECT count(*) FROM posts"), 50)

    def test_recheck_expiry_recovery_and_failed_lookup(self):
        self.seed(3)
        self.missing = {1, 2}
        s.process_range(self.c, 1, 3, self.client)
        old = self.scalar("SELECT first_seen FROM sync_absent LIMIT 1")
        self.missing = {2}
        with patch("time.time", return_value=old+s.ABSENT_TTL-1):
            self.assertEqual(s.recheck(self.c, self.client, 10), 0)
        with patch("time.time", return_value=old+s.ABSENT_TTL):
            self.http.side_effect = TimeoutError("offline")
            with self.assertRaises(s.FetchError):
                s.recheck(self.c, self.client, 10)
            self.assertEqual(s.status(self.c)["due"], 2)
            self.http.side_effect = self.respond
            self.assertEqual(s.recheck(self.c, self.client, 10), 1)
            self.assertEqual(s.status(self.c)["due"], 0)
        self.assertEqual(self.c.execute("SELECT id,first_seen,basis FROM sync_absent").fetchone(),
                         (2, old, "individual-404"))
        self.assertEqual(self.scalar("SELECT local_count FROM tags WHERE name='common'"), 2)

    def test_baseline_and_independent_history(self):
        self.c.execute("INSERT INTO posts(id,tags,created_at) VALUES(5,'old',0)")
        self.top = 7
        self.assertEqual(self.cli("run", "--apply"), 1)
        self.assertEqual(self.cli("init", "--apply"), 0)
        self.assertEqual(s.status(self.c)["verified_through"], 0)
        self.assertEqual(self.cli("run", "--apply"), 0)
        self.assertEqual(self.cli("init", "--apply"), 0)
        self.assertEqual(s.status(self.c)["baseline_id"], 5)
        self.assertEqual(self.scalar("SELECT count(*) FROM posts"), 3)
        self.assertEqual(self.cli("history", "--apply", "--chunk", "3"), 0)
        self.assertEqual(s.status(self.c)["history_next"], 2)
        self.assertEqual(s.status(self.c)["verified_through"], 7)
        self.assertEqual(self.cli("history", "--apply"), 0)
        self.assertEqual(self.scalar("SELECT count(*) FROM posts"), 7)
        self.assertEqual(self.scalar("SELECT tags FROM posts WHERE id=5"), "old")
        self.assertEqual(s.status(self.c)["history_next"], 0)

    def test_growing_head_and_changed_chunk_size(self):
        self.top = 500
        self.assertEqual(self.cli("init", "--apply"), 0)
        self.assertEqual(self.cli("run", "--apply", "--chunk", "200", "--max-ranges", "2"), 0)
        self.assertEqual(s.status(self.c)["verified_through"], 400)
        self.top = 900
        self.assertEqual(self.cli("run", "--apply", "--chunk", "150"), 0)
        self.assertEqual(self.scalar("SELECT count(*) FROM posts"), 900)
        self.assertEqual(s.status(self.c)["verified_through"], 900)
        self.assertEqual(self.scalar("SELECT sum(verified) FROM sync_ranges"), 900)
        self.assertEqual(self.cli("run", "--apply"), 0)
        self.assertEqual(self.scalar("SELECT local_count FROM tags WHERE name='common'"), 900)

    def test_rate_limit_spans_newest_pages_probes_retries_and_ranges(self):
        self.seed(250)
        self.missing = {1}
        def once(req, timeout):
            if not self.requests:
                self.requests.append((req.full_url, self.now))
                raise http_error(req.full_url, 429)
            return self.respond(req, timeout)
        self.http.side_effect = once
        self.assertEqual(self.cli("run", "--apply"), 0)
        self.assertEqual(len(self.requests), 6)
        for (_, start), (_, end) in zip(self.requests, self.requests[1:]):
            self.assertGreaterEqual(end-start, 0.35-1e-8)

    def test_dry_run_and_status(self):
        before = self.scalar("SELECT count(*) FROM sqlite_master")
        journal = self.scalar("PRAGMA journal_mode")
        for cmd in ["init", "plan", "status", "run", "history"]:
            self.assertEqual(self.cli(cmd), 0)
            self.assertEqual(self.scalar("SELECT count(*) FROM sqlite_master"), before)
            self.assertEqual(self.scalar("PRAGMA journal_mode"), journal)
        self.assertFalse(self.http.called)
        self.assertFalse(self.guard.called)

    def test_guard_before_schema_and_after_network(self):
        self.guard.side_effect = s.GuardError("paused")
        self.assertEqual(self.cli("init", "--apply"), 3)
        self.assertFalse(s.tables_present(self.c))
        self.guard.side_effect = None
        self.seed()
        def refuse_after_request(c):
            if self.requests:
                raise s.GuardError("changed while fetching")
        self.guard.side_effect = refuse_after_request
        with self.assertRaises(s.GuardError):
            s.process_range(self.c, 1, 400, self.client)
        self.check_pending()

    def test_lock_excludes_second_writer(self):
        with s.acquire_lock(self.db):
            self.assertEqual(self.cli("init", "--apply"), 4)
        self.assertEqual(self.cli("init", "--apply"), 0)

    def test_counter_repair_only_changes_counts(self):
        self.c.execute("INSERT INTO coverage VALUES(1,123456,70,1,0)")
        self.c.execute("INSERT INTO posts(id,tags,created_at) VALUES(70,'old',0)")
        with patch("sync._require_guard", side_effect=s.GuardError("pause")):
            with self.assertRaises(s.GuardError):
                reconcile_counts.repair(self.c)
        self.assertEqual(self.scalar("SELECT fetched FROM coverage"), 123456)
        reconcile_counts.repair(self.c)
        self.assertEqual(self.c.execute("SELECT fetched,last_id,complete FROM coverage").fetchone(),
                         (1, 70, 1))



    def test_actual_process_exit_before_commit(self):
        self.seed(2)
        # Kill a child after all statements including progress, but before the
        # driver's COMMIT. The next connection must see the original state.
        program = """
import os, sys, sync
from test_sync import post
sync._require_guard = lambda con: None
class Fixture:
    def scan(self, lo, hi):
        return {1: post(1)}
    def resolve(self, ids):
        return {}, {2}
c = sync.connect(sys.argv[1])
def crash(sql):
    if sql.strip() == 'COMMIT':
        os._exit(77)
c.set_trace_callback(crash)
sync.process_range(c, 1, 2, Fixture())
"""
        result = subprocess.run([sys.executable, "-B", "-c", program, str(self.db)],
                                cwd=Path(__file__).parent, timeout=15)
        self.assertEqual(result.returncode, 77)
        self.check_pending()
        self.assertEqual(s.status(self.c)["pending"], 1)
        self.assertEqual(self.scalar("SELECT count(*) FROM tags"), 0)
        self.assertEqual(s.process_range(self.c, 1, 2, self.client), (2, 0))

    def test_history_persists_cursor_only_after_complete_lookup(self):
        self.c.execute("INSERT INTO posts(id,tags,created_at) VALUES(3,'old',0)")
        s.initialize(self.c)
        self.http.side_effect = TimeoutError("fixture")
        self.assertEqual(self.cli("history", "--apply"), 1)
        self.assertEqual(s.status(self.c)["history_next"], 3)
        self.http.side_effect = self.respond
        self.assertEqual(self.cli("history", "--apply"), 0)
        self.assertEqual(self.scalar("SELECT count(*) FROM posts"), 3)

    def test_new_posts_across_band_boundary(self):
        self.c.execute("INSERT INTO posts(id,tags,created_at) VALUES(49999,'seed',0)")
        self.top = 50001
        s.initialize(self.c)
        self.assertEqual(self.cli("run", "--apply"), 0)
        self.assertEqual(self.c.execute(
            "SELECT band_lo,fetched,last_id,complete FROM coverage ORDER BY band_lo").fetchall(),
            [(1, 2, 49999, 0), (50001, 1, 50001, 0)])

    def test_planned_range_cannot_skip_an_unfinished_predecessor(self):
        s.initialize(self.c)
        s.plan_ranges(self.c, 2, 4)
        with self.assertRaisesRegex(s.SyncError, "Non-contiguous"):
            s.process_range(self.c, 3, 4, self.client)
        self.check_pending()

    def test_production_guard_exception_maps_to_exit_three(self):
        def refuse(c, path):
            raise RuntimeError("pause")
        import types
        self.guard.side_effect = self.original_guard
        with patch.dict(sys.modules, storageguard=types.SimpleNamespace(require_safe=refuse)):
            self.assertEqual(self.cli("init", "--apply"), 3)
        self.assertFalse(s.tables_present(self.c))


if __name__ == "__main__":
    unittest.main()
