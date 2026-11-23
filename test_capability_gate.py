"""Tests for capability-gated WAL observation.

Observation must enable itself ONLY when the runtime probe passes, must never
fall back to PASSIVE, and must behave correctly on both the system runtime
(3.45.1, unsupported) and the staged runtime (3.54.1, supported).

All databases are isolated temp copies.
"""
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, '/srv/hermes-workspace/danbo')
import storageguard as SG

STAGED_LIB = '/srv/hermes-workspace/danbo-runtime/dist/sqlite-3541/lib'
SCHEMA = '/srv/hermes-workspace/danbo/schema.sql'


class CapabilityProbeTests(unittest.TestCase):
    def test_probe_returns_tuple_with_detail(self):
        ok, detail = SG._CAP_OK, SG._CAP_DETAIL
        self.assertIsInstance(ok, bool)
        self.assertIsInstance(detail, str)
        self.assertTrue(detail, 'capability detail must never be empty')

    def test_probe_does_not_touch_production(self):
        """The probe must create only temp files."""
        import walcapability
        before = os.stat('/srv/hermes-workspace/danbo/danbooru.db')
        walcapability._cache.clear()
        walcapability.supported()
        after = os.stat('/srv/hermes-workspace/danbo/danbooru.db')
        self.assertEqual(before.st_size, after.st_size)
        self.assertEqual(before.st_mtime, after.st_mtime)


class UnsupportedRuntimeTests(unittest.TestCase):
    """Behaviour when the runtime has no read-only checkpoint mode."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cap-unsup-')
        self.addCleanup(self.tmp.cleanup)
        self.db = pathlib.Path(self.tmp.name) / 'c.db'
        self.con = sqlite3.connect(self.db, timeout=5, isolation_level=None)
        self.addCleanup(self.con.close)
        self.con.executescript(pathlib.Path(SCHEMA).read_text())
        self.con.execute('PRAGMA journal_mode=WAL')
        self._saved = SG.WAL_OBSERVATION_SUPPORTED
        SG.WAL_OBSERVATION_SUPPORTED = False

    def tearDown(self):
        SG.WAL_OBSERVATION_SUPPORTED = self._saved

    def test_reports_unavailable_not_zero(self):
        obs = SG.observe_checkpoint(self.con)
        self.assertFalse(obs['ok'])
        self.assertIsNone(obs['pending_frames'])

    def test_issues_no_checkpoint_pragma(self):
        executed = []

        class Recorder:
            def execute(self, sql, params=()):
                executed.append(sql)
                return self
            def fetchone(self):
                return (0, 0, 0)

        SG.observe_checkpoint(Recorder())
        self.assertEqual([q for q in executed if 'wal_checkpoint' in q.lower()], [])

    def test_status_is_unknown(self):
        status = SG.wal_status(self.con, str(self.tmp.name))
        self.assertFalse(status['measurement_ok'])
        self.assertIsNone(status['retained_only'])
        self.assertEqual(SG.classify([], status), 'unknown_metrics')


@unittest.skipUnless(os.path.isdir(STAGED_LIB), 'staged runtime not built')
class SupportedRuntimeTests(unittest.TestCase):
    """Behaviour on the staged 3.54.1 runtime (run via subprocess with LD_LIBRARY_PATH)."""

    def run_child(self, code):
        env = dict(os.environ)
        env['LD_LIBRARY_PATH'] = STAGED_LIB
        return subprocess.run([sys.executable, '-c', code], capture_output=True,
                              text=True, env=env, timeout=120,
                              cwd='/srv/hermes-workspace/danbo')

    def test_probe_passes_on_staged_runtime(self):
        code = (
            "import sys; sys.path.insert(0,'/srv/hermes-workspace/danbo');"
            "import walcapability as w;"
            "ok, d = w.supported();"
            "print('OK', ok); print('DETAIL', d)"
        )
        out = self.run_child(code)
        self.assertIn('OK True', out.stdout, out.stdout + out.stderr)

    def test_observation_works_and_is_read_only(self):
        code = r'''
import sys, sqlite3, tempfile, pathlib
sys.path.insert(0, '/srv/hermes-workspace/danbo')
import storageguard as SG
assert SG.WAL_OBSERVATION_SUPPORTED is True, SG.CAPABILITY_DETAIL
tmp = tempfile.TemporaryDirectory()
db = pathlib.Path(tmp.name) / 'c.db'
con = sqlite3.connect(db, timeout=10, isolation_level=None)
con.executescript(pathlib.Path('/srv/hermes-workspace/danbo/schema.sql').read_text())
con.execute('PRAGMA journal_mode=WAL')
con.execute('PRAGMA wal_autocheckpoint=0')
con.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
for i in range(300):
    con.execute("INSERT INTO posts(id,created_at,tags) VALUES (?,0,'x')", (i,))
obs = SG.observe_checkpoint(con)
print('MEASUREMENT_OK', obs['ok'])
print('PENDING', obs['pending_frames'])
print('CHECKPOINTED', obs['checkpointed'])
'''
        out = self.run_child(code)
        self.assertIn('MEASUREMENT_OK True', out.stdout, out.stdout + out.stderr)
        self.assertNotIn('PENDING 0\n', out.stdout,
                         'NOOP must leave frames pending, not bake them')

    def test_wal_ceiling_enforced_when_supported(self):
        """Enforcement is on WAL bytes now, not a frame count."""
        code = r'''
import sys, sqlite3, tempfile, pathlib
sys.path.insert(0, '/srv/hermes-workspace/danbo')
import storageguard as SG
SG.WAL_CEILING_MB = 0.000001   # any real WAL exceeds this
tmp = tempfile.TemporaryDirectory()
db = pathlib.Path(tmp.name) / 'c.db'
con = sqlite3.connect(db, timeout=10, isolation_level=None)
con.executescript(pathlib.Path('/srv/hermes-workspace/danbo/schema.sql').read_text())
con.execute('PRAGMA journal_mode=WAL')
con.execute('PRAGMA wal_autocheckpoint=0')
reader = sqlite3.connect(db, timeout=5, isolation_level=None)
reader.execute('BEGIN'); reader.execute('SELECT count(*) FROM posts').fetchone()
for i in range(200):
    con.execute("INSERT INTO posts(id,created_at,tags) VALUES (?,0,'x')", (i,))
reason = SG.refuse_reason(con, str(db))
print('REASON', reason)
reader.rollback()
'''
        out = self.run_child(code)
        self.assertIn('growth ceiling', out.stdout or '',
                      'WAL byte ceiling must apply when counters are readable: '
                      + out.stdout + out.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
