import subprocess

from org.metadatacenter.util.InvocationContext import InvocationContext, use_context
from org.metadatacenter.util.git_output import git_output


def test_an_answer_is_stripped_and_a_failure_is_none(tmp_path):
    subprocess.run(['git', 'init', '--quiet', '--initial-branch', 'develop', str(tmp_path)], check=True)
    assert git_output(tmp_path, ['symbolic-ref', '--short', 'HEAD']) == 'develop'
    assert git_output(tmp_path, ['rev-parse', '--verify', 'develop']) is None
    assert git_output(tmp_path / 'absent', ['status']) is None


def test_git_runs_with_the_invocation_s_variables_and_the_caller_s(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(subprocess, 'run', lambda command, **options: seen.append(options['env'])
                        or subprocess.CompletedProcess(command, 0, '', ''))
    with use_context(InvocationContext(environment={'CEDAR_HOME': '/work', 'TZ': 'Europe/Madrid'})):
        git_output(tmp_path, ['log'], environment={'TZ': 'UTC'})
    assert seen == [{'CEDAR_HOME': '/work', 'TZ': 'UTC'}]
