import typer

from org.metadatacenter.ci_env import check_ci_env
from org.metadatacenter.util.CliResult import exit_on_failure
from org.metadatacenter.worker.BuildTrainWorker import BuildTrainWorker
from org.metadatacenter.worker.ComponentWorker import ComponentWorker
from org.metadatacenter.worker.OpenApiWorker import OpenApiWorker
from org.metadatacenter.worker.RepoWorker import RepoWorker
from org.metadatacenter.worker.SnapshotWorker import DEFAULT_NEXUS, SnapshotWorker
from org.metadatacenter.worker.IntegrationTagWorker import IntegrationTagWorker
from org.metadatacenter.worker.VersionWorker import VersionWorker

app = typer.Typer(no_args_is_help=True)

version_worker = VersionWorker()


@app.command("versions")
def versions(
        by_file: bool = typer.Option(
            False, "--by-file",
            help="One row per version-carrying file instead of one per repository."),
        strict: bool = typer.Option(
            False, "--strict",
            help="Also fail when a repository is behind its remote. For a gate, which judges this "
                 "workspace rather than the estate.")):
    """Check version declarations across configured repositories."""
    exit_on_failure(version_worker.check_versions(by_file=by_file, strict=strict))


@app.command("java-clients")
def java_clients(apply: bool = typer.Option(False, "--apply", help="Update only the client cedar.version properties.")):
    """Compare the standalone adapters and Java MCP library pins with the checked-out cedar-parent."""
    from pathlib import Path
    from xml.etree import ElementTree
    from org.metadatacenter.java_clients import clients, differences, platform_version
    from org.metadatacenter.util.Util import Util
    home = Path(Util.cedar_home)
    try:
        rows = differences(home, apply=apply)
        typer.echo(f"{len(clients(home))} Java clients, platform {platform_version(home)}")
    except (OSError, ValueError, ElementTree.ParseError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from error
    for row in rows:
        typer.echo(row)
    if rows and not apply:
        typer.echo("Run cedarcli check java-clients --apply to update these POMs.")
        raise typer.Exit(1)


@app.command("ci-env")
def ci_env(
        apply: bool = typer.Option(
            False, "--apply",
            help="Rewrite the copies that have drifted, for review and one commit per repository.")):
    """Check that every Java repository's CI gives its tests the environment the code requires."""
    exit_on_failure(check_ci_env(apply=apply))


@app.command("components")
def components(
        strict: bool = typer.Option(
            False, "--strict",
            help="Also fail when a host sits behind a published component or serves a local "
                 "build. For a server payload, which serves whatever the lock resolves; the "
                 "release and train preflights ask this check without it."),
        show_all: bool = typer.Option(
            False, "--all",
            help="List every comparison, not only those with findings.")):
    """Check that every browser application serves the component sources beside it."""
    exit_on_failure(ComponentWorker.check_components(strict=strict, show_all=show_all))


@app.command("repos")
def repos():
    """Check that configured repositories exist and list unmanaged Git clones."""
    exit_on_failure(RepoWorker.check_repos())


@app.command("frontend-sizes")
def frontend_sizes(
        surface: str = typer.Option(None, "--surface", help="Check one page surface from the frontend inventory."),
        root: str = typer.Option(None, "--root", help="Source working directory of an isolated build."),
        report: str = typer.Option(None, "--report", help="Write measured sizes and asset hashes as JSON.")):
    """Check complete built page payloads, including copied components and CSS."""
    import subprocess
    import sys
    from pathlib import Path
    from org.metadatacenter.util.InvocationContext import invocation_environment
    environment = invocation_environment()
    command = [sys.executable, str(Path(environment['CEDAR_HOME']) / 'cedar-development/ops/build/frontend_payload.py')]
    for flag, value in [('--surface', surface), ('--root', root), ('--report', report)]:
        if value:
            command += [flag, value]
    exit_on_failure(subprocess.run(command, env=environment, check=False))


@app.command("snapshots")
def snapshots(
        version: str = typer.Option(
            None, "--version",
            help="Snapshot version to ask Nexus for. Defaults to cedar-parent's own on develop."),
        grace_hours: float = typer.Option(
            None, "--grace-hours",
            help="How long a snapshot may lag its source before that counts as unpublished."),
        nexus: str = typer.Option(
            DEFAULT_NEXUS, "--nexus", help="Snapshot repository base URL.")):
    """Check that each repository's published snapshot was built from its current source."""
    exit_on_failure(SnapshotWorker.check_snapshots(
        version=version, grace_hours=grace_hours, nexus=nexus))


@app.command("openapi")
def openapi(
        show_all: bool = typer.Option(
            False, "--all",
            help="List every document in the detail section, not only those with findings.")):
    """Check that every committed OpenAPI document describes what a generated client needs."""
    exit_on_failure(OpenApiWorker.check_openapi(show_all=show_all))


@app.command("test-tags")
def test_tags(
        show_all: bool = typer.Option(
            False, "--all",
            help="List every Java repository, not only those with integration classes.")):
    """Check that every Java test class that starts a server or store carries the integration tag."""
    exit_on_failure(IntegrationTagWorker.check_test_tags(show_all=show_all))


@app.command("concordance")
def concordance():
    """Check that each TypeScript concordance fixture was recorded from the current Java production code.

    Fails when the Java repository a fixture's lock names has changed its src/main since the lock's
    commit, as its develop head on the remote stands.
    """
    from pathlib import Path
    from org.metadatacenter.concordance_check import check_concordance
    from org.metadatacenter.util.Util import Util
    exit_on_failure(check_concordance(Path(Util.cedar_home)))


@app.command("main")
def main(
        show_all: bool = typer.Option(
            False, "--all",
            help="List every repository, not only those whose main is ahead of develop.")):
    """Check whether any repository's main carries commits develop does not.

    Also reports the repositories whose main lacks a GitHub ruleset that should protect it. A missing
    ruleset, or one GitHub does not let this account read, does not fail the check.
    """
    exit_on_failure(BuildTrainWorker.report_main_ahead(show_all=show_all))


@app.command("ci")
def ci(
        show_all: bool = typer.Option(
            False, "--all",
            help="List every repository, not only those whose CI is not green."),
        dispatch_stale_contracts: bool = typer.Option(
            False, "--dispatch-stale-contracts",
            help="Start a run of every cross-repository contract no run covers yet.")):
    """Check GitHub CI at the exact develop commit of every repository a train would capture.

    Also checks that each cross-repository contract has run since its consumers last changed:
    the design tokens' consumer workflows, and cedar-project's Error Prone and NullAway run over
    every Java repository.
    """
    exit_on_failure(BuildTrainWorker.report_source_ci(
        show_all=show_all, dispatch_stale_contracts=dispatch_stale_contracts))


@app.command("unattended")
def unattended(
        npm: bool = typer.Option(
            False, "--npm",
            help="The run releases npm packages, so it needs an npmjs sign-in.")):
    """Check what an unattended run, such as an overnight train and release, needs before it starts.

    Refuses a red head, a cross-repository contract (such as the estate-wide Error Prone run) that
    has not checked the current heads, uncommitted or unpushed work, a checkout off develop, a
    stale npm lock baseline or other train configuration the train would refuse, and missing
    GitHub, Nexus or (with --npm) npmjs credentials. CI still running and a missing smoke record
    are reported but tolerated, because the run waits for CI and runs its own smoke.
    """
    from rich.console import Console
    from org.metadatacenter.unattended import unattended_findings
    from org.metadatacenter.util.InvocationContext import invocation_environment
    from org.metadatacenter.util.Util import Util
    console = Console()
    cedar_home = Util.cedar_home or invocation_environment().get("CEDAR_HOME")
    if not cedar_home:
        console.print("[red]CEDAR_HOME is not set[/red]")
        raise typer.Exit(1)
    try:
        findings = unattended_findings(cedar_home, npm=npm)
    except ValueError as error:
        console.print(f"[red]{error}[/red]")
        raise typer.Exit(1) from error
    failures = [finding for finding in findings if finding.severity == "fail"]
    for finding in findings:
        style = "red" if finding.severity == "fail" else "yellow"
        label = "REFUSE" if finding.severity == "fail" else "NOTE"
        console.print(f"[{style}]{label}[/{style}] {finding.message}", markup=True, highlight=False)
    if failures:
        console.print(f"[red]{len(failures)} finding(s) would stop an unattended run; settle them first.[/red]")
        raise typer.Exit(1)
    console.print("[green]Ready for an unattended run.[/green]")


@app.command("design-tokens")
def design_tokens(
        repo: list[str] = typer.Option(None, "--repo", help="Repository path under CEDAR_HOME, such as cedar-workspace or mcp/cedar-cee-mcp; repeat to select several."),
        strict: bool = typer.Option(False, "--strict", help="Fail on new style drift, missing or stale baselines, or invalid token pins."),
        json_output: bool = typer.Option(False, "--json", help="Emit a machine-readable adoption report."),
        show_all: bool = typer.Option(False, "--all", help="Include existing findings."),
        runtime: bool = typer.Option(False, "--runtime", help="Also compare current token sources and consumers with the selected reactor build and artifact hashes; read-only, fails with --strict when stale or missing."),
        init_baseline: bool = typer.Option(False, "--init-baseline", help="Create reviewed debt baselines once; never overwrite."),
        prune_baseline: bool = typer.Option(False, "--prune-baseline", help="Remove resolved debt without increasing allowances."),
        sync_surfaces: bool = typer.Option(False, "--sync-surfaces", help="Refresh generated surface browser contracts."),
        surface_inventory: str = typer.Option(None, "--surface-inventory", help="Write the generated Markdown surface hierarchy.")):
    """Report shared-style adoption, new drift and token dependency pins across frontends."""
    from org.metadatacenter.design_tokens import check_design_tokens
    exit_on_failure(check_design_tokens(
        repos=repo, strict=strict, json_output=json_output, show_all=show_all,
        init_baseline=init_baseline, prune_baseline=prune_baseline,
        sync_surfaces=sync_surfaces, surface_inventory=surface_inventory, runtime=runtime))


@app.command("artifact-versioning")
def artifact_versioning(
        apply: bool = typer.Option(
            False, "--apply", help="Repair unambiguous Neo4j latest flags on templates, elements and fields "
                                   "and enqueue reindexing. Standalone value constraints are read-only.")):
    """Compare MongoDB and Neo4j versions, statuses and predecessors in the selected profile.

    Read-only by default. Check templates, elements, fields and standalone value constraints,
    excluding instances. Also audit history, draft uniqueness, latest flags and queues.
    Incomplete scans, findings or queued work return a nonzero exit code.
    """
    from org.metadatacenter.version_lifecycle import check_versioning
    exit_on_failure(check_versioning(apply=apply))


@app.command("stores")
def stores():
    """Check that each artifact collection carries the unique @id index the code relies on."""
    from org.metadatacenter.worker.StoreWorker import StoreWorker
    exit_on_failure(StoreWorker.check_stores())


@app.command("toolchain")
def toolchain():
    """Check every tool and server version toolchain.json declares, provisioning what the CLI can.

    The JDK, Node, Python, Maven and the npm tools are resolved the way build and native commands
    resolve them, downloading a declared version the host lacks. The infrastructure servers are
    read from the binaries the native controller starts. Fails when any entry differs.
    """
    from org.metadatacenter.worker.ToolchainWorker import ToolchainWorker
    exit_on_failure(ToolchainWorker.check())


@app.command("infrastructure")
def infrastructure():
    """Check all six servers' source pins across local train repositories, entirely offline."""
    from pathlib import Path
    from org.metadatacenter.infrastructure_pins import working_tree
    from org.metadatacenter.util.Util import Util
    errors = working_tree(Path(Util.check_cedar_home()))
    for error in errors:
        typer.echo(error, err=True)
    if errors:
        raise typer.Exit(1)
    typer.echo("Infrastructure pins match toolchain.json for MongoDB, MySQL, Redis, OpenSearch, Neo4j and Keycloak.")
