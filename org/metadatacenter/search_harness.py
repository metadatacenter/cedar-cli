"""Standalone search acceptance matrices; default invocation is an offline plan."""
import contextlib
from pathlib import Path
import subprocess
import uuid

from org.metadatacenter.util.InvocationContext import invocation_environment
from org.metadatacenter.util.local_stack_lock import local_stack
from org.metadatacenter.util.Util import Util


def run_search(*, plan=False, check=False, validate=False, live=False,
               isolated=False, maintenance=False, tier="rest", report=None, workers=4):
    if tier not in ("rest", "journey", "all"):
        raise ValueError("tier must be rest, journey or all")
    if sum((plan, check, validate, live)) > 1:
        raise ValueError("Choose one of --plan, --check, --validate or --live")
    if maintenance and (check or validate or tier == "journey"):
        raise ValueError("Maintenance requires a REST/all live run or plan")
    if type(workers) is not int or not 1 <= workers <= 4:
        raise ValueError("workers must be an integer from 1 to 4")
    home = Path(Util.cedar_home).resolve()
    root = home / "cedar-development/ops/e2e"
    command = ["node", str(root / "rest/search/runner.mjs"), f"--tier={tier}", f"--workers={workers}"]
    environment = dict(invocation_environment())
    if live:
        command.append("--live")
        if report is None:
            report = home / ".cedar/reports/search" / f"{uuid.uuid4()}.json"
    elif check:
        command.append("--check")
    elif validate:
        command.append("--validate")
    else:
        command.append("--plan")
    if isolated:
        command.append("--isolated")
    if maintenance:
        command.append("--maintenance")
    if report is not None:
        report = Path(report)
        if not report.is_absolute():
            report = Path(environment.get("CEDAR_CLI_CALLER_DIR", Path.cwd())) / report
        command.append(f"--report={report.resolve()}")
    # A live run writes artifacts to the stack and a maintenance run stops its worker, so neither can
    # share the stack with a build, a smoke or a restart.
    with local_stack(home) if live else contextlib.nullcontext() as lock_fd:
        # The maintenance runner calls back into cedarcli to stop and restore the worker.
        # Give just that runner the existing lock, without opening a gap for other callers.
        if live and maintenance:
            environment["CEDAR_SEARCH_LOCK_FD"] = str(lock_fd)
            return subprocess.run(command, cwd=root, env=environment, pass_fds=(lock_fd,)).returncode
        return subprocess.run(command, cwd=root, env=environment).returncode
