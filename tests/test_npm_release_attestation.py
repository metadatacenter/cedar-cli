"""A permitted filename or a journal entry alone cannot authorize a release status."""
import json

import pytest

from org.metadatacenter.npm_release_support.definitions import PACKAGES
from org.metadatacenter.npm_release_support.state import NpmReleaseState
from tests.test_npm_release import (
    _cee_files, _make_repository, _model_run, _notes, _route, _run, git, parse_run_request, world,  # noqa: F401
)


@pytest.mark.parametrize("change", ["script", "extra-path", "mode", "unrecorded", "wrong-version",
                                    "model-integrity", "trace", "ambiguous-pin"])
def test_npm_attestation_checks_the_commit_before_skipping_ci(world, tmp_path, change):
    consumer = change in {"model-integrity", "trace", "ambiguous-pin"}
    package = PACKAGES["cee" if consumer else "model"]
    if consumer:
        _make_repository(world.home, world.origins, package, _cee_files())
        state = NpmReleaseState(tmp_path / "state")
        req = parse_run_request(["cee@2.0.34"], ["cee@2.0.35"], "1.0.28", None, [f"cee={_notes(tmp_path)}"])
        run = _run(world, state, req.packages)
    else:
        state, run = _model_run(world, tmp_path)
    route = _route(world, state)
    record = route.drive(run)["packages"][0]
    repo = world.home / package.repository
    assert route._is_mechanical_develop_advance(package, record)
    if change == "unrecorded":
        record.pop("advanceCommit")
    elif change == "wrong-version":
        record["nextBase"] = "99.0.0"
    elif change == "ambiguous-pin":
        record["evidence"]["prepare"]["previousModelPins"].append("different")
    else:
        if change == "extra-path":
            (repo / "README.md").write_text("unrelated")
        elif change == "mode":
            (repo / "package.json").chmod(0o755)
        elif change == "trace":
            trace = repo / package.load_trace
            trace.write_text(trace.read_text() + "other();\n")
        elif change == "model-integrity":
            path = repo / "visual/package-lock.json"
            lock = json.loads(path.read_text())
            lock["packages"]["node_modules/cedar-model-typescript-library"]["integrity"] = "different"
            path.write_text(json.dumps(lock))
        else:
            path = repo / "package.json"
            path.write_text(json.dumps({**json.loads(path.read_text()), "scripts": {"test": "other"}}))
        git(repo, "commit", "--amend", "-am", "fixture with additional changes")
        record["advanceCommit"] = record["evidence"]["develop"]["commit"] = git(repo, "rev-parse", "HEAD")
    assert not route._is_mechanical_develop_advance(package, record)
    route._wait_for_runs = lambda *args, **kwargs: {"full": True}
    world.gh = lambda *a, **kw: pytest.fail("must not post a success")
    assert route._development_checks(package, record, {"skipMechanicalDevelopmentChecks": True}) == {"full": True}
