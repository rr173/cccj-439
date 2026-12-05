"""End-to-end tests against the local HTTP interface."""

import json
import threading
import unittest
import urllib.error
import urllib.request
from decimal import Decimal
from fractions import Fraction

from helpers import setup_base

from paperstation.http_app import build_server
from paperstation.service import Station


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd, cls.api = build_server("127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        station = Station(precision=6)
        self.api.station = station
        self.api.station_lock = station.lock

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def seed(self, st=None):
        """Set up through the HTTP API so the server-owned state is used."""
        s = self.api.station
        s.create_workshop({"id": "A", "name": "甲厂"})
        s.create_workshop({"id": "B", "name": "乙厂"})
        s.set_quota("A", {"month": "2026-12", "load_limit": "100"})
        s.set_quota("B", {"month": "2026-12", "load_limit": "100"})
        s.create_cycle(
            {"id": "cyc-1", "month": "2026-12",
             "volume_capacity": "1000", "load_capacity": "100"}
        )
        return s


class HttpFlowTests(ServerCase):
    def test_full_happy_path_over_http(self):
        self.seed()
        _, res = self.call("POST", "/intakes",
                           {"workshop": "A", "volume": "100", "load": "10"})
        intake = res["intake"]["id"]
        _, res = self.call("POST", f"/intakes/{intake}/verify",
                           {"volume": "90", "load": "9"})
        self.assertEqual("90", res["intake"]["actual"]["volume"]["exact"])
        _, res = self.call("POST", f"/intakes/{intake}/stage", {"slot": 1})
        self.assertEqual("in_slot", res["intake"]["status"])
        _, res = self.call("POST", "/cycles/cyc-1/preview",
                           {"kind": "slot_transfer", "slot_id": "slot-1", "volume": "45"})
        plan = res["plan"]
        self.assertTrue(plan["acceptable"])
        self.assertEqual("45", plan["volume"]["exact"])
        _, res = self.call("POST", "/withdrawals",
                           {"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "45"})
        self.assertEqual("45", res["cycle"]["used_volume"]["exact"])
        status, res = self.call("GET", "/cycles/cyc-1")
        self.assertEqual(200, status)
        self.assertEqual(1, len(res["entries"]))
        self.assertEqual("A", res["entries"][0]["allocations"][0]["workshop"])

    def test_preview_does_not_mutate_state(self):
        self.seed()
        s = self.api.station
        res = self.call("POST", "/intakes", {"workshop": "A", "volume": "50", "load": "5"})[1]
        s.verify_intake(res["intake"]["id"], {"volume": "50", "load": "5"})
        s.stage_intake(res["intake"]["id"], {"slot_id": "slot-1"})
        _, body = self.call(
            "POST", "/cycles/cyc-1/preview",
            {"kind": "slot_transfer", "slot_id": "slot-1", "volume": "50"},
        )
        self.assertEqual(0, len(s.cycle("cyc-1").entry_ids))
        self.assertEqual(1, len(s.slots["slot-1"].contributions))
        self.assertEqual(0, len(s.reservations))

    def test_error_payload_shape(self):
        status, body = self.call("GET", "/cycles/nope")
        self.assertEqual(404, status)
        self.assertEqual("not_found", body["error"]["code"])

    def test_bad_json_is_rejected(self):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/workshops",
            data=b"{not json",
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request)
        self.assertEqual(400, ctx.exception.code)

    def test_html_encoded_json_number_keeps_no_float_error(self):
        # Decimal strings parse exactly; 0.1 + 0.2 style drift is impossible.
        self.seed()
        s = self.api.station
        for volume in ("0.1", "0.2"):
            r = s.create_intake({"workshop": "A", "volume": volume, "load": "0"})
            s.verify_intake(r["intake"]["id"], {"volume": volume, "load": "0"})
            s.stage_intake(r["intake"]["id"], {"slot_id": "slot-2"})
        comp = s.slot_composition("slot-2")
        self.assertEqual(Decimal("0.3"), Decimal(comp["A"][0].numerator) / Decimal(comp["A"][0].denominator))

    def test_precision_parameter_controls_display_only(self):
        self.seed()
        s = self.api.station
        a = s.create_intake({"workshop": "A", "volume": "1/3", "load": "0"})
        s.verify_intake(a["intake"]["id"], {"volume": "1/3", "load": "0"})
        s.stage_intake(a["intake"]["id"], {"slot_id": "slot-1"})
        b = s.create_intake({"workshop": "B", "volume": "2", "load": "0"})
        s.verify_intake(b["intake"]["id"], {"volume": "2", "load": "0"})
        s.stage_intake(b["intake"]["id"], {"slot_id": "slot-1"})
        # Slot holds 1/3 + 2 = 7/3.  Pulling 1 takes 3/7 of each share:
        # A keeps 1/3 * 4/7 = 4/21 exactly.
        s.withdraw_slot({"slot_id": "slot-1", "cycle_id": "cyc-1", "volume": "1"})
        _, body = self.call("GET", "/slots/slot-1?precision=2")
        exact = {i["workshop"]: i["volume"]["exact"] for i in body["composition"]}
        display = {i["workshop"]: i["volume"]["display"] for i in body["composition"]}
        self.assertEqual("4/21", exact["A"])
        self.assertEqual("0.19", display["A"])
        _, body = self.call("GET", "/slots/slot-1?precision=8")
        display = {i["workshop"]: i["volume"]["display"] for i in body["composition"]}
        self.assertEqual("0.19047619", display["A"])
        # Exact balances did not move because of the two displays.
        self.assertEqual(Fraction(4, 21), s.slot_composition("slot-1")["A"][0])

    def test_duplicate_receipt_returns_original_without_double_booking(self):
        self.seed()
        s = self.api.station
        r = s.create_intake({"workshop": "A", "volume": "100", "load": "10"})
        s.verify_intake(r["intake"]["id"], {"volume": "100", "load": "10"})
        body = {"cycle_id": "cyc-1", "receipt": "receipt-feed-1"}
        first = self.call("POST", f"/intakes/{r['intake']['id']}/feed", body)
        second = self.call("POST", f"/intakes/{r['intake']['id']}/feed", body)
        self.assertEqual(first[1], second[1])
        self.assertEqual(100, s.cycle_used(s.cycle("cyc-1"))[0])

    def test_compliance_report_lists_blocks_and_reviews(self):
        self.seed()
        s = self.api.station
        r = s.create_intake({"workshop": "A", "volume": "100", "load": "10"})
        s.verify_intake(r["intake"]["id"], {"volume": "100", "load": "10"})
        s.feed_intake(r["intake"]["id"], {"cycle_id": "cyc-1"})
        s.resize_cycle("cyc-1", {"volume_capacity": "50"})
        s.open_review("manual", {"note": "人工复核"})
        _, body = self.call("GET", "/compliance?month=2026-12")
        self.assertEqual(1, len(body["over_limit_cycles"]))
        self.assertEqual(1, len(body["pending_reviews"]))
        self.assertEqual(1, len(body["open_over_limit_orders"]))
        _, resolved = self.call(
            "POST", f"/reviews/{body['pending_reviews'][0]['id']}/resolve",
            {"resolution": "已核对"},
        )
        self.assertEqual("resolved", resolved["review"]["status"])


if __name__ == "__main__":
    unittest.main()
