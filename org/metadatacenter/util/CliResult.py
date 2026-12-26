import typer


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
