"""The ledger of an npm release run: one file per run, and a pointer naming the active one."""
from __future__ import annotations

from contextlib import contextmanager
import copy
import datetime as dt
import fcntl
import json
from pathlib import Path
import threading

from org.metadatacenter.npm_release_support.errors import NpmReleaseError
from org.metadatacenter.util import atomic_file
from org.metadatacenter.util.InvocationContext import invocation_environment

SCHEMA_VERSION = 1


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class NpmReleaseState:
    """Owns the run ledgers under one state root.

    A ledger is replaced atomically after every stage, so a reader never sees half a record and a
    run interrupted anywhere resumes from the last stage it proved.
    """

    def __init__(self, root: Path | None = None, environment=None):
        environment = invocation_environment() if environment is None else environment
        configured = environment.get("CEDAR_NPM_RELEASE_STATE_DIR")
        self.root = root or (
            Path(configured).expanduser() if configured else Path.home() / ".cedar" / "npm-releases")
        self._lock = threading.RLock()

    @property
    def current_path(self) -> Path:
        return self.root / "current.json"

    def run_path(self, run_id: str) -> Path:
        return self.root / "runs" / f"{run_id}.json"

    def attempt_directory(self, run_id: str, package: str) -> Path:
        path = self.root / "attempts" / run_id / package
        path.mkdir(parents=True, exist_ok=True)
        return path

    @contextmanager
    def exclusive(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / "release.lock").open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise NpmReleaseError(
                    "another npm release command is running; inspect it with "
                    "cedarcli release npm status") from error
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    @staticmethod
    def _write(path: Path, value: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # The ledger is the only record of what is already public, so it has to survive a power loss.
        atomic_file.write_json(path, value, durable=True, indent=2, sort_keys=True)

    @staticmethod
    def _read(path: Path, what: str) -> dict:
        try:
            value = json.loads(path.read_bytes())
        except (OSError, ValueError) as error:
            raise NpmReleaseError(f"invalid npm release {what} at {path}") from error
        if not isinstance(value, dict):
            raise NpmReleaseError(f"invalid npm release {what} at {path}")
        return value

    def active(self) -> dict | None:
        """The pointer to the run in progress, or None when the last run has concluded.

        The ledger is concluded before the pointer to it, so an interruption between the two leaves
        a pointer that still names the run as active. The ledger answers then.
        """
        if not self.current_path.exists():
            return None
        current = self._read(self.current_path, "state")
        if current.get("concludedAt"):
            return None
        try:
            ledger = self._read(Path(current.get("ledger", "")), "ledger")
        except NpmReleaseError:
            return current
        return None if ledger.get("concludedAt") else current

    def start(self, run: dict) -> Path:
        active = self.active()
        if active:
            raise NpmReleaseError(
                f"npm release run {active['run']} is still active; continue it with "
                "cedarcli release npm resume, or close it with cedarcli release npm abandon")
        path = self.run_path(run["id"])
        if path.exists():
            raise NpmReleaseError(f"npm release state already exists at {path}")
        record = copy.deepcopy(run)
        record["schemaVersion"] = SCHEMA_VERSION
        record["startedAt"] = now()
        self._write(path, record)
        self._write(self.current_path, {
            "schemaVersion": SCHEMA_VERSION, "run": run["id"], "ledger": str(path),
            "startedAt": record["startedAt"]})
        return path

    def read(self, *, include_concluded: bool = False) -> tuple[dict, Path]:
        if not self.current_path.exists():
            raise NpmReleaseError("there is no npm release run")
        current = self._read(self.current_path, "state")
        path = Path(current.get("ledger", ""))
        if path.parent.resolve() != (self.root / "runs").resolve() or not path.is_file():
            raise NpmReleaseError(f"the active npm release ledger is missing or misplaced: {path}")
        run = self._read(path, "ledger")
        if run.get("id") != current.get("run"):
            raise NpmReleaseError("the npm release pointer and its ledger disagree")
        # Either record of the conclusion settles it, since an interruption can leave only the first.
        concluded = run if run.get("concludedAt") else current
        if concluded.get("concludedAt") and not include_concluded:
            raise NpmReleaseError(
                f"npm release run {run['id']} concluded as {concluded.get('conclusion')}; "
                "there is nothing to resume")
        return run, path

    def save(self, run: dict) -> None:
        with self._lock:
            self._write(self.run_path(run["id"]), run)

    def conclude(self, run: dict, conclusion: str) -> None:
        with self._lock:
            run["concludedAt"] = now()
            run["conclusion"] = conclusion
            self.save(run)
            current = self._read(self.current_path, "state")
            current["concludedAt"] = run["concludedAt"]
            current["conclusion"] = conclusion
            self._write(self.current_path, current)
