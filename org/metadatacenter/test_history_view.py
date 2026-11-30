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
import threading
import uuid

from org.metadatacenter import test_monitor as monitor, test_history_sync as sharing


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
                if len(recent) == 10:
                    break
        tests.append({**{k: v for k, v in test.items() if k not in ('history', 'latest')},
                      'latest': {k: test['latest'].get(k) for k in ('status', 'machine')},
                      'recent': recent})
    return {**{k: v for k, v in report.items() if k not in ('tests', 'sync', 'warnings')}, 'tests': tests}


class SnapshotExpired(ValueError):
    pass


class HistoryView:
    def __init__(self, home, reports, ci_root=None):
        self.home, self.reports = Path(home), Path(reports)
        self.ci = Path(ci_root) if ci_root is not None else Path.home() / '.cedar/local-ci'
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

    def _refresh(self):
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
        host, files = None, []
        root = self.home / sharing.RELATIVE_ROOT
        if self.shared:
            host = sharing.read(root / 'machine.json')
            if not isinstance(host, dict) or not re.fullmatch('[a-f0-9]{32}', str(host.get('id', ''))):
                host = sharing.machine(self.home)
            files = [(path, file_identity(path)) for folder in ('shared', 'outbox')
                     for path in sorted((root / folder).glob('v1/*/*.json.gz'))]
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
        self.key = key

    def _snapshot(self, machine):
        version = hashlib.sha256((str(self.key) + ':' + (machine or '')).encode()).hexdigest()
        snapshot = self.snapshots.get(version)
        if snapshot is None:
            runs = self.runs if not machine else [r for r in self.runs if r.get('machine', {}).get('id') == machine]
            report = {**monitor.summarize(runs, self.warnings), 'machines': self.machines}
            snapshot = {'version': version, 'tests': {t['id']: t for t in report['tests']},
                        'index': json.dumps(browser_index(report), separators=(',', ':')).encode()}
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
        return snapshot['tests'][identifier]
