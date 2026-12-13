"""The frontend reactor settles a stale backend before its builds rather than at its smoke."""
from contextlib import ExitStack
import fcntl
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import typer

from org.metadatacenter import backend_freshness, build, smoke_gate
from org.metadatacenter.backend_freshness import settle_backend, stale_microservices
from org.metadatacenter.util.local_stack_lock import LOCK
from org.metadatacenter.worker.NativeWorker import NativeWorker


def row(service, binary="current", health="healthy", pid="101"):
    return {"service": service, "pid": pid, "port": "9000", "listener": "up", "health": health,
            "binary": binary, "log_errors": "0"}


class FakeKeycloak:
    port = 8080
    stop_seconds = 60
    start_seconds = 300

    def stopped(self):
        return True

    def ready(self):
        return True


class Recorder:
    """Keep every Keycloak step and microservice restart in the order they happened."""

    def __init__(self, restart_code=0, keycloak_codes=None):
        self.events = []
        self.restart_code = restart_code
        self.keycloak_codes = keycloak_codes or {}

    def keycloak_run(self, arguments):
        self.events.append(tuple(arguments))
        return self.keycloak_codes.get(tuple(arguments), 0)

    def restart(self, services):
        self.events.append(("restart", *services))
        return SimpleNamespace(returncode=self.restart_code)


class SettleBackendTest(unittest.TestCase):
    def _settle(self, home, rows, *, listener=(), after=(), smoke_will_run=True, recorder=None):
        recorder = recorder or Recorder()
        lines = []
        with ExitStack() as stack:
            stack.enter_context(patch.object(smoke_gate, "native_rows", return_value=(rows, None)))
            stack.enter_context(patch.object(smoke_gate, "keycloak_listener_findings",
                                             return_value=list(listener)))
            findings = stack.enter_context(patch.object(smoke_gate, "stack_findings",
                                                        return_value=list(after)))
            code = settle_backend(home, smoke_will_run=smoke_will_run, say=lines.append,
                                  restart=recorder.restart, keycloak_run=recorder.keycloak_run,
                                  keycloak=FakeKeycloak())
        return code, recorder.events, lines, findings

    def test_a_current_backend_is_left_alone(self):
        with tempfile.TemporaryDirectory() as home:
            code, events, lines, _ = self._settle(home, [row("resource"), row("ui-main", "STALE")])
        self.assertEqual((0, [], []), (code, events, lines))

    def test_only_the_stale_microservices_restart(self):
        rows = [row("resource", "STALE"), row("user", "STALE"), row("artifact"),
                row("ui-main", "STALE"), row("bridge", "STALE", pid="!77"), row("worker", "STALE", "docker")]
        self.assertEqual(["resource", "user"], stale_microservices(rows))
        with tempfile.TemporaryDirectory() as home:
            code, events, _, findings = self._settle(home, rows)
        self.assertEqual(0, code)
        self.assertEqual([("restart", "resource", "user")], events)
        # The frontends are left out, since the reactor restarts them itself. The stale services
        # are judged only once they serve their jars.
        before, after = (call.kwargs["exclude"] for call in findings.call_args_list)
        self.assertEqual((*NativeWorker.FRONTENDS, "resource", "user"), before)
        self.assertEqual(NativeWorker.FRONTENDS, after)

    def test_a_backend_that_must_be_refused_is_refused_before_anything_restarts(self):
        after = ["resource was built from cedar-resource-server 00000000, not develop cccccccc"]
        with tempfile.TemporaryDirectory() as home:
            code, events, lines, _ = self._settle(home, [row("resource", "STALE"), row("user", "STALE")],
                                                  listener=["stale listener"], after=after)
        self.assertEqual(1, code)
        self.assertEqual([], events)
        self.assertTrue(any(after[0] in line for line in lines))

    def test_a_listener_finding_alone_is_repaired_rather_than_refused(self):
        with tempfile.TemporaryDirectory() as home:
            code, events, _, _ = self._settle(home, [row("resource")], listener=["stale listener"],
                                              after=["stale listener"])
        self.assertEqual(1, code)  # It outlasted the restart, so the built listener is itself old.
        self.assertEqual(("dev", "copy-keycloak-listener"), events[0])

    def test_a_stale_listener_restarts_keycloak_and_then_every_microservice(self):
        with tempfile.TemporaryDirectory() as home:
            code, events, _, _ = self._settle(home, [row("resource", "STALE"), row("user")],
                                              listener=["keycloak started before its jar was installed"])
        self.assertEqual(0, code)
        self.assertEqual([("dev", "copy-keycloak-listener"), ("native", "stop", "keycloak"),
                          ("native", "start", "keycloak"),
                          ("restart", *NativeWorker.MICROSERVICES)], events)

    def test_a_failed_keycloak_restart_stops_before_the_microservices(self):
        recorder = Recorder(keycloak_codes={("native", "start", "keycloak"): 3})
        with tempfile.TemporaryDirectory() as home:
            code, events, lines, _ = self._settle(home, [row("resource", "STALE")],
                                                  listener=["stale listener"], recorder=recorder)
        self.assertEqual(3, code)
        self.assertNotIn("restart", [event[0] for event in events])
        self.assertIn("Keycloak could not be restarted", lines[-1])

    def test_a_failed_restart_stops_the_reactor(self):
        with tempfile.TemporaryDirectory() as home:
            code, _, lines, _ = self._settle(home, [row("resource", "STALE")], recorder=Recorder(restart_code=2))
        self.assertEqual(2, code)
        self.assertIn("did not come back healthy", lines[-1])

    def test_what_no_restart_repairs_is_refused_at_once(self):
        after = ["user is down", "resource was built from cedar-resource-server 00000000, not develop cccccccc"]
        with tempfile.TemporaryDirectory() as home:
            code, events, lines, _ = self._settle(home, [row("resource"), row("user", health="down")], after=after)
        self.assertEqual(1, code)
        self.assertEqual([], events)
        self.assertTrue(any(after[1] in line for line in lines))
        self.assertIn("cedarcli build java", lines[-1])

    def test_a_warming_service_is_left_to_the_smoke_s_own_wait(self):
        with tempfile.TemporaryDirectory() as home:
            code, _, _, _ = self._settle(home, [row("user", health="starting")], after=["user is starting"])
        self.assertEqual(0, code)

    def test_a_reused_smoke_refuses_nothing_but_still_restarts_the_stale(self):
        with tempfile.TemporaryDirectory() as home:
            code, events, _, findings = self._settle(home, [row("resource", "STALE")],
                                                     after=["user is down"], smoke_will_run=False)
        self.assertEqual(0, code)
        self.assertEqual([("restart", "resource")], events)
        findings.assert_not_called()

    def test_a_stack_another_process_holds_is_not_restarted(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / LOCK
            path.parent.mkdir(parents=True)
            # A second open file description conflicts with the reactor's, as another process does.
            descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                os.pwrite(descriptor, b"PID 4242", 0)
                code, events, lines, _ = self._settle(home, [row("resource", "STALE")])
            finally:
                os.close(descriptor)
        self.assertEqual(1, code)
        self.assertEqual([], events)
        self.assertIn("stale microservices: resource", lines[-1])
        self.assertIn("PID 4242 is using the local stack", lines[-1])

    def test_an_unreadable_status_refuses_only_when_the_smoke_will_run(self):
        with tempfile.TemporaryDirectory() as home, \
                patch.object(smoke_gate, "native_rows", return_value=([], "cannot read native stack status")):
            lines = []
            self.assertEqual(1, settle_backend(home, smoke_will_run=True, say=lines.append))
            self.assertIn("cannot read native stack status", lines[0])
            self.assertEqual(0, settle_backend(home, smoke_will_run=False, say=lines.append))


class StackFindingsExcludeTest(unittest.TestCase):
    def test_excluded_rows_yield_no_findings(self):
        rows = [row("resource", "STALE"), row("ui-main", "STALE", health="down")]
        with tempfile.TemporaryDirectory() as home, ExitStack() as stack:
            stack.enter_context(patch.object(smoke_gate, "native_rows", return_value=(rows, None)))
            stack.enter_context(patch.object(smoke_gate, "source_currency_findings", return_value=[]))
            stack.enter_context(patch.object(smoke_gate, "keycloak_listener_findings", return_value=[]))
            everything = smoke_gate.stack_findings(home)
            backend = smoke_gate.stack_findings(home, exclude=NativeWorker.FRONTENDS)
        self.assertTrue(any(finding.startswith("ui-main") for finding in everything))
        self.assertEqual(["resource is stale: its process predates the code it should serve"], backend)


class ReactorPreflightTest(unittest.TestCase):
    def _run(self, home, code, **options):
        with ExitStack() as stack:
            stack.enter_context(patch.object(build.Util, "cedar_home", home))
            stack.enter_context(patch.object(build.BuildPlanner, "frontends"))
            stack.enter_context(patch.object(build, "_smoke_already_covers_clean_heads", return_value=False))
            settle = stack.enter_context(patch.object(backend_freshness, "settle_backend", return_value=code))
            tokens = stack.enter_context(patch.object(build, "require_design_token_adoption"))
            execute = stack.enter_context(patch.object(build, "execute_build",
                                                       side_effect=RuntimeError("built")))
            with self.assertRaises((typer.Exit, RuntimeError)) as raised:
                build.run_frontends(deploy=True, **options)
        return raised.exception, settle, tokens, execute

    def test_a_refused_backend_stops_the_reactor_before_any_build(self):
        with tempfile.TemporaryDirectory() as home:
            error, settle, tokens, execute = self._run(home, 1)
        self.assertIsInstance(error, typer.Exit)
        self.assertTrue(settle.call_args.kwargs["smoke_will_run"])
        tokens.assert_not_called()
        execute.assert_not_called()

    def test_a_settled_backend_lets_the_builds_run(self):
        with tempfile.TemporaryDirectory() as home:
            error, settle, _, execute = self._run(home, 0)
        self.assertEqual("built", str(error))
        settle.assert_called_once()
        execute.assert_called_once()

    def test_checks_alone_never_touch_the_backend(self):
        with tempfile.TemporaryDirectory() as home, ExitStack() as stack:
            stack.enter_context(patch.object(build.Util, "cedar_home", home))
            stack.enter_context(patch.object(build.BuildPlanner, "frontends"))
            stack.enter_context(patch.object(build, "require_design_token_adoption"))
            stack.enter_context(patch.object(build, "execute_build", side_effect=RuntimeError("built")))
            settle = stack.enter_context(patch.object(backend_freshness, "settle_backend"))
            with self.assertRaises(RuntimeError):
                build.run_frontends(deploy=False)
        settle.assert_not_called()


if __name__ == "__main__":
    unittest.main()
