"""Full-market collection and assistant exclusion in the real addon with inert APIs.

No client, account/config file, SavedVariables, transaction or network is used.
"""
import unittest

import tests.test_market_lua as base
from tests.test_fair_scheduling import HELPERS


FIXTURE = r'''
local marketState = marketFixtureState()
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
Market.installHook()
local function wire(action, extra, request)
    command("WAA1|" .. (request or action) .. "|" .. action .. (extra and "|" .. extra or ""), true, true)
end
local function beginMarket(id)
    wire("MARKETSTART", nil, id or "scan1")
    assert(marketState.status == "queued")
    Market.tick()
    assert(marketState.status == "scanning" and requests == 1)
end
local function finishMarket()
    onEvent("REPLICATE_ITEM_LIST_UPDATE")
    clock.now = clock.now + 2
    Market.tick()
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class AuctionMarketLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(HELPERS + base.MARKET_STATE_FIXTURE + FIXTURE + body)

    def test_aggregates_all_ids_fractional_unit_buyout_without_private_names(self):
        self.check_lua(r'''
data = {auction(99,101,3,"ordinary"), auction(7,700,100,"commodity"), auction(99,99,3,"ordinary"),
    auction(2,0,1,"bid-only"), auction(1,2,1,"sold",true,1)}
beginMarket(); finishMarket()
assert(marketState.status == "complete" and marketState.itemCount == 3 and marketState.rowCount == 5)
local value = snapshot()
assert(value.telemetry.marketVersion == 1)
assert(value.auctionMarket.version == 2)
assert(value.auctionMarket.items[1].itemId == 2 and value.auctionMarket.items[1].price == nil and value.auctionMarket.items[1].quantity == 1)
assert(value.auctionMarket.items[2].itemId == 7 and value.auctionMarket.items[2].price == 7 and value.auctionMarket.items[2].quantity == 100)
assert(value.auctionMarket.items[3].price == 33 and value.auctionMarket.items[3].quantity == 6)
assert(not json(value.auctionMarket):find("private",1,true))
assert(not DB.marketResult and not DB.auctionMarket)
data[3].price = 102
assert(marketState.rows[3].price == 33)
''')

    def test_fractional_copper_and_missing_name_are_preserved(self):
        self.check_lua(r'''
data = {auction(99,101,3)}
beginMarket(); finishMarket()
assert(marketState.rows[1].price == 101/3 and marketState.rows[1].name == "")
''')

    def test_stable_id_order_and_bounded_paging_with_strict_scan_id(self):
        self.check_lua(r'''
for i=600,1,-1 do data[#data+1] = auction(i,i) end
beginMarket(); finishMarket()
assert(marketState.status == "complete")
local first = Market.snapshot()
assert(first.pageCount == 3 and #first.items == 256 and first.items[1].itemId == 1)
S.error = "preserved"
wire("MARKETPAGE","scan1|2","page2")
assert(S.ack == "page2" and S.error == "preserved" and marketState.page == 2)
assert(#Market.snapshot().items == 256 and Market.snapshot().items[1].itemId == 257)
wire("MARKETPAGE","scan1|3","page3")
assert(#Market.snapshot().items == 88 and Market.snapshot().items[88].itemId == 600)
wire("MARKETPAGE","wrong|1","badpage")
assert(marketState.page == 3 and S.ack == "page3")
wire("MARKETPAGE","scan1|4","badpage2")
assert(marketState.page == 3 and S.ack == "page3")
wire("MARKETEND","wrong","badend")
assert(marketState.status == "complete")
S.error = "preserved-end"
wire("MARKETEND","scan1","end1")
assert(marketState.status == "idle" and #marketState.rows == 0 and S.error == "preserved-end")
''')

    def test_sort_resumes_after_time_and_row_limits_without_publishing_partial_results(self):
        self.check_lua(r'''
for i=1,1261 do
    local rank = 1 + (i*37)%1261
    data[i] = auction(10*rank+13, 2*rank, 2, "known")
end
debugprofilestop = function()
    local work = marketState.work
    return work and work.result and #work.result >= 257 and 10 or 0
end
beginMarket(); finishMarket()
Market.tick()
assert(#marketState.work.result == 257 and #Market.snapshot().items == 0)
Market.tick()
assert(#marketState.work.result == 1257 and #Market.snapshot().items == 0)
Market.tick()
assert(marketState.status == "complete" and #marketState.rows == 1261)
for rank, item in ipairs(marketState.rows) do
    assert(item.itemId == 10*rank+13 and item.price == rank and item.quantity == 2)
end
''')

    def test_sort_progress_across_slow_frames_keeps_scan_alive(self):
        self.check_lua(r'''
for i=1,3500 do data[i] = auction(3501-i, 100, 2, "known") end
beginMarket(); finishMarket()
for i=1,3 do Market.tick() end
for i=1,3 do
    assert(#marketState.work.result == i*1000 and #Market.snapshot().items == 0)
    clock.now = clock.now + 21
    Market.tick()
end
assert(marketState.status == "complete" and #marketState.rows == 3500)
for rank, row in ipairs(marketState.rows) do assert(row.itemId == rank) end
''')

    def test_detail_updates_do_not_postpone_first_result_or_block_complete_prices(self):
        self.check_lua(r'''
data = {auction(10,50),auction(11,40,1,"",false)}
beginMarket()
onEvent("REPLICATE_ITEM_LIST_UPDATE")
clock.now = 101; onEvent("REPLICATE_ITEM_LIST_UPDATE")
clock.now = 102; Market.tick()
assert(marketState.status == "complete" and marketState.itemCount == 2 and marketState.metadataMissing == 1 and marketState.missingRows == 0)
''')

    def test_total_timeout_preserves_history_and_bounds_failed_retry(self):
        self.check_lua(r'''
data = {auction(10,50,1,"",false)}
data[1].price = nil
beginMarket(); finishMarket()
clock.now = 280; Market.tick()
assert(marketState.status == "error" and not Market.busy() and #marketState.rows == 0)
assert(Market.snapshot().retryAfter == 720)
wire("MARKETSTART",nil,"retry")
assert(marketState.status == "cooldown" and requests == 1)
assert(DB.marketLastRequestAt == 1000)
marketState.lastRequest = nil
assert(Market.snapshot().retryAfter == 720)
''')

    def test_no_unsolicited_or_stale_replication_event_starts_collection(self):
        self.check_lua(r'''
data = {auction(10,50)}
onEvent("REPLICATE_ITEM_LIST_UPDATE"); Market.tick()
assert(marketState.status == "idle" and requests == 0)
beginMarket()
wire("STOP",nil,"stop1")
onEvent("REPLICATE_ITEM_LIST_UPDATE"); clock.now=103; tick()
assert(marketState.status == "cancelled" and not Market.busy() and requests == 1)
assert(not S.running and S.automationStopped and not S.send and not S.op)
''')

    def test_ah_close_cancels_and_reopen_does_not_resume_collection(self):
        self.check_lua(r'''
S.running = false
data = {auction(10,50)}
beginMarket(); onEvent("REPLICATE_ITEM_LIST_UPDATE")
setAuctionHouseVisible(false)
assert(marketState.status == "cancelled")
clock.now=103; Market.tick(); setAuctionHouseVisible(true)
onEvent("REPLICATE_ITEM_LIST_UPDATE"); Market.tick()
assert(marketState.status == "cancelled" and requests == 1 and not Market.busy())
''')

    def test_manual_queries_do_not_pause_and_external_replication_cancels_own_generation(self):
        self.check_lua(r'''
hooksecurefunc = function(object,name,callback)
    local original = object[name]
    object[name] = function(...) original(...); callback(...) end
end
AH.SendBrowseQuery = function() end
Market.installHook()
data = {auction(10,50)}
beginMarket()
assert(marketState.status == "scanning")
AH.SendBrowseQuery({})
assert(marketState.status == "scanning" and not S.readResume and not snapshot().manualBusy)
marketState.status, marketState.scanId = "queued", "second"
AH.ReplicateItems()
assert(marketState.status == "cancelled" and requests == 2 and Market.snapshot().retryAfter == 900)
onEvent("REPLICATE_ITEM_LIST_UPDATE"); clock.now=103; Market.tick()
assert(marketState.status == "cancelled")
''')

    def test_queue_waits_for_existing_operation_transaction_and_verification(self):
        self.check_lua(r'''
data = {auction(10,50)}
S.op = {kind="owned",deadline=110}
wire("MARKETSTART",nil,"scan1"); Market.tick()
assert(marketState.status == "queued" and requests == 0 and S.op)
S.op, DB.transaction = nil, {kind="sell"}; Market.tick()
assert(marketState.status == "queued" and DB.transaction)
DB.transaction, S.verify = nil, {}; Market.tick()
assert(marketState.status == "queued")
S.verify, DB.unknown = nil, true; Market.tick()
assert(marketState.status == "queued")
DB.unknown = nil; Market.tick()
assert(marketState.status == "scanning" and requests == 1)
''')

    def test_queue_blocks_new_pages_plans_and_actions_without_changing_run(self):
        self.check_lua(r'''
DB.config.rules = {rule()}
beginRun("original"); ensureScanCycle(false)
local run, cycle, spent, count = DB.run, DB.scanCycle, DB.spent, DB.buyCount
setPending({kind="sell",itemId=3371,qty=1,price=1,generation=1})
wire("MARKETSTART",nil,"scan1")
assert(marketState.status == "queued" and not S.pending and S.running)
readRequest("search",function() error("must not send") end,{})
requestOwned("scan"); startScan(); startTargetScan(3371); planAction(); executeAction()
assert(not S.op and not S.send and not S.pending)
assert(DB.run == run and DB.scanCycle == cycle and DB.spent == spent and DB.buyCount == count)
wire("MARKETEND","scan1","end1")
assert(S.running and S.readResume and S.marketRecheck and DB.run == run and DB.scanCycle == cycle)
planAction(); assert(not S.pending)
tick(); assert(S.send and S.send.kind == "owned" and not S.marketRecheck)
''')

    def test_queued_quote_confirmation_can_arm_submit_and_settle_normally(self):
        self.check_lua(r'''
clock = multi({rule({buyMax=30,sellEnabled=false})})
GetServerTime = function() return math.floor(900 + clock.now) end
fresh(3371,{row(10,100,3)}); planAction()
assert(S.pending.kind == "buy")
arm(); executeAction(); assert(S.op.kind == "quote")
wire("MARKETSTART",nil,"scan1"); Market.tick()
assert(marketState.status == "queued" and requests == 0)
onEvent("COMMODITY_PRICE_UPDATED",10,10)
assert(S.pending.kind == "confirm")
S.challenge = string.rep("c",32)
local action = S.pending.actionId
wire("ARM",action .. "|" .. S.session .. "|" .. S.challenge,"confirmarm")
assert(S.ack == "confirmarm" and S.armed == action)
executeAction()
assert(DB.transaction and DB.transaction.kind == "buy")
Market.tick(); assert(marketState.status == "queued")
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371)
assert(DB.transaction and DB.spent == 0)
GetMoney=function() return DB.transaction.moneyBefore-DB.transaction.total end
onEvent("PLAYER_MONEY")
assert(not DB.transaction and DB.spent == 10 and DB.buyCount == 1 and not S.pending)
Market.tick(); assert(marketState.status == "scanning" and requests == 1)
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
    assert(marketState.status == "scanning" and DB.config == before and not S.send and not S.op)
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
assert(marketState.status == "complete" and not S.running and S.automationStopped)
wire("MARKETEND","scan1","end1")
assert(not S.running and S.automationStopped and not S.readResume and not DB.run)
''')

    def test_paused_run_rejects_collection_without_changing_progress(self):
        self.check_lua(r'''
beginRun("run1"); pause(true)
local run, remaining = DB.run, DB.run.pauseRemaining
wire("MARKETSTART",nil,"scan1")
Market.tick()
assert(marketState.status == "error" and requests == 0 and DB.run == run and run.runPaused)
assert(run.pauseRemaining == remaining and not S.running and S.automationStopped)
''')

    def test_pause_and_hold_all_cancel_collection(self):
        for action in ("HOLDALL", "PAUSE", "STOP"):
            with self.subTest(action=action):
                self.check_lua(r'''
data = {auction(10,50)}
beginMarket(); finishMarket()
assert(marketState.status == "complete")
wire("''' + action + r'''",nil,"stop1")
onEvent("REPLICATE_ITEM_LIST_UPDATE"); clock.now=105; Market.tick()
assert(marketState.status == "cancelled" and not Market.busy() and #marketState.rows == 0 and not S.running)
''')

    def test_completed_lease_expires_and_preserves_run_while_resuming_read(self):
        self.check_lua(r'''
data = {auction(10,50)}
beginRun("run1"); local run=DB.run
beginMarket(); finishMarket()
clock.now=403; Market.tick()
assert(marketState.status == "cancelled" and not Market.busy() and DB.run == run and S.running and S.readResume)
assert(S.marketRecheck and not S.pending)
''')

    def test_scope_is_locale_independent_and_unknown_locations_never_mix(self):
        self.check_lua(r'''
local cityKey = Market.scope()
GetRealZoneText = function() return "不同语言城市名" end
assert(Market.scope() == cityKey)
C_Map.GetBestMapForUnit = function() return 71 end
local unknown1, label = Market.scope()
assert(unknown1 ~= cityKey and unknown1:find("unknown",1,true) and label:find("71",1,true))
GetSubZoneText = function() return "another house" end
assert(Market.scope() ~= unknown1)
UnitFactionGroup = function() return "Alliance" end
assert(Market.scope() ~= cityKey)
GetRealmName = function() return "" end
assert(Market.scope() == nil)
''')

    def test_market_location_change_cancels_without_mixed_rows(self):
        self.check_lua(r'''
data = {auction(10,50)}
beginMarket(); onEvent("REPLICATE_ITEM_LIST_UPDATE")
C_Map.GetBestMapForUnit = function() return 71 end
clock.now=102; Market.tick()
assert(marketState.status == "cancelled" and #marketState.rows == 0)
''')

    def test_empty_or_invalid_or_excessive_rows_never_commit_partial_result(self):
        self.check_lua(r'''
beginMarket(); finishMarket()
assert(marketState.status == "scanning" and #marketState.rows == 0)
AH.GetNumReplicateItems = function() return 2000001 end
Market.tick(); assert(marketState.status == "error" and #marketState.rows == 0)
''')
        self.check_lua(r'''
data = {auction(10,50),auction(11,-1)}
beginMarket(); finishMarket()
assert(marketState.status == "error" and #marketState.rows == 0 and marketState.itemCount == 0)
''')

    def test_row_count_must_remain_stable_after_reading(self):
        self.check_lua(r'''
data = {auction(10,50)}
local calls=0
AH.GetNumReplicateItems = function() calls=calls+1; return calls == 1 and 1 or 2 end
beginMarket(); finishMarket()
assert(marketState.status == "scanning" and not marketState.work and #marketState.rows == 0)
''')

    def test_detail_event_during_multi_batch_read_keeps_same_request_progress(self):
        self.check_lua(r'''
for i=1,4001 do data[i]=auction(i,100) end
beginMarket(); finishMarket()
assert(marketState.status == "scanning" and marketState.work.index == 1000)
local revision=marketState.revision
data[1].name="late-cached-name"
onEvent("REPLICATE_ITEM_LIST_UPDATE")
assert(marketState.work and not marketState.work.dirty and marketState.work.index == 1000 and marketState.revision == revision)
clock.now=104; for i=1,20 do Market.tick() end
assert(marketState.status == "complete" and marketState.rows[1].price == 100 and marketState.itemCount == 4001)
''')

    def test_replication_exception_and_unknown_metadata_are_bounded_and_nonfatal(self):
        self.check_lua(r'''
AH.ReplicateItems = function() error("fixture failure") end
wire("MARKETSTART",nil,"scan1"); Market.tick()
assert(marketState.status == "error" and not Market.busy() and S.running and not S.fatalError)
''')
        self.check_lua(r'''
data={auction(10,50)}
AH.GetReplicateItemInfo = function() error("fixture failure") end
beginMarket(); finishMarket()
assert(marketState.status == "error" and not Market.busy() and S.running and not S.fatalError)
''')

    def test_ordinary_commodity_updates_cannot_finish_replication(self):
        self.check_lua(r'''
data={auction(10,50)}
beginMarket()
onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",3371)
onEvent("ITEM_SEARCH_RESULTS_UPDATED",{itemID=3371})
clock.now=105; Market.tick()
assert(marketState.status == "scanning" and not marketState.quietUntil and not S.send and not S.op)
''')

    def test_all_bid_only_list_preserves_quantity_without_inventing_buyout_price(self):
        self.check_lua(r'''
data={auction(10,0),auction(11,0)}
beginMarket(); finishMarket()
local result=Market.snapshot()
assert(result.status == "complete" and result.rowCount == 2 and result.itemCount == 2)
assert(result.pageCount == 1 and result.page == 1 and #result.items == 2)
assert(result.items[1].quantity == 1 and result.items[2].quantity == 1)
assert(result.items[1].price == nil and result.items[2].price == nil)
wire("MARKETPAGE","scan1|1","empty-page")
assert(S.ack == "empty-page")
''')

    def test_frame_slices_are_bounded_and_stale_callbacks_cannot_revive_after_stop(self):
        self.check_lua(r'''
local callbacks={}
C_Timer={After=function(delay,callback) assert(delay == 0); callbacks[#callbacks+1]=callback end}
for i=1,2001 do data[i]=auction(i,100) end
beginMarket(); finishMarket()
assert(marketState.work.index == 1000 and #callbacks == 1 and marketState.status == "scanning")
callbacks[1]()
assert(marketState.work.index == 2000 and #callbacks == 2)
assert(snapshot().marketBusy and snapshot().telemetry.marketBusy)
wire("STOP",nil,"stop1")
callbacks[2](); onEvent("REPLICATE_ITEM_LIST_UPDATE")
assert(marketState.status == "cancelled" and not marketState.work and #marketState.rows == 0 and not marketState.scheduled)
assert(not snapshot().marketBusy and not snapshot().telemetry.marketBusy)
''')

    def test_scope_and_name_size_limits_do_not_break_transport(self):
        self.check_lua(r'''
data={auction(10,30,1,string.rep("n",513))}
beginMarket(); finishMarket()
assert(marketState.status == "complete" and marketState.rows[1].name == "")
GetRealmName=function() return string.rep("r",256) end
GetRealZoneText=function() return string.rep("z",256) end
GetSubZoneText=function() return string.rep("s",256) end
C_Map.GetBestMapForUnit=function() return 71 end
assert(Market.scope() == nil)
''')

    def test_aggregate_item_limit_discards_the_whole_staging_result(self):
        self.check_lua(r'''
AH.GetNumReplicateItems=function() return 100001 end
AH.GetReplicateItemInfo=function(index)
    return "",nil,1,1,true,1,nil,0,0,10,0,nil,nil,nil,nil,0,index+1,true
end
beginMarket(); onEvent("REPLICATE_ITEM_LIST_UPDATE"); clock.now=102
for i=1,101 do Market.tick() end
assert(marketState.status == "error" and marketState.itemCount == 0 and #marketState.rows == 0 and not marketState.work)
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
local key=Market.scope()
local d=Market.scopeDiagnostic()
assert(key:find("normalized:reliable-normalized|",1,true))
assert(d.realmReady and d.scopeReady and d.realmType == "string")
assert(d.chosenSources.realm == "normalized_realm_name")
data={auction(10,30)}
beginMarket(); finishMarket()
assert(marketState.status == "complete")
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
local d=Market.scopeDiagnostic()
assert(not Market.scope() and not d.realmReady and not d.scopeReady and d.reason == "realm_unavailable")
assert(d.selectedRealmReady and d.cvarRealmReady and not d.realmIdReady)
wire("MARKETSTART",nil,"blocked-scope"); Market.tick()
assert(marketState.status == "error" and requests == 0 and Market.snapshot().retryAfter == 0 and not S.fatalError)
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
local known=Market.scope()
UnitFactionGroup=function() return nil end
UnitRace=function() error("must not guess from race") end
local key=Market.scope()
local d=Market.scopeDiagnostic()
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
local key,label=Market.scope()
assert(key == "forever:region:5:gameMode:123|Horde|faction")
local d=Market.scopeDiagnostic()
assert(d.foreverClient and not d.realmReady and d.identityReady and d.scopeReady)
assert(d.chosenSources.realm == "forever_region_game_mode" and d.reason == "ready")
assert(not json(d):find("123",1,true))
data={auction(10,30)}
beginMarket(); finishMarket()
assert(marketState.status == "complete" and marketState.marketKey == key)
''')

    def test_forever_scope_stays_stable_across_reload_and_physical_realm_changes(self):
        self.check_lua(r'''
GetBuildInfo=function() return "1.60.1","fixture-build","fixture-date",16001 end
GetCurrentRegion=function() return 5 end
C_GameRules={GetCurrentGameModeRecordID=function() return 123 end}
local original=Market.scope()
GetRealmName=function() return "different-physical-layer" end
GetNormalizedRealmName=function() return "different-normalized-layer" end
S.session="different-after-reload"
marketState.scopeInfo=nil
assert(Market.scope() == original)
GetRealmName=function() return "" end
GetNormalizedRealmName=function() return "" end
assert(Market.scope() == original)
''')

    def test_forever_scope_separates_regions_rulesets_factions_and_unknown_locations(self):
        self.check_lua(r'''
GetBuildInfo=function() return "1.60.1","fixture-build","fixture-date",16001 end
local region, mode=5,123
GetCurrentRegion=function() return region end
C_GameRules={GetCurrentGameModeRecordID=function() return mode end}
local first=Market.scope()
region=1; local otherRegion=Market.scope(); assert(otherRegion ~= first)
region=5; mode=124; assert(Market.scope() ~= first and Market.scope() ~= otherRegion)
mode=123; UnitFactionGroup=function() return "Alliance" end
assert(Market.scope() ~= first)
UnitFactionGroup=function() return "Horde" end
C_Map.GetBestMapForUnit=function() return 71 end
local unknown=Market.scope(); assert(unknown ~= first and unknown:find("unknown:",1,true))
GetSubZoneText=function() return "separate-unknown-house" end
assert(Market.scope() ~= unknown)
''')

    def test_forever_requires_nonsecret_region_and_ruleset_even_if_physical_realm_exists(self):
        self.check_lua(r'''
GetBuildInfo=function() return "1.60.1","fixture-build","fixture-date",16001 end
local region,mode=5,123
GetCurrentRegion=function() return region end
C_GameRules={GetCurrentGameModeRecordID=function() return mode end}
local secret={}
issecretvalue=function(value) return value == secret end
region=secret; assert(not Market.scope())
assert(Market.scopeDiagnostic().regionType == "secret" and marketState.scopeInfo.reason == "region_unavailable")
region=5; mode=secret; assert(not Market.scope())
assert(Market.scopeDiagnostic().gameModeType == "secret" and marketState.scopeInfo.reason == "game_mode_unavailable")
assert(marketState.scopeInfo.factionReady and marketState.scopeInfo.mapReady)
mode=0; assert(not Market.scope())
mode=nil; assert(not Market.scope())
mode="123"; assert(not Market.scope())
wire("MARKETSTART",nil,"blocked-mode"); Market.tick()
assert(marketState.status == "error" and requests == 0 and not S.fatalError)
''')

    def test_forever_route_does_not_activate_on_another_client_interface(self):
        self.check_lua(r'''
GetBuildInfo=function() return "12.1.5","fixture-build","fixture-date",120105 end
GetCurrentRegion=function() return 5 end
C_GameRules={GetCurrentGameModeRecordID=function() return 123 end}
local key=Market.scope()
assert(key == "fixture-realm|Horde|faction" and not marketState.scopeInfo.foreverClient)
GetRealmName=function() return "" end
assert(not Market.scope())
GetBuildInfo=function() return "1.60.1","fixture-build","fixture-date",16000 end
assert(not Market.scope() and not marketState.scopeInfo.foreverClient)
''')

    def test_forever_ruleset_switch_cancels_inflight_capture(self):
        self.check_lua(r'''
GetBuildInfo=function() return "1.60.1","fixture-build","fixture-date",16001 end
GetCurrentRegion=function() return 5 end
local mode=123
C_GameRules={GetCurrentGameModeRecordID=function() return mode end}
data={auction(10,30)}
beginMarket(); onEvent("REPLICATE_ITEM_LIST_UPDATE")
mode=124; clock.now=102; Market.tick()
assert(marketState.status == "cancelled" and #marketState.rows == 0 and not Market.busy())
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
wire("MARKETSTART",nil,"missing-boundary"); Market.tick()
assert(marketState.status == "error" and marketState.error:find("''' + expected + r'''",1,true))
assert(requests == 0 and not S.fatalError)
''')

    def test_metadata_missing_does_not_discard_complete_price_fields(self):
        self.check_lua(r'''
local loads=0
C_Item={RequestLoadItemDataByID=function(id) assert(id==10); loads=loads+1 end}
data={auction(10,30,1,"",false),auction(10,20,1,"",false)}
beginMarket(); finishMarket()
assert(marketState.status == "complete" and marketState.rows[1].price == 20 and marketState.missingRows == 0)
assert(Market.snapshot().priceMissing == 0 and Market.snapshot().metadataMissing == 2 and marketState.processedRows == 2)
''')

    def test_metadata_loading_stops_with_generation_and_does_not_send_late_requests(self):
        self.check_lua(r'''
local loads=0
C_Item={RequestLoadItemDataByID=function() loads=loads+1 end}
for i=1,40 do data[i]=auction(i,30,1,"",false) end
for i=1,40 do data[i].price=nil end
beginMarket(); finishMarket(); Market.tick()
assert(loads == 20)
wire("STOP",nil,"stop-loading")
for i=1,10 do clock.now=clock.now+1; Market.tick() end
onEvent("REPLICATE_ITEM_LIST_UPDATE")
assert(loads == 20 and not Market.busy() and not marketState.work and not marketState.loadQueue)
''')

    def test_real_millisecond_budget_limits_each_read_slice(self):
        self.check_lua(r'''
local elapsed=0
debugprofilestop=function() return elapsed end
for i=1,100 do data[i]=auction(i,30) end
local original=AH.GetReplicateItemInfo
AH.GetReplicateItemInfo=function(index) elapsed=elapsed+1; return original(index) end
beginMarket(); finishMarket()
assert(marketState.status == "scanning" and marketState.work.index == 10 and marketState.processedRows == 10)
Market.tick(); assert(marketState.work.index == 20 and elapsed == 20)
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
while marketState.status == "scanning" and frames<8500 do
    local before=marketState.loadRequests
    Market.tick()
    assert(marketState.loadRequests-before <= 20)
    clock.now=clock.now+0.02
    frames=frames+1
end
assert(marketState.status == "complete",marketState.error)
assert(marketState.rowCount == 256988 and marketState.processedRows == 256988 and marketState.missingRows == 0)
assert(marketState.itemCount == 5000 and marketState.loadRequests > 0 and marketState.loadRequests <= 2359)
for _,count in pairs(attempts) do assert(count == 1) end
for i=101,#loadTimes do assert(loadTimes[i]-loadTimes[i-100] >= 1) end
assert(marketState.rows[1].itemId == 1 and marketState.rows[5000].itemId == 5000)
''')

    def test_prices_complete_with_false_metadata_flags_and_cached_or_empty_names(self):
        self.check_lua(r'''
C_Item={GetItemNameByID=function(id) if id==10 then return "cached-item-name" end end}
data={auction(10,70,2,"",false),auction(11,0,1,"",false),auction(12,10,1,"",false,1),
    auction(13,33,1,"",false)}
beginMarket(); finishMarket()
assert(marketState.status == "complete" and marketState.rowCount == 4 and marketState.processedRows == 4 and marketState.itemCount == 3)
assert(Market.snapshot().priceMissing == 0 and Market.snapshot().metadataMissing == 4)
assert(marketState.rows[1].itemId == 10 and marketState.rows[1].price == 35 and marketState.rows[1].name == "cached-item-name")
assert(marketState.rows[2].itemId == 11 and marketState.rows[2].price == nil and marketState.rows[2].quantity == 1)
assert(marketState.rows[3].itemId == 13 and marketState.rows[3].name == "")
''')

    def test_true_price_missing_never_becomes_success_and_no_progress_is_bounded(self):
        self.check_lua(r'''
C_Item={GetItemNameByID=function() return "loaded-name-is-not-a-price" end,
    RequestLoadItemDataByID=function() end}
data={auction(10,30,1,"",false)}; data[1].price=nil
beginMarket(); finishMarket()
assert(marketState.status == "scanning" and Market.snapshot().priceMissing == 1 and marketState.processedRows == 0)
for i=1,10 do clock.now=102+i*5; Market.tick() end
assert(marketState.status == "scanning")
clock.now=163; Market.tick()
assert(marketState.status == "error" and marketState.error:find("60",1,true) and #marketState.rows == 0)
''')

    def test_invalid_sale_status_and_price_fields_cannot_be_classified(self):
        for bad in ("-1", "2", "0.5", '"0"', "math.huge"):
            with self.subTest(sale_status=bad):
                self.check_lua(r'''
data={auction(10,30,1,"",false)}
data[1].status=''' + bad + r'''
beginMarket(); finishMarket()
assert(marketState.status == "error" and #marketState.rows == 0 and marketState.itemCount == 0)
''')

    def test_progressing_price_processing_can_pass_180_seconds_but_remains_bounded(self):
        self.check_lua(r'''
for i=1,10001 do data[i]=auction(i,30,1,"",false) end
beginMarket(); finishMarket()
for i=1,7 do clock.now=102+i*25; Market.tick(); assert(marketState.status == "scanning") end
clock.now=302; Market.tick()
assert(marketState.status == "scanning" and marketState.processedRows >= 9000)
for i=1,30 do Market.tick() end
assert(marketState.status == "complete" and marketState.processedRows == 10001 and marketState.metadataMissing == 10001)
''')

    def test_first_server_data_timeout_and_absolute_lease_are_finite(self):
        self.check_lua(r'''
beginMarket()
clock.now=281; Market.tick()
assert(marketState.status == "error" and marketState.error:find("180",1,true) and not Market.busy())
''')
        self.check_lua(r'''
for i=1,10001 do data[i]=auction(i,30) end
beginMarket(); finishMarket()
marketState.lastProgress=699
clock.now=700; Market.tick()
assert(not Market.busy() and #marketState.rows == 0 and marketState.status ~= "complete")
''')

    def test_existing_original_or_cached_names_do_not_load_even_when_has_all_is_false(self):
        self.check_lua(r'''
local loads=0
C_Item={RequestLoadItemDataByID=function() loads=loads+1 end,
    GetItemNameByID=function(id) if id%2 == 0 then return "cached" end end}
for i=1,4001 do data[i]=auction(i,30,1,i%2==1 and "original" or "",false) end
beginMarket(); finishMarket()
for i=1,10 do Market.tick() end
assert(marketState.status == "complete" and marketState.metadataMissing == 4001 and loads == 0 and marketState.loadRequests == 0)
''')

    def test_queued_name_request_is_cancelled_if_cache_fills_before_send(self):
        self.check_lua(r'''
local cached,loads=false,0
C_Item={RequestLoadItemDataByID=function() loads=loads+1 end,
    GetItemNameByID=function() if cached then return "cached-now" end end}
data={auction(10,30)}
beginMarket(); finishMarket()
cached=true; Market.tick()
assert(loads == 0 and marketState.loadRequests == 0 and marketState.metadata[10].nameKnown and not marketState.metadata[10].queued)
''')

    def test_missing_price_still_loads_when_item_name_is_already_cached(self):
        self.check_lua(r'''
local loads=0
C_Item={GetItemNameByID=function() return "cached-name" end,
    RequestLoadItemDataByID=function() loads=loads+1; data[1].price=30 end}
data={auction(10,30,1,"original-name")}; data[1].price=nil
beginMarket(); finishMarket()
assert(marketState.status == "scanning" and marketState.missingRows == 1)
Market.tick()
assert(loads == 1 and marketState.status == "complete" and marketState.rows[1].price == 30)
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
beginMarket(); local revision=marketState.revision; finishMarket()
for i=1,10 do Market.tick() end
assert(marketState.status == "complete" and marketState.revision == revision and calls == 4001 and marketState.loadRequests == 0)
''')

    def test_list_temporarily_empty_discards_old_accumulator_before_same_count_returns(self):
        self.check_lua(r'''
for i=1,2001 do data[i]=auction(i,100,1,"present") end
beginMarket(); finishMarket()
assert(marketState.work and marketState.work.index==1000)
AH.GetNumReplicateItems=function() return 0 end
Market.tick()
assert(not marketState.work and marketState.processedRows==0 and marketState.rowCount==0 and marketState.status=="scanning")
data[1].price=3
AH.GetNumReplicateItems=function() return #data end
for i=1,10 do Market.tick() end
assert(marketState.status=="complete" and marketState.rows[1].price==3 and marketState.rowCount==2001)
''')

    def test_market_start_requires_successful_replicate_request_hook(self):
        self.check_lua(r'''
marketState.replicateHookInstalled=nil
hooksecurefunc=function() error("fixture hook installation failure") end
Market.installHook()
wire("MARKETSTART",nil,"unmonitored")
assert(marketState.status=="error" and requests==0 and not Market.busy() and not S.fatalError)
''')

    def test_optional_manual_refresh_queries_do_not_introduce_occupancy_pauses(self):
        for name in ("RefreshCommoditySearchResults", "RefreshItemSearchResults", "SearchForItemKeys", "SearchForFavorites"):
            with self.subTest(api=name):
                self.check_lua(r'''
AH.''' + name + r'''=function() end
Market.installHook()
data={auction(10,30)}
beginMarket(); AH.''' + name + r'''()
assert(marketState.status=="scanning" and Market.busy() and not snapshot().manualBusy)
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
assert(marketState.status=="scanning" and marketState.work.phase=="naming" and marketState.processedRows==2 and marketState.missingRows==0)
assert(marketState.nameMissing==2 and marketState.readStage=="loading")
Market.tick(); clock.now=102.4; Market.tick()
assert(marketState.status=="complete" and marketState.nameMissing==0 and loads==2 and reads==2 and requests==1)
assert(marketState.rows[1].name=="loaded-10" and marketState.rows[2].name=="loaded-11")
assert(marketState.rows[1].price==30 and marketState.rows[2].price==40 and marketState.observedAt==1000)
''')

    def test_name_tail_timeout_keeps_complete_prices_and_honest_empty_names(self):
        self.check_lua(r'''
local loads=0
C_Item={GetItemNameByID=function() return nil end,RequestLoadItemDataByID=function() loads=loads+1 end}
data={auction(10,30,1,"",false),auction(11,40,1,"",false)}
beginMarket(); finishMarket()
assert(marketState.work.nameDeadline==132 and marketState.nameMissing==2)
clock.now=131; Market.tick(); assert(marketState.status=="scanning")
clock.now=132; Market.tick()
assert(marketState.status=="complete" and marketState.itemCount==2 and marketState.nameMissing==2 and Market.snapshot().priceMissing==0)
assert(marketState.rows[1].name=="" and marketState.rows[2].name=="" and loads<=4)
''')

    def test_name_tail_uses_remaining_hard_budget_and_does_not_lose_valid_prices(self):
        self.check_lua(r'''
C_Item={GetItemNameByID=function() return nil end,RequestLoadItemDataByID=function() end}
data={auction(10,30,1,"",false)}
beginMarket(); marketState.deadline,marketState.leaseUntil=110,110; finishMarket()
assert(marketState.work.phase=="naming" and marketState.work.nameDeadline==110)
clock.now=110; Market.tick()
assert(marketState.status=="complete" and marketState.rows[1].price==30 and marketState.rows[1].name=="")
''')

    def test_stop_cancels_retained_name_tail_without_late_loading(self):
        for action in ("wire('STOP',nil,'stop-naming')", "wire('HOLDALL',nil,'hold-naming')", "wire('PAUSE',nil,'pause-naming')"):
            with self.subTest(action=action):
                self.check_lua(r'''
local loads=0
C_Item={GetItemNameByID=function() return nil end,RequestLoadItemDataByID=function() loads=loads+1 end}
data={auction(10,30,1,"",false)}
beginMarket(); finishMarket()
assert(marketState.work.phase=="naming")
''' + action + r'''
clock.now=140; Market.tick(); onEvent("REPLICATE_ITEM_LIST_UPDATE")
assert(marketState.status=="cancelled" and not marketState.work and not Market.busy() and loads==0 and #marketState.rows==0)
''')

    def test_name_tail_uses_sealed_prices_after_native_list_changes(self):
        self.check_lua(r'''
C_Item={GetItemNameByID=function() return nil end,RequestLoadItemDataByID=function() end}
data={auction(10,30,1,"",false)}
beginMarket(); finishMarket()
AH.GetNumReplicateItems=function() return 2 end
clock.now=132; Market.tick()
assert(marketState.status=="complete" and #marketState.rows==1 and marketState.rows[1].price==30 and marketState.rowCount==1 and not Market.busy())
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
assert(Market.active() and not Market.busy() and marketState.queryReleased and marketState.work.phase=="naming")
assert(snapshot().auctionMarket.queryReleased and not snapshot().marketBusy)
assert(S.running and S.readResume and S.marketRecheck and not item(3371).complete)
assert(DB.run==run and DB.scanCycle==cycle and cycle.nextDue==due and DB.spent==spent and DB.buyCount==count)
tick()
finishReads(clock)
assert(S.pending and S.pending.kind=="buy" and marketState.work.phase=="naming")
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
assert(DB.transaction and DB.spent==0)
GetMoney=function() return DB.transaction.moneyBefore-DB.transaction.total end
onEvent("PLAYER_MONEY")
assert(DB.spent==10 and DB.buyCount==1 and DB.run==run and Market.active() and not Market.busy())
assert(marketState.work.result[1].price==30)
''')

    def test_market_end_after_query_release_does_not_touch_helper_inflight_state(self):
        self.check_lua(r'''
data={auction(10,30,1,"known")}
beginMarket(); finishMarket()
assert(marketState.status=="complete" and marketState.queryReleased and Market.active() and not Market.busy())
local op={kind="search",id=3371,deadline=200}
S.op,S.readResume,S.marketRecheck,S.ownedComplete=op,false,false,true
local phase,notify=S.phase,S.notify
wire("MARKETEND","scan1","end-released")
assert(not Market.active() and not Market.busy() and #marketState.rows==0 and not Market.snapshot().queryReleased)
assert(S.op==op and S.readResume==false and S.marketRecheck==false and S.ownedComplete==true)
assert(S.phase==phase and S.notify==notify and S.running)
''')

    def test_sealed_result_survives_ah_close_scope_change_external_queries_and_paging(self):
        self.check_lua(r'''
S.running=false
AH.SendBrowseQuery=function() end
Market.installHook()
for i=1,600 do data[i]=auction(i,i,1,"known") end
beginMarket(); finishMarket()
local key,label=marketState.marketKey,marketState.marketLabel
assert(marketState.status=="complete" and marketState.queryReleased)
AH.GetNumReplicateItems=function() error("sealed snapshot must not inspect native list") end
AH.GetReplicateItemInfo=function() error("sealed snapshot must not inspect native rows") end
AH.SendBrowseQuery({}); AH.ReplicateItems()
GetRealmName=function() return "another-current-market" end
setAuctionHouseVisible(false)
Market.tick()
wire("MARKETPAGE","scan1|2","sealed-page2")
assert(marketState.status=="complete" and marketState.marketKey==key and marketState.marketLabel==label and marketState.page==2)
assert(Market.snapshot().items[1].itemId==257 and Market.snapshot().items[1].price==257)
assert(not Market.busy() and Market.active() and S.ah==false and not S.fatalError)
''')

    def test_name_tail_is_independent_of_native_cache_and_market_identity_after_sealing(self):
        self.check_lua(r'''
S.running=false
local names={}
C_Item={GetItemNameByID=function(id) return names[id] end,
    RequestLoadItemDataByID=function(id) names[id]="resolved-name" end}
AH.RefreshItemSearchResults=function() end
Market.installHook()
data={auction(10,30,1,"",false)}
beginMarket(); finishMarket()
local key=marketState.marketKey
assert(marketState.queryReleased and marketState.work.phase=="naming")
AH.GetNumReplicateItems=function() error("no native dependency") end
AH.GetReplicateItemInfo=function() error("no native dependency") end
AH.RefreshItemSearchResults({}); AH.ReplicateItems()
GetRealmName=function() return "different-market" end
setAuctionHouseVisible(false)
Market.tick(); clock.now=102.4; Market.tick()
assert(marketState.status=="complete" and marketState.rows[1].price==30 and marketState.rows[1].name=="resolved-name")
assert(marketState.marketKey==key and not S.fatalError and marketState.queryReleased and not Market.busy())
''')

    def test_new_market_start_cannot_overwrite_untransferred_sealed_result(self):
        self.check_lua(r'''
data={auction(10,30,1,"known")}
beginMarket(); finishMarket()
local rows=marketState.rows
marketState.lastRequest,DB.marketLastRequestAt=nil,nil
wire("MARKETSTART",nil,"overwrite-attempt")
assert(Market.active() and not Market.busy() and marketState.scanId=="scan1" and marketState.rows==rows and marketState.rows[1].price==30)
assert(S.ack~="overwrite-attempt" and requests==1)
wire("MARKETEND","scan1","old-end")
wire("MARKETSTART",nil,"next-scan")
assert(marketState.status=="queued" and marketState.scanId=="next-scan" and Market.busy() and not marketState.queryReleased)
''')

    def test_sealed_prices_are_copied_out_of_scan_accumulator(self):
        self.check_lua(r'''
C_Item={GetItemNameByID=function() return nil end,RequestLoadItemDataByID=function() end}
for i=1,1001 do data[i]=auction(i,100,1,"",false) end
beginMarket(); finishMarket()
local acc=marketState.work.acc
for i=1,4 do Market.tick() end
assert(marketState.queryReleased and marketState.work.phase=="naming" and marketState.work.acc==nil)
acc[1].price=9999; data[1].price=1
assert(marketState.work.result[1].price==100)
clock.now=132; Market.tick()
assert(marketState.status=="complete" and marketState.rows[1].price==100)
''')

    def test_fatal_stop_cancels_retained_snapshot_and_late_name_callbacks(self):
        self.check_lua(r'''
local loads=0
C_Item={GetItemNameByID=function() return nil end,RequestLoadItemDataByID=function() loads=loads+1 end}
data={auction(10,30,1,"",false)}
beginMarket(); finishMarket()
assert(marketState.queryReleased and Market.active() and not Market.busy())
fail("fixture-fatal-stop",false)
clock.now=140; Market.tick(); onEvent("REPLICATE_ITEM_LIST_UPDATE")
assert(marketState.status=="cancelled" and not Market.active() and not marketState.work and not marketState.metadata and loads==0)
assert(not S.running and S.fatalError and #marketState.rows==0)
''')

    def test_retained_lease_expiry_does_not_interrupt_resumed_helper(self):
        self.check_lua(r'''
data={auction(10,30,1,"known")}
beginMarket(); finishMarket()
local op={kind="owned",deadline=500}
S.op,S.readResume,S.marketRecheck,S.ownedComplete=op,false,false,true
marketState.leaseUntil=103
clock.now=104; Market.tick()
assert(not Market.active() and not Market.busy() and #marketState.rows==0)
assert(S.op==op and S.readResume==false and S.marketRecheck==false and S.ownedComplete and S.running)
''')


if __name__ == "__main__":
    unittest.main()
