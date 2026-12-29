"""A local board for triaging UI review results and recording a person's answers.

The board reads the reports that `cedarcli test ui-review` and `cedarcli test ui-review-coordinate`
retain under `.cedar/reports` and never writes to them. A person's answers, and the design
decisions put to them, live in a store of their own beside the reports, so a sealed review stays
exactly as its reviewers left it. The server binds the loopback interface only.

Every review identifies its findings afresh, so the same problem reported by two runs arrives under
two identifiers. An answer therefore belongs to an issue rather than to a finding. A finding joins
an issue when it is answered or when the person links it to one, and the board suggests the issues
an unlinked finding resembles. A design decision and a captured state keep their own identifiers,
which are already stable.
"""
from collections import Counter
from concurrent.futures import Future
from functools import lru_cache
import gzip
import hashlib
import json
import math
import mimetypes
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from org.metadatacenter.util import atomic_file

PAGE = Path(__file__).resolve().parents[2] / 'assets' / 'ui-review-board' / 'index.html'
STATUSES = ('approved', 'needs-fix', 'deferred', 'option')
IMAGE_TYPES = ('.png', '.jpg', '.jpeg', '.webp')
DEFAULT_PORT = 47831
# The applications the review catalog captures, by the name a capture records and the name a person
# reads, in the order the board lists them.
APP_NAMES = {'designer': 'Designer', 'field-designer': 'Field Designer', 'workspace': 'Workspace',
             'metadata-editor': 'Metadata Editor', 'openview': 'OpenView'}
ANSWERS = 'answers.json'
LOOPBACK = ('127.0.0.1', 'localhost', '::1')
BODY_LIMIT = 20000
_BOARD_WRITES = threading.Lock()
# What a write raises once the browser has closed its end of the connection.
_CLIENT_GONE = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)
_ID = re.compile(r'^[\w./:@-]{1,300}$')
# A suggestion is offered from SUGGEST and called likely from LIKELY. Both were set by scoring every
# pair of findings across six retained Designer runs: above 0.6 the pairs were the same problem.
SUGGEST, LIKELY = 0.5, 0.65
_STOP = frozenset('''a an the of to in on at and or for with is are its it as by from be not than that
this into below above beside sits stays when while which their there these those was were has have
but so if then same only one two each other more less no can may should would could does do'''.split())


def read_json(path):
    return json.loads(Path(path).read_text())


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_json(path, value, indent=2, ensure_ascii=False)


def board_dir(reports):
    return Path(reports) / 'ui-review-board'


def _written(path):
    """When a file was written: a time to order by, and the local time to show.

    Local time repeats an hour each autumn, so it cannot order two files.
    """
    modified = Path(path).stat().st_mtime
    return {'modified': modified, 'updated': time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(modified))}


def _optional(path, kind=dict):
    """The value a file holds, or None when it holds none of this kind."""
    try:
        value = read_json(path)
    except (OSError, ValueError):
        return None
    return value if isinstance(value, kind) else None


def _stored(path, *sections):
    """What a write to one of the person's stores starts from.

    A store that cannot be read holds answers a person can still recover. Starting from an empty
    one would write over them, so the write is refused and the file stays as it is.
    """
    try:
        value = read_json(path)
        if not isinstance(value, dict) or not all(isinstance(value.get(section, {}), dict) for section in sections):
            raise ValueError('it does not hold ' + ' and '.join(sections))
    except FileNotFoundError:
        value = {}
    except (OSError, ValueError) as error:
        raise ValueError(f'Nothing was recorded, because {path} cannot be read: {error}. Repair or move that file.') from error
    return {**value, **{section: value.get(section, {}) for section in sections}}


def _number(value):
    """A measurement from a capture, or None for anything that is not one."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


@lru_cache(maxsize=8192)
def _digest(path, *identity):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def file_digest(path):
    """The SHA-256 of a file, computed again only once the file has changed."""
    stat = Path(path).stat()
    return _digest(str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino)


def designer_area(state_ids):
    """The part of the Designer a finding concerns, from the states it names."""
    if any('term-picker' in state for state in state_ids):
        return 'Term picker'
    # A Designer state with Preview open names "preview" too; only findings on Preview alone belong to CEE.
    if state_ids and all('preview' in state for state in state_ids):
        return 'CEE Preview'
    return 'Designer'


def state_group(state_id):
    """A catalog family for browsing captured states; only a navigation aid."""
    for prefix, name in (('term-picker', 'Term picker'), ('type-', 'Field types'), ('required', 'Required fields'),
                         ('server-findings', 'Save and recovery'), ('draft', 'Save and recovery'),
                         ('save', 'Save and recovery'), ('saved', 'Save and recovery'), ('reopened', 'Save and recovery'),
                         ('width-', 'Widths and panels'), ('both-panels', 'Widths and panels'),
                         ('phone-', 'Widths and panels'), ('configuration-end', 'Widths and panels')):
        if state_id.startswith(prefix):
            return name
    return 'Creation controls' if 'creation' in state_id else 'Other states'


def _app_from_path(relative):
    """Captures made before the catalog covered several applications record none; they were all Designer."""
    for app in ('field-designer', 'metadata-editor', 'workspace', 'openview', 'designer'):
        if app in relative:
            return app
    return 'designer'


def discover_runs(reports):
    """Every retained review the board can show, newest first."""
    reports = Path(reports)
    runs = []
    for report_path in sorted((reports / 'ui-review-coordinator').glob('*/report.json')):
        report = _optional(report_path)
        if not isinstance(report, dict) or 'findings' not in report:
            continue
        directory = report_path.parent
        runner = _optional(directory / 'runner.json') or {}
        capture = _optional(directory / 'packet' / 'capture.json') or {}
        groups = report.get('findings', []) + report.get('designDecisions', []) + report.get('dismissed', [])
        runs.append({'id': 'coordinated/' + directory.name, 'kind': 'coordinated', 'name': directory.name,
                     'targeted': bool(report.get('targeted')),
                     'app': report.get('app', 'designer'), 'profile': capture.get('profile', ''),
                     'verdict': report.get('verdict', ''), 'coverage': report.get('coverage', {}),
                     'runner': runner.get('runner', ''), 'model': runner.get('requestedModel', ''),
                     'findings': len(groups), 'confirmed': len(report.get('findings', [])),
                     **_written(report_path)})
    for review_path in sorted((reports / 'ui-review').glob('**/review.json')):
        directory = review_path.parent
        review, capture = _optional(review_path), _optional(directory / 'capture.json')
        if not isinstance(review, dict) or not isinstance(capture, dict):
            continue
        relative = directory.relative_to(reports / 'ui-review').as_posix()
        runs.append({'id': 'single/' + relative, 'kind': 'single', 'name': relative,
                     'app': capture.get('app') or _app_from_path(relative), 'profile': capture.get('profile', ''),
                     'verdict': '', 'coverage': {'captured': len(capture.get('states', [])),
                                                 'assessed': len(review.get('inspectedStates', []))},
                     'runner': review.get('reviewer', 'single reviewer'), 'model': '',
                     'findings': len(review.get('findings', [])), **_written(review_path)})
    return sorted(runs, key=lambda run: run['modified'], reverse=True)


def _run_directory(reports, run_id):
    kind, _, name = run_id.partition('/')
    base = {'coordinated': Path(reports) / 'ui-review-coordinator', 'single': Path(reports) / 'ui-review'}.get(kind)
    if base is None or not name:
        raise ValueError('Unknown review: ' + run_id)
    directory = (base / name).resolve()
    if base.resolve() not in directory.parents:
        raise ValueError('Unknown review: ' + run_id)
    return kind, directory


def image_url(reports, path):
    return '/image?path=' + quote(Path(path).resolve().relative_to(Path(reports).resolve()).as_posix())


def _captions(*findings):
    """What each cited image shows, as reviewers caption it; the first caption of an image wins."""
    captions = {}
    for finding in findings:
        for caption in finding.get('evidenceCaptions') or []:
            if isinstance(caption, dict) and isinstance(caption.get('file'), str) and isinstance(caption.get('caption'), str):
                captions.setdefault(caption['file'], caption['caption'])
    return captions


def _screens(directory):
    """For a coordinated review, each image's state and the reviewer's own note on that state.

    A review made before findings had to caption their images still says what each screen shows: every
    state's assessment opens with the reviewer's description of it, which serves as the caption.
    """
    capture = _optional(directory / 'packet' / 'capture.json') or {}
    coverage = _optional(directory / 'coverage.json') or {}
    notes = {row.get('id'): (row.get('assessment') or {}).get('visualObservation', '') for row in coverage.get('states', [])}
    screens = {}
    for state in capture.get('states', []):
        crops = state.get('crops', [])
        for name in [state.get('screenshot'), *crops]:
            if isinstance(name, str):
                part = '' if name == state.get('screenshot') else Path(name).stem[len(state['id']):].strip('-').replace('-', ' ')
                screens[name] = {'title': state['id'] + (f', {part}' if part else ''), 'note': notes.get(state['id'], '')}
    return screens


def _images(reports, root, names, captions=None, screens=None):
    # Later single reviews cite evidence as {path, sha256}; earlier ones cite the file name alone.
    names = [name.get('path') if isinstance(name, dict) else name for name in names]
    captions, screens = captions or {}, screens or {}
    images = []
    for name in names:
        if not (isinstance(name, str) and Path(name).suffix.lower() in IMAGE_TYPES and (root / name).is_file()):
            continue
        if not (root / name).resolve().is_relative_to(Path(reports).resolve()):
            continue  # The board serves only what the reports hold, so there is nothing to link to.
        screen = screens.get(name, {})
        caption = captions.get(name, '')
        images.append({'src': image_url(reports, root / name), 'label': screen.get('title') or name,
                       'caption': caption or screen.get('note', ''), 'screenNote': not caption and bool(screen.get('note'))})
    return images


def _occurrence(reports, root, finding):
    verification = finding.get('verification') or {}
    return {'id': finding['id'], 'title': finding['title'], 'observed': finding.get('observed', ''),
            'expected': finding.get('expected', ''), 'impact': finding.get('impact', ''),
            'steps': finding.get('steps', []), 'states': finding.get('stateIds', []),
            'severity': finding.get('severity', ''), 'kind': finding.get('kind', ''),
            'verifier': verification.get('decision', 'unverified'), 'verifierReason': verification.get('reason', ''),
            'calibrated': finding.get('calibrated'), 'images': _images(reports, root, finding.get('evidence', []), _captions(finding))}


def run_contents(reports, run_id, suggest=True):
    """A review's findings, as items a person can answer, and its per-state assessments.

    Without `suggest`, no finding carries the answered issues it resembles, which take comparing
    every finding with every linked one.
    """
    kind, directory = _run_directory(reports, run_id)
    if kind == 'coordinated':
        report = read_json(directory / 'report.json')
        packet = directory / 'packet'
        screens = _screens(directory)
        items = []
        for section, groups in (('findings', report.get('findings', [])), ('designDecisions', report.get('designDecisions', [])),
                                ('dismissed', report.get('dismissed', []))):
            for group in groups:
                occurrences = [_occurrence(reports, packet, o) for o in group.get('occurrences', [group])]
                status = {'findings': 'confirmed', 'dismissed': 'dismissed'}.get(section) or (
                    'design' if group.get('kind') == 'design-proposal' else 'uncertain')
                if section == 'designDecisions' and not group.get('verification'):
                    status = 'not-verified'
                items.append({'id': run_id + '/' + group['id'], 'title': re.sub(r'^\d+[.)]\s*', '', group['title']),
                              'summary': group.get('observed', ''), 'status': status,
                              'target': group.get('target', ''), 'category': group.get('category', ''),
                              'severity': group.get('severity', ''),
                              'provisional': not group.get('calibrated', False) and section != 'dismissed',
                              'area': designer_area(group.get('stateIds', [])) if report.get('app', 'designer') == 'designer'
                              else APP_NAMES.get(report.get('app'), report.get('app', '')),
                              'states': group.get('stateIds', []), 'occurrences': occurrences,
                              'images': _images(reports, packet, group.get('evidence', []),
                                                _captions(group, *group.get('occurrences', [])), screens)})
        coverage = _optional(directory / 'coverage.json') or {'states': []}
        states = []
        for row in coverage.get('states', []):
            assessment = row.get('assessment') or {}
            aspects = assessment.get('aspects') or {}
            raised = [name for name, value in aspects.items() if value.get('status') in ('concern', 'uncertain')]
            states.append({'id': run_id + '/state/' + row['id'], 'title': row['id'], 'group': state_group(row['id']),
                           'selfIdentified': True,
                           'summary': assessment.get('visualObservation', ''), 'status': 'raised' if raised else 'passed',
                           'raised': raised, 'aspects': aspects, 'calibrated': row.get('calibrated'),
                           'images': _images(reports, packet, list(row.get('images', {})))})
        app = report.get('app', 'designer')
        if suggest:
            _suggest(answers(reports), items, app)
        _sharing_notes(reports, items + states)
        return {'run': run_id, 'app': app, 'items': items, 'states': states, 'blockers': report.get('blockers', [])}
    review = read_json(directory / 'review.json')
    capture = _optional(directory / 'capture.json') or {}
    app = capture.get('app') or _app_from_path(run_id.partition('/')[2])
    items = [{'id': run_id + '/' + f['id'], 'title': f['title'], 'summary': f.get('observed', ''),
              'target': f.get('target', ''), 'category': f.get('category', ''),
              'status': 'not-verified', 'severity': str(f.get('severity', '')), 'provisional': False,
              'area': directory.name, 'states': [], 'images': _images(reports, directory, f.get('evidence', []), _captions(f)),
              'occurrences': [{**_occurrence(reports, directory, {**f, 'stateIds': []}), 'verifier': 'unverified'}]}
             for f in review.get('findings', [])]
    if suggest:
        _suggest(answers(reports), items, app)
    _sharing_notes(reports, items)
    return {'run': run_id, 'app': app, 'items': items, 'states': [], 'blockers': []}


PROFILE_ORDER = ('chromium', 'webkit-touch')


def discover_captures(reports):
    """Every capture under ui-review that holds states, newest first: named runs and the frontend build's."""
    root = Path(reports) / 'ui-review'
    captures = []
    for path in root.glob('**/capture.json'):
        capture = _optional(path) or {}
        states = capture.get('states')
        # A state is found by its identifier everywhere, so a capture without one cannot be shown.
        if not isinstance(states, list) or not states or not all(
                isinstance(state, dict) and isinstance(state.get('id'), str) for state in states):
            continue
        relative = path.parent.relative_to(root).as_posix()
        coverage = _optional(path.parent / 'coverage.json') or {}
        scenarios = coverage.get('scenarios', [])
        ids = {s['id'] for s in states}
        missing = [s['id'] for s in scenarios if s.get('capture') != 'captured' or s['id'] not in ids]
        unavailable = [s['id'] for s in states if not _capture_image(path.parent, s.get('screenshot'))]
        problems = [str(row.get('error', row)) if isinstance(row, dict) else str(row)
                    for row in capture.get('incomplete', [])]
        problems.extend('Browser: ' + str(error) for error in capture.get('runtimeErrors', []))
        problems.extend('Cleanup: ' + str(error) for error in capture.get('cleanupErrors', []))
        if len(ids) != len(states):
            problems.append('Duplicate captured state IDs')
        provenance = capture.get('provenance') or {}
        complete = bool(scenarios) and not (missing or unavailable or problems)
        verified = provenance.get('current') is True and capture.get('servedVerified') is True
        status = 'complete' if complete and verified else 'partial' if missing or unavailable or problems else 'unverified'
        captures.append({'id': relative, 'app': capture.get('app') or _app_from_path(relative),
                         'profile': capture.get('profile') or 'chromium',
                         'states': len(states) - len(unavailable), **_written(path),
                         'status': status, 'required': len(scenarios), 'missing': missing,
                         'unavailable': unavailable, 'problems': problems,
                         'build': str(provenance.get('build') or ''), 'catalog': capture.get('catalogSha256', ''),
                         'verifiedAtCapture': verified})
    return sorted(captures, key=lambda capture: capture['modified'], reverse=True)


def _capture_image(directory, name):
    if not isinstance(name, str):
        return None
    path = (directory / name).resolve()
    return path if path.parent == directory.resolve() and path.suffix.lower() in IMAGE_TYPES and path.is_file() else None


def latest_captures(reports, captures=None):
    """Prefer complete, verified-at-capture evidence; never imply it is today's deployment."""
    latest = {}
    for capture in discover_captures(reports) if captures is None else captures:
        key = capture['profile'], capture['app']
        previous = latest.get(key)
        if previous is None or previous['status'] != 'complete' and capture['status'] == 'complete':
            latest[key] = capture
    return latest


def screens(reports, profile, selected=()):
    """Every state of the newest capture of each application under one profile, in catalog order."""
    available = discover_captures(reports)
    latest = latest_captures(reports, available)
    notes = (_optional(board_dir(reports) / 'screen-notes.json') or {}).get('notes', {})
    for identifier in selected:
        chosen = next((c for c in available if c['id'] == identifier and c['profile'] == profile), None)
        if chosen is None:
            raise ValueError('Unknown capture for this profile')
        latest[(profile, chosen['app'])] = chosen
    order = [app for app in APP_NAMES if (profile, app) in latest]
    out = []
    for app in order:
        meta = latest[(profile, app)]
        directory = Path(reports) / 'ui-review' / meta['id']
        capture = _optional(directory / 'capture.json') or {}
        catalog = _optional(directory / 'collector.json') or {}
        definitions = {s['id']: s for s in catalog.get('scenarios', [])}
        if not definitions:
            definitions = {s['id']: s for s in (_optional(directory / 'coverage.json') or {}).get('scenarios', [])}
        previous = next((c for c in available if c['app'] == app and c['profile'] == profile
                         and c['status'] == 'complete' and c['modified'] < meta['modified']), None)
        prior_dir = Path(reports) / 'ui-review' / previous['id'] if previous else None
        prior = (_optional(prior_dir / 'capture.json') or {}) if prior_dir else {}
        prior_states = {s['id']: s for s in prior.get('states', [])}
        seen_images = {}
        states = []
        for state in capture.get('states', []):
            shot = state.get('screenshot')
            if not _capture_image(directory, shot):
                continue
            definition = definitions.get(state['id'], {})
            viewport = state.get('viewport') if isinstance(state.get('viewport'), dict) else {}
            viewport = {side: _number(viewport.get(side)) for side in ('width', 'height')}
            width = viewport['width'] or _number(definition.get('width'))
            category = definition.get('category', '')
            group = state_group(state['id']) if app == 'designer' else human_title(category or 'Other states')
            if group == 'Other states' and category and category != 'authoring':
                group = human_title(category)
            digest = image_digest(directory, capture, shot)
            before = prior_states.get(state['id'])
            before_image = _capture_image(prior_dir, before.get('screenshot')) if before else None
            change = ('unchanged' if digest == image_digest(prior_dir, prior, before['screenshot']) else 'changed') if before_image else ('new' if previous else 'no-baseline')
            identity = screen_identity(capture, state, digest)
            states.append({'id': state['id'], 'title': state.get('title') or definition.get('title') or human_title(state['id']),
                           'description': state.get('description') or definition.get('description', ''),
                           'group': group, 'width': width, 'viewport': viewport if all(viewport.values()) else None,
                           'required': state['id'] in definitions,
                           'note': state.get('note', ''), 'diagnostic': state['id'].endswith('-unreached'),
                           'change': change, 'previous': image_url(reports, before_image) if before_image else None,
                           'imageSha256': digest, 'duplicateOf': seen_images.get(digest), 'evidenceId': identity, 'human': notes.get(identity),
                           'src': image_url(reports, directory / shot)})
            seen_images.setdefault(digest, state['id'])
        present = {s['id'] for s in states}
        absent = dict.fromkeys([*meta['missing'], *meta['unavailable'], *(s for s in prior_states if s not in present)])
        for identifier in absent:
            if identifier in present:
                continue
            before = prior_states.get(identifier)
            before_image = _capture_image(prior_dir, before.get('screenshot')) if before else None
            definition = definitions.get(identifier, {})
            states.append({'id': identifier, 'title': definition.get('title') or human_title(identifier),
                           'group': human_title(definition.get('category', 'Other states')),
                           'width': _number(definition.get('width')), 'src': None,
                           'change': 'missing' if identifier in definitions or identifier in meta['unavailable'] else 'removed',
                           'previous': image_url(reports, before_image) if before_image else None,
                           'note': 'No image in this capture. This state was not inspected.'})
        choices = [c for c in available if c['profile'] == profile and c['app'] == app]
        coverage_rows = {}
        by_id = {s['id']: s for s in states}
        for identifier, definition in definitions.items():
            screen = by_id.get(identifier, {})
            group = screen.get('group') or human_title(definition.get('category', 'Other states'))
            row = coverage_rows.setdefault(group, {'group': group, 'required': 0, 'captured': 0, 'inspected': 0, 'widths': {}})
            row['required'] += 1
            row['captured'] += bool(screen.get('src'))
            row['inspected'] += (screen.get('human') or {}).get('status') == 'inspected'
            width = str(screen.get('width') or _number(definition.get('width')) or 'unspecified')
            cell = row['widths'].setdefault(width, {'required': 0, 'captured': 0})
            cell['required'] += 1
            cell['captured'] += bool(screen.get('src'))
        out.append({**meta, 'name': APP_NAMES[app], 'screens': states, 'choices': choices,
                    'coverageRows': list(coverage_rows.values()),
                    'previousCapture': previous,
                    'newerAvailable': choices[0]['id'] != meta['id']})
    return out


def human_title(identifier):
    words = re.sub(r'-(1440|1100|1024|900|768|375)$', '', identifier).replace('-', ' ')
    return words[:1].upper() + words[1:]


def image_digest(directory, capture, name):
    digest = capture.get('files', {}).get(name)
    return digest if isinstance(digest, str) else file_digest(directory / name)


def screen_identity(capture, state, screenshot_digest):
    files = capture.get('files', {})
    evidence = {k: files.get(state.get(k)) for k in ('aria', 'metrics', 'checks')}
    evidence['crops'] = {name: files.get(name) for name in state.get('crops', [])}
    value = {'app': capture.get('app', 'designer'), 'profile': capture.get('profile', 'chromium'),
             'state': state, 'image': screenshot_digest, 'evidence': evidence}
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def record_screen_note(reports, body):
    """Human inspection is scoped to exact evidence, independently of model findings."""
    capture_meta = next((c for c in discover_captures(reports) if c['id'] == body.get('capture')), None)
    if not capture_meta:
        raise ValueError('Unknown capture')
    directory = Path(reports) / 'ui-review' / capture_meta['id']
    capture = read_json(directory / 'capture.json')
    state = next((s for s in capture['states'] if s['id'] == body.get('state')), None)
    if not state or not _capture_image(directory, state.get('screenshot')):
        raise ValueError('No captured screen to annotate')
    identity = screen_identity(capture, state, image_digest(directory, capture, state['screenshot']))
    if identity != body.get('evidenceId'):
        raise ValueError('The evidence changed; reload before recording an inspection')
    status, note = body.get('status'), body.get('note', '')
    if status not in ('inspected', 'attention', 'bookmark', None) or not isinstance(note, str) or len(note) > 10000:
        raise ValueError('Invalid screen note')
    path = board_dir(reports) / 'screen-notes.json'
    store = _stored(path, 'notes')
    if body.get('clear'):
        store['notes'].pop(identity, None)
    else:
        store['notes'][identity] = {'status': status, 'note': note, 'capture': capture_meta['id'],
                                  'state': state['id'], 'at': time.strftime('%Y-%m-%dT%H:%M:%S')}
    write_json(path, store)
    return store['notes'].get(identity)


def decision_problems(reports, decision):
    """What keeps a decision from being put to a person, in the form every decision takes.

    A decision asks one question, says how a user reaches the situation it concerns and what is
    going on there, and walks through the screens that show it, each with a title and a caption
    saying what that screen shows. It offers at least two options, at most one of them recommended.
    """
    def text(value):
        return isinstance(value, str) and value.strip()
    problems = []
    if not text(decision.get('summary')) or not decision['summary'].strip().endswith('?'):
        problems.append('no question: the summary must ask one, ending in a question mark')
    if not text(decision.get('background')):
        problems.append('no background saying how a user reaches this and what is going on')
    steps = decision.get('steps')
    if not isinstance(steps, list) or not steps:
        problems.append('no screens: steps must list each screenshot with a title and a caption')
    else:
        for number, step in enumerate(steps, 1):
            if not isinstance(step, dict):
                problems.append(f'screen {number} is not a step')
                continue
            if not (isinstance(step.get('path'), str) and (Path(reports) / step['path']).is_file()) and not isinstance(step.get('screen'), dict):
                problems.append(f'screen {number} has no screenshot at {step.get("path")!r}')
            if not text(step.get('title')):
                problems.append(f'screen {number} has no title')
            if not text(step.get('caption')):
                problems.append(f'screen {number} has no caption saying what it shows')
    options = decision.get('options') if isinstance(decision.get('options'), list) else []
    if len([o for o in options if isinstance(o, dict) and text(o.get('label'))]) < 2:
        problems.append('fewer than two options')
    if len([o for o in options if isinstance(o, dict) and o.get('recommended')]) > 1:
        problems.append('more than one recommended option')
    return problems


def _decision_image(reports, step, captures, manifests):
    """Resolve a decision's screen, without rewriting its reviewed caption or evidence."""
    root = Path(reports).resolve()
    # A step names its screen by the path of a retained screenshot, by a reference, or by both.
    path = step.get('path') if isinstance(step.get('path'), str) else ''
    reference = step.get('screen') if isinstance(step.get('screen'), dict) else {}
    original = root / path
    exists = original.is_file() and original.resolve().is_relative_to(root)
    image = {'src': image_url(reports, original) if exists else None,
             'label': step.get('title') or (original.stem if path else reference.get('state')) or 'Screen',
             'caption': step.get('caption', ''), 'originalSrc': image_url(reports, original) if exists else None}

    def manifest(directory):
        if directory not in manifests:
            manifests[directory] = _optional(directory / 'capture.json') or {}
        return manifests[directory]

    old = manifest(original.parent) if exists else {}
    state = next((s for s in old.get('states', []) if s.get('screenshot') == original.name), None)
    identifier = reference.get('state') or (state or {}).get('id')
    def unavailable(reason):
        if exists:
            image['caption'] = 'Historical capture. ' + reason + ' ' + step.get('caption', '')
        return image if exists else None, image['label'] + ': ' + reason
    if step.get('followLatest') is False or not identifier:
        return (image, None) if exists else (unavailable('No matching screenshot on this machine.') if reference else (None, None))
    app = reference.get('app') or old.get('app') or _app_from_path(str(original.parent))
    profile = reference.get('profile') or old.get('profile') or 'chromium'
    latest = next((c for c in captures if c['app'] == app and c['profile'] == profile
                   and c['status'] == 'complete'), None)
    if not latest:
        return (image, None) if exists else unavailable('No complete verified capture on this machine; screenshots are not synchronized.')
    directory = root / 'ui-review' / latest['id']
    if not reference and exists:
        if latest['modified'] < (original.parent / 'capture.json').stat().st_mtime or directory == original.parent:
            return image, None
    current = manifest(directory)
    selected = next((s for s in current.get('states', []) if s['id'] == identifier), None)
    shot = _capture_image(directory, selected.get('screenshot')) if selected else None
    if not shot:
        return unavailable('latest capture has no matching screen; historical evidence retained')
    digest = file_digest(shot)
    if current.get('files', {}).get(shot.name) != digest:
        return unavailable('newer screenshot checksum is missing or invalid')
    original_digest = reference.get('imageSha256') or (file_digest(original) if exists else None)
    changed = digest != original_digest
    image.update(src=image_url(reports, shot), capture=latest['id'], state=identifier,
                 imageSha256=digest, changed=changed)
    if changed:
        description = selected.get('note') or selected.get('description') or selected.get('title') or image['label']
        image['caption'] = f'Capture {latest["updated"]} ({profile}). {description}'
        return image, ('These screenshots differ from the original review. '
                       'Check that the question and background still apply. Existing answers are preserved')
    return image, None


def decisions(reports, captures=None):
    """Design decisions put to the person, with their options; kept in the board's own store.

    A decision walks through its screens as steps, each a screenshot with a title and a caption
    saying what the screen shows. A plain list of evidence paths is still read, captioned by name,
    and reported as a problem, like any other departure from that form.
    """
    value = _optional(board_dir(reports) / 'decisions.json') or {'decisions': []}
    captures = discover_captures(reports) if captures is None else captures
    manifests = {}
    conflicts = _optional(board_dir(reports) / 'sharing/conflicts.json', list) or []
    out = []
    for decision in value.get('decisions', []):
        steps = decision.get('steps') or [{'path': path, 'title': Path(path).stem} for path in decision.get('evidence', [])]
        steps = [step for step in steps if isinstance(step, dict)]
        images, problems = [], decision_problems(reports, decision)
        for step in steps:
            if not isinstance(step.get('path'), str) and not isinstance(step.get('screen'), dict):
                continue
            image, problem = _decision_image(reports, step, captures, manifests)
            if image:
                images.append(image)
            if problem and problem not in problems:
                problems.append(problem)
        for conflict in conflicts:
            if conflict['key'] in ('decision/' + decision['slug'], 'answer/decision/' + decision['slug']):
                problems.append('Concurrent shared edits from ' + ', '.join(conflict['machines']) + '; all revisions retained. Record the intended answer again after reviewing them.')
        out.append({**decision, 'id': 'decision/' + decision['slug'], 'images': images, 'selfIdentified': True,
                    'problems': problems})
    _sharing_notes(reports, out)
    return out


def _sharing_notes(reports, items):
    """Use the existing evidence-note area only for actual synchronization limitations."""
    folder = board_dir(reports)
    status = _optional(folder / 'sharing/status.json') or {}
    conflicts = _optional(folder / 'sharing/conflicts.json', list) or []
    host = _optional(Path(reports) / 'test-monitor/machine.json') or {}
    for item in items:
        identifier = item.get('issue') or item['id']
        key = identifier if identifier.startswith(('decision/', 'machine/')) else 'machine/' + host.get('id', '') + '/' + identifier
        notes = []
        if status.get('error'):
            notes.append('Review metadata synchronization: ' + status['error'])
        if any(c['key'] == 'answer/' + key for c in conflicts):
            notes.append('Concurrent shared answers exist. All revisions are retained; review them and record the intended answer again.')
        if notes:
            item['note'] = ' '.join([item.get('note', ''), *notes]).strip()


def answers(reports):
    """The person's answers: issues with their answer, and the findings linked to each issue."""
    stored = _optional(board_dir(reports) / ANSWERS) or {}
    return {'issues': stored.get('issues', {}), 'links': stored.get('links', {})}


def _words(text):
    words = []
    for word in re.findall(r'[a-z0-9]+', text.lower()):
        if word in _STOP or len(word) < 2:
            continue
        words.append(word[:-1] if len(word) > 4 and word.endswith('s') else word)
    return words


def _profile(finding):
    """What a finding is compared by: its wording, weighting title and target over the observation."""
    text = ' '.join([finding.get('title', '')] * 2 + [finding.get('target', '')] * 2 + [finding.get('summary', '')])
    return Counter(_words(text)), set(finding.get('states', [])), finding.get('category', '')


def _suggest(store, items, app):
    """Give each unlinked finding the answered issues it most resembles, best first.

    Wording is compared by cosine similarity and states by Jaccard overlap, each weighted by inverse
    frequency over this review and the linked findings, since a word or state that most findings
    share says little about which problem a finding describes.
    """
    links = {key: link for key, link in store['links'].items() if link.get('app') == app}
    for item in items:
        item['issue'] = store['links'].get(item['id'], {}).get('issue')
        item['matches'] = []
    candidates = [item for item in items if not item['issue']]
    if not links or not candidates:
        return
    profiles = {key: _profile(link) for key, link in links.items()}
    profiles.update({item['id']: _profile(item) for item in items})
    total = len(profiles)
    words = Counter(word for counts, _, _ in profiles.values() for word in counts)
    states = Counter(state for _, ids, _ in profiles.values() for state in ids)

    def vector(counts):
        weighted = {word: count * math.log(1 + total / words[word]) for word, count in counts.items()}
        norm = math.sqrt(sum(value * value for value in weighted.values())) or 1
        return {word: value / norm for word, value in weighted.items()}

    def overlap(first, second):
        weight = lambda ids: sum(math.log(1 + total / states[state]) for state in ids)
        union = weight(first | second)
        return weight(first & second) / union if union else 0

    vectors = {key: vector(counts) for key, (counts, _, _) in profiles.items()}
    for item in candidates:
        _, item_states, item_category = profiles[item['id']]
        best = {}
        for key, link in links.items():
            if key == item['id'] or link['issue'] not in store['issues']:
                continue
            _, link_states, link_category = profiles[key]
            text = sum(value * vectors[key].get(word, 0) for word, value in vectors[item['id']].items())
            score = 0.55 * text + 0.35 * overlap(item_states, link_states) + 0.10 * (item_category == link_category and bool(item_category))
            best[link['issue']] = max(score, best.get(link['issue'], 0))
        item['matches'] = [{'issue': issue, 'title': store['issues'][issue].get('title', issue), 'score': round(score, 2),
                            'likely': score >= LIKELY}
                           for issue, score in sorted(best.items(), key=lambda pair: -pair[1]) if score >= SUGGEST][:3]


def _locate(reports, item_id):
    """The answerable item an identifier names; refuses any identifier the board did not offer."""
    if item_id.startswith('decision/'):
        found = next((d for d in decisions(reports) if d['id'] == item_id), None)
        if found:
            return found, None
    else:
        run_id = item_id.rsplit('/', 1)[0]
        try:
            contents = run_contents(reports, run_id, suggest=False)
        except (OSError, ValueError, KeyError):
            contents = None
        found = next((i for i in contents['items'] if i['id'] == item_id), None) if contents else None
        if found:
            return found, contents['app']
        run_id = item_id.split('/state/', 1)[0]
        try:
            contents = run_contents(reports, run_id, suggest=False) if '/state/' in item_id else None
        except (OSError, ValueError, KeyError):
            contents = None
        found = next((s for s in contents['states'] if s['id'] == item_id), None) if contents else None
        if found:
            return found, contents['app']
    raise ValueError('No such item: ' + item_id)


def _snapshot(item, app, issue):
    """Enough of a linked finding to suggest its issue for findings that later runs report."""
    return {'issue': issue, 'app': app, 'title': item['title'], 'target': item.get('target', ''),
            'category': item.get('category', ''), 'summary': item.get('summary', ''),
            'states': item.get('states', []), 'at': time.strftime('%Y-%m-%dT%H:%M:%S')}


def _mint(store, app):
    taken = [int(key.rsplit('-', 1)[1]) for key in store['issues']
             if key.startswith(app + '-') and key.rsplit('-', 1)[1].isdigit()]
    return f'{app}-{max(taken, default=0) + 1:04}'


def _drop_orphan(store, issue):
    if issue and not issue.startswith('decision/') and '/state/' not in issue and not any(
            link['issue'] == issue for link in store['links'].values()):
        store['issues'].pop(issue, None)


def record_answer(reports, body):
    from org.metadatacenter.review_history_sync import editing
    with editing(reports, body.get('id') if isinstance(body, dict) else None):
        return _record_answer(reports, body)


def _record_answer(reports, body):
    """Store one answer, link, or clear, and return the whole store.

    An answer to an unlinked finding opens an issue for it. A link joins a finding to an issue
    already answered, so the finding shows that answer. A clear detaches a finding from its issue,
    and drops the issue once no finding is linked to it.
    """
    if not isinstance(body, dict) or not isinstance(body.get('id'), str) or not _ID.match(body['id']):
        raise ValueError('An answer needs a valid item identifier')
    item_id = body['id']
    item, app = _locate(reports, item_id)
    own = bool(item.get('selfIdentified'))
    store = _stored(board_dir(reports) / ANSWERS, 'issues', 'links')
    current = item_id if own else store['links'].get(item_id, {}).get('issue')
    if body.get('clear'):
        if own:
            store['issues'].pop(item_id, None)
        else:
            store['links'].pop(item_id, None)
            _drop_orphan(store, current)
    elif 'link' in body:
        issue = body['link']
        if own or not isinstance(issue, str) or issue not in store['issues'] or issue.startswith('decision/') or '/state/' in issue:
            raise ValueError('A finding can be linked only to an issue another finding answers')
        store['links'][item_id] = _snapshot(item, app, issue)
        if current != issue:
            _drop_orphan(store, current)
    else:
        status = body.get('status')
        if status not in STATUSES:
            raise ValueError('Unknown answer: ' + str(status))
        option, note = body.get('option'), body.get('note') or ''
        if status == 'option' and not (isinstance(option, str) and option):
            raise ValueError('Choosing an option needs the option')
        if not isinstance(note, str) or len(note) > 4000:
            raise ValueError('A note must be text of at most 4000 characters')
        issue = current or _mint(store, app)
        if not own and item_id not in store['links']:
            store['links'][item_id] = _snapshot(item, app, issue)
        previous = store['issues'].get(issue, {})
        store['issues'][issue] = {'title': previous.get('title', item['title']), 'app': app or 'decision',
                                  'status': status, 'option': option if status == 'option' else None,
                                  'note': note, 'at': time.strftime('%Y-%m-%dT%H:%M:%S')}
    write_json(board_dir(reports) / ANSWERS, store)
    return store


class Shared:
    """An operation that callers who arrive while it runs share, rather than each running it again."""

    def __init__(self, operation):
        self.operation, self.lock, self.running = operation, threading.Lock(), None

    def __call__(self):
        with self.lock:
            outcome, first = self.running or Future(), self.running is None
            self.running = outcome
        if first:
            try:
                outcome.set_result(self.operation())
            except BaseException as error:
                outcome.set_exception(error)
            finally:
                with self.lock:
                    self.running = None
        return outcome.result()


def make_handler(reports):
    reports = Path(reports).resolve()
    from org.metadatacenter.test_history_view import HistoryView, SnapshotExpired
    home = reports.parent.parent
    ci = None if reports == home / '.cedar/reports' else reports / 'local-ci'
    history = HistoryView(home, reports, ci)
    # Only the estate's own report root shares history through Nexus; a custom root is isolated.
    shared = reports == home / '.cedar/reports'
    from org.metadatacenter.util.InvocationContext import invocation_environment
    environment = dict(invocation_environment())

    def exchange():
        from org.metadatacenter.test_history_sync import sync_now
        return sync_now(home, environment)
    exchange = Shared(exchange)

    class Handler(BaseHTTPRequestHandler):
        def respond(self, code, body, kind='application/json; charset=utf-8', cache='no-store', encoding=None):
            self.send_response(code)
            self.send_header('Content-Type', kind)
            self.send_header('Cache-Control', cache)
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Length', str(len(body)))
            if encoding:
                self.send_header('Content-Encoding', encoding)
                self.send_header('Vary', 'Accept-Encoding')
            try:
                self.end_headers()
                self.wfile.write(body)
            except _CLIENT_GONE:
                # A browser drops requests it no longer needs, such as the images of an item the
                # viewer has left. Nothing more can reach it, so the request ends without a response.
                self.close_connection = True

        def fail(self, code, message):
            self.respond(code, json.dumps({'error': message}).encode())

        def history_response(self, body):
            if any(part.strip().lower() == 'gzip' for part in self.headers.get('Accept-Encoding', '').split(',')):
                return self.respond(200, gzip.compress(body, compresslevel=1, mtime=0), encoding='gzip')
            return self.respond(200, body)

        def addressed(self):
            """Whether the request names this machine as its host.

            A page from elsewhere reaches a loopback server through a name of its own that resolves
            to 127.0.0.1. The browser then sends that name, and treats the answer as the page's.
            """
            try:
                return urlparse('//' + self.headers.get('Host', '')).hostname in LOOPBACK
            except ValueError:
                return False

        def from_board(self):
            """Whether a request that writes comes from this board's page or from a local program.

            A browser sends the origin of the page with every such request. A program sends none and
            says that it sends JSON, which a browser would not let a foreign page do unasked.
            """
            origin = self.headers.get('Origin')
            if origin is None:
                return self.headers.get('Content-Type', '').partition(';')[0].strip().lower() == 'application/json'
            return origin.lower() == 'http://' + self.headers.get('Host', '').lower()

        def body(self):
            try:
                length = int(self.headers.get('Content-Length') or 0)
            except ValueError:
                length = -1
            if length < 0:
                raise ValueError('Invalid content length')
            if length > BODY_LIMIT:
                raise ValueError('Answer too large')
            value = json.loads(self.rfile.read(length) or b'{}')
            if not isinstance(value, dict):
                raise ValueError('An answer must be a JSON object')
            return value

        def do_GET(self):
            if not self.addressed():
                return self.fail(403, 'The board answers only on this machine')
            url = urlparse(self.path)
            query = parse_qs(url.query)
            try:
                if url.path == '/':
                    return self.respond(200, PAGE.read_bytes(), 'text/html; charset=utf-8')
                if url.path == '/test-monitor.js':
                    return self.respond(200, (PAGE.parent/'test-monitor.js').read_bytes(), 'text/javascript; charset=utf-8')
                if url.path == '/api/test-history':
                    # Only Refresh records asks for current evidence. Opening Tests, choosing a
                    # machine and the minute's refresh show the last index while it is updated.
                    return self.history_response(history.index(query.get('machine', [None])[0], query.get('version', [None])[0],
                                                               current=query.get('current') == ['1']))
                if url.path == '/api/test-evidence':
                    result = history.evidence(query.get('version', [''])[0], query.get('id', [''])[0])
                    return self.history_response(json.dumps(result, separators=(',', ':')).encode())
                if url.path == '/api/test-rows':
                    try:
                        page = int(query.get('page', ['0'])[0])
                        page_size = int(query.get('pageSize', ['100'])[0])
                    except ValueError as error:
                        raise ValueError('Invalid page parameter') from error
                    result = history.rows(
                        query.get('version', [''])[0],
                        view=query.get('view', ['attention'])[0],
                        category=query.get('category', ['all'])[0],
                        query=query.get('q', [''])[0],
                        page=page,
                        page_size=page_size,
                    )
                    return self.history_response(json.dumps(result, separators=(',', ':')).encode())
                if url.path == '/api/test-runs':
                    result = history.runs(
                        query.get('version', [''])[0],
                        category=query.get('category', ['all'])[0],
                        query=query.get('q', [''])[0],
                    )
                    return self.history_response(json.dumps(result, separators=(',', ':')).encode())
                if url.path == '/api/test-run':
                    result = history.run_evidence(query.get('version', [''])[0], query.get('id', [''])[0])
                    return self.history_response(json.dumps(result, separators=(',', ':')).encode())
                if url.path == '/api/index':
                    captures = discover_captures(reports)
                    latest = latest_captures(reports, captures)
                    counts = {profile: sum(c['states'] for (p, _), c in latest.items() if p == profile) for profile in PROFILE_ORDER}
                    return self.respond(200, json.dumps({'runs': discover_runs(reports), 'decisions': decisions(reports, captures),
                                                         'answers': answers(reports), 'screens': counts}).encode())
                if url.path == '/api/run':
                    return self.respond(200, json.dumps(run_contents(reports, query.get('id', [''])[0])).encode())
                if url.path == '/api/screens':
                    return self.respond(200, json.dumps({'profile': query.get('profile', ['chromium'])[0],
                                                         'captures': screens(reports, query.get('profile', ['chromium'])[0], query.get('capture', []))}).encode())
                if url.path == '/image':
                    target = (reports / query.get('path', [''])[0]).resolve()
                    if reports not in target.parents or target.suffix.lower() not in IMAGE_TYPES or not target.is_file():
                        return self.fail(404, 'No such image')
                    return self.respond(200, target.read_bytes(), mimetypes.guess_type(target.name)[0] or 'image/png',
                                        'private, max-age=3600')
            except SnapshotExpired as error:
                return self.fail(409, str(error))
            except (OSError, ValueError, KeyError) as error:
                return self.fail(400, str(error))
            except Exception as error:
                return self.fail(500, f'{type(error).__name__}: {error}')
            self.fail(404, 'Not found')

        def do_POST(self):
            endpoint = urlparse(self.path).path
            if endpoint not in ('/api/answer', '/api/screen-note', '/api/test-sync'):
                return self.fail(404, 'Not found')
            if not self.addressed() or not self.from_board():
                return self.fail(403, 'Answers are accepted from this board only')
            if endpoint == '/api/test-sync' and not shared:
                return self.fail(404, 'This report root does not share history')
            try:
                body = self.body()
                if endpoint == '/api/test-sync':
                    result = exchange()
                else:
                    with _BOARD_WRITES:
                        result = (record_screen_note if endpoint == '/api/screen-note' else record_answer)(reports, body)
            except (ValueError, TypeError) as error:
                return self.fail(400, str(error))
            except Exception as error:
                return self.fail(500, f'{type(error).__name__}: {error}')
            self.respond(200, json.dumps(result).encode())

        def log_message(self, *args):
            pass

    return Handler


class _V6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def serve(reports, port=DEFAULT_PORT, printer=print):
    """Serve the board on 127.0.0.1 and, where available, ::1, until interrupted."""
    handler = make_handler(reports)
    primary = ThreadingHTTPServer(('127.0.0.1', port), handler)
    servers = [primary]
    from org.metadatacenter.test_history_sync import start_worker
    root = Path(reports).resolve()
    sync_stop = start_worker(root.parent.parent) if root == root.parent.parent / '.cedar/reports' else None
    try:
        secondary = _V6Server(('::1', primary.server_address[1]), handler)
        servers.append(secondary)
        threading.Thread(target=secondary.serve_forever, daemon=True).start()
    except OSError:
        pass
    printer(f'UI review board: http://localhost:{primary.server_address[1]}/ (Ctrl-C to stop). '
            f'Answers are kept in {board_dir(reports) / ANSWERS}.')
    try:
        primary.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if sync_stop:
            sync_stop.set()
        for server in servers[1:]:
            server.shutdown()
        for server in servers:
            server.server_close()
    return 0


def plan(reports, printer=print):
    runs = discover_runs(reports)
    printer(f'{len(runs)} retained reviews under {Path(reports)}:')
    for run in runs:
        printer(f"  {run['id']}  {run['app']} {run['profile']}  {run['verdict'] or run['kind']}  "
                f"{run['findings']} findings  {run['updated']}")
    store = answers(reports)
    offered = decisions(reports)
    printer(f'{len(offered)} design decisions, {len(store["issues"])} answered issues '
            f'covering {len(store["links"])} linked findings, in {board_dir(reports)}.')
    incomplete = [decision for decision in offered if decision['problems']]
    for decision in incomplete:
        printer(f"  {decision['slug']} is not ready to decide: " + '; '.join(decision['problems']) + '.')
    return 1 if incomplete else 0
