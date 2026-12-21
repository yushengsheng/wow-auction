"""Market-only protocol observations with in-memory transport and storage."""
import copy
import json
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import Mock

import wow_auction.desktop as desktop
from wow_auction.market_service import MarketService, MarketSessionChanged
from tests.test_desktop import FakeBridge, snapshot
from tests.test_market_service import MemoryStore, export
from wow_auction.bridge.winbridge import InputBusy


def market_frame(seq=1, **changes):
    value = snapshot(seq, **changes)
    value["telemetry"].update(marketVersion=1, uiBusy=False, manualBusy=False)
    value["auctionMarket"] = export()
    return value


class MarketProjectionTests(unittest.TestCase):
    def parse(self, value):
        return desktop.parse_market_snapshot(json.dumps(value))

    def test_unrelated_trade_damage_does_not_hide_valid_market_data(self):
        damage = {"items": [{"price": -1}], "events": [{"seq": -1}], "spent": -1,
                  "receipts": "broken", "owned": "broken", "runSpent": -1,
                  "lastPost": "broken", "intent": "broken"}
        for key, invalid in damage.items():
            with self.subTest(field=key):
                value = market_frame(**{key: invalid})
                with self.assertRaises(desktop.ValidationError):
                    desktop.parse_snapshot(json.dumps(value))
                result = self.parse(value)
                self.assertEqual(result["auctionMarket"], export(queryReleased=False, processedRows=0,
                    missingRows=0, loadRequests=0, nameMissing=0, readStage=""))
                self.assertNotIn(key, result)
                self.assertNotIn("items", result)
                self.assertNotIn("events", result)

    def test_invalid_market_remains_isolated_from_complete_trading_observation(self):
        value = market_frame()
        value["auctionMarket"]["status"] = []
        with self.assertRaises(desktop.ValidationError):
            self.parse(value)
        trade = desktop.parse_snapshot(json.dumps(value))
        self.assertIsNone(trade["auctionMarket"])
        self.assertIn("marketError", trade)
        self.assertIn("items", trade)

    def test_both_lanes_reject_invalid_public_identity(self):
        for key, invalid in (("protocol", "other"), ("version", "other"), ("session", ""),
                             ("seq", 0), ("seq", True), ("ack", [])):
            for parser in (desktop.parse_snapshot, desktop.parse_market_snapshot):
                with self.subTest(field=key, invalid=invalid, parser=parser.__name__):
                    with self.assertRaises(desktop.ValidationError):
                        parser(json.dumps(market_frame(**{key: invalid})))
        for value in ("[]", "{", " " * 1_000_001):
            with self.subTest(input_size=len(value)), self.assertRaises(desktop.ValidationError):
                desktop.parse_market_snapshot(value)

    def test_market_rejects_corrupt_input_guards_and_pending_identity(self):
        for key, invalid in (("ah", 1), ("running", None), ("transaction", "false"),
                             ("unknown", 0), ("runPaused", []), ("pending", "other"),
                             ("actionId", "bad-id"), ("pendingTx", "broken")):
            with self.subTest(field=key), self.assertRaises(desktop.ValidationError):
                self.parse(market_frame(**{key: invalid}))
        for changes in ({"pending": "confirm", "actionId": ""}, {"pending": "", "actionId": "1"}):
            with self.subTest(changes=changes), self.assertRaises(desktop.ValidationError):
                self.parse(market_frame(**changes))

    def test_market_rejects_corrupt_telemetry_guards_and_capabilities(self):
        for key, invalid in (("uiBusy", 1), ("manualBusy", None), ("stopVersion", True),
                             ("autonomousRecoveryVersion", -1), ("stopKeyVersion", []),
                             ("marketVersion", True), ("challenge", []), ("frameSeq", 0),
                             ("publishedAt", float("nan"))):
            value = market_frame()
            value["telemetry"][key] = invalid
            with self.subTest(field=key), self.assertRaises(desktop.ValidationError):
                self.parse(value)

    def test_supported_market_command_ignores_unrelated_corruption(self):
        before = market_frame(spent=-1, items="broken", events="broken")
        after = market_frame(2, spent=-1, items="broken", events="broken", ack="market-test")
        after["auctionMarket"] = export(status="queued", scanId="market-test")
        bridge = FakeBridge([before, after])
        result = desktop.ProtocolClient(bridge).market_command("MARKETSTART", request_id="market-test")
        self.assertEqual(result["ack"], "market-test")
        self.assertEqual(bridge.commands, ["WAA1|market-test|MARKETSTART"])
        self.assertEqual(bridge.actions, 0)
        self.assertNotIn("spent", result)
        for capability in desktop.SERIAL_CAPABILITIES:
            self.assertEqual(result["telemetry"][capability], 1)

    def test_command_keeps_pause_auction_house_and_capability_fences_without_manual_pause(self):
        cases = []
        for key in ("uiBusy", "manualBusy"):
            value = market_frame()
            value["telemetry"][key] = True
            reply = market_frame(2, ack="focused-market")
            bridge = FakeBridge([value, reply])
            result = desktop.ProtocolClient(bridge).market_command("MARKETSTART", request_id="focused-market")
            self.assertEqual(result["ack"], "focused-market")
            self.assertEqual(bridge.commands, ["WAA1|focused-market|MARKETSTART"])
            self.assertEqual(bridge.actions, 0)
        cases.extend(((market_frame(runPaused=True), desktop.ValidationError),
                      (market_frame(ah=False), desktop.AuctionHouseClosed)))
        for key in ("stopVersion", "autonomousRecoveryVersion", "stopKeyVersion", "marketVersion"):
            value = market_frame()
            value["telemetry"][key] = 0
            cases.append((value, desktop.ValidationError))
        for value, error in cases:
            bridge = FakeBridge([value])
            with self.subTest(value=value), self.assertRaises(error):
                desktop.ProtocolClient(bridge).market_command("MARKETSTART")
            self.assertEqual((bridge.commands, bridge.actions), ([], 0))

    def test_market_service_waits_for_transaction_unknown_or_confirm(self):
        for changes in ({"transaction": True}, {"unknown": True}, {"pending": "confirm"}):
            bridge = FakeBridge([market_frame(**changes)])
            bridge.assert_ready = Mock()
            run = SimpleNamespace(stop=threading.Event(), shutdown=threading.Event(), paused=False,
                _ensure_bridge=Mock(), bridge=bridge, client=desktop.ProtocolClient(bridge), config=None,
                ledger=SimpleNamespace(state={"pending": None}))
            service = MarketService(MemoryStore())
            self.addCleanup(service.close)
            service.next_prune = float("inf")
            with self.subTest(changes=changes):
                self.assertFalse(service.tick(run))
                self.assertEqual(service.status()["state"], "waiting_helper")
                self.assertEqual((bridge.commands, bridge.actions), ([], 0))

    def test_market_frame_never_observes_or_rebinds_trading_state(self):
        first, changed = market_frame(100), market_frame(1, session="new-session")
        bridge = FakeBridge([first, changed, changed])
        client = desktop.ProtocolClient(bridge)
        client.snapshot()
        previous = copy.deepcopy(client.last_snapshot)
        client.ledger, client.on_snapshot = Mock(), Mock()
        client.on_event = Mock()
        client.market_snapshot()
        self.assertEqual(client.last_snapshot, previous)
        self.assertEqual((client.freshness.session, client.freshness.seq), (first["session"], 100))
        client.ledger.observe.assert_not_called()
        client.on_snapshot.assert_not_called()
        client.on_event.assert_not_called()
        with self.assertRaises(desktop.ValidationError):
            client.market_snapshot()

    def test_old_session_page_or_end_cannot_be_sent_after_reload(self):
        for operation in ("MARKETPAGE", "MARKETEND"):
            bridge = FakeBridge([market_frame(session="new-session")])
            with self.subTest(operation=operation), self.assertRaises(MarketSessionChanged):
                desktop.ProtocolClient(bridge).market_command(operation, scan_id="old-scan", page=1,
                                                             expected_session="old-session")
            self.assertEqual(bridge.commands, [])


if __name__ == "__main__":
    unittest.main()
