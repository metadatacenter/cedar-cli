import contextlib
import datetime as dt
import io
import json
import signal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from org.metadatacenter import frontend_performance_schedule as schedule


class PerformanceScheduleTest(unittest.TestCase):
    def test_madrid_window_tracks_dst_and_never_runs_after_wake_outside_window(self):
        self.assertTrue(schedule.due(dt.datetime(2026, 11, 9, 2, 30, tzinfo=dt.timezone.utc)))
        self.assertTrue(schedule.due(dt.datetime(2026, 7, 9, 1, 30, tzinfo=dt.timezone.utc)))
        self.assertFalse(schedule.due(dt.datetime(2026, 11, 9, 5, 30, tzinfo=dt.timezone.utc)))

    def test_busy_user_and_background_work_are_independent_reasons_to_skip(self):
        self.assertIsNone(schedule.busy_reason({'idleSeconds':600, 'otherCpuPercent':60}))
        self.assertIsNotNone(schedule.busy_reason({'idleSeconds':599, 'otherCpuPercent':0}))
        self.assertIsNotNone(schedule.busy_reason({'idleSeconds':3600, 'otherCpuPercent':61}))

    def test_cpu_exclusion_follows_browser_descendants_not_all_chrome_processes(self):
        rows=[(1, 0, 1), (10, 1, 1), (11, 10, 50), (12, 11, 100), (20, 1, 200)]
        self.assertEqual(schedule.descendants(rows, 10), {10, 11, 12})

    def test_busy_or_unknown_activity_interrupts_only_the_suite_once_and_waits_for_cleanup(self):
        for activity in (lambda **_: {'idleSeconds':0, 'otherCpuPercent':0}, Mock(side_effect=ValueError('unavailable'))):
            child=Mock(pid=123)
            child.poll.side_effect=[None, None, None, None, 0]
            state={}
            self.assertTrue(schedule.supervise(child, state, activity=activity, sleep=lambda _seconds: None))
            child.send_signal.assert_called_once_with(signal.SIGINT)
            child.kill.assert_not_called()
            self.assertIn('reason', state)

    def test_previous_unverified_run_or_cleanup_failure_prevents_another_run(self):
        for previous in ({'status':'running'}, {'status':'failed', 'cleanupErrors':['fixture still exists']}):
            with tempfile.TemporaryDirectory() as directory:
                home=Path(directory); root=home/'.cedar/reports/frontend-performance/scheduled'; root.mkdir(parents=True)
                (root/'last-run.json').write_text(json.dumps(previous))
                with patch.object(schedule.Util, 'cedar_home', directory), patch.object(schedule, 'invocation_environment', return_value={}), \
                        patch.object(schedule, 'due', return_value=True), \
                        patch.object(schedule, 'idle_sample', return_value={'idleSeconds':1000, 'otherCpuPercent':0}), \
                        patch.object(schedule.subprocess, 'Popen') as launch, contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(schedule.run_scheduled(), 0)
                launch.assert_not_called()
                self.assertEqual(json.loads((root/'last-run.json').read_text()), previous)

    def test_account_is_private_and_credentials_are_only_child_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            home=Path(directory); secret=home/'.cedar/secrets/frontend-perf-monitor.json'; secret.parent.mkdir(parents=True)
            secret.write_text(json.dumps({'username':'fixture', 'password':'not-a-real-secret'})); secret.chmod(0o600)
            result=schedule.monitor_environment(home, {'PATH':'node'})
            self.assertEqual(result['CEDAR_PERF_MONITOR_LOGIN'], 'fixture')
            secret.chmod(0o644)
            with self.assertRaisesRegex(ValueError, 'private'):
                schedule.monitor_environment(home, {})

    def test_retention_only_prunes_owned_completed_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); now=dt.datetime(2026, 11, 8, tzinfo=dt.timezone.utc)
            old=root/'nightly-20260901T023000Z'; old.mkdir()
            (old/'scheduled.json').write_text(json.dumps({'owner':schedule.LABEL,'status':'complete','startedAt':'2026-09-01T02:30:00+00:00'}))
            unowned=root/'nightly-20260902T023000Z'; unowned.mkdir()
            recent=root/'nightly-20261030T023000Z'; (recent/'lab').mkdir(parents=True)
            (recent/'report.json').write_text('{}')
            (recent/'scheduled.json').write_text(json.dumps({'owner':schedule.LABEL,'status':'complete','startedAt':'2026-10-30T02:30:00+00:00'}))
            schedule.prune_reports(root, now)
            self.assertFalse(old.exists()); self.assertTrue(unowned.exists())
            self.assertFalse((recent/'lab').exists()); self.assertTrue((recent/'report.json').exists())

    def test_launch_agent_has_no_credentials_and_does_not_wake_the_machine(self):
        with patch.object(schedule.shutil, 'which', return_value='/node24/bin/node'):
            agent=schedule.launch_agent(Path('/cedar'), {'PATH':'unused', 'PASSWORD':'private'})
        self.assertEqual(agent['StartCalendarInterval'], {'Minute':30})
        self.assertEqual(set(agent['EnvironmentVariables']), {'CEDAR_HOME','PATH'})
        self.assertNotIn('RunAtLoad', agent)

    def test_completed_sweep_records_cleanup_and_cannot_run_twice_in_one_window(self):
        with tempfile.TemporaryDirectory() as directory:
            home=Path(directory)
            def launch(command, **kwargs):
                output=Path(next(value.split('=',1)[1] for value in command if value.startswith('--output=')))
                self.assertEqual(list(output.iterdir()), [])
                (output/'report.json').write_text(json.dumps({'complete':True,'finishedAt':'done','cleanupErrors':[]}))
                return Mock(pid=123, returncode=0, poll=Mock(return_value=0))
            with patch.object(schedule.Util, 'cedar_home', directory), patch.object(schedule, 'invocation_environment', return_value={}), \
                    patch.object(schedule, 'due', return_value=True), \
                    patch.object(schedule, 'idle_sample', return_value={'idleSeconds':1000,'otherCpuPercent':0}), \
                    patch.object(schedule, 'ToolchainResolver', return_value=Mock(resolve=Mock(return_value=[]))), \
                    patch.object(schedule, 'require_build_node'), patch.object(schedule, 'monitor_environment', return_value={}), \
                    patch.object(schedule.shutil, 'disk_usage', return_value=Mock(free=20*1024**3)), \
                    patch.object(schedule.subprocess, 'run', return_value=Mock(stdout='',returncode=0)), \
                    patch.object(schedule.subprocess, 'Popen', side_effect=launch) as process, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(schedule.run_scheduled(),0)
                self.assertEqual(schedule.run_scheduled(),0)
            process.assert_called_once()
            state=json.loads((home/'.cedar/reports/frontend-performance/scheduled/last-run.json').read_text())
            self.assertEqual(state['status'],'complete')
            self.assertEqual(state['cleanupErrors'],[])

    def test_hung_measurement_hits_deadline_and_still_gets_graceful_cleanup(self):
        child=Mock(pid=123); child.poll.side_effect=[None,None,0]
        state={}; ticks=iter([0,2701])
        self.assertTrue(schedule.supervise(child,state,activity=Mock(),sleep=lambda _s:None,clock=lambda:next(ticks)))
        child.send_signal.assert_called_once_with(signal.SIGINT)
        self.assertIn('deadline',state['reason'])

    def test_a_suite_that_ignores_its_interrupt_is_terminated_and_then_killed(self):
        child = Mock(pid=123)
        child.poll.return_value = None
        now = iter(range(0, 24 * 60 * 60, 15))
        signals = []
        child.send_signal.side_effect = lambda number: signals.append((number, clock.current))
        child.terminate.side_effect = lambda: signals.append((signal.SIGTERM, clock.current))

        def clock():
            clock.current = next(now)
            return clock.current

        def kill(group, number):
            signals.append((number, clock.current))
            child.poll.return_value = -9
        with patch.object(schedule.os, 'killpg', side_effect=kill) as killpg:
            self.assertTrue(schedule.supervise(child, {}, activity=Mock(side_effect=ValueError('unreadable')),
                                               sleep=lambda _s: None, clock=clock))
        killpg.assert_called_once_with(123, signal.SIGKILL)
        self.assertEqual([signal.SIGINT, signal.SIGTERM, signal.SIGKILL], [number for number, _at in signals])
        interrupted, terminated, killed = (at for _number, at in signals)
        self.assertGreaterEqual(terminated - interrupted, schedule.CLEANUP_SECONDS)
        self.assertGreaterEqual(killed - terminated, schedule.TERMINATION_SECONDS)

    def sweep(self, home, launch, *, preflight=None):
        """One scheduled run on an idle machine, whose suite is `launch`."""
        with patch.object(schedule.Util, 'cedar_home', str(home)), patch.object(schedule, 'invocation_environment', return_value={}), \
                patch.object(schedule, 'due', return_value=True), \
                patch.object(schedule, 'idle_sample', return_value={'idleSeconds': 1000, 'otherCpuPercent': 0}), \
                patch.object(schedule, 'ToolchainResolver', return_value=Mock(resolve=Mock(return_value=[]))), \
                patch.object(schedule, 'require_build_node'), patch.object(schedule, 'monitor_environment', return_value={}), \
                patch.object(schedule.shutil, 'disk_usage', return_value=Mock(free=20 * 1024**3)), \
                patch.object(schedule.subprocess, 'run', side_effect=preflight,
                             return_value=Mock(stdout='', returncode=0)), \
                patch.object(schedule.subprocess, 'Popen', side_effect=launch) as process, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            code = schedule.run_scheduled()
        root = home / '.cedar/reports/frontend-performance/scheduled'
        last = json.loads((root / 'last-run.json').read_text())
        return code, last, process, output.getvalue()

    @staticmethod
    def suite(files, code=1):
        def launch(command, **_options):
            output = Path(next(value.split('=', 1)[1] for value in command if value.startswith('--output=')))
            for name, content in files.items():
                (output / name).write_text(json.dumps(content))
            return Mock(pid=123, returncode=code, poll=Mock(return_value=code))
        return launch

    def test_a_suite_that_failed_before_it_made_anything_does_not_stop_the_next_night(self):
        with tempfile.TemporaryDirectory() as directory:
            code, last, _process, _output = self.sweep(Path(directory), self.suite({}))
            self.assertEqual((1, 'failed', []), (code, last['status'], last['cleanupErrors']))
            self.assertIn('no readable report', last['reason'])
            self.assertEqual(last, json.loads((Path(last['report']) / 'scheduled.json').read_text()))

    def test_a_suite_that_may_have_left_fixtures_stops_the_next_night(self):
        for report in ({}, {'report.json': {'samples': [], 'complete': False}}):
            with self.subTest(report=report), tempfile.TemporaryDirectory() as directory:
                _code, last, _process, _output = self.sweep(
                    Path(directory), self.suite({'fixtures.json': {'created': [{'id': 'folder'}]}, **report}))
                self.assertEqual('failed', last['status'])
                self.assertIn('fixtures.json', last['cleanupErrors'][0])
                last_run = Path(last['report']).parent / 'last-run.json'
                last_run.write_text(json.dumps({**last, 'scheduledDate': '2020-01-01'}))
                _code, _last, process, output = self.sweep(Path(directory), self.suite({}))
                process.assert_not_called()
                self.assertIn('no verified completion', output)

    def test_a_sweep_that_never_launched_its_suite_leaves_nothing_to_investigate(self):
        import subprocess

        def preflight(command, **_options):
            if command[0] == 'bash':
                raise subprocess.TimeoutExpired(command, 120)
            return Mock(stdout='', returncode=0)
        for launch, options in ((AssertionError('launched'), {'preflight': preflight}),
                                (FileNotFoundError('node'), {})):
            with self.subTest(launch=launch), tempfile.TemporaryDirectory() as directory:
                code, last, _process, _output = self.sweep(Path(directory), launch, **options)
                self.assertEqual((1, 'failed'), (code, last['status']))
                self.assertTrue((Path(last['report']) / 'scheduled.json').is_file())

    def test_the_sweep_follows_a_node_pin_that_moved_after_the_agent_was_installed(self):
        with patch.object(schedule, 'due', return_value=True), \
                patch.object(schedule, 'idle_sample', return_value={'idleSeconds': 1000, 'otherCpuPercent': 0}), \
                patch.object(schedule, 'invocation_environment', return_value={'PATH': '/old-node/bin'}), \
                patch.object(schedule.subprocess, 'run', return_value=Mock(stdout='', returncode=0)), \
                patch.object(schedule, 'require_build_node', side_effect=ValueError('stop here')) as required, \
                tempfile.TemporaryDirectory() as directory, patch.object(schedule.Util, 'cedar_home', directory), \
                patch.object(schedule, 'ToolchainResolver') as resolver, contextlib.redirect_stdout(io.StringIO()):
            def resolve():
                resolver.call_args.args[0]['PATH'] = '/pinned-node/bin'
                return ['Node 24 from /pinned-node/bin']
            resolver.return_value.resolve.side_effect = resolve
            self.assertEqual(1, schedule.run_scheduled())
        self.assertEqual('/pinned-node/bin', required.call_args.args[1]['PATH'])

    def test_idle_time_is_refused_where_it_cannot_be_read(self):
        with patch.object(schedule.sys, 'platform', 'linux'), \
                patch.object(schedule.subprocess, 'run') as run, self.assertRaisesRegex(ValueError, 'macOS'):
            schedule.idle_sample()
        run.assert_not_called()

    def test_removal_clears_a_dangling_link_and_keeps_an_agent_launchd_would_not_unload(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'Library/LaunchAgents' / (schedule.LABEL + '.plist')
            target.parent.mkdir(parents=True)
            for loaded in (False, True):
                target.symlink_to(Path(directory) / 'gone.plist')
                answers = {'bootout': 5, 'print': 0 if loaded else 113}
                with patch.object(schedule.sys, 'platform', 'darwin'), \
                        patch.object(schedule.Path, 'home', return_value=Path(directory)), \
                        patch.object(schedule.Util, 'cedar_home', directory), \
                        patch.object(schedule.subprocess, 'run', side_effect=lambda command, **_options:
                                     Mock(returncode=answers[command[1]])):
                    if loaded:
                        with self.assertRaisesRegex(ValueError, 'did not unload'):
                            schedule.configure_schedule('remove')
                    else:
                        self.assertEqual(0, schedule.configure_schedule('remove'))
                self.assertEqual(loaded, target.is_symlink())

    def test_non_macos_install_refuses_before_writing_configuration(self):
        with patch.object(schedule.sys, 'platform', 'linux'), patch.object(schedule.Path, 'home') as home:
            with self.assertRaisesRegex(ValueError, 'macOS'):
                schedule.configure_schedule('install')
            home.assert_not_called()
