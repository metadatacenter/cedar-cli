"""CEDAR release toolchain."""
from __future__ import annotations
from pathlib import Path
import os
import platform
import re
import shutil
import subprocess
from org.metadatacenter.release_support.node_provision import NodeProvisionError, provision_node
from org.metadatacenter.release_support.policy import (
    LINUX_JVM_ROOT,
    NODE_24_CANDIDATE_DIRECTORIES,
    REQUIRED_JAVA_MAJOR,
    REQUIRED_NODE_VERSION,
)
from org.metadatacenter.release_support.toolchain_manifest import TOOLCHAIN, version_matches

# What a release resolves, and what the workstation commands (build, native, local CI) add to it.
RELEASE_TOOLS = ("java", "node")
WORKSTATION_TOOLS = ("java", "node", "python", "maven", "npm-tools", "chrome", "playwright-image")
MACOS_DOCKER_APPLICATION_BIN = "/Applications/Docker.app/Contents/Resources/bin"


def docker_candidate_directories(environment: dict, *, system: str | None = None) -> tuple[str, ...]:
    """Standard macOS directories where Docker Desktop installs the `docker` CLI."""
    if (system or platform.system()) != "Darwin":
        return ()
    candidates = []
    home = environment.get("HOME")
    if home:
        candidates.append(str(Path(home) / ".docker" / "bin"))
    candidates.append(MACOS_DOCKER_APPLICATION_BIN)
    return tuple(candidates)


def ensure_docker_on_path(environment: dict, *, system: str | None = None, exists=None) -> str | None:
    """Append a standard macOS Docker Desktop bin directory when `docker` is missing from PATH."""
    if shutil.which("docker", path=environment.get("PATH", "")) is not None:
        return None
    check = exists or (lambda path: Path(path).is_file())
    for directory in docker_candidate_directories(environment, system=system):
        if not check(str(Path(directory) / "docker")):
            continue
        current = environment.get("PATH", "")
        entries = [entry for entry in current.split(os.pathsep) if entry]
        if directory not in entries:
            entries.append(directory)
            environment["PATH"] = os.pathsep.join(entries)
        return directory
    return None


def java_remediation() -> str:
    """Advice an operator is meant to be able to run, so it has to suit the host giving it.

    macOS resolves a JDK through java_home. A Linux release host has no such tool, so name the
    location the CLI itself searches instead of a command that cannot work there.
    """
    if platform.system() == "Darwin":
        return f"export JAVA_HOME=$(/usr/libexec/java_home -v {REQUIRED_JAVA_MAJOR})"
    return (f"export JAVA_HOME to a JDK {REQUIRED_JAVA_MAJOR}, which on this host is usually one of "
            f"{LINUX_JVM_ROOT}/java-{REQUIRED_JAVA_MAJOR}-*")


def node_24_remediation() -> str:
    """The one line that puts the release's Node first on PATH, phrased for the host giving it."""
    wanted = REQUIRED_NODE_VERSION.removeprefix("v")
    if platform.system() == "Darwin":
        return f'export PATH="{NODE_24_CANDIDATE_DIRECTORIES[0]}:$PATH"'
    return f"put a Node {wanted} bin directory first on PATH, for example with nvm use {wanted}"


class ToolchainResolver:
    """Put the release's Java and Node first on PATH when the shell offers other versions.

    A developer shell pins whatever the day's work needs, and a release needs Java 21 and Node
    24.24.0 exactly. The runbook tells the operator to export both before starting; the CLI can
    follow those two instructions itself. When no installed Node is that version, it provisions
    the one nodejs.org publishes under ``$CEDAR_HOME/.cedar/toolchains``. It changes only the
    environment it is given, which for a command is its invocation and children, says what it
    substituted, and leaves the toolchain check to refuse whatever it could not find.

    The workstation commands ask for WORKSTATION_TOOLS, which adds the Python that runs the CLI's
    helper scripts, Maven, the npm tools the native stack runs from PATH, and the Chrome for Testing
    build browser unit tests launch through CHROME_BIN, each at the version
    toolchain.json declares and each provisioned under the same directory when the host lacks it.
    """

    def __init__(self, environment, *, command_runner=None, system=None, exists=None, jvms=None,
                 provision=None, tools=RELEASE_TOOLS, provision_python=None,
                 provision_maven=None, provision_npm_tools=None, provision_chrome=None,
                 provision_playwright_image=None):
        self.environment = environment
        self.tools = tuple(tools)
        if None in (provision_python, provision_maven, provision_npm_tools, provision_chrome):
            from org.metadatacenter.release_support import tool_provision
            provision_python = provision_python or tool_provision.provision_python
            provision_maven = provision_maven or tool_provision.provision_maven
            provision_npm_tools = provision_npm_tools or tool_provision.provision_npm_tools
            provision_chrome = provision_chrome or tool_provision.provision_chrome
        self.provision_chrome = provision_chrome
        if provision_playwright_image is None:
            from org.metadatacenter.release_support import tool_provision
            provision_playwright_image = tool_provision.provision_playwright_image
        self.provision_playwright_image = provision_playwright_image
        self.provision_python = provision_python
        self.provision_maven = provision_maven
        self.provision_npm_tools = provision_npm_tools
        self.command_runner = command_runner or subprocess.run
        self.system = system or platform.system()
        self.exists = exists or (lambda path: Path(path).is_file())
        self.jvms = jvms or (lambda: sorted(
            str(path) for path in Path(LINUX_JVM_ROOT).glob(f"*{REQUIRED_JAVA_MAJOR}*")))
        self.provision = provision or provision_node

    def _capture(self, args: list[str]) -> tuple[int, str, str]:
        try:
            result = self.command_runner(
                args, env=self.environment, text=True, capture_output=True, check=False)
        except OSError as error:
            return 127, "", str(error)
        return result.returncode, (result.stdout or "").strip(), (result.stderr or "").strip()

    @staticmethod
    def _java_major(version_output: str) -> int | None:
        match = re.search(r'version "(\d+)', version_output)
        return int(match.group(1)) if match else None

    def _prepend_path(self, directory: str) -> None:
        current = self.environment.get("PATH", "")
        self.environment["PATH"] = f"{directory}{os.pathsep}{current}" if current else directory

    def _append_path(self, directory: str) -> None:
        current = self.environment.get("PATH", "")
        entries = [entry for entry in current.split(os.pathsep) if entry]
        if directory not in entries:
            entries.append(directory)
            self.environment["PATH"] = os.pathsep.join(entries)

    def resolve(self) -> list[str]:
        """Substitute what the release needs and report each substitution in one line."""
        steps = {
            "java": self._resolve_java,
            "node": self._resolve_node,
            "python": self._resolve_python,
            "maven": self._resolve_maven,
            "npm-tools": self._resolve_npm_tools,
            "chrome": self._resolve_chrome,
            "playwright-image": self._resolve_playwright_image,
        }
        notes = []
        for tool in self.tools:
            notes.extend(steps[tool]())
        return notes

    def _resolve_python(self) -> list[str]:
        """The declared Python as ``python3`` and in CEDAR_PYTHON, for the CLI's helper scripts."""
        wanted = TOOLCHAIN.python_version
        code, output, error = self._capture(["python3", "--version"])
        found = (output or error).removeprefix("Python ").strip() if code == 0 else None
        if version_matches(wanted, found):
            self.environment.setdefault("CEDAR_PYTHON", "python3")
            return []
        return self._provisioned(
            f"Python {wanted}", lambda home: self.provision_python(home, dict(self.environment)),
            f"Python {found}" if found else "no working python3",
            after=lambda directory: self.environment.__setitem__(
                "CEDAR_PYTHON", str(Path(directory) / "python3")))

    def _resolve_maven(self) -> list[str]:
        wanted = TOOLCHAIN.maven_version
        code, output, _ = self._capture(["mvn", "-v"])
        match = re.search(r"Apache Maven (\S+)", output) if code == 0 else None
        found = match.group(1) if match else None
        if version_matches(wanted, found):
            return []
        return self._provisioned(
            f"Maven {wanted}", self.provision_maven,
            f"Maven {found}" if found else "no working mvn", source="from Apache")

    def _resolve_npm_tools(self) -> list[str]:
        wanted = ", ".join(f"{name} {version}" for name, version in TOOLCHAIN.npm_tools.items())
        return self._provisioned(
            wanted, lambda home: self.provision_npm_tools(home, dict(self.environment)),
            None, quiet_when_present=True)

    def _resolve_chrome(self) -> list[str]:
        """The declared Chrome for Testing as CHROME_BIN, which Karma and similar launchers read."""
        home = self.environment.get("CEDAR_HOME")
        if not home:
            return []
        wanted = f"Chrome for Testing {TOOLCHAIN.chrome_version}"
        try:
            binary = str(self.provision_chrome(home))
        except Exception as error:  # a provisioner reports its own reason; any failure is a note
            return [f"{wanted} could not be provisioned: {error}"]
        offered = self.environment.get("CHROME_BIN")
        self.environment["CHROME_BIN"] = binary
        if offered and offered != binary:
            return [f"{wanted} from {binary} as CHROME_BIN; the shell offered {offered}"]
        return []

    def _resolve_playwright_image(self) -> list[str]:
        """Hold the local Playwright image tag to the pinned digest, when Docker is here at all.

        A host without Docker runs no container tests, so its absence is not worth a note here;
        `cedarcli check toolchain` still reports it. On macOS, Docker Desktop puts its CLI directory
        on PATH only in login shells, so non-interactive sessions fall back to the standard Docker
        Desktop CLI directories before concluding Docker is absent.
        """
        notes = []
        code, _, _ = self._capture(["docker", "version", "--format", "{{.Server.Version}}"])
        if code != 0 and shutil.which("docker", path=self.environment.get("PATH", "")) is None:
            for directory in docker_candidate_directories(self.environment, system=self.system):
                binary = str(Path(directory) / "docker")
                if not self.exists(binary):
                    continue
                candidate_code, _, _ = self._capture(
                    [binary, "version", "--format", "{{.Server.Version}}"])
                if candidate_code == 0:
                    self._append_path(directory)
                    notes.append(f"Docker from {directory}; the shell offered no docker on PATH")
                    code = 0
                    break
        if code != 0:
            return notes
        try:
            self.provision_playwright_image(dict(self.environment))
        except Exception as error:  # a provisioner reports its own reason; any failure is a note
            notes.append(f"Playwright image {TOOLCHAIN.playwright_image} could not be held to "
                         f"{TOOLCHAIN.playwright_image_digest}: {error}")
        return notes

    def _provisioned(self, label, provision, offered, *, after=None, source=None,
                     quiet_when_present=False) -> list[str]:
        """Put a provisioned tool's directory first on PATH and say so in one line."""
        home = self.environment.get("CEDAR_HOME")
        if not home:
            return []
        try:
            directory = str(provision(home))
        except Exception as error:  # a provisioner reports its own reason; any failure is a note
            return [f"{label} could not be provisioned: {error}"]
        self._prepend_path(directory)
        if after:
            after(directory)
        if quiet_when_present:
            return []
        where = f"{directory}, which the CLI provisions{' ' + source if source else ''}"
        return [f"{label} from {where}; the shell offered {offered}"]

    def _resolve_java(self) -> list[str]:
        code, _, stderr = self._capture(["java", "-version"])
        major = self._java_major(stderr) if code == 0 else None
        compiles = self._has_compiler(shutil.which("java", path=self.environment.get("PATH")))
        if major == REQUIRED_JAVA_MAJOR and compiles:
            return []
        home = self._java_home()
        if not home:
            return []
        self.environment["JAVA_HOME"] = home
        self._prepend_path(str(Path(home) / "bin"))
        offered = f"Java {major}{'' if compiles else ' without a compiler'}" if major else "no working java"
        return [f"Java {REQUIRED_JAVA_MAJOR} from {home}; the shell offered {offered}"]

    def _has_compiler(self, java: str | None) -> bool:
        """Whether a java belongs to a JDK. One that cannot be located is given the benefit of it."""
        return java is None or self.exists(str(Path(os.path.realpath(java)).with_name("javac")))

    def _java_home(self) -> str | None:
        if self.system == "Darwin":
            code, home, _ = self._capture(
                ["/usr/libexec/java_home", "-v", str(REQUIRED_JAVA_MAJOR)])
            candidates = [home] if code == 0 and home else []
        else:
            candidates = list(self.jvms())
        for candidate in candidates:
            java = str(Path(candidate) / "bin" / "java")
            if not self.exists(java) or not self._has_compiler(java):
                continue
            code, _, stderr = self._capture([java, "-version"])
            if code == 0 and self._java_major(stderr) == REQUIRED_JAVA_MAJOR:
                return candidate
        return None

    def _resolve_node(self) -> list[str]:
        code, version, _ = self._capture(["node", "--version"])
        if code == 0 and version == REQUIRED_NODE_VERSION:
            return []
        for directory in NODE_24_CANDIDATE_DIRECTORIES:
            binary = str(Path(directory) / "node")
            if not self.exists(binary):
                continue
            candidate_code, candidate_version, _ = self._capture([binary, "--version"])
            if candidate_code == 0 and candidate_version == REQUIRED_NODE_VERSION:
                self._prepend_path(directory)
                offered = f"Node {version}" if code == 0 and version else "no working node"
                return [f"Node {REQUIRED_NODE_VERSION} from {directory}; the shell offered {offered}"]
        return self._provision_node(version if code == 0 else None)

    def _provision_node(self, offered_version: str | None) -> list[str]:
        """The release's Node from ``$CEDAR_HOME/.cedar/toolchains``, downloaded when absent."""
        home = self.environment.get("CEDAR_HOME")
        if not home:
            return []
        try:
            directory = str(self.provision(home))
        except NodeProvisionError as error:
            return [f"Node {REQUIRED_NODE_VERSION} could not be provisioned: {error}"]
        code, version, _ = self._capture([str(Path(directory) / "node"), "--version"])
        if code != 0 or version != REQUIRED_NODE_VERSION:
            return [f"Node {REQUIRED_NODE_VERSION} could not be provisioned: {directory} reports "
                    f"{version or 'no version'}"]
        self._prepend_path(directory)
        offered = f"Node {offered_version}" if offered_version else "no working node"
        return [f"Node {REQUIRED_NODE_VERSION} from {directory}, which the CLI provisions from "
                f"nodejs.org; the shell offered {offered}"]
