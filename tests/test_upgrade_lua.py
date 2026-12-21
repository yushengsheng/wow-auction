"""Public v0.6.0 addon -> current addon, using separate real Lua states.

Only synthetic SavedVariables are serialized in memory. No game files, accounts,
desktop configuration, or game API calls are accessed.
"""
from functools import lru_cache
from pathlib import Path
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import tests.test_market_lua as base
from tests.test_random_recovery_lua import CLOCK, RELOAD


REPOSITORY = Path(__file__).resolve().parents[1]
HISTORICAL_TAG = "v0.6.0"


@lru_cache(maxsize=2)
def historical_addon_file(filename):
    if filename not in {"WoWAuctionAssist.lua", "WoWAuctionAssist.toc"}:
        raise ValueError("Only the two historical addon source files are allowed")
    try:
        tag = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "refs/tags/" + HISTORICAL_TAG],
                             cwd=REPOSITORY, capture_output=True, timeout=10, check=False)
    except FileNotFoundError as exc:
        raise unittest.SkipTest("Historical Git tag v0.6.0 unavailable: git is not installed") from exc
    if tag.returncode == 1:
        raise unittest.SkipTest("Historical Git tag v0.6.0 unavailable; fetch tags to run upgrade coverage")
    if tag.returncode:
        raise RuntimeError("Historical addon Git lookup failed (exit " + str(tag.returncode) + "); upgrade coverage was not run")
    result = subprocess.run(["git", "show", HISTORICAL_TAG + ":addon/WoWAuctionAssist/" + filename],
                            cwd=REPOSITORY, capture_output=True, timeout=10, check=False)
    if result.returncode or not result.stdout:
        raise RuntimeError("The public v0.6.0 tag does not contain the expected addon source")
    return result.stdout


class HistoricalSourceTests(unittest.TestCase):
    def test_missing_tag_is_an_explicit_skip(self):
        with patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=1)):
            with self.assertRaisesRegex(unittest.SkipTest, "fetch tags"):
                historical_addon_file.__wrapped__("WoWAuctionAssist.lua")

    def test_git_execution_failure_is_not_reported_as_a_missing_tag(self):
        with patch.object(subprocess, "run", return_value=SimpleNamespace(returncode=128)):
            with self.assertRaisesRegex(RuntimeError, "Git lookup failed"):
                historical_addon_file.__wrapped__("WoWAuctionAssist.lua")


SERIALIZE = r'''
local function saveValue(value, active)
    local kind = type(value)
    if kind == "nil" then return "nil" end
    if kind == "boolean" or kind == "number" then return tostring(value) end
    if kind == "string" then return string.format("%q", value) end
    assert(kind == "table", "synthetic SavedVariables must contain only data")
    active = active or {}
    assert(not active[value], "synthetic SavedVariables must not contain cycles")
    active[value] = true
    local fields = {}
    for key, child in pairs(value) do
        fields[#fields + 1] = "[" .. saveValue(key, active) .. "]=" .. saveValue(child, active)
    end
    active[value] = nil
    table.sort(fields)
    return "{" .. table.concat(fields, ",") .. "}"
end
'''

SAVE_DB = r'''
return "WoWAuctionAssistDB=" .. saveValue(DB) .. "\nUpgradeExpected=" .. saveValue(DB) .. "\n"
'''

OLD_STATE = CLOCK + r'''
assert(snapshot().telemetry.uiVersion == "0.6.0")
DB.config = {interval=150, interval_max=210, jump_interval=37, jump_interval_max=83, jump_enabled=true,
budget=54321, rules={
    rule({itemId=3371, enabled=true, buyEnabled=false, sellEnabled=true,
          sellMin=111, sellFallback=222, sellBatch=3, maxListed=17,
          strategyEnabled=true, strategyThreshold=71, filterEnabled=false}),
    rule({itemId=3372, enabled=false, buyEnabled=true, sellEnabled=false,
          buyMax=43, buyBatch=2, buyCap=29, minSellers=4, minQuantity=65})
}}
DB.spent, DB.buyCount = 137, 9
DB.counts = {["3371"]={bought=9,sold=5,cancelled=1}, ["3372"]={bought=3,sold=7}}
DB.receipts = {
    {sourceSession="fixture-original",actionId="11",kind="buy",itemId=3371,
     qty=2,total=200,price=100,at=990,auctionId=0,status="confirmed"},
    {sourceSession="fixture-original",actionId="12",kind="sell",itemId=3372,
     qty=3,total=0,price=43,at=995,auctionId=88,status="confirmed"}
}
DB.receiptEvicted = 7
DB.reconciledSell = {sourceSession="fixture-reconciled",actionId="8",kind="sell",
    itemId=3372,qty=3,total=0,price=43,at=990,createdAuctionId=88,verifiedAt=999,status="confirmed"}
DB.runNumber = 2
beginRun("upgrade-start")
DB.spent, DB.buyCount, DB.counts["3371"].bought = 163, 11, 11
local cycle = ensureScanCycle(false)
DB.strategyPostCycle = {["3371"]=cycle.id}
'''

NEW_STATE = CLOCK + RELOAD + SERIALIZE + r'''
assert(not S.running and not S.send and not S.op)
local value = snapshot()
assert(value.telemetry.uiVersion == UI_VERSION)
assert(value.telemetry.tradeSafetyVersion == 1)
local expectedConfig=assert(loadstring("return "..saveValue(UpgradeExpected.config)))()
expectedConfig.interval, expectedConfig.interval_max = nil, nil
assert(saveValue(DB.config)==saveValue(expectedConfig),"upgrade changed config beyond retired trade interval")
assert(DB.config.interval==nil and DB.config.interval_max==nil)
assert(DB.config.jump_interval==37 and DB.config.jump_interval_max==83 and DB.config.jump_enabled==true)
assert(saveValue(DB.config.rules)==saveValue(UpgradeExpected.config.rules),"upgrade changed original rule values")
for _, field in ipairs({"counts","spent","buyCount","receipts","receiptEvicted",
                        "reconciledSell","run","runNumber","scanCycle","strategyPostCycle"}) do
    assert(saveValue(DB[field]) == saveValue(UpgradeExpected[field]), "upgrade changed " .. field)
end
assert(value.runSpent == 26 and value.runBuyCount == 2)
assert(#value.receipts == 2 and value.receiptEvicted == 7)
assert(value.receipts[1].actionId == "11" and value.receipts[2].actionId == "12")
assert(value.reconciledSell.sourceSession == "fixture-reconciled")
assert(clock.queries == 0 and clock.posts == 0)
local tradeCalls = 0
for _, name in ipairs({"PostCommodity","PostItem","StartCommoditiesPurchase",
                       "ConfirmCommoditiesPurchase","CancelAuction"}) do
    AH[name] = function() tradeCalls = tradeCalls + 1 end
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
class UpgradeLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.legacy_source = historical_addon_file("WoWAuctionAssist.lua").decode("utf-8-sig")
        base.MarketLuaTests.setUpClass()
        cls.lua = base.MarketLuaTests.lua
        cls.current_source = base.MarketLuaTests.source

    def evaluate_and_save(self, source, before, after):
        state = self.lua.luaL_newstate()
        self.assertTrue(state, "Lua state allocation failed")
        try:
            self.lua.luaL_openlibs(state)
            frames = base.FRAME_ADAPTER if source == self.current_source else ""
            chunk = base.PRELUDE + before + source + base.FIXTURE + frames + after
            result = self.lua.luaL_loadstring(state, chunk.encode("utf-8"))
            if result == 0:
                result = self.lua.lua_pcall(state, 0, 1, 0)
            if result:
                error = self.lua.lua_tolstring(state, -1, None)
                self.fail(error.decode("utf-8", "replace") if error else "Lua execution failed")
            saved = self.lua.lua_tolstring(state, -1, None)
            self.assertTrue(saved, "Synthetic SavedVariables serialization failed")
            return saved.decode("utf-8")
        finally:
            self.lua.lua_close(state)

    def check_upgrade(self, before="", after="", reloads=1):
        saved = self.evaluate_and_save(self.legacy_source, "", OLD_STATE + before + SERIALIZE + SAVE_DB)
        for _ in range(reloads):
            saved = self.evaluate_and_save(self.current_source, saved, NEW_STATE + after + SAVE_DB)

    def test_upgrade_preserves_rules_allowances_counts_and_receipts(self):
        self.check_upgrade(after=r'''
assert(DB.config.rules[1].buyEnabled == false and DB.config.rules[1].strategyThreshold == 71)
assert(DB.config.rules[2].enabled == false and DB.config.rules[2].buyMax == 43)
assert(not DB.transaction and not DB.unknown and tradeCalls == 0)
''')

    def test_repeated_reload_never_duplicates_receipts_or_resets_allowance(self):
        self.check_upgrade(after=r'''
assert(DB.receiptEvicted == 7 and #DB.receipts == 2 and DB.runNumber == 3)
assert(DB.spent == 163 and DB.buyCount == 11 and tradeCalls == 0)
''', reloads=2)

    def test_prior_unknown_buy_sell_cancel_archives_without_replay(self):
        for kind in ("buy", "sell", "cancel"):
            before = r'''
DB.transaction = {sourceSession="fixture-pending",actionId="77",kind="KIND",itemId=3371,
    qty=2,price=100,total=TOTAL,at=999,createdAuctionId=88,baseline={["88"]=5}}
DB.unknown = true
'''.replace("KIND", kind).replace("TOTAL", "200" if kind == "buy" else "0")
            with self.subTest(kind=kind):
                self.check_upgrade(before=before, after=r'''
assert(not DB.unknown and not DB.transaction)
assert(saveValue(DB.failureArchive[1].transaction) == saveValue(UpgradeExpected.transaction))
assert(#DB.anomalies==1 and DB.anomalies[1].sourceSession=="fixture-pending")
assert(DB.anomalies[1].kind==UpgradeExpected.transaction.kind and DB.anomalies[1].status=="pending")
S.ah = true
local originalRun = DB.run
command("WAA1|upgrade-resume|RESUME|" .. DB.run.id,true,true)
executeAction(); tick()
assert(S.running and not DB.unknown and not DB.transaction and DB.run==originalRun)
assert(clock.queries <= 1)
assert(tradeCalls == 0 and DB.spent == 163 and DB.buyCount == 11 and #DB.receipts == 2)
assert(saveValue(DB.counts) == saveValue(UpgradeExpected.counts))
''')

    def test_submitted_transaction_becomes_unknown_without_losing_evidence(self):
        self.check_upgrade(before=r'''
DB.transaction = {sourceSession="fixture-submitted",actionId="78",kind="sell",itemId=3372,
    qty=3,price=43,total=0,at=999,createdAuctionId=89,baseline={["88"]=5}}
DB.unknown = nil
''', after=r'''
assert(UpgradeExpected.unknown == nil and not DB.unknown and not DB.transaction)
assert(saveValue(DB.failureArchive[1].transaction) == saveValue(UpgradeExpected.transaction))
local abnormal=snapshot().anomalies[1]
assert(abnormal.sourceSession=="fixture-submitted" and abnormal.actionId=="78" and abnormal.status=="pending")
assert(abnormal.itemId==3372 and abnormal.qty==3 and abnormal.price==43 and tradeCalls==0)
assert(DB.spent == 163 and DB.buyCount == 11 and #DB.receipts == 2)
assert(saveValue(DB.counts) == saveValue(UpgradeExpected.counts))
''')

    def test_clean_prior_run_can_resume_without_new_allowance_or_duplicate_trade(self):
        self.check_upgrade(after=r'''
S.ah = true
local previousRun = DB.run
command("WAA1|upgrade-resume|RESUME|" .. DB.run.id,true,true)
assert(S.running and DB.run == previousRun and DB.runNumber == 3)
assert(runSpent() == 26 and runBought(3371) == 2 and DB.buyCount == 11)
command("WAA1|upgrade-start|START",true,true)
assert(DB.run == previousRun and runSpent() == 26 and DB.runNumber == 3)
assert(tradeCalls == 0 and #DB.receipts == 2)
''')


if __name__ == "__main__":
    unittest.main()
