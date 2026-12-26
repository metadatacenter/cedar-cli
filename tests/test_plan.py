from org.metadatacenter.model.Plan import Plan
from org.metadatacenter.model.Repo import Repo
from org.metadatacenter.model.RepoType import RepoType
from org.metadatacenter.model.TaskType import TaskType


def test_each_task_keeps_decisions_about_its_own_repository():
    """The build operator marks one repository's task as in place, which said so of every other."""
    given = {'force_frontend_build': True}
    plan = Plan('Build')
    plan.add_task('Build', TaskType.NOOP, [Repo('one', RepoType.MISC, []), None, Repo('two', RepoType.MISC, [])], given)
    one, two = plan.tasks
    one.parameters['in_place_frontend_build'] = True
    assert two.parameters == given == {'force_frontend_build': True}
    assert [task.repo.name for task in plan.tasks] == ['one', 'two']


def test_a_task_without_parameters_has_none():
    plan = Plan('Build')
    plan.add_task('Build', TaskType.NOOP, [Repo('one', RepoType.MISC, [])])
    assert plan.tasks[0].parameters == {}
