"""Exact vendor counts and durable cost boundaries; all purchases are simulated."""
from copy import deepcopy
import os
import queue
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from types import SimpleNamespace

from wow_auction.merchant_service import VialClient, VialError, parse_quantities, parse_snapshot
from wow_auction.storage.accounting import AccountingStore
from wow_auction.desktop import Driver
from wow_auction.bridge.winbridge import WindowsBridge, BridgeError, InputStopped


class Clock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def receipt(request="purchase", **changes):
    return {"request": request, "sourceSession": "session-a", "itemId": 3371,
            "name": "空瓶", "qty": 1, "costCopper": 3, "at": 1796990400,
            "status": "confirmed", **changes}


class Bridge:
    def __init__(self):
        self.value = {"session": "session-a", "seq": 1, "ack": "", "merchant": {
            "version": 1, "open": True, "status": "idle", "request": "", "scanId": "",
            "merchantKey": "1:merchant-a", "wallet": 100000, "items": [
                {"itemId": i, "name": name, "priceCopper": price, "bundleQuantity": 5,
                 "maxStack": 20, "available": -1, "bag": 0}
                for i, name, price in [(3371, "空瓶", 18), (3372, "铅瓶", 180)]], "receipts": []}}
        self.calls, self.acks, self.scans = [], [], 0
        self.on_buy = self.on_scan = None
        self.read_failures = 0
        self.ack_fail = False

    def stop_snapshot(self):
        if self.read_failures:
            self.read_failures -= 1
            raise OSError("transient read")
        return deepcopy(self.value)

    def send_vial_command(self, wire, cancelled):
        fields = wire.split("|")
        self.last_command_submission = {"text": wire, "submitted": True}
        shop = self.value["merchant"]
        self.value.update(seq=self.value["seq"] + 1, ack=fields[1])
        shop["request"] = fields[1]
        if fields[2] == "VIALSCAN":
            self.scans += 1
            shop.update(status="ready", scanId="session-a:" + str(self.scans))
            if self.on_scan:
                self.on_scan(self)
        else:
            self.calls.append(fields)
            item_id, quantity, price, bundle = map(int, fields[4:8])
            self.assert_exact_token = fields[1] == fields[3]
            cost = price * quantity // bundle
            shop["wallet"] -= cost
            shop["receipts"].append(receipt(fields[1], itemId=item_id, qty=quantity, costCopper=cost))
            shop["status"] = "complete"
            if self.on_buy:
                self.on_buy(self)

    def ack_vial_receipt(self, wire):
        if self.ack_fail:
            raise OSError("ack unavailable")
        self.acks.append(wire)
        parts = wire.split("|")
        self.value["merchant"]["receipts"] = [r for r in self.value["merchant"]["receipts"]
            if not (r["sourceSession"] == parts[3] and r["request"] == parts[4] and r["status"] == "confirmed")]


class VialServiceTests(unittest.TestCase):
    def setUp(self):
        self.bridge, self.clock = Bridge(), Clock()
        self.store = Mock()
        self.cancelled = False
        self.client = VialClient(self.bridge, accounting=self.store, clock=self.clock,
            sleep=self.clock.sleep, timeout=1, cancelled=lambda: self.cancelled)

    def execute(self, quantity=1, item=3371):
        return self.client.execute("VIALBUY", [{"itemId": item, "quantity": quantity}], "job")

    def test_one_means_one_not_five_and_fractional_quote_uses_actual_cost(self):
        result = self.execute()
        self.assertEqual([int(c[5]) for c in self.bridge.calls], [1])
        self.assertTrue(self.bridge.assert_exact_token)
        self.assertEqual((result["rows"][0]["bought"], result["spentCopper"]), (1, 3))
        self.assertEqual(self.store.import_receipts.call_args.args[0][0]["total"], 3)
        self.assertEqual(len(self.bridge.acks), 1)

    def test_simulated_large_request_chunks_exact_remainder(self):
        result = self.execute(47)
        self.assertEqual([int(c[5]) for c in self.bridge.calls], [20, 20, 7])
        self.assertEqual(result["rows"][0]["bought"], 47)

    def test_leaded_one_actual_cost(self):
        self.assertEqual(self.execute(item=3372)["spentCopper"], 36)

    def test_cancel_before_send_never_waits_or_purchases(self):
        current = self.client.scan()
        self.cancelled = True
        with self.assertRaises(VialError):
            self.client.buy(current, current["merchant"]["items"][0], 1)
        self.assertEqual((self.bridge.calls, self.clock.now), ([], 0))

    def test_cancel_after_submit_still_confirms_and_persists_no_second_purchase(self):
        self.bridge.on_buy = lambda bridge: setattr(self, "cancelled", True)
        result = self.execute(21)
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(len(self.bridge.calls), 1)
        self.assertEqual(self.store.import_receipts.call_args.args[0][0]["qty"], 20)
        self.assertEqual(self.bridge.acks, [])

    def test_transient_read_after_submit_retries_readonly(self):
        self.bridge.on_buy = lambda bridge: setattr(bridge, "read_failures", 2)
        self.assertEqual(self.execute()["spentCopper"], 3)
        self.assertEqual((len(self.bridge.calls), self.clock.now), (1, .2))

    def test_persistent_read_errors_drain_to_deadline_never_resubmit(self):
        self.bridge.on_buy = lambda bridge: setattr(bridge, "read_failures", 1000)
        with self.assertRaises(VialError):
            self.execute(21)
        self.assertGreaterEqual(self.clock.now, 1)
        self.assertEqual(len(self.bridge.calls), 1)

    def test_identity_change_latches_no_followup_even_if_original_receipt_returns(self):
        reader = self.bridge.stop_snapshot
        changed = [False]
        def read():
            value = reader()
            if self.bridge.calls and not changed[0]:
                changed[0] = True
                value["session"] = "other-session"
            return value
        self.bridge.stop_snapshot = read
        with self.assertRaisesRegex(VialError, "曾发生变化") as error:
            self.execute(21)
        self.assertEqual(error.exception.result["rows"][0]["bought"], 20)
        self.assertEqual(len(self.bridge.calls), 1)

    def test_ambiguous_send_observes_original_receipt_without_resubmit(self):
        def fail(bridge):
            raise OSError("transport failed after submit")
        self.bridge.on_buy = fail
        self.assertEqual(self.execute()["spentCopper"], 3)
        self.assertEqual(len(self.bridge.calls), 1)

    def test_definite_unsent_failure_stops_immediately(self):
        current = self.client.scan()
        def fail(wire, cancelled):
            self.bridge.last_command_submission = {"text": wire, "submitted": False}
            raise OSError("not submitted")
        self.bridge.send_vial_command = fail
        with self.assertRaises(OSError):
            self.client.buy(current, current["merchant"]["items"][0], 1)
        self.assertEqual(self.clock.now, 0)

    def test_merchant_change_stops_later_chunks(self):
        self.bridge.on_scan = lambda b: b.value["merchant"].update(
            merchantKey="2:merchant-b" if b.scans > 1 else "1:merchant-a")
        with self.assertRaisesRegex(VialError, "商人或价格") as error:
            self.execute(21)
        self.assertEqual(len(self.bridge.calls), 1)
        self.assertEqual(error.exception.result["rows"][0]["bought"], 20)

    def test_price_change_stops_later_chunks(self):
        def changed(b):
            if b.scans > 1:
                b.value["merchant"]["items"][0]["priceCopper"] += 1
        self.bridge.on_scan = changed
        with self.assertRaisesRegex(VialError, "商人或价格"):
            self.execute(21)
        self.assertEqual(len(self.bridge.calls), 1)

    def test_durable_cost_failure_never_acknowledges_or_continues(self):
        def fail(records, **kwargs):
            if records:
                raise OSError("disk unavailable")
        self.store.import_receipts.side_effect = fail
        with self.assertRaisesRegex(VialError, "成本账本") as error:
            self.execute(21)
        self.assertEqual((len(self.bridge.calls), self.bridge.acks), (1, []))
        self.assertEqual(error.exception.result["rows"][0]["bought"], 20)

    def test_ack_failure_keeps_success_and_receipt_for_next_scan(self):
        self.bridge.ack_fail = True
        self.assertEqual(self.execute()["status"], "done")
        self.assertEqual(len(self.bridge.value["merchant"]["receipts"]), 1)
        self.bridge.ack_fail = False
        self.client.scan()
        self.assertEqual((len(self.bridge.calls), len(self.bridge.acks)), (1, 1))

    def test_full_1024_history_imports_in_bounded_batches_unknown_never_acked(self):
        rows = [receipt("r" + str(i)) for i in range(1023)] + [receipt("unknown", status="unknown")]
        self.bridge.value["merchant"]["receipts"] = rows
        parse_snapshot(self.bridge.value)
        self.client.persist(rows)
        self.assertEqual([len(c.args[0]) for c in self.store.import_receipts.call_args_list], [500, 500, 23])
        self.assertEqual(len(self.bridge.acks), 4)
        self.assertEqual(self.bridge.value["merchant"]["receipts"][-1]["request"], "unknown")

    def test_invalid_quantities_and_duplicate_items(self):
        for value in (True, -1, 1.2, 1000001, "1"):
            with self.subTest(value=value), self.assertRaises(VialError):
                parse_quantities([{"itemId": 3371, "quantity": value}])
        with self.assertRaises(VialError):
            parse_quantities([{"itemId": 3371, "quantity": 1}] * 2)

    @unittest.skipUnless(os.environ.get("WAA_VIAL_TEST_ROOT"), "task-owned cost directory required")
    def test_real_accounting_idempotence_preserves_exact_fractional_basis(self):
        with TemporaryDirectory(dir=os.environ["WAA_VIAL_TEST_ROOT"]) as directory:
            with_store = AccountingStore(Path(directory))
            try:
                self.client.accounting = with_store
                rows = [receipt(), receipt("purchase-two", qty=2, costCopper=7)]
                self.client.persist(rows)
                self.client.persist(rows)
                self.assertEqual(with_store.summary()["purchaseCopper"], 10)
                self.assertEqual(len(with_store.entries()), 2)
                self.bridge.acks.clear()
                with self.assertRaisesRegex(VialError, "成本账本"):
                    self.client.persist([receipt(costCopper=4)])
                self.assertEqual(self.bridge.acks, [])
            finally:
                with_store.close()


class VialBoundaryTests(unittest.TestCase):
    def test_bridge_accepts_exact_individual_quantity_and_rejects_ambiguous_wires(self):
        bridge = WindowsBridge.__new__(WindowsBridge)
        bridge.send_command = Mock()
        valid = "WAA1|session:1|VIALBUY|session:1|3371|1|18|5|4"
        bridge.send_vial_command(valid, lambda: False)
        bridge.send_command.assert_called_once_with(valid)
        for wire in (valid.replace("|1|18|", "|0|18|"), valid.replace("|3371|", "|42|"),
                     valid + "|extra", "WAA1|x|ARM", "WAA1|x|VIALACK|a|b"):
            with self.subTest(wire=wire), self.assertRaises(BridgeError):
                bridge.send_vial_command(wire, lambda: False)
        self.assertIsNone(bridge._vial_cancel_guard)

    def test_cancelled_bridge_does_not_submit_and_ack_is_nonfinancial_only(self):
        bridge = WindowsBridge.__new__(WindowsBridge)
        bridge.send_command = Mock()
        with self.assertRaises(InputStopped):
            bridge.send_vial_command("WAA1|x|VIALSCAN", lambda: True)
        bridge.send_command.assert_not_called()
        bridge.ack_vial_receipt("WAA1|ack|VIALACK|session|buy")
        bridge.send_command.assert_called_once()
        with self.assertRaises(BridgeError):
            bridge.ack_vial_receipt("WAA1|x|VIALBUY|s|3371|1|18|5|4")
        self.assertIsNone(bridge._stop_thread)
        self.assertIsNone(bridge._resolution_command)

    def driver(self):
        driver = Driver.__new__(Driver)
        driver.active = driver.mailbox_busy = driver.vial_busy = False
        driver._retained_run = None
        driver.jobs_lock = threading.Lock()
        driver.shutdown = threading.Event()
        driver._vial_cancel = threading.Event()
        driver.jobs = queue.Queue(maxsize=2)
        driver.ledger = SimpleNamespace(state={"pending": None})
        driver.emergency = SimpleNamespace(request_token=lambda: 4, generation=4, latched=threading.Event())
        driver.market_service = SimpleNamespace(scan=None)
        return driver

    def test_driver_uses_existing_queue_and_locks_editing_until_finished(self):
        driver = self.driver()
        request = driver.submit_vials("VIALBUY", [{"itemId": 3371, "quantity": 1}])
        job = driver.jobs.get_nowait()
        self.assertEqual(job[:2], (request, "VIALBUY"))
        self.assertEqual(driver._vial_quantities, [{"itemId": 3371, "quantity": 1}])
        self.assertTrue(driver.editing_locked)
        driver.cancel_vials()
        self.assertTrue(driver._vial_cancel.is_set())
        self.assertTrue(driver.vial_busy)
        driver._finish_vials(request)
        self.assertFalse(driver.vial_busy)
        self.assertFalse(driver.editing_locked)
        driver.jobs.task_done()

    def purchase_driver(self):
        driver = self.driver()
        driver.bridge = Bridge()
        driver.stop = threading.Event()
        driver.emergency.pressed = lambda: False
        driver.notices = queue.Queue()
        driver._connect_auxiliary_request = Mock()
        driver.client = None
        driver.accounting = Mock()
        driver.journal = SimpleNamespace(mailbox_profit=Mock())
        return driver

    def test_preview_binds_session_merchant_and_all_selected_prices_before_first_purchase(self):
        for field in ("session", "merchantKey", "priceCopper", "bundleQuantity", "missing", "sold_out"):
            with self.subTest(field=field):
                driver = self.purchase_driver()
                catalog = VialClient(driver.bridge).execute("VIALSCAN", [], "preview")["catalog"]
                rows = [{"itemId": i, "quantity": 1} for i in (3371, 3372)]
                request = driver.submit_vials("VIALBUY", rows, catalog=catalog)
                state = driver.bridge.value
                shop = state["merchant"]
                if field == "session":
                    state["session"] = "session-b"
                elif field == "merchantKey":
                    shop[field] = "2:merchant-b"
                elif field == "missing":
                    shop["items"].pop()
                elif field == "sold_out":
                    shop["items"][1]["available"] = 0
                else:
                    shop["items"][1][field] += 1
                    catalog["items"][1][field] += 1  # UI changes cannot replace the submitted quote.
                with self.assertRaisesRegex(VialError, "重新读取商店"):
                    driver._run_vial_job(request, "VIALBUY", 4, True, None)
                self.assertEqual(driver.bridge.calls, [])
                self.assertFalse(driver.vial_busy)

    def test_unselected_price_and_scan_id_change_do_not_block_purchase(self):
        driver = self.purchase_driver()
        catalog = VialClient(driver.bridge).execute("VIALSCAN", [], "preview")["catalog"]
        driver.bridge.value["merchant"]["items"][1]["priceCopper"] += 1
        request = driver.submit_vials("VIALBUY", [{"itemId": 3371, "quantity": 1}], catalog=catalog)
        result = driver._run_vial_job(request, "VIALBUY", 4, True, None)
        self.assertEqual((len(driver.bridge.calls), result["spentCopper"]), (1, 3))
        self.assertEqual(driver.journal.mailbox_profit.record_purchases.call_args.args[0][0]["total"], 3)
        self.assertEqual(driver.ledger.state, {"pending": None})

    def test_driver_rejects_competing_auction_mail_market_pending(self):
        for attr in ("active", "paused", "mailbox_busy", "vial_busy"):
            driver = self.driver()
            if attr == "paused":
                driver._retained_run = {"confirmed": True, "generation": 4}
            else:
                setattr(driver, attr, True)
            with self.subTest(attr=attr), self.assertRaises(VialError):
                driver.submit_vials("VIALSCAN")
        for target in ("market", "pending"):
            driver = self.driver()
            if target == "market":
                driver.market_service.scan = object()
            else:
                driver.ledger.state["pending"] = object()
            with self.assertRaises(VialError):
                driver.submit_vials("VIALSCAN")


if __name__ == "__main__":
    unittest.main()
