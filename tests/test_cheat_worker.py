from pathlib import Path
import shlex

import pytest

from org.metadatacenter.worker import CheatWorker as module


@pytest.mark.parametrize('platform, opener', [('darwin', 'open'), ('linux', 'xdg-open')])
def test_the_cheatsheet_opens_with_the_platform_s_own_command(monkeypatch, platform, opener):
    ran = []
    monkeypatch.setattr(module.sys, 'platform', platform)
    monkeypatch.setattr(module.Worker, 'execute_generic_shell_commands',
                        staticmethod(lambda commands, **_options: ran.extend(commands) or 0))
    assert module.CheatWorker.cheat() == 0
    (command,) = ran
    program, path = shlex.split(command)
    assert program == opener
    assert Path(path).is_file()


def test_a_path_with_a_space_stays_one_argument(monkeypatch):
    ran = []
    monkeypatch.setattr(module.Util, 'get_asset_file_path', lambda _parts: '/my work/cedar-cli.pdf')
    monkeypatch.setattr(module.Worker, 'execute_generic_shell_commands',
                        staticmethod(lambda commands, **_options: ran.extend(commands) or 0))
    module.CheatWorker.cheat()
    assert shlex.split(ran[0])[1] == '/my work/cedar-cli.pdf'
