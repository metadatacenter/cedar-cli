import json
from pathlib import Path
from unittest.mock import patch

from org.metadatacenter import test_monitor as m


def test_line_reporter_requires_accounted_passes():
    lines=['[1/2] [firefox] › tests/a.ts:2:3 › first','[2/2] [firefox] › tests/a.ts:3:3 › second']
    assert m.console_tests(lines)==[]
    cases=m.console_tests(lines+['1) [firefox] › tests/a.ts:3:3 › second ───','1 passed (2s)'])
    assert [(t['name'],t['status']) for t in cases]==[('[firefox] › tests/a.ts › first','passed'),('[firefox] › tests/a.ts › second','failed')]


def test_failure_only_history_is_stable_across_python_processes():
    import os
    import subprocess
    import sys
    program = """
import json
from org.metadatacenter.test_monitor import console_tests
print(json.dumps(console_tests([f'{n}) [chromium] › test-{n}' for n in range(20)])))
"""
    outputs = [subprocess.check_output([sys.executable, '-c', program],
               env={**os.environ, 'PYTHONHASHSEED': str(seed)}) for seed in (1, 2, 3)]
    assert outputs[0] == outputs[1] == outputs[2]


def test_retry_and_duplicate_results_do_not_inflate_inventory():
    case={'name':'example','suite':'Browser','status':'failed'}
    old=m.make_run('old','cedar-workspace','2026-01-01',[case,case],origin='CLI')
    new=m.make_run('new','cedar-workspace','2026-01-02',[{**case,'status':'passed'}],retryOf='old',origin='CLI')
    report=m.summarize([new,old]);t=report['tests'][0]
    assert (t['attempts'],t['failures'],t['recovered'])==(1,1,1)
    c=report['categories'][0]
    assert c['known']==1 and c['counts']=={'passed':1}


def test_unknown_command_is_not_a_test_pass():
    report=m.summarize([m.make_run('x','cedar-workspace','2026-01-01',[],outcome='passed',origin='Build',command='npm test')])
    assert report['tests']==[]
    assert report['categories'][0]['unavailable']==1
    assert report['categories'][0]['counts']=={}


def test_junit_retention_survives_workspace_removal(tmp_path):
    workspace=tmp_path/'scratch';workspace.mkdir()
    xml=workspace/'TEST-example.xml'
    xml.write_text('<testsuite><testcase classname="Example" name="fails"><failure>bad value</failure></testcase><testcase classname="Example" name="skips"><skipped/></testcase></testsuite>')
    with patch('org.metadatacenter.reactor_evidence.source_identity',return_value={'revision':'abc'}):
        m.retain_command(tmp_path,'cedar-artifact-server',workspace,'mvn test',[],1,0)
        m.retain_command(tmp_path,'cedar-artifact-server',workspace,'mvn test',[],0,xml.stat().st_mtime+1)
    xml.unlink()
    runs,_=m.load_runs(tmp_path,tmp_path/'.cedar/reports',tmp_path/'ci')
    assert len(runs)==2
    assert sorted(len(r['tests']) for r in runs)==[0,2]
    assert any(t['message']=='bad value' for r in runs for t in r['tests'])


def test_ci_repeated_commit_runs_are_preserved(tmp_path):
    ci=tmp_path/'ci'
    for n in range(2):
        d=ci/'runs'/str(n);d.mkdir(parents=True)
        (d/'test-monitor-record.json').write_text(json.dumps({'repository':'cedar-artifact-server','revision':'same','runDirectory':str(d),'startedAt':f'2026-01-0{n+1}','jobs':[]}))
    runs,_=m.load_runs(tmp_path,tmp_path/'reports',ci)
    assert len(runs)==2


def test_structured_playwright_keeps_attempts_and_projects(tmp_path):
    p=tmp_path/'cedar-playwright-1.json'
    p.write_text(json.dumps({'suites':[{'specs':[{'title':'same title','file':'tests/edit.spec.ts','tests':[{'projectName':'firefox','results':[{'status':'failed','retry':0},{'status':'passed','retry':1}]},{'projectName':'chromium','results':[{'status':'skipped','retry':0}]}]}]}]}))
    cases=m.structured([p]);assert len(cases)==3
    report=m.summarize([m.make_run('r','cedar-workspace','2026-01-01',cases,origin='CLI')])
    t=next(t for t in report['tests'] if 'firefox' in t['name'])
    assert (t['failures'],t['attempts'],t['recovered'])==(1,1,1)
    assert len(report['tests'])==2


def test_step_collection_keeps_overwritten_reports(tmp_path):
    workspace=tmp_path/'workspace';workspace.mkdir()
    p=workspace/'TEST-vitest.xml';p.write_text('<testsuite><testcase classname="test/a.ts" name="same"/></testsuite>')
    destination=tmp_path/'retained'
    assert m.collect_reports(workspace,destination/'first',0)==1
    p.write_text('<testsuite><testcase classname="test/a.ts" name="same"><failure>bad</failure></testcase></testsuite>')
    assert m.collect_reports(workspace,destination/'second',0)==1
    assert m.structured(m.report_files(destination/'first'))[0]['status']=='passed'
    assert m.structured(m.report_files(destination/'second'))[0]['status']=='failed'
    assert m.structured(m.report_files(destination/'first'))[0]['suite']=='Vitest'


def test_node_nested_suites_have_distinct_stable_names(tmp_path):
    p=tmp_path/'TEST-node.xml'
    p.write_text('<testsuites><testsuite name="first"><testcase name="same" classname="test" file="/tmp/copy/cedar-workspace/test/a.mjs"/></testsuite><testsuite name="second"><testcase name="same" classname="test" file="/tmp/copy/cedar-workspace/test/a.mjs"/></testsuite></testsuites>')
    cases=m.structured([p])
    assert [t['name'] for t in cases]==['test/a.mjs · first › same','test/a.mjs · second › same']


def test_playwright_nested_suites_are_not_merged(tmp_path):
    p=tmp_path/'cedar-playwright-nested.json'
    def group(title):
        return {'title':title,'file':'a.spec.ts','specs':[{'title':'same','file':'a.spec.ts','tests':[{'projectName':'webkit','results':[{'status':'passed'}]}]}]}
    p.write_text(json.dumps({'suites':[{'title':'a.spec.ts','file':'a.spec.ts','suites':[group('one'),group('two')]}]}))
    assert [t['name'] for t in m.structured([p])]==['[webkit] › a.spec.ts › one › same','[webkit] › a.spec.ts › two › same']


def test_unicode_validation_case_roundtrips_through_history(tmp_path):
    workspace=tmp_path/'workspace';workspace.mkdir()
    case={'name':'reject lone surrogate \ud800','suite':'Jest','status':'passed'}
    (workspace/'cedar-cases-jest.jsonl').write_text(json.dumps(case)+'\n')
    with patch('org.metadatacenter.reactor_evidence.source_identity',return_value={}):
        m.retain_command(tmp_path,'cedar-model-typescript-library',workspace,'npm test',[],0,0)
    report=m.inventory(tmp_path,tmp_path/'.cedar/reports',tmp_path/'ci')
    assert report['tests'][0]['name']==case['name']
    assert json.loads(json.dumps(report))['tests'][0]['name']==case['name']


def test_repeats_keep_a_failure_without_counting_one_test_twice():
    case={'name':'same','suite':'Vitest','status':'passed','repeat':0,'retry':0}
    cases=[case,{**case,'repeat':1,'status':'failed'}, {**case,'repeat':1,'retry':1}]
    report=m.summarize([m.make_run('r','cedar-workspace','2026-01-01',cases,origin='CLI')])
    t=report['tests'][0]
    assert (t['failures'],t['attempts'],t['recovered'])==(1,1,1)
    assert len(t['latest']['attemptRecords'])==3
    assert report['categories'][0]['counts']=={'failed':1}


def test_native_checks_keep_partial_failures_and_history(tmp_path):
    directory=tmp_path/'cedar-development/ops/e2e/reports/smoke-gate';directory.mkdir(parents=True)
    for number,status in enumerate(('failed','passed')):
        (directory/f'rest-smoke-abc-{number}.json').write_text(json.dumps({'startedAt':f'2026-01-0{number+1}', 'verdict':'PASS' if number else 'FAIL', 'checks':[{'suite':'folders','section':'delete','name':'same','status':status}]}))
    (directory/'search-smoke-abc-1.json').write_text(json.dumps({'startedAt':'2026-01-02','status':'FAIL','checks':[{'id':'access/reader','status':'fail','elapsedMs':13}]}))
    report=m.inventory(tmp_path,tmp_path/'reports',tmp_path/'ci')
    assert len(report['tests'])==2
    rest=next(t for t in report['tests'] if t['suite']=='REST checks · folders')
    assert rest['failures']==1 and rest['attempts']==2
    assert next(t for t in report['tests'] if t['suite']=='Search checks')['latest']['seconds']==.013


def test_ci_artifact_copy_does_not_repeat_step_observation(tmp_path):
    ci=tmp_path/'ci';d=ci/'runs'/'1';artifacts=d/'artifacts'
    step=artifacts/'structured-tests'/'linux'/'step';step.mkdir(parents=True)
    xml='<testsuite><testcase classname="A" name="fails"><failure message="bad"/></testcase></testsuite>'
    (step/'TEST-A.xml').write_text(xml);(artifacts/'TEST-A.xml').write_text(xml)
    (d/'test-monitor-record.json').write_text(json.dumps({'repository':'cedar-artifact-server','revision':'abc','runDirectory':str(d),'startedAt':'2026-01-01','jobs':[]}))
    report=m.inventory(tmp_path,tmp_path/'reports',ci)
    assert len(report['tests'])==1
    assert report['tests'][0]['attempts']==1
    assert report['tests'][0]['latest']['message']=='bad'


def test_maven_aggregator_retains_sibling_results(tmp_path):
    aggregator=tmp_path/'cedar-project';aggregator.mkdir()
    member=tmp_path/'cedar-artifact-server';member.mkdir()
    (aggregator/'pom.xml').write_text('<project><profiles><profile><id>libraries</id><modules><module>../cedar-artifact-server</module></modules></profile></profiles></project>')
    (member/'TEST-example.xml').write_text('<testsuite><testcase classname="Example" name="fails"><failure>bad</failure></testcase></testsuite>')
    with patch('org.metadatacenter.reactor_evidence.source_identity',return_value={}):
        m.retain_command(tmp_path,'cedar-project',aggregator,'./mvnw clean install -Plibraries',[],1,0)
    runs,_=m.load_runs(tmp_path,tmp_path/'.cedar/reports',tmp_path/'ci')
    assert [(r['repository'],len(r['tests'])) for r in runs]==[('cedar-artifact-server',1)]


def test_targeted_run_does_not_erase_other_known_tests_from_category_totals():
    first={'name':'first','suite':'Browser tests','status':'failed'}
    second={**first,'name':'second','status':'passed'}
    report=m.summarize([m.make_run('new','cedar-workspace','2026-01-02',[second],origin='CLI'),
                        m.make_run('old','cedar-workspace','2026-01-01',[first,second],origin='CLI')])
    assert report['categories'][0]['known']==2
    assert report['categories'][0]['counts']=={'passed':1,'failed':1}
    assert report['suites'][0]['counts']=={'passed':1}


def test_failure_bundle_is_not_another_execution_of_retained_reports(tmp_path):
    workspace=tmp_path/'cedar-workspace';workspace.mkdir()
    xml='<testsuite><testcase classname="A" name="fails"><failure>bad</failure></testcase></testsuite>'
    (workspace/'TEST-node.xml').write_text(xml)
    with patch('org.metadatacenter.reactor_evidence.source_identity',return_value={}):
        m.retain_command(tmp_path,'cedar-workspace',workspace,'npm test',[],1,0)
    bundle=tmp_path/'.cedar/build-reports/failures/one';bundle.mkdir(parents=True)
    (bundle/'manifest.json').write_text(json.dumps({'workspace':str(workspace),'createdAt':'2026-01-01'}))
    (bundle/'TEST-node.xml').write_text(xml)
    report=m.inventory(tmp_path,tmp_path/'.cedar/reports',tmp_path/'ci')
    assert len(report['runs'])==1
    assert report['tests'][0]['failures']==1


def test_flake_hunt_iterations_remain_separate_executions(tmp_path):
    import os
    workspace=tmp_path/'cedar-workspace';workspace.mkdir()
    for n,status in enumerate(('failed','passed','failed')):
        p=workspace/f'cedar-cases-vitest-{n}.jsonl'
        p.write_text(json.dumps({'suite':'Vitest','name':'example','status':status})+'\n')
        os.utime(p,(n+1,n+1))
    with patch('org.metadatacenter.reactor_evidence.source_identity',return_value={}):
        m.retain_command(tmp_path,'cedar-workspace',workspace,'npm run flake-hunt',[],1,0)
    report=m.inventory(tmp_path,tmp_path/'.cedar/reports',tmp_path/'ci')
    assert len(report['runs'])==3
    assert report['tests'][0]['attempts']==3
    assert report['tests'][0]['failures']==2
    assert [t['status'] for t in report['tests'][0]['history']]==['failed','passed','failed']


def test_jsonl_names_with_unicode_separators_are_not_split(tmp_path):
    names=['reject '+separator+' in an identifier' for separator in ('\u0085','\u2028','\u2029')]
    p=tmp_path/'cedar-cases-jest.jsonl'
    p.write_text(''.join(json.dumps({'name':name,'suite':'Jest','status':'passed'},ensure_ascii=False)+'\n' for name in names))
    assert [t['name'] for t in m.structured([p])]==names


def test_ember_browser_upgrade_keeps_test_identity(tmp_path):
    names=[]
    for version in ('157.0','158.0'):
        p=tmp_path/f'TEST-testem-{version}.xml'
        p.write_text(f'<testsuite><testcase classname="Chrome {version}" name="editor renders"/></testsuite>')
        names.append(m.structured([p])[0]['name'])
    assert names==['Chrome · editor renders']*2


def test_a_sub_repository_and_its_checkout_share_one_test_history():
    """A reactor build records cedar-openview-src; local CI and failure bundles record cedar-openview."""
    case = lambda status: [{'name': '[firefox] › a.spec.mjs › check', 'suite': 'Browser tests', 'status': status}]
    failed = m.make_run('bundle', 'cedar-openview', '2026-11-12', case('failed'), outcome='failed', origin='Historical failure bundle')
    passed = m.make_run('reactor', 'cedar-openview-src', '2026-12-02', case('passed'), outcome='passed', origin='CLI execution')
    tests = m.summarize([passed, failed])['tests']
    assert [(t['repository'], t['latest']['status'], t['attempts']) for t in tests] == [('cedar-openview', 'passed', 2)]


def _suite_run(identifier, when, names, outcome='passed', origin='CLI execution', status='passed'):
    return m.make_run(identifier, 'cedar-openview', when,
                      [{'name': n, 'suite': 'Browser tests', 'status': status} for n in names],
                      outcome=outcome, origin=origin)


def test_a_later_complete_passing_run_without_a_test_supersedes_it():
    """A renamed configuration's old failures stop reading as current failures."""
    names = [f'[firefox] › a.spec.mjs › check {n}' for n in range(10)]
    old = _suite_run('bundle', '2026-11-12T19:00:00+00:00', ['[firefox-accessibility] › tests/a.spec.mjs › check 0'],
                     outcome='failed', origin='Historical failure bundle', status='failed')
    full = _suite_run('full', '2026-12-02T06:00:00+00:00', names)
    tests = {t['name']: t for t in m.summarize([full, old])['tests']}
    retired = tests['[firefox-accessibility] › tests/a.spec.mjs › check 0']
    assert retired['supersededBy'] == {'run': 'full', 'at': '2026-12-02T06:00:00+00:00'}
    assert all(tests[n]['supersededBy'] is None for n in names)


def test_a_partial_or_failing_later_run_does_not_supersede_a_failure():
    names = [f'[firefox] › a.spec.mjs › check {n}' for n in range(10)]
    full = _suite_run('full', '2026-12-01T06:00:00+00:00', names + ['[firefox] › a.spec.mjs › fails'])
    failure = _suite_run('failure', '2026-12-01T08:00:00+00:00', ['[firefox] › a.spec.mjs › fails'],
                         outcome='failed', status='failed')
    partial = _suite_run('partial', '2026-12-01T09:00:00+00:00', names[:2])
    broken = _suite_run('broken', '2026-12-01T10:00:00+00:00', names, outcome='failed')
    report = m.summarize([broken, partial, failure, full])
    failing = next(t for t in report['tests'] if t['name'].endswith('fails'))
    assert failing['supersededBy'] is None and failing['latest']['status'] == 'failed'
    frontend = next(c for c in report['categories'] if c['name'] == 'Frontend')
    assert frontend['counts']['failed'] == 1


def test_a_superseded_failure_leaves_the_category_failure_count():
    old = _suite_run('old', '2026-11-12T19:00:00+00:00', ['gone'], outcome='failed', status='failed')
    full = _suite_run('full', '2026-12-02T06:00:00+00:00', ['kept'])
    frontend = next(c for c in m.summarize([full, old])['categories'] if c['name'] == 'Frontend')
    assert frontend['known'] == 2 and frontend['counts'] == {'passed': 1}


def test_equal_failure_counts_list_the_most_recent_failure_first():
    def run(identifier, when, failing):
        return m.make_run(identifier, 'cedar-workspace', when,
                          [{'name': n, 'suite': 'Browser tests', 'status': 'failed' if n in failing else 'passed'}
                           for n in ('a-old', 'b-old', 'z-recent')], outcome='failed' if failing else 'passed')
    runs = [run('5', '2026-12-05T00:00:00+00:00', ()), run('4', '2026-12-04T00:00:00+00:00', ('z-recent',)),
            run('3', '2026-12-03T00:00:00+00:00', ('z-recent',)), run('2', '2026-12-02T00:00:00+00:00', ('b-old',)),
            run('1', '2026-12-01T00:00:00+00:00', ('a-old', 'b-old')), run('0', '2026-11-30T00:00:00+00:00', ('a-old',))]
    assert [t['name'] for t in m.summarize(runs)['tests']] == ['z-recent', 'b-old', 'a-old']


def _java_run(identifier, when, statuses, suite='Java unit', outcome='passed', **extra):
    return m.make_run(identifier, 'cedar-artifact-server', when,
                      [{'name': n, 'suite': suite, 'status': s} for n, s in statuses.items()],
                      outcome=outcome, origin='CLI execution', **extra)


def test_a_java_run_is_labelled_from_the_tags_in_its_sources(tmp_path):
    member = tmp_path/'cedar-artifact-server'
    sources, reports = member/'src/test/java/org/example', member/'target/surefire-reports'
    sources.mkdir(parents=True); reports.mkdir(parents=True)
    (sources/'RoutesTest.java').write_text('package org.example;\n@Tag("integration")\nclass RoutesTest {\n  @Test void answers() {}\n}\n')
    (sources/'SumTest.java').write_text('package org.example;\nclass SumTest {\n  @Test void adds() {}\n}\n')
    for name in ('RoutesTest', 'RoutesTest$Refusals', 'SumTest'):
        (reports/f'TEST-org.example.{name}.xml').write_text(
            f'<testsuite><testcase classname="org.example.{name}" name="works"/></testsuite>')
    with patch('org.metadatacenter.reactor_evidence.source_identity', return_value={}):
        m.retain_command(tmp_path, member.name, member, './mvnw verify', [], 0, 0)
    [run], _ = m.load_runs(tmp_path, tmp_path/'.cedar/reports', tmp_path/'ci')
    assert run['labelledFromTags'] is True
    assert {t['name']: t['suite'] for t in run['tests']} == {
        'org.example.RoutesTest · works': 'Java integration',
        'org.example.RoutesTest$Refusals · works': 'Java integration',
        'org.example.SumTest · works': 'Java unit'}


def test_an_integration_test_keeps_one_history_across_the_label_change():
    routes, total = 'org.example.RoutesTest$Refusals · works', 'org.example.SumTest · adds'
    old = _java_run('old', '2026-12-01T00:00:00+00:00', {routes: 'failed', total: 'passed'}, outcome='failed')
    new = _java_run('new', '2026-12-02T00:00:00+00:00', {total: 'passed'}, labelledFromTags=True)
    new['tests'].append({'name': routes, 'suite': 'Java integration', 'status': 'passed'})
    ci = _java_run('ci', '2026-12-03T00:00:00+00:00', {routes: 'passed'}, suite='Java unit [test]')
    report = m.summarize([ci, new, old])
    assert {(t['suite'], t['name'], t['latest']['status'], t['attempts'], t['failures']) for t in report['tests']} == {
        ('Java integration', routes, 'passed', 2, 1), ('Java unit', total, 'passed', 2, 0),
        ('Java integration [test]', routes, 'passed', 1, 0)}
    assert old['tests'][0]['suite'] == 'Java unit'  # Retained evidence is projected, never rewritten.


def test_the_newest_run_labelled_from_sources_decides_a_class():
    name = 'org.example.RoutesTest · works'
    tagged = _java_run('tagged', '2026-12-01T00:00:00+00:00', {name: 'passed'}, suite='Java integration', labelledFromTags=True)
    untagged = _java_run('untagged', '2026-12-02T00:00:00+00:00', {name: 'passed'}, labelledFromTags=True)
    assert [(t['suite'], t['attempts']) for t in m.summarize([untagged, tagged])['tests']] == [('Java unit', 2)]


def test_a_failsafe_class_is_integration_without_a_tagged_run():
    name = 'org.example.SearchIT · finds'
    run = _java_run('it', '2026-12-01T00:00:00+00:00', {name: 'passed'}, suite='Java integration')
    assert [t['suite'] for t in m.summarize([run])['tests']] == ['Java integration']


def test_passing_runs_of_one_size_at_one_moment_are_ordered():
    """Two machines, or two steps of one CI run, can record equal runs in the same second."""
    runs = [_suite_run(identifier, '2026-12-01T06:00:00+00:00', ['kept']) for identifier in ('one', 'two')]
    old = _suite_run('old', '2026-11-12T19:00:00+00:00', ['gone'], outcome='failed', status='failed')
    tests = {t['name']: t for t in m.summarize([*runs, old])['tests']}
    assert tests['gone']['supersededBy']['run'] in ('one', 'two')
    assert tests['kept']['supersededBy'] is None


def test_complete_runs_match_their_definition():
    """The window slides, so it is compared with the definition read literally over many sizes and times."""
    import random
    from datetime import datetime, timedelta, timezone
    generator, start = random.Random(7), datetime(2026, 11, 1, tzinfo=timezone.utc)
    for _ in range(200):
        sizes = [(start + timedelta(hours=generator.randrange(0, 24 * 21, 12)), generator.randrange(1, 40), {'run': n})
                 for n in range(generator.randrange(1, 30))]
        expected = []
        for moment, count, run in sorted(sizes, key=lambda size: size[:2]):
            largest = max(n for at, n, _ in sizes if moment - m.COMPLETE_WINDOW <= at <= moment)
            if count >= m.COMPLETE_SHARE * largest:
                expected.append((moment, run))
        assert m.complete_runs([*sizes, (None, 99, {'run': 'undated'})]) == expected


def test_local_ci_runs_are_read_through_a_linked_root(tmp_path):
    """macOS reaches /tmp through a link, so a root given that way is not the path its runs resolve to."""
    real = tmp_path/'real'
    step = real/'runs/1/artifacts/structured-tests/linux/step'
    step.mkdir(parents=True)
    (tmp_path/'link').symlink_to(real)
    ci = tmp_path/'link'
    (step/'TEST-A.xml').write_text('<testsuite><testcase classname="A" name="works"/></testsuite>')
    (real/'runs/1/test-monitor-record.json').write_text(json.dumps({
        'repository': 'cedar-artifact-server', 'runDirectory': str(ci/'runs/1'), 'startedAt': '2026-01-01', 'jobs': []}))
    runs, warnings = m.load_runs(tmp_path, tmp_path/'reports', ci)
    assert (len(runs), warnings) == (2, [])
    direct, _ = m.load_runs(tmp_path, tmp_path/'reports', real)
    assert [r['id'] for r in direct] == [r['id'] for r in runs]


def test_a_job_named_like_a_skipped_directory_keeps_its_results(tmp_path):
    directory = tmp_path/'ci/runs/1'
    for job in ('coverage', 'dist'):
        step = directory/'artifacts/structured-tests'/job/'step'
        step.mkdir(parents=True)
        (step/'TEST-A.xml').write_text(f'<testsuite><testcase classname="A" name="{job}"/></testsuite>')
        (step/'step.json').write_text(json.dumps({'name': 'Test', 'exitCode': 0}))
    (directory/'test-monitor-record.json').write_text(json.dumps({
        'repository': 'cedar-artifact-server', 'runDirectory': str(directory), 'startedAt': '2026-01-01', 'jobs': []}))
    runs, _ = m.load_runs(tmp_path, tmp_path/'reports', tmp_path/'ci')
    assert sorted((r['outcome'], t['suite']) for r in runs for t in r['tests']) == [
        ('passed', 'Java unit [coverage]'), ('passed', 'Java unit [dist]')]


def test_one_malformed_record_of_any_kind_costs_only_itself(tmp_path):
    e2e, builds = tmp_path/'cedar-development/ops/e2e/reports', tmp_path/'.cedar/build-reports'
    ci, demo = tmp_path/'ci', tmp_path/'.cedar/cee-demos/runs/one/structured-tests/react/step'
    (tmp_path/'reports/test-monitor/runs').mkdir(parents=True)
    case = {'name': 'works', 'suite': 'Vitest', 'status': 'passed'}
    good = m.make_run('good', 'cedar-workspace', '2026-12-01', [case], origin='CLI', outcome='passed')
    bad = {
        tmp_path/'reports/test-monitor/runs/no-date.json': {**good, 'id': 'undated', 'at': None},
        tmp_path/'reports/test-monitor/runs/no-status.json': {**good, 'id': 'case', 'tests': [{'name': 'x', 'suite': 'y'}]},
        tmp_path/'reports/test-monitor/runs/text-retry.json': {**good, 'id': 'retry', 'tests': [{**case, 'retry': '<b>'}]},
        e2e/'journey-history/a.json': {'units': []}, e2e/'journey-history/b.json': {'id': 'b', 'startedAt': '2026-12-01', 'units': ['x']},
        e2e/'smoke-gate/rest-smoke-a-1.json': {'checks': [None]}, e2e/'smoke-gate/search-smoke-a-1.json': {'checks': [{'id': 'x', 'elapsedMs': None}]},
        demo/'test-monitor-record.json': {}, ci/'evidence/repo/sha.json': {'runDirectory': str(ci/'runs/1'), 'jobs': [3]},
        ci/'evidence/repo/list.json': {'runDirectory': ['x']},
        builds/'failures/one/manifest.json': {'workspace': 7}, builds/'build.json': {'commands': ['npm test']}}
    for path, value in bad.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
    (tmp_path/'reports/test-monitor/runs/good.json').write_text(json.dumps(good))
    (ci/'runs/1').mkdir(parents=True)
    # The commit's record is malformed, and the run's own record of the same execution is not.
    (ci/'runs/1/test-monitor-record.json').write_text(json.dumps({
        'repository': 'cedar-artifact-server', 'runDirectory': str(ci/'runs/1'), 'startedAt': '2026-12-02', 'jobs': []}))
    runs, warnings = m.load_runs(tmp_path, tmp_path/'reports', ci)
    assert [r['repository'] for r in runs] == ['cedar-artifact-server', 'cedar-workspace']
    assert sorted(w.rsplit(': ', 1)[1] for w in warnings) == sorted(f'{p.parent.name}/{p.name}' for p in bad)


def test_a_malformed_playwright_result_keeps_the_others(tmp_path):
    good = {'title': 'works', 'file': 'a.spec.ts', 'tests': [{'projectName': 'webkit', 'results': [{'status': 'passed'}]}]}
    report = tmp_path/'cedar-playwright-1.json'
    report.write_text(json.dumps({'suites': [None, {'specs': [{'file': 'untitled.spec.ts', 'tests': [{}]}, 'x', good], 'suites': 7}]}))
    assert [t['name'] for t in m.structured([report])] == ['[webkit] › a.spec.ts › works']


def test_a_java_class_named_after_another_runner_stays_a_java_test(tmp_path):
    report = tmp_path/'TEST-org.example.pytest.vitestAdapterTest.xml'
    report.write_text('<testsuite><testcase classname="org.example.pytest.vitestAdapterTest" name="works"/></testsuite>')
    assert [t['suite'] for t in m.structured([report])] == ['Java unit']


def test_a_recovered_journey_is_counted_once_its_machine_is_attributed(tmp_path):
    from org.metadatacenter import test_history_sync as sharing
    history = tmp_path/'cedar-development/ops/e2e/reports/journey-history'
    history.mkdir(parents=True)
    for identifier, day, outcome, extra in (('first', '01', 'fail', {}), ('second', '02', 'pass', {'retryOf': 'first'})):
        (history/(identifier+'.json')).write_text(json.dumps({
            'id': identifier, 'startedAt': '2026-12-'+day, 'verdict': outcome.upper(), 'units': [{'name': 'share', 'outcome': outcome}], **extra}))
    runs, _ = m.load_runs(tmp_path, tmp_path/'reports', tmp_path/'ci')
    host = {'id': 'a'*32, 'label': 'Desk'}
    attributed = [sharing.attributed(run, host) for run in runs]
    # An earlier version shared the retried journey without its prefix.
    legacy = [{**run, 'retryOf': run['retryOf'].replace('journey:', '')} if run.get('retryOf') else run for run in attributed]
    for shown in (runs, attributed, legacy):
        [test] = m.summarize(shown)['tests']
        assert (test['recovered'], test['attempts'], test['failures']) == (1, 1, 1)
