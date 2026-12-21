"""Real post/deposit and mailbox refund paths with inert native Lua APIs."""
from pathlib import Path
import unittest

from tests import test_market_lua as base


FIXTURE = r'''
Mail.bind(DB)
local balance, posted, calculated, submittedPost = 1000, 0, 0, nil
GetMoney=function() return balance end
local function deposits() return Mail.snapshot(arr).depositReceipts end
local function startPost(amount, deferred)
 local r=rule()
 DB.config.rules={r}
 owned({}); assert(refreshOwnedCache())
 local it=market({row(10,100,4)},r)
 it.at,it.scanSeq=1000,1
 stock(10)
 Enum={ItemCommodityStatus={Commodity=1},AuctionHouseSortOrder={Name=0}}
 AH.GetItemCommodityStatus=function() return 1 end
 AH.CalculateCommodityDeposit=function()
  calculated=calculated+1
  return amount
 end
 AH.PostCommodity=function()
  posted=posted+1
  submittedPost=DB.transaction
  if not deferred then balance=balance-amount end
 end
 AH.QueryOwnedAuctions=function() end
 setPending({kind="sell",itemId=3371,qty=1,price=10,generation=1})
 armSell(); executeAction()
 return submittedPost
end
local function confirmPost(tx, id)
 id=id or 123
 owned({ownRow(id,tx.price,tx.qty,tx.itemId)})
 onEvent("AUCTION_HOUSE_AUCTION_CREATED",id)
 stock(9)
 onEvent("BAG_UPDATE_DELAYED")
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
class MailDepositLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass.__func__(cls)
        mailbox = (Path(__file__).parents[1] / "addon/WoWAuctionAssist/Mailbox.lua").read_text("utf-8-sig")
        cls.source = "do\n" + mailbox + "\nend\n" + cls.source

    def check_lua(self, body):
        base.MarketLuaTests.check_lua(self, FIXTURE + body)

    def check_reload(self, before, after):
        state = self.lua.luaL_newstate()
        self.assertTrue(state)
        try:
            self.lua.luaL_openlibs(state)
            chunks = (base.PRELUDE + self.source + base.FIXTURE + FIXTURE + before + "\nSAVED_DB=DB",
                      base.PRELUDE + self.source + base.FIXTURE + FIXTURE +
                      '\nDB=SAVED_DB; Mail.bind(DB); S.session="after-reload"; S.running=false; S.ah=true;\n' + after)
            for chunk in chunks:
                result = self.lua.luaL_loadstring(state, chunk.encode("utf-8"))
                if not result:
                    result = self.lua.lua_pcall(state, 0, 0, 0)
                if result:
                    error = self.lua.lua_tolstring(state, -1, None)
                    self.fail(error.decode("utf-8", "replace") if error else f"Lua error {result}")
        finally:
            self.lua.lua_close(state)

    def test_post_freezes_deposit_and_balance_before_api_and_records_at_confirmation(self):
        self.check_lua(r'''
local tx=startPost(3)
assert(posted==1 and calculated==1 and tx.depositCopper==3 and tx.depositMoneyBefore==1000)
assert(tx.depositPaid and balance==997 and #deposits()==1 and not DB.transaction)
confirmPost(tx)
local receipt=deposits()[1]
assert(#DB.mailDeposits==1 and receipt.status=="confirmed" and receipt.copper==3)
assert(receipt.session==tx.sourceSession and receipt.request==tx.actionId and receipt.at==1000)
assert(receipt.itemId==3371 and receipt.quantity==1 and DB.spent==0)
assert(DB.receipts[1].depositStatus=="confirmed" and DB.receipts[1].depositCopper==3)
local value=snapshot()
assert(value.telemetry.mailMoneyVersion==1 and value.telemetry.mailDepositVersion==1)
assert(not value.mail.open and value.mail.depositReceipts[1].copper==3)
receipt.copper=999
assert(deposits()[1].copper==3)
''')

    def test_paid_evidence_is_frozen_and_never_recalculated_from_later_quote(self):
        self.check_lua(r'''
local tx=startPost(3)
AH.CalculateCommodityDeposit=function() error("must not reprice a historical post") end
balance=900
confirmPost(tx)
assert(deposits()[1].status=="confirmed" and deposits()[1].copper==3)
''')

    def test_delayed_exact_wallet_debit_can_confirm_in_same_original_session(self):
        self.check_lua(r'''
local tx=startPost(3,true)
assert(not tx.depositPaid and #deposits()==0)
balance=997
confirmPost(tx)
assert(tx.depositPaid and deposits()[1].status=="confirmed" and deposits()[1].copper==3)
''')

    def test_unproven_wallet_debit_is_unknown_not_zero_expense(self):
        for after in ("balance=1000", "GetMoney=function() return nil end"):
            with self.subTest(after=after):
                self.check_lua(r'''
local tx=startPost(3,true)
''' + after + r'''
confirmPost(tx)
assert(not DB.transaction and #DB.receipts==1 and counter(3371).sold==1)
local receipt=deposits()[1]
assert(receipt.status=="unknown" and receipt.copper==0)
assert(not DB.anomalies and DB.receipts[1].depositStatus=="unknown")
''')

    def test_observed_smaller_debit_records_actual_amount_instead_of_deposit_estimate(self):
        self.check_lua(r'''
local tx=startPost(3,true)
balance=998
onEvent("PLAYER_MONEY")
assert(not DB.transaction and counter(3371).sold==1)
assert(deposits()[1].status=="confirmed" and deposits()[1].copper==2)
assert(DB.receipts[1].depositCopper==2 and tx.depositExpectedCopper==3)
''')

    def test_unrelated_debit_cannot_confirm_a_post_or_be_reused_after_a_refund(self):
        for error in ('', 'onEvent("AUCTION_MULTISELL_FAILURE")'):
            with self.subTest(error=error):
                self.check_lua(r'''
local tx=startPost(3,true)
''' + error + r'''
balance=500
onEvent("PLAYER_MONEY")
assert(DB.transaction==tx and counter(3371).sold==0 and #deposits()==0)
balance=997
onEvent("PLAYER_MONEY")
assert(DB.transaction==tx and counter(3371).sold==0)
stock(9)
onEvent("BAG_UPDATE_DELAYED")
assert(not DB.transaction and counter(3371).sold==1 and posted==1)
assert(deposits()[1].status=="unknown" and DB.receipts[1].depositCopper==nil)
''')

    def test_post_failure_prevents_wallet_only_confirmation_even_for_an_exact_debit(self):
        self.check_lua(r'''
local tx=startPost(3,true)
onEvent("AUCTION_MULTISELL_FAILURE")
onEvent("UI_ERROR_MESSAGE",123)
balance=997
onEvent("PLAYER_MONEY")
assert(DB.transaction==tx and counter(3371).sold==0 and #deposits()==0)
confirmPost(tx)
assert(not DB.transaction and counter(3371).sold==1)
assert(deposits()[1].status=="unknown" and DB.receipts[1].depositCopper==nil)
''')

    def test_unrelated_debit_after_bag_confirmation_leaves_deposit_unknown(self):
        self.check_lua(r'''
local tx=startPost(3,true)
confirmPost(tx)
assert(deposits()[1].status=="unknown")
balance=500
onEvent("PLAYER_MONEY")
balance=997
onEvent("PLAYER_MONEY")
assert(deposits()[1].status=="unknown" and deposits()[1].copper==0)
assert(DB.receipts[1].depositStatus=="unknown" and DB.receipts[1].depositCopper==nil)
assert(counter(3371).sold==1 and posted==1)
''')

    def test_matching_deposit_above_listing_value_survives_late_failure(self):
        self.check_lua(r'''
local tx=startPost(20)
assert(tx.price*tx.qty==10 and not DB.transaction)
onEvent("AUCTION_MULTISELL_FAILURE")
assert(counter(3371).sold==1 and #deposits()==1 and deposits()[1].copper==20)
assert(DB.receipts[1].depositStatus=="confirmed" and DB.receipts[1].depositCopper==20)
''')

    def test_failure_after_bag_confirmation_only_disables_late_wallet_attribution(self):
        self.check_lua(r'''
local tx=startPost(3,true)
confirmPost(tx)
onEvent("AUCTION_MULTISELL_FAILURE")
balance=997
onEvent("PLAYER_MONEY")
assert(counter(3371).sold==1 and #DB.receipts==1 and DB.receipts[1].status=="confirmed")
assert(DB.receipts[1].depositStatus=="unknown" and deposits()[1].status=="unknown")
''')

    def test_zero_estimate_cannot_claim_an_unrelated_wallet_payment(self):
        self.check_lua(r'''
local tx=startPost(0,true)
balance=999
onEvent("PLAYER_MONEY")
assert(DB.transaction==tx and counter(3371).sold==0)
confirmPost(tx)
assert(counter(3371).sold==1 and deposits()[1].status=="unknown")
''')

    def test_unknown_wallet_never_blocks_bag_confirmation_or_turns_zero_estimate_into_paid_deposit(self):
        for amount in (0, 3):
            with self.subTest(amount=amount):
                self.check_lua(r'''
local tx=startPost(''' + str(amount) + r''',true)
GetMoney=function() return nil end
stock(9)
onEvent("BAG_UPDATE_DELAYED")
assert(not DB.transaction and counter(3371).sold==1 and #DB.receipts==1)
assert(DB.receipts[1].depositStatus=="unknown" and DB.receipts[1].depositCopper==nil)
assert(deposits()[1].status=="unknown" and deposits()[1].copper==0)
assert(#DB.pendingDepositObservations==1 and posted==1)
''')

    def test_zero_deposit_requires_reliable_zero_and_confirmed_listing(self):
        self.check_lua(r'''
local tx=startPost(0)
assert(#deposits()==0 and tx.depositPaid)
confirmPost(tx)
assert(deposits()[1].status=="confirmed" and deposits()[1].copper==0)
''')

    def test_unsubmitted_invalid_or_insufficient_deposit_never_creates_expense(self):
        for amount in ("nil", "-1", "1.5", "2000", "0/0"):
            with self.subTest(amount=amount):
                self.check_lua(r'''
startPost(''' + amount + r''')
assert(posted==0 and not DB.transaction and #deposits()==0 and balance==1000)
''')

    def test_late_failure_or_pause_never_downgrades_observed_actual_debit(self):
        for event in ('recordUnconfirmedSell("timeout")', 'onEvent("AUCTION_MULTISELL_FAILURE")',
                      'pause(false)'):
            with self.subTest(event=event):
                self.check_lua(r'''
local tx=startPost(3)
''' + event + r'''
if DB.transaction then assert(DB.transaction==tx); skipAttempt("fixture confirmation deadline",true) end
assert(not DB.transaction and #deposits()==1 and deposits()[1].status=="confirmed")
assert(deposits()[1].copper==3 and balance==997 and posted==1 and counter(3371).sold==1)
''')

    def test_expiration_or_confirmed_cancellation_does_not_refund_paid_deposit(self):
        self.check_lua(r'''
local tx=startPost(3)
confirmPost(tx)
owned({}); onEvent("OWNED_AUCTIONS_UPDATED")
assert(#deposits()==1 and deposits()[1].copper==3)
DB.transaction={kind="cancel",sourceSession=S.session,actionId="cancel-one",itemId=3371,
 qty=1,price=10,auctionId=123,at=1000,cancelNew=true}
S.running=false
successTransaction("canceled")
assert(#deposits()==1 and deposits()[1].status=="confirmed" and deposits()[1].copper==3)
assert(balance==997)
''')

    def test_post_and_deposit_replay_deduplicate_by_original_session_and_action(self):
        self.check_lua(r'''
local tx=startPost(3); confirmPost(tx)
Mail.record_deposit(tx,true,S.session,1001)
Mail.record_deposit(tx,false,S.session,1002)
assert(#deposits()==1 and deposits()[1].status=="confirmed" and deposits()[1].copper==3)
assert(deposits()[1].at==1000 and posted==1)
''')

    def test_conflicting_duplicate_cannot_reassign_original_paid_deposit(self):
        self.check_lua(r'''
local tx=startPost(3); confirmPost(tx)
local conflicting={kind="sell",sourceSession=tx.sourceSession,actionId=tx.actionId,itemId=3372,
 qty=1,depositCopper=7,depositMoneyBefore=1000,depositPaid=true,at=1000}
Mail.record_deposit(conflicting,true,S.session,1001)
assert(#deposits()==1 and deposits()[1].itemId==3371 and deposits()[1].copper==3)
assert(conflicting.depositStatus=="unknown" and conflicting.depositActualCopper==nil)
''')

    def test_restart_retains_paid_proof_and_recheck_never_submits_post_again(self):
        self.check_reload(r'''
local tx=startPost(3)
assert(tx.depositPaid and #DB.mailDeposits==1 and not DB.transaction)
SAVED_POST=tx
''', r'''
local tx=SAVED_POST
AH.QueryOwnedAuctions=function() end
Enum={AuctionHouseSortOrder={Name=0}}
confirmPost(tx)
assert(#deposits()==1 and deposits()[1].status=="confirmed" and deposits()[1].copper==3)
assert(deposits()[1].session~="after-reload" and posted==0)
Mail.record_deposit(tx,true,S.session,1001)
assert(#deposits()==1)
''')

    def test_restart_does_not_infer_paid_deposit_from_coincidentally_matching_balance(self):
        self.check_reload(r'''
startPost(3,true)
''', r'''
local tx=DB.transaction
balance=997
AH.QueryOwnedAuctions=function() end
Enum={AuctionHouseSortOrder={Name=0}}
confirmPost(tx)
assert(not DB.transaction and counter(3371).sold==1 and DB.receipts[1].depositStatus=="unknown")
assert(deposits()[1].status=="unknown" and deposits()[1].copper==0 and posted==0)
''')

    def test_legacy_confirmed_sell_has_unknown_deposit_without_historical_import(self):
        self.check_lua(r'''
DB.receipts={{sourceSession="old",actionId="old-sell",kind="sell",itemId=3371,qty=1,
 price=10,total=0,at=900,status="confirmed"}}
Mail.bind(DB)
assert(#deposits()==0 and receiptValue(DB.receipts[1]).depositStatus=="unknown")
assert(receiptValue(DB.receipts[1]).depositCopper==nil)
local tx=pendingSell()
S.running=false
successTransaction("legacy verified listing")
assert(#deposits()==1 and deposits()[1].status=="unknown" and deposits()[1].copper==0)
assert(calculated==0)
''')

    def test_deposit_evidence_is_bounded_and_survives_mail_rebinding(self):
        self.check_lua(r'''
for i=1,129 do
 Mail.record_deposit({kind="sell",sourceSession="original",actionId=tostring(i),itemId=3371,
  qty=1,depositCopper=0,depositMoneyBefore=1000,depositPaid=true,at=1000},true,"original",1000)
end
assert(#DB.mailDeposits==128 and deposits()[1].request=="2")
Mail.bind(DB)
assert(#deposits()==128 and deposits()[128].request=="129")
assert(getmetatable(deposits())==ARRAY)
''')

    def test_refunded_deposit_is_already_in_actual_mail_gold_and_offsets_prior_expense(self):
        self.check_lua(r'''
local tx=startPost(3); confirmPost(tx)
local mailGold=117
MailFrame={IsShown=function() return true end}
C_Mail={IsCommandPending=function() return false end,CanCheckInbox=function() return false end}
GetInboxNumItems=function() return 1,1 end
GetInboxHeaderInfo=function() return 1,1,"private","private",mailGold,0,29,0,false,false,false,false,false end
GetInboxInvoiceInfo=function() return "seller","Material","private",120,120,3,6,0,0,0,1 end
GetInboxItem=function() end
GetInboxItemLink=function() end
TakeInboxMoney=function() balance=balance+mailGold; mailGold=0 end
local ctx={now=100,session=S.session,blocked=false}
assert(Mail.command("scan","MAILSCAN",{"WAA1","scan","MAILSCAN"},ctx))
local value=Mail.snapshot(arr)
assert(value.money.saleCopper==117)
assert(Mail.command("gold","MAILMONEY",{"WAA1","gold","MAILMONEY",value.scanId,
 tostring(value.revision),"1","0","0","117",S.session},ctx))
Mail.tick(100.2)
local result=Mail.snapshot(arr)
assert(result.receipts[1].status=="confirmed" and result.receipts[1].copper==117)
assert(result.receipts[1].copper-result.depositReceipts[1].copper==114)
assert(balance==1114)
''')
