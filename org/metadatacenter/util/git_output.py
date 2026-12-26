"""Read one answer from Git."""
import subprocess

from org.metadatacenter.util.InvocationContext import invocation_environment


def git_output(directory, arguments, environment=None):
    """What Git prints in `directory`, stripped, or None when the command fails.

    `environment` adds to the invocation's variables.
    """
    completed = subprocess.run(["git", "-C", str(directory), *arguments],
                               capture_output=True, text=True, check=False,
                               env={**invocation_environment(), **(environment or {})})
    return completed.stdout.strip() if completed.returncode == 0 else None
