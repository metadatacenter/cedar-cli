"""Verify CEE promotion against the retained development package."""
import hashlib
import json
import unittest

from org.metadatacenter.release_train import DEV_CEE_NAME, PUBLIC_CEE_NAME, ReleaseError, compare_cee_packages
from tests.test_release_train import (
    BASE_CHANGELOG, DEV_VERSION, PUBLIC_CHANGELOG, PUBLIC_VERSION, package_tarball, provenance_bundle,
)


class CeePromotionTest(unittest.TestCase):
    def setUp(self):
        self.dev = package_tarball(
            DEV_CEE_NAME, DEV_VERSION, development=True,
        )
        self.public = package_tarball(
            PUBLIC_CEE_NAME, PUBLIC_VERSION, development=False,
        )

    def test_metadata_only_promotion_has_one_normalized_payload_digest(self):
        proof = compare_cee_packages(
            self.dev, DEV_VERSION, self.public, PUBLIC_VERSION,
        )
        self.assertEqual(8, proof["fileCount"])
        self.assertRegex(proof["normalizedPayloadSha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(
            hashlib.sha256(b"tested CEE bundle").hexdigest(),
            proof["bundleSha256"],
        )

    def test_changed_javascript_is_not_a_promotion(self):
        dev = package_tarball(
            DEV_CEE_NAME,
            DEV_VERSION,
            development=True,
            bundle=provenance_bundle(
                DEV_VERSION,
                "npm:@org.metadatacenter/cedar-model-typescript-library@"
                "1.0.5-dev.20260827.2030.g9261381c1fb4",
                "2026-08-27 12:23 10212094",
            ),
            changelog=PUBLIC_CHANGELOG,
        )
        changed = package_tarball(
            PUBLIC_CEE_NAME,
            PUBLIC_VERSION,
            development=False,
            bundle=provenance_bundle(
                PUBLIC_VERSION, "1.0.4", "2026-08-27 15:09", suffix="different",
            ),
            changelog=PUBLIC_CHANGELOG,
        )
        with self.assertRaisesRegex(ReleaseError, "outside declared release provenance"):
            compare_cee_packages(dev, DEV_VERSION, changed, PUBLIC_VERSION)

    def test_declared_release_provenance_is_normalized(self):
        dev_bundle = provenance_bundle(
            DEV_VERSION,
            "npm:@org.metadatacenter/cedar-model-typescript-library@"
            "1.0.5-dev.20260827.2030.g9261381c1fb4",
            "2026-08-27 12:23 10212094",
        )
        public_bundle = provenance_bundle(
            PUBLIC_VERSION, "1.0.4", "2026-08-27 15:09",
        )
        dev = package_tarball(
            DEV_CEE_NAME, DEV_VERSION, development=True,
            bundle=dev_bundle, changelog=BASE_CHANGELOG,
        )
        public = package_tarball(
            PUBLIC_CEE_NAME, PUBLIC_VERSION, development=False,
            bundle=public_bundle, changelog=PUBLIC_CHANGELOG,
        )

        proof = compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)

        self.assertNotEqual(proof["bundleSha256"], proof["publicBundleSha256"])
        self.assertRegex(proof["normalizedBundleSha256"], r"^[0-9a-f]{64}$")
        self.assertIn(
            "cedar-embeddable-editor.js:model package identity",
            proof["allowedMetadataChanges"],
        )

    def test_code_change_beside_release_provenance_is_rejected(self):
        dev = package_tarball(
            DEV_CEE_NAME, DEV_VERSION, development=True,
            bundle=provenance_bundle(
                DEV_VERSION,
                "npm:@org.metadatacenter/cedar-model-typescript-library@"
                "1.0.5-dev.20260827.2030.g9261381c1fb4",
                "2026-08-27 12:23 10212094",
            ),
            changelog=BASE_CHANGELOG,
        )
        public = package_tarball(
            PUBLIC_CEE_NAME, PUBLIC_VERSION, development=False,
            bundle=provenance_bundle(
                PUBLIC_VERSION, "1.0.4", "2026-08-27 15:09", suffix="changed-code",
            ),
            changelog=PUBLIC_CHANGELOG,
        )
        with self.assertRaisesRegex(ReleaseError, "outside declared release provenance"):
            compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)

    def _renamed_pair(self, dev_code, public_code):
        def javascript(version, model, trace, code):
            metadata = provenance_bundle(version, model, trace).decode()
            return ('const provenance=' + json.dumps(metadata) + ';' + code).encode()

        dev = package_tarball(
            DEV_CEE_NAME, DEV_VERSION, development=True,
            bundle=javascript(
                DEV_VERSION,
                "npm:@org.metadatacenter/cedar-model-typescript-library@"
                "1.0.5-dev.20260827.2030.g9261381c1fb4",
                "2026-08-27 12:23 10212094",
                dev_code,
            ),
            changelog=PUBLIC_CHANGELOG,
        )
        public = package_tarball(
            PUBLIC_CEE_NAME, PUBLIC_VERSION, development=False,
            bundle=javascript(
                PUBLIC_VERSION, "1.0.4", "2026-08-27 15:09", public_code,
            ),
            changelog=PUBLIC_CHANGELOG,
        )
        return dev, public

    def _host_font_pair(self, dev_host_bundle, public_host_bundle):
        """A dev and a public package that each ship a second, host-fonts bundle."""
        dev_model = (
            "npm:@org.metadatacenter/cedar-model-typescript-library@"
            "1.0.5-dev.20260827.2030.g9261381c1fb4"
        )
        dev = package_tarball(
            DEV_CEE_NAME, DEV_VERSION, development=True,
            bundle=provenance_bundle(DEV_VERSION, dev_model, "2026-08-27 12:23 10212094"),
            changelog=PUBLIC_CHANGELOG,
            host_fonts_bundle=dev_host_bundle,
        )
        public = package_tarball(
            PUBLIC_CEE_NAME, PUBLIC_VERSION, development=False,
            bundle=provenance_bundle(
                PUBLIC_VERSION, "1.0.4", "2026-08-27 15:09"),
            changelog=PUBLIC_CHANGELOG,
            host_fonts_bundle=public_host_bundle,
        )
        return dev, public

    def test_a_second_host_fonts_bundle_is_proved_like_the_first(self):
        dev, public = self._host_font_pair(
            provenance_bundle(
                DEV_VERSION,
                "npm:@org.metadatacenter/cedar-model-typescript-library@"
                "1.0.5-dev.20260827.2030.g9261381c1fb4",
                "2026-08-27 12:23 10212094",
                suffix="host-fonts",
            ),
            provenance_bundle(
                PUBLIC_VERSION, "1.0.4", "2026-08-27 15:09",
                suffix="host-fonts",
            ),
        )

        proof = compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)

        self.assertIn("cedar-embeddable-editor.host-fonts.js", proof["provenBundles"])
        self.assertIn("cedar-embeddable-editor.js", proof["provenBundles"])
        self.assertIn(
            "cedar-embeddable-editor.host-fonts.js:CEE version",
            proof["allowedMetadataChanges"],
        )
        self.assertNotEqual(
            proof["provenBundles"]["cedar-embeddable-editor.host-fonts.js"]["bundleSha256"],
            proof["provenBundles"]["cedar-embeddable-editor.js"]["bundleSha256"],
        )

    def test_changed_javascript_in_the_host_fonts_bundle_is_not_a_promotion(self):
        dev, public = self._host_font_pair(
            provenance_bundle(
                DEV_VERSION,
                "npm:@org.metadatacenter/cedar-model-typescript-library@"
                "1.0.5-dev.20260827.2030.g9261381c1fb4",
                "2026-08-27 12:23 10212094",
                suffix="host-fonts",
            ),
            provenance_bundle(
                PUBLIC_VERSION, "1.0.4", "2026-08-27 15:09",
                suffix="host-fonts-and-one-more-statement",
            ),
        )

        with self.assertRaises(ReleaseError) as refused:
            compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)
        self.assertIn("host-fonts", str(refused.exception))

    def test_a_host_fonts_manifest_without_its_bundle_is_refused(self):
        dev = package_tarball(
            DEV_CEE_NAME, DEV_VERSION, development=True,
            host_fonts_manifest=b"a bundle that is not in the package",
        )
        public = package_tarball(PUBLIC_CEE_NAME, PUBLIC_VERSION, development=False)

        with self.assertRaises(ReleaseError) as refused:
            compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)
        self.assertIn(
            "bundle-manifest.host-fonts.json without cedar-embeddable-editor.host-fonts.js",
            str(refused.exception),
        )

    def test_consistently_renamed_minified_identifiers_are_a_promotion(self):
        dev, public = self._renamed_pair(
            'function eB(t){return nB(t)}var nB=t=>eB(t);let x="eB";',
            'function e8(t){return n8(t)}var n8=t=>e8(t);let x="eB";',
        )

        proof = compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)

        self.assertEqual(2, proof["minifiedIdentifierRenames"])
        self.assertIn(
            "cedar-embeddable-editor.js:minified identifier names",
            proof["allowedMetadataChanges"],
        )
        self.assertNotEqual(proof["bundleSha256"], proof["publicBundleSha256"])

    def test_a_four_character_minified_name_may_take_part_in_a_rename(self):
        # Train 3.0.9-dev.20261215.2124 and public CEE 2.0.49 swapped nq and n610.
        dev, public = self._renamed_pair(
            "var n610={a:1},nq=1;function f(t){return t in n610?nq:0}",
            "var nq={a:1},n610=1;function f(t){return t in nq?n610:0}",
        )
        proof = compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)
        self.assertEqual(2, proof["minifiedIdentifierRenames"])

    def test_a_five_character_name_is_not_a_minified_rename(self):
        dev, public = self._renamed_pair(
            "function abcde(t){return abcde(t)}",
            "function abcdf(t){return abcdf(t)}",
        )
        with self.assertRaisesRegex(ReleaseError, "outside declared release provenance"):
            compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)

    def test_one_name_renamed_two_ways_is_rejected(self):
        dev, public = self._renamed_pair(
            "function eB(t){return eB(t)}",
            "function e8(t){return e9(t)}",
        )
        with self.assertRaisesRegex(ReleaseError, "outside declared release provenance"):
            compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)

    def test_independent_scopes_can_rename_the_same_spelling_differently(self):
        for development, public in (
            ('function f(a){return a+1}function g(a){return a+2}',
             'function f(b){return b+1}function g(c){return c+2}'),
            ('const iI=()=>1;const x={setup:iI};function f(i22){return i22+1}',
             'const i22=()=>1;const x={setup:i22};function f(i23){return i23+1}'),
            ('class a{method(){return a}}const x=a;',
             'class b{method(){return b}}const x=b;'),
        ):
            with self.subTest(development=development):
                dev, public = self._renamed_pair(development, public)
                self.assertGreater(compare_cee_packages(
                    dev, DEV_VERSION, public, PUBLIC_VERSION)['minifiedIdentifierRenames'], 0)

    def test_scope_proof_rejects_changes_to_bindings_and_observable_names(self):
        for development, public in (
            ('function f(a){let b=2;return a+b}', 'function f(x){let y=2;return y+y}'),
            ('function f(a){return ()=>a}', 'function f(b){return ()=>a}'),
            ('const a=1;const x={a};', 'const b=1;const x={b};'),
            ('export const a=1;', 'export const b=1;'),
            ('const a=1;export {a};', 'const b=1;export {b};'),
            ('import {a} from "runtime";a();', 'import {b} from "runtime";b();'),
            ('function f(){return a()}', 'function f(){return b()}'),
            ('function f(a){return eval("a")}', 'function f(b){return eval("a")}'),
            ('const a=1;const s="a";', 'const b=1;const s="b";'),
        ):
            with self.subTest(development=development):
                dev, public = self._renamed_pair(development, public)
                with self.assertRaisesRegex(ReleaseError, 'outside declared release provenance'):
                    compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)

    def test_a_renamed_name_may_still_stand_unchanged_in_data(self):
        dev, public = self._renamed_pair(
            'function eB(t){return eB(t)}var r=/^[-+]?0[eB]/,s="eB";',
            'function e8(t){return e8(t)}var r=/^[-+]?0[eB]/,s="eB";',
        )
        proof = compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)
        self.assertEqual(1, proof["minifiedIdentifierRenames"])

    def test_two_names_collapsing_into_one_are_rejected(self):
        dev, public = self._renamed_pair(
            "function eB(t){return nB(t)}",
            "function e8(t){return e8(t)}",
        )
        with self.assertRaisesRegex(ReleaseError, "outside declared release provenance"):
            compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)

    def test_a_renamed_property_or_long_name_is_a_code_change(self):
        for dev_code, public_code in (
            ("return t.eB(1)", "return t.e8(1)"),
            ("function hostElement(){}", "function hostElemenu(){}"),
            ("let a=1", "var a=1"),
        ):
            dev, public = self._renamed_pair(dev_code, public_code)
            with self.assertRaisesRegex(ReleaseError, "outside declared release provenance"):
                compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)

    def test_a_spread_of_a_renamed_name_is_still_a_rename(self):
        dev, public = self._renamed_pair(
            "const qB=[],KB=[];const x={providers:[...qB,...KB],x:qB.concat(KB)};",
            "const q8=[],K8=[];const x={providers:[...q8,...K8],x:q8.concat(K8)};",
        )
        proof = compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)
        self.assertEqual(2, proof["minifiedIdentifierRenames"])

    def test_train_design_token_pin_normalizes_only_declared_build_metadata(self):
        token_spec = 'npm:@org.metadatacenter/cedar-design-tokens@0.1.0-dev.20260922.g123456789abc.t0153'
        def package(development, token, extra='', section='devDependencies'):
            return package_tarball(
                DEV_CEE_NAME if development else PUBLIC_CEE_NAME,
                DEV_VERSION if development else PUBLIC_VERSION,
                development=development,
                bundle=provenance_bundle(
                    DEV_VERSION if development else PUBLIC_VERSION,
                    'npm:@org.metadatacenter/cedar-model-typescript-library@1.0.5-dev.20260827.2030.g9261381c1fb4'
                    if development else '1.0.4',
                    '2026-08-27 12:23 10212094' if development else '2026-08-27 15:09',
                    suffix=',' + section + ':{"@org.metadatacenter/cedar-design-tokens":"' + token + '"}' + extra,
                ), changelog=PUBLIC_CHANGELOG,
            )
        dev = package(True, token_spec)
        public = package(False, '0.1.0-dev.20260921.3ae5f78b')
        proof = compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION,
                                     development_design_tokens_spec=token_spec)
        self.assertIn('cedar-embeddable-editor.js:embedded design-token development pin',
                      proof['allowedMetadataChanges'])
        plain_spec = token_spec.rsplit('@', 1)[1]
        compare_cee_packages(package(True, plain_spec), DEV_VERSION, public, PUBLIC_VERSION,
                             development_design_tokens_spec=plain_spec)
        for broken, expected in (
            (package(False, 'latest'), 'exactly one'),
            (package(False, '0.1.0', section='dependencies'), 'exactly one'),
            (package(False, '0.1.0', extra='changed-code'), 'outside declared release provenance'),
            (package(False, '0.1.0', extra=',devDependencies:{"@org.metadatacenter/cedar-design-tokens":"0.1.0"}'), 'exactly one'),
        ):
            with self.subTest(expected=expected, broken=broken[:20]):
                with self.assertRaisesRegex(ReleaseError, expected):
                    compare_cee_packages(dev, DEV_VERSION, broken, PUBLIC_VERSION,
                                         development_design_tokens_spec=token_spec)
        with self.assertRaisesRegex(ReleaseError, 'disagrees with the train plan'):
            compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION,
                                 development_design_tokens_spec='0.1.0')

    def test_captured_allow_scripts_policy_is_normalized_out_of_bundle(self):
        allow_scripts = {
            "@parcel/watcher@2.6.0": True,
            "esbuild@0.28.1": True,
        }
        policy = (
            b",allowScripts:"
            + json.dumps(allow_scripts, separators=(",", ":")).encode()
        )
        dev = package_tarball(
            DEV_CEE_NAME,
            DEV_VERSION,
            development=True,
            bundle=provenance_bundle(
                DEV_VERSION,
                "npm:@org.metadatacenter/cedar-model-typescript-library@"
                "1.0.5-dev.20260827.2030.g9261381c1fb4",
                "2026-08-27 12:23 10212094",
                suffix=policy.decode(),
            ),
            changelog=PUBLIC_CHANGELOG,
        )
        public = package_tarball(
            PUBLIC_CEE_NAME,
            PUBLIC_VERSION,
            development=False,
            bundle=provenance_bundle(
                PUBLIC_VERSION, "1.0.4", "2026-08-27 15:09"
            ),
            changelog=PUBLIC_CHANGELOG,
        )

        proof = compare_cee_packages(
            dev,
            DEV_VERSION,
            public,
            PUBLIC_VERSION,
            development_allow_scripts=allow_scripts,
        )

        self.assertIn(
            "cedar-embeddable-editor.js:embedded allowScripts install policy",
            proof["allowedMetadataChanges"],
        )

    def test_allow_scripts_normalization_still_rejects_adjacent_code_change(self):
        allow_scripts = {"esbuild@0.28.1": True}
        policy = (
            b",allowScripts:"
            + json.dumps(allow_scripts, separators=(",", ":")).encode()
        )
        dev = package_tarball(
            DEV_CEE_NAME,
            DEV_VERSION,
            development=True,
            bundle=provenance_bundle(
                DEV_VERSION,
                "npm:@org.metadatacenter/cedar-model-typescript-library@"
                "1.0.5-dev.20260827.2030.g9261381c1fb4",
                "2026-08-27 12:23 10212094",
                suffix=policy.decode() + "changed-code",
            ),
            changelog=PUBLIC_CHANGELOG,
        )
        public = package_tarball(
            PUBLIC_CEE_NAME,
            PUBLIC_VERSION,
            development=False,
            bundle=provenance_bundle(
                PUBLIC_VERSION, "1.0.4", "2026-08-27 15:09"
            ),
            changelog=PUBLIC_CHANGELOG,
        )

        with self.assertRaisesRegex(ReleaseError, "outside declared release provenance"):
            compare_cee_packages(
                dev,
                DEV_VERSION,
                public,
                PUBLIC_VERSION,
                development_allow_scripts=allow_scripts,
            )

    def test_bundle_without_an_embedded_manifest_is_proved_by_its_version_and_load_trace(self):
        # Since CEE 2.0.30 a bundle embeds its version alone, not its package.json, so it names
        # no design-token pin, install policy or model package.
        allow_scripts = {"esbuild@0.28.1": True}
        policy = ",allowScripts:" + json.dumps(allow_scripts, separators=(",", ":"))
        token_spec = "npm:@org.metadatacenter/cedar-design-tokens@0.1.0-dev.20261027.g123456789abc.t1144"
        token_field = ',devDependencies:{"@org.metadatacenter/cedar-design-tokens":"0.1.0"}'

        def bundle(cee_version, load_trace, suffix=""):
            return f"code-before|{cee_version}|code-middle|code-after|{load_trace}|{suffix}".encode()

        def package(development, suffix=""):
            return package_tarball(
                DEV_CEE_NAME if development else PUBLIC_CEE_NAME,
                DEV_VERSION if development else PUBLIC_VERSION,
                development=development,
                bundle=bundle(
                    DEV_VERSION if development else PUBLIC_VERSION,
                    "2026-08-27 12:23 10212094" if development else "2026-08-27 15:09",
                    suffix,
                ),
                changelog=PUBLIC_CHANGELOG,
            )

        def compare(public):
            return compare_cee_packages(
                package(True), DEV_VERSION, public, PUBLIC_VERSION,
                development_allow_scripts=allow_scripts,
                development_design_tokens_spec=token_spec,
            )

        proof = compare(package(False))
        self.assertIn("cedar-embeddable-editor.js:CEE version", proof["allowedMetadataChanges"])
        self.assertIn("cedar-embeddable-editor.js:load trace", proof["allowedMetadataChanges"])
        for label in (
            "model package identity",
            "embedded allowScripts install policy",
            "embedded design-token development pin",
        ):
            self.assertNotIn(f"cedar-embeddable-editor.js:{label}", proof["allowedMetadataChanges"])
        # A public bundle that carries what the train's does not is not a promotion of it.
        for suffix, expected in (
            (token_field, "exactly one embedded design-token development pin"),
            (policy, "exactly one embedded allowScripts install policy"),
            ("1.0.4", "outside declared release provenance"),
        ):
            with self.subTest(suffix=suffix):
                with self.assertRaisesRegex(ReleaseError, expected):
                    compare(package(False, suffix))

    def test_change_to_older_changelog_content_is_rejected(self):
        dev = package_tarball(
            DEV_CEE_NAME, DEV_VERSION, development=True,
            bundle=provenance_bundle(
                DEV_VERSION,
                "npm:@org.metadatacenter/cedar-model-typescript-library@"
                "1.0.5-dev.20260827.2030.g9261381c1fb4",
                "2026-08-27 12:23 10212094",
            ),
            changelog=BASE_CHANGELOG,
        )
        public = package_tarball(
            PUBLIC_CEE_NAME, PUBLIC_VERSION, development=False,
            bundle=provenance_bundle(PUBLIC_VERSION, "1.0.4", "2026-08-27 15:09"),
            changelog=PUBLIC_CHANGELOG.replace(b"Previous release.", b"Rewritten history."),
        )
        with self.assertRaisesRegex(ReleaseError, "outside the one current-release entry"):
            compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)

    def test_duplicate_provenance_literal_is_rejected(self):
        dev = package_tarball(
            DEV_CEE_NAME, DEV_VERSION, development=True,
            bundle=provenance_bundle(
                DEV_VERSION,
                "npm:@org.metadatacenter/cedar-model-typescript-library@"
                "1.0.5-dev.20260827.2030.g9261381c1fb4",
                "2026-08-27 12:23 10212094",
            ),
            changelog=BASE_CHANGELOG,
        )
        public = package_tarball(
            PUBLIC_CEE_NAME, PUBLIC_VERSION, development=False,
            bundle=provenance_bundle(
                PUBLIC_VERSION, "1.0.4", "2026-08-27 15:09", suffix="1.0.4",
            ),
            changelog=PUBLIC_CHANGELOG,
        )
        with self.assertRaisesRegex(ReleaseError, "exactly one model package identity"):
            compare_cee_packages(dev, DEV_VERSION, public, PUBLIC_VERSION)

    def test_public_version_need_not_match_the_dev_stable_base(self):
        dev_version = "2.0.4-dev.20260828.0224.g83014569a7fa"
        dev = package_tarball(
            DEV_CEE_NAME,
            dev_version,
            development=True,
            bundle=provenance_bundle(
                dev_version,
                "npm:@org.metadatacenter/cedar-model-typescript-library@"
                "1.0.5-dev.20260828.0209.g9261381c1fb4",
                "2026-08-28 02:24 83014569a7fa",
            ),
            changelog=BASE_CHANGELOG,
        )
        public = package_tarball(
            PUBLIC_CEE_NAME,
            PUBLIC_VERSION,
            development=False,
            bundle=provenance_bundle(PUBLIC_VERSION, "1.0.4", "2026-08-27 15:09"),
            changelog=PUBLIC_CHANGELOG,
        )

        proof = compare_cee_packages(dev, dev_version, public, PUBLIC_VERSION)

        self.assertRegex(proof["normalizedPayloadSha256"], r"^[0-9a-f]{64}$")

    def test_identical_existing_release_changelog_does_not_block_proof(self):
        dev_version = "2.0.4-dev.20260828.0224.g83014569a7fa"
        dev = package_tarball(
            DEV_CEE_NAME,
            dev_version,
            development=True,
            bundle=provenance_bundle(
                dev_version,
                "npm:@org.metadatacenter/cedar-model-typescript-library@"
                "1.0.5-dev.20260828.0209.g9261381c1fb4",
                "2026-08-28 02:24 83014569a7fa",
            ),
            changelog=PUBLIC_CHANGELOG,
        )
        public = package_tarball(
            PUBLIC_CEE_NAME,
            PUBLIC_VERSION,
            development=False,
            bundle=provenance_bundle(PUBLIC_VERSION, "1.0.4", "2026-08-27 15:09"),
            changelog=PUBLIC_CHANGELOG,
        )

        proof = compare_cee_packages(dev, dev_version, public, PUBLIC_VERSION)

        self.assertRegex(proof["normalizedPayloadSha256"], r"^[0-9a-f]{64}$")

    def test_unexpected_public_publish_config_is_rejected(self):
        incorrectly_scoped = package_tarball(
            PUBLIC_CEE_NAME, PUBLIC_VERSION, development=True,
        )
        with self.assertRaisesRegex(ReleaseError, "public package must not contain"):
            compare_cee_packages(
                self.dev, DEV_VERSION, incorrectly_scoped, PUBLIC_VERSION,
            )
