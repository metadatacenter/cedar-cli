"""Local CI: how one job's steps run on this machine, and how a run's jobs depend on one another."""
import json
import os
import subprocess
import textwrap
import threading
import time
from pathlib import Path

import pytest

from org.metadatacenter.local_ci import containers, evidence, run as local_ci
from org.metadatacenter.local_ci.coverage import repository_coverage
from org.metadatacenter.local_ci.errors import LocalCIError
from org.metadatacenter.local_ci.executor import JobResult, JobRunner, _Log, ancestor_results, job_outcome
from org.metadatacenter.local_ci.registry import Registry

PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()


class Workspace:
    """A repository whose workflow a test writes, and a runner for its jobs."""

    def __init__(self, root: Path):
        self.home = root / "home"
        self.root = root
        self.repository = self.home / "cedar-sample"
        (self.repository / ".github/workflows").mkdir(parents=True)
        git(self.repository, "init", "-q", "-b", "develop")
        git(self.repository, "config", "user.email", "ci@example.org")
        git(self.repository, "config", "user.name", "CI")
        self.entries = {}

    def commit(self, jobs: str, top: str = "") -> str:
        (self.repository / ".github/workflows/ci.yml").write_text(
            f"name: CI\non:\n  push:\n    branches: [develop]\n{top}jobs:\n"
            + textwrap.indent(textwrap.dedent(jobs), "  "))
        git(self.repository, "add", "-A")
        git(self.repository, "commit", "-q", "--allow-empty", "-m", "Workflow")
        return git(self.repository, "rev-parse", "HEAD")

    def registry(self, jobs) -> Registry:
        return Registry({"schemaVersion": 1, "repositories": {"cedar-sample": {"jobs": {
            f"ci.yml:{job}": self.entries.get(job, {}) for job in jobs}}}})

    def coverage(self, jobs: str, top: str = ""):
        revision = self.commit(jobs, top)
        import yaml
        coverage = repository_coverage(self.home, "cedar-sample", revision,
                                       self.registry(yaml.safe_load(textwrap.dedent(jobs))))
        assert coverage.covered, coverage.reasons()
        return coverage

    def runner(self, revision, **options) -> JobRunner:
        return JobRunner(**{
            "cedar_home": self.home, "repository": "cedar-sample", "revision": revision, "parent": None,
            "run_directory": self.root / "run", "environment": {"PATH": PATH, "HOME": str(self.root)},
            "secrets": {}, "maven_repository": self.root / "cache/maven/repository", **options})

    def run(self, jobs: str, top: str = "", **options):
        """The results of every job, by its id, and the runner that made them."""
        coverage = self.coverage(jobs, top)
        runner = self.runner(coverage.revision, **options)
        legs = local_ci._ordered(coverage.legs)
        results = local_ci._run_legs(runner, coverage.legs, "cedar-sample", lambda line: None, 2)
        return {leg.leg.job_id: result for leg, result in zip(legs, results)}, runner


@pytest.fixture
def workspace(tmp_path):
    return Workspace(tmp_path)


def steps(result) -> dict:
    return {step.name: step.conclusion for step in result.steps}


def log(result) -> str:
    return Path(result.log).read_text()


# What a step runs with ------------------------------------------------------------------------


def test_what_the_runner_adds_stands_on_top_of_the_workflow_s_own_variables(workspace):
    """Applied last, a workflow's PATH and MAVEN_OPTS dropped GITHUB_PATH and the Maven repository."""
    results, runner = workspace.run("""\
        test:
          runs-on: macos-latest
          env:
            MAVEN_OPTS: -Xmx1g
            PATH: /workflow/bin:/usr/bin:/bin
            GITHUB_SHA: replaced
            TMPDIR: /workflow/tmp
          steps:
            - run: echo /added/bin >> "$GITHUB_PATH"
            - name: Read
              run: |
                echo "PATH=$PATH"
                echo "MAVEN_OPTS=$MAVEN_OPTS"
                echo "SHA=$GITHUB_SHA"
                echo "TMP=$TMPDIR"
        """)
    text = log(results["test"])
    assert results["test"].conclusion == "success", text
    assert "PATH=/added/bin:/workflow/bin:/usr/bin:/bin" in text
    assert f"MAVEN_OPTS=-Xmx1g -Dmaven.repo.local={runner.maven_repository}" in text
    assert f"SHA={runner.revision}" in text
    assert "TMP=/workflow/tmp" in text


def test_a_workflow_that_names_its_own_maven_repository_keeps_it(workspace):
    results, _ = workspace.run("""\
        test:
          runs-on: macos-latest
          env:
            MAVEN_OPTS: -Dmaven.repo.local=/workflow/m2
          steps:
            - run: test "$MAVEN_OPTS" = -Dmaven.repo.local=/workflow/m2
        """)
    assert results["test"].conclusion == "success", log(results["test"])


# How a step fails -----------------------------------------------------------------------------


@pytest.mark.parametrize("value, conclusion", [
    ("true", "success"), ('"true"', "success"), ("${{ matrix.last == 'yes' }}", "success"),
    ("false", "failure"), ('"false"', "failure"), ("${{ matrix.last == 'no' }}", "failure"),
])
def test_continue_on_error_is_read_as_a_truth_value(workspace, value, conclusion):
    results, _ = workspace.run(f"""\
        test:
          runs-on: macos-latest
          strategy:
            matrix:
              last: ["yes"]
          steps:
            - name: Fail
              run: exit 3
              continue-on-error: {value}
        """)
    assert results["test"].conclusion == conclusion
    assert steps(results["test"])["Fail"] == (
        "failure (continued)" if conclusion == "success" else "failure")


def test_a_step_whose_environment_cannot_be_evaluated_fails_alone(workspace):
    """The failure ended the whole job, so the steps that always run did not."""
    results, _ = workspace.run("""\
        test:
          runs-on: macos-latest
          steps:
            - name: Read
              env:
                VALUE: ${{ fromJSON(steps.none.outputs.value) }}
              run: "true"
            - name: Usual
              run: "true"
            - name: Report
              if: always()
              run: "true"
        """)
    assert results["test"].conclusion == "failure"
    assert steps(results["test"]) == {"Read": "failure", "Usual": "skipped", "Report": "success"}


def test_a_setup_step_that_reads_a_missing_file_fails_rather_than_ending_the_run(workspace):
    results, _ = workspace.run("""\
        test:
          runs-on: macos-latest
          steps:
            - name: Node
              uses: actions/setup-node@v7
              with:
                node-version-file: .nvmrc
        """)
    assert steps(results["test"]) == {"Node": "failure"}


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _gone(pid: int, seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return False


STUBBORN = """\
    test:
      runs-on: macos-latest
      steps:
        - name: Wait
          {limit}
          run: |
            sleep 120 &
            echo $! > "$RUNNER_TEMP/../child"
            sleep 120
        - name: Report
          if: always()
          run: "true"
    """


def test_a_step_past_its_own_limit_fails_and_leaves_no_process_behind(workspace):
    """A child of the step held the output open, and only the job's own deadline counted as late."""
    started = time.monotonic()
    results, runner = workspace.run(STUBBORN.format(limit="timeout-minutes: 0.02"))

    assert time.monotonic() - started < 60
    result = results["test"]
    assert steps(result) == {"Wait": "failure", "Report": "success"}
    assert result.steps[0].detail == "the step ran past its timeout"
    [child] = runner.run_directory.glob("jobs/*/child")
    assert _gone(int(child.read_text()))


def test_cancelling_a_run_stops_a_silent_step(workspace):
    coverage = workspace.coverage(STUBBORN.format(limit="shell: bash"))
    runner = workspace.runner(coverage.revision)
    containers.reset_cancellation()

    def cancel():
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not list(runner.run_directory.glob("jobs/*/child")):
            time.sleep(0.05)
        containers.request_cancellation()

    canceller = threading.Thread(target=cancel)
    canceller.start()
    try:
        started = time.monotonic()
        result = runner.run(coverage.legs[0], {})
        assert time.monotonic() - started < 60
        assert result.steps[0].detail == "local CI was cancelled"
        [child] = runner.run_directory.glob("jobs/*/child")
        assert _gone(int(child.read_text()))
    finally:
        canceller.join()
        containers.reset_cancellation()


# Secrets --------------------------------------------------------------------------------------


def test_a_secret_reaches_neither_the_log_nor_a_file_that_outlives_its_step(workspace):
    results, runner = workspace.run("""\
        test:
          runs-on: macos-latest
          steps:
            - name: Use it
              run: |
                value='${{ secrets.BMIR_NEXUS_PASSWORD }}'
                test "$(stat -c %a "$0" 2>/dev/null || stat -f %Lp "$0")" = 600
                echo "password is $value"
                printf %s "$value" | base64
        """, secrets={"BMIR_NEXUS_PASSWORD": "hunter2-and-more"})
    assert results["test"].conclusion == "success", log(results["test"])
    assert "password is ***" in log(results["test"])
    assert not list(runner.run_directory.rglob("step-*.sh"))
    encoded = "aHVudGVyMi1hbmQtbW9yZQ=="
    for path in runner.run_directory.rglob("*"):
        if path.is_file():
            content = path.read_text(errors="replace")
            assert "hunter2" not in content and encoded not in content, path


@pytest.mark.parametrize("abort", [False, True])
def test_step_command_files_are_consumed_then_removed_even_on_interrupt(workspace, abort):
    marker = "fake-ci-password"
    coverage = workspace.coverage("""\
        test:
          runs-on: macos-latest
          steps:
            - id: write
              run: |
                value='${{ secrets.BMIR_NEXUS_PASSWORD }}'
                echo "NEXT=$value" >> "$GITHUB_ENV"
                echo "answer=$value" >> "$GITHUB_OUTPUT"
                echo "/$value" >> "$GITHUB_PATH"
                echo "$value" >> "$GITHUB_STEP_SUMMARY"
            - run: |
                test "$NEXT" = '${{ steps.write.outputs.answer }}'
                test "${PATH%%:*}" = "/$NEXT"
        """)

    def interrupted(command, **kwargs):
        # Abort after the step has written every command file but before the runner reads them.
        subprocess.run(command, **kwargs, check=True)
        raise KeyboardInterrupt

    runner = workspace.runner(coverage.revision, secrets={"BMIR_NEXUS_PASSWORD": marker},
                              command_runner=interrupted if abort else subprocess.Popen)
    if abort:
        with pytest.raises(KeyboardInterrupt):
            runner.run(coverage.legs[0], {})
    else:
        result = runner.run(coverage.legs[0], {})
        assert result.conclusion == "success", log(result)
    meta = runner.run_directory / "jobs/ci.yml-test/meta"
    for pattern in ("env", "path", "summary.md", "output-*", "variables-*", "step-*.sh"):
        assert not list(meta.glob(pattern))
    for path in runner.run_directory.rglob("*"):
        if path.is_file():
            assert marker.encode() not in path.read_bytes(), path


def test_a_log_hides_a_secret_that_contains_another_whole(tmp_path):
    written = _Log(tmp_path / "job.log", {"A": "abc", "B": "abcdef", "C": "", "D": "one\ntwo",
                                             "NEXUS_USERNAME": "cedar"})
    written.write("abcdef abc two cedar\n")
    written.close()
    assert (tmp_path / "job.log").read_text() == "*** *** *** cedar\n"


# Jobs that depend on others -------------------------------------------------------------------


DEPENDENT = """\
    first:
      runs-on: macos-latest
      {first}
      steps:
        - run: {command}
    second:
      needs: first
      if: ${{{{ !cancelled() }}}}
      runs-on: macos-latest
      steps:
        - run: "true"
    third:
      needs: second
      runs-on: macos-latest
      steps:
        - run: "true"
    fourth:
      needs: second
      if: failure()
      runs-on: macos-latest
      steps:
        - run: "true"
    """


@pytest.mark.parametrize("first, command, expected", [
    ("if: github.event_name == 'schedule'", "'true'", ("skipped", "success", "skipped", "skipped")),
    ("name: First", "exit 1", ("failure", "success", "skipped", "success")),
    ("name: First", "'true'", ("success", "success", "success", "skipped")),
])
def test_a_job_s_condition_is_judged_by_every_job_it_depends_on(workspace, first, command, expected):
    results, _ = workspace.run(DEPENDENT.format(first=first, command=command))
    assert tuple(results[job].conclusion for job in ("first", "second", "third", "fourth")) == expected


def test_a_job_after_an_omitted_publication_still_runs(workspace):
    workspace.entries["publish"] = {"omit": "publication, not verification"}
    results, _ = workspace.run("""\
        publish:
          runs-on: macos-latest
          steps:
            - run: npm publish ./dist
        after:
          needs: publish
          runs-on: macos-latest
          steps:
            - run: test "${{ needs.publish.result }}" = success
        """)
    assert results["publish"].conclusion == "skipped"
    assert results["after"].conclusion == "success", log(results["after"])


def test_a_matrix_job_s_result_is_that_of_all_its_legs():
    def leg(conclusion, **outputs):
        return JobResult("leg", conclusion, 0.0, "", outputs=outputs)

    assert job_outcome([leg("failure"), leg("success")])["result"] == "failure"
    assert job_outcome([leg("skipped"), leg("success", a="1")]) == {"result": "success", "outputs": {"a": "1"}}
    assert job_outcome([leg("skipped"), leg("skipped")])["result"] == "skipped"
    assert sorted(ancestor_results("d", {"d": ["b", "c"], "b": ["a"], "c": ["a"]},
                                   {"a": "skipped", "b": "success", "c": "failure"})) == [
        "failure", "skipped", "success"]


def test_a_failed_leg_of_a_called_workflow_s_job_fails_what_needs_it(workspace):
    """The last leg's result stood for the whole matrix, so a failure before it was lost."""
    called = workspace.home / "cedar-shared"
    (called / ".github/workflows").mkdir(parents=True)
    (called / ".github/workflows/shared.yml").write_text(textwrap.dedent("""\
        on:
          workflow_call: {}
        jobs:
          each:
            runs-on: macos-latest
            strategy:
              matrix:
                code: [1, 0]
            steps:
              - run: exit ${{ matrix.code }}
          after:
            needs: each
            runs-on: macos-latest
            steps:
              - run: "true"
        """))
    git(called, "init", "-q", "-b", "develop")
    git(called, "add", "-A")
    git(called, "-c", "user.email=ci@example.org", "-c", "user.name=CI", "commit", "-q", "-m", "Shared")

    results, _ = workspace.run("""\
        test:
          uses: metadatacenter/cedar-shared/.github/workflows/shared.yml@develop
        """)

    assert results["test"].conclusion == "failure"
    assert {child.leg: child.conclusion for child in results["test"].called} == {
        "shared.yml:each [code=1]": "failure", "shared.yml:each [code=0]": "success",
        "shared.yml:after": "skipped"}


# Artifacts and checkouts ----------------------------------------------------------------------


def _uploads(runner, workspace_directory: Path, name: str, path: str):
    return runner._upload({"name": name, "path": path}, workspace_directory,
                          type("Log", (), {"write": staticmethod(lambda text: None)}))


def test_an_artifact_stays_inside_its_own_directory(workspace, tmp_path):
    runner = workspace.runner("a" * 40)
    work = tmp_path / "job/workspace"
    (work / "out").mkdir(parents=True)
    (work / "out/result.txt").write_text("result")
    (tmp_path / "job/secret.txt").write_text("outside the workspace")

    _uploads(runner, work, "both", "out/result.txt\nout/../../secret.txt")

    kept = sorted(path.relative_to(runner.run_directory).as_posix()
                  for path in runner.run_directory.rglob("*") if path.is_file())
    assert kept == ["artifacts/both/secret.txt", "artifacts/both/workspace/out/result.txt"]


@pytest.mark.parametrize("name", ["../escaped", "/tmp/absolute", "..", "a/b", "a\\b", "structured-tests"])
def test_an_artifact_s_name_is_never_a_path(workspace, tmp_path, name):
    runner = workspace.runner("a" * 40)
    (tmp_path / "work").mkdir()
    (tmp_path / "work/file").write_text("x")
    with pytest.raises(LocalCIError, match="cannot be named"):
        _uploads(runner, tmp_path / "work", name, "file")
    with pytest.raises(LocalCIError, match="cannot be named"):
        runner._kept_artifacts(name)


def test_downloading_every_artifact_leaves_the_collected_test_reports_out(workspace):
    runner = workspace.runner("a" * 40)
    for name in ("first", "second", "structured-tests"):
        (runner.artifacts / name).mkdir(parents=True)
    assert [name for name, _ in runner._kept_artifacts(None)] == ["first", "second"]


def test_a_checkout_outside_the_workspace_is_refused(workspace):
    results, runner = workspace.run("""\
        test:
          runs-on: macos-latest
          steps:
            - name: Escape
              uses: actions/checkout@v7
              with:
                path: ../../elsewhere
        """)
    assert steps(results["test"]) == {"Escape": "failure"}
    assert "outside the workspace" in results["test"].steps[0].detail
    assert not list(runner.run_directory.rglob("elsewhere"))


# The run around the jobs ----------------------------------------------------------------------


@pytest.fixture
def estate(workspace, tmp_path, monkeypatch):
    """A workspace `run` accepts: an origin, a registry file and an evidence directory."""
    def prepare(jobs: str, entries: dict):
        workspace.commit(jobs)
        origin = tmp_path / "origin.git"
        git(tmp_path, "clone", "-q", "--bare", str(workspace.repository), str(origin))
        git(workspace.repository, "remote", "add", "origin", str(origin))
        registry = workspace.home / "cedar-development/ops/checks/local-ci.json"
        registry.parent.mkdir(parents=True)
        registry.write_text(json.dumps({"schemaVersion": 1, "repositories": {
            "cedar-sample": {"jobs": {f"ci.yml:{job}": entry for job, entry in entries.items()}}}}))
        return {**os.environ, "CEDAR_LOCAL_CI_DIR": str(tmp_path / "local-ci")}
    return prepare


PASSING = """\
    test:
      runs-on: {label}
      steps:
        - run: {command}
    """


def test_a_repository_named_twice_runs_once(workspace, estate, tmp_path):
    environment = estate(PASSING.format(label="macos-latest", command="'true'"), {"test": {}})
    outcomes = local_ci.run(workspace.home, ["cedar-sample", "cedar-sample"], post=False,
                            reporter=lambda line: None, source_environment=environment)
    assert [outcome.state for outcome in outcomes] == ["passed"]
    assert len(list((tmp_path / "local-ci/runs").iterdir())) == 1


def test_runs_that_start_in_the_same_second_get_directories_of_their_own(tmp_path):
    made = [local_ci._new_run_directory(tmp_path / "runs", "20261226T000000Z-r-abc") for _ in range(3)]
    assert [path.name for path in made] == [
        "20261226T000000Z-r-abc", "20261226T000000Z-r-abc-2", "20261226T000000Z-r-abc-3"]


def test_a_cancelled_run_records_nothing_about_the_commit(workspace, estate, monkeypatch):
    environment = estate(PASSING.format(label="macos-latest", command="'true'"), {"test": {}})
    posted = []
    monkeypatch.setattr(evidence, "post_status", lambda *args, **kwargs: posted.append(args))
    original = JobRunner.run

    def cancelled(self, *args, **kwargs):
        containers.request_cancellation()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(JobRunner, "run", cancelled)
    try:
        [outcome] = local_ci.run(workspace.home, ["cedar-sample"], reporter=lambda line: None,
                                 source_environment=environment)
    finally:
        containers.reset_cancellation()
    assert outcome.state == "error" and "cancelled" in outcome.detail
    assert posted == []
    assert evidence.read_record("cedar-sample", outcome.revision, environment) is None


def test_a_run_whose_legs_all_have_containers_looks_for_no_tools_here(workspace, estate, monkeypatch):
    environment = estate(PASSING.format(label="ubuntu-24.04-arm", command="'true'"),
                         {"test": {"linux": "arm64 Ubuntu, as on GitHub"}})
    monkeypatch.setattr(local_ci, "toolchain_environment",
                        lambda source: pytest.fail("this machine's toolchain was resolved"))
    monkeypatch.setattr(local_ci, "_docker_ready", lambda environment: True)
    monkeypatch.setattr(JobRunner, "run", lambda self, coverage, needs, **kwargs: JobResult(
        coverage.leg.leg, "success", 1.0, ""))
    [outcome] = local_ci.run(workspace.home, ["cedar-sample"], post=False, reporter=lambda line: None,
                             source_environment=environment)
    assert outcome.state == "passed", outcome.detail
    record = json.loads(Path(outcome.record_path).read_text())
    assert set(record["toolchain"]) == {"git", "os", "machine"}


def test_a_failure_of_this_machine_in_one_repository_leaves_the_others_their_results(
        workspace, estate, monkeypatch):
    environment = estate(PASSING.format(label="macos-latest", command="'true'"), {"test": {}})
    monkeypatch.setattr(local_ci, "run_repository",
                        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("no space left on device")))
    [outcome] = local_ci.run(workspace.home, ["cedar-sample"], post=False, reporter=lambda line: None,
                             source_environment=environment)
    assert outcome.state == "error" and "no space left" in outcome.detail
