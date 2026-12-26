from contextlib import contextmanager

import typer
from rich.markup import escape

from org.metadatacenter.util.ModeManager import ModeError


@contextmanager
def exit_on_mode_error(console, *also):
    """Print a mode error, or an error of a type in `also`, and exit 1 rather than raise it."""
    try:
        yield
    except (ModeError, *also) as error:
        console.print(f"[red]{escape(str(error))}[/red]")
        raise typer.Exit(code=1)


def exit_on_failure(result):
    """Propagate a worker or subprocess exit code through a Typer command.

    A worker that answers with a flag says whether it succeeded, so False exits 1.
    """
    if isinstance(result, bool):
        returncode = 0 if result else 1
    else:
        returncode = getattr(result, "returncode", result if isinstance(result, int) else 0)
    if isinstance(returncode, int) and returncode:
        raise typer.Exit(code=returncode)
    return result
