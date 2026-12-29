"""`cedarcli ci run`: run repositories' CI at exact commits and record the result."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from contextvars import copy_context
import datetime as dt
import fcntl
import itertools
import os
import platform
import re
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from org.metadatacenter.local_ci import containers, evidence
from org.metadatacenter.local_ci.coverage import (
    RepositoryCoverage, repository_coverage, runs_in_linux)
from org.metadatacenter.local_ci.errors import LocalCIError
from org.metadatacenter.local_ci.executor import (
    JobResult, JobRunner, ancestor_results, base_environment, job_outcome)
from org.metadatacenter.local_ci.registry import Registry, load_registry
from org.metadatacenter.local_ci.workflows import git
from org.metadatacenter.util import atomic_file

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock(name: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(name, threading.Lock())


@contextmanager
def exclusive(cedar_home: Path, names):
    """Hold each named exclusion against this run's other repositories and against other processes.

    A profile names an exclusion when its jobs share something one run at a time can use, such as
    the OpenSearch container's name and port. A thread lock alone held only within one
    `cedarcli ci run`, so a second run in another session removed the container under the first.
    The file lock under $CEDAR_HOME/.cedar/locks is released when its descriptor closes, also when
    the process dies holding it.
    """
    with ExitStack() as held:
        for name in sorted(set(names)):
            held.enter_context(_lock(name))
            path = Path(cedar_home) / ".cedar" / "locks" / f"local-ci-{name}.lock"
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            held.callback(os.close, descriptor)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield


@dataclass
class RepositoryOutcome:
    repository: str
    revision: str
    state: str  # 'passed', 'failed', 'uncovered', 'error', 'no-ci'
    detail: str = ""
    record_path: str = ""
    status: dict = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)


def resolve_revision(cedar_home: Path, repository: str, explicit: str | None,
                     branch: str = "develop") -> str:
    root = cedar_home / repository
    if not (root / ".git").exists():
        raise LocalCIError(f"{repository} is not checked out under {cedar_home}")
    if explicit:
        try:
            git(root, "cat-file", "-e", f"{explicit}^{{commit}}")
        except LocalCIError:
            # A release pushes integrated commits from an isolated workspace before the workstation's
            # own checkout is pulled, so a fallback to local CI may ask for a commit only origin holds.
            git(root, "-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch", "-q", "origin", branch)
            git(root, "cat-file", "-e", f"{explicit}^{{commit}}")
        return git(root, "rev-parse", f"{explicit}^{{commit}}")
    git(root, "-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch", "-q", "origin", branch)
    return git(root, "rev-parse", f"refs/remotes/origin/{branch}")


def toolchain_environment(source: dict) -> tuple[dict, list[str]]:
    """Java 21 and Node 26.15.1 first on PATH, as the release toolchain resolves them."""
    from org.metadatacenter.release_support.toolchain import ToolchainResolver
    environment = dict(source)
    notes = ToolchainResolver(environment).resolve()
    return environment, notes


def _versions(environment: dict, *, tools: bool = True) -> dict:
    """What this machine ran the jobs with; without `tools`, only what a run in containers uses."""
    def capture(*command):
        try:
            result = subprocess.run(list(command), text=True, capture_output=True, check=False,
                                    env=environment)
        except OSError:
            return ""
        return (result.stdout or result.stderr).strip().splitlines()[0] if (
            result.stdout or result.stderr).strip() else ""
    versions = {"node": capture("node", "--version"), "npm": capture("npm", "--version"),
                "java": capture("java", "-version")} if tools else {}
    return {**versions, "git": capture("git", "--version"),
            "os": platform.platform(), "machine": platform.machine()}


def _with_called(legs):
    """Every leg, and every leg of the workflows they call."""
    for coverage in legs:
        yield coverage
        yield from _with_called(coverage.called)


def _new_run_directory(runs: Path, name: str) -> Path:
    """A directory no other run has, also when two runs of one commit start in the same second."""
    runs.mkdir(parents=True, exist_ok=True)
    for attempt in itertools.count(1):
        directory = runs / (name if attempt == 1 else f"{name}-{attempt}")
        try:
            directory.mkdir()
            return directory
        except FileExistsError:
            continue


def _ordered(legs):
    """Legs whose needs have finished first, keeping the workflows' own order otherwise."""
    pending = list(legs)
    order = []
    done: dict[tuple, int] = {}
    totals: dict[tuple, int] = {}
    for coverage in legs:
        identity = (coverage.leg.workflow.path, coverage.leg.job_id)
        totals[identity] = totals.get(identity, 0) + 1
    while pending:
        progressed = False
        for coverage in list(pending):
            workflow = coverage.leg.workflow.path
            if all(done.get((workflow, need), 0) == totals.get((workflow, need), 0)
                   for need in coverage.leg.needs):
                order.append(coverage)
                pending.remove(coverage)
                identity = (workflow, coverage.leg.job_id)
                done[identity] = done.get(identity, 0) + 1
                progressed = True
        if not progressed:
            raise LocalCIError("the workflows' needs form a cycle or name a missing job")
    return order


def _run_legs(job_runner, legs, repository, reporter, parallel) -> list:
    """Every leg once its needs have finished, several at a time, as GitHub schedules them."""
    from concurrent.futures import FIRST_COMPLETED, wait
    ordered = _ordered(legs)
    needed: dict[str, dict[str, list[str]]] = {}
    for coverage in ordered:
        needed.setdefault(coverage.leg.workflow.path, {})[coverage.leg.job_id] = coverage.leg.needs
    totals: dict[tuple, int] = {}
    for coverage in ordered:
        identity = (coverage.leg.workflow.path, coverage.leg.job_id)
        totals[identity] = totals.get(identity, 0) + 1
    results: dict[tuple, list[JobResult]] = {}
    by_leg: dict[int, JobResult] = {}
    pending = list(enumerate(ordered))
    running = {}
    with ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
        while pending or running:
            if containers.is_cancelled():
                pending.clear()
                if not running:
                    break
            for index, coverage in list(pending):
                workflow = coverage.leg.workflow.path
                if all(len(results.get((workflow, need), [])) == totals.get((workflow, need), 0)
                       for need in coverage.leg.needs):
                    pending.remove((index, coverage))
                    reporter(f"{repository}: {coverage.leg.leg}")
                    finished = {job: job_outcome(done) for (path, job), done in results.items()
                                if path == workflow}
                    # A thread starts without the invocation and the cancellation this one carries.
                    future = pool.submit(
                        copy_context().run, job_runner.run, coverage,
                        {need: finished[need] for need in coverage.leg.needs},
                        ancestors=ancestor_results(coverage.leg.job_id, needed[workflow], {
                            job: outcome["result"] for job, outcome in finished.items()}))
                    running[future] = (index, coverage)
            if not running:
                raise LocalCIError("the workflows' needs form a cycle or name a missing job")
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                index, coverage = running.pop(future)
                result = future.result()
                results.setdefault((coverage.leg.workflow.path, coverage.leg.job_id), []).append(result)
                by_leg[index] = result
                reporter(f"{repository}: {coverage.leg.leg} {result.conclusion} in "
                         f"{result.seconds / 60:.1f} min")
    return [by_leg[index] for index in sorted(by_leg)]


def _docker_ready(environment: dict) -> bool:
    try:
        result = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], text=True,
                                capture_output=True, check=False, env=environment, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def run_repository(cedar_home: Path, repository: str, revision: str, coverage: RepositoryCoverage,
                   registry: Registry, *, source_environment: dict, post: bool,
                   reporter: Callable[[str], None], runner=subprocess.run,
                   parallel: int | None = None) -> RepositoryOutcome:
    if not coverage.covered or (coverage.repository, coverage.revision) != (repository, revision):
        return RepositoryOutcome(repository, revision, "uncovered", "no matching coverage plan")
    if parallel is None:
        from org.metadatacenter.util.InvocationContext import default_local_ci_parallel
        parallel = default_local_ci_parallel()
    legs = list(_with_called(coverage.legs))
    # A leg in a container takes its tools from there, so finding this machine's is work for nothing.
    uses_this_machine = any("steps" in leg.leg.definition and not (leg.config and leg.config.omit)
                            and not runs_in_linux(leg.leg, leg.config) for leg in legs)
    environment = dict(source_environment)
    if uses_this_machine:
        environment, notes = toolchain_environment(source_environment)
        for note in notes:
            reporter(f"Toolchain: {note}")
    clean = base_environment(source_environment, environment)
    from org.metadatacenter.util.NexusCredentials import environment_with_nexus_credentials
    credentials = environment_with_nexus_credentials(dict(source_environment))
    secrets = {name: credentials[name] for name in ("BMIR_NEXUS_USERNAME", "BMIR_NEXUS_PASSWORD")
               if credentials.get(name)}
    missing = sorted({name for leg in legs for name in leg.required_secrets if not secrets.get(name)})
    if missing:
        return RepositoryOutcome(repository, revision, "uncovered",
                                 f"missing required secrets: {', '.join(missing)}")
    needs_docker = any("docker" in leg.config.requires or runs_in_linux(leg.leg, leg.config)
                       for leg in legs if leg.config)
    if needs_docker and not _docker_ready(clean):
        return RepositoryOutcome(repository, revision, "error",
                                 "its jobs need Docker, and Docker is not running")
    root = cedar_home / repository
    parents = git(root, "rev-list", "--parents", "-n", "1", revision).split()[1:]
    started = dt.datetime.now(dt.timezone.utc)
    # One directory per run, also for a checkout under a directory such as mcp/.
    run_name = (f"{started.strftime('%Y%m%dT%H%M%SZ')}-{repository.replace('/', '-')}"
                f"-{revision[:8]}")
    run_directory = _new_run_directory(evidence.root(source_environment) / "runs", run_name)
    job_runner = JobRunner(
        cedar_home=cedar_home, repository=repository, revision=revision,
        parent=coverage.before, run_directory=run_directory, environment=clean,
        secrets=secrets, maven_repository=evidence.root(source_environment) / "maven" / "repository",
        reporter=reporter, branch=registry.branch(repository))
    exclusions = {leg.config.exclusive for leg in legs if leg.config and leg.config.exclusive}
    with exclusive(cedar_home, exclusions):
        finished = _run_legs(job_runner, coverage.legs, repository, reporter, parallel)
    if containers.is_cancelled():
        # The legs it stopped failed because of that, which says nothing about the commit.
        raise LocalCIError("local CI was cancelled")
    failed = [result.leg for result in finished if result.conclusion == "failure"]
    record = {
        "schemaVersion": evidence.SCHEMA_VERSION,
        "repository": repository,
        "revision": revision,
        "tree": git(root, "rev-parse", f"{revision}^{{tree}}"),
        "parent": parents[0] if parents else None,
        "pushBefore": coverage.before,
        "conclusion": "failure" if failed else "success",
        "covered": coverage.covered,
        "registrySha256": registry.digest(repository),
        "statusContext": registry.status_context,
        "inputs": dict(sorted(job_runner.inputs_used.items())),
        "toolchain": _versions(clean, tools=uses_this_machine),
        "cedarCliRevision": git(Path(__file__).resolve().parents[3], "rev-parse", "HEAD", check=False).strip(),
        "host": evidence.host(),
        "startedAt": started.isoformat(),
        "finishedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "runDirectory": str(run_directory),
        "jobs": [_with_log_digest(result.as_record()) for result in finished],
    }
    # Keep each execution, including repeated attempts of the same commit.
    atomic_file.write_json(run_directory / "test-monitor-record.json", record, indent=2)
    path = evidence.write_record(record, source_environment)
    outcome = RepositoryOutcome(repository, revision, "failed" if failed else "passed",
                                f"{len(finished)} job(s); failed: {', '.join(failed)}" if failed
                                else f"{len(finished)} job(s) passed", str(path))
    if post:
        try:
            outcome.status = evidence.post_status(record, registry.status_context, runner,
                                                  dict(source_environment))
        except LocalCIError as error:
            outcome.detail += f"; {error}"
    return outcome


def _with_log_digest(record: dict) -> dict:
    log = Path(record.get("log", ""))
    if log.is_file():
        record["logSha256"] = evidence.file_sha256(log)
    record["called"] = [_with_log_digest(child) for child in record.get("called", [])]
    if not record["called"]:
        record.pop("called")
    return record


def run(cedar_home, repositories: list[str], *, revisions: dict[str, str] | None = None,
        push_bases: dict[str, str] | None = None, jobs: int = 2, parallel: int | None = None, post: bool = True,
        reporter: Callable[[str], None] = print,
        source_environment: dict | None = None) -> list[RepositoryOutcome]:
    cedar_home = Path(cedar_home)
    source_environment = dict(os.environ if source_environment is None else source_environment)
    registry = load_registry(cedar_home)
    revisions = revisions or {}
    plans = []
    outcomes: list[RepositoryOutcome] = []
    # Naming a repository twice asks for one run of it, not for two side by side.
    for repository in dict.fromkeys(repositories):
        branch = registry.branch(repository)
        try:
            revision = resolve_revision(cedar_home, repository, revisions.get(repository), branch)
        except LocalCIError as error:
            outcomes.append(RepositoryOutcome(repository, revisions.get(repository, ""), "error", str(error)))
            continue
        coverage = repository_coverage(cedar_home, repository, revision, registry, branch=branch,
                                       before=(push_bases or {}).get(repository),
                                       environment=source_environment)
        if not coverage.runs_ci and not coverage.problems:
            outcomes.append(RepositoryOutcome(repository, revision, "no-ci",
                                              f"no workflow runs on a push of this commit to {branch}"))
            continue
        if not coverage.covered:
            outcomes.append(RepositoryOutcome(repository, revision, "uncovered",
                                              "GitHub still answers for this repository",
                                              reasons=coverage.reasons()))
            continue
        plans.append((repository, revision, coverage))

    def execute(plan):
        repository, revision, coverage = plan
        try:
            kwargs = {"parallel": parallel} if parallel is not None else {}
            return run_repository(cedar_home, repository, revision, coverage, registry,
                                  source_environment=source_environment, post=post,
                                  reporter=reporter, **kwargs)
        except (LocalCIError, OSError) as error:
            return RepositoryOutcome(repository, revision, "error", str(error))

    with containers.cleanup_on_interrupt(reporter=reporter):
        with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            futures = [pool.submit(copy_context().run, execute, plan) for plan in plans]
            outcomes.extend(future.result() for future in futures)
    return outcomes


def parse_revisions(values: list[str] | None) -> dict[str, str]:
    revisions = {}
    for value in values or []:
        repository, separator, revision = value.partition("=")
        if not separator or not re.fullmatch(r"[0-9a-fA-F]{7,40}|[A-Za-z0-9_./-]+", revision.strip()):
            raise LocalCIError(f"--revision expects <repository>=<commit>, not {value!r}")
        revisions[repository.strip()] = revision.strip()
    return revisions
