import os
from pathlib import Path

import pytest

# The directory this checkout sits in, as CI's CEDAR_HOME is the workspace that holds cedar-cli
# beside the sibling checkouts some tests read.
CHECKOUT_PARENT = Path(__file__).resolve().parents[2]


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    # Every invocation gets its own file, including repeated runs of the same tests.
    if not config.option.xmlpath:
        import uuid
        output = Path(__file__).resolve().parents[1] / 'test-reports'
        output.mkdir(exist_ok=True)
        config.option.xmlpath = str(output / ('TEST-pytest-' + uuid.uuid4().hex + '.xml'))
    config.addinivalue_line(
        "markers", "host_toolchain: read the host's real toolchain instead of the declared versions")


@pytest.fixture(autouse=True)
def cedar_home_as_ci_sets_it(monkeypatch):
    """Give a run without CEDAR_HOME the layout CI gives every run.

    Build safety, the CEE demo gate and the in-place payload build read CEDAR_HOME, so without
    this they failed outside CI only because the caller's shell had not exported it.
    """
    if not os.environ.get("CEDAR_HOME"):
        monkeypatch.setenv("CEDAR_HOME", str(CHECKOUT_PARENT))


@pytest.fixture(autouse=True)
def no_cross_repository_contract_reads(monkeypatch):
    """Answer the contract survey with no contracts unless a test supplies its own.

    The survey reads GitHub for every contract and consumer. `check ci` and the train preflight
    both ask it, so a test of either would otherwise depend on the network and on whatever the
    contracts' newest runs happen to be.
    """
    monkeypatch.setattr("org.metadatacenter.train_support.contracts.contract_survey",
                        lambda **_kwargs: [])


@pytest.fixture(autouse=True)
def no_main_ruleset_reads(monkeypatch):
    """Answer the ruleset survey with no repositories unless a test supplies its own.

    `check main` reads GitHub's rules for every repository it covers, so its tests would otherwise
    depend on the network.
    """
    monkeypatch.setattr("org.metadatacenter.train_support.survey.main_ruleset_survey",
                        lambda _repositories: [])


@pytest.fixture(autouse=True)
def no_github_job_reads(monkeypatch):
    """Answer GitHub's job listing as unreadable unless a test supplies its own runner.

    A gate that meets a red run asks GitHub for its jobs, to tell a run GitHub failed to start from
    one whose code failed. The surveys behind `check ci` and the train preflight ask with the real
    GitHub CLI, so a test of either reached GitHub with the caller's login. An unreadable listing
    keeps the verdict GitHub gave the run, which is what these tests expect of a red run.
    """
    import subprocess
    from org.metadatacenter.local_ci import gates
    original = gates.github_failed_to_start

    def offline(command, **_kwargs):
        return subprocess.CompletedProcess(command, 1, "", "GitHub is not consulted in tests")

    def github_failed_to_start(repository, run, *, runner=None, environment=None):
        return original(repository, run, runner=runner or offline, environment=environment)

    monkeypatch.setattr(gates, "github_failed_to_start", github_failed_to_start)


@pytest.fixture(autouse=True)
def no_host_toolchain_probes(request, monkeypatch):
    """Answer the toolchain probes with the declared versions unless a test is marked host_toolchain.

    Starting infrastructure and `env status` read each server's version from the host's binaries.
    A test of either would otherwise pass or fail by what the machine running it has installed,
    and a CI runner has none of the servers.
    """
    if request.node.get_closest_marker("host_toolchain"):
        return
    from org.metadatacenter.release_support import toolchain_check
    from org.metadatacenter.release_support.toolchain_manifest import TOOLCHAIN

    def declared(_environment, toolchain=TOOLCHAIN):
        rows = [toolchain_check.ToolStatus("java", str(toolchain.java_major), str(toolchain.java_major), True)]
        rows += [toolchain_check.ToolStatus(name, version, version, True)
                 for name, version in toolchain.servers.items()]
        return rows

    monkeypatch.setattr(toolchain_check, "statuses", declared)


@pytest.fixture(autouse=True)
def no_automatic_history_uploads(monkeypatch):
    """CLI invocation tests must never publish fixtures with the operator's credentials."""
    monkeypatch.setattr('org.metadatacenter.test_history_sync.enqueue_sync', lambda *_args: None)
