from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from org.metadatacenter import build, check, java_clients
from org.metadatacenter.model.Repo import Repo
from org.metadatacenter.model.RepoType import RepoType
from org.metadatacenter.taskfactory.BuildShellTaskFactory import BuildShellTaskFactory
from org.metadatacenter.util.InvocationContext import InvocationContext, use_context
from org.metadatacenter.util.Util import Util


def pom(home, name, version, parent=False):
    location = home / name / 'pom.xml'
    location.parent.mkdir(parents=True, exist_ok=True)
    location.write_text(f"""<project xmlns="http://maven.apache.org/POM/4.0.0">
  <artifactId>{name.split('/')[-1]}</artifactId>
  <version>{version if parent else '1.0.3'}</version>
  <!-- Keep the client release and its other properties. -->
  <properties>
    <cedar.version>{version}</cedar.version>
    <other.version>3.0.15</other.version>
  </properties>
  <dependencyManagement><dependencies>
    <dependency><groupId>org.metadatacenter</groupId><artifactId>cedar-artifact-library</artifactId>
      <version>${{cedar.version}}</version></dependency>
  </dependencies></dependencyManagement>
</project>""")
    return location


@pytest.fixture
def home(tmp_path):
    pom(tmp_path, 'cedar-parent', '3.0.16-SNAPSHOT', parent=True)
    with use_context(InvocationContext(environment={})), patch.object(Util, 'cedar_home', str(tmp_path)):
        yield tmp_path


def test_check_and_apply_only_change_the_shared_pin(home):
    files = [pom(home, name, '3.0.15') for name in java_clients.CLIENTS]
    before = [file.read_bytes() for file in files]
    runner = CliRunner()
    assert runner.invoke(check.app, ['java-clients']).exit_code == 1
    assert before == [file.read_bytes() for file in files]
    result = runner.invoke(check.app, ['java-clients', '--apply'])
    assert result.exit_code == 0, result.output
    for file, original in zip(files, before):
        assert file.read_bytes() == original.replace(b'<cedar.version>3.0.15', b'<cedar.version>3.0.16-SNAPSHOT')
    assert not java_clients.differences(home, apply=True)
    assert runner.invoke(check.app, ['java-clients']).exit_code == 0


def test_never_partially_edit_or_guess_an_independent_pin(home):
    first = pom(home, 'cedar-adapters', '3.0.15')
    second = pom(home, 'mcp/cedar-cee-mcp', '3.0.15')
    second.write_text(second.read_text().replace('${cedar.version}', '3.0.15'))
    with pytest.raises(ValueError, match='each platform dependency'):
        java_clients.differences(home, apply=True)
    assert '<cedar.version>3.0.15</cedar.version>' in first.read_text()


def test_reject_inconsistent_platform_and_paths_outside_the_workspace(home):
    with pytest.raises(ValueError, match='path'):
        java_clients.clients(home, ['../other'])
    parent = home / 'cedar-parent/pom.xml'
    parent.write_text(parent.read_text().replace('<version>3.0.16-SNAPSHOT', '<version>3.0.17-SNAPSHOT'))
    with pytest.raises(ValueError, match='matching project'):
        java_clients.platform_version(home)


def test_module_can_inherit_but_cannot_override_the_platform_version(home):
    root = pom(home, 'cedar-adapters', '3.0.16-SNAPSHOT')
    root.write_text(root.read_text().replace('</project>', '<modules><module>fhir</module></modules></project>'))
    child = root.parent / 'fhir/pom.xml'
    child.parent.mkdir()
    child.write_text("""<project><artifactId>client-fhir</artifactId>
      <dependencies><dependency><groupId>org.metadatacenter</groupId>
      <artifactId>cedar-artifact-library</artifactId></dependency></dependencies></project>""")
    assert not java_clients.differences(home)
    inherited = child.read_text()
    child.write_text(inherited.replace('</dependency>', '<version>${fhir.registry.version}</version></dependency>'))
    with pytest.raises(ValueError, match='each platform dependency'):
        java_clients.differences(home)
    child.write_text(inherited.replace('</project>', '<properties><cedar.version>3.0.15</cedar.version></properties></project>'))
    with pytest.raises(ValueError, match='only once'):
        java_clients.differences(home)


def test_build_uses_the_platform_version_even_with_a_stale_standalone_pin(home):
    client = pom(home, 'cedar-adapters', '3.0.15')
    (client.parent / 'mvnw').touch()
    other = pom(home, 'other-client', '2.9.19')
    with patch.object(build, 'execute_build') as execute:
        result = CliRunner().invoke(build.app, ['java-clients', '--repo', 'cedar-adapters', '--repo', 'other-client'])
    assert result.exit_code == 0, result.output
    commands = [task.command_list[0] for task in execute.call_args.args[0].tasks]
    assert commands[0].startswith('./mvnw clean verify')
    assert commands[1].startswith('mvn clean verify')
    assert all('-Dcedar.version=3.0.16-SNAPSHOT' in cmd for cmd in commands)
    assert '2.9.19' in other.read_text()
    assert '<cedar.version>3.0.15</cedar.version>' in client.read_text()


def test_platform_build_only_overrides_mcp_servers_using_cedar_libraries(home):
    mcp = Repo('mcp', RepoType.MISC, [])
    for name in ('cedar-cee-mcp', 'cedar-artifact-mcp', 'cedar-artifact-rest-mcp'):
        repo = Repo(name, RepoType.JAVA, [])
        mcp.add_sub_repo(repo)
        command = BuildShellTaskFactory.maven_clean_install(repo).command_list[0]
        assert ('-Dcedar.version=3.0.16-SNAPSHOT' in command) == (name != 'cedar-artifact-rest-mcp')
    assert '-Dcedar.version' not in BuildShellTaskFactory.maven_command(Repo('cedar-parent', RepoType.JAVA, []))
