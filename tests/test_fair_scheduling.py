"""Fair item batches and one-use sold-out evidence in the real, inert Lua addon."""
import unittest

import tests.test_market_lua as base
import tests.test_random_recovery_lua as recovery


HELPERS = r'''
local function fresh(id, rows)
    local r, it = ruleByID(id), item(id)
    local levels, available, malformed, rank, marketRows = collectMarket(rows, true)
    it.kind, it.levels, it.available, it.complete = "commodity", levels, available, not malformed
    it.marketRows, it.at = marketRows, epoch()
    applyMarket(r, it, levels, malformed, #rows == 0, rank)
    S.refreshNeeded[id] = nil
    return it
end
local function soldRow(id, price, quantity, itemId)
    local value = ownRow(id, price * quantity, quantity, itemId)
    value.status = 1
    return value
end
local function arm()
    local id = assert(S.pending).actionId
    S.armedActions[id], S.armed, S.armedUntil, S.armedSession = true, id, monotime() + 5, S.session
end
local function multi(rules, ownRows)
    local clock = verificationClock()
    GetServerTime = function() return math.floor(900 + clock.now) end
    C_Item = {GetItemInfo=function() return "fixture",nil,nil,nil,nil,nil,nil,20 end}
    DB.config.rules = rules
    beginRun()
    S.currentItem = rules[1] and rules[1].itemId
    owned(ownRows or {})
    assert(refreshOwnedCache())
    stock(200)
    updateBags()
    AH.MakeItemKey = function(id) return {itemID=id} end
    AH.SendSearchQuery = function() end
    AH.StartCommoditiesPurchase = function() end
    AH.ConfirmCommoditiesPurchase = function() end
    AH.GetQuoteDurationRemaining = function() return 15 end
    AH.HasFullCommoditySearchResults = function() return true end
    AH.GetNumCommoditySearchResults = function() return 1 end
    AH.GetCommoditySearchResultInfo = function() return row(10,100,3) end
    return clock
end
local function finishReads(clock)
    for _=1,100 do
        if not S.op and not S.send then return end
        clock.now = clock.now + .1
        tick()
        if S.op and S.op.kind == "owned" then onEvent("OWNED_AUCTIONS_UPDATED")
        elseif S.op and S.op.kind == "search" then onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",S.op.id)
        else assert(not S.op, "unexpected operation") end
    end
    error("unbounded read loop")
end
local function completeBuy(id)
    assert(S.pending and S.pending.kind == "buy" and S.pending.itemId == id)
    arm(); executeAction()
    assert(S.op.kind == "quote" and S.op.intent.itemId == id)
    onEvent("COMMODITY_PRICE_UPDATED",10,10)
    assert(S.pending.kind == "confirm" and S.pending.itemId == id)
    arm(); executeAction()
    assert(DB.transaction and DB.transaction.itemId == id)
    onEvent("COMMODITY_PURCHASE_SUCCEEDED",id)
    local balance=DB.transaction.moneyBefore-DB.transaction.total
    GetMoney=function() return balance end
    onEvent("PLAYER_MONEY")
end
local function selloutStart()
    local it,r = strategyFixture({row(59,5,1,{"player"},5),row(59,100,3)}, {ownRow(7,59,5)}, {sellBatch=5,maxListed=20})
    DB.strategyPostCycle = {["3371"]=ensureScanCycle(false).id}
    return it,r
end
local function emptyAfter(rows, price)
    owned(rows)
    assert(refreshOwnedCache())
    local it = fresh(3371,{row(price or 58,100,3)})
    updateBags()
    return it
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class FairSchedulingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(HELPERS + body)

    def check_serial(self, body):
        from tests.test_serial_trade_lua import FIXTURE
        base.MarketLuaTests().check_lua(FIXTURE + body)

    def test_real_buy_batches_alternate_and_keep_confirm_atomic(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,buyCap=2,sellEnabled=false}),rule({itemId=3372,buyMax=10,buyCap=2,sellEnabled=false})})
beginSerial(clock)
for _,id in ipairs({3371,3372,3371,3372}) do
 assert(S.pending.itemId==id)
 local tx=buy(clock); planAction()
 assert(DB.transaction==tx and not S.pending)
 paid(clock,tx.total)
 assert(not DB.transaction and S.phase=="interval")
 advance(clock)
end
assert(not S.pending and runBought(3371)==2 and runBought(3372)==2 and runSpent()==40)
''')

    def test_buy_batch_yields_to_other_item_sell(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,buyCap=5,sellEnabled=false}),rule({itemId=3372,buyEnabled=false,sellBatch=5,strategyEnabled=true,filterEnabled=false})})
beginSerial(clock); local tx=buy(clock); paid(clock,tx.total)
assert(not S.pending and S.phase=="interval")
advance(clock)
assert(S.pending and S.pending.itemId==3372 and S.pending.kind=="sell" and S.pending.qty==5)
''')

    def test_quote_rejects_invalid_money_before_creating_confirmation(self):
        for unit, total in [("0", "10"), ("-1", "10"), ("0/0", "10"),
                            ("1.5", "10"), ("10", "0/0"), ("10", "9.5")]:
            with self.subTest(unit=unit, total=total):
                self.check_lua(r'''
multi({rule({buyMax=10,sellEnabled=false})})
fresh(3371,{row(10,100,3)}); planAction(); arm(); executeAction()
local id=S.op.intent.actionId
onEvent("COMMODITY_PRICE_UPDATED",''' + unit + "," + total + r''')
assert(not S.pending and not DB.transaction and not DB.unknown)
assert(S.lastResult.actionId==id and S.lastResult.status=="not_sent")
assert(runSpent()==0 and runBought(3371)==0)
''')

    def test_missing_or_invalid_quote_duration_never_confirms_or_crashes(self):
        for value in ("nil", "0/0", "math.huge", '"expired"', "0", "-1"):
            for stage in ("quote", "tick", "execute"):
                with self.subTest(value=value, stage=stage):
                    body = r'''
multi({rule({buyMax=10,sellEnabled=false})})
local submitted=0
AH.ConfirmCommoditiesPurchase=function() submitted=submitted+1 end
fresh(3371,{row(10,100,3)}); planAction(); arm(); executeAction()
'''
                    if stage != "quote":
                        body += 'onEvent("COMMODITY_PRICE_UPDATED",10,10)\n'
                    body += "local id=(S.pending or S.op.intent).actionId\n"
                    body += "AH.GetQuoteDurationRemaining=function() return " + value + " end\n"
                    if stage == "quote":
                        body += 'onEvent("COMMODITY_PRICE_UPDATED",10,10)\n'
                    elif stage == "tick":
                        body += "arm(); tick()\n"
                    else:
                        body += "arm(); executeAction()\n"
                    self.check_lua(body + r'''
assert(submitted==0 and not DB.transaction and not DB.unknown and not S.pending)
assert(S.lastResult.actionId==id and S.lastResult.status=="not_sent")
assert(runSpent()==0 and runBought(3371)==0)
''')

    def test_fractional_positive_quote_duration_still_accepts_confirmation(self):
        self.check_lua(r'''
multi({rule({buyMax=10,sellEnabled=false})})
AH.GetQuoteDurationRemaining=function() return .5 end
fresh(3371,{row(10,100,3)}); planAction(); completeBuy(3371)
assert(runSpent()==10 and runBought(3371)==1)
''')

    def test_current_item_refresh_precedes_fresh_second_item(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
fresh(3371,{row(10,100,3)}).at=980; fresh(3372,{row(10,100,3)})
beginSerial(clock)
assert(#clock.searches==1 and clock.searches[1]==3371 and S.pending.itemId==3371)
assert(item(3371).at==epoch())
''')

    def test_disabled_empty_and_ineligible_items_are_skipped(self):
        self.check_serial(r'''
local clock=serial({rule({enabled=false,buyMax=10}),rule({itemId=3372,buyMax=10,sellEnabled=false}),rule({itemId=3373,buyMax=1,sellEnabled=false}),rule({itemId=3374,buyMax=10,sellEnabled=false})})
AH.GetNumCommoditySearchResults=function(id) return id==3372 and 0 or 1 end
beginSerial(clock); assert(S.currentItem==3372 and not S.pending)
advance(clock); assert(S.currentItem==3373 and not S.pending)
advance(clock); assert(S.pending.itemId==3374 and #clock.searches==3)
''')

    def test_one_item_query_timeout_continues_other_item(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
startScan(); tick(); onEvent("OWNED_AUCTIONS_UPDATED"); tick()
assert(S.op.kind=="search" and S.op.id==3371)
clock.now=S.op.deadline+.01; tick()
assert(S.running and not DB.unknown and not S.pending and S.phase=="interval")
advance(clock)
assert(S.pending.itemId==3372 and not item(3371).complete and #DB.failureArchive==1)
''')

    def test_known_quote_failure_rotates_next_scan_not_unknown_trade(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
beginSerial(clock); arm(); executeAction(); onEvent("COMMODITY_PRICE_UNAVAILABLE")
assert(not DB.transaction and not DB.unknown and not DB.anomalies and S.phase=="interval")
advance(clock); assert(S.pending.itemId==3372)
''')

    def test_changed_other_item_during_target_owned_read_is_refreshed(self):
        self.check_serial(r'''
local clock=serial({rule({buyEnabled=false,sellEnabled=false}),rule({itemId=3372,buyEnabled=false,strategyEnabled=true,filterEnabled=false,sellBatch=5})})
owned({ownRow(9,10,5,3372)}); assert(refreshOwnedCache())
DB.strategyPostCycle={["3372"]=ensureScanCycle(false).id}
beginSerial(clock); assert(S.currentItem==3371 and S.phase=="interval")
owned({soldRow(9,10,5,3372)}); onEvent("OWNED_AUCTIONS_UPDATED")
advance(clock)
assert(S.pending and S.pending.itemId==3372 and S.pending.kind=="sell")
assert(item(3372).complete and soldOutReady(3372))
''')

    def test_all_missing_items_refresh_once_then_wait(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
AH.GetNumCommoditySearchResults=function() return 0 end
beginSerial(clock); advance(clock)
assert(not S.pending and not S.send and not S.op and #clock.searches==2)
for _=1,20 do planAction(); tick() end
assert(not S.send and not S.op and #clock.searches==2 and S.intervalUntil)
''')

    def test_new_sellout_evidence_gets_one_refresh_despite_prior_refresh(self):
        self.check_serial(r'''
local clock=serial({rule({buyEnabled=false,sellEnabled=false}),rule({itemId=3372,buyEnabled=false,strategyEnabled=true,filterEnabled=false,sellBatch=5})})
owned({ownRow(9,10,5,3372)}); assert(refreshOwnedCache())
DB.strategyPostCycle={["3372"]=ensureScanCycle(false).id}
beginSerial(clock)
owned({soldRow(9,10,5,3372)}); onEvent("OWNED_AUCTIONS_UPDATED")
assert(not S.op and not S.send and S.intervalUntil)
advance(clock)
assert(S.pending and S.pending.itemId==3372 and S.pending.kind=="sell" and #clock.searches==2)
''')

    def test_confirmed_sellout_bypasses_cycle_once_at_new_price(self):
        self.check_lua(r'''
selloutStart()
local it=emptyAfter({soldRow(7,59,5)},58)
assert(soldOutReady(3371))
local posted=postStub(); planAction()
assert(S.pending.price==58 and S.pending.qty==5 and it.strategyReason:find("全部售完"))
armSell(); executeAction()
assert(posted.count==1 and not soldOutReady(3371) and DB.transaction.price==58)
DB.transaction=nil; S.op=nil
emptyAfter({soldRow(7,59,5)},58); planAction()
assert(not S.pending and item(3371).strategyState=="wait_interval")
''')

    def test_partial_sales_then_final_sale_are_exactly_accounted(self):
        self.check_lua(r'''
selloutStart()
owned({ownRow(7,59,2),soldRow(7,59,3)}); assert(refreshOwnedCache())
assert(not soldOutReady(3371))
emptyAfter({soldRow(7,59,3),soldRow(7,59,2)})
assert(soldOutReady(3371)); planAction(); assert(S.pending)
''')

    def test_sale_evidence_groups_one_owned_list_and_refreshes_each_item_independently(self):
        self.check_lua(r'''
DB.config.rules = {rule({strategyEnabled=true}), rule({itemId=3372,strategyEnabled=true}),
    rule({itemId=3373,strategyEnabled=true,enabled=false}), rule({itemId=3374,strategyEnabled=false})}
owned({ownRow(7,59,5), ownRow(8,60,2,3372), ownRow(9,61,4,3373), ownRow(10,62,5,3374)})
local iterate, scans = ipairs, 0
ipairs = function(rows)
    if rows == S.owned then scans = scans + 1 end
    return iterate(rows)
end
assert(refreshOwnedCache(true))
ipairs = iterate
assert(scans == 1 and not DB.strategySales["3373"] and not DB.strategySales["3374"])

owned({soldRow(7,59,3), soldRow(8,60,2,3372), ownRow(7,59,2)})
assert(refreshOwnedCache(true))
assert(not soldOutReady(3371) and soldOutReady(3372))
local partial = DB.strategySales["3371"].rows["7"]
assert(partial.qty == 2 and partial.sold == 3 and partial.total == 177)

owned({soldRow(7,59,3), ownRow(11,60,2,3372), soldRow(7,59,2)})
assert(refreshOwnedCache(true))
assert(soldOutReady(3371) and not soldOutReady(3372))
''')

    def test_disappearance_cancel_or_bad_sale_evidence_never_exempts_cycle(self):
        for case in ["{}", "{ownRow(7,59,5)}", "{soldRow(8,59,5)}", "{soldRow(7,58,5)}", "{soldRow(7,59,4)}", "{soldRow(7,59,6)}", "{soldRow(7,59,5,3372)}"]:
            self.check_lua("selloutStart(); local rows=" + case + r'''
if rows[1] and rows[1].status==0 then rows[1].status=2 end
emptyAfter(rows); planAction()
assert(not soldOutReady(3371) and not S.pending and item(3371).strategyState=="wait_interval")
''')

    def test_earlier_unexplained_partial_loss_taints_final_sellout(self):
        self.check_lua(r'''
selloutStart()
owned({ownRow(7,59,2)}); assert(refreshOwnedCache())
emptyAfter({soldRow(7,59,2)}); planAction()
assert(not soldOutReady(3371) and not S.pending)
''')

    def test_every_active_listing_requires_its_own_sold_proof(self):
        self.check_lua(r'''
strategyFixture({row(59,5,1,{"player"},5),row(60,2,1,{"player"},2)}, {ownRow(7,59,5),ownRow(8,60,2)})
emptyAfter({soldRow(7,59,5)})
assert(not soldOutReady(3371))
''')

    def test_existing_sold_rows_and_duplicate_snapshots_do_not_make_token(self):
        self.check_lua(r'''
selloutStart()
owned({ownRow(7,59,5),soldRow(7,59,5)}); assert(refreshOwnedCache())
emptyAfter({soldRow(7,59,5)})
assert(not soldOutReady(3371))
for _=1,5 do assert(refreshOwnedCache()); assert(not soldOutReady(3371)) end
''')

    def test_restock_still_requires_fresh_matching_views_floor_and_inventory(self):
        for change in ["it.at=980", "S.ownedAt=980", "S.ownedComplete=false", "it.complete=false", "r.sellMode='floor'; r.sellMin=60", "stock(0)", "r.maxListed=0", "fresh(3371,{row(58,1,1,{'player'},1)})"]:
            self.check_lua("local _,r=selloutStart(); local it=emptyAfter({soldRow(7,59,5)},58); " + change + r'''
planAction(); assert(not S.pending and soldOutReady(3371))
''')

    def test_reason_keeps_cycle_wait_visible_after_quote_expires(self):
        self.check_lua(r'''
local it=selloutStart()
GetServerTime=function() return 1020 end
strategyDecision(DB.config.rules[1],it)
assert(it.strategyState=="wait_interval" and it.strategyReason:find("本周期"))
local v=snapshot().items[1]
assert(v.strategyState=="wait_interval" and #v.strategyReason<=128)
assert(snapshot().telemetry.fairSchedulingVersion==1)
''')

    def test_pause_closed_ah_unknown_and_transaction_block_all_actions(self):
        for change in ["S.running=false", "S.ah=false", "DB.unknown=true", "DB.transaction={kind='buy'}"]:
            self.check_lua("selloutStart(); emptyAfter({soldRow(7,59,5)}); " + change + r'''
planAction(); assert(not S.pending and not S.send and soldOutReady(3371))
''')

    def test_hot_update_removes_evidence_for_deleted_rule_and_cursor_stays_legal(self):
        self.check_lua(r'''
selloutStart(); emptyAfter({soldRow(7,59,5)}); DB.scheduleAfter=3371
S.running=false
C_Item = {GetItemInfo=function() return "fixture",nil,nil,nil,nil,nil,nil,20 end}
command("WAA1|cfg|CONFIG|180|1000|3372,10,1,2,0,0,0,20,0,0,1,1,0,0,0,0,0,0,0",true,true)
assert(S.error=="" and not DB.strategySales["3371"])
assert(DB.config.rules[1].itemId==3372)
''')

    def test_reload_preserves_cursor_and_unconsumed_evidence_without_starting(self):
        recovery.RandomRecoveryLuaTests().check_reload(HELPERS + r'''
selloutStart(); emptyAfter({soldRow(7,59,5)}); beginRun(); DB.scheduleAfter=3371
''', HELPERS + r'''
assert(DB.scheduleAfter==3371 and soldOutReady(3371) and not S.running and not S.send)
assert(DB.strategyPostCycle["3371"]==DB.scanCycle.id)
''')

    def test_overflow_and_corrupt_evidence_fail_closed_without_growth(self):
        self.check_lua(r'''
selloutStart(); DB.strategySales["3371"].rows["7"].qty="bad"
emptyAfter({soldRow(7,59,5)}); assert(not soldOutReady(3371))
local rows={}; for n=1,1000 do rows[n]=soldRow(n,59,1) end
owned(rows); assert(refreshOwnedCache()); assert(DB.strategySales["3371"])
rows[1001]=soldRow(1001,59,1)
assert(refreshOwnedCache()); assert(next(DB.strategySales)==nil)
''')


if __name__ == "__main__":
    unittest.main()
