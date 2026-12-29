import threading
import unittest
from unittest import mock

from org.metadatacenter.model.Repo import Repo
from org.metadatacenter.model.RepoType import RepoType
from org.metadatacenter.util.InvocationContext import InvocationContext, invocation_environment, use_context
from org.metadatacenter.util.SnapshotFreshness import SnapshotFinding, SnapshotState, parse_commit_time
from org.metadatacenter.worker.SnapshotWorker import SnapshotWorker


def commit(sha, date, *files):
    return {"sha": sha, "commit": {"committer": {"date": date}}, "files": [{"filename": f} for f in files]}


class SnapshotWorkerCommitTest(unittest.TestCase):

    def answers(self, by_path):
        return mock.patch.object(SnapshotWorker, "_gh_json", side_effect=lambda path: by_path.get(path))

    def test_a_head_commit_that_changes_the_artifact_is_the_only_one_read(self):
        head = commit("a", "2026-10-15T04:17:57Z", "pom.xml")
        with self.answers({"repos/metadatacenter/r/commits/develop": head}) as gh:
            self.assertEqual((parse_commit_time("2026-10-15T04:17:57Z"), 0), SnapshotWorker._committed_at("r"))
        self.assertEqual(1, gh.call_count)

    def test_commits_that_change_only_ci_are_passed_over(self):
        head = commit("c", "2026-10-15T04:17:57Z", ".github/workflows/ci.yml")
        middle = commit("b", "2026-10-12T00:00:00Z", "README.md")
        source = commit("a", "2026-10-09T05:33:30Z", "pom.xml")
        listing = [{"sha": "c"}, {"sha": "b"}, {"sha": "a"}]
        with self.answers({
            "repos/metadatacenter/r/commits/develop": head,
            "repos/metadatacenter/r/commits?sha=develop&per_page=20": listing,
            "repos/metadatacenter/r/commits/b": middle,
            "repos/metadatacenter/r/commits/a": source,
        }):
            self.assertEqual((parse_commit_time("2026-10-09T05:33:30Z"), 2), SnapshotWorker._committed_at("r"))

    def test_without_a_commit_that_changes_the_artifact_the_head_is_compared(self):
        head = commit("b", "2026-10-15T04:17:57Z", ".github/workflows/ci.yml")
        with self.answers({
            "repos/metadatacenter/r/commits/develop": head,
            "repos/metadatacenter/r/commits?sha=develop&per_page=20": [{"sha": "b"}],
        }):
            self.assertEqual((parse_commit_time("2026-10-15T04:17:57Z"), 0), SnapshotWorker._committed_at("r"))

    def test_an_unreadable_head_is_unreadable(self):
        with self.answers({}):
            self.assertEqual((None, 0), SnapshotWorker._committed_at("r"))


class SnapshotReportTest(unittest.TestCase):

    def test_repositories_read_at_once_are_reported_by_name_with_this_invocations_environment(self):
        """Every read waits on Nexus and GitHub, and forty of them one after another took minutes."""
        repositories = [Repo(f"cedar-{index:02d}", RepoType.JAVA, []) for index in reversed(range(12))]
        together = threading.Barrier(2, timeout=10)
        environments = []

        def evaluate(repository, version, _grace, _nexus):
            environments.append(invocation_environment().get("MARKER"))
            if repository in ("cedar-00", "cedar-01"):
                together.wait()
            state = SnapshotState.BEHIND if repository == "cedar-07" else SnapshotState.CURRENT
            return SnapshotFinding(repository, state, "detail")

        with use_context(InvocationContext(environment={"MARKER": "here", "PATH": ""})), \
                mock.patch("org.metadatacenter.worker.SnapshotWorker.shutil.which", return_value="/gh"), \
                mock.patch("org.metadatacenter.worker.SnapshotWorker.GlobalContext.repos") as repos, \
                mock.patch("org.metadatacenter.worker.SnapshotWorker.console") as console, \
                mock.patch.object(SnapshotWorker, "_evaluate_repository", side_effect=evaluate):
            repos.get_list_all.return_value = repositories
            self.assertEqual(1, SnapshotWorker.check_snapshots(version="1.0.0-SNAPSHOT"))
        table = console.print.call_args_list[0].args[0]
        self.assertEqual([f"cedar-{index:02d}" for index in range(12)], list(table.columns[0].cells))
        self.assertIn("cedar-07", table.caption)
        self.assertEqual({"here"}, set(environments))


if __name__ == "__main__":
    unittest.main()
