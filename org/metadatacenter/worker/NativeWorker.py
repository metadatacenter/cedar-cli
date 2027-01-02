from org.metadatacenter.util.InvocationContext import ContextAttribute, invocation_environment
from contextlib import nullcontext
import os
from pathlib import Path
import re
import shlex
import sys
from typing import Iterable

from rich.console import Console

from org.metadatacenter.util.Util import Util
from org.metadatacenter.util.local_stack_lock import local_stack
from org.metadatacenter.worker.ServerWorker import ServerWorker
from org.metadatacenter.worker.Worker import Worker


console = Console()


class NativeWorker(Worker):
    """Run the native application tier without owning a terminal application."""

    MICROSERVICES = (
        "group", "messaging", "repo", "resource", "artifact", "terminology",
        "user", "worker", "openview", "monitor", "bridge",
    )
    FRONTENDS = (
        "ui-main", "ui-workspace", "ui-designer", "ui-openview", "ui-content",
        "ui-monitoring", "ui-bridging",
    )

    # Recorded in the invocation's settings by the command an operator ran, and read by every
    # controller call beneath it, so `--refresh-dependencies` reaches a restart's own start of each
    # application without being threaded through every target in between, and ends with the command.
    refresh_stale_dependencies = ContextAttribute("settings.refresh_stale_dependencies")

    @staticmethod
    def lifecycle_lock(action=None, services=()):
        """Coordinate native mutations with deployment, smoke and capture in other processes.

        Aggregate commands and the reactor can already own this reentrant lock. Read-only
        controller calls do not take it, so health/status stay available while a holder works.
        """
        environment = invocation_environment()
        fd = environment.get("CEDAR_SEARCH_LOCK_FD") if action in {"stop", "start"} and services == ("worker",) else None
        return local_stack(Util.cedar_home or environment["CEDAR_HOME"], console.print,
                           inherited_fd=int(fd) if fd is not None else None)

    @staticmethod
    def controller_path() -> str:
        cedar_home = Util.cedar_home or invocation_environment()["CEDAR_HOME"]
        return os.path.join(cedar_home, "cedar-development", "ops", "runtime", "cedar-services.sh")

    @classmethod
    def required_tools(cls, services: Iterable[str] = (), environment: dict[str, str] | None = None) -> tuple[str, ...]:
        """Return only the toolchain entries needed to start the requested native services."""
        env = invocation_environment() if environment is None else environment
        selected = tuple(services)
        if env.get("CEDAR_PROFILE") == "server":
            return ("java",)
        if not selected:
            return ("java", "node", "npm-tools")
        has_frontend = any(name in cls.FRONTENDS for name in selected)
        has_microservice = any(name not in cls.FRONTENDS for name in selected)
        tools = []
        if has_microservice:
            tools.append("java")
        if has_frontend:
            tools.extend(("node", "npm-tools"))
        return tuple(tools)

    @classmethod
    def execute(cls, action: str, services: Iterable[str] = (), title: str = None,
                show_command: bool = True, echo_streams: bool = True,
                show_title: bool = True, refresh_dependencies: bool = False,
                ready_through_nginx: bool = False):
        services = tuple(services)
        if action in {'start', 'restart', 'run-one'}:
            from org.metadatacenter.release_support.toolchain import ToolchainResolver
            environment = invocation_environment()
            tools = cls.required_tools(services, environment)
            for note in ToolchainResolver(environment, tools=tools).resolve():
                console.print(f'Toolchain: {note}', markup=False)
        arguments = [cls.controller_path(), action, *services]
        command = " ".join(shlex.quote(argument) for argument in arguments)
        # Both decisions are carried in the script text rather than the environment. A subprocess
        # inherits the invocation's resolved profile, which is a snapshot taken before any command
        # runs, so setting os.environ in a callback would never reach the controller.
        if ready_through_nginx:
            command = f"CEDAR_FRONTEND_READY_ORIGIN=public {command}"
        if refresh_dependencies or cls.refresh_stale_dependencies:
            command = f"CEDAR_REFRESH_STALE_DEPENDENCIES=1 {command}"
        with cls.lifecycle_lock(action, services) if action in {'start', 'stop', 'restart', 'run-one'} else nullcontext():
            return Worker.execute_generic_shell_commands(
                [command], title=title or f"Native CEDAR: {action}",
                show_command=show_command, echo_streams=echo_streams,
                show_title=show_title)

    @classmethod
    def infrastructure_ports(cls) -> dict:
        """The infrastructure the controller manages, read from the controller's own list.

        Duplicating the names here would let the two drift, and the drift would show up as an
        infrastructure service nobody notices is missing.
        """
        try:
            text = Path(cls.controller_path()).read_text(encoding="utf-8")
        except OSError:
            return {}
        match = re.search(r"^INFRASTRUCTURE_PORTS=\((.*?)^\)", text, re.MULTILINE | re.DOTALL)
        if not match:
            return {}
        ports = {}
        for line in match.group(1).splitlines():
            entry = line.strip().strip('"')
            if not entry or entry.startswith("#"):
                continue
            name, _, port = entry.partition(" ")
            if name and port:
                ports[name] = port.strip()
        return ports

    @classmethod
    def infrastructure_gaps(cls):
        """Infrastructure ports with no listener, or None when the controller cannot say.

        An empty list means every managed port is already served, which is the state in which
        starting infrastructure again is not a no-op but a failure: Keycloak refuses a bound
        8080 and takes the whole start with it.
        """
        expected = cls.infrastructure_ports()
        if not expected:
            return None
        result = cls.execute(
            "running-infra", title="Reading native infrastructure",
            show_command=False, echo_streams=False, show_title=False)
        if result.returncode:
            return None
        listening = {line.split(" (", 1)[0].strip() for line in result if line.strip()}
        return [name for name in expected if name not in listening]

    @classmethod
    def start(cls, services: Iterable[str] = (), refresh_dependencies: bool = False):
        return cls.execute("start", services, "Starting native CEDAR services",
                           refresh_dependencies=refresh_dependencies)

    @classmethod
    def stop(cls, services: Iterable[str] = ()):
        return cls.execute("stop", services, "Stopping native CEDAR services")

    @classmethod
    def restart(cls, services: Iterable[str] = (), refresh_dependencies: bool = False,
                ready_through_nginx: bool = False):
        """Stops and starts the services, then waits until each serves.

        A frontend serves once its page and everything the page loads arrive. The controller asks
        each development server on its own port unless `ready_through_nginx` asks it to go through
        the origin a browser uses, which needs nginx up and its certificates current.
        """
        return cls.execute("restart", services, "Restarting native CEDAR services",
                           refresh_dependencies=refresh_dependencies,
                           ready_through_nginx=ready_through_nginx)

    @classmethod
    def status(cls):
        result = cls.execute(
            "status-tsv", title="Native CEDAR process status",
            show_command=False, echo_streams=False, show_title=False)
        if result.returncode:
            for line in result:
                print(line)
            return result
        ServerWorker.status(result)
        return result

    @classmethod
    def health_group(cls, group: str = None):
        """The services a health gate should judge, for a host that does not run all of them.

        The controller's health action selects every managed application when given no names, which
        makes the check unusable as a gate on a host that deliberately runs a subset: a staging or
        production application host serves the frontends as static trees from nginx and runs none of
        the seven `ui-*` dev servers, so an all-or-nothing health probe reports failure however
        healthy the backend is. Naming the group turns the answer back into a question about what
        this host actually runs.

        Infrastructure is not a group here because the controller's health action does not cover it;
        it judges the 22 managed applications only.
        """
        if group in (None, "all"):
            return ()
        if group == "microservices":
            return cls.MICROSERVICES
        if group == "frontends":
            return cls.FRONTENDS
        raise ValueError(f"Unknown service group: {group}")

    @classmethod
    def health(cls, group: str = None):
        services = cls.health_group(group)
        scope = group or "all"
        return cls.execute("health", services=services,
                           title=f"Checking native CEDAR health ({scope})")

    @classmethod
    def watch(cls):
        return cls.execute("watch", title="Watching native CEDAR process status")

    @classmethod
    def logs(cls, service: str, lines: int = 100, dropwizard: bool = False):
        """Hand the terminal to tail rather than relaying its output.

        Every other action here is relayed line by line through rich, which rewraps each line to
        the terminal width, strips the indentation a stack trace is made of, and keeps the whole
        stream in memory. A follow runs until it is interrupted and prints exactly those lines, so
        it replaces this process instead: the log arrives as it was written, nothing accumulates,
        the interrupt reaches tail directly, and tail's own status becomes the CLI's.
        """
        controller = cls.controller_path()
        arguments = [controller, "logs", service, "--lines", str(lines)]
        if dropwizard:
            arguments.append("--dropwizard")
        appender = "Dropwizard log" if dropwizard else "log"
        console.print(f"[yellow]Following native CEDAR {appender}: {service}[/yellow]")
        sys.stdout.flush()
        os.execve(controller, arguments, invocation_environment())
