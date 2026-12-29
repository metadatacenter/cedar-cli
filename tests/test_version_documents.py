import json
import subprocess
from unittest.mock import patch

import pytest

from org.metadatacenter.version_consistency import COLLECTIONS, FIELDS
from org.metadatacenter.version_documents import InventoryError, StoreWorker, parse_inventory, read_documents


ENVIRONMENT = {'CEDAR_MONGO_HOST': 'private-host', 'CEDAR_MONGO_PORT': '27017',
               'CEDAR_MONGO_APP_USER_NAME': 'selected/user', 'CEDAR_MONGO_APP_USER_PASSWORD': 'secret@:/',
               'CEDAR_NEO4J_USER_PASSWORD': 'private', 'PATH': '/selected'}
EMPTY = [[name, 0] for name in COLLECTIONS.values()]


def encode(records):
    return ''.join(json.dumps(record) + '\n' for record in records)


def test_one_projected_scan_uses_selected_profile_without_exposing_credentials():
    doc = {'@id': 'urn:a', 'pav:version': '1'}
    output = encode([['templates', [doc]], ['templates', [doc]], ['templates', 2], *EMPTY[1:]])
    with patch.object(StoreWorker, '_shell', return_value='mongosh'), \
            patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, output)) as run:
        inventory = read_documents(ENVIRONMENT)
    assert inventory['templates'] == [doc, doc]
    assert inventory['value-constraints'] == []
    run.assert_called_once()
    argv, kwargs = run.call_args.args[0], run.call_args.kwargs
    assert kwargs['env']['CEDAR_STORE_CHECK_URI'] == (
        'mongodb://selected%2Fuser:secret%40%3A%2F@private-host:27017/cedar?directConnection=true')
    assert kwargs['env']['PATH'] == '/selected'
    assert 'CEDAR_NEO4J_USER_PASSWORD' not in kwargs['env']
    assert kwargs['stderr'] == subprocess.DEVNULL and kwargs['timeout'] > 0
    assert argv[:5] == ['mongosh', '--nodb', '--norc', '--quiet', '--eval']
    script = argv[-1]
    for excluded in ('selected/user', 'secret', 'private-host', 'mongodb://', 'template-instances',
                     '.insert', '.update', '.delete', '.create'):
        assert excluded not in script
    assert '.find({}, projection)' in script and 'getCollectionNames()' in script
    assert json.dumps({'_id': 0, '@id': 1, **dict.fromkeys(FIELDS, 1)}) in script
    assert json.dumps(list(COLLECTIONS.values())) in script


def test_missing_collection_is_distinct_from_empty():
    inventory = parse_inventory(encode([*EMPTY[:-1], ['value-constraints', 'absent']]))
    assert 'value-constraints' not in inventory
    assert inventory['templates'] == []


@pytest.mark.parametrize('output', ['', 'secret', encode(EMPTY[:-1]), encode(EMPTY + EMPTY),
                                    encode([['templates', 1], *EMPTY[1:]]),
                                    encode([['templates', False], *EMPTY[1:]]),
                                    encode([['templates', [{}]], *EMPTY]),
                                    encode([['templates', [1]], *EMPTY]),
                                    encode([['templates', [{'other': 'secret'}]], *EMPTY]),
                                    encode([['templates', [{}]], ['templates', 'absent'], *EMPTY[1:]])])
def test_no_partial_or_malformed_answer_passes(output):
    with pytest.raises(InventoryError) as error:
        parse_inventory(output)
    assert 'secret' not in str(error.value)


@pytest.mark.parametrize('failure', [OSError('secret'), subprocess.TimeoutExpired('secret', 1),
                                     subprocess.CompletedProcess([], 1, 'secret')])
def test_failures_never_forward_shell_output(failure):
    with patch.object(StoreWorker, '_shell', return_value='mongosh'), \
            patch('subprocess.run', side_effect=[failure]), pytest.raises(InventoryError) as error:
        read_documents(ENVIRONMENT)
    assert 'secret' not in str(error.value) and 'private-host' not in str(error.value)


def test_missing_settings_and_shell_fail_before_launch():
    with patch.object(StoreWorker, '_shell', return_value=None), patch('subprocess.run') as run:
        with pytest.raises(InventoryError, match='CEDAR_MONGO_APP_USER_PASSWORD'):
            read_documents({})
        with pytest.raises(InventoryError, match='mongosh'):
            read_documents(ENVIRONMENT)
        run.assert_not_called()
