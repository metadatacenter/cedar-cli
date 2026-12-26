from contextlib import ExitStack, contextmanager, redirect_stdout
import base64
import copy
import hashlib
import io
import json
import os
import subprocess
import gzip
import tarfile
import tempfile
import dataclasses
import inspect
import re
import shutil
import unittest
from http.client import BadStatusLine, IncompleteRead, RemoteDisconnected
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch
from org.metadatacenter.util.BuildSafety import EmbeddedMongoProcess

import typer
from typer.testing import CliRunner

from org.metadatacenter import release_train
from org.metadatacenter.release_support import development, integration, lifecycle, preflight
from org.metadatacenter.release_support import archives, publication, validation
from org.metadatacenter.release_support import state as state_module
from org.metadatacenter.release_support.publication import _extract_source_archive
from org.metadatacenter.release_support.scheduling import build_edges
from org.metadatacenter.release_support.planning import _verify_public_records
from org.metadatacenter.release_support.policy import (
    NEXUS_NPM_REGISTRY,
    NEXUS_NPM_RETAINED_REGISTRY,
    PUBLIC_COMPONENTS,
    exact_marker,
)
from org.metadatacenter.release_train import (
    DEV_CEE_NAME,
    PUBLIC_CEE_NAME,
    ReleaseArtifactPublisher,
    ReleaseError,
    ReleasePlanner,
    ReleasePreflight,
    MAVEN_GENERATED_VERSION_FILES,
    NEXUS_AUTHENTICATED_ENDPOINT,
    ReleaseBuildValidator,
    ReleaseRefCreator,
    ReleaseRemoteIntegrator,
    ReleaseState,
    ReleaseAcceptance,
    RetryableReleaseError,
    accept_active_release,
    abandon_active_release,
    ReleaseVersionPreparer,
    ReleaseWorkspacePreparer,
    advance_active_release,
    compare_cee_packages,
    _reason,
    cee_consumer_findings,
    packaging_findings,
    readiness_findings,
    required_artifact_findings,
    version_findings,
    create_active_release_refs,
    integrate_active_release,
    publish_active_release,
    prepare_active_release,
    validate_active_release_builds,
)


DEV_VERSION = "2.0.3-dev.20260824.1847.g48283fbabcde"
PUBLIC_VERSION = "2.0.3"
TRAIN = "2.9.3-dev.20260826.1554"


def integrity(content):
    return "sha512-" + base64.b64encode(hashlib.sha512(content).digest()).decode()


def package_tarball(
    name,
    version,
    *,
    development,
    bundle=b"tested CEE bundle",
    changelog=b"Changes\n",
    host_fonts_bundle=None,
    host_fonts_manifest=None,
    extra_files=None,
):
    package = {
        "name": name,
        "version": version,
        "description": "CEE",
        "main": "cedar-embeddable-editor.js",
    }
    if development:
        package["publishConfig"] = {
            "registry": "https://nexus.bmir.stanford.edu/repository/npm-cedar/",
            "tag": "dev",
        }
    lock = {
        "name": name,
        "version": version,
        "lockfileVersion": 2,
        "packages": {"": {"name": name, "version": version}},
    }
    files = {
        "package.json": (json.dumps(package, indent=2) + "\n").encode(),
        "package-lock.json": (json.dumps(lock, indent=2) + "\n").encode(),
        "cedar-embeddable-editor.js": bundle,
        "cedar-embeddable-editor.d.ts": b"export interface CeeConfig {}\n",
        "bundle-manifest.json": (json.dumps({
            "bytes": len(bundle),
            "sha256": hashlib.sha256(bundle).hexdigest(),
        }, indent=2) + "\n").encode(),
        "README.md": b"CEE\n",
        "CHANGELOG.md": changelog,
        "license.txt": b"BSD\n",
    }
    if host_fonts_bundle is not None:
        files["cedar-embeddable-editor.host-fonts.js"] = host_fonts_bundle
    if host_fonts_bundle is not None or host_fonts_manifest is not None:
        described = host_fonts_manifest if host_fonts_manifest is not None else host_fonts_bundle
        files["bundle-manifest.host-fonts.json"] = (json.dumps({
            "bytes": len(described),
            "sha256": hashlib.sha256(described).hexdigest(),
        }, indent=2) + "\n").encode()
    files.update(extra_files or {})
    stream = io.BytesIO()
    # A fixed gzip timestamp: two tarballs built in different seconds must have the same bytes.
    with gzip.GzipFile(fileobj=stream, mode="wb", mtime=0) as compressed, \
            tarfile.open(fileobj=compressed, mode="w") as archive:
        for path, content in files.items():
            info = tarfile.TarInfo(f"package/{path}")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return stream.getvalue()


def provenance_bundle(cee_version, model_identity, load_trace, suffix=""):
    return (
        f"code-before|{cee_version}|code-middle|{model_identity}|"
        f"code-after|{load_trace}|{suffix}"
    ).encode()


COMPONENT_DEV_VERSION = "0.1.0-dev.20261108.gbe8f533c3b80.t2032"
COMPONENT_PUBLIC_VERSION = "0.1.0"
COMPONENT_CHANGELOG = b"""# Changelog

## [Unreleased]

- Pending.

## [0.1.0-dev.20260916.2593d382] - 2026-09-16 (Nexus)

First snapshot.
"""
COMPONENT_RELEASED_CHANGELOG = COMPONENT_CHANGELOG.replace(
    b"## [0.1.0-dev.",
    b"## [0.1.0] - 2026-11-10\n\nAligns with `cedar-model-typescript-library@1.0.28`.\n\n"
    b"- First public release.\n\n## [0.1.0-dev.", 1)


def component_bundle(version=None, code="return a+b"):
    """A component bundle; one that reports its version does so as a quoted literal.

    It also names versions that contain the short public version, as CED's real bundle does.
    """
    reported = f'var reported="{version}";' if version else ""
    return (f'var deps={{a:"10.1.0",b:"0.1.0-rc.1"}};{reported}'
            f'function add(a,b){{{code}}}').encode()


def component_tarball(
    component,
    version,
    *,
    development,
    bundle,
    host_fonts_bundle=None,
    changelog=COMPONENT_CHANGELOG,
    provenance="source-fingerprint",
    inputs=("dist/browser/main.js",),
    integration=None,
    extra_files=None,
):
    """A staged CED or CEVCD package as the component's own staging step writes it."""
    package = {
        "name": component.development_name if development else component.public_name,
        "version": version,
        "main": f"{component.public_name}.js",
        "types": f"{component.public_name}.d.ts",
    }
    if development:
        package["publishConfig"] = {
            "registry": "https://nexus.bmir.stanford.edu/repository/npm-cedar/",
            "tag": "dev",
        }

    def manifest(content):
        return (json.dumps({
            "bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "inputs": list(inputs),
            "provenance": {"source": hashlib.sha256(provenance.encode()).hexdigest(),
                           "output": hashlib.sha256(content).hexdigest()},
        }, indent=2) + "\n").encode()

    files = {
        "package.json": (json.dumps(package, indent=2) + "\n").encode(),
        f"{component.public_name}.js": bundle,
        f"{component.public_name}.d.ts": b"export interface Config {}\n",
        "bundle-manifest.json": manifest(bundle),
        "README.md": b"Component\n",
        "CHANGELOG.md": changelog,
        "license.txt": b"BSD\n",
    }
    if host_fonts_bundle is not None:
        files[f"{component.public_name}.host-fonts.js"] = host_fonts_bundle
        files["bundle-manifest.host-fonts.json"] = manifest(host_fonts_bundle)
    if integration is not None:
        module, runtimes = integration
        files["integration.mjs"] = module
        files["integration-manifest.json"] = (json.dumps({
            "format": "cedar-integration", "version": 1,
            "source": hashlib.sha256(provenance.encode()).hexdigest(),
            "bytes": len(module), "sha256": hashlib.sha256(module).hexdigest(),
            "runtimes": runtimes,
        }, indent=2) + "\n").encode()
    files.update(extra_files or {})
    stream = io.BytesIO()
    # A fixed gzip timestamp: two tarballs built in different seconds must have the same bytes.
    with gzip.GzipFile(fileobj=stream, mode="wb", mtime=0) as compressed, \
            tarfile.open(fileobj=compressed, mode="w") as archive:
        for path, content in files.items():
            info = tarfile.TarInfo(f"package/{path}")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return stream.getvalue()


def public_component_fixture(identifier, *, public_code="return a+b", revision=None):
    """One train-tested component and the public package promoted from it, for the planner."""
    component = next(item for item in PUBLIC_COMPONENTS if item.id == identifier)
    reports = identifier == "ced"
    development = component_tarball(
        component, COMPONENT_DEV_VERSION, development=True,
        bundle=component_bundle(COMPONENT_DEV_VERSION if reports else None),
        provenance="train build")
    public = component_tarball(
        component, COMPONENT_PUBLIC_VERSION, development=False,
        bundle=component_bundle(COMPONENT_PUBLIC_VERSION if reports else None, public_code),
        changelog=COMPONENT_RELEASED_CHANGELOG, provenance="public build")
    return {
        "id": component.id,
        "repository": component.repository,
        "revision": revision or hashlib.sha1(component.id.encode()).hexdigest(),
        "developmentName": component.development_name,
        "developmentVersion": COMPONENT_DEV_VERSION,
        "developmentTarball": development,
        "publicName": component.public_name,
        "publicVersion": COMPONENT_PUBLIC_VERSION,
        "publicTarball": public,
    }


BASE_CHANGELOG = b"""# Changelog

## [Unreleased]

## [2.0.2] - 2026-08-20

Previous release.
"""


PUBLIC_CHANGELOG = b"""# Changelog

## [Unreleased]

## [2.0.3] - 2026-08-27

CEE embeds `cedar-model-typescript-library@1.0.4`.

## [2.0.2] - 2026-08-20

Previous release.
"""


def manifest_fixture():
    return {
        "schemaVersion": 1,
        "releaseVersion": "2.9.3",
        "nextDevelopmentVersion": "2.9.4-SNAPSHOT",
        "train": TRAIN,
        "sourceVersion": "2.9.3-SNAPSHOT",
        "createdAt": "2026-08-26T00:00:00+00:00",
        "phase": "validated",
        "sourceRepositories": {},
        "cee": {
            "development": {"version": DEV_VERSION},
            "public": {
                "version": PUBLIC_VERSION,
                "integrity": "sha512-public",
                "tarball": (
                    "https://registry.npmjs.org/cedar-embeddable-editor/"
                    f"-/cedar-embeddable-editor-{PUBLIC_VERSION}.tgz"
                ),
            },
            "promotionProof": {"normalizedPayloadSha256": "a" * 64},
            "consumers": [],
        },
    }


MODEL_LIBRARY = "cedar-model-typescript-library"


CONFORMANCE_POM = "tools/conformance/pom.xml"


def conformance_pom(version, *, artifact_version=None):
    """The model library's oracle POM as it names CEDAR's two Java libraries.

    The project's own version sits in the same file, so a stamp that rewrote every version
    element, rather than the two dependencies', would show here.
    """
    return (
        "<project><artifactId>cedar-authoring-conformance</artifactId>"
        "<version>1.0.0</version>\n"
        "  <dependencies>\n"
        "    <dependency><groupId>org.metadatacenter</groupId>"
        "<artifactId>cedar-model-validation-library</artifactId>"
        f"<version>{version}</version></dependency>\n"
        "    <dependency><groupId>org.metadatacenter</groupId>"
        "<artifactId>cedar-artifact-library</artifactId>"
        f"<version>{artifact_version or version}</version></dependency>\n"
        "  </dependencies>\n"
        "</project>\n"
    )


class FakeState:
    def __init__(self, values):
        self.values = values

    def read_json(self, path):
        return self.values[path]


class FakeHttp:
    def __init__(
        self,
        contents,
        public_metadata,
        frontend_config,
        build_config,
        cee_source_package=None,
        package_metadata=None,
    ):
        self.contents = contents
        self.public_metadata = public_metadata
        self.frontend_config = frontend_config
        self.build_config = build_config
        self.cee_source_package = cee_source_package or {}
        self.package_metadata = package_metadata or {}

    def read(self, url, *, missing_ok=False):
        return self.contents[url]

    def read_json(self, url, *, missing_ok=False):
        if url.endswith("/ops/build/frontend-train.json"):
            value = self.frontend_config
        elif url.endswith("/ops/build/build-train.json"):
            value = self.build_config
        elif "/cedar-embeddable-editor/" in url and url.endswith("/package.json"):
            value = self.cee_source_package
        elif url in self.package_metadata:
            value = self.package_metadata[url]
        else:
            value = self.public_metadata
        content = json.dumps(value, indent=2, sort_keys=True).encode()
        return value, content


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


class ReleasePlannerTest(unittest.TestCase):
    COMPONENT = "@org.metadatacenter/cedar-design-tokens"
    COMPONENT_VERSION = "0.1.0-dev.20260826.gffffffffffff.t1554"
    COMPONENT_BYTES = b"design tokens tarball"
    COMPONENT_TRAIN_URL = (
        "https://nexus.bmir.stanford.edu/repository/npm-cedar/"
        "@org.metadatacenter/cedar-design-tokens/-/tokens.tgz")
    COMPONENT_RETAINED_URL = (
        "https://nexus.bmir.stanford.edu/repository/npm-cedar-releases/"
        "@org.metadatacenter/cedar-design-tokens/-/tokens.tgz")
    MODEL = "@org.metadatacenter/cedar-model-typescript-library"
    MODEL_VERSION = "1.0.18-dev.202608261554.g999999999999"
    MODEL_BYTES = b"model tarball"
    MODEL_RETAINED_URL = (
        "https://nexus.bmir.stanford.edu/repository/npm-cedar-releases/"
        "@org.metadatacenter/cedar-model-typescript-library/-/model.tgz")

    def make_planner(self, allow_scripts=None, components=False, model=False,
                     public_components=()):
        if allow_scripts:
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
        else:
            dev = package_tarball(DEV_CEE_NAME, DEV_VERSION, development=True)
            public = package_tarball(PUBLIC_CEE_NAME, PUBLIC_VERSION, development=False)
        dev_url = "https://nexus.example/cee-dev.tgz"
        public_url = "https://registry.npmjs.org/cee-public.tgz"
        source = {
            "version": TRAIN,
            "sourceVersion": "2.9.3-SNAPSHOT",
            "repositories": {
                "cedar-development": "a" * 40,
                "frontend-main": "1" * 40,
                "frontend-workspace": "2" * 40,
                "frontend-bridging": "3" * 40,
                "frontend-openview": "4" * 40,
                "frontend-demo": "5" * 40,
                "cedar-template-editor": "6" * 40,
                "cedar-openview": "7" * 40,
                "cedar-content-distribution": "8" * 40,
                "cedar-monitoring": "9" * 40,
                "cedar-bridging": "0" * 40,
                "cedar-component-demo": "c" * 40,
                "cedar-workspace": "d" * 40,
                "cedar-template-designer": "e" * 40,
            },
        }
        if components:
            source["repositories"]["cedar-design-tokens"] = "f" * 40
        for component in public_components:
            source["repositories"][component["repository"]] = component["revision"]
        if model:
            source["repositories"]["cedar-model-typescript-library"] = "9" * 40
        source_content = (json.dumps(source, indent=2, sort_keys=True) + "\n").encode()
        frontend_config = {
            "dockerCeeVersionVariable": "CEDAR_OPENVIEW_CEE_NPM_VERSION",
            "frontends": [
                {
                    "id": label,
                    "repository": repository,
                    "npmVersionVariable": f"CEDAR_{label.upper()}_NPM_VERSION",
                    "ceeConsumer": {"manifest": manifest, "lock": lock},
                }
                for label, repository, manifest, lock in (
                    ("main", "frontend-main", "package.json", "package-lock.json"),
                    ("workspace", "frontend-workspace", "package.json", "package-lock.json"),
                    ("bridging", "frontend-bridging", "src/package.json", "src/package-lock.json"),
                    ("openview", "frontend-openview", "src/package.json", "src/package-lock.json"),
                )
            ],
            "additionalCeeConsumers": [
                {
                    "repository": "frontend-demo",
                    "manifest": f"{framework}/package.json",
                    "lock": f"{framework}/package-lock.json",
                }
                for framework in ("angular", "ember", "react")
            ],
        }
        if model:
            # The train configuration says which repositories follow the model. CEE does too,
            # but the release pins the public CEE rather than wiring the train's model into it.
            frontend_config["components"] = [{
                "id": "model", "repository": "cedar-model-typescript-library",
                "publishedName": self.MODEL, "publishedBy": "repository's CI",
                "consumers": [
                    {"repository": "cedar-embeddable-editor",
                     "dependency": "cedar-model-typescript-library",
                     "manifest": "package.json", "lock": "package-lock.json"},
                    {"repository": "cedar-embeddable-designer",
                     "dependency": "cedar-model-typescript-library",
                     "manifest": "package.json", "lock": "package-lock.json"},
                    {"repository": "frontend-bridging",
                     "dependency": "cedar-model-typescript-library",
                     "manifest": "src/package.json", "lock": "src/package-lock.json"},
                ],
            }]
        build_config = {
            "repositories": list(source["repositories"]),
            "mavenRepositories": ["frontend-main"],
            "phases": [{"name": "main", "repository": "frontend-main"}],
            "requiredArtifacts": ["frontend-main"],
        }
        npm_plan = {
            "version": TRAIN,
            "sourceManifestSha256": hashlib.sha256(source_content).hexdigest(),
            "cee": {
                "name": DEV_CEE_NAME,
                "version": DEV_VERSION,
                "revision": "b" * 40,
            },
            "frontends": [
                {
                    "repository": repository,
                    "revision": source["repositories"][repository],
                    "ceeVersion": DEV_VERSION,
                }
                for repository in (
                    "frontend-main", "frontend-workspace", "frontend-bridging", "frontend-openview"
                )
            ],
            "additionalCeeConsumers": [
                {
                    "repository": "frontend-demo",
                    "revision": source["repositories"]["frontend-demo"],
                    "manifest": f"{framework}/package.json",
                }
                for framework in ("angular", "ember", "react")
            ],
        }
        if components:
            npm_plan["components"] = [{
                "id": "tokens", "name": self.COMPONENT, "version": self.COMPONENT_VERSION,
                "repository": "cedar-design-tokens", "revision": "f" * 40,
                "consumers": [{"repository": "frontend-main", "dependency": self.COMPONENT,
                               "manifest": "package.json", "lock": "package-lock.json"}],
            }]
        for component in public_components:
            npm_plan.setdefault("components", []).append({
                "id": component["id"], "name": component["developmentName"],
                "version": component["developmentVersion"],
                "repository": component["repository"], "revision": component["revision"],
                "consumers": [{"repository": "cedar-template-designer",
                               "dependency": component["publicName"],
                               "manifest": "package.json", "lock": "package-lock.json"}],
            })
        if model:
            npm_plan["model"] = {
                "name": self.MODEL, "version": self.MODEL_VERSION,
                "repository": "cedar-model-typescript-library", "revision": "9" * 40,
            }
        npm_plan_content = (
            json.dumps(npm_plan, indent=2, sort_keys=True) + "\n"
        ).encode()
        npm_completion = {
            "version": TRAIN,
            "sourceManifestSha256": hashlib.sha256(source_content).hexdigest(),
            "planSha256": hashlib.sha256(npm_plan_content).hexdigest(),
            "dockerInputs": {
                "CEDAR_MAIN_NPM_VERSION": f"{TRAIN.replace('.', '', 0)}.gmain.p4",
                "CEDAR_WORKSPACE_NPM_VERSION": "2.9.3-dev.202608262030.gwork.p4",
                "CEDAR_OPENVIEW_CEE_NPM_VERSION": DEV_VERSION,
            },
            "packages": [{
                "name": DEV_CEE_NAME,
                "version": DEV_VERSION,
                "integrity": integrity(dev),
                "tarball": dev_url,
                "tarballSha256": hashlib.sha256(dev).hexdigest(),
            }],
        }
        contents = {dev_url: dev}
        if components:
            recorded = {
                "name": self.COMPONENT, "version": self.COMPONENT_VERSION,
                "integrity": integrity(self.COMPONENT_BYTES),
                "tarballSha256": hashlib.sha256(self.COMPONENT_BYTES).hexdigest(),
                "repository": "cedar-design-tokens", "revision": "f" * 40,
            }
            npm_completion["packages"].append({**recorded, "tarball": self.COMPONENT_TRAIN_URL})
            npm_completion["retainedRegistry"] = NEXUS_NPM_RETAINED_REGISTRY
            npm_completion["retainedPackages"] = [
                {**recorded, "tarball": self.COMPONENT_RETAINED_URL}]
            # Only the retained copy is readable, as it is once the train registry has purged it.
            contents[self.COMPONENT_RETAINED_URL] = self.COMPONENT_BYTES
        if model:
            recorded = {
                "name": self.MODEL, "version": self.MODEL_VERSION,
                "integrity": integrity(self.MODEL_BYTES),
                "tarballSha256": hashlib.sha256(self.MODEL_BYTES).hexdigest(),
                "repository": "cedar-model-typescript-library", "revision": "9" * 40,
            }
            npm_completion["packages"].append({**recorded, "tarball": "https://nexus.example/model.tgz"})
            npm_completion["retainedRegistry"] = NEXUS_NPM_RETAINED_REGISTRY
            npm_completion.setdefault("retainedPackages", []).append(
                {**recorded, "tarball": self.MODEL_RETAINED_URL})
            contents[self.MODEL_RETAINED_URL] = self.MODEL_BYTES
        package_metadata = {}
        for component in public_components:
            dev_bytes = component["developmentTarball"]
            recorded = {
                "name": component["developmentName"],
                "version": component["developmentVersion"],
                "integrity": integrity(dev_bytes),
                "tarballSha256": hashlib.sha256(dev_bytes).hexdigest(),
                "repository": component["repository"], "revision": component["revision"],
            }
            retained_url = (f"{NEXUS_NPM_RETAINED_REGISTRY}{component['developmentName']}/-/"
                            f"{component['id']}.tgz")
            npm_completion["packages"].append(
                {**recorded, "tarball": f"https://nexus.example/{component['id']}.tgz"})
            npm_completion["retainedRegistry"] = NEXUS_NPM_RETAINED_REGISTRY
            npm_completion.setdefault("retainedPackages", []).append(
                {**recorded, "tarball": retained_url})
            contents[retained_url] = dev_bytes
            component_url = (f"https://registry.npmjs.org/{component['publicName']}/-/"
                             f"{component['publicName']}-{component['publicVersion']}.tgz")
            contents[component_url] = component["publicTarball"]
            package_metadata[f"https://registry.npmjs.org/{component['publicName']}"] = {
                "versions": {component["publicVersion"]: {
                    "gitHead": component["revision"],
                    "dist": {"tarball": component_url,
                             "integrity": integrity(component["publicTarball"])},
                }},
            }
        docker_images = [
            {
                "image": f"cedar-image-{index:02d}",
                "reference": f"nexus.example/cedar-image-{index:02d}:{TRAIN}",
            }
            for index in range(27)
        ]
        docker_plan = {
            "version": TRAIN,
            "sourceManifestSha256": hashlib.sha256(source_content).hexdigest(),
            "npmPlanSha256": hashlib.sha256(npm_plan_content).hexdigest(),
            "images": docker_images,
        }
        docker_plan_content = (
            json.dumps(docker_plan, indent=2, sort_keys=True) + "\n"
        ).encode()
        docker_completion = {
            "version": TRAIN,
            "plan": f"docker/trains/{TRAIN}.json",
            "sourceManifestSha256": hashlib.sha256(source_content).hexdigest(),
            "npmPlanSha256": hashlib.sha256(npm_plan_content).hexdigest(),
            "images": [
                {**item, "digest": "sha256:" + f"{index:064x}"}
                for index, item in enumerate(docker_images, start=1)
            ],
        }
        state = FakeState({
            f"trains/{TRAIN}.json": (source, source_content),
            f"completed/{TRAIN}.json": ({"version": TRAIN}, b"{}\n"),
            f"npm/trains/{TRAIN}.json": (npm_plan, npm_plan_content),
            f"npm/completed/{TRAIN}.json": (npm_completion, b"{}\n"),
            f"docker/trains/{TRAIN}.json": (docker_plan, docker_plan_content),
            f"docker/completed/{TRAIN}.json": (docker_completion, b"{}\n"),
        })
        metadata = {
            "versions": {
                PUBLIC_VERSION: {
                    "gitHead": "c" * 40,
                    "dist": {"tarball": public_url, "integrity": integrity(public)},
                },
            },
        }
        contents[public_url] = public
        http = FakeHttp(
            contents,
            metadata,
            frontend_config,
            build_config,
            cee_source_package={"allowScripts": allow_scripts} if allow_scripts else {},
            package_metadata=package_metadata,
        )
        return ReleasePlanner(http=http, state=state)

    def test_plan_binds_explicit_versions_train_state_and_cee_proof(self):
        manifest = self.make_planner().build(
            release_version="2.9.3",
            next_version="2.9.4-SNAPSHOT",
            train=TRAIN,
            cee_version=PUBLIC_VERSION,
        )
        self.assertEqual("2.9.3", manifest["releaseVersion"])
        self.assertEqual(TRAIN, manifest["train"])
        self.assertEqual(DEV_VERSION, manifest["cee"]["development"]["version"])
        self.assertEqual(PUBLIC_VERSION, manifest["cee"]["public"]["version"])
        self.assertEqual(
            "c" * 40,
            manifest["cee"]["public"]["gitHead"],
        )
        self.assertEqual(7, len(manifest["cee"]["consumers"]))
        self.assertEqual(
            "a" * 40,
            manifest["sourceRepositories"]["cedar-development"],
        )
        self.assertIn("cedar-development", manifest["releaseRepositories"])
        self.assertEqual(
            f"docker/completed/{TRAIN}.json",
            manifest["trainState"]["dockerCompletion"],
        )
        defaults = manifest["dockerFrontendDefaults"]
        self.assertEqual({}, defaults["nextDevelopment"])
        # The fixture's frontends are not release surfaces, so only the Editor moves to its
        # public version on the release side.
        self.assertEqual(PUBLIC_VERSION, defaults["release"]["CEDAR_OPENVIEW_CEE_NPM_VERSION"])
        self.assertEqual(
            "2.9.3-dev.202608262030.gwork.p4",
            defaults["release"]["CEDAR_WORKSPACE_NPM_VERSION"],
        )

    def build_release(self, planner):
        return planner.build(
            release_version="2.9.3", next_version="2.9.4-SNAPSHOT",
            train=TRAIN, cee_version=PUBLIC_VERSION)

    def test_release_pins_the_train_s_retained_copy_of_each_shared_component(self):
        manifest = self.build_release(self.make_planner(components=True))

        [wiring] = manifest["componentWiring"]
        self.assertEqual("frontend-main", wiring["repository"])
        package = wiring["package"]
        self.assertEqual(self.COMPONENT_RETAINED_URL, package["tarball"])
        self.assertEqual(NEXUS_NPM_RETAINED_REGISTRY, package["registry"])
        self.assertEqual(integrity(self.COMPONENT_BYTES), package["integrity"])
        self.assertEqual(NEXUS_NPM_RETAINED_REGISTRY,
                         manifest["publicationPlan"]["npm"]["retainedRegistry"])

    def test_release_pins_the_train_s_retained_model_into_everything_built_against_it(self):
        manifest = self.build_release(self.make_planner(components=True, model=True))

        wired = {(item["repository"], item["dependency"]): item["package"]
                 for item in manifest["componentWiring"]}
        # An application that follows the model is built against the train's model, so the
        # release pins the same retained copy there, at the manifest the configuration names.
        model = wired[("frontend-bridging", "cedar-model-typescript-library")]
        self.assertEqual(self.MODEL, model["name"])
        self.assertEqual(self.MODEL_VERSION, model["version"])
        self.assertEqual(self.MODEL_RETAINED_URL, model["tarball"])
        self.assertEqual(NEXUS_NPM_RETAINED_REGISTRY, model["registry"])
        self.assertEqual(integrity(self.MODEL_BYTES), model["integrity"])
        application = next(item for item in manifest["componentWiring"]
                           if item["repository"] == "frontend-bridging"
                           and item["dependency"] == "cedar-model-typescript-library")
        self.assertEqual(("src/package.json", "src/package-lock.json"),
                         (application["manifest"], application["lock"]))
        # The public CEE carries its own public model; the train's model is never wired into it.
        self.assertNotIn("cedar-embeddable-editor", {repository for repository, _ in wired})

    def build_with_components(self, planner, **versions):
        return planner.build(
            release_version="2.9.3", next_version="2.9.4-SNAPSHOT",
            train=TRAIN, cee_version=PUBLIC_VERSION, component_versions=versions)

    def test_release_pins_proven_public_ced_and_cevcd_into_their_consumers(self):
        fixtures = [public_component_fixture("ced"), public_component_fixture("cevcd")]
        manifest = self.build_with_components(
            self.make_planner(public_components=fixtures),
            ced=COMPONENT_PUBLIC_VERSION, cevcd=COMPONENT_PUBLIC_VERSION)

        for fixture in fixtures:
            record = manifest["publicComponents"][fixture["id"]]
            self.assertEqual(COMPONENT_DEV_VERSION, record["development"]["version"])
            self.assertEqual(COMPONENT_PUBLIC_VERSION, record["public"]["version"])
            self.assertEqual(fixture["revision"], record["public"]["gitHead"])
            self.assertEqual(["cedar-template-designer"], record["consumers"])
            self.assertRegex(record["promotionProof"]["normalizedPayloadSha256"], r"^[0-9a-f]{64}$")
            [wiring] = [item for item in manifest["componentWiring"]
                        if item["dependency"] == fixture["publicName"]]
            self.assertEqual("cedar-template-designer", wiring["repository"])
            package = wiring["package"]
            self.assertEqual(fixture["publicName"], package["name"])
            self.assertEqual(COMPONENT_PUBLIC_VERSION, package["version"])
            self.assertEqual("https://registry.npmjs.org/", package["registry"])
            self.assertTrue(package["tarball"].startswith("https://registry.npmjs.org/"))
            self.assertEqual(integrity(fixture["publicTarball"]), package["integrity"])
            # The platform release writes neither component's main nor its tags.
            self.assertNotIn(fixture["repository"], manifest["releaseRepositories"])
        self.assertIn("cedar-embeddable-designer.js:CED version",
                      manifest["publicComponents"]["ced"]["promotionProof"]["allowedMetadataChanges"])

    def test_the_cee_record_is_the_same_beside_ced_and_cevcd(self):
        # Preparation pins the public CEE tarball and integrity this record names, and OpenView's
        # distribution check reads its proof, so a component's value in any of its fields stops
        # the release before it publishes anything.
        alone = self.make_planner().build(
            release_version="2.9.3", next_version="2.9.4-SNAPSHOT",
            train=TRAIN, cee_version=PUBLIC_VERSION)
        fixtures = [public_component_fixture("ced"), public_component_fixture("cevcd")]
        beside = self.build_with_components(
            self.make_planner(public_components=fixtures),
            ced=COMPONENT_PUBLIC_VERSION, cevcd=COMPONENT_PUBLIC_VERSION)

        self.assertEqual(alone["cee"], beside["cee"])
        self.assertIn("publicBundleSha256", beside["cee"]["promotionProof"])

    def test_a_record_holding_another_package_s_values_is_refused(self):
        fixtures = [public_component_fixture("ced"), public_component_fixture("cevcd")]
        manifest = self.build_with_components(
            self.make_planner(public_components=fixtures),
            ced=COMPONENT_PUBLIC_VERSION, cevcd=COMPONENT_PUBLIC_VERSION)
        records = {"cedar-embeddable-editor": manifest["cee"]["public"],
                   **{record["public"]["name"]: record["public"]
                      for record in manifest["publicComponents"].values()}}
        fetched = {name: {field: public[field]
                          for field in ("version", "tarball", "integrity", "tarballSha256")}
                   for name, public in records.items()}
        _verify_public_records(manifest, fetched)
        ced = manifest["publicComponents"]["ced"]

        cases = {
            "another package's tarball": lambda m: m["cee"]["public"].update(
                {key: ced["public"][key] for key in ("tarball", "integrity", "tarballSha256")}),
            "does not prove cedar-embeddable-editor.js": lambda m: m["cee"].update(
                promotionProof=ced["promotionProof"]),
            "are one proof": lambda m: m["publicComponents"]["cevcd"]["promotionProof"].update(
                normalizedPayloadSha256=ced["promotionProof"]["normalizedPayloadSha256"]),
        }
        for message, corrupt in cases.items():
            with self.subTest(message):
                changed = copy.deepcopy(manifest)
                corrupt(changed)
                with self.assertRaisesRegex(ReleaseError, message):
                    _verify_public_records(changed, fetched)

    def test_release_wires_the_train_s_model_into_no_independent_component(self):
        manifest = self.build_with_components(
            self.make_planner(model=True, public_components=[public_component_fixture("ced")]),
            ced=COMPONENT_PUBLIC_VERSION)
        wired = {item["repository"] for item in manifest["componentWiring"]
                 if item["dependency"] == "cedar-model-typescript-library"}
        self.assertEqual({"frontend-bridging"}, wired)

    def test_release_requires_the_public_version_of_each_component_its_train_built(self):
        planner = self.make_planner(public_components=[public_component_fixture("cevcd")])
        with self.assertRaisesRegex(ReleaseError, "tested CEVCD .*--cevcd-version"):
            self.build_with_components(planner)

    def test_release_refuses_a_public_component_its_train_did_not_test(self):
        planner = self.make_planner(public_components=[
            public_component_fixture("ced", public_code="return a-b")])
        with self.assertRaisesRegex(ReleaseError, "CED promotion changes executable JavaScript"):
            self.build_with_components(planner, ced=COMPONENT_PUBLIC_VERSION)

    def test_release_refuses_a_component_version_its_train_did_not_build(self):
        planner = self.make_planner(public_components=[public_component_fixture("ced")])
        with self.assertRaisesRegex(ReleaseError, "built no CEVCD"):
            self.build_with_components(
                planner, ced=COMPONENT_PUBLIC_VERSION, cevcd=COMPONENT_PUBLIC_VERSION)

    def test_release_refuses_a_public_component_missing_from_npmjs(self):
        planner = self.make_planner(public_components=[public_component_fixture("ced")])
        with self.assertRaisesRegex(ReleaseError, "npmjs does not contain cedar-embeddable-designer@0.1.1"):
            self.build_with_components(planner, ced="0.1.1")

    def test_release_refuses_a_train_that_did_not_retain_the_model_its_components_follow(self):
        planner = self.make_planner(components=True, model=True)
        completion = planner.state.values[f"npm/completed/{TRAIN}.json"][0]
        completion["retainedPackages"] = [package for package in completion["retainedPackages"]
                                          if package["name"] != self.MODEL]
        with self.assertRaisesRegex(ReleaseError, "no retained copy of .*cedar-model-typescript"):
            self.build_release(planner)

    def test_release_refuses_a_train_that_retained_no_shared_components(self):
        planner = self.make_planner(components=True)
        completion = planner.state.values[f"npm/completed/{TRAIN}.json"][0]
        del completion["retainedRegistry"]
        del completion["retainedPackages"]
        with self.assertRaisesRegex(ReleaseError, "did not retain its shared components"):
            self.build_release(planner)

    def test_release_refuses_a_retained_copy_that_differs_from_the_train_bytes(self):
        planner = self.make_planner(components=True)
        completion = planner.state.values[f"npm/completed/{TRAIN}.json"][0]
        completion["retainedPackages"][0]["integrity"] = integrity(b"other bytes")
        with self.assertRaisesRegex(ReleaseError, "no retained copy"):
            self.build_release(planner)

    def test_release_docker_defaults_install_from_the_retained_registry(self):
        inputs = {"CEDAR_WORKSPACE_NPM_VERSION": "2.9.3-dev.202609050436.gf81aa253e312.p4",
                  "CEDAR_NPM_REGISTRY": NEXUS_NPM_REGISTRY.rstrip("/")}
        plan = {"npm": {"surfaces": [], "retainedRegistry": NEXUS_NPM_RETAINED_REGISTRY}}
        defaults = ReleasePlanner._docker_frontend_defaults(
            {}, {"dockerInputs": inputs}, plan, "2.9.8", "2.0.6")
        self.assertEqual(NEXUS_NPM_RETAINED_REGISTRY.rstrip("/"),
                         defaults["release"]["CEDAR_NPM_REGISTRY"])
        self.assertEqual({}, defaults["nextDevelopment"])

    def test_release_docker_defaults_name_released_frontends_and_the_public_editor(self):
        frontend_config = {
            "dockerCeeVersionVariable": "CEDAR_OPENVIEW_CEE_NPM_VERSION",
            "frontends": [
                {"id": "main", "repository": "cedar-template-editor",
                 "npmVersionVariable": "CEDAR_TEMPLATE_EDITOR_NPM_VERSION"},
                {"id": "workspace", "repository": "cedar-workspace",
                 "npmVersionVariable": "CEDAR_WORKSPACE_NPM_VERSION"},
                {"id": "designer", "repository": "cedar-template-designer",
                 "npmVersionVariable": "CEDAR_TEMPLATE_DESIGNER_NPM_VERSION"},
                {"id": "openview", "repository": "cedar-openview",
                 "npmVersionVariable": "CEDAR_OPENVIEW_NPM_VERSION"},
            ],
        }
        inputs = {
            "CEDAR_TEMPLATE_EDITOR_NPM_VERSION": "2.9.8-dev.202609050436.gf2431e27c276.p4",
            "CEDAR_WORKSPACE_NPM_VERSION": "2.9.3-dev.202609050436.gf81aa253e312.p4",
            "CEDAR_TEMPLATE_DESIGNER_NPM_VERSION": "2.9.3-dev.202609050436.g123456789abc.p4",
            "CEDAR_OPENVIEW_NPM_VERSION": "2.9.8-dev.202609050436.g3bf71549e097.p4",
            "CEDAR_OPENVIEW_CEE_NPM_VERSION": "2.0.7-dev.202609050436.g9503db76a96f",
            "CEDAR_OPENVIEW_WEBCOMPONENTS_NPM_VERSION": "2.8.0",
        }
        plan = {"npm": {"surfaces": [
            {"repository": "cedar-template-editor"}, {"repository": "cedar-workspace"},
            {"repository": "cedar-template-designer"}, {"repository": "cedar-openview"},
        ]}}

        defaults = ReleasePlanner._docker_frontend_defaults(
            frontend_config, {"dockerInputs": inputs}, plan, "2.9.8", "2.0.6")

        self.assertEqual({}, defaults["nextDevelopment"])
        self.assertEqual({
            "CEDAR_TEMPLATE_EDITOR_NPM_VERSION": "2.9.8",
            "CEDAR_WORKSPACE_NPM_VERSION": "2.9.8",
            "CEDAR_TEMPLATE_DESIGNER_NPM_VERSION": "2.9.8",
            "CEDAR_OPENVIEW_NPM_VERSION": "2.9.8",
            "CEDAR_OPENVIEW_CEE_NPM_VERSION": "2.0.6",
            "CEDAR_OPENVIEW_WEBCOMPONENTS_NPM_VERSION": "2.8.0",
        }, defaults["release"])

    def test_a_train_without_recorded_docker_inputs_leaves_the_defaults_alone(self):
        self.assertEqual({}, ReleasePlanner._docker_frontend_defaults(
            {}, {}, {"npm": {"surfaces": []}}, "2.9.8", "2.0.6"))
        with self.assertRaisesRegex(ReleaseError, "dockerInputs"):
            ReleasePlanner._docker_frontend_defaults(
                {}, {"dockerInputs": {"CEDAR_X": 7}}, {"npm": {"surfaces": []}}, "2.9.8", "2.0.6")

    def test_plan_binds_embedded_allow_scripts_to_captured_cee_source(self):
        allow_scripts = {
            "@parcel/watcher@2.6.0": True,
            "esbuild@0.28.1": True,
        }

        manifest = self.make_planner(allow_scripts=allow_scripts).build(
            release_version="2.9.3",
            next_version="2.9.4-SNAPSHOT",
            train=TRAIN,
            cee_version=PUBLIC_VERSION,
        )

        self.assertIn(
            "cedar-embeddable-editor.js:embedded allowScripts install policy",
            manifest["cee"]["promotionProof"]["allowedMetadataChanges"],
        )

    def test_plan_refuses_a_train_without_complete_docker_evidence(self):
        planner = self.make_planner()
        planner.state.values[f"docker/completed/{TRAIN}.json"][0]["images"].pop()
        with self.assertRaisesRegex(ReleaseError, "27 planned images"):
            planner.build(
                release_version="2.9.3",
                next_version="2.9.4-SNAPSHOT",
                train=TRAIN,
                cee_version=PUBLIC_VERSION,
            )

    def test_only_public_npmjs_packages_are_not_platform_release_repositories(self):
        source = {"repositories": {
            "cedar-parent": "1" * 40,
            "cedar-workspace": "2" * 40,
            "cedar-template-designer": "3" * 40,
            "cedar-embeddable-editor": "4" * 40,
            "cedar-model-typescript-library": "5" * 40,
        }}
        release, maven = ReleasePlanner._release_repositories({
            "repositories": list(source["repositories"]),
            "mavenRepositories": ["cedar-parent"],
        }, source)
        self.assertEqual([
            "cedar-parent",
            "cedar-workspace",
            "cedar-template-designer",
        ], release)
        self.assertEqual(["cedar-parent"], maven)

    def test_release_version_is_verified_not_inferred_from_train(self):
        with self.assertRaisesRegex(ReleaseError, "explicit release"):
            self.make_planner().build(
                release_version="2.9.4",
                next_version="2.9.5-SNAPSHOT",
                train=TRAIN,
                cee_version=PUBLIC_VERSION,
            )

    def test_next_development_version_must_move_forward(self):
        with self.assertRaisesRegex(ReleaseError, "must be newer"):
            self.make_planner().build(
                release_version="2.9.3",
                next_version="2.9.3-SNAPSHOT",
                train=TRAIN,
                cee_version=PUBLIC_VERSION,
            )

    def test_recorded_dev_tarball_hash_is_enforced(self):
        planner = self.make_planner()
        npm_completion, content = planner.state.values[f"npm/completed/{TRAIN}.json"]
        npm_completion = copy.deepcopy(npm_completion)
        npm_completion["packages"][0]["tarballSha256"] = "0" * 64
        planner.state.values[f"npm/completed/{TRAIN}.json"] = (npm_completion, content)
        with self.assertRaisesRegex(ReleaseError, "recorded SHA-256"):
            planner.build(
                release_version="2.9.3",
                next_version="2.9.4-SNAPSHOT",
                train=TRAIN,
                cee_version=PUBLIC_VERSION,
            )


class ReleaseStateAndCliTest(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()

    def test_release_offers_only_the_train_backed_commands(self):
        from org.metadatacenter import release

        group = typer.Typer()
        group.add_typer(release.app, name="release")
        release.app.add_typer(release_train.app)
        result = self.runner.invoke(group, ["release", "--help"])

        self.assertEqual(0, result.exit_code, result.output)
        for command in ("plan", "start", "resume", "status", "abandon"):
            self.assertIn(command, result.output)
        for retired in (
            "preflight", "conclude", "all-in-one", "prepare", "commit", "cleanup",
            "rollback", "check-tools",
        ):
            self.assertNotIn(retired, result.output)

    def test_resume_records_a_named_red_development_acceptance(self):
        @contextmanager
        def quiet(_state):
            yield

        with tempfile.TemporaryDirectory() as directory:
            state = ReleaseState(root=Path(directory))
            state.start(manifest_fixture())
            with patch.object(release_train, "ReleaseState", return_value=state), \
                    patch.object(release_train, "_activate_toolchain"), \
                    patch.object(release_train, "_release_resume_gate_or_exit"), \
                    patch.object(release_train, "release_heartbeat", quiet), \
                    patch.object(release_train, "_drive_release",
                                 side_effect=ReleaseError("stopped after recording")):
                result = self.runner.invoke(release_train.app, [
                    "resume", "--accept-red-development", "cedar-design-tokens=40531448159"])
            self.assertEqual(1, result.exit_code, result.output)
            manifest, _ = state.read_current_manifest()
            self.assertEqual({"cedar-design-tokens": "40531448159"},
                             manifest["acceptances"]["redDevelopment"])

    def test_a_refused_resume_records_no_acceptance(self):
        gated = []

        def refuse(manifest):
            gated.append(manifest["acceptances"]["redDevelopment"])
            raise typer.Exit(1)

        with tempfile.TemporaryDirectory() as directory:
            state = ReleaseState(root=Path(directory))
            state.start(manifest_fixture())
            with patch.object(release_train, "ReleaseState", return_value=state), \
                    patch.object(release_train, "_activate_toolchain"), \
                    patch.object(release_train, "_release_resume_gate_or_exit", refuse):
                result = self.runner.invoke(release_train.app, [
                    "resume", "--accept-red-development", "cedar-design-tokens=40531448159"])
            manifest, _ = state.read_current_manifest()

        self.assertEqual(1, result.exit_code, result.output)
        self.assertEqual([{"cedar-design-tokens": "40531448159"}], gated)
        self.assertNotIn("redDevelopment", manifest.get("acceptances") or {})

    def test_a_malformed_red_development_acceptance_is_refused(self):
        result = self.runner.invoke(
            release_train.app, ["resume", "--accept-red-development", "no-run-id"])
        self.assertEqual(1, result.exit_code)
        self.assertIn("--accept-red-development expects <repository>=<run-id>", result.output)

    def test_transient_retry_is_default_not_a_flag(self):
        for command in ("start", "resume"):
            result = self.runner.invoke(release_train.app, [command, "--help"])
            self.assertEqual(0, result.exit_code, result.output)
            self.assertNotIn("--unattended", result.output)
            self.assertNotIn("--check", result.output)
        result = self.runner.invoke(release_train.app, ["status", "--help"])
        self.assertEqual(0, result.exit_code, result.output)
        self.assertNotIn("--json", result.output)

    def test_state_owns_the_manifest_and_refuses_a_second_active_release(self):
        with tempfile.TemporaryDirectory() as directory:
            state = ReleaseState(root=Path(directory))
            path = state.start(manifest_fixture())
            manifest, current_path = state.read_current_manifest()
            self.assertEqual(path, current_path)
            self.assertEqual("started", manifest["phase"])
            with self.assertRaisesRegex(ReleaseError, "already active"):
                state.start(manifest_fixture())

    def test_start_prunes_every_previous_attempt_and_ledger(self):
        with tempfile.TemporaryDirectory() as directory:
            state = ReleaseState(root=Path(directory))
            old = manifest_fixture()
            old["releaseVersion"] = "2.9.2"
            old_path = state.start(old)
            old_attempt = Path(directory) / "attempts" / "2.9.2" / "001"
            (old_attempt / "workspace").mkdir(parents=True)
            state.update_current_manifest({
                "frontendPreparation": {"workspace": str(old_attempt / "workspace")},
            })
            state.conclude()

            current_path = state.start(manifest_fixture())

            self.assertFalse(old_attempt.exists())
            self.assertFalse(old_path.exists())
            self.assertTrue(current_path.exists())
            self.assertEqual(
                [current_path],
                list((Path(directory) / "releases").iterdir()),
            )

    def test_pruning_a_ledger_keeps_its_stage_timings_for_comparison(self):
        from org.metadatacenter.release_timings import prior_timing_manifest, recorded_timings
        timings = [{"stage": "builds", "attempt": 1, "status": "complete", "workload": "w",
                    "elapsedSeconds": 12.0, "executionSeconds": 12.0,
                    "ciWaitSeconds": 0, "retryWaitSeconds": 0}]
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"CEDAR_RELEASE_STATE_DIR": directory}, clear=False,
        ):
            state = ReleaseState(root=Path(directory))
            old = manifest_fixture()
            old["releaseVersion"] = "2.9.2"
            state.start(old)
            state.update_current_manifest({"stageTimings": timings})
            state.conclude()

            current = manifest_fixture()
            state.start(current)
            state.update_current_manifest({"stageTimings": timings})

            kept = json.loads(state.timing_record_path("2.9.2").read_text())
            self.assertEqual(timings, kept["stageTimings"])
            self.assertEqual("2.9.2", prior_timing_manifest(state, current)["releaseVersion"])
            self.assertEqual(kept, recorded_timings(state, "2.9.2"))
            compared = CliRunner().invoke(release_train.app, ["timings", "--compare", "2.9.2"])
            self.assertEqual(0, compared.exit_code, compared.output)
            self.assertIn("execution delta +0.0s vs 2.9.2", compared.output)
            missing = CliRunner().invoke(release_train.app, ["timings", "--compare", "2.9.1"])
            self.assertEqual(1, missing.exit_code, missing.output)
            self.assertIn("no ledger or timing record holds release 2.9.1", missing.output)

    def test_pruning_keeps_no_record_for_a_ledger_without_timings_or_version(self):
        with tempfile.TemporaryDirectory() as directory:
            state = ReleaseState(root=Path(directory))
            state.start(manifest_fixture())
            (Path(directory) / "releases" / "2.9.2.json").write_text(
                json.dumps({"releaseVersion": "2.9.2"}), encoding="utf-8")
            (Path(directory) / "releases" / "unsafe.json").write_text(
                json.dumps({"releaseVersion": "../2.9.1", "stageTimings": [{"stage": "builds"}]}),
                encoding="utf-8")

            state._prune_obsolete()

            self.assertFalse((Path(directory) / "timings").exists())

    def test_internal_pruning_preserves_only_the_current_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            state = ReleaseState(root=Path(directory))
            current_path = state.start(manifest_fixture())
            current_attempt = Path(directory) / "attempts" / "2.9.3" / "002"
            (current_attempt / "workspace").mkdir(parents=True)
            stale_attempt = Path(directory) / "attempts" / "2.9.3" / "001"
            stale_attempt.mkdir(parents=True)
            state.update_current_manifest({
                "frontendPreparation": {"workspace": str(current_attempt / "workspace")},
            })
            stale_ledger = Path(directory) / "releases" / "2.9.2.json"
            stale_ledger.write_text("{}\n", encoding="utf-8")

            removed = state._prune_obsolete()

            self.assertTrue(current_attempt.is_dir())
            self.assertTrue(current_path.is_file())
            self.assertFalse(stale_attempt.exists())
            self.assertFalse(stale_ledger.exists())
            self.assertEqual([str(stale_attempt)], removed["attempts"])
            self.assertEqual([str(stale_ledger.resolve())], removed["ledgers"])

    @patch.object(ReleasePreflight, "run", return_value=[])
    @patch.object(ReleasePlanner, "build", return_value=manifest_fixture())
    def test_plan_is_side_effect_free(self, build, _preflight):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"CEDAR_RELEASE_STATE_DIR": directory}, clear=False,
        ):
            result = self.runner.invoke(release_train.app, [
                "plan",
                "--version", "2.9.3",
                "--next-version", "2.9.4-SNAPSHOT",
                "--from-train", TRAIN,
                "--cee-version", PUBLIC_VERSION,
                "--ced-version", "0.1.0", "--cevcd-version", "0.1.0",
            ])
            self.assertEqual(0, result.exit_code, result.output)
            self.assertIn("No changes made.", result.output)
            self.assertEqual([], list(Path(directory).iterdir()))
        build.assert_called_once()

    @patch.object(
        ReleaseAcceptance, "_run_development_validator",
        return_value="local train configuration passed",
    )
    @patch.object(ReleaseArtifactPublisher, "ensure_nexus_ready", return_value=None)
    @patch.object(ReleaseArtifactPublisher, "snapshot_tasks", return_value=[])
    @patch.object(ReleaseArtifactPublisher, "tasks", return_value=[])
    @patch.object(ReleaseRemoteIntegrator, "tasks", return_value=[])
    @patch.object(ReleaseRefCreator, "tasks", return_value=[])
    @patch.object(ReleaseBuildValidator, "tasks", return_value=[])
    @patch.object(ReleaseVersionPreparer, "prepare", return_value={"release": {}, "nextDevelopment": {}})
    @patch.object(ReleaseWorkspacePreparer, "prepare", return_value={"attempt": "001"})
    @patch.object(ReleasePreflight, "run", return_value=[])
    @patch.object(ReleasePlanner, "build", return_value=manifest_fixture())
    def test_start_persists_internal_state_and_status_finds_it(
        self, _build, _preflight, _workspace_prepare, _version_prepare, _build_tasks,
        _ref_tasks, _remote_tasks, _artifact_tasks, _snapshot_tasks, _nexus,
        _development,
    ):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"CEDAR_RELEASE_STATE_DIR": directory}, clear=False,
        ):
            start = self.runner.invoke(release_train.app, [
                "start",
                "--version", "2.9.3",
                "--next-version", "2.9.4-SNAPSHOT",
                "--from-train", TRAIN,
                "--cee-version", PUBLIC_VERSION,
                "--ced-version", "0.1.0", "--cevcd-version", "0.1.0",
            ])
            self.assertEqual(0, start.exit_code, start.output)
            self.assertIn("Phase:               accepted", start.output)
            # An accepted release leaves develop advanced and the checkouts behind it, which is
            # what the next train's preflight reads.
            self.assertIn("cedarcli git pull", start.output)
            self.assertIn("cedarcli check ci", start.output)
            self.assertIn("cedarcli test e2e", start.output)
            status = self.runner.invoke(release_train.app, ["status"])
            self.assertEqual(0, status.exit_code, status.output)
            self.assertIn("Release 2.9.3 — COMPLETE", status.output)
            self.assertIn("local-refs", status.output)
            self.assertIn("artifacts", status.output)
            self.assertIn("acceptance", status.output)

    def test_status_separates_legacy_snapshots_from_release_artifacts(self):
        manifest = manifest_fixture()
        manifest.update({
            "phase": "artifacts-published",
            "artifactPublication": {"completedTasks": {
                "maven:nextDevelopment:verify": {
                    "id": "maven:nextDevelopment:verify"},
                "maven:release:verify": {"id": "maven:release:verify"},
            }},
        })

        release_publications, snapshot_publications = release_train._publication_progress(manifest)

        self.assertEqual(1, snapshot_publications)
        self.assertEqual(1, release_publications)
        self.assertEqual("acceptance", release_train._next_release_stage(manifest))

    def test_status_renders_a_frontend_preparation_failure_before_workspace_exists(self):
        manifest = manifest_fixture()
        manifest.update({
            "phase": "frontend-preparation-failed",
            "failure": "consumer preparation failed",
            "lastAttempt": "/tmp/release-attempt",
        })

        with release_train.console.capture() as capture:
            release_train._render_release_status(manifest, Path("/tmp/release.json"))

        output = capture.get()
        self.assertIn("INCOMPLETE", output)
        self.assertIn("consumer preparation failed", output)
        self.assertIn("Run:  cedarcli release resume", output)

    def test_status_watch_reports_active_task_and_stops_at_acceptance(self):
        with tempfile.TemporaryDirectory() as directory:
            state = ReleaseState(root=Path(directory))
            state.start(manifest_fixture())
            state.update_current_manifest({
                "phase": "validating-builds",
                "buildValidation": {
                    "completedTasks": {},
                    "inProgressTask": "release:maven:parent",
                },
            })

            def finish(_delay):
                state.update_current_manifest({"phase": "accepted", "failure": None})

            with state.exclusive(), release_train.console.capture() as capture:
                manifest, _path, code = release_train._watch_release(
                    state, sleeper=finish, interval=0, heartbeat=60,
                )

        self.assertEqual(0, code)
        self.assertEqual("accepted", manifest["phase"])
        self.assertIn("active release:maven:parent", capture.get())

    def test_status_watch_stays_attached_during_a_scheduled_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            state = ReleaseState(root=Path(directory))
            state.start(manifest_fixture())
            state.update_current_manifest({
                "phase": "artifact-publication-failed",
                "failure": "registry returned 503",
                "retry": {
                    "attempt": 1, "maximum": 5, "delaySeconds": 30,
                    "reason": "registry returned 503",
                },
            })

            def finish(_delay):
                state.update_current_manifest({
                    "phase": "accepted", "failure": None, "retry": None,
                })

            with state.exclusive(), release_train.console.capture() as capture:
                manifest, _path, code = release_train._watch_release(
                    state, sleeper=finish, interval=0, heartbeat=60,
                )

        self.assertEqual(0, code)
        self.assertEqual("accepted", manifest["phase"])
        self.assertIn("retry 1/5 in 30s", capture.get())

    def _watch(self, phase, failure=None):
        with tempfile.TemporaryDirectory() as directory:
            state = ReleaseState(root=Path(directory))
            state.start(manifest_fixture())
            state.update_current_manifest({"phase": phase, "failure": failure})
            with release_train.console.capture() as capture:
                _manifest, _path, code = release_train._watch_release(
                    state, sleeper=lambda _delay: self.fail("the watch kept waiting"))
        return code, capture.get()

    def test_a_watch_ends_when_the_controller_stopped_without_a_failure(self):
        code, output = self._watch("validating-builds")

        self.assertEqual(1, code)
        self.assertIn("stopped without recording a failure", " ".join(output.split()))

    def test_a_watch_started_after_acceptance_reports_success(self):
        code, output = self._watch("accepted")

        self.assertEqual(0, code)
        self.assertNotIn("stopped without recording", output)

    def test_a_failure_that_reads_as_markup_is_shown_as_it_was_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            state = ReleaseState(root=Path(directory))
            state.start(manifest_fixture())
            manifest, path = state.update_current_manifest({
                "phase": "build-validation-failed", "failure": "npm [/red] exited [1]"})
            with release_train.console.capture() as capture:
                release_train._render_release_status(manifest, path)

        self.assertIn("npm [/red] exited [1]", capture.get())

    def test_abandon_command_records_the_operator_reason(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"CEDAR_RELEASE_STATE_DIR": directory}, clear=False,
        ):
            state = ReleaseState(root=Path(directory))
            state.start(manifest_fixture())
            state.update_current_manifest({"phase": "local-ref-creation-failed"})

            result = self.runner.invoke(release_train.app, [
                "abandon",
                "--version", "2.9.3",
                "--reason", "superseded by a corrected train",
            ])

            self.assertEqual(0, result.exit_code, result.output)
            self.assertIn("Abandoned release:   2.9.3", result.output)
            manifest, _ = state.read_current_manifest()
            self.assertEqual(
                "superseded by a corrected train",
                manifest["abandonment"]["reason"],
            )


class ReleaseWorkspaceTest(unittest.TestCase):
    def test_shared_components_follow_train_even_when_checkout_pins_are_older(self):
        with tempfile.TemporaryDirectory() as directory:
            cedar_home, manifest = self.make_workspace(directory)
            component = {'name': '@org.metadatacenter/tokens', 'version': '0.1.0-dev.train',
                         'tarball': 'https://registry.example/tokens.tgz', 'integrity': 'sha512-tokens'}
            consumer = {'repository': 'frontend-main', 'manifest': 'package.json',
                        'lock': 'package-lock.json', 'dependency': '@org.metadatacenter/tokens',
                        'package': component}
            manifest['componentWiring'] = [consumer]
            normal_runner = self._successful_runner(manifest['cee']['consumers'])
            def runner(args, **kwargs):
                if args[0] != 'npm':
                    return normal_runner(args, **kwargs)
                self.assertIn('--package-lock-only', args)
                self.assertIn('--ignore-scripts', args)
                root = Path(kwargs['cwd'])
                package = json.loads((root / 'package.json').read_text())
                lock = json.loads((root / 'package-lock.json').read_text())
                dependency = consumer['dependency']
                spec = component['version']
                self.assertIn(f"{dependency}@{spec}", args)
                package['devDependencies'] = {dependency: spec}
                lock['packages']['']['devDependencies'] = {dependency: spec}
                lock['packages']['node_modules/' + dependency] = {
                    'version': component['version'], 'resolved': component['tarball'],
                    'integrity': component['integrity']}
                (root / 'package.json').write_text(json.dumps(package))
                (root / 'package-lock.json').write_text(json.dumps(lock))
                return subprocess.CompletedProcess(args, 0, stdout='', stderr='')
            state = ReleaseState(root=Path(directory) / 'state')
            preparer = ReleaseWorkspacePreparer(state, command_runner=runner,
                                               environment={'CEDAR_HOME': str(cedar_home)})
            result = preparer.prepare(manifest, Path(directory) / 'attempt')
            self.assertEqual(component, result['components'][0]['package'])
            self.assertNotIn('devDependencies', json.loads((cedar_home / 'frontend-main/package.json').read_text()))

    def prepare_retained_component(self, directory, tarball):
        """Wire one component whose release copy lives in the retained registry."""
        cedar_home, manifest = self.make_workspace(directory)
        component = {'name': '@org.metadatacenter/tokens', 'version': '0.1.0-dev.train',
                     'tarball': tarball, 'integrity': 'sha512-tokens',
                     'registry': NEXUS_NPM_RETAINED_REGISTRY}
        dependency = '@org.metadatacenter/tokens'
        manifest['componentWiring'] = [{
            'repository': 'frontend-main', 'manifest': 'package.json', 'lock': 'package-lock.json',
            'dependency': dependency, 'package': component}]
        manifest['publicationPlan'] = {'npm': {'retainedRegistry': NEXUS_NPM_RETAINED_REGISTRY}}
        normal_runner = self._successful_runner(manifest['cee']['consumers'])
        commands = []

        def runner(args, **kwargs):
            if args[0] != 'npm':
                return normal_runner(args, **kwargs)
            commands.append(args)
            root = Path(kwargs['cwd'])
            package = json.loads((root / 'package.json').read_text())
            lock = json.loads((root / 'package-lock.json').read_text())
            package['dependencies'][dependency] = component['version']
            lock['packages']['']['dependencies'][dependency] = component['version']
            lock['packages']['node_modules/' + dependency] = {
                'version': component['version'], 'resolved': tarball,
                'integrity': component['integrity']}
            (root / 'package.json').write_text(json.dumps(package))
            (root / 'package-lock.json').write_text(json.dumps(lock))
            return subprocess.CompletedProcess(args, 0, stdout='', stderr='')

        preparer = ReleaseWorkspacePreparer(
            ReleaseState(root=Path(directory) / 'state'), command_runner=runner,
            environment={'CEDAR_HOME': str(cedar_home)})
        return preparer.prepare(manifest, Path(directory) / 'attempt'), commands

    def test_retained_components_resolve_their_scope_from_the_retained_registry(self):
        retained = (f"{NEXUS_NPM_RETAINED_REGISTRY}@org.metadatacenter/tokens/-/"
                    "tokens-0.1.0-dev.train.tgz")
        with tempfile.TemporaryDirectory() as directory:
            result, commands = self.prepare_retained_component(directory, retained)
        [command] = commands
        self.assertIn(f"--@org.metadatacenter:registry={NEXUS_NPM_RETAINED_REGISTRY}", command)
        self.assertEqual(retained, result['components'][0]['package']['tarball'])

    def test_the_model_a_component_follows_is_installed_under_its_alias_from_the_retained_registry(self):
        # A component names the model unscoped and installs the scoped package under that alias,
        # so the release pins the alias, and the scope override is what reaches the retained copy.
        name = '@org.metadatacenter/cedar-model-typescript-library'
        dependency = 'cedar-model-typescript-library'
        version = '1.0.18-dev.train'
        retained = f"{NEXUS_NPM_RETAINED_REGISTRY}{name}/-/cedar-model-typescript-library-{version}.tgz"
        spec = f"npm:{name}@{version}"
        with tempfile.TemporaryDirectory() as directory:
            cedar_home, manifest = self.make_workspace(directory)
            model = {'name': name, 'version': version, 'tarball': retained,
                     'integrity': 'sha512-model', 'registry': NEXUS_NPM_RETAINED_REGISTRY}
            manifest['componentWiring'] = [{
                'repository': 'frontend-main', 'manifest': 'package.json',
                'lock': 'package-lock.json', 'dependency': dependency, 'package': model}]
            manifest['publicationPlan'] = {'npm': {'retainedRegistry': NEXUS_NPM_RETAINED_REGISTRY}}
            normal_runner = self._successful_runner(manifest['cee']['consumers'])
            commands = []

            def runner(args, **kwargs):
                if args[0] != 'npm':
                    return normal_runner(args, **kwargs)
                commands.append(args)
                root = Path(kwargs['cwd'])
                package = json.loads((root / 'package.json').read_text())
                lock = json.loads((root / 'package-lock.json').read_text())
                package['dependencies'][dependency] = spec
                lock['packages']['']['dependencies'][dependency] = spec
                lock['packages']['node_modules/' + dependency] = {
                    'name': name, 'version': version, 'resolved': retained,
                    'integrity': model['integrity']}
                (root / 'package.json').write_text(json.dumps(package))
                (root / 'package-lock.json').write_text(json.dumps(lock))
                return subprocess.CompletedProcess(args, 0, stdout='', stderr='')

            preparer = ReleaseWorkspacePreparer(
                ReleaseState(root=Path(directory) / 'state'), command_runner=runner,
                environment={'CEDAR_HOME': str(cedar_home)})
            result = preparer.prepare(manifest, Path(directory) / 'attempt')
        [command] = commands
        self.assertIn(f"{dependency}@{spec}", command)
        self.assertIn(f"--@org.metadatacenter:registry={NEXUS_NPM_RETAINED_REGISTRY}", command)
        self.assertEqual(retained, result['components'][0]['package']['tarball'])

    def test_a_release_lockfile_pinning_the_train_registry_is_refused(self):
        purged = ("https://nexus.bmir.stanford.edu/repository/npm-cedar/"
                  "@org.metadatacenter/tokens/-/tokens-0.1.0-dev.train.tgz")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ReleaseError, "frontend-main/package-lock.json pins "
                                                      "@org.metadatacenter/tokens@0.1.0-dev.train"):
                self.prepare_retained_component(directory, purged)

    REPOSITORY_CONSUMERS = {
        "frontend-main": [("main", "package.json", "package-lock.json")],
        "frontend-workspace": [("workspace", "package.json", "package-lock.json")],
        "frontend-bridging": [("bridging", "src/package.json", "src/package-lock.json")],
        "frontend-openview": [("openview", "src/package.json", "src/package-lock.json")],
        "frontend-demo": [
            ("angular", "angular/package.json", "angular/package-lock.json"),
            ("ember", "ember/package.json", "ember/package-lock.json"),
            ("react", "react/package.json", "react/package-lock.json"),
        ],
    }

    @staticmethod
    def _write_consumer(root, manifest_path, lock_path, version=DEV_VERSION):
        spec = f"npm:{DEV_CEE_NAME}@{version}"
        manifest = root / manifest_path
        lock = root / lock_path
        manifest.parent.mkdir(parents=True, exist_ok=True)
        lock.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({
            "dependencies": {"cedar-embeddable-editor": spec},
        }, indent=2) + "\n", encoding="utf-8")
        lock.write_text(json.dumps({
            "packages": {
                "": {"dependencies": {"cedar-embeddable-editor": spec}},
                "node_modules/cedar-embeddable-editor": {
                    "version": version,
                    "resolved": "https://nexus.bmir.stanford.edu/repository/npm-cedar/dev.tgz",
                    "integrity": "sha512-dev",
                },
            },
        }, indent=2) + "\n", encoding="utf-8")

    @staticmethod
    def _commit_repository(root):
        subprocess.run(["git", "init", "--quiet", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
        subprocess.run([
            "git", "-C", str(root), "config", "user.email", "test@example.org",
        ], check=True)
        subprocess.run(["git", "-C", str(root), "add", "."], check=True)
        subprocess.run([
            "git", "-C", str(root), "commit", "--quiet", "-m", "fixture",
        ], check=True)
        return subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True, text=True, capture_output=True,
        ).stdout.strip()

    def make_workspace(self, directory):
        cedar_home = Path(directory) / "CEDAR"
        consumers = []
        revisions = {}
        for repository, entries in self.REPOSITORY_CONSUMERS.items():
            root = cedar_home / repository
            root.mkdir(parents=True)
            for label, manifest_path, lock_path in entries:
                self._write_consumer(root, manifest_path, lock_path)
                consumers.append({
                    "label": label,
                    "repository": repository,
                    "manifest": manifest_path,
                    "lock": lock_path,
                })
            revisions[repository] = self._commit_repository(root)
            for consumer in consumers:
                if consumer["repository"] == repository:
                    consumer["revision"] = revisions[repository]
        development = cedar_home / "cedar-development"
        helper = development / "ops" / "release" / "propagate-cee-release.mjs"
        helper.parent.mkdir(parents=True)
        helper.write_text("// exact train helper\n", encoding="utf-8")
        revisions["cedar-development"] = self._commit_repository(development)
        manifest = manifest_fixture()
        manifest["sourceRepositories"] = revisions
        manifest["cee"]["consumers"] = consumers
        return cedar_home, manifest

    @staticmethod
    def _successful_runner(consumers):
        def run(args, **kwargs):
            if args[0] != "node":
                return subprocess.run(args, **kwargs)
            if "--apply" in args:
                workspace = Path(kwargs["env"]["CEDAR_HOME"])
                for consumer in consumers:
                    manifest_path = workspace / consumer["repository"] / consumer["manifest"]
                    lock_path = workspace / consumer["repository"] / consumer["lock"]
                    package = json.loads(manifest_path.read_bytes())
                    lock = json.loads(lock_path.read_bytes())
                    package["dependencies"]["cedar-embeddable-editor"] = PUBLIC_VERSION
                    lock["packages"][""]["dependencies"]["cedar-embeddable-editor"] = PUBLIC_VERSION
                    installed = lock["packages"]["node_modules/cedar-embeddable-editor"]
                    installed.update({
                        "version": PUBLIC_VERSION,
                        "resolved": (
                            "https://registry.npmjs.org/cedar-embeddable-editor/"
                            f"-/cedar-embeddable-editor-{PUBLIC_VERSION}.tgz"
                        ),
                        "integrity": "sha512-public",
                    })
                    manifest_path.write_text(
                        json.dumps(package, indent=2) + "\n", encoding="utf-8",
                    )
                    lock_path.write_text(
                        json.dumps(lock, indent=2) + "\n", encoding="utf-8",
                    )
            return subprocess.CompletedProcess(args, 0, stdout="ok\n", stderr="")
        return run

    def test_preparation_clones_exact_commits_and_only_rewires_isolated_consumers(self):
        with tempfile.TemporaryDirectory() as directory:
            cedar_home, manifest = self.make_workspace(directory)
            state = ReleaseState(root=Path(directory) / "state")
            state.start(manifest)
            runner = self._successful_runner(manifest["cee"]["consumers"])
            preparer = ReleaseWorkspacePreparer(
                state, command_runner=runner, environment={"CEDAR_HOME": str(cedar_home)},
            )
            completed = prepare_active_release(state, preparer)
            self.assertEqual("frontends-prepared", completed["phase"])
            preparation = completed["frontendPreparation"]
            self.assertEqual(7, len(preparation["consumers"]))
            self.assertEqual("001", preparation["attempt"])
            original = json.loads((cedar_home / "frontend-main" / "package.json").read_bytes())
            self.assertIn("-dev.", original["dependencies"]["cedar-embeddable-editor"])
            isolated = Path(preparation["workspace"]) / "frontend-main" / "package.json"
            self.assertEqual(
                PUBLIC_VERSION,
                json.loads(isolated.read_bytes())["dependencies"]["cedar-embeddable-editor"],
            )

    def test_preparation_accepts_consumers_already_pinned_to_public_cee(self):
        with tempfile.TemporaryDirectory() as directory:
            cedar_home, manifest = self.make_workspace(directory)
            runner = self._successful_runner(manifest["cee"]["consumers"])
            runner(
                ["node", "propagate-cee-release.mjs", "--apply", PUBLIC_VERSION],
                env={"CEDAR_HOME": str(cedar_home)},
            )
            repositories = {
                consumer["repository"] for consumer in manifest["cee"]["consumers"]
            }
            for repository in repositories:
                manifest["sourceRepositories"][repository] = self._commit_repository(
                    cedar_home / repository
                )

            state = ReleaseState(root=Path(directory) / "state")
            state.start(manifest)
            preparer = ReleaseWorkspacePreparer(
                state, command_runner=runner, environment={"CEDAR_HOME": str(cedar_home)},
            )

            completed = prepare_active_release(state, preparer)

            self.assertEqual("frontends-prepared", completed["phase"])
            prepared = completed["frontendPreparation"]["repositories"]
            for repository in repositories:
                self.assertEqual([], prepared[repository]["changedFiles"])

    def test_consumer_preparation_forces_strict_install_script_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            cedar_home, manifest = self.make_workspace(directory)
            delegate = self._successful_runner(manifest["cee"]["consumers"])
            node_environments = []

            def runner(args, **kwargs):
                if args[0] == "node":
                    node_environments.append(kwargs["env"].copy())
                return delegate(args, **kwargs)

            state = ReleaseState(root=Path(directory) / "state")
            state.start(manifest)
            prepare_active_release(
                state,
                ReleaseWorkspacePreparer(
                    state, command_runner=runner,
                    environment={"CEDAR_HOME": str(cedar_home)},
                ),
            )

        self.assertTrue(node_environments)
        self.assertTrue(all(
            environment["NPM_CONFIG_STRICT_ALLOW_SCRIPTS"] == "true"
            for environment in node_environments
        ))

    def test_failed_attempt_is_retained_and_resume_uses_a_new_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            cedar_home, manifest = self.make_workspace(directory)
            state = ReleaseState(root=Path(directory) / "state")
            state.start(manifest)

            def fail_node(args, **kwargs):
                if args[0] == "node":
                    return subprocess.CompletedProcess(args, 1, stdout="", stderr="npm failed")
                return subprocess.run(args, **kwargs)

            failed_preparer = ReleaseWorkspacePreparer(
                state, command_runner=fail_node, environment={"CEDAR_HOME": str(cedar_home)},
            )
            with self.assertRaisesRegex(ReleaseError, "npm failed"):
                prepare_active_release(state, failed_preparer)
            failed, _ = state.read_current_manifest()
            self.assertEqual("frontend-preparation-failed", failed["phase"])
            self.assertTrue(Path(failed["lastAttempt"]).is_dir())

            successful = ReleaseWorkspacePreparer(
                state,
                command_runner=self._successful_runner(manifest["cee"]["consumers"]),
                environment={"CEDAR_HOME": str(cedar_home)},
            )
            completed = prepare_active_release(state, successful)
            self.assertEqual("002", completed["frontendPreparation"]["attempt"])


class ReleaseVersionPreparationTest(unittest.TestCase):
    def test_platform_npm_repositories_have_root_version_surfaces(self):
        repositories = (
            "cedar-workspace",
            "cedar-template-designer",
        )
        for repository in repositories:
            with self.subTest(repository=repository), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                package = {"name": repository, "version": "2.9.10-SNAPSHOT"}
                lock = {
                    "name": repository,
                    "version": "2.9.10-SNAPSHOT",
                    "packages": {"": {"name": repository, "version": "2.9.10-SNAPSHOT"}},
                }
                (root / "package.json").write_text(
                    json.dumps(package) + "\n", encoding="utf-8")
                (root / "package-lock.json").write_text(
                    json.dumps(lock) + "\n", encoding="utf-8")

                changed = ReleaseVersionPreparer._stamp_versions(
                    repository, root, "2.9.10-SNAPSHOT", "2.9.10", set())

                self.assertEqual({"package.json", "package-lock.json"}, changed)
                self.assertEqual(
                    "2.9.10", json.loads((root / "package.json").read_bytes())["version"])
                stamped_lock = json.loads((root / "package-lock.json").read_bytes())
                self.assertEqual("2.9.10", stamped_lock["version"])
                self.assertEqual("2.9.10", stamped_lock["packages"][""]["version"])

    def test_version_stamping_refreshes_train_lock_baselines(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            lock = workspace / "frontend" / "package-lock.json"
            lock.parent.mkdir()
            lock.write_text('{"version":"2.9.7-SNAPSHOT"}\n', encoding="utf-8")
            config = workspace / "cedar-development" / "ops" / "build" / "frontend-train.json"
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({"auditBaselines": [{
                "repository": "frontend", "lock": "package-lock.json",
                "sha256": "0" * 64,
            }]}) + "\n", encoding="utf-8")

            changed = ReleaseVersionPreparer._refresh_train_audit_baselines(workspace)

            self.assertTrue(changed)
            recorded = json.loads(config.read_bytes())["auditBaselines"][0]["sha256"]
            self.assertEqual(release_train._file_sha256(lock), recorded)

    def make_sources(self, directory):
        cedar_home = Path(directory) / "CEDAR"
        source_version = "2.9.3-SNAPSHOT"
        files = {
            "maven-repo": {
                "pom.xml": (
                    "<project><version>2.9.3-SNAPSHOT</version>"
                    "<properties><cedar.version>2.9.3-SNAPSHOT</cedar.version></properties>"
                    "</project>\n"
                ),
                "module/pom.xml": (
                    "<project><parent><version>2.9.3-SNAPSHOT</version></parent></project>\n"
                ),
            },
            "cedar-terminology-server": {
                "pom.xml": (
                    "<project><version>2.9.3-SNAPSHOT</version></project>\n"
                ),
                (
                    "cedar-terminology-server-application/src/main/resources/"
                    "assets/swagger-api/swagger.json"
                ): '{"info":{"version" : "2.9.3-SNAPSHOT"}}\n',
                (
                    "cedar-terminology-server-application/src/main/resources/"
                    "assets/swagger-api/swagger.yaml"
                ): "info:\n  version: 2.9.3-SNAPSHOT\n",
            },
            "cedar-resource-server": {
                "pom.xml": (
                    "<project><version>2.9.3-SNAPSHOT</version></project>\n"
                ),
                (
                    "cedar-resource-server-application/src/main/resources/"
                    "assets/swagger-api/swagger.json"
                ): '{"info":{"version" : "2.9.3-SNAPSHOT"}}\n',
                (
                    "cedar-resource-server-application/src/main/resources/"
                    "assets/swagger-api/swagger.yaml"
                ): "info:\n  version: 2.9.3-SNAPSHOT\n",
            },
            "cedar-template-editor": {},
            "cedar-development": {
                "bin/util/set-env-generic.sh": f"export CEDAR_VERSION={source_version}\n",
            },
            "cedar-docker-build": {
                "frontend/Dockerfile": f"ENV CEDAR_VERSION={source_version}\n",
                "dynamic/Dockerfile": "ENV CEDAR_VERSION=${CEDAR_MAVEN_VERSION}\n",
                "bin/cedar-images-base.sh": (
                    f"export IMAGE_VERSION={source_version}\n"
                    f"export CEDAR_MAVEN_VERSION={source_version}\n"
                    "export CEDAR_TEMPLATE_EDITOR_NPM_VERSION=2.9.2-dev.202608010000.gold.p4\n"
                    "export CEDAR_WORKSPACE_NPM_VERSION=2.9.2-dev.202608010000.gold.p4\n"
                    "export CEDAR_OPENVIEW_CEE_NPM_VERSION=2.0.2-dev.202608010000.gold\n"
                ),
            },
            "cedar-docker-deploy": {
                "stack/.env": f"CEDAR_DOCKER_VERSION={source_version}\n",
            },
            "cedar-cli": {"README.md": "plain repository\n"},
        }
        package = {
            "name": "cedar-template-editor",
            "version": source_version,
            "dependencies": {},
        }
        lock = {
            "name": "cedar-template-editor",
            "version": source_version,
            "packages": {"": {"version": source_version, "dependencies": {}}},
        }
        files["cedar-template-editor"] = {
            "package.json": json.dumps(package, indent=2) + "\n",
            "package-lock.json": json.dumps(lock, indent=2) + "\n",
        }
        revisions = {}
        for repository, repository_files in files.items():
            root = cedar_home / repository
            for relative, content in repository_files.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            revisions[repository] = ReleaseWorkspaceTest._commit_repository(root)
        return cedar_home, revisions

    def test_stamps_release_and_next_variants_from_the_same_exact_commits(self):
        with tempfile.TemporaryDirectory() as directory:
            cedar_home, revisions = self.make_sources(directory)
            state = ReleaseState(root=Path(directory) / "state")
            workspace_preparer = ReleaseWorkspacePreparer(
                state, environment={"CEDAR_HOME": str(cedar_home)},
            )
            release_workspace = Path(directory) / "attempt" / "workspace"
            for repository, revision in revisions.items():
                workspace_preparer._clone(
                    repository, revision, release_workspace / repository,
                )
            release_manifest = release_workspace / "cedar-template-editor" / "package.json"
            release_lock = release_workspace / "cedar-template-editor" / "package-lock.json"
            package = json.loads(release_manifest.read_bytes())
            lock = json.loads(release_lock.read_bytes())
            package["dependencies"]["cedar-embeddable-editor"] = PUBLIC_VERSION
            lock["packages"][""]["dependencies"]["cedar-embeddable-editor"] = PUBLIC_VERSION
            release_manifest.write_text(json.dumps(package, indent=2) + "\n", encoding="utf-8")
            release_lock.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
            manifest = manifest_fixture()
            manifest.update({
                "sourceRepositories": revisions,
                "releaseRepositories": [
                    repository for repository in revisions if repository != "cedar-cli"
                ],
                "mavenRepositories": [
                    "maven-repo",
                    "cedar-resource-server",
                    "cedar-terminology-server",
                ],
                "frontendPreparation": {
                    "workspace": str(release_workspace),
                    "consumers": [{
                        "repository": "cedar-template-editor",
                        "manifest": "package.json",
                        "lock": "package-lock.json",
                        "manifestSha256": release_train._file_sha256(release_manifest),
                        "lockSha256": release_train._file_sha256(release_lock),
                    }],
                },
            })
            manifest["cee"]["consumers"] = [{
                "repository": "cedar-template-editor",
                "manifest": "package.json",
                "lock": "package-lock.json",
            }]
            manifest["dockerFrontendDefaults"] = {
                "release": {
                    "CEDAR_TEMPLATE_EDITOR_NPM_VERSION": "2.9.3",
                    "CEDAR_WORKSPACE_NPM_VERSION": "2.9.3-dev.202608262030.gwork.p4",
                    "CEDAR_OPENVIEW_CEE_NPM_VERSION": PUBLIC_VERSION,
                },
                "nextDevelopment": {
                    "CEDAR_TEMPLATE_EDITOR_NPM_VERSION": "2.9.3-dev.202608262030.gmain.p4",
                    "CEDAR_WORKSPACE_NPM_VERSION": "2.9.3-dev.202608262030.gwork.p4",
                    "CEDAR_OPENVIEW_CEE_NPM_VERSION": DEV_VERSION,
                },
            }
            result = ReleaseVersionPreparer(
                state, workspace_preparer=workspace_preparer,
            ).prepare(manifest)

            release_package = json.loads(
                (release_workspace / "cedar-template-editor" / "package.json").read_bytes()
            )
            next_workspace = Path(result["nextDevelopment"]["workspace"])
            self.assertEqual(
                "plain repository\n",
                (next_workspace / "cedar-cli" / "README.md").read_text(encoding="utf-8"),
            )
            next_package = json.loads(
                (next_workspace / "cedar-template-editor" / "package.json").read_bytes()
            )
            self.assertEqual("2.9.3", release_package["version"])
            self.assertEqual("2.9.4-SNAPSHOT", next_package["version"])
            self.assertEqual(
                PUBLIC_VERSION,
                release_package["dependencies"]["cedar-embeddable-editor"],
            )
            self.assertEqual(
                PUBLIC_VERSION,
                next_package["dependencies"]["cedar-embeddable-editor"],
            )
            self.assertIn(
                "<version>2.9.3</version>",
                (release_workspace / "maven-repo" / "pom.xml").read_text(),
            )
            self.assertIn(
                "<version>2.9.4-SNAPSHOT</version>",
                (next_workspace / "maven-repo" / "pom.xml").read_text(),
            )
            release_swagger = (
                release_workspace / "cedar-terminology-server"
                / "cedar-terminology-server-application/src/main/resources/assets/"
                "swagger-api/swagger.json"
            )
            next_swagger = (
                next_workspace / "cedar-terminology-server"
                / "cedar-terminology-server-application/src/main/resources/assets/"
                "swagger-api/swagger.yaml"
            )
            self.assertIn('"version" : "2.9.3"', release_swagger.read_text())
            self.assertIn("version: 2.9.4-SNAPSHOT", next_swagger.read_text())
            self.assertIn(
                release_swagger.relative_to(
                    release_workspace / "cedar-terminology-server"
                ).as_posix(),
                result["release"]["repositories"]["cedar-terminology-server"][
                    "changedFiles"
                ],
            )
            release_resource_swagger = (
                release_workspace / "cedar-resource-server"
                / "cedar-resource-server-application/src/main/resources/assets/"
                "swagger-api/swagger.yaml"
            )
            next_resource_swagger = (
                next_workspace / "cedar-resource-server"
                / "cedar-resource-server-application/src/main/resources/assets/"
                "swagger-api/swagger.json"
            )
            self.assertIn("version: 2.9.3", release_resource_swagger.read_text())
            self.assertIn(
                '"version" : "2.9.4-SNAPSHOT"',
                next_resource_swagger.read_text(),
            )
            self.assertIn(
                release_resource_swagger.relative_to(
                    release_workspace / "cedar-resource-server"
                ).as_posix(),
                result["release"]["repositories"]["cedar-resource-server"][
                    "changedFiles"
                ],
            )
            self.assertIn(
                "${CEDAR_MAVEN_VERSION}",
                (release_workspace / "cedar-docker-build" / "dynamic" / "Dockerfile").read_text(),
            )
            release_docker_versions = (
                release_workspace / "cedar-docker-build" / "bin" / "cedar-images-base.sh"
            ).read_text()
            next_docker_versions = (
                next_workspace / "cedar-docker-build" / "bin" / "cedar-images-base.sh"
            ).read_text()
            for variable in ("IMAGE_VERSION", "CEDAR_MAVEN_VERSION"):
                self.assertIn(f"export {variable}=2.9.3", release_docker_versions)
                self.assertIn(f"export {variable}=2.9.4-SNAPSHOT", next_docker_versions)
            self.assertIn(
                "export CEDAR_TEMPLATE_EDITOR_NPM_VERSION=2.9.3\n", release_docker_versions)
            self.assertIn(
                f"export CEDAR_OPENVIEW_CEE_NPM_VERSION={PUBLIC_VERSION}\n",
                release_docker_versions)
            self.assertIn(
                "export CEDAR_TEMPLATE_EDITOR_NPM_VERSION=2.9.3-dev.202608262030.gmain.p4\n",
                next_docker_versions)
            self.assertIn(
                f"export CEDAR_OPENVIEW_CEE_NPM_VERSION={DEV_VERSION}\n", next_docker_versions)
            for content in (release_docker_versions, next_docker_versions):
                self.assertIn(
                    "export CEDAR_WORKSPACE_NPM_VERSION=2.9.3-dev.202608262030.gwork.p4\n",
                    content)
                self.assertNotIn("gold", content)
            original_package = json.loads(
                (cedar_home / "cedar-template-editor" / "package.json").read_bytes()
            )
            self.assertEqual("2.9.3-SNAPSHOT", original_package["version"])

    @staticmethod
    def prepare_with_model_library(directory, pom):
        """Prepare one release repository beside the model library, which the release omits."""
        cedar_home = Path(directory) / "CEDAR"
        sources = {
            "maven-repo": {"pom.xml": "<project><version>2.9.3-SNAPSHOT</version></project>\n"},
            MODEL_LIBRARY: {CONFORMANCE_POM: pom, "package.json": '{"version": "1.0.24"}\n'},
        }
        revisions = {}
        for repository, repository_files in sources.items():
            root = cedar_home / repository
            for relative, content in repository_files.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            revisions[repository] = ReleaseWorkspaceTest._commit_repository(root)
        state = ReleaseState(root=Path(directory) / "state")
        workspace_preparer = ReleaseWorkspacePreparer(
            state, environment={"CEDAR_HOME": str(cedar_home)},
        )
        release_workspace = Path(directory) / "attempt" / "workspace"
        workspace_preparer._clone(
            "maven-repo", revisions["maven-repo"], release_workspace / "maven-repo")
        manifest = manifest_fixture()
        manifest.update({
            "sourceRepositories": revisions,
            "releaseRepositories": ["maven-repo"],
            "mavenRepositories": ["maven-repo"],
            "frontendPreparation": {"workspace": str(release_workspace), "consumers": []},
        })
        result = ReleaseVersionPreparer(
            state, workspace_preparer=workspace_preparer,
        ).prepare(manifest)
        return result, release_workspace, Path(result["nextDevelopment"]["workspace"])

    def test_next_development_advances_the_model_library_conformance_pom(self):
        """CED's conformance gate resolves the POM's two libraries from Nexus at develop's version."""
        with tempfile.TemporaryDirectory() as directory:
            result, release_workspace, next_workspace = self.prepare_with_model_library(
                directory, conformance_pom("2.9.3-SNAPSHOT"))

            stamped = (next_workspace / MODEL_LIBRARY / CONFORMANCE_POM).read_text(
                encoding="utf-8")
            self.assertEqual(conformance_pom("2.9.4-SNAPSHOT"), stamped)
            record = result["nextDevelopment"]["repositories"][MODEL_LIBRARY]
            self.assertEqual([CONFORMANCE_POM], record["changedFiles"])
            self.assertEqual(
                release_train._file_sha256(next_workspace / MODEL_LIBRARY / CONFORMANCE_POM),
                record["fileSha256"][CONFORMANCE_POM])
            # The library releases itself: no release variant, so no release commit or tag.
            self.assertNotIn(MODEL_LIBRARY, result["release"]["repositories"])
            self.assertFalse((release_workspace / MODEL_LIBRARY).exists())

    def test_a_conformance_pom_off_the_train_source_version_is_refused(self):
        """A POM naming another version is drift to report, not a value to overwrite."""
        stale = conformance_pom("2.9.3-SNAPSHOT", artifact_version="2.9.2-SNAPSHOT")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(
                ReleaseError,
                "pom.xml does not name cedar-artifact-library at train source version "
                "2.9.3-SNAPSHOT exactly once",
            ):
                self.prepare_with_model_library(directory, stale)

    def test_partial_version_failure_is_recorded_for_a_fresh_resume_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            state = ReleaseState(root=Path(directory))
            manifest = manifest_fixture()
            manifest["phase"] = "frontends-prepared"
            state.start(manifest)
            state.update_current_manifest({"phase": "frontends-prepared"})

            class FailingPreparer:
                def prepare(self, _manifest):
                    raise ReleaseError("version stamp failed")

            from org.metadatacenter.release_train import prepare_active_release_versions
            with self.assertRaisesRegex(ReleaseError, "version stamp failed"):
                prepare_active_release_versions(state, FailingPreparer())
            failed, _ = state.read_current_manifest()
            self.assertEqual("version-preparation-failed", failed["phase"])


class ReleaseBuildValidationTest(unittest.TestCase):
    def setUp(self):
        # These tests inject simulated Maven execution. A separate developer test
        # run must not change their verdict through the host's process inventory.
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        contexts.enter_context(patch(
            "org.metadatacenter.util.BuildSafety.embedded_mongo_processes", return_value=[]))

    def make_manifest(self, directory, include_frontend=False):
        attempt = Path(directory) / "attempt"
        variants = {}
        release_repositories = ["cedar-parent"]
        for variant, version in (
            ("release", "2.9.3"),
            ("nextDevelopment", "2.9.4-SNAPSHOT"),
        ):
            workspace = attempt / ("workspace" if variant == "release" else "next-workspace")
            parent = workspace / "cedar-parent"
            parent.mkdir(parents=True)
            wrapper = parent / "mvnw"
            wrapper.write_text("#!/bin/sh\n", encoding="utf-8")
            if include_frontend:
                frontend = workspace / "cedar-template-editor"
                frontend.mkdir()
                (frontend / "package.json").write_text("{}\n", encoding="utf-8")
                (frontend / "package-lock.json").write_text("{}\n", encoding="utf-8")
            variants[variant] = {"version": version, "workspace": str(workspace)}
        if include_frontend:
            release_repositories.append("cedar-template-editor")
        manifest = manifest_fixture()
        manifest.update({
            "phase": "versions-prepared",
            "releaseRepositories": release_repositories,
            "mavenPhases": [{"name": "parent", "repository": "cedar-parent"}],
            "frontendPreparation": {"workspace": variants["release"]["workspace"]},
            "versionPreparation": variants,
        })
        return manifest

    def test_build_plan_runs_release_tests_and_only_skips_next_tests(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = self.make_manifest(directory, include_frontend=True)
            validator = ReleaseBuildValidator(ReleaseState(root=Path(directory) / "state"))
            tasks = validator.tasks(manifest)
            release_maven = next(task for task in tasks if task["id"] == "release:maven:parent")
            next_maven = next(
                task for task in tasks if task["id"] == "nextDevelopment:maven:parent"
            )
            manifest["buildConcurrency"] = {"mavenThreads": 2}
            threaded = validator.tasks(manifest)
            self.assertTrue(all(t["command"][-2:] == ["-T", "2"] or "-T" in t["command"]
                                for t in threaded if t["kind"] == "maven"))
            self.assertNotIn("-DskipTests", release_maven["command"])
            self.assertIn("-DskipTests", next_maven["command"])
            self.assertTrue(release_maven["tests"])
            self.assertIn("release:npm:template-editor:install", {task["id"] for task in tasks})
            self.assertIn(
                "nextDevelopment:npm:template-editor:install", {task["id"] for task in tasks},
            )

    def test_prepared_demo_checks_precede_build_and_maven_in_both_variants(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = self.make_manifest(directory)
            manifest["releaseRepositories"].append("cedar-component-demo")
            for variant in manifest["versionPreparation"].values():
                for surface in release_train.FRONTEND_BUILD_SURFACES:
                    if surface["repository"] != "cedar-component-demo":
                        continue
                    root = Path(variant["workspace"]) / surface["repository"] / surface["directory"]
                    root.mkdir(parents=True)
                    (root / "package.json").write_text("{}")
                    (root / "package-lock.json").write_text("{}")
            tasks = ReleaseBuildValidator(ReleaseState(root=Path(directory) / "state")).tasks(manifest)
            release_selected = [task for task in tasks if task["variant"] == "release"]
            self.assertEqual("maven", release_selected[-1]["kind"])
            for demo in ("angular", "ember", "react"):
                group = [task for task in release_selected if f":cee-demo-{demo}:" in task["id"]]
                self.assertEqual(["npm-install", "frontend-verification",
                                  "frontend-verification", "frontend-build"],
                                 [task["kind"] for task in group])
                self.assertTrue(group[2]["tests"])
                self.assertEqual("test:ember" if demo == "ember" else "test",
                                 group[2]["command"][-1])
            next_selected = [task for task in tasks if task["variant"] == "nextDevelopment"]
            self.assertEqual("maven", next_selected[-1]["kind"])
            for demo in ("angular", "ember", "react"):
                group = [task for task in next_selected if f":cee-demo-{demo}:" in task["id"]]
                self.assertEqual(["npm-install", "frontend-build"], [task["kind"] for task in group])

    def test_resume_uses_the_recorded_frontend_recipe(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = self.make_manifest(directory, include_frontend=True)
            manifest['frontendSurfaces'] = [dict(id='recorded', repository='cedar-template-editor',
                directory='.', install=[], build=[], verify=[['npm','run','recorded-check']])]
            tasks = ReleaseBuildValidator(ReleaseState(root=Path(directory) / 'state')).tasks(manifest)
            checks = [task for task in tasks if task['kind']=='frontend-verification']
            self.assertEqual(1, len(checks))
            self.assertEqual('release', checks[0]['variant'])
            self.assertEqual(['npm','run','recorded-check'], checks[0]['command'])

    def test_a_staged_build_runs_last_and_records_the_bytes_it_staged(self):
        # The Designer's image serves components the package must carry, and Git ignores them.
        # The release stages them after the surface's checks and records exactly what it staged.
        with tempfile.TemporaryDirectory() as directory:
            manifest = self.make_manifest(directory, include_frontend=True)
            manifest['frontendSurfaces'] = [dict(
                id='designer', repository='cedar-template-editor', directory='.', install=[],
                build=[], verify=[['npm', 'run', 'prepare:components'], ['npm', 'test']])]
            manifest['publicationPlan'] = {'npm': {'surfaces': [dict(
                id='designer', repository='cedar-template-editor', directory='.',
                stagedBuild={'command': ['npm', 'run', 'prepare:components'],
                             'outputs': ['app/components', 'app/host']})]}}

            def stage(task, _environment):
                for relative in task['stagedOutputs']:
                    output = Path(task['cwd']) / relative
                    output.mkdir(parents=True, exist_ok=True)
                    (output / 'bundle.js').write_text(f'{relative}\n', encoding='utf-8')
                return ''

            validator = ReleaseBuildValidator(
                ReleaseState(root=Path(directory) / 'state'), executor=stage)
            tasks = validator.tasks(manifest)
            release_designer = [task['id'].rsplit(':', 1)[-1] for task in tasks
                                if task['variant'] == 'release' and ':designer:' in task['id']]
            self.assertEqual(['install', 'verify-0', 'verify-1', 'stage'], release_designer)
            next_designer = [task['id'].rsplit(':', 1)[-1] for task in tasks
                             if task['variant'] == 'nextDevelopment' and ':designer:' in task['id']]
            self.assertEqual(['install', 'stage'], next_designer)
            task = next(task for task in tasks if task['id'] == 'release:npm:designer:stage')
            self.assertTrue(task.get('reuseVerifiedOutput'))
            self.assertEqual(['npm', 'run', 'prepare:components'], task['command'])
            workspace = Path(manifest['versionPreparation']['release']['workspace'])
            self.assertEqual(
                {'app/components': str(workspace / 'cedar-template-editor' / 'app/components'),
                 'app/host': str(workspace / 'cedar-template-editor' / 'app/host')},
                task['stagedOutputs'])

            record = validator.run_task(manifest, task)

            self.assertEqual(
                {'app/components': {'bundle.js': hashlib.sha256(b'app/components\n').hexdigest()},
                 'app/host': {'bundle.js': hashlib.sha256(b'app/host\n').hexdigest()}},
                record['stagedFiles'])
            ReleaseBuildValidator.verify_completed_task(record)
            (Path(task['stagedOutputs']['app/host']) / 'bundle.js').write_text('changed\n')
            with self.assertRaisesRegex(ReleaseError, 'staged output app/host changed'):
                ReleaseBuildValidator.verify_completed_task(record)

    def test_setup_beyond_the_root_install_runs_before_verification(self):
        # The Designer host's browser contracts need their own package and Chromium. The train
        # and the reactor install both from the surface's setup, and so must the release.
        with tempfile.TemporaryDirectory() as directory:
            manifest = self.make_manifest(directory, include_frontend=True)
            browser_install = ['npm', '--prefix', 'browser', 'ci']
            browsers = ['./browser/node_modules/.bin/playwright', 'install', '--with-deps', 'chromium']
            manifest['frontendSurfaces'] = [
                dict(id='host', repository='cedar-template-editor', directory='.', install=[],
                     build=[], setup=[['npm', 'ci'], browser_install, browsers],
                     verify=[['npm', 'run', 'test:browser']]),
                dict(id='legacy', repository='cedar-template-editor', directory='.',
                     install=['--legacy-peer-deps'], build=[],
                     setup=[['npm', 'ci', '--legacy-peer-deps']], verify=[]),
            ]
            tasks = ReleaseBuildValidator(ReleaseState(root=Path(directory) / 'state')).tasks(manifest)
            host = [task for task in tasks
                    if task['variant'] == 'release' and ':host:' in task['id']]
            self.assertEqual(
                [['npm', 'ci'], browser_install, browsers, ['npm', 'run', 'test:browser']],
                [task['command'] for task in host])
            self.assertEqual(['install', 'setup-0', 'setup-1', 'verify-0'],
                             [task['id'].rsplit(':', 1)[-1] for task in host])
            next_host = [task for task in tasks
                         if task['variant'] == 'nextDevelopment' and ':host:' in task['id']]
            self.assertEqual([['npm', 'ci']], [task['command'] for task in next_host])
            for variant in ('release', 'nextDevelopment'):
                legacy = [task['command'] for task in tasks
                          if task['variant'] == variant and ':legacy:' in task['id']]
                self.assertEqual([['npm', 'ci', '--legacy-peer-deps']], legacy)
            edges = build_edges(tasks)
            positions = {task['id']: index for index, task in enumerate(tasks)}
            verify = positions['release:npm:host:verify-0']
            self.assertIn(positions['release:npm:host:setup-1'], edges[verify])
            self.assertIn(positions['release:npm:host:setup-0'], edges[verify])

    def test_angular_builds_do_not_forward_options_past_chained_package_scripts(self):
        angular_surfaces = {"openview", "bridging", "monitoring", "cee-demo-angular"}
        commands = {
            surface["id"]: surface["build"]
            for surface in release_train.FRONTEND_BUILD_SURFACES
            if surface["id"] in angular_surfaces
        }
        self.assertEqual(
            {surface: ["npm", "run", "build"] for surface in angular_surfaces},
            commands,
        )

    def test_frontend_install_modes_cover_committed_peer_dependency_graphs(self):
        install_options = {
            surface["id"]: surface["install"]
            for surface in release_train.FRONTEND_BUILD_SURFACES
        }
        # Each surface installs in the mode its own CI uses, so a lock the release regenerates is
        # one that repository's plain `npm ci` accepts. Only Monitoring's CI still asks for the
        # legacy peer resolution.
        self.assertEqual([], install_options["openview"])
        self.assertEqual([], install_options["workspace"])
        self.assertEqual([], install_options["template-designer"])
        self.assertEqual(["--legacy-peer-deps"], install_options["monitoring"])
        self.assertEqual([], install_options["content"])
        self.assertEqual([], install_options["cee-demo-angular"])

    def test_release_npm_tasks_force_strict_install_script_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = self.make_manifest(directory, include_frontend=True)
            captured = []
            validator = ReleaseBuildValidator(
                ReleaseState(root=Path(directory) / "state"),
                executor=lambda task, environment: captured.append(
                    (task["id"], environment.copy())) or "",
            )
            task = next(
                item for item in validator.tasks(manifest)
                if item["id"] == "release:npm:template-editor:install"
            )

            validator.run_task(manifest, task)

            self.assertEqual("true", captured[0][1]["NPM_CONFIG_STRICT_ALLOW_SCRIPTS"])
            self.assertEqual("true", captured[0][1]["CI"])
            self.assertEqual("false", captured[0][1]["NG_CLI_ANALYTICS"])

    def test_release_npm_install_runs_again_when_npm_drops_an_optional_dependency(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = self.make_manifest(directory, include_frontend=True)
            validator = ReleaseBuildValidator(ReleaseState(root=Path(directory) / "state"))
            task = next(
                item for item in validator.tasks(manifest)
                if item["id"] == "release:npm:template-editor:install"
            )
            commands = []

            def stream(command, _cwd, _environment, log, *, verbose=False):
                commands.append(command)
                log.parent.mkdir(parents=True, exist_ok=True)
                log.write_text("installed\n", encoding="utf-8")
                logs = next(a.split("=", 1)[1] for a in command if a.startswith("--logs-dir="))
                if len(commands) == 1:
                    (Path(logs) / "2026-10-06T03_00_00_000Z-debug-0.log").write_text(
                        "21 verbose reify failed optional dependency /r/node_modules/@esbuild/x\n")

            with patch.object(ReleaseBuildValidator, "_stream_command", side_effect=stream), \
                    patch("builtins.print"):
                validator.run_task(manifest, task)

            self.assertEqual(2, len(commands))
            self.assertEqual(task["command"], commands[1][:len(task["command"])])

    def test_release_maven_task_checks_for_mongods_before_and_after(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = self.make_manifest(directory)
            validator = ReleaseBuildValidator(
                ReleaseState(root=Path(directory) / "state"),
                executor=lambda _task, _environment: "built\n",
            )
            task = next(
                item for item in validator.tasks(manifest)
                if item["id"] == "release:maven:parent"
            )
            with patch.object(
                validation, "require_no_embedded_mongo_processes") as before, \
                    patch.object(
                        validation, "wait_for_no_embedded_mongo_processes") as after:
                validator.run_task(manifest, task)

            before.assert_called_once_with("release Maven task release:maven:parent")
            after.assert_called_once_with(
                "completion of release Maven task release:maven:parent", scratch=ANY)

    def test_quiet_build_keeps_raw_output_in_its_log(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "task.log"
            with patch("builtins.print") as printed:
                ReleaseBuildValidator._stream_command(
                    ["/bin/sh", "-c", "printf 'raw build output\\n'"],
                    Path(directory), dict(os.environ), log,
                )

            printed.assert_not_called()
            self.assertEqual("raw build output\n", log.read_text(encoding="utf-8"))

    def test_failed_build_resume_keeps_logs_and_skips_completed_tasks(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = self.make_manifest(directory)
            state = ReleaseState(root=Path(directory) / "state")
            state.start(manifest)
            state.update_current_manifest({"phase": "versions-prepared"})
            first_calls = []

            def fail_next(task, _environment):
                first_calls.append(task["id"])
                if task["id"] == "nextDevelopment:maven:parent":
                    raise ReleaseError("next build failed")
                return f"completed {task['id']}\n"

            with self.assertRaisesRegex(ReleaseError, "next build failed"):
                validate_active_release_builds(
                    state, ReleaseBuildValidator(state, executor=fail_next),
                )
            failed, _ = state.read_current_manifest()
            self.assertEqual("build-validation-failed", failed["phase"])
            self.assertIn(
                "release:maven:parent",
                failed["buildValidation"]["completedTasks"],
            )
            completed_log = Path(
                failed["buildValidation"]["completedTasks"]["release:maven:parent"]["log"]
            )
            self.assertTrue(completed_log.is_file())

            resumed_calls = []

            def succeed(task, _environment):
                resumed_calls.append(task["id"])
                return f"completed {task['id']}\n"

            completed = validate_active_release_builds(
                state, ReleaseBuildValidator(state, executor=succeed),
            )
            self.assertEqual("builds-validated", completed["phase"])
            self.assertEqual(["nextDevelopment:maven:parent"], resumed_calls)
            self.assertEqual(
                2, len(completed["buildValidation"]["completedTasks"]),
            )

    def test_parallel_failure_drains_and_records_successful_sibling_for_resume(self):
        import threading
        with tempfile.TemporaryDirectory() as directory:
            manifest = self.make_manifest(directory)
            manifest["buildConcurrency"] = {"jobs": 2, "workers": 2}
            state = ReleaseState(root=Path(directory) / "state")
            state.start(manifest)
            state.update_current_manifest({"phase": "versions-prepared"})
            barrier = threading.Barrier(2)
            def execute(task, environment):
                self.assertEqual("2", environment["VITEST_MAX_WORKERS"])
                barrier.wait(timeout=5)
                if task["variant"] == "nextDevelopment":
                    raise ReleaseError("parallel failure")
                return "passed"
            with self.assertRaisesRegex(ReleaseError, "parallel failure"):
                validate_active_release_builds(state, ReleaseBuildValidator(state, executor=execute))
            failed, _ = state.read_current_manifest()
            self.assertEqual("build-validation-failed", failed["phase"])
            self.assertEqual(["release:maven:parent"], list(failed["buildValidation"]["completedTasks"]))
            self.assertEqual([], failed["buildValidation"]["inProgressTasks"])
            calls = []
            def resume(task, environment):
                calls.append(task["id"])
                return "passed"
            validate_active_release_builds(state, ReleaseBuildValidator(state, executor=resume))
            self.assertEqual(["nextDevelopment:maven:parent"], calls)

    def test_changed_completed_log_blocks_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = self.make_manifest(directory)
            state = ReleaseState(root=Path(directory) / "state")
            state.start(manifest)
            state.update_current_manifest({"phase": "versions-prepared"})
            completed = validate_active_release_builds(
                state,
                ReleaseBuildValidator(
                    state, executor=lambda task, _environment: f"{task['id']}\n",
                ),
            )
            record = next(iter(completed["buildValidation"]["completedTasks"].values()))
            Path(record["log"]).write_text("tampered\n", encoding="utf-8")
            state.update_current_manifest({"phase": "build-validation-failed"})
            with self.assertRaisesRegex(ReleaseError, "missing or changed"):
                validate_active_release_builds(
                    state, ReleaseBuildValidator(state, executor=lambda *_args: ""),
                )

    def test_changed_frontend_build_output_blocks_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "build.log"
            output = root / "dist"
            output.mkdir()
            bundle = output / "main.js"
            log.write_text("built\n", encoding="utf-8")
            bundle.write_text("release bundle\n", encoding="utf-8")
            record = {
                "id": "release:npm:frontend:build",
                "log": str(log),
                "logSha256": release_train._file_sha256(log),
                "buildOutput": str(output),
                "outputFiles": {"main.js": release_train._file_sha256(bundle)},
            }

            ReleaseBuildValidator.verify_completed_task(record)
            bundle.write_text("changed bundle\n", encoding="utf-8")
            with self.assertRaisesRegex(ReleaseError, "build output changed"):
                ReleaseBuildValidator.verify_completed_task(record)

    def test_openview_runtime_must_be_the_normalized_proven_public_cee(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "src" / "node_modules" / "cee" / "cee.js"
            served = root / "dist" / "node_modules" / "cee" / "cee.js"
            source.parent.mkdir(parents=True)
            served.parent.mkdir(parents=True)
            public = (
                b"const terminology='https://terminology.metadatacenter.orgx/';"
                b"const bridge='https://bridge.metadatacenter.orgx/';"
            )
            normalized = public.replace(
                b"https://terminology.metadatacenter.orgx/",
                b"https://terminology.metadatacenter.org/",
            ).replace(
                b"https://bridge.metadatacenter.orgx/",
                b"https://bridge.metadatacenter.org/",
            )
            source.write_bytes(public)
            served.write_bytes(normalized)
            manifest = manifest_fixture()
            manifest["cee"]["promotionProof"]["publicBundleSha256"] = hashlib.sha256(
                public).hexdigest()
            task = {"ceeRuntime": {
                "source": "src/node_modules/cee/cee.js",
                "distribution": "node_modules/cee/cee.js",
                "replacements": [
                    ["https://terminology.metadatacenter.orgx/",
                     "https://terminology.metadatacenter.org/"],
                    ["https://bridge.metadatacenter.orgx/",
                     "https://bridge.metadatacenter.org/"],
                ],
            }}

            evidence = release_train.ReleaseDistributionMaterializer._cee_evidence(
                manifest, root, root / "dist", task)

            self.assertEqual(PUBLIC_VERSION, evidence["version"])
            self.assertEqual(hashlib.sha256(normalized).hexdigest(),
                             evidence["servedBundleSha256"])
            served.write_bytes(b"stale CEE")
            with self.assertRaisesRegex(ReleaseError, "does not serve the proven public CEE"):
                release_train.ReleaseDistributionMaterializer._cee_evidence(
                    manifest, root, root / "dist", task)


class ReleaseLocalRefsTest(unittest.TestCase):
    @staticmethod
    def _git(root, *arguments, check=True):
        return subprocess.run(
            ["git", "-C", str(root), *arguments],
            check=check,
            text=True,
            capture_output=True,
        ).stdout.strip()

    def make_release(self, directory, *, model_library=False):
        """Prepare a release whose versions are stamped; with the model library, if asked.

        The model library takes the release's next-development stamp and nothing else.
        """
        base = Path(directory)
        cedar_home = base / "CEDAR"
        main_source = cedar_home / "repo-main"
        workspace_source = cedar_home / "cedar-workspace"
        main_source.mkdir(parents=True)
        workspace_source.mkdir(parents=True)
        (main_source / "version.txt").write_text("2.9.3-SNAPSHOT\n", encoding="utf-8")
        ReleaseWorkspaceTest._write_consumer(
            workspace_source, "package.json", "package-lock.json",
        )
        revisions = {
            "repo-main": ReleaseWorkspaceTest._commit_repository(main_source),
            "cedar-workspace": ReleaseWorkspaceTest._commit_repository(workspace_source),
        }

        state = ReleaseState(root=base / "state")
        cloner = ReleaseWorkspacePreparer(
            state, environment={"CEDAR_HOME": str(cedar_home)},
        )
        release_workspace = base / "attempt" / "workspace"
        next_workspace = base / "attempt" / "next-workspace"
        for repository, revision in revisions.items():
            cloner._clone(repository, revision, release_workspace / repository)
        cloner._clone("repo-main", revisions["repo-main"], next_workspace / "repo-main")
        if model_library:
            # Captured by the train, and cloned only into the next-development workspace.
            model_source = cedar_home / MODEL_LIBRARY
            (model_source / CONFORMANCE_POM).parent.mkdir(parents=True)
            (model_source / CONFORMANCE_POM).write_text(
                conformance_pom("2.9.3-SNAPSHOT"), encoding="utf-8")
            revisions[MODEL_LIBRARY] = ReleaseWorkspaceTest._commit_repository(model_source)

        release_main = release_workspace / "repo-main" / "version.txt"
        next_main = next_workspace / "repo-main" / "version.txt"
        release_main.write_text("2.9.3\n", encoding="utf-8")
        next_main.write_text("2.9.4-SNAPSHOT\n", encoding="utf-8")
        consumer = {
            "repository": "cedar-workspace",
            "manifest": "package.json",
            "lock": "package-lock.json",
        }
        ReleaseWorkspaceTest._successful_runner([consumer])(
            ["node", "helper", "--apply", PUBLIC_VERSION],
            env={"CEDAR_HOME": str(release_workspace)},
        )
        release_consumer = release_workspace / "cedar-workspace"

        manifest = manifest_fixture()
        manifest.update({
            "phase": "builds-validated",
            "sourceRepositories": revisions,
            "releaseRepositories": ["repo-main"],
            "frontendPreparation": {
                "workspace": str(release_workspace),
                "consumers": [{
                    **consumer,
                    "manifestSha256": release_train._file_sha256(
                        release_consumer / "package.json"
                    ),
                    "lockSha256": release_train._file_sha256(
                        release_consumer / "package-lock.json"
                    ),
                }],
            },
            "versionPreparation": {
                "release": {
                    "workspace": str(release_workspace),
                    "repositories": {
                        "repo-main": {
                            "fileSha256": {
                                "version.txt": release_train._file_sha256(release_main),
                            },
                        },
                    },
                },
                "nextDevelopment": {
                    "workspace": str(next_workspace),
                    "repositories": {
                        "repo-main": {
                            "fileSha256": {
                                "version.txt": release_train._file_sha256(next_main),
                            },
                        },
                    },
                },
            },
        })
        manifest["cee"]["consumers"] = [consumer]
        if model_library:
            cloner._clone(
                MODEL_LIBRARY, revisions[MODEL_LIBRARY], next_workspace / MODEL_LIBRARY)
            next_pom = next_workspace / MODEL_LIBRARY / CONFORMANCE_POM
            next_pom.write_text(conformance_pom("2.9.4-SNAPSHOT"), encoding="utf-8")
            manifest["versionPreparation"]["nextDevelopment"]["repositories"][MODEL_LIBRARY] = {
                "revision": revisions[MODEL_LIBRARY],
                "changedFiles": [CONFORMANCE_POM],
                "fileSha256": {CONFORMANCE_POM: release_train._file_sha256(next_pom)},
            }
        state.start(manifest)
        state.update_current_manifest({"phase": "builds-validated"})
        creator = ReleaseRefCreator(state, environment={
            "CEDAR_RELEASE_GIT_NAME": "CEDAR Release Test",
            "CEDAR_RELEASE_GIT_EMAIL": "release-test@example.org",
        })
        return state, creator, cedar_home, release_workspace, next_workspace

    def test_creates_verified_local_release_and_next_refs_without_touching_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            state, creator, cedar_home, release_workspace, next_workspace = self.make_release(
                directory
            )
            completed = create_active_release_refs(state, creator)
            self.assertEqual("local-refs-created", completed["phase"])
            self.assertFalse(completed["localRefs"]["pushed"])
            self.assertEqual(3, len(completed["localRefs"]["completedTasks"]))

            for repository in ("repo-main", "cedar-workspace"):
                root = release_workspace / repository
                branch = self._git(root, "rev-parse", "release/pre-2.9.3")
                tag = self._git(root, "rev-parse", "release-2.9.3")
                self.assertEqual(branch, tag)
                self.assertEqual(
                    completed["sourceRepositories"][repository],
                    self._git(root, "rev-parse", f"{branch}^"),
                )
            next_root = next_workspace / "repo-main"
            self.assertEqual(
                self._git(next_root, "rev-parse", "HEAD"),
                self._git(next_root, "rev-parse", "release/post-2.9.4-SNAPSHOT"),
            )
            self.assertEqual(
                completed["sourceRepositories"]["repo-main"],
                self._git(next_root, "rev-parse", "HEAD^"),
            )
            self.assertNotEqual(0, subprocess.run(
                ["git", "-C", str(next_root), "show-ref", "--verify", "--quiet",
                 "refs/tags/release-2.9.3"],
                check=False,
            ).returncode)

            for repository in ("repo-main", "cedar-workspace"):
                source = cedar_home / repository
                self.assertNotEqual(0, subprocess.run(
                    ["git", "-C", str(source), "show-ref", "--verify", "--quiet",
                     "refs/heads/release/pre-2.9.3"],
                    check=False,
                ).returncode)
                self.assertNotEqual(0, subprocess.run(
                    ["git", "-C", str(source), "show-ref", "--verify", "--quiet",
                     "refs/tags/release-2.9.3"],
                    check=False,
                ).returncode)

    def test_the_model_library_takes_a_next_development_commit_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as directory:
            state, creator, _cedar_home, release_workspace, next_workspace = self.make_release(
                directory, model_library=True,
            )
            completed = create_active_release_refs(state, creator)

            records = completed["localRefs"]["completedTasks"]
            self.assertNotIn(f"release:{MODEL_LIBRARY}", records)
            record = records[f"nextDevelopment:{MODEL_LIBRARY}"]
            self.assertEqual([CONFORMANCE_POM], record["changedFiles"])
            self.assertEqual("release/post-2.9.4-SNAPSHOT", record["branch"])
            self.assertIsNone(record["tag"])
            root = next_workspace / MODEL_LIBRARY
            self.assertEqual(
                record["commit"], self._git(root, "rev-parse", "release/post-2.9.4-SNAPSHOT"))
            self.assertEqual(
                completed["sourceRepositories"][MODEL_LIBRARY],
                self._git(root, "rev-parse", f"{record['commit']}^"),
            )
            self.assertEqual(
                "Prepare CEDAR 2.9.4-SNAPSHOT after 2.9.3",
                self._git(root, "log", "-1", "--format=%s", record["commit"]),
            )
            self.assertEqual("", self._git(root, "tag", "--list"))
            self.assertFalse((release_workspace / MODEL_LIBRARY).exists())

    def test_resume_verifies_completed_refs_and_does_not_recommit(self):
        with tempfile.TemporaryDirectory() as directory:
            state, creator, _cedar_home, release_workspace, _next_workspace = self.make_release(
                directory
            )
            completed = create_active_release_refs(state, creator)
            original = completed["localRefs"]["completedTasks"]["release:repo-main"]["commit"]
            state.update_current_manifest({"phase": "local-ref-creation-failed"})
            resumed = create_active_release_refs(state, creator)
            self.assertEqual("local-refs-created", resumed["phase"])
            self.assertEqual(
                original,
                self._git(release_workspace / "repo-main", "rev-parse", "HEAD"),
            )

    def test_already_correct_cee_consumer_gets_verified_empty_release_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            state, creator, _cedar_home, release_workspace, _next_workspace = (
                self.make_release(directory)
            )
            root = release_workspace / "cedar-workspace"
            self._git(root, "restore", "package.json", "package-lock.json")
            manifest, _ = state.read_current_manifest()
            frontend = manifest["frontendPreparation"]
            frontend["repositories"] = {
                "cedar-workspace": {
                    "changedFiles": [],
                    "path": str(root),
                    "revision": manifest["sourceRepositories"]["cedar-workspace"],
                },
            }
            consumer = frontend["consumers"][0]
            consumer["manifestSha256"] = release_train._file_sha256(root / "package.json")
            consumer["lockSha256"] = release_train._file_sha256(root / "package-lock.json")
            state.update_current_manifest({"frontendPreparation": frontend})

            completed = create_active_release_refs(state, creator)

            record = completed["localRefs"]["completedTasks"]["release:cedar-workspace"]
            self.assertEqual([], record["changedFiles"])
            self.assertEqual(
                manifest["sourceRepositories"]["cedar-workspace"],
                self._git(root, "rev-parse", f"{record['commit']}^"),
            )

    def test_prepared_file_drift_blocks_local_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            state, creator, _cedar_home, release_workspace, _next_workspace = self.make_release(
                directory
            )
            (release_workspace / "repo-main" / "version.txt").write_text(
                "tampered\n", encoding="utf-8",
            )
            with self.assertRaisesRegex(ReleaseError, "changed after validation"):
                create_active_release_refs(state, creator)
            failed, _ = state.read_current_manifest()
            self.assertEqual("local-ref-creation-failed", failed["phase"])

    def test_validated_distribution_replaces_stale_tracked_build_before_refs(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            cedar_home = base / "CEDAR"
            source = cedar_home / "frontend"
            source.mkdir(parents=True)
            (source / ".gitignore").write_text("/src/dist/\n", encoding="utf-8")
            dist = source / "dist"
            dist.mkdir()
            for name, content in {
                "package.json": '{"name":"frontend","version":"2.9.2"}\n',
                "package-lock.json": '{"name":"frontend","version":"2.9.2"}\n',
                "README.md": "frontend\n",
                "license.txt": "BSD\n",
                "main.old.js": "stale\n",
            }.items():
                (dist / name).write_text(content, encoding="utf-8")
            revision = ReleaseWorkspaceTest._commit_repository(source)
            state = ReleaseState(root=base / "state")
            cloner = ReleaseWorkspacePreparer(
                state, environment={"CEDAR_HOME": str(cedar_home)},
            )
            workspaces = {
                "release": base / "attempt" / "workspace",
                "nextDevelopment": base / "attempt" / "next-workspace",
            }
            versions = {"release": "2.9.3", "nextDevelopment": "2.9.4-SNAPSHOT"}
            version_preparation = {}
            build_records = {}
            for variant, workspace in workspaces.items():
                root = workspace / "frontend"
                cloner._clone("frontend", revision, root)
                for filename in ("package.json", "package-lock.json"):
                    path = root / "dist" / filename
                    value = json.loads(path.read_text(encoding="utf-8"))
                    value["version"] = versions[variant]
                    path.write_text(json.dumps(value) + "\n", encoding="utf-8")
                output = root / "src" / "dist" / "app"
                output.mkdir(parents=True)
                (output / "index.html").write_text(
                    '<script src="main.new.js"></script>\n', encoding="utf-8")
                (output / "main.new.js").write_text(
                    f"built {variant}\n", encoding="utf-8")
                log = base / "attempt" / f"{variant}.log"
                log.write_text("built\n", encoding="utf-8")
                build_id = f"{variant}:npm:frontend:build"
                build_records[build_id] = {
                    "id": build_id,
                    "buildOutput": str(output),
                    "outputFiles": release_train._directory_file_hashes(output),
                    "log": str(log),
                    "logSha256": release_train._file_sha256(log),
                }
                version_preparation[variant] = {
                    "workspace": str(workspace),
                    "repositories": {"frontend": {"fileSha256": {
                        f"dist/{filename}": release_train._file_sha256(root / "dist" / filename)
                        for filename in ("package.json", "package-lock.json")
                    }}},
                }
            manifest = manifest_fixture()
            manifest.update({
                "phase": "builds-validated",
                "sourceRepositories": {"frontend": revision},
                "releaseRepositories": ["frontend"],
                "frontendPreparation": {"workspace": str(workspaces["release"]), "consumers": []},
                "versionPreparation": version_preparation,
                "buildValidation": {"completedTasks": build_records},
                "publicationPlan": {"npm": {"surfaces": [{
                    "id": "frontend",
                    "repository": "frontend",
                    "directory": "dist",
                    "buildOutput": "src/dist/app",
                    "preserveFiles": [
                        "README.md", "license.txt", "package-lock.json", "package.json",
                    ],
                }]}},
            })
            manifest["cee"]["consumers"] = []
            state.start(manifest)
            state.update_current_manifest({"phase": "builds-validated"})
            creator = ReleaseRefCreator(state, environment={
                "CEDAR_RELEASE_GIT_NAME": "CEDAR Release Test",
                "CEDAR_RELEASE_GIT_EMAIL": "release-test@example.org",
            })

            completed = create_active_release_refs(state, creator)

            self.assertEqual("local-refs-created", completed["phase"])
            for variant, workspace in workspaces.items():
                root = workspace / "frontend"
                self.assertFalse((root / "dist" / "main.old.js").exists())
                self.assertEqual(
                    f"built {variant}\n",
                    (root / "dist" / "main.new.js").read_text(encoding="utf-8"),
                )
                expected = completed["versionPreparation"][variant][
                    "repositories"]["frontend"]["fileSha256"]
                self.assertIsNone(expected["dist/main.old.js"])
                self.assertEqual(
                    release_train._file_sha256(root / "dist" / "main.new.js"),
                    expected["dist/main.new.js"],
                )
                commit = completed["localRefs"]["completedTasks"][
                    f"{variant}:frontend"]["commit"]
                changed = set(self._git(
                    root, "diff", "--name-only", revision, commit, "--",
                ).splitlines())
                self.assertIn("dist/main.old.js", changed)
                self.assertIn("dist/main.new.js", changed)

    def test_materialization_carries_repository_license_into_legacy_distribution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "src" / "dist"
            destination = root / "dist"
            source.mkdir(parents=True)
            destination.mkdir()
            (source / "index.html").write_text("built\n", encoding="utf-8")
            for name in ("README.md", "package-lock.json", "package.json"):
                (destination / name).write_text(f"{name}\n", encoding="utf-8")
            (root / "license.txt").write_text("BSD\n", encoding="utf-8")

            release_train.ReleaseDistributionMaterializer._copy_exact_build(
                source,
                destination,
                ["README.md", "license.txt", "package-lock.json", "package.json"],
            )

            self.assertEqual("BSD\n", (destination / "license.txt").read_text())
            self.assertEqual("built\n", (destination / "index.html").read_text())

    def test_local_ref_verification_keeps_both_sides_of_detected_rename(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "frontend"
            root.mkdir()
            self._git(root, "init", "--quiet")
            old = root / "main.old.js"
            old.write_text("const payload = 'same bytes';\n" * 20, encoding="utf-8")
            self._git(root, "add", "main.old.js")
            self._git(
                root, "-c", "user.name=Release Test",
                "-c", "user.email=release@example.org",
                "commit", "--quiet", "-m", "source",
            )
            source = self._git(root, "rev-parse", "HEAD")
            new = root / "main.new.js"
            old.rename(new)
            new.write_text(new.read_text() + "// release\n", encoding="utf-8")
            self._git(root, "add", "--all")
            self._git(
                root, "-c", "user.name=Release Test",
                "-c", "user.email=release@example.org",
                "commit", "--quiet", "-m", "release",
            )
            commit = self._git(root, "rev-parse", "HEAD")
            creator = ReleaseRefCreator(ReleaseState(root=Path(directory) / "state"))
            task = {
                "id": "release:frontend",
                "variant": "release",
                "repository": "frontend",
                "workspace": directory,
                "branch": "release/pre-2.9.5",
                "tag": "release-2.9.5",
                "sourceRevision": source,
                "expectedFiles": {
                    "main.old.js": None,
                    "main.new.js": release_train._file_sha256(new),
                },
            }

            record = creator._verify_commit(root, task, commit)

            self.assertEqual(["main.new.js", "main.old.js"], record["changedFiles"])


class ReleaseRemoteIntegrationTest(unittest.TestCase):
    @staticmethod
    def _bare_remote(base, repository, source, source_revision):
        remote = base / "remotes" / f"{repository}.git"
        remote.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True)
        subprocess.run([
            "git", "-C", str(source), "push", "--quiet", str(remote),
            f"{source_revision}:refs/heads/main",
            f"{source_revision}:refs/heads/develop",
        ], check=True)
        return remote

    @staticmethod
    def _integrator(state, cedar_home, remotes):
        return ReleaseRemoteIntegrator(
            state,
            remote_resolver=lambda repository: str(remotes[repository]),
            environment={
                "CEDAR_HOME": str(cedar_home),
                "CEDAR_RELEASE_GIT_NAME": "CEDAR Release Test",
                "CEDAR_RELEASE_GIT_EMAIL": "release-test@metadatacenter.org",
            },
        )

    @classmethod
    def _build_integrated_release(cls, directory):
        state, creator, cedar_home, _release_workspace, _next_workspace = (
            ReleaseLocalRefsTest().make_release(directory)
        )
        create_active_release_refs(state, creator)
        # Snapshot publication now sits between the local refs and the remotes; this test
        # is about what integration writes, so it stands in for that stage rather than
        # deploying to a registry.
        state.update_current_manifest({"phase": "snapshots-published"})
        manifest, _ = state.read_current_manifest()
        remotes = {
            repository: cls._bare_remote(
                Path(directory), repository, cedar_home / repository, revision,
            )
            for repository, revision in manifest["sourceRepositories"].items()
        }
        completed = integrate_active_release(
            state, cls._integrator(state, cedar_home, remotes),
        )
        return cedar_home, remotes, completed

    # The root of the module's one integrated release and what its build returned, kept
    # from the first call of make_integrated_release until tearDownModule removes it.
    _integrated_release = None

    @classmethod
    def make_integrated_release(cls):
        """Return the module's integrated release, restored to exactly what its build left.

        Building one runs two repositories through cloning, local release refs, bare remotes
        and a full remote integration, all in git subprocesses, and takes seconds. The module
        builds it once and keeps a pristine copy. The manifest records absolute paths, so each
        call restores that copy at the path the build used and returns new state, integrator
        and remotes objects over it. No test sees another test's changes to the ledger, the
        workspaces, the remotes or the integrator.
        """
        if cls._integrated_release is None:
            root = Path(tempfile.mkdtemp(prefix="cedar-integrated-release-"))
            try:
                cedar_home, remotes, completed = cls._build_integrated_release(root / "live")
                (root / "live").rename(root / "pristine")
            except BaseException:
                shutil.rmtree(root, ignore_errors=True)
                raise
            cls._integrated_release = (root, cedar_home, remotes, completed)
        root, cedar_home, remotes, completed = cls._integrated_release
        live = root / "live"
        if live.exists():
            shutil.rmtree(live)
        shutil.copytree(root / "pristine", live, symlinks=True)
        state = ReleaseState(root=live / "state")
        remotes = dict(remotes)
        return (
            state, cls._integrator(state, cedar_home, remotes), remotes,
            copy.deepcopy(completed),
        )

    @classmethod
    def remove_integrated_release(cls):
        if cls._integrated_release is not None:
            shutil.rmtree(cls._integrated_release[0], ignore_errors=True)
            cls._integrated_release = None

    def test_integrates_exact_release_and_next_trees_into_main_and_develop(self):
        state, _integrator, remotes, completed = self.make_integrated_release()

        self.assertEqual("remote-integrated", completed["phase"])
        records = completed["remoteIntegration"]["completedTasks"]
        self.assertEqual({"repo-main", "cedar-workspace"}, set(records))
        for repository, record in records.items():
            main = ReleaseLocalRefsTest._git(
                remotes[repository], "rev-parse", "refs/heads/main",
            )
            develop = ReleaseLocalRefsTest._git(
                remotes[repository], "rev-parse", "refs/heads/develop",
            )
            self.assertEqual(record["main"]["commit"], main)
            self.assertEqual(record["develop"]["commit"], develop)
            main_tree = ReleaseLocalRefsTest._git(
                remotes[repository], "rev-parse", f"{main}^{{tree}}",
            )
            develop_tree = ReleaseLocalRefsTest._git(
                remotes[repository], "rev-parse", f"{develop}^{{tree}}",
            )
            self.assertEqual(record["main"]["tree"], main_tree)
            self.assertEqual(record["develop"]["tree"], develop_tree)

        resumed = integrate_active_release(state, _integrator)
        self.assertEqual(records, resumed["remoteIntegration"]["completedTasks"])

    @staticmethod
    def _commit_on_remote_main(remote, relative, content, message, branch="main"):
        with tempfile.TemporaryDirectory() as work:
            clone = Path(work) / "clone"
            subprocess.run(["git", "clone", "--quiet", str(remote), str(clone)], check=True)
            subprocess.run(["git", "-C", str(clone), "switch", "--quiet", branch], check=True)
            target = clone / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
            subprocess.run(["git", "-C", str(clone), "add", relative], check=True)
            subprocess.run([
                "git", "-c", "user.name=Main Only",
                "-c", "user.email=main-only@metadatacenter.org",
                "-C", str(clone), "commit", "--quiet", "-m", message,
            ], check=True)
            subprocess.run([
                "git", "-C", str(clone), "push", "--quiet", "origin", branch,
            ], check=True)

    def test_main_only_content_does_not_survive_into_the_released_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            state, creator, cedar_home, _release_workspace, _next_workspace = (
                ReleaseLocalRefsTest().make_release(directory)
            )
            create_active_release_refs(state, creator)
            state.update_current_manifest({"phase": "snapshots-published"})
            manifest, _ = state.read_current_manifest()
            remotes = {
                repository: self._bare_remote(
                    Path(directory), repository, cedar_home / repository, revision,
                )
                for repository, revision in manifest["sourceRepositories"].items()
            }
            for remote in remotes.values():
                self._commit_on_remote_main(
                    remote,
                    "license.txt",
                    "Copyright (c) 2026, The Board of Trustees\n",
                    "Update copyright year to 2026",
                )
            integrator = ReleaseRemoteIntegrator(
                state,
                remote_resolver=lambda repository: str(remotes[repository]),
                environment={
                    "CEDAR_HOME": str(cedar_home),
                    "CEDAR_RELEASE_GIT_NAME": "CEDAR Release Test",
                    "CEDAR_RELEASE_GIT_EMAIL": "release-test@metadatacenter.org",
                },
            )
            completed = integrate_active_release(state, integrator)

            self.assertEqual("remote-integrated", completed["phase"])
            records = completed["remoteIntegration"]["completedTasks"]
            self.assertEqual({"repo-main", "cedar-workspace"}, set(records))
            for repository, record in records.items():
                main = ReleaseLocalRefsTest._git(
                    remotes[repository], "rev-parse", "refs/heads/main",
                )
                main_tree = ReleaseLocalRefsTest._git(
                    remotes[repository], "rev-parse", f"{main}^{{tree}}",
                )
                self.assertEqual(record["main"]["tree"], main_tree)
                listing = ReleaseLocalRefsTest._git(
                    remotes[repository], "ls-tree", "--name-only", main,
                ).split()
                self.assertNotIn("license.txt", listing)

    def _surveyor(self, directory, *, model_library=False):
        state, _creator, cedar_home, _rw, _nw = (
            ReleaseLocalRefsTest().make_release(directory, model_library=model_library)
        )
        manifest, _ = state.read_current_manifest()
        remotes = {
            repository: self._bare_remote(
                Path(directory), repository, cedar_home / repository, revision,
            )
            for repository, revision in manifest["sourceRepositories"].items()
        }
        integrator = ReleaseRemoteIntegrator(
            state,
            remote_resolver=lambda repository: str(remotes[repository]),
            environment={
                "CEDAR_HOME": str(cedar_home),
                "CEDAR_RELEASE_GIT_NAME": "CEDAR Release Test",
                "CEDAR_RELEASE_GIT_EMAIL": "release-test@metadatacenter.org",
            },
        )
        return manifest, remotes, integrator

    def test_survey_reports_main_only_content_before_any_build(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest, remotes, integrator = self._surveyor(directory)
            self.assertEqual({}, integrator.survey(manifest))
            for repository in manifest["releaseRepositories"]:
                self._commit_on_remote_main(
                    remotes[repository],
                    "license.txt",
                    "Copyright (c) 2026, The Board of Trustees\n",
                    "Update copyright year to 2026",
                )
            findings = integrator.survey(manifest)
            self.assertEqual(set(manifest["releaseRepositories"]), set(findings))
            for paths in findings.values():
                self.assertEqual(["license.txt"], paths)

    def test_survey_rejects_develop_that_left_the_train_source(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest, remotes, integrator = self._surveyor(directory)
            repository = manifest["releaseRepositories"][0]
            self._commit_on_remote_main(
                remotes[repository],
                "drift.txt",
                "moved on\n",
                "Advance develop past the train source",
                branch="develop",
            )
            with self.assertRaises(ReleaseError) as raised:
                integrator.survey(manifest)
            self.assertIn("develop advanced beyond train source", str(raised.exception))

    def test_survey_names_every_repository_that_advanced_beyond_the_train_source(self):
        """The remedy differs by count, so one drifted repository must not hide the rest."""
        manifest = {
            "sourceRepositories": {"repo-one": "a" * 40, "repo-two": "b" * 40},
            "releaseRepositories": ["repo-one", "repo-two"],
        }
        integrator = ReleaseRemoteIntegrator(
            ReleaseState(),
            remote_resolver=lambda repository: f"https://example/{repository}.git",
            environment={"CEDAR_HOME": "/nonexistent"},
        )
        moved = {"refs/heads/develop": "c" * 40, "refs/heads/main": "d" * 40}
        with patch.object(integration, "_integration_repositories",
                          return_value=manifest["releaseRepositories"]), \
                patch.object(ReleaseRemoteIntegrator, "_remote_refs", return_value=moved):
            with self.assertRaises(ReleaseError) as raised:
                integrator.survey(manifest)
        message = str(raised.exception)
        self.assertIn("2 of 2 captured repositories advanced beyond their train source", message)
        self.assertIn("repo-one", message)
        self.assertIn("repo-two", message)
        self.assertIn("can no longer back a release", message)

    def test_integration_leaves_the_release_workspace_on_the_main_commit(self):
        """Publication packs from the workspace's checked-out commit and refuses any other."""
        _state, _integrator, _remotes, completed = self.make_integrated_release()
        release_workspace = Path(completed["frontendPreparation"]["workspace"])
        # repo-main carries a separate next-development workspace, so its release
        # workspace keeps the main integration checkout. cedar-workspace integrates both
        # variants in one directory and publishes through its own path, so it is excluded.
        record = completed["remoteIntegration"]["completedTasks"]["repo-main"]
        root = release_workspace / "repo-main"
        self.assertEqual(
            record["main"]["commit"],
            ReleaseLocalRefsTest._git(root, "rev-parse", "HEAD"),
        )
        self.assertEqual(
            record["main"]["tree"],
            ReleaseLocalRefsTest._git(root, "rev-parse", "HEAD^{tree}"),
        )

    def test_changed_remote_ref_blocks_resume(self):
        state, integrator, remotes, completed = self.make_integrated_release()
        record = completed["remoteIntegration"]["completedTasks"]["repo-main"]
        subprocess.run([
            "git", "--git-dir", str(remotes["repo-main"]), "update-ref",
            "refs/heads/develop", record["sourceRevision"],
        ], check=True)
        state.update_current_manifest({"phase": "remote-integration-failed"})
        with self.assertRaisesRegex(ReleaseError, "remote refs changed"):
            integrate_active_release(state, integrator)

    def _model_library_release(self, directory):
        """A release with the model library, its local refs made and its snapshots published."""
        state, creator, cedar_home, _release_workspace, _next_workspace = (
            ReleaseLocalRefsTest().make_release(directory, model_library=True)
        )
        create_active_release_refs(state, creator)
        state.update_current_manifest({"phase": "snapshots-published"})
        manifest, _ = state.read_current_manifest()
        remotes = {
            repository: self._bare_remote(
                Path(directory), repository, cedar_home / repository, revision,
            )
            for repository, revision in manifest["sourceRepositories"].items()
        }
        return state, self._integrator(state, cedar_home, remotes), remotes, manifest

    def test_the_model_library_develop_alone_advances_to_the_next_version(self):
        """The library publishes itself from main, so the release leaves main and tags alone."""
        git = ReleaseLocalRefsTest._git
        with tempfile.TemporaryDirectory() as directory:
            state, integrator, remotes, manifest = self._model_library_release(directory)
            completed = integrate_active_release(state, integrator)

            records = completed["remoteIntegration"]["completedTasks"]
            self.assertEqual({"repo-main", "cedar-workspace", MODEL_LIBRARY}, set(records))
            remote = remotes[MODEL_LIBRARY]
            source = manifest["sourceRepositories"][MODEL_LIBRARY]
            prepared = completed["localRefs"]["completedTasks"][
                f"nextDevelopment:{MODEL_LIBRARY}"]
            self.assertEqual(source, git(remote, "rev-parse", "refs/heads/main"))
            self.assertEqual("", git(remote, "tag", "--list"))
            self.assertEqual(
                ["refs/heads/develop", "refs/heads/main",
                 "refs/heads/release/post-2.9.4-SNAPSHOT"],
                git(remote, "for-each-ref", "--format=%(refname)").split(),
            )
            self.assertEqual(
                prepared["commit"],
                git(remote, "rev-parse", "refs/heads/release/post-2.9.4-SNAPSHOT"))
            develop = git(remote, "rev-parse", "refs/heads/develop")
            record = records[MODEL_LIBRARY]
            self.assertEqual(record["develop"]["commit"], develop)
            self.assertEqual(
                [develop, source, prepared["commit"]],
                git(remote, "rev-list", "--parents", "-n", "1", develop).split(),
            )
            self.assertEqual(
                "Advance after CEDAR 2.9.3 to 2.9.4-SNAPSHOT",
                git(remote, "log", "-1", "--format=%s", develop),
            )
            self.assertEqual(
                conformance_pom("2.9.4-SNAPSHOT").strip(),
                git(remote, "show", f"{develop}:{CONFORMANCE_POM}"),
            )
            self.assertEqual(
                "", git(remote, "diff", "--name-only", prepared["commit"], develop))
            self.assertNotIn("main", record)
            self.assertNotIn("tag", record)

            # The library moves on after the release, and acceptance does not hold it back.
            self._commit_on_remote_main(
                remote, "src/index.ts", "export {}\n", "Work after the release",
                branch="develop",
            )
            integrator.verify_record(completed, record)
            checks = ReleaseAcceptance(
                state, remote_integrator=integrator, publisher=SimpleNamespace(),
            )._remote_state_still_holds(completed)
            self.assertIn("in all 2 repositories", checks[1]["detail"])
            subprocess.run([
                "git", "--git-dir", str(remote), "update-ref", "refs/heads/develop", source,
            ], check=True)
            with self.assertRaisesRegex(
                ReleaseError,
                f"remote develop no longer contains the integrated commit for {MODEL_LIBRARY}",
            ):
                integrator.verify_record(completed, record)

    def test_a_moved_model_library_develop_takes_the_bump_on_its_new_tip(self):
        """Work that landed on the library after the train stays, and the bump joins it."""
        git = ReleaseLocalRefsTest._git
        with tempfile.TemporaryDirectory() as directory:
            state, integrator, remotes, manifest = self._model_library_release(directory)
            remote = remotes[MODEL_LIBRARY]
            self._commit_on_remote_main(
                remote, "src/index.ts", "export {}\n", "Work after the train",
                branch="develop",
            )
            moved = git(remote, "rev-parse", "refs/heads/develop")

            completed = integrate_active_release(state, integrator)

            self.assertEqual("remote-integrated", completed["phase"])
            record = completed["remoteIntegration"]["completedTasks"][MODEL_LIBRARY]
            prepared = completed["localRefs"]["completedTasks"][
                f"nextDevelopment:{MODEL_LIBRARY}"]
            develop = git(remote, "rev-parse", "refs/heads/develop")
            self.assertEqual(record["develop"]["commit"], develop)
            self.assertEqual(moved, record["develop"]["base"])
            self.assertEqual(
                [develop, moved, prepared["commit"]],
                git(remote, "rev-list", "--parents", "-n", "1", develop).split(),
            )
            self.assertEqual(
                [CONFORMANCE_POM], git(remote, "diff", "--name-only", moved, develop).split())
            self.assertEqual("export {}", git(remote, "show", f"{develop}:src/index.ts"))
            self.assertEqual(
                conformance_pom("2.9.4-SNAPSHOT").strip(),
                git(remote, "show", f"{develop}:{CONFORMANCE_POM}"),
            )
            self.assertEqual(
                manifest["sourceRepositories"][MODEL_LIBRARY],
                git(remote, "rev-parse", "refs/heads/main"),
            )

    def test_a_model_library_develop_that_changed_the_pom_is_refused(self):
        """The release advances the file the train captured, never one it has not seen."""
        git = ReleaseLocalRefsTest._git
        with tempfile.TemporaryDirectory() as directory:
            state, integrator, remotes, _manifest = self._model_library_release(directory)
            remote = remotes[MODEL_LIBRARY]
            self._commit_on_remote_main(
                remote, CONFORMANCE_POM,
                conformance_pom("2.9.3-SNAPSHOT", artifact_version="2.9.2-SNAPSHOT"),
                "Pin the artifact library back", branch="develop",
            )
            moved = git(remote, "rev-parse", "refs/heads/develop")

            with self.assertRaises(ReleaseError) as raised:
                integrate_active_release(state, integrator)

            self.assertEqual(
                f"{MODEL_LIBRARY} develop changed {CONFORMANCE_POM} after the train captured "
                "it, and it no longer names cedar-artifact-library at train source version "
                "2.9.3-SNAPSHOT; restore the captured file on develop, then resume the release",
                str(raised.exception),
            )
            self.assertEqual(moved, git(remote, "rev-parse", "refs/heads/develop"))
            self.assertEqual(
                ["refs/heads/develop", "refs/heads/main"],
                git(remote, "for-each-ref", "--format=%(refname)").split(),
            )

            # The remedy the refusal names is enough for resume to finish the work.
            self._commit_on_remote_main(
                remote, CONFORMANCE_POM, conformance_pom("2.9.3-SNAPSHOT"),
                "Restore the captured POM", branch="develop",
            )
            restored = git(remote, "rev-parse", "refs/heads/develop")
            completed = integrate_active_release(state, integrator)
            develop = git(remote, "rev-parse", "refs/heads/develop")
            self.assertEqual(
                restored, git(remote, "rev-parse", f"{develop}^1"))
            self.assertEqual(
                conformance_pom("2.9.4-SNAPSHOT").strip(),
                git(remote, "show", f"{develop}:{CONFORMANCE_POM}"),
            )
            self.assertEqual("remote-integrated", completed["phase"])

    def test_a_model_library_develop_that_moves_during_the_push_is_followed(self):
        git = ReleaseLocalRefsTest._git
        with tempfile.TemporaryDirectory() as directory:
            state, integrator, remotes, _manifest = self._model_library_release(directory)
            remote = remotes[MODEL_LIBRARY]
            raced = []

            def push(root, target, commit, reference):
                if target == str(remote) and reference == "refs/heads/develop" and not raced:
                    self._commit_on_remote_main(
                        remote, "src/race.ts", "export {}\n", "Pushed in the meantime",
                        branch="develop",
                    )
                    raced.append(git(remote, "rev-parse", "refs/heads/develop"))
                ReleaseRemoteIntegrator._push(integrator, root, target, commit, reference)

            with patch.object(integrator, "_push", side_effect=push):
                completed = integrate_active_release(state, integrator)

            record = completed["remoteIntegration"]["completedTasks"][MODEL_LIBRARY]
            develop = git(remote, "rev-parse", "refs/heads/develop")
            self.assertEqual(record["develop"]["commit"], develop)
            self.assertEqual(raced, [record["develop"]["base"]])
            self.assertEqual(raced[0], git(remote, "rev-parse", f"{develop}^1"))

    def test_survey_lets_the_model_library_develop_move_while_its_conformance_pom_holds(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest, remotes, integrator = self._surveyor(directory, model_library=True)
            self.assertEqual({}, integrator.survey(manifest))
            # The library releases from main itself, so content main carries alone is its own.
            self._commit_on_remote_main(
                remotes[MODEL_LIBRARY], "CHANGELOG.md", "1.0.24\n", "Release 1.0.24")
            self._commit_on_remote_main(
                remotes[MODEL_LIBRARY], "src/index.ts", "export {}\n",
                "Advance develop past the train source", branch="develop",
            )
            self.assertEqual({}, integrator.survey(manifest))
            self._commit_on_remote_main(
                remotes[MODEL_LIBRARY], CONFORMANCE_POM,
                conformance_pom("2.9.3-SNAPSHOT").replace("<dependencies>", "<dependencies> "),
                "Reformat the POM", branch="develop",
            )
            with self.assertRaises(ReleaseError) as raised:
                integrator.survey(manifest)
            self.assertEqual(
                f"{MODEL_LIBRARY} develop changed {CONFORMANCE_POM} after the train captured "
                "it; build a new train, which captures the file as develop now holds it",
                str(raised.exception),
            )

def tearDownModule():
    ReleaseRemoteIntegrationTest.remove_integrated_release()


class ReleaseBranchRetirementTest(unittest.TestCase):
    """A release sweeps the branches earlier releases left behind, and keeps its own.

    Every release wrote `release/pre-<version>` to each repository and `release/post-<next>`
    to the release repositories, and nothing removed either, so 2.9.5 through 2.9.14 were
    still standing in all of them when the accumulation was noticed.
    """

    @staticmethod
    def _branches(remote) -> set:
        output = subprocess.run(
            ["git", "--git-dir", str(remote), "for-each-ref", "--format=%(refname:short)",
             "refs/heads/release/"],
            check=True, capture_output=True, text=True,
        ).stdout
        return {line.strip() for line in output.splitlines() if line.strip()}

    def _strand_older_releases(self, remotes):
        """Leave the refs two earlier releases would have left in every repository."""
        for remote in remotes.values():
            head = subprocess.run(
                ["git", "--git-dir", str(remote), "rev-parse", "refs/heads/main"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            for stale in (
                "release/pre-9.9.1", "release/post-9.9.2-SNAPSHOT",
                "release/pre-9.9.2", "release/post-9.9.3-SNAPSHOT",
            ):
                subprocess.run([
                    "git", "--git-dir", str(remote), "update-ref", f"refs/heads/{stale}", head,
                ], check=True)

    def test_accepting_a_release_retires_superseded_branches_and_keeps_its_own(self):
        state, integrator, remotes, _completed = (
            ReleaseRemoteIntegrationTest.make_integrated_release()
        )
        manifest, _ = state.read_current_manifest()
        self._strand_older_releases(remotes)
        keep = {
            f"release/pre-{manifest['releaseVersion']}",
            f"release/post-{manifest['nextDevelopmentVersion']}",
        }
        for remote in remotes.values():
            self.assertTrue(keep & self._branches(remote), "the release wrote no branch to keep")

        retirement = integrator.retire_superseded_release_branches(manifest)

        self.assertEqual([], retirement["failures"])
        self.assertEqual(sorted(keep), retirement["kept"])
        self.assertEqual(4 * len(remotes), retirement["branchCount"])
        for repository, remote in remotes.items():
            surviving = self._branches(remote)
            self.assertEqual(
                keep & surviving, surviving,
                f"{repository} kept a superseded release branch",
            )

    def test_a_release_branch_somebody_else_made_is_left_alone(self):
        state, integrator, remotes, _completed = (
            ReleaseRemoteIntegrationTest.make_integrated_release()
        )
        manifest, _ = state.read_current_manifest()
        self._strand_older_releases(remotes)
        others = {"release/notes", "release/pre-9.9.1-hotfix", "release/post-9.9.2",
                  "release/pre-flight-checks"}
        for remote in remotes.values():
            for branch in others:
                subprocess.run([
                    "git", "--git-dir", str(remote), "update-ref", f"refs/heads/{branch}",
                    "refs/heads/main",
                ], check=True)

        retirement = integrator.retire_superseded_release_branches(manifest)

        self.assertEqual([], retirement["failures"])
        self.assertEqual(4 * len(remotes), retirement["branchCount"])
        for repository, remote in remotes.items():
            with self.subTest(repository=repository):
                self.assertLessEqual(others, self._branches(remote))
                self.assertNotIn("release/pre-9.9.1", self._branches(remote))

    def test_a_remote_that_refuses_a_delete_is_reported_rather_than_raised(self):
        """The release is already accepted by the time this runs, so it cannot fail it."""
        state, integrator, remotes, _completed = (
            ReleaseRemoteIntegrationTest.make_integrated_release()
        )
        manifest, _ = state.read_current_manifest()
        self._strand_older_releases(remotes)
        refused = sorted(remotes)[0]
        integrator.remote_resolver = (
            lambda repository: "/nonexistent/remote.git"
            if repository == refused else str(remotes[repository])
        )

        retirement = integrator.retire_superseded_release_branches(manifest)

        self.assertEqual([refused], [item["repository"] for item in retirement["failures"]])
        swept = {item["repository"] for item in retirement["repositories"]}
        self.assertEqual(set(remotes) - {refused}, swept)


class ReleaseNexusInventorySearchTest(unittest.TestCase):
    """Nexus indexes snapshots under a timestamped version, releases under the version."""

    class _Http:
        def __init__(self):
            self.urls = []

        def read_json(self, url, missing_ok=False):
            self.urls.append(url)
            return ({"items": [{"name": "cedar-core-library"}]}, b"{}")

    def _publisher(self, http):
        return ReleaseArtifactPublisher(
            ReleaseState(root=Path(tempfile.gettempdir()) / "unused-state"),
            http=http, sleeper=lambda _seconds: None,
        )

    def test_snapshot_inventory_searches_the_base_version(self):
        http = self._Http()
        found = self._publisher(http)._nexus_artifacts(
            "https://nexus.example/repository/snapshots/", "2.9.4-SNAPSHOT",
        )
        self.assertEqual({"cedar-core-library"}, found)
        self.assertIn("maven.baseVersion=2.9.4-SNAPSHOT", http.urls[0])
        self.assertNotIn("&version=", http.urls[0])

    def test_release_inventory_searches_the_version(self):
        http = self._Http()
        found = self._publisher(http)._nexus_artifacts(
            "https://nexus.example/repository/releases/", "2.9.3",
        )
        self.assertEqual({"cedar-core-library"}, found)
        self.assertIn("version=2.9.3", http.urls[0])
        self.assertNotIn("maven.baseVersion", http.urls[0])


class ReleaseMavenSettingsCredentialsTest(unittest.TestCase):
    @staticmethod
    def _write_settings(directory, username="settings-user", password="settings-secret"):
        settings = Path(directory) / ".m2" / "settings.xml"
        settings.parent.mkdir()
        settings.write_text(
            """<settings xmlns="http://maven.apache.org/SETTINGS/1.0.0">
  <servers>
    <server>
      <id>unrelated</id><username>wrong</username><password>wrong</password>
    </server>
    <server>
      <id>bmir-nexus-releases</id>
      <username>{username}</username><password>{password}</password>
    </server>
  </servers>
</settings>
""".format(username=username, password=password),
            encoding="utf-8",
        )

    def test_namespaced_maven_settings_supply_nexus_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            self._write_settings(directory)
            environment = release_train._environment_with_nexus_credentials({
                "HOME": directory,
            })

        self.assertEqual("settings-user", environment["BMIR_NEXUS_USERNAME"])
        self.assertEqual("settings-secret", environment["BMIR_NEXUS_PASSWORD"])

    def test_explicit_environment_credentials_take_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            self._write_settings(directory)
            environment = release_train._environment_with_nexus_credentials({
                "HOME": directory,
                "BMIR_NEXUS_USERNAME": "environment-user",
                "BMIR_NEXUS_PASSWORD": "environment-secret",
            })

        self.assertEqual("environment-user", environment["BMIR_NEXUS_USERNAME"])
        self.assertEqual("environment-secret", environment["BMIR_NEXUS_PASSWORD"])

    def test_http_authentication_uses_maven_settings_without_exposing_the_password(self):
        with tempfile.TemporaryDirectory() as directory:
            self._write_settings(directory)
            client = release_train.HttpClient(environment={"HOME": directory})
            headers = client._headers(
                "https://nexus.bmir.stanford.edu/repository/releases/artifact.jar")

        expected = base64.b64encode(b"settings-user:settings-secret").decode()
        self.assertEqual({"Authorization": f"Basic {expected}"}, headers)


@contextmanager
def _tarfile_without_data_filter():
    """Take the path a Python without tarfile's data filter takes, as 3.10.11 does."""
    with patch.object(archives, "HAS_DATA_FILTER", False):
        yield


class ReleaseSourceArchiveExtractionTest(unittest.TestCase):
    """Extraction on a Python whose tarfile predates `extractall(filter=...)`."""

    @staticmethod
    def _archive(directory, members):
        path = Path(directory) / "source.tar"
        with tarfile.open(path, mode="w") as archive:
            for member, payload in members:
                if payload is None:
                    archive.addfile(member)
                else:
                    member.size = len(payload)
                    archive.addfile(member, io.BytesIO(payload))
        return path

    def test_extracts_tracked_source_without_the_data_filter(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = self._archive(directory, [(tarfile.TarInfo("pom.xml"), b"<project/>")])
            destination = Path(directory) / "source"
            destination.mkdir()
            with _tarfile_without_data_filter():
                _extract_source_archive(archive, destination)
            self.assertEqual((destination / "pom.xml").read_bytes(), b"<project/>")

    def test_refuses_a_member_that_leaves_the_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = self._archive(directory, [(tarfile.TarInfo("../escaped.xml"), b"x")])
            destination = Path(directory) / "source"
            destination.mkdir()
            with _tarfile_without_data_filter():
                with self.assertRaises(ReleaseError):
                    _extract_source_archive(archive, destination)
            self.assertFalse((Path(directory) / "escaped.xml").exists())

    def test_refuses_a_link_that_leaves_the_destination(self):
        link = tarfile.TarInfo("key.pem")
        link.type = tarfile.SYMTYPE
        link.linkname = "../../etc/passwd"
        with tempfile.TemporaryDirectory() as directory:
            archive = self._archive(directory, [(link, None)])
            destination = Path(directory) / "source"
            destination.mkdir()
            with _tarfile_without_data_filter():
                with self.assertRaises(ReleaseError):
                    _extract_source_archive(archive, destination)

    def test_keeps_a_link_that_stays_inside_the_destination(self):
        link = tarfile.TarInfo("module/pom.xml")
        link.type = tarfile.SYMTYPE
        link.linkname = "../pom.xml"
        with tempfile.TemporaryDirectory() as directory:
            archive = self._archive(directory, [
                (tarfile.TarInfo("pom.xml"), b"<project/>"),
                (link, None),
            ])
            destination = Path(directory) / "source"
            destination.mkdir()
            with _tarfile_without_data_filter():
                _extract_source_archive(archive, destination)
            self.assertEqual((destination / "module" / "pom.xml").read_bytes(), b"<project/>")


class ReleaseArtifactPublicationTest(unittest.TestCase):
    @staticmethod
    def _publication_plan():
        return {
            "maven": {
                "releaseRepository": "https://nexus.example/repository/releases/",
                "nextDevelopmentRepository": "https://nexus.example/repository/snapshots/",
                "requiredArtifacts": ["repo-main"],
            },
            "npm": {
                "registry": "https://nexus.example/repository/npm/",
                "surfaces": [{
                    "id": "main", "repository": "repo-main", "directory": ".",
                }],
            },
        }

    @classmethod
    def make_release(cls):
        state, integrator, remotes, completed = (
            ReleaseRemoteIntegrationTest.make_integrated_release()
        )
        state.update_current_manifest({
            "publicationPlan": cls._publication_plan(),
            "mavenPhases": [{"name": "main", "repository": "repo-main"}],
        })
        manifest, _ = state.read_current_manifest()
        return state, integrator, remotes, manifest

    def test_publication_plan_uses_release_git_provenance_and_only_stable_npm(self):
        state, _integrator, _remotes, manifest = self.make_release()
        publisher = ReleaseArtifactPublisher(state, executor=lambda *_args: {})
        tasks = publisher.tasks(manifest)
        identifiers = [task["id"] for task in tasks]
        self.assertEqual([
            "maven:release:publish",
            "maven:release:verify",
            "npm:release:main",
        ], identifiers)
        # The snapshots are their own plan because they are deployed before the remotes
        # are integrated, so they cannot be bound to the integration record.
        self.assertEqual([
            "maven:nextDevelopment:main",
            "maven:nextDevelopment:verify",
        ], [task["id"] for task in publisher.snapshot_tasks(manifest)])
        npm_task = tasks[2]
        integration = manifest["remoteIntegration"]["completedTasks"]["repo-main"]
        self.assertEqual(integration["main"]["commit"], npm_task["expectedCommit"])
        self.assertNotIn("npm:nextDevelopment", " ".join(identifiers))

    def test_failed_publication_resumes_after_verified_completed_tasks(self):
        state, integrator, _remotes, manifest = self.make_release()
        calls = []

        class FakePublisher:
            @staticmethod
            def ensure_nexus_ready(_purpose):
                return None

            @staticmethod
            def tasks(_manifest):
                return [
                    {"id": "one", "kind": "fake"},
                    {"id": "two", "kind": "fake"},
                    {"id": "three", "kind": "fake"},
                ]

            @staticmethod
            def snapshot_tasks(_manifest):
                return []

            def run_task(self, _manifest, task):
                calls.append(task["id"])
                if task["id"] == "two" and calls.count("two") == 1:
                    raise ReleaseError("registry unavailable")
                return {**task, "proof": task["id"]}

            @staticmethod
            def verify_record(_manifest, record, _tasks=None):
                if record.get("proof") != record.get("id"):
                    raise ReleaseError("publication proof changed")

        publisher = FakePublisher()
        with self.assertRaisesRegex(ReleaseError, "registry unavailable"):
            publish_active_release(
                state, publisher, remote_integrator=integrator,
            )
        failed, _ = state.read_current_manifest()
        self.assertEqual("artifact-publication-failed", failed["phase"])
        self.assertEqual({"one"}, set(failed["artifactPublication"]["completedTasks"]))

        completed = publish_active_release(
            state, publisher, remote_integrator=integrator,
        )
        self.assertEqual("artifacts-published", completed["phase"])
        self.assertEqual(["one", "two", "two", "three"], calls)

    def test_old_ledger_snapshot_records_are_classified_by_task_identity(self):
        class FakePublisher:
            @staticmethod
            def tasks(_manifest):
                return [{"id": "stable", "kind": "fake"}]

            @staticmethod
            def snapshot_tasks(_manifest):
                return [{"id": "maven:nextDevelopment:verify", "kind": "fake"}]

        manifest = {
            "artifactPublication": {
                "completedTasks": {
                    "stable": {"id": "stable", "kind": "fake"},
                    "maven:nextDevelopment:verify": {
                        "id": "maven:nextDevelopment:verify", "kind": "fake"},
                },
            },
        }

        _release_tasks, releases, _snapshot_tasks, snapshots = (
            release_train._publication_evidence_by_plan(
                manifest, FakePublisher(), require_complete=True))

        self.assertEqual(["stable"], [record["id"] for record in releases])
        self.assertEqual(
            ["maven:nextDevelopment:verify"],
            [record["id"] for record in snapshots],
        )

    def test_nexus_guard_opens_before_publication_changes_the_ledger(self):
        class OpenCircuit:
            @staticmethod
            def ensure_nexus_ready(_purpose):
                raise ReleaseError("Nexus circuit breaker is open")

        state, integrator, _remotes, _manifest = self.make_release()
        before, path = state.read_current_manifest()
        before_bytes = path.read_bytes()

        with self.assertRaisesRegex(ReleaseError, "circuit breaker is open"):
            publish_active_release(
                state, OpenCircuit(), remote_integrator=integrator)

        after, _ = state.read_current_manifest()
        self.assertEqual(before, after)
        self.assertEqual(before_bytes, path.read_bytes())

    def test_maven_release_upload_accepts_only_identical_existing_bytes(self):
        class ExistingHttp:
            def __init__(self, content):
                self.content = content

            def read(self, _url, missing_ok=False):
                return self.content

        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory) / "repository"
            artifact = local / "org/metadatacenter/repo-main/2.9.3/repo-main-2.9.3.jar"
            artifact.parent.mkdir(parents=True)
            artifact.write_bytes(b"release bytes")
            task = {
                "id": "maven:release:publish",
                "kind": "maven-release-upload",
                "variant": "release",
                "version": "2.9.3",
                "repository": "https://nexus.example/repository/releases/",
                "localRepository": str(local),
            }
            publisher = ReleaseArtifactPublisher(
                ReleaseState(root=Path(directory) / "state"),
                http=ExistingHttp(b"release bytes"),
            )
            record = publisher._publish_maven_release(task)
            self.assertEqual(
                hashlib.sha256(b"release bytes").hexdigest(),
                record["files"]["org/metadatacenter/repo-main/2.9.3/repo-main-2.9.3.jar"],
            )
            publisher.http = ExistingHttp(b"different")
            with self.assertRaisesRegex(ReleaseError, "different bytes"):
                publisher._publish_maven_release(task)

    def test_maven_release_upload_reports_every_file_and_its_disposition(self):
        class MixedHttp:
            @staticmethod
            def read(url, missing_ok=False):
                return b"first" if url.endswith("repo-main-2.9.3.jar") else None

        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory) / "repository"
            version = local / "org/metadatacenter/repo-main/2.9.3"
            version.mkdir(parents=True)
            (version / "repo-main-2.9.3.jar").write_bytes(b"first")
            (version / "repo-main-2.9.3.pom").write_bytes(b"second")
            task = {
                "id": "maven:release:publish",
                "kind": "maven-release-upload",
                "variant": "release",
                "version": "2.9.3",
                "repository": "https://nexus.example/repository/releases/",
                "localRepository": str(local),
            }
            progress = []
            uploads = []
            publisher = ReleaseArtifactPublisher(
                ReleaseState(root=Path(directory) / "state"),
                http=MixedHttp(), progress_reporter=progress.append, verbose=True,
            )
            publisher._upload = lambda destination, content: uploads.append(
                (destination, content))

            # The files are uploaded on worker threads, which a console capture does not see.
            with redirect_stdout(io.StringIO()) as output:
                record = publisher._publish_maven_release(task)

        self.assertEqual([0, 1, 2], [item["completedFiles"] for item in progress])
        self.assertEqual(2, progress[-1]["totalFiles"])
        self.assertEqual(1, progress[-1]["uploadedFiles"])
        self.assertEqual(1, progress[-1]["existingFiles"])
        self.assertEqual(1, record["uploadedFiles"])
        self.assertEqual(1, record["existingFiles"])
        self.assertEqual(1, len(uploads))
        self.assertIn("2/2 files", output.getvalue())

    def test_a_connection_that_breaks_mid_response_is_retryable(self):
        http = SimpleNamespace(opener=None)
        publisher = ReleaseArtifactPublisher(
            ReleaseState(root=Path(tempfile.gettempdir()) / "upload-state"), http=http,
            environment=PREFLIGHT_ENVIRONMENT)
        for error in (RemoteDisconnected("closed"), BadStatusLine("?"), IncompleteRead(b""),
                      TimeoutError("slow")):
            http.opener = Mock(side_effect=error)
            with self.subTest(error=type(error).__name__), \
                    self.assertRaises(RetryableReleaseError):
                publisher._upload("https://nexus.example/repository/releases/a.jar", b"content")

    def test_the_ledger_is_written_for_the_first_and_last_file_and_once_a_second_between(self):
        class Files:
            progress_reporter = None

            @staticmethod
            def ensure_nexus_ready(_purpose):
                return None

            @staticmethod
            def tasks(_manifest):
                return [{"id": "maven:release:publish", "kind": "maven-release-upload"}]

            @staticmethod
            def snapshot_tasks(_manifest):
                return []

            @staticmethod
            def verify_record(_manifest, _record, _tasks=None):
                return None

            def run_task(self, _manifest, task):
                for completed in range(0, 101):
                    clock[0] += 0.05
                    self.progress_reporter({"task": task["id"], "completedFiles": completed,
                                            "totalFiles": 100})
                raise ReleaseError("stopped after the last file")

        clock = [1000.0]
        state, integrator, _remotes, _manifest = self.make_release()
        written = []
        update = state.update_current_manifest

        def recording(changes):
            progress = (changes.get("artifactPublication") or {}).get("inProgressTask")
            if isinstance(progress, dict) and "completedFiles" in progress:
                written.append(progress["completedFiles"])
            return update(changes)

        with patch.object(state, "update_current_manifest", recording), \
                patch.object(lifecycle, "time", SimpleNamespace(monotonic=lambda: clock[0])), \
                self.assertRaisesRegex(ReleaseError, "stopped after the last file"):
            publish_active_release(state, Files(), remote_integrator=integrator)

        self.assertEqual((0, 100), (written[0], written[-1]))
        self.assertGreaterEqual(len(written), 5)
        self.assertLessEqual(len(written), 8)

    def test_in_progress_maven_file_count_is_checkpointed_and_rendered(self):
        class ProgressThenFailure:
            progress_reporter = None

            @staticmethod
            def ensure_nexus_ready(_purpose):
                return None

            @staticmethod
            def tasks(_manifest):
                return [{
                    "id": "maven:release:publish",
                    "kind": "maven-release-upload",
                }]

            @staticmethod
            def snapshot_tasks(_manifest):
                return []

            @staticmethod
            def verify_record(_manifest, _record, _tasks=None):
                return None

            def run_task(self, _manifest, _task):
                self.progress_reporter({
                    "id": "maven:release:publish",
                    "kind": "maven-release-upload",
                    "completedFiles": 47,
                    "totalFiles": 126,
                    "uploadedFiles": 40,
                    "existingFiles": 7,
                    "currentFile": "org/metadatacenter/cedar-parent/2.9.3/cedar-parent.pom",
                    "updatedAt": "2026-09-01T12:00:00+00:00",
                })
                raise ReleaseError("connection reset")

        state, integrator, _remotes, _manifest = self.make_release()
        external_progress = []
        publisher = ProgressThenFailure()
        publisher.progress_reporter = external_progress.append
        for _attempt in range(2):
            with self.assertRaisesRegex(ReleaseError, "connection reset"):
                publish_active_release(
                    state, publisher, remote_integrator=integrator,
                )
        manifest, path = state.read_current_manifest()
        with release_train.console.capture() as capture:
            release_train._render_release_status(manifest, path)

        self.assertEqual(2, len(external_progress))
        progress = manifest["artifactPublication"]["inProgressTask"]
        self.assertEqual(47, progress["completedFiles"])
        self.assertIn("Maven files 47/126", capture.get())
        self.assertIn("Current Maven file", capture.get())
        self.assertIn("uploaded 40, already present 7", capture.get())

    def test_npm_registry_verification_requires_exact_tarball_and_git_commit(self):
        package = {
            "name": "cedar-frontend",
            "version": "2.9.3",
            "gitHead": "a" * 40,
        }
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            content = json.dumps(package).encode()
            info = tarfile.TarInfo("package/package.json")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        tarball = stream.getvalue()
        tarball_url = "https://nexus.example/cedar-frontend.tgz"
        package_url = "https://nexus.example/repository/npm/cedar-frontend"
        package_integrity = integrity(tarball)

        class RegistryHttp:
            def read_json(self, url, missing_ok=False):
                self.last_url = url
                return ({"versions": {"2.9.3": {
                    "dist": {"tarball": tarball_url, "integrity": package_integrity},
                }}}, b"{}")

            def read(self, url, missing_ok=False):
                self.last_url = url
                return tarball

        task = {
            "id": "npm:release:main",
            "kind": "npm-release",
            "version": "2.9.3",
            "registry": "https://nexus.example/repository/npm/",
            "expectedCommit": "a" * 40,
        }
        evidence = {
            "name": "cedar-frontend",
            "integrity": package_integrity,
            "tarballSha256": hashlib.sha256(tarball).hexdigest(),
        }
        publisher = ReleaseArtifactPublisher(
            ReleaseState(root=Path(tempfile.gettempdir()) / "unused-state"),
            http=RegistryHttp(), sleeper=lambda _seconds: None,
        )
        verified = publisher._verify_npm_package(task, evidence, wait=False)
        self.assertEqual(tarball_url, verified["tarball"])
        bad = {**evidence, "tarballSha256": "0" * 64}
        with self.assertRaisesRegex(ReleaseError, "tarball differs"):
            publisher._verify_npm_package(task, bad, wait=False)

    def test_failed_npm_publish_retains_its_captured_output(self):
        with tempfile.TemporaryDirectory() as directory:
            attempt = Path(directory) / "attempt"
            workspace = attempt / "workspace"
            workspace.mkdir(parents=True)
            tarball = attempt / "cedar-frontend-2.9.3.tgz"
            tarball.write_bytes(b"packed")
            task = {
                "id": "npm:release:frontend",
                "kind": "npm-release",
                "version": "2.9.3",
                "registry": "https://nexus.example/repository/npm/",
                "workspace": str(workspace),
            }
            publisher = ReleaseArtifactPublisher(
                ReleaseState(root=Path(directory) / "state"))
            evidence = {
                "name": "cedar-frontend",
                "integrity": "sha512-evidence",
                "tarballSha256": "0" * 64,
            }
            with patch.object(publisher, "_pack_npm", return_value=(tarball, evidence)), \
                    patch.object(publisher, "_npm_version_record", return_value=None), \
                    patch.object(release_train.subprocess, "run", return_value=
                                 FakeCompletedProcess(returncode=1, stderr="registry refused")):
                with self.assertRaisesRegex(ReleaseError, "npm publish exited with code 1"):
                    publisher._publish_npm(task)

            log = attempt / "publication-logs" / "npm-release-frontend.log"
            self.assertEqual("registry refused\n", log.read_text(encoding="utf-8"))

    RETAINED_TASK = {
        "id": "npm:release:frontend",
        "kind": "npm-release",
        "version": "2.9.3",
        "registry": "https://nexus.example/repository/npm/",
        "retainedRegistry": "https://nexus.example/repository/npm-retained/",
    }

    def test_npm_release_publishes_the_same_tarball_to_the_retained_registry(self):
        with tempfile.TemporaryDirectory() as directory:
            attempt = Path(directory) / "attempt"
            workspace = attempt / "workspace"
            workspace.mkdir(parents=True)
            tarball = attempt / "cedar-frontend-2.9.3.tgz"
            tarball.write_bytes(b"packed")
            task = {**self.RETAINED_TASK, "workspace": str(workspace)}
            evidence = {"name": "cedar-frontend", "integrity": "sha512-evidence",
                        "tarballSha256": "0" * 64}
            publisher = ReleaseArtifactPublisher(ReleaseState(root=Path(directory) / "state"))
            published = []

            def run(command, **_kwargs):
                published.append(command)
                return FakeCompletedProcess(returncode=0, stdout=f"published to {command[6]}")

            def verify(verified_task, verified_evidence, *, wait):
                return {**verified_evidence, "verifiedAt": "now",
                        "tarball": verified_task["registry"] + "cedar-frontend-2.9.3.tgz"}

            with patch.object(publisher, "_pack_npm", return_value=(tarball, evidence)), \
                    patch.object(publisher, "_npm_version_record", return_value=None), \
                    patch.object(publisher, "_verify_npm_package", side_effect=verify), \
                    patch.object(release_train.subprocess, "run", side_effect=run):
                record = publisher._publish_npm(task)

            self.assertEqual([task["registry"], task["retainedRegistry"]],
                             [command[6] for command in published])
            self.assertEqual({str(tarball)}, {command[2] for command in published})
            self.assertEqual(task["registry"] + "cedar-frontend-2.9.3.tgz", record["tarball"])
            retained = record["retained"]
            self.assertEqual(task["retainedRegistry"] + "cedar-frontend-2.9.3.tgz", retained["tarball"])
            self.assertEqual(f"published to {task['retainedRegistry']}\n",
                             Path(retained["log"]).read_text(encoding="utf-8"))

    def test_a_recorded_npm_release_without_its_retained_copy_does_not_verify(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "npm-release-frontend.log"
            log.write_text("published\n", encoding="utf-8")
            record = {**self.RETAINED_TASK, "log": str(log),
                      "logSha256": hashlib.sha256(b"published\n").hexdigest()}
            publisher = ReleaseArtifactPublisher(ReleaseState(root=Path(directory) / "state"))
            with patch.object(publisher, "_verify_workspace"), \
                    patch.object(publisher, "_verify_npm_package"):
                with self.assertRaisesRegex(ReleaseError, "no retained copy"):
                    publisher.verify_record({}, record, tasks=[self.RETAINED_TASK])

    def test_npm_pack_is_archived_from_the_integrated_commit_with_git_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            root = workspace / "frontend"
            root.mkdir(parents=True)
            (root / "package.json").write_text(json.dumps({
                "name": "cedar-frontend",
                "version": "2.9.3",
                "publishConfig": {"registry": "https://nexus.example/repository/npm/"},
            }) + "\n", encoding="utf-8")
            (root / "README.md").write_text("frontend\n", encoding="utf-8")
            runtime = root / "node_modules" / "cedar-runtime" / "runtime.js"
            runtime.parent.mkdir(parents=True)
            runtime.write_text("runtime bytes\n", encoding="utf-8")
            commit = ReleaseWorkspaceTest._commit_repository(root)
            tree = ReleaseLocalRefsTest._git(root, "rev-parse", "HEAD^{tree}")
            task = {
                "id": "npm:release:frontend",
                "kind": "npm-release",
                "repository": "frontend",
                "directory": ".",
                "version": "2.9.3",
                "registry": "https://nexus.example/repository/npm/",
                "workspace": str(workspace),
                "expectedCommit": commit,
                "expectedTree": tree,
                "packedRuntimeDirectories": ["node_modules"],
            }
            publisher = ReleaseArtifactPublisher(
                ReleaseState(root=Path(directory) / "state"),
            )
            tarball, evidence = publisher._pack_npm(task)
            package = publisher._npm_tarball_package("packed frontend", tarball.read_bytes())
            self.assertEqual(release_train._file_sha256(tarball), evidence["tarballSha256"])
            release_train._verify_integrity("packed frontend", tarball.read_bytes(), evidence["integrity"])
            self.assertEqual("cedar-frontend", evidence["name"])
            self.assertEqual(commit, package["gitHead"])
            self.assertEqual("2.9.3", package["version"])
            self.assertEqual(
                release_train._file_sha256(runtime),
                evidence["runtimeFiles"]["node_modules/cedar-runtime/runtime.js"],
            )
            publisher._verify_npm_tarball_files(
                "packed frontend", tarball.read_bytes(), evidence["runtimeFiles"],
            )

    def test_npm_pack_includes_a_generated_build_proven_by_release_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            root = workspace / "cedar-generated-npm-surface"
            root.mkdir(parents=True)
            (root / ".gitignore").write_text("dist/\n", encoding="utf-8")
            (root / "package.json").write_text(json.dumps({
                "name": "cedar-generated-npm-surface",
                "version": "2.9.10",
                "main": "dist/index.js",
                "files": ["dist"],
                "publishConfig": {"registry": "https://nexus.example/repository/npm/"},
            }) + "\n", encoding="utf-8")
            commit = ReleaseWorkspaceTest._commit_repository(root)
            tree = ReleaseLocalRefsTest._git(root, "rev-parse", "HEAD^{tree}")
            generated = root / "dist" / "index.js"
            generated.parent.mkdir()
            generated.write_text("module.exports = {};\n", encoding="utf-8")
            log = Path(directory) / "build.log"
            log.write_text("build passed\n", encoding="utf-8")
            build_record = {
                "id": "release:npm:generated-npm-surface:build",
                "buildOutput": str(root / "dist"),
                "outputFiles": release_train._directory_file_hashes(root / "dist"),
                "log": str(log),
                "logSha256": release_train._file_sha256(log),
            }
            state = SimpleNamespace(read_current_manifest=lambda: ({
                "buildValidation": {"completedTasks": {
                    build_record["id"]: build_record,
                }},
            }, None))
            task = {
                "id": "npm:release:generated-npm-surface",
                "kind": "npm-release",
                "repository": "cedar-generated-npm-surface",
                "directory": ".",
                "version": "2.9.10",
                "registry": "https://nexus.example/repository/npm/",
                "workspace": str(workspace),
                "expectedCommit": commit,
                "expectedTree": tree,
                "generatedBuildOutput": "dist",
                "buildEvidenceId": build_record["id"],
            }
            publisher = ReleaseArtifactPublisher(state)

            tarball, evidence = publisher._pack_npm(task)

            self.assertEqual(
                release_train._file_sha256(generated),
                evidence["runtimeFiles"]["dist/index.js"],
            )
            publisher._verify_npm_tarball_files(
                "packed surface", tarball.read_bytes(), evidence["runtimeFiles"],
            )

    def test_npm_pack_includes_the_staged_outputs_release_validation_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            root = workspace / "cedar-template-designer"
            root.mkdir(parents=True)
            (root / ".gitignore").write_text("app/components/\napp/host/\n", encoding="utf-8")
            (root / ".npmignore").write_text("node_modules/\n", encoding="utf-8")
            (root / "app").mkdir()
            (root / "app" / "index.html").write_text("<html></html>\n", encoding="utf-8")
            (root / "package.json").write_text(json.dumps({
                "name": "cedar-template-designer",
                "version": "2.9.38",
                "publishConfig": {"registry": "https://nexus.example/repository/npm/"},
            }) + "\n", encoding="utf-8")
            commit = ReleaseWorkspaceTest._commit_repository(root)
            tree = ReleaseLocalRefsTest._git(root, "rev-parse", "HEAD^{tree}")
            components = root / "app" / "components" / "page-size.json"
            components.parent.mkdir()
            components.write_text("{\"files\": []}\n", encoding="utf-8")
            host = root / "app" / "host" / "host.js"
            host.parent.mkdir()
            host.write_text("host\n", encoding="utf-8")
            log = Path(directory) / "stage.log"
            log.write_text("staged\n", encoding="utf-8")
            outputs = {relative: str(root / relative)
                       for relative in ("app/components", "app/host")}
            stage_record = {
                "id": "release:npm:template-designer:stage",
                "stagedOutputs": outputs,
                "stagedFiles": {relative: release_train._directory_file_hashes(Path(path))
                                for relative, path in outputs.items()},
                "log": str(log),
                "logSha256": release_train._file_sha256(log),
            }
            state = SimpleNamespace(read_current_manifest=lambda: ({
                "buildValidation": {"completedTasks": {stage_record["id"]: stage_record}},
            }, None))
            task = {
                "id": "npm:release:template-designer",
                "kind": "npm-release",
                "repository": "cedar-template-designer",
                "directory": ".",
                "version": "2.9.38",
                "registry": "https://nexus.example/repository/npm/",
                "workspace": str(workspace),
                "expectedCommit": commit,
                "expectedTree": tree,
                "stagedBuild": {"command": ["npm", "run", "prepare:components"],
                                "outputs": ["app/components", "app/host"]},
                "stagedEvidenceId": stage_record["id"],
            }
            publisher = ReleaseArtifactPublisher(state)

            tarball, evidence = publisher._pack_npm(task)

            self.assertEqual(
                {"app/components/page-size.json": release_train._file_sha256(components),
                 "app/host/host.js": release_train._file_sha256(host)},
                evidence["runtimeFiles"])
            publisher._verify_npm_tarball_files(
                "packed Designer", tarball.read_bytes(), evidence["runtimeFiles"],
            )

            host.write_text("changed after validation\n", encoding="utf-8")
            with self.assertRaisesRegex(ReleaseError, "staged output app/host changed"):
                publisher._pack_npm(task)

    def test_the_designer_release_stages_what_its_image_requires(self):
        designer = next(surface for surface in release_train.NPM_RELEASE_SURFACES
                        if surface["repository"] == "cedar-template-designer")
        self.assertIn("app/components", designer["stagedBuild"]["outputs"])
        self.assertIn("app/host", designer["stagedBuild"]["outputs"])
        self.assertEqual(["npm", "run", "prepare:components"], designer["stagedBuild"]["command"])


class FakeNexus:
    """Stand in for HttpClient, failing only the URLs a test names."""

    def __init__(self, failing=frozenset(), status=500):
        self.failing = set(failing)
        self.status = status
        self.reads = []

    def read(self, url, *, missing_ok=False):
        self.reads.append(url)
        if url in self.failing:
            raise ReleaseError(f"cannot read {url}: HTTP {self.status}")
        return b"{}"

    def read_json(self, url, *, missing_ok=False):
        return {}, b"{}"


class NexusCircuitBreakerTest(unittest.TestCase):
    def test_healthy_gate_uses_only_status_and_one_real_repository_read(self):
        http = FakeNexus()
        guard = release_train.NexusCircuitBreaker(http, PREFLIGHT_ENVIRONMENT)

        guard.require("artifact publication")

        self.assertEqual([
            release_train.NEXUS_WRITABLE_ENDPOINT,
            release_train.NEXUS_REPOSITORY_PROBE,
        ], http.reads)

    def test_repository_http_failure_opens_without_becoming_retryable(self):
        http = FakeNexus(
            failing={release_train.NEXUS_REPOSITORY_PROBE}, status=500)
        guard = release_train.NexusCircuitBreaker(http, PREFLIGHT_ENVIRONMENT)

        with self.assertRaisesRegex(ReleaseError, "daily request budget") as raised:
            guard.require("release acceptance")

        self.assertNotIsInstance(raised.exception, RetryableReleaseError)
        self.assertEqual(2, len(http.reads))

    def test_direct_connection_failure_remains_bounded_retry_material(self):
        class OfflineNexus(FakeNexus):
            def read(self, url, *, missing_ok=False):
                self.reads.append(url)
                raise RetryableReleaseError("connection reset")

        with self.assertRaises(RetryableReleaseError):
            release_train.NexusCircuitBreaker(
                OfflineNexus(), PREFLIGHT_ENVIRONMENT).require("snapshot publication")

    def test_missing_probe_is_not_reported_as_quota_exhaustion(self):
        http = FakeNexus(failing={release_train.NEXUS_REPOSITORY_PROBE}, status=404)
        with self.assertRaises(ReleaseError) as raised:
            release_train.NexusCircuitBreaker(http, PREFLIGHT_ENVIRONMENT).require('publication')
        self.assertIn('HTTP 404', str(raised.exception))
        self.assertNotIn('daily request budget', str(raised.exception))


class FakeCompletedProcess:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeCommands:
    """Answer commands by the first matching prefix, so a check drives real argument lists."""

    def __init__(self, answers=None, default=FakeCompletedProcess()):
        self.answers = answers or {}
        self.default = default
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        for prefix, answer in self.answers.items():
            if list(args)[:len(prefix)] == list(prefix):
                return answer
        return self.default


PREFLIGHT_ENVIRONMENT = {
    "PATH": os.environ.get("PATH", ""),
    "CEDAR_HOME": "/tmp/cedar-preflight",
    "CEDAR_HOST": "metadatacenter.orgx",
    "CEDAR_DEVELOP_HOME": "/tmp/cedar-preflight/cedar-development",
    "CEDAR_NET_GATEWAY": "10.0.0.1",
    "CEDAR_FRONTEND_TARGET": "native",
    "BMIR_NEXUS_USERNAME": "releaser",
    "BMIR_NEXUS_PASSWORD": "secret",
}


class ReleasePreflightTest(unittest.TestCase):
    """Every check answers a question that once cost a release its build phase."""

    def _preflight(self, *, environment=None, commands=None, http=None,
                   manifest=None, root=None, accepted=None, accepted_main_only=None):
        values = dict(PREFLIGHT_ENVIRONMENT)
        if root is not None:
            values["CEDAR_HOME"] = str(root)
        values.update(environment or {})
        payload = manifest or manifest_fixture()
        return ReleasePreflight(
            payload,
            state=ReleaseState(root=Path(tempfile.gettempdir()) / "preflight-state"),
            command_runner=commands or FakeCommands(),
            http=http or FakeNexus(),
            environment=values,
            accepted_red_develop=accepted,
            accepted_main_only=accepted_main_only,
            ci_sleeper=lambda _delay: None,
            ci_delays=(),
        )

    @staticmethod
    def _checked_out(directory, repository, *, files=None):
        root = Path(directory) / repository
        root.mkdir(parents=True, exist_ok=True)
        (root / "license.txt").write_text(
            "Copyright (c) 2026, The Board of Trustees\n", encoding="utf-8")
        for relative, content in (files or {}).items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        return root

    def test_java_other_than_seventeen_is_refused(self):
        commands = FakeCommands({
            ("java", "-version"): FakeCompletedProcess(
                stderr='openjdk version "25.0.1" 2025-10-21'),
        })
        findings = self._preflight(commands=commands).check_toolchain()

        self.assertTrue(findings)
        self.assertIn("Java 25", findings[0].message)
        # Whatever the host, the remedy has to say which variable to set and to what. Asserting the
        # macOS command here made this pass only on a Mac.
        self.assertIn("JAVA_HOME", findings[0].remedy)
        self.assertIn("21", findings[0].remedy)

    def test_the_java_remedy_suits_the_host_giving_it(self):
        with patch("platform.system", return_value="Darwin"):
            self.assertIn("java_home -v 21", release_train.java_remediation())
        with patch("platform.system", return_value="Linux"):
            linux = release_train.java_remediation()
        self.assertNotIn("java_home -v 21", linux)
        self.assertIn("/usr/lib/jvm/java-21", linux)

    def test_java_seventeen_passes(self):
        commands = FakeCommands({
            ("java", "-version"): FakeCompletedProcess(
                stderr='openjdk version "21.0.13" 2024-10-15'),
            ("node", "--version"): FakeCompletedProcess(stdout="v24.24.0"),
        })
        self.assertEqual([], self._preflight(commands=commands).check_toolchain())

    def test_orphaned_embedded_mongo_blocks_release_before_building(self):
        mongod = Path("/Users/test/.embedmongo/5.0/mongod")
        orphan = EmbeddedMongoProcess(42, mongod, ("127.0.0.1:42317",), 1)
        live = EmbeddedMongoProcess(43, mongod, (), 5120)
        with patch.object(preflight, "embedded_mongo_processes", return_value=[orphan, live]):
            findings = self._preflight().check_embedded_test_processes()

        self.assertEqual(2, len(findings))
        self.assertTrue(findings[0].fatal)
        self.assertIn("PID 42", findings[0].message)
        self.assertNotIn("PID 43", findings[0].message)
        self.assertIn("cedarcli test cleanup", findings[0].remedy)
        self.assertFalse(findings[1].fatal)
        self.assertIn("PID 43", findings[1].message)

    def test_a_running_tests_mongod_does_not_block_a_release(self):
        live = EmbeddedMongoProcess(43, Path("/Users/test/.embedmongo/5.0/mongod"), (), 5120)
        with patch.object(preflight, "embedded_mongo_processes", return_value=[live]):
            findings = self._preflight().check_embedded_test_processes()

        self.assertEqual([False], [finding.fatal for finding in findings])

    def test_node_is_checked_when_java_is_missing(self):
        commands = FakeCommands({
            ("java", "-version"): FakeCompletedProcess(returncode=127, stderr="not found"),
            ("node", "--version"): FakeCompletedProcess(stdout="v22.22.0"),
        })
        messages = [finding.message for finding in
                    self._preflight(commands=commands).check_toolchain()]

        self.assertEqual(2, len(messages))
        self.assertIn("java is not on PATH", messages[0])
        self.assertIn("v22.22.0", messages[1])

    def test_node_other_than_the_release_pin_is_refused(self):
        commands = FakeCommands({
            ("java", "-version"): FakeCompletedProcess(
                stderr='openjdk version "21.0.13" 2024-10-15'),
            ("node", "--version"): FakeCompletedProcess(stdout="v22.22.0"),
        })
        findings = self._preflight(commands=commands).check_toolchain()

        self.assertEqual(1, len(findings))
        self.assertIn("v24.24.0", findings[0].message)

    def test_an_unsourced_profile_is_named_variable_by_variable(self):
        findings = self._preflight(
            environment={"CEDAR_DEVELOP_HOME": "", "CEDAR_NET_GATEWAY": ""}).check_profile()

        self.assertEqual(1, len(findings))
        self.assertIn("CEDAR_DEVELOP_HOME", findings[0].message)
        self.assertIn("CEDAR_NET_GATEWAY", findings[0].message)
        self.assertIn("cedar-profile-native.sh", findings[0].remedy)

    def test_disk_budget_is_derived_from_the_release_work_plan(self):
        small = manifest_fixture()
        small.update({
            "sourceRepositories": {"source": "a" * 40},
            "releaseRepositories": ["source"],
            "mavenRepositories": ["source"],
        })
        large = copy.deepcopy(small)
        large["sourceRepositories"]["second"] = "b" * 40
        large["releaseRepositories"].append("second")
        large["mavenRepositories"].append("second")

        small_budget = release_train.ReleaseSpaceEstimator(small).estimate()
        large_budget = release_train.ReleaseSpaceEstimator(large).estimate()

        self.assertGreater(large_budget.required_bytes, small_budget.required_bytes)
        self.assertIn("Maven release/next builds", large_budget.summary())

    def test_a_release_past_its_builds_needs_no_room_for_them(self):
        manifest = manifest_fixture()
        manifest.update({
            "sourceRepositories": {"source": "a" * 40},
            "releaseRepositories": ["source"],
            "mavenRepositories": ["source"],
        })
        required = {}
        for phase in ("validated", "started", "build-validation-failed", "builds-validated",
                      "artifact-publication-failed", "accepted"):
            budget = release_train.ReleaseSpaceEstimator({**manifest, "phase": phase}).estimate()
            required[phase] = budget.required_bytes
            self.assertIn("publication caches and logs", budget.summary())

        self.assertEqual(required["validated"], required["started"])
        self.assertEqual(required["validated"], required["build-validation-failed"])
        self.assertLess(required["builds-validated"], required["validated"])
        self.assertEqual(required["builds-validated"], required["artifact-publication-failed"])
        self.assertEqual(required["builds-validated"], required["accepted"])

    def test_disk_failure_reports_the_estimate_breakdown(self):
        budget = release_train.ReleaseSpaceBudget(
            {"clean checkouts": 8 * 1024 ** 3}, 4 * 1024 ** 3)
        estimator = SimpleNamespace(estimate=lambda: budget)
        preflight = self._preflight()
        preflight.space_estimator = estimator
        disk = SimpleNamespace(free=10 * 1024 ** 3)

        with patch.object(release_train.shutil, "disk_usage", return_value=disk):
            findings = preflight.check_disk_space()

        self.assertEqual(1, len(findings))
        self.assertIn("estimated to need 12.0 GiB", findings[0].message)
        self.assertIn("clean checkouts 8.0 GiB", findings[0].message)

    def test_preflight_covers_independent_cee_consumers_that_receive_refs(self):
        manifest = self._release_of("repo-one")
        manifest["cee"]["consumers"] = [{
            "repository": "repo-two", "manifest": "package.json", "lock": "package-lock.json",
        }]

        self.assertEqual(
            ["repo-one", "repo-two"],
            self._preflight(manifest=manifest).repositories,
        )

    def test_missing_git_author_identity_blocks_before_builds(self):
        with tempfile.TemporaryDirectory() as directory:
            self._checked_out(directory, "repo-one")
            manifest = self._release_of("repo-one")
            findings = self._preflight(
                manifest=manifest, root=directory,
                commands=FakeCommands(),
            ).check_git_identity()

        self.assertEqual(1, len(findings))
        self.assertIn("Git author", findings[0].message)

    def test_absent_nexus_credentials_fail_before_any_build(self):
        findings = self._preflight(
            environment={"BMIR_NEXUS_PASSWORD": ""}).check_nexus_authorization()

        self.assertEqual(1, len(findings))
        self.assertTrue(findings[0].fatal)
        self.assertIn("anonymous", findings[0].message)

    def test_maven_settings_credentials_satisfy_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            ReleaseMavenSettingsCredentialsTest._write_settings(directory)
            preflight = self._preflight(environment={
                "HOME": directory,
                "BMIR_NEXUS_USERNAME": "",
                "BMIR_NEXUS_PASSWORD": "",
            })
            findings = preflight.check_nexus_authorization()

        self.assertEqual([], findings)
        self.assertEqual("settings-user", preflight.environment["BMIR_NEXUS_USERNAME"])
        self.assertEqual("settings-secret", preflight.environment["BMIR_NEXUS_PASSWORD"])

    def test_nexus_credentials_that_do_not_authenticate_fail(self):
        findings = self._preflight(
            http=FakeNexus(failing={NEXUS_AUTHENTICATED_ENDPOINT}, status=401),
        ).check_nexus_authorization()

        self.assertEqual(1, len(findings))
        self.assertIn("does not authenticate", findings[0].message)

    def test_authenticated_writable_nexus_passes(self):
        self.assertEqual([], self._preflight().check_nexus_authorization())

    def test_a_non_writable_nexus_blocks_even_when_repository_reads_work(self):
        findings = self._preflight(http=FakeNexus(
            failing={release_train.NEXUS_WRITABLE_ENDPOINT}, status=503,
        )).check_nexus_authorization()

        self.assertEqual(1, len(findings))
        self.assertIn("not writable", findings[0].message)

    def test_a_healthy_nexus_passes(self):
        self.assertEqual([], self._preflight().check_nexus_authorization())

    def test_repositories_failing_while_status_holds_is_named_as_the_request_budget(self):
        """This is the failure that gets worse the harder a release tries, so it is named."""
        findings = self._preflight(
            http=FakeNexus(failing={release_train.NEXUS_REPOSITORY_PROBE}),
        ).check_nexus_authorization()

        self.assertEqual(1, len(findings))
        self.assertTrue(findings[0].fatal)
        self.assertIn("daily request budget", findings[0].message)
        self.assertIn("Usage Center", findings[0].remedy)

    def test_a_repository_that_cannot_be_read_blocks_even_when_status_also_fails(self):
        findings = self._preflight(http=FakeNexus(failing={
            release_train.NEXUS_REPOSITORY_PROBE,
            release_train.NEXUS_WRITABLE_ENDPOINT,
            release_train.NEXUS_AUTHENTICATED_ENDPOINT,
        })).check_nexus_authorization()

        self.assertEqual(1, len(findings))
        self.assertTrue(findings[0].fatal)
        self.assertIn("cannot serve a repository read", findings[0].message)

    def test_missing_repository_probe_is_not_a_quota_diagnosis(self):
        findings = self._preflight(http=FakeNexus(
            failing={release_train.NEXUS_REPOSITORY_PROBE}, status=404,
        )).check_nexus_authorization()
        self.assertEqual(1, len(findings))
        self.assertIn('HTTP 404', findings[0].message)
        self.assertNotIn('daily request budget', findings[0].message)

    def test_status_endpoints_alone_no_longer_decide_the_check(self):
        """They stayed green through a total outage, so they cannot be the whole answer."""
        source = inspect.getsource(ReleasePreflight.check_nexus_authorization)
        self.assertIn("NEXUS_REPOSITORY_PROBE", source)

    def test_npm_without_a_registry_identity_fails(self):
        commands = FakeCommands({
            ("npm", "whoami"): FakeCompletedProcess(returncode=1, stderr="ENEEDAUTH"),
        })
        findings = self._preflight(commands=commands).check_npm_authorization()

        # A release publishes to the train registry and to the retained one, so both must answer.
        self.assertEqual(
            [f"npm login --registry {NEXUS_NPM_REGISTRY}",
             f"npm login --registry {NEXUS_NPM_RETAINED_REGISTRY}"],
            [finding.remedy for finding in findings])

    def test_npm_needs_an_identity_for_the_retained_registry_too(self):
        def capture(args, **_kwargs):
            if args[-1] == NEXUS_NPM_RETAINED_REGISTRY:
                return 1, "", "ENEEDAUTH"
            return 0, "", ""

        preflight_check = self._preflight(commands=FakeCommands({}))
        with patch.object(preflight_check, "_capture", side_effect=capture):
            [finding] = preflight_check.check_npm_authorization()
        self.assertIn(NEXUS_NPM_RETAINED_REGISTRY, finding.message)

    def test_a_remote_that_refuses_main_is_found_before_the_build(self):
        with tempfile.TemporaryDirectory() as directory:
            self._checked_out(directory, "repo-one")
            manifest = manifest_fixture()
            manifest["releaseRepositories"] = ["repo-one"]
            manifest["sourceRepositories"] = {"repo-one": "a" * 40}
            commands = FakeCommands({
                ("git",): FakeCompletedProcess(
                    returncode=1,
                    stderr="remote: error: GH006: Protected branch update failed"),
            })
            findings = self._preflight(
                commands=commands, manifest=manifest, root=directory).check_push_permission()

        self.assertEqual(1, len(findings))
        self.assertIn("Protected branch", findings[0].message)
        self.assertIn("branch protection", findings[0].remedy)

    def test_push_permission_asks_about_main_and_the_release_tag(self):
        with tempfile.TemporaryDirectory() as directory:
            self._checked_out(directory, "repo-one")
            manifest = manifest_fixture()
            manifest["releaseRepositories"] = ["repo-one"]
            manifest["sourceRepositories"] = {"repo-one": "a" * 40}
            commands = FakeCommands()
            self._preflight(
                commands=commands, manifest=manifest, root=directory).check_push_permission()

        self.assertEqual(1, len(commands.calls))
        pushed = commands.calls[0]
        self.assertIn("--dry-run", pushed)
        self.assertIn("a" * 40 + ":refs/heads/main", pushed)
        self.assertIn("a" * 40 + ":refs/heads/develop", pushed)
        self.assertIn("a" * 40 + ":refs/heads/release/pre-2.9.3", pushed)
        self.assertIn("a" * 40 + ":refs/heads/release/post-2.9.4-SNAPSHOT", pushed)
        self.assertIn("a" * 40 + ":refs/tags/release-2.9.3", pushed)

    def test_the_model_library_is_asked_only_about_the_refs_its_next_development_writes(self):
        """The release advances the library's develop and leaves its main and tags alone."""
        with tempfile.TemporaryDirectory() as directory:
            self._checked_out(directory, "repo-one")
            model_root = self._checked_out(directory, MODEL_LIBRARY)
            manifest = self._release_of("repo-one")
            manifest["sourceRepositories"][MODEL_LIBRARY] = "b" * 40
            commands = FakeCommands()
            preflight_check = self._preflight(
                commands=commands, manifest=manifest, root=directory)
            preflight_check.check_push_permission()
            preflight_check.check_target_version_unused()

        model_calls = [call for call in commands.calls if call[:3] == ["git", "-C", str(model_root)]]
        self.assertEqual([
            ["git", "-C", str(model_root), "push", "--dry-run", "--force", "origin",
             "b" * 40 + ":refs/heads/develop",
             "b" * 40 + ":refs/heads/release/post-2.9.4-SNAPSHOT"],
            ["git", "-C", str(model_root), "ls-remote", "--refs", "origin",
             "refs/heads/release/post-2.9.4-SNAPSHOT"],
        ], model_calls)

    def test_the_model_library_ci_is_not_asked_about(self):
        """The release commits onto the library's develop as it finds it, so its CI is the library's."""
        commands = FakeCommands({
            ("git", "-C"): FakeCompletedProcess(stdout=".github/workflows/test.yml"),
            ("gh", "api"): FakeCompletedProcess(stdout='{"workflow_runs": []}'),
        })
        manifest = self._release_of("repo-one")
        manifest["sourceRepositories"][MODEL_LIBRARY] = "b" * 40

        findings = self._preflight(
            commands=commands, manifest=manifest).check_develop_is_green()

        queries = [call[2] for call in commands.calls if call[:2] == ["gh", "api"]]
        self.assertTrue(any(f"head_sha={'a' * 40}" in query for query in queries))
        self.assertFalse(any(f"head_sha={'b' * 40}" in query for query in queries))
        self.assertFalse(any(MODEL_LIBRARY in finding.message for finding in findings))

    def test_source_contract_requires_the_conformance_pom_at_the_train_source_version(self):
        """Found here, a stale POM costs a minute; found while stamping, it costs the build."""
        for pom, refused in (
            (conformance_pom("2.9.3-SNAPSHOT"), False),
            (conformance_pom("2.9.3-SNAPSHOT", artifact_version="2.9.2-SNAPSHOT"), True),
        ):
            with self.subTest(refused=refused), tempfile.TemporaryDirectory() as directory:
                model_root = self._checked_out(directory, MODEL_LIBRARY)
                manifest = self._release_of("repo-one")
                manifest["sourceRepositories"][MODEL_LIBRARY] = "b" * 40
                commands = FakeCommands({
                    ("git", "-C", str(model_root), "show"): FakeCompletedProcess(stdout=pom),
                })
                findings = self._preflight(
                    manifest=manifest, root=directory, commands=commands,
                ).check_source_contract()

                messages = [finding.message for finding in findings]
                expected = (
                    f"train source {MODEL_LIBRARY}:{CONFORMANCE_POM} does not name "
                    "cedar-artifact-library at train source version 2.9.3-SNAPSHOT exactly once"
                )
                self.assertEqual(refused, expected in messages, messages)
                self.assertFalse(any("cedar-model-validation-library" in m for m in messages))

    def test_an_already_used_release_tag_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            self._checked_out(directory, "repo-one")
            manifest = manifest_fixture()
            manifest["releaseRepositories"] = ["repo-one"]
            commands = FakeCommands({
                ("git", "-C"): FakeCompletedProcess(
                    stdout="abc123\trefs/tags/release-2.9.3"),
            })
            findings = self._preflight(
                commands=commands, manifest=manifest,
                root=directory).check_target_version_unused()

        self.assertEqual(1, len(findings))
        self.assertIn("already carries release-2.9.3", findings[0].message)

    def _cee_rehearsal(self, *, public=True, git_head="c" * 40, pins_current=True,
                       public_bundle=None):
        """A preflight whose registries hold CEE's CI build of develop and the public CEE."""
        import base64 as b64

        ci_version = "2.0.4-dev.20260828.cccccc1"
        committed = "2.0.4-dev.20260827.bbbbbbbb"
        dev = package_tarball(
            DEV_CEE_NAME, ci_version, development=True,
            bundle=provenance_bundle(committed, "x", "2026-08-27 12:23 10212094"),
            changelog=PUBLIC_CHANGELOG)
        published = package_tarball(
            PUBLIC_CEE_NAME, PUBLIC_VERSION, development=False,
            bundle=public_bundle or provenance_bundle(PUBLIC_VERSION, "x", "2026-08-27 15:09"),
            changelog=PUBLIC_CHANGELOG)

        def sri(content):
            return "sha512-" + b64.b64encode(hashlib.sha512(content).digest()).decode()

        revisions = {"cedar-embeddable-editor": "c" * 40,
                     "cedar-model-typescript-library": "m" * 40, "cedar-design-tokens": "t" * 40}
        nexus = release_train.NEXUS_NPM_REGISTRY.rstrip("/") + "/"

        class Registries(FakeNexus):
            def read(self, url, *, missing_ok=False):
                return {"https://example/dev.tgz": dev, "https://example/public.tgz": published}[url]

            def read_json(self, url, *, missing_ok=False):
                if url.startswith("https://registry.npmjs.org/"):
                    if not public:
                        return None
                    return {"dist": {"tarball": "https://example/public.tgz",
                                     "integrity": sri(published)}}, b"{}"
                if url == nexus + "%40org.metadatacenter%2Fcedar-embeddable-editor":
                    return {"versions": {ci_version: {
                        "gitHead": git_head,
                        "dist": {"tarball": "https://example/dev.tgz", "integrity": sri(dev)}}},
                        "time": {ci_version: "2026-08-28T00:00:00Z"}}, b"{}"
                head = ("m" if "model" in url else "t") * 40 if pins_current else "0" * 40
                return {"versions": {"1.0.5-dev.1": {"gitHead": head}}}, b"{}"

        package = {"version": committed,
                   "dependencies": {"cedar-model-typescript-library":
                                    "npm:@org.metadatacenter/cedar-model-typescript-library@1.0.5-dev.1"},
                   "devDependencies": {"@org.metadatacenter/cedar-design-tokens": "1.0.5-dev.1"}}
        manifest = dict(manifest_fixture(), ceeVersion=PUBLIC_VERSION, sourceRepositories=revisions)
        preflight = self._preflight(manifest=manifest, http=Registries())
        with patch.object(ReleasePreflight, "_source_json", return_value=package):
            return preflight.check_cee_promotion_rehearsal()

    def test_cee_rehearsal_proves_the_ci_build_of_develop_before_a_train(self):
        # The bundle reports the committed version, the package the commit-derived one.
        self.assertEqual([], self._cee_rehearsal())

    def test_cee_rehearsal_waits_for_an_unpublished_public_cee(self):
        findings = self._cee_rehearsal(public=False)
        self.assertEqual(["warn"], [finding.severity for finding in findings])
        self.assertIn("not on npmjs yet", findings[0].message)

    def test_cee_rehearsal_needs_ci_to_have_published_develop(self):
        findings = self._cee_rehearsal(git_head="d" * 40)
        self.assertEqual(["fail"], [finding.severity for finding in findings])
        self.assertIn("records CEE develop", findings[0].message)

    def test_cee_rehearsal_blocks_a_refusal_unless_cee_pins_lag_the_train(self):
        changed = provenance_bundle(PUBLIC_VERSION, "x", "2026-08-27 15:09", suffix="different")
        findings = self._cee_rehearsal(public_bundle=changed)
        self.assertEqual(["fail"], [finding.severity for finding in findings])
        self.assertIn("release plan would refuse", findings[0].remedy)
        findings = self._cee_rehearsal(public_bundle=changed, pins_current=False)
        self.assertEqual(["warn"], [finding.severity for finding in findings])
        self.assertIn("behind the train's source", findings[0].message)

    def test_existing_maven_and_npm_release_versions_are_refused(self):
        class OccupiedRegistry(FakeNexus):
            def read_json(self, url, *, missing_ok=False):
                if "/service/rest/v1/search?" in url:
                    return {"items": [{"name": "cedar-parent"}]}, b"{}"
                return {"versions": {"2.9.3": {"name": "cedar-ui"}}}, b"{}"

        with tempfile.TemporaryDirectory() as directory:
            self._checked_out(directory, "repo-one")
            manifest = self._release_of("repo-one")
            manifest["publicationPlan"] = {"npm": {
                "registry": release_train.NEXUS_NPM_REGISTRY,
                "surfaces": [{"repository": "repo-one", "directory": "."}],
            }}
            commands = FakeCommands({
                ("git", "-C"): FakeCompletedProcess(
                    stdout=json.dumps({"name": "cedar-ui"})),
            })
            findings = self._preflight(
                manifest=manifest, root=directory, commands=commands,
                http=OccupiedRegistry(),
            ).check_target_artifacts_unused()

        self.assertEqual(2, len(findings))
        self.assertIn("Maven releases already contains", findings[0].message)
        self.assertIn("cedar-ui@2.9.3", findings[1].message)

    def test_source_contract_requires_the_docker_script_to_declare_every_train_input(self):
        """A variable the train's inputs name but the script lacks would fail in the versions phase."""
        with tempfile.TemporaryDirectory() as directory:
            self._checked_out(directory, "cedar-docker-build")
            manifest = self._release_of("cedar-docker-build")
            manifest["dockerFrontendDefaults"] = {"nextDevelopment": {
                "CEDAR_TEMPLATE_EDITOR_NPM_VERSION": "2.9.3-dev.202608262030.gmain.p4",
                "CEDAR_WORKSPACE_NPM_VERSION": "2.9.3-dev.202608262030.gwork.p4",
            }, "release": {
                # Only the release tree names a registry, so it is checked too.
                "CEDAR_NPM_REGISTRY": NEXUS_NPM_RETAINED_REGISTRY.rstrip("/"),
            }}
            script = (
                "export IMAGE_VERSION=2.9.3-SNAPSHOT\n"
                "export CEDAR_MAVEN_VERSION=2.9.3-SNAPSHOT\n"
                "export CEDAR_TEMPLATE_EDITOR_NPM_VERSION=2.9.2-dev.202608010000.gold.p4\n"
            )
            commands = FakeCommands({
                ("git", "-C", str(Path(directory) / "cedar-docker-build"), "show"):
                    FakeCompletedProcess(stdout=script),
            })
            findings = self._preflight(
                manifest=manifest, root=directory, commands=commands,
            ).check_source_contract()

        messages = [finding.message for finding in findings]
        self.assertTrue(any(
            "does not declare CEDAR_WORKSPACE_NPM_VERSION" in message for message in messages))
        self.assertTrue(any(
            "does not declare CEDAR_NPM_REGISTRY" in message for message in messages))
        self.assertFalse(any("CEDAR_TEMPLATE_EDITOR_NPM_VERSION" in message for message in messages))
        self.assertFalse(any("does not contain" in message for message in messages))

    def _docker_script_messages(self, script):
        with tempfile.TemporaryDirectory() as directory:
            self._checked_out(directory, "cedar-docker-build")
            manifest = self._release_of("cedar-docker-build")
            manifest["dockerFrontendDefaults"] = {
                "nextDevelopment": {"CEDAR_WORKSPACE_NPM_VERSION": "2.9.3-dev.1"}, "release": {}}
            commands = FakeCommands({
                ("git", "-C", str(Path(directory) / "cedar-docker-build"), "show"):
                    FakeCompletedProcess(stdout=script),
            })
            return [finding.message for finding in self._preflight(
                manifest=manifest, root=directory, commands=commands).check_source_contract()]

    def test_a_docker_default_declared_twice_is_refused(self):
        """The release rewrites one declaration, and the shell would take the other."""
        messages = self._docker_script_messages(
            "export IMAGE_VERSION=2.9.3-SNAPSHOT\nexport CEDAR_MAVEN_VERSION=2.9.3-SNAPSHOT\n"
            "export CEDAR_WORKSPACE_NPM_VERSION=2.8.0\nexport CEDAR_WORKSPACE_NPM_VERSION=2.9.0\n")

        self.assertTrue(any("declares CEDAR_WORKSPACE_NPM_VERSION 2 times" in message
                            for message in messages), messages)

    def test_a_longer_version_does_not_stand_for_the_source_version(self):
        messages = self._docker_script_messages(
            "export IMAGE_VERSION=2.9.3-SNAPSHOT.1\nexport CEDAR_MAVEN_VERSION=2.9.3-SNAPSHOT\n"
            "export CEDAR_WORKSPACE_NPM_VERSION=2.8.0\n")

        self.assertEqual(1, sum("does not contain" in message and "IMAGE_VERSION" in message
                                for message in messages), messages)

    def test_missing_preserved_distribution_input_fails_source_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            self._checked_out(directory, "repo-one")
            manifest = self._release_of("repo-one")
            manifest["publicationPlan"] = {"npm": {
                "registry": release_train.NEXUS_NPM_REGISTRY,
                "surfaces": [{
                    "repository": "repo-one", "directory": "dist",
                    "preserveFiles": ["README.md", "package.json", "package-lock.json"],
                }],
            }}
            commands = FakeCommands({
                ("git", "-C", str(Path(directory) / "repo-one"), "ls-tree"):
                    FakeCompletedProcess(stdout="dist/package.json\ndist/package-lock.json\n"),
                ("git", "-C", str(Path(directory) / "repo-one"), "show"):
                    FakeCompletedProcess(stdout=json.dumps({
                        "name": "repo-one", "publishConfig": {
                            "registry": release_train.NEXUS_NPM_REGISTRY,
                        },
                    })),
            })
            findings = self._preflight(
                manifest=manifest, root=directory, commands=commands,
            ).check_source_contract()

        self.assertTrue(any("dist/README.md" in finding.message for finding in findings))

    def test_release_source_contract_rejects_an_unreviewed_install_script(self):
        manifest = self._release_of("cedar-openview")
        manifest["sourceVersion"] = "2.9.3-SNAPSHOT"
        preflight = self._preflight(manifest=manifest)
        package = {"version": "2.9.3-SNAPSHOT", "allowScripts": {}}
        lock = {
            "version": "2.9.3-SNAPSHOT",
            "packages": {
                "": {"version": "2.9.3-SNAPSHOT"},
                "node_modules/native-addon": {
                    "version": "1.2.3", "hasInstallScript": True,
                },
            },
        }

        with patch.object(preflight, "_source_paths", return_value=[
            "cedar-openview-src/package.json",
            "cedar-openview-src/package-lock.json",
        ]), patch.object(
            preflight, "_source_json",
            side_effect=lambda _repository, relative: package
            if relative.endswith("package.json") else lock,
        ):
            findings = preflight.check_source_contract()

        npm_findings = [item for item in findings if item.check == "npm-scripts"]
        self.assertEqual(1, len(npm_findings))
        self.assertIn("native-addon@1.2.3", npm_findings[0].message)

    @staticmethod
    def _release_of(*repositories):
        manifest = manifest_fixture()
        manifest["releaseRepositories"] = list(repositories)
        manifest["sourceRepositories"] = {name: "a" * 40 for name in repositories}
        return manifest

    def test_ci_is_asked_about_the_train_source_rather_than_the_current_develop(self):
        """A release advances develop everywhere, so the latest run answers the wrong question."""
        commands = FakeCommands({
            ("git", "-C"): FakeCompletedProcess(stdout=".github/workflows/ci.yml"),
            ("gh", "api"): FakeCompletedProcess(
                stdout=json.dumps({"workflow_runs": [{
                    "conclusion": "success", "status": "completed", "event": "push", "head_branch": "develop", "head_sha": "a" * 40, "id": 1, "name": "CI",
                }]})),
        })
        self._preflight(
            commands=commands, manifest=self._release_of("repo-one")).check_develop_is_green()

        query = next(call[2] for call in commands.calls if call[:2] == ["gh", "api"])
        self.assertIn(f"head_sha={'a' * 40}", query)

    def test_a_source_commit_with_no_ci_run_blocks(self):
        commands = FakeCommands({
            ("gh", "api"): FakeCompletedProcess(stdout='{"workflow_runs": []}'),
            ("git", "-C"): FakeCompletedProcess(stdout=".github/workflows/ci.yml"),
        })
        findings = self._preflight(
            commands=commands, manifest=self._release_of("repo-one")).check_develop_is_green()

        self.assertEqual(1, len(findings))
        self.assertTrue(findings[0].fatal)
        self.assertIn("no CI run", findings[0].message)

    def test_cedar_development_train_run_cannot_replace_controller_ci(self):
        commands = FakeCommands({
            ("git", "-C"): FakeCompletedProcess(
                stdout=".github/workflows/build-train.yml\n"
                ".github/workflows/release-tooling-ci.yml"),
            ("gh", "api"): FakeCompletedProcess(stdout=json.dumps({
                "workflow_runs": [{
                    "conclusion": None, "status": "in_progress", "event": "push", "head_branch": "develop", "head_sha": "a" * 40, "id": 1,
                    "name": "Immutable development build train",
                    "path": ".github/workflows/build-train.yml",
                }],
            })),
        })
        findings = self._preflight(
            commands=commands,
            manifest=self._release_of("cedar-development"),
        ).check_develop_is_green()

        self.assertEqual(1, len(findings))
        self.assertTrue(findings[0].fatal)
        self.assertIn("no CI run", findings[0].message)

    def test_a_repository_without_a_ci_workflow_is_advisory(self):
        commands = FakeCommands({
            ("gh", "api"): FakeCompletedProcess(stdout='{"workflow_runs": []}'),
        })
        findings = self._preflight(
            commands=commands, manifest=self._release_of("repo-one")).check_develop_is_green()

        self.assertEqual(1, len(findings))
        self.assertFalse(findings[0].fatal)
        self.assertIn("no CI workflow contract", findings[0].message)
        self.assertFalse(any(call[:2] == ("gh", "api") for call in commands.calls))

    def test_a_still_running_workflow_blocks(self):
        commands = FakeCommands({
            ("git", "-C"): FakeCompletedProcess(stdout=".github/workflows/ci.yml"),
            ("gh", "api"): FakeCompletedProcess(stdout=json.dumps({"workflow_runs": [{
                "conclusion": None, "status": "in_progress", "event": "push", "head_branch": "develop", "head_sha": "a" * 40, "id": 7, "name": "CI",
            }]})),
        })
        findings = self._preflight(
            commands=commands, manifest=self._release_of("repo-one")).check_develop_is_green()

        self.assertEqual(1, len(findings))
        self.assertTrue(findings[0].fatal)
        self.assertIn("still in_progress", findings[0].message)

    def test_a_commit_whose_only_run_was_cancelled_blocks_until_it_is_rerun(self):
        """Cancelling is something done to a workflow, so a cancelled run answers nothing."""
        commands = FakeCommands({
            ("git", "-C"): FakeCompletedProcess(stdout=".github/workflows/ci.yml"),
            ("gh", "api"): FakeCompletedProcess(
                stdout=json.dumps({"workflow_runs": [{
                    "conclusion": "cancelled", "status": "completed", "event": "push", "head_branch": "develop", "head_sha": "a" * 40,
                    "id": 33226052977, "name": "CI",
                }]})),
        })
        findings = self._preflight(
            commands=commands, manifest=self._release_of("repo-one")).check_develop_is_green()

        self.assertEqual(1, len(findings))
        self.assertTrue(findings[0].fatal)
        self.assertIn("was cancelled", findings[0].message)
        self.assertIn("rerun", findings[0].remedy)

    def test_a_cancelled_run_gives_way_to_the_newest_run_that_finished(self):
        commands = FakeCommands({
            ("git", "-C"): FakeCompletedProcess(stdout=".github/workflows/ci.yml"),
            ("gh", "api"): FakeCompletedProcess(
                stdout=json.dumps({"workflow_runs": [
                    {"conclusion": "cancelled", "status": "completed", "event": "push", "head_branch": "develop",
                     "head_sha": "a" * 40, "id": 33226052978, "name": "CI"},
                    {"conclusion": "success", "status": "completed", "event": "push", "head_branch": "develop",
                     "head_sha": "a" * 40, "id": 33226052977, "name": "CI"},
                ]})),
        })
        findings = self._preflight(
            commands=commands, manifest=self._release_of("repo-one")).check_develop_is_green()

        self.assertEqual([], findings)

    def test_a_red_develop_blocks_the_release(self):
        manifest = self._release_of("repo-one")
        commands = FakeCommands({
            ("git", "-C"): FakeCompletedProcess(stdout=".github/workflows/ci.yml"),
            ("gh", "api"): FakeCompletedProcess(
                stdout=json.dumps({"workflow_runs": [{
                    "conclusion": "failure", "status": "completed", "event": "push", "head_branch": "develop", "head_sha": "a" * 40,
                    "id": 33211149320, "name": "CI",
                }]})),
        })
        findings = self._preflight(
            commands=commands, manifest=manifest).check_develop_is_green()

        self.assertEqual(1, len(findings))
        self.assertTrue(findings[0].fatal)
        self.assertIn("--accept-red-develop repo-one=33211149320", findings[0].remedy)

    def test_a_red_develop_accepted_by_run_becomes_advisory(self):
        manifest = self._release_of("repo-one")
        commands = FakeCommands({
            ("git", "-C"): FakeCompletedProcess(stdout=".github/workflows/ci.yml"),
            ("gh", "api"): FakeCompletedProcess(
                stdout=json.dumps({"workflow_runs": [{
                    "conclusion": "failure", "status": "completed", "event": "push", "head_branch": "develop", "head_sha": "a" * 40,
                    "id": 33211149320, "name": "CI",
                }]})),
        })
        findings = self._preflight(
            commands=commands, manifest=manifest,
            accepted={"repo-one": "33211149320"}).check_develop_is_green()

        self.assertEqual(1, len(findings))
        self.assertFalse(findings[0].fatal)
        self.assertIn("accepted explicitly", findings[0].message)

    def test_resume_keeps_a_red_develop_acceptance_that_start_recorded(self):
        """The resume gate repeats the CI check through the build stage."""
        commands = FakeCommands({
            ("git", "-C"): FakeCompletedProcess(stdout=".github/workflows/ci.yml"),
            ("gh", "api"): FakeCompletedProcess(
                stdout=json.dumps({"workflow_runs": [{
                    "conclusion": "failure", "status": "completed", "event": "push", "head_branch": "develop", "head_sha": "a" * 40,
                    "id": 33211149320, "name": "CI",
                }]})),
        })

        def resume_gate(manifest):
            def build(payload, **options):
                return self._preflight(
                    commands=commands, manifest=payload,
                    accepted=options.get("accepted_red_develop"),
                    accepted_main_only=options.get("accepted_main_only"))
            others = {name: (lambda *_: []) for name in ReleasePreflight.resume_check_names(manifest)
                      if name != "check_develop_is_green"}
            with patch.object(release_train, "ReleasePreflight", side_effect=build), \
                    patch.multiple(ReleasePreflight, **others):
                release_train._release_resume_gate_or_exit(manifest)

        recorded = self._release_of("repo-one")
        recorded["phase"] = "build-validation-failed"
        self.assertIn("check_develop_is_green", ReleasePreflight.resume_check_names(recorded))
        preflight.record_acceptances(recorded, {"repo-one": "33211149320"}, set())
        resume_gate(recorded)

        unrecorded = self._release_of("repo-one")
        unrecorded["phase"] = "build-validation-failed"
        with self.assertRaises(typer.Exit):
            resume_gate(unrecorded)

    def test_accepting_a_different_run_does_not_clear_the_current_one(self):
        manifest = self._release_of("repo-one")
        commands = FakeCommands({
            ("git", "-C"): FakeCompletedProcess(stdout=".github/workflows/ci.yml"),
            ("gh", "api"): FakeCompletedProcess(
                stdout=json.dumps({"workflow_runs": [{
                    "conclusion": "failure", "status": "completed", "event": "push", "head_branch": "develop", "head_sha": "a" * 40,
                    "id": 33211149320, "name": "CI",
                }]})),
        })
        findings = self._preflight(
            commands=commands, manifest=manifest,
            accepted={"repo-one": "1"}).check_develop_is_green()

        self.assertTrue(findings[0].fatal)

    def test_a_green_develop_passes(self):
        manifest = self._release_of("repo-one")
        commands = FakeCommands({
            ("git", "-C"): FakeCompletedProcess(stdout=".github/workflows/ci.yml"),
            ("gh", "api"): FakeCompletedProcess(
                stdout=json.dumps({"workflow_runs": [{
                    "conclusion": "success", "status": "completed", "event": "push", "head_branch": "develop", "head_sha": "a" * 40,
                    "id": 33211149320, "name": "CI",
                }]})),
        })
        self.assertEqual(
            [], self._preflight(commands=commands, manifest=manifest).check_develop_is_green())

    def test_an_undeclared_generated_swagger_file_is_found_before_the_build(self):
        """An undeclared generated file once failed a release after its build. This finds it first."""
        with tempfile.TemporaryDirectory() as directory:
            self._checked_out(directory, "cedar-undeclared-server", files={
                "cedar-undeclared-server-application/src/main/resources/assets/"
                "swagger-api/swagger.json": '{"version" : "2.9.3-SNAPSHOT"}',
            })
            manifest = manifest_fixture()
            manifest["releaseRepositories"] = ["cedar-undeclared-server"]
            findings = self._preflight(
                manifest=manifest, root=directory).check_generated_version_files()

        self.assertEqual(1, len(findings))
        self.assertIn("swagger.json", findings[0].message)
        self.assertIn("MAVEN_GENERATED_VERSION_FILES", findings[0].remedy)

    def test_a_declared_generated_file_passes(self):
        repository = "cedar-resource-server"
        declared = next(iter(MAVEN_GENERATED_VERSION_FILES[repository]))
        with tempfile.TemporaryDirectory() as directory:
            self._checked_out(directory, repository, files={declared: "{}"})
            manifest = manifest_fixture()
            manifest["releaseRepositories"] = [repository]
            findings = self._preflight(
                manifest=manifest, root=directory).check_generated_version_files()

        self.assertEqual([], findings)

    def test_a_license_without_a_copyright_year_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._checked_out(directory, "repo-one")
            (root / "license.txt").write_text("All rights reserved.\n", encoding="utf-8")
            manifest = manifest_fixture()
            manifest["releaseRepositories"] = ["repo-one"]
            findings = self._preflight(
                manifest=manifest, root=directory).check_license_files()

        self.assertEqual(1, len(findings))
        self.assertTrue(findings[0].fatal)

    def test_a_missing_license_is_advisory_rather_than_fatal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._checked_out(directory, "repo-one")
            (root / "license.txt").unlink()
            manifest = manifest_fixture()
            manifest["releaseRepositories"] = ["repo-one"]
            findings = self._preflight(
                manifest=manifest, root=directory).check_license_files()

        self.assertEqual(1, len(findings))
        self.assertFalse(findings[0].fatal)

    def test_a_dirty_working_tree_blocks_the_release(self):
        with tempfile.TemporaryDirectory() as directory:
            self._checked_out(directory, "repo-one")
            manifest = manifest_fixture()
            manifest["releaseRepositories"] = ["repo-one"]
            commands = FakeCommands({
                ("git", "-C", str(Path(directory) / "repo-one"), "rev-parse"):
                    FakeCompletedProcess(stdout="develop"),
                ("git", "-C", str(Path(directory) / "repo-one"), "status"):
                    FakeCompletedProcess(stdout=" M pom.xml"),
            })
            findings = self._preflight(
                commands=commands, manifest=manifest, root=directory).check_working_trees()

        self.assertEqual(1, len(findings))
        self.assertIn("1 uncommitted change", findings[0].message)

    def test_untracked_files_do_not_block_a_release(self):
        """Build output is ordinary in a development tree, and the release builds from commits."""
        with tempfile.TemporaryDirectory() as directory:
            self._checked_out(directory, "repo-one")
            root = str(Path(directory) / "repo-one")
            commands = FakeCommands({
                ("git", "-C", root, "rev-parse"): FakeCompletedProcess(stdout="develop"),
                ("git", "-C", root, "status"): FakeCompletedProcess(stdout=""),
                ("git", "-C", root, "rev-list"): FakeCompletedProcess(stdout="0"),
            })
            findings = self._preflight(
                commands=commands, manifest=self._release_of("repo-one"),
                root=directory).check_working_trees()

        self.assertEqual([], findings)
        status = next(call for call in commands.calls if "status" in call)
        self.assertIn("--untracked-files=no", status)

    def test_unpushed_develop_commits_block_the_release(self):
        with tempfile.TemporaryDirectory() as directory:
            self._checked_out(directory, "repo-one")
            manifest = manifest_fixture()
            manifest["releaseRepositories"] = ["repo-one"]
            root = str(Path(directory) / "repo-one")
            commands = FakeCommands({
                ("git", "-C", root, "rev-parse"): FakeCompletedProcess(stdout="develop"),
                ("git", "-C", root, "status"): FakeCompletedProcess(stdout=""),
                ("git", "-C", root, "rev-list"): FakeCompletedProcess(stdout="2"),
            })
            findings = self._preflight(
                commands=commands, manifest=manifest, root=directory).check_working_trees()

        self.assertEqual(1, len(findings))
        self.assertIn("2 unpushed commit", findings[0].message)

    def test_the_smoke_gate_is_part_of_the_complete_gate_and_of_every_build_stage(self):
        """A release is refused, not merely warned, when no smoke run covers its source."""
        self.assertIn("check_smoke_gate", ReleasePreflight.CHECKS)
        for phase in ("started", "frontends-prepared", "versions-prepared"):
            manifest = manifest_fixture()
            manifest["phase"] = phase
            preflight = self._preflight(manifest=manifest)
            called = []
            names = [name for name in ReleasePreflight.CHECKS]

            def check(name):
                def run():
                    called.append(name)
                    return []
                return run

            with patch.multiple(preflight, **{name: check(name) for name in names}):
                preflight.run_resume()
            self.assertIn("check_smoke_gate", called, phase)

    def test_the_smoke_gate_is_asked_about_the_train_source(self):
        manifest = self._release_of("repo-one", "repo-two")
        with patch("org.metadatacenter.smoke_gate.findings_for", return_value=[]) as findings:
            result = self._preflight(manifest=manifest).check_smoke_gate()

        self.assertEqual([], result)
        findings.assert_called_once_with(
            PREFLIGHT_ENVIRONMENT["CEDAR_HOME"], manifest["sourceRepositories"])

    def test_a_source_no_smoke_run_covers_blocks_the_release(self):
        manifest = self._release_of("repo-one")
        with patch("org.metadatacenter.smoke_gate.findings_for", return_value=[
            "repo-one: the smoke run at T tested 11111111, this source is aaaaaaaa",
        ]):
            findings = self._preflight(manifest=manifest).check_smoke_gate()

        self.assertEqual(1, len(findings))
        self.assertTrue(findings[0].fatal)
        self.assertEqual("smoke", findings[0].check)
        self.assertIn("tested 11111111", findings[0].message)
        self.assertIn("cedarcli test e2e", findings[0].remedy)

    def test_a_manifest_without_sources_cannot_pass_the_smoke_gate(self):
        manifest = manifest_fixture()
        manifest["sourceRepositories"] = {}
        findings = self._preflight(manifest=manifest).check_smoke_gate()

        self.assertEqual(1, len(findings))
        self.assertTrue(findings[0].fatal)

    def test_check_smoke_gate_accepts_verified_remote_train_smoke(self):
        from org.metadatacenter import smoke_gate
        from org.metadatacenter.util.BuildTrain import BuildTrain
        manifest = self._release_of("repo-one", "repo-two")
        manifest["train"] = "3.0.3-dev.20261209.1158"
        manifest["trainState"] = {
            "sourceManifestSha256": "a" * 64,
            "dockerCompletion": "docker/completed/3.0.3-dev.20261209.1158.json",
        }
        digest = smoke_gate.sources_digest(manifest["sourceRepositories"])
        completion = {
            "version": "3.0.3-dev.20261209.1158",
            "sourceManifestSha256": "a" * 64,
            "freshStackAcceptance": {
                "status": "passed",
                "emptyVolumes": True,
                "compatibilityMounts": False,
            },
            "wholeStackSmoke": {
                "status": "passed",
                "blocking": True,
                "findings": [],
                "sourcesDigest": digest,
                "tiers": {tier: "PASS" for tier in smoke_gate.TIERS},
            },
        }
        expected_url = f"{BuildTrain.STATE_BASE_URL}/docker/completed/3.0.3-dev.20261209.1158.json"

        class StubHttp:
            def read_json(self, url, *, missing_ok=False):
                assert url == expected_url
                return completion, json.dumps(completion).encode()

        with patch("org.metadatacenter.smoke_gate.findings_for", return_value=["no local smoke run recorded"]):
            findings = self._preflight(manifest=manifest, http=StubHttp()).check_smoke_gate()

        self.assertEqual([], findings)

    def test_check_smoke_gate_rejects_nonblocking_or_mismatched_remote_train_smoke(self):
        from org.metadatacenter import smoke_gate
        manifest = self._release_of("repo-one", "repo-two")
        manifest["train"] = "3.0.3-dev.20261209.1158"
        manifest["trainState"] = {
            "sourceManifestSha256": "a" * 64,
            "dockerCompletion": "docker/completed/3.0.3-dev.20261209.1158.json",
        }
        digest = smoke_gate.sources_digest(manifest["sourceRepositories"])
        bad_records = [
            {
                "version": "3.0.3-dev.20261209.1158",
                "sourceManifestSha256": "a" * 64,
                "freshStackAcceptance": {"status": "passed", "emptyVolumes": True, "compatibilityMounts": False},
                "wholeStackSmoke": {
                    "status": "passed", "blocking": False, "findings": [], "sourcesDigest": digest,
                    "tiers": {tier: "PASS" for tier in smoke_gate.TIERS},
                },
            },
            {
                "version": "3.0.3-dev.20261209.1158",
                "sourceManifestSha256": "a" * 64,
                "freshStackAcceptance": {"status": "passed", "emptyVolumes": False, "compatibilityMounts": True},
                "wholeStackSmoke": {
                    "status": "passed", "blocking": True, "findings": [], "sourcesDigest": digest,
                    "tiers": {tier: "PASS" for tier in smoke_gate.TIERS},
                },
            },
            {
                "version": "3.0.3-dev.20261209.1158",
                "sourceManifestSha256": "b" * 64,
                "freshStackAcceptance": {"status": "passed", "emptyVolumes": True, "compatibilityMounts": False},
                "wholeStackSmoke": {
                    "status": "passed", "blocking": True, "findings": [], "sourcesDigest": "0" * 16,
                    "tiers": {tier: "PASS" for tier in smoke_gate.TIERS},
                },
            },
        ]
        for completion in bad_records:
            class StubHttp:
                def __init__(self, payload):
                    self.payload = payload

                def read_json(self, url, *, missing_ok=False):
                    return self.payload, json.dumps(self.payload).encode()

            with patch("org.metadatacenter.smoke_gate.findings_for", return_value=["no local smoke run"]):
                findings = self._preflight(manifest=manifest, http=StubHttp(completion)).check_smoke_gate()
            self.assertTrue(findings and all(f.fatal for f in findings))

    def test_smoke_gate_preflight_accepts_remote_train_completion(self):
        from org.metadatacenter import smoke_gate
        from org.metadatacenter.train_support import preflight as train_preflight
        sources = {"repo-one": "1" * 40, "repo-two": "2" * 40}
        train = "3.0.3-dev.20261209.1158"
        completion = {
            "version": train,
            "freshStackAcceptance": {"status": "passed", "emptyVolumes": True, "compatibilityMounts": False},
            "wholeStackSmoke": {
                "status": "passed",
                "blocking": True,
                "findings": [],
                "sourcesDigest": smoke_gate.sources_digest(sources),
                "tiers": {tier: "PASS" for tier in smoke_gate.TIERS},
            },
        }
        with patch("org.metadatacenter.smoke_gate.findings_for", return_value=["missing local smoke"]), \
             patch("org.metadatacenter.util.BuildTrain.BuildTrain._read", return_value=completion):
            train_preflight._smoke_gate_preflight({"version": train, "repositories": sources})

    def test_start_and_plan_settle_the_same_preconditions(self):
        """A release must not be startable from a state that plan would have refused."""
        for command in (release_train.plan, release_train.start):
            self.assertIn(
                "_release_gate_or_exit", inspect.getsource(command),
                f"{command.__name__} does not run the complete release gate")

    def test_resume_rechecks_conditions_for_its_recorded_stage(self):
        manifest = manifest_fixture()
        manifest["phase"] = "snapshot-publication-failed"
        preflight = self._preflight(manifest=manifest)
        called = []

        def check(name):
            def run():
                called.append(name)
                return []
            return run

        names = {
            "check_toolchain", "check_embedded_test_processes",
            "check_profile", "check_disk_space",
            "check_npm_configuration",
            "check_nexus_authorization", "check_npm_authorization",
            "check_push_permission", "check_target_version_unused",
            "check_target_artifacts_unused", "check_remote_survey",
        }
        with patch.multiple(preflight, **{name: check(name) for name in names}):
            self.assertEqual([], preflight.run_resume())

        self.assertEqual(names, set(called))


class ReleaseMainOnlyFilesTest(unittest.TestCase):
    """Work that exists only on main is not something a release may quietly replace."""

    def _preflight_with_survey(self, replaced, *, accepted_main_only=None):
        preflight = ReleasePreflightTest._preflight(
            ReleasePreflightTest(), accepted_main_only=accepted_main_only)
        with patch.object(release_train.ReleaseRemoteIntegrator, "survey", return_value=replaced):
            return preflight.check_remote_survey()

    def test_main_only_files_stop_the_release(self):
        findings = self._preflight_with_survey(
            {"cedar-template-editor": ["app/one.html", "app/two.js"]})

        self.assertEqual(1, len(findings))
        self.assertTrue(findings[0].fatal, "replacing main-only work must block the release")
        self.assertIn("app/one.html", findings[0].message)
        self.assertIn("--accept-main-only cedar-template-editor", findings[0].remedy)

    def test_naming_the_repository_accepts_the_replacement(self):
        findings = self._preflight_with_survey(
            {"cedar-template-editor": ["app/one.html"]},
            accepted_main_only={"cedar-template-editor"})

        self.assertEqual(1, len(findings))
        self.assertFalse(findings[0].fatal)
        self.assertIn("explicit acceptance", findings[0].message)

    def test_acceptance_is_per_repository(self):
        findings = self._preflight_with_survey(
            {"cedar-template-editor": ["app/one.html"], "cedar-workspace": ["app/two.js"]},
            accepted_main_only={"cedar-template-editor"})

        fatal = [finding for finding in findings if finding.fatal]
        self.assertEqual(1, len(fatal))
        self.assertIn("cedar-workspace", fatal[0].message)

    def test_a_clean_survey_reports_nothing(self):
        self.assertEqual([], self._preflight_with_survey({}))


class ReleaseAcceptanceRecordTest(unittest.TestCase):
    """An acceptance given to start must survive into the resume of the same release."""

    @patch.object(release_train, "_drive_release", side_effect=ReleaseError("stopped after start"))
    @patch.object(release_train, "_activate_toolchain")
    @patch.object(ReleasePreflight, "run", return_value=[])
    @patch.object(ReleasePlanner, "build", return_value=manifest_fixture())
    def test_start_records_its_acceptances_in_the_ledger(self, _build, _preflight, _toolchain, _drive):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"CEDAR_RELEASE_STATE_DIR": directory}, clear=False,
        ):
            result = CliRunner().invoke(release_train.app, [
                "start",
                "--version", "2.9.3",
                "--next-version", "2.9.4-SNAPSHOT",
                "--from-train", TRAIN,
                "--cee-version", PUBLIC_VERSION,
                "--ced-version", "0.1.0", "--cevcd-version", "0.1.0",
                "--accept-red-develop", "cedar-repo-server=33211136456",
                "--accept-main-only", "cedar-template-editor",
                "--accept-main-only", " cedar-workspace ",
            ])
            self.assertEqual(1, result.exit_code, result.output)
            manifest, _path = ReleaseState().read_current_manifest()

        self.assertEqual({
            "redDevelop": {"cedar-repo-server": "33211136456"},
            "mainOnly": ["cedar-template-editor", "cedar-workspace"],
        }, manifest["acceptances"])

    def test_resume_applies_the_recorded_acceptances(self):
        manifest = manifest_fixture()
        preflight.record_acceptances(
            manifest, {"cedar-repo-server": "33211136456"}, {"cedar-template-editor"})

        with patch.object(release_train, "ReleasePreflight") as gate:
            gate.return_value.run_resume.return_value = []
            release_train._release_resume_gate_or_exit(manifest)

        _args, options = gate.call_args
        self.assertEqual({"cedar-repo-server": "33211136456"}, options["accepted_red_develop"])
        self.assertEqual({"cedar-template-editor"}, options["accepted_main_only"])

    def test_a_recorded_main_only_acceptance_lets_the_resumed_survey_pass(self):
        manifest = manifest_fixture()
        preflight.record_acceptances(manifest, {}, {"cedar-template-editor"})
        accepted_red_develop, accepted_main_only = preflight.recorded_acceptances(manifest)
        resumed = ReleasePreflightTest._preflight(
            ReleasePreflightTest(), manifest=manifest, accepted=accepted_red_develop,
            accepted_main_only=accepted_main_only)

        with patch.object(release_train.ReleaseRemoteIntegrator, "survey",
                          return_value={"cedar-template-editor": ["app/one.html"]}):
            findings = resumed.check_remote_survey()

        self.assertEqual(1, len(findings))
        self.assertFalse(findings[0].fatal, "the resume refused what start had accepted")

    def test_a_ledger_written_before_the_record_resumes_with_no_acceptances(self):
        self.assertEqual(({}, set()), preflight.recorded_acceptances(manifest_fixture()))


class ReleaseLicenseStampingTest(unittest.TestCase):
    """A release, rather than the turn of a year, is what keeps the copyright current."""

    LICENSE = (
        "Copyright (c) 2025, The Board of Trustees of Leland Stanford Junior University\n"
        "All rights reserved.\n"
        "\n"
        "Redistribution and use in source and binary forms are permitted provided that\n"
        "the above copyright notice is retained.\n"
    )

    def _repository(self, directory, text=None):
        root = Path(directory) / "repo-one"
        root.mkdir(parents=True, exist_ok=True)
        if text is not None:
            (root / "license.txt").write_text(text, encoding="utf-8")
        return root

    def test_a_stale_year_is_advanced_and_reported_as_changed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._repository(directory, self.LICENSE)
            changed = ReleaseVersionPreparer._stamp_license(root, "2026")
            updated = (root / "license.txt").read_text(encoding="utf-8")

        self.assertEqual({"license.txt"}, changed)
        self.assertTrue(updated.startswith("Copyright (c) 2026, The Board of Trustees"))

    def test_nothing_but_the_year_moves(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._repository(directory, self.LICENSE)
            ReleaseVersionPreparer._stamp_license(root, "2026")
            updated = (root / "license.txt").read_text(encoding="utf-8")

        self.assertEqual(
            self.LICENSE.replace("2025", "2026", 1), updated,
            "the stamp rewrote something other than the copyright year")

    def test_a_year_already_current_is_left_untouched(self):
        """Reporting a change that did not happen would trip the byte-inventory guard."""
        with tempfile.TemporaryDirectory() as directory:
            root = self._repository(directory, self.LICENSE.replace("2025", "2026"))
            before = (root / "license.txt").read_bytes()
            changed = ReleaseVersionPreparer._stamp_license(root, "2026")

            self.assertEqual(set(), changed)
            self.assertEqual(before, (root / "license.txt").read_bytes())

    def test_an_unrecognised_licence_is_left_alone_rather_than_guessed_at(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._repository(directory, "All rights reserved.\n")
            changed = ReleaseVersionPreparer._stamp_license(root, "2026")

        self.assertEqual(set(), changed)

    def test_a_repository_without_a_licence_stamps_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._repository(directory)
            self.assertEqual(set(), ReleaseVersionPreparer._stamp_license(root, "2026"))

    def test_the_licence_is_stamped_alongside_the_version_surfaces(self):
        """Every repository gets the year, whatever kind of version surface it carries."""
        with tempfile.TemporaryDirectory() as directory:
            root = self._repository(directory, self.LICENSE)
            (root / "pom.xml").write_text(
                "<project><version>2.9.3-SNAPSHOT</version></project>\n", encoding="utf-8")
            changed = ReleaseVersionPreparer._stamp_repository(
                "repo-one", root, "2.9.3-SNAPSHOT", "2.9.3", {"repo-one"}, "2026")

        self.assertIn("license.txt", changed)
        self.assertIn("pom.xml", changed)


class ReleaseAcceptanceTest(unittest.TestCase):
    """The release proves itself, rather than leaving an operator to prove it by hand."""

    def test_next_development_proof_uses_captured_configuration_and_exact_version(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "next-workspace"
            ops = workspace / "cedar-development" / "ops"
            (ops / "build").mkdir(parents=True)
            for name in (
                "build_train.py", "build-train.json", "frontend-train.json",
                "docker-train.json",
            ):
                (ops / "build" / name).write_text("{}\n", encoding="utf-8")
            manifest = manifest_fixture()
            manifest["versionPreparation"] = {
                "nextDevelopment": {"workspace": str(workspace)},
            }
            acceptance = ReleaseAcceptance(
                ReleaseState(root=Path(directory) / "state"),
                remote_integrator=object(), publisher=object(), environment={},
            )
            completed = subprocess.CompletedProcess(
                args=[], returncode=0,
                stdout="Local train configuration passed: 48 repositories.\n",
                stderr="",
            )
            with patch.object(release_train.subprocess, "run", return_value=completed) as run:
                detail = acceptance._run_development_validator(manifest)

        command = run.call_args.args[0]
        self.assertIn(str(ops / "build/build-train.json"), command)
        self.assertIn("--expected-source-version", command)
        self.assertIn("2.9.4-SNAPSHOT", command)
        self.assertEqual("true", run.call_args.kwargs["env"]["CI"])
        self.assertEqual("Local train configuration passed: 48 repositories.", detail)

    def _published(self, directory):
        state = ReleaseState(root=Path(directory))
        manifest = manifest_fixture()
        manifest["releaseRepositories"] = ["repo-one", "repo-two"]
        state.start(manifest)
        state.update_current_manifest({
            "phase": "artifacts-published",
            "remoteIntegration": {
                "completedTasks": {
                    repository: {"id": repository, "repository": repository}
                    for repository in manifest["releaseRepositories"]
                },
            },
        })
        return state

    @staticmethod
    def _acceptance(state, *, tagged):
        class FakeRemoteIntegrator:
            def __init__(self):
                self.verified = []

            @staticmethod
            def tasks(manifest):
                return [
                    {"id": repository, "repository": repository}
                    for repository in manifest.get("releaseRepositories", [])
                ]

            def verify_record(self, manifest, record):
                self.verified.append(record["repository"])
                if record["repository"] not in tagged:
                    raise ReleaseError(
                        f"release-{manifest['releaseVersion']} is absent from "
                        f"{record['repository']}")

        class FakePublisher:
            def __init__(self):
                self.guard_calls = []
                self.verified = []

            def ensure_nexus_ready(self, purpose):
                self.guard_calls.append(purpose)

            @staticmethod
            def tasks(_manifest):
                return []

            @staticmethod
            def snapshot_tasks(_manifest):
                return []

            def verify_record(self, _manifest, record, _tasks=None):
                self.verified.append(record["id"])

        return ReleaseAcceptance(
            state,
            remote_integrator=FakeRemoteIntegrator(),
            publisher=FakePublisher(),
            development_validator=lambda manifest: (
                f"validated {manifest['nextDevelopmentVersion']}"
            ),
        )

    def test_a_repository_without_the_release_tag_fails_acceptance(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self._published(directory)
            acceptance = self._acceptance(state, tagged={"repo-one"})

            with self.assertRaisesRegex(ReleaseError, "release-2.9.3 is absent from repo-two"):
                accept_active_release(state, acceptance)

            manifest, _ = state.read_current_manifest()
            self.assertEqual("acceptance-failed", manifest["phase"])
            self.assertIn("repo-two", manifest["failure"])

    def test_a_release_that_holds_everywhere_is_recorded_as_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self._published(directory)
            acceptance = self._acceptance(state, tagged={"repo-one", "repo-two"})

            manifest = accept_active_release(state, acceptance)

        self.assertEqual("accepted", manifest["phase"])
        details = [check["detail"] for check in manifest["acceptance"]["checks"]]
        self.assertTrue(any(
            "release-2.9.3 present at the recorded commit" in detail
            for detail in details))
        self.assertTrue(any(
            "2.9.4-SNAPSHOT can seed the next train" in detail
            for detail in details))
        self.assertIsNotNone(manifest["acceptance"]["acceptedAt"])
        self.assertEqual(["repo-one", "repo-two"], acceptance.remote_integrator.verified)
        self.assertEqual(["release acceptance"], acceptance.publisher.guard_calls)

    def test_acceptance_is_reached_from_a_published_release(self):
        """Publication is no longer the end of the route."""
        with tempfile.TemporaryDirectory() as directory:
            state = self._published(directory)
            acceptance = self._acceptance(state, tagged={"repo-one", "repo-two"})

            manifest = advance_active_release(state, acceptance=acceptance)

        self.assertEqual("accepted", manifest["phase"])

    def test_an_accepted_release_is_terminal(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self._published(directory)
            state.update_current_manifest({"phase": "accepted"})

            manifest = advance_active_release(state, acceptance=None)

        self.assertEqual("accepted", manifest["phase"])


class TransientRetryTest(unittest.TestCase):
    """A network blip must not end a release; a guard must still end it at once."""

    def _state(self, directory):
        state = ReleaseState(root=Path(directory))
        state.start(manifest_fixture())
        return state

    def test_a_transport_fault_is_retried_with_backoff(self):
        slept = []
        outcomes = [
            RetryableReleaseError("connection reset"),
            RetryableReleaseError("connection reset"),
            {"phase": "accepted"},
        ]

        def advance(_state, **_dependencies):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(lifecycle, "advance_active_release", advance):
            manifest = release_train._drive_release(
                self._state(directory), sleeper=slept.append)

        self.assertEqual("accepted", manifest["phase"])
        self.assertEqual([30, 60], slept)

    def test_a_guard_failure_stops_immediately(self):
        slept = []

        def advance(_state, **_dependencies):
            raise ReleaseError("integration commit changed the prepared tree")

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(lifecycle, "advance_active_release", advance):
            with self.assertRaisesRegex(ReleaseError, "changed the prepared tree"):
                release_train._drive_release(
                    self._state(directory), sleeper=slept.append)

        self.assertEqual([], slept, "a guard failure must not be retried")

    def test_retries_are_bounded(self):
        slept = []

        def advance(_state, **_dependencies):
            raise RetryableReleaseError("connection reset")

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(lifecycle, "advance_active_release", advance):
            with self.assertRaises(RetryableReleaseError):
                release_train._drive_release(
                    self._state(directory), sleeper=slept.append)

        self.assertEqual(release_train.TRANSIENT_RETRY_ATTEMPTS - 1, len(slept))

    def test_subprocess_transport_classification_is_narrow(self):
        self.assertTrue(release_train._command_failure_is_retryable(
            ["mvn", "deploy"], "server returned HTTP 503"))
        self.assertTrue(release_train._command_failure_is_retryable(
            ["git", "push"], "RPC failed; curl 92 HTTP/2 stream was not closed"))
        self.assertFalse(release_train._command_failure_is_retryable(
            ["mvn", "deploy"], "server returned HTTP 500"))
        self.assertFalse(release_train._command_failure_is_retryable(
            ["git", "push"], "protected branch update failed"))

    def test_a_status_is_read_from_an_http_answer_and_from_no_other_number(self):
        nexus = 'https://nexus.bmir.stanford.edu/repository/releases/x.pom'
        retryable = (
            ('git', "fatal: unable to access 'https://github.com/metadatacenter/x/': "
                    'The requested URL returned error: 502'),
            ('git', 'error: RPC failed; HTTP 500 curl 22 The requested URL returned error: 500'),
            ('mvn', f'Could not transfer artifact from/to nexus ({nexus}): status code: 503, '
                    'reason phrase: Service Unavailable (503)'),
            ('mvn', f'Failed to deploy artifacts: Return code is: 502, ReasonPhrase: Bad Gateway. {nexus}'),
            ('mvn', f'Server returned HTTP response code: 504 for URL: {nexus}'),
            ('npm', f'npm error 502 Bad Gateway - PUT {nexus}'),
            ('npm', 'npm error code E503'),
            # A number beside a URL is not an answer from it.
            ('mvn', f'Could not transfer {nexus}: connection timed out after 500 ms'),
        )
        for tool, detail in retryable:
            with self.subTest(detail=detail):
                self.assertTrue(release_train._command_failure_is_retryable([tool, 'x'], detail))
        for tool, detail in (
                ('git', 'https://github.com/metadatacenter/x protected branch; 512 bytes received'),
                ('git', 'https://github.com/metadatacenter/x/pull/503 is not mergeable'),
                ('mvn', f'Return code is: 500, ReasonPhrase: Internal Server Error. {nexus}'),
                ('mvn', f'status code: 429, reason phrase: Too Many Requests; connection reset {nexus}'),
                ('npm', f'npm error code E500 {nexus}')):
            with self.subTest(detail=detail):
                self.assertFalse(release_train._command_failure_is_retryable([tool, 'x'], detail))

    def test_a_response_cut_short_is_a_transport_fault(self):
        import http.client
        from org.metadatacenter.release_support.errors import NexusRetryableError
        for fault in (http.client.IncompleteRead(b'half'), http.client.BadStatusLine('')):
            for url, expected in (('https://nexus.bmir.stanford.edu/x', NexusRetryableError),
                                  ('https://registry.npmjs.org/x', RetryableReleaseError)):
                def refuse(_request, timeout, fault=fault):
                    raise fault
                with self.subTest(fault=fault, url=url), self.assertRaises(RetryableReleaseError) as raised:
                    release_train.HttpClient(opener=refuse, environment={}).read(url)
                self.assertIs(expected, type(raised.exception))

    def test_a_github_ref_rules_fault_during_a_push_is_transient(self):
        detail = ("remote: fatal error in commit_refs_rules\n"
                  "error: failed to push some refs to 'https://github.com/metadatacenter/x'")
        self.assertTrue(release_train._command_failure_is_retryable(["git", "push"], detail))
        self.assertFalse(release_train._command_failure_is_retryable(["npm", "publish"], detail))

    def test_parallel_failures_stay_retryable_only_when_every_one_is(self):
        from org.metadatacenter.release_support.errors import NexusRetryableError, combined_failure
        transient = RetryableReleaseError("connection reset")
        nexus = NexusRetryableError("nexus 503")
        guard = ReleaseError("remote main already differs")
        self.assertIs(type(combined_failure("m", [transient, nexus])), RetryableReleaseError)
        self.assertIs(type(combined_failure("m", [nexus, nexus])), NexusRetryableError)
        self.assertIs(type(combined_failure("m", [transient, guard])), ReleaseError)
        self.assertIs(type(combined_failure("m", [])), ReleaseError)

    def test_remote_phase_with_several_transient_push_failures_is_retryable(self):
        manifest = {"phase": "snapshots-published", "remoteConcurrency": {"jobs": 2}}

        class State:
            def read_current_manifest(self):
                return copy.deepcopy(manifest), None

            def update_current_manifest(self, changes):
                manifest.update(copy.deepcopy(changes))
                return copy.deepcopy(manifest), None

        class Integrator:
            def tasks(self, _manifest):
                return [{"id": name, "repository": name} for name in ("a", "b")]

            def verify_record(self, _manifest, _record):
                pass

            def integrate(self, _manifest, task):
                raise RetryableReleaseError(f"{task['id']}: fatal error in commit_refs_rules")

        with self.assertRaises(RetryableReleaseError) as raised:
            integrate_active_release(State(), Integrator())
        self.assertIn("a: ", str(raised.exception))
        self.assertIn("b: ", str(raised.exception))
        self.assertEqual("remote-integration-failed", manifest["phase"])


class ReleaseProgressTotalsTest(unittest.TestCase):
    def test_the_model_library_counts_one_local_ref_and_one_remote(self):
        manifest = manifest_fixture()
        manifest.update({
            "phase": "started",
            "releaseRepositories": ["repo-one"],
            "sourceRepositories": {"repo-one": "a" * 40, MODEL_LIBRARY: "b" * 40},
            "mavenPhases": [],
        })

        totals = {row["phase"]: row["total"] for row in release_train._release_progress(manifest)}

        # repo-one takes a release and a next-development ref; the library the second alone.
        self.assertEqual(3, totals["local-refs"])
        self.assertEqual(2, totals["remotes"])


class ReleaseStageOrderTest(unittest.TestCase):
    """The stage list is the release's control flow, so its shape is worth asserting."""

    def test_each_stage_hands_its_done_phase_to_the_next(self):
        """A gap here would strand a release at the phase the previous stage recorded."""
        for earlier, later in zip(release_train.RELEASE_STAGES,
                                  release_train.RELEASE_STAGES[1:]):
            self.assertIn(
                earlier.done_phase, later.entry_phases,
                f"{later.name} cannot continue a release that {earlier.name} finished")

    def test_no_phase_belongs_to_two_stages(self):
        seen = {}
        for stage in release_train.RELEASE_STAGES:
            for phase in stage.entry_phases:
                self.assertNotIn(
                    phase, seen, f"{phase} starts both {seen.get(phase)} and {stage.name}")
                seen[phase] = stage.name

    def test_every_phase_a_stage_records_can_be_resumed_from(self):
        """A phase no stage accepts is a release that resume cannot move."""
        recorded = set()
        for module in (lifecycle, development, state_module):
            recorded.update(re.findall(
                r"""["']phase["']\]?\s*(?::|=(?!=))\s*["']([a-z-]+)["']""", inspect.getsource(module)))
        # A scan that stopped finding the phases would pass whatever the stages accept.
        self.assertLessEqual(
            {stage.done_phase for stage in self._stages()} | {"started", "abandoned"}, recorded)
        accepted = set(release_train.REWIND_TO_FRONTENDS) | set(release_train.RELEASE_FINAL_PHASES)
        for stage in self._stages():
            accepted |= stage.entry_phases
        self.assertEqual(
            set(), recorded - accepted,
            "these phases can be recorded but no stage or rewind accepts them")

    @staticmethod
    def _stages():
        return lifecycle.release_stages({"developmentVerificationPolicy": 1})

    def test_every_stage_runs_from_each_phase_it_is_listed_for(self):
        """A stage list that names a phase the stage itself refuses strands the release there."""
        class Reached(Exception):
            """The stage got past its phase check and touched its first collaborator."""

        class Collaborator:
            def __getattr__(self, name):
                raise Reached(name)

        class Dependencies(dict):
            def get(self, key, default=None):
                return self[key]

            def __missing__(self, key):
                return Collaborator()

        for policy in (None, 1):
            manifest = {**manifest_fixture(), "developmentVerificationPolicy": policy,
                        "developmentVerification": {"completedAt": "2026-08-26T00:00:00+00:00"}}
            for stage in lifecycle.release_stages(manifest):
                for phase in sorted(stage.entry_phases):
                    with self.subTest(stage=stage.name, phase=phase, policy=policy), \
                            tempfile.TemporaryDirectory() as directory:
                        state = ReleaseState(root=Path(directory))
                        state.start(manifest)
                        state.update_current_manifest({"phase": phase})
                        with self.assertRaises(Reached):
                            stage(state, Dependencies())


class ReleaseResumptionTest(unittest.TestCase):
    def _state(self, directory, phase):
        state = ReleaseState(root=Path(directory))
        state.start(manifest_fixture())
        state.update_current_manifest({"phase": phase})
        return state

    def _run(self, phase):
        """Advance from one phase with every stage stubbed, reporting which ones ran."""
        ran = []

        def stub(stage):
            def run(state, _deps):
                ran.append(stage.name)
                manifest, _ = state.update_current_manifest({"phase": stage.done_phase})
                return manifest
            return dataclasses.replace(stage, run=run)

        stages = tuple(stub(stage) for stage in release_train.RELEASE_STAGES)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(lifecycle, "RELEASE_STAGES", stages), \
                patch.object(lifecycle, "RELEASE_TERMINAL_PHASE", stages[-1].done_phase):
            manifest = advance_active_release(self._state(directory, phase))
        return ran, manifest

    def test_a_failed_stage_reruns_only_itself_and_what_follows(self):
        ran, manifest = self._run("remote-integration-failed")

        self.assertEqual(["remotes", "artifacts", "acceptance"], ran)
        self.assertEqual("accepted", manifest["phase"])

    def test_a_finished_stage_hands_over_to_the_next(self):
        ran, _ = self._run("builds-validated")

        self.assertEqual(
            ["local-refs", "snapshots", "remotes", "artifacts", "acceptance"], ran)

    def test_a_fresh_release_runs_every_stage(self):
        ran, _ = self._run("started")

        self.assertEqual([stage.name for stage in release_train.RELEASE_STAGES], ran)

    def test_an_accepted_release_runs_nothing(self):
        ran, manifest = self._run("accepted")

        self.assertEqual([], ran)
        self.assertEqual("accepted", manifest["phase"])

    def test_a_release_stopped_while_stamping_versions_can_still_resume(self):
        """Nothing accepted this phase before, so such a release could not be moved at all."""
        ran, manifest = self._run("preparing-versions")

        self.assertEqual([stage.name for stage in release_train.RELEASE_STAGES], ran)
        self.assertEqual("accepted", manifest["phase"])

    def test_an_unrecognised_phase_says_so_rather_than_running_the_wrong_stage(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self._state(directory, "not-a-phase")
            with self.assertRaisesRegex(ReleaseError, "no stage that can continue it"):
                advance_active_release(state)


class ReleaseSnapshotOrderingTest(unittest.TestCase):
    """Snapshots must reach Nexus before any develop push tells CI to look for them."""

    @staticmethod
    def _snapshot_record(directory, task):
        log = Path(directory) / "snapshot-publication.log"
        log.write_text("snapshot deployed\n", encoding="utf-8")
        return {
            **task,
            "log": str(log),
            "logSha256": release_train._file_sha256(log),
        }

    def test_snapshots_are_deployed_before_the_remotes_are_integrated(self):
        names = [stage.name for stage in release_train.RELEASE_STAGES]

        self.assertLess(
            names.index("snapshots"), names.index("remotes"),
            "a develop push whose snapshots are not yet published sends CI looking for them")

    def test_new_snapshot_policy_reuses_only_next_development_build_cache(self):
        state, _, _, manifest = ReleaseArtifactPublicationTest.make_release()
        manifest["reuseValidatedMavenCache"] = True
        publisher = ReleaseArtifactPublisher(state, executor=lambda *_args: {})
        tasks = publisher.snapshot_tasks(manifest)
        for task in tasks:
            if task['kind'] == 'maven-snapshot-deploy':
                repo = next(arg for arg in task['command'] if arg.startswith('-Dmaven.repo.local='))
                self.assertIn('/build-cache/nextDevelopment/m2/repository', repo)
                self.assertIn('deploy', task['command'])
                self.assertNotIn('clean', task['command'])

    def test_the_snapshot_plan_does_not_need_the_remotes_to_have_been_integrated(self):
        """This is what lets the stage run first: it binds to the verified local ref."""
        state, _integrator, _remotes, manifest = (
            ReleaseArtifactPublicationTest.make_release()
        )
        without_integration = copy.deepcopy(manifest)
        without_integration.pop("remoteIntegration")
        publisher = ReleaseArtifactPublisher(state, executor=lambda *_args: {})

        snapshots = publisher.snapshot_tasks(without_integration)

        self.assertTrue(snapshots)
        with self.assertRaisesRegex(ReleaseError, "no verified remote integration"):
            publisher.tasks(without_integration)

    def test_a_snapshot_task_carries_the_prepared_tree_the_integration_will_push(self):
        state, _integrator, _remotes, manifest = (
            ReleaseArtifactPublicationTest.make_release()
        )
        publisher = ReleaseArtifactPublisher(state, executor=lambda *_args: {})
        deploy = next(task for task in publisher.snapshot_tasks(manifest)
                      if task["kind"] == "maven-snapshot-deploy")
        integration = manifest["remoteIntegration"]["completedTasks"][deploy["repository"]]

        self.assertEqual(integration["develop"]["tree"], deploy["expectedTree"])

    def test_snapshot_evidence_accepts_the_recorded_develop_integration_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            state, _integrator, _remotes, manifest = (
                ReleaseArtifactPublicationTest.make_release()
            )
            publisher = ReleaseArtifactPublisher(state)
            tasks = publisher.snapshot_tasks(manifest)
            deploy = next(task for task in tasks
                          if task["kind"] == "maven-snapshot-deploy")
            integration = manifest["remoteIntegration"]["completedTasks"][deploy["repository"]]
            root = Path(deploy["workspace"]) / deploy["repository"]

            self.assertEqual(
                integration["develop"]["commit"],
                ReleaseLocalRefsTest._git(root, "rev-parse", "HEAD"),
            )
            self.assertNotEqual(deploy["expectedCommit"], integration["develop"]["commit"])

            publisher.verify_record(
                manifest, self._snapshot_record(directory, deploy), tasks,
            )

    def test_snapshot_evidence_rejects_an_unrecorded_same_tree_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            state, _integrator, _remotes, manifest = (
                ReleaseArtifactPublicationTest.make_release()
            )
            publisher = ReleaseArtifactPublisher(state)
            tasks = publisher.snapshot_tasks(manifest)
            deploy = next(task for task in tasks
                          if task["kind"] == "maven-snapshot-deploy")
            integration = manifest["remoteIntegration"]["completedTasks"][deploy["repository"]]
            root = Path(deploy["workspace"]) / deploy["repository"]
            unrecorded = subprocess.run([
                "git", "-c", "user.name=Release Test",
                "-c", "user.email=release-test@metadatacenter.org",
                "-C", str(root), "commit-tree", deploy["expectedTree"],
                "-p", integration["develop"]["commit"], "-m", "Unrecorded commit",
            ], check=True, text=True, capture_output=True).stdout.strip()
            subprocess.run([
                "git", "-C", str(root), "switch", "--quiet", "--detach", unrecorded,
            ], check=True)

            with self.assertRaisesRegex(ReleaseError, "publication workspace changed"):
                publisher.verify_record(
                    manifest, self._snapshot_record(directory, deploy), tasks,
                )

    def test_integration_refuses_to_run_before_the_snapshots_are_published(self):
        with tempfile.TemporaryDirectory() as directory:
            state = ReleaseState(root=Path(directory))
            state.start(manifest_fixture())
            state.update_current_manifest({"phase": "local-refs-created"})

            with self.assertRaisesRegex(ReleaseError, "cannot integrate remotes"):
                integrate_active_release(state, None)

    def test_a_failed_snapshot_deploy_is_resumable_without_touching_a_remote(self):
        with tempfile.TemporaryDirectory() as directory:
            state = ReleaseState(root=Path(directory))
            state.start(manifest_fixture())
            state.update_current_manifest({"phase": "snapshot-publication-failed"})
            names = [stage.name for stage in release_train.RELEASE_STAGES]
            phase = "snapshot-publication-failed"
            stage = next(s for s in release_train.RELEASE_STAGES if phase in s.entry_phases)

            self.assertEqual("snapshots", stage.name)
            self.assertLess(names.index(stage.name), names.index("remotes"))


class ReleaseCompletionTest(unittest.TestCase):
    """A finished release must stop being the active one, or it blocks the next."""

    def _finished(self, directory, phase):
        state = ReleaseState(root=Path(directory))
        state.start(manifest_fixture())
        state.update_current_manifest({"phase": phase})
        return state

    def test_acceptance_releases_the_active_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self._finished(directory, "artifacts-published")
            acceptance = ReleaseAcceptanceTest._acceptance(state, tagged=set())
            accept_active_release(state, acceptance)

            self.assertTrue(state.read_current().get("concludedAt"),
                            "a finished release must be marked concluded")
            self.assertTrue(state.manifest_path("2.9.3").exists(),
                            "the record must survive concluding")

    def test_a_second_release_can_start_once_the_first_concluded(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self._finished(directory, "artifacts-published")
            acceptance = ReleaseAcceptanceTest._acceptance(state, tagged=set())
            accept_active_release(state, acceptance)

            later = manifest_fixture()
            later["releaseVersion"] = "2.9.4"
            state.start(later)

            self.assertEqual("2.9.4", state.read_current()["releaseVersion"])

    def test_resume_repairs_an_accepted_manifest_whose_pointer_was_not_concluded(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self._finished(directory, "accepted")

            advance_active_release(state)

            self.assertEqual("accepted", state.read_current()["conclusion"])
            self.assertTrue(state.read_current()["concludedAt"])

    def test_acceptance_repairs_an_accepted_manifest_whose_pointer_was_not_concluded(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self._finished(directory, "accepted")

            accept_active_release(state)

            self.assertEqual("accepted", state.read_current()["conclusion"])
            self.assertTrue(state.read_current()["concludedAt"])

    def test_replacing_an_abandoned_release_prunes_its_previous_ledger(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self._finished(directory, "local-ref-creation-failed")
            original_path = state.read_current_manifest()[1]
            state.update_current_manifest({
                "failure": "generated file changed",
                "localRefs": {"pushed": False, "completedTasks": {}},
            })

            abandoned, retained_path = abandon_active_release(
                "2.9.3", "superseded by a corrected train", state,
            )

            self.assertEqual(original_path, retained_path)
            self.assertTrue(retained_path.is_file())
            self.assertEqual("abandoned", abandoned["phase"])
            self.assertEqual(
                "local-ref-creation-failed",
                abandoned["abandonment"]["previousPhase"],
            )
            self.assertEqual("abandoned", state.read_current()["conclusion"])

            with self.assertRaisesRegex(ReleaseError, "was abandoned and cannot be resumed"):
                advance_active_release(state)

            replacement_path = state.start(manifest_fixture())
            self.assertNotEqual(retained_path, replacement_path)
            self.assertFalse(retained_path.exists())
            self.assertTrue(replacement_path.is_file())

    def test_abandon_refuses_once_snapshot_publication_may_have_started(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self._finished(directory, "snapshot-publication-failed")
            state.update_current_manifest({
                "snapshotPublication": {
                    "startedAt": "2026-09-01T00:00:00+00:00",
                    "completedTasks": {},
                },
            })

            with self.assertRaisesRegex(ReleaseError, "may already have changed external state"):
                abandon_active_release("2.9.3", "use another train", state)

            self.assertFalse(state.read_current().get("concludedAt"))

    def test_abandon_requires_the_exact_active_version(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self._finished(directory, "local-ref-creation-failed")

            with self.assertRaisesRegex(ReleaseError, "active release is 2.9.3"):
                abandon_active_release("2.9.4", "wrong release", state)

    def test_abandoned_status_names_the_reason_without_calling_it_complete(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self._finished(directory, "local-ref-creation-failed")
            _manifest, path = abandon_active_release(
                "2.9.3", "superseded by a corrected train", state,
            )
            manifest, _ = state.read_current_manifest()

            with release_train.console.capture() as capture:
                release_train._render_release_status(manifest, path)

            output = capture.get()
            self.assertIn("ABANDONED", output)
            self.assertIn("superseded by a corrected train", output)
            self.assertNotIn("COMPLETE", output)

    def test_preflight_reports_an_unfinished_release_rather_than_letting_start_refuse(self):
        with tempfile.TemporaryDirectory() as directory:
            state = self._finished(directory, "integrating-remotes")
            preflight = ReleasePreflight(
                {"releaseVersion": "2.9.4", "releaseRepositories": []},
                state=state, environment=dict(PREFLIGHT_ENVIRONMENT),
            )
            findings = preflight.check_no_release_in_progress()

        self.assertEqual(1, len(findings))
        self.assertTrue(findings[0].fatal)
        self.assertIn("2.9.3", findings[0].message)

    def test_preflight_passes_when_no_release_holds_the_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            preflight = ReleasePreflight(
                {"releaseVersion": "2.9.4", "releaseRepositories": []},
                state=ReleaseState(root=Path(directory)),
                environment=dict(PREFLIGHT_ENVIRONMENT),
            )
            self.assertEqual([], preflight.check_no_release_in_progress())


class ToolchainResolverTest(unittest.TestCase):
    """The CLI follows the runbook's two export lines itself before it asks the toolchain check."""

    JAVA_HOME_21 = "/Library/Java/JavaVirtualMachines/jdk-21.jdk/Contents/Home"
    NODE_DIR = "/opt/homebrew/opt/node@24/bin"

    def _commands(self, java="23.0.1", node="v22.22.0", java_home_code=0):
        return FakeCommands({
            ("java", "-version"): FakeCompletedProcess(
                stderr=f'java version "{java}" 2025-01-21 LTS'),
            ("/usr/libexec/java_home", "-v", "21"): FakeCompletedProcess(
                returncode=java_home_code, stdout=self.JAVA_HOME_21 if not java_home_code else ""),
            (f"{self.JAVA_HOME_21}/bin/java", "-version"): FakeCompletedProcess(
                stderr='java version "21.0.14" 2025-01-21 LTS'),
            ("node", "--version"): FakeCompletedProcess(stdout=node),
            (f"{self.NODE_DIR}/node", "--version"): FakeCompletedProcess(stdout="v24.24.0"),
        })

    def test_macos_substitutes_java_21_and_node_24_when_the_shell_offers_others(self):
        environment = {"PATH": "/usr/bin"}
        resolver = release_train.ToolchainResolver(
            environment, command_runner=self._commands(), system="Darwin",
            exists=lambda _path: True)

        notes = resolver.resolve()

        self.assertEqual(2, len(notes))
        self.assertIn("Java 21 from " + self.JAVA_HOME_21, notes[0])
        self.assertIn("the shell offered Java 23", notes[0])
        self.assertIn("Node v24.24.0 from " + self.NODE_DIR, notes[1])
        self.assertIn("the shell offered Node v22.22.0", notes[1])
        self.assertEqual(self.JAVA_HOME_21, environment["JAVA_HOME"])
        entries = environment["PATH"].split(os.pathsep)
        self.assertLess(entries.index(self.NODE_DIR), entries.index("/usr/bin"))
        self.assertLess(entries.index(f"{self.JAVA_HOME_21}/bin"), entries.index("/usr/bin"))

    def test_a_matching_toolchain_is_left_alone(self):
        environment = {"PATH": "/usr/bin"}
        resolver = release_train.ToolchainResolver(
            environment, command_runner=self._commands(java="21.0.14", node="v24.24.0"),
            system="Darwin", exists=lambda _path: True)

        self.assertEqual([], resolver.resolve())
        self.assertEqual({"PATH": "/usr/bin"}, environment)

    def test_missing_candidates_leave_the_environment_for_the_check_to_refuse(self):
        environment = {"PATH": "/usr/bin"}
        resolver = release_train.ToolchainResolver(
            environment, command_runner=self._commands(java_home_code=1), system="Darwin",
            exists=lambda _path: False)

        self.assertEqual([], resolver.resolve())
        self.assertEqual({"PATH": "/usr/bin"}, environment)

    def test_a_java_home_of_another_major_is_not_trusted(self):
        commands = self._commands()
        commands.answers[(f"{self.JAVA_HOME_21}/bin/java", "-version")] = FakeCompletedProcess(
            stderr='java version "17.0.12" 2024-07-16 LTS')
        environment = {"PATH": "/usr/bin"}
        resolver = release_train.ToolchainResolver(
            environment, command_runner=commands, system="Darwin", exists=lambda _path: True)

        notes = resolver.resolve()

        self.assertNotIn("JAVA_HOME", environment)
        self.assertEqual(1, len(notes))
        self.assertIn("Node v24.24.0", notes[0])

    def test_linux_searches_the_jvm_directory(self):
        home = "/usr/lib/jvm/java-21-openjdk-amd64"
        commands = FakeCommands({
            ("java", "-version"): FakeCompletedProcess(stderr='openjdk version "17.0.12"'),
            (f"{home}/bin/java", "-version"): FakeCompletedProcess(
                stderr='openjdk version "21.0.13" 2024-10-15'),
            ("node", "--version"): FakeCompletedProcess(stdout="v24.24.0"),
        })
        environment = {"PATH": "/usr/bin"}
        resolver = release_train.ToolchainResolver(
            environment, command_runner=commands, system="Linux",
            exists=lambda _path: True, jvms=lambda: [home])

        notes = resolver.resolve()

        self.assertEqual(home, environment["JAVA_HOME"])
        self.assertEqual(1, len(notes))
        self.assertTrue(environment["PATH"].startswith(f"{home}/bin{os.pathsep}"))

    def test_the_node_remedy_suits_the_host_giving_it(self):
        with patch("platform.system", return_value="Darwin"):
            self.assertIn("/opt/homebrew/opt/node@24/bin", release_train.node_24_remediation())
        with patch("platform.system", return_value="Linux"):
            linux = release_train.node_24_remediation()
        self.assertNotIn("/opt/homebrew", linux)
        self.assertIn("nvm use 24.24.0", linux)

    def test_the_toolchain_check_names_the_node_remedy(self):
        commands = FakeCommands({
            ("java", "-version"): FakeCompletedProcess(
                stderr='openjdk version "21.0.13" 2024-10-15'),
            ("node", "--version"): FakeCompletedProcess(stdout="v22.22.0"),
        })
        preflight = ReleasePreflight(
            manifest_fixture(),
            state=ReleaseState(root=Path(tempfile.gettempdir()) / "preflight-state"),
            command_runner=commands, http=FakeNexus(), environment=dict(PREFLIGHT_ENVIRONMENT),
            ci_sleeper=lambda _delay: None, ci_delays=(),
        )
        with patch("platform.system", return_value="Darwin"):
            findings = preflight.check_toolchain()
        self.assertEqual(1, len(findings))
        self.assertIn("node@24", findings[0].remedy)

    def test_plan_activates_the_toolchain_before_it_plans(self):
        runner = CliRunner()
        with (
            patch.object(release_train.ToolchainResolver, "resolve",
                         return_value=["Java 21 from /jdk21; the shell offered Java 23"]),
            patch.object(release_train, "_build_or_exit",
                         side_effect=typer.Exit(1)) as build,
        ):
            result = runner.invoke(release_train.app, [
                "plan", "--version", "2.9.9", "--next-version", "2.9.10-SNAPSHOT",
                "--from-train", "2.9.9-dev.20260905.1200", "--cee-version", "2.0.6",
                "--ced-version", "0.1.0", "--cevcd-version", "0.1.0",
            ])
        self.assertEqual(1, result.exit_code, result.output)
        self.assertIn("Toolchain:           Java 21 from /jdk21; the shell offered Java 23",
                      result.output)
        build.assert_called_once()


class DockerDefaultStampingTest(unittest.TestCase):
    """The release rewrites the frontend defaults it can prove the script declares, and no others."""

    @staticmethod
    def _script(directory, extra=""):
        root = Path(directory)
        (root / "bin").mkdir()
        (root / "bin" / "cedar-images-base.sh").write_text(
            "export IMAGE_VERSION=2.9.3-SNAPSHOT\n"
            "export CEDAR_MAVEN_VERSION=2.9.3-SNAPSHOT\n" + extra,
            encoding="utf-8",
        )
        return root

    def test_a_default_the_train_names_but_the_script_lacks_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._script(directory)
            with self.assertRaisesRegex(ReleaseError, "CEDAR_WORKSPACE_NPM_VERSION exactly once"):
                ReleaseVersionPreparer._stamp_docker_build(
                    root, "2.9.3-SNAPSHOT", "2.9.3", {"CEDAR_WORKSPACE_NPM_VERSION": "x"})

    def test_defaults_are_rewritten_whatever_they_named_before(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._script(
                directory,
                "export CEDAR_WORKSPACE_NPM_VERSION=2.9.2-dev.202608010000.gold.p4\n"
                "export CEDAR_OPENVIEW_WEBCOMPONENTS_NPM_VERSION=2.8.0\n",
            )
            changed = ReleaseVersionPreparer._stamp_docker_build(
                root, "2.9.3-SNAPSHOT", "2.9.3", {
                    "CEDAR_WORKSPACE_NPM_VERSION": "2.9.3-dev.202608262030.gwork.p4",
                    "CEDAR_OPENVIEW_WEBCOMPONENTS_NPM_VERSION": "2.8.0",
                })
            content = (root / "bin" / "cedar-images-base.sh").read_text(encoding="utf-8")

        self.assertEqual({"bin/cedar-images-base.sh"}, changed)
        self.assertIn("export CEDAR_WORKSPACE_NPM_VERSION=2.9.3-dev.202608262030.gwork.p4\n", content)
        self.assertIn("export CEDAR_OPENVIEW_WEBCOMPONENTS_NPM_VERSION=2.8.0\n", content)
        self.assertIn("export IMAGE_VERSION=2.9.3\n", content)
        self.assertNotIn("gold", content)

    def test_a_default_is_written_as_given(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self._script(directory, "export CEDAR_NPM_REGISTRY=https://old.example\n")
            ReleaseVersionPreparer._stamp_docker_build(
                root, "2.9.3-SNAPSHOT", "2.9.3", {"CEDAR_NPM_REGISTRY": r"https://new.example/\1\g<0>"})
            content = (root / "bin" / "cedar-images-base.sh").read_text(encoding="utf-8")

        self.assertIn("export CEDAR_NPM_REGISTRY=https://new.example/\\1\\g<0>\n", content)


class ExactVersionTest(unittest.TestCase):
    """Stamping one version must not rewrite part of another."""

    def test_only_the_whole_version_is_found(self):
        marker = exact_marker("2.9.4-SNAPSHOT")
        for text in ("<version>2.9.4-SNAPSHOT</version>", "cedar-java:2.9.4-SNAPSHOT\n",
                     "VERSION=2.9.4-SNAPSHOT", '"2.9.4-SNAPSHOT",', "Builds 2.9.4-SNAPSHOT."):
            with self.subTest(text=text):
                self.assertTrue(marker.search(text.encode()))
        for text in ("12.9.4-SNAPSHOT", "1.2.9.4-SNAPSHOT", "2.9.4-SNAPSHOT.1", "2.9.4-SNAPSHOT-dev",
                     "2.9.4-SNAPSHOTS", "2x9.4-SNAPSHOT", "library-2.9.4-SNAPSHOT"):
            with self.subTest(text=text):
                self.assertFalse(marker.search(text.encode()))

    def test_a_longer_version_in_the_same_pom_is_left_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pom.xml").write_text(
                "<version>2.9.4-SNAPSHOT</version><other>12.9.4-SNAPSHOT</other>", encoding="utf-8")
            self.assertEqual({"pom.xml"}, ReleaseVersionPreparer._stamp_maven(
                root, "2.9.4-SNAPSHOT", "2.9.4"))
            self.assertEqual("<version>2.9.4</version><other>12.9.4-SNAPSHOT</other>",
                             (root / "pom.xml").read_text(encoding="utf-8"))


class ReleaseReadinessTest(unittest.TestCase):
    """Preconditions answerable before a train exists, which is when repairing them is cheap."""

    def _workspace(self, directory):
        root = Path(directory)
        ops = root / "cedar-development" / "ops"
        ops.mkdir(parents=True)
        return root, ops

    def _write(self, ops, frontend=None, build=None):
        (ops / "build/frontend-train.json").parent.mkdir(parents=True, exist_ok=True)
        (ops / "build/frontend-train.json").write_text(json.dumps(frontend or {}), encoding="utf-8")
        (ops / "build/build-train.json").parent.mkdir(parents=True, exist_ok=True)
        (ops / "build/build-train.json").write_text(json.dumps(build or {}), encoding="utf-8")

    def test_a_cee_consumer_manifest_absent_from_the_checkout_is_a_finding(self):
        with tempfile.TemporaryDirectory() as directory:
            root, ops = self._workspace(directory)
            (root / "cedar-workspace" / ".git").mkdir(parents=True)
            self._write(ops, frontend={"frontends": [{
                "repository": "cedar-workspace",
                "ceeConsumer": {"manifest": "package.json", "lock": "package-lock.json"},
            }]})
            frontend = json.loads((ops / "build/frontend-train.json").read_text())

            findings = cee_consumer_findings(root, frontend)

            self.assertTrue(any("package.json, which is not in the checkout" in f
                                for f in findings), findings)

    def test_a_duplicated_cee_consumer_is_a_finding(self):
        with tempfile.TemporaryDirectory() as directory:
            root, ops = self._workspace(directory)
            entry = {"repository": "cedar-component-demo", "manifest": "a/package.json",
                     "lock": "a/package-lock.json"}
            self._write(ops, frontend={"additionalCeeConsumers": [entry, dict(entry)]})
            frontend = json.loads((ops / "build/frontend-train.json").read_text())

            findings = cee_consumer_findings(root, frontend)

            self.assertTrue(any("declared as a CEE consumer twice" in f for f in findings), findings)

    def test_a_required_artifact_no_module_builds_is_a_finding(self):
        with tempfile.TemporaryDirectory() as directory:
            root, ops = self._workspace(directory)
            (root / "cedar-parent").mkdir()
            (root / "cedar-parent" / "pom.xml").write_text(
                "<project><modules><module>cedar-core-library</module></modules></project>",
                encoding="utf-8")
            build = {"requiredArtifacts": ["cedar-core-library", "cedar-invented-library"]}

            findings = required_artifact_findings(root, build)

            self.assertEqual(
                ["cedar-invented-library is required but no module in the workspace builds it"],
                findings)

    def test_the_next_version_must_follow_the_release(self):
        with tempfile.TemporaryDirectory() as directory:
            root, _ = self._workspace(directory)
            self.assertTrue(any("does not follow the release" in f
                                for f in version_findings("2.9.17", "2.9.16-SNAPSHOT", root)))
            self.assertEqual([], version_findings("2.9.17", "2.9.18-SNAPSHOT", root))

    def test_a_workspace_on_another_version_is_a_finding(self):
        with tempfile.TemporaryDirectory() as directory:
            root, _ = self._workspace(directory)
            (root / "cedar-parent").mkdir()
            (root / "cedar-parent" / "pom.xml").write_text(
                "<project><version>2.9.18-SNAPSHOT</version></project>", encoding="utf-8")

            findings = version_findings("2.9.17", "2.9.18-SNAPSHOT", root)

            self.assertTrue(any("releases 2.9.18 rather than 2.9.17" in f for f in findings),
                            findings)


class PackagingPreflightTest(unittest.TestCase):
    """Whether a published surface can be packed the way the publisher packs it."""

    def test_a_pack_that_fails_reports_the_thrown_message_not_the_stack_frame(self):
        class Result:
            returncode = 1
            stdout = ("> app@1 prepack\n"
                      "file:///tmp/throwaway/scripts/stage.mjs:20\n"
                      "Error: Missing cedar-embeddable-designer bundle. Run npm ci\n")
            stderr = ""

        self.assertEqual(
            "Error: Missing cedar-embeddable-designer bundle. Run npm ci",
            _reason(Result()))

    def test_a_surface_that_is_not_checked_out_is_skipped_rather_than_failed(self):
        with tempfile.TemporaryDirectory() as directory:
            findings = packaging_findings(
                directory, surfaces=[{"id": "absent", "repository": "nowhere", "directory": "."}])

            self.assertEqual([], findings)


if __name__ == "__main__":
    unittest.main()
