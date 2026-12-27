"""What the release and train gates ask local CI and GitHub about a commit."""
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from org.metadatacenter.local_ci import coverage, evidence, gates, run
from org.metadatacenter.local_ci.errors import LocalCIError
from org.metadatacenter.local_ci.registry import REGISTRY as REGISTRY_PATH, load_registry
from org.metadatacenter.local_ci.run import RepositoryOutcome
from org.metadatacenter.util.InvocationContext import InvocationContext, use_context

COMMIT = "a" * 40


@pytest.fixture
def home(tmp_path):
    path = tmp_path / REGISTRY_PATH
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schemaVersion": 1, "repositories": {"cedar-a": {"jobs": {}}}}))
    return tmp_path


def _status(description: str, state: str = "success"):
    body = json.dumps([{"context": "cedar/local-ci", "state": state, "description": description}])
    return lambda command, **kwargs: subprocess.CompletedProcess(command, 0, body, "")


def test_a_published_answer_counts_only_under_the_present_registry_entry(home):
    digest = load_registry(home).digest("cedar-a")
    present = _status(f"2 job(s) passed locally in 3 min; registry {digest[:8]}; push all")
    earlier = _status("2 job(s) passed locally in 3 min; registry 00000000; push all")

    assert gates.published_answer(home, "cedar-a", COMMIT, runner=present).green
    assert gates.published_answer(home, "cedar-a", COMMIT, runner=earlier).state == "none"
    assert "does not cover" in gates.published_answer(home, "cedar-b", COMMIT, runner=present).detail
    assert gates.published_answer(None, "cedar-a", COMMIT).detail == "CEDAR_HOME is not set"
    assert "does not exist" in gates.published_answer(home / "nowhere", "cedar-a", COMMIT).detail


@pytest.fixture
def covered(home, monkeypatch):
    monkeypatch.setattr(run, "resolve_revision", lambda home, repository, revision, branch: COMMIT)
    monkeypatch.setattr(coverage, "repository_coverage",
                        lambda *args, **kwargs: SimpleNamespace(covered=True))
    return home


def test_running_here_starts_from_the_invocation_s_environment(covered, monkeypatch):
    """Without one it ran with no PATH, and no tool could be found."""
    given = []

    def stand_in(home, repositories, *, revisions, reporter, source_environment):
        given.append(source_environment)
        assert repositories == ["cedar-a"] and revisions == {"cedar-a": COMMIT}
        return [RepositoryOutcome("cedar-a", COMMIT, "passed")]
    monkeypatch.setattr(run, "run", stand_in)
    ambient = {"PATH": "/tools", "CEDAR_LOCAL_CI_DIR": str(covered / "evidence")}

    with use_context(InvocationContext(environment=dict(ambient))):
        assert gates.run_here(covered, "cedar-a", COMMIT).state == "passed"
    assert gates.run_here(covered, "cedar-a", COMMIT, environment={
        "CEDAR_LOCAL_CI_DIR": ambient["CEDAR_LOCAL_CI_DIR"]}).state == "passed"

    assert given == [ambient, {"CEDAR_LOCAL_CI_DIR": ambient["CEDAR_LOCAL_CI_DIR"]}]


def test_running_here_reuses_a_passing_record_of_the_commit(covered, monkeypatch):
    environment = {"CEDAR_LOCAL_CI_DIR": str(covered / "evidence")}
    path = evidence.write_record({
        "schemaVersion": evidence.SCHEMA_VERSION, "pushBefore": None, "repository": "cedar-a", "revision": COMMIT, "tree": "b" * 40,
        "conclusion": "success", "covered": True, "jobs": [{"conclusion": "success"}],
        "registrySha256": load_registry(covered).digest("cedar-a")}, environment)
    monkeypatch.setattr(evidence, "publish_record", lambda *args, **kwargs: None)
    monkeypatch.setattr(run, "run", lambda *args, **kwargs: pytest.fail("the commit ran again"))

    outcome = gates.run_here(covered, "cedar-a", COMMIT, environment=environment)

    assert outcome.state == "passed" and outcome.record_path == str(path)
    assert outcome.detail.startswith("reused exact local CI record") and outcome.status == {}


def test_running_here_declines_what_local_ci_does_not_cover(covered, monkeypatch):
    assert gates.run_here(None, "cedar-a", COMMIT) is None
    assert gates.run_here(covered / "nowhere", "cedar-a", COMMIT) is None
    assert gates.run_here(covered, "cedar-b", COMMIT) is None
    monkeypatch.setattr(coverage, "repository_coverage",
                        lambda *args, **kwargs: SimpleNamespace(covered=False))
    assert gates.run_here(covered, "cedar-a", COMMIT) is None

    def missing(*args):
        raise LocalCIError("no such commit")
    monkeypatch.setattr(run, "resolve_revision", missing)
    assert gates.run_here(covered, "cedar-a", COMMIT) is None


FAILED_RUN = {"status": "completed", "conclusion": "failure", "id": 7, "run_attempt": 2}
OUTSIDE = "status code: 503"


def _github(logs: dict, jobs=None):
    """A gh that lists the jobs of a run and prints the logs of those that failed."""
    jobs = jobs or [{"name": name, "conclusion": "failure"} for name in logs]

    def runner(command, **kwargs):
        if command[:3] == ["gh", "run", "view"]:
            assert command[-2:] == ["--attempt", "2"]
            text = "\n".join(f"{job}\tStep\t{line}" for job, line in logs.items())
            return subprocess.CompletedProcess(command, 0, text, "")
        return subprocess.CompletedProcess(command, 0, json.dumps({"jobs": jobs}), "")
    return runner


@pytest.mark.parametrize("logs, expected", [
    ({"build": OUTSIDE, "test": OUTSIDE}, "a Maven repository refused or failed the request"),
    ({"build": OUTSIDE, "test": "AssertionError: 1 != 2"}, None),
    ({}, None),
])
def test_a_red_run_is_an_outside_fault_only_when_every_failed_job_shows_one(logs, expected):
    jobs = [{"name": "lint", "conclusion": "success"},
            *({"name": name, "conclusion": "failure"} for name in logs)]
    assert gates.github_outside_fault("cedar-a", FAILED_RUN, runner=_github(logs, jobs)) == expected


def test_a_log_that_cannot_be_read_leaves_the_run_its_verdict():
    def refused(command, **kwargs):
        if command[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(command, 1, "", "log not found")
        return subprocess.CompletedProcess(
            command, 0, json.dumps({"jobs": [{"name": "build", "conclusion": "failure"}]}), "")
    assert gates.github_outside_fault("cedar-a", FAILED_RUN, runner=refused) is None
    assert gates.github_outside_fault("cedar-a", {**FAILED_RUN, "conclusion": "success"}, runner=refused) is None


@pytest.mark.parametrize("function, extra", [(gates.rerun, []), (gates.rerun_failed_jobs, ["--failed"])])
def test_a_rerun_returns_github_s_reason_only_when_it_refuses(function, extra):
    commands = []

    def answer(code, stderr=""):
        def runner(command, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, code, "", stderr)
        return runner

    def missing(command, **kwargs):
        raise FileNotFoundError("gh")

    assert function("cedar-a", 7, runner=answer(0)) is None
    assert commands == [["gh", "run", "rerun", "7", *extra, "--repo", "metadatacenter/cedar-a"]]
    assert function("cedar-a", 7, runner=answer(1, "run is still in progress\n")) == "run is still in progress"
    assert function("cedar-a", 7, runner=answer(1)) == "refused"
    assert function("cedar-a", 7, runner=missing) == "gh"


def test_the_home_a_gate_reads_comes_from_the_environment_it_is_given():
    assert gates.cedar_home_from({"CEDAR_HOME": "/cedar"}) == Path("/cedar")
