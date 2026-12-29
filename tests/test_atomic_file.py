import json
import os
import stat
from unittest.mock import patch

import pytest

from org.metadatacenter.util import atomic_file


def test_a_write_replaces_the_file_and_leaves_nothing_beside_it(tmp_path):
    target = tmp_path / 'state.json'
    target.write_text('old')
    atomic_file.write_json(target, {'b': 1, 'a': 'é'}, sort_keys=True, ensure_ascii=False)
    assert target.read_text(encoding='utf-8') == '{"a": "é", "b": 1}\n'
    assert [path.name for path in tmp_path.iterdir()] == ['state.json']


def test_a_failed_write_keeps_the_previous_content_and_no_temporary_file(tmp_path):
    target = tmp_path / 'state.json'
    target.write_text('old')
    with patch.object(atomic_file.os, 'replace', side_effect=OSError('disk')):
        with pytest.raises(OSError):
            atomic_file.write_text(target, 'new', durable=True)
    assert target.read_text() == 'old'
    assert [path.name for path in tmp_path.iterdir()] == ['state.json']


def test_a_value_that_is_not_json_never_reaches_the_file(tmp_path):
    target = tmp_path / 'state.json'
    target.write_text('{}')
    with pytest.raises(TypeError):
        atomic_file.write_json(target, {'value': object()})
    assert json.loads(target.read_text()) == {}


def test_the_mode_is_exact_whatever_the_umask_and_otherwise_follows_it(tmp_path):
    previous = os.umask(0o027)
    try:
        atomic_file.write_text(tmp_path / 'private', 'x', mode=0o600)
        atomic_file.write_text(tmp_path / 'shared', 'x', mode=0o664)
        atomic_file.write_text(tmp_path / 'default', 'x')
    finally:
        os.umask(previous)
    modes = {path.name: stat.S_IMODE(path.stat().st_mode) for path in tmp_path.iterdir()}
    assert modes == {'private': 0o600, 'shared': 0o664, 'default': 0o640}
