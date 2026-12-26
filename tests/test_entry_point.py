"""What the CLI's root group does around a command: which ones exchange test results."""
from unittest.mock import patch

import pytest
import typer
from typer.testing import CliRunner

import cedar
from org.metadatacenter import git
from org.metadatacenter.util.InvocationContext import InvocationContext, use_context
from org.metadatacenter.util.ModeManager import ModeManager


@pytest.mark.parametrize('arguments, expected', [
    (['build', 'java'], True), (['build', 'this', '--wd', '.'], True), (['ci', 'run', 'cedar-cli'], True),
    (['test', 'e2e'], True), (['test', 'frontends'], True), (['test', 'cee-demos'], True),
    (['build'], False), (['build', '--help'], False), (['test', 'e2e', '--help'], False),
    (['git', 'status'], False), (['ci', 'coverage'], False), ([], False)])
def test_only_commands_that_leave_results_exchange_them(arguments, expected):
    assert cedar.leaves_results(arguments) is expected


@pytest.fixture
def exchanges():
    with patch.object(ModeManager, 'bootstrap'), \
         patch.object(cedar.InvocationGroup, 'exchange_results') as exchange:
        yield exchange


@pytest.mark.parametrize('arguments, code', [
    (['build', '--help'], 0), (['build', 'java', '--help'], 0), (['build', 'nosuch'], 2),
    (['test', 'e2e', '--bogus'], 2)])
def test_a_command_line_that_runs_nothing_exchanges_nothing(exchanges, arguments, code):
    result = CliRunner().invoke(cedar.app, arguments)
    assert result.exit_code == code, result.output
    exchanges.assert_not_called()


@pytest.mark.parametrize('failure', [None, typer.Exit(1), RuntimeError('broken')])
def test_a_command_that_ran_exchanges_its_results_whether_or_not_it_passed(exchanges, failure):
    with patch('typer.core.TyperGroup.invoke', side_effect=failure):
        CliRunner().invoke(cedar.app, ['build', 'java'])
    exchanges.assert_called_once_with()


def test_results_are_kept_when_no_estate_is_known():
    with use_context(InvocationContext(environment={})), \
         patch('org.metadatacenter.test_history_sync.enqueue_sync') as enqueue:
        cedar.InvocationGroup.exchange_results()
    enqueue.assert_not_called()


def test_pull_and_fetch_are_separate_commands():
    with patch.object(git.git_worker, 'pull', return_value=None) as pull, \
         patch.object(git.git_worker, 'fetch', return_value=None) as fetch:
        git.pull()
        assert (pull.call_count, fetch.call_count) == (1, 0)
        git.fetch()
        assert (pull.call_count, fetch.call_count) == (1, 1)
