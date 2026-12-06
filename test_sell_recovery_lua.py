"""Automatic unconfirmed-sell continuation in real Lua with inert game APIs."""
import unittest

import test_market_lua as base
import test_random_recovery_lua as recovery
from test_fair_scheduling import HELPERS


SUBMITTED = r'''
local clock,tx=verificationClock(),pendingSell()
owned({})
DB.counts["3372"]={bought=7,sold=9}
DB.run={id="original-run",runningIntent=true,spentBase=100,buyCountBase=5,boughtBase={}}
local counts,run=DB.counts,DB.run
S.armedActions[tx.actionId]=true
S.op={kind="sell",deadline=110}; S.phase="wait"
local function archived(running)
    assert(not DB.transaction and not DB.unknown and S.running==running)
    assert(DB.unconfirmedSell.transaction==tx and DB.unconfirmedSell.status=="unconfirmed")
    assert(DB.counts==counts and DB.run==run and DB.spent==107 and DB.buyCount==7)
    assert(counts["3372"].bought==7 and counts["3372"].sold==9 and not DB.receipts and not DB.reconciledSell)
    assert(DB.config.rules[1].enabled and S.lastResult.actionId==tx.actionId and S.lastResult.status=="unconfirmed")
    assert(DB.unconfirmedSellCycles["3372"]==DB.scanCycle.id and clock.posts==0)
end
'''

RECOVER = r'''
local clock=multi({rule({itemId=3371,buyMax=10,buyBatch=5,buyCap=5,sellEnabled=false}),
    rule({itemId=3372,buyMax=10,buyBatch=5,buyCap=10,sellEnabled=false})})
DB.spent,DB.buyCount=107,7
DB.counts["3371"]={bought=7,sold=9}
DB.run={id="original-run",startRequest="start",runningIntent=false,spentBase=100,buyCountBase=5,boughtBase={["3371"]=5}}
local run,counts=DB.run,DB.counts
S.running,S.phase,DB.unknown=false,"error",true
local function tx(kind,changes)
    local value={sourceSession="source",actionId="3",kind=kind or "buy",itemId=3371,qty=2,price=10,
        total=(not kind or kind=="buy" or kind=="confirm") and 20 or 0,at=epoch()}
    for key,item in pairs(changes or {}) do value[key]=item end
    return value
end
local function recover(request,game,localIntent,overrides)
    local values={"WAA1",request,"RECOVER",S.session,DB.run and DB.run.id or ""}
    for _,target in ipairs({game or false,localIntent or false}) do
        for _,key in ipairs({"sourceSession","actionId","kind","itemId","qty","price","total"}) do
            values[#values+1]=target and tostring(target[key] or (key=="total" and 0) or "") or ""
        end
    end
    values[20],values[21],values[22]=tostring(DB.spent),tostring(DB.buyCount),""
    for key,value in pairs(overrides or {}) do values[key]=value end
    local wire=table.concat(values,"|")
    command(wire,true,true)
    return wire
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
class SellRecoveryLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(HELPERS + body)

    def check_reload(self, before, after):
        recovery.RandomRecoveryLuaTests().check_reload(HELPERS + before, HELPERS + after)

    def test_partial_and_full_sale_confirm_exact_original_quantity_once(self):
        for remaining in (0, 3):
            with self.subTest(remaining=remaining):
                self.check_lua(r'''
local clock,tx=verificationClock(),pendingSell()
local left=REMAINING
local sold=ownRow(123,43*(5-left),5-left,3372); sold.status=1
owned({ownRow(99,43,20,3372),ownRow(123,43,left,3372),sold})
beginSellVerification(); tick(); onEvent("OWNED_AUCTIONS_UPDATED")
assert(not DB.transaction and not DB.unknown and DB.counts["3372"].sold==5)
assert(#DB.receipts==1 and DB.receipts[1].auctionId==123 and DB.receipts[1].qty==5 and not DB.unconfirmedSell)
assert(DB.spent==107 and DB.buyCount==7 and clock.posts==0)
if left==0 then assert(S.lastPost.sold and not S.lastPost.safe and #S.lastPost.auctions==0)
else assert(S.lastPost.safe and not S.lastPost.sold and S.lastPost.auctions[1].quantity==5) end
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123); onEvent("OWNED_AUCTIONS_UPDATED")
assert(DB.counts["3372"].sold==5 and #DB.receipts==1)
'''.replace("REMAINING", str(remaining)))

    def test_sold_evidence_rejects_wrong_identity_totals_and_old_merged_quantity(self):
        for mutation in ('sold.buyoutAmount=85', 'sold.quantity=1', 'sold.itemKey.itemID=3371',
                         'sold.auctionID=124', 'sold.status=2', 'tx.createdAuctionId=nil'):
            with self.subTest(mutation=mutation):
                self.check_lua(r'''
local clock,tx=verificationClock(),pendingSell()
local sold=ownRow(123,86,2,3372); sold.status=1
MUTATION
owned({ownRow(123,43,3,3372),sold}); refreshOwnedCache()
assert(not sellEvidence(tx) and DB.transaction==tx and clock.posts==0)
'''.replace("MUTATION", mutation))
        self.check_lua(r'''
local clock,tx=verificationClock(),pendingSell({createdAuctionId=99})
owned({ownRow(99,43,23,3372),soldRow(99,43,2,3372)})
assert(refreshOwnedCache() and not sellEvidence(tx))
''')

    def test_three_queries_keep_window_for_late_exact_evidence_without_repost(self):
        self.check_lua(SUBMITTED + r'''
S.op=nil; beginSellVerification()
for i=1,3 do clock.now=99+i; tick(); onEvent("OWNED_AUCTIONS_UPDATED") end
assert(S.verify and S.verify.attempts==3 and not S.verify.nextAttempt and clock.queries==3)
clock.now=103
owned({ownRow(123,43,3,3372),soldRow(123,43,2,3372)})
onEvent("OWNED_AUCTIONS_UPDATED")
assert(not DB.transaction and not DB.unconfirmedSell and counts["3372"].sold==14)
assert(#DB.receipts==1 and clock.queries==3 and clock.posts==0)
''')

    def test_timeout_archives_without_confirmation_and_exposes_only_summary(self):
        self.check_lua(SUBMITTED + r'''
tx.privateExtra="raw-transaction-only"
S.op=nil; beginSellVerification()
for i=1,3 do clock.now=99+i; tick(); onEvent("OWNED_AUCTIONS_UPDATED") end
clock.now=108; tick(); archived(true)
assert(clock.queries==3 and run.runningIntent and DB.unconfirmedSell.recordedAt==1000)
local value=snapshot()
assert(value.telemetry.sellContinueVersion==1 and value.unconfirmedSell.status=="unconfirmed")
assert(not value.unconfirmedSell.transaction and not json(value):find("raw-transaction-only",1,true))
for _,e in ipairs(S.events) do assert(e.type~="sell_confirmed") end
''')

    def test_submitted_sell_failure_timeout_and_closed_ah_continue_without_revival(self):
        scenarios = ('clock.now=111; tick()', 'onEvent("AUCTION_MULTISELL_FAILURE")',
                     'onEvent("UI_ERROR_MESSAGE",99)', 'setAuctionHouseVisible(false)')
        for running in (True, False):
            for trigger in scenarios:
                with self.subTest(running=running, trigger=trigger):
                    pause = '' if running else 'pause(); assert(not run.runningIntent)\n'
                    self.check_lua(SUBMITTED + pause + trigger + '\narchived(' + str(running).lower() + ')\n')

    def test_throttle_deadline_archives_without_a_query_or_post(self):
        self.check_lua(SUBMITTED + r'''
S.op=nil; AH.IsThrottledMessageSystemReady=function() return false end
beginSellVerification(); tick(); clock.now=108; tick(); archived(true)
assert(clock.queries==0 and clock.posts==0)
''')

    def test_general_code_errors_stop_but_buy_cancel_timeouts_skip(self):
        self.check_lua(SUBMITTED + r'''
local originalPrint=print; print=function() end
assert(not guarded(function() error("synthetic logic fault") end))
print=originalPrint
assert(DB.transaction==tx and DB.unknown and not S.running and not DB.unconfirmedSell)
''')
        for kind in ('buy', 'cancel'):
            with self.subTest(kind=kind):
                self.check_lua(SUBMITTED + '\ntx.kind="' + kind + '"\n' + r'''
clock.now=111; tick()
assert(not DB.transaction and not DB.unknown and S.running and not DB.unconfirmedSell)
assert(DB.failureArchive[1].transaction==tx)
assert(DB.counts==counts and DB.spent==107 and DB.buyCount==7)
''')

    def test_reload_archives_old_sell_but_does_not_start_or_clear_run(self):
        self.check_reload(SUBMITTED + r'''
tx.baseline=nil; DB.unknown=true
''', r'''
assert(not DB.transaction and not DB.unknown and not S.running and not S.op and not S.send)
assert(DB.unconfirmedSell.transaction.kind=="sell" and DB.unconfirmedSell.sourceSession=="original-session")
assert(DB.counts["3372"].sold==9 and DB.spent==107 and DB.buyCount==7 and DB.run.id=="original-run")
assert(DB.run.runningIntent and DB.config.rules[1].enabled and DB.unconfirmedSellCycles["3372"]==DB.scanCycle.id)
''')

    def test_paused_reload_remains_paused_and_retains_original_archive(self):
        self.check_reload(SUBMITTED + r'''
pause(); onEvent("AUCTION_MULTISELL_FAILURE"); archived(false)
''', r'''
assert(not S.running and not DB.run.runningIntent and not DB.transaction and not DB.unknown)
assert(DB.unconfirmedSell.transaction.actionId=="3" and DB.unconfirmedSellCycles["3372"]==DB.scanCycle.id)
''')

    def test_multiple_items_stay_sell_blocked_this_cycle_but_buys_and_other_items_continue(self):
        self.check_lua(r'''
local clock=multi({rule({itemId=3371,buyEnabled=false,sellBatch=5,maxListed=100}),
    rule({itemId=3372,buyEnabled=false,sellBatch=5,maxListed=100}),rule({itemId=3373,buyEnabled=false,sellBatch=5,maxListed=100})})
local cycle=ensureScanCycle(false)
for _,id in ipairs({3371,3372}) do
    DB.transaction={sourceSession=S.session,actionId=tostring(id),kind="sell",itemId=id,qty=5,price=10,at=1000,baseline={}}
    recordUnconfirmedSell("fixture")
end
assert(DB.unconfirmedSell.itemId==3372 and DB.unconfirmedSellCycles["3371"]==cycle.id and DB.unconfirmedSellCycles["3372"]==cycle.id)
for _,id in ipairs({3371,3372,3373}) do fresh(id,{row(10,100,3)}) end
planAction(); assert(S.pending.kind=="sell" and S.pending.itemId==3373)
clearPending(); DB.config.rules[3].sellEnabled=false
DB.config.rules[1].buyEnabled=true; DB.config.rules[1].buyMax=10
clock.now=102
planAction(); assert(S.pending.kind=="buy" and S.pending.itemId==3371)
assert(DB.config.rules[1].enabled and DB.config.rules[2].enabled)
''')

    def test_scan_hot_config_and_stale_action_cannot_bypass_cycle_block(self):
        self.check_lua(r'''
local clock=multi({rule({buyEnabled=false,sellBatch=5,maxListed=100})})
local posted=postStub(); local cycle=ensureScanCycle(false)
DB.transaction={sourceSession=S.session,actionId="1",kind="sell",itemId=3371,qty=5,price=10,at=1000,baseline={}}
recordUnconfirmedSell("fixture")
command("WAA1|scan|SCAN",true,true); finishReads(clock)
assert(DB.scanCycle==cycle and not S.pending)
local wire="3371,0,1,100,0,0,5,100,0,0,1,0,1,0,0,0,0,0,0"
requestItemNames=function() end
command("WAA1|config|CONFIG|180|100000|"..wire.."|180",true,true); finishReads(clock)
assert(DB.scanCycle==cycle and not S.pending and DB.config.rules[1].enabled)
fresh(3371,{row(10,100,3)})
setPending({kind="sell",itemId=3371,qty=5,price=10,sellDuration=2,generation=S.generation}); arm()
executeAction(); assert(posted.count==0 and not DB.transaction)
clock.now=cycle.nextDue-900
startScan(true); finishReads(clock)
assert(DB.scanCycle.id==cycle.id+1 and not DB.unconfirmedSellCycles["3371"])
assert(S.pending and S.pending.kind=="sell" and S.pending.itemId==3371)
''')

    def test_cycle_map_is_bounded_pruned_and_ignores_invalid_entries(self):
        self.check_lua(SUBMITTED + r'''
local cycle=ensureScanCycle(false)
DB.unconfirmedSellCycles={garbage=cycle.id,["3372"]="not-a-cycle",["9999"]=cycle.id}
ensureScanCycle(false); assert(next(DB.unconfirmedSellCycles)==nil)
recordUnconfirmedSell("fixture")
DB.unconfirmedSellCycles="corrupt"; ensureScanCycle(false)
assert(DB.unconfirmedSellCycles["3372"]==cycle.id)
DB.config.rules={}; pruneUnconfirmedSellCycles(); assert(next(DB.unconfirmedSellCycles)==nil)
assert(DB.unconfirmedSell.transaction==tx)
''')

    def test_late_old_created_event_cannot_hijack_next_item_or_confirm_old_quantity(self):
        self.check_lua(SUBMITTED + r'''
onEvent("AUCTION_MULTISELL_FAILURE"); archived(true)
local nextTx={sourceSession=S.session,actionId="4",kind="sell",itemId=3371,qty=2,price=50,at=1000,baseline={}}
DB.transaction=nextTx; S.op={kind="sell",deadline=110}
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123)
assert(S.op.kind=="sell" and not nextTx.createdAuctionId and not S.verify)
owned({ownRow(456,50,2,3371)})
onEvent("AUCTION_HOUSE_AUCTION_CREATED",456); tick(); onEvent("OWNED_AUCTIONS_UPDATED")
assert(not DB.transaction and DB.counts["3371"].sold==2 and DB.receipts[1].auctionId==456)
assert(DB.unconfirmedSell.transaction==tx and DB.counts["3372"].sold==9)
local later={kind="sell",itemId=3372,qty=5,price=43,baseline={},createdAuctionId=123}
owned({soldRow(123,43,5,3372)}); assert(refreshOwnedCache() and not sellEvidence(later))
''')

    def test_later_archives_never_forget_old_ids_after_a_new_scan_cycle(self):
        self.check_lua(SUBMITTED + r'''
recordUnconfirmedSell("first")
DB.transaction={sourceSession=S.session,actionId="4",kind="sell",itemId=3371,qty=2,price=50,
    at=1000,baseline={},createdAuctionId=456}
recordUnconfirmedSell("second")
local cycle=DB.scanCycle
GetServerTime=function() return 900+clock.now end
clock.now=cycle.nextDue-900; ensureScanCycle(true)
local later={sourceSession=S.session,actionId="5",kind="sell",itemId=3372,qty=5,price=43,
    at=epoch(),baseline={}}
DB.transaction=later; S.op={kind="sell",deadline=monotime()+10}
owned({soldRow(123,43,5,3372)})
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123); tick(); onEvent("OWNED_AUCTIONS_UPDATED")
assert(DB.transaction==later and not DB.receipts and DB.counts["3372"].sold==9)
assert(DB.unconfirmedSell.itemId==3371 and DB.unconfirmedSellAuctionIds["123"]==3372)
clock.now=clock.now+8; tick()
assert(not DB.transaction and not DB.unknown and S.running and not DB.receipts)
assert(DB.unconfirmedSell.transaction==later and DB.unconfirmedSellAuctionIds["456"]==3371)
''')

    def test_known_unconfirmed_ids_survive_reload_independently_of_latest_summary(self):
        self.check_reload(SUBMITTED + r'''
recordUnconfirmedSell("first")
DB.transaction={sourceSession=S.session,actionId="4",kind="sell",itemId=3371,qty=2,price=50,
    at=1000,baseline={},createdAuctionId=456}
recordUnconfirmedSell("second")
''', r'''
assert(DB.unconfirmedSell.itemId==3371 and DB.unconfirmedSellAuctionIds["123"]==3372)
assert(DB.unconfirmedSellAuctionIds["456"]==3371 and not DB.unconfirmedSellIdOverflow)
owned({ownRow(123,43,25,3372)})
assert(refreshOwnedCache())
assert(not sellEvidence({itemId=3372,qty=5,price=43,createdAuctionId=123,baseline={["123"]=20}}))
''')

    def test_id_capacity_remains_bounded_and_overflow_never_fabricates_confirmation(self):
        self.check_lua(SUBMITTED + r'''
DB.unconfirmedSellAuctionIds={}
for id=1000,1999 do DB.unconfirmedSellAuctionIds[tostring(id)]=3372 end
recordUnconfirmedSell("overflow")
local count=0; for _ in pairs(DB.unconfirmedSellAuctionIds) do count=count+1 end
assert(count==1000 and DB.unconfirmedSellIdOverflow and S.running and not DB.unknown)
local later={sourceSession=S.session,actionId="5",kind="sell",itemId=3372,qty=5,price=43,
    at=1000,baseline={},createdAuctionId=9000}
DB.transaction=later
owned({ownRow(9000,43,3,3372),soldRow(9000,43,2,3372)})
assert(refreshOwnedCache() and not sellEvidence(later))
S.op=nil; beginSellVerification(); tick(); onEvent("OWNED_AUCTIONS_UPDATED")
clock.now=108; tick()
assert(not DB.transaction and not DB.unknown and S.running and not DB.receipts)
assert(DB.counts["3372"].sold==9 and DB.unconfirmedSell.transaction==later)
''')

    def test_recover_actual_buy_reserves_once_without_faking_confirmed_statistics(self):
        self.check_lua(RECOVER + r'''
local game,localIntent=tx("buy"),tx("confirm")
DB.transaction=game
local wire=recover("recover",game,localIntent)
assert(S.ack=="recover" and not S.running and not DB.transaction and not DB.unknown)
assert(DB.run==run and run.runningIntent and DB.spent==107 and DB.buyCount==7 and DB.counts==counts)
assert(run.reservedSpent==0 and not next(run.reservedBoughtByItem) and counts["3371"].bought==7)
assert(not DB.receipts and #DB.recovery.targets==1 and DB.recovery.targets[1].kind=="buy")
assert(DB.recoveryArchive[1].transaction==game and DB.recoveryArchive[1].localIntent.kind=="buy")
local value=snapshot()
assert(value.runSpent==7 and value.runBuyCount==2 and value.reservedSpent==0 and value.reservedBuyCount==0)
assert(value.items[1].runBought==2 and value.items[1].reservedBought==0)
assert(value.recovery.request=="recover" and value.recovery.resultRunId=="original-run" and not value.recovery.wire)
command(wire,true,true); recover("retry",nil,localIntent)
assert(run.reservedSpent==0 and not next(run.reservedBoughtByItem))
''')

    def test_recover_quote_sell_cancel_and_read_errors_do_not_reserve_or_disable_rules(self):
        for kind in ('buy', 'sell', 'cancel', None):
            with self.subTest(local_kind=kind):
                target = 'tx("' + kind + '")' if kind else 'nil'
                self.check_lua(RECOVER + r'''
S.readRecoveryCount,S.readDeferredUntil,S.readRetryAt,S.readResume=5,10000,10000,true
DB.unconfirmedSell={status="unconfirmed",kind="sell",itemId=3371,scanCycleId=ensureScanCycle(false).id}
DB.unconfirmedSellCycles={["3371"]=DB.scanCycle.id}
recover("recover",nil,TARGET)
assert(S.ack=="recover" and not S.running and not DB.unknown and run.runningIntent)
assert(reservedSpent()==0 and reservedBuyCount()==0 and DB.spent==107 and DB.buyCount==7)
assert(not S.op and not S.send and not S.pending and not S.readResume and not S.readRetryAt and not S.readDeferredUntil)
ensureScanCycle(false); assert(next(DB.unconfirmedSellCycles)==nil)
assert(DB.config.rules[1].enabled and DB.config.rules[2].enabled)
'''.replace("TARGET", target))

    def test_recover_conflicting_same_action_takes_maxima_and_only_adds_later_differences(self):
        self.check_lua(RECOVER + r'''
local game=tx("buy")
local localIntent=tx("confirm",{qty=3,total=30})
DB.transaction=game; recover("first",game,localIntent)
assert(#DB.recovery.targets==2 and reservedSpent()==0 and reservedBought(3371)==0)
localIntent.qty,localIntent.total=4,40
recover("larger",nil,localIntent)
assert(reservedSpent()==0 and reservedBought(3371)==0)
localIntent.qty,localIntent.total=1,10
recover("smaller",nil,localIntent)
assert(reservedSpent()==0 and reservedBought(3371)==0)
recover("otheritem",nil,tx("confirm",{itemId=3372,qty=5,total=50}))
assert(reservedSpent()==0 and reservedBought(3371)==0 and reservedBought(3372)==0)
recover("otheraction",nil,tx("confirm",{actionId="4",qty=1,total=10}))
assert(reservedSpent()==0 and reservedBought(3371)==0 and DB.spent==107 and DB.buyCount==7)
''')

    def test_recover_kind_conflict_retains_both_and_reserves_buy_evidence(self):
        self.check_lua(RECOVER + r'''
local game=tx("cancel")
DB.transaction=game
recover("recover",game,tx("confirm"))
assert(S.ack=="recover" and #DB.recovery.targets==2 and reservedSpent()==0 and reservedBought(3371)==0)
assert(DB.recovery.targets[1].kind=="cancel" and DB.recovery.targets[2].kind=="buy" and not DB.receipts)
''')

    def test_recovery_reserves_constrain_budget_stage_and_confirmation_boundaries(self):
        self.check_lua(RECOVER + r'''
recover("recover",nil,tx("confirm"))
fresh(3371,{row(10,100,3)})
local stage,index,left=currentBuyStage(DB.config.rules[1])
assert(index==1 and left==3 and runBought(3371)==2 and reservedBought(3371)==0)
DB.config.budget=36
local available=buyPlan(DB.config.rules[1],item(3371)); assert(available.qty==2 and available.total==20)
DB.config.budget=40
local plan=buyPlan(DB.config.rules[1],item(3371)); assert(plan.qty==3 and plan.total==30)
local old=run.reservedSpent
DB.config.rules[1].buyStages={{buyMax=5,buyBatch=1,buyCap=5}}
recover("more",nil,tx("confirm",{qty=3,total=30}))
stage,index,left=currentBuyStage(DB.config.rules[1]); assert(index==1 and left==3 and reservedSpent()==old)
''')

    def test_recover_repairs_only_maximum_confirmed_high_watermarks_and_keeps_run(self):
        self.check_lua(RECOVER + r'''
DB.spent,DB.buyCount,counts["3371"].bought=50,4,4
recover("recover",nil,nil,{[20]="120",[21]="10",[22]="3371,10;3372,3"})
assert(S.ack=="recover" and DB.run==run and DB.spent==120 and DB.buyCount==10)
assert(counts["3371"].bought==10 and counts["3371"].sold==9 and counts["3372"].bought==3)
assert(run.spentBase==100 and run.buyCountBase==5 and run.boughtBase["3371"]==5)
recover("lower",nil,nil,{[20]="0",[21]="0",[22]="3371,0"})
assert(DB.spent==120 and DB.buyCount==10 and counts["3371"].bought==10 and not DB.receipts)
''')

    def test_recover_without_run_creates_only_a_resumable_run_and_preserves_existing_reserves(self):
        self.check_lua(RECOVER + r'''
DB.run=nil
recover("new",nil,tx("confirm"))
assert(S.ack=="new" and not S.running and validRun(DB.run) and DB.run.runningIntent)
assert(DB.recovery.runId=="" and DB.recovery.resultRunId==DB.run.id and reservedSpent()==0)
local previous=DB.run
previous.id=""
recover("replace",nil,nil)
assert(DB.run~=previous and validRun(DB.run) and reservedSpent()==0 and reservedBought(3371)==0)
assert(DB.recoveryArchive[2].previousRun==previous and not S.running)
''')

    def test_recover_rejects_changed_session_run_target_and_malformed_values_atomically(self):
        for change in ('{[4]="stale"}', '{[5]="stale"}', '{[9]="3372"}',
                       '{[20]="-1"}', '{[22]="3371,1;3371,2"}'):
            with self.subTest(change=change):
                self.check_lua(RECOVER + r'''
local game=tx("buy"); DB.transaction=game
recover("bad",game,tx("confirm"),CHANGE)
assert(not S.ack and DB.transaction==game and DB.unknown and DB.run==run and not DB.recovery)
assert(DB.spent==107 and DB.buyCount==7 and reservedSpent()==0)
'''.replace("CHANGE", change))

    def test_recovery_replay_after_pause_does_not_reactivate_run_or_touch_a_new_transaction(self):
        self.check_lua(RECOVER + r'''
local wire=recover("recover",nil,tx("confirm"))
pause(); assert(not run.runningIntent)
DB.transaction=tx("cancel",{actionId="9"})
local nextTx=DB.transaction
command(wire,true,true)
assert(DB.transaction==nextTx and not S.running and not run.runningIntent and reservedSpent()==0)
command(wire:gsub("|20|107|7|$","|30|107|7|"),true,true)
assert(DB.transaction==nextTx and reservedSpent()==0)
''')

    def test_recovery_receipt_and_reservation_survive_reload_and_ack_loss(self):
        self.check_reload(RECOVER + r'''
local game=tx("buy"); DB.transaction=game
recover("recover",game,tx("confirm"))
''', r'''
local before=DB.run.reservedSpent
command(DB.recovery.wire,true,true)
assert(S.ack=="recover" and not S.running and not DB.transaction and not DB.unknown)
assert(reservedSpent()==before and reservedBought(3371)==0 and DB.recovery.targets[1].kind=="buy")
assert(snapshot().recovery.resultRunId==DB.run.id and DB.spent==107 and DB.buyCount==7)
''')

    def test_recovery_does_not_block_later_successful_purchase_events(self):
        for same_item, event_nil in ((True, False), (True, True), (False, True), (False, False)):
            with self.subTest(same_item=same_item, event_nil=event_nil):
                self.check_lua(RECOVER + r'''
recover("recover",nil,tx("confirm"))
local id=ITEM
local current=tx("buy",{actionId="4",itemId=id})
DB.transaction=current; S.running=true; S.op={kind="buy",deadline=110}
onEvent("COMMODITY_PURCHASE_SUCCEEDED",EVENT)
assert(not DB.transaction and not DB.unknown and S.running and DB.receipts[1].actionId=="4" and DB.spent==127)
assert(reservedSpent()==0 and reservedBought(3371)==0)
'''.replace("ITEM", "3371" if same_item else "3372").replace("EVENT", "nil" if event_nil else "id"))

    def test_same_item_buys_continue_after_recovery_with_remaining_allowance(self):
        self.check_lua(RECOVER + r'''
DB.config.rules[1].buyCap,DB.config.rules[1].buyBatch=10,2
DB.config.rules[2].enabled=false
local original=tx("buy"); DB.transaction=original
recover("recover",original,tx("confirm"))
assert(DB.recoveryArchive[1].transaction==original and not DB.receipts)
command("WAA1|resume|RESUME|"..run.id,true,true)
local purchases=0
AH.ConfirmCommoditiesPurchase=function(id,qty)
    assert(id==3371 and qty==2); purchases=purchases+1
end
for index=1,2 do
    finishReads(clock)
    assert(S.pending.kind=="buy" and S.pending.itemId==3371 and S.pending.qty==2)
    arm(); executeAction()
    assert(S.op.kind=="quote")
    onEvent("COMMODITY_PRICE_UPDATED",10,20)
    assert(S.pending.kind=="confirm" and S.pending.qty==2)
    arm(); executeAction()
    local current=DB.transaction
    assert(current~=original and current.kind=="buy" and S.op.kind=="buy")
    onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371)
    assert(S.running and not DB.unknown and not DB.transaction)
    assert(#DB.receipts==index and DB.receipts[index].actionId==current.actionId)
    assert(DB.spent==107+20*index and DB.buyCount==7+2*index and counts["3371"].bought==7+2*index)
    assert(reservedSpent()==0 and reservedBought(3371)==0 and DB.recoveryArchive[1].transaction==original)
end
finishReads(clock)
assert(purchases==2 and S.pending.kind=="buy" and S.pending.itemId==3371 and S.pending.qty==2)
assert(DB.config.rules[1].enabled and DB.run==run and DB.recovery.targets[1].status==nil)
''')

    def test_late_buy_success_without_current_operation_never_changes_statistics(self):
        self.check_lua(RECOVER + r'''
local original=tx("buy"); DB.transaction=original
recover("recover",original,tx("confirm"))
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371)
onEvent("COMMODITY_PURCHASE_SUCCEEDED")
assert(not DB.transaction and not DB.unknown and not DB.receipts and DB.spent==107 and DB.buyCount==7)
assert(counts["3371"].bought==7 and reservedSpent()==0 and reservedBought(3371)==0)
DB.transaction=tx("buy",{actionId="4"}); DB.unknown=true
local current=DB.transaction
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371)
assert(DB.transaction==current and DB.unknown and not DB.receipts and DB.spent==107)
''')

    def test_later_buy_failure_or_timeout_archives_and_continues(self):
        for result in ('clock.now=111; tick()', 'onEvent("COMMODITY_PURCHASE_FAILED")'):
            with self.subTest(result=result):
                self.check_lua(RECOVER + r'''
recover("recover",nil,tx("confirm"))
local current=tx("buy",{actionId="4"})
DB.transaction=current; S.running=true; S.op={kind="buy",deadline=110}
RESULT
assert(not DB.transaction and not DB.unknown and S.running and not DB.receipts and DB.failureArchive[#DB.failureArchive].transaction==current)
assert(DB.spent==107 and DB.buyCount==7 and reservedSpent()==0 and reservedBought(3371)==0)
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371)
assert(not DB.transaction and not DB.unknown and not DB.receipts and DB.spent==107)
'''.replace("RESULT", result))

    def test_confirmed_receipt_does_not_create_a_duplicate_reservation(self):
        self.check_lua(RECOVER + r'''
local receipt=tx("buy"); receipt.status="confirmed"
DB.receipts={receipt}
recover("recover",nil,tx("confirm"))
assert(S.ack=="recover" and reservedSpent()==0 and reservedBuyCount()==0 and #DB.receipts==1)
''')

    def test_recovery_preserves_old_id_exclusion_and_bounds_archives(self):
        self.check_lua(RECOVER + r'''
DB.unconfirmedSellAuctionIds={["123"]=3371}
for index=1,101 do recover("recover"..index,nil,nil) end
assert(#DB.recoveryArchive==100 and DB.recoveryArchive[1].request=="recover2")
assert(DB.unconfirmedSellAuctionIds["123"]==3371 and DB.spent==107 and DB.buyCount==7)
run.reservedSpent=1
DB.unknown=true
recover("corrupt",nil,tx("confirm"))
assert(DB.unknown and S.ack=="recover101" and run.reservedSpent==1)
''')


if __name__ == "__main__":
    unittest.main()
