"""What an accepted CEDAR release leaves to do on this workstation, as one command.

An accepted release advances `develop` everywhere and leaves the checkouts on the commits before it,
the consumers on the packages it pinned, the lock baselines stale, the services on jars of the
version it released, and the frontends unbuilt at the next one. Each of those has a command of its
own. After release 2.9.35 they took about an hour and two dozen steps by hand, in an order that
matters: the baselines follow the pin moves, and the reactor's smoke runs last because any commit
before it would leave the smoke covering an older head.
"""
from __future__ import annotations

import http.client
import re
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from org.metadatacenter.release_support.errors import ReleaseError

BASELINES = "ops/build/frontend-train.json"


@dataclass(frozen=True)
class FollowThroughStep:
    name: str
    summary: str
    arguments: tuple[str, ...] = ()
    # A step whose failure is reported without stopping the steps after it.
    advisory: bool = False


def follow_through_steps(jobs: int | None = None, workers: int | None = None, *,
                         ui_review: bool = False) -> tuple:
    frontends = ("build",)
    if jobs:
        frontends += ("--jobs", str(jobs))
    if workers:
        frontends += ("--workers", str(workers))
    frontends += ("frontends",)
    if not ui_review:
        frontends += ("--no-ui-review",)
    return (
        FollowThroughStep("pull", "fast-forward every checkout to the develop the release advanced",
                          ("git", "pull")),
        FollowThroughStep("pins", "return every consumer to the development packages, committed and pushed",
                          ("publish", "components", "--apply", "--push", "--settle")),
        FollowThroughStep("baselines", "refresh the npm lock baselines the pin moves changed, "
                          "then commit and push them"),
        FollowThroughStep("contracts", "dispatch the design-token contracts the pin pushes left stale",
                          ("check", "ci", "--dispatch-stale-contracts"), advisory=True),
        FollowThroughStep("java", "build every Java repository at the next development version",
                          ("build", "java")),
        FollowThroughStep("keycloak", "install the event listener just built, then restart Keycloak "
                          "and wait until its realm answers"),
        FollowThroughStep("services", "restart the microservices on the jars just built",
                          ("native", "restart", "microservices")),
        FollowThroughStep("frontends", "build, redeploy and smoke the frontends",
                          frontends),
    )


def run_follow_through(cedar_home: Path, release_version: str, steps, *, start: str | None = None,
                       run=None, git=None, say=print, keycloak=None) -> int:
    """Run each step from `start` on, stopping at the first that fails."""
    names = [step.name for step in steps]
    if start is not None and start not in names:
        raise ReleaseError(f"no follow-through step is called {start!r}; the steps are "
                           + ", ".join(names))
    run = run or _cli_runner(cedar_home)
    git = git or _git_runner
    keycloak = keycloak or KeycloakWait()
    selected = steps[names.index(start):] if start else steps
    for step in selected:
        say(f"Follow-through: {step.name}, {step.summary}")
        try:
            if step.name == "baselines":
                code = _refresh_baselines(cedar_home, release_version, run, git, say)
            elif step.name == "keycloak":
                code = refresh_keycloak(run, keycloak, say)
            else:
                code = run(list(step.arguments))
        except ReleaseError as error:
            say(str(error))
            code = 1
        if code and step.advisory:
            say(f"Follow-through: {step.name} reported findings; the steps after it continue")
        elif code:
            say(f"Follow-through stopped at {step.name}. Repair it, then run "
                f"cedarcli release follow-through --from {step.name}")
            return code
    say(f"Follow-through for {release_version} is complete")
    return 0


def _refresh_baselines(cedar_home: Path, release_version: str, run, git, say) -> int:
    """Refresh the baselines, and commit them only when no advisory count moved.

    The commit takes the one file and nothing else, so a file someone else is editing is refused
    before the refresh writes to it. A moved advisory count needs a dependency review, which is
    not this command's to give.
    """
    development = Path(cedar_home) / "cedar-development"
    if git(development, "status", "--porcelain=v1", "--", BASELINES):
        say(f"cedar-development {BASELINES} holds uncommitted changes that are not this command's; "
            "commit or set them aside first")
        return 1
    code, output = run(["publish", "baselines", "--refresh"], capture=True)
    if code:
        return code
    moved = baseline_count_changes(output)
    if moved:
        say("Advisory counts moved, which needs a dependency review before the refresh is committed: "
            + "; ".join(moved))
        return 1
    if not git(development, "status", "--porcelain=v1", "--", BASELINES):
        # An earlier attempt can have committed the refresh and failed to push it.
        if git(development, "rev-list", "origin/develop..develop", "--", BASELINES):
            say("The lock baselines were refreshed by an earlier attempt; pushing its commit")
            git(development, "push", "--quiet", "origin", "develop")
            return 0
        say("No lock baseline changed")
        return 0
    message = (f"Refresh the npm lock baselines after CEDAR {release_version}\n\n"
               "Returning the consumers to the development packages that follow the release\n"
               "rewrote these locks. Each digest is refreshed, and no advisory count changed.\n")
    git(development, "commit", "--quiet", "-m", message, "--", BASELINES)
    git(development, "push", "--quiet", "origin", "develop")
    return 0


class KeycloakWait:
    """Waits for native Keycloak to stop, and then to answer for the CEDAR realm.

    Neither of the controller's Keycloak commands waits. Stop sends the signal and returns, so a
    start straight after it can find the port still held. Start returns once the JVM is forked, and
    microservices restarted before the realm answers come up unhealthy.
    """

    def __init__(self, port: int = 8080, stop_seconds: int = 60, start_seconds: int = 300,
                 sleeper=time.sleep, clock=time.monotonic):
        self.port = port
        self.realm = f"http://127.0.0.1:{port}/realms/CEDAR/.well-known/openid-configuration"
        self.stop_seconds = stop_seconds
        self.start_seconds = start_seconds
        self.sleeper = sleeper
        self.clock = clock

    def _until(self, condition, seconds: int) -> bool:
        deadline = self.clock() + seconds
        while True:
            if condition():
                return True
            if self.clock() >= deadline:
                return False
            self.sleeper(1)

    def _port_open(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                return True
        except OSError:
            return False

    def _realm_answers(self) -> bool:
        try:
            with urllib.request.urlopen(self.realm, timeout=5) as response:
                return response.status == 200
        except (OSError, http.client.HTTPException):
            return False

    def stopped(self) -> bool:
        return self._until(lambda: not self._port_open(), self.stop_seconds)

    def ready(self) -> bool:
        return self._until(self._realm_answers, self.start_seconds)


def refresh_keycloak(run, keycloak, say) -> int:
    """Put the listener the Java build produced into Keycloak, and restart Keycloak on it.

    A release's Java build produces a new listener, but Keycloak keeps running the one it was
    started with. After release 2.9.38 the smoke refused twice: Keycloak still held the listener
    built from the commit before the release, and once it restarted, the microservices that had
    started against the old Keycloak were unhealthy. So this step runs before the services restart.
    """
    for arguments in (("dev", "copy-keycloak-listener"), ("native", "stop", "keycloak")):
        code = run(list(arguments))
        if code:
            return code
    if not keycloak.stopped():
        say(f"Keycloak still holds port {keycloak.port} {keycloak.stop_seconds}s after it was told to stop")
        return 1
    code = run(["native", "start", "keycloak"])
    if code:
        return code
    if not keycloak.ready():
        say(f"Keycloak's CEDAR realm did not answer within {keycloak.start_seconds}s of its start; "
            "read its console log under $CEDAR_KEYCLOAK_HOME/log")
        return 1
    return 0


def baseline_count_changes(output: str) -> list[str]:
    """Each refreshed lock whose advisory counts differ, as `publish baselines` printed it."""
    changes = []
    for line in output.splitlines():
        match = re.search(r"^(\S+): digest .* counts (\S+) -> (\S+)$", line.strip())
        if match and match.group(2) != match.group(3):
            changes.append(f"{match.group(1)} {match.group(2)} -> {match.group(3)}")
    return changes


def _cli_runner(cedar_home: Path):
    cli = Path(cedar_home) / "cedar-cli" / "cli.sh"

    def run(arguments, capture=False):
        completed = subprocess.run(["bash", str(cli), *arguments], cwd=str(cedar_home), check=False,
                                   text=True, capture_output=capture)
        if capture:
            print(completed.stdout, end="")
            print(completed.stderr, end="", file=sys.stderr)
            return completed.returncode, completed.stdout
        return completed.returncode
    return run


def _git_runner(directory: Path, *arguments: str) -> str:
    completed = subprocess.run(["git", "-C", str(directory), *arguments], capture_output=True,
                               text=True, check=False)
    if completed.returncode:
        raise ReleaseError(f"git {' '.join(arguments[:2])} failed in {Path(directory).name}: "
                           f"{(completed.stderr or completed.stdout).strip()}")
    return completed.stdout.strip()
