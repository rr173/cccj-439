"""Station state, shared helpers and derived ledger computations."""

from __future__ import annotations

import json
import threading
from fractions import Fraction
from typing import Dict, List, Optional, Tuple

from .model import (
    ACTIVE, CANCELLED, CLOSED, CONSUMED, DIRECT, IN_POOL, IN_SLOT, OPENED,
    PENDING, PLANNED, RELEASED, SLOT_TRANSFER, VERIFIED, Correction, Cycle,
    Intake, OverLimitOrder, PoolEntry, Receipt, Reservation, ReviewItem, Slot,
    SlotContribution, SlotWithdrawal, StationError, Workshop, conflict, invalid,
    not_found, utcnow,
)
from .rational import DEFAULT_PRECISION, QuantityError, parse_quantity

ZERO = Fraction(0)


def fingerprint_of(scope: str, payload: dict) -> str:
    import hashlib

    canonical = json.dumps(
        {"scope": scope, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

Alloc = Dict[str, Tuple[Fraction, Fraction]]


# ---------------------------------------------------------------------------
# attribution helpers
# ---------------------------------------------------------------------------
def add_alloc(target: Alloc, workshop: str, volume: Fraction, load: Fraction) -> None:
    vol, ld = target.get(workshop, (ZERO, ZERO))
    target[workshop] = (vol + volume, ld + load)


def sub_alloc(target: Alloc, other: Alloc) -> None:
    for workshop, (volume, load) in other.items():
        vol, ld = target.get(workshop, (ZERO, ZERO))
        target[workshop] = (vol - volume, ld - load)


def alloc_total(alloc: Alloc) -> Tuple[Fraction, Fraction]:
    volume = ZERO
    load = ZERO
    for vol, ld in alloc.values():
        volume += vol
        load += ld
    return volume, load


def copy_alloc(alloc: Alloc) -> Alloc:
    return {w: (v, l) for w, (v, l) in alloc.items()}


def alloc_is_empty(alloc: Alloc) -> bool:
    return all(v == 0 and l == 0 for v, l in alloc.values())


class StationCore:
    """Mutable singleton; every public method is called under ``self.lock``."""

    def __init__(self, precision: int = DEFAULT_PRECISION):
        if not isinstance(precision, int) or not 0 <= precision <= 18:
            raise ValueError("precision must be an integer between 0 and 18")
        self.precision = precision
        self.lock = threading.RLock()
        self.workshops: Dict[str, Workshop] = {}
        self.cycles: Dict[str, Cycle] = {}
        self.intakes: Dict[str, Intake] = {}
        self.slots: Dict[str, Slot] = {
            "slot-1": Slot("slot-1", "中间槽一"),
            "slot-2": Slot("slot-2", "中间槽二"),
        }
        self.contributions: Dict[str, SlotContribution] = {}
        self.withdrawals: Dict[str, SlotWithdrawal] = {}
        self.entries: Dict[str, PoolEntry] = {}
        self.reservations: Dict[str, Reservation] = {}
        self.corrections: Dict[str, Correction] = {}
        self.reviews: Dict[str, ReviewItem] = {}
        self.over_limits: Dict[str, OverLimitOrder] = {}
        self.receipts: Dict[str, Receipt] = {}
        # finance ledger containers (see paperstation.finance)
        self.tariffs: Dict[str, object] = {}
        self.bills: Dict[str, object] = {}
        self.bill_by_month: Dict[str, str] = {}
        self.adjustments: Dict[str, object] = {}
        self.payments: Dict[str, object] = {}
        self.payment_by_serial: Dict[str, str] = {}
        self.reversals: Dict[str, object] = {}
        self.reversal_by_serial: Dict[str, str] = {}
        self.pending_reversals: Dict[str, str] = {}
        self.bank_txns: Dict[str, object] = {}
        # sludge sealing / re-bag / outbound custody / follow-up quarantine
        # (records are defined in paperstation.sludge and driven by SludgeLedger)
        self.sludge_bags: Dict[str, object] = {}          # bag_no -> SludgeBag
        self.rebag_events: Dict[str, object] = {}         # rebag id -> RebagEvent
        self.shipments: Dict[str, object] = {}            # shipment id -> Shipment
        self.custody_events: Dict[int, object] = {}       # seq -> CustodyEvent
        self.bag_events: Dict[str, List[int]] = {}        # bag_no -> custody event seqs
        self.sludge_batches: Dict[str, object] = {}       # handover/return batch id
        self.reports: Dict[str, object] = {}              # report id -> QuarantineReport
        self.report_by_lab_no: Dict[str, str] = {}
        self.isolation_receipts: Dict[tuple, object] = {}  # (report_id, bag_no) -> IsolationReceipt
        # reclaimed-effluent reuse: saleable batches, point/shift loading
        # slots, workshop commitments, two-step truck loadings and delivery
        # facts (records are defined in paperstation.water and driven by
        # WaterLedger)
        self.water_shift: int = 1
        self.water_batches: Dict[str, object] = {}          # batch_no -> WaterBatch
        self.water_losses: Dict[str, object] = {}           # loss id -> WaterLoss
        self.water_slots: Dict[tuple, object] = {}          # (point_id, shift) -> LoadingSlot
        self.water_commitments: Dict[str, object] = {}      # commitment id -> WaterCommitment
        self.water_loadings: Dict[str, object] = {}         # loading id -> TruckLoading
        self.water_deliveries: Dict[str, object] = {}       # delivery id -> WaterDelivery
        self.water_overdues: Dict[str, object] = {}          # overdue id -> WaterOverdue
        self.water_overdue_by_commitment: Dict[str, str] = {}
        self.water_shift_events: Dict[str, object] = {}     # shift event id -> WaterShiftEvent
        self._payment_seq = 0
        self._counters: Dict[str, int] = {}
        self._slot_seq: Dict[str, int] = {sid: 0 for sid in self.slots}
        self._reservation_seq = 0
        self._entry_seq = 0

    # ------------------------------------------------------------------
    # identifiers and lookups
    # ------------------------------------------------------------------
    def next_id(self, prefix: str) -> str:
        self._counters[prefix] = self._counters.get(prefix, 0) + 1
        return f"{prefix}-{self._counters[prefix]:04d}"

    def workshop(self, workshop_id: str) -> Workshop:
        try:
            return self.workshops[workshop_id]
        except KeyError:
            raise not_found("workshop", workshop_id)

    def cycle(self, cycle_id: str) -> Cycle:
        try:
            return self.cycles[cycle_id]
        except KeyError:
            raise not_found("cycle", cycle_id)

    def intake(self, intake_id: str) -> Intake:
        try:
            return self.intakes[intake_id]
        except KeyError:
            raise not_found("intake", intake_id)

    def slot(self, slot_id: str) -> Slot:
        try:
            return self.slots[slot_id]
        except KeyError:
            raise not_found("slot", slot_id)

    def reservation(self, reservation_id: str) -> Reservation:
        try:
            return self.reservations[reservation_id]
        except KeyError:
            raise not_found("reservation", reservation_id)

    def cycle_entry(self, entry_id: str) -> PoolEntry:
        try:
            return self.entries[entry_id]
        except KeyError:
            raise not_found("entry", entry_id)

    def next_slot_seq(self, slot_id: str) -> int:
        self._slot_seq[slot_id] += 1
        return self._slot_seq[slot_id]

    def next_reservation_seq(self) -> int:
        self._reservation_seq += 1
        return self._reservation_seq

    # ------------------------------------------------------------------
    # receipts (idempotent replay)
    # ------------------------------------------------------------------
    def lookup_receipt(self, receipt: Optional[str], scope: str, payload: dict) -> Optional[dict]:
        if receipt is None:
            return None
        stored = self.receipts.get(receipt)
        if stored is None:
            return None
        fingerprint = fingerprint_of(scope, payload)
        if stored.scope != scope or stored.fingerprint != fingerprint:
            raise conflict(
                "receipt_conflict",
                f"receipt {receipt!r} was already used for a different request",
                {"receipt": receipt, "original_scope": stored.scope},
            )
        return stored.response

    def remember_receipt(
        self,
        receipt: Optional[str],
        scope: str,
        payload: dict,
        response: dict,
        *,
        durable: bool = True,
    ) -> None:
        if not receipt or not durable:
            return
        self.receipts[receipt] = Receipt(
            receipt=receipt,
            scope=scope,
            fingerprint=fingerprint_of(scope, payload),
            response=response,
        )

    # ------------------------------------------------------------------
    # reviews / over-limit orders
    # ------------------------------------------------------------------
    def open_review(self, kind: str, details: dict) -> ReviewItem:
        item = ReviewItem(id=self.next_id("review"), kind=kind, details=details)
        self.reviews[item.id] = item
        return item

    def over_limit(self, cycle: Cycle, kind: str, reason: str, details: dict) -> OverLimitOrder:
        order = OverLimitOrder(
            id=self.next_id("over-limit"),
            cycle_id=cycle.id,
            kind=kind,
            reason=reason,
            details=details,
        )
        self.over_limits[order.id] = order
        cycle.blocked = True
        return order

    def find_open_review(self, kind: str, **match) -> Optional[ReviewItem]:
        for item in self.reviews.values():
            if item.kind == kind and item.status == PENDING:
                if all(item.details.get(k) == v for k, v in match.items()):
                    return item
        return None

    # ------------------------------------------------------------------
    # slot replay
    # ------------------------------------------------------------------
    def simulate_slot(self, slot_id: str) -> Tuple[dict, dict, List[dict]]:
        """Replay a slot's event history exactly.

        Returns ``(composition, breakdowns, anomalies)`` where composition
        maps workshop -> (volume, load); ``breakdowns`` maps withdrawal id ->
        attribution; anomalies describe withdrawals that could not be fully
        attributed because the corrected slot content was too small.
        """
        slot = self.slot(slot_id)
        composition: Alloc = {}
        breakdowns: Dict[str, Alloc] = {}
        anomalies: List[dict] = []
        events = []
        for cid in slot.contributions:
            c = self.contributions[cid]
            events.append((c.seq, 0, "contribution", c))
        for wid in slot.withdrawal_ids:
            w = self.withdrawals[wid]
            events.append((w.seq, 1, "withdrawal", w))
        events.sort(key=lambda e: (e[0], e[1]))

        for _, _, kind, event in events:
            if kind == "contribution":
                intake = self.intake(event.intake_id)
                add_alloc(composition, intake.workshop, intake.volume, intake.load)
                continue
            total_volume, total_load = alloc_total(composition)
            breakdown: Alloc = {}
            if total_volume > 0 and event.volume > 0:
                requested = event.volume
                if requested > total_volume:
                    anomalies.append(
                        {
                            "withdrawal_id": event.id,
                            "slot_id": slot_id,
                            "requested_volume": requested,
                            "available_volume": total_volume,
                            "unattributed_volume": requested - total_volume,
                        }
                    )
                    effective = total_volume
                else:
                    effective = requested
                ratio = effective / total_volume
                for workshop, (vol, ld) in composition.items():
                    part_volume = vol * ratio
                    part_load = ld * ratio
                    if part_volume != 0 or part_load != 0:
                        breakdown[workshop] = (part_volume, part_load)
            if event.volume > 0 and total_volume == 0:
                anomalies.append(
                    {
                        "withdrawal_id": event.id,
                        "slot_id": slot_id,
                        "requested_volume": event.volume,
                        "available_volume": ZERO,
                        "unattributed_volume": event.volume,
                    }
                )
            breakdowns[event.id] = breakdown
            sub_alloc(composition, breakdown)
            composition = {
                w: (v, l) for w, (v, l) in composition.items() if v != 0 or l != 0
            }
        return composition, breakdowns, anomalies

    def slot_composition(self, slot_id: str) -> Alloc:
        return self.simulate_slot(slot_id)[0]

    def slot_breakdown(self, withdrawal: SlotWithdrawal) -> Alloc:
        """Attribution frozen at the withdrawal's position in the history."""
        return copy_alloc(self.simulate_slot(withdrawal.slot_id)[1].get(withdrawal.id, {}))

    # ------------------------------------------------------------------
    # pool accounting
    # ------------------------------------------------------------------
    def entry_allocations(self, entry: PoolEntry, ignore_booking: bool = False) -> Alloc:
        """Effective attribution; frozen once the batch has been settled.

        ``ignore_booking=True`` gives the attribution that the current,
        corrected measurements would produce, which is what a settled-cycle
        difference report compares against the frozen booking.
        """
        if entry.booked is not None and not ignore_booking:
            return copy_alloc(entry.booked)
        if entry.kind == DIRECT:
            intake = self.intake(entry.intake_id)
            if intake.status not in (IN_POOL,):
                return {}
            return {intake.workshop: (intake.volume, intake.load)}
        withdrawal = self.withdrawals.get(entry.withdrawal_id)
        if withdrawal is None:
            return {}
        return self.slot_breakdown(withdrawal)

    def cycle_entries(self, cycle: Cycle) -> List[PoolEntry]:
        return [
            self.entries[eid]
            for eid in cycle.entry_ids
            if eid in self.entries
        ]

    def cycle_used(self, cycle: Cycle) -> Tuple[Fraction, Fraction]:
        volume = ZERO
        load = ZERO
        for entry in self.cycle_entries(cycle):
            allocation = self.entry_allocations(entry)
            entry.allocations = copy_alloc(allocation)
            v, l = alloc_total(allocation)
            volume += v
            load += l
        return volume, load

    def cycle_used_by_workshop(self, cycle: Cycle) -> Alloc:
        totals: Alloc = {}
        for entry in self.cycle_entries(cycle):
            for workshop, (vol, ld) in self.entry_allocations(entry).items():
                add_alloc(totals, workshop, vol, ld)
        return totals

    def active_reservations(self, cycle_id: Optional[str] = None) -> List[Reservation]:
        found = [
            r
            for r in self.reservations.values()
            if r.status == ACTIVE and (cycle_id is None or r.cycle_id == cycle_id)
        ]
        return sorted(found, key=lambda r: r.seq)

    def reserved_for_cycle(
        self, cycle: Cycle, ignore_reservation: Optional[str] = None
    ) -> Tuple[Fraction, Fraction]:
        volume = ZERO
        load = ZERO
        for reservation in self.active_reservations(cycle.id):
            if reservation.id == ignore_reservation:
                continue
            volume += reservation.volume
            load += reservation.load
        return volume, load

    def capacity_available(
        self, cycle: Cycle, ignore_reservation: Optional[str] = None
    ) -> Tuple[Fraction, Fraction]:
        used_volume, used_load = self.cycle_used(cycle)
        res_volume, res_load = self.reserved_for_cycle(cycle, ignore_reservation)
        return (
            cycle.volume_capacity - used_volume - res_volume,
            cycle.load_capacity - used_load - res_load,
        )

    def quota_used(self, workshop_id: str, month: str) -> Fraction:
        total = ZERO
        for cycle in self.cycles.values():
            if cycle.month != month:
                continue
            for entry in self.cycle_entries(cycle):
                total += self.entry_allocations(entry).get(workshop_id, (ZERO, ZERO))[1]
        return total

    def quota_reserved(
        self, workshop_id: str, month: str, ignore_reservation: Optional[str] = None
    ) -> Fraction:
        total = ZERO
        for reservation in self.reservations.values():
            if reservation.status != ACTIVE:
                continue
            if reservation.id == ignore_reservation:
                continue
            cycle = self.cycles.get(reservation.cycle_id)
            if cycle is None or cycle.month != month:
                continue
            total += reservation.allocations.get(workshop_id, (ZERO, ZERO))[1]
        return total

    def quota_available(
        self, workshop_id: str, month: str, ignore_reservation: Optional[str] = None
    ) -> Optional[Fraction]:
        limit = self.workshop(workshop_id).quota(month)
        if limit is None:
            return None
        return (
            limit
            - self.quota_used(workshop_id, month)
            - self.quota_reserved(workshop_id, month, ignore_reservation)
        )

    # ------------------------------------------------------------------
    # common validation used by several operations
    # ------------------------------------------------------------------
    def ensure_cycle_accepts_new_material(self, cycle: Cycle) -> None:
        if cycle.status != PLANNED:
            raise conflict(
                "cycle_not_planned",
                f"cycle {cycle.id} is {cycle.status}; new material may only enter a planned cycle",
            )
        if cycle.blocked:
            raise conflict(
                "cycle_blocked",
                f"cycle {cycle.id} has an over-limit order; no new material may enter",
            )

    def check_quota(
        self, cycle: Cycle, allocations: Alloc, ignore_reservation: Optional[str] = None
    ) -> Optional[dict]:
        """List every workshop whose monthly quota would be exceeded."""
        shortfalls = []
        for workshop_id, (_, load) in allocations.items():
            if load <= 0:
                continue
            available = self.quota_available(workshop_id, cycle.month, ignore_reservation)
            if available is not None and load > available:
                shortfalls.append(
                    {
                        "workshop": workshop_id,
                        "month": cycle.month,
                        "requested_load": load,
                        "available_load": available,
                        "short_by": load - available,
                    }
                )
        if shortfalls:
            return {
                "code": "quota_exceeded",
                "message": "monthly load quota would be exceeded",
                "shortfalls": shortfalls,
            }
        return None

    def ensure_quota(
        self, cycle: Cycle, allocations: Alloc, ignore_reservation: Optional[str] = None
    ) -> None:
        problem = self.check_quota(cycle, allocations, ignore_reservation)
        if problem:
            raise conflict(problem["code"], problem["message"], problem)

    def ensure_capacity(
        self,
        cycle: Cycle,
        volume: Fraction,
        load: Fraction,
        ignore_reservation: Optional[str] = None,
    ) -> None:
        available_volume, available_load = self.capacity_available(cycle, ignore_reservation)
        if volume > available_volume or load > available_load:
            raise conflict(
                "capacity_exceeded",
                f"cycle {cycle.id} has no room for this intake",
                {
                    "available_volume": available_volume,
                    "available_load": available_load,
                    "requested_volume": volume,
                    "requested_load": load,
                    "short_volume": max(ZERO, volume - available_volume),
                    "short_load": max(ZERO, load - available_load),
                },
            )
