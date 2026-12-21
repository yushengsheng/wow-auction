"""Per-rule auction durations through the real inert Lua protocol and action path."""
import unittest

import tests.test_market_lua as base
from tests.test_fair_scheduling import HELPERS
from tests.test_random_recovery_lua import RELOAD


WIRE = "3371,0,0,10,0,0,5,100,0,0,1,0,1,0,0,0,0,1,0"


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class AuctionDurationLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(body)

    def test_new_and_saved_rules_without_duration_migrate_to_24_hours(self):
        self.check_lua(r'''
local r=rule()
r.sellDuration=nil
assert(migrateRule(r).sellDuration==24)
for _,hours in ipairs({2,8,24}) do
    r.sellDuration=hours
    assert(migrateRule(r).sellDuration==hours)
end
r.sellDuration=nil
DB.config.rules={r}
stock(0)
WoWAuctionAssistDB=DB
''' + RELOAD + r'''
assert(DB.config.rules[1].sellDuration==24)
assert(snapshot().telemetry.auctionDurationVersion==1)
''')

    def test_invalid_saved_duration_fails_without_replacing_it(self):
        self.check_lua(r'''
for _,value in ipairs({0,1,3,12,48,8.5,"8",false,{}}) do
    local r=rule()
    r.sellDuration=value
    assert(not pcall(migrateRule,r))
    assert(r.sellDuration==value)
end
''')

    def test_old_wire_formats_keep_the_original_two_hour_action(self):
        for count in (10, 17, 19):
            with self.subTest(fields=count):
                wire = ",".join(WIRE.split(",")[:count])
                self.check_lua('''
local parsed=assert(parseConfig({"WAA1","cfg","CONFIG","180","1000","''' + wire + '''"}))
assert(parsed.rules[1].sellDuration==2)
''')

    def test_new_wire_accepts_only_three_durations_and_preserves_strategy_flag(self):
        self.check_lua('''
local wire="''' + WIRE + '''"
for _,hours in ipairs({2,8,24}) do
    local parsed=assert(parseConfig({"WAA1","cfg","CONFIG","180","1000",wire..","..hours}))
    assert(parsed.rules[1].sellDuration==hours and parsed.rules[1].strategyEnabled==true)
end
for _,suffix in ipairs({"", "0", "1", "3", "12", "48", "-8", "8.5", "8,0", "false"}) do
    assert(not parseConfig({"WAA1","cfg","CONFIG","180","1000",wire..","..suffix}))
end
''')

    def test_each_duration_is_frozen_and_used_for_both_deposit_and_post(self):
        for hours, api in ((2, 1), (8, 2), (24, 3)):
            with self.subTest(hours=hours):
                self.check_lua('''
local it,r=strategyFixture({row(10,100,3)}, {},
    {strategyEnabled=false,sellDuration=''' + str(hours) + ''',sellBatch=5})
local calls=postStub()
local depositDuration,postDuration
AH.CalculateCommodityDeposit=function(id,duration,quantity)
    assert(id==3371 and quantity==5)
    depositDuration=duration
    return duration*10
end
AH.PostCommodity=function(_,duration,quantity,price)
    postDuration=duration
    calls.count=calls.count+1
    assert(quantity==5 and price==10 and DB.transaction.sellDuration==''' + str(hours) + ''')
end
planAction()
assert(S.pending.sellDuration==''' + str(hours) + ''')
local intent=snapshot().intent
assert(intent.sellDuration==''' + ("nil" if hours == 2 else str(hours)) + ''')
armSell(); executeAction(); executeAction()
assert(depositDuration==''' + str(api) + ''' and postDuration==depositDuration and calls.count==1)
assert(DB.transaction.sellDuration==''' + str(hours) + ''')
''')

    def test_mixed_wire_and_item_candidates_keep_independent_durations(self):
        self.check_lua(HELPERS + '''
local wire="''' + WIRE + '''"
local mixed=wire..";"..wire:gsub("^3371", "3372")..",8;"..wire:gsub("^3371", "3373")..",24"
local parsed=assert(parseConfig({"WAA1","cfg","CONFIG","180","1000",mixed}))
assert(parsed.rules[1].sellDuration==2 and parsed.rules[2].sellDuration==8 and parsed.rules[3].sellDuration==24)
for _,r in ipairs(parsed.rules) do r.strategyEnabled=false end
multi(parsed.rules)
for _,r in ipairs(parsed.rules) do fresh(r.itemId,{row(10,100,3)}) end
for _,r in ipairs(parsed.rules) do
    S.currentItem, S.intervalUntil = r.itemId, nil
    planAction()
    assert(S.pending.itemId==r.itemId and S.pending.sellDuration==r.sellDuration)
    assert(snapshot().intent.sellDuration==(r.sellDuration~=2 and r.sellDuration or nil))
    clearPending()
    r.enabled=false
end
''')

    def test_omitted_candidate_duration_freezes_current_rule_not_a_later_edit(self):
        self.check_lua(r'''
local r=rule({sellDuration=24})
DB.config.rules={r}
stock(0)
setPending({kind="sell",itemId=3371,qty=1,price=10,generation=S.generation})
assert(S.pending.sellDuration==24 and snapshot().intent.sellDuration==24)
r.sellDuration=8
assert(S.pending.sellDuration==24 and snapshot().intent.sellDuration==24)
''')

    def test_duration_changes_or_invalid_targets_withdraw_without_deposit_or_post(self):
        changes = ("r.sellDuration=8", "S.pending.sellDuration=8", "r.sellDuration=12",
                   "S.pending.sellDuration=false", "S.pending.sellDuration=nil")
        for change in changes:
            with self.subTest(change=change):
                self.check_lua(r'''
local it,r=strategyFixture({row(10,100,3)}, {}, {strategyEnabled=false,sellDuration=24})
postStub()
AH.CalculateCommodityDeposit=function() error("withdrawn duration must not calculate deposit") end
AH.PostCommodity=function() error("withdrawn duration must not post") end
planAction(); local id=armSell()
''' + change + r'''
executeAction()
assert(not DB.transaction and S.pending==nil)
assert(S.lastResult.actionId==id and S.lastResult.status=="not_sent")
''')

    def test_selected_duration_deposit_must_fit_current_money(self):
        self.check_lua(r'''
strategyFixture({row(10,100,3)}, {}, {strategyEnabled=false,sellDuration=24})
postStub()
GetMoney=function() return 50 end
AH.CalculateCommodityDeposit=function(_,duration) assert(duration==3); return 51 end
AH.PostCommodity=function() error("insufficient deposit must not post") end
planAction(); armSell(); executeAction()
assert(not DB.transaction and S.phase=="interval" and S.running and #DB.failureArchive==1)
''')

    def test_running_duration_update_is_rejected_without_replacing_candidate(self):
        self.check_lua(r'''
strategyFixture({row(10,100,3)}, {}, {strategyEnabled=false,sellDuration=8})
local calls=postStub()
C_Item={GetItemInfo=function() return "fixture" end}
planAction(); local id=armSell()
''' + 'command("WAA1|duration-change|CONFIG|180|1000|' + WIRE + ',24",true,true)' + r'''
assert(S.error~="" and DB.config.rules[1].sellDuration==8 and S.pending.actionId==id)
executeAction()
assert(calls.count==1 and DB.transaction.sellDuration==8)
''')

    def test_pending_submission_rejects_duration_reconfiguration(self):
        self.check_lua(r'''
strategyFixture({row(10,100,3)}, {}, {strategyEnabled=false,sellDuration=8})
local calls=postStub()
planAction(); armSell(); executeAction()
local tx,config=DB.transaction,DB.config
assert(tx.sellDuration==8 and calls.count==1)
''' + 'command("WAA1|duration-change|CONFIG|180|1000|' + WIRE + ',24",true,true)' + r'''
assert(S.error~="" and DB.transaction==tx and DB.config==config)
assert(DB.transaction.sellDuration==8 and DB.config.rules[1].sellDuration==8 and calls.count==1)
''')


if __name__ == "__main__":
    unittest.main()
