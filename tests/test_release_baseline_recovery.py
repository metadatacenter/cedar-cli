"""Both release routes must prove ownership before pushing a baseline refresh."""
from types import SimpleNamespace

import pytest

from org.metadatacenter.npm_release_support.errors import NpmReleaseError
from org.metadatacenter.npm_release_support.route import NpmReleaseRoute, PACKAGE_STAGES
from org.metadatacenter.npm_release_support.state import NpmReleaseState
from org.metadatacenter.release_support.errors import ReleaseError
from org.metadatacenter.release_support.follow_through import BASELINES, follow_through_steps, run_follow_through
from tests.test_npm_release import _make_repository, git, world  # noqa: F401


@pytest.fixture(params=["npm", "platform"])
def baseline(request, world, tmp_path):
    repository = SimpleNamespace(repository="cedar-development")
    checkout = _make_repository(world.home, world.origins, repository, {BASELINES: "initial", "other": "one"})
    origin = world.origins / "cedar-development.git"
    base = git(origin, "rev-parse", "develop")
    case = SimpleNamespace(repo=checkout, origin=origin, base=base, pushes=[], refreshes=0,
                           fault=None, messages=[], npm=request.param == "npm")
    original_git = world.git

    def controlled_git(repo, *args):
        if args[0] == "push":
            case.pushes.append(args)
            if case.fault == "ignored":
                return ""
            if case.fault == "lost-reply":
                original_git(repo, *args)
            if case.fault:
                raise (NpmReleaseError if case.npm else ReleaseError)("connection reset")
        return original_git(repo, *args)

    world.git = controlled_git

    def refresh(_):
        case.refreshes += 1
        (checkout / BASELINES).write_text("refreshed")
        return 0

    if case.npm:
        state = NpmReleaseState(tmp_path / "state")
        state.start(dict(id="baseline", completed=[], packages=[dict(package="model", completed=list(PACKAGE_STAGES))]))
        case.state = state

        def invoke():
            run, _ = state.read()
            try:
                NpmReleaseRoute(world.home, world, state, baseline_refresher=refresh,
                                reporter=case.messages.append).drive(run)
            except NpmReleaseError as exc:
                case.messages.append(str(exc))
                assert state.active()
                return 1
            return 0
    else:
        steps = [s for s in follow_through_steps() if s.name == "baselines"]

        def invoke():
            return run_follow_through(world.home, "2.9.35", steps, git=controlled_git,
                                      run=lambda args, capture: (refresh(args), ""), say=case.messages.append)
    case.invoke = invoke
    return case


def add_private_work(repo):
    (repo / "private").write_text("unpublished")
    git(repo, "add", "private")
    git(repo, "commit", "-m", "Unrelated work")


@pytest.mark.parametrize("manual", [False, True])
def test_unowned_ahead_history_blocks_refresh_and_push(baseline, manual):
    case = baseline
    if manual:
        (case.repo / BASELINES).write_text("manual change")
        git(case.repo, "commit", "-am", "Manual baseline update")
    add_private_work(case.repo)
    assert case.invoke() == 1
    assert not case.pushes and not case.refreshes
    assert git(case.origin, "rev-parse", "develop") == case.base


@pytest.mark.parametrize("fault", ["refused", "lost-reply", "ignored"])
def test_a_refresh_an_earlier_attempt_could_not_push_is_pushed_on_the_retry(baseline, fault):
    case = baseline
    (case.repo / "other").write_text("staged")
    git(case.repo, "add", "other")
    (case.repo / "other").write_text("unstaged")
    case.fault = fault
    assert case.invoke() == 1
    commit = git(case.repo, "rev-parse", "HEAD")
    assert commit != case.base and git(case.repo, "rev-parse", "HEAD^") == case.base
    if fault == "refused":
        assert any("connection reset" in line for line in case.messages)
        if not case.npm:
            assert "cedarcli release follow-through --from baselines" in case.messages[-1]
    case.fault = None
    assert case.invoke() == 0
    assert case.refreshes == 1
    assert git(case.origin, "rev-parse", "develop") == commit
    assert len(case.pushes) == (1 if fault == "lost-reply" else 2)
    assert all(args[-1] == f"{commit}:refs/heads/develop" for args in case.pushes)
    assert git(case.origin, "show", "develop:other") == "one"
    assert git(case.repo, "show", ":other") == "staged"
    assert (case.repo / "other").read_text() == "unstaged"
    if case.npm:
        run, _ = case.state.read(include_concluded=True)
        evidence = run["evidence"]["baselines"]
        assert run["conclusion"] == "released" and evidence["changed"] and evidence["commit"] == commit
    else:
        assert any("earlier attempt" in line for line in case.messages)


@pytest.mark.parametrize("moved", ["local", "remote"])
def test_retry_rejects_a_different_local_or_remote_tip(baseline, moved):
    case = baseline
    case.fault = "refused"
    assert case.invoke() == 1
    if moved == "local":
        add_private_work(case.repo)
    else:
        other = case.repo.parent / "another"
        git(case.repo, "clone", "-b", "develop", str(case.origin), str(other))
        git(other, "config", "user.name", "Other")
        git(other, "config", "user.email", "other@example.invalid")
        add_private_work(other)
        git(other, "push", "origin", "develop")
    remote = git(case.origin, "rev-parse", "develop")
    case.fault = None
    assert case.invoke() == 1
    assert len(case.pushes) == case.refreshes == 1
    assert git(case.origin, "rev-parse", "develop") == remote
