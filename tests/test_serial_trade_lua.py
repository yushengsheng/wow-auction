"""Execute serial trading against inert WoW APIs in the actual Lua 5.1 addon."""
import unittest

from tests import test_market_lua as base
from tests import test_random_recovery_lua as recovery
from tests.test_fair_scheduling import HELPERS


FIXTURE = HELPERS + r'''
local function serial(rules)
    local clock = multi(rules)
    clock.money, clock.searches, clock.buys, clock.posts = 1000000, {}, 0, 0
    GetMoney = function() return clock.money end
    GetCurrentKeyBoardFocus = function() return nil end
    AH.SendSearchQuery = function(key) clock.searches[#clock.searches+1] = key.itemID end
    AH.ConfirmCommoditiesPurchase = function() clock.buys = clock.buys + 1 end
    AH.GetItemCommodityStatus = function() return 1 end
    AH.CalculateCommodityDeposit = function() return 7 end
    AH.PostCommodity = function() clock.posts = clock.posts + 1 end
    Enum.ItemCommodityStatus = {Commodity=1}
    return clock
end
local function reads(clock)
    for _=1,40 do
        if not S.op and not S.send then return end
        clock.now = clock.now + .05
        tick()
        if S.op and S.op.kind == "owned" then onEvent("OWNED_AUCTIONS_UPDATED")
        elseif S.op and S.op.kind == "search" then onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",S.op.id)
        else assert(not S.op,"unexpected submitted action") end
    end
    error("read loop exceeded bound")
end
local function beginSerial(clock)
    startScan(); reads(clock)
end
local function buy(clock)
    assert(S.pending and S.pending.kind == "buy")
    arm(); executeAction()
    local p = assert(S.op).intent
    onEvent("COMMODITY_PRICE_UPDATED",10,p.qty*10)
    assert(S.pending and S.pending.kind == "confirm")
    arm(); executeAction()
    assert(DB.transaction and DB.transaction.kind == "buy")
    return DB.transaction
end
local function paid(clock, total)
    clock.money = clock.money - total
    onEvent("PLAYER_MONEY")
end
local function advance(clock)
    local deadline = assert(S.intervalUntil)
    clock.now = deadline - .01; tick()
    assert(S.intervalUntil == deadline)
    clock.now = deadline; tick(); reads(clock)
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class SerialTradeLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(FIXTURE + body)

    def test_one_item_read_trade_confirm_interval_then_next_and_wrap(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,buyCap=50,sellEnabled=false}),rule({itemId=3372,buyMax=10,buyCap=50,sellEnabled=false})})
beginSerial(clock)
assert(#clock.searches==1 and clock.searches[1]==3371 and S.pending.itemId==3371)
local tx=buy(clock)
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371)
assert(DB.transaction==tx and runBought(3371)==0 and #clock.searches==1)
paid(clock,tx.total)
assert(not DB.transaction and runBought(3371)==1 and S.phase=="interval")
assert(S.intervalUntil-clock.now>=1 and S.intervalUntil-clock.now<=3)
advance(clock)
assert(#clock.searches==2 and S.pending.itemId==3372)
tx=buy(clock); paid(clock,tx.total); advance(clock)
assert(#clock.searches==3 and clock.searches[3]==3371 and S.pending.itemId==3371)
assert(clock.now<115 and runBought(3372)==1)
''')

    def test_custom_random_interval_uses_saved_range_after_confirm_before_next_item(self):
        self.check_lua(r'''
DB.config = assert(parseConfig(split("WAA1|custom|CONFIG|150|1000000||210|4|8", "|")))
local clock=serial({rule({buyMax=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
local draws=0
math.random=function(low,high)
    if low==150 and high==210 then return 150 end
    assert(low==4 and high==8); draws=draws+1; return 6
end
beginSerial(clock); local tx=buy(clock)
clock.now=clock.now+2; tick()
assert(DB.transaction==tx and not S.intervalUntil and draws==0 and #clock.searches==1)
paid(clock,tx.total)
assert(S.phase=="interval" and S.intervalUntil-clock.now==6 and draws==1)
assert(S.notify:find("6秒") and snapshot().telemetry.itemIntervalVersion==1)
advance(clock)
assert(#clock.searches==2 and S.pending.itemId==3372)
tx=buy(clock); paid(clock,tx.total); advance(clock)
assert(#clock.searches==3 and S.pending.itemId==3371 and draws==2)
''')

    def test_equal_item_interval_is_fixed_and_independent_from_jump(self):
        self.check_lua(r'''
DB.config = assert(parseConfig(split("WAA1|fixed|CONFIG|150|1000000||210|5|5", "|")))
local clock=serial({rule({buyMax=10,sellEnabled=false})})
math.random=function(low,high)
    assert(low==150 and high==210, "fixed item interval must not draw random value")
    return 150
end
beginSerial(clock); local tx=buy(clock); paid(clock,tx.total)
assert(S.intervalUntil-clock.now==5 and DB.config.interval==nil and DB.config.interval_max==nil)
command("WAA1|pause-custom|PAUSE",true,true)
assert(not S.running and not S.intervalUntil)
''')

    def test_custom_interval_applies_via_config_and_invalid_update_keeps_old_settings(self):
        self.check_lua(r'''
S.running=false
command("WAA1|custom-range|CONFIG|150|1000000||210|4|8",true,true)
assert(S.configAck=="custom-range" and DB.config.item_interval_min==4 and DB.config.item_interval_max==8)
local previous=DB.config
command("WAA1|invalid-range|CONFIG|150|1000000||210|8|4",true,true)
assert(DB.config==previous and S.error~="" and S.configAck=="custom-range")
S.error=""
command("WAA1|default-range|CONFIG|150|1000000||210",true,true)
assert(S.configAck=="default-range" and DB.config.item_interval_min==1 and DB.config.item_interval_max==3)
''')

    def test_buy_exact_wallet_delta_without_server_receipt_is_idempotent(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local tx=buy(clock)
clock.money=clock.money-tx.total-1; onEvent("PLAYER_MONEY")
assert(DB.transaction==tx and DB.spent==0)
clock.money=tx.moneyBefore-tx.total; onEvent("PLAYER_MONEY")
assert(not DB.transaction and DB.spent==tx.total and DB.buyCount==tx.qty)
onEvent("PLAYER_MONEY"); onEvent("COMMODITY_PURCHASE_SUCCEEDED",tx.itemId)
assert(DB.spent==tx.total and DB.buyCount==tx.qty and #DB.receipts==1)
''')

    def test_unconfirmed_buy_persists_exception_without_reserving_or_blocking(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,buyCap=50,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
beginSerial(clock); local tx=buy(clock)
onEvent("COMMODITY_PURCHASE_FAILED",3371)
assert(DB.transaction==tx)
clock.now=tx.confirmUntil; tick()
assert(not DB.transaction and not DB.unknown and #DB.anomalies==1)
local value=DB.anomalies[1]
assert(value.actionId==tx.actionId and value.status=="pending" and value.reason~="" and value.runId==DB.run.id)
assert(runSpent()==0 and runBought(3371)==0 and committedSpent()==0)
local snap=snapshot()
assert(snap.reservedSpent==0 and snap.reservedBuyCount==0 and #snap.anomalies==1)
advance(clock); assert(S.pending.itemId==3372)
local nextTx=buy(clock); paid(clock,nextTx.total); advance(clock)
assert(S.pending.itemId==3371 and #DB.anomalies==1)
''')

    def test_sell_bag_confirmation_preserves_unknown_deposit_and_ignores_fast_receipt(self):
        self.check_lua(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); beginSerial(clock)
assert(S.pending.kind=="sell")
arm(); executeAction(); local tx=assert(DB.transaction)
assert(tx.bagBefore==200 and tx.moneyBefore==1000000 and tx.depositCopper==7)
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123)
assert(DB.transaction==tx and counter(3371).sold==0)
stock(199); onEvent("BAG_UPDATE_DELAYED")
assert(not DB.transaction and counter(3371).sold==1)
assert(DB.receipts[1].depositStatus=="unknown" and DB.receipts[1].depositCopper==nil)
paid(clock,7)
assert(not DB.transaction and counter(3371).sold==1 and #DB.receipts==1)
assert(S.lastPost.safe and S.lastPost.auctions[1].auctionId==123)
''')

    def test_sell_money_before_bag_and_zero_deposit_both_confirm_correctly(self):
        self.check_lua(r'''
for _,deposit in ipairs({0,7}) do
    local clock=serial({rule({buyEnabled=false,filterEnabled=false})})
    AH.CalculateCommodityDeposit=function() return deposit end
    beginSerial(clock); arm(); executeAction(); local tx=assert(DB.transaction)
    paid(clock,deposit)
    if deposit==0 then assert(DB.transaction==tx) else assert(not DB.transaction and counter(3371).sold==1) end
    stock(199); onEvent("BAG_UPDATE_DELAYED")
    assert(not DB.transaction and counter(3371).sold==1)
    DB.counts, DB.spent, DB.buyCount = {},0,0
    S.pending,S.intervalUntil,S.currentItem,S.scanRules=nil,nil,nil,nil
    DB.run=nil
end
''')

    def test_shared_best_ask_buy_and_floor_sell_choose_only_buy_then_later_can_sell(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,buyCap=50,sellMin=20,sellMode="floor",filterEnabled=true}),
    rule({itemId=3372,buyEnabled=false,sellEnabled=false})})
local rows={row(10,1,1),row(20,100,3)}
AH.GetNumCommoditySearchResults=function() return #rows end
AH.GetCommoditySearchResultInfo=function(_,index) return rows[index] end
beginSerial(clock)
assert(item(3371).rawPrice==10 and item(3371).price==10)
assert(S.pending.kind=="buy" and S.pending.qty==1 and #clock.searches==1)
local tx=buy(clock); paid(clock,tx.total); reads(clock)
assert(not S.pending and not S.op and not S.send and S.phase=="interval")
assert(clock.buys==1 and clock.posts==0 and #clock.searches==1 and runBought(3371)==1)
rows={row(20,100,3)}
advance(clock)
assert(clock.searches[2]==3372 and S.phase=="interval")
advance(clock)
assert(#clock.searches==3 and clock.searches[3]==3371 and S.pending.kind=="sell")
arm(); executeAction(); tx=assert(DB.transaction)
stock(199); paid(clock,tx.depositCopper)
assert(S.phase=="interval" and clock.posts==1 and clock.buys==1 and #clock.searches==3)
''')

    def test_pause_submitted_buy_drains_then_resume_same_item_without_rebuy(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,buyCap=50,filterEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
beginSerial(clock); local tx=buy(clock); local run=DB.run.id
command("WAA1|pause1|HOLDALL",true,true)
assert(S.ack=="pause1" and not S.running and DB.transaction==tx and snapshot().execution.draining)
executeAction(); assert(clock.buys==1)
paid(clock,tx.total)
assert(not S.draining and S.phase=="idle" and snapshot().execution.stage=="paused" and S.currentItem==3371 and DB.run.id==run)
command("WAA1|resume1|RESUME|"..run,true,true); reads(clock)
assert(not S.pending and S.phase=="interval" and #clock.searches==1 and clock.buys==1 and clock.posts==0)
advance(clock)
assert(S.pending.itemId==3372 and #clock.searches==2 and runBought(3371)==1)
''')

    def test_no_action_uses_one_search_and_waits_before_next_item(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=5,sellMin=20,sellMode="floor",filterEnabled=false}),
    rule({itemId=3372,buyMax=10,sellEnabled=false})})
beginSerial(clock)
assert(S.phase=="interval" and not S.pending and #clock.searches==1)
assert(clock.buys==0 and clock.posts==0)
advance(clock)
assert(S.pending.itemId==3372 and #clock.searches==2)
''')

    def test_confirmed_direction_survives_real_addon_reload_without_current_item_requery(self):
        for direction in ("buy", "sell"):
            with self.subTest(direction=direction):
                before = FIXTURE + r'''
RELOAD_CLOCK=serial({rule({buyMax=10,filterEnabled=false}),
    rule({itemId=3372,buyMax=10,sellEnabled=false})})
local clock=RELOAD_CLOCK
'''
                if direction == "buy":
                    before += r'''
beginSerial(clock); local tx=buy(clock); paid(clock,tx.total)
assert(DB.run.cursorBought and not DB.run.cursorSold)
'''
                else:
                    before += r'''
AH.GetCommoditySearchResultInfo=function() return row(20,100,3) end
beginSerial(clock); arm(); executeAction(); local tx=assert(DB.transaction)
stock(199); paid(clock,tx.depositCopper)
AH.GetCommoditySearchResultInfo=function() return row(10,100,3) end
assert(DB.run.cursorSold and not DB.run.cursorBought)
'''
                before += 'RELOAD_RUN=DB.run.id; RELOAD_AH=AH\n'
                after = FIXTURE + r'''
for key,value in pairs(RELOAD_AH) do AH[key]=value end
GetTime=function() return RELOAD_CLOCK.now end
GetServerTime=function() return math.floor(900+RELOAD_CLOCK.now) end
GetMoney=function() return RELOAD_CLOCK.money end
S.ah=true
command("WAA1|resume-reloaded-choice|RESUME|"..RELOAD_RUN,true,true); reads(RELOAD_CLOCK)
assert(not S.pending and S.phase=="interval" and #RELOAD_CLOCK.searches==1)
assert(DB.run.id==RELOAD_RUN and #DB.receipts==1)
advance(RELOAD_CLOCK)
assert(S.pending.itemId==3372 and #RELOAD_CLOCK.searches==2)
'''
                recovery.RandomRecoveryLuaTests().check_reload(before, after)

    def test_pause_submitted_sell_drains_then_resume_cannot_reverse_into_buy(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=5,sellMin=10,sellMode="floor",filterEnabled=false}),
    rule({itemId=3372,buyMax=10,sellEnabled=false})})
beginSerial(clock); assert(S.pending.kind=="sell")
arm(); executeAction(); local tx=assert(DB.transaction); local run=DB.run.id
command("WAA1|pause-sell|HOLDALL",true,true)
stock(199); paid(clock,tx.depositCopper)
assert(not DB.transaction and DB.run.cursorSold and S.stopMode=="pause")
AH.GetCommoditySearchResultInfo=function() return row(5,100,3) end
command("WAA1|resume-sell|RESUME|"..run,true,true); reads(clock)
assert(not S.pending and S.phase=="interval" and #clock.searches==1)
assert(clock.posts==1 and clock.buys==0)
advance(clock)
assert(S.pending.itemId==3372 and #clock.searches==2)
''')

    def test_confirmed_buy_auction_reopen_keeps_interval_and_does_not_requery(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,filterEnabled=false}),
    rule({itemId=3372,buyMax=10,sellEnabled=false})})
beginSerial(clock); local tx=buy(clock); paid(clock,tx.total)
local deadline=assert(S.intervalUntil)
setAuctionHouseVisible(false); setAuctionHouseVisible(true); reads(clock)
assert(#clock.searches==1 and clock.posts==0 and not S.pending)
assert(S.intervalUntil==deadline and S.phase=="interval")
advance(clock)
assert(#clock.searches==2 and S.pending.itemId==3372 and S.ownedComplete)
''')

    def test_market_release_consumes_recheck_and_advances_without_requerying_completed_item(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,filterEnabled=false}),
    rule({itemId=3372,buyMax=10,sellEnabled=false})})
beginSerial(clock); local tx=buy(clock); paid(clock,tx.total)
local deadline=assert(S.intervalUntil)
S.restoreMarketReads()
assert(S.readResume and S.marketRecheck and not S.ownedComplete)
clock.now=clock.now+.01; tick(); reads(clock)
assert(not S.marketRecheck and not S.readResume and S.intervalUntil==deadline)
assert(#clock.searches==1 and clock.posts==0)
advance(clock)
assert(S.pending and S.pending.itemId==3372 and #clock.searches==2 and S.ownedComplete)
''')

    def test_stop_submitted_order_waits_for_timeout_then_new_run_starts_first(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
beginSerial(clock); local tx=buy(clock)
command("WAA1|stop1|STOP",true,true)
assert(S.draining and S.stopMode=="stop" and DB.transaction==tx)
clock.now=tx.confirmUntil; tick()
assert(not S.draining and not DB.transaction and #DB.anomalies==1 and not S.currentItem and DB.run.runningIntent==false)
command("WAA1|start2|START",true,true); reads(clock)
assert(S.pending.itemId==3371 and S.stopMode==nil and runSpent()==0)
''')

    def test_pause_unsubmitted_quote_cancels_and_never_submits(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
beginSerial(clock); arm(); executeAction(); assert(S.op.kind=="quote")
local cancelled=0; AH.CancelCommoditiesPurchase=function() cancelled=cancelled+1 end
command("WAA1|pause2|HOLDALL",true,true)
onEvent("COMMODITY_PRICE_UPDATED",10,10); executeAction(); tick()
assert(cancelled==1 and not S.pending and not DB.transaction and not S.draining and clock.buys==0)
assert(DB.run.cursorItemId==3371 and S.phase=="idle" and snapshot().execution.stage=="paused")
''')

    def test_config_locked_during_running_and_drain(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local config=DB.config
command("WAA1|edit1|CONFIG|180|0|",true,true)
assert(DB.config==config and S.ack~="edit1")
local tx=buy(clock); command("WAA1|pause3|HOLDALL",true,true)
command("WAA1|edit2|CONFIG|180|0|",true,true)
assert(DB.config==config and S.ack~="edit2")
assert(snapshot().telemetry.hotConfigVersion==0)
''')

    def test_anomaly_resolution_success_failure_and_duplicates_are_safe(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
beginSerial(clock); local tx=buy(clock); clock.now=tx.confirmUntil; tick(); advance(clock)
local active=buy(clock)
command("WAA1|resolve1|RESOLVEANOMALY|"..tx.sourceSession.."|"..tx.actionId.."|success",true,true)
assert(DB.transaction==active and #DB.anomalies==0 and runBought(3371)==1 and runSpent()==tx.total)
command("WAA1|resolve2|RESOLVEANOMALY|"..tx.sourceSession.."|"..tx.actionId.."|success",true,true)
assert(runBought(3371)==1 and DB.transaction==active)
clock.now=active.confirmUntil; tick()
command("WAA1|resolve3|RESOLVEANOMALY|"..active.sourceSession.."|"..active.actionId.."|failure",true,true)
assert(#DB.anomalies==0 and runBought(3372)==0 and runSpent()==tx.total)
''')

    def test_manual_queries_do_not_pause_and_last_full_quote_survives_read_failure(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local id=S.pending.actionId
AH.SendSearchQuery({itemID=3372})
assert(S.pending.actionId==id and not snapshot().manualBusy)
clearPending(); startTargetScan(3371); reads(clock)
local it=item(3371); assert(it.complete and it.price==10)
clearPending(); startTargetScan(3371)
AH.GetCommoditySearchResultInfo=function() return nil end
reads(clock)
assert(it.complete and it.price==10 and S.phase=="interval")
''')

    def test_api_error_after_submit_waits_for_actual_delta_instead_of_retry(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
AH.ConfirmCommoditiesPurchase=function() clock.buys=clock.buys+1; error("fixture failure") end
local tx=buy(clock)
onEvent("UI_ERROR_MESSAGE",123)
assert(DB.transaction==tx and clock.buys==1 and not DB.anomalies)
paid(clock,tx.total)
assert(not DB.transaction and runBought(3371)==1 and clock.buys==1)
''')

    def test_ah_close_keeps_submitted_order_until_confirmed(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local tx=buy(clock); setAuctionHouseVisible(false)
assert(DB.transaction==tx and not DB.anomalies)
paid(clock,tx.total)
assert(not DB.transaction and runBought(3371)==1 and not DB.anomalies)
assert(snapshot().execution.stage=="wait_ah")
''')

    def test_execution_snapshot_and_persisted_action_numbers(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
beginSerial(clock)
local snap=snapshot()
assert(snap.execution.itemId==3371 and snap.execution.stage=="buy")
assert(snap.execution.states["3371"]=="waiting" and snap.execution.states["3372"]=="queued")
assert(snap.telemetry.serialTradeVersion==1 and snap.telemetry.deltaConfirmVersion==1 and snap.telemetry.stopDrainVersion==1)
local old=tonumber(S.pending.actionId); clearPending(); S.actionSeq=0
setPending({kind="buy",itemId=3371,qty=1})
assert(tonumber(S.pending.actionId)>old and DB.actionNumber==tonumber(S.pending.actionId))
''')

    def test_metadata_wait_is_bounded_and_never_searches_unready_item(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
AH.GetItemKeyInfo=function(key) if key.itemID==3372 then return {} end end
beginSerial(clock)
assert(#clock.searches==0 and S.metadataRequest.id==3371)
clock.now=S.metadataRequest.deadline; tick()
assert(not S.metadataRequest and S.phase=="interval" and #clock.searches==0)
advance(clock)
assert(S.pending.itemId==3372 and clock.searches[1]==3372)
''')

    def test_all_disabled_rules_do_not_recurse_or_issue_queries(self):
        self.check_lua(r'''
local clock=serial({rule({enabled=false})}); beginSerial(clock)
assert(#clock.searches==0 and S.phase=="idle" and not S.currentItem)
for _=1,20 do clock.now=clock.now+.2; tick() end
assert(#clock.searches==0 and S.running)
''')

    def test_anomalies_page_all_records_during_running_and_reset_invalid_offset(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local pending=S.pending
DB.anomalies={}
for i=1,1005 do DB.anomalies[i]={sourceSession="fixture",actionId=tostring(i),itemId=3371,itemName="fixture",
 kind="buy",qty=1,price=10,total=10,depositCopper=0,at=1000,runId=DB.run.id,reason="fixture",status="pending"} end
local first=snapshot()
assert(#first.anomalies==1000 and first.anomalyOffset==0 and first.anomalyNextOffset==1000 and first.anomalyHasMore)
command("WAA1|page1|ANOMALYPAGE|1000",true,true)
local last=snapshot()
assert(S.pending==pending and S.running and #last.anomalies==5 and last.anomalyNextOffset==1005 and not last.anomalyHasMore)
assert(last.anomalies[1].actionId=="1001" and #DB.anomalies==1005)
command("WAA1|page2|ANOMALYPAGE|999999",true,true)
assert(snapshot().anomalyOffset==0 and #DB.anomalies==1005)
''')

    def test_large_inventory_is_deferred_without_stopping_trade_telemetry(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
S.inventory={snapshot=function() return {items=arr({{name=string.rep("x",900001)}})} end}
publishTelemetry()
local envelope=assert(_G.WAA_TelemetryEnvelope)
assert(#envelope<900500 and envelope:find('"inventoryDeferred":true',1,true))
assert(envelope:find('"execution":',1,true) and envelope:find('"itemId":3371',1,true))
''')

    def test_confirming_old_run_anomaly_preserves_current_run_budget_and_quantities(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local tx=buy(clock); clock.now=tx.confirmUntil; tick()
command("WAA1|stopOld|STOP",true,true)
command("WAA1|newRun|START",true,true); reads(clock)
assert(DB.run.id~=tx.runId and runSpent()==0 and runBought(3371)==0)
command("WAA1|resolveOld|RESOLVEANOMALY|"..tx.sourceSession.."|"..tx.actionId.."|success",true,true)
assert(DB.spent==tx.total and counter(3371).bought==tx.qty and runSpent()==0 and runBought(3371)==0)
''')

    def test_same_action_number_in_two_sessions_resolves_only_exact_identity(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
DB.anomalies={}
for _,source in ipairs({"before-reload","after-reload"}) do
 DB.anomalies[#DB.anomalies+1]={sourceSession=source,actionId="77",kind="buy",itemId=3371,itemName="fixture",
 qty=1,price=10,total=10,depositCopper=0,at=1000,runId=DB.run.id,reason="fixture",status="pending"}
end
command("WAA1|exact1|RESOLVEANOMALY|before-reload|77|success",true,true)
assert(#DB.anomalies==1 and DB.anomalies[1].sourceSession=="after-reload" and counter(3371).bought==1)
assert(snapshot().anomalyResolution.sourceSession=="before-reload" and snapshot().anomalyResolution.status=="success")
command("WAA1|exact2|RESOLVEANOMALY|before-reload|77|success",true,true)
assert(#DB.anomalies==1 and counter(3371).bought==1)
command("WAA1|exact3|RESOLVEANOMALY|after-reload|77|failure",true,true)
assert(#DB.anomalies==0 and counter(3371).bought==1 and snapshot().anomalyResolution.status=="failure")
''')

    def test_owned_change_during_quote_cannot_submit_from_preserved_old_market(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
arm(); executeAction(); assert(S.op.kind=="quote")
owned({ownRow(77,10,1)}); onEvent("OWNED_AUCTIONS_UPDATED")
assert(item(3371).complete and item(3371).price==10)
onEvent("COMMODITY_PRICE_UPDATED",10,10)
assert(not S.pending and not DB.transaction and clock.buys==0)
''')

    def test_late_old_sell_id_cannot_become_current_cancellation_whitelist(self):
        self.check_lua(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); beginSerial(clock)
arm(); executeAction(); local first=assert(DB.transaction)
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123)
clock.now=first.confirmUntil; tick()
assert(DB.unconfirmedSellAuctionIds["123"]==3371 and #DB.anomalies==1)
advance(clock); arm(); executeAction(); local current=assert(DB.transaction)
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123)
assert(not current.createdAuctionId)
stock(199); paid(clock,current.depositCopper)
assert(not DB.transaction and counter(3371).sold==1 and not S.lastPost)
''')

    def test_exact_new_listing_can_be_cancelled_safely_during_serial_interval(self):
        self.check_lua(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); beginSerial(clock)
arm(); executeAction(); local tx=DB.transaction
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123)
owned({ownRow(123,10,1)}); onEvent("OWNED_AUCTIONS_UPDATED")
stock(199); paid(clock,tx.depositCopper)
assert(S.phase=="interval" and S.lastPost.safe)
local cancels=0
AH.GetCancelCost=function() return 0 end
AH.CancelAuction=function(id) assert(id==123); cancels=cancels+1; owned({}); onEvent("AUCTION_CANCELED") end
command("WAA1|cancel-serial|CANCELNEW|123",true,true); reads(clock)
assert(S.pending and S.pending.kind=="cancel" and S.pending.cancelNew)
arm(); executeAction(); reads(clock)
assert(cancels==1 and not DB.transaction and S.lastPost.cancelled and counter(3371).sold==1)
''')

    def test_unidentified_late_old_sell_id_never_whitelists_next_post(self):
        self.check_lua(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); beginSerial(clock)
arm(); executeAction(); local first=DB.transaction
clock.now=first.confirmUntil; tick(); assert(not first.createdAuctionId)
advance(clock); arm(); executeAction(); local current=DB.transaction
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123)
stock(199); paid(clock,current.depositCopper)
assert(not DB.transaction and counter(3371).sold==1 and not S.lastPost and DB.receipts[1].auctionId==0)
assert(#DB.anomalies==1 and S.running and S.intervalUntil)
command("WAA1|ambiguous-resolve|RESOLVEANOMALY|"..first.sourceSession.."|"..first.actionId.."|success",true,true)
assert(#DB.anomalies==0 and not S.cancelIdentitySafe(3371) and S.running)
''')

    def test_resolved_failed_unknown_sell_keeps_late_identity_out_of_whitelist(self):
        self.check_lua(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); beginSerial(clock)
arm(); executeAction(); local first=DB.transaction
clock.now=first.confirmUntil; tick()
command("WAA1|unknown-failure|RESOLVEANOMALY|"..first.sourceSession.."|"..first.actionId.."|failure",true,true)
assert(#DB.anomalies==0 and not S.cancelIdentitySafe(3371) and counter(3371).sold==0)
advance(clock); arm(); executeAction(); local current=DB.transaction
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123); stock(199); paid(clock,current.depositCopper)
assert(not DB.transaction and counter(3371).sold==1 and not S.lastPost and DB.receipts[1].auctionId==0)
assert(S.running and S.intervalUntil)
''')

    def test_market_capture_release_resumes_current_item_without_erasing_quote(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local it=item(3371); clearPending()
S.restoreMarketReads()
assert(it.complete and it.price==10 and S.readResume)
tick(); reads(clock)
assert(S.pending and S.pending.itemId==3371 and not S.marketRecheck and it.complete)
''')


if __name__ == "__main__":
    unittest.main()
