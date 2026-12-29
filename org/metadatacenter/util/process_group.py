"""End a process together with the processes it started.

Each function expects a process launched with `start_new_session=True`, so that its process group
holds its descendants and nothing of the caller's.
"""
import os
import signal
import subprocess


def signal_group(process, signum):
    """Signal the group. macOS refuses one whose leader is a zombie, and a finished one is gone."""
    try:
        os.killpg(process.pid, signum)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def stop_group(process, *, grace=5):
    """Ask the group to end, then kill whatever is left of it once its leader ends or `grace` passes."""
    signal_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    signal_group(process, signal.SIGKILL)
    process.wait()
