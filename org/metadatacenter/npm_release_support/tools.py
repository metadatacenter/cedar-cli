"""Every command the route runs, behind one object so a test can stand in for the world."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import datetime as dt
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

from org.metadatacenter.npm_release_support.errors import NpmReleaseCancelled, NpmReleaseError
from org.metadatacenter.util.process_group import stop_group


@dataclass(frozen=True)
class Result:
    returncode: int
    stdout: str
    stderr: str

    @property
    def detail(self) -> str:
        text = (self.stderr or self.stdout or "").strip()
        return text.splitlines()[-1] if text else f"exit {self.returncode}"


class Tools:
    """Runs git, gh and npm for the route, and streams long commands into attempt logs.

    Short commands are captured, since their output is evidence the route reads. Gates and builds
    run for many minutes and write a log of their own, of which the route keeps only the path.

    Packages advance on threads of their own, which an interrupt never reaches. `cancel` ends the
    commands they are waiting for, wakes the ones that sleep, and refuses the next command.
    """

    def __init__(self, environment: dict, *, sleeper=None, clock=time.monotonic, reporter=print,
                 capture_timeout=300, log_timeout=3 * 3600):
        self.capture_timeout = capture_timeout
        self.log_timeout = log_timeout
        self.environment = environment
        self.clock = clock
        self.report = reporter
        self._sleeper = sleeper
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._running: set[subprocess.Popen] = set()

    # Cancellation ----------------------------------------------------------------------------

    def cancel(self) -> None:
        with self._lock:
            self._cancelled.set()
            running = list(self._running)
        for process in running:
            stop_group(process, grace=10)

    def refuse_if_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise NpmReleaseCancelled("the run was interrupted")

    def sleep(self, seconds: float) -> None:
        (self._sleeper or self._cancelled.wait)(seconds)
        self.refuse_if_cancelled()

    # Captured commands -----------------------------------------------------------------------

    def run(self, argv: list[str], cwd: Path | None = None, *, check: bool = True) -> Result:
        with self._process(argv, cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            stdout, stderr = process.communicate(timeout=self.capture_timeout)
        result = Result(process.returncode, stdout or "", stderr or "")
        if check and result.returncode:
            raise NpmReleaseError(f"{' '.join(argv[:3])} failed in {cwd or '.'}: {result.detail}")
        return result

    def git(self, repository: Path, *args: str, check: bool = True) -> str:
        return self.run(["git", *args], repository, check=check).stdout.strip()

    def git_result(self, repository: Path, *args: str) -> Result:
        return self.run(["git", *args], repository, check=False)

    @contextmanager
    def worktree(self, repository: Path, commit: str):
        """A private index and fresh build outputs for one release operation."""
        with tempfile.TemporaryDirectory(prefix="cedar-npm-") as directory:
            checkout = Path(directory) / repository.name
            try:
                self.git(repository, "worktree", "add", "--detach", str(checkout), commit)
                if self.git(checkout, "rev-parse", "HEAD") != commit:
                    raise NpmReleaseError(f"the temporary checkout does not head {commit}")
                yield checkout
            finally:
                # Cancellation refuses every further route command. Only retire this unique
                # scratch worktree, never prune another session's worktrees.
                if (checkout / ".git").is_file():
                    cleanup = Tools(self.environment, capture_timeout=60)
                    cleanup.git(repository, "worktree", "remove", "--force", str(checkout))

    def gh(self, *args: str, check: bool = True) -> Result:
        return self.run(["gh", *args], check=check)

    def gh_json(self, *args: str):
        result = self.gh(*args)
        try:
            return json.loads(result.stdout or "null")
        except json.JSONDecodeError as error:
            raise NpmReleaseError(f"gh {' '.join(args[:2])} returned malformed JSON") from error

    def npm(self, cwd: Path | None, *args: str, check: bool = True) -> Result:
        return self.run(["npm", *args], cwd, check=check)

    # Logged commands -------------------------------------------------------------------------

    def logged(self, argv: list[str], cwd: Path, log: Path, *, heartbeat_seconds: float = 300) -> None:
        """Run a long command with its whole output kept in `log`, refusing a failure by name.

        A gate runs for many minutes with its output going to the log, so the operator is told
        every few minutes that it is still running rather than left looking at a silent terminal.
        """
        log.parent.mkdir(parents=True, exist_ok=True)
        command = " ".join(argv)
        started = self.clock()
        self.report(f"  running {command} (output in {log})")
        with log.open("ab") as stream:
            stream.write(f"\n$ (cd {cwd} && {command})\n".encode())
            stream.flush()
            with self._process(argv, cwd, stdout=stream, stderr=subprocess.STDOUT) as process:
                while True:
                    remaining = self.log_timeout - (self.clock() - started)
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv, self.log_timeout)
                    try:
                        returncode = process.wait(timeout=min(heartbeat_seconds, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        if remaining <= heartbeat_seconds:
                            raise subprocess.TimeoutExpired(argv, self.log_timeout)
                        self.report(f"  still running after {_elapsed(self.clock() - started)}: {command}")
        elapsed = _elapsed(self.clock() - started)
        if returncode:
            raise NpmReleaseError(f"{command} failed in {cwd} after {elapsed}; the output is in {log}")
        self.report(f"  passed in {elapsed}: {command}")

    @contextmanager
    def _process(self, argv: list[str], cwd: Path | None, **options):
        """Register atomically with cancellation and stop the whole group on any interrupted wait."""
        with self._lock:
            self.refuse_if_cancelled()
            try:
                process = subprocess.Popen(argv, cwd=cwd, env=self.environment,
                                           start_new_session=True, **options)
            except OSError as error:
                raise NpmReleaseError(f"cannot run {argv[0]}: {error}") from error
            self._running.add(process)
        try:
            yield process
        except BaseException as error:
            stop_group(process, grace=5)
            if isinstance(error, subprocess.TimeoutExpired):
                self.refuse_if_cancelled()
                raise NpmReleaseError(
                    f"{argv[0]} timed out after {error.timeout:g}s in {cwd or '.'}; "
                    "check the outcome before retrying") from error
            raise
        finally:
            with self._lock:
                self._running.discard(process)
            for stream in (process.stdout, process.stderr):
                if stream:
                    stream.close()
        self.refuse_if_cancelled()

    # Registry --------------------------------------------------------------------------------

    def npm_view(self, spec: str, registry: str) -> dict | None:
        """One version's registry document, or None when the registry has no such version.

        An authentication failure can also answer E404, so a caller asks `whoami` first.
        Passes `--prefer-online` so npm's local HTTP cache does not return stale propagation responses.
        """
        result = self.npm(
            None, "view", spec, "--json", "--prefer-online", f"--registry={registry}", check=False,
        )
        if result.returncode:
            text = f"{result.stdout}\n{result.stderr}"
            if "E404" in text or "404 Not Found" in text:
                return None
            raise NpmReleaseError(f"npm view {spec} failed: {result.detail}")
        if not result.stdout.strip():
            return None
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise NpmReleaseError(f"npm view {spec} returned malformed JSON") from error
        if isinstance(value, list):
            value = value[-1] if value else None
        return value if isinstance(value, dict) else None

    def download(self, url: str) -> bytes:
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                return response.read()
        except (OSError, urllib.error.URLError) as error:
            raise NpmReleaseError(f"cannot download {url}: {error}") from error

    def reachable(self, url: str) -> bool:
        request = urllib.request.Request(url, method="HEAD")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return 200 <= response.status < 300
        except urllib.error.HTTPError as error:
            if error.code in (401, 403, 404, 410):
                return False
            raise NpmReleaseError(f"cannot check {url}: HTTP {error.code}") from error
        except (OSError, urllib.error.URLError) as error:
            raise NpmReleaseError(f"cannot check {url}: {error}") from error

    # Time ------------------------------------------------------------------------------------

    @staticmethod
    def local_now() -> dt.datetime:
        return dt.datetime.now().astimezone()


def _elapsed(seconds: float) -> str:
    return f"{seconds:.0f} s" if seconds < 90 else f"{seconds / 60:.1f} min"


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()
