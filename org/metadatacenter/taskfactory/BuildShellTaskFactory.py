from pathlib import Path
import shlex

from org.metadatacenter.java_clients import CLIENTS, platform_version
from org.metadatacenter.util.InvocationContext import current_context
from org.metadatacenter.util.Util import Util
from org.metadatacenter.model.PlanTask import PlanTask
from org.metadatacenter.model.Repo import Repo
from org.metadatacenter.model.TaskType import TaskType


class BuildShellTaskFactory:

    def __init__(self):
        super().__init__()

    @staticmethod
    def maven_command(repo: Repo | None = None, *, goal='install', executable='./mvnw'):
        context = current_context()
        threads = context.settings.maven_threads
        command = f'{executable} clean {goal}' + (f' -T {threads}' if threads > 1 else '')
        # Scope the override to local installs. CI, train and publication commands
        # supply their own settings and must not inherit a workstation's choice.
        settings = context.environment.get('CEDAR_MAVEN_BUILD_SETTINGS')
        if settings:
            if not Path(settings).is_absolute() or not Path(settings).is_file():
                raise ValueError('CEDAR_MAVEN_BUILD_SETTINGS must name an existing absolute settings file')
            command += ' --settings ' + shlex.quote(settings)
        if repo is not None and repo.get_fqn() in CLIENTS:
            home = Path(Util.cedar_home)
            if (home / 'cedar-parent/pom.xml').is_file():
                command += f' -Dcedar.version={platform_version(home)}'
        return command

    @classmethod
    def maven_clean_install(cls, repo: Repo) -> PlanTask:
        task = PlanTask("Maven clean install", TaskType.SHELL, repo)
        task.command_list = [cls.maven_command(repo)]
        return task

    @classmethod
    def maven_clean_install_skip_tests(cls, repo: Repo) -> PlanTask:
        task = PlanTask("Maven clean install skip tests", TaskType.SHELL, repo)
        task.command_list = [cls.maven_command(repo) + ' -DskipTests']
        return task

    @classmethod
    def npm_ci_legacy_ng_build(cls, repo: Repo) -> PlanTask:
        task = PlanTask("NPM clean install, NG build", TaskType.SHELL, repo)
        task.command_list = ['npm ci --legacy-peer-deps', 'ng build --configuration=production']
        return task

    @classmethod
    def repo_build_commands(cls, repo: Repo) -> PlanTask:
        task = PlanTask("Repo-specific build", TaskType.SHELL, repo)
        task.command_list = list(repo.build_command_list)
        return task

    @classmethod
    def repo_server_build_commands(cls, repo: Repo) -> PlanTask:
        task = PlanTask("Repo-specific server payload build", TaskType.SHELL, repo)
        task.command_list = list(repo.server_build_command_list)
        return task

    @classmethod
    def npm_ci(cls, repo: Repo) -> PlanTask:
        task = PlanTask("NPM clean install", TaskType.SHELL, repo)
        task.command_list = ['npm ci']
        return task

    @classmethod
    def npm_run_build(cls, repo: Repo) -> PlanTask:
        task = PlanTask("NPM run build", TaskType.SHELL, repo)
        task.command_list = ['npm run build']
        return task

    @classmethod
    def copy_src_content_to_dest(cls, source_path: str, target_path: str, repo: Repo) -> PlanTask:
        task = PlanTask("Copy source directory content into destination directory", TaskType.SHELL, repo)
        command = "cp -a " + source_path + " " + target_path
        task.command_list = [command]
        return task

    @classmethod
    def cat_src_content_to_dest(cls, source_path: str, target_path: str, repo: Repo) -> PlanTask:
        task = PlanTask("Cat source directory content into destination directory", TaskType.SHELL, repo)
        command = "cat " + source_path + " > " + target_path
        task.command_list = [command]
        return task

    @classmethod
    def noop(cls, repo: Repo) -> PlanTask:
        task = PlanTask("Nothing to do", TaskType.SHELL, repo)
        task.command_list = ['echo "Nothing to do"']
        return task
