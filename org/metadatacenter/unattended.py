"""What an unattended run, such as an overnight train and release, needs settled before it starts.

Nobody is at hand to repair a red head, push a stray commit or sign in again in the middle of
the night, and each of those stopped or nearly stopped the overnight 3.0.5 release. These checks
ask beforehand. They refuse only what the run cannot get past by itself: a red head, a
cross-repository contract that has not checked the current heads, local work the run would not
see or would trip over, a train configuration the train would refuse, such as a stale npm lock
baseline, and missing credentials. CI still running and a smoke
record that does not cover the current heads are reported but tolerated, because the run waits
for CI and runs its own smoke.
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from org.metadatacenter.util.InvocationContext import invocation_environment

# Repositories the overnight run changes besides the train sources: the CLI that drives it, the
# operations repository that records it, and the Docker build the train runs.
TOOLING_REPOSITORIES = ("cedar-cli", "cedar-development", "cedar-docker-build")


@dataclass(frozen=True)
class Finding:
    severity: str  # 'fail' refuses the run; 'note' is reported and tolerated
    message: str


def repositories(cedar_home) -> list[str]:
    """Every repository the run captures, releases or drives."""
    from org.metadatacenter.npm_release_support.definitions import PACKAGES
    build = Path(cedar_home) / "cedar-development" / "ops" / "build" / "build-train.json"
    try:
        sources = json.loads(build.read_text(encoding="utf-8")).get("repositories", [])
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read build-train configuration: {error}") from error
    return sorted({*sources, *TOOLING_REPOSITORIES, *(package.repository for package in PACKAGES.values())})


def _git(root, *arguments, runner=subprocess.run, environment=None):
    completed = runner(["git", "-C", str(root), *arguments], capture_output=True, text=True,
                       check=False, env=environment)
    return completed.returncode, (completed.stdout or "").strip()


def git_findings(cedar_home, names, *, runner=subprocess.run, environment=None) -> list[Finding]:
    """Local work the run would not see, or that would stop its pull.

    Untracked files are ordinary in a development tree and stop nothing. A checkout behind its
    remote is not a finding either, because the run pulls before it starts.
    """
    findings = []
    for name in names:
        root = Path(cedar_home) / name
        if not (root / ".git").exists():
            continue
        git = lambda *arguments: _git(root, *arguments, runner=runner, environment=environment)
        code, dirty = git("status", "--porcelain", "--untracked-files=no")
        if code:
            findings.append(Finding("fail", f"{name} is not a readable git repository"))
            continue
        if dirty:
            findings.append(Finding("fail", f"{name} has {len(dirty.splitlines())} uncommitted change(s)"))
        code, branch = git("rev-parse", "--abbrev-ref", "HEAD")
        if code == 0 and branch != "develop":
            findings.append(Finding("fail", f"{name} is on {branch}, not develop"))
        code, ahead = git("rev-list", "--count", "origin/develop..develop")
        if code == 0 and ahead.isdigit() and int(ahead):
            findings.append(Finding("fail", f"{name} has {ahead} unpushed commit(s) on develop"))
    return findings


def ci_findings(verdicts) -> list[Finding]:
    """A red head refuses the run; one still running or not yet run is waited for."""
    findings = []
    for verdict in verdicts:
        where = f"{verdict.repository} {verdict.workflow}".strip()
        link = f" ({verdict.url})" if verdict.url else ""
        if verdict.state in {"red", "error"}:
            findings.append(Finding("fail", f"{where}: {verdict.detail}{link}"))
        elif verdict.state in {"pending", "missing"}:
            findings.append(Finding("note", f"{where}: {verdict.detail}"))
    return findings


def contract_findings(verdicts) -> list[Finding]:
    """A contract that has not checked the current heads refuses the run; one still running is waited for.

    The train preflight refuses every contract that is not green, and nobody is at hand overnight
    to dispatch a fresh run, so a stale or missing run is settled beforehand.
    """
    findings = []
    for verdict in verdicts:
        where = f"{verdict.repository} {verdict.workflow}"
        link = f" ({verdict.url})" if verdict.url else ""
        if verdict.state == "pending":
            findings.append(Finding("note", f"{where}: {verdict.detail}"))
        elif verdict.dispatchable:
            findings.append(Finding("fail", f"{where}: {verdict.detail}; start a run with "
                                            "cedarcli check ci --dispatch-stale-contracts"))
        elif verdict.state != "green":
            findings.append(Finding("fail", f"{where}: {verdict.detail}{link}"))
    return findings


def _command_findings(command, description, *, runner, environment, expect=None) -> list[Finding]:
    try:
        result = runner(command, capture_output=True, text=True, check=False, env=environment)
    except OSError as error:
        return [Finding("fail", f"{description}: {error}")]
    output = (result.stdout or "").strip()
    if result.returncode or (expect is not None and output != expect):
        detail = ((result.stderr or "").strip() or output).splitlines()
        return [Finding("fail", f"{description} failed" + (f": {detail[-1]}" if detail else ""))]
    return []


def credential_findings(*, npm: bool, runner=subprocess.run, environment=None) -> list[Finding]:
    """The sign-ins the run uses: GitHub always, Nexus for publishing, npmjs for npm releases."""
    from org.metadatacenter.util.NexusCredentials import environment_with_nexus_credentials
    environment = dict(invocation_environment() if environment is None else environment)
    findings = _command_findings(["gh", "auth", "status", "--hostname", "github.com"],
                                 "GitHub CLI authentication", runner=runner, environment=environment)
    try:
        nexus = environment_with_nexus_credentials(environment)
    except (OSError, ValueError) as error:
        findings.append(Finding("fail", f"cannot load Nexus credentials: {error}"))
    else:
        if not (nexus.get("BMIR_NEXUS_USERNAME") and nexus.get("BMIR_NEXUS_PASSWORD")):
            findings.append(Finding("fail", "Nexus credentials are unavailable; set BMIR_NEXUS_USERNAME and "
                                            "BMIR_NEXUS_PASSWORD or configure bmir-nexus-releases in "
                                            "~/.m2/settings.xml"))
    if npm:
        from org.metadatacenter.npm_release_support.definitions import NPM_ACCOUNT, PUBLIC_REGISTRY
        findings += _command_findings(["npm", "whoami", f"--registry={PUBLIC_REGISTRY}"],
                                      f"npm sign-in to npmjs as {NPM_ACCOUNT}", runner=runner,
                                      environment=environment, expect=NPM_ACCOUNT)
    return findings


def smoke_findings(cedar_home) -> list[Finding]:
    """Whether a passing smoke run covers the current heads; the run makes its own if not."""
    from org.metadatacenter import smoke_gate
    try:
        heads, _dirty, problems = smoke_gate.develop_heads(cedar_home, smoke_gate.train_repositories(cedar_home))
        uncovered = problems or smoke_gate.findings_for(cedar_home, heads)
    except (smoke_gate.SmokeGateError, OSError, ValueError) as error:
        uncovered = [str(error)]
    if not uncovered:
        return []
    return [Finding("note", "no passing whole-stack smoke run covers the current heads; the run must make one")]


def configuration_findings(validate=None) -> list[Finding]:
    """What the train's own validator refuses in its committed configuration.

    The train binds reviewed advisory counts to each npm lock, so a lock that moved since its
    review stops the train until someone reviews it again. The validator reads the checkouts.
    """
    if validate is None:
        from org.metadatacenter.train_support.preflight import _local_configuration_preflight as validate
    try:
        validate()
    except ValueError as error:
        # Which locks moved is the finding; their digests are in the configuration and the locks.
        message = re.sub(r"; expected audit baseline [0-9a-f]{64}, found [0-9a-f]{64}", "", str(error))
        if "npm dependency graph changed" in message:
            message += ("\nReview and refresh stale baselines with cedarcli publish baselines --refresh, then "
                        "commit ops/build/frontend-train.json in cedar-development.")
        return [Finding("fail", message)]
    return []


def unattended_findings(cedar_home, *, npm: bool, survey=None, contracts=None, configuration=None,
                        runner=subprocess.run, environment=None) -> list[Finding]:
    if survey is None:
        from org.metadatacenter.train_support.survey import source_ci_survey as survey
    if contracts is None:
        from org.metadatacenter.train_support.contracts import contract_survey as contracts
    environment = dict(invocation_environment() if environment is None else environment)
    findings = git_findings(cedar_home, repositories(cedar_home), runner=runner, environment=environment)
    findings += credential_findings(npm=npm, runner=runner, environment=environment)
    findings += configuration_findings(configuration)
    findings += ci_findings(survey())
    findings += contract_findings(contracts())
    findings += smoke_findings(cedar_home)
    return findings
