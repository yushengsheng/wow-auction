"""Native API readiness gates real Lua reads and actions without a local quota."""
import unittest

from tests import test_market_lua as base
from tests.test_serial_trade_lua import FIXTURE


READY_FIXTURE = FIXTURE + r'''
local function readySerial(rules)
    local clock=serial(rules)
    clock.ready,clock.quotes=true,0
    AH.IsThrottledMessageSystemReady=function() return clock.ready end
    AH.SendSearchQuery=function(key)
        assert(clock.ready,"search sent before API ready")
        clock.searches[#clock.searches+1]=key.itemID
    end
    AH.StartCommoditiesPurchase=function()
        assert(clock.ready,"purchase quote sent before API ready")
        clock.quotes=clock.quotes+1
    end
    AH.ConfirmCommoditiesPurchase=function()
        assert(clock.ready,"purchase sent before API ready")
        clock.buys=clock.buys+1
    end
    AH.PostCommodity=function()
        assert(clock.ready,"post sent before API ready")
        clock.posts=clock.posts+1
    end
    local queryOwned=AH.QueryOwnedAuctions
    AH.QueryOwnedAuctions=function(...)
        assert(clock.ready,"owned query sent before API ready")
        return queryOwned(...)
    end
    return clock
end
local function assertWaiting()
    assert(S.apiWaiting and S.phase=="waiting_api","ordinary busy must report API readiness wait")
    local execution=snapshot().execution
    assert(execution.stage=="wait_api","readiness wait must not report a cooldown")
    assert(not S.throttleUntil and not S.throttleResumeItem,"ordinary busy created a local cooldown")
    assert(execution.throttleRemaining==0)
end
local function waitApi(clock,seconds)
    local before=clock.now
    local searches,queries,quotes,buys,posts=#clock.searches,clock.queries,clock.quotes,clock.buys,clock.posts
    clock.ready=false
    tick(); assertWaiting()
    for elapsed=1,math.ceil(seconds) do
        clock.now=before+math.min(elapsed,seconds)
        tick(); assertWaiting()
        assert(#clock.searches==searches and clock.queries==queries,"read sent while API busy")
        assert(clock.quotes==quotes and clock.buys==buys and clock.posts==posts,"trade sent while API busy")
        assert(not DB.transaction,"waiting created a transaction")
    end
end
local function resumeApi(clock)
    clock.ready=true
    onEvent("AUCTION_HOUSE_THROTTLED_SYSTEM_READY")
    tick()
end
local function progressRead(clock)
    clock.now=clock.now+.05
    tick()
    if S.op and S.op.kind=="owned" then onEvent("OWNED_AUCTIONS_UPDATED")
    elseif S.op and S.op.kind=="search" then onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",S.op.id)
    else assert(not S.op,"unexpected submitted operation") end
end
local function beforeItemSearch(clock,id)
    for _=1,100 do
        if S.send and S.send.kind=="search" and S.send.extra.id==id then return end
        assert(S.scanActive,"one-shot completed before every configured item was read")
        progressRead(clock)
    end
    error("configured search was not queued")
end
local function oneShot(clock)
    S.running=false; DB.run=nil
    command("WAA1|readiness-one-shot|SCAN",true,true)
    assert(S.scanActive and not S.running)
end
local function fourRules()
    return {rule({buyMax=10}),rule({itemId=3372,buyMax=10}),
        rule({itemId=3373,buyMax=10}),rule({itemId=3374,buyMax=10})}
end
local function assertFourReadOnly(clock)
    assert(not S.running and not S.scanActive and not S.send and not S.op and not S.pending)
    assert(S.phase=="idle" and not S.apiWaiting and not DB.transaction)
    assert(#clock.searches==4,"one-shot lost or repeated a configured item")
    for index,id in ipairs({3371,3372,3373,3374}) do
        assert(clock.searches[index]==id and item(id).scanSeq==1 and item(id).complete)
    end
    assert(clock.quotes==0 and clock.buys==0 and clock.posts==0 and DB.spent==0)
end
local function readinessTimeout(message)
    return message:find("就绪") and (message:find("超时") or message:find("60秒") or message:find("120秒"))
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
class InterfaceReadyLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(READY_FIXTURE + body)

    def test_owned_change_while_queued_precedes_the_search(self):
        self.check_lua(r'''
local clock=readySerial(fourRules()); oneShot(clock)
beforeItemSearch(clock,3371)
waitApi(clock,1)
owned({ownRow(13,10,1)}); onEvent("OWNED_AUCTIONS_UPDATED")
assert(S.refreshNeeded[3371] and #clock.searches==0)
resumeApi(clock); reads(clock)
assertFourReadOnly(clock)
assert(not S.refreshNeeded[3371])
''')

    def test_four_item_one_shot_survives_long_busy_before_any_item(self):
        for index in range(1, 5):
            for seconds in (16.2, 31.2, 59.2, 65.2, 119.2):
                with self.subTest(item=index, seconds=seconds):
                    self.check_lua(r'''
local clock=readySerial(fourRules()); oneShot(clock)
beforeItemSearch(clock,''' + str(3370 + index) + r''')
local searched=#clock.searches
waitApi(clock,''' + str(seconds) + r''')
assert(S.scanActive and S.send and #clock.searches==searched and not S.pending)
resumeApi(clock); reads(clock); assertFourReadOnly(clock)
''')

    def test_one_shot_can_wait_again_before_each_of_four_items(self):
        self.check_lua(r'''
local clock=readySerial(fourRules()); oneShot(clock)
for index,seconds in ipairs({16.2,65.2,91.2,119.2}) do
    beforeItemSearch(clock,3370+index)
    waitApi(clock,seconds)
    assert(#clock.searches==index-1 and S.scanActive)
    clock.ready=true
    onEvent("AUCTION_HOUSE_THROTTLED_SYSTEM_READY")
    progressRead(clock)
end
reads(clock); assertFourReadOnly(clock)
''')

    def test_arbitrary_old_query_history_never_blocks_native_ready_requests(self):
        for count in (90, 900):
            with self.subTest(count=count):
                self.check_lua(r'''
local clock=readySerial({rule({buyMax=10,sellEnabled=false})})
S.queryTimes={}; for index=1,''' + str(count) + r''' do S.queryTimes[index]=clock.now end
beginSerial(clock)
assert(#clock.searches==1 and S.pending and S.pending.kind=="buy")
local tx=buy(clock)
assert(tx and clock.buys==1 and clock.quotes==1 and not S.apiWaiting and not S.throttleUntil)
''')

    def test_unattributed_transport_and_generic_errors_never_start_sixty_second_rest(self):
        for event in (
            "AUCTION_HOUSE_THROTTLED_MESSAGE_DROPPED",
            "AUCTION_HOUSE_THROTTLED_MESSAGE_QUEUED",
            "AUCTION_HOUSE_BROWSE_FAILURE",
            "UI_ERROR_MESSAGE",
        ):
            with self.subTest(event=event):
                self.check_lua(r'''
local clock=readySerial(fourRules()); clock.ready=false; oneShot(clock)
tick(); assertWaiting()
onEvent("''' + event + r'''",999,"ordinary unrelated error")
waitApi(clock,31.2)
assert(not S.throttleUntil and not S.throttleResumeItem and S.scanActive)
resumeApi(clock); reads(clock); assertFourReadOnly(clock)
''')

    def test_pause_and_stop_immediately_cancel_a_busy_one_shot(self):
        for operation in ("PAUSE", "HOLDALL", "STOP"):
            with self.subTest(operation=operation):
                self.check_lua(r'''
local clock=readySerial(fourRules()); clock.ready=false; oneShot(clock)
waitApi(clock,31.2)
command("WAA1|cancel-api-wait|''' + operation + r'''",true,true)
assert(not S.running and not S.scanActive and not S.apiWaiting and not S.apiResumeItem)
assert(not S.send and not S.op and not S.pending and not DB.transaction)
clock.now=clock.now+100; resumeApi(clock); reads(clock)
assert(#clock.searches==0 and clock.quotes==0 and clock.buys==0 and clock.posts==0)
''')

    def test_pending_action_waits_before_key_and_rechecks_after_ready(self):
        for direction in ("buy", "sell"):
            with self.subTest(direction=direction):
                rule = "rule({buyMax=10,sellEnabled=false})" if direction == "buy" else "rule({buyEnabled=false,filterEnabled=false})"
                self.check_lua(r'''
local clock=readySerial({''' + rule + r'''})
beginSerial(clock); assert(S.pending.kind=="''' + direction + r'''")
local oldAction=S.pending.actionId
waitApi(clock,31.2)
assert(clock.quotes==0 and clock.buys==0 and clock.posts==0)
resumeApi(clock)
if S.pending and S.pending.actionId==oldAction then
    arm(); executeAction()
    assert(not DB.transaction and clock.quotes==0 and clock.buys==0 and clock.posts==0,
        "stale action submitted after a long readiness wait")
end
reads(clock)
assert(S.pending and S.pending.kind=="''' + direction + r'''" and S.pending.actionId~=oldAction)
assert(#clock.searches==2 and not S.apiWaiting and item(3371).at==epoch())
assert(clock.quotes==0 and clock.buys==0 and clock.posts==0 and not DB.transaction)
''')

    def test_busy_action_key_race_retires_old_action_and_requires_fresh_read(self):
        for direction in ("buy", "sell", "confirm"):
            with self.subTest(direction=direction):
                rule = "rule({buyEnabled=false,filterEnabled=false})" if direction == "sell" else "rule({buyMax=10,sellEnabled=false})"
                quote = r'''
arm(); executeAction(); local p=S.op.intent
onEvent("COMMODITY_PRICE_UPDATED",10,p.qty*10)
''' if direction == "confirm" else ""
                self.check_lua(r'''
local clock=readySerial({''' + rule + r'''})
beginSerial(clock)
''' + quote + r'''
local oldAction=S.pending.actionId
arm(); clock.ready=false; executeAction()
assert(S.lastResult.actionId==oldAction and S.lastResult.status=="not_sent")
assert(not S.pending and not DB.transaction and S.apiResumeItem==3371)
assert(clock.buys==0 and clock.posts==0)
local quotes=clock.quotes
waitApi(clock,31.2)
assert(clock.quotes==quotes)
resumeApi(clock); reads(clock)
assert(S.pending and S.pending.actionId~=oldAction and S.pending.kind~="confirm")
assert(#clock.searches==2 and clock.buys==0 and clock.posts==0 and not DB.transaction)
''')

    def test_submitted_buy_confirms_by_money_delta_even_while_not_ready(self):
        self.check_lua(r'''
local clock=readySerial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local tx=buy(clock); clock.ready=false; tick()
assert(DB.transaction==tx and snapshot().execution.stage=="confirm")
paid(clock,tx.total)
assert(not DB.transaction and DB.spent==tx.total and counter(3371).bought==tx.qty)
assert(clock.buys==1 and clock.posts==0 and #DB.receipts==1)
''')

    def test_submitted_sell_confirms_by_bag_delta_even_while_not_ready(self):
        self.check_lua(r'''
local clock=readySerial({rule({buyEnabled=false,filterEnabled=false})}); beginSerial(clock)
arm(); executeAction(); local tx=assert(DB.transaction)
clock.ready=false; tick()
assert(DB.transaction==tx and snapshot().execution.stage=="confirm")
stock(199); onEvent("BAG_UPDATE_DELAYED")
assert(not DB.transaction and counter(3371).sold==tx.qty and #DB.receipts==1)
assert(clock.posts==1 and clock.buys==0)
''')

    def test_sent_request_keeps_its_ten_second_result_timeout(self):
        self.check_lua(r'''
local clock=readySerial(fourRules()); oneShot(clock)
tick(); local op=assert(S.op)
assert(op.kind=="owned" and op.deadline==clock.now+10)
clock.ready=false; clock.now=op.deadline+.1; tick()
assert(S.op~=op,"already sent request silently lost its result deadline")
assert(#clock.searches==0 and clock.quotes==0 and clock.buys==0 and clock.posts==0)
''')

    def test_frozen_not_ready_scan_expires_once_and_reports_error_until_a_new_scan(self):
        self.check_lua(r'''
local clock=readySerial(fourRules()); clock.ready=false; oneShot(clock)
tick(); assertWaiting()
local started=assert(S.apiWaitStarted)
local originalScan,queued=S.scan,S.send
for _,elapsed in ipairs({1,15.1,30.1,59.9,60.1,90.1,119.9}) do
    clock.now=started+elapsed; tick(); assertWaiting()
    assert(S.apiWaitStarted==started,"waiting deadline renewed without progress")
    assert(S.scanActive and S.send==queued and clock.queries==0 and #clock.searches==0)
    assert(S.error=="" and (not DB.failureArchive or #DB.failureArchive==0),"ordinary busy cancelled before 120 seconds")
    if elapsed>=90 then assert(S.notify:find("保留"),"long wait must keep a visible preservation notice") end
end
clock.now=started+122.1; tick(); tick()
assert(S.phase=="error" and S.error~="","failed one-shot must not look complete")
assert(readinessTimeout(S.error))
assert(not S.running and not S.scanActive and not S.send and not S.op and not S.pending)
assert(not S.apiWaiting and not S.apiWaitStarted and not S.apiResumeItem)
assert(S.scan==originalScan and snapshot().phase=="error")
assert(clock.queries==0 and #clock.searches==0 and clock.quotes==0 and clock.buys==0 and clock.posts==0)
clock.now=clock.now+100; resumeApi(clock)
assert(S.phase=="error" and not S.scanActive and clock.queries==0 and #clock.searches==0)
command("WAA1|readiness-new-scan|SCAN",true,true); reads(clock)
assertFourReadOnly(clock)
''')

    def test_automatic_wait_timeout_records_error_then_advances_after_serial_interval(self):
        for stage in ("owned", "search"):
            with self.subTest(stage=stage):
                before_wait = "beforeItemSearch(clock,3371)\n" if stage == "search" else ""
                self.check_lua(r'''
local clock=readySerial({rule({buyMax=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
startScan()
''' + before_wait + r'''
clock.ready=false; tick(); assertWaiting()
local started=assert(S.apiWaitStarted)
local queued=assert(S.send)
for _,elapsed in ipairs({59.9,60.1,90.1,119.9}) do
    clock.now=started+elapsed; tick(); assertWaiting()
    assert(S.apiWaitStarted==started and S.send==queued and #clock.searches==0)
    assert(not DB.failureArchive or #DB.failureArchive==0)
end
clock.now=started+122.1; tick(); tick()
assert(S.running and S.phase=="interval" and S.intervalUntil and S.currentItem==3371)
assert(not S.apiWaiting and not S.apiWaitStarted and not S.apiResumeItem)
assert(not S.send and not S.op and not S.pending and not DB.transaction)
local found=false
for _,value in ipairs(S.events) do
    if value.type=="error" and readinessTimeout(value.message) then found=true end
end
assert(found,"automatic timeout must record an error")
local deadline=S.intervalUntil
clock.ready=true; clock.now=deadline-.01; tick()
assert(S.intervalUntil==deadline and #clock.searches==0 and clock.quotes==0 and clock.buys==0 and clock.posts==0)
clock.now=deadline; tick(); reads(clock)
assert(#clock.searches==1 and clock.searches[1]==3372 and S.pending and S.pending.itemId==3372)
assert(not S.apiWaiting and clock.quotes==0 and clock.buys==0 and clock.posts==0)
''')

    def test_submitted_order_confirmation_still_expires_after_ten_seconds_when_not_ready(self):
        for direction in ("buy", "sell"):
            with self.subTest(direction=direction):
                rule = "rule({buyMax=10,sellEnabled=false})" if direction == "buy" else "rule({buyEnabled=false,filterEnabled=false})"
                submit = "local tx=buy(clock)" if direction == "buy" else "arm(); executeAction(); local tx=assert(DB.transaction)"
                self.check_lua(r'''
local clock=readySerial({''' + rule + r'''})
beginSerial(clock)
''' + submit + r'''
assert(tx.confirmUntil==clock.now+10)
clock.ready=false; clock.now=tx.confirmUntil-.01; tick()
assert(DB.transaction==tx and snapshot().execution.stage=="confirm")
clock.now=tx.confirmUntil+.01; tick()
assert(not DB.transaction and #DB.anomalies==1 and DB.anomalies[1].actionId==tx.actionId)
assert(not S.apiWaiting and not S.apiWaitStarted and DB.spent==0)
assert(clock.buys+clock.posts==1 and (not DB.receipts or #DB.receipts==0))
''')

    def test_timed_out_unsubmitted_action_never_replays_after_ready(self):
        for direction in ("buy", "sell", "confirm"):
            with self.subTest(direction=direction):
                rule = "rule({buyEnabled=false,filterEnabled=false})" if direction == "sell" else "rule({buyMax=10,sellEnabled=false})"
                quote = r'''
arm(); executeAction(); local p=S.op.intent
onEvent("COMMODITY_PRICE_UPDATED",10,p.qty*10)
''' if direction == "confirm" else ""
                self.check_lua(r'''
local clock=readySerial({''' + rule + r'''})
beginSerial(clock)
''' + quote + r'''
local oldAction=S.pending.actionId
arm(); clock.ready=false; executeAction()
assert(S.lastResult.actionId==oldAction and S.lastResult.status=="not_sent")
tick(); local started=assert(S.apiWaitStarted)
clock.now=started+60.1; tick()
assert(S.running and S.phase=="interval" and not S.apiWaiting and not S.apiResumeItem)
assert(not DB.transaction and not S.pending and not S.send and not S.op)
local quotes=clock.quotes
resumeApi(clock)
assert(clock.quotes==quotes and clock.buys==0 and clock.posts==0 and not DB.transaction)
advance(clock)
assert(S.pending and S.pending.actionId~=oldAction and S.pending.kind~="confirm")
assert(clock.quotes==quotes and clock.buys==0 and clock.posts==0 and not DB.transaction)
''')

    def test_each_recovered_wait_gets_a_new_bounded_deadline(self):
        self.check_lua(r'''
local clock=readySerial(fourRules()); oneShot(clock)
beforeItemSearch(clock,3371); waitApi(clock,65.2)
local first=assert(S.apiWaitStarted)
clock.ready=true; progressRead(clock)
beforeItemSearch(clock,3372); waitApi(clock,119.2)
assert(S.apiWaitStarted>first and S.apiWaitStarted+120>clock.now)
assert(#clock.searches==1 and S.scanActive)
resumeApi(clock); reads(clock); assertFourReadOnly(clock)
''')


if __name__ == "__main__":
    unittest.main()
