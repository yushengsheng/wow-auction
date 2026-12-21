"""Retained pause through the actual inert Lua addon and SavedVariables reload."""
import unittest

import tests.test_market_lua as base
from tests.test_buy_stages_lua import FIXTURE
from tests.test_fair_scheduling import HELPERS
import tests.test_random_recovery_lua as recovery


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class PauseLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(HELPERS + FIXTURE + body)

    def test_auction_visibility_changes_preserve_complete_stop_receipt(self):
        self.check_lua(r'''
local initial,initialClock,initialCalls=startStages()
setAuctionHouseVisible(false,true)
assert(S.running and S.phase=="wait" and not S.automationStopped)
for _,operation in ipairs({"HOLDALL","STOP"}) do
    local r,clock,calls=startStages()
    local run=DB.run
    command("WAA1|visibility-stop|"..operation,true,true)
    local searches=0
    AH.SendSearchQuery=function() searches=searches+1 end
    for _,visible in ipairs({false,true,false}) do
        setAuctionHouseVisible(visible,true)
        local value=snapshot()
        assert(value.phase=="idle",operation..": auction visibility invalidated stop receipt")
        assert(value.ack=="visibility-stop" and value.automationStopped and not value.running)
        assert(not S.op and not S.send and not S.scanActive and searches==0 and calls.buys==0)
        assert(DB.run==run and run.runPaused==(operation=="HOLDALL"))
    end
end
''')

    def test_global_pause_without_run_cancels_scans_pages_and_retries_and_never_creates_run(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
DB.run=nil
local searches=0
AH.SendSearchQuery=function() searches=searches+1 end
S.readResume=true
S.metadataRequest={id=3371,deadline=10000}; S.intervalUntil=10000
S.send={kind="market", itemId=3371}
S.scanActive=true
command("WAA1|global-pause|HOLDALL",true,true)
assert(S.ack=="global-pause" and not DB.run and S.automationStopped)
assert(not S.running and not S.op and not S.send and not S.scanActive and not S.verify)
assert(not S.readResume and not S.metadataRequest and not S.intervalUntil)
for i=1,5 do
  onEvent("COMMODITY_PRICE_UPDATED",8,8)
  onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",3371)
  onEvent("OWNED_AUCTIONS_UPDATED")
  clock.now=clock.now+100; tick()
end
setAuctionHouseVisible(false); setAuctionHouseVisible(true)
assert(searches==0 and calls.buys==0 and not S.running and not S.send and not S.op and not DB.run)
local value=snapshot()
assert(value.telemetry.universalPauseVersion==1 and value.automationStopped and not value.runActive and not value.runPaused)
''')

    def test_global_pause_preserves_existing_run_and_never_revives_ended_run(self):
        self.check_lua(r'''
local r,clock=startStages()
counter(3371).bought,DB.spent,DB.buyCount=10,80,10
ensureScanCycle(false)
local run,cycle=DB.run,DB.scanCycle
DB.strategyPostCycle["3371"]=cycle.id
command("WAA1|pause-existing|HOLDALL",true,true)
assert(DB.run==run and DB.scanCycle==cycle and run.runPaused and run.runningIntent)
assert(runBought(3371)==10 and runSpent()==80 and DB.strategyPostCycle["3371"]==cycle.id)
local remaining=run.pauseRemaining
clock.now=clock.now+400
command("WAA1|pause-again|HOLDALL",true,true)
assert(run.pauseRemaining==remaining and not S.running)
command("WAA1|continue-existing|RESUME|"..run.id,true,true)
assert(S.running and not run.runPaused and DB.run==run)
command("WAA1|end-existing|STOP",true,true)
command("WAA1|pause-ended|HOLDALL",true,true)
assert(S.ack=="pause-ended" and not run.runPaused and not run.runningIntent and not S.running and S.automationStopped)
command("WAA1|continue-ended|RESUME|"..run.id,true,true)
assert(S.ack=="pause-ended" and not S.running)
''')

    def test_hold_preserves_stage_budget_cycle_and_strategy_while_stopping_every_job(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
counter(3371).bought,DB.spent,DB.buyCount=10,80,10
ensureScanCycle(false)
local run,cycle=DB.run,DB.scanCycle
local originalDue=cycle.nextDue
DB.strategyPostCycle["3371"]=cycle.id
DB.scheduleAfter=3371
clearPending()
planAction(); assert(S.pending.buyStage==2 and S.pending.qty==1)
arm(); executeAction(); assert(S.op.kind=="quote")
local id=S.op.intent.actionId
local searches=0
AH.SendSearchQuery=function() searches=searches+1 end
S.readResume=true
S.metadataRequest={id=3371,deadline=10000}; S.intervalUntil=10000
command("WAA1|hold|HOLD|"..run.id,true,true)
assert(S.ack=="hold" and DB.run==run and run.runningIntent and run.runPaused)
assert(DB.scanCycle==cycle and DB.strategyPostCycle["3371"]==cycle.id and DB.scheduleAfter==3371)
assert(not S.running and S.automationStopped and S.nextScan==0 and S.phase=="idle")
assert(not S.op and not S.send and not S.scanActive and not S.verify)
assert(not S.readResume and not S.metadataRequest and not S.intervalUntil)
assert(S.lastResult.actionId==id and S.lastResult.status=="not_sent")
for i=1,5 do
  onEvent("COMMODITY_PRICE_UPDATED",8,8)
  onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",3371)
  onEvent("OWNED_AUCTIONS_UPDATED")
  clock.now=clock.now+100; tick()
end
setAuctionHouseVisible(false); setAuctionHouseVisible(true)
assert(searches==0 and calls.buys==0 and not S.op and not S.send and not S.running)
local remaining=run.pauseRemaining
command("WAA1|hold-again|HOLD|"..run.id,true,true)
assert(run.pauseRemaining==remaining and DB.scanCycle==cycle)
assert(runBought(3371)==10 and runSpent()==80 and DB.buyCount==10)
command("WAA1|scan-paused|SCAN",true,true)
assert(S.ack=="hold-again" and S.error~="" and not S.send and not S.scanActive)
command("WAA1|continue|RESUME|"..run.id,true,true)
AH.GetCommoditySearchResultInfo=function() return row(8,100,3) end
finishReads(clock)
assert(S.running and not run.runPaused and DB.run==run and DB.scanCycle==cycle)
assert(clock.now<605 and S.currentItem==3371)
assert(DB.strategyPostCycle["3371"]==cycle.id)
assert(S.pending.buyStage==2 and S.pending.qty==1 and runBought(3371)==10 and runSpent()==80)
local value=snapshot()
assert(value.telemetry.pauseResumeVersion==1 and not value.runPaused and value.runActive)
''')

    def test_hold_reload_stays_paused_and_explicit_continue_keeps_stage(self):
        recovery.RandomRecoveryLuaTests().check_reload(HELPERS + FIXTURE + r'''
local r,clock=startStages()
counter(3371).bought,DB.spent,DB.buyCount=10,80,10
ensureScanCycle(false)
DB.run.cursorItemId=3371
command("WAA1|hold|HOLD|"..DB.run.id,true,true)
assert(DB.run.runPaused and DB.run.pauseRemaining==nil and DB.run.cursorItemId==3371)
''', HELPERS + FIXTURE + r'''
assert(DB.run.runPaused and DB.run.runningIntent and not S.running and S.automationStopped)
local runId=DB.run.id
local clock=verificationClock()
owned({}); stock(200)
GetServerTime=function() return 900+clock.now end
AH.MakeItemKey=function(id) return {itemID=id} end
AH.SendSearchQuery=function() end
AH.HasFullCommoditySearchResults=function() return true end
AH.GetNumCommoditySearchResults=function() return 1 end
AH.GetCommoditySearchResultInfo=function() return row(8,100,3) end
setAuctionHouseVisible(true); clock.now=clock.now+600; tick()
assert(not S.running and not S.send and not S.op)
assert(DB.run.pauseRemaining==nil and DB.run.cursorItemId==3371)
local cycle=DB.scanCycle
command("WAA1|hold-after-reload|HOLD|"..runId,true,true)
assert(DB.run.pauseRemaining==nil and DB.scanCycle==cycle and DB.run.cursorItemId==3371)
local stage,index,remaining=currentBuyStage(DB.config.rules[1])
assert(index==2 and remaining==1 and runBought(3371)==10 and runSpent()==80)
command("WAA1|continue-after-reload|RESUME|"..runId,true,true)
finishReads(clock)
assert(DB.run.id==runId and not DB.run.runPaused and S.running)
assert(DB.scanCycle==cycle and S.currentItem==3371 and clock.now<705)
assert(S.pending.buyStage==2 and S.pending.qty==1)
''')

    def test_hold_submitted_buy_archives_unconfirmed_without_changing_stage(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
counter(3371).bought,DB.spent,DB.buyCount=10,80,10
clearPending()
planAction(); arm(); executeAction(); onEvent("COMMODITY_PRICE_UPDATED",8,8)
arm(); executeAction()
assert(DB.transaction and calls.buys==1)
command("WAA1|hold-in-flight|HOLD|"..DB.run.id,true,true)
assert(DB.run.runPaused and DB.transaction and S.draining and not S.running)
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371)
assert(DB.transaction and runBought(3371)==10)
clock.now=DB.transaction.confirmUntil; tick()
assert(not DB.transaction and not S.draining and not DB.unknown and S.phase=="idle")
assert(runBought(3371)==10 and runSpent()==80 and DB.buyCount==10)
assert(DB.failureArchive[#DB.failureArchive].status=="unconfirmed")
assert(#DB.anomalies==1 and DB.anomalies[1].itemId==3371 and DB.anomalies[1].total==8)
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371)
assert(runBought(3371)==10 and runSpent()==80 and not S.running)
''')

    def test_stop_ends_retained_run_and_start_restarts_stage(self):
        self.check_lua(r'''
local r,clock=startStages()
counter(3371).bought,DB.spent,DB.buyCount=10,80,10
local oldRun=DB.run.id
command("WAA1|hold|HOLD|"..oldRun,true,true)
command("WAA1|end|STOP",true,true)
assert(not DB.run.runPaused and not DB.run.runningIntent)
command("WAA1|late-continue|RESUME|"..oldRun,true,true)
assert(S.ack=="end" and not S.running)
command("WAA1|new-start|START",true,true)
assert(DB.run.id~=oldRun and not DB.run.runPaused and DB.run.runningIntent)
local stage,index,remaining=currentBuyStage(r)
assert(index==1 and remaining==5 and runBought(3371)==0 and runSpent()==0)
assert(DB.spent==80 and DB.buyCount==10 and counter(3371).bought==10)
''')


if __name__ == "__main__":
    unittest.main()
