"""Exercise the auction-to-mail handoff with real Lua modules and inert game APIs."""
import unittest

from tests import test_market_lua as base
from tests.test_serial_trade_lua import FIXTURE
from wow_auction.rule_transport import wire_chunks


PICKUP = r'''
local function pickup(rules)
    local clock = serial(rules or {rule()})
    DB.config.autoPickup = true
    clock.actor, clock.bag, clock.bagReads, clock.mailReads = "fixture", {}, 0, 0
    UnitGUID = function() return clock.actor end
    C_Container.GetContainerItemInfo = function(_, slot)
        clock.bagReads = clock.bagReads + 1
        local id = DB.config.rules[slot].itemId
        if clock.bag[id] then return {itemID=id, stackCount=clock.bag[id]} end
    end
    S.inventory.init(DB)
    function clock.cache(id, quantity)
        GetInboxNumItems = function()
            clock.mailReads = clock.mailReads + 1
            if quantity == 0 then return 0, 0 end
            return 1, 1
        end
        GetInboxHeaderInfo = function() return nil,nil,nil,nil,0,0,nil,1 end
        GetInboxItem = function(_,slot)
            if slot == 1 then return "fixture",id,nil,quantity end
        end
        S.inventory.on_event("MAIL_SHOW"); S.inventory.refresh()
        S.inventory.on_event("MAIL_CLOSED"); S.inventory.refresh()
        assert(S.inventory.mailCount(id) == quantity)
    end
    return clock
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class PickupTriggerLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()
        inventory = base.SOURCE.with_name("Inventory.lua").read_text(encoding="utf-8-sig")
        cls.source = "do\n" + inventory + "\nend\n" + base.MarketLuaTests.source

    def check_lua(self, body):
        runner = base.MarketLuaTests()
        runner.source = self.source
        runner.check_lua(FIXTURE + PICKUP + body)

    def test_legacy_config_defaults_off_and_malformed_switch_is_atomic(self):
        self.check_lua(r'''
local wire = "WAA1|cfg|CONFIG|150|1000|3371,0,0,10,0,0,10,100,0,0"
for _, suffix in ipairs({"", "|210", "|210|4|8", "|210|4|8|0"}) do
    assert(not assert(parseConfig(split(wire..suffix, "|"))).autoPickup)
end
serial({}); S.running=false
command(wire.."|210|4|8|1",true,true)
local config=DB.config
assert(config.autoPickup and config.item_interval_min==4 and config.item_interval_max==8)
command("WAA1|bad|CONFIG|150|1000||210|4|8|2",true,true)
assert(S.error~="" and DB.config==config and S.configAck=="cfg")
''')

    def test_large_chunked_config_keeps_switch_and_rule_order(self):
        rows = ";".join(f"{item},0,0,10,0,0,10,100,0,0" for item in range(1, 801))
        wire = f"WAA1|bulk|CONFIG|150|1000|{rows}|210|4|8|1"
        packets = wire_chunks(wire, "fixture", 1)
        self.check_lua('serial({}); S.running=false; S.session="fixture"\n'
                       + "\n".join(f'command("{packet}",true,true)' for packet in packets)
                       + r'''
assert(S.configAck=="bulk" and DB.config.autoPickup and #DB.config.rules==800)
assert(DB.config.rules[800].itemId==800 and DB.config.item_interval_min==4)
''')

    def test_hold_and_success_resume_the_original_item_and_cycle_before_trading(self):
        self.check_lua(r'''
local clock=pickup({rule({sellEnabled=false}),rule({itemId=3372,sellBatch=3}),rule({itemId=3373})})
clock.cache(3372,8)
beginSerial(clock)
local run,cycle=DB.run,DB.scanCycle
advance(clock)
local s=snapshot()
assert(s.telemetry.autoPickupVersion==1 and s.pickupItemId==3372 and s.execution.itemId==3372)
assert(s.running and s.phase=="idle" and s.execution.stage=="queued" and s.pending=="")
assert(s.inventory.mailKnown and s.inventory.mailCached and not s.transaction)
onEvent("OWNED_AUCTIONS_UPDATED"); tick()
assert(#clock.searches==1 and clock.searches[1]==3371 and not S.op and not S.send)
command("WAA1|pickup|HOLDALL",true,true)
assert(snapshot().pickupItemId==0 and not S.running and run.runPaused and run.cursorItemId==3372)
onEvent("AUCTION_HOUSE_CLOSED")
clock.bag[3372]=3; clock.cache(3372,5)
onEvent("AUCTION_HOUSE_SHOW")
command("WAA1|back|RESUME|"..run.id,true,true); reads(clock)
assert(S.running and DB.run==run and DB.scanCycle==cycle and run.cursorItemId==3372)
assert(#clock.searches==2 and clock.searches[2]==3372 and snapshot().pickupItemId==0)
assert(S.pending.kind=="sell" and S.pending.itemId==3372 and S.pending.qty==3)
assert(not DB.transaction and clock.posts==0 and DB.spent==0)
''')

    def test_missing_or_ineligible_stock_never_blocks_a_search(self):
        for setup in (
            'DB.config.autoPickup=false; clock.cache(3371,5)',
            'DB.config.rules[1].sellEnabled=false; clock.cache(3371,5)',
            'S.running=false; clock.cache(3371,5)',
            'assert(S.inventory.mailCount(3371)==nil)',
            'clock.cache(3371,0)',
            'clock.cache(3372,5)',
            'clock.cache(3371,5); clock.actor="other"',
            'clock.cache(3371,5); clock.now=clock.now+72*3600',
            'clock.cache(3371,5); clock.bag[3371]=1',
            # The market has released the query API but its pages are still in flight.
            'clock.cache(3371,5); Market.active=function() return true end; Market.busy=function() return false end',
            'clock.cache(3371,5); C_Container.GetContainerNumSlots=function() return nil end',
        ):
            with self.subTest(setup=setup):
                self.check_lua('local clock=pickup()\n' + setup + r'''
beginSerial(clock)
assert(snapshot().pickupItemId==0 and #clock.searches==1 and clock.searches[1]==3371)
''')

    def test_recent_purchase_allows_check_without_faking_mail_stock(self):
        self.check_lua(r'''
local clock=pickup()
clock.cache(3371,0)
S.inventory.deliveries={[3371]=clock.now}
assert(not S.deliveryPending(3371))
clock.now=clock.now+3
beginSerial(clock)
local s=snapshot()
assert(s.pickupItemId==3371 and s.pickupDeliveryId==3371 and S.inventory.mailCount(3371)==0)
GetInboxNumItems=function() return 1,2 end
S.inventory.on_event("MAIL_SHOW"); S.inventory.refresh()
assert(S.deliveryPending(3371))
clock.cache(3371,3)
assert(not S.deliveryPending(3371))
''')

    def test_unclaimed_request_times_out_once_and_retries_after_cooldown(self):
        self.check_lua(r'''
local clock=pickup()
clock.cache(3371,10); beginSerial(clock)
assert(snapshot().pickupItemId==3371)
local bags,mail=clock.bagReads,clock.mailReads
for i=1,49 do clock.now=clock.now+.2; tick() end
assert(clock.bagReads==bags and clock.mailReads==mail and #clock.searches==0)
clock.now=clock.now+.3; tick(); reads(clock)
assert(snapshot().pickupItemId==0 and #clock.searches==1 and clock.searches[1]==3371)
advance(clock)
assert(snapshot().pickupItemId==0 and #clock.searches==2)
clock.now=clock.now+61; tick(); reads(clock)
assert(snapshot().pickupItemId==3371 and #clock.searches==2)
''')

    def test_unsuccessful_long_trip_cools_down_until_stock_changes(self):
        for change in ('clock.cache(3371,6)', 'clock.bag[3371]=1; snapshot(); clock.bag[3371]=nil'):
            with self.subTest(change=change):
                self.check_lua(r'''
local clock=pickup()
clock.cache(3371,5); beginSerial(clock)
command("WAA1|trip|HOLDALL",true,true)
clock.now=clock.now+120
command("WAA1|back|RESUME|"..DB.run.id,true,true); reads(clock)
assert(snapshot().pickupItemId==0 and #clock.searches==1)
advance(clock)
assert(snapshot().pickupItemId==0 and #clock.searches==2)
''' + change + r'''
advance(clock)
assert(snapshot().pickupItemId==3371 and #clock.searches==2)
''')

    def test_close_market_and_stop_discard_wait_without_advancing_cursor(self):
        self.check_lua(r'''
local clock=pickup()
clock.cache(3371,5); beginSerial(clock)
assert(snapshot().pickupItemId==3371)
onEvent("AUCTION_HOUSE_CLOSED")
assert(snapshot().pickupItemId==0 and DB.run.cursorItemId==3371)
onEvent("AUCTION_HOUSE_SHOW"); reads(clock)
assert(#clock.searches==1 and clock.searches[1]==3371)
advance(clock)
assert(snapshot().pickupItemId==3371)
AH.ReplicateItems=function() end
AH.GetNumReplicateItems=function() return 0 end
AH.GetReplicateItemInfo=function() end
hooksecurefunc=function() end
Market.installHook()
command("WAA1|market|MARKETSTART",true,true)
assert(Market.busy() and snapshot().pickupItemId==0)
command("WAA1|release|MARKETEND|market",true,true); tick(); reads(clock)
assert(#clock.searches==2 and clock.searches[2]==3371 and not Market.busy())
advance(clock)
assert(snapshot().pickupItemId==3371)
command("WAA1|stop|STOP",true,true)
clock.now=clock.now+70; tick()
assert(snapshot().pickupItemId==0 and not S.running and not DB.run.cursorItemId)
assert(#clock.searches==2 and not S.op and not S.send)
''')
