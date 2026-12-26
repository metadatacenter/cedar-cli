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
        'test_history_cache.py', 'test_history_view.py', 'test_monitor.py', 'test_history_sync.py', 'util/redaction.py')))


TABLES = ('metadata', 'indexes', 'tests', 'local', 'shared')


class DerivedCache:
    def __init__(self, path):
        self.connection = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, check_same_thread=False)
        self.lock = threading.Lock()
        try:
            self.metadata = json.loads(self.get('metadata', 'state'))
        except BaseException:
            self.close()
            raise

    def close(self):
        self.connection.close()

    def __del__(self):
        # An open connection keeps the replaced cache file on disk, so the last snapshot that reads
        # this generation ends it.
        connection = getattr(self, 'connection', None)
        if connection is not None:
            connection.close()

    def get(self, table, key):
        """One stored value. A missing one is a KeyError, and a damaged one a ValueError."""
        if table not in TABLES:
            raise ValueError('Unknown derived history table: ' + table)
        with self.lock:
            row = self.connection.execute(f'SELECT body, digest FROM {table} WHERE id=?', (key,)).fetchone()
        if row is None:
            raise KeyError(key)
        return self._verified(*row)

    @staticmethod
    def _verified(body, digest):
        if checksum(body) != digest:
            raise ValueError('Invalid derived history checksum')
        return zlib.decompress(body)

    def local_runs(self):
        """This machine's runs as they were read, in their order."""
        position = 0
        while True:
            with self.lock:
                row = self.connection.execute('SELECT body, digest FROM local WHERE id=?', (str(position),)).fetchone()
            if row is None:
                break
            yield json.loads(self._verified(*row))
            position += 1
        if position != self.metadata['local_runs']:
            raise ValueError('Incomplete derived local history')

    def __getitem__(self, identifier):
        return json.loads(self.get('tests', identifier))

    @staticmethod
    def write(path, tables):
        """Replace the cache with these tables, each an iterable of keys and JSON-encoded values.

        The tables are written in order as they are produced, so a later one can hold what
        producing an earlier one derived, and nothing has to be held whole in memory.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex)
        connection = None
        try:
            # Exclusive creation and private permissions also apply to custom report roots.
            descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
            connection = sqlite3.connect(temporary)
            for table in TABLES:
                connection.execute(f'CREATE TABLE {table} (id TEXT PRIMARY KEY, body BLOB, digest TEXT)')

            def records(rows):
                for key, raw in rows:
                    body = zlib.compress(raw, 1)
                    yield key, body, checksum(body)
            for table, rows in tables:
                if table not in TABLES:
                    raise ValueError('Unknown derived history table: ' + table)
                connection.executemany(f'INSERT INTO {table} VALUES (?,?,?)', records(rows))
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
