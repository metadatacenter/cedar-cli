"""Release commands and compatibility exports for the release component API."""
from __future__ import annotations
from org.metadatacenter.util.InvocationContext import invocation_environment

import base64
import copy
from contextlib import contextmanager
import fcntl
import dataclasses
import datetime as dt
import fnmatch
import gzip
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
import typer
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text
from org.metadatacenter.github_ci import (
    GREEN_CONCLUSIONS,
    GithubCIProbeError,
    latest_runs_by_name,
    probe_exact_commit,
    run_url,
)
from org.metadatacenter.npm_policy import (
    npm_user_config_findings,
    unreviewed_install_scripts,
)
from org.metadatacenter import smoke_gate
from org.metadatacenter.util.NexusCredentials import CredentialError, environment_with_nexus_credentials
from org.metadatacenter.util.BuildTrain import BuildTrain
from org.metadatacenter.util.Util import Util
from org.metadatacenter.util.BuildSafety import (
    BuildSafetyError,
    embedded_mongo_processes,
    require_no_embedded_mongo_processes,
    wait_for_no_embedded_mongo_processes,
)
from org.metadatacenter.util.SubprocessDiagnostics import describe_subprocess_failure

from org.metadatacenter.release_support.acceptance import (
    ReleaseAcceptance,
    _publication_evidence_by_plan,
)

from org.metadatacenter.release_support.archives import UnsafeArchive, extract_within

from org.metadatacenter.release_support.development import DevelopmentVerifier, verify_active_development

from org.metadatacenter.release_support.distribution import (
    ReleaseDistributionMaterializer,
)

from org.metadatacenter.release_support.errors import (
    ReleaseError,
    RetryableReleaseError,
    NexusRetryableError,
    combined_failure,
)

from org.metadatacenter.release_support.hashes import (
    _directory_file_hashes,
    _file_sha256,
    _json_bytes,
    _sha256,
)

from org.metadatacenter.release_support.integration import (
    ReleaseRemoteIntegrator,
)

from org.metadatacenter.release_support.lifecycle import (
    RELEASE_FINAL_PHASES,
    RELEASE_STAGES,
    release_stages,
    RELEASE_TERMINAL_PHASE,
    REWIND_TO_FRONTENDS,
    ReleaseStage,
    TRANSIENT_RETRY_ATTEMPTS,
    TRANSIENT_RETRY_BACKOFF_SECONDS,
    _drive_release,
    _next_release_stage,
    _release_stage_has_finished,
    abandon_active_release,
    accept_active_release,
    advance_active_release,
    create_active_release_refs,
    integrate_active_release,
    prepare_active_release,
    prepare_active_release_versions,
    publish_active_release,
    publish_active_release_snapshots,
    validate_active_release_builds,
)

from org.metadatacenter.release_support.output import (
    console,
)

from org.metadatacenter.release_support.packages import (
    load_model_runtime,
    _model_runtime_fingerprints,
    _integration_manifests,
    _bundle_pairs,
    _canonicalize_minified_renames,
    _normalize_bundle_provenance,
    _normalize_license_identity,
    _normalize_package_metadata,
    _normalized_bundle_manifest,
    _normalized_component_manifest,
    _one_match,
    _public_release_changelog,
    _read_package_json,
    _replace_once,
    _tarball_files,
    _tree_digest,
    _verify_bundle,
    _verify_integrity,
    compare_cee_packages,
    compare_component_packages,
)

from org.metadatacenter.release_support.readiness import (
    _configuration,
    cee_consumer_findings,
    readiness_findings,
    required_artifact_findings,
    surface_findings,
    version_findings,
)
from org.metadatacenter.release_support.packaging import (
    _archive,
    _reason,
    packaging_findings,
    packaging_preflight,
)
from org.metadatacenter.release_support.planning import (
    ReleasePlanner,
    _verify_public_records,
)

from org.metadatacenter.release_support.follow_through import (
    FollowThroughStep,
    KeycloakWait,
    _cli_runner,
    _git_runner,
    _refresh_baselines,
    refresh_keycloak,
    baseline_count_changes,
    follow_through_steps,
    run_follow_through,
)

from org.metadatacenter.release_support.policy import (
    ABANDONABLE_RELEASE_PHASES,
    ACCEPT_MAIN_ONLY_HELP,
    ACCEPT_RED_DEVELOP_HELP,
    ACCEPT_RED_DEVELOPMENT_HELP,
    CHECKOUT_BYTES_PER_REPOSITORY,
    DEV_CEE_NAME,
    DEV_MODEL_SPEC_RE,
    FRONTEND_BUILD_SURFACES,
    FRONTEND_BYTES_PER_SURFACE_VARIANT,
    GENERATED_VERSION_FILE_GLOBS,
    GIT_SHA_RE,
    INDEPENDENT_RELEASE_REPOSITORIES,
    LICENSE_COPYRIGHT_RE,
    LICENSE_FILE_NAME,
    LINUX_JVM_ROOT,
    LOAD_TRACE_RE,
    MAVEN_BYTES_PER_REPOSITORY_VARIANT,
    MAVEN_GENERATED_VERSION_FILES,
    MAVEN_RELEASE_REPOSITORY,
    MAVEN_SNAPSHOT_REPOSITORY,
    MINIMUM_SPACE_HEADROOM_BYTES,
    NEXT_DEVELOPMENT_VERSION_FILES,
    NEXT_VERSION_RE,
    NEXUS_AUTHENTICATED_ENDPOINT,
    PUBLIC_COMPONENTS,
    PublicComponent,
    NEXUS_HOST,
    NEXUS_NPM_REGISTRY,
    NEXUS_REPOSITORY_PROBE,
    NEXUS_WRITABLE_ENDPOINT,
    NODE_24_CANDIDATE_DIRECTORIES,
    NPM_RELEASE_SURFACES,
    NPM_VERSION_SURFACES,
    PROFILE_COMMAND,
    PROFILE_REQUIRED_VARIABLES,
    PUBLICATION_CACHE_AND_LOG_BYTES,
    PUBLIC_CEE_NAME,
    PUBLIC_NPM_REGISTRY,
    REQUIRED_CEE_FILES,
    REQUIRED_JAVA_MAJOR,
    REQUIRED_NODE_VERSION,
    REQUIRED_TOOLS,
    RETRYABLE_TRANSPORT_TEXT,
    SHA256_RE,
    SPACE_HEADROOM_PERCENT,
    STABLE_VERSION_RE,
    _development_only_candidates,
    _development_only_repositories,
    _integration_repositories,
    _stable_version_key,
    _validate_stable_version,
    maven_dependency_version,
)

from org.metadatacenter.release_support.preflight import (
    PreflightFinding,
    ReleasePreflight,
    ReleaseSpaceBudget,
    ReleaseSpaceEstimator,
    record_acceptances,
    recorded_acceptances,
)

from org.metadatacenter.release_support.presentation import (
    _ACTIVE_RELEASE_SECTIONS,
    _publication_progress,
    _release_progress,
    _release_elapsed,
    release_heartbeat,
    _release_watch_summary,
    _render_plan,
    _render_preflight_findings,
    _render_release_status,
    _watch_release,
)

from org.metadatacenter.release_support.publication import (
    ReleaseArtifactPublisher,
    _extract_source_archive,
)

from org.metadatacenter.release_support.refs import (
    ReleaseRefCreator,
)

from org.metadatacenter.release_support.state import (
    ReleaseState,
)

from org.metadatacenter.release_support.node_provision import (
    NodeProvisionError,
    _archive_sha256,
    _download_archive,
    node_platform,
    provision_node,
    toolchain_root,
)

from org.metadatacenter.release_support.toolchain import (
    ToolchainResolver,
    java_remediation,
    node_24_remediation,
)

from org.metadatacenter.release_support.toolchain_manifest import (
    Toolchain,
    ToolchainManifestError,
    _version,
    load,
    parse,
    version_at_least,
    version_matches,
)

from org.metadatacenter.release_support.tool_provision import (
    ToolProvisionError,
    _sha512,
    chrome_platform,
    playwright_image_digest,
    provision_chrome,
    provision_playwright_image,
    provision_maven,
    provision_npm_tools,
    provision_python,
    python_candidates,
)

from org.metadatacenter.release_support.toolchain_check import (
    ToolStatus,
    _jar_version,
    _keycloak_version,
    _opensearch_version,
    _run,
    _search,
    _walk,
    docker_image_pins,
    locked_drift,
    opensearch_pins,
    opensearch_source_pins,
    playwright_image_references,
    playwright_lock_versions,
    python_lock_drift,
    statuses,
    summary,
)

from org.metadatacenter.release_support.transport import (
    HttpClient,
    NexusCircuitBreaker,
    TrainState,
    _command_failure_is_retryable,
    _environment_with_nexus_credentials,
    _raise_command_failure,
)

from org.metadatacenter.release_support.scheduling import build_edges
from org.metadatacenter.release_support.parallel import checked_map
from org.metadatacenter.release_support.readiness import docker_default_findings
from org.metadatacenter.release_support.layout import development_tool
from org.metadatacenter.release_support.validation import (
    ReleaseBuildValidator,
    _setup_beyond_install,
)

from org.metadatacenter.release_support.versioning import (
    ReleaseVersionPreparer,
)

from org.metadatacenter.release_support.workspace import (
    ReleaseWorkspacePreparer,
)

app = typer.Typer()


def _activate_toolchain() -> None:
    """Give this invocation the release's Java and Node before any check or build asks for them."""
    for note in ToolchainResolver(invocation_environment()).resolve():
        console.print(f"Toolchain:           {note}")


def _build_or_exit(
    release_version: str,
    next_version: str,
    from_train: str,
    cee_version: str,
    ced_version: str | None = None,
    cevcd_version: str | None = None,
) -> dict:
    component_versions = {
        identifier: version
        for identifier, version in (("ced", ced_version), ("cevcd", cevcd_version))
        if version
    }
    try:
        return ReleasePlanner().build(
            release_version=release_version,
            next_version=next_version,
            train=from_train,
            cee_version=cee_version,
            component_versions=component_versions,
        )
    except ReleaseError as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        raise typer.Exit(1) from error


def _parse_accepted_red_develop(
    values: list[str] | None, option: str = "--accept-red-develop",
) -> dict[str, str]:
    accepted = {}
    for value in values or []:
        repository, separator, run_id = value.partition("=")
        if not separator or not repository.strip() or not run_id.strip():
            console.print(
                f"[red]{option} expects <repository>=<run-id>, not {value!r}[/red]")
            raise typer.Exit(1)
        accepted[repository.strip()] = run_id.strip()
    return accepted


def _release_gate_or_exit(
    manifest: dict,
    accepted_red_develop: dict[str, str],
    accepted_main_only: set[str] | None = None,
) -> None:
    """Report every settled precondition, and stop before any state changes if one failed."""
    try:
        findings = ReleasePreflight(
            manifest,
            accepted_red_develop=accepted_red_develop,
            accepted_main_only=accepted_main_only,
        ).run()
    except ReleaseError as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        raise typer.Exit(1) from error
    _render_preflight_findings(findings)


def _release_resume_gate_or_exit(manifest: dict) -> None:
    accepted_red_develop, accepted_main_only = recorded_acceptances(manifest)
    try:
        findings = ReleasePreflight(
            manifest,
            accepted_red_develop=accepted_red_develop,
            accepted_main_only=accepted_main_only,
        ).run_resume()
    except ReleaseError as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        raise typer.Exit(1) from error
    _render_preflight_findings(findings)


@app.command("readiness")
def readiness(
    full: bool = typer.Option(False, "--full", help="Report packages, pins, exact-source CI, smoke and train eligibility together"),
    model_version: str = typer.Option(None, "--model-version", help="Expected public TypeScript model version"),
    cee_version: str = typer.Option(None, "--cee-version", help="Expected public CEE version"),
    ced_version: str = typer.Option(None, "--ced-version", help="Expected public CED version"),
    cevcd_version: str = typer.Option(None, "--cevcd-version", help="Expected public CEVCD version"),
    from_train: str = typer.Option(None, "--from-train", help="Completed train whose artifacts and source should be checked"),
    release_version: str = typer.Option(
        None, "--version", help="Intended CEDAR release version, to check the arithmetic"),
    next_version: str = typer.Option(
        None, "--next-version", help="Intended next SNAPSHOT version"),
    skip_packaging: bool = typer.Option(
        False, "--skip-packaging",
        help="Omit the per-surface npm pack, which is the slowest check"),
):
    """Settle every release precondition a train has no bearing on, before building one.

    `plan` needs a completed train, so the checks it makes that only read the workspace are
    unreachable until one exists — and repairing what they find spends that train, because a
    release stamps the exact commits its train captured. This asks them first.
    """
    _activate_toolchain()
    cedar_home = Util.cedar_home or invocation_environment().get("CEDAR_HOME")
    if not cedar_home:
        console.print("[red]CEDAR_HOME is not set[/red]")
        raise typer.Exit(1)
    if full:
        from org.metadatacenter.release_readiness_report import ReadinessReport
        rows = ReadinessReport(cedar_home).run(version=release_version, next_version=next_version,
            model_version=model_version, cee_version=cee_version, train=from_train,
            packaging=not skip_packaging,
            component_versions={identifier: version for identifier, version in
                                (("ced", ced_version), ("cevcd", cevcd_version)) if version})
        for row in rows:
            console.print(f"{row['status'].upper()} — {row['check']}: {row['detail']}", markup=False)
            if row['next']:
                console.print(f"  Next: {row['next']}", markup=False)
        console.print('Readiness is advisory; release plan/start still enforce every release gate.')
        raise typer.Exit(0 if all(row['status'] == 'pass' for row in rows) else 1)
    if model_version or cee_version or ced_version or cevcd_version or from_train:
        console.print('Package and train options require --full.')
        raise typer.Exit(1)
    try:
        findings = readiness_findings(
            cedar_home, release_version, next_version, packaging=not skip_packaging)
    except ReleaseError as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        raise typer.Exit(1) from error
    if not findings:
        console.print("[green]Release readiness: every workspace precondition settled[/green]")
        console.print("Workspace checks passed; use --full for packages, CI, smoke and train evidence.")
        return
    console.print(f"[red]{len(findings)} precondition(s) would refuse a release:[/red]")
    for finding in findings:
        console.print(f"  - {finding}", markup=False)
    console.print(
        "Repair these before building the train, rather than after: a train is spent by the "
        "commit that fixes them.")
    raise typer.Exit(1)


@app.command("plan")
def plan(
    release_version: str = typer.Option(..., "--version", help="Explicit CEDAR release version"),
    next_version: str = typer.Option(..., "--next-version", help="Explicit next SNAPSHOT version"),
    from_train: str = typer.Option(..., "--from-train", help="Completed development build train"),
    cee_version: str = typer.Option(..., "--cee-version", help="Exact public npmjs CEE version"),
    ced_version: str = typer.Option(..., "--ced-version", help="Exact public npmjs CED version"),
    cevcd_version: str = typer.Option(..., "--cevcd-version", help="Exact public npmjs CEVCD version"),
    accept_red_develop: list[str] = typer.Option(
        None, "--accept-red-develop", help=ACCEPT_RED_DEVELOP_HELP),
    accept_main_only: list[str] = typer.Option(
        None, "--accept-main-only", help=ACCEPT_MAIN_ONLY_HELP),
):
    """Settle every release precondition without changing release state."""
    _activate_toolchain()
    manifest = _build_or_exit(
        release_version, next_version, from_train, cee_version, ced_version, cevcd_version)
    _render_plan(manifest)
    _release_gate_or_exit(
        manifest,
        _parse_accepted_red_develop(accept_red_develop),
        {value.strip() for value in (accept_main_only or []) if value.strip()},
    )
    console.print("No changes made.")


@app.command("start")
def start(
    release_version: str = typer.Option(..., "--version", help="Explicit CEDAR release version"),
    next_version: str = typer.Option(..., "--next-version", help="Explicit next SNAPSHOT version"),
    from_train: str = typer.Option(..., "--from-train", help="Completed development build train"),
    cee_version: str = typer.Option(..., "--cee-version", help="Exact public npmjs CEE version"),
    ced_version: str = typer.Option(..., "--ced-version", help="Exact public npmjs CED version"),
    cevcd_version: str = typer.Option(..., "--cevcd-version", help="Exact public npmjs CEVCD version"),
    accept_red_develop: list[str] = typer.Option(
        None, "--accept-red-develop", help=ACCEPT_RED_DEVELOP_HELP),
    accept_main_only: list[str] = typer.Option(
        None, "--accept-main-only", help=ACCEPT_MAIN_ONLY_HELP),
    jobs: int = typer.Option(None, "--jobs", min=1, max=16, help="Concurrent isolated release builds (defaults to host CPU/RAM scale)"),
    workers: int = typer.Option(None, "--workers", min=1, max=16, help="Workers within each frontend build (defaults to host CPU/RAM scale)"),
    maven_threads: int = typer.Option(None, "--maven-threads", min=1, max=16, help="Maven reactor threads per variant (defaults to host CPU/RAM scale)"),
    full_frontend_tests: bool = typer.Option(
        False, "--full-frontend-tests",
        help="Re-run every release frontend browser/unit suite even when only versions and proven-equivalent component pins changed"),
    remote_development_ci: bool = typer.Option(
        False, "--remote-development-ci",
        help="Wait for remote GitHub Actions on all next-development commits instead of verifying mechanical version bumps locally"),
    verbose: bool = typer.Option(
        False, "--verbose", help="Stream full task output instead of compact progress"),
):
    """Run a manifest-owned train release through verified Git and publication stages."""
    from org.metadatacenter.util.InvocationContext import host_release_concurrency
    state = ReleaseState()
    try:
        with state.exclusive():
            _activate_toolchain()
            manifest = _build_or_exit(
                release_version, next_version, from_train, cee_version, ced_version, cevcd_version)
            defaults = host_release_concurrency()
            manifest["buildConcurrency"] = {
                "jobs": defaults["jobs"] if jobs is None else jobs,
                "workers": defaults["workers"] if workers is None else workers,
                "mavenThreads": defaults["mavenThreads"] if maven_threads is None else maven_threads,
            }
            manifest["buildValidationPolicy"] = {
                "releaseMavenTests": True,
                "nextDevelopmentMavenTests": False,
                "releaseFrontendTests": bool(full_frontend_tests),
                "nextDevelopmentFrontendTests": False,
                "frontendProductionBuilds": True,
            }
            if not remote_development_ci:
                manifest["developmentVerificationMode"] = "local-version-bump"
            accepted_red_develop = _parse_accepted_red_develop(accept_red_develop)
            accepted_main_only = {value.strip() for value in (accept_main_only or []) if value.strip()}
            record_acceptances(manifest, accepted_red_develop, accepted_main_only)
            _render_plan(manifest)
            _release_gate_or_exit(manifest, accepted_red_develop, accepted_main_only)
            path = state.start(manifest)
            console.print("Compact progress is shown below; full task output is retained in attempt logs.")
            console.print("A second terminal may run: cedarcli release status --watch")
            with release_heartbeat(state):
                active = _drive_release(state, verbose=verbose)
    except ReleaseError as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        if state.current_path.exists():
            console.print("Release state and the failed attempt were retained; use cedarcli release resume.")
        raise typer.Exit(1) from error
    console.print(f"Phase:               {active['phase']}")
    console.print(f"Internal state:      {path}")
    _render_next_steps(active['phase'])
    from org.metadatacenter.release_timings import render_timings, prior_timing_manifest
    render_timings(active, console, prior_timing_manifest(state, active))


def _render_next_steps(phase):
    """What an accepted release leaves for the operator, said at the moment it becomes true.

    A release advances develop in every repository it integrated and leaves the local checkouts
    behind it, so the next train's preflight reads CI at heads nothing has tested and a smoke
    record that no longer covers them. The runbook says this; saying it here means it is read.
    """
    if phase != "accepted":
        return
    console.print(
        "Next:                every released repository advanced on develop, and the local "
        "checkouts are behind it. cedarcli release follow-through pulls them, returns the "
        "consumers to the development packages, refreshes the baselines, rebuilds and smokes. "
        "At the least, before the next train:")
    for command in ("cedarcli git pull", "cedarcli check ci", "cedarcli test e2e"):
        console.print(f"                       {command}", soft_wrap=True)


@app.command("resume")
def resume(
    dry_run: bool = typer.Option(False, "--dry-run", help="Explain reuse, rechecks and remaining operations without executing them"),
    accept_red_development: list[str] = typer.Option(
        None, "--accept-red-development", help=ACCEPT_RED_DEVELOPMENT_HELP),
    verbose: bool = typer.Option(
        False, "--verbose", help="Stream full task output instead of compact progress"),
):
    """Resume the active train-backed release from its recorded phase."""
    state = ReleaseState()
    accepted_red_development = _parse_accepted_red_develop(
        accept_red_development, "--accept-red-development")
    try:
        if dry_run:
            from org.metadatacenter.release_resume_preview import render_resume_preview
            active, path = state.read_current_manifest()
            render_resume_preview(active, console)
            console.print(f"State: {path}")
            return
        with state.exclusive():
            _activate_toolchain()
            active, path = state.read_current_manifest()
            if accepted_red_development:
                # Kept in the ledger beside the release's other acceptances, so that a later
                # resume applies it again and the record says which red run was accepted.
                acceptances = dict(active.get("acceptances") or {})
                acceptances["redDevelopment"] = dict(sorted(
                    {**(acceptances.get("redDevelopment") or {}), **accepted_red_development}.items()))
                active = {**active, "acceptances": acceptances}
            _release_resume_gate_or_exit(active)
            if accepted_red_development:
                active, path = state.update_current_manifest({"acceptances": acceptances})
            console.print("Compact progress is shown below; full task output is retained in attempt logs.")
            console.print("A second terminal may run: cedarcli release status --watch")
            with release_heartbeat(state):
                manifest = _drive_release(state, verbose=verbose)
    except ReleaseError as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        raise typer.Exit(1) from error
    _render_plan(manifest)
    console.print(f"Phase:               {manifest['phase']}")
    console.print(f"Internal state:      {path}")
    _render_next_steps(manifest['phase'])
    from org.metadatacenter.release_timings import render_timings, prior_timing_manifest
    render_timings(manifest, console, prior_timing_manifest(state, manifest))


@app.command("follow-through")
def follow_through(
    start: str = typer.Option(
        None, "--from", help="Start at this step, after repairing the one that stopped"),
    dry_run: bool = typer.Option(False, "--dry-run", help="List the steps and change nothing"),
    jobs: int = typer.Option(None, "--jobs", help="Frontend reactor build jobs"),
    workers: int = typer.Option(None, "--workers", help="Frontend reactor workers per job"),
    ui_review: bool = typer.Option(
        False, "--ui-review/--no-ui-review",
        help="Capture UI review screenshots after the follow-through frontend smoke (off by default)"),
):
    """Finish on this workstation what an accepted release leaves to do.

    Pull every checkout, return the consumers to the development packages, refresh and commit the
    lock baselines, dispatch the stale contracts, build Java, restart the services, and run the
    frontend reactor and its smoke, stopping at the first step that fails.
    """
    steps = follow_through_steps(jobs, workers, ui_review=ui_review)
    if dry_run:
        for number, step in enumerate(steps, 1):
            command = f" (cedarcli {' '.join(step.arguments)})" if step.arguments else ""
            console.print(f"{number}. {step.name}: {step.summary}{command}", markup=False)
        return
    cedar_home = Util.cedar_home or invocation_environment().get("CEDAR_HOME")
    if not cedar_home:
        console.print("[red]CEDAR_HOME is not set[/red]")
        raise typer.Exit(1)
    try:
        state = ReleaseState()
        current = state.read_current()
        manifest, _ = state.read_current_manifest()
        if current.get("conclusion") != "accepted" or not manifest.get("acceptance"):
            raise ReleaseError("the current release is not accepted; cedarcli release status "
                               "says where it stands")
        code = run_follow_through(
            Path(cedar_home), manifest["releaseVersion"], steps, start=start,
            say=lambda message: console.print(message, markup=False))
    except ReleaseError as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        raise typer.Exit(1) from error
    if code:
        raise typer.Exit(code)


@app.command("abandon")
def abandon(
    release_version: str = typer.Option(
        ..., "--version", help="Exact active release version to abandon"),
    reason: str = typer.Option(
        ..., "--reason", help="Why this local-only attempt cannot be resumed"),
):
    """Retain and close an attempt that has not begun external publication."""
    state = ReleaseState()
    try:
        with state.exclusive():
            manifest, path = abandon_active_release(release_version, reason, state)
    except ReleaseError as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        raise typer.Exit(1) from error
    console.print(f"Abandoned release:   {manifest['releaseVersion']}")
    console.print(f"Previous phase:      {manifest['abandonment']['previousPhase']}")
    console.print(f"Reason:              {manifest['abandonment']['reason']}")
    console.print(f"Retained state:      {path}")


@app.command("status")
def status(
    watch: bool = typer.Option(False, "--watch", help="Watch compact progress until release stops"),
):
    """Show the active train-backed release and its immutable CEE proof."""
    try:
        state = ReleaseState()
        manifest, path = state.read_current_manifest()
    except ReleaseError as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        raise typer.Exit(1) from error
    _render_plan(manifest)
    if watch:
        try:
            manifest, path, code = _watch_release(state)
        except KeyboardInterrupt:
            console.print("[yellow]Stopped watching; the release state is unchanged.[/yellow]")
            raise typer.Exit(130)
        if manifest.get("acceptance"):
            for check in manifest["acceptance"]["checks"]:
                console.print(f"Accepted:            {check['detail']}")
        _render_release_status(manifest, path)
        if code:
            raise typer.Exit(code)
        return
    if manifest.get("acceptance"):
        for check in manifest["acceptance"]["checks"]:
            console.print(f"Accepted:            {check['detail']}")
    _render_release_status(manifest, path)


@app.command("timings")
def timings(compare: str = typer.Option(None, "--compare", help="Compare with a recorded release version")):
    """Summarize measured stage execution, CI polling waits and retry backoff."""
    from org.metadatacenter.release_timings import render_timings, prior_timing_manifest, recorded_timings
    state = ReleaseState()
    try:
        manifest, _ = state.read_current_manifest()
        baseline = prior_timing_manifest(state, manifest)
        if compare:
            _validate_stable_version(compare, 'comparison release version')
            baseline = recorded_timings(state, compare)
        render_timings(manifest, console, baseline)
    except (ReleaseError, OSError, ValueError) as error:
        console.print(str(error), markup=False)
        raise typer.Exit(1) from error


from org.metadatacenter import npm_release  # noqa: E402  (registered after the platform commands)

app.add_typer(
    npm_release.app, name="npm",
    help="Publish the model library, CEE, CED and CEVCD to public npmjs through a resumable route")
