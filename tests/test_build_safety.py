import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from org.metadatacenter.util.BuildSafety import (
    BuildSafetyError,
    EmbeddedMongoProcess,
    _process_cwd,
    capture_estate_state,
    changed_repositories,
    embedded_mongo_processes,
    frontend_npm_cache,
    frontend_runtime_collisions,
    is_test_bearing_maven_command,
    isolated_frontend_workspace,
    materialize_frontend_workspace,
    require_no_embedded_mongo_processes,
    require_no_frontend_runtime_collision,
    wait_for_no_embedded_mongo_processes,
)
from org.metadatacenter.util.SubprocessDiagnostics import (
    describe_return_code,
    describe_subprocess_failure,
)


class BuildSafetyTest(unittest.TestCase):
    @staticmethod
    def repository(root: Path) -> Path:
        repo = root / "cedar-example"
        repo.mkdir()
        subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "config", "user.email", "test@example.org"],
            check=True,
        )
        (repo / "source.txt").write_text("source\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "source.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "--quiet", "-m", "fixture"], check=True)
        return repo

    def test_isolated_build_shares_the_npm_cache_and_preserves_preexisting_diff(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repository(Path(directory))
            (repo / "source.txt").write_text("developer change\n", encoding="utf-8")
            with patch('org.metadatacenter.util.BuildSafety.invocation_environment',
                       return_value={**os.environ, 'CEDAR_HOME': directory}), patch(
                "org.metadatacenter.util.BuildSafety.frontend_runtime_collisions",
                return_value=[(42, "ng serve")],
            ):
                with isolated_frontend_workspace(repo) as (workspace, environment, collisions):
                    self.assertNotEqual(repo, workspace)
                    self.assertEqual("developer change\n", (workspace / "source.txt").read_text())
                    (workspace / "source.txt").write_text("generated\n", encoding="utf-8")
                    self.assertEqual("true", environment["CI"])
                    self.assertEqual("true", environment["NPM_CONFIG_STRICT_ALLOW_SCRIPTS"],
                                     "installs refuse an unapproved install script, as CI's do")
                    self.assertEqual(str(Path(directory) / ".cedar" / "frontend-npm-cache"),
                                     environment["npm_config_cache"])
                    self.assertTrue(environment["npm_config_logs_dir"].startswith(str(workspace.parent)))
                    self.assertEqual(
                        str(workspace / "node_modules" / ".bin"),
                        environment["PATH"].split(os.pathsep)[0],
                    )
                    self.assertEqual([(42, "ng serve")], collisions)
            self.assertEqual("developer change\n", (repo / "source.txt").read_text())

    def test_successive_builds_share_one_npm_cache_and_keep_their_own_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repository(Path(directory))
            seen = []
            with patch('org.metadatacenter.util.BuildSafety.invocation_environment',
                       return_value={**os.environ, 'CEDAR_HOME': directory}), patch(
                "org.metadatacenter.util.BuildSafety.frontend_runtime_collisions", return_value=[],
            ):
                for _ in range(2):
                    with isolated_frontend_workspace(repo) as (_workspace, environment, _collisions):
                        seen.append((environment["npm_config_cache"], environment["npm_config_logs_dir"]))
                        (Path(environment["npm_config_cache"]) / "entry").write_text("downloaded\n")
            (cache_one, logs_one), (cache_two, logs_two) = seen
            self.assertEqual(cache_one, cache_two)
            self.assertNotEqual(logs_one, logs_two)
            self.assertEqual("downloaded\n", (Path(cache_one) / "entry").read_text(),
                             "the cache outlives the builds that filled it")

    def test_nested_app_keeps_sibling_browser_inputs_inside_its_isolated_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repository(Path(directory))
            app = repo / 'cedar-example-src'
            app.mkdir()
            (app / 'package.json').write_text('{"name":"cedar-example"}')
            browser = repo / 'browser'
            browser.mkdir()
            (browser / 'surface.spec.mjs').write_text('original test')
            (browser / 'node_modules').mkdir()
            (browser / 'node_modules/stale').touch()
            (repo / '.ui-surfaces.json').write_text('{"schema":1}')
            with patch('org.metadatacenter.util.BuildSafety.frontend_runtime_collisions', return_value=[]):
                with isolated_frontend_workspace(app) as (workspace, environment, _collisions):
                    self.assertEqual(app.name, workspace.name)
                    self.assertEqual(str(workspace.parent), environment['CEDAR_BUILD_WORKSPACE_ROOT'])
                    self.assertEqual('original test', (workspace.parent / 'browser/surface.spec.mjs').read_text())
                    self.assertTrue((workspace.parent / '.ui-surfaces.json').is_file())
                    self.assertFalse((workspace.parent / 'browser/node_modules').exists())
                    self.assertFalse((workspace.parent / '.git').exists())
                    self.assertEqual(str(workspace / 'node_modules/.bin'), environment['PATH'].split(os.pathsep)[0])
                    (workspace.parent / 'browser/surface.spec.mjs').write_text('isolated change')
            self.assertEqual('original test', (browser / 'surface.spec.mjs').read_text())

    def test_a_build_without_cedar_home_keeps_a_private_npm_cache(self):
        self.assertEqual(Path("/w/npm-cache"), frontend_npm_cache({}, Path("/w")))

    def test_cache_probe_copies_only_manifests_then_materializes_a_miss(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repository(Path(directory))
            (repo / 'package.json').write_text('{"name":"example"}')
            (repo / 'browser').mkdir()
            (repo / 'browser/package-lock.json').write_text('{}')
            with patch('org.metadatacenter.util.BuildSafety.frontend_runtime_collisions', return_value=[]):
                with isolated_frontend_workspace(repo, manifests_only=True) as (workspace, _, _collisions):
                    self.assertTrue((workspace / 'package.json').is_file())
                    self.assertTrue((workspace / 'browser/package-lock.json').is_file())
                    self.assertFalse((workspace / 'source.txt').exists())
                    materialize_frontend_workspace(repo, workspace)
                    self.assertEqual('source\n', (workspace / 'source.txt').read_text())
            with self.assertRaises(BuildSafetyError):
                materialize_frontend_workspace(repo, repo)

    def test_the_cli_keeps_its_own_build_files_beside_the_copy(self):
        # A check that reads the whole copy, as CED's `prettier --check .` does, met the task
        # cache's files there and failed on them.
        from org.metadatacenter import reactor_tasks, task_cache
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            repo = self.repository(Path(directory))
            (repo / 'package.json').write_text('{"name":"cedar-monitoring"}')
            with patch('org.metadatacenter.util.BuildSafety.frontend_runtime_collisions', return_value=[]):
                with isolated_frontend_workspace(repo, manifests_only=True) as (workspace, environment, _):
                    state = Path(environment['CEDAR_BUILD_STATE_ROOT'])
                    self.assertTrue(state.is_dir())
                    self.assertEqual(workspace.parent, state.parent)
                    materialize_frontend_workspace(repo, workspace)
                    copied = sorted(path for path in workspace.rglob('*'))
                    config = reactor_tasks.configure(
                        environment, SimpleNamespace(name='cedar-monitoring-src'),
                        ('k' * 64, {'repository': 'cedar-monitoring-src'}), home, repo, workspace)
                    (workspace / 'dist').mkdir()
                    (workspace / 'dist/app.js').write_text('bundle')
                    self.assertIsNotNone(task_cache.save(config, 'npm run build'))
                    self.assertIsNotNone(task_cache.reuse(config, 'npm run build'))
                    reactor_tasks.unstable_marker(environment).touch()
                    self.assertEqual(copied, sorted(path for path in workspace.rglob('*')
                                                    if not path.is_relative_to(workspace / 'dist')))
                    for path in [environment[reactor_tasks.CONFIG], config['writeDirectory'], config['uncacheable']]:
                        self.assertTrue(Path(path).is_relative_to(state), path)

    def test_a_build_copy_holds_exactly_the_files_the_source_identity_hashes(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repository(Path(directory))
            (repo / '.gitignore').write_text('dist/\n.env\n', encoding='utf-8')
            (repo / 'package.json').write_text('{"name":"example"}')
            (repo / 'dist').mkdir()
            (repo / 'dist/stale.js').write_text('an earlier local build')
            (repo / '.env').write_text('LOCAL=1\n')
            (repo / 'untracked.txt').write_text('new source\n')
            (repo / 'link.txt').symlink_to('source.txt')
            with patch('org.metadatacenter.util.BuildSafety.frontend_runtime_collisions', return_value=[]):
                with isolated_frontend_workspace(repo, manifests_only=True) as (workspace, _, _collisions):
                    copy_root, copied = materialize_frontend_workspace(repo, workspace)
                    self.assertEqual(workspace, copy_root)
                    self.assertFalse((workspace / 'dist').exists(),
                                     'an ignored build output is no input the identity names')
                    self.assertEqual('LOCAL=1\n', (workspace / '.env').read_text())
                    self.assertEqual('new source\n', (workspace / 'untracked.txt').read_text())
                    self.assertEqual('source.txt', os.readlink(workspace / 'link.txt'))
                    self.assertEqual(
                        sorted(['.gitignore', '.env', 'link.txt', 'package.json', 'source.txt', 'untracked.txt']),
                        sorted(os.fsdecode(path) for path in copied))
                    self.assertNotIn(b'dist/stale.js', copied)

    def test_workspace_copy_does_not_keep_historical_staged_bundles(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = self.repository(Path(directory))
            workspace_repo = repo.with_name('cedar-workspace')
            repo.rename(workspace_repo)
            for output in ['.workspace-build', 'app/workspace-build']:
                path = workspace_repo / output
                path.mkdir(parents=True)
                (path / 'stale.js').write_text('old bundle')
            (workspace_repo / 'app/index.html').write_text('staged entry')
            with patch('org.metadatacenter.util.BuildSafety.frontend_runtime_collisions', return_value=[]):
                with isolated_frontend_workspace(workspace_repo) as (workspace, _, _collisions):
                    self.assertFalse((workspace / '.workspace-build').exists())
                    self.assertFalse((workspace / 'app/workspace-build').exists())
                    self.assertFalse((workspace / 'app/index.html').exists())
            self.assertTrue((workspace_repo / 'app/workspace-build/stale.js').exists())

    def test_estate_snapshot_detects_only_changes_after_the_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = self.repository(root)
            (repo / "source.txt").write_text("pre-existing\n", encoding="utf-8")
            roots = {repo.resolve()}
            before = capture_estate_state(root, roots)
            self.assertEqual([], changed_repositories(before, capture_estate_state(root, roots)))
            (repo / "source.txt").write_text("build changed it\n", encoding="utf-8")
            self.assertEqual([repo.resolve()], changed_repositories(before, capture_estate_state(root, roots)))

    def test_only_the_repositories_asked_about_are_read(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = self.repository(root)
            (root / "cedar-unrelated" / ".git").mkdir(parents=True)
            with patch("org.metadatacenter.util.BuildSafety.tracked_state", return_value=b"state") as read:
                self.assertEqual({repo.resolve(): b"state"}, capture_estate_state(root, {repo.resolve()}))
            read.assert_called_once_with(repo)

    def test_a_checkout_under_mcp_is_read_like_any_other(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "mcp").mkdir()
            server = self.repository(root / "mcp")
            before = capture_estate_state(root, {server.resolve()})
            self.assertEqual([server.resolve()], list(before))
            (server / "source.txt").write_text("changed\n", encoding="utf-8")
            self.assertEqual([server.resolve()],
                             changed_repositories(before, capture_estate_state(root, {server.resolve()})))

    def test_in_place_build_refuses_a_live_runtime(self):
        with patch(
            "org.metadatacenter.util.BuildSafety.frontend_runtime_collisions",
            return_value=[(17, "npm run start")],
        ):
            with self.assertRaisesRegex(BuildSafetyError, "PID 17"):
                require_no_frontend_runtime_collision(Path("/tmp/frontend"))

    def test_embedded_mongo_inventory_excludes_the_native_server(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            embedded = root / "cache" / ".embedmongo" / "5.0" / "mongod"
            native = root / "homebrew" / "mongodb" / "mongod"
            embedded.parent.mkdir(parents=True)
            native.parent.mkdir(parents=True)
            embedded.touch()
            native.touch()
            proc = root / "proc"
            (proc / "42").mkdir(parents=True)
            (proc / "84").mkdir(parents=True)
            (proc / "42" / "exe").symlink_to(embedded)
            (proc / "84" / "exe").symlink_to(native)
            (proc / "42" / "stat").write_text("42 (mongod x) S 1 42 42 0 -1\n")
            (proc / "42" / "cmdline").write_bytes(
                b"mongod\0--port\0" b"42317\0--dbpath\0/build/tmp/temp--a b\0")

            def commands(*_args, **_kwargs):
                return SimpleNamespace(
                    returncode=0, stdout="n127.0.0.1:42317\n", stderr="")

            processes = embedded_mongo_processes(
                command_runner=commands, proc_root=proc)

        self.assertEqual([42], [process.pid for process in processes])
        self.assertEqual(("127.0.0.1:42317",), processes[0].listeners)
        self.assertEqual(1, processes[0].parent_pid)
        self.assertTrue(processes[0].orphaned)
        self.assertEqual(Path("/build/tmp/temp--a b"), processes[0].dbpath)

    def test_linux_inventory_names_deleted_binaries_and_orphans_a_user_session_took_in(self):
        """A build's scratch directory goes before its mongod does, and systemd --user adopts orphans."""
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            for pid, parent, name in ((42, 900, "systemd"), (43, 901, "java"), (44, 1, "init"), (45, 900, "systemd")):
                (proc / str(pid)).mkdir()
                (proc / str(pid) / "exe").symlink_to("/scratch/.embedmongo/5.0/mongod (deleted)")
                (proc / str(pid) / "stat").write_text(f"{pid} (mongod) S {parent} 1 1 0 -1\n")
                (proc / str(pid) / "cmdline").write_bytes(b"mongod\0--dbpath\0/scratch/tmp\0")
                (proc / str(parent)).mkdir(exist_ok=True)
                (proc / str(parent) / "comm").write_text(f"{name}\n")

            def commands(*_args, **_kwargs):
                # The last process ends while the inventory is being taken.
                shutil.rmtree(proc / "45", ignore_errors=True)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            processes = embedded_mongo_processes(command_runner=commands, proc_root=proc)

        self.assertEqual({42: True, 43: False, 44: True},
                         {process.pid: process.orphaned for process in processes})
        self.assertEqual({Path("/scratch/.embedmongo/5.0/mongod")},
                         {process.executable for process in processes})

    def test_macos_inventory_leaves_out_a_process_that_has_since_ended(self):
        def commands(args, **_kwargs):
            listed = "p42\nftxt\nn/x/.embedmongo/5.0/mongod\n" if "txt" in args else ""
            return SimpleNamespace(returncode=0 if listed else 1, stdout=listed, stderr="")

        self.assertEqual([], embedded_mongo_processes(command_runner=commands, proc_root=Path("/not-a-real-proc")))

    def test_the_runtime_scan_asks_for_whole_command_lines(self):
        """Linux cuts them at 80 columns otherwise, before the marker that names a dev server."""
        with patch("org.metadatacenter.util.BuildSafety.subprocess.run",
                   return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as run:
            self.assertEqual([], frontend_runtime_collisions(Path("/tmp/frontend")))
        self.assertIn("ww", run.call_args.args[0][1])

    def test_only_test_bearing_maven_commands_get_the_process_gate(self):
        self.assertTrue(is_test_bearing_maven_command("./mvnw clean install"))
        self.assertTrue(is_test_bearing_maven_command("/tmp/repo/mvnw verify"))
        self.assertFalse(is_test_bearing_maven_command(
            "./mvnw clean install -DskipTests"))
        self.assertTrue(is_test_bearing_maven_command(
            "./mvnw clean install -DskipTests=false"))
        self.assertFalse(is_test_bearing_maven_command("npm test"))

    def test_macos_inventory_uses_the_executable_path_not_the_process_name(self):
        def commands(args, **_kwargs):
            if "txt" in args:
                return SimpleNamespace(
                    returncode=0,
                    stdout=(
                        "p42\ncmongod\nftxt\n"
                        "n/Users/test/.embedmongo/5.0/mongod\n"
                        "p84\ncmongod\nftxt\n"
                        "n/opt/homebrew/opt/mongodb-community/bin/mongod\n"
                    ),
                    stderr="",
                )
            if args[0] == "ps":
                return SimpleNamespace(
                    returncode=0,
                    stdout=(" 5120 /Users/test/.embedmongo/5.0/mongod --port 42317 "
                            "--dbpath /private/var/build x/tmp/temp--1 --bind_ip 127.0.0.1\n"),
                    stderr="")
            return SimpleNamespace(
                returncode=0, stdout="n127.0.0.1:42317\n", stderr="")

        processes = embedded_mongo_processes(
            command_runner=commands, proc_root=Path("/not-a-real-proc"))

        self.assertEqual([42], [process.pid for process in processes])
        self.assertEqual(
            Path("/Users/test/.embedmongo/5.0/mongod"),
            processes[0].executable,
        )
        self.assertEqual(5120, processes[0].parent_pid)
        self.assertFalse(processes[0].orphaned)
        self.assertEqual(Path("/private/var/build x/tmp/temp--1"), processes[0].dbpath)
        self.assertIn("parent PID 5120", processes[0].describe())

    def test_start_check_refuses_orphans_and_leaves_live_tests_alone(self):
        mongod = Path("/Users/test/.embedmongo/5.0/mongod")
        live = EmbeddedMongoProcess(42, mongod, (), 5120, Path("/other/session/tmp/temp--1"))
        orphan = EmbeddedMongoProcess(43, mongod, (), 1, Path("/old/build/tmp/temp--2"))
        with patch("org.metadatacenter.util.BuildSafety.embedded_mongo_processes",
                   return_value=[live]):
            require_no_embedded_mongo_processes("task", timeout_seconds=0)
        with patch("org.metadatacenter.util.BuildSafety.embedded_mongo_processes",
                   return_value=[live, orphan]):
            with self.assertRaisesRegex(BuildSafetyError, "orphaned") as raised:
                require_no_embedded_mongo_processes("task", timeout_seconds=0)
        self.assertIn("PID 43", str(raised.exception))
        self.assertNotIn("PID 42", str(raised.exception))

    def test_start_check_gives_a_just_orphaned_store_time_to_stop(self):
        mongod = Path("/Users/test/.embedmongo/5.0/mongod")
        orphan = EmbeddedMongoProcess(43, mongod, (), 1, Path("/old/build/tmp/temp--2"))
        with patch("org.metadatacenter.util.BuildSafety.embedded_mongo_processes",
                   side_effect=[[orphan], [orphan], []]) as inventory:
            require_no_embedded_mongo_processes("task", timeout_seconds=5, poll_seconds=0)
        self.assertEqual(3, inventory.call_count)

    def test_completion_check_waits_only_for_the_tasks_own_stores(self):
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory)
            mongod = Path("/Users/test/.embedmongo/5.0/mongod")
            # Another session's live store and an orphan from an earlier build lie elsewhere.
            others = [
                EmbeddedMongoProcess(42, mongod, (), 5120, Path("/other/session/tmp/temp--1")),
                EmbeddedMongoProcess(43, mongod, (), 1, Path("/old/build/tmp/temp--2")),
            ]
            own = EmbeddedMongoProcess(44, mongod, (), 1, scratch / "tmp" / "temp--3")
            with patch("org.metadatacenter.util.BuildSafety.embedded_mongo_processes",
                       return_value=others):
                wait_for_no_embedded_mongo_processes("done", scratch=scratch, timeout_seconds=0)
            with patch("org.metadatacenter.util.BuildSafety.embedded_mongo_processes",
                       return_value=[*others, own]):
                with self.assertRaisesRegex(BuildSafetyError, "PID 44") as raised:
                    wait_for_no_embedded_mongo_processes("done", scratch=scratch, timeout_seconds=0)
            self.assertNotIn("PID 42", str(raised.exception))
            self.assertNotIn("PID 43", str(raised.exception))

    def test_process_cwd_reads_a_real_platform_process(self):
        """Exercise Linux /proc and the macOS lsof fallback on their real runners."""
        with tempfile.TemporaryDirectory() as directory:
            process = subprocess.Popen(
                ["python3", "-c", "import time; time.sleep(30)"],
                cwd=directory,
            )
            try:
                self.assertEqual(Path(directory).resolve(), _process_cwd(process.pid))
            finally:
                process.terminate()
                process.wait(timeout=5)

    def test_ci_exercises_process_safety_on_linux_and_macos(self):
        workflow = (
            Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
        ).read_text(encoding="utf-8")

        self.assertIn("ubuntu-latest", workflow)
        self.assertIn("macos-latest", workflow)

    def test_negative_return_code_names_signal_and_crash_evidence(self):
        self.assertEqual("exited with code 7", describe_return_code(7))
        self.assertEqual("was terminated by SIGABRT (signal 6)", describe_return_code(-6))
        with patch("platform.system", return_value="Darwin"), \
                patch("pathlib.Path.home", return_value=Path("/Users/test")):
            detail = describe_subprocess_failure(-6)
        self.assertIn("SIGABRT (signal 6)", detail)
        self.assertIn("/Users/test/Library/Logs/DiagnosticReports", detail)

    def test_crash_evidence_points_at_the_place_this_host_keeps_it(self):
        """A signal leaves its evidence somewhere different on each system, and saying the wrong
        place is worse than saying nothing: it sends the reader to an empty directory."""
        with patch("platform.system", return_value="Linux"):
            linux = describe_subprocess_failure(-11)
        self.assertIn("SIGSEGV (signal 11)", linux)
        self.assertIn("coredumpctl", linux)
        self.assertNotIn("DiagnosticReports", linux)

        with patch("platform.system", return_value="SunOS"):
            unknown = describe_subprocess_failure(-6)
        self.assertIn("crash-report or core-dump location", unknown)

    def test_a_clean_exit_carries_no_crash_evidence_hint(self):
        for system in ("Darwin", "Linux", "SunOS"):
            with patch("platform.system", return_value=system):
                self.assertEqual("exited with code 0", describe_subprocess_failure(0))
