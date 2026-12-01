"""Opt-in, immutable Nexus exchange of review metadata. Never reads or sends image bodies."""
from contextlib import contextmanager
import gzip
import hashlib
import io
import json
import re
import subprocess
import sys
from pathlib import Path

from org.metadatacenter import test_history_sync as transport

RELATIVE_ROOT = Path('.cedar/reports/ui-review-board')
ASSET = re.compile(r'review-v1/[a-f0-9]{32}/[a-f0-9]{64}\.json\.gz\Z')
LIMIT = 2 * 1024 * 1024


class Nexus(transport.Nexus):
    asset_pattern = ASSET


def root(home):
    return Path(home) / RELATIVE_ROOT


def enabled(home):
    return transport.read(root(home) / 'sharing/config.json', {}).get('enabled') is True


def qualify(identifier, host):
    return identifier if identifier.startswith(('decision/', 'machine/')) else 'machine/' + host['id'] + '/' + identifier


def local_id(identifier, host):
    return identifier.removeprefix('machine/' + host['id'] + '/')


def documents(folder, host):
    """Only the two allowlisted metadata files; image identities come from manifests."""
    def read(name, default):
        path = folder / name
        return json.loads(path.read_text()) if path.exists() else default
    decisions = read('decisions.json', {'decisions': []})
    answers = read('answers.json', {'issues': {}, 'links': {}})
    result = {}
    for position, original in enumerate(decisions.get('decisions', [])):
        decision = json.loads(json.dumps(original))
        decision.setdefault('_boardOrder', position)
        for step in decision.get('steps', []):
            path = (folder.parent / step.get('path', '')).resolve()
            if path.is_relative_to(folder.parent.resolve()):
                capture = transport.read(path.parent / 'capture.json', {})
                state = next((s for s in capture.get('states', []) if s.get('screenshot') == path.name), None)
                if state and 'screen' not in step:
                    step['screen'] = {'app': capture.get('app', 'designer'), 'profile': capture.get('profile', 'chromium'),
                                      'state': state['id'], 'imageSha256': capture.get('files', {}).get(path.name)}
        result['decision/' + decision['slug']] = decision
    for key, value in answers.get('issues', {}).items():
        result['answer/' + qualify(key, host)] = value
    for key, value in answers.get('links', {}).items():
        result['link/' + qualify(key, host)] = {**value, 'issue': qualify(value['issue'], host)}
    return result


def decode(data, asset):
    if not ASSET.fullmatch(asset) or len(data) > LIMIT or hashlib.sha256(data).hexdigest() != Path(asset).name.split('.')[0]:
        raise ValueError('Invalid review revision')
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError('Review revision too large')
    event = json.loads(raw)
    if (event.get('schemaVersion') != 1 or event.get('machine', {}).get('id') != asset.split('/')[1]
            or not isinstance(event.get('machine', {}).get('label'), str)
            or not isinstance(event.get('key'), str) or len(event['key']) > 1000
            or not event['key'].startswith(('decision/', 'answer/', 'link/'))
            or not isinstance(event.get('parents'), list) or len(event['parents']) > 1000
            or any(not isinstance(p, str) or not ASSET.fullmatch(p) for p in event['parents'])
            or type(event.get('clock')) is not int or event['clock'] < 1
            or not isinstance(event.get('at'), str) or not isinstance(event.get('value'), (dict, type(None)))):
        raise ValueError('Invalid review metadata')
    value = event['value']
    if value is not None:
        if event['key'].startswith('decision/'):
            if event['key'] != 'decision/' + str(value.get('slug')) or not isinstance(value.get('steps'), list):
                raise ValueError('Invalid shared decision')
        elif event['key'].startswith('answer/') and value.get('status') not in ('approved', 'needs-fix', 'deferred', 'option'):
            raise ValueError('Invalid shared answer')
        elif event['key'].startswith('link/') and not isinstance(value.get('issue'), str):
            raise ValueError('Invalid shared link')
    return event


def events(folder):
    result = {}
    for p in (folder / 'sharing/events').glob('review-v1/*/*.json.gz'):
        asset = p.relative_to(folder / 'sharing/events').as_posix()
        result[asset] = decode(p.read_bytes(), asset)
    return result


def heads(records):
    groups = {}
    for asset, event in records.items():
        groups.setdefault(event['key'], set()).add(asset)
    for event in records.values():
        for parent in event['parents']:
            if parent not in records or records[parent]['key'] != event['key'] or records[parent]['clock'] >= event['clock']:
                raise ValueError('Incomplete review revision ancestry')
            groups[event['key']].discard(parent)
    return {key: sorted(ids) for key, ids in groups.items()}


def queue_local(folder, host, resolve=()):
    records = events(folder)
    current = documents(folder, host)
    applied = transport.read(folder / 'sharing/applied.json', {})
    baseline = applied.get('values', {})
    known = applied.get('heads', {})
    for key in sorted(set(current) | set(baseline)):
        if current.get(key) == baseline.get(key) and key not in resolve:
            continue
        parents = known.get(key, [])
        event = {'schemaVersion': 1, 'machine': {'id':host['id'], 'label':host['label']}, 'key':key,
                 'value':current.get(key), 'parents':parents, 'at':transport.now(),
                 'clock':1 + max((records[p]['clock'] for p in parents), default=0)}
        data = gzip.compress(transport.encoded(event), mtime=0)
        asset = 'review-v1/' + host['id'] + '/' + hashlib.sha256(data).hexdigest() + '.json.gz'
        decode(data, asset)
        transport.atomic(folder / 'sharing/outbox' / asset, data)
        transport.atomic(folder / 'sharing/events' / asset, data)
        known[key] = [asset]
    transport.save(folder / 'sharing/applied.json', {'values':current, 'heads':known})


def materialize(folder, host):
    records = events(folder)
    known = heads(records)
    selected, conflicts = {}, []
    for key, ids in known.items():
        winner = max(ids, key=lambda asset: (records[asset]['clock'], records[asset]['at'], asset))
        selected[key] = records[winner]['value']
        if len({transport.encoded(records[p]['value']) for p in ids}) > 1:
            conflicts.append({'key': key, 'revisions': ids, 'machines': [records[p]['machine']['label'] for p in ids]})
    decisions, answers = [], {'issues':{}, 'links':{}}
    for key, value in sorted(selected.items()):
        if value is None:
            continue
        kind, identifier = key.split('/', 1)
        if kind == 'decision':
            decisions.append(value)
        elif kind == 'answer':
            answers['issues'][local_id(identifier, host)] = value
        else:
            answers['links'][local_id(identifier, host)] = {**value, 'issue':local_id(value['issue'], host)}
    decisions.sort(key=lambda decision: (decision.get('_boardOrder', 0), decision['slug']))
    for name, value in [('decisions.json', {'decisions':decisions}), ('answers.json', answers)]:
        path = folder / name
        if transport.read(path, None) != value:
            transport.save(path, value)
    transport.save(folder / 'sharing/applied.json', {'values':documents(folder, host), 'heads':known})
    transport.save(folder / 'sharing/conflicts.json', conflicts)
    return conflicts


def enable(home):
    folder = root(home)
    host = transport.machine(home)
    with transport.lock(folder / 'sharing', 'metadata.lock', blocking=True):
        if not enabled(home):
            # Keep exact original bytes once; subsequent revisions are immutable metadata events.
            for name in ('decisions.json', 'answers.json'):
                path = folder / name
                if path.exists():
                    backup = folder / 'sharing/original' / name
                    if not backup.exists():
                        transport.atomic(backup, path.read_bytes())
            queue_local(folder, host)
            transport.save(folder / 'sharing/config.json', {'enabled':True})


def resolve(home, key):
    """Confirm the currently materialized value after reviewing concurrent revisions."""
    folder = root(home)
    host = transport.machine(home)
    with transport.lock(folder / 'sharing', 'metadata.lock', blocking=True):
        conflicts = transport.read(folder / 'sharing/conflicts.json', [])
        if key not in {entry['key'] for entry in conflicts}:
            raise ValueError('No unresolved conflict for that key')
        queue_local(folder, host, resolve=[key])
        materialize(folder, host)


@contextmanager
def editing(reports, answer_id=None):
    folder = Path(reports).resolve() / 'ui-review-board'
    home = folder.parent.parent.parent
    if not enabled(home):
        yield
        return
    host = transport.machine(home)
    with transport.lock(folder / 'sharing', 'metadata.lock', blocking=True):
        queue_local(folder, host)
        yield
        resolve = ['answer/' + qualify(answer_id, host)] if answer_id else []
        queue_local(folder, host, resolve=resolve)


def synchronize(home, *, client=None, download_only=False):
    folder = root(home)
    if not enabled(home):
        return {'enabled':False, 'pending':0}
    with transport.lock(folder / 'sharing', 'sync.lock') as acquired:
        if not acquired:
            return {**transport.read(folder / 'sharing/status.json', {}), 'busy':True}
        status = {'enabled':True, 'uploaded':0, 'downloaded':0, 'lastAttempt':transport.now(), 'error':None}
        try:
            host = transport.machine(home)
            with transport.lock(folder / 'sharing', 'metadata.lock', blocking=True):
                if not download_only:
                    queue_local(folder, host)
            client = client or Nexus()
            if not download_only:
                for p in sorted((folder / 'sharing/outbox').glob('review-v1/*/*.json.gz')):
                    asset = p.relative_to(folder / 'sharing/outbox').as_posix()
                    data = p.read_bytes(); decode(data, asset)
                    client.put(asset, data)
                    p.unlink()
                    status['uploaded'] += 1
            for asset in client.assets():
                if not ASSET.fullmatch(asset):
                    continue
                p = folder / 'sharing/events' / asset
                if p.exists():
                    try:
                        decode(p.read_bytes(), asset)
                        continue
                    except (ValueError, OSError, EOFError):
                        pass
                data = client.get(asset); decode(data, asset)
                transport.atomic(p, data)
                status['downloaded'] += 1
            with transport.lock(folder / 'sharing', 'metadata.lock', blocking=True):
                # Capture edits made during network I/O before merging remote revisions.
                if not download_only:
                    queue_local(folder, host)
                status['conflicts'] = materialize(folder, host)
            status['lastSuccess'] = transport.now()
        except Exception as error:
            status['error'] = (('Nexus HTTP ' + str(error.code)) if hasattr(error, 'code') else type(error).__name__) + '; metadata retained locally; retry synchronization.'
        status['pending'] = sum(1 for _ in (folder / 'sharing/outbox').glob('review-v1/*/*.json.gz'))
        transport.save(folder / 'sharing/status.json', status)
        return status


def enqueue(home, environment):
    if not enabled(home):
        return
    with (root(home) / 'sharing/worker.log').open('ab') as output:
        subprocess.Popen([sys.executable, '-m', 'org.metadatacenter.review_history_sync', str(home)],
                         cwd=Path(__file__).resolve().parents[2], env=dict(environment),
                         stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True)


if __name__ == '__main__':
    print(json.dumps(synchronize(Path(sys.argv[1]))))
