"""No SSH, live profile, service commands or real server changes in this suite."""
import json
from pathlib import Path
import stat
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

import cedar
from org.metadatacenter import deploy_server as server
from org.metadatacenter.worker.DeployWorker import DeployError, DeployWorker, remote_command
from org.metadatacenter.worker.ProdWorker import ProdWorker
from org.metadatacenter.util.Util import Util

ID = 'a' * 32
DIGEST = 'b' * 64
SUCCESS = dict(state='succeeded', release='3.0.8', id=ID, digest=DIGEST)


def test_plan_is_offline_and_ignores_local_mode(tmp_path, monkeypatch):
    (tmp_path / '.cedar').mkdir()
    (tmp_path / '.cedar/mode.json').write_text('bad-mode')
    monkeypatch.setenv('CEDAR_HOME', str(tmp_path))
    monkeypatch.setattr(DeployWorker, 'ssh', lambda *a: pytest.fail('plan contacted SSH'))
    for target in ('staging', 'production'):
        result = CliRunner().invoke(cedar.app, ['deploy', target, '--plan'])
        assert result.exit_code == 0 and target in result.stdout
    for args in (['unknown'], ['staging', '--plan', '--status'], ['production', '--yes']):
        assert CliRunner().invoke(cedar.app, ['deploy', *args]).exit_code != 0


def test_personal_deployment_cli_actions(monkeypatch):
    calls = []
    monkeypatch.setattr(DeployWorker, 'run', lambda self, action: calls.append((self.user, action)))
    for flags, action in [([], 'start'), (['--check'], 'check'), (['--status'], 'status'), (['--detach'], 'detach')]:
        result = CliRunner().invoke(cedar.app, ['deploy', 'staging', '--user', 'operator', *flags])
        assert result.exit_code == 0, result.output
        assert calls.pop() == ('operator', action)


def terminal(monkeypatch):
    monkeypatch.setattr(server.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(server.sys.stdout, 'isatty', lambda: True)


def test_personal_ssh_inherits_terminal_and_never_supplies_password(tmp_path, monkeypatch):
    terminal(monkeypatch)
    monkeypatch.setattr(Util, 'cedar_home', str(tmp_path))
    (tmp_path / '.cedar').mkdir()
    (tmp_path / '.cedar/deploy-user').write_text('sunid\n')
    client = DeployWorker('staging')
    assert client.key.name == 'id_ed25519_staging'
    client.key = tmp_path / 'identity'
    with pytest.raises(DeployError, match='Missing'):
        client.run('check')
    client.key.touch()
    runner = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(subprocess, 'run', runner)
    client.run('start')
    cmd = runner.call_args.args[0]
    assert cmd[-2] == 'sunid@cedr-stg-app-07.stanford.edu'
    assert {'-t', 'BatchMode=yes', 'IdentitiesOnly=yes', 'StrictHostKeyChecking=yes', 'IdentityAgent=none'} <= set(cmd)
    assert cmd[-1].startswith('exec sudo -iu cedar -- /bin/bash -s -- staging start ')
    assert 'sudo -S' not in cmd[-1]
    assert runner.call_count == 1 and runner.call_args.kwargs == {}
    runner.return_value.returncode = 255
    with pytest.raises(DeployError, match='--status'):
        client.run('start')
    assert runner.call_count == 2  # Never automatically retry a disconnected launch.


def test_no_sudo_without_terminal_or_valid_user(monkeypatch):
    monkeypatch.setattr(server.sys.stdin, 'isatty', lambda: False)
    with pytest.raises(DeployError, match='interactive'):
        DeployWorker('staging', 'operator').run('start')
    with pytest.raises(DeployError, match='Invalid SUNet'):
        DeployWorker('staging', '-oBadOption')


def test_remote_shell_passes_literal_snapshot_and_user_arguments(tmp_path):
    # Exercise both remote here-documents. Replace sudo with a local test executable
    # and the worker source with a harmless script. No SSH, password or real sudo.
    import os
    fake = tmp_path / 'sudo'
    fake.write_text('#!/bin/bash\nset -eu\n[[ "$1 $2 $3" == "-iu cedar --" ]]\nshift 3\nexec "$@"\n')
    fake.chmod(0o700)
    from unittest.mock import patch
    payload = """import sys
print('literal $USER `false`', sys.argv[1:])"""
    with patch.object(Path, 'read_text', return_value=payload):
        command = remote_command('production', 'detach', (ID, DIGEST, '3.0.8'))
    result = subprocess.run(['/bin/bash', '-c', command], check=True, capture_output=True, text=True,
                            env=dict(os.environ, PATH=f'{tmp_path}:/usr/bin:/bin'))
    assert result.stdout.strip() == f"literal $USER `false` {['production', 'detach', ID, DIGEST, '3.0.8']}"
    subprocess.run(['/bin/bash', '-n', '-c', remote_command('staging', 'start')], check=True)


def test_production_needs_live_staging_evidence_and_a_human(tmp_path, monkeypatch):
    terminal(monkeypatch)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    worker = DeployWorker('production', 'sunid')
    worker.key.parent.mkdir(parents=True)
    worker.key.touch()
    DeployWorker('staging', 'sunid').key.touch()
    responses = Mock(return_value=SimpleNamespace(stdout=b'{}', returncode=0))
    monkeypatch.setattr(subprocess, 'run', responses)
    with pytest.raises(DeployError, match='Invalid staging'):
        worker.run('start')
    responses.return_value.stdout = json.dumps(dict(SUCCESS, state='failed'))
    with pytest.raises(DeployError, match='Invalid staging'):
        worker.run('start')
    responses.return_value.stdout = json.dumps(dict(id=ID, digest=DIGEST, release='3.0.8'))
    monkeypatch.setattr('builtins.input', lambda _: 'yes')
    with pytest.raises(DeployError, match='cancelled'):
        worker.run('start')
    assert all('sunid@cedr-stg-app-07.stanford.edu' in c.args[0] for c in responses.call_args_list)
    monkeypatch.setattr('builtins.input', lambda _: 'deploy production 3.0.8')
    worker.run('detach')
    read, launch = responses.call_args_list[-2:]
    assert '-T' in read.args[0] and 'sudo' not in read.args[0][-1]
    assert launch.args[0][-2] == 'sunid@cedr-prd-app-07.stanford.edu'
    assert f'production detach {ID} {DIGEST} 3.0.8' in launch.args[0][-1]
    assert not launch.kwargs


def test_follow_polls_only_accepted_run_in_one_session(tmp_path, monkeypatch):
    worker = server.Deployment(tmp_path, 'staging')
    worker.start = Mock(return_value=dict(id=ID, state='queued', step='pending'))
    worker.status = Mock(side_effect=[dict(id=ID, state='running', step='build'),
                                      dict(id=ID, state='failed', step='build')])
    monkeypatch.setattr(time, 'sleep', lambda _: None)
    with pytest.raises(server.Refused, match='deploy.log'):
        worker.run('staging', 'start')
    worker.start.assert_called_once()
    assert [c.args[0] for c in worker.status.call_args_list] == [ID, ID]
    worker.run('staging', 'detach')
    assert worker.status.call_count == 2


@pytest.mark.parametrize('line', ['production start', 'staging start --skip-checks', 'staging status ../../etc',
                                  'staging stop', 'staging check now', 'staging start; id', 'staging unexpected'])
def test_worker_rejects_unknown_input(tmp_path, line):
    with pytest.raises(server.Refused):
        server.Deployment(tmp_path, 'staging').request(*line.split())


def test_job_persists_across_calls_and_blocks_duplicates(tmp_path, monkeypatch):
    launch = Mock()
    monkeypatch.setattr(subprocess, 'run', launch)
    queued = server.Deployment(tmp_path, 'staging').request('staging', 'start')
    snapshot = tmp_path / '.cedar/deployments' / queued['id'] / 'worker.py'
    assert launch.call_args.args[0][-5:] == ['/usr/bin/python3', '-I', str(snapshot), '--work', queued['id']]
    assert snapshot.read_bytes() == server.ENTRY.read_bytes()
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
    new = server.Deployment(tmp_path, 'staging')
    assert new.request('staging', 'status') == queued
    with pytest.raises(server.Refused, match='already active'):
        new.request('staging', 'start')
    assert launch.call_count == 1
    new.step(queued, 'build')
    assert new.status()['state'] == 'failed'  # no live worker owns the lock


def test_only_latest_staging_success_is_visible(tmp_path, monkeypatch):
    worker = server.Deployment(tmp_path, 'staging')
    with pytest.raises(server.Refused):
        worker.publish_staging_success(dict(SUCCESS, state='running'))
    worker.publish_staging_success(dict(SUCCESS, step='private', log='private'))
    assert json.loads(worker.receipt.read_text()) == dict(id=ID, digest=DIGEST, release='3.0.8')
    assert stat.S_IMODE(worker.receipt.stat().st_mode) == 0o644
    monkeypatch.setattr(subprocess, 'run', Mock())
    worker.request('staging', 'start')
    assert not worker.receipt.exists()
    with pytest.raises(server.Refused):
        server.Deployment(tmp_path, 'production').request('production', 'start')


def setup_checkout(home, name):
    repo = home / name
    repo.mkdir()
    def git(*args):
        return server.git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                          '-c', 'commit.gpgSign=false', '-c', 'tag.gpgSign=false', *args)
    git('init', '-q', '-b', 'main')
    git('remote', 'add', 'origin', str(repo))
    (repo / 'version').write_text('old')
    if name in ProdWorker.FRONTEND_PAYLOAD_REPOS:
        dist = repo / (name + '-dist')
        dist.mkdir()
        (dist / 'main-ABC.js').write_text('import "./chunk-D.js";')
        (dist / 'chunk-D.js').write_text('const cfg={cedarDomain:"metadatacenter.org"};')
    if name == 'cedar-template-editor':
        (repo / 'package.json').write_text('{"dependencies":{"cedar-embeddable-editor":"2.0.47"}}')
    git('add', '.')
    git('commit', '-qm', 'old')
    old = git('rev-parse', 'HEAD').decode().strip()
    (repo / 'version').write_text('new')
    git('commit', '-qam', 'Release CEDAR 3.0.8 from train 3.0.8-dev.20261213.1741')
    git('tag', 'release-3.0.8')
    git('update-ref', 'refs/remotes/origin/main', 'HEAD')
    git('branch', '--set-upstream-to=origin/main', 'main')
    git('update-ref', 'refs/heads/main', old)
    git('restore', '--source=HEAD', '--staged', '--worktree', '--', 'version')


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    monkeypatch.setattr(server.shutil, 'which', lambda command: command)
    repos = ['cedar-project', 'cedar-template-editor', *ProdWorker.FRONTEND_PAYLOAD_REPOS]
    for name in repos:
        setup_checkout(tmp_path, name)
    monkeypatch.setattr(Util, 'cedar_home', str(tmp_path))
    monkeypatch.setenv('CEDAR_HOST', server.DOMAINS['staging'])
    inventory = dict(repos=repos, release=repos,
                     modules={r.name: str(p.relative_to(r)) for r, p in ProdWorker.frontend_payload_files()})
    runner = server.Deployment(tmp_path, 'staging')
    runner.commands = []
    def cli(*args):
        runner.commands.append(args)
        if args == ('prod', 'reset-frontends'):
            assert ProdWorker.reset_frontends() == 0
        if args == ('prod', 'configure-frontends'):
            assert ProdWorker.configure_frontends() == 0
    runner.cli = cli
    runner.inspect = Mock(return_value=inventory)
    monkeypatch.setattr(server, 'verify_frontends', Mock())
    run = subprocess.run
    def isolated(args, **kwargs):
        if args[0] == 'node':
            assert args[-2:] == ['--check', '2.0.47']
            return
        assert args[0] == 'git'
        return run(args, **kwargs)
    monkeypatch.setattr(subprocess, 'run', isolated)
    (runner.root / ID).mkdir()
    return runner


def test_check_is_read_only_and_needs_server_tools(deployment, monkeypatch):
    assert deployment.request('staging', 'check') == {'state': 'ready'}
    assert not deployment.commands and deployment.status() == {'state': 'idle'}
    monkeypatch.setattr(server.shutil, 'which', lambda name: None if name == 'node' else name)
    with pytest.raises(server.Refused, match='node'):
        deployment.request('staging', 'check')
    assert not deployment.commands


def test_staging_updates_real_git_preserves_overrides_and_gates_restart(deployment):
    d = deployment
    ProdWorker.configure_frontends()
    job = {'id': ID}
    d.deploy(job)
    assert job['state'] == 'succeeded' and job['release'] == '3.0.8'
    assert d.commands == [('git', 'fetch'), ('prod', 'reset-frontends'), ('prod', 'configure-frontends'),
                          ('check', 'versions', '--strict'), ('build', 'maven', 'clean', 'all'),
                          ('build', 'java', '--skip-tests'), ('dev', 'copy-keycloak-listener'),
                          ('build', 'server-frontends', '--server-payload'), ('prod', 'configure-frontends'),
                          ('native', 'restart', 'microservices'), ('native', 'status'),
                          ('native', 'health', '--group', 'microservices')]
    assert d.inspect.call_args.kwargs == {'runtime': True}
    assert server.verify_frontends.call_count == 2
    assert (d.home / 'cedar-project/version').read_text() == 'new'
    assert all('staging.metadatacenter.org' in p.read_text() for _, p in ProdWorker.frontend_payload_files())


def test_listener_for_another_keycloak_major_is_kept_and_the_deployment_goes_on(deployment):
    d = deployment
    ProdWorker.configure_frontends()
    inventory = dict(d.inspect.return_value, keycloak={'installed': '22.0.4', 'listener': '26.8.2'})
    d.inspect.return_value = inventory
    job = {'id': ID}
    d.deploy(job)
    assert job['state'] == 'succeeded'
    assert ('dev', 'copy-keycloak-listener') not in d.commands
    assert ('build', 'server-frontends', '--server-payload') in d.commands
    assert ('native', 'restart', 'microservices') in d.commands


def test_listener_is_installed_when_keycloak_major_matches(deployment):
    d = deployment
    ProdWorker.configure_frontends()
    d.inspect.return_value = dict(d.inspect.return_value,
                                  keycloak={'installed': '26.8.2', 'listener': '26.8.2'})
    d.deploy({'id': ID})
    assert ('dev', 'copy-keycloak-listener') in d.commands


def test_mixed_domain_and_manual_patch_is_preserved(deployment):
    ProdWorker.configure_frontends()
    path = ProdWorker.frontend_payload_files()[0][1]
    path.write_text(path.read_text() + 'patch')
    with pytest.raises(server.Refused, match='Unexpected staging'):
        deployment.deploy({'id': ID})
    assert path.read_text().endswith('patch') and not deployment.commands


def test_partial_update_reconfigures_staging_and_stops(deployment, monkeypatch):
    original = server.git
    def fail(repo, *args):
        if 'merge' in args:
            raise OSError('update failed')
        return original(repo, *args)
    monkeypatch.setattr(server, 'git', fail)
    with pytest.raises(OSError):
        deployment.deploy({'id': ID})
    assert deployment.commands[-1] == ('prod', 'configure-frontends')


def test_production_refuses_different_release_before_checkout(deployment):
    deployment.target = 'production'
    with pytest.raises(server.Refused, match='differ'):
        deployment.deploy({'id': ID, 'staging': ID, 'digest': DIGEST})
    assert deployment.commands == [('git', 'fetch')]
    assert (deployment.home / 'cedar-project/version').read_text() == 'old'


def test_failed_build_never_stops_services(deployment):
    cli = deployment.cli
    def fail(*args):
        if args[:2] == ('build', 'java'):
            raise subprocess.CalledProcessError(1, args)
        cli(*args)
    deployment.cli = fail
    with pytest.raises(subprocess.CalledProcessError):
        deployment.deploy({'id': ID})
    assert not any(cmd[0] == 'native' for cmd in deployment.commands)


def test_matching_production_without_resetting_domains(deployment, monkeypatch):
    d = deployment
    d.target = 'production'
    monkeypatch.setenv('CEDAR_HOST', server.DOMAINS['production'])
    _, digest, heads = server.release_heads(d.home, d.inspect())
    job = dict(id=ID, staging=ID, digest=digest, release="3.0.8")
    d.deploy(job)
    assert job['state'] == 'succeeded'
    assert ('prod', 'reset-frontends') not in d.commands
    assert json.loads((d.root / ID / 'sources.json').read_text()) == heads
    assert all('staging.metadatacenter.org' not in p.read_text() for _, p in ProdWorker.frontend_payload_files())


def test_failed_health_check_cannot_be_promoted(deployment):
    d = deployment
    cli = d.cli

    def fail(*args):
        if args[:2] == ('native', 'health'):
            raise subprocess.CalledProcessError(1, args)
        cli(*args)

    d.cli = fail
    job = dict(id=ID)
    with pytest.raises(subprocess.CalledProcessError):
        d.deploy(job)
    assert job['state'] != 'succeeded'
    assert ('native', 'restart', 'microservices') in d.commands
    assert server.verify_frontends.call_count == 1


def test_served_frontends_must_match_local_build_records(tmp_path, monkeypatch):
    heads = {}
    responses = []
    for repo in ('cedar-template-editor', 'cedar-workspace', 'cedar-template-designer'):
        heads[repo] = 'a' * 40
        folder = tmp_path / repo / 'app/config'
        folder.mkdir(parents=True)
        record = json.dumps(dict(sourceDirty=False, sourceCommit=heads[repo], application=repo, bundleSha256=DIGEST))
        (folder / 'build-info.json').write_text(record)
        responses.append(record.encode())
    curl = Mock(side_effect=responses + [b'{}'])
    monkeypatch.setattr(subprocess, 'check_output', curl)
    server.verify_frontends(tmp_path, 'example.invalid', heads)
    assert [c.args[0][-1] for c in curl.call_args_list] == [
        f'https://{prefix}.example.invalid/config/build-info.json' for prefix in ('cedar', 'workspace', 'designer')]
    for call, prefix in zip(curl.call_args_list, ('cedar', 'workspace', 'designer')):
        arguments = call.args[0]
        assert arguments[arguments.index('--resolve') + 1] == f'{prefix}.example.invalid:443:127.0.0.1'
        assert '-k' not in arguments and '--insecure' not in arguments
    with pytest.raises(server.Refused, match='Served identity'):
        server.verify_frontends(tmp_path, 'example.invalid', heads)


def test_detached_failure_keeps_private_log_and_terminal_status(tmp_path):
    worker = server.Deployment(tmp_path, 'staging')
    folder = worker.root / ID
    folder.mkdir()
    (worker.root / 'latest').write_text(ID)
    server.write_json(folder / 'status.json', dict(id=ID, state='queued', target='staging'))
    # Isolate the detached worker's stdout and stderr redirection in a child.
    result = subprocess.run([server.sys.executable, '-c', """
from org.metadatacenter.deploy_server import Deployment
from pathlib import Path
import sys
worker = Deployment(Path(sys.argv[1]), 'staging')
def fail(job):
    worker.step(job, 'build')
    raise RuntimeError('private diagnostic')
worker.deploy = fail
sys.exit(worker.work(sys.argv[2]))
""", str(tmp_path), ID], cwd=Path(server.__file__).parents[2], capture_output=True)
    assert result.returncode == 1
    assert result.stdout == result.stderr == b''
    assert 'private diagnostic' in (folder / 'deploy.log').read_text()
    assert stat.S_IMODE((folder / 'deploy.log').stat().st_mode) == 0o600
    status = worker.request('staging', 'status')
    assert status['state'] == 'failed' and status['step'] == 'build'
    assert 'private diagnostic' not in json.dumps(status)


def test_an_inspection_keeps_the_profile_it_loads_to_itself(tmp_path, monkeypatch):
    from org.metadatacenter.util.InvocationContext import invocation_environment

    def inspect(home, target, verify_runtime):
        invocation_environment()['CEDAR_FROM_PROFILE'] = 'server'
        return {'home': home, 'inherited': invocation_environment()['CEDAR_FROM_CALLER'], 'verified': verify_runtime}

    monkeypatch.setenv('CEDAR_FROM_CALLER', 'yes')
    monkeypatch.setattr(server, '_inspect_checkout', inspect)
    assert server.inspect_checkout(tmp_path, 'staging', True) == {
        'home': tmp_path, 'inherited': 'yes', 'verified': True}
    assert 'CEDAR_FROM_PROFILE' not in invocation_environment()


def test_server_profile_and_status_require_correct_origins_and_current_binaries(tmp_path, monkeypatch):
    from org.metadatacenter.util.ModeManager import ModeManager
    from org.metadatacenter.util.ProcessRunner import CommandOutput
    from org.metadatacenter.worker.GitWorker import GitWorker
    from org.metadatacenter.worker.NativeWorker import NativeWorker

    host = server.DOMAINS['staging']
    # Keep the workstation's Keycloak installation and placeholders out of the mock server.
    for name in (*ModeManager.SERVER_SECRETS, 'CEDAR_KEYCLOAK_HOME'):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        'CEDAR_HOME': str(tmp_path), 'CEDAR_HOST': host,
        'CEDAR_FRONTEND_BEHAVIOR': 'server', 'CEDAR_FRONTEND_TARGET': 'server',
        'CEDAR_FRONTEND_server_UI_HOST': host, 'CEDAR_FRONTEND_server_REST_HOST': host,
        'CEDAR_KEYCLOAK_ALLOW_INSECURE_TLS': 'false', 'CEDAR_MYSQL_SCHEMA_ACTION': 'validate',
        'CEDAR_WORKSPACE_FRONTEND_URL': 'https://workspace.' + host,
        'CEDAR_TEMPLATE_DESIGNER_FRONTEND_URL': 'https://designer.' + host,
    }.items():
        monkeypatch.setenv(name, value)
    (tmp_path / '.cedar').mkdir()
    (tmp_path / '.cedar/mode.json').write_text('{"mode":"native","profile":"server"}')
    train = tmp_path / 'cedar-development/ops/build/build-train.json'
    train.parent.mkdir(parents=True)
    train.write_text('{"repositories":["cedar-project"]}')
    monkeypatch.setattr(ModeManager, 'apply_profile', Mock())
    monkeypatch.setattr(ProdWorker, 'frontend_payload_files', Mock(return_value=[]))
    monkeypatch.setattr(GitWorker, 'workspace_repos', Mock(return_value=[]))
    header = 'service\tpid\tport\tlistener\thealth\tbinary\tlog_errors'
    lines = [header] + [f'{name}\t1\t80\tyes\thealthy\tcurrent\t0' for name in NativeWorker.MICROSERVICES]
    status = Mock(return_value=CommandOutput(lines, 0))
    monkeypatch.setattr(NativeWorker, 'execute', status)
    assert server.inspect_checkout(tmp_path, 'staging', True)['release'] == ['cedar-project']
    assert server.inspect_checkout(tmp_path, 'staging')['keycloak'] == {'installed': None, 'listener': None}
    (tmp_path / 'cedar-parent').mkdir()
    (tmp_path / 'cedar-parent/pom.xml').write_text('<keycloak.version>26.8.2</keycloak.version>')
    (tmp_path / 'keycloak').mkdir()
    (tmp_path / 'keycloak/version.txt').write_text('Keycloak - Version 22.0.4\n')
    monkeypatch.setenv('CEDAR_KEYCLOAK_HOME', str(tmp_path / 'keycloak'))
    assert server.inspect_checkout(tmp_path, 'staging')['keycloak'] == {'installed': '22.0.4',
                                                                       'listener': '26.8.2'}
    lines[1] = lines[1].replace('current', 'stale')
    status.return_value = CommandOutput(lines, 0)
    with pytest.raises(server.Refused, match='freshness'):
        server.inspect_checkout(tmp_path, 'staging', True)
    monkeypatch.setenv('CEDAR_FRONTEND_server_REST_HOST', server.DOMAINS['production'])
    with pytest.raises(server.Refused, match='domain mismatch'):
        server.inspect_checkout(tmp_path, 'staging')
