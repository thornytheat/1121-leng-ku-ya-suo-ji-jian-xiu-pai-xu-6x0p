import json

import pytest

from chillwatch.pipeline import read_fixture, read_handoff_fixture
from chillwatch.shift_handoff import evaluate, publish
from chillwatch.shift_handoff.algorithm import REASON_TEXT, policy_key
from chillwatch.shift_handoff.contracts import parse_order, parse_shift

SHIFT = {'shift_id': 'north-night', 'start': 600, 'end': 735,
         'next_start': 735, 'next_end': 870, 'crew_count': 1}


def order(unit, **changes):
    base = dict(order_id=f'WO-{unit}', unit=unit, rack='R-1', runtime=30, priority=70.0,
                has_backup=True, allowed_start=600, allowed_end=860,
                evidence_points=2, confirmed=True)
    return base | changes


def issued(unit, **changes):
    return order(unit, issued_at=560, **changes)


def state_of(result, unit):
    return next(row for row in result['records'] if row['unit'] == unit)


def test_open_capacity_keeps_issued_order_without_displacing_anyone():
    result = evaluate([issued('F1')], [], shift=SHIFT, capacity=4)
    row = state_of(result, 'F1')
    assert row['state'] == '留下'
    assert row['reason'] == 'ISSUED_RETAINED'
    assert row['start'] == 600 and row['end'] == 630
    assert result['summary']['withdrawn'] == 0


def test_new_alarm_may_not_silently_evict_an_issued_order():
    # 已下发工单可以顺延到下一班；本班新告警证据更成熟，但也必须让路。
    result = evaluate([issued('F1', evidence_points=2)],
                      [order('F2', evidence_points=9, priority=99.0)],
                      shift=SHIFT, capacity=1)
    assert state_of(result, 'F1')['state'] == '留下'
    assert state_of(result, 'F2')['state'] == '候补'
    assert state_of(result, 'F2')['reason'] == 'SHIFT_CAPACITY_EXHAUSTED'
    assert result['summary']['withdrawn'] == 0


def test_window_closing_new_fault_beats_issued_order_and_leaves_recovery():
    # 同一冷区、同为窗口关闭：新告警证据更成熟，留下；已下发工单有痕撤回并追回。
    result = evaluate([issued('F1', runtime=60, allowed_end=660, evidence_points=2)],
                      [order('F2', runtime=60, allowed_end=660, evidence_points=4, priority=95.0)],
                      shift=SHIFT, capacity=2)
    new = state_of(result, 'F2')
    old = state_of(result, 'F1')
    assert new['state'] == '留下'
    assert new['reason'] == 'NEW_WINDOW_CLOSING'
    assert old['state'] == '撤回'
    assert old['reason'] == 'DISPLACED_BY_WINDOW_CLOSING_NEW'
    assert old['displaced_by'] == ['WO-F2']
    assert old['start'] is None and old['crew'] is None
    assert old['recovery']['state'] == '追回'
    assert old['recovery']['start'] == 735
    assert old['recovery']['permit_renewal_required'] is True
    assert result['summary']['withdrawn'] == 1
    assert result['summary']['recovered'] == 1


def test_every_state_carries_a_human_readable_basis():
    result = evaluate([issued('F1'), issued('F2', has_backup=False)],
                      [order('F3', confirmed=False), order('F4')],
                      shift=SHIFT, capacity=1)
    for row in result['records']:
        assert row['reason'] in REASON_TEXT
        assert row['basis'] == REASON_TEXT[row['reason']]
        assert row['basis']


def test_withdrawn_order_is_never_left_without_a_trace():
    result = evaluate([issued('F1', runtime=60, allowed_end=660)],
                      [order('F2', runtime=60, allowed_end=660, evidence_points=4)],
                      shift=SHIFT, capacity=2)
    old = state_of(result, 'F1')
    assert old['state'] == '撤回'
    assert old['displaced_by']
    assert old['recovery'] is not None
    assert old['recovery']['order_id'] == old['order_id']


def test_capacity_limited_issued_order_is_waitlisted_not_withdrawn():
    # 即使没有新告警，额度不足也只能候补；撤回必须指向具体的挤占者。
    result = evaluate([issued('F1', priority=90.0), issued('F2', priority=80.0)],
                      [], shift=SHIFT, capacity=1)
    assert state_of(result, 'F1')['state'] == '留下'
    assert state_of(result, 'F2')['state'] == '候补'
    assert state_of(result, 'F2')['displaced_by'] == []


def test_unplaceable_window_closing_new_alarm_is_escalated_not_forgotten():
    # 两条新告警争用同一冷区、都只能在本班做；一条落空也必须升级而不是无痕顺延。
    result = evaluate([], [order('F1', runtime=60, allowed_end=660, evidence_points=5),
                           order('F2', runtime=60, allowed_end=660, evidence_points=3)],
                      shift=SHIFT, capacity=4)
    row = state_of(result, 'F2')
    assert row['state'] == '候补'
    assert row['reason'] == 'WINDOW_CLOSING_UNPLACEABLE'
    assert row['confirmed'] is True


def test_capacity_exhaustion_still_escalates_a_window_closing_fault():
    # 额度被证据更成熟的窗口关闭故障占满，另一条窗口关闭的新故障必须显式升级。
    result = evaluate([], [order('F1', rack='R-1', runtime=30, allowed_end=660, evidence_points=5),
                           order('F2', rack='R-2', runtime=30, allowed_end=660, evidence_points=3)],
                      shift=SHIFT, capacity=1)
    assert state_of(result, 'F1')['state'] == '留下'
    assert state_of(result, 'F2')['state'] == '候补'
    assert state_of(result, 'F2')['reason'] == 'WINDOW_CLOSING_UNPLACEABLE'


def test_structural_rejections_are_kept_independent_of_capacity():
    result = evaluate([issued('F1', confirmed=False), issued('F2', has_backup=False)],
                      [order('F3', allowed_start=800, allowed_end=800),
                       order('F4', allowed_start=800, allowed_end=820)],
                      shift=SHIFT, capacity=1)
    reasons = {row['unit']: row['reason'] for row in result['records']}
    assert reasons == {'F1': 'EVIDENCE_NOT_CONFIRMED', 'F2': 'NO_REDUNDANT_COMPRESSOR',
                       'F3': 'INVALID_MAINTENANCE_WINDOW', 'F4': 'OUTSIDE_SHIFT_WINDOW'}
    assert all(row['state'] == '候补' for row in result['records'])


def test_same_unit_or_order_id_is_isolated_instead_of_double_booked():
    result = evaluate([issued('F1')], [order('F1', order_id='WO-OTHER')],
                      shift=SHIFT, capacity=4)
    assert result['accepted_count'] == 1
    assert result['errors'][0]['code'] == 'UNIT_ALREADY_ORDERED'
    conflicting = evaluate([issued('F1')], [order('F2', order_id='WO-F1')],
                           shift=SHIFT, capacity=4)
    assert conflicting['errors'][0]['code'] == 'HANDOFF_ORDER_CONFLICT'


def test_issued_order_must_be_time_stamped_and_new_alarm_must_not_be():
    with pytest.raises(ValueError, match='ISSUED_ORDER_REQUIRES_TIME'):
        parse_order(order('F1'), 'ISSUED')
    with pytest.raises(ValueError, match='NEW_ALARM_CANNOT_BE_ISSUED'):
        parse_order(order('F1', issued_at=10), 'NEW')


def test_policy_orders_available_time_before_evidence():
    shift = parse_shift(SHIFT)
    deferable = {'deferable': True, 'latest_start': 705}
    critical = {'deferable': False, 'latest_start': 630}
    late = parse_order(issued('F1', evidence_points=99), 'ISSUED')
    closing = parse_order(order('F2', evidence_points=1), 'NEW')
    assert policy_key(closing, critical) < policy_key(late, deferable)


def test_issued_precedes_new_alarm_in_the_same_time_band():
    shift = parse_shift(SHIFT)
    facts = {'deferable': True, 'latest_start': 705}
    old = parse_order(issued('F1', evidence_points=1), 'ISSUED')
    new = parse_order(order('F2', evidence_points=9), 'NEW')
    assert policy_key(old, facts) < policy_key(new, facts)


def test_fixture_reproduces_the_dispute_end_to_end():
    fixture = read_handoff_fixture()
    result = evaluate(fixture['issued'], fixture['new_alarms'],
                      shift=fixture['shift'], capacity=fixture['capacity'])
    assert result['summary']['kept'] == 2
    assert result['summary']['withdrawn'] == 1
    assert result['audit']['verified']
    assert result['recovery_audit']['verified']
    withdrawn = [row for row in result['records'] if row['state'] == '撤回']
    assert [row['unit'] for row in withdrawn] == ['F-06']
    assert withdrawn[0]['displaced_by'] == ['WO-2026-1126-031']


def test_every_result_is_json_safe_and_repeatable():
    fixture = read_handoff_fixture()
    first = evaluate(fixture['issued'], fixture['new_alarms'],
                     shift=fixture['shift'], capacity=fixture['capacity'])
    second = evaluate(fixture['issued'], fixture['new_alarms'],
                      shift=fixture['shift'], capacity=fixture['capacity'])
    assert first == second
    assert json.loads(json.dumps(first, allow_nan=False)) == first


def test_invalid_capacity_and_shift_are_rejected():
    with pytest.raises(ValueError, match='INVALID_HANDOFF_CAPACITY'):
        evaluate([], [], shift=SHIFT, capacity=0)
    with pytest.raises(ValueError, match='INVALID_HANDOFF_SHIFT'):
        evaluate([], [], shift=SHIFT | {'start': 800}, capacity=1)
