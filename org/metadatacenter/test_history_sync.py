"""Append-only Nexus exchange for test observations, with a durable offline outbox.

Only normalized test records leave this machine. No workspace, raw HTTP report,
credential file or screenshot is uploaded. Bundles are immutable and content addressed;
there is no shared mutable index for concurrent machines to overwrite.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import base64
import fcntl
from functools import lru_cache
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid

from org.metadatacenter import test_monitor as monitor
from org.metadatacenter.util import atomic_file
from org.metadatacenter.util.InvocationContext import invocation_environment
from org.metadatacenter.util.NexusCredentials import CredentialError, environment_with_nexus_credentials
from org.metadatacenter.util.redaction import REDACTED, is_credential, redact

NEXUS = 'https://nexus.bmir.stanford.edu'
REPOSITORY = 'cedar-test-history'
RELATIVE_ROOT = Path('.cedar/reports/test-monitor')
ASSET = re.compile(r'v1/[a-f0-9]{32}/[a-f0-9]{64}\.json\.gz\Z')
MAX_BYTES = 256 * 1024 * 1024
BATCH_BYTES = 8 * 1024 * 1024
LOG_BYTES = 1024 * 1024


def now():
    return datetime.now(timezone.utc).isoformat()


def read(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_bytes(path, data, durable=True)


def encoded(value):
    # ASCII escaping also preserves deliberately invalid Unicode in test names.
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def save(path, value):
    atomic(path, encoded(value))


@contextmanager
def lock(root, name, blocking=False):
    root.mkdir(parents=True, exist_ok=True)
    with (root / name).open('a+b') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def machine(home, label=None):
    root = Path(home) / RELATIVE_ROOT
    with lock(root, 'machine.lock', blocking=True):
        value = read(root / 'machine.json')
        if not isinstance(value, dict) or not re.fullmatch('[a-f0-9]{32}', str(value.get('id', ''))):
            value = {'id': uuid.uuid4().hex, 'label': socket.gethostname(), 'createdAt': now()}
        if label is not None:
            label = label.strip()
            if not label or len(label) > 100 or any(ord(c) < 32 for c in label):
                raise ValueError('Machine label must contain 1–100 printable characters.')
            value['label'] = label
        value = public_record(value, known_secrets())
        save(root / 'machine.json', value)
    return value


def attributed(run, host):
    origin = run.get('machine') or {**host, 'attribution': 'Collected on this machine (legacy record)'}
    # Rename this machine without changing run identity. Remote labels stay with their origin.
    if origin['id'] == host['id']:
        origin = {**origin, 'label': host['label']}
    original = run.get('localId', run['id'])
    result = {**run, 'localId': original, 'id': origin['id'] + ':' + original, 'machine': origin}
    if run.get('retryOf') and not run['retryOf'].startswith(origin['id'] + ':'):
        result['retryOf'] = origin['id'] + ':' + run['retryOf']
    return result


def intact(path):
    """Whether a retained bundle still holds the bytes its name identifies.

    It was validated when it arrived, so the same bytes need not be decoded to know they are valid.
    """
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest() == path.name.split('.')[0]
    except OSError:
        return False


def decode_bundle(data, asset):
    if not ASSET.fullmatch(asset) or len(data) > MAX_BYTES:
        raise ValueError('Invalid history asset path or size')
    if hashlib.sha256(data).hexdigest() != Path(asset).name.split('.')[0]:
        raise ValueError('History bundle checksum mismatch')
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('History bundle exceeds expanded size limit')
    document = json.loads(raw)
    if document.get('schemaVersion') != 1 or not isinstance(document.get('records'), list):
        raise ValueError('Unsupported history bundle format')
    for record in document['records']:
        run = record['run']
        if (not isinstance(record['observedAt'], str) or
                hashlib.sha256(encoded(run)).hexdigest() != record['revision'] or
                run['machine']['id'] != asset.split('/')[1] or
                run['id'] != run['machine']['id'] + ':' + run['localId'] or
                not isinstance(run['machine']['label'], str) or not monitor.valid_run(run)):
            raise ValueError('Invalid shared test record')
    return document['records']


def shared_runs(home):
    root = Path(home) / RELATIVE_ROOT
    latest, warnings = {}, []
    for folder in ('shared', 'outbox'):
        for path in (root / folder).glob('v1/*/*.json.gz'):
            try:
                for record in decode_bundle(path.read_bytes(), path.relative_to(root / folder).as_posix()):
                    key = record['run']['id']
                    if key not in latest or (record['observedAt'],record['revision']) > (latest[key]['observedAt'],latest[key]['revision']):
                        latest[key] = record
            except (OSError, ValueError, KeyError, TypeError, AttributeError, EOFError):
                warnings.append('Unreadable shared history bundle: ' + path.name)
    return [r['run'] for r in latest.values()], warnings


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward Nexus credentials to an asset-controlled URL or redirect.
        return None


class Nexus:
    asset_pattern = ASSET

    def __init__(self, environment=None):
        values = environment_with_nexus_credentials(environment)
        username, password = values.get('BMIR_NEXUS_USERNAME'), values.get('BMIR_NEXUS_PASSWORD')
        if not username or not password:
            raise ValueError('Nexus credentials unavailable; configure bmir-nexus-releases in ~/.m2/settings.xml.')
        self.headers = {'Authorization': 'Basic ' + base64.b64encode((username + ':' + password).encode()).decode()}
        self.opener = urllib.request.build_opener(NoRedirect())
        self.listing = None

    def request(self, path, data=None, method='GET'):
        request = urllib.request.Request(NEXUS + path, data=data, method=method,
                                        headers={**self.headers, **({'Content-Type': 'application/gzip'} if data is not None else {})})
        with self.opener.open(request, timeout=30) as response:
            content = response.read(MAX_BYTES + 1)
            if len(content) > MAX_BYTES:
                raise ValueError('Nexus response exceeds history size limit')
            return content

    def assets(self):
        """The history files this client reads, from one listing of the repository per client.

        Nexus Community Edition limits requests a day and the listing grows with the history, so a
        synchronization lists once, and the review synchronization that follows it reuses that list.
        """
        if self.listing is None:
            self.listing = list(self.paths())
        return [path for path in self.listing if self.asset_pattern.fullmatch(path)]

    def paths(self):
        token, seen = None, set()
        while True:
            query = {'repository': REPOSITORY}
            if token:
                query['continuationToken'] = token
            page = json.loads(self.request('/service/rest/v1/assets?' + urllib.parse.urlencode(query)))
            for item in page['items']:
                # Raw repositories may return an absolute-looking repository-relative path.
                yield item.get('path', '').removeprefix('/')
            token = page.get('continuationToken')
            if not token:
                break
            if token in seen:
                raise ValueError('Nexus returned a repeated history page')
            seen.add(token)

    def get(self, path):
        if not self.asset_pattern.fullmatch(path):
            raise ValueError('Invalid history asset path')
        return self.request('/repository/' + REPOSITORY + '/' + path)

    def put(self, path, data):
        if not self.asset_pattern.fullmatch(path):
            raise ValueError('Invalid history asset path')
        try:
            self.request('/repository/' + REPOSITORY + '/' + path, data, 'PUT')
        except (OSError, ValueError) as error:
            if isinstance(error, urllib.error.HTTPError) and error.code == 401:
                raise  # The credentials were refused, so asking for the bundle would be refused as well.
            # ALLOW_ONCE rejects a retry after a lost upload acknowledgement. Only
            # the exact bytes count as success; never overwrite a different bundle.
            try:
                retained = self.get(path)
            except (OSError, ValueError):
                raise error  # Nothing was retained, so the upload's own failure is the reason.
            if retained != data:
                raise ValueError('Nexus did not retain the expected history bundle') from error


def known_secrets():
    """Use the resolved CLI profile, including credentials supplied by Maven settings."""
    try:
        values = environment_with_nexus_credentials()
    except CredentialError:
        # An unreadable settings file must not disable local retention or profile redaction.
        values = invocation_environment()
    return [value for key, value in values.items() if isinstance(value, str) and value
            and (is_credential(key) or (len(value) >= 8 and re.search(r'(?i)(password|secret|token|api_?key)', key)))]


# Protocol keys must survive even a password like "test", which otherwise renames "tests".
# Reporters may supply additional keys and nested user data.
_RECORD_FIELDS = frozenset((
    'run', 'revision', 'observedAt', 'id', 'localId', 'machine', 'label', 'createdAt', 'attribution',
    'at', 'repository', 'category', 'origin', 'outcome', 'command', 'source', 'diagnostic', 'limitations',
    'retryOf', 'reportDigests', 'labelledFromTags', 'tests', 'name', 'suite', 'status', 'message',
    'retry', 'repeat', 'seconds',
))


def record_scrubber(secrets):
    """Scrub complete records, including reporter extensions and user-supplied mapping keys."""
    masks = sorted(set(filter(None, secrets)), key=len, reverse=True)
    spaced = re.compile(r"(?i)((?:password|passwd|secret|token|api[-_]?key)\s+)(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)")

    # A history repeats names and suites millions of times. Bound the cache to this operation.
    @lru_cache(maxsize=8192)
    def text(value, identity=False):
        for secret in masks:
            value = value.replace(secret, REDACTED)
        value = redact(value)
        # A title like "token rejects empty input" is prose. Explicit assignments and
        # known values inside parameterized identities have already been removed.
        return value if identity else spaced.sub(rf'\1{REDACTED}', value)

    def scrub(value, field=None):
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                clean_key = key if key in _RECORD_FIELDS or not isinstance(key, str) else text(key, True)
                result[clean_key] = REDACTED if is_credential(key) else scrub(item, key)
            return value if result == value else result
        if isinstance(value, (list, tuple)):
            return [scrub(item) for item in value]
        if isinstance(value, str):
            return text(value, field in ('name', 'suite'))
        return value
    return scrub


def public_record(run, secrets=None):
    return record_scrubber(known_secrets() if secrets is None else secrets)(run)


def _bundle(machine_id, records):
    data = gzip.compress(encoded({'schemaVersion': 1, 'records': records}), mtime=0)
    asset = 'v1/' + machine_id + '/' + hashlib.sha256(data).hexdigest() + '.json.gz'
    decode_bundle(data, asset)
    return asset, data


def queue_runs(root, runs, host, secrets=None):
    scrub = record_scrubber(known_secrets() if secrets is None else secrets)
    catalog = {scrub(key): revision for key, revision in read(root / 'published.json', {}).items()}
    batch, size = [], 0

    def flush():
        nonlocal batch, size
        if not batch:
            return
        path, data = _bundle(host['id'], batch)
        atomic(root / 'outbox' / path, data)
        for record in batch:
            catalog[record['run']['id']] = record['revision']
        # Outbox comes first: a crash may duplicate a version, never lose an upload.
        save(root / 'published.json', catalog)
        batch, size = [], 0

    for raw in runs:
        run = scrub(attributed(raw, host))
        if run['machine']['id'] != host['id']:
            continue
        payload = encoded(run)
        revision = hashlib.sha256(payload).hexdigest()
        if catalog.get(run['id']) == revision:
            continue
        if size + len(payload) > BATCH_BYTES:
            flush()
        batch.append({'run': run, 'revision': revision, 'observedAt': now()})
        size += len(payload)
    flush()


def _for_upload(asset, data, scrub):
    # An older worker may have queued records before these secrets were known.
    # Re-address changed bytes, keeping the old file pending until acknowledged.
    records = decode_bundle(data, asset)
    clean = scrub(records)
    if clean == records:
        return asset, data
    for record in clean:
        record['revision'] = hashlib.sha256(encoded(record['run'])).hexdigest()
    return _bundle(asset.split('/')[1], clean)


def synchronize(home, *, client=None, ci_root=None, download_only=False, wait=False):
    home = Path(home)
    root = home / RELATIVE_ROOT
    with lock(root, 'sync.lock', blocking=wait) as acquired:
        if not acquired:
            return {**read(root / 'sync.json', {}), 'busy': True}
        status = {**read(root / 'sync.json', {}), 'lastAttempt': now(), 'uploaded': 0, 'downloaded': 0, 'error': None}
        try:
            secrets = known_secrets()
            scrub = record_scrubber(secrets)
            if not download_only:
                host = machine(home)
                runs, _ = monitor.load_runs(home, home / '.cedar/reports', ci_root)
                queue_runs(root, runs, host, secrets)
            client = client or Nexus()
            if not download_only:
                for path in sorted((root / 'outbox').glob('v1/*/*.json.gz')):
                    asset = path.relative_to(root / 'outbox').as_posix()
                    data = path.read_bytes()
                    asset, data = _for_upload(asset, data, scrub)
                    client.put(asset, data)
                    atomic(root / 'shared' / asset, data)
                    path.unlink()
                    status['uploaded'] += 1
            unsafe = False
            for asset in client.assets():
                if not ASSET.fullmatch(asset):
                    continue
                path = root / 'shared' / asset
                if intact(path):
                    continue  # A damaged local cache entry is downloaded again.
                data = client.get(asset)
                records = decode_bundle(data, asset)
                if scrub(records) != records:
                    # An immutable download cannot be edited under its original checksum.
                    unsafe = True
                    continue
                atomic(path, data)
                status['downloaded'] += 1
            if unsafe:
                raise ValueError('Unsafe history bundle')
            status['lastSuccess'] = now()
        except Exception as error:
            # Exception strings can contain server response bodies or URLs; report
            # only a safe reason. Local results and queued bundles remain intact.
            if isinstance(error, urllib.error.HTTPError):
                reason = 'Nexus HTTP ' + str(error.code)
            elif isinstance(error, ValueError):
                reason = str(error) if str(error).startswith('Nexus credentials unavailable') else 'Invalid history data or Nexus response'
            else:
                reason = type(error).__name__
            status['error'] = reason + '; local history remains available and synchronization will retry.'
        status['pending'] = sum(1 for _ in (root / 'outbox').glob('v1/*/*.json.gz'))
        save(root / 'sync.json', status)
        return status


# Each synchronization costs Nexus requests in proportion to the history it lists, against the
# Community Edition's daily limit, so an open board exchanges every 15 minutes, not every minute.
BOARD_INTERVAL = 15 * 60


def start_worker(home):
    from org.metadatacenter.util.InvocationContext import invocation_environment
    stop = threading.Event()
    environment = dict(invocation_environment())
    def work():
        while not stop.is_set():
            # Large legacy reports hold the GIL while parsing. Use the same
            # detached worker as completed CLI commands, with the resolved
            # profile retained for credentials and diagnostic redaction.
            enqueue_sync(home, environment, reviews=True)
            stop.wait(BOARD_INTERVAL)
    threading.Thread(target=work, name='cedar-test-history', daemon=True).start()
    return stop


def synchronize_all(home):
    """Test history, then review history, from one listing of the shared repository.

    The status is the test history's, with the review history's as its `reviews`.
    """
    client = Nexus()
    result = synchronize(home, client=client, wait=True)
    from org.metadatacenter import review_history_sync as reviews
    if reviews.enabled(home):
        review_client = reviews.Nexus()
        review_client.listing = client.listing
        result = {**result, 'reviews': reviews.synchronize(home, client=review_client)}
    return result


def worker_log(root):
    """The log every worker appends to. It starts again once it has grown, keeping the previous one."""
    root.mkdir(parents=True, exist_ok=True)
    path = root / 'sync-worker.log'
    try:
        if path.stat().st_size > LOG_BYTES:
            path.replace(path.with_name(path.name + '.1'))
    except OSError:
        pass  # Another worker moved it, or there is none yet.
    return path.open('ab')


def sync_now(home, environment, timeout=300):
    """Exchange test and review history now, for a person who asked, and wait for it.

    The exchange runs in its own process, as the board's worker does, so parsing large reports
    cannot stall the board. Its outcome is what it records in sync.json. A process that ends
    without recording one leaves the previous outcome there, so the failure is recorded for it.
    """
    root = Path(home) / RELATIVE_ROOT
    before = read(root / 'sync.json', {}).get('lastAttempt')
    try:
        with worker_log(root) as output:
            code = subprocess.run([sys.executable, '-m', 'org.metadatacenter.test_history_sync', str(home), '--reviews'],
                                  cwd=Path(__file__).resolve().parents[2], env=dict(environment),
                                  stdin=subprocess.DEVNULL, stdout=output, stderr=output, timeout=timeout).returncode
        failure = 'Synchronization stopped with exit code ' + str(code) + ' before it recorded an outcome; see sync-worker.log.'
    except subprocess.TimeoutExpired:
        failure = 'Synchronization did not finish within ' + str(timeout) + ' seconds.'
    status = read(root / 'sync.json', {})
    if status.get('lastAttempt') == before:
        status = {**status, 'error': failure}
        save(root / 'sync.json', status)
    return status


def enqueue_sync(home, environment, reviews=False):
    """A completed command must not wait for Nexus or change its test verdict."""
    try:
        with worker_log(Path(home) / RELATIVE_ROOT) as output:
            subprocess.Popen([sys.executable, '-m', 'org.metadatacenter.test_history_sync', str(home), *(['--reviews'] if reviews else [])],
                             cwd=Path(__file__).resolve().parents[2], env=dict(environment),
                             stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True)
    except OSError:
        pass  # The board's worker and the next command will retry.


if __name__ == '__main__':
    try:
        result = synchronize_all(Path(sys.argv[1])) if '--reviews' in sys.argv[2:] else synchronize(Path(sys.argv[1]), wait=True)
    except ValueError as error:
        # Missing credentials: synchronize records the same reason when it constructs its own client.
        result = synchronize(Path(sys.argv[1]), wait=True)
    print(json.dumps(result))
    raise SystemExit(1 if result.get('error') or result.get('reviews', {}).get('error') else 0)
