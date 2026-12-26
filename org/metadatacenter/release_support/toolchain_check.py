"""What this host's toolchain is, against what toolchain.json declares.

Each entry is read the way the native stack uses it: the JDK, Node, Python, Maven and npm tools
from the environment the CLI's commands run in (after ToolchainResolver has put the declared
versions first on PATH), and each infrastructure server from the binary or installation the
native controller starts. A locked entry, the JDK and the servers, is one the CLI refuses to run
the native stack on when it differs; the others it provisions, so a difference there means
provisioning failed.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import urllib.request

from org.metadatacenter.release_support.toolchain_manifest import (
    TOOLCHAIN,
    Toolchain,
    version_at_least,
    version_matches,
)

# The image pins cedar-docker-build declares, by the server each one installs.
DOCKER_PIN_NAMES = {
    "MONGO_VERSION": "mongodb", "MYSQL_VERSION": "mysql", "NEO4J_VERSION": "neo4j",
    "REDIS_VERSION": "redis", "OPENSEARCH_VERSION": "opensearch", "KEYCLOAK_VERSION": "keycloak",
}
_SKIPPED_DIRECTORIES = {"node_modules", ".git", ".cedar", "dist", "target", ".angular", ".reactor", ".worktrees"}


@dataclass(frozen=True)
class ToolStatus:
    name: str
    declared: str
    found: str | None
    locked: bool
    where: str = ""
    minimum: bool = False
    verdict: bool | None = None
    kind: str = ""

    @property
    def kind_label(self) -> str:
        return self.kind or ("locked" if self.locked else "provisioned")

    @property
    def ok(self) -> bool:
        if self.verdict is not None:
            return self.verdict
        if self.minimum:
            return version_at_least(self.declared, self.found)
        return version_matches(self.declared, self.found)


def _run(args, environment) -> str:
    try:
        result = subprocess.run(args, env=environment, text=True, capture_output=True,
                                check=False, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return f"{result.stdout}\n{result.stderr}" if result.returncode == 0 else ""


def _search(pattern, text) -> str | None:
    match = re.search(pattern, text or "")
    return match.group(1) if match else None


def _jar_version(directory: Path, prefix: str) -> str | None:
    for jar in sorted(directory.glob(f"{prefix}*.jar")) if directory.is_dir() else ():
        version = _search(rf"^{re.escape(prefix)}(\d+(?:\.\d+)+)\.jar$", jar.name)
        if version:
            return version
    return None


def _opensearch_version(environment) -> tuple[str | None, str]:
    try:
        with urllib.request.urlopen("http://127.0.0.1:9200", timeout=3) as response:
            return json.load(response)["version"]["number"], "running on 9200"
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        pass
    launcher = shutil.which("opensearch", path=environment.get("PATH"))
    if launcher:
        root = Path(os.path.realpath(launcher)).parent.parent
        for lib in (root / "libexec" / "lib", root / "lib"):
            version = _jar_version(lib, "opensearch-")
            if version:
                return version, str(lib)
    return None, "no opensearch installation found"


def _walk(root: Path, name: str, depth: int = 4):
    """Files called name under root, skipping build output and dependency trees."""
    if depth < 0 or not root.is_dir():
        return
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.is_dir() and entry.name not in _SKIPPED_DIRECTORIES and not entry.is_symlink():
            yield from _walk(entry, name, depth - 1)
        elif entry.name == name and entry.is_file():
            yield entry


def playwright_lock_versions(cedar_home: Path) -> dict:
    """The Playwright each lockfile under CEDAR_HOME resolves, by lockfile relative to it."""
    versions = {}
    for lock in _walk(cedar_home, "package-lock.json"):
        try:
            packages = json.loads(lock.read_text()).get("packages") or {}
        except (OSError, ValueError, AttributeError):
            continue
        entry = packages.get("node_modules/playwright-core") or packages.get("node_modules/@playwright/test")
        if entry and entry.get("version"):
            versions[str(lock.relative_to(cedar_home))] = entry["version"]
    return versions


def playwright_image_references(cedar_home: Path) -> dict:
    """Each literal Playwright image a script under CEDAR_HOME names, by file relative to it."""
    found = {}
    pattern = re.compile(r"mcr\.microsoft\.com/playwright:(v[0-9][\w.-]*)")
    suffixes = (".sh", ".mjs", ".ts", ".yml")
    for repository in sorted(cedar_home.iterdir()) if cedar_home.is_dir() else ():
        if (not repository.is_dir() or repository.name.startswith(".")
                or repository.name in _SKIPPED_DIRECTORIES):
            continue
        for directory, directories, files in os.walk(repository, followlinks=False):
            # Prune before descent: filtering rglob's results still visits every
            # dependency/build directory, once for each filename pattern.
            directories[:] = sorted(name for name in directories if name not in _SKIPPED_DIRECTORIES)
            for name in sorted(files):
                if not name.endswith(suffixes):
                    continue
                path = Path(directory) / name
                try:
                    tags = set(pattern.findall(path.read_text(errors="ignore")))
                except OSError:
                    continue
                if tags:
                    found[str(path.relative_to(cedar_home))] = sorted(tags)
    return found


def docker_image_pins(cedar_home: Path, toolchain: Toolchain = TOOLCHAIN) -> dict:
    """The server versions cedar-docker-build's image pins declare, by server."""
    path = cedar_home / toolchain.docker_pins
    try:
        text = path.read_text()
    except OSError:
        return {}
    pins = {}
    for variable, value in re.findall(r"^export ([A-Z0-9_]+)=(\S+)", text, re.MULTILINE):
        if variable in DOCKER_PIN_NAMES:
            pins[DOCKER_PIN_NAMES[variable]] = value
    return pins


# These run the upstream engine directly, outside cedar-docker-build. A missing
# reference in a checked-out consumer must fail too, even when the host is current.
OPENSEARCH_CONSUMERS = (
    "cedar-microservice-libraries/.github/workflows/ci.yml",
    "cedar-resource-server/.github/workflows/ci.yml",
    "cedar-development/ops/checks/local-ci.json",
    "cedar-development/ops/e2e/rest-perf/large-store/compose.yml",
)


def opensearch_source_pins(read: Callable[[str], str | None], toolchain: Toolchain) -> list[ToolStatus]:
    """Compare declared inputs only. The caller selects a working tree or immutable Git objects."""
    version = toolchain.servers["opensearch"]
    expected = f"{version}@{toolchain.opensearch_digest}"
    rows = []
    for relative in OPENSEARCH_CONSUMERS:
        lines = (read(relative) or "").splitlines()
        refs = {ref for line in lines if not line.lstrip().startswith("#")
                for ref in re.findall(r"""opensearchproject/opensearch:([^\s'"\\]+)""", line)}
        ok = refs == {expected}
        rows.append(ToolStatus("opensearch-image", version, version if ok else ", ".join(sorted(refs)),
                               False, relative, verdict=ok, kind="checked"))
    formula = "cedar-development/ops/runtime/cedar-opensearch.rb"
    source = read(formula) or ""
    declared = re.findall(r'(?m)^\s*version "([^"]+)"', source)
    urls = re.findall(r'(?m)^\s*url "([^"]+)"', source)
    archive = f"/{version}/opensearch-min-{version}-linux-arm64.tar.gz"
    matches = declared == [version] and len(urls) == 1 and urls[0].endswith(archive)
    rows.append(ToolStatus("opensearch-formula", version, version if matches else "check version and URL",
                           False, formula, verdict=matches, kind="checked"))
    return rows


def opensearch_pins(home: Path, toolchain: Toolchain = TOOLCHAIN) -> list[ToolStatus]:
    def read(relative):
        try:
            return (home / relative).read_text()
        except OSError:
            return None

    # A workstation may have only a subset of the repositories, a release needs all inputs.
    return [row for row in opensearch_source_pins(read, toolchain)
            if (home / Path(row.where).parts[0]).is_dir()]


def python_lock_drift(lock: Path) -> list[str]:
    """Each package the running interpreter has at a version other than the lock names."""
    from importlib import metadata
    from packaging.markers import Marker
    drift = []
    for line in lock.read_text().splitlines():
        match = re.match(r"^([A-Za-z0-9_.-]+)==([^\s;\\]+)\s*(?:;\s*([^\\]+?))?\s*\\?$", line)
        if not match:
            continue
        name, version, marker = match.groups()
        if marker and not Marker(marker).evaluate():
            continue
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            installed = None
        if installed != version:
            drift.append(f"{name} {installed or 'missing'} (locks {version})")
    return drift


def _keycloak_version(home: Path) -> str | None:
    text = (home / "version.txt").read_text() if (home / "version.txt").is_file() else ""
    return _search(r"(\d+\.\d+\.\d+)", text) or _jar_version(
        home / "lib" / "lib" / "main", "org.keycloak.keycloak-core-")


def statuses(environment: dict, toolchain: Toolchain = TOOLCHAIN) -> list[ToolStatus]:
    cedar_home = Path(environment.get("CEDAR_HOME") or Path.home() / "CEDAR")
    neo4j_home = Path(environment.get("CEDAR_NEO4J_HOME") or cedar_home / "neo4j")
    keycloak_home = Path(environment.get("CEDAR_KEYCLOAK_HOME") or cedar_home / "keycloak")
    python = environment.get("CEDAR_PYTHON") or "python3"

    java = _search(r'version "(\d+)', _run(["java", "-version"], environment))
    node = _search(r"v(\d+\.\d+\.\d+)", _run(["node", "--version"], environment))
    python_found = _search(r"Python (\S+)", _run([python, "--version"], environment))
    maven = _search(r"Apache Maven (\S+)", _run(["mvn", "-v"], environment))
    java_path = shutil.which("java", path=environment.get("PATH")) or ""
    if java and java_path and not Path(os.path.realpath(java_path)).with_name("javac").is_file():
        java = f"{java} without javac"
    rows = [
        ToolStatus("java", str(toolchain.java_major), java, True, java_path,
                   verdict=False if java and "without" in java else None),
        ToolStatus("node", toolchain.node_version, node, False, shutil.which("node", path=environment.get("PATH")) or ""),
        ToolStatus("python", toolchain.python_version, python_found, False,
                   shutil.which(python, path=environment.get("PATH")) or python),
        ToolStatus("maven", toolchain.maven_version, maven, False, shutil.which("mvn", path=environment.get("PATH")) or ""),
    ]
    chrome = environment.get("CHROME_BIN") or ""
    rows.append(ToolStatus(
        "chrome", toolchain.chrome_version,
        _search(r"(\d+\.\d+\.\d+\.\d+)", _run([chrome, "--version"], environment)) if chrome else None,
        False, chrome or "CHROME_BIN not set"))
    for name, declared in toolchain.npm_tools.items():
        binary = shutil.which(name, path=environment.get("PATH"))
        found = None
        if binary:
            package = Path(os.path.realpath(binary)).parent.parent / "package.json"
            try:
                found = json.loads(package.read_text()).get("version")
            except (OSError, ValueError):
                found = None
        rows.append(ToolStatus(name, declared, found, False, binary or ""))

    locks = playwright_lock_versions(cedar_home)
    stray = {lock: version for lock, version in locks.items() if version != toolchain.playwright_version}
    rows.append(ToolStatus(
        "playwright", toolchain.playwright_version,
        toolchain.playwright_version if locks and not stray else
        (", ".join(f"{v} in {k}" for k, v in sorted(stray.items())) if stray else None),
        False, f"{len(locks)} lockfiles" if locks else "no lockfile resolves Playwright", kind="checked"))
    from org.metadatacenter.release_support.tool_provision import playwright_image_digest
    references = playwright_image_references(cedar_home)
    tag = toolchain.playwright_image.rsplit(":", 1)[1]
    wrong_tags = {path: tags for path, tags in references.items() if tags != [tag]}
    digest = playwright_image_digest(environment, toolchain.playwright_image)
    image_found = digest
    if wrong_tags:
        image_found = "; ".join(f"{path} names {', '.join(tags)}" for path, tags in sorted(wrong_tags.items()))
    rows.append(ToolStatus(
        "playwright-image", toolchain.playwright_image_digest[:19], (image_found or "not pulled")[:19]
        if not wrong_tags else image_found, False,
        f"{toolchain.playwright_image}; {len(references)} scripts name it",
        verdict=not wrong_tags and digest == toolchain.playwright_image_digest))
    desktop = _search(r"Docker Desktop (\d+\.\d+\.\d+[^\s(]*)",
                      _run(["docker", "version", "--format", "{{.Server.Platform.Name}}"], environment))
    rows.append(ToolStatus("docker-desktop", toolchain.docker_minimum_desktop, desktop, False,
                           "Docker Desktop", minimum=True, kind="minimum"))
    lock = Path(__file__).resolve().parents[3] / "requirements.lock"
    drift = python_lock_drift(lock) if lock.is_file() else ["requirements.lock is missing"]
    rows.append(ToolStatus("cli-python-packages", "requirements.lock",
                           "as locked" if not drift else "; ".join(drift), False, str(lock),
                           verdict=not drift, kind="checked"))

    opensearch, opensearch_where = _opensearch_version(environment)
    servers = {
        "mongodb": (_search(r"db version v(\S+)", _run(["mongod", "--version"], environment)),
                    shutil.which("mongod", path=environment.get("PATH")) or ""),
        "mysql": (_search(r"Ver (\d+\.\d+\.\d+)", _run(["mysqld", "--version"], environment)),
                  shutil.which("mysqld", path=environment.get("PATH")) or ""),
        "redis": (_search(r"v=(\S+)", _run(["redis-server", "--version"], environment)),
                  shutil.which("redis-server", path=environment.get("PATH")) or ""),
        "opensearch": (opensearch, opensearch_where),
        "neo4j": (_jar_version(neo4j_home / "lib", "neo4j-kernel-"), str(neo4j_home)),
        "keycloak": (_keycloak_version(keycloak_home), str(keycloak_home)),
    }
    for name, declared in toolchain.servers.items():
        found, where = servers[name]
        rows.append(ToolStatus(name, declared, found, True, where))
    rows.extend(opensearch_pins(cedar_home, toolchain))
    pins = docker_image_pins(cedar_home, toolchain)
    for name in toolchain.servers:
        declared = toolchain.image_version(name)
        reason = toolchain.docker_difference_reasons.get(name)
        rows.append(ToolStatus(f"image:{name}", declared, pins.get(name), False,
                               "intended difference, below" if reason else toolchain.docker_pins,
                               verdict=pins.get(name) == declared, kind="checked"))
    return rows


def locked_drift(rows: list[ToolStatus]) -> list[ToolStatus]:
    return [row for row in rows if row.locked and not row.ok]


def summary(rows: list[ToolStatus], *, servers_only: bool = False) -> str:
    """One line for `env status`.

    With servers_only it judges the locked servers alone: the JDK, Node, Python, Maven and npm tools
    are the shell's own until a CLI command resolves them, so their shell versions say nothing about
    what the CLI will use.
    """
    if servers_only:
        rows = [row for row in rows if row.locked and row.name != "java"]
    drift = [row for row in rows if not row.ok]
    if not drift:
        noun = "locked servers match" if servers_only else "declared versions present"
        return f"all {len(rows)} {noun}; cedarcli check toolchain shows every entry"
    names = ", ".join(f"{row.name} {row.found or 'missing'} (declares {row.declared})" for row in drift)
    return f"{len(drift)} of {len(rows)} differ: {names}; run cedarcli check toolchain"
