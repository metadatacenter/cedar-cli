from rich.console import Console

from org.metadatacenter.model.Repo import Repo
from org.metadatacenter.model.TaskType import TaskType
from org.metadatacenter.operator.Operator import Operator

console = Console()


class Plan:
    def __init__(self, name: str):
        self.name = name
        self.tasks = []
        self.node_id = None

    def add_task(self, name: str, task_type: TaskType, repo_list: list[Repo], parameters: dict = None):
        from org.metadatacenter.model.PlanTask import PlanTask
        # Expansion records decisions about one repository in its task, so no two tasks share them.
        added = [PlanTask(name, task_type, repo, dict(parameters or {})) for repo in repo_list if repo]
        self.tasks.extend(added)
        Plan.expand_tasks(added)

    def add_task_as_task(self, task):
        if task is not None:
            self.tasks.append(task)
            Plan.expand_tasks([task])

    def add_task_as_task_no_expand(self, task):
        self.tasks.append(task)

    @staticmethod
    def expand_tasks(tasks):
        for task in tasks:
            Operator.expand_task(task)

    def get_max_depth(self):
        return self.get_max_depth_recursively(self, 0)

    def get_max_depth_recursively(self, plan: 'Plan', depth):
        max_depth = 0
        for task in plan.tasks:
            max_depth = max(max_depth, self.get_max_depth_recursively(task, depth))
        return max_depth + 1

    def set_node_id(self, node_id: int):
        self.node_id = node_id
