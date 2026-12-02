"""Cached, read-only browser projections of complete test evidence.

The index is small; individual histories remain complete and are fetched against
the exact snapshot that supplied the selected row. Nothing here prunes evidence.
"""
from collections import OrderedDict
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import uuid
import zlib

from org.metadatacenter import test_monitor as monitor, test_history_sync as sharing
from org.metadatacenter.test_history_cache import DerivedCache, code_identity


def file_identity(path):
    try:
        stat = path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
    except OSError:
        return None


class EvidenceInputs:
    """Watch actual reads and discovery directories, not entire build workspaces."""
    def __init__(self):
        self.paths = {}

    def watch(self, path):
        if path not in self.paths:
            self.paths[path] = file_identity(path)

    def watch_glob(self, root, pattern):
        self.watch(root)
        if '**' in pattern:
            for directory, _, _ in os.walk(root, followlinks=False):
                self.watch(Path(directory))
            return
        directories = [root]
        for part in pattern.split('/')[:-1]:
            directories = [p for directory in directories for p in directory.glob(part) if p.is_dir()]
            for directory in directories:
                self.watch(directory)

    def unchanged(self):
        return all(file_identity(path) == identity for path, identity in self.paths.items())


def browser_index(report):
    tests = []
    for test in report['tests']:
        recent = []
        for observation in test['history']:
            if not observation.get('retryOf'):
                recent.append({'status': observation['status']})
                # Twenty, the same first attempts the failure count reads.
                if len(recent) == 20:
                    break
        tests.append({**{k: v for k, v in test.items() if k not in ('history', 'latest')},
                      'latest': {k: test['latest'].get(k) for k in ('status', 'machine', 'at', 'origin')},
                      'recent': recent})
    return {**{k: v for k, v in report.items() if k not in ('tests', 'sync', 'warnings')}, 'tests': tests}


class SnapshotExpired(ValueError):
    pass


class MachineTests:
    def __init__(self, tests, machine, index=b'{}'):
        self.tests, self.machine, self.index, self.superseded = tests, machine, index, None

    def __getitem__(self, identifier):
        test = self.tests[identifier]
        history = [h for h in test['history'] if (h.get('machine') or {}).get('id') == self.machine]
        if not history:
            raise KeyError(identifier)
        if self.superseded is None:
            # Supersession depends on the machine's other runs, which its projected index already weighed.
            self.superseded = {t['id']: t.get('supersededBy') for t in json.loads(self.index).get('tests', [])}
        return {**monitor.summarize_test((test['repository'], test['suite'], test['name']), history),
                'supersededBy': self.superseded.get(identifier)}


class HistoryView:
    def __init__(self, home, reports, ci_root=None):
        self.home, self.reports = Path(home).resolve(), Path(reports).resolve()
        self.ci = (Path(ci_root) if ci_root is not None else Path.home() / '.cedar/local-ci').resolve()
        self.shared = self.reports == self.home / '.cedar/reports'
        self.inputs = None
        self.lock = threading.Lock()
        self.local_key = self.key = None
        self.local = []
        self.local_warnings = []
        self.attributed_key = None
        self.attributed = []
        self.bundles = {}
        self.runs = []
        self.warnings = []
        self.machines = []
        self.snapshots = OrderedDict()
        scope = hashlib.sha256(str((self.home.resolve(), self.reports.resolve(), self.ci.resolve())).encode()).hexdigest()
        self.cache_path = self.home / '.cedar/cache/test-history' / (scope + '.sqlite3')
        self.code = code_identity()
        self.disk = None
        self.restore_attempted = False
        self.indexes = None
        self.tests = None
        self.archive = None
        self.local_on_disk = False

    def _archive_state(self):
        host, files = None, []
        root = self.home / sharing.RELATIVE_ROOT
        if self.shared:
            host = sharing.read(root / 'machine.json')
            if not isinstance(host, dict) or not re.fullmatch('[a-f0-9]{32}', str(host.get('id', ''))):
                host = sharing.machine(self.home)
            files = [(path, file_identity(path)) for folder in ('shared', 'outbox')
                     for path in sorted((root / folder).glob('v1/*/*.json.gz'))]
        return host, files

    def _restore(self):
        self.restore_attempted = True
        disk = None
        try:
            disk = DerivedCache(self.cache_path.resolve())
            state = disk.metadata
            if state['code'] != self.code:
                return
            inputs = EvidenceInputs()
            inputs.paths = {Path(path): tuple(identity) if identity is not None else None
                            for path, identity in state['inputs']}
            if not inputs.unchanged():
                return
            # Validate every small index before adopting this generation. Complete
            # histories are checksummed and decoded only when selected.
            indexes = {machine: disk.get('indexes', machine) for machine in state['filters']}
            self.inputs, self.local_key = inputs, state['local_key']
            self.local_warnings = state['local_warnings']
            self.key, self.archive = state['key'], state['archive']
            self.warnings, self.machines = state['warnings'], state['machines']
            self.indexes, self.tests = indexes, disk
            self.disk, self.local_on_disk = disk, True
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, zlib.error):
            pass  # A disposable cache can always be rebuilt from retained evidence.
        finally:
            if disk is not None and self.disk is not disk:
                disk.connection.close()

    def _refresh(self):
        if not self.restore_attempted:
            self._restore()
        host, files = self._archive_state()
        archive = sharing.encoded((host, [(str(path), identity) for path, identity in files])).decode()
        if self.inputs is not None and self.inputs.unchanged() and archive == self.archive:
            return
        if self.local_on_disk:
            if self.inputs is not None and self.inputs.unchanged():
                try:
                    self.local = json.loads(self.disk.get('local', 'runs'))
                except (sqlite3.Error, ValueError, KeyError, TypeError, zlib.error):
                    self.inputs = None
            self.local_on_disk = False
        if self.inputs is None or not self.inputs.unchanged():
            inputs = EvidenceInputs()
            token = monitor._input_tracker.set(inputs)
            try:
                self.local, self.local_warnings = monitor.load_runs(self.home, self.reports, self.ci)
            finally:
                monitor._input_tracker.reset(token)
            self.inputs = inputs if inputs.unchanged() else None
            self.local_key = uuid.uuid4().hex
        local_key = self.local_key
        key = hashlib.sha256(repr((local_key, sharing.encoded(host), files)).encode()).hexdigest()
        if key == self.key:
            return
        warnings = list(self.local_warnings)
        latest, bundles = {}, {}
        for path, identity in files:
            cached = self.bundles.get(path)
            if cached is not None and cached[0] == identity:
                records, issue = cached[1:]
            else:
                try:
                    asset = '/'.join(path.parts[-3:])
                    records = sharing.decode_bundle(path.read_bytes(), asset)
                    issue = None
                except (OSError, ValueError, KeyError, TypeError, AttributeError, EOFError):
                    records, issue = [], 'Unreadable shared history bundle: ' + path.name
            bundles[path] = identity, records, issue
            if issue:
                warnings.append(issue)
            for record in records:
                identifier = record['run']['id']
                if identifier not in latest or (record['observedAt'], record['revision']) > (
                        latest[identifier]['observedAt'], latest[identifier]['revision']):
                    latest[identifier] = record
        self.bundles = bundles
        if self.shared:
            combined = {identifier: record['run'] for identifier, record in latest.items()}
            attributed_key = (self.local_key, sharing.encoded(host))
            if self.local_key is None or attributed_key != self.attributed_key:
                self.attributed = [sharing.public_record(sharing.attributed(run, host)) for run in self.local]
                self.attributed_key = attributed_key
            for run in self.attributed:
                combined[run['id']] = run
            runs = sorted(combined.values(), key=lambda r: (r['at'], r['id']), reverse=True)
        else:
            runs = self.local
        machines = {r['machine']['id']: r['machine'] for r in runs if r.get('machine')}
        self.runs, self.warnings = runs, warnings
        self.machines = sorted(machines.values(), key=lambda m: m['label'])
        self.key, self.archive = key, archive
        self.indexes = None

    def _build_indexes(self):
        prepared = {}
        report = {**monitor.summarize(self.runs, self.warnings, prepared=prepared), 'machines': self.machines}
        self.tests = {test['id']: test for test in report['tests']}
        self.indexes = {'': json.dumps(browser_index(report), separators=(',', ':')).encode()}
        for machine in self.machines:
            identifier = machine['id']
            if not identifier:
                continue
            runs = [run for run in self.runs if run.get('machine', {}).get('id') == identifier]
            projected = {**monitor.summarize(runs, self.warnings, prepared=prepared), 'machines': self.machines}
            self.indexes[identifier] = json.dumps(browser_index(projected), separators=(',', ':')).encode()
        if self.inputs is not None:
            state = {'code': self.code, 'inputs': [(str(path), identity) for path, identity in self.inputs.paths.items()],
                     'local_key': self.local_key, 'local_warnings': self.local_warnings,
                     'key': self.key, 'archive': self.archive, 'warnings': self.warnings,
                     'machines': self.machines, 'filters': list(self.indexes)}
            try:
                DerivedCache.write(self.cache_path, state, self.indexes, self.tests, self.local)
            except (OSError, sqlite3.Error):
                pass  # Read-only/full disks must not make evidence unavailable.

    def _snapshot(self, machine):
        version = hashlib.sha256((str(self.key) + ':' + (machine or '')).encode()).hexdigest()
        snapshot = self.snapshots.get(version)
        if snapshot is None:
            if self.indexes is None:
                self._build_indexes()
            index = self.indexes.get(machine or '')
            if index is None:
                index = json.dumps({**browser_index(monitor.summarize([])), 'machines': self.machines},
                                   separators=(',', ':')).encode()
            snapshot = {'version': version, 'tests': MachineTests(self.tests, machine, index) if machine else self.tests,
                        'index': index}
            snapshots = OrderedDict(self.snapshots)
            snapshots[version] = snapshot
            # Keep old row/detail pairs usable during a concurrent refresh. A
            # client asking for an older evicted snapshot refreshes its index.
            while len(snapshots) > 4:
                snapshots.popitem(last=False)
            self.snapshots = snapshots
        return snapshot

    def index(self, machine=None, known_version=None):
        with self.lock:
            self._refresh()
            snapshot = self._snapshot(machine)
            sync = sharing.read(self.home / sharing.RELATIVE_ROOT / 'sync.json', {}) if self.shared else None
            warnings = list(self.warnings)
            if sync and sync.get('error'):
                warnings.append(sync['error'])
            metadata = json.dumps({'version': snapshot['version'], 'sync': sync, 'warnings': warnings,
                                   'unchanged': known_version == snapshot['version']}, separators=(',', ':')).encode()
            return metadata if known_version == snapshot['version'] else metadata[:-1] + b',"data":' + snapshot['index'] + b'}'

    def evidence(self, version, identifier):
        snapshot = self.snapshots.get(version)
        if snapshot is None:
            raise SnapshotExpired('History snapshot changed; refresh records.')
        try:
            return snapshot['tests'][identifier]
        except (sqlite3.Error, ValueError, zlib.error):
            # Fail closed on a damaged derived detail. The next index request
            # rebuilds, while immutable source evidence is never touched.
            with self.lock:
                self.inputs = None
                self.snapshots = OrderedDict()
            raise SnapshotExpired('History cache changed; refresh records.')
