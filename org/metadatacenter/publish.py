import typer

from org.metadatacenter.component_pins import advance_component_pins
from org.metadatacenter.executor.PlanExecutor import PlanExecutor
from org.metadatacenter.model.Plan import Plan
from org.metadatacenter.model.TaskType import TaskType
from org.metadatacenter.planner.Planner import PlanError
from org.metadatacenter.planner.PublishPlanner import PublishPlanner
from org.metadatacenter.util.CliResult import exit_on_failure
from org.metadatacenter.util.GlobalContext import GlobalContext
from org.metadatacenter.worker.BuildTrainWorker import BuildTrainWorker
from org.metadatacenter.worker.LockBaselineWorker import LockBaselineWorker

app = typer.Typer(no_args_is_help=True)

plan_executor = PlanExecutor()


@app.command("train")
def train(
        resume: str = typer.Option(
            None,
            "--resume",
            help="Resume an incomplete train from its recorded source manifest.",
        ),
        dry_run: bool = typer.Option(
            False,
            "--dry-run",
            help="Validate and show the dispatch without starting a workflow.",
        ),
        release_version: str = typer.Option(None, "--release-version", help="Check release prerequisites before this train."),
        next_version: str = typer.Option(None, "--next-version", help="Intended next MAJOR.MINOR.PATCH-SNAPSHOT."),
        cee_version: str = typer.Option(None, "--cee-version", help="Intended public CEE version; equivalence is checked after the train."),
        ced_version: str = typer.Option(None, "--ced-version", help="Intended public CED version to rehearse against the development build."),
        cevcd_version: str = typer.Option(None, "--cevcd-version", help="Intended public CEVCD version to rehearse against the development build."),
        accept_main_only: list[str] = typer.Option(None, "--accept-main-only", help="Accept reviewed main-only replacement for this repository; repeat at release plan/start."),
        skip_local_smoke: bool = typer.Option(False, "--skip-local-smoke", help="Skip the local native whole-stack smoke gate and rely on remote verify-docker-train."),
        full_verify: bool = typer.Option(False, "--full-verify", help="Force full remote frontend browser/visual shards even when exact-SHA local CI passed."),
):
    """Publish an ordered, immutable Maven, npm, and Docker build train."""
    intent = {} if not any((release_version, next_version, cee_version)) else dict(
        release_version=release_version, next_version=next_version, cee_version=cee_version)
    if ced_version:
        intent['ced_version'] = ced_version
    if cevcd_version:
        intent['cevcd_version'] = cevcd_version
    if accept_main_only:
        intent['accept_main_only'] = accept_main_only
    if skip_local_smoke:
        intent['skip_local_smoke'] = True
    if full_verify:
        intent['full_verify'] = True
    raise typer.Exit(code=BuildTrainWorker.dispatch(resume=resume, dry_run=dry_run, **intent))


@app.command("probe")
def probe(
        upload: bool = typer.Option(False, "--upload", help="Also write, read and delete a 64 KiB probe in the dedicated cedar-cli-probes raw repository."),
):
    """Check publication endpoints; writes require the explicit --upload option."""
    from org.metadatacenter.train_support.preflight import _publication_targets_preflight
    from org.metadatacenter.nexus_probe import upload_probe
    try:
        _publication_targets_preflight()
        if upload:
            result = upload_probe()
            typer.echo(f"Nexus upload/read/delete passed for {result['bytes']} bytes. "
                       "This does not prove large artifact uploads or future availability.")
        else:
            typer.echo("Read-only publication checks passed; upload availability remains unproven.")
    except (ValueError, OSError) as error:
        typer.echo(str(error))
        raise typer.Exit(1) from error


@app.command("train-status")
def train_status(
        version: str = typer.Argument(
            None,
            help="Immutable train identifier. Defaults to the newest dispatched train.",
        ),
        watch: bool = typer.Option(
            False,
            "--watch",
            help="Follow compact major-stage and Docker-matrix counts until completion.",
        )):
    """Show persisted stages, workflow progress, and the safe recovery decision."""
    raise typer.Exit(code=BuildTrainWorker.status(version, watch=watch))


@app.command("baselines")
def baselines(
        refresh: bool = typer.Option(
            False,
            "--refresh",
            help="Recompute the digest and npm audit counts of every stale lock and write them "
                 "to frontend-train.json for review.",
        ),
        repository: list[str] = typer.Option(
            None,
            "--repository",
            help="Only this repository's locks; may be repeated.",
        ),
        show_all: bool = typer.Option(
            False, "--all", help="List every baseline, not only the stale ones.",
        )):
    """Show which reviewed npm lock baselines no longer match their lockfiles, or refresh them."""
    if refresh:
        raise typer.Exit(code=LockBaselineWorker.refresh(repositories=repository))
    raise typer.Exit(code=LockBaselineWorker.report(show_all=show_all, repositories=repository))


@app.command("this")
def this(wd: str = typer.Option(
             None, help="A directory in the repository to publish. Default: the directory cedarcli "
                        "was called from, which a relative path is also resolved against."),
         dry_run: bool = typer.Option(False, help="Dry run"),
         dump_plan: bool = typer.Option(False, help="Dump plan")
         ):
    GlobalContext.mark_global_task_type(TaskType.PUBLISH)
    plan = Plan("Publish this")
    try:
        PublishPlanner.this(plan, wd)
    except PlanError as error:
        typer.echo(str(error))
        raise typer.Exit(1) from error
    plan_executor.execute(plan, dry_run, dump_plan)


@app.command("parent")
def parent(dry_run: bool = typer.Option(False, help="Dry run"),
           dump_plan: bool = typer.Option(False, help="Dump plan")):
    GlobalContext.mark_global_task_type(TaskType.PUBLISH)
    plan = Plan("Publish parent")
    PublishPlanner.parent(plan)
    plan_executor.execute(plan, dry_run, dump_plan)


@app.command("libraries")
def libraries(dry_run: bool = typer.Option(False, help="Dry run"),
              dump_plan: bool = typer.Option(False, help="Dump plan")):
    GlobalContext.mark_global_task_type(TaskType.PUBLISH)
    plan = Plan("Publish libraries")
    PublishPlanner.libraries(plan)
    plan_executor.execute(plan, dry_run, dump_plan)


@app.command("project")
def project(dry_run: bool = typer.Option(False, help="Dry run"),
            dump_plan: bool = typer.Option(False, help="Dump plan")):
    GlobalContext.mark_global_task_type(TaskType.PUBLISH)
    plan = Plan("Publish project")
    PublishPlanner.project(plan)
    plan_executor.execute(plan, dry_run, dump_plan)


@app.command("clients")
def clients(dry_run: bool = typer.Option(False, help="Dry run"),
            dump_plan: bool = typer.Option(False, help="Dump plan")):
    GlobalContext.mark_global_task_type(TaskType.PUBLISH)
    plan = Plan("Publish clients")
    PublishPlanner.clients(plan)
    plan_executor.execute(plan, dry_run, dump_plan)


@app.command("java")
def java(dry_run: bool = typer.Option(False, help="Dry run"),
         dump_plan: bool = typer.Option(False, help="Dump plan")):
    GlobalContext.mark_global_task_type(TaskType.PUBLISH)
    plan = Plan("Publish java")
    PublishPlanner.parent(plan)
    PublishPlanner.libraries(plan)
    PublishPlanner.project(plan)
    PublishPlanner.clients(plan)
    plan_executor.execute(plan, dry_run, dump_plan)


@app.command("frontends")
def frontends(dry_run: bool = typer.Option(False, help="Dry run"),
              dump_plan: bool = typer.Option(False, help="Dump plan")):
    GlobalContext.mark_global_task_type(TaskType.PUBLISH)
    plan = Plan("Publish frontends")
    PublishPlanner.frontends(plan)
    plan_executor.execute(plan, dry_run, dump_plan)


@app.command("components")
def components(
        apply: bool = typer.Option(
            False, "--apply",
            help="Publish and repoint. Without it the plan is reported and nothing is written, "
                 "because an npm version once taken cannot be republished."),
        component: str = typer.Option(
            None, "--component",
            help="Act on one declared component by id rather than all of them."),
        commit: bool = typer.Option(
            False, "--commit",
            help="Commit each repository's pin moves, with a message naming each one. A later "
                 "pass amends this command's own unpushed commit."),
        push: bool = typer.Option(
            False, "--push", help="Commit, then push each repository the run committed."),
        settle: bool = typer.Option(
            False, "--settle",
            help="With --push, pass again until nothing moves: push each component a pass "
                 "wrote and wait for CI to publish what its consumers follow.")):
    """Publish registry packages and update consumers' checked-in dependencies.

    For a local snapshot build, use cedarcli build frontends. It uses current working-tree
    components without waiting for commits, CI publication or registry pin updates.
    Without --commit or --push, manifest and lockfile changes are left for review.
    """
    exit_on_failure(advance_component_pins(apply=apply, only=component, commit=commit,
                                           push=push, settle=settle))


@app.command("all")
def publish_all(dry_run: bool = typer.Option(False, help="Dry run"),
                dump_plan: bool = typer.Option(False, help="Dump plan")):
    GlobalContext.mark_global_task_type(TaskType.PUBLISH)
    plan = Plan("Publish all")
    PublishPlanner.all(plan)
    plan_executor.execute(plan, dry_run, dump_plan)
