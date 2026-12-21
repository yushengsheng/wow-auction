"""Real Python planner -> real WAA command handler -> real mailbox module."""
import ctypes
import json
from pathlib import Path
import unittest

from tests import test_market_lua as base
from wow_auction.mailbox_service import MailboxClient, MailboxError


MAIL_API = r'''
MBT={now=100,shown=true,pending=false,rows={},calls={},checks=0,defer=false}
MailFrame={IsShown=function() return MBT.shown end}
GetTimePreciseSec=function() return MBT.now end
GetTime=function() return MBT.now end
IsFalling=function() return false end
C_Mail={IsCommandPending=function() return MBT.pending end,
    CanCheckInbox=function() return not MBT.cooldown, MBT.cooldown and 100 or 0 end}
GetInboxNumItems=function() return #MBT.rows,#MBT.rows end
GetInboxHeaderInfo=function(index)
    local value=MBT.rows[index]
    if not value then return end
    local count=0
    for slot=1,16 do if value[slot] then count=count+1 end end
    return 1,1,"fixture-sender","fixture-subject",value.money or 0,value.cod or 0,29,count,false,false,false,false,false
end
GetInboxItem=function(index,slot)
    local row=MBT.rows[index] and MBT.rows[index][slot]
    if row then return "Material "..row.id,row.id,1,row.qty,1,true,false end
end
GetInboxItemLink=function(index,slot)
    local row=MBT.rows[index] and MBT.rows[index][slot]
    if row then return "|Hitem:"..row.id..":0|h[Material]|h" end
end
CheckInbox=function() MBT.checks=MBT.checks+1 end
TakeInboxItem=function(index,slot)
    local row=MBT.rows[index][slot]
    MBT.calls[#MBT.calls+1]={itemId=row.id,quantity=row.qty}
    if MBT.defer then MBT.pending=true; return end
    MBT.rows[index][slot]=nil
    WAA_Mailbox.on_event("MAIL_SUCCESS",row.id)
end
TakeInboxMoney=function() error("money must remain") end
AutoLootMailItem=function() error("whole-mail retrieval forbidden") end
DeleteInboxItem=function() error("deletion forbidden") end
ReturnInboxItem=function() error("return forbidden") end
'''

CORE_ACCESS = r'''
S.ah, S.running = false, false
MBT.read=function() publishTelemetry(); return json(snapshot()) end
MBT.command=function(text) command(text,true,true); publishTelemetry() end
MBT.advance=function(seconds) MBT.now=MBT.now+seconds; tick() end
MBT.stop=function() pause(false); publishTelemetry() end
'''


class CoreMailBridge:
    def __init__(self, case, setup):
        self.case, self.lua = case, case.lua
        self.state = self.lua.luaL_newstate()
        case.assertTrue(self.state)
        self.lua.luaL_openlibs(self.state)
        self.commands, self.stopped = [], False
        self.stop_after_take = False
        try:
            self.execute(base.PRELUDE + MAIL_API)
            self.execute((Path(__file__).parents[1] / "addon/WoWAuctionAssist/Mailbox.lua").read_text("utf-8-sig"))
            self.execute(base.MarketLuaTests.source + base.FIXTURE + CORE_ACCESS + setup)
        except BaseException:
            self.close()
            raise

    def execute(self, source, result=False):
        self.lua.lua_settop(self.state, 0)
        status = self.lua.luaL_loadstring(self.state, source.encode("utf-8"))
        if not status:
            status = self.lua.lua_pcall(self.state, 0, 1 if result else 0, 0)
        if status:
            error = self.lua.lua_tolstring(self.state, -1, None)
            self.case.fail(error.decode("utf-8", "replace") if error else "mailbox Lua failed")
        if result:
            return self.lua.lua_tolstring(self.state, -1, None).decode("utf-8")

    def read_snapshot(self):
        return self.execute("return MBT.read()", True)

    def send_command(self, wire):
        self.commands.append(wire)
        self.execute("MBT.command(" + json.dumps(wire) + ")")
        self.case.assertEqual(json.loads(self.read_snapshot())["ack"], wire.split("|")[1])
        if self.stop_after_take and wire.split("|")[2] == "MAILTAKE":
            self.execute("MBT.stop()")
            self.stopped = True

    def delay(self, seconds):
        self.execute("MBT.advance(" + repr(seconds) + ")")

    def close(self):
        if self.state:
            self.lua.lua_close(self.state)
            self.state = None


@unittest.skipUnless(base.DLL.is_file(), "Lua 5.1 is required")
class MailboxCoreIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()
        cls.lua = base.MarketLuaTests.lua
        cls.lua.lua_settop.argtypes = [ctypes.c_void_p, ctypes.c_int]

    def bridge(self, setup):
        bridge = CoreMailBridge(self, setup)
        self.addCleanup(bridge.close)
        return bridge

    def run_mail(self, bridge, limit):
        return MailboxClient(bridge).execute("MAILTAKE", [
            {"itemId": 3371, "quantity": limit, "enabled": True}], "manual-run")

    def test_twenty_one_takes_twenty_and_keeps_other_items_and_coins(self):
        bridge = self.bridge("MBT.rows={{{id=3371,qty=20},money=100},{{id=3371,qty=10},money=200},{{id=999,qty=7},money=300}}")
        result = self.run_mail(bridge, 21)
        self.assertEqual(result["receivedCount"], 20)
        bridge.execute("assert(#MBT.calls==1 and MBT.calls[1].quantity==20); assert(MBT.rows[2][1].qty==10 and MBT.rows[3][1].qty==7); assert(MBT.rows[1].money==100 and MBT.rows[2].money==200)")
        self.assertEqual([row["quantity"] for row in result["items"] if row["itemId"] == 3371], [10])

    def test_exact_combination_beats_greedy(self):
        bridge = self.bridge("MBT.rows={{{id=3371,qty=6}},{{id=3371,qty=4}},{{id=3371,qty=4}}}")
        self.assertEqual(self.run_mail(bridge, 8)["receivedCount"], 8)
        bridge.execute("assert(#MBT.calls==2 and MBT.rows[1][1].qty==6)")

    def test_request_above_total_takes_all_even_during_refresh_cooldown(self):
        bridge = self.bridge("MBT.cooldown=true; MBT.rows={{{id=3371,qty=20}},{{id=3371,qty=10}}}")
        self.assertEqual(self.run_mail(bridge, 99)["receivedCount"], 30)
        bridge.execute("assert(#MBT.calls==2 and MBT.checks==0)")

    def test_delayed_empty_mail_removal_after_two_takes_continues_to_ten(self):
        bridge = self.bridge("""
MBT.rows={{{id=3371,qty=20}},{{id=999,qty=7},money=300}}
for i=1,12 do MBT.rows[#MBT.rows+1]={{id=3371,qty=1}} end
""")
        send, attempts = bridge.send_command, []

        def delayed_removal(wire):
            if wire.split("|")[2] == "MAILTAKE":
                attempts.append(wire)
                if len(attempts) == 3:
                    bridge.execute("""
for i=#MBT.rows,1,-1 do
    if next(MBT.rows[i])==nil then table.remove(MBT.rows,i) end
end
""")
            send(wire)

        bridge.send_command = delayed_removal
        result = self.run_mail(bridge, 10)
        self.assertEqual(result["receivedCount"], 10)
        self.assertEqual(len(attempts), 11)  # One rejected command never reached TakeInboxItem.
        bridge.execute("assert(#MBT.calls==10 and MBT.rows[1][1].qty==20 and MBT.rows[2][1].qty==7 and MBT.rows[2].money==300)")
        self.assertEqual(len({wire.split("|")[1] for wire in attempts}), 11)
        self.assertEqual(sum(wire.split("|")[2] == "MAILSCAN" for wire in bridge.commands), 2)

    def test_repeated_unsent_mailbox_changes_are_bounded_and_keep_confirmed_count(self):
        bridge = self.bridge("MBT.rows={{{id=999,qty=1}}}; for i=1,12 do MBT.rows[#MBT.rows+1]={{id=3371,qty=1}} end")
        send, attempts = bridge.send_command, []

        def changing_mail(wire):
            if wire.split("|")[2] == "MAILTAKE":
                attempts.append(wire)
                if len(attempts) >= 3:
                    bridge.execute("MBT.rows[1][1].qty=3-MBT.rows[1][1].qty")
            send(wire)

        bridge.send_command = changing_mail
        with self.assertRaises(MailboxError) as caught:
            self.run_mail(bridge, 10)
        self.assertEqual(caught.exception.result["receivedCount"], 2)
        self.assertLessEqual(len(attempts), 6)
        bridge.execute("assert(#MBT.calls==2)")

    def test_delayed_cleanup_after_every_take_resets_consecutive_refresh_limit(self):
        bridge = self.bridge("MBT.rows={{{id=3371,qty=20}}}; for i=1,12 do MBT.rows[#MBT.rows+1]={{id=3371,qty=1}} end")
        send = bridge.send_command

        def cleanup_before_next_command(wire):
            if wire.split("|")[2] == "MAILTAKE":
                bridge.execute("for i=#MBT.rows,1,-1 do if next(MBT.rows[i])==nil then table.remove(MBT.rows,i) end end")
            send(wire)

        bridge.send_command = cleanup_before_next_command
        self.assertEqual(self.run_mail(bridge, 10)["receivedCount"], 10)
        bridge.execute("assert(#MBT.calls==10 and MBT.rows[1][1].qty==20)")
        self.assertEqual(sum(wire.split("|")[2] == "MAILSCAN" for wire in bridge.commands), 10)

    def test_stop_after_unsent_rejection_does_not_scan_or_take_again(self):
        bridge = self.bridge("MBT.rows={{{id=3371,qty=1}},{{id=3371,qty=1}},{{id=3371,qty=1}}}")
        send, cancelled = bridge.send_command, [False]

        def cleanup_before_next_command(wire):
            if wire.split("|")[2] == "MAILTAKE":
                bridge.execute("for i=#MBT.rows,1,-1 do if next(MBT.rows[i])==nil then table.remove(MBT.rows,i) end end")
            send(wire)

        def stop_on_refresh(value):
            if "重新统计" in value.get("message", ""):
                cancelled[0] = True

        bridge.send_command = cleanup_before_next_command
        result = MailboxClient(bridge, cancelled=lambda: cancelled[0], on_update=stop_on_refresh).execute(
            "MAILTAKE", [{"itemId": 3371, "quantity": 3, "enabled": True}], "stop-on-refresh")
        self.assertEqual((result["status"], result["receivedCount"]), ("stopped", 1))
        bridge.execute("assert(#MBT.calls==1)")
        self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["MAILSCAN", "MAILTAKE", "MAILTAKE"])

    def test_uncertain_take_with_changed_error_is_never_resubmitted(self):
        bridge = self.bridge("MBT.defer=true; MBT.rows={{{id=3371,qty=1}},{{id=3371,qty=1}}}")
        send = bridge.send_command

        def stop_after_submission(wire):
            send(wire)
            if wire.split("|")[2] == "MAILTAKE":
                bridge.execute("WAA_Mailbox.stop('mailbox_changed'); MBT.pending=false")

        bridge.send_command = stop_after_submission
        with self.assertRaises(MailboxError):
            self.run_mail(bridge, 2)
        bridge.execute("assert(#MBT.calls==1)")
        self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["MAILSCAN", "MAILTAKE"])

    def test_changed_error_without_matching_ack_cannot_authorize_refresh(self):
        bridge = self.bridge("MBT.rows={{{id=999,qty=1}},{{id=3371,qty=1}}}")
        send, read, corrupt_ack = bridge.send_command, bridge.read_snapshot, [False]

        def change_before_take(wire):
            if wire.split("|")[2] == "MAILTAKE":
                bridge.execute("MBT.rows[1][1].qty=2")
            send(wire)
            if wire.split("|")[2] == "MAILTAKE":
                corrupt_ack[0] = True

        def mismatched_ack():
            value = json.loads(read())
            if corrupt_ack[0]:
                value["ack"] = "unrelated-request"
            return json.dumps(value)

        bridge.send_command, bridge.read_snapshot = change_before_take, mismatched_ack
        with self.assertRaises(MailboxError):
            self.run_mail(bridge, 1)
        bridge.execute("assert(#MBT.calls==0)")
        self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["MAILSCAN", "MAILTAKE"])

    def test_core_stop_cancels_pending_mail_and_late_events_never_take_again(self):
        bridge = self.bridge("MBT.defer=true; MBT.rows={{{id=3371,qty=20}},{{id=3371,qty=10}}}")
        bridge.stop_after_take = True
        with self.assertRaises(MailboxError):
            self.run_mail(bridge, 30)
        self.assertTrue(bridge.stopped)
        bridge.execute("MBT.pending=false; MBT.rows[2][1]=nil; WAA_Mailbox.on_event('MAIL_SUCCESS',3371); MBT.advance(20); assert(#MBT.calls==1 and not WAA_Mailbox.busy())")

    def test_protective_rejection_is_acknowledged_without_repeating_take(self):
        bridge = self.bridge("MBT.rows={{{id=3371,qty=20}},{{id=3371,qty=10}}}")
        client = MailboxClient(bridge)
        baseline = client.scan()
        bridge.execute("MBT.rows[1][1].qty=19")
        with self.assertRaises(MailboxError):
            client.take(baseline["mail"]["rows"][0], baseline)
        bridge.execute("assert(#MBT.calls==0)")
