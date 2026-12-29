"""Notice an npm install that silently dropped an optional dependency.

When an optional package fails to install, npm discards the error, logs one verbose line, and
leaves the package on disk until the lifecycle scripts have run. It deletes it afterwards. The
platform binaries that esbuild and rolldown ship are optional packages, which a build downloads
whenever its npm cache lacks them. When a download breaks mid-transfer, the outcome depends on the
package. esbuild's postinstall executes the truncated binary and fails with EBADMACHO, reported
as "Unknown system error -88". rolldown has no install script, so the install succeeds and the
build fails later with "Cannot find native binding".

The console shows neither cause. npm's debug log names the dropped package but not the error that
dropped it, so a caller can still tell this case apart and install again.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_DROPPED = re.compile(r"^\d+ verbose reify failed optional dependency (.+)$")

# npm options whose value is the next word, for finding the subcommand behind them.
_VALUED_OPTIONS = {"--prefix", "-C", "--cache", "--logs-dir", "--loglevel", "--registry",
                   "--userconfig", "--workspace", "-w"}
_INSTALLS = {"ci", "clean-install", "install", "i"}


def subcommand_index(tokens: list[str]) -> int | None:
    """Where npm's subcommand stands among `tokens`, or None when they are not an npm command.

    An option before it can carry a word that is itself a subcommand's name, and a word after it
    is an argument: `npm --prefix ci test` tests, and `npm view install` installs nothing.
    """
    if tokens[:1] != ["npm"]:
        return None
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        index += 2 if tokens[index] in _VALUED_OPTIONS else 1
    return index if index < len(tokens) else None


def is_install(command: str) -> bool:
    """`npm ci` or `npm install`, with or without options such as `--prefix visual`."""
    return _installs(command.split())


def _installs(tokens: list[str]) -> bool:
    index = subcommand_index(tokens)
    return index is not None and tokens[index] in _INSTALLS


def log_directory(environment) -> Path | None:
    """Where npm writes its debug logs under `environment`, or None when it sets neither location.

    `npm_config_logs_dir` names the directory. Without it npm writes them in its cache, under
    `_logs`, where any other install sharing that cache writes them too.
    """
    environment = environment or {}
    if environment.get("npm_config_logs_dir"):
        return Path(environment["npm_config_logs_dir"])
    cache = environment.get("npm_config_cache")
    return Path(cache) / "_logs" if cache else None


def debug_logs(directory) -> set[Path]:
    """The debug logs in `directory`, a directory `log_directory` returned."""
    if directory is None or directory.is_symlink() or not directory.is_dir():
        return set()
    return {path for path in directory.glob("*-debug-*.log")
            if path.is_file() and not path.is_symlink()}


def dropped_optional_dependencies(directory, before: set[Path]) -> list[str]:
    """The packages that logs written to `directory` since `before` report as dropped, by name."""
    return _dropped_in(sorted(debug_logs(directory) - before))


def _dropped_in(logs) -> list[str]:
    dropped = set()
    for log in logs:
        try:
            lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            match = _DROPPED.match(line)
            if match:
                dropped.add(match[1].rsplit("node_modules/", 1)[-1])
    return sorted(dropped)


def dropped_message(dropped: list[str], again: bool) -> str:
    """What to tell whoever is watching an install npm dropped `dropped` from."""
    noun = "dependency" if len(dropped) == 1 else "dependencies"
    what = f"the optional {noun} {', '.join(dropped)}"
    if again:
        return f"npm dropped {what} again, so the install fails rather than leave the build without it."
    return f"npm dropped {what}, most likely after a failed download, so the install runs again."


def install(run, command: list[str], note, failure=RuntimeError) -> None:
    """Run an npm install, once more if npm dropped an optional dependency, and fail if it drops one again.

    The build executor reads the debug logs in the directory an isolated build gives npm. An install
    elsewhere shares the user's cache with whatever else npm is doing, so each attempt here writes
    its debug log to a directory of its own and the check reads that log alone.

    `run` runs one attempt and raises if it fails. A failure with nothing dropped is raised as it
    was, since installing again would not help it. `note` is told of each drop, and `failure` is
    the exception raised when the second attempt drops one too. The log of the attempt that ends in
    failure is kept, because npm's own output tells the reader to look there for the cause.
    """
    error = None
    dropped: list[str] = []
    for again in (False, True):
        logs = tempfile.mkdtemp(prefix="npm-logs-")
        keep = False
        try:
            error = None
            try:
                run([*command, f"--logs-dir={logs}"])
            except Exception as raised:  # each caller's runner raises its own type
                error = raised
            dropped = _dropped_in(sorted(Path(logs).glob("*-debug-*.log")))
            keep = bool(error or dropped) if again else error is not None and not dropped
        finally:
            if not keep:
                shutil.rmtree(logs, ignore_errors=True)
        if not dropped:
            if error is not None:
                raise error
            return
        note(dropped_message(dropped, again))
    raise failure(dropped_message(dropped, True)) from error


def main(argv: list[str]) -> int:
    """`python3 npm_install.py npm ci ...`: the install, held to the same rule, for a shell script."""
    command = argv[1:]
    if not _installs(command):
        print("usage: npm_install.py npm ci|install [options]", file=sys.stderr)
        return 2
    try:
        install(lambda attempt: subprocess.run(attempt, check=True), command,
                lambda message: print(message, file=sys.stderr, flush=True))
    except subprocess.CalledProcessError as error:
        return error.returncode or 1
    except OSError as error:
        print(f"npm could not be run: {error}", file=sys.stderr, flush=True)
        return 127
    except RuntimeError as error:
        print(error, file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
