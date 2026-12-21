"""Quantity exports and bounded rereads of the same sealed capture only."""
import unittest
import ctypes
import json
from unittest.mock import Mock

from wow_auction.bridge.winbridge import WindowsBridge, InputBusy, SnapshotUnavailable, BridgeTimeout
from wow_auction.market_service import parse_market_export
from tests import test_market_service as base
from tests import test_market_lua as native


class QuantityProtocolTests(unittest.TestCase):
    def test_new_quantity_export_preserves_bid_only_price_and_exact_integer_counts(self):
        value = base.export(version=2, status="complete", scanId="scan", marketKey="market", observedAt=10,
                            itemCount=2, rowCount=5, page=1, pageCount=1, items=[
                {"itemId": 1, "name": "材料", "price": 12.5, "quantity": 900},
                {"itemId": 2, "name": "仅竞价物品", "quantity": 3}])
        rows = parse_market_export(value)["items"]
        self.assertEqual((rows[0]["price"], rows[0]["quantity"]), (12.5, 900))
        self.assertEqual((rows[1]["price"], rows[1]["quantity"]), (None, 3))

    def test_quantity_format_rejects_missing_fractional_boolean_zero_and_overflow(self):
        for quantity in (None, True, 1.2, 0, -1, 2**53):
            with self.subTest(quantity=quantity), self.assertRaises(ValueError):
                parse_market_export(base.export(version=2, items=[
                    {"itemId": 1, "name": "材料", "price": 10, "quantity": quantity}]))
        with self.assertRaises(ValueError):
            parse_market_export(base.export(version=1, items=[{"itemId": 1, "name": "材料", "price": None}]))


class CachedPageRecoveryTests(unittest.TestCase):
    setUp = base.MarketServiceTests.setUp
    tick = base.MarketServiceTests.tick

    def sealed_first_page(self):
        self.tick()
        self.client.complete()
        self.client.current["auctionMarket"]["queryReleased"] = True
        self.tick()
        self.assertEqual(self.service.scan["page"], 2)
        self.assertEqual(len(self.service.scan["items"]), 256)

    def test_one_transient_failure_keeps_received_page_and_recovers_without_replicating(self):
        for error in (InputBusy("fixture"), SnapshotUnavailable("fixture"), BridgeTimeout("fixture")):
            with self.subTest(error=type(error).__name__):
                self.setUp()
                self.sealed_first_page()
                send, failed = self.client.market_command, [False]
                self.run._on_event = Mock()

                def transient(operation, **kwargs):
                    if operation == "MARKETPAGE" and not failed[0]:
                        failed[0] = True
                        raise error
                    return send(operation, **kwargs)

                self.client.market_command = transient
                self.assertFalse(self.tick())
                self.assertEqual(len(self.service.scan["items"]), 256)
                self.assertEqual(self.service.scan["page"], 2)
                self.assertFalse(self.service.status()["progress"])
                self.assertIn("第 2 页", self.service.status()["message"])
                self.assertEqual(self.client.current["auctionMarket"]["status"], "complete")
                self.at += 4
                self.tick()
                self.assertEqual(len(self.store.saved), 1)
                self.assertEqual(len(self.store.saved[0]["items"]), 257)
                self.assertEqual(sum(command[0] == "MARKETSTART" for command in self.client.commands), 1)
                self.assertIn("自动恢复", self.service.status()["message"])
                self.assertEqual([call.args[0] for call in self.run._on_event.call_args_list],
                                 ["market_transfer_wait", "market_transfer_recovered"])

    def test_lost_page_reply_rereads_idempotent_page_without_duplicate_items(self):
        self.sealed_first_page()
        send, failed = self.client.market_command, [False]

        def submitted_then_unread(operation, **kwargs):
            result = send(operation, **kwargs)
            if operation == "MARKETPAGE" and not failed[0]:
                failed[0] = True
                raise SnapshotUnavailable("reply publication pending")
            return result

        self.client.market_command = submitted_then_unread
        self.tick()
        self.at += 4
        self.tick()
        self.assertEqual(len(self.store.saved[0]["items"]), 257)
        self.assertEqual(len({row["itemId"] for row in self.store.saved[0]["items"]}), 257)

    def test_continuous_transfer_failure_is_bounded_and_does_not_commit(self):
        self.sealed_first_page()
        send, attempts = self.client.market_command, []

        def unavailable(operation, **kwargs):
            if operation == "MARKETPAGE":
                attempts.append(operation)
                raise InputBusy("fixture")
            return send(operation, **kwargs)

        self.client.market_command = unavailable
        for _ in range(7):
            self.at += 5
            self.tick()
        self.assertEqual(len(attempts), 4)
        self.assertIsNone(self.service.scan)
        self.assertEqual(self.store.saved, [])

    def test_stop_or_manifest_change_during_retry_cannot_restart_or_mix_captures(self):
        for stop in (False, True):
            with self.subTest(stop=stop):
                self.setUp()
                self.sealed_first_page()
                send = self.client.market_command
                self.client.market_command = Mock(side_effect=InputBusy("fixture"))
                self.tick()
                self.client.market_command = send
                if stop:
                    self.run.stop.set()
                else:
                    self.client.current["auctionMarket"]["rowCount"] += 1
                self.at += 5
                self.tick()
                self.assertIsNone(self.service.scan)
                self.assertEqual(self.store.saved, [])
                self.assertEqual(sum(command[0] == "MARKETSTART" for command in self.client.commands), 1)

    def test_quantity_data_is_committed_as_known_only_for_new_format(self):
        self.tick()
        self.client.items = [{"itemId": 1, "name": "竞价物品", "price": None, "quantity": 3}]
        self.client.complete()
        self.client.current["auctionMarket"].update(version=2, queryReleased=True)
        self.tick()
        self.assertTrue(self.store.saved[0]["quantity_known"])
        self.assertEqual(self.store.saved[0]["items"][0]["quantity"], 3)

    def test_sealed_end_failure_stays_in_release_state_and_commits_only_once(self):
        self.sealed_first_page()
        send = self.client.market_command

        def blocked_end(operation, **kwargs):
            if operation == "MARKETEND":
                raise InputBusy("fixture")
            return send(operation, **kwargs)

        self.client.market_command = blocked_end
        self.tick()
        self.assertTrue(self.service.releasing)
        self.assertTrue(self.service.scan["received"])
        self.assertEqual(self.service.scan.get("transferRetries", 0), 0)
        self.assertEqual(self.store.saved, [])
        self.client.market_command = send
        self.at += 4
        self.tick()
        for _ in range(3):
            self.tick()
        self.assertEqual(len(self.store.saved), 1)
        self.assertEqual(self.service.status()["revision"], 1)
        self.assertIsNone(self.service.scan)

    def test_expired_sealed_capture_during_wait_is_not_resubmitted_or_committed(self):
        self.sealed_first_page()
        send = self.client.market_command
        self.client.market_command = Mock(side_effect=SnapshotUnavailable("fixture"))
        self.tick()
        self.client.market_command = send
        self.client.current["auctionMarket"].update(status="cancelled", error="lease expired", items=[])
        self.at += 5
        self.tick()
        self.assertIsNone(self.service.scan)
        self.assertEqual(self.store.saved, [])
        self.assertEqual(sum(command[0] == "MARKETSTART" for command in self.client.commands), 1)

    def test_fresh_session_after_wait_cannot_reuse_old_page_or_scan_manifest(self):
        self.sealed_first_page()
        send = self.client.market_command
        self.client.market_command = Mock(side_effect=SnapshotUnavailable("fixture"))
        self.tick()
        self.client.market_command = send
        self.client.current["session"] = "fresh-session"
        self.at += 5
        self.tick()
        self.assertIsNone(self.service.scan)
        self.assertEqual(self.store.saved, [])
        self.assertEqual(sum(command[0] == "MARKETSTART" for command in self.client.commands), 1)


class SealedMarketInputTests(unittest.TestCase):
    def bridge(self, **market_changes):
        market = {"version": 2, "status": "complete", "scanId": "sealed", "queryReleased": True, **market_changes}
        value = object.__new__(WindowsBridge)
        value._current_input_frame = Mock(return_value={"value": {"ah": False, "auctionMarket": market,
            "telemetry": {"marketVersion": 1, "uiBusy": False, "manualBusy": False,
                          "receiverReady": False, "receiverNonce": "", "bootstrapActive": False}}})
        return value

    def test_sealed_pages_and_release_can_finish_after_auction_house_closes(self):
        value = self.bridge()
        value._input_available(market_request=("MARKETPAGE", "sealed"))
        value._input_available(market_request=("MARKETEND", "sealed"))
        with self.assertRaises(InputBusy):
            value._input_available(require_ah=True)

    def test_unsealed_wrong_capture_and_missing_state_do_not_get_a_page_guard_bypass(self):
        for changes in ({"status": "scanning"}, {"queryReleased": False}, {"scanId": "other"}, {"version": True}):
            with self.subTest(changes=changes), self.assertRaises(InputBusy):
                self.bridge(**changes)._input_available(market_request=("MARKETPAGE", "sealed"))
        value = self.bridge()
        value._current_input_frame.return_value = None
        with self.assertRaises(InputBusy):
            value._input_available(market_request=("MARKETPAGE", "sealed"))

    def test_player_focus_allows_bootstrap_but_unreleased_receiver_blocks_cached_reads(self):
        for key, flag in (("uiBusy", True), ("manualBusy", True), ("receiverReady", True),
                          ("receiverNonce", "old"), ("bootstrapActive", True)):
            value = self.bridge()
            value._current_input_frame.return_value["value"]["telemetry"][key] = flag
            with self.subTest(key=key):
                if key in {"uiBusy", "manualBusy"}:
                    value._input_available(market_request=("MARKETPAGE", "sealed"))
                else:
                    with self.assertRaises(InputBusy):
                        value._input_available(market_request=("MARKETPAGE", "sealed"))


@unittest.skipUnless(native.DLL.is_file(), "Standard Lua 5.1 required")
class NativeQuantityWireTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        native.MarketLuaTests.setUpClass()
        cls.lua = native.MarketLuaTests.lua

    def test_large_quantities_survive_real_lua_json_and_python_export_projection(self):
        for quantity in (10**14, 2**53 - 1):
            with self.subTest(quantity=quantity):
                state = self.lua.luaL_newstate()
                self.assertTrue(state)
                try:
                    self.lua.luaL_openlibs(state)
                    chunk = native.PRELUDE + native.MarketLuaTests.source + native.FIXTURE + '''
return json({version=2,status="complete",scanId="native",marketKey="fixture",observedAt=100,
 itemCount=1,rowCount=1,page=1,pageCount=1,items=arr({{itemId=1,name="Material",price=1.25,quantity=%s}})})
''' % quantity
                    status = self.lua.luaL_loadstring(state, chunk.encode("utf-8"))
                    if not status:
                        status = self.lua.lua_pcall(state, 0, 1, 0)
                    message = self.lua.lua_tolstring(state, -1, None)
                    self.assertEqual(status, 0, message.decode("utf-8", "replace") if message else "Lua error")
                    raw = json.loads(message.decode("utf-8"))
                    self.assertIs(type(raw["items"][0]["quantity"]), int)
                    projected = parse_market_export(raw)
                    self.assertEqual(projected["items"][0]["quantity"], quantity)
                    self.assertEqual(projected["items"][0]["price"], 1.25)
                finally:
                    self.lua.lua_close(state)


if __name__ == "__main__":
    unittest.main()
