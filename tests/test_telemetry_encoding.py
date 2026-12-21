"""Native Lua telemetry byte contracts, using synthetic in-memory state only."""
import ctypes
import json
import unittest
import zlib

from wow_auction.bridge.memory_bridge import decode_envelope
import tests.test_market_lua as base


LEGACY_JSON = r'''
local function legacyJson(value)
    local kind = type(value)
    if kind == "nil" then return "null" end
    if kind == "boolean" then return value and "true" or "false" end
    if kind == "number" then
        if value ~= value or value == math.huge or value == -math.huge then return "null" end
        return tostring(value)
    end
    if kind == "string" then
        return '"' .. value:gsub('[%z\1-\31\\"]', function(c)
            if c == '"' then return '\\"' end
            if c == '\\' then return '\\\\' end
            return string.format("\\u%04x", string.byte(c))
        end) .. '"'
    end
    local parts = {}
    if getmetatable(value) == ARRAY then
        for i = 1, #value do parts[#parts + 1] = legacyJson(value[i]) end
        return "[" .. table.concat(parts, ",") .. "]"
    end
    local keys = {}
    for key in pairs(value) do keys[#keys + 1] = key end
    table.sort(keys)
    for _, key in ipairs(keys) do parts[#parts + 1] = legacyJson(tostring(key)) .. ":" .. legacyJson(value[key]) end
    return "{" .. table.concat(parts, ",") .. "}"
end
'''

LEGACY_ADLER = r'''
local function legacyAdler(text)
    local a, b = 1, 0
    for index = 1, #text do a = (a + string.byte(text, index)) % 65521; b = (b + a) % 65521 end
    return string.format("%04x%04x", b, a)
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
class TelemetryEncodingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()
        cls.lua = base.MarketLuaTests.lua
        cls.lua.lua_getfield.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p]
        cls.lua.lua_getfield.restype = None

    def evaluate(self, body):
        state = self.lua.luaL_newstate()
        self.assertTrue(state, "Lua allocation failed")
        try:
            self.lua.luaL_openlibs(state)
            chunk = (base.PRELUDE + base.MarketLuaTests.source + base.FIXTURE
                     + LEGACY_JSON + LEGACY_ADLER + body).encode("utf-8")
            result = self.lua.luaL_loadstring(state, chunk)
            if result == 0:
                result = self.lua.lua_pcall(state, 0, 0, 0)
            if result:
                error = self.lua.lua_tolstring(state, -1, None)
                self.fail(error.decode("utf-8", "replace") if error else f"Lua error {result}")
            self.lua.lua_getfield(state, -10002, b"RESULT")
            output = self.lua.lua_tolstring(state, -1, None)
            return output.decode("utf-8") if output is not None else None
        finally:
            self.lua.lua_close(state)

    def test_json_control_bytes_utf8_empty_containers_and_number_contract(self):
        result = self.evaluate(r'''
local controls = {}
for byte = 0, 31 do controls[#controls + 1] = string.char(byte) end
local value = { controls = table.concat(controls) .. string.char(34, 92), utf8 = "雪😀",
    emptyObject = {}, emptyArray = arr(), values = arr({true, false, 12.5, {}, arr()}),
    numbers = arr({0/0, math.huge, -math.huge, -1, 0}) }
assert(json(value) == legacyJson(value))
assert(json(nil) == "null" and json(true) == "true" and json(false) == "false")
RESULT = json(value)
''')
        value = json.loads(result)
        self.assertEqual(value["controls"], "".join(map(chr, range(32))) + '"\\')
        self.assertEqual(value["utf8"], "雪😀")
        self.assertEqual(value["emptyObject"], {})
        self.assertEqual(value["emptyArray"], [])
        self.assertEqual(value["values"], [True, False, 12.5, {}, []])
        self.assertEqual(value["numbers"], [None, None, None, -1, 0])

    def test_integer_format_preserves_signed_zero_and_full_decimal_precision(self):
        result = self.evaluate(r'''
local negativeZero = -1 / math.huge
assert(json(negativeZero) == string.format("%.0f", negativeZero))
RESULT = json(arr({0, 1, 2147483646, 2147483647, 2147483648, -2147483648,
    100000000000000, 9007199254740991, -9007199254740991, 1.25}))
''')
        self.assertEqual(
            result,
            "[0,1,2147483646,2147483647,2147483648,-2147483648,"
            "100000000000000,9007199254740991,-9007199254740991,1.25]",
        )

    def test_nested_repeated_keys_match_legacy_for_mutating_values(self):
        self.evaluate(r'''
for index = 1, 100 do
    local value = { items = arr(), metadata = {name = "fixture", quantity = index}, empty = {} }
    for row = 1, 20 do
        value.items[row] = {name = "物品" .. row, quantity = index + row,
            metadata = {name = "nested", quantity = row}, dynamic = {[index] = row}}
    end
    assert(json(value) == legacyJson(value))
    value.items[1].metadata.quantity = index * 3
    assert(json(value) == legacyJson(value))
end
''')

    def test_equal_width_rows_can_have_different_fields_and_values(self):
        self.evaluate(r'''
local rows = arr({{a=0,b=1}, {a=false,b=0}, {a=0,c=1}, {a=0}, {}, {a=2,b=3},
    {a=arr({{z=1},{z=2}}),b=true}, {a=4,b=5}, {[1]="one"}, {["1"]="two"}})
assert(json(rows) == legacyJson(rows))
rows[1].a, rows[1].d = nil, 4
assert(json(rows) == legacyJson(rows))
''')

    def test_key_escaping_is_shared_only_inside_one_serialization(self):
        self.evaluate(r'''
local escape, calls = string.gsub, 0
string.gsub = function(value, ...)
    if value == "1" then calls = calls + 1 end
    return escape(value, ...)
end
local value = arr({{[1] = 2}, {["1"] = 3}, {["1"] = 4}})
assert(json(value) == '[{"1":2},{"1":3},{"1":4}]')
assert(calls == 1, "equivalent key strings must share escaping")
assert(json(value) == legacyJson(value))
assert(calls == 5, "a later call must create its own key cache")
string.gsub = escape
''')

    def test_dynamic_tostring_runs_for_every_key_occurrence(self):
        result = self.evaluate(r'''
local function fixture()
    local calls = 0
    local key = setmetatable({}, {__tostring = function()
        calls = calls + 1
        return "field" .. calls
    end})
    return arr({{[key] = 1}, {[key] = 2}}), function() return calls end
end
local current, currentCalls = fixture()
local previous, previousCalls = fixture()
RESULT = json(current)
assert(RESULT == legacyJson(previous))
assert(currentCalls() == 2 and previousCalls() == 2)
''')
        self.assertEqual(result, '[{"field1":1},{"field2":2}]')

    def test_invalid_table_key_order_and_unsupported_values_still_fail(self):
        self.evaluate(r'''
for _, value in ipairs({{[1] = true, field = true}, function() end}) do
    local current = pcall(json, value)
    local previous = pcall(legacyJson, value)
    assert(not current and not previous)
end
''')

    def test_adler_matches_zlib_and_legacy_at_block_and_payload_boundaries(self):
        lengths = (*range(10), 15, 16, *range(5544, 5561), 11103, 11104, 11105,
                   65520, 65521, 65522, 899999, 900000, 900001, 1000000)
        result = self.evaluate(r'''
local blocks = {string.char(255), string.char(0)}
local bytes = {}
for byte = 0, 255 do bytes[#bytes + 1] = string.char(byte) end
blocks[#blocks + 1] = table.concat(bytes)
local results = {}
for _, block in ipairs(blocks) do
    for _, length in ipairs({''' + ",".join(map(str, lengths)) + r'''}) do
        local text = string.sub(string.rep(block, math.ceil(length / #block)), 1, length)
        local checksum = adler32(text)
        assert(checksum == legacyAdler(text))
        results[#results + 1] = checksum
    end
end
RESULT = table.concat(results, ",")
''')
        expected = []
        for block in (b"\xff", b"\x00", bytes(range(256))):
            for length in lengths:
                value = (block * ((length + len(block) - 1) // len(block)))[:length]
                expected.append(f"{zlib.adler32(value) & 0xffffffff:08x}")
        self.assertEqual(result.split(","), expected)

    def test_complete_publication_matches_legacy_and_still_refreshes_all_bag_slots(self):
        envelope = self.evaluate(r'''
DB.config.rules = {}
for index = 1, 30 do DB.config.rules[index] = rule({itemId = 3300 + index}) end
Constants = {InventoryConstants = {NumReagentBagSlots = 1}}
local reads, stack = 0, 20
C_Container = {GetContainerNumSlots = function() return 32 end,
    GetContainerItemInfo = function(bag, slot)
        reads = reads + 1
        return {itemID = 3301 + ((bag * 32 + slot - 1) % 30), stackCount = stack}
    end}
GetCurrentKeyBoardFocus = function() return nil end
DB.receipts = {}
for index = 1, 40 do
    DB.receipts[index] = {sourceSession = "fixture-source", actionId = tostring(index),
        kind = "buy", itemId = 3301, qty = 20, total = 2000, price = 100, at = 1000, auctionId = index}
end
local auctionRows = {}
for index = 1, 50 do auctionRows[index] = ownRow(index, 100, 20, 3301) end
owned(auctionRows)
local currentJson, currentAdler = json, adler32
json, adler32 = legacyJson, legacyAdler
S.seq = 0
publishTelemetry()
local previous = _G.WAA_TelemetryEnvelope
local encodes = 0
json = function(value, keyCache, shape)
    if keyCache == nil then encodes = encodes + 1 end
    return currentJson(value, keyCache, shape)
end
adler32 = currentAdler
S.seq = 0
publishTelemetry()
assert(previous == _G.WAA_TelemetryEnvelope)
assert(encodes == 1, "an unchanged payload needs one complete encoding")
assert(reads == 384, "each publication must still read all 192 bag slots")
assert(telemetryAnchor[2] == _G.WAA_TelemetryEnvelope and telemetryAnchor[3] == 1)
RESULT = _G.WAA_TelemetryEnvelope

local canReadOwned = AH.HasFullOwnedAuctionResults
AH.HasFullOwnedAuctionResults = function() return false end
stack = 2
local current = snapshot()
assert(reads == 576 and not current.ownedComplete and #current.owned == 50)
assert(current.items[1].bag == 14 and current.items[1].owned == 1000)
assert(not refreshOwnedCache() and reads == 576)

AH.HasFullOwnedAuctionResults = canReadOwned
stack, auctionRows[1].quantity = 3, 1
assert(refreshOwnedCache() and reads == 768)
assert(S.ownedComplete and item(3301).bag == 21 and item(3301).owned == 981)
''')
        frame = decode_envelope(envelope.encode("utf-8"))
        self.assertIsNotNone(frame)
        self.assertEqual(len(frame["value"]["items"]), 30)
        self.assertEqual(len(frame["value"]["receipts"]), 40)
        self.assertEqual(len(frame["value"]["owned"]), 50)

    def test_oversized_publication_preserves_fallback_priority_and_page(self):
        self.evaluate(r'''
local encode = json
local encodes = 0
json = function(value, keyCache, shape)
    if keyCache == nil then encodes = encodes + 1 end
    return encode(value, keyCache, shape)
end

local function expectPublication(dropInventory, dropEvents, keepAnomalies, expectedEncodes)
    local sequence = S.seq
    S.seq, S.publishedAt = sequence + 1, GetTimePreciseSec()
    local expected = snapshot()
    if dropInventory then expected.inventory, expected.inventoryDeferred = nil, true end
    if dropEvents then expected.events = arr() end
    if keepAnomalies then
        for index = #expected.anomalies, keepAnomalies + 1, -1 do expected.anomalies[index] = nil end
        expected.anomalyNextOffset = expected.anomalyOffset + keepAnomalies
        expected.anomalyHasMore = true
    end
    local payload = encode(expected)
    local identity = S.session .. "|" .. S.seq .. "|" .. S.challenge
    local envelope = "WAA2_BEGIN|" .. identity .. "|" .. #payload .. "|" .. adler32(payload)
        .. "\n" .. payload .. "\nWAA2_END|" .. identity
    S.seq, encodes = sequence, 0
    publishTelemetry()
    assert(_G.WAA_TelemetryEnvelope == envelope)
    assert(encodes == expectedEncodes and telemetryAnchor[2] == envelope and telemetryAnchor[3] == S.seq)
end

S.inventory = {snapshot = function() return {items=arr({{name=string.rep("i", 900000)}})} end}
S.events = {{message="retain event"}}
expectPublication(true, false, nil, 2)

S.events = {{message=string.rep("e", 900000)}}
expectPublication(true, true, nil, 3)

DB.anomalies = {}
for index = 1, 5 do
    DB.anomalies[index] = {actionId=tostring(index), reason=string.rep("a", 451000)}
end
S.anomalyOffset = 2
expectPublication(true, true, 1, 4)

local previous, published = _G.WAA_TelemetryEnvelope, telemetryAnchor[3]
S.inventory, S.events = nil, {}
DB.anomalies, S.anomalyOffset = {{reason=string.rep("a", 900000)}}, 0
encodes = 0
publishTelemetry()
assert(encodes == 2 and S.seq == published + 1)
assert(_G.WAA_TelemetryEnvelope == previous and telemetryAnchor[2] == previous and telemetryAnchor[3] == published)
''')


if __name__ == "__main__":
    unittest.main()
