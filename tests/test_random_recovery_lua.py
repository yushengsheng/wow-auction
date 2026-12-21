"""Random scan cycles, exact-run recovery, and closed-AH behavior in inert Lua."""
import unittest

import tests.test_market_lua as base
from tests.test_manual_query import HOOKS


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
C_Timer = C_Timer or {}
C_Timer.NewTicker = function() end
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
            chunks = [base.PRELUDE + harness.source + base.FIXTURE + base.FRAME_ADAPTER + before + "\nWoWAuctionAssistDB=DB",
                      base.PRELUDE + harness.source + base.FIXTURE + base.FRAME_ADAPTER + RELOAD + after]
            for chunk in chunks:
                result = harness.lua.luaL_loadstring(state, chunk.encode("utf-8"))
                if result == 0:
                    result = harness.lua.lua_pcall(state, 0, 0, 0)
                if result:
                    error = harness.lua.lua_tolstring(state, -1, None)
                    self.fail(error.decode("utf-8", "replace") if error else f"Lua error {result}")
        finally:
            harness.lua.lua_close(state)

    def check_serial(self, body):
        from tests.test_serial_trade_lua import FIXTURE
        base.MarketLuaTests().check_lua(FIXTURE + body)

    def test_fresh_defaults_have_no_trade_movement_interval(self):
        self.check_lua(r'''
WoWAuctionAssistDB = nil
''' + RELOAD + r'''
assert(DB.config.interval == nil and DB.config.interval_max == nil)
assert(not S.running and not S.send and not DB.run and not DB.scanCycle)
local value = snapshot()
assert(value.telemetry.randomIntervalVersion == 1 and value.telemetry.recoveryVersion == 1)
assert(value.telemetry.rulesVersion == 4 and value.telemetry.uiVersion == UI_VERSION)
''')

    def test_config_appended_max_and_legacy_fixed_interval(self):
        self.check_lua(r'''
local config = assert(parseConfig(split("WAA1|c|CONFIG|150|40||210","|")))
assert(config.interval == nil and config.interval_max == nil and config.budget == 40)
config = assert(parseConfig(split("WAA1|c|CONFIG|180|40|","|")))
assert(config.interval == nil and config.interval_max == nil)
assert(config.item_interval_min == 1 and config.item_interval_max == 3)
config = assert(parseConfig(split("WAA1|c|CONFIG|150|40||210|4|8","|")))
assert(config.item_interval_min == 4 and config.item_interval_max == 8 and config.interval == nil)
for _, pair in ipairs({"0|3","4|3","1|86401","1.5|3","1|","true|3","1|3|4"}) do
    assert(not parseConfig(split("WAA1|c|CONFIG|150|40||210|"..pair,"|")))
end
for _, suffix in ipairs({"149","29","86401","abc","","150.5","-1"}) do
    assert(not parseConfig(split("WAA1|c|CONFIG|150|40||"..suffix,"|")))
end
assert(not parseConfig(split("WAA1|c|CONFIG|150|40||210|1","|")))
''')

    def test_fixed_interval_does_not_draw_random_value(self):
        self.check_lua(CLOCK + r'''
DB.config.interval, DB.config.interval_max = 30, 30
math.random = function() error("unexpected random draw") end
ensureScanCycle(false)
assert(DB.scanCycle.delay == 0 and DB.scanCycle.nextDue == 1000 and not DB.scanCycle.completed)
assert(S.nextScan == 100)
''')

    def test_cycle_has_no_random_draw_and_advances_only_after_completed_pass(self):
        self.check_lua(CLOCK + r'''
DB.config.interval, DB.config.interval_max = 150, 210
math.random = function() error("movement range cannot affect cycle") end
ensureScanCycle(true)
local cycle=DB.scanCycle
assert(cycle.delay==0 and cycle.nextDue==1000)
for _=1,5 do ensureScanCycle(); ensureScanCycle(true) end
assert(DB.scanCycle==cycle and S.nextScan==100)
clock.now=250; ensureScanCycle(true); assert(DB.scanCycle==cycle)
cycle.completed=true; ensureScanCycle(true)
assert(DB.scanCycle.id==cycle.id+1 and DB.scanCycle.delay==0 and DB.scanCycle.nextDue==1150)
''')

    def test_config_scan_and_reopen_keep_cycle_but_new_start_restarts_cycle(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local cycle,config,run=DB.scanCycle,DB.config,DB.run
command("WAA1|c1|CONFIG|30|1000||31",true,true)
assert(DB.config==config and S.error~="")
setAuctionHouseVisible(false); setAuctionHouseVisible(true); reads(clock)
assert(DB.scanCycle==cycle and DB.run==run)
command("WAA1|p1|PAUSE",true,true)
command("WAA1|s2|START",true,true); reads(clock)
assert(DB.run~=run and DB.scanCycle.id==cycle.id+1 and S.pending.itemId==3371)
local nextCycle=DB.scanCycle
command("WAA1|s2|START",true,true)
assert(DB.scanCycle==nextCycle)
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
assert(S.scanActive and S.currentItem==r.itemId and DB.scanCycle==cycle and DB.strategyPostCycle["3371"]==cycle.id)
S.op,S.send,S.scanActive=nil,nil,false
it=strategyFixture({row(59,100,3)}, {}, {sellBatch=5,maxListed=20})
it.at,S.ownedAt=1200,1200
planAction()
assert(not S.pending and it.strategyState=="wait_interval" and posted.count==1)
''')

    def test_read_retries_preserve_due_instead_of_extending_it(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local cycle=DB.scanCycle; local due=cycle.nextDue
for n=1,3 do
 skipAttempt("fixture readonly timeout",false)
 assert(DB.scanCycle==cycle and cycle.nextDue==due and S.intervalUntil-clock.now<=3)
 if n<3 then advance(clock); cycle=DB.scanCycle; due=cycle.nextDue end
end
assert(S.running and S.phase=="interval" and not S.readDeferredUntil and #DB.failureArchive==3)
advance(clock); assert(S.pending and S.pending.itemId==3371)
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
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local tx=buy(clock); command("WAA1|hold|HOLDALL",true,true)
command("WAA1|tooearly|RESUME|"..DB.run.id,true,true)
assert(DB.transaction==tx and not S.running and S.ack~="tooearly")
clock.now=tx.confirmUntil; tick()
assert(not DB.transaction and #DB.anomalies==1)
command("WAA1|resume|RESUME|"..DB.run.id,true,true); reads(clock)
assert(S.running and not DB.transaction and not DB.unknown and clock.posts==0)
''')

    def test_verified_sell_then_resume_keeps_run_and_counts_once(self):
        self.check_serial(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); beginSerial(clock)
arm(); executeAction(); local tx=DB.transaction; local run=DB.run
command("WAA1|hold|HOLDALL",true,true)
clock.now=tx.confirmUntil; tick()
assert(#DB.anomalies==1 and counter(3371).sold==0)
command("WAA1|verify|RESOLVEANOMALY|"..tx.sourceSession.."|"..tx.actionId.."|success",true,true)
assert(counter(3371).sold==tx.qty and not S.running and #DB.anomalies==0)
command("WAA1|verify2|RESOLVEANOMALY|"..tx.sourceSession.."|"..tx.actionId.."|success",true,true)
command("WAA1|resume|RESUME|"..run.id,true,true); reads(clock)
assert(S.running and DB.run==run and runSpent()==0 and runBought(3371)==0 and counter(3371).sold==tx.qty)
assert(clock.posts==1)
''')

    def test_actual_scheduled_full_scan_advances_one_post_per_item(self):
        self.check_serial(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false,strategyEnabled=false,sellBatch=5,maxListed=20})})
beginSerial(clock); local cycle=DB.scanCycle
arm(); executeAction(); local tx=DB.transaction
assert(clock.posts==1 and DB.strategyPostCycle["3371"]==cycle.id)
stock(195); paid(clock,tx.depositCopper)
assert(S.intervalUntil and not S.pending)
owned({ownRow(123,10,5,3371)})
advance(clock)
assert(S.pending and S.pending.kind=="sell" and DB.scanCycle.id==cycle.id+1)
arm(); executeAction()
assert(clock.posts==2 and DB.strategyPostCycle["3371"]==DB.scanCycle.id and clock.now<110)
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
                self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})})
requestOwned("scan"); S.ah=false; tick()
assert(not S.send and not S.op and clock.queries==0 and S.running)
local tx=pendingSell({kind="KIND",total=TOTAL,confirmUntil=110,moneyBefore=clock.money,bagBefore=200,depositCopper=7})
local counts=DB.counts; S.op={kind="KIND",deadline=110}
tick(); assert(DB.transaction==tx)
clock.now=111; tick()
assert(not DB.transaction and not DB.unknown and S.running and DB.anomalies[1].transaction==tx)
assert(clock.posts==0 and DB.spent==107 and DB.buyCount==7 and DB.counts==counts and not DB.receipts)
'''.replace("KIND",kind).replace("TOTAL","215" if kind=="buy" else "0"))

    def test_available_master_frame_corrects_missed_events_without_tab_confusion(self):
        self.check_lua(CLOCK + r'''
DB.config.rules={rule()}
local shown=true
AuctionHouseFrame={IsShown=function() return shown end}
S.ah=false
tick(); assert(not S.ah)
clock.now=100.5; tick(); assert(S.ah and clock.queries==0 and S.send and S.send.kind=="owned")
onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",9999)
clock.now=100.6; tick(); assert(S.ah and clock.queries==1)
shown=false
clock.now=101; tick(); assert(S.ah)
clock.now=101.5; tick(); assert(not S.ah and not S.op and not S.send)
clock.now=500; tick(); assert(clock.queries==1 and clock.posts==0 and S.running)
''')

    def test_manual_query_does_not_add_cooldown_across_close_and_open(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
AH.SendSearchQuery({itemID=3372}); setAuctionHouseVisible(false); setAuctionHouseVisible(true)
reads(clock)
assert(S.running and S.pending.itemId==3371 and not snapshot().manualBusy)
assert(clock.now<102 and clock.queries==2)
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
DB.config.rules={rule({buyMax=10,sellEnabled=false})}
DB.spent,DB.buyCount=137,9; counter(3371).bought=9
command("WAA1|start_exact|START",true,true)
DB.spent,DB.buyCount,counter(3371).bought=163,11,11
DB.strategyPostCycle["3371"]=DB.scanCycle.id
reloadExpected={run=DB.run,cycle=DB.scanCycle,due=DB.scanCycle.nextDue,id=DB.run.id}
''', CLOCK + r'''
assert(not S.running and not S.send and not S.op and clock.queries==0)
assert(DB.run==reloadExpected.run and DB.scanCycle==reloadExpected.cycle and randomDraws==0)
local value=snapshot()
assert(value.runStartRequest=="start_exact" and value.runActive and value.scanInterval==0 and value.nextScanAt==reloadExpected.due)
assert(value.runSpent==26 and value.runBuyCount==2)
S.ah=true
command("WAA1|resume_exact|RESUME|"..reloadExpected.id,true,true)
assert(S.running and DB.run==reloadExpected.run and randomDraws==0)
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
assert(not DB.unknown and not DB.transaction and DB.failureArchive[1].transaction==reloadExpected.tx)
assert(DB.anomalies[1].transaction==reloadExpected.tx)
S.ah=true
command("WAA1|resume|RESUME|"..reloadExpected.id,true,true)
assert(S.running and not DB.transaction and not DB.unknown)
assert(DB.anomalies[1].transaction==reloadExpected.tx and DB.anomalies[1].status=="pending")
assert(clock.posts==0 and clock.queries==0 and DB.counts==reloadExpected.counts and DB.spent==107 and DB.buyCount==7)
assert(#DB.receipts==0)
''')

    def test_legacy_fixed_schedule_and_listing_protection_migrate_conservatively(self):
        self.check_lua(CLOCK + r'''
DB.strategyPostAt={["3371"]=990}
local cycle=ensureScanCycle(false)
assert(cycle.delay==0 and DB.strategyPostCycle["3371"]==cycle.id)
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
