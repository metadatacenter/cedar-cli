import errno
import json
import io
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from org.metadatacenter import task_cache, reactor_tasks


class TaskCacheTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.root = self.home / 'copy'
        self.root.mkdir()
        (self.root / 'package-lock.json').write_text('{"version":1}')
        (self.root / 'dist').mkdir()
        (self.root / 'dist/app.js').write_text('current bundle')
        self.config = {'root': str(self.root), 'directory': str(self.home / 'cache'),
                       'base': {'node': '24', 'dependencies': 'current'},
                       'locks': ['package-lock.json'],
                       'uncacheable': str(self.root / 'unstable'),
                       'tasks': {'build': {'source': {'src': 'a'}, 'outputs': ['dist']},
                                 'browser': {'source': {'tests': 'b'}, 'outputs': [], 'reads': ['dist']}}}

    def test_restores_exact_outputs_and_records_evidence(self):
        saved = task_cache.save(self.config, 'build', log='compiled')
        (self.root / 'dist/app.js').write_text('wrong')
        (self.root / 'dist/extra.js').write_text('stale')
        hit = task_cache.reuse(self.config, 'build')
        self.assertEqual(saved['key'], hit['key'])
        self.assertEqual('current bundle', (self.root / 'dist/app.js').read_text())
        self.assertFalse((self.root / 'dist/extra.js').exists())
        self.assertEqual('compiled', (self.home / 'cache' / saved['key'] / 'output.log').read_text())

    def test_bundle_tests_and_environment_each_invalidate_browser_results(self):
        task_cache.save(self.config, 'browser', {'CED_WEBKIT': '1'})
        self.assertIsNotNone(task_cache.reuse(self.config, 'browser', {'CED_WEBKIT': '1'}))
        self.assertIsNone(task_cache.reuse(self.config, 'browser', {'CED_WEBKIT': '0'}))
        (self.root / 'dist/app.js').write_text('new bundle')
        self.assertIsNone(task_cache.reuse(self.config, 'browser', {'CED_WEBKIT': '1'}))
        (self.root / 'dist/app.js').write_text('current bundle')
        self.config['tasks']['browser']['source']['tests'] = 'changed test'
        self.assertIsNone(task_cache.reuse(self.config, 'browser', {'CED_WEBKIT': '1'}))

    def test_outputs_keep_every_mode_they_were_recorded_with(self):
        # A umask of 0002 writes 0o664, and some tools write 0o444. The tar filter alters both.
        modes = {'group.js': 0o664, 'read-only.js': 0o444, 'tool': 0o775, 'private.js': 0o600}
        for name, mode in modes.items():
            (self.root / 'dist' / name).write_text(name)
            (self.root / 'dist' / name).chmod(mode)
        task_cache.save(self.config, 'build')
        shutil.rmtree(self.root / 'dist')
        self.assertIsNotNone(task_cache.reuse(self.config, 'build'))
        for name, mode in modes.items():
            self.assertEqual(mode, (self.root / 'dist' / name).stat().st_mode & 0o777, name)

    @unittest.skipUnless(hasattr(tarfile, 'data_filter'), 'restores links only through the tar filter')
    def test_links_among_the_outputs_are_restored_as_links(self):
        (self.root / 'dist/app.js').chmod(0o664)
        os.link(self.root / 'dist/app.js', self.root / 'dist/same-file.js')
        (self.root / 'dist/link.js').symlink_to('app.js')
        task_cache.save(self.config, 'build')
        shutil.rmtree(self.root / 'dist')
        self.assertIsNotNone(task_cache.reuse(self.config, 'build'))
        self.assertEqual(0o664, (self.root / 'dist/same-file.js').stat().st_mode & 0o777)
        self.assertEqual('app.js', os.readlink(self.root / 'dist/link.js'))

    def test_an_output_that_is_a_link_to_a_directory_is_replaced_and_its_target_kept(self):
        task_cache.save(self.config, 'build')
        (self.root / 'dist').rename(self.root / 'elsewhere')
        (self.root / 'elsewhere/app.js').write_text('not an output')
        (self.root / 'dist').symlink_to('elsewhere')
        self.assertIsNotNone(task_cache.reuse(self.config, 'build'))
        self.assertFalse((self.root / 'dist').is_symlink())
        self.assertEqual('current bundle', (self.root / 'dist/app.js').read_text())
        self.assertEqual('not an output', (self.root / 'elsewhere/app.js').read_text())

    def test_outputs_are_restored_together_or_not_at_all(self):
        self.config['tasks']['build']['outputs'] = ['dist', 'types', 'manifest.json']
        (self.root / 'types').mkdir()
        (self.root / 'types/app.d.ts').write_text('declared')
        (self.root / 'manifest.json').write_text('{}')
        task_cache.save(self.config, 'build')
        (self.root / 'dist/app.js').write_text('working bundle')
        (self.root / 'types/app.d.ts').write_text('working types')
        (self.root / 'manifest.json').unlink()
        move = shutil.move

        def fail_on_manifest(source, target):
            if Path(target) == self.root / 'manifest.json':
                raise OSError('disk full')
            return move(source, target)
        with patch.object(task_cache.shutil, 'move', side_effect=fail_on_manifest):
            self.assertIsNone(task_cache.reuse(self.config, 'build'))
        self.assertEqual('working bundle', (self.root / 'dist/app.js').read_text())
        self.assertEqual('working types', (self.root / 'types/app.d.ts').read_text())
        self.assertFalse((self.root / 'manifest.json').exists())
        self.assertIsNotNone(task_cache.reuse(self.config, 'build'))
        self.assertEqual('declared', (self.root / 'types/app.d.ts').read_text())

    def across_file_systems(self, fail=lambda source, target: False):
        """Refuse a rename out of the pending directory, as the kernel does between file systems."""
        rename = os.rename

        def crossing(source, target):
            if fail(Path(source), Path(target)):
                raise OSError(errno.EIO, 'failed')
            if (self.root / '.pending' in Path(source).parents) != (self.root / '.pending' in Path(target).parents):
                raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))
            return rename(source, target)
        return patch.object(task_cache.os, 'rename', side_effect=crossing)

    def test_a_result_is_published_to_a_store_on_another_file_system(self):
        self.config['writeDirectory'] = str(self.root / '.pending')
        store = {k: v for k, v in self.config.items() if k != 'writeDirectory'}
        first = task_cache.save(self.config, 'build', log='first')
        with self.across_file_systems():
            task_cache.publish(self.config)
            self.assertIsNotNone(task_cache.reuse(store, 'build'))
            task_cache.save(self.config, 'build', log='second')
            task_cache.publish(self.config)
        entry = self.home / 'cache' / first['key']
        self.assertEqual('second', (entry / 'output.log').read_text())
        self.assertEqual([entry], list((self.home / 'cache').iterdir()))

    def test_a_failed_publication_keeps_the_entry_it_would_have_replaced(self):
        self.config['writeDirectory'] = str(self.root / '.pending')
        store = {k: v for k, v in self.config.items() if k != 'writeDirectory'}
        saved = task_cache.save(store, 'build', log='kept')
        task_cache.save(self.config, 'build', log='lost')
        entry = self.home / 'cache' / saved['key']
        with self.across_file_systems(lambda source, target: source.name.startswith('incoming-')):
            with self.assertRaises(OSError):
                task_cache.publish(self.config)
        self.assertEqual('kept', (entry / 'output.log').read_text())
        self.assertEqual([entry], list((self.home / 'cache').iterdir()))
        self.assertIsNotNone(task_cache.reuse(store, 'build'))

    def test_restore_without_tarfile_filters_preserves_contents_and_executable_mode(self):
        output = self.root / 'dist/app.js'
        output.chmod(0o755)
        task_cache.save(self.config, 'build')
        output.write_text('stale')
        output.chmod(0o644)
        with patch.object(tarfile, 'data_filter', None, create=True):
            self.assertIsNotNone(task_cache.reuse(self.config, 'build'))
        self.assertEqual('current bundle', output.read_text())
        self.assertEqual(0o755, output.stat().st_mode & 0o777)

    def test_restore_without_tarfile_filters_rejects_escapes_links_and_devices(self):
        for name, kind in [('../outside', tarfile.REGTYPE), ('/absolute', tarfile.REGTYPE),
                           ('dist/link', tarfile.SYMTYPE), ('dist/link', tarfile.LNKTYPE),
                           ('dist/device', tarfile.CHRTYPE), ('dist/pipe', tarfile.FIFOTYPE)]:
            with self.subTest(name=name, kind=kind):
                data = io.BytesIO()
                with tarfile.open(fileobj=data, mode='w') as bundle:
                    # Reject the complete archive before writing even an earlier valid entry.
                    bundle.addfile(tarfile.TarInfo('valid'))
                    member = tarfile.TarInfo(name)
                    member.type = kind
                    member.linkname = '../outside'
                    bundle.addfile(member)
                data.seek(0)
                with tempfile.TemporaryDirectory(dir=self.home) as directory, \
                        tarfile.open(fileobj=data) as bundle, \
                        patch.object(tarfile, 'data_filter', None, create=True):
                    with self.assertRaises(ValueError):
                        task_cache.extract_outputs(bundle, Path(directory))
                    self.assertEqual([], list(Path(directory).iterdir()))

    def test_resolved_external_lock_changes_invalidate(self):
        task_cache.save(self.config, 'build')
        (self.root / 'package-lock.json').write_text('{"version":2}')
        self.assertIsNone(task_cache.reuse(self.config, 'build'))

    def test_local_tarball_paths_are_relocatable_but_bytes_are_not_interchangeable(self):
        path = self.root / 'package-lock.json'
        path.write_text(json.dumps({'resolved': 'file:../../scratch/' + 'a' * 64 + '.tgz'}))
        task_cache.save(self.config, 'build')
        path.write_text(json.dumps({'resolved': 'file:/another/location/' + 'a' * 64 + '.tgz'}))
        self.assertIsNotNone(task_cache.reuse(self.config, 'build'))
        path.write_text(json.dumps({'resolved': 'file:/another/location/' + 'b' * 64 + '.tgz'}))
        self.assertIsNone(task_cache.reuse(self.config, 'build'))

    def test_corrupt_or_missing_archive_is_a_miss_without_destroying_current_outputs(self):
        saved = task_cache.save(self.config, 'build')
        path = self.home / 'cache' / saved['key'] / 'outputs.tar'
        path.write_bytes(b'corrupt')
        self.assertIsNone(task_cache.reuse(self.config, 'build'))
        self.assertEqual('current bundle', (self.root / 'dist/app.js').read_text())
        path.unlink()
        self.assertIsNone(task_cache.reuse(self.config, 'build'))
        task_cache.save(self.config, 'build')
        self.assertIsNotNone(task_cache.reuse(self.config, 'build'))

    def test_corrupt_result_is_a_miss(self):
        saved = task_cache.save(self.config, 'build')
        path = self.home / 'cache' / saved['key'] / 'result.json'
        for value in ['{', 'null', '[]', '{}']:
            path.write_text(value)
            self.assertIsNone(task_cache.reuse(self.config, 'build'))

    @unittest.skipUnless(shutil.which('node'), 'requires node')
    def test_javascript_gate_restores_outputs_and_rejects_retry_success(self):
        module = Path(reactor_tasks.__file__).resolve().parents[2] / 'scripts/javascript/reactor-stage-cache.mjs'
        engine = self.home / 'engine'
        engine.mkdir()
        shutil.copyfile(task_cache.__file__, engine / 'task_cache.py')
        # The real engine sits beside our operator package. Poison a stdlib name that is
        # not preloaded by newer Python versions too, so every runner proves isolation.
        (engine / 'json.py').write_text("raise RuntimeError('loaded a sibling instead of the standard library')")
        self.config.update(python=sys.executable, engine=str(engine / 'task_cache.py'))
        path = self.home / 'config.json'
        path.write_text(json.dumps(self.config))
        code = '''
import assert from 'node:assert/strict';
import { writeFileSync, readFileSync, existsSync } from 'node:fs';
const { stageCache } = await import(process.env.CACHE_MODULE);
const cache = stageCache();
const stage = { name: 'build', script: 'compile' };
assert.equal(cache.reuse(stage), false);
cache.observe(stage, 'built successfully');
cache.save(stage);
writeFileSync('dist/app.js', 'stale');
assert.equal(cache.reuse(stage), true);
assert.equal(readFileSync('dist/app.js', 'utf8'), 'current bundle');
const browser = { name: 'browser', script: 'browser-test' };
cache.observe(browser, '1 flaky\\n100 passed');
cache.save(browser);
assert.equal(cache.reuse(browser), false);
assert.ok(existsSync('unstable'));
'''
        result = subprocess.run(['node', '--input-type=module', '-e', code], cwd=self.root,
                                env={**os.environ, 'CACHE_MODULE': module.as_uri(), 'PYTHONPATH': str(engine),
                                     reactor_tasks.CONFIG: str(path)}, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'requires node')
    def test_a_gate_without_a_usable_cache_runs_every_stage(self):
        module = Path(reactor_tasks.__file__).resolve().parents[2] / 'scripts/javascript/reactor-stage-cache.mjs'
        code = """
import assert from 'node:assert/strict';
const { stageCache } = await import(process.env.CACHE_MODULE);
const cache = stageCache();
const stage = { name: 'browser', script: 'browser-test' };
cache.observe(stage, '3477 passed');
cache.save(stage);
assert.equal(cache.reuse(stage), false);
"""
        path = self.home / 'config.json'
        for content in (None, '', '{', 'null', '{}', '{"python": 3}'):
            with self.subTest(content=content):
                path.unlink(missing_ok=True)
                if content is not None:
                    path.write_text(content)
                result = subprocess.run(['node', '--input-type=module', '-e', code], cwd=self.root,
                                        env={**os.environ, 'CACHE_MODULE': module.as_uri(),
                                             reactor_tasks.CONFIG: str(path)},
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertIn('cache unavailable', result.stderr)
        result = subprocess.run(['node', '--input-type=module', '-e', code], cwd=self.root,
                                env={**{k: v for k, v in os.environ.items() if k != reactor_tasks.CONFIG},
                                     'CACHE_MODULE': module.as_uri()},
                                capture_output=True, text=True, timeout=30)
        self.assertEqual((0, ''), (result.returncode, result.stderr))

    def test_missing_outputs_cannot_be_recorded_or_used_as_inputs(self):
        (self.root / 'dist/app.js').unlink()
        (self.root / 'dist').rmdir()
        self.assertIsNone(task_cache.save(self.config, 'build'))
        self.assertIsNone(task_cache.save(self.config, 'browser'))

    @unittest.skipUnless(shutil.which('node'), 'requires node')
    def test_blocked_optional_cache_calls_time_out_and_reap_their_children(self):
        module = Path(reactor_tasks.__file__).resolve().parents[2] / 'scripts/javascript/reactor-stage-cache.mjs'
        engine = self.home / 'blocked-cache.py'
        engine.write_text("import os, pathlib, time\n"
                          "with pathlib.Path('cache-pids').open('a') as out: out.write(str(os.getpid())+'\\n')\n"
                          "time.sleep(60)\n")
        self.config.update(python=sys.executable, engine=str(engine))
        path = self.home / 'config.json'
        path.write_text(json.dumps(self.config))
        code = '''
import assert from 'node:assert/strict';
import { readFileSync, existsSync } from 'node:fs';
const { stageCache } = await import(process.env.CACHE_MODULE);
const cache = stageCache(process.env, { timeoutMs: 500 });
const stage = { name: 'browser', script: 'browser-test' };
assert.equal(cache.reuse(stage), false);
cache.observe(stage, '3477 passed');
cache.save(stage);
for (const pid of readFileSync('cache-pids', 'utf8').trim().split('\\n'))
  assert.throws(() => process.kill(Number(pid), 0), { code: 'ESRCH' });
console.log('gate can finish after the optional cache failed');
'''
        result = subprocess.run(['node', '--input-type=module', '-e', code], cwd=self.root,
                                env={**os.environ, 'CACHE_MODULE': module.as_uri(),
                                     reactor_tasks.CONFIG: str(path)}, capture_output=True, text=True, timeout=10)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn('ETIMEDOUT', result.stderr)
        self.assertIn('gate can finish', result.stdout)
        self.assertFalse((self.home / 'cache').exists())

    def test_a_flaky_success_is_not_cached_and_marks_the_repository(self):
        self.assertIsNone(task_cache.save(self.config, 'browser', log='1 flaky\n100 passed'))
        self.assertTrue(Path(self.config['uncacheable']).exists())
        self.assertIsNone(task_cache.reuse(self.config, 'browser'))

    def test_completed_stages_remain_private_until_the_source_guard_allows_publication(self):
        self.config['writeDirectory'] = str(self.root / '.pending')
        saved = task_cache.save(self.config, 'build')
        self.assertFalse((self.home / 'cache' / saved['key']).exists())
        another = {k: v for k, v in self.config.items() if k != 'writeDirectory'}
        self.assertIsNone(task_cache.reuse(another, 'build'))
        self.assertIsNotNone(task_cache.reuse(self.config, 'build'))
        task_cache.publish(self.config)
        self.assertIsNotNone(task_cache.reuse(another, 'build'))

    def test_equivalent_gate_command_reuses_only_the_identical_script_and_environment(self):
        task_cache.save(self.config, 'build')
        self.config['tasks']['package'] = {**self.config['tasks']['build'],
                                          'equivalentCommand': 'build', 'script': 'build-script'}
        self.assertIsNotNone(task_cache.reuse(self.config, 'package',
                                             {'script': 'build-script', 'environment': {}}))
        self.assertIsNone(task_cache.reuse(self.config, 'package',
                                          {'script': 'other-script', 'environment': {}}))
        self.assertIsNone(task_cache.reuse(self.config, 'package',
                                          {'script': 'build-script', 'environment': {'MODE': 'other'}}))

    def test_output_paths_cannot_escape_the_isolated_copy(self):
        for path in ['../outside', '/absolute', '.']:
            with self.subTest(path=path), self.assertRaises(ValueError):
                task_cache.safe_path(self.root, path)


@unittest.skipUnless(shutil.which('node'), 'requires node')
class GateResumeTest(unittest.TestCase):
    """The embeddable editor's own gate, resumed from the stages an earlier run passed."""

    def test_a_failure_repeats_only_the_checks_that_have_not_passed(self):
        gate = Path(__file__).resolve().parents[2] / 'cedar-embeddable-editor/scripts/test-gate.mjs'
        if not gate.is_file():
            self.skipTest('requires CEE sibling checkout')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            npm = root / 'npm'
            npm.write_text('#!' + shutil.which('node') + '\n' + """
const fs = require('node:fs');
fs.appendFileSync(process.env.STAGE_LOG, process.argv[3] + '\\n');
if (process.env.CEDAR_TASK_CACHE_CONFIG) process.exit(99); // No child may certify its parent.
process.exit(process.argv[3] === process.env.FAIL_STAGE ? 7 : 0);
""")
            npm.chmod(0o755)
            copy = root / 'copy'
            tasks = reactor_tasks.definitions(SimpleNamespace(name='cedar-embeddable-editor'))
            for spec in tasks.values():
                spec['source'] = {'src': 'a'}
                for path in [*spec['reads'], *spec['outputs']]:
                    target = copy / path
                    if Path(path).suffix:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(path)
                    else:
                        target.mkdir(parents=True, exist_ok=True)
            (copy / 'package-lock.json').write_text('{}')
            config = {'root': str(copy), 'directory': str(root / 'cache'), 'base': {}, 'locks': ['package-lock.json'],
                      'uncacheable': str(root / 'unstable'), 'tasks': tasks,
                      'python': sys.executable, 'engine': task_cache.__file__}
            path = root / 'config.json'
            module = Path(reactor_tasks.__file__).resolve().parents[2] / 'scripts/javascript/reactor-stage-cache.mjs'
            environment = {**os.environ, 'PATH': str(root) + os.pathsep + os.environ['PATH'],
                           'CEDAR_TEST_WORKERS': '1', 'STAGE_LOG': str(root / 'events'),
                           reactor_tasks.CONFIG: str(path), reactor_tasks.GATE_MODULE: module.as_uri()}
            environment.pop('CEDAR_WORKER_POOL', None)

            def run(fail=''):
                path.write_text(json.dumps(config))
                (root / 'events').write_text('')
                result = subprocess.run(['node', str(gate), 'prebuilt'], env={**environment, 'FAIL_STAGE': fail},
                                        cwd=copy, capture_output=True, text=True, timeout=60)
                return result, (root / 'events').read_text().splitlines()

            first, scripts = run('test:visual:prebuilt')
            self.assertNotEqual(0, first.returncode, first.stdout + first.stderr)
            self.assertIn('test:unit:ci', scripts, first.stdout + first.stderr)
            again, scripts = run('test:visual:prebuilt')
            self.assertNotEqual(0, again.returncode)
            self.assertEqual(['test:visual:prebuilt'], scripts)
            passed, scripts = run()
            self.assertEqual(0, passed.returncode, passed.stdout + passed.stderr)
            self.assertEqual(['test:visual:prebuilt', 'package:npm:prebuilt'], scripts)
            self.assertEqual([], run()[1])
            # A truncated record is never a pass, and nor is one kept for other source.
            for record in (root / 'cache').glob('*/result.json'):
                record.write_text('{')
            self.assertIn('test:unit:ci', run()[1])
            self.assertEqual([], run()[1])
            tasks['unit']['source'] = {'src': 'b'}
            self.assertEqual(['test:unit:ci'], run()[1])


class InputBoundariesTest(unittest.TestCase):
    def test_no_reuse_clears_an_inherited_cache(self):
        environment = {reactor_tasks.CONFIG: 'inherited', reactor_tasks.GATE_MODULE: 'inherited'}
        reactor_tasks.configure(environment, SimpleNamespace(name='cedar-workspace'),
                                None, '/unused', '/unused', '/unused')
        self.assertEqual({}, environment)

    def test_unit_edit_keeps_browser_inputs_but_source_and_shared_fixtures_remain(self):
        include = reactor_tasks.includes
        self.assertFalse(include('src/app/menu.spec.ts', 'browser', 'cedar-workspace'))
        self.assertTrue(include('src/app/menu.spec.ts', 'unit', 'cedar-workspace'))
        self.assertTrue(include('src/app/menu.ts', 'browser', 'cedar-workspace'))
        self.assertTrue(include('visual/fixtures/example.json', 'unit', 'cedar-embeddable-editor'))
        self.assertTrue(include('new-build-tool.mjs', 'browser', 'cedar-workspace'))

    def test_browser_edit_does_not_invalidate_unit_or_build(self):
        for repository in ['cedar-workspace', 'cedar-embeddable-editor', 'cedar-embeddable-designer']:
            for kind in ['unit', 'build', 'package']:
                self.assertFalse(reactor_tasks.includes('browser/tests/menu.spec.ts', kind, repository))
            self.assertTrue(reactor_tasks.includes('browser/tests/menu.spec.ts', 'browser', repository))

    def test_editor_integration_manifest_fingerprints_all_source_and_scripts(self):
        for kind in ['build', 'package']:
            for path in ['src/menu.spec.ts', 'src/app/docs/examples.ts', 'scripts/README.md']:
                self.assertTrue(reactor_tasks.includes(path, kind, 'cedar-embeddable-editor'), (path, kind))
        self.assertFalse(reactor_tasks.includes('src/menu.spec.ts', 'browser', 'cedar-embeddable-editor'))

    def test_shipped_readme_and_ced_build_provenance_keep_their_inputs(self):
        self.assertTrue(reactor_tasks.includes('README.md', 'package', 'cedar-embeddable-designer'))
        self.assertTrue(reactor_tasks.includes('src/menu.spec.ts', 'package', 'cedar-embeddable-designer'))
        self.assertFalse(reactor_tasks.includes('src/menu.spec.ts', 'build', 'cedar-workspace'))


if __name__ == '__main__':
    unittest.main()
