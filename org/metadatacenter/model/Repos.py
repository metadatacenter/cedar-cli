from typing import List

from rich.console import Console

from org.metadatacenter.model.Repo import Repo
from org.metadatacenter.model.RepoRelation import RepoRelation
from org.metadatacenter.model.RepoRelationType import RepoRelationType
from org.metadatacenter.model.RepoType import RepoType
from org.metadatacenter.util.Util import Util

console = Console()


class Repos:
    def __init__(self):
        self.map = {}
        self.relations: List[RepoRelation] = []
        self.companions: List[Repo] = []

    def add_repo(self, repo):
        name = repo.name
        if name in self.map:
            console.log("Repo already present in registry:" + name)
        else:
            self.map[name] = repo

    def add_companion(self, repo: Repo):
        """Register a checkout the git commands keep in step and no train or release includes."""
        self.companions.append(repo)

    def get_companions(self) -> List[Repo]:
        return list(self.companions)

    def get_java_companions(self) -> List[Repo]:
        """The companions the full Java build builds after the platform."""
        return [repo for repo in self.companions if repo.repo_type == RepoType.JAVA]

    def add_relation(self, relation: RepoRelation):
        self.relations.append(relation)

    def get_relations(self, source_repo: Repo, relation_type: RepoRelationType) -> list[RepoRelation]:
        rels = []
        for rel in self.relations:
            if rel.source_repo.get_fqn() == source_repo.get_fqn() and rel.relation_type == relation_type:
                rels.append(rel)
        return rels

    def get_list_top(self) -> List[Repo]:
        return list(self.map.values())

    def get_list_all(self) -> List[Repo]:
        repos = []
        for name, repo in self.map.items():
            repos.append(repo)
            if len(repo.sub_repos) > 0:
                for sub_repo in repo.sub_repos:
                    repos.append(sub_repo)
        return repos

    def get_for_docker_list(self) -> List[Repo]:
        return [repo for repo in list(self.map.values()) if repo.for_docker is True]

    def get_parent(self) -> List[Repo]:
        for name, repo in self.map.items():
            if repo.repo_type == RepoType.JAVA_WRAPPER and "parent" in repo.name:
                return [repo]
        return []

    def get_libraries(self) -> List[Repo]:
        for name, repo in self.map.items():
            if repo.repo_type == RepoType.JAVA_WRAPPER and "libraries" in repo.name:
                return [repo]
        return []

    def get_project(self) -> List[Repo]:
        for name, repo in self.map.items():
            if repo.repo_type == RepoType.JAVA_WRAPPER and "project" in repo.name:
                return [repo]
        return []

    def get_clients(self) -> List[Repo]:
        for name, repo in self.map.items():
            if repo.repo_type == RepoType.JAVA_WRAPPER and "clients" in repo.name:
                return [repo]
        return []

    def get_frontends(self) -> List[Repo]:
        repos = []
        for name, repo in self.map.items():
            if repo.is_frontend:
                repos.append(repo)
        return repos

    def get_split_frontends(self) -> List[Repo]:
        return [self.map[name] for name in ("cedar-workspace", "cedar-template-designer")]

    def get_server_frontends(self) -> List[Repo]:
        """Every frontend whose served tree a native host generates from its own checkout.

        The monolith belongs with the two split applications here. It was left out while its build
        was the one step of a deploy nobody had wrapped, which is also why it is the only served
        payload without a build-info identity.
        """
        return [self.map[name] for name in
                ("cedar-template-editor", "cedar-workspace", "cedar-template-designer")]

    def get_release_all(self) -> List[Repo]:
        repos = []
        repos = repos + Util.get_flat_repo_list_pre_post(self.get_parent())
        repos = repos + Util.get_flat_repo_list_pre_post(self.get_libraries())
        repos = repos + Util.get_flat_repo_list_pre_post(self.get_project())
        repos = repos + Util.get_flat_repo_list_pre_post(self.get_clients())
        repos = repos + Util.get_flat_repo_list_pre_post(self.get_frontends())
        placed = set(repos)
        remainder = [repo for repo in self.get_list_all() if repo not in placed]
        repos = repos + remainder
        repos = [repo for repo in repos if not repo.skip_from_release]
        return repos
