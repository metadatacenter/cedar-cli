"""Operator interface for the two native deployment hosts."""
from enum import Enum
from typing import Optional

import typer

from org.metadatacenter.worker.DeployWorker import DeployError, DeployWorker


class Target(str, Enum):
    staging = 'staging'
    production = 'production'


def deploy(
    target: Target,
    user: Optional[str] = typer.Option(None, "--user", help="Personal SUNet ID for SSH."),
    plan: bool = typer.Option(False, '--plan', help='Show the procedure without contacting either host.'),
    check: bool = typer.Option(False, '--check', help='Check access and prerequisites without deploying.'),
    status: bool = typer.Option(False, '--status', help='Report the latest remote job, including its release.'),
    detach: bool = typer.Option(False, '--detach', help='Return once the server accepts the job.'),
):
    """Deploy released main checkouts. Production requires a matching staging run and operator approval."""
    if sum((plan, check, status, detach)) > 1:
        raise typer.BadParameter('Choose only one of --plan, --check, --status or --detach.')
    try:
        worker = DeployWorker(target.value, user)
        if plan:
            typer.echo(worker.plan())
        else:
            action = 'check' if check else 'status' if status else 'detach' if detach else 'start'
            worker.run(action)
    except (DeployError, OSError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from error
