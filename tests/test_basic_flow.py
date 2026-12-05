"""Direct pool feed, slot staging, proportional withdrawal."""

import unittest
from fractions import Fraction

from helpers import receive, setup_base

from paperstation.model import StationError
from paperstation.station import alloc_total


class DirectFeedTests(unittest.TestCase):
    def test_declared_value_is_not_used_until_verified(self):
        st = setup_base()
        intake = receive(st, "A", "100", "10")
        with self.assertRaises(StationError) as ctx:
            st.feed_intake(intake, {"cycle_id": "cyc-1"})
        self.assertEqual("intake_not_verified", ctx.exception.code)
        self.assertEqual(Fraction(0), st.cycle_used(st.cycle("cyc-1"))[0])

    def test_feed_uses_confirmed_measurement(self):
        st = setup_base()
        intake = receive(st, "A", "100", "10", verify=("90", "9"))
        st.feed_intake(intake, {"cycle_id": "cyc-1"})
        volume, load = st.cycle_used(st.cycle("cyc-1"))
        self.assertEqual(Fraction(90), volume)
        self.assertEqual(Fraction(9), load)

    def test_quota_counts_only_load_actually_in_pool(self):
        st = setup_base()
        intake = receive(st, "A", "100", "10", verify=("90", "9"))
        st.feed_intake(intake, {"cycle_id": "cyc-1"})
        self.assertEqual(Fraction(9), st.quota_used("A", "2026-12"))

    def test_pending_or_staged_load_is_not_billed(self):
        st = setup_base()
        receive(st, "A", "100", "10", verify=("90", "9"), stage="slot-1")
        self.assertEqual(Fraction(0), st.quota_used("A", "2026-12"))
        self.assertEqual(Fraction(0), st.quota_reserved("A", "2026-12"))
        self.assertEqual(Fraction(9), st.slot_composition("slot-1")["A"][1])

    def test_capacity_adjustable_before_open_but_not_after(self):
        st = setup_base()
        st.resize_cycle("cyc-1", {"volume_capacity": "500"})
        self.assertEqual(Fraction(500), st.cycle("cyc-1").volume_capacity)
        st.open_cycle("cyc-1", {})
        with self.assertRaises(StationError) as ctx:
            st.resize_cycle("cyc-1", {"volume_capacity": "900"})
        self.assertEqual("cycle_opened", ctx.exception.code)

    def test_already_fed_amount_survives_resize_and_deducts_from_new_remainder(self):
        st = setup_base()
        intake = receive(st, "A", "100", "10", verify=("100", "10"))
        st.feed_intake(intake, {"cycle_id": "cyc-1"})
        st.resize_cycle("cyc-1", {"volume_capacity": "200", "load_capacity": "50"})
        view = st.cycle_view(st.cycle("cyc-1"))
        self.assertEqual(Fraction(100), view["used_volume"])
        self.assertEqual(Fraction(100), view["remaining_volume"])
        self.assertEqual(Fraction(40), view["remaining_load"])

    def test_shrinking_below_used_creates_over_limit_and_blocks_new_material(self):
        st = setup_base()
        intake = receive(st, "A", "100", "10", verify=("100", "10"))
        st.feed_intake(intake, {"cycle_id": "cyc-1"})
        result = st.resize_cycle("cyc-1", {"volume_capacity": "50"})
        self.assertIsNotNone(result["over_limit"])
        self.assertTrue(st.cycle("cyc-1").blocked)
        other = receive(st, "B", "10", "1", verify=("10", "1"))
        with self.assertRaises(StationError) as ctx:
            st.feed_intake(other, {"cycle_id": "cyc-1"})
        self.assertEqual("cycle_blocked", ctx.exception.code)
        orders = st.list_over_limits("cyc-1")["over_limits"]
        self.assertEqual(1, len(orders))

    def test_cycle_capacity_limits_both_dimensions(self):
        st = setup_base()
        a = receive(st, "A", "600", "1", verify=("600", "1"))
        st.feed_intake(a, {"cycle_id": "cyc-1"})
        b = receive(st, "B", "600", "1", verify=("600", "1"))
        with self.assertRaises(StationError) as ctx:
            st.feed_intake(b, {"cycle_id": "cyc-1"})
        self.assertEqual("capacity_exceeded", ctx.exception.code)


class ProportionalWithdrawalTests(unittest.TestCase):
    def test_withdrawal_moves_each_workshop_share_proportionally(self):
        st = setup_base()
        a = receive(st, "A", "100", "10", verify=("100", "10"), stage="slot-1")
        b = receive(st, "B", "300", "30", verify=("300", "30"), stage="slot-1")
        slot_total = alloc_total(st.slot_composition("slot-1"))
        self.assertEqual((Fraction(400), Fraction(40)), slot_total)

        result = st.withdraw_slot(
            {"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "200"}
        )
        breakdown = {
            item["workshop"]: item for item in result["withdrawal"]["breakdown"]
        }
        self.assertEqual(Fraction(50), breakdown["A"]["volume"])
        self.assertEqual(Fraction(5), breakdown["A"]["load"])
        self.assertEqual(Fraction(150), breakdown["B"]["volume"])
        self.assertEqual(Fraction(15), breakdown["B"]["load"])

        remaining = st.slot_composition("slot-1")
        self.assertEqual(Fraction(50), remaining["A"][0])
        self.assertEqual(Fraction(150), remaining["B"][0])
        self.assertEqual(Fraction(5), st.quota_used("A", "2026-12"))
        self.assertEqual(Fraction(15), st.quota_used("B", "2026-12"))

    def test_cannot_pick_one_workshops_raw_water(self):
        st = setup_base()
        receive(st, "A", "100", "10", verify=("100", "10"), stage="slot-1")
        receive(st, "B", "100", "50", verify=("100", "50"), stage="slot-1")
        st.withdraw_slot({"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "100"})
        breakdown = st.withdraw_slot(
            {"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "100"}
        )["withdrawal"]["breakdown"]
        shops = {item["workshop"] for item in breakdown}
        self.assertEqual({"A", "B"}, shops)

    def test_second_withdrawal_after_first_keeps_ratio(self):
        st = setup_base()
        receive(st, "A", "100", "10", verify=("100", "10"), stage="slot-1")
        receive(st, "B", "200", "40", verify=("200", "40"), stage="slot-1")
        st.withdraw_slot({"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "120"})
        # remaining A=70 B=140 (ratio preserved), so a 105 withdrawal is 35/70.
        second = st.withdraw_slot(
            {"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "105"}
        )
        pieces = {i["workshop"]: i for i in second["withdrawal"]["breakdown"]}
        self.assertEqual(Fraction(35), pieces["A"]["volume"])
        self.assertEqual(Fraction(70), pieces["B"]["volume"])
        self.assertEqual(Fraction(3.5) if False else Fraction(7, 2), pieces["A"]["load"])
        self.assertEqual(Fraction(14), pieces["B"]["load"])

    def test_third_decimal_rations_are_exact_rationals(self):
        st = setup_base()
        receive(st, "A", "1", "1", verify=("1", "1"), stage="slot-1")
        receive(st, "B", "1", "2", verify=("1", "2"), stage="slot-1")
        receive(st, "C", "1", "3", verify=("1", "3"), stage="slot-1")
        st.withdraw_slot({"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "1"})
        comp = st.slot_composition("slot-1")
        self.assertEqual(Fraction(2, 3), comp["A"][0])
        self.assertEqual(Fraction(2, 3), comp["B"][0])
        self.assertEqual(Fraction(1, 3) if False else Fraction(2, 3), comp["C"][0])
        total_volume, total_load = alloc_total(comp)
        self.assertEqual(Fraction(2), total_volume)
        self.assertEqual(Fraction(4), total_load)
        # A's remaining load is 1 - 1/3 = 2/3 exactly
        self.assertEqual(Fraction(2, 3), comp["A"][1])

    def test_withdrawal_larger_than_slot_is_refused(self):
        st = setup_base()
        receive(st, "A", "100", "10", verify=("100", "10"), stage="slot-1")
        with self.assertRaises(StationError) as ctx:
            st.withdraw_slot(
                {"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "100.5"}
            )
        self.assertEqual("slot_insufficient", ctx.exception.code)


if __name__ == "__main__":
    unittest.main()
