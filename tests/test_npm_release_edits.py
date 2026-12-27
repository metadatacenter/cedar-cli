"""The user's index and working copy are never a release scratch area."""
import json
import os

import pytest

from org.metadatacenter.npm_release_support.errors import NpmReleaseError
from org.metadatacenter.npm_release_support.route import PACKAGE_STAGES, PACKAGES
from org.metadatacenter.npm_release_support.state import NpmReleaseState
from org.metadatacenter.npm_release_support.tools import Tools
from tests.test_npm_release import _make_repository, _model_files, _model_run, _route, git, world  # noqa: F401


def before_stage(world, tmp_path, stage):
    state, run = _model_run(world, tmp_path)
    route = _route(world, state)
    record, = run["packages"]
    route._drive_record_stages(run, record, PACKAGE_STAGES[:PACKAGE_STAGES.index(stage)])
    return state, run, route, world.home / PACKAGES["model"].repository


def edit_twice(repo):
    (repo / "package.json").write_text('{"edit":"index"}\n')
    git(repo, "add", "package.json")
    (repo / "package.json").write_text('{"edit":"working"}\n')


def assert_both_edits(repo):
    assert git(repo, "show", ":package.json") == '{"edit":"index"}'
    assert (repo / "package.json").read_bytes() == b'{"edit":"working"}\n'


@pytest.mark.parametrize("stage", ["prepare", "gate", "commit", "develop"])
def test_allowed_path_preserves_staged_and_unstaged_edits(world, tmp_path, stage):
    state, run, route, repo = before_stage(world, tmp_path, stage)
    head = git(repo, "rev-parse", "HEAD")
    edit_twice(repo)
    with pytest.raises(NpmReleaseError, match="uncommitted changes"):
        route.drive(run)
    assert state.read()[0]["failure"]["stage"] == stage
    assert_both_edits(repo)
    assert git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("stage", ["prepare", "develop"])
def test_interrupted_version_edit_is_isolated_and_can_restart(world, tmp_path, monkeypatch, stage):
    state, run, route, repo = before_stage(world, tmp_path, stage)
    logged = world.logged

    def interrupted(argv, cwd, log):
        logged(argv, cwd, log)
        if argv[:2] == ["npm", "version"]:
            assert cwd != repo
            raise NpmReleaseError("version hook stopped")

    with monkeypatch.context() as patch:
        patch.setattr(world, "logged", interrupted)
        with pytest.raises(NpmReleaseError, match="version hook stopped"):
            route.drive(run)
    assert not git(repo, "status", "--porcelain")
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert _route(world, state).drive(state.read()[0])["conclusion"] == "released"


def test_operator_edits_during_gate_survive_commit_refusal(world, tmp_path, monkeypatch):
    _, run, route, repo = before_stage(world, tmp_path, "gate")
    logged = world.logged

    def edit(argv, cwd, log):
        if argv == ["npm", "run", "lint"]:
            edit_twice(repo)
        logged(argv, cwd, log)

    monkeypatch.setattr(world, "logged", edit)
    with pytest.raises(NpmReleaseError, match="uncommitted changes"):
        route.drive(run)
    assert_both_edits(repo)
    assert not world.registry


def test_gate_cannot_change_even_a_prepared_path(world, tmp_path, monkeypatch):
    _, run, route, repo = before_stage(world, tmp_path, "gate")
    logged = world.logged

    def edit(argv, cwd, log):
        logged(argv, cwd, log)
        if argv == ["npm", "run", "lint"]:
            (cwd / "package-lock.json").write_text("{}")

    monkeypatch.setattr(world, "logged", edit)
    with pytest.raises(NpmReleaseError, match="gate changed"):
        route.drive(run)
    assert not git(repo, "status", "--porcelain")


def test_legacy_path_only_preparation_is_recreated_in_a_clean_checkout(world, tmp_path):
    state, run, route, repo = before_stage(world, tmp_path, "gate")
    record, = run["packages"]
    record["evidence"]["prepare"].pop("tree")
    state.save(run)
    route._drive_record_stages(run, record, ("gate", "commit"))
    assert git(repo, "rev-parse", "HEAD^{tree}") == record["evidence"]["gate"]["tree"]
    assert record["evidence"]["gate"]["tree"] == record["evidence"]["prepare"]["tree"]


def test_interruption_after_local_fast_forward_reuses_exact_preparation(world, tmp_path):
    state, run, route, repo = before_stage(world, tmp_path, "commit")
    record, = run["packages"]
    commit = route._commit(PACKAGES["model"], record, run)["commit"]
    resumed = state.read()[0]
    record, = resumed["packages"]
    route._drive_record_stages(resumed, record, ("commit",))
    evidence = record["evidence"]["commit"]
    assert evidence["reused"] and evidence["commit"] == git(repo, "rev-parse", "HEAD") == commit


def test_offline_npm_version_hook_prepares_only_the_isolated_tree(world, tmp_path):
    files = _model_files()
    manifest = json.loads(files["package.json"])
    manifest["scripts"] = {"version": "node version.cjs"}
    files["package.json"] = json.dumps(manifest)
    files["version.cjs"] = """
const fs = require('node:fs')
const pkg = require('./package-dist.json')
pkg.version = require('./package.json').version
fs.writeFileSync('package-dist.json', JSON.stringify(pkg, null, 2) + '\\n')
"""
    package = PACKAGES["model"]
    repo = _make_repository(world.home, world.origins, package, files)
    base = git(repo, "rev-parse", "HEAD")
    route = _route(world, NpmReleaseState(tmp_path / "state"))
    route.tools = Tools(dict(PATH=os.environ["PATH"], HOME=str(tmp_path), GIT_ALLOW_PROTOCOL="file",
                             npm_config_offline="true", npm_config_update_notifier="false"))
    prepared = route._prepare(package, dict(baseCommit=base, version="1.0.28"), dict(id="offline"))
    assert not git(repo, "status", "--porcelain")
    assert git(repo, "rev-parse", "HEAD") == base
    published = json.loads(git(repo, "show", f"{prepared['tree']}:package-dist.json"))
    assert published["name"] == package.public_name and published["version"] == "1.0.28"


@pytest.mark.parametrize("edited", [False, True])
def test_legacy_gated_index_requires_exact_staged_and_working_tree(world, tmp_path, edited):
    _, run, route, repo = before_stage(world, tmp_path, "commit")
    record, = run["packages"]
    tree = record["evidence"]["prepare"].pop("tree")
    git(repo, "read-tree", "-u", "-m", "HEAD", tree)
    if edited:
        edit_twice(repo)
        with pytest.raises(NpmReleaseError, match="uncommitted changes"):
            route._commit(PACKAGES["model"], record, run)
        assert_both_edits(repo)
    else:
        route._commit(PACKAGES["model"], record, run)
        assert git(repo, "rev-parse", "HEAD^{tree}") == tree
        assert not git(repo, "status", "--porcelain")
