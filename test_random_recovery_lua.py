"""Random scan cycles, exact-run recovery, and closed-AH behavior in inert Lua."""
import unittest

import test_market_lua as base
from test_manual_query import HOOKS


CLOCK = r'''
local clock = verificationClock()
GetServerTime = function() return 900 + clock.now end
owned({})
C_Item = {GetItemInfo=function() return "fixture",nil,nil,nil,nil,nil,nil,20 end}
AH.MakeItemKey = function(id) return {itemID=id} end
'''

RELOAD = r'''
S.running, S.ah, S.generation = false, false, 0
buildUI = function() end
requestItemNames = function() end
publishTelemetry = function() end
C_Timer = {NewTicker=function() end}
onEvent("ADDON_LOADED",ADDON)
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class RandomRecoveryLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(body)

    def check_reload(self, before, after):
        harness = base.MarketLuaTests()
        state = harness.lua.luaL_newstate()
        self.assertTrue(state)
        try:
            harness.lua.luaL_openlibs(state)
            chunks = [base.PRELUDE + harness.source + base.FIXTURE + before + "\nWoWAuctionAssistDB=DB",
                      base.PRELUDE + harness.source + base.FIXTURE + RELOAD + after]
            for chunk in chunks:
                result = harness.lua.luaL_loadstring(state, chunk.encode("utf-8"))
                if result == 0:
                    result = harness.lua.lua_pcall(state, 0, 0, 0)
                if result:
                    error = harness.lua.lua_tolstring(state, -1, None)
                    self.fail(error.decode("utf-8", "replace") if error else f"Lua error {result}")
        finally:
            harness.lua.lua_close(state)

    def test_fresh_defaults_are_random_150_to_210(self):
        self.check_lua(r'''
WoWAuctionAssistDB = nil
''' + RELOAD + r'''
assert(DB.config.interval == 150 and DB.config.interval_max == 210)
assert(not S.running and not S.send and not DB.run and not DB.scanCycle)
local value = snapshot()
assert(value.telemetry.randomIntervalVersion == 1 and value.telemetry.recoveryVersion == 1)
assert(value.telemetry.rulesVersion == 4 and value.telemetry.uiVersion == UI_VERSION)
''')

    def test_config_appended_max_and_legacy_fixed_interval(self):
        self.check_lua(r'''
local config = assert(parseConfig(split("WAA1|c|CONFIG|150|40||210","|")))
assert(config.interval == 150 and config.interval_max == 210 and config.budget == 40)
config = assert(parseConfig(split("WAA1|c|CONFIG|180|40|","|")))
assert(config.interval == 180 and config.interval_max == 180)
for _, suffix in ipairs({"149","29","86401","abc","","150.5","-1"}) do
    assert(not parseConfig(split("WAA1|c|CONFIG|150|40||"..suffix,"|")))
end
assert(not parseConfig(split("WAA1|c|CONFIG|150|40||210|1","|")))
''')

    def test_fixed_interval_does_not_draw_random_value(self):
        self.check_lua(CLOCK + r'''
DB.config.interval, DB.config.interval_max = 30, 30
math.random = function() error("unexpected random draw") end
startScan()
assert(DB.scanCycle.delay == 30 and DB.scanCycle.nextDue == 1030 and DB.scanCycle.completed)
assert(S.nextScan == 130)
''')

    def test_random_draw_once_and_only_advance_when_due(self):
        self.check_lua(CLOCK + r'''
DB.config.interval, DB.config.interval_max = 150, 210
local draws = 0
math.random = function(low, high) draws=draws+1; assert(low==150 and high==210); return draws==1 and low or high end
startScan(true)
local cycle=DB.scanCycle
assert(draws==1 and cycle.delay==150 and cycle.nextDue==1150)
for _=1,5 do startScan(); startScan(true) end
assert(draws==1 and DB.scanCycle==cycle and S.nextScan==250)
clock.now=249; startScan(true); assert(draws==1)
clock.now=250; startScan(true)
assert(draws==2 and DB.scanCycle.id==cycle.id+1 and DB.scanCycle.delay==210 and DB.scanCycle.nextDue==1360)
''')

    def test_config_scan_and_reopen_keep_cycle_but_new_start_restarts_cycle(self):
        self.check_lua(CLOCK + r'''
DB.config.interval,DB.config.interval_max=150,210
local draws=0
math.random=function(low,high) draws=draws+1; return math.min(193,high) end
command("WAA1|s1|START",true,true)
local cycle=DB.scanCycle
DB.strategyPostCycle["3371"]=cycle.id
command("WAA1|c1|CONFIG|30|1000||31",true,true)
command("WAA1|q1|SCAN",true,true)
setAuctionHouseVisible(false); clock.now=131; setAuctionHouseVisible(true)
assert(draws==1 and DB.scanCycle==cycle and cycle.nextDue==1193)
assert(DB.strategyPostCycle["3371"]==cycle.id and S.nextScan==293)
command("WAA1|p1|PAUSE",true,true)
command("WAA1|s2|START",true,true)
assert(draws==2 and DB.scanCycle~=cycle and DB.scanCycle.id==cycle.id+1)
assert(DB.strategyPostCycle["3371"]~=DB.scanCycle.id and S.nextScan==162)
local nextCycle=DB.scanCycle
command("WAA1|s2|START",true,true)
assert(draws==2 and DB.scanCycle==nextCycle)
''')

    def test_target_refresh_cannot_advance_due_cycle_or_resample(self):
        self.check_lua(CLOCK + r'''
local it,r=strategyFixture({row(59,100,3)}, {}, {sellBatch=5,maxListed=20})
local cycle=ensureScanCycle(false)
cycle.completed=true
local posted=postStub(); planAction(); armSell(); executeAction()
DB.transaction,S.op=nil,nil
clock.now=300
startTargetScan(r.itemId)
assert(S.partialScan and DB.scanCycle==cycle and DB.strategyPostCycle["3371"]==cycle.id)
S.op,S.send,S.scanActive=nil,nil,false
it=strategyFixture({row(59,100,3)}, {}, {sellBatch=5,maxListed=20})
it.at,S.ownedAt=1200,1200
planAction()
assert(not S.pending and it.strategyState=="wait_interval" and posted.count==1)
''')

    def test_read_retries_preserve_due_instead_of_extending_it(self):
        self.check_lua(CLOCK + r'''
DB.config.rules={rule()}
local cycle=ensureScanCycle(false)
cycle.completed=true
local due=cycle.nextDue
for n=1,3 do
    clock.now=100+n*12
    S.send=nil
    S.op={kind="search",id=3371,key={itemID=3371},pages=0,deadline=clock.now-1}
    tick()
    assert(DB.scanCycle==cycle and cycle.nextDue==due and S.nextScan==280)
end
assert(S.readRecoveryCount==3 and S.readDeferredUntil==280 and S.running and S.phase=="idle")
clock.now=280; tick()
assert(S.send.kind=="owned" and DB.scanCycle.id==cycle.id+1)
''')

    def test_resume_keeps_allowances_and_requires_exact_active_run(self):
        self.check_lua(CLOCK + r'''
DB.spent,DB.buyCount=137,9; counter(3371).bought=9
command("WAA1|start|START",true,true)
local run=DB.run
DB.spent,DB.buyCount,counter(3371).bought=163,11,11
skipAttempt("readonly fixture",false)
S.running=false
command("WAA1|wrong|RESUME|wrong",true,true)
assert(not S.running and S.ack~="wrong" and DB.run==run)
command("WAA1|resume|RESUME|"..run.id,true,true)
assert(S.running and S.ack=="resume" and DB.run==run and runSpent()==26 and runBought(3371)==2)
pause()
command("WAA1|ended|RESUME|"..run.id,true,true)
assert(not S.running and S.ack~="ended" and not DB.run.runningIntent and runBought(3371)==2)
''')

    def test_resume_while_ready_only_acknowledges_and_clears_command_error(self):
        self.check_lua(CLOCK + r'''
beginRun("start")
setPending({kind="sell",itemId=3371,qty=1,price=10,generation=1})
S.phase,S.error="ready","stale command error"
local pending=S.pending
command("WAA1|resume|RESUME|"..DB.run.id,true,true)
assert(S.ack=="resume" and S.pending==pending and S.error=="" and S.phase=="ready")
S.phase="error"
command("WAA1|repair|RESUME|"..DB.run.id,true,true)
assert(S.ack=="repair" and not S.pending and S.running and S.phase=="idle")
''')

    def test_unknown_or_submitted_transaction_is_archived_before_resume(self):
        self.check_lua(CLOCK + r'''
for _,kind in ipairs({"buy","sell","cancel"}) do
    beginRun("start")
    S.running=false
    local tx={kind=kind,itemId=3371,qty=1,price=10}
    DB.transaction,DB.unknown=tx,true
    command("WAA1|resume_"..kind.."|RESUME|"..DB.run.id,true,true)
    assert(S.running and not DB.transaction and not DB.unknown and clock.posts==0)
    assert(DB.failureArchive[#DB.failureArchive].transaction==tx)
end
''')

    def test_verified_sell_then_resume_keeps_run_and_counts_once(self):
        self.check_lua(CLOCK + r'''
local tx=pendingSell()
beginRun("start")
local run=DB.run
local cycle=ensureScanCycle(false)
S.running,DB.unknown=false,true
owned({ownRow(99,43,20,3372),ownRow(123,43,5,3372)})
command("WAA1|verify|RECHECK",true,true)
tick(); onEvent("OWNED_AUCTIONS_UPDATED")
assert(not DB.transaction and not DB.unknown and counter(3372).sold==5 and not S.running)
command("WAA1|resume|RESUME|"..run.id,true,true)
assert(S.running and DB.run==run and DB.scanCycle==cycle and runSpent()==0 and runBought(3372)==0)
assert(counter(3372).sold==5 and clock.posts==0)
''')

    def test_actual_scheduled_full_scan_advances_one_post_per_item(self):
        self.check_lua(CLOCK + r'''
local r=rule({strategyEnabled=true,filterEnabled=false,buyEnabled=false,sellBatch=5,maxListed=20})
DB.config.rules={r}
stock(200)
AH.SendSearchQuery=function() end
AH.HasFullCommoditySearchResults=function() return true end
AH.GetNumCommoditySearchResults=function() return 1 end
AH.GetCommoditySearchResultInfo=function() return row(59,100,3) end
local posted=postStub()
command("WAA1|start|START",true,true)
local function finishScan()
    tick(); onEvent("OWNED_AUCTIONS_UPDATED")
    tick(); onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",3371)
end
finishScan()
local cycle=DB.scanCycle
assert(S.pending and S.pending.kind=="sell")
armSell(); executeAction()
assert(posted.count==1 and DB.strategyPostCycle["3371"]==cycle.id)
DB.transaction,S.op=nil,nil
planAction(); assert(not S.pending)
clock.now=279; tick(); assert(not S.send and posted.count==1)
clock.now=280; tick()
assert(DB.scanCycle.id==cycle.id+1 and S.send.kind=="owned")
finishScan()
assert(S.pending and S.pending.kind=="sell")
armSell(); S.armedUntil=clock.now+5; executeAction()
assert(posted.count==2 and DB.strategyPostCycle["3371"]==DB.scanCycle.id)
''')

    def test_closed_auction_house_waits_without_any_query_or_retry(self):
        self.check_lua(CLOCK + r'''
DB.config.rules={rule()}
startScan()
setAuctionHouseVisible(false)
local reads=0
AH.GetNumOwnedAuctions=function() reads=reads+1; return 0 end
for n=1,100 do
    clock.now=100+n*30; tick()
    onEvent("OWNED_AUCTIONS_UPDATED")
    onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",3371)
    onEvent("ITEM_SEARCH_RESULTS_UPDATED",{itemID=3371})
end
assert(S.running and not S.ah and not S.op and not S.send and not S.scanActive and clock.queries==0 and clock.posts==0)
assert(reads==0)
onEvent("AUCTION_HOUSE_SHOW")
tick()
assert(S.running and S.ah and S.op.kind=="owned" and clock.queries==1)
''')

    def test_closed_flag_discards_stale_queue_even_if_close_event_was_missed(self):
        for kind in ("buy", "sell", "cancel"):
            with self.subTest(kind=kind):
                self.check_lua(CLOCK + r'''
requestOwned("scan")
S.ah=false
tick()
assert(not S.send and not S.op and clock.queries==0 and S.running)
local tx=pendingSell({kind="KIND",total=TOTAL})
local counts=DB.counts
S.op={kind="KIND",deadline=110}
tick()
if tx.kind=="sell" then
    assert(not DB.transaction and not DB.unknown and S.running and DB.unconfirmedSell.transaction==tx)
else assert(not DB.transaction and not DB.unknown and S.running and DB.failureArchive[1].transaction==tx) end
assert(clock.posts==0 and DB.spent==107 and DB.buyCount==7 and DB.counts==counts and not DB.receipts)
'''.replace("KIND", kind).replace("TOTAL", "215" if kind == "buy" else "0"))

    def test_available_master_frame_corrects_missed_events_without_tab_confusion(self):
        self.check_lua(CLOCK + r'''
DB.config.rules={rule()}
local shown=true
AuctionHouseFrame={IsShown=function() return shown end}
S.ah=false
tick(); assert(not S.ah)
clock.now=100.5; tick(); assert(S.ah and clock.queries==1)
onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",9999)
clock.now=100.6; tick(); assert(S.ah and clock.queries==1)
shown=false
clock.now=101; tick(); assert(S.ah)
clock.now=101.5; tick(); assert(not S.ah and not S.op and not S.send)
clock.now=500; tick(); assert(clock.queries==1 and clock.posts==0 and S.running)
''')

    def test_manual_query_cooldown_is_preserved_across_close_and_open(self):
        self.check_lua(HOOKS + r'''
DB.config.rules={rule()}
beginRun("start")
AH.SendBrowseQuery({})
setAuctionHouseVisible(false); setAuctionHouseVisible(true)
tick(); assert(S.running and S.ah and not S.send and clock.queries==0)
clock.now=102; tick(); tick()
assert(clock.queries==1 and S.op.kind=="owned" and not snapshot().manualBusy)
''')

    def test_real_reload_preserves_cycle_run_and_exact_start_identity(self):
        self.check_reload(CLOCK + r'''
DB.config.interval,DB.config.interval_max=150,210
local original=math.random
randomDraws=0
math.random=function(low,high)
    if low==150 and high==210 then randomDraws=randomDraws+1; return 193 end
    return original(low,high)
end
DB.spent,DB.buyCount=137,9; counter(3371).bought=9
command("WAA1|start_exact|START",true,true)
DB.spent,DB.buyCount,counter(3371).bought=163,11,11
DB.strategyPostCycle["3371"]=DB.scanCycle.id
reloadExpected={run=DB.run,cycle=DB.scanCycle,due=DB.scanCycle.nextDue,id=DB.run.id}
''', CLOCK + r'''
assert(not S.running and not S.send and not S.op and clock.queries==0)
assert(DB.run==reloadExpected.run and DB.scanCycle==reloadExpected.cycle and randomDraws==1)
local value=snapshot()
assert(value.runStartRequest=="start_exact" and value.runActive and value.scanInterval==193 and value.nextScanAt==reloadExpected.due)
assert(value.runSpent==26 and value.runBuyCount==2)
S.ah=true
command("WAA1|resume_exact|RESUME|"..reloadExpected.id,true,true)
assert(S.running and DB.run==reloadExpected.run and randomDraws==1)
assert(runBought(3371)==2 and DB.scanCycle.nextDue==reloadExpected.due)
assert(DB.strategyPostCycle["3371"]==DB.scanCycle.id)
command("WAA1|start_exact|START",true,true)
assert(DB.run==reloadExpected.run and runSpent()==26 and runBought(3371)==2)
''')

    def test_real_reload_archives_unknown_transaction_without_replaying(self):
        for kind in ("buy", "sell", "cancel"):
            with self.subTest(kind=kind):
                self.check_reload(CLOCK + r'''
beginRun("start")
local tx=pendingSell({kind="KIND",total=TOTAL})
reloadExpected={tx=tx,id=DB.run.id,counts=DB.counts}
'''.replace("KIND", kind).replace("TOTAL", "215" if kind == "buy" else "0"), CLOCK + r'''
assert(not S.running and DB.run.id==reloadExpected.id)
if reloadExpected.tx.kind=="sell" then
    assert(not DB.transaction and not DB.unknown and DB.unconfirmedSell.transaction==reloadExpected.tx)
else assert(not DB.unknown and not DB.transaction and DB.failureArchive[1].transaction==reloadExpected.tx) end
S.ah=true
command("WAA1|resume|RESUME|"..reloadExpected.id,true,true)
if reloadExpected.tx.kind=="sell" then
    assert(S.running and not DB.transaction and not DB.unknown)
    assert(DB.unconfirmedSell.transaction==reloadExpected.tx and DB.unconfirmedSell.status=="unconfirmed")
else assert(S.running and not DB.transaction and not DB.unknown) end
assert(clock.posts==0 and clock.queries==0 and DB.counts==reloadExpected.counts and DB.spent==107 and DB.buyCount==7)
assert(#DB.receipts==0)
''')

    def test_legacy_fixed_schedule_and_listing_protection_migrate_conservatively(self):
        self.check_lua(CLOCK + r'''
DB.strategyPostAt={["3371"]=990}
local cycle=ensureScanCycle(false)
assert(cycle.delay==180 and DB.strategyPostCycle["3371"]==cycle.id)
local it=strategyFixture({row(59,100,3)}, {}, {sellBatch=5,maxListed=20})
planAction(); assert(not S.pending and it.strategyState=="wait_interval")
''')

    def test_corrupt_cycle_or_run_baseline_never_creates_fresh_allowance(self):
        self.check_lua(CLOCK + r'''
beginRun("start"); S.running=false
DB.run.spentBase=DB.spent+1
command("WAA1|resume|RESUME|"..DB.run.id,true,true)
assert(not S.running and S.ack~="resume")
DB.scanCycle={id=3,delay=180,nextDue="bad",completed=true}
local original=DB.scanCycle
assert(not pcall(ensureScanCycle,true) and DB.scanCycle==original)
''')


if __name__ == "__main__":
    unittest.main()
