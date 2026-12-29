"""Verify next-development artifacts and exact integrated CI before accepting a release."""
import copy
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
from org.metadatacenter.release_timings import timed_wait
from pathlib import Path
import fnmatch
import hashlib
import json
import re
import subprocess
import time
import xml.etree.ElementTree as ET
import yaml
from org.metadatacenter.github_ci import (
    release_attestation,
    probe_exact_commit, develop_runs, finished_runs, latest_runs_by_name, run_url, GithubCIProbeError,
    unanswered_workflows,
    LOCAL_CI_STATUS_CONTEXT,
)
from org.metadatacenter.release_support.errors import ReleaseError, RetryableReleaseError
from org.metadatacenter.release_support.acceptance import ReleaseAcceptance
from org.metadatacenter.release_support.output import console
from org.metadatacenter.release_support.policy import (
    GENERATED_VERSION_FILE_GLOBS, GIT_SHA_RE, NEXT_VERSION_RE, NPM_VERSION_SURFACES,
    LICENSE_COPYRIGHT_RE, exact_marker,
    _development_only_repositories,
)
from org.metadatacenter.util.InvocationContext import invocation_environment

AGGREGATORS = {'cedar-libraries': 'ci.yml', 'cedar-project': 'ci.yml'}
# How many times one red run whose every failure came from outside CEDAR is run again. Two
# reruns absorbed every such failure of the 3.0.5 release; a third attempt that fails the same way
# is more likely an outage worth a person's attention.
OUTSIDE_FAULT_RERUNS = 2

_VERSION = re.compile(rb'[0-9]+\.[0-9]+\.[0-9]+(?:-SNAPSHOT)?')


def _version_change(old: bytes, new: bytes):
    """Find the one version transition, allowing repeated references to the same version."""
    left, right = _VERSION.findall(old), _VERSION.findall(new)
    changes = {(a, b) for a, b in zip(left, right) if a != b}
    if len(left) != len(right) or len(changes) != 1:
        return None
    source, target = changes.pop()
    return source.decode(), target.decode()


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _npm_version_only(path, old, new, versions):
    """Only the package version and the lock's root package version are stamped."""
    package = json.loads(old, object_pairs_hook=_unique_keys)
    updated = json.loads(new, object_pairs_hook=_unique_keys)
    source, target = package['version'], updated['version']
    if (not isinstance(source, str) or not isinstance(target, str) or source == target
            or not _VERSION.fullmatch(source.encode()) or not _VERSION.fullmatch(target.encode())
            or versions and versions != (source, target)):
        return False
    package['version'] = target
    if path.endswith('package-lock.json'):
        root = package['packages']['']
        if root['version'] != source:
            return False
        root['version'] = target
    # Compare serialized values to distinguish JSON booleans from numbers.
    return json.dumps(package, sort_keys=True) == json.dumps(updated, sort_keys=True)


class DevelopmentVerifier:
    @staticmethod
    def _is_mechanical_version_path(path: str) -> bool:
        return Path(path).name in {'pom.xml', 'package.json', 'package-lock.json'}

    @staticmethod
    def _is_openapi_version_path(path: str) -> bool:
        return any(fnmatch.fnmatch(path, glob) for glob in GENERATED_VERSION_FILE_GLOBS)

    @classmethod
    def _version_only(cls, path, old, new, versions):
        if not (cls._is_mechanical_version_path(path) or cls._is_openapi_version_path(path)):
            return False
        if Path(path).name in ('package.json', 'package-lock.json'):
            return _npm_version_only(path, old, new, versions)
        source, target = versions or _version_change(old, new) or (None, None)
        if not source or source == target:
            return False
        if Path(path).name == 'pom.xml':
            # Without the train source version, never infer it from an unrelated dependency.
            if not versions:
                pom = ET.fromstring(old)
                if source not in (pom.findtext('{*}version'), pom.findtext('{*}parent/{*}version'),
                                  pom.findtext('{*}properties/{*}cedar.version')):
                    return False
            # This is the exact replacement made by ReleaseVersionPreparer._stamp_maven.
            return exact_marker(source).sub(target.encode(), old) == new and old != new
        loader = json.loads if path.endswith('.json') else yaml.safe_load
        return (loader(old)['info']['version'] == source and loader(new)['info']['version'] == target
                and old.replace(source.encode(), target.encode(), 1) == new)

    @classmethod
    def _repository_diff_is_mechanical(cls, workspace: Path, repo: str, base_sha: str, runner,
                                       environment, *, manifest=None, integrated=None) -> bool:
        """Check committed bytes and modes, never a filename or a working-copy diff alone.

        The release preparer records the exact generated files, including verified component
        pins, Docker defaults and audit lock hashes. Without that inventory only a pure version
        substitution can be recognized. The status writer always requires the inventory.
        """
        root = workspace / repo
        if not root.is_dir() or not isinstance(base_sha, str) or not GIT_SHA_RE.fullmatch(base_sha):
            return False

        def git(*args):
            result = runner(['git', '-C', str(root), *args], capture_output=True, check=False,
                            env=environment)
            if result.returncode or not isinstance(result.stdout, bytes):
                raise ValueError('cannot read exact release tree')
            return result.stdout

        try:
            head = git('rev-parse', 'HEAD').decode().strip()
            if not GIT_SHA_RE.fullmatch(head):
                return False
            versions = expected = None
            if manifest is not None:
                prepared = manifest['versionPreparation']['nextDevelopment']
                source, target = manifest['sourceVersion'], manifest['nextDevelopmentVersion']
                versions = source, target
                record = prepared['repositories'][repo]
                expected = record['fileSha256']
                if (not NEXT_VERSION_RE.fullmatch(source) or not NEXT_VERSION_RE.fullmatch(target)
                        or source == target or prepared['version'] != target
                        or record['revision'] != base_sha or integrated['base'] != base_sha
                        or integrated['commit'] != head or git('rev-parse', 'HEAD^1').decode().strip() != base_sha
                        or integrated['tree'] != git('rev-parse', 'HEAD^{tree}').decode().strip()
                        or not isinstance(expected, dict) or sorted(expected) != record['changedFiles']
                        or git('status', '--porcelain', '--untracked-files=normal')):
                    return False
            raw = git('diff', '--raw', '--no-abbrev', '--no-renames', '-z', base_sha, head, '--')
            entries = raw.split(b'\0')
            if entries.pop() or len(entries) % 2:
                return False
            paths = [path.decode() for path in entries[1::2]]
            if expected is not None and sorted(paths) != sorted(expected):
                return False
            for header, path in zip(entries[::2], paths):
                mode, new_mode, before, after, status = header.decode().split()
                if status != 'M' or mode != ':' + new_mode or new_mode not in ('100644', '100755'):
                    return False
                new = git('cat-file', 'blob', after)
                if expected is not None and hashlib.sha256(new).hexdigest() != expected[path]:
                    return False
                old = git('cat-file', 'blob', before)
                if cls._version_only(path, old, new, versions):
                    continue
                if manifest is None or not cls._prepared_change(manifest, repo, path, old, new):
                    return False
            return True
        except (OSError, ValueError, KeyError, TypeError, ET.ParseError, yaml.YAMLError):
            return False

    @staticmethod
    def _prepared_change(manifest, repo, path, old, new):
        """Check the other generated edits in addition to the prepared file hashes."""
        source, target = manifest['sourceVersion'], manifest['nextDevelopmentVersion']
        if path == 'license.txt':
            year = str(dt.datetime.fromisoformat(manifest['createdAt']).year)
            text = old.decode()
            match = LICENSE_COPYRIGHT_RE.search(text)
            return bool(match and (text[:match.start(1)] + year + text[match.end(1):]).encode() == new)
        if repo == 'cedar-development' and path in ('ops/build/frontend-train.json', 'ops/frontend-train.json'):
            # Refreshing audit baselines can change only the lock hashes, in place.
            previous, updated = json.loads(old), json.loads(new)
            for a, b in zip(previous['auditBaselines'], updated['auditBaselines']):
                if not re.fullmatch('[a-f0-9]{64}', b['sha256']):
                    return False
                a['sha256'] = b['sha256']
            return (json.dumps(previous, indent=2) + '\n').encode() == new
        assignments = []
        if repo == 'cedar-development' and path == 'bin/util/set-env-generic.sh':
            assignments = ['export CEDAR_VERSION']
        elif repo == 'cedar-docker-deploy' and Path(path).name == '.env':
            assignments = ['CEDAR_DOCKER_VERSION']
        elif repo == 'cedar-docker-build' and Path(path).name == 'Dockerfile':
            assignments = ['ENV CEDAR_VERSION']
        elif repo == 'cedar-docker-build' and path == 'bin/cedar-images-base.sh':
            assignments = ['export IMAGE_VERSION', 'export CEDAR_MAVEN_VERSION']
            for name, value in (manifest.get('dockerFrontendDefaults') or {}).get('nextDevelopment', {}).items():
                prefix = f'export {name}='.encode()
                old = re.sub(rb'^' + re.escape(prefix) + rb'.*$', lambda _: prefix + value.encode(),
                             old, flags=re.MULTILINE)
        if assignments:
            for key in assignments:
                pattern = exact_marker(f'{key}={source}')
                old, count = pattern.subn(f'{key}={target}'.encode(), old)
                if not count:
                    return False
            return old == new
        # Recover the exact, previously verified pinned package before version stamping.
        frontend = manifest['frontendPreparation']
        for entry in [*frontend.get('consumers', []), *frontend.get('components', [])]:
            if entry['repository'] != repo:
                continue
            for kind in ('manifest', 'lock'):
                if entry[kind] != path:
                    continue
                content = new
                if str(Path(path).parent) in NPM_VERSION_SURFACES.get(repo, ()):
                    package = json.loads(new)
                    if package['version'] != manifest['nextDevelopmentVersion']:
                        return False
                    package['version'] = manifest['sourceVersion']
                    if kind == 'lock':
                        lock_root = package['packages']['']
                        if lock_root['version'] != manifest['nextDevelopmentVersion']:
                            return False
                        lock_root['version'] = manifest['sourceVersion']
                    content = (json.dumps(package, indent=2) + '\n').encode()
                return hashlib.sha256(content).hexdigest() == entry[kind + 'Sha256']
        return False

    def __init__(self, state, *, acceptance=None, runner=None, probe=None, sleeper=time.sleep,
                 polls=90, delay=20, timeout=1800, clock=time.monotonic, environment=None,
                 local_ci=None):
        self.state = state
        self.environment = dict(invocation_environment() if environment is None else environment)
        self.acceptance = acceptance or ReleaseAcceptance(state, environment=self.environment)
        self.runner = runner or self._command
        self.probe = probe or probe_exact_commit
        self.sleeper, self.polls, self.delay = sleeper, polls, delay
        self.timeout, self.clock = timeout, clock
        self.local_ci = local_ci or self._run_local_ci
        self.push_bases = {}

    @staticmethod
    def _command(*args, **kwargs):
        try:
            return subprocess.run(*args, **kwargs, timeout=60)
        except subprocess.TimeoutExpired as error:
            raise OSError('GitHub verification request exceeded 60 seconds') from error

    def _run_local_ci(self, repo, revision):
        from org.metadatacenter.local_ci.gates import cedar_home_from, run_here
        return run_here(cedar_home_from(self.environment), repo, revision, environment=self.environment,
                        before=self.push_bases.get((repo, revision)),
                        reporter=lambda line: console.print(f'  {line}', markup=False))

    def _answer_locally(self, evidence, repo, revision, reason):
        """Run local CI at `revision` because GitHub could not answer for it.

        Returns 'passed' or 'failed' with local CI's detail, or None when local CI does not cover
        the repository, which leaves the GitHub verdict standing. A local failure is the code's,
        so it stops the phase like a red GitHub run; a pass answers for the repository.
        """
        console.print(f'Development CI: {repo}: {reason}; running its CI here instead', markup=False)
        outcome = self.local_ci(repo, revision)
        if outcome is None or outcome.state not in {'passed', 'failed'}:
            return None
        evidence.setdefault('localFallbacks', {})[repo] = {
            'revision': revision, 'reason': reason, 'state': outcome.state, 'detail': outcome.detail,
            'record': outcome.record_path}
        if outcome.state == 'passed':
            evidence['repositories'][repo] = {'revision': revision, 'status': 'local-ci',
                                              'detail': outcome.detail, 'reason': reason}
        self.save(evidence)
        return outcome.state, outcome.detail

    def save(self, evidence):
        self.state.update_current_manifest({'developmentVerification': copy.deepcopy(evidence)})

    def run(self, manifest):
        # Snapshot byte verification and validate-local also prove that the regenerated
        # audit hashes match the next-development locks. No ledger or lock is repaired here.
        self.acceptance._remote_state_still_holds(manifest)
        self.acceptance._published_artifacts_still_hold(manifest)
        checks = self.acceptance._next_development_can_seed_train(manifest)
        evidence = copy.deepcopy(manifest.get('developmentVerification') or {})
        evidence['checks'] = checks
        evidence.setdefault('dispatches', {})
        evidence.setdefault('repositories', {})
        records = manifest.get('remoteIntegration', {}).get('completedTasks', {})
        if not records:
            raise ReleaseError('No integrated commits to verify')
        workspace = Path(manifest['versionPreparation']['nextDevelopment']['workspace'])
        # The release commits onto such a repository's develop as it finds it, so the CI there
        # answers for the repository's own work as much as for the release's, and is not gated.
        development_only = set(_development_only_repositories(manifest))
        # An operator may accept one finished red run per repository by its id, as the release
        # accepts one red develop run before it starts. The acceptance names that run alone, so a
        # later red run of the same workflow, or another workflow's, still stops the release.
        accepted = dict((manifest.get('acceptances') or {}).get('redDevelopment') or {})

        def accepted_run(repo, run):
            return (run.get('status') == 'completed' and accepted.get(repo) is not None
                    and str(run.get('id')) == accepted[repo])

        def passed(repo, run):
            return ((run.get('status') == 'completed'
                     and run.get('conclusion') in {'success', 'skipped', 'neutral'})
                    or accepted_run(repo, run))

        for record in records.values():
            if record['repository'] in development_only:
                evidence['repositories'][record['repository']] = {
                    'revision': record['develop']['commit'], 'status': 'not-gated',
                    'reason': 'Its develop moves independently of the release'}

        if manifest.get('developmentVerificationMode') == 'local-version-bump':
            local_result = self._try_local_version_bump_verification(
                manifest, workspace, records, development_only, evidence)
            if local_result is not None:
                return local_result

        from org.metadatacenter.local_ci.gates import (
            cedar_home_from, github_failed_to_start, github_outside_fault, local_answer, rerun,
            rerun_failed_jobs)
        cedar_home = cedar_home_from(self.environment)

        self.push_bases = {
            (record['repository'], record['develop']['commit']): record['develop'].get('base')
            for record in records.values()
        }

        def check_local(item):
            repo, revision = item
            return local_answer(cedar_home, repo, revision, before=self.push_bases.get(item),
                                environment=self.environment, runner=self.runner)

        complete = set()
        declined_local = set()
        gated_items = [
            (record['repository'], record['develop']['commit'])
            for record in records.values()
            if record['repository'] not in development_only
        ]
        # Consult local CI first (in parallel) so aggregators already answered locally are never
        # unnecessarily dispatched on GitHub Actions.
        with ThreadPoolExecutor(max_workers=8) as pool:
            initial_local = dict(zip(gated_items, pool.map(check_local, gated_items)))
        for repo, revision in gated_items:
            answer = initial_local[(repo, revision)]
            if answer.green:
                evidence['repositories'][repo] = {'revision': revision, 'status': 'local-ci',
                                                  'detail': answer.detail}
                complete.add(repo)
        # The intent is durable before dispatch: an ambiguous response is reconciled
        # with exact-SHA dispatch runs, never blindly dispatched a second time.
        for record in records.values():
            repo, revision = record['repository'], record['develop']['commit']
            if repo in complete or repo in development_only:
                continue
            if repo in evidence['dispatches'] and evidence['dispatches'][repo]['revision'] != revision:
                raise ReleaseError(f'{repo} dispatch evidence names a different revision')
            if repo not in AGGREGATORS or repo in evidence['dispatches']:
                continue
            dispatch = {'revision': revision, 'requestedAt': dt.datetime.now(dt.timezone.utc).isoformat()}
            evidence['dispatches'][repo] = dispatch
            self.save(evidence)
            result = self.runner(['gh', 'workflow', 'run', AGGREGATORS[repo], '--repo',
                f'metadatacenter/{repo}', '--ref', 'develop'],
                text=True, capture_output=True, check=False, env=self.environment)
            if result.returncode:
                raise ReleaseError(f'{repo} verification dispatch has an uncertain outcome; '
                    'resume to reconcile its exact-commit workflow run before dispatching again')
        deadline = self.clock() + self.timeout
        last_pending, last_report = None, float('-inf')
        for attempt in range(self.polls):
            pending = []
            failures = []
            if attempt > 0:
                remaining_items = [
                    (record['repository'], record['develop']['commit'])
                    for record in records.values()
                    if record['repository'] not in complete
                    and record['repository'] not in development_only
                ]
                with ThreadPoolExecutor(max_workers=8) as pool:
                    local_answers = dict(zip(remaining_items, pool.map(check_local, remaining_items)))
                for repo, revision in remaining_items:
                    answer = local_answers[(repo, revision)]
                    if answer.green:
                        evidence['repositories'][repo] = {'revision': revision, 'status': 'local-ci',
                                                          'detail': answer.detail}
                        complete.add(repo)
            candidates = [(record['repository'], record['develop']['commit'])
                          for record in records.values()
                          if record['repository'] not in complete
                          and record['repository'] not in development_only
                          and any((workspace / record['repository'] / '.github' / 'workflows').glob('*.y*ml'))]

            def probe_one(item):
                repo, revision = item
                if self.clock() >= deadline:
                    return ReleaseError('Next-development CI is still pending at the time limit; use release resume')
                try:
                    return self.probe(repo, revision, runner=self.runner, environment=self.environment,
                                      delays=(1, 3), reporter=None)
                except GithubCIProbeError as error:
                    return error

            with ThreadPoolExecutor(max_workers=8) as pool:
                probes = dict(zip(candidates, pool.map(probe_one, candidates)))
            for record in records.values():
                repo, revision = record['repository'], record['develop']['commit']
                if repo in complete or repo in development_only:
                    continue
                if self.clock() >= deadline:
                    self.save(evidence)
                    raise ReleaseError('Next-development CI is still pending at the time limit; use release resume')
                if not (workspace / repo).is_dir():
                    raise ReleaseError(f'Missing prepared development repository: {repo}')
                workflows = workspace / repo / '.github' / 'workflows'
                if not any(workflows.glob('*.y*ml')):
                    evidence['repositories'][repo] = {'revision': revision, 'status': 'no-workflow',
                        'reason': 'No workflow in the prepared source; release build gates apply'}
                    complete.add(repo)
                    continue
                try:
                    probe = probes[(repo, revision)]
                    if isinstance(probe, Exception):
                        raise probe
                except GithubCIProbeError as error:
                    raise RetryableReleaseError(str(error)) from error
                runs = finished_runs(develop_runs(probe.runs, revision))
                if repo in AGGREGATORS:
                    requested = dt.datetime.fromisoformat(evidence['dispatches'][repo]['requestedAt'])
                    # GitHub timestamps have second precision; use the request's second.
                    requested = requested.replace(microsecond=0)
                    runs = [r for r in runs if r.get('event') == 'workflow_dispatch'
                            and r.get('path') == '.github/workflows/' + AGGREGATORS[repo]
                            and dt.datetime.fromisoformat(r['created_at'].replace('Z','+00:00')) >= requested]
                latest = latest_runs_by_name(runs)
                evidence['repositories'][repo] = {'revision': revision, 'runs': [
                    dict({'id': r.get('id'), 'name': r.get('name'), 'url': run_url(r),
                          'status': r.get('status'), 'conclusion': r.get('conclusion')},
                         **({'accepted': True} if accepted_run(repo, r) else {}))
                    for r in latest.values()]}
                repo_pending, repo_failures, code_failed = [], [], False
                # Why GitHub cannot answer for this commit, when local CI could answer instead.
                unanswerable = None
                # An aggregator is judged by its dispatched run alone, so a cancelled one leaves
                # `latest` empty and its other workflows are not asked about.
                cancelled = [] if repo in AGGREGATORS else unanswered_workflows(
                    develop_runs(probe.runs, revision))
                if cancelled:
                    unanswerable = f'GitHub cancelled every run of {", ".join(cancelled)}'
                    # A workflow nobody answered for holds the commit back, whatever its siblings
                    # concluded, until local CI answers or somebody reruns it.
                    repo_pending.extend(f'{repo} {name}: every run was cancelled; rerun it'
                                        for name in cancelled)
                elif not latest:
                    repo_pending.append(f'{repo}: waiting for exact-commit CI')
                for name, run in latest.items():
                    if run.get('status') != 'completed':
                        repo_pending.append(f'{repo} {name}: {run.get("status")}')
                    elif not passed(repo, run) and github_failed_to_start(
                            repo, run, runner=self.runner, environment=self.environment):
                        reruns = evidence.setdefault('reruns', {})
                        if str(run.get('id')) not in reruns:
                            reruns[str(run.get('id'))] = rerun(
                                repo, run.get('id'), runner=self.runner,
                                environment=self.environment) or 'requested'
                            self.save(evidence)
                        elif repo not in AGGREGATORS:
                            unanswerable = f'GitHub failed to start {name} again after a rerun'
                        repo_pending.append(f'{repo} {name}: GitHub failed to start it; rerun requested')
                    elif not passed(repo, run) and (fault := github_outside_fault(
                            repo, run, runner=self.runner, environment=self.environment)):
                        outcome = self._rerun_outside_fault(evidence, repo, name, run, fault, rerun_failed_jobs)
                        if outcome is None:
                            repo_pending.append(f'{repo} {name}: {fault}; its failed jobs are running again')
                        else:
                            repo_failures.append(f'{repo} {name}: {run.get("conclusion")} {run_url(run)} ({outcome})')
                            if repo not in AGGREGATORS:
                                unanswerable = f'{name} on GitHub: {outcome}'
                    elif not passed(repo, run):
                        repo_failures.append(f'{repo} {name}: {run.get("conclusion")} {run_url(run)}')
                        code_failed = True
                if unanswerable and not code_failed and repo not in declined_local:
                    # Local CI runs every workflow of the repository, so its answer replaces GitHub's
                    # for all of them. A run that failed in the code is still reported as it is.
                    local = self._answer_locally(evidence, repo, revision, unanswerable)
                    if local is not None:
                        state, detail = local
                        if state == 'passed':
                            complete.add(repo)
                            continue
                        failures.append(f'{repo}: local CI failed: {detail}')
                        continue
                    declined_local.add(repo)
                    console.print(
                        f'Development CI: {repo}: local CI cannot answer for {revision[:8]}; leaving GitHub verdict',
                        markup=False)
                if latest and not repo_pending and not repo_failures:
                    complete.add(repo)
                pending.extend(repo_pending)
                failures.extend(repo_failures)
            self.save(evidence)
            if failures:
                raise ReleaseError('Next-development CI failed:\n' + '\n'.join(failures))
            if not pending:
                # A sibling move during an aggregator run invalidates its proof.
                self.acceptance._remote_state_still_holds(manifest)
                evidence['completedAt'] = dt.datetime.now(dt.timezone.utc).isoformat()
                self.save(evidence)
                return evidence
            now = self.clock()
            if pending != last_pending or now - last_report >= 60:
                console.print(f'Development CI: {len(pending)} pending; ' + '; '.join(pending), markup=False)
                last_pending, last_report = list(pending), now
            if attempt + 1 < self.polls:
                timed_wait('ci', self.sleeper, max(0, min(self.delay, deadline - self.clock())))
        raise ReleaseError('Next-development CI is still pending after bounded waiting; '
                           'release resume continues verification without rebuilding or redispatching')

    def _rerun_outside_fault(self, evidence, repo, name, run, fault, rerun_failed_jobs):
        """Run a red run's failed jobs again when every failure came from outside CEDAR.

        Each run is rerun at most OUTSIDE_FAULT_RERUNS times, once per failed attempt, and the
        ledger records every request so a resumed release neither repeats one nor exceeds the
        bound. Returns None while a rerun is requested or running, else why the run stays red.
        """
        reruns = evidence.setdefault('outsideFaultReruns', {})
        entry = reruns.setdefault(str(run.get('id')), {'repository': repo, 'workflow': name, 'requests': []})
        attempt = str(run.get('run_attempt') or 1)
        if any(request['afterAttempt'] == attempt for request in entry['requests']):
            return None
        if len(entry['requests']) >= OUTSIDE_FAULT_RERUNS:
            return f'{fault}; still failing after {len(entry["requests"])} reruns'
        refusal = rerun_failed_jobs(repo, run.get('id'), runner=self.runner, environment=self.environment)
        entry['requests'].append({'afterAttempt': attempt, 'reason': fault,
                                  'requestedAt': dt.datetime.now(dt.timezone.utc).isoformat(),
                                  **({'refusal': refusal} if refusal else {})})
        self.save(evidence)
        if refusal:
            return f'{fault}; GitHub refused the rerun: {refusal}'
        console.print(f'Development CI: {repo} {name} failed outside CEDAR ({fault}); '
                      f'running its failed jobs again ({len(entry["requests"])} of {OUTSIDE_FAULT_RERUNS})',
                      markup=False)
        return None

    def _try_local_version_bump_verification(self, manifest, workspace, records, development_only, evidence):
        """Fast-path mechanical next-development version bumps via local cedar-project + commit statuses.

        Falls back to None (remote GitHub Actions verification) if any gated repository touches a
        path outside the mechanical version/pin allowlist or lacks the prepared workspace.
        """
        sources = manifest.get('sourceRepositories') or {}
        gated = [record for record in records.values() if record['repository'] not in development_only]
        if not gated or not any(item['repository'] == 'cedar-project' for item in gated):
            return None

        def verified_tree(record):
            repo = record['repository']
            return self._repository_diff_is_mechanical(
                workspace, repo, sources.get(repo, ''), self.runner, self.environment,
                manifest=manifest, integrated=record['develop'])

        for record in gated:
            repo = record['repository']
            if not verified_tree(record):
                console.print(
                    f'Development CI: {repo} has non-mechanical changes; using remote GitHub verification.',
                    markup=False,
                )
                return None
        project_root = workspace / 'cedar-project'
        wrapper = project_root / 'mvnw'
        if not wrapper.is_file():
            return None
        attempt_dir = Path(manifest['frontendPreparation']['workspace']).parent
        local_m2 = attempt_dir / 'build-cache' / 'nextDevelopment' / 'm2' / 'repository'
        threads = manifest.get('buildConcurrency', {}).get('mavenThreads', 4)
        trees = {record['repository']: record['develop']['tree'] for record in gated}
        if not evidence.get('localProjectPassed') or evidence.get('localProjectTrees') != trees:
            console.print(
                f'Development CI: all {len(gated)} gated repositories contain mechanical version/pin '
                f'bumps; running local cedar-project verification (-T {threads}).',
                markup=False,
            )
            cmd = [
                str(wrapper), '--batch-mode', '--no-transfer-progress',
                f'-Dmaven.repo.local={local_m2}', 'test', '-T', str(threads),
            ]
            result = subprocess.run(
                cmd, cwd=str(project_root), env=self.environment,
                text=True, capture_output=True, check=False,
            )
            if result.returncode:
                tail = '\n'.join((result.stderr or result.stdout or '').splitlines()[-40:])
                raise ReleaseError(f'Local next-development cedar-project verification failed:\n{tail}')
            if not all(verified_tree(record) for record in gated):
                return None
            evidence['localProjectTrees'] = trees
            evidence['localProjectPassed'] = True
            self.save(evidence)

        def post_one(record):
            repo = record['repository']
            revision = record['develop']['commit']
            workflows = workspace / repo / '.github' / 'workflows'
            if not any(workflows.glob('*.y*ml')):
                return repo, {
                    'revision': revision,
                    'status': 'no-workflow',
                    'reason': 'No workflow in the prepared source; release build gates apply',
                }
            desc = release_attestation(
                revision, f"mechanical {manifest['nextDevelopmentVersion']} advance; "
                "verified via local cedar-project"
            )
            posted = self.runner(
                [
                    'gh', 'api', '--method', 'POST',
                    f'repos/metadatacenter/{repo}/statuses/{revision}',
                    '-f', 'state=success',
                    '-f', f'context={LOCAL_CI_STATUS_CONTEXT}',
                    '-f', f'description={desc}',
                ],
                text=True, capture_output=True, check=False, env=self.environment,
            )
            if getattr(posted, 'returncode', 1):
                detail = (getattr(posted, 'stderr', '') or getattr(posted, 'stdout', '')).strip()
                raise RetryableReleaseError(
                    f'could not post {LOCAL_CI_STATUS_CONTEXT} on {repo} {revision[:8]}: {detail}'
                )
            return repo, {
                'revision': revision,
                'status': 'local-ci',
                'detail': desc,
            }

        with ThreadPoolExecutor(max_workers=8) as pool:
            for repo, entry in pool.map(post_one, gated):
                evidence['repositories'][repo] = entry
        self.acceptance._remote_state_still_holds(manifest)
        evidence['mode'] = 'local-version-bump'
        evidence['completedAt'] = dt.datetime.now(dt.timezone.utc).isoformat()
        self.save(evidence)
        return evidence


def verify_active_development(state, verifier=None):
    manifest, _ = state.read_current_manifest()
    if manifest.get('phase') == 'development-verified':
        return manifest
    if manifest.get('phase') not in {'artifacts-published', 'verifying-development', 'development-verification-failed'}:
        raise ReleaseError(f'Cannot verify development from {manifest.get("phase")}')
    state.update_current_manifest({'phase':'verifying-development', 'failure':None})
    try:
        evidence = (verifier or DevelopmentVerifier(state)).run(manifest)
    except RetryableReleaseError as error:
        state.update_current_manifest({'phase':'development-verification-failed','failure':str(error)})
        raise
    except (ReleaseError, OSError) as error:
        state.update_current_manifest({'phase':'development-verification-failed','failure':str(error)})
        raise ReleaseError(str(error)) from error
    completed, _ = state.update_current_manifest({'phase':'development-verified',
        'developmentVerification':evidence, 'failure':None})
    return completed
