"""Read-only Lua query competition and bounded recovery, using inert API stubs."""
import unittest

import test_market_lua as base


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
installReadHooks()
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class ManualQueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(body)

    def test_external_search_cancels_exact_unsubmitted_action_and_resumes(self):
        self.check_lua(HOOKS + r'''
setPending({kind="sell",itemId=3371,qty=1,price=10,generation=1})
local action = S.pending.actionId
AH.SendSearchQuery({itemID=3372})
assert(S.running and S.ah and not S.pending and not S.armed and not S.op and not S.send)
assert(not DB.transaction and not DB.unknown and S.cancelledReadActionId == action)
assert(S.lastResult.actionId == action and S.lastResult.status == "not_sent")
assert(snapshot().manualBusy and snapshot().telemetry.manualBusy)
tick(); assert(not S.send)
clock.now = 102
tick()
assert(not snapshot().manualBusy and S.running and S.scanActive == false)
''')

    def test_repeated_manual_browse_extends_cooldown_without_sending(self):
        self.check_lua(HOOKS + r'''
DB.config.rules = {rule()}
AH.SendBrowseQuery({})
clock.now = 101; AH.SendBrowseQuery({})
clock.now = 102; tick(); assert(not S.send and S.running)
clock.now = 103; tick()
assert(S.send and S.send.kind == "owned" and S.running and S.scanActive)
tick()
assert(clock.queries == 1 and S.op.kind == "owned" and not snapshot().manualBusy)
''')

    def test_owned_query_hook_does_not_mistake_our_send_for_manual_input(self):
        self.check_lua(HOOKS + r'''
requestOwned("scan")
tick()
assert(clock.queries == 1 and S.op.kind == "owned" and not S.readResume)
assert(not snapshot().manualBusy and S.running)
''')

    def test_manual_search_discards_inflight_same_item_results(self):
        self.check_lua(HOOKS + r'''
S.scanGeneration = S.generation
S.scanActive, S.op = true, {kind="search",id=3371,key={itemID=3371},pages=0,deadline=110}
AH.SendSearchQuery({itemID=3371})
onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",3371)
assert(not S.op and not S.send and not item(3371).scanSeq and S.readResume)
assert(S.running and not DB.transaction and not DB.unknown)
''')

    def test_readonly_query_timeout_retries_without_stopping(self):
        self.check_lua(r'''
local clock = verificationClock()
DB.config.rules = {rule()}
S.scanActive, S.op = true, {kind="search",id=3371,key={itemID=3371},pages=0,deadline=110}
onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",3372)
clock.now = 111; tick()
assert(S.running and S.ah and not DB.transaction and not DB.unknown)
assert(S.readRecoveryCount == 1 and S.readResume and not S.send and not S.op)
clock.now = 112; tick(); assert(not S.send)
clock.now = 113; tick(); assert(S.send.kind == "owned" and S.running)
''')

    def test_readonly_throttle_timeout_retries_without_stopping(self):
        self.check_lua(r'''
local clock = verificationClock()
AH.IsThrottledMessageSystemReady = function() return false end
requestOwned("scan")
clock.now = 116; tick()
assert(S.running and S.ah and not DB.transaction and not DB.unknown)
assert(S.readRecoveryCount == 1 and S.readResume and not S.send)
''')

    def test_readonly_retry_budget_defers_to_next_interval(self):
        self.check_lua(r'''
local clock = verificationClock()
DB.config.rules = {rule()}
for attempt = 1, 3 do
    clock.now = 100 + attempt * 20
    S.readResume, S.send = false, nil
    S.op = {kind="search",id=3371,key={itemID=3371},pages=0,deadline=clock.now-1}
    tick()
    assert(S.running and not DB.unknown and not S.op and not S.send and S.phase == "idle")
    assert(S.readRecoveryCount == attempt)
end
assert(not S.readResume and S.readDeferredUntil == clock.now + DB.config.interval)
local due = S.readDeferredUntil
clock.now = clock.now + 16; tick()
assert(S.running and S.phase == "idle" and not S.pending and not S.op and not S.send)
clock.now = due - 1; tick(); assert(not S.send)
clock.now = due; tick()
assert(S.running and S.send.kind == "owned" and S.readRecoveryCount == 0)
''')

    def test_manual_query_never_erases_submitted_transaction(self):
        for kind in ("buy", "sell", "cancel"):
            with self.subTest(kind=kind):
                self.check_lua(HOOKS + r'''
local tx = pendingSell({kind="KIND",total=TOTAL})
local counts = DB.counts
S.op = {kind="KIND",deadline=110}
local original = S.op
AH.SendBrowseQuery({})
assert(DB.transaction == tx and S.op == original and not S.readResume)
assert(snapshot().manualBusy)
clock.now = 111; tick()
if tx.kind == "sell" then
    assert(not DB.transaction and not DB.unknown and S.running and DB.unconfirmedSell.transaction == tx)
else assert(not DB.transaction and not DB.unknown and S.running and DB.failureArchive[1].transaction==tx) end
assert(clock.posts == 0 and DB.spent == 107 and DB.buyCount == 7 and DB.counts == counts and not DB.receipts)
'''.replace("KIND", kind).replace("TOTAL", "215" if kind == "buy" else "0"))

    def test_manual_browse_cannot_bypass_exhausted_retry_interval(self):
        self.check_lua(HOOKS + r'''
DB.config.rules = {rule()}
ensureScanCycle(false)
S.readRecoveryCount = 2
S.op = {kind="search",id=3371,key={itemID=3371},pages=0,deadline=99}
tick()
local due = S.readDeferredUntil
AH.SendBrowseQuery({})
clock.now = 103; tick()
assert(S.running and S.phase == "idle" and not S.send and S.readRecoveryCount == 3)
clock.now = due; tick()
assert(S.send.kind == "owned" and S.readRecoveryCount == 0 and not S.readDeferredUntil)
''')

    def test_deferred_owned_refresh_stays_idle_without_rearming_actions(self):
        self.check_lua(HOOKS + r'''
DB.config.rules = {rule()}
ensureScanCycle(false)
S.readRecoveryCount = 2
S.op = {kind="search",id=3371,key={itemID=3371},pages=0,deadline=99}
tick()
local due = S.readDeferredUntil
requestOwned("scan")
assert(S.running and S.phase == "idle" and not S.pending and not S.armed and not S.op and not S.send)
assert(S.readDeferredUntil == due and S.readRecoveryCount == 3)
clock.now = 116; tick()
assert(S.running and S.phase == "idle" and not S.pending and not S.op and not S.send)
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

    def test_all_available_query_entrypoints_yield_unsubmitted_work(self):
        self.check_lua(HOOKS + r'''
for _, name in ipairs({"SendSearchQuery","SendSellSearchQuery","SendBrowseQuery","QueryOwnedAuctions",
    "RequestMoreCommoditySearchResults","RequestMoreItemSearchResults","RequestMoreBrowseResults"}) do
    setPending({kind="sell",itemId=3371,qty=1,price=10,generation=1})
    local action = S.pending.actionId
    AH[name]({itemID=3371})
    assert(not S.pending and S.cancelledReadActionId == action and S.running)
    assert(S.lastResult.actionId == action and S.lastResult.status == "not_sent")
end
''')

    def test_submitted_verification_keeps_absolute_deadline(self):
        self.check_lua(HOOKS + r'''
local tx = pendingSell()
local counts = DB.counts
owned({})
beginSellVerification()
AH.SendSearchQuery({itemID=3372})
tick()
assert(DB.transaction == tx and clock.queries == 1 and S.verify)
clock.now = 108; tick()
assert(not DB.transaction and not DB.unknown and S.running and not S.verify)
assert(DB.unconfirmedSell.transaction == tx and DB.unconfirmedSell.status == "unconfirmed")
assert(clock.posts == 0 and DB.spent == 107 and DB.buyCount == 7 and DB.counts == counts and not DB.receipts)
''')

    def test_quote_timeout_reports_same_action_not_sent(self):
        self.check_lua(r'''
local clock = verificationClock()
S.op = {kind="quote",intent={actionId="7"},deadline=99}
S.armedActions["7"] = true
tick()
assert(S.running and not DB.transaction and not DB.unknown)
assert(S.lastResult.actionId == "7" and S.lastResult.status == "not_sent")
assert(S.cancelledReadActionId == "7" and S.readResume)
''')

    def test_item_result_requires_complete_item_key(self):
        self.check_lua(r'''
C_Item = {GetItemInfo=function() return "fixture",nil,nil,nil,nil,nil,nil,1 end}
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

    def test_owned_updates_during_manual_browse_do_not_restart_queries(self):
        self.check_lua(HOOKS + r'''
local reads = 0
refreshOwnedCache = function() reads = reads + 1; return true, true end
AH.SendBrowseQuery({})
onEvent("OWNED_AUCTIONS_UPDATED")
assert(reads == 0 and not S.send and S.readResume and S.running)
''')

    def test_send_error_releases_our_query_marker(self):
        self.check_lua(HOOKS + r'''
readRequest("search",function() error("fixture") end,{id=3371,key={itemID=3371},pages=0})
assert(not pcall(tick))
AH.SendBrowseQuery({})
assert(snapshot().manualBusy and not S.op and S.readResume)
''')


if __name__ == "__main__":
    unittest.main()
