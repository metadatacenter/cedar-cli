import typer
from typing import List

from org.metadatacenter import git_clone, git_list
from org.metadatacenter.worker.GitWorker import GitWorker
from org.metadatacenter.util.CliResult import exit_on_failure

app = typer.Typer(no_args_is_help=True)
app.add_typer(git_clone.app, name="clone")
app.add_typer(git_list.app, name="list")

git_worker = GitWorker()


@app.command("status")
def status():
    exit_on_failure(git_worker.status())


@app.command("branch")
def git_1branch():
    exit_on_failure(git_worker.branch())


@app.command("pull")
def pull():
    exit_on_failure(git_worker.pull())


@app.command("fetch")
def fetch():
    exit_on_failure(git_worker.fetch())


@app.command("remote")
def remote():
    exit_on_failure(git_worker.remote())


@app.command("checkout")
def checkout(branch: str):
    if not branch or branch.startswith('-'):
        typer.echo('Checkout requires a branch or revision that does not start with a dash', err=True)
        raise typer.Exit(code=1)
    exit_on_failure(git_worker.checkout(branch))


@app.command("clone-missing")
def clone_missing():
    """Clone configured repositories that are absent from this workspace, then check out main."""
    exit_on_failure(git_worker.clone_missing())


@app.command("next")
def git_next():
    exit_on_failure(git_worker.next())


@app.command("add-commit-push")
def git_add_commit_push(
        comment: str,
        repo: str = typer.Option(..., "--repo", "-r", help="Exact repository name"),
        paths: List[str] = typer.Option(..., "--path", "-p", help="Explicit file or directory to stage")):
    try:
        result = git_worker.git_add_commit_push(comment, repo, paths)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e
    exit_on_failure(result)
