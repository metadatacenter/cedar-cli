from contextlib import redirect_stdout
import io
import json
import unittest
from unittest.mock import patch

import requests

from org.metadatacenter import version_lifecycle
from org.metadatacenter.version_lifecycle import analyze


def row(key, previous=None, status='bibo:published', version='1.0.0', latest=False, draft=False, published=False):
    node = {'@id': key, 'resourceType': 'template', 'pav:version': version, 'bibo:status': status,
            'isLatestVersion': latest, 'isLatestDraftVersion': draft, 'isLatestPublishedVersion': published}
    if previous:
        node['pav:previousVersion'] = previous
    return {'node': node, 'previous': [previous] if previous else []}


class VersionLifecycleTests(unittest.TestCase):
    def test_legacy_flags_are_repairable_without_guessing_history(self):
        rows = [row('a'), row('b', 'a', 'bibo:draft', '1.0.1')]
        findings, expected = analyze(rows)
        self.assertEqual({'incorrect-latest-flags'}, {f['issue'] for f in findings})
        self.assertTrue(expected['a']['isLatestPublishedVersion'])
        self.assertFalse(expected['a']['isLatestVersion'])
        self.assertTrue(expected['b']['isLatestVersion'])

    def test_broken_and_branched_series_are_not_repaired(self):
        rows = [row('a'), row('b', 'a', version='2.0.0'), row('c', 'a', version='3.0.0'), row('d', 'missing')]
        findings, expected = analyze(rows)
        self.assertEqual({}, expected)
        self.assertIn('branched-history', {f['issue'] for f in findings})
        self.assertIn('missing-predecessor', {f['issue'] for f in findings})

    def test_cycles_terminate_and_are_reported(self):
        findings, expected = analyze([row('a', 'b'), row('b', 'a', version='2.0.0')])
        self.assertEqual({}, expected)
        self.assertIn('non-increasing-version', {f['issue'] for f in findings})

    def test_relationship_disagreement_and_multiple_drafts_are_reported(self):
        rows = [row('a', status='bibo:draft'), row('b', 'a', 'bibo:draft', '1.0.1')]
        rows[1]['previous'] = []
        findings, expected = analyze(rows)
        self.assertEqual({}, expected)
        self.assertTrue({'multiple-drafts', 'draft-has-successor', 'property-relationship-disagreement'} <= {f['issue'] for f in findings})

    def test_healthy_series_and_numeric_ordering(self):
        rows = [row('a', version='2.0.0'), row('b', 'a', version='10.0.0', latest=True, published=True)]
        self.assertEqual([], analyze(rows)[0])


class Neo4j:
    """A session answering the statements the check runs, from the rows it is given."""

    def __init__(self, rows, queues=(0, 0, 0), locked=True, fault=None):
        self.rows, self.queues, self.locked, self.fault = rows, list(queues), locked, fault
        self.auth, self.posts, self.deleted, self.closed = None, [], [], False

    def post(self, url, json, timeout):
        [statement] = json['statements']
        self.posts.append((url.partition('/tx')[2], statement))
        text = statement['statement']
        if self.fault and self.fault[0] in text:
            if isinstance(self.fault[1], Exception):
                raise self.fault[1]
            return self.answer({'errors': self.fault[1], 'results': []})
        if 'CedarVersionLock' in text:
            data = [{'row': ['lifecycle']}] if self.locked else []
            return self.answer({'errors': [], 'commit': 'http://neo4j:7474/db/neo4j/tx/9/commit', 'results': [{'data': data}]})
        if text.startswith('MATCH (a:Artifact)'):
            stored = [{'row': [{('_id' if k == '@id' else k.replace(':', '_')): v for k, v in item['node'].items()},
                               item['previous']]} for item in self.rows]
            return self.answer({'errors': [], 'results': [{'data': stored}]})
        if text.startswith('OPTIONAL MATCH'):
            return self.answer({'errors': [], 'results': [{'data': [{'row': self.queues}]}]})
        return self.answer({'errors': [], 'results': [{'data': []}]})

    @staticmethod
    def answer(body):
        response = requests.Response()
        response.status_code, response._content = 200, json.dumps(body).encode()
        return response

    def delete(self, url, timeout):
        self.deleted.append(url)

    def close(self):
        self.closed = True


class CheckVersioningTests(unittest.TestCase):
    ENVIRONMENT = {'CEDAR_NEO4J_HOST': 'neo4j', 'CEDAR_NEO4J_USER_NAME': 'user', 'CEDAR_NEO4J_USER_PASSWORD': 'secret'}

    def check(self, database, apply=False, environment=None):
        output = io.StringIO()
        with patch.object(version_lifecycle, 'invocation_environment', lambda: environment or self.ENVIRONMENT), \
                patch.object(version_lifecycle.requests, 'Session', lambda: database), redirect_stdout(output):
            code = version_lifecycle.check_versioning(apply=apply)
        self.assertNotIn('secret', output.getvalue())
        return code, output.getvalue()

    def test_a_consistent_graph_passes_and_states_what_was_audited(self):
        database = Neo4j([row('a', latest=True, published=True)])
        code, output = self.check(database)
        report = json.loads(output)
        self.assertEqual((0, 1, []), (code, report['scope']['auditedArtifacts'], report['findings']))
        self.assertEqual(['/commit', '/commit'], [url for url, _ in database.posts])
        self.assertEqual([], database.deleted)
        self.assertTrue(database.closed)

    def test_queued_work_fails_a_graph_without_findings(self):
        code, output = self.check(Neo4j([row('a', latest=True, published=True)], queues=(0, 0, 2)))
        self.assertEqual((1, 2), (code, json.loads(output)['parkedDeletions']))

    def test_a_check_reports_wrong_flags_and_writes_nothing(self):
        database = Neo4j([row('a')])
        code, output = self.check(database)
        self.assertEqual((1, 0), (code, json.loads(output)['repaired']))
        self.assertFalse(any('SET' in statement['statement'] for _, statement in database.posts))

    def test_a_repair_writes_the_derived_flags_inside_the_locked_transaction(self):
        broken = row('b')
        broken['node']['bibo:status'] = 'unknown'
        database = Neo4j([row('a'), broken])
        code, output = self.check(database, apply=True)
        report = json.loads(output)
        self.assertEqual((1, 1, ['invalid-status']),
                         (code, report['repaired'], [f['issue'] for f in report['findings']]))
        self.assertEqual(['', '/9', '/9/commit', '/commit'], [url for url, _ in database.posts])
        self.assertEqual({'updates': [{'id': 'a', 'isLatestVersion': True, 'isLatestDraftVersion': False,
                                       'isLatestPublishedVersion': True}]}, database.posts[2][1]['parameters'])
        self.assertEqual([], database.deleted)

    def test_a_repair_needs_the_lifecycle_implementation_deployed(self):
        database = Neo4j([row('a')], locked=False)
        code, output = self.check(database, apply=True)
        self.assertEqual(1, code)
        self.assertIn('Deploy the lifecycle implementation before applying flag repairs', output)
        self.assertEqual(['http://neo4j:7474/db/neo4j/tx/9'], database.deleted)

    def test_a_database_error_is_named_by_its_code_and_rolls_the_repair_back(self):
        database = Neo4j([row('a')], fault=('UNWIND', [
            {'code': 'Neo.TransientError.Transaction.DeadlockDetected', 'message': 'secret'}]))
        code, output = self.check(database, apply=True)
        self.assertEqual(1, code)
        self.assertIn('Neo.TransientError.Transaction.DeadlockDetected', output)
        self.assertEqual(['http://neo4j:7474/db/neo4j/tx/9'], database.deleted)

    def test_a_connection_failure_names_its_kind_and_no_address(self):
        database = Neo4j([], fault=('MATCH', requests.ConnectionError('http://user:secret@neo4j')))
        code, output = self.check(database)
        self.assertEqual(1, code)
        self.assertIn('could not complete (ConnectionError)', output)

    def test_a_profile_without_neo4j_settings_is_reported_by_variable(self):
        code, output = self.check(None, environment={'CEDAR_NEO4J_HOST': 'neo4j'})
        self.assertEqual(1, code)
        self.assertIn('CEDAR_NEO4J_USER_NAME, CEDAR_NEO4J_USER_PASSWORD', output)
