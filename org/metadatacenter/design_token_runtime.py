"""Read-only comparison of token consumers with the selected reactor build.

This checks source and artifact identity, not process health or HTTP-served bytes.
The reactor's deployment verification remains the latter's authority.
"""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tarfile

from org.metadatacenter.component_pins import CONFIG, PICKER_PRODUCER, STANDALONE_PICKER, workspace_consumers
from org.metadatacenter.reactor_evidence import source_identity

TOKEN_PACKAGE = '@org.metadatacenter/cedar-design-tokens'


def _digest(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
        raise ValueError('Invalid reactor content digest')
    return value


def _offline_hosts(home):
    inventory = home / CONFIG
    if not inventory.is_file():
        return set()
    config = json.loads(inventory.read_text())
    deployed = {app['repository'] for app in config.get('frontends', [])}
    for component in config.get('components', []):
        if component.get('publishedName') == TOKEN_PACKAGE:
            deployed.update(c['repository'] for c in component.get('consumers', []))
            return {c['repository'] for c in workspace_consumers(home, component)} - deployed
    return set()


def _check_offline_package(root, artifact):
    """An independent tool has an installed registry package, never a reactor bundle."""
    installed = root / 'node_modules' / TOKEN_PACKAGE
    if not installed.resolve().is_relative_to(root):
        raise ValueError('token package resolves outside the checkout')
    pin = json.loads((root / 'package.json').read_text())['dependencies'][TOKEN_PACKAGE]
    lock = json.loads((root / 'package-lock.json').read_text())['packages']
    actual = json.loads((installed / 'package.json').read_text())
    if not pin or any(version != pin for version in (
            lock['']['dependencies'][TOKEN_PACKAGE], lock['node_modules/' + TOKEN_PACKAGE]['version'],
            actual.get('version'))):
        raise ValueError('token pin, lock and installed version disagree')
    with tarfile.open(artifact, 'r:gz') as archive:
        expected = json.load(archive.extractfile('package/package.json'))
        # The reactor stamps its own build provenance. Compare the remaining metadata
        # (including exports) and every distributed file against the verified tarball.
        for manifest in (actual, expected):
            manifest.pop('version', None)
            manifest.pop('cedarBuildInfo', None)
        if expected != actual or actual.get('name') != TOKEN_PACKAGE:
            raise ValueError('token package metadata differs from the selected build')
        files = {p.relative_to(installed).as_posix(): p for p in installed.rglob('*')
                 if p.is_file() and p != installed / 'package.json'}
        checked = 0
        for member in archive:
            if not member.isfile() or member.name == 'package/package.json':
                continue
            path = files.pop(member.name.removeprefix('package/'), None)
            if path is None or path.is_symlink() or path.read_bytes() != archive.extractfile(member).read():
                raise ValueError(f'installed token file differs from selected build: {member.name}')
            checked += 1
        if not checked or files:
            raise ValueError('installed token file inventory differs from the selected build')
    return {'repo': root.name, 'version': pin, 'files': checked}


def inspect_runtime(home, repos=None):
    home = Path(home).resolve()
    store = home / '.reactor'
    result = {'state': 'missing', 'build': None, 'tokenArtifact': None, 'repositories': [], 'errors': []}
    if not (store / 'runtime.json').is_file():
        result['errors'].append('No selected reactor runtime; run cedarcli build frontends')
        return result
    try:
        selected = json.loads((store / 'runtime.json').read_text())
        build = _digest(selected['build'])
        result['build'] = build
        content = (store / 'builds' / (build + '.json')).read_bytes()
        if hashlib.sha256(content).hexdigest() != build:
            raise ValueError('Selected reactor build record does not match its digest')
        record = json.loads(content)
        if record.get('schemaVersion') != 1 or record['packages'] != selected['packages']:
            raise ValueError('Runtime package selection differs from its build record')
        packages = selected['packages']
        result['tokenArtifact'] = _digest(packages['cedar-design-tokens'])
        for name, digest in packages.items():
            digest = _digest(digest)
            artifact = store / 'artifacts' / (digest + '.tgz')
            if hashlib.sha256(artifact.read_bytes()).hexdigest() != digest:
                raise ValueError(f'Reactor artifact does not match its digest: {name}')
        records = record['repositories']
        if 'cedar-design-tokens' not in records:
            raise ValueError('Selected build has no token source evidence')
        selected_repos = set(repos or [])
        if not repos:
            # Discover current consumers too: a newly added host cannot disappear from the
            # report merely because the older build did not know about it.
            for manifest in [*home.glob('cedar-*/package.json'), *home.glob('cedar-*/*-src/package.json')]:
                try:
                    package = json.loads(manifest.read_text())
                    sections = [package.get(section) or {} for section in
                                ('dependencies', 'devDependencies', 'optionalDependencies')]
                except (OSError, ValueError, AttributeError) as error:
                    # One unreadable manifest leaves that checkout unjudged, not every other one.
                    result['errors'].append(f'{manifest.relative_to(home)}: cannot be read: {error}')
                    continue
                if any(TOKEN_PACKAGE in section for section in sections):
                    name = str(manifest.parent.relative_to(home))
                    # The picker now ships in the value-constraint designer. An old standalone
                    # checkout still declares tokens. Require evidence for the actual producer
                    # while leaving explicitly selected checks and older builds intact.
                    if (name == STANDALONE_PICKER and package.get('name') == name
                            and name not in records):
                        name = PICKER_PRODUCER
                    selected_repos.add(name)
        seen = set()
        for name, entry in sorted(records.items()):
            path = Path(name)
            if path.is_absolute() or '..' in path.parts or not (home / path).resolve().is_relative_to(home):
                raise ValueError('Invalid source path in reactor build')
            reads_tokens = name == 'cedar-design-tokens' or any(
                edge['dependency'] == TOKEN_PACKAGE for edge in entry['dependencies'])
            if not reads_tokens or (repos and name != 'cedar-design-tokens'
                                    and path.parts[0] not in selected_repos and name not in selected_repos):
                continue
            seen.update((name, path.parts[0]))
            for edge in entry['dependencies']:
                package = edge['dependency'].rsplit('/', 1)[-1]
                if packages.get(package) != edge['sha256']:
                    raise ValueError(f'{name}: dependency differs from selected artifact: {package}')
            built = entry['source']
            current = source_identity(home / path)
            result['repositories'].append({
                'repo': name, 'state': 'current' if current['sourceSha256'] == _digest(built['sourceSha256']) else 'stale',
                'builtRevision': built['revision'], 'currentRevision': current['revision'],
                'builtSourceSha256': built['sourceSha256'], 'currentSourceSha256': current['sourceSha256'],
                'dirty': current['dirty'],
            })
        missing = selected_repos - seen
        offline = _offline_hosts(home) if missing else set()
        for name in sorted(missing):
            if name not in offline:
                result['errors'].append(f'{name}: no selected reactor token-consumer evidence')
                continue
            try:
                summary = _check_offline_package(home / name, store / 'artifacts' / (result['tokenArtifact'] + '.tgz'))
                result.setdefault('offlinePackages', []).append(summary)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, tarfile.TarError) as error:
                result['errors'].append(f'{name}: {error}')
        result['state'] = ('invalid' if result['errors'] else 'stale'
                           if any(row['state'] == 'stale' for row in result['repositories']) else 'current')
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.CalledProcessError) as error:
        result['state'] = 'invalid'
        result['errors'].append(str(error))
    return result


def print_runtime(report):
    print(f"Selected reactor token runtime: {report['state']}")
    if report['build']:
        print(f"  build: {report['build']}")
        print(f"  token artifact: {report['tokenArtifact']}")
    for row in report['repositories']:
        print(f"  {row['repo']}: {row['state']} "
              f"(built {row['builtRevision'][:12]} / source {row['builtSourceSha256'][:12]}, "
              f"current {row['currentRevision'][:12]} / source {row['currentSourceSha256'][:12]})")
    for row in report.get('offlinePackages', []):
        print(f"  {row['repo']}: offline package {row['version']}, {row['files']} files match the selected build")
    for error in report['errors']:
        print(f'  {error}')
    if report['state'] != 'current':
        print('  Run cedarcli build frontends to build and deploy current working-tree sources.')
    print('  Source/artifact comparison only; served-byte verification and smoke run during the frontend build.')
