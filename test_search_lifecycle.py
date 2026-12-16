"""Tiny WAL database regressions for materialisation and HTTP request cleanup."""
import contextlib
import http.client
import json
import pathlib
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

import app
import crawl
import search

HERE = pathlib.Path(__file__).resolve().parent
REAL_CONNECT = sqlite3.connect


class MaterialiseFailure(sqlite3.Connection):
    failed_after_temp_writes = False

    def execute(self, sql, parameters=()):
        if 'FROM _m ' in sql and 'JOIN posts' in sql:
            self.failed_after_temp_writes = self.in_transaction
            # Open the main database snapshot before simulating a query failure.
            super().execute('SELECT id FROM posts').fetchall()
            raise sqlite3.OperationalError('injected materialisation failure')
        return super().execute(sql, parameters)


class TrackedConnection(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.explicitly_closed = threading.Event()

    def close(self):
        super().close()
        self.explicitly_closed.set()


class StatsFailure(TrackedConnection):
    def execute(self, sql, parameters=()):
        if sql == 'SELECT count(*) FROM tags':
            raise sqlite3.OperationalError('injected statistics failure')
        return super().execute(sql, parameters)


class SearchLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='danbo-lifecycle-')
        self.addCleanup(self.temporary.cleanup)
        self.path = pathlib.Path(self.temporary.name) / 'tiny.sqlite3'
        self.writer = REAL_CONNECT(self.path, timeout=0.5, isolation_level=None)
        self.addCleanup(self.writer.close)
        for name in ('schema.sql', 'favorites.sql', 'follows.sql', 'cache.sql'):
            self.writer.executescript((HERE / name).read_text())
        self.writer.execute('PRAGMA wal_autocheckpoint=0')
        self.writer.executemany(
            'INSERT INTO posts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            [(1, 1700000001, None, 'png', 1, 1, 1, 'g', 10, 0, 0, 0, '', 'alpha shared'),
             (2, 1700000002, None, 'png', 1, 1, 1, 'g', 20, 0, 0, 0, '', 'beta shared'),
             (3, 1700000003, None, 'png', 1, 1, 1, 'g', 30, 0, 0, 0, '', 'alpha shared')])
        self.writer.executemany('INSERT INTO tags VALUES (?,0,?,?)',
                               [('alpha', 2, 2), ('beta', 1, 1), ('shared', 3, 3)])
        self.writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()

    def reader(self, factory=sqlite3.Connection):
        connection = REAL_CONNECT(self.path, timeout=0.5, factory=factory)
        self.addCleanup(connection.close)
        return connection

    def assert_writer_can_checkpoint(self):
        self.writer.execute('UPDATE posts SET score=score+1 WHERE id=1')
        wal = pathlib.Path(str(self.path) + '-wal')
        self.assertGreater(wal.stat().st_size, 0)
        busy, frames, checkpointed = self.writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        self.assertEqual((busy, frames, checkpointed), (0, 0, 0))
        self.assertEqual(wal.stat().st_size, 0)

    def test_materialised_search_releases_snapshot_with_reader_still_open(self):
        reader = self.reader()
        rows, _, strategy = search.search(reader, 'alpha', sort='score', limit=2)
        self.assertEqual(strategy, 'materialise')
        self.assertEqual([row[0] for row in rows], [3, 1])
        self.assertFalse(reader.in_transaction)
        self.assert_writer_can_checkpoint()
        self.assertEqual(reader.execute('SELECT score FROM posts WHERE id=1').fetchone()[0], 11)

    def test_materialised_query_failure_rolls_back_its_transaction(self):
        reader = self.reader(MaterialiseFailure)
        with self.assertRaisesRegex(sqlite3.OperationalError, 'injected materialisation'):
            search.search(reader, 'alpha', sort='score', limit=2)
        self.assertTrue(reader.failed_after_temp_writes)
        self.assertFalse(reader.in_transaction)
        self.assert_writer_can_checkpoint()

    def test_success_does_not_commit_callers_transaction(self):
        reader = self.reader()
        reader.execute('BEGIN')
        reader.execute('INSERT INTO favorites VALUES (1,123)')
        _, _, strategy = search.search(reader, 'alpha', sort='score', limit=2)
        self.assertEqual(strategy, 'materialise')
        self.assertTrue(reader.in_transaction)
        reader.rollback()
        self.assertEqual(self.writer.execute('SELECT count(*) FROM favorites').fetchone()[0], 0)

    def test_failure_preserves_callers_transaction_and_pending_changes(self):
        reader = self.reader(MaterialiseFailure)
        reader.execute('BEGIN')
        reader.execute('INSERT INTO favorites VALUES (1,123)')
        with self.assertRaisesRegex(sqlite3.OperationalError, 'injected materialisation'):
            search.search(reader, 'alpha', sort='score', limit=2)
        self.assertTrue(reader.in_transaction)
        self.assertEqual(reader.execute('SELECT count(*) FROM favorites').fetchone()[0], 1)
        reader.rollback()
        self.assertEqual(self.writer.execute('SELECT count(*) FROM favorites').fetchone()[0], 0)

    def test_app_connection_does_not_start_implicit_temp_transaction(self):
        with mock.patch.object(app, 'DB', str(self.path)):
            try:
                connection = app.db()
                connection.execute('CREATE TEMP TABLE request_temp(value)')
                connection.execute('INSERT INTO request_temp VALUES (1)')
                connection.execute('SELECT id FROM posts').fetchall()
                self.assertFalse(connection.in_transaction)
                self.assert_writer_can_checkpoint()
            finally:
                app.close_db()

    @contextlib.contextmanager
    def running_server(self):
        seen = []

        def tracked_connect(*args, **kwargs):
            kwargs['factory'] = TrackedConnection
            connection = REAL_CONNECT(*args, **kwargs)
            seen.append(connection)
            return connection

        with mock.patch.object(app, 'DB', str(self.path)), \
             mock.patch.object(app, 'TOKEN', ''), \
             mock.patch.object(app.sqlite3, 'connect', side_effect=tracked_connect):
            server = app.ThreadingHTTPServer(('127.0.0.1', 0), app.H)
            server.daemon_threads = True
            thread = threading.Thread(target=server.serve_forever,
                kwargs={'poll_interval': 0.01}, daemon=True)
            thread.start()
            client = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                yield client, seen
            finally:
                client.close()
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def fetch_search(self, client):
        client.request('GET', '/api/search?q=alpha&sort=score&n=10')
        response = client.getresponse()
        self.assertEqual(response.status, 200)
        return json.loads(response.read())

    def test_idle_keepalive_releases_connection_and_next_request_sees_writes(self):
        with self.running_server() as (client, seen):
            first = self.fetch_search(client)
            self.assertEqual(first['strategy'], 'materialise')
            self.assertEqual([row['id'] for row in first['posts']], [3, 1])
            socket = client.sock
            self.assertIsNotNone(socket)
            self.assertTrue(seen[0].explicitly_closed.wait(2), 'Request connection stayed open during keep-alive')
            self.writer.execute('UPDATE posts SET score=99 WHERE id=1')
            self.assert_writer_can_checkpoint()
            self.assertIs(client.sock, socket, 'Test must leave the HTTP socket open')
            second = self.fetch_search(client)
            self.assertIs(client.sock, socket, 'Second request unexpectedly reconnected')
            self.assertEqual(second['strategy'], 'materialise')
            self.assertEqual(second['posts'][0]['id'], 1)
            self.assertEqual(second['posts'][0]['score'], 100)
            self.assertEqual(len(seen), 2)
            self.assertIsNot(seen[0], seen[1])
            self.assertTrue(seen[1].explicitly_closed.wait(2))

    def test_request_exception_closes_explicit_transaction_while_socket_stays_open(self):
        def fail_search(connection, *args, **kwargs):
            connection.execute('BEGIN')
            connection.execute('SELECT id FROM posts').fetchall()
            raise RuntimeError('injected request failure')

        with self.running_server() as (client, seen):
            with mock.patch.object(app.S, 'search', side_effect=fail_search):
                result = self.fetch_search(client)
            self.assertEqual(result['strategy'], 'error')
            self.assertIn('injected request failure', result['error'])
            socket = client.sock
            self.assertTrue(seen[0].explicitly_closed.wait(2))
            self.assert_writer_can_checkpoint()
            self.assertIs(client.sock, socket)
            self.assertEqual(self.fetch_search(client)['strategy'], 'materialise')
            self.assertIs(client.sock, socket)

    def test_statistics_connection_closes_when_query_raises(self):
        seen = []

        def failing_connect(*args, **kwargs):
            kwargs['factory'] = StatsFailure
            connection = REAL_CONNECT(*args, **kwargs)
            seen.append(connection)
            return connection

        with mock.patch.object(app, 'DB', str(self.path)), \
             mock.patch.object(app.sqlite3, 'connect', side_effect=failing_connect):
            with self.assertRaisesRegex(sqlite3.OperationalError, 'injected statistics'):
                app.read_stats()
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].explicitly_closed.is_set())

    def test_keepalive_search_with_repeated_upserts_bounds_wal_and_preserves_fts(self):
        permission = threading.Semaphore(0)
        ready = threading.Event()
        stop = threading.Event()
        condition = threading.Condition()
        state = {'updates': 0, 'batches': 0, 'peak_wal': 0, 'errors': []}

        def write_updates():
            connection = None
            try:
                # Each SQLite connection belongs to its actual owning thread.
                connection = REAL_CONNECT(self.path, timeout=2, isolation_level=None)
                connection.execute('PRAGMA journal_mode=WAL')
                connection.execute('PRAGMA wal_autocheckpoint=1')
                connection.execute('PRAGMA recursive_triggers=OFF')
                ready.set()
                for number in range(40):
                    if number % 4 == 0 and not permission.acquire(timeout=5):
                        raise TimeoutError('HTTP request did not release the next writer batch')
                    if stop.is_set():
                        return
                    count = crawl.upsert(connection, [{
                        'id': 1, 'tag_string': 'alpha generation_' + str(number),
                        'score': 100 + number, 'rating': 'g'}])
                    if count != 1:
                        raise AssertionError('Existing-post UPSERT did not complete')
                    wal = pathlib.Path(str(self.path) + '-wal')
                    size = wal.stat().st_size if wal.exists() else 0
                    with condition:
                        state['updates'] += 1
                        state['peak_wal'] = max(state['peak_wal'], size)
                        if number % 4 == 3:
                            state['batches'] += 1
                        condition.notify_all()
                    # Allow the real request reader to interleave with each batch.
                    if stop.wait(0.002):
                        return
            except BaseException as error:
                with condition:
                    state['errors'].append(repr(error))
                    condition.notify_all()
            finally:
                ready.set()
                if connection is not None:
                    connection.close()

        with self.running_server() as (client, seen):
            self.assertEqual(self.fetch_search(client)['strategy'], 'materialise')
            socket = client.sock
            self.assertTrue(seen[-1].explicitly_closed.wait(2))
            thread = threading.Thread(target=write_updates, daemon=True)
            thread.start()
            try:
                self.assertTrue(ready.wait(3), 'Writer connection did not initialize')
                for batch in range(10):
                    permission.release()
                    result = self.fetch_search(client)
                    self.assertEqual(result['strategy'], 'materialise')
                    self.assertEqual({post['id'] for post in result['posts']}, {1, 3})
                    self.assertIs(client.sock, socket, 'Persistent HTTP socket reconnected')
                    self.assertTrue(seen[-1].explicitly_closed.wait(2))
                    with condition:
                        self.assertTrue(condition.wait_for(
                            lambda: state['batches'] >= batch + 1 or state['errors'], timeout=5),
                            'Concurrent writer batch stalled')
                        self.assertEqual(state['errors'], [])
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive(), 'Writer deadlocked after its last update')
                self.assertEqual(state['errors'], [])
                self.assertEqual(state['updates'], 40)
                # This fixture is only three posts; successful checkpoints keep
                # its WAL at tens of KiB rather than accumulating every update.
                self.assertLess(state['peak_wal'], 512 * 1024)
                final = self.fetch_search(client)
                self.assertIs(client.sock, socket)
                self.assertEqual(final['posts'][0]['id'], 1)
                self.assertEqual(final['posts'][0]['score'], 139)
                self.assertTrue(seen[-1].explicitly_closed.wait(2))
                self.assertEqual(self.writer.execute('SELECT count(*) FROM posts').fetchone()[0], 3)
                self.writer.execute('BEGIN IMMEDIATE')
                try:
                    self.writer.execute(
                        "INSERT INTO posts_fts(posts_fts,rank) VALUES('integrity-check',1)")
                finally:
                    self.writer.rollback()
                self.assertEqual(self.writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone(), (0, 0, 0))
                self.assertEqual(pathlib.Path(str(self.path) + '-wal').stat().st_size, 0)
            finally:
                stop.set()
                permission.release()
                thread.join(timeout=5)


if __name__ == '__main__':
    unittest.main(verbosity=2)
