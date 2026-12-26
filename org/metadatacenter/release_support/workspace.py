"""CEDAR release workspace."""
from __future__ import annotations
from org.metadatacenter.release_support.layout import development_tool
from org.metadatacenter.util.InvocationContext import invocation_environment
from org.metadatacenter.util.SubprocessDiagnostics import describe_subprocess_failure
from pathlib import Path
import datetime as dt
import json
import re
import subprocess
from org.metadatacenter.release_support.errors import (
    ReleaseError,
)
from org.metadatacenter.release_support.hashes import (
    _file_sha256,
)
from org.metadatacenter.release_support.output import (
    console,
)
from org.metadatacenter.release_support.policy import (
    GIT_SHA_RE,
    NEXUS_HOST,
)
from org.metadatacenter.release_support.state import (
    ReleaseState,
)
from org.metadatacenter.release_support.transport import (
    _raise_command_failure,
)


def working_changes(git, root: Path) -> set[str]:
    """The files a checkout changes or adds against its head, read through `git._run`."""
    changed = git._run(["git", "-C", str(root), "diff", "--name-only", "HEAD", "--"])
    untracked = git._run(["git", "-C", str(root), "ls-files", "--others", "--exclude-standard"])
    return set(filter(None, [*changed.splitlines(), *untracked.splitlines()]))


class ReleaseWorkspacePreparer:
    """Prepare stable-CEE frontend inputs in clones of the train's exact commits."""

    def __init__(
        self, state: ReleaseState, command_runner=None, environment=None, *, verbose: bool = False,
    ):
        self.state = state
        self.command_runner = command_runner or subprocess.run
        self.environment = dict(invocation_environment() if environment is None else environment)
        self.verbose = verbose

    def next_attempt(self, release_version: str) -> Path:
        attempts = self.state.root / "attempts" / release_version
        number = 1
        if attempts.is_dir():
            used = [
                int(path.name) for path in attempts.iterdir()
                if path.is_dir() and path.name.isdigit()
            ]
            if used:
                number = max(used) + 1
        return attempts / f"{number:03d}"

    def _run(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        environment=None,
        stream: bool = False,
    ) -> str:
        try:
            result = self.command_runner(
                args,
                cwd=str(cwd) if cwd else None,
                env=self.environment if environment is None else environment,
                text=True,
                capture_output=True,
                check=False,
            )
        except OSError as error:
            raise ReleaseError(f"cannot run {args[0]}: {error}") from error
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            if result.returncode < 0 and not detail:
                detail = "the process produced no diagnostic output of its own"
            _raise_command_failure(
                args,
                f"command {describe_subprocess_failure(result.returncode)} "
                f"({' '.join(args)})",
                detail,
            )
        stdout = (result.stdout or "").strip()
        if stream:
            output = "\n".join(
                part for part in (stdout, (result.stderr or "").strip()) if part)
            if output and self.verbose:
                console.print(output, markup=False)
            return output
        return stdout

    def _clone(self, repository: str, revision: str, destination: Path) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", repository):
            raise ReleaseError(f"invalid train repository name {repository!r}")
        if not GIT_SHA_RE.fullmatch(revision or ""):
            raise ReleaseError(f"invalid train revision for {repository}: {revision!r}")
        cedar_home = self.environment.get("CEDAR_HOME")
        if not cedar_home:
            raise ReleaseError("CEDAR_HOME is not set")
        source = Path(cedar_home) / repository
        if not (source / ".git").exists():
            raise ReleaseError(f"local source repository is missing: {source}")
        self._run(["git", "-C", str(source), "cat-file", "-e", f"{revision}^{{commit}}"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._run([
            "git", "clone", "--quiet", "--no-checkout", "--local",
            str(source), str(destination),
        ])
        self._run(["git", "-C", str(destination), "checkout", "--quiet", "--detach", revision])
        actual = self._run(["git", "-C", str(destination), "rev-parse", "HEAD"])
        if actual != revision:
            raise ReleaseError(f"isolated clone for {repository} is {actual}, expected {revision}")

    @staticmethod
    def _consumer_paths(workspace: Path, consumer: dict) -> tuple[Path, Path]:
        root = workspace / consumer["repository"]
        return root / consumer["manifest"], root / consumer["lock"]

    @staticmethod
    def _verify_consumer(workspace: Path, consumer: dict, public_cee: dict) -> dict:
        manifest_path, lock_path = ReleaseWorkspacePreparer._consumer_paths(workspace, consumer)
        try:
            package = json.loads(manifest_path.read_bytes())
            lock = json.loads(lock_path.read_bytes())
        except json.JSONDecodeError as error:
            raise ReleaseError(f"CEE consumer has invalid JSON: {error}") from error
        dependency = "cedar-embeddable-editor"
        cee_version = public_cee["version"]
        declared = package.get("dependencies", {}).get(dependency)
        locked = lock.get("packages", {}).get("", {}).get("dependencies", {}).get(dependency)
        installed = lock.get("packages", {}).get(f"node_modules/{dependency}", {})
        if declared != cee_version:
            raise ReleaseError(f"{manifest_path} pins {declared!r}, expected {cee_version}")
        if locked != cee_version:
            raise ReleaseError(f"{lock_path} root pins {locked!r}, expected {cee_version}")
        if installed.get("version") != cee_version:
            raise ReleaseError(f"{lock_path} installs the wrong CEE version")
        if installed.get("resolved") != public_cee["tarball"]:
            raise ReleaseError(f"{lock_path} does not resolve the proven public CEE tarball")
        if installed.get("integrity") != public_cee["integrity"]:
            raise ReleaseError(f"{lock_path} does not carry the proven public CEE integrity")
        return {
            "label": consumer["label"],
            "repository": consumer["repository"],
            "manifest": consumer["manifest"],
            "lock": consumer["lock"],
            "manifestSha256": _file_sha256(manifest_path),
            "lockSha256": _file_sha256(lock_path),
            "integrity": installed["integrity"],
            "resolved": installed["resolved"],
        }

    @staticmethod
    def _require_retained_pins(workspace: Path, repositories: list[str], retained: str) -> None:
        """Refuse a release tree whose lockfiles install a Nexus tarball from outside `retained`.

        Nexus deletes what the other CEDAR registries hold within days or weeks, and a lockfile
        that names a deleted tarball cannot be installed again. The check reads the lockfiles
        alone, so it costs no registry request.
        """
        nexus = f"{NEXUS_HOST}/repository/"
        stray = []
        for repository in repositories:
            root = workspace / repository
            locks = [*root.rglob("package-lock.json"), *root.rglob("npm-shrinkwrap.json")]
            for lock in sorted(locks):
                relative = lock.relative_to(root)
                if "node_modules" in relative.parts:
                    continue
                try:
                    packages = json.loads(lock.read_bytes()).get("packages") or {}
                except (OSError, json.JSONDecodeError, AttributeError) as error:
                    raise ReleaseError(f"cannot read lockfile {lock}: {error}") from error
                for path, record in sorted(packages.items()):
                    resolved = record.get("resolved") if isinstance(record, dict) else None
                    if (isinstance(resolved, str) and resolved.startswith(nexus)
                            and not resolved.startswith(retained)):
                        name = path.rsplit("node_modules/", 1)[-1]
                        stray.append(f"{repository}/{relative.as_posix()} pins "
                                     f"{name}@{record.get('version')} from {resolved}")
        if stray:
            raise ReleaseError(
                f"release lockfiles pin Nexus tarballs outside {retained}, which Nexus will "
                "delete: " + "; ".join(stray))

    def prepare(self, manifest: dict, attempt: Path) -> dict:
        consumers = manifest.get("cee", {}).get("consumers", [])
        # Planning settles which consumers there are, against both the captured configuration
        # and the npm plan, so this asks only that the manifest carries them.
        if not isinstance(consumers, list) or not consumers:
            raise ReleaseError("release manifest contains no CEE consumers")
        repositories = manifest.get("sourceRepositories", {})
        if not isinstance(repositories, dict):
            raise ReleaseError("release manifest has no source repository inventory")
        workspace = attempt / "workspace"
        required_repositories = sorted(
            {consumer["repository"] for consumer in consumers}
            | {consumer['repository'] for consumer in manifest.get('componentWiring', [])}
            | {"cedar-development"}
        )
        for repository in required_repositories:
            revision = repositories.get(repository)
            self._clone(repository, revision, workspace / repository)

        before = {}
        for consumer in consumers:
            manifest_path, lock_path = self._consumer_paths(workspace, consumer)
            before[(consumer["repository"], consumer["manifest"])] = {
                "manifestSha256": _file_sha256(manifest_path),
                "lockSha256": _file_sha256(lock_path),
            }

        public_cee = manifest["cee"]["public"]
        cee_version = public_cee["version"]
        helper = development_tool(workspace, "release", "propagate-cee-release.mjs")
        if not helper.is_file():
            raise ReleaseError(f"train release helper is missing: {helper}")
        command_environment = dict(self.environment)
        command_environment["CEDAR_HOME"] = str(workspace)
        command_environment["npm_config_cache"] = str(attempt / "npm-cache")
        command_environment["NPM_CONFIG_STRICT_ALLOW_SCRIPTS"] = "true"
        apply_output = self._run(
            ["node", str(helper), "--apply", cee_version],
            cwd=workspace / "cedar-development",
            environment=command_environment,
            stream=True,
        )
        check_output = self._run(
            ["node", str(helper), "--check", cee_version],
            cwd=workspace / "cedar-development",
            environment=command_environment,
            stream=True,
        )
        component_evidence = []
        for consumer in manifest.get('componentWiring', []):
            package = consumer['package']
            manifest_path, lock_path = self._consumer_paths(workspace, consumer)
            spec = (package['version'] if consumer['dependency'] == package['name']
                    else f"npm:{package['name']}@{package['version']}")
            command = ['npm', 'install', '--package-lock-only', '--ignore-scripts',
                       '--save-exact', f"{consumer['dependency']}@{spec}"]
            if package.get('registry') and package['name'].startswith('@'):
                # Resolving the scope from the retained registry is what makes the lock record
                # the retained tarball. The bytes, and so the integrity, are the train's.
                scope = package['name'].split('/', 1)[0]
                command.append(f"--{scope}:registry={package['registry']}")
            self._run(command, cwd=manifest_path.parent, environment=command_environment)
            declared = json.loads(manifest_path.read_bytes())
            lock = json.loads(lock_path.read_bytes())
            dependency = consumer['dependency']
            sections = ('dependencies', 'devDependencies', 'optionalDependencies')
            if not any(declared.get(section, {}).get(dependency) == spec
                       and lock.get('packages', {}).get('', {}).get(section, {}).get(dependency) == spec
                       for section in sections):
                raise ReleaseError(f'{manifest_path} does not pin the train component')
            installed = lock.get('packages', {}).get('node_modules/' + dependency, {})
            if any(installed.get(key) != package.get(expected) for key, expected in
                   [('version', 'version'), ('resolved', 'tarball'), ('integrity', 'integrity')]):
                raise ReleaseError(f'{lock_path} does not install the verified train component')
            component_evidence.append({**consumer, 'manifestSha256': _file_sha256(manifest_path),
                                       'lockSha256': _file_sha256(lock_path)})
        preparation_log = attempt / "preparation-logs" / "cee-propagation.log"
        preparation_log.parent.mkdir(parents=True, exist_ok=True)
        preparation_log.write_text(
            "\n".join(output for output in (apply_output, check_output) if output) + "\n",
            encoding="utf-8",
        )

        retained = manifest.get("publicationPlan", {}).get("npm", {}).get("retainedRegistry")
        if retained:
            self._require_retained_pins(
                workspace,
                sorted({consumer["repository"] for consumer in consumers}
                       | {consumer["repository"] for consumer in manifest.get("componentWiring", [])}),
                retained,
            )

        verified = []
        for record in component_evidence:
            manifest_path, lock_path = self._consumer_paths(workspace, record)
            record.update(manifestSha256=_file_sha256(manifest_path), lockSha256=_file_sha256(lock_path))
        allowed_by_repo: dict[str, set[str]] = {}
        for consumer in manifest.get('componentWiring', []):
            allowed_by_repo.setdefault(consumer['repository'], set()).update({consumer['manifest'], consumer['lock']})
        for consumer in consumers:
            record = self._verify_consumer(workspace, consumer, public_cee)
            record["before"] = before[(consumer["repository"], consumer["manifest"])]
            verified.append(record)
            allowed_by_repo.setdefault(consumer["repository"], set()).update({
                consumer["manifest"], consumer["lock"],
            })
        changes = {}
        for repository in required_repositories:
            root = workspace / repository
            changed = set(filter(None, self._run([
                "git", "-C", str(root), "diff", "--name-only", "HEAD", "--",
            ]).splitlines()))
            untracked = set(filter(None, self._run([
                "git", "-C", str(root), "ls-files", "--others", "--exclude-standard",
            ]).splitlines()))
            actual = changed | untracked
            allowed = allowed_by_repo.get(repository, set())
            unexpected = sorted(actual - allowed)
            if unexpected:
                raise ReleaseError(
                    f"CEE propagation changed unexpected files in {repository}: "
                    + ", ".join(unexpected)
                )
            changes[repository] = sorted(actual)
        return {
            "attempt": attempt.name,
            "log": str(preparation_log),
            "logSha256": _file_sha256(preparation_log),
            "workspace": str(workspace),
            "preparedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
            "repositories": {
                repository: {
                    "revision": repositories[repository],
                    "path": str(workspace / repository),
                    "changedFiles": changes[repository],
                }
                for repository in required_repositories
            },
            "consumers": verified,
            "components": component_evidence,
        }
