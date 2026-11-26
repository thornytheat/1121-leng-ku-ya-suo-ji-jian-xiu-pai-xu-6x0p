import json

import pytest

from chillwatch.pipeline import read_handoff_fixture, run
from chillwatch.shift_handoff.algorithm import REASON_TEXT


@pytest.fixture(scope='module')
def snapshot():
    return run()


@pytest.mark.parametrize('capacity', [1, 2, 3, 4, 5, 100])
def test_handoff_block_is_present_and_independently_audited(capacity):
    model = run(capacity)
    handoff = model['handoff']
    assert handoff['audit']['verified']
    assert handoff['recovery_audit']['verified']
    assert handoff['errors'] == []
    assert handoff['summary']['capacity'] == capacity


def test_handoff_keeps_issued_orders_from_being_silently_evicted(snapshot):
    handoff = snapshot['handoff']
    issued = [row for row in handoff['records'] if row['origin'] == 'ISSUED']
    assert issued
    for row in issued:
        assert row['state'] in {'留下', '撤回', '候补'}
        assert row['basis'] == REASON_TEXT[row['reason']]
        if row['state'] == '撤回':
            assert row['displaced_by']
            assert row['recovery'] is not None


def test_window_closing_fault_does_not_always_wait_for_next_shift(snapshot):
    handoff = snapshot['handoff']
    closing = [row for row in handoff['records'] if row['window_critical']]
    assert closing
    assert any(row['state'] == '留下' for row in closing)


def test_documentation_lists_every_state_that_can_appear(snapshot):
    handoff = snapshot['handoff']
    seen = {row['state'] for row in handoff['records']}
    assert seen <= {'留下', '候补', '撤回'}
    for row in handoff['recovery_plan']:
        assert row['state'] in {'追回', '候补'}
        assert row['basis']


def test_displaced_orders_are_recoverable_in_the_next_shift(snapshot):
    handoff = snapshot['handoff']
    withdrawn = [row for row in handoff['records'] if row['state'] == '撤回']
    recovery_by_id = {row['order_id']: row for row in handoff['recovery_plan']}
    for row in withdrawn:
        plan = recovery_by_id[row['order_id']]
        assert plan['state'] == '追回'
        assert handoff['shift']['next_start'] <= plan['start'] < plan['end'] <= handoff['shift']['next_end']


def test_publish_ledger_recovers_and_reproduces_without_new_orders(snapshot):
    handoff = snapshot['handoff']
    journal = handoff['publish_journal']
    assert journal['attempts']
    for attempt in journal['attempts']:
        assert attempt['duplicate_guard'] is True
        assert attempt['confirmed'] == attempt['previous_confirmed'] + attempt['new_orders']
    if len(journal['attempts']) > 1:
        first, second = journal['attempts'][:2]
        assert first['status'] == 'FAILED'
        assert second['status'] == 'PUBLISHED'
        assert second['resumed_from'] == len(first['confirmed'])
        assert second['confirmed'][:len(first['confirmed'])] == first['confirmed']
    assert journal['no_new_on_rerun'] is True
    assert journal['idempotent_rerun']['new_orders'] == []


def test_handoff_rows_show_the_reason_for_every_order(snapshot):
    handoff = snapshot['handoff']
    assert len(handoff['rows']) == len(handoff['records'])
    assert handoff['recovery_columns']['basis'] == '依据'
    for row in handoff['rows']:
        assert row['basis']
        assert row['state'] in {'留下', '候补', '撤回'}
        if row['state'] == '留下':
            assert row['crew'] is not None and row['slot'] != '—'
        else:
            assert row['crew'] is None and row['slot'] == '—'
    for row in handoff['recovery_rows']:
        assert row['basis']


def test_handoff_does_not_disturb_the_six_existing_stages(snapshot):
    assert len(snapshot['stages']) == 6
    assert len(snapshot['rows']) == len(snapshot['stages'][4]['records'])


def test_fixture_capacity_is_the_default(monkeypatch):
    fixture = read_handoff_fixture()
    model = run()
    assert model['handoff']['summary']['capacity'] == fixture['capacity']


def test_handoff_is_json_safe(snapshot):
    assert json.loads(json.dumps(snapshot['handoff'], allow_nan=False)) == snapshot['handoff']
