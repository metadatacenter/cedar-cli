import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from org.metadatacenter.release_support.packages import (
    _install_verification_tools, _model_runtime_fingerprints, compare_cee_packages,
    load_model_runtime,
)
from org.metadatacenter.release_support.errors import ReleaseError
from org.metadatacenter.release_support.policy import (
    NEXUS_NPM_REGISTRY, NEXUS_NPM_RETAINED_REGISTRY,
)
from tests.test_release_train import (
    DEV_CEE_NAME, DEV_VERSION, PUBLIC_CEE_NAME, PUBLIC_VERSION, PUBLIC_CHANGELOG,
    package_tarball, provenance_bundle, integrity,
)

DEV_MODEL = '1.0.5-dev.20260827.abcdef0'
PUBLIC_MODEL = '1.0.4'


def model_tarball(version, code=b'export const model = 1;'):
    package = {'name': ('@org.metadatacenter/' if '-dev.' in version else '') + 'cedar-model-typescript-library',
               'version': version, 'module': 'esm/index.js'}
    if '-dev.' in version:
        package['publishConfig'] = {'registry': 'https://nexus.bmir.stanford.edu/repository/npm-cedar/', 'tag': 'dev'}
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
        for path, content in {'package.json': json.dumps(package).encode(), 'esm/index.js': code}.items():
            info = tarfile.TarInfo('package/' + path)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return stream.getvalue()


class IntegrationPromotionTest(unittest.TestCase):
    def pair(self, *, changed_code=False, changed_model=False, bad_hash=False,
             angular='22.2.4', bad_bytes=False, omitted_module=False,
             dev_licenses=b'Licenses unchanged', public_licenses=b'Licenses unchanged'):
        models = {DEV_MODEL: model_tarball(DEV_MODEL), PUBLIC_MODEL: model_tarball(
            PUBLIC_MODEL, b'export const model = 2;' if changed_model else b'export const model = 1;')}
        packages = []
        for dev in (True, False):
            version = DEV_VERSION if dev else PUBLIC_VERSION
            model = DEV_MODEL if dev else PUBLIC_MODEL
            model_identity = 'npm:@org.metadatacenter/cedar-model-typescript-library@' + model if dev else model
            bundle = provenance_bundle(version, model_identity, '2026-11-06 12:00', suffix='standalone')
            module = provenance_bundle(version, model_identity, '2026-11-06 12:00',
                                       suffix='changed-code' if not dev and changed_code else 'integration')
            raw, runtime = _model_runtime_fingerprints(models[model], model)
            manifest = {'format': 'cedar-integration', 'version': 1, 'source': ('a' if dev else 'b') * 64,
                        'bytes': len(module), 'sha256': hashlib.sha256(module).hexdigest(),
                        'runtimes': {'@angular/core': {'version': '22.2.4' if dev else angular},
                                     'cedar-model-typescript-library': {'version': model, 'sha256': raw, 'runtimeSha256': runtime}}}
            if bad_hash and not dev:
                manifest['runtimes']['cedar-model-typescript-library']['sha256'] = '0' * 64
            if bad_bytes and not dev:
                manifest['sha256'] = '0' * 64
            extra = {'integration.mjs': module, 'integration-manifest.json': json.dumps(manifest).encode(),
                     'integration-licenses.txt': dev_licenses if dev else public_licenses}
            if omitted_module and not dev:
                del extra['integration.mjs']
            packages.append(package_tarball(DEV_CEE_NAME if dev else PUBLIC_CEE_NAME, version,
                development=dev, bundle=bundle, changelog=PUBLIC_CHANGELOG, extra_files=extra))
        return packages, models

    def compare(self, **kwargs):
        (dev, public), models = self.pair(**kwargs)
        return compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION, model_runtime_loader=models.__getitem__)

    def test_public_and_train_runtime_code_is_proved(self):
        proof = self.compare()
        self.assertIn('integration.mjs', proof['provenBundles'])
        self.assertIn('integration-manifest.json:source and verified model package provenance', proof['allowedMetadataChanges'])

    def test_code_and_runtime_changes_remain_fatal(self):
        for change in ({'changed_code': True}, {'changed_model': True}, {'bad_hash': True},
                       {'angular': '22.2.5'}, {'bad_bytes': True}, {'omitted_module': True}):
            with self.subTest(change=change), self.assertRaises(ReleaseError):
                self.compare(**change)

    def test_runtime_packages_are_required(self):
        (dev, public), _ = self.pair()
        with self.assertRaisesRegex(ReleaseError, 'verified model runtime packages'):
            compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)

    def test_verified_model_channel_notice_heading_is_provenance(self):
        dev = b'Package: @org.metadatacenter/cedar-model-typescript-library\nLicense: "BSD-2-Clause"\nCopyright notice\n'
        public = dev.replace(b'@org.metadatacenter/', b'')
        proof = self.compare(dev_licenses=dev, public_licenses=public)
        self.assertIn('integration-licenses.txt:verified model package identity', proof['allowedMetadataChanges'])
        for change in ({'changed_model': True}, {'bad_hash': True}):
            with self.subTest(change=change), self.assertRaises(ReleaseError):
                self.compare(dev_licenses=dev, public_licenses=public, **change)

    def test_license_text_and_unrecognized_headings_remain_fatal(self):
        dev = b'Package: @org.metadatacenter/cedar-model-typescript-library\nLicense text\n'
        public = dev.replace(b'@org.metadatacenter/', b'')
        cases = [
            (dev, public.replace(b'License text', b'Changed license')),
            (dev, public + b'Extra notice\n'),
            (dev + dev, public + public),
            (dev, public.replace(b'cedar-model-typescript-library', b'another-package')),
            (b'Inline ' + dev, b'Inline ' + public),
            (dev + public, public + public),
            (dev, b''),
        ]
        for before, after in cases:
            with self.subTest(before=before, after=after), self.assertRaisesRegex(ReleaseError, 'integration-licenses.txt'):
                self.compare(dev_licenses=before, public_licenses=after)

    def test_design_tokens_copyright_year_rollover_is_provenance(self):
        stanza = (
            b'Package: @org.metadatacenter/cedar-design-tokens\n'
            b'License: "BSD-2-Clause"\n\n'
            b'Copyright (c) 2027, The Board of Trustees of Leland Stanford Junior University\n'
            b'All rights reserved.\n'
        )
        dev = stanza + b'---\nPackage: @org.metadatacenter/cedar-model-typescript-library\nLicense: "BSD-2-Clause"\n'
        public = (
            stanza.replace(b'2027', b'2026')
            + b'---\nPackage: cedar-model-typescript-library\nLicense: "BSD-2-Clause"\n'
        )
        proof = self.compare(dev_licenses=dev, public_licenses=public)
        self.assertIn('integration-licenses.txt:verified model package identity', proof['allowedMetadataChanges'])
        self.assertIn('integration-licenses.txt:cedar-design-tokens copyright year', proof['allowedMetadataChanges'])
        for bad_dev, bad_public in (
            (stanza, stanza.replace(b'2027', b'2026').replace(b'All rights reserved.', b'Modified terms.')),
            (stanza.replace(b'cedar-design-tokens', b'other-pkg'),
             stanza.replace(b'cedar-design-tokens', b'other-pkg').replace(b'2027', b'2026')),
            (stanza + stanza, stanza.replace(b'2027', b'2026') + stanza.replace(b'2027', b'2026')),
            (stanza, stanza.replace(b'2027', b'2026-2027')),
        ):
            with self.subTest(bad_dev=bad_dev[:40]), self.assertRaisesRegex(ReleaseError, 'integration-licenses.txt'):
                self.compare(dev_licenses=bad_dev, public_licenses=bad_public)

    def test_identity_normalization_keeps_code(self):
        dev = _model_runtime_fingerprints(model_tarball(DEV_MODEL), DEV_MODEL)
        public = _model_runtime_fingerprints(model_tarball(PUBLIC_MODEL), PUBLIC_MODEL)
        self.assertNotEqual(dev[0], public[0])
        self.assertEqual(dev[1], public[1])
        changed = _model_runtime_fingerprints(model_tarball(PUBLIC_MODEL, b'changed code'), PUBLIC_MODEL)
        self.assertNotEqual(public[1], changed[1])

    def test_registry_tarball_integrity_and_identity_are_checked(self):
        payload = model_tarball(PUBLIC_MODEL)
        record = {'name': 'cedar-model-typescript-library', 'version': PUBLIC_MODEL,
                  'dist': {'tarball': 'https://registry.npmjs.org/model.tgz', 'integrity': integrity(payload)}}
        http = Mock()
        http.read_json.return_value = (record, b'')
        http.read.return_value = payload
        self.assertEqual(load_model_runtime(http, PUBLIC_MODEL), payload)
        http.read.return_value = b'changed'
        with self.assertRaisesRegex(ReleaseError, 'integrity'):
            load_model_runtime(http, PUBLIC_MODEL)

    def test_a_development_model_the_train_registry_dropped_comes_from_the_retained_one(self):
        payload = model_tarball(DEV_MODEL)
        record = {'name': '@org.metadatacenter/cedar-model-typescript-library', 'version': DEV_MODEL,
                  'dist': {'tarball': 'https://nexus.example/model.tgz', 'integrity': integrity(payload)}}
        asked = []

        def read_json(url, *, missing_ok=False):
            asked.append(url)
            return (record, b'') if url.startswith(NEXUS_NPM_RETAINED_REGISTRY.rstrip('/') + '/') else None

        http = Mock(read_json=read_json)
        http.read.return_value = payload
        self.assertEqual(payload, load_model_runtime(http, DEV_MODEL))
        self.assertEqual(2, len(asked))
        self.assertTrue(asked[0].startswith(NEXUS_NPM_REGISTRY.rstrip('/') + '/'))

        http.read_json = lambda url, *, missing_ok=False: None
        with self.assertRaisesRegex(ReleaseError, 'Missing integration model'):
            load_model_runtime(http, DEV_MODEL)


class VerificationToolsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        (self.directory / 'package.json').write_text(json.dumps({'dependencies': {'acorn': '8.0.0'}}))

    def _npm(self, body):
        """An npm that records each call and does what `body` says."""
        binary = self.directory / 'bin'
        binary.mkdir()
        script = binary / 'npm'
        script.write_text(f'#!/bin/sh\necho "$@" >> {self.directory}/calls\n{body}\n')
        script.chmod(0o755)
        return patch.dict('os.environ', {'PATH': f'{binary}:/usr/bin:/bin'})

    def test_two_callers_install_the_parser_once(self):
        installed = self.directory / 'node_modules/acorn'
        with self._npm(f'sleep 0.3; mkdir -p {installed}; '
                       f'echo \'{{"version": "8.0.0"}}\' > {installed}/package.json'):
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(lambda _: _install_verification_tools(self.directory), range(3)))
        self.assertEqual(['ci --ignore-scripts --no-audit --no-fund'],
                         (self.directory / 'calls').read_text().splitlines())

    def test_a_failed_install_says_what_npm_said(self):
        with self._npm('echo "npm error code ENOTFOUND" >&2; exit 1'), \
                self.assertRaisesRegex(ReleaseError, 'verification tools: npm error code ENOTFOUND'):
            _install_verification_tools(self.directory)

    def test_a_missing_npm_is_a_release_error(self):
        with patch.dict('os.environ', {'PATH': str(self.directory)}), \
                self.assertRaisesRegex(ReleaseError, 'Could not run npm'):
            _install_verification_tools(self.directory)


if __name__ == '__main__':
    unittest.main()
