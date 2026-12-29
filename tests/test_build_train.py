import datetime as dt
import io
import json
import os
import datetime as _train_status_dt
import shutil
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from org.metadatacenter import build, publish, smoke_gate
from org.metadatacenter.train_support import status as train_status, workflow as train_workflow
from org.metadatacenter.util.BuildTrain import BuildTrain, DockerTrain, NpmTrain, TrainStateNotFound
from org.metadatacenter.util.Util import Util
from org.metadatacenter.worker.BuildTrainWorker import BuildTrainWorker
from tests.train_fixtures import completed_stage


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


class BuildTrainTest(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()
        for target in ('_packaging_preflight', '_report_wrapper_preflight', '_contract_preflight',
                       '_terminology_fixture_preflight', '_mcp_sources_preflight', '_mcp_ci_preflight'):
            probe = patch('org.metadatacenter.train_support.preflight.' + target)
            probe.start()
            self.addCleanup(probe.stop)

    def test_allocate_uses_parent_snapshot_and_utc_minute(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(Util, 'cedar_home', directory):
            parent = Path(directory) / 'cedar-parent'
            parent.mkdir()
            (parent / 'pom.xml').write_text(
                '<project><artifactId>cedar-parent</artifactId><version>2.9.3-SNAPSHOT</version></project>',
                encoding='utf-8',
            )
            self.assertEqual(
                '2.9.3-dev.20260824.1847',
                BuildTrain.allocate(dt.datetime(2026, 8, 24, 18, 47, tzinfo=dt.timezone.utc)),
            )

    def test_current_reads_completed_pointer(self):
        def opener(url, timeout):
            self.assertTrue(url.endswith('/current.json'))
            self.assertEqual(15, timeout)
            return Response(json.dumps({'version': '2.9.3-dev.20260824.1847'}).encode())

        self.assertEqual(
            '2.9.3-dev.20260824.1847',
            BuildTrain.current(environment={}, opener=opener),
        )

    def test_docker_current_reads_only_the_verified_image_pointer(self):
        def opener(url, timeout):
            self.assertTrue(url.endswith('/docker/current.json'))
            self.assertEqual(15, timeout)
            return Response(json.dumps({'version': '2.9.3-dev.20260824.1847'}).encode())

        self.assertEqual(
            '2.9.3-dev.20260824.1847',
            DockerTrain.current(environment={}, opener=opener),
        )

    def test_docker_completion_validates_immutable_image_inventory(self):
        version = '2.9.3-dev.20260824.1847'

        def opener(url, timeout):
            self.assertTrue(url.endswith(f'/docker/completed/{version}.json'))
            self.assertEqual(15, timeout)
            return Response(json.dumps({
                'version': version,
                'images': [{
                    'image': 'cedar-server-artifact',
                    'reference': f'registry.example/cedar-server-artifact:{version}',
                    'digest': 'sha256:' + 'a' * 64,
                }],
            }).encode())

        completion = DockerTrain.completion(version, opener=opener)
        self.assertEqual('sha256:' + 'a' * 64, completion['images'][0]['digest'])

    def test_docker_completion_rejects_an_invalid_digest(self):
        version = '2.9.3-dev.20260824.1847'

        def opener(_url, timeout):
            self.assertEqual(15, timeout)
            return Response(json.dumps({
                'version': version,
                'images': [{
                    'image': 'cedar-server-artifact',
                    'reference': f'registry.example/cedar-server-artifact:{version}',
                    'digest': 'latest',
                }],
            }).encode())

        with self.assertRaisesRegex(ValueError, 'invalid image digest'):
            DockerTrain.completion(version, opener=opener)

    def test_npm_current_reads_only_the_verified_package_pointer(self):
        def opener(url, timeout):
            self.assertTrue(url.endswith('/npm/current.json'))
            self.assertEqual(15, timeout)
            return Response(json.dumps({'version': '2.9.3-dev.20260824.1847'}).encode())

        self.assertEqual(
            '2.9.3-dev.20260824.1847',
            NpmTrain.current(environment={}, opener=opener),
        )

    @patch.object(BuildTrain, 'allocate', return_value='2.9.3-dev.20260824.1847')
    @patch("org.metadatacenter.train_support.preflight._preflight", return_value=((44, 'model', 'cee', 7, 3), None))
    @patch('org.metadatacenter.worker.BuildTrainWorker.subprocess.run')
    def test_cli_allocates_and_dispatches_a_new_train(self, run, preflight, allocate):
        run.return_value.returncode = 0
        run.return_value.stdout = (
            'https://github.com/metadatacenter/cedar-development/actions/runs/33097135798\n'
        )
        run.return_value.stderr = ''
        result = self.runner.invoke(publish.app, ['train'])
        self.assertEqual(0, result.exit_code, result.output)
        allocate.assert_called_once_with()
        preflight.assert_called_once_with('2.9.3-dev.20260824.1847', None)
        self.assertIn('version=2.9.3-dev.20260824.1847', run.call_args.args[0])
        self.assertIn('resume=false', run.call_args.args[0])
        self.assertIn('develop', run.call_args.args[0])
        self.assertIn(
            'Compact live summary: cedarcli publish train-status '
            '2.9.3-dev.20260824.1847 --watch',
            result.output,
        )
        self.assertIn(
            'Detailed GitHub output: gh run watch 33097135798 '
            '--repo metadatacenter/cedar-development --compact --exit-status',
            result.output,
        )
        self.assertNotIn('Detailed live output: gh run list', result.output)

    @patch.object(BuildTrain, 'allocate', return_value='2.9.3-dev.20260824.1847')
    @patch("org.metadatacenter.train_support.preflight._preflight", return_value=((44, 'model', 'cee', 7, 3), None))
    @patch('org.metadatacenter.worker.BuildTrainWorker.subprocess.run')
    def test_cli_does_not_call_a_run_listing_a_follow_command(self, run, _allocate, _preflight):
        run.return_value.returncode = 0
        run.return_value.stdout = ''
        run.return_value.stderr = ''
        result = self.runner.invoke(publish.app, ['train'])
        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn('did not return the exact run ID', result.output)
        self.assertIn('Find it with: gh run list', result.output)
        self.assertNotIn('Detailed live output: gh run list', result.output)

    def test_cli_does_not_expose_a_version_option(self):
        result = self.runner.invoke(publish.app, [
            'train', '--version', '2.9.3-dev.20260824.1847',
        ])
        self.assertNotEqual(0, result.exit_code)
        self.assertIn('No such option', result.output)

    @patch("org.metadatacenter.train_support.preflight._preflight", return_value=((44, 'model', 'cee', 7, 3), None))
    @patch.object(BuildTrain, '_read', side_effect=TrainStateNotFound())
    @patch("org.metadatacenter.train_support.workflow._workflow_run", return_value={
        'databaseId': 42, 'status': 'completed', 'conclusion': 'failure'})
    @patch('org.metadatacenter.worker.BuildTrainWorker.subprocess.run')
    def test_cli_resume_retries_failed_jobs_without_rebuilding_successful_jobs(self, run, _workflow, _read, _preflight):
        run.return_value.returncode = 0
        result = self.runner.invoke(publish.app, [
            'train', '--resume', '2.9.3-dev.20260824.1847',
        ])
        self.assertEqual(0, result.exit_code, result.output)
        self.assertEqual(['gh', 'run', 'rerun', '42', '--failed', '--repo',
                          'metadatacenter/cedar-development'], run.call_args.args[0])
        self.assertIn('Retrying failed jobs', result.output)
        self.assertIn('actions/runs/42', result.output)

    @patch("org.metadatacenter.train_support.preflight._preflight")
    @patch.object(BuildTrain, '_read', side_effect=completed_stage)
    @patch('org.metadatacenter.worker.BuildTrainWorker.subprocess.run')
    def test_completed_train_is_never_dispatched_again(self, run, _read, _preflight):
        result = self.runner.invoke(publish.app, ['train', '--resume', '2.9.3-dev.20260824.1847'])
        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn('no retry is needed', result.output)
        run.assert_not_called()

    def test_retry_selection_uses_update_time_including_original_run_retries(self):
        version = '2.9.3-dev.20260824.1847'
        retried = {'databaseId': 1, 'displayTitle': f'Build train {version}',
                   'createdAt': '2026-08-24T18:47:00Z', 'updatedAt': '2026-08-24T20:00:00Z'}
        duplicate = {'databaseId': 2, 'displayTitle': f'Build train {version} (resume)',
                     'createdAt': '2026-08-24T19:00:00Z', 'updatedAt': '2026-08-24T19:15:00Z'}
        with patch('org.metadatacenter.train_support.workflow._workflow_runs', return_value=[duplicate, retried]):
            self.assertEqual(retried, BuildTrainWorker._workflow_run(version))

    def test_completion_record_wins_over_cancelled_duplicate_workflow(self):
        with (
            patch.object(BuildTrain, '_read', side_effect=completed_stage),
            patch('org.metadatacenter.train_support.workflow._workflow_run', return_value={'databaseId': 2}),
            patch('org.metadatacenter.train_support.workflow._workflow_progress',
                  return_value={'status': 'completed', 'conclusion': 'cancelled'}),
            patch('org.metadatacenter.train_support.survey.releasability_survey', return_value=([], [], 42)),
        ):
            result = self.runner.invoke(publish.app, ['train-status', '2.9.3-dev.20260824.1847'])
        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn('Decision: complete', result.output)

    @patch("org.metadatacenter.train_support.survey._open_work", return_value=[])
    def test_cli_dry_run_checks_but_never_dispatches(self, _open_work):
        subprocess_result = type('Result', (), {
            'returncode': 0, 'stdout': '', 'stderr': '',
        })()
        with (
            patch.object(BuildTrain, 'allocate', return_value='2.9.3-dev.20260824.1847'),
            patch.object(
                BuildTrain, '_read',
                side_effect=TrainStateNotFound(),
            ),
            patch("org.metadatacenter.train_support.preflight._configuration_summary",
                return_value=(44, 'cedar-model-typescript-library',
                              'cedar-embeddable-editor', 7, 3),
            ),
            patch("org.metadatacenter.train_support.preflight._local_configuration_preflight") as local_config,
            patch("org.metadatacenter.train_support.survey._source_alignment", return_value=[]),
            patch("org.metadatacenter.train_support.preflight._anonymous_source_readability_preflight"),
            patch("org.metadatacenter.train_support.preflight._source_ci_preflight") as source_ci,
            patch("org.metadatacenter.train_support.preflight._smoke_gate_preflight") as smoke_gate,
            patch("org.metadatacenter.train_support.preflight._component_preflight") as components,
            patch("org.metadatacenter.train_support.preflight._npm_configuration_preflight") as npm_config,
            patch("org.metadatacenter.train_support.preflight._publication_targets_preflight") as targets,
            patch('org.metadatacenter.worker.BuildTrainWorker.subprocess.run',
                  return_value=subprocess_result) as run,
        ):
            result = self.runner.invoke(publish.app, ['train', '--dry-run'])
        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn('DRY RUN', result.output)
        self.assertIn('prospective ID; not reserved', result.output)
        self.assertIn('44 repositories', result.output)
        self.assertIn('7 frontends', result.output)
        self.assertIn('readable without credentials', result.output)
        self.assertIn('Would dispatch:', result.output)
        self.assertIn('No changes made.', result.output)
        self.assertEqual(3, run.call_count)
        local_config.assert_called_once_with()
        targets.assert_called_once_with()
        source_ci.assert_called_once_with(None)
        smoke_gate.assert_called_once_with(None)
        npm_config.assert_called_once_with()
        self.assertFalse(any(call.args[0][1:3] == ['workflow', 'run'] for call in run.call_args_list))

    def test_cli_dry_run_refuses_a_train_id_collision(self):
        with (
            patch.object(BuildTrain, 'allocate', return_value='2.9.3-dev.20260824.1847'),
            patch.object(
                BuildTrain, '_read',
                return_value={'version': '2.9.3-dev.20260824.1847'},
            ),
            patch('org.metadatacenter.worker.BuildTrainWorker.subprocess.run') as run,
        ):
            result = self.runner.invoke(publish.app, ['train', '--dry-run'])
        self.assertEqual(1, result.exit_code, result.output)
        self.assertIn('already exists', result.output)
        run.assert_not_called()

    @patch("org.metadatacenter.train_support.survey._open_work", return_value=[])
    def test_cli_resume_dry_run_reports_the_next_incomplete_stage(self, _open_work):
        version = '2.9.3-dev.20260824.1847'

        def state(path):
            if path in {f'trains/{version}.json', f'completed/{version}.json'}:
                return {'version': version}
            raise TrainStateNotFound()

        subprocess_result = type('Result', (), {
            'returncode': 0, 'stdout': '', 'stderr': '',
        })()
        with (
            patch.object(BuildTrain, '_read', side_effect=state),
            patch.object(train_workflow, '_workflow_run', return_value=None),
            patch("org.metadatacenter.train_support.preflight._configuration_summary",
                return_value=(44, 'cedar-model-typescript-library',
                              'cedar-embeddable-editor', 7, 3),
            ),
            patch("org.metadatacenter.train_support.survey._source_alignment", return_value=[]),
            patch("org.metadatacenter.train_support.preflight._anonymous_source_readability_preflight"),
            patch("org.metadatacenter.train_support.preflight._source_ci_preflight"),
            patch("org.metadatacenter.train_support.preflight._smoke_gate_preflight") as smoke_gate,
            patch("org.metadatacenter.train_support.preflight._component_preflight"),
            patch("org.metadatacenter.train_support.preflight._npm_configuration_preflight"),
            patch("org.metadatacenter.train_support.preflight._publication_targets_preflight"),
            patch('org.metadatacenter.worker.BuildTrainWorker.subprocess.run',
                  return_value=subprocess_result) as run,
        ):
            result = self.runner.invoke(publish.app, [
                'train', '--resume', version, '--dry-run',
            ])
        smoke_gate.assert_called_once_with({'version': version})
        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn('Mode: resume', result.output)
        self.assertIn('Next incomplete stage: npm plan', result.output)
        self.assertIn('resume=true', result.output)
        self.assertFalse(any(call.args[0][1:3] == ['workflow', 'run'] for call in run.call_args_list))

    def test_train_configuration_summary_validates_the_npm_graph(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(Util, 'cedar_home', directory):
            ops = Path(directory) / 'cedar-development' / 'ops'
            ops.mkdir(parents=True)
            (ops / 'build/build-train.json').parent.mkdir(parents=True, exist_ok=True)
            (ops / 'build/build-train.json').write_text(json.dumps({
                'organization': 'metadatacenter',
                'sourceBranch': 'develop',
                'repositories': ['model', 'cee', 'frontend', 'demo'],
                'mavenRepositories': ['model'],
                'phases': [{'name': 'model', 'repository': 'model'}],
                'requiredArtifacts': ['model'],
            }), encoding='utf-8')
            (ops / 'build/frontend-train.json').parent.mkdir(parents=True, exist_ok=True)
            (ops / 'build/frontend-train.json').write_text(json.dumps({
                'model': {'repository': 'model'},
                'cee': {'repository': 'cee'},
                'frontends': [{
                    'id': 'main', 'image': 'frontend-main',
                    'repository': 'frontend', 'npmVersionVariable': 'MAIN_VERSION',
                }],
                'additionalCeeConsumers': [{'repository': 'demo'}],
            }), encoding='utf-8')
            (ops / 'build/docker-train.json').parent.mkdir(parents=True, exist_ok=True)
            (ops / 'build/docker-train.json').write_text(json.dumps({
                'groups': {
                    'javaBase': ['java'],
                    'microserviceBase': ['microservice'],
                    'infrastructure': [f'infra-{index}' for index in range(7)],
                    'microservices': [f'server-{index}' for index in range(17)],
                    'frontends': ['frontend-main'],
                },
            }), encoding='utf-8')
            self.assertEqual(
                (4, 'model', 'cee', 1, 1),
                BuildTrainWorker._configuration_summary(),
            )

    def test_build_no_longer_exposes_train(self):
        result = self.runner.invoke(build.app, ['train'])
        self.assertNotEqual(0, result.exit_code)
        self.assertIn('No such command', result.output)

    @patch("org.metadatacenter.train_support.workflow._workflow_run", return_value=None)
    @patch.object(BuildTrain, '_read')
    def test_cli_reports_each_persisted_train_stage(self, read, _workflow):
        read.side_effect = lambda path: (
            {'version': '2.9.3-dev.20260824.1847'}
            if path.startswith(('trains/', 'completed/', 'npm/'))
            else (_ for _ in ()).throw(TrainStateNotFound())
        )
        result = self.runner.invoke(publish.app, [
            'train-status', '2.9.3-dev.20260824.1847',
        ])
        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn('npm model: recorded', result.output)
        self.assertIn('npm CEE: recorded', result.output)
        self.assertIn('npm frontends: recorded', result.output)
        self.assertIn('Docker: pending', result.output)
        self.assertIn(
            'https://github.com/metadatacenter/cedar-development/blob/'
            'build-trains/npm/completed/2.9.3-dev.20260824.1847.json',
            result.output,
        )
        self.assertIn(BuildTrain.STATE_BROWSE_URL, result.output)
        self.assertNotIn(f'Manifests: {BuildTrain.STATE_BASE_URL}/', result.output)
        self.assertIn('source state is recorded and publication is incomplete', result.output)
        self.assertIn('cedarcli publish train --resume', result.output)

    @staticmethod
    def _recorded_except_docker(path):
        if path.startswith(('trains/', 'completed/', 'npm/')):
            return {'version': '2.9.3-dev.20260824.1847'}
        raise TrainStateNotFound()

    @staticmethod
    def _concluded(seconds_ago):
        finished = _train_status_dt.datetime.now(_train_status_dt.timezone.utc) - \
            _train_status_dt.timedelta(seconds=seconds_ago)
        return {
            'databaseId': 13, 'status': 'completed', 'conclusion': 'success',
            'updatedAt': finished.strftime('%Y-%m-%dT%H:%M:%SZ'),
        }

    @patch.object(BuildTrain, '_read')
    def test_a_train_whose_record_is_still_in_flight_is_not_offered_for_resume(self, read):
        read.side_effect = self._recorded_except_docker
        with patch("org.metadatacenter.train_support.workflow._workflow_run",
                   return_value=self._concluded(5)), \
                patch("org.metadatacenter.train_support.workflow._workflow_progress",
                      return_value=self._concluded(5)):
            result = self.runner.invoke(publish.app, ['train-status', '2.9.3-dev.20260824.1847'])

        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn('Decision: completing', result.output)
        self.assertNotIn('resume this ID', result.output)
        self.assertNotIn('cedarcli publish train --resume', result.output)

    @patch.object(BuildTrain, '_read')
    def test_a_train_stopped_long_ago_is_still_offered_for_resume(self, read):
        read.side_effect = self._recorded_except_docker
        with patch("org.metadatacenter.train_support.workflow._workflow_run",
                   return_value=self._concluded(3600)), \
                patch("org.metadatacenter.train_support.workflow._workflow_progress",
                      return_value=self._concluded(3600)):
            result = self.runner.invoke(publish.app, ['train-status', '2.9.3-dev.20260824.1847'])

        self.assertEqual(0, result.exit_code, result.output)
        self.assertNotIn('Decision: completing', result.output)
        self.assertIn('source state is recorded and publication is incomplete', result.output)

    def test_a_clock_behind_github_s_does_not_read_as_stopped_long_ago(self):
        self.assertTrue(train_status._finishing(self._concluded(-20)))
        self.assertTrue(train_status._finishing(self._concluded(20)))
        self.assertFalse(train_status._finishing(self._concluded(3600)))
        self.assertFalse(train_status._finishing(self._concluded(-3600)))

    def test_progress_says_when_the_workflow_ended(self):
        ended = '2026-08-24T18:47:00Z'
        answers = {
            'jobs': {'total_count': 0, 'jobs': []},
            'run': {'status': 'completed', 'conclusion': 'success', 'updated_at': ended,
                    'html_url': 'https://github.com/run/13', 'run_attempt': 1},
        }

        def api(command, **_kwargs):
            body = answers['jobs' if '/jobs' in ' '.join(command) else 'run']
            return subprocess.CompletedProcess(command, 0, json.dumps(body), '')

        with patch('subprocess.run', side_effect=api):
            progress = train_workflow._workflow_progress(13)

        self.assertEqual(ended, progress['updatedAt'])

    @staticmethod
    def _complete_train(path):
        return {**completed_stage(path), 'repositories': {'repo-one': 'a' * 40}}

    def _train_status_with_survey(self, survey_result):
        with patch.object(BuildTrain, '_read', side_effect=self._complete_train), \
                patch("org.metadatacenter.train_support.workflow._workflow_run",
                      return_value={'databaseId': 13, 'status': 'completed',
                                    'conclusion': 'success'}), \
                patch("org.metadatacenter.train_support.workflow._workflow_progress",
                      return_value={'status': 'completed', 'conclusion': 'success',
                                    'url': 'https://github.example/runs/13', 'jobs': []}), \
                patch("org.metadatacenter.train_support.survey.releasability_survey",
                      return_value=survey_result):
            return self.runner.invoke(publish.app, ['train-status', '2.9.3-dev.20260824.1847'])

    def test_a_complete_train_reports_that_it_can_still_back_a_release(self):
        result = self._train_status_with_survey(([], [], 44))
        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn('Releasable: yes', result.output)
        self.assertIn('all 44 captured heads are unchanged', result.output)

    def test_a_complete_train_names_the_repositories_that_spent_it(self):
        result = self._train_status_with_survey((['cedar-libraries', 'cedar-project'], [], 44))
        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn('Releasable: no', result.output)
        self.assertIn('2 of 44 captured repositories have advanced', result.output)
        self.assertIn('cedar-libraries', result.output)
        self.assertIn('cedar-project', result.output)
        self.assertIn('needs a new train', result.output)

    def test_a_train_whose_heads_cannot_be_read_is_not_called_releasable(self):
        result = self._train_status_with_survey(([], ['cedar-user-server'], 44))
        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn('Releasable: unproven', result.output)
        self.assertIn('cedar-user-server', result.output)

    def test_local_publication_preflight_uses_maven_settings_without_exposing_password(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            settings = home / '.m2' / 'settings.xml'
            settings.parent.mkdir(parents=True)
            settings.write_text(
                '<settings><servers><server><id>bmir-nexus-releases</id>'
                '<username>settings-user</username><password>settings-secret</password>'
                '</server></servers></settings>',
                encoding='utf-8',
            )
            cedar_home = Path(directory) / 'CEDAR'
            controller = cedar_home / 'cedar-development' / 'ops' / 'build' / 'build_train.py'
            controller.parent.mkdir(parents=True)
            controller.write_text('# controller\n', encoding='utf-8')
            completed = type('Completed', (), {
                'returncode': 0,
                'stdout': 'OK Nexus service status\nOK Docker registry authentication\n',
                'stderr': '',
            })()
            with patch.object(Util, 'cedar_home', str(cedar_home)), \
                    patch.dict(os.environ, {'HOME': str(home)}, clear=True), \
                    patch('org.metadatacenter.worker.BuildTrainWorker.subprocess.run',
                          return_value=completed) as run:
                BuildTrainWorker._publication_targets_preflight()

        environment = run.call_args.kwargs['env']
        self.assertEqual('settings-user', environment['BMIR_NEXUS_USERNAME'])
        self.assertEqual('settings-secret', environment['BMIR_NEXUS_PASSWORD'])
        self.assertNotIn('settings-secret', completed.stdout)
        self.assertEqual('probe-publication', run.call_args.args[0][-1])

    def test_failed_run_names_subcheck_and_selects_resume_for_recorded_source(self):
        version = '2.9.3-dev.20260824.1847'

        def state(path):
            if path == f'trains/{version}.json':
                return {'version': version}
            raise TrainStateNotFound()

        workflow = {'databaseId': 12, 'status': 'completed', 'conclusion': 'failure'}
        progress = {
            'status': 'completed', 'conclusion': 'failure', 'url': 'https://example/run/12',
            'jobs': [{
                'name': 'npm 2/3 · wire model and publish CEE',
                'status': 'completed', 'conclusion': 'failure',
                'steps': [{'name': 'Gate CEE', 'conclusion': 'failure'}],
            }],
        }
        with patch.object(BuildTrain, '_read', side_effect=state), \
                patch("org.metadatacenter.train_support.workflow._workflow_run", return_value=workflow), \
                patch("org.metadatacenter.train_support.workflow._workflow_progress", return_value=progress):
            result = self.runner.invoke(publish.app, ['train-status', version])

        self.assertEqual(1, result.exit_code, result.output)
        self.assertIn('Failed subcheck: npm 2/3', result.output)
        self.assertIn('Gate CEE', result.output)
        self.assertIn(f'--resume {version}', result.output)
        self.assertIn('--dry-run', result.output)
        self.assertIn('Publication may be partial', result.output)

    def test_failure_before_source_state_requires_a_new_train(self):
        version = '2.9.3-dev.20260824.1847'
        with patch.object(
                BuildTrain, '_read', side_effect=TrainStateNotFound()), \
                patch("org.metadatacenter.train_support.workflow._workflow_run", return_value={'databaseId': 1}), \
                patch.object(train_workflow, '_workflow_progress',
                             return_value={'status': 'completed', 'conclusion': 'failure'}):
            result = self.runner.invoke(publish.app, ['train-status', version])

        self.assertEqual(1, result.exit_code, result.output)
        self.assertIn('no source state was recorded; use a new train ID', result.output)
        self.assertIn('Publication: none can have started', result.output)
        self.assertIn('Recommended command: cedarcli publish train', result.output)

    def test_matrix_counts_images_once_and_requires_both_platforms(self):
        def job(i, arch, outcome):
            return {'name': f'microservices (cedar-{i}, {arch}, ubuntu-latest)', 'conclusion': outcome}

        jobs = [job(i, arch, 'success') for i in range(27) for arch in ('amd64', 'arm64')]
        self.assertIn('images 27/27 done', train_status._workflow_summary({'jobs': jobs}))
        self.assertEqual('26/27 done, 1 running', train_status._image_summary(jobs[:-1]))
        jobs[-1]['conclusion'] = 'failure'
        self.assertEqual('26/27 done, 1 failed', train_status._image_summary(jobs))

    def test_watch_waits_for_dispatch_to_appear(self):
        version = '2.9.3-dev.20260824.1847'
        with (
            patch.object(train_workflow, '_workflow_run', side_effect=[None, {'databaseId': 12}]),
            patch.object(train_workflow, '_workflow_progress',
                         return_value={'status': 'completed', 'conclusion': 'success'}),
            patch.object(train_workflow, '_read_stage', side_effect=TrainStateNotFound()),
            patch.object(train_workflow, '_stage_records', return_value=[('Docker', 'done', 'verified', None)]),
            patch.object(train_status, '_render_releasability'),
            patch.object(train_status.time, 'sleep') as sleep,
        ):
            result = self.runner.invoke(publish.app, ['train-status', version, '--watch'])
        sleep.assert_called_once_with(10)
        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn('Decision: complete', result.output)

    def test_unindexed_train_never_recommends_another_dispatch(self):
        for watch in (False, True):
            with (
                patch.object(train_workflow, '_workflow_run', return_value=None),
                patch.object(BuildTrain, '_read', side_effect=TrainStateNotFound()),
                patch.object(train_status.time, 'sleep') as sleep,
            ):
                args = ['train-status', '2.9.3-dev.20260824.1847']
                result = self.runner.invoke(publish.app, args + (['--watch'] if watch else []))
            self.assertEqual(int(watch), result.exit_code, result.output)
            self.assertIn('indexing', result.output)
            self.assertNotIn('new train ID', result.output)
            self.assertEqual(9 if watch else 0, sleep.call_count)

    def test_watch_reports_compact_matrix_counts_then_completion(self):
        version = '2.9.3-dev.20260824.1847'
        workflow = {'databaseId': 13, 'status': 'in_progress', 'conclusion': None}
        running = {
            'status': 'in_progress', 'conclusion': None, 'url': 'https://example/run/13',
            'jobs': [
                {'name': 'publish-maven', 'status': 'completed', 'conclusion': 'success'},
                {'name': 'npm 1/3 · model', 'status': 'completed', 'conclusion': 'success'},
                {'name': 'java-base', 'status': 'completed', 'conclusion': 'success'},
            ],
        }
        complete = {
            'status': 'completed', 'conclusion': 'success', 'url': 'https://example/run/13',
            'jobs': running['jobs'],
        }
        with patch.object(BuildTrain, '_read', side_effect=completed_stage), \
                patch("org.metadatacenter.train_support.workflow._workflow_run", return_value=workflow), \
                patch("org.metadatacenter.train_support.workflow._workflow_progress", side_effect=[running, complete]), \
                patch('org.metadatacenter.worker.BuildTrainWorker.time.sleep') as sleep:
            result = self.runner.invoke(publish.app, ['train-status', version, '--watch'])

        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn('npm 1/3 done', result.output)
        self.assertIn('images 1/27 done', result.output)
        self.assertIn('Decision: complete; do not resume or abandon', result.output)
        sleep.assert_called_once_with(10)

    def test_watch_heartbeats_with_active_step_when_stage_counts_do_not_change(self):
        version = '2.9.3-dev.20260824.1847'
        workflow = {'databaseId': 13, 'status': 'in_progress', 'conclusion': None}
        running = {
            'status': 'in_progress', 'conclusion': None, 'url': 'https://example/run/13',
            'jobs': [{
                'name': 'publish-maven', 'status': 'in_progress', 'conclusion': None,
                'steps': [{
                    'name': 'Build and publish the Maven train',
                    'status': 'in_progress', 'conclusion': None,
                }],
            }],
        }
        complete = {
            'status': 'completed', 'conclusion': 'success', 'url': 'https://example/run/13',
            'jobs': [{
                'name': 'publish-maven', 'status': 'completed', 'conclusion': 'success',
                'steps': [],
            }],
        }
        with patch.object(BuildTrain, '_read', side_effect=completed_stage), \
                patch("org.metadatacenter.train_support.workflow._workflow_run", return_value=workflow), \
                patch("org.metadatacenter.train_support.workflow._workflow_progress",
                    side_effect=[running, running, complete]), \
                patch('org.metadatacenter.worker.BuildTrainWorker.time.monotonic',
                      side_effect=[0, 0, 61]), \
                patch('org.metadatacenter.worker.BuildTrainWorker.time.sleep'):
            result = self.runner.invoke(publish.app, ['train-status', version, '--watch'])

        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn('active publish-maven —', result.output)
        self.assertIn('Build and publish the Maven train', result.output)
        self.assertIn('elapsed 0:01:01', result.output)


if __name__ == '__main__':
    unittest.main()


class OpenWorkRefusalTest(unittest.TestCase):
    """A train is built from GitHub, so local work it cannot see must stop the dispatch.

    The failure this prevents is silent: the train reports success, its images are built and
    verified, and the change someone believed they were shipping is in none of them.
    """

    def _home(self, directory, repositories):
        ops = Path(directory) / 'cedar-development' / 'ops'
        ops.mkdir(parents=True)
        (ops / 'build/build-train.json').parent.mkdir(parents=True, exist_ok=True)
        (ops / 'build/build-train.json').write_text(json.dumps({
            'organization': 'metadatacenter',
            'sourceBranch': 'develop',
            'repositories': repositories,
        }), encoding='utf-8')
        for repository in repositories:
            (Path(directory) / repository / '.git').mkdir(parents=True)
        return directory

    def test_a_clean_estate_reports_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            self._home(directory, ['cedar-a', 'cedar-b'])
            with patch.object(Util, 'cedar_home', directory), \
                    patch("org.metadatacenter.train_support.git._git", return_value=(0, '', '')):
                self.assertEqual([], BuildTrainWorker._open_work())

    def test_an_uncommitted_change_is_named(self):
        with tempfile.TemporaryDirectory() as directory:
            self._home(directory, ['cedar-a'])

            def git(_root, *arguments):
                if arguments[0] == 'status':
                    return 0, ' M pom.xml\n M src/Main.java', ''
                return 0, '0', ''

            with patch.object(Util, 'cedar_home', directory), \
                    patch("org.metadatacenter.train_support.git._git", side_effect=git):
                findings = BuildTrainWorker._open_work()
            self.assertEqual(1, len(findings))
            self.assertIn('cedar-a has 2 uncommitted change(s)', findings[0])

    def test_an_unpushed_commit_is_named(self):
        with tempfile.TemporaryDirectory() as directory:
            self._home(directory, ['cedar-a'])

            def git(_root, *arguments):
                if arguments[0] == 'status':
                    return 0, '', ''
                return 0, '2', ''

            with patch.object(Util, 'cedar_home', directory), \
                    patch("org.metadatacenter.train_support.git._git", side_effect=git):
                findings = BuildTrainWorker._open_work()
            self.assertEqual(1, len(findings))
            self.assertIn('cedar-a has 2 unpushed commit(s) on develop', findings[0])

    def test_a_repository_absent_from_this_machine_is_not_a_finding(self):
        """The train reads GitHub; a repository not checked out here holds no local work."""
        with tempfile.TemporaryDirectory() as directory:
            ops = Path(directory) / 'cedar-development' / 'ops'
            ops.mkdir(parents=True)
            (ops / 'build/build-train.json').parent.mkdir(parents=True, exist_ok=True)
            (ops / 'build/build-train.json').write_text(json.dumps({
                'organization': 'metadatacenter',
                'sourceBranch': 'develop',
                'repositories': ['cedar-not-cloned'],
            }), encoding='utf-8')
            with patch.object(Util, 'cedar_home', directory):
                self.assertEqual([], BuildTrainWorker._open_work())

    def test_source_alignment_requires_develop_and_the_live_remote_head(self):
        with tempfile.TemporaryDirectory() as directory:
            self._home(directory, ['cedar-a'])

            def git(_root, *arguments):
                if arguments[:2] == ('rev-parse', '--abbrev-ref'):
                    return 0, 'feature', ''
                if arguments[:2] == ('rev-parse', 'refs/heads/develop'):
                    return 0, 'a' * 40, ''
                if arguments[0] == 'ls-remote':
                    return 0, f"{'b' * 40}\trefs/heads/develop", ''
                return 0, '', ''

            with patch.object(Util, 'cedar_home', directory), \
                    patch("org.metadatacenter.train_support.git._git", side_effect=git):
                findings = BuildTrainWorker._source_alignment()

        self.assertEqual(2, len(findings))
        self.assertIn('not develop', findings[0])
        self.assertIn('local develop is', findings[1])

    def test_an_active_train_blocks_a_second_dispatch(self):
        result = type('Result', (), {
            'returncode': 0,
            'stdout': '123\tin_progress\tBuild train 2.9.5-dev.20260901.1200\n',
            'stderr': '',
        })()
        with patch('org.metadatacenter.worker.BuildTrainWorker.subprocess.run',
                   return_value=result):
            active = BuildTrainWorker._active_workflow_runs()

        self.assertEqual(1, len(active))
        self.assertIn('in_progress', active[0])

    @unittest.skipUnless(shutil.which('jq'), 'jq evaluates the filter given to gh')
    def test_every_run_that_has_not_finished_is_active(self):
        states = ['queued', 'in_progress', 'waiting', 'pending', 'requested', 'completed']
        runs = [{'databaseId': number, 'status': state, 'displayTitle': 'Build train'}
                for number, state in enumerate(states)]
        real = subprocess.run

        def gh(command, **_options):
            return real(['jq', '-r', command[command.index('--jq') + 1]],
                        input=json.dumps(runs), text=True, capture_output=True, check=True)

        with patch('org.metadatacenter.train_support.workflow.subprocess.run', side_effect=gh):
            active = BuildTrainWorker._active_workflow_runs()

        self.assertEqual(states[:-1], [line.split('\t')[1] for line in active])

    def test_local_train_preflight_checks_the_exact_develop_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            self._home(directory, ['cedar-a'])
            workflows = Path(directory) / 'cedar-a' / '.github' / 'workflows'
            workflows.mkdir(parents=True)
            (workflows / 'ci.yml').write_text('name: CI\n', encoding='utf-8')
            run = {
                'name': 'CI', 'status': 'completed', 'conclusion': 'success',
                'id': 7, 'event': 'push', 'head_branch': 'develop', 'head_sha': 'a' * 40,
            }
            with (
                    patch.object(Util, 'cedar_home', directory),
                    patch("org.metadatacenter.train_support.git._git", return_value=(
                        0, f"{'a' * 40}\trefs/heads/develop", '')),
                    patch(
                        'org.metadatacenter.train_support.survey.probe_exact_commit',
                        return_value=SimpleNamespace(runs=(run,)),
                    ) as probe,
            ):
                BuildTrainWorker._source_ci_preflight()

        probe.assert_called_once()
        self.assertEqual('cedar-a', probe.call_args.args[0])
        self.assertEqual('a' * 40, probe.call_args.args[1])

    def test_local_train_preflight_refuses_pending_ci_with_run_url(self):
        with tempfile.TemporaryDirectory() as directory:
            self._home(directory, ['cedar-a'])
            workflows = Path(directory) / 'cedar-a' / '.github' / 'workflows'
            workflows.mkdir(parents=True)
            (workflows / 'ci.yml').write_text('name: CI\n', encoding='utf-8')
            run = {
                'name': 'CI', 'status': 'in_progress', 'conclusion': None,
                'id': 7, 'html_url': 'https://github.example/runs/7',
                'event': 'push', 'head_branch': 'develop', 'head_sha': 'a' * 40,
            }
            with (
                    patch.object(Util, 'cedar_home', directory),
                    patch("org.metadatacenter.train_support.git._git", return_value=(
                        0, f"{'a' * 40}\trefs/heads/develop", '')),
                    patch(
                        'org.metadatacenter.train_support.survey.probe_exact_commit',
                        return_value=SimpleNamespace(runs=(run,)),
                    ),
            ):
                with self.assertRaisesRegex(ValueError, 'in_progress.*runs/7'):
                    BuildTrainWorker._source_ci_preflight()

    def test_local_train_requires_cedar_development_source_validation_ci(self):
        with tempfile.TemporaryDirectory() as directory:
            self._home(directory, ['cedar-development'])
            workflows = Path(directory) / 'cedar-development' / '.github' / 'workflows'
            workflows.mkdir(parents=True)
            (workflows / 'build-train.yml').write_text('name: train\n', encoding='utf-8')
            (workflows / 'release-tooling-ci.yml').write_text('name: CI\n', encoding='utf-8')
            only_train = {
                'name': 'Immutable development build train', 'status': 'in_progress',
                'conclusion': None, 'path': '.github/workflows/build-train.yml',
            }
            with (
                    patch.object(Util, 'cedar_home', directory),
                    patch("org.metadatacenter.train_support.git._git", return_value=(
                        0, f"{'a' * 40}\trefs/heads/develop", '')),
                    patch(
                        'org.metadatacenter.train_support.survey.probe_exact_commit',
                        return_value=SimpleNamespace(runs=(only_train,)),
                    ),
            ):
                with self.assertRaisesRegex(ValueError, 'cedar-development: no CI run'):
                    BuildTrainWorker._source_ci_preflight()

    def test_train_preflight_names_unsafe_npmrc_keys_without_values(self):
        with tempfile.TemporaryDirectory() as directory:
            npmrc = Path(directory) / '.npmrc'
            npmrc.write_text(
                'always-auth=true\n//registry.example/:_authToken=secret\n',
                encoding='utf-8',
            )
            with patch.dict(os.environ, {'NPM_CONFIG_USERCONFIG': str(npmrc)}, clear=False):
                with self.assertRaisesRegex(ValueError, 'publication authentication'):
                    BuildTrainWorker._npm_configuration_preflight()

    def test_dispatch_refuses_and_runs_no_workflow(self):
        with patch("org.metadatacenter.train_support.preflight._preflight", side_effect=ValueError(
                'source repositories hold work the train cannot see')), \
                patch.object(BuildTrain, 'allocate', return_value='2.9.4-dev.20260901.0400'), \
                patch('org.metadatacenter.worker.BuildTrainWorker.subprocess.run') as run:
            self.assertEqual(1, BuildTrainWorker.dispatch())
        run.assert_not_called()


class PreflightReportTest(unittest.TestCase):
    """The dispatch preflight reports every finding at once, and the CI question stands alone."""

    def setUp(self):
        self.runner = CliRunner()
        for target in ('org.metadatacenter.train_support.preflight._packaging_preflight',
                       'org.metadatacenter.train_support.preflight._report_wrapper_preflight',
                       'org.metadatacenter.train_support.preflight._terminology_fixture_preflight',
                       'org.metadatacenter.train_support.preflight._mcp_sources_preflight',
                       'org.metadatacenter.train_support.preflight._mcp_ci_preflight',
                       'org.metadatacenter.train_support.reporting._contracts_component.contract_survey'):
            probe = patch(target, return_value=[])
            probe.start()
            self.addCleanup(probe.stop)

    @staticmethod
    def _home(directory, repositories, workflows=()):
        ops = Path(directory) / 'cedar-development' / 'ops'
        ops.mkdir(parents=True)
        (ops / 'build/build-train.json').parent.mkdir(parents=True, exist_ok=True)
        (ops / 'build/build-train.json').write_text(json.dumps({
            'organization': 'metadatacenter',
            'sourceBranch': 'develop',
            'repositories': repositories,
        }), encoding='utf-8')
        for repository in repositories:
            (Path(directory) / repository / '.git').mkdir(parents=True)
            if repository in workflows:
                folder = Path(directory) / repository / '.github' / 'workflows'
                folder.mkdir(parents=True)
                (folder / 'ci.yml').write_text('name: CI\n', encoding='utf-8')
        return directory

    def test_the_newest_dispatched_train_is_chosen_by_time_not_by_name(self):
        runs = [
            {'displayTitle': 'Build train 2.9.9-dev.20260905.0900',
             'createdAt': '2026-09-05T09:00:00Z'},
            {'displayTitle': 'Build train 2.10.0-dev.20260906.0100',
             'createdAt': '2026-09-06T01:00:00Z'},
            {'displayTitle': 'Publication preflight canary', 'createdAt': '2026-09-07T00:00:00Z'},
        ]
        result = type('Result', (), {
            'returncode': 0, 'stdout': json.dumps(runs), 'stderr': '',
        })()
        with patch('org.metadatacenter.worker.BuildTrainWorker.subprocess.run',
                   return_value=result):
            self.assertEqual(
                '2.10.0-dev.20260906.0100', BuildTrainWorker._newest_dispatched_train())

    def test_train_status_without_an_id_reports_the_newest_train(self):
        version = '2.9.8-dev.20260905.0436'
        with (
            patch("org.metadatacenter.train_support.workflow._newest_dispatched_train", return_value=version),
            patch("org.metadatacenter.train_support.workflow._workflow_run", return_value=None),
            patch.object(BuildTrain, '_read', side_effect=TrainStateNotFound()),
        ):
            result = self.runner.invoke(publish.app, ['train-status'])
        self.assertEqual(0, result.exit_code, result.output)
        self.assertIn(f'Newest dispatched train: {version}', result.output)
        self.assertIn(f'Build train {version}', result.output)

    def test_train_status_without_any_dispatched_train_says_so(self):
        result = type('Result', (), {'returncode': 0, 'stdout': '[]', 'stderr': ''})()
        with patch('org.metadatacenter.worker.BuildTrainWorker.subprocess.run',
                   return_value=result):
            outcome = self.runner.invoke(publish.app, ['train-status'])
        self.assertEqual(1, outcome.exit_code, outcome.output)
        self.assertIn('no dispatched build train was found', outcome.output)

    def test_the_local_phase_reports_every_finding_and_asks_nothing_remote(self):
        with (
            patch.object(BuildTrain, '_read', side_effect=TrainStateNotFound()),
            patch("org.metadatacenter.train_support.preflight._configuration_summary",
                         return_value=(43, 'model', 'cee', 7, 3)),
            patch("org.metadatacenter.train_support.preflight._local_configuration_preflight", side_effect=ValueError(
                'local train configuration preflight failed:\n'
                '2 npm lock baselines fail review:\n  first lock\n  second lock')),
            patch("org.metadatacenter.train_support.preflight._github_preflight") as github,
            patch("org.metadatacenter.train_support.workflow._active_workflow_runs") as active,
            patch("org.metadatacenter.train_support.survey._open_work", return_value=[
                'cedar-x has 1 uncommitted change(s), which the train cannot see']),
            patch("org.metadatacenter.train_support.survey._source_alignment") as alignment,
            patch("org.metadatacenter.train_support.preflight._anonymous_source_readability_preflight") as readable,
            patch("org.metadatacenter.train_support.preflight._source_ci_preflight") as source_ci,
            patch("org.metadatacenter.train_support.preflight._smoke_gate_preflight") as smoke,
            patch("org.metadatacenter.train_support.preflight._component_preflight"),
            patch("org.metadatacenter.train_support.preflight._npm_configuration_preflight") as npm_config,
            patch("org.metadatacenter.train_support.preflight._publication_targets_preflight") as targets,
        ):
            with self.assertRaises(ValueError) as refused:
                BuildTrainWorker._preflight('2.9.9-dev.20260905.1200', None)

        message = str(refused.exception)
        self.assertIn('2 preflight findings', message)
        self.assertIn('- local train configuration preflight failed', message)
        self.assertIn('  first lock', message)
        self.assertIn('  second lock', message)
        self.assertIn('- source repositories hold work the train cannot see: cedar-x', message)
        self.assertIn('were not asked', message)
        npm_config.assert_called_once_with()
        for remote in (github, active, alignment, readable, source_ci, smoke, targets):
            remote.assert_not_called()

    def test_a_rehearsal_asks_the_remote_phase_after_a_local_finding(self):
        """A remote finding can take minutes to clear, so a rehearsal names it beside the local one."""
        with (
            patch.object(BuildTrain, '_read', side_effect=TrainStateNotFound()),
            patch("org.metadatacenter.train_support.preflight._configuration_summary",
                         return_value=(43, 'model', 'cee', 7, 3)),
            patch("org.metadatacenter.train_support.preflight._local_configuration_preflight", side_effect=ValueError(
                'local train configuration preflight failed: 1 npm lock baseline fails review')),
            patch("org.metadatacenter.train_support.preflight._github_preflight") as github,
            patch("org.metadatacenter.train_support.workflow._active_workflow_runs", return_value=[]),
            patch("org.metadatacenter.train_support.survey._open_work", return_value=[]),
            patch("org.metadatacenter.train_support.survey._source_alignment", return_value=[]),
            patch("org.metadatacenter.train_support.preflight._anonymous_source_readability_preflight") as readable,
            patch("org.metadatacenter.train_support.preflight._source_ci_preflight") as source_ci,
            patch("org.metadatacenter.train_support.preflight._contract_preflight", side_effect=ValueError(
                'cross-repository contracts do not cover the heads a train would capture')),
            patch("org.metadatacenter.train_support.preflight._smoke_gate_preflight", side_effect=ValueError(
                'no passing whole-stack smoke run covers this source: cedar-x moved')) as smoke,
            patch("org.metadatacenter.train_support.preflight._component_preflight"),
            patch("org.metadatacenter.train_support.preflight._npm_configuration_preflight"),
            patch("org.metadatacenter.train_support.preflight._publication_targets_preflight") as targets,
        ):
            with self.assertRaises(ValueError) as refused:
                BuildTrainWorker._preflight('2.9.9-dev.20260905.1200', None, rehearsal=True)

        message = str(refused.exception)
        self.assertIn('3 preflight findings', message)
        self.assertIn('- local train configuration preflight failed', message)
        self.assertIn('- no passing whole-stack smoke run covers this source', message)
        self.assertIn('- cross-repository contracts do not cover the heads', message)
        self.assertNotIn('were not asked', message)
        for remote in (github, readable, source_ci, smoke, targets):
            remote.assert_called_once()

    def test_a_dry_run_is_a_rehearsal_and_a_dispatch_is_not(self):
        with (
            patch.object(BuildTrain, 'allocate', return_value='2.9.3-dev.20260824.1847'),
            patch("org.metadatacenter.train_support.preflight._preflight",
                  side_effect=ValueError('refused')) as preflight,
        ):
            rehearsed = self.runner.invoke(publish.app, ['train', '--dry-run'])
            dispatched = self.runner.invoke(publish.app, ['train'])

        self.assertEqual((1, 1), (rehearsed.exit_code, dispatched.exit_code))
        rehearsal, dispatch = preflight.call_args_list
        self.assertEqual({'rehearsal': True}, rehearsal.kwargs)
        self.assertEqual({}, dispatch.kwargs)

    def test_the_remote_phase_reports_every_finding_together(self):
        with (
            patch.object(BuildTrain, '_read', side_effect=TrainStateNotFound()),
            patch("org.metadatacenter.train_support.preflight._configuration_summary",
                         return_value=(43, 'model', 'cee', 7, 3)),
            patch("org.metadatacenter.train_support.preflight._local_configuration_preflight"),
            patch("org.metadatacenter.train_support.preflight._github_preflight"),
            patch("org.metadatacenter.train_support.workflow._active_workflow_runs", return_value=[]),
            patch("org.metadatacenter.train_support.survey._open_work", return_value=[]),
            patch("org.metadatacenter.train_support.survey._source_alignment", return_value=[
                'cedar-z local develop is 11111111, but GitHub develop is 22222222']),
            patch("org.metadatacenter.train_support.preflight._anonymous_source_readability_preflight"),
            patch("org.metadatacenter.train_support.preflight._source_ci_preflight", side_effect=ValueError(
                'train source CI is not settled: cedar-y: CI concluded failure')) as source_ci,
            patch("org.metadatacenter.train_support.preflight._smoke_gate_preflight"),
            patch("org.metadatacenter.train_support.preflight._component_preflight"),
            patch("org.metadatacenter.train_support.preflight._npm_configuration_preflight"),
            patch("org.metadatacenter.train_support.preflight._publication_targets_preflight") as targets,
        ):
            with self.assertRaises(ValueError) as refused:
                BuildTrainWorker._preflight('2.9.9-dev.20260905.1200', None)

        message = str(refused.exception)
        self.assertIn('2 preflight findings', message)
        self.assertIn('- local source checkouts do not match GitHub develop: cedar-z', message)
        self.assertIn('- train source CI is not settled: cedar-y', message)
        self.assertNotIn('were not asked', message)
        source_ci.assert_called_once_with(None)
        targets.assert_called_once_with()

    def test_an_unreadable_configuration_stops_before_every_other_check(self):
        with (
            patch.object(BuildTrain, '_read', side_effect=TrainStateNotFound()),
            patch("org.metadatacenter.train_support.preflight._configuration_summary",
                         side_effect=ValueError('cannot read build-train configuration: no such file')),
            patch("org.metadatacenter.train_support.preflight._local_configuration_preflight") as local_config,
            patch("org.metadatacenter.train_support.survey._open_work") as open_work,
            patch("org.metadatacenter.train_support.preflight._component_preflight") as components,
            patch("org.metadatacenter.train_support.preflight._npm_configuration_preflight") as npm_config,
            patch("org.metadatacenter.train_support.preflight._github_preflight") as github,
        ):
            with self.assertRaises(ValueError) as refused:
                BuildTrainWorker._preflight('2.9.9-dev.20260905.1200', None)

        message = str(refused.exception)
        self.assertIn('cannot read build-train configuration', message)
        for later in (local_config, open_work, components, npm_config, github):
            later.assert_not_called()

    def test_a_single_finding_is_reported_as_itself(self):
        self.assertEqual('only one', BuildTrainWorker._preflight_failure(['only one']))

    def test_github_dependent_checks_are_skipped_once_the_cli_has_failed(self):
        with (
            patch.object(BuildTrain, '_read', side_effect=TrainStateNotFound()),
            patch("org.metadatacenter.train_support.preflight._configuration_summary",
                         return_value=(43, 'model', 'cee', 7, 3)),
            patch("org.metadatacenter.train_support.preflight._local_configuration_preflight"),
            patch("org.metadatacenter.train_support.preflight._github_preflight", side_effect=ValueError(
                'GitHub CLI authentication failed: not logged in')),
            patch("org.metadatacenter.train_support.workflow._active_workflow_runs") as active,
            patch("org.metadatacenter.train_support.survey._open_work", return_value=[]),
            patch("org.metadatacenter.train_support.survey._source_alignment", return_value=[
                'cedar-z local develop is 11111111, but GitHub develop is 22222222']),
            patch("org.metadatacenter.train_support.preflight._anonymous_source_readability_preflight"),
            patch("org.metadatacenter.train_support.preflight._source_ci_preflight") as source_ci,
            patch("org.metadatacenter.train_support.preflight._smoke_gate_preflight"),
            patch("org.metadatacenter.train_support.preflight._component_preflight"),
            patch("org.metadatacenter.train_support.preflight._npm_configuration_preflight"),
            patch("org.metadatacenter.train_support.preflight._publication_targets_preflight"),
        ):
            with self.assertRaises(ValueError) as refused:
                BuildTrainWorker._preflight('2.9.9-dev.20260905.1200', None)

        message = str(refused.exception)
        self.assertIn('2 preflight findings', message)
        self.assertIn('GitHub CLI authentication failed', message)
        self.assertIn('cedar-z local develop', message)
        active.assert_not_called()
        source_ci.assert_not_called()

    def test_local_configuration_preflight_reports_every_line_of_the_refusal(self):
        result = type('Result', (), {
            'returncode': 1, 'stdout': '',
            'stderr': 'ERROR: 2 npm lock baselines fail review:\n  first lock\n  second lock\n'
                      'Review each',
        })()
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(Util, 'cedar_home', directory), \
                patch('org.metadatacenter.worker.BuildTrainWorker.subprocess.run',
                      return_value=result):
            with self.assertRaises(ValueError) as refused:
                BuildTrainWorker._local_configuration_preflight()
        message = str(refused.exception)
        self.assertTrue(message.startswith('local train configuration preflight failed:\n'))
        self.assertIn('first lock', message)
        self.assertIn('second lock', message)
        self.assertNotIn('ERROR:', message)

    def test_source_ci_survey_classifies_each_head(self):
        sha = 'a' * 40

        def git(root, *arguments):
            if arguments[0] == 'ls-remote':
                return 0, f'{sha}\trefs/heads/develop', ''
            if arguments[0] == 'ls-tree':
                has_workflow = (Path(root) / '.github' / 'workflows').exists()
                return 0, ('.github/workflows/ci.yml' if has_workflow else ''), ''
            raise AssertionError(arguments)

        runs = {
            'cedar-a': ({'name': 'CI', 'status': 'completed', 'conclusion': 'success', 'id': 5,
                         'event': 'push', 'head_branch': 'develop', 'head_sha': sha},),
            'cedar-b': ({'name': 'CI', 'status': 'completed', 'conclusion': 'failure', 'id': 7,
                         'event': 'push', 'head_branch': 'develop', 'head_sha': sha,
                         'html_url': 'https://github.example/runs/7',
                         'repository': {'full_name': 'metadatacenter/cedar-b'}},),
        }
        with tempfile.TemporaryDirectory() as directory:
            self._home(directory, ['cedar-a', 'cedar-b', 'cedar-c'], workflows=('cedar-a', 'cedar-b'))
            with (
                patch.object(Util, 'cedar_home', directory),
                patch("org.metadatacenter.train_support.git._git", side_effect=git),
                patch('org.metadatacenter.train_support.survey.probe_exact_commit',
                      side_effect=lambda repository, *_a, **_k: SimpleNamespace(
                          runs=runs[repository])),
            ):
                verdicts = BuildTrainWorker.source_ci_survey()

        by_repository = {verdict.repository: verdict for verdict in verdicts}
        self.assertEqual('green', by_repository['cedar-a'].state)
        red = by_repository['cedar-b']
        self.assertEqual(('red', '7', 'metadatacenter/cedar-b', 'https://github.example/runs/7'),
                         (red.state, red.run_id, red.run_repository, red.url))
        self.assertTrue(red.blocks_a_train)
        advisory = by_repository['cedar-c']
        self.assertEqual('advisory', advisory.state)
        self.assertFalse(advisory.blocks_a_train)

    def _survey_of_a_commit_that_passed_here(self, *, source='ledger', published=False, runs=()):
        """Survey one repository whose commit local CI passed, and say what was asked of GitHub."""
        from org.metadatacenter.local_ci.evidence import LocalVerdict
        sha = 'a' * 40

        def git(root, *arguments):
            if arguments[0] == 'ls-remote':
                return 0, f'{sha}\trefs/heads/develop', ''
            if arguments[0] == 'ls-tree':
                return 0, '.github/workflows/ci.yml', ''
            raise AssertionError(arguments)

        runs = tuple({'status': 'completed', 'id': 9 - index, 'event': 'push',
                      'head_branch': 'develop', 'head_sha': sha, **run}
                     for index, run in enumerate(runs))
        with tempfile.TemporaryDirectory() as directory:
            self._home(directory, ['cedar-a'], workflows=('cedar-a',))
            with (
                patch.object(Util, 'cedar_home', directory),
                patch("org.metadatacenter.train_support.git._git", side_effect=git),
                patch('org.metadatacenter.local_ci.gates.local_answer', return_value=LocalVerdict(
                    'green', 'local CI passed on workstation at 2026-11-10 15:00 UTC', source)),
                patch('org.metadatacenter.local_ci.gates.published_answer', return_value=LocalVerdict(
                    'green' if published else 'none', 'cedar/local-ci', 'status')) as status,
                patch('org.metadatacenter.train_support.survey.probe_exact_commit',
                      return_value=SimpleNamespace(runs=runs)) as probe,
            ):
                [verdict] = BuildTrainWorker.source_ci_survey()
        return verdict, status.call_count, probe.call_count

    def test_a_status_another_machine_posted_needs_nothing_more_of_github(self):
        verdict, statuses, probes = self._survey_of_a_commit_that_passed_here(source='status')

        self.assertEqual(('green', 'local CI'), (verdict.state, verdict.workflow))
        self.assertEqual((0, 0), (statuses, probes))

    def test_a_record_here_whose_status_is_posted_is_one_the_runner_can_read(self):
        verdict, statuses, probes = self._survey_of_a_commit_that_passed_here(published=True)

        self.assertEqual('green', verdict.state)
        self.assertEqual((1, 0), (statuses, probes))

    def test_a_record_here_passes_unposted_when_github_actions_is_green_too(self):
        verdict, _statuses, probes = self._survey_of_a_commit_that_passed_here(
            runs=({'name': 'CI', 'conclusion': 'success'},))

        self.assertEqual(('green', 'local CI'), (verdict.state, verdict.workflow))
        self.assertEqual(1, probes)

    def test_a_record_here_alone_is_refused_because_the_runner_cannot_read_it(self):
        """The train's hosted preflight holds no machine's records, so it would refuse this commit."""
        verdict, _statuses, _probes = self._survey_of_a_commit_that_passed_here(
            runs=({'name': 'Test', 'conclusion': 'cancelled',
                   'html_url': 'https://github.example/runs/9'},
                  {'name': 'Lint', 'conclusion': 'success'}))

        self.assertEqual(('pending', 'https://github.example/runs/9'), (verdict.state, verdict.url))
        self.assertTrue(verdict.blocks_a_train)
        self.assertIn("the train's runner reads GitHub", verdict.detail)
        self.assertIn('every Test run for aaaaaaaa was cancelled', verdict.detail)
        self.assertIn('cedarcli ci status --post cedar-a', verdict.detail)

    def test_a_cancelled_workflow_is_reported_beside_the_one_that_finished(self):
        sha = 'a' * 40

        def git(root, *arguments):
            if arguments[0] == 'ls-remote':
                return 0, f'{sha}\trefs/heads/develop', ''
            if arguments[0] == 'ls-tree':
                return 0, '.github/workflows/ci.yml', ''
            raise AssertionError(arguments)

        runs = tuple({'status': 'completed', 'event': 'push', 'head_branch': 'develop',
                      'head_sha': sha, **run} for run in (
            {'name': 'Test', 'conclusion': 'cancelled', 'id': 8,
             'html_url': 'https://github.example/runs/8',
             'repository': {'full_name': 'metadatacenter/cedar-a'}},
            {'name': 'Lint', 'conclusion': 'success', 'id': 7}))
        with tempfile.TemporaryDirectory() as directory:
            self._home(directory, ['cedar-a'], workflows=('cedar-a',))
            with (
                patch.object(Util, 'cedar_home', directory),
                patch("org.metadatacenter.train_support.git._git", side_effect=git),
                patch('org.metadatacenter.train_support.survey.probe_exact_commit',
                      return_value=SimpleNamespace(runs=runs)),
            ):
                verdicts = BuildTrainWorker.source_ci_survey()

        by_workflow = {verdict.workflow: verdict for verdict in verdicts}
        self.assertEqual('green', by_workflow['Lint'].state)
        cancelled = by_workflow['Test']
        self.assertEqual(('missing', '8', 'https://github.example/runs/8'),
                         (cancelled.state, cancelled.run_id, cancelled.url))
        self.assertIn('every Test run for aaaaaaaa was cancelled; rerun it', cancelled.detail)
        self.assertTrue(cancelled.blocks_a_train)

    def test_watch_lines_stay_whole_on_a_narrow_console(self):
        """A log follower greps one report per line; a wrapped heartbeat defeats that."""
        version = '2.9.3-dev.20260824.1847'
        workflow = {'databaseId': 13, 'status': 'in_progress', 'conclusion': None}
        running = {
            'status': 'in_progress', 'conclusion': None, 'url': 'https://example/run/13',
            'jobs': [{'name': 'publish-maven', 'status': 'in_progress', 'conclusion': None,
                      'steps': [{'name': 'Preflight every train source and publication target',
                                 'status': 'in_progress', 'conclusion': None}]}],
        }
        complete = {'status': 'completed', 'conclusion': 'success',
                    'url': 'https://example/run/13', 'jobs': running['jobs']}
        from rich.console import Console
        buffer = io.StringIO()
        with (
            patch.object(BuildTrain, '_read', side_effect=completed_stage),
            patch("org.metadatacenter.train_support.workflow._workflow_run", return_value=workflow),
            patch("org.metadatacenter.train_support.workflow._workflow_progress", side_effect=[running, complete]),
            patch('org.metadatacenter.worker.BuildTrainWorker.time.sleep'),
            patch('org.metadatacenter.train_support.output.console',
                  Console(file=buffer, width=60, force_terminal=False)),
        ):
            BuildTrainWorker.status(version, watch=True)

        heartbeat = [line for line in buffer.getvalue().splitlines()
                     if line.startswith('Workflow in_progress')]
        self.assertEqual(1, len(heartbeat), buffer.getvalue())
        self.assertIn('elapsed 0:00:00', heartbeat[0])
        self.assertGreater(len(heartbeat[0]), 60)

    def _verdict(self, repository, state, **fields):
        from org.metadatacenter.worker.BuildTrainWorker import SourceCIVerdict
        values = {
            'repository': repository, 'revision': 'b' * 40, 'workflow': 'CI',
            'state': state, 'detail': f'CI is {state}',
        }
        values.update(fields)
        return SourceCIVerdict(**values)

    def test_report_source_ci_lists_what_is_not_green_and_hints_a_rerun(self):
        verdicts = [
            self._verdict('cedar-a', 'green', detail='CI concluded success'),
            self._verdict('cedar-b', 'red', detail='CI concluded failure', run_id='7',
                          run_repository='metadatacenter/cedar-b',
                          url='https://github.example/runs/7'),
            self._verdict('cedar-c', 'pending', detail='CI is in_progress'),
            self._verdict('cedar-d', 'advisory', workflow='',
                          detail='cedar-d has no workflow contract; the train gates its outputs.'),
        ]
        from rich.console import Console
        buffer = io.StringIO()
        with (
            patch("org.metadatacenter.train_support.survey.source_ci_survey", return_value=verdicts),
            patch('org.metadatacenter.train_support.output.console',
                  Console(file=buffer, width=200, force_terminal=False)),
        ):
            code = BuildTrainWorker.report_source_ci()
        output = buffer.getvalue()

        self.assertEqual(1, code)
        self.assertNotIn('cedar-a', output)
        self.assertIn('cedar-b', output)
        self.assertIn('https://github.example/runs/7', output)
        self.assertIn('gh run rerun 7 --failed --repo metadatacenter/cedar-b', output)
        self.assertIn('1 green, 1 red, 1 pending, 0 without a run, 1 without a workflow, 0 unreadable',
                      output)
        self.assertIn('A train would refuse: 2 verdict(s)', output)

    def test_report_source_ci_can_list_every_head_and_passes_when_all_are_green(self):
        verdicts = [
            self._verdict('cedar-a', 'green', detail='CI concluded success'),
            self._verdict('cedar-d', 'advisory', workflow='',
                          detail='cedar-d has no workflow contract; the train gates its outputs.'),
        ]
        from rich.console import Console
        buffer = io.StringIO()
        with (
            patch("org.metadatacenter.train_support.survey.source_ci_survey", return_value=verdicts),
            patch('org.metadatacenter.train_support.output.console',
                  Console(file=buffer, width=200, force_terminal=False)),
        ):
            code = BuildTrainWorker.report_source_ci(show_all=True)
        output = buffer.getvalue()

        self.assertEqual(0, code)
        self.assertIn('cedar-a', output)
        self.assertIn('a train may be dispatched', output)


class SmokeGatePreflightTest(unittest.TestCase):
    """A train ships only a source a passing whole-stack smoke run has covered."""

    HEADS = {'cedar-a': 'a' * 40, 'cedar-b': 'b' * 40}

    def test_a_new_train_is_judged_by_the_local_develop_heads(self):
        with (
            patch.object(Util, 'cedar_home', '/tmp/cedar-smoke'),
            patch.object(smoke_gate, 'train_repositories', return_value=['cedar-a', 'cedar-b']),
            patch.object(smoke_gate, 'develop_heads', return_value=(self.HEADS, [], [])) as heads,
            patch.object(smoke_gate, 'absent_repositories', return_value=[]),
            patch.object(smoke_gate, 'findings_for', return_value=[]) as findings,
        ):
            BuildTrainWorker._smoke_gate_preflight(None)

        heads.assert_called_once_with('/tmp/cedar-smoke', ['cedar-a', 'cedar-b'])
        findings.assert_called_once_with('/tmp/cedar-smoke', self.HEADS)

    def test_a_repository_not_checked_out_here_refuses_a_new_train(self):
        # The train would capture it from GitHub, carrying code no run on this machine tested, as a
        # resumed train and a release already say of a source the record does not name.
        with (
            patch.object(Util, 'cedar_home', '/tmp/cedar-smoke'),
            patch.object(smoke_gate, 'train_repositories', return_value=['cedar-a', 'cedar-b']),
            patch.object(smoke_gate, 'develop_heads', return_value=({'cedar-a': 'a' * 40}, [], [])),
            patch.object(smoke_gate, 'absent_repositories', return_value=['cedar-b']),
            patch.object(smoke_gate, 'findings_for', return_value=[]) as findings,
        ):
            with self.assertRaises(ValueError) as refused:
                BuildTrainWorker._smoke_gate_preflight(None)

        self.assertIn('cedar-b are not checked out here', str(refused.exception))
        findings.assert_not_called()

    def test_a_resumed_train_is_judged_by_its_recorded_source(self):
        recorded = {'cedar-a': 'c' * 40}
        with (
            patch.object(Util, 'cedar_home', '/tmp/cedar-smoke'),
            patch.object(smoke_gate, 'develop_heads') as heads,
            patch.object(smoke_gate, 'findings_for', return_value=[]) as findings,
        ):
            BuildTrainWorker._smoke_gate_preflight({'version': 'x', 'repositories': recorded})

        heads.assert_not_called()
        findings.assert_called_once_with('/tmp/cedar-smoke', recorded)

    def test_an_uncovered_source_refuses_with_every_reason(self):
        with (
            patch.object(Util, 'cedar_home', '/tmp/cedar-smoke'),
            patch.object(smoke_gate, 'train_repositories', return_value=['cedar-a']),
            patch.object(smoke_gate, 'develop_heads', return_value=(self.HEADS, [], [])),
            patch.object(smoke_gate, 'absent_repositories', return_value=[]),
            patch.object(smoke_gate, 'findings_for', return_value=[
                'cedar-a: the smoke run at T tested 11111111, this source is aaaaaaaa',
                'the browser smoke was FAIL at T',
            ]),
        ):
            with self.assertRaises(ValueError) as refused:
                BuildTrainWorker._smoke_gate_preflight(None)

        message = str(refused.exception)
        self.assertTrue(message.startswith('no passing whole-stack smoke run covers this source: '))
        self.assertIn('cedar-a: the smoke run at T', message)
        self.assertIn('the browser smoke was FAIL', message)

    def test_a_head_that_cannot_be_resolved_refuses_before_the_record_is_read(self):
        with (
            patch.object(Util, 'cedar_home', '/tmp/cedar-smoke'),
            patch.object(smoke_gate, 'train_repositories', return_value=['cedar-a']),
            patch.object(smoke_gate, 'develop_heads', return_value=(
                {}, [], ['cedar-a has no local develop branch'])),
            patch.object(smoke_gate, 'findings_for') as findings,
        ):
            with self.assertRaises(ValueError) as refused:
                BuildTrainWorker._smoke_gate_preflight(None)

        self.assertIn('cedar-a has no local develop branch', str(refused.exception))
        findings.assert_not_called()


class AnonymousSourceReadabilityTest(unittest.TestCase):
    """The runner reads every source without credentials, so the preflight must too."""

    CONFIGURATION = {
        'organization': 'metadatacenter',
        'sourceBranch': 'develop',
        'repositories': ['cedar-a', 'cedar-b'],
    }

    def _home(self, directory, configuration=None):
        ops = Path(directory) / 'cedar-development' / 'ops'
        ops.mkdir(parents=True)
        (ops / 'build/build-train.json').parent.mkdir(parents=True, exist_ok=True)
        (ops / 'build/build-train.json').write_text(
            json.dumps(self.CONFIGURATION if configuration is None else configuration),
            encoding='utf-8',
        )
        return directory

    @staticmethod
    def _result(returncode=0, stdout='c' * 40 + '\trefs/heads/develop\n'):
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr='')

    def test_a_readable_source_settles(self):
        with tempfile.TemporaryDirectory() as directory:
            home = self._home(directory)
            with (
                patch.object(Util, 'cedar_home', home),
                patch('org.metadatacenter.train_support.preflight.subprocess.run',
                      return_value=self._result()) as run,
            ):
                BuildTrainWorker._anonymous_source_readability_preflight()

        self.assertEqual(2, run.call_count)
        urls = {call.args[0][-2] for call in run.call_args_list}
        self.assertEqual({
            'https://github.com/metadatacenter/cedar-a.git',
            'https://github.com/metadatacenter/cedar-b.git',
        }, urls)

    def test_the_probe_carries_none_of_the_operator_credentials(self):
        invocation = {
            'CEDAR_HOME': '/tmp/x', 'GH_TOKEN': 'secret', 'GITHUB_TOKEN': 'secret',
            'GIT_ASKPASS': '/usr/bin/askpass', 'SSH_ASKPASS': '/usr/bin/askpass',
            'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'credential.helper',
            'GIT_CONFIG_VALUE_0': 'store', 'PATH': '/usr/bin',
        }
        with tempfile.TemporaryDirectory() as directory:
            home = self._home(directory)
            with (
                patch.object(Util, 'cedar_home', home),
                patch('org.metadatacenter.train_support.preflight.invocation_environment',
                      return_value=invocation),
                patch('org.metadatacenter.train_support.preflight.subprocess.run',
                      return_value=self._result()) as run,
            ):
                BuildTrainWorker._anonymous_source_readability_preflight()

        environment = run.call_args_list[0].kwargs['env']
        for name in (
            'GH_TOKEN', 'GITHUB_TOKEN', 'GIT_ASKPASS', 'SSH_ASKPASS',
            'GIT_CONFIG_COUNT', 'GIT_CONFIG_KEY_0', 'GIT_CONFIG_VALUE_0',
        ):
            self.assertNotIn(name, environment)
        self.assertEqual('0', environment['GIT_TERMINAL_PROMPT'])
        self.assertEqual(os.devnull, environment['GIT_CONFIG_GLOBAL'])
        self.assertEqual(os.devnull, environment['GIT_CONFIG_SYSTEM'])
        self.assertEqual('/usr/bin', environment['PATH'])
        self.assertIn('credential.helper=', run.call_args_list[0].args[0])

    def test_a_private_source_refuses_and_names_it(self):
        def answer(command, **_kwargs):
            if command[-2].endswith('cedar-b.git'):
                return self._result(returncode=128, stdout='')
            return self._result()

        with tempfile.TemporaryDirectory() as directory:
            home = self._home(directory)
            with (
                patch.object(Util, 'cedar_home', home),
                patch('org.metadatacenter.train_support.preflight.subprocess.run',
                      side_effect=answer),
            ):
                with self.assertRaises(ValueError) as refused:
                    BuildTrainWorker._anonymous_source_readability_preflight()

        message = str(refused.exception)
        self.assertIn('reads every source anonymously', message)
        self.assertIn('cedar-b is not readable without credentials', message)
        self.assertNotIn('cedar-a', message)

    def test_a_source_without_the_branch_refuses(self):
        def answer(command, **_kwargs):
            if command[-2].endswith('cedar-a.git'):
                return self._result(stdout='')
            return self._result()

        with tempfile.TemporaryDirectory() as directory:
            home = self._home(directory)
            with (
                patch.object(Util, 'cedar_home', home),
                patch('org.metadatacenter.train_support.preflight.subprocess.run',
                      side_effect=answer),
            ):
                with self.assertRaises(ValueError) as refused:
                    BuildTrainWorker._anonymous_source_readability_preflight()

        self.assertIn('cedar-a has no develop branch', str(refused.exception))

    def test_every_unreadable_source_is_reported_together(self):
        with tempfile.TemporaryDirectory() as directory:
            home = self._home(directory)
            with (
                patch.object(Util, 'cedar_home', home),
                patch('org.metadatacenter.train_support.preflight.subprocess.run',
                      return_value=self._result(returncode=128, stdout='')),
            ):
                with self.assertRaises(ValueError) as refused:
                    BuildTrainWorker._anonymous_source_readability_preflight()

        message = str(refused.exception)
        self.assertIn('cedar-a is not readable', message)
        self.assertIn('cedar-b is not readable', message)

    def test_a_resumed_train_asks_of_its_recorded_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            home = self._home(directory)
            with (
                patch.object(Util, 'cedar_home', home),
                patch('org.metadatacenter.train_support.preflight.subprocess.run',
                      return_value=self._result()) as run,
            ):
                BuildTrainWorker._anonymous_source_readability_preflight(
                    {'version': 'x', 'repositories': {'cedar-z': 'z' * 40}})

        self.assertEqual(1, run.call_count)
        self.assertEqual(
            'https://github.com/metadatacenter/cedar-z.git',
            run.call_args_list[0].args[0][-2])


class MainAheadSurveyTest(unittest.TestCase):
    """A release replaces what main carries alone, so it is worth asking between releases."""

    @staticmethod
    def _home(directory, repositories):
        ops = Path(directory) / 'cedar-development' / 'ops'
        ops.mkdir(parents=True, exist_ok=True)
        (ops / 'build/build-train.json').parent.mkdir(parents=True, exist_ok=True)
        (ops / 'build/build-train.json').write_text(json.dumps({
            'organization': 'metadatacenter',
            'sourceBranch': 'develop',
            'repositories': repositories,
        }), encoding='utf-8')
        for repository in repositories:
            (Path(directory) / repository / '.git').mkdir(parents=True, exist_ok=True)
        return directory

    @staticmethod
    def _git_for(changed):
        """A fake git whose diffs answer from `changed[repository][branch]`."""

        def git(root, *arguments):
            repository = Path(root).name
            if arguments[0] == 'fetch':
                return 0, '', ''
            if arguments[0] == 'merge-base':
                return 0, 'b' * 40, ''
            if arguments[0] == 'diff':
                branch = arguments[-1].rsplit('/', 1)[-1]
                return 0, '\n'.join(changed[repository][branch]), ''
            raise AssertionError(arguments)

        return git

    def _survey(self, changed):
        with tempfile.TemporaryDirectory() as directory:
            self._home(directory, sorted(changed))
            with (
                patch.object(Util, 'cedar_home', directory),
                patch("org.metadatacenter.train_support.git._git", side_effect=self._git_for(changed)),
            ):
                return {verdict.repository: verdict for verdict in
                        BuildTrainWorker.main_ahead_survey()}

    def test_a_file_changed_on_main_alone_is_reported(self):
        verdicts = self._survey({
            'cedar-a': {'main': ['app/fix.html', 'app/fix_test.js'], 'develop': ['app/other.js']},
        })

        verdict = verdicts['cedar-a']
        self.assertTrue(verdict.unmerged)
        self.assertEqual(('app/fix.html', 'app/fix_test.js'), verdict.paths)

    def test_a_file_both_branches_changed_is_not_main_only(self):
        verdicts = self._survey({
            'cedar-a': {'main': ['app/fix.html'], 'develop': ['app/fix.html']},
        })

        self.assertEqual('merged', verdicts['cedar-a'].state)

    def test_release_version_stamps_are_not_divergence(self):
        """Every release leaves these differing in every repository, and they mean nothing here."""
        verdicts = self._survey({
            'cedar-a': {'main': ['pom.xml', 'package.json', 'package-lock.json'],
                        'develop': []},
        })

        self.assertEqual('merged', verdicts['cedar-a'].state)

    def test_a_repository_absent_from_this_machine_is_not_an_answer(self):
        with tempfile.TemporaryDirectory() as directory:
            self._home(directory, ['cedar-a'])
            (Path(directory) / 'cedar-a' / '.git').rmdir()
            with patch.object(Util, 'cedar_home', directory):
                verdicts = BuildTrainWorker.main_ahead_survey()

        self.assertEqual('missing', verdicts[0].state)
        self.assertFalse(verdicts[0].unmerged)

    def test_repositories_are_surveyed_together_and_reported_in_order(self):
        names = [f'cedar-{letter}' for letter in 'abcd']
        together = threading.Barrier(4, timeout=10)
        answer = self._git_for({name: {'main': [f'{name}.html'], 'develop': []} for name in names})

        def git(root, *arguments):
            if arguments[0] == 'fetch':
                together.wait()
            return answer(root, *arguments)

        with tempfile.TemporaryDirectory() as directory:
            self._home(directory, names)
            with patch.object(Util, 'cedar_home', directory), \
                    patch("org.metadatacenter.train_support.git._git", side_effect=git):
                verdicts = BuildTrainWorker.main_ahead_survey(names)

        self.assertEqual([(name, (f'{name}.html',)) for name in names],
                         [(verdict.repository, verdict.paths) for verdict in verdicts])

    def test_the_report_fails_when_any_repository_is_ahead(self):
        ahead = BuildTrainWorker.BranchDivergence('cedar-a', ('app/fix.html',), 'app/fix.html',
                                                  'ahead')
        merged = BuildTrainWorker.BranchDivergence('cedar-b', (), 'develop carries everything '
                                                   'main does', 'merged')
        with patch("org.metadatacenter.train_support.survey.main_ahead_survey", return_value=[ahead, merged]):
            self.assertEqual(1, BuildTrainWorker.report_main_ahead())
        with patch("org.metadatacenter.train_support.survey.main_ahead_survey", return_value=[merged]):
            self.assertEqual(0, BuildTrainWorker.report_main_ahead())

