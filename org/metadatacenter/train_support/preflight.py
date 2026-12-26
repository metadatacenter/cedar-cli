"""CEDAR train preflight."""
from __future__ import annotations
from rich.markup import escape
from org.metadatacenter.util.InvocationContext import invocation_environment, process_environment
from org.metadatacenter import smoke_gate
from org.metadatacenter.docker_support.policy import CORE_IMAGE_COUNT
from org.metadatacenter.worker.ComponentWorker import (
    COMPONENT_REMEDY, ComponentGateError, ComponentWorker,
)
from org.metadatacenter.npm_policy import npm_user_config_findings
from org.metadatacenter.release_support import packaging as _packaging_component
from org.metadatacenter.train_support import report_wrapper as _report_wrapper_component
from org.metadatacenter.release_support.errors import ReleaseError
from org.metadatacenter.util.BuildTrain import BuildTrain
from org.metadatacenter.util.NexusCredentials import environment_with_nexus_credentials
from org.metadatacenter.util.Util import Util
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import os
import subprocess
import sys
from org.metadatacenter import ci_env as _ci_env_component
from org.metadatacenter.train_support import contracts as _contracts_component
from org.metadatacenter.train_support import output as _output_component
from org.metadatacenter.train_support import policy as _policy_component
from org.metadatacenter.train_support import survey as _survey_component
from org.metadatacenter.train_support import workflow as _workflow_component


def _configuration_summary():
    cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not cedar_home:
        raise ValueError('CEDAR_HOME is not set')
    ops = Path(cedar_home) / 'cedar-development' / 'ops'
    try:
        build = json.loads((ops / 'build/build-train.json').read_text(encoding='utf-8'))
        frontend = json.loads((ops / 'build/frontend-train.json').read_text(encoding='utf-8'))
        docker = json.loads((ops / 'build/docker-train.json').read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f'cannot read build-train configuration: {error}') from error

    repositories = build.get('repositories', [])
    if not repositories or len(repositories) != len(set(repositories)):
        raise ValueError('build-train repositories must be a non-empty unique list')
    if build.get('organization') != 'metadatacenter' or build.get('sourceBranch') != 'develop':
        raise ValueError('build-train source must be metadatacenter develop')
    maven = build.get('mavenRepositories', [])
    if (
        not maven or len(maven) != len(set(maven))
        or not set(maven).issubset(repositories)
    ):
        raise ValueError('Maven repositories must be a non-empty unique source subset')
    phases = build.get('phases', [])
    phase_names = [item.get('name') for item in phases if isinstance(item, dict)]
    phase_repositories = [item.get('repository') for item in phases if isinstance(item, dict)]
    if (
        not phases or len(phase_names) != len(phases)
        or any(not name for name in phase_names)
        or len(phase_names) != len(set(phase_names))
        or any(repository not in maven for repository in phase_repositories)
    ):
        raise ValueError('build-train Maven phases must be named, unique, and use Maven repositories')
    required_artifacts = build.get('requiredArtifacts', [])
    if (
        not required_artifacts or len(required_artifacts) != len(set(required_artifacts))
        or any(not isinstance(item, str) or not item for item in required_artifacts)
    ):
        raise ValueError('required Maven artifacts must be a non-empty unique list')

    model = frontend.get('model', {}).get('repository')
    cee = frontend.get('cee', {}).get('repository')
    frontends = frontend.get('frontends', [])
    additional = frontend.get('additionalCeeConsumers', [])
    required = [model, cee]
    required.extend(item.get('repository') for item in frontends)
    required.extend(item.get('repository') for item in additional)
    missing = sorted({repository for repository in required if repository not in repositories})
    if missing:
        raise ValueError(
            'frontend train references repositories absent from the source train: '
            + ', '.join(missing)
        )
    if not model or not cee or model == cee:
        raise ValueError('frontend train must declare distinct TypeScript model and CEE repositories')
    for key in ('id', 'image', 'npmVersionVariable'):
        values = [item.get(key) for item in frontends]
        if not values or any(not value for value in values) or len(values) != len(set(values)):
            raise ValueError(f'frontend train {key} values must be present and unique')
    groups = docker.get('groups', {})
    ordered_images = []
    for group in ('javaBase', 'microserviceBase', 'infrastructure', 'microservices', 'frontends'):
        images = groups.get(group, [])
        if not images or len(images) != len(set(images)) or any(not image for image in images):
            raise ValueError(f'Docker train {group} images must be present and unique')
        ordered_images.extend(images)
    if len(ordered_images) != CORE_IMAGE_COUNT or len(set(ordered_images)) != CORE_IMAGE_COUNT:
        raise ValueError(f'Docker train must contain {CORE_IMAGE_COUNT} unique core images')
    if {item['image'] for item in frontends} != set(groups['frontends']):
        raise ValueError('frontend and Docker train image sets differ')
    return len(repositories), model, cee, len(frontends), len(additional)


def _github_preflight():
    checks = (
        (
            ['gh', 'auth', 'status', '--hostname', 'github.com'],
            'GitHub CLI authentication',
        ),
        (
            [
                'gh', 'api', '--method', 'GET',
                f'repos/{_policy_component.REPOSITORY}/contents/.github/workflows/{_policy_component.WORKFLOW}',
                '-f', 'ref=develop', '--silent',
            ],
            f'{_policy_component.WORKFLOW} on develop',
        ),
    )
    for command, description in checks:
        try:
            result = subprocess.run(
                command,
                text=True,
                capture_output=True,
                check=False,
                env=invocation_environment(),
            )
        except OSError as error:
            raise ValueError(f'cannot run GitHub CLI: {error}') from error
        if result.returncode:
            detail = (result.stderr or result.stdout).strip().splitlines()
            suffix = f': {detail[-1]}' if detail else ''
            raise ValueError(f'{description} failed{suffix}')
        _output_component.console.print(f'  [green]OK[/green] {description}')


def _publication_targets_preflight():
    cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not cedar_home:
        raise ValueError('CEDAR_HOME is not set')
    try:
        environment = environment_with_nexus_credentials()
    except (OSError, RuntimeError, ValueError) as error:
        raise ValueError(f'cannot load Nexus credentials: {error}') from error
    if (
        not environment.get('BMIR_NEXUS_USERNAME')
        or not environment.get('BMIR_NEXUS_PASSWORD')
    ):
        raise ValueError(
            'Nexus credentials are unavailable; set BMIR_NEXUS_USERNAME and '
            'BMIR_NEXUS_PASSWORD or configure server bmir-nexus-releases in '
            '~/.m2/settings.xml')
    controller = Path(cedar_home) / 'cedar-development' / 'ops' / 'build' / 'build_train.py'
    if not controller.is_file():
        raise ValueError(f'build-train controller is missing: {controller}')
    try:
        result = subprocess.run(
            [sys.executable, str(controller), 'probe-publication'],
            env=process_environment(environment),
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError as error:
        raise ValueError(f'cannot run publication-target preflight: {error}') from error
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise ValueError(
            'publication-target preflight failed'
            + (f': {detail[-1]}' if detail else ''))
    for line in result.stdout.splitlines():
        if line.startswith('OK '):
            _output_component.console.print(f'  [green]OK[/green] {line.removeprefix("OK ")}')


def _npm_configuration_preflight():
    configured = invocation_environment().get('NPM_CONFIG_USERCONFIG') \
        or invocation_environment().get('npm_config_userconfig')
    if configured:
        path = Path(configured).expanduser()
    else:
        try:
            result = subprocess.run(
                ['npm', 'config', 'get', 'userconfig'],
                text=True, capture_output=True, check=False,
                env=invocation_environment(),
            )
        except OSError as error:
            raise ValueError(f'cannot inspect npm user configuration: {error}') from error
        if result.returncode or not result.stdout.strip():
            detail = (result.stderr or '').strip().splitlines()
            raise ValueError(
                'cannot inspect npm user configuration'
                + (f': {detail[-1]}' if detail else ''))
        path = Path(result.stdout.strip()).expanduser()
    try:
        findings = npm_user_config_findings(path)
    except ValueError as error:
        raise ValueError(str(error)) from error
    blockers = [finding for finding in findings if finding.severity == 'fail']
    for finding in findings:
        style = 'red' if finding.severity == 'fail' else 'yellow'
        _output_component.console.print(f'  [{style}]npm config: {finding.message} in {path}[/{style}]')
        _output_component.console.print(f'    {finding.remedy}')
    if blockers:
        raise ValueError('npm user configuration can change publication authentication')


def _source_ci_preflight(source=None):
    failures = []
    for verdict in _survey_component.source_ci_survey(source):
        if verdict.state == 'advisory':
            _output_component.console.print(f'  [yellow]CI advisory: {verdict.detail}[/yellow]')
        elif verdict.state == 'error':
            failures.append(verdict.detail)
        elif verdict.blocks_a_train:
            suffix = f' ({verdict.url})' if verdict.url else ''
            failures.append(f'{verdict.repository}: {verdict.detail}{suffix}')
    if failures:
        raise ValueError('train source CI is not settled: ' + '; '.join(failures))


def _contract_preflight():
    """Refuse a train while a cross-repository contract has not checked the consumer heads.

    A contract's run answers only for the consumer heads it checked out, and a consumer push does
    not run it. A release pushes the contract's repository too, so a contract that last ran before
    a consumer changed is first asked about it by the release, which can accept no fix.
    """
    blocking = [verdict for verdict in _contracts_component.contract_survey()
                if verdict.blocks_a_train]
    if blocking:
        raise ValueError(
            'cross-repository contracts do not cover the heads a train would capture: '
            + '; '.join(f'{verdict.repository} {verdict.detail}'
                        + (f' ({verdict.url})' if verdict.url else '') for verdict in blocking)
            + '. Run cedarcli check ci --dispatch-stale-contracts, and dispatch when they pass')


def _credential_free_environment():
    """A git environment holding none of the operator's credentials.

        The workflow runner resolves each source anonymously, so a preflight that inherits the
        operator's git configuration answers a different question than the one that matters. The
        user and system files are replaced rather than ignored, because a credential helper
        configured in either would otherwise supply a token the runner never has; the same helper
        can also arrive through the environment's own config entries, and through an askpass
        program, so those go too.
        """
    environment = dict(invocation_environment())
    for name in list(environment):
        if name.startswith(('GIT_CONFIG_KEY_', 'GIT_CONFIG_VALUE_')):
            del environment[name]
    for name in (
        'GIT_CONFIG_COUNT', 'GIT_ASKPASS', 'SSH_ASKPASS',
        'GH_TOKEN', 'GITHUB_TOKEN',
    ):
        environment.pop(name, None)
    environment['GIT_TERMINAL_PROMPT'] = '0'
    environment['GIT_CONFIG_GLOBAL'] = os.devnull
    environment['GIT_CONFIG_SYSTEM'] = os.devnull
    return environment


def _anonymous_source_readability_preflight(source=None, max_workers=12):
    """Require every train source to be readable the way the runner reads it.

        The capture step resolves each source with an unauthenticated `git ls-remote`, so a private
        repository, or one without the source branch, stops the workflow before it records any
        state. Nothing is published when that happens, but the train ID is spent, and the recovery
        is a fresh one.
        """
    cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not cedar_home:
        raise ValueError('CEDAR_HOME is not set')
    ops = Path(cedar_home) / 'cedar-development' / 'ops'
    try:
        build = json.loads((ops / 'build/build-train.json').read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f'cannot read build-train configuration: {error}') from error
    organization = build.get('organization')
    branch = build.get('sourceBranch')
    if not organization or not branch:
        raise ValueError('build-train source must name an organization and a branch')
    recorded = source.get('repositories') if isinstance(source, dict) else None
    repositories = sorted(recorded) if recorded else build.get('repositories', [])
    if not repositories:
        raise ValueError('this train has no source repositories')

    environment = _credential_free_environment()

    def readable(repository):
        url = f'https://github.com/{organization}/{repository}.git'
        try:
            result = subprocess.run(
                ['git', '-c', 'credential.helper=',
                 'ls-remote', url, f'refs/heads/{branch}'],
                cwd=str(cedar_home),
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )
        except OSError as error:
            return repository, f'cannot be resolved: {error}'
        if result.returncode:
            return repository, 'is not readable without credentials'
        if not result.stdout.strip():
            return repository, f'has no {branch} branch'
        return repository, None

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        results = list(pool.map(readable, repositories))
    findings = [f'{repository} {detail}' for repository, detail in results if detail]
    if findings:
        raise ValueError(
            'the train capture step reads every source anonymously, and '
            + '; '.join(findings))


def _terminology_fixture_preflight():
    """Require the fresh-stack terminology fixture to be the archive its installer accepts.

    Docker verification installs the fixture into the stack's empty store an hour into a train,
    and its installer refuses an archive whose digest is not the one recorded beside it. Whether
    the archive opens with the server's current store schema is the terminology server's CI
    contract, asked in the remote phase.
    """
    cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not cedar_home:
        raise ValueError('CEDAR_HOME is not set')
    tool = Path(cedar_home) / 'cedar-development' / 'ops' / 'terminology' / 'terminology_fixture.py'
    if not tool.is_file():
        raise ValueError(f'terminology fixture tool is missing: {tool}')
    try:
        result = subprocess.run(
            [sys.executable, str(tool), 'verify'],
            text=True, capture_output=True, check=False, env=invocation_environment(),
        )
    except OSError as error:
        raise ValueError(f'cannot run the terminology fixture check: {error}') from error
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise ValueError(
            "Docker verification would refuse the fresh-stack terminology fixture"
            + (f': {detail[-1]}' if detail else '')
            + '. Restore the archive from develop, or rebuild it with '
            'ops/terminology/terminology_fixture.py build and record the digest it prints')


# The MCP server whose jar Docker verification builds before the smoke tiers run it.
REST_MCP = smoke_gate.REST_MCP
MCP_BRANCH = 'main'


def _mcp_sources_preflight():
    """Require every MCP server Docker verification clones to be readable as it clones them.

    The MCP servers sit outside the train, so Docker verification clones each at its own main
    head, anonymously, an hour in. The probe is the verification's own code, so the two cannot
    disagree about which repositories it reads. Returns each repository's head.
    """
    cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not cedar_home:
        raise ValueError('CEDAR_HOME is not set')
    tool = Path(cedar_home) / 'cedar-development' / 'ops' / 'build' / 'docker_acceptance.py'
    if not tool.is_file():
        raise ValueError(f'Docker verification tool is missing: {tool}')
    try:
        result = subprocess.run(
            [sys.executable, str(tool), 'probe-smoke-sources'],
            text=True, capture_output=True, check=False,
            env=_credential_free_environment(),
        )
    except OSError as error:
        raise ValueError(f'cannot run the MCP source probe: {error}') from error
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise ValueError(
            (detail[-1].removeprefix('ERROR: ') if detail else 'the MCP source probe failed')
            + '. Make each repository public with a main branch before dispatching')
    heads = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[0] == 'OK':
            heads[parts[1]] = parts[3]
    if REST_MCP not in heads:
        raise ValueError(f'the MCP source probe did not report {REST_MCP}, whose jar Docker verification builds')
    _output_component.console.print(
        f'  [green]OK[/green] {len(heads)} MCP servers readable anonymously at {MCP_BRANCH}')
    return heads


def _mcp_ci_preflight(heads, runner=None):
    """Require green CI at the main head of the MCP server whose jar Docker verification builds.

    Docker verification builds that jar with the train's Maven settings after the stack has
    started, so a head that does not compile, or whose dependencies do not resolve, fails the
    train in its last step. The repository's own CI answers the same question at the same commit.
    """
    from org.metadatacenter.github_ci import (
        DEVELOP_EVENTS, GREEN_CONCLUSIONS, GithubCIProbeError, finished_runs,
        latest_runs_by_name, probe_exact_commit, run_url,
    )
    revision = heads[REST_MCP]
    try:
        probe = probe_exact_commit(REST_MCP, revision, runner=runner,
                                   environment=invocation_environment())
    except GithubCIProbeError as error:
        raise ValueError(str(error)) from error
    runs = [run for run in probe.runs
            if isinstance(run, dict) and run.get('head_sha') == revision
            and run.get('head_branch') == MCP_BRANCH and run.get('event') in DEVELOP_EVENTS]
    latest = latest_runs_by_name(finished_runs(runs))
    where = f'{REST_MCP} {MCP_BRANCH} {revision[:8]}'
    if not latest:
        raise ValueError(
            f'Docker verification builds {where}, and no CI run has answered for it. Run its CI with '
            f'gh workflow run ci.yml --repo metadatacenter/{REST_MCP} --ref {MCP_BRANCH}, '
            'and dispatch when it passes')
    pending = [name for name, run in latest.items() if run.get('status') != 'completed']
    failed = [f'{name} concluded {run.get("conclusion")} ({run_url(run)})'
              for name, run in latest.items()
              if run.get('status') == 'completed' and run.get('conclusion') not in GREEN_CONCLUSIONS]
    if failed:
        raise ValueError(
            f'Docker verification builds {where}, whose CI is red: ' + '; '.join(failed)
            + f'. Fix {MCP_BRANCH}, or rerun the run if its failure was transient')
    if pending:
        raise ValueError(
            f'Docker verification builds {where}, whose CI is still running: ' + ', '.join(pending)
            + '. Dispatch when it passes')
    _output_component.console.print(f'  [green]OK[/green] {where} CI')


def _local_configuration_preflight():
    cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not cedar_home:
        raise ValueError('CEDAR_HOME is not set')
    controller = Path(cedar_home) / 'cedar-development' / 'ops' / 'build' / 'build_train.py'
    try:
        result = subprocess.run(
            [sys.executable, str(controller), 'validate-local',
             '--workspace', str(cedar_home)],
            text=True,
            capture_output=True,
            check=False,
            env=invocation_environment(),
        )
    except OSError as error:
        raise ValueError(f'cannot run local train configuration preflight: {error}') from error
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().removeprefix('ERROR: ')
        message = 'local train configuration preflight failed'
        if '\n' in detail:
            raise ValueError(f'{message}:\n{detail}')
        raise ValueError(f'{message}: {detail}' if detail else message)


def _smoke_gate_preflight(source=None):
    """Require a passing whole-stack smoke run against the exact source the train captures.

        A new train captures GitHub `develop`, which the alignment check requires the local checkouts
        to equal, so the local heads are the source to match; a resumed train has its recorded
        manifest. Either way the run is judged by the heads it tested, never by its age, so a run
        made before an unrelated repository moved still refuses: the train would carry that move.
        """
    cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not cedar_home:
        raise ValueError('CEDAR_HOME is not set')
    recorded = source.get('repositories') if isinstance(source, dict) else None
    if recorded:
        expected = dict(recorded)
    else:
        try:
            repositories = smoke_gate.train_repositories(cedar_home)
        except smoke_gate.SmokeGateError as error:
            raise ValueError(str(error)) from error
        expected, _dirty, problems = smoke_gate.develop_heads(cedar_home, repositories)
        if problems:
            raise ValueError('source heads cannot be resolved: ' + '; '.join(problems))
        # The train captures these from GitHub, so it would carry code no run on this machine tested.
        # A resumed train and a release already refuse them, as sources the record does not name.
        absent = smoke_gate.absent_repositories(cedar_home, repositories)
        if absent:
            raise ValueError('no passing whole-stack smoke run covers this source: '
                             + ', '.join(absent) + ' are not checked out here, so no smoke run on '
                             'this machine tested them')
    findings = smoke_gate.findings_for(cedar_home, expected)
    if findings and isinstance(source, dict) and isinstance(source.get("version"), str):
        train_version = source["version"]
        try:
            completion = BuildTrain._read(f"docker/completed/{BuildTrain.validate(train_version)}.json")
            if not smoke_gate.train_completion_findings(completion, expected, train=train_version):
                return
        except ValueError:
            pass
    if findings:
        raise ValueError(
            'no passing whole-stack smoke run covers this source: ' + '; '.join(findings))


def _component_preflight():
    """Require every browser application to serve the components it pins.

    A train captures source, and the frontends among that source reach each other as published
    npm packages. A host whose pin predates the component commit it depends on builds and tests
    green, and fails at the moment a person opens the surface that needs the missing piece, so
    the train would carry a browser application that cannot work.

    Asked at the check's own severity. Sitting behind a published component is true of the estate
    for most of a cycle and is not refused here; bytes that are not the locked package, an element
    no locked bundle defines, and a pin develop cannot account for are.
    """
    try:
        findings = ComponentWorker.findings()
    except ComponentGateError as error:
        raise ValueError(f'components cannot be compared: {error}') from error
    failures = [f'{finding.host} {finding.surface.value} {finding.component}: {finding.detail}'
                for finding in findings if finding.is_failure]
    if failures:
        raise ValueError('browser applications do not serve the components they pin: '
                         + '; '.join(failures) + f'; {COMPONENT_REMEDY}')


def _packaging_preflight():
    """Require every published npm surface to pack from its own committed tree.

    The train's last npm stage packs a `git archive` of each captured commit, and npm runs the
    package's prepack script during that pack. A prepack that reads node_modules therefore
    cannot succeed there however green the repository is locally, and the train learns it
    twenty minutes in, at the stage that cannot be resumed past. Asking here costs seconds.
    """
    cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not cedar_home:
        raise ValueError('CEDAR_HOME is not set')
    try:
        _packaging_component.packaging_preflight(cedar_home)
    except ReleaseError as error:
        raise ValueError(str(error)) from error


def _report_wrapper_preflight():
    """Require the train's Playwright report wrapper to load what each package's config loads."""
    cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
    if not cedar_home:
        raise ValueError('CEDAR_HOME is not set')
    findings = _report_wrapper_component.wrapper_findings(cedar_home)
    if findings:
        raise ValueError('; '.join(findings))


def _preflight(selected, resume, rehearsal=False, *, skip_local_smoke=False):
    source_path = f'trains/{selected}.json'
    try:
        source = BuildTrain._read(source_path)
        source_exists = True
    except ValueError as error:
        if 'does not exist' not in str(error):
            raise
        source = None
        source_exists = False
    if resume:
        if not source_exists:
            raise ValueError(f'train {selected} has no recorded source manifest')
        if source.get('version') != selected:
            raise ValueError(f'source manifest does not describe {selected}')
    elif source_exists:
        raise ValueError(f'train {selected} already exists; use --resume {selected}')

    # The checks run in two phases, by what they cost to answer. The local phase reads this
    # workspace and settles in about a second. The remote phase asks GitHub once per source
    # repository, then probes Nexus, npm and the Docker registry, and takes a minute and a
    # half.
    #
    # Within a phase every stage runs even after one has refused, so the operator still reads
    # one report and fixes a whole phase rather than one finding at a time. A dispatch does not
    # run the remote phase once the local one has refused: a train the workspace already
    # disqualifies cannot dispatch whatever GitHub would answer, so the minute and a half buys
    # nothing but a longer wait for a verdict that is already decided.
    #
    # A rehearsal runs both phases whatever the first finds, because its verdict is the list. A
    # remote finding can take minutes to clear, a contract run or a smoke run for instance, and
    # an operator who learns of it only after repairing the workspace waits for it afterwards
    # rather than meanwhile.
    #
    # The checks that need the GitHub CLI are skipped once it has failed, because each would
    # only repeat that failure.
    findings = []

    def settle(check, *arguments):
        try:
            return check(*arguments), True
        except ValueError as error:
            findings.append(str(error))
            return None, False

    summary, configured = settle(_configuration_summary)
    if not configured:
        # Every later check reads the configuration this one could not, so each would report
        # the same failure in different words.
        raise ValueError(_preflight_failure(findings, remote_checked=False))

    if not resume:
        settle(_local_configuration_preflight)
    open_work, settled = settle(_survey_component._open_work)
    if settled and open_work:
        findings.append(
            'source repositories hold work the train cannot see: ' + '; '.join(open_work))
    settle(_component_preflight)
    settle(_npm_configuration_preflight)
    settle(_packaging_preflight)
    settle(_report_wrapper_preflight)
    settle(_terminology_fixture_preflight)
    if findings and not rehearsal:
        raise ValueError(_preflight_failure(findings, remote_checked=False))

    _, github_ready = settle(_github_preflight)
    if github_ready:
        active, settled = settle(_workflow_component._active_workflow_runs)
        if settled and active:
            findings.append(
                'another build train is queued or running: ' + '; '.join(active))
    alignment, settled = settle(_survey_component._source_alignment)
    if settled and alignment:
        findings.append(
            'local source checkouts do not match GitHub develop: ' + '; '.join(alignment))
    # After the alignment check, which is what makes the local heads the source to judge a
    # smoke run against.
    if skip_local_smoke:
        _output_component.console.print(
            '  [yellow]Local native smoke skipped (--skip-local-smoke); '
            'remote verify-docker-train runs empty-volume whole-stack smoke.[/yellow]')
    else:
        settle(_smoke_gate_preflight, source)
    settle(_anonymous_source_readability_preflight, source)
    mcp_heads, mcp_readable = settle(_mcp_sources_preflight)
    if github_ready:
        settle(_source_ci_preflight, source)
        settle(_contract_preflight)
        if mcp_readable:
            settle(_mcp_ci_preflight, mcp_heads)
    settle(_publication_targets_preflight)
    _ci_env_preflight()
    _test_tag_preflight()
    if findings:
        raise ValueError(_preflight_failure(findings))
    return summary, source


def _test_tag_preflight():
    """Report untagged integration classes without refusing the train.

    The tag selects and counts tests. It changes nothing a default build runs, so a missing one
    is no evidence that this train would fail. `cedarcli build java` refuses on it. Saying it
    here as well means the operator hears of it while already reading this report.
    """
    from org.metadatacenter.worker.IntegrationTagWorker import IntegrationTagWorker
    try:
        findings = IntegrationTagWorker.findings()
    except Exception as error:  # An advisory must not be what stops a train.
        _output_component.console.print(f'  [yellow]Integration tags not checked: {escape(str(error))}[/yellow]')
        return
    if not findings:
        return
    _output_component.console.print(
        f'  [yellow]Integration tag advisory: {len(findings)} test classes start a server or '
        'store without @Tag("integration"): ' + '; '.join(findings) + '[/yellow]')
    _output_component.console.print(
        '  [yellow]  List them with cedarcli check test-tags, and tag them outside a train.[/yellow]')


def _ci_env_preflight():
    """Report CI environment drift without refusing the train.

    A copy missing an entry breaks only the CI steps that read it, such as the OpenSearch suites,
    so drift is not evidence that this train would fail, and refusing on it would have stopped
    legitimate trains. It is still worth saying here, because the next repository whose step reads
    the entry goes red at a moment nobody chose, and the operator is already looking at exactly
    this report.
    """
    try:
        code, output = _ci_env_component.ci_env_report()
    except ValueError as error:
        _output_component.console.print(f'  [yellow]CI environment not checked: {escape(str(error))}[/yellow]')
        return
    if not code:
        return
    drifted = [line.split()[1].rstrip(':') for line in output.splitlines()
               if line.strip().startswith('DRIFTED')]
    detail = (f"{len(drifted)} repositories carry a stale copy of ci-env-block.yml: "
              + ', '.join(drifted)) if drifted else 'ci-env-block.yml no longer matches the code'
    _output_component.console.print(f'  [yellow]CI environment advisory: {detail}[/yellow]')
    _output_component.console.print(
        '  [yellow]  Repair with cedarcli check ci-env --apply, outside a train.[/yellow]')


REMOTE_PHASE_SKIPPED = (
    'GitHub, the smoke record and the publication targets were not asked, because this train '
    'is already refused here. A rehearsal, cedarcli publish train --dry-run, asks them as well.')


def _preflight_failure(findings, remote_checked=True):
    """Render the findings, saying so when the remote phase never ran.

    An operator reading a short report needs to know whether it is the whole story. Without
    that line a local refusal looks like the complete list, and the remote findings arrive as a
    surprise on the next rehearsal.
    """
    body = findings[0] if len(findings) == 1 else None
    if body is None:
        lines = []
        for finding in findings:
            first, *rest = finding.splitlines() or ['']
            lines.append(f'- {first}')
            lines.extend(f'  {line}' for line in rest)
        body = f'{len(findings)} preflight findings:\n' + '\n'.join(lines)
    if remote_checked:
        return body
    return f'{body}\n{REMOTE_PHASE_SKIPPED}'
