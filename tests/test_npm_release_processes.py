"""Exercise actual process groups without running a release command."""
from concurrent.futures import ThreadPoolExecutor
import os
import sys
import time

import pytest

from org.metadatacenter.npm_release_support.errors import NpmReleaseCancelled, NpmReleaseError
from org.metadatacenter.npm_release_support.tools import Tools


def test_cancel_stops_captured_command_and_child_even_without_check(tmp_path):
    tools = Tools({}, capture_timeout=12)
    script = """sleep 15 & child=$!
echo $child > child
touch ready
while ! test -e proceed; do sleep .01; done
touch finished
wait
"""
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(tools.run, ["/bin/sh", "-c", script], tmp_path, check=False)
        deadline = time.monotonic() + 5
        while not (tmp_path / "ready").exists() and time.monotonic() < deadline:
            time.sleep(.01)
        tools.cancel()
        (tmp_path / "proceed").touch()
        with pytest.raises(NpmReleaseCancelled):
            future.result(timeout=3)
    assert not (tmp_path / "finished").exists()
    pid = int((tmp_path / "child").read_text())
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(.01)
    pytest.fail("the captured command left a child running")


@pytest.mark.parametrize("logged", [False, True])
def test_stalled_release_command_has_a_deadline(tmp_path, logged):
    tools = Tools({}, capture_timeout=.2, log_timeout=.2)
    command = [sys.executable, "-B", "-c", "import time; time.sleep(15)"]
    started = time.monotonic()
    with pytest.raises(NpmReleaseError, match="timed out"):
        if logged:
            tools.logged(command, tmp_path, tmp_path / "log", heartbeat_seconds=.05)
        else:
            tools.run(command, tmp_path)
    assert time.monotonic() - started < 5
    assert not tools._running


def test_captured_pipes_are_drained_separately(tmp_path):
    tools = Tools({})
    script = "import sys; print('x'*200000); print('y'*200000, file=sys.stderr); sys.exit(7)"
    result = tools.run([sys.executable, "-B", "-c", script], tmp_path, check=False)
    assert result.returncode == 7
    assert result.stdout == "x" * 200000 + "\n"
    assert result.stderr == "y" * 200000 + "\n"
