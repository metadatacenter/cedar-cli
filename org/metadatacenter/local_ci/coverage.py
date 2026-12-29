"""Whether local CI can answer for a commit: the structural drift check.

A job is covered when the registry names it and every step in it is one local CI runs exactly as
GitHub would, or one the registry skips or substitutes with a reason. A step that publishes, an
action local CI does not implement, a secret it does not hold, an expression it cannot evaluate, a
service, or a job container the registry has not said may run here: each makes the job uncovered,
and with it the repository, so a gate waits for GitHub there instead of accepting a weaker answer.
A workflow change that adds any of these is caught the same way, at the commit that makes it.

A step whose condition reads only the leg's matrix and runner, and is false for the leg, never runs
on it, so nothing in that step decides the leg's coverage. The runner such a condition is read with
is the one GitHub gives the leg. Where the leg runs here on another system, a condition that reads
the system leaves the job uncovered, since the step would run in one place and not in the other.
"""
from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from org.metadatacenter.github_ci import push_before
from org.metadatacenter.local_ci import containers
from org.metadatacenter.local_ci.errors import LocalCIError
from org.metadatacenter.local_ci.expressions import (
    UnsupportedExpression, condition_expression, evaluate, expressions_in, interpolate,
    referenced_contexts, truthy, uses_status_function)
from org.metadatacenter.local_ci.registry import JobConfig, Registry, github_name
from org.metadatacenter.local_ci.workflows import (
    JobLeg, Workflow, changed_files, git, job_legs, load_document, step_key, triggered_by_push,
    workflows_at)
from org.metadatacenter.release_support.policy import REQUIRED_JAVA_MAJOR, REQUIRED_NODE_VERSION

SUPPORTED_ACTIONS = frozenset({
    "actions/checkout", "actions/setup-java", "actions/setup-node", "actions/setup-python",
    "actions/cache", "actions/cache/restore", "actions/cache/save",
    "actions/upload-artifact", "actions/download-artifact",
})
SECRETS = frozenset({"BMIR_NEXUS_USERNAME", "BMIR_NEXUS_PASSWORD"})
CONTEXTS = frozenset({"github", "env", "matrix", "steps", "needs", "inputs", "runner", "job",
                      "secrets"})
GITHUB_PROPERTIES = frozenset({
    "event_name", "ref", "ref_name", "ref_type", "sha", "repository", "repository_owner",
    "workspace", "server_url", "api_url", "base_ref", "head_ref", "job", "workflow",
    "event.after", "event.ref", "event.head_commit.id", "event.repository.full_name",
    "event.repository.name", "event.pull_request.base.sha", "event.before",
})
REQUIREMENTS = frozenset({"docker"})
SHELLS = frozenset({None, "bash", "sh"})
PUBLISHES = re.compile(
    r"\bdeploy\b(?=[^\n]*(?:-DskipTests|--settings|mvnw?))|(?:mvnw?|\./mvnw)[^\n]*\bdeploy\b"
    r"|\bnpm\s+publish\b|\bdocker\s+push\b|\bgh\s+(?:release|issue)\b"
    r"|\bgh\s+api\b[^\n]*(?:-X|--method)\s*(?:POST|PUT|PATCH|DELETE)\b|\bgit\s+push\b")
# What a job that only publishes never does: install dependencies, build, or run a test.
VERIFIES = re.compile(
    r"\bnpm\s+(?:ci|i|install|t|test|run|run-script|x|exec)\b|\bnpx\b|\bpytest\b|\bnode\s+--test\b"
    r"|\bmvnw?\b(?![^\n]*\bdeploy\b)")
SYSTEM_PACKAGES = re.compile(r"(?:^|[\s;&|(])(?:sudo|apt-get|apt|dpkg)(?=\s)")
REUSABLE = re.compile(r"^metadatacenter/(?P<repository>[A-Za-z0-9_.-]+)/(?P<path>\.github/workflows/"
                      r"[A-Za-z0-9_.-]+\.ya?ml)@(?P<ref>[A-Za-z0-9_./-]+)$")


@dataclass
class LegCoverage:
    leg: JobLeg
    config: JobConfig | None
    problems: list[str] = field(default_factory=list)
    called: list["LegCoverage"] = field(default_factory=list)
    called_workflow: tuple | None = None
    before: str | None = None
    required_secrets: set[str] = field(default_factory=set)

    @property
    def covered(self) -> bool:
        return not self.problems and all(child.covered for child in self.called)

    def reasons(self) -> list[str]:
        own = [f"{self.leg.leg}: {problem}" for problem in self.problems]
        return own + [reason for child in self.called for reason in child.reasons()]


@dataclass
class RepositoryCoverage:
    repository: str
    revision: str
    legs: list[LegCoverage]
    problems: list[str] = field(default_factory=list)
    before: str | None = None

    @property
    def runs_ci(self) -> bool:
        return bool(self.legs)

    @property
    def covered(self) -> bool:
        return self.runs_ci and not self.problems and all(leg.covered for leg in self.legs)

    def reasons(self) -> list[str]:
        return self.problems + [reason for leg in self.legs for reason in leg.reasons()]


def python_interpreter(version: str) -> str | None:
    """A local Python whose version is the one a workflow asks setup-python for.

    Homebrew's interpreters come first, then those uv manages, which `uv python install` adds.
    """
    version = str(version).strip()
    for candidate in (f"python{version}", f"/opt/homebrew/opt/python@{version}/bin/python{version}",
                      f"/usr/local/opt/python@{version}/bin/python{version}"):
        found = shutil.which(candidate) if "/" not in candidate else (
            candidate if Path(candidate).is_file() else None)
        if found:
            return found
    if re.fullmatch(r"3\.\d+", version):
        for root in (Path.home() / ".local" / "share" / "uv" / "python",):
            builds = sorted(root.glob(f"cpython-{version}.*-macos-*/bin/python{version}"))
            if builds:
                return str(builds[-1])
    return None


def _with_matrix(value, leg: JobLeg):
    """A value with the leg's matrix substituted, or None when it reads anything else."""
    try:
        if any(reference.partition(".")[0] != "matrix"
               for expression in expressions_in(value) for reference in referenced_contexts(expression)):
            return None
        return interpolate(value, {"matrix": dict(leg.matrix)})
    except UnsupportedExpression:
        return None


def github_runner(label: str | None) -> dict | None:
    """The system behind one of GitHub's runner labels, or None for a label that is not one."""
    system = {"ubuntu": "Linux", "macos": "macOS", "windows": "Windows"}.get(
        (label or "").split("-", 1)[0])
    if system is None:
        return None
    arm = label.endswith("-arm") if system != "macOS" else not re.search(r"-(?:13|large|intel)\b", label)
    return {"os": system, "arch": "ARM64" if arm else "X64"}


def local_runner(linux: bool) -> dict:
    """The system a leg runs on here: an arm64 Linux container, or this Mac."""
    return {"os": "Linux" if linux else "macOS", "arch": "ARM64"}


def never_runs(step: dict, leg: JobLeg, runner: dict | None) -> bool:
    """Whether the step's condition, read with the leg's matrix and GitHub's runner alone, is false."""
    text = step.get("if")
    if text is None or isinstance(text, bool):
        return text is False
    try:
        expression = condition_expression(text)
        references = referenced_contexts(expression)
        if not references or uses_status_function(expression):
            return False
        known = {f"runner.{name}" for name in runner or ()}
        if any(reference.partition(".")[0] != "matrix" and reference not in known
               for reference in references):
            return False
        return not truthy(evaluate(expression, {"matrix": dict(leg.matrix), "runner": runner}))
    except UnsupportedExpression:
        return False


def runs_in_linux(leg: JobLeg, config: JobConfig | None) -> bool:
    """Whether local CI runs the leg in a Linux container: its own, or the runner image."""
    if config is None or not config.linux:
        return False
    if containers.job_container(leg.definition):
        return True
    return containers.runner_release(containers.runs_on(leg.definition, leg.matrix)) is not None


def _reference_problems(expression: str, label: str, coverage: LegCoverage) -> list[str]:
    """What one expression reads that local CI does not hold, or cannot tell whether it holds."""
    problems = []
    for reference in sorted(referenced_contexts(expression, full=True)):
        context, _, member = reference.partition(".")
        if context not in CONTEXTS:
            problems.append(f"{label} reads the context {context!r}, which local CI does not have")
        elif context in ("secrets", "github", "runner") and member in ("", "*"):
            problems.append(f"{label} reads {'a computed property of' if member else 'the whole of'} the "
                            f"context {context!r}, of which local CI holds only a part")
        elif context == "secrets" and member not in SECRETS:
            problems.append(f"{label} reads the secret {member}, which local CI does not hold")
        elif context == "secrets":
            coverage.required_secrets.add(member)
        elif context == "runner":
            leg = coverage.leg
            hosted = github_runner(containers.runs_on(leg.definition, leg.matrix))
            here = local_runner(runs_in_linux(leg, coverage.config))
            if member not in ("temp", "tool_cache") and (
                    member not in here or not hosted or hosted[member] != here[member]):
                problems.append(f"{label} reads runner.{member}, which local CI cannot match")
        elif context == "job" and member != "status":
            problems.append(f"{label} reads job.{member}, which local CI does not provide")
        elif context == "github" and member == "event.before" and coverage.before is None:
            problems.append(f"not covered locally: {label} needs the push base (github.event.before)")
        elif context == "github" and member not in GITHUB_PROPERTIES:
            problems.append(f"{label} reads github.{member}, which local CI does not provide")
    return problems


def _expression_problems(value, label: str, coverage: LegCoverage) -> list[str]:
    problems = []
    try:
        for expression in expressions_in(value):
            if uses_status_function(expression):
                raise UnsupportedExpression("a status function is only meaningful in a condition")
            problems.extend(_reference_problems(expression, label, coverage))
    except UnsupportedExpression as error:
        problems.append(f"{label} has an expression local CI cannot read ({error})")
    return problems


def _condition_problems(value, label: str, coverage: LegCoverage) -> list[str]:
    if value is None or isinstance(value, bool):
        return []
    try:
        return _reference_problems(condition_expression(value), label, coverage)
    except UnsupportedExpression as error:
        return [f"{label} has a condition local CI cannot read ({error})"]


def _action(uses: str) -> str:
    return uses.split("@", 1)[0].strip()


def step_problems(step: dict, key: str, coverage: LegCoverage, *,
                  linux: bool = False, default_shell: str | None = None) -> list[str]:
    config, leg = coverage.config, coverage.leg
    if key in config.skip:
        return []
    label = f"step {key!r}"
    problems = []
    step = config.local_step(key, step)
    action = _action(str(step.get("uses", "")))
    # Local CI has nothing to restore or save, so it never reads what a cache action is given. The
    # keys there are the one place the workflows call hashFiles().
    unread = {"if", "with"} if action.startswith("actions/cache") else {"if"}
    problems.extend(_expression_problems({k: v for k, v in step.items() if k not in unread}, label, coverage))
    if "uses" in step:
        if action.startswith("./") or action not in SUPPORTED_ACTIONS:
            problems.append(f"{label} uses {step['uses']}, which local CI does not implement")
        inputs = step.get("with") or {}
        if action == "actions/setup-java":
            version = str(inputs.get("java-version", "")).strip()
            if version != str(REQUIRED_JAVA_MAJOR):
                problems.append(f"{label} asks for Java {version or '(unspecified)'}; "
                                f"local CI has Java {REQUIRED_JAVA_MAJOR}")
        if action == "actions/setup-node":
            version = str(inputs.get("node-version", "")).strip()
            if "${{" in version and leg is not None:
                version = str(_with_matrix(version, leg) or version).strip()
            if not version:
                if not inputs.get("node-version-file"):
                    problems.append(f"{label} names no Node version")
            elif "${{" not in version and f"v{version.removeprefix('v')}" != REQUIRED_NODE_VERSION:
                problems.append(f"{label} asks for Node {version}; "
                                f"local CI has Node {REQUIRED_NODE_VERSION.removeprefix('v')}")
        if action == "actions/setup-python":
            version = str(inputs.get("python-version", "")).strip()
            if "${{" in version and leg is not None:
                resolved = _with_matrix(version, leg)
                version = str(resolved).strip() if resolved is not None else version
            if "${{" in version:
                pass
            elif linux:
                if version not in containers.PYTHONS:
                    problems.append(f"{label} asks for Python {version or '(unspecified)'}, which the "
                                    f"runner image does not carry")
            elif not python_interpreter(version):
                problems.append(f"{label} asks for Python {version or '(unspecified)'}, which this "
                                f"machine does not have; uv python install {version} adds it")
        if action == "actions/checkout":
            repository = str(inputs.get("repository", "")).strip()
            if repository and "${{" not in repository and not repository.startswith("metadatacenter/"):
                problems.append(f"{label} checks out {repository}, outside metadatacenter")
            if inputs.get("submodules"):
                problems.append(f"{label} checks out submodules, which local CI does not")
    elif "run" in step:
        script = str(step["run"])
        # The event file is only a projection. A shell reading arbitrary fields cannot
        # be checked like an expression. Runner variables must agree just as expressions do.
        if re.search(r"\bGITHUB_EVENT_PATH\b", script):
            problems.append(f"{label} reads the incomplete push event file")
        for member in ("os", "arch"):
            if re.search(rf"\bRUNNER_{member.upper()}\b", script):
                problems.extend(_reference_problems(f"runner.{member}", label, coverage))
        shell = step.get("shell") or default_shell
        if shell not in SHELLS:
            problems.append(f"{label} runs under the shell {shell!r}, which local CI does not")
        if PUBLISHES.search(script):
            problems.append(f"{label} publishes or writes to GitHub; skip it in the registry")
        if SYSTEM_PACKAGES.search(script) and not linux:
            problems.append(f"{label} installs system packages with sudo, apt or dpkg; "
                            "skip or substitute it in the registry")
    else:
        problems.append(f"{label} neither runs a command nor uses an action")
    return problems


def leg_coverage(cedar_home: Path, repository: str, leg: JobLeg, config: JobConfig | None,
                 *, depth: int = 0, before: str | None = None) -> LegCoverage:
    coverage = LegCoverage(leg, config, before=before)
    if config is None:
        coverage.problems.append(f"the local CI registry names no job {leg.key} for {repository}")
        return coverage
    if config.uncovered:
        coverage.problems.append(f"not covered locally: {config.uncovered}")
        return coverage
    if config.omit:
        if not _publication_job(leg.definition):
            coverage.problems.append("the registry omits a job that does more than publish")
        return coverage
    reason = config.leg_uncovered(leg.matrix)
    if reason:
        coverage.problems.append(f"not covered locally: {reason}")
        return coverage
    definition = leg.definition
    for requirement in config.requires:
        if requirement not in REQUIREMENTS:
            coverage.problems.append(f"the registry requires {requirement!r}, which local CI cannot provide")
    coverage.problems.extend(linux_problems(leg, config, coverage))
    linux = runs_in_linux(leg, config)
    if definition.get("services"):
        coverage.problems.append("the job needs service containers, which local CI does not provide yet")
    try:
        if expressions_in(leg.matrix):
            coverage.problems.append("a matrix with computed values requires GitHub")
        if depth:
            triggers = leg.workflow.document.get("on")
            call = (triggers.get("workflow_call") or {}) if isinstance(triggers, dict) else {}
            if expressions_in(call.get("inputs")):
                coverage.problems.append("computed defaults in reusable workflow inputs require GitHub")
    except UnsupportedExpression as error:
        coverage.problems.append(f"cannot read the job's inputs ({error})")
    for name in ("env", "defaults"):
        coverage.problems.extend(_expression_problems(
            leg.workflow.document.get(name), f"the workflow's {name}", coverage))
    if definition.get("continue-on-error", False) is not False:
        coverage.problems.append("job-level continue-on-error requires GitHub")
    coverage.problems.extend(_condition_problems(definition.get("if"), "the job condition", coverage))
    for name in ("env", "outputs", "defaults", "timeout-minutes", "continue-on-error"):
        if name in definition:
            coverage.problems.extend(_expression_problems(definition[name], f"the job's {name}", coverage))
    if "uses" in definition:
        coverage.problems.extend(_expression_problems(definition.get("with") or {}, "the call's inputs", coverage))
        if definition.get("secrets"):
            coverage.problems.append("passing secrets to a reusable workflow requires GitHub")
        match = REUSABLE.match(str(definition["uses"]).strip())
        if not match:
            coverage.problems.append(f"the job calls {definition['uses']}, which local CI cannot resolve")
            return coverage
        if depth > 2:
            coverage.problems.append("reusable workflows nest too deeply")
            return coverage
        called_repository = Path(cedar_home) / match.group("repository")
        if not (called_repository / ".git").exists():
            coverage.problems.append(f"the called workflow's repository {match.group('repository')} "
                                     "is not checked out")
            return coverage
        revision = resolve_ref(called_repository, match.group("ref"))
        try:
            text = git(called_repository, "show", f"{revision}:{match.group('path')}")
        except LocalCIError as error:
            coverage.problems.append(str(error))
            return coverage
        called = Workflow(match.group("path"), load_document(text, str(definition["uses"])))
        coverage.called_workflow = (match.group("repository"), revision, called)
        for child in job_legs(called):
            coverage.called.append(leg_coverage(
                cedar_home, repository, child, config.for_called(child.job_id), depth=depth + 1, before=before))
        return coverage
    steps = definition.get("steps")
    if not isinstance(steps, list) or not steps:
        coverage.problems.append("the job has no steps")
        return coverage
    keys = [step_key(step, index) if isinstance(step, dict) else f"#{index + 1}"
            for index, step in enumerate(steps)]
    for name in list(config.skip) + list(config.substitute):
        if name not in keys:
            coverage.problems.append(f"the registry names a step {name!r} the job no longer has")
    hosted = github_runner(containers.runs_on(definition, leg.matrix))
    default_shell = run_defaults(leg).get("shell")
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            coverage.problems.append(f"step {index + 1} is not a mapping")
            continue
        if keys[index] in config.skip:
            continue
        label = f"step {keys[index]!r}"
        coverage.problems.extend(_condition_problems(step.get("if"), label, coverage))
        if never_runs(step, leg, hosted):
            # The runner evaluates env before the condition, even for a skipped step.
            local = config.local_step(keys[index], step)
            coverage.problems.extend(_expression_problems(local.get("env"), label, coverage))
            continue
        coverage.problems.extend(step_problems(step, keys[index], coverage, linux=linux,
                                               default_shell=default_shell))
    if depth and coverage.required_secrets:
        coverage.problems.append("secret access from a reusable workflow requires GitHub")
    return coverage


def run_defaults(leg: JobLeg) -> dict:
    """The `defaults.run` a leg's steps start from: the workflow's, under the job's own."""
    return {**((leg.workflow.document.get("defaults") or {}).get("run") or {}),
            **((leg.definition.get("defaults") or {}).get("run") or {})}


def linux_problems(leg: JobLeg, config: JobConfig, coverage: LegCoverage) -> list[str]:
    """What keeps local CI from running a leg where the workflow and the registry ask."""
    definition = leg.definition
    own = containers.job_container(definition)
    if own is not None:
        if not config.linux:
            return ["the job runs in a container; the registry's linux entry must say why an arm64 "
                    "container here answers for GitHub's runner"]
        problems = []
        unknown = sorted(set(own) - containers.JOB_CONTAINER_KEYS)
        if unknown:
            problems.append(f"the job container sets {', '.join(unknown)}, which local CI does not")
        if not own.get("image"):
            problems.append("the job container names no image")
        problems.extend(_expression_problems(own, "the job container", coverage))
        return problems
    if "uses" in definition:
        return []  # The jobs of the called workflow name the runners.
    label = containers.runs_on(definition, leg.matrix)
    if label is None:
        return ["the runner label reads more than the matrix, so local CI cannot tell where it runs"]
    hosted = github_runner(label)
    if hosted is None or hosted["os"] == "Windows":
        return [f"the job runs on {label}, for which local CI has no runner"]
    if config.linux and hosted["os"] == "Linux" and containers.runner_release(label) is None:
        return [f"local CI has no runner image for {label}"]
    return []


def _publication_job(definition: dict) -> bool:
    """A job is omitted only when it verifies nothing: it publishes, and it neither builds nor tests.

    The commands around the publish itself, which decide the version and write the registry's
    credentials, are part of publishing.
    """
    commands = [str(step.get("run")) for step in definition.get("steps") or []
                if isinstance(step, dict) and step.get("run")]
    return any(PUBLISHES.search(command) for command in commands) and not any(
        VERIFIES.search(command) for command in commands)


def resolve_ref(repository: Path, ref: str) -> str:
    """The commit a ref names in a local checkout: a full SHA as itself, a branch at origin."""
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        git(repository, "cat-file", "-e", f"{ref}^{{commit}}")
        return ref
    for candidate in (f"refs/remotes/origin/{ref}", f"refs/tags/{ref}", ref):
        result = git(repository, "rev-parse", "--verify", "-q", f"{candidate}^{{commit}}", check=False)
        if result.strip():
            return result.strip()
    raise LocalCIError(f"{repository.name} has no ref {ref!r}; fetch it first")


def repository_coverage(cedar_home, repository: str, revision: str, registry: Registry,
                        *, branch: str = "develop", before: str | None = None,
                        environment=None) -> RepositoryCoverage:
    """What a push of `revision` to `branch` runs in `repository`, and whether local CI covers it."""
    root = Path(cedar_home) / repository
    coverage = RepositoryCoverage(repository, revision, [])
    if not (root / ".git").exists():
        coverage.problems.append(f"{repository} is not checked out under {cedar_home}")
        return coverage
    try:
        workflows = workflows_at(root, revision)
        if before is None:
            before = push_before(github_name(repository), revision, branch, environment)
        if before is not None and before != "0" * 40:
            if (not isinstance(before, str) or not re.fullmatch("[0-9a-f]{40}", before) or before == revision
                    or not git(root, "rev-parse", "--verify", "-q", f"{before}^{{commit}}", check=False)):
                before = None
        coverage.before = before
        changed = changed_files(root, revision, before)
    except LocalCIError as error:
        coverage.problems.append(str(error))
        return coverage
    for workflow in workflows:
        try:
            if not triggered_by_push(workflow.document, branch, changed):
                continue
            legs = job_legs(workflow)
        except LocalCIError as error:
            coverage.problems.append(f"{workflow.file}: {error}")
            continue
        for leg in legs:
            try:
                config = registry.job(repository, leg.key)
            except LocalCIError as error:
                coverage.problems.append(str(error))
                continue
            coverage.legs.append(leg_coverage(cedar_home, repository, leg, config, before=before))
    if coverage.legs and registry.entry(repository) is None:
        coverage.problems.insert(0, f"the local CI registry has no entry for {repository}")
    return coverage
