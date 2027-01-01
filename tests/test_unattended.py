"""The checks an unattended run needs before it starts."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from org.metadatacenter import unattended
from org.metadatacenter.train_support.policy import SourceCIVerdict


def _git(*arguments, cwd):
    subprocess.run(["git", *arguments], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def home(tmp_path):
    origin = tmp_path / "origin.git"
    _git("init", "--bare", "-b", "develop", str(origin), cwd=tmp_path)
    root = tmp_path / "home" / "cedar-a"
    root.mkdir(parents=True)
    _git("init", "-b", "develop", cwd=root)
    _git("config", "user.email", "t@example.org", cwd=root)
    _git("config", "user.name", "T", cwd=root)
    (root / "f").write_text("1")
    _git("add", "f", cwd=root)
    _git("commit", "-m", "one", cwd=root)
    _git("remote", "add", "origin", str(origin), cwd=root)
    _git("push", "-q", "origin", "develop:refs/heads/develop", cwd=root)
    _git("fetch", "-q", "origin", cwd=root)
    return tmp_path / "home"


def test_clean_pushed_develop_checkouts_have_no_findings(home):
    assert unattended.git_findings(home, ["cedar-a", "not-checked-out"]) == []


def test_untracked_files_and_a_checkout_behind_origin_are_tolerated(home):
    root = home / "cedar-a"
    _git("commit", "-q", "--allow-empty", "-m", "elsewhere", cwd=root)
    _git("push", "-q", "origin", "develop", cwd=root)
    _git("reset", "-q", "--hard", "HEAD~1", cwd=root)
    (root / "scratch").write_text("x")
    assert unattended.git_findings(home, ["cedar-a"]) == []


def test_uncommitted_unpushed_and_off_develop_work_refuses(home):
    root = home / "cedar-a"
    (root / "f").write_text("2")
    assert [f.message for f in unattended.git_findings(home, ["cedar-a"])] == [
        "cedar-a has 1 uncommitted change(s)"]
    _git("commit", "-am", "two", cwd=root)
    assert [f.message for f in unattended.git_findings(home, ["cedar-a"])] == [
        "cedar-a has 1 unpushed commit(s) on develop"]
    _git("checkout", "-q", "-b", "topic", cwd=root)
    assert "cedar-a is on topic, not develop" in [f.message for f in unattended.git_findings(home, ["cedar-a"])]


def test_red_ci_refuses_and_running_ci_is_waited_for():
    verdicts = [
        SourceCIVerdict("cedar-cli", "a" * 40, "CI", "red", "CI concluded failure", "https://example/1"),
        SourceCIVerdict("cedar-bridging", "b" * 40, "Build", "pending", "Build is in_progress"),
        SourceCIVerdict("cedar-x", "c" * 40, "", "missing", "no run yet"),
        SourceCIVerdict("cedar-y", "d" * 40, "CI", "green", "CI passed"),
    ]
    findings = unattended.ci_findings(verdicts)
    assert [(f.severity, f.message.split(":")[0]) for f in findings] == [
        ("fail", "cedar-cli CI"), ("note", "cedar-bridging Build"), ("note", "cedar-x")]


def test_contracts_that_have_not_checked_the_heads_refuse_and_running_ones_are_waited_for():
    from org.metadatacenter.train_support.contracts import ContractVerdict
    verdicts = [
        ContractVerdict("cedar-project", "error-prone.yml", "stale",
                        "error-prone.yml last ran 2026-12-12, before pushes to cedar-terminology-server"),
        ContractVerdict("cedar-design-tokens", "consumers.yml", "pending", "consumers.yml is in_progress"),
        ContractVerdict("cedar-design-tokens", "token-readers.yml", "red", "token-readers.yml concluded failure",
                        "https://example/2"),
        ContractVerdict("cedar-x", "green.yml", "green", "covers all 2 consumers"),
    ]
    findings = unattended.contract_findings(verdicts)
    assert [(f.severity, f.message.split(":")[0]) for f in findings] == [
        ("fail", "cedar-project error-prone.yml"), ("note", "cedar-design-tokens consumers.yml"),
        ("fail", "cedar-design-tokens token-readers.yml")]
    assert "cedarcli check ci --dispatch-stale-contracts" in findings[0].message
    assert findings[2].message.endswith("(https://example/2)")


def test_a_configuration_the_train_refuses_is_settled_beforehand():
    def refuse(message):
        def validate():
            raise ValueError(message)
        return validate
    assert unattended.configuration_findings(lambda: None) == []
    stale, = unattended.configuration_findings(refuse(
        "local train configuration preflight failed: npm dependency graph changed for cedar-x:package-lock.json; "
        f"expected audit baseline {'a' * 64}, found {'b' * 64}. Review npm audit"))
    assert stale.severity == "fail"
    assert "cedar-x:package-lock.json. Review npm audit" in stale.message
    assert "cedarcli publish baselines --refresh" in stale.message
    other, = unattended.configuration_findings(refuse("local train configuration preflight failed: no frontends"))
    assert (other.severity, other.message) == ("fail", "local train configuration preflight failed: no frontends")


def test_the_configuration_check_is_part_of_the_survey(home, monkeypatch):
    monkeypatch.setattr(unattended, "repositories", lambda _home: ["cedar-a"])
    monkeypatch.setattr(unattended, "credential_findings", lambda **_: [])
    monkeypatch.setattr(unattended, "smoke_findings", lambda _home: [])
    def validate():
        raise ValueError("stale")
    findings = unattended.unattended_findings(
        home, npm=False, survey=lambda: [], contracts=lambda: [], configuration=validate)
    assert [(f.severity, f.message) for f in findings] == [("fail", "stale")]


def test_missing_credentials_refuse(tmp_path):
    def runner(command, **kwargs):
        if command[0] == "gh":
            return SimpleNamespace(returncode=1, stdout="", stderr="You are not logged into any GitHub hosts")
        return SimpleNamespace(returncode=0, stdout="someone-else\n", stderr="")
    findings = unattended.credential_findings(npm=True, runner=runner, environment={"HOME": str(tmp_path)})
    messages = [f.message for f in findings]
    assert messages[0] == "GitHub CLI authentication failed: You are not logged into any GitHub hosts"
    assert messages[1].startswith("Nexus credentials are unavailable")
    assert messages[2] == "npm sign-in to npmjs as metadatacenter failed: someone-else"


def test_present_credentials_pass(tmp_path):
    def runner(command, **kwargs):
        return SimpleNamespace(returncode=0, stdout="metadatacenter\n" if command[0] == "npm" else "", stderr="")
    environment = {"HOME": str(tmp_path), "BMIR_NEXUS_USERNAME": "u", "BMIR_NEXUS_PASSWORD": "p"}
    assert unattended.credential_findings(npm=True, runner=runner, environment=environment) == []
    assert unattended.credential_findings(npm=False, runner=lambda *a, **k: SimpleNamespace(
        returncode=0, stdout="", stderr=""), environment=environment) == []


def test_the_repositories_cover_train_sources_tooling_and_npm_packages(tmp_path):
    build = tmp_path / "cedar-development" / "ops" / "build"
    build.mkdir(parents=True)
    (build / "build-train.json").write_text(json.dumps({"repositories": ["cedar-parent"]}))
    names = unattended.repositories(tmp_path)
    assert {"cedar-parent", "cedar-cli", "cedar-docker-build", "cedar-embeddable-editor",
            "cedar-model-typescript-library"} <= set(names)


def test_the_command_is_offered():
    # The registered command rather than its help text, which Rich colours on CI's terminal.
    import typer
    from org.metadatacenter import check
    command = typer.main.get_command(check.app).commands["unattended"]
    assert [option for parameter in command.params for option in parameter.opts] == ["--npm"]
