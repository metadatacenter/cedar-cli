import pytest

from org.metadatacenter.version_consistency import COLLECTIONS, FIELDS, compare


def inventory(*keys):
    rows = []
    docs = {name: [] for name in COLLECTIONS.values()}
    for key in keys:
        doc = {'@id': key, 'pav:version': '1.0.0', 'bibo:status': 'bibo:published'}
        rows.append({'node': {**doc, 'resourceType': 'template'}, 'previous': []})
        docs['templates'].append(doc)
    return rows, docs


def test_all_and_only_lifecycle_collections():
    assert COLLECTIONS == {'template': 'templates', 'field': 'template-fields', 'element': 'template-elements',
                           'value-constraint': 'value-constraints'}
    rows, docs = inventory()
    for kind, name in COLLECTIONS.items():
        [row], one = inventory(kind)
        row['node']['resourceType'] = kind
        rows.append(row)
        docs[name].extend(one['templates'])
    result = compare(rows, docs)
    assert result.complete and not result.findings and not result.unsafe
    for kind, name in COLLECTIONS.items():
        assert result.coverage[kind] == dict(collection=name, nodes=1, documents=1, compared=1, matched=1)


@pytest.mark.parametrize('version', ['1', '1.0', '001.00.0', '1.0.0'])
@pytest.mark.parametrize('previous', [None, '', '1.0.0'])
def test_verbatim_respelling_and_first_revision(version, previous):
    rows, docs = inventory('a')
    docs['templates'][0].update({'pav:version': version, 'pav:previousVersion': previous})
    assert not compare(rows, docs).findings


@pytest.mark.parametrize('value', [None, 1, ' 1', '1.0.0.0', '1.0.1', '1..', '１', ['1'], {}])
def test_invalid_or_different_version(value):
    rows, docs = inventory('a')
    docs['templates'][0]['pav:version'] = value
    [finding] = compare(rows, docs).findings
    assert finding['field'] == 'pav:version'


def test_every_difference_is_reported_without_dumping_documents():
    rows, docs = inventory('a')
    docs['templates'][0] = {'@id': 'a', 'bibo:status': 'published', 'pav:previousVersion': 'urn:old',
                            'private': 'secret'}
    result = compare(rows, docs)
    assert [f['field'] for f in result.findings] == list(FIELDS)
    assert all(f['issue'] == 'lifecycle-mismatch' and f['id'] == 'a' for f in result.findings)
    assert result.coverage['template']['compared'] == 1
    assert result.coverage['template']['matched'] == 0
    assert result.findings[0]['mongodb'] == 'absent'
    assert result.findings[0]['neo4j'] == '1.0.0'
    assert result.findings[1]['mongodb'] == 'invalid'
    assert result.findings[2]['mongodb'] == 'unknown-target'
    assert 'secret' not in str(result)


@pytest.mark.parametrize('previous', [None, 'urn:other', 'URN:old', [], {'@id': 'urn:old'}])
def test_predecessors_are_exact(previous):
    rows, docs = inventory('a')
    rows[0]['node']['pav:previousVersion'] = 'urn:old'
    docs['templates'][0]['pav:previousVersion'] = previous
    [finding] = compare(rows, docs).findings
    assert finding['field'] == 'pav:previousVersion'


def test_missing_duplicate_and_misfiled_records_never_match():
    rows, docs = inventory('a', 'b', 'c', 'd', 'e')
    rows.pop()
    rows.append(rows[1])
    a, b, c, d, e = docs['templates']
    docs['templates'] = [b, c, e]
    docs['template-fields'] = [c, d]
    result = compare(rows, docs)
    assert [(f['id'], f['issue']) for f in result.findings] == [
        ('a', 'missing-document'), ('b', 'duplicate-node'), ('c', 'duplicate-document'),
        ('d', 'wrong-collection'), ('e', 'missing-node')]
    assert result.findings[2]['collections'] == {'templates': 1, 'template-fields': 1}
    assert result.coverage['template']['compared'] == 0
    assert result.unsafe == set('abcde')


def test_incomplete_inventory_does_not_claim_absent_documents():
    rows, docs = inventory('a', 'b')
    del docs['templates']
    rows[0]['node']['@id'] = []
    docs['template-fields'] = [{'@id': ' '}, {}]
    result = compare(rows, docs)
    assert not result.complete
    assert result.coverage['template']['documents'] is None
    assert sorted(f['issue'] for f in result.findings) == ['invalid-id'] * 3 + ['missing-collection']


def test_quarantine_follows_both_histories_and_relationships_in_both_directions():
    rows, docs = inventory('urn:a', 'urn:b', 'urn:c', 'urn:d', 'urn:e', 'safe')
    rows[1]['node']['pav:previousVersion'] = 'urn:a'
    rows[1]['previous'] = ['urn:c']
    docs['templates'][1]['pav:previousVersion'] = 'urn:d'
    rows[4]['node']['pav:previousVersion'] = docs['templates'][4]['pav:previousVersion'] = 'urn:d'
    assert compare(rows, docs).unsafe == {'urn:a', 'urn:b', 'urn:c', 'urn:d', 'urn:e'}
