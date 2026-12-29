import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from contextvars import ContextVar

from org.metadatacenter.build_scheduler import dependencies, package_ready, run_graph, _cancel
from org.metadatacenter.util.ProcessRunner import run_process


class SchedulerTest(unittest.TestCase):
    def test_overlap_bound_and_producer_order_with_context(self):
        active = 0
        maximum = 0
        finished = set()
        lock = threading.Lock()
        gate = threading.Barrier(2)
        context = ContextVar('test', default=None)
        context.set('selected artifacts')
        def run(i):
            nonlocal active, maximum
            self.assertEqual('selected artifacts', context.get())
            with lock:
                if i == 2:
                    self.assertEqual({0, 1}, finished)
                active += 1
                maximum = max(active, maximum)
            if i < 2:
                gate.wait(timeout=5)
            with lock:
                active -= 1
                finished.add(i)
            return 0
        result = run_graph([0, 1, 2], {0:set(), 1:set(), 2:{0,1}}, run, 2)
        self.assertEqual({0:0, 1:0, 2:0}, result)
        self.assertEqual(2, maximum)

    def test_failure_blocks_transitive_consumers_but_continues_independent_work(self):
        seen = []
        def run(i):
            seen.append(i)
            return 7 if i == 0 else 0
        results = run_graph(list(range(4)), {0:set(), 1:{0}, 2:{1}, 3:set()}, run, 2, fail_fast=False)
        self.assertEqual({0,3}, set(seen))
        self.assertEqual({0:7, 1:125, 2:125, 3:0}, results)

    def test_fail_fast_and_serial_limit(self):
        seen = []
        results = run_graph([0,1], {0:set(),1:set()}, lambda i: seen.append(i) or 9, 1)
        self.assertEqual([0], seen)
        self.assertEqual(125, results[1])

    def test_critical_path_runs_deeper_producers_before_independent_leaves(self):
        seen = []
        # Node 0 is a leaf; node 1 feeds 2 which feeds 3. With jobs=1, node 1 launches first.
        results = run_graph([0, 1, 2, 3], {0: set(), 1: set(), 2: {1}, 3: {2}},
                            lambda i: seen.append(i) or 0, 1)
        self.assertEqual({0: 0, 1: 0, 2: 0, 3: 0}, results)
        self.assertEqual(1, seen[0])

    def test_a_consumer_starts_once_its_producer_has_packaged(self):
        consumer_started = threading.Event()
        def run(i):
            if i == 0:
                package_ready()
                self.assertTrue(consumer_started.wait(timeout=5), "the consumer waited for the checks")
            else:
                consumer_started.set()
            return 0
        states = []
        results = run_graph([0, 1], {0: set(), 1: {0}}, run, 2,
                            on_status=lambda i, state: states.append((i, state)))
        self.assertEqual({0: 0, 1: 0}, results)
        self.assertLess(states.index((0, 'packaged')), states.index((1, 'running')))
        self.assertLess(states.index((1, 'running')), states.index((0, 'passed')))

    def test_checks_that_fail_after_packaging_block_the_consumers_still_waiting(self):
        first_consumer_started = threading.Event()
        producer_failed = threading.Event()
        def run(i):
            if i == 0:
                package_ready()
                self.assertTrue(first_consumer_started.wait(timeout=5))
                return 7
            first_consumer_started.set()
            # Hold the only free slot until the failure is recorded, so the second consumer is
            # still waiting for it then.
            self.assertTrue(producer_failed.wait(timeout=5))
            return 0
        def status(i, state):
            if (i, state) == (0, 'failed'):
                producer_failed.set()
        results = run_graph([0, 1, 2], {0: set(), 1: {0}, 2: {0}}, run, 2, fail_fast=False,
                            on_status=status)
        self.assertEqual({0: 7, 1: 0, 2: 125}, results)

    def test_an_interrupted_run_keeps_the_exit_codes_it_learned(self):
        stopping = threading.Event()

        def run(i):
            if i == 1:
                self.assertTrue(stopping.wait(timeout=5))
            return {0: 0, 1: 143}[i]

        def interrupt(i, state):
            if (i, state) == (0, 'passed'):
                stopping.set()
                raise KeyboardInterrupt
        results = {}
        with self.assertRaises(KeyboardInterrupt):
            run_graph([0, 1, 2], {0: set(), 1: set(), 2: {1}}, run, 2, on_status=interrupt, results=results)
        self.assertEqual({0: 0, 1: 143}, results)

    def test_a_task_that_raises_leaves_the_other_tasks_exit_codes(self):
        started = threading.Barrier(2)

        def run(i):
            started.wait(timeout=5)
            if i == 0:
                raise OSError('disk full')
            return 7
        results = {}
        with self.assertRaisesRegex(OSError, 'disk full'):
            run_graph([0, 1], {0: set(), 1: set()}, run, 2, results=results)
        self.assertEqual({1: 7}, results)

    def test_the_report_of_an_interrupted_build_names_what_passed(self):
        from org.metadatacenter import build_scheduler
        from org.metadatacenter.model.TaskType import TaskType
        from org.metadatacenter.util.InvocationContext import InvocationContext, use_context, current_context

        class Shell:
            @staticmethod
            def execute(task, _progress, _dry_run):
                if task.repo.name == 'cedar-second':
                    raise KeyboardInterrupt
                return 0
        with tempfile.TemporaryDirectory() as directory:
            for name in ('cedar-first', 'cedar-second'):
                (Path(directory) / name).mkdir()
            tasks = [SimpleNamespace(task_type=TaskType.SHELL, command_list=['true'], parameters={}, tasks=[],
                                     repo=SimpleNamespace(name=name, get_fqn=lambda name=name: name))
                     for name in ('cedar-first', 'cedar-second')]
            with use_context(InvocationContext()), patch.object(build_scheduler.Util, 'cedar_home', directory), \
                    patch.object(build_scheduler, 'Console'):
                current_context().task_executors[TaskType.SHELL] = Shell()
                with self.assertRaises(KeyboardInterrupt):
                    build_scheduler.execute(SimpleNamespace(name='Build', tasks=tasks), 2)
            report, = (Path(directory) / '.cedar/build-reports').glob('*.json')
            self.assertEqual([('cedar-first', 0), ('cedar-second', None)],
                             [(task['repository'], task['exitCode']) for task in json.loads(report.read_text())['tasks']])

    def test_package_ready_outside_a_scheduled_build_does_nothing(self):
        package_ready()

    def test_nested_alias_dependency_and_exclusive_barrier(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tasks = []
            for name, isolated, producer in [('parent',False,False),('tokens',True,True),('editor',True,True),('app',True,False),('maven',False,False)]:
                path=root/name
                path.mkdir()
                tasks.append(SimpleNamespace(repo=SimpleNamespace(name=name,published_package_path='.' if producer else None),
                    parameters={'isolated_frontend_build':isolated},command_list=[]))
            (root/'editor/visual').mkdir()
            (root/'editor/visual/package.json').write_text(json.dumps({'dependencies':{'alias':'npm:@scope/tokens@1'}}))
            (root/'app/package.json').write_text(json.dumps({'dependencies':{'@scope/editor':'1'}}))
            with patch('org.metadatacenter.build_scheduler.Util.get_wd', side_effect=lambda r:str(root/r.name)):
                edges=dependencies(tasks)
            self.assertEqual({0}, edges[1])
            self.assertEqual({0,1}, edges[2])
            self.assertEqual({0,2}, edges[3])
            self.assertEqual({0,1,2,3}, edges[4])
            (root/'tokens/package.json').write_text(json.dumps({'dependencies':{'editor':'1'}}))
            with patch('org.metadatacenter.build_scheduler.Util.get_wd', side_effect=lambda r:str(root/r.name)):
                with self.assertRaisesRegex(RuntimeError,'Cyclic'):
                    dependencies(tasks)

    def test_a_manifest_no_dependency_can_be_read_from_is_named(self):
        from org.metadatacenter.reactor import ReactorError
        task = SimpleNamespace(repo=SimpleNamespace(name='cedar-workspace', published_package_path=None),
                               parameters={'isolated_frontend_build': True}, command_list=[])
        for content in ('{', '[]', '{"dependencies": []}'):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory, \
                    patch('org.metadatacenter.build_scheduler.Util.get_wd', return_value=directory):
                (Path(directory) / 'package.json').write_text(content)
                with self.assertRaisesRegex(ReactorError, 'package.json'):
                    dependencies([task])

    def test_a_surface_the_inventory_lacks_is_refused_rather_than_built_without_its_checks(self):
        from org.metadatacenter import frontend_inventory
        from org.metadatacenter.reactor import ReactorError
        module = SimpleNamespace(surfaces=lambda config: config)
        rows = [{'repository': 'cedar-embeddable-designer', 'integrationInputs': ['bundle']},
                {'repository': 'cedar-workspace'}]
        with patch.object(frontend_inventory, 'inventory', return_value=(module, rows)):
            self.assertEqual(['bundle'], frontend_inventory.integration_inputs('cedar-embeddable-designer'))
            self.assertEqual([], frontend_inventory.integration_inputs('cedar-workspace'))
            with self.assertRaisesRegex(ReactorError, 'cedar-renamed'):
                frontend_inventory.integration_inputs('cedar-renamed')

    def test_cancel_reaps_silent_worker(self):
        event=threading.Event()
        token=_cancel.set(event)
        timer=threading.Timer(0.2,event.set)
        started=time.monotonic()
        timer.start()
        try:
            with self.assertRaises(InterruptedError):
                run_process([sys.executable,'-c','import time; time.sleep(60)'])
            self.assertLess(time.monotonic()-started, 5)
        finally:
            _cancel.reset(token)
            timer.join()

    def test_cancel_after_child_closes_output(self):
        event = threading.Event()
        token = _cancel.set(event)
        timer = threading.Timer(0.2, event.set)
        timer.start()
        started = time.monotonic()
        try:
            with self.assertRaises(InterruptedError):
                run_process([sys.executable, '-c',
                             'import os,time; os.close(1); os.close(2); time.sleep(60)'])
            self.assertLess(time.monotonic() - started, 5)
        finally:
            _cancel.reset(token)
            timer.join()


class DroppedOptionalDependencyRecordTest(unittest.TestCase):
    def test_marks_only_the_latest_run_of_that_command_in_that_repository(self):
        from org.metadatacenter import build_scheduler
        records = []
        token = build_scheduler._timings.set(records)
        try:
            for repo, command in (("cee", "npm install"), ("cee", "npm install"),
                                  ("cee", "npm --prefix visual install"), ("cevcd", "npm install")):
                build_scheduler.record_timing(repo, command, time.monotonic(), 0)
            build_scheduler.record_dropped_optional_dependencies(
                "cee", "npm install", ["@esbuild/darwin-arm64"])
        finally:
            build_scheduler._timings.reset(token)
        self.assertEqual([None, ["@esbuild/darwin-arm64"], None, None],
                         [record.get("droppedOptionalDependencies") for record in records])

    def test_does_nothing_outside_a_recorded_build(self):
        from org.metadatacenter import build_scheduler
        build_scheduler.record_dropped_optional_dependencies("cee", "npm install", ["x"])
