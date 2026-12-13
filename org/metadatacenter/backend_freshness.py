"""Bring the backend to the code it should serve before the frontend reactor spends its time.

The reactor's whole-stack smoke refuses a stack whose microservices predate their jars or whose
Keycloak runs an earlier event listener. `cedarcli build java` installs new jars without
restarting anything, and the build runbook runs it just before the reactor, so the smoke found the
stale services only after half an hour of component builds, browser suites and deployment. On
2026-12-13 that cost a 1710 s reactor whose smoke refused in 7.9 s.

The reactor therefore settles the backend first. A stale microservice is restarted, and a stale
Keycloak listener is installed and Keycloak restarted on it, in the order
`cedarcli release follow-through` uses: Keycloak first, then every microservice, because a
microservice that started against the earlier Keycloak comes up unhealthy once Keycloak restarts.
Every restart happens while this process holds the local stack, and a stack another process holds
is left alone. A finding that no restart repairs, such as a jar built from a commit other than its
repository's head or a service that is down, is reported before anything restarts, whenever the
smoke would refuse it at the end.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Callable

from org.metadatacenter import smoke_gate
from org.metadatacenter.release_support.follow_through import KeycloakWait, refresh_keycloak
from org.metadatacenter.util.local_stack_lock import LocalStackBusy, local_stack
from org.metadatacenter.worker.NativeWorker import NativeWorker


def stale_microservices(rows) -> list[str]:
    """The managed microservices whose process predates the jar it should serve."""
    return [row["service"] for row in rows
            if row["service"] in NativeWorker.MICROSERVICES
            and row["binary"] == "STALE"
            and not row["pid"].startswith("!")
            and row["health"] != "docker"]


def _keycloak_operations(say):
    """The steps of `refresh_keycloak`, run in this process so the stack lock it holds covers them.

    `cedarcli release follow-through` runs the same steps as CLI subprocesses. A subprocess cannot
    enter the lock this process holds, so the reactor calls the workers behind those commands.
    """
    from org.metadatacenter.worker.DevWorker import DevError, DevWorker
    from org.metadatacenter.worker.StartInfrastructureWorker import StartInfrastructureWorker
    from org.metadatacenter.worker.StopInfrastructureWorker import StopInfrastructureWorker
    operations = {
        ("dev", "copy-keycloak-listener"): DevWorker.copy_keycloak_listener,
        ("native", "stop", "keycloak"): StopInfrastructureWorker.keycloak,
        ("native", "start", "keycloak"): StartInfrastructureWorker.keycloak,
    }

    def run(arguments) -> int:
        try:
            result = operations[tuple(arguments)]()
        except DevError as error:
            say(str(error))
            return 1
        code = getattr(result, "returncode", result if isinstance(result, int) else 0)
        return code if isinstance(code, int) else 0
    return run


def settle_backend(cedar_home, *, smoke_will_run: bool, say: Callable[[str], None] = print,
                   runner=subprocess.run, restart=None, keycloak_run=None, keycloak=None) -> int:
    """Restart what is stale, then refuse at once whatever the smoke would refuse. Zero to go on.

    The frontends are left out: the reactor restarts them itself once its builds pass.
    ``smoke_will_run`` is false when a passing record already covers the current heads, so the
    reactor will not run the smoke and a finding no restart repairs is no reason to stop it.
    """
    home = Path(cedar_home)
    rows, error = smoke_gate.native_rows(home, runner)
    if error is not None:
        if smoke_will_run:
            say(f"The frontend reactor cannot judge the backend before it builds: {error}")
            return 1
        return 0
    stale = stale_microservices(rows)
    listener = smoke_gate.keycloak_listener_findings(home, runner)
    if smoke_will_run:
        # What no restart repairs is refused before anything restarts, so a reactor that must stop
        # disturbs nothing. A stale service is judged again once it serves its jar.
        unrepaired = [problem for problem in smoke_gate.stack_findings(
            home, runner, exclude=(*NativeWorker.FRONTENDS, *stale)) if problem not in listener]
        if _refuse(unrepaired, say):
            return 1
    if stale or listener:
        try:
            with local_stack(home, say, wait=False):
                code = _restart(stale, listener, say, restart or NativeWorker.restart,
                                keycloak_run or _keycloak_operations(say), keycloak or KeycloakWait())
        except LocalStackBusy as busy:
            say(f"The backend is stale ({_what(stale, listener)}), and {busy} The reactor restarts "
                "nothing another process is using; rerun cedarcli build frontends once it is done.")
            return 1
        if code:
            return code
    if not smoke_will_run:
        return 0
    if not (stale or listener):
        return 0
    return 1 if _refuse(smoke_gate.stack_findings(home, runner, exclude=NativeWorker.FRONTENDS), say) else 0


def _refuse(problems, say) -> bool:
    """Report the findings the smoke would refuse, and whether there are any."""
    if not problems or smoke_gate.only_warming(problems):
        return False
    say("The whole-stack smoke would refuse this backend, so the frontend reactor stops before "
        "it builds:")
    for problem in problems:
        say(f"  - {problem}")
    say("Bring every microservice to healthy and current (cedarcli build java installs the jars, "
        "cedarcli native restart microservices serves them), then rerun cedarcli build frontends.")
    return True


def _what(stale, listener) -> str:
    parts = []
    if stale:
        parts.append("stale microservices: " + ", ".join(stale))
    if listener:
        parts.append("Keycloak's event listener: " + "; ".join(listener))
    return "; ".join(parts)


def _restart(stale, listener, say, restart, keycloak_run, keycloak) -> int:
    services = list(stale)
    if listener:
        say("Keycloak runs an event listener other than develop's; installing the built listener "
            "and restarting Keycloak before the reactor builds.")
        code = refresh_keycloak(keycloak_run, keycloak, say)
        if code:
            say("The frontend reactor stops: Keycloak could not be restarted on the built listener.")
            return code
        # Every microservice started against the earlier Keycloak, so every one restarts.
        services = list(NativeWorker.MICROSERVICES)
    say("Restarting microservices whose processes predate their jars before the reactor builds: "
        + ", ".join(services))
    result = restart(services)
    code = getattr(result, "returncode", 0)
    if code:
        say("The frontend reactor stops: the microservices did not come back healthy.")
    return code
