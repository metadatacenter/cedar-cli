from pathlib import Path
from typing import Optional
import json
import subprocess
import sys
import time
from xml.etree import ElementTree

import typer
from rich.console import Console
from rich.panel import Panel

from org.metadatacenter import maven, reactor, reactor_evidence
from org.metadatacenter.coverage import CoverageRegression, report_coverage
from org.metadatacenter.design_tokens import check_design_tokens
from org.metadatacenter.executor.PlanExecutor import PlanExecutor
from org.metadatacenter.model.Plan import Plan
from org.metadatacenter.model.TaskType import TaskType
from org.metadatacenter.planner.BuildPlanner import BuildPlanner
from org.metadatacenter.planner.Planner import PlanError
from org.metadatacenter.util.BuildSafety import capture_estate_state, changed_repositories, tracked_path_state
from org.metadatacenter.util.BuildSafety import BuildSafetyError
from org.metadatacenter.util.NodeBuildCheck import is_frontend_build, require_plan_node
from org.metadatacenter.util.GlobalContext import GlobalContext
from org.metadatacenter.util.InvocationContext import default_build_jobs, default_build_workers, default_maven_threads
from org.metadatacenter.util.Util import Util
from org.metadatacenter.worker.NativeWorker import NativeWorker
from org.metadatacenter.smoke_gate import run_smoke
from org.metadatacenter.util.local_stack_lock import local_stack

app = typer.Typer(no_args_is_help=True)
app.add_typer(maven.app, name="maven", help="Maven cache operations...")

plan_executor = PlanExecutor()
console = Console()

@app.callback()
def concurrency(
    jobs: Optional[int] = typer.Option(
        None, min=1, max=16,
        help="Concurrent frontend repositories and Maven reactor threads; 1 is serial. "
             "Default: three repositories on 16+ cores, otherwise two; Maven uses up to 16 cores."),
    workers: Optional[int] = typer.Option(None, min=1, max=16, help="Workers per frontend: 12 on 16+ cores, otherwise half the cores up to 8. The host pool bounds total concurrency."),
):
    from org.metadatacenter.util.InvocationContext import current_context
    # Concurrent frontend builds multiply by their worker budget, so only Maven follows the host.
    current_context().settings.build_jobs = jobs or default_build_jobs()
    current_context().settings.maven_threads = jobs or default_maven_threads()
    current_context().settings.build_workers = workers or default_build_workers()


JAVA_TESTS_OPTION_HELP = "Run Java test suites. Default: run."


def configure_java_tests(tests: bool):
    GlobalContext.mark_skip_tests(not tests)


def require_integration_tags(tests: bool, dry_run: bool, dump_plan: bool):
    """Refuse a Java build that would run an untagged integration class.

    The tag changes no default run, so Maven cannot notice it missing. Reading the test sources
    takes about a second, so the check runs before any Maven work rather than after it.
    """
    if not tests or dry_run or dump_plan:
        return
    from org.metadatacenter.worker.IntegrationTagWorker import REMEDY, IntegrationTagWorker
    findings = IntegrationTagWorker.findings()
    if not findings:
        return
    console.print(f"[red]{len(findings)} Java test classes start a server or store without the "
                  "integration tag:[/red]")
    for finding in findings:
        console.print(f"  {finding}", markup=False, highlight=False)
    console.print(REMEDY)
    raise typer.Exit(1)


def require_design_token_adoption(verify: bool, dry_run: bool, dump_plan: bool):
    """Apply CI's style policy against the dependencies this source build will supply."""
    if not verify or dry_run or dump_plan:
        return
    from org.metadatacenter.frontend_inventory import inventory
    module, config = inventory()
    surfaces = module.surfaces(config)
    # Only consumers built with the local token producer may use its source vocabulary.
    # Vendored copies (including MCP) and standalone CI retain their registry checks.
    source_consumers = (sorted({row['repository'] for row in surfaces})
                        if any(row['reactorName'] == 'cedar-design-tokens' for row in surfaces) else [])
    code = check_design_tokens(strict=True, source_consumers=source_consumers)
    if code:
        console.print("[red]The design-token adoption check failed for this source build.[/red] "
                      "Fix the findings above, then build again.")
        raise typer.Exit(code)


def plan_mcp_servers(plan: Plan):
    """Add the Java MCP servers to a full Java build, and name any this host has not cloned."""
    for repo in BuildPlanner.mcp_servers(plan):
        console.print(f"{repo.get_fqn()} is not cloned here, so this build does not include it.",
                      markup=False, soft_wrap=True)


def _local_name(element):
    return element.tag.rsplit('}', 1)[-1]


def maven_modules(checkout: Path, profiles=()):
    """The modules a checkout's POM builds with these profiles active, as directories.

    The project's own <modules> count, and those of each named profile: a profile's modules are
    built only when it is active, and a commented-out module is not built at all, which is why the
    POM is parsed rather than searched.
    """
    try:
        project = ElementTree.parse(checkout / 'pom.xml').getroot()
    except (OSError, ElementTree.ParseError):
        return []
    owners = [project] + [profile for section in project if _local_name(section) == 'profiles'
                          for profile in section if _local_name(profile) == 'profile'
                          and any(_local_name(child) == 'id' and (child.text or '').strip() in profiles
                                  for child in profile)]
    return [(checkout / module.text.strip()).resolve()
            for owner in owners
            for modules in owner if _local_name(modules) == 'modules'
            for module in modules if _local_name(module) == 'module' and (module.text or '').strip()]


def aggregated_checkouts(checkout: Path, home: Path, profiles=()):
    """The other checkouts an aggregator builds through `../` modules, followed transitively.

    cedar-project, for one, compiles cedar-artifact-server and every other server from their own
    checkouts, and cedar-microservice-libraries among them aggregates further. The profiles apply
    to the aggregator itself, as a command line's -P does.
    """
    found, pending = set(), [checkout]
    while pending:
        current = pending.pop()
        for module in maven_modules(current, profiles if current == checkout else ()):
            try:
                member = home / module.relative_to(home).parts[0]
            except (ValueError, IndexError):
                continue  # A module outside CEDAR_HOME, or CEDAR_HOME itself, is no checkout.
            if member != checkout and member not in found:
                found.add(member)
                pending.append(member)
    return found


def build_input_roots(plan):
    """The repositories a build reads: those its plan builds, and the build tooling.

    Work elsewhere in the estate is not an input, for a Java build as for a frontend one, so an edit
    to an unrelated repository does not fail a build that never read it. A checkout an aggregator
    builds through a `../` module is an input, although the plan names only the aggregator. The
    roots are resolved, because the captured state is keyed by resolved paths and a symlinked
    CEDAR_HOME otherwise matches nothing, which silently disables the invariant.
    """
    home = Path(Util.cedar_home).resolve()
    roots = {home / 'cedar-cli', home / 'cedar-development'}
    profiles = {}
    companions = GlobalContext.repos.get_companions()
    def visit(task):
        repo = getattr(task, 'repo', None)
        if repo is not None:
            # A companion's parent is only the directory that holds it, so the companion is the checkout.
            while getattr(repo, 'parent_repo', None) is not None and repo not in companions:
                repo = repo.parent_repo
            checkout = home / (repo.get_fqn() if repo in companions else repo.name)
            roots.add(checkout)
            active = (getattr(task, 'parameters', None) or {}).get('maven_profiles', ())
            profiles.setdefault(checkout.resolve(), set()).update(active)
        for child in task.tasks:
            visit(child)
    visit(plan)
    roots = {root.resolve() for root in roots}
    for root in list(roots):
        roots |= aggregated_checkouts(root, home, tuple(profiles.get(root, ())))
    return roots


# This mixed-purpose repository also holds backend audits, repairs and documentation, and none
# of them is a build input. A build runs in the environment that the native or Docker profile
# under bin exports, and the profile sources the scripts beside it. A Java build reads nothing
# else here. Maven takes its settings from ~/.m2, and no POM, Java source or test reads a file in
# this repository.
JAVA_DEVELOPMENT_INPUTS = ('bin',)
# A frontend build also reads the frontend inventory and runs the controller and build scripts.
FRONTEND_DEVELOPMENT_INPUTS = JAVA_DEVELOPMENT_INPUTS + (
    'ops/build/frontend-train.json', 'ops/build/frontend_inventory.py', 'ops/build/frontend_payload.py',
    'ops/runtime/cedar-services.sh', 'ops/runtime/frontend_reactor_runtime.py', 'ops/runtime/frontend_ready.py',
    'ops/build/build-native-split-frontend.sh', 'ops/build/write-native-frontend-build-info.mjs',
)


def builds_frontends(plan):
    """Whether any task in the plan runs a frontend build, in an isolated copy or in place.

    The Node check selects its tasks the same way. A frontend repository whose build is skipped,
    or a dist repository with nothing to build, reads none of the frontend inputs.
    """
    return is_frontend_build(plan) or any(builds_frontends(task) for task in plan.tasks)


def capture_build_state(home: Path, frontends: bool, roots):
    """The tracked state of the checkouts in `roots`, which build_input_roots names."""
    development = (home / 'cedar-development').resolve()
    state = capture_estate_state(home, roots - {development})
    if development in roots and (development / '.git').exists():
        inputs = FRONTEND_DEVELOPMENT_INPUTS if frontends else JAVA_DEVELOPMENT_INPUTS
        state[development] = tracked_path_state(development, inputs)
    return state


def execute_java_build(plan: Plan, dry_run: bool, dump_plan: bool, *, coverage_gate=False):
    """Run a Java build and report its coverage.

    `coverage_gate` holds the repository and any-test figures to their recorded values. Only a plan
    that builds every Java reactor may set it, since a narrower build's execution data credits a
    module with only the tests that build ran.
    """
    started = time.time()
    selection = execute_build(plan, dry_run, dump_plan)
    if not GlobalContext.should_skip_tests() and not dry_run and not dump_plan:
        try:
            report_coverage(started, gate=coverage_gate)
        except CoverageRegression as regression:
            console.print("Coverage gate failed. Each figure below is a module's coverage by its "
                          "repository's tests or by any test, against its value in "
                          "cedar-cli/assets/coverage/recorded.json:", soft_wrap=True)
            for reason in regression.reasons:
                console.print(f"  {reason}", markup=False, soft_wrap=True)
            console.print("Restore the tests that covered it. If the fall is intended, record the new "
                          "figures with `cedarcli build record-coverage --apply` and commit them.",
                          soft_wrap=True)
            raise typer.Exit(1) from regression
    return selection


def execute_build(plan: Plan, dry_run: bool, dump_plan: bool, *, frontend_only=False):
    """Run a build while proving it did not add or alter tracked workspace changes."""
    from org.metadatacenter.util.InvocationContext import current_context
    from org.metadatacenter.frontend_snapshot import prepare
    try:
        prepare(plan)
    except reactor.ReactorError as error:
        console.print(str(error), markup=False)
        raise typer.Exit(1) from error
    if getattr(plan, 'frontend_snapshot', False):
        console.print('Frontend dependencies: current-source SNAPSHOTs, including uncommitted edits; '
                      'no registry-pin fallback.')
    plan.build_jobs = current_context().settings.build_jobs
    if dry_run or dump_plan:
        return plan_executor.execute(plan, dry_run, dump_plan)
    # Maven and Python serve every build; Node and the npm tools serve frontend builds.
    from org.metadatacenter.release_support.toolchain import WORKSTATION_TOOLS, ToolchainResolver
    from org.metadatacenter.util.InvocationContext import invocation_environment
    for note in ToolchainResolver(invocation_environment(), tools=WORKSTATION_TOOLS).resolve():
        console.print(f'Toolchain: {note}', markup=False)
    try:
        require_plan_node(plan)
    except BuildSafetyError as error:
        console.print(str(error), markup=False)
        raise typer.Exit(code=1) from error
    input_roots = build_input_roots(plan)
    frontends = builds_frontends(plan)
    before = capture_build_state(Path(Util.cedar_home), frontends, input_roots)
    failure = None
    try:
        with reactor_evidence.session(plan), reactor.session_for_plan(Util.cedar_home, plan):
            plan_executor.execute(plan, dry_run, dump_plan)
            selection = (reactor.runtime_selection(Util.cedar_home)
                         if getattr(plan, 'frontend_snapshot', False) else {})
            if frontend_only:
                selection = reactor_evidence.Selection(
                    selection, reactor_evidence.finish(Util.cedar_home, selection))
    except KeyboardInterrupt:
        # A stopped build proves nothing about its inputs, and the operator asked it to end now.
        raise
    except BaseException as error:
        failure = error
    after = capture_build_state(Path(Util.cedar_home), frontends, input_roots)
    changed = changed_repositories(before, after)
    if changed:
        names = ", ".join(path.name for path in changed)
        console.print(Panel(
            "Tracked build inputs changed during the build (by this build or concurrent work): " + names,
            title="Build workspace invariant failed",
            style="red",
        ))
        raise SystemExit(1) from failure
    if isinstance(failure, reactor.ReactorError):
        console.print(str(failure), markup=False, soft_wrap=True)
        raise typer.Exit(1) from failure
    if failure is not None:
        raise failure
    return selection


@app.command("this")
def this(wd: str = typer.Option(
             None, help="A directory in the repository to build. Default: the directory cedarcli "
                        "was called from, which a relative path is also resolved against."),
         dry_run: bool = typer.Option(False, help="Dry run"),
         dump_plan: bool = typer.Option(False, help="Dump plan"),
         tests: bool = typer.Option(
             True, "--tests/--skip-tests", help=JAVA_TESTS_OPTION_HELP)):
    configure_java_tests(tests)
    GlobalContext.mark_global_task_type(TaskType.BUILD)
    plan = Plan("Build this")
    try:
        BuildPlanner.this(plan, wd)
    except PlanError as error:
        console.print(str(error), markup=False, soft_wrap=True)
        raise typer.Exit(1) from error
    execute_java_build(plan, dry_run, dump_plan)


@app.command("parent")
def parent(dry_run: bool = typer.Option(False, help="Dry run"),
           dump_plan: bool = typer.Option(False, help="Dump plan"),
           tests: bool = typer.Option(
               True, "--tests/--skip-tests", help=JAVA_TESTS_OPTION_HELP)):
    configure_java_tests(tests)
    GlobalContext.mark_global_task_type(TaskType.BUILD)
    plan = Plan("Build parent")
    BuildPlanner.parent(plan)
    execute_java_build(plan, dry_run, dump_plan)


@app.command("libraries")
def libraries(dry_run: bool = typer.Option(False, help="Dry run"),
              dump_plan: bool = typer.Option(False, help="Dump plan"),
              tests: bool = typer.Option(
                  True, "--tests/--skip-tests", help=JAVA_TESTS_OPTION_HELP)):
    configure_java_tests(tests)
    GlobalContext.mark_global_task_type(TaskType.BUILD)
    plan = Plan("Build libraries")
    BuildPlanner.libraries(plan)
    execute_java_build(plan, dry_run, dump_plan)


@app.command("project")
def project(dry_run: bool = typer.Option(False, help="Dry run"),
            dump_plan: bool = typer.Option(False, help="Dump plan"),
            tests: bool = typer.Option(
                True, "--tests/--skip-tests", help=JAVA_TESTS_OPTION_HELP)):
    configure_java_tests(tests)
    GlobalContext.mark_global_task_type(TaskType.BUILD)
    plan = Plan("Build project")
    BuildPlanner.project(plan)
    execute_java_build(plan, dry_run, dump_plan)


@app.command("clients")
def clients(dry_run: bool = typer.Option(False, help="Dry run"),
            dump_plan: bool = typer.Option(False, help="Dump plan"),
            tests: bool = typer.Option(
                True, "--tests/--skip-tests", help=JAVA_TESTS_OPTION_HELP)):
    configure_java_tests(tests)
    GlobalContext.mark_global_task_type(TaskType.BUILD)
    plan = Plan("Build clients")
    BuildPlanner.clients(plan)
    execute_java_build(plan, dry_run, dump_plan)


@app.command("java")
def java(dry_run: bool = typer.Option(False, help="Dry run"),
         dump_plan: bool = typer.Option(False, help="Dump plan"),
         tests: bool = typer.Option(
             True, "--tests/--skip-tests", help=JAVA_TESTS_OPTION_HELP)):
    """Build every Java repository in dependency order, then the Java MCP servers cloned here."""
    configure_java_tests(tests)
    require_integration_tags(tests, dry_run, dump_plan)
    GlobalContext.mark_global_task_type(TaskType.BUILD)
    plan = Plan("Build java")
    if tests:
        BuildPlanner.require_corpus(plan)
    BuildPlanner.parent(plan)
    try:
        BuildPlanner.libraries_and_project(plan)
    except PlanError as error:
        console.print(str(error), markup=False, soft_wrap=True)
        raise typer.Exit(1) from error
    BuildPlanner.clients(plan)
    plan_mcp_servers(plan)
    execute_java_build(plan, dry_run, dump_plan, coverage_gate=True)


@app.command("java-clients")
def java_clients(repo: list[str] = typer.Option(None, "--repo", help="Client path under CEDAR_HOME. Repeat to select several."),
                 dry_run: bool = typer.Option(False, "--dry-run", help="Show the Maven commands.")):
    """Verify standalone Java clients with the local platform version without editing their POMs."""
    from org.metadatacenter.java_clients import clients, platform_version
    from org.metadatacenter.model.PlanTask import PlanTask
    from org.metadatacenter.model.Repo import Repo
    from org.metadatacenter.model.RepoType import RepoType
    from org.metadatacenter.taskfactory.BuildShellTaskFactory import BuildShellTaskFactory

    home = Path(Util.cedar_home)
    try:
        version = platform_version(home)
        selected = clients(home, repo)
        if not selected:
            raise ValueError("No Java client checkouts found.")
    except (OSError, ValueError, ElementTree.ParseError) as error:
        console.print(str(error), markup=False)
        raise typer.Exit(1) from error
    plan = Plan("Verify Java clients")
    for client in selected:
        task = PlanTask("Verify Java client", TaskType.SHELL, Repo(client.name, RepoType.JAVA, []))
        mvn = './mvnw' if (client.pom.parent / 'mvnw').is_file() else 'mvn'
        command = BuildShellTaskFactory.maven_command(goal='verify', executable=mvn)
        task.command_list = [f'{command} -Dcedar.version={version}']
        plan.add_task_as_task_no_expand(task)
    execute_build(plan, dry_run, False)


@app.command("frontends")
def frontends(dry_run: bool = typer.Option(False, help="Dry run"),
              dump_plan: bool = typer.Option(False, help="Dump plan"),
              reuse: bool = typer.Option(
                  True, "--reuse/--no-reuse",
                  help="Take a repository's earlier passing result when everything it reads is "
                       "unchanged. --no-reuse runs every repository's checks again."),
              ui_review: bool = typer.Option(
                  True, "--ui-review/--no-ui-review",
                  help="After the smoke, capture UI review evidence if a reviewed frontend source "
                       "changed since the last complete capture. A failed capture never fails the build."),
              force_smoke: bool = typer.Option(
                  False, "--force-smoke",
                  help="Re-run whole-stack smoke even when a passing smoke-gate record already covers "
                       "the exact clean current repository heads.")):
    run_frontends(dry_run=dry_run, dump_plan=dump_plan, reuse=reuse, deploy=True,
                  ui_review=ui_review, force_smoke=force_smoke)


def _smoke_already_covers_clean_heads(cedar_home: str) -> bool:
    """Return True when a passing smoke-gate record already certifies exact clean develop heads.

    A question this cannot answer never stops the build. It says why, and the smoke runs.
    """
    from org.metadatacenter import smoke_gate
    try:
        repositories = smoke_gate.train_repositories(cedar_home)
        heads, dirty, problems = smoke_gate.develop_heads(cedar_home, repositories)
        if dirty or problems or smoke_gate.absent_repositories(cedar_home, repositories):
            return False
        return not smoke_gate.findings_for(cedar_home, heads)
    except Exception as error:
        console.print(f'Cannot tell whether an earlier smoke covers these sources, so it will run: '
                      f'{type(error).__name__}: {error}', markup=False, soft_wrap=True)
        return False


def run_frontends(*, dry_run=False, dump_plan=False, reuse=True, deploy=False,
                  ui_review=True, force_smoke=False):
    """Shared source verification; deployment is exclusively the full build command's contract."""
    from org.metadatacenter.cee_demos import check_selection
    from org.metadatacenter.frontend_timings import frontend_timings
    from org.metadatacenter.util.InvocationContext import current_context
    GlobalContext.mark_global_task_type(TaskType.BUILD)
    plan = Plan("Build frontends" if deploy else "Check frontends")
    BuildPlanner.frontends(plan, reuse=reuse)
    if dry_run or dump_plan:
        return execute_build(plan, dry_run, dump_plan, frontend_only=True)
    with frontend_timings(Util.cedar_home, 'reactor' if deploy else 'checks') as timing:
        if deploy:
            # The smoke at the end refuses a stale backend, so settle it before the builds run.
            with timing.phase('backend preflight'):
                from org.metadatacenter.backend_freshness import settle_backend
                smoke_will_run = force_smoke or not _smoke_already_covers_clean_heads(Util.cedar_home)
                code = settle_backend(Util.cedar_home, smoke_will_run=smoke_will_run,
                                      say=lambda line: console.print(line, markup=False, soft_wrap=True))
                if code:
                    raise typer.Exit(code)
        with timing.phase('design-token preflight'):
            require_design_token_adoption(True, False, False)
        with timing.phase('build and verification'):
            selection = execute_build(plan, False, False, frontend_only=True)
        with timing.phase('consumer demos'):
            check_selection(selection)
        console.print(f"Reactor build evidence: {reactor.store_root(Util.cedar_home) / 'builds' / (selection.evidence + '.json')}")
        if not deploy:
            console.print("Frontend checks passed. No runtime was activated or restarted; "
                          "whole-stack acceptance requires cedarcli build frontends.")
            return selection
        # Checks run in isolated copies, but the frontends this restarts and the stack the smoke
        # drives are shared, so another reactor or smoke waits until this one is done with them.
        with local_stack(Util.cedar_home, console.print):
            with timing.phase('local deployment'):
                reactor.activate_runtime(Util.cedar_home, selection)
                console.print("Restarting local frontends with this reactor's exact component selection.")
                # Verification installs in isolated copies. A first deployment (or a moved lockfile)
                # still needs the live checkout's tools before the controller syncs local components.
                result = NativeWorker.restart(
                    NativeWorker.FRONTENDS, refresh_dependencies=True, ready_through_nginx=True)
                if result.returncode:
                    raise typer.Exit(result.returncode)
            with timing.phase('served bundle verification'):
                home = Path(Util.cedar_home)
                record = json.loads((home / '.reactor/builds' / (selection.evidence + '.json')).read_text())
                config = json.loads((home / 'cedar-development/ops/build/frontend-train.json').read_text())
                applications = {frontend['repository'] for frontend in config['frontends']}
                for repository in record['repositories']:
                    if Path(repository).parts[0] not in applications:
                        continue
                    verified = subprocess.run(
                        [sys.executable, str(home / 'cedar-development/ops/runtime/frontend_reactor_runtime.py'),
                         'verify', str(home), str(home / repository)])
                    if verified.returncode:
                        console.print(f'{repository} does not serve the component packages this build '
                                      'selected, so the smoke did not run.', markup=False, soft_wrap=True)
                        raise typer.Exit(verified.returncode)
            with timing.phase('whole-stack smoke'):
                if not force_smoke and _smoke_already_covers_clean_heads(Util.cedar_home):
                    console.print(
                        "Reusing passing whole-stack smoke record for the exact current repository heads "
                        "(pass --force-smoke to re-run).")
                else:
                    code = run_smoke(rest_workers=4 if current_context().settings.build_workers >= 12 else None)
                    if code:
                        raise typer.Exit(code)
            # Evidence for a later independent review, while the stack is still this build's alone.
            # A failed capture is reported and never fails the build.
            if ui_review:
                with timing.phase('UI review capture'):
                    from org.metadatacenter.ui_review import capture_after_build
                    capture_after_build(Util.cedar_home, printer=console.print)
        console.print("Frontend reactor completed: build, local deployment and whole-stack smoke passed.")


@app.command("split-frontends")
def split_frontends(dry_run: bool = typer.Option(False, help="Dry run"),
                    dump_plan: bool = typer.Option(False, help="Dump plan"),
                    server_payload: bool = typer.Option(
                        False, "--server-payload",
                        help="Generate environment-configured static payloads for native nginx")):
    """Build Workspace and Template Designer from their native Git checkouts."""
    GlobalContext.mark_global_task_type(TaskType.BUILD)
    plan = Plan("Build split frontends")
    BuildPlanner.split_frontends(plan, server_payload=server_payload)
    execute_build(plan, dry_run, dump_plan)


@app.command("server-frontends")
def server_frontends(dry_run: bool = typer.Option(False, help="Dry run"),
                     dump_plan: bool = typer.Option(False, help="Dump plan"),
                     server_payload: bool = typer.Option(
                         False, "--server-payload",
                         help="Generate environment-configured static payloads for native nginx")):
    """Build every frontend a native host serves from its own checkout, monolith included."""
    GlobalContext.mark_global_task_type(TaskType.BUILD)
    plan = Plan("Build server frontends")
    BuildPlanner.server_frontends(plan, server_payload=server_payload)
    execute_build(plan, dry_run, dump_plan)


@app.command("all")
def build_all(dry_run: bool = typer.Option(False, help="Dry run"),
              dump_plan: bool = typer.Option(False, help="Dump plan"),
              tests: bool = typer.Option(
                  True, "--tests/--skip-tests", help="Run Java and frontend verification suites. Default: run.")):
    configure_java_tests(tests)
    require_integration_tags(tests, dry_run, dump_plan)
    require_design_token_adoption(tests, dry_run, dump_plan)
    GlobalContext.mark_global_task_type(TaskType.BUILD)
    plan = Plan("Build all")
    if tests:
        BuildPlanner.require_corpus(plan)
    BuildPlanner.parent(plan)
    try:
        BuildPlanner.libraries_and_project(plan)
    except PlanError as error:
        console.print(str(error), markup=False, soft_wrap=True)
        raise typer.Exit(1) from error
    BuildPlanner.clients(plan)
    plan_mcp_servers(plan)
    BuildPlanner.frontends(plan, verification=tests)
    selection = execute_java_build(plan, dry_run, dump_plan, coverage_gate=True)
    if tests and not dry_run and not dump_plan:
        from org.metadatacenter.cee_demos import check_selection
        check_selection(selection)


@app.command("record-coverage")
def record_coverage(
    record: Optional[Path] = typer.Option(
        None, help="Coverage record to take the figures from; default the newest under .cedar/coverage"),
    apply: bool = typer.Option(False, "--apply", help="Write the recorded figures; default only previews"),
):
    """Record each module's repository and any-test coverage, which `cedarcli build java` then holds.

    Take the figures from the record of a full `cedarcli build java`: a narrower build credits a
    module with only the tests it ran. Review the changes and commit
    cedar-cli/assets/coverage/recorded.json.
    """
    from org.metadatacenter.coverage import (
        CoverageUnavailable, read_recorded, recorded_figures, write_recorded)
    if record is None:
        records = sorted((Path(Util.cedar_home) / '.cedar' / 'coverage').glob('*Z.json'))
        if not records:
            console.print('No coverage record under .cedar/coverage; run `cedarcli build java` first.')
            raise typer.Exit(1)
        record = records[-1]
    try:
        figures = recorded_figures(json.loads(record.read_text()), record.name)
    except (OSError, ValueError, KeyError) as error:
        console.print(f"{record} is not a coverage record: {error}", markup=False)
        raise typer.Exit(1) from error
    try:
        previous = read_recorded()
    except CoverageUnavailable:
        previous = {}
    for module in sorted(set(previous) | set(figures['modules'])):
        before, after = previous.get(module), figures['modules'].get(module)
        if before != after:
            console.print(f"{module}: {before or 'not recorded'} -> {after or 'removed'}",
                          markup=False, soft_wrap=True)
    console.print(f"{len(figures['modules'])} modules in {record.name}.", markup=False)
    if not apply:
        console.print('Preview only; add --apply to write the recorded figures.')
        return
    write_recorded(figures)
    console.print("Wrote cedar-cli/assets/coverage/recorded.json; review and commit it.", markup=False)


@app.command("diagnostics")
def diagnostics(
    days: int = typer.Option(
        14, min=0, help="Retain completed failure bundles and coverage records younger than this many days"),
    max_mib: int = typer.Option(1024, min=0, help="Total retained diagnostic bundle budget in MiB"),
    apply: bool = typer.Option(False, "--apply", help="Delete selected entries; default only previews"),
):
    """Preview or apply retention to failed-build diagnostics and to coverage records."""
    from org.metadatacenter.build_diagnostics import prune_failures
    from org.metadatacenter.coverage import prune_coverage
    from org.metadatacenter.util.InvocationContext import invocation_environment
    home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not home:
        console.print('CEDAR_HOME is not set')
        raise typer.Exit(1)
    try:
        rows = prune_failures(home, days=days, max_bytes=max_mib * 1024 * 1024, apply=apply)
        for row in rows:
            console.print(f"{row['action']}: {row['path']} ({row['bytes']} bytes; {row['reason']})",
                          markup=False, soft_wrap=True)
        console.print(f"{len(rows)} recognized completed bundles. Unrecognized, incomplete and symlinked entries are left alone.")
        records = prune_coverage(home, days=days, apply=apply)
        for row in records:
            console.print(f"{row['action']}: {row['path']} ({row['bytes']} bytes; {row['reason']})",
                          markup=False, soft_wrap=True)
        console.print(f"{len(records)} recognized coverage records. Unrecognized and symlinked entries are left alone.")
        if not apply:
            console.print('Preview only; add --apply to remove the selected bundles and records.')
    except (OSError, ValueError) as error:
        console.print(str(error), markup=False)
        raise typer.Exit(1) from error
