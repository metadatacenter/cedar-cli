"""One lifecycle mutation, deployment, smoke or capture at a time on the local stack.

Builds verify in isolated copies, so two can check sources at once. The local frontends and the
stack a smoke drives are shared. On 2026-10-27 a second reactor redeployed the frontends while a
first was verifying, and two smokes at once would each clean up the other's folders. A reactor holds
this lock from its deployment to the end of its smoke, `cedarcli test e2e` holds it for its smoke,
and a second holder waits. Native lifecycle operations hold it through the controller's return,
including the infrastructure/application handoff of aggregate start and stop commands. The lock
is re-entrant within a process, whichever thread asks, so the reactor can restart applications and
run smoke while it already owns the stack. The process gives the lock up when its last holder
leaves. Read-only status and health calls do not acquire it.
"""
from __future__ import annotations
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import threading

LOCK = Path('.cedar') / 'locks' / 'local-stack.lock'


class _Hold:
    """This process's hold on one lock file: its descriptor and how many callers share it."""

    def __init__(self):
        self.count = 0
        self.descriptor = None
        self.acquiring = False


# Every hold by its resolved lock path, so two estates never share one. The condition guards the
# table and every hold in it.
_holds = {}
_changed = threading.Condition()


class LocalStackBusy(RuntimeError):
    pass


@contextmanager
def local_stack(cedar_home, report=print, *, wait=True, inherited_fd=None):
    """Hold the local stack and lend the caller its descriptor for the duration of the hold."""
    path = Path(cedar_home).resolve() / LOCK
    hold = _enter(path, report, wait, inherited_fd)
    try:
        yield hold.descriptor
    finally:
        _leave(hold)


def _inherit(path, fd):
    # Only a duplicate of the same open file description can take LOCK_EX again while
    # the parent holds it. A fresh open of the same file must fail rather than deadlock.
    if fd < 3 or not os.path.samestat(os.fstat(fd), path.lstat()):
        raise LocalStackBusy('Inherited descriptor is not the local stack lock.')
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as error:
        raise LocalStackBusy('Inherited descriptor does not own the local stack lock.') from error
    os.set_inheritable(fd, False)
    return os.dup(fd)


def _enter(path, report, wait, inherited_fd):
    """Join this process's hold on `path`, taking the lock itself when nothing here holds it."""
    with _changed:
        hold = _holds.setdefault(path, _Hold())
        while hold.acquiring:
            # Another thread is waiting for the process that holds the lock, so this one waits too.
            if not wait:
                raise LocalStackBusy('Another process is using the local stack.')
            _changed.wait()
        if hold.count:
            hold.count += 1
            return hold
        hold.acquiring = True
    descriptor = None
    try:
        descriptor = _lock(path, report, wait) if inherited_fd is None else _inherit(path, inherited_fd)
    finally:
        with _changed:
            hold.acquiring = False
            if descriptor is not None:
                hold.descriptor, hold.count = descriptor, 1
            _changed.notify_all()
    return hold


def _leave(hold):
    with _changed:
        hold.count -= 1
        if hold.count == 0:
            # Closing the descriptor releases the lock, also when the process dies holding it.
            os.close(hold.descriptor)
            hold.descriptor = None


def _lock(path, report, wait):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = os.pread(descriptor, 64, 0).decode(errors='replace').strip() or 'another process'
            if not wait:
                raise LocalStackBusy(f'{holder} is using the local stack.')
            report(f'Waiting for {holder} to finish its local stack operation.')
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        os.ftruncate(descriptor, 0)
        os.pwrite(descriptor, f'PID {os.getpid()}'.encode(), 0)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor
