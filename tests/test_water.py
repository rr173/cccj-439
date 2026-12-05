"""Tests for the reclaimed-effluent reuse business (达标出水回用).

Covers the full Chinese spec:

* saleable batches registered against *closed* cycles with unique batch
  numbers, ordinary/high grade and positive integer liter stock;
* point/shift loading slots (one batch + cap per point per shift), same
  batch shared across points/shifts, monotonic station-advanced shifts and
  current/future-only registration;
* workshop commitments with grade, integer liters and inclusive shift
  windows, high-grade substitution, and confirmation only when the new
  request plus every existing unexpired commitment is fully coverable;
* batch loss limited to stock not occupied by open loadings; FIFO
  preservation by confirmation order under shortage;
* dispatcher per-order columns (delivered / occupied / arrangeable / short /
  overdue) and the batch/point/shift/liter remaining arrangement;
* two-step truck release: open reserves batch stock AND shift cap with the
  same FIFO preservation gate used after loss; complete records actual
  liters (zero allowed, never above the open max) and returns the rest;
* shift advance blocked while trucks are loading; last-shift expiry freezes
  overdue amounts that later stock never rewrites;
* receipt idempotency/conflict, HTTP surface, WAL restart with an open
  truck resumable, and concurrency that never over-uses stock or caps.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paperstation.http_app import build_server  # noqa: E402
from paperstation.model import StationError  # noqa: E402
from paperstation.service import Station  # noqa: E402

CYCLE = "cyc-water"


# ---------------------------------------------------------------------------
# scenario helpers
# ---------------------------------------------------------------------------

def new_station() -> Station:
    st = Station(precision=6)
    st.create_workshop({"id": "PAPER-A", "name": "清泉纸作坊"})
    st.create_workshop({"id": "PAPER-B", "name": "再造纸坊"})
    st.create_cycle(
        {"id": CYCLE, "month": "2026-12",
         "volume_capacity": "100000", "load_capacity": "10000"}
    )
    st.open_cycle(CYCLE, {})
    st.close_cycle(CYCLE, {})
    return st


def add_batch(st: Station, no: str, liters: int, grade: str = "ordinary",
              cycle: str = CYCLE, receipt=None) -> dict:
    body = {"cycle_id": cycle, "batch_no": no, "grade": grade, "liters": liters}
    if receipt:
        body["receipt"] = receipt
    return st.register_water_batch(body)["batch"]


def add_slot(st: Station, point: str, shift: int, batch: str, cap: int,
             receipt=None) -> dict:
    body = {"point_id": point, "shift": shift, "batch_no": batch, "cap_liters": cap}
    if receipt:
        body["receipt"] = receipt
    return st.register_loading_slot(body)["slot"]


def add_commitment(st: Station, workshop: str, liters: int, start: int, end: int,
                   grade: str = "ordinary", receipt=None) -> dict:
    body = {
        "workshop": workshop, "grade": grade, "liters": liters,
        "start_shift": start, "end_shift": end,
    }
    if receipt:
        body["receipt"] = receipt
    return st.create_water_commitment(body)["commitment"]


def open_truck(st: Station, cid: str, point: str, max_liters: int,
                receipt=None) -> dict:
    body = {"commitment_id": cid, "point_id": point, "max_liters": max_liters}
    if receipt:
        body["receipt"] = receipt
    return st.open_water_loading(body)["loading"]


def complete_truck(st: Station, lid: str, actual: int, receipt=None) -> dict:
    body = {"actual_liters": actual}
    if receipt:
        body["receipt"] = receipt
    return st.complete_water_loading(lid, body)


def expect_error(testcase: unittest.TestCase, fn, code: str):
    try:
        fn()
    except StationError as exc:
        testcase.assertEqual(
            code, exc.code,
            f"expected {code}, got {exc.code}: {exc.message} details={exc.details}",
        )
        return exc
    testcase.fail(f"expected StationError {code}, but the call succeeded")


def row_for(st: Station, cid: str) -> dict:
    return st.get_water_commitment(cid)["commitment"]


# ---------------------------------------------------------------------------
# registration rules
# ---------------------------------------------------------------------------

class RegistrationTests(unittest.TestCase):
    def test_batch_requires_closed_cycle(self):
        st = Station()
        st.create_cycle({"id": "c-planned", "month": "2026-12",
                         "volume_capacity": "10", "load_capacity": "10"})
        expect_error(
            self,
            lambda: st.register_water_batch(
                {"cycle_id": "c-planned", "batch_no": "B1",
                 "grade": "ordinary", "liters": 10}),
            "cycle_not_closed",
        )
        st.open_cycle("c-planned", {})
        expect_error(
            self,
            lambda: st.register_water_batch(
                {"cycle_id": "c-planned", "batch_no": "B1",
                 "grade": "ordinary", "liters": 10}),
            "cycle_not_closed",
        )
        st.close_cycle("c-planned", {})
        batch = st.register_water_batch(
            {"cycle_id": "c-planned", "batch_no": "B1",
             "grade": "high", "liters": 10})["batch"]
        self.assertEqual("high", batch["grade"])
        self.assertEqual("高等级", batch["grade_label"])
        self.assertEqual(10, batch["remaining_liters"])

    def test_batch_number_unique_and_integer_liters(self):
        st = new_station()
        add_batch(st, "B1", 100)
        expect_error(self, lambda: add_batch(st, "B1", 50), "batch_exists")
        for bad in (0, -3, 1.5, "12.5", "abc", True):
            expect_error(
                self,
                lambda bad=bad: st.register_water_batch(
                    {"cycle_id": CYCLE, "batch_no": f"B-{bad}",
                     "grade": "ordinary", "liters": bad}),
                "invalid_request",
            )
        # integral digit strings are accepted like the sludge integer weights
        self.assertEqual(7, add_batch(st, "B2", "7")["liters"])

    def test_grade_aliases_and_invalid_grade(self):
        st = new_station()
        self.assertEqual("high", add_batch(st, "BH", 10, "高等级")["grade"])
        self.assertEqual("ordinary", add_batch(st, "BO", 10, "普通")["grade"])
        expect_error(
            self,
            lambda: st.register_water_batch(
                {"cycle_id": CYCLE, "batch_no": "BX",
                 "grade": "tritium", "liters": 1}),
            "invalid_request",
        )

    def test_loading_slot_rules(self):
        st = new_station()
        add_batch(st, "B1", 1000)
        # current shift is 1: current and future registrations allowed
        slot = add_slot(st, "bay-1", 1, "B1", 300)
        self.assertEqual(300, slot["remaining_cap_liters"])
        add_slot(st, "bay-1", 2, "B1", 400)
        add_slot(st, "bay-2", 1, "B1", 100)  # same batch, another point
        add_slot(st, "bay-3", 5, "B1", 50)   # same batch, another shift
        # one designation per point+shift
        expect_error(self, lambda: add_slot(st, "bay-1", 1, "B1", 1),
                     "loading_slot_exists")
        # unknown batch / bad cap / bad shift
        expect_error(self, lambda: add_slot(st, "bay-9", 1, "NOPE", 10),
                     "not_found")
        expect_error(self, lambda: add_slot(st, "bay-9", 1, "B1", 0),
                     "invalid_request")
        expect_error(self, lambda: add_slot(st, "bay-9", 0, "B1", 10),
                     "invalid_request")
        # after advancing, the old shift cannot be registered
        st.advance_water_shift({})
        self.assertEqual(2, st.water_shift)
        expect_error(self, lambda: add_slot(st, "bay-old", 1, "B1", 10),
                     "shift_in_past")
        # explicit target must be exactly current + 1
        expect_error(self, lambda: st.advance_water_shift({"shift": 9}),
                     "shift_not_next")
        # point query lists all its slots ordered by shift
        point = st.get_loading_point("bay-1")
        self.assertEqual("bay-1", point["point_id"])
        self.assertEqual([1, 2], [s["shift"] for s in point["slots"]])

    def test_workshop_must_exist(self):
        st = new_station()
        add_batch(st, "B1", 100)
        add_slot(st, "p1", 1, "B1", 100)
        expect_error(
            self,
            lambda: add_commitment(st, "GHOST", 10, 1, 2),
            "not_found",
        )


# ---------------------------------------------------------------------------
# commitment confirmation and the coverage engine
# ---------------------------------------------------------------------------

class ConfirmationTests(unittest.TestCase):
    def test_happy_confirmation_builds_deterministic_arrangement(self):
        st = new_station()
        add_batch(st, "O1", 1000, "ordinary")
        add_slot(st, "p1", 1, "O1", 600)
        add_slot(st, "p2", 2, "O1", 400)
        c = add_commitment(st, "PAPER-A", 700, 1, 2)
        self.assertEqual("active", c["status"])
        self.assertEqual(0, c["short_liters"])
        self.assertEqual(700, c["arrangeable_liters"])
        self.assertEqual(
            [("p1", 1, 600), ("p2", 2, 100)],
            [(l["point_id"], l["shift"], l["liters"]) for l in c["arrangement"]],
        )
        report = st.dispatch_report()
        self.assertEqual(2, len(report["arrangement"]))
        self.assertEqual(700, report["summary"]["arrangement_liters"])

    def test_high_grade_can_serve_ordinary_demand(self):
        st = new_station()
        add_batch(st, "H1", 400, "high")
        add_slot(st, "p1", 1, "H1", 400)
        c = add_commitment(st, "PAPER-A", 100, 1, 3, grade="ordinary")
        self.assertEqual("high", c["arrangement"][0]["batch_grade"])
        self.assertEqual(100, c["arrangeable_liters"])

    def test_high_demand_cannot_use_ordinary_batch(self):
        st = new_station()
        add_batch(st, "O1", 100, "ordinary")
        add_slot(st, "p1", 1, "O1", 100)
        err = expect_error(
            self,
            lambda: add_commitment(st, "PAPER-A", 50, 1, 3, grade="high"),
            "commitment_not_fully_coverable",
        )
        self.assertEqual(0, err.details["candidate"]["coverable_liters"])
        self.assertEqual(50, err.details["candidate"]["short_liters"])
        # nothing was persisted
        self.assertEqual(0, len(st.water_commitments))

    def test_confirmation_requires_all_existing_unexpired_orders_coverable(self):
        st = new_station()
        add_batch(st, "O1", 100, "ordinary")
        add_slot(st, "p1", 1, "O1", 100)
        c1 = add_commitment(st, "PAPER-A", 60, 1, 3)
        c2 = add_commitment(st, "PAPER-B", 40, 1, 2)
        # loss leaves 60 -> FIFO protects c1 only, c2 is short 40
        st.report_water_loss("O1", {"liters": 40})
        rows = {c["id"]: c for c in st.dispatch_report()["commitments"]}
        self.assertEqual(60, rows[c1["id"]]["arrangeable_liters"])
        self.assertEqual(40, rows[c2["id"]]["short_liters"])
        # a new commitment cannot be confirmed while c2 is uncovered
        err = expect_error(
            self, lambda: add_commitment(st, "PAPER-A", 10, 1, 2),
            "commitment_not_fully_coverable",
        )
        uncovered = {p["commitment_id"] for p in err.details["uncovered_commitments"]}
        self.assertIn(c2["id"], uncovered)
        self.assertEqual(2, len(st.water_commitments))  # rejected candidate absent
        # replenishing stock restores coverage and allows a new confirmation
        add_batch(st, "O2", 100, "ordinary")
        add_slot(st, "p2", 1, "O2", 100)
        c3 = add_commitment(st, "PAPER-A", 10, 1, 2)
        self.assertEqual(10, c3["arrangeable_liters"])

    def test_candidate_is_evaluated_last_in_fifo_order(self):
        # Regression: the confirmation dry-run must place the new request
        # after every persisted commitment in confirmation order, even when
        # an earlier order already has open truck occupancy.
        st = new_station()
        add_batch(st, "B1", 1000, "ordinary")
        add_slot(st, "p1", 1, "B1", 1000)
        c1 = add_commitment(st, "PAPER-A", 300, 1, 2)
        open_truck(st, c1["id"], "p1", 200)  # 200 occupied, 100 planned
        c2 = add_commitment(st, "PAPER-B", 500, 1, 2)  # 300 + 500 = 800
        # 201 more exceeds the 200 free liters; the NEW order must be the one
        # reported short, not an earlier commitment jumped by the dry run.
        err = expect_error(
            self, lambda: add_commitment(st, "PAPER-B", 201, 1, 2),
            "commitment_not_fully_coverable",
        )
        self.assertEqual(1, err.details["candidate"]["short_liters"])
        real_uncovered = [
            p for p in err.details["uncovered_commitments"]
            if p["commitment_id"] != "__candidate__"
        ]
        self.assertEqual([], real_uncovered)
        self.assertEqual(2, len(st.water_commitments))
        # exactly the remaining 200 is confirmable
        c3 = add_commitment(st, "PAPER-B", 200, 1, 2)
        self.assertEqual(200, c3["arrangeable_liters"])
        self.assertEqual(3, len(st.water_commitments))

    def test_window_ending_before_current_shift_rejected(self):
        st = new_station()
        add_batch(st, "O1", 100, "ordinary")
        add_slot(st, "p1", 1, "O1", 100)
        add_slot(st, "p1", 2, "O1", 100)
        st.advance_water_shift({})  # current = 2
        expect_error(
            self, lambda: add_commitment(st, "PAPER-A", 10, 1, 1),
            "commitment_window_passed",
        )
        # a window covering the current shift with a registered slot is fine
        c = add_commitment(st, "PAPER-A", 10, 2, 2)
        self.assertEqual(2, c["end_shift"])

    def test_receipt_idempotency_and_conflict(self):
        st = new_station()
        add_batch(st, "O1", 100, "ordinary")
        add_slot(st, "p1", 1, "O1", 100)
        body = {"workshop": "PAPER-A", "grade": "ordinary", "liters": 20,
                "start_shift": 1, "end_shift": 2, "receipt": "req-1"}
        first = st.create_water_commitment(body)
        second = st.create_water_commitment(dict(body))
        self.assertEqual(first["commitment"]["id"], second["commitment"]["id"])
        self.assertEqual(1, len(st.water_commitments))
        conflict_body = dict(body, liters=21)
        expect_error(self, lambda: st.create_water_commitment(conflict_body),
                     "receipt_conflict")


# ---------------------------------------------------------------------------
# loss, FIFO shortage and dispatcher columns
# ---------------------------------------------------------------------------

class LossAndDispatchTests(unittest.TestCase):
    def _fifo_setup(self):
        st = new_station()
        add_batch(st, "O1", 100, "ordinary")
        add_slot(st, "p1", 1, "O1", 100)
        add_slot(st, "p1", 2, "O1", 100)
        c1 = add_commitment(st, "PAPER-A", 60, 1, 3)
        c2 = add_commitment(st, "PAPER-B", 40, 1, 2)
        return st, c1, c2

    def test_loss_protects_earlier_commitment_and_lists_shortage(self):
        st, c1, c2 = self._fifo_setup()
        result = st.report_water_loss("O1", {"liters": 40, "reason": "渗漏报损"})
        self.assertEqual(40, result["batch"]["loss_liters"])
        self.assertEqual(60, result["batch"]["remaining_liters"])
        rows = {c["id"]: c for c in result["dispatch"]["commitments"]}
        r1, r2 = rows[c1["id"]], rows[c2["id"]]
        self.assertEqual((0, 0, 60, 0),
                         (r1["delivered_liters"], r1["occupied_liters"],
                          r1["arrangeable_liters"], r1["short_liters"]))
        self.assertEqual((0, 0, 0, 40),
                         (r2["delivered_liters"], r2["occupied_liters"],
                          r2["arrangeable_liters"], r2["short_liters"]))
        # identity for every active order
        for c in result["dispatch"]["commitments"]:
            self.assertEqual(
                c["liters"],
                c["delivered_liters"] + c["occupied_liters"]
                + c["arrangeable_liters"] + c["short_liters"]
                + c["overdue_liters"],
            )
        # arrangement only carries the FIFO-preserved 60 of c1
        self.assertEqual([c1["id"]], [l["commitment_id"] for l in result["dispatch"]["arrangement"]])
        self.assertEqual(60, sum(l["liters"] for l in result["dispatch"]["arrangement"]))

    def test_loss_cannot_deduct_occupied_stock(self):
        st, c1, c2 = self._fifo_setup()
        st.report_water_loss("O1", {"liters": 40})  # free stock now 60
        # more loss than the 60 unoccupied liters is rejected wholesale
        expect_error(self, lambda: st.report_water_loss("O1", {"liters": 61}),
                     "loss_exceeds_unoccupied")
        # c1 opens its full preserved 60 -> those liters are now occupied
        loading = open_truck(st, c1["id"], "p1", 60, receipt="open-c1")
        expect_error(self, lambda: st.report_water_loss("O1", {"liters": 1}),
                     "loss_exceeds_unoccupied")
        batch = st.get_water_batch("O1")["batch"]
        self.assertEqual(60, batch["reserved_liters"])
        self.assertEqual(0, batch["available_liters"])
        # the loss event history and batch remaining stay consistent
        self.assertEqual(1, len(batch["loss_events"]))
        self.assertEqual(loading["id"], st.list_water_loadings({"status": "open"})["loadings"][0]["id"])

    def test_late_open_is_refused_when_it_breaks_fifo_cover(self):
        st, c1, c2 = self._fifo_setup()
        st.report_water_loss("O1", {"liters": 40})
        # c2 has zero FIFO-preserved liters; even a 1 L open would shrink c1
        err = expect_error(
            self, lambda: open_truck(st, c2["id"], "p1", 40),
            "loading_breaks_priority",
        )
        violations = err.details["violations"]
        self.assertEqual(c1["id"], violations[0]["commitment_id"])
        self.assertEqual(60, violations[0]["before_coverable_liters"])
        self.assertEqual(20, violations[0]["after_coverable_liters"])
        # The 40 L virtual open leaves only 20 batch liters for c1's greedy
        # take, so c1's preserved amount drops from 60 to 20 (lost 40).
        self.assertEqual(40, violations[0]["lost_liters"])
        expect_error(self, lambda: open_truck(st, c2["id"], "p1", 1),
                     "loading_breaks_priority")
        # c1's own open of its preserved amount is allowed
        open_truck(st, c1["id"], "p1", 60)
        # with batch fully reserved, c2 cannot open even against hard checks
        expect_error(self, lambda: open_truck(st, c2["id"], "p1", 10),
                     "batch_stock_exceeded")

    def test_partial_delivery_returns_unused_and_replans(self):
        st = new_station()
        add_batch(st, "O1", 100, "ordinary")
        add_slot(st, "p1", 1, "O1", 30)
        c = add_commitment(st, "PAPER-A", 30, 1, 1)  # last shift is current
        # open 20 (its arrangement line at p1 is 30)
        l1 = open_truck(st, c["id"], "p1", 20)
        detail = row_for(st, c["id"])
        self.assertEqual(20, detail["occupied_liters"])
        self.assertEqual(10, detail["arrangeable_liters"])
        # second truck for the same order within the commitment
        l2 = open_truck(st, c["id"], "p1", 10)
        detail = row_for(st, c["id"])
        self.assertEqual(30, detail["occupied_liters"])
        self.assertEqual(0, detail["arrangeable_liters"])
        # first truck lifts only 15; 5 unused return
        r1 = complete_truck(st, l1["id"], 15, receipt="d1")
        self.assertEqual(15, r1["delivery"]["liters"])
        detail = row_for(st, c["id"])
        # D=15, O=10 (l2), remaining need 5 -> replanned at p1
        self.assertEqual((15, 10, 5, 0),
                         (detail["delivered_liters"], detail["occupied_liters"],
                          detail["arrangeable_liters"], detail["short_liters"]))
        # zero actual is allowed for the second truck? no: l2 max 10; complete 10
        complete_truck(st, l2["id"], 10)
        detail = row_for(st, c["id"])
        self.assertEqual(25, detail["delivered_liters"])
        self.assertEqual(5, detail["arrangeable_liters"])
        # final 5 via a third truck, actual zero path elsewhere
        l3 = open_truck(st, c["id"], "p1", 5)
        complete_truck(st, l3["id"], 5)
        detail = row_for(st, c["id"])
        self.assertEqual(30, detail["delivered_liters"])
        self.assertEqual(0, detail["arrangeable_liters"])
        self.assertEqual(3, len(st.list_water_deliveries()["deliveries"]))
        # the single pickup facts are individually queryable
        first_did = r1["delivery"]["id"]
        fact = st.get_water_delivery(first_did)["delivery"]
        self.assertEqual(15, fact["liters"])
        self.assertEqual(l1["id"], fact["loading_id"])
        batch = st.get_water_batch("O1")["batch"]
        # the batch registered 100 L but this order only drew its 30 L cap
        self.assertEqual(70, batch["remaining_liters"])
        self.assertEqual(30, batch["delivered_liters"])

    def test_zero_actual_delivery_consumes_nothing(self):
        st = new_station()
        add_batch(st, "O1", 50, "ordinary")
        add_slot(st, "p1", 1, "O1", 50)
        c = add_commitment(st, "PAPER-A", 10, 1, 1)
        l = open_truck(st, c["id"], "p1", 10)
        r = complete_truck(st, l["id"], 0)
        self.assertEqual(0, r["delivery"]["liters"])
        self.assertEqual("completed", r["loading"]["status"])
        batch = st.get_water_batch("O1")["batch"]
        self.assertEqual(50, batch["remaining_liters"])
        detail = row_for(st, c["id"])
        self.assertEqual(0, detail["delivered_liters"])
        self.assertEqual(10, detail["arrangeable_liters"])


# ---------------------------------------------------------------------------
# truck two-step validation and lifecycle
# ---------------------------------------------------------------------------

class TruckLifecycleTests(unittest.TestCase):
    def _ready(self):
        st = new_station()
        add_batch(st, "O1", 100, "ordinary")
        add_batch(st, "H1", 40, "high")
        add_slot(st, "p1", 1, "O1", 100)
        add_slot(st, "p2", 1, "H1", 40)
        c = add_commitment(st, "PAPER-A", 50, 1, 2, grade="ordinary")
        ch = add_commitment(st, "PAPER-B", 20, 1, 1, grade="high")
        return st, c, ch

    def test_open_validations(self):
        st, c, ch = self._ready()
        # unknown commitment / point / slot
        expect_error(self, lambda: open_truck(st, "water-commitment-9999", "p1", 10),
                     "not_found")
        expect_error(self, lambda: open_truck(st, c["id"], "ghost", 10),
                     "loading_slot_missing")
        # high-demand order cannot load an ordinary-designated point
        expect_error(self, lambda: open_truck(st, ch["id"], "p1", 10),
                     "grade_mismatch")
        # high order can load the high point (first loading id of the station;
        # the rejected grade attempt allocated no id)
        ok = open_truck(st, ch["id"], "p2", 20)
        self.assertEqual("water-loading-0001", ok["id"])
        # max above the order's remaining commitment quantity
        expect_error(self, lambda: open_truck(st, c["id"], "p1", 51),
                     "commitment_over_reserved")
        # non-positive / non-integer max
        expect_error(self, lambda: st.open_water_loading(
            {"commitment_id": c["id"], "point_id": "p1", "max_liters": 0}),
            "invalid_request")

    def test_complete_validations_and_receipt_replay(self):
        st, c, _ch = self._ready()
        l = open_truck(st, c["id"], "p1", 20, receipt="open-1")
        # unknown loading
        expect_error(self, lambda: st.complete_water_loading("water-loading-9999",
                                                             {"actual_liters": 1}),
                     "not_found")
        # actual above open max
        expect_error(self, lambda: complete_truck(st, l["id"], 21),
                     "actual_exceeds_max")
        # successful completion with receipt
        body = {"actual_liters": 18, "receipt": "done-1"}
        r1 = st.complete_water_loading(l["id"], body)
        r2 = st.complete_water_loading(l["id"], dict(body))
        self.assertEqual(r1, r2)  # same stored response replayed
        # the loading cannot be completed twice without the same receipt
        expect_error(self, lambda: complete_truck(st, l["id"], 1),
                     "loading_not_open")
        # open receipt replay returns the same open record
        again = st.open_water_loading(
            {"commitment_id": c["id"], "point_id": "p1", "max_liters": 20,
             "receipt": "open-1"})
        self.assertEqual(l["id"], again["loading"]["id"])
        self.assertEqual(1, len(st.list_water_loadings()["loadings"]))

    def test_advance_guard_and_expiry_freeze(self):
        st = new_station()
        add_batch(st, "O1", 100, "ordinary")
        add_slot(st, "p1", 1, "O1", 100)
        c_end1 = add_commitment(st, "PAPER-A", 30, 1, 1)   # last shift == 1
        c_long = add_commitment(st, "PAPER-B", 20, 1, 3)
        l = open_truck(st, c_end1["id"], "p1", 20)
        # a truck still loading blocks the advance
        err = expect_error(self, lambda: st.advance_water_shift({}),
                           "truck_loading_in_shift")
        self.assertEqual(1, len(err.details["open_loadings"]))
        # completing the truck unblocks; actual 12 leaves 18 of c_end1 undelivered
        complete_truck(st, l["id"], 12)
        adv = st.advance_water_shift({"receipt": "adv-1"})  # 1 -> 2
        self.assertEqual(2, adv["current_shift"])
        # c_end1 ended at shift 1: frozen overdue = 30 - 12 = 18
        self.assertEqual(1, len(adv["overdue"]))
        self.assertEqual(c_end1["id"], adv["overdue"][0]["commitment_id"])
        self.assertEqual(18, adv["overdue"][0]["liters"])
        detail = row_for(st, c_end1["id"])
        self.assertEqual("expired", detail["status"])
        self.assertEqual(18, detail["overdue_liters"])
        self.assertEqual(0, detail["arrangeable_liters"])
        # expired order cannot open
        expect_error(self, lambda: open_truck(st, c_end1["id"], "p1", 1),
                     "commitment_expired")
        # advance again: c_long still active (end 3), nothing overdue
        adv2 = st.advance_water_shift({})  # 2 -> 3
        self.assertEqual([], adv2["overdue"])
        # later replenishment (new batch + slot) must not rewrite the overdue
        add_batch(st, "O2", 500, "ordinary", receipt="b-new")
        add_slot(st, "p9", 3, "O2", 500)
        detail = row_for(st, c_end1["id"])
        self.assertEqual(18, detail["overdue_liters"])
        self.assertEqual("expired", detail["status"])
        # and the overdue fact is independently queryable in the report
        report = st.dispatch_report()
        overdue_rows = [c for c in report["commitments"] if c["status"] == "expired"]
        self.assertEqual(1, len(overdue_rows))
        self.assertEqual(18, overdue_rows[0]["overdue_liters"])
        # shift history is recorded
        shifts = st.dispatch_report()["shift_events"]
        self.assertEqual([1, 2], [e["from_shift"] for e in shifts])
        self.assertEqual([2, 3], [e["to_shift"] for e in shifts])


# ---------------------------------------------------------------------------
# concurrency
# ---------------------------------------------------------------------------

class ConcurrencyTests(unittest.TestCase):
    def test_concurrent_truck_opens_and_completions_never_overuse(self):
        st = new_station()
        add_batch(st, "O1", 1000, "ordinary")
        add_slot(st, "p1", 1, "O1", 1000)
        c = add_commitment(st, "PAPER-A", 1000, 1, 2)
        barrier = threading.Barrier(20)
        open_ids: list = []
        errors: list = []
        lock = threading.Lock()

        def open_one(n):
            barrier.wait()
            try:
                loading = open_truck(st, c["id"], "p1", 50, receipt=f"open-{n}")
                with lock:
                    open_ids.append(loading["id"])
            except StationError as exc:
                with lock:
                    errors.append(exc.code)

        threads = [threading.Thread(target=open_one, args=(n,)) for n in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([], errors)
        self.assertEqual(20, len(open_ids))
        self.assertEqual(20, len(st.list_water_loadings({"status": "open"})["loadings"]))
        batch = st.get_water_batch("O1")["batch"]
        self.assertEqual(1000, batch["reserved_liters"])
        self.assertEqual(0, batch["available_liters"])
        slot = st.list_loading_slots({"point_id": "p1", "shift": 1})["loading_slots"][0]
        self.assertEqual(1000, slot["reserved_liters"])
        self.assertEqual(0, slot["remaining_cap_liters"])

        # complete all trucks with exactly 50 each, concurrently
        done_errors: list = []

        def complete_one(lid, n):
            try:
                complete_truck(st, lid, 50, receipt=f"done-{n}")
            except StationError as exc:
                done_errors.append(exc.code)

        threads = [threading.Thread(target=complete_one, args=(lid, n))
                   for n, lid in enumerate(open_ids)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([], done_errors)
        batch = st.get_water_batch("O1")["batch"]
        self.assertEqual(1000, batch["delivered_liters"])
        self.assertEqual(0, batch["remaining_liters"])
        detail = row_for(st, c["id"])
        self.assertEqual(1000, detail["delivered_liters"])
        self.assertEqual(0, detail["arrangeable_liters"])
        self.assertEqual(0, detail["short_liters"])

    def test_concurrent_loss_reports_never_exceed_unoccupied(self):
        st = new_station()
        add_batch(st, "O1", 100, "ordinary")
        errors: list = []
        barrier = threading.Barrier(12)

        def lose(n):
            barrier.wait()
            try:
                st.report_water_loss("O1", {"liters": 20, "receipt": f"loss-{n}"})
            except StationError as exc:
                errors.append(exc.code)

        threads = [threading.Thread(target=lose, args=(n,)) for n in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(7, errors.count("loss_exceeds_unoccupied"))
        batch = st.get_water_batch("O1")["batch"]
        self.assertEqual(100, batch["loss_liters"])
        self.assertEqual(0, batch["remaining_liters"])


# ---------------------------------------------------------------------------
# HTTP end-to-end
# ---------------------------------------------------------------------------

class WaterHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd, cls.api, _r, _rr = build_server("127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        self.api.station = Station(precision=6)

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data, method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read()), dict(response.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read()), dict(exc.headers)

    def seed(self):
        st = self.api.station
        st.create_workshop({"id": "PAPER-A", "name": "清泉纸作坊"})
        st.create_cycle({"id": CYCLE, "month": "2026-12",
                        "volume_capacity": "100000", "load_capacity": "10000"})
        st.open_cycle(CYCLE, {})
        st.close_cycle(CYCLE, {})
        add_batch(st, "O1", 1000, "ordinary")
        add_slot(st, "bay-1", 1, "O1", 500)
        return st

    def test_http_full_two_step_flow_and_replay_header(self):
        self.seed()
        status, body, _h = self.call("POST", "/water/commitments", {
            "workshop": "PAPER-A", "grade": "ordinary", "liters": 300,
            "start_shift": 1, "end_shift": 2, "receipt": "http-req-1"})
        self.assertEqual(200, status)
        cid = body["commitment"]["id"]
        self.assertEqual("water-commitment-0001", cid)
        self.assertEqual(300, body["commitment"]["arrangeable_liters"])

        # duplicate receipt over HTTP carries the replay header and same body
        status2, body2, headers2 = self.call("POST", "/water/commitments", {
            "workshop": "PAPER-A", "grade": "ordinary", "liters": 300,
            "start_shift": 1, "end_shift": 2, "receipt": "http-req-1"})
        self.assertEqual(200, status2)
        self.assertEqual(cid, body2["commitment"]["id"])
        self.assertEqual("true", headers2.get("Idempotent-Replay"))

        status, body, _ = self.call("POST", "/water/loadings", {
            "commitment_id": cid, "point_id": "bay-1",
            "max_liters": 200, "receipt": "http-open-1"})
        self.assertEqual(200, status)
        lid = body["loading"]["id"]
        self.assertEqual("open", body["loading"]["status"])

        status, body, _ = self.call("GET", "/water/dispatch")
        self.assertEqual(200, status)
        self.assertEqual(1, len(body["commitments"]))
        self.assertEqual(200, body["summary"]["occupied_liters"])

        status, body, _ = self.call("POST", f"/water/loadings/{lid}/complete",
                                    {"actual_liters": 180, "receipt": "http-done-1"})
        self.assertEqual(200, status)
        self.assertEqual(180, body["delivery"]["liters"])

        status, body, _ = self.call("GET", f"/water/commitments/{cid}")
        self.assertEqual(200, status)
        c = body["commitment"]
        self.assertEqual(180, c["delivered_liters"])
        self.assertEqual(120, c["arrangeable_liters"])  # 300 - 180

        status, body, _ = self.call("GET", "/water/batches/O1")
        self.assertEqual(200, status)
        self.assertEqual(820, body["batch"]["remaining_liters"])  # 1000-180
        status, body, _ = self.call("GET", "/water/deliveries")
        self.assertEqual(1, len(body["deliveries"]))

        # error payload shape
        status, body, _ = self.call("GET", "/water/batches/NOPE")
        self.assertEqual(404, status)
        self.assertEqual("not_found", body["error"]["code"])
        status, body, _ = self.call("POST", "/water/batches", {
            "cycle_id": CYCLE, "batch_no": "BAD", "grade": "weird", "liters": 1})
        self.assertEqual(422, status)
        self.assertEqual("invalid_request", body["error"]["code"])

    def test_http_advance_blocked_then_overdue_via_api(self):
        self.seed()
        cid = add_commitment(self.api.station, "PAPER-A", 10, 1, 1)["id"]
        lid = open_truck(self.api.station, cid, "bay-1", 10)["id"]
        status, body, _ = self.call("POST", "/water/shifts/advance", {})
        self.assertEqual(409, status)
        self.assertEqual("truck_loading_in_shift", body["error"]["code"])
        self.assertEqual(1, len(body["error"]["details"]["open_loadings"]))
        complete_truck(self.api.station, lid, 10)
        status, body, _ = self.call("POST", "/water/shifts/advance",
                                    {"receipt": "http-adv"})
        self.assertEqual(200, status)
        self.assertEqual(2, body["current_shift"])
        self.assertEqual([], body["overdue"])  # fully delivered


# ---------------------------------------------------------------------------
# WAL restart: an open truck must remain actionable
# ---------------------------------------------------------------------------

class JournalRestartTests(unittest.TestCase):
    def test_open_loading_survives_restart_and_can_be_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp) / "water.journal")
            httpd, api, replayed, _rr = build_server("127.0.0.1", 0, state_file=state)

            def call(method, path, body=None):
                return api.dispatch(method, path, body or {}, {})[1]

            call("POST", "/workshops", {"id": "PAPER-A", "name": "清泉纸作坊"})
            call("POST", "/cycles", {"id": CYCLE, "month": "2026-12",
                                     "volume_capacity": "100000",
                                     "load_capacity": "10000"})
            call("POST", f"/cycles/{CYCLE}/open", {})
            call("POST", f"/cycles/{CYCLE}/close", {})
            call("POST", "/water/batches", {
                "cycle_id": CYCLE, "batch_no": "B1", "grade": "ordinary",
                "liters": 300, "receipt": "b1"})
            call("POST", "/water/loading-slots", {
                "point_id": "bay-1", "shift": 1, "batch_no": "B1",
                "cap_liters": 300, "receipt": "s1"})
            created = call("POST", "/water/commitments", {
                "workshop": "PAPER-A", "grade": "ordinary", "liters": 200,
                "start_shift": 1, "end_shift": 2, "receipt": "c1"})
            cid = created["commitment"]["id"]
            opened = call("POST", "/water/loadings", {
                "commitment_id": cid, "point_id": "bay-1",
                "max_liters": 120, "receipt": "o1"})
            lid = opened["loading"]["id"]
            call("POST", f"/water/batches/B1/loss",
                 {"liters": 10, "reason": "重启测试报损", "receipt": "l1"})
            # leave the truck OPEN across the restart
            api.journal.close()
            httpd.server_close()

            httpd2, api2, replayed2, _ = build_server(
                "127.0.0.1", 0, state_file=state)
            self.assertGreater(replayed2, 0)
            st2 = api2.station
            self.assertEqual(1, st2.water_shift)
            self.assertEqual(1, len(st2.water_batches))
            self.assertEqual(10, st2.water_batches["B1"].loss_liters)
            open_rows = st2.list_water_loadings({"status": "open"})["loadings"]
            self.assertEqual([lid], [l["id"] for l in open_rows])
            self.assertEqual(120, open_rows[0]["max_liters"])
            self.assertEqual(cid, open_rows[0]["commitment_id"])

            # the original open receipt replays to the same record
            replay_open = api2.dispatch("POST", "/water/loadings", {
                "commitment_id": cid, "point_id": "bay-1",
                "max_liters": 120, "receipt": "o1"}, {})[1]
            self.assertEqual(lid, replay_open["loading"]["id"])
            self.assertEqual(1, len(st2.water_loadings))

            # complete the recovered truck after restart
            done = api2.dispatch(
                "POST", f"/water/loadings/{lid}/complete",
                {"actual_liters": 110, "receipt": "d1"}, {})[1]
            self.assertEqual(110, done["delivery"]["liters"])
            detail = api2.dispatch("GET", f"/water/commitments/{cid}", {}, {})[1][
                "commitment"]
            self.assertEqual(110, detail["delivered_liters"])
            self.assertEqual(90, detail["arrangeable_liters"])
            api2.journal.close()
            httpd2.server_close()

            # second restart: completion and facts persisted, no duplication
            httpd3, api3, _r3, _ = build_server("127.0.0.1", 0, state_file=state)
            st3 = api3.station
            self.assertEqual(1, len(st3.water_deliveries))
            self.assertEqual(110, next(iter(st3.water_deliveries.values())).liters)
            self.assertEqual("completed", st3.water_loadings[lid].status)
            detail3 = api3.dispatch("GET", f"/water/commitments/{cid}", {}, {})[1][
                "commitment"]
            self.assertEqual(110, detail3["delivered_liters"])
            self.assertEqual(90, detail3["arrangeable_liters"])
            api3.journal.close()
            httpd3.server_close()


if __name__ == "__main__":
    unittest.main()
