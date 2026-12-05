"""Domain model for the station ledger.

The station receives wastewater from several small paper workshops.  A
truck load may be staged in one of two mixing slots or fed straight into a
treatment cycle's pool.  Volume and pollution load are declared by the
workshop and then replaced by the station's confirmed measurement.

Everything below is exact rational arithmetic.  Derived totals (cycle
usage, workshop consumption, slot composition) are recomputed from the
event history rather than maintained incrementally, so a retroactive
measurement correction can be replayed safely.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from fractions import Fraction
from typing import Dict, List, Optional, Tuple

from .rational import (
    QuantityError,
    parse_nonnegative,
    parse_positive,
)

PENDING = "pending"
VERIFIED = "verified"
IN_SLOT = "in_slot"
IN_POOL = "in_pool"
CANCELLED = "cancelled"

PLANNED = "planned"
OPENED = "opened"
CLOSED = "closed"

DIRECT = "direct"
SLOT_TRANSFER = "slot_transfer"

ACTIVE = "active"
RELEASED = "released"
CONSUMED = "consumed"


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class StationError(Exception):
    """An error that the HTTP layer can render verbatim."""

    def __init__(self, code: str, message: str, status: int = 409, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}


def invalid(message: str, details=None) -> StationError:
    return StationError("invalid_request", message, 422, details)


def not_found(kind: str, ident) -> StationError:
    return StationError("not_found", f"{kind} {ident!r} does not exist", 404)


def conflict(code: str, message: str, details=None) -> StationError:
    return StationError(code, message, 409, details)


def _require_text(body: dict, key: str, *, required: bool = True) -> Optional[str]:
    value = body.get(key)
    if value is None:
        if required:
            raise invalid(f"{key} is required")
        return None
    if not isinstance(value, str) or not value.strip():
        raise invalid(f"{key} must be a non-empty string")
    return value.strip()


def _q(body: dict, key: str, *, positive: bool = False, required: bool = True) -> Optional[Fraction]:
    if key not in body or body[key] is None:
        if required:
            raise invalid(f"{key} is required")
        return None
    try:
        if positive:
            return parse_positive(body[key], key)
        return parse_nonnegative(body[key], key)
    except QuantityError as exc:
        raise invalid(str(exc)) from exc


def _month(value) -> str:
    if not isinstance(value, str):
        raise invalid("month must be a string like 2026-12")
    parts = value.split("-")
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise invalid("month must be a string like 2026-12")
    year, mon = int(parts[0]), int(parts[1])
    if year < 2000 or not 1 <= mon <= 12:
        raise invalid("month must be a valid YYYY-MM")
    return f"{year:04d}-{mon:02d}"


def _alloc_add(target: Dict[str, List[Fraction]], workshop: str, volume: Fraction, load: Fraction) -> None:
    slot = target.setdefault(workshop, [Fraction(0), Fraction(0)])
    slot[0] += volume
    slot[1] += load


def _alloc_copy(alloc: Dict[str, Tuple[Fraction, Fraction]]) -> Dict[str, Tuple[Fraction, Fraction]]:
    return {w: (v, l) for w, (v, l) in alloc.items()}


@dataclass
class Workshop:
    id: str
    name: str
    quotas: Dict[str, Fraction] = field(default_factory=dict)
    created: str = field(default_factory=utcnow)

    def quota(self, month: str) -> Optional[Fraction]:
        return self.quotas.get(month)


@dataclass
class Cycle:
    id: str
    month: str
    volume_capacity: Fraction
    load_capacity: Fraction
    status: str = PLANNED
    created: str = field(default_factory=utcnow)
    opened_at: Optional[str] = None
    closed_at: Optional[str] = None
    entry_ids: List[str] = field(default_factory=list)
    blocked: bool = False          # capacity overrun: no new material may enter

    def capacity_changed(self, volume: Fraction, load: Fraction) -> None:
        self.volume_capacity = volume
        self.load_capacity = load


@dataclass
class Intake:
    id: str
    workshop: str
    month: Optional[str]          # set when the load enters a treatment pool
    declared_volume: Fraction
    declared_load: Fraction
    actual_volume: Optional[Fraction] = None
    actual_load: Optional[Fraction] = None
    status: str = PENDING
    slot_id: Optional[str] = None
    cycle_id: Optional[str] = None
    entry_id: Optional[str] = None
    contribution_id: Optional[str] = None
    created: str = field(default_factory=utcnow)
    verified_at: Optional[str] = None
    receipt: Optional[str] = None
    blocked: bool = False

    @property
    def volume(self) -> Fraction:
        return self.actual_volume if self.actual_volume is not None else self.declared_volume

    @property
    def load(self) -> Fraction:
        return self.actual_load if self.actual_load is not None else self.declared_load

    @property
    def verified(self) -> bool:
        return self.actual_volume is not None and self.actual_load is not None


@dataclass
class SlotContribution:
    id: str
    intake_id: str
    workshop: str
    seq: int


@dataclass
class SlotWithdrawal:
    id: str
    slot_id: str
    volume: Fraction              # physically measured total, never rewritten
    cycle_id: str
    entry_id: str
    seq: int
    breakdown: Dict[str, Tuple[Fraction, Fraction]] = field(default_factory=dict)
    created: str = field(default_factory=utcnow)
    receipt: Optional[str] = None


@dataclass
class PoolEntry:
    id: str
    cycle_id: str
    kind: str
    intake_id: Optional[str] = None
    slot_id: Optional[str] = None
    withdrawal_id: Optional[str] = None
    # effective allocation, recomputed on retroactive corrections
    allocations: Dict[str, Tuple[Fraction, Fraction]] = field(default_factory=dict)
    # frozen allocation taken when the cycle is closed (settled batch)
    booked: Optional[Dict[str, Tuple[Fraction, Fraction]]] = None
    seq: int = 0
    created: str = field(default_factory=utcnow)


@dataclass
class Slot:
    id: str
    name: str
    contributions: List[str] = field(default_factory=list)
    withdrawal_ids: List[str] = field(default_factory=list)


@dataclass
class Reservation:
    id: str
    cycle_id: str
    kind: str                      # direct | slot_transfer
    allocations: Dict[str, Tuple[Fraction, Fraction]]
    volume: Fraction
    load: Fraction
    slot_id: Optional[str] = None
    intake_id: Optional[str] = None
    status: str = ACTIVE
    seq: int = 0
    created: str = field(default_factory=utcnow)
    received: Optional[str] = None
    released_at: Optional[str] = None
    release_reason: Optional[str] = None
    consumed_entry_id: Optional[str] = None


@dataclass
class Correction:
    id: str
    intake_id: str
    mode: str                      # before_intake | post_hoc
    old_volume: Fraction
    old_load: Fraction
    new_volume: Fraction
    new_load: Fraction
    reason: str
    created: str = field(default_factory=utcnow)
    replayed_withdrawals: List[str] = field(default_factory=list)
    differences: List[dict] = field(default_factory=list)
    anomalies: List[dict] = field(default_factory=list)
    review_id: Optional[str] = None
    adjustment_ids: List[str] = field(default_factory=list)
    receipt: Optional[str] = None


@dataclass
class ReviewItem:
    id: str
    kind: str
    status: str = PENDING
    created: str = field(default_factory=utcnow)
    details: dict = field(default_factory=dict)
    resolution: Optional[str] = None
    resolved_at: Optional[str] = None


@dataclass
class OverLimitOrder:
    id: str
    cycle_id: str
    kind: str                      # resize | correction
    reason: str
    created: str = field(default_factory=utcnow)
    details: dict = field(default_factory=dict)
    resolved: bool = False
    resolved_at: Optional[str] = None


@dataclass
class Receipt:
    receipt: str
    scope: str
    fingerprint: str
    response: dict
    created: str = field(default_factory=utcnow)
