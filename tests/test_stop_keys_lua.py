"""Stop-only key packets through the real addon and inert binding proxies."""
import unittest

import tests.test_market_lua as base
from tests.test_buy_stages_lua import FIXTURE
from tests.test_fair_scheduling import HELPERS


KEYS = r'''
local UI = {frames={}, bindings={}, focus=nil}
UIParent, SlashCmdList = {}, {}
GetCurrentKeyBoardFocus = function() return UI.focus end
local methods, noop = {}, function() end
function methods:SetScript(name, fn) self.scripts[name]=fn end
function methods:GetName() return self.name end
function methods:SetText(text) self.text=text; self.textWrites=self.textWrites+1 end
function methods:GetText() self.textReads=self.textReads+1; return self.text end
function methods:Show() self.shown=true end
function methods:Hide()
    self.shown=false
    if self.scripts.OnHide then self.scripts.OnHide(self) end
end
function methods:IsShown() return self.shown end
function methods:SetFocus() self.focusWrites=self.focusWrites+1; UI.focus=self end
function methods:HasFocus() return UI.focus==self end
function methods:ClearFocus()
    self.focusClears=self.focusClears+1
    if UI.focus==self then
        UI.focus=nil
        if self.scripts.OnEditFocusLost then self.scripts.OnEditFocusLost(self) end
    end
end
function CreateFrame(kind, name)
    local value=setmetatable({name=name, scripts={}, shown=true, text="", textReads=0,
        textWrites=0, focusWrites=0, focusClears=0}, {__index=function(_,key) return methods[key] or noop end})
    if name then UI.frames[name]=value end
    return value
end
function methods:CreateFontString() return CreateFrame("Font") end
ClearOverrideBindings=function() UI.bindings={} end
SetOverrideBindingClick=function(_,_,key,name) UI.bindings[key]=name; return true end
local function key(name)
    local proxy=UI.frames[UI.bindings[name]]
    if proxy then proxy.scripts.OnClick(proxy) end
end
local function packet(opcode, request)
    local payload=string.char(opcode)..request
    local checksum=adler32(payload)
    return payload..string.char(tonumber(checksum:sub(7,8),16),tonumber(checksum:sub(5,6),16),
        tonumber(checksum:sub(3,4),16),tonumber(checksum:sub(1,2),16))
end
local function bits(raw, limit)
    local count=0
    for index=1,#raw do
        local byte=raw:byte(index)
        for bit=7,0,-1 do
            if limit and count>=limit then return end
            key(math.floor(byte/2^bit)%2==0 and S.keys.bootstrapZero or S.keys.bootstrapOne)
            count=count+1
        end
    end
end
local function stopPacket(raw)
    key(S.keys.stop); bits(raw); key(S.keys.bootstrapCommit)
end
local function foreignInput()
    local input=CreateFrame("EditBox", "FixtureAuctionSearch")
    input:SetText("原有输入 / untouched 123")
    input:SetFocus()
    return input
end
local function unchanged(input)
    assert(UI.focus==input and input.text=="原有输入 / untouched 123")
    assert(input.textWrites==1 and input.textReads==0 and input.focusWrites==1 and input.focusClears==0)
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class StopKeysLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(HELPERS + FIXTURE + KEYS + body)

    def test_focused_manual_auction_input_can_hold_and_keeps_run_totals(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
buildUI()
local input=foreignInput()
local run,cycle=DB.run,DB.scanCycle
counter(3371).bought,DB.spent,DB.buyCount=4,32,4
S.readResume=true
S.metadataRequest={id=3371,deadline=10000}; S.intervalUntil=10000
local before=snapshot()
assert(not before.telemetry.uiBusy and not before.telemetry.manualBusy and before.telemetry.stopKeyVersion==1)
key(S.keys.stop)
assert(not S.running and S.automationStopped and not S.pending and not S.op and not S.send and not S.scanActive)
assert(not S.readResume and not S.metadataRequest and not S.intervalUntil)
assert(DB.run==run and DB.scanCycle==cycle and run.runPaused and run.runningIntent and S.ack~="hold-live")
bits(packet(2,"hold-live")); key(S.keys.bootstrapCommit)
assert(S.ack=="hold-live" and DB.run==run and run.runPaused and run.runningIntent)
assert(DB.spent==32 and DB.buyCount==4 and counter(3371).bought==4)
assert(not S.stopBootstrapActive and not S.bootstrapActive and not S.receiving)
unchanged(input)
clock.now=clock.now+200; tick()
onEvent("COMMODITY_SEARCH_RESULTS_UPDATED",3371)
setAuctionHouseVisible(false); setAuctionHouseVisible(true)
assert(not S.running and not S.op and not S.send and calls.quotes==0 and calls.buys==0)
unchanged(input)
''')

    def test_stop_ends_run_only_after_valid_commit_and_works_in_both_key_maps(self):
        self.check_lua(r'''
for _,mode in ipairs({"fallback","primary"}) do
    local r,clock,calls=startStages()
    buildUI(); SlashCmdList.WAA(mode)
    assert(S.keys.stop==(mode=="primary" and "F19" or "F5"))
    assert(UI.bindings.F12==nil)
    local input=foreignInput()
    local run=DB.run
    key(S.keys.stop)
    bits(packet(1,"stop-"..mode))
    assert(not S.running and run.runningIntent and run.runPaused and S.ack~="stop-"..mode)
    key("F12")
    assert(not S.running and run.runningIntent and run.runPaused)
    key(S.keys.bootstrapCommit)
    assert(S.ack=="stop-"..mode and not run.runningIntent and not run.runPaused)
    assert(S.automationStopped and not S.running and calls.buys==0 and calls.quotes==0)
    unchanged(input)
end
''')

    def test_rejects_bad_packets_without_ack_or_resuming_automatic_work(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
buildUI()
local input=foreignInput()
S.ack="before-stop"
local good=packet(2,"valid-request")
local cases={packet(0,"bad-opcode"),packet(3,"bad-opcode"),packet(2,""),packet(2,"bad|request"),
    packet(2,"bad request"),packet(2,string.rep("x",65)),good:sub(1,-2)..string.char((good:byte(-1)+1)%256),
    good:sub(2),good.."x"}
for _,raw in ipairs(cases) do
    stopPacket(raw)
    assert(S.ack=="before-stop" and not S.running and S.automationStopped and not S.stopBootstrapActive)
    assert(not S.pending and not S.op and not S.send and not S.receiving and DB.run.runPaused)
    unchanged(input)
end
key(S.keys.stop); bits(good,7); key(S.keys.bootstrapCommit)
assert(S.ack=="before-stop" and not S.stopBootstrapActive)
key(S.keys.stop); bits(good); key(S.keys.bootstrapOne); key(S.keys.bootstrapCommit)
assert(S.ack=="before-stop" and not S.stopBootstrapActive)
assert(calls.buys==0 and calls.quotes==0)
unchanged(input)
''')

    def test_minimum_maximum_requests_and_little_endian_checksum(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
buildUI()
for _,request in ipairs({"_",string.rep("AZ09_-",10).."aB-0"}) do
    assert(#packet(2,request)==#request+5)
    stopPacket(packet(2,request))
    assert(S.ack==request and not S.running and DB.run.runPaused)
end
assert(#S.ack==64)
''')

    def test_timeout_overflow_and_new_bootstrap_never_reinterpret_partial_packet(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
buildUI()
local input=foreignInput()
S.ack="before-stop"
key(S.keys.stop); bits(packet(2,"partial"),8)
clock.now=clock.now+3; tick()
assert(not S.stopBootstrapActive and S.ack=="before-stop" and S.receiverReject=="stop_bootstrap_timeout")
bits(packet(2,"late")); key(S.keys.bootstrapCommit)
assert(S.ack=="before-stop" and not S.receiving)
key(S.keys.stop)
for i=1,553 do key(S.keys.bootstrapZero) end
key(S.keys.bootstrapCommit)
assert(not S.stopBootstrapActive and S.receiverReject=="stop_bootstrap_overflow" and S.ack=="before-stop")
key(S.keys.stop); bits(packet(2,"partial"),8)
key(S.keys.command)
assert(not S.stopBootstrapActive and S.bootstrapActive and S.receiverReject=="")
key(S.keys.bootstrapCommit)
assert(not S.bootstrapActive and S.receiverReject=="bootstrap_length_mismatch")
assert(S.ack=="before-stop" and not S.running)
unchanged(input)
''')

    def test_stop_releases_own_receiver_and_normal_bootstrap_verifies_acquired_focus(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
buildUI()
beginBootstrap()
for i=1,128 do appendBootstrap(0) end
finishBootstrap()
assert(S.receiving and UI.focus==receiverBox)
key(S.keys.stop)
assert(not S.receiving and not receiverBox:HasFocus() and not S.bootstrapActive and S.bootstrapNonce=="")
assert(S.stopBootstrapActive and not S.running)
local input=foreignInput()
bits(packet(2,"receiver-held")); key(S.keys.bootstrapCommit)
assert(S.ack=="receiver-held")
beginBootstrap()
assert(S.bootstrapActive and not S.receiving and UI.focus==input)
appendBootstrap(0)
assert(S.bootstrapActive and #S.bootstrapBuffer==1 and UI.focus==input)
for i=2,128 do appendBootstrap(0) end
finishBootstrap()
assert(S.receiving and S.receiverReady and UI.focus==receiverBox and not S.uiBusy)
assert(input.text=="原有输入 / untouched 123" and input.textWrites==1 and input.textReads==0 and input.focusClears==1)
closeReceiver("fixture done",true)
assert(UI.focus==input and input.text=="原有输入 / untouched 123" and input.textWrites==1)
input.ClearFocus=function() error("fixture cannot release focus") end
beginBootstrap(); for i=1,128 do appendBootstrap(0) end; finishBootstrap()
assert(not S.receiving and not S.receiverReady and S.uiBusy and S.receiverReject=="receiver_focus_busy")
assert(UI.focus==input and input.textWrites==1 and input.textReads==0)
''')

    def test_unavailable_focus_api_closed_auction_and_invalid_run_cannot_block_stop(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
buildUI()
GetCurrentKeyBoardFocus=nil
S.ah,S.error=false,"earlier-error"
DB.run=nil
stopPacket(packet(2,"no-run"))
assert(S.ack=="no-run" and not DB.run and not S.running and S.automationStopped and S.error=="")
DB.run={id="invalid",runningIntent=true}
stopPacket(packet(2,"invalid-run"))
assert(S.ack=="invalid-run" and not DB.run.runningIntent and not DB.run.runPaused)
local ended=DB.run
stopPacket(packet(2,"ended-run"))
assert(S.ack=="ended-run" and DB.run==ended and not ended.runningIntent and not ended.runPaused)
beginBootstrap(); assert(S.bootstrapActive)
for i=1,128 do appendBootstrap(0) end; finishBootstrap()
assert(not S.bootstrapActive and not S.receiverReady and not S.receiving and S.receiverReject=="focus_api_unavailable")
''')


if __name__ == "__main__":
    unittest.main()
