"""Real Python protocol ↔ inert Lua addon market transfer; no game or accounts."""
import json
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import wow_auction.desktop as desktop
import tests.test_market_lua as base
import tests.test_trade_lua as trade
from tests.test_market_service import MemoryStore
from wow_auction.market_service import MarketService


SETUP = r'''
GetServerTime=function() return 1700000000 + math.floor(TL_clock.now) end
S.ownedAt=GetServerTime()
for _,value in pairs(S.items) do if value.complete then value.at=GetServerTime() end end
GetRealmName=function() return "fixture-server" end
UnitFactionGroup=function() return "Horde" end
GetRealZoneText=function() return "fixture-city" end
GetSubZoneText=function() return "fixture-auction" end
C_Map={GetBestMapForUnit=function() return 85 end}
AM_requests=0
AH.ReplicateItems=function() AM_requests=AM_requests+1 end
AH.GetNumReplicateItems=function() return 601 end
AH.GetReplicateItemInfo=function(index)
    return "fixture-item-"..(index+1),nil,3,1,true,1,nil,0,0,101+index,0,nil,nil,nil,nil,0,index+1,true
end
AH.IsThrottledMessageSystemReady=function() return true end
hooksecurefunc=function(object,name,callback)
    local original=object[name]
    object[name]=function(...) original(...); callback(...) end
end
Market.installHook()
function AM_finish()
    Market.tick()
    onEvent("REPLICATE_ITEM_LIST_UPDATE")
    TL_clock.now=TL_clock.now+2
    Market.tick()
end
function AM_close() setAuctionHouseVisible(false,true) end
function AM_stop() command("WAA1|fixture-stop|HOLDALL",true,true) end
function AM_late() onEvent("REPLICATE_ITEM_LIST_UPDATE");TL_clock.now=TL_clock.now+10;Market.tick() end
function AM_newSession()
    Market.cancel("fixture reload")
    S.session, S.seq = "fixture-reloaded", 0
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing inert Lua runtime unavailable")
class AuctionMarketFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        trade.TradeLuaTests.setUpClass()
        cls.lua = trade.TradeLuaTests.lua

    def setUp(self):
        self.bridge = trade.LuaTradeBridge(self, "{buyCap=2}", SETUP)
        self.bridge.assert_ready = lambda: None
        self.client = desktop.ProtocolClient(self.bridge)
        self.store = MemoryStore()
        self.at = 1700000100.0
        self.service = MarketService(self.store, clock=lambda: self.at, monotonic=lambda: self.at)
        self.addCleanup(self.service.close)
        self.run = SimpleNamespace(stop=threading.Event(), shutdown=threading.Event(), paused=False,
            config=None, _ensure_bridge=Mock(), bridge=self.bridge, client=self.client,
            ledger=SimpleNamespace(state={"pending": None}))

    def tearDown(self):
        self.bridge.close()

    def tick(self):
        self.at += 1
        result = self.service.tick(self.run)
        task = self.service._storage
        if task is not None:
            self.assertTrue(task.done.wait(1))
            self.service._collect_storage(self.run)
        return result

    def test_all_lua_pages_pass_real_parser_then_commit_without_actions(self):
        before = self.client.snapshot()
        self.assertEqual(before["execution"]["itemId"], 3371)
        self.assertFalse(before["execution"]["draining"])
        self.assertTrue(self.tick())
        self.bridge.execute("AM_finish()")
        for _ in range(3):
            self.tick()
        self.assertEqual(len(self.store.saved), 1)
        self.assertEqual(len(self.store.saved[0]["items"]), 601)
        self.assertAlmostEqual(self.store.saved[0]["items"][0]["price"], 101/3)
        self.assertEqual(self.store.saved[0]["items"][-1]["itemId"], 601)
        after = self.client.snapshot()
        self.assertEqual(after["runId"], before["runId"])
        self.assertEqual(after["runSpent"], before["runSpent"])
        self.assertFalse(after["telemetry"]["marketBusy"])
        self.assertEqual(self.bridge.actions, 0)
        self.assertFalse(self.service.scan)

    def test_close_after_price_freeze_keeps_snapshot_for_remaining_pages(self):
        self.tick()
        self.bridge.execute("AM_finish()")
        self.tick()
        self.bridge.execute("AM_close()")
        self.assertFalse(self.tick())
        self.assertEqual(self.store.saved, [])
        self.assertFalse(self.tick())
        self.assertEqual(len(self.store.saved), 1)
        self.assertEqual(len(self.store.saved[0]["items"]), 601)
        value = self.client.snapshot()
        self.assertFalse(value["telemetry"]["marketBusy"])
        self.assertEqual(self.bridge.actions, 0)

    def test_hold_receipt_includes_market_stopped_and_no_late_revival(self):
        self.tick()
        self.bridge.execute("AM_finish();AM_stop()")
        raw = self.bridge.read_snapshot()
        stopped = desktop.parse_hold_snapshot(raw)
        self.assertFalse(stopped["marketBusy"])
        self.assertTrue(stopped["automationStopped"])
        value = json.loads(raw)
        value["telemetry"]["marketBusy"] = True
        self.assertTrue(desktop.parse_stop_snapshot(json.dumps(value))["marketBusy"])
        self.bridge.execute("AM_late()")
        self.assertEqual(self.client.snapshot()["auctionMarket"]["status"], "cancelled")
        self.assertEqual(self.store.saved, [])
        self.assertEqual(self.bridge.actions, 0)

    def test_reload_before_capture_reconnects_without_resetting_trading_session(self):
        old = self.client.snapshot()
        self.bridge.execute("AM_newSession()")
        self.service.trigger()
        self.assertTrue(self.tick())
        self.assertEqual(self.service.scan["session"], "fixture-reloaded")
        self.bridge.execute("AM_finish()")
        for _ in range(3):
            self.tick()
        self.assertEqual(len(self.store.saved), 1)
        self.assertEqual(len(self.store.saved[0]["items"]), 601)
        self.assertEqual(self.client.freshness.session, old["session"])
        with self.assertRaisesRegex(desktop.ValidationError, "会话已改变"):
            self.client.snapshot()
        self.assertEqual(self.bridge.actions, 0)

    def test_reload_mid_transfer_discards_partial_and_obeys_new_cooldown(self):
        self.tick()
        self.bridge.execute("AM_finish()")
        self.tick()
        self.assertEqual(len(self.service.scan["items"]), 256)
        self.bridge.execute("AM_newSession()")
        commands = len(self.bridge.commands)
        self.assertFalse(self.tick())
        self.assertEqual(self.store.saved, [])
        self.assertEqual(len(self.bridge.commands), commands)
        self.at += 3
        self.assertFalse(self.tick())
        self.assertEqual(self.service.status()["state"], "cooldown")
        self.assertEqual(self.store.saved, [])
        self.assertEqual(self.bridge.actions, 0)


if __name__ == "__main__":
    unittest.main()
