"""CI availability is independent of whether there are moves on the first pass."""
from dataclasses import replace
from unittest.mock import Mock

import pytest

from org.metadatacenter import component_pins as pins


PENDING = pins.ComponentPlan(
    'cee', 'cedar-embeddable-editor', 'pkg', 'dist', (), '1.0.1-dev.1', 'abc1234',
    None, (), published_by='CI', follows_head=True, blocked='not in registry yet')
READY = replace(PENDING, blocked=None, target='1.0.1-dev.20261226.abc1234', consumers=(
    pins.ConsumerPlan('host', 'pkg', 'package.json', 'package-lock.json', '1.0.0',
                      '1.0.1-dev.20261226.abc1234', ()),))


@pytest.fixture
def settle(monkeypatch):
    for name in ('_commit_moves', '_push', '_apply'):
        monkeypatch.setattr(pins, name, Mock(side_effect=AssertionError))
    monkeypatch.setattr(pins, '_report', Mock())
    waits = []

    def run(**kwargs):
        return pins.advance_component_pins(
            apply=True, push=True, settle=True, wait_minutes=1, clock=lambda: sum(waits),
            sleep=waits.append, **kwargs)

    return run, waits


@pytest.mark.parametrize('other', [[], [replace(READY, repository='another')]])
def test_pending_ci_times_out_even_with_other_moves(monkeypatch, settle, other, capsys):
    run, waits = settle
    monkeypatch.setattr(pins, 'plan', Mock(return_value=[PENDING, *other]))
    assert run() == 1
    assert waits == [60]
    assert pins.plan.call_count == 2
    assert PENDING.blocked in capsys.readouterr().out


def test_initial_wait_uses_newly_published_plan(monkeypatch, settle):
    run, waits = settle
    monkeypatch.setattr(pins, 'plan', Mock(side_effect=[[PENDING], [READY]]))
    monkeypatch.setattr(pins, '_apply', Mock(return_value=({'host': {}}, [])))
    monkeypatch.setattr(pins, '_commit_moves', Mock(return_value={'host'}))
    monkeypatch.setattr(pins, '_push', Mock(return_value={'host'}))
    assert run(only='cee') == 0
    assert waits == [60]
    assert all(call.kwargs['only'] == 'cee' for call in pins.plan.call_args_list)
    pins._apply.assert_called_once_with(pins.Util.cedar_home, [READY])
    pins._push.assert_called_once_with(pins.Util.cedar_home, ['host'])


@pytest.mark.parametrize('version,expected', [('1.0.0', 0), ('1.0.1-dev.1', 1)])
def test_only_development_heads_expect_ci(monkeypatch, settle, tmp_path, version, expected):
    run, waits = settle
    monkeypatch.setattr(pins.Util, 'cedar_home', str(tmp_path))
    monkeypatch.setattr(pins, 'declared', lambda *a, **k: [dict(
        id='cee', repository='cee', publishedName='pkg', followsHead=True,
        publishedBy='CI', registry='registry')])
    monkeypatch.setattr(pins, '_manifest_version', lambda path: '1.0.2-dev.1')
    monkeypatch.setattr(pins, '_head', lambda directory: 'abc1234')
    monkeypatch.setattr(pins, '_git', Mock(side_effect=lambda directory, args:
                        {'remote': None, 'rev-parse': 'abc1234',
                         'show': '{"version":"' + version + '"}'}[args[0]]))
    monkeypatch.setattr(pins, '_commit_date', lambda *args: '20261226')
    monkeypatch.setattr(pins, '_git_checked', lambda *args: 'abc1234')
    monkeypatch.setattr(pins, '_registry_holds', Mock(return_value=False))
    assert run() == expected
    assert waits == ([60] if expected else [])
    assert pins._registry_holds.called == bool(expected)


def test_deliberately_held_pins_do_not_wait(monkeypatch, settle):
    run, waits = settle
    held = replace(PENDING, follows_head=False, published_by=None, blocked='unpushed head')
    current = replace(held, blocked=None, held=True)
    monkeypatch.setattr(pins, 'plan', Mock(return_value=[held, current]))
    assert run() == 0
    assert waits == []
    pins.plan.assert_called_once()


def test_one_pass_does_not_wait_for_ci(monkeypatch, settle):
    monkeypatch.setattr(pins, 'plan', Mock(return_value=[PENDING]))
    assert pins.advance_component_pins(apply=True, sleep=Mock(side_effect=AssertionError)) == 0
    pins.plan.assert_called_once()
