"""CEDAR train survey."""
from __future__ import annotations
from org.metadatacenter.util.InvocationContext import invocation_environment
from dataclasses import dataclass
from org.metadatacenter import github_rules
from org.metadatacenter.github_ci import (
    GREEN_CONCLUSIONS,
    GithubCIProbeError,
    develop_runs,
    finished_runs,
    latest_runs_by_name,
    probe_exact_commit,
    run_url,
    unanswered_workflows,
)
from org.metadatacenter.util.Util import Util
from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
import json
import subprocess
from org.metadatacenter.train_support import git as _git_component
from org.metadatacenter.train_support import output as _output_component
from org.metadatacenter.train_support import policy as _policy_component


def _open_work():
    """Local work in a train source repository that GitHub has not got.

        A train captures its sources from `metadatacenter/develop` on GitHub, so anything left
        uncommitted, or committed and not pushed, is simply absent from it. Nothing says so: the
        train reports success, its images are built and verified, and the change someone believed
        they were shipping is not in any of them. Refusing costs a second; the alternative is found
        later, if at all.

        Untracked files do not count, for the reason the release preflight gives: they are ordinary
        in a development tree. A modified tracked file is work someone may believe is in the train.

        A repository that is not checked out here holds no local work by definition, so it is not a
        finding — the train reads GitHub, not this machine.
        """
    cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not cedar_home:
        raise ValueError('CEDAR_HOME is not set')
    ops = Path(cedar_home) / 'cedar-development' / 'ops'
    try:
        build = json.loads((ops / 'build/build-train.json').read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f'cannot read build-train configuration: {error}') from error

    findings = []
    for repository in build.get('repositories', []):
        root = Path(cedar_home) / repository
        if not (root / '.git').exists():
            continue
        code, dirty, _ = _git_component._git(root, 'status', '--porcelain', '--untracked-files=no')
        if code != 0:
            findings.append(f'{repository} is not a readable git repository')
            continue
        if dirty:
            count = len(dirty.splitlines())
            findings.append(
                f'{repository} has {count} uncommitted change(s), which the train cannot see')
        code, ahead, _ = _git_component._git(root, 'rev-list', '--count', 'origin/develop..develop')
        if code == 0 and ahead.isdigit() and int(ahead) > 0:
            findings.append(
                f'{repository} has {ahead} unpushed commit(s) on develop, '
                'which the train cannot see')
    return findings


def _source_alignment(max_workers=12):
    """Require every local source checkout to describe the remote train source exactly.

    One `ls-remote` per repository answers this, and forty-odd of them in series is the
    largest part of what a rehearsal costs. They are independent network round trips, so they
    run together, the way `releasability_survey` and the anonymous readability check already
    ask their own questions. The findings are ordered by repository rather than by whichever
    round trip returned first, because a report that reorders itself between runs is hard to
    compare against the last one.
    """
    cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not cedar_home:
        raise ValueError('CEDAR_HOME is not set')
    ops = Path(cedar_home) / 'cedar-development' / 'ops'
    try:
        build = json.loads((ops / 'build/build-train.json').read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f'cannot read build-train configuration: {error}') from error

    def aligned(repository):
        """Every finding this one repository has, in the order the checks ask."""
        found = []
        root = Path(cedar_home) / repository
        if not (root / '.git').exists():
            return found
        code, branch, _ = _git_component._git(root, 'rev-parse', '--abbrev-ref', 'HEAD')
        if code != 0:
            return found
        code, local, _ = _git_component._git(root, 'rev-parse', 'refs/heads/develop')
        if code != 0:
            found.append(f'{repository} has no local develop branch')
            return found
        # What matters is the commit checked out, which is what the stack ran and the smoke record
        # names. A checkout detached at develop's head holds develop exactly; one on another commit
        # does not, whatever its branch is called.
        _code, checked_out, _ = _git_component._git(root, 'rev-parse', 'HEAD')
        if branch != 'develop' and checked_out != local:
            where = 'a detached HEAD' if branch == 'HEAD' else branch
            found.append(f'{repository} is on {where}, not develop')
        code, remote, detail = _git_component._git(
            root, 'ls-remote', '--heads', 'origin', 'refs/heads/develop')
        if code != 0 or not remote:
            found.append(
                f'{repository} cannot read origin/develop'
                + (f': {detail.splitlines()[-1]}' if detail else ''))
            return found
        remote_sha = remote.split()[0]
        if local != remote_sha:
            found.append(
                f'{repository} local develop is {local[:8]}, but GitHub develop is '
                f'{remote_sha[:8]}')
        return found

    repositories = build.get('repositories', [])
    if not repositories:
        return []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        per_repository = list(pool.map(aligned, repositories))
    return [finding for found in per_repository for finding in found]


def releasability_survey(source, max_workers=12):
    """Which repositories have moved off the commits a train captured.

    A release stamps a train's exact commits and refuses any repository whose develop has left
    them, so a completed train stops being releasable the moment anything lands in one of the
    forty-four. That refusal is otherwise met at `release plan`, after the train has already
    been built and paid for. One ls-remote per repository answers it while the answer can still
    change what an operator does next.

    Returns the repositories that moved, those whose develop could not be read, and how many
    the train captured.
    """
    cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not cedar_home:
        raise ValueError('CEDAR_HOME is not set')
    recorded = source.get('repositories', {}) if isinstance(source, dict) else {}
    if not recorded:
        raise ValueError('this train recorded no source repositories')

    def head(item):
        repository, _revision = item
        root = Path(cedar_home) / repository
        tracked = (root / '.git').exists()
        code, output, _detail = _git_component._git(
            root if tracked else Path(cedar_home),
            'ls-remote',
            'origin' if tracked else f'https://github.com/metadatacenter/{repository}.git',
            'refs/heads/develop',
        )
        if code != 0 or not output:
            return repository, None
        return repository, output.split()[0]

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        results = list(pool.map(head, sorted(recorded.items())))
    moved = [name for name, sha in results if sha is not None and sha != recorded[name]]
    unreadable = [name for name, sha in results if sha is None]
    return moved, unreadable, len(recorded)


def _github_verdicts(repository, revision, report):
    """One verdict per workflow GitHub Actions ran at the commit, or one saying why none answers."""
    from org.metadatacenter.local_ci.gates import github_failed_to_start
    try:
        probe = probe_exact_commit(
            repository, revision, reporter=report, environment=invocation_environment())
    except GithubCIProbeError as error:
        return [_policy_component.SourceCIVerdict(repository, revision, '', 'error', str(error))]
    ran = develop_runs(probe.runs, revision)
    runs = finished_runs(ran)
    if not runs:
        return [_policy_component.SourceCIVerdict(
            repository, revision, '', 'missing',
            f'every CI run for {revision[:8]} was cancelled; rerun it' if ran
            else f'no CI run for {revision[:8]} after bounded indexing grace')]
    verdicts = []
    newest = latest_runs_by_name(ran)
    for name in unanswered_workflows(ran):
        record = newest.get(name, {})
        owner = record.get('repository')
        verdicts.append(_policy_component.SourceCIVerdict(
            repository, revision, name, 'missing',
            f'every {name} run for {revision[:8]} was cancelled; rerun it',
            run_url(record), str(record.get('id') or ''),
            owner.get('full_name', '') if isinstance(owner, dict) else ''))
    for name, record in latest_runs_by_name(runs).items():
        status = record.get('status')
        conclusion = record.get('conclusion')
        owner = record.get('repository')
        run_repository = owner.get('full_name', '') if isinstance(owner, dict) else ''
        run_id = str(record.get('id') or '')
        url = run_url(record)
        if status != 'completed':
            verdicts.append(_policy_component.SourceCIVerdict(
                repository, revision, name, 'pending',
                f'{name} is {status or "pending"}', url, run_id, run_repository))
        elif conclusion not in GREEN_CONCLUSIONS and github_failed_to_start(
                repository, record, environment=invocation_environment()):
            verdicts.append(_policy_component.SourceCIVerdict(
                repository, revision, name, 'pending',
                f'GitHub failed to start {name}, so it never ran the code; rerun it with '
                f'gh run rerun {run_id} --repo metadatacenter/{repository}, or run '
                f'cedarcli ci run {repository}', url, run_id, run_repository))
        elif conclusion not in GREEN_CONCLUSIONS:
            verdicts.append(_policy_component.SourceCIVerdict(
                repository, revision, name, 'red',
                f'{name} concluded {conclusion or "without a result"}',
                url, run_id, run_repository))
        else:
            verdicts.append(_policy_component.SourceCIVerdict(
                repository, revision, name, 'green',
                f'{name} concluded {conclusion}', url, run_id, run_repository))
    return verdicts


def source_ci_survey(source=None, reporter=None):
    """One verdict per workflow at each train source repository's exact develop commit.

        A train captures `develop` on GitHub, so the question is asked of the remote head, or of
        the commit an existing source manifest recorded, never of the local checkout.
        """
    cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not cedar_home:
        raise ValueError('CEDAR_HOME is not set')
    ops = Path(cedar_home) / 'cedar-development' / 'ops'
    try:
        build = json.loads((ops / 'build/build-train.json').read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f'cannot read build-train configuration: {error}') from error
    recorded = source.get('repositories', {}) if isinstance(source, dict) else {}
    report = reporter or (lambda message: _output_component.console.print(f'  [yellow]{message}[/yellow]'))
    def inspect_repository(repository):
        verdicts = []
        root = Path(cedar_home) / repository
        revision = recorded.get(repository)
        if not revision:
            code, output, detail = _git_component._git(
                root if (root / '.git').exists() else Path(cedar_home),
                'ls-remote',
                'origin' if (root / '.git').exists() else
                f'https://github.com/metadatacenter/{repository}.git',
                'refs/heads/develop',
            )
            if code != 0 or not output:
                verdicts.append(_policy_component.SourceCIVerdict(
                    repository, '', '', 'error',
                    f'{repository}: cannot resolve develop'
                    + (f' ({detail.splitlines()[-1]})' if detail else '')))
                return verdicts
            revision = output.split()[0]
        has_workflow = None
        if (root / '.git').exists():
            code, output, _detail = _git_component._git(
                root, 'ls-tree', '-r', '--name-only', revision, '--',
                '.github/workflows')
            if code == 0:
                has_workflow = bool(output.strip())
        if has_workflow is None:
            try:
                response = subprocess.run([
                    'gh', 'api',
                    f'repos/metadatacenter/{repository}/contents/.github/workflows?ref={revision}',
                ], text=True, capture_output=True, check=False, env=invocation_environment())
            except OSError as error:
                verdicts.append(_policy_component.SourceCIVerdict(
                    repository, revision, '', 'error',
                    f'{repository}: cannot inspect CI workflow contract ({error})'))
                return verdicts
            has_workflow = response.returncode == 0
            if response.returncode and 'HTTP 404' not in (response.stderr or response.stdout):
                detail = (response.stderr or response.stdout or '').strip().splitlines()
                verdicts.append(_policy_component.SourceCIVerdict(
                    repository, revision, '', 'error',
                    f'{repository}: cannot inspect CI workflow contract '
                    f'({detail[-1] if detail else f"exit {response.returncode}"})'))
                return verdicts
        if not has_workflow:
            verdicts.append(_policy_component.SourceCIVerdict(
                repository, revision, '', 'advisory',
                f'{repository} has no workflow contract; the train gates its outputs.'))
            return verdicts
        from org.metadatacenter.local_ci.gates import local_answer, published_answer
        answer = local_answer(cedar_home, repository, revision)
        if not answer.green:
            return _github_verdicts(repository, revision, report)
        passed = _policy_component.SourceCIVerdict(
            repository, revision, 'local CI', 'green', answer.detail)
        # A status is the form of the result the train's runner reads. A record on this machine
        # is one it cannot, so the runner has to find the same answer on GitHub: a posted status,
        # or green runs of its own.
        if answer.source != 'ledger' or published_answer(cedar_home, repository, revision).green:
            return [passed]
        unsettled = [verdict for verdict in _github_verdicts(repository, revision, report)
                     if verdict.state != 'green']
        if not unsettled:
            return [passed]
        return [_policy_component.SourceCIVerdict(
            repository, revision, 'local CI', 'pending',
            "local CI passed on this machine, but the train's runner reads GitHub, where "
            + '; '.join(verdict.detail for verdict in unsettled)
            + f'. Publish the local result with cedarcli ci status --post {repository}',
            next((verdict.url for verdict in unsettled if verdict.url), ''))]
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(copy_context().run, inspect_repository, repository)
                   for repository in build.get('repositories', [])]
        return [verdict for future in futures for verdict in future.result()]


@dataclass(frozen=True)
class BranchDivergence:
    """One repository's answer to whether main holds file content develop does not."""

    repository: str
    paths: tuple
    detail: str
    state: str  # 'merged', 'ahead', 'missing' or 'error'

    @property
    def unmerged(self) -> bool:
        return self.state == 'ahead'


def main_ahead_survey(repositories=None):
    """One verdict per train repository on what main carries that develop does not.

        The measure is changed files rather than commits. A release puts commits on main that
        never reach develop by design, so counting commits reports every repository after every
        release. What matters is content: a path main changed since the branches diverged and
        develop did not, which is what a release would replace.
        """
    cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not cedar_home:
        raise ValueError('CEDAR_HOME is not set')
    if repositories is None:
        ops = Path(cedar_home) / 'cedar-development' / 'ops'
        try:
            build = json.loads((ops / 'build/build-train.json').read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(f'cannot read build-train configuration: {error}') from error
        repositories = build.get('repositories', [])

    def divergence(repository):
        root = Path(cedar_home) / repository
        if not (root / '.git').exists():
            return BranchDivergence(
                repository, (), 'not checked out on this machine', 'missing')
        code, _output, detail = _git_component._git(
            root, 'fetch', '--quiet', '--no-tags', 'origin',
            '+refs/heads/main:refs/remotes/cedar-check/main',
            '+refs/heads/develop:refs/remotes/cedar-check/develop',
        )
        if code != 0:
            return BranchDivergence(
                repository, (), 'cannot fetch both branches'
                + (f' ({detail.splitlines()[-1]})' if detail else ''), 'missing')
        code, base, detail = _git_component._git(
            root, 'merge-base',
            'refs/remotes/cedar-check/main', 'refs/remotes/cedar-check/develop')
        if code != 0 or not base:
            return BranchDivergence(
                repository, (), 'main and develop share no history', 'error')
        changed = {}
        for branch in ('main', 'develop'):
            code, output, _detail = _git_component._git(
                root, 'diff', '--name-only', base.strip(),
                f'refs/remotes/cedar-check/{branch}')
            if code != 0:
                return BranchDivergence(
                    repository, (), 'cannot compare the two branches', 'error')
            changed[branch] = {line for line in output.splitlines() if line}
        replaced = tuple(sorted(
            path for path in changed['main'] - changed['develop']
            if PurePosixPath(path).name not in _policy_component.VERSION_FILES
        ))
        if not replaced:
            return BranchDivergence(
                repository, (), 'develop carries everything main does', 'merged')
        return BranchDivergence(
            repository, replaced, ', '.join(replaced[:4]), 'ahead')

    # Each repository costs one fetch, and forty in series take most of a minute.
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(copy_context().run, divergence, repository)
                   for repository in repositories]
        return [future.result() for future in futures]


@dataclass(frozen=True)
class MainRulesets:
    """One repository's answer to which of its rulesets for main are missing."""

    repository: str
    gaps: tuple
    error: str = ''


def main_ruleset_survey(repositories):
    """One answer per repository on the rulesets that should protect its main."""
    def answer(repository):
        try:
            rulesets = github_rules.read_main_rulesets(
                repository, environment=invocation_environment())
        except github_rules.GithubRulesError as error:
            return MainRulesets(repository, (), str(error))
        return MainRulesets(repository, tuple(
            github_rules.ruleset_gaps(repository, rulesets, github_rules.RELEASE_APP_ID)))

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(copy_context().run, answer, repository)
                   for repository in repositories]
        return [future.result() for future in futures]
