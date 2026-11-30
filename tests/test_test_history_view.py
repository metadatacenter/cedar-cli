import gzip
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from org.metadatacenter import test_monitor as m, test_history_sync as s
from org.metadatacenter.test_history_view import HistoryView, SnapshotExpired, browser_index


def retain(reports, identifier='one', status='failed', name='edit', machine='a', day='01'):
    run = m.make_run(identifier, 'cedar-workspace', '2026-11-' + day,
                     [{'name': name, 'suite': 'Browser', 'status': status, 'message': 'full diagnostic'},
                      {'name': name, 'suite': 'Browser', 'status': 'passed', 'retry': 1}],
                     machine={'id': machine, 'label': machine.upper()}, source={'revision': identifier},
                     outcome=status, origin='CLI', diagnostic='run diagnostic')
    s.save(reports / 'test-monitor/runs' / (identifier + '.json'), run)
    return run


def fixture(tmp_path):
    reports = tmp_path / 'reports'
    ci = reports / 'local-ci'
    return reports, ci, HistoryView(tmp_path, reports, ci)


def test_index_and_complete_details_equal_original_inventory(tmp_path):
    reports, ci, view = fixture(tmp_path)
    for n in range(55):
        retain(reports, str(n), machine='a' if n % 2 else 'b', day=f'{n + 1:02}')
    for machine in (None, 'a', 'b', 'absent'):
        expected = m.inventory(tmp_path, reports, ci, machine)
        result = json.loads(view.index(machine))
        assert result['data'] == browser_index(expected)
        assert result['warnings'] == expected['warnings']
        for test in expected['tests']:
            assert view.evidence(result['version'], test['id']) == test
        if machine is None:
            assert len(view.evidence(result['version'], expected['tests'][0]['id'])['history']) == 55


def test_unchanged_requests_do_not_parse_or_summarize_again(tmp_path):
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    with patch.object(m, 'load_runs', wraps=m.load_runs) as load, patch.object(m, 'summarize', wraps=m.summarize) as summarize:
        first = json.loads(view.index())
        unchanged = json.loads(view.index(known_version=first['version']))
        assert unchanged['unchanged'] and 'data' not in unchanged
        assert json.loads(view.index()) == first
        assert load.call_count == summarize.call_count == 1


def test_concurrent_first_requests_share_one_build(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    with patch.object(m, 'load_runs', wraps=m.load_runs) as load:
        with ThreadPoolExecutor(max_workers=3) as pool:
            responses = list(pool.map(lambda _: view.index(), range(3)))
    assert responses[0] == responses[1] == responses[2]
    assert load.call_count == 1


def test_same_size_edit_atomic_replacement_addition_and_deletion_invalidate(tmp_path):
    reports, ci, view = fixture(tmp_path)
    retain(reports, status='passed')
    first = json.loads(view.index())
    path = reports / 'test-monitor/runs/one.json'
    stat = path.stat()
    path.write_text(path.read_text().replace('passed', 'failed'))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    changed = json.loads(view.index())
    assert changed['version'] != first['version']
    assert changed['data']['tests'][0]['latest']['status'] == 'failed'
    retain(reports, status='passed')  # atomic rename, same path
    assert json.loads(view.index())['data']['tests'][0]['latest']['status'] == 'passed'
    retain(reports, 'two', name='another')
    assert len(json.loads(view.index())['data']['tests']) == 2
    path.unlink()
    assert len(json.loads(view.index())['data']['tests']) == 1


def test_referenced_job_log_change_is_seen_without_metadata_change(tmp_path):
    reports, ci, view = fixture(tmp_path)
    directory = ci / 'runs/one'
    directory.mkdir(parents=True)
    log = directory / 'arbitrary-name.txt'
    log.write_text('✓ 1 [chromium] › first (1s)\n')
    s.save(directory / 'test-monitor-record.json', {'runDirectory': str(directory), 'repository': 'cedar-workspace',
           'startedAt': '2026-11-01', 'revision': 'same', 'jobs': [{'log': str(log)}]})
    first = json.loads(view.index())
    assert first['data']['tests'][0]['latest']['status'] == 'passed'
    log.write_text('✘ 1 [chromium] › first (1s)\n')
    assert json.loads(view.index())['data']['tests'][0]['latest']['status'] == 'failed'


def test_new_nested_reports_and_retargeted_job_logs_invalidate(tmp_path):
    reports, ci, view = fixture(tmp_path)
    directory = ci / 'runs/one'
    logs = directory / 'logs'
    logs.mkdir(parents=True)
    (logs / 'first.txt').write_text('✓ 1 [chromium] › log case (1s)\n')
    (logs / 'second.txt').write_text('✘ 1 [chromium] › log case (1s)\n')
    link = logs / 'current.txt'
    link.symlink_to('first.txt')
    s.save(directory / 'test-monitor-record.json', {'runDirectory': str(directory), 'repository': 'cedar-workspace',
           'startedAt': '2026-11-01', 'revision': 'same', 'jobs': [{'log': str(link)}]})
    assert json.loads(view.index())['data']['tests'][0]['latest']['status'] == 'passed'
    link.unlink()
    link.symlink_to('second.txt')
    assert json.loads(view.index())['data']['tests'][0]['latest']['status'] == 'failed'
    nested = directory / 'artifacts/structured-tests/job/step'
    nested.mkdir(parents=True)
    report = nested / 'TEST-vitest.xml'
    report.write_text('<testsuite><testcase name="new report"/></testsuite>')
    result = json.loads(view.index())
    assert any(t['name'].endswith('new report') for t in result['data']['tests'])
    report.unlink()
    assert not any(t['name'].endswith('new report') for t in json.loads(view.index())['data']['tests'])


def publish(home, run, host, observed):
    run = s.attributed(run, host)
    data = gzip.compress(s.encoded({'schemaVersion': 1, 'records': [
        {'run': run, 'observedAt': observed, 'revision': hashlib.sha256(s.encoded(run)).hexdigest()}]}), mtime=0)
    path = home / s.RELATIVE_ROOT / 'shared/v1' / host['id'] / (hashlib.sha256(data).hexdigest() + '.json.gz')
    s.atomic(path, data)
    return path


def test_new_bundles_reuse_local_evidence_and_keep_old_details_consistent(tmp_path):
    reports = tmp_path / '.cedar/reports'
    local = s.machine(tmp_path, 'Laptop')
    retain(reports, machine=local['id'])
    remote = {'id': 'b' * 32, 'label': 'Desk'}
    run = m.make_run('remote', 'cedar-workspace', '2026-11-02',
                     [{'name': 'edit', 'suite': 'Browser', 'status': 'failed'}], origin='CLI', outcome='failed')
    bundle = publish(tmp_path, run, remote, '2026-11-02')
    view = HistoryView(tmp_path, reports, tmp_path / 'ci')
    with patch.object(m, 'load_runs', wraps=m.load_runs) as load, patch.object(s, 'decode_bundle', wraps=s.decode_bundle) as decode:
        first = json.loads(view.index())
        identifier = first['data']['tests'][0]['id']
        original = view.evidence(first['version'], identifier)
        revised = {**run, 'tests': [{**run['tests'][0], 'status': 'passed'}]}
        publish(tmp_path, revised, remote, '2026-11-03')
        changed = json.loads(view.index())
        assert load.call_count == 1 and decode.call_count == 2
        assert view.evidence(first['version'], identifier) == original
        assert view.evidence(changed['version'], identifier)['latest']['status'] == 'passed'
        bundle.write_bytes(b'corrupted')
        assert json.loads(view.index())['warnings']
        assert decode.call_count == 3


def test_sync_status_changes_without_rebuilding_content_and_expired_snapshots_fail(tmp_path):
    reports = tmp_path / '.cedar/reports'
    retain(reports)
    view = HistoryView(tmp_path, reports, tmp_path / 'ci')
    first = json.loads(view.index())
    s.save(tmp_path / s.RELATIVE_ROOT / 'sync.json', {'error': 'offline', 'pending': 1})
    changed = json.loads(view.index(known_version=first['version']))
    assert changed['unchanged'] and changed['sync']['pending'] == 1 and 'offline' in changed['warnings']
    for n in range(5):
        retain(reports, str(n), name=str(n))
        view.index()
    with pytest.raises(SnapshotExpired):
        view.evidence(first['version'], first['data']['tests'][0]['id'])
