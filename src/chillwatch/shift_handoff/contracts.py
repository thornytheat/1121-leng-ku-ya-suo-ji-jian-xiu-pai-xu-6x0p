from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
from typing import Any


class InvalidHandoffRow(ValueError):
    def __init__(self, field: str, code: str):
        super().__init__(f'{field}: {code}')
        self.field = field
        self.code = code


def number(row: Mapping, key: str, low: float, high: float, field: str) -> float:
    value = row.get(key)
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise InvalidHandoffRow(field, 'EXPECTED_NUMBER')
    if not low <= value <= high or not math.isfinite(value):
        raise InvalidHandoffRow(field, 'OUT_OF_RANGE')
    return float(value)


def integer(row: Mapping, key: str, low: int, high: int, field: str) -> int:
    value = row.get(key)
    if type(value) is not int:
        raise InvalidHandoffRow(field, 'EXPECTED_INTEGER')
    if not low <= value <= high:
        raise InvalidHandoffRow(field, 'OUT_OF_RANGE')
    return value


def text(row: Mapping, key: str, field: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise InvalidHandoffRow(field, 'EXPECTED_NONEMPTY_TEXT')
    if len(value.strip()) > 80:
        raise InvalidHandoffRow(field, 'TEXT_TOO_LONG')
    return value.strip()


def flag(row: Mapping, key: str, field: str) -> bool:
    value = row.get(key)
    if type(value) is not bool:
        raise InvalidHandoffRow(field, 'EXPECTED_FLAG')
    return value


def optional_integer(row: Mapping, key: str, low: int, high: int, field: str) -> int | None:
    value = row.get(key)
    if value is None:
        return None
    return integer(row, key, low, high, field)


ISSUED = 'ISSUED'
NEW = 'NEW'
ORIGINS = (ISSUED, NEW)


@dataclass(frozen=True, slots=True)
class MaintenanceOrder:
    """一张检修工单。origin=ISSUED 表示上一班已下发、尚未执行；origin=NEW 表示本班新确认告警。"""

    order_id: str
    unit: str
    rack: str
    origin: str
    runtime: int
    priority: float
    has_backup: bool
    allowed_start: int
    allowed_end: int
    evidence_points: int
    confirmed: bool
    issued_at: int | None


def parse_order(values: Mapping[str, Any], origin: str) -> MaintenanceOrder:
    if origin not in ORIGINS:
        raise InvalidHandoffRow('shift_handoff.origin', 'UNKNOWN_ORIGIN')
    if not isinstance(values, Mapping):
        raise InvalidHandoffRow('shift_handoff.order', 'EXPECTED_OBJECT')
    order = MaintenanceOrder(
        order_id=text(values, 'order_id', 'shift_handoff.order_id'),
        unit=text(values, 'unit', 'shift_handoff.unit'),
        rack=text(values, 'rack', 'shift_handoff.rack'),
        origin=origin,
        runtime=integer(values, 'runtime', 1, 180, 'shift_handoff.runtime'),
        priority=number(values, 'priority', 0, 100, 'shift_handoff.priority'),
        has_backup=flag(values, 'has_backup', 'shift_handoff.has_backup'),
        allowed_start=integer(values, 'allowed_start', 0, 10000000, 'shift_handoff.allowed_start'),
        allowed_end=integer(values, 'allowed_end', 0, 10000000, 'shift_handoff.allowed_end'),
        evidence_points=integer(values, 'evidence_points', 0, 100, 'shift_handoff.evidence_points'),
        confirmed=flag(values, 'confirmed', 'shift_handoff.confirmed'),
        issued_at=optional_integer(values, 'issued_at', 0, 10000000, 'shift_handoff.issued_at'),
    )
    if origin == ISSUED and order.issued_at is None:
        raise InvalidHandoffRow('shift_handoff.issued_at', 'ISSUED_ORDER_REQUIRES_TIME')
    if origin == NEW and order.issued_at is not None:
        raise InvalidHandoffRow('shift_handoff.issued_at', 'NEW_ALARM_CANNOT_BE_ISSUED')
    return order


@dataclass(frozen=True, slots=True)
class HandoffShift:
    shift_id: str
    start: int
    end: int
    next_start: int
    next_end: int
    crew_count: int

    def __post_init__(self):
        if not self.shift_id:
            raise ValueError('INVALID_HANDOFF_SHIFT')
        if not 0 <= self.start < self.end <= self.next_start < self.next_end:
            raise ValueError('INVALID_HANDOFF_SHIFT')
        if not 1 <= self.crew_count <= 12:
            raise ValueError('INVALID_HANDOFF_SHIFT')


def parse_shift(values: Mapping[str, Any]) -> HandoffShift:
    if not isinstance(values, Mapping):
        raise InvalidHandoffRow('shift_handoff.shift', 'EXPECTED_OBJECT')
    start = integer(values, 'start', 0, 10000000, 'shift_handoff.start')
    end = integer(values, 'end', 0, 10000000, 'shift_handoff.end')
    next_start = integer(values, 'next_start', 0, 10000000, 'shift_handoff.next_start')
    next_end = integer(values, 'next_end', 0, 10000000, 'shift_handoff.next_end')
    crew_count = integer(values, 'crew_count', 1, 12, 'shift_handoff.crew_count')
    return HandoffShift(
        shift_id=text(values, 'shift_id', 'shift_handoff.shift_id'),
        start=start,
        end=end,
        next_start=next_start,
        next_end=next_end,
        crew_count=crew_count,
    )
