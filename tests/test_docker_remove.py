"""The docker remove commands report what the worker returned."""
import pytest
from typer.testing import CliRunner

from org.metadatacenter import docker_remove

REMOVALS = ("containers", "images", "volumes", "network")


@pytest.fixture
def worker(monkeypatch):
    """Each removal records its name and returns the code the test gave it."""
    called, codes = [], {}
    for name in REMOVALS:
        def remove(name=name):
            called.append(name)
            return codes.get(name, 0)
        monkeypatch.setattr(docker_remove.DockerWorker, f"remove_{name}", staticmethod(remove))
    return called, codes


@pytest.mark.parametrize("name", REMOVALS)
@pytest.mark.parametrize("code", (0, 7))
def test_one_removal_exits_with_the_code_it_returned(worker, name, code):
    called, codes = worker
    codes[name] = code
    result = CliRunner().invoke(docker_remove.app, [name])
    assert (result.exit_code, called) == (code, [name])


def test_removing_everything_tries_each_and_reports_the_first_failure(worker):
    called, codes = worker
    codes.update(images=5, volumes=6)
    result = CliRunner().invoke(docker_remove.app, ["all"])
    assert result.exit_code == 5
    assert called == list(REMOVALS)
