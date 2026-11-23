"""Isolated tests for the ingestion storage guard.

Never touches the live Danbo database. Every case builds its own temp database
and its own temp runtime directory.

Note on WAL semantics (learned the hard way): PRAGMA wal_checkpoint(PASSIVE)
returns (busy, log, checkpointed). When nothing blocks it, SQLite bakes the
frames immediately and log == checkpointed, so `pending` reads 0 even though the
WAL file is megabytes. That is CORRECT — the file is retained space, not work.
Pending work only exists while a reader/backup holds an older snapshot.
"""
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, '/srv/hermes-workspace/danbo')

import crawl
import storageguard as SG


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='danbo-guard-')
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.db_path = self.dir / 'posts.db'
        self.db = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript(
            pathlib.Path('/srv/hermes-workspace/danbo/schema.sql').read_text())
        self.db.execute('PRAGMA journal_mode=WAL')
        self._orig_dir = SG._runtime_dir
        SG._runtime_dir = str(self.dir)

    def tearDown(self):
        SG._runtime_dir = self._orig_dir

    def post(self, pid, tags='alpha'):
        return {'id': pid, 'tag_string': tags, 'rating': 'g'}

    def blocking_reader(self):
        """A reader holding an old snapshot: this is what makes frames pending."""
        r = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
        r.execute('BEGIN')
        r.execute('SELECT count(*) FROM posts').fetchone()
        self.addCleanup(lambda: (r.rollback(), r.close()))
        return r

    # --- 1. both ingestion entrypoints refuse unsafe writes ---------------
    def test_crawl_upsert_refuses_when_pause_flag_present(self):
        (self.dir / SG.PAUSE_FLAG).write_text('test pause')
        with self.assertRaises(SG.StorageGuardError):
            crawl.upsert(self.db, [self.post(1)])
        self.assertEqual(self.db.execute('SELECT count(*) FROM posts').fetchone()[0], 0)
        self.assertFalse(self.db.in_transaction)

    def test_topup_entrypoint_inherits_guard_via_crawl_upsert(self):
        src = pathlib.Path('/srv/hermes-workspace/danbo/topup.py').read_text()
        self.assertIn('crawl.upsert', src)
        self.assertNotIn('INSERT INTO posts', src)
        (self.dir / SG.PAUSE_FLAG).write_text('test pause')
        with self.assertRaises(SG.StorageGuardError):
            crawl.upsert(self.db, [self.post(2)])

    def test_topup_main_refuses_under_flag_via_direct_execution(self):
        """Real main/upsert refusal, with a temp DB and no outbound network."""
        import subprocess
        import textwrap
        (self.dir / SG.PAUSE_FLAG).write_text('pause for subprocess test')
        script = textwrap.dedent(f"""
            import os, pathlib, socket, sqlite3, sys, urllib.request
            db_path = pathlib.Path({str(self.db_path)!r}).resolve()
            os.environ['DANBO_DB'] = str(db_path)
            sys.path.insert(0, '/srv/hermes-workspace/danbo')
            import storageguard as SG
            SG._runtime_dir = {str(self.dir)!r}
            import topup, crawl
            assert pathlib.Path(crawl._db_path).resolve() == db_path
            assert pathlib.Path(topup.DB).resolve() == db_path

            # Only the already-created test database may be opened by main.
            # Install this after imports: the capability probe has its own
            # isolated temporary database and has already completed.
            connections = []
            real_connect = sqlite3.connect
            def temp_only_connect(database, *args, **kwargs):
                assert pathlib.Path(os.fspath(database)).resolve() == db_path, database
                con = real_connect(database, *args, **kwargs)
                connections.append(con)
                return con
            sqlite3.connect = temp_only_connect

            network_calls = []
            def forbid_network(*args, **kwargs):
                network_calls.append(repr(args))
                raise AssertionError('outbound network forbidden in guard test')
            urllib.request.urlopen = forbid_network
            socket.create_connection = forbid_network
            socket.getaddrinfo = forbid_network
            socket.socket.connect = forbid_network
            socket.socket.connect_ex = forbid_network

            calls = []
            def newest_remote():
                calls.append('head')
                return 101
            def fetch_range(lo, hi):
                assert (lo, hi) == (0, 101), (lo, hi)
                calls.append('batch')
                return [{{'id': 101, 'tag_string': 'isolated', 'rating': 'g'}}]
            topup.newest_remote = newest_remote
            crawl.fetch_range = fetch_range

            refused = False
            try:
                try:
                    topup.main()
                except SG.StorageGuardError as error:
                    refused = True
                    print('REFUSED', error)
                assert refused, 'real topup.main did not refuse the batch'
                assert calls == ['head', 'batch'], calls
                assert network_calls == [], network_calls
                assert len(connections) == 1, len(connections)
                assert connections[0].total_changes == 0
                assert not connections[0].in_transaction
                assert connections[0].execute('SELECT count(*) FROM posts').fetchone()[0] == 0
                print('ISOLATED_ZERO_WRITES_ZERO_NETWORK')
            finally:
                for con in connections:
                    con.close()
        """)
        out = subprocess.run([sys.executable, '-c', script], capture_output=True,
                             text=True, timeout=90,
                             cwd='/srv/hermes-workspace/danbo')
        combined = out.stdout + out.stderr
        self.assertEqual(out.returncode, 0, combined)
        self.assertIn('REFUSED', combined,
                      'topup.main must raise StorageGuardError under the flag: ' + combined)
        self.assertIn('ISOLATED_ZERO_WRITES_ZERO_NETWORK', combined)
        self.assertEqual(self.db.execute('SELECT count(*) FROM posts').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM posts_fts_docsize').fetchone()[0], 0)
        self.assertFalse(self.db.in_transaction)

    def test_refusal_preserves_resumability_and_atomicity(self):
        self.assertEqual(crawl.upsert(self.db, [self.post(1, 'before')]), 1)
        (self.dir / SG.PAUSE_FLAG).write_text('test pause')
        with self.assertRaises(SG.StorageGuardError):
            crawl.upsert(self.db, [self.post(1, 'after'), self.post(2, 'new')])
        self.assertEqual(
            self.db.execute('SELECT tags FROM posts WHERE id=1').fetchone()[0], 'before')
        self.assertEqual(self.db.execute('SELECT count(*) FROM posts').fetchone()[0], 1)
        (self.dir / SG.PAUSE_FLAG).unlink()
        self.assertEqual(
            crawl.upsert(self.db, [self.post(1, 'after'), self.post(2, 'new')]), 2)
        self.assertEqual(self.db.execute('SELECT count(*) FROM posts').fetchone()[0], 2)

    def test_low_free_space_refuses(self):
        orig = SG.MIN_FREE_GIB
        SG.MIN_FREE_GIB = 10 ** 6
        try:
            with self.assertRaises(SG.StorageGuardError) as ctx:
                crawl.upsert(self.db, [self.post(3)])
            self.assertIn('free space', str(ctx.exception))
        finally:
            SG.MIN_FREE_GIB = orig
        self.assertEqual(self.db.execute('SELECT count(*) FROM posts').fetchone()[0], 0)

    def test_pending_frame_rule_not_applied_without_counters(self):
        """Counters are unreadable on this runtime, so that rule is skipped.

        An unavailable measurement must not be treated as a refusal (that would
        block work on a monitoring failure) nor as a pass it cannot prove.
        """
        if SG.WAL_OBSERVATION_SUPPORTED:
            self.skipTest('counters are readable on this runtime')
        self.db.execute('PRAGMA wal_autocheckpoint=0')
        reader = self.blocking_reader()
        for i in range(300):
            self.db.execute(
                "INSERT INTO posts(id,created_at,tags) VALUES (?,0,'grow')", (i,))
        status = SG.wal_status(self.db, str(self.db_path))
        self.assertIsNone(status['pending_frames'])
        self.assertFalse(status['measurement_ok'])
        SG.MAX_PENDING_FRAMES = 0
        try:
            # no refusal from the pending rule because it cannot be evaluated
            reason = SG.refuse_reason(self.db, str(self.dir))
            self.assertIsNone(reason)
        finally:
            SG.MAX_PENDING_FRAMES = 20000
        reader.rollback()

    # --- 2. retained-but-healthy WAL is not a stall -----------------------
    def test_wal_metrics_never_faked_zero(self):
        """Metrics are real counters or explicit None — never a fake 0."""
        self.db.execute('PRAGMA wal_autocheckpoint=0')
        for i in range(50):
            self.db.execute(
                "INSERT INTO posts(id,created_at,tags) VALUES (?,0,'filler')", (i,))
        status = SG.wal_status(self.db, str(self.db_path))
        self.assertGreater(status['wal_bytes'], 0, 'WAL file should have grown')
        if SG.WAL_OBSERVATION_SUPPORTED:
            self.assertTrue(status['measurement_ok'])
            self.assertIsNotNone(status['pending_frames'])
        else:
            self.assertFalse(status['measurement_ok'])
            self.assertIsNone(status['pending_frames'])
            self.assertIsNone(status['retained_only'],
                              'retained state cannot be claimed without counters')
        self.assertIsNone(SG.refuse_reason(self.db, str(self.dir)),
                          'unavailable metrics must not trigger refusal')

    def test_reader_blockage_measurable_only_with_counters(self):
        """Blockage is visible only when the runtime exposes counters."""
        self.db.execute('PRAGMA wal_autocheckpoint=0')
        reader = self.blocking_reader()
        for i in range(200):
            self.db.execute(
                "INSERT INTO posts(id,created_at,tags) VALUES (?,0,'post')", (i,))
        blocked = SG.wal_status(self.db, str(self.db_path))
        if SG.WAL_OBSERVATION_SUPPORTED:
            self.assertTrue(blocked['measurement_ok'])
            self.assertGreater(blocked['pending_frames'], 0,
                               'a blocking reader must leave pending frames')
        else:
            self.assertFalse(blocked['measurement_ok'])
            self.assertIsNone(blocked['pending_frames'])
        reader.rollback()

    def test_healthy_small_wal_does_not_refuse(self):
        crawl.upsert(self.db, [self.post(5)])
        self.assertIsNone(SG.refuse_reason(self.db, str(self.dir)))

    # --- 3. flag state is filesystem, survives restart --------------------
    def test_pause_flag_survives_restart(self):
        flag = self.dir / SG.PAUSE_FLAG
        flag.write_text('persisted')
        self.assertIsNotNone(SG.refuse_reason(self.db, str(self.dir)))
        import subprocess
        code = (f"import os;print('present' if os.path.exists({str(flag)!r}) else 'gone')")
        out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
        self.assertIn('present', out.stdout)
        flag.unlink()
        self.assertFalse(flag.exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
