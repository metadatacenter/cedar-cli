"""Deploy via the operator's personal SSH login and an interactive sudo terminal."""
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys

from org.metadatacenter import deploy_server
from org.metadatacenter.util.Util import Util


class DeployError(RuntimeError):
    pass


HOSTS = {'staging': 'cedr-stg-app-07.stanford.edu', 'production': 'cedr-prd-app-07.stanford.edu'}


def remote_command(target, action, evidence=()):
    """Send a snapshot, so even the first deployment needs no preinstalled helper.

    Both here-documents are literal. The remote shell supplies the script on stdin,
    while sudo reads its password directly from /dev/tty. No password goes through Python.
    """
    source = Path(deploy_server.__file__).read_text()
    if any(marker in source.splitlines() for marker in ('CEDAR_LAUNCH', 'CEDAR_SCRIPT')):
        raise DeployError('Unexpected deployment script delimiter.')
    arguments = shlex.join([target, action, *evidence])
    return f"""exec sudo -iu cedar -- /bin/bash -s -- {arguments} <<'CEDAR_LAUNCH'
set -eu
umask 077
dir=$(mktemp -d /tmp/cedar-deploy.XXXXXXXX)
trap 'rm -f "$dir/worker.py"; rmdir "$dir"' EXIT
cat > "$dir/worker.py" <<'CEDAR_SCRIPT'
{source}
CEDAR_SCRIPT
/usr/bin/python3 -I "$dir/worker.py" "$@" </dev/null
CEDAR_LAUNCH
"""


class DeployWorker:
    def __init__(self, target, user=None):
        self.target = target
        self.host = HOSTS[target]
        self.key = Path.home() / '.local/share/cedar/ssh' / f'id_ed25519_{target}'
        config = Path(Util.cedar_home) / '.cedar/deploy-user'
        self.user = user or (config.read_text().strip() if config.is_file() else '')
        if self.user and not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_.-]*', self.user):
            raise DeployError('Invalid SUNet ID. Supply just the username with --user.')

    def plan(self):
        return '\n'.join([
            f"Plan only for {self.target} at {self.user or '<SUNet ID>'}@{self.host}",
            f'Personal SSH key: {self.key}',
            'Use an interactive sudo -iu cedar prompt. Follow the detached worker in the same session.',
            ('Require staging success for the same commits and typed production confirmation.'
             if self.target == 'production' else 'Only the three staging domain overrides may differ from HEAD.'),
            'Verify native/server, main checkouts and release tags. Fetch and fast-forward to pinned commits.',
            'Configure domains, check versions and CEE pins, clean Maven, build Java, install listener.',
            'Build server frontends, configure domains and verify served build identities.',
            'Restart microservices, verify health and current binaries. Leave nginx running.',
            'Use the manual runbook for migrations, infrastructure changes and browser acceptance.',
        ])

    def ssh(self, *, terminal):
        if not self.user:
            raise DeployError('Specify --user SUNETID or put your SUNet ID in $CEDAR_HOME/.cedar/deploy-user.')
        if not self.key.is_file():
            raise DeployError(f'Missing personal SSH key {self.key}. See DEPLOYMENT-RUNBOOK.md.')
        args = ['ssh', '-t' if terminal else '-T', '-S', 'none', '-F', '/dev/null', '-i', str(self.key)]
        options = ['BatchMode=yes', 'IdentitiesOnly=yes', 'IdentityAgent=none',
                   'PreferredAuthentications=publickey', 'ForwardAgent=no', 'ClearAllForwardings=yes',
                   'StrictHostKeyChecking=yes', 'UpdateHostKeys=no', 'ConnectTimeout=12']
        if sys.platform == 'darwin':
            options.append('UseKeychain=yes')
        for option in options:
            args.extend(['-o', option])
        return [*args, f'{self.user}@{self.host}']

    def staging_evidence(self):
        # Read only the public success record. No second sudo prompt on staging.
        stage = DeployWorker('staging', self.user)
        path = deploy_server.HOME / '.cedar' / deploy_server.RECEIPT
        command = (f'test "$(hostname -s)" = "{stage.host.split(".")[0]}" && '
                   f'test "$(stat -c %U:%a {path})" = cedar:644 && cat {path}')
        try:
            result = subprocess.run([*stage.ssh(terminal=False), command], stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=30, check=True)
            staged = json.loads(result.stdout)
        except (subprocess.SubprocessError, ValueError) as error:
            raise DeployError('Cannot verify staging success. Check cedarcli deploy staging --status.') from error
        if (not isinstance(staged, dict) or set(staged) != {'id', 'digest', 'release'}
                or not all(isinstance(value, str) for value in staged.values())
                or not re.fullmatch(deploy_server.RUN, staged['id'])
                or not re.fullmatch(deploy_server.DIGEST, staged['digest'])
                or not re.fullmatch(r'\d+\.\d+\.\d+', staged['release'])):
            raise DeployError('Invalid staging release record.')
        return staged

    def run(self, action):
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise DeployError('Run this command in an interactive terminal for the sudo password prompt.')
        ssh = self.ssh(terminal=True)
        evidence = ()
        if self.target == 'production' and action in ('start', 'detach'):
            staged = self.staging_evidence()
            print(f"Staging {staged['id']} succeeded. Source SHA-256 {staged['digest']}")
            phrase = f"deploy production {staged['release']}"
            if input(f'After browser acceptance, type "{phrase}" to confirm: ') != phrase:
                raise DeployError('Production deployment cancelled.')
            evidence = (staged['id'], staged['digest'], staged['release'])
        print(f'{self.user}@{self.host} → cedar ({action})', flush=True)
        # Inherit the actual terminal. Never capture, pipe or replay sudo input.
        result = subprocess.run([*ssh, remote_command(self.target, action, evidence)])
        if result.returncode:
            raise DeployError(f'{self.target} command exited with {result.returncode}. '
                              'Check --status before retrying a deployment.')
