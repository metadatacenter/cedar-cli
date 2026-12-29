import io
from types import SimpleNamespace

import pytest
from rich.console import Console
from typer.testing import CliRunner

from org.metadatacenter import check
from org.metadatacenter.release_support.toolchain_manifest import MANIFEST_PATH
from org.metadatacenter.util.InvocationContext import InvocationContext, use_context
from org.metadatacenter.worker import ToolchainWorker as module


def row(name, declared, found, ok):
    return SimpleNamespace(name=name, declared=declared, found=found, ok=ok, kind_label='locked',
                           where='/opt/[tools]/bin')


@pytest.fixture
def report(monkeypatch):
    """Run the check over given rows, and answer the exit code and what was printed."""
    def run(*rows):
        console = Console(file=io.StringIO(), width=220)
        monkeypatch.setattr(module, 'console', console)
        monkeypatch.setattr(module, 'statuses', lambda _environment: list(rows))
        monkeypatch.setattr(module, 'ToolchainResolver', lambda environment, tools: SimpleNamespace(
            resolve=lambda: environment.update(PATH='/pinned/bin') or ['node 24 from [cache]']))
        with use_context(InvocationContext(environment={'PATH': '/usr/bin'})):
            result = CliRunner().invoke(check.app, ['toolchain'])
        return result.exit_code, console.file.getvalue()
    return run


def test_a_host_that_matches_passes(report):
    code, printed = report(row('java', '21', '21.0.8', True))
    assert code == 0
    assert f'All 1 entries match {MANIFEST_PATH}.' in printed
    assert 'Toolchain: node 24 from [cache]' in printed
    assert '/opt/[tools]/bin' in printed


def test_a_missing_or_different_tool_fails_and_is_counted(report):
    code, printed = report(row('java', '21', '21.0.8', True), row('mongo', '8.0', '7.0', False),
                           row('uv', '0.9', None, False))
    assert code == 1
    assert f'2 of 3 entries differ from {MANIFEST_PATH}.' in printed
    assert 'missing' in printed


def test_the_versions_are_read_with_the_resolved_path_and_the_caller_s_is_left_alone(monkeypatch):
    monkeypatch.setattr(module, 'console', Console(file=io.StringIO()))
    monkeypatch.setattr(module, 'ToolchainResolver', lambda environment, tools: SimpleNamespace(
        resolve=lambda: environment.update(PATH='/pinned/bin') or []))
    context = InvocationContext(environment={'PATH': '/usr/bin'})
    with use_context(context):
        assert module.ToolchainWorker.resolved_environment()['PATH'] == '/pinned/bin'
    assert context.environment['PATH'] == '/usr/bin'
