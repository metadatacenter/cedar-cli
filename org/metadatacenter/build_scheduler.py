"""Bounded build scheduling; Maven owns its module graph, npm edges come from manifests.

Only isolated frontend tasks overlap. Other commands remain exclusive barriers in
plan order. Context copies retain this invocation's artifact selection and evidence.
"""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context, ContextVar
import queue
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
import time
import uuid

from rich.console import Console

from org.metadatacenter import reactor
from org.metadatacenter.model.TaskType import TaskType
from org.metadatacenter.util import atomic_file
from org.metadatacenter.util.GlobalContext import GlobalContext
from org.metadatacenter.util.Util import Util
from org.metadatacenter.util.worker_pool import WorkerPool

from org.metadatacenter.util.InvocationContext import process_cancellation as _cancel
_timings = ContextVar('build_timings', default=None)
_package_ready = ContextVar('build_package_ready', default=None)
_worker_pool = ContextVar('build_worker_pool', default=None)


def worker_pool():
    """The pool of test workers the running build's repositories share, or None outside a build."""
    return _worker_pool.get()


def package_ready():
    """Tell the scheduler that the running task has packaged what it publishes.

    Its consumers may then start while its own checks continue. Outside a scheduled build this
    does nothing.
    """
    notify = _package_ready.get()
    if notify is not None:
        notify()


def record_timing(repo, command, started, code, stages=(), test_summary=()):
    """Record one command's time and result in the build report.

    `test_summary` holds the lines of a Maven command's output that say which tests ran and failed,
    so a failed build's report names its cause without the console transcript.
    """
    records = _timings.get()
    if records is not None:
        record = {'repository': repo, 'command': command,
                  'seconds': round(time.monotonic() - started, 3), 'exitCode': code,
                  'stages': list(stages)}
        if test_summary:
            record['testSummary'] = list(test_summary)
        records.append(record)


def record_dropped_optional_dependencies(repo, command, packages):
    """Name the optional dependencies npm dropped in the latest recorded run of a command.

    The run after it, if any, shows whether installing again recovered them.
    """
    records = _timings.get()
    if records is None:
        return
    for record in reversed(records):
        if record['repository'] == repo and record['command'] == command:
            record['droppedOptionalDependencies'] = list(packages)
            return


def shell_tasks(plan):
    result = []
    def visit(node):
        if (getattr(node, 'task_type', None) == TaskType.SHELL
                and node.command_list != ['echo "Nothing to do"']):
            result.append(node)
        for child in node.tasks:
            visit(child)
    visit(plan)
    return result


def dependencies(tasks):
    """Read the same nested manifests as reactor.resolve, including npm aliases."""
    producers = {t.repo.name: i for i, t in enumerate(tasks)
                 if getattr(t.repo, 'published_package_path', None)}
    edges = {i: set() for i in range(len(tasks))}
    for i, task in enumerate(tasks):
        if not task.parameters.get('isolated_frontend_build'):
            # An in-place or Maven command is an exclusive barrier. Maven itself
            # schedules its dependency graph with -T, in one owning process.
            edges[i].update(range(i))
            for later in range(i + 1, len(tasks)):
                edges[later].add(i)
            continue
        for manifest in reactor.manifests(Util.get_wd(task.repo)):
            try:
                package = json.loads(manifest.read_text(encoding='utf-8'))
            except (OSError, ValueError) as error:
                raise reactor.ReactorError(f'Cannot read {manifest}: {error}') from error
            if not isinstance(package, dict):
                raise reactor.ReactorError(f'{manifest}: a manifest must be an object')
            for section in reactor.DEPENDENCY_SECTIONS:
                declared = package.get(section, {})
                if not isinstance(declared, dict):
                    raise reactor.ReactorError(f'{manifest}: {section} must be an object')
                for name, spec in declared.items():
                    producer = producers.get(reactor.dependency_name(name, spec))
                    if producer is not None and producer != i:
                        edges[i].add(producer)
        if any(cmd in task.command_list for cmd in ('npm run test:ci', 'npm run test:ci:prebuilt')):
            from org.metadatacenter.frontend_inventory import integration_inputs
            for item in integration_inputs(task.repo.name):
                producer = producers.get(item['repository'])
                if producer is not None and producer != i:
                    edges[i].add(producer)
    # Reject cycles before any build changes an artifact.
    remaining = set(edges)
    while remaining:
        ready = {i for i in remaining if not edges[i] & remaining}
        if not ready:
            names = ', '.join(tasks[i].repo.name for i in sorted(remaining))
            raise reactor.ReactorError('Cyclic build dependencies: ' + names)
        remaining -= ready
    return edges


# Heavier frontend verification surfaces launch before short leaf apps when DAG depth ties so
# long browser suites start as soon as their producers package rather than tailing at the end.
_SURFACE_PRIORITY = {
    'cedar-embeddable-designer': 60,
    'cedar-embeddable-editor': 50,
    'cedar-workspace': 40,
    'cedar-embeddable-value-constraint-designer': 30,
    'cedar-monitoring-src': 20,
    'cedar-openview-src': 15,
    'cedar-bridging-src': 10,
    'cedar-template-designer': 10,
}


def _critical_path_order(nodes, edges):
    """Rank nodes so producers on deeper chains and heavier suites launch first."""
    consumers = {i: set() for i in range(len(nodes))}
    for consumer, deps in edges.items():
        for producer in deps:
            if producer in consumers:
                consumers[producer].add(consumer)
    depths = {}
    descendants = {}

    def walk(i):
        if i in depths:
            return depths[i], descendants[i]
        best = 0
        reach = set()
        for child in consumers[i]:
            d, sub = walk(child)
            best = max(best, d + 1)
            reach.add(child)
            reach.update(sub)
        depths[i] = best
        descendants[i] = reach
        return best, reach

    for i in range(len(nodes)):
        walk(i)

    def key(i):
        repo = getattr(nodes[i], 'repo', None)
        name = getattr(repo, 'name', '')
        return (-depths[i], -len(descendants[i]), -_SURFACE_PRIORITY.get(name, 0), i)

    return {i: rank for rank, i in enumerate(sorted(range(len(nodes)), key=key))}


def run_graph(nodes, edges, run, jobs, *, fail_fast=True, on_status=lambda *_: None, results=None):
    """Drain running jobs on failure; never launch a failed producer's consumers.

    A consumer starts once every producer has either finished or called `package_ready`. A
    producer that packages early still occupies its slot until its checks finish, and if they fail
    its waiting consumers are blocked as if it had failed before packaging.

    `results` receives each node's exit code as it is known, so a caller that passes its own
    dictionary still has them when an interruption or a task's exception ends the run early.
    """
    results = {} if results is None else results
    remaining, running, packaged = set(range(len(nodes))), {}, set()
    events = queue.SimpleQueue()
    order = _critical_path_order(nodes, edges)

    def satisfied(producer):
        return results.get(producer) == 0 or (producer in packaged and producer not in results)

    def body(i):
        _package_ready.set(lambda: events.put(('packaged', i)))
        return run(nodes[i])

    pool = ThreadPoolExecutor(max_workers=jobs)
    try:
        try:
            while remaining or running:
                for i in sorted(remaining.copy()):
                    if any(dep in results and results[dep] != 0 for dep in edges[i]):
                        remaining.remove(i)
                        results[i] = 125
                        on_status(i, 'blocked')
                failed = any(code != 0 for code in results.values())
                if not (failed and fail_fast):
                    for i in sorted(remaining.copy(), key=order.__getitem__):
                        if len(running) >= jobs:
                            break
                        if not all(satisfied(producer) for producer in edges[i]):
                            continue
                        remaining.remove(i)
                        on_status(i, 'running')
                        future = pool.submit(copy_context().run, body, i)
                        running[future] = i
                        future.add_done_callback(lambda _future, i=i: events.put(('done', i)))
                if not running:
                    if remaining:
                        if failed and fail_fast:
                            for i in remaining:
                                results[i] = 125
                                on_status(i, 'blocked')
                            break
                        if any(any(d in results and results[d] != 0 for d in edges[i]) for i in remaining):
                            continue
                        raise RuntimeError('No runnable build tasks')
                    break
                kind, i = events.get()
                if kind == 'packaged':
                    packaged.add(i)
                    on_status(i, 'packaged')
                    continue
                future = next(future for future, index in running.items() if index == i)
                running.pop(future)
                results[i] = future.result() or 0
                on_status(i, 'passed' if results[i] == 0 else 'failed')
        except BaseException:
            event = _cancel.get()
            if event is not None:
                event.set()
            raise
    finally:
        pool.shutdown()
        # What was still running when the run ended early has an exit code by now.
        for future, i in running.items():
            if future.done() and not future.cancelled() and future.exception() is None:
                results[i] = future.result() or 0
    return results


class BuildProgress:
    """One thread-safe output stream with repository prefixes instead of shared bars."""
    def __init__(self, console, name):
        self.console, self.name = console, name

    def print(self, value, *args, **kwargs):
        if isinstance(value, str):
            value = f'[{self.name}] {value}'
            kwargs.update(soft_wrap=True, highlight=False)
        self.console.print(value, *args, **kwargs)

    def update(self, *args, **kwargs):
        pass


def execute(plan, jobs):
    from org.metadatacenter.util.InvocationContext import current_context
    tasks = shell_tasks(plan)
    edges = dependencies(tasks)
    console = Console()
    records = []
    timing_token = _timings.set(records)
    cancel_token = _cancel.set(threading.Event())
    start = time.monotonic()
    results = {}
    directory = Path(Util.cedar_home) / '.cedar' / 'build-reports'
    directory.mkdir(parents=True, exist_ok=True)
    report = directory / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex[:8] + '.json')
    # Resolve lazy shared state before workers start.
    executors = current_context().task_executors
    workers = current_context().settings.build_workers
    # Each frontend may use up to its own budget, and every frontend build on the machine shares one
    # the size of the host, so --jobs and a second build fill idle cores without oversubscribing.
    frontends = any(task.parameters.get('isolated_frontend_build') for task in tasks)
    pool = WorkerPool.shared(Util.cedar_home) if frontends else None
    console.print(f'Build concurrency: {jobs} repositories; '
                  f'{current_context().settings.maven_threads} Maven threads; '
                  f'{workers} workers per frontend'
                  + (f', from a pool of {pool.size} this machine shares.' if pool else '.'))
    def run(task):
        return executors[TaskType.SHELL].execute(task, BuildProgress(console, task.repo.name), False)
    # Seconds from the start of the build at which each task reached each state, so a report shows
    # what waited on what rather than only how long each command took.
    timeline = {}
    def status(i, state):
        timeline.setdefault(i, {})[state] = round(time.monotonic() - start, 3)
        console.print(f'{state}: {tasks[i].repo.get_fqn()}', markup=False)
    pool_token = _worker_pool.set(pool)
    try:
        try:
            run_graph(tasks, edges, run, jobs, fail_fast=GlobalContext.fail_on_error(),
                      on_status=status, results=results)
        finally:
            _worker_pool.reset(pool_token)
        if any(results.values()):
            raise SystemExit(1)
    finally:
        _timings.reset(timing_token)
        _cancel.reset(cancel_token)
        atomic_file.write_json(report, {'schemaVersion': 1, 'plan': plan.name, 'jobs': jobs,
            'mavenThreads': current_context().settings.maven_threads,
            'workers': workers, 'workerPool': pool.size if pool else None,
            'seconds': round(time.monotonic() - start, 3), 'commands': records,
            'tasks': [{'repository': t.repo.get_fqn(), 'exitCode': results.get(i),
                       'dependencies': [tasks[d].repo.get_fqn() for d in sorted(edges[i])],
                       'timeline': timeline.get(i, {})}
                      for i, t in enumerate(tasks)]}, indent=2)
        console.print(f'Build timings: {report}', markup=False)
