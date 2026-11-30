"""Disposable, atomic derived history cache. Retained evidence remains authoritative.

JSON and zlib only: cache files are never executable deserialization formats.
Readers keep their SQLite connection to the old inode across atomic replacement,
so open row/detail snapshots cannot accidentally mix generations.
"""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import uuid
import zlib


def encoded(value):
    return json.dumps(value, separators=(',', ':')).encode()


def checksum(body):
    return hashlib.sha256(body).hexdigest()


def code_identity():
    root = Path(__file__).parent
    return checksum(b''.join((root / name).read_bytes() for name in (
        'test_history_cache.py', 'test_history_view.py', 'test_monitor.py', 'test_history_sync.py')))


class DerivedCache:
    def __init__(self, path):
        self.connection = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, check_same_thread=False)
        self.lock = threading.Lock()
        try:
            self.metadata = json.loads(self.get('metadata', 'state'))
        except Exception:
            self.connection.close()
            raise

    def get(self, table, key):
        assert table in ('metadata', 'indexes', 'tests', 'local')
        with self.lock:
            row = self.connection.execute(f'SELECT body, digest FROM {table} WHERE id=?', (key,)).fetchone()
        if row is None:
            raise KeyError(key)
        if checksum(row[0]) != row[1]:
            raise ValueError('Invalid derived history checksum')
        return zlib.decompress(row[0])

    def __getitem__(self, identifier):
        try:
            return json.loads(self.get('tests', identifier))
        except KeyError as error:
            raise ValueError('Missing derived history detail') from error

    @staticmethod
    def write(path, metadata, indexes, tests, local):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex)
        connection = None
        try:
            # Exclusive creation and private permissions also apply to custom report roots.
            descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
            connection = sqlite3.connect(temporary)
            for table, rows in (
                ('metadata', [('state', encoded(metadata))]),
                ('indexes', indexes.items()),
                ('tests', ((key, encoded(value)) for key, value in tests.items())),
                ('local', [('runs', encoded(local))]),
            ):
                connection.execute(f'CREATE TABLE {table} (id TEXT PRIMARY KEY, body BLOB, digest TEXT)')
                def records():
                    for key, raw in rows:
                        body = zlib.compress(raw, 1)
                        yield key, body, checksum(body)
                connection.executemany(f'INSERT INTO {table} VALUES (?,?,?)', records())
            connection.commit()
            connection.close()
            connection = None
            with temporary.open('rb') as stream:
                os.fsync(stream.fileno())
            temporary.replace(path)
        finally:
            if connection is not None:
                connection.close()
            temporary.unlink(missing_ok=True)
