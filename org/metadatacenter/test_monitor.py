"""Read-only test evidence adapters and immutable CLI test observations.

Missing per-test records are never interpreted as passing tests. Test identities include
repository, suite and browser/configuration. Retries do not replace their first attempt.
"""
from collections import Counter, defaultdict
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import uuid
import xml.etree.ElementTree as ET

CATEGORIES = ('Frontend', 'Backend', 'End-to-end', 'CLI & tooling')
ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
SKIP = {'node_modules', '.git', '.venv', 'coverage', 'dist', '.angular'}
_input_tracker = ContextVar('test_evidence_inputs', default=None)


def _watch_input(path):
    tracker = _input_tracker.get()
    if tracker is not None:
        tracker.watch(Path(path))


def _glob(root, pattern):
    tracker = _input_tracker.get()
    if tracker is not None:
        tracker.watch_glob(Path(root), pattern)
    return Path(root).glob(pattern)


def _text(path):
    _watch_input(path)
    return Path(path).read_text(errors='replace')


def _bytes(path):
    _watch_input(path)
    return Path(path).read_bytes()


def read(path):
    try:
        _watch_input(path)
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def stamp(path):
    _watch_input(path)
    return datetime.fromtimestamp(Path(path).stat().st_mtime, timezone.utc).isoformat()


def category(repo):
    if any(s in repo for s in ('cli', 'development', 'design-tokens')):
        return 'CLI & tooling'
    if any(s in repo for s in ('editor', 'designer', 'workspace', 'openview', 'term-picker', 'typescript', 'frontend', 'monitoring', 'bridging', 'component-demo')):
        return 'Frontend'
    return 'Backend'


def checkout(repo):
    """The Git checkout a registered sub-repository lives in, so its tests keep one identity.

    A reactor build names the sub-repository it builds, such as cedar-openview-src, while local
    CI and failure bundles name the checkout. Both record the same tests.
    """
    global _CHECKOUTS
    if _CHECKOUTS is None:
        try:
            from org.metadatacenter.config.ReposFactory import ReposFactory
            _CHECKOUTS = {sub.name: top.name for top in ReposFactory.build_repos().get_list_top() for sub in top.sub_repos}
        except Exception:
            _CHECKOUTS = {}
    return _CHECKOUTS.get(repo, repo)


_CHECKOUTS = None


def digest(value):
    return hashlib.sha256(value.encode('utf-8', errors='surrogatepass')).hexdigest()[:24]


def clean(text):
    text = ANSI.sub('', str(text))
    return re.sub(r'(?i)(authorization:|bearer\s+|api[_-]?key[=:]\s*|password[=:]\s*)\S+', r'\1[redacted]', text)[:12000]


def xml_files(root):
    root = Path(root)
    if not root.is_dir():
        return
    for directory, children, files in os.walk(root, followlinks=False):
        children[:] = [n for n in children if n not in SKIP and not (Path(directory)/n).is_symlink()]
        for name in files:
            p = Path(directory)/name
            if name.startswith('TEST-') and name.endswith('.xml') and not p.is_symlink():
                yield p


def junit(paths):
    result = []
    for path in paths:
        _watch_input(path)
        try:
            if path.stat().st_size > 20_000_000:
                continue
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError):
            continue
        lane = 'Java integration' if 'failsafe-reports' in path.parts else next((label for token,label in [('vitest','Vitest'),('TEST-node','Node tests'),('pytest','Python pytest'),('testem','Ember tests')] if token in path.name), 'Java unit')
        def cases(node, parents=()):
            for child in node:
                if child.tag=='testcase':yield child,parents
                else:yield from cases(child,parents+((child.get('name',''),) if child.tag=='testsuite' else ()))
        for case,parents in cases(root):
            failure = case.find('failure')
            if failure is None:
                failure = case.find('error')
            status = 'failed' if failure is not None else 'skipped' if case.find('skipped') is not None else 'passed'
            file = case.get('file','')
            if file:
                parts=Path(file).parts
                anchors=[n for n,x in enumerate(parts) if x=='workspace' or x.startswith('cedar-')]
                if anchors:file='/'.join(parts[anchors[-1]+1:])
                elif Path(file).is_absolute():
                    try:file=Path(file).relative_to(path.parent.parent).as_posix()
                    except ValueError:file=Path(file).name
            owner = file or case.get('classname','')
            if lane == 'Ember tests':
                owner = re.sub(r'\s+\d+(?:\.\d+)+(?:\s.*)?$', '', owner)
            name = owner + ' · ' + (' › '.join((*parents,case.get('name',''))) if lane=='Node tests' else case.get('name',''))
            result.append({'name': name, 'suite': lane, 'status': status,
                           'seconds': case.get('time'), 'message': clean(''.join(failure.itertext()) or failure.get('message','')) if failure is not None else ''})
    return result


JAVA_UNIT, JAVA_INTEGRATION = 'Java unit', 'Java integration'


def java_class(test):
    """The top-level class of a Java result, or None for a result of another runner."""
    if not test['suite'].startswith((JAVA_UNIT, JAVA_INTEGRATION)):
        return None
    return test['name'].split(' · ', 1)[0].split('$', 1)[0]


def label_tagged_classes(tests, root):
    """Surefire runs tagged and untagged classes together, so only the sources tell them apart."""
    from org.metadatacenter.util.IntegrationTags import tagged_classes
    tagged = tagged_classes(root)
    for test in tests:
        if test['suite'] == JAVA_UNIT and java_class(test) in tagged:
            test['suite'] = JAVA_INTEGRATION


def java_labels(runs):
    """Each Java class's label in its newest run that was labelled from the sources."""
    labels = {}
    for run in sorted((r for r in runs if r.get('labelledFromTags')), key=lambda r: r['at'], reverse=True):
        for test in run['tests']:
            owner = java_class(test)
            if owner:
                labels.setdefault(owner, JAVA_INTEGRATION if test['suite'].startswith(JAVA_INTEGRATION) else JAVA_UNIT)
    return labels


def relabel(test, labels):
    """Keep one history for a class whose earlier runs were recorded without reading its tag."""
    owner = java_class(test)
    if owner not in labels:
        return test
    current = JAVA_INTEGRATION if test['suite'].startswith(JAVA_INTEGRATION) else JAVA_UNIT
    if current == labels[owner]:
        return test
    return {**test, 'suite': labels[owner] + test['suite'][len(current):]}


def report_files(root):
    """Allowlisted report formats, without walking dependencies or following links."""
    _watch_input(root)
    for directory, children, files in os.walk(root, followlinks=False):
        _watch_input(directory)
        children[:] = [n for n in children if n not in SKIP and not (Path(directory)/n).is_symlink()]
        for name in files:
            p=Path(directory)/name
            if not p.is_symlink() and (name.startswith('TEST-') and name.endswith('.xml') or
                    name.startswith('cedar-playwright-') and name.endswith('.json') or
                    name.startswith('cedar-cases-') and name.endswith('.jsonl')):
                yield p


def structured(paths):
    tests=[]
    for p in paths:
        if p.suffix=='.xml':
            tests.extend(junit([p]))
        elif p.suffix=='.jsonl':
            # JSONL is delimited by LF. Unicode line separators are legal inside
            # JSON strings and appear literally in JavaScript reporter output.
            for line in _text(p).split('\n'):
                try:
                    t=json.loads(line)
                    if t.get('status') in ('passed','failed','skipped','not run') and isinstance(t.get('name'),str) and isinstance(t.get('suite'),str):
                        tests.append({**t,'message':clean(t.get('message',''))})
                except (ValueError,AttributeError):
                    continue
        else:
            document=read(p)
            if not isinstance(document,dict):continue
            def visit(suites, parents=()):
                for suite in suites:
                    title=suite.get('title','')
                    nested=parents+((title,) if title and title not in (suite.get('file'),Path(suite.get('file','')).name) else ())
                    for spec in suite.get('specs',[]):
                        for test in spec.get('tests',[]):
                            name='['+test.get('projectName','default')+'] › '+spec.get('file','')+' › '+' › '.join((*nested,spec['title']))
                            for result in test.get('results',[]) or [{'status':'interrupted'}]:
                                status={'passed':'passed','failed':'failed','timedOut':'failed','skipped':'skipped','interrupted':'not run'}.get(result.get('status'),'not run')
                                tests.append({'name':name,'suite':'Browser tests','status':status,
                                              'retry':result.get('retry',0), 'seconds':result.get('duration',0)/1000,
                                              'message':clean('\n'.join(e.get('message','') for e in result.get('errors',[])))})
                    visit(suite.get('suites',[]),nested)
            visit(document.get('suites',[]))
    return tests


def report_groups(paths):
    """An invocation can run several suites or loop a flaky suite. Keep those executions apart.

    Surefire emits one XML per class, so Java's files belong to one Maven execution.
    Other reporters emit one file per runner invocation, including every flake-hunt iteration.
    """
    java = []
    for path in paths:
        if path.suffix=='.xml' and not path.name.startswith(('TEST-node','TEST-pytest','TEST-vitest','TEST-testem')):
            java.append(path)
        else:
            yield [path]
    if java:
        yield java


def collect_reports(workspace, destination, since, container=None):
    """Copy each step's reports before the next step can overwrite them or remove its container."""
    import shutil
    destination=Path(destination)
    if container is None:
        paths=[p for p in report_files(workspace) if p.stat().st_mtime>=since]
        for p in paths:
            target=destination/p.relative_to(workspace)
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(p,target)
        return len(paths)
    # GNU find in the managed Linux runner; no shell interpolation of paths.
    args=['find',str(workspace),'(', '-name','node_modules','-o','-name','.git','-o','-name','.venv',')','-prune','-o','-type','f','-newermt','@'+str(since),'(', '-name','TEST-*.xml','-o','-name','cedar-playwright-*.json','-o','-name','cedar-cases-*.jsonl',')','-print0']
    result=container.run(args)
    if result.returncode:raise OSError('Could not enumerate structured test reports')
    names=result.stdout.split('\0')
    count=0
    for name in names:
        if not name:continue
        relative=Path(name).relative_to(workspace)
        if '..' in relative.parts:raise ValueError('Report escaped workspace')
        if container.copy_out(name,destination/relative):count+=1
    return count


def console_tests(lines):
    """Only named test outcomes; aggregate summaries and command success are not test results."""
    result, pending, failed = [], [], set()
    def name(value):
        return re.sub(r':\d+:\d+(?= ›)', '', value.strip())
    for raw in lines:
        line = ANSI.sub('', raw).strip()
        start = re.match(r'\[\d+/\d+\] (\[[^]]+\].+)', line)
        if start:
            pending.append(name(start[1]))
        failure = re.match(r'\d+\) (\[[^]]+\].+?)(?: ─+)?$', line)
        if failure:
            failed.add(name(failure[1]))
        match = re.match(r'(✓|✔|✘|×|✖|x|-)\s+\d+\s+(\[[^]]+\].+?)\s+\(([^)]+)\)\s*$', line)
        if match:
            result.append({'name': name(re.sub(r'\s+\(retry #\d+\)', '', match[2])),
                           'suite': 'Browser tests', 'status': 'passed' if match[1] in ('✓','✔') else 'skipped' if match[1]=='-' else 'failed',
                           'retry': bool(re.search(r'retry #\d+',match[2])), 'message':''})
        passed = re.fullmatch(r'(\d+) passed(?: \(.+\))?', line)
        if passed and pending:
            unique = list(dict.fromkeys(pending))
            # Only assign passes when the terminal summary accounts for every remaining name.
            if len(unique)-len(failed.intersection(unique)) == int(passed[1]):
                result.extend({'name': n, 'suite':'Browser tests', 'status':'failed' if n in failed else 'passed', 'message':''} for n in unique)
                pending, failed = [], set()
    result.extend({'name': n, 'suite':'Browser tests','status':'failed','message':'Failure reported by the browser runner'} for n in sorted(failed))
    return result


def make_run(identifier, repo, when, tests, **extra):
    if isinstance(extra.get('command'), list):
        extra['command'] = shlex.join(str(part) for part in extra['command'])
    return {'id': identifier, 'repository': repo, 'category': category(repo), 'at': when,
            'tests': tests, 'outcome': 'unknown', 'source': '', 'origin': '', **extra}


def retain_command(home, repo, cwd, command, lines, code, started, source_root=None, include_modules=True):
    """Retain fresh structured outcomes before the disposable checkout disappears."""
    if include_modules and re.search(r'(?:^|\s)(?:\./)?mvnw?\s',command):
        from org.metadatacenter.build import aggregated_checkouts
        profiles = [profile for group in re.findall(r'(?:-P\s*|--activate-profiles[=\s]+)([\w,.-]+)',command)
                    for profile in group.split(',')]
        for member in sorted(aggregated_checkouts(Path(cwd),Path(home),profiles)):
            if any(p.stat().st_mtime >= started for p in report_files(member)):
                retain_command(home, member.name, member, command, [], code, started,
                               source_root=member, include_modules=False)
    paths = [p for p in report_files(cwd) if p.stat().st_mtime >= started]
    groups = [(group,structured(group)) for group in report_groups(paths)]
    if not any(t['suite']=='Browser tests' for _,tests in groups for t in tests):
        console = console_tests(lines)
        if console:
            groups.append(([],console))
    if not groups and not re.search(r'\b(test|verify|pytest)\b|test:|test-gate', command):
        return
    directory = Path(home)/'.cedar/reports/test-monitor/runs'
    directory.mkdir(parents=True, exist_ok=True)
    identity = ''
    # Source identity includes dirty working-tree bytes through the reactor's existing helper.
    try:
        from org.metadatacenter.reactor_evidence import source_identity
        identity = source_identity(Path(source_root) if source_root else Path(home)/repo)
    except Exception as error:
        identity = {'unavailable': type(error).__name__}
    from org.metadatacenter.test_history_sync import machine
    host = machine(home)
    for group, tests in groups or [([],[])]:
        labelled = {}
        if any(java_class(test) for test in tests):
            label_tagged_classes(tests, source_root or cwd)
            labelled = {'labelledFromTags': True}
        at = max(stamp(p) for p in group) if group else datetime.fromtimestamp(started,timezone.utc).isoformat()
        run = make_run(str(uuid.uuid4()), repo, at, tests,
                       command=command, outcome='passed' if code == 0 else 'failed', source=identity,
                       origin='CLI execution', machine=host, reportDigests=[hashlib.sha256(p.read_bytes()).hexdigest() for p in group],
                       diagnostic=clean('\n'.join(lines[-160:])), **labelled)
        path = directory/(run['id']+'.json')
        temporary = path.with_suffix('.tmp')
        # Test names can deliberately contain lone surrogates (Unicode validation cases).
        temporary.write_text(json.dumps(run)+'\n')
        temporary.replace(path)


def load_runs(home, reports, ci_root=None):
    home, reports = Path(home), Path(reports)
    runs, warnings = [], []
    for p in _glob(reports/'test-monitor/runs', '*.json'):
        r = read(p)
        if isinstance(r, dict) and isinstance(r.get('tests'), list):
            runs.append(r)
        else:
            warnings.append('Unreadable retained run: '+p.name)
    journey = home/'cedar-development/ops/e2e/reports/journey-history'
    for p in _glob(journey, '*.json'):
        r = read(p)
        if not isinstance(r, dict) or r.get('inventoryMode') == 'candidate':
            continue
        tests = [{'name': u['name'], 'suite': 'Whole-stack journeys',
                  'status': {'pass':'passed','fail':'failed','timeout':'failed'}.get(u.get('outcome'), 'not run'),
                  'seconds': u.get('seconds'), 'message': clean(u.get('message') or u.get('failureCategory') or '')}
                 for u in r.get('units', []) if u.get('name')]
        runs.append(make_run('journey:'+r['id'], 'cedar-development', r['startedAt'], tests,
                             category='End-to-end', source=r.get('source'), retryOf=r.get('retryOf'),
                             outcome={'PASS':'passed','FAIL':'failed'}.get(r.get('verdict'),'unknown'), origin='Journey history'))
    # These runners already retain immutable, named checks; their summary receipts alone
    # cannot tell which individual checks failed. Never import fixture bodies or HTTP logs.
    smoke = home/'cedar-development/ops/e2e/reports/smoke-gate'
    for prefix, label in (('rest-smoke-', 'REST checks'), ('search-smoke-', 'Search checks')):
        for p in _glob(smoke, prefix+'*.json'):
            r = read(p)
            if not isinstance(r, dict) or r.get('inventoryMode') == 'candidate' or p.name.endswith('.preflight.json'):
                continue
            cases = []
            for check in r.get('checks', []):
                name = check.get('id') or ' › '.join(filter(None, (check.get('section'), check.get('name'))))
                if not name:
                    continue
                cases.append({'name':name, 'suite':label + (' · '+check['suite'] if check.get('suite') else ''),
                              'status':{'pass':'passed','fail':'failed','passed':'passed','failed':'failed','skipped':'skipped'}.get(check.get('status'), 'not run'),
                              'seconds':check.get('elapsedMs',0)/1000,
                              'message':clean(check.get('message') or check.get('reason') or '')})
            source = {'runner':r.get('source'), 'sourcesDigest':p.name[len(prefix):].split('-')[0]}
            runs.append(make_run('smoke:'+p.stem, 'cedar-development', r.get('startedAt',stamp(p)), cases,
                                 category='End-to-end', source=source, origin=label,
                                 outcome={'PASS':'passed','FAIL':'failed','IMPLEMENTED_CASES_PASS_WITH_DECLARED_GAPS':'passed'}.get(r.get('verdict',r.get('status')),'unknown'),
                                 limitations=r.get('exclusions',[])))
    ci = Path(ci_root) if ci_root else Path.home()/'.cedar/local-ci'
    for p in _glob(home/'.cedar/cee-demos/runs', '*/structured-tests/*/*/test-monitor-record.json'):
        r = read(p)
        if not isinstance(r, dict):
            continue
        cases = structured(report_files(p.parent))
        for case in cases:
            case['suite'] += ' ['+p.parent.parent.name+']'
        runs.append(make_run('demo:'+digest(p.relative_to(home/'.cedar/cee-demos/runs').as_posix()), 'cedar-component-demo',r['startedAt'],cases,
                             source=r.get('source'),origin='Framework consumer gate',command=r.get('command'),
                             outcome='passed' if r.get('exitCode')==0 else 'failed' if r.get('exitCode') is not None else 'unknown'))
    # Older evidence is keyed by commit. New runs additionally retain a run-scoped record.
    records = list(_glob(ci/'evidence', '**/*.json')) + list(_glob(ci/'runs', '*/test-monitor-record.json'))
    seen = set()
    for p in records:
        r = read(p)
        if not isinstance(r, dict) or not r.get('runDirectory') or r['runDirectory'] in seen:
            continue
        seen.add(r['runDirectory'])
        _watch_input(r['runDirectory'])
        directory = Path(r['runDirectory']).resolve()
        if not directory.is_relative_to((ci/'runs').resolve()):
            continue
        step_paths = list(report_files(directory/'artifacts/structured-tests'))
        step_hashes = {hashlib.sha256(_bytes(p)).digest() for p in step_paths}
        tests = structured(p for p in report_files(directory/'artifacts') if 'structured-tests' not in p.parts
                           and hashlib.sha256(_bytes(p)).digest() not in step_hashes)
        step_browser = False
        for step in _glob(directory/'artifacts/structured-tests', '*/*'):
            metadata = read(step/'step.json') or {}
            for group in report_groups(report_files(step)):
                cases = structured(group)
                if not cases:
                    continue
                step_browser |= any(case['suite']=='Browser tests' for case in cases)
                for case in cases:
                    case['suite'] += ' ['+step.parent.name+']'
                outcome = ('passed' if metadata['exitCode']==0 else 'failed' if metadata['exitCode'] is not None else 'unknown') if 'exitCode' in metadata else 'unknown'
                identity = '|'.join(sorted(p.relative_to(ci/'runs').as_posix() for p in group))
                runs.append(make_run('ci-step:'+digest(identity),r['repository'],max(stamp(p) for p in group),cases,
                                     source=r.get('revision'),outcome=outcome,origin='Local CI step',step=metadata.get('name')))
        has_browser = step_browser or any(t['suite']=='Browser tests' for t in tests)
        def jobs(items):
            for job in items:
                yield job
                yield from jobs(job.get('called', []))
        for job in jobs(r.get('jobs', [])):
            _watch_input(job.get('log', ''))
            log = Path(job.get('log','')).resolve()
            _watch_input(log)
            if not has_browser and log.is_relative_to(directory) and log.is_file():
                tests += console_tests(_text(log).splitlines())
        runs.append(make_run('ci:'+digest(directory.name), r['repository'], r['startedAt'], tests,
                             source=r.get('revision'), outcome={'success':'passed','failure':'failed'}.get(r.get('conclusion'),'unknown'), origin='Local CI'))
    retained_reports = {(checkout(r['repository']), value) for r in runs for value in r.get('reportDigests',[])}
    for p in _glob(home/'.cedar/build-reports/failures', '*/manifest.json'):
        r = read(p)
        if not isinstance(r, dict):
            continue
        repo = Path(r.get('workspace','')).name
        if not repo.startswith('cedar-'):
            continue
        log = p.parent/'.cedar-build-commands.log'
        _watch_input(log)
        lines = _text(log).splitlines() if log.is_file() else []
        paths = list(report_files(p.parent))
        fresh = [report for report in paths if (repo,hashlib.sha256(_bytes(report)).hexdigest()) not in retained_reports]
        if paths and not fresh:
            continue  # Diagnostic copies are evidence for the retained execution, not another run.
        tests = structured(fresh)
        if not paths and not any(t['suite']=='Browser tests' for t in tests):
            tests += console_tests(lines)
        runs.append(make_run('failure:'+p.parent.name, repo, r.get('createdAt',stamp(p)), tests,
                             outcome='failed', origin='Historical failure bundle', diagnostic=clean('\n'.join(lines[-160:]))))
    # Command-only records expose coverage gaps, never invented individual passes.
    for p in _glob(home/'.cedar/build-reports', '*.json'):
        r = read(p)
        if not isinstance(r, dict):
            continue
        for n,c in enumerate(r.get('commands', [])):
            cmd = c.get('command','')
            if not re.search(r'\b(test|verify)\b|test:',cmd):
                continue
            runs.append(make_run('build:'+p.stem+':'+str(n), c.get('repository','unknown'), stamp(p), [],
                                 outcome='reused' if cmd.startswith('reuse') else 'passed' if c.get('exitCode')==0 else 'failed',
                                 origin='Build command summary', command=cmd))
    return sorted(runs, key=lambda r:(r['at'],r['id']), reverse=True), warnings


def run_observations(run):
    """One first-attempt verdict per named configuration; keep every retry/repeat as evidence."""
    groups = defaultdict(dict)
    for test in run['tests']:
        groups[(test['suite'], test['name'])].setdefault((test.get('repeat', 0), test.get('retry', 0)), test)
    priority = {'failed': 0, 'passed': 1, 'skipped': 2, 'not run': 3}
    for attempts in groups.values():
        ordered = [attempts[key] for key in sorted(attempts)]
        initial = [test for test in ordered if not test.get('retry')]
        if not initial:
            continue  # A retry alone cannot supply the missing first-attempt verdict.
        verdict = min(initial, key=lambda test: priority[test['status']])
        recovered = any(test['status']=='failed' and any(
            later['status']=='passed' and later.get('retry',0)>test.get('retry',0)
            and later.get('repeat',0)==test.get('repeat',0) for later in ordered) for test in initial)
        yield {**verdict, 'attemptRecords':ordered, 'recoveredInRun':recovered}


def summarize_test(key, history):
    """Keep the same verdict and recovery rules for full and machine-specific details."""
    first = [h for h in history if not h.get('retryOf') and h['status'] in ('passed','failed')][:20]
    failures = sum(h['status']=='failed' for h in first)
    return {'id':digest('|'.join(key)), 'repository':key[0], 'suite':key[1], 'name':key[2],
                      'category':history[0]['category'], 'latest':history[0], 'history':history,
                      'failures':failures, 'attempts':len(first),
                      'recovered':sum(bool(h.get('recoveredInRun')) for h in history)+sum(h['status']=='passed' and bool(h.get('retryOf')) and any(o['run'].endswith(h['retryOf']) and o['status']=='failed' for o in history) for h in history)}


COMPLETE_SHARE = 0.9
COMPLETE_WINDOW = timedelta(days=7)


def _when(value):
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def complete_runs(sizes):
    """The passing executions of one suite that ran all of it, as far as the record can tell.

    Many commands run a selection of a suite, so a later passing run that lacks a test does not by
    itself mean the test is gone. A run counts as complete when it recorded at least 90% as many of
    the suite's tests as the largest passing run of the suite in the week before it.
    """
    ordered = sorted((moment, count, run) for moment, count, run in sizes if moment)
    complete = []
    for moment, count, run in ordered:
        largest = max(n for m, n, _ in ordered if moment - COMPLETE_WINDOW <= m <= moment)
        if count >= COMPLETE_SHARE * largest:
            complete.append((moment, run))
    return complete


def summarize(runs, warnings=(), *, prepared=None, labels=None):
    """Optionally reuse observations while projecting the same immutable run objects.

    A projection of some of the runs passes the labels of all of them, so that a test keeps the
    same identity in both.
    """
    labels = java_labels(runs) if labels is None else labels
    observations = defaultdict(list)
    suites = {}
    run_counts = {}
    sizes = defaultdict(list)
    for run in runs:
        if prepared is None:
            cases = list(run_observations(run))
        else:
            if id(run) not in prepared:
                prepared[id(run)] = list(run_observations(run))
            cases = prepared[id(run)]
        if labels:
            cases = [relabel(test, labels) for test in cases]
        run_counts[run['id']] = dict(Counter(t['status'] for t in cases))
        repository = checkout(run['repository'])
        run_category = 'End-to-end' if run['category']=='End-to-end' else category(repository)
        for test in cases:
            key = (repository, test['suite'], test['name'])
            observations[key].append({**test, 'run':run['id'], 'at':run['at'], 'source':run.get('source'),
                                      'machine':run.get('machine'), 'retryOf':run.get('retryOf'), 'origin':run['origin'], 'category':run_category})
        if run['outcome'] == 'passed':
            for suite, count in Counter(t['suite'] for t in cases).items():
                sizes[(repository, suite)].append((_when(run['at']), count, {'run': run['id'], 'at': run['at']}))
        for suite in {t['suite'] for t in cases} or {run.get('command') or run['origin']}:
            key = (repository, suite)
            if key not in suites:
                counts = Counter(t['status'] for t in cases if t['suite']==suite)
                suites[key] = {'repository':key[0], 'name':suite, 'category':run_category, 'at':run['at'],
                               'machine':run.get('machine'), 'run':run['id'], 'counts':dict(counts), 'outcome':run['outcome'], 'known':bool(counts)}
    complete = {key: complete_runs(value) for key, value in sizes.items()}
    tests = []
    for key, history in observations.items():
        test = summarize_test(key, history)
        # A complete passing run after a test's latest record ran its suite without it: the test was
        # renamed, removed or moved to another configuration, or is reported only when it fails.
        last = _when(test['latest']['at'])
        test['supersededBy'] = next((run for moment, run in complete.get(key[:2], []) if last and moment > last), None)
        tests.append(test)
    def last_failure(test):
        # Among equal failure counts, the test that failed most recently is the likelier current problem.
        moment = next((_when(h['at']) for h in test['history'] if h['status']=='failed' and not h.get('retryOf')), None)
        return -moment.timestamp() if moment else 0
    tests.sort(key=lambda t:(bool(t['supersededBy']),t['latest']['status']!='failed',-t['failures'],last_failure(t),t['name']))
    categories=[]
    for cat in CATEGORIES:
        selected=[t for t in tests if t['category']==cat]
        latest=[s for s in suites.values() if s['category']==cat]
        counts=Counter(t['latest']['status'] for t in selected if not t['supersededBy'])
        categories.append({'name':cat,'known':len(selected),'counts':dict(counts),
                           'unavailable':sum(not s['known'] for s in latest),
                           'reused':sum(s['outcome']=='reused' for s in latest)})
    return {'tests':tests,'suites':list(suites.values()),'categories':categories,
            'runs':[{k:v for k,v in r.items() if k!='tests'} | {'counts':run_counts[r['id']]} for r in runs],
            'warnings':list(warnings)}


def compact_inventory(report):
    """Intern repeated evidence for browser transport without dropping history.

    Large estates repeat diagnostics in first attempts, retries, latest results and
    execution histories. The expanded JSON can exceed a browser's string limit.
    This opt-in wire format keeps every record while sharing repeated values.
    """
    values, indices, objects, schemas, schema_indices = [], {}, {}, [], {}
    fields = ('source', 'machine', 'message', 'diagnostic', 'name', 'suite', 'command',
              'run', 'at', 'origin', 'repository', 'category', 'status')

    def intern(value):
        structured = isinstance(value, (dict, list))
        if structured and id(value) in objects:
            return objects[id(value)]
        key = json.dumps(value, sort_keys=True, separators=(',', ':'))
        if key not in indices:
            indices[key] = len(values)
            values.append(value)
        index = indices[key]
        if structured:
            objects[id(value)] = index
        return index

    def record(item, row=False):
        result = dict(item)
        for field in fields:
            if field in result:
                result[field] = intern(result[field])
        if 'attemptRecords' in result:
            result['attemptRecords'] = [record(attempt, row=True) for attempt in result['attemptRecords']]
        if row:
            schema = tuple(result)
            if schema not in schema_indices:
                schema_indices[schema] = len(schemas)
                schemas.append(schema)
            return [schema_indices[schema], list(result.values())]
        return result

    tests = []
    for test in report['tests']:
        packed = record(test)
        packed['history'] = [record(observation, row=True) for observation in test['history']]
        packed['latest'] = 0  # summarize always selects the first history observation.
        tests.append(packed)
    return {'encoding': 'cedar-test-inventory-v1', 'values': values, 'schemas': schemas,
            'inventory': {**report, 'tests': tests,
                          'runs': [record(run) for run in report['runs']],
                          'suites': [record(suite) for suite in report['suites']]}}


def inventory(home, reports, ci_root=None, machine_id=None):
    runs, warnings = load_runs(home, reports, ci_root)
    sync_status = None
    if Path(reports) == Path(home)/'.cedar/reports':
        from org.metadatacenter import test_history_sync as sharing
        host = sharing.machine(home)
        remote, issues = sharing.shared_runs(home)
        warnings.extend(issues)
        combined = {run['id']: run for run in remote}
        # Fresh local evidence takes precedence over its previously published version.
        for run in runs:
            run = sharing.public_record(sharing.attributed(run, host))
            combined[run['id']] = run
        runs = sorted(combined.values(), key=lambda r:(r['at'],r['id']), reverse=True)
        sync_status = sharing.read(Path(home)/sharing.RELATIVE_ROOT/'sync.json', {})
        if sync_status.get('error'):
            warnings.append(sync_status['error'])
    machines = {r['machine']['id']:r['machine'] for r in runs if r.get('machine')}
    labels = java_labels(runs)
    if machine_id:
        runs = [r for r in runs if r.get('machine', {}).get('id') == machine_id]
    return {**summarize(runs, warnings, labels=labels), 'machines': sorted(machines.values(), key=lambda m:m['label']),
            'sync': sync_status}
