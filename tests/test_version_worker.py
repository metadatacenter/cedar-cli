"""The versions the check reads from each repository's own files, and what it says when one is absent."""
import json
import os
from unittest.mock import patch

import pytest

from org.metadatacenter.model.Repo import Repo
from org.metadatacenter.model.RepoRelation import RepoRelation
from org.metadatacenter.model.RepoRelationType import RepoRelationType
from org.metadatacenter.model.RepoType import RepoType
from org.metadatacenter.model.GitSyncState import GitSyncState
from org.metadatacenter.model.VersionReport import VersionReport
from org.metadatacenter.model.VersionType import VersionType
from org.metadatacenter.util.InvocationContext import InvocationContext, use_context
from org.metadatacenter.worker.VersionWorker import VersionWorker

POM = '<project xmlns="http://maven.apache.org/POM/4.0.0"><version>{}</version>{}</project>'


@pytest.fixture
def estate(tmp_path):
    with use_context(InvocationContext(environment={**os.environ, 'CEDAR_HOME': str(tmp_path)})), \
         patch('org.metadatacenter.worker.VersionWorker.GitSync.state_for_dir',
               return_value=GitSyncState.tracking('develop', 0, 0, 60.0)):
        yield tmp_path


def repository(estate, name, version_list=(), repo_type=RepoType.ANGULAR_JS):
    (estate / name).mkdir()
    return Repo(name, repo_type, list(version_list))


def write_package(directory, version, lock=None, root=None):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'package.json').write_text(json.dumps({'version': version}))
    (directory / 'package-lock.json').write_text(json.dumps(
        {'version': lock or version, 'packages': {'': {'version': root or version}}}))


def versions(report):
    return [(entry.dir_suffix, entry.file_name, entry.version_type, entry.version) for entry in report.entries]


def test_a_distributed_package_is_reported_under_its_own_kinds(estate):
    repo = repository(estate, 'cedar-editor', [
        VersionType.PACKAGE_OWN, VersionType.DIST_NPM_PACKAGE_OWN, VersionType.DIST_NPM_PACKAGE_LOCK_OWN,
        VersionType.DIST_NPM_PACKAGE_LOCK_PACKAGES_OWN])
    write_package(estate / 'cedar-editor', '1.0.0')
    write_package(estate / 'cedar-editor/dist-npm', '1.0.1', '1.0.2', '1.0.3')
    relation = RepoRelation(repo, RepoRelationType.IS_SOURCE_OF, repo,
                            {RepoRelation.TARGET_SUB_FOLDER: 'dist-npm'})
    report = VersionReport()
    with patch('org.metadatacenter.worker.VersionWorker.GlobalContext.repos.get_relations', return_value=[relation]):
        VersionWorker().analyze_angular_js(repo, report)
    assert [(kind, version) for _, _, kind, version in versions(report)] == [
        (VersionType.PACKAGE_OWN, '1.0.0'), (VersionType.DIST_NPM_PACKAGE_OWN, '1.0.1'),
        (VersionType.DIST_NPM_PACKAGE_LOCK_OWN, '1.0.2'), (VersionType.DIST_NPM_PACKAGE_LOCK_PACKAGES_OWN, '1.0.3')]


@pytest.mark.parametrize('content', [None, '{', '[]'])
def test_a_missing_or_unreadable_package_file_is_reported_rather_than_raised(estate, content):
    repo = repository(estate, 'cedar-editor', [VersionType.PACKAGE_OWN, VersionType.PACKAGE_LOCK_OWN])
    if content is not None:
        for name in ('package.json', 'package-lock.json'):
            (estate / 'cedar-editor' / name).write_text(content)
    report = VersionReport()
    VersionWorker().analyze_npm_package(repo, report)
    assert versions(report) == [
        ('/cedar-editor', 'package.json', VersionType.PACKAGE_OWN, 'MISSING'),
        ('/cedar-editor', 'package-lock.json', VersionType.PACKAGE_LOCK_OWN, 'MISSING')]


def test_a_pom_module_is_named_where_it_is_and_an_empty_one_is_passed_over(estate):
    repo = repository(estate, 'cedar-server', repo_type=RepoType.JAVA)
    (estate / 'cedar-server/pom.xml').write_text(POM.format(
        '2.0.0', '<modules><module/><module> core </module><module>gone</module><module>../other</module></modules>'))
    (estate / 'cedar-server/core').mkdir()
    (estate / 'cedar-server/core/pom.xml').write_text(POM.format('2.0.1', ''))
    report = VersionReport()
    VersionWorker().analyze_java_wrapper(repo, report)
    assert [(where, version) for where, _, _, version in versions(report)] == [
        ('/cedar-server', '2.0.0'), ('/cedar-server/core', '2.0.1'), ('/cedar-server/gone', 'MISSING')]


def test_docker_images_are_read_in_name_order_whatever_the_directory_returns(estate):
    repo = repository(estate, 'cedar-docker-build')
    for name in ('b', 'a', 'c'):
        (estate / 'cedar-docker-build' / name).mkdir()
        (estate / 'cedar-docker-build' / name / 'Dockerfile').write_text('ENV CEDAR_VERSION=2.0.0\n')
    report = VersionReport()
    with patch('org.metadatacenter.worker.VersionWorker.os.listdir', return_value=['b', 'c', 'a']):
        VersionWorker.analyze_docker_build(repo, report)
    assert [where.rpartition('/')[2] for where, _, _, _ in versions(report)] == ['a', 'b', 'c', 'cedar-docker-build']
    assert versions(report)[-1][3] == 'MISSING', 'an image list that cannot be read is not a passing one'


def test_a_missing_checkout_and_a_file_without_a_version_are_never_shown_as_passing(estate):
    kept, absent, silent = (repository(estate, name) for name in ('kept', 'absent', 'silent'))
    report = VersionReport()
    report.add(kept, '/kept', 'pom.xml', VersionType.POM_OWN, '2.0.0')
    VersionWorker.mark_missing(absent, report)
    report.add(silent, '/silent', '.env', VersionType.ENV_CEDAR_DOCKER_VERSION, '')
    report.summarize()
    by_repo = {name: [entry for entry in report.entries if entry.repo.name == name]
               for name in ('kept', 'absent', 'silent')}
    rollups = {name: VersionWorker.rollup_status(entries, False) for name, entries in by_repo.items()}
    assert rollups == {'kept': '✅', 'absent': '🚫', 'silent': ''}
    unversioned, = by_repo['silent']
    assert (unversioned.cnt_ok, unversioned.cnt_unknown) == (0, 1)


def test_a_report_in_which_nothing_declares_a_version_has_no_candidate(estate):
    report = VersionReport()
    report.add(repository(estate, 'silent'), '/silent', '', VersionType.UNKNOWN, '')
    report.summarize()
    assert report.version_candidate == ''
