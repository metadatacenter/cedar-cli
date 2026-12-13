from contextlib import ExitStack
from contextlib import redirect_stdout
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner
from org.metadatacenter import build, cee_demos, check, design_tokens
from org.metadatacenter.frontend_inventory import inventory
from org.metadatacenter.util.GlobalContext import GlobalContext
from org.metadatacenter.util.InvocationContext import InvocationContext, use_context


class DesignTokensCommandTest(unittest.TestCase):
    @patch('org.metadatacenter.design_tokens.check_design_tokens', return_value=1)
    def test_command_preserves_failure_and_options(self, run):
        result = CliRunner().invoke(check.app, ['design-tokens', '--strict', '--json', '--repo', 'cedar-embeddable-designer'])
        self.assertEqual(1, result.exit_code)
        run.assert_called_once_with(repos=['cedar-embeddable-designer'], strict=True, json_output=True,
                                    show_all=False, init_baseline=False, prune_baseline=False, sync_surfaces=False, surface_inventory=None, runtime=False)

    @patch('org.metadatacenter.design_tokens.check_design_tokens', return_value=1)
    def test_runtime_freshness_option_preserves_strict_failure(self, run):
        result = CliRunner().invoke(check.app, ['design-tokens', '--runtime', '--strict', '--json'])
        self.assertEqual(1, result.exit_code)
        self.assertTrue(run.call_args.kwargs['runtime'])

    @patch('org.metadatacenter.design_tokens.subprocess.run')
    def test_runtime_refuses_write_options_before_invocation(self, run):
        with tempfile.TemporaryDirectory() as root, patch.object(design_tokens.Util, 'cedar_home', root):
            path = Path(root) / 'cedar-design-tokens/tools/check_adoption.py'
            path.parent.mkdir(parents=True)
            path.touch()
            self.assertEqual(2, design_tokens.check_design_tokens(runtime=True, sync_surfaces=True))
            run.assert_not_called()

    @patch('org.metadatacenter.design_token_runtime.inspect_runtime', return_value={'state': 'stale'})
    @patch('org.metadatacenter.design_tokens.subprocess.run')
    def test_runtime_json_keeps_source_and_runtime_verdicts_separate(self, run, runtime):
        with tempfile.TemporaryDirectory() as root, patch.object(design_tokens.Util, 'cedar_home', root):
            path = Path(root) / 'cedar-design-tokens/tools/check_adoption.py'
            path.parent.mkdir(parents=True)
            path.touch()
            run.return_value.returncode = 0
            run.return_value.stdout = '{"reports": [], "errors": []}'
            run.return_value.stderr = ''
            for strict, expected in [(False, 0), (True, 1)]:
                output = io.StringIO()
                with redirect_stdout(output):
                    result = design_tokens.check_design_tokens(runtime=True, json_output=True, strict=strict)
                self.assertEqual(expected, result)
                self.assertEqual({'reports': [], 'errors': [], 'runtime': {'state': 'stale'}}, json.loads(output.getvalue()))

    @patch('org.metadatacenter.design_tokens.check_design_tokens', return_value=0)
    def test_surface_options_reach_shared_checker(self, run):
        result = CliRunner().invoke(check.app, ['design-tokens', '--sync-surfaces', '--surface-inventory', '/tmp/inventory.md'])
        self.assertEqual(0, result.exit_code)
        self.assertTrue(run.call_args.kwargs['sync_surfaces'])
        self.assertEqual('/tmp/inventory.md', run.call_args.kwargs['surface_inventory'])

    def test_missing_tool_is_not_success(self):
        with tempfile.TemporaryDirectory() as root, patch.object(design_tokens.Util, 'cedar_home', root):
            self.assertEqual(2, design_tokens.check_design_tokens())

    @patch('org.metadatacenter.design_tokens.subprocess.run')
    def test_invokes_shared_checker_without_a_shell(self, run):
        with tempfile.TemporaryDirectory() as root, patch.object(design_tokens.Util, 'cedar_home', root):
            path = Path(root) / 'cedar-design-tokens/tools/check_adoption.py'
            path.parent.mkdir(parents=True)
            path.touch()
            run.return_value.returncode = 2
            self.assertEqual(2, design_tokens.check_design_tokens(repos=['cedar-embeddable-designer'], prune_baseline=True))
            args = run.call_args.args[0]
            self.assertIn(str(path), args)
            self.assertEqual(['--repo', 'cedar-embeddable-designer', '--prune-baseline'], args[-3:])
            design_tokens.check_design_tokens(strict=True, source_consumers=['cedar-workspace'])
            self.assertIn('--strict', run.call_args.args[0])
            self.assertEqual(['--source-consumer', 'cedar-workspace'], run.call_args.args[0][-3:-1])


    @patch('org.metadatacenter.design_tokens.subprocess.run')
    def test_a_relative_surface_inventory_lands_where_the_caller_stands(self, run):
        with tempfile.TemporaryDirectory() as root, patch.object(design_tokens.Util, 'cedar_home', root), \
                patch.dict('os.environ', {'CEDAR_CLI_CALLER_DIR': '/work/here'}):
            path = Path(root) / 'cedar-design-tokens/tools/check_adoption.py'
            path.parent.mkdir(parents=True)
            path.touch()
            run.return_value.returncode = 0
            design_tokens.check_design_tokens(surface_inventory='ui-surfaces.md')
            self.assertEqual(['--surface-inventory', '/work/here/ui-surfaces.md'], run.call_args.args[0][-2:])
            design_tokens.check_design_tokens(surface_inventory='/elsewhere/ui-surfaces.md')
            self.assertEqual(['--surface-inventory', '/elsewhere/ui-surfaces.md'], run.call_args.args[0][-2:])


class ReactorTokenGateTest(unittest.TestCase):
    """The same style policy checks the dependency source each workflow actually uses."""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(use_context(InvocationContext(environment=dict(os.environ))))
        home = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.object(build.Util, 'cedar_home', home))
        recipes = inventory()
        stack.enter_context(patch('org.metadatacenter.frontend_inventory.inventory', return_value=recipes))
        GlobalContext.init_task_operators()
        self.runner = CliRunner()

    def test_a_failing_check_stops_the_reactor_before_any_build_work(self):
        with patch.object(build, 'check_design_tokens', return_value=1) as gate, \
                patch('org.metadatacenter.backend_freshness.settle_backend', return_value=0), \
                patch.object(build, 'execute_build') as execute:
            result = self.runner.invoke(build.app, ['frontends'])
        self.assertEqual(1, result.exit_code)
        self.assertEqual(True, gate.call_args.kwargs['strict'])
        self.assertIn('cedar-workspace', gate.call_args.kwargs['source_consumers'])
        self.assertIn('cedar-embeddable-editor', gate.call_args.kwargs['source_consumers'])
        self.assertNotIn('mcp/cedar-cee-mcp', gate.call_args.kwargs['source_consumers'])
        execute.assert_not_called()

    def test_a_passing_check_lets_the_reactor_build(self):
        with patch.object(build, 'check_design_tokens', return_value=0), \
                patch('org.metadatacenter.backend_freshness.settle_backend', return_value=0), \
                patch.object(build, 'execute_build', side_effect=SystemExit(9)) as execute:
            result = self.runner.invoke(build.app, ['frontends'])
        self.assertEqual(9, result.exit_code)
        execute.assert_called_once()

    def test_build_all_checks_only_when_it_verifies(self):
        with patch.object(build, 'check_design_tokens', return_value=0) as gate, \
                patch.object(build, 'execute_build', return_value={}), \
                patch.object(build, 'report_coverage'), \
                patch.object(cee_demos, 'check_selection'):
            self.assertEqual(0, self.runner.invoke(build.app, ['all']).exit_code)
            self.assertEqual(True, gate.call_args.kwargs['strict'])
            self.assertIn('cedar-workspace', gate.call_args.kwargs['source_consumers'])
            gate.reset_mock()
            self.assertEqual(0, self.runner.invoke(build.app, ['all', '--skip-tests']).exit_code)
            gate.assert_not_called()

    def test_a_plan_without_the_token_producer_cannot_claim_source_resolution(self):
        from types import SimpleNamespace
        module = SimpleNamespace(surfaces=lambda config: [
            {'repository': 'cedar-workspace', 'reactorName': 'cedar-workspace'}])
        with patch('org.metadatacenter.frontend_inventory.inventory', return_value=(module, {})), \
                patch.object(build, 'check_design_tokens', return_value=0) as gate:
            build.require_design_token_adoption(True, False, False)
        gate.assert_called_once_with(strict=True, source_consumers=[])

    def test_a_dry_run_does_not_check(self):
        with patch.object(build, 'check_design_tokens') as gate, \
                patch('org.metadatacenter.frontend_snapshot.internal_dependencies', return_value=set()), \
                patch.object(build.plan_executor, 'execute'):
            result = self.runner.invoke(build.app, ['frontends', '--dry-run'])
        self.assertEqual(0, result.exit_code, result.output)
        gate.assert_not_called()


if __name__ == '__main__':
    unittest.main()
