"""Cross-repository contract workflows, and whether their newest run still covers their consumers.

A contract workflow lives in one repository and checks out others at a moving branch, so a run
answers only for the consumer heads it checked out. A push to a consumer does not run the contract,
and nothing then reports on it until the contract repository itself changes, which can be the
release's own push. Release 2.9.30 stopped exactly there: the term picker's new bundle check had
never met the design tokens' consumer contract, whose last run predated it.
"""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import base64
import binascii
import json
import re
import subprocess

from org.metadatacenter.github_ci import DEVELOP_EVENTS, GREEN_CONCLUSIONS, run_url
from org.metadatacenter.util.InvocationContext import invocation_environment

# Each workflow that checks out other repositories and judges them against this one.
CONTRACT_WORKFLOWS = (
    ("cedar-design-tokens", "consumers.yml"),
    ("cedar-design-tokens", "token-readers.yml"),
    ("cedar-project", "error-prone.yml"),
    # The terminology server's tests open the fresh-stack terminology fixture kept in
    # cedar-development, read-only, as the Docker stack serves it. A fixture rebuilt after the
    # server's last run reached a train's Docker verification unchecked in release 3.0.7.
    ("cedar-terminology-server", "ci.yml"),
)

# A scheduled run checks out the consumers as a pushed one does.
CONTRACT_EVENTS = DEVELOP_EVENTS | {"schedule"}


@dataclass(frozen=True)
class ContractVerdict:
    repository: str
    workflow: str
    state: str
    detail: str
    url: str = ""

    STATES = ("green", "stale", "red", "pending", "missing", "error")

    @property
    def blocks_a_train(self) -> bool:
        return self.state != "green"

    @property
    def dispatchable(self) -> bool:
        """A contract a fresh run can settle: one no run covers yet."""
        return self.state in {"stale", "missing"}

    @property
    def dispatch_command(self) -> list[str]:
        return ["gh", "workflow", "run", self.workflow,
                "--repo", f"metadatacenter/{self.repository}", "--ref", "develop"]


def contract_consumers(text: str) -> list[tuple[str, str]]:
    """The repositories and branches a contract workflow checks out, in the order it names them.

    The design tokens' workflows name their consumers three ways: as a job matrix of `repo:`
    entries, as a shell loop over repository names, and as one clone of an explicit branch.
    Matrix and loop entries check out `develop`. The Error Prone workflow names each consumer as
    an `actions/checkout` step whose `repository:` is followed by an explicit `ref:`.
    """
    consumers: list[tuple[str, str]] = []

    def add(repository: str, branch: str) -> None:
        if (repository, branch) not in consumers:
            consumers.append((repository, branch))

    for repository in re.findall(r"^\s*-\s*repo:\s*([\w.-]+)\s*$", text, re.MULTILINE):
        add(repository, "develop")
    loop = re.search(r"for repo in ([^;]+);\s*do", text)
    if loop:
        for repository in re.findall(r"[\w.-]+", loop.group(1)):
            add(repository, "develop")
    for branch, repository in re.findall(
            r"git clone[^\n]*--branch (\S+) https://github\.com/metadatacenter/([\w.-]+?)(?:\.git)?\s",
            text):
        add(repository, branch)
    for repository, branch in re.findall(
            r"^\s*repository:\s*metadatacenter/([\w.-]+)\s*\n\s*ref:\s*([\w./-]+)\s*$",
            text, re.MULTILINE):
        add(repository, branch)
    return consumers


def contract_consumer_paths(text: str) -> dict[str, tuple[str, ...]]:
    """The paths a contract reads from each consumer it checks out sparsely.

    A consumer checked out whole is absent: every change to it can alter the contract's answer. One
    checked out with `sparse-checkout:` is judged by changes to those paths only, so that a push to
    cedar-development elsewhere than the fixture the terminology server reads leaves its run current.
    """
    paths: dict[str, tuple[str, ...]] = {}
    step = re.compile(
        r"^(\s*)repository:\s*metadatacenter/([\w.-]+)\s*\n"
        r"((?:\1[\w-]+:.*\n(?:\1\s+.*\n)*)*)", re.MULTILINE)
    for match in step.finditer(text if text.endswith("\n") else text + "\n"):
        indent, repository, rest = match.groups()
        sparse = re.search(rf"^{re.escape(indent)}sparse-checkout:[ \t]*(.*)\n((?:{re.escape(indent)}\s+.*\n)*)",
                           rest, re.MULTILINE)
        if not sparse:
            continue
        inline, block = sparse.groups()
        value = block if inline.strip() in {"|", ">", "|-", ">-"} else inline
        entries = tuple(entry.strip("/") for entry in value.split() if entry.strip("/"))
        if entries:
            paths[repository] = entries
    return paths


def _gh_json(route: str, runner, environment) -> dict:
    try:
        result = runner(["gh", "api", route], text=True, capture_output=True, check=False,
                        env=environment)
    except OSError as error:
        raise ValueError(f"cannot read {route}: {error}") from error
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise ValueError(f"cannot read {route}: {detail[-1] if detail else f'exit {result.returncode}'}")
    try:
        value = json.loads(result.stdout or "")
    except json.JSONDecodeError as error:
        raise ValueError(f"{route} answered malformed JSON") from error
    if not isinstance(value, dict):
        raise ValueError(f"{route} answered {type(value).__name__}, not an object")
    return value


_NON_CONTRACT_FILES = frozenset({
    "CHANGELOG.md", "README.md", "license.txt", "AGENTS.md", "CLAUDE.md", "GEMINI.md",
})
_VERSION_ONLY_BASENAMES = frozenset({
    "package.json", "package-lock.json", "package-dist.json", "pom.xml",
})
_TOKENS_PACKAGE = "@org.metadatacenter/cedar-design-tokens"
_MANIFEST_DIFF_LINE_RE = re.compile(
    r'^[+-]\s*"(?:version|cedar-model-typescript-library|cedar-embeddable-[a-z-]+|resolved|integrity|dev|license)"\s*:'
)
_LOCK_PACKAGE_NAME_DIFF_RE = re.compile(
    r'^[+-]\s*"name"\s*:\s*"(?:@org\.metadatacenter/)?cedar-(?:model-typescript-library|embeddable-[a-z-]+)"\s*,?\s*$'
)
# The line a release moves in every POM. Any other version, a dependency's or a plugin's, can change
# what a Java contract compiles.
_SNAPSHOT_VERSION_DIFF_LINE_RE = re.compile(r"^[+-]\s*<version>\d+\.\d+\.\d+-SNAPSHOT</version>\s*$")
_CEE_LOAD_TRACE_PATH = (
    "src/app/modules/shared/components/cedar-embeddable-metadata-editor/"
    "cedar-embeddable-metadata-editor.component.ts"
)
_INNER_VERSION_DIFF_LINE_RE = re.compile(
    r"^[+-]\s*private static INNER_VERSION = '[^']*';\s*$"
)


def _is_non_contract_file_change(file_entry: dict) -> bool:
    """Whether one changed file from GitHub's commit API cannot alter design-token consumption."""
    path = str(file_entry.get("filename") or "")
    if not path:
        return False
    name = path.rsplit("/", 1)[-1]
    if name in _NON_CONTRACT_FILES or path.startswith("docs/") or path.endswith(".md"):
        return True
    if path == _CEE_LOAD_TRACE_PATH:
        patch = file_entry.get("patch")
        if not isinstance(patch, str) or not patch:
            return False
        changed_lines = [
            line for line in patch.splitlines()
            if (line.startswith("+") or line.startswith("-"))
            and not line.startswith("+++") and not line.startswith("---")
        ]
        return bool(changed_lines) and all(_INNER_VERSION_DIFF_LINE_RE.match(line) for line in changed_lines)
    if name in _VERSION_ONLY_BASENAMES:
        patch = file_entry.get("patch")
        if not isinstance(patch, str) or not patch:
            # Lockfiles often omit diffs when large; only skip if explicitly verifiable as token-free.
            return False
        if _TOKENS_PACKAGE in patch:
            return False
        changed_lines = [
            line for line in patch.splitlines()
            if (line.startswith("+") or line.startswith("-"))
            and not line.startswith("+++") and not line.startswith("---")
        ]
        if not changed_lines:
            return True
        if name == "pom.xml":
            return all(_SNAPSHOT_VERSION_DIFF_LINE_RE.match(line) for line in changed_lines)
        return all(
            _MANIFEST_DIFF_LINE_RE.match(line)
            or (name in ("package-lock.json", "package-dist.json") and _LOCK_PACKAGE_NAME_DIFF_RE.match(line))
            for line in changed_lines
        )
    return False


def _gh_list(route: str, runner, environment) -> list:
    try:
        result = runner(["gh", "api", route], text=True, capture_output=True, check=False,
                        env=environment)
    except OSError as error:
        raise ValueError(f"cannot read {route}: {error}") from error
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise ValueError(f"cannot read {route}: {detail[-1] if detail else f'exit {result.returncode}'}")
    try:
        value = json.loads(result.stdout or "")
    except json.JSONDecodeError as error:
        raise ValueError(f"{route} answered malformed JSON") from error
    if not isinstance(value, list):
        raise ValueError(f"{route} answered {type(value).__name__}, not a list")
    return value


def _push_affects_contract(consumer: str, branch: str, since: str, runner, environment,
                           paths: tuple[str, ...] = ()) -> bool:
    """Conservatively check whether consumer commits since `since` could affect token contracts.

    Returns True whenever diffs are missing, truncated, unreadable, or touch code/styles/tokens.
    With `paths`, only the commits that change one of them are asked about.
    """
    try:
        commits = []
        for path in paths or ("",):
            scope = f"&path={path}" if path else ""
            result = runner(
                ["gh", "api",
                 f"repos/metadatacenter/{consumer}/commits?sha={branch}&since={since}{scope}&per_page=20"],
                text=True, capture_output=True, check=False, env=environment,
            )
            if getattr(result, "returncode", 1):
                return True
            listed = json.loads(getattr(result, "stdout", "") or "[]")
            if not isinstance(listed, list) or len(listed) >= 20:
                return True
            commits += listed
        if not commits:
            # A commit dated before the run but pushed after it falls outside `since`.
            return True
        for entry in commits:
            sha = entry.get("sha") if isinstance(entry, dict) else None
            if not sha:
                return True
            detail = _gh_json(f"repos/metadatacenter/{consumer}/commits/{sha}", runner, environment)
            files = detail.get("files")
            if not isinstance(files, list) or not files:
                return True
            if not all(isinstance(f, dict) and _is_non_contract_file_change(f) for f in files):
                return True
        return False
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return True


def _pushed_at(repository: str, branch: str, runner, environment,
               paths: tuple[str, ...] = ()) -> tuple[str, str]:
    """The branch head, and the time it was pushed, as the creation of its first push run.

    A commit's own date can precede its push by days. Its push runs are created when it arrives,
    so the earliest of them dates the push; a repository with no workflow falls back to the commit.
    With `paths`, the commit is the newest on the branch that changed one of them.
    """
    if paths:
        newest = []
        for path in paths:
            newest += _gh_list(f"repos/metadatacenter/{repository}/commits?sha={branch}&path={path}&per_page=1",
                               runner, environment)[:1]
        if not newest:
            raise ValueError(f"{repository} {branch} has no commit that changed {', '.join(paths)}")
        commit = max(newest, key=lambda entry: entry.get("commit", {}).get("committer", {}).get("date", ""))
    else:
        commit = _gh_json(f"repos/metadatacenter/{repository}/commits/{branch}", runner, environment)
    revision = commit.get("sha", "")
    committed = commit.get("commit", {}).get("committer", {}).get("date", "")
    runs = _gh_json(f"repos/metadatacenter/{repository}/actions/runs?head_sha={revision}&per_page=50",
                    runner, environment).get("workflow_runs", [])
    created = [run["created_at"] for run in runs
               if isinstance(run, dict) and run.get("event") == "push" and run.get("created_at")]
    return revision, min(created) if created else committed


def contract_verdict(repository: str, workflow: str, *, runner=None, environment=None) -> ContractVerdict:
    """Whether the newest run of one contract at its develop head is green and covers its consumers."""
    runner = runner or subprocess.run
    environment = invocation_environment() if environment is None else environment
    try:
        head = _gh_json(f"repos/metadatacenter/{repository}/commits/develop", runner,
                        environment).get("sha", "")
        content = _gh_json(
            f"repos/metadatacenter/{repository}/contents/.github/workflows/{workflow}?ref={head}",
            runner, environment).get("content", "")
        text = base64.b64decode(content).decode("utf-8")
        consumers = contract_consumers(text)
        scoped = contract_consumer_paths(text)
        runs = _gh_json(
            f"repos/metadatacenter/{repository}/actions/workflows/{workflow}/runs"
            "?branch=develop&per_page=20", runner, environment).get("workflow_runs", [])
        at_head = [run for run in runs
                   if isinstance(run, dict) and run.get("head_sha") == head
                   and run.get("event") in CONTRACT_EVENTS
                   and not (run.get("status") == "completed" and run.get("conclusion") == "cancelled")]
        if not at_head:
            return ContractVerdict(repository, workflow, "missing",
                                   f"{workflow} has no run at develop {head[:8]}")
        latest = max(at_head, key=lambda run: run.get("created_at") or "")
        url = run_url(latest)
        if latest.get("status") != "completed":
            return ContractVerdict(repository, workflow, "pending",
                                   f"{workflow} is {latest.get('status') or 'pending'}", url)
        started = latest.get("created_at") or ""
        conclusion = latest.get("conclusion")
        later = []
        # The Error Prone contract checks out twenty-two repositories; reading their push times
        # one at a time takes most of half a minute.
        with ThreadPoolExecutor(max_workers=8) as pool:
            pushes = list(pool.map(
                lambda consumer: _pushed_at(*consumer, runner, environment,
                                            scoped.get(consumer[0], ())),
                consumers))
        for (consumer, branch), (revision, pushed) in zip(consumers, pushes):
            if pushed > started:
                if conclusion in GREEN_CONCLUSIONS and not _push_affects_contract(
                    consumer, branch, started, runner, environment, scoped.get(consumer, ())
                ):
                    continue
                later.append(f"{consumer} {revision[:8]}")
    except (ValueError, KeyError, TypeError, binascii.Error, UnicodeDecodeError) as error:
        return ContractVerdict(repository, workflow, "error", f"{workflow}: {error}")
    if conclusion not in GREEN_CONCLUSIONS:
        # A failure that predates a consumer's push may be what that push fixed, so only a fresh
        # run can say; a failure that saw every consumer head is the contract's answer.
        if later:
            return ContractVerdict(repository, workflow, "stale",
                                   f"{workflow} concluded {conclusion} at {started}, before pushes to "
                                   + ", ".join(later), url)
        return ContractVerdict(repository, workflow, "red", f"{workflow} concluded {conclusion}", url)
    if later:
        return ContractVerdict(repository, workflow, "stale",
                               f"{workflow} last ran {started}, before pushes to " + ", ".join(later),
                               url)
    return ContractVerdict(repository, workflow, "green",
                           f"{workflow} covers all {len(consumers)} consumers", url)


def contract_survey(*, runner=None, environment=None) -> list[ContractVerdict]:
    return [contract_verdict(repository, workflow, runner=runner, environment=environment)
            for repository, workflow in CONTRACT_WORKFLOWS]


def dispatch_contracts(verdicts: list[ContractVerdict], *, runner=None, environment=None) -> list[str]:
    """Start a run of every contract no run yet covers; return a line for each."""
    runner = runner or subprocess.run
    environment = invocation_environment() if environment is None else environment
    lines = []
    for verdict in verdicts:
        if not verdict.dispatchable:
            continue
        result = runner(verdict.dispatch_command, text=True, capture_output=True, check=False,
                        env=environment)
        outcome = "dispatched" if result.returncode == 0 else (
            "not dispatched: " + ((result.stderr or result.stdout or "").strip().splitlines() or
                                  [f"exit {result.returncode}"])[-1])
        lines.append(f"{verdict.repository} {verdict.workflow}: {outcome}")
    return lines
