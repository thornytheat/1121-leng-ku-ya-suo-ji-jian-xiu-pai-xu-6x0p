from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from .algorithm import evaluate as run_handoff
from .algorithm import build_publish
from .contracts import HandoffShift, parse_shift


def _shift(value: Mapping[str, Any] | HandoffShift) -> HandoffShift:
    return value if isinstance(value, HandoffShift) else parse_shift(value)


def evaluate(issued: Iterable[Mapping[str, Any]], new_alarms: Iterable[Mapping[str, Any]],
             shift: Mapping[str, Any] | HandoffShift, *, capacity: int,
             prior_attempt: Mapping[str, Any] | None = None,
             fail_after: int | None = None) -> dict:
    """本班交接班裁决：留下 / 候补 / 撤回 / 追回，并给出可恢复的发布账本。"""
    return run_handoff(list(issued), list(new_alarms), shift=shift, capacity=capacity,
                       prior_attempt=prior_attempt, fail_after=fail_after)


def publish(records: Iterable[Mapping[str, Any]], shift: Mapping[str, Any] | HandoffShift, *,
            prior_attempt: Mapping[str, Any] | None = None,
            fail_after: int | None = None) -> dict:
    """把裁决结果发布成工单账本。传入上一份账本即为失败后从已确认位置恢复。"""
    target = _shift(shift)
    return build_publish(list(records), shift_id=target.shift_id, shift=target,
                         prior=prior_attempt, fail_after=fail_after)


def publication(issued, new_alarms, shift, *, capacity, prior_attempt=None, fail_after=None):
    """裁决后直接发布；重跑同一班次时新工单为空。"""
    result = run_handoff(list(issued), list(new_alarms), shift=shift, capacity=capacity)
    return publish(result['records'], shift, prior_attempt=prior_attempt, fail_after=fail_after)
