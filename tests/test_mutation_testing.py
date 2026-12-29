import fnmatch
import json
import signal
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from org.metadatacenter import mutation_testing as mt
from org.metadatacenter import test_processes
from org.metadatacenter.util import BuildSafety
from org.metadatacenter.util.BuildSafety import EmbeddedMongoProcess
from org.metadatacenter.util.InvocationContext import InvocationContext, use_context


class MutationTestingTest(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner()

    def test_java_targets_from_paths_maps_single_and_multi_module_sources(self):
        paths = [
            "cedar-terminology-server-core/src/main/java/org/metadatacenter/terms/TerminologyService.java",
            "cedar-terminology-server-core/src/test/java/org/metadatacenter/terms/ProvisionalClassPagingTest.java",
            "cedar-terminology-server-ingest/src/main/java/org/metadatacenter/terms/ingest/SourceOrder.java",
            "cedar-terminology-server-core/src/main/java/org/metadatacenter/terms/package-info.java",
            "README.md",
        ]
        classes, modules = mt.java_targets_from_paths(paths)
        self.assertEqual(
            (
                "org.metadatacenter.terms.TerminologyService",
                "org.metadatacenter.terms.ingest.SourceOrder",
            ),
            classes,
        )
        self.assertEqual(
            ("cedar-terminology-server-core", "cedar-terminology-server-ingest"),
            modules,
        )

    def test_ts_targets_from_paths_filters_tests_and_declarations(self):
        paths = [
            "src/org/metadatacenter/model/InstanceValidator.ts",
            "src/org/metadatacenter/model/InstanceValidator.spec.ts",
            "src/org/metadatacenter/model/types.d.ts",
            "src/app/core/field-cases.testing.ts",
            "test/Something.spec.ts",
            "scripts/build.ts",
            "projects/demo/src/app/foo.ts",
        ]
        selected = mt.ts_targets_from_paths(paths)
        self.assertEqual(
            (
                "src/org/metadatacenter/model/InstanceValidator.ts",
                "projects/demo/src/app/foo.ts",
            ),
            selected,
        )

    def test_read_surefire_config_resolves_properties_from_cedar_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            parent = home / "cedar-parent"
            parent.mkdir()
            (parent / "pom.xml").write_text(
                """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <properties>
    <cedar.test.dependencyTimeoutMillis>1000</cedar.test.dependencyTimeoutMillis>
    <cedar.test.redisHost>127.0.0.1</cedar.test.redisHost>
    <cedar.test.redisPort>1</cedar.test.redisPort>
  </properties>
  <build>
    <pluginManagement>
      <plugins>
        <plugin>
          <artifactId>maven-surefire-plugin</artifactId>
          <configuration>
            <systemPropertyVariables>
              <junit.jupiter.extensions.autodetection.enabled>true</junit.jupiter.extensions.autodetection.enabled>
              <cedar.test.dependencyTimeoutMillis>${cedar.test.dependencyTimeoutMillis}</cedar.test.dependencyTimeoutMillis>
            </systemPropertyVariables>
            <environmentVariables>
              <CEDAR_REDIS_PERSISTENT_HOST>${cedar.test.redisHost}</CEDAR_REDIS_PERSISTENT_HOST>
              <CEDAR_REDIS_PERSISTENT_PORT>${cedar.test.redisPort}</CEDAR_REDIS_PERSISTENT_PORT>
            </environmentVariables>
          </configuration>
        </plugin>
      </plugins>
    </pluginManagement>
  </build>
</project>
""",
                encoding="utf-8",
            )

            cfg = mt.read_surefire_config(home)
            self.assertIn("-Djunit.jupiter.extensions.autodetection.enabled=true", cfg.jvm_args)
            self.assertIn("-Dcedar.test.dependencyTimeoutMillis=1000", cfg.jvm_args)
            self.assertIn("-Dcedar.test.embedded.keepAcrossSessions=true", cfg.jvm_args)
            self.assertEqual(
                {"CEDAR_REDIS_PERSISTENT_HOST": "127.0.0.1", "CEDAR_REDIS_PERSISTENT_PORT": "1"},
                cfg.env_vars,
            )

    def test_inject_pit_into_pom_and_render_plugin_xml(self):
        with tempfile.TemporaryDirectory() as tmp:
            pom = Path(tmp) / "pom.xml"
            pom.write_text("<project><build><plugins></plugins></build></project>", encoding="utf-8")
            plan = mt.MutationPlan(
                repo_name="cedar-model-validation-library",
                repo_path=Path(tmp),
                kind="java",
                tool="pit",
                revision="abcdef1234567890",
                short_sha="abcdef1234",
                targets=("org.metadatacenter.model.validation.CedarValidator",),
                modules=(),
                report_dir=Path(tmp) / "reports",
                threads=4,
                mutators="STRONGER",
                surefire=mt.SurefireConfig(
                    jvm_args=("-Dcedar.test.embedded.keepAcrossSessions=true",),
                    env_vars={"CEDAR_REDIS_PERSISTENT_PORT": "1"},
                ),
            )
            mt.inject_pit_into_pom(pom, mt.render_pit_plugin_xml(plan))
            content = pom.read_text(encoding="utf-8")
            self.assertIn("<artifactId>pitest-maven</artifactId>", content)
            self.assertIn("<mutator>STRONGER</mutator>", content)
            self.assertIn("<param>org.metadatacenter.model.validation.CedarValidator</param>", content)
            self.assertIn("<CEDAR_REDIS_PERSISTENT_PORT>1</CEDAR_REDIS_PERSISTENT_PORT>", content)
            self.assertIn("<phase>process-test-classes</phase>", content)
            self.assertIn("<goal>mutationCoverage</goal>", content)

    def test_pit_leaves_out_the_tests_that_need_a_running_opensearch(self):
        plan = mt.MutationPlan(
            repo_name="example", repo_path=Path("."), kind="java", tool="pit", revision="abcd1234",
            short_sha="abcd1234", targets=("example.Answer",), modules=(), report_dir=Path("reports"), threads=1,
        )
        configuration = ET.fromstring(mt.render_pit_plugin_xml(plan)).find("configuration")
        patterns = [param.text for param in configuration.findall("excludedTestClasses/param")]

        def excluded(name):
            return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)

        for name in ("org.example.SearchIT", "org.example.SearchIT$Paging", "org.example.SearchITCase",
                     "org.example.SearchITCase$Paging", "org.example.ITSearch"):
            self.assertTrue(excluded(name), name)
        for name in ("org.example.SearchTest", "org.example.EditTest", "org.example.UNITTest", "org.example.SearchTest$IT2"):
            self.assertFalse(excluded(name), name)

    def test_pit_only_uses_the_active_build_plugins(self):
        profile = "<profiles><profile><build><plugins/></build></profile></profiles>"
        managed = "<build><pluginManagement><plugins/></pluginManagement></build>"
        with tempfile.TemporaryDirectory() as tmp:
            pom = Path(tmp) / "pom.xml"
            for children in (profile, managed, profile + managed):
                with self.subTest(children=children):
                    pom.write_text(f'<project xmlns="http://maven.apache.org/POM/4.0.0">{children}</project>')
                    mt.inject_pit_into_pom(pom, "<plugin><artifactId>pitest-maven</artifactId></plugin>")
                    root = ET.parse(pom).getroot()
                    self.assertEqual(len(root.findall("{*}build")), 1)
                    self.assertEqual(len(root.findall(".//{*}plugin")), 1)
                    self.assertEqual(root.findtext("{*}build/{*}plugins/{*}plugin/{*}artifactId"), "pitest-maven")

    def test_successful_maven_exit_without_a_fresh_pit_report_is_inconclusive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = mt.MutationPlan(
                repo_name="example", repo_path=root, kind="java", tool="pit", revision="abcd1234",
                short_sha="abcd1234", targets=("example.Answer",), modules=("search",),
                report_dir=root / "reports", threads=1, command=("mvn", "process-test-classes"),
            )

            def archive(repo, revision, scratch):
                (scratch / "search/target/pit-reports").mkdir(parents=True)
                (scratch / "search/pom.xml").write_text("<project/>")

            old_report = plan.report_dir / "pit-reports-search/mutations.xml"
            old_report.parent.mkdir(parents=True)
            old_report.write_text('<mutations><mutation status="KILLED"/></mutations>')
            with patch.object(mt, "archive_commit", archive), patch.object(mt.subprocess, "run") as run:
                run.return_value.returncode = 0
                self.assertEqual(mt.run_mutation(plan, printer=lambda line: None), 1)

    def test_write_stryker_scratch_configs_generates_jest_wrapper(self):
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            (scratch / "jest.config.js").write_text("module.exports = {};\n", encoding="utf-8")
            plan = mt.MutationPlan(
                repo_name="cedar-model-typescript-library",
                repo_path=scratch,
                kind="typescript",
                tool="stryker",
                revision="1234567890abcdef",
                short_sha="1234567890",
                targets=("src/InstanceValidator.ts",),
                modules=(),
                report_dir=scratch / "out",
                threads=6,
                ts_runner="jest",
            )
            mt.write_stryker_scratch_configs(scratch, plan)
            cfg = json.loads((scratch / "stryker.config.json").read_text(encoding="utf-8"))
            self.assertEqual("jest", cfg["testRunner"])
            self.assertEqual("perTest", cfg["coverageAnalysis"])
            self.assertTrue(cfg["ignoreStatic"])
            self.assertEqual(["src/InstanceValidator.ts"], cfg["mutate"])
            self.assertEqual("jest.stryker.config.js", cfg["jest"]["configFile"])
            wrapper = (scratch / "jest.stryker.config.js").read_text(encoding="utf-8")
            self.assertIn("reporters: ['default']", wrapper)
            self.assertIn("maxWorkers: 1", wrapper)

    ANGULAR_FILES = {
        "angular.json": json.dumps({"projects": {"app": {"root": "", "sourceRoot": "src", "architect": {
            "test": {"builder": "@angular/build:unit-test"}}}}}),
        "package.json": json.dumps({"devDependencies": {"vitest": "5.1.2"}}),
        "src/app/filters.ts": "export const one = 1;\n",
        "src/app/filters.spec.ts": 'import { one } from "./filters";\n',
        "src/app/list/list.ts": "export const two = 2;\n",
        "src/app/list/list.spec.ts": 'import {\n  two,\n} from "./list";\nimport { one } from "../filters";\n',
        "src/app/lazy.spec.ts": "it('loads', () => import('./list/list'));\n",
        "src/app/filters-extra.spec.ts": 'import { extra } from "./filters-extra";\n',
        "src/main.ts": "start();\n",
        "browser/journey.spec.ts": 'import { one } from "../src/app/filters";\n',
    }

    def angular_repository(self, home):
        repo = home / "sample-angular"
        for name, text in self.ANGULAR_FILES.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text, encoding="utf-8")
        for command in (["init", "-q"], ["add", "."],
                        ["-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-q", "-m", "start"]):
            subprocess.run(["git", "-C", str(repo), *command], check=True, capture_output=True)
        return repo

    def test_angular_mutants_run_the_specs_that_import_a_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = self.angular_repository(home)
            self.assertEqual(("typescript", "angular"), mt.detect_repo_kind(repo))

            def specs(*targets):
                return mt.build_plan(home, repo.name, targets=list(targets)).specs

            both = ("src/app/filters.spec.ts", "src/app/list/list.spec.ts")
            self.assertEqual(both, specs("src/app/filters.ts"))
            self.assertEqual(both, specs("src/app/filters.ts:1-1"))
            self.assertEqual(("src/app/lazy.spec.ts", "src/app/list/list.spec.ts"), specs("src/app/list/*.ts"))
            with self.assertRaisesRegex(ValueError, "src/app/gone.ts matches no file"):
                specs("src/app/gone.ts")

            # A spec written after the mutated commit is not in the copy that is tested.
            (repo / "src/app/late.spec.ts").write_text('import { one } from "./filters";\n', encoding="utf-8")
            self.assertEqual(both, specs("src/app/filters.ts"))

    def test_an_exclusion_takes_files_out_of_the_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = self.angular_repository(home)
            plan = mt.build_plan(home, repo.name, targets=["src/**/*.ts", "!src/main.ts"])
            self.assertEqual((), plan.unimported)
            self.assertIn("src/app/filters.spec.ts", plan.specs)
            self.assertEqual(("src/**/*.ts", "!src/main.ts"), plan.targets)

    def test_a_spec_that_imports_through_an_index_file_covers_what_it_re_exports(self):
        files = {
            "src/app/shapes/index.ts": 'export * from "./circle";\nexport { side } from "./inner";\n',
            "src/app/shapes/circle.ts": "export const circle = 1;\n",
            "src/app/shapes/inner/index.ts": 'export * from "./square";\n',
            "src/app/shapes/inner/square.ts": "export const side = 1;\n",
            "src/app/shapes/hidden.ts": "export const hidden = 1;\n",
            "src/app/directory.spec.ts": 'import { circle } from "./shapes";\n',
            "src/app/named.spec.ts": 'import { circle } from "./shapes/index";\n',
        }
        with tempfile.TemporaryDirectory() as tmp, patch.dict(self.ANGULAR_FILES, files):
            home = Path(tmp)
            repo = self.angular_repository(home)
            for target in ("src/app/shapes/circle.ts", "src/app/shapes/inner/square.ts"):
                with self.subTest(target=target):
                    plan = mt.build_plan(home, repo.name, targets=[target])
                    self.assertEqual(("src/app/directory.spec.ts", "src/app/named.spec.ts"), plan.specs)
            self.assertEqual(("src/app/shapes/hidden.ts",),
                             mt.build_plan(home, repo.name, targets=["src/app/shapes/hidden.ts"]).unimported)

    def test_an_angular_target_no_spec_imports_runs_the_whole_suite(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = self.angular_repository(home)
            plan = mt.build_plan(home, repo.name, targets=["src/app/filters.ts", "src/main.ts"])
            self.assertEqual(((), ("src/main.ts",)), (plan.specs, plan.unimported))
            self.assertEqual("whole suite", plan.to_dict()["specs"])
            self.assertIn("no spec imports src/main.ts", mt.describe_angular_specs(plan))
            named = mt.build_plan(home, repo.name, targets=["src/main.ts"], specs=["src/app/*.spec.ts"])
            self.assertEqual((("src/app/*.spec.ts",), ()), (named.specs, named.unimported))
            self.assertGreaterEqual(named.threads, plan.threads)

    def test_angular_is_mutated_through_ng_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = self.angular_repository(home)
            plan = mt.build_plan(home, repo.name, targets=["src/main.ts"], specs=["src/app/*.spec.ts"])
            mt.write_stryker_scratch_configs(home, plan)
            config = json.loads((home / "stryker.config.json").read_text(encoding="utf-8"))
            self.assertEqual("command", config["testRunner"])
            self.assertEqual("npx ng test --watch=false --reporters=default '--include=src/app/*.spec.ts'",
                             config["commandRunner"]["command"])
            self.assertEqual("off", config["coverageAnalysis"])
            self.assertFalse({"ignoreStatic", "incremental", "incrementalFile"} & set(config))

    def test_a_browser_suite_is_told_the_active_mutant_in_its_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = self.angular_repository(home)
            workspace = json.loads((repo / "angular.json").read_text(encoding="utf-8"))
            workspace["projects"]["app"]["architect"]["test"]["options"] = {"browsers": ["chromiumHeadless"]}
            (repo / "angular.json").write_text(json.dumps(workspace), encoding="utf-8")
            plan = mt.build_plan(home, repo.name, targets=["src/app/filters.ts"])
            mt.write_stryker_scratch_configs(repo, plan)
            config = json.loads((repo / "stryker.config.json").read_text(encoding="utf-8"))
            self.assertIn("--runner-config=vitest.stryker.config.mjs", config["commandRunner"]["command"])
            self.assertIn("transformIndexHtml", (repo / "vitest.stryker.config.mjs").read_text(encoding="utf-8"))

    def test_an_application_kept_one_directory_down_is_found_by_its_repository_s_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = home / "sample"
            self.angular_repository(repo).rename(repo / "sample-src")
            source = repo / "sample-src"
            (source / ".git").rename(repo / ".git")
            commit = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.org"]
            subprocess.run([*commit, "add", "."], check=True, capture_output=True)
            subprocess.run([*commit, "commit", "-q", "-m", "nest"], check=True, capture_output=True)
            (source / "src/app/filters.ts").write_text("export const one = 2;\n", encoding="utf-8")
            subprocess.run([*commit, "commit", "-q", "-a", "-m", "change"], check=True, capture_output=True)

            plan = mt.build_plan(home, "sample", since="HEAD~1")
            self.assertEqual((source, ("src/app/filters.ts",)), (plan.repo_path, plan.targets))
            self.assertEqual(("src/app/filters.spec.ts", "src/app/list/list.spec.ts"), plan.specs)

    def test_a_run_that_catches_no_mutant_is_inconclusive(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = self.angular_repository(home)
            plan = mt.build_plan(home, repo.name, targets=["src/app/filters.ts"], output_dir=home / "report")
            run = subprocess.run
            for status, expected in (("Survived", 1), ("Killed", 0)):
                def fake_run(command, cwd=None, **options):
                    if command[0] not in ("npm", "npx"):
                        return run(command, cwd=cwd, **options)
                    if command[:2] == ["npx", "stryker"]:
                        report = Path(cwd) / "reports" / "mutation" / "mutation.json"
                        report.parent.mkdir(parents=True)
                        report.write_text(json.dumps({"files": {"a.ts": {"mutants": [{"status": status}]}}}),
                                          encoding="utf-8")
                    return subprocess.CompletedProcess(command, 0)

                said = []
                with patch.object(mt.subprocess, "run", side_effect=fake_run):
                    self.assertEqual(expected, mt.run_mutation(plan, printer=said.append))
                self.assertEqual(expected == 1, any("inconclusive" in line for line in said))

    def test_specs_are_chosen_only_for_angular(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = self.angular_repository(home)
            (repo / "angular.json").write_text(json.dumps({"projects": {"app": {"architect": {
                "test": {"builder": "@angular-devkit/build-angular:karma"}}}}}), encoding="utf-8")
            self.assertEqual(("typescript", "vitest"), mt.detect_repo_kind(repo))
            with self.assertRaisesRegex(ValueError, "--spec applies only"):
                mt.build_plan(home, repo.name, targets=["src/main.ts"], specs=["src/app/filters.spec.ts"])

    def test_parse_pit_and_stryker_summaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            pit_xml = Path(tmp) / "mutations.xml"
            pit_xml.write_text(
                """<mutations>
  <mutation status="KILLED"/>
  <mutation status="KILLED"/>
  <mutation status="TIMED_OUT"/>
  <mutation status="SURVIVED"/>
  <mutation status="NO_COVERAGE"/>
</mutations>""",
                encoding="utf-8",
            )
            pit_summary = mt.parse_pit_summary(pit_xml)
            self.assertEqual(5, pit_summary.total)
            self.assertEqual(2, pit_summary.killed)
            self.assertEqual(1, pit_summary.timed_out)
            self.assertEqual(1, pit_summary.survived)
            self.assertEqual(1, pit_summary.no_coverage)
            self.assertEqual(60.0, pit_summary.score_percent)

            stryker_json = Path(tmp) / "mutation.json"
            stryker_json.write_text(
                json.dumps(
                    {
                        "files": {
                            "src/a.ts": {
                                "mutants": [
                                    {"status": "Killed"},
                                    {"status": "Timeout"},
                                    {"status": "Survived"},
                                    {"status": "Ignored"},
                                ]
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            stryker_summary = mt.parse_stryker_summary(stryker_json)
            self.assertEqual(3, stryker_summary.total)
            self.assertEqual(2, stryker_summary.detected)
            self.assertEqual(1, stryker_summary.survived)
            self.assertEqual(66.67, stryker_summary.score_percent)

    def test_cli_mutate_plan_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = home / "sample-java"
            repo.mkdir()
            (repo / "pom.xml").write_text("<project/>", encoding="utf-8")

            def fake_git(cmd, **kwargs):
                if "rev-parse" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, "deadbeef1234567890\n", "")
                if "diff" in cmd:
                    return subprocess.CompletedProcess(
                        cmd, 0, "src/main/java/org/metadatacenter/Foo.java\n", ""
                    )
                raise AssertionError(f"Unexpected command: {cmd}")

            with patch("org.metadatacenter.util.Util.Util.cedar_home", str(home)), \
                 patch("org.metadatacenter.mutation_testing.subprocess.run", side_effect=fake_git):
                result = self.runner.invoke(
                    test_processes.app,
                    ["mutate", "sample-java", "--since", "HEAD~1", "--mutators", "STRONGER", "--plan"],
                )
                self.assertEqual(0, result.exit_code, result.output)
                data = json.loads(result.output)
                self.assertEqual("pit", data["tool"])
                self.assertEqual("STRONGER", data["mutators"])
                self.assertEqual(["org.metadatacenter.Foo"], data["targets"])

                bad = self.runner.invoke(test_processes.app, ["mutate", "sample-java", "--plan"])
                self.assertEqual(2, bad.exit_code)

    @patch.object(BuildSafety, "embedded_mongo_processes")
    @patch.object(BuildSafety.os, "kill")
    def test_cleanup_orphaned_embedmongo_stops_only_orphans(self, kill_mock, inventory_mock):
        orphan = EmbeddedMongoProcess(101, Path("/tmp/.embedmongo/mongod"), (), 1)
        owned = EmbeddedMongoProcess(202, Path("/tmp/.embedmongo/mongod"), (), 9999)
        inventory_mock.side_effect = [[orphan, owned], [owned]]

        with patch.object(mt, "embedded_mongo_processes", return_value=[orphan, owned]):
            stopped = mt.cleanup_orphaned_embedmongo(printer=lambda _: None)

        self.assertEqual(1, stopped)
        kill_mock.assert_called_once_with(101, signal.SIGTERM)

    def test_an_orphan_that_does_not_stop_is_named_and_not_counted(self):
        orphan = EmbeddedMongoProcess(101, Path("/tmp/.embedmongo/mongod"), (), 1)
        said = []
        with patch.object(mt, "embedded_mongo_processes", return_value=[orphan]), \
                patch.object(mt, "stop_embedded_mongo_processes", return_value=[orphan]):
            self.assertEqual(0, mt.cleanup_orphaned_embedmongo(printer=said.append))
        self.assertIn("Embedded Mongo did not stop: PID 101", said[-1])


class MutationRunTest(unittest.TestCase):
    """What a run hands to the tools it starts, and what it concludes from what they leave behind."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        self.said = []

    def plan(self, kind="typescript", **overrides):
        java = kind == "java"
        return mt.MutationPlan(**{
            "repo_name": "example", "repo_path": self.home, "kind": kind, "tool": "pit" if java else "stryker",
            "revision": "abcd1234", "short_sha": "abcd1234", "targets": ("org.example.Answer" if java else "src/a.ts",),
            "modules": (), "report_dir": self.home / "report", "threads": 1,
            "ts_runner": None if java else "vitest",
            "command": ("./mvnw", "process-test-classes") if java else ("npx", "stryker", "run"), **overrides})

    def run_plan(self, plan, report=None, exit_code=0, environment=None):
        """Run a plan whose commands succeed; Stryker leaves the given report. Returns the code and the calls."""
        calls = []

        def archive(_repo, _revision, scratch):
            self.scratch = scratch
            (scratch / "pom.xml").write_text("<project/>")

        def command(arguments, cwd=None, env=None, **_options):
            calls.append((list(arguments), env))
            if arguments[:2] == ["npx", "stryker"] and report is not None:
                target = Path(cwd) / "reports/mutation/mutation.json"
                target.parent.mkdir(parents=True)
                target.write_text(json.dumps(report), encoding="utf-8")
            return subprocess.CompletedProcess(arguments, exit_code if arguments[0] != "npm" else 0)

        context = InvocationContext(environment={"HOME": str(self.home), **(environment or {})})
        with use_context(context), patch.object(mt, "archive_commit", archive), \
                patch.object(mt.subprocess, "run", side_effect=command):
            code = mt.run_mutation(plan, printer=self.said.append)
        return code, calls

    @staticmethod
    def stryker_report(*statuses):
        return {"files": {"src/a.ts": {"mutants": [{"status": status} for status in statuses]}}}

    def test_a_run_that_tests_no_mutant_is_inconclusive(self):
        code, _ = self.run_plan(self.plan(), self.stryker_report("Ignored", "CompileError", "RuntimeError"))
        self.assertEqual(1, code)
        self.assertTrue(any("No mutant was tested" in line and "3 did not compile" in line for line in self.said))

    def test_a_run_that_writes_no_report_is_inconclusive_even_beside_an_earlier_one(self):
        earlier = self.home / "report" / "mutation" / "mutation.json"
        earlier.parent.mkdir(parents=True)
        earlier.write_text(json.dumps(self.stryker_report("Killed")), encoding="utf-8")
        code, _ = self.run_plan(self.plan())
        self.assertEqual(1, code)
        self.assertTrue(any("wrote no mutation report" in line for line in self.said))
        self.assertFalse(any("score=" in line for line in self.said))

    def test_a_failed_run_keeps_its_own_exit_code(self):
        self.assertEqual(3, self.run_plan(self.plan(), exit_code=3)[0])

    def test_every_command_gets_the_invocation_s_environment_and_npm_the_shared_cache(self):
        _, calls = self.run_plan(self.plan(), self.stryker_report("Killed"), environment={"CEDAR_MARK": "here"})
        self.assertEqual(["npm", "npm", "npx"], [arguments[0] for arguments, _ in calls])
        for arguments, environment in calls:
            self.assertEqual("here", environment["CEDAR_MARK"], arguments)
            self.assertEqual(str(BuildSafety.frontend_npm_cache({"HOME": str(self.home)}, self.scratch)),
                             environment["npm_config_cache"])
        _, calls = self.run_plan(self.plan("java"), environment={"CEDAR_MARK": "here"})
        self.assertEqual("here", calls[0][1]["CEDAR_MARK"])

    def test_the_scratch_copy_is_removed_when_the_mongo_inventory_cannot_be_read(self):
        with patch.object(mt, "cleanup_orphaned_embedmongo", side_effect=BuildSafety.BuildSafetyError("ps failed")):
            code, _ = self.run_plan(self.plan("java"))
        self.assertEqual(1, code)
        self.assertIn("ps failed", self.said)
        self.assertFalse(self.scratch.exists())

    def test_an_archive_that_fails_says_what_git_said(self):
        subprocess.run(["git", "init", "-q", str(self.home / "repo")], check=True)
        (self.home / "scratch").mkdir()
        with self.assertRaisesRegex(RuntimeError, "(?s)Failed to archive repo@absent.*absent"):
            mt.archive_commit(self.home / "repo", "absent", self.home / "scratch")

    def test_a_property_that_xml_reserves_reaches_pit_unchanged(self):
        surefire = mt.SurefireConfig(jvm_args=("-Dcedar.query=a&b<c>",), env_vars={"CEDAR_URL": "http://x/?a=1&b=<2>"})
        configuration = ET.fromstring(mt.render_pit_plugin_xml(
            self.plan("java", surefire=surefire, targets=("org.example.Pair<A&B>",)))).find("configuration")
        self.assertEqual("-Dcedar.query=a&b<c>", configuration.findtext("jvmArgs/value"))
        self.assertEqual("http://x/?a=1&b=<2>", configuration.findtext("environmentVariables/CEDAR_URL"))
        self.assertEqual("org.example.Pair<A&B>", configuration.findtext("targetClasses/param"))

    def test_a_jest_repository_without_a_configuration_file_is_refused_by_name(self):
        with self.assertRaisesRegex(ValueError, "example has no jest.config.js or jest.config.cjs"):
            mt.write_stryker_scratch_configs(self.home, self.plan(ts_runner="jest"))
        (self.home / "jest.config.cjs").write_text("module.exports = {};\n", encoding="utf-8")
        mt.write_stryker_scratch_configs(self.home, self.plan(ts_runner="jest"))
        self.assertIn("require('./jest.config.cjs')", (self.home / "jest.stryker.config.js").read_text())
