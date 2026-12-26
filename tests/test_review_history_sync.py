import gzip
import hashlib
import json
from pathlib import Path

from org.metadatacenter import review_history_sync as s, test_history_sync as t, ui_review_board as board
from tests.test_test_history_sync import Archive


def setup(home, label, choice=None):
    t.machine(home, label)
    folder=s.root(home)
    t.save(folder/'decisions.json', {'decisions':[{'slug':'layout','title':'Layout','summary':'Keep the layout?',
        'background':'Review the current layout.', 'steps':[{'path':'ui-review/local/shot.png','title':'Screen','caption':'Reviewed layout.',
        'screen':{'app':'designer','profile':'chromium','state':'empty-1440','imageSha256':hashlib.sha256(b'png').hexdigest()}}],
        'options':[{'key':'1','label':'Keep'},{'key':'2','label':'Change'}]}]})
    if choice:
        t.save(folder/'answers.json',{'issues':{'decision/layout':{'title':'Layout','status':'option','option':choice}},'links':{}})
    s.enable(home)
    return folder


def answer(home, value):
    with s.editing(Path(home)/'.cedar/reports','decision/layout'):
        path=s.root(home)/'answers.json'
        data=t.read(path,{'issues':{},'links':{}})
        if value is None:data['issues'].pop('decision/layout',None)
        else:data['issues']['decision/layout']={'title':'Layout','status':'option','option':value}
        t.save(path,data)


def test_three_machines_share_metadata_only_and_are_idempotent(tmp_path):
    a,b,c=[tmp_path/name for name in 'abc']; archive=Archive()
    folder=setup(a,'First','1')
    (folder/'secret.png').write_bytes(b'DO NOT UPLOAD IMAGE')
    (folder/'credentials.txt').write_text('DO NOT UPLOAD SECRET')
    assert s.synchronize(a,client=archive)['uploaded']==2
    for home in (b,c):
        s.enable(home)
        assert s.synchronize(home,client=archive)['downloaded']==2
        assert t.read(s.root(home)/'answers.json')['issues']['decision/layout']['option']=='1'
        assert not list(home.rglob('*.png'))
    for raw in archive.data.values():
        text=gzip.decompress(raw)
        assert b'DO NOT UPLOAD' not in text
    for home in (a,b,c):
        result=s.synchronize(home,client=archive)
        assert result['uploaded']==result['downloaded']==result['pending']==0
        assert result['conflicts']==[]
    assert len(archive.data)==2


def test_concurrent_answers_preserved_converge_and_resolve(tmp_path):
    a,b=tmp_path/'a',tmp_path/'b'; archive=Archive()
    setup(a,'First','1'); s.synchronize(a,client=archive)
    s.enable(b); s.synchronize(b,client=archive)
    answer(a,'2'); answer(b,'3')
    s.synchronize(a,client=archive); result=s.synchronize(b,client=archive)
    s.synchronize(a,client=archive)
    assert len(result['conflicts'])==1
    assert t.read(s.root(a)/'answers.json')==t.read(s.root(b)/'answers.json')
    revisions=s.events(s.root(a)); values=[event['value'].get('option') for event in revisions.values() if event['key']=='answer/decision/layout']
    assert set(values)=={'1','2','3'}
    chosen=t.read(s.root(a)/'answers.json')['issues']['decision/layout']['option']
    answer(a,chosen)  # Confirming the displayed choice also resolves a conflict.
    assert s.synchronize(a,client=archive)['conflicts']==[]
    assert s.synchronize(b,client=archive)['conflicts']==[]
    assert len(s.events(s.root(b)))==len(revisions)+1


def test_edit_during_download_is_concurrent_not_silently_overwritten(tmp_path):
    a,b=tmp_path/'a',tmp_path/'b'; archive=Archive()
    setup(a,'First','1'); s.synchronize(a,client=archive)
    s.enable(b); s.synchronize(b,client=archive)
    answer(a,'2'); s.synchronize(a,client=archive)
    original_get=archive.get
    def receive(asset):
        answer(b,'3')
        return original_get(asset)
    archive.get=receive
    result=s.synchronize(b,client=archive)
    assert len(result['conflicts'])==1
    assert result['pending']==1


def test_offline_answers_and_deletions_retry_without_resurrection(tmp_path):
    a,b=tmp_path/'a',tmp_path/'b'; archive=Archive()
    setup(a,'First','1'); s.synchronize(a,client=archive)
    s.enable(b); s.synchronize(b,client=archive)
    archive.offline=True
    answer(a,None)
    result=s.synchronize(a,client=archive)
    assert result['error'] and result['pending']==1
    archive.offline=False
    assert s.synchronize(a,client=archive)['pending']==0
    s.synchronize(b,client=archive)
    assert 'decision/layout' not in t.read(s.root(b)/'answers.json')['issues']
    assert len(s.events(s.root(b)))==3


def test_machine_local_issue_ids_do_not_collide(tmp_path):
    a,b=tmp_path/'a',tmp_path/'b'; archive=Archive()
    for home,label,status in [(a,'First','approved'),(b,'Second','needs-fix')]:
        setup(home,label)
        t.save(s.root(home)/'answers.json',{'issues':{'designer-0001':{'title':'Finding','status':status}},
             'links':{'coordinated/same/F1':{'issue':'designer-0001','title':'Finding','app':'designer'}}})
        s.synchronize(home,client=archive)
    s.synchronize(a,client=archive)
    for home in (a,b):
        stored=t.read(s.root(home)/'answers.json')
        assert len(stored['issues'])==2
        assert len(stored['links'])==2
        assert all(v['issue'] in stored['issues'] for v in stored['links'].values())


def test_remote_decision_uses_local_state_not_foreign_path(tmp_path):
    home=tmp_path/'home'; setup(home,'Local')
    directory=home/'.cedar/reports/ui-review/own-capture'
    t.save(directory/'capture.json',{'app':'designer','profile':'chromium','provenance':{'current':True},'servedVerified':True,
        'states':[{'id':'empty-1440','screenshot':'local.png','note':'Local rendering.'}],
        'files':{'local.png':hashlib.sha256(b'png').hexdigest()}})
    t.save(directory/'coverage.json',{'scenarios':[{'id':'empty-1440','capture':'captured'}]})
    (directory/'local.png').write_bytes(b'png')
    decision,=board.decisions(home/'.cedar/reports')
    assert decision['problems']==[]
    assert decision['images'][0]['src'].endswith('own-capture/local.png')
    assert decision['images'][0]['caption']=='Reviewed layout.'
    (directory/'local.png').unlink()
    decision,=board.decisions(home/'.cedar/reports')
    assert not decision['images']
    assert 'screenshots are not synchronized' in decision['problems'][0]


def test_invalid_remote_data_cannot_replace_local_metadata(tmp_path):
    home=tmp_path/'a'; setup(home,'First','1'); archive=Archive()
    s.synchronize(home,client=archive)
    before=(s.root(home)/'answers.json').read_bytes()
    key=next(iter(archive.data));archive.data[key]=b'corrupt'
    (s.root(home)/'sharing/events'/key).write_bytes(b'corrupt')
    assert s.synchronize(home,client=archive)['error']
    assert (s.root(home)/'answers.json').read_bytes()==before


def test_download_only_does_not_upload_pending_metadata(tmp_path):
    home=tmp_path/'a'; setup(home,'First','1'); archive=Archive()
    result=s.synchronize(home,client=archive,download_only=True)
    assert result['uploaded']==0 and result['pending']==2 and archive.puts==0


def test_malformed_local_json_does_not_publish_deletions(tmp_path):
    home=tmp_path/'a'; setup(home,'First','1'); archive=Archive()
    s.synchronize(home,client=archive)
    (s.root(home)/'answers.json').write_text('{unfinished')
    puts=archive.puts
    assert s.synchronize(home,client=archive)['error']
    assert archive.puts==puts
    assert (s.root(home)/'answers.json').read_text()=='{unfinished'


def test_conflicting_decision_edits_can_be_explicitly_confirmed(tmp_path):
    a,b=tmp_path/'a',tmp_path/'b'; archive=Archive()
    setup(a,'First');s.synchronize(a,client=archive)
    s.enable(b);s.synchronize(b,client=archive)
    for home,text in [(a,'First description'),(b,'Second description')]:
        path=s.root(home)/'decisions.json'; value=t.read(path)
        value['decisions'][0]['background']=text;t.save(path,value)
    s.synchronize(a,client=archive);s.synchronize(b,client=archive);s.synchronize(a,client=archive)
    assert t.read(s.root(a)/'sharing/conflicts.json')[0]['key']=='decision/layout'
    s.resolve(a,'decision/layout')
    assert not s.synchronize(a,client=archive)['conflicts']
    assert not s.synchronize(b,client=archive)['conflicts']


def test_decision_order_preserved_and_disabled_sharing_does_no_network(tmp_path):
    home=tmp_path/'a';archive=Archive()
    assert s.synchronize(home,client=archive)=={'enabled':False,'pending':0}
    assert not home.exists()
    setup(home,'First')
    path=s.root(home)/'decisions.json';data=t.read(path)
    data['decisions'][0]['slug']='z-last-alphabetically'
    second=json.loads(json.dumps(data['decisions'][0]));second['slug']='a-first-alphabetically'
    data['decisions'].append(second);t.save(path,data)
    s.synchronize(home,client=archive)
    assert [d['slug'] for d in t.read(path)['decisions']]==['z-last-alphabetically','a-first-alphabetically']


def test_revisions_arrive_after_the_ones_they_follow(tmp_path):
    """Another machine may list the repository while a chain of edits is still being uploaded."""
    a,b=tmp_path/'a',tmp_path/'b'; archive=Archive()
    folder=setup(a,'First','1')
    for choice in ('2','3','4','5','6'):answer(a,choice)
    s.enable(b)
    put,seen=archive.put,[]
    def upload(path,data):
        put(path,data)
        seen.append(s.decode(data,path)['clock'])
        assert s.synchronize(b,client=archive)['error'] is None
    archive.put=upload
    assert s.synchronize(a,client=archive)['error'] is None
    assert seen==[1,1,2,3,4,5,6]
    assert t.read(s.root(b)/'answers.json')==t.read(folder/'answers.json')


def retained(home, key='answer/decision/layout'):
    """The one revision of a key, as its path among the retained events."""
    [asset]=[asset for asset,event in s.events(s.root(home)).items() if event['key']==key]
    return s.root(home)/'sharing/events'/asset


def test_a_damaged_revision_neither_blocks_an_answer_nor_stays_damaged(tmp_path):
    home=tmp_path/'a'; setup(home,'First','1'); archive=Archive()
    s.synchronize(home,client=archive)
    path=retained(home); original=path.read_bytes()
    for damage in (lambda:path.write_bytes(b'damaged'),path.unlink):
        damage()
        for choice in ('2','1'):answer(home,choice)
        result=s.synchronize(home,client=archive)
        assert (result['error'],result['conflicts'],result['downloaded'])==(None,[],1)
        assert path.read_bytes()==original


def test_a_damaged_revision_that_is_still_queued_is_restored_from_its_other_copy(tmp_path):
    home=tmp_path/'a'; setup(home,'First','1'); archive=Archive()
    event=retained(home); original=event.read_bytes()
    queued=s.root(home)/'sharing/outbox'/event.relative_to(s.root(home)/'sharing/events')
    archive.offline=True
    for damaged in (event,queued):
        damaged.write_bytes(b'damaged')
        assert s.synchronize(home,client=archive)['error']
        assert event.read_bytes()==queued.read_bytes()==original
    archive.offline=False
    assert s.synchronize(home,client=archive)['error'] is None
    assert len(archive.data)==2


def test_answers_applied_by_an_earlier_version_are_still_followed(tmp_path):
    """It recorded no clocks beside the revisions the local documents came from."""
    home=tmp_path/'a'; setup(home,'First','1'); archive=Archive()
    s.synchronize(home,client=archive)
    path=s.root(home)/'sharing/applied.json'
    applied=t.read(path); del applied['clocks']; t.save(path,applied)
    answer(home,'2')
    clocks=[e['clock'] for e in s.events(s.root(home)).values() if e['key']=='answer/decision/layout']
    assert sorted(clocks)==[1,2] and s.synchronize(home,client=archive)['conflicts']==[]


def test_recording_an_answer_clears_its_conflict_at_once(tmp_path):
    a,b=tmp_path/'a',tmp_path/'b'; archive=Archive()
    setup(a,'First','1'); s.synchronize(a,client=archive)
    s.enable(b); s.synchronize(b,client=archive)
    answer(a,'2'); answer(b,'3')
    s.synchronize(a,client=archive); s.synchronize(b,client=archive)
    conflicts=s.root(b)/'sharing/conflicts.json'
    assert [c['key'] for c in t.read(conflicts)]==['answer/decision/layout']
    answer(b,'2')
    assert t.read(conflicts)==[]
    # An edit of something else leaves a conflict that nobody has settled.
    s.synchronize(b,client=archive); s.synchronize(a,client=archive)
    answer(a,'4'); answer(b,'5')
    s.synchronize(a,client=archive); s.synchronize(b,client=archive)
    with s.editing(b/'.cedar/reports'):pass
    assert [c['key'] for c in t.read(conflicts)]==['answer/decision/layout']


def finding(home, status, item='coordinated/same/F1', issue='designer-0001'):
    """Answer a finding by its own identifier, as the board does. The answer is stored under the issue it is linked to."""
    with s.editing(Path(home)/'.cedar/reports',item):
        path=s.root(home)/'answers.json'; data=t.read(path,{'issues':{},'links':{}})
        issue=data['links'].get(item,{}).get('issue',issue)
        data['issues'][issue]={'title':'Finding','status':status}
        data['links'][item]={'issue':issue,'title':'Finding','app':'designer'}
        t.save(path,data)


def test_confirming_a_shown_finding_settles_the_issue_that_holds_its_answer(tmp_path):
    a,b=tmp_path/'a',tmp_path/'b'; archive=Archive()
    setup(a,'First'); finding(a,'approved'); s.synchronize(a,client=archive)
    s.enable(b); s.synchronize(b,client=archive)
    shared='machine/'+t.machine(a)['id']+'/designer-0001'
    finding(a,'needs-fix'); finding(b,'deferred','coordinated/other/F2',shared)
    s.synchronize(a,client=archive); s.synchronize(b,client=archive); [conflict]=s.synchronize(a,client=archive)['conflicts']
    assert conflict['key']=='answer/'+shared
    revisions=len(s.events(s.root(a)))
    finding(a,t.read(s.root(a)/'answers.json')['issues']['designer-0001']['status'])
    assert s.synchronize(a,client=archive)['conflicts']==[]
    assert s.synchronize(b,client=archive)['conflicts']==[]
    # One revision of the answer settles it, and nothing is recorded under the finding's own identifier.
    assert len(s.events(s.root(a)))==revisions+1
    assert not any(e['key'].startswith('answer/') and e['key'].endswith('/F1') for e in s.events(s.root(a)).values())


def test_an_unreadable_document_is_named_in_the_error(tmp_path):
    import pytest
    home=tmp_path/'a'; folder=setup(home,'First','1')
    (folder/'answers.json').write_text('{unfinished')
    with pytest.raises(ValueError,match='answers.json cannot be read'):
        with s.editing(home/'.cedar/reports','decision/layout'):raise AssertionError('edited an unreadable store')
    assert (folder/'answers.json').read_text()=='{unfinished'
