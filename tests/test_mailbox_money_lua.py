"""Auction-money and invoice-cost evidence through the real inert Lua module."""
import json
import unittest

from tests import test_mailbox_lua as base
from tests import test_mailbox_integration as core


MONEY_FIXTURE = r'''
local balance, moneyCalls = 1000, {}
GetMoney=function() return balance end
GetInboxInvoiceInfo=function(index)
    local m=mail[index]
    if m.invoiceError then error("unavailable") end
    return m.invoice, "Material", "private-invoice-player", m.bid, m.buyout,
        m.deposit, m.cut, 0, 0, 0, m.invoiceCount
end
TakeInboxMoney=function(index)
    moneyCalls[#moneyCalls+1]=index
end
local function moneyFields(request,index,copper,value,session)
    value=value or snap()
    return {"WAA1",request,"MAILMONEY",value.scanId,tostring(value.revision),
        tostring(index),"0","0",tostring(copper),session or "session-a"}
end
local function takeMoney(request,index,copper,value)
    return M.command(request,"MAILMONEY",moneyFields(request,index,copper,value),context())
end
local function receiveMoney(index)
    balance=balance+mail[index].money
    mail[index].money=0
    local hasItem=false
    for i=1,16 do if mail[index][i] then hasItem=true end end
    if not hasItem then table.remove(mail,index) end
end
local function lastReceipt() local list=snap().receipts; return list[#list] end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
class MailboxMoneyLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MailboxLuaTests.setUpClass.__func__(cls)

    def check_lua(self, body):
        reload_source = "assert(loadstring(" + json.dumps(self.source) + "))(); M=WAA_Mailbox; M.bind(db)"
        body = body.replace("-- RELOAD_MAILBOX", reload_source)
        base.MailboxLuaTests.check_lua(self, MONEY_FIXTURE + body)

    def test_large_other_money_changes_do_not_collide_in_confirmation_keys(self):
        self.check_lua(r'''
open(); mail={{money=1,invoice="seller"},{money=4000000000000000,invoice="seller"},
 {money=4000000000000000,invoice="seller"}}
local value=scan(); assert(takeMoney("gold",1,1,value)); receiveMoney(1)
mail[1].money=4000000000000001; mail[2].money=3999999999999999
advance(clock+0.2); assert(M.busy())
advance(clock+9); assert(lastReceipt().status=="unknown" and lastReceipt().copper==0)
''')

    def test_large_invoice_cost_changes_do_not_collide_in_item_keys(self):
        self.check_lua(r'''
open(); mail={{item(3371,1),invoice="buyer",bid=1,invoiceCount=1},
 {item(3371,1),invoice="buyer",bid=4000000000000000,invoiceCount=1},
 {item(3371,1),invoice="buyer",bid=4000000000000000,invoiceCount=1}}
local value=scan(); assert(take("item",1,1,3371,1,value)); removed(1,1)
mail[1].bid=4000000000000001; mail[2].bid=3999999999999999
advance(clock+0.2); assert(M.busy())
advance(clock+9); assert(lastReceipt().status=="unknown")
''')

    def test_statistics_distinguish_actual_seller_money_and_keep_private_fields_out(self):
        self.check_lua(r'''
open(); mail={{money=100,invoice="seller"},{money=20,invoice="buyer"},
 {money=300},{money=40,invoice="seller",gm=true},{money=50,invoice="seller",cod=1},
 {item(3371,2),money=60,invoice="seller"},{money=70,invoice="seller_temp_invoice"}}
local value=scan()
assert(value.version==1 and value.money.totalCopper==640 and value.money.saleCopper==100)
assert(#value.money.rows==7 and value.money.rows[1].eligible)
for i=2,7 do assert(not value.money.rows[i].eligible) end
assert(getmetatable(value.money.rows).array)
for _,row in ipairs(value.money.rows) do
 for key in pairs(row) do assert(key=="mail" or key=="copper" or key=="eligible") end
end
value.money.rows[1].copper=999
assert(snap().money.rows[1].copper==100 and #moneyCalls==0 and #calls==0)
''')

    def test_buyer_uses_whole_invoice_bid_not_buyout_or_price_times_count(self):
        self.check_lua(r'''
open(); mail={{item(3371,4),invoice="buyer",bid=101,buyout=999,invoiceCount=4},
 {item(3372,3)}}
local value=scan(); local row=value.rows[1]
assert(row.invoiceType=="buyer" and row.costStatus=="known" and row.costCopper==101)
assert(value.rows[2].invoiceType=="other" and value.rows[2].costStatus=="not_purchase")
assert(take("bought",1,1,3371,4,value)); removed(1,1); advance(clock+0.2)
local r=lastReceipt()
assert(r.status=="confirmed" and r.kind=="item" and r.session=="session-a")
assert(r.itemId==3371 and r.quantity==4 and r.copper==0 and r.costCopper==101 and r.costStatus=="known")
''')

    def test_ambiguous_partial_and_multiple_attachment_costs_stay_unknown(self):
        self.check_lua(r'''
open(); mail={{item(3371,4),invoice="buyer",bid=100,invoiceCount=5},
 {item(3371,4),item(3371,1),invoice="buyer",bid=100,invoiceCount=4},
 {item(3371,4),invoice="buyer",bid=0,invoiceCount=4},
 {item(3371,4),invoice="buyer",bid=1.5,invoiceCount=4}}
local value=scan()
for _,row in ipairs(value.rows) do
 assert(row.invoiceType=="buyer" and row.costStatus=="unknown" and row.costCopper==nil)
end
assert(take("unknown",1,1,3371,4,value)); removed(1,1); advance(clock+0.2)
assert(lastReceipt().status=="confirmed" and lastReceipt().costStatus=="unknown")
assert(lastReceipt().costCopper==nil)
''')

    def test_unavailable_invoice_api_does_not_disable_existing_item_collection(self):
        for setup in ("GetInboxInvoiceInfo=nil", "mail[1].invoiceError=true",
                      'issecretvalue=function(v) return v=="buyer" end'):
            with self.subTest(setup=setup):
                self.check_lua(r'''
open(); mail={{item(3371,4),invoice="buyer",bid=100,invoiceCount=4}}
''' + setup + r'''
local value=scan()
assert(value.rows[1].invoiceType=="unknown" and value.rows[1].costStatus=="unknown")
assert(take("unknown",1,1,3371,4,value)); removed(1,1); advance(clock+0.2)
assert(lastReceipt().status=="confirmed" and lastReceipt().costCopper==nil)
''')

    def test_invoice_cost_change_invalidates_stale_target(self):
        self.check_lua(r'''
open(); mail={{item(3371,4),invoice="buyer",bid=100,invoiceCount=4}}
local value=scan(); mail[1].bid=101
assert(not take("stale",1,1,3371,4,value) and snap().error=="mailbox_changed")
assert(#calls==0 and #moneyCalls==0)
''')

    def test_gold_confirms_only_with_wallet_and_inbox_evidence(self):
        self.check_lua(r'''
open(); mail={{money=100,invoice="seller"},{item(3371,2),money=50}}
local value=scan()
assert(takeMoney("gold",1,100,value) and #moneyCalls==1 and #calls==0)
M.on_event("MAIL_SUCCESS"); M.on_event("MAIL_INBOX_UPDATE"); advance(clock+0.2)
assert(M.busy() and #snap().receipts==0)
receiveMoney(1); advance(clock+0.2); confirmed("gold")
local r=lastReceipt()
assert(r.kind=="money" and r.copper==100 and r.itemId==0 and r.quantity==0)
assert(r.session=="session-a" and r.costStatus=="not_purchase" and r.costCopper==0)
assert(mail[1][1].qty==2 and mail[1].money==50 and #moneyCalls==1 and #calls==0)
''')

    def test_identical_money_mails_are_separate_actions_after_index_shift(self):
        self.check_lua(r'''
open(); mail={{money=100,invoice="seller"},{money=100,invoice="seller"},{money=35}}
local value=scan()
assert(takeMoney("one",1,100,value)); receiveMoney(1); advance(clock+0.2); confirmed("one")
assert(takeMoney("two",1,100)); receiveMoney(1); advance(clock+0.2); confirmed("two")
assert(#moneyCalls==2 and balance==1200 and snap().money.totalCopper==35)
assert(#snap().receipts==2 and mail[1].money==35)
''')

    def test_non_sale_gold_cod_gm_pending_and_attached_item_mails_are_blocked(self):
        self.check_lua(r'''
open(); mail={{money=100},{money=100,invoice="buyer"},{money=100,invoice="seller_temp_invoice"},
 {money=100,invoice="seller",cod=1},{money=100,invoice="seller",gm=true},
 {item(3371,1),money=100,invoice="seller"},{money=100,invoiceError=true}}
local value=scan()
for i=1,#mail do assert(not takeMoney("bad"..i,i,100,value)) end
assert(#moneyCalls==0 and #calls==0)
''')

    def test_gold_requires_unchanged_amount_position_and_native_api(self):
        for setup in ("GetMoney=nil", "GetMoney=function() return 0/0 end", "TakeInboxMoney=nil"):
            with self.subTest(setup=setup):
                self.check_lua(r'''
open(); mail={{money=100,invoice="seller"}}; local value=scan()
''' + setup + r'''
assert(not takeMoney("bad",1,100,value)); assert(#moneyCalls==0 and #calls==0)
''')
        self.check_lua(r'''
open(); mail={{money=100,invoice="seller"}}; local value=scan()
assert(not takeMoney("wrong",1,99,value) and snap().error=="target_changed")
mail[1].money=101
assert(not takeMoney("changed",1,100,value) and snap().error=="mailbox_changed")
assert(#moneyCalls==0)
''')

    def test_unknown_gm_flag_never_makes_gold_eligible(self):
        self.check_lua(r'''
open(); mail={{money=100,invoice="seller"}}
GetInboxHeaderInfo=function() return 1,1,"private","private",100,0,29,0,false,false,false,false,nil end
local value=scan()
assert(value.money.totalCopper==100 and value.money.saleCopper==0)
assert(not takeMoney("gm-unknown",1,100,value) and #moneyCalls==0)
''')

    def test_money_protocol_rejects_wrong_sentinels_session_and_parallel_operation(self):
        self.check_lua(r'''
open(); mail={{money=100,invoice="seller"}}; local value=scan()
for i,change in ipairs({{7,"1"},{8,"1"},{9,"0"},{9,"1.5"},{10,"other"},{5,"0"}}) do
 local f=moneyFields("bad"..i,1,100,value); f[change[1]]=change[2]
 assert(not M.command(f[2],"MAILMONEY",f,context()))
end
nativePending=true; assert(not takeMoney("native",1,100,value)); nativePending=false
assert(not M.command("blocked","MAILMONEY",moneyFields("blocked",1,100,value),context(true)))
assert(takeMoney("valid",1,100,value))
assert(not takeMoney("parallel",1,100,value)); assert(#moneyCalls==1)
''')

    def test_unrelated_wallet_item_or_other_mail_change_never_confirms(self):
        for change in ("balance=balance+100", "mail[1].money=0",
                       "receiveMoney(1); mail[1].money=51",
                       "receiveMoney(1); mail[2][1].qty=3",
                       "receiveMoney(1); balance=balance+1"):
            with self.subTest(change=change):
                self.check_lua(r'''
open(); mail={{money=100,invoice="seller"},{money=50},{item(3371,2)}}
assert(takeMoney("unclear",1,100,scan()))
''' + change + r'''
M.on_event("MAIL_SUCCESS"); advance(clock+0.2); assert(M.busy())
advance(clock+9)
assert(lastReceipt().status=="unknown" and lastReceipt().copper==0)
assert(#moneyCalls==1 and snap().error=="take_timeout")
''')

    def test_stop_retains_unknown_receipt_and_does_not_confirm_late_event(self):
        self.check_lua(r'''
local db={}; M.bind(db)
open(); mail={{money=100,invoice="seller"}}
assert(takeMoney("stop",1,100,scan()) and db.mailPending.request=="stop")
M.stop("user_stop"); receiveMoney(1); M.on_event("MAIL_SUCCESS"); advance(clock+1)
assert(lastReceipt().status=="unknown" and lastReceipt().copper==0 and db.mailPending==nil)
assert(#db.mailReceipts==1 and db.mailReceipts[1].error=="user_stop" and #moneyCalls==1)
''')

    def test_confirmed_receipt_survives_reload_and_old_token_cannot_execute_again(self):
        self.check_lua(r'''
local db={}; M.bind(db); open(); mail={{money=100,invoice="seller"}}
local value=scan(); local f=moneyFields("unique",1,100,value)
assert(M.command("unique","MAILMONEY",f,context()))
receiveMoney(1); advance(clock+0.2)
assert(db.mailPending==nil and db.mailReceipts[1].status=="confirmed")
-- RELOAD_MAILBOX
assert(lastReceipt().session=="session-a" and lastReceipt().copper==100)
mail={{money=100,invoice="seller"}}
assert(not M.command("unique","MAILMONEY",f,context(false,"session-b")))
assert(#moneyCalls==1 and snap().error=="request_conflict")
''')

    def test_interrupted_pending_becomes_unknown_after_reload_without_replay(self):
        self.check_lua(r'''
local db={}; M.bind(db); open(); mail={{money=100,invoice="seller"}}
assert(takeMoney("pending",1,100,scan()))
assert(db.mailPending.kind=="money" and #db.mailReceipts==0)
-- RELOAD_MAILBOX
assert(db.mailPending==nil and #db.mailReceipts==1 and not M.busy())
assert(lastReceipt().status=="unknown" and lastReceipt().session=="session-a")
assert(lastReceipt().error=="session_changed" and #moneyCalls==1)
''')

    def test_bound_receipts_keep_128_and_deduplicate_across_new_scan_and_reload(self):
        self.check_lua(r'''
local db={}; M.bind(db); open(); checkAllowed=false
for i=1,129 do
 mail={{money=1,invoice="seller"}}
 assert(takeMoney("take"..i,1,1,scan("scan"..i)))
 receiveMoney(1); advance(clock+0.2)
end
assert(#db.mailReceipts==128 and #snap().receipts==128)
assert(snap().receipts[1].request=="take2")
-- RELOAD_MAILBOX
mail={{money=1,invoice="seller"}}
local value=scan("new-scan")
assert(not takeMoney("take2",1,1,value))
assert(snap().error=="request_conflict" and #moneyCalls==129)
''')


CORE_MONEY_API = r'''
MBT.balance=1000
GetMoney=function() return MBT.balance end
GetInboxInvoiceInfo=function(index)
 local m=MBT.rows[index]
 return m.invoice,"Material","private-person",m.bid,m.buyout,0,0,0,0,0,m.invoiceCount
end
TakeInboxMoney=function(index)
 MBT.calls[#MBT.calls+1]={kind="money",copper=MBT.rows[index].money}
 MBT.balance=MBT.balance+MBT.rows[index].money
 MBT.rows[index].money=0
 WAA_Mailbox.on_event("MAIL_SUCCESS")
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
class MailboxMoneyCoreIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        core.MailboxCoreIntegrationTests.setUpClass.__func__(cls)

    def bridge(self, setup):
        bridge = core.CoreMailBridge(self, CORE_MONEY_API + setup)
        self.addCleanup(bridge.close)
        return bridge

    def test_real_core_dispatches_gold_and_publishes_complete_capability_without_bind(self):
        bridge = self.bridge('MBT.rows={{money=100,invoice="seller"}}')
        client = core.MailboxClient(bridge)
        initial = client.scan()
        raw = json.loads(bridge.read_snapshot())
        self.assertEqual(raw["telemetry"]["mailMoneyVersion"], 1)
        self.assertEqual(initial["mail"]["money"]["saleCopper"], 100)
        mail = initial["mail"]
        bridge.send_command("|".join(map(str, ("WAA1", "gold-core", "MAILMONEY", mail["scanId"],
                                                mail["revision"], 1, 0, 0, 100, initial["session"]))))
        bridge.delay(.2)
        result = json.loads(bridge.read_snapshot())
        receipt = result["mail"]["receipts"][-1]
        self.assertEqual((receipt["status"], receipt["kind"], receipt["copper"]), ("confirmed", "money", 100))
        self.assertEqual(receipt["costCopper"], 0)
        self.assertEqual(result["mail"]["money"]["totalCopper"], 0)

    def test_real_core_explicit_db_binding_persists_confirmed_buy_invoice_receipt(self):
        bridge = self.bridge('WAA_Mailbox.bind(DB); MBT.db=DB; MBT.rows={{{id=3371,qty=3},invoice="buyer",bid=101,buyout=999,invoiceCount=3}}')
        result = core.MailboxClient(bridge).execute("MAILTAKE", [
            {"itemId": 3371, "quantity": 3, "enabled": True}], "purchase-core")
        self.assertEqual(result["receivedCount"], 3)
        bridge.execute('assert(#MBT.db.mailReceipts==1 and MBT.db.mailPending==nil); '
                       'assert(MBT.db.mailReceipts[1].costCopper==101 and MBT.db.mailReceipts[1].costStatus=="known")')
