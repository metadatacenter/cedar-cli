from org.metadatacenter.util.InvocationContext import invocation_environment
import binascii
import hashlib
import os
import re
import shlex
from pathlib import Path

from rich.console import Console
from rich.style import Style
from rich.table import Table

from org.metadatacenter.config.SubdomainsFactory import SubdomainsFactory
from org.metadatacenter.util import KeycloakRealm
from org.metadatacenter.util.Const import Const
from org.metadatacenter.util.Util import Util
from org.metadatacenter.worker.Worker import Worker

console = Console()


class DevError(ValueError):
    pass


class DevWorker(Worker):

    def __init__(self):
        super().__init__()

    @staticmethod
    def create_directories():
        cedar_home = Path(Util.cedar_home)
        relative_paths = [
            'CEDAR_CA', 'export', 'tmp', 'log/run',
            'log/frontend-bridging', 'log/frontend-cedar', 'log/frontend-content',
            'log/frontend-cee-demo-angular', 'log/frontend-cee-demo-angular-dist',
            'log/frontend-monitoring', 'log/frontend-openview', 'log/frontend-shared',
            'log/frontend-workspace', 'log/frontend-designer',
            'log/server-artifact', 'log/server-auth', 'log/server-bridge', 'log/server-group',
            'log/server-messaging', 'log/server-monitor', 'log/server-open',
            'log/server-repo', 'log/server-resource', 'log/server-terminology', 'log/server-user',
            'log/server-worker', 'log/cadsr-tools', 'log/nginx',
        ]
        for relative_path in relative_paths:
            (cedar_home / relative_path).mkdir(parents=True, exist_ok=True)
        console.print(f"[green]CEDAR working directories are ready under {cedar_home}.[/green]")
        return 0

    @staticmethod
    def add_hosts():
        domain = invocation_environment().get(Const.CEDAR_HOST)
        if not domain:
            raise DevError("CEDAR_HOST is not set. Load a CEDAR profile before adding hostnames.")
        if not re.fullmatch(r"[A-Za-z0-9.-]+", domain):
            raise DevError(f"CEDAR_HOST is not a valid hostname suffix: {domain}")
        host_lines = "\n".join(
            f'    "{name}"'
            for name in SubdomainsFactory.build_subdomains().map
            if name
        )
        command = """
CEDAR_HOSTS=(
__CEDAR_HOST_LINES__
)

# Whether the hosts file already gives the name an address. A slow or refused ping says nothing about
# that, and adding the name again would leave two entries.
listed() {
  awk -v host="$1" '
    { sub(/#.*/, ""); for (i = 2; i <= NF; i++) if (tolower($i) == tolower(host)) found = 1 }
    END { exit !found }' /etc/hosts
}

# `-t` bounds the whole attempt on macOS and `-w` does on Linux.
if [[ "$(uname)" == "Darwin" ]]; then deadline=(-t 5); else deadline=(-w 5); fi

hosts=()
echo "Testing the list of CEDAR hosts:"
for i in "${CEDAR_HOSTS[@]}"
do
  HOST="$i.${CEDAR_HOST}"
  if ! listed "$HOST" && ! ping -c 1 "${deadline[@]}" "$HOST" > /dev/null 2>&1
  then
    echo "Host unknown : $HOST"
    hosts+=("$HOST")
  else
    echo "Host known   : $HOST"
  fi
done

echo

if [[ ${#hosts[@]} == 0 ]];
then
  echo "All CEDAR hosts are known, nothing to do"
else
  echo "Some CEDAR hosts are unknown, we will prompt for your password in order to make modifications to /etc/hosts !"
  echo
  block=$(mktemp)
  trap 'rm -f "$block"' EXIT
  {
    printf "\n# Added by CEDAR install process on %s from here:\n" "$(date +%Y-%m-%d)"
    for i in "${hosts[@]}"; do
      echo "Host unknown, adding to /etc/hosts: $i" >&2
      printf "127.0.0.1\t%s\n" "$i"
    done
    printf "# Added by CEDAR install process until here.\n"
  } > "$block"
  sudo tee -a /etc/hosts < "$block" > /dev/null || exit 1
fi

echo
"""
        return Worker.execute_generic_shell_commands([
            command.replace("__CEDAR_HOST_LINES__", host_lines)
        ],
            title="Adding CEDAR hostnames to /etc/hosts",
        )

    @staticmethod
    def copy_keycloak_listener():
        cedar_home = Path(Util.cedar_home)
        keycloak_home_value = invocation_environment().get('CEDAR_KEYCLOAK_HOME')
        if not keycloak_home_value:
            raise DevError("CEDAR_KEYCLOAK_HOME is not set. Load the target CEDAR profile first.")
        source = cedar_home / 'cedar-keycloak-event-listener' / 'target' / 'cedar-keycloak-event-listener.jar'
        keycloak_home = Path(keycloak_home_value)
        provider_dir = keycloak_home / 'providers'
        build_script = keycloak_home / 'bin' / 'kc.sh'
        missing = []
        if not source.is_file():
            missing.append(str(source))
        if not provider_dir.is_dir():
            missing.append(str(provider_dir))
        if not build_script.is_file():
            missing.append(str(build_script))
        if missing:
            raise DevError(f"Cannot install the Keycloak listener; missing: {', '.join(missing)}")
        DevWorker.require_listener_matches_keycloak(cedar_home, keycloak_home)
        command = (
            f"cp {shlex.quote(str(source))} {shlex.quote(str(provider_dir))}/"
            " && "
            f"{shlex.quote(str(build_script))} build"
        )
        return Worker.execute_generic_shell_commands(
            [command],
            cwd=str(keycloak_home / 'bin'),
            title="Installing the CEDAR Keycloak event listener",
        )

    @staticmethod
    def apply_keycloak_realm(check: bool = False):
        """Bring the workstation's CEDAR realm up to the development seed's sign-in settings."""
        environment = invocation_environment()
        if environment.get('CEDAR_PROFILE') != 'develop':
            raise DevError("The development realm settings apply only under the develop profile, "
                           "never to a staging or production Keycloak.")
        host = environment.get('CEDAR_KEYCLOAK_HOST') or '127.0.0.1'
        if host not in ('127.0.0.1', 'localhost', '::1'):
            raise DevError(f"Keycloak at {host} is not on this machine, and the development realm "
                           "settings apply only to a local one.")
        username = environment.get('CEDAR_KEYCLOAK_ADMIN_USER')
        password = environment.get('CEDAR_KEYCLOAK_ADMIN_PASSWORD')
        if not username or not password:
            raise DevError("CEDAR_KEYCLOAK_ADMIN_USER and CEDAR_KEYCLOAK_ADMIN_PASSWORD must be set.")
        address = f"[{host}]" if ':' in host else host
        port = environment.get('CEDAR_KEYCLOAK_HTTP_PORT') or '8080'
        seed = KeycloakRealm.load_seed(Util.cedar_home)
        api = KeycloakRealm.AdminApi(f"http://{address}:{port}", username, password)
        changes = KeycloakRealm.apply(api, seed, check=check)
        if not changes:
            console.print("The CEDAR realm already matches the development seed's sign-in settings.")
            return 0
        verb = "Differs from the seed" if check else "Applied"
        for summary, *_ in changes:
            console.print(f"{verb}: {summary}")
        return 1 if check else 0

    @staticmethod
    def require_listener_matches_keycloak(cedar_home: Path, keycloak_home: Path):
        """Refuse to install a listener built for another Keycloak major release than the one here.

        The listener is compiled against the Keycloak provider API cedar-parent's keycloak.version
        names, and a provider built for one major release is not one another major release can load.
        Keep the matching listener with each installation, including a rollback installation.
        """
        import re
        from org.metadatacenter.release_support.toolchain_check import _keycloak_version
        pom = cedar_home / 'cedar-parent' / 'pom.xml'
        try:
            match = re.search(r"<keycloak\.version>([^<]+)</keycloak\.version>", pom.read_text())
        except OSError as error:
            raise DevError(f"Cannot read the Keycloak version the listener is built for from {pom}: {error}") from error
        if not match:
            raise DevError(f"{pom} declares no keycloak.version, so the listener's Keycloak is unknown")
        built_for = match.group(1).strip()
        installed = _keycloak_version(keycloak_home)
        if not installed:
            raise DevError(f"Cannot tell which Keycloak is installed at {keycloak_home}; "
                           "neither version.txt nor the keycloak-core jar names it")
        if built_for.split('.')[0] != installed.split('.')[0]:
            raise DevError(
                f"The listener is built for Keycloak {built_for} (cedar-parent keycloak.version), but "
                f"{keycloak_home} runs Keycloak {installed}. A provider built for one major release does "
                "not load in another, so the installed listener was left in place. Install this listener "
                "only after Keycloak itself is upgraded; PROD-DEPLOY-RUNBOOK.md describes the upgrade.")

    @staticmethod
    def generate_api_key(user_id: str):
        """Reproduce the API key of an account the server created before 3 September 2026.

        The server derived each new account's key this way until that date, when it began issuing
        random keys (cedar-microservice-libraries b8da2d21). No salt reproduces a key issued since.

        CEDAR_SALT_API_KEY is optional, and no server reads it any more. Set it to the salt the
        server used when it created the account. Without it, the derivation uses 'saltme'.
        """
        if Const.CEDAR_SALT_API_KEY in invocation_environment():
            salt = invocation_environment()[Const.CEDAR_SALT_API_KEY]
        else:
            salt = 'saltme'

        digest = hashlib.sha256()

        digest.update(salt.encode('utf-8'))
        digest.update(user_id.encode('utf-8'))
        hash_bytes = digest.digest()

        for _ in range(1000):
            digest = hashlib.sha256()
            digest.update(hash_bytes)
            hash_bytes = digest.digest()

        api_key = binascii.hexlify(hash_bytes).decode('utf-8')

        table = Table("Name", "Value", title="Generated CEDAR apiKey")
        table.add_row('userId', user_id)
        table.add_row('apiKey', api_key)
        table.style = Style(color="green")
        console.print(table)
        return api_key
