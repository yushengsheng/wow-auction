"""Run allowances and one batch per complete rule pass, against real addon Lua."""
import unittest

import tests.test_market_lua as base


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class PriorityRunTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(body)

    def test_start_preserves_history_and_resets_only_run_allowances(self):
        self.check_lua(r'''
DB.spent, DB.buyCount, DB.counts = 137, 9, {["3371"]={bought=9,sold=12}}
command("WAA1|s1|START", true, true)
local id = DB.run.id
assert(runSpent() == 0 and runBought(3371) == 0)
DB.spent, DB.buyCount, counter(3371).bought = 163, 11, 11
assert(runSpent() == 26 and runBought(3371) == 2)
command("WAA1|pause|PAUSE", true, true)
command("WAA1|s2|START", true, true)
assert(DB.run.id ~= id and runSpent() == 0 and runBought(3371) == 0)
assert(DB.spent == 163 and DB.buyCount == 11 and counter(3371).bought == 11 and counter(3371).sold == 12)
''')

    def test_two_new_buys_are_allowed_despite_old_history(self):
        self.check_lua(r'''
DB.spent, DB.buyCount, DB.counts = 137, 9, {["3371"]={bought=9,sold=0}}
DB.config.budget = 40
beginRun()
local r = rule({buyMax=20,buyBatch=1,buyCap=2})
local it = market({row(13,100,3)},r)
for n=1,2 do
    local p = assert(buyPlan(r,it))
    assert(p.qty == 1 and p.total == 13)
    DB.spent, DB.buyCount, counter(3371).bought = DB.spent+p.total, DB.buyCount+1, counter(3371).bought+p.qty
end
assert(not buyPlan(r,it) and runBought(3371) == 2 and runSpent() == 26)
assert(DB.spent == 163 and counter(3371).bought == 11)
''')

    def test_run_budget_and_price_boundaries(self):
        self.check_lua(r'''
DB.spent, DB.buyCount = 137, 9
DB.config.budget=40; beginRun()
local r = rule({buyMax=20,buyBatch=1,buyCap=10})
local it = market({row(20,100,3)},r)
DB.spent=157; assert(buyPlan(r,it).total == 20)
DB.spent=158; assert(not buyPlan(r,it))
DB.spent=137; it=market({row(21,100,3)},r); assert(not buyPlan(r,it))
r.buyMax=0; assert(not buyPlan(r,it))
r.buyMax=30; r.buyBatch=0; assert(not buyPlan(r,it))
''')

    def test_paused_config_scan_and_ah_reopen_preserve_run(self):
        self.check_lua(r'''
C_Item = {GetItemInfo=function() return "fixture",nil,nil,nil,nil,nil,nil,20 end}
DB.spent=137; counter(3371).bought=9; beginRun()
local id=DB.run.id
DB.spent=150; counter(3371).bought=10
command("WAA1|fixture-hold|HOLDALL",true,true)
command("WAA1|cfg|CONFIG|180|40|3371,20,1,2,10,0,5,20,0,0,1,1,1,1,0,0,1,1,0",true,true)
assert(S.error == "")
command("WAA1|fixture-resume|RESUME|"..DB.run.id,true,true)
command("WAA1|scan|SCAN",true,true)
setAuctionHouseVisible(false); setAuctionHouseVisible(true)
assert(DB.run.id == id and runSpent() == 13 and runBought(3371) == 1)
''')

    def test_unknown_marker_is_archived_before_new_run_without_confirming_it(self):
        self.check_lua(r'''
beginRun(); local id=DB.run.id
DB.unknown=true; DB.spent=10; DB.buyCount=2
counter(3371).bought, counter(3371).sold = 2, 3
command("WAA1|s|START",true,true)
assert(DB.run.id ~= id and runSpent() == 0 and runBought(3371) == 0 and S.error == "")
assert(not DB.unknown and not DB.transaction)
assert(DB.spent == 10 and DB.buyCount == 2 and counter(3371).bought == 2 and counter(3371).sold == 3)
assert(#DB.failureArchive == 1 and DB.failureArchive[1].status == "unconfirmed")
assert(DB.failureArchive[1].transaction == nil and not DB.receipts)
''')

    def test_snapshot_separates_run_from_history(self):
        self.check_lua(r'''
updateBags=function() end
DB.config.rules={rule()}; DB.spent=137; DB.buyCount=9; counter(3371).bought=9
beginRun(); DB.spent=150; DB.buyCount=10; counter(3371).bought=10
local v=snapshot()
assert(v.spent == 150 and v.buyCount == 10 and v.items[1].bought == 10)
assert(v.runSpent == 13 and v.runBuyCount == 1 and v.items[1].runBought == 1 and v.runId == DB.run.id)
''')

    def test_initial_post_is_one_batch_not_entire_cap(self):
        self.check_lua(r'''
strategyFixture({row(59,100,3)}, {}, {sellBatch=5,maxListed=20,sellMode="floor",sellMin=50})
local p=postStub(); planAction(); armSell(); executeAction()
assert(p.count == 1 and p.qty == 5 and p.price == 59 and DB.transaction.qty == 5)
''')

    def test_post_uses_largest_sellable_stack_instead_of_small_first_stack(self):
        self.check_lua(r'''
NUM_BAG_SLOTS=0
local stacks = {{itemID=3371,stackCount=2},{itemID=3371,stackCount=20},
    {itemID=3371,stackCount=99,isLocked=true},{itemID=3371,stackCount=100,isBound=true},
    {itemID=3371,stackCount=101}}
C_Container={GetContainerNumSlots=function() return #stacks end,
    GetContainerItemInfo=function(_,slot) return stacks[slot] end}
ItemLocation={CreateFromBagAndSlot=function(_,bag,slot) return {bag=bag,slot=slot} end}
AH.IsSellItemValid=function(loc) return loc.slot ~= 5 end
local total,loc,count=bagItems(3371,true)
assert(total == 322 and loc.slot == 2 and count == 20)
''')

    def test_leading_partial_batch_is_not_replenished(self):
        self.check_lua(r'''
for _,qty in ipairs({5,1}) do
    local it=strategyFixture({row(59,qty,1,{"player"},qty),row(59,100,3)}, {ownRow(1,59,qty)}, {sellBatch=5,maxListed=20})
    planAction(); assert(not S.pending and it.strategyState == "wait_sellout")
end
''')

    def test_same_price_predecessor_and_lower_price_follow_once(self):
        self.check_lua(r'''
for _,price in ipairs({59,58}) do
    local it=strategyFixture({row(price,1,1),row(59,5,1,{"player"},5)}, {ownRow(1,59,5)},
        {sellBatch=5,maxListed=20,sellMode="floor",sellMin=50})
    planAction(); assert(S.pending and S.pending.qty == 5 and S.pending.price == price)
end
''')

    def test_best_ask_never_skips_small_quotes_and_floor_still_blocks_low_sell(self):
        self.check_lua(r'''
local it=strategyFixture({row(49,1,1),row(59,5,1,{"player"},5),row(59,100,3,{"a","b","c"})}, {ownRow(1,59,5)},
    {sellBatch=5,maxListed=20,sellMode="floor",sellMin=50,filterEnabled=true,minSellers=2,minQuantity=50})
planAction(); assert(not S.pending and it.price == 49 and it.strategyState == "limit")
it=strategyFixture({row(49,100,3),row(59,5,1,{"player"},5)}, {ownRow(1,59,5)},
    {sellBatch=5,maxListed=20,sellMode="floor",sellMin=50})
planAction(); assert(not S.pending and it.strategyState == "limit")
''')

    def test_reliable_lower_bound_allows_following_but_keeps_leading_batch(self):
        self.check_lua(r'''
local it = strategyFixture({row(56,28,1),row(56,18,1,{"player"},18),row(56,7,1)}, {ownRow(1,56,18)},
    {sellBatch=5,maxListed=30,sellMode="floor",sellMin=50,filterEnabled=true,minSellers=1,minQuantity=50})
planAction()
assert(it.priceStatus == "valid" and it.price == 56 and it.priceQuantity == 53 and it.priceSellersLowerBound == 1)
assert(not it.sellerCountKnown and it.priceSellers == 0 and S.pending and S.pending.qty == 5 and S.pending.price == 56)
it = strategyFixture({row(56,28,1,{"player"},28),row(56,18,1),row(56,7,1)}, {ownRow(1,56,28)},
    {sellBatch=5,maxListed=40,sellMode="floor",sellMin=50,filterEnabled=true,minSellers=1,minQuantity=50})
planAction()
assert(it.priceStatus == "valid" and not S.pending and it.strategyState == "wait_sellout")
''')

    def test_unknown_seller_lower_bound_does_not_follow_higher_price(self):
        self.check_lua(r'''
local it = strategyFixture({row(56,28,1),row(56,18,1,{"player"},18),row(56,7,1),row(57,100,3)}, {ownRow(1,56,18)},
    {sellBatch=5,maxListed=30,sellMode="floor",sellMin=50,filterEnabled=true,minSellers=2,minQuantity=50})
planAction()
assert(it.priceStatus == "valid" and it.price == 56 and S.pending and S.pending.price == 56)
assert(it.levels[1].sellersLowerBound == 1 and not it.levels[1].sellersKnown)
''')

    def test_partial_rescans_and_elapsed_movement_interval_do_not_start_another_rule_pass(self):
        self.check_lua(r'''
local it,r=strategyFixture({row(59,100,3)}, {}, {sellBatch=5,maxListed=20})
local cycle = ensureScanCycle(false)
local p=postStub(); planAction(); armSell(); executeAction()
assert(p.count == 1 and DB.strategyPostCycle["3371"] == cycle.id)
DB.transaction=nil; S.op=nil
for _,at in ipairs({1001,1100,1179}) do
    GetServerTime=function() return at end
    it,r=strategyFixture({row(59,100,3)}, {}, {sellBatch=5,maxListed=20})
    it.at=at; S.ownedAt=at
    planAction(); assert(not S.pending and it.strategyState == "wait_interval")
end
GetServerTime=function() return 1180 end
ensureScanCycle(true)
assert(DB.scanCycle==cycle and DB.scanCycle.id==cycle.id)
it,r=strategyFixture({row(59,100,3)}, {}, {sellBatch=5,maxListed=20})
it.at=1180; S.ownedAt=1180
planAction(); assert(not S.pending and it.strategyState=="wait_interval")
cycle.completed=true
ensureScanCycle(true)
it,r=strategyFixture({row(59,100,3)}, {}, {sellBatch=5,maxListed=20})
it.at=1180; S.ownedAt=1180
planAction(); assert(S.pending and S.pending.qty == 5)
armSell(); executeAction()
assert(p.count == 2 and DB.strategyPostCycle["3371"] == DB.scanCycle.id and DB.scanCycle.id == cycle.id + 1)
DB.transaction=nil; S.op=nil
GetServerTime=function() return 1181 end
it,r=strategyFixture({row(59,100,3)}, {}, {sellBatch=5,maxListed=20})
it.at=1181; S.ownedAt=1181
planAction(); assert(not S.pending and it.strategyState == "wait_interval")
''')

    def test_strategy_cooldown_is_per_item_and_caps_last_batch(self):
        self.check_lua(r'''
local cycle = ensureScanCycle(false)
DB.strategyPostCycle={["3372"]=cycle.id}
strategyFixture({row(59,1,1),row(59,18,1,{"player"},18)}, {ownRow(1,59,18)}, {sellBatch=5,maxListed=20})
planAction(); assert(S.pending and S.pending.qty == 2)
DB.strategyPostCycle["3371"]=cycle.id
clearPending(); planAction(); assert(not S.pending and item(3371).strategyState=="wait_interval")
''')

    def test_cancel_finishes_with_empty_or_disabled_serial_rules(self):
        from tests.test_serial_trade_lua import FIXTURE
        for wire in ("", "3371,0,1,1,0,0,1,1,0,0,0,0,0,1,0,0,0"):
            with self.subTest(rules=wire):
                self.check_lua(FIXTURE + r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); beginSerial(clock)
arm(); executeAction(); local posted=DB.transaction
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123)
owned({ownRow(123,10,1)}); onEvent("OWNED_AUCTIONS_UPDATED")
stock(199); paid(clock,posted.depositCopper)
assert(S.lastPost.safe)
command("WAA1|hold-empty|HOLDALL",true,true)
command("WAA1|configure-empty|CONFIG|180|0|WIRE",true,true)
assert(S.ack=="configure-empty")
command("WAA1|resume-empty|RESUME|"..DB.run.id,true,true)
assert(S.phase=="idle" and not S.scanRules and not S.currentItem)
local cancels=0
AH.GetCancelCost=function() return 0 end
AH.CancelAuction=function(id) assert(id==123); cancels=cancels+1; owned({}); onEvent("AUCTION_CANCELED") end
command("WAA1|cancel-empty|CANCELNEW|123",true,true); reads(clock)
assert(S.pending and S.pending.kind=="cancel")
arm(); executeAction(); reads(clock)
assert(cancels==1 and S.lastPost.cancelled and S.intervalUntil and not DB.transaction)
clock.now=S.intervalUntil; tick()
assert(S.running and S.phase=="idle" and not S.op and not S.send and not S.pending and not S.currentItem and not S.scanRules)
'''.replace("WIRE", wire))


if __name__ == "__main__":
    unittest.main()
