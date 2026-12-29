"""The stages of an npm release, each proving its outcome before the ledger records it.

A package passes through the stages below in order. Each stage is safe to run again: it first
asks whether its outcome already holds, which is what lets `resume` continue a run interrupted
anywhere, including between a remote step and the record of it. A stage that cannot establish
its outcome stops the run rather than assume it.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import base64
import datetime as dt
import inspect
import json
from pathlib import Path
import re
import shutil
import tempfile
import threading

from org.metadatacenter.github_ci import (
    release_attestation,
    GREEN_CONCLUSIONS,
    LOCAL_CI_STATUS_CONTEXT,
    TRAIN_WORKFLOW_PATH,
    GithubCIProbeError,
    finished_runs,
    probe_exact_commit,
    run_url,
)
from org.metadatacenter.release_support.errors import ReleaseError
from org.metadatacenter.release_support.follow_through import refresh_baseline_commit
from org.metadatacenter.util.NexusCredentials import environment_with_nexus_credentials
from org.metadatacenter.npm_package import (
    NpmPackageError,
    commit_identifier,
    inspect_tarball,
    pack_and_inspect,
)
from org.metadatacenter.npm_release_support.attestation import matches_advance
from org.metadatacenter.npm_release_support.definitions import (
    MODEL_DEV_NAME,
    MODEL_PUBLIC_NAME,
    NEXUS_REGISTRY,
    NPM_ACCOUNT,
    PACKAGES,
    PUBLIC_REGISTRY,
    NpmPackage,
)
from org.metadatacenter.npm_release_support.edits import (
    changelog_entry,
    dependency_spec,
    insert_changelog_entry,
    published_manifest_name,
    stamp_load_trace,
)
from org.metadatacenter.npm_release_support.errors import (
    NpmReleaseCancelled,
    NpmReleaseError,
    NpmReleaseWait,
)
from org.metadatacenter.npm_release_support.state import NpmReleaseState, now
from org.metadatacenter.npm_release_support.tools import Tools, sha256

PACKAGE_STAGES = (
    "prepare",
    "gate",
    "commit",
    "push",
    "pull-request",
    "checks",
    "merge",
    "build-main",
    "publish",
    "verify",
    "tag",
    "notes",
    "develop",
    "development-checks",
)
# Nothing a package's stages up to here have done is visible on npmjs or main, so the run may
# still be abandoned. A merged pull request already changed main.
ABANDONABLE_BEFORE = "merge"
# A package pushed but not yet merged may take a later develop head as the commit it releases.
# Re-preparing gates that head again and records it as the commit; the stages after the push then
# run against it, and the merge still proves main holds the tree the gate passed.
REPREPARABLE_AFTER = "push"
REPREPARED_STAGES = ("gate", "commit", "push", "pull-request", "checks")
RUN_STAGES = ("baselines",)
CI_POLL_SECONDS = 30
CI_TIMEOUT_SECONDS = 3 * 3600
CI_REPORT_SECONDS = 300
# How often one run is rerun when GitHub keeps failing to start it, before the operator is asked.
CI_START_ATTEMPTS = 3
REGISTRY_DELAYS = (2, 3, 5, 5, 10, 10, 15, 15, 30, 30, 45, 60, 60, 60, 60)
_EMBEDDED_PACKAGE_MARKERS = (
    '"devDependencies"',
    '"publishConfig"',
    '"allowScripts"',
    '"cedarJavaConformance"',
    "nexus.bmir.stanford.edu",
    "@org.metadatacenter/cedar-design-tokens",
)
_MODEL_PUBLISH_BARRIER = PACKAGE_STAGES[: PACKAGE_STAGES.index("verify") + 1]
_MODEL_TAIL_STAGES = PACKAGE_STAGES[PACKAGE_STAGES.index("verify") + 1 :]
PR_CHECK_GREEN = {"SUCCESS", "NEUTRAL", "SKIPPED"}
REGISTRY_LAG = re.compile(r"ETARGET|E404|No matching version|notarget", re.IGNORECASE)
PUBLISH_CONFLICT = re.compile(
    r"EPUBLISHCONFLICT|cannot publish over|You cannot publish over the previously published versions",
    re.IGNORECASE)

# npmjs answers a token that does not bypass two-factor authentication with EOTP at publish
# time, although the same token answers whoami.
PUBLISH_NEEDS_OTP = re.compile(r"\bEOTP\b|requires a one-time password", re.IGNORECASE)


def nexus_tarball_url(name: str, version: str) -> str:
    unscoped = name.split("/")[-1]
    return f"{NEXUS_REGISTRY}{name}/-/{unscoped}-{version}.tgz"


class NpmReleaseRoute:
    def __init__(self, cedar_home: Path, tools: Tools, state: NpmReleaseState, *, reporter=print,
                 ci_poll_seconds: float = CI_POLL_SECONDS, ci_timeout_seconds: float = CI_TIMEOUT_SECONDS,
                 registry_delays: tuple[float, ...] = REGISTRY_DELAYS, ci_probe=probe_exact_commit,
                 baseline_refresher=None, platform_release_active=None, cli: tuple[str, ...] | None = None,
                 local_ci=None, parallel: bool = True):
        self.home = Path(cedar_home)
        self.tools = tools
        self.state = state
        self._raw_report = reporter
        self._lock = threading.RLock()
        # Packages advance in parallel, but their local CI runs one at a time: three browser
        # suites at once starve each other, and on 2026-12-10 CEE's visual suite failed that way.
        self._local_ci_lock = threading.Lock()
        self.ci_poll_seconds = ci_poll_seconds
        self.ci_timeout_seconds = ci_timeout_seconds
        self.registry_delays = registry_delays
        self.ci_probe = ci_probe
        self.baseline_refresher = baseline_refresher
        self.platform_release_active = platform_release_active
        self.cli = cli or ("bash", str(self.home / "cedar-cli" / "cli.sh"))
        self.local_ci = local_ci if local_ci is not None else self._run_local_ci
        self.parallel = parallel

    def report(self, message: str) -> None:
        with self._lock:
            self._raw_report(message)

    # The driver ------------------------------------------------------------------------------

    def _drive_record_stages(self, run: dict, record: dict, stages: tuple[str, ...]) -> None:
        definition = PACKAGES[record["package"]]
        for stage in stages:
            if stage in record["completed"]:
                continue
            self._run_stage(
                run,
                record,
                stage,
                lambda s=stage: getattr(self, "_" + s.replace("-", "_"))(definition, record, run),
            )

    def _attach_worker_pool(self) -> None:
        env = getattr(self.tools, "environment", None)
        if not isinstance(env, dict) or "CEDAR_WORKER_POOL" in env or not self.home.is_dir():
            return
        from org.metadatacenter.util.worker_pool import POOL_VARIABLE, WorkerPool
        try:
            env[POOL_VARIABLE] = str(WorkerPool.shared(self.home).directory)
        except OSError:
            pass

    def drive(self, run: dict) -> dict:
        """Carry every package, then the run's own closing stage, as far as each can be proved.

        When the TypeScript model library is part of the run, it runs through `verify` first so
        npmjs serves it to downstream packages. Afterwards, its tail stages (`tag`..`development-checks`)
        and any independent components (`cee`, `ced`, `cevcd`) run concurrently in separate checkouts.
        One package's failure leaves the others to go as far as they can, and every failure is kept.
        """
        self._clear_stops(run)
        self.state.save(run)
        self._attach_worker_pool()
        records = list(run["packages"])
        model_record = next((r for r in records if r["package"] == "model"), None)
        other_records = [r for r in records if r["package"] != "model"]
        if model_record is not None:
            self._drive_record_stages(run, model_record, _MODEL_PUBLISH_BARRIER)
        work: list[tuple[dict, tuple[str, ...]]] = []
        if model_record is not None and any(s not in model_record["completed"] for s in _MODEL_TAIL_STAGES):
            work.append((model_record, _MODEL_TAIL_STAGES))
        for record in other_records:
            if any(s not in record["completed"] for s in PACKAGE_STAGES):
                work.append((record, PACKAGE_STAGES))
        if self.parallel and len(work) > 1:
            self._drive_together(run, work)
        else:
            for record, stages in work:
                self._drive_record_stages(run, record, stages)
        for stage in RUN_STAGES:
            if stage in run["completed"]:
                continue
            self._run_stage(run, run, stage, lambda: self._baselines(run))
        self.state.conclude(run, "released")
        return run

    def _drive_together(self, run: dict, work: list[tuple[dict, tuple[str, ...]]]) -> None:
        errors: dict[str, NpmReleaseError] = {}
        waits: dict[str, NpmReleaseWait] = {}
        unexpected: list[Exception] = []
        with ThreadPoolExecutor(max_workers=len(work)) as pool:
            futures = {
                record["package"]: pool.submit(self._drive_record_stages, run, record, stages)
                for record, stages in work
            }
            try:
                for package, future in futures.items():
                    try:
                        future.result()
                    except NpmReleaseWait as wait:
                        waits[package] = wait
                    except NpmReleaseError as error:
                        errors[package] = error
                    except Exception as error:
                        unexpected.append(error)
            except BaseException:
                # The interrupt reached this thread alone. Leaving the pool waits for its workers,
                # each of which would otherwise carry its package on through the release.
                self.tools.cancel()
                raise
        if unexpected:
            raise unexpected[0]
        for stops in (errors, waits):
            if len(stops) == 1:
                raise next(iter(stops.values()))
            if stops:
                kind = NpmReleaseError if stops is errors else NpmReleaseWait
                raise kind("; ".join(f"{package}: {stop}" for package, stop in stops.items()))

    @staticmethod
    def _clear_stops(run: dict) -> None:
        run.update(failure=None, waiting=None, failures=[], waits=[])

    def _record_stop(self, run: dict, package: str, stage: str, stop: Exception) -> None:
        """Keep every package's reason to stop, and the first under the key older ledgers used."""
        first, every = ("waiting", "waits") if isinstance(stop, NpmReleaseWait) else ("failure", "failures")
        entry = {"package": package, "stage": stage, "detail": str(stop) or type(stop).__name__, "at": now()}
        with self._lock:
            run.setdefault(every, []).append(entry)
            run[first] = run.get(first) or entry
            self.state.save(run)

    def _run_stage(self, run: dict, record: dict, stage: str, action) -> None:
        label = record.get("package", "run")
        self.report(f"{label}: {stage}")
        with self._lock:
            record["stage"] = stage
            record["stageStartedAt"] = now()
            self.state.save(run)
        try:
            evidence = action()
        except NpmReleaseCancelled:
            raise
        except NpmReleaseError as error:
            self._record_stop(run, label, stage, error)
            raise
        except (NpmPackageError, OSError, ValueError, LookupError) as error:
            # A file, a tarball or an answer that does not hold what the stage reads from it.
            stop = NpmReleaseError(f"{label} {stage} could not read what it needs: "
                                   f"{type(error).__name__}: {error}")
            self._record_stop(run, label, stage, stop)
            raise stop from error
        except Exception as error:
            self._record_stop(run, label, stage, error)
            raise
        with self._lock:
            record.setdefault("evidence", {})[stage] = {**(evidence or {}), "completedAt": now()}
            record["completed"].append(stage)
            record["stage"] = None
            self.state.save(run)

    # Helpers ---------------------------------------------------------------------------------

    def repository(self, definition: NpmPackage) -> Path:
        return self.home / definition.repository

    def _attempt(self, run: dict, definition: NpmPackage) -> Path:
        return self.state.attempt_directory(run["id"], definition.id)

    def _dirty(self, repository: Path) -> list[str]:
        """Tracked and untracked paths that differ from HEAD, ignoring what Git ignores."""
        entries = self.tools.run(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"], repository).stdout.split("\0")
        paths, index = set(), 0
        while index < len(entries):
            entry = entries[index]
            index += 1
            if not entry:
                continue
            paths.add(entry[3:])
            if entry[0] in "RC":
                index += 1  # A rename or copy is followed by the path it came from.
        return sorted(paths)

    def _allowed_paths(self, definition: NpmPackage) -> set[str]:
        paths = {"package.json", "package-lock.json"}
        for directory in definition.model_manifests:
            prefix = "" if directory == "." else f"{directory}/"
            paths |= {f"{prefix}package.json", f"{prefix}package-lock.json"}
        for path in (definition.changelog, definition.load_trace, definition.published_manifest):
            if path:
                paths.add(path)
        return paths

    def _require_clean(self, repository: Path, commit: str, *, develop=False) -> None:
        if develop and self.tools.git(repository, "rev-parse", "--abbrev-ref", "HEAD") != "develop":
            raise NpmReleaseError(f"{repository.name} is no longer on develop")
        if self.tools.git(repository, "rev-parse", "HEAD") != commit:
            raise NpmReleaseError(f"{repository.name} HEAD moved from {commit[:8]}")
        dirty = self._dirty(repository)
        if dirty:
            raise NpmReleaseError(f"{repository.name} has uncommitted changes: {', '.join(dirty)}")

    def _install(self, definition: NpmPackage, repository: Path, log: Path) -> None:
        for directory in definition.installs:
            self.tools.logged(["npm", "ci"], repository / directory, log)

    def _logs(self, run: dict, definition: NpmPackage, name: str) -> Path:
        return self._attempt(run, definition) / "logs" / f"{name}.log"

    def _remote_ref(self, repository: Path, ref: str) -> str | None:
        text = self.tools.git(repository, "ls-remote", "origin", ref)
        rows = [line.split("\t") for line in text.splitlines() if line.strip()]
        values = {name: sha for sha, name in rows}
        peeled = values.get(f"{ref}^{{}}")
        return peeled or values.get(ref)

    def _install_model(self, repository: Path, definition: NpmPackage, spec: str, log: Path) -> None:
        """Pin the model exactly in every graph that names it, retrying a registry still catching up.

        npmjs serves a version a minute or two after its publish returns, so a release of the model
        followed at once by a consumer finds `ETARGET` or `E404` for that long.
        """
        for directory in definition.model_manifests:
            cwd = repository if directory == "." else repository / directory
            for attempt, delay in enumerate((*self.registry_delays, None), start=1):
                offset = log.stat().st_size if log.exists() else 0
                try:
                    self.tools.logged(["npm", "install", "--save-exact", spec], cwd, log)
                    break
                except NpmReleaseCancelled:
                    raise
                except NpmReleaseError as error:
                    with log.open("rb") as stream:
                        stream.seek(offset)
                        output = stream.read().decode("utf-8", errors="replace")
                    if delay is None or not REGISTRY_LAG.search(output):
                        raise NpmReleaseError(
                            f"cannot install {spec} in {cwd} after {attempt} attempt(s): {error}") from error
                    self.report(f"  {spec} is not installable yet in {directory}; retrying in {delay:g}s")
                    self.tools.sleep(delay)

    def _model_resolutions(self, repository: Path, definition: NpmPackage) -> list[dict]:
        resolutions = []
        for directory in definition.model_manifests:
            prefix = repository if directory == "." else repository / directory
            lock = json.loads((prefix / "package-lock.json").read_text())
            entry = (lock.get("packages") or {}).get(f"node_modules/{MODEL_PUBLIC_NAME}") or {}
            resolutions.append({
                "directory": directory,
                "version": entry.get("version"),
                "resolved": entry.get("resolved"),
                "integrity": entry.get("integrity"),
                "pin": (json.loads((prefix / "package.json").read_text()).get("dependencies") or {})
                .get(MODEL_PUBLIC_NAME),
            })
        return resolutions

    def _gh_command(self, command, **_):
        """A gh command, in the shape the local CI gate helpers expect, through the route's tools."""
        import subprocess as _subprocess
        result = self.tools.gh(*command[1:], check=False)
        return _subprocess.CompletedProcess(command, result.returncode, result.stdout, result.stderr)

    def _run_local_ci(self, repository: str, commit: str):
        """Run the repository's CI here at `commit` (reusing exact passing evidence); None if uncovered."""
        from org.metadatacenter.local_ci.gates import run_here
        return run_here(self.home, repository, commit, environment=self.tools.environment)

    def _probe(self, repository: str, commit: str, *, once=False):
        kwargs = {"environment": self.tools.environment, "sleeper": self.tools.sleep}
        try:
            parameters = inspect.signature(self.ci_probe).parameters
        except (TypeError, ValueError):
            parameters = {}
        if once and "delays" in parameters:
            kwargs["delays"] = ()
        if "runner" in parameters:
            kwargs["runner"] = self._gh_command
        return self.ci_probe(repository, commit, **kwargs)

    def _inspect_pr_rollup(self, definition: NpmPackage, commit: str, pull_request: int | None) -> tuple[list[dict], bool]:
        if pull_request is None:
            return [], False
        view = self.tools.gh_json(
            "pr", "view", str(pull_request), "--repo", definition.github,
            "--json", "headRefOid,statusCheckRollup,state",
        )
        if view.get("headRefOid") != commit:
            raise NpmReleaseError(
                f"pull request #{pull_request} now heads {str(view.get('headRefOid'))[:8]}, "
                f"not the prepared commit {commit[:8]}"
            )
        rollup = view.get("statusCheckRollup") or []
        rollup_pending = False
        for check in rollup:
            if check.get("__typename") == "StatusContext":
                state = check.get("state")
                if state in ("FAILURE", "ERROR"):
                    raise NpmReleaseError(
                        f"pull request #{pull_request} check {check.get('context')} is {state}"
                    )
                rollup_pending |= state != "SUCCESS"
                continue
            if check.get("status") != "COMPLETED":
                rollup_pending = True
            elif check.get("conclusion") not in PR_CHECK_GREEN:
                raise NpmReleaseError(
                    f"pull request #{pull_request} check {check.get('name')} concluded "
                    f"{check.get('conclusion')}: {check.get('detailsUrl')}"
                )
        rollup_pending |= not rollup
        return rollup, rollup_pending

    @staticmethod
    def _actions_result(commit: str, runs: list[dict], rollup: list[dict]) -> dict:
        return {
            "commit": commit,
            "runs": sorted(
                (
                    {
                        "id": run.get("id"),
                        "name": run.get("name"),
                        "event": run.get("event"),
                        "conclusion": run.get("conclusion"),
                        "url": run_url(run),
                    }
                    for run in runs
                ),
                key=lambda row: (row["event"], row["name"] or ""),
            ),
            "pullRequestChecks": len(rollup),
        }

    @staticmethod
    def _actions_runs(probe, commit: str):
        """Both GitHub paths need a green develop push and an answer for every cancellation."""
        known = [run for run in probe.runs if isinstance(run, dict)
                 and run.get("head_sha") == commit and run.get("path") != TRAIN_WORKFLOW_PATH]
        active = finished_runs(known)

        def identity(run):
            return (run.get("workflow_id"), run.get("path"), run.get("event"), run.get("head_branch"))

        def valid(run):
            workflow, path, event, branch = identity(run)
            has_workflow = ((type(workflow) is int and workflow > 0)
                            or (isinstance(path, str) and bool(path.strip())))
            return (type(run.get("id")) is int and run["id"] > 0 and has_workflow
                    and isinstance(event, str) and bool(event) and isinstance(branch, str) and bool(branch))

        def replaced(run):
            return valid(run) and any(valid(other) and identity(other) == identity(run)
                                      and other["id"] > run["id"] for other in active)

        cancelled = sorted({str(run.get("name") or run.get("path") or "unknown workflow")
                            for run in known if run not in active and not replaced(run)})
        push = any(valid(run) and run["event"] == "push" and run["head_branch"] == "develop"
                   and run.get("status") == "completed" and run.get("conclusion") in GREEN_CONCLUSIONS
                   for run in active)
        return active, cancelled, push

    def _existing_actions_outcome(self, definition: NpmPackage, commit: str, *,
                                  pull_request: int | None, label: str) -> dict | None:
        """Return finished exact-SHA GitHub Actions evidence if already green, else None."""
        try:
            probe = self._probe(definition.repository, commit, once=True)
        except GithubCIProbeError:
            return None
        active, cancelled, push = self._actions_runs(probe, commit)
        if cancelled or not push:
            return None
        if any(
            run.get("status") != "completed" or run.get("conclusion") not in GREEN_CONCLUSIONS
            for run in active
        ):
            return None
        rollup, rollup_pending = self._inspect_pr_rollup(definition, commit, pull_request)
        if rollup_pending:
            return None
        self.report(f"  {label} CI already passed on GitHub for {commit[:8]}; skipping redundant local CI")
        return self._actions_result(commit, active, rollup)

    def _wait_for_runs(self, definition: NpmPackage, commit: str, *, pull_request: int | None,
                       label: str) -> dict:
        """Answer for `commit` with already-green GitHub CI or local CI, else wait for GitHub.

        Local CI runs the repository's own workflows here, in minutes, and posts its verdict as a
        commit status. Where GitHub Actions already passed on `commit`, reuse those runs rather
        than launching redundant local CI containers. Where local CI does not cover the repository,
        every workflow run on `commit` must finish green, and the pull request's checks too.
        """
        already_green = self._existing_actions_outcome(
            definition, commit, pull_request=pull_request, label=label
        )
        if already_green is not None:
            return already_green
        if not self._local_ci_lock.acquire(blocking=False):
            self.report(f"  waiting for another package's local CI before running {label} CI")
            self._local_ci_lock.acquire()
        try:
            self.tools.refuse_if_cancelled()
            self.report(f"  running {label} CI locally on {commit[:8]}")
            outcome = self.local_ci(definition.repository, commit)
        finally:
            self._local_ci_lock.release()
        if outcome is not None:
            if outcome.state != "passed":
                raise NpmReleaseError(
                    f"{definition.repository} {label} {commit[:8]} failed local CI: {outcome.detail}; "
                    f"the record is {outcome.record_path}")
            self.report(f"  {label} CI passed locally: {outcome.detail}")
            return {"commit": commit, "localCI": {"record": outcome.record_path,
                                                   "detail": outcome.detail,
                                                   "status": outcome.status}}
        self.report(f"  local CI does not cover {definition.repository}; waiting for GitHub")
        return self._wait_for_github(definition, commit, pull_request=pull_request, label=label)

    def _rerun_unstarted(self, definition: NpmPackage, commit: str, runs: list[dict], reruns: dict) -> None:
        """Ask GitHub once more for each run it failed to start, or stop when asking cannot help.

        `reruns` holds the attempts already answered. GitHub reports the old attempt for a moment
        after it accepts a rerun, so the same attempt is not asked for twice.
        """
        from org.metadatacenter.local_ci.gates import rerun
        for run in runs:
            asked = reruns.setdefault(run.get("id"), set())
            if run.get("run_attempt") in asked:
                continue
            name = f"{run.get('name')} on {commit[:8]}"
            if len(asked) >= CI_START_ATTEMPTS:
                raise NpmReleaseWait(
                    f"GitHub failed to start {name} {len(asked) + 1} times; rerun it once Actions "
                    f"recovers, then resume: {run_url(run)}")
            asked.add(run.get("run_attempt"))
            refusal = rerun(definition.repository, run.get("id"),
                            runner=self._gh_command, environment=self.tools.environment)
            if refusal:
                raise NpmReleaseWait(
                    f"GitHub failed to start {name} and refused to rerun it ({refusal}); rerun it "
                    f"there, then resume: {run_url(run)}")
            self.report(f"  GitHub failed to start {name}; rerunning it")

    def _wait_for_github(self, definition: NpmPackage, commit: str, *, pull_request: int | None,
                         label: str) -> dict:
        from org.metadatacenter.local_ci.gates import github_failed_to_start
        reruns: dict = {}
        started = last_report = self.tools.clock()
        deadline = started + self.ci_timeout_seconds
        while True:
            try:
                probe = self._probe(definition.repository, commit)
            except GithubCIProbeError as error:
                raise NpmReleaseError(str(error)) from error
            runs, cancelled, push = self._actions_runs(probe, commit)
            failed = [run for run in runs if run.get("status") == "completed"
                      and run.get("conclusion") not in GREEN_CONCLUSIONS]
            unstarted = [run for run in failed if github_failed_to_start(
                definition.repository, run, runner=self._gh_command,
                environment=self.tools.environment)]
            failed = [run for run in failed if run not in unstarted]
            if failed:
                detail = "; ".join(f"{run.get('name')} {run.get('conclusion')} {run_url(run)}" for run in failed)
                raise NpmReleaseError(f"{definition.repository} {label} {commit[:8]} failed CI: {detail}")
            self._rerun_unstarted(definition, commit, unstarted, reruns)
            pending = [run for run in runs if run.get("status") != "completed"] + unstarted
            if cancelled and not pending:
                raise NpmReleaseWait(
                    f"{definition.repository} CI on {commit[:8]} was cancelled, so it answers nothing for "
                    f"{', '.join(cancelled)}; rerun it on GitHub, then resume")
            rollup, rollup_pending = self._inspect_pr_rollup(definition, commit, pull_request)
            if push and not cancelled and not pending and not rollup_pending:
                return self._actions_result(commit, runs, rollup)
            remaining = deadline - self.tools.clock()
            if remaining <= 0:
                raise NpmReleaseWait(
                    f"{definition.repository} CI on {commit[:8]} is still running; "
                    "resume once it finishes")
            if self.tools.clock() - last_report >= CI_REPORT_SECONDS:
                names = ", ".join(sorted({str(run.get("name")) for run in pending})) or "not yet indexed"
                self.report(f"  waiting for {label} CI on {commit[:8]}: {names}")
                last_report = self.tools.clock()
            self.tools.sleep(min(self.ci_poll_seconds, max(1.0, remaining)))

    # Re-preparation ---------------------------------------------------------------------------

    @staticmethod
    def merge_uncertain(record: dict) -> bool:
        # Older ledgers persist only the in-progress stage before calling gh.
        return ("merge" not in record["completed"]
                and (record.get("stage") == "merge" or "mergeAttempt" in record))

    def require_unmerged(self, record: dict) -> None:
        """An interrupted merge may already have changed main even without stage evidence."""
        if not self.merge_uncertain(record):
            return
        definition = PACKAGES[record["package"]]
        repository = self.repository(definition)
        evidence = record.get("evidence", {})
        number = evidence.get("pull-request", {}).get("number")
        prepared = evidence.get("commit", {}).get("commit")
        unknown = NpmReleaseError(
            f"cannot confirm that {definition.repository} PR #{number} is unmerged; resume the run")
        if not number or not prepared:
            raise unknown
        view = self.tools.gh_json(
            "pr", "view", str(number), "--repo", definition.github, "--json",
            "state,mergeCommit,headRefOid,baseRefName,baseRefOid,autoMergeRequest")
        if not isinstance(view, dict):
            raise unknown
        self.tools.git(repository, "fetch", "origin", "main")
        main = self.tools.git(repository, "rev-parse", "FETCH_HEAD")
        if not main or main != self._remote_ref(repository, "refs/heads/main"):
            raise unknown
        if view.get("state") == "MERGED":
            merge = view.get("mergeCommit")
            if not isinstance(merge, dict) or merge.get("oid") != main or view.get("headRefOid") != prepared:
                raise unknown
            raise NpmReleaseError(f"{definition.repository} already merged to main at {main[:8]}; resume the run")
        attempt = record.get("mergeAttempt", {})
        if (view.get("state") not in ("OPEN", "CLOSED") or view.get("mergeCommit", True) is not None
                or view.get("autoMergeRequest") or attempt.get("accepted")
                or view.get("baseRefName") != "main" or view.get("baseRefOid") != main
                or (attempt.get("base") and attempt["base"] != main)
                or not view.get("headRefOid") or main == prepared
                or self.tools.git_result(repository, "merge-base", "--is-ancestor", main, prepared).returncode):
            raise unknown
        # A pushed fix may legitimately have advanced the open PR. Verify that exact
        # descendant on origin before treating the new head as the same preparation.
        head = view["headRefOid"]
        if head != prepared:
            self.tools.git(repository, "fetch", "origin", "develop")
            if (head != self._remote_ref(repository, "refs/heads/develop")
                    or self.tools.git_result(repository, "merge-base", "--is-ancestor", prepared, head).returncode):
                raise unknown

    def reprepare(self, run: dict, package: str) -> list[str]:
        """Release a pushed, unmerged package from develop's present head, gated again.

        A preparation commit can meet a red check that the commit cannot repair: a defect already on
        develop, which a later commit fixes. The pull request then heads that later commit, and the
        checks and merge refuse it as a moved head. Re-preparing accepts the later head only when it
        descends from the preparation commit and changes none of the paths the preparation wrote,
        so the release edits stand as they were gated. The package's whole gate runs again on that
        head, which becomes the commit the remaining stages check, merge and advance from. The
        evidence it replaces is kept beside the record.
        """
        record = next((row for row in run["packages"] if row["package"] == package), None)
        if record is None:
            raise NpmReleaseError(f"{package} is not a package of this run")
        definition = PACKAGES[package]
        completed = record["completed"]
        if REPREPARABLE_AFTER not in completed:
            raise NpmReleaseError(f"{package} has not pushed its preparation commit; resume it as it stands")
        if ABANDONABLE_BEFORE in completed:
            raise NpmReleaseError(f"{package} has already merged to main, so its released commit is settled")
        self.require_unmerged(record)
        repository = self.repository(definition)
        previous = record["evidence"]["commit"]["commit"]
        self.tools.git(repository, "fetch", "origin", "develop")
        remote = self._remote_ref(repository, "refs/heads/develop")
        if not remote or remote == previous:
            raise NpmReleaseError(
                f"origin develop of {definition.repository} still heads the preparation commit {previous[:8]}; "
                "push the fix to develop first")
        branch = self.tools.git(repository, "rev-parse", "--abbrev-ref", "HEAD")
        head = self.tools.git(repository, "rev-parse", "HEAD")
        if branch != "develop" or head != remote:
            raise NpmReleaseError(
                f"{definition.repository} is at {branch} {head[:8]}, not origin develop {remote[:8]}")
        dirty = self._dirty(repository)
        if dirty:
            raise NpmReleaseError(f"{definition.repository} has uncommitted changes: {', '.join(dirty)}")
        if self.tools.git_result(repository, "merge-base", "--is-ancestor", previous, remote).returncode:
            raise NpmReleaseError(
                f"origin develop {remote[:8]} does not contain the preparation commit {previous[:8]}")
        prepared = set(record["evidence"]["prepare"]["paths"])
        changed = set(self.tools.git(repository, "diff", "--name-only", previous, remote).splitlines())
        touched = sorted(prepared & changed)
        if touched:
            raise NpmReleaseError(
                f"develop changed paths the release prepared since {previous[:8]}: {', '.join(touched)}")
        tree = self.tools.git(repository, "rev-parse", f"{remote}^{{tree}}")
        with self.tools.worktree(repository, remote) as checkout:
            log = self._run_gate(checkout, definition, run, "regate")
            self._require_clean(checkout, remote)
        if self._dirty(repository) or self.tools.git(repository, "rev-parse", "HEAD") != remote:
            raise NpmReleaseError(f"the {definition.id} gate changed tracked files at {remote[:8]}")
        self.require_unmerged(record)  # The gate can take minutes while a merge is still in flight.
        commits = self.tools.git(repository, "log", "--format=%h %s", f"{previous}..{remote}").splitlines()
        evidence = record["evidence"]
        record.setdefault("repreparations", []).append({
            "from": previous, "to": remote, "commits": commits, "at": now(),
            "superseded": {stage: evidence[stage] for stage in REPREPARED_STAGES if stage in evidence},
        })
        evidence["gate"] = {"tree": tree, "log": str(log), "reprepared": True, "completedAt": now()}
        evidence["commit"] = {"commit": remote, "reprepared": previous, "completedAt": now()}
        evidence["push"] = {"commit": remote, "reused": True, "completedAt": now()}
        for stage in ("pull-request", "checks"):
            evidence.pop(stage, None)
        record["completed"] = [stage for stage in completed if stage not in ("pull-request", "checks")]
        record["stage"] = None
        record.pop("mergeAttempt", None)
        self._clear_stops(run)
        return [f"{definition.repository}: releases develop {remote[:8]}, gated again, in place of "
                f"{previous[:8]}"] + [f"  {line}" for line in commits]

    # Package stages --------------------------------------------------------------------------

    def _prepare(self, definition: NpmPackage, record: dict, run: dict) -> dict:
        repository = self.repository(definition)
        base = record["baseCommit"]
        branch = self.tools.git(repository, "rev-parse", "--abbrev-ref", "HEAD")
        head = self.tools.git(repository, "rev-parse", "HEAD")
        if branch != "develop" or head != base:
            raise NpmReleaseError(
                f"{definition.repository} is at {branch} {head[:8]}, not develop {base[:8]} as planned")
        self._require_clean(repository, base, develop=True)
        with self.tools.worktree(repository, base) as checkout:
            return self._prepare_tree(checkout, definition, record, run)

    def _prepare_tree(self, repository: Path, definition: NpmPackage, record: dict, run: dict) -> dict:
        allowed = self._allowed_paths(definition)
        evidence: dict = {}
        stamp_time = self.tools.local_now()
        log = self._logs(run, definition, "prepare")
        if definition.consumes_model:
            pins = [resolution["pin"] for resolution in self._model_resolutions(repository, definition)]
            evidence["previousModelPins"] = pins
        self.tools.logged(
            ["npm", "version", record["version"], "--no-git-tag-version", "--allow-same-version"],
            repository, log)
        if definition.published_manifest:
            path = repository / definition.published_manifest
            path.write_text(published_manifest_name(path.read_text(), definition.public_name))
            published = json.loads(path.read_text())
            if published.get("version") != record["version"]:
                raise NpmReleaseError(
                    f"{definition.published_manifest} names {published.get('version')} after npm version, "
                    f"not {record['version']}; the repository's version hook did not run")
        if definition.consumes_model:
            self._install_model(repository, definition, dependency_spec(record["modelVersion"], None), log)
            resolutions = self._model_resolutions(repository, definition)
            for resolution in resolutions:
                if resolution["pin"] != record["modelVersion"] or resolution["version"] != record["modelVersion"]:
                    raise NpmReleaseError(
                        f"{definition.repository} {resolution['directory']} does not pin and resolve "
                        f"{MODEL_PUBLIC_NAME}@{record['modelVersion']}")
                if not str(resolution["resolved"]).startswith(PUBLIC_REGISTRY):
                    raise NpmReleaseError(
                        f"{definition.repository} {resolution['directory']} resolves the model from "
                        f"{resolution['resolved']}, not public npmjs")
            if len({(row["resolved"], row["integrity"]) for row in resolutions}) != 1:
                raise NpmReleaseError(f"{definition.repository}'s dependency graphs resolve different model tarballs")
            evidence["model"] = {"version": record["modelVersion"], "integrity": resolutions[0]["integrity"]}
        if definition.changelog:
            path = repository / definition.changelog
            entry = changelog_entry(record["version"], stamp_time.date().isoformat(),
                                    record.get("modelVersion"), record["notes"])
            path.write_text(insert_changelog_entry(path.read_text(), record["version"], entry))
        if definition.load_trace:
            path = repository / definition.load_trace
            path.write_text(stamp_load_trace(path.read_text(), stamp_time.strftime("%Y-%m-%d %H:%M")))
        changed = self._dirty(repository)
        stray = sorted(set(changed) - allowed)
        if stray:
            raise NpmReleaseError(
                f"preparing {definition.repository} changed paths the release does not own: {', '.join(stray)}")
        root = json.loads((repository / "package.json").read_text())
        if root.get("version") != record["version"]:
            raise NpmReleaseError(f"package.json names {root.get('version')}, not {record['version']}")
        self.tools.git(repository, "add", "--", *changed)
        evidence.update({"paths": changed, "stampedAt": stamp_time.isoformat(timespec="minutes"),
                         "tree": self.tools.git(repository, "write-tree")})
        return evidence

    def _gate(self, definition: NpmPackage, record: dict, run: dict) -> dict:
        repository = self.repository(definition)
        base = record["baseCommit"]
        self._require_clean(repository, base, develop=True)
        prepared = record["evidence"]["prepare"]
        tree = prepared.get("tree")
        if not tree or self.tools.git_result(repository, "cat-file", "-e", tree).returncode:
            # An old preparation recorded paths alone, or Git collected the unreferenced tree
            # during a long pause. Recreate it only after proving the operator's checkout clean.
            prepared = self._prepare(definition, record, run)
            tree = prepared["tree"]
            with self._lock:
                record["evidence"]["prepare"] = {**prepared, "completedAt": now()}
                self.state.save(run)
        with self.tools.worktree(repository, base) as checkout:
            self.tools.git(checkout, "read-tree", "-u", "-m", base, tree)
            log = self._run_gate(checkout, definition, run, "gate")
            if (self.tools.git(checkout, "write-tree") != tree
                    or self.tools.git_result(checkout, "diff", "--quiet").returncode
                    or self._dirty(checkout) != sorted(prepared["paths"])):
                raise NpmReleaseError(f"the {definition.id} gate changed the prepared tree")
        return {"tree": tree, "log": str(log)}

    def _run_gate(self, repository: Path, definition: NpmPackage, run: dict, name: str) -> Path:
        """Install and run the fast pre-commit gate in a private checkout."""
        log = self._logs(run, definition, name)
        self._install(definition, repository, log)
        for command in definition.gate:
            self.tools.logged(list(command), repository, log)
        return log

    def _commit_message(self, definition: NpmPackage, record: dict) -> str:
        if definition.consumes_model:
            return (f"Prepare {definition.title} release {record['version']} with model library "
                    f"{record['modelVersion']}")
        return f"Prepare {definition.title} release {record['version']}"

    def _commit(self, definition: NpmPackage, record: dict, run: dict) -> dict:
        repository = self.repository(definition)
        tree = record["evidence"]["gate"]["tree"]
        message = self._commit_message(definition, record)
        head = self.tools.git(repository, "rev-parse", "HEAD")
        if head != record["baseCommit"]:
            parent = self.tools.git(repository, "show", "-s", "--format=%P", "HEAD")
            if (parent == record["baseCommit"] and self.tools.git(repository, "rev-parse", "HEAD^{tree}") == tree
                    and self.tools.git(repository, "log", "-1", "--format=%s") == message):
                return {"commit": head, "reused": True}
            raise NpmReleaseError(f"{definition.repository} HEAD moved to {head[:8]} after the gate")

        def verify_source():
            # A gate from the old route left its exact tree staged. A fast-forward to
            # that same tree is safe only if neither the index nor the files have moved.
            prepared = record["evidence"]["prepare"]
            if not prepared.get("tree") and self._dirty(repository) == sorted(prepared["paths"]):
                if (self.tools.git(repository, "rev-parse", "--abbrev-ref", "HEAD") == "develop"
                        and self.tools.git(repository, "rev-parse", "HEAD") == head
                        and self.tools.git(repository, "write-tree") == tree
                        and self.tools.git_result(repository, "diff", "--quiet").returncode == 0):
                    return
            self._require_clean(repository, head, develop=True)

        verify_source()
        with self.tools.worktree(repository, head) as checkout:
            self.tools.git(checkout, "read-tree", "-u", "-m", head, tree)
            self.tools.git(checkout, "commit", "-m", message)
            commit = self.tools.git(checkout, "rev-parse", "HEAD")
            if (self.tools.git(checkout, "rev-parse", "HEAD^{tree}") != tree
                    or self.tools.git(checkout, "show", "-s", "--format=%P", "HEAD") != head):
                raise NpmReleaseError("the preparation commit differs from the gated tree or its base")
            verify_source()
            self.tools.git(repository, "merge", "--ff-only", commit)
        return {"commit": commit, "message": message}

    def _push(self, definition: NpmPackage, record: dict, run: dict) -> dict:
        repository = self.repository(definition)
        commit = record["evidence"]["commit"]["commit"]
        remote = self._remote_ref(repository, "refs/heads/develop")
        if remote == commit:
            return {"commit": commit, "reused": True}
        if remote != record["baseCommit"]:
            raise NpmReleaseError(
                f"origin develop of {definition.repository} moved to {str(remote)[:8]} since the release was "
                f"planned from {record['baseCommit'][:8]}; abandon this run and plan again")
        self.tools.git(repository, "push", "origin", f"{commit}:refs/heads/develop")
        if self._remote_ref(repository, "refs/heads/develop") != commit:
            raise NpmReleaseError("origin develop does not hold the preparation commit after the push")
        return {"commit": commit}

    def _pull_request(self, definition: NpmPackage, record: dict, run: dict) -> dict:
        commit = record["evidence"]["commit"]["commit"]
        rows = self.tools.gh_json(
            "pr", "list", "--repo", definition.github, "--base", "main", "--head", "develop",
            "--state", "open", "--json", "number,headRefOid,url")
        if not rows:
            title = f"Release {definition.title} {record['version']}"
            body = (f"Prepared by `cedarcli release npm`. After this merges, the route publishes "
                    f"`{definition.public_name}@{record['version']}` from `main` to npmjs.")
            self.tools.gh("pr", "create", "--repo", definition.github, "--base", "main",
                          "--head", "develop", "--title", title, "--body", body)
        for delay in (*self.registry_delays[:4], None):
            rows = self.tools.gh_json(
                "pr", "list", "--repo", definition.github, "--base", "main", "--head", "develop",
                "--state", "open", "--json", "number,headRefOid,url")
            if rows and rows[0].get("headRefOid") == commit:
                return {"number": rows[0]["number"], "url": rows[0]["url"]}
            if delay is None:
                break
            self.tools.sleep(delay)
        raise NpmReleaseError(
            f"no open pull request from develop to main heads {commit[:8]} in {definition.github}")

    def _checks(self, definition: NpmPackage, record: dict, run: dict) -> dict:
        commit = record["evidence"]["commit"]["commit"]
        number = record["evidence"]["pull-request"]["number"]
        return self._wait_for_runs(definition, commit, pull_request=number, label="preparation")

    def _merge(self, definition: NpmPackage, record: dict, run: dict) -> dict:
        repository = self.repository(definition)
        commit = record["evidence"]["commit"]["commit"]
        number = str(record["evidence"]["pull-request"]["number"])
        view = self.tools.gh_json("pr", "view", number, "--repo", definition.github,
                                  "--json", "state,mergeCommit,headRefOid,baseRefOid")
        if view.get("state") == "OPEN":
            if view.get("headRefOid") != commit:
                raise NpmReleaseError(f"pull request #{number} no longer heads {commit[:8]}")
            if record.get("mergeAttempt", {}).get("accepted"):
                raise NpmReleaseWait(f"GitHub accepted the merge of #{number}; resume once it completes")
            if "mergeAttempt" in record:
                self.require_unmerged(record)
            with self._lock:
                record["mergeAttempt"] = {"base": view.get("baseRefOid")}
                self.state.save(run)
            self.tools.gh("pr", "merge", number, "--repo", definition.github, "--merge",
                          "--match-head-commit", commit)
            with self._lock:
                record["mergeAttempt"]["accepted"] = True
                self.state.save(run)
        merge = None
        for delay in (*self.registry_delays[:4], None):
            view = self.tools.gh_json("pr", "view", number, "--repo", definition.github,
                                      "--json", "state,mergeCommit,headRefOid")
            merge = (view.get("mergeCommit") or {}).get("oid")
            if view.get("state") == "MERGED" and merge:
                break
            if view.get("state") == "CLOSED":
                raise NpmReleaseError(f"pull request #{number} was closed without merging")
            if delay is None:
                raise NpmReleaseError(f"pull request #{number} does not report a merge commit")
            self.tools.sleep(delay)
        if view.get("headRefOid") != commit:
            raise NpmReleaseError(f"pull request #{number} merged {str(view.get('headRefOid'))[:8]}, not {commit[:8]}")
        self.tools.git(repository, "fetch", "origin", "main")
        if (self.tools.git(repository, "rev-parse", "origin/main") != merge
                or self._remote_ref(repository, "refs/heads/main") != merge):
            raise NpmReleaseError(f"origin main of {definition.repository} is not the merge commit {merge[:8]}")
        if self.tools.git(repository, "rev-parse", f"{merge}^{{tree}}") != record["evidence"]["gate"]["tree"]:
            raise NpmReleaseError(
                f"main's merge commit {merge[:8]} does not hold the gated tree; main had diverged from develop")
        parents = self.tools.git(repository, "rev-list", "--parents", "-n", "1", merge).split()[1:]
        if len(parents) != 2 or parents[1] != commit:
            raise NpmReleaseError(f"the merge commit {merge[:8]} is not a merge of the preparation commit")
        return {"commit": merge}

    def _check_staged(self, definition: NpmPackage, record: dict, *, repository: Path | None = None) -> Path:
        repository = repository or self.repository(definition)
        stage = repository / definition.stage_directory
        manifest = json.loads((stage / "package.json").read_text())
        problems = []
        if manifest.get("name") != definition.public_name:
            problems.append(f"name {manifest.get('name')!r}")
        if manifest.get("version") != record["version"]:
            problems.append(f"version {manifest.get('version')!r}")
        if manifest.get("private"):
            problems.append("private")
        if manifest.get("publishConfig"):
            problems.append("a publishConfig")
        scoped = [name for section in ("dependencies", "peerDependencies", "optionalDependencies")
                  for name in (manifest.get(section) or {}) if name.startswith("@org.metadatacenter/")]
        if scoped:
            problems.append(f"Nexus-only dependencies {', '.join(sorted(scoped))}")
        if (stage / "README.md").read_bytes() != (repository / "README.md").read_bytes():
            problems.append("a README other than the repository's")
        for bundle in sorted(stage.rglob("*")):
            if not bundle.is_file() or bundle.suffix not in {".js", ".mjs"}:
                continue
            rel = bundle.relative_to(stage).as_posix()
            if rel.startswith("conformance/"):
                continue
            text = bundle.read_text(encoding="utf-8", errors="ignore")
            leaked = [marker for marker in _EMBEDDED_PACKAGE_MARKERS if marker in text]
            if leaked:
                problems.append(
                    f"embedded package metadata in {rel} ({', '.join(leaked)})"
                )
        if problems:
            raise NpmReleaseError(f"the staged {definition.id} package has {'; '.join(problems)}")
        return stage

    def _build_main(self, definition: NpmPackage, record: dict, run: dict) -> dict:
        repository = self.repository(definition)
        merge = record["evidence"]["merge"]["commit"]
        with self.tools.worktree(repository, merge) as checkout:
            return self._build_tarball(checkout, definition, record, run)

    def _build_tarball(self, repository: Path, definition: NpmPackage, record: dict, run: dict) -> dict:
        log = self._logs(run, definition, "build-main")
        self._install(definition, repository, log)
        for command in definition.main_build:
            self.tools.logged(list(command), repository, log)
        stage = self._check_staged(definition, record, repository=repository)
        destination = self._attempt(run, definition) / "tarball"
        shutil.rmtree(destination, ignore_errors=True)
        try:
            tarball, inspection = pack_and_inspect(stage, destination, environment=self.tools.environment)
        except NpmPackageError as error:
            raise NpmReleaseError(str(error)) from error
        if definition.framework_demos:
            self.tools.logged([*self.cli, "test", "cee-demos", "--cee-package", str(tarball)], repository, log)
        dry = self.tools.npm(
            None, "publish", str(tarball), "--dry-run", f"--registry={PUBLIC_REGISTRY}",
            "--tag", "latest", "--access", "public")
        text = f"{dry.stdout}\n{dry.stderr}"
        identity = f"{definition.public_name}@{record['version']}"
        if identity not in text or PUBLIC_REGISTRY not in text or "tag latest" not in text:
            raise NpmReleaseError(f"the dry run does not publish {identity} to {PUBLIC_REGISTRY} under latest")
        self._require_clean(repository, record["evidence"]["merge"]["commit"])
        return {"tarball": str(tarball), "sha256": inspection.sha256, "integrity": inspection.integrity,
                "bytes": tarball.stat().st_size, "log": str(log)}

    def _publish(self, definition: NpmPackage, record: dict, run: dict) -> dict:
        built = record["evidence"]["build-main"]
        identity = f"{definition.public_name}@{record['version']}"
        existing = self.tools.npm_view(identity, PUBLIC_REGISTRY)
        if existing:
            if (existing.get("dist") or {}).get("integrity") != built["integrity"]:
                raise NpmReleaseError(
                    f"{identity} is already on npmjs with other bytes; npm versions are immutable, "
                    "so this release needs a new version")
            return {"published": "already", "identity": identity}
        tarball = Path(built["tarball"])
        content = tarball.read_bytes()
        if sha256(content) != built["sha256"]:
            raise NpmReleaseError(f"{tarball} changed since the main build")
        whoami = self.tools.npm(None, "whoami", f"--registry={PUBLIC_REGISTRY}", check=False)
        if whoami.returncode or whoami.stdout.strip() != NPM_ACCOUNT:
            raise NpmReleaseError(f"npm is not signed in to npmjs as {NPM_ACCOUNT}: {whoami.detail}")
        result = self.tools.npm(None, "publish", str(tarball), f"--registry={PUBLIC_REGISTRY}",
                                "--tag", "latest", "--access", "public", check=False)
        if result.returncode:
            if PUBLISH_CONFLICT.search(f"{result.stdout}\n{result.stderr}"):
                return {"published": "conflict", "identity": identity}
            if PUBLISH_NEEDS_OTP.search(f"{result.stdout}\n{result.stderr}"):
                raise NpmReleaseError(
                    f"npm publish {identity} needs a one-time password, so the token in ~/.npmrc "
                    "does not bypass two-factor authentication. Replace it with a granular access "
                    f"token from {NPM_ACCOUNT} that has read and write permission on all packages "
                    "and bypasses two-factor authentication, then run cedarcli release npm resume")
            raise NpmReleaseError(f"npm publish {identity} failed: {result.detail}")
        return {"published": "now", "identity": identity}

    def _verify(self, definition: NpmPackage, record: dict, run: dict) -> dict:
        """Prove npmjs serves the gated bytes as the latest version, retrying while it catches up."""
        built = record["evidence"]["build-main"]
        identity = f"{definition.public_name}@{record['version']}"
        merge = record["evidence"]["merge"]["commit"]
        readme_title = self.tools.git(self.repository(definition), "show", f"{merge}:README.md").splitlines()[0]
        last = "npmjs has not served the version yet"
        for delay in (*self.registry_delays, None):
            document = self.tools.npm_view(identity, PUBLIC_REGISTRY)
            if document:
                dist = document.get("dist") or {}
                if dist.get("integrity") != built["integrity"]:
                    raise NpmReleaseError(f"npmjs serves {identity} with integrity {dist.get('integrity')}, "
                                          f"not the gated {built['integrity']}")
                tags = self.tools.npm_view(f"{definition.public_name}", PUBLIC_REGISTRY) or {}
                latest = (tags.get("dist-tags") or {}).get("latest")
                readme = self.tools.npm(
                    None, "view", identity, "readme", "--prefer-online",
                    f"--registry={PUBLIC_REGISTRY}", check=False,
                ).stdout.strip()
                if latest == record["version"] and readme.splitlines()[:1] == [readme_title]:
                    try:
                        content = self.tools.download(dist.get("tarball") or "")
                    except NpmReleaseError as error:
                        # npmjs metadata can publish ahead of its CDN serving the tarball itself.
                        if "404" in str(error):
                            last = str(error)
                        else:
                            raise
                    else:
                        inspection = inspect_tarball(content, identity)
                        if inspection.integrity != built["integrity"] or inspection.sha256 != built["sha256"]:
                            raise NpmReleaseError(
                                f"the tarball npmjs serves for {identity} is not the gated tarball")
                        return {"integrity": inspection.integrity, "sha256": inspection.sha256,
                                "tarball": dist.get("tarball"), "latest": latest}
                else:
                    last = f"latest is {latest}, the readme opens {readme.splitlines()[:1]}"
            if delay is None:
                break
            self.report(f"  npmjs: {last}; asking again in {delay:g}s")
            self.tools.sleep(delay)
        raise NpmReleaseWait(f"{identity} is published but not yet verified ({last}); resume to ask again")

    def _tag(self, definition: NpmPackage, record: dict, run: dict) -> dict:
        repository = self.repository(definition)
        merge = record["evidence"]["merge"]["commit"]
        tag = definition.tag(record["version"])
        remote = self._remote_ref(repository, f"refs/tags/{tag}")
        if remote:
            if remote != merge:
                raise NpmReleaseError(f"{tag} on origin names {remote[:8]}, not the released {merge[:8]}")
            return {"tag": tag, "commit": merge, "reused": True}
        local = self.tools.git_result(repository, "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}")
        if local.returncode == 0 and local.stdout.strip() != merge:
            raise NpmReleaseError(f"the local {tag} names {local.stdout.strip()[:8]}, not {merge[:8]}")
        if local.returncode:
            self.tools.git(repository, "tag", tag, merge)
        self.tools.git(repository, "push", "origin", f"refs/tags/{tag}")
        if self._remote_ref(repository, f"refs/tags/{tag}") != merge:
            raise NpmReleaseError(f"origin does not hold {tag} at {merge[:8]} after the push")
        return {"tag": tag, "commit": merge}

    def _notes(self, definition: NpmPackage, record: dict, run: dict) -> dict:
        """Draft the GitHub release on the tag, for the operator to review and publish."""
        tag = definition.tag(record["version"])
        if not record.get("notes"):
            return {"draft": None}
        existing = self.tools.gh("release", "view", tag, "--repo", definition.github,
                                 "--json", "url,isDraft", check=False)
        if existing.returncode == 0:
            return {"draft": json.loads(existing.stdout).get("url"), "reused": True}
        identity = f"{definition.public_name}@{record['version']}"
        lines = [f"[`{identity}`](https://www.npmjs.com/package/{definition.public_name}/v/{record['version']})", ""]
        if record.get("modelVersion"):
            lines += [f"Aligns with `{MODEL_PUBLIC_NAME}@{record['modelVersion']}`.", ""]
        body = self._attempt(run, definition) / "release-notes.md"
        body.write_text("\n".join(lines) + record["notes"])
        self.tools.gh("release", "create", tag, "--repo", definition.github, "--draft", "--verify-tag",
                      "--title", f"{definition.title} {record['version']}", "--notes-file", str(body))
        view = self.tools.gh_json("release", "view", tag, "--repo", definition.github, "--json", "url,isDraft")
        if not view.get("isDraft"):
            raise NpmReleaseError(f"the GitHub release {tag} is not a draft")
        return {"draft": view.get("url")}

    def _development_model_pin(self, definition: NpmPackage, record: dict) -> str:
        """The scoped model the next development version builds against.

        The operator may name one. Otherwise develop returns to the pin it held before the release,
        provided Nexus still serves it: its development packages are cleaned after a few days, and a
        pin to a deleted one fails every install.
        """
        chosen = record.get("developmentModelVersion")
        if not chosen:
            previous = {pin for pin in record["evidence"]["prepare"].get("previousModelPins", []) if pin}
            prefix = f"npm:{MODEL_DEV_NAME}@"
            scoped = {pin[len(prefix):] for pin in previous if pin.startswith(prefix)}
            if len(scoped) != 1:
                raise NpmReleaseError(
                    f"{definition.repository} did not pin one development model before the release "
                    f"({', '.join(sorted(previous)) or 'none'}); resume with --dev-model-version")
            chosen = scoped.pop()
        if not self.tools.reachable(nexus_tarball_url(MODEL_DEV_NAME, chosen)):
            raise NpmReleaseError(
                f"Nexus no longer serves {MODEL_DEV_NAME}@{chosen}; resume with --dev-model-version "
                "naming a published development model")
        return chosen

    def _develop(self, definition: NpmPackage, record: dict, run: dict) -> dict:
        repository = self.repository(definition)
        merge = record["evidence"]["merge"]["commit"]
        prepared = record["evidence"]["commit"]["commit"]
        message = f"Advance {definition.title} to the next development version"
        self.tools.git(repository, "fetch", "origin", "develop", "main")
        remote = self.tools.git(repository, "rev-parse", "origin/develop")
        if self.tools.git(repository, "rev-parse", "--abbrev-ref", "HEAD") != "develop":
            if self._dirty(repository):
                raise NpmReleaseError(f"{definition.repository} has uncommitted changes before checkout")
            self.tools.git(repository, "checkout", "develop")
        head = self.tools.git(repository, "rev-parse", "HEAD")
        # A recorded advance survives an interrupted push or publication. Older runs can
        # also have stopped just after the local fast-forward, before saving the SHA.
        recorded = record.get("advanceCommit")
        for candidate in dict.fromkeys((remote, head)):
            if recorded and candidate != recorded:
                continue
            if (self.tools.git(repository, "log", "-1", "--format=%s", candidate) != message
                    or self.tools.git_result(repository, "merge-base", "--is-ancestor", merge, candidate).returncode):
                continue
            evidence = self._advance_evidence(definition, candidate)
            base = evidence["base"]
            manifest = json.loads(self.tools.git(repository, "show", f"{candidate}:package.json"))
            if (self.tools.git(repository, "show", "-s", "--format=%P", candidate) != base
                    or not str(manifest.get("version")).startswith(f"{record['nextBase']}-dev.")
                    or not evidence["paths"] or set(evidence["paths"]) - self._allowed_paths(definition)
                    or (candidate != remote and base not in (remote, merge)
                        and not self._merged_develop(repository, base, remote, merge))):
                raise NpmReleaseError(f"cannot confirm {candidate[:8]} is the release's development advance")
            return {**evidence, **self._push_advance(definition, candidate, run)}
        if recorded:
            raise NpmReleaseError(f"develop no longer holds the recorded advance {recorded[:8]}")
        self._require_clean(repository, head, develop=True)
        if head != remote and head != merge:
            # Accept the tree-preserving merge left by an older interrupted advance.
            if not self._merged_develop(repository, head, remote, merge):
                self.tools.git(repository, "merge", "--ff-only", remote)
                self._require_clean(repository, remote, develop=True)
                head = remote
        with self.tools.worktree(repository, head) as checkout:
            if self.tools.git_result(checkout, "merge-base", "--is-ancestor", merge, head).returncode:
                if head == prepared:
                    self.tools.git(checkout, "merge", "--ff-only", merge)
                else:
                    # If develop advanced on origin, taking main must leave develop's tree intact.
                    self.tools.git(checkout, "merge", "--no-edit", "--no-ff", merge)
                    if self.tools.git_result(checkout, "diff", "--quiet", head, "HEAD").returncode:
                        raise NpmReleaseError("taking the release merge into develop changed develop's tree")
            evidence = self._advance_tree(checkout, definition, record, run, message)
            advance = self.tools.git(checkout, "rev-parse", "HEAD")
            self._build_advance(checkout, definition, advance, run)
            self._require_clean(repository, head, develop=True)
            self.tools.git(repository, "merge", "--ff-only", advance)
            with self._lock:
                record["advanceCommit"] = advance
                self.state.save(run)
            return {**evidence, **self._push_advance(definition, advance, run, built=checkout)}

    def _merged_develop(self, repository: Path, head: str, remote: str, merge: str) -> bool:
        parents = self.tools.git(repository, "show", "-s", "--format=%P", head).split()
        return (parents == [remote, merge]
                and self.tools.git_result(repository, "diff", "--quiet", remote, head).returncode == 0)

    def _development_version(self, repository: Path, base: str, record: dict) -> tuple[str, str]:
        short = self.tools.git(repository, "rev-parse", "--short", base)
        # The workflow that publishes a development package derives its version from the commit it
        # builds, in UTC. That commit does not exist yet, so this string names the one below it.
        seconds = int(self.tools.git(repository, "show", "-s", "--format=%ct", base))
        date = dt.datetime.fromtimestamp(seconds, dt.timezone.utc).strftime("%Y%m%d")
        development_version = f"{record['nextBase']}-dev.{date}.{commit_identifier(short)}"
        return short, development_version

    def _advance_tree(self, repository: Path, definition: NpmPackage, record: dict, run: dict, message: str) -> dict:
        head = self.tools.git(repository, "rev-parse", "HEAD")
        short, development_version = self._development_version(repository, head, record)
        log = self._logs(run, definition, "develop")
        self.tools.logged(["npm", "version", development_version, "--no-git-tag-version"], repository, log)
        evidence: dict = {"version": development_version, "base": head}
        if definition.published_manifest:
            path = repository / definition.published_manifest
            path.write_text(published_manifest_name(path.read_text(), definition.dev_name))
        if definition.consumes_model:
            pin = self._development_model_pin(definition, record)
            self._install_model(repository, definition, dependency_spec(None, pin), log)
            for resolution in self._model_resolutions(repository, definition):
                if resolution["version"] != pin:
                    raise NpmReleaseError(f"{resolution['directory']} resolves {resolution['version']}, not {pin}")
            evidence["modelPin"] = pin
        if definition.load_trace:
            path = repository / definition.load_trace
            stamp = f"{self.tools.local_now().strftime('%Y-%m-%d %H:%M')} {short}"
            path.write_text(stamp_load_trace(path.read_text(), stamp))
        changed = self._dirty(repository)
        stray = sorted(set(changed) - self._allowed_paths(definition))
        if stray:
            raise NpmReleaseError(f"advancing {definition.repository} changed paths it does not own: {', '.join(stray)}")
        self.tools.git(repository, "add", "--", *changed)
        tree = self.tools.git(repository, "write-tree")
        self.tools.git(repository, "commit", "-m", message)
        if (self.tools.git(repository, "rev-parse", "HEAD^{tree}") != tree
                or self.tools.git(repository, "show", "-s", "--format=%P", "HEAD") != head):
            raise NpmReleaseError("the development commit differs from the prepared advance")
        return {**evidence, "paths": changed}

    def _build_advance(self, checkout: Path, definition: NpmPackage, advance: str, run: dict) -> None:
        log = self._logs(run, definition, "develop")
        self._require_clean(checkout, advance)
        self._install(definition, checkout, log)
        self._require_clean(checkout, advance)
        for command in definition.development_check:
            self.tools.logged(list(command), checkout, log)
        self._require_clean(checkout, advance)

    def _advance_evidence(self, definition: NpmPackage, advance: str) -> dict:
        """What an advance commit made by an interrupted attempt would have recorded about itself.

        The development checks read it to decide whether the commit moves only versions and pins.
        """
        git = self.tools.git
        repository = self.repository(definition)
        base = git(repository, "rev-parse", f"{advance}^")
        evidence: dict = {"base": base,
                          "paths": sorted(git(repository, "diff", "--name-only", base, advance).splitlines())}
        pins = set()
        for directory in definition.model_manifests:
            path = "package.json" if directory == "." else f"{directory}/package.json"
            manifest = json.loads(git(repository, "show", f"{advance}:{path}"))
            pins.add(str((manifest.get("dependencies") or {}).get(MODEL_PUBLIC_NAME))
                     .removeprefix(f"npm:{MODEL_DEV_NAME}@"))
        if len(pins) == 1:
            evidence["modelPin"] = pins.pop()
        return evidence

    def _publish_dev_package(self, definition: NpmPackage, advance: str, run: dict, *,
                             built: Path | None = None) -> dict | None:
        """Reuse only this call's private build. A resumed advance gets a new worktree."""
        if not definition.publishes_dev_package:
            return None
        credentials = environment_with_nexus_credentials(dict(self.tools.environment))
        username = credentials.get("BMIR_NEXUS_USERNAME", "")
        password = credentials.get("BMIR_NEXUS_PASSWORD", "")
        if not username or not password:
            return None
        repository = self.repository(definition)
        manifest = json.loads(self.tools.git(repository, "show", f"{advance}:package.json"))
        base = str(manifest.get("version") or "").split("-", 1)[0]
        seconds = int(self.tools.git(repository, "show", "-s", "--format=%ct", advance))
        date = dt.datetime.fromtimestamp(seconds, dt.timezone.utc).strftime("%Y%m%d")
        sha = self.tools.git(repository, "rev-parse", "--short=7", advance)
        dev_version = f"{base}-dev.{date}.{commit_identifier(sha)}"
        reused = {
            "devPackage": f"{definition.dev_name}@{dev_version}",
            "devVersion": dev_version,
            "devPublished": False,
            "devReused": True,
        }
        if self.tools.npm_view(f"{definition.dev_name}@{dev_version}", NEXUS_REGISTRY) is not None:
            return reused
        source = nullcontext(built) if built is not None else self.tools.worktree(repository, advance)
        with source as checkout:
            if built is None:
                self._build_advance(checkout, definition, advance, run)
            self._require_clean(checkout, advance)
            result = self._publish_stage(checkout, definition, dev_version, username, password)
        if result.returncode:
            # The repository's own CI publishes the same version from the same push.
            if self.tools.npm_view(f"{definition.dev_name}@{dev_version}", NEXUS_REGISTRY) is not None:
                return reused
            raise NpmReleaseError(
                f"npm publish {definition.dev_name}@{dev_version} to Nexus failed: {result.detail}")
        self.report(f"  published {definition.dev_name}@{dev_version} to Nexus from {advance[:8]}")
        return {
            "devPackage": f"{definition.dev_name}@{dev_version}",
            "devVersion": dev_version,
            "devPublished": True,
        }

    def _publish_stage(self, repository: Path, definition: NpmPackage, dev_version: str, username: str, password: str):
        stage_manifest_path = repository / definition.stage_directory / "package.json"
        if not stage_manifest_path.resolve().is_relative_to(repository.resolve()):
            raise NpmReleaseError("the development package points outside its build checkout")
        stage_manifest = json.loads(stage_manifest_path.read_text(encoding="utf-8"))
        if stage_manifest.get("name") != definition.dev_name:
            raise NpmReleaseError(
                f"{definition.stage_directory}/package.json names {stage_manifest.get('name')!r}, "
                f"expected {definition.dev_name!r}"
            )
        stage_manifest["version"] = dev_version
        stage_manifest_path.write_text(json.dumps(stage_manifest, indent=2) + "\n", encoding="utf-8")

        encoded = base64.b64encode(password.encode("utf-8")).decode("ascii")
        fd, userconfig = tempfile.mkstemp(prefix="cedar-npmrc-", text=True)
        try:
            Path(userconfig).chmod(0o600)
            with open(fd, "w", encoding="utf-8") as handle:
                handle.write(
                    f"@org.metadatacenter:registry={NEXUS_REGISTRY}\n"
                    f"//nexus.bmir.stanford.edu/repository/npm-cedar/:username={username}\n"
                    f"//nexus.bmir.stanford.edu/repository/npm-cedar/:_password={encoded}\n"
                    "//nexus.bmir.stanford.edu/repository/npm-cedar/:always-auth=true\n"
                )
            return self.tools.npm(
                repository,
                "publish", f"./{definition.stage_directory}",
                "--tag", "dev",
                f"--userconfig={userconfig}",
                f"--registry={NEXUS_REGISTRY}",
                check=False,
            )
        finally:
            Path(userconfig).unlink(missing_ok=True)

    def _push_advance(self, definition: NpmPackage, advance: str, run: dict | None = None, *,
                      built: Path | None = None) -> dict:
        repository = self.repository(definition)
        remote = self._remote_ref(repository, "refs/heads/develop")
        if remote != advance:
            if self.tools.git_result(repository, "merge-base", "--is-ancestor", str(remote), advance).returncode:
                raise NpmReleaseError(
                    f"origin develop moved to {str(remote)[:8]} while the release advanced it; "
                    f"merge it into develop and push {advance[:8]}'s change by hand")
            self.tools.git(repository, "push", "origin", f"{advance}:refs/heads/develop")
            if self._remote_ref(repository, "refs/heads/develop") != advance:
                raise NpmReleaseError("origin develop does not hold the advance commit after the push")
        manifest = json.loads(self.tools.git(repository, "show", f"{advance}:package.json"))
        result: dict = {"commit": advance, "version": manifest.get("version")}
        if run is not None:
            dev_info = self._publish_dev_package(definition, advance, run, built=built)
            if dev_info:
                result.update(dev_info)
        return result

    def _is_mechanical_develop_advance(self, definition: NpmPackage, record: dict) -> bool:
        """Attest only the exact committed tree built by this run."""
        repository = self.repository(definition)

        def git(*args):
            result = self.tools.git_result(repository, *args)
            if result.returncode:
                raise NpmReleaseError("cannot read the development advance")
            return result.stdout if args[0] == "show" and ":" in args[-1] else result.stdout.strip()

        try:
            merge = record["evidence"]["merge"]["commit"]
            for revision in (merge, record["baseCommit"], record["evidence"]["develop"]["commit"]):
                if not re.fullmatch(r"[a-f0-9]{40}", revision):
                    return False
            short, version = self._development_version(repository, merge, record)
            return matches_advance(definition, record, git, version, short)
        except (NpmReleaseError, KeyError, ValueError, TypeError, AttributeError, OSError, OverflowError):
            return False

    def _development_checks(self, definition: NpmPackage, record: dict, run: dict) -> dict:
        commit = record["evidence"]["develop"]["commit"]
        if (
            run.get("skipMechanicalDevelopmentChecks")
            and not run.get("fullDevelopmentChecks")
            and self._is_mechanical_develop_advance(definition, record)
        ):
            desc = release_attestation(
                commit, f"mechanical dev advance {record['nextBase']}-dev; build & package verified locally")
            posted = self.tools.gh(
                "api", "--method", "POST",
                f"repos/{definition.github}/statuses/{commit}",
                "-f", "state=success",
                "-f", f"context={LOCAL_CI_STATUS_CONTEXT}",
                "-f", f"description={desc}",
                check=False,
            )
            if posted.returncode == 0:
                self.report(
                    f"  attested mechanical development advance on {commit[:8]} "
                    f"({LOCAL_CI_STATUS_CONTEXT}=success; skipped duplicate browser/visual CI)"
                )
                return {
                    "commit": commit,
                    "mechanicalAdvance": True,
                    "paths": list(record["evidence"]["develop"]["paths"]),
                    "localCI": {
                        "detail": desc,
                        "status": {"context": LOCAL_CI_STATUS_CONTEXT, "state": "success"},
                    },
                }
        return self._wait_for_runs(definition, commit, pull_request=None, label="development")

    # Run stage -------------------------------------------------------------------------------

    def _baselines(self, run: dict) -> dict:
        """Refresh the reviewed lock baselines the release moved, and commit only that file."""
        repositories = sorted({PACKAGES[record["package"]].repository for record in run["packages"]})
        if run.get("deferBaselines"):
            return {"deferred": True, "repositories": repositories}
        if self.platform_release_active and self.platform_release_active():
            raise NpmReleaseWait(
                "a platform release is active, and committing to cedar-development would move a "
                "repository its train captured; resume once that release is accepted")
        development = self.home / "cedar-development"

        def refresh():
            if self.baseline_refresher is None:
                raise NpmReleaseError("no lock baseline refresher is configured")
            return self.baseline_refresher(repositories)

        def remember(pending):
            run["baselineCommit"] = pending
            self.state.save(run)

        titles = " and ".join(PACKAGES[record["package"]].title for record in run["packages"])
        try:
            code, commit = refresh_baseline_commit(
                development, self.tools.git, refresh, f"Refresh the npm audit baselines the {titles} release moved",
                run.get("baselineCommit"), remember)
        except ReleaseError as error:
            raise NpmReleaseError(str(error)) from error
        if code:
            raise NpmReleaseError(f"cedarcli publish baselines --refresh failed with exit {code}")
        if not commit:
            return {"changed": False, "repositories": repositories}
        return {"changed": True, "commit": commit, "repositories": repositories}
