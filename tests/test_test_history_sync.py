import gzip
import hashlib
import json
from pathlib import Path
from unittest.mock import patch
import urllib.error

import pytest

from org.metadatacenter import test_history_sync as s, test_monitor as m


def test_board_worker_keeps_resolved_profile_for_credential_redaction(tmp_path):
    import threading
    from org.metadatacenter.util.InvocationContext import InvocationContext, use_context
    completed = threading.Event()
    seen = []
    def enqueue(home, environment, reviews=False):
        seen.append((environment.get('CEDAR_TEST_SECRET'), reviews))
        completed.set()
    with use_context(InvocationContext(environment={'CEDAR_TEST_SECRET': 'profile-only-value'})):
        with patch.object(s, 'enqueue_sync', side_effect=enqueue), patch.object(s, 'synchronize') as inline:
            stop = s.start_worker(tmp_path)
            try:
                assert completed.wait(5)
            finally:
                stop.set()
            inline.assert_not_called()
    assert seen == [('profile-only-value', True)]


class Archive:
    def __init__(self):
        self.data = {}
        self.offline = False
        self.puts = 0

    def put(self, path, content):
        if self.offline:
            raise OSError('offline')
        assert path not in self.data or self.data[path] == content
        self.data[path] = content
        self.puts += 1

    def get(self, path):
        if self.offline:
            raise OSError('offline')
        return self.data[path]

    def assets(self):
        if self.offline:
            raise OSError('offline')
        return sorted(self.data)


def retain(home, identifier='same', status='failed', at='2026-11-01T00:00:00+00:00'):
    run = m.make_run(identifier, 'cedar-workspace', at,
                     [{'name':'edit field', 'suite':'Vitest', 'status':status}], origin='CLI', outcome=status)
    s.save(home/s.RELATIVE_ROOT/'runs'/(identifier+'.json'), run)
    return run


def sync(home, archive, **kwargs):
    return s.synchronize(home, client=archive, ci_root=home/'ci', **kwargs)


def inventory(home, **kwargs):
    return m.inventory(home, home/'.cedar/reports', home/'ci', **kwargs)


def test_two_machines_merge_same_local_ids_without_counting_retries_twice(tmp_path):
    a,b=tmp_path/'a',tmp_path/'b';archive=Archive()
    s.machine(a,'Laptop');s.machine(b,'Workstation')
    retain(a);retain(b,status='passed',at='2026-11-02T00:00:00+00:00')
    assert sync(a,archive)['uploaded']==1
    assert sync(b,archive)['downloaded']==1
    assert sync(a,archive)['downloaded']==1
    for home in (a,b):
        view=inventory(home)
        assert len(view['runs'])==2 and len(view['tests'])==1
        assert view['tests'][0]['attempts']==2 and view['tests'][0]['failures']==1
        assert view['categories'][0]['known']==1
        assert {r['machine']['label'] for r in view['runs']}=={'Laptop','Workstation'}
    assert inventory(a)['tests']==inventory(b)['tests']
    puts=archive.puts
    sync(a,archive);sync(b,archive)
    assert archive.puts==puts  # Downloads are never exported as new local executions.
    filtered=inventory(a,machine_id=s.machine(a)['id'])
    assert len(filtered['runs'])==1 and filtered['tests'][0]['latest']['status']=='failed'
    assert len(filtered['machines'])==2


def test_offline_outbox_survives_source_removal_and_retries(tmp_path):
    archive=Archive();archive.offline=True
    retain(tmp_path)
    status=sync(tmp_path,archive)
    assert status['error'] and status['pending']==1
    assert inventory(tmp_path)['tests'][0]['latest']['status']=='failed'
    (tmp_path/s.RELATIVE_ROOT/'runs/same.json').unlink()
    archive.offline=False
    status=sync(tmp_path,archive)
    assert status['pending']==0 and status['uploaded']==1 and status['lastSuccess']
    assert inventory(tmp_path)['tests'][0]['latest']['status']=='failed'


def test_changed_observation_supersedes_version_not_a_second_run(tmp_path):
    a,b=tmp_path/'a',tmp_path/'b';archive=Archive()
    retain(a);sync(a,archive);sync(b,archive,download_only=True)
    retain(a,status='passed');sync(a,archive);sync(b,archive,download_only=True)
    view=inventory(b)
    assert len(archive.data)==2 and len(view['runs'])==1
    assert view['tests'][0]['attempts']==1 and view['tests'][0]['failures']==0


def test_label_change_preserves_identity_and_propagates(tmp_path):
    a,b=tmp_path/'a',tmp_path/'b';archive=Archive()
    original=s.machine(a,'Old');retain(a);sync(a,archive)
    changed=s.machine(a,'Desk');assert original['id']==changed['id']
    sync(a,archive);sync(b,archive,download_only=True)
    assert inventory(b)['runs'][0]['machine']['label']=='Desk'
    assert len(inventory(b)['runs'])==1
    with pytest.raises(ValueError):s.machine(a,'\n')


def test_corrupt_cache_is_repaired_and_untrusted_paths_ignored(tmp_path):
    a,b=tmp_path/'a',tmp_path/'b';archive=Archive()
    retain(a);sync(a,archive);sync(b,archive,download_only=True)
    asset=next(iter(archive.data))
    (b/s.RELATIVE_ROOT/'shared'/asset).write_bytes(b'damaged')
    archive.data['../../escape']=b'ignored'
    result=sync(b,archive,download_only=True)
    assert result['downloaded']==1 and not result['error']
    assert len(inventory(b)['runs'])==1


def test_bad_download_never_enters_cache(tmp_path):
    archive=Archive();asset='v1/'+'a'*32+'/'+'b'*64+'.json.gz';archive.data[asset]=b'bad'
    result=sync(tmp_path,archive,download_only=True)
    assert result['error'] and not (tmp_path/s.RELATIVE_ROOT/'shared'/asset).exists()


def test_schema_machine_and_decompression_limits(tmp_path,monkeypatch):
    archive=Archive();retain(tmp_path);sync(tmp_path,archive)
    asset,data=next(iter(archive.data.items()))
    doc=json.loads(gzip.decompress(data));doc['records'][0]['run']['machine']['id']='f'*32
    content=gzip.compress(s.encoded(doc),mtime=0)
    changed=asset.rsplit('/',1)[0]+'/'+hashlib.sha256(content).hexdigest()+'.json.gz'
    with pytest.raises(ValueError):s.decode_bundle(content,changed)
    monkeypatch.setattr(s,'MAX_BYTES',len(gzip.decompress(data))-1)
    with pytest.raises(ValueError):s.decode_bundle(data,asset)


def test_lock_skips_concurrent_sync_without_damaging_queue(tmp_path):
    archive=Archive();retain(tmp_path)
    with s.lock(tmp_path/s.RELATIVE_ROOT,'sync.lock'):
        assert sync(tmp_path,archive)['busy']
    assert sync(tmp_path,archive)['uploaded']==1


def test_allow_once_lost_ack_is_idempotent():
    nexus=s.Nexus({'BMIR_NEXUS_USERNAME':'user','BMIR_NEXUS_PASSWORD':'secret'})
    path='v1/'+'a'*32+'/'+'b'*64+'.json.gz'
    with patch.object(nexus,'request',side_effect=[OSError('lost acknowledgement'),b'exact']):
        nexus.put(path,b'exact')
    with patch.object(nexus,'request',side_effect=[OSError('lost acknowledgement'),b'wrong']):
        with pytest.raises(ValueError):nexus.put(path,b'exact')


def test_asset_pagination_and_redirects_never_follow_download_urls():
    nexus=s.Nexus({'BMIR_NEXUS_USERNAME':'user','BMIR_NEXUS_PASSWORD':'secret'})
    asset='v1/'+'a'*32+'/'+'b'*64+'.json.gz'
    pages=[{'items':[{'path':'/'+asset,'downloadUrl':'https://attacker.invalid'}], 'continuationToken':'token +&'},
           {'items':[{'path':'../../outside'}], 'continuationToken':None}]
    with patch.object(nexus,'request',side_effect=[json.dumps(p).encode() for p in pages]) as request:
        assert list(nexus.assets())==[asset]
        assert 'continuationToken=token+%2B%26' in request.call_args.args[0]
    assert s.NoRedirect().redirect_request(None,None,302,'',{},'https://attacker.invalid') is None
    with pytest.raises(ValueError):nexus.get('https://attacker.invalid')


def test_archive_batches_retain_every_run_and_stable_fingerprints(tmp_path,monkeypatch):
    monkeypatch.setattr(s,'BATCH_BYTES',100)
    for i in range(4):retain(tmp_path,str(i))
    archive=Archive();assert sync(tmp_path,archive)['uploaded']==4
    assert len(inventory(tmp_path)['runs'])==4
    assert sync(tmp_path,archive)['uploaded']==0


def test_background_command_uses_cli_python_and_does_not_wait(tmp_path):
    # Bypass the autouse guard explicitly; this test mocks Popen itself.
    import importlib
    original=s.enqueue_sync
    importlib.reload(s)
    try:
        with patch.object(s.subprocess,'Popen') as popen:
            s.enqueue_sync(tmp_path,{'HOME':'/fake'})
        assert popen.call_args.args[0][:3]==[s.sys.executable,'-m','org.metadatacenter.test_history_sync']
        assert popen.call_args.kwargs['start_new_session']
        assert Path(popen.call_args.kwargs['cwd'])/ 'org/metadatacenter/test_history_sync.py' == Path(s.__file__)
    finally:
        s.enqueue_sync=original


def test_public_archive_redacts_credentials_without_changing_test_identity():
    run = m.make_run('r','cedar-cli','2026-11-01',[
        {'name':'token rejects empty input','suite':'Python','status':'failed',
         'message':'Authorization: Bearer abcdef123456\napi_key=abcdef password="two words"'}],
        command='runner --password secret-value https://user:secret@example.test/file',
        source={'token':'credential', 'revision':'abc'}, diagnostic='custom value hidden-value')
    public = s.public_record(run, ['hidden-value'])
    assert public['tests'][0]['name']==run['tests'][0]['name']
    blob=json.dumps(public)
    for secret in ('abcdef','two words','secret-value','user:secret','credential','hidden-value'):
        assert secret not in blob
    assert public['source']['revision']=='abc'
    assert run['source']['token']=='credential'


def test_cli_completion_schedules_sync_on_failure_and_success(tmp_path):
    import cedar
    import typer
    from typer.testing import CliRunner
    from org.metadatacenter.util.InvocationContext import InvocationContext
    for code in (0,1):
        app=typer.Typer(cls=cedar.InvocationGroup)
        sub=typer.Typer()
        @sub.command('run')
        def execute():
            raise typer.Exit(code)
        app.add_typer(sub,name='ci')
        with patch.object(cedar.ModeManager,'bootstrap'), patch.object(s,'enqueue_sync') as enqueue:
            result=CliRunner().invoke(app,['ci','run'],obj=InvocationContext(environment={'CEDAR_HOME':str(tmp_path)}))
        assert result.exit_code==code
        assert enqueue.call_args.args[0]==str(tmp_path)


def test_cli_status_is_offline_and_explicit_sync_reports_failure(tmp_path):
    import cedar
    from typer.testing import CliRunner
    from org.metadatacenter.util.InvocationContext import InvocationContext
    context=InvocationContext(environment={'CEDAR_HOME':str(tmp_path)})
    with patch.object(cedar.ModeManager,'bootstrap'), patch.object(s,'synchronize') as sync_call:
        result=CliRunner().invoke(cedar.create_app(),['test','history','--machine-label','Laptop'],obj=context)
        assert result.exit_code==0 and 'Laptop' in result.output
        sync_call.assert_not_called()
        sync_call.return_value={'error':'offline'}
        result=CliRunner().invoke(cedar.create_app(),['test','history','--sync'],obj=context)
        assert result.exit_code==1 and 'offline' in result.output


def test_real_demo_argument_vector_is_retained_as_readable_command(tmp_path):
    root=tmp_path/'.cedar/cee-demos/runs/example/structured-tests/react/step'
    root.mkdir(parents=True)
    s.save(root/'test-monitor-record.json', {'startedAt':'2026-11-01','command':['npm','run','test','--','one test'], 'exitCode':0})
    (root/'TEST-node.xml').write_text('<testsuites><testsuite><testcase name="case"/></testsuite></testsuites>')
    archive=Archive()
    assert sync(tmp_path,archive)['uploaded']==1
    assert inventory(tmp_path)['runs'][0]['command']=="npm run test -- 'one test'"


def test_nexus_get_does_not_send_upload_content_type():
    from unittest.mock import MagicMock
    nexus=s.Nexus({'BMIR_NEXUS_USERNAME':'user','BMIR_NEXUS_PASSWORD':'secret'})
    response=MagicMock();response.__enter__.return_value.read.return_value=b'{}'
    with patch.object(nexus.opener,'open',return_value=response) as opened:
        nexus.request('/service/rest/v1/assets?repository=cedar-test-history')
        assert opened.call_args.args[0].get_header('Content-type') is None
        nexus.request('/repository/cedar-test-history/test',b'data','PUT')
        assert opened.call_args.args[0].get_header('Content-type')=='application/gzip'


def test_a_synchronization_lists_nexus_once_and_shares_the_listing_with_reviews(tmp_path):
    from org.metadatacenter import review_history_sync as r
    test_asset = 'v1/' + '0' * 32 + '/' + 'a' * 64 + '.json.gz'
    review_asset = 'review-v1/' + '1' * 32 + '/' + 'b' * 64 + '.json.gz'
    pages = []
    client = object.__new__(s.Nexus)
    client.listing = None
    def paths():
        pages.append(1)
        yield test_asset
        yield review_asset
    client.paths = paths
    assert client.assets() == client.assets() == [test_asset]
    review = object.__new__(r.Nexus)
    review.listing = client.listing
    assert review.assets() == [review_asset]
    assert len(pages) == 1


def test_the_board_exchanges_every_fifteen_minutes():
    assert s.BOARD_INTERVAL == 900


def _nexus():
    return s.Nexus({'BMIR_NEXUS_USERNAME':'user','BMIR_NEXUS_PASSWORD':'secret'})


def _refused(code):
    return urllib.error.HTTPError('https://nexus', code, 'refused', {}, None)


ASSET='v1/'+'a'*32+'/'+'b'*64+'.json.gz'


def test_a_failed_upload_reports_its_own_error():
    """The bundle is not there after a failed upload, and a 404 for it would hide the reason."""
    nexus=_nexus()
    with patch.object(nexus,'request',side_effect=[_refused(503),_refused(404)]):
        with pytest.raises(urllib.error.HTTPError) as error:nexus.put(ASSET,b'exact')
    assert error.value.code==503
    with patch.object(nexus,'request',side_effect=[ConnectionResetError(),OSError('offline')]):
        with pytest.raises(ConnectionResetError):nexus.put(ASSET,b'exact')


def test_refused_credentials_are_not_followed_by_a_download():
    nexus=_nexus()
    with patch.object(nexus,'request',side_effect=_refused(401)) as request:
        with pytest.raises(urllib.error.HTTPError):nexus.put(ASSET,b'exact')
    assert request.call_count==1


@pytest.mark.parametrize('code',[400,403])
def test_a_refused_duplicate_is_accepted_only_with_the_same_bytes(code):
    nexus=_nexus()
    with patch.object(nexus,'request',side_effect=[_refused(code),b'exact']):
        nexus.put(ASSET,b'exact')
    with patch.object(nexus,'request',side_effect=[_refused(code),b'other']):
        with pytest.raises(ValueError):nexus.put(ASSET,b'exact')


def test_an_upload_failure_reaches_the_status(tmp_path):
    class Refusing(Archive):
        def put(self,path,content):raise _refused(507)
    retain(tmp_path)
    status=sync(tmp_path,Refusing())
    assert status['error'].startswith('Nexus HTTP 507') and status['pending']==1


def test_composite_credential_names_are_redacted_in_source_metadata():
    source={'access_token':'one-secret','clientSecret':'two-secret','nested':[{'nexus_password':'three-secret'}],
            'components':{'cedar-design-tokens':'3.0.13'},'authorization':{'user':'four-secret'}}
    case={'name':'works','suite':'Python','status':'passed'}
    run=m.make_run('r','cedar-cli','2026-11-01',[case,{**case,'name':'fails','message':'password hunter2'}],source=source)
    public=s.public_record(run)
    assert 'secret' not in json.dumps([public['source']['nested'],public['source']['access_token'],public['source']['clientSecret'],public['source']['authorization']])
    assert public['source']['components']=={'cedar-design-tokens':'3.0.13'}
    assert public['tests'][1]['message']=='password [redacted]'
    # Nearly every case is unchanged, and a history holds millions of them.
    assert public['tests'][0] is run['tests'][0]


def test_retained_bundles_are_checked_without_being_decoded(tmp_path):
    archive=Archive();retain(tmp_path);sync(tmp_path,archive)
    with patch.object(s,'decode_bundle') as decode:
        assert not sync(tmp_path,archive,download_only=True)['error']
    decode.assert_not_called()


def test_one_status_covers_both_exchanges(tmp_path):
    from org.metadatacenter import review_history_sync as r
    failed={'error':'Nexus HTTP 500'}
    with patch.object(s,'Nexus'), patch.object(r,'Nexus'), patch.object(s,'synchronize',return_value={'error':None,'uploaded':2}), \
            patch.object(r,'synchronize',return_value=failed), patch.object(r,'enabled',return_value=True):
        assert s.synchronize_all(tmp_path)=={'error':None,'uploaded':2,'reviews':failed}
    with patch.object(s,'Nexus'), patch.object(s,'synchronize',return_value={'error':None}), patch.object(r,'enabled',return_value=False):
        assert s.synchronize_all(tmp_path)=={'error':None}


@pytest.mark.parametrize('test_error, review_error, code',[(None,None,0),('offline',None,1),(None,'offline',1)])
def test_the_worker_exits_with_its_outcome(tmp_path,monkeypatch,capsys,test_error,review_error,code):
    """The file runs again under another module name, so only what it imports can be replaced."""
    import runpy
    from org.metadatacenter import review_history_sync as r
    monkeypatch.setattr(s.sys,'argv',['worker',str(tmp_path),'--reviews'])
    monkeypatch.setenv('BMIR_NEXUS_USERNAME','user');monkeypatch.setenv('BMIR_NEXUS_PASSWORD','secret')
    monkeypatch.setattr(r,'enabled',lambda home:True)
    monkeypatch.setattr(r,'synchronize',lambda home,client:{'error':review_error})
    monkeypatch.setattr(m,'load_runs',lambda *a,**k:([],[]))
    def opened(self,*args,**kwargs):
        if test_error:raise OSError(test_error)
        from io import BytesIO
        return BytesIO(b'{"items":[],"continuationToken":null}')
    monkeypatch.setattr(urllib.request.OpenerDirector,'open',opened)
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(s.__file__,run_name='__main__')
    assert stopped.value.code==code
    assert json.loads(capsys.readouterr().out)['reviews']=={'error':review_error}


def _worker(monkeypatch,behaviour):
    def run(command,**kwargs):
        kwargs['stdout'].write(b'worker output\n')
        return behaviour(command,kwargs)
    monkeypatch.setattr(s.subprocess,'run',run)


def test_a_requested_exchange_that_dies_is_not_reported_as_the_previous_success(tmp_path,monkeypatch):
    from types import SimpleNamespace
    root=tmp_path/s.RELATIVE_ROOT
    previous={'lastAttempt':'2026-12-01','lastSuccess':'2026-12-01','error':None}
    s.save(root/'sync.json',previous)
    _worker(monkeypatch,lambda command,kwargs:SimpleNamespace(returncode=-9))
    status=s.sync_now(tmp_path,{})
    assert 'exit code -9' in status['error'] and status['lastSuccess']=='2026-12-01'
    assert s.read(root/'sync.json')==status
    assert (root/'sync-worker.log').read_bytes()==b'worker output\n'


def test_a_requested_exchange_that_does_not_finish_is_a_failure(tmp_path,monkeypatch):
    def expire(command,kwargs):raise s.subprocess.TimeoutExpired(command,kwargs['timeout'])
    _worker(monkeypatch,expire)
    assert 'within 3 seconds' in s.sync_now(tmp_path,{},timeout=3)['error']


def test_a_requested_exchange_returns_what_the_worker_recorded(tmp_path,monkeypatch):
    from types import SimpleNamespace
    recorded={'lastAttempt':'2026-12-02','error':None}
    def finish(command,kwargs):
        s.save(tmp_path/s.RELATIVE_ROOT/'sync.json',recorded)
        return SimpleNamespace(returncode=1)
    _worker(monkeypatch,finish)
    assert s.sync_now(tmp_path,{})==recorded


def test_the_worker_log_does_not_grow_without_end(tmp_path):
    log=tmp_path/'sync-worker.log';log.write_bytes(b'x'*(s.LOG_BYTES+1))
    with s.worker_log(tmp_path) as output:output.write(b'new')
    assert log.read_bytes()==b'new'
    assert (tmp_path/'sync-worker.log.1').stat().st_size==s.LOG_BYTES+1
    with s.worker_log(tmp_path) as output:output.write(b'er')
    assert log.read_bytes()==b'newer'


@pytest.mark.parametrize('marker', ['FAKE_VALUE_ONLY', 'test'])
def test_parameterized_identities_and_user_fields_are_scrubbed_before_queueing(tmp_path, marker):
    root = tmp_path / s.RELATIVE_ROOT
    host = {**s.machine(tmp_path), 'label': 'host-' + marker}
    case = {'name': f'parameter[{marker}]', 'suite': f'Browser {marker}', 'status': 'passed',
            'file': f'{marker}.py', 'message': marker, 'extra': [{marker: marker, 'apiKey': 'hidden'}]}
    run = m.make_run('id-' + marker, 'repo-' + marker, 'at-' + marker, [case],
                     origin=marker, category=marker, command=marker, retryOf=marker,
                     source={'revision': marker}, limitations=[marker], diagnostic=marker)
    s.queue_runs(root, [run], host, ['FAKE_VALUE', marker])
    [path] = (root / 'outbox').rglob('*.json.gz')
    [record] = s.decode_bundle(path.read_bytes(), path.relative_to(root / 'outbox').as_posix())
    assert marker not in (root / 'published.json').read_text()
    assert marker not in json.dumps(record).replace('"tests":', '')
    [saved] = record['run']['tests']
    assert saved['name'] == 'parameter[[redacted]]' and saved['suite'] == 'Browser [redacted]'
    assert saved['extra'] == [{'[redacted]': '[redacted]', 'apiKey': '[redacted]'}]
    assert case['name'] == f'parameter[{marker}]'


def test_command_retention_scrubs_profile_secrets_before_writing(tmp_path):
    from org.metadatacenter.util.InvocationContext import InvocationContext, use_context
    marker = 'FAKE_VALUE_ONLY'
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    case = {'name': f'parameter[{marker}]', 'suite': marker, 'status': 'failed', 'detail': [marker]}
    (workspace / 'cedar-cases-vitest-1.jsonl').write_text(json.dumps(case))
    with use_context(InvocationContext(environment={'TEST_API_KEY': marker})), \
            patch('org.metadatacenter.reactor_evidence.source_identity', return_value={'tag': marker}):
        s.machine(tmp_path, 'host-' + marker)
        m.retain_command(tmp_path, 'cedar-cli', workspace, 'npm test ' + marker, [marker], 1, 0)
    root = tmp_path / s.RELATIVE_ROOT
    [path] = (root / 'runs').glob('*.json')
    assert marker not in path.read_text() and marker not in (root / 'machine.json').read_text()
    assert s.read(path)['tests'][0]['name'] == 'parameter[[redacted]]'


def test_legacy_pending_bundle_is_scrubbed_before_retry(tmp_path, monkeypatch):
    archive = Archive()
    marker = 'FAKE_VALUE_ONLY'
    raw = m.make_run('old', 'cedar-cli', '2026-11-01',
                     [{'name': f'parameter[{marker}]', 'suite': 'Python', 'status': 'passed'}])
    root = tmp_path / s.RELATIVE_ROOT
    s.queue_runs(root, [raw], s.machine(tmp_path))
    [path] = (root / 'outbox').rglob('*.json.gz')
    monkeypatch.setenv('TEST_PASSWORD', marker)
    result = sync(tmp_path, archive)
    assert result['uploaded'] == 1 and not result['pending'] and not result['error']
    [(asset, data)] = archive.data.items()
    assert asset != path.relative_to(root / 'outbox').as_posix()
    assert marker not in json.dumps(s.decode_bundle(data, asset))
    assert (root / 'shared' / asset).read_bytes() == data


def test_download_only_keeps_pending_bytes_and_fetches_remote_runs(tmp_path):
    archive = Archive()
    local, remote = tmp_path / 'local', tmp_path / 'remote'
    retain(remote, 'remote')
    assert sync(remote, archive)['uploaded'] == 1
    root = local / s.RELATIVE_ROOT
    s.queue_runs(root, [retain(local, 'waiting')], s.machine(local))
    [pending] = (root / 'outbox').rglob('*.json.gz')
    before = pending.read_bytes(), (root / 'published.json').read_bytes()
    retain(local, 'new')
    with patch.object(m, 'load_runs', side_effect=AssertionError('gathered records')):
        result = sync(local, archive, download_only=True)
    assert not result['error'] and result['downloaded'] == 1
    assert result['uploaded'] == 0 and archive.puts == 1 and result['pending'] == 1
    assert (pending.read_bytes(), (root / 'published.json').read_bytes()) == before
    assert sync(local, archive)['pending'] == 0


def test_download_rejects_unsafe_bytes_without_blocking_safe_bundles(tmp_path, monkeypatch):
    remote, local = tmp_path / 'remote', tmp_path / 'local'
    archive = Archive()
    marker = 'FAKE_VALUE_ONLY'
    retain(remote, 'old-' + marker)
    sync(remote, archive)
    [unsafe] = archive.assets()
    retain(remote, 'safe')
    sync(remote, archive)
    [safe] = set(archive.assets()) - {unsafe}
    monkeypatch.setenv('TEST_PASSWORD', marker)
    result = sync(local, archive, download_only=True)
    assert result['error'] and result['downloaded'] == 1 and result['uploaded'] == 0
    root = local / s.RELATIVE_ROOT / 'shared'
    assert not (root / unsafe).exists() and (root / safe).read_bytes() == archive.data[safe]
