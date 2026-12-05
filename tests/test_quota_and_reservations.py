"""Monthly quota, reservation priority, idempotent receipts."""

import unittest
from fractions import Fraction

from helpers import receive, setup_base

from paperstation.model import StationError


class QuotaTests(unittest.TestCase):
    def test_over_quota_feed_is_refused_with_breakdown(self):
        st = setup_base()
        st.set_quota("A", {"month": "2026-12", "load_limit": "5"})
        intake = receive(st, "A", "100", "10", verify=("100", "10"))
        with self.assertRaises(StationError) as ctx:
            st.feed_intake(intake, {"cycle_id": "cyc-1"})
        self.assertEqual("quota_exceeded", ctx.exception.code)
        self.assertEqual(Fraction(5), ctx.exception.details["shortfalls"][0]["short_by"])

    def test_quota_is_per_month(self):
        st = setup_base()
        st.create_cycle({"id": "cyc-jan", "month": "2026-11",
                         "volume_capacity": "1000", "load_capacity": "100"})
        intake = receive(st, "A", "100", "100", verify=("100", "100"))
        st.feed_intake(intake, {"cycle_id": "cyc-jan"})
        self.assertEqual(Fraction(100), st.quota_used("A", "2026-11"))
        self.assertEqual(Fraction(0), st.quota_used("A", "2026-12"))

    def test_reserved_quota_is_not_consumed_and_not_double_counted(self):
        st = setup_base()
        intake = receive(st, "A", "100", "30", verify=("100", "30"), stage="slot-1")
        reservation = st.create_reservation(
            "cyc-1", {"kind": "slot_transfer", "slot_id": "slot-1", "volume": "50"}
        )["reservation"]
        self.assertEqual(Fraction(0), st.quota_used("A", "2026-12"))
        self.assertEqual(Fraction(15), st.quota_reserved("A", "2026-12"))
        self.assertEqual(Fraction(85), st.quota_available("A", "2026-12"))
        st.release_reservation(reservation["id"], {"reason": "取消计划"})
        self.assertEqual(Fraction(0), st.quota_reserved("A", "2026-12"))
        self.assertEqual(Fraction(0), st.quota_used("A", "2026-12"))

    def test_staged_mix_never_bills_before_pool_entry(self):
        st = setup_base()
        receive(st, "A", "100", "90", verify=("100", "30"), stage="slot-1")
        receive(st, "B", "100", "90", verify=("100", "30"), stage="slot-1")
        self.assertEqual(Fraction(0), st.quota_used("A", "2026-12"))
        st.withdraw_slot({"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "200"})
        # withdrawn material is in the pool: 100 each volume, 30 each load.
        self.assertEqual(Fraction(30), st.quota_used("A", "2026-12"))
        self.assertEqual(Fraction(30), st.quota_used("B", "2026-12"))


class ReservationTests(unittest.TestCase):
    def test_reservation_blocks_a_second_slot_plan(self):
        st = setup_base()
        receive(st, "A", "100", "10", verify=("100", "10"), stage="slot-1")
        st.create_reservation(
            "cyc-1", {"kind": "slot_transfer", "slot_id": "slot-1", "volume": "40"}
        )
        self.assertEqual(receive, receive)
        with self.assertRaises(StationError) as ctx:
            st.create_reservation(
                "cyc-1", {"kind": "slot_transfer", "slot_id": "slot-1", "volume": "10"}
            )
        self.assertEqual("slot_has_reservation", ctx.exception.code)

    def test_reservation_holds_cycle_capacity(self):
        st = setup_base()
        receive(st, "A", "700", "10", verify=("700", "10"), stage="slot-1")
        receive(st, "B", "700", "10", verify=("700", "10"), stage="slot-1")
        st.create_reservation(
            "cyc-1", {"kind": "slot_transfer", "slot_id": "slot-1", "volume": "300"}
        )
        view = st.cycle_view(st.cycle("cyc-1"))
        self.assertEqual(Fraction(300), view["reserved_volume"])
        self.assertEqual(Fraction(700), view["remaining_volume"])

    def test_fulfilling_a_reservation_does_not_double_deduct(self):
        st = setup_base()
        receive(st, "A", "500", "10", verify=("500", "10"), stage="slot-1")
        receive(st, "B", "500", "10", verify=("500", "10"), stage="slot-1")
        r = st.create_reservation(
            "cyc-1", {"kind": "slot_transfer", "slot_id": "slot-1", "volume": "400"}
        )["reservation"]
        result = st.withdraw_slot(
            {"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "400",
             "reservation_id": r["id"]}
        )
        view = result["cycle"]
        self.assertEqual(Fraction(400), view["used_volume"])
        self.assertEqual(Fraction(0), view["reserved_volume"])
        self.assertEqual(Fraction(600), view["remaining_volume"])
        self.assertEqual("consumed", result["reservation"]["status"])

    def test_direct_reservation_can_be_fulfilled(self):
        st = setup_base()
        intake = receive(st, "A", "100", "10", verify=("100", "10"))
        r = st.create_reservation(
            "cyc-1", {"kind": "direct", "intake_id": intake}
        )["reservation"]
        result = st.feed_reservation(r["id"], {})
        self.assertEqual(Fraction(100), result["cycle"]["used_volume"])
        self.assertEqual(Fraction(10), result["cycle"]["used_load"])


class IdempotencyTests(unittest.TestCase):
    def test_duplicate_feed_receipt_is_not_booked_twice(self):
        st = setup_base()
        intake = receive(st, "A", "100", "10", verify=("100", "10"))
        body = {"cycle_id": "cyc-1", "receipt": "r-feed-1"}
        st.feed_intake(intake, body)
        st.feed_intake(intake, body)
        self.assertEqual(Fraction(100), st.cycle_used(st.cycle("cyc-1"))[0])
        self.assertEqual(Fraction(10), st.quota_used("A", "2026-12"))

    def test_duplicate_withdrawal_receipt_is_not_booked_twice(self):
        st = setup_base()
        receive(st, "A", "100", "10", verify=("100", "10"), stage="slot-1")
        body = {"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "40",
                "receipt": "r-w-1"}
        st.withdraw_slot(body)
        st.withdraw_slot(body)
        self.assertEqual(Fraction(40), st.cycle_used(st.cycle("cyc-1"))[0])
        self.assertEqual(Fraction(60), st.slot_composition("slot-1")["A"][0])

    def test_receipt_reuse_with_different_payload_is_rejected(self):
        st = setup_base()
        receive(st, "A", "100", "10", verify=("100", "10"))
        receive(st, "B", "100", "10", verify=("100", "10"), receipt="dup-1")
        with self.assertRaises(StationError) as ctx:
            st.create_intake({"workshop": "C", "volume": "100", "load": "10",
                              "receipt": "dup-1"})
        self.assertEqual("receipt_conflict", ctx.exception.code)

    def test_unresolved_review_is_not_resolved_by_duplicate_receipt(self):
        st = setup_base()
        item = st.open_review("manual", {"note": "x"})
        body = {"resolution": "已核对", "receipt": "rv-1"}
        st.resolve_review(item.id, body)
        st.resolve_review(item.id, body)
        self.assertEqual("resolved", st.reviews[item.id].status)


if __name__ == "__main__":
    unittest.main()
