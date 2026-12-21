"""Real addon action/event paths through the desktop parser and an in-memory ledger.

Only WoW APIs are inert fixtures. No game, account file, configuration, or on-disk
ledger is opened. Submitted and unsubmitted actions retain separate evidence.
"""
import copy
import ctypes
import json
import unittest

import wow_auction.desktop as desktop
import tests.test_market_lua as base
from tests.test_fair_scheduling import HELPERS
from tests.test_random_recovery_lua import RELOAD


FIXTURE = r'''
TRADE_CAPTURE = TRADE_CAPTURE or {}
TRADE_CALLS = TRADE_CALLS or {quotes=0, buys=0, posts=0, cancels=0}
local function capture(name)
    S.seq=S.seq+1
    TRADE_CAPTURE[name]=json(snapshot())
end
local function tradeSetup(overrides)
    local clock=multi({rule(overrides)})
    TRADE_MONEY=1000000
    GetMoney=function() return TRADE_MONEY end
    GetCurrentKeyBoardFocus=function() return nil end
    AH.StartCommoditiesPurchase=function() TRADE_CALLS.quotes=TRADE_CALLS.quotes+1 end
    AH.ConfirmCommoditiesPurchase=function() TRADE_CALLS.buys=TRADE_CALLS.buys+1 end
    AH.CancelAuction=function() TRADE_CALLS.cancels=TRADE_CALLS.cancels+1 end
    AH.GetItemCommodityStatus=function() return 1 end
    AH.CalculateCommodityDeposit=function() return 0 end
    AH.PostCommodity=function(_,_,qty,price)
        TRADE_CALLS.posts=TRADE_CALLS.posts+1
        TRADE_CALLS.lastQty,TRADE_CALLS.lastPrice=qty,price
    end
    Enum.ItemCommodityStatus={Commodity=1}
    fresh(3371,{row(10,100,3)}); planAction()
    return clock
end
local function tradeArm()
    if S.challenge == "" then
        command("WAA1|direct-unit-handshake|CHALLENGE|"..string.rep("c",32),true,true)
    end
    local id=assert(S.pending).actionId
    command("WAA1|arm"..id.."|ARM|"..id.."|"..S.session.."|"..S.challenge,true,true)
    assert(S.armed==id and S.ack=="arm"..id)
end
local function quoteBuy()
    capture("buy_ready")
    tradeArm(); executeAction(); capture("quoting")
    onEvent("COMMODITY_PRICE_UPDATED",10,10); capture("confirm_ready")
end
local function submitBuy()
    quoteBuy()
    tradeArm(); executeAction(); capture("buy_submitted")
end
local function finishBuy()
    local tx=assert(DB.transaction)
    TRADE_MONEY=tx.moneyBefore-tx.total
    onEvent("PLAYER_MONEY")
end
local function finishSell()
    local tx=assert(DB.transaction)
    stock(tx.bagBefore-tx.qty)
    TRADE_MONEY=tx.moneyBefore-tx.depositCopper
    onEvent("BAG_UPDATE_DELAYED")
    onEvent("PLAYER_MONEY")
    onEvent("OWNED_AUCTIONS_UPDATED")
    capture("sell_confirmed")
end
'''


class MemoryLedger(desktop.Ledger):
    def __init__(self):
        self.state = self.empty()

    def _save(self, value):
        self.state = copy.deepcopy(value)


BRIDGE = r'''
function TL_snapshot()
    S.seq=S.seq+1
    S.publishedAt=(S.publishedAt or 100)+.01
    return json(snapshot())
end
function TL_command(wire) command(wire,true,true) end
function TL_stock(quantity) stock(quantity) end
function TL_counts() return json(TRADE_CALLS) end
function TL_action()
    executeAction()
    if S.op and S.op.kind=="quote" then
        onEvent("COMMODITY_PRICE_UPDATED",10,10)
    elseif DB.transaction and DB.transaction.kind=="buy" then
        onEvent("COMMODITY_PURCHASE_SUCCEEDED",DB.transaction.itemId)
        finishBuy()
    elseif DB.transaction and DB.transaction.kind=="sell" then
        local tx=DB.transaction
        owned({ownRow(123,tx.price,tx.qty,tx.itemId)})
        onEvent("AUCTION_HOUSE_AUCTION_CREATED",123)
        finishSell()
    end
end
'''


class LuaTradeBridge:
    """Real ProtocolClient commands/actions; only WoW transport/server are inert."""
    def __init__(self, case, rule_source, setup_extra=""):
        self.case, self.lua = case, case.lua
        self.state = self.lua.luaL_newstate()
        case.assertTrue(self.state)
        self.lua.luaL_openlibs(self.state)
        self.commands, self.actions, self.before_action = [], 0, ""
        try:
            self.execute(base.PRELUDE + base.MarketLuaTests.source + base.FIXTURE + base.FRAME_ADAPTER + HELPERS + FIXTURE
                         + "\nTL_clock=tradeSetup(" + rule_source + ")\n" + BRIDGE + setup_extra)
        except BaseException:
            self.close()
            raise

    def execute(self, source, result=False):
        self.lua.lua_settop(self.state, 0)
        status = self.lua.luaL_loadstring(self.state, source.encode("utf-8"))
        if not status:
            status = self.lua.lua_pcall(self.state, 0, 1 if result else 0, 0)
        if status:
            error = self.lua.lua_tolstring(self.state, -1, None)
            self.case.fail(error.decode("utf-8", "replace") if error else "Lua bridge failed")
        if result:
            return self.lua.lua_tolstring(self.state, -1, None).decode("utf-8")

    def read_snapshot(self):
        return self.execute("return TL_snapshot()", True)

    def send_command(self, wire):
        self.commands.append(wire)
        self.last_command_submission = {"text": wire, "submitted": True}
        self.execute("TL_command(" + json.dumps(wire) + ")")

    def action(self):
        self.actions += 1
        self.execute(self.before_action + "\nTL_action()")

    def delay(self, seconds):
        self.execute("TL_clock.now=TL_clock.now+" + repr(seconds) + ";tick()")

    def close(self):
        if self.state:
            self.lua.lua_close(self.state)
            self.state = None


@unittest.skipUnless(base.DLL.is_file(), "Existing test Lua 5.1 DLL unavailable")
class TradeLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()
        cls.lua = base.MarketLuaTests.lua
        cls.lua.lua_settop.argtypes = [ctypes.c_void_p, ctypes.c_int]
        cls.lua.lua_settop.restype = None

    def run_lua(self, body, after_reload=None):
        state = self.lua.luaL_newstate()
        self.assertTrue(state)
        try:
            self.lua.luaL_openlibs(state)
            prefix = base.PRELUDE + base.MarketLuaTests.source + base.FIXTURE + base.FRAME_ADAPTER
            chunks = [prefix + HELPERS + FIXTURE + body]
            if after_reload is not None:
                chunks[0] += "\nWoWAuctionAssistDB=DB"
                chunks.append(prefix + RELOAD + FIXTURE + after_reload)
            output = None
            for chunk in chunks:
                self.lua.lua_settop(state, 0)
                chunk += "\nreturn json({states=TRADE_CAPTURE,calls=TRADE_CALLS})"
                status = self.lua.luaL_loadstring(state, chunk.encode("utf-8"))
                if not status:
                    status = self.lua.lua_pcall(state, 0, 1, 0)
                output = self.lua.lua_tolstring(state, -1, None)
                if status:
                    self.fail(output.decode("utf-8", "replace") if output else "Lua fixture failed")
            result = json.loads(output.decode("utf-8"))
            return ({name: desktop.parse_snapshot(value) for name, value in result["states"].items()},
                    result["calls"])
        finally:
            self.lua.lua_close(state)

    def trade_client(self, rule_source):
        bridge = LuaTradeBridge(self, rule_source)
        self.addCleanup(bridge.close)
        ledger = MemoryLedger()
        return desktop.ProtocolClient(bridge, ledger=ledger), bridge, ledger

    def test_protocol_client_steps_drive_actual_quote_and_confirm_actions(self):
        client, bridge, ledger = self.trade_client("{buyMax=10,buyCap=1,sellEnabled=false}")
        before = client.snapshot()
        prepared = client.step(expected_action=before)
        self.assertEqual(prepared["pending"], "confirm")
        self.assertNotEqual(prepared["actionId"], before["actionId"])
        self.assertIsNone(ledger.state["pending"])
        after = client.step(expected_action=prepared)
        self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["CHALLENGE", "ARM", "ARM"])
        self.assertEqual(bridge.actions, 2)
        self.assertEqual((after["spent"], after["buyCount"], after["runSpent"]), (10, 1, 10))
        self.assertIsNone(ledger.state["pending"])
        self.assertEqual(len(after["receipts"]), 1)
        self.assertEqual(after["receipts"][0]["kind"], "buy")

    def test_protocol_client_step_drives_actual_sell_and_owned_verification(self):
        client, bridge, ledger = self.trade_client("{buyEnabled=false,sellBatch=5,filterEnabled=false}")
        before = client.snapshot()
        after = client.step(expected_action=before)
        self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["CHALLENGE", "ARM"])
        self.assertEqual(bridge.actions, 1)
        self.assertIsNone(ledger.state["pending"])
        self.assertFalse(after["transaction"])
        self.assertEqual((after["receipts"][0]["qty"], after["receipts"][0]["auctionId"]), (5, 123))

    def test_protocol_client_observes_unsent_sell_drift_and_arm_expiry(self):
        for before_action in ("TL_stock(2)", "TL_clock.now=TL_clock.now+6"):
            with self.subTest(before_action=before_action):
                client, bridge, ledger = self.trade_client("{buyEnabled=false,sellBatch=5,filterEnabled=false}")
                bridge.before_action = before_action
                before = client.snapshot()
                after = client.step(expected_action=before)
                self.assertEqual(after["lastResult"], {"actionId": before["actionId"], "status": "not_sent"})
                self.assertFalse(after["transaction"])
                self.assertIsNone(ledger.state["pending"])
                calls = json.loads(bridge.execute("return TL_counts()", True))
                self.assertEqual((calls["buys"], calls["posts"]), (0, 0))

    def test_normal_buy_quote_confirm_receipt_settles_each_stage_once(self):
        states, calls = self.run_lua(r'''
tradeSetup({buyMax=10,buyCap=1,sellEnabled=false})
submitBuy()
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371); finishBuy(); capture("buy_confirmed")
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371); capture("duplicate")
''')
        ledger = MemoryLedger()
        ledger.prepare(states["buy_ready"])
        ledger.observe(states["quoting"])
        self.assertIsNotNone(ledger.state["pending"])
        ledger.observe(states["confirm_ready"])
        self.assertIsNone(ledger.state["pending"])
        self.assertNotEqual(states["buy_ready"]["actionId"], states["confirm_ready"]["actionId"])
        ledger.prepare(states["confirm_ready"])
        ledger.observe(states["buy_submitted"])
        self.assertIsNotNone(ledger.state["pending"])
        ledger.observe(states["buy_confirmed"])
        ledger.observe(states["duplicate"])
        self.assertIsNone(ledger.state["pending"])
        self.assertEqual((ledger.state["spent"], ledger.state["buyCount"]), (10, 1))
        self.assertEqual(len(states["duplicate"]["receipts"]), 1)
        self.assertEqual((calls["quotes"], calls["buys"], calls["posts"]), (1, 1, 0))

    def test_sell_owned_before_or_after_created_event_confirms_exact_intent(self):
        for first_owned in (False, True):
            with self.subTest(first_owned=first_owned):
                states, calls = self.run_lua(r'''
tradeSetup({buyEnabled=false,sellBatch=5,filterEnabled=false})
capture("sell_ready"); tradeArm(); executeAction(); capture("sell_submitted")
owned({ownRow(123,10,5)})
''' + ('onEvent("OWNED_AUCTIONS_UPDATED")\n' if first_owned else '') + r'''
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123)
finishSell()
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123); capture("duplicate")
''')
                ledger = MemoryLedger()
                ledger.prepare(states["sell_ready"])
                ledger.observe(states["sell_submitted"])
                self.assertIsNotNone(ledger.state["pending"])
                ledger.observe(states["sell_confirmed"])
                ledger.observe(states["duplicate"])
                self.assertIsNone(ledger.state["pending"])
                receipt = states["duplicate"]["receipts"][0]
                self.assertEqual((receipt["qty"], receipt["price"], receipt["auctionId"]), (5, 10, 123))
                self.assertEqual(len(states["duplicate"]["receipts"]), 1)
                self.assertEqual((calls["posts"], calls["buys"], calls["lastQty"]), (1, 0, 5))

    def test_changed_sell_quantity_or_price_withdraws_old_action_then_replans(self):
        for change, qty, price in (
            ('stock(2)', 2, 10),
            ('item(3371).price=9', 5, 9),
        ):
            with self.subTest(change=change):
                states, calls = self.run_lua(r'''
local clock=tradeSetup({buyEnabled=false,sellBatch=5,filterEnabled=false})
capture("sell_ready"); tradeArm()
''' + change + r'''
executeAction(); capture("withdrawn")
assert(TRADE_CALLS.posts==0 and not DB.transaction)
AH.GetCommoditySearchResultInfo=function() return row(''' + str(price) + r''',100,3) end
finishReads(clock); capture("replanned")
tradeArm(); executeAction(); capture("new_submitted")
''')
                ledger = MemoryLedger()
                ledger.prepare(states["sell_ready"])
                ledger.observe(states["withdrawn"])
                self.assertIsNone(ledger.state["pending"])
                self.assertEqual(states["withdrawn"]["lastResult"],
                                 {"actionId": states["sell_ready"]["actionId"], "status": "not_sent"})
                self.assertNotEqual(states["replanned"]["actionId"], states["sell_ready"]["actionId"])
                self.assertEqual((states["replanned"]["intent"]["qty"], states["replanned"]["intent"]["price"]), (qty, price))
                self.assertEqual((calls["posts"], calls["lastQty"], calls["lastPrice"]), (1, qty, price))

    def test_armed_expiry_throttle_and_quote_cancellation_have_exact_not_sent(self):
        for failure in ("arm_expired", "throttled", "quote_timeout", "quote_paused", "quote_unavailable"):
            with self.subTest(failure=failure):
                body = r'''
local clock=tradeSetup({buyMax=10,buyCap=1,sellEnabled=false})
capture("before"); tradeArm()
'''
                if failure == "arm_expired":
                    body += "clock.now=106; executeAction()\n"
                elif failure == "throttled":
                    body += "AH.IsThrottledMessageSystemReady=function() return false end; executeAction()\n"
                else:
                    body += "executeAction()\n"
                    body += {"quote_timeout": "clock.now=111; tick()",
                             "quote_paused": 'command("WAA1|pause|PAUSE",true,true)',
                             "quote_unavailable": 'onEvent("COMMODITY_PRICE_UNAVAILABLE")'}[failure] + "\n"
                states, calls = self.run_lua(body + 'capture("after")')
                ledger = MemoryLedger()
                ledger.prepare(states["before"])
                ledger.observe(states["after"])
                self.assertIsNone(ledger.state["pending"])
                self.assertEqual(states["after"]["lastResult"],
                                 {"actionId": states["before"]["actionId"], "status": "not_sent"})
                self.assertFalse(states["after"]["transaction"])
                self.assertFalse(states["after"]["unknown"])
                self.assertEqual((calls["buys"], calls["posts"]), (0, 0))

    def test_confirmation_expiry_is_unsubmitted_and_preserves_counters(self):
        states, calls = self.run_lua(r'''
local clock=tradeSetup({buyMax=10,buyCap=1,sellEnabled=false})
quoteBuy(); tradeArm()
AH.GetQuoteDurationRemaining=function() return 0 end
executeAction(); capture("after")
''')
        ledger = MemoryLedger()
        ledger.prepare(states["confirm_ready"])
        ledger.observe(states["after"])
        self.assertIsNone(ledger.state["pending"])
        self.assertEqual((calls["buys"], ledger.state["spent"], ledger.state["buyCount"]), (0, 0, 0))

    def test_success_receipt_survives_real_reload_without_last_result(self):
        for kind in ("buy", "sell"):
            with self.subTest(kind=kind):
                body = (r'''
tradeSetup({buyMax=10,buyCap=1,sellEnabled=false}); submitBuy()
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371); finishBuy()
''' if kind == "buy" else r'''
tradeSetup({buyEnabled=false,sellBatch=5,filterEnabled=false})
capture("sell_ready"); tradeArm(); executeAction()
owned({ownRow(123,10,5)})
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123); finishSell()
''')
                states, calls = self.run_lua(body, 'capture("reloaded")')
                before = states["confirm_ready" if kind == "buy" else "sell_ready"]
                ledger = MemoryLedger()
                ledger.prepare(before)
                self.assertNotEqual(states["reloaded"]["session"], before["session"])
                self.assertEqual(states["reloaded"]["lastResult"], {})
                ledger.observe(states["reloaded"])
                self.assertIsNone(ledger.state["pending"])
                self.assertEqual(calls["buys"] if kind == "buy" else calls["posts"], 1)

    def test_quote_reload_has_no_financial_receipt_and_needs_explicit_recovery(self):
        states, calls = self.run_lua(r'''
tradeSetup({buyMax=10,buyCap=1,sellEnabled=false}); quoteBuy()
''', 'capture("reloaded")')
        ledger = MemoryLedger()
        ledger.prepare(states["buy_ready"])
        ledger.observe(states["reloaded"])
        self.assertIsNotNone(ledger.state["pending"])
        self.assertFalse(states["reloaded"]["transaction"])
        self.assertFalse(states["reloaded"]["unknown"])
        self.assertEqual(states["reloaded"]["receipts"], [])
        self.assertEqual(calls["buys"], 0)

    def test_reload_after_confirm_submission_archives_failure_and_releases_pending(self):
        states, calls = self.run_lua(r'''
tradeSetup({buyMax=10,buyCap=1,sellEnabled=false}); submitBuy()
''', 'capture("reloaded")')
        ledger = MemoryLedger()
        ledger.prepare(states["confirm_ready"])
        ledger.observe(states["reloaded"])
        self.assertIsNone(ledger.state["pending"])
        self.assertFalse(states["reloaded"]["transaction"])
        self.assertFalse(states["reloaded"]["unknown"])
        self.assertEqual(states["reloaded"]["failedAttempts"][0]["status"], "unconfirmed")
        self.assertEqual(states["reloaded"]["receipts"], [])
        self.assertEqual(calls["buys"], 1)

    def test_late_unidentified_buy_success_after_skip_does_not_change_statistics(self):
        states, calls = self.run_lua(r'''
local clock=tradeSetup({buyMax=10,buyCap=1,sellEnabled=false}); submitBuy()
clock.now=111; tick(); capture("timed_out")
onEvent("COMMODITY_PURCHASE_SUCCEEDED",3371); capture("late")
''')
        ledger = MemoryLedger()
        ledger.prepare(states["confirm_ready"])
        ledger.observe(states["timed_out"])
        ledger.observe(states["late"])
        self.assertIsNone(ledger.state["pending"])
        self.assertFalse(states["late"]["unknown"])
        self.assertEqual(states["late"]["failedAttempts"][0]["status"], "unconfirmed")
        self.assertEqual((ledger.state["spent"], ledger.state["buyCount"]), (0, 0))
        self.assertEqual((states["late"]["receipts"], calls["buys"]), ([], 1))


if __name__ == "__main__":
    unittest.main()
