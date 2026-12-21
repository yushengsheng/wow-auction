"""Cold actions through native Lua, process memory, bootstrap keys and receiver.

Only window discovery/message delivery and WoW server APIs are fixtures. The
production bridge, packet encoder, receiver, client and addon action paths run
unchanged. No game process or on-disk account/configuration/ledger is accessed.
"""
import copy
import json
import os
from pathlib import Path
import sys
import threading
import time
import unittest

import wow_auction.desktop as desktop
from tests.test_connection_integration import DLL, ROOT, WORK, LuaProcess, PRELUDE, Publisher, child_main
from wow_auction.bridge.winbridge import BridgeError, WindowsBridge
from tests.protocol_packets import logical_operations


COLD_WORK = Path(os.environ.get("WAA_COLD_TEST_ROOT", str(WORK / "cold-transport")))

SERVER = r'''
CT={events={}, packets={}, keys={}, quotes=0, buys=0, posts=0, cancels=0, stock=200, money=1000000, owned={}}
Enum={ItemCommodityStatus={Commodity=1}, AuctionHouseSortOrder={Name=0}}
ItemLocation={CreateFromBagAndSlot=function(_,bag,slot) return {bag=bag,slot=slot} end}
GetMoney=function() return CT.money end
C_Container={
    GetContainerNumSlots=function(bag) return bag==0 and 1 or 0 end,
    GetContainerItemInfo=function() return {itemID=3371,stackCount=CT.stock,isLocked=false,isBound=false} end
}
local function enqueue(event,...) CT.events[#CT.events+1]={event,...} end
C_AuctionHouse={
    IsThrottledMessageSystemReady=function() return true end,
    MakeItemKey=function(id) return {itemID=id} end,
    GetItemCommodityStatus=function() return 1 end,
    IsSellItemValid=function() return true end,
    CalculateCommodityDeposit=function() return 0 end,
    HasFullCommoditySearchResults=function() return true end,
    GetNumCommoditySearchResults=function() return 1 end,
    GetCommoditySearchResultInfo=function()
        return {unitPrice=10,quantity=100,totalNumberOfOwners=3,owners={},numOwnerItems=0}
    end,
    SendSearchQuery=function(key) enqueue("COMMODITY_SEARCH_RESULTS_UPDATED",key.itemID) end,
    HasFullOwnedAuctionResults=function() return true end,
    GetNumOwnedAuctions=function() return #CT.owned end,
    GetOwnedAuctionInfo=function(index) return CT.owned[index] end,
    QueryOwnedAuctions=function() enqueue("OWNED_AUCTIONS_UPDATED") end,
    GetQuoteDurationRemaining=function() return 15 end,
    StartCommoditiesPurchase=function(id,qty)
        CT.quotes=CT.quotes+1; enqueue("COMMODITY_PRICE_UPDATED",10,10*qty)
    end,
    ConfirmCommoditiesPurchase=function(id,qty)
        CT.buys=CT.buys+1; CT.money=CT.money-10*qty
        enqueue("PLAYER_MONEY"); enqueue("COMMODITY_PURCHASE_SUCCEEDED",id)
    end,
    PostCommodity=function(_,_,qty,price)
        CT.posts=CT.posts+1; CT.stock=CT.stock-qty
        CT.owned={{auctionID=123,itemKey={itemID=3371},quantity=qty,buyoutAmount=price,status=0}}
        enqueue("AUCTION_HOUSE_AUCTION_CREATED",123)
        enqueue("OWNED_AUCTIONS_UPDATED")
    end,
    CancelAuction=function() CT.cancels=CT.cancels+1; error("unexpected cancellation") end
}
'''

FOOTER = r'''
onEvent("ADDON_LOADED",ADDON)
local basePulse=IT_pulse
function IT_pulse(delta)
    basePulse(delta)
    local events=CT.events
    CT.events={}
    for _,event in ipairs(events) do onEvent(unpack(event)) end
end
function CT_mode(mode) SlashCmdList.WAA(mode) end
function CT_auction(open) onEvent(open and "AUCTION_HOUSE_SHOW" or "AUCTION_HOUSE_CLOSED"); publishTelemetry() end
function CT_messages(messages)
    for _,message in ipairs(messages) do
        local kind,value=message[1],message[2]
        if kind==256 then
            if value==13 then
                local focus=GetCurrentKeyBoardFocus()
                if focus and focus.scripts.OnEnterPressed then
                    local packet=focus:GetText()
                    CT.packets[#CT.packets+1]=packet
                    if not (CT.dropChallenge and packet:find("|CHALLENGE|",1,true)) then
                        if packet:find("|CHALLENGE|",1,true) then CT.challengeAckBefore=S.ack end
                        focus.scripts.OnEnterPressed(focus)
                        if packet:find("|CHALLENGE|",1,true) then CT.challengeAckAfter=S.ack end
                        if CT.closeAfterChallenge and packet:find("|CHALLENGE|",1,true) then
                            CT_auction(false)
                        end
                    end
                end
            elseif value>=112 and value<=135 then
                local key="F"..(value-111)
                CT.keys[#CT.keys+1]=key
                IT_key(key)
            end
        elseif kind==258 then
            local focus=GetCurrentKeyBoardFocus()
            if focus then
                local char=string.char(value)
                focus:SetText(focus:GetText()..char)
                if focus.scripts.OnChar then focus.scripts.OnChar(focus,char) end
            end
        end
    end
end
function IT_status()
    return json({runtime=jit and jit.version or _VERSION, challenge=S.challenge, session=S.session,
        quotes=CT.quotes, buys=CT.buys, posts=CT.posts, cancels=CT.cancels,
        challengeAckBefore=CT.challengeAckBefore, challengeAckAfter=CT.challengeAckAfter,
        packets=arr(CT.packets), keys=arr(CT.keys), running=S.running, phase=S.phase, error=S.error})
end
'''


class ColdLuaProcess(LuaProcess):
    def reload(self):
        self.execute(PRELUDE + SERVER + self.source + FOOTER)


class MemoryLedger(desktop.Ledger):
    def __init__(self):
        self.state = self.empty()

    def _save(self, value):
        self.state = copy.deepcopy(value)


class WindowMessages:
    """Replace the final Win32 queue only, retaining _burst and all key encoding."""
    def __init__(self, publisher):
        self.publisher = publisher
        self.messages = []
        self.posted = []

    def GetForegroundWindow(self):
        return 0

    def MapVirtualKeyW(self, key, mode):
        return key

    def PostMessageW(self, hwnd, message, value, flags):
        self.posted.append((message, value))
        if message == WindowsBridge.WM_ACTIVATEAPP:
            if not value and self.messages:
                payload = ",".join("{%d,%d}" % pair for pair in self.messages)
                self.messages.clear()
                self.publisher.send("CT_messages({" + payload + "})")
        else:
            self.messages.append((message, value))
        return True


@unittest.skipUnless(os.name == "nt" and DLL.is_file(), "Requires Windows and a supported native Lua test DLL")
class ColdTradeTransportTests(unittest.TestCase):
    def connected(self, mode="fallback"):
        publisher = Publisher(__file__, work=COLD_WORK)
        def release():
            publisher.close()
            self.assertEqual(publisher.process.returncode, 0)
            self.assertIsNone(publisher.reader.handle)
        self.addCleanup(release)
        self.assertEqual(publisher.status["challenge"], "")
        frame = publisher.find()
        budget = {"deadline": time.monotonic() + 2, "bytes": 0, "limit": 2 * 1024**2, "regions": 0}
        if publisher.reader._learn_anchor(frame, budget) is None:
            self.skipTest("Test Lua DLL ABI unsupported; envelope cold read passed, strict native transport remains unverified")
        publisher.send("CT_mode(" + json.dumps(mode) + ")")
        bridge = object.__new__(WindowsBridge)
        bridge._reader, bridge._last_frame, bridge._read_totals = publisher.reader, None, None
        bridge._closed, bridge.stop = False, threading.Event()
        bridge.emergency_pressed = lambda: False
        publisher.reader.check_stop = bridge._check_stop
        bridge.last_read_stats = {}
        bridge.command_key, bridge.action_key = 0x76, 0x75
        bridge.zero_key, bridge.one_key, bridge.commit_key = 0x78, 0x79, 0x7A
        def fixture_window():
            self.assertTrue(publisher.reader.alive())
            return 1
        bridge.assert_ready = fixture_window
        bridge.user32 = WindowMessages(publisher)
        client = desktop.ProtocolClient(bridge, ledger=MemoryLedger())
        first = client.snapshot()
        self.assertEqual(first["telemetry"]["challenge"], "")
        self.assertTrue(bridge.last_read_stats["anchor"], "Strict native Lua anchor was not verified")
        self.assertEqual(bridge.user32.posted, [])
        return publisher, bridge, client

    def prepare(self, publisher, client, kind):
        publisher.send("CT_auction(true)")
        rule = desktop.Rule(3371, buyMax=10, buyBatch=1, buyCap=1, buyEnabled=kind == "buy",
                            sellEnabled=kind == "sell", sellBatch=5, maxListed=5,
                            sellMode="market", filterEnabled=False)
        client.command("CONFIG", config=desktop.Config(budget=1000, rules=(rule,)))
        current = client.command("START")
        for _ in range(16):
            if current["pending"]:
                break
            current = client.snapshot()
        self.assertEqual(current["pending"], kind, publisher.send(""))
        self.assertEqual(current["telemetry"]["challenge"], "")
        return current

    @staticmethod
    def operations(status):
        return logical_operations([packet.split("|", 4)[4] for packet in status["packets"]])

    def assert_packets(self, publisher, mode, expected):
        status = publisher.send("")
        self.assertEqual(self.operations(status), expected)
        self.assertTrue(all(packet.startswith("WAA2CMD|") for packet in status["packets"]))
        self.assertEqual(status["cancels"], 0)
        expected_command = "F14" if mode == "primary" else "F7"
        self.assertEqual(status["keys"].count(expected_command), len(status["packets"]))
        action_key = "F13" if mode == "primary" else "F6"
        self.assertEqual(status["keys"].count(action_key), status["quotes"] + status["buys"] + status["posts"])
        if "ARM" in expected:
            self.assertEqual(status["challengeAckBefore"], status["challengeAckAfter"])
            for packet in status["packets"]:
                wire = packet.split("|", 4)[4].split("|")
                if wire[2] == "ARM":
                    self.assertEqual(wire[4:], [status["session"], status["challenge"]])
        return status

    def test_cold_buy_quote_confirm_receipt_primary_and_fallback(self):
        for mode in ("primary", "fallback"):
            with self.subTest(mode=mode):
                publisher, bridge, client = self.connected(mode)
                before = self.prepare(publisher, client, "buy")
                quoted = client.step(expected_action=before)
                for _ in range(12):
                    if quoted["pending"] == "confirm":
                        break
                    quoted = client.snapshot()
                self.assertEqual(quoted["pending"], "confirm")
                self.assertNotEqual(quoted["actionId"], before["actionId"])
                after = client.step(expected_action=quoted)
                for _ in range(12):
                    if after["receipts"]:
                        break
                    after = client.snapshot()
                self.assertEqual((after["spent"], after["buyCount"]), (10, 1))
                self.assertEqual(after["receipts"][0]["kind"], "buy")
                self.assertIsNone(client.ledger.state["pending"])
                status = self.assert_packets(publisher, mode, ["CONFIG", "START", "CHALLENGE", "ARM", "ARM"])
                self.assertEqual((status["quotes"], status["buys"], status["posts"]), (1, 1, 0))

    def test_cold_sell_receipt_primary_and_fallback(self):
        for mode in ("primary", "fallback"):
            with self.subTest(mode=mode):
                publisher, bridge, client = self.connected(mode)
                before = self.prepare(publisher, client, "sell")
                after = client.step(expected_action=before)
                for _ in range(12):
                    if after["receipts"]:
                        break
                    after = client.snapshot()
                self.assertEqual((after["receipts"][0]["qty"], after["receipts"][0]["auctionId"]), (5, 0))
                self.assertFalse(after["transaction"])
                self.assertIsNone(client.ledger.state["pending"])
                status = self.assert_packets(publisher, mode, ["CONFIG", "START", "CHALLENGE", "ARM"])
                self.assertEqual((status["quotes"], status["buys"], status["posts"]), (0, 0, 1))

    def test_passive_reads_and_reload_send_no_input(self):
        publisher, bridge, client = self.connected("primary")
        first = client.snapshot()
        publisher.send("CT_auction(true)")
        self.assertTrue(client.snapshot()["ah"])
        publisher.send(operation="reload")
        current = client.snapshot(recovering=True)
        self.assertNotEqual(current["session"], first["session"])
        self.assertEqual(current["telemetry"]["challenge"], "")
        self.assertEqual(bridge.user32.posted, [])
        self.assertEqual(publisher.status["packets"], [])

    def test_reload_discards_old_challenge_and_handshakes_for_new_action(self):
        publisher, bridge, client = self.connected("primary")
        before = self.prepare(publisher, client, "buy")
        armed = client.command("ARM", action_id=before["actionId"], expected_action=before)
        old_challenge = armed["telemetry"]["challenge"]
        old_input_count = len(bridge.user32.posted)
        publisher.send(operation="reload")
        current = client.snapshot(recovering=True)
        self.assertNotEqual(current["session"], before["session"])
        self.assertEqual(current["telemetry"]["challenge"], "")
        self.assertEqual(len(bridge.user32.posted), old_input_count)
        before = self.prepare(publisher, client, "buy")
        after = client.step(expected_action=before)
        for _ in range(12):
            if after["pending"] == "confirm":
                break
            after = client.snapshot()
        self.assertEqual(after["pending"], "confirm")
        self.assertNotEqual(after["telemetry"]["challenge"], old_challenge)
        status = self.assert_packets(publisher, "fallback", ["CONFIG", "START", "CHALLENGE", "ARM"])
        self.assertEqual((status["quotes"], status["buys"], status["posts"]), (1, 0, 0))

    def test_missing_challenge_receipt_sends_no_arm_or_action(self):
        publisher, bridge, client = self.connected()
        before = self.prepare(publisher, client, "sell")
        publisher.send("CT.dropChallenge=true")
        with self.assertRaises(BridgeError):
            client.step(expected_action=before)
        status = self.assert_packets(publisher, "fallback", ["CONFIG", "START", "CHALLENGE"])
        self.assertEqual((status["quotes"], status["buys"], status["posts"]), (0, 0, 0))
        self.assertEqual(status["challenge"], "")
        self.assertIsNone(client.ledger.state["pending"])

    def test_auction_close_after_challenge_sends_no_arm_or_action(self):
        publisher, bridge, client = self.connected()
        before = self.prepare(publisher, client, "sell")
        publisher.send("CT.closeAfterChallenge=true")
        after = client.step(expected_action=before)
        self.assertFalse(after["ah"])
        status = self.assert_packets(publisher, "fallback", ["CONFIG", "START", "CHALLENGE"])
        self.assertEqual((status["quotes"], status["buys"], status["posts"]), (0, 0, 0))
        self.assertIsNone(client.ledger.state["pending"])


if __name__ == "__main__":
    if "--publisher" in sys.argv:
        child_main(ColdLuaProcess)
    else:
        unittest.main()
