"""Duration selection, legacy configuration, and submission identity contracts."""
from dataclasses import asdict
import copy
import json
import unittest
from unittest.mock import Mock

import wow_auction.desktop as desktop
from tests.test_desktop import FakeBridge, MemoryLedger, snapshot
import tests.test_market_lua as lua_base
import tests.test_trade_lua as trade_lua


class AuctionDurationTests(unittest.TestCase):
    def test_new_and_legacy_json_default_to_24_and_explicit_choices_survive(self):
        old = asdict(desktop.Rule(3371))
        old.pop("sellDuration")
        self.assertEqual(desktop.Rule(3371).sellDuration, 24)
        self.assertEqual(desktop.Config.parse({"rules": [old]}).rules[0].sellDuration, 24)
        for hours in (2, 8, 24):
            value = desktop.Config.parse({"rules": [{**old, "sellDuration": hours}]})
            self.assertEqual(desktop.Config.parse(json.loads(json.dumps(value.to_dict()))), value)
            self.assertEqual(value.rules[0].sellDuration, hours)

    def test_invalid_duration_cannot_be_saved_or_serialized(self):
        for value in (None, True, 0, 1, 3, 12, 48, 8.5, "8.0", "", "２４"):
            with self.subTest(value=value):
                with self.assertRaises(desktop.ValidationError):
                    desktop.Rule.parse({**asdict(desktop.Rule(3371)), "sellDuration": value})
                with self.assertRaises(desktop.ValidationError):
                    desktop.Rule(3371, sellDuration=value).wire()

    def test_two_hours_retains_legacy_wire_and_longer_choices_append_hours(self):
        legacy = desktop.Rule(3371, sellDuration=2).wire().split(",")
        self.assertEqual(len(legacy), 19)
        for hours in (8, 24):
            self.assertEqual(desktop.Rule(3371, sellDuration=hours).wire().split(","), legacy + [str(hours)])

    def test_unsupported_addon_rejects_longer_config_before_input(self):
        for hours in (8, 24):
            for operation in ("CONFIG", "START"):
                with self.subTest(hours=hours, operation=operation):
                    value = snapshot()
                    value["telemetry"].pop("auctionDurationVersion")
                    bridge = FakeBridge([value])
                    client = desktop.ProtocolClient(bridge)
                    with self.assertRaisesRegex(desktop.ValidationError, "不支持8/24"):
                        client.command(operation, desktop.Config(rules=(desktop.Rule(3371, sellDuration=hours),)))
                    self.assertFalse(bridge.commands)
                    self.assertFalse(client.last_command["submitted"])

    def test_supported_config_and_legacy_two_hours_send_the_expected_wire(self):
        for hours, capability in ((2, 0), (8, 1), (24, 1)):
            with self.subTest(hours=hours):
                before = snapshot()
                before["telemetry"]["auctionDurationVersion"] = capability
                bridge = FakeBridge([before, lambda bridge: snapshot(2, ack=bridge.commands[-1].split("|")[1])])
                desktop.ProtocolClient(bridge).command("CONFIG", desktop.Config(rules=(desktop.Rule(3371, sellDuration=hours),)))
                fields = bridge.commands[0].split("|")[5].split(",")
                self.assertEqual(len(fields), 19 if hours == 2 else 20)
                if hours != 2:
                    self.assertEqual(fields[-1], str(hours))

    def test_long_duration_requires_capability_before_preparation(self):
        value = snapshot(running=True, phase="ready", pending="sell",
                         intent={"itemId": 3371, "qty": 1, "total": 0, "price": 10, "sellDuration": 24})
        value["telemetry"]["auctionDurationVersion"] = 0
        book, prepare = MemoryLedger(), Mock()
        bridge = FakeBridge([value])
        with self.assertRaises(desktop.ValidationError):
            desktop.ProtocolClient(bridge, ledger=book, on_prepare=prepare).step()
        prepare.assert_not_called()
        self.assertIsNone(book.state["pending"])
        self.assertEqual((bridge.actions, bridge.commands), (0, []))

    def test_duration_is_part_of_the_exact_action_identity(self):
        before = desktop.parse_snapshot(json.dumps(snapshot(running=True, phase="ready", pending="sell",
            intent={"itemId": 3371, "qty": 1, "total": 0, "price": 10, "sellDuration": 8})))
        after = copy.deepcopy(before)
        after["intent"]["sellDuration"] = 24
        with self.assertRaises(desktop.ValidationError):
            desktop.ProtocolClient._check_action(after, before)

    def test_journal_keeps_optional_duration_and_old_pending_without_it(self):
        for hours in (None, 2, 8, 24):
            book = MemoryLedger()
            value = snapshot(running=True, phase="ready", pending="sell")
            if hours is not None:
                value["intent"]["sellDuration"] = hours
            book.prepare(value)
            path = Mock()
            path.exists.return_value = True
            path.stat.return_value.st_size = 1000
            path.read_text.return_value = json.dumps(book.state)
            self.assertEqual(desktop.Ledger(path).state, book.state)
        book.state["pending"]["intent"]["sellDuration"] = 12
        path.read_text.return_value = json.dumps(book.state)
        with self.assertRaises(desktop.ValidationError):
            desktop.Ledger(path)


@unittest.skipUnless(lua_base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class DurationProtocolLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        trade_lua.TradeLuaTests.setUpClass()
        cls.lua = trade_lua.TradeLuaTests.lua

    def test_python_config_through_real_lua_challenge_arm_post_and_receipt(self):
        for hours, api in ((2, 1), (8, 2), (24, 3)):
            with self.subTest(hours=hours):
                bridge = trade_lua.LuaTradeBridge(self, "{buyEnabled=false,sellBatch=5,filterEnabled=false}", setup_extra="""
local post=AH.PostCommodity
AH.PostCommodity=function(location,duration,qty,price)
    TRADE_CALLS.postDuration=duration
    post(location,duration,qty,price)
end
AH.CalculateCommodityDeposit=function(_,duration)
    TRADE_CALLS.depositDuration=duration
    return 0
end
command("WAA1|fixture-pause-config|HOLDALL",true,true)
function TL_finish_config()
    command("WAA1|fixture-resume-config|RESUME|"..DB.run.id,true,true)
    finishReads(TL_clock)
end
""")
                try:
                    book = MemoryLedger()
                    client = desktop.ProtocolClient(bridge, ledger=book)
                    rule = desktop.Rule(3371, buyEnabled=False, sellBatch=5, maxListed=100,
                                        filterEnabled=False, sellDuration=hours)
                    config = desktop.Config(rules=(rule,))
                    client.command("CONFIG", config, require_config_ack=True)
                    bridge.execute("TL_finish_config()")
                    result = client.step()
                    calls = json.loads(bridge.execute("return TL_counts()", True))
                    self.assertEqual((calls["depositDuration"], calls["postDuration"], calls["posts"]), (api, api, 1))
                    self.assertTrue(any(command.split("|")[2] == "CHALLENGE" for command in bridge.commands))
                    self.assertTrue(any(command.split("|")[2] == "ARM" for command in bridge.commands))
                    self.assertFalse(result["transaction"])
                    self.assertIsNone(book.state["pending"])
                    self.assertEqual(result["receipts"][-1]["kind"], "sell")
                finally:
                    bridge.close()


if __name__ == "__main__":
    unittest.main()
