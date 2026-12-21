"""Execute the real addon in a fresh Lua 5.1 state with inert WoW API stubs.

Uses an existing Lua DLL (WAA_LUA_DLL, or OBS's installed lua51.dll). No game
process access, game commands, network, UI, SavedVariables or files are created.
"""
import ctypes
import os
from pathlib import Path
import unittest


SOURCE = Path(__file__).parents[1] / "addon" / "WoWAuctionAssist" / "WoWAuctionAssist.lua"
DLL = Path(os.environ.get("WAA_LUA_DLL", str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "obs-studio/bin/64bit/lua51.dll")))

def core_addon_source(source=SOURCE):
    # Other modules supply their own stubs in isolated fixtures. Market is mandatory.
    toc = source.with_suffix(".toc").read_text(encoding="utf-8-sig").splitlines()
    assert toc.index("AuctionMarket.lua") < toc.index(source.name)
    module = source.with_name("AuctionMarket.lua").read_text(encoding="utf-8-sig")
    return "do\n" + module + "\nend\n" + source.read_text(encoding="utf-8-sig")


PRELUDE = r'''
C_AuctionHouse = {}
GetServerTime = function() return 1000 end
GetTimePreciseSec = function() return 100 end
GetTime = function() return 100 end
GetMoney = function() return 1000000 end
CreateFrame = function() return { RegisterEvent = function() end, SetScript = function() end } end
'''

MARKET_STATE_FIXTURE = r'''
local function marketFixtureState()
    local name, state = debug.getupvalue(Market.active, 1)
    assert(name == "state")
    return state
end
'''


FIXTURE = r'''
DB = {config = {budget = 100000, interval = 180, rules = {}}, counts = {}, spent = 0, buyCount = 0}
S.ah, S.running, S.generation = true, true, 1
local function rule(overrides)
    local value = migrateRule({itemId = 3371, buyMax = 0, buyBatch = 1, buyCap = 100,
        sellMin = 100, sellFallback = 200, sellBatch = 1, maxListed = 20, sellMode = "market", buyEnabled = true, sellEnabled = true,
        sellDuration = 2}) -- Existing trade fixtures retain their original API-duration-1 baseline.
    for key, val in pairs(overrides or {}) do value[key] = val end
    return value
end
local function row(price, quantity, sellers, owners, own)
    return {unitPrice = price, quantity = quantity, totalNumberOfOwners = sellers,
        owners = owners or {}, numOwnerItems = own or 0}
end
local function market(rows, r)
    r = r or rule()
    local it = item(3371)
    invalidateMarket(it, false)
    it.kind = "commodity"
    local levels, available, malformed, ownRowRank, marketRows = collectMarket(rows, true)
    it.levels, it.available, it.complete = levels, available, not malformed
    it.marketRows, it.at = marketRows, 1000
    applyMarket(r, it, levels, malformed, #rows == 0, ownRowRank)
    S.refreshNeeded[3371] = nil
    return it, r
end
local function owned(rows)
    C_Container = C_Container or {GetContainerNumSlots = function() return 0 end}
    AH.HasFullOwnedAuctionResults = function() return true end
    AH.GetNumOwnedAuctions = function() return #rows end
    AH.GetOwnedAuctionInfo = function(index) return rows[index] end
end
local function stock(quantity)
    C_Container = {
        GetContainerNumSlots=function(bag) return bag == 0 and #DB.config.rules or 0 end,
        GetContainerItemInfo=function(_, slot)
            local r = DB.config.rules[slot]
            return r and {itemID=r.itemId, stackCount=quantity, isLocked=false, isBound=false}
        end
    }
    ItemLocation = {CreateFromBagAndSlot=function(_, bag, slot) return {bag=bag, slot=slot} end}
    AH.IsSellItemValid = function() return true end
end
local function ownRow(id, price, quantity, itemId)
    return {auctionID=id, itemKey={itemID=itemId or 3371}, quantity=quantity, buyoutAmount=price, status=0}
end
local function pendingSell(overrides)
    local tx = {sourceSession="original-session", actionId="3", kind="sell", itemId=3372,
        qty=5, price=43, total=0, at=1000, createdAuctionId=123, baseline={["99"]=20}}
    for key, value in pairs(overrides or {}) do tx[key] = value end
    DB.transaction, DB.spent, DB.buyCount = tx, 107, 7
    DB.config.rules = {rule({itemId=3372, sellEnabled=false})}
    return tx
end
local function verificationClock()
    local state = {now=100, queries=0, posts=0}
    GetTime = function() return state.now end
    IsFalling = function() return false end
    Enum = {AuctionHouseSortOrder={Name=0}}
    AH.QueryOwnedAuctions = function() state.queries = state.queries + 1 end
    AH.PostCommodity = function() state.posts = state.posts + 1 end
    return state
end
local function strategyFixture(rows, ownRows, overrides)
    local r = rule({strategyEnabled=true, strategyThreshold=100, filterEnabled=false,
        buyEnabled=false, sellBatch=10, maxListed=100})
    for key, value in pairs(overrides or {}) do r[key] = value end
    S.pending, S.op, S.send, S.intervalUntil, S.scanActive = nil, nil, nil, nil, false
    S.running, S.stopMode, S.automationStopped, S.itemBought, S.itemSold = true, nil, false, false, false
    S.refreshNeeded, S.scanRules, S.scanIndex = {}, {r}, 1
    DB.config.rules = {r}
    S.currentItem = r.itemId
    owned(ownRows)
    assert(refreshOwnedCache())
    stock(200)
    local it = market(rows, r)
    updateBags()
    return it, r
end
local function armSell()
    assert(S.pending and S.pending.kind == "sell")
    local id = S.pending.actionId
    S.armedActions[id], S.armed, S.armedUntil, S.armedSession = true, id, 105, S.session
    return id
end
local function postStub()
    local posted = {count=0}
    Enum = {ItemCommodityStatus={Commodity=1}, AuctionHouseSortOrder={Name=0}}
    AH.GetItemCommodityStatus = function() return 1 end
    AH.CalculateCommodityDeposit = function() return 0 end
    AH.PostCommodity = function(_, _, quantity, price) posted.count, posted.qty, posted.price = posted.count+1, quantity, price end
    return posted
end
local function closeBeforeArm()
    strategyFixture({row(10, 101, 1), row(10, 1, 1, {"player"}, 1)}, {ownRow(1, 10, 1)})
    local posted = postStub()
    planAction()
    local id = S.pending.actionId
    S.challenge, S.ack = string.rep("a", 32), "beforeclose"
    S.lastResult = {actionId="0", status="confirmed"}
    setAuctionHouseVisible(false)
    return id, posted
end
local function lateArm(id, request)
    command("WAA1|" .. (request or "latearm") .. "|ARM|" .. id .. "|" .. S.session .. "|" .. S.challenge, true, true)
end
'''


FRAME_ADAPTER = r'''
-- Legacy fixtures call tick() to advance a simulated game frame. The actual
-- production ticker never sends reads: the frame delivers deferred callbacks.
if WAA_TEST_FRAME and C_Timer == WAA_TEST_FRAME.timer then C_Timer = nil end
WAA_TEST_FRAME = { callbacks = {}, ready = nil, readyFunction = nil }
WAA_TEST_FRAME.timer = { After = function(delay, callback)
    WAA_TEST_FRAME.callbacks[#WAA_TEST_FRAME.callbacks + 1] = { at = monotime() + delay, callback = callback }
end }
if not C_Timer then C_Timer = WAA_TEST_FRAME.timer end
WAA_TEST_FRAME.productionTick = tick
tick = function()
    if C_Timer == WAA_TEST_FRAME.timer then
        local fn, ready = AH.IsThrottledMessageSystemReady, true
        if type(fn) == "function" then
            local ok, value = pcall(fn)
            ready = ok and value == true
        end
        local previous = WAA_TEST_FRAME.readyFunction == fn and WAA_TEST_FRAME.ready or nil
        WAA_TEST_FRAME.readyFunction, WAA_TEST_FRAME.ready = fn, ready
        if ready and previous ~= true then onEvent("AUCTION_HOUSE_THROTTLED_SYSTEM_READY") end
        local batch = WAA_TEST_FRAME.callbacks
        WAA_TEST_FRAME.callbacks = {}
        for _, entry in ipairs(batch) do
            if entry.at <= monotime() then entry.callback()
            else WAA_TEST_FRAME.callbacks[#WAA_TEST_FRAME.callbacks + 1] = entry end
        end
    end
    WAA_TEST_FRAME.productionTick()
end
'''


@unittest.skipUnless(DLL.is_file(), "Existing Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
class MarketLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lua = ctypes.CDLL(str(DLL))
        cls.lua.luaL_newstate.restype = ctypes.c_void_p
        cls.lua.luaL_openlibs.argtypes = [ctypes.c_void_p]
        cls.lua.luaL_loadstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        cls.lua.luaL_loadstring.restype = ctypes.c_int
        cls.lua.lua_pcall.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        cls.lua.lua_pcall.restype = ctypes.c_int
        cls.lua.lua_tolstring.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_size_t)]
        cls.lua.lua_tolstring.restype = ctypes.c_char_p
        cls.lua.lua_close.argtypes = [ctypes.c_void_p]
        cls.source = core_addon_source()

    def check_lua(self, body):
        state = self.lua.luaL_newstate()
        self.assertTrue(state, "Lua allocation failed")
        try:
            self.lua.luaL_openlibs(state)
            chunk = (PRELUDE + self.source + FIXTURE + FRAME_ADAPTER + body).encode("utf-8")
            result = self.lua.luaL_loadstring(state, chunk)
            if result == 0:
                result = self.lua.lua_pcall(state, 0, 0, 0)
            if result:
                error = self.lua.lua_tolstring(state, -1, None)
                self.fail(error.decode("utf-8", "replace") if error else f"Lua error {result}")
        finally:
            self.lua.lua_close(state)

    def check_serial(self, body):
        from tests.test_serial_trade_lua import FIXTURE
        self.check_lua(FIXTURE + body)

    def test_strategy_rule_wire_defaults_and_boundaries(self):
        self.check_lua('''
local base = "3371,0,0,10,0,0,10,100,0,0,1,0,1,0,2,50,1"
for _, suffix in ipairs({",1,0", ",1,100000000", ",0,100"}) do
    local r = assert(parseConfig({"WAA1", "cfg", "CONFIG", "180", "1000", base .. suffix})).rules[1]
    assert(r.strategyEnabled == (suffix:sub(2,2) == "1") and r.strategyThreshold == tonumber(suffix:sub(4)))
end
for _, suffix in ipairs({",1", ",2,100", ",1,-1", ",1,100000001", ",1,1.5", ",1,100,0"}) do
    assert(not parseConfig({"WAA1", "cfg", "CONFIG", "180", "1000", base .. suffix}))
end
for _, wire in ipairs({base, "3371,0,0,10,0,0,10,100,0,0"}) do
    local r = assert(parseConfig({"WAA1", "cfg", "CONFIG", "180", "1000", wire})).rules[1]
    assert(not r.strategyEnabled and r.strategyThreshold == 100)
end
''')

    def test_strategy_follows_any_same_price_predecessor_even_one_item(self):
        self.check_lua('''
for _, ahead in ipairs({1, 99, 100, 101}) do
    local it = strategyFixture({row(10, ahead, 1), row(10, 1, 1, {"player"}, 1), row(10, 999, 1)}, {ownRow(1, 10, 1)})
    planAction()
    assert(it.aheadQuantityKnown and it.aheadQuantity == ahead and it.strategyReferencePrice == 10)
    assert(it.strategyState == "append_batch")
    assert(S.pending ~= nil)
end
''')

    def test_strategy_market_list_rows_exclude_behind_and_higher_owned_price(self):
        self.check_lua('''
local it = strategyFixture({row(13, 13, 1, {"player"}, 13), row(13, 971, 1)}, {ownRow(1, 13, 13)})
planAction()
assert(it.aheadQuantityKnown and it.aheadQuantity == 0 and it.strategyState == "wait_sellout" and not S.pending)
it = strategyFixture({row(56, 50, 1), row(56, 18, 1, {"player"}, 18), row(56, 7, 1), row(57, 9, 1, {"player"}, 9)}, {ownRow(1, 56, 18), ownRow(2, 57, 9)})
planAction()
assert(it.aheadQuantity == 50 and it.strategyReferencePrice == 56 and S.pending)
it = strategyFixture({row(56, 28, 1), row(56, 18, 1, {"player"}, 18), row(56, 7, 1), row(57, 9, 1, {"player"}, 9), row(57, 91, 1)}, {ownRow(1, 56, 18), ownRow(2, 57, 9)}, {strategyThreshold=28})
planAction()
assert(it.aheadQuantity == 28 and it.strategyState == "append_batch" and S.pending)
it = strategyFixture({row(13, 920, 1), row(14, 1, 1, {"player"}, 1), row(14, 652, 1)}, {ownRow(1, 14, 1)})
planAction()
assert(it.aheadQuantity == 920 and it.strategyReferencePrice == 14 and S.pending.qty == 10)
''')

    def test_strategy_first_batch_then_waits_after_partial_sale(self):
        self.check_lua('''
local it, r = strategyFixture({row(10, 900, 3)}, {})
planAction()
assert(S.pending.qty == 10 and it.strategyState == "first_batch" and it.aheadQuantityKnown)
owned({ownRow(7, 10, 1)})
assert(refreshOwnedCache())
market({row(10, 1, 1, {"player"}, 1), row(10, 900, 3)}, r)
clearPending(); S.intervalUntil=nil; planAction()
assert(not S.pending and it.strategyState == "wait_sellout")
owned({})
assert(refreshOwnedCache())
market({row(10, 900, 3)}, r)
clearPending(); S.intervalUntil=nil; planAction()
assert(S.pending.qty == 10 and it.strategyState == "first_batch")
''')

    def test_strategy_uses_all_rows_beyond_telemetry_twenty_levels(self):
        self.check_lua('''
local rows = {}
for i=1,25 do rows[#rows+1] = row(i, 5, 1) end
rows[#rows+1] = row(26, 2, 1, {"player"}, 2)
local it = strategyFixture(rows, {ownRow(1, 26, 2)})
planAction()
local value = snapshot().items[1]
assert(it.aheadQuantity == 125 and S.pending and it.strategyState == "follow_lower")
assert(value.priceLevelsTruncated and #value.priceLevels == 20 and value.aheadQuantity == 125)
''')

    def test_strategy_unknown_ownership_and_mismatches_never_mean_zero(self):
        self.check_lua('''
local cases = {
    {{row(10, 5, 1)}, {ownRow(1, 10, 1)}},
    {{row(10, 1, 1, {"player"}, 1)}, {}},
    {{row(10, 2, 1, {"player"}, 2)}, {ownRow(1, 10, 1)}},
    {{row(10, 1, 1, {"player"}, 1)}, {ownRow(1, 11, 1)}},
    {{row(10, 50, 1, {}, 1)}, {ownRow(1, 10, 1)}},
    {{row(11, 5, 1), row(10, 1, 1, {"player"}, 1)}, {ownRow(1, 10, 1)}},
    {{{unitPrice=10, quantity=50, totalNumberOfOwners=1}}, {}},
    {{row(10, 50, 1, {"player"}, 0)}, {}},
}
for _, case in ipairs(cases) do
    local it = strategyFixture(case[1], case[2])
    planAction()
    assert(not S.pending and not it.aheadQuantityKnown and it.strategyState == "unknown")
end
''')

    def test_strategy_rejects_incomplete_or_stale_market_and_owned(self):
        self.check_lua('''
for _, kind in ipairs({"market_partial", "owned_partial", "market_stale", "owned_stale", "future"}) do
    local it = strategyFixture({row(10, 101, 1), row(10, 1, 1, {"player"}, 1)}, {ownRow(1, 10, 1)})
    if kind == "market_partial" then it.complete = false
    elseif kind == "owned_partial" then S.ownedComplete = false
    elseif kind == "market_stale" then it.at = 984
    elseif kind == "owned_stale" then S.ownedAt = 984
    else it.at = 1001 end
    planAction()
    assert(not S.pending and not it.aheadQuantityKnown and it.strategyState == "unknown")
end
''')

    def test_strategy_limit_constraints_and_legacy_off_behavior(self):
        self.check_lua('''
for _, overrides in ipairs({{sellEnabled=false}, {sellBatch=0}, {maxListed=1}, {sellMode="floor",sellMin=11}}) do
    local it = strategyFixture({row(10, 101, 1), row(10, 1, 1, {"player"}, 1)}, {ownRow(1, 10, 1)}, overrides)
    planAction()
    assert(not S.pending and it.strategyState == "limit")
end
local compatible = strategyFixture({row(10,101,1),row(10,1,1,{"player"},1)}, {ownRow(1,10,1)},
    {filterEnabled=true,minQuantity=1000,minSellers=1000})
planAction()
assert(S.pending and compatible.price==10 and compatible.strategyState=="append_batch")
local it = strategyFixture({row(10, 1, 1, {"player"}, 1)}, {ownRow(1, 10, 1)}, {strategyEnabled=false})
planAction()
assert(S.pending and it.strategyState == "disabled")
it = strategyFixture({row(10, 101, 1), row(10, 1, 1, {"player"}, 1)}, {ownRow(1, 10, 1)})
stock(0)
planAction()
assert(not S.pending and it.strategyState == "limit")
''')

    def test_strategy_stale_owned_requeries_and_missing_full_api_stays_unknown(self):
        self.check_lua('''
local it = strategyFixture({row(10, 101, 1), row(10, 1, 1, {"player"}, 1)}, {ownRow(1, 10, 1)})
S.ownedAt = 984
planAction()
assert(not S.pending and S.scanActive and S.send.kind == "owned" and S.currentItem==3371)
S.op, S.send, S.scanActive = nil, nil, false
AH.HasFullOwnedAuctionResults = nil
assert(refreshOwnedCache() and not S.ownedAt)
planAction()
assert(not S.pending and S.send.kind=="owned" and it.strategyState == "unknown")
''')

    def test_strategy_execute_rechecks_priority_and_limits_single_post(self):
        self.check_lua('''
local it, r = strategyFixture({row(10, 101, 1), row(10, 18, 1, {"player"}, 18)}, {ownRow(1, 10, 18)}, {maxListed=20})
local posted = postStub()
planAction()
assert(S.pending.qty == 2)
armSell()
market({row(10, 18, 1, {"player"}, 18), row(10, 101, 1)}, r)
executeAction()
assert(not S.pending and posted.count == 0 and not DB.transaction and it.strategyState == "wait_sellout")
market({row(10, 101, 1), row(10, 18, 1, {"player"}, 18)}, r)
S.intervalUntil=nil; planAction(); armSell(); executeAction(); executeAction()
assert(posted.count == 1 and posted.qty == 2 and DB.transaction.qty == 2)
assert(DB.spent == 0 and DB.buyCount == 0 and counter(3371).bought == 0)
''')

    def test_slow_multi_item_strategy_refresh_is_bounded_per_scan_cycle(self):
        self.check_serial(r'''
local clock=serial({rule({buyEnabled=false,sellEnabled=false,strategyEnabled=true}),rule({itemId=3372,buyEnabled=false,sellEnabled=false,strategyEnabled=true}),rule({itemId=3373,buyEnabled=false,sellEnabled=false,strategyEnabled=true})})
beginSerial(clock)
for index,id in ipairs({3371,3372,3373}) do
 assert(S.currentItem==id and S.phase=="interval" and item(id).complete)
 assert(#clock.searches==index)
 local before=#clock.searches
 for _=1,10 do planAction(); tick() end
 assert(#clock.searches==before and not S.send and not S.op)
 if index<3 then advance(clock) end
end
assert(not S.pending and clock.queries==1 and S.running)
''')

    def test_strategy_execute_rejects_changed_ownership_evidence(self):
        self.check_lua('''
local it = strategyFixture({row(10, 101, 1), row(10, 1, 1, {"player"}, 1)}, {ownRow(1, 10, 1)})
local posted = postStub()
planAction()
local id = armSell()
it.marketRows[2].own, it.marketRows[2].quantity = 0, 1
executeAction()
assert(posted.count == 0 and not S.pending and not DB.transaction and it.strategyState == "unknown")
assert(S.lastResult.actionId == id and S.lastResult.status == "not_sent")
''')

    def test_strategy_zero_threshold_and_truly_empty_fallback(self):
        self.check_lua('''
local it = strategyFixture({}, {}, {strategyThreshold=0})
planAction()
assert(S.pending and S.pending.price == 200 and it.strategyState == "first_batch")
it = strategyFixture({row(10, 1, 1, {"player"}, 1)}, {ownRow(1, 10, 1)}, {strategyThreshold=0})
planAction()
assert(not S.pending and it.aheadQuantity == 0 and it.strategyState == "wait_sellout")
it = strategyFixture({row(10, 1, 1), row(10, 1, 1, {"player"}, 1)}, {ownRow(1, 10, 1)}, {strategyThreshold=0})
planAction()
assert(S.pending and it.aheadQuantity == 1 and it.strategyState == "append_batch")
''')

    def test_strategy_edit_requires_pause_before_replacing_armed_intent(self):
        self.check_lua('''
local it = strategyFixture({row(10, 101, 1), row(10, 1, 1, {"player"}, 1)}, {ownRow(1, 10, 1)})
local posted = postStub()
DB.spent, DB.buyCount, counter(3371).bought = 17, 3, 3
planAction()
local id = armSell()
requestItemNames = function() end
command("WAA1|hot|CONFIG|180|1000|3371,0,0,10,0,0,10,100,0,0,1,0,1,0,2,50,0,1,101", false, true)
assert(S.generation==1 and S.pending.actionId==id and S.armed==id and S.configAck~="hot")
pause(true)
command("WAA1|saved|CONFIG|180|1000|3371,0,0,10,0,0,10,100,0,0,1,0,1,0,2,50,0,1,101",false,true)
executeAction()
assert(posted.count==0 and not DB.transaction and not S.pending and S.configAck=="saved")
assert(S.generation==2 and S.lastResult.actionId==id and S.lastResult.status=="not_sent")
assert(DB.spent == 17 and DB.buyCount == 3 and counter(3371).bought == 3)
assert(not S.running and DB.config.rules[1].strategyThreshold==101)
''')

    def test_auction_close_preserves_run_intent_and_reopens_with_fresh_scan(self):
        self.check_lua('''
local it = strategyFixture({row(10, 101, 1), row(10, 1, 1, {"player"}, 1)}, {ownRow(1, 10, 1)})
postStub()
planAction()
local id = armSell()
setAuctionHouseVisible(false)
assert(S.running and not S.ah and S.phase == "wait" and not S.pending and not S.ownedComplete)
assert(it.complete and it.at==1000 and S.lastResult.actionId == id and S.lastResult.status == "not_sent")
setAuctionHouseVisible(true)
assert(S.running and S.ah and S.scanActive and S.send.kind == "owned")
pause(); setAuctionHouseVisible(false)
command("WAA1|startclosed|START", false, true)
assert(S.running and S.phase == "wait" and not S.send)
setAuctionHouseVisible(true)
assert(S.running and S.send.kind == "owned")
''')

    def test_auction_close_during_submitted_buy_waits_then_archives_and_resumes(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})}); beginSerial(clock)
local tx=buy(clock)
setAuctionHouseVisible(false)
assert(S.running and not DB.unknown and DB.transaction==tx)
clock.now=tx.confirmUntil; tick()
assert(not DB.transaction and not DB.unknown and #DB.anomalies==1 and S.running)
setAuctionHouseVisible(true); reads(clock)
if not S.pending and S.intervalUntil then advance(clock) end
assert(S.running and S.pending and S.pending.itemId==3371 and #DB.anomalies==1)
''')

    def test_auction_close_before_arm_acknowledges_exact_cancelled_action(self):
        self.check_lua('''
local id, posted = closeBeforeArm()
assert(S.closedActionId == id and S.lastResult.status == "confirmed" and not S.armedActions[id])
lateArm(id)
assert(S.ack == "latearm" and S.error == "" and S.phase == "wait" and S.running)
assert(S.lastResult.actionId == id and S.lastResult.status == "not_sent")
assert(not S.armed and not S.pending and not S.op and not S.send and not DB.transaction and not DB.unknown)
executeAction()
lateArm(id)
lateArm(id, "latearmrepeat")
assert(S.ack == "latearmrepeat" and S.lastResult.actionId == id and S.lastResult.status == "not_sent" and posted.count == 0)
''')

    def test_auction_close_late_arm_checks_session_and_challenge(self):
        self.check_lua('''
local id = closeBeforeArm()
command("WAA1|wrongsession|ARM|" .. id .. "|wrong|" .. S.challenge, true, true)
assert(S.ack == "beforeclose" and S.error ~= "" and S.lastResult.status == "confirmed")
command("WAA1|wrongchallenge|ARM|" .. id .. "|" .. S.session .. "|" .. string.rep("b",32), true, true)
assert(S.ack == "beforeclose" and S.error ~= "" and S.lastResult.status == "confirmed")
lateArm(id)
assert(S.ack == "latearm" and S.lastResult.actionId == id and S.lastResult.status == "not_sent")
''')

    def test_auction_close_late_arm_rejects_unrelated_confirmed_and_arbitrary_ids(self):
        self.check_lua('''
local id = closeBeforeArm()
S.armedActions["0"] = true
for _, other in ipairs({"0", "999999", ""}) do
    lateArm(other)
    assert(S.ack == "beforeclose" and S.error ~= "" and S.lastResult.actionId == "0" and S.lastResult.status == "confirmed")
end
lateArm(id)
assert(S.ack == "latearm" and S.lastResult.actionId == id and S.lastResult.status == "not_sent")
''')

    def test_auction_close_late_arm_identity_expires_on_state_changes(self):
        self.check_lua('''
for _, change in ipairs({"reopen", "pause", "fail", "newpending", "config"}) do
    S.pending, S.op, S.send, S.scanActive, S.ah, S.running = nil, nil, nil, false, true, true
    S.fatalError,S.automationStopped=nil,false
    local id = closeBeforeArm()
    if change == "reopen" then
        setAuctionHouseVisible(true)
        assert(not S.closedActionId)
        setAuctionHouseVisible(false)
    elseif change == "pause" then
        pause()
        assert(not S.closedActionId)
        command("WAA1|restart_" .. change .. "|START", false, true)
    elseif change == "fail" then
        fail("test failure", false)
        assert(not S.closedActionId)
        command("WAA1|restart_" .. change .. "|START", false, true)
    elseif change == "newpending" then
        setPending({kind="sell", itemId=3371, qty=1, price=10, generation=1})
        assert(not S.closedActionId)
        clearPending()
    else
        requestItemNames = function() end
        pause(true)
        command("WAA1|config|CONFIG|180|1000|", false, true)
    end
    assert(not S.closedActionId and not S.pending and not S.op and not S.send and S.running==(change~="fail" and change~="config") and not S.ah)
    local previousAck = S.ack
    S.lastResult = {actionId="0", status="confirmed"}
    lateArm(id)
    assert(S.ack == previousAck and S.error ~= "" and S.lastResult.actionId == "0" and S.lastResult.status == "confirmed")
end
''')

    def test_auction_close_late_arm_never_settles_unknown_submitted_or_busy_state(self):
        self.check_lua('''
for _, state in ipairs({"unknown", "transaction", "pending", "op", "send", "scan", "stopped"}) do
    S.pending, S.op, S.send, S.scanActive, S.ah, S.running = nil, nil, nil, false, true, true
    DB.unknown, DB.transaction = nil, nil
    local id = closeBeforeArm()
    if state == "unknown" then DB.unknown = true
    elseif state == "transaction" then DB.transaction = {kind="sell", actionId=id}
    elseif state == "pending" then S.pending = {kind="sell", actionId="other"}
    elseif state == "op" then S.op = {kind="owned"}
    elseif state == "send" then S.send = {kind="owned"}
    elseif state == "scan" then S.scanActive = true
    else S.running = false end
    lateArm(id)
    assert(S.ack == "beforeclose" and S.error ~= "" and S.lastResult.actionId == "0" and S.lastResult.status == "confirmed")
    assert(not S.armed)
end
''')

    def test_auction_close_quote_keeps_existing_result_path_without_late_arm_identity(self):
        self.check_lua('''
local id = closeBeforeArm()
S.ah = true
S.armedActions[id] = true
S.op = {kind="quote", intent={actionId=id}}
setAuctionHouseVisible(false)
assert(not S.closedActionId and S.lastResult.actionId == id and S.lastResult.status == "not_sent")
lateArm(id)
assert(S.ack == "beforeclose" and S.error ~= "" and S.lastResult.status == "not_sent")
''')

    def test_legacy_thresholds_never_skip_best_ask(self):
        self.check_lua('''
local it = market({row(10, 100, 1), row(20, 49, 3), row(30, 50, 2)})
assert(it.price == 10 and it.rawPrice == 10 and it.priceStatus == "valid")
assert(it.filteredLevels == 0 and it.effectiveLevel == 1)
assert(it.priceSellers == 1 and it.priceQuantity == 100 and it.sellerCountKnown)
''')

    def test_small_best_ask_stays_real_price_and_never_uses_empty_fallback(self):
        self.check_lua('''
local it, r = market({row(10, 50, 1), row(20, 49, 3)})
assert(it.priceStatus == "valid" and it.price == 10 and it.filteredLevels == 0)
assert(sellPrice(r, it) == 10)
''')

    def test_unknown_seller_count_preserves_lowest_price(self):
        self.check_lua('''
local it, r = market({row(10, 100, nil), row(20, 100, 5)})
assert(it.priceStatus == "valid" and it.price == 10 and sellPrice(r, it) == 10 and not it.sellerCountKnown)
''')

    def test_real_empty_uses_fallback_and_floor(self):
        self.check_lua('''
local it, r = market({})
assert(it.complete and it.priceStatus == "empty" and sellPrice(r, it) == 200)
r.sellMode, r.sellMin = "floor", 201
assert(sellPrice(r, it) == nil)
''')

    def test_market_and_floor_modes(self):
        self.check_lua('''
local it, r = market({row(80, 100, 5)})
assert(sellPrice(r, it) == 80)
r.sellMode = "floor"
assert(sellPrice(r, it) == nil)
r.sellMin = 80
assert(sellPrice(r, it) == 80)
''')

    def test_filter_off_accepts_unknown_seller_count(self):
        self.check_lua('''
local it = market({row(10, 1, nil)}, rule({filterEnabled = false}))
assert(it.price == 10 and it.priceStatus == "valid" and not it.sellerCountKnown)
''')

    def test_same_price_exact_owner_union(self):
        self.check_lua('''
local it = market({row(10, 30, 2, {"A", "B"}), row(10, 30, 2, {"B", "C"})})
assert(it.price == 10 and it.priceQuantity == 60 and it.priceSellers == 3)
assert(it.priceSellersLowerBound == 3 and it.levels[1].sellersLowerBound == 3)
assert(#it.levels == 1 and it.levels[1].rowCount == 2 and it.levels[1].ownerSet == nil)
''')

    def test_same_price_truncated_owners_preserve_sufficient_lower_bound(self):
        self.check_lua('''
local it = market({row(10, 60, 17, {"A"}), row(10, 5, 1, {"player"}, 5), row(20, 99, 9)})
assert(it.priceStatus == "valid" and it.price == 10 and it.priceSellersLowerBound == 17)
assert(it.priceSellers == 0 and not it.sellerCountKnown)
assert(not it.levels[1].sellersKnown and it.ownPriceRank == 1 and it.ownRowRank == 2)
''')

    def test_incomplete_owner_lists_accept_one_seller_and_fifty_three_items(self):
        self.check_lua('''
local r = rule({minSellers=1,minQuantity=50})
local it = market({row(56,28,1),row(56,18,1),row(56,7,1)},r)
assert(it.complete and it.price == 56 and it.priceStatus == "valid" and it.priceQuantity == 53)
assert(it.priceSellers == 0 and not it.sellerCountKnown and it.priceSellersLowerBound == 1)
assert(it.levels[1].sellers == 0 and not it.levels[1].sellersKnown and it.levels[1].sellersLowerBound == 1)
DB.config.rules={r}; updateBags=function() end
local value = snapshot().items[1]
assert(value.priceSellers == 0 and not value.sellerCountKnown and value.priceSellersLowerBound == 1)
assert(value.priceLevels[1].sellers == 0 and not value.priceLevels[1].sellersKnown)
assert(value.priceLevels[1].sellersLowerBound == 1 and value.priceLevels[1].quantity == 53)
''')

    def test_unknown_exact_count_cannot_sum_rows_or_skip_a_possible_lowest(self):
        self.check_lua('''
local it,r = market({row(10,25,2),row(10,25,2),row(20,100,5)},rule({minSellers=3,minQuantity=50}))
assert(it.levels[1].sellersLowerBound == 2 and not it.levels[1].sellersKnown)
assert(it.priceStatus == "valid" and it.price == 10 and it.filteredLevels == 0 and sellPrice(r,it) == 10)
it = market({row(10,60,17,{"A"}),row(10,5,1),row(20,100,20)},rule({minSellers=18}))
assert(it.levels[1].sellersLowerBound == 17 and it.priceStatus == "valid" and it.price == 10)
''')

    def test_complete_row_owner_union_improves_only_the_proven_lower_bound(self):
        self.check_lua('''
local rows = {row(10,20,2,{"A","B"}),row(10,20,2,{"C","D"}),row(10,20,2,{"E"})}
local it = market(rows,rule({minSellers=4}))
assert(it.priceStatus == "valid" and it.price == 10 and it.priceSellersLowerBound == 4)
assert(not it.sellerCountKnown and it.priceSellers == 0 and it.levels[1].ownerSet == nil)
it = market(rows,rule({minSellers=5}))
assert(it.priceStatus == "valid" and it.price == 10 and it.levels[1].sellersLowerBound == 4)
''')

    def test_small_quantity_and_unknown_sellers_remain_best_ask_information(self):
        self.check_lua('''
for _, qty in ipairs({1,49}) do
    local it = market({row(10,qty,nil),row(20,50,2)})
    assert(it.price == 10 and it.priceStatus == "valid" and it.filteredLevels == 0 and it.effectiveLevel == 1)
end
local it = market({row(10,50,nil),row(20,50,2)})
assert(it.priceStatus == "valid" and it.price == 10 and it.filteredLevels == 0)
it = market({row(10,20,1),row(10,29,1)})
assert(it.priceStatus == "valid" and it.price == 10 and it.priceQuantity == 49 and it.filteredLevels == 0)
''')

    def test_invalid_official_counts_do_not_inflate_lower_bound(self):
        self.check_lua('''
for _, sellers in ipairs({0,-1,1.5,26,0/0,"25"}) do
    local it = market({row(10,25,sellers,{"A","B","C"}),row(10,25,1),row(20,100,5)})
    assert(it.levels[1].sellersLowerBound == 1 and not it.levels[1].sellersKnown)
    assert(it.price == 10 and it.priceStatus == "valid")
end
''')

    def test_market_invalidation_clears_seller_lower_bound(self):
        self.check_lua('''
local it = market({row(10,25,2),row(10,25,2)})
assert(it.priceSellersLowerBound == 2)
invalidateMarket(it,false)
assert(it.priceSellersLowerBound == 0 and it.priceSellers == 0 and not it.sellerCountKnown)
assert(it.price == 0 and #it.levels == 0)
''')

    def test_single_row_truncated_names_keeps_official_count(self):
        self.check_lua('''
local it = market({row(10, 60, 17, {"A"})})
assert(it.price == 10 and it.priceSellers == 17)
''')

    def test_malformed_rows_never_become_empty_or_valid(self):
        self.check_lua('''
for _, bad in ipairs({{}, row(0, 10, 1), row(10, -1, 1), row(10, 2, 1, {}, 3), row(0/0, 20, 3)}) do
    local it, r = market({bad, row(20, 100, 5)})
    assert(not it.complete and it.priceStatus == "unknown" and sellPrice(r, it) == nil)
end
''')

    def test_raw_row_and_price_rank_are_distinct(self):
        self.check_lua('''
local it = market({row(10, 20, 1, {"A"}), row(10, 40, 1, {"B"}), row(20, 2, 1, {"player"}, 2), row(30, 60, 3)}, rule({minSellers=3}))
assert(it.price == 10 and it.ownRowRank == 3 and it.ownPriceRank == 2)
assert(it.ownPrice == 20 and not it.ownAtLowest and it.ownPriceRankKnown and it.ownRowRankKnown)
''')

    def test_buy_uses_raw_cheap_rows_and_excludes_owned(self):
        self.check_lua('''
local r = rule({buyMax = 15, buyBatch = 10})
local it = market({row(10, 4, 1, {"player"}, 3), row(20, 100, 4)}, r)
assert(it.price == 10)
local p = buyPlan(r, it)
assert(p and p.qty == 1 and p.total == 10)
''')

    def test_buy_switches_and_zero_bounds(self):
        self.check_lua('''
for _, override in ipairs({{enabled=false}, {buyEnabled=false}, {buyMax=0}, {buyBatch=0}}) do
    local r = rule({buyMax=20, buyBatch=10})
    for key, val in pairs(override) do r[key] = val end
    local it = market({row(10, 100, 5)}, r)
    assert(buyPlan(r, it) == nil)
end
local it, r = market({row(10, 100, 5)}, rule({sellEnabled=false}))
assert(sellPrice(r, it) == nil)
''')

    def test_config_v2_and_legacy_migration(self):
        self.check_lua('''
local config = assert(parseConfig({"WAA1", "test", "CONFIG", "180", "1000", "3371,20,0,10,30,40,5,10,50,1,0,1,0,0,2,50,1"}))
local r = config.rules[1]
assert(not r.enabled and r.buyEnabled and not r.sellEnabled and r.buyBatch == 0)
assert(r.sellMode == "market" and r.minSellers == 2 and r.filterEnabled)
assert(r.cancelBelow == nil and r.cancelUndercut == nil)
local old = assert(parseConfig({"WAA1", "test", "CONFIG", "180", "1000", "3371,20,1,10,30,40,5,10,50,1"})).rules[1]
assert(old.enabled and old.sellMode == "floor" and old.minQuantity == 50 and old.cancelBelow == nil)
assert(not parseConfig({"WAA1", "test", "CONFIG", "180", "1000", "3371,20,1,10,30,40,5,10,0,0,2,1,1,0,2,50,1"}))
assert(#assert(parseConfig({"WAA1", "test", "CONFIG", "180", "1000", ""})).rules == 0)
''')

    def test_disabled_and_empty_scans_issue_no_query(self):
        self.check_lua('''
updateBags = function() end
DB.config.rules = {rule({enabled=false})}
startScan()
assert(not S.send and not S.scanActive and not snapshot().items[1].enabled)
DB.config.rules = {}
startScan()
assert(not S.send and not S.scanActive and S.running)
''')

    def test_config_invalidates_prices_without_new_scan(self):
        self.check_lua('''
local it = market({row(10, 100, 4)})
it.scanSeq, it.at = 3, 1000
requestItemNames = function() end
S.running = false
command("WAA1|test|CONFIG|180|1000|3371,0,0,10,0,0,0,0,0,0,0,0,0,0,2,50,1", false, true)
assert(it.priceStatus == "disabled" and it.price == 0 and it.scanSeq == 3 and it.at == 0)
assert(DB.spent == 0 and S.ack == "test")
''')

    def test_no_auto_cancellation_and_no_unarmed_trade(self):
        self.check_lua('''
updateBags = function() end
local r = rule({sellBatch=0, buyMax=0, cancelBelow=1000, cancelUndercut=1})
local it = market({row(10, 100, 5)}, r)
it.at = 1000
DB.config.rules = {r}
S.owned = {{itemId=3371, status=0, quantity=3, unitPrice=100, auctionId=99}}
planAction()
assert(S.pending == nil)
setPending({kind="buy", itemId=3371, qty=1, price=10, total=10, generation=1})
executeAction()
assert(S.op == nil and DB.transaction == nil and S.pending ~= nil)
''')

    def test_scan_sequence_and_missing_server_row(self):
        self.check_serial(r'''
local clock=serial({rule({buyEnabled=false,sellEnabled=false})}); beginSerial(clock)
local it=item(3371); assert(it.scanSeq==1 and it.priceStatus=="valid")
local at=it.at
S.intervalUntil=nil; AH.GetCommoditySearchResultInfo=function() return nil end
startTargetScan(3371); reads(clock)
assert(it.scanSeq==1 and it.priceStatus=="valid" and it.complete and it.at==at)
assert(S.phase=="interval" and #DB.failureArchive==1 and not S.pending)
''')

    def test_snapshot_has_bounded_levels_and_no_seller_names(self):
        self.check_lua('''
updateBags = function() end
local rows = {}
for index=1,25 do rows[#rows+1] = row(index, 100, 3, {"SecretSellerA", "SecretSellerB", "SecretSellerC"}) end
local it, r = market(rows)
DB.config.rules = {r}
local value = snapshot()
assert(value.telemetry.rulesVersion == 4 and value.telemetry.uiVersion == UI_VERSION and value.telemetry.hotConfigVersion == 0)
assert(value.telemetry.serialTradeVersion==1 and value.telemetry.deltaConfirmVersion==1)
assert(value.version == "0.1.0")
assert(#value.items[1].priceLevels == 20 and value.items[1].priceLevelsTruncated)
assert(not value.items[1].queueRankKnown and value.items[1].queuePosition == "unknown")
assert(not json(value):find("SecretSeller", 1, true))
''')

    def test_exact_cancelnew_still_requires_and_accepts_matching_arm(self):
        self.check_lua('''
local sent
AH.GetCancelCost = function(id) assert(id == 123); return 0 end
AH.CancelAuction = function(id) sent = id end
S.ownedByID[123] = {auctionId=123, itemId=3371, quantity=1, unitPrice=20, status=0}
S.ownedComplete = true
S.lastPost = {session=S.session, actionId="originalPost", safe=true, auctions={{auctionId=123, itemId=3371, quantity=2, unitPrice=20}}}
S.lastPostBaseline = {}
setPending({kind="cancel", cancelNew=true, itemId=3371, auctionId=123, qty=1, price=20, generation=1, validatedAt=100, postActionId="originalPost"})
S.phase = "ready"
executeAction()
assert(sent == nil and DB.transaction == nil)
command("WAA1|arm|ARM|" .. S.pending.actionId, false, true)
executeAction()
assert(sent == 123 and DB.transaction.cancelNew and DB.transaction.auctionId == 123)
assert(DB.spent == 0 and DB.buyCount == 0)
''')

    def test_removed_low_own_listing_invalidates_rank_and_old_price(self):
        self.check_lua('''
local r = rule()
DB.config.rules = {r, rule({itemId=3372})}
owned({ownRow(11, 10, 2), ownRow(12, 20, 3), ownRow(99, 77, 1, 3372)})
assert(refreshOwnedCache())
local it = market({row(10, 2, 1, {"player"}, 2), row(20, 3, 1, {"player"}, 3), row(30, 100, 4)}, r)
it.at, it.scanSeq = 1000, 7
assert(it.ownPriceRankKnown and it.ownPrice == 10 and it.owned == 5)
local other = item(3372)
other.price, other.at, other.complete, other.ownPriceRankKnown = 77, 1000, true, true
owned({ownRow(12, 20, 3), ownRow(99, 77, 1, 3372)})
local complete, changed = refreshOwnedCache()
assert(complete and changed and it.owned == 3)
assert(it.ownPriceRankKnown and it.ownPrice==10 and S.refreshNeeded[3371])
assert(it.complete and it.price==10 and it.rawPrice==10 and it.at==1000 and it.scanSeq==7)
assert(other.complete and other.price == 77 and other.at == 1000 and other.ownPriceRankKnown)
setPending({kind="sell", itemId=3371, qty=1, price=30, generation=1})
S.armed, S.armedUntil, S.armedSession = S.pending.actionId, 105, S.session
executeAction()
assert(S.pending == nil and DB.transaction == nil and S.op == nil and S.send.kind=="owned")
''')

    def test_owned_quantity_change_invalidates_even_when_price_unchanged(self):
        self.check_lua('''
DB.config.rules = {rule()}
owned({ownRow(11, 10, 3)})
refreshOwnedCache()
local it = market({row(10, 100, 4, {}, 3)})
it.at, it.scanSeq = 1000, 4
owned({ownRow(11, 10, 1)})
local complete, changed = refreshOwnedCache()
assert(complete and changed and it.owned == 1)
assert(it.priceStatus=="valid" and S.refreshNeeded[3371])
assert(it.at==1000 and it.scanSeq==4 and it.complete)
local revision = it.ownedRevision
complete, changed = refreshOwnedCache()
assert(complete and not changed and it.ownedRevision == revision)
''')

    def test_batch_owned_changes_preserve_revision_and_refresh_scope(self):
        self.check_lua('''
DB.config.rules = {rule(), rule({itemId=3372, enabled=false}), rule({itemId=3373}), rule({itemId=3374})}
owned({ownRow(11, 10, 1), ownRow(12, 10, 1, 3372), ownRow(13, 10, 1, 3373), ownRow(14, 10, 1, 3374)})
assert(refreshOwnedCache())
DB.config.rules = {rule(), rule({itemId=3372, enabled=false}), rule({itemId=3374}), rule({itemId=3375})}
S.refreshNeeded = {[3374]=true}
owned({ownRow(12, 10, 2, 3372), ownRow(14, 10, 1, 3374), ownRow(15, 10, 1, 3375)})
local complete, changed = refreshOwnedCache(true)
assert(complete and changed)
assert(item(3371).ownedRevision == 1 and S.refreshNeeded[3371])
assert(item(3372).ownedRevision == 1 and not S.refreshNeeded[3372])
assert(item(3373).ownedRevision == 1 and not S.refreshNeeded[3373])
assert(not item(3374).ownedRevision and S.refreshNeeded[3374])
assert(not S.items[3375] and not S.refreshNeeded[3375])
''')

    def test_changed_owned_during_query_discards_old_result_and_rescans_once(self):
        self.check_serial(r'''
local clock=serial({rule({buyMax=10,sellEnabled=false})})
owned({ownRow(11,10,2),ownRow(12,20,1)}); assert(refreshOwnedCache())
beginSerial(clock); local it=item(3371); local seq=it.scanSeq
clearPending(); startTargetScan(3371); tick(); onEvent("OWNED_AUCTIONS_UPDATED"); tick()
assert(S.op.kind=="search")
owned({ownRow(12,20,1)}); onEvent("OWNED_AUCTIONS_UPDATED")
assert(it.complete and S.refreshNeeded[3371])
readSearch("commodity")
assert(it.scanSeq==seq and it.complete and S.phase=="interval" and not S.pending)
AH.GetCommoditySearchResultInfo=function() return row(20,100,4,{"player"},1) end
advance(clock)
assert(it.scanSeq==seq+1 and it.price==20 and it.complete and not S.refreshNeeded[3371])
assert(it.ownPrice==20 and it.ownPriceRank==1 and it.ownRowRank==1 and #clock.searches==3)
''')

    def test_quote_cannot_confirm_after_owned_change(self):
        self.check_lua('''
DB.config.rules = {rule({buyMax=30})}
owned({ownRow(11, 10, 3)})
refreshOwnedCache()
local it = market({row(10, 100, 4, {}, 3)})
it.at, it.scanSeq = 1000, 1
S.op = {kind="quote", intent={itemId=3371, actionId="quote", qty=1, total=10, generation=1}}
owned({ownRow(11, 10, 1)})
onEvent("OWNED_AUCTIONS_UPDATED")
assert(it.complete and it.at==1000 and S.refreshNeeded[3371])
onEvent("COMMODITY_PRICE_UPDATED", 10, 10)
assert(S.pending == nil and DB.transaction == nil and S.send.kind == "owned")
''')

    def test_running_config_rejects_inflight_query_change_without_losing_old_quote(self):
        self.check_lua('''
local r = rule({sellEnabled=false})
DB.config.rules = {r}
owned({})
local it = market({row(10, 100, 4)}, r)
it.at, it.scanSeq = 1000, 6
S.scanActive, S.scanRules, S.scanIndex, S.scanGeneration = true, {r}, 1, 1
S.op = {kind="search", id=3371, key={}, pages=0}
requestItemNames = function() end
command("WAA1|changed|CONFIG|180|1000|3371,0,0,10,0,0,0,0,0,0,1,0,0,0,3,60,1", false, true)
assert(it.at==1000 and it.scanSeq==6 and S.generation==1 and S.op.kind=="search")
assert(S.configAck~="changed" and DB.config.rules[1]==r)
pause(true)
command("WAA1|changed-after-pause|CONFIG|180|1000|3371,0,0,10,0,0,0,0,0,0,1,0,0,0,3,60,1",false,true)
readSearch("commodity")
assert(not S.op and not S.send and S.configAck=="changed-after-pause" and not S.running)
''')

    def test_post_owned_event_before_created_preserves_verification_baseline(self):
        self.check_serial(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false,maxListed=100})})
owned({ownRow(99,20,1)}); assert(refreshOwnedCache()); beginSerial(clock)
arm(); executeAction(); local tx=DB.transaction
assert(tx.baseline["99"]==1 and tx.sourceSession==S.session)
owned({ownRow(99,20,1),ownRow(123,10,1)}); onEvent("OWNED_AUCTIONS_UPDATED")
assert(DB.transaction==tx and tx.baseline["123"]==nil and not S.send)
assert(item(3371).complete and S.refreshNeeded[3371] and S.op.kind=="sell")
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123)
assert(DB.transaction==tx and not DB.receipts and not S.send)
stock(199); paid(clock,tx.depositCopper)
assert(not DB.transaction and not DB.unknown and counter(3371).sold==1)
assert(S.lastPost.safe and S.lastPost.auctions[1].auctionId==123)
assert(#DB.receipts==1 and DB.receipts[1].auctionId==123 and S.phase=="interval")
''')

    def test_stale_first_owned_list_retries_readonly_then_confirms(self):
        self.check_serial(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false,maxListed=100,sellBatch=5})})
owned({ownRow(99,43,20)}); assert(refreshOwnedCache()); beginSerial(clock)
arm(); executeAction(); local tx=DB.transaction; local queries=clock.queries
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123)
onEvent("OWNED_AUCTIONS_UPDATED"); assert(DB.transaction==tx and counter(3371).sold==0)
clock.now=clock.now+1
owned({ownRow(99,43,20),ownRow(123,10,5)}); onEvent("OWNED_AUCTIONS_UPDATED")
assert(DB.transaction==tx and not DB.receipts)
stock(195); paid(clock,tx.depositCopper)
assert(not DB.transaction and counter(3371).sold==5 and clock.queries==queries and clock.posts==1)
assert(tx.baseline["99"]==20 and S.lastPost.safe)
''')

    def test_three_stale_owned_lists_archive_after_full_window_without_resetting_budget(self):
        self.check_serial(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); beginSerial(clock)
DB.spent,DB.buyCount=107,7
arm(); executeAction(); local tx=DB.transaction; local queries=clock.queries
for _,t in ipairs({101,103,107}) do clock.now=t; onEvent("OWNED_AUCTIONS_UPDATED"); tick(); assert(DB.transaction==tx) end
clock.now=tx.confirmUntil; tick()
assert(not DB.transaction and not DB.unknown and S.running and DB.anomalies[1].transaction==tx)
assert(clock.queries==queries and clock.posts==1 and DB.spent==107 and DB.buyCount==7 and counter(3371).sold==0)
assert(not DB.receipts)
''')

    def test_verification_has_absolute_ten_second_timeout(self):
        self.check_serial(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); beginSerial(clock)
arm(); executeAction(); local tx=DB.transaction
clock.now=tx.confirmUntil-.01; tick(); assert(DB.transaction==tx)
clock.now=tx.confirmUntil; tick()
assert(not DB.transaction and not DB.unknown and not S.op and not S.send and S.running)
assert(#DB.anomalies==1 and DB.anomalies[1].transaction==tx and clock.posts==1 and counter(3371).sold==0)
''')

    def test_verification_throttle_timeout_never_reposts(self):
        self.check_serial(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false})}); beginSerial(clock)
arm(); executeAction(); local tx=DB.transaction; local queries=clock.queries
AH.IsThrottledMessageSystemReady=function() return false end
clock.now=tx.confirmUntil; tick()
assert(clock.queries==queries and clock.posts==1 and not DB.transaction and not DB.unknown)
assert(S.running and DB.anomalies[1].transaction==tx and counter(3371).sold==0)
''')

    def test_owned_rows_cannot_replace_actual_delta_or_created_identity(self):
        self.check_serial(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false,maxListed=100,sellBatch=5})})
owned({ownRow(99,43,20)}); assert(refreshOwnedCache()); beginSerial(clock)
arm(); executeAction(); local tx=DB.transaction
for _,bad in ipairs({ownRow(124,43,5),ownRow(123,44,5),ownRow(123,43,4),ownRow(123,43,5,3372)}) do
 owned({ownRow(99,43,20),bad}); onEvent("OWNED_AUCTIONS_UPDATED")
 assert(DB.transaction==tx and counter(3371).sold==0 and not DB.receipts)
end
owned({ownRow(99,43,20),ownRow(123,10,5)}); onEvent("OWNED_AUCTIONS_UPDATED")
onEvent("AUCTION_HOUSE_AUCTION_CREATED",123)
assert(DB.transaction==tx and not DB.receipts)
stock(195); paid(clock,tx.depositCopper)
assert(not DB.transaction and counter(3371).sold==5 and DB.receipts[1].auctionId==123 and S.lastPost.safe)
''')

    def test_exact_merged_owned_increment_confirms_without_cancel_whitelist(self):
        self.check_serial(r'''
local clock=serial({rule({buyEnabled=false,filterEnabled=false,maxListed=100,sellBatch=5})})
owned({ownRow(99,10,20)}); assert(refreshOwnedCache()); beginSerial(clock)
arm(); executeAction(); local tx=DB.transaction
owned({ownRow(99,10,25)}); onEvent("OWNED_AUCTIONS_UPDATED")
onEvent("AUCTION_HOUSE_AUCTION_CREATED",99); assert(DB.transaction==tx)
stock(195); paid(clock,tx.depositCopper)
assert(not DB.transaction and counter(3371).sold==5 and not S.lastPost and DB.receipts[1].auctionId==0)
assert(tx.baseline["99"]==20 and clock.posts==1)
''')

    def test_recheck_persists_original_session_receipt_once_and_stays_paused(self):
        self.check_lua(r'''
local clock,tx=verificationClock(),pendingSell()
S.running,DB.unknown=false,true
DB.counts["3372"]={bought=0,sold=10}
owned({ownRow(99,43,20,3372),ownRow(123,43,5,3372)})
command("WAA1|recover|RECHECK",false,true)
tick(); onEvent("OWNED_AUCTIONS_UPDATED")
assert(not DB.transaction and not S.running and DB.anomalies[1].transaction==tx and not DB.receipts)
command("WAA1|manual|RESOLVEANOMALY|"..tx.sourceSession.."|"..tx.actionId.."|success",true,true)
local receipt=DB.receipts[1]
assert(receipt.sourceSession=="original-session" and receipt.actionId=="3" and receipt.kind=="sell" and receipt.qty==5)
assert(not S.running and S.phase=="idle" and not DB.transaction and not DB.unknown and not S.lastPost)
assert(counter(3372).sold==15 and DB.spent==107 and DB.buyCount==7)
command("WAA1|again|RESOLVEANOMALY|"..tx.sourceSession.."|"..tx.actionId.."|success",true,true)
assert(counter(3372).sold==15 and #DB.receipts==1 and clock.queries==0 and clock.posts==0)
assert(snapshot().anomalyResolution.sourceSession=="original-session")
''')

    def test_recheck_rejects_missing_source_or_arbitrary_binding(self):
        self.check_lua('''
local clock, tx = verificationClock(), pendingSell()
S.running, DB.unknown = false, true
owned({ownRow(123, 43, 5, 3372)})
tx.sourceSession = nil
command("WAA1|legacy|RECHECK", false, true)
assert(not S.send and not S.verify and not S.ack and DB.transaction == tx and DB.unknown)
command("WAA1|bind|RECHECK|arbitrary-session", false, true)
assert(tx.sourceSession == nil and not S.send and clock.queries == 0 and clock.posts == 0)
tx.sourceSession, S.running = "original-session", true
command("WAA1|running|RECHECK", false, true)
assert(not S.send and not S.verify and DB.spent == 107 and DB.buyCount == 7)
S.running, tx.kind = false, "buy"
command("WAA1|buy|RECHECK", false, true)
assert(not S.send and not S.verify and DB.transaction == tx)
''')

    def test_invalid_sell_baseline_cannot_be_reinterpreted_as_new_listing(self):
        for baseline in ('{[123]=5}', '{["0123"]=5}', '{["123.0"]=5}',
                         '{["99"]=-1}', '{["99"]=0/0}', '{["99"]="20"}'):
            with self.subTest(baseline=baseline):
                self.check_lua('''
local clock, tx = verificationClock(), pendingSell()
S.running, DB.unknown = false, true
tx.baseline = ''' + baseline + '''
owned({ownRow(123, 43, 5, 3372)})
assert(refreshOwnedCache())
assert(not pendingTransaction().baselineComplete)
assert(not validSellBaseline(tx.baseline))
command("WAA1|invalidbaseline|RECHECK", false, true)
assert(not S.send and not S.verify and not S.ack and DB.transaction == tx and DB.unknown)
assert(DB.spent == 107 and DB.buyCount == 7 and clock.posts == 0 and clock.queries == 0)
''')

    def test_legacy_recheck_archives_unproven_sell_without_confirming_or_resuming(self):
        self.check_lua('''
local clock, tx = verificationClock(), pendingSell()
S.running, DB.unknown = false, true
owned({ownRow(99, 43, 20, 3372), ownRow(123, 44, 5, 3372)})
command("WAA1|wrongprice|RECHECK", false, true)
for attempt=1,3 do clock.now = 99 + attempt; tick(); onEvent("OWNED_AUCTIONS_UPDATED") end
clock.now = 108
tick()
assert(not DB.transaction and not DB.unknown and not DB.reconciledSell and not S.running)
assert(DB.anomalies[1].transaction == tx and not DB.receipts)
assert(DB.spent == 107 and DB.buyCount == 7 and clock.posts == 0 and clock.queries == 0)
''')

    def test_pending_transaction_snapshot_is_bounded_and_whitelisted(self):
        self.check_lua('''
local tx = pendingSell()
tx.privateExtra = "NeverExportThis"
for id=1,101 do tx.baseline[tostring(id)] = id end
local value = pendingTransaction()
assert(value.sourceSession == "original-session" and value.actionId == "3")
assert(#value.baseline == 100 and not value.baselineComplete)
assert(not json(value):find("NeverExportThis", 1, true))
tx.baseline = {["99"]=20}
value = pendingTransaction()
assert(value.baselineComplete and #value.baseline == 1 and value.baseline[1].quantity == 20)
''')

    def test_running_config_rejects_changes_and_preserves_armed_identity(self):
        self.check_lua('''
requestItemNames = function() end
owned({})
DB.spent, DB.buyCount = 107, 7
DB.config.rules = {rule()}
setPending({kind="sell", itemId=3371, qty=1, price=10, generation=1})
local oldAction = S.pending.actionId
S.armedActions[oldAction], S.armed = true, oldAction
command("WAA1|hot|CONFIG|180|1000|3371,0,0,10,0,0,0,0,0,0,0,0,0,0,2,50,1", false, true)
assert(S.running and S.pending.actionId==oldAction and S.armed==oldAction)
assert(S.configAck~="hot" and S.generation==1 and S.ack~="hot" and S.error~="")
assert(DB.spent==107 and DB.buyCount==7 and #DB.config.rules==1)
pause(true)
command("WAA1|saved|CONFIG|180|1000|3371,0,0,10,0,0,0,0,0,0,0,0,0,0,2,50,1",false,true)
assert(not S.running and not S.pending and S.configAck=="saved" and S.generation==2)
''')

    def test_running_config_cannot_replace_active_quote(self):
        self.check_lua('''
requestItemNames = function() end
S.armedActions["quote"] = true
S.op = {kind="quote", intent={actionId="quote", itemId=3371, qty=1, total=10, generation=1}}
command("WAA1|hotquote|CONFIG|180|1000|", false, true)
assert(S.running and S.op.kind=="quote" and S.op.intent.actionId=="quote")
assert(S.configAck~="hotquote" and S.generation==1 and not DB.transaction)
pause(true)
assert(not S.op and not S.pending and S.lastResult.actionId=="quote" and S.lastResult.status=="not_sent")
onEvent("COMMODITY_PRICE_UPDATED",10,10)
assert(not S.pending and not DB.transaction and not S.running)
''')

    def test_hot_config_rejects_submitted_or_unknown_transaction(self):
        self.check_lua('''
local original = DB.config
local tx = pendingSell()
original = DB.config
command("WAA1|unsafe|CONFIG|180|1000|", false, true)
assert(DB.config == original and DB.transaction == tx and not S.ack and not S.configAck)
DB.transaction, DB.unknown = nil, true
command("WAA1|unknown|CONFIG|180|1000|", false, true)
assert(DB.config == original and DB.unknown and not S.ack)
assert(DB.spent == 107 and DB.buyCount == 7)
''')

    def test_buy_receipt_uses_confirmed_total_and_observation_time_once(self):
        self.check_lua('''
DB.transaction = {sourceSession="source", actionId="9", kind="buy", itemId=3371, qty=2, price=14, total=28, at=999}
successTransaction("confirmed")
assert(#DB.receipts == 1 and DB.receipts[1].sourceSession == "source")
assert(DB.receipts[1].total == 28 and DB.receipts[1].qty == 2 and DB.receipts[1].at == 1000)
assert(DB.spent == 28 and DB.buyCount == 2)
successTransaction("duplicate")
assert(#DB.receipts == 1 and DB.spent == 28 and DB.buyCount == 2)
''')

    def test_receipt_history_is_bounded_and_reports_eviction(self):
        self.check_lua('''
for index=1,1001 do
    DB.transaction = {sourceSession="source", actionId=tostring(index), kind="buy", itemId=3371, qty=1, price=1, total=1, at=999}
    successTransaction("confirmed")
end
assert(#DB.receipts == 1000 and DB.receiptEvicted == 1 and DB.receipts[1].actionId == "2")
local value = snapshot()
assert(#value.receipts == 1000 and value.receiptEvicted == 1)
''')

    def test_owned_sold_evidence_preserves_total_and_marks_incomplete_cache(self):
        self.check_lua('''
local sold = ownRow(123, 215, 5)
sold.status = 1
owned({sold})
assert(refreshOwnedCache())
local value = snapshot()
assert(value.ownedComplete and value.owned[1].quantity == 5)
assert(value.owned[1].status == 1 and value.owned[1].unitPrice == 0 and value.owned[1].totalPrice == 215)
AH.GetOwnedAuctionInfo = function() return nil end
assert(not refreshOwnedCache())
assert(not snapshot().ownedComplete and #S.owned == 1)
''')

    def test_partial_sale_never_hides_remaining_active_auction(self):
        self.check_lua('''
local active, sold = ownRow(123, 43, 3), ownRow(123, 86, 2)
sold.status = 1
for _, rows in ipairs({{active, sold}, {sold, active}}) do
    owned(rows)
    assert(refreshOwnedCache())
    assert(#S.owned == 2 and S.ownedByID[123].status == 0 and S.ownedByID[123].quantity == 3)
    assert(ownQuantity(3371) == 3)
    S.lastPost = {session=S.session, actionId="originalPost", safe=true, auctions={{auctionId=123, itemId=3371, quantity=5, unitPrice=43}}}
    S.lastPostBaseline = {}
    assert(newPostRow(123))
    DB.transaction = {kind="cancel", itemId=3371, qty=3, price=43, auctionId=123, actionId="8", cancelNew=true}
    S.op = {kind="owned", purpose="verify"}
    finishOwned()
    assert(not DB.transaction and not DB.unknown and not S.lastPost and #DB.failureArchive>=1)
end
''')

    def test_ambiguous_duplicate_active_rows_do_not_replace_owned_cache(self):
        self.check_lua('''
owned({ownRow(123, 43, 3)})
assert(refreshOwnedCache())
owned({ownRow(123, 43, 3), ownRow(123, 43, 7)})
assert(not refreshOwnedCache())
assert(not S.ownedComplete and #S.owned == 1 and S.ownedByID[123].quantity == 3)
''')

    def test_incomplete_owned_cache_refreshes_before_any_trade_submission(self):
        self.check_lua('''
local r = rule()
DB.config.rules = {r}
owned({ownRow(123, 43, 3)})
assert(refreshOwnedCache())
local it = market({row(10, 100, 4)}, r)
it.at = 1000
local sent = false
AH.PostCommodity = function() sent = true end
stock(10)
Enum = {ItemCommodityStatus={Commodity=1}, AuctionHouseSortOrder={Name=0}}
AH.GetItemCommodityStatus = function() return 1 end
AH.CalculateCommodityDeposit = function() return 0 end
setPending({kind="sell", itemId=3371, qty=1, price=10, generation=1})
local actionId = S.pending.actionId
S.armedActions[actionId] = true
S.armed, S.armedUntil, S.armedSession = actionId, 105, S.session
AH.GetOwnedAuctionInfo = function() return nil end
assert(not refreshOwnedCache())
executeAction()
assert(not sent and DB.transaction == nil)
assert(S.pending == nil and S.lastResult.actionId == actionId and S.lastResult.status == "not_sent")
assert(S.running and S.send.kind == "owned" and not DB.unknown)
''')

    def test_incomplete_owned_cache_rechecks_exact_cancel_target_without_submitting(self):
        self.check_lua('''
AH.GetCancelCost = function() return 0 end
local cancelled = false
AH.CancelAuction = function() cancelled = true end
S.ownedComplete = false
setPending({kind="cancel", cancelNew=true, itemId=3371, auctionId=123, qty=1, price=20, generation=1, validatedAt=100, postActionId="originalPost"})
local actionId = S.pending.actionId
S.armedActions[actionId] = true
S.armed, S.armedUntil, S.armedSession = actionId, 105, S.session
executeAction()
assert(not cancelled and DB.transaction == nil and S.pending == nil)
assert(S.send.kind == "owned" and S.send.extra.purpose == "cancelnew" and S.send.extra.auctionId == 123)
assert(S.lastResult.actionId == actionId and S.lastResult.status == "not_sent" and S.running)
''')


if __name__ == "__main__":
    unittest.main()
