"""Read-only test evidence adapters and immutable CLI test observations.

Missing per-test records are never interpreted as passing tests. Test identities include
repository, suite and browser/configuration. Retries do not replace their first attempt.
"""
from bisect import bisect_right
from collections import Counter, defaultdict, deque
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

from org.metadatacenter.util import atomic_file
from org.metadatacenter.util.redaction import redact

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
    return redact(ANSI.sub('', str(text)))[:12000]


# Each JavaScript and Python runner writes one file per invocation under its own prefix. Every
# other JUnit file is one Java class's, named by Surefire or Failsafe.
RUNNER_REPORTS = {'TEST-vitest': 'Vitest', 'TEST-node': 'Node tests', 'TEST-pytest': 'Python pytest', 'TEST-testem': 'Ember tests'}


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
        lane = JAVA_INTEGRATION if 'failsafe-reports' in path.parts else next(
            (label for prefix, label in RUNNER_REPORTS.items() if path.name.startswith(prefix)), JAVA_UNIT)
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


def current_suite(test, labels):
    """Keep one history for a class whose earlier runs were recorded without reading its tag."""
    owner = java_class(test) if labels else None
    if owner not in labels:
        return test['suite']
    recorded = JAVA_INTEGRATION if test['suite'].startswith(JAVA_INTEGRATION) else JAVA_UNIT
    return labels[owner] + test['suite'][len(recorded):]


def report_files(root, prune=()):
    """Allowlisted report formats, without walking dependencies or following links."""
    _watch_input(root)
    for directory, children, files in os.walk(root, followlinks=False):
        _watch_input(directory)
        children[:] = [n for n in children if n not in SKIP and n not in prune and not (Path(directory)/n).is_symlink()]
        for name in files:
            p=Path(directory)/name
            if not p.is_symlink() and (name.startswith('TEST-') and name.endswith('.xml') or
                    name.startswith('cedar-playwright-') and name.endswith('.json') or
                    name.startswith('cedar-cases-') and name.endswith('.jsonl')):
                yield p


PLAYWRIGHT = {'passed': 'passed', 'failed': 'failed', 'timedOut': 'failed', 'skipped': 'skipped', 'interrupted': 'not run'}


def playwright_cases(suites, parents=()):
    """Every attempt of every configuration in a Playwright report, without those it records unreadably."""
    for suite in suites if isinstance(suites, list) else ():
        if not isinstance(suite, dict):
            continue
        title, file = suite.get('title') or '', suite.get('file') or ''
        nested = parents + ((title,) if title and title not in (file, Path(file).name) else ())
        for spec in suite.get('specs') or ():
            try:
                yield from list(playwright_attempts(spec, nested))
            except (AttributeError, KeyError, TypeError):
                continue
        yield from playwright_cases(suite.get('suites'), nested)


def playwright_attempts(spec, parents):
    for test in spec.get('tests') or ():
        name = '['+test.get('projectName', 'default')+'] › '+spec.get('file', '')+' › '+' › '.join((*parents, spec['title']))
        for result in test.get('results') or [{'status': 'interrupted'}]:
            yield {'name': name, 'suite': 'Browser tests', 'status': PLAYWRIGHT.get(result.get('status'), 'not run'),
                   'retry': result.get('retry', 0), 'seconds': result.get('duration', 0)/1000,
                   'message': clean('\n'.join(e.get('message') or '' for e in result.get('errors') or ()))}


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
                    if valid_case(t):
                        tests.append({**t,'message':clean(t.get('message',''))})
                except ValueError:
                    continue
        else:
            document=read(p)
            if isinstance(document,dict):
                tests.extend(case for case in playwright_cases(document.get('suites')) if valid_case(case))
    return tests


def report_groups(paths):
    """An invocation can run several suites or loop a flaky suite. Keep those executions apart.

    Surefire emits one XML per class, so Java's files belong to one Maven execution.
    Other reporters emit one file per runner invocation, including every flake-hunt iteration.
    """
    java = []
    for path in paths:
        if path.suffix=='.xml' and not path.name.startswith(tuple(RUNNER_REPORTS)):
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


def valid_case(case):
    """Whether one test result has the fields every summary and every other machine relies on."""
    # Every case of every run passes here, so this is written out rather than looped.
    return (isinstance(case, dict) and isinstance(case.get('name'), str) and isinstance(case.get('suite'), str)
            and case.get('status') in ('passed', 'failed', 'skipped', 'not run')
            and isinstance(case.get('retry', 0), int) and isinstance(case.get('repeat', 0), int))


def valid_run(run):
    """Whether a run can be summarized and shared, which one malformed record must not prevent."""
    return (isinstance(run, dict)
            and all(isinstance(run.get(key), str) for key in ('id', 'at', 'repository', 'category', 'origin', 'outcome'))
            and all(run.get(key) is None or isinstance(run[key], str) for key in ('command', 'retryOf'))
            and isinstance(run.get('tests'), list) and all(valid_case(case) for case in run['tests']))


def share_names(run, names):
    """Let the cases of one test hold one name, which an estate's runs repeat millions of times."""
    for case in run['tests']:
        case['name'] = names.setdefault(case['name'], case['name'])
        case['suite'] = names.setdefault(case['suite'], case['suite'])
    return run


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
    from org.metadatacenter.test_history_sync import known_secrets, machine, record_scrubber
    host = machine(home)
    scrub = record_scrubber(known_secrets())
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
        # Escaped JSON, because test names can deliberately contain lone surrogates.
        atomic_file.write_json(directory/(run['id']+'.json'), scrub(run))


def journey_runs(r):
    tests = [{'name': u['name'], 'suite': 'Whole-stack journeys',
              'status': {'pass':'passed','fail':'failed','timeout':'failed'}.get(u.get('outcome'), 'not run'),
              'seconds': u.get('seconds'), 'message': clean(u.get('message') or u.get('failureCategory') or '')}
             for u in r.get('units', []) if u.get('name')]
    # A retry names its run as this record does, so the pair still matches once a machine is attributed.
    yield make_run('journey:'+r['id'], 'cedar-development', r['startedAt'], tests,
                   category='End-to-end', source=r.get('source'), retryOf='journey:'+r['retryOf'] if r.get('retryOf') else None,
                   outcome={'PASS':'passed','FAIL':'failed'}.get(r.get('verdict'),'unknown'), origin='Journey history')


def smoke_runs(p, r, prefix, label):
    """These runners retain immutable, named checks; their summary receipts alone cannot tell which
    individual checks failed. Never import fixture bodies or HTTP logs."""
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
    yield make_run('smoke:'+p.stem, 'cedar-development', r.get('startedAt') or stamp(p), cases,
                   category='End-to-end', source=source, origin=label,
                   outcome={'PASS':'passed','FAIL':'failed','IMPLEMENTED_CASES_PASS_WITH_DECLARED_GAPS':'passed'}.get(r.get('verdict',r.get('status')),'unknown'),
                   limitations=r.get('exclusions',[]))


def demo_runs(p, r, root):
    cases = structured(report_files(p.parent))
    for case in cases:
        case['suite'] += ' ['+p.parent.parent.name+']'
    yield make_run('demo:'+digest(p.relative_to(root).as_posix()), 'cedar-component-demo', r['startedAt'], cases,
                   source=r.get('source'), origin='Framework consumer gate', command=r.get('command'),
                   outcome='passed' if r.get('exitCode')==0 else 'failed' if r.get('exitCode') is not None else 'unknown')


def ci_jobs(items):
    for job in items or ():
        yield job
        yield from ci_jobs(job.get('called'))


def ci_runs(r, runs_root):
    """The steps of one local CI run, then the run itself with what no step collected."""
    _watch_input(r['runDirectory'])
    directory = Path(r['runDirectory']).resolve()
    if not directory.is_relative_to(runs_root):
        return
    # A job may be called coverage or dist, names a walk skips, so each step is walked on its own.
    collected = 'structured-tests'
    steps = [(step, list(report_files(step))) for step in _glob(directory/'artifacts'/collected, '*/*')]
    artifacts = list(report_files(directory/'artifacts', prune=(collected,)))
    if artifacts:
        known = {hashlib.sha256(_bytes(p)).digest() for _, paths in steps for p in paths}
        artifacts = [p for p in artifacts if hashlib.sha256(_bytes(p)).digest() not in known]
    tests = structured(artifacts)
    browser = any(t['suite']=='Browser tests' for t in tests)
    for step, paths in steps:
        metadata = read(step/'step.json')
        code = metadata.get('exitCode') if isinstance(metadata, dict) else None
        for group in report_groups(paths):
            cases = structured(group)
            if not cases:
                continue
            browser |= any(case['suite']=='Browser tests' for case in cases)
            for case in cases:
                case['suite'] += ' ['+step.parent.name+']'
            identity = '|'.join(sorted(p.relative_to(runs_root).as_posix() for p in group))
            yield make_run('ci-step:'+digest(identity), r['repository'], max(stamp(p) for p in group), cases,
                           source=r.get('revision'), outcome='unknown' if code is None else 'passed' if code==0 else 'failed',
                           origin='Local CI step', step=metadata.get('name') if isinstance(metadata, dict) else None)
    for job in ci_jobs(r.get('jobs')):
        if not job.get('log'):
            continue
        _watch_input(job['log'])
        log = Path(job['log']).resolve()
        _watch_input(log)
        if not browser and log.is_relative_to(directory) and log.is_file():
            tests += console_tests(_text(log).splitlines())
    yield make_run('ci:'+digest(directory.name), r['repository'], r['startedAt'], tests,
                   source=r.get('revision'), outcome={'success':'passed','failure':'failed'}.get(r.get('conclusion'),'unknown'), origin='Local CI')


def failure_runs(p, r, retained_reports):
    repo = Path(r.get('workspace') or '').name
    if not repo.startswith('cedar-'):
        return
    log = p.parent/'.cedar-build-commands.log'
    _watch_input(log)
    lines = _text(log).splitlines() if log.is_file() else []
    paths = list(report_files(p.parent))
    fresh = [report for report in paths if (repo,hashlib.sha256(_bytes(report)).hexdigest()) not in retained_reports]
    if paths and not fresh:
        return  # Diagnostic copies are evidence for the retained execution, not another run.
    tests = structured(fresh)
    if not paths:
        tests += console_tests(lines)
    yield make_run('failure:'+p.parent.name, repo, r.get('createdAt') or stamp(p), tests,
                   outcome='failed', origin='Historical failure bundle', diagnostic=clean('\n'.join(lines[-160:])))


def command_runs(p, r):
    """Command-only records expose coverage gaps, never invented individual passes."""
    for n,c in enumerate(r.get('commands', [])):
        cmd = c.get('command') or ''
        if re.search(r'\b(test|verify)\b|test:',cmd):
            yield make_run('build:'+p.stem+':'+str(n), c.get('repository') or 'unknown', stamp(p), [],
                           outcome='reused' if cmd.startswith('reuse') else 'passed' if c.get('exitCode')==0 else 'failed',
                           origin='Build command summary', command=cmd)


def load_runs(home, reports, ci_root=None):
    """Every retained run, newest first, and a warning for each record that cannot be read as one."""
    home, reports = Path(home), Path(reports)
    # Run directories are compared resolved, so the root they lie in is as well.
    ci = (Path(ci_root) if ci_root else Path.home()/'.cedar/local-ci').resolve()
    runs, warnings, names = [], [], {}

    def collect(path, kind, convert):
        """Add what one record holds and return the record. A malformed one costs only itself."""
        record = read(path)
        try:
            if not isinstance(record, dict):
                raise ValueError('Not a record')
            found = list(convert(record))
            if not all(valid_run(run) for run in found):
                raise ValueError('Not a run')
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            warnings.append(f'Unreadable {kind}: {path.parent.name}/{path.name}')
            return None
        runs.extend(share_names(run, names) for run in found)
        return record

    for p in _glob(reports/'test-monitor/runs', '*.json'):
        collect(p, 'retained run', lambda r: [r])
    e2e = home/'cedar-development/ops/e2e/reports'
    for p in _glob(e2e/'journey-history', '*.json'):
        collect(p, 'journey record', lambda r: [] if r.get('inventoryMode')=='candidate' else journey_runs(r))
    for prefix, label in (('rest-smoke-', 'REST checks'), ('search-smoke-', 'Search checks')):
        for p in _glob(e2e/'smoke-gate', prefix+'*.json'):
            if not p.name.endswith('.preflight.json'):
                collect(p, 'smoke record', lambda r: [] if r.get('inventoryMode')=='candidate' else smoke_runs(p, r, prefix, label))
    demos = home/'.cedar/cee-demos/runs'
    for p in _glob(demos, '*/structured-tests/*/*/test-monitor-record.json'):
        collect(p, 'framework consumer record', lambda r: demo_runs(p, r, demos))
    # Older evidence is keyed by commit. New runs additionally retain a run-scoped record.
    seen = {None, ''}
    for p in [*_glob(ci/'evidence', '**/*.json'), *_glob(ci/'runs', '*/test-monitor-record.json')]:
        record = collect(p, 'local CI record', lambda r: [] if r.get('runDirectory') in seen else ci_runs(r, ci/'runs'))
        if record is not None:
            seen.add(record.get('runDirectory'))
    retained_reports = {(checkout(run['repository']), value) for run in runs
                        for value in run.get('reportDigests') or () if isinstance(value, str)}
    builds = home/'.cedar/build-reports'
    for p in _glob(builds/'failures', '*/manifest.json'):
        collect(p, 'failure bundle', lambda r: failure_runs(p, r, retained_reports))
    for p in _glob(builds, '*.json'):
        collect(p, 'build report', lambda r: command_runs(p, r))
    return sorted(runs, key=lambda r:(r['at'],r['id']), reverse=True), warnings


def run_observations(run):
    """For each named configuration: its first-attempt verdict, all its attempts, and whether a retry recovered it.

    Nearly every test runs once. Its verdict is then its only attempt, and the attempts are None.
    """
    groups = {}
    for test in run['tests']:
        groups.setdefault((test['suite'], test['name']), []).append(test)
    priority = {'failed': 0, 'passed': 1, 'skipped': 2, 'not run': 3}
    for records in groups.values():
        if len(records) == 1:
            if not records[0].get('retry'):
                yield records[0], None, False
            continue
        attempts = {}
        for test in records:
            attempts.setdefault((test.get('repeat', 0), test.get('retry', 0)), test)
        ordered = [attempts[key] for key in sorted(attempts)]
        initial = [test for test in ordered if not test.get('retry')]
        if not initial:
            continue  # A retry alone cannot supply the missing first-attempt verdict.
        verdict = min(initial, key=lambda test: priority[test['status']])
        recovered = any(test['status']=='failed' and any(
            later['status']=='passed' and later.get('retry',0)>test.get('retry',0)
            and later.get('repeat',0)==test.get('repeat',0) for later in ordered) for test in initial)
        yield verdict, ordered, recovered


def retried_run(identifier):
    """The run a retry repeats. Records shared by an earlier version name a journey without its prefix."""
    return re.sub(r'\A([a-f0-9]{32}:)?(?!journey:)', r'\1journey:', identifier)


def summarize_test(key, history):
    """Keep the same verdict and recovery rules for full and machine-specific details."""
    first = [h for h in history if not h.get('retryOf') and h['status'] in ('passed','failed')][:20]
    failures = sum(h['status']=='failed' for h in first)
    failed = {h['run'] for h in history if h['status']=='failed'}
    recovered = sum(bool(h.get('recoveredInRun')) for h in history) + sum(
        h['status']=='passed' and bool(h.get('retryOf')) and (h['retryOf'] in failed or retried_run(h['retryOf']) in failed)
        for h in history)
    return {'id':digest('|'.join(key)), 'repository':key[0], 'suite':key[1], 'name':key[2],
                      'category':history[0]['category'], 'latest':history[0], 'history':history,
                      'failures':failures, 'attempts':len(first),
                      'recovered':recovered}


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
    ordered = sorted((size for size in sizes if size[0]), key=lambda size: size[:2])
    complete = []
    # The past week's runs that no later run matches in size, so the first of them is the largest.
    week, arrived = deque(), 0
    for moment, count, run in ordered:
        while arrived < len(ordered) and ordered[arrived][0] <= moment:
            while week and week[-1][1] <= ordered[arrived][1]:
                week.pop()
            week.append(ordered[arrived])
            arrived += 1
        while week[0][0] < moment - COMPLETE_WINDOW:
            week.popleft()
        if count >= COMPLETE_SHARE * week[0][1]:
            complete.append((moment, run))
    return complete


class Evidence:
    """The verdicts of many runs, grouped by test.

    An estate retains millions of verdicts. Each one is held as the record its run already holds,
    with the position of that run, and becomes a full observation only when its test is read.
    """

    def __init__(self, runs, labels=None, machine_id=None):
        """Choose keys and class labels before filtering so all projections agree."""
        labels = java_labels(runs) if labels is None else labels
        self.runs, self.heads, self.suites, self.entries = [], [], [], {}
        identifiers = Counter(run['id'] for run in runs)
        for ordinal, run in enumerate(runs):
            if machine_id and (run.get('machine') or {}).get('id') != machine_id:
                continue
            # A generation position survives search, machine projections and a cache restart.
            # Keep the original id for retry matching and for unambiguous legacy links.
            key = run['id']
            if identifiers[key] > 1 or not key:
                key = f'row:{ordinal}'
                while key in identifiers:
                    key = ':' + key
            position = len(self.runs)
            self.runs.append(run)
            repository, suites = checkout(run['repository']), {}
            for verdict, attempts, recovered in run_observations(run):
                suite = current_suite(verdict, labels)
                self.entries.setdefault((repository, suite, verdict['name']), []).append((position, verdict, attempts, recovered))
                counts = suites.setdefault(suite, {})
                counts[verdict['status']] = counts.get(verdict['status'], 0) + 1
            self.suites.append(suites)
            self.heads.append({'run':run['id'], 'runKey':key, 'at':run['at'], 'source':run.get('source'), 'machine':run.get('machine'),
                               'retryOf':run.get('retryOf'), 'origin':run['origin'],
                               'category':'End-to-end' if run['category']=='End-to-end' else category(repository)})


def observations(suite, entries, heads):
    """One test's full history, newest first, from what the evidence holds of it."""
    return [{**verdict, 'suite':suite, 'attemptRecords':attempts or [verdict], 'recoveredInRun':recovered, **heads[position]}
            for position, verdict, attempts, recovered in entries]


class Projection:
    """What some of the runs say: their latest suites, and each test's standing among them."""

    def __init__(self, evidence, positions=None):
        self.runs, self.suites = [], {}
        sizes = defaultdict(list)
        for position in range(len(evidence.runs)) if positions is None else positions:
            run, suites = evidence.runs[position], evidence.suites[position]
            repository, total = checkout(run['repository']), Counter()
            for suite, counts in suites.items():
                total.update(counts)
                if run['outcome'] == 'passed':
                    sizes[(repository, suite)].append((_when(run['at']), sum(counts.values()), {'run': run['id'], 'at': run['at']}))
            key = evidence.heads[position]['runKey']
            self.runs.append({k:v for k,v in run.items() if k not in ('tests', 'runKey')} | {'counts':dict(total)})
            if key != run['id']:
                self.runs[-1]['runKey'] = key
            for suite in suites or (run.get('command') or run['origin'],):
                self.suites.setdefault((repository, suite), {
                    'repository':repository, 'name':suite, 'category':evidence.heads[position]['category'], 'at':run['at'],
                    'machine':run.get('machine'), 'run':run['id'], 'counts':dict(suites.get(suite, {})),
                    'outcome':run['outcome'], 'known':suite in suites,
                    'runKey':key})
        self.complete = {key: complete_runs(value) for key, value in sizes.items()}

    def test(self, key, history):
        """One test's summary, and its place in the list of them."""
        test = summarize_test(key, history)
        # A complete passing run after a test's latest record ran its suite without it: the test was
        # renamed, removed or moved to another configuration, or is reported only when it fails.
        last, complete = _when(test['latest']['at']), self.complete.get(key[:2], [])
        later = bisect_right(complete, last, key=lambda entry: entry[0]) if last else len(complete)
        test['supersededBy'] = complete[later][1] if later < len(complete) else None
        # Among equal failure counts, the test that failed most recently is the likelier current problem.
        failure = next((_when(h['at']) for h in history if h['status']=='failed' and not h.get('retryOf')), None)
        place = (bool(test['supersededBy']), test['latest']['status']!='failed', -test['failures'],
                 -failure.timestamp() if failure else 0, test['name'], test['repository'], test['suite'])
        return place, test

    def report(self, placed, warnings=()):
        """The whole projection, from each test with its place."""
        tests = [test for _, test in sorted(placed, key=lambda entry: entry[0])]
        categories=[]
        for cat in CATEGORIES:
            selected=[t for t in tests if t['category']==cat]
            latest=[s for s in self.suites.values() if s['category']==cat]
            counts=Counter(t['latest']['status'] for t in selected if not t['supersededBy'])
            categories.append({'name':cat,'known':len(selected),'counts':dict(counts),
                               'unavailable':sum(not s['known'] for s in latest),
                               'reused':sum(s['outcome']=='reused' for s in latest)})
        return {'tests':tests,'suites':list(self.suites.values()),'categories':categories,'runs':self.runs,'warnings':list(warnings)}


def summarize(runs, warnings=(), *, labels=None, machine_id=None):
    evidence = Evidence(runs, labels, machine_id)
    projection = Projection(evidence)
    return projection.report([projection.test(key, observations(key[1], entries, evidence.heads))
                              for key, entries in evidence.entries.items()], warnings)


def inventory(home, reports, ci_root=None, machine_id=None):
    """The whole projection derived at once, against which the tests compare the board's cached view."""
    runs, warnings = load_runs(home, reports, ci_root)
    from org.metadatacenter import test_history_sync as sharing
    scrub = sharing.record_scrubber(sharing.known_secrets())
    sync_status = None
    if Path(reports) == Path(home)/'.cedar/reports':
        host = sharing.machine(home)
        remote, issues = sharing.shared_runs(home)
        warnings.extend(issues)
        # Local files take precedence over published copies but may share a run id.
        runs = [scrub(sharing.attributed(run, host)) for run in runs]
        local = {run['id'] for run in runs}
        runs.extend(run for run in scrub(remote) if run['id'] not in local)
        runs.sort(key=lambda r:(r['at'],r['id']), reverse=True)
        sync_status = sharing.read(Path(home)/sharing.RELATIVE_ROOT/'sync.json', {})
        if sync_status.get('error'):
            warnings.append(sync_status['error'])
    else:
        runs = scrub(runs)
    machines = {r['machine']['id']:r['machine'] for r in runs if r.get('machine')}
    return {**summarize(runs, scrub(warnings), machine_id=machine_id),
            'machines': sorted(machines.values(), key=lambda m:m['label']),
            'sync': sync_status}
