"""Join the two lifecycle inventories without assuming either store enforces uniqueness."""
from collections import Counter, defaultdict
from dataclasses import dataclass
import re

# CedarResourceType.Types -> artifactServer.collections, including standalone definitions.
COLLECTIONS = {'template': 'templates', 'element': 'template-elements', 'field': 'template-fields',
               'value-constraint': 'value-constraints'}
FIELDS = ('pav:version', 'bibo:status', 'pav:previousVersion')


def identifier(value):
    return isinstance(value, str) and bool(value.strip())


def full_version(value):
    """AbstractResourceServerResource.fullVersion, independent of strict graph validation."""
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+){0,2}', value):
        return None
    parts = [part.lstrip('0') or '0' for part in value.split('.')]
    return '.'.join(parts + ['0'] * (3 - len(parts)))


def equivalent(field, graph, document):
    if field == 'pav:version':
        version = full_version(graph)
        return version is not None and version == full_version(document)
    if field == 'pav:previousVersion':
        # A first revision has no predecessor. The verbatim repair may also drop a
        # legacy non-IRI such as "1.0.0". Never normalize two distinct links together.
        if graph is None or graph == '':
            return document is None or (isinstance(document, str) and not re.match(
                r'[A-Za-z][A-Za-z0-9+.-]*:', document.strip()))
    return isinstance(graph, str) and graph == document


def describe(field, value, nodes):
    """Expose valid versions and statuses, and classify links without copying their targets."""
    if value is None:
        return 'absent'
    if not isinstance(value, str):
        return 'non-string'
    if field == 'pav:previousVersion':
        if value in nodes:
            return 'known-target'
        if re.match(r'[A-Za-z][A-Za-z0-9+.-]*:', value.strip()):
            return 'unknown-target'
        return 'non-iri'
    if field == 'bibo:status' and value in ('bibo:draft', 'bibo:published'):
        return value
    if field == 'pav:version' and len(value) <= 32 and full_version(value):
        return value
    return 'invalid'


@dataclass
class Comparison:
    findings: list
    coverage: dict
    unsafe: set
    complete: bool


def compare(rows, documents, broken_history=()):
    """Documents are keyed by collection. A missing collection is never an empty one."""
    findings = []
    coverage = {kind: {'collection': name, 'nodes': 0, 'documents': 0, 'compared': 0, 'matched': 0}
                for kind, name in COLLECTIONS.items()}
    nodes, docs = defaultdict(list), defaultdict(list)
    adjacent = defaultdict(set)
    complete = True

    def index(store, inventory, kind, artifact, links=()):
        nonlocal complete
        key = artifact.get('@id')
        if not identifier(key):
            findings.append({'issue': 'invalid-id', 'store': store, 'resourceType': kind,
                             'collection': COLLECTIONS[kind]})
            complete = False
            return
        inventory[key].append((kind, artifact))
        # Both accounts of the history matter for repair safety, including an orphan
        # document pointing into an otherwise consistent series.
        for other in (*links, artifact.get('pav:previousVersion')):
            if identifier(other):
                adjacent[key].add(other)
                adjacent[other].add(key)

    for row in rows:
        node = row['node']
        kind = node['resourceType']
        coverage[kind]['nodes'] += 1
        index('neo4j', nodes, kind, node, row['previous'])
    for kind, name in COLLECTIONS.items():
        if name not in documents:
            findings.append({'issue': 'missing-collection', 'collection': name, 'resourceType': kind})
            complete = False
            coverage[kind]['documents'] = None
            continue
        for doc in documents[name]:
            coverage[kind]['documents'] += 1
            index('mongodb', docs, kind, doc)

    for key in sorted(nodes.keys() | docs.keys()):
        graph, mongo = nodes.get(key, []), docs.get(key, [])
        if len(graph) != 1 or len(mongo) != 1:
            detail = {'id': key, 'graphTypes': dict(Counter(kind for kind, _ in graph)),
                      'collections': dict(Counter(COLLECTIONS[kind] for kind, _ in mongo))}
            if not graph:
                findings.append({**detail, 'issue': 'missing-node'})
            if not mongo and all(COLLECTIONS[k] in documents for k, _ in graph):
                findings.append({**detail, 'issue': 'missing-document'})
            if len(graph) > 1:
                findings.append({**detail, 'issue': 'duplicate-node'})
            if len(mongo) > 1:
                findings.append({**detail, 'issue': 'duplicate-document'})
            continue
        (kind, node), (stored_kind, doc) = graph[0], mongo[0]
        identity = {'id': key, 'resourceType': kind, 'collection': COLLECTIONS[stored_kind]}
        if kind != stored_kind:
            findings.append({**identity, 'issue': 'wrong-collection', 'expectedCollection': COLLECTIONS[kind]})
            continue
        coverage[kind]['compared'] += 1
        differences = [field for field in FIELDS if not equivalent(field, node.get(field), doc.get(field))]
        if not differences:
            coverage[kind]['matched'] += 1
        for field in differences:
            # Do not echo arbitrary field content (including malformed objects).
            findings.append({**identity, 'issue': 'lifecycle-mismatch', 'field': field,
                             'neo4j': describe(field, node.get(field), nodes),
                             'mongodb': describe(field, doc.get(field), nodes)})

    unsafe = {finding['id'] for finding in findings if 'id' in finding}
    unsafe.update(broken_history)
    todo = list(unsafe)
    while todo:
        for neighbor in adjacent[todo.pop()] - unsafe:
            unsafe.add(neighbor)
            todo.append(neighbor)
    return Comparison(findings, coverage, unsafe, complete)
