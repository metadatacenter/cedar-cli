"""Finding the estate and the CLI's own files, and keeping one invocation's environment to itself."""
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from org.metadatacenter import check
from org.metadatacenter.util.InvocationContext import InvocationContext, use_context
from org.metadatacenter.util.Util import Util


def test_an_inferred_home_is_returned_and_recorded(tmp_path):
    (tmp_path / 'cedar-development').mkdir()
    module = tmp_path / 'cedar-cli/org/metadatacenter/util/Util.py'
    with use_context(InvocationContext(environment={})) as context, \
         patch('org.metadatacenter.util.Util.__file__', str(module)):
        assert Util.check_cedar_home() == str(tmp_path.resolve())
        assert context.environment == {'CEDAR_HOME': str(tmp_path.resolve())}


def test_a_home_that_cannot_be_inferred_stops_the_command(tmp_path):
    with use_context(InvocationContext(environment={})), \
         patch('org.metadatacenter.util.Util.__file__', str(tmp_path / 'a/b/c/d/Util.py')), \
         pytest.raises(SystemExit):
        Util.check_cedar_home()


def test_the_infrastructure_check_infers_an_unset_home(tmp_path):
    with use_context(InvocationContext(environment={})), \
         patch.object(Util, 'check_cedar_home', return_value=str(tmp_path)), \
         patch('org.metadatacenter.infrastructure_pins.working_tree', return_value=[]) as working_tree:
        result = CliRunner().invoke(check.app, ['infrastructure'])
    assert result.exit_code == 0, result.output
    working_tree.assert_called_once_with(Path(tmp_path))


def test_the_state_directory_may_appear_while_it_is_being_created(tmp_path):
    """Two commands started together both find it absent."""
    with patch.dict('os.environ', {'HOME': str(tmp_path)}), \
         patch('org.metadatacenter.util.Util.os.path.exists', return_value=False):
        for _ in range(2):
            assert Util.get_cedar_file('record') == str(tmp_path / '.cedar/record')
    assert (tmp_path / '.cedar').is_dir()
