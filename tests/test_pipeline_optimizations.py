"""Targeted unit tests for release pipeline concurrency, polling, diff-aware contracts, and dedup."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from org.metadatacenter import github_ci, reactor_tasks
from org.metadatacenter.npm_release_support.definitions import PACKAGES
from org.metadatacenter.npm_release_support.errors import NpmReleaseError
from org.metadatacenter.npm_release_support.route import NpmReleaseRoute
from org.metadatacenter.npm_release_support.state import NpmReleaseState
from org.metadatacenter.release_support.development import DevelopmentVerifier
from org.metadatacenter.release_support.errors import RetryableReleaseError
from org.metadatacenter.release_support.validation import ReleaseBuildValidator
from org.metadatacenter.train_support import contracts, status as train_status
from org.metadatacenter.util.InvocationContext import (
    default_local_ci_parallel,
    host_release_concurrency,
)


def _ok(payload) -> subprocess.CompletedProcess:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.CompletedProcess(["gh"], 0, text, "")


def _err(stderr: str, code: int = 1) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["gh"], code, "", stderr)


class ConcurrencyScalingTest(unittest.TestCase):
    def test_host_release_concurrency_scales_on_cpu_and_ram(self):
        self.assertEqual(
            {"jobs": 2, "workers": 4, "mavenThreads": 4, "remoteJobs": 4},
            host_release_concurrency(cpus=4, memory_gib=16),
        )
        self.assertEqual(
            {"jobs": 3, "workers": 8, "mavenThreads": 6, "remoteJobs": 6},
            host_release_concurrency(cpus=8, memory_gib=32),
        )
        self.assertEqual(
            {"jobs": 4, "workers": 12, "mavenThreads": 10, "remoteJobs": 8},
            host_release_concurrency(cpus=18, memory_gib=64),
        )
        self.assertEqual(
            {"jobs": 6, "workers": 16, "mavenThreads": 16, "remoteJobs": 12},
            host_release_concurrency(cpus=36, memory_gib=256),
        )
        # RAM cap prevents oversubscribing a high-core, low-memory machine.
        self.assertEqual(
            {"jobs": 2, "workers": 4, "mavenThreads": 4, "remoteJobs": 4},
            host_release_concurrency(cpus=16, memory_gib=16),
        )

    def test_default_local_ci_parallel_scales(self):
        self.assertEqual(4, default_local_ci_parallel(cpus=8, memory_gib=32))
        self.assertEqual(6, default_local_ci_parallel(cpus=18, memory_gib=64))
        self.assertEqual(8, default_local_ci_parallel(cpus=32, memory_gib=128))


class GithubJobsPaginationTest(unittest.TestCase):
    def test_http_500_is_treated_as_transient(self):
        self.assertIn(500, github_ci.TRANSIENT_HTTP_CODES)
        self.assertTrue(github_ci._transient_error("gh: HTTP 500 Internal Server Error"))

    def test_fetch_run_jobs_falls_back_from_30_to_10_on_502_and_paginates(self):
        seen: list[str] = []

        def fake_runner(cmd, **_kwargs):
            route = cmd[2]
            seen.append(route)
            if "per_page=30" in route:
                return _err("gh: Server Error (HTTP 502)")
            if "per_page=10&page=1" in route:
                return _ok({"total_count": 12, "jobs": [{"id": i} for i in range(10)]})
            if "per_page=10&page=2" in route:
                return _ok({"total_count": 12, "jobs": [{"id": i} for i in range(10, 12)]})
            raise AssertionError(f"unexpected route {route}")

        jobs = github_ci.fetch_run_jobs(
            "cedar-development",
            48184436708,
            attempt=2,
            runner=fake_runner,
            sleeper=lambda _s: None,
            delays=(0,),
        )
        self.assertEqual(12, len(jobs))
        self.assertTrue(any("/attempts/2/jobs?per_page=30&page=1" in r for r in seen))
        self.assertTrue(any("/attempts/2/jobs?per_page=10&page=2" in r for r in seen))

    def test_newest_commit_status_retries_transient_500_and_paginates(self):
        calls = {"p1": 0}

        def fake_runner(cmd, **_kwargs):
            route = cmd[2]
            if "page=2" in route:
                return _ok([{"context": "cedar/local-ci", "state": "success", "updated_at": "2026-12-09T02:00:00Z"}])
            calls["p1"] += 1
            if calls["p1"] == 1:
                return _err("HTTP 500")
            return _ok([{"context": "other", "state": "success", "updated_at": "2026-12-09T01:00:00Z"}] * 100)

        newest, reason = github_ci.newest_commit_status(
            "cedar-workspace", "a" * 40, "cedar/local-ci",
            runner=fake_runner, sleeper=lambda _s: None, delays=(0,),
        )
        self.assertEqual("", reason)
        self.assertEqual("success", newest["state"])


class DiffAwareContractsTest(unittest.TestCase):
    def _workflow_content(self) -> str:
        raw = "jobs:\n  consumer:\n    strategy:\n      matrix:\n        include:\n          - repo: cedar-workspace\n"
        return base64.b64encode(raw.encode()).decode()

    def _run_verdict(self, files_payload):
        def fake_runner(cmd, **_kwargs):
            route = cmd[2]
            if route == "repos/metadatacenter/cedar-design-tokens/commits/develop":
                return _ok({"sha": "1" * 40})
            if route.startswith("repos/metadatacenter/cedar-design-tokens/contents/.github/workflows/"):
                return _ok({"content": self._workflow_content()})
            if route.startswith("repos/metadatacenter/cedar-design-tokens/actions/workflows/"):
                return _ok({"workflow_runs": [{
                    "head_sha": "1" * 40, "event": "push", "status": "completed",
                    "conclusion": "success", "created_at": "2026-12-08T10:00:00Z",
                    "html_url": "https://github.com/example/1",
                }]})
            if route == "repos/metadatacenter/cedar-workspace/commits/develop":
                return _ok({"sha": "2" * 40, "commit": {"committer": {"date": "2026-12-08T12:00:00Z"}}})
            if route.startswith("repos/metadatacenter/cedar-workspace/actions/runs"):
                return _ok({"workflow_runs": [{"event": "push", "created_at": "2026-12-08T12:00:00Z"}]})
            if route.startswith("repos/metadatacenter/cedar-workspace/commits?sha=develop"):
                return _ok([{"sha": "2" * 40}])
            if route == f"repos/metadatacenter/cedar-workspace/commits/{'2' * 40}":
                return _ok({"files": files_payload})
            raise AssertionError(f"unexpected {route}")

        return contracts.contract_verdict("cedar-design-tokens", "consumers.yml", runner=fake_runner, environment={})

    def test_version_only_bump_without_token_change_stays_green(self):
        verdict = self._run_verdict([
            {"filename": "package.json", "patch": '@@ -1,2 +1,2 @@\n-  "version": "3.0.2-SNAPSHOT",\n+  "version": "3.0.3-SNAPSHOT",'},
            {"filename": "CHANGELOG.md", "patch": "@@ -1 +1 @@\n+notes"},
        ])
        self.assertEqual("green", verdict.state)

    def test_token_version_bump_marks_stale(self):
        verdict = self._run_verdict([
            {"filename": "package.json", "patch": '@@ -1,2 +1,2 @@\n-  "@org.metadatacenter/cedar-design-tokens": "0.1.0",\n+  "@org.metadatacenter/cedar-design-tokens": "0.2.0",'},
        ])
        self.assertEqual("stale", verdict.state)

    def test_source_file_change_marks_stale(self):
        verdict = self._run_verdict([{"filename": "src/app/app.component.scss", "patch": "+.a{}"}])
        self.assertEqual("stale", verdict.state)

    def test_lockfile_dev_pin_name_and_inner_version_only_stay_green(self):
        cee_load_trace = (
            "src/app/modules/shared/components/cedar-embeddable-metadata-editor/"
            "cedar-embeddable-metadata-editor.component.ts"
        )
        verdict = self._run_verdict([
            {
                "filename": "package-lock.json",
                "patch": (
                    '@@ -10,5 +10,6 @@\n'
                    '+      "name": "@org.metadatacenter/cedar-model-typescript-library",\n'
                    '-      "version": "1.0.35",\n'
                    '+      "version": "1.0.35-dev.20261209.abcdef1",\n'
                    '-      "license": "Apache-2.0",\n'
                    '+      "license": "BSD-2-Clause",'
                ),
            },
            {
                "filename": cee_load_trace,
                "patch": (
                    "@@ -42,1 +42,1 @@\n"
                    "-  private static INNER_VERSION = '2026-12-09 06:00 abc1234';\n"
                    "+  private static INNER_VERSION = '2026-12-09 07:00 def5678';"
                ),
            },
        ])
        self.assertEqual("green", verdict.state)

        edited = self._run_verdict([
            {
                "filename": cee_load_trace,
                "patch": "@@ -42,1 +42,1 @@\n-  foo = 1;\n+  foo = 2;",
            },
        ])
        self.assertEqual("stale", edited.state)


class TrainStatusWatchRetryTest(unittest.TestCase):
    def test_watch_survives_transient_poll_error_and_finishes(self):
        running = {"status": "in_progress", "conclusion": None, "url": "https://example/run/1", "jobs": []}
        done = {"status": "completed", "conclusion": "success", "url": "https://example/run/1", "jobs": []}
        seq = [running, ValueError("HTTP 502"), done]

        def poll(_run_id):
            item = seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with patch("org.metadatacenter.train_support.workflow._workflow_run", return_value={"databaseId": 1, "url": "https://example/run/1"}), \
             patch("org.metadatacenter.train_support.workflow._workflow_progress", side_effect=poll), \
             patch("org.metadatacenter.train_support.workflow._stage_records", return_value=[]), \
             patch("org.metadatacenter.train_support.status._render_stage_records"), \
             patch("org.metadatacenter.train_support.status._render_recovery", return_value=True), \
             patch("org.metadatacenter.train_support.status._render_releasability"), \
             patch("org.metadatacenter.train_support.status.time.sleep"):
            code = train_status.status("3.0.2-dev.20261208.1200", watch=True)
        self.assertEqual(0, code)

    def test_watch_returns_nonzero_when_poll_errors_exhaust_budget(self):
        with patch("org.metadatacenter.train_support.workflow._workflow_run", return_value={"databaseId": 1, "url": "https://example/run/1"}), \
             patch("org.metadatacenter.train_support.workflow._workflow_progress", side_effect=ValueError("HTTP 502")), \
             patch("org.metadatacenter.train_support.workflow._stage_records", return_value=[]), \
             patch("org.metadatacenter.train_support.status._render_stage_records"), \
             patch("org.metadatacenter.train_support.status._render_recovery", return_value=False), \
             patch("org.metadatacenter.train_support.status.time.sleep"):
            code = train_status.status("3.0.2-dev.20261208.1200", watch=True)
        self.assertEqual(1, code)


class NpmReleaseGuardsAndParallelTest(unittest.TestCase):
    def test_check_staged_rejects_embedded_package_metadata_in_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = home / "cedar-embeddable-designer"
            stage = repo / "dist-npm" / "cedar-embeddable-designer"
            stage.mkdir(parents=True)
            (repo / "README.md").write_text("# CED\n", encoding="utf-8")
            (stage / "README.md").write_text("# CED\n", encoding="utf-8")
            (stage / "package.json").write_text(
                json.dumps({"name": "cedar-embeddable-designer", "version": "1.0.4"}),
                encoding="utf-8",
            )
            (stage / "cedar-embeddable-designer.js").write_text(
                'const leaked = {"devDependencies": {"eslint": "1"}};',
                encoding="utf-8",
            )
            route = NpmReleaseRoute(home, object(), NpmReleaseState(home / "state"))
            with self.assertRaisesRegex(NpmReleaseError, "embedded package metadata"):
                route._check_staged(PACKAGES["ced"], {"version": "1.0.4"})

    def test_cee_main_build_and_development_check_do_not_run_visual_suite(self):
        self.assertNotIn(("npm", "run", "test:package"), PACKAGES["cee"].main_build)
        self.assertIn(("npm", "--prefix", "visual", "run", "bundle"), PACKAGES["cee"].main_build)
        self.assertIn(("npm", "run", "package:npm:prebuilt"), PACKAGES["cee"].main_build)
        self.assertNotIn(("npm", "run", "test:ci"), PACKAGES["cee"].development_check)

    def test_reactor_tasks_cover_cevcd_and_template_designer(self):
        self.assertIn("dist", reactor_tasks.definitions(Path("/x/cedar-embeddable-value-constraint-designer")))
        self.assertIn(
            "npm run prepare:components",
            reactor_tasks.definitions(Path("/x/cedar-template-designer")),
        )

    def test_parallel_drive_runs_cee_ced_cevcd_concurrently_after_model_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = NpmReleaseState(root / "state")
            run = {
                "id": "r1",
                "packages": [
                    {"package": "model", "version": "1.0.1", "completed": [], "evidence": {}},
                    {"package": "cee", "version": "2.0.1", "completed": [], "evidence": {}},
                    {"package": "ced", "version": "1.0.1", "completed": [], "evidence": {}},
                ],
                "completed": [],
                "evidence": {},
            }
            state.start(run)
            route = NpmReleaseRoute(root, object(), state, reporter=lambda _m: None)
            model_verified = threading.Event()
            barrier = threading.Barrier(2)
            events: list[tuple[str, str]] = []
            events_lock = threading.Lock()

            def stub(stage_name):
                def _fn(definition, record, _run):
                    with events_lock:
                        events.append((definition.id, stage_name))
                    if definition.id == "model" and stage_name == "verify":
                        model_verified.set()
                    if definition.id in ("cee", "ced") and stage_name == "prepare":
                        assert model_verified.is_set(), "downstream started before model verified"
                        barrier.wait(timeout=5)
                    return {}
                return _fn

            from org.metadatacenter.npm_release_support.route import PACKAGE_STAGES
            for st in PACKAGE_STAGES:
                setattr(route, "_" + st.replace("-", "_"), stub(st))
            route._baselines = lambda _run: {"changed": False}
            finished = route.drive(run)
            self.assertEqual("released", finished["conclusion"])


class MechanicalDevBumpTest(unittest.TestCase):
    def test_mechanical_path_classifier_and_retryable_probe_error(self):
        self.assertTrue(DevelopmentVerifier._is_mechanical_version_path("pom.xml"))
        self.assertTrue(DevelopmentVerifier._is_mechanical_version_path("cedar-openview-src/package-lock.json"))
        self.assertFalse(DevelopmentVerifier._is_mechanical_version_path("cedar-openview-dist/main.js"))
        self.assertFalse(DevelopmentVerifier._is_mechanical_version_path("src/main/java/Foo.java"))
        self.assertFalse(DevelopmentVerifier._is_mechanical_version_path(
            "cedar-artifact-server-application/src/main/resources/assets/swagger-api/swagger.json"
        ))
        self.assertTrue(DevelopmentVerifier._is_openapi_version_path(
            "cedar-artifact-server-application/src/main/resources/assets/swagger-api/swagger.json"
        ))
        self.assertTrue(DevelopmentVerifier._is_openapi_version_path(
            "cedar-artifact-server-application/src/main/resources/assets/swagger-api/swagger.yaml"
        ))
        self.assertTrue(issubclass(RetryableReleaseError, Exception))

    def test_registry_delays_extend_past_six_minutes(self):
        from org.metadatacenter.npm_release_support.route import REGISTRY_DELAYS
        self.assertEqual((2, 3, 5, 5), REGISTRY_DELAYS[:4])
        self.assertGreaterEqual(sum(REGISTRY_DELAYS), 360)

    def test_openapi_version_only_diff_passes_and_api_change_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            repo_dir = workspace / "cedar-artifact-server"
            swagger_dir = repo_dir / "cedar-artifact-server-application/src/main/resources/assets/swagger-api"
            swagger_dir.mkdir(parents=True)
            subprocess.run(["git", "-C", str(repo_dir), "init", "-q", "-b", "develop"], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "ci@example.org"], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "CI"], check=True)

            json_file = swagger_dir / "swagger.json"
            yaml_file = swagger_dir / "swagger.yaml"
            pom_file = repo_dir / "pom.xml"
            pom_file.write_text("<project><version>3.0.3-SNAPSHOT</version></project>\n", encoding="utf-8")
            json_file.write_text(
                '{\n  "openapi": "3.0.1",\n  "info": {\n    "title": "API",\n    "version": "3.0.3-SNAPSHOT"\n  },\n  "paths": {"/": {}}\n}\n',
                encoding="utf-8",
            )
            yaml_file.write_text(
                'openapi: 3.0.1\ninfo:\n  title: API\n  version: 3.0.3-SNAPSHOT\npaths:\n  /:\n    get: {}\n',
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "Base"], check=True)
            base_sha = subprocess.run(
                ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
                text=True, capture_output=True, check=True,
            ).stdout.strip()

            pom_file.write_text("<project><version>3.0.4-SNAPSHOT</version></project>\n", encoding="utf-8")
            json_file.write_text(
                '{\n  "openapi": "3.0.1",\n  "info": {\n    "title": "API",\n    "version": "3.0.4-SNAPSHOT"\n  },\n  "paths": {"/": {}}\n}\n',
                encoding="utf-8",
            )
            yaml_file.write_text(
                'openapi: 3.0.1\ninfo:\n  title: API\n  version: 3.0.4-SNAPSHOT\npaths:\n  /:\n    get: {}\n',
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "Version bump"], check=True)

            self.assertTrue(
                DevelopmentVerifier._repository_diff_is_mechanical(
                    workspace, "cedar-artifact-server", base_sha, subprocess.run, {}
                )
            )

            # Mutating paths or schema even alongside version must be rejected as non-mechanical.
            json_file.write_text(
                '{\n  "openapi": "3.0.1",\n  "info": {\n    "title": "API",\n    "version": "3.0.4-SNAPSHOT"\n  },\n  "paths": {"/extra": {}}\n}\n',
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "Path edit"], check=True)
            self.assertFalse(
                DevelopmentVerifier._repository_diff_is_mechanical(
                    workspace, "cedar-artifact-server", base_sha, subprocess.run, {}
                )
            )

    def test_validation_policy_skips_frontend_tests_when_disabled(self):
        policy = ReleaseBuildValidator.policy({
            "buildValidationPolicy": {
                "releaseMavenTests": True,
                "nextDevelopmentMavenTests": False,
                "releaseFrontendTests": False,
                "nextDevelopmentFrontendTests": False,
                "frontendProductionBuilds": True,
            }
        })
        self.assertFalse(policy["releaseFrontendTests"])
        self.assertFalse(policy["nextDevelopmentFrontendTests"])
        self.assertTrue(policy["releaseMavenTests"])


if __name__ == "__main__":
    unittest.main()
