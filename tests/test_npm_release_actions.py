"""The fast path and the wait loop must agree on which Actions runs answer for develop."""
import pytest

from org.metadatacenter.npm_release_support.definitions import PACKAGES
from org.metadatacenter.npm_release_support.errors import NpmReleaseError, NpmReleaseWait
from tests.test_npm_release import COMMIT, _actions, _wait, world  # noqa: F401


def outcomes(world, tmp_path, *rows):
    route, _ = _wait(world, tmp_path, _actions(*rows), ci_timeout_seconds=0)
    args = (PACKAGES["model"], COMMIT)
    options = dict(pull_request=None, label="development")
    quick = route._existing_actions_outcome(*args, **options)
    return quick, lambda: route._wait_for_github(*args, **options)


CANCELLED = dict(id=2, workflow_id=10, name="Test", conclusion="cancelled")
GREEN = dict(id=3, workflow_id=10, name="Test", conclusion="success")


@pytest.mark.parametrize("change", [
    {"event": "pull_request"}, {"event": "workflow_dispatch"}, {"head_branch": "main"},
    {"workflow_id": 11}, {"path": ".github/workflows/other.yml"}, {"id": 1},
    {"head_sha": "d" * 40}, {"path": ".github/workflows/build-train.yml"},
])
def test_cancelled_push_needs_a_newer_matching_push(world, tmp_path, change):
    quick, wait = outcomes(world, tmp_path, CANCELLED, {**GREEN, **change},
                           dict(id=4, name="Lint", conclusion="success"))
    assert quick is None
    with pytest.raises(NpmReleaseWait, match="cancelled"):
        wait()


@pytest.mark.parametrize("push", [CANCELLED, dict(GREEN, head_branch=None), dict(GREEN, head_branch="main"),
                                  dict(GREEN, event="workflow_dispatch"), dict(GREEN, id=None)])
def test_green_pr_never_substitutes_for_develop_push(world, tmp_path, push):
    quick, wait = outcomes(world, tmp_path, push, dict(GREEN, event="pull_request"))
    assert quick is None
    with pytest.raises(NpmReleaseWait):
        wait()


def test_both_paths_accept_a_matching_replacement(world, tmp_path):
    quick, wait = outcomes(world, tmp_path, CANCELLED, GREEN)
    assert quick == wait()
    assert [run["id"] for run in quick["runs"]] == [3]


def test_later_success_does_not_erase_a_failure(world, tmp_path):
    quick, wait = outcomes(world, tmp_path, dict(CANCELLED, conclusion="timed_out"), GREEN)
    assert quick is None
    with pytest.raises(NpmReleaseError, match="timed_out"):
        wait()
