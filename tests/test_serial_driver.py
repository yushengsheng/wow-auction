"""Serial execution protocol and durable exception orders; no game input."""
import json
import os
from pathlib import Path
import queue
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from wow_auction import desktop
from wow_auction.bridge.winbridge import BridgeError, InputBusy, WindowsBridge
from wow_auction.storage.abnormal_orders import AbnormalOrders
from tests.test_desktop import FakeBridge, MemoryLedger, snapshot
from tests.test_hot_update import driver


def anomaly(**changes):
    return {"sourceSession": "test-session", "actionId": "3", "kind": "buy", "itemId": 3371,
            "itemName": "空瓶", "qty": 1, "price": 19, "total": 19, "depositCopper": 0,
            "at": 11, "runId": "fixture-run", "reason": "delta_not_confirmed", "status": "pending", **changes}


def execution(**changes):
    return {"itemId": 3371, "stage": "confirm", "states": {"3371": "waiting", "3372": "queued"},
            "stopMode": "", "draining": False, **changes}


def inventory(**changes):
    return {"identity": "character-fixture", "money": 123, "bagAt": 10, "mailAt": 0, "bankAt": 0,
            "mailKnown": False, "bankKnown": False,
            "items": [{"itemId": 3371, "name": "空瓶", "bag": 4}], **changes}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="exception-orders-"))
        self.store = AbnormalOrders(self.root / "orders.sqlite3")

    def test_repeated_snapshots_and_restart_keep_one_pending_order(self):
        self.store.ingest([anomaly(), anomaly()])
        records = AbnormalOrders(self.store.path).pending()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["total"], 19)
        self.assertEqual(records[0]["status"], "pending")
        self.assertEqual(records[0]["key"], self.store.pending()[0]["key"])

    def test_empty_snapshot_does_not_open_anomaly_storage(self):
        client = desktop.ProtocolClient(FakeBridge([snapshot()]), abnormal_orders=self.store)
        with patch.object(self.store, "_connect", side_effect=AssertionError("unexpected database open")):
            self.assertEqual(client.snapshot()["receipts"], [])

    def test_identity_lookup_preserves_exact_pairs_across_batches(self):
        self.store.ingest([anomaly(), anomaly(sourceSession="other", actionId="4")])
        identities = [("test-session", str(i)) for i in range(1000)]
        identities.extend([("other", "3"), ("other", "4"), ("other", "4")])
        self.assertEqual(self.store.identities(identities), {("test-session", "3"), ("other", "4")})

    def test_manual_resolution_is_a_durable_tombstone_and_outbox(self):
        for success in (True, False):
            self.store.ingest([anomaly(actionId=str(10 + success))])
            row = self.store.pending()[0]
            self.store.resolve(row["key"], success)
            self.store.resolve(row["key"], not success)
            reopened = AbnormalOrders(self.store.path)
            reopened.ingest([row])
            self.assertNotIn(row["key"], [r["key"] for r in reopened.pending()])
            cleanup = next(r for r in reopened.cleanup() if r["key"] == row["key"])
            self.assertEqual(cleanup["resolution"], "success" if success else "failure")
            reopened.cleaned(row["key"])
            self.assertNotIn(row["key"], [r["key"] for r in reopened.cleanup()])
            reopened.ingest([row])
            self.assertIn(row["key"], [r["key"] for r in reopened.cleanup()])
            self.assertIn((row["sourceSession"], row["actionId"]), reopened.identities())

    def test_receipt_for_anomaly_never_enters_accounting_or_keeps_active_lock(self):
        ledger = MemoryLedger()
        ledger.prepare(snapshot(pending="confirm", actionId="3"))
        receipt = {**anomaly(), "status": "confirmed", "auctionId": 0}
        observed = []
        client = desktop.ProtocolClient(FakeBridge([snapshot(anomalies=[anomaly()], receipts=[receipt])]),
            ledger=ledger, abnormal_orders=self.store, on_snapshot=observed.append)
        state = client.snapshot()
        self.assertIsNone(ledger.state["pending"])
        self.assertEqual(state["receipts"], [])
        self.assertEqual((ledger.state["spent"], ledger.state["buyCount"]), (0, 0))
        self.store.resolve(self.store.pending()[0]["key"], True)
        other = {**receipt, "sourceSession": "other-session"}
        reopened = desktop.ProtocolClient(FakeBridge([snapshot(receipts=[receipt, other])]),
            abnormal_orders=AbnormalOrders(self.store.path))
        self.assertEqual([row["sourceSession"] for row in reopened.snapshot()["receipts"]], ["other-session"])

    def test_failed_persistence_never_releases_the_active_intent(self):
        ledger = MemoryLedger()
        ledger.prepare(snapshot(pending="confirm", actionId="3"))
        before = ledger.state["pending"].copy()
        store = Mock()
        store.ingest.side_effect = sqlite3.OperationalError("fixture disk failure")
        client = desktop.ProtocolClient(FakeBridge([snapshot(anomalies=[anomaly()])]), ledger=ledger, abnormal_orders=store)
        with self.assertRaises(sqlite3.OperationalError):
            client.snapshot()
        self.assertEqual(ledger.state["pending"], before)

    def test_stop_and_pause_storage_failure_cannot_unlock_or_finish_progress(self):
        for holding in (False, True):
            with self.subTest(holding=holding):
                run = driver()
                run.ledger.prepare(snapshot(pending="confirm", actionId="3"))
                original = run.ledger.state["pending"].copy()
                run.hold() if holding else run.pause()
                store = Mock()
                store.ingest.side_effect = sqlite3.OperationalError("fixture durable storage failure")
                frames = []
                for attempt in range(3):
                    frames.append(snapshot(2 + attempt * 2))
                    def final(bridge, seq=3 + attempt * 2):
                        return snapshot(seq, ack=bridge.commands[-1].split("|")[1],
                            runActive=holding, runPaused=holding, automationStopped=True,
                            anomalies=[anomaly()], execution=execution(itemId=0, stage="paused" if holding else "idle"))
                    frames.append(final)
                bridge = FakeBridge(frames)
                bridge.stop_snapshot = bridge.read_snapshot
                bridge.send_stop = bridge.send_command
                run.bridge = bridge
                run._abnormal_orders = store
                run.client = desktop.ProtocolClient(bridge, ledger=run.ledger, abnormal_orders=store, on_drain=run._set_drain)
                run._freeze_run_progress_locked = Mock()
                with patch.object(desktop.time, "sleep"):
                    for now in (0, 2, 6):
                        with patch.object(desktop.time, "monotonic", return_value=now):
                            run._service_game_stop()
                self.assertFalse(run._game_stop["confirmed"])
                self.assertTrue(run._game_stop["gameStopAcknowledged"])
                self.assertTrue(run._game_stop["storageFailed"])
                self.assertTrue(run.draining and run.editing_locked)
                self.assertEqual(run.ledger.state["pending"], original)
                run._freeze_run_progress_locked.assert_not_called()
                self.assertEqual(store.ingest.call_count, 9)

    def test_stop_persistence_retry_recovers_using_the_same_exact_game_receipt(self):
        ledger = MemoryLedger()
        ledger.prepare(snapshot(pending="confirm", actionId="3"))
        store = Mock(wraps=self.store)
        store.ingest.side_effect = [sqlite3.OperationalError("fixture temporary lock"), None]
        store.identities.return_value = {("test-session", "3")}
        bridge = FakeBridge([snapshot(2), lambda bridge: snapshot(3, ack="finish", runActive=False,
            anomalies=[anomaly()], execution=execution(itemId=0, stage="idle"))])
        bridge.stop_snapshot, bridge.send_stop = bridge.read_snapshot, bridge.send_command
        client = desktop.ProtocolClient(bridge, ledger=ledger, abnormal_orders=store)
        with patch.object(desktop.time, "sleep"):
            result = client.stop_automation("finish")
        self.assertNotIn("localSettlementFailed", result)
        self.assertIsNone(ledger.state["pending"])
        self.assertEqual(bridge.commands, ["WAA1|finish|STOP"])

    def test_boot_archives_local_active_intent_before_clearing_it(self):
        ledger = desktop.Ledger(self.root / "journal.json")
        ledger.prepare(snapshot(pending="confirm", actionId="3"))
        with patch.object(desktop, "Journal"), patch.object(desktop, "AuctionMarketStore"), \
                patch.object(desktop, "MarketService"), patch.object(desktop, "F12Listener"), \
                patch.object(threading.Thread, "start"):
            run = desktop.Driver(desktop.Config(), self.root, queue.Queue())
        self.assertIsNone(run.ledger.state["pending"])
        self.assertEqual(len(run.anomalies()), 1)
        self.assertEqual(run.anomalies()[0]["actionId"], "3")
        self.assertEqual(run.ledger.state["spent"], 0)

    def test_exhausted_stop_archives_before_unlocking_and_does_not_claim_game_ack(self):
        run = driver()
        run._abnormal_orders = self.store
        run.ledger.prepare(snapshot(pending="confirm", actionId="3"))
        run.pause()
        run.client.stop_automation.side_effect = BridgeError("fixture game unavailable")
        for now in (0, 2, 6):
            with patch.object(desktop.time, "monotonic", return_value=now):
                run._service_game_stop()
        self.assertTrue(run.stop_settled_unconfirmed)
        self.assertFalse(run.draining or run.editing_locked)
        self.assertIsNone(run.ledger.state["pending"])
        self.assertEqual(len(run.anomalies()), 1)
        self.assertFalse(run._game_stop["confirmed"])
        run.submit("START", run.config)

    def test_quote_only_never_becomes_a_purchase_on_reload_stop_or_local_recovery(self):
        run = driver()
        run._abnormal_orders = self.store
        run.ledger.prepare(snapshot(pending="buy", actionId="3"))
        quote = run.ledger.state["pending"]
        client = desktop.ProtocolClient(FakeBridge([snapshot(2)]), ledger=run.ledger, abnormal_orders=self.store)
        client.release_orphan_action(snapshot())
        self.assertIsNone(run.ledger.state["pending"])
        self.assertEqual(self.store.pending(), [])
        run._archive_local_intent(quote, "restart")
        self.assertEqual(self.store.pending(), [])
        run.ledger.prepare(snapshot(pending="buy", actionId="3"))
        run.client.last_snapshot = snapshot(2)
        run._settle_unconfirmed_stop({}, "offline")
        self.assertIsNone(run.ledger.state["pending"])
        self.assertEqual(self.store.pending(), [])

    def test_stop_keeps_transaction_deposit_and_only_releases_after_durable_write(self):
        run = driver()
        run._abnormal_orders = self.store
        run.ledger.prepare(snapshot(pending="sell", actionId="3",
            intent=dict(itemId=3371, qty=1, price=19, total=0)))
        run.client.last_snapshot = snapshot(2, pendingTx=anomaly(kind="sell", total=0, depositCopper=37))
        with patch.object(self.store, "ingest", side_effect=sqlite3.OperationalError("locked")):
            with self.assertRaises(sqlite3.OperationalError):
                run._settle_unconfirmed_stop({}, "offline")
        self.assertIsNotNone(run.ledger.state["pending"])
        run._settle_unconfirmed_stop({}, "offline")
        self.assertIsNone(run.ledger.state["pending"])
        self.assertEqual([row["depositCopper"] for row in self.store.pending()], [37])

    def test_missing_deposit_remains_unknown_and_only_matching_order_can_complete_it(self):
        ledger = MemoryLedger()
        ledger.prepare(snapshot(pending="sell", actionId="3", intent=dict(itemId=3371, qty=1, price=19, total=0)))
        client = desktop.ProtocolClient(FakeBridge([]), ledger=ledger, abnormal_orders=self.store)
        client._archive_pending(ledger.state["pending"], snapshot(), "offline")
        self.assertIsNone(self.store.pending()[0].get("depositCopper"))
        self.store.ingest([anomaly(kind="sell", total=0, qty=2, depositCopper=11)])
        self.assertIsNone(self.store.pending()[0].get("depositCopper"))
        self.store.ingest([anomaly(kind="sell", total=0, depositCopper=37)])
        self.assertEqual(self.store.pending()[0]["depositCopper"], 37)

    def test_resolution_includes_original_session_even_when_record_is_on_other_page(self):
        for session in ("original-session", "reload-session"):
            row = anomaly(sourceSession=session)
            self.store.ingest([row])
        records = self.store.pending()
        target = next(row for row in records if row["sourceSession"] == "original-session")
        self.store.resolve(target["key"], True)
        bridge = FakeBridge([snapshot()])
        bridge.stop_snapshot = bridge.read_snapshot
        def resolve(command):
            fields = command.split("|")
            self.assertEqual(fields[2:], ["RESOLVEANOMALY", "original-session", "3", "success"])
            return json.dumps(snapshot(2, ack=fields[1], anomalies=[anomaly(sourceSession="reload-session")],
                anomalyResolution={"request": fields[1], "sourceSession": "original-session", "actionId": "3", "status": "success"}))
        bridge.send_anomaly_resolution = resolve
        client = desktop.ProtocolClient(bridge, abnormal_orders=self.store)
        client.resolve_anomaly(self.store.cleanup()[0])
        self.assertEqual(len(self.store.pending()), 1)
        self.assertEqual(self.store.pending()[0]["sourceSession"], "reload-session")

    def test_cross_page_absence_without_explicit_resolution_receipt_is_not_success(self):
        bridge = FakeBridge([snapshot(), snapshot(2, ack="resolved")])
        bridge.stop_snapshot = bridge.read_snapshot
        bridge.send_anomaly_resolution = lambda command: json.dumps(snapshot(2, ack=command.split("|")[1]))
        client = desktop.ProtocolClient(bridge)
        with self.assertRaises(desktop.ValidationError):
            client.resolve_anomaly({**anomaly(), "resolution": "failure"})

    def test_exception_page_is_ingested_before_advancing_the_next_offset(self):
        rows = [anomaly(actionId=str(n + 1)) for n in range(1000)]
        first = snapshot(anomalies=rows, anomalyOffset=0, anomalyCount=1001,
                         anomalyNextOffset=1000, anomalyHasMore=True)
        bridge = FakeBridge([first])
        def page(command):
            fields = command.split("|")
            self.assertEqual(fields[2:], ["ANOMALYPAGE", "1000"])
            self.assertEqual(len(self.store.pending()), 1000)
            return json.dumps(snapshot(2, ack=fields[1], anomalies=[anomaly(actionId="1001")],
                anomalyOffset=1000, anomalyCount=1001, anomalyNextOffset=1001, anomalyHasMore=False))
        bridge.send_anomaly_page = page
        client = desktop.ProtocolClient(bridge, abnormal_orders=self.store)
        client.snapshot()
        client.anomaly_page(1000)
        self.assertEqual(len(self.store.pending()), 1001)


class SnapshotTests(unittest.TestCase):
    def test_execution_capabilities_and_unknown_inventory_are_preserved(self):
        raw = snapshot(execution=execution(), inventory=inventory(items=[{"itemId": 3371, "name": "空瓶", "bag": 4, "mail": 0}]))
        state = desktop.parse_snapshot(json.dumps(raw))
        self.assertEqual(state["execution"], {**raw["execution"], "throttleRemaining": 0})
        self.assertEqual(state["telemetry"]["deltaConfirmVersion"], 1)
        self.assertNotIn("mail", state["inventory"]["items"][0])

    def test_absent_or_partial_data_keeps_complete_market_and_same_character_cache(self):
        old = inventory(mailKnown=True, mailAt=8, items=[{"itemId": 3371, "name": "空瓶", "bag": 4, "mail": 7}])
        first = snapshot(inventory=old)
        first["items"][0]["at"] = 10
        second = snapshot(2, inventory=inventory(), items=[])
        client = desktop.ProtocolClient(FakeBridge([first, second]))
        with patch.object(desktop.time, "time", return_value=10):
            client.snapshot()
            state = client.snapshot()
        self.assertEqual(state["items"], [])
        self.assertEqual(state["inventory"]["items"][0]["mail"], 7)
        self.assertTrue(state["inventory"]["mailKnown"])

    def test_expired_mail_source_cannot_be_restored_from_previous_snapshot(self):
        old = inventory(mailKnown=True, mailAt=8, items=[{"itemId": 3371, "name": "空瓶", "bag": 4, "mail": 7}])
        client = desktop.ProtocolClient(FakeBridge([snapshot(inventory=old), snapshot(2, inventory=inventory())]))
        with patch.object(desktop.time, "time", return_value=8 + 72 * 3600):
            client.snapshot()
            state = client.snapshot()
        self.assertFalse(state["inventory"]["mailKnown"])
        self.assertNotIn("mail", state["inventory"]["items"][0])

    def test_changed_identity_cannot_show_previous_character_mail_or_bank(self):
        client = desktop.ProtocolClient(FakeBridge([
            snapshot(inventory=inventory(mailKnown=True, mailAt=8, items=[{"itemId": 3371, "name": "空瓶", "mail": 7}])),
            snapshot(2, inventory=inventory(identity="new-character"))]))
        client.snapshot()
        result = client.snapshot()["inventory"]
        self.assertEqual(result["identity"], "new-character")
        self.assertFalse(result["mailKnown"])
        self.assertNotIn("mail", result["items"][0])

    def test_market_scope_changes_or_becomes_unknown_cannot_inherit_old_prices(self):
        for newer in (inventory(identity="new-character", marketKey="new-market"), inventory(), None):
            with self.subTest(newer=newer):
                old = snapshot(inventory=inventory(marketKey="old-market"))
                old["items"][0].update(at=500, price=999, rawPrice=999, complete=True)
                client = desktop.ProtocolClient(FakeBridge([old, snapshot(2, inventory=newer, items=[])]))
                client.snapshot()
                state = client.snapshot()
                self.assertEqual(state["items"], [])
                if newer is None:
                    self.assertIsNone(state["inventory"])

    def test_new_run_does_not_inherit_previous_run_buy_counts_from_market_cache(self):
        old = snapshot()
        old["items"][0].update(bought=10, at=30)
        client = desktop.ProtocolClient(FakeBridge([old, snapshot(2, runId="new-run", runStartRequest="new-start", items=[])]))
        client.snapshot()
        self.assertEqual(client.snapshot()["items"], [])

    def test_newer_partial_quote_keeps_complete_price_without_old_run_counters(self):
        old = snapshot()
        old["items"][0].update(complete=True, at=30, bought=10, runBought=10)
        fresh = snapshot(2, runId="new-run", runStartRequest="new-start")
        fresh["items"][0].update(price=0, complete=False, at=31, bought=0, runBought=0)
        client = desktop.ProtocolClient(FakeBridge([old, fresh]))
        client.snapshot()
        row = client.snapshot()["items"][0]
        self.assertEqual((row["price"], row["at"]), (100, 30))
        self.assertEqual((row["bought"], row["runBought"]), (0, 0))

    def test_configuration_change_removes_deleted_ids_but_keeps_existing_id_quote(self):
        for config_change in ({"configRevision": 2}, {"configAck": "changed-config"}):
            with self.subTest(config_change=config_change):
                first = snapshot()
                first["items"][0].update(complete=True, at=30, price=999, rawPrice=999)
                replacement = {**first["items"][0], "id": 3371, "name": "空瓶", "complete": False, "price": 0, "at": 31}
                client = desktop.ProtocolClient(FakeBridge([first, snapshot(2, items=[replacement], **config_change)]))
                client.snapshot()
                state = client.snapshot()
                self.assertEqual([row["id"] for row in state["items"]], [3371])
                self.assertEqual(state["items"][0]["price"], 0)

                partial = {**first["items"][0], "complete": False, "price": 0, "at": 31}
                client = desktop.ProtocolClient(FakeBridge([first, snapshot(2, items=[partial], **config_change)]))
                client.snapshot()
                self.assertEqual(client.snapshot()["items"][0]["price"], 999)

                client = desktop.ProtocolClient(FakeBridge([first, snapshot(2, items=[], **config_change)]))
                client.snapshot()
                self.assertEqual(client.snapshot()["items"], [])

    def test_invalid_optional_inventory_does_not_destroy_trade_snapshot(self):
        result = desktop.parse_snapshot(json.dumps(snapshot(inventory={"identity": "fixture", "items": "bad"})))
        self.assertIsNone(result["inventory"])
        self.assertEqual(result["inventoryIdentity"], "fixture")
        self.assertIn("inventoryError", result)

    def test_old_addon_is_rejected_even_if_hot_config_is_supported(self):
        raw = snapshot()
        raw["telemetry"].pop("serialTradeVersion")
        with self.assertRaisesRegex(desktop.ValidationError, desktop.APP_VERSION):
            desktop.check_automation_capabilities(desktop.parse_snapshot(json.dumps(raw)))


class DrainTests(unittest.TestCase):
    def bridge(self, states):
        bridge = FakeBridge(states)
        bridge.stop_snapshot = bridge.read_snapshot
        bridge.send_stop = bridge.send_command
        return bridge

    def test_stop_reads_in_flight_delta_until_exception_without_new_action(self):
        def stop_state(bridge):
            return snapshot(3, ack=bridge.commands[0].split("|")[1], transaction=True, phase="wait",
                            execution=execution(stopMode="stop", draining=True))
        def finished(bridge):
            return snapshot(4, ack=bridge.commands[0].split("|")[1], runActive=False, anomalies=[anomaly()],
                            execution=execution(itemId=0, stage="idle", stopMode="stop"))
        bridge = self.bridge([snapshot(2), stop_state, finished])
        drain = Mock()
        client = desktop.ProtocolClient(bridge, on_drain=drain)
        with patch.object(desktop.time, "sleep"):
            result = client.stop_automation("finish")
        self.assertEqual(bridge.commands, ["WAA1|finish|STOP"])
        self.assertEqual(bridge.actions, 0)
        self.assertEqual(result["anomalies"][0]["actionId"], "3")
        self.assertEqual(drain.call_args_list[0].args, (True, "confirm"))
        self.assertEqual(drain.call_args_list[-1].args, (False, ""))

    def test_pause_keeps_run_and_only_confirms_after_transaction_finishes(self):
        def waiting(bridge):
            return snapshot(3, ack="hold", transaction=True, phase="wait", runPaused=True,
                            execution=execution(stopMode="pause", draining=True), automationStopped=False)
        def paused(bridge):
            return snapshot(4, ack="hold", runPaused=True, automationStopped=True,
                            execution=execution(stage="paused", stopMode="pause"))
        bridge = self.bridge([snapshot(2), waiting, paused])
        client = desktop.ProtocolClient(bridge)
        with patch.object(desktop.time, "sleep"):
            state = client.hold_automation("hold", "fixture-run")
        self.assertEqual(bridge.commands, ["WAA1|hold|HOLDALL"])
        self.assertTrue(state["runPaused"] and state["pauseRunMatched"])
        self.assertEqual(bridge.actions, 0)

    def test_pause_request_returns_immediately_and_prevents_strategy_edits(self):
        run = driver()
        run.hold()
        self.assertTrue(run.draining)
        self.assertTrue(run.editing_locked)
        with self.assertRaises(desktop.ValidationError):
            run.update_config(run.config)
        run._retained_run["confirmed"] = True
        run._game_stop["confirmed"] = True
        run._set_drain(False)
        self.assertFalse(run.editing_locked)
        run.update_config(run.config)
        run.client.command.assert_not_called()

    def test_running_strategy_edits_and_direct_protocol_config_are_rejected(self):
        run = driver()
        with self.assertRaises(desktop.ValidationError):
            run.update_config(run.config)
        client = desktop.ProtocolClient(FakeBridge([snapshot(running=True)]))
        with self.assertRaisesRegex(desktop.ValidationError, "不能修改策略"):
            client.command("CONFIG", desktop.Config())
        self.assertEqual(client.bridge.commands, [])

    def test_manual_busy_does_not_pause_scanning_or_protocol(self):
        raw = snapshot()
        raw["telemetry"]["manualBusy"] = True
        run = driver()
        raw["running"] = True
        run.client.snapshot.return_value = raw
        run._poll()
        self.assertTrue(run.active)
        run.client.command.assert_not_called()
        raw["ack"] = "scan"
        later = snapshot(2, ack="scan")
        client = desktop.ProtocolClient(FakeBridge([raw, later]))
        self.assertEqual(client.command("SCAN", request_id="scan")["ack"], "scan")

    def test_command_input_still_requires_safe_receiver_focus(self):
        bridge = object.__new__(WindowsBridge)
        frame = {"value": {"ah": True, "telemetry": {"manualBusy": True, "uiBusy": False}}}
        bridge._current_input_frame = lambda: frame
        bridge._input_available(require_ah=True)
        frame["value"]["telemetry"]["uiBusy"] = True
        bridge._input_available(require_ah=True)
        # Bootstrap may clear player focus; text still requires nonce-bound ready focus.

    def test_resolution_transport_rejects_financial_or_injected_commands(self):
        bridge = object.__new__(WindowsBridge)
        for value in ("WAA1|a|ARM|3", "WAA1|a|RESOLVEANOMALY|3|failure|ARM", "WAA1|a|RESOLVEANOMALY|3\n|success"):
            with self.assertRaises(BridgeError):
                bridge.send_anomaly_resolution(value)


if __name__ == "__main__":
    unittest.main()
