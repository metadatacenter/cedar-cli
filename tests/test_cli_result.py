import subprocess

import pytest
import typer

from org.metadatacenter.util.CliResult import exit_on_failure


@pytest.mark.parametrize('result', [None, 0, True, [], 'text', subprocess.CompletedProcess([], 0)])
def test_a_success_is_returned_to_the_command(result):
    assert exit_on_failure(result) is result


@pytest.mark.parametrize('result, code', [
    (3, 3), (False, 1), (subprocess.CompletedProcess([], 7), 7), (subprocess.CompletedProcess([], -15), -15)])
def test_a_failure_exits_with_its_own_code(result, code):
    with pytest.raises(typer.Exit) as stopped:
        exit_on_failure(result)
    assert stopped.value.exit_code == code
