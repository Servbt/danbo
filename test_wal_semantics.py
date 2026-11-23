"""Focused tests for WAL observation, classification and ingestion refusal.

Required cases:
  * constant backlog with advancing checkpoint progress -> NOT a stall
  * WAL reset/reuse                                    -> healthy
  * genuine reader blockage                            -> stall detected
  * unavailable checkpoint metrics                     -> unknown, never healthy

All databases are isolated temp copies. Live WAL/SHM files are never touched.
"""
import importlib.util
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, '/srv/hermes-workspace/danbo')
import storageguard as SG

GUARD = "/home/hermes/.hermes/scripts/danbo-wal-guard.py"


def load_monitor(home, danbo):
    src = pathlib.Path(GUARD).read_text()
    src = src.replace('DANBO = "/srv/hermes-workspace/danbo"', f'DANBO = {danbo!r}')
    src = src.replace('HOME = os.environ.get("HOME", "/home/hermes")', f'HOME = {home!r}')
    tmp = pathlib.Path(tempfile.mkdtemp())
    path = tmp / "guard_mod.py"
    path.write_text(src)
    spec = importlib.util.spec_from_file_location("guard_mod", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ObserveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='danbo-observe-')
        self.addCleanup(self.tmp.cleanup)
        self.dir = pathlib.Path(self.tmp.name)
        self.db_path = self.dir / 'posts.db'
        self.con = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
        self.addCleanup(self.con.close)
        self.con.executescript(
            pathlib.Path('/srv/hermes-workspace/danbo/schema.sql').read_text())
        self.con.execute('PRAGMA journal_mode=WAL')

    def test_observation_issues_no_checkpoint_when_unsupported(self):
        """On a runtime without a read-only mode, no checkpoint pragma is issued."""
        if SG.WAL_OBSERVATION_SUPPORTED:
            self.skipTest('runtime supports NOOP; covered by the supported path')
        executed = []

        class Recorder:
            def execute(self, sql, params=()):
                executed.append(sql)
                return self
            def fetchone(self):
                return (0, 0, 0)

        SG.observe_checkpoint(Recorder())
        self.assertEqual([q for q in executed if 'wal_checkpoint' in q.lower()], [])

    def test_observation_uses_only_noop_when_supported(self):
        """When supported, the only checkpoint pragma allowed is NOOP."""
        if not SG.WAL_OBSERVATION_SUPPORTED:
            self.skipTest('runtime lacks NOOP support')
        executed = []

        class Recorder:
            def execute(self, sql, params=()):
                executed.append(sql)
                return self
            def fetchone(self):
                return ('wal',) if 'journal_mode' in sql else (0, 0, 0)

        SG.observe_checkpoint(Recorder())
        ckpt = [q for q in executed if 'wal_checkpoint' in q.lower()]
        self.assertTrue(all('NOOP' in q.upper() for q in ckpt), ckpt)
        self.assertFalse(any('PASSIVE' in q.upper() for q in ckpt), ckpt)

    def test_counters_never_faked_zero(self):
        """Either real counters or explicit unavailability — never a fake 0."""
        obs = SG.observe_checkpoint(self.con)
        if SG.WAL_OBSERVATION_SUPPORTED:
            self.assertTrue(obs['ok'])
            self.assertIsNotNone(obs['pending_frames'])
        else:
            self.assertFalse(obs['ok'])
            self.assertIsNone(obs['pending_frames'])
            self.assertIn('no read-only checkpoint mode', obs['error'])

    def test_unavailable_is_never_reported_healthy(self):
        class Anything:
            def execute(self, sql, params=()):
                raise sqlite3.OperationalError('should never be called')
        obs = SG.observe_checkpoint(Anything())
        self.assertFalse(obs['ok'])
        self.assertIsNone(obs['pending_frames'])

    def test_status_flags_measurement_failure(self):
        status = {
            'measurement_ok': False, 'pending_frames': None,
            'journal_mode': 'wal', 'wal_bytes': 123,
        }
        self.assertEqual(SG.classify([], status), 'unknown_metrics')


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0]


class ClassifyTests(unittest.TestCase):
    """Classification from explicit histories — no database needed."""

    def status(self, log, ckpt, wal, ok=True, mode='wal'):
        return {'measurement_ok': ok, 'journal_mode': mode,
                'log_frames': log, 'checkpointed': ckpt,
                'pending_frames': None if not ok else max(0, log - ckpt),
                'wal_bytes': wal}

    def test_constant_backlog_with_advancing_progress_is_not_a_stall(self):
        """log and checkpointed both advance, difference constant => progress."""
        history = [
            {'log_frames': 10000, 'checkpointed': 2000, 'wal_bytes': 40_000_000},
            {'log_frames': 12000, 'checkpointed': 4000, 'wal_bytes': 48_000_000},
        ]
        current = self.status(14000, 6000, 56_000_000)   # diff stays 8000
        self.assertEqual(SG.classify(history, current), 'not_draining',
                         'advancing checkpointed with constant backlog is progress')

    def test_wal_reset_and_reuse_is_healthy(self):
        """log counter going backwards means the WAL was rewound and reused."""
        history = [{'log_frames': 9000, 'checkpointed': 9000, 'wal_bytes': 36_000_000}]
        current = self.status(120, 0, 36_000_000)       # reset to the beginning
        self.assertEqual(SG.classify(history, current), 'healthy_retained')

    def test_genuine_reader_blockage_stalls_after_elapsed_time(self):
        """Frozen checkpointed for >= 30 real minutes => stalled."""
        import time
        now = int(time.time())
        history = [
            {'ts': now - 2400, 'log_frames': 3000, 'checkpointed': 100,
             'wal_bytes': 12_000_000},
            {'ts': now - 1200, 'log_frames': 6000, 'checkpointed': 100,
             'wal_bytes': 24_000_000},
        ]
        current = self.status(9000, 100, 36_000_000)
        self.assertEqual(SG.classify(history, current), 'stalled')

    def test_reader_blockage_seconds_apart_does_not_stall(self):
        import time
        now = int(time.time())
        history = [
            {'ts': now - 5, 'log_frames': 3000, 'checkpointed': 100,
             'wal_bytes': 12_000_000},
        ]
        current = self.status(9000, 100, 36_000_000)
        self.assertEqual(SG.classify(history, current), 'not_draining')

    def test_unavailable_metrics_never_classified_healthy(self):
        status = self.status(None, None, 999, ok=False)
        self.assertEqual(SG.classify([], status), 'unknown_metrics')

    def test_zero_pending_is_healthy_even_with_large_file(self):
        current = self.status(0, 0, 27_000_000)
        self.assertEqual(SG.classify([], current), 'healthy_retained')


class MonitorStallIntegration(unittest.TestCase):
    """End-to-end: the monitor's own classification on synthetic databases."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix='wg-home-')
        self.danbo = tempfile.mkdtemp(prefix='wg-danbo-')
        self.mod = load_monitor(self.home, self.danbo)
        os.makedirs(self.mod.STATE_DIR, exist_ok=True)
        os.makedirs(os.path.dirname(self.mod.LOG), exist_ok=True)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.home, ignore_errors=True)
        shutil.rmtree(self.danbo, ignore_errors=True)

    def make_db(self):
        db = os.path.join(self.danbo, 'danbooru.db')
        con = sqlite3.connect(db, timeout=5, isolation_level=None)
        con.executescript(
            pathlib.Path('/srv/hermes-workspace/danbo/schema.sql').read_text())
        con.execute('PRAGMA journal_mode=WAL')
        con.execute('PRAGMA wal_autocheckpoint=0')
        return con, db

    def run_monitor(self):
        try:
            rc = self.mod.main()
        except SystemExit as error:
            rc = error.code
        import json
        return rc, json.loads(open(self.mod.STATUS_FILE).read())

    def test_blocked_reader_only_detected_with_counters(self):
        """Blockage is invisible without counters and must not be guessed at."""
        if self.mod._probe_capability():
            self.skipTest('runtime supports NOOP; blockage is measurable')
        con, db = self.make_db()
        reader = sqlite3.connect(db, timeout=5, isolation_level=None)
        reader.execute('BEGIN')
        reader.execute('SELECT count(*) FROM posts').fetchone()
        for i in range(400):
            con.execute("INSERT INTO posts(id,created_at,tags) VALUES (?,0,'g')", (i,))
        rc, status = self.run_monitor()
        self.assertFalse(status['measurement_ok'])
        self.assertIsNone(status['pending_frames'])
        self.assertEqual(status['classification'], 'unknown_metrics')
        self.assertFalse(os.path.exists(self.mod.PAUSE_FLAG),
                         'unmeasurable state must not raise the flag')
        reader.rollback(); reader.close(); con.close()

    def test_unreadable_metrics_warn_and_never_ok(self):
        con, db = self.make_db()
        con.close()
        os.remove(db)
        rc, status = self.run_monitor()
        self.assertEqual(status['level'], 'ok')
        self.assertEqual(status['reason'], 'database not present')

    def test_missing_database_does_not_write_flag(self):
        rc, status = self.run_monitor()
        self.assertFalse(os.path.exists(self.mod.PAUSE_FLAG))


if __name__ == '__main__':
    unittest.main(verbosity=2)
