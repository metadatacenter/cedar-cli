"""CEDAR train workflow."""
from __future__ import annotations
from org.metadatacenter.util.InvocationContext import invocation_environment
from org.metadatacenter.util.BuildTrain import BuildTrain, DockerTrain, TrainStateNotFound
from org.metadatacenter.util.DockerImages import DockerImages
from org.metadatacenter.docker_support.images import _train_image_names
from org.metadatacenter.docker_support.policy import CORE_IMAGE_COUNT
import json
import re
import subprocess
from org.metadatacenter.github_ci import GithubCIProbeError, _gh_api_json, fetch_run_jobs
from org.metadatacenter.train_support import policy as _policy_component


def _dispatched_run_id(result):
    output = '\n'.join(
        value for value in (result.stdout, result.stderr)
        if isinstance(value, str)
    )
    match = re.search(
        rf'https://github\.com/{re.escape(_policy_component.REPOSITORY)}/actions/runs/(\d+)',
        output,
    )
    return match.group(1) if match else None


def _stages(version):
    return (
        ('source', f'trains/{version}.json'),
        ('Maven', f'completed/{version}.json'),
        ('npm plan', f'npm/trains/{version}.json'),
        ('npm model', f'npm/model/completed/{version}.json'),
        ('npm CEE', f'npm/cee/completed/{version}.json'),
        ('npm frontends', f'npm/completed/{version}.json'),
        ('Docker plan', f'docker/trains/{version}.json'),
        ('Docker', f'docker/completed/{version}.json'),
    )


def _read_stage(version, label, path):
    payload = BuildTrain._read(path)
    if not isinstance(payload, dict) or payload.get('version') != version:
        raise ValueError(f'{label} record does not describe train {version}')
    if label == 'Docker':
        names = DockerTrain.validate_completion(version, payload)
        expected = DockerImages.INTERNAL_IMAGES.union(
            *(_train_image_names(stack) for stack in ('infrastructure', 'microservices', 'frontends')))
        if len(names) != CORE_IMAGE_COUNT or names != expected:
            raise ValueError(f'Docker completion must cover all {CORE_IMAGE_COUNT} core images')
    return payload


def _stage_records(version):
    records = []
    for label, path in _stages(version):
        try:
            _read_stage(version, label, path)
            state = 'verified' if label == 'Docker' else 'recorded'
            records.append((label, path, state, None))
        except TrainStateNotFound as error:
            records.append((label, path, 'pending', str(error)))
        except ValueError as error:
            records.append((label, path, 'unavailable', str(error)))
    return records


def _is_active(run):
    """Match the dispatch gate, including requested and any new nonterminal state."""
    return run is not None and run.get('status') != 'completed'


def _workflow_runs():
    command = [
        'gh', 'run', 'list', '--repo', _policy_component.REPOSITORY,
        '--workflow', _policy_component.WORKFLOW, '--limit', '100',
        '--json', 'databaseId,attempt,status,conclusion,url,displayTitle,createdAt,updatedAt',
    ]
    try:
        result = subprocess.run(command, text=True, capture_output=True, check=False, env=invocation_environment())
    except OSError as error:
        raise ValueError(f'cannot inspect the build-train workflow: {error}') from error
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise ValueError(
            'cannot inspect the build-train workflow'
            + (f': {detail[-1]}' if detail else ''))
    try:
        runs = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ValueError('GitHub CLI returned invalid workflow JSON') from error
    if not isinstance(runs, list) or not all(isinstance(run, dict) for run in runs):
        raise ValueError('GitHub CLI returned invalid workflow JSON')
    return runs


def _newest_dispatched_train():
    """The train behind the most recently created build-train workflow run.

        The operator never chooses a train ID, so the one they mean is almost always the one
        just dispatched. Newest by creation time, not by ID: the IDs carry the development base
        version first, and 2.10 sorts before 2.9 as text.
        """
    dated = []
    for run in _workflow_runs():
        match = _policy_component.TRAIN_TITLE_RE.match(str(run.get('displayTitle', '')))
        if match:
            dated.append((str(run.get('createdAt', '')), match.group(1)))
    if not dated:
        raise ValueError(f'no dispatched build train was found in {_policy_component.WORKFLOW}')
    return max(dated)[1]


def _workflow_run(version):
    runs = _workflow_runs()
    prefix = f'Build train {version}'
    matches = [
        run for run in runs
        if run.get('displayTitle') == prefix
        or str(run.get('displayTitle', '')).startswith(prefix + ' (')
    ]
    # A retry updates the original run rather than creating a new one. A later-created
    # cancelled duplicate must not hide a subsequently completed retry.
    return max(matches, key=lambda run: (
        run.get('updatedAt') or run.get('createdAt', ''), run.get('createdAt', '')
    )) if matches else None


def _workflow_progress(run_id, *, attempt=None):
    env = invocation_environment()
    try:
        meta = _gh_api_json(
            f'repos/{_policy_component.REPOSITORY}/actions/runs/{run_id}',
            runner=subprocess.run,
            environment=env,
        )
        if not isinstance(meta, dict) or not isinstance(meta.get('status'), str) or not meta['status']:
            raise ValueError('GitHub CLI returned invalid workflow-run JSON')
        run_attempt = attempt or meta.get('run_attempt')
        jobs = fetch_run_jobs(
            _policy_component.REPOSITORY,
            run_id,
            attempt=int(run_attempt) if run_attempt else None,
            runner=subprocess.run,
            environment=env,
        )
    except GithubCIProbeError as error:
        detail = str(error)
        if 'malformed JSON' in detail:
            raise ValueError('GitHub CLI returned invalid workflow-run JSON') from error
        raise ValueError(f'cannot inspect workflow run {run_id}: {detail}') from error
    return {
        'status': meta.get('status'),
        'conclusion': meta.get('conclusion'),
        'updatedAt': meta.get('updated_at'),
        'url': meta.get('html_url') or meta.get('url') or '',
        'attempt': run_attempt,
        'jobs': jobs,
    }


def _active_workflow_runs():
    command = [
        'gh', 'run', 'list', '--repo', _policy_component.REPOSITORY,
        '--workflow', _policy_component.WORKFLOW, '--limit', '20',
        '--json', 'databaseId,status,displayTitle',
        # GitHub also reports a run that has not finished as pending, waiting or requested.
        '--jq', '.[] | select(.status != "completed")'
                ' | [.databaseId, .status, .displayTitle] | @tsv',
    ]
    try:
        result = subprocess.run(command, text=True, capture_output=True, check=False, env=invocation_environment())
    except OSError as error:
        raise ValueError(f'cannot inspect active build trains: {error}') from error
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise ValueError(
            'cannot inspect active build trains'
            + (f': {detail[-1]}' if detail else ''))
    return [line for line in result.stdout.splitlines() if line.strip()]
