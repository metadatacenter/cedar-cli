from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from org.metadatacenter.build_diagnostics import retain_failure, prune_failures

class DiagnosticRetentionTest(unittest.TestCase):
    def test_named_failures_survive_a_budget_filled_by_browser_scratch_recordings(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory); work = home / 'work'
            evidence = {
                'browser/test-results/.playwright-artifacts-0/traces/passed.trace': 'x' * 60,
                'browser/test-results/read-only-firefox/error-context.md': 'failure',
                'browser/test-results/read-only-firefox/test-failed-1.png': 'screenshot',
                'browser/test-results/read-only-firefox/trace.zip': 'trace',
                'coverage/report.json': 'x' * 60,
            }
            for name, contents in evidence.items():
                path = work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(contents)
            log = home / 'build-state/.cedar-build-commands.log'
            log.parent.mkdir()
            log.write_text('command')
            bundle = retain_failure(work, home, limit=70, command_log=log, scope=home)
            record = json.loads((bundle / 'manifest.json').read_text())
            expected = [name for name in evidence if 'read-only-firefox' in name]
            self.assertTrue(set(expected).issubset(record['files']))
            for name in expected:
                self.assertEqual(evidence[name], (bundle / name).read_text())
            self.assertEqual('.cedar-build-commands.log', record['files'][0])
            self.assertEqual('command', (bundle / '.cedar-build-commands.log').read_text())
            self.assertLessEqual(record['bytes'], 70)
            self.assertIn('browser/test-results/.playwright-artifacts-0/traces/passed.trace',
                          record['omittedForSize'])
            self.assertIn('coverage/report.json', record['omittedForSize'])

    def test_a_file_that_goes_away_costs_only_itself(self):
        import shutil
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory); work = home / 'work'
            for name in ('a.xml', 'b.xml', 'c.xml'):
                path = work / 'test-reports' / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(name)
            copy = shutil.copyfile

            def vanish(source, target):
                if source.name == 'b.xml':
                    Path(target).write_text('part of it')
                    raise FileNotFoundError(2, 'No such file or directory')
                return copy(source, target)
            with patch('org.metadatacenter.build_diagnostics.shutil.copyfile', side_effect=vanish):
                bundle = retain_failure(work, home, scope=home)
            record = json.loads((bundle / 'manifest.json').read_text())
            self.assertEqual(['test-reports/a.xml', 'test-reports/c.xml'], record['files'])
            self.assertEqual([{'path': 'test-reports/b.xml', 'error': 'No such file or directory'}],
                             record['unreadable'])
            self.assertFalse((bundle / 'test-reports/b.xml').exists())
            self.assertEqual(1, len(prune_failures(home)))

    def test_a_manifest_that_is_not_an_object_is_left_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / '.cedar/build-reports/failures/20260101T000000Z-12345678'
            bundle.mkdir(parents=True)
            (bundle / 'manifest.json').write_text('[]')
            self.assertEqual([], prune_failures(directory, days=0, apply=True))
            self.assertTrue(bundle.exists())

    def test_preview_then_apply_preserves_recent_unknown_and_symlinked_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory); work = home/'work'; work.mkdir()
            old = retain_failure(work, home); recent = retain_failure(work, home)
            manifest = old/'manifest.json'; record = json.loads(manifest.read_text())
            record['createdAt'] = (datetime.now(timezone.utc)-timedelta(days=30)).isoformat()
            manifest.write_text(json.dumps(record))
            root = old.parent; (root/'unrecognized').mkdir()
            (root/'20000101T000000Z-12345678').mkdir()  # interrupted capture, no manifest
            (root/'20000101T000000Z-87654321').symlink_to(work, target_is_directory=True)
            rows = prune_failures(home)
            self.assertEqual(1, sum(row['action']=='would remove' for row in rows))
            self.assertTrue(old.exists())
            prune_failures(home, apply=True)
            self.assertFalse(old.exists()); self.assertTrue(recent.exists())
            self.assertTrue(work.exists()); self.assertTrue((root/'unrecognized').exists())
            self.assertTrue((root/'20000101T000000Z-12345678').exists())

    def test_budget_and_symlink_root(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory); work = home/'work'; work.mkdir()
            bundle = retain_failure(work, home)
            rows = prune_failures(home, max_bytes=0)
            self.assertEqual('would remove', rows[0]['action'])
            self.assertEqual('budget', rows[0]['reason'])
            root = bundle.parent; moved = root.with_name('saved'); root.rename(moved)
            root.symlink_to(moved, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'symlinked'):
                prune_failures(home, apply=True)
            self.assertTrue(moved.exists())


class NpmDebugLogRetentionTest(unittest.TestCase):
    """npm writes its debug logs into its cache, beside the workspace rather than inside it."""

    def test_npm_logs_are_kept_first_and_symlinks_are_not_followed(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory); work = home/'work'; logs = home/'npm-cache'/'_logs'
            (work/'coverage').mkdir(parents=True); logs.mkdir(parents=True)
            (work/'coverage'/'summary.json').write_text('x' * 64)
            (logs/'2026-10-05T02_48_57_158Z-debug-0.log').write_text('21 verbose reify failed optional dependency\n')
            (logs/'linked.log').symlink_to(work/'coverage'/'summary.json')
            bundle = retain_failure(work, home, npm_logs=logs, limit=60, scope=home)
            files = json.loads((bundle/'manifest.json').read_text())
            self.assertEqual(['npm-logs/2026-10-05T02_48_57_158Z-debug-0.log'], files['files'])
            self.assertEqual(['coverage/summary.json'], files['omittedForSize'])
            self.assertIn('failed optional dependency',
                          (bundle/'npm-logs'/'2026-10-05T02_48_57_158Z-debug-0.log').read_text())

    def test_only_a_workspace_inside_the_builds_own_directory_is_swept(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory); build = home/'build-1'; shared = home/'tmp'
            for root in (build/'copy', shared):
                (root/'surefire-reports').mkdir(parents=True)
                (root/'surefire-reports'/'TEST-other.xml').write_text('<testsuite/>')
            own = json.loads((retain_failure(build/'copy', home, scope=build)/'manifest.json').read_text())
            # A workspace outside the build's own directory, such as /tmp, holds other sessions' files.
            other = json.loads((retain_failure(shared, home, scope=build)/'manifest.json').read_text())
            unscoped = json.loads((retain_failure(shared, home)/'manifest.json').read_text())
        self.assertEqual((True, ['surefire-reports/TEST-other.xml']), (own['workspaceSwept'], own['files']))
        self.assertEqual((False, []), (other['workspaceSwept'], other['files']))
        self.assertEqual((False, []), (unscoped['workspaceSwept'], unscoped['files']))

    def test_an_absent_log_directory_changes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory); work = home/'work'; work.mkdir()
            for logs in (None, home/'missing'):
                bundle = retain_failure(work, home, npm_logs=logs)
                self.assertEqual([], json.loads((bundle/'manifest.json').read_text())['files'])
