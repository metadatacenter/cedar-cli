"""Fault injection at the same-directory rename boundary."""
import os

import pytest

from org.metadatacenter import task_cache


@pytest.fixture
def swap(tmp_path, monkeypatch):
    entry = tmp_path / 'entry'
    stage = tmp_path / 'stage'
    for path, content in ((entry, 'original'), (stage, 'replacement')):
        path.mkdir()
        (path / 'valid').write_text(content)
    rename = os.rename

    def run(failure, *, after_retire=False, rollback_fails=False, concurrent=False):
        def fault(source, destination):
            if source == entry and after_retire:
                rename(source, destination)
                raise failure
            if source.name.startswith('incoming-'):
                if concurrent:
                    entry.mkdir()
                    (entry / 'valid').write_text('concurrent')
                raise failure
            if source.name.startswith('retired-') and rollback_fails:
                raise OSError('cannot restore')
            rename(source, destination)

        monkeypatch.setattr(task_cache.os, 'rename', fault)
        task_cache.promote(stage, entry)

    return run, entry


@pytest.mark.parametrize('after_retire', [True, False])
@pytest.mark.parametrize('failure', [KeyboardInterrupt, OSError])
def test_interrupted_swap_restores_original(swap, failure, after_retire):
    run, entry = swap
    with pytest.raises(failure):
        run(failure(), after_retire=after_retire)
    assert (entry / 'valid').read_text() == 'original'
    assert list(entry.parent.iterdir()) == [entry]


@pytest.mark.parametrize('failure', [KeyboardInterrupt, OSError])
def test_failed_rollback_leaves_recoverable_backup(swap, failure):
    run, entry = swap
    with pytest.raises(failure) as error:
        run(failure(), rollback_fails=True)
    assert str(error.value.__cause__) == 'cannot restore'
    retired, = entry.parent.iterdir()
    assert retired.name.startswith('retired-')
    assert (retired / 'valid').read_text() == 'original'


def test_concurrent_writer_keeps_its_entry(swap):
    run, entry = swap
    run(OSError(), concurrent=True)
    assert (entry / 'valid').read_text() == 'concurrent'
    assert list(entry.parent.iterdir()) == [entry]
