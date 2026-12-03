import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from typer.testing import CliRunner
from org.metadatacenter import ui_review, test_processes

class UIReviewInventoryTest(unittest.TestCase):
    def test_inventory_is_offline_and_resolves_paths_from_the_caller(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'packet').mkdir()
            (root / 'packet/capture.json').write_text('{}')
            with patch.object(ui_review.Util, 'cedar_home', tmp), patch.object(ui_review, 'invocation_environment', return_value={'CEDAR_CLI_CALLER_DIR': tmp}), patch.object(ui_review, '_invoke', return_value=0) as invoke:
                self.assertEqual(ui_review.run_inventory(captures=['packet'], output='inventory.json'), 0)
                command = invoke.call_args.args[0]
                self.assertIn('--capture=' + str(root / 'packet'), command)
                self.assertIn('--out=' + str(root / 'inventory.json'), command)
                self.assertNotIn('--capture', command)
                self.assertEqual(invoke.call_args.kwargs['env']['CEDAR_HOME'], str(root))
                with self.assertRaisesRegex(ValueError, 'no capture manifest'):
                    ui_review.run_inventory(captures=['missing'])
    def test_command_can_inventory_without_captures_and_reports_missing_evidence(self):
        with patch.object(ui_review, 'run_inventory', return_value=0) as run:
            result = CliRunner().invoke(test_processes.app, ['ui-review-inventory'])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertEqual(run.call_args.kwargs['captures'], [])
        with patch.object(ui_review, 'run_inventory', side_effect=ValueError('no capture manifest')):
            result = CliRunner().invoke(test_processes.app, ['ui-review-inventory', '--capture', 'missing'])
            self.assertEqual(result.exit_code, 2)
            self.assertIn('no capture manifest', result.output)
