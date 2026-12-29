"""Inventory artifact version chains; repair only unambiguous derived flags."""
from collections import Counter
import json
import re
import requests
from org.metadatacenter.util.InvocationContext import invocation_environment
from org.metadatacenter.version_consistency import COLLECTIONS, FIELDS, compare, identifier
from org.metadatacenter.version_documents import InventoryError, read_documents

FLAGS = ('isLatestVersion', 'isLatestDraftVersion', 'isLatestPublishedVersion')
SCHEMA_TYPES = tuple(COLLECTIONS)
# Extending the read-only inventory must not extend the operator's write scope.
FLAG_REPAIR_TYPES = ('template', 'element', 'field')


class VersioningCheckError(RuntimeError):
    """A failure whose message holds no connection detail, so it can be shown to the operator."""


def analyze(rows):
    # The inventory reports duplicate and unusable identities. Never choose one
    # node to stand for two, even when their projected properties are identical.
    rows = [row for row in rows if identifier(row['node'].get('@id'))]
    counts = Counter(row['node']['@id'] for row in rows)
    rows = [row for row in rows if counts[row['node']['@id']] == 1]
    nodes = {row['node']['@id']: row['node'] for row in rows}
    links = {row['node']['@id']: row['previous'] for row in rows}
    findings, expected = [], {}
    children = {key: [] for key in nodes}
    versions = {}
    for key, node in nodes.items():
        raw = node.get('pav:version', '')
        if not isinstance(raw, str) or len(raw) > 32 or not re.fullmatch(
                r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)', raw):
            findings.append({'id': key, 'issue': 'invalid-version'})
        else:
            version = tuple(map(int, raw.split('.')))
            if not any(version) or max(version) > 2147483647:
                findings.append({'id': key, 'issue': 'invalid-version'})
            else:
                versions[key] = version
        if node.get('bibo:status') not in ('bibo:draft', 'bibo:published'):
            findings.append({'id': key, 'issue': 'invalid-status'})
        previous = node.get('pav:previousVersion')
        if previous is not None and not isinstance(previous, str):
            findings.append({'id': key, 'issue': 'invalid-predecessor'})
            continue
        if previous:
            if previous not in nodes:
                findings.append({'id': key, 'issue': 'missing-predecessor', 'previous': previous})
            else:
                children[previous].append(key)
                if node['resourceType'] != nodes[previous]['resourceType']:
                    findings.append({'id': key, 'issue': 'mixed-artifact-types'})
        if links[key] != ([previous] if previous else []):
            findings.append({'id': key, 'issue': 'property-relationship-disagreement'})
    for key, node in nodes.items():
        previous = node.get('pav:previousVersion')
        if identifier(previous) and previous in versions and key in versions and versions[key] <= versions[previous]:
            findings.append({'id': key, 'issue': 'non-increasing-version'})
        if len(children[key]) > 1:
            findings.append({'id': key, 'issue': 'branched-history'})
        if children[key] and node.get('bibo:status') == 'bibo:draft':
            findings.append({'id': key, 'issue': 'draft-has-successor'})
    ambiguous = {finding['id'] for finding in findings}
    seen = set()
    for key in nodes:
        if key in seen:
            continue
        group, todo = set(), [key]
        while todo:
            current = todo.pop()
            if current in group:
                continue
            group.add(current)
            previous = nodes[current].get('pav:previousVersion')
            if identifier(previous) and previous in nodes:
                todo.append(previous)
            todo.extend(children[current])
        seen.update(group)
        drafts = [key for key in group if nodes[key].get('bibo:status') == 'bibo:draft']
        if len(drafts) > 1:
            findings.append({'id': key, 'issue': 'multiple-drafts'})
            continue
        if not ambiguous.isdisjoint(group):
            continue  # Ambiguous history is reported, never guessed during an apply.
        published = [key for key in group if nodes[key].get('bibo:status') == 'bibo:published']
        release = max(published, key=lambda k: versions[k]) if published else None
        draft = drafts[0] if drafts else None
        latest = draft or release
        for current in group:
            target = dict(zip(FLAGS, (current == latest, current == draft, current == release)))
            expected[current] = target
            if any(nodes[current].get(flag) is not value for flag, value in target.items()):
                findings.append({'id': current, 'issue': 'incorrect-latest-flags', 'expected': target})
    return findings, expected


# Group by node identity before projecting. Grouping by the projected map would
# merge duplicate nodes. Keep an edge to a target without an ID visible too.
GRAPH = """
MATCH (a:Artifact) WHERE a.resourceType IN $types
OPTIONAL MATCH (a)-[:PREVIOUSVERSION]->(p)
WITH a, collect(CASE WHEN p IS NULL THEN null ELSE coalesce(p._id, '') END) AS previous
RETURN a{._id, .resourceType, .pav_version, .bibo_status, .pav_previousVersion,
         .isLatestVersion, .isLatestDraftVersion, .isLatestPublishedVersion}, previous
""".strip()

QUEUES = """
OPTIONAL MATCH (p:CedarVersionProjection) WITH count(p) AS projections
OPTIONAL MATCH (d:CedarArtifactDeletionOutbox)
RETURN projections, count(CASE WHEN coalesce(d.parked,false)=false THEN d END),
       count(CASE WHEN d.parked=true THEN d END)
""".strip()

LOCK = "MATCH (n:CedarVersionLock {id:'lifecycle'}) SET n.revision=coalesce(n.revision,0)+1 RETURN n.id"

REPAIR = """
UNWIND $updates AS u MATCH (a:Artifact {_id:u.id, resourceType:u.resourceType})
SET a.isLatestVersion=u.isLatestVersion, a.isLatestDraftVersion=u.isLatestDraftVersion,
    a.isLatestPublishedVersion=u.isLatestPublishedVersion
MERGE (j:CedarVersionProjection {resourceId:u.id})
SET j.syncPrevious=coalesce(j.syncPrevious,false), j.updatedAt=timestamp(),
    j.generation=coalesce(j.generation,0)+1
RETURN count(a)
""".strip()


def graph_rows(data):
    rows = []
    for item in data:
        properties, links = item['row']
        if (not isinstance(properties, dict) or properties.get('resourceType') not in SCHEMA_TYPES
                or not isinstance(links, list)):
            raise VersioningCheckError('Invalid Neo4j inventory row. Check the graph schema.')
        node = {('@id' if k == '_id' else k.replace('_', ':')): v for k, v in properties.items()}
        rows.append({'node': node, 'previous': links})
    return rows


def request(session, url, statement=None, parameters=None):
    statements = [{'statement': statement, 'parameters': parameters or {}}] if statement else []
    response = session.post(url, json={'statements': statements}, timeout=60, allow_redirects=False)
    response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict) or not isinstance(result.get('errors'), list):
        raise VersioningCheckError('Malformed Neo4j response. Check the transaction endpoint.')
    if result['errors']:
        codes = [e.get('code') for e in result['errors'] if isinstance(e, dict)]
        safe = [code for code in codes if isinstance(code, str) and re.fullmatch(r'Neo(?:\.[A-Za-z0-9_]+){3}', code)]
        raise VersioningCheckError('Neo4j answered ' + (', '.join(safe) or 'an error without a recognized code'))
    if not isinstance(result.get('results'), list) or len(result['results']) != len(statements):
        raise VersioningCheckError('Incomplete Neo4j result. Check the transaction endpoint.')
    if statement and not isinstance(result['results'][0]['data'], list):
        raise VersioningCheckError('Missing Neo4j rows. Check the transaction endpoint.')
    return result


def check_versioning(apply=False):
    env = invocation_environment()
    scope = {'resourceTypes': list(SCHEMA_TYPES), 'auditedArtifacts': None,
             'covers': 'schema artifacts only; metadata instances are not audited',
             'fields': list(FIELDS), 'mongoDocuments': None, 'compared': 0, 'matched': 0, 'byType': {}}
    report = {'scope': scope, 'artifacts': None, 'pendingProjections': None, 'pendingDeletions': None,
              'parkedDeletions': None, 'repaired': 0, 'findings': [], 'complete': False}
    pending = []
    stage = 'profile'
    session = requests.Session()
    session.trust_env = False
    transaction = None

    def run(statement, parameters=None):
        result = request(session, transaction or base + '/commit', statement, parameters)
        return result['results'][0]['data']

    def queues():
        [item] = run(QUEUES)
        values = item['row']
        if not isinstance(values, list) or len(values) != 3 or any(type(v) is not int or v < 0 for v in values):
            raise VersioningCheckError('Invalid Neo4j queue counts. Check the projection and deletion queues.')
        report['pendingProjections'], report['pendingDeletions'], report['parkedDeletions'] = values
        return values

    try:
        missing = [name for name in ('CEDAR_NEO4J_HOST', 'CEDAR_NEO4J_USER_NAME', 'CEDAR_NEO4J_USER_PASSWORD')
                   if not env.get(name)]
        if missing:
            raise VersioningCheckError('The selected profile sets no ' + ', '.join(missing))
        base = f"http://{env['CEDAR_NEO4J_HOST']}:{env.get('CEDAR_NEO4J_REST_PORT', '7474')}/db/neo4j/tx"
        session.auth = (env['CEDAR_NEO4J_USER_NAME'], env['CEDAR_NEO4J_USER_PASSWORD'])
        if apply:
            stage = 'lifecycle-lock'
            opened = request(session, base, LOCK)
            if not re.fullmatch(re.escape(base) + r'/[0-9]+/commit', opened['commit']):
                raise VersioningCheckError('Unexpected Neo4j transaction address. Check the selected profile.')
            transaction = opened['commit'].removesuffix('/commit')
            locks = opened['results'][0]['data']
            if len(locks) != 1 or locks[0]['row'] != ['lifecycle']:
                raise VersioningCheckError('Deploy the lifecycle implementation before applying flag repairs')

        stage = 'neo4j'
        rows = graph_rows(run(GRAPH, {'types': list(SCHEMA_TYPES)}))
        scope['auditedArtifacts'] = report['artifacts'] = len(rows)
        findings, expected = analyze(rows)
        report['findings'] = findings
        stage = 'mongodb'
        documents = read_documents(env)
        broken_history = (f['id'] for f in findings if f['issue'] != 'incorrect-latest-flags')
        comparison = compare(rows, documents, broken_history)
        scope['byType'] = comparison.coverage
        scope['mongoDocuments'] = sum(map(len, documents.values()))
        for metric in ('compared', 'matched'):
            scope[metric] = sum(c[metric] for c in comparison.coverage.values())
        findings.extend(comparison.findings)

        stage = 'queues'
        pending = queues()
        repair_types = {}
        if apply and comparison.complete:
            repair_types = {row['node']['@id']: row['node']['resourceType'] for row in rows
                            if row['node']['resourceType'] in FLAG_REPAIR_TYPES}
        repair_ids = {f['id'] for f in findings if f['issue'] == 'incorrect-latest-flags'
                      and f['id'] in repair_types and f['id'] not in comparison.unsafe}
        if repair_ids:
            stage = 'repair'
            updates = [{'id': key, 'resourceType': repair_types[key], **expected[key]} for key in sorted(repair_ids)]
            [changed] = run(REPAIR, {'updates': updates})
            if changed['row'] != [len(repair_ids)]:
                raise VersioningCheckError('Unexpected flag update count. Recheck artifact identities.')
            # Observe the newly enqueued work before committing. A failed queue
            # read must still roll back the entire transaction, including the lock.
            stage = 'queues'
            pending = queues()
            stage = 'commit'
            request(session, transaction + '/commit')
            transaction = None
            report['repaired'] = len(repair_ids)
            report['findings'] = [f for f in findings if not (
                f['issue'] == 'incorrect-latest-flags' and f['id'] in repair_ids)]
        report['complete'] = comparison.complete
    except (InventoryError, VersioningCheckError, requests.RequestException, LookupError, TypeError, ValueError) as error:
        # Never include a driver exception, response body, command output or URL.
        if isinstance(error, (InventoryError, VersioningCheckError)):
            detail = str(error)
        else:
            detail = f'Artifact versioning check could not complete ({type(error).__name__}). Check the selected profile and store availability.'
        if stage == 'commit':
            detail += ' Commit outcome unconfirmed. Run the read-only check before retrying.'
        report['findings'].append({'issue': 'incomplete-audit', 'stage': stage, 'detail': detail})
    finally:
        if transaction:
            try:
                session.delete(transaction, timeout=15, allow_redirects=False)
            except requests.RequestException:
                pass  # An uncommitted Neo4j transaction expires without applying its repairs.
        session.close()
    print(json.dumps(report, indent=2))
    return 1 if not report['complete'] or report['findings'] or any(pending) else 0
