from contextlib import contextmanager
import io
import os
import errno
import pty
import resource
import select
import signal
import threading
import time
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from org.metadatacenter.util.InvocationContext import process_cancellation
from org.metadatacenter.util.ProcessRunner import _TerminalHandoff, run_process, run_shell
from org.metadatacenter.worker.Worker import Worker


class ProcessRunnerTest(unittest.TestCase):
    def test_literal_arguments_and_output_decoding(self):
        literal = '$(echo injected); `uname`'
        result = run_process([sys.executable, '-c',
                              'import os,sys; print(sys.argv[1], flush=True); '
                              'os.write(1,b"  indented \\xff\\n"); sys.exit(7)', literal])
        self.assertEqual([literal, '  indented \ufffd'], list(result))
        self.assertEqual(7, result.returncode)

    def test_each_script_runs_and_first_failure_stops_the_list(self):
        result = Worker.execute_generic_shell_commands(
            ['printf first', 'printf second', 'printf failure >&2; exit 9', 'printf forbidden'],
            'test', show_command=False, show_title=False, echo_streams=False)
        self.assertEqual(['first', 'second', 'failure'], list(result))
        self.assertEqual(9, result.returncode)
        self.assertEqual('first\nsecond', Worker.command_list_as_string(['first', 'second']))

    def test_successful_scripts_cwd_and_environment(self):
        with tempfile.TemporaryDirectory() as root:
            result = run_shell('printf "%s\\n" "$AUDIT_VALUE"; pwd', shell='/bin/bash',
                               cwd=root, env={**os.environ, 'AUDIT_VALUE': 'literal value'})
            self.assertEqual('literal value', result[0])
            self.assertEqual(Path(root).resolve(), Path(result[1]).resolve())
            self.assertEqual(0, result.returncode)
        result = Worker.execute_generic_shell_commands(
            ['printf first', 'printf second'], 'test',
            show_command=False, show_title=False, echo_streams=False)
        self.assertEqual(['first', 'second'], list(result))
        self.assertEqual(0, result.returncode)

    def test_interrupted_stream_kills_children_closes_pipe_and_reaps_parent(self):
        child_code = 'import os,time; print(os.getpid(), flush=True); time.sleep(60)'
        parent_code = ('import subprocess,sys; '
                       'subprocess.run([sys.executable,"-c",sys.argv[1]])')
        for error in (RuntimeError('renderer failed'), KeyboardInterrupt()):
            processes, child_pids = [], []
            real_popen = subprocess.Popen
            def record(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                processes.append(process)
                return process
            def interrupt(line):
                child_pids.append(int(line))
                raise error
            with patch('org.metadatacenter.util.ProcessRunner.subprocess.Popen', side_effect=record):
                with self.assertRaises(type(error)):
                    run_process([sys.executable, '-c', parent_code, child_code], on_line=interrupt)
            self.assertIsNotNone(processes[0].returncode)
            self.assertTrue(processes[0].stdout.closed)
            status = subprocess.run(['ps', '-o', 'stat=', '-p', str(child_pids[0])],
                                    text=True, capture_output=True).stdout.strip()
            # An orphan zombie may await init's reap, but no child may keep running.
            self.assertTrue(not status or status.startswith('Z'), status)

    def test_permission_error_after_reap_preserves_original_interruption(self):
        process = Mock(pid=12345, returncode=-15, stdout=io.BytesIO(b'output\n'))
        error = RuntimeError('original renderer failure')
        def interrupt(_line):
            raise error
        with patch('org.metadatacenter.util.ProcessRunner._spawn', return_value=process), \
             patch('org.metadatacenter.util.ProcessRunner.os.killpg', side_effect=[None, PermissionError()]), \
             patch('org.metadatacenter.util.ProcessRunner.os.isatty', return_value=False), \
             patch('org.metadatacenter.util.ProcessRunner.sys.stderr', new_callable=io.StringIO) as warning:
            with self.assertRaisesRegex(RuntimeError, 'original renderer failure'):
                run_process(['fixture'], on_line=interrupt)
            self.assertIn('Cleanup warning', warning.getvalue())
        self.assertTrue(process.stdout.closed)
        self.assertEqual(2, process.wait.call_count)

    def test_a_group_that_refuses_sigterm_is_still_killed_and_reaped(self):
        """macOS refuses to signal a group whose leader is a zombie."""
        process = Mock(pid=12345, returncode=-9, stdout=io.BytesIO(b'output\n'))
        def interrupt(_line):
            raise RuntimeError('original renderer failure')
        with patch('org.metadatacenter.util.ProcessRunner._spawn', return_value=process), \
             patch('org.metadatacenter.util.ProcessRunner.os.killpg', side_effect=[PermissionError(), None]) as kill, \
             patch('org.metadatacenter.util.ProcessRunner.os.isatty', return_value=False), \
             self.assertRaisesRegex(RuntimeError, 'original renderer failure'):
            run_process(['fixture'], on_line=interrupt)
        self.assertEqual([signal.SIGTERM, signal.SIGKILL], [call.args[1] for call in kill.call_args_list])
        self.assertTrue(process.stdout.closed)

    def test_output_is_read_through_a_descriptor_select_would_refuse(self):
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if hard != resource.RLIM_INFINITY and hard < 1200:
            self.skipTest('the host allows too few open files')
        resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, 1200), hard))
        held = []
        cancellation = process_cancellation.set(threading.Event())
        try:
            while not held or held[-1] < 1024:
                held.append(os.open(os.devnull, os.O_RDONLY))
            self.assertEqual(['one', 'two'], run_process([sys.executable, '-c', 'print("one\\ntwo")']))
        finally:
            process_cancellation.reset(cancellation)
            for descriptor in held:
                os.close(descriptor)
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

    def test_a_terminal_that_closed_during_the_command_keeps_the_commands_outcome(self):
        handoff = _TerminalHandoff.__new__(_TerminalHandoff)
        handoff.lent, handoff.shell_group = True, 1
        with patch('org.metadatacenter.util.ProcessRunner._set_foreground', side_effect=OSError(errno.EIO, 'gone')):
            handoff.restore()
        self.assertFalse(handoff.lent)

    def test_terminal_that_is_not_the_controlling_terminal_runs_without_handoff(self):
        # Under `su -c` standard input is still a pty, but the process has no controlling
        # terminal, so tcgetpgrp fails with ENOTTY. The command must run as if no terminal existed.
        tcgetpgrp = Mock(side_effect=OSError(errno.ENOTTY, os.strerror(errno.ENOTTY)))
        tcsetpgrp = Mock()
        with patch('org.metadatacenter.util.ProcessRunner.os.isatty', return_value=True), \
             patch('org.metadatacenter.util.ProcessRunner.os.tcgetpgrp', tcgetpgrp), \
             patch('org.metadatacenter.util.ProcessRunner.os.tcsetpgrp', tcsetpgrp):
            result = run_process([sys.executable, '-c', 'print("ran")'])
        self.assertEqual(['ran'], result)
        self.assertEqual(0, result.returncode)
        tcgetpgrp.assert_called_once_with(0)
        tcsetpgrp.assert_not_called()

    def test_ambiguous_inputs_are_rejected(self):
        with self.assertRaises(ValueError):
            run_process('echo ambiguous')
        with self.assertRaises(ValueError):
            run_shell(['echo', 'ambiguous'], shell='/bin/bash')


@contextmanager
def _terminal_job(*command):
    """Give the driver its own controlling terminal without calling forkpty in pytest.

    The test runner may have background threads. Acquire the terminal inside
    a fresh interpreter after starting a new session.
    """
    acquire = (
        "import fcntl,os,sys,termios; "
        "fcntl.ioctl(0,termios.TIOCSCTTY,0); "
        "os.execv(sys.executable,[sys.executable,'-c',*sys.argv[1:]])"
    )
    master, slave = pty.openpty()
    process = None
    try:
        try:
            process = subprocess.Popen(
                [sys.executable, '-c', acquire, *command], start_new_session=True,
                stdin=slave, stdout=slave, stderr=slave)
        finally:
            os.close(slave)
        yield master
    finally:
        os.close(master)
        if process is not None:
            process.kill()
            process.wait()


class ProcessTerminalTest(unittest.TestCase):
    force_python310 = False

    def test_child_can_read_controlling_terminal_and_cli_gets_it_back(self):
        child = "import sys; print('READY', flush=True); print(input(), flush=True)"
        driver = (
            "import os,sys; from org.metadatacenter.util.ProcessRunner import run_process; "
            "run_process([sys.executable,'-c',sys.argv[1]], on_line=lambda s: print(s,flush=True)); "
            "print('RESTORED='+str(os.tcgetpgrp(0)==os.getpgrp()),flush=True)"
        )
        if self.force_python310:
            driver = 'import sys; sys.version_info=(3,10); ' + driver
        output = b''
        sent = False
        with _terminal_job(driver, child) as master:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                readable, _, _ = select.select([master], [], [], 0.2)
                if not readable:
                    continue
                try:
                    chunk = os.read(master, 4096)
                except OSError as error:
                    if error.errno == errno.EIO:
                        break
                    raise
                if not chunk:
                    break
                output += chunk
                if b'READY' in output and not sent:
                    os.write(master, b'terminal-input\n')
                    sent = True
                if b'RESTORED=True' in output:
                    break
            self.assertIn(b'RESTORED=True', output)
            self.assertIn(b'terminal-input', output)

    def test_ctrl_z_stops_the_cli_and_resume_continues_the_child(self):
        # Ctrl-Z reaches only the child's group, which holds the terminal. The CLI must stop too,
        # with the terminal back in its own group, or its shell never returns a prompt.
        child = "import sys; print('READY', flush=True); print('GOT='+input(), flush=True)"
        driver = (
            "import os,sys; from org.metadatacenter.util.ProcessRunner import run_process; "
            "run_process([sys.executable,'-c',sys.argv[1]], on_line=lambda s: print(s,flush=True)); "
            "print('RESTORED='+str(os.tcgetpgrp(0)==os.getpgrp()),flush=True)"
        )
        if self.force_python310:
            driver = 'import sys; sys.version_info=(3,10); ' + driver
        # A job-control shell in miniature. The kernel discards SIGTSTP for an orphaned process
        # group, so the CLI needs a parent in its own session, as it has under a real shell. The
        # shell runs it as a job, reports its stop and who held the terminal, then resumes it with
        # `fg` semantics.
        shell = (
            "import os,sys,signal\n"
            "signal.signal(signal.SIGTTOU, signal.SIG_IGN)\n"
            "pid = os.fork()\n"
            "if pid == 0:\n"
            "    os.setpgid(0, 0)\n"
            "    os.execv(sys.executable, [sys.executable, '-c'] + sys.argv[1:])\n"
            "os.setpgid(pid, pid)\n"
            "os.tcsetpgrp(0, pid)\n"
            "_, status = os.waitpid(pid, os.WUNTRACED)\n"
            "if not os.WIFSTOPPED(status):\n"
            "    print('NOT-STOPPED', flush=True); sys.exit(1)\n"
            "owner = os.tcgetpgrp(0)\n"
            "os.tcsetpgrp(0, os.getpgrp())\n"
            "print('STOPPED owner-is-cli=' + str(owner == pid), flush=True)\n"
            "os.tcsetpgrp(0, pid)\n"
            "os.kill(pid, signal.SIGCONT)\n"
            "os.waitpid(pid, 0)\n"
        )
        output = b''
        state = 'start'
        with _terminal_job(shell, driver, child) as master:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and b'RESTORED=' not in output:
                readable, _, _ = select.select([master], [], [], 0.1)
                if not readable:
                    continue
                try:
                    chunk = os.read(master, 4096)
                except OSError as error:
                    if error.errno == errno.EIO:
                        break
                    raise
                if not chunk:
                    break
                output += chunk
                if state == 'start' and b'READY' in output:
                    os.write(master, b'\x1a')
                    state = 'suspended'
                if state == 'suspended' and b'STOPPED' in output:
                    os.write(master, b'after-resume\n')
                    state = 'resumed'
            self.assertIn(b'STOPPED owner-is-cli=True', output)
            self.assertIn(b'GOT=after-resume', output)
            self.assertIn(b'RESTORED=True', output)

    def test_pty_on_stdin_in_a_session_without_controlling_terminal(self):
        # The shape of `sudo su - cedar -c '<script>'` from `ssh -t`: a new session that never
        # acquires the pty it inherits as standard input.
        driver = (
            "import os,sys; from org.metadatacenter.util.ProcessRunner import run_process; "
            "result = run_process([sys.executable,'-c','print(\"ran\")'], on_line=print); "
            "print('STATUS='+str(result.returncode), flush=True)"
        )
        if self.force_python310:
            driver = 'import sys; sys.version_info=(3,10); ' + driver
        master, slave = pty.openpty()
        try:
            completed = subprocess.run(
                [sys.executable, '-c', driver], stdin=slave, capture_output=True, text=True,
                start_new_session=True, timeout=30)
        finally:
            os.close(slave)
            os.close(master)
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual(['ran', 'STATUS=0'], completed.stdout.splitlines())


class Python310ProcessRunnerTest(ProcessRunnerTest):
    """Run every process lifecycle assertion through the 3.10 path on newer CI too."""

    def setUp(self):
        patcher = patch('org.metadatacenter.util.ProcessRunner.sys.version_info', (3, 10))
        patcher.start()
        self.addCleanup(patcher.stop)


class Python310ProcessTerminalTest(ProcessTerminalTest):
    force_python310 = True
