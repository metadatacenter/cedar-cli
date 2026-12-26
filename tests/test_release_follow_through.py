import contextlib
import http.client
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from org.metadatacenter import release_train
from org.metadatacenter.release_support.errors import ReleaseError
from org.metadatacenter.release_support.follow_through import (
    BASELINES,
    _cli_runner,
    baseline_count_changes,
    follow_through_steps,
    run_follow_through,
)

REFRESHED = """cedar-workspace:package-lock.json: digest 38b67de173f6 -> 2eac85f37699, counts 0/0/0/0 -> 0/0/0/0
cedar-template-editor:package-lock.json: digest 1b3e44ef7c22 -> c37c8309c73c, counts 4/13/32/9 -> 4/13/32/9
Rewrote 2 baseline(s) in ops/build/frontend-train.json.
"""


class Recorder:
    """Stands in for the CLI and git, answering each command as the test says."""

    def __init__(self, codes=None, refresh=REFRESHED, dirty_before=False, dirty_after=True):
        self.commands, self.git_calls = [], []
        self.codes = codes or {}
        self.refresh = refresh
        self.status = iter([dirty_before, dirty_after])

    def run(self, arguments, capture=False):
        self.commands.append(arguments[0] if arguments[0] != "publish" else " ".join(arguments[:2]))
        if capture:
            return 0, self.refresh
        return self.codes.get(arguments[0], 0)

    def git(self, directory, *arguments):
        self.git_calls.append(arguments[0])
        if arguments[0] == "status":
            return f" M {BASELINES}" if next(self.status) else ""
        return ""


class Keycloak:
    """Stands in for the wait on native Keycloak."""

    port, stop_seconds, start_seconds = 8080, 60, 300

    def __init__(self, stops=True, starts=True):
        self.stops, self.starts = stops, starts

    def stopped(self):
        return self.stops

    def ready(self):
        return self.starts


def follow(recorder, start=None, keycloak=None):
    said = []
    code = run_follow_through(Path("/home"), "2.9.35", follow_through_steps(3, 12), start=start,
                              run=recorder.run, git=recorder.git, say=said.append,
                              keycloak=keycloak or Keycloak())
    return code, said


class FollowThroughTest(unittest.TestCase):

    def test_every_step_runs_in_the_order_the_aftermath_needs(self):
        recorder = Recorder()
        code, said = follow(recorder)
        self.assertEqual(0, code)
        self.assertEqual(["git", "publish components", "publish baselines", "check", "build",
                          "dev", "native", "native", "native", "build"], recorder.commands)
        self.assertEqual(["status", "status", "commit", "push"], recorder.git_calls)
        self.assertEqual("Follow-through for 2.9.35 is complete", said[-1])

    def test_the_reactor_takes_the_jobs_and_workers_given(self):
        frontends = follow_through_steps(3, 12)[-1]
        self.assertEqual(
            ("build", "--jobs", "3", "--workers", "12", "frontends", "--no-ui-review"),
            frontends.arguments,
        )
        self.assertEqual(("build", "frontends", "--no-ui-review"), follow_through_steps()[-1].arguments)
        self.assertEqual(
            ("build", "--jobs", "3", "--workers", "12", "frontends"),
            follow_through_steps(3, 12, ui_review=True)[-1].arguments,
        )

    def test_a_failed_step_stops_the_rest_and_names_where_to_resume(self):
        recorder = Recorder(codes={"native": 1})
        code, said = follow(recorder, start="services")
        self.assertEqual(1, code)
        self.assertEqual("native", recorder.commands[-1])
        self.assertIn("cedarcli release follow-through --from services", said[-1])

    def test_stale_contracts_are_reported_without_stopping(self):
        recorder = Recorder(codes={"check": 1})
        code, said = follow(recorder)
        self.assertEqual(0, code)
        self.assertTrue(any("contracts reported findings" in line for line in said))

    def test_resuming_starts_at_the_named_step(self):
        recorder = Recorder()
        self.assertEqual(0, follow(recorder, start="java")[0])
        self.assertEqual(["build", "dev", "native", "native", "native", "build"], recorder.commands)
        with self.assertRaisesRegex(ReleaseError, "no follow-through step is called 'nope'"):
            follow(Recorder(), start="nope")


class KeycloakStepTest(unittest.TestCase):

    class Commands:
        def __init__(self, codes=None):
            self.commands, self.codes = [], codes or {}

        def run(self, arguments, capture=False):
            self.commands.append(" ".join(arguments))
            return self.codes.get(" ".join(arguments), 0)

        def git(self, directory, *arguments):
            return ""

    def keycloak(self, keycloak=None, codes=None):
        commands, said = self.Commands(codes), []
        steps = [step for step in follow_through_steps() if step.name == "keycloak"]
        code = run_follow_through(Path("/home"), "2.9.38", steps, run=commands.run, git=commands.git,
                                  say=said.append, keycloak=keycloak or Keycloak())
        return code, commands.commands, said

    def test_the_listener_is_installed_before_keycloak_restarts_and_the_services_after(self):
        names = [step.name for step in follow_through_steps()]
        self.assertLess(names.index("java"), names.index("keycloak"))
        self.assertLess(names.index("keycloak"), names.index("services"))
        code, commands, _ = self.keycloak()
        self.assertEqual(0, code)
        self.assertEqual(["dev copy-keycloak-listener", "native stop keycloak", "native start keycloak"],
                         commands)

    def test_a_keycloak_that_does_not_stop_is_not_started_again(self):
        code, commands, said = self.keycloak(Keycloak(stops=False))
        self.assertEqual(1, code)
        self.assertNotIn("native start keycloak", commands)
        self.assertIn("still holds port 8080", said[-2])
        self.assertIn("--from keycloak", said[-1])

    def test_the_services_wait_until_the_realm_answers(self):
        code, _, said = self.keycloak(Keycloak(starts=False))
        self.assertEqual(1, code)
        self.assertIn("did not answer within 300s", said[-2])

    def test_a_failed_listener_install_stops_before_keycloak_is_touched(self):
        code, commands, _ = self.keycloak(codes={"dev copy-keycloak-listener": 1})
        self.assertEqual(1, code)
        self.assertEqual(["dev copy-keycloak-listener"], commands)


class KeycloakWaitTest(unittest.TestCase):

    def test_the_wait_gives_up_at_its_deadline(self):
        from org.metadatacenter.release_support.follow_through import KeycloakWait
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        wait = KeycloakWait(port=1, start_seconds=5, sleeper=sleep, clock=lambda: now[0])
        with patch.object(wait, "_realm_answers", return_value=False):
            self.assertFalse(wait.ready())
        self.assertEqual(5.0, now[0])
        answers = iter([False, False, True])
        with patch.object(wait, "_realm_answers", side_effect=lambda: next(answers)):
            now[0] = 0.0
            self.assertTrue(wait.ready())
        self.assertEqual(2.0, now[0])

    def test_a_realm_that_drops_the_connection_has_not_answered(self):
        from org.metadatacenter.release_support.follow_through import KeycloakWait
        for error in (http.client.RemoteDisconnected("closed"), http.client.BadStatusLine("?"),
                      ConnectionRefusedError()):
            with self.subTest(error=type(error).__name__), \
                    patch("urllib.request.urlopen", side_effect=error):
                self.assertFalse(KeycloakWait()._realm_answers())


class BaselineStepTest(unittest.TestCase):

    def test_someone_else_s_edit_to_the_baselines_is_refused_before_the_refresh(self):
        recorder = Recorder(dirty_before=True)
        code, said = follow(recorder, start="baselines")
        self.assertEqual(1, code)
        self.assertNotIn("publish baselines", recorder.commands)
        self.assertTrue(any("not this command's" in line for line in said))

    def test_a_moved_advisory_count_stops_before_the_commit(self):
        moved = REFRESHED.replace("counts 0/0/0/0 -> 0/0/0/0", "counts 0/0/0/0 -> 0/1/0/0")
        recorder = Recorder(refresh=moved)
        code, said = follow(recorder, start="baselines")
        self.assertEqual(1, code)
        self.assertNotIn("commit", recorder.git_calls)
        self.assertTrue(any("cedar-workspace:package-lock.json 0/0/0/0 -> 0/1/0/0" in line
                            for line in said))

    def test_nothing_is_committed_when_no_baseline_changed(self):
        recorder = Recorder(dirty_after=False)
        self.assertEqual(0, follow(recorder, start="baselines")[0])
        self.assertNotIn("commit", recorder.git_calls)

    def test_a_refresh_an_earlier_attempt_could_not_push_is_pushed_on_the_retry(self):
        class Stranded(Recorder):
            pushed = False

            def git(self, directory, *arguments):
                super().git(directory, *arguments)
                if arguments[0] == "push" and not self.pushed:
                    self.pushed = True
                    raise ReleaseError("git push --quiet failed: connection reset")
                return "c" * 40 if arguments[0] == "rev-list" else (
                    f" M {BASELINES}" if arguments[0] == "status" and self.dirty() else "")

            def dirty(self):
                return self.git_calls.count("status") == 2

        recorder = Stranded(dirty_before=False, dirty_after=True)
        recorder.status = iter([False] * 4)
        code, said = follow(recorder)
        self.assertEqual(1, code)
        self.assertIn("connection reset", said[-2])
        self.assertIn("cedarcli release follow-through --from baselines", said[-1])

        code, said = follow(recorder, start="baselines")
        self.assertEqual(0, code)
        self.assertEqual(["status", "status", "commit", "push", "status", "status", "rev-list", "push"],
                         recorder.git_calls)
        self.assertTrue(any("earlier attempt" in line for line in said))

    def test_a_captured_command_shows_its_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            cli = Path(directory) / "cedar-cli" / "cli.sh"
            cli.parent.mkdir()
            cli.write_text("echo listed; echo refused >&2; exit 3\n")
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                self.assertEqual((3, "listed\n"), _cli_runner(directory)(["publish"], capture=True))
        self.assertEqual(("listed\n", "refused\n"), (stdout.getvalue(), stderr.getvalue()))

    def test_only_moved_counts_are_reported(self):
        self.assertEqual([], baseline_count_changes(REFRESHED))


class FollowThroughCommandTest(unittest.TestCase):

    def test_the_dry_run_lists_the_steps_and_runs_none(self):
        with patch.object(release_train, "run_follow_through") as run:
            result = CliRunner().invoke(release_train.app, ["follow-through", "--dry-run"])
        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn("1. pull:", result.output)
        self.assertIn("8. frontends:", result.output)
        run.assert_not_called()

    def test_a_release_that_is_not_accepted_is_refused(self):
        class State:
            def read_current(self):
                return {"conclusion": "abandoned"}

            def read_current_manifest(self):
                return {"releaseVersion": "2.9.35"}, Path("/x")

        with patch.object(release_train, "ReleaseState", State), \
             patch.object(release_train, "run_follow_through") as run:
            result = CliRunner().invoke(release_train.app, ["follow-through"],
                                        env={"CEDAR_HOME": "/tmp"})
        self.assertEqual(1, result.exit_code)
        self.assertIn("not accepted", result.output)
        run.assert_not_called()
