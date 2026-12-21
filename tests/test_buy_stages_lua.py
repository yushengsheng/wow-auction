"""Sequential buying through real Lua plans, ARM actions and inert server events."""
import unittest

import tests.test_market_lua as base
from tests.test_fair_scheduling import HELPERS
import tests.test_random_recovery_lua as recovery


WIRE = "3371,10,3,5,0,0,0,100,0,0,1,1,0,0,0,0,0,0,100,24"
STAGED = WIRE + ",2,8,4,6,12,2,3"
FIXTURE = r'''
local function stages()
    return rule({buyMax=10,buyBatch=3,buyCap=5,sellEnabled=false,
        buyStages={{buyMax=8,buyBatch=4,buyCap=6},{buyMax=12,buyBatch=2,buyCap=3}}})
end
local function startStages()
    local r=stages()
    local clock=multi({r})
    S.scanRules,S.scanIndex={r},1
    clock.money=1000000
    GetMoney=function() return clock.money end
    local calls={quotes=0,buys=0}
    AH.StartCommoditiesPurchase=function(id,qty,price)
        calls.quotes=calls.quotes+1; calls.qty=qty; calls.price=price
    end
    AH.ConfirmCommoditiesPurchase=function(id,qty)
        calls.buys=calls.buys+1; calls.qty=qty
    end
    fresh(3371,{row(8,100,3)}); planAction()
    return r,clock,calls
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class BuyStagesLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(HELPERS + FIXTURE + body)

    def test_wire_old_formats_and_new_stage_triples(self):
        self.check_lua('''
local wire="''' + WIRE + '''"
local values=split(wire,",")
for _,size in ipairs({10,17,19,20}) do
    local old={}
    for i=1,size do old[i]=values[i] end
    local r=assert(parseConfig({"WAA1","cfg","CONFIG","180","1000",table.concat(old,",")})).rules[1]
    assert(r.buyStages==nil and r.buyMax==10 and r.buyBatch==3 and r.buyCap==5)
    assert(r.sellDuration==(size==20 and 24 or 2))
end
local r=assert(parseConfig({"WAA1","cfg","CONFIG","180","1000","''' + STAGED + '''"})).rules[1]
assert(r.sellDuration==24 and #r.buyStages==2 and r.buyStages[1].buyMax==8)
assert(r.buyStages[1].buyBatch==4 and r.buyStages[1].buyCap==6)
local maximum=wire..",9"..string.rep(",100000000,10000,10000",9)
assert(#assert(parseConfig({"WAA1","cfg","CONFIG","180","1000",maximum})).rules[1].buyStages==9)
local zero=assert(parseConfig({"WAA1","cfg","CONFIG","180","1000",wire..",1,0,0,1"})).rules[1]
assert(zero.buyStages[1].buyMax==0 and zero.buyStages[1].buyBatch==0)
''')

    def test_wire_rejects_bad_count_shape_and_bounds_without_mutation(self):
        self.check_lua('''
local wire="''' + WIRE + '''"
local original=DB.config
for _,tail in ipairs({",0",",0,8,4,6",",1",",1,8,4",",1,8,4,6,0",",2,8,4,6",
    ",10"..string.rep(",8,4,6",10),",1,-1,4,6",",1,100000001,4,6",",1,8,10001,6",
    ",1,8,4,0",",1,8,4,10001",",1,8,4.5,6",",1,true,4,6",",1,8,,6"}) do
    assert(not parseConfig({"WAA1","cfg","CONFIG","180","1000",wire..tail}),tail)
    command("WAA1|bad-config|CONFIG|180|1000|"..wire..tail,true,true)
    assert(DB.config==original and S.ack~="bad-config")
end
assert(not parseConfig({"WAA1","cfg","CONFIG","180","1000",wire:gsub(",24$",",12")..",1,8,4,6"}))
''')

    def test_saved_stage_validation_rejects_sparse_malformed_and_unknown_keys(self):
        self.check_lua(r'''
for _,stagesValue in ipairs({false,1,"",{false},{{buyMax=8,buyBatch=4}},
    {{buyMax=8,buyBatch=4,buyCap=0}},{{buyMax=8,buyBatch="4",buyCap=6}},
    {{buyMax=8,buyBatch=4,buyCap=6,unexpected=1}},
    {[2]={buyMax=8,buyBatch=4,buyCap=6}}, {extra={buyMax=8,buyBatch=4,buyCap=6}},
    setmetatable({},{}),{setmetatable({buyMax=8,buyBatch=4,buyCap=6},{})}}) do
    local r={buyStages=stagesValue}
    assert(not pcall(migrateRule,r))
    assert(r.buyStages==stagesValue and r.enabled==nil and r.sellDuration==nil)
end
local r=stages()
for i=1,10 do r.buyStages[i]={buyMax=8,buyBatch=4,buyCap=6} end
assert(not pcall(migrateRule,r))
assert(migrateRule({buyStages={}}).buyStages~=nil)
assert(migrateRule({}).buyStages==nil)
local first={itemId=1,buyMax=0,buyBatch=0,buyCap=1}
local broken={itemId=2,buyStages=false}
WoWAuctionAssistDB={config={interval=180,rules={first,broken}}}
assert(not pcall(onEvent,"ADDON_LOADED",ADDON))
assert(WoWAuctionAssistDB.config.interval_max==nil and first.enabled==nil and broken.buyStages==false)
''')

    def test_actual_batches_finish_each_stage_before_advancing(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
AH.GetCommoditySearchResultInfo=function() return row(8,100,3) end
local expected={{1,3},{1,2},{2,4},{2,2},{3,2},{3,1}}
local bought=0
for _,want in ipairs(expected) do
    assert(S.pending and S.pending.buyStage==want[1] and S.pending.qty==want[2])
    local before=runBought(3371)
    arm(); executeAction()
    assert(runBought(3371)==before and S.op.intent.buyStage==want[1])
    onEvent("COMMODITY_PRICE_UPDATED",8,8*want[2])
    arm(); executeAction()
    assert(runBought(3371)==before)
    onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371)
    local tx=assert(DB.transaction)
    clock.money=tx.moneyBefore-tx.total; onEvent("PLAYER_MONEY")
    bought=bought+want[2]
    assert(runBought(3371)==bought)
    clock.now=assert(S.intervalUntil); tick(); finishReads(clock)
end
assert(not S.pending and not currentBuyStage(r))
assert(calls.quotes==6 and calls.buys==6 and runSpent()==14*8)
local value=snapshot()
assert(value.telemetry.rulesVersion==4 and value.telemetry.buyStagesVersion==1)
assert(value.items[1].runBought==14 and value.intent.buyStage==nil)
''')

    def test_current_stage_price_blocks_later_better_price_and_uses_remaining_cap(self):
        self.check_lua(r'''
local r,clock=startStages()
counter(3371).bought=5
local it=fresh(3371,{row(9,100,3)})
assert(not buyPlan(r,it))
counter(3371).bought=10
it=fresh(3371,{row(8,100,3)})
local p=assert(buyPlan(r,it))
assert(p.buyStage==2 and p.qty==1 and p.total==8)
counter(3371).bought=11
it=fresh(3371,{row(12,100,3)})
p=assert(buyPlan(r,it))
assert(p.buyStage==3 and p.qty==2 and p.total==24)
''')

    def test_zero_price_or_batch_stops_without_skipping_any_stage(self):
        self.check_lua(r'''
local r,clock=startStages()
local it=item(3371)
for _,field in ipairs({"buyMax","buyBatch"}) do
    local original=r[field]
    r[field]=0
    assert(not buyPlan(r,it))
    r[field]=original
    counter(3371).bought=5
    original=r.buyStages[1][field]
    r.buyStages[1][field]=0
    assert(not buyPlan(r,it))
    r.buyStages[1][field]=original
    counter(3371).bought=0
end
''')

    def test_budget_and_wallet_are_shared_across_stages_and_items(self):
        self.check_lua(r'''
local r,clock=startStages()
counter(3371).bought=5
DB.spent=40
DB.config.budget=55
local p=assert(buyPlan(r,item(3371)))
assert(p.buyStage==2 and p.qty==1 and p.total==8)
DB.config.budget=100
GetMoney=function() return 7 end
assert(not buyPlan(r,item(3371)))
GetMoney=function() return 100 end
DB.config.rules[2]=rule({itemId=3372,buyMax=8,buyBatch=3,buyCap=3,sellEnabled=false})
fresh(3372,{row(8,100,3)})
DB.spent=96
assert(not buyPlan(r,item(3371)) and not buyPlan(DB.config.rules[2],item(3372)))
''')

    def test_empty_stage_array_matches_legacy_plan(self):
        self.check_lua(r'''
local r=rule({buyMax=10,buyBatch=4,buyCap=6})
multi({r})
local it=fresh(3371,{row(8,100,3)})
counter(3371).bought=4
local old=buyPlan(r,it)
r.buyStages={}
local empty=buyPlan(r,it)
assert(old.qty==2 and json(old)==json(empty))
counter(3371).bought=6
assert(not buyPlan(r,it))
''')

    def test_stage_or_config_drift_before_quote_withdraws_without_purchase(self):
        for change in ("counter(3371).bought=5", "r.buyMax=11", "r.buyBatch=4", "r.buyCap=6",
                       "r.buyStages[1].buyMax=9", "r.buyStages[2].buyBatch=3",
                       "S.pending.buyStage=2", "S.generation=S.generation+1"):
            with self.subTest(change=change):
                self.check_lua(r'''
local r,clock,calls=startStages()
arm(); local id=S.pending.actionId
''' + change + r'''
executeAction()
assert(calls.quotes==0 and calls.buys==0 and not DB.transaction)
assert(S.lastResult.actionId==id and S.lastResult.status=="not_sent")
''')

    def test_drift_during_quote_or_before_confirm_never_submits(self):
        changes = ("counter(3371).bought=5", "counter(3371).bought=4", "r.buyMax=11",
                   "r.buyStages[1].buyCap=7", "r.buyStages[2].buyBatch=3",
                   "DB.config.budget=1", "GetMoney=function() return 1 end")
        for position in ("quote", "confirm"):
            for change in changes:
                with self.subTest(position=position, change=change):
                    self.check_lua(r'''
local r,clock,calls=startStages()
arm(); executeAction()
''' + (r'''
onEvent("COMMODITY_PRICE_UPDATED",8,24)
assert(S.pending.kind=="confirm"); arm()
''' if position == "confirm" else "") + change + "\n" + (
                        "executeAction()" if position == "confirm" else 'onEvent("COMMODITY_PRICE_UPDATED",8,24)') + r'''
assert(calls.buys==0 and not DB.transaction and not S.pending)
assert(runSpent()==0)
''')

    def test_server_price_must_obey_current_stage_even_if_later_stage_allows_it(self):
        for unit, total in ((9, 24), (8, 33), (12, 24)):
            with self.subTest(unit=unit, total=total):
                self.check_lua(r'''
local r,clock,calls=startStages()
counter(3371).bought=5
clearPending(); planAction(); assert(S.pending.buyStage==2)
arm(); executeAction()
''' + f'onEvent("COMMODITY_PRICE_UPDATED",{unit},{total})' + r'''
assert(calls.buys==0 and not DB.transaction and not S.pending and S.running and #DB.failureArchive==1)
''')

    def test_running_update_preserves_confirmed_progress_and_active_quote(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
counter(3371).bought=5; DB.spent=40
clearPending(); planAction(); arm(); executeAction()
local old=S.op.intent.actionId
''' + 'command("WAA1|new-stages|CONFIG|180|1000|' + STAGED + '",true,true)' + r'''
assert(runBought(3371)==5 and runSpent()==40)
assert(S.error~="" and S.op.intent.actionId==old and S.configAck~="new-stages")
onEvent("COMMODITY_PRICE_UPDATED",8,24)
assert(calls.buys==0 and not DB.transaction)
finishReads(clock)
fresh(3371,{row(8,100,3)}); planAction()
assert(S.pending.buyStage==2 and S.pending.qty==4)
''')

    def test_reload_preserves_stage_and_new_run_resets_stage(self):
        recovery.RandomRecoveryLuaTests().check_reload(HELPERS + FIXTURE + r'''
local r,clock=startStages()
counter(3371).bought=10; DB.spent=80
S.running=false
''', HELPERS + FIXTURE + r'''
assert(runBought(3371)==10 and runSpent()==80)
local r=DB.config.rules[1]
local stage,index,remaining=currentBuyStage(r)
assert(stage.buyMax==8 and index==2 and remaining==1)
beginRun("next-run")
stage,index,remaining=currentBuyStage(r)
assert(index==1 and remaining==5 and runBought(3371)==0 and runSpent()==0)
''')

    def test_auction_close_reopen_rescans_without_resetting_stage(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
counter(3371).bought=5; DB.spent=40
clearPending(); planAction(); arm(); executeAction()
assert(S.op.intent.buyStage==2)
setAuctionHouseVisible(false)
assert(not S.op and not S.pending and runBought(3371)==5)
setAuctionHouseVisible(true)
AH.GetCommoditySearchResultInfo=function() return row(8,100,3) end
finishReads(clock)
assert(S.pending.buyStage==2 and S.pending.qty==4 and runSpent()==40)
assert(calls.buys==0)
''')

    def test_failed_transaction_keeps_confirmed_stage_and_accepts_config(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
counter(3371).bought=3; clearPending(); planAction()
assert(S.pending.buyStage==1 and S.pending.qty==2)
arm(); executeAction(); onEvent("COMMODITY_PRICE_UPDATED",8,16)
arm(); executeAction()
assert(calls.buys==1 and runBought(3371)==3)
onEvent("COMMODITY_PURCHASE_FAILED",3371)
assert(DB.transaction)
clock.now=DB.transaction.confirmUntil; tick()
assert(not DB.unknown and not DB.transaction and S.running and #DB.failureArchive==1 and #DB.anomalies==1)
command("WAA1|pause-stage-edit|HOLDALL",true,true)
''' + 'command("WAA1|blocked-stages|CONFIG|180|1000|' + STAGED + '",true,true)' + r'''
assert(DB.config.rules[1]~=r and not DB.unknown and runBought(3371)==3)
assert(calls.buys==1 and not S.pending)
''')


if __name__ == "__main__":
    unittest.main()
