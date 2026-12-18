"""The toolchain CEDAR builds and runs on, as one reviewed manifest.

`toolchain.json` beside this module names every version the CLI holds a host to: the JDK major,
the Node release and its archive checksums, the Python that runs the CLI's helper scripts, Maven
and its archive checksum, the command-line npm tools the native stack runs from PATH (pinned with
their dependencies in `npm-tools/package-lock.json`), the Chrome for Testing build that browser unit
tests launch through CHROME_BIN, the Playwright release every frontend repository's lockfile must
resolve together with the digest of its Docker image, the oldest Docker Desktop the container stack
runs on, and the locked infrastructure servers. `dockerImages` names the servers whose image pin in
cedar-docker-build intentionally differs from the native version, with the reason.

Chrome for Testing publishes no checksums of its own, so the SHA-256 of each platform's archive is
recorded when its version is chosen, from the archive downloaded then, and every later download is
held to it.

A version moves only by editing that file in a commit, so the change is reviewed, and the CLI then
provisions or checks the new value everywhere at once. `cedarcli check toolchain` reports each
entry against what the host offers.

A declared version matches a found one when its dot-separated parts are a prefix of the found
version's: "8.4" matches "8.4.13", "3.14" matches "3.14.10", and "7.2.7" matches only "7.2.7".
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

MANIFEST_PATH = Path(__file__).with_name("toolchain.json")
NPM_TOOLS_DIRECTORY = Path(__file__).with_name("npm-tools")

SERVERS = ("mongodb", "mysql", "redis", "opensearch", "neo4j", "keycloak")

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SHA512 = re.compile(r"^[0-9a-f]{128}$")
_VERSION = re.compile(r"^\d+(\.\d+)*$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


class ToolchainManifestError(ValueError):
    pass


@dataclass(frozen=True)
class Toolchain:
    java_major: int
    node_version: str
    node_dist: str
    node_sha256: dict
    python_version: str
    maven_version: str
    maven_url: str
    maven_sha512: str
    npm_tools: dict
    chrome_version: str
    chrome_build: str
    chrome_base_url: str
    chrome_sha256: dict
    playwright_version: str
    playwright_image: str
    playwright_image_digest: str
    docker_minimum_desktop: str
    servers: dict
    opensearch_digest: str
    docker_pins: str
    docker_differences: dict
    docker_difference_reasons: dict

    @property
    def npm_tools_lock_digest(self) -> str:
        """Names the installed copy, so a changed lockfile installs beside the old one."""
        digest = hashlib.sha256()
        for name in ("package.json", "package-lock.json"):
            digest.update((NPM_TOOLS_DIRECTORY / name).read_bytes())
        return digest.hexdigest()[:12]


def version_matches(declared: str, found: str | None) -> bool:
    if not found:
        return False
    found_parts = re.findall(r"\d+", found)
    declared_parts = declared.split(".")
    return found_parts[:len(declared_parts)] == declared_parts


def version_at_least(minimum: str, found: str | None) -> bool:
    """Whether found is minimum or later, comparing each dotted part as a number."""
    if not found:
        return False
    found_parts = [int(part) for part in re.findall(r"\d+", found)]
    minimum_parts = [int(part) for part in minimum.split(".")]
    width = max(len(found_parts), len(minimum_parts))
    pad = lambda parts: parts + [0] * (width - len(parts))
    return pad(found_parts) >= pad(minimum_parts)


def _version(section: str, value) -> str:
    if not isinstance(value, str) or not _VERSION.match(value):
        raise ToolchainManifestError(f"{section}: {value!r} is not a dotted version")
    return value


def parse(data: dict) -> Toolchain:
    try:
        java_major = data["java"]["major"]
        node, python, maven = data["node"], data["python"], data["maven"]
        npm_tools, servers, chrome = data["npmTools"], data["servers"], data["chrome"]
        playwright, docker, images = data["playwright"], data["docker"], data["dockerImages"]
    except (KeyError, TypeError) as error:
        raise ToolchainManifestError(f"toolchain manifest lacks {error}") from error
    if not isinstance(java_major, int):
        raise ToolchainManifestError(f"java.major: {java_major!r} is not a number")
    sha256 = node.get("sha256") or {}
    if not sha256 or not all(isinstance(v, str) and _SHA256.match(v) for v in sha256.values()):
        raise ToolchainManifestError("node.sha256 must map each platform to a SHA-256")
    if not isinstance(maven.get("sha512"), str) or not _SHA512.match(maven["sha512"]):
        raise ToolchainManifestError("maven.sha512 must be the archive's SHA-512")
    chrome_sha256 = chrome.get("sha256") or {}
    if not chrome_sha256 or not all(isinstance(v, str) and _SHA256.match(v) for v in chrome_sha256.values()):
        raise ToolchainManifestError("chrome.sha256 must map each platform to a SHA-256")
    if not isinstance(playwright.get("imageDigest"), str) or not _DIGEST.match(playwright["imageDigest"]):
        raise ToolchainManifestError("playwright.imageDigest must be a sha256: image digest")
    if not str(playwright.get("image", "")).endswith(f":v{playwright.get('version')}-noble"):
        raise ToolchainManifestError("playwright.image must be the v<version>-noble tag of playwright.version")
    if not isinstance(images.get("opensearchDigest"), str) or not _DIGEST.fullmatch(images["opensearchDigest"]):
        raise ToolchainManifestError("dockerImages.opensearchDigest must be a sha256: image digest")
    differences = images.get("differences") or {}
    unknown = [name for name in differences if name not in SERVERS]
    if unknown:
        raise ToolchainManifestError(f"dockerImages.differences names no server: {', '.join(unknown)}")
    missing = [name for name in SERVERS if name not in servers]
    if missing:
        raise ToolchainManifestError(f"servers lacks {', '.join(missing)}")
    return Toolchain(
        java_major=java_major,
        node_version=_version("node.version", node.get("version")),
        node_dist=node.get("dist", "https://nodejs.org/dist"),
        node_sha256=dict(sha256),
        python_version=_version("python.version", python.get("version")),
        maven_version=_version("maven.version", maven.get("version")),
        maven_url=maven["url"],
        maven_sha512=maven["sha512"],
        npm_tools={name: _version(f"npmTools.{name}", v) for name, v in npm_tools.items()},
        chrome_version=_version("chrome.version", chrome.get("version")),
        chrome_build=chrome.get("build", "chrome-headless-shell"),
        chrome_base_url=chrome.get("baseUrl", "https://storage.googleapis.com/chrome-for-testing-public"),
        chrome_sha256=dict(chrome_sha256),
        playwright_version=_version("playwright.version", playwright.get("version")),
        playwright_image=playwright["image"],
        playwright_image_digest=playwright["imageDigest"],
        docker_minimum_desktop=_version("docker.minimumDesktop", docker.get("minimumDesktop")),
        opensearch_digest=images["opensearchDigest"],
        docker_pins=images.get("pins", "cedar-docker-build/bin/cedar-images-base.sh"),
        docker_differences={name: _version(f"dockerImages.differences.{name}", entry.get("version"))
                            for name, entry in differences.items()},
        docker_difference_reasons={name: entry.get("reason", "") for name, entry in differences.items()},
        servers={name: _version(f"servers.{name}", servers[name]) for name in SERVERS},
    )


def load(path: Path = MANIFEST_PATH) -> Toolchain:
    try:
        return parse(json.loads(path.read_text()))
    except (OSError, json.JSONDecodeError) as error:
        raise ToolchainManifestError(f"cannot read {path}: {error}") from error


TOOLCHAIN = load()
