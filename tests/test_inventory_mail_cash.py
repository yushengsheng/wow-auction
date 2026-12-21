"""Current-character income still in the inbox, using inert game APIs only."""
import unittest
from unittest.mock import patch

from tests import test_inventory_details_lua as fixture
from wow_auction.inventory import expire_display_sources, parse_inventory, prepare_inventory_update
from wow_auction.validation import ValidationError


HEADERS = r'''
local requests=0
TakeInboxMoney=function() requests=requests+1 end
TakeInboxItem=TakeInboxMoney
CheckInbox=TakeInboxMoney
mail[1].money=75
GetInboxHeaderInfo=function(i)
    local row=mail[i]
    return nil,nil,nil,nil,row.money,row.cod or 0,nil,row.expected or #row
end
'''


@unittest.skipUnless(fixture.runtime.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class InventoryCashLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.InventoryDetailsTests.setUpClass.__func__(cls)

    def check_lua(self, body, setup=""):
        fixture.InventoryDetailsTests.check_lua(self, body, setup + HEADERS)

    def test_complete_inbox_all_pages_no_cod_or_retrieval_and_manual_refresh(self):
        self.check_lua('''
assert(I.snapshot().mailMoney==nil and I.snapshot().mailMoneyAt==nil)
for i=2,9 do mail[i]={money=i} end
mail[10]={money=800,cod=300}; total=10
I.on_event("MAIL_SHOW"); assert(I.refresh())
local s=I.snapshot()
assert(s.mailMoney==119 and s.mailMoneyAt==clock and not s.mailCached)
assert(byId(s,1).mail==20 and s.money==12345)
mail[1].money=10; wallet=20000; bags[0][1].stackCount=9
assert(I.refresh())
s=I.snapshot()
assert(s.mailMoney==54 and s.money==20000 and byId(s,1).bag==12)
assert(requests==0)
''')

    def test_partial_pending_bad_headers_or_missing_attachments_keep_both_previous_values(self):
        self.check_lua('''
total=2; I.on_event("MAIL_SHOW"); I.refresh()
assert(I.snapshot().mailMoney==nil and not I.snapshot().mailKnown)
total=1; I.refresh(); local at=clock
mail[1][1].quantity=10; clock=clock+1
local function checkCached()
    I.refresh(); local s=I.snapshot()
    assert(s.mailMoney==75 and s.mailMoneyAt==at and s.mailCached)
    assert(s.mailAt==at and byId(s,1).mail==20)
end
total=2; checkCached()
total=1; mail[1].money=nil; checkCached()
mail[1].money=0; mail[1].expected=2; checkCached()
mail[1].expected=1; mail[1].cod=-1; checkCached()
mail[1].cod=0; mail[1].money=9007199254740991; mail[2]={money=1}; total=2; checkCached()
mail={}; total=0; C_Mail={IsCommandPending=function() return true end}; checkCached()
C_Mail=nil; I.refresh(); local s=I.snapshot()
assert(s.mailMoney==0 and not s.mailCached and s.mailMoneyAt==clock and byId(s,1).mail==0)
''')

    def test_collect_and_close_in_one_frame_does_not_double_count_wallet(self):
        self.check_lua('''
I.on_event("MAIL_SHOW"); I.refresh(); local at=clock
clock=clock+5; wallet=wallet+75; mail[1].money=0
I.on_event("MAIL_INBOX_UPDATE"); I.on_event("MAIL_CLOSED")
local immediate=I.snapshot()
assert(immediate.money==12420 and immediate.mailMoney==0 and immediate.mailCached)
local reads=0
GetInboxNumItems=function() reads=reads+1; return 0,0 end
frameScripts.OnUpdate(nil,0.25)
I.init(db); clock=clock+10; assert(I.refresh())
local s=I.snapshot()
assert(s.money==12420 and s.mailMoney==0 and s.mailMoneyAt==at+5 and s.mailCached and reads==0)
clock=at+5+72*3600; s=I.snapshot()
assert(s.mailMoney==nil and s.mailMoneyAt==nil and not s.mailKnown)
''')

    def test_hidden_mail_frame_without_mail_closed_does_not_renew_cache(self):
        self.check_lua('''
I.on_event("MAIL_SHOW"); I.refresh(); local at=clock
WAA_Mailbox={is_open=function() return false end}
clock=clock+10; mail={}; total=0
I.refresh()
local s=I.snapshot()
assert(s.mailCached and s.mailAt==at and s.mailMoneyAt==at and s.mailMoney==75)
assert(byId(s,1).mail==20)
''')

    def test_pending_collection_and_close_cannot_count_the_same_coins_twice(self):
        self.check_lua('''
I.on_event("MAIL_SHOW"); I.refresh()
C_Mail={IsCommandPending=function() return true end}
wallet=wallet+75; mail[1].money=0
I.on_event("MAIL_INBOX_UPDATE"); I.on_event("MAIL_CLOSED"); I.refresh()
local s=I.snapshot()
assert(s.money==12420 and s.mailMoney==nil and s.mailCached)
C_Mail=nil; I.on_event("MAIL_SHOW"); I.refresh()
assert(I.snapshot().mailMoney==0)
''')

    def test_item_provider_cannot_refresh_cash_and_character_changes_drop_old_values(self):
        self.check_lua('''
assert(I.snapshot().mailKnown and I.snapshot().mailMoney==nil)
I.on_event("MAIL_SHOW"); I.refresh(); I.on_event("MAIL_CLOSED")
local at=clock; clock=clock+10
data.mail[1].itemCount=9; providerEvent("MailCacheUpdate"); update()
assert(I.snapshot().mailMoney==75 and I.snapshot().mailMoneyAt==at)
clock=at+72*3600; local s=I.snapshot()
assert(s.mailKnown and byId(s,3).mail==9 and s.mailMoney==nil)
I.on_event("MAIL_SHOW"); I.refresh(); assert(I.snapshot().mailMoney==75)
actor="character-b"; providerName="Other"; assert(I.refresh())
assert(I.snapshot().mailMoney==nil and not I.snapshot().mailKnown)
''', fixture.PROVIDER)

    def test_failed_refresh_does_not_invent_balance_or_report_success(self):
        self.check_lua('''
GetMoney=function() error("not ready") end
assert(I.refresh()==false and I.snapshot().money==12345 and I.snapshot().incomplete)
actor="character-b"; assert(I.refresh()==false and I.snapshot().money==nil)
GetMoney=function() return 0 end
bags[0][1].stackCount=nil
assert(I.refresh()==false and I.snapshot().money==0)
actor=nil; assert(I.refresh()==false and I.snapshot()==nil)
''')


def snapshot(**changes):
    return parse_inventory({"identity": "role", "marketKey": "market", "items": [], **changes})


class InventoryCashProjectionTests(unittest.TestCase):
    def test_missing_balance_and_old_addon_or_unknown_mail_are_not_zero(self):
        self.assertIsNone(snapshot()["money"])
        self.assertNotIn("mailMoney", snapshot(mailKnown=True, mailAt=100))
        self.assertNotIn("mailMoney", snapshot(mailMoney=42, mailMoneyAt=100))
        self.assertNotIn("mailMoney", snapshot(mailKnown=True, mailMoney=42))
        for amount in (-1, True, 1.5, 2**53):
            with self.subTest(amount=amount), self.assertRaises(ValidationError):
                snapshot(mailKnown=True, mailAt=100, mailMoney=amount)

    @patch("wow_auction.inventory.time.time", return_value=101)
    def test_retain_same_character_only_and_replace_with_known_zero(self, _):
        previous = snapshot(mailKnown=True, mailAt=100, mailMoney=75)
        for change in ({}, {"identity": "other"}, {"marketKey": "other"}):
            update = prepare_inventory_update({"inventory": snapshot(**change)}, previous)["inventory"]
            self.assertEqual(update.get("mailMoney"), None if change else 75)
        current = snapshot(mailKnown=True, mailAt=101, mailMoney=0, money=75)
        resolved = prepare_inventory_update({"inventory": current}, previous)["inventory"]
        self.assertEqual((resolved["mailMoney"], resolved["mailMoneyAt"], resolved["money"]), (0, 101, 75))

    def test_provider_or_disconnected_view_cannot_renew_cash_deadline(self):
        previous = snapshot(mailKnown=True, mailExpiresAt=500000, mailMoney=75, mailMoneyAt=100)
        with patch("wow_auction.inventory.time.time", return_value=100 + 72 * 3600):
            for result in (expire_display_sources(previous), prepare_inventory_update({}, previous)["inventory"]):
                self.assertTrue(result["mailKnown"])
                self.assertNotIn("mailMoney", result)
                self.assertNotIn("mailMoneyAt", result)
        self.assertEqual(previous["mailMoney"], 75)
