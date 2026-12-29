"""A gate must see the entire answer for a commit before filtering any of its runs."""
import json
import subprocess
from urllib.parse import parse_qs, urlparse

import pytest

from org.metadatacenter import github_ci
from org.metadatacenter.local_ci import evidence, gates
from org.metadatacenter.train_support import survey

SHA = "a" * 40
DIGEST = "b" * 64
CONTEXT = "cedar/local-ci"


def _run(number, name="CI", conclusion="success", event="workflow_dispatch"):
    return dict(id=number, name=name, head_branch="develop", head_sha=SHA, status="completed",
                event=event, path=f".github/workflows/{name}.yml", conclusion=conclusion)


def _result(payload):
    return subprocess.CompletedProcess([], 0, json.dumps(payload), "")


def test_twenty_dispatches_do_not_hide_a_timed_out_push_from_the_train(monkeypatch):
    rows = [_run(n) for n in range(21, 1, -1)] + [_run(1, "test", "timed_out", "push")]
    calls = []

    def paged(command, **kwargs):
        query = parse_qs(urlparse(command[-1]).query)
        assert query["head_sha"] == [SHA]
        page, size = int(query.get("page", [1])[0]), int(query["per_page"][0])
        calls.append(page)
        return _result(dict(total_count=len(rows), workflow_runs=rows[(page - 1) * size:page * size]))

    monkeypatch.setattr(survey, "probe_exact_commit",
                        lambda *args, **kwargs: github_ci.probe_exact_commit(*args, **kwargs, runner=paged))
    verdicts = survey._github_verdicts("fixture", SHA, None)
    assert calls == [1, 2]
    assert [item.workflow for item in verdicts] == ["CI", "test"]
    assert verdicts[1].blocks_a_train


@pytest.mark.parametrize("count", [True, False])
def test_overlapping_pages_keep_first_seen_order_and_unique_ids(count):
    records = [_run(n) for n in range(21, 0, -1)]
    pages = iter([records[:20], records[19:]])

    def runner(*args, **kwargs):
        payload = dict(workflow_runs=next(pages))
        if count:
            payload["total_count"] = 21
        return _result(payload)

    probe = github_ci.probe_exact_commit("fixture", SHA, runner=runner)
    assert list(probe.runs) == records


@pytest.mark.parametrize("second", [
    _result({"total_count": 21, "workflow_runs": []}),
    _result({"total_count": 21, "workflow_runs": [_run(n) for n in range(20)]}),
    _result({"total_count": 21, "workflow_runs": [_run(1, conclusion="failure")]}),
    _result({"total_count": 21, "workflow_runs": [None]}),
    _result({"total_count": 21, "workflow_runs": [{}]}),
    _result({"total_count": 20, "workflow_runs": [_run(20)]}),
    subprocess.CompletedProcess([], 1, "", "HTTP 403"),
    subprocess.CompletedProcess([], 0, "{", ""),
])
def test_incomplete_or_repeated_page_never_returns_a_green_prefix(second):
    pages = iter([_result({"total_count": 21, "workflow_runs": [_run(n) for n in range(20)]}), second])
    with pytest.raises(github_ci.GithubCIProbeError):
        github_ci.probe_exact_commit("fixture", SHA, runner=lambda *a, **kw: next(pages), delays=())


def test_transient_second_page_restarts_the_whole_probe():
    first = _result({"total_count": 21, "workflow_runs": [_run(n) for n in range(20)]})
    final = _run(42, "scanner", "failure")
    pages = iter([first, subprocess.CompletedProcess([], 1, "", "HTTP 502"),
                  _result({"total_count": 1, "workflow_runs": [final]})])
    sleeps = []
    probe = github_ci.probe_exact_commit("fixture", SHA, runner=lambda *a, **kw: next(pages),
                                         delays=(1,), sleeper=sleeps.append)
    assert probe.runs == (final,) and probe.attempts == 2 and sleeps == [1]


def test_incomplete_jobs_cannot_turn_failure_into_startup_failure():
    pages = iter([_result({"total_count": 2, "jobs": [{"id": 1, "conclusion": "success"}]}),
                  _result({"total_count": 2, "jobs": []})])
    assert not gates.github_failed_to_start("fixture", _run(1, conclusion="failure"),
                                            runner=lambda *a, **kw: next(pages))


def test_repeated_status_pages_do_not_approve_a_partial_answer():
    status = {"context": CONTEXT, "state": "success"}
    pages = iter([_result([status] * 100)] * 2)
    assert not github_ci.local_ci_passed("fixture", SHA, runner=lambda *a, **kw: next(pages))


@pytest.mark.parametrize("description, accepted", [
    (f"release-v2 {SHA} mechanical 3.0.14-SNAPSHOT advance; verified via local cedar-project", True),
    (f"release-v2 {SHA} mechanical dev advance 1.0.1-dev; build & package verified locally", True),
    (f"release-v2 {'b' * 40} mechanical dev advance 1.0.1-dev; build & package verified locally", False),
    ("mechanical 3.0.14-SNAPSHOT advance; verified via local cedar-project", False),
    ("mechanical dev advance 1.0.1-dev; build & package verified locally", False),
    ("1 job(s) passed locally in 1 min; registry bbbbbbbb; push all", True),
    ("1 job(s) passed locally in 1 min; registry bbbbbbbb", False),
    ("1 job(s) passed locally in 1 min; registry aaaaaaaa", False),
    ("1 job(s) passed locally in 1 min", False),
    ("", False), (None, False), (42, False),
    ("release version bump on verified tree", False),
    (f"release-v2 {SHA} mechanical 3.0.14 advance; verified via local cedar-project", False),
    (f"release-v2 {SHA} mechanical 3.0.14-SNAPSHOT advance; verified via local cedar-project\n", False),
    (f"release-v2 {SHA} mechanical dev advance 01.0.0-dev; build & package verified locally", False),
    (f"release-v2 {SHA} mechanical dev advance 1.0.0-dev; build & package verified locally; registry aaaaaaaa", False),
    ("registry bbbbbbbb; registry aaaaaaaa", False),
])
def test_status_mark_or_strict_release_attestation_required_by_both_readers(description, accepted):
    def runner(*args, **kwargs):
        return _result([dict(context=CONTEXT, state="success", description=description)])

    assert evidence.status_verdict("fixture", SHA, CONTEXT, runner=runner,
                                   registry_digest=DIGEST).green is accepted
    assert github_ci.local_ci_passed("fixture", SHA, runner=runner, registry_digest=DIGEST) is accepted
