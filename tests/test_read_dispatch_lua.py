"""Deferred native-ready wakeups advance only the real addon's queued reads."""
import unittest

from tests import test_market_lua as base
from tests.test_interface_ready_lua import READY_FIXTURE


DISPATCH_FIXTURE = READY_FIXTURE + r'''
local function dispatchClock(rules)
    local clock=readySerial(rules)
    clock.callbacks,clock.delayed,clock.scheduled,clock.probes={},{},0,0
    local nativeReady=AH.IsThrottledMessageSystemReady
    AH.IsThrottledMessageSystemReady=function()
        clock.probes=clock.probes+1
        return nativeReady()
    end
    C_Timer={After=function(delay,callback)
        assert(delay==0 or delay==2,"unexpected read wakeup timer interval")
        clock.scheduled=clock.scheduled+1
        if delay==0 then clock.callbacks[#clock.callbacks+1]=callback
        else clock.delayed[#clock.delayed+1]={at=clock.now+delay,callback=callback} end
    end}
    function clock:flushOne()
        local batch=self.callbacks
        self.callbacks={}
        for _,callback in ipairs(batch) do callback() end
    end
    function clock:flushAll()
        for _=1,30 do
            if #self.callbacks==0 then return end
            self:flushOne()
        end
        error("read wakeup repeatedly scheduled without progress")
    end
    function clock:runDue()
        local due={}
        for index=#self.delayed,1,-1 do
            if self.delayed[index].at<=self.now then
                table.insert(due,1,table.remove(self.delayed,index).callback)
            end
        end
        for _,callback in ipairs(due) do callback() end
    end
    function clock:finishReads()
        for _=1,40 do
            if not S.send and not S.op then return end
            self:flushOne()
            if S.op and S.op.kind=="owned" then onEvent("OWNED_AUCTIONS_UPDATED")
            elseif S.op and S.op.kind=="search" then onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",S.op.id)
            else assert(not S.op,"unexpected submitted operation") end
        end
        error("event-driven read loop exceeded bound")
    end
    return clock
end
local function emitReady(times)
    for _=1,times or 1 do onEvent("AUCTION_HOUSE_THROTTLED_SYSTEM_READY") end
end
local function noTrade(clock)
    assert(clock.quotes==0 and clock.buys==0 and clock.posts==0 and not DB.transaction)
end
local function listedForCancel(clock)
    startScan(); clock:finishReads()
    assert(S.pending and S.pending.kind=="sell")
    arm(); executeAction(); local tx=assert(DB.transaction)
    onEvent("AUCTION_HOUSE_AUCTION_CREATED",123)
    owned({ownRow(123,10,1)}); onEvent("OWNED_AUCTIONS_UPDATED")
    stock(199); paid(clock,tx.depositCopper)
    assert(S.phase=="interval" and S.intervalUntil and S.lastPost.safe)
    assert(not S.pending and not S.scanActive and not S.op and not S.send and not DB.transaction)
    assert(S.lastPost.actionId==tx.actionId and S.lastPostBaseline and not S.lastPostBaseline["123"])
    clock.cancels=0
    AH.GetCancelCost=function() return 0 end
    AH.CancelAuction=function(id)
        assert(id==123); clock.cancels=clock.cancels+1
    end
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
class ReadDispatchLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(DISPATCH_FIXTURE + body)

    def test_queue_and_ready_storm_coalesce_without_synchronous_send_or_busy_loop(self):
        self.check_lua(r'''
local clock=dispatchClock(fourRules()); clock.ready=false; oneShot(clock)
assert(clock.queries==0 and #clock.searches==0 and #clock.callbacks==1)
emitReady(20)
assert(#clock.callbacks==1 and clock.scheduled==1 and clock.queries==0)
clock:flushOne()
assertWaiting()
assert(clock.queries==0 and #clock.searches==0 and #clock.callbacks==0)
assert(#clock.delayed==1,"busy request must have one readiness watchdog")
emitReady(20); clock:flushAll()
assert(#clock.delayed==1 and clock.queries==0,"READY storm duplicated the readiness watchdog")
clock.ready=true; emitReady(20)
assert(#clock.callbacks==1 and clock.queries==0,"READY handler sent synchronously")
clock:flushOne()
assert(clock.queries==1 and S.op and S.op.kind=="owned")
clock:flushAll()
assert(clock.queries==1 and #clock.searches==0)
clock.now=clock.now+2; clock:runDue(); clock:flushAll()
assert(clock.queries==1 and #clock.searches==0,"old readiness timer repeated an in-flight request")
noTrade(clock)
''')

    def test_result_event_queues_next_read_without_waiting_for_periodic_tick(self):
        self.check_lua(r'''
local clock=dispatchClock(fourRules()); oneShot(clock)
clock:flushOne()
assert(clock.queries==1 and S.op.kind=="owned" and #clock.searches==0)
onEvent("OWNED_AUCTIONS_UPDATED")
assert(S.send and #clock.callbacks==1 and #clock.searches==0)
clock:flushOne()
assert(#clock.searches==1 and clock.searches[1]==3371 and S.op.kind=="search")
for _,id in ipairs({3371,3372,3373,3374}) do
    assert(S.op and S.op.kind=="search" and S.op.id==id)
    onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",id)
    clock:flushOne()
end
assertFourReadOnly(clock)
''')

    def test_synchronous_native_ready_and_result_events_never_reenter_or_repeat_a_read(self):
        self.check_lua(r'''
local clock=dispatchClock(fourRules())
local depth,maximum=0,0
local function enter()
    depth=depth+1; maximum=math.max(maximum,depth)
    assert(depth==1,"deferred wakeup reentered an active native request")
end
AH.QueryOwnedAuctions=function()
    enter(); clock.queries=clock.queries+1
    onEvent("OWNED_AUCTIONS_UPDATED"); emitReady(10)
    depth=depth-1
end
AH.SendSearchQuery=function(key)
    enter(); clock.searches[#clock.searches+1]=key.itemID
    onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",key.itemID); emitReady(10)
    depth=depth-1
end
oneShot(clock)
assert(clock.queries==0 and #clock.searches==0)
clock:flushAll()
assertFourReadOnly(clock)
assert(clock.queries==1 and maximum==1 and depth==0)
''')

    def test_old_callback_cannot_send_after_pause_stop_or_auction_close(self):
        for operation in ("PAUSE", "STOP", "CLOSE"):
            with self.subTest(operation=operation):
                cancel = 'setAuctionHouseVisible(false)' if operation == "CLOSE" else 'command("WAA1|cancel-deferred|' + operation + '",true,true)'
                self.check_lua(r'''
local clock=dispatchClock(fourRules()); oneShot(clock)
assert(#clock.callbacks==1)
local old=table.remove(clock.callbacks,1)
''' + cancel + r'''
assert(clock.queries==0 and #clock.searches==0 and not S.op)
noTrade(clock)
if not S.ah then setAuctionHouseVisible(true) end
command("WAA1|replacement-deferred-scan|SCAN",true,true)
assert(#clock.callbacks==1 and clock.queries==0)
old()
assert(clock.queries==0,"stale callback dispatched the replacement request")
emitReady(20)
assert(#clock.callbacks==1,"stale callback invalidated the replacement request's wakeup")
clock:flushOne()
assert(clock.queries==1 and S.op and S.op.kind=="owned")
noTrade(clock)
''')

    def test_callback_from_an_old_session_is_ignored(self):
        self.check_lua(r'''
local clock=dispatchClock(fourRules()); oneShot(clock)
local old=table.remove(clock.callbacks,1)
S.session=S.session.."-replacement"
old()
assert(clock.queries==0 and #clock.searches==0 and not S.op)
noTrade(clock)
''')

    def test_ready_callbacks_cannot_execute_pending_actions_or_skip_item_interval(self):
        self.check_lua(r'''
local clock=dispatchClock({rule({buyMax=10,sellEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
startScan(); clock:finishReads(); clock:flushAll()
assert(S.pending and S.pending.kind=="buy")
arm(); emitReady(20); clock:flushAll()
assert(S.pending and S.pending.kind=="buy" and #clock.searches==1)
noTrade(clock)
local tx=buy(clock); paid(clock,tx.total)
local deadline=assert(S.intervalUntil)
clock.now=deadline-.01; emitReady(20); clock:flushAll()
assert(S.intervalUntil==deadline and S.currentItem==3371 and #clock.searches==1)
assert(clock.quotes==1 and clock.buys==1 and clock.posts==0)
''')

    def test_ready_callback_does_not_advance_submitted_order_confirmation(self):
        self.check_lua(r'''
local clock=dispatchClock({rule({buyMax=10,sellEnabled=false})})
startScan(); clock:finishReads(); clock:flushAll()
local tx=buy(clock)
clock.money=clock.money-tx.total
emitReady(20); clock:flushAll()
assert(DB.transaction==tx and DB.spent==0,"read wakeup advanced submitted-order confirmation")
assert(clock.buys==1 and clock.posts==0 and #clock.searches==1)
tick()
assert(not DB.transaction and DB.spent==tx.total and clock.buys==1)
''')

    def test_cancelnew_owned_read_can_dispatch_during_item_interval_without_cancel_action(self):
        self.check_lua(r'''
local clock=dispatchClock({rule({buyEnabled=false,filterEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
listedForCancel(clock)
local deadline,cursor,index,queries=S.intervalUntil,S.currentItem,S.scanIndex,clock.queries
command("WAA1|cancel-in-interval|CANCELNEW|123",true,true)
assert(S.ack=="cancel-in-interval" and snapshot().error=="")
assert(S.send and S.send.kind=="owned" and clock.queries==queries)
emitReady(20); clock:flushOne()
assert(clock.queries==queries+1 and S.op and S.op.kind=="owned")
onEvent("OWNED_AUCTIONS_UPDATED")
assert(S.pending and S.pending.kind=="cancel" and S.pending.cancelNew)
assert(S.intervalUntil==deadline and S.currentItem==cursor and S.scanIndex==index)
assert(clock.cancels==0 and clock.posts==1 and clock.buys==0 and not DB.transaction)
''')

    def test_cancelnew_missing_then_visible_rechecks_only_the_exact_id_once(self):
        self.check_lua(r'''
local clock=dispatchClock({rule({buyEnabled=false,filterEnabled=false})})
listedForCancel(clock)
local queries,deadline=clock.queries,S.intervalUntil
command("WAA1|fresh|CANCELNEW|123",true,true); clock:flushAll()
owned({ownRow(99,10,1)}); onEvent("OWNED_AUCTIONS_UPDATED")
assert(S.op and not S.pending and S.op.recheckAt)
local cutoff=S.op.deadline
clock.now=clock.now+1; onEvent("OWNED_AUCTIONS_UPDATED"); tick()
assert(clock.queries==queries+1 and not S.pending)
clock.now=clock.now+1; tick(); clock:flushAll()
assert(clock.queries==queries+2 and S.op.deadline==cutoff)
owned({ownRow(99,10,1),ownRow(123,10,1)}); onEvent("OWNED_AUCTIONS_UPDATED")
assert(S.pending and S.pending.auctionId==123 and S.pending.postActionId==S.lastPost.actionId)
assert(S.intervalUntil==deadline and not S.armed and clock.cancels==0 and not DB.transaction)
''')

    def test_cancelnew_recheck_rejects_missing_sold_changed_or_expired_before_any_trade(self):
        for scenario in ("missing", "sold", "price", "timeout", "busy", "stop"):
            with self.subTest(scenario=scenario):
                self.check_lua(r'''
local scenario="SCENARIO"
local clock=dispatchClock({rule({buyEnabled=false,filterEnabled=false})})
listedForCancel(clock)
local queries,deadline,cursor=clock.queries,S.intervalUntil,S.currentItem
command("WAA1|exact|CANCELNEW|123",true,true); clock:flushAll()
local changed=ownRow(123,11,1)
if scenario=="sold" then changed.status=1 end
if scenario=="price" or scenario=="sold" then
    owned({changed}); onEvent("OWNED_AUCTIONS_UPDATED")
elseif scenario=="timeout" then
    S.intervalUntil=clock.now+50; deadline=S.intervalUntil
    clock.now=clock.now+11; tick()
else
    owned({ownRow(99,10,1)}); onEvent("OWNED_AUCTIONS_UPDATED")
    if scenario=="stop" then command("WAA1|stop|STOP",true,true) end
    if scenario=="busy" then clock.ready=false; S.intervalUntil=clock.now+50; deadline=S.intervalUntil end
    clock.now=clock.now+2; tick(); clock:flushAll()
    if scenario=="busy" then clock.now=clock.now+9; tick()
    elseif scenario=="missing" then onEvent("OWNED_AUCTIONS_UPDATED") end
end
local reply=snapshot()
assert(not S.op and not S.send and not S.pending and not S.armed and not DB.transaction)
assert(clock.cancels==0 and clock.queries==queries+(scenario=="missing" and 2 or 1))
if scenario=="stop" then assert(not S.running and not reply.cancelNewRejectedRequest)
else
    assert(reply.ack=="exact" and reply.cancelNewRejectedRequest=="exact" and reply.error~="")
    assert(not S.lastPost and not S.lastPostBaseline)
    assert(S.error=="" and S.intervalUntil==deadline and S.currentItem==cursor)
end
'''.replace("SCENARIO", scenario))

    def test_cancelnew_arriving_after_interval_acknowledges_rejection_without_interrupting_search(self):
        self.check_lua(r'''
local clock=dispatchClock({rule({buyEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
listedForCancel(clock)
clock.now=S.intervalUntil; tick()
local queued,post,events=assert(S.send),S.lastPost,S.eventSeq
assert(S.scanActive and S.currentItem==3372)
command("WAA1|late-cancel|CANCELNEW|123",true,true)
local reply=snapshot()
assert(reply.ack=="late-cancel" and reply.cancelNewRejectedRequest==reply.ack and reply.error:find("未排队"))
assert(S.error=="")
assert(S.send==queued and S.eventSeq==events and S.lastPost==post)
clock:finishReads()
local pending=assert(S.pending)
assert(pending.kind=="buy" and pending.itemId==3372)
command("WAA1|busy-cancel|CANCELNEW|123",true,true)
assert(S.ack=="busy-cancel" and S.pending==pending and not S.armed and S.error=="")
assert(snapshot().cancelNewRejectedRequest=="busy-cancel")
command("WAA1|arm-next|ARM|"..pending.actionId,false,true)
local armed=snapshot()
assert(S.armed==pending.actionId and armed.ack=="arm-next" and armed.error=="" and not armed.cancelNewRejectedRequest)
assert(clock.cancels==0 and clock.posts==1 and clock.buys==0 and not DB.transaction)
''')

    def test_cancelnew_rejections_never_queue_or_approve_an_old_auction(self):
        self.check_lua(r'''
local clock=dispatchClock({rule({buyEnabled=false})})
listedForCancel(clock)
local post,queries,events=S.lastPost,clock.queries,S.eventSeq
local function rejected(request, suffix, reason)
    command("WAA1|"..request.."|CANCELNEW"..suffix,true,true)
    local reply=snapshot()
    assert(reply.ack==request and reply.cancelNewRejectedRequest==request and reply.error:find(reason))
    assert(S.error=="")
    assert(S.eventSeq==events and S.lastPost==post and not post.cancelled)
    assert(not S.send and not S.op and not S.pending and not S.armed)
end
rejected("malformed","|123|extra","字段")
rejected("bad-id","|0","ID")
rejected("old-id","|456","白名单")
local busy=Market.busy
Market.busy=function() return true end
rejected("market-busy","|123","全市场采集")
Market.busy=busy
S.lastPostBaseline["123"]=1
rejected("baseline-id","|123","白名单")
S.lastPostBaseline=nil
rejected("no-baseline","|123","白名单")
S.error="independent"
assert(snapshot().error=="independent" and not snapshot().cancelNewRejectedRequest)
S.error,S.fatalError="",true
assert(snapshot().error=="" and not snapshot().cancelNewRejectedRequest)
clock:flushAll()
assert(clock.queries==queries and clock.cancels==0 and clock.posts==1)
''')

    def test_submitted_cancel_verification_dispatches_while_stopping_only_for_same_transaction(self):
        for replace_transaction in (False, True):
            with self.subTest(replace_transaction=replace_transaction):
                replace = r'''
local replacement={}
for key,value in pairs(tx) do replacement[key]=value end
replacement.actionId="different-cancel-action"
DB.transaction=replacement
''' if replace_transaction else ""
                finish = r'''
assert(clock.queries==queries and DB.transaction==replacement,
    "old verification callback sent for a different submitted transaction")
''' if replace_transaction else r'''
assert(clock.queries==queries+1 and DB.transaction==tx and S.draining)
owned({}); onEvent("OWNED_AUCTIONS_UPDATED")
assert(not DB.transaction and not S.draining and S.phase=="idle")
'''
                self.check_lua(r'''
local clock=dispatchClock({rule({buyEnabled=false,filterEnabled=false})})
listedForCancel(clock)
command("WAA1|prepare-cancel-read|CANCELNEW|123",true,true); clock:finishReads()
assert(S.pending and S.pending.kind=="cancel")
arm(); executeAction(); local tx=assert(DB.transaction)
assert(tx.kind=="cancel" and clock.cancels==1)
onEvent("AUCTION_CANCELED")
assert(S.send and S.send.kind=="owned" and not S.op)
local queries=clock.queries
command("WAA1|stop-submitted-cancel|STOP",true,true)
assert(DB.transaction==tx and S.draining and not S.running)
''' + replace + r'''
clock:flushAll()
''' + finish + r'''
assert(clock.cancels==1 and clock.posts==1 and clock.buys==0)
''')

    def test_cancel_receipt_while_auction_closed_waits_for_reopen_before_verification(self):
        self.check_lua(r'''
local clock=dispatchClock({rule({buyEnabled=false,filterEnabled=false})})
listedForCancel(clock)
command("WAA1|cancel-before-close|CANCELNEW|123",true,true); clock:finishReads()
arm(); executeAction(); local tx=assert(DB.transaction)
assert(tx.kind=="cancel" and clock.cancels==1)
setAuctionHouseVisible(false)
local queries=clock.queries
onEvent("AUCTION_CANCELED",123)
assert(S.send and S.send.kind=="owned" and DB.transaction==tx and not S.ah)
emitReady(20); clock:flushAll(); clock.now=clock.now+1; tick()
assert(clock.queries==queries and DB.transaction==tx and not S.ah and not S.op)
setAuctionHouseVisible(true); clock:flushAll()
assert(clock.queries==queries+1 and S.op and S.op.kind=="owned" and DB.transaction==tx)
owned({}); onEvent("OWNED_AUCTIONS_UPDATED")
assert(not DB.transaction and clock.cancels==1 and clock.posts==1 and clock.buys==0)
''')

    def test_missing_ready_event_recovers_same_request_through_one_readiness_watchdog(self):
        self.check_lua(r'''
local clock=dispatchClock(fourRules()); clock.ready=false; oneShot(clock)
clock:flushOne(); assertWaiting()
local started=clock.now
local stale=assert(S.send)
assert(#clock.delayed==1 and clock.delayed[1].at==started+2)
clock.ready=true
clock.now=started+1.9; tick(); clock:runDue(); clock:flushAll()
assert(clock.queries==0 and #clock.searches==0 and S.send==stale,
    "periodic tick sent before the readiness watchdog")
local probes=clock.probes
clock.now=started+2; clock:runDue()
assert(clock.queries==0 and S.send==stale,
    "readiness watchdog sent instead of using the deferred dispatch entry")
assert(#clock.callbacks==1)
emitReady(20); clock:flushAll()
assert(clock.probes>probes and clock.queries==1 and S.op==stale.extra and S.op.kind=="owned")
clock:finishReads(); assertFourReadOnly(clock)
assert(clock.queries==1)
''')

    def test_busy_request_survives_sixty_seconds_and_resumes_at_119_seconds(self):
        for ready_event in (True, False):
            with self.subTest(ready_event=ready_event):
                resume = "emitReady(20); clock:flushAll()" if ready_event else r'''
clock.now=started+120.1; tick()
assert(S.send==stale and clock.queries==0,"deadline discarded an available request before its sparse readiness check")
clock:runDue(); clock:flushAll()
'''
                self.check_lua(r'''
local clock=dispatchClock(fourRules()); clock.ready=false; oneShot(clock)
clock:flushOne(); assertWaiting()
local started,stale=clock.now,assert(S.send)
assert(stale.kind=="owned")
for elapsed=1,119 do
    clock.now=started+elapsed; tick(); clock:runDue(); clock:flushAll()
    assert(S.send==stale and S.scanActive and not S.running and not S.op and not S.pending)
    assert(S.phase=="waiting_api" and S.error=="")
    assert(#clock.delayed==1 and #clock.callbacks==0,"readiness checks accumulated or stopped")
    assert(clock.queries==0 and #clock.searches==0)
    noTrade(clock)
end
clock.ready=true
''' + resume + r'''
assert(clock.queries==1 and S.op==stale.extra)
clock:finishReads(); assertFourReadOnly(clock)
''')

    def test_continuously_unavailable_request_expires_at_120_seconds_without_replay(self):
        self.check_lua(r'''
local clock=dispatchClock(fourRules()); clock.ready=false; oneShot(clock)
clock:flushOne(); local started=clock.now
local old=assert(clock.delayed[1]).callback
for elapsed=2,118,2 do
    clock.now=started+elapsed; clock:runDue(); clock:flushAll()
    assert(S.send and S.scanActive and clock.queries==0 and #clock.delayed==1)
end
clock.now=started+119.9; tick()
assert(S.scanActive and S.send and S.phase=="waiting_api" and clock.queries==0)
clock.now=started+120.1; tick(); clock:runDue(); clock:flushAll()
assert(S.phase=="error" and S.error:find("120") and not S.scanActive and not S.send)
clock.ready=true; old(); clock:flushAll(); emitReady(20); clock:flushAll()
assert(clock.queries==0 and #clock.searches==0 and S.phase=="error")
noTrade(clock)
command("WAA1|new-scan-after-unavailable|SCAN",true,true)
clock:finishReads(); assertFourReadOnly(clock)
''')

    def test_old_readiness_watchdog_is_invalid_after_pause_stop_or_close_and_new_scan(self):
        for operation in ("PAUSE", "STOP", "CLOSE"):
            with self.subTest(operation=operation):
                cancel = 'setAuctionHouseVisible(false)' if operation == "CLOSE" else 'command("WAA1|cancel-watchdog|' + operation + '",true,true)'
                self.check_lua(r'''
local clock=dispatchClock(fourRules()); clock.ready=false; oneShot(clock)
clock:flushOne(); assertWaiting()
local old=assert(table.remove(clock.delayed,1)).callback
''' + cancel + r'''
clock.ready=true
if not S.ah then setAuctionHouseVisible(true) end
command("WAA1|new-scan-after-old-watchdog|SCAN",true,true)
local probes=clock.probes
clock.now=clock.now+2; old()
assert(clock.probes==probes and clock.queries==0 and #clock.callbacks==1 and #clock.delayed==0,
    "stale readiness watchdog touched the replacement request")
clock:flushOne()
assert(clock.queries==1 and S.op and S.op.kind=="owned")
noTrade(clock)
''')

    def test_late_initial_callback_is_invalid_after_queue_timeout_even_when_native_ready(self):
        self.check_lua(r'''
local clock=dispatchClock(fourRules()); oneShot(clock)
local old=assert(table.remove(clock.callbacks,1))
local started=clock.now
assert(clock.ready and clock.queries==0 and #clock.searches==0)
for _,elapsed in ipairs({.2,1,5,10,14.9}) do
    clock.now=started+elapsed; tick()
    assert(S.send and S.scanActive and not S.op and clock.queries==0 and #clock.searches==0)
end
clock.now=started+15.1; tick()
assert(S.phase=="error" and S.error:find("超时") and not S.send and not S.op)
old()
assert(clock.queries==0 and #clock.searches==0,"expired callback replayed an abandoned request")
noTrade(clock)
command("WAA1|new-scan-after-late-callback|SCAN",true,true)
emitReady(20)
assert(#clock.callbacks==1 and clock.queries==0)
clock:finishReads()
assertFourReadOnly(clock)
assert(clock.queries==1)
''')


if __name__ == "__main__":
    unittest.main()
