import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import hashlib
import io
import tarfile
from types import SimpleNamespace
from unittest.mock import patch

from org.metadatacenter import reactor, reactor_evidence as evidence


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.repo = self.home / 'consumer'
        self.repo.mkdir()
        (self.repo / 'package.json').write_text('{"dependencies":{"producer":"1.0.0"}}')
        for args in [('init', '-q'), ('add', 'package.json'),
                     ('-c', 'user.name=Test', '-c', 'user.email=test@example.org', 'commit', '-qm', 'initial')]:
            subprocess.run(['git', '-C', str(self.repo), *args], check=True)

    def test_identity_includes_dirty_and_new_source_bytes(self):
        original = evidence.source_identity(self.repo)
        added = self.repo / 'new.ts'
        added.write_text('first')
        first = evidence.source_identity(self.repo)
        added.write_text('second')
        self.assertNotEqual(first['sourceSha256'], evidence.source_identity(self.repo)['sourceSha256'])
        self.assertTrue(first['dirty'])
        self.assertNotEqual(original['sourceSha256'], first['sourceSha256'])

    def test_nested_app_identity_changes_with_sibling_browser_tests_and_locks(self):
        app = self.repo / 'consumer-src'
        app.mkdir()
        (app / 'package.json').write_text('{"name":"consumer"}')
        browser = self.repo / 'browser'
        browser.mkdir()
        for name in ('surface.spec.mjs', 'package-lock.json'):
            with self.subTest(name=name):
                path = browser / name
                path.write_text('first')
                before = evidence.source_identity(app)
                path.write_text('second')
                self.assertNotEqual(before['sourceSha256'], evidence.source_identity(app)['sourceSha256'])
                self.assertEqual(evidence.source_identity(self.repo), evidence.source_identity(app))

    def test_records_resolved_graph_without_modifying_source_and_detects_later_edits(self):
        copy = self.home / 'copy'
        copy.mkdir()
        spec = 'file:/artifacts/' + 'a' * 64 + '.tgz'
        (copy / 'package.json').write_text(json.dumps({'dependencies': {'producer': spec}}))
        (copy / 'package-lock.json').write_text('{"lockfileVersion":3}')
        with evidence.session():
            identity = evidence.begin(self.repo)
            evidence.record(self.repo, copy, identity, ['npm install', 'npm run build'])
            digest = evidence.finish(self.home, {'producer': 'a' * 64})
            record = json.loads((self.home / '.reactor/builds' / (digest + '.json')).read_text())
            self.assertEqual('a' * 64, record['repositories']['consumer']['dependencies'][0]['sha256'])
            self.assertEqual({'lockfileVersion': 3}, record['repositories']['consumer']['resolvedManifests']['package-lock.json'])
            self.assertEqual('1.0.0', json.loads((self.repo / 'package.json').read_text())['dependencies']['producer'])
            (self.repo / 'new.ts').write_text('later edit')
            with self.assertRaisesRegex(reactor.ReactorError, 'changed during reactor'):
                evidence.finish(self.home, {})

    def test_runtime_links_to_evidence(self):
        reactor.activate_runtime(self.home, evidence.Selection({'producer': 'a' * 64}, 'b' * 64))
        self.assertEqual('b' * 64, json.loads((self.home / '.reactor/runtime.json').read_text())['build'])

    def test_reuse_preserves_the_lock_that_was_actually_installed(self):
        copy = self.home / 'copy'
        copy.mkdir()
        (copy / 'package.json').write_text('{}')
        (copy / 'package-lock.json').write_text('{"oldRegistryPin":true}')
        installed = {'resolvedManifests': {'package-lock.json': {'actualArtifact': 'a' * 64}},
                     'dependencies': [{'dependency': 'producer', 'sha256': 'a' * 64}]}
        with evidence.session():
            result = evidence.record(self.repo, copy, evidence.begin(self.repo), ['npm install'],
                                     reused={'fingerprint': 'b' * 64, 'passedAt': '2026-10-24T00:00:00Z',
                                             'evidence': installed})
        self.assertEqual(installed['resolvedManifests'], result['resolvedManifests'])
        self.assertEqual(installed['dependencies'], result['dependencies'])

    def test_a_link_s_target_and_the_name_after_it_are_told_apart(self):
        # Without a terminator, a link to `xb` before `c` read as a link to `x` before `bc`.
        root = self.home / 'links'
        for directory, (target, following) in {'first': ('xb', 'c'), 'second': ('x', 'bc')}.items():
            (root / directory).mkdir(parents=True)
            (root / directory / 'a').symlink_to(target)
            (root / directory / following).write_text('same')
        self.assertNotEqual(evidence.paths_digest(root / 'first', [b'a', b'c']),
                            evidence.paths_digest(root / 'second', [b'a', b'bc']))

    def test_ignored_local_configuration_changes_identity(self):
        (self.repo / '.gitignore').write_text('.env.local\n')
        config = self.repo / '.env.local'
        config.write_text('FEATURE=one')
        before = evidence.source_identity(self.repo)
        config.write_text('FEATURE=two')
        self.assertNotEqual(before['sourceSha256'], evidence.source_identity(self.repo)['sourceSha256'])

    def test_an_edit_reverted_after_the_copy_is_caught_by_the_copy_itself(self):
        from org.metadatacenter.util.BuildSafety import materialize_frontend_workspace
        source = self.repo / 'source.ts'
        source.write_text('original')
        identity = evidence.source_identity(self.repo)
        copy = self.home / 'copy' / 'consumer'
        copy.mkdir(parents=True)
        root, paths = materialize_frontend_workspace(self.repo, copy)
        evidence.require_copy(self.repo, root, paths, identity)

        # An edit lands, is copied, and is reverted before the checkout is looked at again.
        source.write_text('edited')
        root, paths = materialize_frontend_workspace(self.repo, copy)
        source.write_text('original')
        self.assertEqual(identity, evidence.source_identity(self.repo),
                         'the checkout alone shows nothing, so only the copy can')
        with self.assertRaisesRegex(reactor.ReactorError, 'changed while it was copied'):
            evidence.require_copy(self.repo, root, paths, identity)

    def test_copy_identity_keeps_tracked_dependency_assets_but_not_installed_dependencies(self):
        from org.metadatacenter.util.BuildSafety import materialize_frontend_workspace
        app = self.repo / 'consumer-src'
        app.mkdir()
        (app / 'package.json').write_text('{}')
        asset = self.repo / 'consumer-dist/node_modules/editor/host-fonts.js'
        asset.parent.mkdir(parents=True)
        asset.write_text('tracked font loader')
        subprocess.run(['git', '-C', str(self.repo), 'add', str(asset)], check=True)
        installed = app / 'node_modules/editor/generated.js'
        installed.parent.mkdir(parents=True)
        installed.write_text('installed package')
        identity = evidence.source_identity(app)
        copy = self.home / 'copy/consumer/consumer-src'
        copy.mkdir(parents=True)
        root, paths = materialize_frontend_workspace(app, copy)
        evidence.require_copy(app, root, paths, identity)
        self.assertEqual(asset.read_text(), (root / asset.relative_to(self.repo)).read_text())
        self.assertFalse((copy / 'node_modules').exists())
        installed.write_text('reinstalled package')
        self.assertEqual(identity, evidence.source_identity(app))
        asset.write_text('changed tracked font loader')
        self.assertNotEqual(identity, evidence.source_identity(app))

    def test_change_before_a_later_task_is_rejected(self):
        plan = SimpleNamespace(tasks=[SimpleNamespace(tasks=[], repo=object(),
                               parameters={'isolated_frontend_build': True})])
        with patch('org.metadatacenter.util.Util.Util.get_wd', return_value=str(self.repo)):
            with evidence.session(plan):
                (self.repo / 'new.ts').write_text('changed after reactor started')
                with self.assertRaisesRegex(reactor.ReactorError, 'changed before'):
                    evidence.begin(self.repo)

    def test_designer_checks_receive_verified_bundles_from_the_selected_artifacts(self):
        artifacts = self.home / '.reactor/artifacts'
        refs = self.home / '.reactor/refs'
        artifacts.mkdir(parents=True)
        refs.mkdir()
        for name in ('cedar-embeddable-editor', 'cedar-embeddable-value-constraint-designer'):
            content = name.encode()
            packed = io.BytesIO()
            with tarfile.open(fileobj=packed, mode='w:gz') as archive:
                entry = tarfile.TarInfo('package/' + name + '.js')
                entry.size = len(content)
                archive.addfile(entry, io.BytesIO(content))
            digest = hashlib.sha256(packed.getvalue()).hexdigest()
            (artifacts / (digest + '.tgz')).write_bytes(packed.getvalue())
            (refs / (name + '.json')).write_text(json.dumps({'sha256': digest}))
        repo = SimpleNamespace(name='cedar-embeddable-designer')
        environment = {}
        with reactor.session(self.home):
            inputs = reactor.prepare_checks(repo, self.repo, self.home, environment, ['npm run test:ci'])
        self.assertEqual(2, len(inputs))
        self.assertFalse(Path(environment['CEF_BUNDLE']).is_relative_to(self.repo))
        self.assertEqual(b'cedar-embeddable-editor', Path(environment['CEF_BUNDLE']).read_bytes())
        self.assertEqual(b'cedar-embeddable-value-constraint-designer', Path(environment['PICKER_BUNDLE']).read_bytes())
        with reactor.session(self.home, ['cedar-embeddable-editor']):
            with self.assertRaisesRegex(reactor.ReactorError, 'require a completed'):
                reactor.prepare_checks(repo, self.repo, self.home, environment, ['npm run test:ci'])
