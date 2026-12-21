"""Read-only Lua query competition and bounded recovery, using inert API stubs."""
import unittest

import tests.test_market_lua as base


HOOKS = r'''
local clock = verificationClock()
owned({})
hooksecurefunc = function(object, name, callback)
    local original = object[name]
    object[name] = function(...)
        original(...)
        callback(...)
    end
end
AH.SendSearchQuery = function() end
AH.SendSellSearchQuery = function() end
AH.SendBrowseQuery = function() end
AH.RequestMoreCommoditySearchResults = function() end
AH.RequestMoreItemSearchResults = function() end
AH.RequestMoreBrowseResults = function() end
Market.installHook()
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class ManualQueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(body)

    def check_serial(self, body):
        from tests.test_serial_trade_lua import FIXTURE
        self.check_lua(FIXTURE + body)

    def test_external_search_preserves_exact_unsubmitted_action_without_pause(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local pending=S.pending; arm()
AH.SendSearchQuery({itemID=3372})
assert(S.running and S.ah and S.pending==pending and S.armed==pending.actionId and not S.op and not S.send)
assert(not DB.transaction and not DB.unknown and not S.cancelledReadActionId)
assert(not snapshot().manualBusy and not snapshot().telemetry.manualBusy)
tick(); assert(S.pending==pending and not S.send and clock.buys==0)
''')

    def test_repeated_manual_browse_adds_no_cooldown_or_trade_submission(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
AH.SendBrowseQuery=function() end
local pending=S.pending
for i=1,10 do AH.SendBrowseQuery({}); tick() end
assert(S.pending==pending and not S.op and not S.send and not S.readResume)
assert(not snapshot().manualBusy and clock.queries==1 and clock.buys==0)
''')

    def test_owned_query_hook_does_not_mistake_our_send_for_manual_input(self):
        self.check_lua(HOOKS + r'''
requestOwned("scan")
tick()
assert(clock.queries == 1 and S.op.kind == "owned" and not S.readResume)
assert(not snapshot().manualBusy and S.running)
''')

    def test_manual_search_keeps_current_item_result_validation(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})})
startScan(); tick(); onEvent("OWNED_AUCTIONS_UPDATED"); tick()
local query=assert(S.op); assert(query.kind=="search")
AH.SendSearchQuery({itemID=3371})
assert(S.op==query and not S.readResume)
onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",3371)
assert(not S.op and not S.send and item(3371).scanSeq==1 and S.pending.itemId==3371)
assert(S.running and not DB.transaction and not DB.unknown and not snapshot().manualBusy)
''')

    def test_readonly_query_timeout_advances_after_bounded_item_interval(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
startScan(); tick(); onEvent("OWNED_AUCTIONS_UPDATED"); tick()
local query=assert(S.op)
onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",3372); assert(S.op==query)
clock.now=query.deadline+.01; tick()
assert(S.running and S.ah and not DB.transaction and not DB.unknown and not S.op and not S.send)
assert(S.phase=="interval" and #DB.failureArchive==1 and not DB.anomalies)
advance(clock); assert(S.pending.itemId==3372 and clock.buys==0)
''')

    def test_readonly_readiness_preserves_queue_at_sixty_and_expires_after_120_seconds(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})})
AH.IsThrottledMessageSystemReady=function() return false end
startScan(); tick()
local started=assert(S.apiWaitStarted)
local queued=assert(S.send)
for _,elapsed in ipairs({59.9,60.01,90.01,119.99}) do
    clock.now=started+elapsed; tick()
    assert(S.apiWaiting and S.send==queued and clock.queries==0)
    assert(S.error=="" and (not DB.failureArchive or #DB.failureArchive==0))
end
clock.now=started+122.01; tick(); tick()
assert(S.running and S.ah and not DB.transaction and not DB.unknown and not S.op and not S.send)
assert(S.phase=="interval" and #DB.failureArchive==1 and clock.queries==0)
AH.IsThrottledMessageSystemReady=function() return true end
advance(clock); assert(S.pending.itemId==3371 and clock.buys==0)
''')

    def test_repeated_read_failures_wait_only_one_to_three_seconds(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
for attempt=1,3 do
 local at=clock.now; skipAttempt("fixture read failed",false)
 assert(S.running and not DB.unknown and not S.op and not S.send and S.phase=="interval")
 assert(S.intervalUntil-at>=1 and S.intervalUntil-at<=3 and not S.readDeferredUntil)
 for _=1,5 do tick() end
 assert(not S.op and not S.send)
 advance(clock); assert(S.pending.itemId==3371)
end
assert(#DB.failureArchive==3 and clock.buys==0 and clock.posts==0 and not DB.anomalies)
''')

    def test_manual_query_never_erases_submitted_transaction(self):
        for kind in ("buy", "sell", "cancel"):
            with self.subTest(kind=kind):
                self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})})
local tx=pendingSell({kind="KIND",total=TOTAL,confirmUntil=110,moneyBefore=clock.money,bagBefore=200,depositCopper=7})
local counts=DB.counts
S.op={kind="KIND",deadline=110}; local original=S.op
AH.SendBrowseQuery=function() end; AH.SendBrowseQuery({}); AH.SendSearchQuery({itemID=3372})
assert(DB.transaction==tx and S.op==original and not S.readResume and not snapshot().manualBusy)
clock.now=111; tick()
assert(not DB.transaction and not DB.unknown and S.running and DB.anomalies[1].transaction==tx)
assert(clock.posts==0 and DB.spent==107 and DB.buyCount==7 and DB.counts==counts and not DB.receipts)
'''.replace("KIND",kind).replace("TOTAL","215" if kind=="buy" else "0"))

    def test_manual_browse_cannot_bypass_or_extend_serial_item_interval(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
skipAttempt("fixture read failed",false); local due=S.intervalUntil
AH.SendBrowseQuery=function() end
for i=1,10 do AH.SendBrowseQuery({}); tick() end
assert(S.running and S.phase=="interval" and S.intervalUntil==due and not S.pending and not S.send)
advance(clock); assert(S.pending.itemId==3371 and not S.readDeferredUntil)
''')

    def test_deferred_owned_refresh_stays_idle_without_rearming_actions(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
skipAttempt("fixture read failed",false); local due=S.intervalUntil
owned({ownRow(55,10,1)}); onEvent("OWNED_AUCTIONS_UPDATED")
assert(S.running and S.phase=="interval" and S.intervalUntil==due and not S.pending and not S.armed and not S.op and not S.send)
assert(S.refreshNeeded[3371] and DB.spent==0)
advance(clock); assert(S.pending.itemId==3371 and not S.refreshNeeded[3371])
''')

    def test_explicit_pause_during_manual_wait_never_auto_restarts(self):
        self.check_lua(HOOKS + r'''
DB.config.rules = {rule()}
AH.SendBrowseQuery({})
pause()
clock.now = 1000; tick()
assert(not S.running and not S.send and not S.op and not S.scanActive)
assert(clock.queries == 0 and clock.posts == 0)
''')

    def test_stopped_manual_scan_resumes_read_only_after_external_query(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=true,filterEnabled=false})})
S.running=false; DB.run=nil
AH.SendBrowseQuery=function() end
startScan(); local queued=S.send; AH.SendBrowseQuery({})
assert(S.send==queued and not S.running and not S.readResume)
reads(clock)
assert(S.phase=="idle" and not S.pending and not S.armed and not DB.transaction and not S.running)
assert(clock.posts==0 and clock.buys==0 and DB.spent==0 and DB.buyCount==0 and #clock.searches==1)
''')

    def test_stopped_manual_scan_timeout_reports_failure(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})})
S.running=false; S.scanActive=true; S.op={kind="owned",deadline=99}
tick()
assert(S.phase=="idle" and S.notify:find("等待服务器结果超时",1,true) and not S.readResume)
assert(not S.running and not S.pending and not S.send and not DB.transaction and #DB.failureArchive==1)
assert(DB.failureArchive[1].status=="not_sent" and clock.posts==0 and clock.buys==0)
''')

    def test_stop_or_auction_house_close_cancels_waiting_stopped_scan(self):
        for action in ("pause()", "setAuctionHouseVisible(false)"):
            with self.subTest(action=action):
                self.check_lua(HOOKS + r'''
DB.config.rules = {rule()}
S.running = false
startScan()
AH.SendBrowseQuery({})
ACTION
clock.now = 103; tick()
assert(not S.readResume and not S.send and not S.op and not S.running)
assert(clock.queries == 0 and clock.posts == 0)
'''.replace("ACTION", action))

    def test_all_query_entrypoints_preserve_unsubmitted_work_without_occupancy(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
for _,name in ipairs({"SendSearchQuery","SendSellSearchQuery","SendBrowseQuery","QueryOwnedAuctions",
 "RequestMoreCommoditySearchResults","RequestMoreItemSearchResults","RequestMoreBrowseResults"}) do
 AH[name]=AH[name] or function() end
 local pending=S.pending
 AH[name]({itemID=3371})
 assert(S.pending==pending and not S.cancelledReadActionId and S.running and not snapshot().manualBusy)
 assert(not DB.transaction and not S.op and not S.send and clock.buys==0)
end
''')

    def test_submitted_verification_keeps_absolute_deadline(self):
        self.check_serial(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); beginSerial(clock)
arm(); executeAction(); local tx=DB.transaction; local deadline=tx.confirmUntil
local queries=clock.queries
AH.SendSearchQuery({itemID=3372}); AH.SendSearchQuery({itemID=3372}); tick()
assert(DB.transaction==tx and tx.confirmUntil==deadline and clock.queries==queries)
clock.now=deadline-.01; tick(); assert(DB.transaction==tx)
clock.now=deadline; tick()
assert(not DB.transaction and not DB.unknown and S.running and DB.anomalies[1].transaction==tx)
assert(clock.posts==1 and DB.spent==0 and DB.buyCount==0 and not DB.receipts)
''')

    def test_quote_timeout_reports_same_action_not_sent(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local action=S.pending.actionId
arm(); executeAction(); clock.now=S.op.deadline+.01; tick()
assert(S.running and not DB.transaction and not DB.unknown)
assert(S.lastResult.actionId==action and S.lastResult.status=="not_sent")
assert(not S.cancelledReadActionId and not S.readResume and S.phase=="interval" and clock.buys==0)
''')

    def test_item_result_requires_complete_item_key(self):
        self.check_lua(r'''
C_Item = {GetItemInfo=function() return "fixture",nil,nil,nil,nil,nil,nil,1 end}
DB.config.rules={rule({buyEnabled=false,sellEnabled=false})}
stock(0); owned({}); refreshOwnedCache(); S.currentItem=3371
AH.HasFullItemSearchResults = function() return true end
AH.GetNumItemSearchResults = function() return 0 end
S.scanGeneration = S.generation
local expected = {itemID=3371,itemLevel=10,itemSuffix=2,battlePetSpeciesID=3}
S.op = {kind="search",id=3371,key=expected,pages=0,resultKind="item"}
for _, field in ipairs({"itemID","itemLevel","itemSuffix","battlePetSpeciesID"}) do
    local key = {itemID=3371,itemLevel=10,itemSuffix=2,battlePetSpeciesID=3}
    key[field] = key[field] + 1
    onEvent("ITEM_SEARCH_RESULTS_UPDATED",key)
    assert(S.op and not item(3371).scanSeq)
end
onEvent("ITEM_SEARCH_RESULTS_UPDATED",expected)
assert(not S.op and item(3371).scanSeq == 1)
''')

    def test_result_kind_cannot_cross_commodity_and_normal_item(self):
        self.check_lua(r'''
S.scanGeneration = S.generation
S.op = {kind="search",id=3371,key={itemID=3371},pages=0,resultKind="item"}
onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",3371)
assert(S.op and not item(3371).scanSeq)
S.op.resultKind = "commodity"
onEvent("ITEM_SEARCH_RESULTS_UPDATED",{itemID=3371})
assert(S.op and not item(3371).scanSeq)
''')

    def test_owned_updates_during_manual_browse_require_fresh_current_item(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
AH.SendBrowseQuery=function() end; AH.SendBrowseQuery({})
owned({ownRow(55,10,1)}); onEvent("OWNED_AUCTIONS_UPDATED")
assert(S.running and not S.pending and S.send.kind=="owned" and S.currentItem==3371 and S.refreshNeeded[3371])
assert(not snapshot().manualBusy and DB.spent==0 and clock.buys==0)
reads(clock); assert(S.pending.itemId==3371 and not S.refreshNeeded[3371])
''')

    def test_send_error_archives_and_releases_the_current_read(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
clearPending()
readRequest("search",function() error("fixture") end,{id=3371,key={itemID=3371},pages=0})
assert(pcall(tick))
assert(not DB.transaction and not S.op and not S.send and S.phase=="interval" and #DB.failureArchive==1)
AH.SendSearchQuery({itemID=3372}); assert(not snapshot().manualBusy and not S.readResume)
advance(clock); assert(S.pending.itemId==3371 and clock.buys==0)
''')


if __name__ == "__main__":
    unittest.main()
