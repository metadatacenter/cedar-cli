from __future__ import annotations
from org.metadatacenter.npm_policy import STRICT_INSTALL_ENVIRONMENT
from org.metadatacenter.util.InvocationContext import invocation_environment

import contextlib
import dataclasses
import os
import re
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import tempfile
import time


FRONTEND_RUNTIME_MARKERS = (
    "ng serve",
    "npm run start",
    "npm start",
    "gulp serve",
    "gulp watch",
    "vite",
    "webpack serve",
)


class BuildSafetyError(RuntimeError):
    pass


# A Unix domain socket path cannot exceed 103 characters. The embedded MariaDB a Java test starts
# puts its socket straight in TMPDIR as `MariaDB4j.<port>.sock`, so a scratch directory nested too
# deeply makes the database abort before it announces itself, and the test sees only the startup
# timeout that follows. Every root is therefore measured before it is used.
SOCKET_PATH_LIMIT = 103
LONGEST_BUILD_SOCKET = len('/MariaDB4j.65535.sock') + 3
SHORT_BUILD_ROOT = Path('/tmp/cedar-build')
_SCRATCH_NESTING = len('/build-') + 8 + len('/tmp')


def socket_safe_root_length():
    """The longest root whose build scratch directory can still hold a build's Unix socket."""
    return SOCKET_PATH_LIMIT - LONGEST_BUILD_SOCKET - _SCRATCH_NESTING


def _socket_safe(root):
    # The build resolves its workspace before handing the path to a child, and a symlinked root
    # such as /tmp grows when it resolves, so measure the form the kernel will see.
    return len(str(root.resolve())) <= socket_safe_root_length()


def _preferred_roots(environment):
    """Roots in preference order: beside the estate it builds, then beside the user who owns it."""
    for base in (environment.get('CEDAR_HOME'), environment.get('HOME')):
        if base:
            yield Path(base) / '.cedar' / 'build-tmp'


def build_temporary_root(environment):
    """Choose a writable root whose scratch directory a build can open a Unix socket in."""
    configured = environment.get('CEDAR_BUILD_TMPDIR')
    if configured:
        root = Path(configured)
        if not root.is_absolute():
            raise BuildSafetyError('CEDAR_BUILD_TMPDIR must be an absolute path')
        if not _socket_safe(root):
            raise BuildSafetyError(
                f'CEDAR_BUILD_TMPDIR resolves to {len(str(root.resolve()))} characters, so a build '
                'could not open a Unix socket in it. Use a path that resolves to at most '
                f'{socket_safe_root_length()} characters.')
        return root
    if not environment.get('CEDAR_HOME'):
        raise BuildSafetyError('CEDAR_HOME is required for build temporary storage')
    # A release builds inside its own deep attempt workspace, which it exports as CEDAR_HOME. That
    # path alone can outrun the socket limit, so fall back rather than fail a build for its depth.
    return next((root for root in _preferred_roots(environment) if _socket_safe(root)),
                SHORT_BUILD_ROOT)


@contextlib.contextmanager
def executable_build_workspace(environment=None, *, java=False):
    """Private, executable scratch space scoped to build children, never the host."""
    environment = dict(invocation_environment() if environment is None else environment)
    root = build_temporary_root(environment)
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = tempfile.TemporaryDirectory(prefix='build-', dir=root)
    except OSError as error:
        raise BuildSafetyError(f'Cannot create build workspace in {root}: {error}') from error
    with temporary as directory:
        workspace = Path(directory).resolve()
        probe = workspace / 'exec-probe'
        try:
            probe.write_text('#!/bin/sh\nexit 0\n')
            probe.chmod(0o700)
            subprocess.run([str(probe)], check=True, capture_output=True, env=environment)
        except (OSError, subprocess.CalledProcessError) as error:
            raise BuildSafetyError(
                f'Build temporary directory {root} does not permit execution. '
                'Set CEDAR_BUILD_TMPDIR to an executable, writable filesystem; '
                'the system /tmp mount need not change.') from error
        finally:
            probe.unlink(missing_ok=True)
        scratch = workspace / 'tmp'
        scratch.mkdir(mode=0o700)
        environment.update({key: str(scratch) for key in ('TMPDIR', 'TMP', 'TEMP')})
        if java:
            # JAVA_TOOL_OPTIONS reaches Maven and every forked test JVM. Keep all
            # other options, but reject higher-precedence overrides of our path.
            for key in ('_JAVA_OPTIONS', 'JDK_JAVA_OPTIONS', 'MAVEN_OPTS'):
                if '-Djava.io.tmpdir=' in environment.get(key, ''):
                    raise BuildSafetyError(
                        f'{key} overrides java.io.tmpdir; use CEDAR_BUILD_TMPDIR instead')
            if any(char in str(scratch) for char in ('"', '\n', '\r')):
                raise BuildSafetyError('Build temporary path cannot contain quotes or newlines')
            option = f'"-Djava.io.tmpdir={scratch}"'
            environment['JAVA_TOOL_OPTIONS'] = (
                environment.get('JAVA_TOOL_OPTIONS', '') + ' ' + option).strip()
        yield workspace, environment


@dataclasses.dataclass(frozen=True)
class EmbeddedMongoProcess:
    """One Flapdoodle mongod, with what tells a leaked store from one a live test still owns.

    A test JVM that ends normally stops its mongod. One that dies leaves it running, and the
    operating system hands it to PID 1, so an orphan is a leak. A mongod with any other parent
    belongs to a test that is still running, possibly in another session.
    """
    pid: int
    executable: Path
    listeners: tuple[str, ...] = ()
    parent_pid: int | None = None
    dbpath: Path | None = None
    # Whether the parent is a service manager that took the process in, as a Linux user session's
    # `systemd --user` does in place of PID 1.
    adopted: bool = False

    @property
    def orphaned(self) -> bool:
        return self.parent_pid == 1 or self.adopted

    def stores_under(self, directory: Path) -> bool:
        """Whether the store lies in `directory`, the temporary directory one build gave its tests."""
        if self.dbpath is None:
            return False
        roots = {directory, directory.resolve()}
        paths = {self.dbpath, self.dbpath.resolve()}
        return any(path.is_relative_to(root) for path in paths for root in roots)

    def describe(self) -> str:
        endpoints = f"; listening on {', '.join(self.listeners)}" if self.listeners else ""
        if self.orphaned:
            owner = "; orphaned"
        elif self.parent_pid is not None:
            owner = f"; parent PID {self.parent_pid}"
        else:
            owner = ""
        return f"PID {self.pid} ({self.executable}{endpoints}{owner})"


def _is_embedded_mongod(path: Path) -> bool:
    return path.name == "mongod" and ".embedmongo" in path.parts


def _parse_lsof_embedded_mongods(output: str) -> dict[int, Path]:
    processes = {}
    pid = None
    for line in output.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            executable = Path(line[1:])
            if _is_embedded_mongod(executable):
                processes[pid] = executable
    return processes


def _listening_endpoints(pid: int, command_runner=subprocess.run) -> tuple[str, ...]:
    try:
        result = command_runner(
            ["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"],
            check=False, text=True, capture_output=True,
            env=invocation_environment(),
        )
    except OSError:
        return ()
    return tuple(sorted({
        line[1:] for line in (result.stdout or "").splitlines()
        if line.startswith("n")
    }))


def _dbpath(arguments: list[str]) -> Path | None:
    for index, argument in enumerate(arguments):
        if argument == "--dbpath" and index + 1 < len(arguments):
            return Path(arguments[index + 1])
        if argument.startswith("--dbpath="):
            return Path(argument.removeprefix("--dbpath="))
    return None


def _proc_ownership(directory: Path) -> tuple[int | None, Path | None]:
    try:
        # The command name, the second field, is parenthesised and may hold spaces.
        fields = (directory / "stat").read_text().rsplit(")", 1)[1].split()
        parent = int(fields[1])
    except (OSError, IndexError, ValueError):
        parent = None
    try:
        arguments = (directory / "cmdline").read_bytes().decode(errors="replace").split("\0")
    except OSError:
        arguments = []
    return parent, _dbpath(arguments)


def _proc_executable(directory: Path) -> Path | None:
    """What a /proc entry runs, also when that file has since been deleted.

    A build removes its scratch directory with the downloaded mongod in it, and the kernel then
    names the running one `<path> (deleted)`.
    """
    try:
        return Path(os.readlink(directory / "exe").removesuffix(" (deleted)"))
    except OSError:
        return None


def _adopts_orphans(directory: Path) -> bool:
    try:
        return (directory / "comm").read_text().strip() == "systemd"
    except OSError:
        return False


def _ps_ownership(pid: int, command_runner=subprocess.run) -> tuple[int | None, Path | None] | None:
    """The process's parent and store, or None for a process that has ended since it was listed."""
    try:
        result = command_runner(
            ["ps", "-ww", "-o", "ppid=", "-o", "command=", "-p", str(pid)],
            check=False, text=True, capture_output=True,
            env=invocation_environment(),
        )
    except OSError:
        return None, None
    parts = (result.stdout or "").strip().split(None, 1)
    if not parts:
        return None
    if not parts[0].isdigit():
        return None, None
    command = parts[1] if len(parts) > 1 else ""
    # ps joins the arguments with spaces, so a path is everything up to the next option.
    match = re.search(r"--dbpath[= ](.+?)(?= --|$)", command)
    return int(parts[0]), (Path(match.group(1)) if match else None)


def embedded_mongo_processes(
    *, command_runner=subprocess.run, proc_root: Path = Path("/proc"),
) -> list[EmbeddedMongoProcess]:
    """Return only Flapdoodle mongods, never the workstation's native MongoDB."""
    found = {}
    if proc_root.is_dir():
        for candidate in proc_root.iterdir():
            if not candidate.name.isdigit():
                continue
            executable = _proc_executable(candidate)
            if executable is not None and _is_embedded_mongod(executable):
                found[int(candidate.name)] = executable
    else:
        try:
            result = command_runner(
                ["lsof", "-nP", "-c", "mongod", "-a", "-d", "txt", "-Fpcn"],
                check=False, text=True, capture_output=True,
                env=invocation_environment(),
            )
        except OSError as error:
            raise BuildSafetyError(
                f"cannot inspect embedded Mongo test processes: {error}") from error
        if result.returncode not in {0, 1}:
            detail = (result.stderr or "").strip()
            raise BuildSafetyError(
                "cannot inspect embedded Mongo test processes"
                + (f": {detail}" if detail else ""))
        found = _parse_lsof_embedded_mongods(result.stdout or "")
    processes = []
    for pid, executable in sorted(found.items()):
        adopted = False
        if proc_root.is_dir():
            if not (proc_root / str(pid)).is_dir():
                continue
            parent, dbpath = _proc_ownership(proc_root / str(pid))
            adopted = parent is not None and _adopts_orphans(proc_root / str(parent))
        else:
            ownership = _ps_ownership(pid, command_runner)
            if ownership is None:
                continue
            parent, dbpath = ownership
        processes.append(EmbeddedMongoProcess(
            pid, executable, _listening_endpoints(pid, command_runner), parent, dbpath, adopted))
    return processes


def _embedded_mongo_failure(
    context: str, finding: str, processes: list[EmbeddedMongoProcess],
) -> BuildSafetyError:
    detail = ", ".join(process.describe() for process in processes)
    return BuildSafetyError(
        f"refusing {context}: {finding}: {detail}. "
        "Run `cedarcli test cleanup`, which stops only orphaned mongods.")


def _poll(select, *, timeout_seconds: float, poll_seconds: float) -> list[EmbeddedMongoProcess]:
    """The processes `select` keeps, polled until there are none or the time is up."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        processes = [process for process in embedded_mongo_processes() if select(process)]
        if not processes or time.monotonic() >= deadline:
            return processes
        time.sleep(poll_seconds)


def stop_embedded_mongo_processes(processes, *, timeout_seconds=5.0) -> list[EmbeddedMongoProcess]:
    """Ask these mongods to end, and return those still running when the time is up.

    The operating system can give an ended process's PID to another program, so the processes are
    listed again first, and only one that still runs the same mongod is signalled.
    """
    running = {process.pid: process.executable for process in embedded_mongo_processes()}
    signalled = {}
    for process in processes:
        if running.get(process.pid) != process.executable:
            continue
        try:
            os.kill(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        except PermissionError:
            pass  # Another user's process. It is reported as still running.
        signalled[process.pid] = process.executable
    deadline = time.monotonic() + timeout_seconds
    while signalled:
        remaining = [process for process in embedded_mongo_processes()
                     if signalled.get(process.pid) == process.executable]
        if not remaining or time.monotonic() >= deadline:
            return remaining
        time.sleep(0.1)
    return []


def require_no_embedded_mongo_processes(
    context: str, *, timeout_seconds: float = 5.0, poll_seconds: float = 0.1,
) -> None:
    """Refuse to start while an orphaned mongod, one whose test JVM has died, is running.

    Mongods that live tests own, in this session or another, are left alone: each test took its
    own ports, and stopping them would fail that test. An orphan holds its port with nobody to
    release it, and on macOS a test server can bind the same port on the wildcard address and
    then lose its localhost requests to it. A test that has just ended may take a moment to stop
    its store, so an orphan is given the same few seconds the completion check waits.
    """
    orphans = _poll(lambda process: process.orphaned,
                    timeout_seconds=timeout_seconds, poll_seconds=poll_seconds)
    if orphans:
        raise _embedded_mongo_failure(
            context, "orphaned embedded Mongo test process(es) remain", orphans)


def wait_for_no_embedded_mongo_processes(
    context: str, *, scratch: Path, timeout_seconds: float = 5.0, poll_seconds: float = 0.1,
) -> None:
    """Fail when a mongod the task's own tests started outlives the task.

    The build gives each task's JVMs a private temporary directory, and Flapdoodle puts every
    store under it, so a store there belongs to this task whatever its parent is now. Another
    session's mongods store elsewhere and are not this task's to wait for.
    """
    remaining = _poll(lambda process: process.stores_under(scratch),
                      timeout_seconds=timeout_seconds, poll_seconds=poll_seconds)
    if remaining:
        raise _embedded_mongo_failure(
            context, "embedded Mongo test process(es) the task's tests started remain", remaining)


def is_test_bearing_maven_command(command: str) -> bool:
    try:
        arguments = shlex.split(command)
    except ValueError:
        arguments = command.split()
    executable = arguments[0] if arguments else ""
    is_maven = executable in {"mvn", "./mvnw"} or executable.endswith("/mvnw")
    skips_tests = any(argument in {
        "-DskipTests", "-DskipTests=true", "-Dmaven.test.skip=true",
    } for argument in arguments[1:])
    return is_maven and not skips_tests


def is_maven_command(command: str) -> bool:
    try:
        executable = shlex.split(command)[0]
    except (ValueError, IndexError):
        return False
    return Path(executable).name in {'mvn', 'mvnw'}


def tracked_state(root: Path) -> bytes:
    """Capture tracked worktree and index state, including pre-existing changes."""
    status = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain=v1", "--untracked-files=no"],
        check=True, capture_output=True,
        env=invocation_environment(),
    ).stdout
    diff = subprocess.run(
        ["git", "-C", str(root), "diff", "--binary", "HEAD", "--"],
        check=True, capture_output=True,
        env=invocation_environment(),
    ).stdout
    return status + b"\0" + diff


def tracked_path_state(root: Path, paths: tuple[str, ...]) -> bytes:
    """Fingerprint selected tracked inputs, including commits and local edits."""
    import hashlib
    index = subprocess.run(
        ['git', '-C', str(root), 'ls-files', '--stage', '-z', '--', *paths],
        check=True, capture_output=True, env=invocation_environment(),
    ).stdout
    digest = hashlib.sha256(index)
    for entry in index.split(b'\0'):
        if not entry:
            continue
        name = entry.split(b'\t', 1)[1].decode()
        path = root / name
        digest.update(name.encode() + b'\0')
        if path.is_symlink():
            digest.update(os.readlink(path).encode())
        elif path.exists():
            digest.update(path.read_bytes())
        else:
            digest.update(b'<deleted>')
        digest.update(b'\0')
    return digest.digest()


def repository_root(path: Path) -> Path | None:
    result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        check=False, text=True, capture_output=True,
        env=invocation_environment(),
    )
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else None


def capture_estate_state(cedar_home: Path, roots) -> dict[Path, bytes]:
    """The tracked state of each checkout among `roots`, by its resolved path.

    Each checkout costs several Git commands, so only those the caller asks about are read.
    """
    result = {}
    # The MCP servers are the only checkouts below the first level.
    for candidate in sorted([*cedar_home.iterdir(), *cedar_home.glob('mcp/*')]):
        if candidate.resolve() not in roots or not (candidate / ".git").exists():
            continue
        result[candidate.resolve()] = tracked_state(candidate)
    return result


def changed_repositories(before: dict[Path, bytes], after: dict[Path, bytes]) -> list[Path]:
    return sorted(root for root in set(before) | set(after) if before.get(root) != after.get(root))


def _process_cwd(pid: int) -> Path | None:
    proc_cwd = Path("/proc") / str(pid) / "cwd"
    if proc_cwd.exists():
        try:
            return proc_cwd.resolve()
        except OSError:
            return None
    try:
        result = subprocess.run(
            ["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
            check=False, text=True, capture_output=True,
            env=invocation_environment(),
        )
    except OSError:
        return None
    for line in result.stdout.splitlines():
        if line.startswith("n/"):
            return Path(line[1:]).resolve()
    return None


def frontend_runtime_collisions(source: Path) -> list[tuple[int, str]]:
    """Return active dev runtimes whose cwd is inside the source checkout."""
    try:
        result = subprocess.run(
            # Without -ww Linux cuts each command to the terminal's width, markers and all.
            ["ps", "-axww", "-o", "pid=,command="], check=True, text=True, capture_output=True,
            env=invocation_environment(),
        )
    except (OSError, subprocess.CalledProcessError):
        return []
    source = source.resolve()
    collisions = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        pid, command = int(parts[0]), parts[1]
        normalized = " ".join(command.lower().split())
        if not any(marker in normalized for marker in FRONTEND_RUNTIME_MARKERS):
            continue
        cwd = _process_cwd(pid)
        if cwd is not None and (cwd == source or source in cwd.parents):
            collisions.append((pid, command))
    return collisions


# A sibling of the copy, which takes the checkout's name, and of the scratch `tmp` and `npm-logs`.
BUILD_STATE_DIRECTORY = "build-state"


def build_state_root(environment) -> Path:
    """Where the CLI keeps its own files for one isolated frontend build, outside the copy."""
    return Path(environment["CEDAR_BUILD_STATE_ROOT"])


def frontend_npm_cache(environment, workspace: Path) -> Path:
    """The npm download cache that isolated frontend builds share, kept under CEDAR_HOME.

    A private cache per build downloaded every package on every run. The Ember demo's 1,426
    packages took 297 seconds to install that way and 5 from a warm cache. npm checks each package
    against the integrity hash in the lock as it leaves the cache, so sharing the cache cannot change
    what a build installs, and the cache is built for concurrent use. It stays apart from the user's
    own `~/.npm`. Without CEDAR_HOME a build keeps a private cache in its workspace.
    """
    home = environment.get("CEDAR_HOME")
    if not home:
        return workspace / "npm-cache"
    cache = Path(home) / ".cedar" / "frontend-npm-cache"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    return cache


@contextlib.contextmanager
def isolated_frontend_workspace(source: Path, *, manifests_only=False):
    """Build a checkout copy with private dependencies, Angular cache and npm logs.

    npm's download cache is shared between builds; see `frontend_npm_cache`.
    Nested applications retain their repository layout so sibling browser suites and
    root-level surface registries are available in the isolated copy.

    The CLI's own files for the build, such as the command log and the task cache's configuration,
    go in `CEDAR_BUILD_STATE_ROOT`, which lies beside the copy in the same disposable workspace. A
    check that reads the whole copy, such as `prettier --check .`, therefore reads only the repository.
    """
    source = source.resolve()
    before_root = repository_root(source)
    before = tracked_state(before_root) if before_root is not None else None
    collisions = frontend_runtime_collisions(source)
    try:
        with executable_build_workspace() as (temporary_root, environment):
            checkout = before_root or source
            copy_root = temporary_root / checkout.name
            build_root = copy_root / source.relative_to(checkout)
            state_root = temporary_root / BUILD_STATE_DIRECTORY
            state_root.mkdir(mode=0o700)

            if manifests_only:
                copy_root.mkdir(parents=True)
                build_root.mkdir(parents=True, exist_ok=True)
                for directory, children, files in os.walk(checkout):
                    children[:] = [name for name in children if name not in
                                   {'.git', 'node_modules', '.angular', 'dist', 'dist-npm', 'dist-bundle'}]
                    for name in ('package.json', 'package-lock.json'):
                        if name in files:
                            origin = Path(directory) / name
                            target = copy_root / origin.relative_to(checkout)
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(origin, target)
            else:
                copy_frontend_source(checkout, copy_root, versioned=before_root is not None)
            existing_path = environment.get("PATH", "")
            local_binaries = str(build_root / "node_modules" / ".bin")
            environment.update({
                "CI": "true",
                "NG_CLI_ANALYTICS": "false",
                # Failure reports may live beside a nested app, in its browser package.
                "CEDAR_BUILD_WORKSPACE_ROOT": str(copy_root),
                "CEDAR_BUILD_STATE_ROOT": str(state_root),
                "npm_config_cache": str(frontend_npm_cache(environment, temporary_root)),
                # The cache is shared, but each build keeps its own debug logs, which are how the
                # executor tells this build's installs apart from a concurrent one's.
                "npm_config_logs_dir": str(temporary_root / "npm-logs"),
                # npm ci creates this directory during the first command. Resolve the following
                # bare ng/gulp/vite command from the isolated dependency graph, even on a clean
                # runner that has no globally installed frontend CLI.
                "PATH": local_binaries + (os.pathsep + existing_path if existing_path else ""),
                **STRICT_INSTALL_ENVIRONMENT,
            })
            yield build_root, environment, collisions
    finally:
        if before_root is not None and tracked_state(before_root) != before:
            raise BuildSafetyError(
                f"frontend build changed tracked source state in {before_root}; "
                "the pre-build state was preserved as the comparison baseline"
            )


def require_no_frontend_runtime_collision(source: Path) -> None:
    collisions = frontend_runtime_collisions(source)
    if not collisions:
        return
    detail = ", ".join(f"PID {pid} ({command})" for pid, command in collisions)
    raise BuildSafetyError(
        f"refusing an in-place frontend build while a runtime uses {source}: {detail}"
    )


def materialize_frontend_workspace(source: Path, build_root: Path):
    """Only a cache miss needs a complete copy. Re-resolve copied manifests afterwards.

    Returns the copy's root and the repository-relative paths copied into it, which are the paths
    the reactor's source identity fingerprints.
    """
    source = source.resolve()
    versioned = repository_root(source)
    checkout = versioned or source
    relative = source.relative_to(checkout)
    copy_root = build_root
    for _part in relative.parts:
        copy_root = copy_root.parent
    if copy_root.resolve() == checkout.resolve() or copy_root.resolve().is_relative_to(checkout.resolve()):
        raise BuildSafetyError('frontend materialization requires a separate disposable workspace')
    return copy_root, copy_frontend_source(checkout, copy_root, versioned=versioned is not None)


def copy_frontend_source(checkout: Path, copy_root: Path, *, versioned=True) -> list[bytes]:
    """Copy into `copy_root` exactly the files the reactor's source identity fingerprints.

    Those are the tracked files, the untracked files Git does not ignore, and the ignored local
    tool configuration the identity also hashes. Any other ignored file, such as a dist/ an earlier
    local build left, is no input the identity can name, so it stays out of the copy rather than
    reaching the build unhashed. A tree outside Git has no identity and is copied whole. Returns the
    copied paths, relative to the checkout.
    """
    if not versioned:
        shutil.copytree(checkout, copy_root, symlinks=True, dirs_exist_ok=True,
                        ignore=frontend_copy_ignore(checkout))
        return []
    from org.metadatacenter.reactor_evidence import source_paths
    copied = []
    for raw in source_paths(checkout):
        relative = Path(os.fsdecode(raw))
        origin = checkout / relative
        copied.append(raw)
        target = copy_root / relative
        if origin.is_symlink():
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink() or target.exists():
                target.unlink()
            os.symlink(os.readlink(origin), target)
        elif origin.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(origin, target)
    return copied


def frontend_copy_ignore(checkout):
    def ignore(directory, names):
        excluded = set(names) & {'.git', 'node_modules', '.angular'}
        # Workspace staging keeps the live checkout's previous build beside its current one, and
        # publishes the entry document as app/index.html. A disposable build starts with neither
        # and writes/restores a complete output.
        if checkout.name == 'cedar-workspace':
            if Path(directory) == checkout:
                excluded.add('.workspace-build')
            elif Path(directory) == checkout / 'app':
                excluded.update({'workspace-build', 'index.html'} & set(names))
        return excluded
    return ignore
