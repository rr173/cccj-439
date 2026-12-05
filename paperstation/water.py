"""Reclaimed effluent supply (达标出水回用) to paper workshops.

A closed treatment cycle may register measured, saleable water *batches*
with a grade (``ordinary`` 普通 or ``high`` 高等级) and a positive integer
liter stock.  Every loading point (装水口) has one designation per shift
(班次): one supply batch plus a per-shift supply cap (当班供水上限).  A
batch may be designated at several points and in several shifts; shifts are
monotonic integer numbers advanced by the station and expired shift caps
stop being usable.

Workshops file pickup commitments (承诺单) naming the required grade, a
positive integer number of liters and an inclusive ``[start_shift,
end_shift]`` window; pickup may happen in several truck loads.  High-grade
water may cover an ordinary-grade demand.  A new commitment is confirmed only
when the unified FIFO coverage engine can fully cover *it and every still
unexpired commitment* at once.

Batch loss (报损) deducts stock that is not currently occupied by open truck
loadings; commitments may then be short.  Whenever resources are scarce the
engine protects commitments in confirmation order (FIFO), preserving as many
liters of each earlier commitment as possible.  The same engine is the sole
criterion used by the two-step truck release:

1. ``open`` (开装) reserves ``max_liters`` from BOTH the batch stock and the
   current point/shift cap; the request is released only if, with the
   tentative occupancy included, every commitment's pre-open coverable
   amount (existing in-progress occupancy included) is still preserved.
2. ``complete`` (交车) records the actually lifted liters (may be zero, never
   above the open cap); only that fact consumes stock and shift cap, the
   unused reservation is released by the derived accounting.

After the last shift, liters still undelivered are frozen as overdue
undertakings (到期欠交); later batch registration never rewrites them.

All amounts in this module are positive integers (liters); every write runs
under the station's single re-entrant lock, supports the standard receipt
idempotency/conflict machinery and is journaled by the HTTP layer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .model import conflict, invalid, not_found, utcnow

# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------

GRADE_ORDINARY = "ordinary"   # 普通水
GRADE_HIGH = "high"           # 高等级水

GRADE_RANK = {GRADE_ORDINARY: 0, GRADE_HIGH: 1}
GRADE_LABEL = {GRADE_ORDINARY: "普通", GRADE_HIGH: "高等级"}

LOADING_OPEN = "open"
LOADING_COMPLETED = "completed"

COMMITMENT_ACTIVE = "active"
COMMITMENT_EXPIRED = "expired"

_GRADE_ALIASES = {
    "ordinary": GRADE_ORDINARY,
    "normal": GRADE_ORDINARY,
    "standard": GRADE_ORDINARY,
    "regular": GRADE_ORDINARY,
    "general": GRADE_ORDINARY,
    "普通": GRADE_ORDINARY,
    "普通水": GRADE_ORDINARY,
    "一般": GRADE_ORDINARY,
    "常规": GRADE_ORDINARY,
    "high": GRADE_HIGH,
    "high_grade": GRADE_HIGH,
    "high-grade": GRADE_HIGH,
    "highgrade": GRADE_HIGH,
    "premium": GRADE_HIGH,
    "advanced": GRADE_HIGH,
    "优质": GRADE_HIGH,
    "高品质": GRADE_HIGH,
    "高等级": GRADE_HIGH,
    "高级": GRADE_HIGH,
    "高": GRADE_HIGH,
}


# ---------------------------------------------------------------------------
# domain records
# ---------------------------------------------------------------------------

@dataclass
class WaterBatch:
    """A measured saleable batch registered against a closed cycle."""

    batch_no: str                 # globally unique business key (批号)
    cycle_id: str
    grade: str                   # ordinary | high
    liters: int                   # registered positive integer stock
    seq: int                      # registration order
    created: str = field(default_factory=utcnow)
    receipt: Optional[str] = None
    loss_liters: int = 0         # cumulative reported loss


@dataclass
class WaterLoss:
    """Append-only batch loss / write-off fact (报损)."""

    id: str
    batch_no: str
    liters: int                   # positive
    seq: int
    at: str = field(default_factory=utcnow)
    reason: Optional[str] = None
    receipt: Optional[str] = None


@dataclass
class LoadingSlot:
    """One loading point's designation for one shift (装水档).

    The composite key is ``(point_id, shift)``; the slot designates the batch
    dispensed through that point during that shift and the shift cap.
    """

    point_id: str
    shift: int
    batch_no: str
    cap_liters: int               # positive per-shift supply upper limit
    seq: int
    created: str = field(default_factory=utcnow)
    receipt: Optional[str] = None


@dataclass
class WaterCommitment:
    """A workshop's confirmed water-pickup commitment (承诺单)."""

    id: str
    workshop: str
    grade: str                    # required grade (high may be supplied as...)
    liters: int                   # requested positive integer liters
    start_shift: int              # inclusive earliest pick-up shift
    end_shift: int                # inclusive last pick-up shift
    seq: int                       # confirmation order -> FIFO priority
    created: str = field(default_factory=utcnow)
    receipt: Optional[str] = None


@dataclass
class TruckLoading:
    """A two-step truck release: open reservation then delivery fact."""

    id: str
    commitment_id: str
    point_id: str
    shift: int                    # current shift at open (the reserved slot)
    batch_no: str                 # batch designated by the point/shift slot
    max_liters: int               # truck upper bound; reserved at open
    seq: int
    opened_at: str = field(default_factory=utcnow)
    status: str = LOADING_OPEN   # open | completed
    completed_at: Optional[str] = None
    actual_liters: Optional[int] = None
    delivery_id: Optional[str] = None
    open_receipt: Optional[str] = None
    complete_receipt: Optional[str] = None


@dataclass
class WaterDelivery:
    """A single actual pick-up fact (单笔提水事实), append-only."""

    id: str
    loading_id: str
    commitment_id: str
    workshop: str
    batch_no: str
    point_id: str
    shift: int
    liters: int                   # actually lifted, >= 0, <= loading max
    seq: int
    at: str = field(default_factory=utcnow)
    receipt: Optional[str] = None


@dataclass
class WaterOverdue:
    """Frozen undelivered liters after the commitment's last shift."""

    id: str
    commitment_id: str
    shift: int                    # the last shift that just passed
    liters: int                   # frozen overdue amount (到期欠交)
    at: str = field(default_factory=utcnow)


@dataclass
class WaterShiftEvent:
    id: str
    from_shift: int
    to_shift: int
    seq: int
    at: str = field(default_factory=utcnow)
    overdue_ids: List[str] = field(default_factory=list)
    receipt: Optional[str] = None


# ---------------------------------------------------------------------------
# input helpers
# ---------------------------------------------------------------------------

def _text(body: dict, *keys: str, required: bool = True) -> Optional[str]:
    for key in keys:
        if key in body and body.get(key) is not None:
            value = body.get(key)
            if not isinstance(value, str) or not value.strip():
                raise invalid(f"{key} must be a non-empty string")
            return value.strip()
    if required:
        raise invalid(f"one of {', '.join(keys)} is required")
    return None


def _int_liters(value, field_name: str, *, allow_zero: bool = False) -> int:
    """Strict integer liters: JSON int or integral digit string only."""
    if isinstance(value, bool):
        raise invalid(f"{field_name} must be an integer number of liters")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        raise invalid(f"{field_name} must be an integer number of liters")
    if number < 0:
        raise invalid(f"{field_name} must not be negative")
    if number == 0 and not allow_zero:
        raise invalid(f"{field_name} must be a positive integer")
    return number


def _shift(value, field_name: str = "shift") -> int:
    number = _int_liters(value, field_name)  # shifts are positive integers
    return number


def _grade(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise invalid("grade must be 'ordinary' (普通) or 'high' (高等级)")
    raw = value.strip()
    grade = _GRADE_ALIASES.get(raw) or _GRADE_ALIASES.get(raw.lower())
    if grade is None:
        raise invalid(
            "grade must be 'ordinary'/'普通' or 'high'/'高等级'",
            {"received": value},
        )
    return grade


# ---------------------------------------------------------------------------
# ledger mixin
# ---------------------------------------------------------------------------

class WaterLedger:
    """Reclaimed-water supply operations; mixed into :class:`Station`."""

    # State containers (water_shift, water_batches, water_losses,
    # water_slots, water_commitments, water_loadings, water_deliveries,
    # water_overdues, water_overdue_by_commitment, water_shift_events)
    # are initialised by StationCore.__init__.

    # ------------------------------------------------------------------
    # sequence / lookup helpers
    # ------------------------------------------------------------------
    def _water_seq(self, name: str) -> int:
        key = f"water_{name}_seq"
        self._counters[key] = self._counters.get(key, 0) + 1
        return self._counters[key]

    def water_batch(self, batch_no: str) -> WaterBatch:
        batch = self.water_batches.get(batch_no)
        if batch is None:
            raise not_found("water batch", batch_no)
        return batch

    def water_commitment(self, commitment_id: str) -> WaterCommitment:
        commitment = self.water_commitments.get(commitment_id)
        if commitment is None:
            raise not_found("water commitment", commitment_id)
        return commitment

    def water_loading(self, loading_id: str) -> TruckLoading:
        loading = self.water_loadings.get(loading_id)
        if loading is None:
            raise not_found("water loading", loading_id)
        return loading

    def water_delivery(self, delivery_id: str) -> WaterDelivery:
        delivery = self.water_deliveries.get(delivery_id)
        if delivery is None:
            raise not_found("water delivery", delivery_id)
        return delivery

    # ------------------------------------------------------------------
    # derived fact totals
    # ------------------------------------------------------------------
    def _batch_delivered(self, batch_no: str) -> int:
        return sum(
            d.liters
            for d in self.water_deliveries.values()
            if d.batch_no == batch_no
        )

    def _batch_open_reserved(self, batch_no: str) -> int:
        return sum(
            l.max_liters
            for l in self.water_loadings.values()
            if l.status == LOADING_OPEN and l.batch_no == batch_no
        )

    def _cell_delivered(self, point_id: str, shift: int) -> int:
        return sum(
            d.liters
            for d in self.water_deliveries.values()
            if d.point_id == point_id and d.shift == shift
        )

    def _cell_open_reserved(self, point_id: str, shift: int) -> int:
        return sum(
            l.max_liters
            for l in self.water_loadings.values()
            if l.status == LOADING_OPEN and l.point_id == point_id and l.shift == shift
        )

    def _commitment_delivered(self, commitment_id: str) -> int:
        return sum(
            d.liters
            for d in self.water_deliveries.values()
            if d.commitment_id == commitment_id
        )

    def _commitment_open_reserved(self, commitment_id: str) -> int:
        return sum(
            l.max_liters
            for l in self.water_loadings.values()
            if l.status == LOADING_OPEN and l.commitment_id == commitment_id
        )

    # ------------------------------------------------------------------
    # unified FIFO coverage engine
    # ------------------------------------------------------------------
    def _water_cover(
        self,
        candidate: Optional[WaterCommitment] = None,
        extra_open: Optional[Tuple[str, str, int, str, int]] = None,
    ) -> Tuple[Dict[str, dict], List[dict]]:
        """Compute the FIFO preservation allocation for every commitment.

        Resources are the registered batch stocks after loss and actual
        deliveries, and the remaining caps of the loading-slot cells with
        ``shift >= current_shift`` (expired shift quotas are invalid).  Open
        truck reservations are pre-deducted from both dimensions and
        pre-credited to their commitments as occupied.  Commitments are
        processed in confirmation (seq) order; each takes as much as it can
        from deterministic feasible cells.  High-grade cells are used for
        ordinary demand only after ordinary cells of the same shift are
        exhausted, and earlier shifts are preferred.

        ``candidate`` is an not-yet-persisted commitment used by confirmation
        dry-runs.  ``extra_open`` is a virtual
        ``(commitment_id, point_id, shift, batch_no, max_liters)`` used by the
        open-loading preservation check without mutating state.

        Returns ``(rows_by_commitment_id, all_arrangement_lines)``.
        """
        current = self.water_shift

        batch_delivered: Dict[str, int] = {}
        cell_delivered: Dict[Tuple[str, int], int] = {}
        commit_delivered: Dict[str, int] = {}
        for d in self.water_deliveries.values():
            batch_delivered[d.batch_no] = batch_delivered.get(d.batch_no, 0) + d.liters
            cell_key = (d.point_id, d.shift)
            cell_delivered[cell_key] = cell_delivered.get(cell_key, 0) + d.liters
            commit_delivered[d.commitment_id] = (
                commit_delivered.get(d.commitment_id, 0) + d.liters
            )

        commit_open: Dict[str, int] = {}
        batch_open: Dict[str, int] = {}
        cell_open: Dict[Tuple[str, int], int] = {}
        for l in self.water_loadings.values():
            if l.status != LOADING_OPEN:
                continue
            commit_open[l.commitment_id] = commit_open.get(l.commitment_id, 0) + l.max_liters
            batch_open[l.batch_no] = batch_open.get(l.batch_no, 0) + l.max_liters
            cell_key = (l.point_id, l.shift)
            cell_open[cell_key] = cell_open.get(cell_key, 0) + l.max_liters

        if extra_open is not None:
            ecid, epoint, eshift, ebatch, emax = extra_open
            commit_open[ecid] = commit_open.get(ecid, 0) + emax
            batch_open[ebatch] = batch_open.get(ebatch, 0) + emax
            ekey = (epoint, eshift)
            cell_open[ekey] = cell_open.get(ekey, 0) + emax

        # Free physical batch stock and free cell cap after facts + occupancy.
        batch_free: Dict[str, int] = {}
        for batch_no, batch in self.water_batches.items():
            batch_free[batch_no] = (
                batch.liters
                - batch.loss_liters
                - batch_delivered.get(batch_no, 0)
                - batch_open.get(batch_no, 0)
            )

        cell_free: Dict[Tuple[str, int], int] = {}
        for slot in self.water_slots.values():
            key = (slot.point_id, slot.shift)
            cell_free[key] = (
                slot.cap_liters
                - cell_delivered.get(key, 0)
                - cell_open.get(key, 0)
            )

        commitments = list(self.water_commitments.values())
        if candidate is not None:
            commitments.append(candidate)
        commitments.sort(key=lambda c: (c.seq, c.id))

        rows: Dict[str, dict] = {}
        all_lines: List[dict] = []
        for c in commitments:
            delivered = commit_delivered.get(c.id, 0)
            occupied = commit_open.get(c.id, 0)
            overdue_id = self.water_overdue_by_commitment.get(c.id)
            overdue_rec = self.water_overdues.get(overdue_id) if overdue_id else None
            expired = overdue_rec is not None or current > c.end_shift

            base = {
                "commitment_id": c.id,
                "workshop": c.workshop,
                "grade": c.grade,
                "grade_label": GRADE_LABEL[c.grade],
                "required_grade": c.grade,
                "requested_liters": c.liters,
                "start_shift": c.start_shift,
                "end_shift": c.end_shift,
                "seq": c.seq,
                "created": c.created,
                "receipt": c.receipt,
                "delivered_liters": delivered,
                "occupied_liters": occupied,
            }

            if expired:
                overdue_liters = (
                    overdue_rec.liters
                    if overdue_rec is not None
                    else max(0, c.liters - delivered)
                )
                row = dict(base)
                row.update(
                    {
                        "status": COMMITMENT_EXPIRED,
                        "arrangeable_liters": 0,
                        "short_liters": 0,
                        "overdue_liters": overdue_liters,
                        "overdue_id": (
                            overdue_rec.id if overdue_rec is not None else None
                        ),
                        "coverable_liters": delivered + overdue_liters,
                        "arrangement": [],
                    }
                )
                rows[c.id] = row
                continue

            need = c.liters - delivered - occupied
            arranged = 0
            lines: List[dict] = []
            if need > 0:
                candidates = [
                    slot
                    for slot in self.water_slots.values()
                    if slot.shift >= current
                    and c.start_shift <= slot.shift <= c.end_shift
                    and GRADE_RANK[self.water_batches[slot.batch_no].grade]
                    >= GRADE_RANK[c.grade]
                ]
                # Earliest shift first; within a shift prefer the lowest
                # compatible grade (conserve high-grade), then batch and
                # point registration order for a stable plan.
                candidates.sort(
                    key=lambda sl: (
                        sl.shift,
                        GRADE_RANK[self.water_batches[sl.batch_no].grade],
                        self.water_batches[sl.batch_no].seq,
                        sl.point_id,
                        sl.seq,
                    )
                )
                for slot in candidates:
                    if need <= 0:
                        break
                    key = (slot.point_id, slot.shift)
                    bf = batch_free.get(slot.batch_no, 0)
                    cf = cell_free.get(key, 0)
                    take = min(need, max(0, cf), max(0, bf))
                    if take <= 0:
                        continue
                    batch_free[slot.batch_no] = bf - take
                    cell_free[key] = cf - take
                    need -= take
                    arranged += take
                    batch = self.water_batches[slot.batch_no]
                    line = {
                        "commitment_id": c.id,
                        "workshop": c.workshop,
                        "batch_no": slot.batch_no,
                        "batch_grade": batch.grade,
                        "batch_grade_label": GRADE_LABEL[batch.grade],
                        "point_id": slot.point_id,
                        "shift": slot.shift,
                        "cap_liters": slot.cap_liters,
                        "liters": take,
                    }
                    lines.append(line)
                    all_lines.append(line)

            coverable = delivered + occupied + arranged
            short = max(0, c.liters - coverable)
            row = dict(base)
            row.update(
                {
                    "status": COMMITMENT_ACTIVE,
                    "arrangeable_liters": arranged,
                    "short_liters": short,
                    "overdue_liters": 0,
                    "overdue_id": None,
                    "coverable_liters": coverable,
                    "arrangement": lines,
                }
            )
            rows[c.id] = row
        return rows, all_lines

    # ------------------------------------------------------------------
    # views
    # ------------------------------------------------------------------
    def water_loss_view(self, loss: WaterLoss) -> dict:
        return {
            "id": loss.id,
            "batch_no": loss.batch_no,
            "liters": loss.liters,
            "reason": loss.reason,
            "seq": loss.seq,
            "at": loss.at,
            "receipt": loss.receipt,
        }

    def water_batch_view(self, batch: WaterBatch) -> dict:
        delivered = self._batch_delivered(batch.batch_no)
        reserved = self._batch_open_reserved(batch.batch_no)
        remaining = batch.liters - batch.loss_liters - delivered
        losses = [
            self.water_loss_view(l)
            for l in sorted(
                (x for x in self.water_losses.values() if x.batch_no == batch.batch_no),
                key=lambda x: x.seq,
            )
        ]
        deliveries = [
            self.water_delivery_view(d)
            for d in sorted(
                (x for x in self.water_deliveries.values() if x.batch_no == batch.batch_no),
                key=lambda x: x.seq,
            )
        ]
        return {
            "batch_no": batch.batch_no,
            "cycle_id": batch.cycle_id,
            "grade": batch.grade,
            "grade_label": GRADE_LABEL[batch.grade],
            "liters": batch.liters,
            "loss_liters": batch.loss_liters,
            "delivered_liters": delivered,
            "reserved_liters": reserved,
            "remaining_liters": remaining,
            "available_liters": remaining - reserved,
            "loss_events": losses,
            "deliveries": deliveries,
            "registered_at": batch.created,
            "seq": batch.seq,
            "receipt": batch.receipt,
        }

    def water_slot_view(self, slot: LoadingSlot) -> dict:
        delivered = self._cell_delivered(slot.point_id, slot.shift)
        reserved = self._cell_open_reserved(slot.point_id, slot.shift)
        batch = self.water_batches.get(slot.batch_no)
        return {
            "point_id": slot.point_id,
            "shift": slot.shift,
            "batch_no": slot.batch_no,
            "batch_grade": None if batch is None else batch.grade,
            "batch_grade_label": None if batch is None else GRADE_LABEL[batch.grade],
            "cap_liters": slot.cap_liters,
            "delivered_liters": delivered,
            "reserved_liters": reserved,
            "remaining_cap_liters": slot.cap_liters - delivered - reserved,
            "registered_at": slot.created,
            "seq": slot.seq,
            "receipt": slot.receipt,
        }

    def water_delivery_view(self, delivery: WaterDelivery) -> dict:
        return {
            "id": delivery.id,
            "loading_id": delivery.loading_id,
            "commitment_id": delivery.commitment_id,
            "workshop": delivery.workshop,
            "batch_no": delivery.batch_no,
            "point_id": delivery.point_id,
            "shift": delivery.shift,
            "liters": delivery.liters,
            "at": delivery.at,
            "seq": delivery.seq,
            "receipt": delivery.receipt,
        }

    def water_loading_view(self, loading: TruckLoading) -> dict:
        delivery = (
            self.water_deliveries.get(loading.delivery_id)
            if loading.delivery_id is not None
            else None
        )
        commitment = self.water_commitments.get(loading.commitment_id)
        return {
            "id": loading.id,
            "commitment_id": loading.commitment_id,
            "workshop": None if commitment is None else commitment.workshop,
            "point_id": loading.point_id,
            "shift": loading.shift,
            "batch_no": loading.batch_no,
            "max_liters": loading.max_liters,
            "status": loading.status,
            "opened_at": loading.opened_at,
            "completed_at": loading.completed_at,
            "actual_liters": loading.actual_liters,
            "delivery_id": loading.delivery_id,
            "delivery": None if delivery is None else self.water_delivery_view(delivery),
            "open_receipt": loading.open_receipt,
            "complete_receipt": loading.complete_receipt,
            "seq": loading.seq,
        }

    def water_overdue_view(self, overdue: WaterOverdue) -> dict:
        return {
            "id": overdue.id,
            "commitment_id": overdue.commitment_id,
            "shift": overdue.shift,
            "liters": overdue.liters,
            "at": overdue.at,
        }

    def water_shift_event_view(self, event: WaterShiftEvent) -> dict:
        return {
            "id": event.id,
            "from_shift": event.from_shift,
            "to_shift": event.to_shift,
            "seq": event.seq,
            "at": event.at,
            "overdue": [
                self.water_overdue_view(self.water_overdues[oid])
                for oid in event.overdue_ids
                if oid in self.water_overdues
            ],
            "receipt": event.receipt,
        }

    def water_commitment_detail(self, commitment: WaterCommitment, row: Optional[dict] = None) -> dict:
        if row is None:
            rows, _ = self._water_cover()
            row = rows[commitment.id]
        loadings = [
            self.water_loading_view(l)
            for l in sorted(
                (
                    l
                    for l in self.water_loadings.values()
                    if l.commitment_id == commitment.id
                ),
                key=lambda l: l.seq,
            )
        ]
        deliveries = [
            self.water_delivery_view(d)
            for d in sorted(
                (
                    d
                    for d in self.water_deliveries.values()
                    if d.commitment_id == commitment.id
                ),
                key=lambda d: d.seq,
            )
        ]
        view = {
            "id": commitment.id,
            "workshop": commitment.workshop,
            "grade": commitment.grade,
            "grade_label": GRADE_LABEL[commitment.grade],
            "liters": commitment.liters,
            "start_shift": commitment.start_shift,
            "end_shift": commitment.end_shift,
            "seq": commitment.seq,
            "created": commitment.created,
            "receipt": commitment.receipt,
            "status": row["status"],
            "delivered_liters": row["delivered_liters"],
            "occupied_liters": row["occupied_liters"],
            "arrangeable_liters": row["arrangeable_liters"],
            "short_liters": row["short_liters"],
            "overdue_liters": row["overdue_liters"],
            "coverable_liters": row["coverable_liters"],
            "arrangement": row["arrangement"],
            "loadings": loadings,
            "deliveries": deliveries,
        }
        if row.get("overdue_id"):
            view["overdue_id"] = row["overdue_id"]
        return view

    def water_state_view(self) -> dict:
        open_loadings = [l for l in self.water_loadings.values() if l.status == LOADING_OPEN]
        totals_registered = sum(b.liters for b in self.water_batches.values())
        totals_loss = sum(b.loss_liters for b in self.water_batches.values())
        totals_delivered = sum(d.liters for d in self.water_deliveries.values())
        totals_reserved = sum(l.max_liters for l in open_loadings)
        overdue_total = sum(o.liters for o in self.water_overdues.values())
        return {
            "current_shift": self.water_shift,
            "next_shift": self.water_shift + 1,
            "counts": {
                "batches": len(self.water_batches),
                "loss_events": len(self.water_losses),
                "loading_slots": len(self.water_slots),
                "loading_points": len({s.point_id for s in self.water_slots.values()}),
                "commitments": len(self.water_commitments),
                "open_loadings": len(open_loadings),
                "completed_loadings": sum(
                    1 for l in self.water_loadings.values() if l.status == LOADING_COMPLETED
                ),
                "deliveries": len(self.water_deliveries),
                "overdue_records": len(self.water_overdues),
            },
            "totals_liters": {
                "registered": totals_registered,
                "loss": totals_loss,
                "delivered": totals_delivered,
                "occupied": totals_reserved,
                "overdue": overdue_total,
            },
            "shift_advance_blocked": bool(open_loadings),
            "open_loading_ids": [l.id for l in sorted(open_loadings, key=lambda l: l.seq)],
        }

    def dispatch_report(self, query: Optional[dict] = None) -> dict:
        with self.lock:
            rows, lines = self._water_cover()
            all_commitments = [
                self.water_commitment_detail(c, rows[c.id])
                for c in sorted(self.water_commitments.values(), key=lambda c: c.seq)
            ]
            commitments = all_commitments
            if query:
                workshop = query.get("workshop")
                status = query.get("status")
                if workshop:
                    commitments = [c for c in commitments if c["workshop"] == workshop]
                if status:
                    if status not in (COMMITMENT_ACTIVE, COMMITMENT_EXPIRED):
                        raise invalid("status must be 'active' or 'expired'")
                    commitments = [c for c in commitments if c["status"] == status]
            visible_ids = {c["id"] for c in commitments}
            arrangement = [ln for ln in lines if ln["commitment_id"] in visible_ids]
            water_batch_views = [
                self.water_batch_view(b)
                for b in sorted(self.water_batches.values(), key=lambda b: b.seq)
            ]
            water_slot_views = [
                self.water_slot_view(s)
                for s in sorted(
                    self.water_slots.values(),
                    key=lambda s: (s.shift, s.point_id, s.seq),
                )
            ]
            open_views = [
                self.water_loading_view(l)
                for l in sorted(
                    (l for l in self.water_loadings.values() if l.status == LOADING_OPEN),
                    key=lambda l: l.seq,
                )
            ]
            summary = {
                "commitments": len(commitments),
                "all_commitments": len(all_commitments),
                "active_commitments": sum(
                    1 for c in commitments if c["status"] == COMMITMENT_ACTIVE
                ),
                "expired_commitments": sum(
                    1 for c in commitments if c["status"] == COMMITMENT_EXPIRED
                ),
                "requested_liters": sum(c["liters"] for c in commitments),
                "delivered_liters": sum(c["delivered_liters"] for c in commitments),
                "occupied_liters": sum(c["occupied_liters"] for c in commitments),
                "arrangeable_liters": sum(c["arrangeable_liters"] for c in commitments),
                "short_liters": sum(c["short_liters"] for c in commitments),
                "overdue_liters": sum(c["overdue_liters"] for c in commitments),
                "arrangement_lines": len(arrangement),
                "arrangement_liters": sum(line["liters"] for line in arrangement),
                "open_trucks": len(open_views),
            }
            return {
                "current_shift": self.water_shift,
                "summary": summary,
                "commitments": commitments,
                "arrangement": arrangement,
                "batches": water_batch_views,
                "loading_slots": water_slot_views,
                "open_loadings": open_views,
                "shift_events": [
                    self.water_shift_event_view(e)
                    for e in sorted(self.water_shift_events.values(), key=lambda e: e.seq)
                ],
            }

    # ------------------------------------------------------------------
    # station operations: shifts, batches, loading slots
    # ------------------------------------------------------------------
    def water_state(self) -> dict:
        with self.lock:
            return {"state": self.water_state_view()}

    def advance_water_shift(self, body: dict) -> dict:
        with self.lock:
            replay = self.lookup_receipt(body.get("receipt"), "water.shift.advance", body)
            if replay is not None:
                return replay
            target = body.get("shift", body.get("to_shift"))
            if target is not None:
                wanted = _shift(target, "shift")
                if wanted != self.water_shift + 1:
                    raise conflict(
                        "shift_not_next",
                        f"shifts advance one at a time; current shift is "
                        f"{self.water_shift} and the next is {self.water_shift + 1}",
                        {"current_shift": self.water_shift, "requested_shift": wanted},
                    )
            open_loadings = [
                l for l in self.water_loadings.values() if l.status == LOADING_OPEN
            ]
            if open_loadings:
                raise conflict(
                    "truck_loading_in_shift",
                    f"shift {self.water_shift} still has {len(open_loadings)} truck(s) "
                    "being loaded; complete every loading before advancing the shift",
                    {
                        "current_shift": self.water_shift,
                        "open_loadings": [self.water_loading_view(l) for l in sorted(open_loadings, key=lambda l: l.seq)],
                    },
                )
            old_shift = self.water_shift
            new_shift = old_shift + 1
            water_overdue_views: List[dict] = []
            overdue_ids: List[str] = []
            for commitment in sorted(self.water_commitments.values(), key=lambda c: c.seq):
                if commitment.end_shift >= new_shift:
                    continue
                if commitment.id in self.water_overdue_by_commitment:
                    continue
                delivered = self._commitment_delivered(commitment.id)
                remaining = commitment.liters - delivered
                if remaining <= 0:
                    continue
                overdue = WaterOverdue(
                    id=self.next_id("water-overdue"),
                    commitment_id=commitment.id,
                    shift=commitment.end_shift,
                    liters=remaining,
                )
                self.water_overdues[overdue.id] = overdue
                self.water_overdue_by_commitment[commitment.id] = overdue.id
                overdue_ids.append(overdue.id)
                water_overdue_views.append(self.water_overdue_view(overdue))
            event = WaterShiftEvent(
                id=self.next_id("water-shift-event"),
                from_shift=old_shift,
                to_shift=new_shift,
                seq=self._water_seq("shift_event"),
                overdue_ids=overdue_ids,
                receipt=body.get("receipt"),
            )
            self.water_shift_events[event.id] = event
            self.water_shift = new_shift
            response = {
                "shift": self.water_shift_event_view(event),
                "current_shift": new_shift,
                "previous_shift": old_shift,
                "overdue": water_overdue_views,
                "state": self.water_state_view(),
            }
            self.remember_receipt(
                body.get("receipt"), "water.shift.advance", body, response
            )
            return response

    def register_water_batch(self, body: dict) -> dict:
        cycle_id = _text(body, "cycle_id")
        batch_no = _text(body, "batch_no", "batch")
        with self.lock:
            replay = self.lookup_receipt(body.get("receipt"), "water.batch.create", body)
            if replay is not None:
                return replay
            cycle = self.cycle(cycle_id)
            if cycle.status != "closed":
                raise conflict(
                    "cycle_not_closed",
                    f"water batches may only be registered for a closed treatment "
                    f"cycle; cycle {cycle_id} is {cycle.status}",
                    {"cycle_id": cycle_id, "status": cycle.status},
                )
            if batch_no in self.water_batches:
                raise conflict(
                    "batch_exists",
                    f"water batch {batch_no!r} already exists; batch numbers are unique",
                    {"batch_no": batch_no},
                )
            grade = _grade(body.get("grade"))
            liters = _int_liters(body.get("liters"), "liters")
            batch = WaterBatch(
                batch_no=batch_no,
                cycle_id=cycle_id,
                grade=grade,
                liters=liters,
                seq=self._water_seq("batch"),
                receipt=body.get("receipt"),
            )
            self.water_batches[batch_no] = batch
            response = {"batch": self.water_batch_view(batch)}
            self.remember_receipt(
                body.get("receipt"), "water.batch.create", body, response
            )
            return response

    def list_water_batches(self, query: Optional[dict] = None) -> dict:
        with self.lock:
            batches = list(self.water_batches.values())
            if query:
                grade = query.get("grade")
                if grade:
                    grade_code = _grade(grade)
                    batches = [b for b in batches if b.grade == grade_code]
                cycle_id = query.get("cycle_id")
                if cycle_id:
                    batches = [b for b in batches if b.cycle_id == cycle_id]
            batches.sort(key=lambda b: b.seq)
            return {"batches": [self.water_batch_view(b) for b in batches]}

    def list_water_losses(self, query: Optional[dict] = None) -> dict:
        with self.lock:
            losses = sorted(self.water_losses.values(), key=lambda l: l.seq)
            if query and query.get("batch_no"):
                losses = [l for l in losses if l.batch_no == query["batch_no"]]
            return {"losses": [self.water_loss_view(l) for l in losses]}

    def report_water_loss_body(self, body: dict) -> dict:
        """Top-level loss endpoint: batch number arrives in the body."""
        batch_no = _text(body, "batch_no", "batch")
        return self.report_water_loss(batch_no, body)

    def get_water_batch(self, batch_no: str) -> dict:
        with self.lock:
            return {"batch": self.water_batch_view(self.water_batch(batch_no))}

    def report_water_loss(self, batch_no: str, body: dict) -> dict:
        with self.lock:
            batch = self.water_batch(batch_no)
            replay = self.lookup_receipt(
                body.get("receipt"), f"water.batch.loss:{batch_no}", body
            )
            if replay is not None:
                return replay
            liters = _int_liters(body.get("liters"), "liters")
            reason = body.get("reason")
            if reason is not None:
                if not isinstance(reason, str) or not reason.strip():
                    raise invalid("reason must be a non-empty string when provided")
                reason = reason.strip()
            delivered = self._batch_delivered(batch_no)
            occupied = self._batch_open_reserved(batch_no)
            lossable = batch.liters - batch.loss_liters - delivered - occupied
            if liters > lossable:
                raise conflict(
                    "loss_exceeds_unoccupied",
                    f"loss of {liters} L exceeds the {lossable} L of batch "
                    f"{batch_no!r} not already consumed or occupied by loading",
                    {
                        "batch_no": batch_no,
                        "requested_liters": liters,
                        "registered_liters": batch.liters,
                        "loss_liters_so_far": batch.loss_liters,
                        "delivered_liters": delivered,
                        "occupied_liters": occupied,
                        "lossable_liters": max(0, lossable),
                    },
                )
            loss = WaterLoss(
                id=self.next_id("water-loss"),
                batch_no=batch_no,
                liters=liters,
                seq=self._water_seq("loss"),
                reason=reason or "reported_loss",
                receipt=body.get("receipt"),
            )
            self.water_losses[loss.id] = loss
            batch.loss_liters += liters
            report = self.dispatch_report()
            response = {
                "loss": self.water_loss_view(loss),
                "batch": self.water_batch_view(batch),
                "dispatch": report,
            }
            self.remember_receipt(
                body.get("receipt"), f"water.batch.loss:{batch_no}", body, response
            )
            return response

    def register_loading_slot(self, body: dict) -> dict:
        point_id = _text(body, "point_id", "bay_id", "loading_point")
        batch_no = _text(body, "batch_no")
        with self.lock:
            replay = self.lookup_receipt(body.get("receipt"), "water.slot.create", body)
            if replay is not None:
                return replay
            shift = _shift(body.get("shift"), "shift")
            cap = _int_liters(body.get("cap_liters", body.get("cap")), "cap_liters")
            if shift < self.water_shift:
                raise conflict(
                    "shift_in_past",
                    f"loading slots may only be registered for the current shift "
                    f"({self.water_shift}) or a future shift; {point_id!r} shift "
                    f"{shift} is in the past",
                    {"current_shift": self.water_shift, "requested_shift": shift},
                )
            batch = self.water_batch(batch_no)
            key = (point_id, shift)
            existing = self.water_slots.get(key)
            if existing is not None:
                raise conflict(
                    "loading_slot_exists",
                    f"loading point {point_id!r} already has a designation for "
                    f"shift {shift}",
                    {"slot": self.water_slot_view(existing)},
                )
            slot = LoadingSlot(
                point_id=point_id,
                shift=shift,
                batch_no=batch.batch_no,
                cap_liters=cap,
                seq=self._water_seq("slot"),
                receipt=body.get("receipt"),
            )
            self.water_slots[key] = slot
            response = {"slot": self.water_slot_view(slot)}
            self.remember_receipt(
                body.get("receipt"), "water.slot.create", body, response
            )
            return response

    def list_loading_slots(self, query: Optional[dict] = None) -> dict:
        with self.lock:
            slots = list(self.water_slots.values())
            if query:
                point_id = query.get("point_id") or query.get("bay_id")
                if point_id:
                    slots = [s for s in slots if s.point_id == point_id]
                shift = query.get("shift")
                if shift is not None and shift != "":
                    slots = [s for s in slots if s.shift == _shift(shift, "shift")]
                batch_no = query.get("batch_no")
                if batch_no:
                    slots = [s for s in slots if s.batch_no == batch_no]
            slots.sort(key=lambda s: (s.shift, s.point_id, s.seq))
            return {"loading_slots": [self.water_slot_view(s) for s in slots]}

    def get_loading_point(self, point_id: str) -> dict:
        with self.lock:
            slots = [s for s in self.water_slots.values() if s.point_id == point_id]
            if not slots:
                raise not_found("loading point", point_id)
            slots.sort(key=lambda s: s.shift)
            return {
                "point_id": point_id,
                "slots": [self.water_slot_view(s) for s in slots],
            }

    # ------------------------------------------------------------------
    # workshop commitments
    # ------------------------------------------------------------------
    def create_water_commitment(self, body: dict) -> dict:
        workshop_id = _text(body, "workshop")
        with self.lock:
            replay = self.lookup_receipt(
                body.get("receipt"), "water.commitment.create", body
            )
            if replay is not None:
                return replay
            self.workshop(workshop_id)  # workshops are the shared registry
            grade = _grade(body.get("grade"))
            liters = _int_liters(body.get("liters"), "liters")
            start_shift = _shift(body.get("start_shift"), "start_shift")
            end_shift = _shift(body.get("end_shift"), "end_shift")
            if start_shift > end_shift:
                raise invalid(
                    "start_shift must be <= end_shift",
                    {"start_shift": start_shift, "end_shift": end_shift},
                )
            if end_shift < self.water_shift:
                raise conflict(
                    "commitment_window_passed",
                    f"the requested pickup window ends at shift {end_shift} which is "
                    f"before the current shift {self.water_shift}; no pickup remains",
                    {
                        "current_shift": self.water_shift,
                        "start_shift": start_shift,
                        "end_shift": end_shift,
                    },
                )
            # The candidate is the newest confirmation, so it takes the last
            # FIFO position; derive its seq from persisted orders (do not touch
            # the id/seq counters until the request is accepted).
            candidate_seq = max((c.seq for c in self.water_commitments.values()), default=0) + 1
            candidate = WaterCommitment(
                id="__candidate__",
                workshop=workshop_id,
                grade=grade,
                liters=liters,
                start_shift=start_shift,
                end_shift=end_shift,
                seq=candidate_seq,
            )
            rows, _lines = self._water_cover(candidate=candidate)
            problems = [
                {
                    "commitment_id": r["commitment_id"],
                    "workshop": r["workshop"],
                    "requested_liters": r["requested_liters"],
                    "coverable_liters": r["coverable_liters"],
                    "short_liters": r["short_liters"],
                    "status": r["status"],
                }
                for r in rows.values()
                if r["status"] == COMMITMENT_ACTIVE and r["short_liters"] > 0
            ]
            candidate_row = rows["__candidate__"]
            if candidate_row["short_liters"] > 0 or problems:
                raise conflict(
                    "commitment_not_fully_coverable",
                    "the new commitment and every existing unexpired commitment must "
                    "be fully coverable before confirmation; resources are insufficient",
                    {
                        "current_shift": self.water_shift,
                        "candidate": {
                            "workshop": workshop_id,
                            "grade": grade,
                            "liters": liters,
                            "start_shift": start_shift,
                            "end_shift": end_shift,
                            "coverable_liters": candidate_row["coverable_liters"],
                            "short_liters": candidate_row["short_liters"],
                            "arrangement": candidate_row["arrangement"],
                        },
                        "uncovered_commitments": problems,
                    },
                )
            commitment = WaterCommitment(
                id=self.next_id("water-commitment"),
                workshop=workshop_id,
                grade=grade,
                liters=liters,
                start_shift=start_shift,
                end_shift=end_shift,
                seq=self._water_seq("commitment"),
                receipt=body.get("receipt"),
            )
            self.water_commitments[commitment.id] = commitment
            rows, lines = self._water_cover()
            response = {
                "commitment": self.water_commitment_detail(commitment, rows[commitment.id]),
                "arrangement": rows[commitment.id]["arrangement"],
                "dispatch": {
                    "current_shift": self.water_shift,
                    "arrangement": [ln for ln in lines if ln["commitment_id"] == commitment.id]
                    or rows[commitment.id]["arrangement"],
                },
            }
            self.remember_receipt(
                body.get("receipt"), "water.commitment.create", body, response
            )
            return response

    def list_water_commitments(self, query: Optional[dict] = None) -> dict:
        with self.lock:
            rows, _lines = self._water_cover()
            commitments = [
                self.water_commitment_detail(c, rows[c.id])
                for c in sorted(self.water_commitments.values(), key=lambda c: c.seq)
            ]
            if query:
                workshop = query.get("workshop")
                status = query.get("status")
                if workshop:
                    commitments = [c for c in commitments if c["workshop"] == workshop]
                if status:
                    if status not in (COMMITMENT_ACTIVE, COMMITMENT_EXPIRED):
                        raise invalid("status must be 'active' or 'expired'")
                    commitments = [c for c in commitments if c["status"] == status]
            return {"commitments": commitments}

    def get_water_commitment(self, commitment_id: str) -> dict:
        with self.lock:
            commitment = self.water_commitment(commitment_id)
            rows, _lines = self._water_cover()
            return {"commitment": self.water_commitment_detail(commitment, rows[commitment.id])}

    # ------------------------------------------------------------------
    # actual pickup: open loading then complete truck
    # ------------------------------------------------------------------
    def open_water_loading(self, body: dict) -> dict:
        with self.lock:
            replay = self.lookup_receipt(body.get("receipt"), "water.loading.open", body)
            if replay is not None:
                return replay
            commitment_id = _text(body, "commitment_id", "request_id", "order_id")
            point_id = _text(body, "point_id", "bay_id", "loading_point")
            max_liters = _int_liters(body.get("max_liters", body.get("max")), "max_liters")
            commitment = self.water_commitment(commitment_id)
            current = self.water_shift

            if current > commitment.end_shift:
                raise conflict(
                    "commitment_expired",
                    f"commitment {commitment.id} ended at shift {commitment.end_shift}; "
                    "its undelivered amount is frozen as overdue and cannot be loaded",
                    {
                        "commitment_id": commitment.id,
                        "current_shift": current,
                        "end_shift": commitment.end_shift,
                    },
                )
            if not (commitment.start_shift <= current <= commitment.end_shift):
                raise conflict(
                    "commitment_window_mismatch",
                    f"current shift {current} is outside commitment {commitment.id}'s "
                    f"pickup window [{commitment.start_shift}, {commitment.end_shift}]",
                    {
                        "current_shift": current,
                        "start_shift": commitment.start_shift,
                        "end_shift": commitment.end_shift,
                    },
                )
            slot = self.water_slots.get((point_id, current))
            if slot is None:
                raise conflict(
                    "loading_slot_missing",
                    f"no loading slot is registered for point {point_id!r} in the "
                    f"current shift {current}; register the 装水档 first",
                    {"point_id": point_id, "shift": current},
                )
            batch = self.water_batch(slot.batch_no)
            if GRADE_RANK[batch.grade] < GRADE_RANK[commitment.grade]:
                raise conflict(
                    "grade_mismatch",
                    f"point {point_id!r} shift {current} dispenses {GRADE_LABEL[batch.grade]} "
                    f"water ({batch.batch_no}) but commitment {commitment.id} requires "
                    f"{GRADE_LABEL[commitment.grade]}",
                    {
                        "point_id": point_id,
                        "shift": current,
                        "batch_no": batch.batch_no,
                        "batch_grade": batch.grade,
                        "required_grade": commitment.grade,
                    },
                )

            delivered_c = self._commitment_delivered(commitment.id)
            occupied_c = self._commitment_open_reserved(commitment.id)
            if max_liters + occupied_c > commitment.liters - delivered_c:
                raise conflict(
                    "commitment_over_reserved",
                    f"this open would reserve {max_liters} L but commitment "
                    f"{commitment.id} has only {commitment.liters - delivered_c - occupied_c} "
                    "L not yet delivered or reserved by another open truck",
                    {
                        "commitment_id": commitment.id,
                        "requested_liters": commitment.liters,
                        "delivered_liters": delivered_c,
                        "occupied_liters": occupied_c,
                        "this_max_liters": max_liters,
                    },
                )

            delivered_b = self._batch_delivered(batch.batch_no)
            occupied_b = self._batch_open_reserved(batch.batch_no)
            batch_free = batch.liters - batch.loss_liters - delivered_b - occupied_b
            delivered_cell = self._cell_delivered(point_id, current)
            occupied_cell = self._cell_open_reserved(point_id, current)
            cell_free = slot.cap_liters - delivered_cell - occupied_cell

            if max_liters > batch_free:
                raise conflict(
                    "batch_stock_exceeded",
                    f"batch {batch.batch_no} has only {batch_free} L available for new "
                    f"open reservations (stock after loss, deliveries and open trucks)",
                    {
                        "batch_no": batch.batch_no,
                        "requested_max_liters": max_liters,
                        "available_liters": batch_free,
                        "registered_liters": batch.liters,
                        "loss_liters": batch.loss_liters,
                        "delivered_liters": delivered_b,
                        "occupied_liters": occupied_b,
                    },
                )
            if max_liters > cell_free:
                raise conflict(
                    "shift_cap_exceeded",
                    f"loading point {point_id!r} shift {current} cap has only "
                    f"{cell_free} L left after deliveries and open trucks",
                    {
                        "point_id": point_id,
                        "shift": current,
                        "cap_liters": slot.cap_liters,
                        "requested_max_liters": max_liters,
                        "available_cap_liters": cell_free,
                        "delivered_liters": delivered_cell,
                        "occupied_liters": occupied_cell,
                    },
                )

            # The decisive rule: with this tentative occupancy included, the
            # same FIFO coverage criterion used after loss must still preserve
            # every commitment's pre-open coverable amount.
            before_rows, _ = self._water_cover()
            after_rows, _ = self._water_cover(
                extra_open=(commitment.id, point_id, current, slot.batch_no, max_liters)
            )
            violations = []
            for cid, before in before_rows.items():
                after = after_rows.get(cid)
                if after is None:
                    continue
                if after["coverable_liters"] < before["coverable_liters"]:
                    violations.append(
                        {
                            "commitment_id": cid,
                            "workshop": before["workshop"],
                            "before_coverable_liters": before["coverable_liters"],
                            "after_coverable_liters": after["coverable_liters"],
                            "lost_liters": before["coverable_liters"]
                            - after["coverable_liters"],
                        }
                    )
            if violations:
                raise conflict(
                    "loading_breaks_priority",
                    "opening this truck would reduce the FIFO-preserved amount of "
                    "an earlier (or other) commitment; release refused",
                    {
                        "current_shift": current,
                        "open": {
                            "commitment_id": commitment.id,
                            "point_id": point_id,
                            "shift": current,
                            "batch_no": slot.batch_no,
                            "max_liters": max_liters,
                        },
                        "violations": violations,
                    },
                )

            loading = TruckLoading(
                id=self.next_id("water-loading"),
                commitment_id=commitment.id,
                point_id=point_id,
                shift=current,
                batch_no=slot.batch_no,
                max_liters=max_liters,
                seq=self._water_seq("loading"),
                open_receipt=body.get("receipt"),
            )
            self.water_loadings[loading.id] = loading
            response = {
                "loading": self.water_loading_view(loading),
                "commitment": self.get_water_commitment(commitment.id)["commitment"],
                "slot": self.water_slot_view(slot),
                "batch": self.water_batch_view(batch),
            }
            self.remember_receipt(
                body.get("receipt"), "water.loading.open", body, response
            )
            return response

    def list_water_loadings(self, query: Optional[dict] = None) -> dict:
        with self.lock:
            loadings = list(self.water_loadings.values())
            if query:
                status = query.get("status")
                if status:
                    if status not in (LOADING_OPEN, LOADING_COMPLETED):
                        raise invalid("status must be 'open' or 'completed'")
                    loadings = [l for l in loadings if l.status == status]
                commitment_id = query.get("commitment_id")
                if commitment_id:
                    loadings = [l for l in loadings if l.commitment_id == commitment_id]
                point_id = query.get("point_id")
                if point_id:
                    loadings = [l for l in loadings if l.point_id == point_id]
            loadings.sort(key=lambda l: l.seq)
            return {"loadings": [self.water_loading_view(l) for l in loadings]}

    def get_water_loading(self, loading_id: str) -> dict:
        with self.lock:
            return {"loading": self.water_loading_view(self.water_loading(loading_id))}

    def complete_water_loading(self, loading_id: Optional[str], body: dict) -> dict:
        if loading_id is None:
            loading_id = _text(body, "loading_id")
        with self.lock:
            loading = self.water_loading(loading_id)
            replay = self.lookup_receipt(
                body.get("receipt"), f"water.loading.complete:{loading.id}", body
            )
            if replay is not None:
                return replay
            if loading.status != LOADING_OPEN:
                raise conflict(
                    "loading_not_open",
                    f"loading {loading.id} is already {loading.status}; each open "
                    "loading is completed exactly once",
                    {"loading_id": loading.id, "status": loading.status},
                )
            actual = _int_liters(
                body.get("actual_liters", body.get("actual")),
                "actual_liters",
                allow_zero=True,
            )
            if actual > loading.max_liters:
                raise conflict(
                    "actual_exceeds_max",
                    f"actual lifted {actual} L exceeds the open maximum "
                    f"{loading.max_liters} L for loading {loading.id}",
                    {
                        "loading_id": loading.id,
                        "actual_liters": actual,
                        "max_liters": loading.max_liters,
                    },
                )
            commitment = self.water_commitment(loading.commitment_id)
            delivered_c = self._commitment_delivered(commitment.id)
            if delivered_c + actual > commitment.liters:
                raise conflict(
                    "delivery_exceeds_commitment",
                    f"recording {actual} L would take commitment {commitment.id} to "
                    f"{delivered_c + actual} L against its {commitment.liters} L request",
                    {
                        "commitment_id": commitment.id,
                        "requested_liters": commitment.liters,
                        "delivered_liters": delivered_c,
                        "actual_liters": actual,
                    },
                )
            delivery = WaterDelivery(
                id=self.next_id("water-delivery"),
                loading_id=loading.id,
                commitment_id=commitment.id,
                workshop=commitment.workshop,
                batch_no=loading.batch_no,
                point_id=loading.point_id,
                shift=loading.shift,
                liters=actual,
                seq=self._water_seq("delivery"),
                receipt=body.get("receipt"),
            )
            self.water_deliveries[delivery.id] = delivery
            loading.status = LOADING_COMPLETED
            loading.completed_at = delivery.at
            loading.actual_liters = actual
            loading.delivery_id = delivery.id
            loading.complete_receipt = body.get("receipt")
            slot = self.water_slots.get((loading.point_id, loading.shift))
            batch = self.water_batches.get(loading.batch_no)
            response = {
                "delivery": self.water_delivery_view(delivery),
                "loading": self.water_loading_view(loading),
                "commitment": self.get_water_commitment(commitment.id)["commitment"],
                "slot": None if slot is None else self.water_slot_view(slot),
                "batch": None if batch is None else self.water_batch_view(batch),
            }
            self.remember_receipt(
                body.get("receipt"),
                f"water.loading.complete:{loading.id}",
                body,
                response,
            )
            return response

    def list_water_deliveries(self, query: Optional[dict] = None) -> dict:
        with self.lock:
            deliveries = list(self.water_deliveries.values())
            if query:
                for key in ("commitment_id", "batch_no", "loading_id", "workshop", "point_id"):
                    value = query.get(key)
                    if value:
                        deliveries = [d for d in deliveries if getattr(d, key) == value]
                shift = query.get("shift")
                if shift is not None and shift != "":
                    deliveries = [d for d in deliveries if d.shift == _shift(shift, "shift")]
            deliveries.sort(key=lambda d: d.seq)
            return {"deliveries": [self.water_delivery_view(d) for d in deliveries]}

    def get_water_delivery(self, delivery_id: str) -> dict:
        with self.lock:
            return {"delivery": self.water_delivery_view(self.water_delivery(delivery_id))}
