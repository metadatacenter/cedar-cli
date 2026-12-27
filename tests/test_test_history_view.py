import gzip
import hashlib
import json
import os
from pathlib import Path
import threading
from unittest.mock import patch

import pytest

from org.metadatacenter import test_monitor as m, test_history_sync as s
from org.metadatacenter.test_history_view import HistoryView, SnapshotExpired, browser_index, browser_row, browser_run


def all_rows(view, result):
    rows, page = [], 0
    while True:
        chunk = view.rows(result['version'], view='all', page=page)
        rows.extend(chunk['rows'])
        if len(rows) >= chunk['total'] or not chunk['rows']:
            return rows
        page += 1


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
        assert 'tests' not in result['data'] and 'runs' not in result['data']
        assert result['warnings'] == expected['warnings']
        assert all_rows(view, result) == [browser_row(test) for test in expected['tests']]
        assert view.runs(result['version'])['runs'] == [browser_run(run) for run in expected['runs']]
        for run in expected['runs']:
            assert view.run_evidence(result['version'], run['id']) == run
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
        index = json.loads(restarted.index(machine))
        latest = all_rows(restarted, index)[0]['latest']
        assert (latest['status'], latest['at'], latest['origin']) == (status, date, origin)


def test_unchanged_requests_do_not_parse_or_summarize_again(tmp_path):
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    with patch.object(m, 'load_runs', wraps=m.load_runs) as load, patch.object(m, 'Evidence', wraps=m.Evidence) as derive:
        first = json.loads(view.index())
        unchanged = json.loads(view.index(known_version=first['version']))
        assert unchanged['unchanged'] and 'data' not in unchanged
        assert json.loads(view.index()) == first
        assert load.call_count == derive.call_count == 1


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
    assert all_rows(view, changed)[0]['latest']['status'] == 'failed'
    retain(reports, status='passed')  # atomic rename, same path
    assert all_rows(view, json.loads(view.index()))[0]['latest']['status'] == 'passed'
    retain(reports, 'two', name='another')
    assert len(all_rows(view, json.loads(view.index()))) == 2
    path.unlink()
    assert len(all_rows(view, json.loads(view.index()))) == 1


def test_referenced_job_log_change_is_seen_without_metadata_change(tmp_path):
    reports, ci, view = fixture(tmp_path)
    directory = ci / 'runs/one'
    directory.mkdir(parents=True)
    log = directory / 'arbitrary-name.txt'
    log.write_text('✓ 1 [chromium] › first (1s)\n')
    s.save(directory / 'test-monitor-record.json', {'runDirectory': str(directory), 'repository': 'cedar-workspace',
           'startedAt': '2026-11-01', 'revision': 'same', 'jobs': [{'log': str(log)}]})
    first = json.loads(view.index())
    assert all_rows(view, first)[0]['latest']['status'] == 'passed'
    log.write_text('✘ 1 [chromium] › first (1s)\n')
    assert all_rows(view, json.loads(view.index()))[0]['latest']['status'] == 'failed'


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
    assert all_rows(view, json.loads(view.index()))[0]['latest']['status'] == 'passed'
    link.unlink()
    link.symlink_to('second.txt')
    assert all_rows(view, json.loads(view.index()))[0]['latest']['status'] == 'failed'
    nested = directory / 'artifacts/structured-tests/job/step'
    nested.mkdir(parents=True)
    report = nested / 'TEST-vitest.xml'
    report.write_text('<testsuite><testcase name="new report"/></testsuite>')
    result = json.loads(view.index())
    assert any(t['name'].endswith('new report') for t in all_rows(view, result))
    report.unlink()
    assert not any(t['name'].endswith('new report') for t in all_rows(view, json.loads(view.index())))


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
        identifier = all_rows(view, first)[0]['id']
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
         patch.object(m, 'Evidence', side_effect=AssertionError('rebuilt the index')), \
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
    assert restarted.index(current=False) and json.loads(restarted.index(current=False))['data']['testCount'] == 2


def test_sync_status_changes_without_rebuilding_content_and_expired_snapshots_fail(tmp_path):
    reports = tmp_path / '.cedar/reports'
    retain(reports)
    view = HistoryView(tmp_path, reports, tmp_path / 'ci')
    first = json.loads(view.index())
    first_id = all_rows(view, first)[0]['id']
    s.save(tmp_path / s.RELATIVE_ROOT / 'sync.json', {'error': 'offline', 'pending': 1})
    changed = json.loads(view.index(known_version=first['version']))
    assert changed['unchanged'] and changed['sync']['pending'] == 1 and 'offline' in changed['warnings']
    for n in range(5):
        retain(reports, str(n), name=str(n))
        view.index()
    with pytest.raises(SnapshotExpired):
        view.evidence(first['version'], first_id)
    with pytest.raises(SnapshotExpired):
        view.rows(first['version'])
    with pytest.raises(SnapshotExpired):
        view.runs(first['version'])
    with pytest.raises(SnapshotExpired):
        view.run_evidence(first['version'], 'one')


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
    identifier = all_rows(restarted, old)[0]['id']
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
    identifier = all_rows(view, first)[0]['id']
    original = view.evidence(first['version'], identifier)
    with sqlite3.connect(view.cache_path) as db:
        db.execute('UPDATE tests SET body=? WHERE id=?', (b'corrupted', identifier))
    restarted = HistoryView(tmp_path, reports, ci)
    assert json.loads(restarted.index())['version'] == first['version']
    with pytest.raises(SnapshotExpired):
        restarted.evidence(first['version'], identifier)
    rebuilt = json.loads(restarted.index())
    assert rebuilt['version'] != first['version']
    assert restarted.evidence(rebuilt['version'], identifier) == original


def test_cache_write_failure_keeps_complete_evidence(tmp_path):
    from org.metadatacenter.test_history_cache import DerivedCache
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    with patch.object(DerivedCache, 'write', side_effect=OSError('disk full')):
        result = json.loads(view.index('a'))
    expected = m.inventory(tmp_path, reports, ci, 'a')
    assert result['data'] == browser_index(expected)
    assert all_rows(view, result) == [browser_row(test) for test in expected['tests']]
    assert view.runs(result['version'])['runs'] == [browser_run(run) for run in expected['runs']]
    assert view.run_evidence(result['version'], 'one') == expected['runs'][0]
    assert view.evidence(result['version'], expected['tests'][0]['id']) == expected['tests'][0]


def test_different_runs_with_the_same_id_are_not_merged():
    runs = [m.make_run('same', 'cedar-workspace', '2026-11-01',
                      [{'name': name, 'suite': 'Browser', 'status': status}], origin='CLI')
            for name, status in [('first', 'failed'), ('second', 'passed')]]
    report = m.summarize(runs)
    assert {t['name']: t['latest']['status'] for t in report['tests']} == {'first': 'failed', 'second': 'passed'}
    assert [r['counts'] for r in report['runs']] == [{'failed': 1}, {'passed': 1}]


@pytest.mark.parametrize('table', ['metadata', 'indexes', 'local', 'tests', 'test_rows', 'run_rows', 'run_details'])
def test_damaged_derived_rows_recover_from_sources(tmp_path, table):
    import sqlite3
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    original = json.loads(view.index())
    [test] = all_rows(view, original)
    history = view.evidence(original['version'], test['id'])
    full_run = view.run_evidence(original['version'], 'one')
    with sqlite3.connect(view.cache_path) as db:
        db.execute(f'UPDATE {table} SET body=?', (b'invalid checksum',))
    restarted = HistoryView(tmp_path, reports, ci)
    if table == 'local':
        # A host change requires reattribution, which loads parsed local runs.
        restarted._restore()
        restarted.archive = 'different archive'
        restarted.key = None
    result = json.loads(restarted.index())
    if table == 'tests':
        with pytest.raises(SnapshotExpired):
            restarted.evidence(result['version'], test['id'])
        result = json.loads(restarted.index())
    elif table == 'test_rows':
        with pytest.raises(SnapshotExpired):
            restarted.rows(result['version'], view='all')
        result = json.loads(restarted.index())
    elif table == 'run_rows':
        with pytest.raises(SnapshotExpired):
            restarted.runs(result['version'])
        result = json.loads(restarted.index())
    elif table == 'run_details':
        with pytest.raises(SnapshotExpired):
            restarted.run_evidence(result['version'], 'one')
        result = json.loads(restarted.index())
    assert result['data'] == original['data']
    assert all_rows(restarted, result) == [test]
    assert restarted.evidence(result['version'], test['id']) == history
    assert restarted.run_evidence(result['version'], 'one') == full_run


def test_failed_atomic_replacement_leaves_previous_generation_readable(tmp_path):
    from org.metadatacenter.test_history_cache import DerivedCache
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    first = json.loads(view.index())
    disk = DerivedCache(view.cache_path.resolve())
    with patch.object(Path, 'replace', side_effect=OSError('interrupted publication')):
        with pytest.raises(OSError):
            DerivedCache.write(view.cache_path, [('metadata', [('state', b'{}')])])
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


def test_an_unknown_test_is_an_error_that_discards_nothing(tmp_path):
    """A link to a test that no longer exists must not cost a rebuild of the whole history."""
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    view.index()
    for shown in (view, HistoryView(tmp_path, reports, ci)):
        for machine in (None, 'a'):
            version = json.loads(shown.index(machine))['version']
            with patch.object(m, 'load_runs', side_effect=AssertionError('reparsed sources')):
                with pytest.raises(ValueError, match='Unknown test: absent') as error:
                    shown.evidence(version, 'absent')
                assert not isinstance(error.value, SnapshotExpired)
                assert json.loads(shown.index(machine))['version'] == version


def test_the_parsed_runs_are_released_once_the_index_is_written(tmp_path):
    """Parsed, they occupy gigabytes, and the index and details are read from the cache."""
    import gc
    import weakref

    class Run(dict):
        pass
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    references, load = [], m.load_runs

    def tracked(*arguments):
        runs, warnings = load(*arguments)
        runs = [Run(run) for run in runs]
        references.extend(weakref.ref(run) for run in runs)
        return runs, warnings
    with patch.object(m, 'load_runs', side_effect=tracked):
        result = json.loads(view.index())
    gc.collect()
    assert references and not any(reference() for reference in references)
    [test] = all_rows(view, result)
    assert view.evidence(result['version'], test['id']) == m.inventory(tmp_path, reports, ci)['tests'][0]


def test_a_replaced_generation_is_closed_when_its_last_snapshot_goes(tmp_path):
    import gc
    import sqlite3
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    view.index()
    connection = view.disk.connection
    for n in range(5):
        retain(reports, str(n), name=str(n))
        view.index()
    gc.collect()
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute('SELECT 1')


def test_a_refused_cache_is_closed(tmp_path):
    import sqlite3
    from org.metadatacenter.test_history_cache import DerivedCache
    reports, ci, view = fixture(tmp_path)
    retain(reports)
    view.index()
    with sqlite3.connect(view.cache_path) as db:
        db.execute('UPDATE metadata SET body=?', (b'damaged',))
    opened, connect = [], sqlite3.connect

    def tracked(*arguments, **options):
        opened.append(connect(*arguments, **options))
        return opened[-1]
    with patch.object(sqlite3, 'connect', side_effect=tracked), pytest.raises(ValueError):
        DerivedCache(view.cache_path.resolve())
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute('SELECT 1')


def test_a_request_during_the_first_derivation_shows_the_restored_index(tmp_path):
    """The board asks for the index twice as it opens, once for the current evidence and once at once."""
    from concurrent.futures import ThreadPoolExecutor
    reports, ci, view = fixture(tmp_path)
    retain(reports, status='passed')
    before = json.loads(view.index())
    retain(reports, 'new', name='new test')
    restarted = HistoryView(tmp_path, reports, ci)
    release, restoring, asked = threading.Event(), threading.Event(), threading.Event()
    published, load, restore = threading.Event(), m.load_runs, restarted._restore

    def slow(*arguments):
        assert release.wait(10)
        return load(*arguments)

    def restored():
        restoring.set()
        assert asked.wait(10)
        restore()

    def at_once():
        threading.Timer(0.1, asked.set).start()  # By then this request has found nothing published.
        return restarted.index(current=False)
    with patch.object(m, 'load_runs', side_effect=slow), patch.object(restarted, '_restore', restored), \
            ThreadPoolExecutor(max_workers=2) as pool:
        try:
            current = pool.submit(restarted.index)
            assert restoring.wait(10)
            shown = pool.submit(at_once)
            shown.add_done_callback(lambda _: published.set())
            assert published.wait(5), 'the restored index waited for the derivation'
            assert json.loads(shown.result()) == before
        finally:
            release.set()
        assert json.loads(current.result(10))['data']['testCount'] == 2


def test_shared_runs_are_reread_from_the_cache_only_when_they_are_needed(tmp_path):
    reports = tmp_path / '.cedar/reports'
    s.machine(tmp_path, 'Laptop')
    remote = {'id': 'b' * 32, 'label': 'Desk'}
    runs = [m.make_run(name, 'cedar-workspace', '2026-11-02', [{'name': name, 'suite': 'Browser', 'status': 'failed'}],
                       origin='CLI', outcome='failed') for name in ('one', 'two', 'three')]
    publish(tmp_path, runs[0], remote, '2026-11-02')
    damaged = publish(tmp_path, runs[1], remote, '2026-11-02')
    view = HistoryView(tmp_path, reports, tmp_path / 'ci')
    view.index()
    publish(tmp_path, runs[2], remote, '2026-11-02')
    with patch.object(s, 'decode_bundle', wraps=s.decode_bundle) as decode:
        shown = json.loads(view.index())
        assert decode.call_count == 1  # Only the new bundle.
        assert {t['name'] for t in all_rows(view, shown)} == {'one', 'two', 'three'}
        assert shown['data'] == browser_index(m.inventory(tmp_path, reports, tmp_path / 'ci'))
        damaged.write_bytes(b'damaged')
        shown = json.loads(view.index())
    assert {t['name'] for t in all_rows(view, shown)} == {'one', 'three'}
    assert shown['warnings'] == ['Unreadable shared history bundle: ' + damaged.name]


def test_a_renamed_machine_is_shown_without_reading_its_reports_again(tmp_path):
    reports = tmp_path / '.cedar/reports'
    s.machine(tmp_path, 'Old')
    run = m.make_run('one', 'cedar-workspace', '2026-11-02', [{'name': 'works', 'suite': 'Browser', 'status': 'passed'}],
                     origin='CLI', outcome='passed')
    s.save(reports / 'test-monitor/runs/one.json', run)
    view = HistoryView(tmp_path, reports, tmp_path / 'ci')
    assert [machine['label'] for machine in json.loads(view.index())['data']['machines']] == ['Old']
    s.machine(tmp_path, 'New')
    with patch.object(m, 'load_runs', side_effect=AssertionError('reparsed sources')):
        result = json.loads(view.index())
    assert [machine['label'] for machine in result['data']['machines']] == ['New']
    [test] = all_rows(view, result)
    assert view.evidence(result['version'], test['id'])['latest']['machine']['label'] == 'New'


def test_a_credential_in_a_local_run_never_reaches_the_cache(tmp_path):
    reports = tmp_path / '.cedar/reports'
    run = m.make_run('one', 'cedar-workspace', '2026-11-02', [{'name': 'works', 'suite': 'Browser', 'status': 'passed'}],
                     origin='CLI', outcome='passed', source={'access_token': 'hunter2'})
    s.save(reports / 'test-monitor/runs/one.json', run)
    view = HistoryView(tmp_path, reports, tmp_path / 'ci')
    raw = view.index()
    assert b'hunter2' not in raw
    version = json.loads(raw)['version']
    [stored] = view.disk.local_runs()
    assert stored['source'] == {'access_token': '[redacted]'}
    [slim] = view.runs(version)['runs']
    assert view.run_evidence(version, slim['id'])['source'] == {'access_token': '[redacted]'}


def test_rows_filter_paginate_and_preserve_surrogate_names(tmp_path):
    reports, ci, view = fixture(tmp_path)
    cases = [
        {'name': 'surrogate \ud800 test', 'suite': 'Vitest', 'status': 'failed'},
        {'name': 'alpha passes', 'suite': 'Vitest', 'status': 'passed'},
        {'name': 'beta passes', 'suite': 'Vitest', 'status': 'passed'},
    ]
    run = m.make_run('r1', 'cedar-workspace', '2026-11-01', cases,
                     machine={'id': 'a', 'label': 'A'}, outcome='failed', origin='CLI',
                     diagnostic='verbose diagnostic')
    s.save(reports / 'test-monitor/runs/r1.json', run)
    index = json.loads(view.index())
    version = index['version']
    assert index['data']['testCount'] == 3 and index['data']['attentionCount'] == 1
    attention = view.rows(version, view='attention')
    assert attention['total'] == 1
    assert attention['attention'] == {'historical': 0, 'failed': 1, 'passing': 0, 'other': 0}
    assert attention['rows'][0]['name'] == 'surrogate \ud800 test'
    page0 = view.rows(version, view='all', page=0, page_size=2)
    page1 = view.rows(version, view='all', page=1, page_size=2)
    clamped = view.rows(version, view='all', page=99, page_size=2)
    assert (page0['total'], len(page0['rows']), len(page1['rows']), clamped['page']) == (3, 2, 1, 1)
    searched = view.rows(version, view='all', query='ALPHA')
    assert [row['name'] for row in searched['rows']] == ['alpha passes']
    assert view.runs(version, query='cedar-workspace')['runs'][0]['id'] == 'r1'
    assert 'diagnostic' not in view.runs(version)['runs'][0]
    assert view.run_evidence(version, 'r1')['diagnostic'] == 'verbose diagnostic'
    with pytest.raises(ValueError, match='Unknown run: absent'):
        view.run_evidence(version, 'absent')
    assert json.loads(view.index())['version'] == version


@pytest.mark.parametrize('shared', [False, True])
def test_cached_parameterized_names_use_the_invoking_profile(tmp_path, shared):
    from org.metadatacenter.util.InvocationContext import InvocationContext, use_context
    marker = 'FAKE_VALUE_ONLY'
    reports = tmp_path / ('.cedar/reports' if shared else 'reports')
    run = m.make_run('one', 'cedar-cli', '2026-11-02',
                     [{'name': f'case[{marker}]', 'suite': marker, 'status': 'failed', 'details': [marker]}],
                     origin=marker, diagnostic=marker)
    s.save(reports / 'test-monitor/runs/one.json', run)
    with use_context(InvocationContext(environment={'PROFILE_SECRET': marker})):
        view = HistoryView(tmp_path, reports, tmp_path / 'ci')
    index = json.loads(view.index())
    [row] = all_rows(view, index)
    assert row['name'] == 'case[[redacted]]'
    assert marker not in json.dumps([index, list(view.disk.local_runs()),
                                     view.evidence(index['version'], row['id'])])


@pytest.mark.parametrize('memory', [False, True])
def test_duplicate_run_links_survive_filters_and_cache_restart(tmp_path, memory, monkeypatch):
    from org.metadatacenter.test_history_cache import DerivedCache
    reports, ci, view = fixture(tmp_path)
    if memory:
        def unavailable(*args):
            raise OSError('read-only filesystem')
        monkeypatch.setattr(DerivedCache, 'write', unavailable)
    for machine, outcome in [('a', 'failed'), ('a', 'passed'), ('b', 'failed')]:
        tag = machine + '-' + outcome
        run = m.make_run('same', 'cedar-workspace', '2026-11-01',
                         [{'name': 'edit', 'suite': 'Browser', 'status': outcome}],
                         origin='CLI', outcome=outcome, diagnostic=tag, command=tag,
                         machine={'id': machine, 'label': machine.upper()})
        s.save(reports / 'test-monitor/runs' / (tag + '.json'), run)
    expected = {machine: m.inventory(tmp_path, reports, ci, machine) for machine in (None, 'a', 'b')}
    before = {}
    for current in (view, HistoryView(tmp_path, reports, ci)):
        if current is not view and not memory:
            monkeypatch.setattr(m, 'load_runs', lambda *_: pytest.fail('reparsed on restart'))
        for machine, count in [(None, 3), ('a', 2), ('b', 1)]:
            index = json.loads(current.index(machine))
            version = index['version']
            rows = current.runs(version)['runs']
            assert rows == [browser_run(run) for run in expected[machine]['runs']]
            assert len({row['id'] for row in rows}) == len(rows) == count
            with pytest.raises(ValueError, match='Unknown run'):
                current.run_evidence(version, 'same')
            for row in rows:
                key, tag = row['id'], row['command']
                assert before.setdefault(tag, key) == key
                assert current.runs(version, category='Frontend', query=tag)['runs'] == [row]
                detail = current.run_evidence(version, key)
                assert detail['id'] == row['runId'] == 'same'
                assert detail['diagnostic'] == tag and detail['outcome'] == row['outcome']
            [suite] = index['data']['suites']
            assert current.run_evidence(version, suite['runKey'])['command'] == rows[0]['command']
            [test] = all_rows(current, index)
            history = current.evidence(version, test['id'])['history']
            assert [h['runKey'] for h in history] == [row['id'] for row in rows]
            if machine:
                other = 'a-failed' if machine == 'b' else 'b-failed'
                with pytest.raises(ValueError, match='Unknown run'):
                    current.run_evidence(version, before[other])
