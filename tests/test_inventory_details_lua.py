"""Read-only inventory sources, atomic replacement and character/cache boundaries."""
import ctypes
from pathlib import Path
import unittest

from tests import test_market_lua as runtime


SOURCE = Path(__file__).parents[1] / "addon/WoWAuctionAssist/Inventory.lua"
PRELUDE = r'''
local clock, actor, wallet = 1000000, "character-a", 12345
GetServerTime=function() return clock end
UnitGUID=function() return actor end
GetMoney=function() return wallet end
GetItemInfo=function(id) return "Item "..id end
local frameScripts={}
CreateFrame=function() return {RegisterEvent=function() end,SetScript=function(_,name,fn) frameScripts[name]=fn end} end
NUM_BAG_SLOTS, NUM_BANKBAGSLOTS = 0, 1
local bags = {[0]={{itemID=1,stackCount=2},{itemID=1,stackCount=3}},[-1]={{itemID=2,stackCount=7}},[1]={}}
local bankReads = 0
C_Container={
  GetContainerNumSlots=function(bag)
    if bag~=0 then bankReads=bankReads+1 end
    return #(bags[bag] or {})
  end,
  GetContainerItemInfo=function(bag,slot) return bags[bag][slot] end
}
local mail, total = {{{itemId=1,quantity=20}}}, 1
GetInboxNumItems=function() return #mail,total end
GetInboxHeaderInfo=function(index) return nil,nil,nil,nil,0,0,nil,#mail[index] end
GetInboxItem=function(index,slot)
  local row=mail[index][slot]
  if row then return "Mail item "..row.itemId,row.itemId,nil,row.quantity end
end
'''
PROVIDER = r'''
local providerName, providerRealm = "Current", "Realm"
UnitFullName=function() return providerName,providerRealm end
UnitName=function() return providerName end
GetNormalizedRealmName=function() return providerRealm end
local ready,pending,providerReads,readyReads = true,false,0,0
local current="Current-Realm"
local data={bags={{{itemID=1,itemCount=99}}},bank={{{itemID=2,itemCount=20}}},bankTabs={},
  mail={{itemID=3,itemCount=30,expirationTime=clock+30*86400}},auctions={{itemID=4,itemCount=5,expirationTime=clock+3600}}}
local callbacks,registrations={},0
Syndicator={API={
 IsReady=function() readyReads=readyReads+1; return ready end,
 IsBagEventPending=function() return pending end,
 GetCurrentCharacter=function() return current end,
 GetCharacter=function(name) assert(name==current); providerReads=providerReads+1; return data end,
},CallbackRegistry={RegisterCallback=function(_,event,fn,owner)
 assert(not callbacks[event]); callbacks[event]={fn=fn,owner=owner}; registrations=registrations+1
end}}
local function providerEvent(event,character,updates)
 local callback=callbacks[event]; assert(callback)
 callback.fn(callback.owner,character or current,updates)
end
local function update() frameScripts.OnUpdate(nil,0.25) end
'''
AUCTIONS = r'''
Enum={AuctionStatus={Active=0,Sold=1}}
local complete,ownedRows = true,{
 {auctionID=1,itemKey={itemID=4},quantity=5,status=0},
 {auctionID=2,itemKey={itemID=4},quantity=100,status=1},
 {auctionID=3,itemKey={itemID=1},quantity=3,status=0},
}
C_AuctionHouse={HasFullOwnedAuctionResults=function() return complete end,
 GetNumOwnedAuctions=function() return #ownedRows end,
 GetOwnedAuctionInfo=function(index) return ownedRows[index] end,
 QueryOwnedAuctions=function() error("Inventory must never query the server") end,
 PostCommodity=function() error("Inventory must never trade") end,
 CancelAuction=function() error("Inventory must never trade") end}
'''
HELPERS = r'''
local I, db = WAA_Inventory, {}
I.init(db)
local function byId(snapshot,id)
 for _,row in ipairs(snapshot.items) do if row.itemId==id then return row end end
end
'''


@unittest.skipUnless(runtime.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class InventoryDetailsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        runtime.MarketLuaTests.setUpClass()
        cls.lua = runtime.MarketLuaTests.lua
        cls.source = SOURCE.read_text(encoding="utf-8-sig")

    def check_lua(self, body, setup=""):
        state = self.lua.luaL_newstate()
        self.assertTrue(state)
        try:
            self.lua.luaL_openlibs(state)
            status = self.lua.luaL_loadstring(state, (PRELUDE + setup + self.source + HELPERS + body).encode("utf-8"))
            if not status:
                status = self.lua.lua_pcall(state, 0, 0, 0)
            if status:
                error = self.lua.lua_tolstring(state, -1, None)
                self.fail(error.decode("utf-8", "replace") if error else "Lua failure")
        finally:
            self.lua.lua_close(state)

    def test_bag_includes_all_items_and_hidden_sources_are_unknown(self):
        self.check_lua('''
local s=I.snapshot()
assert(s.money==12345 and s.bagAt==clock and #s.items==1)
assert(byId(s,1).bag==5 and byId(s,1).name=="Item 1")
assert(not s.bankKnown and not s.mailKnown and bankReads==0)
assert(s.mailExpiresAt==0)
assert(byId(s,1).bank==nil and byId(s,1).mail==nil)
''')

    def test_complete_sources_sum_duplicates_then_survive_closing(self):
        self.check_lua('''
I.on_event("BANKFRAME_OPENED"); I.on_event("MAIL_SHOW"); I.refresh()
local s=I.snapshot()
assert(s.bankKnown and s.mailKnown and byId(s,1).mail==20)
assert(byId(s,2).bank==7 and byId(s,2).bag==0 and byId(s,2).mail==0)
I.on_event("BANKFRAME_CLOSED"); I.on_event("MAIL_CLOSED")
local reads=bankReads
bags[-1]={}; mail={}; total=0; clock=clock+10; I.refresh()
local cached=I.snapshot()
assert(bankReads==reads and byId(cached,2).bank==7 and byId(cached,1).mail==20)
assert(cached.bankAt==s.bankAt and cached.mailAt==s.mailAt)
''')

    def test_incomplete_or_invalid_source_keeps_last_complete_snapshot(self):
        self.check_lua('''
I.on_event("MAIL_SHOW"); I.refresh(); local at=I.snapshot().mailAt
mail={{{itemId=1,quantity=2}}}; total=3; clock=clock+10; I.refresh()
assert(byId(I.snapshot(),1).mail==20 and I.snapshot().mailAt==at)
total=1; mail[1][1].quantity="invalid"; I.refresh()
assert(byId(I.snapshot(),1).mail==20 and I.snapshot().mailAt==at)
bags[0][1].stackCount=nil; I.refresh()
assert(byId(I.snapshot(),1).bag==5)
''')

    def test_empty_complete_mailbox_replaces_previous_counts(self):
        self.check_lua('''
I.on_event("MAIL_SHOW"); I.refresh()
mail={}; total=0; clock=clock+1; I.refresh()
assert(I.snapshot().mailKnown and byId(I.snapshot(),1).mail==0)
''')

    def test_mail_expiry_does_not_renew_from_snapshot_or_unrelated_bag_updates(self):
        self.check_lua('''
I.on_event("MAIL_SHOW"); I.refresh(); I.on_event("MAIL_CLOSED")
local at=clock; clock=at+72*3600-1; I.refresh()
assert(I.snapshot().mailKnown and I.snapshot().mailAt==at)
clock=at+72*3600
assert(not I.snapshot().mailKnown and I.snapshot().mailAt==0 and db.inventory.mail==nil)
''')

    def test_character_change_and_reload_never_mix_caches(self):
        self.check_lua('''
I.on_event("BANKFRAME_OPENED"); I.refresh(); I.on_event("BANKFRAME_CLOSED")
local at=I.snapshot().bankAt
I.init(db); assert(I.snapshot().bankKnown and I.snapshot().bankAt==at)
actor="character-b"; I.refresh()
assert(I.snapshot().identity==actor and not I.snapshot().bankKnown)
assert(byId(I.snapshot(),2)==nil)
''')

    def test_unknown_identity_does_not_publish_previous_character(self):
        self.check_lua('''
actor=nil
assert(I.snapshot()==nil)
''')

    def test_unready_bank_does_not_erase_last_complete_bank(self):
        self.check_lua('''
I.on_event("BANKFRAME_OPENED"); I.refresh(); local at=I.snapshot().bankAt
bags[-1]={}; clock=clock+10; I.refresh()
assert(I.snapshot().bankKnown and byId(I.snapshot(),2).bank==7 and I.snapshot().bankAt==at)
''')

    def test_transfer_and_close_in_one_frame_keeps_the_last_open_bank_read(self):
        self.check_lua('''
for _,event in ipairs({"PLAYERBANKSLOTS_CHANGED","BAG_UPDATE_DELAYED"}) do
    I.on_event("BANKFRAME_OPENED"); I.refresh()
    clock=clock+1
    bags[-1][1].stackCount=6
    bags[0][3]={itemID=2,stackCount=1}
    I.on_event(event,1)
    bags[-1]={}
    I.on_event("BANKFRAME_CLOSED")
    local reads=bankReads
    update()
    local s=I.snapshot()
    assert(bankReads==reads and s.bankCached and s.bankAt==clock)
    assert(byId(s,2).bank==6 and byId(s,2).bag==1)
    bags[-1]={{itemID=2,stackCount=7}}; bags[0][3]=nil
end
''', PROVIDER)

    def test_bank_event_survives_an_incomplete_follow_up_read(self):
        self.check_lua('''
I.on_event("BANKFRAME_OPENED"); I.refresh()
clock=clock+1; bags[-1][1].stackCount=6; bags[0][3]={itemID=2,stackCount=1}
I.on_event("PLAYERBANKSLOTS_CHANGED")
bags[-1]={}; frameScripts.OnUpdate(nil,0.25)
I.on_event("BANKFRAME_CLOSED"); frameScripts.OnUpdate(nil,0.25)
local s=I.snapshot()
assert(s.bankCached and s.bankAt==clock and byId(s,2).bank==6 and byId(s,2).bag==1)
''')

    def test_quick_close_retries_an_incomplete_backpack_without_reading_closed_bank(self):
        self.check_lua('''
I.on_event("BANKFRAME_OPENED"); I.on_event("BANKFRAME_CLOSED")
frameScripts.OnUpdate(nil,0.25)
assert(byId(I.snapshot(),2).bank==7)
I.on_event("BANKFRAME_OPENED"); I.refresh()
bags[-1][1].stackCount=6; bags[0][3]={itemID=2}
I.on_event("BAG_UPDATE_DELAYED"); I.on_event("BANKFRAME_CLOSED")
local reads=bankReads; frameScripts.OnUpdate(nil,0.25)
assert(byId(I.snapshot(),2).bank==7 and I.snapshot().bankCached)
bags[0][3].stackCount=1
frameScripts.OnUpdate(nil,0.25)
local s=I.snapshot()
assert(bankReads==reads and s.bankCached and byId(s,2).bank==6 and byId(s,2).bag==1)
''')

    def test_late_bank_cache_cannot_undo_native_transfer_or_repopulate_empty_bank(self):
        self.check_lua('''
for _,qty in ipairs({7,0}) do
    I.on_event("BANKFRAME_OPENED"); I.refresh()
    I.on_event("BANKFRAME_CLOSED")
    providerEvent("BagCacheUpdate",nil,{bank={[-1]=true}}); update()
    local s=I.snapshot()
    assert(s.bankCached and s.bankAt==clock and byId(s,1).bank==0)
    assert(qty==0 and not byId(s,2) or byId(s,2).bank==qty)
    data.bank[1][1].itemCount=10
    bags[-1]={{}}
    C_Container.GetContainerItemInfo=function(bag,slot)
        local row=bags[bag][slot]; if row.itemID then return row end
    end
end
''', PROVIDER)

    def test_partial_bank_tabs_retry_without_overwriting_the_last_complete_read(self):
        self.check_lua('''
I.on_event("BANKFRAME_OPENED"); update()
assert(byId(I.snapshot(),2).bank==21)
clock=clock+1; tabs[2]=nil
I.on_event("BANK_TABS_CHANGED"); update()
local s=I.snapshot()
assert(s.bankCached and s.bankAt<clock and byId(s,2).bank==21)
tabs[2]={ID=7}; bags[7][1].stackCount=1
update(); s=I.snapshot()
assert(not s.bankCached and s.bankAt==clock and byId(s,2).bank==10)
bags[7]={}; I.on_event("BAG_UPDATE_DELAYED"); update()
assert(I.snapshot().bankCached and byId(I.snapshot(),2).bank==10)
for i=1,30 do update() end
local reads=bankReads; update(); assert(bankReads==reads)
''', PROVIDER + '''
local tabs={{ID=6},{ID=7}}
Enum={BankType={Character=0},BagIndex={CharacterBankTab_1=6,CharacterBankTab_2=7}}
C_Bank={FetchPurchasedBankTabData=function() return tabs end,FetchNumPurchasedBankTabs=function() return 2 end}
bags[6]={{itemID=2,stackCount=9}}; bags[7]={{itemID=2,stackCount=12}}
''')

    def test_mail_header_with_unloaded_attachment_keeps_previous_snapshot(self):
        self.check_lua('''
I.on_event("MAIL_SHOW"); I.refresh(); local at=I.snapshot().mailAt
GetInboxHeaderInfo=function() return nil,nil,nil,nil,0,0,nil,2 end
clock=clock+10; I.refresh()
assert(byId(I.snapshot(),1).mail==20 and I.snapshot().mailAt==at)
''')

    def test_provider_history_preserves_native_bags_and_unknown_scan_times(self):
        self.check_lua('''
local s=I.snapshot()
assert(s.provider=="Syndicator" and s.version==2 and s.revision>=1)
assert(byId(s,1).bag==5 and byId(s,2).bank==20 and byId(s,3).mail==30 and byId(s,4).auction==5)
assert(s.bankKnown and s.mailKnown and s.auctionKnown)
assert(s.bankAt==0 and s.mailAt==0 and s.auctionAt==0)
assert(s.mailExpiresAt==clock+72*3600)
assert(s.bankCached and s.mailCached and s.auctionCached and bankReads==0)
assert(registrations==4)
''', PROVIDER)

    def test_unscanned_empty_provider_sources_are_unknown_until_committed_callback(self):
        self.check_lua('''
assert(not I.snapshot().bankKnown and not I.snapshot().mailKnown and not I.snapshot().auctionKnown)
providerEvent("BagCacheUpdate",nil,{bags={[0]=true},bank={},containerBags={bank=false}})
update(); assert(not I.snapshot().bankKnown)
providerEvent("BagCacheUpdate",nil,{bank={[-1]=true}})
providerEvent("MailCacheUpdate"); providerEvent("AuctionsCacheUpdate"); update()
local s=I.snapshot()
assert(s.bankKnown and s.mailKnown and s.auctionKnown)
assert(byId(s,1).bank==0 and byId(s,1).mail==0 and byId(s,1).auction==0)
''', PROVIDER + "\ndata.bank={}; data.mail={}; data.auctions={}\n")

    def test_pending_provider_never_commits_half_read_sources(self):
        self.check_lua('''
pending=true; data.bank[1][1].itemCount=2; data.mail[1].itemCount=3
providerEvent("BagCacheUpdate",nil,{bank={[-1]=true}})
providerEvent("MailCacheUpdate"); update()
assert(byId(I.snapshot(),2).bank==20 and byId(I.snapshot(),3).mail==30)
pending=false; update()
assert(byId(I.snapshot(),2).bank==2 and byId(I.snapshot(),3).mail==3)
''', PROVIDER)

    def test_provider_callbacks_coalesce_and_ignore_other_characters(self):
        self.check_lua('''
update(); local before=providerReads
data.bank[1][1].itemCount=11; data.mail[1].itemCount=12; data.auctions[1].itemCount=13
providerEvent("BagCacheUpdate",nil,{bank={[-1]=true}})
providerEvent("MailCacheUpdate"); providerEvent("AuctionsCacheUpdate")
assert(providerReads==before)
update(); assert(providerReads==before+1)
local s=I.snapshot()
assert(byId(s,2).bank==11 and byId(s,3).mail==12 and byId(s,4).auction==13)
for index=1,25 do update() end
before=providerReads
providerEvent("MailCacheUpdate","Other-Realm"); update()
assert(providerReads==before and registrations==4)
''', PROVIDER)

    def test_wrong_provider_identity_and_unready_api_use_native_only(self):
        self.check_lua('''
assert(I.snapshot().provider=="native" and not I.snapshot().bankKnown)
ready=true; current="Other-Realm"; I.refresh()
assert(not I.snapshot().bankKnown)
current="Current-Realm"; I.refresh(); assert(I.snapshot().bankKnown)
actor="character-b"; providerName="Other"; I.refresh()
assert(I.snapshot().identity==actor and not I.snapshot().bankKnown and not I.snapshot().mailKnown)
''', PROVIDER + "\nready=false\n")

    def test_invalid_or_sparse_provider_source_keeps_previous_complete_counts(self):
        self.check_lua('''
data.bank={{{itemID=2,itemCount=1},{itemID=5,itemCount="bad"}}}
data.mail={[2]={itemID=3,itemCount=1}}
data.auctions={{itemID=4,itemCount=1,expirationTime="bad"}}
providerEvent("BagCacheUpdate",nil,{bank={[-1]=true}})
providerEvent("MailCacheUpdate"); providerEvent("AuctionsCacheUpdate"); update()
local s=I.snapshot()
assert(byId(s,2).bank==20 and byId(s,3).mail==30 and byId(s,4).auction==5)
data.bank={{{itemID=2,itemCount=1}, {unexpected=true}}}; I.refresh()
assert(byId(I.snapshot(),2).bank==20)
data.bank={{{itemID=2,itemCount=1}},[3]={{itemID=5,itemCount=1}}}; I.refresh()
assert(byId(I.snapshot(),2).bank==20)
''', PROVIDER)

    def test_provider_bank_tabs_supersede_legacy_bank_without_double_counting(self):
        self.check_lua('''
assert(byId(I.snapshot(),2).bank==8)
data.bankTabs={{slots={{}}}}; providerEvent("BagCacheUpdate",nil,{bank={[1]=true}}); update()
assert(I.snapshot().bankKnown and byId(I.snapshot(),1).bank==0)
data.bankTabs={{name="Incomplete"}}; I.refresh()
assert(I.snapshot().bankKnown and byId(I.snapshot(),1).bank==0)
''', PROVIDER + "\ndata.bankTabs={{slots={{itemID=2,itemCount=8}}}}\n")

    def test_imported_mail_expires_without_read_or_reload_renewal(self):
        self.check_lua('''
local first=clock
clock=first+72*3600-1; I.refresh(); I.init(db)
assert(I.snapshot().mailKnown and I.snapshot().mailAt==0)
assert(I.snapshot().mailExpiresAt==first+72*3600)
clock=first+72*3600
assert(not I.snapshot().mailKnown and I.snapshot().mailExpiresAt==0)
I.refresh(); I.init(db); assert(not I.snapshot().mailKnown)
providerEvent("MailCacheUpdate"); update()
assert(I.snapshot().mailKnown and I.snapshot().mailAt==0)
assert(I.snapshot().mailExpiresAt==clock+72*3600)
''', PROVIDER)

    def test_provider_attachment_and_auction_expiry_do_not_renew_mail_lifetime(self):
        self.check_lua('''
local imported=db.inventory.mailImportedAt
assert(I.snapshot().mailExpiresAt==clock+72*3600)
clock=clock+10
assert(byId(I.snapshot(),3)==nil and byId(I.snapshot(),4)==nil)
assert(I.snapshot().mailKnown and I.snapshot().auctionKnown)
assert(db.inventory.mailImportedAt==imported)
assert(I.snapshot().mailExpiresAt==imported+72*3600)
clock=imported+72*3600; assert(not I.snapshot().mailKnown)
I.refresh(); assert(not I.snapshot().mailKnown)
''', PROVIDER + "\ndata.mail[1].expirationTime=clock+10; data.auctions[1].expirationTime=clock+10\n")

    def test_native_complete_active_auctions_are_read_without_queries(self):
        self.check_lua('''
I.on_event("AUCTION_HOUSE_SHOW"); I.refresh(); assert(not I.snapshot().auctionKnown)
I.on_event("OWNED_AUCTIONS_UPDATED"); I.refresh()
local s=I.snapshot()
assert(s.auctionKnown and not s.auctionCached and s.auctionAt==clock)
assert(byId(s,4).auction==5 and byId(s,1).auction==3)
I.on_event("AUCTION_HOUSE_CLOSED"); clock=clock+1; I.refresh()
assert(I.snapshot().auctionCached and I.snapshot().auctionAt==s.auctionAt)
''', AUCTIONS)

    def test_native_incomplete_or_malformed_auctions_do_not_replace_complete_data(self):
        self.check_lua('''
I.on_event("AUCTION_HOUSE_SHOW"); I.on_event("OWNED_AUCTIONS_UPDATED"); I.refresh()
local at=I.snapshot().auctionAt
clock=clock+1; complete=false; ownedRows={}; I.refresh()
assert(I.snapshot().auctionCached)
assert(byId(I.snapshot(),4).auction==5 and I.snapshot().auctionAt==at)
complete=true; ownedRows={{auctionID=7,itemKey={itemID=4},quantity=1,status=0},
 {auctionID=7,itemKey={itemID=4},quantity=1,status=0}}
I.refresh(); assert(byId(I.snapshot(),4).auction==5)
C_AuctionHouse.HasFullOwnedAuctionResults=nil; ownedRows={}; I.refresh()
assert(byId(I.snapshot(),4).auction==5)
''', AUCTIONS)

    def test_confirmed_empty_native_auction_source_and_mutation_invalidation(self):
        self.check_lua('''
I.on_event("AUCTION_HOUSE_SHOW"); I.on_event("OWNED_AUCTIONS_UPDATED"); I.refresh()
ownedRows={}; clock=clock+1; I.on_event("AUCTION_CANCELED"); I.refresh()
assert(byId(I.snapshot(),4).auction==5)
I.on_event("OWNED_AUCTIONS_UPDATED"); I.refresh()
assert(I.snapshot().auctionKnown and byId(I.snapshot(),1).auction==0)
''', AUCTIONS)

    def test_native_complete_sources_calibrate_provider_and_do_not_regress_when_closed(self):
        self.check_lua('''
I.on_event("BANKFRAME_OPENED"); I.on_event("MAIL_SHOW")
I.on_event("AUCTION_HOUSE_SHOW"); I.on_event("OWNED_AUCTIONS_UPDATED"); I.refresh()
local s=I.snapshot()
assert(byId(s,2).bank==7 and byId(s,1).mail==20 and byId(s,1).auction==3)
assert(not s.bankCached and not s.mailCached and not s.auctionCached)
assert(s.mailExpiresAt==s.mailAt+72*3600)
I.on_event("BANKFRAME_CLOSED"); I.on_event("MAIL_CLOSED"); I.on_event("AUCTION_HOUSE_CLOSED")
clock=clock+1; I.refresh(); s=I.snapshot()
assert(byId(s,2).bank==7 and byId(s,1).mail==20 and byId(s,1).auction==3)
assert(s.bankCached and s.mailCached and s.auctionCached)
''', PROVIDER + AUCTIONS)

    def test_late_async_provider_auction_scan_cannot_regress_complete_native_source(self):
        self.check_lua('''
I.on_event("AUCTION_HOUSE_SHOW"); I.on_event("OWNED_AUCTIONS_UPDATED"); I.refresh()
I.on_event("AUCTION_HOUSE_CLOSED")
data.auctions={{itemID=4,itemCount=1}}
providerEvent("AuctionsCacheUpdate"); update()
assert(byId(I.snapshot(),4).auction==5 and byId(I.snapshot(),1).auction==3)
I.on_event("AUCTION_CANCELED")
data.auctions={}; providerEvent("AuctionsCacheUpdate"); update()
assert(I.snapshot().auctionKnown and byId(I.snapshot(),1).auction==0)
''', PROVIDER + AUCTIONS)

    def test_character_change_clears_native_interface_and_auction_authority_flags(self):
        self.check_lua('''
I.on_event("BANKFRAME_OPENED"); I.on_event("MAIL_SHOW")
I.on_event("AUCTION_HOUSE_SHOW"); I.on_event("OWNED_AUCTIONS_UPDATED"); I.refresh()
actor="character-b"; providerName="Other"; current="Other-Realm"
data.bank={{{itemID=9,itemCount=8}}}; data.mail={{itemID=10,itemCount=7}}
data.auctions={{itemID=11,itemCount=6}}
I.refresh(); local s=I.snapshot()
assert(s.identity==actor and s.bankAt==0 and s.mailAt==0 and s.auctionAt==0)
assert(byId(s,9).bank==8 and byId(s,10).mail==7 and byId(s,11).auction==6)
assert(byId(s,2)==nil and byId(s,4)==nil)
''', PROVIDER + AUCTIONS)

    def test_native_character_bank_tabs_are_read_as_complete_source(self):
        self.check_lua('''
I.on_event("BANKFRAME_OPENED"); I.refresh()
assert(I.snapshot().bankKnown and byId(I.snapshot(),2).bank==9)
bags[10]={{},{}}; clock=clock+1; I.refresh()
assert(I.snapshot().bankKnown and byId(I.snapshot(),1).bank==0 and not I.snapshot().bankCached)
''', '''
Enum={BankType={Character=0},BagIndex={CharacterBankTab_1=10}}
C_Bank={FetchPurchasedBankTabData=function(kind) assert(kind==0); return {{ID=10}} end}
bags[10]={{itemID=2,stackCount=9},{}}
C_Container.GetContainerItemInfo=function(bag,slot)
 local value=bags[bag][slot]; return value and value.itemID and value or nil
end
''')

    def test_unchanged_snapshots_reuse_merged_items_and_revision(self):
        self.check_lua('''
local first=I.snapshot(); local revision=first.revision
assert(I.snapshot().items==first.items)
first.marketKey="caller-only"
assert(I.snapshot().marketKey==nil)
local tag={}
assert(getmetatable(I.snapshot(function(value) return setmetatable(value or {},tag) end).items)==tag)
I.refresh(); assert(I.snapshot().items==first.items and I.snapshot().revision==revision)
wallet=wallet+1; I.refresh()
assert(I.snapshot().items~=first.items and I.snapshot().revision>revision and I.snapshot().money==wallet)
''')

    def test_unloaded_native_container_slot_preserves_previous_complete_bag(self):
        self.check_lua('''
C_Container.GetContainerItemID=function(bag,slot)
 local row=bags[bag][slot]; return row and row.itemID
end
C_Container.GetContainerItemInfo=function() return nil end
clock=clock+1; I.refresh()
assert(byId(I.snapshot(),1).bag==5 and I.snapshot().bagAt==clock-1)
''')

    def test_partial_callback_registration_retries_only_failed_subscription(self):
        self.check_lua('''
assert(not I.snapshot().bankKnown)
I.refresh()
assert(I.snapshot().bankKnown and registrations==4)
providerEvent("MailCacheUpdate"); update()
assert(I.snapshot().mailKnown)
''', PROVIDER + '''
local register=Syndicator.CallbackRegistry.RegisterCallback
local fail=true
Syndicator.CallbackRegistry.RegisterCallback=function(self,event,fn,owner)
 if event=="MailCacheUpdate" and fail then fail=false; error("not yet ready") end
 return register(self,event,fn,owner)
end
''')

    def test_provider_pending_retries_are_bounded(self):
        self.check_lua('''
for index=1,25 do update() end
local before=readyReads
for index=1,25 do update() end
assert(readyReads==before and not I.snapshot().bankKnown)
''', PROVIDER + "\npending=true\n")

    def test_source_item_limit_rejects_entire_oversized_provider_source(self):
        self.check_lua('''
data.mail={}
for index=1,2001 do data.mail[index]={itemID=10000+index,itemCount=1} end
providerEvent("MailCacheUpdate"); update()
assert(byId(I.snapshot(),3).mail==30 and byId(I.snapshot(),10001)==nil)
''', PROVIDER)

    def test_four_source_union_accepts_exactly_eight_thousand_unique_items(self):
        self.check_lua('''
assert(#I.snapshot().items==8000)
assert(byId(I.snapshot(),1).bag==1 and byId(I.snapshot(),2001).bank==1)
assert(byId(I.snapshot(),4001).mail==1 and byId(I.snapshot(),6001).auction==1)
''', PROVIDER + '''
NUM_BAG_SLOTS=8; Constants={InventoryConstants={NumReagentBagSlots=1}}
bags={}; data.bank={}; data.mail={}; data.auctions={}
for bag=0,9 do
 bags[bag]={}; data.bank[bag+1]={}
 for slot=1,200 do
  local id=bag*200+slot
  bags[bag][slot]={itemID=id,stackCount=1}
  data.bank[bag+1][slot]={itemID=2000+id,itemCount=1}
 end
end
for id=1,2000 do
 data.mail[id]={itemID=4000+id,itemCount=1}
 data.auctions[id]={itemID=6000+id,itemCount=1}
end
''')


if __name__ == "__main__":
    unittest.main()
