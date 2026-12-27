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


def safe_text(value):
    """Valid UTF-8 text for SQLite columns, replacing any unpaired UTF-16 surrogates."""
    return str(value).encode('utf-8', 'replace').decode('utf-8')


def code_identity():
    root = Path(__file__).parent
    return checksum(b''.join((root / name).read_bytes() for name in (
        'test_history_cache.py', 'test_history_view.py', 'test_monitor.py', 'test_history_sync.py', 'util/redaction.py')))


TABLES = ('metadata', 'indexes', 'tests', 'local', 'shared', 'run_details')
STRUCTURED_TABLES = ('test_rows', 'run_rows')


def _test_row_digest(machine, ord_, identifier, category, attention, kind, search, body):
    prefix = f'{machine}\0{ord_}\0{identifier}\0{category}\0{attention}\0{kind}\0{search}\0'.encode()
    return checksum(prefix + body)


def _run_row_digest(machine, ord_, identifier, pos, category, search, body):
    prefix = f'{machine}\0{ord_}\0{identifier}\0{pos}\0{category}\0{search}\0'.encode()
    return checksum(prefix + body)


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

    @staticmethod
    def _verified_test_row(machine, row):
        ord_, identifier, category, attention, kind, search, body, digest = row
        if _test_row_digest(machine, ord_, identifier, category, attention, kind, search, body) != digest:
            raise ValueError('Invalid derived history checksum')
        return json.loads(zlib.decompress(body))

    @staticmethod
    def _verified_run_row(machine, row):
        ord_, identifier, pos, category, search, body, digest = row
        if _run_row_digest(machine, ord_, identifier, pos, category, search, body) != digest:
            raise ValueError('Invalid derived history checksum')
        return pos, json.loads(zlib.decompress(body))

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

    def test_row_by_id(self, machine, identifier):
        """One projected test row for a machine filter, or None when absent."""
        with self.lock:
            row = self.connection.execute(
                'SELECT ord, id, category, attention, kind, search, body, digest '
                'FROM test_rows WHERE machine=? AND id=? LIMIT 1',
                (machine, identifier),
            ).fetchone()
        if row is None:
            return None
        return self._verified_test_row(machine, row)

    def query_test_rows(self, machine, *, view='attention', category='all', query='', page=0, page_size=100):
        """One filtered, paginated slice of projected test rows, verified against row checksums."""
        clauses = ['machine=?']
        params = [machine]
        if view == 'attention':
            clauses.append('attention=1')
        if category and category != 'all':
            clauses.append('category=?')
            params.append(category)
        needle = safe_text((query or '').lower())
        if needle:
            clauses.append('instr(search, ?) > 0')
            params.append(needle)
        where = ' AND '.join(clauses)
        attention = None
        with self.lock:
            if view == 'attention':
                attention = {'historical': 0, 'failed': 0, 'passing': 0, 'other': 0}
                for kind, count in self.connection.execute(
                    f'SELECT kind, COUNT(*) FROM test_rows WHERE {where} GROUP BY kind', params
                ).fetchall():
                    if kind in attention:
                        attention[kind] = count
                total = sum(attention.values())
            else:
                total = self.connection.execute(
                    f'SELECT COUNT(*) FROM test_rows WHERE {where}', params
                ).fetchone()[0]
            clamped = min(max(0, page), max(0, (total - 1) // page_size)) if total else 0
            fetched = self.connection.execute(
                'SELECT ord, id, category, attention, kind, search, body, digest '
                f'FROM test_rows WHERE {where} ORDER BY ord LIMIT ? OFFSET ?',
                [*params, page_size, clamped * page_size],
            ).fetchall()
        rows = [self._verified_test_row(machine, row) for row in fetched]
        result = {'total': total, 'page': clamped, 'pageSize': page_size, 'rows': rows}
        if attention is not None:
            result['attention'] = attention
        return result

    def query_run_rows(self, machine, *, category='all', query=''):
        """Slim run rows for one machine filter, filtered server-side and checksum-verified."""
        clauses = ['machine=?']
        params = [machine]
        if category and category != 'all':
            clauses.append('category=?')
            params.append(category)
        needle = safe_text((query or '').lower())
        if needle:
            clauses.append('instr(search, ?) > 0')
            params.append(needle)
        where = ' AND '.join(clauses)
        with self.lock:
            fetched = self.connection.execute(
                'SELECT ord, id, pos, category, search, body, digest '
                f'FROM run_rows WHERE {where} ORDER BY ord',
                params,
            ).fetchall()
        return [self._verified_run_row(machine, row)[1] for row in fetched]

    def run_position(self, machine, identifier):
        """The generation position of the newest matching run for a machine filter, or None."""
        with self.lock:
            row = self.connection.execute(
                'SELECT ord, id, pos, category, search, body, digest '
                'FROM run_rows WHERE machine=? AND id=? ORDER BY ord LIMIT 1',
                (machine, identifier),
            ).fetchone()
        if row is None:
            return None
        pos, _ = self._verified_run_row(machine, row)
        return pos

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
            connection.execute(
                'CREATE TABLE test_rows ('
                'machine TEXT NOT NULL, ord INTEGER NOT NULL, id TEXT NOT NULL, '
                'category TEXT NOT NULL, attention INTEGER NOT NULL, kind TEXT NOT NULL, '
                'search TEXT NOT NULL, body BLOB NOT NULL, digest TEXT NOT NULL, '
                'PRIMARY KEY (machine, ord))'
            )
            connection.execute(
                'CREATE TABLE run_rows ('
                'machine TEXT NOT NULL, ord INTEGER NOT NULL, id TEXT NOT NULL, '
                'pos INTEGER NOT NULL, category TEXT NOT NULL, search TEXT NOT NULL, '
                'body BLOB NOT NULL, digest TEXT NOT NULL, '
                'PRIMARY KEY (machine, ord))'
            )

            def records(rows):
                for key, raw in rows:
                    body = zlib.compress(raw, 1)
                    yield key, body, checksum(body)

            def test_row_records(rows):
                for machine, ord_, identifier, category, attention, kind, search, raw in rows:
                    body = zlib.compress(raw, 1)
                    safe_search = safe_text(search)
                    digest = _test_row_digest(machine, ord_, identifier, category, attention, kind, safe_search, body)
                    yield machine, ord_, identifier, category, attention, kind, safe_search, body, digest

            def run_row_records(rows):
                for machine, ord_, identifier, pos, category, search, raw in rows:
                    body = zlib.compress(raw, 1)
                    safe_search = safe_text(search)
                    digest = _run_row_digest(machine, ord_, identifier, pos, category, safe_search, body)
                    yield machine, ord_, identifier, pos, category, safe_search, body, digest

            for table, rows in tables:
                if table == 'test_rows':
                    connection.executemany(
                        'INSERT INTO test_rows VALUES (?,?,?,?,?,?,?,?,?)',
                        test_row_records(rows),
                    )
                elif table == 'run_rows':
                    connection.executemany(
                        'INSERT INTO run_rows VALUES (?,?,?,?,?,?,?,?)',
                        run_row_records(rows),
                    )
                elif table in TABLES:
                    connection.executemany(f'INSERT INTO {table} VALUES (?,?,?)', records(rows))
                else:
                    raise ValueError('Unknown derived history table: ' + table)
            connection.execute('CREATE INDEX test_rows_id ON test_rows (machine, id)')
            connection.execute('CREATE INDEX test_rows_attention ON test_rows (machine, attention, ord)')
            connection.execute('CREATE INDEX test_rows_category ON test_rows (machine, category, ord)')
            connection.execute('CREATE INDEX run_rows_id ON run_rows (machine, id, ord)')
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
