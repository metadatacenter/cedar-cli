import io
import subprocess

import pytest
from rich.console import Console
import typer

from org.metadatacenter.util.CliResult import exit_on_failure, exit_on_mode_error
from org.metadatacenter.util.ModeManager import ModeError


@pytest.mark.parametrize('result', [None, 0, True, [], 'text', subprocess.CompletedProcess([], 0)])
def test_a_success_is_returned_to_the_command(result):
    assert exit_on_failure(result) is result


@pytest.mark.parametrize('result, code', [
    (3, 3), (False, 1), (subprocess.CompletedProcess([], 7), 7), (subprocess.CompletedProcess([], -15), -15)])
def test_a_failure_exits_with_its_own_code(result, code):
    with pytest.raises(typer.Exit) as stopped:
        exit_on_failure(result)
    assert stopped.value.exit_code == code


def test_a_mode_error_is_printed_whole_and_exits_1():
    console = Console(file=io.StringIO(), width=200)
    with pytest.raises(typer.Exit) as stopped, exit_on_mode_error(console):
        raise ModeError('no profile in /work/[red]/cedar')
    assert stopped.value.exit_code == 1
    assert console.file.getvalue() == 'no profile in /work/[red]/cedar\n'


def test_only_the_named_errors_are_answered():
    console = Console(file=io.StringIO())
    with pytest.raises(typer.Exit), exit_on_mode_error(console, OSError):
        raise OSError('disk full')
    with pytest.raises(OSError), exit_on_mode_error(console):
        raise OSError('disk full')
    with exit_on_mode_error(console):
        pass
