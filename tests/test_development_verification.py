import copy
import itertools
import threading
import datetime as dt
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from org.metadatacenter.release_support.development import DevelopmentVerifier, verify_active_development
from org.metadatacenter.release_support.errors import ReleaseError
from org.metadatacenter.release_support.lifecycle import _next_release_stage, release_stages


class MemoryState:
    def __init__(self, manifest): self.manifest = manifest
    def read_current_manifest(self): return copy.deepcopy(self.manifest), None
    def update_current_manifest(self, change):
        self.manifest.update(copy.deepcopy(change))
        return self.read_current_manifest()


class DevelopmentVerificationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.manifest = {'phase':'artifacts-published','developmentVerificationPolicy':1,
            'versionPreparation':{'nextDevelopment':{'workspace':str(self.root)}},
            'remoteIntegration':{'completedTasks':{}}}
        self.state = MemoryState(self.manifest)
        self.acceptance = Mock()
        self.acceptance._next_development_can_seed_train.return_value = [{'check':'baselines'}]
        self.runner = Mock(return_value=SimpleNamespace(returncode=0))
        # These cases are about GitHub's runs. This machine's local CI registry and records must
        # not answer for their fabricated commits, whatever CEDAR_HOME the suite runs under.
        no_local_ci = patch('org.metadatacenter.local_ci.gates.cedar_home_from', return_value=None)
        no_local_ci.start()
        self.addCleanup(no_local_ci.stop)

    def repository(self, repo):
        path = self.root / repo / '.github/workflows'
        path.mkdir(parents=True)
        (path / 'ci.yml').write_text('name: CI')
        self.manifest['remoteIntegration']['completedTasks'][repo] = {
            'repository':repo,'develop':{'commit':'a'*40}}

    def run_record(self, **changes):
        return dict({'id':123, 'name':'CI', 'head_sha':'a'*40, 'head_branch':'develop',
            'status':'completed', 'conclusion':'success', 'event':'push',
            'path':'.github/workflows/ci.yml','created_at':dt.datetime.now(dt.timezone.utc).isoformat(),
            'html_url':'https://github.com/metadatacenter/example/actions/runs/123'}, **changes)

    def verifier(self, runs, **kwargs):
        probe = Mock(side_effect=[SimpleNamespace(runs=tuple(items)) for items in runs])
        return DevelopmentVerifier(self.state, acceptance=self.acceptance, runner=self.runner,
            probe=probe, sleeper=Mock(), polls=len(runs), delay=0, environment={}, **kwargs)

    def test_exact_commit_pending_then_success_records_evidence(self):
        self.repository('example')
        verifier = self.verifier([[self.run_record(head_sha='b'*40)], [self.run_record()]])
        result = verify_active_development(self.state, verifier)
        self.assertEqual('development-verified',result['phase'])
        self.assertEqual('a'*40,result['developmentVerification']['repositories']['example']['revision'])
        self.assertEqual(2,self.acceptance._remote_state_still_holds.call_count)
        self.runner.assert_not_called()

    def test_only_pending_repositories_are_polled_again(self):
        self.repository('ready')
        self.repository('waiting')
        verifier = self.verifier([[self.run_record()],
            [self.run_record(status='in_progress',conclusion=None)], [self.run_record()]])
        verify_active_development(self.state,verifier)
        self.assertEqual(['ready','waiting','waiting'],
                         [call.args[0] for call in verifier.probe.call_args_list])

    def test_probes_overlap_without_writing_release_state_from_workers(self):
        self.repository('one'); self.repository('two')
        barrier = threading.Barrier(2)
        owner = threading.get_ident()
        original = self.state.update_current_manifest
        def update(change):
            self.assertEqual(owner, threading.get_ident())
            return original(change)
        self.state.update_current_manifest = update
        def probe(*args, **kwargs):
            barrier.wait(timeout=5)
            return SimpleNamespace(runs=(self.run_record(),))
        verifier = DevelopmentVerifier(self.state, acceptance=self.acceptance,
            runner=self.runner, probe=probe, environment={})
        verify_active_development(self.state, verifier)
        self.assertEqual('development-verified', self.state.manifest['phase'])

    def test_wall_clock_deadline_prevents_another_poll(self):
        self.repository('example')
        verifier = self.verifier([[]],timeout=1,clock=Mock(side_effect=itertools.chain([0], itertools.repeat(2))))
        with self.assertRaisesRegex(ReleaseError,'time limit'):
            verify_active_development(self.state,verifier)
        verifier.probe.assert_not_called()

    def test_failed_ci_stops_immediately_and_preserves_failure(self):
        self.repository('example')
        verifier = self.verifier([[self.run_record(conclusion='failure')]])
        with self.assertRaisesRegex(ReleaseError,'Next-development CI failed'):
            verify_active_development(self.state,verifier)
        self.assertEqual('development-verification-failed',self.state.manifest['phase'])
        self.assertNotIn('completedAt',self.state.manifest['developmentVerification'])

    def github(self, log, *, rerun_refused=False):
        """A runner answering GitHub's job, log and rerun requests for one red run."""
        import json
        requests = []
        def runner(command, **kwargs):
            if command[:2] == ['gh', 'api'] and '/jobs' in command[2]:
                return SimpleNamespace(returncode=0, stdout=json.dumps(
                    {'jobs': [{'name': 'pytest (macos)', 'conclusion': 'failure'},
                              {'name': 'pytest (ubuntu)', 'conclusion': 'success'}], 'total_count': 2}),
                    stderr='')
            if command[:3] == ['gh', 'run', 'view']:
                return SimpleNamespace(returncode=0, stdout=f'pytest (macos)\tSet up job\t{log}\n', stderr='')
            if command[:3] == ['gh', 'run', 'rerun']:
                requests.append(command)
                return SimpleNamespace(returncode=1 if rerun_refused else 0, stdout='',
                                       stderr='refused' if rerun_refused else '')
            return SimpleNamespace(returncode=0, stdout='', stderr='')
        return runner, requests

    def test_a_run_failed_outside_cedar_has_its_failed_jobs_run_again(self):
        self.repository('example')
        self.runner, requests = self.github('##[error]HTTP 504: Unexpected HTTP response: 504')
        verifier = self.verifier([[self.run_record(conclusion='failure', run_attempt=1)],
                                  [self.run_record(status='in_progress', conclusion=None, run_attempt=2)],
                                  [self.run_record(run_attempt=2)]])
        result = verify_active_development(self.state, verifier)
        self.assertEqual('development-verified', result['phase'])
        self.assertEqual([['gh', 'run', 'rerun', '123', '--failed', '--repo', 'metadatacenter/example']],
                         requests)
        [request] = result['developmentVerification']['outsideFaultReruns']['123']['requests']
        self.assertEqual('1', request['afterAttempt'])

    def test_a_failure_in_the_code_is_never_run_again(self):
        self.repository('example')
        self.runner, requests = self.github('FAILED tests/test_x.py::test_y - AssertionError')
        verifier = self.verifier([[self.run_record(conclusion='failure', run_attempt=1)]])
        with self.assertRaisesRegex(ReleaseError, 'Next-development CI failed'):
            verify_active_development(self.state, verifier)
        self.assertEqual([], requests)

    def test_a_run_failing_outside_cedar_is_rerun_twice_and_then_reported(self):
        self.repository('example')
        self.runner, requests = self.github('curl: (22) The requested URL returned error: 503')
        verifier = self.verifier([[self.run_record(conclusion='failure', run_attempt=attempt)]
                                  for attempt in (1, 2, 3)])
        with self.assertRaisesRegex(ReleaseError, 'still failing after 2 reruns'):
            verify_active_development(self.state, verifier)
        self.assertEqual(2, len(requests))

    def test_a_refused_rerun_is_reported(self):
        self.repository('example')
        self.runner, _ = self.github('##[error]HTTP 503: Unexpected HTTP response: 503', rerun_refused=True)
        verifier = self.verifier([[self.run_record(conclusion='failure', run_attempt=1)]])
        with self.assertRaisesRegex(ReleaseError, 'GitHub refused the rerun: refused'):
            verify_active_development(self.state, verifier)

    def local(self, state='passed'):
        from org.metadatacenter.local_ci.run import RepositoryOutcome
        asked = []
        def local_ci(repo, revision):
            asked.append((repo, revision))
            return RepositoryOutcome(repo, revision, state, f'4 job(s) {state}', '/records/x.json')
        return local_ci, asked

    def test_local_ci_answers_when_github_keeps_failing_outside_cedar(self):
        self.repository('example')
        self.runner, requests = self.github('##[error]HTTP 504: Unexpected HTTP response: 504')
        local_ci, asked = self.local()
        verifier = self.verifier([[self.run_record(conclusion='failure', run_attempt=attempt)]
                                  for attempt in (1, 2, 3)], local_ci=local_ci)
        result = verify_active_development(self.state, verifier)
        self.assertEqual('development-verified', result['phase'])
        self.assertEqual((2, [('example', 'a'*40)]), (len(requests), asked))
        answer = result['developmentVerification']['repositories']['example']
        self.assertEqual('local-ci', answer['status'])
        self.assertIn('still failing after 2 reruns', answer['reason'])

    def test_a_local_failure_stops_the_phase(self):
        self.repository('example')
        self.runner, _ = self.github('##[error]HTTP 504: Unexpected HTTP response: 504', rerun_refused=True)
        local_ci, _ = self.local('failed')
        verifier = self.verifier([[self.run_record(conclusion='failure', run_attempt=1)]], local_ci=local_ci)
        with self.assertRaisesRegex(ReleaseError, 'local CI failed: 4 job.s. failed'):
            verify_active_development(self.state, verifier)

    def test_local_ci_answers_when_github_cancelled_every_run(self):
        self.repository('example')
        local_ci, asked = self.local()
        verifier = self.verifier([[self.run_record(conclusion='cancelled')]], local_ci=local_ci)
        result = verify_active_development(self.state, verifier)
        self.assertEqual('development-verified', result['phase'])
        self.assertEqual([('example', 'a'*40)], asked)

    def test_a_cancelled_workflow_holds_the_commit_back_whatever_its_siblings_said(self):
        self.repository('example')
        passed = self.run_record()
        cancelled = self.run_record(id=200, name='Tests', conclusion='cancelled')
        verifier = self.verifier([[passed, cancelled]], local_ci=lambda repo, revision: None)
        with patch('org.metadatacenter.release_support.development.console.print') as said, \
                self.assertRaisesRegex(ReleaseError, 'still pending'):
            verify_active_development(self.state, verifier)
        self.assertIn('example Tests: every run was cancelled; rerun it', str(said.call_args_list))

    def test_a_rerun_or_local_ci_settles_a_cancelled_workflow(self):
        self.repository('example')
        passed = self.run_record()
        cancelled = self.run_record(id=200, name='Tests', conclusion='cancelled')
        rerun = self.run_record(id=200, name='Tests', run_attempt=2)
        verifier = self.verifier([[passed, cancelled], [passed, rerun]],
                                 local_ci=lambda repo, revision: None)
        self.assertEqual('development-verified', verify_active_development(self.state, verifier)['phase'])

        self.manifest['phase'] = 'artifacts-published'
        self.manifest.pop('developmentVerification')
        local_ci, asked = self.local()
        verifier = self.verifier([[passed, cancelled]], local_ci=local_ci)
        self.assertEqual('development-verified', verify_active_development(self.state, verifier)['phase'])
        self.assertEqual([('example', 'a'*40)], asked)

    def test_an_uncovered_repository_keeps_github_s_verdict(self):
        self.repository('example')
        self.runner, _ = self.github('##[error]HTTP 504: Unexpected HTTP response: 504', rerun_refused=True)
        verifier = self.verifier([[self.run_record(conclusion='failure', run_attempt=1)]],
                                 local_ci=lambda repo, revision: None)
        with self.assertRaisesRegex(ReleaseError, 'GitHub refused the rerun'):
            verify_active_development(self.state, verifier)

    def test_a_failure_in_the_code_is_never_handed_to_local_ci(self):
        self.repository('example')
        github_runner, _ = self.github('##[error]HTTP 504: Unexpected HTTP response: 504', rerun_refused=True)
        local_ci, asked = self.local()
        outside = self.run_record(conclusion='failure', run_attempt=1)
        tests = self.run_record(id=200, name='Tests', conclusion='failure')
        def runner(command, **kwargs):
            if '/runs/200/' in ' '.join(command) or command[3:4] == ['200']:
                import json
                if command[:2] == ['gh', 'api']:
                    return SimpleNamespace(returncode=0, stdout=json.dumps(
                        {'jobs': [{'name': 'pytest (macos)', 'conclusion': 'failure'}], 'total_count': 1}),
                        stderr='')
                return SimpleNamespace(returncode=0, stdout='pytest (macos)\tRun\tFAILED test_x\n', stderr='')
            return github_runner(command, **kwargs)
        self.runner = runner
        verifier = self.verifier([[outside, tests]], local_ci=local_ci)
        with self.assertRaisesRegex(ReleaseError, 'example Tests: failure'):
            verify_active_development(self.state, verifier)
        self.assertEqual([], asked)

    def test_an_accepted_red_run_passes_and_is_recorded_as_accepted(self):
        self.repository('example')
        self.manifest['acceptances'] = {'redDevelop': {}, 'mainOnly': [],
                                        'redDevelopment': {'example': '123'}}
        verifier = self.verifier([[self.run_record(conclusion='failure')]])
        result = verify_active_development(self.state, verifier)
        self.assertEqual('development-verified', result['phase'])
        run = result['developmentVerification']['repositories']['example']['runs'][0]
        self.assertEqual(('failure', True), (run['conclusion'], run['accepted']))

    def test_an_acceptance_covers_only_the_run_it_names(self):
        self.repository('example')
        self.manifest['acceptances'] = {'redDevelopment': {'example': '123'}}
        for runs in (
            [self.run_record(id=124, conclusion='failure')],
            [self.run_record(conclusion='failure'),
             self.run_record(id=200, name='Other', conclusion='failure')],
        ):
            with self.subTest(runs=[run['id'] for run in runs]):
                self.manifest['phase'] = 'artifacts-published'
                with self.assertRaisesRegex(ReleaseError, 'Next-development CI failed'):
                    verify_active_development(self.state, self.verifier([runs]))

    def test_aggregator_dispatch_is_after_readiness_and_not_repeated_on_resume(self):
        self.repository('cedar-project')
        verifier = self.verifier([[self.run_record()]])  # old push run is not proof
        with self.assertRaisesRegex(ReleaseError,'still pending'):
            verify_active_development(self.state,verifier)
        self.runner.assert_called_once()
        self.acceptance._published_artifacts_still_hold.assert_called_once()
        self.acceptance._next_development_can_seed_train.assert_called_once()
        verifier = self.verifier([[self.run_record(event='workflow_dispatch')]])
        verify_active_development(self.state,verifier)
        self.runner.assert_called_once()

    def test_unavailable_snapshots_prevent_dispatch(self):
        self.repository('cedar-project')
        self.acceptance._published_artifacts_still_hold.side_effect=ReleaseError('snapshot missing')
        with self.assertRaisesRegex(ReleaseError,'snapshot missing'):
            verify_active_development(self.state,self.verifier([[]]))
        self.runner.assert_not_called()

    def test_uncertain_dispatch_is_durable_and_reconciles(self):
        self.repository('cedar-project')
        self.runner.return_value.returncode=1
        with self.assertRaisesRegex(ReleaseError,'uncertain outcome'):
            verify_active_development(self.state,self.verifier([[]]))
        self.assertIn('cedar-project',self.state.manifest['developmentVerification']['dispatches'])
        verify_active_development(self.state,self.verifier([[self.run_record(event='workflow_dispatch')]]))
        self.runner.assert_called_once()

    def test_new_stage_is_resumable_and_legacy_ledgers_keep_their_contract(self):
        self.assertEqual('development',_next_release_stage(self.manifest))
        for phase in ('verifying-development','development-verification-failed'):
            self.assertEqual('development',_next_release_stage({**self.manifest,'phase':phase}))
        self.assertEqual('acceptance',_next_release_stage({**self.manifest,'phase':'development-verified'}))
        self.assertEqual('acceptance',_next_release_stage({'phase':'artifacts-published'}))
        stages=release_stages(self.manifest)
        for first,second in zip(stages,stages[1:]):
            self.assertIn(first.done_phase,second.entry_phases)

    def test_unchanged_pending_ci_is_quiet_between_heartbeats(self):
        self.repository('example')
        pending = self.run_record(status='in_progress', conclusion=None)
        verifier = self.verifier([[pending], [pending], [self.run_record()]], clock=lambda: 0)
        with patch('org.metadatacenter.release_support.development.console.print') as output:
            verify_active_development(self.state, verifier)
        reports = [call for call in output.call_args_list if 'pending' in str(call)]
        self.assertEqual(1, len(reports))

    def test_the_model_library_develop_is_not_gated_on_its_own_ci(self):
        """The release commits onto the library's develop as it finds it, so its CI is the library's."""
        library = 'cedar-model-typescript-library'
        self.repository('example')
        self.repository(library)
        self.manifest['releaseRepositories'] = ['example']
        self.manifest['versionPreparation']['nextDevelopment']['repositories'] = {
            'example': {}, library: {}}
        probe = Mock(return_value=SimpleNamespace(runs=(self.run_record(),)))
        verifier = DevelopmentVerifier(self.state, acceptance=self.acceptance, runner=self.runner,
            probe=probe, sleeper=Mock(), polls=1, delay=0, environment={})

        result = verify_active_development(self.state, verifier)

        self.assertEqual('development-verified', result['phase'])
        self.assertEqual(['example'], [call.args[0] for call in probe.call_args_list])
        self.assertEqual('not-gated',
                         result['developmentVerification']['repositories'][library]['status'])

    def test_declined_local_ci_is_attempted_only_once(self):
        self.repository('example')
        cancelled = self.run_record(status='completed', conclusion='cancelled')
        local_ci = Mock(return_value=None)
        verifier = self.verifier([[cancelled], [cancelled], [self.run_record()]],
                                 local_ci=local_ci, clock=lambda: 0)
        result = verify_active_development(self.state, verifier)
        self.assertEqual('development-verified', result['phase'])
        self.assertEqual(1, local_ci.call_count)
