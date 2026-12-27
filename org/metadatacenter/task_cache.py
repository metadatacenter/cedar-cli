"""Local task outputs and verification evidence. Also called by JavaScript gates.

Only declared tasks participate. Inputs are content addressed; outputs are restored into an
isolated build, never into the working checkout. Missing/corrupt entries simply run again.
"""
import errno
import hashlib
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tarfile
import tempfile
import time
import uuid

SCHEMA = 1


def digest(value):
    return hashlib.sha256(value).hexdigest()


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def tree(path):
    """Hash names, modes, links and contents; an absent input has its own identity."""
    path = Path(path)
    if path.is_symlink():
        return {'link': os.readlink(path), 'target': digest(path.read_bytes()) if path.is_file() else None}
    if path.is_file():
        return {'mode': path.stat().st_mode & 0o777, 'sha256': digest(path.read_bytes())}
    if path.is_dir():
        return {p.name: tree(p) for p in sorted(path.iterdir())}
    return None


def safe_path(root, name):
    path = Path(name)
    if path.is_absolute() or not path.parts or '..' in path.parts or name == '.':
        raise ValueError('Invalid task output path')
    target = root / path
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError('Task output escapes its workspace')
    return target


def identity(config, name, environment=None):
    spec = config['tasks'].get(name)
    if spec is None:
        return None
    if spec.get('equivalentCommand'):
        # CEE packages before releasing its consumers and verifies that same package after
        # browser checks. Reuse the first execution only for the identical script/environment.
        if environment != {'script': spec['script'], 'environment': {}}:
            return None
        name, environment = spec['equivalentCommand'], {}
    root = Path(config['root'])
    locks = {}
    for relative in config['locks']:
        path = root / relative
        if not path.is_file():
            return None
        # npm records scratch-relative file URLs. The immutable artifact digest is the input.
        value = re.sub(r'file:[^"\n]*?([a-f0-9]{64}\.tgz)', r'file:reactor/\1', path.read_text())
        locks[relative] = digest(value.encode())
    reads = {relative: tree(safe_path(root, relative)) for relative in spec.get('reads', [])}
    if any(value is None for value in reads.values()):
        return None
    inputs = {'schema': SCHEMA, 'task': name, 'base': config['base'],
              'source': spec['source'], 'locks': locks, 'reads': reads,
              'environment': environment or {}, 'outputs': spec.get('outputs', [])}
    key = digest(encoded(inputs))
    return key, inputs, Path(config['directory']) / key


def extract_outputs(bundle, stage):
    if callable(getattr(tarfile, 'data_filter', None)):
        members = bundle.getmembers()
        bundle.extractall(stage, filter='data')
        # The filter rewrites permissions: 0o664 comes out as 0o644, and 0o444 as writable. The
        # restored tree is compared with the recorded one, modes included, so put them back.
        for member in members:
            if member.isfile() or member.islnk():
                safe_path(stage, member.name).chmod(member.mode & 0o777)
        return
    # Python 3.10.11 (the macOS CI baseline) predates extraction filters. Restore only
    # regular files and directories there; links/special files safely cause a cache miss.
    # Copy bytes ourselves so tar metadata cannot set ownership or follow an archive link.
    members = bundle.getmembers()
    for member in members:
        safe_path(stage, member.name)
        if not (member.isdir() or member.isfile()):
            raise ValueError('Unsupported task archive member')
    for member in members:
        target = safe_path(stage, member.name)
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.extractfile(member) as source, target.open('xb') as output:
                shutil.copyfileobj(source, output)
            target.chmod(member.mode & 0o777)


def remove(path):
    # A link to a directory is a link. rmtree refuses it, and the directory is not ours to delete.
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def restore(root, stage, outputs, displaced):
    """Put every staged output in place, or leave the workspace as it was."""
    placed = []
    try:
        for index, relative in enumerate(outputs):
            target, restored = safe_path(root, relative), safe_path(stage, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            previous = None
            if target.is_symlink() or target.exists():
                previous = displaced / str(index)
                shutil.move(str(target), str(previous))
            placed.append((target, previous))
            shutil.move(str(restored), str(target))
    except BaseException:
        for target, previous in reversed(placed):
            remove(target)
            if previous is not None:
                shutil.move(str(previous), str(target))
        raise


def reuse(config, name, environment=None):
    entry = identity(config, name, environment)
    if entry is None:
        return None
    key, inputs, directory = entry
    pending = Path(config.get('writeDirectory', config['directory'])) / key
    if pending.is_dir():
        directory = pending
    try:
        record = json.loads((directory / 'result.json').read_text())
        if (not isinstance(record, dict) or record.get('schema') != SCHEMA or record.get('key') != key
                or record.get('inputs') != inputs or record.get('exitCode') != 0
                or not isinstance(record.get('passedAt'), str)):
            return None
        datetime.fromisoformat(record['passedAt'].replace('Z', '+00:00'))
        outputs = config['tasks'][name].get('outputs', [])
        root = Path(config['root'])
        if outputs:
            archive = directory / 'outputs.tar'
            if digest(archive.read_bytes()) != record.get('archiveSha256'):
                return None
            # Stage beside the pending results rather than in the copy, where a check that reads
            # the whole tree would meet the half-restored outputs.
            scratch = Path(config.get('writeDirectory', config['directory']))
            scratch.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='restore-', dir=scratch) as temporary:
                stage, displaced = Path(temporary) / 'stage', Path(temporary) / 'displaced'
                stage.mkdir()
                displaced.mkdir()
                with tarfile.open(archive) as bundle:
                    extract_outputs(bundle, stage)
                if {p: tree(safe_path(stage, p)) for p in outputs} != record.get('outputs'):
                    return None
                restore(root, stage, outputs, displaced)
        return record
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError):
        return None


def save(config, name, environment=None, log=''):
    # A Playwright success after retries is useful evidence, but must not become a permanent hit.
    clean_log = re.sub(r'\x1b\[[0-9;]*m', '', log)
    if re.search(r'\b[1-9]\d* flaky\b', clean_log):
        Path(config['uncacheable']).touch()
        return None
    entry = identity(config, name, environment)
    if entry is None:
        return None
    key, inputs, directory = entry
    directory = Path(config.get('writeDirectory', config['directory'])) / key
    root = Path(config['root'])
    outputs = config['tasks'][name].get('outputs', [])
    state = {p: tree(safe_path(root, p)) for p in outputs}
    if any(value is None for value in state.values()):
        return None
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='task-', dir=directory.parent) as temporary:
        stage = Path(temporary)
        record = {'schema': SCHEMA, 'key': key, 'inputs': inputs, 'exitCode': 0,
                  'passedAt': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'outputs': state}
        if outputs:
            archive = stage / 'outputs.tar'
            with tarfile.open(archive, 'w') as bundle:
                for relative in outputs:
                    bundle.add(safe_path(root, relative), arcname=relative)
            record['archiveSha256'] = digest(archive.read_bytes())
        (stage / 'output.log').write_text(log)
        (stage / 'result.json').write_bytes(encoded(record))
        promote(stage, directory)
    return record


def promote(stage, directory):
    """Swap a completed entry in, and keep the entry it replaces when the swap fails.

    A build's own results may be on another file system than the store, which a rename cannot
    cross. The stage is therefore brought beside the entry first, where every rename that follows
    is a rename within one directory. Readers racing the brief gap get a miss, never a partially
    written entry.
    """
    token = uuid.uuid4().hex
    incoming = directory.with_name('incoming-' + token)
    retired = directory.with_name('retired-' + token)
    try:
        try:
            os.rename(stage, incoming)
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            shutil.copytree(stage, incoming, symlinks=True)
        try:
            os.rename(directory, retired)
        except FileNotFoundError:
            pass
        try:
            os.rename(incoming, directory)
        except OSError:
            # Another build may have stored the same entry in the gap.
            if not directory.is_dir():
                raise
    except BaseException as failure:
        # An interrupt can arrive even as the retirement rename returns. Never
        # discard the backup if restoring it also fails.
        if retired.is_dir() and not directory.is_dir():
            try:
                os.rename(retired, directory)
            except OSError as rollback:
                raise failure from rollback
        raise
    finally:
        shutil.rmtree(incoming, ignore_errors=True)
        if directory.is_dir():
            shutil.rmtree(retired, ignore_errors=True)


def publish(config):
    """Publish completed stages only after the CLI has checked the original source guard."""
    pending = Path(config['writeDirectory'])
    if not pending.is_dir():
        return
    destination = Path(config['directory'])
    destination.mkdir(parents=True, exist_ok=True)
    for stage in pending.iterdir():
        if re.fullmatch(r'[a-f0-9]{64}', stage.name) and (stage / 'result.json').is_file():
            promote(stage, destination / stage.name)


def main():
    operation, path, name, environment = sys.argv[1:5]
    config = json.loads(Path(path).read_text())
    if operation == 'reuse':
        result = reuse(config, name, json.loads(environment))
    elif operation == 'save':
        result = save(config, name, json.loads(environment), sys.stdin.read())
    else:
        raise ValueError('Unknown cache operation')
    print(json.dumps({'key': result['key'], 'passedAt': result['passedAt']} if result else None))


if __name__ == '__main__':
    main()
