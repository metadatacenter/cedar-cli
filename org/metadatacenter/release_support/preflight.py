"""CEDAR release preflight."""
from __future__ import annotations
from org.metadatacenter import infrastructure_pins, smoke_gate
from org.metadatacenter.worker.ComponentWorker import (
    COMPONENT_REMEDY, ComponentGateError, ComponentWorker,
)
from org.metadatacenter.github_ci import (
    GREEN_CONCLUSIONS,
    GithubCIProbeError,
    develop_runs,
    finished_runs,
    latest_runs_by_name,
    probe_exact_commit,
    run_url,
    unanswered_workflows,
)
from org.metadatacenter.github_rules import (
    RELEASE_APP_ID,
    GithubRulesError,
    protection_obstacles,
    push_obstacles,
    read_main_protection,
    read_main_rulesets,
)
from org.metadatacenter.npm_policy import (
    npm_user_config_findings,
    unreviewed_install_scripts,
)
from org.metadatacenter.util.BuildSafety import (
    BuildSafetyError,
    embedded_mongo_processes,
)
from pathlib import Path, PurePosixPath
from rich.markup import escape
import dataclasses
import fnmatch
import json
import re
import shutil
import subprocess
import time
import urllib.parse
from org.metadatacenter.release_support.errors import (
    ReleaseError,
)
from org.metadatacenter.release_support.integration import (
    ReleaseRemoteIntegrator,
)
from org.metadatacenter.release_support.lifecycle import (
    _next_release_stage,
)
from org.metadatacenter.release_support.output import (
    console,
)
from org.metadatacenter.release_support.packages import (
    _verify_integrity,
    compare_cee_packages,
    compare_component_packages,
    load_model_runtime,
)
from org.metadatacenter.release_support.parallel import checked_map
from org.metadatacenter.release_support.policy import (
    DEV_CEE_NAME,
    PUBLIC_CEE_NAME,
    PUBLIC_COMPONENTS,
    PUBLIC_NPM_REGISTRY,
    NPM_RELEASE_SURFACES,
    CHECKOUT_BYTES_PER_REPOSITORY,
    FRONTEND_BUILD_SURFACES,
    FRONTEND_BYTES_PER_SURFACE_VARIANT,
    GENERATED_VERSION_FILE_GLOBS,
    LICENSE_COPYRIGHT_RE,
    LICENSE_FILE_NAME,
    MAVEN_BYTES_PER_REPOSITORY_VARIANT,
    MAVEN_GENERATED_VERSION_FILES,
    MINIMUM_SPACE_HEADROOM_BYTES,
    NEXUS_AUTHENTICATED_ENDPOINT,
    NEXUS_HOST,
    NEXUS_NPM_REGISTRY,
    NEXUS_NPM_RETAINED_REGISTRY,
    NEXUS_REPOSITORY_PROBE,
    NEXUS_WRITABLE_ENDPOINT,
    NEXT_DEVELOPMENT_VERSION_FILES,
    NPM_VERSION_SURFACES,
    PROFILE_COMMAND,
    PROFILE_REQUIRED_VARIABLES,
    PUBLICATION_CACHE_AND_LOG_BYTES,
    REQUIRED_JAVA_MAJOR,
    REQUIRED_NODE_VERSION,
    REQUIRED_TOOLS,
    SPACE_HEADROOM_PERCENT,
    _development_only_repositories,
    _integration_repositories,
    exact_marker,
    maven_dependency_version,
)
from org.metadatacenter.release_support.state import (
    ReleaseState,
)
from org.metadatacenter.release_support.toolchain import (
    java_remediation,
    node_remediation,
)
from org.metadatacenter.release_support.transport import (
    HttpClient,
    TrainState,
    _environment_with_nexus_credentials,
)


@dataclasses.dataclass(frozen=True)
class PreflightFinding:
    """One settled precondition, carrying the action that clears it."""

    check: str
    severity: str
    message: str
    remedy: str = ""

    @property
    def fatal(self) -> bool:
        return self.severity == "fail"


@dataclasses.dataclass(frozen=True)
class ReleaseSpaceBudget:
    components: dict[str, int]
    headroom_bytes: int

    @property
    def required_bytes(self) -> int:
        return sum(self.components.values()) + self.headroom_bytes

    def summary(self) -> str:
        gib = 1024 ** 3
        parts = [f"{name} {value / gib:.1f} GiB" for name, value in self.components.items()]
        parts.append(f"headroom {self.headroom_bytes / gib:.1f} GiB")
        return ", ".join(parts)


class ReleaseSpaceEstimator:
    """Estimate peak disposable space from the work declared by a release manifest."""

    def __init__(self, manifest: dict):
        self.manifest = manifest

    # The stages that still have checkouts to make and builds to run.
    BUILDING_STAGES = frozenset({"frontends", "versions", "builds"})

    def _builds_are_done(self) -> bool:
        """Whether a recorded release is past its builds, whose output is then already on disk."""
        try:
            return _next_release_stage(self.manifest) not in self.BUILDING_STAGES
        except ReleaseError:
            return False  # A plan that has not started has everything ahead of it.

    def estimate(self) -> ReleaseSpaceBudget:
        source_repositories = len(self.manifest.get("sourceRepositories", {}))
        release_repositories = len(self.manifest.get("releaseRepositories", []))
        maven_repositories = len(self.manifest.get("mavenRepositories", []))
        frontend_surfaces = len(FRONTEND_BUILD_SURFACES)
        components = {
            "clean checkouts": (
                source_repositories + release_repositories
            ) * CHECKOUT_BYTES_PER_REPOSITORY,
            "Maven release/next builds": (
                maven_repositories * 2 * MAVEN_BYTES_PER_REPOSITORY_VARIANT
            ),
            "frontend release/next builds": (
                frontend_surfaces * 2 * FRONTEND_BYTES_PER_SURFACE_VARIANT
            ),
            "publication caches and logs": PUBLICATION_CACHE_AND_LOG_BYTES,
        }
        if self._builds_are_done():
            components = {"publication caches and logs": PUBLICATION_CACHE_AND_LOG_BYTES}
        subtotal = sum(components.values())
        headroom = max(
            MINIMUM_SPACE_HEADROOM_BYTES,
            subtotal * SPACE_HEADROOM_PERCENT // 100,
        )
        return ReleaseSpaceBudget(components, headroom)


def record_acceptances(manifest: dict, red_develop: dict[str, str], main_only: set[str]) -> None:
    """Keep the acceptances a release starts with, so that resuming it applies them again.

    Resume repeats the checks its next stage depends on, red develop CI and main-only files among
    them. Without the record, a release that needed an acceptance and stopped early would refuse
    its own resume on the finding the operator had already accepted.
    """
    manifest["acceptances"] = {
        "redDevelop": dict(sorted(red_develop.items())),
        "mainOnly": sorted(main_only),
    }


def recorded_acceptances(manifest: dict) -> tuple[dict[str, str], set[str]]:
    """The acceptances `record_acceptances` kept; a ledger written before it recorded none."""
    recorded = manifest.get("acceptances") or {}
    return dict(recorded.get("redDevelop") or {}), set(recorded.get("mainOnly") or ())


class ReleasePreflight:
    """Settle every release precondition that is knowable before the first build.

    The 2.9.3 release failed five times, and each failure was a condition that already
    held when the release started: undeclared generated files, absent Nexus credentials,
    a blocked push to main, a red develop, and content carried only on main. Each cost
    the hours of Maven and frontend building that preceded the phase that noticed. Every
    check here answers one of those questions from local state or a cheap remote read, so
    a release either refuses in its first minute or runs with its preconditions settled.
    """

    CHECKS = (
        "check_no_release_in_progress",
        "check_toolchain",
        "check_embedded_test_processes",
        "check_profile",
        "check_disk_space",
        "check_working_trees",
        "check_git_identity",
        "check_nexus_authorization",
        "check_npm_authorization",
        "check_npm_configuration",
        "check_push_permission",
        "check_main_rules",
        "check_target_version_unused",
        "check_target_artifacts_unused",
        "check_develop_is_green",
        "check_smoke_gate",
        "check_components",
        "check_source_contract",
        "check_generated_version_files",
        "check_license_files",
        "check_remote_survey",
    )

    def __init__(
        self,
        manifest: dict,
        *,
        state: "ReleaseState | None" = None,
        command_runner=None,
        http: HttpClient | None = None,
        environment=None,
        accepted_red_develop: dict[str, str] | None = None,
        accepted_main_only: set[str] | None = None,
        space_estimator: ReleaseSpaceEstimator | None = None,
        ci_sleeper=time.sleep,
        ci_delays: tuple[float, ...] = (2, 5, 10),
    ):
        self.manifest = manifest
        self.environment = _environment_with_nexus_credentials(environment)
        self.state = state or ReleaseState()
        self.command_runner = command_runner or subprocess.run
        self.http = http or HttpClient(environment=self.environment)
        self.accepted_red_develop = dict(accepted_red_develop or {})
        self.accepted_main_only = set(accepted_main_only or ())
        self.space_estimator = space_estimator or ReleaseSpaceEstimator(manifest)
        self.ci_sleeper = ci_sleeper
        self.ci_delays = ci_delays
        self._source_path_cache: dict[str, list[str]] = {}
        self._model_runtimes: dict[str, bytes] = {}
        self.check_timings: dict[str, float] = {}

    @property
    def repositories(self) -> list[str]:
        return _integration_repositories(self.manifest)

    @property
    def development_only_repositories(self) -> list[str]:
        """Repositories outside the release whose develop alone it advances."""
        return _development_only_repositories(self.manifest)

    def _root(self, repository: str) -> Path:
        cedar_home = self.environment.get("CEDAR_HOME")
        if not cedar_home:
            raise ReleaseError("CEDAR_HOME is not set")
        return Path(cedar_home) / repository

    def _capture(self, args: list[str], *, cwd: Path | None = None, timeout: float | None = None) -> tuple[int, str, str]:
        """Run a command and report its outcome instead of raising on failure.

        A failing command is the answer to several checks rather than an error, so
        preflight needs the return code where the release runner needs an exception.
        """
        try:
            result = self.command_runner(
                args,
                cwd=str(cwd) if cwd else None,
                env=self.environment,
                text=True,
                capture_output=True,
                check=False,
                **({'timeout': timeout} if timeout is not None else {}),
            )
        except subprocess.TimeoutExpired:
            return 124, "", f"remote probe timed out after {timeout:g}s"
        except OSError as error:
            return 127, "", str(error)
        return result.returncode, (result.stdout or "").strip(), (result.stderr or "").strip()

    def run(self) -> list[PreflightFinding]:
        return self._run_checks(self.CHECKS)

    def _run_checks(self, checks):
        findings = []
        for name in checks:
            started = time.monotonic()
            try:
                findings.extend(getattr(self, name)())
            finally:
                elapsed = time.monotonic() - started
                self.check_timings[name] = elapsed
                console.print(f"Preflight {name.removeprefix('check_')}: {elapsed:.2f}s", markup=False)
        return findings

    def _repository_findings(self, probe, repositories=None):
        # Each probe is read-only (or a dry-run push). Preserve repository order
        # in the findings while bounding concurrent connections to GitHub.
        repositories = self.repositories if repositories is None else repositories
        return [finding for result in checked_map(probe, repositories) for finding in result]

    def run_resume(self) -> list[PreflightFinding]:
        """Recheck only conditions still relevant to the recorded next stage."""
        return self._run_checks(self.resume_check_names(self.manifest))

    @staticmethod
    def resume_check_names(manifest):
        """The same check inventory is used by execution and the read-only preview."""
        stage = _next_release_stage(manifest)
        checks = [
            "check_toolchain", "check_embedded_test_processes",
            "check_profile", "check_disk_space",
        ]
        if stage != "acceptance":
            checks.append("check_npm_configuration")
        if stage in {"frontends", "versions", "builds"}:
            checks.extend([
                "check_working_trees", "check_git_identity",
                "check_nexus_authorization", "check_npm_authorization",
                "check_push_permission", "check_main_rules", "check_target_version_unused",
                "check_target_artifacts_unused", "check_source_contract",
                "check_develop_is_green", "check_smoke_gate", "check_components",
                "check_generated_version_files", "check_license_files",
                "check_remote_survey",
            ])
        elif stage == "local-refs":
            checks.extend([
                "check_git_identity", "check_nexus_authorization",
                "check_npm_authorization", "check_push_permission", "check_main_rules",
                "check_target_version_unused", "check_target_artifacts_unused",
                "check_remote_survey",
            ])
        elif stage == "snapshots":
            checks.extend([
                "check_nexus_authorization", "check_npm_authorization",
                "check_push_permission", "check_main_rules", "check_target_version_unused",
                "check_target_artifacts_unused", "check_remote_survey",
            ])
        elif stage == "remotes":
            checks.extend([
                "check_nexus_authorization", "check_npm_authorization",
                "check_push_permission", "check_main_rules", "check_target_artifacts_unused",
            ])
        elif stage == "artifacts":
            checks.extend(["check_nexus_authorization", "check_npm_authorization"])
        elif stage in {"development", "acceptance"}:
            checks.append("check_nexus_authorization")
        return checks

    def check_no_release_in_progress(self) -> list[PreflightFinding]:
        """A release already holds the slot, and start would refuse only after planning."""
        try:
            current = self.state.read_current()
        except ReleaseError:
            return []
        if current.get("concludedAt"):
            return []
        active = current.get("releaseVersion")
        if active == self.manifest.get("releaseVersion"):
            return [PreflightFinding(
                "state", "fail", f"release {active} is already active",
                "cedarcli release resume, or cedarcli release status",
            )]
        return [PreflightFinding(
            "state", "fail",
            f"release {active} is still active and has not reached acceptance",
            "finish it with cedarcli release resume; acceptance releases the slot",
        )]

    def check_toolchain(self) -> list[PreflightFinding]:
        findings = []
        for tool in REQUIRED_TOOLS:
            if shutil.which(tool, path=self.environment.get("PATH")) is None:
                findings.append(PreflightFinding(
                    "toolchain", "fail", f"{tool} is not on PATH",
                    f"install {tool} and make it available to the release shell",
                ))
        code, _, stderr = self._capture(["java", "-version"])
        if code != 0:
            findings.append(PreflightFinding(
                "toolchain", "fail", "java is not on PATH",
                java_remediation(),
            ))
        else:
            match = re.search(r'version "(\d+)', stderr)
            major = int(match.group(1)) if match else None
            if major != REQUIRED_JAVA_MAJOR:
                findings.append(PreflightFinding(
                    "toolchain", "fail",
                    f"Java {major or 'of unknown version'} is active, and CEDAR builds require "
                    f"Java {REQUIRED_JAVA_MAJOR}",
                    java_remediation(),
                ))
        code, node, stderr = self._capture(["node", "--version"])
        if code != 0 or node != REQUIRED_NODE_VERSION:
            findings.append(PreflightFinding(
                "toolchain", "fail",
                f"Node {node or 'of unknown version'} is active, and release builds require "
                f"{REQUIRED_NODE_VERSION}",
                node_remediation(),
            ))
        return findings

    def check_embedded_test_processes(self) -> list[PreflightFinding]:
        try:
            processes = embedded_mongo_processes()
        except BuildSafetyError as error:
            return [PreflightFinding("test-processes", "fail", str(error))]
        findings = []
        orphans = [process for process in processes if process.orphaned]
        live = [process for process in processes if not process.orphaned]
        if orphans:
            detail = ", ".join(process.describe() for process in orphans)
            findings.append(PreflightFinding(
                "test-processes", "fail",
                f"orphaned embedded Mongo test process(es) remain before the release build: {detail}",
                "cedarcli test status; cedarcli test cleanup",
            ))
        if live:
            # A live test's store is that test's to stop. The release's own tasks wait only for
            # the stores their tests start, so another session's run does not fail them.
            detail = ", ".join(process.describe() for process in live)
            findings.append(PreflightFinding(
                "test-processes", "warn",
                f"embedded Mongo test process(es) owned by running tests: {detail}",
            ))
        return findings

    def check_profile(self) -> list[PreflightFinding]:
        missing = [name for name in PROFILE_REQUIRED_VARIABLES if not self.environment.get(name)]
        if not missing:
            return []
        return [PreflightFinding(
            "profile", "fail",
            "the CEDAR profile is not sourced, so " + ", ".join(missing) + " are undefined",
            PROFILE_COMMAND,
        )]

    def check_disk_space(self) -> list[PreflightFinding]:
        try:
            free = shutil.disk_usage(self.state.root.parent).free
        except OSError as error:
            return [PreflightFinding("disk", "warn", f"cannot measure free space: {error}")]
        budget = self.space_estimator.estimate()
        if free >= budget.required_bytes:
            return []
        return [PreflightFinding(
            "disk", "fail",
            f"{free / 1024 ** 3:.1f} GiB free, but this release is estimated to need "
            f"{budget.required_bytes / 1024 ** 3:.1f} GiB ({budget.summary()})",
            "free space; obsolete release attempts are removed automatically when a release starts",
        )]

    def check_working_trees(self) -> list[PreflightFinding]:
        def probe(repository):
            findings = []
            root = self._root(repository)
            if not root.is_dir():
                return [PreflightFinding(
                    "working-tree", "fail", f"{repository} is not checked out at {root}",
                    f"cedarcli git clone {repository}",
                )]
            code, branch, _ = self._capture(
                ["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"])
            if code != 0:
                return [PreflightFinding(
                    "working-tree", "fail", f"{repository} is not a readable git repository")]
            if branch != "develop":
                findings.append(PreflightFinding(
                    "working-tree", "fail", f"{repository} is on {branch} rather than develop",
                    f"git -C {root} switch develop",
                ))
            # Untracked files are ordinary in a development tree, and the release builds from
            # the train's commits rather than from this one. A modified tracked file is the
            # signal worth blocking on: it is work someone may believe is in the release.
            _, dirty, _ = self._capture([
                "git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"])
            if dirty:
                count = len(dirty.splitlines())
                # Naming the cost of the obvious remedy. A release stamps the exact commits
                # its train captured, so committing here spends the train and the release
                # needs a new one, built and smoke-gated from scratch. Stashing does not.
                # The operator is choosing between those two at the moment they read this.
                captured = repository in (self.manifest.get("sourceRepositories") or {})
                remedy = (f"stash them in {root}; committing spends train "
                          f"{self.manifest.get('train', 'this train')}, which captured "
                          f"{repository}, and the release then needs a new one"
                          ) if captured else f"commit or stash them in {root}"
                findings.append(PreflightFinding(
                    "working-tree", "fail",
                    f"{repository} has {count} uncommitted change(s)",
                    remedy,
                ))
            code, ahead, _ = self._capture(
                ["git", "-C", str(root), "rev-list", "--count", "@{upstream}..HEAD"])
            if code == 0 and ahead.isdigit() and int(ahead) > 0:
                findings.append(PreflightFinding(
                    "working-tree", "fail",
                    f"{repository} has {ahead} unpushed commit(s) on develop",
                    f"git -C {root} push",
                ))
            return findings
        return self._repository_findings(probe)

    def check_git_identity(self) -> list[PreflightFinding]:
        if (
            self.environment.get("CEDAR_RELEASE_GIT_NAME")
            and self.environment.get("CEDAR_RELEASE_GIT_EMAIL")
        ):
            return []

        def probe(repository):
            root = self._root(repository)
            if not root.is_dir():
                return []
            _, name, _ = self._capture(["git", "-C", str(root), "config", "user.name"])
            _, email, _ = self._capture(["git", "-C", str(root), "config", "user.email"])
            if name and email:
                return []
            return [PreflightFinding(
                "git-identity", "fail",
                f"{repository} has no Git author name and email for release commits",
                "configure git user.name/user.email, or CEDAR_RELEASE_GIT_NAME and "
                "CEDAR_RELEASE_GIT_EMAIL",
            )]
        return self._repository_findings(probe)

    def check_nexus_authorization(self) -> list[PreflightFinding]:
        username = self.environment.get("BMIR_NEXUS_USERNAME")
        password = self.environment.get("BMIR_NEXUS_PASSWORD")
        if not username or not password:
            return [PreflightFinding(
                "nexus", "fail",
                "BMIR_NEXUS_USERNAME and BMIR_NEXUS_PASSWORD are not both set, and Nexus "
                "reads fall back to anonymous, so nothing else reveals this until the "
                "first upload",
                "add both to the bmir-nexus-releases server in ~/.m2/settings.xml or export them",
            )]
        findings = []
        authenticated = self._reachable(NEXUS_AUTHENTICATED_ENDPOINT)
        writable = self._reachable(NEXUS_WRITABLE_ENDPOINT)
        repository = self._reachable(NEXUS_REPOSITORY_PROBE)
        if authenticated is not None and not authenticated.startswith("HTTP 5"):
            return [PreflightFinding(
                "nexus", "fail",
                f"BMIR_NEXUS_USERNAME does not authenticate against Nexus: {authenticated}",
                "check the credentials against the bmir-nexus-releases server entry",
            )]
        # A registry over its request budget serves its status endpoints and fails every
        # repository path, which reads as an outage until someone finds the usage page. It
        # is the one failure that gets worse the harder a release tries, so it is named.
        if repository == 'HTTP 500' and writable is None:
            return [PreflightFinding(
                "nexus", "fail",
                f"Nexus serves its status endpoints but not its repositories ({repository}), "
                "which is what an instance over its daily request budget looks like",
                "check the Usage Center for requests per day, and let the 24-hour window "
                "roll off before releasing",
            )]
        if writable is not None and repository is not None:
            return [PreflightFinding(
                "nexus", "fail",
                f"Nexus is not writable ({writable}) and cannot serve a repository read "
                f"({repository})",
                "restore Nexus repository and write availability before releasing",
            )]
        if writable is not None:
            findings.append(PreflightFinding(
                "nexus", "fail",
                f"Nexus is not writable: {writable}",
                "restore Nexus write availability before releasing",
            ))
        if repository is not None:
            findings.append(PreflightFinding(
                "nexus", "fail",
                f"Nexus cannot serve a repository read: {repository}",
                "wait for Nexus to recover before releasing",
            ))
        elif authenticated is not None:
            findings.append(PreflightFinding(
                "nexus", "fail", f"Nexus is not healthy: {authenticated}",
                "wait for Nexus to recover before releasing",
            ))
        return findings

    def _reachable(self, url: str) -> str | None:
        """Return None when the URL reads cleanly, or a short description of the failure."""
        try:
            self.http.read(url)
        except ReleaseError as error:
            text = str(error)
            code = re.search(r"HTTP (\d{3})", text)
            return f"HTTP {code.group(1)}" if code else text
        return None

    def check_npm_authorization(self) -> list[PreflightFinding]:
        # A release publishes every npm surface to both registries, so it needs both identities.
        findings = []
        for registry in (NEXUS_NPM_REGISTRY, NEXUS_NPM_RETAINED_REGISTRY):
            code, _, stderr = self._capture(["npm", "whoami", "--registry", registry])
            if code == 0:
                continue
            findings.append(PreflightFinding(
                "npm", "fail",
                f"npm is not authenticated against {registry}: {stderr.splitlines()[-1] if stderr else 'no identity'}",
                f"npm login --registry {registry}",
            ))
        return findings

    def check_npm_configuration(self) -> list[PreflightFinding]:
        configured = self.environment.get("NPM_CONFIG_USERCONFIG") \
            or self.environment.get("npm_config_userconfig")
        if configured:
            path = Path(configured).expanduser()
        else:
            code, output, stderr = self._capture(["npm", "config", "get", "userconfig"])
            if code != 0 or not output:
                return [PreflightFinding(
                    "npm-config", "fail",
                    "npm user configuration path is unreadable: "
                    + (stderr.splitlines()[-1] if stderr else "npm returned no path"),
                    "repair npm configuration before releasing",
                )]
            path = Path(output).expanduser()
        try:
            findings = npm_user_config_findings(path)
        except ValueError as error:
            return [PreflightFinding("npm-config", "fail", str(error))]
        return [
            PreflightFinding(
                "npm-config", finding.severity,
                f"{finding.message} in {path}", finding.remedy,
            )
            for finding in findings
        ]

    def check_push_permission(self) -> list[PreflightFinding]:
        """Ask each remote whether this account may write the refs a release writes.

        A release writes main and a tag in every repository it releases, and develop in each
        repository it only advances. A lapsed token or missing write access refuses those at
        remote integration, after the build phase has already run, so the question is asked here
        with a push that transmits nothing. GitHub evaluates no rule against such a push.
        `check_main_rules` reads the rules for main.
        """
        version = self.manifest.get("releaseVersion")
        next_version = self.manifest.get("nextDevelopmentVersion")
        tag = f"release-{version}"
        completed = self.manifest.get("remoteIntegration", {}).get("completedTasks", {})
        development_only = self.development_only_repositories
        def probe(repository):
            findings = []
            if isinstance(completed, dict) and repository in completed:
                return []
            root = self._root(repository)
            if not root.is_dir():
                return []
            source = self.manifest.get("sourceRepositories", {}).get(repository)
            if not source:
                return []
            if repository in development_only:
                targets = [
                    f"{source}:refs/heads/develop",
                    f"{source}:refs/heads/release/post-{next_version}",
                ]
            else:
                targets = [
                    f"{source}:refs/heads/main",
                    f"{source}:refs/heads/develop",
                    f"{source}:refs/heads/release/pre-{version}",
                    f"{source}:refs/tags/{tag}",
                ]
                if repository in self.manifest.get("releaseRepositories", []):
                    targets.append(f"{source}:refs/heads/release/post-{next_version}")
            code, _, stderr = self._capture([
                "git", "-C", str(root), "push", "--dry-run", "--force", "origin",
                *targets,
            ], timeout=60)
            if code != 0:
                detail = stderr.splitlines()[-1] if stderr else "push refused"
                findings.append(PreflightFinding(
                    "push", "fail",
                    f"{repository} refuses one or more release ref writes: {detail}",
                    "sign in to GitHub again, or grant this account write access to the repository",
                ))
            return findings
        return self._repository_findings(probe, [*self.repositories, *development_only])

    def check_main_rules(self) -> list[PreflightFinding]:
        """Refuse a repository whose rules for main would refuse the release's push.

        GitHub applies its rules only to a real push, which a release makes after its builds. An
        answer that GitHub hides or fails to give also stops the release. Such a repository could
        still refuse the push. A main that an interrupted integration already pushed needs no answer.
        """
        completed = self.manifest.get("remoteIntegration", {}).get("completedTasks", {})

        def probe(repository):
            if isinstance(completed, dict) and repository in completed:
                return []
            if not self.manifest.get("sourceRepositories", {}).get(repository):
                return []
            if self._main_already_pushed(repository):
                return []
            reading = {"runner": self.command_runner, "environment": self.environment,
                       "sleeper": self.ci_sleeper, "delays": self.ci_delays}
            try:
                rulesets = read_main_rulesets(repository, **reading)
                protection = read_main_protection(repository, **reading)
            except GithubRulesError as error:
                return [PreflightFinding(
                    "main-rules", "fail",
                    f"{repository}: whether GitHub's rules allow the push to main could not be "
                    f"determined: {error}",
                    "check gh auth status and gh api rate_limit, then retry",
                )]
            caller_pushes = bool(rulesets or protection) and self._git_pushes_as_gh(repository)
            obstacles = [
                *push_obstacles(rulesets, RELEASE_APP_ID, caller_pushes=caller_pushes),
                *protection_obstacles(protection, RELEASE_APP_ID, caller_pushes=caller_pushes)]
            return [PreflightFinding(
                "main-rules", "fail",
                f"{repository} would refuse the release's push to main: {obstacle.detail}"
                if obstacle.refuses else
                f"{repository}: whether GitHub's rules allow the push to main could not be "
                f"determined: {obstacle.detail}",
                f"read https://github.com/metadatacenter/{repository}/{obstacle.page} "
                "and RELEASE-RUNBOOK.md, GitHub's Rules for main",
            ) for obstacle in obstacles]
        return self._repository_findings(probe)

    def _git_pushes_as_gh(self, repository: str) -> bool:
        """Whether git takes its GitHub credentials from the account signed in to gh.

        Git asks each configured helper in turn and an empty value drops the ones before it, so gh has
        to be the only helper left. The remote is the one the integration pushes to.
        """
        root = str(self._root(repository))
        code, url, _ = self._capture(["git", "-C", root, "remote", "get-url", "origin"])
        if code != 0 or not url.startswith("https://github.com/"):
            return False
        code, configured, _ = self._capture([
            "git", "-C", root, "config", "--get-regexp", r"^credential\.(.*\.)?helper$"])
        helpers = []
        for line in configured.splitlines() if code == 0 else []:
            key, _, helper = line.partition(" ")
            if not re.fullmatch(r"credential\.(https://github\.com(/.*)?\.)?helper", key):
                continue
            helpers = [*helpers, helper] if helper else []
        return len(helpers) == 1 and helpers[0].endswith("gh auth git-credential")

    def _main_already_pushed(self, repository: str) -> bool:
        """Whether an interrupted integration already moved main to this release's commit."""
        workspace = next((
            record.get("workspace")
            for record in self.manifest.get("localRefs", {}).get("completedTasks", {}).values()
            if record.get("repository") == repository and record.get("variant") == "release"), None)
        if not workspace:
            return False
        code, prepared, _ = self._capture([
            "git", "-C", str(Path(workspace) / repository), "rev-parse", "--verify", "--quiet",
            f"refs/heads/cedar-release/integrate-main-{self.manifest.get('releaseVersion')}"])
        if code != 0 or not prepared:
            return False
        code, remote, _ = self._capture([
            "git", "-C", str(self._root(repository)), "ls-remote", "origin", "refs/heads/main"], timeout=60)
        return code == 0 and remote.split("\t")[0] == prepared

    def check_target_version_unused(self) -> list[PreflightFinding]:
        version = self.manifest.get("releaseVersion")
        next_version = self.manifest.get("nextDevelopmentVersion")
        development_only = self.development_only_repositories
        def probe(repository):
            findings = []
            root = self._root(repository)
            if not root.is_dir():
                return []
            if repository in development_only:
                references = [f"refs/heads/release/post-{next_version}"]
            else:
                references = [
                    f"refs/tags/release-{version}",
                    f"refs/heads/release/pre-{version}",
                ]
                if repository in self.manifest.get("releaseRepositories", []):
                    references.append(f"refs/heads/release/post-{next_version}")
            code, output, stderr = self._capture([
                "git", "-C", str(root), "ls-remote", "--refs", "origin", *references], timeout=60)
            if code != 0:
                findings.append(PreflightFinding(
                    "version", "fail", f"cannot verify unused release refs in {repository}: "
                    + (stderr.splitlines()[-1] if stderr else "remote read failed")))
            elif output:
                findings.append(PreflightFinding(
                    "version", "fail",
                    f"{repository} already carries release-{version} target ref(s): "
                    + ", ".join(line.split("\t", 1)[-1] for line in output.splitlines()),
                    "choose unused release/next versions, or remove the stale refs deliberately",
                ))
            return findings
        return self._repository_findings(probe, [*self.repositories, *development_only])

    def _source_paths(self, repository: str) -> list[str]:
        if repository in self._source_path_cache:
            return self._source_path_cache[repository]
        source = self.manifest.get("sourceRepositories", {}).get(repository)
        if not source:
            self._source_path_cache[repository] = []
            return []
        root = self._root(repository)
        code, output, _ = self._capture([
            "git", "-C", str(root), "ls-tree", "-r", "--name-only", source])
        paths = output.splitlines() if code == 0 else []
        self._source_path_cache[repository] = paths
        return paths

    def _source_content(self, repository: str, relative: str) -> str | None:
        source = self.manifest.get("sourceRepositories", {}).get(repository)
        if not source:
            return None
        code, output, _ = self._capture([
            "git", "-C", str(self._root(repository)), "show", f"{source}:{relative}"])
        return output if code == 0 else None

    def _source_mode(self, repository: str, relative: str) -> str | None:
        source = self.manifest.get("sourceRepositories", {}).get(repository)
        if not source:
            return None
        code, output, _ = self._capture([
            "git", "-C", str(self._root(repository)), "ls-tree", source, "--", relative])
        return output.split()[0] if code == 0 and output.split() else None

    def _source_json(self, repository: str, relative: str) -> dict | None:
        content = self._source_content(repository, relative)
        if content is None:
            return None
        try:
            value = json.loads(content)
        except json.JSONDecodeError:
            return None
        return value if isinstance(value, dict) else None

    def check_target_artifacts_unused(self) -> list[PreflightFinding]:
        version = self.manifest.get("releaseVersion")
        findings = []
        query = urllib.parse.urlencode({"repository": "releases", "version": version})
        try:
            result = self.http.read_json(f"{NEXUS_HOST}/service/rest/v1/search?{query}")
        except ReleaseError as error:
            findings.append(PreflightFinding("version", "fail", str(error)))
            result = None
        if result is not None:
            payload, _ = result
            items = payload.get("items")
            if isinstance(items, list) and items:
                findings.append(PreflightFinding(
                    "version", "fail",
                    f"Maven releases already contains {len(items)} artifact record(s) for {version}",
                    "choose an unused release version",
                ))
        npm = self.manifest.get("publicationPlan", {}).get("npm", {})
        registries = [npm.get("registry", NEXUS_NPM_REGISTRY)]
        if npm.get("retainedRegistry"):
            registries.append(npm["retainedRegistry"])
        for surface in npm.get("surfaces", []):
            repository = surface.get("repository")
            directory = surface.get("directory", ".")
            relative = "package.json" if directory == "." else f"{directory}/package.json"
            package = self._source_json(repository, relative)
            name = package.get("name") if isinstance(package, dict) else None
            if not isinstance(name, str) or not name:
                findings.append(PreflightFinding(
                    "source", "fail", f"cannot determine npm identity from {repository}:{relative}"))
                continue
            for registry in registries:
                url = registry.rstrip("/") + "/" + urllib.parse.quote(name, safe="")
                try:
                    record = self.http.read_json(url, missing_ok=True)
                except ReleaseError as error:
                    findings.append(PreflightFinding("version", "fail", str(error)))
                    continue
                if record is not None and isinstance(
                        (record[0].get("versions") or {}).get(version), dict):
                    findings.append(PreflightFinding(
                        "version", "fail", f"npm registry {registry} already contains {name}@{version}",
                        "choose an unused release version",
                    ))
        return findings

    def check_cee_promotion_rehearsal(self) -> list[PreflightFinding]:
        """Run the release's CEE promotion proof before the train, against CEE's own build.

        `release plan` proves the train's CEE a promotion of the public one, but only once the
        train exists, so a refusal spends that train. CEE's CI publishes a development package
        for every develop commit, built from the same source against CEE's pinned model and
        design tokens. When those pins name the commits the train will build, that package
        differs from the train's in its version strings alone, and the same proof answers now.
        When they do not, a refusal may be the pins' doing and is reported without blocking.
        """
        cee_version = self.manifest.get("ceeVersion")
        revisions = self.manifest.get("sourceRepositories", {})
        revision = revisions.get("cedar-embeddable-editor")
        if not isinstance(cee_version, str) or not isinstance(revision, str):
            return []
        check = "cee-promotion"
        public_identity = f"{PUBLIC_CEE_NAME}@{cee_version}"
        try:
            public = self.http.read_json(
                f"{PUBLIC_NPM_REGISTRY}{PUBLIC_CEE_NAME}/{urllib.parse.quote(cee_version)}",
                missing_ok=True)
            if public is None:
                return [PreflightFinding(
                    check, "warn",
                    f"{public_identity} is not on npmjs yet, so the promotion proof waits for "
                    "release plan; publish CEE before the train to rehearse it now")]
            development = self._scoped_package_metadata(DEV_CEE_NAME)
        except ReleaseError as error:
            return [PreflightFinding(check, "fail", str(error))]
        # Prefer the package CEE's own CI published to an earlier train's build of the commit.
        built = sorted(
            (version for version, record in (development.get("versions") or {}).items()
             if isinstance(record, dict) and record.get("gitHead") == revision),
            key=lambda version: (re.search(r"\.t\d+$", version) is None,
                                 (development.get("time") or {}).get(version) or ""))
        if not built:
            return [PreflightFinding(
                check, "fail",
                f"no {DEV_CEE_NAME} development package records CEE develop {revision[:12]}",
                "wait for CEE's push CI to publish it, then rehearse again")]
        dev_version = built[-1]
        package = self._source_json("cedar-embeddable-editor", "package.json") or {}
        stale = self._cee_pins_behind_train(package, revisions)
        # Current CEE CI stamps the package version before building, as the train does.
        # Only older CI builds embedded the version committed in package.json.
        workflow = self._source_content("cedar-embeddable-editor", ".github/workflows/test.yml")
        stamped = (re.search(r"\.t\d+$", dev_version) is not None
                   or "node scripts/stamp-development-version.mjs" in (workflow or ""))
        try:
            dev_record = development["versions"][dev_version]
            dev_tarball = self.http.read(dev_record["dist"]["tarball"])
            _verify_integrity(f"{DEV_CEE_NAME}@{dev_version}", dev_tarball,
                              dev_record["dist"]["integrity"])
            public_tarball = self.http.read(public[0]["dist"]["tarball"])
            _verify_integrity(public_identity, public_tarball, public[0]["dist"]["integrity"])
            compare_cee_packages(
                dev_tarball, dev_version, public_tarball, cee_version,
                development_allow_scripts=package.get("allowScripts"),
                development_design_tokens_spec=(package.get("devDependencies") or {}).get(
                    "@org.metadatacenter/cedar-design-tokens"),
                development_bundle_version=dev_version if stamped else package.get("version"),
                model_runtime_loader=self._model_runtime,
            )
        except (ReleaseError, KeyError, TypeError) as error:
            if stale:
                return [PreflightFinding(
                    check, "warn",
                    f"{DEV_CEE_NAME}@{dev_version} is not a promotion of {public_identity} "
                    f"({error}), but CEE pins {', '.join(stale)} behind the train's source, so "
                    "the train's CEE may still be; move the pins to rehearse exactly")]
            return [PreflightFinding(
                check, "fail",
                f"{DEV_CEE_NAME}@{dev_version}, built from CEE develop {revision[:12]}, is not a "
                f"promotion of {public_identity}: {error}",
                "release plan would refuse this train's CEE the same way; release CEE from this "
                "develop, or fix the difference, before dispatching")]
        console.print(
            f"CEE promotion rehearsal: {dev_version} -> {cee_version}, executable identical after "
            "declared release-provenance changes", markup=False)
        if stale:
            return [PreflightFinding(
                check, "warn",
                f"the rehearsal passed, but CEE pins {', '.join(stale)} behind the train's source")]
        return []

    def check_component_promotion_rehearsal(self) -> list[PreflightFinding]:
        """Rehearse CED and CEVCD promotion proofs before dispatching a release-intended train."""
        revisions = self.manifest.get("sourceRepositories", {})
        findings: list[PreflightFinding] = []
        for component in PUBLIC_COMPONENTS:
            public_version = self.manifest.get(f"{component.id}Version")
            revision = revisions.get(component.repository)
            if not isinstance(public_version, str) or not isinstance(revision, str):
                continue
            check = f"{component.id}-promotion"
            public_identity = f"{component.public_name}@{public_version}"
            try:
                public = self.http.read_json(
                    f"{PUBLIC_NPM_REGISTRY}{component.public_name}/"
                    f"{urllib.parse.quote(public_version)}",
                    missing_ok=True)
                if public is None:
                    findings.append(PreflightFinding(
                        check, "warn",
                        f"{public_identity} is not on npmjs yet, so the promotion proof waits for "
                        f"release plan; publish {component.label} before the train to rehearse it now"))
                    continue
                development = self._scoped_package_metadata(component.development_name)
            except ReleaseError as error:
                findings.append(PreflightFinding(check, "fail", str(error)))
                continue
            built = sorted(
                (version for version, record in (development.get("versions") or {}).items()
                 if isinstance(record, dict) and record.get("gitHead") == revision),
                key=lambda version: (re.search(r"\.t\d+$", version) is None,
                                     (development.get("time") or {}).get(version) or ""))
            if not built:
                findings.append(PreflightFinding(
                    check, "warn",
                    f"no {component.development_name} development package records "
                    f"{component.label} develop {revision[:12]}; proof will run after the train"))
                continue
            dev_version = built[-1]
            package = self._source_json(component.repository, "package.json") or {}
            stale = self._cee_pins_behind_train(package, revisions)
            try:
                dev_record = development["versions"][dev_version]
                dev_tarball = self.http.read(dev_record["dist"]["tarball"])
                _verify_integrity(f"{component.development_name}@{dev_version}", dev_tarball,
                                  dev_record["dist"]["integrity"])
                public_tarball = self.http.read(public[0]["dist"]["tarball"])
                _verify_integrity(public_identity, public_tarball, public[0]["dist"]["integrity"])
                compare_component_packages(
                    component, dev_tarball, dev_version, public_tarball, public_version,
                    model_runtime_loader=self._model_runtime,
                )
            except (ReleaseError, KeyError, TypeError) as error:
                if stale:
                    findings.append(PreflightFinding(
                        check, "warn",
                        f"{component.development_name}@{dev_version} is not a promotion of "
                        f"{public_identity} ({error}), but {component.label} pins "
                        f"{', '.join(stale)} behind the train's source"))
                else:
                    findings.append(PreflightFinding(
                        check, "fail",
                        f"{component.development_name}@{dev_version}, built from {component.label} "
                        f"develop {revision[:12]}, is not a promotion of {public_identity}: {error}",
                        f"release plan would refuse this train's {component.label} the same way; "
                        f"re-release {component.label} or fix the difference before dispatching"))
                continue
            console.print(
                f"{component.label} promotion rehearsal: {dev_version} -> {public_version}, "
                "bundles verified equivalent", markup=False)
            if stale:
                findings.append(PreflightFinding(
                    check, "warn",
                    f"the rehearsal passed, but {component.label} pins {', '.join(stale)} "
                    "behind the train's source"))
        return findings

    def _model_runtime(self, version: str) -> bytes:
        """One model package, downloaded once however many components were built against it."""
        if version not in self._model_runtimes:
            self._model_runtimes[version] = load_model_runtime(self.http, version)
        return self._model_runtimes[version]

    def _scoped_package_metadata(self, name: str) -> dict:
        url = NEXUS_NPM_REGISTRY.rstrip("/") + "/" + urllib.parse.quote(name, safe="")
        result = self.http.read_json(url, missing_ok=True)
        if result is None:
            raise ReleaseError(f"{NEXUS_NPM_REGISTRY} has no {name} package")
        return result[0]

    def _cee_pins_behind_train(self, package: dict, revisions: dict) -> list[str]:
        """The CEDAR packages CEE pins that were not built from the commit the train captures."""
        pins = (
            ("cedar-model-typescript-library", "@org.metadatacenter/cedar-model-typescript-library",
             (package.get("dependencies") or {}).get("cedar-model-typescript-library")),
            ("cedar-design-tokens", "@org.metadatacenter/cedar-design-tokens",
             (package.get("devDependencies") or {}).get("@org.metadatacenter/cedar-design-tokens")),
        )
        behind = []
        for repository, name, spec in pins:
            if not isinstance(spec, str) or repository not in revisions:
                continue
            version = spec.rsplit("@", 1)[-1] if spec.startswith("npm:") else spec
            try:
                record = (self._scoped_package_metadata(name).get("versions") or {}).get(version)
            except ReleaseError:
                record = None
            if not isinstance(record, dict) or record.get("gitHead") != revisions[repository]:
                behind.append(f"{name}@{version}")
        return behind

    def check_develop_is_green(self) -> list[PreflightFinding]:
        """Refuse to release a source commit that its own CI reports broken.

        The question is asked of the exact commit the train was built from, not of whatever
        develop points at now. That is both the more precise question and the stable one: a
        release advances develop to the next snapshot in every repository at once, and the
        CI those pushes trigger can race the parent snapshot they depend on, leaving a tail
        of red runs that say nothing about the source being released.
        """
        if shutil.which("gh", path=self.environment.get("PATH")) is None:
            return [PreflightFinding(
                "ci", "fail", "gh is not on PATH, so the source commit's CI state cannot be read",
                "install the GitHub CLI and authenticate it with gh auth login",
            )]
        from org.metadatacenter.local_ci.gates import (
            cedar_home_from, github_failed_to_start, local_answer)

        def ask(repository):
            findings = []
            source = self.manifest.get("sourceRepositories", {}).get(repository)
            if not source:
                return []
            has_workflow = any(
                path.startswith(".github/workflows/")
                for path in self._source_paths(repository)
            )
            if not has_workflow:
                return [PreflightFinding(
                    "ci", "warn",
                    f"{repository} has no CI workflow contract; release validation builds it",
                )]
            answer = local_answer(cedar_home_from(self.environment), repository, source,
                                  environment=self.environment, runner=self.command_runner)
            if answer.green:
                console.print(f"  ci: {repository} {source[:8]}: {answer.detail}", markup=False)
                return []
            try:
                probe = probe_exact_commit(
                    repository,
                    source,
                    runner=self.command_runner,
                    environment=self.environment,
                    sleeper=self.ci_sleeper,
                    delays=self.ci_delays,
                    reporter=lambda message: console.print(
                        f"  [yellow]ci: {escape(message)}[/yellow]"),
                )
            except GithubCIProbeError as error:
                return [PreflightFinding("ci", "fail", str(error))]
            ran = develop_runs(probe.runs, source)
            runs = finished_runs(ran)
            if not runs:
                return [PreflightFinding(
                    "ci", "fail",
                    f"{repository}: every CI run for the train source {source[:8]} was cancelled"
                    if ran else
                    f"{repository} has no CI run for the train source {source[:8]} "
                    "after bounded indexing grace",
                    "rerun the cancelled run" if ran else "",
                )]
            for name in unanswered_workflows(ran):
                findings.append(PreflightFinding(
                    "ci", "fail",
                    f"{repository}: every {name} run for the train source {source[:8]} was "
                    "cancelled",
                    "rerun the cancelled run",
                ))
            for name, record in latest_runs_by_name(runs).items():
                conclusion = record.get("conclusion")
                status = record.get("status")
                run_id = str(record.get("id") or "")
                url = run_url(record)
                where = f" ({url})" if url else ""
                if status != "completed":
                    findings.append(PreflightFinding(
                        "ci", "fail",
                        f"{repository} {name} is still {status or 'pending'} for "
                        f"{source[:8]}{where}",
                        f"watch the run before retrying: {url}" if url else "wait for CI to settle",
                    ))
                    continue
                if conclusion in GREEN_CONCLUSIONS:
                    continue
                if github_failed_to_start(repository, record, runner=self.command_runner,
                                          environment=self.environment):
                    findings.append(PreflightFinding(
                        "ci", "fail",
                        f"GitHub failed to start {repository} {name} for {source[:8]}, so the run "
                        f"never tested the code{where}",
                        f"rerun it with gh run rerun {run_id} --repo metadatacenter/{repository}, "
                        f"or run cedarcli ci run {repository} --revision {repository}={source}",
                    ))
                    continue
                if self.accepted_red_develop.get(repository) == run_id:
                    findings.append(PreflightFinding(
                        "ci", "warn",
                        f"{repository} develop is {conclusion} in run {run_id}, "
                        f"accepted explicitly{where}",
                    ))
                    continue
                findings.append(PreflightFinding(
                    "ci", "fail",
                    f"{repository} {name} is {conclusion} for the train source "
                    f"{source[:8]} in run {run_id}{where}",
                    f"fix develop and build a new train, or accept this run with "
                    f"--accept-red-develop {repository}={run_id}",
                ))
            return findings
        return self._repository_findings(ask)

    @staticmethod
    def _remote_train_smoke_findings(manifest: dict, http, expected: dict) -> tuple[bool, list[str]]:
        """Check completed train remote smoke records, returning (has_proof_record, findings)."""
        train = manifest.get("train")
        train_state = manifest.get("trainState")
        train_state = train_state if isinstance(train_state, dict) else {}
        source_sha256 = train_state.get("sourceManifestSha256")
        completion_path = train_state.get("dockerCompletion")
        if not completion_path and isinstance(train, str) and train:
            completion_path = f"docker/completed/{train}.json"

        completion = None
        if http is not None and isinstance(completion_path, str) and completion_path:
            try:
                loaded, _ = TrainState(http).read_json(completion_path)
                if isinstance(loaded, dict):
                    completion = loaded
            except ReleaseError:
                completion = None

        if completion is None and (
            isinstance(train_state.get("wholeStackSmoke"), dict)
            or isinstance(train_state.get("freshStackAcceptance"), dict)
        ):
            completion = {
                "version": train,
                "sourceManifestSha256": source_sha256,
                "freshStackAcceptance": train_state.get("freshStackAcceptance"),
                "wholeStackSmoke": train_state.get("wholeStackSmoke"),
            }

        if not isinstance(completion, dict):
            return False, []
        if "wholeStackSmoke" not in completion and "freshStackAcceptance" not in completion:
            return False, []
        return True, smoke_gate.train_completion_findings(
            completion,
            expected,
            source_manifest_sha256=source_sha256 if isinstance(source_sha256, str) else None,
            train=train if isinstance(train, str) and train else None,
        )

    def check_smoke_gate(self) -> list[PreflightFinding]:
        """Refuse to release a source that neither local smoke nor verified train smoke covers.

        The question is asked of the train's source commits, for the reason the CI check gives:
        develop moves on between a train and its release, and the run that answers for what is
        being released is the one made against exactly that. When a local native `cedarcli test e2e`
        record covers the source, it satisfies the gate; otherwise a completed train's verified
        remote empty-volume `wholeStackSmoke` + `freshStackAcceptance` proof against those exact
        train sources also satisfies it.
        """
        expected = self.manifest.get("sourceRepositories") or {}
        if not expected:
            return [PreflightFinding(
                "smoke", "fail",
                "the manifest records no source repositories to match a smoke run against",
            )]
        local_findings = smoke_gate.findings_for(self.environment.get("CEDAR_HOME"), expected)
        if not local_findings:
            return []
        has_remote_proof, remote_findings = ReleasePreflight._remote_train_smoke_findings(
            self.manifest, getattr(self, "http", None), expected
        )
        if has_remote_proof and not remote_findings:
            return []
        messages = list(local_findings)
        if has_remote_proof:
            train = self.manifest.get("train") or "unknown"
            messages.append(
                f"remote smoke proof for train {train} was rejected: {'; '.join(remote_findings)}"
            )
        return [
            PreflightFinding("smoke", "fail", message, smoke_gate.REMEDY)
            for message in messages
        ]

    def check_components(self) -> list[PreflightFinding]:
        """Refuse to release a browser application that does not serve the components it pins.

        Gated at the check's own severity rather than under --strict. A host sits on the last
        published component for as long as it takes to publish the next one, so refusing on that
        would refuse nearly every release, and a gate that always refuses earns an override flag
        within a week. What is refused here is the condition a clean install cannot repair: bytes
        that are not the locked package, an element no locked bundle defines, or a pin the
        component's history cannot account for.

        A release builds frontends in an isolated workspace from the lock, so a bundle staged
        locally over a locked one never reaches it and is not asked about.
        """
        try:
            findings = ComponentWorker.findings(self.environment.get("CEDAR_HOME"))
        except ComponentGateError as error:
            return [PreflightFinding("components", "fail", str(error), COMPONENT_REMEDY)]
        return [
            PreflightFinding(
                "components", "fail",
                f"{finding.host} {finding.surface.value} {finding.component}: {finding.detail}",
                COMPONENT_REMEDY,
            )
            for finding in findings if finding.is_failure
        ]

    def _infrastructure_findings(self) -> list[PreflightFinding]:
        """The lock and all consumers come from the same immutable train."""
        def read(relative):
            return self._source_content(*relative.split("/", 1))

        revisions = self.manifest.get("sourceRepositories", {})
        remedy = "align the infrastructure pins with the train's toolchain.json and build a new train"
        if not all(isinstance(sha, str) and re.fullmatch("[0-9a-f]{40}", sha) for sha in revisions.values()):
            return [PreflightFinding("source", "fail", "missing or invalid train source revision", remedy)]
        return [
            PreflightFinding("source", "fail", f"train source {error}", remedy)
            for error in infrastructure_pins.findings(read, revisions, self._root, self._capture)
        ]

    def check_source_contract(self) -> list[PreflightFinding]:
        """Validate build and publication topology in the exact immutable train commits."""
        findings = []
        if "cedar-docker-build" in self.manifest.get("releaseRepositories", []):
            findings.extend(self._infrastructure_findings())
        source_version = self.manifest.get("sourceVersion")
        required: dict[str, set[str]] = {}
        for phase in self.manifest.get("mavenPhases", []):
            required.setdefault(phase.get("repository"), set()).add("mvnw")
        for surface in self.manifest.get("frontendSurfaces", FRONTEND_BUILD_SURFACES):
            repository = surface["repository"]
            if repository not in self.repositories:
                continue
            prefix = "" if surface["directory"] == "." else f"{surface['directory']}/"
            required.setdefault(repository, set()).update({
                f"{prefix}package.json", f"{prefix}package-lock.json",
            })
        registry = self.manifest.get("publicationPlan", {}).get("npm", {}).get("registry")
        for surface in self.manifest.get("publicationPlan", {}).get("npm", {}).get("surfaces", []):
            repository = surface.get("repository")
            directory = surface.get("directory", ".")
            prefix = "" if directory == "." else f"{directory}/"
            paths = required.setdefault(repository, set())
            paths.update({f"{prefix}package.json", f"{prefix}package-lock.json"})
            for relative in surface.get("preserveFiles", []):
                target = f"{prefix}{relative}"
                paths.add(target)
        for consumer in self.manifest.get("cee", {}).get("consumers", []):
            required.setdefault(consumer.get("repository"), set()).update({
                consumer.get("manifest"), consumer.get("lock"),
            })

        for repository, paths in sorted(required.items()):
            if not isinstance(repository, str):
                continue
            inventory = set(self._source_paths(repository))
            for relative in sorted(item for item in paths if isinstance(item, str)):
                if relative in inventory:
                    continue
                if relative.endswith("/license.txt") and "license.txt" in inventory:
                    continue
                findings.append(PreflightFinding(
                    "source", "fail",
                    f"train source {repository} is missing required release input {relative}",
                ))
        for surface in self.manifest.get("frontendSurfaces", FRONTEND_BUILD_SURFACES):
            repository = surface["repository"]
            if repository not in self.repositories:
                continue
            prefix = "" if surface["directory"] == "." else f"{surface['directory']}/"
            package = self._source_json(repository, f"{prefix}package.json")
            lock = self._source_json(repository, f"{prefix}package-lock.json")
            identity = f"{repository}:{surface['directory']}"
            try:
                pending = unreviewed_install_scripts(package, lock, identity)
            except ValueError as error:
                findings.append(PreflightFinding("npm-scripts", "fail", str(error)))
                continue
            if pending:
                findings.append(PreflightFinding(
                    "npm-scripts", "fail",
                    f"{identity} has unreviewed npm install scripts: " + ", ".join(pending),
                    "record an exact true/false allowScripts decision in the captured package.json",
                ))
        for phase in self.manifest.get("mavenPhases", []):
            repository = phase.get("repository")
            mode = self._source_mode(repository, "mvnw")
            if mode is not None and mode != "100755":
                findings.append(PreflightFinding(
                    "source", "fail",
                    f"train source {repository}:mvnw is not executable (Git mode {mode})",
                ))

        for repository, surfaces in NPM_VERSION_SURFACES.items():
            if repository not in self.manifest.get("releaseRepositories", []):
                continue
            for directory in surfaces:
                prefix = "" if directory == "." else f"{directory}/"
                package = self._source_json(repository, f"{prefix}package.json")
                lock = self._source_json(repository, f"{prefix}package-lock.json")
                root = (lock.get("packages") or {}).get("") if isinstance(lock, dict) else None
                if (
                    not isinstance(package, dict) or package.get("version") != source_version
                    or not isinstance(lock, dict) or lock.get("version") != source_version
                    or not isinstance(root, dict) or root.get("version") != source_version
                ):
                    findings.append(PreflightFinding(
                        "source", "fail",
                        f"{repository}:{directory} does not carry train source version {source_version} "
                        "in package.json and package-lock.json",
                    ))
        for repository in self.manifest.get("mavenRepositories", []):
            source = self.manifest.get("sourceRepositories", {}).get(repository)
            if not source:
                continue
            code, _, _ = self._capture([
                "git", "-C", str(self._root(repository)), "grep", "-q", "--fixed-strings",
                source_version, source, "--", "*pom.xml",
            ])
            if code != 0:
                findings.append(PreflightFinding(
                    "source", "fail",
                    f"train source {repository} has no Maven version {source_version} to stamp",
                ))
        special_markers = {
            "cedar-development": (
                "bin/util/set-env-generic.sh",
                [f"export CEDAR_VERSION={source_version}"],
            ),
            "cedar-docker-build": (
                "bin/cedar-images-base.sh",
                [
                    f"export IMAGE_VERSION={source_version}",
                    f"export CEDAR_MAVEN_VERSION={source_version}",
                ],
            ),
        }
        for repository, (relative, markers) in special_markers.items():
            if repository not in self.manifest.get("releaseRepositories", []):
                continue
            content = self._source_content(repository, relative)
            for marker in markers:
                if content is None or not exact_marker(marker).search(content.encode()):
                    findings.append(PreflightFinding(
                        "source", "fail",
                        f"train source {repository}:{relative} does not contain {marker!r}",
                    ))
            if repository == "cedar-docker-build":
                defaults = self.manifest.get("dockerFrontendDefaults") or {}
                variables = set(defaults.get("nextDevelopment", {})) | set(defaults.get("release", {}))
                for variable in sorted(variables):
                    declared = 0 if content is None else len(re.findall(
                        rf"^export {re.escape(variable)}=", content, re.MULTILINE))
                    if declared != 1:
                        findings.append(PreflightFinding(
                            "source", "fail",
                            f"train source {repository}:{relative} "
                            + (f"declares {variable} {declared} times, and the release stamps one "
                               "declaration" if declared else
                               f"does not declare {variable}, which the release stamps into its "
                               "Docker defaults"),
                            "declare the variable once in the images base script, or drop it from "
                            "frontend-train.json, and build a new train",
                        ))
        for repository in self.development_only_repositories:
            for relative, artifacts in NEXT_DEVELOPMENT_VERSION_FILES.get(repository, {}).items():
                content = self._source_content(repository, relative)
                for artifact in artifacts:
                    pattern = maven_dependency_version(artifact, source_version or "")
                    if content is None or len(pattern.findall(content.encode())) != 1:
                        findings.append(PreflightFinding(
                            "source", "fail",
                            f"train source {repository}:{relative} does not name {artifact} at "
                            f"train source version {source_version} exactly once",
                            f"name {source_version} for {artifact} on {repository} develop, and "
                            "build a new train",
                        ))
        if "cedar-docker-deploy" in self.manifest.get("releaseRepositories", []):
            matches = 0
            for relative in self._source_paths("cedar-docker-deploy"):
                if not relative.endswith(".env"):
                    continue
                content = self._source_content("cedar-docker-deploy", relative)
                matches += int(content is not None and bool(exact_marker(
                    f"CEDAR_DOCKER_VERSION={source_version}").search(content.encode())))
            if not matches:
                findings.append(PreflightFinding(
                    "source", "fail",
                    "train source cedar-docker-deploy has no deployment version "
                    f"{source_version} to stamp",
                ))
        for surface in self.manifest.get("publicationPlan", {}).get("npm", {}).get("surfaces", []):
            repository = surface.get("repository")
            directory = surface.get("directory", ".")
            relative = "package.json" if directory == "." else f"{directory}/package.json"
            package = self._source_json(repository, relative)
            configured = (package.get("publishConfig") or {}).get("registry") \
                if isinstance(package, dict) else None
            if registry and configured != registry:
                findings.append(PreflightFinding(
                    "source", "fail",
                    f"{repository}:{relative} publishes to {configured!r}, expected {registry}",
                ))
        return findings

    def check_generated_version_files(self) -> list[PreflightFinding]:
        """Find version-bearing generated files the stamping table does not declare.

        An undeclared file is regenerated during the build with the release version inside,
        which the prepared-file guard then reports as drift. Declaring it is the fix, and
        finding it here costs a directory walk rather than a build.
        """
        findings = []
        for repository in self.repositories:
            root = self._root(repository)
            if not root.is_dir():
                continue
            declared = set(MAVEN_GENERATED_VERSION_FILES.get(repository, {}))
            source = self.manifest.get("sourceRepositories", {}).get(repository)
            candidates = (
                self._source_paths(repository) if source else [
                    path.relative_to(root).as_posix()
                    for glob in GENERATED_VERSION_FILE_GLOBS for path in root.glob(glob)
                ]
            )
            for relative in sorted(set(candidates)):
                if not any(fnmatch.fnmatch(relative, glob) for glob in GENERATED_VERSION_FILE_GLOBS):
                    continue
                if relative in declared:
                    continue
                findings.append(PreflightFinding(
                    "generated-files", "fail",
                    f"{repository} regenerates {relative}, which carries the version and "
                    "is not declared",
                    f"add {relative} to MAVEN_GENERATED_VERSION_FILES[{repository!r}]",
                ))
        return findings

    def check_license_files(self) -> list[PreflightFinding]:
        findings = []
        for repository in self.repositories:
            root = self._root(repository)
            if not root.is_dir():
                continue
            source = self.manifest.get("sourceRepositories", {}).get(repository)
            content = self._source_content(repository, LICENSE_FILE_NAME) if source else None
            path = root / LICENSE_FILE_NAME
            if content is None and not source and path.is_file():
                content = path.read_text(encoding="utf-8", errors="replace")
            if content is None:
                findings.append(PreflightFinding(
                    "license", "warn",
                    f"{repository} has no {LICENSE_FILE_NAME}, so its copyright year is not stamped",
                ))
                continue
            if not LICENSE_COPYRIGHT_RE.search(content):
                findings.append(PreflightFinding(
                    "license", "fail",
                    f"{repository} has a {LICENSE_FILE_NAME} with no recognisable copyright year",
                    f"restore the 'Copyright (c) YYYY,' line in {path}",
                ))
        return findings

    def check_remote_survey(self) -> list[PreflightFinding]:
        """Refuse to publish over work that exists only on main.

        A file that main carries and the train's develop does not is a commit someone made
        straight to main, or a hotfix nobody back-merged. The release replaces it, and the
        replacement is a push: the work is gone from the branch that carries it, and the
        release that removed it says nothing at the time. This was an advisory once, and a
        hotfix and the unit test guarding it came within one reading of that line of being
        deleted by a release nobody would have thought to question.

        Naming the repository accepts the replacement, for the case where develop deleted the
        file deliberately and main is simply behind.
        """
        try:
            replaced = ReleaseRemoteIntegrator(self.state, environment=self.environment).survey(
                self.manifest)
        except ReleaseError as error:
            return [PreflightFinding("remote", "fail", str(error))]
        findings = []
        for repository, paths in sorted(replaced.items()):
            # Classification is evidence for review, never permission to discard a file.
            outputs = [surface for surface in NPM_RELEASE_SURFACES
                       if surface['repository'] == repository and surface.get('buildOutput')]
            def describe(path):
                for surface in outputs:
                    directory = PurePosixPath(surface['directory'])
                    relative = PurePosixPath(path)
                    if directory in relative.parents and str(relative.relative_to(directory)) not in surface.get('preserveFiles', []):
                        return f"{path} [declared generated distribution; rebuilt from {surface['buildOutput']}]"
                return f"{path} [source or unclassified; review required]"
            listing = ", ".join(describe(path) for path in paths)
            if repository in self.accepted_main_only:
                findings.append(PreflightFinding(
                    "remote", "warn",
                    f"{repository} carries {len(paths)} file(s) on main alone, replaced with "
                    f"this release by explicit acceptance: {listing}",
                ))
                continue
            findings.append(PreflightFinding(
                "remote", "fail",
                f"{repository} carries {len(paths)} file(s) on main alone, which the release "
                f"replaces: {listing}",
                f"port main's commits to develop and build a new train, or accept the "
                f"replacement with --accept-main-only {repository}",
            ))
        return findings
