"""`cedarcli ci`: what each command prints and the exit code a caller reads."""
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from org.metadatacenter.local_ci import cli, coverage, evidence, registry, run
from org.metadatacenter.local_ci.errors import LocalCIError
from org.metadatacenter.local_ci.registry import Registry
from org.metadatacenter.local_ci.run import RepositoryOutcome

REGISTRY = Registry({"schemaVersion": 1, "repositories": {"cedar-a": {"jobs": {}}, "cedar-b": {"jobs": {}}}})


@pytest.fixture
def ci(monkeypatch, tmp_path):
    """The commands over a registry of two repositories, with every run and read stood in for."""
    monkeypatch.setenv("CEDAR_HOME", str(tmp_path))
    monkeypatch.setattr(registry, "load_registry", lambda home: REGISTRY)
    monkeypatch.setattr(run, "resolve_revision",
                        lambda home, name, explicit, branch="develop": explicit or "a" * 40)

    def invoke(*arguments):
        return CliRunner().invoke(cli.app, list(arguments))
    return invoke


def _answers(monkeypatch, *outcomes):
    asked = {}

    def stand_in(home, names, **options):
        asked.update(options, names=list(names))
        return list(outcomes)
    monkeypatch.setattr(run, "run", stand_in)
    return asked


@pytest.mark.parametrize("state, code", [
    ("passed", 0), ("no-ci", 0), ("failed", 1), ("error", 1), ("uncovered", 1),
])
def test_run_reports_each_repository_and_fails_when_one_is_not_answered_for(ci, monkeypatch, state, code):
    asked = _answers(monkeypatch, RepositoryOutcome(
        "cedar-a", "b" * 40, state, "the detail", "/records/a.json",
        {"context": "cedar/local-ci", "state": "success"}, [f"reason {n}" for n in range(10)]))

    result = ci("run", "cedar-a", "--revision", "cedar-a=" + "b" * 40, "--no-status", "--jobs", "3")

    assert result.exit_code == code, result.output
    assert asked["names"] == ["cedar-a"] and asked["revisions"] == {"cedar-a": "b" * 40}
    assert asked["post"] is False and asked["jobs"] == 3 and "parallel" not in asked
    assert f"{state.upper():9} cedar-a bbbbbbbb  the detail" in result.output
    assert "record: /records/a.json" in result.output
    assert "status: cedar/local-ci = success" in result.output
    assert "reason 7" in result.output and "reason 8" not in result.output
    assert "… 2 more; see cedarcli ci coverage cedar-a" in result.output


def test_run_all_adds_the_registry_s_repositories_and_no_name_is_refused(ci, monkeypatch):
    asked = _answers(monkeypatch)
    assert ci("run", "cedar-c", "--all", "--parallel", "5").exit_code == 0
    assert asked["names"] == ["cedar-a", "cedar-b", "cedar-c"] and asked["parallel"] == 5

    result = ci("run")
    assert result.exit_code == 1 and "pass --all" in result.output


def test_run_says_why_it_stopped(ci, monkeypatch):
    def refuse(*args, **kwargs):
        raise LocalCIError("the registry is not JSON")
    monkeypatch.setattr(run, "run", refuse)
    result = ci("run", "cedar-a")
    assert result.exit_code == 1 and "Stopped: the registry is not JSON" in result.output
    assert "expects <repository>=<commit>" in ci("run", "cedar-a", "--revision", "nonsense").output


@pytest.mark.parametrize("reasons, line, code", [
    ([], "COVERED   cedar-a aaaaaaaa  2 job leg(s)", 0),
    (["ci.yml:x: not covered locally: needs a service"], "GITHUB    cedar-a", 0),
    (["ci.yml:x: step 'Publish' publishes"], "DRIFT     cedar-a", 1),
])
def test_coverage_fails_only_for_a_repository_the_registry_no_longer_describes(
        ci, monkeypatch, reasons, line, code):
    asked = []

    def stand_in(home, name, commit, given, branch):
        asked.append(name)
        return SimpleNamespace(runs_ci=True, problems=[], legs=[1, 2], covered=not reasons,
                               reasons=lambda: reasons)
    monkeypatch.setattr(coverage, "repository_coverage", stand_in)

    result = ci("coverage", "cedar-a", "cedar-a")

    assert result.exit_code == code, result.output
    assert line in result.output and all(reason in result.output for reason in reasons)
    assert asked == ["cedar-a"]


def test_coverage_lists_a_repository_without_ci(ci, monkeypatch):
    monkeypatch.setattr(coverage, "repository_coverage", lambda *args, **kwargs: SimpleNamespace(
        runs_ci=False, problems=[], legs=[], covered=False, reasons=lambda: []))
    result = ci("coverage")
    assert result.exit_code == 0
    assert "NO CI     cedar-a aaaaaaaa" in result.output and "NO CI     cedar-b aaaaaaaa" in result.output


def test_status_posts_only_when_asked(ci, monkeypatch):
    posted = []
    monkeypatch.setattr(evidence, "verdict", lambda home, name, commit, registry: evidence.LocalVerdict(
        "green", "local CI passed", "ledger"))
    monkeypatch.setattr(evidence, "publish_record",
                        lambda home, name, commit, registry: posted.append(name) or {"state": "success"})

    result = ci("status", "cedar-a", "cedar-a")
    assert result.exit_code == 0 and result.output.count("GREEN  cedar-a aaaaaaaa  local CI passed") == 1
    assert posted == []

    result = ci("status", "--post")
    assert posted == ["cedar-a", "cedar-b"] and "published cedar/local-ci on aaaaaaaa" in result.output


def test_every_command_needs_cedar_home(ci, monkeypatch):
    monkeypatch.delenv("CEDAR_HOME")
    for command in ("coverage", "status"):
        result = ci(command)
        assert result.exit_code == 1 and "CEDAR_HOME is not set" in result.output
