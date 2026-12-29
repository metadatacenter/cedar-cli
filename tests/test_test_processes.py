import signal
import unittest
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from org.metadatacenter import test_processes
from org.metadatacenter.util import BuildSafety
from org.metadatacenter.util.BuildSafety import EmbeddedMongoProcess
from org.metadatacenter.util.InvocationContext import InvocationContext, use_context


class TestProcessCommandsTest(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        self.process = EmbeddedMongoProcess(
            42,
            Path("/Users/test/.embedmongo/5.0/mongod"),
            ("127.0.0.1:42317",),
            5120,
        )

    @patch.object(test_processes, "embedded_mongo_processes")
    def test_status_reports_the_exact_process_and_listener(self, inventory):
        inventory.return_value = [self.process]

        result = self.runner.invoke(test_processes.app, ["status"])

        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn("PID 42", result.output)
        self.assertIn(".embedmongo/5.0/mongod", result.output)
        self.assertIn("127.0.0.1:42317", result.output)

    @patch.object(test_processes, "run_smoke", return_value=0)
    def test_e2e_forwards_only_valid_rest_worker_counts(self, smoke):
        result = self.runner.invoke(test_processes.app, ["e2e", "--rest-workers", "4"])
        self.assertEqual(0, result.exit_code, result.output)
        smoke.assert_called_once_with(rest_workers=4, split_lanes=None, split_timeout_cap=None, train=None, train_state=None)
        smoke.reset_mock()
        for value in ("0", "5", "invalid"):
            result = self.runner.invoke(test_processes.app, ["e2e", "--rest-workers", value])
            self.assertEqual(2, result.exit_code, result.output)
        smoke.assert_not_called()

    @patch.object(test_processes, "run_smoke", return_value=0)
    def test_e2e_forwards_only_valid_split_lane_counts(self, smoke):
        result = self.runner.invoke(test_processes.app, ["e2e", "--split-lanes", "1", "--rest-workers", "4"])
        self.assertEqual(0, result.exit_code, result.output)
        smoke.assert_called_once_with(rest_workers=4, split_lanes=1, split_timeout_cap=None, train=None, train_state=None)
        smoke.reset_mock()
        result = self.runner.invoke(test_processes.app, ["e2e"])
        self.assertEqual(0, result.exit_code, result.output)
        smoke.assert_called_once_with(rest_workers=None, split_lanes=None, split_timeout_cap=None, train=None, train_state=None)
        smoke.reset_mock()
        for value in ("0", "11", "invalid"):
            result = self.runner.invoke(test_processes.app, ["e2e", "--split-lanes", value])
            self.assertEqual(2, result.exit_code, result.output)
        smoke.assert_not_called()

    @patch.object(test_processes, "run_smoke", return_value=0)
    def test_e2e_forwards_only_valid_split_timeout_caps(self, smoke):
        result = self.runner.invoke(test_processes.app, ["e2e", "--split-timeout-cap", "600"])
        self.assertEqual(0, result.exit_code, result.output)
        smoke.assert_called_once_with(rest_workers=None, split_lanes=None, split_timeout_cap=600, train=None, train_state=None)
        smoke.reset_mock()
        for value in ("59", "7201", "1.5", "invalid"):
            result = self.runner.invoke(test_processes.app, ["e2e", "--split-timeout-cap", value])
            self.assertEqual(2, result.exit_code, result.output)
        smoke.assert_not_called()

    @patch.object(test_processes, "run_smoke", return_value=0)
    def test_e2e_forwards_a_train_only_with_its_state(self, smoke):
        train = "2.9.40-dev.20261122.1200"
        result = self.runner.invoke(test_processes.app, ["e2e", "--train", train, "--train-state", "/state"])
        self.assertEqual(0, result.exit_code, result.output)
        smoke.assert_called_once_with(rest_workers=None, split_lanes=None, split_timeout_cap=None,
                                      train=train, train_state=Path("/state").resolve())
        smoke.reset_mock()
        for arguments in (["--train", train], ["--train-state", "/state"]):
            result = self.runner.invoke(test_processes.app, ["e2e", *arguments])
            self.assertEqual(2, result.exit_code, result.output)
        smoke.assert_not_called()

    @patch.object(test_processes, "run_smoke", return_value=0)
    def test_e2e_reads_a_relative_train_state_from_the_caller_s_directory(self, smoke):
        context = InvocationContext(environment={"CEDAR_CLI_CALLER_DIR": "/elsewhere/work"})
        with use_context(context):
            result = self.runner.invoke(test_processes.app, ["e2e", "--train", "2.9.40-dev.20261122.1200",
                                                             "--train-state", "../state"])
        self.assertEqual(0, result.exit_code, result.output)
        self.assertEqual(Path("/elsewhere/state").resolve(), smoke.call_args.kwargs["train_state"])

    def cleanup(self, listed, after_signal, *arguments, kill=None):
        """Run cleanup over the listed mongods, of which those in `after_signal` outlive the signal."""
        with patch.object(test_processes, "embedded_mongo_processes", return_value=listed), \
                patch.object(BuildSafety, "embedded_mongo_processes", side_effect=after_signal), \
                patch.object(BuildSafety.time, "monotonic", side_effect=range(0, 100, 3)), \
                patch.object(BuildSafety.time, "sleep"), \
                patch.object(BuildSafety.os, "kill", side_effect=kill) as killed:
            result = self.runner.invoke(test_processes.app, ["cleanup", *arguments])
        return result, [call.args for call in killed.call_args_list]

    def test_cleanup_sends_sigterm_only_to_orphans(self):
        orphan = EmbeddedMongoProcess(43, self.process.executable, (), 1)

        result, killed = self.cleanup([self.process, orphan], [[self.process, orphan], [self.process]])

        self.assertEqual(0, result.exit_code, result.output)
        self.assertEqual([(43, signal.SIGTERM)], killed)
        self.assertIn("Leaving PID 42", result.output)
        self.assertIn("Stopped 1 embedded Mongo test process", result.output)

    def test_cleanup_all_also_stops_mongods_that_running_tests_own(self):
        orphan = EmbeddedMongoProcess(43, self.process.executable, (), 1)

        result, killed = self.cleanup([self.process, orphan], [[self.process, orphan], []], "--all")

        self.assertEqual(0, result.exit_code, result.output)
        self.assertEqual([(42, signal.SIGTERM), (43, signal.SIGTERM)], killed)
        self.assertIn("Stopped 2 embedded Mongo test process", result.output)

    def test_cleanup_leaves_a_process_that_took_over_an_ended_mongod_s_pid(self):
        orphan = EmbeddedMongoProcess(43, self.process.executable, (), 1)
        successor = EmbeddedMongoProcess(43, Path("/Users/other/.embedmongo/7.0/mongod"), (), 1)

        for listed_again in ([], [successor]):
            with self.subTest(listed_again=listed_again):
                result, killed = self.cleanup([orphan], [listed_again])
                self.assertEqual(0, result.exit_code, result.output)
                self.assertEqual([], killed)

    def test_cleanup_reports_a_mongod_it_may_not_signal_and_one_that_ignores_the_signal(self):
        orphan = EmbeddedMongoProcess(43, self.process.executable, (), 1)

        for refusal in (PermissionError(), None):
            with self.subTest(refusal=refusal):
                result, killed = self.cleanup([orphan], [[orphan]] * 9, kill=refusal and [refusal])
                self.assertEqual(1, result.exit_code, result.output)
                self.assertEqual([(43, signal.SIGTERM)], killed)
                self.assertIn("did not stop: PID 43", " ".join(result.output.split()))


if __name__ == "__main__":
    unittest.main()
