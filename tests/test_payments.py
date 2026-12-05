"""Simulated bank flows: payments, reversals and allocation/reconciliation."""

import unittest

from helpers import receive, setup_base

from paperstation.model import StationError


def billed_workshop(st, workshop="A", load="10", month="2026-12", cycle="cyc-1"):
    receive(
        st, workshop, "100", load,
        verify=("100", load), feed=cycle,
    )
    st.open_cycle(cycle, {})
    st.close_cycle(cycle, {})
    st.set_tariff(
        {"month": month, "threshold": "5", "in_rate": "100", "over_rate": "300"}
    )
    return st.issue_bill({"month": month})["bill"]


class PaymentRegistrationTests(unittest.TestCase):
    def test_amount_must_be_positive_integer_fen(self):
        st = setup_base()
        for bad in (0, -100, 1.5, "100", True, None):
            with self.assertRaises(StationError) as ctx:
                st.register_payment(
                    {"bank_serial": "X", "workshop": "A", "amount_cents": bad}
                )
            self.assertEqual("invalid_request", ctx.exception.code)

    def test_duplicate_serial_same_content_registers_once(self):
        st = setup_base()
        body = {"bank_serial": "BK-1", "workshop": "A", "amount_cents": 1000}
        first = st.register_payment(body)
        second = st.register_payment(dict(body))
        self.assertFalse(first["replayed"])
        self.assertTrue(second["replayed"])
        self.assertEqual(first["payment"]["id"], second["payment"]["id"])
        self.assertEqual(1, len(st.payments))

    def test_duplicate_serial_conflicting_content_rejected(self):
        st = setup_base()
        st.register_payment(
            {"bank_serial": "BK-1", "workshop": "A", "amount_cents": 1000}
        )
        for body in (
            {"bank_serial": "BK-1", "workshop": "B", "amount_cents": 1000},
            {"bank_serial": "BK-1", "workshop": "A", "amount_cents": 999},
            {"bank_serial": "BK-1", "workshop": "A", "amount_cents": 1000,
             "month": "2026-12"},
        ):
            with self.assertRaises(StationError) as ctx:
                st.register_payment(body)
            self.assertEqual("bank_serial_conflict", ctx.exception.code)
        self.assertEqual(1, len(st.payments))

    def test_unknown_workshop_rejected(self):
        st = setup_base()
        with self.assertRaises(StationError) as ctx:
            st.register_payment(
                {"bank_serial": "BK-1", "workshop": "ZZ", "amount_cents": 1000}
            )
        self.assertEqual("not_found", ctx.exception.code)


class ReversalTests(unittest.TestCase):
    def test_reversal_removes_payment_from_available_balance(self):
        st = setup_base()
        bill = billed_workshop(st)  # 2000 fen
        st.register_payment(
            {"bank_serial": "BK-1", "workshop": "A", "amount_cents": 2000}
        )
        self.assertEqual(
            0, st.account_view("A")["account"]["months"][0]["due"]["cents"]
        )
        result = st.register_reversal(
            {"bank_serial": "RV-1", "payment_serial": "BK-1"}
        )
        self.assertFalse(result["reversal"]["pending"])
        payment = st.payments[result["reversal"]["payment_id"]]
        self.assertEqual("reversed", payment.status)
        account = st.account_view("A")["account"]
        self.assertEqual(
            2000, account["months"][0]["due"]["cents"]
        )
        self.assertEqual([], account["months"][0]["allocations"])
        self.assertEqual([], account["unallocated_payments"])

    def test_reversal_may_arrive_before_payment(self):
        st = setup_base()
        early = st.register_reversal(
            {"bank_serial": "RV-9", "payment_serial": "BK-9"}
        )
        self.assertTrue(early["reversal"]["pending"])
        payment = st.register_payment(
            {"bank_serial": "BK-9", "workshop": "A", "amount_cents": 500}
        )
        self.assertEqual("reversed", payment["payment"]["status"])
        self.assertEqual(
            early["reversal"]["id"], payment["payment"]["reversal_id"]
        )
        self.assertFalse(
            st.get_reversal(early["reversal"]["id"])["reversal"]["pending"]
        )
        # the reversed payment never enters the available balance
        self.assertEqual([], st.account_view("A")["account"]["unallocated_payments"])

    def test_only_one_reversal_per_payment(self):
        st = setup_base()
        st.register_payment(
            {"bank_serial": "BK-1", "workshop": "A", "amount_cents": 1000}
        )
        st.register_reversal(
            {"bank_serial": "RV-1", "payment_serial": "BK-1"}
        )
        with self.assertRaises(StationError) as ctx:
            st.register_reversal(
                {"bank_serial": "RV-2", "payment_serial": "BK-1"}
            )
        self.assertEqual("reversal_already_registered", ctx.exception.code)
        # even two early reversals for one payment serial are rejected
        st.register_reversal(
            {"bank_serial": "RV-3", "payment_serial": "BK-7"}
        )
        with self.assertRaises(StationError):
            st.register_reversal(
                {"bank_serial": "RV-4", "payment_serial": "BK-7"}
            )

    def test_reversal_serial_idempotent_but_conflict_checked(self):
        st = setup_base()
        st.register_payment(
            {"bank_serial": "BK-1", "workshop": "A", "amount_cents": 1000}
        )
        body = {"bank_serial": "RV-1", "payment_serial": "BK-1"}
        first = st.register_reversal(body)
        second = st.register_reversal(dict(body))
        self.assertEqual(first["reversal"]["id"], second["reversal"]["id"])
        self.assertTrue(second["replayed"])
        with self.assertRaises(StationError) as ctx:
            st.register_reversal(
                {"bank_serial": "RV-1", "payment_serial": "BK-2"}
            )
        self.assertEqual("bank_serial_conflict", ctx.exception.code)


class AllocationTests(unittest.TestCase):
    def _two_months(self):
        st = setup_base()
        st.create_cycle(
            {"id": "cyc-2", "month": "2027-01",
             "volume_capacity": "1000", "load_capacity": "100"}
        )
        billed_workshop(st, "A", "10", "2026-12", "cyc-1")   # 2000
        billed_workshop(st, "A", "10", "2027-01", "cyc-2")   # 2000
        return st

    def test_restricted_payment_then_general_fifo(self):
        st = self._two_months()
        # general money first in registration order, then a Jan-restricted one
        st.register_payment(
            {"bank_serial": "G1", "workshop": "A", "amount_cents": 3000}
        )
        st.register_payment(
            {"bank_serial": "R1", "workshop": "A", "amount_cents": 500,
             "month": "2027-01"}
        )
        account = st.account_view("A")["account"]
        dec, jan = account["months"]
        # general money clears the earliest (Dec) bill first
        self.assertEqual(2000, dec["allocated"]["cents"])
        self.assertEqual([("G1", 2000)],
                         [(a["bank_serial"], a["amount_cents"]) for a in dec["allocations"]])
        # Jan uses its restricted payment first, then the remaining general money
        self.assertEqual(
            [("R1", 500), ("G1", 1000)],
            [(a["bank_serial"], a["amount_cents"]) for a in jan["allocations"]],
        )
        self.assertEqual(500, jan["due"]["cents"])
        self.assertEqual([], account["unallocated_payments"])

    def test_restricted_money_cannot_cover_other_months(self):
        st = self._two_months()
        st.register_payment(
            {"bank_serial": "R1", "workshop": "A", "amount_cents": 5000,
             "month": "2027-01"}
        )
        account = st.account_view("A")["account"]
        dec, jan = account["months"]
        self.assertEqual(0, dec["allocated"]["cents"])
        self.assertEqual(2000, dec["due"]["cents"])
        self.assertEqual(2000, jan["allocated"]["cents"])
        # remainder keeps the original restricted scope
        (leftover,) = account["unallocated_payments"]
        self.assertEqual("2027-01", leftover["scope_month"])
        self.assertEqual(3000, leftover["available"]["cents"])

    def test_month_restricted_money_is_used_before_general_on_same_bill(self):
        st = setup_base()
        billed_workshop(st, "A", "10")  # 2000 fen for 2026-12
        st.register_payment(
            {"bank_serial": "GEN", "workshop": "A", "amount_cents": 2000}
        )
        st.register_payment(
            {"bank_serial": "REST", "workshop": "A", "amount_cents": 2000,
             "month": "2026-12"}
        )
        month = st.account_view("A")["account"]["months"][0]
        # the restricted remittance is consumed before the general one
        self.assertEqual(
            [("REST", 2000)],
            [(a["bank_serial"], a["amount_cents"]) for a in month["allocations"]],
        )
        # the general money stays fully available, keeping its broad scope
        (leftover,) = st.account_view("A")["account"]["unallocated_payments"]
        self.assertEqual("GEN", leftover["bank_serial"])
        self.assertEqual(2000, leftover["available"]["cents"])
        self.assertEqual("general", leftover["scope"])

    def test_same_kind_used_in_registration_order(self):
        st = self._two_months()
        st.register_payment(
            {"bank_serial": "G1", "workshop": "A", "amount_cents": 1500}
        )
        st.register_payment(
            {"bank_serial": "G2", "workshop": "A", "amount_cents": 1500}
        )
        account = st.account_view("A")["account"]
        dec = account["months"][0]
        self.assertEqual(
            [("G1", 1500), ("G2", 500)],
            [(a["bank_serial"], a["amount_cents"]) for a in dec["allocations"]],
        )

    def test_reallocation_after_adjustment_and_reversal_keeps_bank_rows(self):
        st = self._two_months()
        payment = st.register_payment(
            {"bank_serial": "G1", "workshop": "A", "amount_cents": 4000}
        )
        serial_before = st.payments[payment["payment"]["id"]].bank_serial
        # shrink the Dec bill by 600
        intake = next(
            i for i in st.intakes.values()
            if i.workshop == "A" and i.month == "2026-12"
        )
        st.correct_intake(
            intake.id,
            {"mode": "post_hoc", "volume": "100", "load": "8", "reason": "校准"},
        )
        account = st.account_view("A")["account"]
        dec, jan = account["months"]
        self.assertEqual(1400, dec["receivable"]["cents"])
        self.assertEqual(1400, dec["allocated"]["cents"])
        self.assertEqual(2000, jan["allocated"]["cents"])
        (leftover,) = account["unallocated_payments"]
        self.assertEqual(600, leftover["available"]["cents"])
        # the bank row itself is never rewritten
        self.assertEqual(
            serial_before, st.payments[payment["payment"]["id"]].bank_serial
        )
        self.assertEqual(
            4000, st.payments[payment["payment"]["id"]].amount_cents
        )

    def test_reversal_recomputes_links_without_touching_bank_serial(self):
        st = self._two_months()
        first = st.register_payment(
            {"bank_serial": "G1", "workshop": "A", "amount_cents": 2000}
        )
        second = st.register_payment(
            {"bank_serial": "G2", "workshop": "A", "amount_cents": 2000}
        )
        st.register_reversal(
            {"bank_serial": "RV-1", "payment_serial": "G1"}
        )
        account = st.account_view("A")["account"]
        dec, jan = account["months"]
        # G2 now covers the earliest bill; the Jan bill is unpaid
        self.assertEqual(
            [("G2", 2000)],
            [(a["bank_serial"], a["amount_cents"]) for a in dec["allocations"]],
        )
        self.assertEqual(0, jan["allocated"]["cents"])
        self.assertEqual(2000, jan["due"]["cents"])
        # the original bank transactions remain queryable
        self.assertEqual(
            "G1", st.payments[first["payment"]["id"]].bank_serial
        )
        self.assertEqual(
            "G2", st.payments[second["payment"]["id"]].bank_serial
        )


class AccountViewTests(unittest.TestCase):
    def test_statement_links_documents_and_bank_flows(self):
        st = setup_base()
        bill = billed_workshop(st)
        st.register_payment(
            {"bank_serial": "BK-1", "workshop": "A", "amount_cents": 2500}
        )
        account = st.account_view("A")["account"]
        (month,) = account["months"]
        self.assertEqual("2026-12", month["month"])
        self.assertEqual(bill["id"], month["bill_id"])
        self.assertEqual(2000, month["receivable"]["cents"])
        self.assertEqual(2000, month["allocated"]["cents"])
        self.assertEqual(0, month["due"]["cents"])
        (link,) = month["allocations"]
        self.assertEqual("BK-1", link["bank_serial"])
        (unallocated,) = account["unallocated_payments"]
        self.assertEqual(2000, unallocated["used_cents"])
        self.assertEqual(500, unallocated["available"]["cents"])
        self.assertEqual("general", unallocated["scope"])
        # empty workshop still returns a structured statement
        empty = st.account_view("B")["account"]
        self.assertEqual("B", empty["workshop"])
        self.assertEqual([], empty["months"])


if __name__ == "__main__":
    unittest.main()
