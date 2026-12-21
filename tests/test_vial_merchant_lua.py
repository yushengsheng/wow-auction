"""Real Lua module with inert merchant APIs; a native C stub checks API arity."""
from pathlib import Path
import unittest

from tests import test_market_lua as runtime


SOURCE = Path(__file__).parents[1] / "addon" / "WoWAuctionAssist" / "Merchant.lua"
PRELUDE = r'''
local clock, money, shown, npc = 100, 1000, false, "Creature-merchant-a"
local products = {
    {id=3371,name="Empty Vial",price=18,bundle=5,maxStack=20,available=-1},
    {id=3372,name="Leaded Vial",price=180,bundle=5,maxStack=20,available=-1},
    {id=8925,name="Crystal Vial",price=5000,bundle=5,maxStack=20,available=-1},
    {id=18256,name="Imbued Vial",price=25000,bundle=5,maxStack=20,available=-1},
}
local cells, slots, family, calls, onBuy = {}, 4, 0, {}, nil
NUM_BAG_SLOTS = 0
GetServerTime=function() return 1000 end
GetMoney=function() return money end
UnitGUID=function(unit) assert(unit=="npc"); return npc end
MerchantFrame={IsShown=function() return shown end}
GetMerchantNumItems=function() return #products end
GetMerchantItemLink=function(slot) return "|Hitem:"..products[slot].id..":0|h[Vial]|h" end
GetMerchantItemInfo=function(slot)
    local p=products[slot]
    return p.name,1,p.price,p.bundle,p.available,true,p.extended or false
end
GetMerchantItemMaxStack=function(slot) return products[slot].maxStack end
C_Container={
    GetContainerNumSlots=function(bag) return bag==0 and slots or 0 end,
    GetContainerNumFreeSlots=function(bag)
        local free=0
        if bag==0 then for i=1,slots do if not cells[i] then free=free+1 end end end
        return free,family
    end,
    GetContainerItemInfo=function(bag,slot) if bag==0 then return cells[slot] end end,
}
BuyMerchantItem=function(...)
    local slot,quantity=...
    calls[#calls+1]={slot=slot,quantity=quantity,arity=select("#",...)}
    if onBuy then onBuy(slot,quantity) end
end
'''
FIXTURE = r'''
local M=WAA_Merchant
local function arr(t) return setmetatable(t or {},{array=true}) end
local function snap() return M.snapshot(arr) end
local function context(blocked,session) return {now=clock,session=session or "session-a",blocked=blocked or false} end
local function open()
    shown=true; M.on_event("MERCHANT_SHOW")
end
local function modern()
    C_MerchantFrame={GetItemInfo=function(slot)
        local p=products[slot]
        return {name=p.name,price=p.price,stackCount=p.bundle,numAvailable=p.available,
            hasExtendedCost=p.extended or false}
    end}
    GetMerchantItemInfo=nil
end
local function advance(delta)
    clock=clock+delta; M.tick(clock)
end
local function scan(request)
    request=request or "scan"
    assert(M.command(request,"VIALSCAN",{"WAA1",request,"VIALSCAN"},context()),snap().error)
    assert(snap().status=="ready",snap().error)
    return snap()
end
local function fields(request,id,quantity,value,maxCost)
    value=value or snap()
    local p
    for _,row in ipairs(value.items) do if row.itemId==id then p=row end end
    assert(p)
    return {"WAA1",value.scanId,"VIALBUY",value.scanId,tostring(id),tostring(quantity),
        tostring(p.priceCopper),tostring(p.bundleQuantity),tostring(maxCost or 100000)}
end
local function buy(request,id,quantity,value,maxCost)
    local wire=fields(request,id,quantity,value,maxCost)
    return M.command(wire[2],"VIALBUY",wire,context())
end
local function put(id,quantity,slot,locked)
    cells[slot or 1]={itemID=id,stackCount=quantity,isLocked=locked or false}
end
local function bought(id,quantity,cost)
    for _,cell in pairs(cells) do
        if cell.itemID==id then cell.stackCount=cell.stackCount+quantity; money=money-cost; return end
    end
    put(id,quantity); money=money-cost
end
local function receipt(status,quantity,cost)
    local value=snap()
    assert(not M.busy())
    local r=value.receipts[#value.receipts]
    assert(r and r.status==status)
    assert(r.qty==quantity and r.costCopper==cost)
    return r
end
'''


@unittest.skipUnless(runtime.DLL.is_file(), "Existing Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
class VialMerchantLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        runtime.MarketLuaTests.setUpClass()
        cls.lua = runtime.MarketLuaTests.lua
        cls.source = SOURCE.read_text(encoding="utf-8-sig")

    def check_lua(self, body, *, integrated=False):
        state = self.lua.luaL_newstate()
        self.assertTrue(state)
        try:
            self.lua.luaL_openlibs(state)
            source = PRELUDE + self.source + FIXTURE
            if integrated:
                source = (runtime.PRELUDE + PRELUDE + "\nassert(loadstring([====[" + self.source + "]====]))()\n" + runtime.MarketLuaTests.source
                          + runtime.FIXTURE + FIXTURE + "\nS.running=false; S.ah=false; S.scanActive=false\nM.bind(DB)\n")
            result = self.lua.luaL_loadstring(state, (source + body).encode("utf-8"))
            if result == 0:
                result = self.lua.lua_pcall(state, 0, 0, 0)
            if result:
                error = self.lua.lua_tolstring(state, -1, None)
                self.fail(error.decode("utf-8", "replace") if error else f"Lua error {result}")
        finally:
            self.lua.lua_close(state)

    def test_scan_is_read_only_dynamic_and_snapshot_is_independent(self):
        self.check_lua(r'''
assert(not M.busy() and snap().status=="idle" and #calls==0)
open(); put(3371,7); local a=scan()
assert(a.open and a.version==1 and a.wallet==1000 and #a.items==4)
assert(a.merchantKey=="1:Creature-merchant-a" and #a.merchantKey<=128)
assert(a.items[1].priceCopper==18 and a.items[1].bundleQuantity==5 and a.items[1].bag==7)
assert(getmetatable(a.items).array and getmetatable(a.receipts).array)
a.items[1].name="bad"; a.receipts[1]={request="fake"}
assert(snap().items[1].name=="Empty Vial" and #snap().receipts==0)
products[1].name="Localized Vial"; products[1].price=20
scan("newscan"); assert(snap().items[1].name=="Localized Vial" and snap().items[1].priceCopper==20)
assert(#calls==0)
''')

    def test_modern_forever_api_scans_and_buys_one_using_table_fields(self):
        self.check_lua(r'''
modern(); open(); local value=scan()
assert(type(GetMerchantItemInfo)=="nil" and #value.items==4)
assert(value.items[1].priceCopper==18 and value.items[1].bundleQuantity==5)
assert(value.items[2].priceCopper==180 and value.items[2].bundleQuantity==5)
assert(buy("modern-one",3371,1,value,4))
assert(#calls==1 and calls[1].slot==1 and calls[1].quantity==1 and calls[1].arity==2)
bought(3371,1,3); advance(0.2); receipt("confirmed",1,3)
''')

    def test_modern_api_has_priority_and_never_masks_invalid_data_with_legacy(self):
        self.check_lua(r'''
modern(); open()
GetMerchantItemInfo=function() error("legacy must not be called when modern API exists") end
scan(); assert(#calls==0)
C_MerchantFrame.GetItemInfo=function() return nil end
assert(not M.command("nil-modern","VIALSCAN",{"WAA1","nil-modern","VIALSCAN"},context()))
assert(snap().error=="merchant_item_unavailable" and #calls==0)
''')

    def test_alternate_currency_slot_without_coin_price_does_not_block_other_vials(self):
        self.check_lua(r'''
modern(); open()
products[4].extended=true; products[4].price=0; products[4].maxStack=nil
local value=scan()
assert(#value.items==3 and value.items[3].itemId==8925)
assert(buy("one",3371,1,value,4) and #calls==1 and calls[1].slot==1)
''')

    def test_modern_api_rejects_nil_bad_missing_secret_and_non_gold_data(self):
        cases = (
            ("return nil", "merchant_item_unavailable"),
            ("return 42", "merchant_item_unavailable"),
            ("error('not ready')", "merchant_item_unavailable"),
            ("return {}", "merchant_item_unavailable"),
            ("return {name='Vial',price=18,quantity=5,numAvailable=-1,hasExtendedCost=false}", "merchant_item_unavailable"),
            ("return {name='Vial',price=18,stackCount=0,numAvailable=-1,hasExtendedCost=false}", "merchant_item_unavailable"),
            ("return {name='Vial',price=18,stackCount=5,numAvailable=-1}", "merchant_currency_unknown"),
            ("return {name='Vial',price=18,stackCount=5,numAvailable=-1,hasExtendedCost=0}", "merchant_currency_unknown"),
        )
        for implementation, error in cases:
            with self.subTest(implementation=implementation):
                self.check_lua("modern(); open(); C_MerchantFrame.GetItemInfo=function() " + implementation + r''' end
assert(not M.command("invalid-modern","VIALSCAN",{"WAA1","invalid-modern","VIALSCAN"},context()))
''' + f'assert(snap().error=="{error}" and #calls==0)')
        self.check_lua(r'''
modern(); open(); products[1].extended=true; scan()
assert(#snap().items==3 and snap().items[1].itemId==3372 and #calls==0)
''')
        for secret in ("type(value)=='table' and value.price==18", "value==18", "value==5", "value==false"):
            with self.subTest(secret=secret):
                self.check_lua("modern(); open(); issecretvalue=function(value) return " + secret + r''' end
assert(not M.command("secret-modern","VIALSCAN",{"WAA1","secret-modern","VIALSCAN"},context()))
assert(snap().error=="merchant_item_unavailable" and #calls==0)
''')

    def test_one_actual_unit_passes_exactly_two_arguments_to_native_api(self):
        self.check_lua(r'''
-- Native string.char reports every supplied argument as one byte. This C stub
-- catches omitted quantity, bundle multiplication and any third argument.
modern()
BuyMerchantItem=string.char
assert(debug.getinfo(BuyMerchantItem).what=="C")
local nativeResults, originalPcall = {}, pcall
local function pack(...) return {n=select("#",...),...} end
pcall=function(fn,...)
    local result=pack(originalPcall(fn,...))
    if fn==BuyMerchantItem then nativeResults[#nativeResults+1]=result[2] end
    return unpack(result,1,result.n)
end
open(); local value=scan()
assert(buy("buy1",3371,1,value,4))
assert(#nativeResults==1 and nativeResults[1]==string.char(1,1))
assert(M.busy() and #snap().receipts==0)
bought(3371,1,3); advance(0.2)
local r=receipt("confirmed",1,3)
assert(r.sourceSession=="session-a" and r.itemId==3371 and r.name=="Empty Vial" and r.at==1000)
scan("native-second")
assert(buy("buy2",3372,1,nil,36))
assert(#nativeResults==2 and nativeResults[2]==string.char(2,1))
bought(3372,1,36); advance(0.2); receipt("confirmed",1,36)
assert(snap().status=="complete" and #calls==0)
''')

    def test_bundle_is_not_multiplied_and_fractional_cost_rounding_is_bounded(self):
        self.check_lua(r'''
open(); local value=scan()
assert(buy("one",3371,1,value,4)); assert(calls[1].quantity==1 and calls[1].arity==2)
bought(3371,1,4); advance(0.2); receipt("confirmed",1,4)
scan("leaded-scan")
assert(buy("leaded",3372,1,nil,36)); assert(calls[2].quantity==1)
bought(3372,1,36); advance(0.2); receipt("confirmed",1,36)
assert(#calls==2 and snap().wallet==960)
''')

    def test_five_or_twenty_units_are_sent_as_units_not_bundle_counts(self):
        self.check_lua(r'''
open(); scan(); assert(buy("five",3371,5,nil,18))
assert(calls[1].quantity==5); bought(3371,5,18); advance(0.2); receipt("confirmed",5,18)
scan("twenty-scan")
assert(buy("twenty",3372,20,nil,720))
assert(calls[2].quantity==20); bought(3372,20,720); advance(0.2); receipt("confirmed",20,720)
scan("overstack-scan")
assert(not buy("overstack",3371,21) and snap().error=="quantity_exceeds_stack")
assert(#calls==2)
''')

    def test_expensive_vials_are_simulated_using_current_price(self):
        self.check_lua(r'''
money=100000; open(); scan()
assert(buy("crystal",8925,1,nil,1000)); bought(8925,1,1000); advance(0.2); receipt("confirmed",1,1000)
scan("imbued-scan")
assert(buy("imbued",18256,1,nil,5000)); bought(18256,1,5000); advance(0.2); receipt("confirmed",1,5000)
assert(#calls==2 and calls[1].slot==3 and calls[2].slot==4)
''')

    def test_only_exact_bag_and_wallet_deltas_confirm_and_unknown_never_retries(self):
        self.check_lua(r'''
open(); local value=scan(); local wire=fields("uncertain",3371,1,value,4)
assert(M.command(wire[2],"VIALBUY",wire,context()))
bought(3371,1,0); advance(0.2); assert(M.busy() and #snap().receipts==0)
money=money-18; advance(0.2); assert(M.busy())
advance(8); receipt("unknown",1,0)
money=1000-3; advance(1); assert(snap().receipts[1].status=="unknown")
assert(M.command(wire[2],"VIALBUY",wire,context()))
local unsafe=fields("new-unsafe",3371,1,value,4); unsafe[2]="new-unsafe"
assert(not M.command(unsafe[2],"VIALBUY",unsafe,context())); assert(#calls==1)
scan("explicit-rescan"); assert(buy("new-after-scan",3371,1,nil,4)); assert(#calls==2)
''')

    def test_bag_change_alone_money_change_alone_and_whole_bundle_remain_unknown(self):
        for mode in ("bag", "money", "bundle", "overpaid", "underpaid"):
            with self.subTest(mode=mode):
                self.check_lua(r'''
open(); scan(); assert(buy("pending",3372,1,nil,36))
''' + {
                    "bag": "bought(3372,1,0)",
                    "money": "money=money-36",
                    "bundle": "bought(3372,5,180)",
                    "overpaid": "bought(3372,1,37)",
                    "underpaid": "bought(3372,1,35)",
                }[mode] + r'''
advance(0.2); assert(M.busy() and #snap().receipts==0)
advance(8); receipt("unknown",1,0); assert(#calls==1)
''')

    def test_stop_and_close_keep_bounded_confirmation_and_prevent_followup(self):
        for stop in ('M.stop("stopped")', 'shown=false; M.on_event("MERCHANT_CLOSED")'):
            with self.subTest(stop=stop):
                self.check_lua(r'''
open(); local value=scan(); assert(buy("sent",3371,1,value,4))
''' + stop + r'''
assert(M.busy() and #snap().receipts==0)
bought(3371,1,4); advance(0.2); receipt("confirmed",1,4)
local unsafe=fields("after-stop",3371,1,value,4); unsafe[2]="after-stop"
assert(not M.command(unsafe[2],"VIALBUY",unsafe,context())); assert(#calls==1)
''')

    def test_stop_without_delta_ends_unknown_after_eight_seconds(self):
        self.check_lua(r'''
open(); scan(); assert(buy("sent",3371,1,nil,4))
M.stop("stopped"); advance(7.9); assert(M.busy())
advance(0.2); local r=receipt("unknown",1,0)
assert(r.error=="stopped" and #calls==1)
''')

    def test_merchant_switch_scan_identity_and_session_change_block_purchases(self):
        self.check_lua(r'''
open(); local value=scan(); npc="Creature-other"
assert(not buy("different-npc",3371,1,value,4) and snap().error=="merchant_changed")
npc="Creature-merchant-a"; M.on_event("MERCHANT_SHOW")
assert(not buy("reopened",3371,1,value,4))
local new=scan("fresh"); local w=fields("oldscan",3371,1,value,4)
assert(new.merchantKey~=value.merchantKey)
assert(not M.command(w[2],"VIALBUY",w,context()))
w=fields("othersession",3371,1,new,4)
assert(not M.command(w[2],"VIALBUY",w,context(false,"session-b")))
assert(#calls==0)
''')

    def test_current_price_bundle_slot_and_stack_limit_must_match_scan(self):
        for mutation in ("products[1].price=19", "products[1].bundle=4",
                         "products[1],products[2]=products[2],products[1]",
                         "products[1].maxStack=10"):
            with self.subTest(mutation=mutation):
                self.check_lua(r'''
open(); local value=scan()
''' + mutation + r'''
assert(not buy("changed",3371,1,value,4) and snap().error=="merchant_item_changed")
assert(#calls==0)
''')

    def test_preflight_checks_money_limit_stock_and_capacity(self):
        cases = (
            ("", "3", "max_cost_exceeded"),
            ("money=3", "4", "insufficient_money"),
            ("products[1].available=0", "4", "insufficient_stock"),
            ("slots=1; put(9,1)", "4", "bags_full"),
            ("family=32", "4", "bags_full"),
            ("slots=1; put(3371,19,1,true)", "4", "bags_full"),
            ("BuyMerchantItem=nil", "4", "merchant_buy_api_unavailable"),
        )
        for mutation, limit, error in cases:
            with self.subTest(error=error, mutation=mutation):
                self.check_lua(r'''
open(); local value=scan()
''' + mutation + '\nassert(not buy("reject",3371,1,value,' + limit + '))\n'
                              + f'assert(snap().error=="{error}" and #calls==0)')

    def test_partially_full_existing_stack_accepts_one_without_empty_slot(self):
        self.check_lua(r'''
slots=1; put(3371,19); open(); scan()
assert(buy("fill-stack",3371,1,nil,4)); bought(3371,1,3); advance(0.2); receipt("confirmed",1,3)
scan("full-stack-scan")
assert(not buy("full-stack",3371,1,nil,4) and snap().error=="bags_full")
assert(#calls==1)
''')

    def test_incomplete_slot_or_zero_free_space_does_not_allow_a_purchase(self):
        self.check_lua(r'''
open(); local value=scan()
C_Container.GetContainerItemID=function() return 5840 end
assert(not buy("unloaded",3371,1,value,4) and snap().error=="merchant_api_unavailable")
C_Container.GetContainerItemID=function() return nil end
C_Container.GetContainerNumFreeSlots=function() return 0,0 end
value=scan("full")
assert(not buy("filled",3371,1,value,4) and snap().error=="bags_full" and #calls==0)
''')

    def test_confirmation_uses_one_consistent_inventory_and_wallet_read(self):
        self.check_lua(r'''
open(); scan(); assert(buy("one",3371,1,nil,4))
bought(3371,1,3)
C_Container.GetContainerItemID=function() return nil end
advance(.2); assert(M.busy() and #snap().receipts==0)
local reads=0
GetMoney=function() reads=reads+1; return reads==1 and money or 500 end
C_Container.GetContainerItemID=function(_,slot) if slot==1 then return 3371 end end
advance(.2); receipt("confirmed",1,3)
assert(reads==1 and snap().wallet==997 and snap().items[1].bag==1 and #calls==1)
''')

    def test_missing_clock_blocks_submission_and_cannot_spoil_a_submitted_receipt(self):
        self.check_lua(r'''
local db={}; M.bind(db); open(); scan()
GetServerTime=function() return 0 end
assert(not buy("no-time",3371,1,nil,4) and #calls==0 and not db.merchantPending)
GetServerTime=function() return 1234 end
scan("valid-clock"); assert(buy("one",3371,1,nil,4))
assert(db.merchantPending.at==1234)
GetServerTime=nil
bought(3371,1,3); advance(.2)
assert(receipt("confirmed",1,3).at==1234 and not db.merchantPending and #calls==1)
''')

    def test_duplicate_conflicting_and_rejected_requests_cannot_purchase_again(self):
        self.check_lua(r'''
local db={}; M.bind(db); open(); local value=scan()
local wire=fields("same",3371,1,value,4)
assert(M.command(wire[2],"VIALBUY",wire,context()))
assert(M.command(wire[2],"VIALBUY",wire,context()))
local changed=fields("same",3371,2,value,8)
assert(not M.command(changed[2],"VIALBUY",changed,context()))
bought(3371,1,3); advance(0.2); receipt("confirmed",1,3)
assert(M.command(wire[2],"VIALBUY",wire,context()))
assert(not M.command(changed[2],"VIALBUY",changed,context()))
scan("rejected-scan")
local bad=fields("rejected",3371,1,nil,3)
assert(not M.command(bad[2],"VIALBUY",bad,context()))
bad[9]="4"; assert(not M.command(bad[2],"VIALBUY",bad,context()))
assert(#calls==1 and #db.merchantReceipts==1)
local published=snap(); published.receipts[1].costCopper=999
assert(db.merchantReceipts[1].costCopper==3)
''')

    def test_reload_archives_pending_as_unknown_and_retains_idempotence(self):
        self.check_lua(r'''
local db={}; M.bind(db); open(); local value=scan()
local wire=fields("reload",3371,1,value,4)
assert(M.command(wire[2],"VIALBUY",wire,context()))
assert(db.merchantPending and #db.merchantReceipts==0)
local chunk=assert(loadstring(MERCHANT_SOURCE)); chunk()
M=WAA_Merchant; M.bind(db)
assert(db.merchantPending==nil and #db.merchantReceipts==1)
assert(db.merchantReceipts[1].status=="unknown" and db.merchantReceipts[1].costCopper==0)
assert(M.command(wire[2],"VIALBUY",wire,context()))
M.tick(clock+20); assert(#calls==1 and #db.merchantReceipts==1)
local nextvalue=scan("afterreload")
assert(nextvalue.scanId~=value.scanId and nextvalue.scanId:match("^[%w_-]+$") and #nextvalue.scanId<=128)
'''.replace("MERCHANT_SOURCE", "[====[" + self.source + "]====]"))

    def test_legacy_pending_without_clock_is_not_lost_or_resubmitted(self):
        self.check_lua(r'''
local old={request="old",sourceSession="old-session",itemId=3371,name="Vial",qty=1}
local db={merchantPending=old}
GetServerTime=nil; M.bind(db); open()
assert(db.merchantPending==old and #db.merchantReceipts==0)
GetServerTime=function() return 4321 end
scan()
local row=receipt("unknown",1,0)
assert(row.request=="old" and row.at==4321 and not db.merchantPending and #calls==0)
''')

    def test_missing_secret_malformed_and_alternate_currency_data_fail_closed(self):
        cases = (
            ("UnitGUID=nil", "merchant_api_unavailable"),
            ("GetMoney=function() return 0/0 end", "merchant_api_unavailable"),
            ("C_Container.GetContainerItemInfo=function() error('unreadable') end", "merchant_api_unavailable"),
            ("products[1].price=-1", "merchant_item_unavailable"),
            ("products[1].bundle=0", "merchant_item_unavailable"),
            ("products[1].available=-2", "merchant_item_unavailable"),
            ("GetMerchantItemMaxStack=nil", "merchant_item_unavailable"),
            ("issecretvalue=function(v) return v==18 end", "merchant_item_unavailable"),
        )
        for mutation, error in cases:
            with self.subTest(mutation=mutation):
                self.check_lua("open(); " + mutation + r'''
assert(not M.command("scan","VIALSCAN",{"WAA1","scan","VIALSCAN"},context()))
''' + f'assert(snap().error=="{error}" and #calls==0)')
        self.check_lua(r'''
open(); products[1].extended=true; scan()
assert(#snap().items==3 and snap().items[1].itemId==3372 and #calls==0)
''')

    def test_invalid_wire_and_busy_do_not_dispatch(self):
        self.check_lua(r'''
open(); local value=scan()
for _,quantity in ipairs({"0","-1","1.5","nan","1000001"}) do
    value=scan("scan-"..quantity:gsub("[^%w]","x"))
    local w=fields("bad"..quantity:gsub("[^%w]","x"),3371,1,value,4); w[6]=quantity
    assert(not M.command(w[2],"VIALBUY",w,context()))
end
local w=fields("extra",3371,1,value,4); w[10]="extra"
assert(not M.command(w[2],"VIALBUY",w,context()))
value=scan("busy-scan")
w=fields("busy",3371,1,value,4)
assert(not M.command(w[2],"VIALBUY",w,context(true)))
assert(#calls==0)
''')

    def test_api_throw_does_not_retry_or_declare_success(self):
        self.check_lua(r'''
open(); scan(); onBuy=function() error("unsupported individual quantity") end
assert(buy("unsupported",3371,1,nil,4)); assert(M.busy())
advance(8.1); local r=receipt("unknown",1,0)
assert(r.error=="merchant_buy_error" and #calls==1 and calls[1].quantity==1)
''')

    def test_main_command_integrates_acknowledgement_and_bidirectional_exclusion(self):
        self.check_lua(r'''
open()
command("WAA1|catalog|VIALSCAN",true,true)
assert(S.ack=="catalog" and snap().status=="ready")
local wire=table.concat(fields("sent",3371,1,nil,4),"|")
command(wire,true,true)
assert(S.ack==snap().scanId and M.busy() and #calls==1)
local ack=S.ack
command("WAA1|auction|SCAN",true,true)
assert(S.ack==ack and not S.running)
command("WAA1|market|MARKETSTART",true,true)
assert(S.ack==ack)
command("WAA1|stop|STOP",true,true)
assert(S.ack=="stop" and M.busy())
bought(3371,1,3); advance(0.2); receipt("confirmed",1,3)
shown=false; S.running=true
command("WAA1|bookkeeping|VIALACK|"..S.session.."|"..snap().scanId,true,true)
assert(S.ack=="bookkeeping" and #snap().receipts==0 and #calls==1)
shown=true; S.running=false
command("WAA1|newcatalog|VIALSCAN",true,true)
assert(snap().status=="ready")
S.running=true
command(table.concat(fields("blocked-by-auction",3371,1,nil,4),"|"),true,true)
assert(snap().error=="busy" and #calls==1)
''', integrated=True)

    def test_acknowledgement_recycles_more_than_both_previous_lifetime_limits(self):
        self.check_lua(r'''
local db={}; M.bind(db); open()
local first
for index=1,2100 do
    cells={}; money=1000
    local value=scan("scan-"..index)
    local wire=fields("buy-"..index,3371,1,value,4)
    if index==1 then first=wire end
    assert(M.command(wire[2],"VIALBUY",wire,context()))
    bought(3371,1,3); advance(0.2); receipt("confirmed",1,3)
    local ack="ack-"..index
    assert(M.command(ack,"VIALACK",{"WAA1",ack,"VIALACK","session-a",wire[2]},context()))
    assert(#db.merchantReceipts==0 and not db.merchantPending)
end
assert(#calls==2100 and #db.merchantRequestOrder==4096 and not db.merchantRequests[first[2]])
local count=0; for _ in pairs(db.merchantRequests) do count=count+1 end
assert(count==4096)
cells={}; money=1000
local fresh=scan("fresh-after-thousands")
local forged={unpack(first)}; forged[4]=fresh.scanId
assert(not M.command(forged[2],"VIALBUY",forged,context()) and snap().error=="request_scan_mismatch")
assert(not M.command(first[2],"VIALBUY",first,context()))
assert(#calls==2100)
local wire=fields("legitimate",3371,1,fresh,4)
assert(M.command(wire[2],"VIALBUY",wire,context()) and #calls==2101)
''')

    def test_scan_is_consumed_once_and_acknowledgement_does_not_rearm_it(self):
        self.check_lua(r'''
local db={}; M.bind(db); open(); local value=scan()
local wire=fields("once",3371,1,value,4)
assert(M.command(wire[2],"VIALBUY",wire,context()))
bought(3371,1,3); advance(0.2); receipt("confirmed",1,3)
assert(M.command("ack","VIALACK",{"WAA1","ack","VIALACK","session-a",wire[2]},context()))
assert(#snap().receipts==0)
assert(M.command(wire[2],"VIALBUY",wire,context()))
assert(#calls==1 and not M.busy())
local altered={unpack(wire)}; altered[2]="different-request"
assert(not M.command(altered[2],"VIALBUY",altered,context()))
scan("scan-next"); assert(buy("next",3371,1,nil,4) and #calls==2)
''')

    def test_acknowledgement_preserves_unknown_pending_and_other_sessions(self):
        self.check_lua(r'''
local db={}; M.bind(db); open(); local old=scan()
local unknown=fields("uncertain",3371,1,old,4)
assert(M.command(unknown[2],"VIALBUY",unknown,context()))
advance(8.1); receipt("unknown",1,0)
local ack={"WAA1","cannot-clear","VIALACK","session-a",unknown[2]}
assert(not M.command(ack[2],"VIALACK",ack,context()) and snap().error=="receipt_unconfirmed")
local value=scan("next"); local wire=fields("pending",3371,1,value,4)
assert(M.command(wire[2],"VIALBUY",wire,context()))
local tx=db.merchantPending
shown=false
ack={"WAA1","missing-pending","VIALACK","session-a",wire[2]}
assert(M.command(ack[2],"VIALACK",ack,context(true)))
assert(M.busy() and db.merchantPending==tx and snap().request==wire[2])
ack={"WAA1","unknown-while-busy","VIALACK","session-a",unknown[2]}
assert(not M.command(ack[2],"VIALACK",ack,context(true)))
assert(M.busy() and db.merchantPending==tx and #snap().receipts==1)
bought(3371,1,3); advance(0.2); receipt("confirmed",1,3)
ack={"WAA1","wrong-session","VIALACK","other-session",wire[2]}
assert(M.command(ack[2],"VIALACK",ack,context(true)) and #snap().receipts==2)
ack={"WAA1","confirmed-closed","VIALACK","session-a",wire[2]}
assert(M.command(ack[2],"VIALACK",ack,context(true)) and #snap().receipts==1)
assert(snap().receipts[1].status=="unknown" and snap().receipts[1].request==unknown[2])
assert(M.command(ack[2],"VIALACK",ack,context(true)) and #snap().receipts==1 and #calls==2)
''')

    def test_acknowledgement_strict_fields_and_scan_token_length(self):
        self.check_lua(r'''
local db={merchantScanNumber=9007199254740989}; M.bind(db); open()
local longSession=string.rep("s",55)
assert(M.command("max-token","VIALSCAN",{"WAA1","max-token","VIALSCAN"},context(false,longSession)))
assert(#snap().scanId==128 and snap().scanId:match("^[%w_-]+$"))
local wire=fields("length-128",3371,1,nil,4)
assert(M.command(wire[2],"VIALBUY",wire,context(false,longSession)))
bought(3371,1,3); advance(0.2); receipt("confirmed",1,3)
local invalid={
    {"WAA1","short","VIALACK","session-a"},
    {"WAA1","extra","VIALACK","session-a",wire[2],"extra"},
    {"WAA1","source","VIALACK",string.rep("s",129),wire[2]},
    {"WAA1","target","VIALACK",longSession,"bad:target"},
    {"WAA1","empty","VIALACK",longSession,""},
}
for _,ack in ipairs(invalid) do assert(not M.command(ack[2],"VIALACK",ack,context())) end
assert(#snap().receipts==1 and #calls==1)
local ack={"WAA1",string.rep("a",128),"VIALACK",longSession,wire[2]}
assert(M.command(ack[2],"VIALACK",ack,context()) and #snap().receipts==0)
assert(not M.command("too-long-session","VIALSCAN",{"WAA1","too-long-session","VIALSCAN"},context(false,string.rep("s",56))))
assert(snap().error=="session_too_long")
''')

    def test_main_accepts_128_character_purchase_and_acknowledgement_ids(self):
        self.check_lua(r'''
S.session=string.rep("s",55)
DB.merchantScanNumber=9007199254740989; M.bind(DB); open()
command("WAA1|long-scan|VIALSCAN",true,true)
local value=snap(); assert(#value.scanId==128)
local wire=fields("long-buy",3371,1,value,4)
command(table.concat(wire,"|"),true,true)
assert(S.ack==wire[2] and M.busy() and #calls==1)
bought(3371,1,3); advance(0.2); receipt("confirmed",1,3)
local ack=string.rep("a",128)
command("WAA1|"..ack.."|VIALACK|"..S.session.."|"..wire[2],true,true)
assert(S.ack==ack and #snap().receipts==0 and #calls==1)
''', integrated=True)

    def test_main_registration_keeps_version_and_toc_loads_module_before_main(self):
        from wow_auction import APP_VERSION
        root = SOURCE.parent
        toc = (root / "WoWAuctionAssist.toc").read_text(encoding="utf-8-sig")
        self.assertLess(toc.index("Merchant.lua"), toc.index("WoWAuctionAssist.lua"))
        self.assertIn(f"## Version: {APP_VERSION}", toc)
        main = (root / "WoWAuctionAssist.lua").read_text(encoding="utf-8-sig")
        self.assertIn(f'local UI_VERSION = "{APP_VERSION}"', main)
        self.assertIn('merchantVersion = Merchant and 1 or 0', main)
        for event in ("MERCHANT_SHOW", "MERCHANT_CLOSED", "MERCHANT_UPDATE"):
            self.assertIn('"' + event + '"', main)


if __name__ == "__main__":
    unittest.main()
