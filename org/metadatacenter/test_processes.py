import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console

from org.metadatacenter.smoke_gate import run_smoke
from org.metadatacenter.util.BuildSafety import embedded_mongo_processes


app = typer.Typer(no_args_is_help=True)
console = Console()


@app.command("review-history")
def review_history(
        sync: bool = typer.Option(False, help="Synchronize review decisions and answers with Nexus."),
        enable: bool = typer.Option(False, help="Enable metadata sharing on this machine; screenshots stay local."),
        resolve: Optional[str] = typer.Option(None, help="Confirm the local value for this reported conflict key after reviewing its revisions.")):
    """Show or synchronize shared review metadata, without transferring screenshots."""
    import json
    from org.metadatacenter import review_history_sync as sharing
    from org.metadatacenter.util.Util import Util
    home = Path(Util.cedar_home)
    if enable:
        sharing.enable(home)
    if resolve:
        try:
            sharing.resolve(home, resolve)
        except ValueError as error:
            console.print(str(error), markup=False)
            raise typer.Exit(2) from error
    status = sharing.synchronize(home) if sync else sharing.transport.read(sharing.root(home) / 'sharing/status.json', {})
    console.print(json.dumps({'enabled':sharing.enabled(home), **status}, indent=2), markup=False)
    if status.get('error') or status.get('conflicts'):
        raise typer.Exit(1)


@app.command("history")
def test_history(
        sync: bool = typer.Option(False, help="Upload pending results and download other machines' history now."),
        machine_label: Optional[str] = typer.Option(None, help="Set this machine's friendly label; identity stays unchanged.")):
    """Show shared test-history status, label this machine, or synchronize with Nexus."""
    import json
    from org.metadatacenter import test_history_sync as sharing
    from org.metadatacenter.util.Util import Util
    home = Path(Util.cedar_home)
    try:
        host = sharing.machine(home, machine_label)
    except ValueError as error:
        console.print(str(error), markup=False)
        raise typer.Exit(2) from error
    status = sharing.synchronize(home, wait=True) if sync else sharing.read(home/sharing.RELATIVE_ROOT/'sync.json', {})
    console.print(json.dumps({'machine':host, 'repository':sharing.NEXUS+'/repository/'+sharing.REPOSITORY,
                             'cache':str(home/sharing.RELATIVE_ROOT), **status}, indent=2), markup=False)
    if status.get('error') and sync:
        raise typer.Exit(1)


@app.command("ui-review-coordinate")
def ui_review_coordinate(
        capture: Path = typer.Option(..., help="Existing application capture directory: Designer, Field Designer, Workspace, Metadata Editor or OpenView."),
        output: Path = typer.Option(..., help="Separate review directory; never overwrites the capture."),
        plan: bool = typer.Option(False, help="Verify evidence and list every assigned state without calling AI."),
        resume: bool = typer.Option(False, help="Resume the same immutable packet and coordinator configuration."),
        batch_size: int = typer.Option(8, min=1, max=12, help="States supplied to each independent reviewer."),
        workers: int = typer.Option(2, min=1, max=4, help="Concurrent review jobs."),
        reviewer: str = typer.Option("codex", help="Reviewer CLI: codex, or claude for Claude Code."),
        model: Optional[str] = typer.Option(None, help="Reviewer model; omitted uses the reviewer's default."),
        state: Optional[list[str]] = typer.Option(None, help="Review only this captured state and its linked sequence; repeat for more. Produces an explicitly targeted review."),
        timeout: int = typer.Option(900, min=30, help="Maximum seconds per AI turn.")):
    """Review every captured state of an application with AI and report actionable findings and decisions."""
    from org.metadatacenter.ui_review_coordinator import coordinate
    from org.metadatacenter.util.InvocationContext import invocation_environment
    from org.metadatacenter.util.Util import Util
    caller = Path(invocation_environment().get('CEDAR_CLI_CALLER_DIR', Path.cwd()))
    try:
        code = coordinate(caller / capture, caller / output, Util.cedar_home, batch_size=batch_size,
                          workers=workers, model=model, timeout=timeout, resume=resume,
                          plan_only=plan, reviewer=reviewer, selected_states=state, printer=lambda message: console.print(
                              message, markup=False, soft_wrap=True, highlight=False))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        console.print(str(error), markup=False)
        raise typer.Exit(2) from error
    raise typer.Exit(code)


@app.command("ui-review-board")
def ui_review_board(
        port: int = typer.Option(47831, min=0, max=65535, help="Local port; 0 lets the system choose one."),
        reports: Optional[Path] = typer.Option(None, help="Report root; defaults to $CEDAR_HOME/.cedar/reports."),
        plan: bool = typer.Option(False, help="List the retained reviews and decisions without serving.")):
    """Serve a local board for triaging retained UI reviews and recording your answers."""
    from org.metadatacenter.ui_review_board import plan as board_plan, serve
    from org.metadatacenter.util.InvocationContext import invocation_environment
    from org.metadatacenter.util.Util import Util
    if reports is None:
        root = Path(Util.cedar_home) / '.cedar/reports'
    else:
        root = Path(invocation_environment().get('CEDAR_CLI_CALLER_DIR', Path.cwd())) / reports
    say = lambda message: console.print(message, markup=False, soft_wrap=True, highlight=False)
    try:
        raise typer.Exit(board_plan(root, printer=say) if plan else serve(root, port=port, printer=say))
    except OSError as error:
        console.print(str(error), markup=False)
        raise typer.Exit(2) from error


@app.command("ui-review")
def ui_review(
        app: str = typer.Option("designer", "--app", help="An application from the review catalog (see --plan), or all to capture each in turn."),
        plan: bool = typer.Option(False, help="Show the application scenario matrix and independent review contract."),
        output: Optional[Path] = typer.Option(None, help="New evidence directory, or existing run for --review."),
        review: Optional[Path] = typer.Option(None, help="Review JSON, or parent directory containing APP/review.json with --app all."),
        seal_review: bool = typer.Option(False, help="Freeze review.json before giving calibration cases to the reviewer."),
        diagnostic: bool = typer.Option(False, help="Inspect a stale runtime for diagnosis; acceptance stays incomplete."),
        profile: str = typer.Option("chromium", "--profile", help="Browser profile for a capture, from the review catalog (see --plan); the default drives Chromium with a mouse.")):
    """Capture assembled applications and validate independent, evidence-backed UI reviews."""
    from org.metadatacenter.ui_review import run_review
    try:
        raise typer.Exit(run_review(plan=plan, output=output, review=review, seal_review=seal_review, diagnostic=diagnostic, app=app, profile=profile))
    except (ValueError, OSError, KeyError) as error:
        console.print(str(error), markup=False)
        raise typer.Exit(2) from error


@app.command("ui-review-coverage")
def ui_review_coverage(
        capture: list[Path] = typer.Option(..., "--capture", help="A capture directory; repeat it for each application and profile."),
        output: Optional[Path] = typer.Option(None, help="Where to write the report as JSON.")):
    """Report which declared components the captures render and show, and how much served script they run."""
    from org.metadatacenter.ui_review import run_coverage
    try:
        raise typer.Exit(run_coverage(captures=capture, output=output))
    except (ValueError, OSError) as error:
        console.print(str(error), markup=False)
        raise typer.Exit(2) from error


@app.command("ui-review-inventory")
def ui_review_inventory(
        capture: list[Path] = typer.Option([], "--capture", help="Optional capture evidence; repeat for each application/profile."),
        output: Optional[Path] = typer.Option(None, help="Where to write the known-state inventory as JSON.")):
    """List known visual conditions, missing captures, and areas still needing state discovery."""
    from org.metadatacenter.ui_review import run_inventory
    try:
        raise typer.Exit(run_inventory(captures=capture, output=output))
    except (ValueError, OSError) as error:
        console.print(str(error), markup=False)
        raise typer.Exit(2) from error


@app.command("frontend-performance")
def frontend_performance(
        samples: int = typer.Option(5, min=1, max=30, help="Repetitions per page/profile, each with cold and warm cache."),
        profiles: str = typer.Option("normal,constrained", help="Comma-separated normal and/or constrained profiles."),
        scenarios: Optional[str] = typer.Option(None, help="Comma-separated scenario names; --plan lists them."),
        output: Optional[Path] = typer.Option(None, help="Report directory; defaults under .cedar/reports/frontend-performance."),
        deployment_manifest: Optional[Path] = typer.Option(None, help="Verified published assets from an isolated Docker deployment."),
        plan: bool = typer.Option(False, help="List the measurement plan without building or contacting the stack."),
        check: bool = typer.Option(False, help="Test the harness against local fixtures without contacting the stack.")):
    """Report modern frontend performance using isolated production builds and the local test stack."""
    from org.metadatacenter.frontend_performance import run_performance
    from org.metadatacenter.util.BuildSafety import BuildSafetyError
    try:
        raise typer.Exit(run_performance(samples=samples, profiles=profiles, scenarios=scenarios,
                                         output=output, plan=plan, check=check, deployment_manifest=deployment_manifest))
    except (ValueError, BuildSafetyError) as error:
        console.print(str(error), markup=False)
        raise typer.Exit(2) from error


@app.command("frontend-performance-paired")
def frontend_performance_paired(
        component: str = typer.Option(..., help="Rendering case: cee, ced or designer (host plus equivalent CED+CEF)."),
        baseline: Path = typer.Option(..., help="Baseline production JS bundle, or staged app directory for designer."),
        candidate: Path = typer.Option(..., help="Candidate production JS bundle, or staged app directory for designer."),
        output: Path = typer.Option(..., help="New report directory; existing directories are refused."),
        samples: int = typer.Option(5, min=1, max=30, help="Sequential pairs per fixture, cold and warm.")):
    """Compare production frontend rendering without a backend. Timings advisory; loading errors fail."""
    from org.metadatacenter.frontend_performance import run_paired
    from org.metadatacenter.util.BuildSafety import BuildSafetyError
    try:
        raise typer.Exit(run_paired(component=component, baseline=baseline, candidate=candidate,
                                    output=output, samples=samples))
    except (ValueError, BuildSafetyError) as error:
        console.print(str(error), markup=False)
        raise typer.Exit(2) from error


@app.command("frontend-performance-schedule")
def frontend_performance_schedule(
        install: bool = typer.Option(False, help="Install the idle-only macOS 03:30 Europe/Madrid sweep."),
        remove: bool = typer.Option(False, help="Unload and remove this schedule."),
        status: bool = typer.Option(False, help="Show the installed launch agent."),
        check: bool = typer.Option(False, help="Read current idle/window eligibility without running or writing anything.")):
    """Run the scheduled full-stack report only in its nightly idle window, or manage its schedule."""
    from org.metadatacenter.frontend_performance_schedule import configure_schedule, run_scheduled
    from org.metadatacenter.util.BuildSafety import BuildSafetyError
    if sum((install, remove, status, check)) > 1:
        console.print("Choose only one schedule action")
        raise typer.Exit(2)
    try:
        action = "install" if install else "remove" if remove else "status" if status else None
        raise typer.Exit(configure_schedule(action) if action else run_scheduled(check=check))
    except (ValueError, OSError, BuildSafetyError) as error:
        console.print(str(error), markup=False)
        raise typer.Exit(2) from error


@app.command("cee-demos")
def cee_demos(cee_package: Optional[Path] = typer.Option(
        None, help="Test a staged CEE package directory or tarball; default tests the demos' checked-out pins.")):
    """Always lint, test and build the Angular, React and Ember CEE demos in isolated copies."""
    from org.metadatacenter.cee_demos import run_demos
    from org.metadatacenter.util.BuildSafety import BuildSafetyError
    try:
        raise typer.Exit(run_demos(cee_package))
    except BuildSafetyError as error:
        console.print(str(error), markup=False)
        raise typer.Exit(1) from error


@app.command("frontends")
def frontends(jobs: Optional[int] = typer.Option(None, min=1, max=16),
              workers: Optional[int] = typer.Option(None, min=1, max=16),
              reuse: bool = typer.Option(True, "--reuse/--no-reuse"),
              dry_run: bool = typer.Option(False),
              dump_plan: bool = typer.Option(False)):
    """Build and verify frontend sources and consumers, without deployment or whole-stack smoke."""
    from org.metadatacenter.build import concurrency, run_frontends
    concurrency(jobs=jobs, workers=workers)
    run_frontends(dry_run=dry_run, dump_plan=dump_plan, reuse=reuse, deploy=False)


@app.command("e2e")
def e2e(rest_workers: int = typer.Option(None, min=1, max=4,
        help="Concurrent REST suites and search reads; 1 runs each serially (defaults: REST 2, search 4)."),
        split_lanes: int = typer.Option(None, min=1, max=6,
        help="General lanes of split-tier journeys beside its core lane; "
             "1 runs the tier sequentially (default: 5)."),
        split_timeout_cap: int = typer.Option(None, min=60, max=7200,
        help="Seconds no split-tier unit may run past, whatever its measured duration; "
             "also the deadline of a unit no report has measured (default: 1200)."),
        train: Optional[str] = typer.Option(None,
        help="Speak for this completed Docker train rather than the working trees; needs --train-state."),
        train_state: Optional[Path] = typer.Option(None,
        help="Checkout of the build-trains state branch holding the train's verified completion.")):
    """Run every whole-stack smoke tier and record the evidence the train and release gates require."""
    if (train is None) != (train_state is None):
        console.print("--train and --train-state go together")
        raise typer.Exit(2)
    raise typer.Exit(run_smoke(rest_workers=rest_workers, split_lanes=split_lanes,
                               split_timeout_cap=split_timeout_cap, train=train,
                               train_state=train_state.resolve() if train_state else None))


@app.command("search")
def search(plan: bool = typer.Option(False, help="Print the offline corpus and expanded matrix inventory (the default)."),
           check: bool = typer.Option(False, help="Run offline harness tests with networking disabled."),
           validate: bool = typer.Option(False, help="Validate artifacts offline using the prebuilt local Java 17 validator/reader."),
           live: bool = typer.Option(False, help="Explicitly create temporary corpus artifacts and exercise the running stack."),
           isolated: bool = typer.Option(False, help="Use unwrapped queries; requires an otherwise isolated test deployment."),
           maintenance: bool = typer.Option(False, help="Explicitly test local native worker recovery and search-index rebuilding; stops and restores the worker."),
           tier: str = typer.Option("rest", help="rest, journey or all"),
           workers: int = typer.Option(4, min=1, max=4, help="Concurrent independent search reads; permission transitions stay ordered."),
           report: Optional[Path] = typer.Option(None, help="Live evidence/cleanup ledger; defaults under .cedar/reports/search.")):
    """Prepare or run the search corpus; service recovery requires explicit --maintenance."""
    from org.metadatacenter.search_harness import run_search
    try:
        raise typer.Exit(run_search(plan=plan, check=check, validate=validate, live=live,
                                    isolated=isolated, maintenance=maintenance, tier=tier, report=report, workers=workers))
    except ValueError as error:
        console.print(str(error), markup=False)
        raise typer.Exit(2) from error


@app.command("mutate")
def mutate(
        repo: str = typer.Argument(..., help="Repository name under $CEDAR_HOME (or absolute path) to mutate in a scratch archive."),
        since: Optional[str] = typer.Option(None, "--since", help="Mutate production classes/files changed between this git ref and --rev."),
        target: Optional[list[str]] = typer.Option(None, "--target", help="Explicit Java class/glob or TypeScript source path/glob; repeatable."),
        module: Optional[list[str]] = typer.Option(None, "--module", help="Maven submodule(s) to target in a multi-module Java repository; repeatable."),
        spec: Optional[list[str]] = typer.Option(None, "--spec", help="Spec file or glob each mutant runs in an Angular repository; repeatable. Defaults to the specs that import a target."),
        rev: str = typer.Option("HEAD", "--rev", help="Git commit/ref to archive into the scratch copy."),
        mutators: str = typer.Option("DEFAULTS", "--mutators", help="PIT mutator group for Java: DEFAULTS, STRONGER, or ALL."),
        threads: Optional[int] = typer.Option(None, "--threads", min=1, max=32, help="Worker threads (PIT) or runner concurrency (Stryker)."),
        output: Optional[Path] = typer.Option(None, "--output", help="Report output directory; defaults under $CEDAR_HOME/.cedar/reports/mutation/."),
        plan_only: bool = typer.Option(False, "--plan", help="Print the resolved mutation plan as JSON without executing."),
        keep_scratch: bool = typer.Option(False, "--keep-scratch", help="Keep the temporary scratch archive directory after completion.")):
    """Run targeted or diff-scoped PIT (Java) or Stryker (TypeScript) mutation testing in a scratch copy."""
    import json
    from org.metadatacenter.mutation_testing import build_plan, run_mutation
    from org.metadatacenter.util.InvocationContext import invocation_environment
    from org.metadatacenter.util.Util import Util

    home = Path(Util.cedar_home)
    caller = Path(invocation_environment().get("CEDAR_CLI_CALLER_DIR", Path.cwd()))
    resolved_output = None if output is None else (output if output.is_absolute() else caller / output)
    say = lambda message: console.print(message, markup=False, soft_wrap=True, highlight=False)
    try:
        mutation_plan = build_plan(
            home,
            repo,
            revision=rev,
            since=since,
            targets=target,
            modules=module,
            specs=spec,
            mutators=mutators,
            threads=threads,
            output_dir=resolved_output,
        )
    except ValueError as error:
        say(str(error))
        raise typer.Exit(2) from error

    if plan_only:
        say(json.dumps(mutation_plan.to_dict(), indent=2))
        return

    code = run_mutation(mutation_plan, cedar_home=home, keep_scratch=keep_scratch, printer=say)
    raise typer.Exit(code)


@app.command("status")
def status():
    """List embedded MongoDB processes, saying which are orphaned and which a running test owns."""
    processes = embedded_mongo_processes()
    if not processes:
        console.print("No embedded Mongo test processes are running.")
        return
    for process in processes:
        console.print(process.describe(), markup=False)


@app.command("cleanup")
def cleanup(
        all_processes: bool = typer.Option(
            False, "--all",
            help="Also stop mongods that running tests own, in this session or another.")):
    """Terminate orphaned mongods whose executable is inside .embedmongo.

    An orphan's test JVM has died, so nothing else will stop it. A mongod with a live parent
    belongs to a test that is still running, and stopping it fails that test, so it is stopped
    only under --all.
    """
    inventory = embedded_mongo_processes()
    processes = [process for process in inventory if all_processes or process.orphaned]
    skipped = [process for process in inventory if process not in processes]
    for process in skipped:
        console.print(f"Leaving {process.describe()}, which a running test owns; --all stops it",
                      markup=False)
    if not processes:
        console.print("No orphaned embedded Mongo test processes are running."
                      if skipped else "No embedded Mongo test processes are running.")
        return
    for process in processes:
        console.print(f"Stopping {process.describe()}", markup=False)
        try:
            os.kill(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    stopping = {process.pid for process in processes}
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        remaining = [process for process in embedded_mongo_processes() if process.pid in stopping]
        if not remaining:
            console.print(f"Stopped {len(processes)} embedded Mongo test process(es).")
            return
        time.sleep(0.1)
    detail = ", ".join(process.describe() for process in remaining)
    console.print(f"Embedded Mongo process(es) did not stop: {detail}", markup=False)
    raise typer.Exit(1)
