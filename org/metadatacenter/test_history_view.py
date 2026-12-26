"""Cached, read-only browser projections of complete test evidence.

The index is small; individual histories remain complete and are fetched against
the exact snapshot that supplied the selected row. Nothing here prunes evidence.
"""
from collections import OrderedDict, defaultdict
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
from org.metadatacenter.test_history_cache import DerivedCache, code_identity, encoded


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


def browser_row(test):
    """A test as the index lists it, without the history its evidence supplies."""
    recent = []
    for observation in test['history']:
        if not observation.get('retryOf'):
            recent.append({'status': observation['status']})
            # Twenty, the same first attempts the failure count reads.
            if len(recent) == 20:
                break
    return {**{k: v for k, v in test.items() if k not in ('history', 'latest')},
            'latest': {k: test['latest'].get(k) for k in ('status', 'machine', 'at', 'origin')},
            'recent': recent}


def browser_index(report):
    return {**{k: v for k, v in report.items() if k not in ('tests', 'sync', 'warnings')},
            'tests': [browser_row(test) for test in report['tests']]}


class SnapshotExpired(ValueError):
    pass


class Details:
    """The complete history of each test, expanded from the runs' verdicts when it is read."""

    def __init__(self, tests, heads):
        self.tests, self.heads = tests, heads

    def __getitem__(self, identifier):
        test = self.tests[identifier]
        key = tuple(test['key'])
        return {**monitor.summarize_test(key, monitor.observations(key[1], test['entries'], self.heads)),
                'supersededBy': test['supersededBy']}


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
        # The lock guards what requests read: the published generation and its snapshots. The
        # build lock admits one thread at a time to derive a new generation, which takes most of
        # a minute over a large history, so a request that may show the last generation never
        # waits for it.
        self.lock = threading.Lock()
        self.build_lock = threading.Lock()
        self.published = None
        self.invalidated = False
        self.local_key = self.key = None
        self.local_warnings = []
        self.verified = {}
        # What each shared bundle holds: the identifier, observation time and revision of its runs.
        self.contents = {}
        self.warnings = []
        self.machines = []
        self.snapshots = OrderedDict()
        scope = hashlib.sha256(str((self.home.resolve(), self.reports.resolve(), self.ci.resolve())).encode()).hexdigest()
        self.cache_path = self.home / '.cedar/cache/test-history' / (scope + '.sqlite3')
        self.code = code_identity()
        # The cache file that holds the runs the last generation was derived from. They occupy
        # gigabytes once parsed, so they are read from it again only to derive the next one.
        self.disk = None
        self.stored = False
        self.restore_attempted = False
        self.indexes = None
        self.tests = None
        self.archive = None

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
        try:
            self._adopt()
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, zlib.error):
            return  # A disposable cache can always be rebuilt from retained evidence.
        self._publish()

    def _adopt(self):
        """Take the generation in the disk cache as the current one."""
        disk = DerivedCache(self.cache_path.resolve())
        state = disk.metadata
        if state['code'] != self.code:
            raise ValueError('Derived by other code')
        inputs = None
        if state['inputs'] is not None:
            inputs = EvidenceInputs()
            inputs.paths = {Path(path): tuple(identity) if identity is not None else None
                            for path, identity in state['inputs']}
        # Validate every small index before adopting this generation. Complete
        # histories are checksummed and decoded only when selected.
        indexes = {machine: disk.get('indexes', machine) for machine in state['filters']}
        tests = Details(disk, json.loads(disk.get('metadata', 'heads')))
        # The next update reads again any evidence that changed after this generation was
        # written. Until it finishes, a request that need not wait is shown this generation.
        self.inputs = inputs if inputs is not None and inputs.unchanged() else None
        self.local_key = state['local_key']
        self.local_warnings = state['local_warnings']
        self.key, self.archive, self.contents = state['key'], state['archive'], state['contents']
        self.warnings, self.machines = state['warnings'], state['machines']
        self.indexes, self.tests, self.disk = indexes, tests, disk

    def _load_local(self):
        inputs = EvidenceInputs()
        token = monitor._input_tracker.set(inputs)
        try:
            local, self.local_warnings = monitor.load_runs(self.home, self.reports, self.ci)
        finally:
            monitor._input_tracker.reset(token)
        self.inputs = inputs if inputs.unchanged() else None
        self.local_key = uuid.uuid4().hex
        return local

    def _stored_local(self, host):
        """This machine's runs as the last generation read them, or None when the cache does not hold them."""
        try:
            if self.disk is not None and self.disk.metadata['local_key'] == self.local_key and (
                    host is None or self.disk.metadata['host'] == host['id']):
                return list(self.disk.local_runs())
        except (sqlite3.Error, ValueError, KeyError, TypeError, zlib.error):
            pass
        return None

    def _bundles(self, files):
        """Each shared bundle by its content address, with whether its bytes still match it.

        A bundle's name is the checksum of its bytes, so the same name always holds the same
        records. A bundle present in both folders, as one is midway through an upload, counts once.
        """
        verified, bundles = {}, {}
        for path, identity in files:
            known = self.verified.get(path)
            if known is not None and known[0] == identity:
                valid = known[1]
            else:
                valid = sharing.intact(path)
            verified[path] = identity, valid
            asset = '/'.join(path.parts[-3:])
            if asset not in bundles or (valid and not bundles[asset][1]):
                bundles[asset] = path, valid
        self.verified = verified
        return bundles

    def _key(self, host, bundles):
        contents = sorted((asset, valid) for asset, (_, valid) in bundles.items())
        return hashlib.sha256(repr((self.local_key, sharing.encoded(host), contents)).encode()).hexdigest()

    def _refresh(self):
        """Read what changed since the last generation, derive the next one from it, and return whether it did."""
        if not self.restore_attempted:
            self._restore()
        host, files = self._archive_state()
        archive = sharing.encoded((host, [(str(path), identity) for path, identity in files])).decode()
        local = None
        if self.inputs is None or not self.inputs.unchanged():
            local = self._load_local()
        elif archive == self.archive:
            return False
        bundles = self._bundles(files)
        if self._key(host, bundles) == self.key:
            # Only bundle paths changed, as they do when an upload moves a bundle from the outbox
            # to the shared folder. The history is the same, so nothing is rebuilt.
            self.archive = archive
            return False
        if local is None:
            local = self._stored_local(host)
        if local is None:
            local = self._load_local()
        if self.shared:
            for position, run in enumerate(local):
                local[position] = sharing.public_record(sharing.attributed(run, host))
        warnings = list(self.local_warnings)
        shared, contents = self._shared_runs(bundles, {run['id'] for run in local}, warnings)
        self._derive(host, local, shared, contents, warnings, self._key(host, bundles), archive)
        return True

    def _shared_runs(self, bundles, local, warnings):
        """The newest version of each run that only a bundle holds, by revision, and what each bundle holds."""
        latest, contents, names = {}, {}, {}
        for asset, (path, valid) in bundles.items():
            held, records = self.contents.get(asset) if valid else None, None
            if held is None:
                try:
                    records = sharing.decode_bundle(path.read_bytes(), asset)
                except (OSError, ValueError, KeyError, TypeError, AttributeError, EOFError):
                    warnings.append('Unreadable shared history bundle: ' + path.name)
                    continue
                held = [[record['run']['id'], record['observedAt'], record['revision']] for record in records]
            contents[asset] = held
            for position, (identifier, observed, revision) in enumerate(held):
                # Fresh local evidence takes precedence over its previously published version.
                if identifier not in local and (identifier not in latest or (observed, revision) > latest[identifier][:2]):
                    latest[identifier] = observed, revision, asset, records[position]['run'] if records else None
        runs, absent = {}, defaultdict(set)
        for observed, revision, asset, run in latest.values():
            run = self._stored_shared(revision) if run is None else run
            if run is None:
                absent[asset].add(revision)
            else:
                runs[revision] = monitor.share_names(run, names)
        for asset, revisions in absent.items():
            try:
                records = sharing.decode_bundle(bundles[asset][0].read_bytes(), asset)
                runs.update((record['revision'], record['run']) for record in records if record['revision'] in revisions)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, EOFError):
                warnings.append('Unreadable shared history bundle: ' + bundles[asset][0].name)
        return runs, contents

    def _stored_shared(self, revision):
        try:
            return json.loads(self.disk.get('shared', revision)) if self.disk is not None else None
        except (sqlite3.Error, ValueError, KeyError, zlib.error):
            return None

    def _derive(self, host, local, shared, contents, warnings, key, archive):
        """Derive every index and history, writing the histories to the cache as they are produced."""
        runs = sorted([*local, *shared.values()], key=lambda r: (r['at'], r['id']), reverse=True)
        machines = sorted({r['machine']['id']: r['machine'] for r in runs if r.get('machine')}.values(), key=lambda m: m['label'])
        evidence = monitor.Evidence(runs)
        positions = defaultdict(list)
        for position, run in enumerate(runs):
            positions[(run.get('machine') or {}).get('id')].append(position)
        projections = {'': monitor.Projection(evidence)}
        projections.update((machine['id'], monitor.Projection(evidence, positions[machine['id']])) for machine in machines if machine['id'])
        placed = {identifier: [] for identifier in projections}
        indexes = {}

        def tests():
            for test_key, entries in evidence.entries.items():
                history = monitor.observations(test_key[1], entries, evidence.heads)
                place, test = projections[''].test(test_key, history)
                placed[''].append((place, browser_row(test)))
                by_machine = defaultdict(list)
                for observation in history:
                    by_machine[(observation.get('machine') or {}).get('id')].append(observation)
                for identifier, part in by_machine.items():
                    if identifier:
                        position, projected = projections[identifier].test(test_key, part)
                        placed[identifier].append((position, browser_row(projected)))
                yield test['id'], {'key': test_key, 'entries': entries, 'supersededBy': test['supersededBy']}

        def browser_indexes():
            for identifier, projection in projections.items():
                report = {**projection.report(placed.pop(identifier)), 'machines': machines}
                indexes[identifier] = encoded({k: v for k, v in report.items() if k != 'warnings'})
                yield identifier, indexes[identifier]

        def metadata():
            inputs = None if self.inputs is None else [(str(path), identity) for path, identity in self.inputs.paths.items()]
            yield 'state', encoded({'code': self.code, 'inputs': inputs, 'host': host and host['id'], 'local_key': self.local_key,
                                    'local_warnings': self.local_warnings, 'local_runs': len(local), 'contents': contents,
                                    'key': key, 'archive': archive, 'warnings': warnings, 'machines': machines,
                                    'filters': list(indexes)})
            yield 'heads', encoded(evidence.heads)
        self.disk = None
        try:
            DerivedCache.write(self.cache_path, (
                ('tests', ((identifier, encoded(test)) for identifier, test in tests())),
                ('indexes', browser_indexes()),
                ('local', ((str(position), encoded(run)) for position, run in enumerate(local))),
                ('shared', ((revision, encoded(run)) for revision, run in shared.items())),
                ('metadata', metadata())))
        except (OSError, sqlite3.Error):
            # A read-only or full disk must not make evidence unavailable, so memory holds it instead.
            placed = {identifier: [] for identifier in projections}
            self.tests = Details(dict(tests()), evidence.heads)
            self.indexes = dict(browser_indexes())
            self.contents, self.warnings, self.machines, self.key, self.archive = contents, warnings, machines, key, archive
        else:
            self.stored = True

    def _publish(self):
        generation = {'key': self.key, 'indexes': self.indexes, 'tests': self.tests,
                      'machines': self.machines, 'warnings': list(self.warnings)}
        with self.lock:
            # A detail found damaged during the build discards the generation, and the next
            # request rebuilds.
            if not self.invalidated:
                self.published = generation
        return generation

    def _update(self):
        """Derive a generation that matches the evidence and publish it. Hold the build lock."""
        if self.invalidated:
            with self.lock:
                self.invalidated = False
            self.inputs = None
        if self._refresh() and self.stored:
            # The runs are gone by now, and what stays in memory is read back from the cache. Kept
            # from the derivation, it would hold on to most of the memory the runs were read into.
            self.stored = False
            self._adopt()
        return self._publish()

    def _update_in_background(self):
        if not self.build_lock.acquire(blocking=False):
            return  # An update is already running and publishes what it derives.

        def update():
            try:
                self._update()
            except Exception:
                # The next request derives in the foreground, so it reports the failure as before.
                with self.lock:
                    self.published = None
            finally:
                self.build_lock.release()
        try:
            threading.Thread(target=update, name='test-history-index', daemon=True).start()
        except BaseException:
            self.build_lock.release()
            raise

    def _snapshot(self, generation, machine):
        version = hashlib.sha256((str(generation['key']) + ':' + (machine or '')).encode()).hexdigest()
        snapshot = self.snapshots.get(version)
        if snapshot is None:
            tests = generation['tests']
            index = generation['indexes'].get(machine or '')
            if index is None:
                index = json.dumps({**browser_index(monitor.summarize([])), 'machines': generation['machines']},
                                   separators=(',', ':')).encode()
            snapshot = {'version': version, 'tests': MachineTests(tests, machine, index) if machine else tests,
                        'index': index}
            snapshots = OrderedDict(self.snapshots)
            snapshots[version] = snapshot
            # Keep old row/detail pairs usable during a concurrent refresh. A
            # client asking for an older evicted snapshot refreshes its index.
            while len(snapshots) > 4:
                snapshots.popitem(last=False)
            self.snapshots = snapshots
        return snapshot

    def index(self, machine=None, known_version=None, current=True):
        """The index of one machine's tests, or of all machines' tests.

        With current, the index matches the evidence as it stands, deriving it first when the
        evidence has changed. Without it, the request returns the last published index at once,
        which after a restart is the disk cache's, and an update runs in the background. Only
        when there is nothing to show yet does such a request wait for a derivation.
        """
        generation = self.published
        if current:
            with self.build_lock:
                generation = self._update()
        elif generation is None:
            generation, current = self._first_generation()
        if not current:
            self._update_in_background()
        with self.lock:
            snapshot = self._snapshot(generation, machine)
            sync = sharing.read(self.home / sharing.RELATIVE_ROOT / 'sync.json', {}) if self.shared else None
            warnings = list(generation['warnings'])
            if sync and sync.get('error'):
                warnings.append(sync['error'])
            metadata = json.dumps({'version': snapshot['version'], 'sync': sync, 'warnings': warnings,
                                   'unchanged': known_version == snapshot['version']}, separators=(',', ':')).encode()
            return metadata if known_version == snapshot['version'] else metadata[:-1] + b',"data":' + snapshot['index'] + b'}'

    def _first_generation(self):
        """The generation to show before any request has seen one, and whether it was derived for this request.

        Another request may already be deriving. It publishes the disk cache's generation before it
        starts, so this one shows that as soon as it appears rather than waiting for the derivation.
        """
        while not self.build_lock.acquire(timeout=0.05):
            generation = self.published
            if generation is not None:
                return generation, False
        try:
            if not self.restore_attempted:
                self._restore()
            generation = self.published
            return (self._update(), True) if generation is None else (generation, False)
        finally:
            self.build_lock.release()

    def evidence(self, version, identifier):
        snapshot = self.snapshots.get(version)
        if snapshot is None:
            raise SnapshotExpired('History snapshot changed; refresh records.')
        try:
            return snapshot['tests'][identifier]
        except (sqlite3.Error, KeyError, ValueError, zlib.error) as error:
            if isinstance(error, KeyError) and not any(
                    test['id'] == identifier for test in json.loads(snapshot['index'])['tests']):
                raise ValueError('Unknown test: ' + str(identifier)) from error
            # Fail closed on a damaged derived detail. The next index request
            # rebuilds, while immutable source evidence is never touched.
            with self.lock:
                self.invalidated = True
                self.published = None
                self.snapshots = OrderedDict()
            raise SnapshotExpired('History cache changed; refresh records.')
