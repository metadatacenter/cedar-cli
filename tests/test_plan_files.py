import json
from pathlib import Path
from unittest.mock import patch

from org.metadatacenter.executor.PlanExecutor import PlanExecutor
from org.metadatacenter.model.Plan import Plan
from org.metadatacenter.model.PlanTask import PlanTask
from org.metadatacenter.model.Repo import Repo
from org.metadatacenter.model.RepoType import RepoType
from org.metadatacenter.model.TaskType import TaskType
from org.metadatacenter.util.Util import Util


def test_a_dumped_plan_names_its_repositories_and_runs_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    parent = Repo('cedar-frontend', RepoType.ANGULAR, [])
    nested = Repo('app', RepoType.ANGULAR, [])
    parent.add_sub_repo(nested)
    task = PlanTask('Build', TaskType.SHELL, nested)
    task.command_list = ['npm ci', 'npm run build']
    plan = Plan('Example')
    plan.tasks.append(task)

    with patch('org.metadatacenter.executor.PlanExecutor.console'), \
            patch.object(PlanExecutor, 'start_long_execution') as execute:
        PlanExecutor().execute(plan, dry_run=False, dump_plan=True)
        saved = Path(Util.get_cedar_file(Util.LAST_PLAN_JSON_FILE)).read_text()
        script = Path(Util.get_cedar_file(Util.LAST_PLAN_SCRIPT_FILE)).read_text()

    execute.assert_not_called()
    (entry,) = json.loads(saved)['tasks']
    assert entry['name'] == 'Build'
    assert entry['repo']['full_name'] == nested.get_fqn()
    assert 'npm ci' in script and 'npm run build' in script
