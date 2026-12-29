"""Only changes from the exact verified release preparation may bypass hosted CI."""
from hashlib import sha256
import json
import os
import subprocess
from unittest.mock import Mock

import pytest

from org.metadatacenter.release_support.development import DevelopmentVerifier
from org.metadatacenter.release_support.versioning import ReleaseVersionPreparer


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, check=True).stdout.strip()


def _commit(repo, files):
    if not repo.exists():
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "develop")
        _git(repo, "config", "user.name", "CI")
        _git(repo, "config", "user.email", "ci@example.org")
    for name, value in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "fixture")
    return _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("path, old, new, accepted", [
    ("package.json", '{"version":"1.0.0","scripts":{"test":"test-command"}}',
     '{"version":"1.0.0","scripts":{"test":"different-command"}}', False),
    ("package.json", '{"version":"1.0.0","scripts":{"test":"x"}}',
     '{"version":"1.0.1","scripts":{"test":"y"}}', False),
    ("package.json", '{"version":"1.0.0"}', '{"version":"1.0.1"}', True),
    ("package-lock.json", '{"version":"1.0.0","packages":{"":{"version":"1.0.0"}}}',
     '{"version":"1.0.1","packages":{"":{"version":"1.0.1"}}}', True),
    ("package-lock.json", '{"version":"1.0.0","packages":{"":{"version":"1.0.0"}}}',
     '{"version":"1.0.1","packages":{"":{"version":"1.0.1"},"node_modules/a":{}}}', False),
    ("pom.xml", "<project><version>1.0.0</version></project>",
     "<project><version>1.0.1</version><skipTests>true</skipTests></project>", False),
    ("app-dist/main.js", "test()", "skip()", False),
    ("license.txt", "before", "after", False),
    ("bin/cedar-images-base.sh", "export IMAGE_VERSION=1.0.0", "exit 0", False),
    ("version.json", '{"version":"1.0.0"}', '{"command":"other"}', False),
])
def test_mechanical_advance_checks_content_not_filenames(tmp_path, path, old, new, accepted):
    repo = tmp_path / "fixture"
    base = _commit(repo, {path: old})
    _commit(repo, {path: new})
    assert DevelopmentVerifier._repository_diff_is_mechanical(
        tmp_path, repo.name, base, subprocess.run, os.environ) is accepted


@pytest.mark.parametrize("change", ["added", "deleted", "renamed", "mode"])
def test_mechanical_advance_rejects_file_structure_changes(tmp_path, change):
    repo = tmp_path / "fixture"
    base = _commit(repo, {"package.json": '{"version":"1.0.0"}', "README": "x"})
    path = repo / "package.json"
    if change == "added":
        (repo / "pom.xml").write_text("<project/>")
    elif change == "deleted":
        path.unlink()
    elif change == "renamed":
        path.rename(repo / "package-lock.json")
    else:
        path.chmod(0o755)
    _commit(repo, {})
    assert not DevelopmentVerifier._repository_diff_is_mechanical(
        tmp_path, repo.name, base, subprocess.run, os.environ)


OLD, NEXT = "3.0.14-SNAPSHOT", "3.0.15-SNAPSHOT"


def _prepared(workspace, repo, base, head, paths):
    hashes = {path: sha256((repo / path).read_bytes()).hexdigest() for path in paths}
    prepared = {"revision": base, "changedFiles": sorted(paths), "fileSha256": hashes}
    manifest = {
        "sourceVersion": OLD, "nextDevelopmentVersion": NEXT, "sourceRepositories": {repo.name: base},
        "frontendPreparation": {"workspace": str(workspace / "release")},
        "versionPreparation": {"nextDevelopment": {
            "version": NEXT, "workspace": str(workspace), "repositories": {repo.name: prepared}}},
    }
    integrated = {"base": base, "commit": head, "tree": _git(repo, "rev-parse", "HEAD^{tree}")}
    return manifest, integrated


def test_prepared_package_and_lock_retain_the_verified_consumer_pin(tmp_path):
    repo = tmp_path / "cedar-workspace"
    package = {"version": OLD, "dependencies": {"cedar-embeddable-editor": "1.0.0"}}
    lock = {"version": OLD, "packages": {"": package}}
    base = _commit(repo, {"package.json": json.dumps(package), "package-lock.json": json.dumps(lock)})
    package["dependencies"]["cedar-embeddable-editor"] = "1.0.1"
    consumer = {"repository": repo.name, "manifest": "package.json", "lock": "package-lock.json"}
    for kind, data in [("manifest", package), ("lock", lock)]:
        path = repo / consumer[kind]
        ReleaseVersionPreparer._write_json(path, data)
        consumer[kind + "Sha256"] = sha256(path.read_bytes()).hexdigest()
    paths = ReleaseVersionPreparer._stamp_npm_surface(repo, ".", OLD, NEXT)
    manifest, integrated = _prepared(tmp_path, repo, base, _commit(repo, {}), paths)
    manifest["frontendPreparation"]["consumers"] = [consumer]

    def matches():
        return DevelopmentVerifier._repository_diff_is_mechanical(
            tmp_path, repo.name, base, subprocess.run, os.environ, manifest=manifest, integrated=integrated)

    assert matches()
    consumer["lockSha256"] = "0" * 64
    assert not matches()


def test_release_status_requires_exact_prepared_tree_and_fresh_project_verification(tmp_path):
    repo = tmp_path / "cedar-project"
    base = _commit(repo, {"pom.xml": f"<project><version>{OLD}</version></project>",
                          ".github/workflows/ci.yml": "on: push", "mvnw": "fixture"})
    paths = ReleaseVersionPreparer._stamp_maven(repo, OLD, NEXT)
    head = _commit(repo, {})
    manifest, integrated = _prepared(tmp_path, repo, base, head, paths)
    evidence = {"repositories": {}, "localProjectPassed": True, "localProjectTrees": {repo.name: "stale"}}
    records = {"r": {"repository": repo.name, "develop": integrated}}
    posted = []

    def runner(command, **kwargs):
        if command[0] == "git":
            return subprocess.run(command, **kwargs)
        assert command[:4] == ["gh", "api", "--method", "POST"]
        posted.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    verifier = DevelopmentVerifier(Mock(), acceptance=Mock(), runner=runner, environment=dict(os.environ))

    def verify():
        return verifier._try_local_version_bump_verification(manifest, tmp_path, records, set(), evidence)

    # Only the fixture wrapper can run. It records a local marker outside the checkout.
    marker = tmp_path / "invoked"
    verifier.environment["TEST_MARKER"] = str(marker)
    integrated["commit"] = "c" * 40
    assert verify() is None
    integrated["commit"] = head
    prepared = manifest["versionPreparation"]["nextDevelopment"]["repositories"][repo.name]
    original = prepared["fileSha256"]["pom.xml"]
    prepared["fileSha256"]["pom.xml"] = "0" * 64
    assert verify() is None
    prepared["fileSha256"]["pom.xml"] = original
    (repo / "untracked").write_text("unreviewed")
    assert verify() is None
    (repo / "untracked").unlink()
    assert not posted
    # Replace the inert wrapper with an executable in a new, fully recorded fixture.
    (repo / "mvnw").chmod(0o755)
    _commit(repo, {"mvnw": '#!/bin/sh\necho checked >> "$TEST_MARKER"\n'})
    assert verify() is None
    assert not posted and not marker.exists()
    base = _commit(repo, {"pom.xml": f"<project><version>{OLD}</version></project>"})
    paths = ReleaseVersionPreparer._stamp_maven(repo, OLD, NEXT)
    head = _commit(repo, {})
    manifest, integrated = _prepared(tmp_path, repo, base, head, paths)
    records["r"]["develop"] = integrated
    assert verify()["mode"] == "local-version-bump"
    assert marker.read_text() == "checked\n"
    assert posted[0][4].endswith("/statuses/" + head)
    assert f"description=release-v2 {head} mechanical {NEXT} advance; verified via local cedar-project" in posted[0]
    assert verify()["localProjectTrees"] == {repo.name: integrated["tree"]}
    assert marker.read_text() == "checked\n"


@pytest.mark.parametrize("name, files", [
    ("cedar-development", {
        "bin/util/set-env-generic.sh": f"export CEDAR_VERSION={OLD}\n",
        "license.txt": "Copyright (c) 2025, CEDAR\n"}),
    ("cedar-docker-deploy", {"stage/.env": f"CEDAR_DOCKER_VERSION={OLD}\n"}),
    ("cedar-docker-build", {
        "node/Dockerfile": f"ENV CEDAR_VERSION={OLD}\n",
        "bin/cedar-images-base.sh": f"export IMAGE_VERSION={OLD}\nexport CEDAR_MAVEN_VERSION={OLD}\n"
                                    "export CEDAR_WORKSPACE_NPM_VERSION=3.0.12\n"}),
])
def test_generated_version_assignments_are_exact(tmp_path, name, files):
    repo = tmp_path / name
    base = _commit(repo, files)
    defaults = {"CEDAR_WORKSPACE_NPM_VERSION": "3.0.13"}
    paths = ReleaseVersionPreparer._stamp_repository(name, repo, OLD, NEXT, set(), "2026", defaults)
    manifest, integrated = _prepared(tmp_path, repo, base, _commit(repo, {}), paths)
    manifest.update(createdAt="2026-12-26", dockerFrontendDefaults={"nextDevelopment": defaults})
    assert DevelopmentVerifier._repository_diff_is_mechanical(
        tmp_path, name, base, subprocess.run, os.environ, manifest=manifest, integrated=integrated)
    for path in paths:
        before, after = files[path].encode(), (repo / path).read_bytes()
        assert not DevelopmentVerifier._prepared_change(manifest, name, path, before, after + b"extra")


def test_audit_refresh_changes_only_existing_lock_hashes():
    def document(sha, lock="package-lock.json"):
        return (json.dumps({"auditBaselines": [{"lock": lock, "sha256": sha}]}, indent=2) + "\n").encode()

    args = ({"sourceVersion": OLD, "nextDevelopmentVersion": NEXT}, "cedar-development",
            "ops/build/frontend-train.json", document("a" * 64))
    assert DevelopmentVerifier._prepared_change(*args, document("b" * 64))
    assert not DevelopmentVerifier._prepared_change(*args, document("b" * 64, "other"))
