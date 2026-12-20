"""CEDAR release acceptance."""
from __future__ import annotations
from org.metadatacenter.release_support.layout import development_tool
from org.metadatacenter.util.InvocationContext import invocation_environment, process_environment
from org.metadatacenter.util.SubprocessDiagnostics import describe_subprocess_failure
from pathlib import Path, PurePosixPath
import datetime as dt
import json
import os
import subprocess
import sys
from org.metadatacenter.release_support.parallel import checked_map
from org.metadatacenter.release_support.errors import (
    ReleaseError,
)
from org.metadatacenter.release_support.distribution import ReleaseDistributionMaterializer
from org.metadatacenter.release_support.integration import (
    ReleaseRemoteIntegrator,
)
from org.metadatacenter.release_support.publication import (
    ReleaseArtifactPublisher,
)
from org.metadatacenter.release_support.state import (
    ReleaseState,
)


def _publication_evidence_by_plan(
    manifest: dict,
    publisher: ReleaseArtifactPublisher,
    *,
    require_complete: bool,
) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Split publication evidence by task plan, including pre-split release ledgers.

    Early ledgers stored the next-development snapshot tasks in ``artifactPublication``.
    The phase was later split so snapshots could precede remote integration. Task identity,
    rather than the containing field, is therefore the durable way to interpret evidence.
    """
    release_tasks = publisher.tasks(manifest)
    snapshot_tasks = publisher.snapshot_tasks(manifest)
    release_ids = {task["id"] for task in release_tasks}
    snapshot_ids = {task["id"] for task in snapshot_tasks}
    if release_ids & snapshot_ids:
        raise ReleaseError("release and snapshot publication plans overlap")
    records: dict[str, dict] = {}
    for field in ("artifactPublication", "snapshotPublication"):
        section = manifest.get(field) or {}
        if not isinstance(section, dict):
            raise ReleaseError(f"{field} is not an object")
        completed = section.get("completedTasks", {})
        if not isinstance(completed, dict):
            raise ReleaseError(f"{field} completedTasks is not an object")
        for key, record in completed.items():
            if not isinstance(record, dict):
                raise ReleaseError(f"recorded publication task {key} is not an object")
            identifier = record.get("id", key)
            if identifier != key:
                raise ReleaseError(f"recorded publication task key differs from {identifier}")
            if identifier in records:
                raise ReleaseError(f"recorded publication task appears twice: {identifier}")
            records[identifier] = record
    unknown = set(records) - release_ids - snapshot_ids
    if unknown:
        raise ReleaseError(
            "recorded publication tasks no longer exist: " + ", ".join(sorted(unknown)))
    if require_complete:
        missing_release = release_ids - set(records)
        missing_snapshots = snapshot_ids - set(records)
        if missing_release or missing_snapshots:
            missing = sorted(missing_release | missing_snapshots)
            raise ReleaseError("release publication evidence is incomplete: " + ", ".join(missing))
    release_records = [records[task["id"]] for task in release_tasks if task["id"] in records]
    snapshot_records = [records[task["id"]] for task in snapshot_tasks if task["id"] in records]
    return release_tasks, release_records, snapshot_tasks, snapshot_records


class ReleaseAcceptance:
    """Prove a finished release from outside the ledger that recorded it.

    Each phase verifies its own work as it goes, but nothing until now asked whether the
    release as a whole holds once every phase has run. That question was answered by hand
    for 2.9.3, and an answer given by hand is one a release cannot be left alone to reach.
    """

    def __init__(
        self,
        state: ReleaseState,
        *,
        remote_integrator: "ReleaseRemoteIntegrator | None" = None,
        publisher: "ReleaseArtifactPublisher | None" = None,
        development_validator=None,
        environment=None,
    ):
        self.state = state
        self.environment = dict(invocation_environment() if environment is None else environment)
        self.remote_integrator = remote_integrator or ReleaseRemoteIntegrator(
            state, environment=self.environment)
        self.publisher = publisher or ReleaseArtifactPublisher(
            state, environment=self.environment)
        self.development_validator = (
            development_validator or self._run_development_validator
        )

    def _check(self, name: str, detail: str) -> dict:
        return {"check": name, "detail": detail}

    def _remote_state_still_holds(self, manifest: dict) -> list[dict]:
        records = manifest.get("remoteIntegration", {}).get("completedTasks", {})
        expected = {task["id"] for task in self.remote_integrator.tasks(manifest)}
        if not isinstance(records, dict) or set(records) != expected:
            missing = expected - set(records) if isinstance(records, dict) else expected
            extra = set(records) - expected if isinstance(records, dict) else set()
            detail = []
            if missing:
                detail.append("missing " + ", ".join(sorted(missing)))
            if extra:
                detail.append("unknown " + ", ".join(sorted(extra)))
            raise ReleaseError("remote integration evidence is incomplete: " + "; ".join(detail))
        checked_map(lambda record: self.remote_integrator.verify_record(manifest, record),
                    records.values())
        tag = f"release-{manifest['releaseVersion']}"
        # A repository whose develop alone the release advanced carries no release tag.
        tagged = sum(1 for record in records.values() if "tag" in record)
        return [
            self._check(
                "remote-integration",
                f"{len(records)} repositories still carry their exact integrated refs",
            ),
            self._check(
                "release-tag",
                f"{tag} present at the recorded commit in all {tagged} repositories",
            ),
        ]

    def _published_artifacts_still_hold(self, manifest: dict) -> list[dict]:
        release_tasks, records, snapshot_tasks, snapshots = _publication_evidence_by_plan(
            manifest, self.publisher, require_complete=True)
        checked_map(lambda item: self.publisher.verify_record(manifest, *item),
                    [(record, release_tasks) for record in records]
                    + [(record, snapshot_tasks) for record in snapshots])
        return [self._check(
            "artifact-publication",
            f"{len(records)} release and {len(snapshots)} snapshot publication tasks still "
            "match their published bytes")]

    def _consumers_pin_the_proven_cee(self, manifest: dict) -> list[dict]:
        cee = manifest["cee"]
        expected = cee["public"]["version"]
        consumers = cee.get("consumers", [])
        for consumer in consumers:
            repository = consumer["repository"]
            if repository not in manifest.get("releaseRepositories", []):
                continue
            record = manifest.get("remoteIntegration", {}).get("completedTasks", {})
            if not any(item.get("repository") == repository for item in record.values()):
                raise ReleaseError(f"{repository} was never integrated, so its CEE pin is unproven")
        checks = [self._check(
            "cee-pin",
            f"{len(consumers)} consumer(s) pin the proven public CEE {expected}")]
        surfaces = manifest.get("publicationPlan", {}).get("npm", {}).get("surfaces", [])
        openview = next((
            surface for surface in surfaces
            if surface.get("id") == "openview" and isinstance(surface.get("ceeRuntime"), dict)
        ), None)
        if openview is None:
            return checks
        distribution_id = "release:npm:openview:distribution"
        distribution = manifest.get("distributionMaterialization", {}).get(
            "completedTasks", {}).get(distribution_id)
        cee_runtime = distribution.get("ceeRuntime") if isinstance(distribution, dict) else None
        if not isinstance(cee_runtime, dict) or cee_runtime.get("version") != expected:
            raise ReleaseError("OpenView has no proven runtime CEE distribution")
        publication = manifest.get("artifactPublication", {}).get(
            "completedTasks", {}).get("npm:release:openview")
        runtime_files = publication.get("runtimeFiles") if isinstance(publication, dict) else None
        root = Path(manifest["versionPreparation"]["release"]["workspace"]) / openview["repository"]
        verified_runtime = ReleaseDistributionMaterializer._cee_evidence(
            manifest, root, root / openview["directory"], openview)
        if verified_runtime != cee_runtime:
            raise ReleaseError("OpenView runtime CEE evidence changed before acceptance")
        relative = verified_runtime["distribution"]
        if (
            not isinstance(runtime_files, dict)
            or runtime_files.get(relative) != cee_runtime.get("servedBundleSha256")
        ):
            raise ReleaseError("published OpenView artifact does not contain its proven runtime CEE")
        checks.append(self._check(
            "openview-cee-runtime",
            f"OpenView distribution and npm artifact contain the normalized CEE {expected}",
        ))
        return checks

    def _consumers_pin_the_proven_components(self, manifest: dict) -> list[dict]:
        """Each released consumer of CED or CEVCD installs the public package the plan proved."""
        components = manifest.get("publicComponents") or {}
        if not components:
            return []
        root = Path(manifest["versionPreparation"]["release"]["workspace"])
        integrated = {
            item.get("repository")
            for item in manifest.get("remoteIntegration", {}).get("completedTasks", {}).values()
        }
        checks = []
        for identifier, record in sorted(components.items()):
            public = record["public"]
            wiring = [consumer for consumer in manifest.get("componentWiring", [])
                      if consumer.get("package", {}).get("name") == public["name"]]
            if not wiring:
                raise ReleaseError(f"no consumer was wired to the public {public['name']}")
            for consumer in wiring:
                repository = consumer["repository"]
                if repository not in integrated:
                    raise ReleaseError(
                        f"{repository} was never integrated, so its {public['name']} pin is unproven")
                lock_path = root / repository / consumer["lock"]
                try:
                    lock = json.loads(lock_path.read_bytes())
                except (OSError, json.JSONDecodeError) as error:
                    raise ReleaseError(f"cannot read {lock_path}: {error}") from error
                installed = lock.get("packages", {}).get(
                    f"node_modules/{consumer['dependency']}", {})
                if any(installed.get(field) != public[key] for field, key in (
                        ("version", "version"), ("resolved", "tarball"),
                        ("integrity", "integrity"))):
                    raise ReleaseError(
                        f"{lock_path} does not install the proven public "
                        f"{public['name']}@{public['version']}")
            checks.append(self._check(
                f"{identifier}-pin",
                f"{len(wiring)} consumer(s) pin the proven public {public['name']} "
                f"{public['version']}"))
        return checks

    def _run_development_validator(self, manifest: dict) -> str:
        workspace = Path(
            manifest.get("versionPreparation", {})
            .get("nextDevelopment", {})
            .get("workspace", "")
        )
        script = development_tool(workspace, "build", "build_train.py")
        configuration = script.parent
        required = [
            script,
            configuration / "build-train.json",
            configuration / "frontend-train.json",
            configuration / "docker-train.json",
        ]
        missing = [str(path) for path in required if not path.is_file()]
        if missing:
            raise ReleaseError(
                "next-development train validation inputs are missing: " + ", ".join(missing)
            )
        command = [
            sys.executable,
            str(script),
            "--config", str(configuration / "build-train.json"),
            "validate-local",
            "--workspace", str(workspace),
            "--frontend-config", str(configuration / "frontend-train.json"),
            "--docker-config", str(configuration / "docker-train.json"),
            "--expected-source-version", manifest["nextDevelopmentVersion"],
        ]
        environment = dict(self.environment)
        environment.update({
            "CEDAR_HOME": str(workspace),
            "CI": "true",
            "NG_CLI_ANALYTICS": "false",
        })
        try:
            result = subprocess.run(
                command, check=False, text=True, capture_output=True, env=process_environment(environment),
            )
        except OSError as error:
            raise ReleaseError(f"cannot validate next-development train state: {error}") from error
        output = "\n".join(
            part.strip() for part in (result.stdout, result.stderr) if part and part.strip()
        )
        if result.returncode:
            raise ReleaseError(
                "next-development train validation "
                f"{describe_subprocess_failure(result.returncode)}: {output}"
            )
        return output.splitlines()[-1] if output else "local train configuration passed"

    def _next_development_can_seed_train(self, manifest: dict) -> list[dict]:
        detail = self.development_validator(manifest)
        return [self._check(
            "next-development-train",
            f"{manifest['nextDevelopmentVersion']} can seed the next train: {detail}",
        )]

    def run(self, manifest: dict) -> dict:
        self.publisher.ensure_nexus_ready("release acceptance")
        checks = []
        checks.extend(self._remote_state_still_holds(manifest))
        checks.extend(self._published_artifacts_still_hold(manifest))
        checks.extend(self._consumers_pin_the_proven_cee(manifest))
        checks.extend(self._consumers_pin_the_proven_components(manifest))
        checks.extend(self._next_development_can_seed_train(manifest))
        return {
            "acceptedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
            "checks": checks,
        }
