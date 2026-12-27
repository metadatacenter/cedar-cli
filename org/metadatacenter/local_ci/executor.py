"""Run one workflow job on this machine the way a GitHub runner would.

Each job gets a fresh workspace, an environment holding nothing from the shell that started it
beyond the tools themselves, and the workflow's own steps in order. Local CI implements the setup
actions the workflows use (checkout from the local checkouts at exact commits, Java, Node and Python
setup, caching as a no-op, artifacts handed from one job to the next) and runs every `run:` step
with the condition, environment and working directory the workflow gives it. A leg that runs on
Linux runs its steps in a container, as the containers module describes.

A log never holds a secret's value, and the script of a step, whose text can hold one, is readable by
this user alone and removed when the step ends.
"""
from __future__ import annotations

import base64
from contextlib import ExitStack
import contextvars
import datetime as dt
import glob
import hashlib
import json
import os
import posixpath
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from org.metadatacenter.local_ci import containers
from org.metadatacenter.local_ci.containers import Container, Places
from org.metadatacenter.local_ci.coverage import (
    LegCoverage, local_runner, python_interpreter, resolve_ref, run_defaults)
from org.metadatacenter.local_ci.errors import LocalCIError
from org.metadatacenter.local_ci.registry import github_name
from org.metadatacenter.local_ci.expressions import (
    UnsupportedExpression, condition, interpolate, to_string)
from org.metadatacenter.local_ci.workflows import git, step_key
from org.metadatacenter.release_support.policy import REQUIRED_JAVA_MAJOR, REQUIRED_NODE_VERSION
from org.metadatacenter.util import process_group

DEFAULT_JOB_MINUTES = 360
SAFE_VARIABLES = ("HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "SHELL", "DOCKER_HOST",
                  "DOCKER_CONFIG", "SSH_AUTH_SOCK", "TZ")
SYSTEM_PATH = ("/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin", "/usr/bin", "/bin",
               "/usr/sbin", "/sbin", "/Applications/Docker.app/Contents/Resources/bin")
LEG_DIRECTORY_LENGTH = 120
# Where a run keeps the test reports it collects, beside the artifacts its jobs keep.
STRUCTURED_TESTS = "structured-tests"
CANCELLATION_POLL_SECONDS = 0.25


def leg_directory(label: str) -> str:
    """The directory one job leg runs in: readable, and distinct for every leg of a run.

    A leg's label spells out its matrix, so legs of one job can differ only near the end of a long
    label, as shards do. A name that has to be shortened keeps a digest of the whole label.
    """
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", label).strip("-")
    if len(slug) <= LEG_DIRECTORY_LENGTH:
        return slug
    digest = hashlib.sha256(label.encode("utf-8")).hexdigest()[:12]
    return f"{slug[:LEG_DIRECTORY_LENGTH - len(digest) - 1].rstrip('-')}-{digest}"


@dataclass
class StepResult:
    name: str
    conclusion: str
    seconds: float = 0.0
    detail: str = ""


@dataclass
class JobResult:
    leg: str
    conclusion: str
    seconds: float
    log: str
    steps: list[StepResult] = field(default_factory=list)
    outputs: dict = field(default_factory=dict)
    called: list["JobResult"] = field(default_factory=list)
    container: dict = field(default_factory=dict)
    omitted: bool = False

    @property
    def outcome(self) -> str:
        """The result another job reads. An omitted job stands for a publication GitHub carries out."""
        return "success" if self.omitted else self.conclusion

    def as_record(self) -> dict:
        record = {"leg": self.leg, "conclusion": self.conclusion, "seconds": round(self.seconds, 1),
                  "log": self.log,
                  "steps": [{"name": step.name, "conclusion": step.conclusion,
                             "seconds": round(step.seconds, 1),
                             **({"detail": step.detail} if step.detail else {})}
                            for step in self.steps]}
        if self.container:
            record["container"] = dict(self.container)
        if self.called:
            record["called"] = [child.as_record() for child in self.called]
        return record


def job_outcome(legs: list[JobResult]) -> dict:
    """The entry of `needs` for a job, over every leg of its matrix."""
    outcomes = {leg.outcome for leg in legs}
    outputs: dict = {}
    for leg in legs:
        outputs.update(leg.outputs)
    result = "failure" if "failure" in outcomes else (
        "skipped" if outcomes == {"skipped"} else "success")
    return {"result": result, "outputs": outputs}


def ancestor_results(job_id: str, needs: dict[str, list[str]], finished: dict[str, str]) -> list[str]:
    """The results of every job a job depends on, directly or through another.

    GitHub judges `success()` and `failure()` in a job's condition over the whole chain, so a job
    is skipped after a skipped or failed ancestor even when the job between them passed.
    """
    results = []
    seen: set[str] = set()
    pending = list(needs.get(job_id, []))
    while pending:
        job = pending.pop()
        if job not in seen:
            seen.add(job)
            results.append(finished[job])
            pending.extend(needs.get(job, []))
    return results


def base_environment(source: dict, toolchain: dict) -> dict:
    """What a clean runner offers: the tools, a home, and nothing a developer shell exported."""
    environment = {name: source[name] for name in SAFE_VARIABLES if source.get(name)}
    environment.setdefault("LANG", "en_US.UTF-8")
    paths = [entry for entry in toolchain.get("PATH", "").split(os.pathsep) if entry]
    for directory in SYSTEM_PATH:
        if directory not in paths:
            paths.append(directory)
    environment["PATH"] = os.pathsep.join(paths)
    if toolchain.get("JAVA_HOME"):
        environment["JAVA_HOME"] = toolchain["JAVA_HOME"]
    environment["CI"] = "true"
    environment["TERM"] = "dumb"
    return environment


def _parse_command_file(path: Path) -> dict:
    """NAME=value lines and NAME<<DELIMITER blocks, as GITHUB_ENV and GITHUB_OUTPUT hold them."""
    values = {}
    if not path.exists():
        return values
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if "<<" in line and ("=" not in line or line.index("<<") < line.index("=")):
            name, delimiter = line.split("<<", 1)
            collected = []
            while index < len(lines) and lines[index] != delimiter:
                collected.append(lines[index])
                index += 1
            index += 1
            values[name.strip()] = "\n".join(collected)
        elif "=" in line:
            name, value = line.split("=", 1)
            values[name.strip()] = value
    return values


def _masks(secrets: dict) -> list[str]:
    """The texts a log hides: each secret, each line of one that has several, and its base64 form.

    An account's name is not confidential, and Nexus's is a word most lines of a CEDAR log hold.
    """
    masks = set()
    for value in (value for name, value in secrets.items() if not name.endswith("_USERNAME")):
        masks.update({value, *(line.strip() for line in value.splitlines()),
                      base64.b64encode(value.encode("utf-8")).decode("ascii")})
    # Longest first, so a secret that contains another is hidden whole.
    return sorted((mask for mask in masks if mask), key=len, reverse=True)


class _Log:
    def __init__(self, path: Path, secrets: dict | None = None):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = path.open("a", encoding="utf-8")
        self.lock = threading.Lock()
        self.masks = _masks(secrets or {})

    def write(self, text: str) -> None:
        for mask in self.masks:
            text = text.replace(mask, "***")
        with self.lock:
            self.handle.write(text)
            self.handle.flush()

    def close(self) -> None:
        self.handle.close()


class JobRunner:
    """Runs the job legs of one repository at one commit, in one local CI run directory."""

    def __init__(self, *, cedar_home: Path, repository: str, revision: str, parent: str | None,
                 run_directory: Path, environment: dict, secrets: dict, maven_repository: Path,
                 reporter: Callable[[str], None] = lambda line: None,
                 command_runner=subprocess.Popen, clock=time.monotonic, run_id: str | None = None,
                 branch: str = "develop"):
        self.cedar_home = Path(cedar_home)
        self.repository = repository
        self.branch = branch
        # The checkout may sit under a directory, as mcp/cedar-cee-mcp does; GitHub names it alone.
        self.github_repository = f"metadatacenter/{github_name(repository)}"
        self.revision = revision
        self.parent = parent
        self.run_directory = Path(run_directory)
        self.environment = environment
        self.secrets = secrets
        self.maven_repository = Path(maven_repository)
        cache_root = self.maven_repository.parent.parent
        self.npm_cache = cache_root / "npm-cache"
        self.cache_root = cache_root
        self.reporter = reporter
        self.command_runner = command_runner
        self.clock = clock
        self.run_id = run_id or uuid.uuid4().hex[:12]
        self.artifacts = self.run_directory / "artifacts"
        self.inputs_used: dict[str, str] = {repository: revision}
        self.fetched: set[str] = set()
        self.lock = threading.Lock()

    # -- contexts ---------------------------------------------------------------------------

    def github_context(self, workspace: str, event_path: str, job_id: str, workflow_name: str) -> dict:
        before = self.parent  # push base, never inferred from the commit parent
        return {
            "event_name": "push", "ref": f"refs/heads/{self.branch}", "ref_name": self.branch,
            "ref_type": "branch", "sha": self.revision,
            "repository": self.github_repository, "repository_owner": "metadatacenter",
            "workspace": workspace, "run_id": self.run_id, "run_number": "1", "run_attempt": "1",
            "server_url": "https://github.com", "api_url": "https://api.github.com",
            "actor": "local-ci", "triggering_actor": "local-ci", "base_ref": "", "head_ref": "",
            "job": job_id, "workflow": workflow_name, "action": "",
            "event_path": event_path,
            "event": {"before": before, "after": self.revision, "ref": f"refs/heads/{self.branch}",
                      "head_commit": {"id": self.revision},
                      "repository": {"full_name": self.github_repository,
                                     "name": github_name(self.repository), "default_branch": self.branch}},
        }

    # -- running ----------------------------------------------------------------------------

    def run(self, coverage: LegCoverage, needs: dict, *, ancestors: list[str] | None = None,
            inputs: dict | None = None, label: str | None = None) -> JobResult:
        """Run one leg. `needs` is the context its expressions read, and `ancestors` the results of
        every job it depends on, which its condition is judged by; by default those of `needs`."""
        if not coverage.covered or coverage.before != self.parent:
            raise LocalCIError("job does not have coverage for this push")
        if any(not self.secrets.get(name) for name in coverage.required_secrets):
            raise LocalCIError("a secret required by the job is unavailable")
        if ancestors is None:
            ancestors = [need.get("result") for need in needs.values()]
        leg = coverage.leg
        config = coverage.config
        slug = leg_directory(label or leg.leg)
        job_root = self.run_directory / "jobs" / slug
        try:
            job_root.mkdir(parents=True)
        except FileExistsError as error:
            raise LocalCIError(f"two legs of {self.repository} share the directory {slug}; "
                               "a leg never runs in another leg's workspace") from error
        workspace = job_root / "workspace"
        temporary = job_root / "tmp"
        meta = job_root / "meta"
        for directory in (workspace, temporary, meta):
            directory.mkdir(parents=True, exist_ok=True)
        log = _Log(job_root / "job.log", self.secrets)
        started = self.clock()
        kind = self._linux_kind(coverage)
        here = Places(str(workspace), str(temporary), str(meta), str(temporary / "toolcache"),
                      self.environment.get("HOME", ""))
        where = containers.places(kind, self.repository) if kind else here
        event_path = f"{where.commands}/event.json" if kind else str(job_root / "event.json")
        github = self.github_context(where.workspace, event_path, leg.job_id, leg.workflow.name)
        (meta / "event.json" if kind else job_root / "event.json").write_text(
            json.dumps(github["event"], indent=2))
        context = {
            "github": github, "matrix": dict(leg.matrix), "needs": needs, "inputs": inputs or {},
            "secrets": dict(self.secrets), "steps": {}, "env": {},
            "runner": {**local_runner(bool(kind)), "temp": where.temporary,
                       "tool_cache": where.tool_cache, "name": "local-ci"},
            "job": {"status": "success"},
            "strategy": {"fail-fast": True, "job-index": 0, "job-total": 1, "max-parallel": 1},
        }
        definition = leg.definition
        result = JobResult(leg.leg, "success", 0.0, str(log.path))
        try:
            document_env = self._env_values(leg.workflow.document.get("env"), context)
            context["env"] = dict(document_env)
            if config.omit:
                result.conclusion = "skipped"
                result.omitted = True
                result.steps.append(StepResult("job", "skipped", 0.0, f"omitted: {config.omit}"))
                log.write(f"== {leg.leg}: omitted ({config.omit})\n")
                return result
            if not condition(definition.get("if"), context,
                             lambda name: self._job_status(name, ancestors)):
                result.conclusion = "skipped"
                log.write(f"== {leg.leg}: skipped by its condition\n")
                return result
            spec = containers.job_container(definition) or {}
            job_env = {**document_env, **self._env_values(spec.get("env"), context),
                       **self._env_values(definition.get("env"), context), **config.env}
            context["env"] = dict(job_env)
            if "uses" in definition:
                result.called = self._run_called(coverage, context, slug)
                result.conclusion = "success" if all(
                    child.conclusion in ("success", "skipped") for child in result.called) else "failure"
                return result
            container = None
            try:
                with ExitStack() as slot_stack:
                    if kind:
                        slot_stack.enter_context(
                            containers.container_slot(self.cedar_home, self.environment)
                        )
                        container = self._start_container(coverage, context, kind, meta, slug, log)
                        result.container = container.record()
                    try:
                        self._run_steps(coverage, context, job_env, job_root, where, log, result, container)
                    finally:
                        if config.cleanup:
                            self._cleanup(config.cleanup, context, here, log)
                        if container is not None:
                            container.end("the job finished")
            except BaseException:
                if container is not None and not container.ended:
                    container.end("the job stopped")
                raise
            outputs = definition.get("outputs") or {}
            result.outputs = {name: to_string(interpolate(value, context))
                              for name, value in outputs.items()}
            return result
        except (LocalCIError, UnsupportedExpression) as error:
            result.conclusion = "failure"
            result.steps.append(StepResult("local CI", "failure", 0.0, str(error)))
            log.write(f"local CI error: {error}\n")
            return result
        finally:
            result.seconds = self.clock() - started
            log.close()

    @staticmethod
    def _linux_kind(coverage: LegCoverage) -> str | None:
        """'job' for a job's own container, 'runner' for the runner image, None for this machine."""
        definition = coverage.leg.definition
        if containers.job_container(definition):
            return "job"
        if coverage.config is not None and coverage.config.linux and containers.runner_release(
                containers.runs_on(definition, coverage.leg.matrix)):
            return "runner"
        return None

    def _start_container(self, coverage: LegCoverage, context: dict, kind: str, meta: Path,
                         slug: str, log) -> Container:
        """The container a Linux leg runs in, started and ready for its first step."""
        definition = coverage.leg.definition
        release = None if kind == "job" else containers.runner_release(
            containers.runs_on(definition, coverage.leg.matrix))
        runner_image = containers.ensure_runner_image(release or "24.04", self.environment, log.write)
        image = containers.image_name(definition, context) if kind == "job" else runner_image
        name = containers.container_name(self.run_id, slug)
        log.write(f"== container {image} ({containers.PLATFORM})\n")
        self.reporter(f"{self.repository} {coverage.leg.leg}: starting {image}")
        return containers.start(name=name, image=image, kind=kind, repository=self.repository,
                                commands=meta, maven_repository=self.maven_repository,
                                npm_cache=self.npm_cache,
                                playwright_cache=(containers.browser_cache(self.cache_root, release)
                                                  if release else None),
                                runner_image=runner_image, environment=self.environment)

    @staticmethod
    def _job_status(name: str, ancestors: list[str]) -> bool:
        if name == "always":
            return True
        if name == "cancelled":
            return False
        if name == "failure":
            return "failure" in ancestors
        return all(result == "success" for result in ancestors)

    def _env_values(self, raw, context) -> dict:
        if not raw:
            return {}
        if not isinstance(raw, dict):
            raise LocalCIError("an env block that is not a mapping")
        values = {}
        for name, value in raw.items():
            values[str(name)] = to_string(interpolate(value, {**context, "env": {
                **context.get("env", {}), **values}}))
        return values

    def _run_called(self, coverage: LegCoverage, context: dict, slug: str):
        repository, revision, workflow = coverage.called_workflow
        with self.lock:
            self.inputs_used[f"{repository}:{workflow.path}"] = revision
        call = workflow.document.get("on", {})
        declared = (call.get("workflow_call") or {}).get("inputs") or {} if isinstance(call, dict) else {}
        given = interpolate(coverage.leg.definition.get("with") or {}, context)
        inputs = {name: (spec or {}).get("default") for name, spec in declared.items()}
        inputs.update(given)
        results: list[JobResult] = []
        legs: dict[str, list[JobResult]] = {}
        needed = {child.leg.job_id: child.leg.needs for child in coverage.called}
        pending = list(coverage.called)
        while pending:
            # A pass takes every leg of the jobs it starts, so a job here has finished in full.
            finished = {job_id: job_outcome(done) for job_id, done in legs.items()}
            ready = [child for child in pending
                     if all(need in finished for need in child.leg.needs)]
            if not ready:
                raise LocalCIError(f"{workflow.path} has jobs whose needs never finish")
            for child in ready:
                pending.remove(child)
                child_result = self.run(
                    child, {need: finished[need] for need in child.leg.needs},
                    ancestors=ancestor_results(child.leg.job_id, needed, {
                        job_id: outcome["result"] for job_id, outcome in finished.items()}),
                    inputs=inputs, label=f"{slug}--{child.leg.leg}")
                results.append(child_result)
                legs.setdefault(child.leg.job_id, []).append(child_result)
        return results

    def _run_steps(self, coverage, context, job_env, job_root: Path, where: Places, log, result,
                   container: Container | None = None):
        definition = coverage.leg.definition
        config = coverage.config
        defaults = run_defaults(coverage.leg)
        deadline = self.clock() + 60 * float(interpolate(
            definition.get("timeout-minutes", DEFAULT_JOB_MINUTES), context))
        state = {"failed": False, "env": {}, "path": []}
        steps = definition.get("steps") or []
        for index, raw in enumerate(steps):
            key = step_key(raw, index)
            started = self.clock()
            if key in config.skip:
                result.steps.append(StepResult(key, "skipped", 0.0, f"skipped: {config.skip[key]}"))
                log.write(f"== {key}: skipped ({config.skip[key]})\n")
                continue
            step = config.local_step(key, raw)
            context["env"] = {**job_env, **state["env"]}
            status = lambda name: {"always": True, "cancelled": False,  # noqa: E731
                                   "failure": state["failed"], "success": not state["failed"]}[name]
            try:
                step_env = self._env_values(step.get("env"), context)
                context["env"] = {**job_env, **state["env"], **step_env}
                runs = condition(step.get("if"), context, status)
            except (LocalCIError, UnsupportedExpression) as error:
                # GitHub's runner reads a step's environment before its condition and fails the step
                # when either cannot be evaluated. Later steps still run if they ask to always.
                log.write(f"== {key}\n   {error}\n")
                result.steps.append(StepResult(key, "failure", self.clock() - started, str(error)))
                self._record_step(context, step, "failure", {})
                self._fail(state, context)
                continue
            if not runs:
                result.steps.append(StepResult(key, "skipped", 0.0, "condition false"))
                log.write(f"== {key}: condition false\n")
                self._record_step(context, step, "skipped", {})
                continue
            if self.clock() > deadline:
                raise LocalCIError(f"the job ran past its timeout before {key!r}")
            if container is not None and container.ended:
                raise LocalCIError(f"the job's container ended before {key!r}: {container.ended}")
            self.reporter(f"{self.repository} {coverage.leg.leg}: {key}")
            log.write(f"== {key}\n")
            outputs: dict = {}
            continue_on_error = False
            try:
                continue_on_error = self._continues_on_error(step, context)
                if "uses" in step:
                    outputs = self._action(step, context, job_root, where, state, log,
                                           container) or {}
                    outcome = "success"
                else:
                    outcome, outputs = self._shell(step, context, defaults, job_root, where, state,
                                                   log, deadline, container)
                detail = ""
            except (LocalCIError, UnsupportedExpression, OSError) as error:
                log.write(f"   {error}\n")
                outcome, detail = "failure", str(error)
            conclusion = "success" if outcome == "success" or continue_on_error else "failure"
            result.steps.append(StepResult(key, outcome if outcome == conclusion else "failure (continued)",
                                           self.clock() - started, detail))
            self._record_step(context, step, outcome, outputs, conclusion)
            if conclusion == "failure":
                self._fail(state, context)
        if state["failed"]:
            result.conclusion = "failure"

    @staticmethod
    def _fail(state: dict, context: dict) -> None:
        state["failed"] = True
        context["job"]["status"] = "failure"

    @staticmethod
    def _continues_on_error(step: dict, context: dict) -> bool:
        """Whether the job goes on after the step fails. YAML can give the answer as the text 'false'."""
        return to_string(interpolate(step.get("continue-on-error", False), context)).strip().lower() == "true"

    def _cleanup(self, script, context, here: Places, log):
        """The registry's cleanup, always, after the steps: what an ephemeral runner discards."""
        log.write(f"== cleanup\n$ {script}\n")
        environment = self._process_environment({**context, "env": {}}, {"path": []}, here)
        result = subprocess.run(["bash", "--noprofile", "--norc", "-c", script], cwd=here.workspace,
                                env=environment, text=True, capture_output=True, check=False)
        log.write((result.stdout or "") + (result.stderr or "") + f"-- exit {result.returncode}\n")

    @staticmethod
    def _record_step(context, step, outcome, outputs, conclusion=None):
        if step.get("id"):
            context["steps"][str(step["id"])] = {
                "outcome": outcome, "conclusion": conclusion or outcome, "outputs": outputs}

    def _process_environment(self, context, state, where: Places,
                             container: Container | None = None) -> dict:
        if container is None:
            environment = dict(self.environment)
        else:
            # Nothing from this machine's environment means anything inside the container, so a
            # step there starts from the image's own variables, as on GitHub, plus these.
            environment = {"CI": "true", "LANG": "C.UTF-8", "HOME": container.home,
                           "PATH": container.path}
        # The workflow's variables come first, because what the runner adds stands on top of them:
        # the directories earlier steps put on PATH, the Maven repository, and its own variables,
        # which no workflow can replace.
        environment.update(context["env"])
        if state["path"]:
            environment["PATH"] = os.pathsep.join([*reversed(state["path"]), environment["PATH"]])
        runner = local_runner(container is not None)
        environment.update({
            "GITHUB_WORKSPACE": where.workspace,
            "GITHUB_SHA": self.revision, "GITHUB_REF": f"refs/heads/{self.branch}",
            "GITHUB_REF_NAME": self.branch, "GITHUB_EVENT_NAME": "push",
            "GITHUB_REPOSITORY": self.github_repository,
            "GITHUB_REPOSITORY_OWNER": "metadatacenter", "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_RUN_ID": self.run_id, "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_EVENT_PATH": context["github"]["event_path"],
            "GITHUB_STEP_SUMMARY": f"{where.commands}/summary.md",
            "RUNNER_OS": runner["os"], "RUNNER_ARCH": runner["arch"],
            "RUNNER_TEMP": where.temporary,
        })
        if container is None:
            # On this machine every leg gets a temporary directory of its own. A container has a
            # /tmp of its own already.
            environment.setdefault("TMPDIR", where.temporary)
        maven_options = environment.get("MAVEN_OPTS", "")
        if "-Dmaven.repo.local=" not in maven_options:
            environment["MAVEN_OPTS"] = (f"{maven_options} " if maven_options else "") + \
                f"-Dmaven.repo.local={self.maven_repository}"
        if container is not None:
            environment["RUNNER_TOOL_CACHE"] = container.tool_cache
            environment.setdefault("NPM_CONFIG_CACHE", str(self.npm_cache))
            if container.browsers:
                environment.setdefault("PLAYWRIGHT_BROWSERS_PATH", container.browsers)
        if not self.environment.get("CEDAR_LOCAL_CI_KEEP_WORKERS"):
            cpus = os.cpu_count() or 2
            if cpus >= 16 and environment.get("CEDAR_TEST_WORKERS") in {"1", "2"}:
                environment["CEDAR_TEST_WORKERS"] = "4"
        return environment

    def _shell(self, step, context, defaults, job_root: Path, where: Places, state, log, deadline,
               container: Container | None = None):
        script = to_string(interpolate(step["run"], context))
        directory = step.get("working-directory") or defaults.get("working-directory") or ""
        directory = to_string(interpolate(directory, context)) if directory else ""
        cwd = posixpath.join(where.workspace, directory) if directory else where.workspace
        present = container.is_directory(cwd) if container is not None else Path(cwd).is_dir()
        if not present:
            raise LocalCIError(f"the working directory {directory} does not exist")
        meta = job_root / "meta"
        shell = step.get("shell") or defaults.get("shell") or "bash"
        # The script sits beside the file commands, which a container sees mounted from here.
        # A secret the workflow substitutes into the command is part of its text.
        script_name = f"step-{uuid.uuid4().hex[:8]}.sh"
        script_file = meta / script_name
        # Register cleanup before the first write, including failures before process launch.
        with ExitStack() as files:
            files.callback(script_file.unlink, missing_ok=True)
            script_file.touch(mode=0o600)
            script_file.write_text(script, encoding="utf-8")
            return self._run_script(step, context, job_root, where, state, log, deadline, container,
                                    script=script, script_name=script_name, directory=directory, cwd=cwd,
                                    shell=shell, files=files)

    def _run_script(self, step, context, job_root: Path, where: Places, state, log, deadline,
                    container: Container | None, *, script: str, script_name: str, directory: str,
                    cwd: str, shell: str, files: ExitStack):
        meta = job_root / "meta"
        script_path = f"{where.commands}/{script_name}"
        command = (["bash", "--noprofile", "--norc", "-eo", "pipefail", script_path]
                   if shell == "bash" else ["sh", "-e", script_path])
        launch_environment = None
        output_name = f"output-{uuid.uuid4().hex[:8]}"
        output_file = meta / output_name
        env_file = meta / "env"
        path_file = meta / "path"
        for path in (output_file, env_file, path_file, meta / "summary.md"):
            files.callback(path.unlink, missing_ok=True)
            path.touch(mode=0o600, exist_ok=False)
        environment = self._process_environment(context, state, where, container)
        environment.update({"GITHUB_OUTPUT": f"{where.commands}/{output_name}",
                            "GITHUB_ENV": f"{where.commands}/env",
                            "GITHUB_PATH": f"{where.commands}/path"})
        if container is not None:
            variables_name = f"variables-{uuid.uuid4().hex[:8]}"
            variables = meta / variables_name
            files.callback(variables.unlink, missing_ok=True)
            containers.write_environment(variables, environment)
            command = container.command(command, cwd=cwd,
                                        env_file=f"{where.commands}/{variables_name}")
            launch_environment = container.client_environment
        limit = step.get("timeout-minutes")
        remaining = deadline - self.clock()
        timeout = min(remaining, 60 * float(interpolate(limit, context))) if limit else remaining
        if containers.is_cancelled():
            raise LocalCIError("local CI was cancelled")
        log.write(f"$ ({directory or '.'}) {script.strip()}\n")
        report_started = time.time()
        # A session of its own lets a step that has to stop take the processes it started with it.
        # A child left behind would hold the pipe below open, and the read would never end.
        process = self.command_runner(command, cwd=cwd if container is None else str(job_root),
                                      env=environment if container is None else launch_environment,
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                      errors="replace", start_new_session=True)

        def stop(reason: str):
            if not process_group.signal_group(process, signal.SIGKILL):
                process.kill()
            if container is not None:
                # Killing docker exec leaves the step running inside; only ending the container
                # stops it.
                container.end(reason)

        finished = threading.Event()
        expired = threading.Event()

        def watch():
            """Stop the step at its time limit or when the run is cancelled, however silent it is."""
            limit_at = time.monotonic() + max(timeout, 1)
            while not finished.wait(min(CANCELLATION_POLL_SECONDS, max(limit_at - time.monotonic(), 0.01))):
                if time.monotonic() >= limit_at:
                    expired.set()
                    stop("a step ran past its time limit")
                    return
                if containers.is_cancelled():
                    stop("local CI was cancelled")
                    return

        watcher = threading.Thread(target=contextvars.copy_context().run, args=(watch,), daemon=True)
        watcher.start()
        code = None
        try:
            for line in process.stdout:
                log.write(line)
            code = process.wait()
        except BaseException:
            stop("the step was interrupted")
            raise
        finally:
            finished.set()
            watcher.join()
            try:
                from org.metadatacenter.test_monitor import collect_reports
                destination = self.artifacts / STRUCTURED_TESTS / job_root.name / output_name
                count = collect_reports(where.workspace, destination, report_started, container)
                if count:
                    (destination/'step.json').write_text(json.dumps({
                        'startedAt':dt.datetime.fromtimestamp(report_started,dt.timezone.utc).isoformat(),
                        'name':step.get('name','Shell step'), 'exitCode':code})+'\n')
                    log.write(f"Retained {count} structured test reports\n")
            except Exception as error:
                log.write(f"Structured test report collection failed: {error}\n")
        if containers.is_cancelled():
            raise LocalCIError("local CI was cancelled")
        if expired.is_set() or remaining <= 0:
            raise LocalCIError("the step ran past its timeout")
        state["env"].update(_parse_command_file(env_file))
        for line in path_file.read_text().splitlines():
            if line.strip():
                state["path"].append(line.strip())
        outputs = _parse_command_file(output_file)
        log.write(f"-- exit {code}\n")
        return ("success" if code == 0 else "failure"), outputs

    # -- actions ----------------------------------------------------------------------------

    def _action(self, step, context, job_root: Path, where: Places, state, log,
                container: Container | None = None):
        workspace = Path(where.workspace)
        action = str(step["uses"]).split("@", 1)[0].strip()
        if action.startswith("actions/cache"):
            log.write("   the cache is local; nothing to restore or save\n")
            return {"cache-hit": "false"}
        inputs = {name: to_string(value) for name, value in
                  (interpolate(step.get("with") or {}, context) or {}).items()}
        if container is not None:
            return self._container_action(action, inputs, job_root, where, state, log, container)
        if action == "actions/checkout":
            return self._checkout(inputs, workspace, log)
        if action == "actions/setup-java":
            java_home = self.environment.get("JAVA_HOME")
            if not java_home:
                raise LocalCIError(f"no Java {REQUIRED_JAVA_MAJOR} is available to set up")
            state["path"].append(str(Path(java_home) / "bin"))
            return {}
        if action == "actions/setup-node":
            version = inputs.get("node-version", "").strip()
            if not version and inputs.get("node-version-file"):
                version = (workspace / inputs["node-version-file"]).read_text().strip()
            wanted = version if version.startswith("v") else f"v{version}"
            if wanted != REQUIRED_NODE_VERSION:
                raise LocalCIError(
                    f"the job asks for Node {version}; local CI runs Node {REQUIRED_NODE_VERSION}")
            return {}
        if action == "actions/setup-python":
            version = inputs.get("python-version", "").strip()
            interpreter = python_interpreter(version)
            if not interpreter:
                raise LocalCIError(f"this machine has no Python {version}")
            venv = Path(where.temporary) / f"python-{version}"
            if not venv.exists():
                result = subprocess.run([interpreter, "-m", "venv", str(venv)], capture_output=True,
                                        text=True, check=False)
                if result.returncode:
                    raise LocalCIError(f"could not create a Python {version} environment: "
                                       f"{result.stderr.strip()}")
            state["path"].append(str(venv / "bin"))
            return {"python-version": version}
        if action == "actions/upload-artifact":
            return self._upload(inputs, workspace, log)
        if action == "actions/download-artifact":
            return self._download(inputs, workspace, log)
        raise LocalCIError(f"local CI does not implement {step['uses']}")

    def _container_action(self, action, inputs, job_root: Path, where: Places, state, log,
                          container: Container) -> dict:
        """An action for a leg in a container. Checkout and the artifacts are carried out here and
        copied across; a setup action selects its tool from the container's tool cache."""
        if action == "actions/checkout":
            staging = Path(tempfile.mkdtemp(prefix="checkout-", dir=str(job_root / "tmp")))
            try:
                destination = posixpath.join(where.workspace, inputs.get("path", "")) \
                    if inputs.get("path") else where.workspace
                if container.has(f"{destination}/.git"):
                    raise LocalCIError(f"{destination} already holds a checkout")
                outputs = self._checkout(inputs, staging, log, scratch=job_root / "tmp")
                container.copy_in(staging / inputs["path"] if inputs.get("path") else staging,
                                  destination)
                return outputs
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        if action == "actions/upload-artifact":
            return self._container_upload(inputs, job_root, where, log, container)
        if action == "actions/download-artifact":
            return self._container_download(inputs, where, log, container)
        if action not in ("actions/setup-java", "actions/setup-node", "actions/setup-python"):
            raise LocalCIError(f"local CI does not implement {action}")
        cache = container.tool_cache
        if action == "actions/setup-java":
            java_home = f"{cache}/java/{REQUIRED_JAVA_MAJOR}"
            if not container.has(f"{java_home}/bin/java"):
                raise LocalCIError(f"the container has no Java {REQUIRED_JAVA_MAJOR} at {java_home}")
            state["path"].append(f"{java_home}/bin")
            state["env"]["JAVA_HOME"] = java_home
            return {"path": java_home, "version": str(REQUIRED_JAVA_MAJOR)}
        if action == "actions/setup-node":
            version = inputs.get("node-version", "").strip()
            if not version and inputs.get("node-version-file"):
                version = container.read(posixpath.join(where.workspace,
                                                        inputs["node-version-file"])).strip()
            wanted = version if version.startswith("v") else f"v{version}"
            if wanted != REQUIRED_NODE_VERSION:
                raise LocalCIError(
                    f"the job asks for Node {version}; local CI runs Node {REQUIRED_NODE_VERSION}")
            node = f"{cache}/node/{REQUIRED_NODE_VERSION.removeprefix('v')}"
            if not container.has(f"{node}/bin/node"):
                raise LocalCIError(f"the container has no Node {REQUIRED_NODE_VERSION} at {node}")
            state["path"].append(f"{node}/bin")
            return {"node-version": REQUIRED_NODE_VERSION}
        version = inputs.get("python-version", "").strip()
        if version not in containers.PYTHONS:
            raise LocalCIError(f"the runner image has no Python {version}; it carries "
                               f"{', '.join(containers.PYTHONS)}")
        # A virtual environment of its own, as on this machine, in the container's own /tmp.
        venv = f"/tmp/local-ci-python-{version}"
        created = container.run([f"{cache}/python/{version}/bin/python3", "-m", "venv", venv])
        if created.returncode:
            raise LocalCIError(f"could not create a Python {version} environment: "
                               f"{(created.stderr or created.stdout).strip()}")
        log.write(f"   Python {version} from the tool cache in {venv}\n")
        state["path"].append(f"{venv}/bin")
        return {"python-version": version}

    def _container_upload(self, inputs: dict, job_root: Path, where: Places, log,
                          container: Container) -> dict:
        """upload-artifact for a container: copy each pattern's fixed part out, then match here."""
        patterns = []
        for line in inputs.get("path", "").splitlines():
            pattern = line.strip()
            if not pattern:
                continue
            negate = pattern.startswith("!")
            text = pattern[1:] if negate else pattern
            located = posixpath.normpath(posixpath.join(where.workspace, text))
            if located != where.workspace and not located.startswith(where.workspace + "/"):
                raise LocalCIError(f"the artifact path {text} is outside the workspace")
            patterns.append((negate, posixpath.relpath(located, where.workspace)))
        prefixes = set()
        for negate, text in patterns:
            if not negate:
                fixed = []
                for part in text.split("/"):
                    if any(character in part for character in "*?["):
                        break
                    fixed.append(part)
                prefixes.add("/".join(part for part in fixed if part and part != "."))
        mirror = Path(tempfile.mkdtemp(prefix="artifact-", dir=str(job_root / "tmp")))
        try:
            copied: list[str] = []
            # Shortest first, so a directory arrives before anything a longer pattern names in it.
            for prefix in sorted(prefixes, key=len):
                if any(not done or prefix == done or prefix.startswith(done + "/") for done in copied):
                    continue
                if prefix:
                    present = container.copy_out(posixpath.join(where.workspace, prefix), mirror / prefix)
                else:
                    # A pattern that begins with a wildcard can match anywhere in the workspace.
                    mirror.rmdir()
                    present = container.copy_out(where.workspace, mirror)
                    mirror.mkdir(exist_ok=True)
                if present:
                    copied.append(prefix)
            path = "\n".join(("!" if negate else "") + text for negate, text in patterns)
            return self._upload({**inputs, "path": path}, mirror, log)
        finally:
            shutil.rmtree(mirror, ignore_errors=True)

    def _container_download(self, inputs: dict, where: Places, log, container: Container) -> dict:
        name = inputs.get("name")
        path = inputs.get("path")
        destination = (path if path.startswith("/") else posixpath.join(where.workspace, path)) \
            if path else where.workspace
        for artifact, source in self._kept_artifacts(name):
            target = destination if name else posixpath.join(destination, artifact)
            container.copy_in(source, target)
            log.write(f"   restored the artifact {artifact} into {target}\n")
        return {"download-path": destination}

    def _checkout(self, inputs: dict, workspace: Path, log, scratch: Path | None = None) -> dict:
        repository = inputs.get("repository") or self.github_repository
        name = repository.split("/", 1)[1] if "/" in repository else repository
        if name == github_name(self.repository):
            name = self.repository
        source = self.cedar_home / name
        if not (source / ".git").exists():
            raise LocalCIError(f"{name} is not checked out under {self.cedar_home}")
        ref = inputs.get("ref", "").strip()
        if name == self.repository and not ref:
            revision = self.revision
        else:
            with self.lock:
                if name not in self.fetched and name != self.repository:
                    # A fetch that leaves enough loose objects starts gc in the background, which
                    # packs them and deletes the loose files while the clone below is linking them.
                    git(source, "-c", "gc.auto=0", "-c", "maintenance.auto=false",
                        "fetch", "-q", "origin", check=False)
                    self.fetched.add(name)
            revision = resolve_ref(source, ref or "develop")
        destination = Path(os.path.normpath(workspace / inputs.get("path", "")))
        if not destination.is_relative_to(os.path.normpath(workspace)):
            raise LocalCIError(f"the checkout path {inputs['path']} is outside the workspace")
        destination.mkdir(parents=True, exist_ok=True)
        if (destination / ".git").exists():
            raise LocalCIError(f"{destination} already holds a checkout")
        staging = Path(tempfile.mkdtemp(prefix="checkout-", dir=str(scratch or workspace.parent / "tmp")))
        try:
            # --no-local streams a packfile via upload-pack instead of hardlinking loose files from
            # source/.git/objects, avoiding races when another process repacks or prunes source.
            git(staging.parent, "clone", "-q", "--no-checkout", "--no-local", str(source), str(staging / "clone"))
            shutil.move(str(staging / "clone" / ".git"), str(destination / ".git"))
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        sparse = [line.strip() for line in inputs.get("sparse-checkout", "").splitlines() if line.strip()]
        if sparse:
            # As actions/checkout does: cone mode unless the workflow turns it off.
            cone = inputs.get("sparse-checkout-cone-mode", "true").strip().lower() != "false"
            git(destination, "sparse-checkout", "set", "--cone" if cone else "--no-cone", *sparse)
        try:
            git(destination, "checkout", "-q", "--force", "--detach", revision)
        except LocalCIError as error:
            # Git in another process may repack the source while the clone links its objects, and
            # the clone then lacks some of them. Fetching the commit from the source fills the gap.
            log.write(f"   {error}\n   fetching {revision[:12]} from {name} and checking it out again\n")
            git(destination, "fetch", "-q", str(source), revision)
            git(destination, "checkout", "-q", "--force", "--detach", revision)
        if name != self.repository or revision != self.revision:
            # The commit under test keeps its own entry; another commit of the same repository, such
            # as a performance comparison's base, is recorded beside it.
            key = name if name != self.repository else f"{name}@{revision}"
            with self.lock:
                self.inputs_used[key] = revision
        log.write(f"   {name} at {revision}\n")
        return {"commit": revision, "ref": ref}

    def _artifact(self, name: str) -> Path:
        """Where the run keeps the artifact of a name, which GitHub also refuses if it is a path."""
        if name in (".", "..", STRUCTURED_TESTS) or re.search(r'["\\/:<>|*?\r\n]', name):
            raise LocalCIError(f"an artifact cannot be named {name!r}")
        return self.artifacts / name

    def _kept_artifacts(self, name: str | None) -> list[tuple[str, Path]]:
        """The artifact of a name, or without one every artifact an earlier job kept."""
        names = [name] if name else sorted(
            item.name for item in self.artifacts.iterdir() if item.name != STRUCTURED_TESTS) \
            if self.artifacts.exists() else []
        kept = [(artifact, self._artifact(artifact)) for artifact in names]
        for artifact, source in kept:
            if not source.is_dir():
                raise LocalCIError(f"no earlier job kept the artifact {artifact}")
        return kept

    @staticmethod
    def _artifact_base(pattern: str, workspace: Path) -> Path:
        """The path a pattern gives, without the `..` that would lead a copy out of the artifact."""
        return Path(os.path.normpath(workspace / pattern))

    def _artifact_files(self, patterns: list[str], workspace: Path) -> list[Path]:
        included: set[Path] = set()
        excluded: set[Path] = set()
        for pattern in patterns:
            negate = pattern.startswith("!")
            base = self._artifact_base(pattern[1:] if negate else pattern, workspace)
            matches = [Path(item) for item in glob.glob(str(base), recursive=True)]
            files: set[Path] = set()
            for match in matches:
                if match.is_dir():
                    files.update(path for path in match.rglob("*") if path.is_file())
                elif match.is_file():
                    files.add(match)
            (excluded if negate else included).update(files)
        return sorted(included - excluded)

    def _artifact_root(self, patterns: list[str], workspace: Path) -> Path:
        """Where upload-artifact roots an artifact: the common ancestor of the paths it was given.

        A directory given as a path is the root of its own contents; a file or a glob roots at the
        directory above it.
        """
        roots = []
        for pattern in patterns:
            if pattern.startswith("!"):
                continue
            base = self._artifact_base(pattern, workspace)
            literal = []
            for part in base.parts:
                if any(character in part for character in "*?["):
                    break
                literal.append(part)
            prefix = Path(*literal)
            roots.append(prefix if prefix.is_dir() and len(literal) == len(base.parts) else (
                prefix if any(character in str(base) for character in "*?[") else prefix.parent))
        return Path(os.path.commonpath([str(root) for root in roots])) if roots else workspace

    def _upload(self, inputs: dict, workspace: Path, log) -> dict:
        name = inputs.get("name") or "artifact"
        target = self._artifact(name)
        patterns = [line.strip() for line in inputs.get("path", "").splitlines() if line.strip()]
        files = self._artifact_files(patterns, workspace)
        if not files:
            behaviour = inputs.get("if-no-files-found", "warn")
            if behaviour == "error":
                raise LocalCIError(f"no files matched the artifact {name}")
            log.write(f"   no files matched the artifact {name}\n")
            return {}
        root = self._artifact_root(patterns, workspace)
        if target.exists():
            shutil.rmtree(target)
        for path in files:
            destination = target / path.relative_to(root)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)
        log.write(f"   kept {len(files)} file(s) as the artifact {name}\n")
        return {"artifact-id": name}

    def _download(self, inputs: dict, workspace: Path, log) -> dict:
        name = inputs.get("name")
        path = inputs.get("path")
        destination = (Path(path) if path and Path(path).is_absolute() else workspace / path) \
            if path else workspace
        for artifact, source in self._kept_artifacts(name):
            target = destination if name else destination / artifact
            shutil.copytree(source, target, dirs_exist_ok=True)
            log.write(f"   restored the artifact {artifact} into {target}\n")
        return {"download-path": str(destination)}
