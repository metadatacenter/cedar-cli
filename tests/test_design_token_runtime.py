import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

from org.metadatacenter.component_pins import CONFIG
from org.metadatacenter.design_token_runtime import TOKEN_PACKAGE, inspect_runtime
from org.metadatacenter.reactor_evidence import source_identity


class TokenRuntimeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.repo = self.home / 'cedar-design-tokens'
        self.repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        (self.repo / 'recipe.scss').write_text('a { color: red; }')
        subprocess.run(['git', '-C', str(self.repo), 'add', 'recipe.scss'], check=True)
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=Test', '-c', 'user.email=t@t',
                        'commit', '-qm', 'Initial source'], check=True)
        self.store = self.home / '.reactor'
        (self.store / 'artifacts').mkdir(parents=True)
        (self.store / 'builds').mkdir()
        self.artifact = b'immutable test package'
        self.digest = hashlib.sha256(self.artifact).hexdigest()
        (self.store / 'artifacts' / (self.digest + '.tgz')).write_bytes(self.artifact)
        self.record = {'schemaVersion': 1, 'packages': {'cedar-design-tokens': self.digest},
                       'repositories': {'cedar-design-tokens': {'source': source_identity(self.repo), 'dependencies': []}}}
        self.select()

    def select(self):
        content = (json.dumps(self.record, sort_keys=True, indent=2) + '\n').encode()
        self.build = hashlib.sha256(content).hexdigest()
        (self.store / 'builds' / (self.build + '.json')).write_bytes(content)
        (self.store / 'runtime.json').write_text(json.dumps({'build': self.build, 'packages': self.record['packages']}))

    def test_current_source_and_artifact_pass_without_writes(self):
        before = {p: p.read_bytes() for p in self.store.rglob('*') if p.is_file()}
        self.assertEqual('current', inspect_runtime(self.home)['state'])
        self.assertEqual(before, {p: p.read_bytes() for p in self.store.rglob('*') if p.is_file()})

    def test_uncommitted_edits_and_untracked_source_are_stale(self):
        (self.repo / 'recipe.scss').write_text('a { color: blue; }')
        self.assertEqual('stale', inspect_runtime(self.home)['state'])
        (self.repo / 'recipe.scss').write_text('a { color: red; }')
        (self.repo / 'new.scss').write_text('new input')
        self.assertEqual('stale', inspect_runtime(self.home)['state'])

    def test_build_of_dirty_sources_is_current_when_content_still_matches(self):
        (self.repo / 'recipe.scss').write_text('a { color: blue; }')
        self.record['repositories']['cedar-design-tokens']['source'] = source_identity(self.repo)
        self.select()
        self.assertEqual('current', inspect_runtime(self.home)['state'])

    def test_tampered_artifact_and_build_record_fail(self):
        artifact = self.store / 'artifacts' / (self.digest + '.tgz')
        artifact.write_bytes(b'changed')
        self.assertEqual('invalid', inspect_runtime(self.home)['state'])
        artifact.write_bytes(self.artifact)
        (self.store / 'builds' / (self.build + '.json')).write_text('{}')
        self.assertEqual('invalid', inspect_runtime(self.home)['state'])

    def test_missing_selection_and_missing_source_evidence_fail(self):
        (self.store / 'runtime.json').unlink()
        self.assertEqual('missing', inspect_runtime(self.home)['state'])
        self.select()
        self.assertEqual('invalid', inspect_runtime(self.home, ['cedar-workspace'])['state'])
        self.record['repositories'] = {}
        self.select()
        self.assertEqual('invalid', inspect_runtime(self.home)['state'])

    def test_inconsistent_dependency_edges_fail(self):
        self.record['repositories']['cedar-design-tokens']['dependencies'] = [
            {'dependency': '@org.metadatacenter/cedar-design-tokens', 'sha256': '0' * 64}]
        self.select()
        self.assertEqual('invalid', inspect_runtime(self.home)['state'])

    def test_untrusted_record_paths_and_inconsistent_edges_fail(self):
        self.record['repositories']['../outside'] = {'dependencies': []}
        self.select()
        self.assertEqual('invalid', inspect_runtime(self.home)['state'])

    def test_new_consumer_absent_from_old_build_is_reported(self):
        consumer = self.home / 'cedar-workspace'
        consumer.mkdir()
        (consumer / 'package.json').write_text(json.dumps({'devDependencies': {
            '@org.metadatacenter/cedar-design-tokens': '1.0.0'}}))
        report = inspect_runtime(self.home)
        self.assertEqual('invalid', report['state'])
        self.assertIn('cedar-workspace', report['errors'][0])

    def test_retired_standalone_picker_requires_current_evidence_for_its_successor(self):
        retired = 'cedar-embeddable-term-picker'
        owner = 'cedar-embeddable-value-constraint-designer'
        (self.home / retired).mkdir()
        manifest = self.home / retired / 'package.json'
        manifest.write_text(json.dumps({'name': retired, 'dependencies': {TOKEN_PACKAGE: '1.0.0'}}))
        self.assertIn(owner, inspect_runtime(self.home)['errors'][0])
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(self.home / owner)], check=True)
        self.record['repositories'][owner] = {
            'source': source_identity(self.home / owner),
            'dependencies': [{'dependency': TOKEN_PACKAGE, 'sha256': self.digest}]}
        self.select()
        self.assertEqual('current', inspect_runtime(self.home)['state'])
        self.assertIn(retired, inspect_runtime(self.home, [retired])['errors'][0])
        (self.home / owner / 'recipe.scss').write_text('a { color: green; }')
        self.assertEqual('stale', inspect_runtime(self.home)['state'])
        manifest.write_text(json.dumps({'name': 'another-host', 'dependencies': {TOKEN_PACKAGE: '1.0.0'}}))
        self.assertIn(retired, inspect_runtime(self.home)['errors'][0])

    def test_a_manifest_nobody_can_read_is_named_and_hides_no_other_finding(self):
        for name, content in (('cedar-broken', '{'), ('cedar-list', '[]'), ('cedar-null', '{"dependencies": null}'),
                              ('cedar-workspace', json.dumps({'dependencies': {TOKEN_PACKAGE: '1.0.0'}}))):
            (self.home / name).mkdir()
            (self.home / name / 'package.json').write_text(content)
        errors = '\n'.join(inspect_runtime(self.home)['errors'])
        for name in ('cedar-broken', 'cedar-list', 'cedar-workspace'):
            self.assertIn(name, errors)
        self.assertNotIn('cedar-null', errors)

    def _offline_viewer(self):
        root = self.home / 'cedar-viewer'
        (root / '.git').mkdir(parents=True)
        inventory = self.home / CONFIG
        inventory.parent.mkdir(parents=True)
        inventory.write_text(json.dumps({'components': [{
            'publishedName': TOKEN_PACKAGE,
            'workspaceConsumers': [{'repository': root.name, 'name': 'viewer'}],
        }]}))
        dependency = {TOKEN_PACKAGE: '1.0.0'}
        (root / 'package.json').write_text(json.dumps({
            'private': True, 'name': 'viewer', 'dependencies': dependency, 'cedarWorkspacePins': [TOKEN_PACKAGE],
        }))
        (root / 'package-lock.json').write_text(json.dumps({'packages': {
            '': {'dependencies': dependency}, 'node_modules/' + TOKEN_PACKAGE: {'version': '1.0.0'},
        }}))
        installed = root / 'node_modules' / TOKEN_PACKAGE
        (installed / 'dist').mkdir(parents=True)
        (installed / 'package.json').write_text(json.dumps({'name': TOKEN_PACKAGE, 'version': '1.0.0'}))
        (installed / 'dist/base.css').write_bytes(b'body {}')
        buffer = io.BytesIO()
        metadata = {'name': TOKEN_PACKAGE, 'version': 'local', 'cedarBuildInfo': {'sourceDirty': False}}
        with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
            for name, data in [('package.json', json.dumps(metadata).encode()), ('dist/base.css', b'body {}')]:
                member = tarfile.TarInfo('package/' + name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        digest = hashlib.sha256(buffer.getvalue()).hexdigest()
        (self.store / 'artifacts' / (digest + '.tgz')).write_bytes(buffer.getvalue())
        self.record['packages']['cedar-design-tokens'] = digest
        self.select()
        return installed

    def test_offline_pin_requires_selected_package_bytes_and_consistent_lock(self):
        installed = self._offline_viewer()
        report = inspect_runtime(self.home)
        self.assertEqual('current', report['state'])
        self.assertEqual([{'repo': 'cedar-viewer', 'version': '1.0.0', 'files': 1}], report['offlinePackages'])
        for path, value in [(installed / 'dist/base.css', b'changed'), (installed / 'extra.css', b''),
                            (installed / 'package.json', b'{}'), (self.home / 'cedar-viewer/package-lock.json', b'{}')]:
            with self.subTest(path=path):
                before = path.read_bytes() if path.exists() else None
                path.write_bytes(value)
                self.assertEqual('invalid', inspect_runtime(self.home)['state'])
                if before is None:
                    path.unlink()
                else:
                    path.write_bytes(before)
        (installed / 'dist/base.css').unlink()
        self.assertEqual('invalid', inspect_runtime(self.home)['state'])

    def test_offline_install_cannot_replace_missing_frontend_evidence(self):
        self._offline_viewer()
        inventory = self.home / CONFIG
        config = json.loads(inventory.read_text())
        config['frontends'] = [{'repository': 'cedar-viewer'}]
        inventory.write_text(json.dumps(config))
        report = inspect_runtime(self.home)
        self.assertEqual('invalid', report['state'])
        self.assertIn('no selected reactor', report['errors'][0])


if __name__ == '__main__':
    unittest.main()
