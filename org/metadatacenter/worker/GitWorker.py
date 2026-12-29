from concurrent.futures import ThreadPoolExecutor
from org.metadatacenter.util.InvocationContext import invocation_environment
import os
import subprocess
from pathlib import PurePosixPath

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import Progress
from rich.rule import Rule
from rich.style import Style
from rich.table import Table

from org.metadatacenter.config.ReposFactory import ReposFactory
from org.metadatacenter.util.GlobalContext import GlobalContext, UTF_8
from org.metadatacenter.util.RepoResultTriple import RepoResultTriple
from org.metadatacenter.util.ResultTable import ResultTable
from org.metadatacenter.util.Util import Util
from org.metadatacenter.worker.RepoWorker import RepoWorker
from org.metadatacenter.worker.Worker import Worker

console = Console()

GIT_STATUS_CHAR_LIMIT = 300

# How many repositories a command that changes no working tree visits at once. Git spends most of
# each visit waiting on the disk or the remote.
PARALLEL_REPOSITORIES = 8


class GitWorker(Worker):

    def __init__(self):
        super().__init__()

    @staticmethod
    def register_active_repo(triple, table, active_repos, suggestion):
        table.add_row(triple.repo.name,
                      escape(triple.out[0:GIT_STATUS_CHAR_LIMIT]) + '...' if len(triple.out) > 0 else '',
                      "[red]" + escape(triple.err), suggestion)
        active_repos.append(triple.repo)

    def render_status_table(self, result):
        active_repos = []
        table = Table("Repo", "Output", "Error", "Suggested", show_lines=True, title="Repos that require attention")
        cnt = 0
        for triple in result.results:
            # A diverged branch is neither ahead nor behind in git's wording, and a detached HEAD is
            # on no branch at all, so neither would otherwise be named although each needs a hand.
            if "nmerged paths" in triple.out:
                # A stopped merge or rebase lists its conflicts under a heading of their own.
                self.register_active_repo(triple, table, active_repos, "Resolve conflicts, then commit or continue")
                cnt += 1
            elif "have diverged" in triple.out:
                self.register_active_repo(triple, table, active_repos, "Pull with merge or rebase, then push")
                cnt += 1
            elif "HEAD detached" in triple.out or "Not currently on any branch" in triple.out:
                self.register_active_repo(triple, table, active_repos, "Check out develop")
                cnt += 1
            elif "our branch is behind" in triple.out:
                self.register_active_repo(triple, table, active_repos, "Pull")
                cnt += 1
            elif "ntracked files" in triple.out:
                self.register_active_repo(triple, table, active_repos, "Add, Commit, Push")
                cnt += 1
            elif "hanges not staged" in triple.out:
                self.register_active_repo(triple, table, active_repos, "Add, Commit, Push")
                cnt += 1
            elif "hanges to be committed" in triple.out:
                self.register_active_repo(triple, table, active_repos, "Commit, Push")
                cnt += 1
            elif "our branch is ahead of" in triple.out:
                self.register_active_repo(triple, table, active_repos, "Push")
                cnt += 1
            elif len(triple.err) > 0:
                self.register_active_repo(triple, table, active_repos, "Handle error")
                cnt += 1
        if cnt > 0:
            table.caption = str(cnt) + " repos to act on"
            table.style = Style(color="red")
            console.print()
            console.print(table)
        else:
            console.print(Panel("Nothing to add, commit or push, all changes are published", style=Style(color="green")))
        return active_repos

    @staticmethod
    def workspace_repos():
        """The platform's repositories, then each companion checkout present on this host.

        A companion not cloned on this host is left out rather than reported as an error, because
        the platform runs without it.
        """
        companions = [repo for repo in GlobalContext.repos.get_companions()
                      if os.path.isdir(Util.get_wd(repo))]
        return GlobalContext.repos.get_list_top() + companions

    @staticmethod
    def execute_shell_on_all_repos_with_table(command_list=None,
                                              cwd_is_home=False,
                                              headers=None,
                                              show_lines=True,
                                              status_line="Processing",
                                              repo_list=None,
                                              argv=None,
                                              parallel=False,
                                              ):
        """Run one command in every repository and tabulate what each answered.

        `parallel` visits several repositories at once, for a command that leaves every working tree
        as it is. The report keeps the repositories' order either way.
        """
        if (command_list is None) == (argv is None):
            raise ValueError("Provide either shell commands or literal process arguments")
        if headers is None:
            headers = ["Repo", "Output", "Error"]
        result = ResultTable(headers, show_lines)
        if repo_list is None:
            repo_list = GlobalContext.repos.get_list_top()

        # Resolved here because a pool's threads do not see this invocation's context.
        environment = invocation_environment()
        shell = GlobalContext.get_shell()
        directories = [Util.cedar_home if cwd_is_home else Util.get_wd(repo) for repo in repo_list]

        def visit(repo, cwd):
            if argv is None:
                commands = [cmd.format(repo.name) for cmd in command_list]
                arguments = "set -e -o pipefail\n" + "\n".join(commands)
            else:
                arguments = list(argv)
            try:
                process = subprocess.Popen(
                    arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    shell=argv is None, cwd=cwd, executable=shell if argv is None else None, env=environment)
                stdout, stderr = process.communicate()
            except OSError as e:
                return "", "", str(e), -1
            return (stdout.decode(UTF_8, errors="replace").strip(),
                    stderr.decode(UTF_8, errors="replace").strip(), "", process.returncode)

        with Progress() as progress, ThreadPoolExecutor(PARALLEL_REPOSITORIES if parallel else 1) as pool:
            task = progress.add_task("[red]" + status_line + "...", total=len(repo_list))
            visits = pool.map(visit, repo_list, directories) if parallel else map(visit, repo_list, directories)
            for repo in repo_list:
                progress.print(Rule("[bold red]" + repo.name))
                out, err, exception, return_code = next(visits)
                out_data = out
                error_data = ""
                if return_code == 0:
                    out_data += "\n" + err
                else:
                    error_data += "\n" + err
                if exception != "":
                    error_data += "\n" + exception
                out_data = out_data.strip()
                error_data = error_data.strip()
                if return_code != 0 and not error_data:
                    error_data = f"Command exited {return_code}"
                result.add_result(RepoResultTriple(repo, out_data, error_data, return_code))
                progress.print(out_data, markup=False)
                if len(error_data) > 0:
                    progress.print(error_data, markup=False)
                    progress.print(Panel(escape(err), title="[bold yellow]Error", subtitle="[bold yellow]" + repo.name, style=Style(color="red")))
                progress.update(task, advance=1)
        result.print_table()
        return result

    def branch(self):
        return self.execute_shell_on_all_repos_with_table(
            command_list=["git rev-parse --abbrev-ref HEAD"],
            repo_list=self.workspace_repos(),
            headers=["Repo", "Branch", "Error"],
            show_lines=False,
            status_line="Checking",
            parallel=True,
        )

    def pull(self):
        return self.execute_shell_on_all_repos_with_table(
            command_list=["git pull"],
            repo_list=self.workspace_repos(),
            status_line="Pulling",
        )

    def fetch(self):
        return self.execute_shell_on_all_repos_with_table(
            command_list=["git fetch"],
            repo_list=self.workspace_repos(),
            status_line="Fetching",
            parallel=True,
        )

    def _status(self):
        result = self.execute_shell_on_all_repos_with_table(
            command_list=["git status"],
            repo_list=self.workspace_repos(),
            parallel=True,
        )
        return result, self.render_status_table(result)

    def status(self):
        result, _ = self._status()
        return result

    def checkout(self, branch: str):
        # Git 2.34 (Ubuntu 22.04) does not understand checkout's --end-of-options.
        # Reject options explicitly; argv keeps shell metacharacters literal and
        # the trailing -- prevents an unknown branch becoming a path checkout.
        if not branch or branch.startswith('-'):
            raise ValueError('Checkout requires a branch or revision that does not start with a dash')
        return self.execute_shell_on_all_repos_with_table(
            argv=["git", "checkout", branch, "--"],
            status_line="Checking out",
        )

    def clone_docker(self):
        return self.execute_shell_on_all_repos_with_table(
            status_line="Cloning",
            repo_list=GlobalContext.repos.get_for_docker_list(),
            command_list=["git clone " + ReposFactory.git_base + "{0}"],
            cwd_is_home=True,
        )

    def clone_all(self):
        return self.execute_shell_on_all_repos_with_table(
            status_line="Cloning",
            command_list=["git clone " + ReposFactory.git_base + "{0}"],
            cwd_is_home=True,
        )

    def clone_missing(self):
        """Clone the configured repositories this workspace does not have, and put them on main.

        A release that registers a new repository leaves it absent on every host until someone
        clones it by hand. `git pull` cannot surface that as anything but a per-repo error row, and
        the version check has no version to read, so this is the command that closes the gap.

        Top-level repositories only: a sub-repository lives inside its parent's checkout, so a
        missing one means the parent is missing or damaged, which cloning a sibling cannot fix.

        The checkout is deliberate rather than assumed. Deployment hosts build from `main` and the
        release tags live there, but upstream default branches are not uniformly `main`, so clone
        leaves a repository on whatever HEAD it points at. Move to `main` when the remote has one and
        say so plainly when it does not, rather than failing a clone that succeeded.
        """
        missing = [repo for repo in GlobalContext.repos.get_list_top()
                   if not RepoWorker.get_repo_dir_status(repo)]
        if not missing:
            console.print("All configured repositories are present; nothing to clone.")
            return ResultTable(["Repo", "Output", "Error"], False)
        console.print(f"{len(missing)} configured repositories missing: "
                      + ", ".join(repo.name for repo in missing))
        return self.execute_shell_on_all_repos_with_table(
            status_line="Cloning",
            repo_list=missing,
            command_list=[
                "git clone " + ReposFactory.git_base + "{0}",
                'if git -C {0} rev-parse --verify --quiet refs/remotes/origin/main >/dev/null; then'
                '  git -C {0} checkout main;'
                'else'
                '  echo "no origin/main; left on $(git -C {0} rev-parse --abbrev-ref HEAD)";'
                'fi',
            ],
            cwd_is_home=True,
        )

    def next(self):
        result, active_repos = self._status()
        if result.returncode:
            return result
        if len(active_repos) > 0:
            last_repo_path = Util.read_cedar_file('last_git_repo')
            found_idx = -1

            if last_repo_path is not None:
                for idx, repo in enumerate(active_repos):
                    if Util.get_wd(repo) == last_repo_path:
                        found_idx = idx

            found_idx += 1
            if found_idx >= len(active_repos):
                found_idx = 0
            next_repo = active_repos[found_idx]
            path = Util.get_wd(next_repo)
            console.print("Found repo with activity, changing current working directory to: " + path)
            Util.write_cedar_file(Util.LAST_GIT_FILE, path + "\n")
            Util.write_cedar_file(Util.NEXT_GIT_FILE, path + "\n")
        else:
            Util.delete_cedar_file(Util.LAST_GIT_FILE)
            Util.delete_cedar_file(Util.NEXT_GIT_FILE)

        return result

    def remote(self):
        return self.execute_shell_on_all_repos_with_table(
            status_line="Checking remote",
            command_list=["git remote -v"],
            repo_list=self.workspace_repos(),
            parallel=True,
        )

    def list_tag(self):
        return self.execute_shell_on_all_repos_with_table(
            command_list=[
                "echo Local\n" +
                "git --no-pager tag --sort=-creatordate | sed -n '1,4p'\n" +
                "echo Remote\n" +
                "git --no-pager ls-remote --tag --sort=-creatordate | sed -n '1,4p' | awk '{{ print \" \",$2}}'"
            ],
            status_line="Listing tags",
            parallel=True,
        )

    def list_branch(self):
        return self.execute_shell_on_all_repos_with_table(
            command_list=[
                "echo Local\n" +
                "git --no-pager branch --sort=-creatordate | sed -n '1,4p'\n" +
                "echo Remote\n" +
                "git --no-pager branch -r --sort=-creatordate | sed -n '1,4p'"
            ],
            status_line="Listing branches",
            parallel=True,
        )

    def git_add_commit_push(self, comment: str, repo_name: str, paths: list[str]):
        repo = next((candidate for candidate in GlobalContext.repos.get_list_all()
                     if candidate.get_fqn() == repo_name), None)
        if repo is None:
            raise ValueError("Unknown repository: " + repo_name)

        explicit_paths = self._validate_explicit_paths(paths)
        cwd = Util.get_wd(repo)
        result = ResultTable(["Repo", "Output", "Error"], True)

        try:
            changed_paths = self._get_changed_paths(cwd)
            if not changed_paths:
                raise ValueError("Repository has no changes")
            outside_paths = sorted(path for path in changed_paths
                                   if not self._is_covered_by_explicit_path(path, explicit_paths))
            if outside_paths:
                raise ValueError("Refusing to stage because these changes are outside --path: "
                                 + ", ".join(outside_paths))

            output = []
            for command in (
                    ["git", "add", "--", *explicit_paths],
                    ["git", "commit", "-m", comment, "--", *explicit_paths],
                    ["git", "push"],
            ):
                completed = subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=False, env=invocation_environment())
                if completed.stdout.strip():
                    output.append(completed.stdout.strip())
                if completed.returncode != 0:
                    error = completed.stderr.strip() or "Git command failed: " + " ".join(command[:2])
                    result.add_result(RepoResultTriple(repo, "\n".join(output), error, completed.returncode))
                    result.print_table()
                    return result
                if completed.stderr.strip():
                    output.append(completed.stderr.strip())

            result.add_result(RepoResultTriple(repo, "\n".join(output), ""))
        except (OSError, ValueError) as e:
            result.add_result(RepoResultTriple(repo, "", str(e)))

        result.print_table()
        return result

    @staticmethod
    def _validate_explicit_paths(paths: list[str]) -> list[str]:
        if not paths:
            raise ValueError("At least one --path is required")

        explicit_paths = []
        for raw_path in paths:
            path = PurePosixPath(raw_path)
            if (not raw_path.strip() or path.is_absolute() or str(path) == "." or ".." in path.parts
                    or str(path) == ".git" or str(path).startswith(".git/") or raw_path.startswith(":")
                    or any(character in raw_path for character in "*?[")):
                raise ValueError("Path must be an explicit repository-relative file or directory: " + raw_path)
            normalized = str(path)
            if normalized not in explicit_paths:
                explicit_paths.append(normalized)
        return explicit_paths

    @staticmethod
    def _get_changed_paths(cwd: str) -> set[str]:
        commands = (
            ["git", "diff", "--name-only", "--no-renames", "-z"],
            ["git", "diff", "--cached", "--name-only", "--no-renames", "-z"],
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        )
        changed_paths = set()
        for command in commands:
            completed = subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=False, env=invocation_environment())
            if completed.returncode != 0:
                raise ValueError(completed.stderr.strip() or "Unable to inspect repository changes")
            changed_paths.update(path for path in completed.stdout.split("\0") if path)
        return changed_paths

    @staticmethod
    def _is_covered_by_explicit_path(changed_path: str, explicit_paths: list[str]) -> bool:
        changed = PurePosixPath(changed_path)
        return any(changed == PurePosixPath(path) or PurePosixPath(path) in changed.parents
                   for path in explicit_paths)
