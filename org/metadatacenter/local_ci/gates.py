"""What a gate asks about CI: local CI's answer first, then GitHub's, told apart from GitHub's faults.

Every gate that used to wait for a green GitHub Actions run at a commit now accepts a passing local
CI run of the same commit instead. When it does read GitHub, it no longer takes GitHub's own
failures for the code's: a run that concluded failure without one of its jobs failing never ran the
code, and a gate reruns it or waits for it rather than reporting a red commit.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from org.metadatacenter.github_ci import push_before
from org.metadatacenter.local_ci.registry import github_name
from org.metadatacenter.local_ci.evidence import LocalVerdict, status_verdict, verdict
from org.metadatacenter.local_ci.errors import LocalCIError

FAILED_JOB_CONCLUSIONS = frozenset({"failure", "timed_out"})


def local_answer(cedar_home, repository: str, revision: str, *, environment=None,
                 runner=subprocess.run, read_status: bool = True, before: str | None = None) -> LocalVerdict:
    """Local CI's answer for one commit, or 'none' whenever it cannot give one."""
    if not cedar_home:
        return LocalVerdict("none", "CEDAR_HOME is not set")
    from org.metadatacenter.local_ci.registry import load_registry
    try:
        registry = load_registry(cedar_home)
    except LocalCIError as error:
        return LocalVerdict("none", str(error))
    if registry.entry(repository) is None:
        return LocalVerdict("none", f"local CI does not cover {repository}")
    try:
        return verdict(cedar_home, repository, revision, registry=registry, runner=runner,
                       environment=environment, read_status=read_status, before=before)
    except (LocalCIError, OSError) as error:
        return LocalVerdict("none", str(error))


def published_answer(cedar_home, repository: str, revision: str, *, environment=None,
                     runner=subprocess.run) -> LocalVerdict:
    """Local CI's answer as another machine reads it: the commit status, never this machine's record.

    A gate that runs elsewhere, the train's hosted preflight among them, holds none of this machine's
    records. A gate here that must agree with it asks what that machine will be able to see.
    """
    if not cedar_home:
        return LocalVerdict("none", "CEDAR_HOME is not set")
    from org.metadatacenter.local_ci.registry import load_registry
    try:
        registry = load_registry(cedar_home)
    except LocalCIError as error:
        return LocalVerdict("none", str(error))
    if registry.entry(repository) is None:
        return LocalVerdict("none", f"local CI does not cover {repository}")
    return status_verdict(repository, revision, registry.status_context, runner, environment,
                          registry_digest=registry.digest(repository),
                          before=push_before(github_name(repository), revision, registry.branch(repository),
                                             environment))


def run_here(cedar_home, repository: str, revision: str, *, environment=None, reporter=None,
             before: str | None = None):
    """Run `repository`'s CI here at `revision`, reusing an exact passing record; None if uncovered.

    A gate calls this when GitHub cannot answer for a commit. The outcome's record and the commit
    status it posts are the same evidence every gate accepts in place of a green GitHub run.
    """
    from org.metadatacenter.local_ci import evidence as local_evidence
    from org.metadatacenter.local_ci.coverage import repository_coverage
    from org.metadatacenter.local_ci.registry import load_registry
    from org.metadatacenter.local_ci.run import RepositoryOutcome, resolve_revision, run as run_local_ci
    from org.metadatacenter.util.InvocationContext import invocation_environment
    if not cedar_home:
        return None
    cedar_home = Path(cedar_home)
    try:
        registry = load_registry(cedar_home)
    except LocalCIError:
        return None
    if registry.entry(repository) is None:
        return None
    branch = registry.branch(repository)
    try:
        revision = resolve_revision(cedar_home, repository, revision, branch)
    except LocalCIError:
        return None
    env = dict(invocation_environment() if environment is None else environment)
    if before is None:
        before = push_before(github_name(repository), revision, branch, env)
    if not repository_coverage(cedar_home, repository, revision, registry, branch=branch,
                               before=before, environment=env).covered:
        return None
    existing = local_evidence.verdict(cedar_home, repository, revision, registry=registry,
                                      environment=env, read_status=False, before=before)
    if existing.green:
        record_path = local_evidence.evidence_path(repository, revision, env)
        status = local_evidence.publish_record(cedar_home, repository, revision, registry, environment=env,
                                               before=before)
        return RepositoryOutcome(repository, revision, "passed",
                                 f"reused exact local CI record ({existing.detail})", str(record_path),
                                 status=status or {})
    options = {"push_bases": {repository: before}} if before else {}
    [outcome] = run_local_ci(cedar_home, [repository], revisions={repository: revision},
                             reporter=reporter or (lambda line: None), source_environment=env, **options)
    return outcome


def github_failed_to_start(repository: str, run: dict, *, runner=subprocess.run,
                           environment=None) -> bool:
    """Whether a red run is GitHub's failure rather than the code's.

    GitHub reports a run that could not start as `startup_failure`, or, when its job graph failed to
    materialise, as `failure` with no failed job: during the Actions outage of 2026-11-09 a run
    concluded failure with every job skipped or absent and an "Internal server error" annotation.
    """
    if run.get("status") != "completed":
        return False
    if run.get("conclusion") == "startup_failure":
        return True
    if run.get("conclusion") != "failure" or not run.get("id"):
        return False
    from org.metadatacenter.github_ci import GithubCIProbeError, fetch_run_jobs
    attempt = run.get("run_attempt")
    try:
        jobs = fetch_run_jobs(
            repository,
            run["id"],
            attempt=int(attempt) if attempt else None,
            runner=runner,
            environment=environment,
        )
    except (GithubCIProbeError, OSError, ValueError, TypeError):
        # Unreadable jobs say nothing about the run, so the run keeps the verdict GitHub gave it.
        return False
    return not any(isinstance(job, dict) and job.get("conclusion") in FAILED_JOB_CONCLUSIONS
                   for job in jobs)


def _failed_job_logs(repository: str, run_id, attempt, *, runner, environment) -> dict[str, str]:
    """The log of each failed job of one attempt, keyed by job name."""
    command = ["gh", "run", "view", str(run_id), "--repo", f"metadatacenter/{repository}", "--log-failed"]
    if attempt:
        command += ["--attempt", str(attempt)]
    result = runner(command, text=True, capture_output=True, check=False, env=environment)
    if getattr(result, "returncode", 1):
        raise OSError((getattr(result, "stderr", "") or "gh run view refused").strip())
    logs: dict[str, list[str]] = {}
    for line in (getattr(result, "stdout", "") or "").splitlines():
        job, _, rest = line.partition("\t")
        logs.setdefault(job, []).append(rest.partition("\t")[2])
    return {job: "\n".join(lines) for job, lines in logs.items()}


def github_outside_fault(repository: str, run: dict, *, runner=subprocess.run,
                         environment=None) -> str | None:
    """The outside cause of a red run when every failed job's log shows one; otherwise None.

    A job that failed for a reason the log does not show to be outside CEDAR, such as a failing
    test, makes the whole run the code's, so a run is never rerun to hide a real failure.
    """
    from org.metadatacenter.outside_faults import outside_fault
    if run.get("status") != "completed" or run.get("conclusion") != "failure" or not run.get("id"):
        return None
    from org.metadatacenter.github_ci import GithubCIProbeError, fetch_run_jobs
    attempt = run.get("run_attempt")
    try:
        jobs = fetch_run_jobs(repository, run["id"], attempt=int(attempt) if attempt else None,
                              runner=runner, environment=environment)
        failed = [job.get("name") for job in jobs
                  if isinstance(job, dict) and job.get("conclusion") in FAILED_JOB_CONCLUSIONS]
        if not failed:
            return None
        logs = _failed_job_logs(repository, run["id"], attempt, runner=runner, environment=environment)
    except (GithubCIProbeError, OSError, ValueError, TypeError):
        # An unreadable log says nothing about the failure, so the run keeps the verdict GitHub gave it.
        return None
    reasons = []
    for name in failed:
        reason = outside_fault(logs.get(name, ""))
        if reason is None:
            return None
        if reason not in reasons:
            reasons.append(reason)
    return "; ".join(reasons)


def rerun_failed_jobs(repository: str, run_id, *, runner=subprocess.run, environment=None) -> str | None:
    """Ask GitHub to run a run's failed jobs again; the error, if it refused."""
    try:
        result = runner(["gh", "run", "rerun", str(run_id), "--failed", "--repo", f"metadatacenter/{repository}"],
                        text=True, capture_output=True, check=False, env=environment)
    except OSError as error:
        return str(error)
    if getattr(result, "returncode", 1) == 0:
        return None
    return (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "refused").strip()


def rerun(repository: str, run_id, *, runner=subprocess.run, environment=None) -> str | None:
    """Ask GitHub to run a run again; the error, if it refused."""
    try:
        result = runner(["gh", "run", "rerun", str(run_id), "--repo", f"metadatacenter/{repository}"],
                        text=True, capture_output=True, check=False, env=environment)
    except OSError as error:
        return str(error)
    if getattr(result, "returncode", 1) == 0:
        return None
    return (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "refused").strip()


def cedar_home_from(environment=None):
    from org.metadatacenter.util.InvocationContext import invocation_environment
    from org.metadatacenter.util.Util import Util
    values = invocation_environment() if environment is None else environment
    home = values.get("CEDAR_HOME") or Util.cedar_home
    return Path(home) if home else None
