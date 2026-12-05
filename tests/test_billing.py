"""Monthly tariffs, bill issuance and correction-driven adjustments."""

import unittest
from fractions import Fraction

from helpers import receive, setup_base

from paperstation.finance import round_half_up
from paperstation.model import StationError


def closed_month(st, cycle="cyc-1", month="2026-12"):
    st.open_cycle(cycle, {})
    st.close_cycle(cycle, {})
    st.set_tariff(
        {"month": month, "threshold": "5", "in_rate": "100", "over_rate": "300"}
    )


class RoundingTests(unittest.TestCase):
    def test_half_up_to_whole_fen(self):
        self.assertEqual(1, round_half_up(Fraction("0.5")))
        self.assertEqual(2, round_half_up(Fraction("1.5")))
        self.assertEqual(3, round_half_up(Fraction("2.5")))
        self.assertEqual(0, round_half_up(Fraction("0.4999")))
        self.assertEqual(1, round_half_up(Fraction("0.6")))
        self.assertEqual(-2, round_half_up(Fraction("-1.5")))
        self.assertEqual(7, round_half_up(Fraction(7)))


class TariffTests(unittest.TestCase):
    def test_tariff_required_before_billing(self):
        st = setup_base()
        st.open_cycle("cyc-1", {})
        st.close_cycle("cyc-1", {})
        with self.assertRaises(StationError) as ctx:
            st.issue_bill({"month": "2026-12"})
        self.assertEqual("tariff_missing", ctx.exception.code)

    def test_tariff_changeable_until_issue_then_locked(self):
        st = setup_base()
        st.set_tariff(
            {"month": "2026-12", "threshold": "5", "in_rate": "100", "over_rate": "300"}
        )
        st.set_tariff(
            {"month": "2026-12", "threshold": "8", "in_rate": "120", "over_rate": "400"}
        )
        self.assertEqual(Fraction(8), st.tariffs["2026-12"].threshold)
        closed_month(st)
        st.issue_bill({"month": "2026-12"})
        with self.assertRaises(StationError) as ctx:
            st.set_tariff(
                {"month": "2026-12", "threshold": "9", "in_rate": "1", "over_rate": "1"}
            )
        self.assertEqual("tariff_locked", ctx.exception.code)

    def test_rates_must_be_positive(self):
        st = setup_base()
        with self.assertRaises(StationError):
            st.set_tariff(
                {"month": "2026-12", "threshold": "5", "in_rate": "0", "over_rate": "300"}
            )


class BillIssuanceTests(unittest.TestCase):
    def test_all_cycles_must_be_closed(self):
        st = setup_base()
        st.set_tariff(
            {"month": "2026-12", "threshold": "5", "in_rate": "100", "over_rate": "300"}
        )
        with self.assertRaises(StationError) as ctx:
            st.issue_bill({"month": "2026-12"})
        self.assertEqual("cycles_not_closed", ctx.exception.code)
        self.assertEqual(["cyc-1"], ctx.exception.details["open_cycles"])

    def test_no_cycle_for_month(self):
        st = setup_base()
        st.set_tariff(
            {"month": "2030-01", "threshold": "5", "in_rate": "100", "over_rate": "300"}
        )
        with self.assertRaises(StationError) as ctx:
            st.issue_bill({"month": "2030-01"})
        self.assertEqual("no_cycles_for_month", ctx.exception.code)

    def test_tiered_pricing_rounds_only_the_total(self):
        st = setup_base()
        # load 7 -> 5 in-tier @100, 2 over @300 = 500 + 600 = 1100 fen.
        receive(st, "C", "100", "7", verify=("100", "7"), feed="cyc-1")
        closed_month(st)
        bill = st.issue_bill({"month": "2026-12"})["bill"]
        (line,) = bill["lines"]
        self.assertEqual("C", line["workshop"])
        self.assertEqual(Fraction(7), line["billable_load"])
        self.assertEqual(Fraction(5), line["in_load"])
        self.assertEqual(Fraction(2), line["over_load"])
        self.assertEqual(Fraction(500), line["in_charge"])
        self.assertEqual(Fraction(600), line["over_charge"])
        self.assertEqual(1100, line["amount"]["cents"])
        self.assertEqual(1100, bill["total"]["cents"])

    def test_fractional_tiers_sum_exactly_before_one_final_rounding(self):
        st = setup_base()
        receive(st, "A", "3", "1", verify=("3", "1"), feed="cyc-1")
        st.open_cycle("cyc-1", {})
        st.close_cycle("cyc-1", {})
        # 1 load * 1/3 fen = 1/3 fen, rounds to 0 whole fen.
        st.set_tariff(
            {"month": "2026-12", "threshold": "0", "in_rate": "1/3", "over_rate": "1/3"}
        )
        bill = st.issue_bill({"month": "2026-12"})["bill"]
        self.assertEqual(Fraction(1, 3), bill["lines"][0]["total_charge"])
        self.assertEqual(0, bill["lines"][0]["amount"]["cents"])

    def test_only_pool_load_is_billed_and_evidence_is_listed(self):
        st = setup_base()
        # A is only staged -> never billed. C is fed -> billed.
        receive(st, "A", "100", "10", verify=("100", "10"), stage="slot-1")
        receive(st, "C", "100", "7", verify=("100", "7"), feed="cyc-1")
        closed_month(st)
        bill = st.issue_bill({"month": "2026-12"})["bill"]
        self.assertEqual({"C"}, {line["workshop"] for line in bill["lines"]})
        details = bill["lines"][0]["details"]
        self.assertEqual(1, len(details))
        self.assertEqual("direct", details[0]["kind"])
        self.assertIsNotNone(details[0]["entry_id"])
        self.assertEqual(["cyc-1"], bill["cycle_ids"])

    def test_slot_withdrawal_load_is_billed_per_attributed_share(self):
        st = setup_base()
        receive(st, "A", "100", "10", verify=("100", "10"), stage="slot-1")
        receive(st, "B", "300", "30", verify=("300", "30"), stage="slot-1")
        st.withdraw_slot(
            {"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "200"}
        )
        closed_month(st)
        bill = st.issue_bill({"month": "2026-12"})["bill"]
        loads = {line["workshop"]: line["billable_load"] for line in bill["lines"]}
        self.assertEqual(Fraction(5), loads["A"])
        self.assertEqual(Fraction(15), loads["B"])

    def test_reissue_returns_original_bill(self):
        st = setup_base()
        receive(st, "A", "100", "10", verify=("100", "10"), feed="cyc-1")
        closed_month(st)
        first = st.issue_bill({"month": "2026-12"})
        second = st.issue_bill({"month": "2026-12"})
        self.assertFalse(first["reissued"])
        self.assertTrue(second["reissued"])
        self.assertEqual(first["bill"]["id"], second["bill"]["id"])

    def test_issuing_locks_new_cycle_creation(self):
        st = setup_base()
        receive(st, "A", "100", "10", verify=("100", "10"), feed="cyc-1")
        closed_month(st)
        st.issue_bill({"month": "2026-12"})
        with self.assertRaises(StationError) as ctx:
            st.create_cycle(
                {
                    "id": "cyc-2",
                    "month": "2026-12",
                    "volume_capacity": "1",
                    "load_capacity": "1",
                }
            )
        self.assertEqual("month_locked", ctx.exception.code)

    def test_bill_keeps_snapshot_after_later_correction(self):
        st = setup_base()
        intake = receive(st, "A", "100", "10", verify=("100", "10"), feed="cyc-1")
        closed_month(st)
        bill = st.issue_bill({"month": "2026-12"})["bill"]
        st.correct_intake(
            intake,
            {"mode": "post_hoc", "volume": "100", "load": "12", "reason": "复检"},
        )
        again = st.get_bill(bill["id"])["bill"]
        # original bill document is immutable
        self.assertEqual(2000, again["lines"][0]["amount"]["cents"])
        self.assertEqual(Fraction(10), again["lines"][0]["billable_load"])


class AdjustmentTests(unittest.TestCase):
    def _billed_direct(self, load="10"):
        st = setup_base()
        intake = receive(
            st, "A", "100", load, verify=("100", load), feed="cyc-1"
        )
        closed_month(st)
        bill = st.issue_bill({"month": "2026-12"})["bill"]
        return st, intake, bill

    def test_correction_creates_signed_adjustment_under_locked_tariff(self):
        st, intake, bill = self._billed_direct()
        # load 10 -> 12: 5*100 + 7*300 = 2600 vs original 2000 -> +600
        result = st.correct_intake(
            intake,
            {"mode": "post_hoc", "volume": "100", "load": "12", "reason": "复检加严"},
        )
        (adj,) = result["adjustments"]
        self.assertEqual(bill["id"], adj["bill_id"])
        self.assertEqual("A", adj["workshop"])
        self.assertEqual(2000, adj["previous_total"]["cents"])
        self.assertEqual(2600, adj["new_total"]["cents"])
        self.assertEqual(600, adj["delta"]["cents"])
        self.assertEqual(result["correction"]["id"], adj["correction_id"])
        self.assertIn(adj["id"], result["correction"]["adjustment_ids"])
        # current receivable reflects the adjustment
        account = st.account_view("A")["account"]
        self.assertEqual(2600, account["months"][0]["receivable"]["cents"])

    def test_negative_adjustment(self):
        st, intake, _ = self._billed_direct()
        # 10 -> 8: 5*100 + 3*300 = 1400 vs 2000 -> -600
        result = st.correct_intake(
            intake,
            {"mode": "post_hoc", "volume": "100", "load": "8", "reason": "校准"},
        )
        self.assertEqual(-600, result["adjustments"][0]["delta"]["cents"])

    def test_zero_rate_tier_change_creates_no_adjustment(self):
        st = setup_base()
        intake = receive(st, "A", "100", "10", verify=("100", "10"), feed="cyc-1")
        st.open_cycle("cyc-1", {})
        st.close_cycle("cyc-1", {})
        # Both tiers price at the same unit rate, so any attribution change
        # that keeps total load identical leaves the total amount identical.
        st.set_tariff(
            {"month": "2026-12", "threshold": "5", "in_rate": "100", "over_rate": "100"}
        )
        st.issue_bill({"month": "2026-12"})
        result = st.correct_intake(
            intake,
            {"mode": "post_hoc", "volume": "120", "load": "10", "reason": "体积修正"},
        )
        self.assertEqual(0, len(result["adjustments"]))
        self.assertEqual(0, len(st.adjustments))

    def test_duplicate_correction_receipt_creates_no_new_adjustment(self):
        st, intake, _ = self._billed_direct()
        body = {
            "mode": "post_hoc",
            "volume": "100",
            "load": "12",
            "reason": "复检",
            "receipt": "corr-1",
        }
        first = st.correct_intake(intake, body)
        replay = st.correct_intake(intake, body)
        self.assertEqual(
            [a["id"] for a in first["adjustments"]],
            [a["id"] for a in replay["adjustments"]],
        )
        self.assertEqual(1, len(st.adjustments))

    def test_one_correction_affecting_two_workshops_creates_both_adjustments(self):
        st = setup_base()
        a = receive(st, "A", "100", "10", verify=("100", "10"), stage="slot-1")
        receive(st, "B", "300", "30", verify=("300", "30"), stage="slot-1")
        st.withdraw_slot(
            {"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "200"}
        )
        closed_month(st)
        bill = st.issue_bill({"month": "2026-12"})["bill"]
        result = st.correct_intake(
            a,
            {"mode": "post_hoc", "volume": "200", "load": "20", "reason": "混样复检"},
        )
        self.assertEqual(2, len(result["adjustments"]))
        correction_ids = {adj["correction_id"] for adj in result["adjustments"]}
        self.assertEqual({result["correction"]["id"]}, correction_ids)
        self.assertEqual(
            {"A", "B"}, {adj["workshop"] for adj in result["adjustments"]}
        )
        # deltas reference the same original bill
        self.assertEqual(
            {bill["id"]}, {adj["bill_id"] for adj in result["adjustments"]}
        )

    def test_second_correction_chains_on_previous_adjustment(self):
        st, intake, _ = self._billed_direct()
        st.correct_intake(
            intake,
            {"mode": "post_hoc", "volume": "100", "load": "12", "reason": "r1",
             "receipt": "c1"},
        )
        # 12 -> 8: new total 1400, prior total (incl. first adjustment) 2600
        result = st.correct_intake(
            intake,
            {"mode": "post_hoc", "volume": "100", "load": "8", "reason": "r2",
             "receipt": "c2"},
        )
        adj = result["adjustments"][0]
        self.assertEqual(2600, adj["previous_total"]["cents"])
        self.assertEqual(1400, adj["new_total"]["cents"])
        self.assertEqual(-1200, adj["delta"]["cents"])
        # original bill and both adjustments remain queryable
        self.assertEqual(2, len(st.list_adjustments(workshop="A")["adjustments"]))

    def test_correction_before_billing_creates_no_adjustment(self):
        st = setup_base()
        intake = receive(st, "A", "100", "10", verify=("100", "10"), feed="cyc-1")
        st.correct_intake(
            intake,
            {"mode": "post_hoc", "volume": "100", "load": "12", "reason": "r"},
        )
        self.assertEqual(0, len(st.adjustments))
        closed_month(st)
        bill = st.issue_bill({"month": "2026-12"})["bill"]
        # billed from the latest verified attribution: load 12 -> 2600
        self.assertEqual(2600, bill["lines"][0]["amount"]["cents"])

    def test_newly_attributable_workshop_after_billing_gets_adjustment(self):
        # A settled withdrawal whose attribution later becomes unattributable
        # and then attributable again: the second correction must bring the
        # workshop back onto the bill via an adjustment, even though the
        # original bill never had a line for that workshop.
        st = setup_base()
        a = receive(st, "A", "100", "10", verify=("100", "10"), feed="cyc-1")
        b = receive(st, "B", "100", "10", verify=("100", "10"), stage="slot-1")
        st.withdraw_slot(
            {"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "100"}
        )
        closed_month(st)
        bill = st.issue_bill({"month": "2026-12"})["bill"]
        self.assertIn("B", {line["workshop"] for line in bill["lines"]})
        # shrink B so the settled withdrawal's excess becomes unattributable:
        # B keeps a booked line on the immutable bill but its current load drops
        st.correct_intake(
            b,
            {"mode": "post_hoc", "volume": "10", "load": "1", "reason": "初核缩水",
             "receipt": "c1"},
        )
        # grow B back: current attribution carries B's load again, producing a
        # chained adjustment for a workshop whose bill line still exists
        result = st.correct_intake(
            b,
            {"mode": "post_hoc", "volume": "100", "load": "10", "reason": "复核恢复",
             "receipt": "c2"},
        )
        b_adjustments = [
            adj for adj in result["adjustments"] if adj["workshop"] == "B"
        ]
        self.assertTrue(b_adjustments)
        # after the restore, B's current receivable equals the original line
        account = st.account_view("B")["account"]
        original_line = next(
            line for line in bill["lines"] if line["workshop"] == "B"
        )
        self.assertEqual(
            original_line["amount"]["cents"],
            account["months"][0]["receivable"]["cents"],
        )
        view = st.get_bill(bill["id"])["bill"]
        self.assertEqual(
            view["current_receivable"]["cents"] - view["total"]["cents"],
            view["adjustment_total"]["cents"],
        )


if __name__ == "__main__":
    unittest.main()
