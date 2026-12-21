"""Stop key bindings through native Lua, memory and production window messages."""
import os
import sys
import unittest
from unittest.mock import patch

import wow_auction.desktop as desktop
import tests.test_cold_trade_transport as cold
import tests.test_stop_flow as stop_flow
from tests.test_cold_trade_transport import DLL
from tests.test_connection_integration import Publisher, child_main


FOCUS_HELPERS = r'''
function FOCUS_set()
STOP_focus=CreateFrame("EditBox","WAA_TestManualSearch",UIParent)
STOP_focus.text="manual search preserved"
STOP_focus.SetText=function() error("stop modified manual text") end
STOP_focus.SetFocus=function() error("stop changed manual focus") end
STOP_focus.ClearFocus=function() error("stop cleared manual focus") end
IT.focus=STOP_focus
S.manualUntil=GetTime()+1000
publishTelemetry()
end
function FOCUS_assert()
assert(GetCurrentKeyBoardFocus()==STOP_focus)
assert(STOP_focus.text=="manual search preserved")
assert(not S.receiving and not S.receiverReady and not S.bootstrapActive and not S.stopBootstrapActive)
end
function FOCUS_receiver()
    S.bootstrapNonce=string.rep('a',32)
    openReceiver()
end
'''

MANUAL_FOCUS = "FOCUS_set()"
ASSERT_FOCUS = "FOCUS_assert()"


class FocusLuaProcess(cold.ColdLuaProcess):
    def reload(self):
        self.execute(cold.PRELUDE + cold.SERVER + self.source + cold.FOOTER + stop_flow.HELPERS + FOCUS_HELPERS)


@unittest.skipUnless(os.name == "nt" and DLL.is_file(), "Requires Windows and native Lua")
class NativeStopKeyFlowTests(unittest.TestCase):
    def connected(self):
        with patch('tests.test_cold_trade_transport.Publisher', side_effect=lambda *args, **kwargs: Publisher(__file__, **kwargs)):
            return cold.ColdTradeTransportTests.connected(self)

    def test_manual_focus_and_busy_stop_original_run_in_both_binding_modes(self):
        for mode, stop_key in (("primary", "F19"), ("fallback", "F5")):
            with self.subTest(mode=mode):
                peer, bridge, client = self.connected()
                peer.send('CT_mode("' + mode + '"); CT_auction(true)')
                config = desktop.Config(rules=(desktop.Rule(3371, buyEnabled=False, sellEnabled=False),))
                client.command("CONFIG", config)
                before = client.command("START")
                # Freeze manual queries in the same Lua turn as resetting their counter.
                baseline = peer.send("STOP_prepare(); " + MANUAL_FOCUS)
                bridge.stop.set()
                proof = client.hold_automation("focus-pause-" + mode, before["runId"])
                self.assertTrue(proof["automationStopped"] and proof["runPaused"] and proof["pauseRunMatched"])
                self.assertFalse(proof["running"])
                result = peer.send(ASSERT_FOCUS + "; STOP_late_events()")
                self.assertEqual(result["packets"], baseline["packets"])
                added = result["keys"][len(baseline["keys"]):]
                self.assertEqual(added[0], stop_key)
                expected = {stop_key, "F16", "F17", "F18"} if mode == "primary" else {stop_key, "F9", "F10", "F11"}
                self.assertTrue(set(added).issubset(expected))
                self.assertEqual((result["quotes"], result["buys"], result["posts"], result["cancels"]), (0, 0, 0, 0))

    def test_closed_auction_and_busy_focus_do_not_prevent_ending_run_with_f12_latched(self):
        peer, bridge, client = self.connected()
        peer.send("CT_auction(true)")
        client.command("CONFIG", desktop.Config(rules=(desktop.Rule(3371, buyEnabled=False, sellEnabled=False),)))
        client.command("START")
        peer.send("STOP_prepare(); CT_auction(false)")
        baseline = peer.send(MANUAL_FOCUS)
        bridge.stop.set()
        bridge.emergency_pressed = lambda: True
        proof = client.stop_automation("focus-end-f12")
        self.assertEqual(proof["ack"], "focus-end-f12")
        self.assertTrue(bridge.stop.is_set())
        result = peer.send(ASSERT_FOCUS + "; CT_auction(true); STOP_late_events()")
        self.assertEqual(result["packets"], baseline["packets"])
        state = client.snapshot(stopping=True)
        self.assertFalse(state["running"] or state["runPaused"] or state["runActive"])

    def test_stale_receiver_is_cancelled_without_touching_manual_focus(self):
        peer, bridge, client = self.connected()
        peer.send("CT_auction(true); STOP_prepare(); FOCUS_receiver()")
        baseline = peer.send(MANUAL_FOCUS)
        bridge.stop.set()
        proof = client.hold_automation("focus-old-receiver", "")
        self.assertTrue(proof["automationStopped"])
        result = peer.send(ASSERT_FOCUS + "; STOP_late_events()")
        self.assertEqual(result["packets"], baseline["packets"])


if __name__ == "__main__":
    if "--publisher" in sys.argv:
        child_main(FocusLuaProcess)
    else:
        unittest.main()
