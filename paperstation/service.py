"""Business operations and JSON-ready views on top of :class:`StationCore`."""

from __future__ import annotations

from fractions import Fraction
from typing import Dict, List, Optional, Tuple

from . import model
from .model import (
    ACTIVE, CANCELLED, CLOSED, CONSUMED, DIRECT, IN_POOL, IN_SLOT, OPENED,
    PENDING, PLANNED, RELEASED, SLOT_TRANSFER, VERIFIED, Correction, Cycle,
    Intake, PoolEntry, Reservation, ReviewItem, SlotContribution,
    SlotWithdrawal, conflict, invalid, not_found, utcnow,
)
from .station import (
    StationCore, add_alloc, alloc_total, copy_alloc, fingerprint_of,
)
from .finance import FinanceLedger
from .sludge import SludgeLedger
from .water import WaterLedger
from .rational import QuantityError, parse_quantity

ZERO = Fraction(0)
ONE = Fraction(1)


def alloc_view(alloc) -> List[dict]:
    return [
        {"workshop": workshop, "volume": volume, "load": load}
        for workshop, (volume, load) in sorted(alloc.items())
    ]


def _entry_cycles_by_month(core, month: str) -> List[Cycle]:
    return [c for c in core.cycles.values() if c.month == month]


class Station(StationCore, FinanceLedger, SludgeLedger, WaterLedger):
    # ------------------------------------------------------------------
    # view helpers
    # ------------------------------------------------------------------
    def intake_view(self, intake: Intake) -> dict:
        return {
            "id": intake.id,
            "workshop": intake.workshop,
            "declared": {"volume": intake.declared_volume, "load": intake.declared_load},
            "actual": (
                None
                if intake.actual_volume is None
                else {"volume": intake.actual_volume, "load": intake.actual_load}
            ),
            "effective": {"volume": intake.volume, "load": intake.load},
            "status": intake.status,
            "slot_id": intake.slot_id,
            "cycle_id": intake.cycle_id,
            "entry_id": intake.entry_id,
            "contribution_id": intake.contribution_id,
            "verified_at": intake.verified_at,
            "created": intake.created,
        }

    def workshop_view(self, workshop) -> dict:
        return {
            "id": workshop.id,
            "name": workshop.name,
            "quotas": dict(workshop.quotas),
            "created": workshop.created,
        }

    def cycle_view(self, cycle: Cycle) -> dict:
        used_volume, used_load = self.cycle_used(cycle)
        reserved_volume, reserved_load = self.reserved_for_cycle(cycle)
        return {
            "id": cycle.id,
            "month": cycle.month,
            "status": cycle.status,
            "volume_capacity": cycle.volume_capacity,
            "load_capacity": cycle.load_capacity,
            "used_volume": used_volume,
            "used_load": used_load,
            "reserved_volume": reserved_volume,
            "reserved_load": reserved_load,
            "remaining_volume": cycle.volume_capacity - used_volume - reserved_volume,
            "remaining_load": cycle.load_capacity - used_load - reserved_load,
            "blocked": cycle.blocked,
            "over_limit_ids": [
                o.id
                for o in self.over_limits.values()
                if o.cycle_id == cycle.id and not o.resolved
            ],
            "entry_count": len(cycle.entry_ids),
            "created": cycle.created,
            "opened_at": cycle.opened_at,
            "closed_at": cycle.closed_at,
        }

    def entry_view(self, entry: PoolEntry) -> dict:
        allocations = self.entry_allocations(entry)
        volume, load = alloc_total(allocations)
        view = {
            "id": entry.id,
            "cycle_id": entry.cycle_id,
            "kind": entry.kind,
            "intake_id": entry.intake_id,
            "slot_id": entry.slot_id,
            "withdrawal_id": entry.withdrawal_id,
            "settled": entry.booked is not None,
            "allocations": alloc_view(allocations),
            "volume": volume,
            "load": load,
            "created": entry.created,
        }
        if entry.booked is not None:
            view["booked_allocations"] = alloc_view(entry.booked)
        return view

    def withdrawal_view(self, withdrawal: SlotWithdrawal) -> dict:
        breakdown = self.slot_breakdown(withdrawal)
        volume, load = alloc_total(breakdown)
        return {
            "id": withdrawal.id,
            "slot_id": withdrawal.slot_id,
            "cycle_id": withdrawal.cycle_id,
            "entry_id": withdrawal.entry_id,
            "volume": withdrawal.volume,
            "attributed_volume": volume,
            "attributed_load": load,
            "breakdown": alloc_view(breakdown),
            "created": withdrawal.created,
        }

    def reservation_view(self, reservation: Reservation) -> dict:
        return {
            "id": reservation.id,
            "cycle_id": reservation.cycle_id,
            "slot_id": reservation.slot_id,
            "intake_id": reservation.intake_id,
            "kind": reservation.kind,
            "volume": reservation.volume,
            "load": reservation.load,
            "allocations": alloc_view(reservation.allocations),
            "status": reservation.status,
            "created": reservation.created,
            "received": reservation.received,
            "release_reason": reservation.release_reason,
            "consumed_entry_id": reservation.consumed_entry_id,
        }

    def slot_view(self, slot) -> dict:
        composition = self.slot_composition(slot.id)
        volume, load = alloc_total(composition)
        contributions = [
            self.intake_view(self.intake(self.contributions[cid].intake_id))
            for cid in slot.contributions
        ]
        withdrawals = [
            self.withdrawal_view(self.withdrawals[wid])
            for wid in slot.withdrawal_ids
        ]
        _, _, anomalies = self.simulate_slot(slot.id)
        return {
            "id": slot.id,
            "name": slot.name,
            "composition": alloc_view(composition),
            "volume": volume,
            "load": load,
            "contributions": contributions,
            "withdrawals": withdrawals,
            "anomalies": [
                {key: value for key, value in item.items()} for item in anomalies
            ],
        }

    def cycle_detail(self, cycle: Cycle) -> dict:
        view = self.cycle_view(cycle)
        view["entries"] = [
            self.entry_view(entry) for entry in self.cycle_entries(cycle)
        ]
        view["by_workshop"] = alloc_view(self.cycle_used_by_workshop(cycle))
        view["reservations"] = [
            self.reservation_view(r) for r in self.active_reservations(cycle.id)
        ]
        view["over_limits"] = [
            self.over_limit_view(order)
            for order in self.over_limits.values()
            if order.cycle_id == cycle.id and not order.resolved
        ]
        return view

    def over_limit_view(self, order) -> dict:
        return {
            "id": order.id,
            "cycle_id": order.cycle_id,
            "kind": order.kind,
            "reason": order.reason,
            "details": order.details,
            "resolved": order.resolved,
            "created": order.created,
        }

    def review_view(self, item: ReviewItem) -> dict:
        return {
            "id": item.id,
            "kind": item.kind,
            "status": item.status,
            "details": item.details,
            "resolution": item.resolution,
            "created": item.created,
            "resolved_at": item.resolved_at,
        }

    # ------------------------------------------------------------------
    # registration
    # ------------------------------------------------------------------
    def create_workshop(self, body: dict) -> dict:
        workshop_id = model._require_text(body, "id")
        name = model._require_text(body, "name")
        with self.lock:
            replay = self.lookup_receipt(body.get("receipt"), "workshop.create", body)
            if replay is not None:
                return replay
            if workshop_id in self.workshops:
                raise conflict("already_exists", f"workshop {workshop_id!r} already exists")
            workshop = model.Workshop(id=workshop_id, name=name)
            self.workshops[workshop_id] = workshop
            response = {"workshop": self.workshop_view(workshop)}
            self.remember_receipt(body.get("receipt"), "workshop.create", body, response)
            return response

    def set_quota(self, workshop_id: str, body: dict) -> dict:
        with self.lock:
            workshop = self.workshop(workshop_id)
            replay = self.lookup_receipt(
                body.get("receipt"), f"quota.set:{workshop_id}", body
            )
            if replay is not None:
                return replay
            month = model._month(body.get("month"))
            load_limit = model._q(body, "load_limit")
            workshop.quotas[month] = load_limit
            response = {
                "workshop": self.workshop_view(workshop),
                "month": month,
                "quota": self.quota_view(workshop_id, month),
            }
            self.remember_receipt(
                body.get("receipt"), f"quota.set:{workshop_id}", body, response
            )
            return response

    def create_cycle(self, body: dict) -> dict:
        cycle_id = model._require_text(body, "id")
        with self.lock:
            replay = self.lookup_receipt(body.get("receipt"), "cycle.create", body)
            if replay is not None:
                return replay
            if cycle_id in self.cycles:
                raise conflict("already_exists", f"cycle {cycle_id!r} already exists")
            month = model._month(body.get("month"))
            if month in self.bill_by_month:
                raise conflict(
                    "month_locked",
                    f"month {month} has an issued bill; its cycle range is locked "
                    "and no new cycle can be created",
                    {"month": month, "bill_id": self.bill_by_month[month]},
                )
            cycle = Cycle(
                id=cycle_id,
                month=month,
                volume_capacity=model._q(body, "volume_capacity"),
                load_capacity=model._q(body, "load_capacity"),
            )
            self.cycles[cycle_id] = cycle
            response = {"cycle": self.cycle_view(cycle)}
            self.remember_receipt(body.get("receipt"), "cycle.create", body, response)
            return response

    def resize_cycle(self, cycle_id: str, body: dict) -> dict:
        with self.lock:
            cycle = self.cycle(cycle_id)
            replay = self.lookup_receipt(
                body.get("receipt"), f"cycle.resize:{cycle_id}", body
            )
            if replay is not None:
                return replay
            if cycle.status == CLOSED:
                raise conflict("cycle_closed", "a closed cycle's capacity is final")
            if cycle.status == OPENED:
                raise conflict(
                    "cycle_opened",
                    "capacity cannot change after the cycle has opened",
                )
            volume_capacity = model._q(body, "volume_capacity", required=False)
            load_capacity = model._q(body, "load_capacity", required=False)
            if volume_capacity is None and load_capacity is None:
                raise invalid("supply volume_capacity and/or load_capacity")
            new_volume = (
                cycle.volume_capacity if volume_capacity is None else volume_capacity
            )
            new_load = cycle.load_capacity if load_capacity is None else load_capacity
            cycle.capacity_changed(new_volume, new_load)
            used_volume, used_load = self.cycle_used(cycle)
            over = []
            if used_volume > new_volume:
                over.append(
                    {"dimension": "volume", "over_by": used_volume - new_volume}
                )
            if used_load > new_load:
                over.append({"dimension": "load", "over_by": used_load - new_load})
            order = None
            if over:
                order = self.over_limit(
                    cycle,
                    "resize",
                    "capacity reduced below the amount already fed into the pool",
                    {
                        "cycle_id": cycle.id,
                        "used_volume": used_volume,
                        "used_load": used_load,
                        "volume_capacity": new_volume,
                        "load_capacity": new_load,
                        "violations": over,
                    },
                )
            else:
                self.clear_obsolete_over_limits(cycle)
            response = {
                "cycle": self.cycle_view(cycle),
                "over_limit": None if order is None else self.over_limit_view(order),
            }
            self.remember_receipt(
                body.get("receipt"), f"cycle.resize:{cycle_id}", body, response
            )
            return response

    def clear_obsolete_over_limits(self, cycle: Cycle) -> None:
        used_volume, used_load = self.cycle_used(cycle)
        for order in self.over_limits.values():
            if order.cycle_id != cycle.id or order.resolved:
                continue
            if used_volume <= cycle.volume_capacity and used_load <= cycle.load_capacity:
                order.resolved = True
                order.resolved_at = utcnow()
        if all(
            o.resolved
            for o in self.over_limits.values()
            if o.cycle_id == cycle.id
        ):
            cycle.blocked = False

    def open_cycle(self, cycle_id: str, body: dict) -> dict:
        with self.lock:
            cycle = self.cycle(cycle_id)
            replay = self.lookup_receipt(
                body.get("receipt"), f"cycle.open:{cycle_id}", body
            )
            if replay is not None:
                return replay
            if cycle.status != PLANNED:
                raise conflict("cycle_not_planned", f"cycle is {cycle.status}, not planned")
            if cycle.blocked:
                raise conflict(
                    "cycle_blocked",
                    "cycle is over capacity; resolve the over-limit order before opening",
                )
            pending_reservations = self.active_reservations(cycle.id)
            if pending_reservations:
                raise conflict(
                    "unfulfilled_reservations",
                    "the cycle still has active withdrawal reservations; fulfil or "
                    "release them explicitly before opening",
                    {
                        "reservations": [
                            self.reservation_view(r) for r in pending_reservations
                        ]
                    },
                )
            cycle.status = OPENED
            cycle.opened_at = utcnow()
            response = {"cycle": self.cycle_view(cycle)}
            self.remember_receipt(
                body.get("receipt"), f"cycle.open:{cycle_id}", body, response
            )
            return response

    def close_cycle(self, cycle_id: str, body: dict) -> dict:
        with self.lock:
            cycle = self.cycle(cycle_id)
            replay = self.lookup_receipt(
                body.get("receipt"), f"cycle.close:{cycle_id}", body
            )
            if replay is not None:
                return replay
            if cycle.status != OPENED:
                raise conflict("cycle_not_opened", f"cycle is {cycle.status}, not opened")
            for entry in self.cycle_entries(cycle):
                entry.booked = copy_alloc(self.entry_allocations(entry))
                entry.allocations = copy_alloc(entry.booked)
            cycle.status = CLOSED
            cycle.closed_at = utcnow()
            response = {
                "cycle": self.cycle_detail(cycle),
                "settled_entries": [
                    self.entry_view(entry) for entry in self.cycle_entries(cycle)
                ],
            }
            self.remember_receipt(
                body.get("receipt"), f"cycle.close:{cycle_id}", body, response
            )
            return response

    def quota_view(self, workshop_id: str, month: str) -> dict:
        workshop = self.workshop(workshop_id)
        limit = workshop.quota(month)
        used = self.quota_used(workshop_id, month)
        reserved = self.quota_reserved(workshop_id, month)
        return {
            "workshop": workshop_id,
            "month": month,
            "limit": limit,
            "used": used,
            "reserved": reserved,
            "available": None if limit is None else limit - used - reserved,
        }

    # ------------------------------------------------------------------
    # intake registration, verification and corrections
    # ------------------------------------------------------------------
    def _require_verified(self, intake: Intake) -> None:
        if not intake.verified:
            raise conflict(
                "intake_not_verified",
                f"intake {intake.id} has not been measured by the station yet",
            )

    def create_intake(self, body: dict) -> dict:
        workshop_id = model._require_text(body, "workshop")
        with self.lock:
            replay = self.lookup_receipt(body.get("receipt"), "intake.create", body)
            if replay is not None:
                return replay
            self.workshop(workshop_id)
            intake = Intake(
                id=self.next_id("intake"),
                workshop=workshop_id,
                month=None,
                declared_volume=model._q(body, "volume"),
                declared_load=model._q(body, "load"),
                receipt=body.get("receipt"),
            )
            self.intakes[intake.id] = intake
            response = {"intake": self.intake_view(intake)}
            self.remember_receipt(body.get("receipt"), "intake.create", body, response)
            return response

    def verify_intake(self, intake_id: str, body: dict) -> dict:
        with self.lock:
            intake = self.intake(intake_id)
            replay = self.lookup_receipt(
                body.get("receipt"), f"intake.verify:{intake_id}", body
            )
            if replay is not None:
                return replay
            if intake.verified:
                raise conflict(
                    "already_verified",
                    f"intake {intake.id} already has a confirmed measurement; "
                    "use a correction to change it",
                )
            actual_volume = model._q(body, "volume")
            actual_load = model._q(body, "load")
            intake.actual_volume = actual_volume
            intake.actual_load = actual_load
            intake.verified_at = utcnow()
            if intake.status == IN_SLOT:
                intake.status = IN_SLOT
            response = {"intake": self.intake_view(intake)}
            self.remember_receipt(
                body.get("receipt"), f"intake.verify:{intake_id}", body, response
            )
            return response

    def correct_intake(self, intake_id: str, body: dict) -> dict:
        with self.lock:
            intake = self.intake(intake_id)
            replay = self.lookup_receipt(
                body.get("receipt"), f"intake.correct:{intake_id}", body
            )
            if replay is not None:
                return replay
            mode = body.get("mode")
            if mode not in ("before_intake", "post_hoc"):
                raise invalid("mode must be 'before_intake' or 'post_hoc'")
            reason = model._require_text(body, "reason")
            new_volume = model._q(body, "volume")
            new_load = model._q(body, "load")
            if not intake.verified:
                raise conflict(
                    "intake_not_verified",
                    "a correction applies to a confirmed measurement only",
                )
            if intake.status == CANCELLED:
                raise conflict("intake_cancelled", f"intake {intake.id} was cancelled")
            old_volume, old_load = intake.volume, intake.load
            if old_volume == new_volume and old_load == new_load:
                raise conflict("no_change", "the corrected measurement is unchanged")

            if mode == "before_intake":
                return self._correct_before_intake(
                    intake, body, reason, new_volume, new_load
                )
            return self._correct_post_hoc(
                intake, body, reason, new_volume, new_load
            )

    def _correct_before_intake(self, intake, body, reason, new_volume, new_load) -> dict:
        """Administrative fix valid only before the load has entered a pool."""
        if intake.status != PENDING:
            raise conflict(
                "correction_after_intake",
                f"intake {intake.id} is already {intake.status}; a before-intake "
                "correction is no longer valid, use mode 'post_hoc'",
            )
        old_volume, old_load = intake.volume, intake.load
        intake.actual_volume = new_volume
        intake.actual_load = new_load
        correction = Correction(
            id=self.next_id("correction"),
            intake_id=intake.id,
            mode="before_intake",
            old_volume=old_volume,
            old_load=old_load,
            new_volume=new_volume,
            new_load=new_load,
            reason=reason,
            receipt=body.get("receipt"),
        )
        self.corrections[correction.id] = correction
        response = {
            "correction": self.correction_view(correction),
            "intake": self.intake_view(intake),
        }
        self.remember_receipt(
            body.get("receipt"), f"intake.correct:{intake.id}", body, response
        )
        return response

    def _correct_post_hoc(self, intake, body, reason, new_volume, new_load) -> dict:
        """Retroactive correction.

        Later slot withdrawals are re-attributed against the corrected
        composition.  Physically measured withdrawal volumes are untouched.
        Batches that were already settled keep their old booking and instead
        receive a per-workshop difference report.
        """
        old_volume, old_load = intake.volume, intake.load
        old_breakdowns = self.simulate_slot(intake.slot_id)[1] if intake.slot_id else {}
        old_direct = (
            {intake.workshop: (old_volume, old_load)} if intake.entry_id else {}
        )
        affected_cycles = self._cycles_touching_intake(intake)
        old_usage = {cycle.id: self.cycle_used(cycle) for cycle in affected_cycles}
        old_quota = {
            month: self.quota_used(intake.workshop, month)
            for month in sorted({c.month for c in affected_cycles})
        }

        intake.actual_volume = new_volume
        intake.actual_load = new_load

        new_breakdowns = self.simulate_slot(intake.slot_id)[1] if intake.slot_id else {}
        anomalies = self.simulate_slot(intake.slot_id)[2] if intake.slot_id else []
        correction = Correction(
            id=self.next_id("correction"),
            intake_id=intake.id,
            mode="post_hoc",
            old_volume=old_volume,
            old_load=old_load,
            new_volume=new_volume,
            new_load=new_load,
            reason=reason,
            receipt=body.get("receipt"),
        )

        recomputed: Dict[str, Tuple[dict, dict]] = {}   # entry -> (old, new)
        if intake.slot_id is not None:
            for withdrawal in self.withdrawals.values():
                if withdrawal.slot_id != intake.slot_id:
                    continue
                old_alloc = old_breakdowns.get(withdrawal.id, {})
                new_alloc = new_breakdowns.get(withdrawal.id, {})
                recomputed[withdrawal.entry_id] = (old_alloc, new_alloc)
                if old_alloc != new_alloc:
                    correction.replayed_withdrawals.append(withdrawal.id)
        if intake.entry_id:
            entry = self.entries.get(intake.entry_id)
            if entry is not None:
                new_alloc = (
                    {intake.workshop: (new_volume, new_load)}
                    if intake.status == IN_POOL
                    else {}
                )
                recomputed[entry.id] = (old_direct, new_alloc)
        for entry_id, (old_alloc, new_alloc) in recomputed.items():
            entry = self.entries.get(entry_id)
            if entry is None:
                continue
            if entry.booked is None:
                entry.allocations = copy_alloc(new_alloc)
                continue
            if old_alloc == new_alloc:
                continue
            differences = self._booking_differences(entry, new_alloc)
            if differences:
                correction.differences.append(
                    {
                        "entry_id": entry.id,
                        "cycle_id": entry.cycle_id,
                        "differences": differences,
                    }
                )

        for anomaly in anomalies:
            if not any(a == anomaly for a in correction.anomalies):
                correction.anomalies.append(anomaly)
        reservation_changes = self._refresh_reservations(intake, old_breakdowns, new_breakdowns)
        impacted = self._impact_after_correction(intake, affected_cycles, old_usage, old_quota)
        review = None
        if impacted or correction.differences or correction.anomalies:
            review = self.open_review(
                "correction_impact",
                {
                    "correction_id": correction.id,
                    "intake_id": intake.id,
                    "impacts": impacted,
                    "settled_entry_differences": correction.differences,
                    "unattributable_withdrawals": correction.anomalies,
                    "note": (
                        "retroactive correction changes pool usage, quota already reported, "
                        "or a settled batch's attribution"
                    ),
                },
            )
            correction.review_id = review.id
        self.corrections[correction.id] = correction
        # Finance: re-price impacted issued-bill lines inside the same
        # transaction so a correction and all its adjustments take effect
        # together (a duplicate receipt never reaches here, so no double
        # adjustments are possible).
        finance_adjustments = self.finance_adjustments_for_correction(
            correction, affected_cycles
        )
        correction.adjustment_ids = [adj.id for adj in finance_adjustments]
        response = {
            "correction": self.correction_view(correction),
            "intake": self.intake_view(intake),
            "review": None if review is None else self.review_view(review),
            "affected_cycles": [self.cycle_view(c) for c in affected_cycles],
            "updated_reservations": reservation_changes,
            "adjustments": [self.adjustment_view(adj) for adj in finance_adjustments],
        }
        self.remember_receipt(
            body.get("receipt"), f"intake.correct:{intake.id}", body, response
        )
        return response

    def _refresh_reservations(self, intake, old_breakdowns, new_breakdowns) -> List[dict]:
        """Keep active reservations consistent with a corrected composition.

        A reservation is a promise about a future withdrawal, so its
        attribution is re-derived; nothing is billed and nothing is dropped.
        """
        changes = []
        for reservation in list(self.reservations.values()):
            if reservation.status != ACTIVE:
                continue
            if reservation.kind == SLOT_TRANSFER:
                if reservation.slot_id != intake.slot_id:
                    continue
                new_alloc = self._project_slot_withdrawal(
                    self.slot(reservation.slot_id), reservation.volume
                )
            else:
                if reservation.intake_id != intake.id:
                    continue
                if intake.status != PENDING:
                    continue
                new_alloc = {intake.workshop: (intake.volume, intake.load)}
            if new_alloc == reservation.allocations:
                continue
            old_alloc = copy_alloc(reservation.allocations)
            reservation.allocations = copy_alloc(new_alloc)
            reservation.load = alloc_total(new_alloc)[1]
            if reservation.kind == DIRECT:
                reservation.volume = alloc_total(new_alloc)[0]
            changes.append(
                {
                    "reservation_id": reservation.id,
                    "old": alloc_view(old_alloc),
                    "new": alloc_view(new_alloc),
                    "note": "attribution of the planned withdrawal was re-derived",
                }
            )
            cycle = self.cycles.get(reservation.cycle_id)
            if cycle is None:
                continue
            if (
                new_alloc != old_alloc
                and self.check_quota(cycle, new_alloc, ignore_reservation=reservation.id)
            ):
                self.open_review(
                    "reservation_quota",
                    {
                        "reservation_id": reservation.id,
                        "workshop": intake.workshop,
                        "month": cycle.month,
                        "reason": "retroactive correction changed a planned withdrawal's load",
                    },
                )
        return changes

    def _cycles_touching_intake(self, intake) -> List[Cycle]:
        cycles = {}
        if intake.slot_id is not None:
            for withdrawal in self.withdrawals.values():
                if withdrawal.slot_id == intake.slot_id:
                    cycle = self.cycles.get(withdrawal.cycle_id)
                    if cycle is not None:
                        cycles[cycle.id] = cycle
        if intake.entry_id:
            entry = self.entries.get(intake.entry_id)
            if entry is not None:
                cycle = self.cycles.get(entry.cycle_id)
                if cycle is not None:
                    cycles[cycle.id] = cycle
        return list(cycles.values())

    def _booking_differences(self, entry, new_alloc) -> List[dict]:
        booked = entry.booked or {}
        workshops = sorted(set(booked) | set(new_alloc))
        result = []
        for workshop in workshops:
            old_volume, old_load = booked.get(workshop, (ZERO, ZERO))
            new_volume, new_load = new_alloc.get(workshop, (ZERO, ZERO))
            if old_volume == new_volume and old_load == new_load:
                continue
            result.append(
                {
                    "workshop": workshop,
                    "volume_difference": new_volume - old_volume,
                    "load_difference": new_load - old_load,
                    "booked_volume": old_volume,
                    "recomputed_volume": new_volume,
                    "booked_load": old_load,
                    "recomputed_load": new_load,
                }
            )
        return result

    def _impact_after_correction(self, intake, affected_cycles, old_usage, old_quota) -> List[dict]:
        impacts = []
        for cycle in affected_cycles:
            new_volume, new_load = self.cycle_used(cycle)
            old_volume, old_load = old_usage.get(cycle.id, (ZERO, ZERO))
            if new_volume == old_volume and new_load == old_load:
                continue
            detail = {
                "cycle_id": cycle.id,
                "month": cycle.month,
                "old_volume": old_volume,
                "new_volume": new_volume,
                "old_load": old_load,
                "new_load": new_load,
            }
            if new_volume > cycle.volume_capacity or new_load > cycle.load_capacity:
                order = self.over_limit(
                    cycle,
                    "correction",
                    "retroactive correction pushed the cycle beyond its capacity",
                    {
                        "cycle_id": cycle.id,
                        "used_volume": new_volume,
                        "used_load": new_load,
                        "volume_capacity": cycle.volume_capacity,
                        "load_capacity": cycle.load_capacity,
                    },
                )
                detail["over_limit_id"] = order.id
                detail["note"] = "cycle is over capacity and cannot accept new material"
            else:
                self.clear_obsolete_over_limits(cycle)
            impacts.append(detail)
        for month, old_value in old_quota.items():
            new_value = self.quota_used(intake.workshop, month)
            if new_value == old_value:
                continue
            limit = self.workshop(intake.workshop).quota(month)
            impacts.append(
                {
                    "workshop": intake.workshop,
                    "month": month,
                    "old_load": old_value,
                    "new_load": new_value,
                    "quota_limit": limit,
                    "over_limit": limit is not None and new_value > limit,
                }
            )
            workshop = self.workshop(intake.workshop)
            if limit is not None and new_value > limit:
                self.open_review(
                    "quota_overrun",
                    {
                        "workshop": intake.workshop,
                        "month": month,
                        "limit": limit,
                        "used": new_value,
                        "over_by": new_value - limit,
                        "source": "retroactive correction",
                    },
                )
        return impacts

    def correction_view(self, correction: Correction) -> dict:
        return {
            "id": correction.id,
            "intake_id": correction.intake_id,
            "mode": correction.mode,
            "old": {"volume": correction.old_volume, "load": correction.old_load},
            "new": {"volume": correction.new_volume, "load": correction.new_load},
            "reason": correction.reason,
            "replayed_withdrawals": list(correction.replayed_withdrawals),
            "settled_differences": correction.differences,
            "unattributable_withdrawals": correction.anomalies,
            "review_id": correction.review_id,
            "adjustment_ids": list(correction.adjustment_ids),
            "created": correction.created,
        }

    # ------------------------------------------------------------------
    # staging and pool entry
    # ------------------------------------------------------------------
    def stage_intake(self, intake_id: str, body: dict) -> dict:
        """Put a confirmed load into one of the two mixing slots."""
        with self.lock:
            intake = self.intake(intake_id)
            replay = self.lookup_receipt(
                body.get("receipt"), f"intake.stage:{intake_id}", body
            )
            if replay is not None:
                return replay
            if intake.status != PENDING:
                raise conflict(
                    "intake_not_pending", f"intake {intake.id} is {intake.status}"
                )
            self._require_verified(intake)
            slot_id = body.get("slot_id")
            if slot_id is None:
                if body.get("slot") is None:
                    raise invalid("slot_id is required")
                slot_id = f"slot-{body['slot']}"
            slot = self.slot(slot_id)
            if self._slot_has_active_reservation(slot.id):
                raise conflict(
                    "slot_reserved",
                    f"slot {slot.id} has a reserved withdrawal; contributions are frozen",
                )
            contribution = SlotContribution(
                id=self.next_id("contribution"),
                intake_id=intake.id,
                workshop=intake.workshop,
                seq=self.next_slot_seq(slot.id),
            )
            self.contributions[contribution.id] = contribution
            slot.contributions.append(contribution.id)
            intake.status = IN_SLOT
            intake.slot_id = slot.id
            intake.contribution_id = contribution.id
            response = {
                "intake": self.intake_view(intake),
                "slot": self.slot_view(slot),
            }
            self.remember_receipt(
                body.get("receipt"), f"intake.stage:{intake_id}", body, response
            )
            return response

    def feed_intake(self, intake_id: str, body: dict) -> dict:
        """Feed a confirmed load straight into a planned cycle's pool."""
        with self.lock:
            intake = self.intake(intake_id)
            replay = self.lookup_receipt(
                body.get("receipt"), f"intake.feed:{intake_id}", body
            )
            if replay is not None:
                return replay
            if intake.status != PENDING:
                raise conflict(
                    "intake_not_pending", f"intake {intake.id} is {intake.status}"
                )
            self._require_verified(intake)
            cycle_id = model._require_text(body, "cycle_id")
            cycle = self.cycle(cycle_id)
            self.ensure_cycle_accepts_new_material(cycle)
            allocations = {intake.workshop: (intake.volume, intake.load)}
            self.ensure_capacity(cycle, intake.volume, intake.load)
            self.ensure_quota(cycle, allocations)
            entry = self._record_entry(
                cycle=cycle,
                kind=DIRECT,
                allocations=allocations,
                intake=intake,
            )
            response = {
                "intake": self.intake_view(intake),
                "entry": self.entry_view(entry),
                "cycle": self.cycle_view(cycle),
            }
            self.remember_receipt(
                body.get("receipt"), f"intake.feed:{intake_id}", body, response
            )
            return response

    def _record_entry(
        self,
        *,
        cycle: Cycle,
        kind: str,
        allocations,
        intake: Optional[Intake] = None,
        withdrawal: Optional[SlotWithdrawal] = None,
        reservation: Optional[Reservation] = None,
    ) -> PoolEntry:
        volume, load = alloc_total(allocations)
        if cycle.blocked:
            raise conflict(
                "cycle_blocked", f"cycle {cycle.id} cannot accept new material"
            )
        entry = PoolEntry(
            id=self.next_id("entry"),
            cycle_id=cycle.id,
            kind=kind,
            intake_id=None if intake is None else intake.id,
            slot_id=None if withdrawal is None else withdrawal.slot_id,
            withdrawal_id=None if withdrawal is None else withdrawal.id,
            allocations=copy_alloc(allocations),
        )
        self.entries[entry.id] = entry
        cycle.entry_ids.append(entry.id)
        if intake is not None:
            intake.status = IN_POOL
            intake.cycle_id = cycle.id
            intake.entry_id = entry.id
            intake.month = cycle.month
        if withdrawal is not None:
            withdrawal.entry_id = entry.id
        if reservation is not None:
            reservation.status = CONSUMED
            reservation.consumed_entry_id = entry.id
            reservation.received = utcnow()
            reservation.remaining = None
        return entry

    def _slot_has_active_reservation(self, slot_id: str) -> Optional[Reservation]:
        for reservation in self.reservations.values():
            if (
                reservation.status == ACTIVE
                and reservation.kind == SLOT_TRANSFER
                and reservation.slot_id == slot_id
            ):
                return reservation
        return None

    def reservation_precheck(self, cycle_id: str) -> dict:
        """Everything a caller needs before committing a withdrawal."""
        with self.lock:
            cycle = self.cycle(cycle_id)
            available_volume, available_load = self.capacity_available(cycle)
            slots = {}
            for slot in self.slots.values():
                composition = self.slot_composition(slot.id)
                volume, load = alloc_total(composition)
                slots[slot.id] = {
                    "volume": volume,
                    "load": load,
                    "composition": alloc_view(composition),
                    "frozen_by_reservation": (
                        None
                        if self._slot_has_active_reservation(slot.id) is None
                        else self._slot_has_active_reservation(slot.id).id
                    ),
                }
            quotas = {
                workshop_id: self.quota_view(workshop_id, cycle.month)
                for workshop_id in self.workshops
            }
            return {
                "cycle": self.cycle_view(cycle),
                "capacity": {
                    "available_volume": available_volume,
                    "available_load": available_load,
                },
                "slots": slots,
                "quotas": quotas,
                "active_reservations": [
                    self.reservation_view(r) for r in self.active_reservations(cycle.id)
                ],
            }

    # ------------------------------------------------------------------
    # reservations (planning a withdrawal) and physical withdrawals
    # ------------------------------------------------------------------
    def plan_view(self, cycle: Cycle, volume: Fraction, allocations, slot_id=None) -> dict:
        """Pure preview: what a withdrawal would take and what would remain."""
        vol_total, load_total = alloc_total(allocations)
        available_volume, available_load = self.capacity_available(cycle)
        quota_shortfalls = []
        for workshop_id, (_, load) in allocations.items():
            available = self.quota_available(workshop_id, cycle.month)
            if available is not None and load > available:
                quota_shortfalls.append(
                    {
                        "workshop": workshop_id,
                        "available_load": available,
                        "required_load": load,
                        "short_by": load - available,
                    }
                )
        return {
            "cycle_id": cycle.id,
            "slot_id": slot_id,
            "volume": vol_total,
            "load": load_total,
            "allocations": alloc_view(allocations),
            "capacity": {
                "available_volume": available_volume,
                "available_load": available_load,
                "remaining_volume_after": available_volume - vol_total,
                "remaining_load_after": available_load - load_total,
                "fits": vol_total <= available_volume and load_total <= available_load,
            },
            "quota": {"fits": not quota_shortfalls, "shortfalls": quota_shortfalls},
            "acceptable": (
                vol_total <= available_volume
                and load_total <= available_load
                and not quota_shortfalls
                and not cycle.blocked
                and cycle.status == PLANNED
            ),
        }

    def preview_plan(self, cycle_id: str, body: dict) -> dict:
        with self.lock:
            cycle = self.cycle(cycle_id)
            mode = body.get("kind", "slot_transfer")
            if mode == "slot_transfer":
                slot_id = body.get("slot_id") or (
                    None if body.get("slot") is None else f"slot-{body['slot']}"
                )
                if slot_id is None:
                    raise invalid("slot_id is required for a slot withdrawal plan")
                slot = self.slot(slot_id)
                volume = model._q(body, "volume")
                projection = self._project_slot_withdrawal(slot, volume)
                return {
                    "plan": self.plan_view(
                        cycle, volume, projection, slot_id=slot.id
                    ),
                    "slot": {
                        "id": slot.id,
                        "volume": alloc_total(self.slot_composition(slot.id))[0],
                    },
                }
            if mode == "direct":
                intake_id = model._require_text(body, "intake_id")
                intake = self.intake(intake_id)
                if intake.status != PENDING:
                    raise conflict(
                        "intake_not_pending", f"intake {intake.id} is {intake.status}"
                    )
                allocations = {intake.workshop: (intake.volume, intake.load)}
                return {"plan": self.plan_view(cycle, intake.volume, allocations)}
            raise invalid("kind must be 'direct' or 'slot_transfer'")

    def _project_slot_withdrawal(self, slot, volume: Fraction):
        composition = self.slot_composition(slot.id)
        total_volume, _ = alloc_total(composition)
        if volume > total_volume:
            raise conflict(
                "slot_insufficient",
                f"slot {slot.id} holds only {total_volume} of volume",
                {"slot_id": slot.id, "available_volume": total_volume, "requested": volume},
            )
        if total_volume == 0:
            raise conflict("slot_empty", f"slot {slot.id} is empty")
        ratio = volume / total_volume
        return {
            workshop: (vol * ratio, ld * ratio)
            for workshop, (vol, ld) in composition.items()
            if vol * ratio != 0 or ld * ratio != 0
        }

    def create_reservation(self, cycle_id: str, body: dict) -> dict:
        with self.lock:
            cycle = self.cycle(cycle_id)
            replay = self.lookup_receipt(
                body.get("receipt"), f"cycle.reserve:{cycle_id}", body
            )
            if replay is not None:
                return replay
            self.ensure_cycle_accepts_new_material(cycle)
            kind = body.get("kind", "slot_transfer")
            slot_id = None
            intake = None
            if kind == "slot_transfer":
                slot_id = body.get("slot_id") or (
                    None if body.get("slot") is None else f"slot-{body['slot']}"
                )
                if slot_id is None:
                    raise invalid("slot_id is required for a slot withdrawal")
                slot = self.slot(slot_id)
                volume = model._q(body, "volume", positive=True)
                if self._slot_has_active_reservation(slot.id) is not None:
                    raise conflict(
                        "slot_has_reservation",
                        f"slot {slot.id} already has an active withdrawal reservation",
                    )
                allocations = self._project_slot_withdrawal(slot, volume)
            elif kind == "direct":
                intake_id = model._require_text(body, "intake_id")
                intake = self.intake(intake_id)
                if intake.status != PENDING:
                    raise conflict(
                        "intake_not_pending", f"intake {intake.id} is {intake.status}"
                    )
                self._require_verified(intake)
                allocations = {intake.workshop: (intake.volume, intake.load)}
                volume = intake.volume
            else:
                raise invalid("kind must be 'direct' or 'slot_transfer'")
            load = alloc_total(allocations)[1]
            self.ensure_capacity(cycle, volume, load)
            self.ensure_quota(cycle, allocations)
            reservation = Reservation(
                id=self.next_id("reservation"),
                cycle_id=cycle.id,
                kind=kind,
                allocations=copy_alloc(allocations),
                volume=volume,
                load=load,
                slot_id=slot_id,
                intake_id=None if intake is None else intake.id,
                seq=self.next_reservation_seq(),
            )
            self.reservations[reservation.id] = reservation
            response = {
                "reservation": self.reservation_view(reservation),
                "cycle": self.cycle_view(cycle),
            }
            self.remember_receipt(
                body.get("receipt"), f"cycle.reserve:{cycle_id}", body, response
            )
            return response

    def release_reservation(self, reservation_id: str, body: dict) -> dict:
        with self.lock:
            reservation = self.reservation(reservation_id)
            replay = self.lookup_receipt(
                body.get("receipt"), f"reservation.release:{reservation_id}", body
            )
            if replay is not None:
                return replay
            if reservation.status != ACTIVE:
                raise conflict(
                    "reservation_not_active", f"reservation is {reservation.status}"
                )
            reservation.status = RELEASED
            reservation.released_at = utcnow()
            reservation.release_reason = body.get("reason") or "released_by_station"
            response = {"reservation": self.reservation_view(reservation)}
            self.remember_receipt(
                body.get("receipt"),
                f"reservation.release:{reservation_id}",
                body,
                response,
            )
            return response

    def withdraw_slot(self, body: dict) -> dict:
        """Register the physical transfer of a measured volume out of a slot."""
        with self.lock:
            replay = self.lookup_receipt(body.get("receipt"), "slot.withdraw", body)
            if replay is not None:
                return replay
            slot_id = body.get("slot_id") or (
                None if body.get("slot") is None else f"slot-{body['slot']}"
            )
            if slot_id is None:
                raise invalid("slot_id is required")
            slot = self.slot(slot_id)
            cycle = self.cycle(model._require_text(body, "cycle_id"))
            self.ensure_cycle_accepts_new_material(cycle)
            volume = model._q(body, "volume", positive=True)
            reserved = None
            reservation_id = body.get("reservation_id")
            if reservation_id is not None:
                reserved = self.reservation(reservation_id)
                if reserved.status != ACTIVE:
                    raise conflict(
                        "reservation_not_active",
                        f"reservation {reserved.id} is {reserved.status}",
                    )
                if reserved.kind != SLOT_TRANSFER or reserved.slot_id != slot.id:
                    raise conflict(
                        "reservation_mismatch",
                        f"reservation {reserved.id} does not cover a withdrawal "
                        f"from slot {slot.id}",
                    )
            else:
                reserved = next(
                    (
                        r
                        for r in self.active_reservations(cycle.id)
                        if r.kind == SLOT_TRANSFER and r.slot_id == slot.id
                    ),
                    None,
                )
            allocations = self._project_slot_withdrawal(slot, volume)
            load = alloc_total(allocations)[1]
            ignore = None if reserved is None else reserved.id
            self.ensure_capacity(cycle, volume, load, ignore_reservation=ignore)
            self.ensure_quota(cycle, allocations, ignore_reservation=ignore)
            withdrawal = SlotWithdrawal(
                id=self.next_id("withdrawal"),
                slot_id=slot.id,
                volume=volume,
                cycle_id=cycle.id,
                entry_id="",
                seq=self.next_slot_seq(slot.id),
                receipt=body.get("receipt"),
            )
            self.withdrawals[withdrawal.id] = withdrawal
            slot.withdrawal_ids.append(withdrawal.id)
            entry = self._record_entry(
                cycle=cycle,
                kind=SLOT_TRANSFER,
                allocations=allocations,
                withdrawal=withdrawal,
                reservation=reserved,
            )
            withdrawal.entry_id = entry.id
            withdrawal.breakdown = copy_alloc(allocations)
            response = {
                "withdrawal": self.withdrawal_view(withdrawal),
                "entry": self.entry_view(entry),
                "cycle": self.cycle_view(cycle),
                "slot": self.slot_view(slot),
                "reservation": None if reserved is None else self.reservation_view(reserved),
            }
            self.remember_receipt(body.get("receipt"), "slot.withdraw", body, response)
            return response

    def feed_reservation(self, reservation_id: str, body: dict) -> dict:
        with self.lock:
            reservation = self.reservation(reservation_id)
            replay = self.lookup_receipt(
                body.get("receipt"), f"reservation.feed:{reservation_id}", body
            )
            if replay is not None:
                return replay
            if reservation.status != ACTIVE:
                raise conflict(
                    "reservation_not_active", f"reservation is {reservation.status}"
                )
            if reservation.kind != DIRECT:
                raise conflict(
                    "reservation_not_direct",
                    "only a direct-feed reservation can be fed this way",
                )
            cycle = self.cycle(reservation.cycle_id)
            self.ensure_cycle_accepts_new_material(cycle)
            intake = self.intake(reservation.intake_id)
            if intake.status != PENDING:
                raise conflict(
                    "intake_not_pending", f"intake {intake.id} is {intake.status}"
                )
            allocations = {intake.workshop: (intake.volume, intake.load)}
            self.ensure_capacity(
                cycle,
                intake.volume,
                intake.load,
                ignore_reservation=reservation.id,
            )
            self.ensure_quota(
                cycle, allocations, ignore_reservation=reservation.id
            )
            entry = self._record_entry(
                cycle=cycle,
                kind=DIRECT,
                allocations=allocations,
                intake=intake,
                reservation=reservation,
            )
            response = {
                "intake": self.intake_view(intake),
                "entry": self.entry_view(entry),
                "cycle": self.cycle_view(cycle),
                "reservation": self.reservation_view(reservation),
            }
            self.remember_receipt(
                body.get("receipt"), f"reservation.feed:{reservation_id}", body, response
            )
            return response

    # ------------------------------------------------------------------
    # reports
    # ------------------------------------------------------------------
    def workshop_report(self, workshop_id: str, month: Optional[str]) -> dict:
        workshop = self.workshop(workshop_id)
        months = sorted(workshop.quotas) if month is None else [month]
        quotas = [self.quota_view(workshop_id, m) for m in months]
        deliveries = []
        for intake in self.intakes.values():
            if intake.workshop != workshop_id:
                continue
            if month is not None and intake.month is not None and intake.month != month:
                continue
            deliveries.append(
                {
                    "intake_id": intake.id,
                    "status": intake.status,
                    "volume": intake.volume,
                    "load": intake.load,
                    "cycle_id": intake.cycle_id,
                }
            )
        return {
            "workshop": self.workshop_view(workshop),
            "quotas": quotas,
            "deliveries": sorted(deliveries, key=lambda d: d["intake_id"]),
        }

    def slot_report(self, slot_id: str) -> dict:
        return self.slot_view(self.slot(slot_id))

    def cycle_report(self, cycle_id: str) -> dict:
        cycle = self.cycle(cycle_id)
        detail = self.cycle_detail(cycle)
        detail["warnings"] = self.cycle_warnings(cycle)
        return detail

    def cycle_warnings(self, cycle: Cycle) -> List[dict]:
        warnings = []
        used_volume, used_load = self.cycle_used(cycle)
        if used_volume > cycle.volume_capacity:
            warnings.append(
                {
                    "code": "volume_over_capacity",
                    "over_by": used_volume - cycle.volume_capacity,
                }
            )
        if used_load > cycle.load_capacity:
            warnings.append(
                {"code": "load_over_capacity", "over_by": used_load - cycle.load_capacity}
            )
        if cycle.blocked:
            warnings.append({"code": "blocked", "message": "no new material may enter"})
        quotas = {}
        by_workshop = self.cycle_used_by_workshop(cycle)
        for workshop_id, (_, load) in by_workshop.items():
            limit = self.workshop(workshop_id).quota(cycle.month)
            if limit is not None and self.quota_used(workshop_id, cycle.month) > limit:
                quotas[workshop_id] = {
                    "limit": limit,
                    "used": self.quota_used(workshop_id, cycle.month),
                }
        if quotas:
            warnings.append({"code": "quota_overrun", "workshops": quotas})
        return warnings

    def compliance_report(self, month: Optional[str]) -> dict:
        if month is not None:
            month = model._month(month)
        over_limit_cycles = []
        quota_overruns = []
        for cycle in self.cycles.values():
            if month is not None and cycle.month != month:
                continue
            used_volume, used_load = self.cycle_used(cycle)
            if (
                used_volume > cycle.volume_capacity
                or used_load > cycle.load_capacity
                or cycle.blocked
            ):
                over_limit_cycles.append(self.cycle_view(cycle))
        for workshop in self.workshops.values():
            months = [month] if month is not None else sorted(workshop.quotas)
            for m in months:
                limit = workshop.quota(m)
                if limit is None:
                    continue
                used = self.quota_used(workshop.id, m)
                if used > limit:
                    quota_overruns.append(
                        {
                            "workshop": workshop.id,
                            "month": m,
                            "limit": limit,
                            "used": used,
                            "over_by": used - limit,
                        }
                    )
        return {
            "month": month,
            "over_limit_cycles": over_limit_cycles,
            "quota_overruns": quota_overruns,
            "pending_reviews": [
                self.review_view(item)
                for item in self.reviews.values()
                if item.status == PENDING
            ],
            "open_over_limit_orders": [
                self.over_limit_view(order)
                for order in self.over_limits.values()
                if not order.resolved
            ],
        }

    def list_reviews(self, status: Optional[str]) -> dict:
        allowed = (PENDING, "resolved")
        if status is not None and status not in allowed:
            raise invalid("status must be 'pending' or 'resolved'")
        items = [
            self.review_view(item)
            for item in self.reviews.values()
            if status is None or item.status == status
        ]
        return {"reviews": sorted(items, key=lambda r: r["id"])}

    def resolve_review(self, review_id: str, body: dict) -> dict:
        with self.lock:
            item = self.reviews.get(review_id)
            if item is None:
                raise not_found("review", review_id)
            replay = self.lookup_receipt(
                body.get("receipt"), f"review.resolve:{review_id}", body
            )
            if replay is not None:
                return replay
            if item.status != PENDING:
                raise conflict("already_resolved", f"review {review_id} is already resolved")
            resolution = model._require_text(body, "resolution")
            item.status = "resolved"
            item.resolution = resolution
            item.resolved_at = utcnow()
            response = {"review": self.review_view(item)}
            self.remember_receipt(
                body.get("receipt"), f"review.resolve:{review_id}", body, response
            )
            return response

    def list_over_limits(self, cycle_id: Optional[str]) -> dict:
        orders = [
            self.over_limit_view(order)
            for order in self.over_limits.values()
            if not order.resolved and (cycle_id is None or order.cycle_id == cycle_id)
        ]
        return {"over_limits": sorted(orders, key=lambda o: o["id"])}

    # ------------------------------------------------------------------
    # single-object reads
    # ------------------------------------------------------------------
    def get_intake(self, intake_id: str) -> dict:
        with self.lock:
            return {"intake": self.intake_view(self.intake(intake_id))}

    def get_entry(self, entry_id: str) -> dict:
        with self.lock:
            return {"entry": self.entry_view(self.cycle_entry(entry_id))}

    def get_reservation(self, reservation_id: str) -> dict:
        with self.lock:
            return {"reservation": self.reservation_view(self.reservation(reservation_id))}
