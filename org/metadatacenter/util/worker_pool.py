"""One worker budget for every frontend build on this machine.

`--workers` caps what one repository's checks use, and `--jobs` lets several repositories run at
once, so three repositories at twelve workers each can ask a 16-core host for 36. Two builds started
by different sessions ask for twice that. Their browser suites then slow one another and time out
under the load. The pool holds one slot for each core the host has. A command takes its workers from
the pool before it starts and returns them when it ends, so every suite on the machine shares the
cores rather than oversubscribing them.

The pool is a directory at `$CEDAR_HOME/.cedar/worker-pool`, holding one subdirectory per slot in
use, and every build on the machine opens the same one. Creating a directory is atomic, so the
reactor and the gate scripts each frontend runs take slots with nothing more than `mkdir`.

Requests are served in the order they were made. Each waits in `queue`, under a name that sorts by
when it arrived, and only the oldest may take slots. A request for several workers would otherwise
lose every free slot to smaller ones and wait as long as they kept arriving.

A holder can die without returning its slots, and the pool outlives every build, so each slot and
each request records its process and the boot that process started in. Either is stale once that
process has exited, once the machine has restarted since, or after twelve hours, longer than any
command holds a slot. A boot is part of the record because process numbers repeat after a restart.
"""
from contextlib import contextmanager
import fcntl
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time
import uuid

from org.metadatacenter.util.InvocationContext import cancellation_requested

POOL_VARIABLE = 'CEDAR_WORKER_POOL'

# Longer than any command holds a slot, so an older slot or request has lost its holder.
STALE_SECONDS = 12 * 3600
# Two readings of one boot's start time can differ by a little clock adjustment.
_BOOT_TOLERANCE = 60
# A holder writes its slot's owner within moments of taking it.
_UNWRITTEN_SECONDS = 60

_ASSIGNMENT = re.compile(r'[A-Za-z_][A-Za-z_0-9]*=')


def _npm_script(command):
    """Read a simple npm invocation without evaluating its environment assignments.

    Both shell assignments and `env NAME=value` are used by the reactor. Keep the command's
    arguments intact (including quoted values); compound shell commands are not gate wrappers.
    """
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|<>')
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None
    while tokens and _ASSIGNMENT.match(tokens[0]):
        tokens.pop(0)
    if tokens and tokens[0] == 'env':
        tokens.pop(0)
        if tokens and tokens[0] == '--':
            tokens.pop(0)
        while tokens and _ASSIGNMENT.match(tokens[0]):
            tokens.pop(0)
        if tokens and tokens[0] == '--':
            tokens.pop(0)
    if not tokens or tokens.pop(0) != 'npm':
        return None
    prefix = None
    if tokens and tokens[0] == '--prefix':
        if len(tokens) < 3:
            return None
        _, prefix = tokens[:2]
        tokens = tokens[2:]
    elif tokens and tokens[0].startswith('--prefix='):
        prefix = tokens.pop(0).split('=', 1)[1]
    if not tokens:
        return None
    verb = tokens.pop(0)
    if verb in ('run', 'run-script') and tokens and not tokens[0].startswith('-'):
        script = tokens.pop(0)
    elif verb == 'test':
        script = 'test'
    else:
        return None
    compound = any(token and set(token) <= set(';&|<>') for token in tokens)
    return script, prefix, compound


class WorkerPool:
    def __init__(self, directory, size):
        self.directory = Path(directory)
        self.size = size

    @classmethod
    def shared(cls, cedar_home, size=None):
        """The machine's pool under `cedar_home`, created on first use.

        Its size is the host's core count. A pool found idle with another size, as when an estate
        moves to a new machine, takes this host's.
        """
        size = size or os.cpu_count() or 1
        directory = Path(cedar_home) / '.cedar' / 'worker-pool'
        (directory / 'queue').mkdir(parents=True, exist_ok=True)
        pool = cls(directory, size)
        recorded = pool._recorded_size()
        if recorded is not None and recorded != size and pool._busy():
            pool.size = recorded
        elif recorded != size:
            staged = directory / f'size.{os.getpid()}.{uuid.uuid4().hex[:8]}'
            staged.write_text(f'{size}\n')
            staged.replace(directory / 'size')
        return pool

    def take(self, want, minimum):
        """Take up to `want` free slots, or none while fewer than `minimum` of them are free."""
        taken = []
        self._take(taken, want, minimum)
        return taken

    def _take(self, taken, want, minimum):
        """Add the slots to `taken` as each is claimed, so an interrupted caller can return them."""
        for index in range(self.size):
            if len(taken) == want:
                break
            _claim(self.directory / f'slot-{index}', taken)
        if len(taken) < minimum:
            self.give(taken)
            taken.clear()
        return bool(taken)

    @staticmethod
    def give(slots):
        for slot in slots:
            shutil.rmtree(slot, ignore_errors=True)

    @contextmanager
    def lease(self, want, poll=0.25, *, cancelled=None):
        """Hold between half of `want` and all of it for the body, once every earlier request is served.

        Yields the number held. A cancelled build stops waiting.
        """
        want = max(1, min(want, self.size))
        minimum = (want + 1) // 2
        name = f'{time.time_ns():020d}-{os.getpid()}-{boot_time()}-{uuid.uuid4().hex[:8]}'
        ticket = self.directory / 'queue' / name
        slots = []
        try:
            try:
                ticket.write_text(f'{want} {minimum}\n')
                while True:
                    head = self.first()
                    if head == name and self._take(slots, want, minimum):
                        break
                    if head != name and self._can_backfill(head, want) and self._take(slots, want, want):
                        break
                    if cancellation_requested() or (cancelled is not None and cancelled()):
                        raise InterruptedError('Build cancelled')
                    time.sleep(poll)
            finally:
                ticket.unlink(missing_ok=True)
            yield len(slots)
        finally:
            # Also when the interrupt arrives while the slots are being taken.
            self.give(slots)

    def _can_backfill(self, head, want):
        """Allow lightweight (<=2 worker) tasks to use spare slots while a larger head waits.

        Backfill runs only when the pool has spare capacity beyond what `head` requests
        (`want <= self.size - head_want`) and fewer than `head_min` slots are currently free
        (so `head` cannot start yet). Once running large work finishes, `free >= head_min`
        stops new backfills and at least `head_want` slots are immediately free for `head`.
        """
        if not head or want > 2:
            return False
        try:
            parts = (self.directory / 'queue' / head).read_text().split()
            head_want, head_min = int(parts[0]), int(parts[1])
        except (OSError, IndexError, ValueError):
            return False
        if want > self.size - head_want:
            return False
        free = self._free_slots()
        return want <= free < head_min

    def _free_slots(self):
        free = 0
        for index in range(self.size):
            slot = self.directory / f'slot-{index}'
            if not slot.exists() or _abandoned(slot):
                free += 1
        return free

    def first(self):
        """The oldest request still waiting, dropping those whose holder is gone."""
        queue = self.directory / 'queue'
        for name in sorted(path.name for path in queue.iterdir()):
            parts = name.split('-')
            try:
                arrived, pid, boot = int(parts[0]) / 1e9, int(parts[1]), int(parts[2])
            except (IndexError, ValueError):
                arrived, pid, boot = 0, 0, 0
            if _holds(pid, boot, arrived):
                return name
            (queue / name).unlink(missing_ok=True)
        return None

    def _recorded_size(self):
        try:
            return int((self.directory / 'size').read_text())
        except (OSError, ValueError):
            return None

    def _busy(self):
        return any(self.directory.glob('slot-*')) or any((self.directory / 'queue').iterdir())


def runs_gate(command, cwd):
    """Whether `command` runs the repository's gate script.

    A gate schedules its own stages and takes each stage's workers from the pool, so the command
    that starts it takes none.
    """
    invocation = _npm_script(command)
    if not invocation or invocation[2]:
        return False
    script, prefix, _ = invocation
    try:
        scripts = json.loads((Path(cwd) / (prefix or '.') / 'package.json').read_text()).get('scripts', {})
    except (OSError, ValueError):
        return False
    return 'scripts/test-gate.mjs' in str(scripts.get(script, ''))


_SINGLE_WORKER_SCRIPTS = frozenset({
    'configure', 'bundle', 'lint', 'typecheck', 'format', 'format:check',
})
_SINGLE_WORKER_PREFIXES = (
    'copy:', 'prepare:', 'package:', 'check:', 'types:', 'format:',
)
_BUILD_SCRIPTS = frozenset({'build', 'build:production', 'build:app', 'dist'})


def wanted(command, budget):
    """How many workers a command asks the pool for.

    Test suites use the full worker budget. Lightweight packaging, configuration and lint scripts
    take one worker, and single-package builds take at most two, so they can run in the spare slots
    beside an active browser suite instead of queuing behind it for the whole budget.
    """
    invocation = _npm_script(command)
    if not invocation:
        return 1
    script, _prefix, compound = invocation
    if compound:
        return budget
    if script in _SINGLE_WORKER_SCRIPTS or script.startswith(_SINGLE_WORKER_PREFIXES):
        return 1
    if script in _BUILD_SCRIPTS:
        return min(2, budget)
    return budget


@lru_cache(maxsize=1)
def boot_time():
    """When this machine last started, in whole seconds since the epoch."""
    try:
        reading = subprocess.run(['sysctl', '-n', 'kern.boottime'], capture_output=True, text=True,
                                 check=True).stdout
        return int(re.search(r'sec = (\d+)', reading).group(1))
    except (OSError, subprocess.CalledProcessError, AttributeError):
        pass
    try:
        return round(time.time() - float(Path('/proc/uptime').read_text().split()[0]))
    except (OSError, ValueError, IndexError):
        return 0


def _claim(slot, taken):
    """Claim `slot` and add it to `taken`, clearing away one whose holder is gone."""
    for _ in range(2):
        try:
            slot.mkdir()
        except FileExistsError:
            if not _abandoned(slot) or not _reap(slot):
                return
            continue
        taken.append(slot)
        (slot / 'owner').write_text(f'{os.getpid()} {boot_time()}\n')
        return


def _reap(slot):
    """Clear away an abandoned slot, unless another process already has.

    Two builds can find the same slot abandoned. The first clears it and claims it, and the second
    would then clear a slot in use. One process reaps at a time, and each looks again first.
    """
    with (slot.parent / 'reap.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if slot.exists() and not _abandoned(slot):
            return False
        shutil.rmtree(slot, ignore_errors=True)
        return True


def _abandoned(slot):
    """Whether the holder of `slot` is gone.

    A slot whose owner is still being written is in use for a minute, long enough for any holder
    to write it. One still without an owner after that lost its holder in between.
    """
    try:
        taken = slot.stat().st_mtime
    except OSError:
        return False
    try:
        fields = (slot / 'owner').read_text().split()
        pid, boot = int(fields[0]), int(fields[1]) if len(fields) > 1 else boot_time()
    except (OSError, ValueError, IndexError):
        return time.time() - taken > _UNWRITTEN_SECONDS
    return not _holds(pid, boot, taken)


def _holds(pid, boot, since):
    """Whether process `pid`, started in boot `boot`, can still hold what it took at `since`."""
    if abs(boot - boot_time()) > _BOOT_TOLERANCE or time.time() - since > STALE_SECONDS:
        return False
    return _alive(pid)


def _alive(pid):
    if pid <= 0:
        # Signal 0 to process 0 asks about the caller's own group, which always answers.
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
