"""Train decisions depend on the state records and the workflow, both simulated here."""
import http.client
import io
from unittest.mock import Mock
import urllib.error
import urllib.request

import pytest

from org.metadatacenter.train_support import dispatch, preflight, status, workflow
from org.metadatacenter.util.BuildTrain import BuildTrain, TrainStateNotFound
from tests.train_fixtures import completed_stage


VERSION = '2.9.3-dev.20260824.1847'
DOCKER = f'docker/completed/{VERSION}.json'


@pytest.mark.parametrize('opening', [True, False])
def test_truncated_state_is_a_safe_read_failure(monkeypatch, opening):
    def cut(*args):
        raise http.client.IncompleteRead(b'private response')

    def opener(url, timeout):
        assert timeout == 15
        if opening:
            cut()
        response = io.BytesIO()
        response.read = cut
        return response

    with pytest.raises(ValueError, match='cannot read build-train state') as error:
        BuildTrain.current(environment={}, opener=opener)
    assert 'private response' not in str(error.value)
    monkeypatch.setattr(urllib.request, 'urlopen', opener)
    assert all(record[2] == 'unavailable' for record in workflow._stage_records(VERSION))


@pytest.mark.parametrize('content', [b'null', b'[]', b'{"version":123}', b'\xff', b'{'])
def test_malformed_current_pointer_is_a_value_error(content):
    with pytest.raises(ValueError):
        BuildTrain.current(environment={}, opener=lambda *a, **kw: io.BytesIO(content))


def test_only_missing_state_is_pending(monkeypatch):
    def opener(url, timeout):
        raise urllib.error.HTTPError(url, 404 if '/docker/' in url else 503, 'error', {}, None)

    monkeypatch.setattr(urllib.request, 'urlopen', opener)
    for label, path, state, _ in workflow._stage_records(VERSION):
        assert state == ('pending' if path.startswith('docker/') else 'unavailable')


@pytest.mark.parametrize('defect', [
    'empty', 'wrong version', 'wrong plan', 'missing image', 'duplicate', 'substitution',
    'digest', 'reference', 'registry'])
def test_incomplete_evidence_never_certifies_or_redispatches(monkeypatch, capsys, defect):
    record = completed_stage(DOCKER)
    images = record['images']
    if defect == 'empty':
        record.clear()
    elif defect == 'wrong version':
        record['version'] = '1.0.0-dev.20261226.1234'
    elif defect == 'wrong plan':
        record['plan'] = 'docker/trains/other.json'
    elif defect == 'missing image':
        images.pop()
    elif defect == 'duplicate':
        images[0] = images[1]
    elif defect == 'substitution':
        images[0].update(image='cedar-admin-tool', reference=f'registry/cedar-admin-tool:{VERSION}')
    elif defect == 'digest':
        images[0]['digest'] = 'sha256:abcd'
    elif defect == 'registry':
        images[0]['reference'] = f'bad registry/cedar-java:{VERSION}'
    else:
        images[0]['reference'] = f'registry/cedar-wrong:{VERSION}'

    def read(path):
        if defect == 'empty' or path == DOCKER:
            return record
        return completed_stage(path)

    monkeypatch.setattr(BuildTrain, '_read', read)
    monkeypatch.setattr(workflow, '_workflow_run', lambda version: None)
    monkeypatch.setattr(status, '_render_releasability', Mock(side_effect=AssertionError))
    assert status.status(VERSION) == 1
    output = capsys.readouterr().out
    assert 'Docker: unavailable' in output
    assert 'Decision: complete' not in output
    assert 'Recommended command' not in output
    with pytest.raises(ValueError):
        dispatch._resume_command(VERSION, ['fallback'])


def test_valid_inventory_wins_over_failed_duplicate(monkeypatch):
    monkeypatch.setattr(BuildTrain, '_read', completed_stage)
    records = workflow._stage_records(VERSION)
    assert records[-1] == ('Docker', DOCKER, 'verified', None)
    assert status._render_recovery(VERSION, records, {'status': 'completed', 'conclusion': 'cancelled'})
    assert dispatch._resume_command(VERSION, ['fallback']) is None


def test_unchecked_record_cannot_stand_in_for_verification(capsys):
    assert not status._render_recovery(VERSION, [('Docker', DOCKER, 'recorded', None)], None)
    assert 'Recommended command' not in capsys.readouterr().out


@pytest.mark.parametrize('state', ['queued', 'in_progress', 'waiting', 'pending', 'requested', 'future'])
def test_active_workflow_waits_and_never_recommends_dispatch(monkeypatch, capsys, state):
    run = {'databaseId': 12, 'status': state}
    monkeypatch.setattr(workflow, '_workflow_run', lambda version: run)
    monkeypatch.setattr(BuildTrain, '_read', Mock(side_effect=TrainStateNotFound()))
    assert not status._render_recovery(VERSION, workflow._stage_records(VERSION), run)
    rendered = capsys.readouterr().out
    assert 'still running' in rendered and 'Recommended command' not in rendered
    with pytest.raises(ValueError, match='still active'):
        dispatch._resume_command(VERSION, ['fallback'])

    poll = Mock(side_effect=[run, {'status': 'completed', 'conclusion': 'failure'}])
    monkeypatch.setattr(workflow, '_workflow_progress', poll)
    monkeypatch.setattr(status.time, 'sleep', Mock())
    assert status.status(VERSION, watch=True) == 1
    assert poll.call_count == 2
    status.time.sleep.assert_called_once_with(10)


def test_unavailable_workflow_is_not_an_empty_listing(monkeypatch, capsys):
    monkeypatch.setattr(workflow, '_workflow_run', Mock(side_effect=ValueError('bad [/red]')))
    monkeypatch.setattr(BuildTrain, '_read', Mock(side_effect=TrainStateNotFound()))
    assert status.status(VERSION) == 1
    output = capsys.readouterr().out
    assert 'bad [/red]' in output and 'Recommended command' not in output


def test_error_text_is_never_proof_of_absence(monkeypatch, capsys):
    error = ValueError('build-train state does not exist [/red]')
    monkeypatch.setattr(BuildTrain, '_read', Mock(side_effect=error))
    monkeypatch.setattr(workflow, '_workflow_run', lambda version: None)
    assert status.status(VERSION) == 1
    output = capsys.readouterr().out
    assert '[/red]' in output and 'Recommended command' not in output
    with pytest.raises(ValueError, match='does not exist'):
        dispatch._resume_command(VERSION, ['fallback'])
    with pytest.raises(ValueError, match='does not exist'):
        preflight._preflight(VERSION, resume=False)


@pytest.mark.parametrize('answer', ['', '{}', '[false]', '[]'])
def test_missing_or_invalid_workflow_listing_never_recommends_redispatch(monkeypatch, capsys, answer):
    result = Mock(returncode=0, stdout=answer)
    monkeypatch.setattr(workflow.subprocess, 'run', Mock(return_value=result))
    monkeypatch.setattr(BuildTrain, '_read', Mock(side_effect=TrainStateNotFound()))
    assert status.status(VERSION) == (0 if answer == '[]' else 1)
    output = capsys.readouterr().out
    assert 'Recommended command' not in output
    if answer == '[]':
        assert f'cedarcli publish train-status {VERSION} --watch' in output
    else:
        assert 'train state is unconfirmed' in output
