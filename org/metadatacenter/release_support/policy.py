"""CEDAR release policy."""
from __future__ import annotations
from dataclasses import dataclass
import re
from org.metadatacenter.release_support.toolchain_manifest import TOOLCHAIN
from org.metadatacenter.release_support.errors import (
    ReleaseError,
)


PUBLIC_NPM_REGISTRY = "https://registry.npmjs.org/"


DEV_CEE_NAME = "@org.metadatacenter/cedar-embeddable-editor"


PUBLIC_CEE_NAME = "cedar-embeddable-editor"


STABLE_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


NEXT_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+-SNAPSHOT$")


SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


DEV_MODEL_SPEC_RE = re.compile(
    rb"npm:@org\.metadatacenter/cedar-model-typescript-library@"
    rb"[0-9]+\.[0-9]+\.[0-9]+-dev\.[0-9A-Za-z.-]+"
)


LOAD_TRACE_RE = re.compile(
    rb"20[0-9]{2}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}"
    rb"(?: [0-9a-f]{7,40})?"
)


REQUIRED_CEE_FILES = {
    "bundle-manifest.json",
    "cedar-embeddable-editor.d.ts",
    "cedar-embeddable-editor.js",
    "package.json",
}


# A CEE package ships one browser bundle per font strategy, each with a manifest recording the
# bytes and digest it was built from. The host-fonts bundle arrived in 2.0.16, carrying no
# embedded text-font data for a host that provides its own, so a package cut before it has only
# the first pair. The first is required; a later one is proved exactly like it when the package
# has it, and a manifest without its bundle is a broken package rather than an older one.
CEE_BUNDLE_PAIRS = (
    ("cedar-embeddable-editor.js", "bundle-manifest.json"),
    ("cedar-embeddable-editor.host-fonts.js", "bundle-manifest.host-fonts.json"),
    ("integration.mjs", "integration-manifest.json"),
)


@dataclass(frozen=True)
class PublicComponent:
    """A Web Component, other than CEE, that the release pins at a public npmjs version.

    The train builds and tests each one as a development package, and the release names the
    public version the operator publishes from the same source. The release proves the public
    package a promotion of the train's before it pins it into any consumer.
    """

    id: str
    label: str
    repository: str
    development_name: str
    public_name: str

    @property
    def option(self) -> str:
        return f"--{self.id}-version"

    @property
    def bundle_pairs(self) -> tuple[tuple[str, str], ...]:
        return (
            (f"{self.public_name}.js", "bundle-manifest.json"),
            (f"{self.public_name}.host-fonts.js", "bundle-manifest.host-fonts.json"),
            ("integration.mjs", "integration-manifest.json"),
        )

    @property
    def required_files(self) -> set[str]:
        return {
            "package.json", "CHANGELOG.md", "bundle-manifest.json",
            f"{self.public_name}.js", f"{self.public_name}.d.ts",
        }


PUBLIC_COMPONENTS = (
    PublicComponent(
        "ced", "CED", "cedar-embeddable-designer",
        "@org.metadatacenter/cedar-embeddable-designer", "cedar-embeddable-designer"),
    PublicComponent(
        "cevcd", "CEVCD", "cedar-embeddable-value-constraint-designer",
        "@org.metadatacenter/cedar-embeddable-value-constraint-designer",
        "cedar-embeddable-value-constraint-designer"),
)


# Repositories that publish on a cadence and a version of their own: the four `cedarcli release
# npm` releases to npmjs, and the design tokens, whose development packages the trains and
# `cedarcli publish components` publish. The platform release writes none of their main branches,
# develop branches or tags; it pins the packages they publish. The repository registry marks the
# same set `skip_from_release`, and a test holds the two equal.
INDEPENDENT_RELEASE_REPOSITORIES = {
    "cedar-design-tokens",
    "cedar-embeddable-editor",
    "cedar-model-typescript-library",
    *(component.repository for component in PUBLIC_COMPONENTS),
}


# Files in an independent repository that name CEDAR's Maven development version, with the
# artifacts each one names. The repository takes no release commit, tag or main, but these
# versions have to follow develop. The TypeScript model library ships its conformance POM in its
# package, and CED's conformance gate resolves the two libraries it names from Nexus, so a POM
# left at the superseded snapshot names a version develop no longer builds. The next-development
# variant therefore stamps each one, and the release commits the result onto that repository's
# develop as it stands at integration. The repository is not frozen. The release refuses only
# when develop has changed one of these files since the train captured it.
NEXT_DEVELOPMENT_VERSION_FILES = {
    "cedar-model-typescript-library": {
        "tools/conformance/pom.xml": (
            "cedar-model-validation-library",
            "cedar-artifact-library",
        ),
    },
}


def maven_dependency_version(artifact: str, version: str) -> re.Pattern:
    """The version element of one dependency in a POM, found by the artifact it follows."""
    return re.compile(
        rb"(<artifactId>" + re.escape(artifact.encode()) + rb"</artifactId>\s*<version>)"
        + re.escape(version.encode()) + rb"(</version>)"
    )


def exact_marker(marker: str) -> re.Pattern:
    """A version, or an assignment of one, that is not part of a longer version or name.

    `2.9.4-SNAPSHOT` is found neither in `12.9.4-SNAPSHOT` nor in `2.9.4-SNAPSHOT.1`. A full stop
    that ends a sentence is no part of the version before it.
    """
    return re.compile(rb"(?<![\w.-])" + re.escape(marker.encode()) + rb"(?![\w-]|\.\w)")


# The Node release, the JDK major and their checksums are declared once, in toolchain.json.
REQUIRED_NODE_VERSION = f"v{TOOLCHAIN.node_version}"


NPM_VERSION_SURFACES = {
    "cedar-template-editor": ["."],
    "cedar-workspace": ["."],
    "cedar-template-designer": ["."],
    "cedar-openview": ["cedar-openview-src", "cedar-openview-dist"],
    "cedar-content-distribution": ["."],
    "cedar-monitoring": ["cedar-monitoring-src", "cedar-monitoring-dist"],
    "cedar-bridging": ["cedar-bridging-src", "cedar-bridging-dist"],
    "cedar-component-demo": [
        "cedar-cee-demo-angular-src",
        "cedar-cee-demo-angular-dist",
        "cedar-cee-demo-ember-src",
        "cedar-cee-demo-react",
    ],
}


LICENSE_FILE_NAME = "license.txt"


LICENSE_COPYRIGHT_RE = re.compile(r"^Copyright \(c\) (\d{4}),", re.MULTILINE)


MAVEN_GENERATED_VERSION_FILES = {
    "cedar-artifact-server": {
        "cedar-artifact-server-application/src/main/resources/assets/swagger-api/swagger.json": (
            '"version" : "{}"'
        ),
        "cedar-artifact-server-application/src/main/resources/assets/swagger-api/swagger.yaml": (
            "version: {}"
        ),
    },
    "cedar-bridge-server": {
        "cedar-bridge-server-application/src/main/resources/assets/swagger-api/swagger.json": (
            '"version" : "{}"'
        ),
        "cedar-bridge-server-application/src/main/resources/assets/swagger-api/swagger.yaml": (
            "version: {}"
        ),
    },
    "cedar-group-server": {
        "cedar-group-server-application/src/main/resources/assets/swagger-api/swagger.json": (
            '"version" : "{}"'
        ),
        "cedar-group-server-application/src/main/resources/assets/swagger-api/swagger.yaml": (
            "version: {}"
        ),
    },
    "cedar-messaging-server": {
        "cedar-messaging-server-application/src/main/resources/assets/swagger-api/swagger.json": (
            '"version" : "{}"'
        ),
        "cedar-messaging-server-application/src/main/resources/assets/swagger-api/swagger.yaml": (
            "version: {}"
        ),
    },
    "cedar-monitor-server": {
        "cedar-monitor-server-application/src/main/resources/assets/swagger-api/swagger.json": (
            '"version" : "{}"'
        ),
        "cedar-monitor-server-application/src/main/resources/assets/swagger-api/swagger.yaml": (
            "version: {}"
        ),
    },
    "cedar-openview-server": {
        "cedar-openview-server-application/src/main/resources/assets/swagger-api/swagger.json": (
            '"version" : "{}"'
        ),
        "cedar-openview-server-application/src/main/resources/assets/swagger-api/swagger.yaml": (
            "version: {}"
        ),
    },
    "cedar-repo-server": {
        "cedar-repo-server-application/src/main/resources/assets/swagger-api/swagger.json": (
            '"version" : "{}"'
        ),
        "cedar-repo-server-application/src/main/resources/assets/swagger-api/swagger.yaml": (
            "version: {}"
        ),
    },
    "cedar-user-server": {
        "cedar-user-server-application/src/main/resources/assets/swagger-api/swagger.json": (
            '"version" : "{}"'
        ),
        "cedar-user-server-application/src/main/resources/assets/swagger-api/swagger.yaml": (
            "version: {}"
        ),
    },
    "cedar-worker-server": {
        "cedar-worker-server-application/src/main/resources/assets/swagger-api/swagger.json": (
            '"version" : "{}"'
        ),
        "cedar-worker-server-application/src/main/resources/assets/swagger-api/swagger.yaml": (
            "version: {}"
        ),
    },
    "cedar-resource-server": {
        "cedar-resource-server-application/src/main/resources/assets/swagger-api/swagger.json": (
            '"version" : "{}"'
        ),
        "cedar-resource-server-application/src/main/resources/assets/swagger-api/swagger.yaml": (
            "version: {}"
        ),
    },
    "cedar-terminology-server": {
        "cedar-terminology-server-application/src/main/resources/assets/swagger-api/swagger.json": (
            '"version" : "{}"'
        ),
        "cedar-terminology-server-application/src/main/resources/assets/swagger-api/swagger.yaml": (
            "version: {}"
        ),
    },
}


from org.metadatacenter.frontend_inventory import ReleaseSurfaces
FRONTEND_BUILD_SURFACES = ReleaseSurfaces()


MAVEN_RELEASE_REPOSITORY = "https://nexus.bmir.stanford.edu/repository/releases/"


MAVEN_SNAPSHOT_REPOSITORY = "https://nexus.bmir.stanford.edu/repository/snapshots/"


NPM_RELEASE_SURFACES = [
    {"id": "template-editor", "repository": "cedar-template-editor", "directory": "."},
    {"id": "workspace", "repository": "cedar-workspace", "directory": "."},
    {
        "id": "template-designer", "repository": "cedar-template-designer", "directory": ".",
        # The Designer serves the components it stages from its dependencies into these two
        # directories, which Git ignores, and its image refuses a package without them. A train
        # packs them as overlays of its prepared build; the release stages them in its own
        # validation and packs the bytes that step recorded.
        "stagedBuild": {
            "command": ["npm", "run", "prepare:components"],
            "outputs": ["app/components", "app/host"],
        },
    },
    {
        "id": "openview", "repository": "cedar-openview", "directory": "cedar-openview-dist",
        "buildOutput": "cedar-openview-src/dist/cedar-openview",
        "preserveFiles": ["README.md", "license.txt", "package-lock.json", "package.json"],
        "packedRuntimeDirectories": ["node_modules"],
        "ceeRuntime": {
            "assetManifest": "cedar-openview-src/angular.json",
            "source": (
                "cedar-openview-src/node_modules/cedar-embeddable-editor/"
                "cedar-embeddable-editor.host-fonts.js"
            ),
            "distribution": (
                "node_modules/cedar-embeddable-editor/cedar-embeddable-editor.host-fonts.js"
            ),
            "replacements": [
                [
                    "https://terminology.metadatacenter.orgx/",
                    "https://terminology.metadatacenter.org/",
                ],
                [
                    "https://bridge.metadatacenter.orgx/",
                    "https://bridge.metadatacenter.org/",
                ],
            ],
        },
    },
    {"id": "content", "repository": "cedar-content-distribution", "directory": "."},
    {
        "id": "monitoring", "repository": "cedar-monitoring",
        "directory": "cedar-monitoring-dist",
        "buildOutput": "cedar-monitoring-src/dist/cedar-monitoring",
        "preserveFiles": ["README.md", "license.txt", "package-lock.json", "package.json"],
    },
    {
        "id": "bridging", "repository": "cedar-bridging", "directory": "cedar-bridging-dist",
        "buildOutput": "cedar-bridging-src/dist/cedar-bridging",
        "preserveFiles": ["README.md", "license.txt", "package-lock.json", "package.json"],
    },
    {
        "id": "cee-demo-angular", "repository": "cedar-component-demo",
        "directory": "cedar-cee-demo-angular-dist",
        "buildOutput": "cedar-cee-demo-angular-src/dist/cedar-cee-demo-angular-src/browser",
        "preserveFiles": ["README.md", "license.txt", "package-lock.json", "package.json"],
    },
]


def _integration_repositories(manifest: dict) -> list[str]:
    """Repositories whose release commit the release integrates into main and develop.

    `_development_only_repositories` names the others whose remote refs it changes.
    """
    repositories = list(manifest.get("releaseRepositories", []))
    for consumer in manifest.get("cee", {}).get("consumers", []):
        repository = consumer.get("repository") if isinstance(consumer, dict) else None
        if isinstance(repository, str) and repository not in repositories:
            repositories.append(repository)
    return repositories


def _development_only_repositories(manifest: dict) -> list[str]:
    """Captured repositories outside the release whose develop alone the release advances.

    Once versions are prepared, the prepared record decides, so a release prepared before a
    repository joined NEXT_DEVELOPMENT_VERSION_FILES resumes exactly as it was prepared. Before
    then, the policy and the captured source decide.
    """
    release = set(manifest.get("releaseRepositories", []))
    prepared = manifest.get("versionPreparation", {}).get(
        "nextDevelopment", {}).get("repositories")
    if isinstance(prepared, dict):
        return [repository for repository in prepared if repository not in release]
    return _development_only_candidates(manifest)


def _development_only_candidates(manifest: dict) -> list[str]:
    """The repositories NEXT_DEVELOPMENT_VERSION_FILES names that this release captured."""
    release = set(manifest.get("releaseRepositories", []))
    sources = manifest.get("sourceRepositories") or {}
    return [
        repository for repository in NEXT_DEVELOPMENT_VERSION_FILES
        if repository in sources and repository not in release
    ]


RETRYABLE_TRANSPORT_TEXT = (
    "connection reset",
    "connection refused",
    "connection timed out",
    "operation timed out",
    "temporary failure in name resolution",
    "could not resolve host",
    "remote end hung up unexpectedly",
    "unexpected disconnect",
    "tls connection was non-properly terminated",
    "ssl_error_syscall",
    "stream error in the http/2 framing layer",
    "rpc failed; curl 92",
)


# Server-side faults GitHub reports while it accepts a push. The ref guards that make a git
# push safe to retry after a lost response make these safe as well.
RETRYABLE_GIT_SERVER_TEXT = (
    "fatal error in commit_refs_rules",
)


def _validate_stable_version(value: str, label: str) -> str:
    if not STABLE_VERSION_RE.fullmatch(value or ""):
        raise ReleaseError(f"invalid {label} {value!r}; expected MAJOR.MINOR.PATCH")
    return value


def _stable_version_key(value: str) -> tuple[int, int, int]:
    return tuple(int(part) for part in value.split("."))


ABANDONABLE_RELEASE_PHASES = frozenset({
    "started",
    "preparing-frontends", "frontend-preparation-failed", "frontends-prepared",
    "preparing-versions", "version-preparation-failed", "versions-prepared",
    "validating-builds", "build-validation-failed", "builds-validated",
    "creating-local-refs", "local-ref-creation-failed", "local-refs-created",
})


# Variables the CEDAR profile defines and the Maven suites read. A build started without
# them fails deep inside Dropwizard configuration with UndefinedEnvironmentVariableException.
PROFILE_REQUIRED_VARIABLES = (
    "CEDAR_HOME",
    "CEDAR_HOST",
    "CEDAR_DEVELOP_HOME",
    "CEDAR_NET_GATEWAY",
    "CEDAR_FRONTEND_TARGET",
)


PROFILE_COMMAND = ("CEDAR_PROFILE=develop source "
                   "$CEDAR_HOME/cedar-development/bin/templates/cedar-profile-native.sh")


# javac earns its place beside java below: the version probe runs `java -version`, which a
# JRE-only host satisfies while still being unable to compile anything. That is not hypothetical
# - openjdk-*-jre-headless is exactly what apt offers when `java` is not found, so a reprovisioned
# build host lands there by default and the absent compiler surfaces minutes into a release as a
# Maven failure rather than as a missing toolchain.
REQUIRED_TOOLS = ("git", "javac", "mvn", "node", "npm")


REQUIRED_JAVA_MAJOR = TOOLCHAIN.java_major


# Where Homebrew keeps its Node when the shell's default node is another version: Apple silicon
# first, then Intel. Homebrew's unversioned formula is the release's Node line today; once it moves
# past that line, its version no longer matches and the CLI provisions Node from nodejs.org.
NODE_CANDIDATE_DIRECTORIES = (
    "/opt/homebrew/opt/node/bin",
    "/usr/local/opt/node/bin",
)


# The release's Node as nodejs.org publishes it, for the hosts CEDAR builds on, which the CLI
# provisions when no installed Node is REQUIRED_NODE_VERSION. The checksums are the entries of that
# version's SHASUMS256.txt, recorded in toolchain.json so a download is checked against this
# repository rather than against a file served by the same host. They change with the version.
NODE_DIST_URL = TOOLCHAIN.node_dist
REQUIRED_NODE_ARCHIVE_SHA256 = dict(TOOLCHAIN.node_sha256)


LINUX_JVM_ROOT = "/usr/lib/jvm"


# Calibrated allocations for one clean release workspace. The final requirement
# is derived from the manifest's repository/build counts; these are deliberately
# named so observed train footprints can tune the model without restoring a
# single opaque free-space threshold.
CHECKOUT_BYTES_PER_REPOSITORY = 48 * 1024 ** 2


MAVEN_BYTES_PER_REPOSITORY_VARIANT = 192 * 1024 ** 2


FRONTEND_BYTES_PER_SURFACE_VARIANT = 512 * 1024 ** 2


PUBLICATION_CACHE_AND_LOG_BYTES = 2 * 1024 ** 3


MINIMUM_SPACE_HEADROOM_BYTES = 4 * 1024 ** 3


SPACE_HEADROOM_PERCENT = 25


NEXUS_HOST = "https://nexus.bmir.stanford.edu"


NEXUS_NPM_REGISTRY = f"{NEXUS_HOST}/repository/npm-cedar/"


# Nexus removes a prerelease from NEXUS_NPM_REGISTRY three days after upload and a release thirty
# days after. This registry has no cleanup policy and refuses a second upload of a version, so a
# release names it for every Nexus package its trees pin, and publishes its own packages there too.
NEXUS_NPM_RETAINED_REGISTRY = f"{NEXUS_HOST}/repository/npm-cedar-releases/"


# The cedar-images-base.sh declaration naming the registry the frontend images install from. A
# release tree points it at NEXUS_NPM_RETAINED_REGISTRY.
DOCKER_NPM_REGISTRY_VARIABLE = "CEDAR_NPM_REGISTRY"


# Anonymous callers receive 403 from this endpoint, so a 200 proves the configured
# credentials authenticate. It does not prove the deploy privilege on a given
# repository, which only a write can establish.
NEXUS_AUTHENTICATED_ENDPOINT = f"{NEXUS_HOST}/service/rest/v1/status/check"


NEXUS_WRITABLE_ENDPOINT = f"{NEXUS_HOST}/service/rest/v1/status/writable"


# The status endpoints answer from the web tier and stay green while every repository
# behind them fails, so the check that decides whether a release can publish reads
# something a release actually reads. Use retained release metadata: snapshot
# cleanup can legitimately remove all parent snapshot metadata without an outage.
NEXUS_REPOSITORY_PROBE = (
    f"{NEXUS_HOST}/repository/releases/org/metadatacenter/cedar-parent/maven-metadata.xml"
)


# Files a Maven build regenerates with the project version inside. Every match must be
# declared in MAVEN_GENERATED_VERSION_FILES, or the prepared-file guard trips mid-build.
GENERATED_VERSION_FILE_GLOBS = (
    "*/src/main/resources/assets/swagger-api/swagger.json",
    "*/src/main/resources/assets/swagger-api/swagger.yaml",
)


ACCEPT_RED_DEVELOP_HELP = (
    "Accept one repository's red develop by naming the exact run, as <repository>=<run-id>"
)


ACCEPT_RED_DEVELOPMENT_HELP = (
    "Accept one finished red run at a repository's integrated next-development commit by naming "
    "it, as <repository>=<run-id>"
)


ACCEPT_MAIN_ONLY_HELP = (
    "Accept replacing one repository's main-only files by naming the repository"
)
