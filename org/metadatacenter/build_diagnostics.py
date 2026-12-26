"""Retain bounded, allowlisted build and test evidence before isolated build cleanup."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import uuid

REPORT_DIRECTORIES = {'test-reports', 'test-results', 'playwright-report', 'surefire-reports',
                      'failsafe-reports', 'coverage'}
SKIP_DIRECTORIES = {'node_modules', '.git', '.angular', 'npm-cache'}
COMMAND_LOG = '.cedar-build-commands.log'
# Where a bundle keeps npm's debug logs. A workspace file is retained only inside a report
# directory, so none can land at the same path, or at the command log's.
NPM_LOGS = 'npm-logs'
MAX_BYTES = 250 * 1024 * 1024


def _npm_debug_logs(directory):
    if directory is None:
        return []
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        return []
    return sorted(path for path in directory.glob('*.log') if path.is_file() and not path.is_symlink())


def _within(path, scope):
    try:
        Path(path).resolve().relative_to(Path(scope).resolve())
        return True
    except (OSError, ValueError):
        return False


def _evidence_priority(relative):
    """Keep named failures before scratch recordings from every completed browser test."""
    if any(part.startswith('.playwright-artifacts-') for part in relative.parts):
        return 4
    if {'test-results', 'surefire-reports', 'failsafe-reports'}.intersection(relative.parts):
        return 1
    if 'coverage' in relative.parts:
        return 3
    return 2


def retain_failure(workspace, cedar_home, *, limit=MAX_BYTES, npm_logs=None, command_log=None, scope=None):
    """Copy a failed build's evidence out of its workspace before the workspace is deleted.

    `npm_logs` is the directory npm writes its debug logs to. It lies outside the workspace, in
    the build's npm cache, and its logs are the only record of what an install did. They are small
    and come first, so a large test report cannot crowd them out of the budget.

    `command_log` is the file the build's commands write their output to. It also lies outside the
    workspace, and comes next, as the bundle's COMMAND_LOG.

    `scope` is the private temporary directory the build was given. The workspace is swept only
    when it lies inside it: a workspace anywhere else, such as /tmp, holds other sessions' reports
    and sources, and once a single failure copied 25,747 of them.
    """
    workspace = Path(workspace)
    swept = scope is not None and _within(workspace, scope)
    destination = Path(cedar_home) / '.cedar' / 'build-reports' / 'failures' / (
        datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex[:8])
    destination.mkdir(parents=True, mode=0o700)
    copied, skipped, unreadable, total = [], [], [], 0

    def keep(source, target):
        nonlocal total
        output = destination / target
        try:
            size = source.stat().st_size
            if total + size > limit:
                skipped.append(str(target))
                return
            output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copyfile(source, output)
            output.chmod(0o600)
        except OSError as error:
            # A test process that is still ending may take its files with it. The rest of the
            # evidence is worth keeping, and a bundle without a manifest is never cleaned up.
            output.unlink(missing_ok=True)
            unreadable.append({'path': str(target), 'error': error.strerror or str(error)})
            return
        copied.append(str(target))
        total += size

    for source in _npm_debug_logs(npm_logs):
        keep(source, Path(NPM_LOGS) / source.name)
    if command_log is not None and Path(command_log).is_file() and not Path(command_log).is_symlink():
        keep(Path(command_log), Path(COMMAND_LOG))
    candidates = []
    for directory, children, files in os.walk(workspace, followlinks=False) if swept else ():
        root = Path(directory)
        children[:] = sorted(name for name in children
                             if name not in SKIP_DIRECTORIES and not (root / name).is_symlink())
        relative = root.relative_to(workspace)
        for name in sorted(files):
            source = root / name
            if source.is_symlink():
                continue
            if not REPORT_DIRECTORIES.intersection(relative.parts):
                continue
            candidates.append(source.relative_to(workspace))
    # Playwright scratch directories sort before the named failing-test directories.
    # With tracing enabled they can exhaust the entire budget before a failure's
    # screenshot, error context or trace is visited. Retain those reports first.
    for relative in sorted(candidates, key=lambda path: (_evidence_priority(path), path.as_posix())):
        keep(workspace / relative, relative)
    (destination / 'manifest.json').write_text(json.dumps({
        'kind': 'cedar-failed-build-diagnostics', 'createdAt': datetime.now(timezone.utc).isoformat(),
        'workspace': str(workspace), 'workspaceSwept': swept, 'bytes': total, 'limitBytes': limit,
        'files': copied, 'omittedForSize': skipped, 'unreadable': unreadable,
    }, indent=2) + '\n')
    return destination


@contextmanager
def failure_diagnostics(workspace, cedar_home, report, *, npm_logs=None, command_log=None, scope=None):
    outcome = {'exitCode': None}
    try:
        yield outcome
    finally:
        # None also covers exceptions/interruptions before a command returned.
        if outcome['exitCode'] != 0:
            try:
                path = retain_failure(workspace, cedar_home, npm_logs=npm_logs,
                                      command_log=command_log, scope=scope)
                report(f'Failed build diagnostics: {path}', markup=False)
            except (OSError, TypeError, ValueError) as error:
                report(f'Could not retain failed build diagnostics: {error}', markup=False)


def prune_failures(cedar_home, *, days=14, max_bytes=1024 * 1024 * 1024, apply=False, now=None):
    """Only completed, recognized diagnostic bundles; dry-run unless explicitly applied."""
    import re
    now = now or datetime.now(timezone.utc)
    if days < 0 or max_bytes < 0:
        raise ValueError('Retention age and byte budget must be nonnegative')
    root = Path(cedar_home) / '.cedar/build-reports/failures'
    if root.is_symlink():
        raise ValueError('Refusing a symlinked diagnostic root')
    if not root.exists():
        return []
    bundles = []
    for directory in root.iterdir():
        if directory.is_symlink() or not directory.is_dir() or not re.fullmatch(r'\d{8}T\d{6}Z-[0-9a-f]{8}', directory.name):
            continue
        manifest = directory / 'manifest.json'
        if manifest.is_symlink() or not manifest.is_file():
            continue
        try:
            record = json.loads(manifest.read_text())
            if not isinstance(record, dict) or record.get('kind') != 'cedar-failed-build-diagnostics':
                continue
            created = datetime.fromisoformat(record['createdAt'])
            if created.tzinfo is None or created > now:
                continue
            size = sum((Path(path) / name).stat().st_size
                       for path, children, files in os.walk(directory, followlinks=False)
                       for name in files if not (Path(path) / name).is_symlink())
            bundles.append((created, directory, size, manifest.read_bytes()))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    retained = 0
    result = []
    for created, directory, size, expected_manifest in sorted(bundles, reverse=True):
        expired = (now - created).total_seconds() >= days * 86400
        over_budget = retained + size > max_bytes
        selected = expired or over_budget
        if not selected:
            retained += size
        item = {'path': str(directory), 'bytes': size, 'action': 'keep',
                'reason': 'age' if expired else 'budget' if over_budget else 'within retention'}
        if selected:
            item['action'] = 'would remove'
            if apply:
                # Recheck after inventory; never follow a replaced root or bundle.
                if root.is_symlink() or directory.is_symlink() or (directory / 'manifest.json').is_symlink():
                    raise ValueError('Diagnostic bundle changed to a symlink during cleanup')
                if (directory / 'manifest.json').read_bytes() != expected_manifest:
                    raise ValueError('Diagnostic bundle changed during cleanup')
                shutil.rmtree(directory)
                item['action'] = 'removed'
        result.append(item)
    return result
