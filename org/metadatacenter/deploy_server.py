#!/usr/bin/python3 -I
"""Native deployment coordinator, sent over SSH and run as cedar after interactive sudo.

The detached worker has a private snapshot for the duration of the release. Each CLI
probe runs against the current checkout in a fresh interpreter.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import subprocess
import sys
import time
import traceback
import uuid


HOME = Path('/srv/cedar')
ENTRY = Path(__file__).resolve()
RECEIPT = 'staging-release.json'
TARGETS = {'cedr-stg-app-07': 'staging', 'cedr-prd-app-07': 'production'}
DOMAINS = {'staging': 'staging.metadatacenter.org', 'production': 'metadatacenter.org'}
RUN = r'[a-f0-9]{32}'
DIGEST = r'[a-f0-9]{64}'


class Refused(RuntimeError):
    """Safe, short diagnostic for the remote caller."""


def require(ok, message):
    if not ok:
        raise Refused(message)


def write_json(path, data, *, mode=0o600):
    tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    with tmp.open('x') as stream:
        stream.write(json.dumps(data, sort_keys=True) + '\n')
        stream.flush()
        os.fchmod(stream.fileno(), mode)
    tmp.replace(path)


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], stdin=subprocess.DEVNULL)


def inspect_checkout(home, target, verify_runtime=False):
    """Use the installed CLI's inventory, profile and controller in a fresh interpreter."""
    from org.metadatacenter.util.InvocationContext import InvocationContext, use_context
    # The profile this reads belongs to the inspection, never to the process that asked for it.
    with use_context(InvocationContext()):
        return _inspect_checkout(home, target, verify_runtime)


def _inspect_checkout(home, target, verify_runtime):
    from org.metadatacenter.util.ModeManager import ModeManager
    from org.metadatacenter.util.InvocationContext import invocation_environment
    from org.metadatacenter.worker.GitWorker import GitWorker
    from org.metadatacenter.worker.NativeWorker import NativeWorker
    from org.metadatacenter.worker.ProdWorker import ProdWorker
    from org.metadatacenter.worker.ServerWorker import ServerWorker
    from org.metadatacenter.release_support.policy import INDEPENDENT_RELEASE_REPOSITORIES

    require(ModeManager.require_mode().value == 'native' and ModeManager.require_profile().value == 'server',
            'Expected native mode and the server profile.')
    ModeManager.apply_profile('native')
    env = invocation_environment()
    ModeManager.require_profile_invariants(env, ModeManager.require_profile())
    require(env.get('CEDAR_HOST') == DOMAINS[target] and env.get('CEDAR_HOME') == str(home)
            and env.get('CEDAR_FRONTEND_BEHAVIOR') == 'server'
            and env.get('CEDAR_FRONTEND_TARGET') == 'server'
            and env.get('CEDAR_FRONTEND_server_UI_HOST') == DOMAINS[target]
            and env.get('CEDAR_FRONTEND_server_REST_HOST') == DOMAINS[target]
            and env.get('CEDAR_WORKSPACE_FRONTEND_URL', '').rstrip('/') == 'https://workspace.' + DOMAINS[target]
            and env.get('CEDAR_TEMPLATE_DESIGNER_FRONTEND_URL', '').rstrip('/') == 'https://designer.' + DOMAINS[target]
            and env.get('CEDAR_KEYCLOAK_ALLOW_INSECURE_TLS', 'false') == 'false'
            and env.get('CEDAR_MYSQL_SCHEMA_ACTION', 'validate') in ('', 'validate'),
            'Server profile or domain mismatch.')
    if verify_runtime:
        rows = NativeWorker.execute('status-tsv', show_command=False, echo_streams=False, show_title=False)
        require(rows.returncode == 0, 'Could not read native status.')
        good = {row['service'] for row in ServerWorker.parse_native_status(rows)
                if row['health'] == 'healthy' and row['binary'] == 'current'}
        require(set(NativeWorker.MICROSERVICES) <= good, 'Check service health and binary freshness.')
    train = json.loads((home / 'cedar-development/ops/build/build-train.json').read_text())
    from org.metadatacenter.release_support.toolchain_check import _keycloak_version
    keycloak_home = env.get('CEDAR_KEYCLOAK_HOME')
    pom = home / 'cedar-parent/pom.xml'
    built_for = pom.is_file() and re.search(r'<keycloak\.version>([^<]+)</keycloak\.version>',
                                            pom.read_text())
    return {
        'keycloak': {'installed': _keycloak_version(Path(keycloak_home)) if keycloak_home else None,
                     'listener': built_for.group(1).strip() if built_for else None},
        'repos': sorted(repo.get_fqn() for repo in GitWorker.workspace_repos()),
        'release': sorted(set(train['repositories']) - INDEPENDENT_RELEASE_REPOSITORIES),
        'modules': {repo.name: str(path.relative_to(repo)) for repo, path in ProdWorker.frontend_payload_files()},
    }


def check_worktrees(home, target, inventory, *, configured=False):
    """The only tolerated edit is the exact byte substitution configure-frontends makes."""
    for name in inventory['repos']:
        repo = home / name
        require((repo / '.git').exists() and repo.resolve() == repo, f'Invalid checkout: {name}')
        require(git(repo, 'branch', '--show-current').strip() == b'main', f'{name} must be on main.')
        require(git(repo, 'rev-parse', '--abbrev-ref', '@{upstream}').strip() == b'origin/main',
                f'{name} must track origin/main.')
        changes = git(repo, 'status', '--porcelain=v1', '-z', '--untracked-files=all')
        module = inventory['modules'].get(name)
        if module and target == 'staging':
            path = repo / module
            require(path.resolve() == path and path.is_file(), f'Invalid payload in {name}.')
            original = git(repo, 'show', f'HEAD:{module}')
            expected = original.replace(b'cedarDomain:"metadatacenter.org"',
                                        f'cedarDomain:"{DOMAINS[target]}"'.encode())
            require(original != expected and (not changes or changes == b' M ' + os.fsencode(module) + b'\0')
                    and path.read_bytes() in ([expected] if configured else [original, expected])
                    and not git(repo, 'diff', '--summary', 'HEAD', '--', module),
                    f'Unexpected staging changes or domain in {name}.')
        else:
            require(not changes, f'Local changes in {name}.')
            if module:
                require(b'cedarDomain:"metadatacenter.org"' in (repo / module).read_bytes(),
                        f'Unexpected production domain in {name}.')


def release_heads(home, inventory):
    """Pin every checkout before touching the working trees. Release tags identify the
    prepared trees, while main points to the corresponding integration commits."""
    require(set(inventory['release']) <= set(inventory['repos']) and 'cedar-project' in inventory['release'],
            'Incomplete release inventory.')
    heads = {}
    for name in inventory['repos']:
        repo = home / name
        head = git(repo, 'rev-parse', '--verify', 'refs/remotes/origin/main^{commit}').decode().strip()
        git(repo, 'merge-base', '--is-ancestor', 'HEAD', head)
        heads[name] = head
    subject = git(home / 'cedar-project', 'log', '-1', '--format=%s', heads['cedar-project']).decode().strip()
    match = re.fullmatch(r'Release CEDAR (\d+\.\d+\.\d+) from train [\w.-]+', subject)
    require(match, 'origin/main is not a completed CEDAR release.')
    release = match.group(1)
    for name in inventory['release']:
        repo = home / name
        require(git(repo, 'log', '-1', '--format=%s', heads[name]).decode().strip() == subject
                and git(repo, 'rev-parse', '--verify', heads[name] + '^{tree}') ==
                git(repo, 'rev-parse', '--verify', 'refs/tags/release-' + release + '^{tree}'),
                f'Release tree mismatch in {name}.')
    digest = hashlib.sha256(json.dumps(heads, sort_keys=True).encode()).hexdigest()
    return release, digest, heads


def verify_heads(home, heads):
    for name, sha in heads.items():
        require(git(home / name, 'rev-parse', 'HEAD').decode().strip() == sha,
                f'Checkout moved during deployment: {name}.')


def verify_frontends(home, domain, heads):
    for repo, prefix in [('cedar-template-editor', 'cedar'), ('cedar-workspace', 'workspace'),
                         ('cedar-template-designer', 'designer')]:
        info = json.loads((home / repo / 'app/config/build-info.json').read_text())
        require(info['application'] == repo and info['sourceDirty'] is False
                and info['sourceCommit'] == heads[repo] and re.fullmatch(DIGEST, info['bundleSha256']),
                f'Unexpected build identity for {repo}.')
        # Ask this host's nginx, not the load balancer in front of it. Staging's balancer resets a
        # connection from the host back to itself, and the /etc/hosts entry that used to route
        # around it is not kept. TLS and certificate verification still apply.
        host = f'{prefix}.{domain}'
        served = subprocess.check_output(['curl', '-q', '-fsS', '--max-time', '20', '--max-filesize', '65536',
                                          '--resolve', f'{host}:443:127.0.0.1',
                                          '-H', 'Cache-Control: no-cache',
                                          f'https://{host}/config/build-info.json'])
        require(json.loads(served) == info, f'Served identity differs for {repo}.')


class Deployment:
    def __init__(self, home, target):
        self.home = home
        self.target = target
        self.receipt = home / '.cedar' / RECEIPT
        self.root = home / '.cedar' / 'deployments'
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        meta = self.root.stat()
        require(self.root.resolve() == self.root and meta.st_uid == os.geteuid() and not meta.st_mode & 0o077,
                'Deployment directory must be private.')

    def inspect(self, runtime=False):
        # A pull can replace the CLI, the profile and the application inventory.
        command = [self.home / 'cedar-cli/.venv/bin/python3', '-I', ENTRY,
                   '--runtime' if runtime else '--inspect']
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=60)
        require(result.returncode == 0, 'Check the server profile, CLI version, frontend payloads and native status.')
        return json.loads(result.stdout)

    def cli(self, *args):
        subprocess.run(['/bin/bash', self.home / 'cedar-cli/cli.sh', *args],
                       cwd=self.home, stdin=subprocess.DEVNULL, check=True)

    def prerequisites(self):
        for tool in ('/usr/bin/tmux', 'git', 'ssh', 'node', 'curl'):
            require(shutil.which(tool), f'Missing server tool: {tool}.')
        inventory = self.inspect()
        check_worktrees(self.home, self.target, inventory)
        return inventory

    def step(self, job, step, state='running'):
        job.update(step=step, state=state, updated=int(time.time()))
        if state == 'succeeded' and self.target == 'staging':
            self.publish_staging_success(job)
        write_json(self.root / job['id'] / 'status.json', job)
        print(time.strftime('%FT%T%z'), state, step, flush=True)

    def deploy(self, job):
        self.step(job, 'Validate native server and local checkouts')
        inventory = self.prerequisites()
        self.step(job, 'Fetch and verify released main commits')
        self.cli('git', 'fetch')
        release, digest, heads = release_heads(self.home, inventory)
        if self.target == 'production':
            require(digest == job['digest'] and release == job['release'],
                    'Production sources differ from staging.')
        job.update(release=release, digest=digest)
        write_json(self.root / job['id'] / 'sources.json', heads)
        self.step(job, 'Fast-forward to verified commits')
        check_worktrees(self.home, self.target, inventory)
        try:
            if self.target == 'staging':
                self.cli('prod', 'reset-frontends')
            for name, sha in heads.items():
                git(self.home / name, '-c', 'merge.autoStash=false', 'merge', '--ff-only', sha)
        finally:
            # Even a partial pull must not leave staging pointing to production.
            if self.target == 'staging':
                self.cli('prod', 'configure-frontends')
        self.step(job, 'Verify updated server profile, checkouts and release versions')
        updated = self.inspect()
        require(updated['repos'] == inventory['repos'] and updated['release'] == inventory['release'],
                'Repository inventory changed. Reconcile it manually.')
        verify_heads(self.home, heads)
        check_worktrees(self.home, self.target, updated, configured=True)
        self.cli('check', 'versions', '--strict')
        self.step(job, 'Verify CEE consumers')
        manifest = json.loads((self.home / 'cedar-template-editor/package.json').read_text())
        version = manifest['dependencies']['cedar-embeddable-editor']
        require(re.fullmatch(r'\d+\.\d+\.\d+', version), 'Expected a stable CEE version.')
        subprocess.run(['node', self.home / 'cedar-development/ops/release/propagate-cee-release.mjs',
                        '--check', version], cwd=self.home, check=True)
        # A listener built for another Keycloak major release cannot load there, and the listener
        # command refuses to install it. The manual procedure keeps the installed listener and goes
        # on, so the deployment does the same. An unknown version still runs the command.
        keycloak = updated.get('keycloak') or {}
        installed, listener = keycloak.get('installed'), keycloak.get('listener')
        keep_listener = bool(installed and listener) and installed.split('.')[0] != listener.split('.')[0]
        for args in [('build', 'maven', 'clean', 'all'), ('build', 'java', '--skip-tests'),
                     ('dev', 'copy-keycloak-listener'), ('build', 'server-frontends', '--server-payload'),
                     ('prod', 'configure-frontends')]:
            if keep_listener and args == ('dev', 'copy-keycloak-listener'):
                self.step(job, f'Keep the installed Keycloak listener: Keycloak {installed} runs, '
                               f'and the listener is built for Keycloak {listener}')
                continue
            self.step(job, 'cedarcli ' + ' '.join(args))
            self.cli(*args)
        self.step(job, 'Check served frontend identities before stopping Java')
        verify_frontends(self.home, DOMAINS[self.target], heads)
        verify_heads(self.home, heads)
        check_worktrees(self.home, self.target, self.inspect(), configured=True)
        self.step(job, 'Restart microservices')
        self.cli('native', 'restart', 'microservices')
        self.step(job, 'Check microservice health, current binaries and served identities')
        self.cli('native', 'status')
        self.cli('native', 'health', '--group', 'microservices')
        self.inspect(runtime=True)
        verify_frontends(self.home, DOMAINS[self.target], heads)
        verify_heads(self.home, heads)
        self.step(job, 'Automated checks passed. Complete browser acceptance.', 'succeeded')

    def publish_staging_success(self, job):
        # Readable to personal staging logins for promotion without an extra sudo
        # session. Never publish logs, environment, paths or repository details.
        require(self.target == 'staging' and job['state'] == 'succeeded', 'Staging has not passed.')
        write_json(self.receipt, {key: job[key] for key in ('id', 'digest', 'release')}, mode=0o644)

    def status(self, run=None):
        if not run:
            if not (self.root / 'latest').exists():
                return {'state': 'idle'}
            run = (self.root / 'latest').read_text()
        require(re.fullmatch(RUN, run), 'Invalid run ID.')
        path = self.root / run / 'status.json'
        require(path.is_file(), 'No such deployment.')
        job = json.loads(path.read_text())
        if job['state'] in ('queued', 'running'):
            # The worker owns this lock until it has written its terminal state.
            with (self.root / 'worker.lock').open('a') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return job
                job = json.loads(path.read_text())
                if job['state'] == 'running' or (job['state'] == 'queued' and time.time() - job['updated'] > 60):
                    job.update(state='failed', step='Worker interrupted. Inspect server before retrying.')
                    write_json(path, job)
        return job

    def start(self, evidence):
        with (self.root / 'start.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            require(self.status()['state'] not in ('queued', 'running'), 'Deployment already active.')
            run = uuid.uuid4().hex
            job = dict(id=run, target=self.target, state='queued', step='Awaiting worker', updated=int(time.time()))
            if self.target == 'production':
                job.update(staging=evidence[0], digest=evidence[1], release=evidence[2])
            else:
                self.receipt.unlink(missing_ok=True)
            directory = self.root / run
            directory.mkdir(mode=0o700)
            snapshot = directory / 'worker.py'
            shutil.copyfile(ENTRY, snapshot)
            snapshot.chmod(0o600)
            write_json(directory / 'status.json', job)
            tmp = self.root / 'latest.tmp'
            tmp.write_text(run)
            tmp.replace(self.root / 'latest')
            try:
                subprocess.run(['/usr/bin/tmux', '-L', 'cedar-deploy-' + run, '-f', '/dev/null',
                                'new-session', '-d', '-s', 'release', '/usr/bin/python3', '-I',
                                str(snapshot), '--work', run],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True)
            except (OSError, subprocess.CalledProcessError):
                job.update(state='failed', step='Unable to launch detached worker.')
                write_json(directory / 'status.json', job)
                raise Refused(job['step'])
            return job

    def work(self, run):
        require(re.fullmatch(RUN, run), 'Invalid run ID.')
        directory = self.root / run
        with (self.root / 'worker.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            job = json.loads((directory / 'status.json').read_text())
            require(job['state'] == 'queued' and (self.root / 'latest').read_text() == run,
                    'Expired deployment request.')
            with (directory / 'deploy.log').open('x') as log:
                os.fchmod(log.fileno(), 0o600)
                os.dup2(log.fileno(), 1)
                os.dup2(log.fileno(), 2)
                try:
                    self.deploy(job)
                except Exception:
                    traceback.print_exc()
                    if self.target == 'staging':
                        self.receipt.unlink(missing_ok=True)
                    self.step(job, job['step'], 'failed')
                    return 1
        return 0

    def request(self, target, action, *args):
        require(target == self.target, 'Wrong deployment host.')
        if action == 'status' and not args:
            return self.status()
        if action == 'check' and not args:
            self.prerequisites()
            return {'state': 'ready'}
        if action in ('start', 'detach'):
            if self.target == 'production':
                require(len(args) == 3 and re.fullmatch(RUN, args[0]) and re.fullmatch(DIGEST, args[1])
                        and re.fullmatch(r'\d+\.\d+\.\d+', args[2]), 'Expected staging run, digest and release.')
            else:
                require(not args, 'Staging takes no arguments.')
            return self.start(args)
        raise Refused('Invalid operation.')

    def run(self, target, action, *args):
        """Follow the accepted run in this sudo session. tmux owns its lifetime."""
        job = self.request(target, action, *args)
        previous = None
        while True:
            state = job['state']
            if job != previous:
                if state == 'ready':
                    print(f'{target}: prerequisites ready. No release fetched or deployed.')
                elif state == 'idle':
                    print(f'{target}: no deployments recorded.')
                else:
                    print(f"{target} {job['id']} {state}: {job['step']}", flush=True)
                    if job.get('digest') and job.get('release'):
                        print(f"Release {job['release']}  SHA-256 {job['digest']}", flush=True)
            if state == 'failed':
                raise Refused(f"Inspect {self.root / job['id'] / 'deploy.log'} as cedar before retrying.")
            if action != 'start' or state == 'succeeded':
                return 0
            if previous is None:
                print(f'Disconnecting leaves this job running. Check with cedarcli deploy {target} --status.',
                      flush=True)
            previous = job
            time.sleep(5)
            job = self.status(job['id'])


def main():
    account = pwd.getpwuid(os.getuid())
    target = TARGETS.get(socket.gethostname().split('.')[0])
    if account.pw_name != 'cedar' or not target:
        sys.exit('Run as cedar on the selected CEDAR host.')
    os.chdir(HOME)
    os.environ.clear()
    os.environ.update(HOME=account.pw_dir, USER='cedar', LOGNAME='cedar', SHELL='/bin/bash',
                      PATH='/usr/local/bin:/usr/bin:/bin', LANG='C.UTF-8', CEDAR_HOME=str(HOME),
                      GIT_TERMINAL_PROMPT='0', GIT_SSH_COMMAND='ssh -o BatchMode=yes -o StrictHostKeyChecking=yes')
    os.umask(0o022)  # nginx must be able to read built files. State lives under a private directory.
    if sys.argv[1:] in (['--inspect'], ['--runtime']):
        sys.path.insert(0, str(HOME / 'cedar-cli'))
        print(json.dumps(inspect_checkout(HOME, target, sys.argv[1] == '--runtime')))
        return 0
    if len(sys.argv) < 3 or sys.argv[1] not in (target, '--work'):
        sys.exit('Wrong deployment host or missing action.')
    server = Deployment(HOME, target)
    if len(sys.argv) == 3 and sys.argv[1] == '--work':
        return server.work(sys.argv[2])
    return server.run(*sys.argv[1:])


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (Refused, OSError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
