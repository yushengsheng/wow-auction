"""Native Lua regression for EditBox keyboard precedence and stop-only routing."""
import unittest

import test_market_lua as base
from test_buy_stages_lua import FIXTURE
from test_fair_scheduling import HELPERS
from test_stop_keys_lua import KEYS


NATIVE_KEYS = r'''
UI.all, UI.propagate, UI.order = {}, false, "after"
local createFrame = CreateFrame
CreateFrame = function(kind, name, ...)
    local frame = createFrame(kind, name, ...)
    frame.kind, frame.hooks, frame.clicks = kind, {}, {LeftButtonUp=true}
    UI.all[#UI.all+1] = frame
    return frame
end
function methods:GetObjectType() return self.kind end
function methods:RegisterForClicks(...)
    self.clicks={}
    for _,name in ipairs({...}) do self.clicks[name]=true end
end
function methods:HookScript(name, fn)
    if rawget(self,"failHook") then error("fixture unsupported hook") end
    self.hooks[name]=self.hooks[name] or {}
    table.insert(self.hooks[name],fn)
end
local function script(frame, name, ...)
    if not frame then return end
    if frame.scripts[name] then frame.scripts[name](frame,...) end
    for _,fn in ipairs(frame.hooks[name] or {}) do fn(frame,...) end
end
local setFocus = methods.SetFocus
function methods:SetFocus()
    setFocus(self)
    script(self,"OnEditFocusGained")
end
EnumerateFrames=function(previous)
    if not previous then return UI.all[1] end
    for i,value in ipairs(UI.all) do if value==previous then return UI.all[i+1] end end
end
ChatEdit_ActivateChat=function(input) input:SetFocus() end
hooksecurefunc=function(name,fn)
    local original=_G[name]
    assert(type(original)=="function")
    _G[name]=function(...) original(...); fn(...) end
end
local function pulse()
    for _,frame in ipairs(UI.all) do script(frame,"OnUpdate",0.016) end
end
local function binding(name,down)
    local proxy=UI.frames[UI.bindings[name]]
    local event=down and "LeftButtonDown" or "LeftButtonUp"
    if proxy and proxy.clicks[event] then proxy.scripts.OnClick(proxy,"LeftButton",down) end
end
key=function(name)
    local input=UI.focus
    local propagate=not input or UI.propagate
    if propagate and UI.order=="before" then binding(name,true) end
    script(input,"OnKeyDown",name)
    if propagate and UI.order=="after" then binding(name,true) end
    script(UI.focus,"OnKeyUp",name)
    if not UI.focus or UI.propagate then binding(name,false) end
end
local function setup(mode, visible)
    local r,clock,calls=startStages()
    local input=foreignInput()
    buildUI()
    SlashCmdList.WAA(mode or "primary")
    setAuctionHouseVisible(visible~=false)
    pulse()
    return input,clock,calls
end
'''


@unittest.skipUnless(base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class FocusedStopRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base.MarketLuaTests.setUpClass()

    def check_lua(self, body):
        base.MarketLuaTests().check_lua(HELPERS + FIXTURE + KEYS + NATIVE_KEYS + body)

    def test_consuming_editbox_stops_and_exactly_acknowledges_pause_and_end(self):
        self.check_lua(r'''
for _,mode in ipairs({"primary","fallback"}) do
    for _,visible in ipairs({true,false}) do
        local input,clock,calls=setup(mode,visible)
        local run,cycle=DB.run,DB.scanCycle
        counter(3371).bought,DB.spent,DB.buyCount=4,32,4
        S.ack="previous"
        key(S.keys.stop)
        assert(not S.running and S.automationStopped and run.runPaused,"focused first stop key was consumed")
        assert(S.ack=="previous")
        bits(packet(2,"focused-pause")); key(S.keys.bootstrapCommit)
        assert(S.ack=="focused-pause" and DB.run==run and DB.scanCycle==cycle)
        assert(run.runningIntent and run.runPaused and DB.spent==32 and DB.buyCount==4)
        assert(counter(3371).bought==4 and not S.receiving and not S.bootstrapActive)
        stopPacket(packet(1,"focused-end"))
        assert(S.ack=="focused-end" and not run.runningIntent and not run.runPaused)
        assert(calls.buys==0 and calls.quotes==0)
        unchanged(input)
    end
end
''')

    def test_propagating_editbox_never_duplicates_bits_in_either_binding_order(self):
        self.check_lua(r'''
for _,order in ipairs({"before","after"}) do
    local input=setup()
    UI.propagate,UI.order=true,order
    key(S.keys.stop)
    for i=1,8 do key(S.keys.bootstrapZero); assert(#S.stopBootstrapBuffer==i) end
    stopPacket(packet(2,"propagating-"..order))
    assert(S.ack=="propagating-"..order and not S.stopBootstrapActive)
    unchanged(input)
end
''')

    def test_original_key_script_can_clear_or_move_focus_with_propagation(self):
        self.check_lua(r'''
for _,order in ipairs({"before","after"}) do
    for _,move in ipairs({false,true}) do
        local input=setup()
        local nextInput=CreateFrame("EditBox","FixtureMovedFocus")
        UI.propagate,UI.order=true,order
        key(S.keys.stop)
        input:SetScript("OnKeyDown",function(self)
            if move then nextInput:SetFocus() else self:ClearFocus() end
        end)
        key(S.keys.bootstrapZero)
        assert(#S.stopBootstrapBuffer==1,"same-event focus change duplicated bit")
        key(S.keys.bootstrapZero)
        assert(#S.stopBootstrapBuffer==2,"focus change lost following bit")
        stopPacket(packet(2,"moved-focus"))
        assert(S.ack=="moved-focus")
        assert(input.text=="原有输入 / untouched 123" and input.textWrites==1 and input.textReads==0)
    end
end
''')

    def test_chat_focus_immediately_before_stop_and_focus_switch_between_bits(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
buildUI(); SlashCmdList.WAA("primary")
local input=foreignInput()
UI.focus=nil
ChatEdit_ActivateChat(input)
-- No OnUpdate is allowed between acquiring chat focus and receiving F19.
key(S.keys.stop)
assert(not S.running and DB.run.runPaused,"chat first-frame focus was unhooked")
local raw=packet(2,"immediate-focus")
bits(raw,8)
local nextInput=CreateFrame("EditBox","FixtureNextInput")
nextInput:SetFocus(); pulse()
bits(raw:sub(2)); key(S.keys.bootstrapCommit)
assert(S.ack=="immediate-focus" and UI.focus==nextInput)
assert(calls.buys==0 and calls.quotes==0)
''')

    def test_bad_packets_keep_pause_without_ack_and_normal_keys_are_not_forwarded(self):
        self.check_lua(r'''
local input,clock,calls=setup()
S.ack="previous"
local originalCalls=0
input:SetScript("OnKeyDown",function() originalCalls=originalCalls+1 end)
for _,name in ipairs({S.keys.command,S.keys.action,S.keys.diagnostic,"A","ENTER"}) do key(name) end
assert(S.running and S.ack=="previous" and not S.bootstrapActive and not S.receiving and originalCalls==5)
for _,raw in ipairs({packet(0,"bad"),packet(3,"bad"),packet(2,""),packet(2,"bad|request"),
    packet(2,string.rep("x",65)),packet(2,"valid"):sub(1,-2).."x"}) do
    stopPacket(raw)
    assert(S.ack=="previous" and not S.running and S.automationStopped and DB.run.runPaused)
end
key(S.keys.stop); bits(packet(2,"partial"),7); key(S.keys.bootstrapCommit)
assert(S.ack=="previous" and not S.stopBootstrapActive)
key(S.keys.stop); clock.now=clock.now+4; tick()
assert(not S.stopBootstrapActive and S.ack=="previous")
assert(calls.buys==0 and calls.quotes==0)
unchanged(input)
''')

    def test_hook_failures_are_bounded_and_never_forge_receipt(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
local input=foreignInput()
local attempts=0
input.HookScript=function() attempts=attempts+1; error("fixture unsupported hook") end
buildUI(); SlashCmdList.WAA("primary")
S.ack="previous"
for i=1,10 do pulse() end
stopPacket(packet(2,"unsupported"))
assert(S.ack=="previous" and S.running and not S.stopBootstrapActive)
assert(attempts<=2,"unsupported hook retried without a bound")
assert(calls.buys==0 and calls.quotes==0)
unchanged(input)
''')

    def test_hooks_install_once_and_keep_original_scripts_and_input_state(self):
        self.check_lua(r'''
local input=setup()
local original=function() end
input:SetScript("OnKeyDown",original)
for i=1,50 do pulse() end
assert(input.scripts.OnKeyDown==original)
assert(#input.hooks.OnKeyDown==1 and #input.hooks.OnKeyUp==1)
stopPacket(packet(2,"hook-once"))
assert(S.ack=="hook-once")
unchanged(input)
''')

    def test_normal_bootstrap_retains_up_trigger_and_stop_closes_own_receiver(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
buildUI(); SlashCmdList.WAA("primary")
for _,role in ipairs({"action","command","diagnostic"}) do
    local clicks=UI.frames[UI.bindings[S.keys[role]]].clicks
    assert(clicks.LeftButtonUp and not clicks.LeftButtonDown)
end
key(S.keys.command)
assert(S.bootstrapActive and not S.receiving)
for i=1,128 do key(S.keys.bootstrapZero) end
key(S.keys.bootstrapCommit)
assert(S.receiving and UI.focus==receiverBox and S.receiverReady)
stopPacket(packet(2,"receiver-stop"))
assert(S.ack=="receiver-stop" and not S.receiving and not S.running and not UI.focus)
assert(DB.run.runPaused and calls.buys==0 and calls.quotes==0)
''')

    def test_unobserved_dynamic_input_never_forges_ack_and_next_frame_recovers(self):
        self.check_lua(r'''
local r,clock,calls=startStages()
buildUI(); SlashCmdList.WAA("primary")
local input=foreignInput()
S.ack="previous"
-- An unknown editor created and focused in the same frame has no hook yet.
stopPacket(packet(2,"not-observed"))
assert(S.running and S.ack=="previous" and not S.stopBootstrapActive)
pulse()
stopPacket(packet(2,"observed"))
assert(not S.running and DB.run.runPaused and S.ack=="observed")
unchanged(input)
''')

    def test_absent_partial_hooks_and_modified_keys_do_not_claim_success(self):
        self.check_lua(r'''
for _,kind in ipairs({"absent","partial"}) do
    local r,clock,calls=startStages()
    local input=foreignInput()
    if kind=="absent" then input.HookScript=false
    else
        input.HookScript=function(self,name,fn)
            if name=="OnKeyUp" then error("fixture unavailable key-up") end
            methods.HookScript(self,name,fn)
        end
    end
    buildUI(); SlashCmdList.WAA("primary"); pulse()
    S.ack="previous"
    stopPacket(packet(2,"unsupported"))
    assert(S.running and S.ack=="previous")
    unchanged(input)
end
local input=setup()
IsShiftKeyDown=function() return true end
key(S.keys.stop)
assert(S.running and not S.stopBootstrapActive)
IsShiftKeyDown=function() return false end
stopPacket(packet(2,"plain-key"))
assert(S.ack=="plain-key" and not S.running)
unchanged(input)
''')


if __name__ == "__main__":
    unittest.main()
