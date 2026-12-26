import shlex

from org.metadatacenter.util.Util import Util
from org.metadatacenter.worker.Worker import Worker
from org.metadatacenter.worker.NativeWorker import NativeWorker


class StopInfrastructureWorker(Worker):

    def __init__(self):
        super().__init__()

    @staticmethod
    def all():
        with NativeWorker.lifecycle_lock():
            return Worker.execute_generic_shell_commands(
                ["source " + shlex.quote(Util.get_bash_script_path('stop-infrastructure-all.sh'))],
                title="Stopping native infrastructure services",
            )

    @staticmethod
    def keycloak():
        with NativeWorker.lifecycle_lock():
            return Worker.execute_generic_shell_commands(
                ["source " + shlex.quote(Util.get_bash_script_path('stop-infrastructure-keycloak.sh'))],
                title="Stopping native Keycloak service",
            )
