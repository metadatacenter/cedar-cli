"""Offline regression cases for push selection, expression coverage and evidence reuse."""
import json
import os
from pathlib import Path
import subprocess

import pytest

from org.metadatacenter import github_ci
from org.metadatacenter.local_ci import coverage, evidence, executor, registry, run, workflows
from org.metadatacenter.local_ci.errors import LocalCIError


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], text=True, capture_output=True,
                          check=True).stdout.strip()


@pytest.fixture
def push(tmp_path):
    repo = tmp_path / "cedar-parent"
    directory = repo / ".github/workflows"
    directory.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "develop")
    git(repo, "config", "user.name", "CI")
    git(repo, "config", "user.email", "ci@example.org")
    (directory / "ci.yml").write_text("""on: push
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: 'true'
  pairing:
    runs-on: ubuntu-latest
    steps:
      - run: 'true'
""")
    # cedar-parent 166999ee, with the Google scanner stubbed out.
    (directory / "dependency-audit.yml").write_text("""on:
  push:
    branches: [develop]
    paths: [pom.xml, .github/workflows/dependency-audit.yml]
jobs:
  scan:
    runs-on: ubuntu-latest
    steps:
      - run: exit 17
""")
    (repo / "pom.xml").write_text("initial")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "pom.xml").write_text("changed")
    git(repo, "commit", "-qam", "dependency change")
    (repo / "README.md").write_text("documentation")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "documentation")
    path = tmp_path / registry.REGISTRY
    path.parent.mkdir(parents=True)
    jobs = {"ci.yml:test": {}, "ci.yml:pairing": {},
            "dependency-audit.yml:scan": {"uncovered": "GitHub scanner"}}
    path.write_text(json.dumps({"schemaVersion": 1, "repositories": {repo.name: {"jobs": jobs}}}))
    return repo, base, registry.load_registry(tmp_path)


def test_multi_commit_push_includes_dependency_audit_even_when_tip_is_docs(push):
    repo, base, config = push
    head = git(repo, "rev-parse", "HEAD")
    for before in (base, None, "0" * 40, "f" * 40):
        plan = coverage.repository_coverage(repo.parent, repo.name, head, config, before=before)
        assert not plan.covered and "GitHub scanner" in str(plan.reasons())
        assert {item.leg.key for item in plan.legs} == {
            "ci.yml:test", "ci.yml:pairing", "dependency-audit.yml:scan"}
    docs = coverage.repository_coverage(repo.parent, repo.name, head, config,
                                        before=git(repo, "rev-parse", "HEAD^"))
    assert docs.covered and len(docs.legs) == 2


def test_push_base_reaches_steps_and_limits_reuse_on_both_readers(push, tmp_path):
    repo, _, config = push
    base = git(repo, "rev-parse", "HEAD^")
    workflow = repo / ".github/workflows/ci.yml"
    workflow.write_text("""on: push
env:
  PREVIOUS: ${{ github.event.pull_request.base.sha || github.event.before }}
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: test "$PREVIOUS" = "BASE" && test "${{ github.event.after }}" = "$GITHUB_SHA"
""".replace("BASE", base))
    git(repo, "commit", "-qam", "read push base")
    head = git(repo, "rev-parse", "HEAD")
    parent = git(repo, "rev-parse", "HEAD^")
    payload = {"before": base, "ref": "refs/heads/develop", "after": head,
               "repository": {"full_name": "metadatacenter/cedar-parent"}}
    event = tmp_path / "event.json"
    env = dict(os.environ, GITHUB_EVENT_NAME="push", GITHUB_EVENT_PATH=str(event),
               CEDAR_LOCAL_CI_DIR=str(tmp_path / "results"))
    for change in ({"after": parent}, {"repository": {}}, {"ref": "refs/heads/main"}, {"before": "bad"}):
        event.write_text(json.dumps({**payload, **change}))
        assert not coverage.repository_coverage(tmp_path, repo.name, head, config, environment=env).covered
    event.write_text(json.dumps(payload))
    [outcome] = run.run(tmp_path, [repo.name], revisions={repo.name: head}, post=False,
                        source_environment=env)
    assert outcome.state == "passed", outcome.detail
    record = json.loads(Path(outcome.record_path).read_text())
    assert record["pushBefore"] == base != record["parent"] == parent
    body = [{"context": "cedar/local-ci", "state": "success",
             "description": evidence.status_description(record)}]

    def gh(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, json.dumps(body), "")

    for before, matches in ((base, True), (parent, False), (None, False)):
        event.write_text(json.dumps({**payload, "before": before}))
        assert evidence.verdict(tmp_path, repo.name, head, registry=config, environment=env,
                                read_status=False).green is matches
        assert github_ci.local_ci_passed(repo.name, head, registry_digest=config.digest(repo.name),
                                         environment=env, runner=gh) is matches
    old = {**record, "schemaVersion": 1}
    del old["pushBefore"]
    evidence.write_record(old, env)
    assert evidence.publish_record(tmp_path, repo.name, head, config, gh, env) is None
    with pytest.raises(LocalCIError):
        evidence.post_status(old, "cedar/local-ci", gh, env)


def _plan(tmp_path, steps, *, top=None, job=None):
    definition = {"runs-on": "ubuntu-latest", "steps": steps, **(job or {})}
    workflow = workflows.Workflow("ci.yml", {**(top or {}), "jobs": {"test": definition}})
    leg, = workflows.job_legs(workflow)
    return coverage.leg_coverage(tmp_path, "fixture", leg, registry.JobConfig())


def _runner(tmp_path, **secrets):
    return executor.JobRunner(cedar_home=tmp_path, repository="fixture", revision="a" * 40,
                              parent=None, run_directory=tmp_path / "run", environment={"PATH": "/bin:/usr/bin"},
                              secrets=secrets, maven_repository=tmp_path / "m2/repository")


@pytest.mark.parametrize("condition, options, reason", [
    ("runner.os == 'Linux'", {}, "runner.os"),
    ("github.event.head_commit.message != ''", {}, "head_commit.message"),
    ("github['event']['head_commit'].message", {}, "head_commit.message"),
    ("github.event[matrix.field]", {}, "event.*"),
    ("github.event.before", {}, "push base"),
    ("env.VERIFY != ''", {"top": {"env": {"VERIFY": "${{ secrets.MISSING }}"}}}, "MISSING"),
    ("env.OS == 'Linux'", {"job": {"env": {"OS": "${{ runner['os'] }}"}}}, "runner.os"),
    ("true", {"job": {"continue-on-error": True}}, "job-level continue-on-error"),
])
def test_unavailable_deciding_inputs_defer_before_execution(tmp_path, condition, options, reason):
    plan = _plan(tmp_path, [{"if": condition, "run": "exit 17"}], **options)
    assert not plan.covered and reason in str(plan.reasons())
    with pytest.raises(LocalCIError):
        _runner(tmp_path).run(plan, {})


def test_runner_output_cannot_hide_a_required_failure(tmp_path):
    steps = [{"id": "system", "run": "echo 'os=${{ runner.os }}' >> \"$GITHUB_OUTPUT\""},
             {"if": "steps.system.outputs.os == 'Linux'", "run": "exit 17"}]
    linux = _plan(tmp_path, steps)
    assert not linux.covered and "runner.os" in str(linux.reasons())
    steps[1]["if"] = "steps.system.outputs.os == 'macOS'"
    mac = _plan(tmp_path, steps, job={"runs-on": "macos-latest"})
    assert mac.covered
    assert _runner(tmp_path).run(mac, {}).conclusion == "failure"


def test_workflow_secret_must_be_available_and_supported_event_fields_execute(tmp_path):
    plan = _plan(tmp_path, [{"if": "env.VERIFY != '' && github.event.head_commit.id == github.sha",
                             "run": "exit 17"}],
                 top={"env": {"VERIFY": "${{ secrets.BMIR_NEXUS_PASSWORD }}"}})
    assert plan.covered
    with pytest.raises(LocalCIError, match="secret"):
        _runner(tmp_path).run(plan, {})
    assert _runner(tmp_path, BMIR_NEXUS_PASSWORD="fixture").run(plan, {}).conclusion == "failure"
