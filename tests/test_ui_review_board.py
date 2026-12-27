import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

from typer.testing import CliRunner

from org.metadatacenter import test_processes, ui_review_board as board
from org.metadatacenter.ui_review_board import read_json


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) if not isinstance(value, str) else value)


def finding(id_, state, decision=None, calibrated=True, kind='defect', title='1. Save overlaps the name',
            target='Save', observed='Save overlaps the name.'):
    verification = {'id': id_, 'decision': decision, 'reason': 'Seen in the capture.', 'evidence': []} if decision else None
    captions = [{'file': state + '.png', 'caption': 'The card, where Save covers the name.'}] if id_ == 'A-F1' else []
    item = {'id': id_, 'title': title, 'target': target, 'category': 'alignment', 'evidenceCaptions': captions,
            'observed': observed, 'expected': 'Keep them apart.', 'impact': 'The name is hidden.',
            'kind': kind, 'severity': 'medium', 'stateIds': [state], 'steps': ['Open the state.'],
            'evidence': [state + '.png', 'missing.png', 'notes.json'], 'verification': verification, 'calibrated': calibrated}
    return {**item, 'occurrences': [item]}


def fixture(root):
    reports = root / 'reports'
    run = reports / 'ui-review-coordinator/designer-run'
    for state in ('type-text', 'term-picker-open-1440'):
        (run / 'packet').mkdir(parents=True, exist_ok=True)
        (run / 'packet' / (state + '.png')).write_bytes(b'png')
    write(run / 'packet/capture.json', {'app': 'designer', 'profile': 'chromium', 'states': []})
    write(run / 'runner.json', {'runner': 'codex-cli 1.0', 'requestedModel': None})
    write(run / 'report.json', {'app': 'designer', 'verdict': 'FINDINGS', 'coverage': {'captured': 2, 'assessed': 2},
                                'findings': [finding('A-F1', 'type-text', 'confirmed')],
                                'designDecisions': [finding('A-F2', 'term-picker-open-1440', 'design-decision', kind='design-proposal'),
                                                    finding('A-F3', 'type-text', 'uncertain', calibrated=False, kind='uncertain'),
                                                    finding('A-F4', 'type-text', kind='uncertain')],
                                'dismissed': [finding('A-F5', 'type-text', 'dismissed', calibrated=False)],
                                'blockers': []})
    aspect = lambda status: {'status': status, 'observation': 'Checked.'}
    write(run / 'coverage.json', {'states': [
        {'id': 'type-text', 'images': {'type-text.png': 'x'}, 'calibrated': True,
         'assessment': {'visualObservation': 'A card.', 'aspects': {'alignment': aspect('acceptable')}}},
        {'id': 'term-picker-open-1440', 'images': {'term-picker-open-1440.png': 'x'}, 'calibrated': True,
         'assessment': {'visualObservation': 'A dialog.', 'aspects': {'alignment': aspect('concern')}}}]})
    single = reports / 'ui-review/20261115-designer-pilot'
    write(single / 'capture.json', {'states': [{'id': 'empty'}]})
    write(single / 'review.json', {'inspectedStates': ['empty'], 'findings': [
        {'id': 'D-01', 'title': 'Toolbar crowds the title', 'kind': 'defect', 'severity': 'P2', 'observed': 'Crowded.',
         'evidence': ['empty.png', {'path': 'empty.png', 'sha256': 'x'}, {'sha256': 'no path'}]}]})
    (single / 'empty.png').write_bytes(b'png')
    write(reports / 'ui-review-board/decisions.json', {'decisions': [
        {'slug': 'icons', 'title': 'Preview Icons', 'summary': 'Should Preview keep its icons?',
         'background': 'Preview shows an icon beside each field name.',
         'options': [{'key': '1', 'label': 'Keep', 'recommended': True}, {'key': '2', 'label': 'Remove'}],
         'steps': [{'path': 'ui-review/20261115-designer-pilot/empty.png', 'title': 'empty', 'caption': 'The icons beside the names.'}]}]})
    os.utime(single / 'review.json', (time.time() - 100, time.time() - 100))
    return reports


def later_run(reports):
    """A second review that reports the first one's Save problem in other words, and a new one."""
    run = reports / 'ui-review-coordinator/designer-later'
    (run / 'packet').mkdir(parents=True)
    (run / 'packet/type-text.png').write_bytes(b'png')
    write(run / 'packet/capture.json', {'app': 'designer', 'profile': 'webkit-touch', 'states': []})
    write(run / 'report.json', {'app': 'designer', 'verdict': 'FINDINGS', 'coverage': {}, 'blockers': [],
        'findings': [finding('B-F1', 'type-text', 'confirmed', title='The Save action covers the field name',
                             observed='Save covers the end of the name.'),
                     finding('B-F2', 'term-picker-open-1440', 'confirmed', title='Release counts read of 2',
                             target='Release cell', observed='The release cell is empty.')],
        'designDecisions': [], 'dismissed': []})
    return 'coordinated/designer-later'


def tree_digest(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob('*')) if p.is_file() and 'ui-review-board' not in p.parts}


class BoardContentTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Client checks need Node')
    def test_client_note_ordering(self):
        result = subprocess.run(['node', '--test', str(Path(__file__).with_name('ui-review-board-client.test.mjs'))],
                                capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.reports = fixture(Path(self.temporary.name))

    def tearDown(self):
        self.temporary.cleanup()

    def test_discovers_coordinated_and_single_reviews_newest_first(self):
        runs = board.discover_runs(self.reports)
        self.assertEqual(['coordinated/designer-run', 'single/20261115-designer-pilot'], [r['id'] for r in runs])
        self.assertEqual(('chromium', 'codex-cli 1.0', 5, 1),
                         (runs[0]['profile'], runs[0]['runner'], runs[0]['findings'], runs[0]['confirmed']))
        self.assertEqual('designer', runs[1]['app'], 'a capture that names no application predates the other collectors')

    def test_statuses_follow_the_report_section_and_verifier(self):
        contents = board.run_contents(self.reports, 'coordinated/designer-run')
        by_id = {i['id'].rsplit('/', 1)[1]: i for i in contents['items']}
        self.assertEqual({'A-F1': 'confirmed', 'A-F2': 'design', 'A-F3': 'uncertain', 'A-F4': 'not-verified', 'A-F5': 'dismissed'},
                         {k: v['status'] for k, v in by_id.items()})
        self.assertTrue(by_id['A-F3']['provisional'])
        self.assertFalse(by_id['A-F5']['provisional'], 'a dismissed finding is not shown as provisional')
        self.assertEqual('Save overlaps the name', by_id['A-F1']['title'])
        self.assertEqual(('Designer', 'Term picker'), (by_id['A-F1']['area'], by_id['A-F2']['area']))
        self.assertEqual(['type-text.png'], [i['label'] for i in by_id['A-F1']['images']],
                         'only image files that exist are offered')
        self.assertEqual(['The card, where Save covers the name.'], [i['caption'] for i in by_id['A-F1']['images']])
        self.assertEqual([''], [i['caption'] for i in by_id['A-F3']['images']], 'a review from before captions shows none')
        self.assertEqual({'type-text': 'passed', 'term-picker-open-1440': 'raised'},
                         {s['title']: s['status'] for s in contents['states']})

    def test_an_uncaptioned_screen_is_titled_by_state_and_described_by_the_reviewers_note(self):
        run = self.reports / 'ui-review-coordinator/designer-run'
        (run / 'packet/type-text-card-1.png').write_bytes(b'png')
        write(run / 'packet/capture.json', {'app': 'designer', 'profile': 'chromium', 'states': [
            {'id': 'type-text', 'screenshot': 'type-text.png', 'crops': ['type-text-card-1.png']},
            {'id': 'term-picker-open-1440', 'screenshot': 'term-picker-open-1440.png', 'crops': []}]})
        report = read_json(run / 'report.json')
        report['designDecisions'][1]['evidence'] = ['type-text.png', 'type-text-card-1.png']
        write(run / 'report.json', report)
        by_id = {i['id'].rsplit('/', 1)[1]: i for i in board.run_contents(self.reports, 'coordinated/designer-run')['items']}
        self.assertEqual([('type-text', 'A card.', True), ('type-text, card 1', 'A card.', True)],
                         [(i['label'], i['caption'], i['screenNote']) for i in by_id['A-F3']['images']])
        self.assertEqual([('type-text', 'The card, where Save covers the name.', False)],
                         [(i['label'], i['caption'], i['screenNote']) for i in by_id['A-F1']['images']],
                         "a reviewer's caption for the finding wins over the note on the screen")

    def test_all_screens_come_from_the_newest_capture_of_each_application_and_profile(self):
        older = self.reports / 'ui-review/automatic/20261120/workspace'
        newer = self.reports / 'ui-review/automatic/20261125/workspace'
        touch = self.reports / 'ui-review/workspace-touch'
        for directory, profile, states in ((older, 'chromium', ['old']), (newer, 'chromium', ['listing', 'missing']),
                                           (touch, 'webkit-touch', ['listing'])):
            write(directory / 'capture.json', {'app': 'workspace', 'profile': profile,
                                               'states': [{'id': s, 'screenshot': s + '.png', 'note': 'Seen.'} for s in states]})
            for s in states:
                if s != 'missing':
                    (directory / (s + '.png')).write_bytes(b'png')
        os.utime(older / 'capture.json', (time.time() - 1000, time.time() - 1000))
        mouse = {c['app']: c for c in board.screens(self.reports, 'chromium')}
        self.assertEqual('automatic/20261125/workspace', mouse['workspace']['id'])
        self.assertEqual([('listing', 'Seen.')], [(s['id'], s['note']) for s in mouse['workspace']['screens'] if s['src']],
                         'a state whose screenshot is missing is left out')
        self.assertEqual(['workspace'], [c['app'] for c in board.screens(self.reports, 'webkit-touch')])
        self.assertTrue(mouse['workspace']['screens'][0]['src'].startswith('/image?path=ui-review/automatic/20261125/workspace/'))

    def test_field_designer_capture_is_browsable_before_an_llm_review(self):
        directory = self.reports / 'ui-review/field-designer-current'
        write(directory / 'capture.json', {'app': 'field-designer', 'profile': 'chromium',
              'states': [{'id': 'chooser-open-375', 'screenshot': 'chooser.png', 'note': 'Real field host.'}]})
        (directory / 'chooser.png').write_bytes(b'png')
        captures = {row['app']: row for row in board.screens(self.reports, 'chromium')}
        self.assertEqual('Field Designer', captures['field-designer']['name'])
        self.assertEqual('chooser-open-375', captures['field-designer']['screens'][0]['id'])
        self.assertEqual('field-designer', board._app_from_path('field-designer-current'))

    def test_area_names_cee_only_for_findings_on_preview_alone(self):
        self.assertEqual('CEE Preview', board.designer_area(['type-image-preview', 'phone-preview-375']))
        self.assertEqual('Designer', board.designer_area(['empty', 'single-preview-a']))
        self.assertEqual('Term picker', board.designer_area(['type-text-preview', 'term-picker-open-1440']))

    def test_partial_capture_does_not_replace_complete_evidence_and_can_be_selected(self):
        root = self.reports / 'ui-review'
        for name, complete in [('full', True), ('partial', False)]:
            directory = root / name
            write(directory / 'capture.json', {'app': 'workspace', 'profile': 'chromium',
                'provenance': {'current': True, 'build': 'build-a'}, 'servedVerified': True,
                'states': [{'id': 'listing', 'screenshot': 'listing.png'}],
                'incomplete': [] if complete else [{'state': 'dialog', 'error': 'Timeout'}]})
            write(directory / 'coverage.json', {'scenarios': [{'id': 'listing', 'capture': 'captured'},
                *([] if complete else [{'id': 'dialog', 'capture': 'blocked'}])]})
            (directory / 'listing.png').write_bytes(b'png')
        os.utime(root / 'full/capture.json', (time.time() - 100, time.time() - 100))
        chosen = next(c for c in board.screens(self.reports, 'chromium') if c['app'] == 'workspace')
        self.assertEqual('full', chosen['id'])
        self.assertTrue(chosen['newerAvailable'])
        partial = next(c for c in board.screens(self.reports, 'chromium', ['partial']) if c['app'] == 'workspace')
        self.assertEqual(['dialog'], partial['missing'])
        self.assertEqual('partial', partial['status'])
        self.assertEqual(2, sum(row['required'] for row in partial['coverageRows']))
        self.assertEqual(1, sum(row['captured'] for row in partial['coverageRows']))
        with self.assertRaises(ValueError):
            board.screens(self.reports, 'webkit-touch', ['partial'])
        path = root / 'full/capture.json'
        capture = read_json(path)
        for key in ('runtimeErrors', 'cleanupErrors'):
            capture[key] = ['Retained failure']
            write(path, capture)
            metadata = next(c for c in board.discover_captures(self.reports) if c['id'] == 'full')
            self.assertEqual('partial', metadata['status'])
            self.assertTrue(any('Retained failure' in p for p in metadata['problems']))
            capture.pop(key)
        write(path, capture)
        (root / 'full/listing.png').unlink()
        self.assertNotEqual('complete', board.latest_captures(self.reports)[('chromium', 'workspace')]['status'])

    def test_comparison_and_human_inspection_follow_evidence_without_editing_packets(self):
        root = self.reports / 'ui-review'
        for name, states in [('before', ['same', 'changed', 'gone']), ('after', ['same', 'changed', 'new'])]:
            directory = root / name
            write(directory / 'capture.json', {'app': 'workspace', 'profile': 'chromium',
                'provenance': {'current': True}, 'servedVerified': True,
                'states': [{'id': s, 'screenshot': s+'.png'} for s in states]})
            write(directory / 'coverage.json', {'scenarios': [{'id': s, 'capture': 'captured'} for s in states]})
            for state in states:
                (directory / (state+'.png')).write_bytes((name if state == 'changed' else state).encode())
        os.utime(root / 'before/capture.json', (time.time()-100, time.time()-100))
        def rows():
            return {s['id']: s for c in board.screens(self.reports, 'chromium') if c['app']=='workspace' for s in c['screens']}
        current = rows()
        self.assertEqual({'same':'unchanged','changed':'changed','new':'new','gone':'removed'},
                         {k:v['change'] for k,v in current.items()})
        path = root / 'after/capture.json'
        capture = read_json(path)
        capture['states'][1].update(title='Changed sample', description='The intended scenario setup.')
        write(path, capture)
        current = rows()
        self.assertEqual('Changed sample', current['changed']['title'])
        self.assertEqual('The intended scenario setup.', current['changed']['description'])
        before = tree_digest(self.reports)
        body = {'capture':'after','state':'changed','evidenceId':current['changed']['evidenceId'],
                'status':'attention','note':'The name is clipped.'}
        board.record_screen_note(self.reports, body)
        self.assertEqual('attention', rows()['changed']['human']['status'])
        self.assertEqual(before, tree_digest(self.reports))
        (root/'after/changed.png').write_bytes(b'revised')
        self.assertIsNone(rows()['changed']['human'])
        with self.assertRaisesRegex(ValueError, 'evidence changed'):
            board.record_screen_note(self.reports, body)
        self.assertEqual('Designer', board.designer_area([]))

    def test_single_reviews_are_shown_unverified(self):
        items = board.run_contents(self.reports, 'single/20261115-designer-pilot')['items']
        self.assertEqual([('Toolbar crowds the title', 'not-verified', 2)],
                         [(i['title'], i['status'], len(i['images'])) for i in items])

    def test_unknown_or_escaping_reviews_are_refused(self):
        for run_id in ('coordinated/../../outside', 'other/designer-run', 'coordinated/', 'single/../ui-review-board'):
            with self.subTest(run_id=run_id), self.assertRaises((ValueError, OSError)):
                board.run_contents(self.reports, run_id)

    def test_decisions_offer_only_existing_evidence(self):
        decision, = board.decisions(self.reports)
        self.assertEqual(('decision/icons', ['empty']), (decision['id'], [i['label'] for i in decision['images']]))

    def test_a_decision_out_of_the_agreed_form_says_what_it_lacks(self):
        self.assertEqual([], board.decisions(self.reports)[0]['problems'])
        write(self.reports / 'ui-review-board/decisions.json', {'decisions': [
            {'slug': 'bare', 'title': 'Bare', 'summary': 'Choose.', 'options': [{'key': '1', 'label': 'Keep', 'recommended': True},
                                                                              {'key': '2', 'label': 'Change', 'recommended': True}],
             'evidence': ['ui-review/20261115-designer-pilot/empty.png']},
            {'slug': 'captionless', 'title': 'Captionless', 'summary': 'Keep it?', 'background': 'A user gets here by saving.',
             'options': [{'key': '1', 'label': 'Keep'}, {'key': '2', 'label': 'Change'}],
             'steps': [{'path': 'ui-review/20261115-designer-pilot/empty.png', 'title': 'Saved'},
                       {'path': 'ui-review/absent.png', 'title': 'Gone', 'caption': 'Not captured.'}]}]})
        bare, captionless = board.decisions(self.reports)
        self.assertEqual(['no question', 'no background', 'no screens', 'more than one recommended'],
                         [problem.split(':')[0].split(' saying')[0].split(' option')[0] for problem in bare['problems']])
        self.assertEqual(['screen 1 has no caption saying what it shows', "screen 2 has no screenshot at 'ui-review/absent.png'"],
                         captionless['problems'])
        lines = []
        self.assertEqual(1, board.plan(self.reports, printer=lines.append), 'the plan fails while a decision is not ready')
        self.assertTrue(any(line.startswith('  bare is not ready to decide: no question') for line in lines), lines)

    def test_decision_steps_keep_their_titles_and_captions_in_order(self):
        write(self.reports / 'ui-review-board/decisions.json', {'decisions': [
            {'slug': 'cues', 'title': 'Cues', 'summary': 'Should rows say they open?', 'options': [], 'steps': [
                {'path': 'ui-review/20261115-designer-pilot/empty.png', 'title': 'Before', 'caption': 'Nothing opened.'},
                {'path': 'ui-review/absent.png', 'title': 'Missing', 'caption': 'Not captured.'},
                {'path': 'ui-review/20261115-designer-pilot/empty.png', 'title': 'After', 'caption': 'Opened.'}]}]})
        decision, = board.decisions(self.reports)
        self.assertEqual([('Before', 'Nothing opened.'), ('After', 'Opened.')],
                         [(i['label'], i['caption']) for i in decision['images']], 'a step whose screen is missing is left out')

    def decision_capture(self, name, content=b'new', profile='chromium', app='designer',
                         state='empty', complete=True, verified=True, age=0):
        directory = self.reports / 'ui-review' / name
        write(directory / 'capture.json', {'app': app, 'profile': profile,
            'provenance': {'current': verified}, 'servedVerified': verified,
            'states': [{'id': state, 'screenshot': 'screen.png', 'note': 'The current screen.'}],
            'files': {'screen.png': hashlib.sha256(content).hexdigest()},
            'incomplete': [] if complete else ['Interrupted']})
        write(directory / 'coverage.json', {'scenarios': [{'id': state, 'capture': 'captured'}]})
        (directory / 'screen.png').write_bytes(content)
        os.utime(directory / 'capture.json', (time.time() - age, time.time() - age))
        return directory

    def enable_decision_state(self):
        original = self.reports / 'ui-review/20261115-designer-pilot/capture.json'
        write(original, {'app': 'designer', 'profile': 'chromium',
                         'states': [{'id': 'empty', 'screenshot': 'empty.png'}]})
        os.utime(original, (time.time() - 2000, time.time() - 2000))

    def test_decisions_follow_verified_state_and_profile_without_changing_history(self):
        self.enable_decision_state()
        current = self.decision_capture('current', age=100)
        self.decision_capture('touch', profile='webkit-touch')
        self.decision_capture('workspace', app='workspace')
        self.decision_capture('partial', complete=False)
        self.decision_capture('unverified', verified=False)
        board.record_answer(self.reports, {'id': 'decision/icons', 'status': 'option', 'option': '1'})
        before = {str(p): p.read_bytes() for p in self.reports.rglob('*') if p.is_file()}
        decision, = board.decisions(self.reports)
        image, = decision['images']
        self.assertEqual(board.image_url(self.reports, current / 'screen.png'), image['src'])
        self.assertIn('The current screen.', image['caption'])
        self.assertNotIn('icons beside', image['caption'])
        self.assertIn('Check that the question and background still apply', decision['problems'][0])
        self.assertTrue(image['originalSrc'].endswith('/empty.png'))
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.reports.rglob('*') if p.is_file()})
        self.assertEqual('1', board.answers(self.reports)['issues']['decision/icons']['option'])

    def test_changed_steps_share_one_notice_without_hiding_missing_evidence_or_conflicts(self):
        self.enable_decision_state()
        self.decision_capture('current')
        path = self.reports / 'ui-review-board/decisions.json'
        stored = read_json(path)
        steps = stored['decisions'][0]['steps']
        steps.append({**steps[0], 'title': 'Another view of the same screen'})
        steps.append({**steps[0], 'title': 'Touch view',
                      'path': 'ui-review/absent/touch.png',
                      'screen': {'app': 'designer', 'profile': 'webkit-touch', 'state': 'empty'}})
        write(path, stored)
        write(self.reports / 'ui-review-board/sharing/conflicts.json',
              [{'key': 'decision/icons', 'machines': ['First', 'Second']}])
        decision, = board.decisions(self.reports)
        self.assertEqual(2, len(decision['images']))
        self.assertEqual(3, len(decision['problems']))
        self.assertEqual(1, sum('These screenshots differ' in p for p in decision['problems']))
        self.assertIn('Touch view: No complete verified capture', decision['problems'][1])
        self.assertIn('Concurrent shared edits from First, Second', decision['problems'][2])

    def test_identical_screenshot_keeps_reviewed_caption(self):
        self.enable_decision_state()
        self.decision_capture('same', content=b'png')
        decision, = board.decisions(self.reports)
        self.assertEqual([], decision['problems'])
        self.assertEqual('The icons beside the names.', decision['images'][0]['caption'])
        self.assertIn('/same/screen.png', decision['images'][0]['src'])

    def test_missing_latest_state_does_not_silently_choose_an_older_match(self):
        self.enable_decision_state()
        self.decision_capture('older-match', age=100)
        self.decision_capture('newer-without-state', state='different')
        decision, = board.decisions(self.reports)
        self.assertIn('Historical capture.', decision['images'][0]['caption'])
        self.assertIn('latest capture has no matching screen', decision['problems'][0])
        self.assertTrue(decision['images'][0]['src'].endswith('/empty.png'))

    def test_corrupt_or_unhashed_new_image_is_not_used(self):
        self.enable_decision_state()
        current = self.decision_capture('corrupt')
        (current / 'screen.png').write_bytes(b'tampered')
        decision, = board.decisions(self.reports)
        self.assertTrue(decision['images'][0]['src'].endswith('/empty.png'))
        self.assertIn('checksum', decision['problems'][0])
        capture = read_json(current / 'capture.json')
        capture.pop('files')
        write(current / 'capture.json', capture)
        self.assertIn('checksum', board.decisions(self.reports)[0]['problems'][0])

    def test_explicitly_pinned_decision_and_review_stay_historical(self):
        self.enable_decision_state()
        self.decision_capture('current')
        path = self.reports / 'ui-review-board/decisions.json'
        stored = read_json(path)
        stored['decisions'][0]['steps'][0]['followLatest'] = False
        write(path, stored)
        before = board.run_contents(self.reports, 'single/20261115-designer-pilot')
        decision, = board.decisions(self.reports)
        self.assertEqual([], decision['problems'])
        self.assertTrue(decision['images'][0]['src'].endswith('/empty.png'))
        self.assertEqual(before, board.run_contents(self.reports, 'single/20261115-designer-pilot'))

    def test_new_capture_is_selected_on_next_read_without_rewriting_decisions(self):
        self.enable_decision_state()
        self.decision_capture('first', age=100)
        first = board.decisions(self.reports)[0]['images'][0]['src']
        self.decision_capture('second')
        second = board.decisions(self.reports)[0]['images'][0]['src']
        self.assertIn('/first/', first)
        self.assertIn('/second/', second)

    def test_answers_are_validated_and_kept_beside_the_reports(self):
        before = tree_digest(self.reports)
        first = 'coordinated/designer-run/A-F1'
        stored = board.record_answer(self.reports, {'id': first, 'status': 'needs-fix', 'note': 'Move Save.'})
        self.assertEqual({first: 'designer-0001'}, {k: v['issue'] for k, v in stored['links'].items()})
        self.assertEqual(('needs-fix', None, 'Move Save.', 'Save overlaps the name'),
                         tuple(stored['issues']['designer-0001'][k] for k in ('status', 'option', 'note', 'title')))
        board.record_answer(self.reports, {'id': 'decision/icons', 'status': 'option', 'option': '1'})
        board.record_answer(self.reports, {'id': 'coordinated/designer-run/state/type-text', 'status': 'approved'})
        self.assertEqual({'designer-0001', 'decision/icons', 'coordinated/designer-run/state/type-text'},
                         set(board.answers(self.reports)['issues']))
        self.assertEqual(before, tree_digest(self.reports), 'retained reviews are never written')
        for bad in ({'id': first, 'status': 'maybe'}, {'id': 'bad id with spaces', 'status': 'approved'},
                    {'id': first, 'status': 'option'}, {'id': first, 'status': 'approved', 'note': 'n' * 4001},
                    {'id': 'coordinated/designer-run/A-F9', 'status': 'approved'},
                    {'id': 'coordinated/../../x/A-F1', 'status': 'approved'}, 'not an object'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                board.record_answer(self.reports, bad)
        cleared = board.record_answer(self.reports, {'id': first, 'clear': True})
        self.assertNotIn(first, cleared['links'])
        self.assertNotIn('designer-0001', cleared['issues'], 'an issue no finding is linked to is dropped')

    def test_a_later_review_suggests_the_issue_and_a_link_shares_its_answer(self):
        later = later_run(self.reports)
        self.assertEqual([[], []], [i['matches'] for i in board.run_contents(self.reports, later)['items']],
                         'nothing answered, nothing suggested')
        first = 'coordinated/designer-run/A-F1'
        board.record_answer(self.reports, {'id': first, 'status': 'needs-fix', 'note': 'Move Save.'})
        repeat, unrelated = board.run_contents(self.reports, later)['items']
        self.assertEqual(['designer-0001'], [m['issue'] for m in repeat['matches']])
        self.assertTrue(repeat['matches'][0]['likely'], repeat['matches'][0])
        self.assertEqual([], unrelated['matches'])
        same = board.run_contents(self.reports, 'coordinated/designer-run')['items']
        self.assertEqual('designer-0001', same[0]['issue'])
        self.assertNotIn('designer-0001', [m['issue'] for m in same[0]['matches']], 'a linked finding is not offered its own issue')

        stored = board.record_answer(self.reports, {'id': repeat['id'], 'link': 'designer-0001'})
        self.assertEqual('designer-0001', stored['links'][repeat['id']]['issue'])
        stored = board.record_answer(self.reports, {'id': repeat['id'], 'status': 'deferred'})
        self.assertEqual((1, 'deferred'), (len(stored['issues']), stored['issues']['designer-0001']['status']),
                         'answering either finding answers the shared issue')
        stored = board.record_answer(self.reports, {'id': repeat['id'], 'clear': True})
        self.assertEqual(('deferred', [first]), (stored['issues']['designer-0001']['status'], list(stored['links'])),
                         'unlinking one finding keeps the answer for the other')
        board.record_answer(self.reports, {'id': unrelated['id'], 'status': 'approved'})
        self.assertIn('designer-0002', board.answers(self.reports)['issues'])
        for bad in ({'id': repeat['id'], 'link': 'designer-0099'}, {'id': repeat['id'], 'link': 'decision/icons'},
                    {'id': 'decision/icons', 'link': 'designer-0001'}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                board.record_answer(self.reports, bad)


    def test_an_unreadable_store_is_never_written_over(self):
        """It holds a person's answers, which starting from an empty store would destroy."""
        self.decision_capture('shown')
        [screen] = [s for c in board.screens(self.reports, 'chromium') for s in c['screens']]
        note = {'capture': 'shown', 'state': 'empty', 'evidenceId': screen['evidenceId'], 'status': 'inspected', 'note': ''}
        answer = {'id': 'decision/icons', 'status': 'deferred'}
        for name, record, body in (('answers.json', board.record_answer, answer), ('screen-notes.json', board.record_screen_note, note)):
            path = self.reports / 'ui-review-board' / name
            for damaged in ('{"issues": {"designer-0001": {"title": "Kept"}', '[]', '{"issues": [], "notes": []}', '\x00'):
                with self.subTest(name=name, damaged=damaged):
                    path.write_text(damaged)
                    with self.assertRaisesRegex(ValueError, 'Nothing was recorded, because .*' + name):
                        record(self.reports, body)
                    self.assertEqual(damaged, path.read_text())
            path.unlink()
            record(self.reports, body)

    def test_a_write_keeps_what_the_board_does_not_know(self):
        path = self.reports / 'ui-review-board/answers.json'
        write(path, {'issues': {}, 'links': {}, 'later': {'kept': True}})
        board.record_answer(self.reports, {'id': 'decision/icons', 'status': 'deferred'})
        self.assertEqual({'kept': True}, read_json(path)['later'])

    def test_image_links_are_quoted(self):
        name = 'a b&c#d%20é?.png'
        directory = self.reports / 'ui-review/20261115-designer-pilot'
        (directory / name).write_bytes(b'png')
        write(directory / 'review.json', {'findings': [{'id': 'D-01', 'title': 'Named oddly', 'evidence': [name]}]})
        [item] = board.run_contents(self.reports, 'single/20261115-designer-pilot')['items']
        url = urlparse(item['images'][0]['src'])
        self.assertEqual(('/image', '', ['ui-review/20261115-designer-pilot/' + name]), (url.path, url.fragment, parse_qs(url.query)['path']))

    def test_evidence_outside_the_reports_is_left_out(self):
        directory = self.reports / 'ui-review/20261115-designer-pilot'
        outside = Path(self.temporary.name) / 'outside.png'
        outside.write_bytes(b'png')
        (directory / 'linked.png').symlink_to(outside)
        write(directory / 'review.json', {'findings': [
            {'id': 'D-01', 'title': 'Cites others', 'evidence': [str(outside), 'linked.png', '../../../outside.png', 'empty.png']}]})
        [item] = board.run_contents(self.reports, 'single/20261115-designer-pilot')['items']
        self.assertEqual(['empty.png'], [image['label'] for image in item['images']])

    def test_a_step_that_names_only_its_screen_is_shown_or_explained(self):
        """A decision from another machine names a screen, whose image is not synchronized."""
        write(self.reports / 'ui-review-board/decisions.json', {'decisions': [
            {'slug': 'cues', 'title': 'Cues', 'summary': 'Keep?', 'background': 'Rows open.', 'options': [{'label': 'A'}, {'label': 'B'}],
             'steps': [{'title': 'Empty', 'caption': 'Nothing opened.', 'screen': {'app': 'designer', 'profile': 'chromium', 'state': 'empty'}}]}]})
        [decision] = board.decisions(self.reports)
        self.assertEqual([], decision['images'])
        self.assertEqual(['Empty: No complete verified capture on this machine; screenshots are not synchronized.'], decision['problems'])
        self.decision_capture('current')
        [decision] = board.decisions(self.reports)
        self.assertIn('/current/screen.png', decision['images'][0]['src'])

    def test_malformed_captures_do_not_hide_the_others(self):
        self.decision_capture('good')
        for name, states in (('null', None), ('text', ['empty']), ('unnamed', [{'screenshot': 'a.png'}]), ('list', {'id': 'empty'})):
            write(self.reports / 'ui-review' / name / 'capture.json', {'app': 'designer', 'states': states})
        self.decision_capture('unusual')
        capture = read_json(self.reports / 'ui-review/unusual/capture.json')
        capture['states'][0].update(viewport=['<b>'], screenshot='screen.png')
        write(self.reports / 'ui-review/unusual/capture.json', capture)
        write(self.reports / 'ui-review/unusual/coverage.json', {'scenarios': [{'id': 'empty', 'capture': 'captured', 'width': '<b>'}]})
        ids = {c['id'] for c in board.discover_captures(self.reports)}
        self.assertTrue({'good', 'unusual'} <= ids and not ids & {'null', 'text', 'unnamed', 'list'}, ids)
        [shown] = board.screens(self.reports, 'chromium', ['unusual'])
        self.assertEqual((None, None), tuple(shown['screens'][0][key] for key in ('width', 'viewport')))
        self.assertEqual({'unspecified'}, {width for row in shown['coverageRows'] for width in row['widths']})

    def test_captures_are_ordered_across_the_repeated_autumn_hour(self):
        """Clocks return from 2 to 1 o'clock at 09:00 UTC, so local time shows the later capture as earlier."""
        self.decision_capture('later')
        self.decision_capture('earlier')
        os.utime(self.reports / 'ui-review/earlier/capture.json', (1793523000, 1793523000))  # 01:50 PDT.
        os.utime(self.reports / 'ui-review/later/capture.json', (1793524200, 1793524200))    # 01:10 PST.
        zone = os.environ.get('TZ')
        try:
            os.environ['TZ'] = 'America/Los_Angeles'
            time.tzset()
            found = {c['id']: c['updated'] for c in board.discover_captures(self.reports) if c['id'] in ('later', 'earlier')}
        finally:
            os.environ.pop('TZ') if zone is None else os.environ.update(TZ=zone)
            time.tzset()
        self.assertEqual({'later': '2026-11-01T01:10:00', 'earlier': '2026-11-01T01:50:00'}, found)
        self.assertEqual(['later', 'earlier'], list(found))

    def test_captures_are_read_once_and_an_unchanged_image_is_hashed_once(self):
        directory = self.decision_capture('current')
        capture = read_json(directory / 'capture.json')
        capture.pop('files')
        write(directory / 'capture.json', capture)
        board._digest.cache_clear()
        with patch.object(board, 'discover_captures', wraps=board.discover_captures) as discover:
            first = board.screens(self.reports, 'chromium')
        self.assertEqual(1, discover.call_count)
        hashed = board._digest.cache_info().misses
        self.assertEqual(first, board.screens(self.reports, 'chromium'))
        self.assertEqual(hashed, board._digest.cache_info().misses)
        (directory / 'screen.png').write_bytes(b'changed')
        self.assertEqual(hashlib.sha256(b'changed').hexdigest(), board.screens(self.reports, 'chromium')[0]['screens'][0]['imageSha256'])

    def test_recording_an_answer_compares_no_findings(self):
        board.record_answer(self.reports, {'id': 'coordinated/designer-run/A-F1', 'status': 'needs-fix'})
        with patch.object(board, '_suggest', side_effect=AssertionError('compared the findings')):
            board.record_answer(self.reports, {'id': 'coordinated/designer-run/A-F2', 'status': 'deferred'})
            board.record_answer(self.reports, {'id': 'coordinated/designer-run/state/type-text', 'status': 'approved'})


class SharedTest(unittest.TestCase):
    def test_callers_share_a_running_operation_and_its_failure(self):
        from concurrent.futures import ThreadPoolExecutor
        release, calls = threading.Event(), []

        def operation():
            calls.append(None)
            release.wait(10)
            if len(calls) == 1:
                raise OSError('unreachable')
            return len(calls)
        shared = board.Shared(operation)
        with ThreadPoolExecutor(3) as pool:
            futures = [pool.submit(shared) for _ in range(3)]
            while sum(f.running() for f in futures) < 3 or shared.running is None:
                time.sleep(0.01)
            time.sleep(0.05)
            release.set()
            self.assertEqual(['unreachable'] * 3, [str(f.exception(10)) for f in futures])
        self.assertEqual(2, shared(), 'a later caller runs it again')


class BoardServerTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.reports = fixture(Path(self.temporary.name))
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), board.make_handler(self.reports))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.temporary.cleanup()

    def get(self, path):
        with urlopen(self.base + path) as response:
            return response.status, response.headers.get('Content-Type'), response.read()

    def post(self, body, origin=None):
        request = Request(self.base + '/api/answer', data=json.dumps(body).encode(), method='POST',
                          headers={'Content-Type': 'application/json', **({'Origin': origin} if origin else {})})
        with urlopen(request) as response:
            return response.status, json.loads(response.read())

    def status(self, call):
        with self.assertRaises(HTTPError) as caught:
            call()
        return caught.exception.code

    def test_a_custom_report_root_does_not_exchange_history(self):
        request = Request(self.base + '/api/test-sync', data=b'', method='POST', headers={'Content-Type': 'application/json'})
        self.assertEqual(404, self.status(lambda: urlopen(request)))

    def test_refresh_exchanges_shared_history_and_returns_its_status(self):
        home = Path(self.temporary.name) / 'estate'
        (home / '.cedar/reports').mkdir(parents=True)
        calls = []
        def exchange(where, environment):
            calls.append(where)
            return {'lastSuccess': '2026-12-02T20:00:00+00:00', 'error': None}
        with patch('org.metadatacenter.test_history_sync.sync_now', side_effect=exchange):
            server = ThreadingHTTPServer(('127.0.0.1', 0), board.make_handler(home / '.cedar/reports'))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                base = f'http://127.0.0.1:{server.server_address[1]}'
                with urlopen(Request(base + '/api/test-sync', data=b'', method='POST', headers={'Origin': base})) as response:
                    self.assertEqual({'lastSuccess': '2026-12-02T20:00:00+00:00', 'error': None}, json.loads(response.read()))
                foreign = Request(base + '/api/test-sync', data=b'', method='POST', headers={'Origin': 'https://example.test'})
                self.assertEqual(403, self.status(lambda: urlopen(foreign)))
            finally:
                server.shutdown()
                server.server_close()
        self.assertEqual([home.resolve()], [Path(c).resolve() for c in calls])

    def test_serves_the_page_index_review_and_images(self):
        self.assertIn(b'UI Review Board', self.get('/')[2])
        index = json.loads(self.get('/api/index')[2])
        self.assertEqual((2, 1, {'issues': {}, 'links': {}}), (len(index['runs']), len(index['decisions']), index['answers']))
        contents = json.loads(self.get('/api/run?id=coordinated/designer-run')[2])
        code, kind, body = self.get(contents['items'][0]['images'][0]['src'])
        self.assertEqual((200, 'image/png', b'png'), (code, kind, body))

    def test_test_history_machine_filter_applies_to_counts_and_observations(self):
        from org.metadatacenter.test_monitor import inventory, make_run
        from org.metadatacenter.test_history_view import browser_index, browser_row, browser_run
        directory = self.reports/'test-monitor/runs'
        directory.mkdir(parents=True)
        for identifier, label, status, day in [('a','Laptop','failed','01'),('b','Desk','passed','02')]:
            run = make_run(identifier,'cedar-workspace','2026-11-'+day,
                           [{'name':'edit','suite':'Vitest','status':status}],
                           machine={'id':identifier,'label':label},origin='CLI',outcome=status,
                           diagnostic='diagnostic-' + identifier)
            (directory/(identifier+'.json')).write_text(json.dumps(run))
        home = self.reports.parent.parent
        combined = json.loads(self.get('/api/test-history?current=1')[2])
        self.assertNotIn('tests', combined['data'])
        self.assertNotIn('runs', combined['data'])
        self.assertEqual(2, combined['data']['runCount'])
        self.assertEqual(1, combined['data']['categories'][0]['known'])
        filtered = json.loads(json.dumps(inventory(home, self.reports, self.reports/'local-ci', 'a')))
        self.assertEqual(1, len(filtered['runs']))
        self.assertEqual({'failed':1}, filtered['categories'][0]['counts'])
        self.assertEqual('Laptop', filtered['tests'][0]['latest']['machine']['label'])
        self.assertEqual(2, len(filtered['machines']))
        index = json.loads(self.get('/api/test-history?machine=a')[2])
        self.assertEqual(browser_index(filtered), index['data'])
        rows = json.loads(self.get('/api/test-rows?version=' + index['version'] + '&view=attention')[2])
        self.assertEqual([browser_row(filtered['tests'][0])], rows['rows'])
        self.assertEqual({'historical': 0, 'failed': 1, 'passing': 0, 'other': 0}, rows['attention'])
        self.assertNotIn('history', rows['rows'][0])
        runs = json.loads(self.get('/api/test-runs?version=' + index['version'])[2])
        self.assertEqual([browser_run(filtered['runs'][0])], runs['runs'])
        self.assertNotIn('diagnostic', runs['runs'][0])
        run_detail = json.loads(self.get('/api/test-run?version=' + index['version'] + '&id=a')[2])
        self.assertEqual(filtered['runs'][0], run_detail)
        self.assertEqual('diagnostic-a', run_detail['diagnostic'])
        identifier = rows['rows'][0]['id']
        detail = json.loads(self.get('/api/test-evidence?version=' + index['version'] + '&id=' + identifier)[2])
        self.assertEqual(filtered['tests'][0], detail)
        unchanged = json.loads(self.get('/api/test-history?machine=a&version=' + index['version'])[2])
        self.assertTrue(unchanged['unchanged'])
        self.assertNotIn('data', unchanged)
        self.assertEqual(index, json.loads(self.get('/api/test-history?machine=a&current=1')[2]))
        self.assertEqual(409, self.status(lambda: self.get('/api/test-evidence?version=expired&id=' + identifier)))
        self.assertEqual(409, self.status(lambda: self.get('/api/test-rows?version=expired')))
        self.assertEqual(409, self.status(lambda: self.get('/api/test-runs?version=expired')))
        self.assertEqual(409, self.status(lambda: self.get('/api/test-run?version=expired&id=a')))
        self.assertEqual(400, self.status(lambda: self.get('/api/test-rows?version=' + index['version'] + '&view=bogus')))
        self.assertEqual(400, self.status(lambda: self.get('/api/test-rows?version=' + index['version'] + '&page=-1')))
        self.assertEqual(400, self.status(lambda: self.get('/api/test-run?version=' + index['version'] + '&id=absent')))
        self.assertEqual(index['version'], json.loads(self.get('/api/test-history?machine=a')[2])['version'])
        import gzip
        request = Request(self.base + '/api/test-history?machine=a', headers={'Accept-Encoding': 'gzip'})
        with urlopen(request) as response:
            self.assertEqual('gzip', response.headers.get('Content-Encoding'))
            self.assertEqual(index, json.loads(gzip.decompress(response.read())))

    def test_refuses_paths_outside_the_reports_and_non_images(self):
        outside = Path(self.temporary.name) / 'secret.png'
        outside.write_bytes(b'secret')
        for path in ('/image?path=../secret.png', '/image?path=ui-review-coordinator/designer-run/report.json',
                     '/image?path=ui-review/absent.png'):
            with self.subTest(path=path):
                self.assertEqual(404, self.status(lambda: self.get(path)))
        self.assertEqual(400, self.status(lambda: self.get('/api/run?id=coordinated/../..')))

    def exchange(self, method, path, headers, body=b''):
        """One request with exactly these headers, since urllib would supply some of its own."""
        connection = HTTPConnection('127.0.0.1', self.server.server_address[1], timeout=10)
        try:
            connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for name, value in headers.items():
                connection.putheader(name, value)
            connection.endheaders(body)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def test_answers_only_requests_addressed_to_this_machine(self):
        """A foreign page can resolve its own name to this address, and would then read the reports as its own."""
        port = self.server.server_address[1]
        for host in (f'127.0.0.1:{port}', f'localhost:{port}', f'[::1]:{port}', 'LOCALHOST', 'localhost'):
            self.assertEqual(200, self.exchange('GET', '/api/index', {'Host': host})[0], host)
        for headers in ({'Host': f'attacker.example:{port}'}, {'Host': 'localhost.attacker.example'}, {'Host': '[::1'}, {'Host': ''}, {}):
            for path in ('/', '/api/index', '/image?path=ui-review/20261115-designer-pilot/empty.png'):
                self.assertEqual(403, self.exchange('GET', path, headers)[0], (headers, path))
        foreign = f'attacker.example:{port}'
        body = json.dumps({'id': 'decision/icons', 'status': 'deferred'}).encode()
        self.assertEqual(403, self.exchange('POST', '/api/answer', {
            'Host': foreign, 'Origin': 'http://' + foreign, 'Content-Type': 'application/json', 'Content-Length': str(len(body))}, body)[0])
        self.assertEqual({}, board.answers(self.reports)['issues'])

    def test_a_write_comes_from_this_board_or_says_that_it_is_json(self):
        port = self.server.server_address[1]
        body = json.dumps({'id': 'decision/icons', 'status': 'deferred'}).encode()
        def send(**headers):
            return self.exchange('POST', '/api/answer', {'Host': f'localhost:{port}', 'Content-Length': str(len(body)),
                                 **{name.replace('_', '-'): value for name, value in headers.items()}}, body)[0]
        for refused in ({}, {'Content_Type': 'text/plain'}, {'Content_Type': 'application/x-www-form-urlencoded'}, {'Origin': 'null'},
                        {'Origin': f'http://localhost:{port + 1}', 'Content_Type': 'application/json'},
                        {'Origin': f'https://localhost:{port}', 'Content_Type': 'application/json'},
                        {'Origin': f'http://127.0.0.1:{port}', 'Content_Type': 'application/json'}):
            self.assertEqual(403, send(**refused), refused)
        self.assertEqual({}, board.answers(self.reports)['issues'])
        for accepted in ({'Content_Type': 'application/json; charset=utf-8'}, {'Origin': f'http://localhost:{port}'}):
            self.assertEqual(200, send(**accepted), accepted)

    def test_a_malformed_request_gets_an_answer(self):
        host = {'Host': 'localhost', 'Content-Type': 'application/json'}
        for length, body in (('-1', b''), ('many', b''), (str(board.BODY_LIMIT + 1), b''), ('2', b'[]'), ('4', b'null'), ('1', b'{'), ('2', b'\xff\xfe')):
            for path in ('/api/answer', '/api/screen-note'):
                code, answer = self.exchange('POST', path, {**host, 'Content-Length': length}, body)
                self.assertEqual(400, code, (length, body))
                self.assertTrue(json.loads(answer)['error'])

    def test_an_unexpected_failure_is_reported_as_json(self):
        with patch.object(board, 'discover_runs', side_effect=AttributeError('no such field')):
            code, answer = self.exchange('GET', '/api/index', {'Host': 'localhost'})
        self.assertEqual((500, {'error': 'AttributeError: no such field'}), (code, json.loads(answer)))
        with patch.object(board, 'record_answer', side_effect=OSError('No space left')):
            code, answer = self.exchange('POST', '/api/answer', {'Host': 'localhost', 'Content-Type': 'application/json', 'Content-Length': '2'}, b'{}')
        self.assertEqual((500, {'error': 'OSError: No space left'}), (code, json.loads(answer)))

    def test_an_unknown_test_is_not_a_changed_snapshot(self):
        version = json.loads(self.get('/api/test-history?current=1')[2])['version']
        self.assertEqual(400, self.status(lambda: self.get('/api/test-evidence?id=absent&version=' + version)))
        self.assertEqual(version, json.loads(self.get('/api/test-history')[2])['version'])

    def test_records_answers_only_from_the_board(self):
        self.assertEqual(403, self.status(lambda: self.post({'id': 'decision/icons', 'status': 'deferred'}, 'https://example.org')))
        self.assertEqual(400, self.status(lambda: self.post({'id': 'decision/icons', 'status': 'maybe'})))
        code, stored = self.post({'id': 'decision/icons', 'status': 'deferred'}, self.base)
        self.assertEqual((200, 'deferred'), (code, stored['issues']['decision/icons']['status']))
        self.assertEqual(stored, board.answers(self.reports))


class ClosedConnection:
    """A response stream whose client has gone: every write fails as the socket would."""

    def __init__(self, error):
        self.error, self.writes = error, 0

    def write(self, data):
        self.writes += 1
        raise self.error

    def flush(self):
        pass


class DroppedConnectionTest(unittest.TestCase):
    def test_a_client_that_has_gone_ends_the_request_without_an_error_response(self):
        with tempfile.TemporaryDirectory() as temporary:
            handler_class = board.make_handler(fixture(Path(temporary)))
            for error in (BrokenPipeError(), ConnectionResetError(), ConnectionAbortedError()):
                with self.subTest(error=type(error).__name__):
                    handler = handler_class.__new__(handler_class)
                    handler.path, handler.request_version = '/api/index', 'HTTP/1.1'
                    handler.requestline = 'GET /api/index HTTP/1.1'
                    handler.headers = {'Host': 'localhost'}
                    handler.wfile, handler.close_connection = ClosedConnection(error), False
                    handler.do_GET()
                    # One failed write, and no second attempt to send the client an error.
                    self.assertEqual(1, handler.wfile.writes)
                    self.assertTrue(handler.close_connection)


class PageTest(unittest.TestCase):
    def test_the_page_names_and_orders_the_applications_as_the_server_does(self):
        page = board.PAGE.read_text(encoding='utf-8')
        order = re.search(r"\bAPPS=\[([^\]]*)\]", page).group(1)
        names = re.search(r"function appName\(a\)\{return \{([^}]*)\}", page).group(1)
        self.assertEqual(list(board.APP_NAMES), re.findall(r"'([^']+)'", order))
        self.assertEqual(board.APP_NAMES, dict(re.findall(r"'?([\w-]+)'?:'([^']+)'", names)))


class BoardCommandTest(unittest.TestCase):
    def test_plan_lists_reviews_without_serving(self):
        with tempfile.TemporaryDirectory() as temporary:
            reports = fixture(Path(temporary))
            result = CliRunner().invoke(test_processes.app, ['ui-review-board', '--plan', '--reports', str(reports)])
        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn('2 retained reviews', result.output)
        self.assertIn('coordinated/designer-run', result.output)
        self.assertIn('1 design decisions, 0 answered issues covering 0 linked findings', result.output)


if __name__ == '__main__':
    unittest.main()
