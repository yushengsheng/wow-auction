"""Stop fencing and bounded per-attempt recovery in the inert real Lua addon."""
import json
import unittest

from wow_auction.desktop import parse_snapshot
import tests.test_market_lua as base
import tests.test_random_recovery_lua as recovery
import tests.test_trade_lua as trade
from tests.test_fair_scheduling import HELPERS
from tests.test_serial_trade_lua import FIXTURE as SERIAL_FIXTURE


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class AutonomousRecoveryLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(SERIAL_FIXTURE + body)

    def test_stop_cancels_running_and_one_shot_scan_and_late_pagination(self):
        for running in (True, False):
            with self.subTest(running=running):
                self.check_lua(r'''
local clock=multi({rule({buyMax=10,sellEnabled=false})})
S.running=RUNNING
command("WAA1|scan|SCAN",true,true)
tick(); onEvent("OWNED_AUCTIONS_UPDATED"); tick()
assert(S.op.kind=="search")
local queries=0
AH.SendSearchQuery=function() queries=queries+1 end
AH.RequestMoreCommoditySearchResults=function() queries=queries+1 end
AH.HasFullCommoditySearchResults=function() return false end
S.readResume=true
command("WAA1|stop|STOP",true,true)
assert(S.ack=="stop" and not S.running and not S.op and not S.send and not S.scanActive and not S.pending)
assert(not S.readResume and not DB.run.runningIntent)
for _,time in ipairs({101,130,1000}) do
    clock.now=time
    onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",3371)
    onEvent("COMMODITY_SEARCH_RESULTS_ADDED",3371)
    onEvent("OWNED_AUCTIONS_UPDATED")
    tick()
end
assert(queries==0 and not S.op and not S.send and not S.scanActive)
assert(snapshot().telemetry.stopVersion==1 and snapshot().telemetry.autonomousRecoveryVersion==1)
'''.replace("RUNNING", str(running).lower()))

    def test_stop_cancels_only_our_quote_and_manual_queries_still_work(self):
        self.check_lua(r'''
local clock=multi({rule({buyMax=10,sellEnabled=false})})
local cancellations,manual=0,0
AH.CancelCommoditiesPurchase=function() cancellations=cancellations+1 end
AH.SendSearchQuery=function() manual=manual+1 end
fresh(3371,{row(10,100,3)}); planAction(); arm(); executeAction()
assert(S.op.kind=="quote")
command("WAA1|stop|STOP",true,true)
onEvent("COMMODITY_PRICE_UPDATED",10,10); executeAction(); tick()
assert(cancellations==1 and not S.pending and not S.op and not DB.transaction)
AH.SendSearchQuery({itemID=3371},{},true)
assert(manual==1)
command("WAA1|again|STOP",true,true)
assert(cancellations==1)
command("WAA1|scan_again|SCAN",true,true)
assert(not S.running and S.send.kind=="owned")
''')

    def test_stop_archives_all_submitted_kinds_and_late_events_are_inert(self):
        for kind in ("buy", "sell", "cancel"):
            with self.subTest(kind=kind):
                self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
DB.spent,DB.buyCount=70,7; counter(3371).bought=7
local tx={sourceSession=S.session,actionId="8",kind="KIND",itemId=3371,qty=1,price=10,total=TOTAL,
 baseline={},at=epoch(),confirmUntil=110,moneyBefore=clock.money,bagBefore=200,depositCopper=7}
DB.transaction=tx; S.pending=nil; S.armedActions["8"]=true
S.op={kind="KIND",deadline=110}
command("WAA1|stop|STOP",true,true)
assert(S.ack=="stop" and not S.running and DB.transaction==tx and S.draining)
clock.now=111; tick()
assert(not S.draining and not DB.transaction and not DB.unknown and #DB.anomalies==1)
assert(not S.op and not S.send and not S.pending and not S.verify)
assert(S.lastResult.actionId=="8" and S.lastResult.status=="unconfirmed")
local receipt=snapshot().failedAttempts[1]
assert(receipt.sourceSession==S.session and receipt.actionId=="8" and receipt.kind=="KIND" and receipt.status=="unconfirmed")
assert(not receipt.transaction and DB.failureArchive[1].transaction==tx)
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371); onEvent("AUCTION_HOUSE_AUCTION_CREATED",100)
onEvent("AUCTION_CANCELED"); onEvent("OWNED_AUCTIONS_UPDATED"); clock.now=1000; tick()
assert(not S.op and not S.send and not S.verify and not DB.transaction and not S.running)
assert(DB.spent==70 and DB.buyCount==7 and counter(3371).bought==7 and not DB.receipts)
'''.replace("KIND", kind).replace("TOTAL", "10" if kind == "buy" else "0"))

    def test_buy_timeout_rotates_and_same_item_can_later_succeed(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,buyCap=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,buyCap=10,sellEnabled=false})})
beginSerial(clock); local original=buy(clock)
clock.now=original.confirmUntil; tick()
assert(S.running and not DB.transaction and not DB.unknown and not S.fatalError)
assert(DB.failureArchive[1].transaction==original and DB.spent==0 and runBought(3371)==0)
advance(clock); assert(S.pending.itemId==3372)
local other=buy(clock); paid(clock,other.total); advance(clock)
assert(S.pending.itemId==3371)
local current=buy(clock); paid(clock,current.total)
assert(DB.spent==20 and DB.buyCount==2 and runBought(3371)==1)
assert(current.actionId~=original.actionId and #DB.anomalies==1 and snapshot().reservedSpent==0)
''')

    def test_repeat_action_failures_have_finite_backoff_and_no_tick_busy_loop(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
for attempt=1,8 do
 assert(S.pending and S.pending.itemId==3371)
 local at=clock.now; skipAttempt("fixture transient",false)
 local due=assert(S.intervalUntil)
 assert(due-at>=1 and due-at<=3 and S.running and not S.pending)
 local calls=#clock.searches
 for _=1,20 do tick() end
 assert(#clock.searches==calls and not S.op and not S.send)
 advance(clock)
end
assert(#DB.failureArchive==8 and DB.spent==0 and DB.config.rules[1].enabled)
''')

    def test_missing_data_rotates_without_arming_incomplete_market(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
AH.GetCommoditySearchResultInfo=function(id) if id==3372 then return row(10,100,3) end end
beginSerial(clock)
assert(S.running and not item(3371).complete and not item(3372).complete and not S.pending)
advance(clock)
assert(S.pending.itemId==3372 and item(3372).complete and DB.spent==0)
assert(#clock.searches==2 and #DB.failureArchive==1 and not DB.anomalies)
''')

    def test_reloaded_buy_is_archived_and_old_reserves_are_released(self):
        recovery.RandomRecoveryLuaTests().check_reload(HELPERS + r'''
local clock=multi({rule({buyMax=10,sellEnabled=false})})
DB.spent,DB.buyCount=70,7; counter(3371).bought=7
DB.run.spentBase,DB.run.buyCountBase,DB.run.boughtBase=50,5,{["3371"]=5}
DB.run.reservedSpent,DB.run.reservedBoughtByItem=20,{["3371"]=2}
DB.run.recoveredActions={["old|4"]={spent=20,bought={["3371"]=2}}}
DB.transaction={sourceSession="old",actionId="8",kind="buy",itemId=3371,qty=1,price=10,total=10,at=epoch()}
''', r'''
assert(not S.running and not DB.transaction and not DB.unknown)
assert(DB.spent==70 and DB.buyCount==7 and runSpent()==20 and runBought(3371)==2)
assert(reservedSpent()==0 and reservedBought(3371)==0 and #DB.failureArchive==2)
assert(DB.failureArchive[1].transaction.actionId=="8")
assert(DB.failureArchive[2].transaction.reservations.spent==20)
assert(snapshot().failedAttempts[1].sourceSession=="old")
''')

    def test_corrupt_persistence_is_fatal_and_cannot_auto_resume(self):
        self.check_lua(r'''
local clock=multi({rule({buyMax=10,sellEnabled=false})})
DB.failureArchive="corrupt"
local originalPrint=print; print=function() end
assert(not guarded(skipAttempt,"fixture failure",true))
print=originalPrint
assert(not S.running and S.fatalError)
command("WAA1|resume|RESUME|"..DB.run.id,true,true)
assert(not S.running and S.ack~="resume" and DB.failureArchive=="corrupt")
''')

    def test_legacy_failure_without_exact_identity_keeps_raw_audit_and_readable_snapshot(self):
        trade.TradeLuaTests.setUpClass()
        states, _ = trade.TradeLuaTests().run_lua(r'''
tradeSetup({buyMax=10,sellEnabled=false})
DB.transaction={kind="buy",itemId=3371,qty=1,price=10,total=10,at=epoch()}
LEGACY_EXPECTED=DB.transaction
''', r'''
assert(not DB.transaction and not DB.unknown and not S.running)
assert(DB.failureArchive[1].transaction==LEGACY_EXPECTED)
assert(#snapshot().failedAttempts==1 and #snapshot().anomalies==1 and DB.spent==0 and DB.buyCount==0)
assert(DB.failureArchive[1].transaction.legacyIdentityMissing)
capture("legacy")
''')
        parsed = parse_snapshot(json.dumps(states["legacy"]))
        self.assertEqual(len(parsed["failedAttempts"]), 1)
        self.assertEqual(len(parsed["anomalies"]), 1)
        self.assertFalse(parsed["transaction"] or parsed["unknown"])
        self.check_lua(r'''
local clock=multi({rule({buyMax=10,sellEnabled=false})})
for _,change in ipairs({{qty=0},{qty=10001},{itemId=0},{price=-1},{total=-1},{actionId=""},{sourceSession=""}}) do
    local tx={sourceSession="old",actionId="8",kind="buy",itemId=3371,qty=1,price=10,total=10}
    for key,value in pairs(change) do tx[key]=value end
    archiveFailure(tx,"unconfirmed","legacy malformed identity")
end
assert(#DB.failureArchive==7 and #snapshot().failedAttempts==0)
''')


if __name__ == "__main__":
    unittest.main()
