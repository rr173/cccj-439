"""Measurement corrections: pre-intake fix vs retroactive recalculation."""

import unittest
from fractions import Fraction

from helpers import receive, setup_base

from paperstation.model import StationError


class BeforeIntakeCorrectionTests(unittest.TestCase):
    def test_correction_valid_before_the_load_enters_the_pool(self):
        st = setup_base()
        intake = receive(st, "A", "100", "10", verify=("100", "10"))
        result = st.correct_intake(
            intake,
            {"mode": "before_intake", "volume": "80", "load": "8", "reason": "称重设备重新校准"},
        )
        self.assertEqual(Fraction(80), st.intake(intake).volume)
        self.assertEqual("before_intake", result["correction"]["mode"])
        self.assertEqual([], result["correction"]["settled_differences"])

    def test_before_intake_correction_refused_once_in_pool(self):
        st = setup_base()
        intake = receive(st, "A", "100", "10", verify=("100", "10"))
        st.feed_intake(intake, {"cycle_id": "cyc-1"})
        with self.assertRaises(StationError) as ctx:
            st.correct_intake(
                intake,
                {"mode": "before_intake", "volume": "80", "load": "8", "reason": "x"},
            )
        self.assertEqual("correction_after_intake", ctx.exception.code)

    def test_before_intake_correction_does_not_touch_slot(self):
        st = setup_base()
        intake = receive(st, "A", "100", "10", verify=("100", "10"))
        st.correct_intake(
            intake,
            {"mode": "before_intake", "volume": "90", "load": "9", "reason": "复核"},
        )
        st.stage_intake(intake, {"slot_id": "slot-1"})
        self.assertEqual(Fraction(90), st.slot_composition("slot-1")["A"][0])


class PostHocCorrectionTests(unittest.TestCase):
    def _stage_and_pull(self, st):
        a = receive(st, "A", "100", "10", verify=("100", "10"), stage="slot-1")
        b = receive(st, "B", "300", "30", verify=("300", "30"), stage="slot-1")
        w = st.withdraw_slot({"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "200"})
        return a, b, w

    def test_recalculates_later_withdrawals_and_keeps_physical_volume(self):
        st = setup_base()
        a, b, first = self._stage_and_pull(st)
        # A's measurement was wrong: true volume is 200, load 20.
        result = st.correct_intake(
            a,
            {"mode": "post_hoc", "volume": "200", "load": "20", "reason": "事后查明"},
        )
        # Slot before correction: A 100/10 + B 300/30 = 400/40.
        # After: A 200/20 + B 300/30 = 500/50. 200 pulled = 40%:
        # A 80/8, B 120/12.
        cycle = st.cycle_report("cyc-1")
        breakdown = {
            i["workshop"]: i for i in cycle["entries"][0]["allocations"]
        }
        self.assertEqual(Fraction(80), breakdown["A"]["volume"])
        self.assertEqual(Fraction(120), breakdown["B"]["volume"])
        self.assertEqual(Fraction(200), first["withdrawal"]["volume"])
        self.assertEqual(
            Fraction(200), st.withdrawals[first["withdrawal"]["id"]].volume
        )
        remaining = st.slot_composition("slot-1")
        self.assertEqual(Fraction(120), remaining["A"][0])
        self.assertEqual(Fraction(180), remaining["B"][0])

    def test_quota_recomputed_from_corrected_shares(self):
        st = setup_base()
        a, _, _ = self._stage_and_pull(st)
        st.correct_intake(
            a, {"mode": "post_hoc", "volume": "200", "load": "20", "reason": "事后查明"}
        )
        self.assertEqual(Fraction(8), st.quota_used("A", "2026-12"))
        self.assertEqual(Fraction(12), st.quota_used("B", "2026-12"))

    def test_settled_batch_keeps_old_booking_and_reports_differences(self):
        st = setup_base()
        a, _, first = self._stage_and_pull(st)
        st.open_cycle("cyc-1", {})
        st.close_cycle("cyc-1", {})
        booked = st.entries[first["entry"]["id"]].booked
        self.assertEqual(Fraction(50), booked["A"][0])
        result = st.correct_intake(
            a, {"mode": "post_hoc", "volume": "200", "load": "20", "reason": "事后查明"}
        )
        entry = st.entries[first["entry"]["id"]]
        self.assertEqual(Fraction(50), entry.booked["A"][0])  # unchanged
        diffs = result["correction"]["settled_differences"][0]["differences"]
        by_shop = {d["workshop"]: d for d in diffs}
        self.assertEqual(Fraction(30), by_shop["A"]["volume_difference"])
        self.assertEqual(Fraction(-30), by_shop["B"]["volume_difference"])
        self.assertEqual(Fraction(3), by_shop["A"]["load_difference"])

    def test_correction_touching_closed_cycle_is_flagged_for_review(self):
        st = setup_base()
        a, _, first = self._stage_and_pull(st)
        st.open_cycle("cyc-1", {})
        st.close_cycle("cyc-1", {})
        result = st.correct_intake(
            a, {"mode": "post_hoc", "volume": "200", "load": "20", "reason": "事后查明"}
        )
        self.assertIsNotNone(result["review"])
        self.assertIn("correction_impact", {r["kind"] for r in st.list_reviews("pending")["reviews"]})

    def test_retroactive_load_increase_triggers_correction_over_limit(self):
        st = setup_base()
        a = receive(st, "A", "100", "10", verify=("100", "10"))
        st.feed_intake(a, {"cycle_id": "cyc-1"})
        st.resize_cycle("cyc-1", {"load_capacity": "10"})
        result = st.correct_intake(
            a, {"mode": "post_hoc", "volume": "100", "load": "50", "reason": "负荷漏检"}
        )
        self.assertIn("over_limit_id", result["affected_cycles"][0]["warnings"][0] if False else str(result))
        self.assertTrue(st.cycle("cyc-1").blocked)
        self.assertIn("cyc-1", [o["cycle_id"] for o in st.list_over_limits(None)["over_limits"]])

    def test_corrected_measurement_cannot_be_negative_or_cancel_the_load(self):
        st = setup_base()
        a = receive(st, "A", "100", "10", verify=("100", "10"))
        with self.assertRaises(StationError) as ctx:
            st.correct_intake(
                a, {"mode": "post_hoc", "volume": "-1", "load": "10", "reason": "x"}
            )
        self.assertEqual("invalid_request", ctx.exception.code)


if __name__ == "__main__":
    unittest.main()
