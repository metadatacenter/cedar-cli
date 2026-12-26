import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from rich.console import Console
from org.metadatacenter.release_support.errors import ReleaseError
from org.metadatacenter.release_timings import (
    prior_timing_manifest, recorded_timings, render_timings, timed_stage, timed_wait, timing_summary)

class State:
    def __init__(self): self.manifest = {'releaseVersion':'1.0.0','releaseRepositories':['repo']}
    def read_current_manifest(self): return copy.deepcopy(self.manifest), None
    def update_current_manifest(self, changes): self.manifest.update(copy.deepcopy(changes)); return self.read_current_manifest()

class TimingsTest(unittest.TestCase):
    def test_execution_excludes_measured_waits_and_retries_keep_attempts(self):
        state = State()
        with patch('org.metadatacenter.release_timings.time.monotonic', side_effect=[0,2,6,10]):
            with timed_stage(state, 'development'):
                timed_wait('ci', lambda seconds: None, 4)
        record = state.manifest['stageTimings'][0]
        self.assertEqual(10, record['elapsedSeconds'])
        self.assertEqual(4, record['ciWaitSeconds'])
        self.assertEqual(6, record['executionSeconds'])
        with self.assertRaisesRegex(RuntimeError, 'failure'):
            with timed_stage(state, 'development'):
                raise RuntimeError('failure')
        records = state.manifest['stageTimings']
        self.assertEqual(2, records[1]['attempt'])
        self.assertEqual('failed', records[1]['status'])
        self.assertEqual(2, timing_summary(state.manifest)['development']['attempts'])

    def test_incomplete_and_different_workloads_are_not_compared(self):
        state = State()
        with timed_stage(state, 'builds'): pass
        baseline = copy.deepcopy(state.manifest); baseline['releaseVersion'] = '0.9.0'
        console = Console(width=200)
        with console.capture() as capture:
            render_timings(state.manifest, console, baseline)
        self.assertIn('execution delta', capture.get())
        baseline['stageTimings'][0]['workload'] = 'other'
        with console.capture() as capture:
            render_timings(state.manifest, console, baseline)
        self.assertIn('comparison unavailable', capture.get())
        state.manifest['stageTimings'][0]['status'] = 'running'
        with console.capture() as capture:
            render_timings(state.manifest, console, state.manifest)
        self.assertIn('[incomplete]', capture.get())
        self.assertNotIn('execution delta', capture.get())

    def test_a_release_retried_after_it_was_abandoned_is_compared_by_its_latest_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = SimpleNamespace(root=root, timing_record_path=lambda version: root / f'timings/{version}.json')
            for name, value in {
                    'timings/1.0.0.json': {'releaseVersion': '1.0.0', 'startedAt': '2026-01-01', 'stageTimings': ['a']},
                    'releases/1.0.0-attempt-002.json': {
                        'releaseVersion': '1.0.0', 'startedAt': '2026-01-02', 'stageTimings': ['b']},
                    'releases/1.0.01.json': {'releaseVersion': '1.0.01', 'startedAt': '2026-01-09'},
                    'timings/0.9.0.json': {'releaseVersion': '0.9.0', 'startedAt': None, 'stageTimings': ['c']},
                    'timings/0.8.0.json': {'releaseVersion': '0.8.0', 'startedAt': '2025-01-01', 'stageTimings': ['d']},
                    'timings/broken.json': [],
            }.items():
                (root / name).parent.mkdir(exist_ok=True)
                (root / name).write_text(json.dumps(value))
            self.assertEqual(['b'], recorded_timings(state, '1.0.0')['stageTimings'])
            self.assertEqual(['c'], recorded_timings(state, '0.9.0')['stageTimings'])
            with self.assertRaisesRegex(ReleaseError, 'holds release 3.0.0'):
                recorded_timings(state, '3.0.0')
            self.assertEqual('0.8.0', prior_timing_manifest(state, {'releaseVersion': '1.0.0'})['releaseVersion'])

    def test_legacy_ledger_does_not_invent_zero_timings(self):
        console = Console()
        with console.capture() as capture: render_timings({}, console)
        self.assertIn('unavailable', capture.get())
