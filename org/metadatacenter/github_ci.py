"""Bounded exact-commit GitHub Actions probing shared by trains and releases."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Callable


GREEN_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})
TRANSIENT_HTTP_CODES = frozenset({500, 502, 503, 504})


@dataclass(frozen=True)
class GithubCIProbe:
    repository: str
    revision: str
    runs: tuple[dict, ...]
    attempts: int


class GithubCIProbeError(RuntimeError):
    pass


def _transient_error(detail: str) -> bool:
    lowered = detail.lower()
    if any(re.search(rf"\b(?:http\s+)?{code}\b", lowered)
           for code in TRANSIENT_HTTP_CODES):
        return True
    return any(fragment in lowered for fragment in (
        "timed out", "timeout", "connection reset", "connection refused",
        "temporary failure", "could not resolve host", "unexpected eof",
    ))


def probe_exact_commit(
    repository: str,
    revision: str,
    *,
    runner=None,
    environment=None,
    sleeper: Callable[[float], None] = time.sleep,
    delays: tuple[float, ...] = (2, 5, 10),
    reporter: Callable[[str], None] | None = None,
) -> GithubCIProbe:
    """Read Actions runs, retrying only transient transport and indexing absence."""
    runner = runner or subprocess.run
    total = len(delays) + 1
    route = (
        f"repos/metadatacenter/{repository}/actions/runs"
        f"?head_sha={revision}&per_page=20"
    )

    def fetch(page):
        url = route if page == 1 else f"{route}&page={page}"
        return _gh_api_json(url, runner=runner, environment=environment, delays=())

    for index in range(total):
        attempt = index + 1
        try:
            # Restart at page one after a transient error. Never splice two attempts.
            runs = _collect_pages(fetch, "workflow_runs", 20)
        except GithubCIProbeError as error:
            if index < len(delays) and _transient_error(str(error).removeprefix(route)):
                delay = delays[index]
                if reporter:
                    reporter(
                        f"{repository} {revision[:8]} CI probe attempt {attempt}/{total} "
                        f"failed transiently ({error}); retrying in {delay:g}s"
                    )
                sleeper(delay)
                continue
            raise GithubCIProbeError(
                f"{repository} {revision[:8]} CI state is unreadable: {error}"
            ) from error
        if runs:
            return GithubCIProbe(repository, revision, tuple(runs), attempt)
        if index < len(delays):
            delay = delays[index]
            if reporter:
                reporter(
                    f"{repository} {revision[:8]} CI is not indexed on attempt "
                    f"{attempt}/{total}; retrying in {delay:g}s"
                )
            sleeper(delay)
            continue
        return GithubCIProbe(repository, revision, (), attempt)
    raise AssertionError("unreachable GitHub CI probe state")


DEVELOP_EVENTS = frozenset({"push", "workflow_dispatch"})
TRAIN_WORKFLOW_PATH = ".github/workflows/build-train.yml"


def develop_runs(runs: tuple[dict, ...] | list[dict], revision: str) -> list[dict]:
    """The runs that answer for a commit on develop.

    A commit carries more runs than develop's own. A pull request whose head is that commit runs
    the same workflow under the same name, and cedar-development's train workflow runs at the
    commit it was dispatched from. The gates take the newest run of each name, so either could
    answer in develop's place: a green pull request hid a red develop, a red one refused a green
    develop, and one alone passed a commit develop had not tested. Only a push or a dispatch on
    develop at that commit says whether develop is green there.
    """
    return [
        run for run in runs
        if isinstance(run, dict)
        and run.get("head_sha") == revision
        and run.get("head_branch") == "develop"
        and run.get("event") in DEVELOP_EVENTS
        and run.get("path") != TRAIN_WORKFLOW_PATH
    ]


def finished_runs(runs: list[dict]) -> list[dict]:
    """The runs that reached a result, leaving out those somebody cancelled.

    A cancelled run says something about the workflow, never about the code, so it answers
    nothing: the newest run of the same workflow that finished answers in its place. A workflow
    whose every run was cancelled has no answer. `unanswered_workflows` names it, and a gate holds
    the commit back as it holds back a commit with no run at all, until somebody reruns it.
    """
    return [run for run in runs
            if not (run.get("status") == "completed" and run.get("conclusion") == "cancelled")]


def _workflow_name(record: dict) -> str:
    return record.get("name") or str(record.get("workflow_id") or "CI")


def unanswered_workflows(runs: tuple[dict, ...] | list[dict]) -> list[str]:
    """The workflows at a commit whose every run was cancelled.

    Each workflow answers for itself. Only a finished run of the same workflow replaces a cancelled
    one, so a commit whose test workflow was cancelled is not passed by the lint workflow that
    finished beside it.
    """
    records = [run for run in runs if isinstance(run, dict)]
    answered = {_workflow_name(run) for run in finished_runs(records)}
    names = []
    for run in records:
        name = _workflow_name(run)
        if name not in answered and name not in names:
            names.append(name)
    return names


def latest_runs_by_name(runs: tuple[dict, ...] | list[dict]) -> dict[str, dict]:
    latest = {}
    for record in runs:
        if not isinstance(record, dict):
            continue
        latest.setdefault(_workflow_name(record), record)
    return latest


LOCAL_CI_STATUS_CONTEXT = "cedar/local-ci"


def _gh_api_json(
    route: str,
    *,
    runner=None,
    environment=None,
    sleeper: Callable[[float], None] = time.sleep,
    delays: tuple[float, ...] = (1, 2, 4),
):
    """Fetch JSON from `gh api <route>`, retrying transient HTTP 5xx and transport failures."""
    runner = runner or subprocess.run
    total = len(delays) + 1
    for index in range(total):
        try:
            result = runner(
                ["gh", "api", route],
                text=True,
                capture_output=True,
                check=False,
                env=environment,
                **({"timeout": 60} if runner is subprocess.run else {}),
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            detail = str(error)
            if index < len(delays) and _transient_error(detail):
                sleeper(delays[index])
                continue
            raise GithubCIProbeError(f"{route}: {detail}") from error
        stdout = getattr(result, "stdout", None) or ""
        stderr = getattr(result, "stderr", None) or ""
        if getattr(result, "returncode", 1):
            detail = (stderr or stdout).strip()
            last_line = detail.splitlines()[-1] if detail else f"exit {getattr(result, 'returncode', 1)}"
            if index < len(delays) and _transient_error(detail):
                sleeper(delays[index])
                continue
            raise GithubCIProbeError(f"{route}: {last_line}")
        try:
            return json.loads(stdout)
        except (json.JSONDecodeError, TypeError) as error:
            raise GithubCIProbeError(f"{route}: malformed JSON") from error
    raise AssertionError("unreachable gh api retry state")


def _collect_pages(fetch, key: str, size: int) -> list[dict]:
    """Keep API order. An advertised count must be met by distinct records.

    Older responses without a count require a short final page. Bound the walk
    even if a broken endpoint keeps returning new data without a terminator.
    """
    records = []
    seen = {}
    for page in range(1, 101):
        payload = fetch(page)
        if not isinstance(payload, dict) or not isinstance(payload.get(key), list):
            raise GithubCIProbeError(f"page {page} has no {key} list")
        batch = payload[key]
        count = payload.get("total_count")
        if "total_count" in payload and (type(count) is not int or count < 0):
            raise GithubCIProbeError(f"invalid {key} total_count")
        if page == 1:
            expected = count
        elif expected != count:
            raise GithubCIProbeError(f"{key} total_count changed during pagination")
        previous = len(records)
        for record in batch:
            if not isinstance(record, dict):
                raise GithubCIProbeError(f"invalid {key} entry on page {page}")
            identity = record.get("id")
            if ("id" not in record and page == 1 and len(batch) < size
                    and (count is None or key == "jobs" and count == len(batch))):
                # Single-page summaries can omit IDs. Never guess across pages.
                records.append(record)
                continue
            if type(identity) is not int or identity < 0:
                raise GithubCIProbeError(f"invalid {key} ID on page {page}")
            if identity in seen:
                if seen[identity] != record:
                    raise GithubCIProbeError(f"conflicting {key} entries for ID {identity}")
                continue
            seen[identity] = record
            records.append(record)
        if batch and len(records) == previous:
            raise GithubCIProbeError(f"repeated {key} page {page}")
        if expected is None:
            if len(batch) < size:
                return records
        elif len(records) == expected:
            return records
        elif len(records) > expected or not batch:
            raise GithubCIProbeError(f"incomplete {key}: received {len(records)} of {expected}")
    raise GithubCIProbeError(f"incomplete {key}: page limit exceeded")


def fetch_run_jobs(
    repository: str,
    run_id,
    *,
    attempt: int | None = None,
    runner=None,
    environment=None,
    sleeper: Callable[[float], None] = time.sleep,
    delays: tuple[float, ...] = (1, 2, 4),
    page_sizes: tuple[int, ...] = (30, 10),
) -> list[dict]:
    """Fetch a workflow run's jobs with small pages and cascading page-size fallback.

    GitHub's `/jobs?per_page=100` endpoint returns HTTP 502 on multi-attempt runs with many
    matrix jobs and steps. Pinning the attempt path and using smaller pages (falling back from
    30 to 10 on transient 5xx responses) avoids server-side serialization timeouts.
    """
    owner_repo = repository if "/" in repository else f"metadatacenter/{repository}"
    base = (
        f"repos/{owner_repo}/actions/runs/{run_id}/attempts/{attempt}/jobs"
        if attempt is not None
        else f"repos/{owner_repo}/actions/runs/{run_id}/jobs"
    )
    last_error = GithubCIProbeError(f"{base}: no page size was asked for")
    for page_size in page_sizes:
        def fetch(page):
            extra = "filter=latest&" if attempt is None else ""
            route = f"{base}?{extra}per_page={page_size}&page={page}"
            return _gh_api_json(route, runner=runner, environment=environment,
                                sleeper=sleeper, delays=delays)

        try:
            return _collect_pages(fetch, "jobs", page_size)
        except GithubCIProbeError as error:
            last_error = error
            if not _transient_error(str(error)):
                raise
    raise last_error


def newest_commit_status(repository: str, revision: str, context: str, *, runner=None,
                         environment=None, sleeper: Callable[[float], None] = time.sleep,
                         delays: tuple[float, ...] = (1, 2, 4)) -> tuple[dict | None, str]:
    """The newest commit status GitHub holds under one context, or the reason it holds none."""
    runner = runner or subprocess.run
    ours: list[dict] = []
    page = 1
    previous = []
    while page <= 10:
        route = (
            f"repos/metadatacenter/{repository}/commits/{revision}/statuses?per_page=100"
            if page == 1
            else f"repos/metadatacenter/{repository}/commits/{revision}/statuses?per_page=100&page={page}"
        )
        try:
            statuses = _gh_api_json(
                route, runner=runner, environment=environment,
                sleeper=sleeper, delays=delays,
            )
        except GithubCIProbeError as error:
            detail = str(error).removeprefix(f"{route}: ")
            if detail == "malformed JSON":
                return None, f"the {context} status is malformed"
            return None, f"the {context} status is unreadable: {detail[:120]}"
        if not isinstance(statuses, list) or not all(isinstance(row, dict) for row in statuses):
            return None, f"the {context} status is malformed"
        if statuses and statuses == previous:
            return None, f"the {context} status page repeated"
        previous = statuses
        ours.extend(status for status in statuses
                    if isinstance(status, dict) and status.get("context") == context)
        if len(statuses) < 100:
            break
        page += 1
    else:
        return None, f"the {context} statuses are incomplete"
    if not ours:
        return None, f"no {context} status on {revision[:8]}"
    return max(ours, key=lambda status: status.get("updated_at") or status.get("created_at") or ""), ""


_VERSION = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
_RELEASE_ATTESTATION = re.compile(
    rf"mechanical {_VERSION}-SNAPSHOT advance; verified via local cedar-project"
    rf"|mechanical dev advance {_VERSION}-dev; build & package verified locally"
)
_LOCAL_STATUS = re.compile(
    r"[1-9][0-9]* job\(s\) (passed|failed) locally in [1-9][0-9]* min; "
    r"registry ([0-9a-f]{8}); push (all|[0-9a-f]{40})"
)


def push_before(repository: str, revision: str, branch: str, environment=None) -> str | None:
    """Only a matching push payload identifies a range. Local refs may span several pushes."""
    env = os.environ if environment is None else environment
    path = env.get("GITHUB_EVENT_PATH")
    if not path or env.get("GITHUB_EVENT_NAME") != "push":
        return None
    try:
        event = json.loads(Path(path).read_bytes())
    except (ValueError, OSError):
        return None
    if (not isinstance(event, dict) or not isinstance(event.get("repository"), dict)
            or event["repository"].get("full_name") != f"metadatacenter/{repository}"
            or event.get("ref") != f"refs/heads/{branch}" or event.get("after") != revision):
        return None
    before = event.get("before")
    if isinstance(before, str) and re.fullmatch("[0-9a-f]{40}", before) and before != revision:
        return before
    return None


def release_attestation(revision: str, detail: str) -> str:
    """Distinguish commit-bound checks from statuses issued by the old path-only classifier."""
    return f"release-v2 {revision} {detail}"


def status_matches(status: dict, digest: str | None, before: str | None, *, revision: str) -> bool:
    """Ordinary pre-range statuses cannot prove which path-filtered jobs ran."""
    if digest is None:
        return True
    text = status.get("description")
    if not isinstance(text, str) or len(text) > 140:
        return False
    prefix = release_attestation(revision, "")
    if text.startswith(prefix):
        return bool(status.get("state") == "success" and re.fullmatch("[0-9a-f]{40}", revision)
                    and _RELEASE_ATTESTATION.fullmatch(text[len(prefix):]))
    mark = _LOCAL_STATUS.fullmatch(text)
    return bool(mark and mark[2] == digest[:8] and mark[3] in ("all", before)
                and (mark[1] == "passed") == (status.get("state") == "success"))


def local_ci_passed(repository: str, revision: str, context: str = LOCAL_CI_STATUS_CONTEXT, *,
                    registry_digest: str | None = None, before: str | None = None,
                    runner=None, environment=None) -> bool:
    """Whether a machine that ran local CI at the commit published a passing result.

    A local CI run is recorded on the machine that made it. The commit status it posts is the only
    form of that evidence another machine can read, the train's runner among them. With
    ``registry_digest``, a status that names another registry entry does not answer, while a
    release attestation with no registry mark rests on its verified tree.
    """
    newest, _reason = newest_commit_status(repository, revision, context, runner=runner,
                                           environment=environment)
    if newest is None or newest.get("state") != "success":
        return False
    if before is None:
        before = push_before(repository, revision, "develop", environment)
    return status_matches(newest, registry_digest, before, revision=revision)


def run_url(record: dict) -> str:
    value = record.get("html_url")
    if isinstance(value, str) and value:
        return value
    run_id = record.get("id")
    repository = record.get("repository", {}).get("full_name") \
        if isinstance(record.get("repository"), dict) else None
    if run_id and repository:
        return f"https://github.com/{repository}/actions/runs/{run_id}"
    return ""
