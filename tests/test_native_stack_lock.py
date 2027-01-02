"""Exercise the real native mutation boundary against another process's stack lock."""
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest

from org.metadatacenter.util.local_stack_lock import LOCK, LocalStackBusy, local_stack


ROOT = Path(__file__).resolve().parents[1]
CALLER = r'''
import sys
from contextlib import ExitStack, nullcontext
from unittest.mock import patch
from org.metadatacenter.util.Util import Util
from org.metadatacenter.util.local_stack_lock import local_stack
from org.metadatacenter.worker.NativeWorker import NativeWorker
from org.metadatacenter.worker.StartInfrastructureWorker import StartInfrastructureWorker
from org.metadatacenter.worker.StopInfrastructureWorker import StopInfrastructureWorker

home, action, mode = sys.argv[1:]
Util.cedar_home = home

def controller(*args, **kwargs):
    if mode == 'raise':
        raise RuntimeError('controller failed')
    print('entered', flush=True)
    if mode == 'hold':
        sys.stdin.readline()
    return type('Result', (), {'returncode': 0 if action.startswith('aggregate-') else 23})()

def report(message, **kwargs):
    print(message, flush=True)

with patch('org.metadatacenter.worker.NativeWorker.console.print', side_effect=report), \
     patch('org.metadatacenter.release_support.toolchain.ToolchainResolver.resolve', return_value=[]), \
     patch('org.metadatacenter.worker.Worker.Worker.execute_generic_shell_commands', side_effect=controller):
    with local_stack(home) if mode == 'nested' else nullcontext():
        try:
            if action.startswith('infra-'):
                _, operation, target = action.split('-')
                worker = StartInfrastructureWorker if operation == 'start' else StopInfrastructureWorker
                result = getattr(worker, target)()
            elif action.startswith('aggregate-'):
                from org.metadatacenter import start, stop
                _, operation, target = action.split('-')
                module = start if operation == 'start' else stop
                # Bypass the workers' own locks: only the aggregate boundary can
                # protect the handoff between infrastructure and application phases.
                with ExitStack() as patches:
                    for name in ('_start_infrastructure_once', 'NativeWorker.start',
                                 'StartMicroserviceWorker.all') if operation == 'start' else (
                                     'NativeWorker.stop', 'StopMicroserviceWorker.all',
                                     'StopInfrastructureWorker.all'):
                        patches.enter_context(patch(f'org.metadatacenter.{operation}.{name}',
                                                    side_effect=controller))
                    getattr(module, target + '_all')()
                result = type('Result', (), {'returncode': 0})()
            else:
                result = NativeWorker.execute(action, ('worker',) if mode == 'maintenance' else ('resource',))
            print(f'result={result.returncode}', flush=True)
            if mode == 'hold':
                sys.stdin.readline()
        except RuntimeError as error:
            print(str(error), flush=True)
            sys.stdin.readline()
'''


class NativeStackLockTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.home = self.directory.name

    def caller(self, action, mode='hold', lock_fd=None):
        env = {**os.environ, 'CEDAR_HOME': self.home}
        if lock_fd is not None:
            env['CEDAR_SEARCH_LOCK_FD'] = str(lock_fd)
        child = subprocess.Popen(
            [sys.executable, '-u', '-c', CALLER, self.home, action, mode], cwd=ROOT,
            env=env, pass_fds=() if lock_fd is None else (lock_fd,),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.close_child, child)
        return child

    @staticmethod
    def close_child(child):
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=10)

    def line(self, child):
        self.assertTrue(select.select([child.stdout], [], [], 15)[0], 'native caller stalled')
        line = child.stdout.readline().strip()
        self.assertTrue(line, 'native caller exited without reporting its boundary')
        return line

    def test_native_mutations_wait_and_hold_the_lock_until_the_controller_returns(self):
        for action in ('start', 'stop', 'restart', 'run-one', 'infra-start-all',
                       'infra-stop-all', 'infra-start-keycloak', 'infra-stop-keycloak'):
            with self.subTest(action=action):
                # The parent represents smoke/capture. The child runs the production worker;
                # only the external controller is replaced, so no real services are touched.
                with local_stack(self.home):
                    child = self.caller(action)
                    self.assertIn(f'Waiting for PID {os.getpid()}', self.line(child))
                self.assertEqual('entered', self.line(child))
                with self.assertRaises(LocalStackBusy):
                    with local_stack(self.home, wait=False):
                        self.fail('native controller released the stack too early')
                child.stdin.write('\n')
                child.stdin.flush()
                self.assertEqual('result=23', self.line(child))
                # The caller is still alive: process exit must not conceal a leaked lock.
                with local_stack(self.home, wait=False):
                    pass
                _, errors = child.communicate('\n', timeout=15)
                self.assertEqual(0, child.returncode, errors)

    def test_search_can_stop_and_restore_its_worker_without_unlocking_the_stack(self):
        with local_stack(self.home) as fd:
            for action in ('stop', 'start'):
                child = self.caller(action, 'maintenance', fd)
                output, errors = child.communicate(timeout=15)
                self.assertEqual(0, child.returncode, errors)
                self.assertEqual('entered\nresult=23\n', output)
            # Both child commands have exited, but unrelated callers must still wait.
            other = self.caller('start', 'read')
            self.assertIn(f'Waiting for PID {os.getpid()}', self.line(other))
        self.assertEqual('entered', self.line(other))
        other.communicate(timeout=15)

    def test_worker_rejects_an_unrelated_file_and_a_fresh_open_of_the_same_lock(self):
        with local_stack(self.home), tempfile.TemporaryFile() as wrong, (Path(self.home) / LOCK).open() as fresh:
            for file in (wrong, fresh):
                child = self.caller('stop', 'maintenance', file.fileno())
                self.assertIn('Inherited descriptor', self.line(child))
                child.communicate('\n', timeout=15)

    def test_read_only_actions_do_not_wait_for_smoke(self):
        with local_stack(self.home):
            for action in ('status-tsv', 'health', 'running-infra', 'watch'):
                with self.subTest(action=action):
                    child = self.caller(action, 'read')
                    output, errors = child.communicate(timeout=15)
                    self.assertEqual(0, child.returncode, errors)
                    self.assertEqual('entered\nresult=23\n', output)

    def test_aggregate_commands_hold_the_stack_across_infrastructure_and_application_phases(self):
        for action in ('aggregate-start-all', 'aggregate-start-backend', 'aggregate-start-infra',
                       'aggregate-stop-all', 'aggregate-stop-backend'):
            with self.subTest(action=action):
                with local_stack(self.home):
                    child = self.caller(action)
                    self.assertIn(f'Waiting for PID {os.getpid()}', self.line(child))
                for _ in range(1 if action.endswith('-infra') else 2):
                    self.assertEqual('entered', self.line(child))
                    with self.assertRaises(LocalStackBusy):
                        with local_stack(self.home, wait=False):
                            self.fail('aggregate operation released the stack between phases')
                    child.stdin.write('\n')
                    child.stdin.flush()
                self.assertEqual('result=0', self.line(child))
                with local_stack(self.home, wait=False):
                    pass
                _, errors = child.communicate('\n', timeout=15)
                self.assertEqual(0, child.returncode, errors)

    def test_reactor_can_restart_while_already_holding_the_stack(self):
        child = self.caller('restart', 'nested')
        output, errors = child.communicate(timeout=15)
        self.assertEqual(0, child.returncode, errors)
        self.assertEqual('entered\nresult=23\n', output)

    def test_controller_exception_releases_the_stack(self):
        child = self.caller('restart', 'raise')
        self.assertEqual('controller failed', self.line(child))
        with local_stack(self.home, wait=False):
            pass
        _, errors = child.communicate('\n', timeout=15)
        self.assertEqual(0, child.returncode, errors)
