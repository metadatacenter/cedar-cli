"""Explicit invocation state, with scoped adapters for the existing worker APIs."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cached_property
import os


def host_memory_gib() -> int | None:
    """Total physical RAM in whole GiB, or None when it cannot be determined."""
    try:
        if hasattr(os, 'sysconf') and 'SC_PHYS_PAGES' in os.sysconf_names and 'SC_PAGE_SIZE' in os.sysconf_names:
            pages = os.sysconf('SC_PHYS_PAGES')
            page_size = os.sysconf('SC_PAGE_SIZE')
            if isinstance(pages, int) and isinstance(page_size, int) and pages > 0 and page_size > 0:
                return max(1, (pages * page_size) // (1024 ** 3))
    except (OSError, ValueError):
        pass
    return None


def host_release_concurrency(*, cpus: int | None = None, memory_gib: int | None = None) -> dict[str, int]:
    """Scale release build and remote concurrency to both CPU cores and physical RAM."""
    cores = cpus if cpus is not None else (os.cpu_count() or 2)
    ram = memory_gib if memory_gib is not None else host_memory_gib()
    if cores >= 32 and (ram is None or ram >= 120):
        return {'jobs': 6, 'workers': 16, 'mavenThreads': 16, 'remoteJobs': 12}
    if cores >= 16 and (ram is None or ram >= 48):
        return {'jobs': 4, 'workers': 12, 'mavenThreads': 10, 'remoteJobs': 8}
    if cores >= 8 and (ram is None or ram >= 24):
        return {'jobs': 3, 'workers': 8, 'mavenThreads': 6, 'remoteJobs': 6}
    return {'jobs': 2, 'workers': 4, 'mavenThreads': max(2, min(4, cores)), 'remoteJobs': 4}


def default_local_ci_parallel(*, cpus: int | None = None, memory_gib: int | None = None) -> int:
    """Default concurrent job legs within a single repository's local CI run."""
    cores = cpus if cpus is not None else (os.cpu_count() or 2)
    ram = memory_gib if memory_gib is not None else host_memory_gib()
    if cores >= 32 and (ram is None or ram >= 120):
        return 8
    if cores >= 16 and (ram is None or ram >= 48):
        return 6
    return 4


def default_build_workers():
    # The shared host pool bounds the sum. On 16 cores, 12 workers leaves 4 slots (< ceil(12/2)) so
    # two heavy Playwright suites never split into an asymmetric tail; on 18+ cores, 16 workers keeps
    # that same property (leaving >=2 slots for installs/builds/packaging while avoiding a 12+6 split).
    cores = os.cpu_count() or 2
    if cores >= 18:
        return 16
    if cores >= 16:
        return 12
    return max(1, min(8, cores // 2))


def default_build_jobs():
    cores = os.cpu_count() or 2
    if cores >= 18:
        return 4
    return 3 if cores >= 16 else 2


def default_maven_threads():
    # One Maven reactor runs at a time, so it may use every core; 16 is the option's ceiling.
    return max(1, min(16, os.cpu_count() or 2))


@dataclass
class InvocationSettings:
    do_fail_on_error: bool = True
    skip_tests: bool = False
    build_jobs: int = 1
    maven_threads: int = 1
    build_workers: int = field(default_factory=default_build_workers)
    shell_path: str = '/bin/bash'
    # Whether a native start may install past a lockfile that has moved, from --refresh-dependencies.
    refresh_stale_dependencies: bool = False


@dataclass
class InvocationContext:
    environment: dict = field(default_factory=lambda: dict(os.environ))
    settings: InvocationSettings = field(default_factory=InvocationSettings)
    task_type: object = None
    # How each Git checkout read so far stands against its remote, by checkout root.
    git_sync_states: dict = field(default_factory=dict)

    @property
    def cedar_home(self):
        return self.environment.get('CEDAR_HOME')

    @cached_property
    def repos(self):
        from org.metadatacenter.config.ReposFactory import ReposFactory
        return ReposFactory.build_repos()

    @cached_property
    def servers(self):
        from org.metadatacenter.config.ServersFactory import ServersFactory
        return ServersFactory.build_servers()

    @cached_property
    def subdomains(self):
        from org.metadatacenter.config.SubdomainsFactory import SubdomainsFactory
        return SubdomainsFactory.build_subdomains()

    @cached_property
    def task_operators(self):
        from org.metadatacenter.model.TaskType import TaskType
        from org.metadatacenter.operator.BuildOperator import BuildOperator
        from org.metadatacenter.operator.PublishOperator import PublishOperator
        return {TaskType.BUILD: BuildOperator(), TaskType.PUBLISH: PublishOperator()}

    @cached_property
    def task_executors(self):
        from org.metadatacenter.model.TaskType import TaskType
        from org.metadatacenter.taskexecutor.BuildTaskExecutor import BuildTaskExecutor
        from org.metadatacenter.taskexecutor.PublishTaskExecutor import PublishTaskExecutor
        from org.metadatacenter.taskexecutor.ShellWrapperTaskExecutor import ShellWrapperTaskExecutor
        from org.metadatacenter.taskexecutor.ShellTaskExecutor import ShellTaskExecutor
        from org.metadatacenter.taskexecutor.NoopTaskExecutor import NoopTaskExecutor
        return {
            TaskType.BUILD: BuildTaskExecutor(), TaskType.PUBLISH: PublishTaskExecutor(),
            TaskType.SHELL_WRAPPER: ShellWrapperTaskExecutor(),
            TaskType.SHELL: ShellTaskExecutor(), TaskType.NOOP: NoopTaskExecutor(),
        }


_active = ContextVar('cedar_invocation', default=None)
_legacy = ContextVar('cedar_library_context', default=None)


def current_context():
    """Return the bound invocation, or a lazy context for direct library callers."""
    context = _active.get()
    if context is not None:
        return context
    context = _legacy.get()
    if context is None:
        # Direct library calls retain ambient-environment behavior. CLI entry
        # points always bind a fresh context with a copied environment instead.
        context = InvocationContext(environment=os.environ)
        _legacy.set(context)
    return context


def invocation_environment():
    context = _active.get()
    return context.environment if context is not None else os.environ


@contextmanager
def use_context(context):
    token = _active.set(context)
    try:
        yield context
    finally:
        _active.reset(token)


class ContextAttribute:
    """Read an invocation attribute through an existing class-level API."""
    def __init__(self, path):
        self.path = path.split('.')

    def __get__(self, instance, owner):
        value = current_context()
        for name in self.path:
            value = getattr(value, name)
        return value


def process_environment(override=None):
    """Subprocesses inherit the invocation's resolved profile unless explicitly overridden."""
    return invocation_environment() if override is None else override


# Shared by a scheduled invocation's copied contexts, but never across invocations.
process_cancellation = ContextVar('cedar_process_cancellation', default=None)


def cancellation_requested():
    event = process_cancellation.get()
    return event is not None and event.is_set()
