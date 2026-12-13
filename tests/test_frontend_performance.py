import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from typer.testing import CliRunner
from org.metadatacenter import frontend_performance as perf, test_processes


class FrontendPerformanceTest(unittest.TestCase):
    def setUp(self):
        # The real resolver would run and provision Node; each test that needs it says so.
        resolver = patch.object(perf, "ToolchainResolver")
        self.resolver = resolver.start()
        self.resolver.return_value.resolve.return_value = []
        self.addCleanup(resolver.stop)

    @patch.object(perf, "run_performance", return_value=0)
    def test_explicit_command_defaults_and_plan(self, run):
        result = CliRunner().invoke(test_processes.app, ["frontend-performance", "--plan"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(run.call_args.kwargs["plan"])
        self.assertEqual(run.call_args.kwargs["samples"], 5)

    @patch.object(perf.subprocess, "run", return_value=Mock(returncode=1))
    @patch.object(perf, "invocation_environment", return_value={"CEDAR_CLI_CALLER_DIR": "/tmp/caller"})
    @patch.object(perf, "require_build_node")
    def test_reports_resolve_from_caller_and_functional_failures_propagate(self, node, environment, run):
        with patch.object(perf.Util, "cedar_home", "/tmp/cedar"):
            self.assertEqual(perf.run_performance(output="measurements", scenarios="ced-standalone-large", deployment_manifest="published.json"), 1)
        command = run.call_args.args[0]
        self.assertIn("--scenarios=ced-standalone-large", command)
        self.assertIn(f"--deployment-manifest={Path('/tmp/caller/published.json').resolve()}", command)
        self.assertIn(f"--output={Path('/tmp/caller/measurements').resolve()}", command)
        self.assertNotIn("--skip-tests", command)

    @patch.object(perf.subprocess, "run")
    def test_invalid_settings_do_not_launch_work(self, run):
        for kwargs in ({"plan":True,"check":True}, {"samples":0}, {"samples":True}, {"profiles":"unknown"}):
            with self.assertRaises(ValueError): perf.run_performance(**kwargs)
        run.assert_not_called()


    @patch.object(perf.subprocess, "run", return_value=Mock(returncode=1))
    @patch.object(perf, "invocation_environment", return_value={"CEDAR_CLI_CALLER_DIR": "/tmp/caller"})
    @patch.object(perf, "require_build_node")
    def test_paired_command_paths_and_failure_propagation(self, node, environment, run):
        with patch.object(perf.Util, "cedar_home", "/tmp/cedar"):
            result = CliRunner().invoke(test_processes.app, ["frontend-performance-paired",
                "--component", "cee", "--baseline", "before.js", "--candidate", "after.js", "--output", "report"])
        self.assertEqual(result.exit_code, 1, result.output)
        command = run.call_args.args[0]
        self.assertIn(f"--baseline={Path('/tmp/caller/before.js').resolve()}", command)
        self.assertIn(f"--candidate={Path('/tmp/caller/after.js').resolve()}", command)
        self.assertIn(f"--output={Path('/tmp/caller/report').resolve()}", command)
        self.assertIn("--samples=5", command)

    @patch.object(perf.subprocess, "run")
    def test_paired_invalid_component_never_launches(self, run):
        with self.assertRaises(ValueError):
            perf.run_paired(component="legacy", baseline="a", candidate="b", output="c")
        run.assert_not_called()

    @patch.object(perf.subprocess, "run", return_value=Mock(returncode=0))
    @patch.object(perf, "invocation_environment", return_value={"PATH": "/opt/homebrew/bin"})
    @patch.object(perf, "require_build_node")
    def test_paired_and_full_runs_take_the_pinned_node_first(self, node, environment, run):
        def put_pinned_node_first():
            resolved = self.resolver.call_args.args[0]
            resolved["PATH"] = "/cedar/.cedar/toolchains/node/bin:" + resolved["PATH"]
            return ["Node 24.22.1 from /cedar/.cedar/toolchains/node/bin (the shell offered 26.13.1)"]
        self.resolver.return_value.resolve.side_effect = put_pinned_node_first
        with patch.object(perf.Util, "cedar_home", "/tmp/cedar"), patch.object(perf.console, "print") as say:
            perf.run_paired(component="cee", baseline="/a.js", candidate="/b.js", output="/c")
            perf.run_performance()
        self.assertEqual(self.resolver.call_args.kwargs["tools"], ("node",))
        for call in (*node.call_args_list, *run.call_args_list):
            checked = call.args[1] if call in node.call_args_list else call.kwargs["env"]
            self.assertTrue(checked["PATH"].startswith("/cedar/.cedar/toolchains/node/bin:"))
        self.assertIn("Toolchain: Node 24.22.1", say.call_args.args[0])
        self.assertEqual(environment.return_value, {"PATH": "/opt/homebrew/bin"})

    @patch.object(perf.subprocess, "run", return_value=Mock(returncode=0))
    @patch.object(perf, "invocation_environment", return_value={})
    @patch.object(perf, "require_build_node")
    def test_plan_neither_resolves_nor_checks_node(self, node, environment, run):
        with patch.object(perf.Util, "cedar_home", "/tmp/cedar"):
            perf.run_performance(plan=True)
        self.resolver.assert_not_called()
        node.assert_not_called()
