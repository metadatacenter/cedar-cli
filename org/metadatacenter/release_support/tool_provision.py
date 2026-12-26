"""Provision the workstation toolchain toolchain.json declares, beside the Node the CLI provisions.

Homebrew and other package managers move a formula to its newest release, so a host that
installs CEDAR's tools from them gets whatever was current that day. The CLI instead keeps the
declared versions under ``$CEDAR_HOME/.cedar/toolchains`` and puts them first on PATH for the
commands it runs:

- Maven, from the archive Apache publishes, checked against the SHA-512 the manifest pins.
- The npm tools the native stack runs from PATH, such as gulp, installed with ``npm ci`` from the
  lockfile beside the manifest, so their dependencies are pinned as well.
- Python, as a directory whose ``python3`` is the declared minor version: an installed
  interpreter when one exists, otherwise one ``uv`` installs into the toolchain directory.

Each step checks its result before it is used, unpacks or installs beside its final place and
moves it there in one step, and raises ToolProvisionError with the reason when it cannot.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tarfile
import tempfile
import uuid
from pathlib import Path
from typing import Callable

from org.metadatacenter.release_support.archives import extract_within
from org.metadatacenter.release_support.node_provision import (
    _archive_sha256,
    _download_archive,
    toolchain_root,
)
from org.metadatacenter.release_support.toolchain_manifest import (
    NPM_TOOLS_DIRECTORY,
    TOOLCHAIN,
    Toolchain,
)

Fetch = Callable[[str, Path], None]
Runner = Callable[..., subprocess.CompletedProcess]


class ToolProvisionError(Exception):
    """A declared tool could not be provisioned; the message says why."""


def _sha512(path: Path) -> str:
    digest = hashlib.sha512()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def provision_maven(cedar_home: str | Path, *, toolchain: Toolchain = TOOLCHAIN,
                    fetch: Fetch | None = None) -> Path:
    """The ``bin`` directory of the declared Maven, downloading and unpacking it when absent."""
    root = toolchain_root(cedar_home)
    name = f"apache-maven-{toolchain.maven_version}"
    target = root / name
    if (target / "bin" / "mvn").is_file():
        return target / "bin"
    url = toolchain.maven_url
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=".provision-") as work:
        archive = Path(work) / f"{name}-bin.tar.gz"
        try:
            (fetch or _download_archive)(url, archive)
        except OSError as error:
            raise ToolProvisionError(f"{url} could not be downloaded: {error}") from error
        digest = _sha512(archive)
        if digest != toolchain.maven_sha512:
            raise ToolProvisionError(
                f"{url} has SHA-512 {digest}, not the {toolchain.maven_sha512} the CLI pins; "
                "nothing was unpacked")
        try:
            with tarfile.open(archive, "r:gz") as tar:
                extract_within(tar, work)
        except (tarfile.TarError, OSError) as error:
            raise ToolProvisionError(f"{url} could not be unpacked: {error}") from error
        unpacked = Path(work) / name
        if not (unpacked / "bin" / "mvn").is_file():
            raise ToolProvisionError(f"{url} holds no {name}/bin/mvn")
        try:
            os.replace(unpacked, target)
        except OSError:
            if not (target / "bin" / "mvn").is_file():
                raise
    return target / "bin"


def provision_npm_tools(cedar_home: str | Path, environment: dict, *,
                        toolchain: Toolchain = TOOLCHAIN, runner: Runner | None = None,
                        source: Path = NPM_TOOLS_DIRECTORY) -> Path:
    """The ``node_modules/.bin`` directory of the pinned npm tools, installed when absent.

    The installed copy is named after the lockfile's digest, so changing a version installs a new
    copy beside the old one instead of mutating the one a running command may be using.
    ``environment`` supplies the Node, which by then is the declared one.
    """
    root = toolchain_root(cedar_home)
    target = root / f"npm-tools-{toolchain.npm_tools_lock_digest}"
    tools = target / "node_modules" / ".bin"
    if all((tools / name).exists() for name in toolchain.npm_tools):
        return tools
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(dir=root, prefix=".provision-npm-"))
    try:
        for name in ("package.json", "package-lock.json"):
            shutil.copy2(source / name, work / name)
        try:
            result = (runner or subprocess.run)(
                ["npm", "ci", "--no-audit", "--no-fund", "--loglevel=error"],
                cwd=work, env=environment, text=True, capture_output=True, check=False)
        except OSError as error:
            raise ToolProvisionError(f"npm could not be run for the pinned npm tools: {error}") from error
        if result.returncode:
            detail = (result.stderr or result.stdout or "").strip().splitlines()[-1:] or [""]
            raise ToolProvisionError(f"npm ci for the pinned npm tools failed: {detail[0]}")
        missing = [name for name in toolchain.npm_tools if not (work / "node_modules" / ".bin" / name).exists()]
        if missing:
            raise ToolProvisionError(f"npm ci installed no {', '.join(missing)}")
        try:
            os.replace(work, target)
        except OSError:
            if not all((tools / name).exists() for name in toolchain.npm_tools):
                raise
    finally:
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)
    return tools


def python_candidates(version: str) -> list[str]:
    """Interpreters of the declared minor version a host commonly has, best first."""
    return [
        f"/opt/homebrew/opt/python@{version}/bin/python{version}",
        f"/usr/local/opt/python@{version}/bin/python{version}",
        f"/usr/bin/python{version}",
        f"/usr/local/bin/python{version}",
    ]


def _uv_python(root: Path, shims: Path, version: str, environment: dict, run: Runner) -> str:
    """The managed interpreter of the declared version, which ``uv`` installs only when absent.

    ``uv`` is asked for a managed Python alone. Left to itself it answers with the virtual
    environment it stands in, which belongs to whoever made it.
    """
    managed = root / "uv-python"
    current = shims / "python3"
    if current.is_symlink() and current.exists() and Path(os.readlink(current)).is_relative_to(managed):
        return os.readlink(current)
    uv_environment = {**environment, "UV_PYTHON_INSTALL_DIR": str(managed),
                      "UV_PYTHON_PREFERENCE": "only-managed"}

    def uv(*arguments):
        return run(["uv", "python", *arguments, version], env=uv_environment,
                   text=True, capture_output=True, check=False)

    try:
        found = uv("find", "--system")
        if found.returncode or not (found.stdout or "").strip():
            installed = uv("install")
            found = uv("find", "--system") if installed.returncode == 0 else installed
    except OSError as error:
        raise ToolProvisionError(
            f"no Python {version} is installed and uv is unavailable to install one: {error}") from error
    if found.returncode or not (found.stdout or "").strip():
        detail = (found.stderr or "").strip().splitlines()[-1:]
        raise ToolProvisionError(f"no Python {version} is installed and uv could not install one"
                                 + (f": {detail[0]}" if detail else ""))
    return found.stdout.strip().splitlines()[-1]


def _points_at(link: Path, target: str) -> bool:
    """Whether `link` is a link to `target`. macOS refuses to read one that is being replaced."""
    try:
        return os.readlink(link) == target
    except OSError:
        return False


def _link(link: Path, target: str) -> None:
    """Point `link` at `target` in one step, under a name no concurrent command shares."""
    temporary = link.with_name(f".{link.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.new")
    try:
        temporary.symlink_to(target)
        os.replace(temporary, link)
    finally:
        temporary.unlink(missing_ok=True)


def provision_python(cedar_home: str | Path, environment: dict, *,
                     toolchain: Toolchain = TOOLCHAIN, runner: Runner | None = None,
                     exists: Callable[[str], bool] | None = None) -> Path:
    """A directory whose ``python3`` and ``python`` are the declared Python.

    Helper scripts call ``python3`` by name, so the directory is a set of links to one interpreter
    of the declared minor version: an installed one if the host has it, otherwise one ``uv``
    installs under the toolchain directory.
    """
    run = runner or subprocess.run
    exists = exists or (lambda path: Path(path).is_file())
    version = toolchain.python_version
    root = toolchain_root(cedar_home)
    shims = root / f"python-{version}" / "bin"
    interpreter = next((path for path in python_candidates(version) if exists(path)), None)
    if interpreter is None:
        interpreter = _uv_python(root, shims, version, environment, run)
    try:
        shims.mkdir(parents=True, exist_ok=True)
        for name in ("python3", "python"):
            link = shims / name
            if not _points_at(link, interpreter):
                _link(link, interpreter)
    except OSError as error:
        raise ToolProvisionError(f"Python {version} could not be linked under {shims}: {error}") from error
    return shims


_CHROME_PLATFORMS = {
    ("darwin", "arm64"): "mac-arm64",
    ("darwin", "x86_64"): "mac-x64",
    ("linux", "x86_64"): "linux64",
    ("linux", "amd64"): "linux64",
    ("linux", "aarch64"): "linux-arm64",
    ("linux", "arm64"): "linux-arm64",
}


def chrome_platform(system: str | None = None, machine: str | None = None) -> str | None:
    """The platform part of a Chrome for Testing archive name, such as ``mac-arm64``."""
    import platform as _platform
    key = ((system or _platform.system()).lower(), (machine or _platform.machine()).lower())
    return _CHROME_PLATFORMS.get(key)


def provision_chrome(cedar_home: str | Path, *, toolchain: Toolchain = TOOLCHAIN,
                     fetch: Fetch | None = None, runner: Runner | None = None,
                     system: str | None = None, machine: str | None = None) -> Path:
    """The executable of the declared Chrome for Testing build, downloading it when absent.

    Browser unit tests launch it through CHROME_BIN, so they run on one Chrome until the manifest
    names another, rather than on whatever version the host's Chrome updated itself to. The archive
    is unpacked with ``unzip``, which keeps the executable bits and the framework's symlinks that
    Python's zipfile drops.
    """
    plat = chrome_platform(system, machine)
    expected = toolchain.chrome_sha256.get(plat) if plat else None
    if expected is None:
        host = f"{system or 'this'} {machine or 'host'}"
        raise ToolProvisionError(f"the CLI pins no Chrome for Testing archive for {host}")
    build = toolchain.chrome_build
    root = toolchain_root(cedar_home)
    name = f"{build}-{plat}"
    target = root / f"{build}-{toolchain.chrome_version}-{plat}"
    binary = target / name / build
    if binary.is_file():
        return binary
    url = f"{toolchain.chrome_base_url}/{toolchain.chrome_version}/{plat}/{name}.zip"
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=".provision-") as work:
        archive = Path(work) / f"{name}.zip"
        try:
            (fetch or _download_archive)(url, archive)
        except OSError as error:
            raise ToolProvisionError(f"{url} could not be downloaded: {error}") from error
        digest = _archive_sha256(archive)
        if digest != expected:
            raise ToolProvisionError(
                f"{url} has SHA-256 {digest}, not the {expected} the CLI pins; nothing was unpacked")
        unpacked = Path(work) / "unpacked"
        try:
            result = (runner or subprocess.run)(
                ["unzip", "-q", str(archive), "-d", str(unpacked)],
                text=True, capture_output=True, check=False)
        except OSError as error:
            raise ToolProvisionError(f"{url} could not be unpacked: {error}") from error
        if result.returncode:
            raise ToolProvisionError(f"{url} could not be unpacked: {(result.stderr or '').strip()}")
        if not (unpacked / name / build).is_file():
            raise ToolProvisionError(f"{url} holds no {name}/{build}")
        try:
            os.replace(unpacked, target)
        except OSError:
            if not binary.is_file():
                raise
    return binary


def playwright_image_digest(environment: dict, image: str, runner: Runner | None = None) -> str | None:
    """The registry digest the local image under ``image`` came from, or None if it is absent."""
    try:
        result = (runner or subprocess.run)(
            ["docker", "image", "inspect", image, "--format", "{{json .RepoDigests}}"],
            env=environment, text=True, capture_output=True, check=False)
    except OSError:
        return None
    if result.returncode:
        return None
    try:
        import json
        digests = json.loads(result.stdout or "[]") or []
    except ValueError:
        return None
    repository = image.rsplit(":", 1)[0]
    for entry in digests:
        name, _, digest = entry.partition("@")
        if name == repository and digest:
            return digest
    return None


def provision_playwright_image(environment: dict, *, toolchain: Toolchain = TOOLCHAIN,
                               runner: Runner | None = None) -> str:
    """Make the local Playwright image tag name the digest the manifest pins.

    The visual tests run ``docker run`` on the tag, which uses whatever image the tag names locally
    and pulls only when it names none. So holding the local tag to the pinned digest holds the tests
    to it, however the registry's tag has since been republished, without rewriting the scripts.
    """
    run = runner or subprocess.run
    image, digest = toolchain.playwright_image, toolchain.playwright_image_digest
    if playwright_image_digest(environment, image, run) == digest:
        return digest
    pinned = f"{image.rsplit(':', 1)[0]}@{digest}"
    for command in (["docker", "pull", "--quiet", pinned], ["docker", "tag", pinned, image]):
        try:
            result = run(command, env=environment, text=True, capture_output=True, check=False)
        except OSError as error:
            raise ToolProvisionError(f"docker is unavailable to fetch {pinned}: {error}") from error
        if result.returncode:
            detail = (result.stderr or result.stdout or "").strip().splitlines()[-1:] or [""]
            raise ToolProvisionError(f"{' '.join(command[:2])} {pinned} failed: {detail[0]}")
    return digest
