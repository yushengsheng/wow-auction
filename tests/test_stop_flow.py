"""STOP over the production transport into a native Lua fixture, never the game."""
import os
import sys
import unittest
from unittest.mock import patch

import wow_auction.desktop as desktop
import tests.test_cold_trade_transport as cold
from tests.test_cold_trade_transport import ColdLuaProcess, DLL, FOOTER, PRELUDE, SERVER
from tests.test_connection_integration import Publisher, child_main
from wow_auction.bridge.winbridge import InputStopped


@unittest.skipUnless(os.name == "nt" and DLL.is_file(), "Requires Windows and native Lua")
class NativeStopFlowTests(unittest.TestCase):
    def connected(self):
        with patch('tests.test_cold_trade_transport.Publisher', side_effect=lambda *args, **kwargs: Publisher(__file__, **kwargs)):
            return cold.ColdTradeTransportTests.connected(self)
    prepare = cold.ColdTradeTransportTests.prepare

    def test_latched_f12_delivers_stop_and_late_events_do_not_restart_queries(self):
        peer, bridge, client = self.connected()
        before = self.prepare(peer, client, "buy")
        peer.send('STOP_prepare()')
        bridge.stop.set()
        bridge.emergency_pressed = lambda: True
        with self.assertRaises(InputStopped):
            bridge.read_snapshot()
        stopped = client.stop_automation("native-f12-stop", expected_session=before["session"])
        self.assertFalse(stopped["running"])
        self.assertEqual(stopped["phase"], "idle")
        self.assertEqual(stopped["ack"], "native-f12-stop")
        self.assertTrue(bridge.stop.is_set())
        peer.send('STOP_late_events()')
        status = peer.send("")
        self.assertIn("F5", status["keys"])
        self.assertTrue(all("|STOP" not in packet for packet in status["packets"]))
        self.assertEqual((status["quotes"], status["buys"], status["posts"], status["cancels"]), (0, 0, 0, 0))
        with self.assertRaises(InputStopped):
            bridge.action()
        with self.assertRaises(InputStopped):
            bridge.jump()

    def test_stop_cancels_a_one_shot_scan_and_preserves_manual_search(self):
        peer, bridge, client = self.connected()
        peer.send("CT_auction(true)")
        config = desktop.Config(rules=(desktop.Rule(3371, buyEnabled=False, sellEnabled=False),))
        client.command("CONFIG", config=config)
        before = client.command("SCAN")
        bridge.stop.set()
        result = client.stop_automation("native-scan-stop", expected_session=before["session"])
        self.assertFalse(result["running"])
        peer.send('STOP_manual_search()')
        self.assertEqual(peer.send("")["buys"], 0)

    def test_stop_after_real_confirm_submission_archives_without_counting_success(self):
        peer, bridge, client = self.connected()
        before = self.prepare(peer, client, "buy")
        quoted = client.step(expected_action=before)
        for _ in range(12):
            if quoted["pending"] == "confirm":
                break
            quoted = client.snapshot()
        self.assertEqual(quoted["pending"], "confirm")
        peer.send("STOP_hold_buy()")
        submitted = client.step(expected_action=quoted)
        self.assertTrue(submitted["transaction"])
        self.assertEqual(peer.send("")["buys"], 1)
        bridge.stop.set()
        result = client.stop_automation("stop-submitted-buy")
        self.assertFalse(result["transaction"])
        self.assertIsNone(client.ledger.state["pending"])
        self.assertEqual((result["spent"], result["buyCount"]), (0, 0))
        self.assertEqual(result["failedAttempts"][-1]["status"], "unconfirmed")
        peer.send("STOP_late_buy()")
        after = client.snapshot(stopping=True)
        self.assertEqual((after["spent"], after["buyCount"]), (0, 0))
        self.assertFalse(after["running"])
        self.assertEqual(peer.send("")["buys"], 1)


HELPERS = r'''
function STOP_prepare()
    CT.searches=0
    local original=C_AuctionHouse.SendSearchQuery
    C_AuctionHouse.SendSearchQuery=function(...) CT.searches=CT.searches+1; return original(...) end
    S.readResume=true
end
function STOP_late_events()
    -- START and an existing query may progress before the first stop key arrives.
    -- Callers have confirmed STOP/HOLD: only later events must not add queries.
    local stoppedSearches = CT.searches
    assert(not S.op and not S.send and not S.scanActive and not S.running)
    for i=1,5 do
        onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",3371)
        onEvent("COMMODITY_SEARCH_RESULTS_ADDED",3371)
        onEvent("OWNED_AUCTIONS_UPDATED")
        IT_pulse(120)
    end
    assert(CT.searches==stoppedSearches and not S.op and not S.send and not S.scanActive and not S.running)
    assert(not S.readResume)
end
function STOP_manual_search()
    assert(not S.op and not S.send and not S.scanActive)
    C_AuctionHouse.SendSearchQuery({itemID=3371},{},true)
    IT_pulse(1)
    assert(not S.running and not S.op and not S.send and not S.scanActive)
end
function STOP_hold_buy()
    C_AuctionHouse.ConfirmCommoditiesPurchase=function() CT.buys=CT.buys+1 end
end
function STOP_late_buy()
    onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371)
    IT_pulse(20)
    assert(not S.running and not S.op and not S.send and not DB.transaction)
end
'''


class StopLuaProcess(ColdLuaProcess):
    def reload(self):
        self.execute(PRELUDE + SERVER + self.source + FOOTER + HELPERS)


if __name__ == "__main__":
    if "--publisher" in sys.argv:
        child_main(StopLuaProcess)
    else:
        unittest.main()
