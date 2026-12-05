"""Tests for the sludge sealing / re-bag / custody / follow-up quarantine flow.

Covers the Chinese business spec end to end:

* sealing original bags against a closed cycle with unique numbers and
  positive integer kilogram weights;
* atomic whole-bag re-bagging with exact weight conservation and the
  directed lineage semantics (every new bag may hold every old bag's
  material; tracing follows event direction only);
* outbound waybills, partial sign/reject batches (mixed in one request),
  append-only custody facts and reject -> return -> re-ship;
* abnormal lab reports keyed by cycle or any bag (even retired), live
  downstream scope, the later-original-bag rule, in-station isolation,
  carrier sign block, plant isolation receipts and completion;
* receipt idempotency/conflict, batch atomicity, WAL restart and races.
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

from paperstation.http_app import build_server
from paperstation.model import StationError
from paperstation.service import Station


def chain_bag_path(path):
    """Flatten a relationship path into the bag sequence, e.g. A->C->F."""
    if not path:
        return []
    return [path[0]["from_bag"]] + [step["to_bag"] for step in path]


def closed_cycle(st: Station, cid: str = "c1", month: str = "2026-12") -> str:
    st.create_cycle(
        {"id": cid, "month": month,
         "volume_capacity": "10000", "load_capacity": "1000"}
    )
    st.open_cycle(cid, {})
    st.close_cycle(cid, {})
    return cid


def station_with_cycle(cid: str = "c1") -> Station:
    st = Station(precision=6)
    st.create_workshop({"id": "A", "name": "甲厂"})
    closed_cycle(st, cid)
    return st


def seal(st: Station, bag_no: str, kg: int, cycle: str = "c1", receipt=None):
    body = {"cycle_id": cycle, "bag_no": bag_no, "net_kg": kg}
    if receipt:
        body["receipt"] = receipt
    return st.seal_sludge_bag(body)["bag"]


def rebag(st: Station, old, new, receipt=None):
    body = {
        "old_bags": list(old),
        "new_bags": [{"bag_no": no, "net_kg": kg} for no, kg in new],
    }
    if receipt:
        body["receipt"] = receipt
    return st.register_rebag(body)


def ship(st: Station, bags, carrier="顺达运输", plant="绿源处置厂", receipt=None):
    body = {"carrier": carrier, "plant": plant, "bags": list(bags)}
    if receipt:
        body["receipt"] = receipt
    return st.create_shipment(body)["shipment"]


def handover(st: Station, sid: str, items, receipt=None):
    body = {"items": items}
    if receipt:
        body["receipt"] = receipt
    return st.register_handover(sid, body)["shipment"]


def returns(st: Station, sid: str, bags=None, receipt=None):
    body = {} if bags is None else {"bags": list(bags)}
    if receipt:
        body["receipt"] = receipt
    return st.confirm_return(sid, body)["shipment"]


def report(st: Station, lab_no, *, cycle=None, bag=None, receipt=None):
    body = {"lab_no": lab_no}
    if cycle is not None:
        body["cycle_id"] = cycle
    if bag is not None:
        body["bag_no"] = bag
    if receipt:
        body["receipt"] = receipt
    return st.register_report(body)["report"]


def complete(st: Station, rid: str, release="REL-1", receipt=None):
    body = {"release_lab_no": release}
    if receipt:
        body["receipt"] = receipt
    return st.complete_report(rid, body)["report"]


def expect_error(testcase, fn, code: str):
    try:
        fn()
    except StationError as exc:
        testcase.assertEqual(code, exc.code, f"expected {code}, got {exc.code}: {exc.message}")
        return exc
    raise AssertionError(f"expected StationError {code}")


class SealTests(unittest.TestCase):
    def test_seal_requires_closed_cycle_and_valid_integer_weight(self):
        st = Station(precision=6)
        st.create_cycle({"id": "c-planned", "month": "2026-12",
                        "volume_capacity": "10", "load_capacity": "10"})
        expect_error(self, lambda: seal(st, "B1", 10, "c-planned"), "cycle_not_closed")
        closed_cycle(st, "c1")
        seal(st, "B1", 10)
        # same cycle may hold many bags
        seal(st, "B2", 25)
        self.assertEqual(2, len(st.sludge_bags))
        for bad in (0, -3):
            expect_error(self, lambda bad=bad: seal(st, f"X{bad}", bad), "invalid_request")
        for bad in ("1.5", "abc", True, 1.5):
            expect_error(self, lambda bad=bad: seal(st, f"X-{bad}", bad), "invalid_request")

    def test_bag_number_is_unique_and_never_reused(self):
        st = station_with_cycle()
        seal(st, "B1", 10)
        expect_error(self, lambda: seal(st, "B1", 11), "bag_no_reused")
        rebag(st, ["B1"], [("C1", 10)])
        self.assertTrue(st.sludge_bags["B1"].retired)
        # the retired number still cannot be registered again
        expect_error(self, lambda: seal(st, "B1", 10), "bag_no_reused")
        # and a new bag cannot take a number already used by a repacked bag
        expect_error(
            self,
            lambda: rebag(st, ["C1"], [("C1", 10)]),
            "new_bag_number_reused",
        )

    def test_unknown_cycle_and_bag_are_404(self):
        st = Station(precision=6)
        expect_error(self, lambda: seal(st, "B1", 1, "nope"), "not_found")
        expect_error(self, lambda: st.get_sludge_bag("NOPE"), "not_found")


class RebagLineageTests(unittest.TestCase):
    def test_weight_equality_and_complete_bipartite_lineage(self):
        st = station_with_cycle()
        seal(st, "A", 10)
        seal(st, "B", 20)
        out = rebag(st, ["A", "B"], [("C", 12), ("D", 18)], receipt="rb-1")
        ev = out["rebag"]
        self.assertEqual(30, ev["old_total_kg"])
        self.assertEqual(30, ev["new_total_kg"])
        self.assertEqual({"A", "B"}, {p["input_bag"] for p in st.bag_view(st.sludge_bags["C"])["lineage"]["parents"]})
        self.assertEqual({"A", "B"}, {p["input_bag"] for p in st.bag_view(st.sludge_bags["D"])["lineage"]["parents"]})
        self.assertEqual({"C", "D"}, {c["output_bag"] for c in st.bag_view(st.sludge_bags["A"])["lineage"]["children"]})
        self.assertTrue(st.sludge_bags["A"].retired and st.sludge_bags["B"].retired)
        self.assertFalse(st.sludge_bags["C"].retired)
        # old bags remain queryable with their retirement event
        view = st.get_sludge_bag("A")["bag"]
        self.assertEqual("retired", view["status"])
        self.assertEqual(ev["id"], view["retired_by_event"])

    def test_weight_mismatch_is_atomic(self):
        st = station_with_cycle()
        seal(st, "A", 10)
        seal(st, "B", 20)
        before_events = len(st.rebag_events)
        expect_error(
            self,
            lambda: rebag(st, ["A", "B"], [("C", 11), ("D", 18)]),
            "rebag_weight_mismatch",
        )
        self.assertEqual(before_events, len(st.rebag_events))
        self.assertNotIn("C", st.sludge_bags)
        self.assertNotIn("D", st.sludge_bags)
        self.assertFalse(st.sludge_bags["A"].retired)
        self.assertFalse(st.sludge_bags["B"].retired)

    def test_batch_with_one_bad_item_applies_nothing(self):
        st = station_with_cycle()
        seal(st, "A", 10)
        seal(st, "B", 20)
        # duplicate old bag in the same request is rejected up front
        expect_error(self, lambda: rebag(st, ["A", "A"], [("C", 10)]), "invalid_request")
        # retired old bag
        rebag(st, ["A"], [("A2", 10)])
        expect_error(self, lambda: rebag(st, ["A"], [("Z", 10)]), "old_bag_retired")
        # unknown old bag
        expect_error(self, lambda: rebag(st, ["GHOST"], [("Z", 1)]), "not_found")
        self.assertEqual(1, len(st.rebag_events))

    def test_trace_follows_direction_and_does_not_spread_sideways(self):
        # R0: G,H -> E,X ; R1: A,B -> C,D ; R2: C,E -> F
        st = station_with_cycle()
        for no, kg in [("G", 5), ("H", 7), ("A", 3), ("B", 4)]:
            seal(st, no, kg)
        rebag(st, ["G", "H"], [("E", 6), ("X", 6)])          # 12 == 12
        rebag(st, ["A", "B"], [("C", 3), ("D", 4)])          # 7 == 7
        rebag(st, ["C", "E"], [("F", 9)])                    # 3+6 == 9

        trace_a = st.trace_source({"bag_no": "A"})
        current_a = {b["bag_no"] for b in trace_a["current_bags"]}
        # A reaches D directly and F via C; E (co-input of R2) and X (E's
        # sibling from R0) are NOT downstream of A.
        self.assertEqual({"D", "F"}, current_a)
        f_entry = next(b for b in trace_a["current_bags"] if b["bag_no"] == "F")
        self.assertEqual(2, f_entry["relationship"]["hops"])
        self.assertEqual(["A", "C", "F"], chain_bag_path(f_entry["relationship"]["path"]))
        # report on G reaches X and F (through E), but not A/B/C/D
        rep_g = report(st, "LAB-G", bag="G")
        self.assertEqual({"X", "F"}, {b["bag_no"] for b in rep_g["affected_bags"]})
        # report on the retired bag B2-style anchor works and lists current bags
        rep_a = report(st, "LAB-A", bag="A")
        self.assertEqual({"D", "F"}, {b["bag_no"] for b in rep_a["affected_bags"]})
        # each bag listed exactly once
        nos = [b["bag_no"] for b in rep_a["affected_bags"]]
        self.assertEqual(len(nos), len(set(nos)))

    def test_cycle_trace_includes_all_original_bags(self):
        st = station_with_cycle("c1")
        closed_cycle(st, "c2")
        seal(st, "C1", 10, "c1")
        seal(st, "C2", 20, "c1")
        seal(st, "D1", 30, "c2")
        tr = st.trace_source({"cycle_id": "c1"})
        self.assertEqual({"C1", "C2"}, {b["bag_no"] for b in tr["current_bags"]})
        tr2 = st.trace_source({"cycle_id": "c2"})
        self.assertEqual({"D1"}, {b["bag_no"] for b in tr2["current_bags"]})
        expect_error(self, lambda: st.trace_source({}), "invalid_request")
        expect_error(self, lambda: st.trace_source({"cycle_id": "nope"}), "not_found")


class CustodyFlowTests(unittest.TestCase):
    def test_load_sign_reject_mixed_batch_and_return_reuse(self):
        st = station_with_cycle()
        seal(st, "B1", 10)
        seal(st, "B2", 20)
        seal(st, "B3", 30)
        sid = ship(st, ["B1", "B2", "B3"], receipt="ship-1")["id"]

        # duplicate load items rejected atomically
        expect_error(self, lambda: ship(st, ["B1", "B1"]), "invalid_request")
        # a bag already on a leg cannot be loaded again
        expect_error(self, lambda: ship(st, ["B1"]), "bag_not_at_station")

        # one handover batch with both sign and reject
        view = handover(st, sid, [
            {"bag": "B1", "action": "signed"},
            {"bag": "B2", "action": "rejected", "reason": "包装破损"},
        ], receipt="h-1")
        counts = view["state_counts"]
        self.assertEqual(1, counts["signed"])
        self.assertEqual(1, counts["rejected"])
        self.assertEqual(1, counts["pending_handover"])
        self.assertEqual("plant", st.custody_state("B1")["holder"])
        self.assertEqual("绿源处置厂", st.custody_state("B1")["plant"])
        self.assertEqual("carrier", st.custody_state("B2")["holder"])
        self.assertEqual("carrier_rejected", st.custody_state("B2")["state"])

        # second partial batch signs the remaining bag
        view = handover(st, sid, [{"bag": "B3", "action": "sign"}])  # alias
        self.assertEqual(2, view["state_counts"]["signed"])

        # earlier sign fact cannot be overwritten
        expect_error(self, lambda: handover(st, sid, [{"bag": "B1", "action": "rejected"}]),
                     "handover_already_signed")
        expect_error(self, lambda: handover(st, sid, [{"bag": "B2", "action": "rejected"}]),
                     "handover_already_rejected")
        sign_events = [e for e in st.get_sludge_bag("B1")["bag"]["events"] if e["kind"] == "sign"]
        self.assertEqual(1, len(sign_events))
        self.assertEqual("绿源处置厂", sign_events[0]["plant"])

        # return the rejected bag
        view = returns(st, sid, ["B2"], receipt="r-1")
        self.assertEqual(1, view["state_counts"]["returned"])
        self.assertEqual("at_station", st.custody_state("B2")["state"])
        # cannot return twice / return a non-rejected bag
        expect_error(self, lambda: returns(st, sid, ["B2"]), "return_invalid_state")
        expect_error(self, lambda: returns(st, sid, ["B1"]), "return_invalid_state")
        # after return the bag may be shipped again on a new waybill
        sid2 = ship(st, ["B2"], carrier="另一家承运人", plant="另一处置厂")["id"]
        self.assertNotEqual(sid, sid2)
        self.assertEqual("carrier", st.custody_state("B2")["holder"])
        # the first waybill keeps its own leg facts (returned), not the new leg
        s1_view = st.get_shipment(sid)["shipment"]
        b2_s1 = next(b for b in s1_view["bag_states"] if b["bag_no"] == "B2")
        self.assertEqual("at_station", b2_s1["custody"]["state"])
        self.assertEqual(1, s1_view["state_counts"]["returned"])
        s2_view = st.get_shipment(sid2)["shipment"]
        b2_s2 = next(b for b in s2_view["bag_states"] if b["bag_no"] == "B2")
        self.assertEqual("with_carrier", b2_s2["custody"]["state"])
        self.assertEqual("另一家承运人", b2_s2["custody"]["carrier"])
        # full event history preserved across both legs
        kinds = [e["kind"] for e in st.get_sludge_bag("B2")["bag"]["events"]]
        self.assertEqual(["load", "reject", "return", "load"], kinds)

    def test_handover_batch_atomicity(self):
        st = station_with_cycle()
        seal(st, "B1", 10)
        seal(st, "B2", 20)
        sid = ship(st, ["B1", "B2"])["id"]
        # B1 gets signed first
        handover(st, sid, [{"bag": "B1", "action": "signed"}])
        event_count = len(st.custody_events)
        # batch: valid reject for B2 plus invalid re-sign of B1 -> whole fails
        expect_error(self, lambda: handover(st, sid, [
            {"bag": "B2", "action": "rejected"},
            {"bag": "B1", "action": "signed"},
        ]), "handover_already_signed")
        self.assertEqual(event_count, len(st.custody_events))
        self.assertEqual("with_carrier", st.custody_state("B2")["state"])
        # bag not on the shipment
        seal(st, "B3", 5)
        expect_error(self, lambda: handover(st, sid, [{"bag": "B3", "action": "signed"}]),
                     "handover_bag_not_on_shipment")
        # unknown shipment
        expect_error(self, lambda: handover(st, "ship-9999", [{"bag": "B1", "action": "signed"}]),
                     "not_found")
        # bad action
        expect_error(self, lambda: handover(st, sid, [{"bag": "B2", "action": "maybe"}]),
                     "invalid_request")

    def test_return_without_bags_defaults_to_all_rejected(self):
        st = station_with_cycle()
        seal(st, "B1", 10)
        seal(st, "B2", 20)
        sid = ship(st, ["B1", "B2"])["id"]
        handover(st, sid, [
            {"bag": "B1", "action": "rejected"},
            {"bag": "B2", "action": "rejected"},
        ])
        view = returns(st, sid)  # no bags -> all rejected
        self.assertEqual(2, view["state_counts"]["returned"])
        expect_error(self, lambda: returns(st, sid), "no_rejected_bags")


class QuarantineReportTests(unittest.TestCase):
    def test_cycle_report_auto_covers_later_original_bags_and_blocks_ops(self):
        st = station_with_cycle()
        seal(st, "B1", 10)
        seal(st, "B2", 20)
        rep = report(st, "LAB-C1", cycle="c1", receipt="rep-1")
        self.assertEqual({"B1", "B2"}, {b["bag_no"] for b in rep["affected_bags"]})
        self.assertTrue(rep["ready_to_close"])  # both in station -> deemed isolated

        # in-station affected bags cannot be re-bagged or shipped
        expect_error(self, lambda: rebag(st, ["B1", "B2"], [("C1", 30)]), "bag_quarantined")
        expect_error(self, lambda: ship(st, ["B1"]), "bag_quarantined")

        # a later original bag of the same cycle is immediately covered
        seal(st, "B3", 30)
        rep2 = st.get_report(rep["id"])["report"]
        self.assertEqual({"B1", "B2", "B3"}, {b["bag_no"] for b in rep2["affected_bags"]})
        b3 = next(b for b in rep2["affected_bags"] if b["bag_no"] == "B3")
        self.assertEqual("cycle_original_bag", b3["relationship"]["relation"])
        expect_error(self, lambda: ship(st, ["B3"]), "bag_quarantined")
        expect_error(self, lambda: rebag(st, ["B3"], [("C9", 30)]), "bag_quarantined")

        # completion needs the release lab number
        expect_error(self, lambda: st.complete_report(rep["id"], {}), "invalid_request")
        closed = complete(st, rep["id"], release="REL-C1", receipt="close-1")
        self.assertEqual("closed", closed["status"])
        self.assertEqual("REL-C1", closed["release_lab_no"])
        snap = closed["snapshot"]
        self.assertEqual(3, len(snap["bags"]))
        self.assertEqual("REL-C1", snap["release_lab_no"])
        # closure snapshot is frozen even if state changes afterwards
        seal(st, "B4", 40)
        self.assertEqual(3, len(st.get_report(rep["id"])["report"]["snapshot"]["bags"]))
        # guards no longer apply to the closed report
        ship(st, ["B1"])  # now allowed

    def test_report_on_retired_bag_traces_current_descendants(self):
        st = station_with_cycle()
        seal(st, "OLD1", 100)
        seal(st, "OLD2", 50)
        rebag(st, ["OLD1", "OLD2"], [("NEW1", 90), ("NEW2", 60)])
        # ship NEW1 and have it signed before the report exists
        sid = ship(st, ["NEW1"], plant="甲处置厂")["id"]
        handover(st, sid, [{"bag": "NEW1", "action": "signed"}])
        rep = report(st, "LAB-OLD", bag="OLD1")
        scope = {b["bag_no"]: b for b in rep["affected_bags"]}
        self.assertEqual({"NEW1", "NEW2"}, set(scope))
        self.assertEqual("plant", scope["NEW1"]["custodian"]["holder"])
        self.assertEqual("awaiting_plant_receipt", scope["NEW1"]["isolation"]["status"])
        self.assertEqual("station_isolated", scope["NEW2"]["isolation"]["status"])
        actions = {(t["action"], t["bag_no"]) for t in rep["todos"]}
        self.assertIn(("plant_isolation_receipt", "NEW1"), actions)
        # cannot close while the plant receipt is missing
        err = expect_error(self, lambda: complete(st, rep["id"]), "report_not_ready")
        pending = err.details["pending"]
        self.assertEqual("NEW1", pending[0]["bag_no"])
        # plant issues per-bag isolation receipt
        ack = st.register_isolation_receipts(rep["id"], {
            "items": [{"bag": "NEW1", "ack_no": "ISO-1", "plant": "甲处置厂"}],
            "receipt": "iso-1",
        })
        self.assertEqual(1, len(ack["isolation_receipts"]))
        rep = st.get_report(rep["id"])["report"]
        self.assertTrue(rep["ready_to_close"])
        closed = complete(st, rep["id"], release="REL-OLD")
        creds = closed["snapshot"]["isolation_receipts"]
        self.assertEqual("ISO-1", creds[0]["ack_no"])
        self.assertEqual("甲处置厂", creds[0]["plant"])
        # duplicate isolation receipt rejected
        expect_error(self, lambda: st.register_isolation_receipts(rep["id"], {
            "items": [{"bag": "NEW1"}],
        }), "report_closed")

    def test_carrier_held_affected_bag_must_reject_return(self):
        st = station_with_cycle()
        seal(st, "Q1", 10)   # quarantined by bag-target report
        seal(st, "CLEAN", 20)  # same truck, not in the bag-target scope
        sid = ship(st, ["Q1", "CLEAN"], carrier="K", plant="P")["id"]
        rep = report(st, "LAB-Q", bag="Q1")
        self.assertEqual({"Q1"}, {b["bag_no"] for b in rep["affected_bags"]})

        # sign attempt for the quarantined bag fails the WHOLE batch, even
        # though the clean bag's sign is in the same request
        err = expect_error(self, lambda: handover(st, sid, [
            {"bag": "Q1", "action": "signed"},
            {"bag": "CLEAN", "action": "signed"},
        ], receipt="bad-h"), "quarantined_sign_forbidden")
        self.assertEqual("Q1", err.details["blocked_signs"][0]["bag_no"])
        self.assertEqual(0, len([e for e in st.custody_events.values() if e.kind == "sign"]))
        # one mixed handover: reject the quarantined bag AND sign the clean
        # same-truck bag in the same request -> both facts apply
        view = handover(st, sid, [
            {"bag": "Q1", "action": "rejected", "reason": "追封拒收"},
            {"bag": "CLEAN", "action": "signed"},
        ], receipt="mix-h")
        self.assertEqual("carrier_rejected", st.custody_state("Q1")["state"])
        self.assertEqual("at_plant", st.custody_state("CLEAN")["state"])
        self.assertEqual(1, view["state_counts"]["rejected"])
        self.assertEqual(1, view["state_counts"]["signed"])
        rep = st.get_report(rep["id"])["report"]
        self.assertEqual(
            [("station_confirm_return", "Q1")],
            [(t["action"], t["bag_no"]) for t in rep["todos"]],
        )
        expect_error(self, lambda: complete(st, rep["id"]), "report_not_ready")
        # station confirms return -> in-station isolation -> closable
        returns(st, sid, ["Q1"])
        closed = complete(st, rep["id"], release="REL-Q")
        self.assertEqual("closed", closed["status"])
        # clean bag's earlier sign fact is untouched and never part of report
        clean_events = [e for e in st.get_sludge_bag("CLEAN")["bag"]["events"]]
        self.assertEqual(["load", "sign"], [e["kind"] for e in clean_events])

    def test_multiple_reports_same_bag_independent(self):
        st = station_with_cycle()
        seal(st, "B1", 10)
        r1 = report(st, "LAB-1", cycle="c1", receipt="r1")
        r2 = report(st, "LAB-2", cycle="c1", receipt="r2")
        # first report closes while the second stays effective
        complete(st, r1["id"], release="REL-1")
        self.assertEqual("closed", st.reports[r1["id"]].status)
        self.assertEqual("open", st.reports[r2["id"]].status)
        expect_error(self, lambda: ship(st, ["B1"]), "bag_quarantined")
        # second report also closes
        complete(st, r2["id"], release="REL-2")
        ship(st, ["B1"])  # now free

    def test_plant_ack_is_per_report(self):
        st = station_with_cycle()
        seal(st, "B1", 10)
        sid = ship(st, ["B1"], plant="P1")["id"]
        handover(st, sid, [{"bag": "B1", "action": "signed"}])
        r1 = report(st, "LAB-1", bag="B1")
        r2 = report(st, "LAB-2", bag="B1")
        st.register_isolation_receipts(r1["id"], {"items": [{"bag": "B1", "ack_no": "A1"}]})
        # r1 can close; r2 still waits for its own receipt
        complete(st, r1["id"], release="REL-1")
        expect_error(self, lambda: complete(st, r2["id"], release="REL-2"), "report_not_ready")
        st.register_isolation_receipts(r2["id"], {"items": [{"bag": "B1", "ack_no": "A2"}]})
        complete(st, r2["id"], release="REL-2")
        self.assertEqual(2, len(st.isolation_receipts))

    def test_duplicate_lab_no_rejected_without_receipt(self):
        st = station_with_cycle()
        seal(st, "B1", 1)
        report(st, "DUP", cycle="c1")
        expect_error(self, lambda: report(st, "DUP", cycle="c1"), "lab_no_conflict")

    def test_report_requires_exactly_one_target(self):
        st = station_with_cycle()
        expect_error(self, lambda: st.register_report({"lab_no": "L"}), "invalid_request")
        expect_error(self, lambda: st.register_report(
            {"lab_no": "L", "cycle_id": "c1", "bag_no": "B1"}), "invalid_request")


class ReceiptTests(unittest.TestCase):
    def test_receipt_replay_and_conflict_across_new_writes(self):
        st = station_with_cycle()
        seal(st, "B1", 10)
        # batch receipt replay returns the same shipment and creates one waybill
        sb = {"carrier": "K", "plant": "P", "bags": ["B1"], "receipt": "R-SHIP"}
        s1 = st.create_shipment(sb)
        s2 = st.create_shipment(dict(sb))
        self.assertEqual(s1, s2)
        self.assertEqual(1, len(st.shipments))

        # report receipt replay returns the same report
        body = {"lab_no": "LAB-X", "cycle_id": "c1", "receipt": "R-REP"}
        first = st.register_report(body)
        second = st.register_report(dict(body))
        self.assertEqual(first, second)
        self.assertEqual(1, len(st.reports))
        # same receipt, different request content -> conflict
        conflict_body = {"lab_no": "LAB-Y", "cycle_id": "c1", "receipt": "R-REP"}
        expect_error(self, lambda: st.register_report(conflict_body), "receipt_conflict")


class HttpSludgeTests(unittest.TestCase):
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
        closed_cycle(self.api.station, "c1")

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data, method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req) as response:
                return response.status, json.loads(response.read()), dict(response.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read()), dict(exc.headers)

    def test_full_trace_flow_over_http(self):
        status, body, _h = self.call("POST", "/sludge/bags",
                                     {"cycle_id": "c1", "bag_no": "B1", "net_kg": 100,
                                      "receipt": "http-seal-1"})
        self.assertEqual(200, status)
        self.assertEqual(100, body["bag"]["net_kg"])
        # duplicate receipt -> replay header and identical payload
        status, replay, headers = self.call("POST", "/sludge/bags",
                                            {"cycle_id": "c1", "bag_no": "B1", "net_kg": 100,
                                             "receipt": "http-seal-1"})
        self.assertEqual(200, status)
        self.assertEqual(body, replay)
        self.assertEqual("true", headers.get("Idempotent-Replay"))

        self.call("POST", "/sludge/bags", {"cycle_id": "c1", "bag_no": "B2", "net_kg": 50})
        status, body, _ = self.call("POST", "/sludge/rebags", {
            "old_bags": ["B1", "B2"],
            "new_bags": [{"bag_no": "C1", "net_kg": 90}, {"bag_no": "C2", "net_kg": 60}],
        })
        self.assertEqual(200, status)
        self.assertEqual(150, body["rebag"]["new_total_kg"])

        status, body, _ = self.call("POST", "/sludge/shipments",
                                    {"carrier": "承运一", "plant": "处置厂一", "bags": ["C1"]})
        self.assertEqual(200, status)
        sid = body["shipment"]["id"]

        status, body, _ = self.call("POST", "/sludge/reports",
                                    {"lab_no": "LAB-HTTP-1", "bag_no": "B2"})
        self.assertEqual(200, status)
        rid = body["report"]["id"]
        self.assertEqual({"C1", "C2"}, {b["bag_no"] for b in body["report"]["affected_bags"]})

        # sign of quarantined carrier bag over HTTP -> 409 with code
        status, err, _ = self.call("POST", f"/sludge/shipments/{sid}/handover",
                                   {"items": [{"bag": "C1", "action": "signed"}]})
        self.assertEqual(409, status)
        self.assertEqual("quarantined_sign_forbidden", err["error"]["code"])

        # reject + return
        self.assertEqual(200, self.call("POST", f"/sludge/shipments/{sid}/handover",
                                        {"items": [{"bag": "C1", "action": "拒收"}]} )[0])
        status, body, _ = self.call("POST", f"/sludge/shipments/{sid}/return",
                                    {"bags": ["C1"]})
        self.assertEqual(200, status)
        self.assertEqual(1, body["shipment"]["state_counts"]["returned"])

        # report query shows updated todos (none) and completion
        status, body, _ = self.call("GET", f"/sludge/reports/{rid}")
        self.assertEqual(200, status)
        self.assertEqual([], body["report"]["todos"])
        self.assertTrue(body["report"]["ready_to_close"])
        status, body, _ = self.call("POST", f"/sludge/reports/{rid}/complete",
                                    {"release_lab_no": "REL-HTTP"})
        self.assertEqual(200, status)
        self.assertEqual("closed", body["report"]["status"])

        # reads
        status, body, _ = self.call("GET", "/sludge/trace?bag_no=B2")
        self.assertEqual(200, status)
        self.assertEqual({"C1", "C2"}, {b["bag_no"] for b in body["current_bags"]})
        status, body, _ = self.call("GET", "/sludge/overview")
        self.assertEqual(200, status)
        self.assertEqual(1, body["reports"]["closed"])
        status, err, _ = self.call("GET", "/sludge/bags/NOPE")
        self.assertEqual(404, status)
        self.assertEqual("not_found", err["error"]["code"])

    def test_http_batch_failure_returns_error_payload_and_changes_nothing(self):
        self.call("POST", "/sludge/bags", {"cycle_id": "c1", "bag_no": "B1", "net_kg": 10})
        status, err, _ = self.call("POST", "/sludge/rebags", {
            "old_bags": ["B1"],
            "new_bags": [{"bag_no": "D1", "net_kg": 11}],
        })
        self.assertEqual(409, status)
        self.assertEqual("rebag_weight_mismatch", err["error"]["code"])
        _, body, _ = self.call("GET", "/sludge/bags")
        self.assertEqual(["B1"], [b["bag_no"] for b in body["bags"]])

    def test_action_aliases_work(self):
        self.call("POST", "/sludge/bags", {"cycle_id": "c1", "bag_no": "B1", "net_kg": 10})
        status, body, _ = self.call("POST", "/sludge/loading",
                                    {"carrier": "K", "plant": "P", "bags": ["B1"]})
        self.assertEqual(200, status)
        sid = body["shipment"]["id"]
        status, body, _ = self.call("POST", "/sludge/handover",
                                    {"shipment_id": sid,
                                     "items": [{"bag": "B1", "action": "signed"}]})
        self.assertEqual(200, status)
        self.assertEqual("plant", body["shipment"]["bag_states"][0]["custody"]["holder"])
        self.assertEqual("at_plant", body["shipment"]["bag_states"][0]["custody"]["state"])


class SludgeJournalRestartTests(unittest.TestCase):
    def test_sludge_facts_and_todos_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp) / "sludge.journal")
            httpd, api, _n, _r = build_server("127.0.0.1", 0, state_file=state)

            def dispatch(method, path, body=None):
                return api.dispatch(method, path, body or {}, {})[1]

            dispatch("POST", "/cycles", {"id": "c1", "month": "2026-12",
                                         "volume_capacity": "1000", "load_capacity": "100"})
            dispatch("POST", "/cycles/c1/open", {})
            dispatch("POST", "/cycles/c1/close", {})
            dispatch("POST", "/sludge/bags",
                     {"cycle_id": "c1", "bag_no": "B1", "net_kg": 100, "receipt": "j-seal"})
            dispatch("POST", "/sludge/bags",
                     {"cycle_id": "c1", "bag_no": "B2", "net_kg": 50})
            dispatch("POST", "/sludge/rebags", {
                "old_bags": ["B1", "B2"],
                "new_bags": [{"bag_no": "C1", "net_kg": 90}, {"bag_no": "C2", "net_kg": 60}],
                "receipt": "j-rebag",
            })
            ship = dispatch("POST", "/sludge/shipments",
                            {"carrier": "承运", "plant": "厂", "bags": ["C1"], "receipt": "j-ship"})
            sid = ship["shipment"]["id"]
            rep = dispatch("POST", "/sludge/reports",
                           {"lab_no": "LAB-J", "bag_no": "B1", "receipt": "j-rep"})
            rid = rep["report"]["id"]
            dispatch("POST", f"/sludge/shipments/{sid}/handover",
                     {"items": [{"bag": "C1", "action": "rejected"}], "receipt": "j-ho"})
            # close the server like a process exit
            api.journal.close()
            httpd.server_close()

            # restart with the same journal
            httpd2, api2, replayed, receipt_replays = build_server(
                "127.0.0.1", 0, state_file=state)
            self.assertGreater(replayed, 0)
            st2 = api2.station
            self.assertEqual({"B1", "B2", "C1", "C2"}, set(st2.sludge_bags))
            self.assertEqual({"rebag-0001"}, set(st2.rebag_events))
            self.assertEqual(1, len(st2.shipments))
            restored = st2.report_view(st2.reports[rid])
            self.assertEqual("open", restored["status"])
            self.assertEqual({"C1", "C2"}, {b["bag_no"] for b in restored["affected_bags"]})
            self.assertEqual(
                [("station_confirm_return", "C1")],
                [(t["action"], t["bag_no"]) for t in restored["todos"]],
            )
            self.assertEqual("carrier_rejected", st2.custody_state("C1")["state"])
            # finish the flow after restart and persist the closure snapshot
            api2.dispatch("POST", f"/sludge/shipments/{sid}/return",
                          {"bags": ["C1"], "receipt": "j-ret"}, {})
            closed = api2.dispatch("POST", f"/sludge/reports/{rid}/complete",
                                  {"release_lab_no": "REL-J", "receipt": "j-close"}, {})[1]
            self.assertEqual("closed", closed["report"]["status"])
            self.assertEqual("REL-J", closed["report"]["snapshot"]["release_lab_no"])
            api2.journal.close()
            httpd2.server_close()

            # second restart: closure and snapshot survive
            httpd3, api3, _n3, _r3 = build_server("127.0.0.1", 0, state_file=state)
            st3 = api3.station
            rep3 = st3.report_view(st3.reports[rid])
            self.assertEqual("closed", rep3["status"])
            self.assertEqual(2, len(rep3["snapshot"]["bags"]))
            self.assertEqual("at_station", st3.custody_state("C1")["state"])
            self.assertTrue(any(e.kind == "return" for e in st3.custody_state("C1")["events"]))
            api3.journal.close()
            httpd3.server_close()


class SludgeConcurrencyTests(unittest.TestCase):
    def test_race_reports_vs_shipments_is_linearizable_and_consistent(self):
        st = station_with_cycle()
        for i in range(30):
            seal(st, f"B{i:02d}", 10)
        barrier = threading.Barrier(12)
        errors = []
        ship_results = {}
        report_results = {}

        def make_report(n):
            barrier.wait()
            try:
                r = report(st, f"LAB-RACE-{n}", cycle="c1", receipt=f"rr-{n}")
                report_results[n] = r["id"]
            except StationError as exc:
                errors.append(exc)

        def ship_bag(i):
            barrier.wait()
            try:
                v = ship(st, [f"B{i:02d}"], receipt=f"rs-{i}")
                ship_results[i] = v["id"]
            except StationError as exc:
                if exc.code not in ("bag_quarantined",):
                    errors.append(exc)

        threads = [threading.Thread(target=make_report, args=(n,)) for n in range(6)]
        threads += [threading.Thread(target=ship_bag, args=(i,)) for i in range(6, 12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([], errors)
        self.assertEqual(6, len(report_results))
        # every report exists with a distinct lab number
        self.assertEqual(6, len(st.reports))
        # global invariants: one current custody chain per bag; facts consistent
        for no, bag in st.sludge_bags.items():
            cust = st.custody_state(no)
            leg = cust["active_leg"]
            if leg is not None:
                self.assertIn(leg["outcome"], (None, "signed", "rejected"))
            # event sequence is ordered and never has two loads without a return
            loads = [e for e in cust["events"] if e.kind == "load"]
            returns = [e for e in cust["events"] if e.kind == "return"]
            self.assertGreaterEqual(len(loads), len(returns))
        # every successful shipment corresponds to a real load fact and vice
        # versa for the six racing single-bag shipments (B06..B11)
        loaded_race_indices = {
            int(e.bag_no[1:])
            for e in st.custody_events.values()
            if e.kind == "load" and e.bag_no.startswith("B") and 6 <= int(e.bag_no[1:]) <= 11
        }
        self.assertEqual(set(ship_results.keys()), loaded_race_indices)
        # reports all target c1 and therefore cover every original bag still
        # current; the observed outcome is serializable: every successful ship
        # committed its order before the earliest report order.
        earliest_report_order = min(r.seq for r in st.reports.values())
        for i, sid in ship_results.items():
            sh = st.shipments[sid]
            self.assertLess(sh.seq, earliest_report_order)

    def test_race_reports_vs_rebags_is_linearizable(self):
        st = station_with_cycle()
        for j in range(20):
            seal(st, f"B{j:02d}", 5)  # ten pairs of 5+5 -> one 10kg new bag
        barrier = threading.Barrier(16)
        errors = []
        rebag_ok = {}
        rebag_blocked = []

        def make_report(n):
            barrier.wait()
            try:
                report(st, f"LAB-RRB-{n}", cycle="c1", receipt=f"rrb-{n}")
            except StationError as exc:  # pragma: no cover - failure reporter
                errors.append(exc)

        def do_rebag(i):
            barrier.wait()
            try:
                out = rebag(
                    st,
                    [f"B{2 * i:02d}", f"B{2 * i + 1:02d}"],
                    [(f"R{i}", 10)],
                    receipt=f"rb-race-{i}",
                )
                rebag_ok[i] = out["rebag"]["id"]
            except StationError as exc:
                if exc.code == "bag_quarantined":
                    rebag_blocked.append(i)
                else:
                    errors.append(exc)

        threads = [threading.Thread(target=make_report, args=(n,)) for n in range(6)]
        threads += [threading.Thread(target=do_rebag, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([], errors)
        self.assertEqual(6, len(st.reports))
        # every rebag either committed fully or was blocked with no partial state
        for i, event_id in rebag_ok.items():
            ev = st.rebag_events[event_id]
            self.assertEqual(10, ev.old_total_kg)
            self.assertEqual(10, ev.new_total_kg)
            self.assertTrue(st.sludge_bags[f"B{2 * i:02d}"].retired)
            self.assertTrue(st.sludge_bags[f"B{2 * i + 1:02d}"].retired)
            self.assertIn(f"R{i}", st.sludge_bags)
        for i in rebag_blocked:
            self.assertNotIn(f"R{i}", st.sludge_bags)
            self.assertFalse(st.sludge_bags[f"B{2 * i:02d}"].retired)
            self.assertFalse(st.sludge_bags[f"B{2 * i + 1:02d}"].retired)
        # serializable order: every committed rebag landed before the earliest
        # report commit (the first cycle report blocks all later re-bags)
        earliest_report_order = min(r.seq for r in st.reports.values())
        for i, event_id in rebag_ok.items():
            self.assertLess(st.rebag_events[event_id].seq, earliest_report_order)
        self.assertEqual(len(rebag_ok) + len(rebag_blocked), 10)

    def test_concurrent_sign_of_one_bag_produces_one_sign_fact(self):
        st = station_with_cycle()
        seal(st, "B1", 10)
        sid = ship(st, ["B1"])["id"]
        barrier = threading.Barrier(8)
        outcomes = []
        lock = threading.Lock()

        def sign_once(n):
            barrier.wait()
            try:
                st.register_handover(sid, {
                    "items": [{"bag": "B1", "action": "signed"}],
                    "receipt": f"race-sign-{n}",
                })
                with lock:
                    outcomes.append("ok")
            except StationError as exc:
                with lock:
                    outcomes.append(exc.code)

        threads = [threading.Thread(target=sign_once, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(1, outcomes.count("ok"))
        self.assertEqual(7, outcomes.count("handover_already_signed"))
        sign_events = [
            e for e in st.custody_events.values()
            if e.bag_no == "B1" and e.kind == "sign"
        ]
        self.assertEqual(1, len(sign_events))
        self.assertEqual("at_plant", st.custody_state("B1")["state"])

    def test_duplicate_receipt_under_race_registers_once(self):
        st = station_with_cycle()
        seal(st, "B1", 10)
        barrier = threading.Barrier(8)
        errors = []

        def fire():
            barrier.wait()
            try:
                st.register_report({"lab_no": "LAB-RACE-DUP", "cycle_id": "c1",
                                    "receipt": "same-report-receipt"})
            except StationError as exc:  # pragma: no cover - failure reporter
                errors.append(exc)

        threads = [threading.Thread(target=fire) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([], errors)
        self.assertEqual(1, len(st.reports))
        self.assertIn("same-report-receipt", st.receipts)


if __name__ == "__main__":
    unittest.main()
