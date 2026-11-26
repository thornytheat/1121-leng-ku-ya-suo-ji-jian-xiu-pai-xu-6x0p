import json

import pytest

from chillwatch.shift_handoff import evaluate, publication, publish
from chillwatch.shift_handoff.algorithm import build_publish

SHIFT = {'shift_id': 'north-night', 'start': 600, 'end': 735,
         'next_start': 735, 'next_end': 870, 'crew_count': 1}


def order(unit, **changes):
    base = dict(order_id=f'WO-{unit}', unit=unit, rack='R-1', runtime=30, priority=70.0,
                has_backup=True, allowed_start=600, allowed_end=860,
                evidence_points=2, confirmed=True)
    return base | changes


def issued(unit, **changes):
    return order(unit, issued_at=560, **changes)


@pytest.fixture
def planned():
    # 两张留下工单，方便制造“发到一半失败”。
    result = evaluate([issued('F1', rack='R-1'), issued('F2', rack='R-2')],
                      [], shift=SHIFT, capacity=2)
    return result['records'], result


def test_failed_publish_keeps_only_the_confirmed_prefix(planned):
    records, _ = planned
    ledger = publish(records, SHIFT, fail_after=1)
    assert ledger['status'] == 'FAILED'
    assert ledger['confirmed'] == ['WO-F1']
    assert ledger['remaining'] == ['WO-F2']
    assert ledger['failed_at'] == 'WO-F2'


def test_resume_starts_from_confirmed_positions(planned):
    records, _ = planned
    first = publish(records, SHIFT, fail_after=1)
    second = publish(records, SHIFT, prior_attempt=first)
    assert second['status'] == 'PUBLISHED'
    assert second['resumed_from'] == 1
    assert second['new_orders'] == ['WO-F2']
    assert second['confirmed'] == ['WO-F1', 'WO-F2']
    assert second['duplicate_guard'] is True


def test_rerunning_the_same_shift_adds_no_orders(planned):
    records, _ = planned
    first = publish(records, SHIFT)
    rerun = publish(records, SHIFT, prior_attempt=first)
    assert rerun['new_orders'] == []
    assert rerun['remaining'] == []
    assert rerun['confirmed'] == first['confirmed']
    assert rerun['duplicate_guard'] is True


def test_repeated_failures_never_regress_confirmed_positions(planned):
    records, _ = planned
    first = publish(records, SHIFT, fail_after=1)
    second = publish(records, SHIFT, prior_attempt=first, fail_after=0)
    third = publish(records, SHIFT, prior_attempt=second)
    assert second['status'] == 'FAILED'
    assert second['confirmed'] == first['confirmed']
    assert third['status'] == 'PUBLISHED'
    assert third['confirmed'] == ['WO-F1', 'WO-F2']


def test_confirmed_ledger_order_is_not_reordered_or_duplicated(planned):
    records, _ = planned
    first = publish(records, SHIFT)
    again = publish(records, SHIFT, prior_attempt=first)
    assert again['attempt'] == first['attempt'] + 1
    assert again['confirmed'] == first['confirmed']
    assert len(again['confirmed']) == len(set(again['confirmed']))


def test_confirming_a_different_shift_is_rejected(planned):
    records, _ = planned
    first = publish(records, SHIFT)
    with pytest.raises(ValueError, match='PRIOR_ATTEMPT_SHIFT_MISMATCH'):
        publish(records, SHIFT | {'shift_id': 'other-night'}, prior_attempt=first)


def test_duplicated_or_unknown_confirmations_are_flagged(planned):
    records, _ = planned
    with pytest.raises(ValueError, match='CONFIRMED_LEDGER_DUPLICATED'):
        publish(records, SHIFT, prior_attempt={'shift_id': SHIFT['shift_id'],
                                               'confirmed': ['WO-F1', 'WO-F1']})
    ledger = publish(records, SHIFT, prior_attempt={'shift_id': SHIFT['shift_id'],
                                                    'confirmed': ['WO-GHOST']})
    assert ledger['errors'] == [{'order_id': 'WO-GHOST', 'code': 'UNKNOWN_CONFIRMED_ORDER'}]


def test_order_dropped_between_attempts_is_reported_as_orphaned(planned):
    records, _ = planned
    first = publish(records, SHIFT)
    # 重算后 WO-F2 仍在输入里，但已降为候补、不再留下。
    reduced = [row | {'state': '候补', 'crew': None, 'start': None, 'end': None}
               if row['order_id'] == 'WO-F2' else row for row in records]
    ledger = publish(reduced, SHIFT, prior_attempt=first)
    # 已确认的位置不因为重算结果缩水而被静默撤销，只标记为需要人工收尾。
    assert ledger['orphaned_confirmed'] == ['WO-F2']
    assert ledger['confirmed'] == ['WO-F1', 'WO-F2']
    assert ledger['resumed_from'] == 1
    assert ledger['new_orders'] == []


def test_confirmation_missing_from_input_is_an_error_not_silently_dropped(planned):
    records, _ = planned
    first = publish(records, SHIFT)
    reduced = [row for row in records if row['order_id'] != 'WO-F2']
    ledger = publish(reduced, SHIFT, prior_attempt=first)
    assert ledger['errors'] == [{'order_id': 'WO-F2', 'code': 'UNKNOWN_CONFIRMED_ORDER'}]
    assert ledger['confirmed'] == ['WO-F1', 'WO-F2']
    assert ledger['orphaned_confirmed'] == []


def test_publication_wraps_decision_and_publish_in_one_call():
    issued = [order('F1', issued_at=560), order('F2', rack='R-2', issued_at=565)]
    first = publication(issued, [], SHIFT, capacity=2, fail_after=1)
    assert first['status'] == 'FAILED'
    second = publication(issued, [], SHIFT, capacity=2, prior_attempt=first)
    assert second['status'] == 'PUBLISHED'
    assert second['resumed_from'] == 1
    assert second['confirmed'] == ['WO-F1', 'WO-F2']


def test_recovery_plan_schedules_next_shift_and_survives_audit():
    result = evaluate([issued('F1', runtime=60, allowed_end=660)],
                      [order('F2', runtime=60, allowed_end=660, evidence_points=4)],
                      shift=SHIFT, capacity=2)
    plan = result['recovery_plan']
    assert len(plan) == 1
    row = plan[0]
    assert row['state'] == '追回'
    assert row['schedule_window'] == [735, 870]
    assert row['permit_renewal_required'] is True
    assert result['recovery_audit']['verified']
    assert result['recovery_audit']['recovered'] == 1


def test_recovery_waitlists_instead_of_silently_dropping_when_next_shift_is_full():
    # 两条已下发工单都被本班新告警挤掉，但下一班窗口只有 30 分钟，装不下 60 分钟的作业。
    shift = SHIFT | {'crew_count': 2, 'next_end': 765}
    result = evaluate([issued('F1', rack='R-1', runtime=60, allowed_end=660),
                       issued('F2', rack='R-2', runtime=60, allowed_end=660)],
                      [order('F3', rack='R-1', runtime=60, allowed_end=660,
                             priority=95.0, evidence_points=4),
                       order('F4', rack='R-2', runtime=60, allowed_end=660,
                             priority=94.0, evidence_points=4)],
                      shift=shift, capacity=2)
    assert result['summary']['withdrawn'] == 2
    assert result['recovery_audit']['verified']
    assert all(row['state'] == '候补' for row in result['recovery_plan'])
    assert all(row['reason'] == 'RECOVERY_WAITLIST' for row in result['recovery_plan'])
