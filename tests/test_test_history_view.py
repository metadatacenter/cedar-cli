import gzip
import hashlib
import json
import os
from pathlib import Path
import threading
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


def test_index_retains_latest_date_and_origin_after_restart_and_machine_filter(tmp_path):
    reports, ci, view = fixture(tmp_path)
    old = retain(reports, 'historical', machine='a', day='01')
    old['origin'] = 'Historical failure bundle'
    s.save(reports / 'test-monitor/runs/historical.json', old)
    retain(reports, 'passing', status='passed', machine='b', day='30')
    view.index()
    restarted = HistoryView(tmp_path, reports, ci)
    for machine, status, date, origin in [
        ('a', 'failed', '2026-11-01', 'Historical failure bundle'),
        ('b', 'passed', '2026-11-30', 'CLI'),
        (None, 'passed', '2026-11-30', 'CLI'),
    ]:
        latest = json.loads(restarted.index(machine))['data']['tests'][0]['latest']
        assert (latest['status'], latest['at'], latest['origin']) == (status, date, origin)


def test_unchanged_requests_do_not_parse_or_summarize_again(tmp_path):
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    with patch.object(m, 'load_runs', wraps=m.load_runs) as load, patch.object(m, 'summarize', wraps=m.summarize) as summarize:
        first = json.loads(view.index())
        built = summarize.call_count
        unchanged = json.loads(view.index(known_version=first['version']))
        assert unchanged['unchanged'] and 'data' not in unchanged
        assert json.loads(view.index()) == first
        assert load.call_count == 1 and summarize.call_count == built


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


def test_an_upload_moving_a_bundle_into_the_shared_folder_rebuilds_nothing(tmp_path):
    reports = tmp_path / '.cedar/reports'
    root = tmp_path / s.RELATIVE_ROOT
    local = s.machine(tmp_path, 'Laptop')
    retain(reports, machine=local['id'])
    s.queue_runs(root, m.load_runs(tmp_path, reports, tmp_path / 'ci')[0], local)
    queued = list((root / 'outbox').glob('v1/*/*.json.gz'))
    assert len(queued) == 1
    view = HistoryView(tmp_path, reports, tmp_path / 'ci')
    first = json.loads(view.index())
    # What a synchronization does after Nexus accepts the bundle.
    s.atomic(root / 'shared' / queued[0].relative_to(root / 'outbox'), queued[0].read_bytes())
    queued[0].unlink()
    with patch.object(m, 'load_runs', side_effect=AssertionError('reparsed sources')), \
         patch.object(m, 'summarize', side_effect=AssertionError('rebuilt the index')), \
         patch.object(s, 'decode_bundle', side_effect=AssertionError('decoded a known bundle')):
        assert json.loads(view.index()) == first
        assert json.loads(HistoryView(tmp_path, reports, tmp_path / 'ci').index()) == first


def test_restart_shows_the_cached_index_at_once_and_publishes_changes_in_the_background(tmp_path):
    reports, ci, view = fixture(tmp_path)
    retain(reports, status='passed')
    before = json.loads(view.index())
    retain(reports, 'new', name='new test')
    restarted = HistoryView(tmp_path, reports, ci)
    release, load = threading.Event(), m.load_runs

    def slow(*arguments):
        assert release.wait(10)
        return load(*arguments)
    with patch.object(m, 'load_runs', side_effect=slow):
        assert json.loads(restarted.index(current=False)) == before
        assert restarted.build_lock.locked(), 'the changed evidence is derived in the background'
        assert json.loads(restarted.index(current=False))['version'] == before['version']
        release.set()
        with restarted.build_lock:
            pass
    after = json.loads(restarted.index(current=False))
    assert after['version'] != before['version']
    assert after['data'] == browser_index(m.inventory(tmp_path, reports, ci))
    assert json.loads(restarted.index()) == after


def test_current_requests_wait_for_the_evidence_as_it_stands(tmp_path):
    reports, ci, view = fixture(tmp_path)
    retain(reports, status='passed')
    before = json.loads(view.index(current=False))
    retain(reports, 'new', name='new test')
    assert json.loads(view.index(current=False))['version'] == before['version']
    with view.build_lock:
        pass
    retain(reports, 'newer', name='newer test')
    assert json.loads(view.index())['data'] == browser_index(m.inventory(tmp_path, reports, ci))


def test_a_failed_background_update_is_reported_by_the_next_request(tmp_path):
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    view.index()
    retain(reports, 'new', name='new test')
    restarted = HistoryView(tmp_path, reports, ci)
    with patch.object(m, 'load_runs', side_effect=OSError('unreadable evidence')):
        restarted.index(current=False)
        with restarted.build_lock:
            pass
        with pytest.raises(OSError):
            restarted.index(current=False)
    assert len(json.loads(restarted.index(current=False))['data']['tests']) == 2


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


def test_restart_and_first_machine_selection_do_not_parse_sources(tmp_path):
    reports, ci, view = fixture(tmp_path)
    for n in range(12):
        retain(reports, str(n), machine='a' if n % 2 else 'b', day=f'{n + 1:02}')
    expected = {machine: m.inventory(tmp_path, reports, ci, machine) for machine in (None, 'a', 'b')}
    initial = json.loads(view.index())
    restarted = HistoryView(tmp_path, reports, ci)
    with patch.object(m, 'load_runs', side_effect=AssertionError('reparsed sources')), \
         patch.object(m, 'run_observations', side_effect=AssertionError('reprocessed observations')):
        for machine, original in expected.items():
            result = json.loads(restarted.index(machine))
            assert result['data'] == browser_index(original)
            for test in original['tests']:
                assert restarted.evidence(result['version'], test['id']) == test
        assert json.loads(restarted.index(known_version=initial['version']))['unchanged']
    assert view.cache_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('change', ['edit', 'replace', 'add', 'delete', 'code', 'database'])
def test_restart_invalidates_sources_code_and_broken_cache(tmp_path, change):
    reports, ci, view = fixture(tmp_path)
    retain(reports, status='passed')
    before = json.loads(view.index())
    path = reports / 'test-monitor/runs/one.json'
    if change == 'edit':
        stat = path.stat()
        path.write_text(path.read_text().replace('passed', 'failed'))
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    elif change == 'replace':
        retain(reports, status='failed')
    elif change == 'add':
        retain(reports, 'new', name='new test')
    elif change == 'delete':
        path.unlink()
    elif change == 'database':
        view.cache_path.write_bytes(b'broken cache')
    restarted = HistoryView(tmp_path, reports, ci)
    if change == 'code':
        restarted.code = 'new parser'
    with patch.object(m, 'load_runs', wraps=m.load_runs) as load:
        result = json.loads(restarted.index())
        assert load.call_count == 1
    assert result['version'] != before['version']
    assert result['data'] == browser_index(m.inventory(tmp_path, reports, ci))


def test_archive_change_after_restart_reuses_local_cache_and_keeps_old_details(tmp_path):
    reports = tmp_path / '.cedar/reports'
    ci = tmp_path / 'ci'
    retain(reports)
    remote = {'id': 'b' * 32, 'label': 'Desk'}
    run = m.make_run('remote', 'cedar-workspace', '2026-11-02',
                     [{'name': 'remote', 'suite': 'Browser', 'status': 'failed'}], origin='CLI', outcome='failed')
    publish(tmp_path, run, remote, '2026-11-02')
    HistoryView(tmp_path, reports, ci).index()
    restarted = HistoryView(tmp_path, reports, ci)
    old = json.loads(restarted.index(remote['id']))
    identifier = old['data']['tests'][0]['id']
    detail = restarted.evidence(old['version'], identifier)
    revised = {**run, 'tests': [{**run['tests'][0], 'status': 'passed'}]}
    publish(tmp_path, revised, remote, '2026-11-03')
    with patch.object(m, 'load_runs', side_effect=AssertionError('reparsed unchanged local sources')):
        new = json.loads(restarted.index(remote['id']))
    assert restarted.evidence(old['version'], identifier) == detail
    assert restarted.evidence(new['version'], identifier)['latest']['status'] == 'passed'
    assert json.loads(HistoryView(tmp_path, reports, ci).index(remote['id']))['data'] == new['data']


def test_corrupt_detail_rebuilds_without_touching_evidence(tmp_path):
    import sqlite3
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    first = json.loads(view.index())
    identifier = first['data']['tests'][0]['id']
    with sqlite3.connect(view.cache_path) as db:
        db.execute('UPDATE tests SET body=? WHERE id=?', (b'corrupted', identifier))
    restarted = HistoryView(tmp_path, reports, ci)
    assert json.loads(restarted.index())['version'] == first['version']
    with pytest.raises(SnapshotExpired):
        restarted.evidence(first['version'], identifier)
    rebuilt = json.loads(restarted.index())
    assert rebuilt['version'] != first['version']
    assert restarted.evidence(rebuilt['version'], identifier) == view.evidence(first['version'], identifier)


def test_cache_write_failure_keeps_complete_evidence(tmp_path):
    from org.metadatacenter.test_history_cache import DerivedCache
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    with patch.object(DerivedCache, 'write', side_effect=OSError('disk full')):
        result = json.loads(view.index('a'))
    expected = m.inventory(tmp_path, reports, ci, 'a')
    assert result['data'] == browser_index(expected)
    assert view.evidence(result['version'], expected['tests'][0]['id']) == expected['tests'][0]


def test_prepared_observations_do_not_merge_different_runs_with_same_id():
    runs = [m.make_run('same', 'cedar-workspace', '2026-11-01',
                      [{'name': name, 'suite': 'Browser', 'status': status}], origin='CLI')
            for name, status in [('first', 'failed'), ('second', 'passed')]]
    assert m.summarize(runs, prepared={}) == m.summarize(runs)


@pytest.mark.parametrize('table', ['metadata', 'indexes', 'local', 'tests'])
def test_damaged_derived_rows_recover_from_sources(tmp_path, table):
    import sqlite3
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    original = json.loads(view.index())
    with sqlite3.connect(view.cache_path) as db:
        db.execute(f'UPDATE {table} SET body=?', (b'invalid checksum',))
    restarted = HistoryView(tmp_path, reports, ci)
    if table == 'local':
        # A host change requires reattribution, which loads parsed local runs.
        restarted._restore()
        restarted.archive = 'different archive'
        restarted.key = None
    result = json.loads(restarted.index())
    identifier = result['data']['tests'][0]['id']
    if table == 'tests':
        with pytest.raises(SnapshotExpired):
            restarted.evidence(result['version'], identifier)
        result = json.loads(restarted.index())
    assert result['data'] == original['data']
    assert restarted.evidence(result['version'], identifier) == view.evidence(original['version'], identifier)


def test_failed_atomic_replacement_leaves_previous_generation_readable(tmp_path):
    from org.metadatacenter.test_history_cache import DerivedCache
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    first = json.loads(view.index())
    disk = DerivedCache(view.cache_path.resolve())
    with patch.object(Path, 'replace', side_effect=OSError('interrupted publication')):
        with pytest.raises(OSError):
            DerivedCache.write(view.cache_path, {}, {}, {}, [])
    assert json.loads(disk.get('indexes', '')) == first['data']
    assert json.loads(HistoryView(tmp_path, reports, ci).index()) == first


def test_a_machine_whose_runs_predate_tag_labels_shows_the_same_test(tmp_path):
    reports, ci, view = fixture(tmp_path)
    for identifier, day, machine, suite, extra in (
            ('before', '01', 'a', 'Java unit', {}), ('after', '02', 'b', 'Java integration', {'labelledFromTags': True})):
        s.save(reports / 'test-monitor/runs' / (identifier + '.json'), m.make_run(
            identifier, 'cedar-artifact-server', '2026-12-' + day,
            [{'name': 'org.example.RoutesTest · works', 'suite': suite, 'status': 'passed'}],
            machine={'id': machine, 'label': machine.upper()}, outcome='passed', origin='CLI', **extra))
    identifiers = set()
    for machine in (None, 'a', 'b'):
        expected = m.inventory(tmp_path, reports, ci, machine)
        result = json.loads(view.index(machine))
        assert result['data'] == browser_index(expected)
        [test] = expected['tests']
        assert test['suite'] == 'Java integration'
        assert view.evidence(result['version'], test['id']) == test
        identifiers.add(test['id'])
    assert len(identifiers) == 1
