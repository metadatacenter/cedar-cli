import typer
from rich.console import Console

from org.metadatacenter.util.CliResult import exit_on_failure
from org.metadatacenter.worker.DevWorker import DevError, DevWorker

console = Console()

app = typer.Typer(no_args_is_help=True)


def run_dev_action(action):
    try:
        exit_on_failure(action())
    except (DevError, KeyError, OSError, ValueError) as error:
        console.print(f"[red]{error}[/red]")
        raise typer.Exit(code=1)


@app.command("create-directories")
def create_directories():
    """Create the local log, cache, export, certificate, and temporary directories."""
    run_dev_action(DevWorker.create_directories)


@app.command("add-hosts")
def add_hosts():
    """Add missing CEDAR development hostnames to /etc/hosts."""
    run_dev_action(DevWorker.add_hosts)


@app.command("copy-keycloak-listener")
def copy_keycloak_listener():
    """Install the built CEDAR event listener into the configured Keycloak."""
    run_dev_action(DevWorker.copy_keycloak_listener)


@app.command("keycloak-realm")
def keycloak_realm(check: bool = typer.Option(False, "--check",
                                              help="Report differences from the seed without changing the realm")):
    """Apply the development seed's sign-in settings to the running CEDAR realm.

    Keycloak imports the realm seed only when it creates the realm. This brings an existing realm to
    the seed's code and token lifetimes, adds the test scripts' client cedar-e2e, and limits the web
    client cedar-angular-app to the authorization-code flow with PKCE.
    """
    run_dev_action(lambda: DevWorker.apply_keycloak_realm(check))


@app.command("generate-api-key")
def generate_api_key(user_id: str = typer.Argument(..., help="The account's CEDAR user identifier")):
    """Derive the API key the server gave an account created before its keys became random.

    CEDAR_SALT_API_KEY is optional, and no server reads it any more. Set it to the salt the
    server used when it created the account. Without it, the derivation uses 'saltme'.
    """
    run_dev_action(lambda: DevWorker.generate_api_key(user_id))
