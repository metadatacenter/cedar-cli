"""Exercise the window between a PR merge request and durable stage completion."""
import pytest
from typer.testing import CliRunner

from org.metadatacenter import npm_release
from org.metadatacenter.npm_release_support.errors import NpmReleaseError
from org.metadatacenter.npm_release_support.route import PACKAGE_STAGES, PACKAGES
from tests.test_npm_release import _model_run, _push_fix, _route, world  # noqa: F401


def interrupted_merge(world, tmp_path, monkeypatch, *, accepted):
    state, run = _model_run(world, tmp_path)
    route = _route(world, state)
    record, = run["packages"]
    route._drive_record_stages(run, record, PACKAGE_STAGES[:PACKAGE_STAGES.index("merge")])
    with monkeypatch.context() as patch:
        if accepted:
            git = world.git

            def fail_fetch(directory, *args, **kwargs):
                if args == ("fetch", "origin", "main"):
                    raise NpmReleaseError("connection lost")
                return git(directory, *args, **kwargs)
            patch.setattr(world, "git", fail_fetch)
        else:
            gh = world.gh

            def fail_merge(*args, **kwargs):
                if args[:2] == ("pr", "merge"):
                    raise NpmReleaseError("connection lost")
                return gh(*args, **kwargs)
            patch.setattr(world, "gh", fail_merge)
        with pytest.raises(NpmReleaseError, match="connection lost"):
            route._drive_record_stages(run, record, ("merge",))
    monkeypatch.setattr(npm_release, "NpmReleaseState", lambda: state)
    monkeypatch.setattr(npm_release, "_context", lambda: (world.home, world))
    saved, _ = state.read()
    assert saved["packages"][0]["stage"] == "merge"
    return state, saved, route


def abandon():
    return CliRunner().invoke(npm_release.app, ["abandon", "--reason", "interrupted"])


def test_merge_then_fetch_failure_blocks_abandon_and_reprepare_until_resume(world, tmp_path, monkeypatch):
    state, run, route = interrupted_merge(world, tmp_path, monkeypatch, accepted=True)
    result = abandon()
    assert result.exit_code == 1 and "already merged" in result.output
    with pytest.raises(NpmReleaseError, match="already merged"):
        route.reprepare(run, "model")
    assert state.active()
    assert route.drive(state.read()[0])["conclusion"] == "released"
    assert world.commands.count(next(row for row in world.commands if row[:3] == ("gh", "pr", "merge"))) == 1


@pytest.mark.parametrize("change", [
    {"state": "MERGED", "mergeCommit": None}, {"mergeCommit": {"oid": "b" * 40}},
    {"state": "UNKNOWN"}, {"baseRefOid": "b" * 40}, {"autoMergeRequest": {"enabled": True}},
])
def test_unknown_merge_keeps_legacy_ledger_active(world, tmp_path, monkeypatch, change):
    state, run, route = interrupted_merge(world, tmp_path, monkeypatch, accepted=False)
    run["packages"][0].pop("mergeAttempt")
    state.save(run)
    gh_json = world.gh_json
    monkeypatch.setattr(world, "gh_json", lambda *args: {**gh_json(*args), **change})
    assert abandon().exit_code == 1
    with pytest.raises(NpmReleaseError, match="cannot confirm"):
        route.reprepare(run, "model")
    assert state.active()


def test_open_pr_does_not_override_main_containing_preparation(world, tmp_path, monkeypatch):
    state, run, route = interrupted_merge(world, tmp_path, monkeypatch, accepted=True)
    record = run["packages"][0]
    record.pop("mergeAttempt")
    state.save(run)
    world.pulls["1"].update(state="OPEN", merge=None)
    assert abandon().exit_code == 1
    assert state.active()


def test_confirmed_unmerged_attempt_can_be_abandoned(world, tmp_path, monkeypatch):
    state, _, _ = interrupted_merge(world, tmp_path, monkeypatch, accepted=False)
    assert abandon().exit_code == 0
    assert not state.active()


def test_confirmed_unmerged_attempt_can_be_reprepared(world, tmp_path, monkeypatch):
    _, run, route = interrupted_merge(world, tmp_path, monkeypatch, accepted=False)
    fix = _push_fix(world.home / PACKAGES["model"].repository)
    route.reprepare(run, "model")
    record = run["packages"][0]
    assert record["evidence"]["commit"]["commit"] == fix
    assert not route.merge_uncertain(record)


def test_lost_merge_reply_is_reconciled_before_retry(world, tmp_path, monkeypatch):
    state, run, route = interrupted_merge(world, tmp_path, monkeypatch, accepted=False)
    record = run["packages"][0]
    world.gh("pr", "merge", "1", "--repo", PACKAGES["model"].github, "--merge",
             "--match-head-commit", record["evidence"]["commit"]["commit"])
    assert abandon().exit_code == 1
    route._drive_record_stages(run, record, ("merge",))
    assert record["evidence"]["merge"]["commit"] == world.pulls["1"]["merge"]
    assert sum(row[:3] == ("gh", "pr", "merge") for row in world.commands) == 1
