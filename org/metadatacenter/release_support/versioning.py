"""CEDAR release versioning."""
from __future__ import annotations
from org.metadatacenter.release_support.layout import development_tool
from org.metadatacenter.release_support.parallel import checked_map
from pathlib import Path
import datetime as dt
import json
import re
import shutil
from org.metadatacenter.release_support.errors import (
    ReleaseError,
)
from org.metadatacenter.release_support.hashes import (
    _file_sha256,
)
from org.metadatacenter.release_support.policy import (
    LICENSE_COPYRIGHT_RE,
    LICENSE_FILE_NAME,
    MAVEN_GENERATED_VERSION_FILES,
    NEXT_DEVELOPMENT_VERSION_FILES,
    NEXT_VERSION_RE,
    NPM_VERSION_SURFACES,
    _development_only_candidates,
    exact_marker,
    maven_dependency_version,
)
from org.metadatacenter.release_support.state import (
    ReleaseState,
)
from org.metadatacenter.release_support.workspace import (
    ReleaseWorkspacePreparer,
)


class ReleaseVersionPreparer:
    """Create release and next-development source variants from the same train commits."""

    def __init__(self, state: ReleaseState, workspace_preparer=None):
        self.state = state
        self.workspace_preparer = workspace_preparer or ReleaseWorkspacePreparer(state)

    @staticmethod
    def _write_json(path: Path, value: dict) -> None:
        path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")

    @classmethod
    def _stamp_npm_surface(cls, root: Path, relative: str, old: str, new: str) -> set[str]:
        surface = root if relative == "." else root / relative
        manifest_path = surface / "package.json"
        lock_path = surface / "package-lock.json"
        try:
            package = json.loads(manifest_path.read_bytes())
            lock = json.loads(lock_path.read_bytes())
        except (OSError, json.JSONDecodeError) as error:
            raise ReleaseError(f"cannot read npm version surface {surface}: {error}") from error
        if package.get("version") != old:
            raise ReleaseError(
                f"{manifest_path} version is {package.get('version')!r}, expected train source {old}"
            )
        if lock.get("version") != old:
            raise ReleaseError(
                f"{lock_path} version is {lock.get('version')!r}, expected train source {old}"
            )
        lock_root = (lock.get("packages") or {}).get("")
        if not isinstance(lock_root, dict) or lock_root.get("version") != old:
            raise ReleaseError(f"{lock_path} root package does not have train source version {old}")
        package["version"] = new
        lock["version"] = new
        lock_root["version"] = new
        cls._write_json(manifest_path, package)
        cls._write_json(lock_path, lock)
        prefix = "" if relative == "." else f"{relative}/"
        return {f"{prefix}package.json", f"{prefix}package-lock.json"}

    @staticmethod
    def _replace_exact(path: Path, old: str, new: str) -> bool:
        content = path.read_bytes()
        stamped, count = exact_marker(old).subn(lambda _match: new.encode(), content)
        if not count:
            return False
        path.write_bytes(stamped)
        return True

    @classmethod
    def _stamp_maven(cls, root: Path, old: str, new: str) -> set[str]:
        changed = set()
        for path in sorted(root.rglob("pom.xml")):
            if cls._replace_exact(path, old, new):
                changed.add(path.relative_to(root).as_posix())
        if not changed:
            raise ReleaseError(f"{root.name} has no Maven version {old} to stamp")
        for relative, pattern in MAVEN_GENERATED_VERSION_FILES.get(root.name, {}).items():
            path = root / relative
            old_marker = pattern.format(old).encode()
            new_marker = pattern.format(new).encode()
            try:
                content = path.read_bytes()
            except OSError as error:
                raise ReleaseError(f"cannot read tracked generated version file {path}: {error}") from error
            if content.count(old_marker) != 1:
                raise ReleaseError(
                    f"{path} does not contain exactly one generated API version {old}"
                )
            path.write_bytes(content.replace(old_marker, new_marker))
            changed.add(relative)
        return changed

    @staticmethod
    def _stamp_next_development_files(
        repository: str, root: Path, old: str, new: str,
    ) -> set[str]:
        """Point each dependency NEXT_DEVELOPMENT_VERSION_FILES names at the next version.

        Only the named dependencies move, and each must name the train source version exactly
        once. Any other version in the file is the repository's own.
        """
        changed = set()
        for relative, artifacts in NEXT_DEVELOPMENT_VERSION_FILES[repository].items():
            path = root / relative
            try:
                content = path.read_bytes()
            except OSError as error:
                raise ReleaseError(
                    f"cannot read next-development version file {path}: {error}") from error
            for artifact in artifacts:
                pattern = maven_dependency_version(artifact, old)
                if len(pattern.findall(content)) != 1:
                    raise ReleaseError(
                        f"{path} does not name {artifact} at train source version {old} "
                        "exactly once"
                    )
                content = pattern.sub(
                    lambda match: match.group(1) + new.encode() + match.group(2), content)
            path.write_bytes(content)
            changed.add(relative)
        return changed

    @classmethod
    def _stamp_development(cls, root: Path, old: str, new: str) -> set[str]:
        relative = "bin/util/set-env-generic.sh"
        path = root / relative
        changed = cls._replace_exact(
            path,
            f"export CEDAR_VERSION={old}",
            f"export CEDAR_VERSION={new}",
        )
        if not changed:
            raise ReleaseError(f"{path} does not declare train source version {old}")
        return {relative}

    @classmethod
    def _stamp_docker_build(
        cls, root: Path, old: str, new: str, frontend_defaults: dict | None = None,
    ) -> set[str]:
        changed = set()
        for path in sorted(root.rglob("Dockerfile")):
            if cls._replace_exact(
                path,
                f"ENV CEDAR_VERSION={old}",
                f"ENV CEDAR_VERSION={new}",
            ):
                changed.add(path.relative_to(root).as_posix())
        base = root / "bin" / "cedar-images-base.sh"
        for variable in ("IMAGE_VERSION", "CEDAR_MAVEN_VERSION"):
            if not cls._replace_exact(
                base,
                f"export {variable}={old}",
                f"export {variable}={new}",
            ):
                raise ReleaseError(
                    f"{base} does not declare {variable} at train source version {old}")
            changed.add(base.relative_to(root).as_posix())
        for variable, value in sorted((frontend_defaults or {}).items()):
            cls._replace_default(base, variable, value)
        if not changed:
            raise ReleaseError(f"{root.name} has no Docker version {old} to stamp")
        return changed

    @staticmethod
    def _replace_default(base: Path, variable: str, value: str) -> bool:
        """Point one `export VARIABLE=` line at a new value, whatever it named before.

        The compatibility defaults name whichever development packages the last operator pinned,
        so unlike the two version variables they cannot be matched by their old value. A
        variable the train's inputs name but the script does not declare is a configuration
        drift the release must not paper over.
        """
        content = base.read_text(encoding="utf-8")
        pattern = re.compile(rf"^export {re.escape(variable)}=.*$", re.MULTILINE)
        matches = pattern.findall(content)
        if len(matches) != 1:
            raise ReleaseError(
                f"{base} must declare {variable} exactly once; the train's Docker inputs name it "
                f"and found {len(matches)} declaration(s)")
        replacement = f"export {variable}={value}"
        if matches[0] == replacement:
            return False
        # A function, because a replacement string would have its backslashes interpreted.
        base.write_text(pattern.sub(lambda _match: replacement, content), encoding="utf-8")
        return True

    @classmethod
    def _stamp_docker_deploy(cls, root: Path, old: str, new: str) -> set[str]:
        changed = set()
        for path in sorted(root.rglob(".env")):
            if cls._replace_exact(
                path,
                f"CEDAR_DOCKER_VERSION={old}",
                f"CEDAR_DOCKER_VERSION={new}",
            ):
                changed.add(path.relative_to(root).as_posix())
        if not changed:
            raise ReleaseError(f"{root.name} has no deployment version {old} to stamp")
        return changed

    @classmethod
    def _stamp_license(cls, root: Path, year: str) -> set[str]:
        """Move the copyright year forward so releases, rather than January, keep it current.

        Only the year moves, and only on a copyright line of the shape preflight recognised.
        A licence that does not carry one is left alone rather than rewritten to a guess.
        """
        path = root / LICENSE_FILE_NAME
        if not path.is_file():
            return set()
        text = path.read_text(encoding="utf-8")
        match = LICENSE_COPYRIGHT_RE.search(text)
        if match is None or match.group(1) == year:
            return set()
        path.write_text(text[:match.start(1)] + year + text[match.end(1):], encoding="utf-8")
        return {LICENSE_FILE_NAME}

    @classmethod
    def _stamp_repository(
        cls,
        repository: str,
        root: Path,
        old: str,
        new: str,
        maven_repositories: set[str],
        copyright_year: str,
        docker_frontend_defaults: dict | None = None,
    ) -> set[str]:
        changed = cls._stamp_license(root, copyright_year)
        return changed | cls._stamp_versions(
            repository, root, old, new, maven_repositories, docker_frontend_defaults,
        )

    @classmethod
    def _stamp_versions(
        cls,
        repository: str,
        root: Path,
        old: str,
        new: str,
        maven_repositories: set[str],
        docker_frontend_defaults: dict | None = None,
    ) -> set[str]:
        if repository in maven_repositories:
            return cls._stamp_maven(root, old, new)
        if repository in NPM_VERSION_SURFACES:
            changed = set()
            for relative in NPM_VERSION_SURFACES[repository]:
                changed.update(cls._stamp_npm_surface(root, relative, old, new))
            return changed
        if repository == "cedar-development":
            return cls._stamp_development(root, old, new)
        if repository == "cedar-docker-build":
            return cls._stamp_docker_build(root, old, new, docker_frontend_defaults)
        if repository == "cedar-docker-deploy":
            return cls._stamp_docker_deploy(root, old, new)
        return set()

    def _ensure_clone(self, repository: str, revision: str, destination: Path) -> None:
        if (destination / ".git").exists():
            actual = self.workspace_preparer._run([
                "git", "-C", str(destination), "rev-parse", "HEAD",
            ])
            if actual != revision:
                raise ReleaseError(
                    f"existing isolated clone for {repository} is {actual}, expected {revision}"
                )
            return
        self.workspace_preparer._clone(repository, revision, destination)

    def _actual_changes(self, root: Path) -> set[str]:
        changed = set(filter(None, self.workspace_preparer._run([
            "git", "-C", str(root), "diff", "--name-only", "HEAD", "--",
        ]).splitlines()))
        untracked = set(filter(None, self.workspace_preparer._run([
            "git", "-C", str(root), "ls-files", "--others", "--exclude-standard",
        ]).splitlines()))
        return changed | untracked

    @classmethod
    def _refresh_train_audit_baselines(cls, workspace: Path) -> bool:
        config_path = development_tool(workspace, "build", "frontend-train.json")
        if not config_path.is_file():
            return False
        try:
            config = json.loads(config_path.read_bytes())
        except (OSError, json.JSONDecodeError) as error:
            raise ReleaseError(f"cannot read train audit baselines {config_path}: {error}") from error
        baselines = config.get("auditBaselines")
        if not isinstance(baselines, list) or not baselines:
            raise ReleaseError(f"{config_path} has no npm audit baselines")
        changed = False
        for baseline in baselines:
            if not isinstance(baseline, dict):
                raise ReleaseError(f"{config_path} contains an invalid npm audit baseline")
            repository = baseline.get("repository")
            relative = baseline.get("lock")
            if not isinstance(repository, str) or not isinstance(relative, str):
                raise ReleaseError(f"{config_path} contains an unnamed npm audit baseline")
            lock = workspace / repository / relative
            if not lock.is_file():
                # CEE and the TypeScript model publish independently and are deliberately
                # absent from a CEDAR release workspace; their source locks did not move.
                continue
            digest = _file_sha256(lock)
            if baseline.get("sha256") != digest:
                baseline["sha256"] = digest
                changed = True
        if changed:
            cls._write_json(config_path, config)
        return changed

    def prepare(self, manifest: dict) -> dict:
        frontend = manifest.get("frontendPreparation", {})
        release_workspace = Path(frontend.get("workspace", ""))
        if not release_workspace.is_dir():
            raise ReleaseError("release frontend workspace is missing")
        attempt = release_workspace.parent
        next_workspace = attempt / "next-workspace"
        release_repositories = manifest.get("releaseRepositories")
        repositories = manifest.get("sourceRepositories")
        maven_repositories = set(manifest.get("mavenRepositories", []))
        if not isinstance(release_repositories, list) or not release_repositories:
            raise ReleaseError("release manifest has no release repository set")
        if not isinstance(repositories, dict):
            raise ReleaseError("release manifest has no source repository inventory")
        old = manifest.get("sourceVersion")
        if not isinstance(old, str) or not NEXT_VERSION_RE.fullmatch(old):
            raise ReleaseError("release manifest has no explicit train source SNAPSHOT version")
        release_version = manifest["releaseVersion"]
        next_version = manifest["nextDevelopmentVersion"]
        copyright_year = str(dt.datetime.fromisoformat(manifest["createdAt"]).year)
        if old == next_version:
            raise ReleaseError("next development version must differ from the train source version")

        clones = [(repository, revision, next_workspace / repository)
                  for repository, revision in repositories.items()]
        clones += [(repository, repositories.get(repository), release_workspace / repository)
                   for repository in release_repositories]
        checked_map(lambda clone: self._ensure_clone(*clone), clones)

        if "cedar-artifact-library" in maven_repositories:
            # Java reads these shared fixtures beside the library. The train pins their
            # exact bytes in the TypeScript clone, which exists only in next-workspace.
            model = next_workspace / "cedar-model-typescript-library"
            folder = "cedar-test-artifacts/contracts/fhir/exchange"
            for workspace in (release_workspace, next_workspace):
                self.workspace_preparer._run([
                    "git", "-C", str(model), "checkout-index",
                    f"--prefix={workspace.resolve().as_posix()}/", "--",
                    f"{folder}/manifest.json", f"{folder}/cases.json", f"{folder}/resolver-fixtures.json",
                ])

        cee_allowed_by_repo: dict[str, set[str]] = {}
        for consumer in [*manifest["cee"]["consumers"], *manifest.get('componentWiring', [])]:
            cee_allowed_by_repo.setdefault(consumer["repository"], set()).update({
                consumer["manifest"], consumer["lock"],
            })

        for repository, relative_paths in cee_allowed_by_repo.items():
            for relative in relative_paths:
                source = release_workspace / repository / relative
                destination = next_workspace / repository / relative
                expected = next(
                    record[f"{kind}Sha256"]
                    for record in [*frontend["consumers"], *frontend.get('components', [])]
                    if record["repository"] == repository
                    for kind in ("manifest", "lock")
                    if record[kind] == relative
                )
                if _file_sha256(source) != expected:
                    raise ReleaseError(f"prepared CEE consumer changed before version stamping: {source}")
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)

        docker_frontend_defaults = manifest.get("dockerFrontendDefaults") or {}
        # Captured repositories outside the release, whose next-development files alone move.
        development_only = _development_only_candidates(manifest)
        variants = {}
        for variant, workspace, target in (
            ("release", release_workspace, release_version),
            ("nextDevelopment", next_workspace, next_version),
        ):
            records = {}
            stamped_by_repository = {}
            for repository in release_repositories:
                root = workspace / repository
                stamped_by_repository[repository] = self._stamp_repository(
                    repository, root, old, target, maven_repositories, copyright_year,
                    docker_frontend_defaults.get(variant),
                )
            variant_repositories = list(release_repositories)
            if variant == "nextDevelopment":
                for repository in development_only:
                    stamped_by_repository[repository] = self._stamp_next_development_files(
                        repository, workspace / repository, old, target,
                    )
                    variant_repositories.append(repository)
            if self._refresh_train_audit_baselines(workspace):
                stamped_by_repository.setdefault("cedar-development", set()).add(
                    development_tool(workspace, "build", "frontend-train.json").relative_to(
                        workspace / "cedar-development").as_posix())
            for repository in variant_repositories:
                root = workspace / repository
                stamped = stamped_by_repository[repository]
                allowed = set(stamped)
                allowed.update(cee_allowed_by_repo.get(repository, set()))
                actual = self._actual_changes(root)
                unexpected = sorted(actual - allowed)
                missing = sorted(allowed - actual)
                if unexpected or missing:
                    raise ReleaseError(
                        f"{variant} stamping produced an invalid change set for {repository}: "
                        f"unexpected={unexpected}, missing={missing}"
                    )
                records[repository] = {
                    "revision": repositories[repository],
                    "changedFiles": sorted(actual),
                    "fileSha256": {
                        relative: _file_sha256(root / relative)
                        for relative in sorted(actual)
                    },
                }
            variants[variant] = {
                "version": target,
                "workspace": str(workspace),
                "repositories": records,
            }
        return {
            "preparedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
            "sourceVersion": old,
            **variants,
        }
