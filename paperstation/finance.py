"""Finance ledger: monthly tariffs, bills, correction adjustments and bank flows.

The module is a mixin on :class:`paperstation.service.Station` so every
operation runs under the station's single re-entrant lock together with the
metering operations.  Design points:

* Money is booked in **integer fen (cents)**.  Tariff unit prices are exact
  :class:`Fraction` fen per unit of attributed load; tier charges are summed
  exactly and the per-workshop monthly total is rounded half-up to whole fen
  exactly once (四舍五入到整数分).
* A bill snapshots the tariff, the closed-cycle range and the pool evidence
  used at issuance.  Later metering corrections never rewrite the bill; they
  produce signed :class:`Adjustment` documents instead.
* Bank serial numbers are the idempotency keys of the simulated bank.  A
  repeated serial with identical content is replayed, a conflicting one is
  rejected, and a reversal may arrive before its payment.
* Payment-to-bill application is a *derived* relationship: it is recomputed
  from the current valid amounts, so issuing a bill, posting an adjustment or
  a reversal automatically re-determines the offsets without ever rewriting
  the original bank transaction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Dict, List, Optional, Tuple

from . import model
from .model import (
    CLOSED,
    conflict,
    invalid,
    not_found,
    utcnow,
)
from .station import fingerprint_of
from .rational import QuantityError, parse_nonnegative, parse_positive

ZERO = Fraction(0)


# ---------------------------------------------------------------------------
# money helpers
# ---------------------------------------------------------------------------
def round_half_up(value: Fraction) -> int:
    """Round an exact (possibly fractional) fen amount to whole fen.

    四舍五入, applied to the magnitude so negative amounts round symmetrically.
    """
    sign = -1 if value < 0 else 1
    return sign * int(abs(value) + Fraction(1, 2))


def yuan_str(cents: int) -> str:
    """Render integer fen as a fixed two-place yuan string."""
    sign = "-" if cents < 0 else ""
    amount = abs(cents)
    return f"{sign}{amount // 100}.{amount % 100:02d}"


def money(cents: int) -> dict:
    return {"cents": cents, "yuan": yuan_str(cents)}


def positive_int_cents(body: dict, key: str) -> int:
    value = body.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise invalid(f"{key} must be a positive integer amount in fen (cents)")
    return value


# ---------------------------------------------------------------------------
# finance dataclasses
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class TariffSnapshot:
    """Locked tiered rate used by a bill."""

    threshold: Fraction
    in_rate: Fraction
    over_rate: Fraction


@dataclass
class Tariff:
    month: str
    threshold: Fraction
    in_rate: Fraction
    over_rate: Fraction
    updated: str = field(default_factory=utcnow)

    def snapshot(self) -> TariffSnapshot:
        return TariffSnapshot(self.threshold, self.in_rate, self.over_rate)


@dataclass
class BillLine:
    workshop: str
    billable_load: Fraction
    in_load: Fraction
    over_load: Fraction
    in_charge: Fraction            # exact fen, within the threshold
    over_charge: Fraction          # exact fen, beyond the threshold
    total_charge: Fraction         # exact fen, sum of the two tiers
    amount_cents: int              # rounded total, the booked receivable
    details: List[dict] = field(default_factory=list)


@dataclass
class Bill:
    id: str
    month: str
    tariff: TariffSnapshot
    cycle_ids: List[str]
    lines: Dict[str, BillLine]
    status: str = "issued"
    created: str = field(default_factory=utcnow)
    receipt: Optional[str] = None


@dataclass
class Adjustment:
    """A signed correction of one workshop line on an issued bill."""

    id: str
    bill_id: str
    month: str
    workshop: str
    correction_id: str
    reason: str
    previous_total_cents: int
    new_total_cents: int
    delta_cents: int
    created: str = field(default_factory=utcnow)
    receipt: Optional[str] = None


PAYMENT_ACTIVE = "active"
PAYMENT_REVERSED = "reversed"


@dataclass
class Payment:
    """An incoming workshop remittance, identified by its bank serial."""

    id: str
    bank_serial: str
    workshop: str
    amount_cents: int
    seq: int
    scope_month: Optional[str] = None   # None -> general purpose remittance
    status: str = PAYMENT_ACTIVE
    reversal_id: Optional[str] = None
    created: str = field(default_factory=utcnow)
    receipt: Optional[str] = None


@dataclass
class Reversal:
    """A full bank reversal of one payment; it may arrive first."""

    id: str
    bank_serial: str
    payment_serial: str
    amount_cents: Optional[int]
    payment_id: Optional[str]
    created: str = field(default_factory=utcnow)
    receipt: Optional[str] = None


@dataclass
class BankTxn:
    """Bank-serial registry entry providing replay/conflict semantics."""

    serial: str
    kind: str                  # payment | reversal
    fingerprint: str
    ref_id: str
    created: str = field(default_factory=utcnow)


# ---------------------------------------------------------------------------
# mixin
# ---------------------------------------------------------------------------
class FinanceLedger:
    # containers are created in StationCore.__init__; declare types here only.
    tariffs: Dict[str, Tariff]
    bills: Dict[str, Bill]
    bill_by_month: Dict[str, str]
    adjustments: Dict[str, Adjustment]
    payments: Dict[str, Payment]
    payment_by_serial: Dict[str, str]
    reversals: Dict[str, Reversal]
    reversal_by_serial: Dict[str, str]
    pending_reversals: Dict[str, str]      # payment serial -> reversal id
    bank_txns: Dict[str, BankTxn]
    _payment_seq: int

    # ------------------------------------------------------------------
    # tariffs
    # ------------------------------------------------------------------
    def set_tariff(self, body: dict) -> dict:
        with self.lock:
            month = model._month(body.get("month"))
            replay = self.lookup_receipt(body.get("receipt"), f"tariff.set:{month}", body)
            if replay is not None:
                return replay
            try:
                threshold = parse_nonnegative(body.get("threshold"), "threshold")
                in_rate = parse_positive(body.get("in_rate"), "in_rate")
                over_rate = parse_positive(body.get("over_rate"), "over_rate")
            except QuantityError as exc:
                raise invalid(str(exc)) from exc
            if month in self.bill_by_month:
                raise conflict(
                    "tariff_locked",
                    f"the tariff of {month} is locked by bill "
                    f"{self.bill_by_month[month]} and cannot change",
                )
            tariff = Tariff(month, threshold, in_rate, over_rate)
            self.tariffs[month] = tariff
            response = {"tariff": self.tariff_view(tariff)}
            self.remember_receipt(body.get("receipt"), f"tariff.set:{month}", body, response)
            return response

    def tariff_view(self, tariff: Tariff) -> dict:
        return {
            "month": tariff.month,
            "threshold": tariff.threshold,
            "in_rate": tariff.in_rate,
            "over_rate": tariff.over_rate,
            "locked": tariff.month in self.bill_by_month,
            "updated": tariff.updated,
        }

    def list_tariffs(self, month: Optional[str]) -> dict:
        with self.lock:
            if month is not None:
                month = model._month(month)
                tariff = self.tariffs.get(month)
                return {"tariffs": [] if tariff is None else [self.tariff_view(tariff)]}
            return {
                "tariffs": [
                    self.tariff_view(self.tariffs[m]) for m in sorted(self.tariffs)
                ]
            }

    # ------------------------------------------------------------------
    # billing
    # ------------------------------------------------------------------
    def _price(self, load: Fraction, tariff: TariffSnapshot) -> dict:
        in_load = min(load, tariff.threshold)
        over_load = load - in_load
        in_charge = in_load * tariff.in_rate
        over_charge = over_load * tariff.over_rate
        total = in_charge + over_charge
        return {
            "in_load": in_load,
            "over_load": over_load,
            "in_charge": in_charge,
            "over_charge": over_charge,
            "total_charge": total,
            "amount_cents": round_half_up(total),
        }

    def _month_cycles(self, month: str, cycle_ids: Optional[List[str]] = None):
        if cycle_ids is not None:
            return [self.cycles[cid] for cid in cycle_ids if cid in self.cycles]
        return [c for c in self.cycles.values() if c.month == month]

    def _month_workshop_loads(
        self, month: str, cycle_ids: Optional[List[str]] = None
    ) -> Tuple[Dict[str, Fraction], List[dict]]:
        """Latest verified attributed pool load, per workshop, with evidence.

        Booked (frozen) attributions are deliberately ignored: billing always
        uses the attribution produced by the currently verified measurements.
        Load that never reached the pool or cannot be attributed has no entry
        and is therefore never charged.
        """
        totals: Dict[str, Fraction] = {}
        details: List[dict] = []
        for cycle in self._month_cycles(month, cycle_ids):
            for entry in self.cycle_entries(cycle):
                allocations = self.entry_allocations(entry, ignore_booking=True)
                for workshop, (volume, load) in sorted(allocations.items()):
                    if volume == 0 and load == 0:
                        continue
                    totals[workshop] = totals.get(workshop, ZERO) + load
                    details.append(
                        {
                            "workshop": workshop,
                            "entry_id": entry.id,
                            "cycle_id": cycle.id,
                            "kind": entry.kind,
                            "intake_id": entry.intake_id,
                            "slot_id": entry.slot_id,
                            "withdrawal_id": entry.withdrawal_id,
                            "volume": volume,
                            "load": load,
                        }
                    )
        details.sort(key=lambda d: (d["entry_id"], d["workshop"]))
        return totals, details

    def issue_bill(self, body: dict) -> dict:
        with self.lock:
            month = model._month(body.get("month"))
            replay = self.lookup_receipt(body.get("receipt"), f"bill.issue:{month}", body)
            if replay is not None:
                return replay
            existing = self.bill_by_month.get(month)
            if existing is not None:
                # Re-sending an issue request always retrieves the original.
                bill = self.bills[existing]
                return {"bill": self.bill_view(bill), "reissued": True}
            tariff = self.tariffs.get(month)
            if tariff is None:
                raise conflict(
                    "tariff_missing",
                    f"no load tariff has been configured for {month}",
                )
            cycles = self._month_cycles(month)
            if not cycles:
                raise conflict(
                    "no_cycles_for_month",
                    f"month {month} has no treatment cycle, nothing to bill yet",
                )
            open_cycles = [c.id for c in cycles if c.status != CLOSED]
            if open_cycles:
                raise conflict(
                    "cycles_not_closed",
                    f"all treatment cycles of {month} must be closed before billing",
                    {"month": month, "open_cycles": sorted(open_cycles)},
                )
            totals, details = self._month_workshop_loads(month)
            snapshot = tariff.snapshot()
            lines: Dict[str, BillLine] = {}
            for workshop in sorted(totals):
                load = totals[workshop]
                priced = self._price(load, snapshot)
                evidence = [d for d in details if d["workshop"] == workshop]
                lines[workshop] = BillLine(
                    workshop=workshop,
                    billable_load=load,
                    in_load=priced["in_load"],
                    over_load=priced["over_load"],
                    in_charge=priced["in_charge"],
                    over_charge=priced["over_charge"],
                    total_charge=priced["total_charge"],
                    amount_cents=priced["amount_cents"],
                    details=[dict(item) for item in evidence],
                )
            bill = Bill(
                id=self.next_id("bill"),
                month=month,
                tariff=snapshot,
                cycle_ids=sorted(c.id for c in cycles),
                lines=lines,
                receipt=body.get("receipt"),
            )
            self.bills[bill.id] = bill
            self.bill_by_month[month] = bill.id
            response = {"bill": self.bill_view(bill), "reissued": False}
            self.remember_receipt(body.get("receipt"), f"bill.issue:{month}", body, response)
            return response

    def bill_line_view(self, line: BillLine) -> dict:
        return {
            "workshop": line.workshop,
            "billable_load": line.billable_load,
            "in_load": line.in_load,
            "over_load": line.over_load,
            "in_charge": line.in_charge,
            "over_charge": line.over_charge,
            "total_charge": line.total_charge,
            "amount": money(line.amount_cents),
            "details": [dict(d) for d in line.details],
        }

    def bill_view(self, bill: Bill) -> dict:
        lines = [self.bill_line_view(bill.lines[w]) for w in sorted(bill.lines)]
        total_cents = sum(line.amount_cents for line in bill.lines.values())
        adjustment_workshops = sorted(
            {
                adj.workshop
                for adj in self.adjustments.values()
                if adj.bill_id == bill.id and adj.workshop not in bill.lines
            }
        )
        current_receivable = sum(
            self._workshop_receivable(bill, workshop)
            for workshop in set(bill.lines) | set(adjustment_workshops)
        )
        allocations = self._bill_allocations(bill)
        allocated_cents = sum(item["amount_cents"] for item in allocations)
        adjustment_total = sum(
            adj.delta_cents
            for adj in self.adjustments.values()
            if adj.bill_id == bill.id
        )
        return {
            "id": bill.id,
            "month": bill.month,
            "status": bill.status,
            "issued_at": bill.created,
            "tariff": {
                "threshold": bill.tariff.threshold,
                "in_rate": bill.tariff.in_rate,
                "over_rate": bill.tariff.over_rate,
            },
            "cycle_ids": list(bill.cycle_ids),
            "lines": lines,
            "adjustment_only_workshops": adjustment_workshops,
            "total": money(total_cents),
            "adjustment_total": money(adjustment_total),
            "current_receivable": money(current_receivable),
            "allocated_cents": allocated_cents,
            "due_cents": current_receivable - allocated_cents,
            "allocations": allocations,
        }

    def get_bill(self, bill_id: str) -> dict:
        with self.lock:
            bill = self.bills.get(bill_id)
            if bill is None:
                raise not_found("bill", bill_id)
            return {"bill": self.bill_view(bill)}

    def list_bills(self, month: Optional[str]) -> dict:
        with self.lock:
            if month is not None:
                month = model._month(month)
            bills = [
                self.bills[bid]
                for bid in sorted(self.bills)
                if month is None or self.bills[bid].month == month
            ]
            return {"bills": [self.bill_view(b) for b in bills]}

    # ------------------------------------------------------------------
    # adjustments driven by retroactive measurement corrections
    # ------------------------------------------------------------------
    def _line_adjustments(self, bill_id: str, workshop: str) -> List[Adjustment]:
        return [
            adj
            for adj in self.adjustments.values()
            if adj.bill_id == bill_id and adj.workshop == workshop
        ]

    def finance_adjustments_for_correction(
        self, correction, affected_cycles
    ) -> List[Adjustment]:
        """Re-price every impacted issued bill line under its locked tariff.

        Called from inside the correction transaction (same lock): either all
        adjustments are created together with the correction or nothing is.
        """
        affected_months = {cycle.month for cycle in affected_cycles}
        created: List[Adjustment] = []
        for month in sorted(affected_months):
            bill_id = self.bill_by_month.get(month)
            if bill_id is None:
                continue
            bill = self.bills[bill_id]
            # The cycle range is locked, so the bill's range is the month.
            totals, _ = self._month_workshop_loads(month, cycle_ids=bill.cycle_ids)
            # A correction can give a (previously zero-load) workshop a first
            # billable share, so consider both billed and newly appearing ones.
            workshops = set(bill.lines) | set(totals)
            for workshop in sorted(workshops):
                line = bill.lines.get(workshop)
                new_amount = self._price(
                    totals.get(workshop, ZERO), bill.tariff
                )["amount_cents"]
                prior_total = (
                    0 if line is None else line.amount_cents
                ) + sum(
                    adj.delta_cents
                    for adj in self._line_adjustments(bill.id, workshop)
                )
                if new_amount == prior_total:
                    continue
                adjustment = Adjustment(
                    id=self.next_id("adjustment"),
                    bill_id=bill.id,
                    month=month,
                    workshop=workshop,
                    correction_id=correction.id,
                    reason=correction.reason,
                    previous_total_cents=prior_total,
                    new_total_cents=new_amount,
                    delta_cents=new_amount - prior_total,
                    receipt=correction.receipt,
                )
                self.adjustments[adjustment.id] = adjustment
                created.append(adjustment)
        return created

    def adjustment_view(self, adjustment: Adjustment) -> dict:
        return {
            "id": adjustment.id,
            "bill_id": adjustment.bill_id,
            "month": adjustment.month,
            "workshop": adjustment.workshop,
            "correction_id": adjustment.correction_id,
            "reason": adjustment.reason,
            "previous_total": money(adjustment.previous_total_cents),
            "new_total": money(adjustment.new_total_cents),
            "delta": money(adjustment.delta_cents),
            "created": adjustment.created,
        }

    def list_adjustments(
        self,
        correction_id: Optional[str] = None,
        bill_id: Optional[str] = None,
        workshop: Optional[str] = None,
    ) -> dict:
        with self.lock:
            items = [
                self.adjustment_view(adj)
                for adj in (self.adjustments[a] for a in sorted(self.adjustments))
                if (correction_id is None or adj.correction_id == correction_id)
                and (bill_id is None or adj.bill_id == bill_id)
                and (workshop is None or adj.workshop == workshop)
            ]
            return {"adjustments": items}

    def get_adjustment(self, adjustment_id: str) -> dict:
        with self.lock:
            adjustment = self.adjustments.get(adjustment_id)
            if adjustment is None:
                raise not_found("adjustment", adjustment_id)
            return {"adjustment": self.adjustment_view(adjustment)}

    # ------------------------------------------------------------------
    # bank flows: payments and reversals
    # ------------------------------------------------------------------
    def _bank_fingerprint(self, kind: str, content: dict) -> str:
        return fingerprint_of(f"bank.{kind}", content)

    def _require_new_bank_serial(
        self, serial: str, kind: str, content: dict
    ) -> None:
        stored = self.bank_txns.get(serial)
        if stored is None:
            return
        fingerprint = self._bank_fingerprint(kind, content)
        if stored.kind == kind and stored.fingerprint == fingerprint:
            return
        raise conflict(
            "bank_serial_conflict",
            f"bank serial {serial!r} was already registered with different content",
            {
                "serial": serial,
                "original_kind": stored.kind,
                "requested_kind": kind,
            },
        )

    def register_payment(self, body: dict) -> dict:
        with self.lock:
            serial = model._require_text(body, "bank_serial")
            workshop_id = model._require_text(body, "workshop")
            amount = positive_int_cents(body, "amount_cents")
            scope_month = None
            if body.get("month") is not None:
                scope_month = model._month(body.get("month"))
            content = {
                "workshop": workshop_id,
                "amount_cents": amount,
                "scope_month": scope_month,
            }
            replay = self.lookup_receipt(
                body.get("receipt"), f"bank.payment:{serial}", body
            )
            if replay is not None:
                return replay
            stored = self.bank_txns.get(serial)
            if stored is not None:
                # Same serial + same content -> return the original once.
                self._require_new_bank_serial(serial, "payment", content)
                payment = self.payments[self.payment_by_serial[serial]]
                return {"payment": self.payment_view(payment), "replayed": True}
            self.workshop(workshop_id)
            self._payment_seq += 1
            payment = Payment(
                id=self.next_id("payment"),
                bank_serial=serial,
                workshop=workshop_id,
                amount_cents=amount,
                seq=self._payment_seq,
                scope_month=scope_month,
                receipt=body.get("receipt"),
            )
            # A reversal may have arrived before the payment.
            pending_id = self.pending_reversals.pop(serial, None)
            if pending_id is not None:
                reversal = self.reversals[pending_id]
                payment.status = PAYMENT_REVERSED
                payment.reversal_id = reversal.id
                reversal.payment_id = payment.id
                reversal.amount_cents = amount
            self.payments[payment.id] = payment
            self.payment_by_serial[serial] = payment.id
            self.bank_txns[serial] = BankTxn(
                serial=serial,
                kind="payment",
                fingerprint=self._bank_fingerprint("payment", content),
                ref_id=payment.id,
            )
            response = {
                "payment": self.payment_view(payment),
                "replayed": False,
            }
            self.remember_receipt(
                body.get("receipt"), f"bank.payment:{serial}", body, response
            )
            return response

    def register_reversal(self, body: dict) -> dict:
        with self.lock:
            serial = model._require_text(body, "bank_serial")
            payment_serial = model._require_text(body, "payment_serial")
            content = {"payment_serial": payment_serial}
            replay = self.lookup_receipt(
                body.get("receipt"), f"bank.reversal:{serial}", body
            )
            if replay is not None:
                return replay
            stored = self.bank_txns.get(serial)
            if stored is not None:
                self._require_new_bank_serial(serial, "reversal", content)
                reversal = self.reversals[self.reversal_by_serial[serial]]
                return {"reversal": self.reversal_view(reversal), "replayed": True}
            payment_id = self.payment_by_serial.get(payment_serial)
            payment = self.payments[payment_id] if payment_id else None
            if payment is not None and payment.status == PAYMENT_REVERSED:
                raise conflict(
                    "reversal_already_registered",
                    f"payment {payment_serial!r} already has a reversal",
                    {"payment_serial": payment_serial, "reversal_id": payment.reversal_id},
                )
            if payment_serial in self.pending_reversals:
                raise conflict(
                    "reversal_already_registered",
                    f"a reversal for payment {payment_serial!r} is already registered",
                    {"payment_serial": payment_serial,
                     "reversal_id": self.pending_reversals[payment_serial]},
                )
            reversal = Reversal(
                id=self.next_id("reversal"),
                bank_serial=serial,
                payment_serial=payment_serial,
                amount_cents=None if payment is None else payment.amount_cents,
                payment_id=None if payment is None else payment.id,
                receipt=body.get("receipt"),
            )
            self.reversals[reversal.id] = reversal
            self.reversal_by_serial[serial] = reversal.id
            if payment is None:
                # Reversal arrives first; wait for the payment to show up.
                self.pending_reversals[payment_serial] = reversal.id
            else:
                payment.status = PAYMENT_REVERSED
                payment.reversal_id = reversal.id
            self.bank_txns[serial] = BankTxn(
                serial=serial,
                kind="reversal",
                fingerprint=self._bank_fingerprint("reversal", content),
                ref_id=reversal.id,
            )
            response = {
                "reversal": self.reversal_view(reversal),
                "replayed": False,
            }
            self.remember_receipt(
                body.get("receipt"), f"bank.reversal:{serial}", body, response
            )
            return response

    def payment_view(self, payment: Payment) -> dict:
        used = self._payment_used(payment.id)
        reversal = None
        if payment.reversal_id is not None:
            reversal = self.reversal_view(self.reversals[payment.reversal_id])
        return {
            "id": payment.id,
            "bank_serial": payment.bank_serial,
            "workshop": payment.workshop,
            "amount": money(payment.amount_cents),
            "scope_month": payment.scope_month,
            "scope": "general" if payment.scope_month is None else "month_only",
            "status": payment.status,
            "registered_order": payment.seq,
            "used_cents": used,
            "available_cents": (payment.amount_cents - used)
            if payment.status == PAYMENT_ACTIVE
            else 0,
            "reversal_id": payment.reversal_id,
            "reversal": reversal,
            "created": payment.created,
        }

    def reversal_view(self, reversal: Reversal) -> dict:
        return {
            "id": reversal.id,
            "bank_serial": reversal.bank_serial,
            "payment_serial": reversal.payment_serial,
            "payment_id": reversal.payment_id,
            "amount": None
            if reversal.amount_cents is None
            else money(reversal.amount_cents),
            "pending": reversal.payment_id is None,
            "created": reversal.created,
        }

    def get_payment(self, payment_id: str) -> dict:
        with self.lock:
            payment = self.payments.get(payment_id)
            if payment is None:
                raise not_found("payment", payment_id)
            return {"payment": self.payment_view(payment)}

    def list_payments(self, workshop: Optional[str]) -> dict:
        with self.lock:
            payments = [
                self.payment_view(self.payments[pid])
                for pid in sorted(self.payments, key=lambda p: self.payments[p].seq)
                if workshop is None or self.payments[pid].workshop == workshop
            ]
            return {"payments": payments}

    def get_reversal(self, reversal_id: str) -> dict:
        with self.lock:
            reversal = self.reversals.get(reversal_id)
            if reversal is None:
                raise not_found("reversal", reversal_id)
            return {"reversal": self.reversal_view(reversal)}

    def bank_txn_view(self, serial: str) -> dict:
        with self.lock:
            txn = self.bank_txns.get(serial)
            if txn is None:
                raise not_found("bank_transaction", serial)
            view = {
                "bank_serial": txn.serial,
                "kind": txn.kind,
                "ref_id": txn.ref_id,
                "created": txn.created,
            }
            if txn.kind == "payment":
                view["payment"] = self.payment_view(
                    self.payments[self.payment_by_serial[serial]]
                )
            else:
                view["reversal"] = self.reversal_view(
                    self.reversals[self.reversal_by_serial[serial]]
                )
            return {"bank_transaction": view}

    # ------------------------------------------------------------------
    # allocation engine (derived; recomputed from current valid amounts)
    # ------------------------------------------------------------------
    def _workshop_receivable(self, bill: Bill, workshop: str) -> int:
        line = bill.lines.get(workshop)
        base = 0 if line is None else line.amount_cents
        return base + sum(
            adj.delta_cents for adj in self._line_adjustments(bill.id, workshop)
        )

    def _workshop_bills(self, workshop: str) -> List[Bill]:
        months = []
        for month, bill_id in self.bill_by_month.items():
            bill = self.bills[bill_id]
            if workshop in bill.lines or any(
                adj.workshop == workshop
                for adj in self.adjustments.values()
                if adj.bill_id == bill.id
            ):
                months.append(month)
        return [self.bills[self.bill_by_month[month]] for month in sorted(months)]

    def _workshop_active_payments(self, workshop: str) -> List[Payment]:
        return sorted(
            (
                payment
                for payment in self.payments.values()
                if payment.workshop == workshop and payment.status == PAYMENT_ACTIVE
            ),
            key=lambda p: p.seq,
        )

    def _allocation_plan(self) -> Dict[str, Dict[str, List[dict]]]:
        """Recompute every offset link.

        Per bill, in bill-month order: month-restricted remittances are used
        first (registration order), then general remittances.  General money
        therefore flows into the earliest owing month first and any remainder
        keeps its original scope.
        """
        links: Dict[str, Dict[str, List[dict]]] = {}
        workshops = set()
        for bill in self.bills.values():
            workshops.update(bill.lines)
        workshops.update(p.workshop for p in self.payments.values())
        for workshop in workshops:
            remaining: Dict[str, int] = {}
            restricted: Dict[str, List[Payment]] = {}
            general: List[Payment] = []
            for payment in self._workshop_active_payments(workshop):
                remaining[payment.id] = payment.amount_cents
                if payment.scope_month is None:
                    general.append(payment)
                else:
                    restricted.setdefault(payment.scope_month, []).append(payment)
            per_month: Dict[str, List[dict]] = {}
            for bill in self._workshop_bills(workshop):
                receivable = self._workshop_receivable(bill, workshop)
                allocated = 0
                month_links: List[dict] = []

                def consume(payment: Payment) -> None:
                    nonlocal allocated
                    available = remaining.get(payment.id, 0)
                    if available <= 0:
                        return
                    take = min(available, receivable - allocated)
                    if take <= 0:
                        return
                    remaining[payment.id] = available - take
                    allocated += take
                    month_links.append(
                        {
                            "payment_id": payment.id,
                            "bank_serial": payment.bank_serial,
                            "scope_month": payment.scope_month,
                            "amount_cents": take,
                        }
                    )

                # 1. remittances restricted to this exact month, in order.
                for payment in restricted.get(bill.month, []):
                    consume(payment)
                # 2. general remittances, earliest owing month first.
                for payment in general:
                    consume(payment)
                per_month[bill.month] = month_links
            links[workshop] = per_month
        return links

    def _bill_allocations(self, bill: Bill) -> List[dict]:
        plan = self._allocation_plan()
        workshops = set(bill.lines) | {
            adj.workshop
            for adj in self.adjustments.values()
            if adj.bill_id == bill.id
        }
        result = []
        for workshop in sorted(workshops):
            for link in plan.get(workshop, {}).get(bill.month, []):
                result.append({"workshop": workshop, **link})
        return result

    def _payment_used(self, payment_id: str) -> int:
        payment = self.payments.get(payment_id)
        if payment is None or payment.status != PAYMENT_ACTIVE:
            return 0
        plan = self._allocation_plan()
        used = 0
        for links in plan.get(payment.workshop, {}).values():
            for link in links:
                if link["payment_id"] == payment_id:
                    used += link["amount_cents"]
        return used

    # ------------------------------------------------------------------
    # workshop account statements
    # ------------------------------------------------------------------
    def account_view(self, workshop: Optional[str] = None) -> dict:
        with self.lock:
            if workshop is not None:
                self.workshop(workshop)
            workshops = set()
            for bill in self.bills.values():
                workshops.update(bill.lines)
            for payment in self.payments.values():
                workshops.add(payment.workshop)
            if workshop is not None:
                workshops = {workshop}
            plan = self._allocation_plan()
            accounts = []
            for ws in sorted(workshops):
                months = []
                for bill in self._workshop_bills(ws):
                    receivable = self._workshop_receivable(bill, ws)
                    links = plan.get(ws, {}).get(bill.month, [])
                    allocated = sum(link["amount_cents"] for link in links)
                    adjustment_ids = [
                        adj.id
                        for adj in self.adjustments.values()
                        if adj.bill_id == bill.id and adj.workshop == ws
                    ]
                    months.append(
                        {
                            "month": bill.month,
                            "bill_id": bill.id,
                            "receivable": money(receivable),
                            "allocated": money(allocated),
                            "due": money(receivable - allocated),
                            "adjustment_ids": sorted(adjustment_ids),
                            "allocations": [dict(link) for link in links],
                        }
                    )
                unallocated = []
                for payment in self._workshop_active_payments(ws):
                    used = sum(
                        link["amount_cents"]
                        for links in plan.get(ws, {}).values()
                        for link in links
                        if link["payment_id"] == payment.id
                    )
                    available = payment.amount_cents - used
                    if available <= 0:
                        continue
                    unallocated.append(
                        {
                            "payment_id": payment.id,
                            "bank_serial": payment.bank_serial,
                            "scope_month": payment.scope_month,
                            "scope": "general"
                            if payment.scope_month is None
                            else "month_only",
                            "amount": money(payment.amount_cents),
                            "used_cents": used,
                            "available": money(available),
                        }
                    )
                accounts.append(
                    {
                        "workshop": ws,
                        "months": months,
                        "unallocated_payments": unallocated,
                        "reversed_payments": [
                            self.payment_view(payment)
                            for payment in sorted(
                                self.payments.values(), key=lambda p: p.seq
                            )
                            if payment.workshop == ws
                            and payment.status == PAYMENT_REVERSED
                        ],
                    }
                )
            if workshop is not None:
                return {"account": accounts[0] if accounts else {
                    "workshop": workshop, "months": [], "unallocated_payments": [],
                    "reversed_payments": [],
                }}
            return {"accounts": accounts}
