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
A prerelease, such as "3.14.0rc1", comes before the version it leads to and matches no declaration.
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
    mysql_image_version: str
    keycloak_sha256: str
    test_differences: dict
    opensearch_digest: str
    docker_pins: str
    docker_differences: dict
    docker_difference_reasons: dict

    def image_version(self, server: str) -> str:
        if server == "mysql":
            return self.mysql_image_version
        return self.docker_differences.get(server, self.servers[server])

    @property
    def npm_tools_lock_digest(self) -> str:
        """Names the installed copy, so a changed lockfile installs beside the old one."""
        digest = hashlib.sha256()
        for name in ("package.json", "package-lock.json"):
            digest.update((NPM_TOOLS_DIRECTORY / name).read_bytes())
        return digest.hexdigest()[:12]


# A dotted version at the start of what a tool printed, and the marker a prerelease adds to it.
_FOUND = re.compile(
    r"\D*(\d+(?:\.\d+)*)(?P<prerelease>[-._+]?(?:alpha|beta|rc|pre|dev|snapshot|ea|nightly|[abm](?=\d)))?",
    re.IGNORECASE)


def _found(version: str | None) -> tuple[list[int], bool] | None:
    match = _FOUND.match(version or "")
    if not match:
        return None
    return [int(part) for part in match[1].split(".")], match["prerelease"] is not None


def version_matches(declared: str, found: str | None) -> bool:
    known = _found(found)
    if known is None:
        return False
    parts, prerelease = known
    wanted = [int(part) for part in declared.split(".")]
    return parts[:len(wanted)] == wanted and not prerelease


def version_at_least(minimum: str, found: str | None) -> bool:
    """Whether found is minimum or later, comparing each dotted part as a number."""
    known = _found(found)
    if known is None:
        return False
    parts, prerelease = known
    wanted = [int(part) for part in minimum.split(".")]
    width = max(len(parts), len(wanted))
    parts, wanted = (numbers + [0] * (width - len(numbers)) for numbers in (parts, wanted))
    return parts > wanted if prerelease else parts >= wanted


def _version(section: str, value) -> str:
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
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
    missing = [name for name in SERVERS if name not in servers]
    if missing:
        raise ToolchainManifestError(f"servers lacks {', '.join(missing)}")

    def exact(key, value, parts=3):
        if len(_version(key, value).split(".")) != parts:
            raise ToolchainManifestError(f"{key} must have {parts} version components")

    for name in SERVERS:
        exact(f"servers.{name}", servers[name], 2 if name == "mysql" else 3)
    exact("dockerImages.mysqlVersion", images.get("mysqlVersion"))
    if not images["mysqlVersion"].startswith(servers["mysql"] + "."):
        raise ToolchainManifestError("dockerImages.mysqlVersion must match servers.mysql")
    if not isinstance(images.get("keycloakSha256"), str) or not _SHA256.fullmatch(images["keycloakSha256"]):
        raise ToolchainManifestError("dockerImages.keycloakSha256 must be the archive SHA-256")
    if images.get("pins") != "cedar-docker-build/bin/cedar-images-base.sh":
        raise ToolchainManifestError("dockerImages.pins must name cedar-docker-build/bin/cedar-images-base.sh")

    def difference(scope, server, entry, fields):
        if not isinstance(entry, dict) or set(entry) != {"native", "reason", *fields}:
            raise ToolchainManifestError(f"{scope} requires native, reason and {', '.join(fields)}")
        if not isinstance(entry["reason"], str) or not entry["reason"].strip():
            raise ToolchainManifestError(f"{scope} requires a reason")
        if entry["native"] != servers[server]:
            raise ToolchainManifestError(f"review {scope} against servers.{server} {servers[server]}")
        for field in fields:
            exact(f"{scope}.{field}", entry[field], 2 if field == "selector" else 3)
        if fields == ("version",) and entry["version"] == servers[server]:
            raise ToolchainManifestError(f"remove redundant difference {scope}")

    differences = images.get("differences", {})
    if not isinstance(differences, dict):
        raise ToolchainManifestError("dockerImages.differences must be a mapping")
    for name, entry in differences.items():
        if name not in SERVERS:
            raise ToolchainManifestError(f"dockerImages.differences names no server: {name}")
        if name == "mysql":
            raise ToolchainManifestError("use dockerImages.mysqlVersion for the MySQL patch")
        difference(f"dockerImages.differences.{name}", name, entry, ("version",))
    scopes = {
        "large-store.mongodb": ("version",), "large-store.neo4j": ("version",),
        "embedded.mongodb": ("packageVersion", "selector"),
        "embedded.mysql": ("packageVersion", "version"),
        "embedded.redis": ("packageVersion",),
    }
    tests = data.get("testDifferences")
    required = {name for name in scopes if name.startswith("embedded.")}
    if not isinstance(tests, dict) or tests.keys() - scopes.keys() or required - tests.keys():
        raise ToolchainManifestError(f"testDifferences must declare the embedded providers and only use {', '.join(scopes)}")
    for scope, entry in tests.items():
        difference(scope, scope.split(".")[1], entry, scopes[scope])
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
        mysql_image_version=images["mysqlVersion"],
        keycloak_sha256=images["keycloakSha256"],
        test_differences=tests,
        opensearch_digest=images["opensearchDigest"],
        docker_pins=images["pins"],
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
