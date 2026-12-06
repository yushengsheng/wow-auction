"""Full-market collection and assistant exclusion in the real addon with inert APIs.

No client, account/config file, SavedVariables, transaction or network is used.
"""
import unittest

import test_market_lua as base
from test_fair_scheduling import HELPERS


FIXTURE = r'''
local clock = verificationClock()
GetServerTime = function() return math.floor(900 + clock.now) end
GetRealmName = function() return "fixture-realm" end
UnitFactionGroup = function() return "Horde" end
GetRealZoneText = function() return "fixture-zone" end
GetSubZoneText = function() return "fixture-subzone" end
C_Map = {GetBestMapForUnit = function() return 85 end}
GetCurrentKeyBoardFocus = function() return nil end
local data, requests = {}, 0
local function auction(id, price, count, name, ready, status)
    return {id=id, price=price, count=count or 1, name=name or "", ready=ready ~= false, status=status or 0}
end
AH.ReplicateItems = function() requests = requests + 1 end
AH.GetNumReplicateItems = function() return #data end
AH.GetReplicateItemInfo = function(index)
    local r = assert(data[index+1], "index must be zero-based")
    return r.name, nil, r.count, 1, true, 1, nil, 0, 0, r.price, 0, "private-bidder", "private-bidder-full",
        "private-owner", "private-owner-full", r.status, r.id, r.ready
end
AH.IsThrottledMessageSystemReady = function() return true end
hooksecurefunc=function(object,name,callback)
    local original=object[name]
    object[name]=function(...) original(...); callback(...) end
end
installReadHooks()
local function wire(action, extra, request)
    command("WAA1|" .. (request or action) .. "|" .. action .. (extra and "|" .. extra or ""), true, true)
end
local function beginMarket(id)
    wire("MARKETSTART", nil, id or "scan1")
    assert(M.status == "queued")
    M.tick()
    assert(M.status == "scanning" and requests == 1)
end
local function finishMarket()
    onEvent("REPLICATE_ITEM_LIST_UPDATE")
    clock.now = clock.now + 2
    M.tick()
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class AuctionMarketLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(HELPERS + FIXTURE + body)

    def test_aggregates_all_ids_fractional_unit_buyout_without_private_names(self):
        self.check_lua(r'''
data = {auction(99,101,3,"ordinary"), auction(7,700,100,"commodity"), auction(99,99,3,"ordinary"),
    auction(2,0,1,"bid-only"), auction(1,2,1,"sold",true,1)}
beginMarket(); finishMarket()
assert(M.status == "complete" and M.itemCount == 2 and M.rowCount == 5)
local value = snapshot()
assert(value.telemetry.marketVersion == 1)
assert(value.auctionMarket.items[1].itemId == 7 and value.auctionMarket.items[1].price == 7)
assert(value.auctionMarket.items[2].price == 33)
assert(not json(value.auctionMarket):find("private",1,true))
assert(not DB.marketResult and not DB.auctionMarket)
data[3].price = 102
assert(M.rows[2].price == 33)
''')

    def test_fractional_copper_and_missing_name_are_preserved(self):
        self.check_lua(r'''
data = {auction(99,101,3)}
beginMarket(); finishMarket()
assert(M.rows[1].price == 101/3 and M.rows[1].name == "")
''')

    def test_stable_id_order_and_bounded_paging_with_strict_scan_id(self):
        self.check_lua(r'''
for i=600,1,-1 do data[#data+1] = auction(i,i) end
beginMarket(); finishMarket()
assert(M.status == "complete")
local first = M.snapshot()
assert(first.pageCount == 3 and #first.items == 256 and first.items[1].itemId == 1)
S.error = "preserved"
wire("MARKETPAGE","scan1|2","page2")
assert(S.ack == "page2" and S.error == "preserved" and M.page == 2)
assert(#M.snapshot().items == 256 and M.snapshot().items[1].itemId == 257)
wire("MARKETPAGE","scan1|3","page3")
assert(#M.snapshot().items == 88 and M.snapshot().items[88].itemId == 600)
wire("MARKETPAGE","wrong|1","badpage")
assert(M.page == 3 and S.ack == "page3")
wire("MARKETPAGE","scan1|4","badpage2")
assert(M.page == 3 and S.ack == "page3")
wire("MARKETEND","wrong","badend")
assert(M.status == "complete")
S.error = "preserved-end"
wire("MARKETEND","scan1","end1")
assert(M.status == "idle" and #M.rows == 0 and S.error == "preserved-end")
''')

    def test_detail_updates_do_not_postpone_first_result_or_block_complete_prices(self):
        self.check_lua(r'''
data = {auction(10,50),auction(11,40,1,"",false)}
beginMarket()
onEvent("REPLICATE_ITEM_LIST_UPDATE")
clock.now = 101; onEvent("REPLICATE_ITEM_LIST_UPDATE")
clock.now = 102; M.tick()
assert(M.status == "complete" and M.itemCount == 2 and M.metadataMissing == 1 and M.missingRows == 0)
''')

    def test_total_timeout_preserves_history_and_bounds_failed_retry(self):
        self.check_lua(r'''
data = {auction(10,50,1,"",false)}
data[1].price = nil
beginMarket(); finishMarket()
clock.now = 280; M.tick()
assert(M.status == "error" and not M.busy() and #M.rows == 0)
assert(M.retryAfter() == 720)
wire("MARKETSTART",nil,"retry")
assert(M.status == "cooldown" and requests == 1)
assert(DB.marketLastRequestAt == 1000)
M.lastRequest = nil
assert(M.retryAfter() == 720)
''')

    def test_no_unsolicited_or_stale_replication_event_starts_collection(self):
        self.check_lua(r'''
data = {auction(10,50)}
onEvent("REPLICATE_ITEM_LIST_UPDATE"); M.tick()
assert(M.status == "idle" and requests == 0)
beginMarket()
wire("STOP",nil,"stop1")
onEvent("REPLICATE_ITEM_LIST_UPDATE"); clock.now=103; tick()
assert(M.status == "cancelled" and not M.busy() and requests == 1)
assert(not S.running and S.automationStopped and not S.send and not S.op)
''')

    def test_ah_close_cancels_and_reopen_does_not_resume_collection(self):
        self.check_lua(r'''
S.running = false
data = {auction(10,50)}
beginMarket(); onEvent("REPLICATE_ITEM_LIST_UPDATE")
setAuctionHouseVisible(false)
assert(M.status == "cancelled")
clock.now=103; M.tick(); setAuctionHouseVisible(true)
onEvent("REPLICATE_ITEM_LIST_UPDATE"); M.tick()
assert(M.status == "cancelled" and requests == 1 and not M.busy())
''')

    def test_manual_queries_and_external_replication_cancel_own_generation(self):
        self.check_lua(r'''
hooksecurefunc = function(object,name,callback)
    local original = object[name]
    object[name] = function(...) original(...); callback(...) end
end
AH.SendBrowseQuery = function() end
installReadHooks()
data = {auction(10,50)}
beginMarket()
assert(M.status == "scanning")
AH.SendBrowseQuery({})
assert(M.status == "cancelled" and S.readResume)
M.status, M.scanId = "queued", "second"
AH.ReplicateItems()
assert(M.status == "cancelled" and requests == 2 and M.retryAfter() == 900)
onEvent("REPLICATE_ITEM_LIST_UPDATE"); clock.now=103; M.tick()
assert(M.status == "cancelled")
''')

    def test_queue_waits_for_existing_operation_transaction_and_verification(self):
        self.check_lua(r'''
data = {auction(10,50)}
S.op = {kind="owned",deadline=110}
wire("MARKETSTART",nil,"scan1"); M.tick()
assert(M.status == "queued" and requests == 0 and S.op)
S.op, DB.transaction = nil, {kind="sell"}; M.tick()
assert(M.status == "queued" and DB.transaction)
DB.transaction, S.verify = nil, {}; M.tick()
assert(M.status == "queued")
S.verify, DB.unknown = nil, true; M.tick()
assert(M.status == "queued")
DB.unknown = nil; M.tick()
assert(M.status == "scanning" and requests == 1)
''')

    def test_queue_blocks_new_pages_plans_and_actions_without_changing_run(self):
        self.check_lua(r'''
DB.config.rules = {rule()}
beginRun("original"); ensureScanCycle(false)
local run, cycle, spent, count = DB.run, DB.scanCycle, DB.spent, DB.buyCount
setPending({kind="sell",itemId=3371,qty=1,price=1,generation=1})
wire("MARKETSTART",nil,"scan1")
assert(M.status == "queued" and not S.pending and S.running)
readRequest("search",function() error("must not send") end,{})
requestOwned("scan"); startScan(); startTargetScan(3371); planAction(); executeAction()
assert(not S.op and not S.send and not S.pending)
assert(DB.run == run and DB.scanCycle == cycle and DB.spent == spent and DB.buyCount == count)
wire("MARKETEND","scan1","end1")
assert(S.running and S.readResume and M.recheck and DB.run == run and DB.scanCycle == cycle)
planAction(); assert(not S.pending)
tick(); assert(S.send and S.send.kind == "owned" and not M.recheck)
''')

    def test_queued_quote_confirmation_can_arm_submit_and_settle_normally(self):
        self.check_lua(r'''
clock = multi({rule({buyMax=30,sellEnabled=false})})
GetServerTime = function() return math.floor(900 + clock.now) end
fresh(3371,{row(10,100,3)}); planAction()
assert(S.pending.kind == "buy")
arm(); executeAction(); assert(S.op.kind == "quote")
wire("MARKETSTART",nil,"scan1"); M.tick()
assert(M.status == "queued" and requests == 0)
onEvent("COMMODITY_PRICE_UPDATED",10,10)
assert(S.pending.kind == "confirm")
S.challenge = string.rep("c",32)
local action = S.pending.actionId
wire("ARM",action .. "|" .. S.session .. "|" .. S.challenge,"confirmarm")
assert(S.ack == "confirmarm" and S.armed == action)
executeAction()
assert(DB.transaction and DB.transaction.kind == "buy")
M.tick(); assert(M.status == "queued")
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371)
assert(not DB.transaction and DB.spent == 10 and DB.buyCount == 1 and not S.pending)
M.tick(); assert(M.status == "scanning" and requests == 1)
''')

    def test_unsubmitted_candidates_are_not_recorded_as_failed_transactions(self):
        self.check_lua(r'''
DB.config.rules = {rule()}
setPending({kind="sell",itemId=3371,qty=1,price=5,generation=1})
local action=S.pending.actionId
S.armedActions[action], S.armed = true, action
wire("MARKETSTART",nil,"scan1")
assert(not S.pending and not S.armed and S.lastResult.status == "not_sent")
assert(not DB.transaction and not DB.unknown and not DB.failedAttempts and DB.spent == 0 and DB.buyCount == 0)
''')

    def test_active_scan_rejects_helper_mutation_commands_and_arms(self):
        self.check_lua(r'''
data = {auction(10,50)}
beginMarket()
local before = DB.config
for _,line in ipairs({"CONFIG|30|0|", "SCAN", "RECHECK", "START", "RESUME|run", "RESET", "CANCELNEW|123", "RECOVER"}) do
    wire(line,nil,"blocked"..#line)
    assert(M.status == "scanning" and DB.config == before and not S.send and not S.op)
end
setPending({kind="confirm",itemId=3371,qty=1,price=1})
wire("ARM",S.pending.actionId,"blockedarm")
assert(not S.armed)
executeAction(); assert(not DB.transaction)
''')

    def test_initial_stopped_assistant_can_collect_without_resuming_it(self):
        self.check_lua(r'''
S.running, S.automationStopped = false, true
data = {auction(10,50)}
beginMarket(); finishMarket()
assert(M.status == "complete" and not S.running and S.automationStopped)
wire("MARKETEND","scan1","end1")
assert(not S.running and S.automationStopped and not S.readResume and not DB.run)
''')

    def test_paused_run_rejects_collection_without_changing_progress(self):
        self.check_lua(r'''
beginRun("run1"); pause(true)
local run, remaining = DB.run, DB.run.pauseRemaining
wire("MARKETSTART",nil,"scan1")
M.tick()
assert(M.status == "error" and requests == 0 and DB.run == run and run.runPaused)
assert(run.pauseRemaining == remaining and not S.running and S.automationStopped)
''')

    def test_pause_and_hold_all_cancel_collection(self):
        for action in ("HOLDALL", "PAUSE", "STOP"):
            with self.subTest(action=action):
                self.check_lua(r'''
data = {auction(10,50)}
beginMarket(); finishMarket()
assert(M.status == "complete")
wire("''' + action + r'''",nil,"stop1")
onEvent("REPLICATE_ITEM_LIST_UPDATE"); clock.now=105; M.tick()
assert(M.status == "cancelled" and not M.busy() and #M.rows == 0 and not S.running)
''')

    def test_completed_lease_expires_and_preserves_run_while_resuming_read(self):
        self.check_lua(r'''
data = {auction(10,50)}
beginRun("run1"); local run=DB.run
beginMarket(); finishMarket()
clock.now=403; M.tick()
assert(M.status == "cancelled" and not M.busy() and DB.run == run and S.running and S.readResume)
assert(M.recheck and not S.pending)
''')

    def test_scope_is_locale_independent_and_unknown_locations_never_mix(self):
        self.check_lua(r'''
local cityKey = M.scope()
GetRealZoneText = function() return "不同语言城市名" end
assert(M.scope() == cityKey)
C_Map.GetBestMapForUnit = function() return 71 end
local unknown1, label = M.scope()
assert(unknown1 ~= cityKey and unknown1:find("unknown",1,true) and label:find("71",1,true))
GetSubZoneText = function() return "another house" end
assert(M.scope() ~= unknown1)
UnitFactionGroup = function() return "Alliance" end
assert(M.scope() ~= cityKey)
GetRealmName = function() return "" end
assert(M.scope() == nil)
''')

    def test_market_location_change_cancels_without_mixed_rows(self):
        self.check_lua(r'''
data = {auction(10,50)}
beginMarket(); onEvent("REPLICATE_ITEM_LIST_UPDATE")
C_Map.GetBestMapForUnit = function() return 71 end
clock.now=102; M.tick()
assert(M.status == "cancelled" and #M.rows == 0)
''')

    def test_empty_or_invalid_or_excessive_rows_never_commit_partial_result(self):
        self.check_lua(r'''
beginMarket(); finishMarket()
assert(M.status == "scanning" and #M.rows == 0)
AH.GetNumReplicateItems = function() return 2000001 end
M.tick(); assert(M.status == "error" and #M.rows == 0)
''')
        self.check_lua(r'''
data = {auction(10,50),auction(11,-1)}
beginMarket(); finishMarket()
assert(M.status == "error" and #M.rows == 0 and M.itemCount == 0)
''')

    def test_row_count_must_remain_stable_after_reading(self):
        self.check_lua(r'''
data = {auction(10,50)}
local calls=0
AH.GetNumReplicateItems = function() calls=calls+1; return calls == 1 and 1 or 2 end
beginMarket(); finishMarket()
assert(M.status == "scanning" and not M.work and #M.rows == 0)
''')

    def test_detail_event_during_multi_batch_read_keeps_same_request_progress(self):
        self.check_lua(r'''
for i=1,4001 do data[i]=auction(i,100) end
beginMarket(); finishMarket()
assert(M.status == "scanning" and M.work.index == 1000)
local revision=M.revision
data[1].name="late-cached-name"
onEvent("REPLICATE_ITEM_LIST_UPDATE")
assert(M.work and not M.work.dirty and M.work.index == 1000 and M.revision == revision)
clock.now=104; for i=1,20 do M.tick() end
assert(M.status == "complete" and M.rows[1].price == 100 and M.itemCount == 4001)
''')

    def test_replication_exception_and_unknown_metadata_are_bounded_and_nonfatal(self):
        self.check_lua(r'''
AH.ReplicateItems = function() error("fixture failure") end
wire("MARKETSTART",nil,"scan1"); M.tick()
assert(M.status == "error" and not M.busy() and S.running and not S.fatalError)
''')
        self.check_lua(r'''
data={auction(10,50)}
AH.GetReplicateItemInfo = function() error("fixture failure") end
beginMarket(); finishMarket()
assert(M.status == "error" and not M.busy() and S.running and not S.fatalError)
''')

    def test_ordinary_commodity_updates_cannot_finish_replication(self):
        self.check_lua(r'''
data={auction(10,50)}
beginMarket()
onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",3371)
onEvent("ITEM_SEARCH_RESULTS_UPDATED",{itemID=3371})
clock.now=105; M.tick()
assert(M.status == "scanning" and not M.quietUntil and not S.send and not S.op)
''')

    def test_all_bid_only_list_has_a_complete_empty_page(self):
        self.check_lua(r'''
data={auction(10,0),auction(11,0)}
beginMarket(); finishMarket()
local result=M.snapshot()
assert(result.status == "complete" and result.rowCount == 2 and result.itemCount == 0)
assert(result.pageCount == 1 and result.page == 1 and #result.items == 0)
wire("MARKETPAGE","scan1|1","empty-page")
assert(S.ack == "empty-page")
''')

    def test_frame_slices_are_bounded_and_stale_callbacks_cannot_revive_after_stop(self):
        self.check_lua(r'''
local callbacks={}
C_Timer={After=function(delay,callback) assert(delay == 0); callbacks[#callbacks+1]=callback end}
for i=1,2001 do data[i]=auction(i,100) end
beginMarket(); finishMarket()
assert(M.work.index == 1000 and #callbacks == 1 and M.status == "scanning")
callbacks[1]()
assert(M.work.index == 2000 and #callbacks == 2)
assert(snapshot().marketBusy and snapshot().telemetry.marketBusy)
wire("STOP",nil,"stop1")
callbacks[2](); onEvent("REPLICATE_ITEM_LIST_UPDATE")
assert(M.status == "cancelled" and not M.work and #M.rows == 0 and not M.scheduled)
assert(not snapshot().marketBusy and not snapshot().telemetry.marketBusy)
''')

    def test_scope_and_name_size_limits_do_not_break_transport(self):
        self.check_lua(r'''
data={auction(10,30,1,string.rep("n",513))}
beginMarket(); finishMarket()
assert(M.status == "complete" and M.rows[1].name == "")
GetRealmName=function() return string.rep("r",256) end
GetRealZoneText=function() return string.rep("z",256) end
GetSubZoneText=function() return string.rep("s",256) end
C_Map.GetBestMapForUnit=function() return 71 end
assert(M.scope() == nil)
''')

    def test_aggregate_item_limit_discards_the_whole_staging_result(self):
        self.check_lua(r'''
AH.GetNumReplicateItems=function() return 100001 end
AH.GetReplicateItemInfo=function(index)
    return "",nil,1,1,true,1,nil,0,0,10,0,nil,nil,nil,nil,0,index+1,true
end
beginMarket(); onEvent("REPLICATE_ITEM_LIST_UPDATE"); clock.now=102
for i=1,101 do M.tick() end
assert(M.status == "error" and M.itemCount == 0 and #M.rows == 0 and not M.work)
''')

    def test_scope_diagnostic_exports_only_static_flags_and_no_identifying_values(self):
        self.check_lua(r'''
GetNormalizedRealmName=function() return "private-normalized" end
SelectedRealmName=function() return "private-selected" end
GetRealmID=function() return 123456 end
GetCVar=function(key) assert(key == "realmName"); return "private-cvar" end
GetCurrentRegion=function() return 5 end
C_GameRules={GetCurrentGameModeRecordID=function() return 123 end}
local d=snapshot().telemetry.marketScopeDiag
assert(d.version == 1 and d.realmReady and d.factionReady and d.mapReady and d.scopeReady)
assert(d.realmApi and d.realmType == "string" and d.factionApi and d.factionType == "string")
assert(d.selectedRealmReady and d.realmIdReady and d.cvarRealmReady and d.regionReady and d.gameModeReady)
assert(d.chosenSources.realm == "get_realm_name" and d.chosenSources.faction == "unit_faction_group")
local text=json(d)
assert(not text:find("private",1,true) and not text:find("fixture",1,true) and not text:find("123456",1,true))
assert(not text:find("Horde",1,true) and not text:find("85",1,true))
''')

    def test_empty_realm_can_use_nonempty_normalized_realm_as_separate_identity(self):
        self.check_lua(r'''
GetRealmName=function() return "" end
GetNormalizedRealmName=function() return "reliable-normalized" end
local key=M.scope()
local d=M.scopeDiagnostic()
assert(key:find("normalized:reliable-normalized|",1,true))
assert(d.realmReady and d.scopeReady and d.realmType == "string")
assert(d.chosenSources.realm == "normalized_realm_name")
data={auction(10,30)}
beginMarket(); finishMarket()
assert(M.status == "complete")
''')

    def test_empty_realm_does_not_use_character_surname_or_unverified_candidates(self):
        self.check_lua(r'''
GetRealmName=function() return "" end
GetNormalizedRealmName=function() return "" end
SelectedRealmName=function() return "selected-is-only-a-probe" end
GetRealmID=function() return 0 end
GetCVar=function() return "unverified-cvar" end
UnitName=function() error("must not query player name") end
UnitFullName=function() error("must not query player surname") end
UnitGUID=function() error("must not query identity") end
local d=M.scopeDiagnostic()
assert(not M.scope() and not d.realmReady and not d.scopeReady and d.reason == "realm_unavailable")
assert(d.selectedRealmReady and d.cvarRealmReady and not d.realmIdReady)
wire("MARKETSTART",nil,"blocked-scope"); M.tick()
assert(M.status == "error" and requests == 0 and M.retryAfter() == 0 and not S.fatalError)
''')

    def test_throwing_or_secret_apis_are_safely_classified_without_stopping_assistant(self):
        self.check_lua(r'''
GetRealmName=function() error("private-error-text") end
SelectedRealmName=function() error("private-selected-error") end
local secret={}
GetNormalizedRealmName=function() return secret end
issecretvalue=function(value) return value == secret end
local d=snapshot().telemetry.marketScopeDiag
assert(d.realmType == "error" and d.selectedRealmType == "error" and d.normalizedRealmType == "secret")
assert(not d.realmReady and not d.scopeReady and S.running and not S.fatalError)
assert(not json(d):find("private",1,true))
''')

    def test_unknown_faction_is_isolated_without_inference_from_race_or_location(self):
        self.check_lua(r'''
local known=M.scope()
UnitFactionGroup=function() return nil end
UnitRace=function() error("must not guess from race") end
local key=M.scope()
local d=M.scopeDiagnostic()
assert(key ~= known and key:find("|unknown|unknown:",1,true))
assert(d.realmReady and not d.factionReady and d.scopeReady and d.chosenSources.faction == "unknown")
''')

    def test_forever_realmless_client_uses_region_and_ruleset_for_complete_collection(self):
        self.check_lua(r'''
GetBuildInfo=function() return "1.60.1","fixture-build","fixture-date",16001 end
GetRealmName=function() return "" end
GetNormalizedRealmName=function() return "" end
SelectedRealmName=function() return "" end
GetRealmID=function() return 0 end
GetCurrentRegion=function() return 5 end
C_GameRules={GetCurrentGameModeRecordID=function() return 123 end}
local key,label=M.scope()
assert(key == "forever:region:5:gameMode:123|Horde|faction")
local d=M.scopeDiagnostic()
assert(d.foreverClient and not d.realmReady and d.identityReady and d.scopeReady)
assert(d.chosenSources.realm == "forever_region_game_mode" and d.reason == "ready")
assert(not json(d):find("123",1,true))
data={auction(10,30)}
beginMarket(); finishMarket()
assert(M.status == "complete" and M.marketKey == key)
''')

    def test_forever_scope_stays_stable_across_reload_and_physical_realm_changes(self):
        self.check_lua(r'''
GetBuildInfo=function() return "1.60.1","fixture-build","fixture-date",16001 end
GetCurrentRegion=function() return 5 end
C_GameRules={GetCurrentGameModeRecordID=function() return 123 end}
local original=M.scope()
GetRealmName=function() return "different-physical-layer" end
GetNormalizedRealmName=function() return "different-normalized-layer" end
S.session="different-after-reload"
M.scopeInfo=nil
assert(M.scope() == original)
GetRealmName=function() return "" end
GetNormalizedRealmName=function() return "" end
assert(M.scope() == original)
''')

    def test_forever_scope_separates_regions_rulesets_factions_and_unknown_locations(self):
        self.check_lua(r'''
GetBuildInfo=function() return "1.60.1","fixture-build","fixture-date",16001 end
local region, mode=5,123
GetCurrentRegion=function() return region end
C_GameRules={GetCurrentGameModeRecordID=function() return mode end}
local first=M.scope()
region=1; local otherRegion=M.scope(); assert(otherRegion ~= first)
region=5; mode=124; assert(M.scope() ~= first and M.scope() ~= otherRegion)
mode=123; UnitFactionGroup=function() return "Alliance" end
assert(M.scope() ~= first)
UnitFactionGroup=function() return "Horde" end
C_Map.GetBestMapForUnit=function() return 71 end
local unknown=M.scope(); assert(unknown ~= first and unknown:find("unknown:",1,true))
GetSubZoneText=function() return "separate-unknown-house" end
assert(M.scope() ~= unknown)
''')

    def test_forever_requires_nonsecret_region_and_ruleset_even_if_physical_realm_exists(self):
        self.check_lua(r'''
GetBuildInfo=function() return "1.60.1","fixture-build","fixture-date",16001 end
local region,mode=5,123
GetCurrentRegion=function() return region end
C_GameRules={GetCurrentGameModeRecordID=function() return mode end}
local secret={}
issecretvalue=function(value) return value == secret end
region=secret; assert(not M.scope())
assert(M.scopeDiagnostic().regionType == "secret" and M.scopeInfo.reason == "region_unavailable")
region=5; mode=secret; assert(not M.scope())
assert(M.scopeDiagnostic().gameModeType == "secret" and M.scopeInfo.reason == "game_mode_unavailable")
assert(M.scopeInfo.factionReady and M.scopeInfo.mapReady)
mode=0; assert(not M.scope())
mode=nil; assert(not M.scope())
mode="123"; assert(not M.scope())
wire("MARKETSTART",nil,"blocked-mode"); M.tick()
assert(M.status == "error" and requests == 0 and not S.fatalError)
''')

    def test_forever_route_does_not_activate_on_another_client_interface(self):
        self.check_lua(r'''
GetBuildInfo=function() return "12.1.5","fixture-build","fixture-date",120105 end
GetCurrentRegion=function() return 5 end
C_GameRules={GetCurrentGameModeRecordID=function() return 123 end}
local key=M.scope()
assert(key == "fixture-realm|Horde|faction" and not M.scopeInfo.foreverClient)
GetRealmName=function() return "" end
assert(not M.scope())
GetBuildInfo=function() return "1.60.1","fixture-build","fixture-date",16000 end
assert(not M.scope() and not M.scopeInfo.foreverClient)
''')

    def test_forever_ruleset_switch_cancels_inflight_capture(self):
        self.check_lua(r'''
GetBuildInfo=function() return "1.60.1","fixture-build","fixture-date",16001 end
GetCurrentRegion=function() return 5 end
local mode=123
C_GameRules={GetCurrentGameModeRecordID=function() return mode end}
data={auction(10,30)}
beginMarket(); onEvent("REPLICATE_ITEM_LIST_UPDATE")
mode=124; clock.now=102; M.tick()
assert(M.status == "cancelled" and #M.rows == 0 and not M.busy())
''')

    def test_market_scope_failures_report_the_actual_missing_boundary(self):
        for setting, expected in (
            ("GetCurrentRegion=function() return 0 end", "游戏地区"),
            ("C_GameRules.GetCurrentGameModeRecordID=function() return 0 end", "规则集"),
            ("C_Map=nil; GetRealZoneText=function() return '' end; GetSubZoneText=function() return '' end", "拍卖地点"),
        ):
            with self.subTest(boundary=expected):
                self.check_lua(r'''
GetBuildInfo=function() return "1.60.1","fixture-build","fixture-date",16001 end
GetCurrentRegion=function() return 5 end
C_GameRules={GetCurrentGameModeRecordID=function() return 123 end}
''' + setting + r'''
wire("MARKETSTART",nil,"missing-boundary"); M.tick()
assert(M.status == "error" and M.error:find("''' + expected + r'''",1,true))
assert(requests == 0 and not S.fatalError)
''')

    def test_metadata_missing_does_not_discard_complete_price_fields(self):
        self.check_lua(r'''
local loads=0
C_Item={RequestLoadItemDataByID=function(id) assert(id==10); loads=loads+1 end}
data={auction(10,30,1,"",false),auction(10,20,1,"",false)}
beginMarket(); finishMarket()
assert(M.status == "complete" and M.rows[1].price == 20 and M.missingRows == 0)
assert(M.snapshot().priceMissing == 0 and M.snapshot().metadataMissing == 2 and M.processedRows == 2)
''')

    def test_metadata_loading_stops_with_generation_and_does_not_send_late_requests(self):
        self.check_lua(r'''
local loads=0
C_Item={RequestLoadItemDataByID=function() loads=loads+1 end}
for i=1,40 do data[i]=auction(i,30,1,"",false) end
for i=1,40 do data[i].price=nil end
beginMarket(); finishMarket(); M.tick()
assert(loads == 20)
wire("STOP",nil,"stop-loading")
for i=1,10 do clock.now=clock.now+1; M.tick() end
onEvent("REPLICATE_ITEM_LIST_UPDATE")
assert(loads == 20 and not M.busy() and not M.work and not M.loadQueue)
''')

    def test_real_millisecond_budget_limits_each_read_slice(self):
        self.check_lua(r'''
local elapsed=0
debugprofilestop=function() return elapsed end
for i=1,100 do data[i]=auction(i,30) end
local original=AH.GetReplicateItemInfo
AH.GetReplicateItemInfo=function(index) elapsed=elapsed+1; return original(index) end
beginMarket(); finishMarket()
assert(M.status == "scanning" and M.work.index == 10 and M.processedRows == 10)
M.tick(); assert(M.work.index == 20 and elapsed == 20)
''')

    def test_live_scale_metadata_stream_revalidates_all_rows_and_deduplicates_loads(self):
        self.check_lua(r'''
local loaded,attempts={},{}
local loadTimes={}
C_Item={RequestLoadItemDataByID=function(id)
    attempts[id]=(attempts[id] or 0)+1
    loaded[id]=true
    loadTimes[#loadTimes+1]=clock.now
    onEvent("REPLICATE_ITEM_LIST_UPDATE")
end, GetItemNameByID=function(id) if id>2359 or loaded[id] then return "cached-name" end end}
AH.GetNumReplicateItems=function() return 256988 end
AH.GetReplicateItemInfo=function(index)
    local id=index%5000+1
    local ready=id>2359 or loaded[id] == true
    return "",nil,1,1,true,1,nil,0,0,id+10,0,nil,nil,nil,nil,0,id,ready
end
beginMarket(); onEvent("REPLICATE_ITEM_LIST_UPDATE"); clock.now=102
local frames=0
while M.status == "scanning" and frames<8500 do
    local before=M.loadRequests
    M.tick()
    assert(M.loadRequests-before <= 20)
    clock.now=clock.now+0.02
    frames=frames+1
end
assert(M.status == "complete",M.error)
assert(M.rowCount == 256988 and M.processedRows == 256988 and M.missingRows == 0)
assert(M.itemCount == 5000 and M.loadRequests > 0 and M.loadRequests <= 2359)
for _,count in pairs(attempts) do assert(count == 1) end
for i=101,#loadTimes do assert(loadTimes[i]-loadTimes[i-100] >= 1) end
assert(M.rows[1].itemId == 1 and M.rows[5000].itemId == 5000)
''')

    def test_prices_complete_with_false_metadata_flags_and_cached_or_empty_names(self):
        self.check_lua(r'''
C_Item={GetItemNameByID=function(id) if id==10 then return "cached-item-name" end end}
data={auction(10,70,2,"",false),auction(11,0,1,"",false),auction(12,10,1,"",false,1),
    auction(13,33,1,"",false)}
beginMarket(); finishMarket()
assert(M.status == "complete" and M.rowCount == 4 and M.processedRows == 4 and M.itemCount == 2)
assert(M.snapshot().priceMissing == 0 and M.snapshot().metadataMissing == 4)
assert(M.rows[1].itemId == 10 and M.rows[1].price == 35 and M.rows[1].name == "cached-item-name")
assert(M.rows[2].itemId == 13 and M.rows[2].name == "")
''')

    def test_true_price_missing_never_becomes_success_and_no_progress_is_bounded(self):
        self.check_lua(r'''
C_Item={GetItemNameByID=function() return "loaded-name-is-not-a-price" end,
    RequestLoadItemDataByID=function() end}
data={auction(10,30,1,"",false)}; data[1].price=nil
beginMarket(); finishMarket()
assert(M.status == "scanning" and M.snapshot().priceMissing == 1 and M.processedRows == 0)
for i=1,10 do clock.now=102+i*5; M.tick() end
assert(M.status == "scanning")
clock.now=163; M.tick()
assert(M.status == "error" and M.error:find("60",1,true) and #M.rows == 0)
''')

    def test_invalid_sale_status_and_price_fields_cannot_be_classified(self):
        for bad in ("-1", "2", "0.5", '"0"', "math.huge"):
            with self.subTest(sale_status=bad):
                self.check_lua(r'''
data={auction(10,30,1,"",false)}
data[1].status=''' + bad + r'''
beginMarket(); finishMarket()
assert(M.status == "error" and #M.rows == 0 and M.itemCount == 0)
''')

    def test_progressing_price_processing_can_pass_180_seconds_but_remains_bounded(self):
        self.check_lua(r'''
for i=1,10001 do data[i]=auction(i,30,1,"",false) end
beginMarket(); finishMarket()
for i=1,7 do clock.now=102+i*25; M.tick(); assert(M.status == "scanning") end
clock.now=302; M.tick()
assert(M.status == "scanning" and M.processedRows >= 9000)
for i=1,30 do M.tick() end
assert(M.status == "complete" and M.processedRows == 10001 and M.metadataMissing == 10001)
''')

    def test_first_server_data_timeout_and_absolute_lease_are_finite(self):
        self.check_lua(r'''
beginMarket()
clock.now=281; M.tick()
assert(M.status == "error" and M.error:find("180",1,true) and not M.busy())
''')
        self.check_lua(r'''
for i=1,10001 do data[i]=auction(i,30) end
beginMarket(); finishMarket()
M.lastProgress=699
clock.now=700; M.tick()
assert(not M.busy() and #M.rows == 0 and M.status ~= "complete")
''')

    def test_existing_original_or_cached_names_do_not_load_even_when_has_all_is_false(self):
        self.check_lua(r'''
local loads=0
C_Item={RequestLoadItemDataByID=function() loads=loads+1 end,
    GetItemNameByID=function(id) if id%2 == 0 then return "cached" end end}
for i=1,4001 do data[i]=auction(i,30,1,i%2==1 and "original" or "",false) end
beginMarket(); finishMarket()
for i=1,10 do M.tick() end
assert(M.status == "complete" and M.metadataMissing == 4001 and loads == 0 and M.loadRequests == 0)
''')

    def test_queued_name_request_is_cancelled_if_cache_fills_before_send(self):
        self.check_lua(r'''
local cached,loads=false,0
C_Item={RequestLoadItemDataByID=function() loads=loads+1 end,
    GetItemNameByID=function() if cached then return "cached-now" end end}
data={auction(10,30)}
beginMarket(); M.queueMetadata(10,clock.now,false)
cached=true; M.tick()
assert(loads == 0 and M.loadRequests == 0 and M.metadata[10].nameKnown and not M.metadata[10].queued)
''')

    def test_missing_price_still_loads_when_item_name_is_already_cached(self):
        self.check_lua(r'''
local loads=0
C_Item={GetItemNameByID=function() return "cached-name" end,
    RequestLoadItemDataByID=function() loads=loads+1; data[1].price=30 end}
data={auction(10,30,1,"original-name")}; data[1].price=nil
beginMarket(); finishMarket()
assert(M.status == "scanning" and M.missingRows == 1)
M.tick()
assert(loads == 1 and M.status == "complete" and M.rows[1].price == 30)
''')

    def test_same_request_detail_events_for_every_row_do_not_restart_generation(self):
        self.check_lua(r'''
local calls=0
C_Item={GetItemNameByID=function() return "cached" end,RequestLoadItemDataByID=function() error("not needed") end}
for i=1,4001 do data[i]=auction(i,30,1,"",false) end
local original=AH.GetReplicateItemInfo
AH.GetReplicateItemInfo=function(index)
    calls=calls+1
    onEvent("REPLICATE_ITEM_LIST_UPDATE")
    return original(index)
end
beginMarket(); local revision=M.revision; finishMarket()
for i=1,10 do M.tick() end
assert(M.status == "complete" and M.revision == revision and calls == 4001 and M.loadRequests == 0)
''')

    def test_list_temporarily_empty_discards_old_accumulator_before_same_count_returns(self):
        self.check_lua(r'''
for i=1,2001 do data[i]=auction(i,100,1,"present") end
beginMarket(); finishMarket()
assert(M.work and M.work.index==1000)
AH.GetNumReplicateItems=function() return 0 end
M.tick()
assert(not M.work and M.processedRows==0 and M.rowCount==0 and M.status=="scanning")
data[1].price=3
AH.GetNumReplicateItems=function() return #data end
for i=1,10 do M.tick() end
assert(M.status=="complete" and M.rows[1].price==3 and M.rowCount==2001)
''')

    def test_market_start_requires_successful_replicate_request_hook(self):
        self.check_lua(r'''
readHooks.ReplicateItems=nil
M.replicateHookInstalled=nil
hooksecurefunc=function() error("fixture hook installation failure") end
installReadHooks()
wire("MARKETSTART",nil,"unmonitored")
assert(M.status=="error" and requests==0 and not M.busy() and not S.fatalError)
''')

    def test_optional_manual_refresh_queries_cancel_market_capture(self):
        for name in ("RefreshCommoditySearchResults", "RefreshItemSearchResults", "SearchForItemKeys", "SearchForFavorites"):
            with self.subTest(api=name):
                self.check_lua(r'''
AH.''' + name + r'''=function() end
installReadHooks()
data={auction(10,30)}
beginMarket(); AH.''' + name + r'''()
assert(M.status=="cancelled" and not M.busy())
''')

    def test_name_tail_drains_needed_requests_without_rereading_prices(self):
        self.check_lua(r'''
local names,loads,reads={},0,0
C_Item={GetItemNameByID=function(id) return names[id] end,
    RequestLoadItemDataByID=function(id)
        loads=loads+1; names[id]="loaded-"..id
        onEvent("REPLICATE_ITEM_LIST_UPDATE")
    end}
data={auction(10,30,1,"",false),auction(11,40,1,"",false)}
local original=AH.GetReplicateItemInfo
AH.GetReplicateItemInfo=function(index) reads=reads+1; return original(index) end
beginMarket(); finishMarket()
assert(M.status=="scanning" and M.work.phase=="naming" and M.processedRows==2 and M.missingRows==0)
assert(M.nameMissing==2 and M.readStage=="loading")
M.tick(); clock.now=102.4; M.tick()
assert(M.status=="complete" and M.nameMissing==0 and loads==2 and reads==2 and requests==1)
assert(M.rows[1].name=="loaded-10" and M.rows[2].name=="loaded-11")
assert(M.rows[1].price==30 and M.rows[2].price==40 and M.observedAt==1000)
''')

    def test_name_tail_timeout_keeps_complete_prices_and_honest_empty_names(self):
        self.check_lua(r'''
local loads=0
C_Item={GetItemNameByID=function() return nil end,RequestLoadItemDataByID=function() loads=loads+1 end}
data={auction(10,30,1,"",false),auction(11,40,1,"",false)}
beginMarket(); finishMarket()
assert(M.work.nameDeadline==132 and M.nameMissing==2)
clock.now=131; M.tick(); assert(M.status=="scanning")
clock.now=132; M.tick()
assert(M.status=="complete" and M.itemCount==2 and M.nameMissing==2 and M.snapshot().priceMissing==0)
assert(M.rows[1].name=="" and M.rows[2].name=="" and loads<=4)
''')

    def test_name_tail_uses_remaining_hard_budget_and_does_not_lose_valid_prices(self):
        self.check_lua(r'''
C_Item={GetItemNameByID=function() return nil end,RequestLoadItemDataByID=function() end}
data={auction(10,30,1,"",false)}
beginMarket(); M.deadline,M.leaseUntil=110,110; finishMarket()
assert(M.work.phase=="naming" and M.work.nameDeadline==110)
clock.now=110; M.tick()
assert(M.status=="complete" and M.rows[1].price==30 and M.rows[1].name=="")
''')

    def test_stop_cancels_retained_name_tail_without_late_loading(self):
        for action in ("wire('STOP',nil,'stop-naming')", "wire('HOLDALL',nil,'hold-naming')", "wire('PAUSE',nil,'pause-naming')"):
            with self.subTest(action=action):
                self.check_lua(r'''
local loads=0
C_Item={GetItemNameByID=function() return nil end,RequestLoadItemDataByID=function() loads=loads+1 end}
data={auction(10,30,1,"",false)}
beginMarket(); finishMarket()
assert(M.work.phase=="naming")
''' + action + r'''
clock.now=140; M.tick(); onEvent("REPLICATE_ITEM_LIST_UPDATE")
assert(M.status=="cancelled" and not M.work and not M.busy() and loads==0 and #M.rows==0)
''')

    def test_name_tail_uses_sealed_prices_after_native_list_changes(self):
        self.check_lua(r'''
C_Item={GetItemNameByID=function() return nil end,RequestLoadItemDataByID=function() end}
data={auction(10,30,1,"",false)}
beginMarket(); finishMarket()
AH.GetNumReplicateItems=function() return 2 end
clock.now=132; M.tick()
assert(M.status=="complete" and #M.rows==1 and M.rows[1].price==30 and M.rowCount==1 and not M.busy())
''')

    def test_query_channel_releases_before_name_tail_and_original_run_can_trade(self):
        self.check_lua(r'''
clock=multi({rule({buyMax=30,sellEnabled=false})})
C_Item.GetItemNameByID=function() return nil end
C_Item.RequestLoadItemDataByID=function() end
ensureScanCycle(false)
local run,cycle,spent,count=DB.run,DB.scanCycle,DB.spent,DB.buyCount
local due=cycle.nextDue
data={auction(10,30,1,"",false)}
beginMarket(); finishMarket()
assert(M.active() and not M.busy() and M.queryReleased and M.work.phase=="naming")
assert(snapshot().auctionMarket.queryReleased and not snapshot().marketBusy)
assert(S.running and S.readResume and M.recheck and not item(3371).complete)
assert(DB.run==run and DB.scanCycle==cycle and cycle.nextDue==due and DB.spent==spent and DB.buyCount==count)
tick()
finishReads(clock)
assert(S.pending and S.pending.kind=="buy" and M.work.phase=="naming")
S.challenge=string.rep("b",32)
local action=S.pending.actionId
wire("ARM",action.."|"..S.session.."|"..S.challenge,"released-buy")
assert(S.armed==action)
executeAction(); assert(S.op.kind=="quote")
onEvent("COMMODITY_PRICE_UPDATED",10,10)
assert(S.pending.kind=="confirm")
action=S.pending.actionId
wire("ARM",action.."|"..S.session.."|"..S.challenge,"released-confirm")
executeAction(); assert(DB.transaction and DB.transaction.kind=="buy")
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371)
assert(DB.spent==10 and DB.buyCount==1 and DB.run==run and M.active() and not M.busy())
assert(M.work.result[1].price==30)
''')

    def test_market_end_after_query_release_does_not_touch_helper_inflight_state(self):
        self.check_lua(r'''
data={auction(10,30,1,"known")}
beginMarket(); finishMarket()
assert(M.status=="complete" and M.queryReleased and M.active() and not M.busy())
local op={kind="search",id=3371,deadline=200}
S.op,S.readResume,M.recheck,S.ownedComplete=op,false,false,true
local phase,notify=S.phase,S.notify
wire("MARKETEND","scan1","end-released")
assert(not M.active() and not M.busy() and #M.rows==0 and not M.snapshot().queryReleased)
assert(S.op==op and S.readResume==false and M.recheck==false and S.ownedComplete==true)
assert(S.phase==phase and S.notify==notify and S.running)
''')

    def test_sealed_result_survives_ah_close_scope_change_external_queries_and_paging(self):
        self.check_lua(r'''
S.running=false
AH.SendBrowseQuery=function() end
installReadHooks()
for i=1,600 do data[i]=auction(i,i,1,"known") end
beginMarket(); finishMarket()
local key,label=M.marketKey,M.marketLabel
assert(M.status=="complete" and M.queryReleased)
AH.GetNumReplicateItems=function() error("sealed snapshot must not inspect native list") end
AH.GetReplicateItemInfo=function() error("sealed snapshot must not inspect native rows") end
AH.SendBrowseQuery({}); AH.ReplicateItems()
GetRealmName=function() return "another-current-market" end
setAuctionHouseVisible(false)
M.tick()
wire("MARKETPAGE","scan1|2","sealed-page2")
assert(M.status=="complete" and M.marketKey==key and M.marketLabel==label and M.page==2)
assert(M.snapshot().items[1].itemId==257 and M.snapshot().items[1].price==257)
assert(not M.busy() and M.active() and S.ah==false and not S.fatalError)
''')

    def test_name_tail_is_independent_of_native_cache_and_market_identity_after_sealing(self):
        self.check_lua(r'''
S.running=false
local names={}
C_Item={GetItemNameByID=function(id) return names[id] end,
    RequestLoadItemDataByID=function(id) names[id]="resolved-name" end}
AH.RefreshItemSearchResults=function() end
installReadHooks()
data={auction(10,30,1,"",false)}
beginMarket(); finishMarket()
local key=M.marketKey
assert(M.queryReleased and M.work.phase=="naming")
AH.GetNumReplicateItems=function() error("no native dependency") end
AH.GetReplicateItemInfo=function() error("no native dependency") end
AH.RefreshItemSearchResults({}); AH.ReplicateItems()
GetRealmName=function() return "different-market" end
setAuctionHouseVisible(false)
M.tick(); clock.now=102.4; M.tick()
assert(M.status=="complete" and M.rows[1].price==30 and M.rows[1].name=="resolved-name")
assert(M.marketKey==key and not S.fatalError and M.queryReleased and not M.busy())
''')

    def test_new_market_start_cannot_overwrite_untransferred_sealed_result(self):
        self.check_lua(r'''
data={auction(10,30,1,"known")}
beginMarket(); finishMarket()
local rows=M.rows
M.lastRequest,DB.marketLastRequestAt=nil,nil
wire("MARKETSTART",nil,"overwrite-attempt")
assert(M.active() and not M.busy() and M.scanId=="scan1" and M.rows==rows and M.rows[1].price==30)
assert(S.ack~="overwrite-attempt" and requests==1)
wire("MARKETEND","scan1","old-end")
wire("MARKETSTART",nil,"next-scan")
assert(M.status=="queued" and M.scanId=="next-scan" and M.busy() and not M.queryReleased)
''')

    def test_sealed_prices_are_copied_out_of_scan_accumulator(self):
        self.check_lua(r'''
C_Item={GetItemNameByID=function() return nil end,RequestLoadItemDataByID=function() end}
for i=1,1001 do data[i]=auction(i,100,1,"",false) end
beginMarket(); finishMarket()
local acc=M.work.acc
for i=1,4 do M.tick() end
assert(M.queryReleased and M.work.phase=="naming" and M.work.acc==nil)
acc[1].price=9999; data[1].price=1
assert(M.work.result[1].price==100)
clock.now=132; M.tick()
assert(M.status=="complete" and M.rows[1].price==100)
''')

    def test_fatal_stop_cancels_retained_snapshot_and_late_name_callbacks(self):
        self.check_lua(r'''
local loads=0
C_Item={GetItemNameByID=function() return nil end,RequestLoadItemDataByID=function() loads=loads+1 end}
data={auction(10,30,1,"",false)}
beginMarket(); finishMarket()
assert(M.queryReleased and M.active() and not M.busy())
fail("fixture-fatal-stop",false)
clock.now=140; M.tick(); onEvent("REPLICATE_ITEM_LIST_UPDATE")
assert(M.status=="cancelled" and not M.active() and not M.work and not M.metadata and loads==0)
assert(not S.running and S.fatalError and #M.rows==0)
''')

    def test_retained_lease_expiry_does_not_interrupt_resumed_helper(self):
        self.check_lua(r'''
data={auction(10,30,1,"known")}
beginMarket(); finishMarket()
local op={kind="owned",deadline=500}
S.op,S.readResume,M.recheck,S.ownedComplete=op,false,false,true
M.leaseUntil=103
clock.now=104; M.tick()
assert(not M.active() and not M.busy() and #M.rows==0)
assert(S.op==op and S.readResume==false and M.recheck==false and S.ownedComplete and S.running)
''')


if __name__ == "__main__":
    unittest.main()
