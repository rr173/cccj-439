"""Write-ahead journal replay and concurrent reconciliation safety."""

import tempfile
import threading
import unittest
from pathlib import Path

from helpers import receive, setup_base

from paperstation.http_app import Api, build_server
from paperstation.journal import Journal, JournalReplayError, replay_journal
from paperstation.service import Station


def build_scenario(api: Api):
    def call(method, path, body=None):
        return api.dispatch(method, path, body or {}, {})[1]

    call("POST", "/workshops", {"id": "A", "name": "甲厂"})
    call("PUT", "/workshops/A/quota", {"month": "2026-12", "load_limit": "100"})
    call(
        "POST",
        "/cycles",
        {"id": "c1", "month": "2026-12",
         "volume_capacity": "1000", "load_capacity": "100"},
    )
    intake = call(
        "POST", "/intakes", {"workshop": "A", "volume": "100", "load": "10"}
    )["intake"]["id"]
    call("POST", f"/intakes/{intake}/verify", {"volume": "100", "load": "10"})
    call("POST", f"/intakes/{intake}/feed", {"cycle_id": "c1"})
    call("POST", "/cycles/c1/open", {})
    call("POST", "/cycles/c1/close", {})
    call(
        "PUT",
        "/finance/tariffs",
        {"month": "2026-12", "threshold": "5", "in_rate": "100", "over_rate": "300"},
    )
    call("POST", "/finance/bills", {"month": "2026-12", "receipt": "bill-dec"})
    call(
        "POST",
        "/bank/payments",
        {"bank_serial": "BK-1", "workshop": "A", "amount_cents": 2000,
         "receipt": "pay-1"},
    )
    # idempotent replay of the same receipt is journaled like any request but
    # must not create a second payment during replay either
    call(
        "POST",
        "/bank/payments",
        {"bank_serial": "BK-1", "workshop": "A", "amount_cents": 2000,
         "receipt": "pay-1"},
    )
    return intake


class JournalReplayTests(unittest.TestCase):
    def test_state_survives_restart_without_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp) / "state.journal")
            httpd, api, _, _ = build_server("127.0.0.1", 0, state_file=state)
            intake = build_scenario(api)
            api.journal.close()
            httpd.server_close()

            httpd2, api2, replayed, receipt_replays = build_server(
                "127.0.0.1", 0, state_file=state
            )
            self.assertGreater(replayed, 0)
            self.assertEqual(1, receipt_replays)
            st2 = api2.station
            self.assertEqual(1, len(st2.payments))
            self.assertEqual(1, len(st2.bills))
            original_bill_id = next(iter(st2.bills))
            # idempotent bill reissue after restart returns the same bill
            again = api2.dispatch(
                "POST", "/finance/bills",
                {"month": "2026-12", "receipt": "bill-dec"}, {},
            )[1]
            self.assertEqual(original_bill_id, again["bill"]["id"])
            # a plain re-send (no receipt) also retrieves the original
            plain = api2.dispatch(
                "POST", "/finance/bills", {"month": "2026-12"}, {}
            )[1]
            self.assertTrue(plain["reissued"])
            self.assertEqual(original_bill_id, plain["bill"]["id"])
            # a correction after restart still produces a consistent adjustment
            result = api2.dispatch(
                "POST",
                f"/intakes/{intake}/correct",
                {"mode": "post_hoc", "volume": "100", "load": "12",
                 "reason": "复检", "receipt": "corr-1"},
                {},
            )[1]
            self.assertEqual(1, len(result["adjustments"]))
            api2.journal.close()
            httpd2.server_close()

            # second restart: the adjustment survived and no duplicates appear
            httpd3, api3, _, _ = build_server("127.0.0.1", 0, state_file=state)
            self.assertEqual(1, len(api3.station.payments))
            self.assertEqual(1, len(api3.station.adjustments))
            account = api3.dispatch("GET", "/finance/accounts/A", {}, {})[1][
                "account"
            ]
            self.assertEqual(2600, account["months"][0]["receivable"]["cents"])
            api3.journal.close()
            httpd3.server_close()

    def test_disabled_journal_keeps_in_memory_semantics(self):
        httpd, api, replayed, _ = build_server("127.0.0.1", 0)
        self.assertEqual(0, replayed)
        self.assertFalse(api.journal.enabled)
        httpd.server_close()

    def test_corrupt_journal_fails_startup(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp) / "state.journal")
            with open(state, "w", encoding="utf-8") as fh:
                fh.write("{not valid json\n")
            with self.assertRaises(JournalReplayError):
                build_server("127.0.0.1", 0, state_file=state)


class ConcurrencyTests(unittest.TestCase):
    def test_concurrent_bank_serials_and_bill_issue_stay_consistent(self):
        st = setup_base()
        receive(st, "A", "100", "10", verify=("100", "10"), feed="cyc-1")
        st.open_cycle("cyc-1", {})
        st.close_cycle("cyc-1", {})
        st.set_tariff(
            {"month": "2026-12", "threshold": "5", "in_rate": "100",
             "over_rate": "300"}
        )
        errors = []

        def pay(n):
            try:
                st.register_payment(
                    {
                        "bank_serial": f"BK-{n}",
                        "workshop": "A",
                        "amount_cents": 100,
                        "receipt": f"receipt-{n}",
                    }
                )
            except Exception as exc:  # pragma: no cover - failure reporter
                errors.append(exc)

        def issue():
            try:
                for _ in range(20):
                    st.issue_bill({"month": "2026-12"})
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=pay, args=(n,)) for n in range(40)]
        threads.append(threading.Thread(target=issue))
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([], errors)
        # exactly one bill and one payment per serial/receipt
        self.assertEqual(1, len(st.bills))
        self.assertEqual(40, len(st.payments))
        self.assertEqual(40, len(st.bank_txns))
        self.assertEqual(40, len(st.receipts))
        account = st.account_view("A")["account"]
        # 40 * 100 = 4000 available; 2000 receivable, remainder unallocated
        self.assertEqual(2000, account["months"][0]["allocated"]["cents"])
        total_free = sum(
            p["available"]["cents"] for p in account["unallocated_payments"]
        )
        self.assertEqual(2000, total_free)

    def test_duplicate_receipt_under_race_registers_once(self):
        st = setup_base()
        barrier = threading.Barrier(8)
        errors = []

        def fire():
            barrier.wait()
            try:
                st.register_payment(
                    {
                        "bank_serial": "BK-RACE",
                        "workshop": "A",
                        "amount_cents": 777,
                        "receipt": "same-receipt",
                    }
                )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=fire) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([], errors)
        self.assertEqual(1, len(st.payments))
        self.assertEqual(1, len(st.bank_txns))


if __name__ == "__main__":
    unittest.main()
