"""Corrected tests: NOOP capability gating + elapsed-time stall detection.

Two corrections are locked in here:

1. NOOP is NOT supported on SQLite 3.45.1 (verified: unrecognised mode strings
   default to PASSIVE). The observation path must therefore report counters as
   UNAVAILABLE and must never silently call PASSIVE.

2. A stall requires the documented minimum ELAPSED TIME (30 minutes), not a
   sample count — the ingestion guard can sample seconds apart.

All databases are isolated temp copies. Live WAL/SHM files are never touched.
"""
import importlib.util
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, '/srv/hermes-workspace/danbo')
import storageguard as SG

GUARD = "/home/hermes/.hermes/scripts/danbo-wal-guard.py"
SCHEMA = "/srv/hermes-workspace/danbo/schema.sql"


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


class NoopUnsupportedTests(unittest.TestCase):
    """The observation path must be disabled, not silently degraded."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='danbo-noop-')
        self.addCleanup(self.tmp.cleanup)
        self.db_path = pathlib.Path(self.tmp.name) / 'c.db'
        self.con = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
        self.addCleanup(self.con.close)
        self.con.executescript(pathlib.Path(SCHEMA).read_text())
        self.con.execute('PRAGMA journal_mode=WAL')

    def test_observation_reports_consistently(self):
        """Unsupported -> unavailable; supported -> real counters. Never fake."""
        obs = SG.observe_checkpoint(self.con)
        if SG.WAL_OBSERVATION_SUPPORTED:
            self.assertTrue(obs['ok'])
            self.assertIsNotNone(obs['pending_frames'])
        else:
            self.assertFalse(obs['ok'])
            self.assertIsNone(obs['pending_frames'])
            self.assertIn('no read-only checkpoint mode', obs['error'])

    def test_observation_never_issues_a_mutating_checkpoint(self):
        """Observation may use NOOP only; PASSIVE/FULL/RESTART/TRUNCATE banned."""
        executed = []

        class Recorder:
            def execute(self, sql, params=()):
                executed.append(sql)
                return self
            def fetchone(self):
                return ('wal',) if 'journal_mode' in sql else (0, 0, 0)

        SG.observe_checkpoint(Recorder())
        calls = [s.upper() for s in executed if 'wal_checkpoint' in s.lower()]
        for mutating in ('PASSIVE', 'FULL', 'RESTART', 'TRUNCATE'):
            self.assertFalse(any(mutating in c and 'NOOP' not in c for c in calls),
                             f'observation must not use {mutating}: {calls}')

    def test_wal_status_never_fakes_health(self):
        status = SG.wal_status(self.con, str(self.tmp.name))
        if SG.WAL_OBSERVATION_SUPPORTED:
            self.assertTrue(status['measurement_ok'])
            self.assertIsNotNone(status['pending_frames'])
        else:
            self.assertFalse(status['measurement_ok'])
            self.assertIsNone(status['pending_frames'])
            self.assertIsNone(status['retained_only'])

    def test_classify_never_reports_healthy_without_counters(self):
        if SG.WAL_OBSERVATION_SUPPORTED:
            self.skipTest('counters are readable on this runtime')
        status = SG.wal_status(self.con, str(self.tmp.name))
        self.assertEqual(SG.classify([], status), 'unknown_metrics')

    def test_free_space_floor_still_enforced(self):
        orig = SG.MIN_FREE_GIB
        SG.MIN_FREE_GIB = 10 ** 6
        try:
            reason = SG.refuse_reason(self.con, str(self.tmp.name))
            self.assertIsNotNone(reason)
            self.assertIn('free space', reason)
        finally:
            SG.MIN_FREE_GIB = orig

    def test_pause_flag_still_enforced(self):
        orig_dir = SG._runtime_dir
        SG._runtime_dir = str(self.tmp.name)
        try:
            (pathlib.Path(self.tmp.name) / SG.PAUSE_FLAG).write_text('stop')
            reason = SG.refuse_reason(self.con)
            self.assertIsNotNone(reason)
            self.assertIn('pause flag present', reason)
        finally:
            SG._runtime_dir = orig_dir


class ElapsedStallTests(unittest.TestCase):
    """A stall needs STALL_MINUTES of real elapsed time, not N samples."""

    def status(self, log, ckpt, pending=None):
        p = max(0, log - ckpt) if pending is None else pending
        return {'measurement_ok': True, 'journal_mode': 'wal',
                'log_frames': log, 'checkpointed': ckpt,
                'pending_frames': p, 'wal_bytes': 1_000_000}

    def sample(self, ckpt, log, seconds_ago):
        return {'ts': int(time.time()) - seconds_ago,
                'checkpointed': ckpt, 'log_frames': log, 'wal_bytes': 1_000_000}

    def test_two_samples_seconds_apart_do_not_stall(self):
        history = [self.sample(100, 9000, 4), self.sample(100, 9000, 2)]
        current = self.status(9000, 100)
        self.assertEqual(SG.classify(history, current), 'not_draining',
                         'seconds apart is not 30 minutes')

    def test_many_samples_within_30_minutes_do_not_stall(self):
        history = [self.sample(100, 9000, s) for s in (600, 480, 360, 240, 120, 60)]
        current = self.status(9000, 100)
        self.assertEqual(SG.classify(history, current), 'not_draining',
                         '10 minutes total is below the 30-minute bar')

    def test_sustained_blockage_beyond_30_minutes_stalls(self):
        history = [self.sample(100, 9000, 2400), self.sample(100, 9000, 1800)]
        current = self.status(9000, 100)
        self.assertEqual(SG.classify(history, current), 'stalled')

    def test_progress_resets_the_clock(self):
        # recent advance means the clock restarts even if an old sample is stale
        history = [self.sample(100, 9000, 3000), self.sample(150, 9000, 60)]
        current = self.status(9000, 150)
        self.assertEqual(SG.classify(history, current), 'not_draining',
                         'a recent advance must not be called a stall')

    def test_wal_reset_counts_as_healthy(self):
        history = [self.sample(5000, 9000, 3000)]
        current = self.status(120, 0)
        self.assertEqual(SG.classify(history, current), 'healthy_retained')

    def test_unavailable_counters_are_unknown(self):
        status = {'measurement_ok': False, 'pending_frames': None,
                  'journal_mode': 'wal', 'log_frames': None,
                  'checkpointed': None, 'wal_bytes': 99}
        self.assertEqual(SG.classify([], status), 'unknown_metrics')

    def test_stall_minutes_is_30(self):
        self.assertEqual(SG.STALL_MINUTES, 30,
                         'documented minimum stall duration must be 30 minutes')


class MonitorElapsedStallTests(unittest.TestCase):
    """End-to-end through the monitor's own classification."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix='wg-home-')
        self.danbo = tempfile.mkdtemp(prefix='wg-danbo-')
        self.mod = load_monitor(self.home, self.danbo)
        os.makedirs(self.mod.STATE_DIR, exist_ok=True)
        os.makedirs(os.path.dirname(self.mod.LOG), exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)
        shutil.rmtree(self.danbo, ignore_errors=True)

    def test_monitor_stall_minutes_constant(self):
        self.assertEqual(self.mod.STALL_MINUTES, 30)
        self.assertFalse(hasattr(self.mod, 'STALL_SAMPLES'),
                         'sample-count stall must be gone')

    def test_monitor_only_uses_noop_when_supported(self):
        """The monitor may call NOOP only; mutating modes are always banned."""
        src = pathlib.Path(GUARD).read_text()
        body = src.split('def observe(con):')[1].split('def measure(')[0]
        for mutating in ('PASSIVE', 'FULL', 'RESTART', 'TRUNCATE'):
            self.assertNotIn(f'wal_checkpoint({mutating})', body.upper(),
                             f'monitor must never issue {mutating} checkpoints')
        if 'wal_checkpoint(NOOP)' in body:
            # NOOP is only reached behind the capability flag
            self.assertIn('WAL_OBSERVATION_SUPPORTED', body,
                          'NOOP must be gated on the capability probe')

    def test_seconds_apart_samples_do_not_raise_flag(self):
        mod = self.mod
        history = [
            {'ts': int(time.time()) - 4, 'checkpointed': 100,
             'log_frames': 9000, 'wal_bytes': 1_000_000},
            {'ts': int(time.time()) - 2, 'checkpointed': 100,
             'log_frames': 9000, 'wal_bytes': 1_000_000},
        ]
        current = {'measurement_ok': True, 'journal_mode': 'wal',
                   'log_frames': 9000, 'checkpointed': 100,
                   'pending_frames': 8900, 'wal_bytes': 1_000_000}
        self.assertEqual(mod.classification(current, history), 'not_draining')

    def test_sustained_blockage_stalls(self):
        mod = self.mod
        history = [{'ts': int(time.time()) - 2400, 'checkpointed': 100,
                    'log_frames': 9000, 'wal_bytes': 1_000_000}]
        current = {'measurement_ok': True, 'journal_mode': 'wal',
                   'log_frames': 9000, 'checkpointed': 100,
                   'pending_frames': 8900, 'wal_bytes': 1_000_000}
        self.assertEqual(mod.classification(current, history), 'stalled')


if __name__ == '__main__':
    unittest.main(verbosity=2)
