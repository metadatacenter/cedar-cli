"""Inspect the actual files passed to a simulated Nexus publisher."""
import pytest

from org.metadatacenter.npm_release_support.errors import NpmReleaseError
from org.metadatacenter.npm_release_support.route import PACKAGES
from org.metadatacenter.npm_release_support.tools import Result
from tests.test_npm_release import _model_run, _route, git, world  # noqa: F401


def test_resumed_development_build_uses_only_committed_source(world, tmp_path, monkeypatch):
    state, run = _model_run(world, tmp_path)
    repo = world.home / PACKAGES["model"].repository
    world.environment.update(BMIR_NEXUS_USERNAME="fixture", BMIR_NEXUS_PASSWORD="fixture")
    logged, npm = world.logged, world.npm
    publications = []

    def build(argv, cwd, log):
        logged(argv, cwd, log)
        if argv == ["npm", "run", "test:package"]:
            (cwd / "dist/output").write_bytes((cwd / "README.md").read_bytes())

    def publish(cwd, *args, **kwargs):
        if args[:2] != ("publish", "./dist"):
            return npm(cwd, *args, **kwargs)
        assert cwd != repo
        publications.append((cwd, git(cwd, "rev-parse", "HEAD"), (cwd / "dist/output").read_bytes()))
        if len(publications) == 1:
            raise NpmReleaseError("interrupted publication")
        return Result(0, "", "")

    monkeypatch.setattr(world, "logged", build)
    monkeypatch.setattr(world, "npm", publish)
    with pytest.raises(NpmReleaseError, match="interrupted publication"):
        _route(world, state).drive(run)
    advance = git(repo, "rev-parse", "HEAD")
    committed = (repo / "README.md").read_bytes()
    (repo / "README.md").write_text("staged")
    git(repo, "add", "README.md")
    (repo / "README.md").write_text("uncommitted")
    (repo / "dist").mkdir(exist_ok=True)
    (repo / "dist/output").write_text("stale")
    resumed = _route(world, state).drive(state.read()[0])
    evidence = resumed["packages"][0]["evidence"]["develop"]
    assert evidence["commit"] == advance and evidence["devPublished"]
    assert [row[1:] for row in publications] == [(advance, committed)] * 2
    assert publications[0][0] != publications[1][0]
    assert all(not row[0].exists() for row in publications)
    assert (repo / "dist/output").read_text() == "stale"
    assert git(repo, "show", ":README.md") == "staged"
    assert (repo / "README.md").read_text() == "uncommitted"


def test_source_changed_by_development_build_cannot_publish(world, tmp_path, monkeypatch):
    state, run = _model_run(world, tmp_path)
    world.environment.update(BMIR_NEXUS_USERNAME="fixture", BMIR_NEXUS_PASSWORD="fixture")
    logged = world.logged

    def build(argv, cwd, log):
        logged(argv, cwd, log)
        if log.name == "develop.log" and argv == ["npm", "run", "test:package"]:
            (cwd / "README.md").write_text("generated change")

    monkeypatch.setattr(world, "logged", build)
    with pytest.raises(NpmReleaseError, match="uncommitted changes: README.md"):
        _route(world, state).drive(run)
    assert not any(command[:3] == ("npm", "publish", "./dist") for command in world.commands)
    assert state.read()[0]["failure"]["stage"] == "develop"


def test_replacement_advance_with_same_subject_cannot_publish(world, tmp_path, monkeypatch):
    state, run = _model_run(world, tmp_path)
    route = _route(world, state)
    repo = world.home / PACKAGES["model"].repository
    with monkeypatch.context() as patch:
        def offline(*args, **kwargs):
            raise NpmReleaseError("offline")
        patch.setattr(route, "_push_advance", offline)
        with pytest.raises(NpmReleaseError, match="offline"):
            route.drive(run)
    subject = git(repo, "log", "-1", "--format=%s")
    (repo / "README.md").write_text("other work")
    git(repo, "commit", "-am", subject)
    with pytest.raises(NpmReleaseError, match="recorded advance"):
        route.drive(state.read()[0])
    assert git(repo, "rev-parse", "origin/develop") != git(repo, "rev-parse", "HEAD")
