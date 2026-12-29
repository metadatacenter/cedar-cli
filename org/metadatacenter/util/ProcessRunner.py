"""Stream an owned subprocess; keep shell interpretation explicit at the call site."""
from org.metadatacenter.util.InvocationContext import (
    process_environment, process_cancellation, cancellation_requested,
)
import os
import signal
import selectors
import threading
import subprocess
import sys


def _spawn(argv, *, cwd, env):
    options = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                   cwd=cwd, env=env, shell=False)
    if sys.version_info >= (3, 11):
        return subprocess.Popen(argv, process_group=0, **options)

    # Python 3.10 lacks Popen(process_group). Establish the group in a fresh
    # interpreter, then exec the requested command, preserving its PID and status.
    # Unlike preexec_fn, this is safe when the caller has other threads. Wait for
    # the group to exist before handing it the controlling terminal.
    reader, writer = os.pipe()
    bootstrap = '''import os, signal, sys
os.setpgid(0, 0)
fd = int(sys.argv[1])
os.write(fd, b"1")
os.close(fd)
# Match Popen's restore_signals default after this interpreter's startup.
for name in ('SIGPIPE', 'SIGXFZ', 'SIGXFSZ'):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), signal.SIG_DFL)
os.execvpe(sys.argv[2], sys.argv[2:], os.environ)
'''
    try:
        process = subprocess.Popen(
            [sys.executable, '-c', bootstrap, str(writer), *argv],
            pass_fds=(writer,), **options)
    except BaseException:
        os.close(reader)
        raise
    finally:
        os.close(writer)
    try:
        if os.read(reader, 1) != b'1':
            raise RuntimeError('Could not establish subprocess process group')
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            process.kill()
        process.wait()
        process.stdout.close()
        raise
    finally:
        os.close(reader)
    return process


class CommandOutput(list):
    """Streamed lines together with the process exit status, including signals."""

    def __init__(self, lines, returncode):
        super().__init__(lines)
        self.returncode = returncode


def _set_foreground(group):
    # The CLI is briefly a background group while returning the terminal to
    # itself. Suppress SIGTTOU only around that terminal ownership operation.
    previous = signal.signal(signal.SIGTTOU, signal.SIG_IGN)
    try:
        os.tcsetpgrp(0, group)
    finally:
        signal.signal(signal.SIGTTOU, previous)


def _foreground_group():
    """The process group holding the terminal, or None once the terminal is gone."""
    try:
        return os.tcgetpgrp(0)
    except OSError:
        return None


def _child_stopped(process):
    """Report a stop of the child since the last look.

    waitpid with WUNTRACED reports each stop once. It reaps the child if it has exited instead,
    so the exit status is handed to Popen, which then returns it rather than waiting again.
    os.waitid, which can look for stops alone, exists on macOS only from Python 3.13.
    """
    try:
        pid, status = os.waitpid(process.pid, os.WUNTRACED | os.WNOHANG)
    except ChildProcessError:
        return False
    if pid == 0:
        return False
    if os.WIFSTOPPED(status):
        return True
    process.returncode = os.waitstatus_to_exitcode(status)
    return False


class _TerminalHandoff:
    """The controlling terminal, lent to the child's process group for the life of the command.

    While the child's group holds the terminal, Ctrl-Z stops that group and not the CLI. Its
    parent shell then never learns of a stop, never returns its prompt, and every Ctrl-C after it
    only queues on the stopped processes. So a stop of the child becomes a stop of the CLI: the
    terminal returns to the CLI's group, the CLI stops itself, and the shell reports the job as
    stopped. When the shell resumes the CLI, the child's group is resumed with it, and gets the
    terminal back only if the CLI was resumed in the foreground (`fg` rather than `bg`).
    """

    def __init__(self, shell_group, child):
        self.shell_group = shell_group
        self.child = child
        self.child_group = child.pid
        self.lent = False

    def lend(self):
        _set_foreground(self.child_group)
        self.lent = True
        # A child that tried to read before the handoff may have received SIGTTIN.
        self._continue_child()

    def follow_stop(self):
        if not _child_stopped(self.child):
            return
        _set_foreground(self.shell_group)
        self.lent = False
        os.kill(os.getpid(), signal.SIGTSTP)
        # Execution continues here once the shell resumes the CLI.
        if _foreground_group() == self.shell_group:
            _set_foreground(self.child_group)
            self.lent = True
        self._continue_child()

    def restore(self):
        # Take the terminal back only from the child. After `bg` the shell owns it.
        if self.lent:
            self.lent = False
            try:
                _set_foreground(self.shell_group)
            except OSError:
                # A closed terminal has no foreground to return, and saying so here would replace
                # the command's own outcome.
                pass

    def _continue_child(self):
        try:
            os.killpg(self.child_group, signal.SIGCONT)
        except ProcessLookupError:
            pass


def _output_lines(process, tick=None):
    # Poll even a silent subprocess so Ctrl-C can cancel every scheduler worker,
    # and so a stop of a child holding the terminal is noticed.
    if process_cancellation.get() is None and tick is None:
        yield from iter(process.stdout.readline, b'')
        return
    pending = b''
    # select() refuses a descriptor above 1023, which a CLI holding many files can reach.
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            if cancellation_requested():
                raise InterruptedError('Build cancelled')
            if tick is not None:
                tick()
            if not selector.select(0.2):
                continue
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                if pending:
                    yield pending
                return
            pending += chunk
            while b'\n' in pending:
                line, pending = pending.split(b'\n', 1)
                yield line


def _terminal_owner_group():
    """Return the CLI's process group if it holds the foreground of its controlling terminal.

    Only then can the CLI lend the terminal to a child. Otherwise this returns None. Standard input can be a terminal that is
    not the controlling terminal of this process: util-linux `su -c` starts its command in a new
    session with no controlling terminal while fd 0 is still the caller's pty. tcgetpgrp then fails
    with ENOTTY, and the command runs as it would with no terminal at all.
    """
    if threading.current_thread() is not threading.main_thread() or not os.isatty(0):
        return None
    try:
        foreground = os.tcgetpgrp(0)
    except OSError:
        return None
    group = os.getpgrp()
    return group if foreground == group else None


def run_process(argv, *, cwd=None, env=None, on_line=None):
    """Execute literal arguments and reap the process even when streaming is interrupted.

    A private process group lets an aborted reader kill the shell and its children,
    rather than leaving a build running after its CLI has failed. Normal completion
    preserves the exact process status and does not reinterpret output as markup.
    """
    if isinstance(argv, (str, bytes)) or not argv:
        raise ValueError('Process arguments must be a nonempty sequence, not a shell string')
    shell_group = _terminal_owner_group()
    process = _spawn(list(argv), cwd=cwd, env=process_environment(env))
    lines = []
    handoff = None
    tick = None
    try:
        if shell_group is not None:
            handoff = _TerminalHandoff(shell_group, process)
            handoff.lend()
            tick = handoff.follow_stop
        for raw in _output_lines(process, tick):
            line = raw.decode('utf-8', errors='replace').rstrip('\r\n')
            if line.strip():
                lines.append(line)
                if on_line is not None:
                    on_line(line)
        if process_cancellation.get() is None and tick is None:
            return CommandOutput(lines, process.wait())
        while True:
            if cancellation_requested():
                raise InterruptedError('Build cancelled')
            if tick is not None:
                tick()
            try:
                return CommandOutput(lines, process.wait(timeout=0.2))
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        # Streaming cannot continue, so terminate the entire owned group before
        # reaping. Do not let a shell's child keep writing to an abandoned pipe.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            # macOS refuses to signal a group whose leader is a zombie. The wait below reaps it and
            # the kill that follows reports what it could not reach.
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                # The leader has already been reaped on this path. macOS may
                # refuse signaling the remaining orphan/zombie group. Preserve
                # the original interruption, but don't silently claim cleanup.
                if process.returncode is None:
                    raise
                print(f'Cleanup warning: process group {process.pid} could not be '
                      'signaled after its parent exited; inspect surviving children.', file=sys.stderr)
            process.wait()
        raise
    finally:
        process.stdout.close()
        if handoff is not None:
            handoff.restore()


def run_shell(script, *, shell, cwd=None, env=None, on_line=None):
    """Execute one explicit shell script; the script owns its internal error policy."""
    if not isinstance(script, str):
        raise ValueError('A shell script must be a string')
    return run_process([shell, '-c', script], cwd=cwd, env=env, on_line=on_line)
