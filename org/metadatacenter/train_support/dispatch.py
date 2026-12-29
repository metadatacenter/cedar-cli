"""CEDAR train dispatch."""
from __future__ import annotations
from rich.markup import escape
from org.metadatacenter.util.InvocationContext import invocation_environment
from org.metadatacenter.util.BuildTrain import BuildTrain, TrainStateNotFound
import shlex
import subprocess
from org.metadatacenter.train_support import output as _output_component
from org.metadatacenter.train_support import policy as _policy_component
from org.metadatacenter.train_support import preflight as _preflight_component
from org.metadatacenter.train_support import workflow as _workflow_component


def _resume_command(selected, fallback):
    """Retry only failed jobs; GitHub preserves successful job outputs and dependencies."""
    try:
        _workflow_component._read_stage(selected, 'Docker', f'docker/completed/{selected}.json')
    except TrainStateNotFound:
        pass
    else:
        return None
    workflow = _workflow_component._workflow_run(selected)
    if workflow is None:
        return fallback
    if _workflow_component._is_active(workflow):
        raise ValueError('the train workflow is still active; do not dispatch another run')
    if workflow.get('conclusion') not in _policy_component.FAILED_CONCLUSIONS:
        raise ValueError('the workflow succeeded; inspect train-status for its completion record')
    return ['gh', 'run', 'rerun', str(workflow['databaseId']), '--failed',
            '--repo', _policy_component.REPOSITORY]


def _dry_run(selected, resume, command, *, skip_local_smoke=False):
    try:
        preflight_kwargs = {'skip_local_smoke': True} if skip_local_smoke else {}
        summary, _source = _preflight_component._preflight(
            selected, resume, rehearsal=True, **preflight_kwargs)
    except ValueError as error:
        _output_component.console.print(f'[red]{escape(str(error))}[/red]')
        return 1
    repository_count, model, cee, frontend_count, additional_count = summary

    _output_component.console.print('[bold]DRY RUN — no workflow will be dispatched[/bold]')
    _output_component.console.print(
        f'Train: {selected}'
        + ('' if resume else ' (prospective ID; not reserved)')
    )
    _output_component.console.print(f'Mode: {"resume" if resume else "new"}')
    _output_component.console.print('Preflight:')
    _output_component.console.print('  [green]OK[/green] GitHub authentication, workflow, and idle slot')
    _output_component.console.print(
        f'  [green]OK[/green] source capture configuration: '
        f'{repository_count} repositories from develop',
        soft_wrap=True,
    )
    _output_component.console.print(
        f'  [green]OK[/green] npm order: {model} → {cee} → '
        f'{frontend_count} frontends ({additional_count} additional CEE consumers)',
        soft_wrap=True,
    )
    _output_component.console.print(
        f'  [green]OK[/green] train ID is '
        f'{"recorded for resume" if resume else "available"}'
    )
    _output_component.console.print(
        '  [green]OK[/green] every local source repository is on synchronized develop, '
        'committed, and pushed'
    )
    _output_component.console.print(
        '  [green]OK[/green] every source is readable without credentials, as the runner '
        'reads it'
    )
    _output_component.console.print(
        '  [green]OK[/green] read-only Nexus, Maven, npm, and Docker publication targets '
        '(credentials from environment or ~/.m2/settings.xml)'
    )

    if resume:
        next_stage = None
        for label, path in _workflow_component._stages(selected)[1:]:
            try:
                _workflow_component._read_stage(selected, label, path)
            except TrainStateNotFound:
                next_stage = label
                break
            except ValueError as error:
                _output_component.console.print(f'[red]{escape(str(error))}[/red]')
                return 1
        _output_component.console.print(f'Next incomplete stage: {next_stage or "none (train is complete)"}')

    try:
        command = _resume_command(selected, command) if resume else command
    except ValueError as error:
        _output_component.console.print(str(error), markup=False)
        return 1
    if command:
        _output_component.console.print('Would dispatch:', soft_wrap=True)
        _output_component.console.print(f'  {shlex.join(command)}', soft_wrap=True)
    else:
        _output_component.console.print('Train is complete; no retry is needed.')
    _output_component.console.print('[green]No changes made.[/green]')
    return 0


def _activate_release_toolchain():
    """Give the release prerequisites the Java and Node `release plan` and `start` would use.

    Those commands put Java 21 and Node 26 first on PATH themselves. Without this the train's
    release check refused a shell offering Node 26, which the release the train backs accepts.
    """
    from org.metadatacenter.release_support.toolchain import ToolchainResolver
    for note in ToolchainResolver(invocation_environment()).resolve():
        _output_component.console.print(f'Toolchain: {note}', markup=False)


def dispatch(resume=None, dry_run=False, release_version=None, next_version=None, cee_version=None,
             accept_main_only=None, ced_version=None, cevcd_version=None,
             skip_local_smoke=False, full_verify=False):
    from org.metadatacenter.train_support.release_intent import validate_intent, preflight
    try:
        intent = validate_intent(
            release_version, next_version, cee_version,
            ced_version=ced_version, cevcd_version=cevcd_version,
        )
        if accept_main_only and not intent:
            raise ValueError('--accept-main-only requires a release-intended train')
    except ValueError as error:
        _output_component.console.print(str(error), markup=False)
        return 1
    try:
        selected = BuildTrain.validate(resume) if resume else BuildTrain.allocate()
    except (OSError, ValueError) as error:
        _output_component.console.print(f'[red]{escape(str(error))}[/red]')
        return 1

    if intent:
        try:
            validate_intent(
                release_version, next_version, cee_version, selected,
                ced_version=ced_version, cevcd_version=cevcd_version,
            )
            source = BuildTrain._read(f'trains/{selected}.json') if resume else None
            _activate_release_toolchain()
            findings = preflight(intent, source=source, accepted_main_only=set(accept_main_only or []))
            for finding in findings:
                if finding.severity == 'warn':
                    _output_component.console.print(finding.message, markup=False)
            _output_component.console.print(
                f'Release prerequisites passed for {release_version} → {next_version}. '
                'Artifact equivalence and final source checks run after the train.')
        except (ValueError, OSError) as error:
            _output_component.console.print(str(error), markup=False)
            return 1

    command = [
        'gh', 'workflow', 'run', _policy_component.WORKFLOW,
        '--repo', _policy_component.REPOSITORY,
        # The workflow file is present on the default branch, while develop selects the exact
        # controller revision that is also captured as a source input by the train itself.
        '--ref', 'develop',
        '--field', f'version={selected}',
        '--field', f'resume={"true" if resume else "false"}',
    ]
    if full_verify:
        command.extend(['--field', 'full_verify=true'])
    if dry_run:
        if skip_local_smoke:
            return _dry_run(selected, resume, command, skip_local_smoke=True)
        return _dry_run(selected, resume, command)

    try:
        if skip_local_smoke:
            _preflight_component._preflight(selected, resume, skip_local_smoke=True)
        else:
            _preflight_component._preflight(selected, resume)
        command = _resume_command(selected, command) if resume else command
    except ValueError as error:
        _output_component.console.print(f'[red]Build-train preflight failed: {escape(str(error))}[/red]')
        return 1

    if command is None:
        _output_component.console.print(f'Train {selected} is complete; no retry is needed.')
        return 0

    try:
        result = subprocess.run(
            command,
            text=True,
            capture_output=True,
            check=False,
            env=invocation_environment(),
        )
    except OSError as error:
        _output_component.console.print(f'[red]Could not run GitHub CLI: {escape(str(error))}[/red]')
        return 1
    if result.returncode:
        detail = (result.stderr or result.stdout or '').strip()
        if detail:
            _output_component.console.print(detail, markup=False)
        return result.returncode
    retry = command[1:3] == ['run', 'rerun']
    action = 'Retrying failed jobs for' if retry else 'Dispatched build train'
    _output_component.console.print(f'[green]{action} {selected}.[/green]')
    run_id = command[3] if retry else _workflow_component._dispatched_run_id(result)
    if run_id:
        _output_component.console.print(
            f'https://github.com/{_policy_component.REPOSITORY}/actions/runs/{run_id}',
            soft_wrap=True,
        )
        _output_component.console.print(
            f'Compact live summary: cedarcli publish train-status {selected} --watch',
            soft_wrap=True,
        )
        _output_component.console.print(
            'Detailed GitHub output: '
            + shlex.join([
                'gh', 'run', 'watch', run_id,
                '--repo', _policy_component.REPOSITORY,
                '--compact',
                '--exit-status',
            ]),
            soft_wrap=True,
        )
    else:
        _output_component.console.print(
            '[yellow]GitHub CLI did not return the exact run ID.[/yellow]'
        )
        _output_component.console.print(
            f'Find it with: gh run list --repo {_policy_component.REPOSITORY} '
            f'--workflow {_policy_component.WORKFLOW}',
            soft_wrap=True,
        )
    return 0
