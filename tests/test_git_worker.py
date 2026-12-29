import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rich.console import Console
from typer.testing import CliRunner

from org.metadatacenter import git as git_commands
from org.metadatacenter.model.Repo import Repo
from org.metadatacenter.model.RepoType import RepoType
from org.metadatacenter.util.InvocationContext import InvocationContext, use_context
from org.metadatacenter.util.Util import Util
from org.metadatacenter.worker.GitWorker import GitWorker


class GitWorkerSafeCommitTest(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.repo = Repo("sample", RepoType.MISC, [])
        self.repo_root = self.root / self.repo.name
        self.remote = self.root / "remote.git"
        self._git("init", "--bare", str(self.remote), cwd=self.root)
        self._git("init", "--initial-branch=develop", str(self.repo_root), cwd=self.root)
        self._git("config", "user.name", "Test User")
        self._git("config", "user.email", "test@example.org")
        (self.repo_root / "allowed.txt").write_text("initial\n")
        (self.repo_root / "outside.txt").write_text("initial\n")
        self._git("add", "--", "allowed.txt", "outside.txt")
        self._git("commit", "-m", "Initial")
        self._git("remote", "add", "origin", str(self.remote))
        self._git("push", "--set-upstream", "origin", "develop")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_comment_is_passed_literally_and_only_explicit_path_is_staged(self):
        comment = "O'Brien {safe}; $(touch injected)"
        (self.repo_root / "allowed.txt").write_text("updated\n")

        with patch.object(Util, "cedar_home", str(self.root)), \
                patch("org.metadatacenter.worker.GitWorker.GlobalContext.repos.get_list_all",
                      return_value=[self.repo]):
            result = GitWorker().git_add_commit_push(comment, self.repo.name, ["allowed.txt"])

        self.assertEqual("", result.results[0].err)
        self.assertEqual(comment, self._git("log", "-1", "--format=%s").stdout.strip())
        self.assertFalse((self.repo_root / "injected").exists())
        remote_subject = self._git(
            "--git-dir", str(self.remote), "log", "-1", "--format=%s", "refs/heads/develop", cwd=self.root
        )
        self.assertEqual(comment, remote_subject.stdout.strip())

    def test_refuses_to_stage_when_another_path_is_dirty(self):
        (self.repo_root / "allowed.txt").write_text("updated\n")
        (self.repo_root / "outside.txt").write_text("also updated\n")

        with patch.object(Util, "cedar_home", str(self.root)), \
                patch("org.metadatacenter.worker.GitWorker.GlobalContext.repos.get_list_all",
                      return_value=[self.repo]):
            result = GitWorker().git_add_commit_push("Safe", self.repo.name, ["allowed.txt"])

        self.assertIn("outside.txt", result.results[0].err)
        staged = self._git("diff", "--cached", "--name-only").stdout.strip()
        self.assertEqual("", staged)
        self.assertEqual("Initial", self._git("log", "-1", "--format=%s").stdout.strip())

    def _git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.repo_root,
            capture_output=True,
            text=True,
            check=True,
        )


class GitReportTest(unittest.TestCase):
    """What the estate-wide commands say about each repository, read from real ones."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repos = [Repo(f"repo-{index}", RepoType.MISC, []) for index in range(12)]
        self.printed = io.StringIO()

    def git(self, repo, *arguments, check=True):
        return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", *arguments],
                              cwd=self.root / repo.name, check=check, capture_output=True, text=True)

    def create(self, repo):
        (self.root / repo.name).mkdir()
        self.git(repo, "init", "--initial-branch=develop")
        (self.root / repo.name / "file").write_text("base\n")
        self.git(repo, "add", "file")
        self.git(repo, "commit", "-m", "Base")

    def run_command(self, command):
        console = Console(file=self.printed, width=200)
        with use_context(InvocationContext(environment={**os.environ, "CEDAR_HOME": str(self.root)})), \
                patch.object(GitWorker, "workspace_repos", return_value=self.repos), \
                patch("org.metadatacenter.worker.GitWorker.GlobalContext.repos.get_list_top",
                      return_value=self.repos), \
                patch("org.metadatacenter.worker.GitWorker.console", console), \
                patch("org.metadatacenter.util.ResultTable.console", console):
            return command(GitWorker())

    def test_list_tag_lists_tags(self):
        self.repos = self.repos[:1]
        self.create(self.repos[0])
        self.git(self.repos[0], "tag", "release-1.2.3")
        self.git(self.repos[0], "remote", "add", "origin", ".")
        output = self.run_command(lambda worker: worker.list_tag()).results[0].out
        local, remote = output.split("Remote")
        self.assertIn("release-1.2.3", local)
        self.assertNotIn("develop", local)
        self.assertIn("refs/tags/release-1.2.3", remote)

    def test_list_branch_lists_local_and_remote_branches(self):
        self.repos = self.repos[:1]
        self.create(self.repos[0])
        self.git(self.repos[0], "update-ref", "refs/remotes/origin/release", "HEAD")
        output = self.run_command(lambda worker: worker.list_branch()).results[0].out
        local, remote = output.split("Remote")
        self.assertIn("develop", local)
        self.assertNotIn("release", local)
        self.assertIn("origin/release", remote)

    def test_clone_brings_every_repository_and_reports_the_one_that_fails(self):
        published = self.root / "published"
        published.mkdir()
        for repo in self.repos[:2]:
            self.create(repo)
            (self.root / repo.name).rename(published / repo.name)
        self.repos = self.repos[:3]
        with patch("org.metadatacenter.worker.GitWorker.ReposFactory.git_base", f"{published}/"):
            result = self.run_command(lambda worker: worker.clone_all())
        self.assertEqual([0, 0, 128], [row.returncode for row in result.results])
        self.assertEqual(1, result.returncode)
        self.assertEqual("base\n", (self.root / self.repos[1].name / "file").read_text())
        self.assertIn(self.repos[2].name, result.results[2].err)

    def test_clone_docker_clones_only_what_the_docker_stack_needs(self):
        with patch.object(GitWorker, "execute_shell_on_all_repos_with_table") as visit:
            GitWorker().clone_docker()
        cloned = visit.call_args.kwargs["repo_list"]
        self.assertTrue(cloned)
        self.assertTrue(all(repo.for_docker for repo in cloned))

    def test_the_clone_and_list_commands_exit_with_what_the_worker_found(self):
        for arguments, method in ((["clone", "all"], "clone_all"), (["clone", "docker"], "clone_docker"),
                                  (["list", "branch"], "list_branch"), (["list", "tag"], "list_tag")):
            with self.subTest(command=arguments), \
                    patch.object(GitWorker, method, return_value=subprocess.CompletedProcess([], 5)) as called:
                result = CliRunner().invoke(git_commands.app, arguments)
                called.assert_called_once_with()
                self.assertEqual(5, result.exit_code)

    def test_repositories_visited_at_once_are_reported_in_their_own_order(self):
        for index, repo in enumerate(self.repos):
            self.create(repo)
            self.git(repo, "checkout", "-b", f"branch-{index}")
        result = self.run_command(lambda worker: worker.branch())
        self.assertEqual([(repo.name, f"branch-{index}") for index, repo in enumerate(self.repos)],
                         [(row.repo.name, row.out) for row in result.results])
        self.assertEqual({0}, {row.returncode for row in result.results})

    def test_a_stopped_merge_asks_for_its_conflicts_to_be_resolved(self):
        self.repos = self.repos[:1]
        repo = self.repos[0]
        self.create(repo)
        self.git(repo, "branch", "other")
        for branch in ("develop", "other", "develop"):
            self.git(repo, "checkout", branch)
            (self.root / repo.name / "file").write_text(f"{branch}\n")
            self.git(repo, "commit", "--allow-empty", "-am", f"Change on {branch}")
        self.git(repo, "merge", "other", check=False)
        self.run_command(lambda worker: worker.status())
        self.assertIn("Resolve conflicts", self.printed.getvalue())

    def test_output_that_reads_like_console_markup_or_is_not_text_is_shown_as_it_is(self):
        self.repos = self.repos[:1]
        self.create(self.repos[0])
        shown = self.run_command(lambda worker: worker.execute_shell_on_all_repos_with_table(
            command_list=["printf '[/red] caf\\351'"], repo_list=self.repos))
        self.assertEqual("[/red] caf\ufffd", shown.results[0].out)
        self.assertIn("[/red] caf\ufffd", self.printed.getvalue())


class GitCommandContractTest(unittest.TestCase):

    @patch("org.metadatacenter.git.git_worker.git_add_commit_push")
    def test_command_requires_repo_and_repeated_explicit_paths(self, add_commit_push):
        add_commit_push.return_value.results = []
        runner = CliRunner()

        result = runner.invoke(git_commands.app, [
            "add-commit-push", "message", "--repo", "sample",
            "--path", "one.txt", "--path", "dir/two.txt",
        ])

        self.assertEqual(0, result.exit_code, result.output)
        add_commit_push.assert_called_once_with("message", "sample", ["one.txt", "dir/two.txt"])


if __name__ == "__main__":
    unittest.main()
