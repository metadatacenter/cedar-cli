from contextlib import redirect_stdout
import io
import json
import unittest
from unittest.mock import patch

import requests

from org.metadatacenter import version_lifecycle
from org.metadatacenter.version_lifecycle import analyze
from org.metadatacenter.version_consistency import COLLECTIONS, FIELDS
from org.metadatacenter.version_documents import InventoryError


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

    def post(self, url, json, timeout, allow_redirects):
        assert not allow_redirects
        if not json['statements']:
            self.posts.append((url.partition('/tx')[2], {'statement': 'commit'}))
            return self.answer({'errors': [], 'results': []})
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
        if text.startswith('UNWIND'):
            return self.answer({'errors': [], 'results': [{'data': [{'row': [len(statement['parameters']['updates'])]}]}]})
        raise AssertionError(text)

    @staticmethod
    def answer(body):
        response = requests.Response()
        response.status_code, response._content = 200, json.dumps(body).encode()
        return response

    def delete(self, url, timeout, allow_redirects):
        self.deleted.append(url)

    def close(self):
        self.closed = True


class CheckVersioningTests(unittest.TestCase):
    ENVIRONMENT = {'CEDAR_NEO4J_HOST': 'neo4j', 'CEDAR_NEO4J_USER_NAME': 'user', 'CEDAR_NEO4J_USER_PASSWORD': 'secret'}

    @staticmethod
    def documents(rows):
        docs = {name: [] for name in COLLECTIONS.values()}
        for item in rows:
            node = item['node']
            docs[COLLECTIONS[node['resourceType']]].append(
                {k: node[k] for k in ('@id', *FIELDS) if k in node})
        return docs

    def check(self, database, apply=False, environment=None, documents=None):
        if documents is None:
            documents = self.documents(database.rows if database else [])
        output = io.StringIO()
        with patch.object(version_lifecycle, 'invocation_environment', lambda: environment or self.ENVIRONMENT), \
                patch.object(version_lifecycle, 'read_documents', side_effect=[documents]), \
                patch.object(version_lifecycle.requests, 'Session', lambda: database or Neo4j([])), redirect_stdout(output):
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
        self.assertEqual(['', '/9', '/9', '/9', '/9', '/9/commit'], [url for url, _ in database.posts])
        self.assertEqual({'updates': [{'id': 'a', 'resourceType': 'template', 'isLatestVersion': True, 'isLatestDraftVersion': False,
                                       'isLatestPublishedVersion': True}]}, database.posts[3][1]['parameters'])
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

    def test_mongo_disagreement_excludes_both_series_but_reports_all_skipped_flags(self):
        rows = [row('urn:a', latest=True), row('urn:b', 'urn:a', version='2.0.0'), row('urn:c'), row('safe')]
        documents = self.documents(rows)
        documents['templates'][1]['pav:previousVersion'] = 'urn:c'
        database = Neo4j(rows)
        code, output = self.check(database, apply=True, documents=documents)
        report = json.loads(output)
        self.assertEqual((1, 1, 4, 3), (code, report['repaired'], report['scope']['compared'],
                                        report['scope']['matched']))
        self.assertEqual({'urn:a', 'urn:b', 'urn:c'}, {f['id'] for f in report['findings']})
        self.assertEqual('pav:previousVersion', report['findings'][-1]['field'])
        [update] = database.posts[3][1]['parameters']['updates']
        self.assertEqual('safe', update['id'])
        self.assertIn('CedarVersionProjection', database.posts[3][1]['statement'])

    def test_incomplete_scans_and_queue_failure_never_commit(self):
        for docs, fault in [(InventoryError('scan failed'), None), ({}, None),
                            (None, ('OPTIONAL MATCH (p:', requests.Timeout('secret')))]:
            with self.subTest(docs=docs, fault=fault):
                db = Neo4j([row('a')], fault=fault)
                code, output = self.check(db, apply=True, documents=docs)
                report = json.loads(output)
                self.assertEqual((1, False, 0), (code, report['complete'], report['repaired']))
                self.assertTrue(db.deleted)
                self.assertFalse(any(url.endswith('commit') or 'UNWIND' in stmt['statement']
                                     for url, stmt in db.posts))

    def test_incomplete_identity_blocks_even_unrelated_repairs(self):
        rows = [row('a'), row('b')]
        for side in ('graph', 'mongo'):
            docs = self.documents(rows)
            db = Neo4j([row('a'), row('b')])
            target = db.rows[1]['node'] if side == 'graph' else docs['templates'][1]
            del target['@id']
            code, output = self.check(db, apply=True, documents=docs)
            report = json.loads(output)
            self.assertEqual((1, False, 0), (code, report['complete'], report['repaired']))
            self.assertTrue(db.deleted)
            self.assertIn('invalid-id', output)

    def test_duplicate_nodes_do_not_disappear_or_get_updated(self):
        db = Neo4j([row('a'), row('a')])
        code, output = self.check(db, apply=True, documents=self.documents([row('a')]))
        report = json.loads(output)
        self.assertEqual((1, 2, 0), (code, report['artifacts'], report['repaired']))
        self.assertIn('duplicate-node', output)
        self.assertIn('WITH a, collect', db.posts[1][1]['statement'])
        self.assertTrue(db.deleted)

    def test_missing_and_duplicate_documents_exclude_the_entire_series(self):
        for copies in (0, 2):
            rows = [row('urn:a', latest=True), row('urn:b', 'urn:a', version='2.0.0')]
            db = Neo4j(rows)
            code, output = self.check(db, apply=True, documents=self.documents(rows[:1] * copies + rows[1:]))
            self.assertEqual((1, 0), (code, json.loads(output)['repaired']))
            self.assertTrue(db.deleted)
            self.assertNotIn('UNWIND', str(db.posts))

    def test_value_constraint_flags_are_reported_but_never_repaired(self):
        item = row('urn:constraint')
        item['node']['resourceType'] = 'value-constraint'
        db = Neo4j([item])
        code, output = self.check(db, apply=True)
        report = json.loads(output)
        self.assertEqual((1, 0, 1), (code, report['repaired'], report['scope']['matched']))
        [finding] = report['findings']
        self.assertEqual(('urn:constraint', 'incorrect-latest-flags'), (finding['id'], finding['issue']))
        self.assertFalse(any(stmt['statement'].startswith('UNWIND') for _, stmt in db.posts))
        self.assertTrue(db.deleted)

    def test_repair_keeps_the_original_write_scope_in_a_mixed_inventory(self):
        rows = []
        for kind in COLLECTIONS:
            item = row('urn:' + kind)
            item['node']['resourceType'] = kind
            rows.append(item)
        db = Neo4j(rows)
        code, output = self.check(db, apply=True)
        report = json.loads(output)
        self.assertEqual((1, 3), (code, report['repaired']))
        self.assertEqual(['urn:value-constraint'], [f['id'] for f in report['findings']])
        [updates] = [stmt['parameters']['updates'] for _, stmt in db.posts if stmt['statement'].startswith('UNWIND')]
        self.assertEqual({'urn:template', 'urn:element', 'urn:field'}, {u['id'] for u in updates})

    def test_value_constraint_and_all_queues_in_scope(self):
        item = row('a', latest=True, published=True)
        item['node']['resourceType'] = 'value-constraint'
        db = Neo4j([item], queues=(1, 2, 3))
        code, output = self.check(db)
        report = json.loads(output)
        self.assertEqual((1, 1, 2, 3), (code, report['pendingProjections'], report['pendingDeletions'],
                                        report['parkedDeletions']))
        scope = report['scope']
        self.assertEqual(list(COLLECTIONS), scope['resourceTypes'])
        self.assertEqual(list(COLLECTIONS), db.posts[0][1]['parameters']['types'])
        self.assertEqual(1, scope['byType']['value-constraint']['matched'])
        self.assertEqual(1, scope['mongoDocuments'])

    def test_malformed_graph_fields_and_queue_counts_do_not_pass(self):
        for field in FIELDS:
            item = row('a')
            item['node'][field] = ['secret']
            code, output = self.check(Neo4j([item]), apply=True)
            self.assertEqual((1, 0), (code, json.loads(output)['repaired']))
        for counts in ([], [0], [0, 0, None], [False, 0, 0], [0, -1, 0]):
            db = Neo4j([row('a')], queues=counts)
            code, output = self.check(db, apply=True)
            self.assertEqual((1, False), (code, json.loads(output)['complete']))
            self.assertTrue(db.deleted)

    def test_short_version_in_graph_stays_invalid_even_if_equivalent(self):
        db = Neo4j([row('a', version='1')])
        code, output = self.check(db, apply=True, documents=self.documents([row('a')]))
        self.assertEqual(1, code)
        self.assertEqual([{'id': 'a', 'issue': 'invalid-version'}], json.loads(output)['findings'])
        self.assertTrue(db.deleted)

    def test_cli_uses_invocation_environment_and_returns_json_and_exit_status(self):
        from typer.testing import CliRunner
        from org.metadatacenter import check
        from org.metadatacenter.util.InvocationContext import InvocationContext, use_context

        docs = self.documents([row('a')])
        docs['templates'][0]['bibo:status'] = 'bibo:draft'
        db = Neo4j([row('a', latest=True, published=True)])
        with use_context(InvocationContext(environment=self.ENVIRONMENT)), \
                patch.object(version_lifecycle.requests, 'Session', return_value=db), \
                patch.object(version_lifecycle, 'read_documents', return_value=docs) as read:
            result = CliRunner().invoke(check.app, ['artifact-versioning'])
        read.assert_called_once_with(self.ENVIRONMENT)
        self.assertEqual(1, result.exit_code)
        [issue] = json.loads(result.stdout)['findings']
        self.assertEqual(('bibo:status', 'bibo:draft', 'bibo:published'),
                         (issue['field'], issue['mongodb'], issue['neo4j']))
        self.assertNotIn('secret', result.stdout)
        self.assertFalse(any('SET' in s['statement'] for _, s in db.posts))

    def test_failed_queue_read_after_updates_rolls_back(self):
        class FailureAfterUpdate(Neo4j):
            def post(self, *args, **kwargs):
                if self.posts and self.posts[-1][1]['statement'].startswith('UNWIND'):
                    raise requests.Timeout('secret')
                return super().post(*args, **kwargs)

        db = FailureAfterUpdate([row('a')])
        code, output = self.check(db, apply=True)
        self.assertEqual((1, 0), (code, json.loads(output)['repaired']))
        self.assertTrue(db.deleted)
        self.assertIn('incorrect-latest-flags', output)
        self.assertIn('incomplete-audit', output)

    def test_failed_flag_count_rolls_back(self):
        class NoUpdates(Neo4j):
            def post(self, *args, **kwargs):
                response = super().post(*args, **kwargs)
                if self.posts[-1][1]['statement'].startswith('UNWIND'):
                    return self.answer({'errors': [], 'results': [{'data': [{'row': [0]}]}]})
                return response

        db = NoUpdates([row('a')])
        code, output = self.check(db, apply=True)
        self.assertEqual((1, 0), (code, json.loads(output)['repaired']))
        self.assertTrue(db.deleted)

    def test_relationship_only_target_is_also_unsafe(self):
        rows = [row('a'), row('b')]
        rows[1]['previous'] = ['a']
        db = Neo4j(rows)
        code, output = self.check(db, apply=True)
        self.assertEqual((1, 0), (code, json.loads(output)['repaired']))
        self.assertTrue(db.deleted)
