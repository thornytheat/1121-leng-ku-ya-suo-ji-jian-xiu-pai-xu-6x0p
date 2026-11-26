from __future__ import annotations

from collections import defaultdict
from dataclasses import replace

from chillwatch.maintenance_slots.algorithm import block_position

from .contracts import ISSUED, NEW, HandoffShift, MaintenanceOrder, parse_order, parse_shift

KEPT = '留下'
WAITLISTED = '候补'
WITHDRAWN = '撤回'
RECOVERED = '追回'

# 状态依据。页面、导出和样例直接展示这些编码对应的中文解释。
REASON_TEXT = {
    'ISSUED_RETAINED': '上一班已下发、未执行；本班新告警可延后，保留原工位',
    'ISSUED_WINDOW_CRITICAL': '上一班已下发；现场许可窗口在本班关闭、不能顺延下一班，按可用时间优先排入',
    'NEW_WINDOW_CLOSING': '本班新确认故障；现场许可窗口在本班关闭，不能一直等下一班，优先占用工位',
    'NEW_CAPACITY_AVAILABLE': '本班新确认故障；工位与额度尚有余量，未挤占任何已下发工单',
    'SHIFT_CAPACITY_EXHAUSTED': '本班检修工位额度已用尽，转入下一班候选',
    'NO_NONOVERLAP_WINDOW': '本班没有同时满足冷区冗余与班组空档的时段',
    'OUTSIDE_SHIFT_WINDOW': '现场可用时间与本班窗口不重叠，转入下一班候选',
    'EVIDENCE_NOT_CONFIRMED': '告警证据未成熟或未确认，不占用本班工位',
    'NO_REDUNDANT_COMPRESSOR': '没有独立备用压缩机，不得自动排入',
    'INVALID_MAINTENANCE_WINDOW': '现场可用时间区间无效，转人工复核',
    'WINDOW_CLOSING_UNPLACEABLE': '窗口即将关闭却落空（额度或时段冲突）；不能无痕顺延，下一班优先并保留告警证据',
    'DISPLACED_BY_WINDOW_CLOSING_NEW': '同一冷区工位争用；窗口即将关闭的新故障现场可用时间更紧，本班撤回，下一班追回',
    'DISPLACED_BY_CONFIRMED_NEW_CAPACITY': '本班新确认故障占满检修额度；已下发工单本班撤回，下一班追回',
    'RECOVERED_NEXT_SHIFT': '上一班被挤占的已下发工单，已在下一班预留追回工位',
    'RECOVERY_WAITLIST': '上一班被挤占；下一班暂无可核验工位，继续候补追回',
}


def windows_overlap(left, right) -> bool:
    return max(left[0], right[0]) < min(left[1], right[1])


def policy_key(order: MaintenanceOrder, facts: dict) -> tuple:
    """裁决顺序：先现场可用时间，再证据成熟度。

    只能在本班做（许可窗口关闭、无法顺延）的工单先排，按最晚开工时刻、连续确认
    读数、排序分数依次比较。可以顺延到下一班的工单里，已下发工单优先于本班新告警，
    再比较证据成熟度——新告警只有在“本班窗口即将关闭”这一现场约束下才能挤占
    已下发工单，且落败方一定留下撤回与追回记录。
    """
    origin_rank = 0 if order.origin == ISSUED else 1
    if not facts['deferable']:
        return (0, facts['latest_start'], -order.evidence_points, -order.priority,
                origin_rank, order.order_id)
    return (1, origin_rank, -order.evidence_points, -order.priority,
            facts['latest_start'], order.order_id)


def order_facts(order: MaintenanceOrder, shift: HandoffShift) -> dict:
    begin = max(order.allowed_start, shift.start)
    finish = min(order.allowed_end, shift.end)
    fits_shift = begin + order.runtime <= finish
    next_begin = max(order.allowed_start, shift.next_start)
    next_finish = min(order.allowed_end, shift.next_end)
    deferable = next_begin + order.runtime <= next_finish
    return {
        'fits_shift': fits_shift,
        'deferable': deferable,
        'window_critical': fits_shift and not deferable,
        'latest_start': finish - order.runtime,
        'window': [begin, finish],
        'next_window': [next_begin, next_finish],
    }


def structural_reason(order: MaintenanceOrder, facts: dict) -> str | None:
    if not order.confirmed:
        return 'EVIDENCE_NOT_CONFIRMED'
    if not order.has_backup:
        return 'NO_REDUNDANT_COMPRESSOR'
    if order.allowed_start >= order.allowed_end:
        return 'INVALID_MAINTENANCE_WINDOW'
    if not facts['fits_shift']:
        return 'OUTSIDE_SHIFT_WINDOW'
    return None


def merge_orders(issued, new_alarms):
    """逐条校验；同编号或同机组的歧义输入显式隔离，不参与裁决。"""
    accepted = []
    errors = []
    seen_ids = {}
    seen_units = {}
    for side, rows in (('issued', issued), ('new_alarms', new_alarms)):
        for line, raw in enumerate(rows, 1):
            origin = ISSUED if side == 'issued' else NEW
            try:
                order = parse_order(raw, origin)
            except ValueError as issue:
                errors.append({'side': side, 'line': line,
                               'field': getattr(issue, 'field', side),
                               'code': getattr(issue, 'code', str(issue))})
                continue
            if order.order_id in seen_ids:
                errors.append({'side': side, 'line': line, 'field': 'shift_handoff.order_id',
                               'code': 'HANDOFF_ORDER_CONFLICT', 'order_id': order.order_id})
                continue
            if order.unit in seen_units:
                errors.append({'side': side, 'line': line, 'field': 'shift_handoff.unit',
                               'code': 'UNIT_ALREADY_ORDERED', 'unit': order.unit,
                               'order_id': order.order_id})
                continue
            seen_ids[order.order_id] = order
            seen_units[order.unit] = order
            accepted.append(order)
    return accepted, errors


def spend(order, racks, crews, begin, end):
    span = block_position(order, racks, crews, begin, end)
    if span is None:
        return None
    crew, starts, finishes = span
    racks[order.rack].append((starts, finishes))
    crews[crew - 1].append((starts, finishes))
    return crew, starts, finishes


def record(order, facts, state, reason, span=None, displaced_by=(), **extra):
    crew, begin, finish = span if span else (None, None, None)
    return {
        'order_id': order.order_id,
        'unit': order.unit,
        'rack': order.rack,
        'origin': order.origin,
        'issued_at': order.issued_at,
        'state': state,
        'reason': reason,
        'basis': REASON_TEXT[reason],
        'crew': crew,
        'start': begin,
        'end': finish,
        'runtime': order.runtime,
        'priority': order.priority,
        'evidence_points': order.evidence_points,
        'confirmed': order.confirmed,
        'has_backup': order.has_backup,
        'allowed_start': order.allowed_start,
        'allowed_end': order.allowed_end,
        'window': facts['window'],
        'deferable': facts['deferable'],
        'window_critical': facts['window_critical'],
        'latest_start': facts['latest_start'],
        'displaced_by': sorted(displaced_by),
    } | extra


def replay(orders, facts, shift, capacity):
    """按统一判据重放；返回已放置工位与未放置原因。"""
    crews = [[] for _ in range(shift.crew_count)]
    racks = defaultdict(list)
    placed = {}
    unplaced = {}
    for order in sorted(orders, key=lambda item: policy_key(item, facts[item.order_id])):
        if len(placed) >= capacity:
            unplaced[order.order_id] = 'SHIFT_CAPACITY_EXHAUSTED'
            continue
        span = spend(order, racks, crews, shift.start, shift.end)
        if span is None:
            unplaced[order.order_id] = 'NO_NONOVERLAP_WINDOW'
            continue
        placed[order.order_id] = span
    return placed, unplaced


def recovery_window(order, shift):
    """下一班追回时的现场可用窗口；许可在本班后过期时需要续签。"""
    permit_expires = order.allowed_end < shift.next_start + order.runtime
    if permit_expires:
        return [shift.next_start, shift.next_end], True
    return [max(order.allowed_start, shift.next_start),
            min(order.allowed_end, shift.next_end)], False


def recovery_plan(withdrawn, shift, capacity):
    """为撤回的已下发工单在下一班预留工位；许可过期时显式要求续签。"""
    crews = [[] for _ in range(shift.crew_count)]
    racks = defaultdict(list)
    planned = []
    recovered = 0
    for order in sorted(withdrawn, key=lambda item: (item.allowed_end, -item.priority, item.order_id)):
        window, permit_expires = recovery_window(order, shift)
        span = None
        if recovered < capacity:
            span = spend(replace(order, allowed_start=window[0], allowed_end=window[1]),
                         racks, crews, window[0], window[1])
            recovered += span is not None
        if span is None:
            entry = recovery_entry(order, window, permit_expires,
                                   None, None, None, 'RECOVERY_WAITLIST')
        else:
            crew, begin, finish = span
            entry = recovery_entry(order, window, permit_expires,
                                   crew, begin, finish, 'RECOVERED_NEXT_SHIFT')
        planned.append(entry)
    for item in planned:
        item['state'] = RECOVERED if item['start'] is not None else WAITLISTED
        item['basis'] = REASON_TEXT[item['reason']]
    return planned


def recovery_entry(order, window, permit_expires, crew, begin, finish, reason):
    return {
        'order_id': order.order_id,
        'unit': order.unit,
        'rack': order.rack,
        'origin': order.origin,
        'state': None,
        'reason': reason,
        'basis': None,
        'crew': crew,
        'start': begin,
        'end': finish,
        'runtime': order.runtime,
        'priority': order.priority,
        'evidence_points': order.evidence_points,
        'confirmed': order.confirmed,
        'has_backup': order.has_backup,
        'allowed_start': order.allowed_start,
        'allowed_end': order.allowed_end,
        'schedule_window': window,
        'permit_renewal_required': permit_expires,
        'original_window': [order.allowed_start, order.allowed_end],
    }


def conflict_defects(rows, start, end):
    """窗口、时长、备用机与班组/冷区互斥的独立验算。"""
    defects = []
    crews = defaultdict(list)
    racks = defaultdict(list)
    seen = set()
    for row in rows:
        if row['order_id'] in seen:
            defects.append({'unit': row['unit'], 'reason': 'DUPLICATE_ORDER'})
        seen.add(row['order_id'])
        begin, finish = row['start'], row['end']
        if not (max(start, row['allowed_start']) <= begin < finish <= min(end, row['allowed_end'])):
            defects.append({'unit': row['unit'], 'reason': 'OUTSIDE_APPROVED_WINDOW'})
        if finish - begin != row['runtime']:
            defects.append({'unit': row['unit'], 'reason': 'WRONG_DURATION'})
        if not row['has_backup']:
            defects.append({'unit': row['unit'], 'reason': 'MISSING_STANDBY_MACHINE'})
        crews[row['crew']].append((begin, finish, row['order_id']))
        racks[row['rack']].append((begin, finish, row['order_id']))
    for label, groups in (('CREW_DOUBLE_BOOKED', crews), ('RACK_REDUNDANCY_BROKEN', racks)):
        for identity, spans in sorted(groups.items()):
            spans = sorted(spans)
            for left, right in zip(spans, spans[1:]):
                if right[0] < left[1]:
                    defects.append({'reason': label, 'identity': identity,
                                    'units': [left[2], right[2]],
                                    'overlap': [right[0], min(left[1], right[1])]})
    return defects, len(seen)


def audit(records, shift):
    """对留下工单独立验算；未排入工单不得占用班组。"""
    defects = []
    kept = []
    for row in records:
        if row['state'] != KEPT:
            if any(row[name] is not None for name in ('crew', 'start', 'end')):
                defects.append({'unit': row['unit'], 'reason': 'UNPAID_SLOT_PRESENT'})
            continue
        kept.append(row)
    found, count = conflict_defects(kept, shift.start, shift.end)
    defects.extend(found)
    return {'kept': count, 'defects': defects, 'verified': not defects}


def audit_recovery(plan, shift):
    """追回计划独立验算：下一班窗口、班组、冷区、许可续签标记。"""
    scheduled = [row for row in plan if row['start'] is not None]
    renewed = [dict(row, allowed_start=row['schedule_window'][0],
                    allowed_end=row['schedule_window'][1])
               for row in scheduled if row['permit_renewal_required']]
    as_is = [row for row in scheduled if not row['permit_renewal_required']]
    defects, count = conflict_defects(renewed + as_is, shift.next_start, shift.next_end)
    for row in plan:
        if row['start'] is None:
            expected = 'RECOVERY_WAITLIST'
        else:
            expected = 'RECOVERED_NEXT_SHIFT'
            if not (row['schedule_window'][0] <= row['start']
                    and row['end'] <= row['schedule_window'][1]):
                defects.append({'unit': row['unit'], 'reason': 'OUTSIDE_RECOVERY_WINDOW'})
        if row['reason'] != expected:
            defects.append({'unit': row['unit'], 'reason': 'RECOVERY_STATE_MISMATCH'})
    return {'recovered': count, 'defects': defects, 'verified': not defects}


def build_publish(records, *, shift_id, shift, prior=None, fail_after=None):
    """把本班留下工单整理成可恢复的发布账本；已确认位置不重复下发。"""
    planned = sorted((row for row in records if row['state'] == KEPT),
                     key=lambda row: (row['start'], row['order_id']))
    planned_ids = [row['order_id'] for row in planned]
    prior = dict(prior or {})
    prior_shift = prior.get('shift_id')
    if prior_shift is not None and prior_shift != shift_id:
        raise ValueError('PRIOR_ATTEMPT_SHIFT_MISMATCH')
    previous = list(prior.get('confirmed') or [])
    if len(set(previous)) != len(previous):
        raise ValueError('CONFIRMED_LEDGER_DUPLICATED')
    known = {row['order_id'] for row in records}
    # 已确认但本轮输入里消失：保留确认记录，单独报错交人工核对。
    errors = [{'order_id': order_id, 'code': 'UNKNOWN_CONFIRMED_ORDER'}
              for order_id in previous if order_id not in known]
    resumable = [order_id for order_id in previous if order_id in planned_ids]
    # 仍在本轮输入、但本班不再留下：不静默撤销，标成待人工收尾。
    orphaned = [order_id for order_id in previous if order_id in known and order_id not in planned_ids]
    fresh = [order_id for order_id in planned_ids if order_id not in previous]
    if fail_after is None:
        fail_after = len(fresh)
    if type(fail_after) is not int or not 0 <= fail_after <= len(fresh):
        raise ValueError('INVALID_PUBLISH_FAILURE_POINT')
    new_orders = fresh[:fail_after]
    remaining = fresh[fail_after:]
    confirmed = previous + new_orders
    return {
        'shift_id': shift_id,
        'attempt': int(prior.get('attempt') or 0) + 1,
        'prior_status': prior.get('status'),
        'resumed_from': len(resumable),
        'previous_confirmed': previous,
        'confirmed': confirmed,
        'resumed': resumable,
        'orphaned_confirmed': orphaned,
        'planned': planned_ids,
        'new_orders': new_orders,
        'remaining': remaining,
        'failed_at': remaining[0] if remaining else None,
        'status': 'FAILED' if remaining else 'PUBLISHED',
        'duplicate_guard': len(set(new_orders) & set(previous)) == 0,
        'window': [shift.start, shift.end],
        'errors': errors,
    }


def resume_publish(records, shift, prior, fail_after=None):
    """发布失败后从已确认位置恢复；同班次重跑不新增工单。"""
    if not prior:
        raise ValueError('MISSING_PRIOR_ATTEMPT')
    return build_publish(records, shift_id=shift.shift_id, shift=shift,
                         prior=prior, fail_after=fail_after)


def publish_journal(records, shift, fail_after):
    """演示发布失败、从已确认位置恢复，以及同班次重跑不新增工单。"""
    kept = sum(row['state'] == KEPT for row in records)
    if kept == 0:
        empty = build_publish(records, shift_id=shift.shift_id, shift=shift, fail_after=0)
        return {'attempts': [empty], 'idempotent_rerun': empty,
                'recovered_from_confirmed': 0, 'no_new_on_rerun': True}
    if not 0 < fail_after < kept:
        fail_after = (kept + 1) // 2
    attempts = [build_publish(records, shift_id=shift.shift_id, shift=shift, fail_after=fail_after)]
    prior = attempts[0]
    while prior['status'] == 'FAILED' and len(attempts) < 4:
        prior = resume_publish(records, shift, prior)
        attempts.append(prior)
    rerun = resume_publish(records, shift, attempts[-1], fail_after=0)
    return {
        'attempts': attempts,
        'idempotent_rerun': rerun,
        'recovered_from_confirmed': attempts[1]['resumed_from'] if len(attempts) > 1 else 0,
        'no_new_on_rerun': rerun['new_orders'] == [] and rerun['confirmed'] == attempts[-1]['confirmed'],
    }


def evaluate(issued, new_alarms, *, shift, capacity, prior_attempt=None, fail_after=None):
    if not isinstance(shift, HandoffShift):
        shift = parse_shift(shift)
    if type(capacity) is not int or not 1 <= capacity <= 100:
        raise ValueError('INVALID_HANDOFF_CAPACITY')
    orders, errors = merge_orders(issued, new_alarms)
    facts = {order.order_id: order_facts(order, shift) for order in orders}
    index = {order.order_id: order for order in orders}

    blocked = []
    eligible = []
    for order in orders:
        reason = structural_reason(order, facts[order.order_id])
        if reason:
            blocked.append((order, reason))
        else:
            eligible.append(order)

    placed, unplaced = replay(eligible, facts, shift, capacity)
    issued_only_placed, _ = replay([order for order in eligible if order.origin == ISSUED],
                                   facts, shift, capacity)
    kept = [index[order_id] for order_id in placed]

    records = []
    for order, reason in blocked:
        records.append(record(order, facts[order.order_id], WAITLISTED, reason))
    for order in eligible:
        item = facts[order.order_id]
        if order.order_id in placed:
            if order.origin == NEW:
                reason = 'NEW_WINDOW_CLOSING' if item['window_critical'] else 'NEW_CAPACITY_AVAILABLE'
            else:
                reason = 'ISSUED_WINDOW_CRITICAL' if item['window_critical'] else 'ISSUED_RETAINED'
            records.append(record(order, item, KEPT, reason, placed[order.order_id]))
            continue
        reason = unplaced[order.order_id]
        state = WAITLISTED
        displaced_by = []
        if order.origin == ISSUED and order.order_id in issued_only_placed:
            # 只排已下发工单时本可落位，加入本班新告警后落空：有痕撤回，下一班追回。
            state = WITHDRAWN
            reason = ('DISPLACED_BY_WINDOW_CLOSING_NEW'
                      if reason == 'NO_NONOVERLAP_WINDOW'
                      else 'DISPLACED_BY_CONFIRMED_NEW_CAPACITY')
            lost = issued_only_placed[order.order_id]
            displaced_by = [
                other.order_id for other in kept if other.origin == NEW
                and windows_overlap((lost[1], lost[2]), placed[other.order_id][1:])
            ]
            if not displaced_by:
                displaced_by = [other.order_id for other in kept if other.origin == NEW]
        elif order.origin == NEW and item['window_critical']:
            # 本班窗口即将关闭却落空：不能无痕顺延，升级下一班并保留告警证据。
            reason = 'WINDOW_CLOSING_UNPLACEABLE'
        records.append(record(order, item, state, reason, displaced_by=displaced_by))

    withdrawn = [index[row['order_id']] for row in records if row['state'] == WITHDRAWN]
    recovery = recovery_plan(withdrawn, shift, capacity)
    recovery_by_id = {row['order_id']: row for row in recovery}
    for row in records:
        if row['order_id'] in recovery_by_id:
            row['recovery'] = recovery_by_id[row['order_id']]

    records.sort(key=lambda row: (row['start'] if row['start'] is not None else 10**9,
                                  row['order_id']))
    summary = {
        'orders': len(records),
        'kept': sum(row['state'] == KEPT for row in records),
        'waitlisted': sum(row['state'] == WAITLISTED for row in records),
        'withdrawn': sum(row['state'] == WITHDRAWN for row in records),
        'recovered': sum(row['state'] == RECOVERED for row in recovery),
        'recovery_pending': sum(row['state'] == WAITLISTED for row in recovery),
        'issued_kept': sum(row['state'] == KEPT and row['origin'] == ISSUED for row in records),
        'new_kept': sum(row['state'] == KEPT and row['origin'] == NEW for row in records),
        'window_closing_new': sum(row['origin'] == NEW and row['window_critical'] for row in records),
        'capacity': capacity,
        'crews': shift.crew_count,
        'window': [shift.start, shift.end],
        'next_window': [shift.next_start, shift.next_end],
    }
    journal = publish_journal(records, shift, max(0, summary['kept'] - 1))
    publish = build_publish(records, shift_id=shift.shift_id, shift=shift,
                            prior=prior_attempt, fail_after=fail_after)
    return {
        'shift_id': shift.shift_id,
        'records': records,
        'recovery_plan': recovery,
        'summary': summary,
        'publish': publish,
        'publish_journal': journal,
        'audit': audit(records, shift),
        'recovery_audit': audit_recovery(recovery, shift),
        'accepted_count': len(records),
        'rejected_count': len(errors),
        'errors': errors,
    }
