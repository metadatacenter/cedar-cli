"""Exercise removal scripts and optional startup without contacting a daemon."""
import subprocess
from unittest.mock import Mock, call

import pytest
import typer
from typer.testing import CliRunner

from org.metadatacenter import docker_start
from org.metadatacenter.docker_support import images, lifecycle, setup, status

TRAIN = '1.0.0-dev.20261226.1234'
RESOURCES = {
    'containers': ('abc fixture/cedar-server-user:tag\nother unrelated', 'rm -f abc'),
    'images': ('fixture/cedar-java tag abc\nother/image tag xyz', 'rmi fixture/cedar-java:tag'),
    'network': ('cedarnet-extra\ncedarnet', 'network rm cedarnet'),
    'volumes': ('cedar_ca_other\ncedar_ca', 'volume rm cedar_ca'),
}


@pytest.fixture
def removal(tmp_path, monkeypatch):
    clear = Mock()
    monkeypatch.setattr(setup._state_component, '_clear_active_deployment', clear)
    monkeypatch.setattr(images.DockerImages, 'image_prefix', lambda: 'fixture')
    monkeypatch.setattr(images.DockerImages, 'base_image_prefix', lambda: 'fixture')

    def run(name, listing='', query=0, remove=0, after=0, remaining=''):
        def shell(commands, **kwargs):
            script = """
docker() {
    case "$1 $2" in
        "ps "*|"images "*|"volume ls"|"network ls")
            if [ -f removed ]; then
                printf '%s' "$REMAINING"
                return "$AFTER"
            fi
            printf '%s' "$LISTING"
            return "$QUERY" ;;
        *)
            echo "$*" >> removed
            return "$REMOVE" ;;
    esac
}
"""
            return subprocess.run(
                ['/bin/bash', '-c', script + commands[0]], cwd=tmp_path,
                capture_output=True, text=True, timeout=5,
                env=dict(PATH='/usr/bin:/bin', LISTING=listing, QUERY=str(query),
                         REMOVE=str(remove), AFTER=str(after), REMAINING=remaining))

        monkeypatch.setattr(setup.Worker, 'execute_generic_shell_commands', shell)
        code = getattr(setup, 'remove_' + name)()
        log = tmp_path / 'removed'
        return code, log.read_text().splitlines() if log.exists() else [], clear.called

    return run


@pytest.mark.parametrize('name', RESOURCES)
@pytest.mark.parametrize('partial', [False, True])
def test_failed_inventory_never_removes_or_clears(removal, name, partial):
    listing = RESOURCES[name][0] if partial else ''
    assert removal(name, listing, query=7) == (7, [], False)


@pytest.mark.parametrize('name', RESOURCES)
def test_successful_empty_inventory_is_idempotent(removal, name):
    assert removal(name) == (0, [], name == 'containers')


@pytest.mark.parametrize('name', RESOURCES)
@pytest.mark.parametrize('failure', [0, 9])
def test_only_listed_resources_are_removed_and_errors_propagate(removal, name, failure):
    listing, action = RESOURCES[name]
    code, actions, cleared = removal(name, listing, remove=failure)
    assert actions == [action]
    assert bool(code) == bool(failure)
    assert cleared == (name == 'containers' and not failure)


@pytest.mark.parametrize('after,remaining', [(7, ''), (0, 'abc fixture/cedar-server-user:tag')])
def test_container_removal_must_be_confirmed(removal, after, remaining):
    code, _, cleared = removal('containers', RESOURCES['containers'][0], after=after, remaining=remaining)
    assert code and not cleared


def test_bad_train_exits_with_literal_diagnostic(capsys):
    with pytest.raises(typer.Exit) as error:
        docker_start.resolve_train('bad[/red]', False)
    assert error.value.exit_code == 1
    assert "invalid train 'bad[/red]'" in capsys.readouterr().out


@pytest.mark.parametrize('stacks', [[], ['admin'], ['infrastructure', 'admin']])
def test_non_train_selection_cannot_pass_digest_gate(monkeypatch, stacks):
    monkeypatch.setattr(images.DockerTrain, 'completion', Mock(side_effect=AssertionError))
    assert not images._prepare_train_images(TRAIN, stacks, 'never', {})


def test_admin_status_has_no_train_comparison():
    assert status._container_image_status(
        'admin', 'admin-tool', {'Config': {}}, {'CEDAR_DOCKER_VERSION': TRAIN}
    ) == ('outside train', None)


@pytest.mark.parametrize('pull,missing', [('always', False), ('missing', False),
                                          ('never', True), ('never', False)])
def test_admin_train_tag_requires_local_images(monkeypatch, pull, missing):
    names = ['cedar-admin-' + name for name in ('redis-commander', 'kibana', 'phpmyadmin', 'tool')]
    monkeypatch.setattr(images.DockerImages, 'manifest', lambda: (names, 'unused', 'fixture'))
    monkeypatch.setattr(lifecycle, 'invocation_environment', lambda: {'CEDAR_IMAGE_PREFIX': 'fixture'})
    inspect = Mock(return_value=(None, 'missing') if missing else ({'Id': 'local'}, None))
    compose = Mock(return_value=0)
    monkeypatch.setattr(images, '_inspect_image', inspect)
    monkeypatch.setattr(images, '_prepare_train_images', Mock(side_effect=AssertionError))
    monkeypatch.setattr(lifecycle, 'compose', compose)
    monkeypatch.setattr(docker_start.ModeManager, 'require_surface', lambda surface: 'docker')
    monkeypatch.setattr(docker_start.ModeManager, 'require_docker_start_compatible', lambda mode: None)
    monkeypatch.setattr(docker_start.DockerTrain, 'resolve', lambda version: version)
    result = CliRunner().invoke(docker_start.app, [
        'admin', '--detach', '--train', TRAIN, '--pull', pull])
    if missing or pull != 'never':
        assert result.exit_code == 1, result.output
        compose.assert_not_called()
    else:
        assert result.exit_code == 0, result.output
        assert inspect.call_args_list == [call(f'fixture/{name}:{TRAIN}') for name in names]
        compose.assert_called_once_with('admin', 'up', True, 'never', environment={
            'CEDAR_IMAGE_PREFIX': 'fixture', 'CEDAR_DOCKER_VERSION': TRAIN})
        assert 'outside train verification' in result.output


@pytest.mark.parametrize('failure', ['prefix', 'pull', 'malformed digests'])
def test_train_image_errors_fail_safely(monkeypatch, failure, capsys):
    name = 'cedar-infra-keycloak'
    record = {'image': name, 'reference': f'fixture/{name}:{TRAIN}', 'digest': 'sha256:' + 'a' * 64}
    monkeypatch.setattr(images.DockerTrain, 'completion', lambda version: {'images': [record]})
    monkeypatch.setattr(images, '_inspect_image', Mock(return_value=(
        {'RepoDigests': f'fixture/{name}@{record["digest"]}'}, None)))
    command = Mock(return_value=subprocess.CompletedProcess([], 7, '', 'failure [/red]'))
    monkeypatch.setattr(images._engine_component, '_docker_command', command)
    environment = {'CEDAR_IMAGE_PREFIX': 'bad prefix' if failure == 'prefix' else 'fixture'}
    pull = 'always' if failure == 'pull' else 'never'
    assert not images._prepare_train_images(
        TRAIN, ['infrastructure'], pull, environment, {'infrastructure': ['keycloak']})
    if failure == 'pull':
        assert 'failure [/red]' in ' '.join(capsys.readouterr().out.split())
    else:
        command.assert_not_called()


def test_ordinary_stop_commands_never_delete_named_volumes(monkeypatch):
    """Ordinary stop commands must never pass -v/--volumes or invoke volume removal."""
    executed = []
    monkeypatch.setattr(lifecycle._engine_component, '_docker_server_version', lambda: ('29.10.2', None))
    monkeypatch.setattr(lifecycle._state_component, 'active_deployment', lambda: None)
    monkeypatch.setattr(lifecycle._state_component, '_clear_active_deployment', lambda: None)
    monkeypatch.setattr(lifecycle._environment_component, 'mode_environment', lambda mode: ({}, []))
    monkeypatch.setattr(lifecycle, 'invocation_environment', lambda: {})
    monkeypatch.setattr(lifecycle, 'process_environment', lambda env: env or {})
    monkeypatch.setattr(lifecycle.Util, 'cedar_home', '/tmp/CEDAR')

    def capture(commands, **kwargs):
        executed.extend(commands)
        return type('Out', (), {'returncode': 0})()

    monkeypatch.setattr(lifecycle.Worker, 'execute_generic_shell_commands', capture)

    assert lifecycle.stop_all() == 0
    assert lifecycle.stop_infrastructure() == 0
    assert lifecycle.stop_microservices() == 0
    assert lifecycle.stop_frontends() == 0
    assert lifecycle.stop_admin() == 0
    assert lifecycle.stop_keycloak() == 0
    assert lifecycle.stop_microservice('resource') == 0
    assert lifecycle.stop_frontend('workspace') == 0

    assert executed
    for cmd in executed:
        tokens = cmd.split()
        assert '-v' not in tokens, cmd
        assert '--volumes' not in tokens, cmd
        assert 'volume' not in tokens, cmd
