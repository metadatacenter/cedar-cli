"""The train preflight's checks for what Docker verification, the train's last job, reads.

Two 3.0.7 trains failed in that job about an hour in, on things knowable before dispatch: a
terminology fixture the server's store schema had outgrown, and the MCP build beside the stack.
"""
import json
import os
import tempfile
import textwrap
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from org.metadatacenter.train_support import preflight
from org.metadatacenter.util.BuildTrain import BuildTrain
from org.metadatacenter.util.Util import Util

REST_HEAD = "a" * 40


def write_tool(home, relative, body):
    """A stand-in for one cedar-development tool, run by the preflight as the real one is."""
    tool = Path(home) / "cedar-development" / relative
    tool.parent.mkdir(parents=True, exist_ok=True)
    tool.write_text("import sys\n" + textwrap.dedent(body), encoding="utf-8")
    return tool


class TerminologyFixturePreflightTest(unittest.TestCase):
    relative = "ops/terminology/terminology_fixture.py"

    def test_an_archive_its_installer_accepts_passes(self):
        with tempfile.TemporaryDirectory() as home, patch.object(Util, "cedar_home", home):
            write_tool(home, self.relative, """
                assert sys.argv[1:] == ['verify'], sys.argv
                print('OK terminology fixture cedar-term-fixture.tar.gz matches its recorded SHA-256')
            """)
            preflight._terminology_fixture_preflight()

    def test_an_archive_its_installer_refuses_is_refused_with_the_fix(self):
        with tempfile.TemporaryDirectory() as home, patch.object(Util, "cedar_home", home):
            write_tool(home, self.relative, """
                sys.exit('cedar-term-fixture.tar.gz has SHA-256 1111, expected 2222')
            """)
            with self.assertRaises(ValueError) as refused:
                preflight._terminology_fixture_preflight()
        message = str(refused.exception)
        self.assertIn("Docker verification would refuse the fresh-stack terminology fixture", message)
        self.assertIn("has SHA-256 1111, expected 2222", message)
        self.assertIn("terminology_fixture.py build and record the digest it prints", message)

    def test_a_missing_tool_is_refused(self):
        with tempfile.TemporaryDirectory() as home, patch.object(Util, "cedar_home", home):
            with self.assertRaisesRegex(ValueError, "terminology fixture tool is missing"):
                preflight._terminology_fixture_preflight()


class McpSourcesPreflightTest(unittest.TestCase):
    relative = "ops/build/docker_acceptance.py"

    def test_every_head_the_probe_reports_is_returned(self):
        with tempfile.TemporaryDirectory() as home, patch.object(Util, "cedar_home", home):
            write_tool(home, self.relative, f"""
                assert sys.argv[1:] == ['probe-smoke-sources'], sys.argv
                print('OK cedar-artifact-rest-mcp main {REST_HEAD}')
                print('OK cedar-cee-mcp main {"b" * 40}')
            """)
            heads = preflight._mcp_sources_preflight()
        self.assertEqual({"cedar-artifact-rest-mcp": REST_HEAD, "cedar-cee-mcp": "b" * 40}, heads)

    def test_the_probe_runs_without_the_operator_s_credentials(self):
        # The runner clones anonymously, so a probe holding a token would answer another question.
        with (
            tempfile.TemporaryDirectory() as home,
            patch.object(Util, "cedar_home", home),
            patch.dict(os.environ, {"GH_TOKEN": "secret", "GIT_ASKPASS": "/bin/askpass"}),
            patch.object(preflight, "invocation_environment",
                         return_value={"GH_TOKEN": "secret", "GIT_ASKPASS": "/bin/askpass"}),
            patch.object(preflight.subprocess, "run", return_value=SimpleNamespace(
                returncode=0, stdout=f"OK cedar-artifact-rest-mcp main {REST_HEAD}\n", stderr="")) as run,
        ):
            write_tool(home, self.relative, "")
            preflight._mcp_sources_preflight()
        environment = run.call_args.kwargs["env"]
        self.assertNotIn("GH_TOKEN", environment)
        self.assertNotIn("GIT_ASKPASS", environment)
        self.assertEqual("0", environment["GIT_TERMINAL_PROMPT"])

    def test_an_unreadable_repository_is_refused_with_the_fix(self):
        with tempfile.TemporaryDirectory() as home, patch.object(Util, "cedar_home", home):
            write_tool(home, self.relative, """
                sys.exit('ERROR: Docker verification clones every MCP server anonymously at main, '
                         'and cedar-cee-mcp is not readable without credentials')
            """)
            with self.assertRaises(ValueError) as refused:
                preflight._mcp_sources_preflight()
        message = str(refused.exception)
        self.assertTrue(message.startswith("Docker verification clones every MCP server"), message)
        self.assertIn("cedar-cee-mcp is not readable without credentials", message)
        self.assertIn("Make each repository public with a main branch", message)

    def test_a_probe_that_omits_the_built_server_is_refused(self):
        with tempfile.TemporaryDirectory() as home, patch.object(Util, "cedar_home", home):
            write_tool(home, self.relative, f"print('OK cedar-cee-mcp main {'b' * 40}')\n")
            with self.assertRaisesRegex(ValueError, "did not report cedar-artifact-rest-mcp"):
                preflight._mcp_sources_preflight()


def actions(*runs):
    """A `gh api` runner answering one commit's Actions runs."""
    def run(args, **_kwargs):
        assert args[:2] == ["gh", "api"] and f"head_sha={REST_HEAD}" in args[2], args
        return SimpleNamespace(returncode=0, stdout=json.dumps({"workflow_runs": list(runs)}), stderr="")
    return run


def ci_run(**fields):
    return dict({"name": "CI", "head_sha": REST_HEAD, "head_branch": "main", "event": "push",
                 "status": "completed", "conclusion": "success",
                 "html_url": "https://github.example/runs/7"}, **fields)


class McpCiPreflightTest(unittest.TestCase):
    heads = {"cedar-artifact-rest-mcp": REST_HEAD}

    def test_green_ci_at_the_built_head_passes(self):
        preflight._mcp_ci_preflight(self.heads, runner=actions(ci_run(), ci_run(name="Dependency graph")))

    def test_red_ci_is_refused_with_the_run_and_the_fix(self):
        # Train 3.0.7-dev.20261213.0819 failed building this jar on a Central transfer, and the
        # head's own CI had failed the same way two days earlier.
        with self.assertRaises(ValueError) as refused:
            preflight._mcp_ci_preflight(self.heads, runner=actions(ci_run(conclusion="failure")))
        message = str(refused.exception)
        self.assertIn("Docker verification builds cedar-artifact-rest-mcp main aaaaaaaa, whose CI is red", message)
        self.assertIn("CI concluded failure (https://github.example/runs/7)", message)
        self.assertIn("rerun the run if its failure was transient", message)

    def test_running_ci_is_refused_until_it_passes(self):
        with self.assertRaisesRegex(ValueError, "whose CI is still running: CI. Dispatch when it passes"):
            preflight._mcp_ci_preflight(self.heads, runner=actions(
                ci_run(status="in_progress", conclusion=None)))

    def test_only_main_s_own_runs_answer(self):
        # A pull request at the same commit says nothing about main.
        with self.assertRaises(ValueError) as refused:
            preflight._mcp_ci_preflight(self.heads, runner=actions(
                ci_run(event="pull_request", head_branch="feature")))
        self.assertIn("no CI run has answered for it", str(refused.exception))
        self.assertIn("gh workflow run ci.yml --repo metadatacenter/cedar-artifact-rest-mcp --ref main",
                      str(refused.exception))

    def test_a_rerun_of_a_cancelled_run_is_what_answers(self):
        preflight._mcp_ci_preflight(self.heads, runner=actions(
            ci_run(), ci_run(conclusion="cancelled")))


class PhaseTest(unittest.TestCase):
    """The fixture check runs with the local checks; the MCP checks run with the remote ones."""

    def run_preflight(self, *, rehearsal=False, **overrides):
        names = ("_local_configuration_preflight", "_component_preflight",
                 "_npm_configuration_preflight", "_packaging_preflight", "_report_wrapper_preflight",
                 "_terminology_fixture_preflight", "_github_preflight", "_smoke_gate_preflight",
                 "_anonymous_source_readability_preflight", "_source_ci_preflight",
                 "_contract_preflight", "_publication_targets_preflight", "_mcp_sources_preflight",
                 "_mcp_ci_preflight", "_ci_env_preflight", "_test_tag_preflight")
        mocks = {}
        with ExitStack() as stack:
            stack.enter_context(patch.object(BuildTrain, "_read", side_effect=ValueError(
                "build-train state does not exist")))
            stack.enter_context(patch.object(preflight, "_configuration_summary",
                                             return_value=(43, "model", "cee", 7, 3)))
            stack.enter_context(patch.object(preflight._survey_component, "_open_work", return_value=[]))
            stack.enter_context(patch.object(preflight._survey_component, "_source_alignment", return_value=[]))
            stack.enter_context(patch.object(preflight._workflow_component, "_active_workflow_runs",
                                             return_value=[]))
            for name in names:
                mocks[name] = stack.enter_context(patch.object(preflight, name, **overrides.get(name, {})))
            mocks["_mcp_sources_preflight"].return_value = overrides.get(
                "_mcp_sources_preflight", {}).get("return_value", {"cedar-artifact-rest-mcp": REST_HEAD})
            try:
                preflight._preflight("3.0.8-dev.20261214.0100", None, rehearsal=rehearsal)
                error = None
            except ValueError as refused:
                error = str(refused)
        return mocks, error

    def test_a_refused_fixture_stops_a_dispatch_before_the_remote_phase(self):
        mocks, error = self.run_preflight(_terminology_fixture_preflight={
            "side_effect": ValueError("Docker verification would refuse the fresh-stack terminology fixture")})
        self.assertIn("would refuse the fresh-stack terminology fixture", error)
        self.assertIn("were not asked", error)
        mocks["_mcp_sources_preflight"].assert_not_called()
        mocks["_mcp_ci_preflight"].assert_not_called()

    def test_a_rehearsal_asks_the_mcp_checks_beside_a_fixture_finding(self):
        mocks, error = self.run_preflight(rehearsal=True, _terminology_fixture_preflight={
            "side_effect": ValueError("Docker verification would refuse the fresh-stack terminology fixture")})
        self.assertIn("would refuse", error)
        mocks["_mcp_sources_preflight"].assert_called_once_with()
        mocks["_mcp_ci_preflight"].assert_called_once_with({"cedar-artifact-rest-mcp": REST_HEAD})

    def test_mcp_ci_is_not_asked_of_servers_the_probe_could_not_read(self):
        mocks, error = self.run_preflight(_mcp_sources_preflight={
            "side_effect": ValueError("Docker verification clones every MCP server anonymously")})
        self.assertIn("clones every MCP server anonymously", error)
        mocks["_mcp_ci_preflight"].assert_not_called()

    def test_every_check_passing_lets_the_train_dispatch(self):
        mocks, error = self.run_preflight()
        self.assertIsNone(error)
        mocks["_terminology_fixture_preflight"].assert_called_once_with()
        mocks["_mcp_ci_preflight"].assert_called_once_with({"cedar-artifact-rest-mcp": REST_HEAD})


if __name__ == "__main__":
    unittest.main()
