"""The four packages CEDAR publishes to public npmjs outside the platform release."""
from __future__ import annotations

from dataclasses import dataclass
import re

PUBLIC_REGISTRY = "https://registry.npmjs.org/"
NEXUS_REGISTRY = "https://nexus.bmir.stanford.edu/repository/npm-cedar/"
NPM_ACCOUNT = "metadatacenter"
GITHUB_OWNER = "metadatacenter"
MODEL_PUBLIC_NAME = "cedar-model-typescript-library"
MODEL_DEV_NAME = "@org.metadatacenter/cedar-model-typescript-library"
STABLE_VERSION = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
DEV_MODEL_VERSION = re.compile(r"^\d+\.\d+\.\d+-dev\.[0-9A-Za-z.]+$")


@dataclass(frozen=True)
class NpmPackage:
    """What the route needs to know about one package, and nothing a package can derive itself.

    Each repository derives its publish identity from its version: a stable version stages the
    unscoped package for npmjs, a development version the scoped one for Nexus. The route therefore
    sets versions and pins and reads what the repository staged, rather than naming files.
    """

    id: str
    title: str
    repository: str
    public_name: str
    dev_name: str
    stage_directory: str
    installs: tuple[str, ...]
    gate: tuple[tuple[str, ...], ...]
    main_build: tuple[tuple[str, ...], ...]
    development_check: tuple[tuple[str, ...], ...]
    model_manifests: tuple[str, ...] = ()
    changelog: str | None = None
    load_trace: str | None = None
    published_manifest: str | None = None
    framework_demos: bool = False
    publishes_dev_package: bool = False

    @property
    def consumes_model(self) -> bool:
        return bool(self.model_manifests)

    @property
    def tag_prefix(self) -> str:
        return "release-"

    def tag(self, version: str) -> str:
        return f"{self.tag_prefix}{version}"

    @property
    def github(self) -> str:
        return f"{GITHUB_OWNER}/{self.repository}"


_CEE_LOAD_TRACE = (
    "src/app/modules/shared/components/cedar-embeddable-metadata-editor/"
    "cedar-embeddable-metadata-editor.component.ts"
)

PACKAGES: dict[str, NpmPackage] = {
    package.id: package
    for package in (
        NpmPackage(
            id="model",
            title="TypeScript model library",
            repository="cedar-model-typescript-library",
            public_name=MODEL_PUBLIC_NAME,
            dev_name=MODEL_DEV_NAME,
            stage_directory="dist",
            installs=(".",),
            gate=(
                ("npm", "run", "lint"),
                ("npm", "run", "typecheck"),
                ("npm", "run", "test:package"),
            ),
            main_build=(("npm", "run", "test:package"),),
            development_check=(("npm", "run", "test:package"),),
            published_manifest="package-dist.json",
            publishes_dev_package=True,
        ),
        NpmPackage(
            id="cee",
            title="CEE",
            repository="cedar-embeddable-editor",
            public_name="cedar-embeddable-editor",
            dev_name="@org.metadatacenter/cedar-embeddable-editor",
            stage_directory="dist-npm/cedar-embeddable-editor",
            installs=(".", "harness", "visual"),
            gate=(
                ("npm", "run", "build:production"),
                ("npm", "--prefix", "visual", "run", "bundle"),
                ("npm", "run", "package:npm:prebuilt"),
                ("npm", "run", "test:ci:nonvisual:prebuilt"),
            ),
            main_build=(
                ("npm", "run", "build:production"),
                ("npm", "--prefix", "visual", "run", "bundle"),
                ("npm", "run", "package:npm:prebuilt"),
            ),
            development_check=(
                ("npm", "run", "build:production"),
                ("npm", "--prefix", "visual", "run", "bundle"),
                ("npm", "run", "package:npm:prebuilt"),
            ),
            model_manifests=(".", "visual"),
            changelog="CHANGELOG.md",
            load_trace=_CEE_LOAD_TRACE,
            framework_demos=True,
            publishes_dev_package=True,
        ),
        NpmPackage(
            id="ced",
            title="CED",
            repository="cedar-embeddable-designer",
            public_name="cedar-embeddable-designer",
            dev_name="@org.metadatacenter/cedar-embeddable-designer",
            stage_directory="dist-npm/cedar-embeddable-designer",
            installs=(".", "browser"),
            gate=(("node", "scripts/test-gate.mjs", "prepare"),),
            main_build=(("npm", "run", "dist"),),
            development_check=(("npm", "run", "dist"),),
            model_manifests=(".",),
            changelog="CHANGELOG.md",
        ),
        NpmPackage(
            id="cevcd",
            title="CEVCD",
            repository="cedar-embeddable-value-constraint-designer",
            public_name="cedar-embeddable-value-constraint-designer",
            dev_name="@org.metadatacenter/cedar-embeddable-value-constraint-designer",
            stage_directory="dist-npm/cedar-embeddable-value-constraint-designer",
            installs=(".", "browser"),
            gate=(
                ("npm", "run", "lint"),
                ("npm", "run", "format:check"),
                ("npm", "run", "typecheck"),
                ("npm", "test"),
                ("npm", "run", "test:packaging"),
                ("npm", "run", "dist"),
            ),
            main_build=(("npm", "run", "dist"),),
            development_check=(("npm", "run", "dist"),),
            model_manifests=(".",),
            changelog="CHANGELOG.md",
        ),
    )
}

# The model is compiled into the other three, so it is released first. The other three do not
# build against one another, so their relative order is only a convention.
RELEASE_ORDER = ("model", "cee", "ced", "cevcd")
