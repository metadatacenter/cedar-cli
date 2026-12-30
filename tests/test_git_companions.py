import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from org.metadatacenter.config.ReposFactory import ReposFactory
from org.metadatacenter.model.Repo import Repo
from org.metadatacenter.model.RepoType import RepoType
from org.metadatacenter.util.Util import Util
from org.metadatacenter.worker.GitWorker import GitWorker

MCP_SERVERS = ["bioportal-term-mcp", "cedar-artifact-mcp", "cedar-artifact-rest-mcp", "cedar-cee-mcp"]


class CompanionRegistryTest(unittest.TestCase):

    def setUp(self):
        self.repos = ReposFactory.build_repos()

    def test_the_mcp_servers_are_companions_under_mcp(self):
        self.assertEqual([f"mcp/{name}" for name in MCP_SERVERS],
                         [repo.get_fqn() for repo in self.repos.get_companions()])

    def test_only_the_servers_written_in_java_join_the_java_build(self):
        self.assertEqual(["cedar-artifact-mcp", "cedar-artifact-rest-mcp", "cedar-cee-mcp"],
                         [repo.name for repo in self.repos.get_java_companions()])

    def test_no_platform_version_or_release_list_includes_a_companion(self):
        companions = set(self.repos.get_companions())
        for listing in (self.repos.get_list_top(), self.repos.get_list_all(),
                        self.repos.get_release_all(), self.repos.get_frontends()):
            self.assertFalse(companions & set(listing))


class CompanionGitTest(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        container = Repo("mcp", RepoType.MISC, [])
        self.present = Repo("present-mcp", RepoType.MISC, [])
        self.absent = Repo("absent-mcp", RepoType.MISC, [])
        container.add_sub_repo(self.present)
        container.add_sub_repo(self.absent)
        self.remote = self.root / "remote.git"
        self.checkout = self.root / "mcp" / "present-mcp"
        self.other = self.root / "other"
        self._git("init", "--bare", "--initial-branch=main", str(self.remote), cwd=self.root)
        self._git("clone", str(self.remote), str(self.other), cwd=self.root)
        self._commit(self.other, "first.txt", "Initial")
        self._git("push", "origin", "main", cwd=self.other)
        self.checkout.parent.mkdir()
        self._git("clone", str(self.remote), str(self.checkout), cwd=self.root)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _companions(self):
        return patch.object(Util, "cedar_home", str(self.root)), \
            patch("org.metadatacenter.worker.GitWorker.GlobalContext.repos.get_list_top", return_value=[]), \
            patch("org.metadatacenter.worker.GitWorker.GlobalContext.repos.get_companions",
                  return_value=[self.present, self.absent])

    def test_only_a_companion_cloned_here_is_visited(self):
        home, top, companions = self._companions()
        with home, top, companions:
            self.assertEqual([self.present], GitWorker.workspace_repos())

    def test_pull_fast_forwards_a_companion_that_fell_behind(self):
        self._commit(self.other, "second.txt", "Second")
        self._git("push", "origin", "main", cwd=self.other)
        expected = self._git("rev-parse", "HEAD", cwd=self.other).stdout.strip()

        home, top, companions = self._companions()
        with home, top, companions:
            result = GitWorker().pull()

        self.assertEqual(0, result.returncode)
        self.assertEqual(["present-mcp"], [triple.repo.name for triple in result.results])
        self.assertEqual(expected, self._git("rev-parse", "HEAD", cwd=self.checkout).stdout.strip())

    def test_status_names_a_companion_that_is_behind(self):
        self._commit(self.other, "second.txt", "Second")
        self._git("push", "origin", "main", cwd=self.other)

        home, top, companions = self._companions()
        with home, top, companions:
            GitWorker().fetch()
            _, active = GitWorker()._status()

        self.assertEqual([self.present], active)

    def _commit(self, cwd, name, message):
        (cwd / name).write_text(message + "\n")
        self._git("add", "--", name, cwd=cwd)
        self._git("-c", "user.name=Test User", "-c", "user.email=test@example.org",
                  "commit", "-m", message, cwd=cwd)

    def _git(self, *args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


if __name__ == "__main__":
    unittest.main()
