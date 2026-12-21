"""Fixed v0.6.4 compatibility boundaries, verified with its actual release source.

The old wire, telemetry capabilities and SavedVariables fixture below were
captured from the verified v0.6.4 addon. No Git tag or old installation is needed.
Only native Lua with inert APIs is optional, matching the existing test suite.
"""
import contextlib
import io
import json
import unittest
from unittest.mock import Mock, patch

import wow_auction.desktop as desktop
from tests.test_desktop import FakeBridge, MemoryLedger, snapshot
from tests.test_hot_update import driver
import tests.test_market_lua as base
import tests.test_trade_lua as trade
from tests.test_random_recovery_lua import CLOCK, RELOAD
from tests.test_upgrade_lua import SERIALIZE


OLD_WIRE = "3371,43,2,29,111,222,3,17,0,0,1,1,1,1,2,50,1,1,0"
OLD_CAPABILITIES = {"fairSchedulingVersion": 1, "hotConfigVersion": 1,
                    "randomIntervalVersion": 1, "recoveryVersion": 1,
                    "rulesVersion": 4, "tradeSafetyVersion": 1, "uiVersion": "0.6.4"}
OLD_SAVED_VARS = r'''
WoWAuctionAssistDB={["buyCount"]=11,["config"]={["budget"]=54321,["interval"]=150,["interval_max"]=210,["rules"]={[1]={["buyBatch"]=1,["buyCap"]=100,["buyEnabled"]=false,["buyMax"]=0,["enabled"]=true,["filterEnabled"]=false,["itemId"]=3371,["maxListed"]=17,["minQuantity"]=50,["minSellers"]=2,["sellBatch"]=3,["sellEnabled"]=true,["sellFallback"]=222,["sellMin"]=111,["sellMode"]="market",["strategyEnabled"]=true,["strategyThreshold"]=71},[2]={["buyBatch"]=2,["buyCap"]=29,["buyEnabled"]=true,["buyMax"]=43,["enabled"]=false,["filterEnabled"]=true,["itemId"]=3372,["maxListed"]=20,["minQuantity"]=65,["minSellers"]=4,["sellBatch"]=1,["sellEnabled"]=false,["sellFallback"]=200,["sellMin"]=100,["sellMode"]="market",["strategyEnabled"]=false,["strategyThreshold"]=100}}},["counts"]={["3371"]={["bought"]=11,["cancelled"]=1,["sold"]=5},["3372"]={["bought"]=3,["sold"]=7}},["receiptEvicted"]=7,["receipts"]={[1]={["actionId"]="11",["at"]=990,["auctionId"]=0,["itemId"]=3371,["kind"]="buy",["price"]=100,["qty"]=2,["sourceSession"]="fixture-original",["status"]="confirmed",["total"]=200},[2]={["actionId"]="12",["at"]=995,["auctionId"]=88,["itemId"]=3372,["kind"]="sell",["price"]=43,["qty"]=3,["sourceSession"]="fixture-original",["status"]="confirmed",["total"]=0}},["reconciledSell"]={["actionId"]="8",["at"]=990,["createdAuctionId"]=88,["itemId"]=3372,["kind"]="sell",["price"]=43,["qty"]=3,["sourceSession"]="fixture-reconciled",["status"]="confirmed",["total"]=0,["verifiedAt"]=999},["run"]={["boughtBase"]={["3371"]=9,["3372"]=3},["buyCountBase"]=9,["id"]="1000:100:101126:run:3",["runningIntent"]=true,["spentBase"]=137,["startRequest"]="upgrade-start"},["runNumber"]=3,["scanCycle"]={["completed"]=false,["delay"]=184,["id"]=1,["nextDue"]=1184},["spent"]=163,["strategyPostCycle"]={["3371"]=1}}
'''


def legacy_snapshot(**changes):
    value = snapshot(**changes)
    value["telemetry"].update(OLD_CAPABILITIES)
    for key in ("auctionDurationVersion", "buyStagesVersion", "stopVersion", "autonomousRecoveryVersion"):
        value["telemetry"].pop(key, None)
    return desktop.parse_snapshot(json.dumps(value))


class CapabilityRecoveryTests(unittest.TestCase):
    def test_duration_rules_refuse_old_addon_before_config_start_or_resume(self):
        for hours in (8, 24):
            for operation in ("CONFIG", "START", "RESUME"):
                with self.subTest(hours=hours, operation=operation):
                    before = legacy_snapshot()
                    bridge = FakeBridge([before])
                    client = desktop.ProtocolClient(bridge)
                    with self.assertRaisesRegex(desktop.ValidationError, "完整停止"):
                        client.command(operation, desktop.Config(rules=(desktop.Rule(3371, sellDuration=hours),)),
                                       run_id=before["runId"])
                    self.assertEqual((bridge.commands, bridge.actions), ([], 0))
                    self.assertFalse(client.last_command["submitted"])

    def test_action_preparation_refuses_capability_loss_before_journal_or_input(self):
        for options in ({"sellDuration": 8}, {"sellDuration": 24},
                        {"sellDuration": 2, "buyStages": (desktop.BuyStage(10, 1, 2),)}):
            with self.subTest(options=options):
                run = driver()
                run.config = desktop.Config(rules=(desktop.Rule(3371, **options),))
                before = legacy_snapshot(running=True, phase="ready", pending="sell")
                bridge = FakeBridge([before])
                prepare = Mock()
                client = desktop.ProtocolClient(bridge, ledger=run.ledger,
                                                 action_ready=run._action_ready, on_prepare=prepare)
                with self.assertRaises(desktop.ValidationError):
                    client.step()
                self.assertEqual((bridge.commands, bridge.actions), ([], 0))
                self.assertIsNone(run.ledger.state["pending"])
                prepare.assert_not_called()

    def test_recovery_refuses_old_addon_whether_still_running_or_stopped(self):
        for hours in (8, 24):
            for running in (False, True):
                with self.subTest(hours=hours, running=running):
                    run = driver()
                    run.config = desktop.Config(rules=(desktop.Rule(3371, sellDuration=hours),))
                    before = legacy_snapshot(running=running)
                    run._run_id, run._starting = before["runId"], None
                    with self.assertRaisesRegex(desktop.ValidationError, "8/24"):
                        run._recover_state(before)
                    run.client.command.assert_not_called()
                    self.assertIsNone(run.ledger.state["pending"])

    def test_explicit_two_hour_single_stage_keeps_old_wire_but_requires_new_automation(self):
        rule = desktop.Rule(3371, buyMax=43, buyBatch=2, buyCap=29, sellMin=111, sellFallback=222,
                            sellBatch=3, maxListed=17, strategyEnabled=True, sellDuration=2)
        self.assertEqual(rule.wire(), OLD_WIRE)
        before = legacy_snapshot(running=True)
        self.assertEqual(before["telemetry"]["uiVersion"], "0.6.4")
        for key in ("stopVersion", "autonomousRecoveryVersion"):
            self.assertEqual(before["telemetry"][key], 0)
        for operation in ("CONFIG", "START", "RESUME"):
            with self.subTest(operation=operation):
                bridge = FakeBridge([before])
                client = desktop.ProtocolClient(bridge)
                with self.assertRaisesRegex(desktop.ValidationError, "完整停止"):
                    client.command(operation, desktop.Config(rules=(rule,)), run_id=before["runId"])
                self.assertEqual((bridge.commands, bridge.actions), ([], 0))
                self.assertFalse(client.last_command["submitted"])

    def test_start_and_resume_recheck_capabilities_in_the_command_snapshot(self):
        for operation in ("START", "RESUME"):
            with self.subTest(operation=operation):
                run = driver()
                run.config = desktop.Config(rules=(desktop.Rule(3371, sellDuration=24),))
                before = snapshot(running=False)
                bridge = FakeBridge([legacy_snapshot(running=False)])
                run.client = desktop.ProtocolClient(bridge, ledger=run.ledger)
                run._run_id = before["runId"]
                run._starting = {"request": "compat-start", "submitted": False} if operation == "START" else None
                with self.assertRaisesRegex(desktop.ValidationError, "完整停止"):
                    run._recover_state(before)
                self.assertEqual((bridge.commands, bridge.actions), ([], 0))
                self.assertIsNone(run.ledger.state["pending"])

    def test_cli_step_enforces_current_configuration_before_preparing_or_sending(self):
        config = desktop.Config(game_exe="C:/fixture/Wow.exe", rules=(desktop.Rule(3371, sellDuration=24),))
        bridge = FakeBridge([legacy_snapshot(running=True, phase="ready", pending="sell")])
        bridge.wait_ready, bridge.close = Mock(), Mock()
        journal, ledger = Mock(), MemoryLedger()
        with patch('wow_auction.desktop.load_config', return_value=config), patch('wow_auction.desktop.ControllerLock'), \
                patch('wow_auction.desktop.resolve_game_exe', return_value=config.game_exe), \
                patch('wow_auction.desktop.Ledger', return_value=ledger), patch('wow_auction.desktop.Journal', return_value=journal), \
                patch('wow_auction.desktop.WindowsBridge', return_value=bridge), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(desktop.main(["--step"]), 1)
        self.assertIn("完整停止", output.getvalue())
        self.assertEqual((bridge.commands, bridge.actions), ([], 0))
        self.assertIsNone(ledger.state["pending"])
        journal.accounting.prepare.assert_not_called()
        journal.close.assert_called_once_with()
        bridge.close.assert_called_once_with()


@unittest.skipUnless(base.DLL.is_file(), "Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
class Saved064CompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        trade.TradeLuaTests.setUpClass()
        cls.lua = trade.TradeLuaTests.lua

    def test_old_wire_and_saved_counts_pending_receipts_survive_upgrade(self):
        for kind in (None, "buy", "sell", "cancel"):
            with self.subTest(pending=kind):
                state = self.lua.luaL_newstate()
                self.assertTrue(state)
                try:
                    self.lua.luaL_openlibs(state)
                    pending = "" if kind is None else """
WoWAuctionAssistDB.transaction={sourceSession="fixture-pending",actionId="77",kind="KIND",
    itemId=3371,qty=2,price=100,total=200,at=999,createdAuctionId=88,baseline={["88"]=5}}
""".replace("KIND", kind)
                    body = SERIALIZE + r'''
WoWAuctionAssistDB.config.jump_interval=37
WoWAuctionAssistDB.config.jump_interval_max=83
WoWAuctionAssistDB.config.jump_enabled=true
local expected=assert(loadstring("return "..saveValue(WoWAuctionAssistDB)))()
for _,r in ipairs(expected.config.rules) do r.sellDuration=24 end
expected.config.interval, expected.config.interval_max = nil, nil
''' + CLOCK + RELOAD + r'''
assert(not S.running and not S.send and not S.op)
assert(DB.config.interval==nil and DB.config.interval_max==nil)
assert(DB.config.jump_interval==37 and DB.config.jump_interval_max==83 and DB.config.jump_enabled==true)
assert(saveValue(DB.config.rules)==saveValue(expected.config.rules),"changed original rule values")
for _,field in ipairs({"config","counts","spent","buyCount","receipts","receiptEvicted",
                      "reconciledSell","run","runNumber","scanCycle","strategyPostCycle"}) do
    assert(saveValue(DB[field])==saveValue(expected[field]),"changed "..field)
end
assert(snapshot().runSpent==26 and snapshot().runBuyCount==2 and #DB.receipts==2)
if expected.transaction then
    assert(not DB.transaction and not DB.unknown)
    assert(#DB.failureArchive==1)
    local archived=DB.failureArchive[1]
    assert(saveValue(archived.transaction)==saveValue(expected.transaction))
    assert(archived.status=="unconfirmed" and archived.actionId=="77")
    assert(archived.sourceSession=="fixture-pending" and archived.kind==expected.transaction.kind)
    if expected.transaction.kind=="sell" then
        assert(saveValue(DB.anomalies[1].transaction)==saveValue(expected.transaction))
        assert(DB.anomalies[1].status=="pending" and DB.anomalies[1].actionId=="77")
        assert(DB.anomalies[1].sourceSession=="fixture-pending")
    else
        assert(not DB.unconfirmedSell)
    end
else
    assert(not DB.transaction and not DB.unknown)
    assert(not DB.failureArchive or #DB.failureArchive==0)
end
assert(clock.queries==0 and clock.posts==0)
''' + '\nlocal config=assert(parseConfig(split("WAA1|old|CONFIG|150|54321|' + OLD_WIRE + '|210", "|")))\nassert(config.rules[1].sellDuration==2)'
                    chunk = base.PRELUDE + OLD_SAVED_VARS + pending + base.MarketLuaTests.source + base.FIXTURE + body
                    status = self.lua.luaL_loadstring(state, chunk.encode("utf-8"))
                    if not status:
                        status = self.lua.lua_pcall(state, 0, 0, 0)
                    error = self.lua.lua_tolstring(state, -1, None)
                    self.assertFalse(status, error.decode("utf-8", "replace") if error else "Lua failed")
                finally:
                    self.lua.lua_close(state)


if __name__ == "__main__":
    unittest.main()
