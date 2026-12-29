import copy
import hashlib
import io
import json
import os
import subprocess
import tarfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
import typer

from org.metadatacenter import start
from org.metadatacenter.release_support import policy, toolchain_check, tool_provision
from org.metadatacenter.release_support.toolchain import (
    RELEASE_TOOLS,
    WORKSTATION_TOOLS,
    ToolchainResolver,
)
from org.metadatacenter.release_support.toolchain_manifest import (
    MANIFEST_PATH,
    NPM_TOOLS_DIRECTORY,
    TOOLCHAIN,
    ToolchainManifestError,
    parse,
    version_at_least,
    version_matches,
)


def manifest_data():
    return json.loads(MANIFEST_PATH.read_text())


def answers(mapping):
    """A command runner that answers each command's first word, and fails anything else."""
    def run(args, **_kwargs):
        stdout = mapping.get(args[0])
        return subprocess.CompletedProcess(args, 0 if stdout is not None else 127, stdout or "", "")
    return run


# The manifest is the one place a version is written.

def test_policy_reads_node_and_java_from_the_manifest():
    assert policy.REQUIRED_NODE_VERSION == f"v{TOOLCHAIN.node_version}"
    assert policy.REQUIRED_JAVA_MAJOR == TOOLCHAIN.java_major
    assert policy.REQUIRED_NODE_ARCHIVE_SHA256 == TOOLCHAIN.node_sha256
    assert policy.NODE_DIST_URL == TOOLCHAIN.node_dist


def test_the_npm_tools_lockfile_installs_the_declared_versions():
    package = json.loads((NPM_TOOLS_DIRECTORY / "package.json").read_text())
    lock = json.loads((NPM_TOOLS_DIRECTORY / "package-lock.json").read_text())
    assert package["dependencies"] == TOOLCHAIN.npm_tools
    for name, version in TOOLCHAIN.npm_tools.items():
        assert lock["packages"][f"node_modules/{name}"]["version"] == version
        assert lock["packages"][""]["dependencies"][name] == version


def test_the_maven_archive_matches_the_declared_version():
    assert f"/{TOOLCHAIN.maven_version}/" in TOOLCHAIN.maven_url
    assert TOOLCHAIN.maven_url.endswith(f"apache-maven-{TOOLCHAIN.maven_version}-bin.tar.gz")


@pytest.mark.parametrize("declared, found, expected", [
    ("8.4", "8.4.13", True),
    ("3.14", "3.14.10", True),
    ("7.2.7", "7.2.7", True),
    ("7.2.7", "7.2.8", False),
    ("3.14", "3.15.2", False),
    ("17", "17", True),
    ("8.4", None, False),
    ("3.14", "3.14.0rc1", False),
    ("8.0.40", "v8.0.40", True),
    ("5.26.35", "5.26.35-beta.2", False),
    ("7.2.17", "7.2.17 (homebrew)", True),
    ("8.4", "unknown", False),
])
def test_a_declared_version_matches_by_leading_parts(declared, found, expected):
    assert version_matches(declared, found) is expected


@pytest.mark.parametrize("found, expected", [
    ("4.93.0", True), ("4.93.0-beta.1", False), ("4.94.0-beta.1", True), ("4.92.9", False),
    ("5", True), ("4.93", True), (None, False), ("none", False)])
def test_a_prerelease_of_the_minimum_is_older_than_the_minimum(found, expected):
    assert version_at_least("4.93.0", found) is expected


@pytest.mark.parametrize("change, message", [
    (lambda d: d["dockerImages"].update(opensearchDigest="abc"), "dockerImages.opensearchDigest"),
    (lambda d: d["maven"].update(sha512="abc"), "maven.sha512"),
    (lambda d: d["servers"].pop("redis"), "servers lacks redis"),
    (lambda d: d["python"].update(version="latest"), "python.version"),
    (lambda d: d["node"]["sha256"].update({"darwin-arm64": "zz"}), "node.sha256"),
    (lambda d: d.pop("java"), "lacks"),
])
def test_a_malformed_manifest_is_refused(change, message):
    data = copy.deepcopy(manifest_data())
    change(data)
    with pytest.raises(ToolchainManifestError, match=message):
        parse(data)


# The resolver puts the declared tools first on PATH for workstation commands only.

def resolver(environment, shell, **kwargs):
    return ToolchainResolver(environment, command_runner=answers(shell), system="Darwin",
                             exists=lambda _path: True, **kwargs)


def test_a_release_resolves_java_and_node_alone():
    assert RELEASE_TOOLS == ("java", "node")
    provisioned = []
    environment = {"PATH": "/usr/bin", "CEDAR_HOME": "/home"}
    notes = resolver(environment, {"java": "", "node": policy.REQUIRED_NODE_VERSION},
                     provision_python=lambda *a: provisioned.append("python"),
                     provision_maven=lambda *a: provisioned.append("maven"),
                     provision_npm_tools=lambda *a: provisioned.append("npm")).resolve()
    assert provisioned == []
    assert "CEDAR_PYTHON" not in environment
    assert all("Python" not in note and "Maven" not in note for note in notes)


def test_another_python_is_replaced_by_the_declared_one(tmp_path):
    shims = tmp_path / "python" / "bin"
    environment = {"PATH": "/usr/bin", "CEDAR_HOME": str(tmp_path)}
    notes = resolver(environment, {"python3": "Python 3.15.2"},
                     tools=("python",), provision_python=lambda home, env: shims)._resolve_python()
    assert environment["PATH"].split(os.pathsep)[0] == str(shims)
    assert environment["CEDAR_PYTHON"] == str(shims / "python3")
    assert f"Python {TOOLCHAIN.python_version} from {shims}" in notes[0]
    assert "the shell offered Python 3.15.2" in notes[0]


def test_the_declared_python_is_left_alone():
    def never(*_args):
        raise AssertionError("provisioned although the shell offered the declared Python")
    environment = {"PATH": "/usr/bin", "CEDAR_HOME": "/home"}
    found = f"Python {TOOLCHAIN.python_version}.9"
    assert resolver(environment, {"python3": found}, provision_python=never)._resolve_python() == []
    assert environment == {"PATH": "/usr/bin", "CEDAR_HOME": "/home", "CEDAR_PYTHON": "python3"}


def test_another_maven_is_replaced_by_the_provisioned_one(tmp_path):
    directory = tmp_path / f"apache-maven-{TOOLCHAIN.maven_version}" / "bin"
    environment = {"PATH": "/usr/bin", "CEDAR_HOME": str(tmp_path)}
    notes = resolver(environment, {"mvn": "Apache Maven 3.10.2 (abc)"},
                     provision_maven=lambda home: directory)._resolve_maven()
    assert environment["PATH"].startswith(f"{directory}{os.pathsep}")
    assert "provisions from Apache; the shell offered Maven 3.10.2" in notes[0]


def test_the_declared_maven_is_left_alone():
    environment = {"PATH": "/usr/bin", "CEDAR_HOME": "/home"}
    shell = {"mvn": f"Apache Maven {TOOLCHAIN.maven_version} (abc)"}
    assert resolver(environment, shell, provision_maven=lambda home: 1 / 0)._resolve_maven() == []
    assert environment["PATH"] == "/usr/bin"


def test_the_npm_tools_go_first_on_path_without_a_note(tmp_path):
    tools = tmp_path / "npm-tools" / "node_modules" / ".bin"
    environment = {"PATH": "/usr/bin", "CEDAR_HOME": str(tmp_path)}
    notes = resolver(environment, {}, provision_npm_tools=lambda home, env: tools)._resolve_npm_tools()
    assert notes == []
    assert environment["PATH"].startswith(f"{tools}{os.pathsep}")


def test_a_failed_provision_is_a_note_and_leaves_path_alone():
    def refuse(*_args):
        raise tool_provision.ToolProvisionError("network is unreachable")
    environment = {"PATH": "/usr/bin", "CEDAR_HOME": "/home"}
    notes = resolver(environment, {"mvn": "Apache Maven 3.10.2"}, provision_maven=refuse)._resolve_maven()
    assert notes == [f"Maven {TOOLCHAIN.maven_version} could not be provisioned: network is unreachable"]
    assert environment["PATH"] == "/usr/bin"


def test_workstation_commands_resolve_every_provisioned_tool():
    assert WORKSTATION_TOOLS == ("java", "node", "python", "maven", "npm-tools", "chrome", "playwright-image")


def test_macos_docker_candidate_is_appended_to_path_when_shell_omits_it(tmp_path):
    empty_bin = str(tmp_path / "empty-bin")
    docker_bin = tmp_path / ".docker" / "bin"
    docker_binary = str(docker_bin / "docker")
    provisioned = []

    def run(args, env, **_kwargs):
        if args[0] == "docker":
            return subprocess.CompletedProcess(args, 127, "", "docker: not found")
        if args[0] == docker_binary:
            return subprocess.CompletedProcess(args, 0, "29.10.2\n", "")
        return subprocess.CompletedProcess(args, 1, "", "")

    environment = {"PATH": empty_bin, "HOME": str(tmp_path), "CEDAR_HOME": str(tmp_path)}
    notes = ToolchainResolver(
        environment,
        command_runner=run,
        system="Darwin",
        exists=lambda path: path == docker_binary,
        provision_playwright_image=lambda env: provisioned.append(env["PATH"]),
    )._resolve_playwright_image()

    assert environment["PATH"] == f"{empty_bin}{os.pathsep}{docker_bin}"
    assert notes == [f"Docker from {docker_bin}; the shell offered no docker on PATH"]
    assert provisioned == [environment["PATH"]]


def test_macos_docker_falls_back_to_docker_app_when_home_symlink_is_absent(tmp_path):
    empty_bin = str(tmp_path / "empty-bin")
    app_bin = "/Applications/Docker.app/Contents/Resources/bin"
    app_binary = f"{app_bin}/docker"
    provisioned = []

    def run(args, env, **_kwargs):
        if args[0] == app_binary:
            return subprocess.CompletedProcess(args, 0, "29.10.2\n", "")
        return subprocess.CompletedProcess(args, 127, "", "not found")

    environment = {"PATH": empty_bin, "HOME": str(tmp_path), "CEDAR_HOME": str(tmp_path)}
    notes = ToolchainResolver(
        environment,
        command_runner=run,
        system="Darwin",
        exists=lambda path: path == app_binary,
        provision_playwright_image=lambda env: provisioned.append(env["PATH"]),
    )._resolve_playwright_image()

    assert environment["PATH"] == f"{empty_bin}{os.pathsep}{app_bin}"
    assert notes == [f"Docker from {app_bin}; the shell offered no docker on PATH"]
    assert provisioned == [environment["PATH"]]


def test_linux_does_not_probe_macos_docker_directories(tmp_path):
    empty_bin = str(tmp_path / "empty-bin")
    called = []

    def run(args, env, **_kwargs):
        called.append(args[0])
        return subprocess.CompletedProcess(args, 127, "", "not found")

    environment = {"PATH": empty_bin, "HOME": str(tmp_path), "CEDAR_HOME": str(tmp_path)}
    notes = ToolchainResolver(
        environment,
        command_runner=run,
        system="Linux",
        exists=lambda _path: True,
        provision_playwright_image=lambda _env: (_ for _ in ()).throw(AssertionError("should not provision")),
    )._resolve_playwright_image()

    assert called == ["docker"]
    assert environment["PATH"] == empty_bin
    assert notes == []


def test_ensure_docker_on_path_appends_macos_candidate_only_when_missing(tmp_path):
    from org.metadatacenter.release_support.toolchain import ensure_docker_on_path

    empty_bin = str(tmp_path / "empty-bin")
    docker_bin = tmp_path / ".docker" / "bin"
    docker_binary = str(docker_bin / "docker")
    env = {"PATH": empty_bin, "HOME": str(tmp_path)}
    assert ensure_docker_on_path(env, system="Darwin", exists=lambda p: p == docker_binary) == str(docker_bin)
    assert env["PATH"] == f"{empty_bin}{os.pathsep}{docker_bin}"

    linux_env = {"PATH": empty_bin, "HOME": str(tmp_path)}
    assert ensure_docker_on_path(linux_env, system="Linux", exists=lambda _p: True) is None
    assert linux_env["PATH"] == empty_bin


# Provisioning checks what it downloads before anything is used.

def maven_archive(path: Path, version: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        body = b"#!/bin/sh\necho Apache Maven %s\n" % version.encode()
        info = tarfile.TarInfo(f"apache-maven-{version}/bin/mvn")
        info.size, info.mode = len(body), 0o755
        tar.addfile(info, io.BytesIO(body))
    data = buffer.getvalue()
    path.write_bytes(data)
    return data


def test_maven_is_unpacked_only_when_its_checksum_matches(tmp_path):
    source = tmp_path / "archive.tar.gz"
    data = maven_archive(source, "9.9.9")
    toolchain = replace(TOOLCHAIN, maven_version="9.9.9", maven_sha512=hashlib.sha512(data).hexdigest())
    fetch = lambda _url, destination: destination.write_bytes(source.read_bytes())

    directory = tool_provision.provision_maven(tmp_path / "home", toolchain=toolchain, fetch=fetch)

    assert (directory / "mvn").is_file()
    assert directory == tmp_path / "home" / ".cedar" / "toolchains" / "apache-maven-9.9.9" / "bin"


def test_a_maven_archive_with_another_checksum_is_refused(tmp_path):
    source = tmp_path / "archive.tar.gz"
    maven_archive(source, "9.9.9")
    toolchain = replace(TOOLCHAIN, maven_version="9.9.9", maven_sha512="0" * 128)
    fetch = lambda _url, destination: destination.write_bytes(source.read_bytes())

    with pytest.raises(tool_provision.ToolProvisionError, match="nothing was unpacked"):
        tool_provision.provision_maven(tmp_path / "home", toolchain=toolchain, fetch=fetch)
    assert not (tmp_path / "home" / ".cedar" / "toolchains" / "apache-maven-9.9.9").exists()


def test_python_shims_point_at_an_installed_interpreter(tmp_path):
    version = TOOLCHAIN.python_version
    interpreter = tool_provision.python_candidates(version)[0]
    shims = tool_provision.provision_python(tmp_path, {}, exists=lambda path: path == interpreter)
    assert os.readlink(shims / "python3") == interpreter
    assert os.readlink(shims / "python") == interpreter


class Uv:
    """A stand-in for uv that holds a managed Python once one is installed."""

    def __init__(self, managed, installed=False):
        self.managed, self.installed, self.calls = managed, installed, []

    def __call__(self, command, env, **_kwargs):
        self.calls.append(command[2])
        assert env["UV_PYTHON_PREFERENCE"] == "only-managed"
        assert env["UV_PYTHON_INSTALL_DIR"] == str(self.managed.parents[2])
        if command[2] == "install":
            self.managed.parent.mkdir(parents=True)
            self.managed.touch()
            self.installed = True
        if not self.installed:
            return subprocess.CompletedProcess(command, 2, "", "error: No interpreter found\n")
        return subprocess.CompletedProcess(command, 0, f"{self.managed}\n", "")


def test_uv_installs_a_python_once_and_is_not_asked_again(tmp_path):
    root = tool_provision.toolchain_root(tmp_path)
    uv = Uv(root / "uv-python/cpython-3.14/bin/python3.14")
    provision = lambda: tool_provision.provision_python(tmp_path, {}, exists=lambda _path: False, runner=uv)
    shims = provision()
    assert uv.calls == ["find", "install", "find"]
    assert os.readlink(shims / "python3") == str(uv.managed)
    assert provision() == shims and uv.calls == ["find", "install", "find"]
    uv.managed.unlink()
    provision()
    assert uv.calls[3:] == ["find"], "a link that leads nowhere is not an interpreter"


def test_a_managed_python_uv_already_holds_is_not_installed_again(tmp_path):
    managed = tool_provision.toolchain_root(tmp_path) / "uv-python/cpython-3.14/bin/python3.14"
    uv = Uv(managed, installed=True)
    tool_provision.provision_python(tmp_path, {}, exists=lambda _path: False, runner=uv)
    assert uv.calls == ["find"]


def test_a_python_uv_cannot_install_is_reported_with_its_reason(tmp_path):
    def refuse(command, **_kwargs):
        return subprocess.CompletedProcess(command, 2, "", "error: no download for this platform\n")
    with pytest.raises(tool_provision.ToolProvisionError, match="no download for this platform"):
        tool_provision.provision_python(tmp_path, {}, exists=lambda _path: False, runner=refuse)


def test_commands_that_link_python_at_once_do_not_collide(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    interpreters = tool_provision.python_candidates(TOOLCHAIN.python_version)[:2]

    def provision(index):
        wanted = interpreters[index % 2]
        return tool_provision.provision_python(tmp_path, {}, exists=lambda path: path == wanted)
    with ThreadPoolExecutor(max_workers=8) as pool:
        [shims] = set(pool.map(provision, range(200)))
    assert os.readlink(shims / "python3") in interpreters
    assert sorted(path.name for path in shims.iterdir()) == ["python", "python3"]


def test_a_link_that_cannot_be_read_while_it_is_replaced_is_written_again(tmp_path, monkeypatch):
    wanted = tool_provision.python_candidates(TOOLCHAIN.python_version)[0]
    shims = tool_provision.provision_python(tmp_path, {}, exists=lambda path: path == wanted)
    with monkeypatch.context() as patched:
        patched.setattr(tool_provision.os, "readlink", Mock(side_effect=OSError(22, "Invalid argument")))
        assert tool_provision.provision_python(tmp_path, {}, exists=lambda path: path == wanted) == shims
    assert os.readlink(shims / "python3") == wanted


def test_a_missing_npm_is_a_provisioning_failure(tmp_path):
    def no_npm(*_args, **_kwargs):
        raise FileNotFoundError("npm")
    with pytest.raises(tool_provision.ToolProvisionError, match="npm could not be run"):
        tool_provision.provision_npm_tools(tmp_path, {}, runner=no_npm)
    assert list(tool_provision.toolchain_root(tmp_path).iterdir()) == []


@pytest.fixture
def jre(tmp_path):
    """A java 21 with no compiler beside it, first on PATH through a link as distributions install it."""
    home = tmp_path / "jvm/jre-21/bin"
    home.mkdir(parents=True)
    java = home / "java"
    java.write_text("#!/bin/sh\necho 'openjdk version \"21.0.13\"' >&2\n")
    java.chmod(0o755)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/java").symlink_to(java)
    return tmp_path


def test_a_java_without_a_compiler_gives_way_to_a_jdk(jre):
    jdk = jre / "jvm/jdk-21/bin"
    jdk.mkdir(parents=True)
    for name in ("java", "javac"):
        (jdk / name).write_bytes((jre / "jvm/jre-21/bin/java").read_bytes())
        (jdk / name).chmod(0o755)
    path = f"{jre / 'bin'}:/usr/bin:/bin"
    environment = {"PATH": path}
    homes = [str(jre / "jvm/jre-21"), str(jre / "jvm/jdk-21")]
    notes = ToolchainResolver(environment, system="Linux", jvms=lambda: homes, tools=("java",)).resolve()
    assert notes == [f"Java 21 from {homes[1]}; the shell offered Java 21 without a compiler"]
    assert environment["JAVA_HOME"] == homes[1]
    # With no JDK to put in its place, the shell's java stands. A server host only runs Java.
    environment = {"PATH": path}
    assert ToolchainResolver(environment, system="Linux", jvms=lambda: homes[:1], tools=("java",)).resolve() == []
    assert environment == {"PATH": path}


@pytest.mark.host_toolchain
def test_the_toolchain_check_reports_a_java_without_a_compiler(jre, monkeypatch):
    monkeypatch.setattr(toolchain_check, "_opensearch_version", lambda _environment: (None, ""))
    row = toolchain_check.statuses({"PATH": f"{jre / 'bin'}:/usr/bin:/bin", "CEDAR_HOME": str(jre)})[0]
    assert (row.name, row.found, row.ok) == ("java", "21 without javac", False)


def test_without_an_interpreter_or_uv_python_cannot_be_provisioned(tmp_path):
    def no_uv(*_args, **_kwargs):
        raise FileNotFoundError("uv")
    with pytest.raises(tool_provision.ToolProvisionError, match="uv is unavailable"):
        tool_provision.provision_python(tmp_path, {}, exists=lambda _path: False, runner=no_uv)


# The native stack refuses a server the manifest does not declare.

def test_infrastructure_start_refuses_a_server_of_another_version(monkeypatch):
    rows = [toolchain_check.ToolStatus("redis", "7.2.7", "8.12.0", True, "/opt/homebrew/bin/redis-server")]
    monkeypatch.setattr(toolchain_check, "statuses", lambda _environment: rows)
    with pytest.raises(typer.Exit):
        start._require_declared_servers()


def test_infrastructure_start_accepts_the_declared_servers(monkeypatch):
    rows = [toolchain_check.ToolStatus("redis", "7.2.7", "7.2.7", True),
            toolchain_check.ToolStatus("java", "17", "21", True)]
    monkeypatch.setattr(toolchain_check, "statuses", lambda _environment: rows)
    start._require_declared_servers()


def test_env_status_judges_the_locked_servers_alone():
    rows = [toolchain_check.ToolStatus("node", "26.15.1", "26.13.1", False),
            toolchain_check.ToolStatus("mongodb", "8.0.38", "8.0.38", True)]
    assert toolchain_check.summary(rows, servers_only=True).startswith("all 1 locked servers match")
    rows.append(toolchain_check.ToolStatus("mysql", "8.4", "9.6.0", True))
    assert "mysql 9.6.0 (declares 8.4)" in toolchain_check.summary(rows, servers_only=True)


# Browser unit tests run on the pinned Chrome for Testing.

def chrome_archive(path: Path, build: str, plat: str) -> bytes:
    import zipfile
    with zipfile.ZipFile(path, "w") as archive:
        info = zipfile.ZipInfo(f"{build}-{plat}/{build}")
        info.external_attr = 0o755 << 16
        archive.writestr(info, "#!/bin/sh\necho Google Chrome for Testing 1.2.3.4\n")
    return path.read_bytes()


def test_chrome_is_unpacked_only_when_its_checksum_matches(tmp_path):
    source = tmp_path / "chrome.zip"
    data = chrome_archive(source, TOOLCHAIN.chrome_build, "mac-arm64")
    toolchain = replace(TOOLCHAIN, chrome_version="1.2.3.4",
                        chrome_sha256={"mac-arm64": hashlib.sha256(data).hexdigest()})
    fetch = lambda _url, destination: destination.write_bytes(source.read_bytes())

    binary = tool_provision.provision_chrome(tmp_path / "home", toolchain=toolchain, fetch=fetch,
                                             system="Darwin", machine="arm64")

    assert binary.is_file() and os.access(binary, os.X_OK)
    assert binary.parent.parent.name == f"{TOOLCHAIN.chrome_build}-1.2.3.4-mac-arm64"


def test_a_chrome_archive_with_another_checksum_is_refused(tmp_path):
    source = tmp_path / "chrome.zip"
    chrome_archive(source, TOOLCHAIN.chrome_build, "linux64")
    toolchain = replace(TOOLCHAIN, chrome_sha256={"linux64": "0" * 64})
    fetch = lambda _url, destination: destination.write_bytes(source.read_bytes())
    with pytest.raises(tool_provision.ToolProvisionError, match="nothing was unpacked"):
        tool_provision.provision_chrome(tmp_path, toolchain=toolchain, fetch=fetch,
                                        system="Linux", machine="x86_64")


def test_a_host_without_a_pinned_chrome_archive_is_told_so(tmp_path):
    with pytest.raises(tool_provision.ToolProvisionError, match="pins no Chrome"):
        tool_provision.provision_chrome(tmp_path, system="Windows", machine="AMD64")


def test_the_pinned_chrome_becomes_chrome_bin(tmp_path):
    binary = tmp_path / "chrome-headless-shell"
    environment = {"PATH": "/usr/bin", "CEDAR_HOME": str(tmp_path)}
    notes = resolver(environment, {}, provision_chrome=lambda home: binary)._resolve_chrome()
    assert environment["CHROME_BIN"] == str(binary)
    assert notes == []


def test_a_different_chrome_bin_is_replaced_and_reported(tmp_path):
    binary = tmp_path / "chrome-headless-shell"
    environment = {"PATH": "/usr/bin", "CEDAR_HOME": str(tmp_path), "CHROME_BIN": "/Applications/Chrome"}
    notes = resolver(environment, {}, provision_chrome=lambda home: binary)._resolve_chrome()
    assert environment["CHROME_BIN"] == str(binary)
    assert "the shell offered /Applications/Chrome" in notes[0]


def test_every_chrome_platform_has_a_pinned_archive():
    for system, machine in (("Darwin", "arm64"), ("Darwin", "x86_64"), ("Linux", "x86_64"), ("Linux", "aarch64")):
        assert tool_provision.chrome_platform(system, machine) in TOOLCHAIN.chrome_sha256


# Playwright, its image, the Docker pins and the CLI's own packages.

from org.metadatacenter.release_support.toolchain_manifest import version_at_least
from org.metadatacenter.worker.DevWorker import DevError, DevWorker


@pytest.mark.parametrize("minimum, found, expected", [
    ("4.93.0", "Docker Desktop 4.100.1 (247138)", True),
    ("4.93.0", "4.93.0", True),
    ("4.93.0", "4.92.9", False),
    ("4.93.0", None, False),
])
def test_a_minimum_compares_each_part_as_a_number(minimum, found, expected):
    assert version_at_least(minimum, found) is expected


def test_the_playwright_image_is_the_tag_of_its_version():
    data = copy.deepcopy(manifest_data())
    data["playwright"]["image"] = "mcr.microsoft.com/playwright:v1.60.0-noble"
    with pytest.raises(ToolchainManifestError, match="playwright.image"):
        parse(data)


def test_an_image_difference_must_name_a_server():
    data = copy.deepcopy(manifest_data())
    data["dockerImages"]["differences"]["nginx"] = {"version": "1.2.3", "reason": "x"}
    with pytest.raises(ToolchainManifestError, match="names no server"):
        parse(data)


def write_lock(path: Path, version: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"packages": {"node_modules/playwright-core": {"version": version}}}))


def test_every_lockfile_must_resolve_the_declared_playwright(tmp_path):
    write_lock(tmp_path / "cedar-a" / "package-lock.json", "1.64.1")
    write_lock(tmp_path / "cedar-b" / "browser" / "package-lock.json", "1.63.0")
    write_lock(tmp_path / "cedar-b" / "node_modules" / "x" / "package-lock.json", "0.1.0")
    versions = toolchain_check.playwright_lock_versions(tmp_path)
    assert versions == {"cedar-a/package-lock.json": "1.64.1", "cedar-b/browser/package-lock.json": "1.63.0"}


def test_scripts_naming_the_playwright_image_are_found(tmp_path):
    script = tmp_path / "cedar-x" / "browser" / "run-visual.sh"
    script.parent.mkdir(parents=True)
    script.write_text("docker run mcr.microsoft.com/playwright:v1.64.1-noble bash\n")
    (tmp_path / "cedar-x" / "ci.yml").write_text("image: mcr.microsoft.com/playwright:v${{ env.V }}-noble\n")
    assert toolchain_check.playwright_image_references(tmp_path) == {
        "cedar-x/browser/run-visual.sh": ["v1.64.1-noble"]}


def test_image_scan_prunes_dependencies_before_descent_and_keeps_deep_sources(tmp_path, monkeypatch):
    tag = "mcr.microsoft.com/playwright:v1.64.1-noble"
    expected = {}
    for relative in ("cedar-x/browser/run.sh", "cedar-x/.github/workflows/check.yml",
                     "mcp/cedar-x/a/b/c/d/e/runner.mjs", "cedar-x/test/config.ts"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(tag)
        expected[relative] = ["v1.64.1-noble"]
    excluded = []
    for name in toolchain_check._SKIPPED_DIRECTORIES:
        path = tmp_path / "cedar-x" / name
        path.mkdir(parents=True, exist_ok=True)
        (path / "ignored.sh").write_text(tag)
        excluded.append(path)
    hidden = tmp_path / ".hidden-checkout"
    hidden.mkdir()
    (hidden / "ignored.sh").write_text(tag)
    excluded.append(hidden)
    (tmp_path / "cedar-x" / "linked-dependencies").symlink_to(excluded[0], target_is_directory=True)
    (tmp_path / "cedar-x" / "notes.md").write_text(tag)
    scanned = []
    original = os.scandir

    def guarded_scandir(path):
        directory = Path(path)
        assert not any(directory == skip or directory.is_relative_to(skip) for skip in excluded), directory
        scanned.append(directory)
        return original(path)

    monkeypatch.setattr(toolchain_check.os, "scandir", guarded_scandir)
    assert toolchain_check.playwright_image_references(tmp_path) == expected
    assert len(scanned) == len(set(scanned)), "Scan each directory once, not once per suffix"


def test_the_docker_pins_are_read_by_server(tmp_path):
    pins = tmp_path / TOOLCHAIN.docker_pins
    pins.parent.mkdir(parents=True)
    pins.write_text("export MONGO_VERSION=8.0.38\nexport KEYCLOAK_VERSION=22.0.4\nexport NGINX_VERSION=1.30.7\n")
    assert toolchain_check.docker_image_pins(tmp_path) == {"mongodb": "8.0.38", "keycloak": "22.0.4"}


def test_opensearch_consumer_pins_require_the_server_patch_and_digest(tmp_path):
    version = TOOLCHAIN.servers["opensearch"]
    image = f"opensearchproject/opensearch:{version}@{TOOLCHAIN.opensearch_digest}"
    for relative in toolchain_check.OPENSEARCH_CONSUMERS:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'image="{image}"\n')
    formula = tmp_path / "cedar-development/ops/runtime/cedar-opensearch.rb"
    formula.parent.mkdir(parents=True)
    url = f"https://example.org/{version}/opensearch-min-{version}-linux-arm64.tar.gz"
    formula.write_text(f'version "{version}"\nurl "{url}"\n')
    rows = toolchain_check.opensearch_pins(tmp_path)
    assert len(rows) == 5 and all(row.ok for row in rows)
    for stale in [image.replace(version, "2.19.0"), image.split("@")[0],
                  image.split("@")[0] + "@sha256:" + "0" * 64, ""]:
        path.write_text(f"# {image}\nimage: {stale}\n")
        assert [row.where for row in toolchain_check.opensearch_pins(tmp_path) if not row.ok] == [relative]
    path.unlink()
    assert [row.where for row in toolchain_check.opensearch_pins(tmp_path) if not row.ok] == [relative]
    path.write_text(f"image: {image}\n")
    formula.write_text(f'version "{version}"\nurl "https://example.org/stale.tar.gz"\n')
    assert [row.name for row in toolchain_check.opensearch_pins(tmp_path) if not row.ok] == ["opensearch-formula"]


def test_docker_keycloak_tracks_the_native_server():
    assert "keycloak" not in TOOLCHAIN.docker_differences


def test_the_running_cli_matches_its_lock(tmp_path):
    lock = tmp_path / "requirements.lock"
    lock.write_text("pytest==0.0.1 \\\n    --hash=sha256:" + "0" * 64 + "\n"
                    "colorama==0.4.6 ; sys_platform == 'nowhere' \\\n")
    drift = toolchain_check.python_lock_drift(lock)
    assert len(drift) == 1 and drift[0].startswith("pytest ") and "(locks 0.0.1)" in drift[0]


def test_the_committed_lock_names_every_requirement():
    lock = (Path(toolchain_check.__file__).resolve().parents[3] / "requirements.lock").read_text()
    requirements = (Path(toolchain_check.__file__).resolve().parents[3] / "requirements.txt").read_text()
    for line in requirements.splitlines():
        name = line.split(">=")[0].strip().lower().replace("_", "-")
        if name:
            assert f"\n{name}==" in lock.lower(), name


def test_the_pinned_image_is_pulled_by_digest_and_tagged(tmp_path):
    calls = []
    def run(args, **_kwargs):
        calls.append(args)
        stdout = "[]" if args[:3] == ["docker", "image", "inspect"] else ""
        return subprocess.CompletedProcess(args, 0, stdout, "")
    digest = tool_provision.provision_playwright_image({}, runner=run)
    pinned = f"{TOOLCHAIN.playwright_image.rsplit(':', 1)[0]}@{TOOLCHAIN.playwright_image_digest}"
    assert digest == TOOLCHAIN.playwright_image_digest
    assert ["docker", "pull", "--quiet", pinned] in calls
    assert ["docker", "tag", pinned, TOOLCHAIN.playwright_image] in calls


def test_an_image_already_on_the_pinned_digest_is_left_alone():
    repository = TOOLCHAIN.playwright_image.rsplit(":", 1)[0]
    def run(args, **_kwargs):
        assert args[:3] == ["docker", "image", "inspect"], args
        return subprocess.CompletedProcess(args, 0, json.dumps([f"{repository}@{TOOLCHAIN.playwright_image_digest}"]), "")
    assert tool_provision.provision_playwright_image({}, runner=run) == TOOLCHAIN.playwright_image_digest


# The Keycloak listener goes only into the Keycloak major release it is built for.

def keycloak_fixture(tmp_path, built_for, installed):
    (tmp_path / "cedar-parent").mkdir()
    (tmp_path / "cedar-parent" / "pom.xml").write_text(
        f"<project><properties><keycloak.version>{built_for}</keycloak.version></properties></project>")
    keycloak = tmp_path / "keycloak"
    keycloak.mkdir()
    (keycloak / "version.txt").write_text(f"Keycloak - Version {installed}\n")
    return tmp_path, keycloak


def test_a_listener_built_for_another_major_keycloak_is_refused(tmp_path):
    home, keycloak = keycloak_fixture(tmp_path, "26.8.2", "22.0.4")
    with pytest.raises(DevError, match="built for Keycloak 26.8.2.*runs Keycloak 22.0.4"):
        DevWorker.require_listener_matches_keycloak(home, keycloak)


def test_a_listener_for_the_installed_major_keycloak_is_allowed(tmp_path):
    home, keycloak = keycloak_fixture(tmp_path, "26.8.2", "26.8.0")
    DevWorker.require_listener_matches_keycloak(home, keycloak)


def test_an_unknown_keycloak_is_refused(tmp_path):
    home, keycloak = keycloak_fixture(tmp_path, "26.8.2", "26.8.2")
    (keycloak / "version.txt").unlink()
    with pytest.raises(DevError, match="Cannot tell which Keycloak"):
        DevWorker.require_listener_matches_keycloak(home, keycloak)
