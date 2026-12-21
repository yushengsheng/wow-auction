"""Inventory aggregation and fresh sell selection in the real inert Lua addon."""
import unittest

import tests.test_market_lua as base


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class InventoryLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(body)

    def test_many_rules_read_each_slot_once_and_refresh_every_snapshot(self):
        self.check_lua(r'''
NUM_BAG_SLOTS = 4
Constants = {InventoryConstants={NumReagentBagSlots=1}}
DB.config.rules = {}
for id=1,30 do DB.config.rules[id]=rule({itemId=id,enabled=id%2==0}) end
local calls, stack = 0, 2
C_Container = {
    GetContainerNumSlots=function() return 32 end,
    GetContainerItemInfo=function(bag,slot)
        calls=calls+1
        return {itemID=(bag*32+slot-1)%30+1,stackCount=stack}
    end
}
S.owned={{itemId=1,status=0,quantity=7},{itemId=1,status=1,quantity=100}}
local first=snapshot()
assert(calls==192 and first.items[1].bag==14 and first.items[1].owned==7)
stack=3; S.owned[1].quantity=4
local second=snapshot()
assert(calls==384 and second.items[1].bag==21 and second.items[1].owned==4)
''')

    def test_aggregation_preserves_missing_untracked_duplicate_and_owned_status(self):
        self.check_lua(r'''
NUM_BAG_SLOTS=0
DB.config.rules={rule({itemId=1}),rule({itemId=2}),rule({itemId=1}),rule({itemId=3})}
local rows={
    {itemID=1,stackCount=2}, {itemID=1,stackCount=3,isLocked=true},
    {itemID=1,stackCount=5,isBound=true}, {itemID=2},
    {itemID=999,stackCount='untracked-invalid'}, {stackCount=99},
    {itemID='1',stackCount='wrong-type-invalid'}
}
C_Container={GetContainerNumSlots=function() return #rows+1 end,
    GetContainerItemInfo=function(_,slot) return rows[slot] end}
S.owned={
    {itemId=1,status=0,quantity=4}, {itemId=1,status=0,quantity=6},
    {itemId=1,status=1,quantity=500}, {itemId=2,status='0',quantity=90},
    {itemId=999,status=0,quantity='untracked-invalid'}, {status=0,quantity=100},
    {itemId='1',status=0,quantity='wrong-type-invalid'}
}
updateBags()
assert(item(1).bag==10 and item(1).owned==10)
assert(item(2).bag==0 and item(2).owned==0 and item(3).bag==0 and item(3).owned==0)
for _,r in ipairs(DB.config.rules) do
    assert(item(r.itemId).bag==bagItems(r.itemId,false))
    assert(item(r.itemId).owned==ownQuantity(r.itemId))
end
''')

    def test_empty_rules_do_not_access_containers_or_stale_items(self):
        self.check_lua(r'''
DB.config.rules={}
C_Container=nil
item(3371).bag,item(3371).owned=13,7
updateBags()
assert(item(3371).bag==13 and item(3371).owned==7)
''')

    def test_varied_inventory_matches_per_item_readers(self):
        self.check_lua(r'''
math.randomseed(817)
NUM_BAG_SLOTS=2
Constants={InventoryConstants={NumReagentBagSlots=1}}
for scenario=1,60 do
    local count=scenario%30+1
    DB.config.rules,S.owned={},{}
    for id=1,count do DB.config.rules[id]=rule({itemId=id,enabled=id%3~=0}) end
    local bags={}
    for bag=0,3 do
        bags[bag]={}
        for slot=1,24 do
            bags[bag][slot]={itemID=math.random(1,35),stackCount=math.random(0,200),
                isLocked=slot%3==0,isBound=slot%5==0}
        end
    end
    C_Container={GetContainerNumSlots=function() return 24 end,
        GetContainerItemInfo=function(bag,slot) return bags[bag][slot] end}
    for index=1,120 do
        S.owned[index]={itemId=math.random(1,35),quantity=math.random(0,200),status=index%4==0 and 1 or 0}
    end
    updateBags()
    for _,r in ipairs(DB.config.rules) do
        assert(item(r.itemId).bag==bagItems(r.itemId,false))
        assert(item(r.itemId).owned==ownQuantity(r.itemId))
    end
end
''')

    def test_sell_selection_rechecks_locks_and_chooses_current_largest_valid_stack(self):
        self.check_lua(r'''
NUM_BAG_SLOTS=0
DB.config.rules={rule({itemId=3371})}
local rows={
    {itemID=3371,stackCount=2}, {itemID=3371,stackCount=20},
    {itemID=3371,stackCount=99,isLocked=true},
    {itemID=3371,stackCount=100,isBound=true}, {itemID=3371,stackCount=101}
}
C_Container={GetContainerNumSlots=function() return #rows end,
    GetContainerItemInfo=function(_,slot) return rows[slot] end}
ItemLocation={CreateFromBagAndSlot=function(_,bag,slot) return {bag=bag,slot=slot} end}
AH.IsSellItemValid=function(loc) return loc.slot~=5 end
updateBags()
assert(item(3371).bag==322)
local total,loc,count=bagItems(3371,true)
assert(total==322 and loc.slot==2 and count==20)
rows[2].isLocked=true
total,loc,count=bagItems(3371,true)
assert(total==322 and loc.slot==1 and count==2)
rows[1].isBound=true
total,loc,count=bagItems(3371,true)
assert(total==322 and loc==nil and count==0)
''')

    def test_invalid_tracked_quantities_still_fail_without_silently_becoming_zero(self):
        self.check_lua(r'''
NUM_BAG_SLOTS=0
DB.config.rules={rule({itemId=3371}),rule({itemId=3372})}
C_Container={GetContainerNumSlots=function() return 1 end,
    GetContainerItemInfo=function() return {itemID=3371,stackCount='invalid'} end}
assert(not pcall(updateBags))
C_Container.GetContainerNumSlots=function() return nil end
S.owned={{itemId=3371,status=0,quantity=nil}}
assert(not pcall(updateBags))
''')


if __name__ == "__main__":
    unittest.main()
