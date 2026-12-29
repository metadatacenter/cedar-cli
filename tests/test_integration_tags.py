import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import typer

from org.metadatacenter import build
from org.metadatacenter.util.IntegrationTags import scan, tagged_classes
from org.metadatacenter.worker import IntegrationTagWorker as worker_module
from org.metadatacenter.worker.IntegrationTagWorker import IntegrationTagWorker

PACKAGE = 'src/test/java/org/example'


def write(root, name, body, directory=PACKAGE):
    path = Path(root) / directory / f'{name}.java'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'package org.example;\n\n{body}\n')
    return path


SERVER_SUITE = '''import io.dropwizard.testing.junit5.DropwizardAppExtension;
{tag}public class {name} {{
  static final DropwizardAppExtension<Object> APP = null;
  @Test void answers() {{}}
}}'''

UNIT_SUITE = '''public class {name} {{
  @Test void adds() {{}}
}}'''


class IntegrationTagAnalysisTest(unittest.TestCase):
    """Which classes the check names, read from test sources laid out as a repository holds them."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = self.directory.name

    def tearDown(self):
        self.directory.cleanup()

    def names(self):
        return [finding.name for finding in scan(self.root).findings]

    def test_untagged_server_suite_is_named_with_what_it_starts(self):
        write(self.root, 'RoutesTest', SERVER_SUITE.format(tag='', name='RoutesTest'))
        report = scan(self.root)
        self.assertEqual(['RoutesTest'], [finding.name for finding in report.findings])
        self.assertEqual('starts a Dropwizard application', report.findings[0].reason)

    def test_tagged_server_suite_passes(self):
        write(self.root, 'RoutesTest',
              SERVER_SUITE.format(tag='@Tag("integration")\n', name='RoutesTest'))
        self.assertEqual([], self.names())

    def test_tagged_classes_are_named_with_their_package_and_include_subclasses(self):
        write(self.root, 'RoutesTest',
              SERVER_SUITE.format(tag='@Tag("integration")\n', name='RoutesTest'))
        write(self.root, 'AdminRoutesTest',
              'public class AdminRoutesTest extends RoutesTest {\n  @Test void refuses() {}\n}')
        write(self.root, 'SumTest', UNIT_SUITE.format(name='SumTest'))
        write(self.root, 'StoreTest', SERVER_SUITE.format(tag='', name='StoreTest'))
        write(self.root, 'ModuleTest',
              SERVER_SUITE.format(tag='@Tag("integration")\n', name='ModuleTest'),
              'module/' + PACKAGE)
        self.assertEqual({'org.example.RoutesTest', 'org.example.AdminRoutesTest',
                          'org.example.ModuleTest'}, tagged_classes(self.root))

    def test_suite_with_only_qualified_test_annotations_is_still_a_suite(self):
        write(self.root, 'TransitionTest', '''public class TransitionTest {
  static final DropwizardAppExtension<Object> APP = null;
  @org.junit.jupiter.params.ParameterizedTest void moves() {}
}''')
        report = scan(self.root)
        self.assertEqual((1, ['TransitionTest']),
                         (report.classes, [finding.name for finding in report.findings]))

    def test_qualified_integration_tag_counts(self):
        write(self.root, 'RoutesTest', SERVER_SUITE.format(
            tag='@org.junit.jupiter.api.Tag("integration")\n', name='RoutesTest'))
        self.assertEqual([], self.names())

    def test_unit_suite_is_not_an_integration_class(self):
        write(self.root, 'MathTest', UNIT_SUITE.format(name='MathTest'))
        report = scan(self.root)
        self.assertEqual((1, 0, []), (report.classes, report.integration, report.findings))

    def test_tag_on_a_base_class_covers_its_subclasses(self):
        write(self.root, 'AbstractServerTest', '''@Tag("integration")
public abstract class AbstractServerTest {
  static final DropwizardAppExtension<Object> APP = null;
}''')
        write(self.root, 'ReadTest', 'public class ReadTest extends AbstractServerTest {\n  @Test void reads() {}\n}')
        report = scan(self.root)
        self.assertEqual((2, []), (report.integration, report.findings))

    def test_untagged_base_is_named_once_for_itself_and_its_subclasses(self):
        write(self.root, 'AbstractServerTest', '''public abstract class AbstractServerTest {
  static final DropwizardAppExtension<Object> APP = null;
}''')
        write(self.root, 'ReadTest', 'public class ReadTest extends AbstractServerTest {\n  @Test void reads() {}\n}')
        write(self.root, 'WriteTest', 'public class WriteTest extends AbstractServerTest {\n  @Test void writes() {}\n}')
        findings = scan(self.root).findings
        self.assertEqual([('AbstractServerTest', 2)], [(f.name, f.subclasses) for f in findings])

    def test_suite_using_a_helper_that_starts_a_store_is_named(self):
        write(self.root, 'ScratchNeo4j', '''public final class ScratchNeo4j {
  static Object start() { return Neo4jBuilders.newInProcessBuilder().build(); }
}''')
        write(self.root, 'QueryTest', '''public class QueryTest {
  @Test void queries() { ScratchNeo4j.start(); }
}''')
        findings = scan(self.root).findings
        self.assertEqual(['QueryTest'], [finding.name for finding in findings])
        self.assertEqual('uses ScratchNeo4j, which starts an embedded Neo4j', findings[0].reason)

    def test_helper_that_is_not_a_suite_is_not_named(self):
        write(self.root, 'ScratchNeo4j', '''public final class ScratchNeo4j {
  static Object start() { return Neo4jBuilders.newInProcessBuilder().build(); }
}''')
        self.assertEqual([], self.names())

    def test_a_mention_in_a_comment_starts_nothing(self):
        write(self.root, 'ContractTest', '''/** The routes {@link RouteMatrixTest} boots with DropwizardAppExtension. */
public class ContractTest {
  // A RedisServer is not needed here.
  @Test void reads() {}
}''')
        write(self.root, 'RouteMatrixTest',
              SERVER_SUITE.format(tag='@Tag("integration")\n', name='RouteMatrixTest'))
        report = scan(self.root)
        self.assertEqual((1, []), (report.integration, report.findings))

    def test_mocked_search_client_is_a_unit_test(self):
        write(self.root, 'IndexingTest', '''import org.opensearch.client.RestHighLevelClient;
public class IndexingTest {
  RestHighLevelClient client = mock(RestHighLevelClient.class);
  @Test void indexes() {}
}''')
        self.assertEqual([], self.names())

    def test_only_a_mocked_search_client_excuses_the_suite(self):
        """A suite can mock some other client and still talk to a real engine."""
        for mocked, untagged in (
                ('@Mock HttpClient http;', True),
                ('HttpClient http = mock(HttpClient.class);', True),
                ('@Mock private RestHighLevelClient client;', False),
                ('@Mock(answer = X) OpenSearchAsyncClient client;', False)):
            with self.subTest(mocked=mocked):
                write(self.root, 'SearchTest', f'''import org.opensearch.client.RestHighLevelClient;
import org.opensearch.client.opensearch.OpenSearchAsyncClient;
public class SearchTest {{
  {mocked}
  Object engine = new RestHighLevelClient(null);
  @Test void searches() {{}}
}}''')
                self.assertEqual(['SearchTest'] if untagged else [], self.names())

    def test_a_comment_marker_inside_a_literal_hides_nothing_after_it(self):
        for literal in ('"http://localhost"', '"/*"', "'\"'", '"""\n  // text\n  """'):
            with self.subTest(literal=literal):
                write(self.root, 'RoutesTest', f'''public class RoutesTest {{
  Object url = {literal}; DropwizardAppExtension<Object> app = null;
  @Test void answers() {{}}
}}''')
                self.assertEqual(['RoutesTest'], self.names())

    def test_a_class_name_two_packages_reuse_ends_the_search_and_hides_neither(self):
        """Parents are matched by simple name, so a reused one reads as a class that is its own ancestor."""
        other = 'module/src/test/java/org/other'
        write(self.root, 'RoutesTest', 'public class RoutesTest { DropwizardAppExtension<Object> app; }')
        write(self.root, 'MiddleTest', 'public class MiddleTest extends RoutesTest { @Test void answers() {} }')
        write(self.root, 'RoutesTest', 'public class RoutesTest extends MiddleTest { @Test void more() {} }', other)
        write(self.root, 'SameTest', '''public class SameTest extends org.base.SameTest {
  DropwizardAppExtension<Object> app; @Test void answers() {} }''')
        self.assertTrue({'RoutesTest', 'SameTest'} <= set(self.names()), self.names())

    def test_constructed_search_client_needs_the_tag(self):
        write(self.root, 'SearchIT', '''import org.opensearch.client.RestHighLevelClient;
public class SearchIT {
  RestHighLevelClient client = new RestHighLevelClient(null);
  @Test void searches() {}
}''')
        self.assertEqual(['SearchIT'], self.names())

    def test_main_sources_and_build_output_are_not_read(self):
        write(self.root, 'Server', SERVER_SUITE.format(tag='', name='Server'),
              directory='src/main/java/org/example')
        write(self.root, 'Generated', SERVER_SUITE.format(tag='', name='Generated'),
              directory='target/generated-test-sources/src/test/java/org/example')
        self.assertEqual(0, scan(self.root).classes)

    def test_each_module_of_a_repository_is_read(self):
        write(self.root, 'RoutesTest', SERVER_SUITE.format(tag='', name='RoutesTest'),
              directory='server-application/src/test/java/org/example')
        write(self.root, 'MathTest', UNIT_SUITE.format(name='MathTest'),
              directory='server-core/src/test/java/org/example')
        report = scan(self.root)
        self.assertEqual((2, ['RoutesTest']), (report.classes, [f.name for f in report.findings]))
        self.assertEqual(Path('server-application/src/test/java/org/example/RoutesTest.java'),
                         report.findings[0].path)


class IntegrationTagWorkerTest(unittest.TestCase):
    """The verdict the command, the Java build and the train advisory act on."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.addCleanup(self.directory.cleanup)
        self.tagged = self.root / 'cedar-tagged-server'
        self.untagged = self.root / 'cedar-untagged-server'
        write(self.tagged, 'RoutesTest',
              SERVER_SUITE.format(tag='@Tag("integration")\n', name='RoutesTest'))
        write(self.untagged, 'RoutesTest', SERVER_SUITE.format(tag='', name='RoutesTest'))

    def run_against(self, *roots):
        reports = [(root.name, scan(root)) for root in roots]
        with patch.object(IntegrationTagWorker, 'reports', return_value=reports), \
                patch.object(worker_module, 'console'):
            return IntegrationTagWorker.check_test_tags(), IntegrationTagWorker.findings()

    def test_untagged_class_fails_and_is_named_with_its_repository(self):
        code, findings = self.run_against(self.tagged, self.untagged)
        self.assertEqual(1, code)
        self.assertEqual(['cedar-untagged-server/src/test/java/org/example/RoutesTest.java: '
                          'RoutesTest starts a Dropwizard application'], findings)

    def test_fully_tagged_estate_passes(self):
        self.assertEqual((0, []), self.run_against(self.tagged))

    def test_no_test_classes_at_all_fails_rather_than_passing_vacuously(self):
        with patch.object(IntegrationTagWorker, 'reports', return_value=[]), \
                patch.object(worker_module, 'console'):
            self.assertEqual(1, IntegrationTagWorker.check_test_tags())


class JavaBuildIntegrationTagTest(unittest.TestCase):
    """`cedarcli build java` refuses before any Maven work, and only when it would run the tests."""

    FINDING = ['cedar-x/src/test/java/RoutesTest.java: RoutesTest starts a Dropwizard application']

    def build(self, findings, **options):
        options = {'dry_run': False, 'dump_plan': False, 'tests': True, **options}
        with patch.object(IntegrationTagWorker, 'findings', return_value=findings) as asked, \
                patch.object(build, 'execute_build') as executed, \
                patch.object(build, 'configure_java_tests'), \
                patch.object(build, 'GlobalContext'), \
                patch.object(build, 'BuildPlanner'), \
                patch.object(build, 'console'):
            try:
                build.java(**options)
                code = 0
            except typer.Exit as exit_:
                code = exit_.exit_code
        return code, asked.called, executed.called

    def test_untagged_class_refuses_before_maven(self):
        self.assertEqual((1, True, False), self.build(self.FINDING))

    def test_tagged_estate_builds(self):
        self.assertEqual((0, True, True), self.build([]))

    def test_build_without_tests_does_not_ask(self):
        self.assertEqual((0, False, True), self.build(self.FINDING, tests=False))

    def test_dry_run_does_not_ask(self):
        self.assertEqual((0, False, True), self.build(self.FINDING, dry_run=True))


if __name__ == '__main__':
    unittest.main()
