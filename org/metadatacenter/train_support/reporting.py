"""CEDAR train reporting."""
from __future__ import annotations
from rich.markup import escape
from rich.table import Column, Table
from rich.text import Text
from org.metadatacenter.github_rules import NO_RULESET
from org.metadatacenter.train_support import contracts as _contracts_component
from org.metadatacenter.train_support import output as _output_component
from org.metadatacenter.train_support import policy as _policy_component
from org.metadatacenter.train_support import survey as _survey_component


def report_source_ci(show_all=False, dispatch_stale_contracts=False):
    """Show CI at every head a train would capture, and whether a train would refuse.

        A release advances `develop` in forty repositories at once, and a red run among them is
        otherwise discovered when the next train is attempted. This is the same probe the
        dispatch preflight runs, laid out as a table with the run to look at and, for a red run,
        the command that re-runs only its failed jobs.
        """
    try:
        verdicts = _survey_component.source_ci_survey()
    except ValueError as error:
        _output_component.console.print(f'[red]{escape(str(error))}[/red]')
        return 1
    styles = {
        'green': 'green', 'red': 'red', 'pending': 'yellow',
        'missing': 'yellow', 'advisory': 'yellow', 'error': 'red',
    }
    shown = [verdict for verdict in verdicts if show_all or verdict.state != 'green']
    if shown:
        table = Table(
            Column('Repository', no_wrap=True),
            Column('Commit', no_wrap=True),
            Column('Workflow'),
            Column('Result'),
            Column('Run', overflow='fold'),
            title='CI at the develop commits a train would capture',
        )
        for verdict in shown:
            table.add_row(
                verdict.repository,
                verdict.revision[:8],
                verdict.workflow or '',
                Text(verdict.detail, style=styles[verdict.state]),
                verdict.url,
            )
        _output_component.console.print(table)
    counts = {
        state: sum(1 for verdict in verdicts if verdict.state == state)
        for state in _policy_component.SourceCIVerdict.STATES
    }
    _output_component.console.print(
        f"{counts['green']} green, {counts['red']} red, {counts['pending']} pending, "
        f"{counts['missing']} without a run, {counts['advisory']} without a workflow, "
        f"{counts['error']} unreadable"
    )
    reruns = [
        verdict for verdict in verdicts
        if verdict.state == 'red' and verdict.run_id and verdict.run_repository
    ]
    if reruns:
        _output_component.console.print(
            'If a red run failed for a reason its commit did not cause, re-run only its '
            'failed jobs:')
        for verdict in reruns:
            _output_component.console.print(
                f'  gh run rerun {verdict.run_id} --failed --repo {verdict.run_repository}',
                soft_wrap=True,
            )
    contracts = _contracts_component.contract_survey()
    shown_contracts = [verdict for verdict in contracts if show_all or verdict.state != 'green']
    if shown_contracts:
        table = Table(
            Column('Repository', no_wrap=True),
            Column('Workflow', no_wrap=True),
            Column('Result'),
            Column('Run', overflow='fold'),
            title='Cross-repository contracts at develop',
        )
        contract_styles = {'green': 'green', 'stale': 'yellow', 'red': 'red', 'pending': 'yellow',
                           'missing': 'yellow', 'error': 'red'}
        for verdict in shown_contracts:
            table.add_row(verdict.repository, verdict.workflow,
                          Text(verdict.detail, style=contract_styles[verdict.state]), verdict.url)
        _output_component.console.print(table)
    stale = [verdict for verdict in contracts if verdict.dispatchable]
    if stale and dispatch_stale_contracts:
        for line in _contracts_component.dispatch_contracts(stale):
            _output_component.console.print(f'  {line}', markup=False)
        _output_component.console.print('Run cedarcli check ci again once those runs finish.')
    elif stale:
        _output_component.console.print(
            'A contract no run covers yet starts with cedarcli check ci --dispatch-stale-contracts.')
    blocking = [verdict for verdict in verdicts if verdict.blocks_a_train]
    blocking_contracts = [verdict for verdict in contracts if verdict.blocks_a_train]
    if blocking or blocking_contracts:
        _output_component.console.print(
            f'[red]A train would refuse: {len(blocking)} verdict(s) are not green and '
            f'{len(blocking_contracts)} contract(s) do not cover their consumers.[/red]')
        return 1
    _output_component.console.print(
        '[green]Every captured head with a workflow is green, and every contract covers its '
        'consumers; a train may be dispatched.[/green]')
    return 0


def report_main_ahead(show_all=False):
    """Show every repository whose main carries file content develop does not.

        A release publishes what a train captured from develop, so a change that reached main
        alone is replaced by it. The release gate refuses such a source, but only once someone
        is already mid-release. Asked between releases, this is a question with a cheap answer:
        port the change, or confirm develop dropped it deliberately.
        """
    try:
        verdicts = _survey_component.main_ahead_survey()
    except ValueError as error:
        _output_component.console.print(f'[red]{escape(str(error))}[/red]')
        return 1
    styles = {'merged': 'green', 'ahead': 'red', 'missing': 'yellow', 'error': 'red'}
    shown = [verdict for verdict in verdicts if show_all or verdict.state != 'merged']
    if shown:
        table = Table(
            Column('Repository', no_wrap=True),
            Column('Files', no_wrap=True),
            Column('What main changed and develop did not', overflow='fold'),
            title='Content on main that a release would replace',
        )
        for verdict in shown:
            table.add_row(
                verdict.repository,
                str(len(verdict.paths)) if verdict.paths else '',
                Text(verdict.detail, style=styles[verdict.state]),
            )
        _output_component.console.print(table)
    unmerged = [verdict for verdict in verdicts if verdict.unmerged]
    _output_component.console.print(
        f'{sum(1 for v in verdicts if v.state == "merged")} merged, {len(unmerged)} ahead, '
        f'{sum(1 for v in verdicts if v.state == "missing")} unreadable branches, '
        f'{sum(1 for v in verdicts if v.state == "error")} in error'
    )
    if unmerged:
        _output_component.console.print(
            '[red]A release would replace this content. Port it to develop, then build a '
            'train from that source.[/red]')
    else:
        _output_component.console.print('[green]No repository carries content on main alone.[/green]')
    report_main_rulesets([verdict.repository for verdict in verdicts], show_all=show_all)
    return 1 if unmerged else 0


def report_main_rulesets(repositories, show_all=False):
    """Say which repositories lack a ruleset that should protect main.

        This informs and never fails, because the rulesets are still being introduced. Repositories
        with neither ruleset are named together, and the table explains each of the others.
        """
    answers = _survey_component.main_ruleset_survey(repositories)
    if not answers:
        return
    neither = [a for a in answers
               if len(a.gaps) == 2 and all(gap.detail == NO_RULESET for gap in a.gaps)]
    unknown = [a for a in answers if a.error or any(not gap.missing for gap in a.gaps)]
    both = [a for a in answers if not a.error and not a.gaps]
    judged = [a for a in answers if not a.error and (show_all or a not in neither and a not in both)]
    if judged:
        table = Table(
            Column('Repository', no_wrap=True),
            Column('Finding', overflow='fold'),
            title='Rulesets protecting main',
        )
        for answer in judged:
            lines = [f'{gap.ruleset}: {"missing" if gap.missing else "could not be determined"} ({gap.detail})'
                     for gap in answer.gaps] or ['both in force']
            table.add_row(answer.repository, Text(
                '\n'.join(lines), style='green' if answer in both else 'yellow'))
        _output_component.console.print(table)
    named = {} if show_all or not neither else {'Neither ruleset for main exists in': neither}
    for answer in answers:
        if answer.error:
            named.setdefault(f'Could not be determined ({answer.error})', []).append(answer)
    for heading, group in named.items():
        _output_component.console.print(Text(
            f'{heading}: ' + ', '.join(answer.repository for answer in group), style='yellow'))
    _output_component.console.print(
        f'Rulesets protecting main: {len(both)} of {len(answers)} repositories have both, '
        f'{len(answers) - len(both) - len(unknown)} lack one or both, '
        f'{len(unknown)} could not be determined')
