"""Trade annotations against a review candidate or the actual, inert Lua add-on."""
import os
from pathlib import Path
import unittest

from tests import test_market_lua as base
from tests.test_serial_trade_lua import FIXTURE


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class TradeAnnotationLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()
        override = os.environ.get("WAA_TRADE_ANNOTATION_SOURCE")
        cls.source = Path(override).read_text(encoding="utf-8-sig") if override else base.MarketLuaTests.source
        cls.mail_source = (base.SOURCE.parent / "Mailbox.lua").read_text(encoding="utf-8-sig")

    def check_lua(self, body, *, mailbox=False):
        case = base.MarketLuaTests()
        case.source = ("do\n" + self.mail_source + "\nend\n" if mailbox else "") + self.source
        case.check_lua(FIXTURE + body)

    def test_market_price_is_always_best_ask_with_seller_and_quantity_as_information(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,minSellers=100,minQuantity=1000,filterEnabled=true})})
local it=fresh(3371,{row(5,2,1),row(10,1000,100)})
assert(it.rawPrice==5 and it.price==5 and it.effectiveLevel==1 and it.filteredLevels==0)
assert(it.priceQuantity==2 and it.priceSellers==1 and it.priceStatus=="valid")
assert(sellPrice(DB.config.rules[1],it)==5)
''')

    def test_unknown_seller_count_does_not_replace_best_ask_or_enable_noncommodity_trading(self):
        self.check_lua(r'''
local r=rule({filterEnabled=true,minSellers=100,minQuantity=1000})
local clock=serial({r})
local it=fresh(3371,{row(5,3,nil),row(10,1000,100)})
assert(it.price==5 and it.priceStatus=="valid" and not it.sellerCountKnown)
invalidateMarket(it,false); it.kind="item"
applyMarket(r,it,{{price=5,quantity=1,own=0}},false,false,0)
assert(it.priceStatus=="unsupported")
''')

    def test_buy_uses_only_best_ask_external_supply_and_never_adds_higher_level(self):
        self.check_lua(r'''
local r=rule({buyMax=10,buyBatch=10,sellEnabled=false})
serial({r})
local it=fresh(3371,{row(5,5,2,{"player","other"},3),row(8,100,4)})
local p=assert(buyPlan(r,it))
assert(p.qty==2 and p.price==5 and p.total==10)
it=fresh(3371,{row(5,3,1,{"player"},3),row(8,100,4)})
assert(not buyPlan(r,it),"own best ask must not become a higher-price buy")
''')

    def test_quote_unit_limit_short_circuits_before_budget_wallet_or_total_checks(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
arm(); executeAction()
local id=S.op.intent.actionId
local reads=0
GetMoney=function() reads=reads+1; error("wallet must not be consulted for rejected unit price") end
onEvent("COMMODITY_PRICE_UPDATED",11,10)
assert(reads==0 and not S.pending and not DB.transaction and S.lastResult.actionId==id)
''')

    def test_purchase_server_receipts_never_mutate_or_confirm_a_buy(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local tx=buy(clock)
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371)
onEvent("COMMODITY_PURCHASE_FAILED",3371)
assert(DB.transaction==tx and tx.serverReceipt==nil and DB.spent==0)
paid(clock,tx.total)
assert(not DB.transaction and DB.spent==tx.total and counter(3371).bought==tx.qty)
''')

    def test_sell_confirms_on_observed_wallet_debit_without_waiting_for_bag(self):
        self.check_lua(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); beginSerial(clock)
arm(); executeAction(); local tx=assert(DB.transaction)
paid(clock,9)
assert(not DB.transaction and counter(3371).sold==tx.qty and bagItems(3371,false)==200)
assert(DB.receipts[1].depositStatus=="confirmed" and DB.receipts[1].depositCopper==9)
''')

    def test_sell_bag_only_confirmation_keeps_unknown_deposit_and_can_observe_it_later(self):
        self.check_lua(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); Mail.bind(DB); beginSerial(clock)
arm(); executeAction(); local tx=assert(DB.transaction)
stock(199); onEvent("BAG_UPDATE_DELAYED")
assert(not DB.transaction and counter(3371).sold==1 and #DB.pendingDepositObservations==1)
assert(DB.mailDeposits[1].status=="unknown" and DB.mailDeposits[1].copper==0)
assert(DB.receipts[1].depositStatus=="unknown" and DB.receipts[1].depositCopper==nil)
paid(clock,9)
assert(#DB.pendingDepositObservations==0 and #DB.mailDeposits==1)
assert(DB.mailDeposits[1].status=="confirmed" and DB.mailDeposits[1].copper==9)
assert(DB.receipts[1].depositStatus=="confirmed" and DB.receipts[1].depositCopper==9)
assert(counter(3371).sold==1 and #DB.receipts==1 and clock.posts==1)
''', mailbox=True)

    def test_zero_deposit_requires_bag_change_and_never_confirms_from_unchanged_wallet(self):
        self.check_lua(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); Mail.bind(DB)
AH.CalculateCommodityDeposit=function() return 0 end
beginSerial(clock); arm(); executeAction(); local tx=assert(DB.transaction)
onEvent("PLAYER_MONEY"); onEvent("AUCTION_HOUSE_AUCTION_CREATED",123)
assert(DB.transaction==tx and counter(3371).sold==0)
stock(199); onEvent("BAG_UPDATE_DELAYED")
assert(not DB.transaction and counter(3371).sold==1)
assert(DB.mailDeposits[1].status=="confirmed" and DB.mailDeposits[1].copper==0)
''', mailbox=True)

    def test_old_deposit_watch_and_wallet_error_do_not_block_bag_only_confirmation(self):
        self.check_lua(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); Mail.bind(DB); beginSerial(clock)
local old={kind="sell",sourceSession=S.session,actionId="previous-post",itemId=3371,
 qty=1,at=epoch()-1,depositCopper=7,depositMoneyBefore=clock.money,
 depositObserveUntil=epoch()+10,depositStatus="unknown"}
DB.pendingDepositObservations={old}
arm(); executeAction(); local tx=assert(DB.transaction)
assert(old.depositAmbiguous and clock.posts==1)
GetMoney=function() error("fixture wallet temporarily unavailable") end
stock(199); onEvent("BAG_UPDATE_DELAYED")
assert(not DB.transaction and counter(3371).sold==1 and #DB.receipts==1)
assert(DB.receipts[1].actionId==tx.actionId and DB.receipts[1].depositStatus=="unknown")
assert(DB.receipts[1].depositCopper==nil and DB.receipts[1].depositActualCopper==nil)
assert(#DB.mailDeposits==1 and DB.mailDeposits[1].status=="unknown" and DB.mailDeposits[1].copper==0)
assert(#DB.pendingDepositObservations==2 and DB.pendingDepositObservations[1]==old)
assert(old.depositStatus=="unknown" and old.depositActualCopper==nil and clock.posts==1)
''', mailbox=True)

    def test_later_buy_does_not_block_or_become_a_previous_unknown_deposit(self):
        self.check_lua(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false}),rule({itemId=3372,buyMax=10,sellEnabled=false})})
Mail.bind(DB); beginSerial(clock); arm(); executeAction()
stock(199); onEvent("BAG_UPDATE_DELAYED")
assert(not DB.transaction and #DB.pendingDepositObservations==1)
advance(clock); assert(S.pending.itemId==3372)
local tx=buy(clock); paid(clock,tx.total)
assert(not DB.transaction and DB.spent==tx.total and counter(3372).bought==tx.qty)
assert(DB.mailDeposits[1].status=="unknown" and DB.mailDeposits[1].copper==0)
assert(DB.pendingDepositObservations[1].depositAmbiguous)
''', mailbox=True)

    def test_legacy_query_history_does_not_block_an_available_native_interface(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
S.queryTimes={}; for i=1,90 do S.queryTimes[i]=clock.now end
AH.IsThrottledMessageSystemReady=function() return true end
arm(); executeAction()
assert(S.op and S.op.kind=="quote" and not S.pending and not S.apiWaiting)
assert(not S.throttleUntil and not DB.transaction and clock.buys==0)
''')

    def test_native_not_ready_wait_is_bounded_and_pause_cancels_it_immediately(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
AH.IsThrottledMessageSystemReady=function() return false end
tick(); local started=assert(S.apiWaitStarted)
assert(S.apiWaiting and S.phase=="waiting_api" and S.executionSnapshot().stage=="wait_api")
clock.now=started+59; tick()
assert(S.apiWaitStarted==started and not S.throttleUntil and not DB.transaction and clock.buys==0)
command("WAA1|pause-api-wait|PAUSE",true,true)
assert(not S.running and not S.apiWaiting and not S.apiWaitStarted and not S.apiResumeItem)
AH.IsThrottledMessageSystemReady=function() return true end
clock.now=started+100; tick(); assert(not S.pending and not DB.transaction and clock.buys==0)
''')

    def test_busy_confirm_discards_unsubmitted_quote_and_requires_fresh_search_after_ready(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
arm(); executeAction(); local p=S.op.intent
onEvent("COMMODITY_PRICE_UPDATED",10,p.qty*10)
local oldAction=S.pending.actionId
AH.IsThrottledMessageSystemReady=function() return false end
arm(); executeAction(); local started=assert(S.apiWaitStarted)
assert(not S.pending and not DB.transaction and S.apiResumeItem==3371 and clock.buys==0)
assert(S.lastResult.actionId==oldAction and S.lastResult.status=="not_sent" and not S.throttleUntil)
clock.now=started+31; tick()
assert(S.apiWaiting and #clock.searches==1 and not S.op and not S.pending)
AH.IsThrottledMessageSystemReady=function() return true end
onEvent("AUCTION_HOUSE_THROTTLED_SYSTEM_READY"); tick(); reads(clock)
assert(S.pending and S.pending.kind=="buy" and S.pending.actionId~=oldAction)
assert(#clock.searches==2 and item(3371).at==epoch() and clock.buys==0)
''')

    def test_already_submitted_order_keeps_confirmation_while_native_interface_is_not_ready(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local tx=buy(clock)
AH.IsThrottledMessageSystemReady=function() return false end
tick(); assert(DB.transaction==tx and S.executionSnapshot().stage=="confirm")
paid(clock,tx.total)
assert(not DB.transaction and DB.spent==tx.total and clock.buys==1)
''')

    def test_stale_owned_snapshot_is_refreshed_before_search_without_double_market_query(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})})
S.ownedAt=epoch()-16; S.scanRules=DB.config.rules; S.scanIndex=0; S.scanActive=true; S.scanGeneration=S.generation
nextItem()
assert(S.send and S.send.kind=="owned" and #clock.searches==0)
reads(clock)
assert(#clock.searches==1 and S.pending and S.pending.kind=="buy")
''')

    def test_snapshot_replaces_bag_wallet_and_owned_with_current_native_values(self):
        self.check_lua(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
stock(17); clock.money=876543
owned({ownRow(99,12,8)})
local value=snapshot()
assert(value.money==876543 and value.items[1].bag==17 and value.items[1].owned==8)
stock(3); clock.money=765432; owned({ownRow(99,12,2)})
value=snapshot()
assert(value.money==765432 and value.items[1].bag==3 and value.items[1].owned==2)
assert(value.owned[1].quantity==2 and value.ownedComplete)
''')


if __name__ == "__main__":
    unittest.main()
