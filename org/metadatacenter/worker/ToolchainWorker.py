from rich.console import Console
from rich.markup import escape
from rich.table import Table

from org.metadatacenter.release_support.toolchain import WORKSTATION_TOOLS, ToolchainResolver
from org.metadatacenter.release_support.toolchain_check import statuses
from org.metadatacenter.release_support.toolchain_manifest import MANIFEST_PATH, TOOLCHAIN
from org.metadatacenter.util.InvocationContext import invocation_environment

console = Console()


class ToolchainWorker:
    """Report the host's toolchain against toolchain.json."""

    @staticmethod
    def resolved_environment() -> dict:
        environment = dict(invocation_environment())
        for note in ToolchainResolver(environment, tools=WORKSTATION_TOOLS).resolve():
            console.print(f"Toolchain: {note}", markup=False)
        return environment

    @classmethod
    def check(cls) -> int:
        rows = statuses(cls.resolved_environment())
        table = Table("Tool", "Declared", "Found", "Kind", "Where", title=f"Toolchain ({MANIFEST_PATH.name})")
        for row in rows:
            found = row.found or "missing"
            style = "green" if row.ok else "red"
            table.add_row(row.name, row.declared, f"[{style}]{escape(found)}[/{style}]",
                          row.kind_label, escape(row.where))
        console.print(table)
        for name, reason in TOOLCHAIN.docker_difference_reasons.items():
            console.print(f"image:{name} differs from the native {name} on purpose: {reason}", markup=False)
        drift = [row for row in rows if not row.ok]
        if drift:
            console.print(f"[red]{len(drift)} of {len(rows)} entries differ from {MANIFEST_PATH}.[/red] "
                          "A locked entry is installed on the host; a provisioned one is fetched "
                          "under $CEDAR_HOME/.cedar/toolchains.")
            return 1
        console.print(f"All {len(rows)} entries match {MANIFEST_PATH}.")
        return 0
