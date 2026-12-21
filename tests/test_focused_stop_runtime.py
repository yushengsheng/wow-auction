"""Native Lua regression for EditBox keyboard precedence and stop-only routing."""
import unittest

import tests.test_market_lua as base
from tests.test_buy_stages_lua import FIXTURE
from tests.test_fair_scheduling import HELPERS
from tests.test_stop_keys_lua import KEYS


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
        # Keep scenario locals outside the Lua 5.1 chunk shared by the addon and fixtures.
        scenario = "\n(function()\n" + body + "\nend)()\n"
        base.MarketLuaTests().check_lua(HELPERS + FIXTURE + KEYS + NATIVE_KEYS + scenario)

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

    def test_timed_gold_hold_prepares_mailbox_only_at_a_safe_boundary(self):
        for phase, request, opcode, ready in (("interval", "gold_abc", 2, True),
                                              ("interval", "ordinary", 2, False),
                                              ("scanning", "gold_abc", 2, False),
                                              ("interval", "gold_abc", 1, False)):
            with self.subTest(phase=phase, request=request, opcode=opcode):
                self.check_lua(r'''
local visits=0
Reentry={stop=function() end, snapshot=function() end, tick=function() end,
    event=function() end, awaitMailbox=function() visits=visits+1 end}
local input=setup("primary",true)
S.pending, S.op, S.send, S.armed, S.scanActive = nil,nil,nil,nil,false
''' + f'''
S.phase="{phase}"
stopPacket(packet({opcode},"{request}"))
assert(snapshot().telemetry.moneyHoldReady == {str(ready).lower()})
assert(visits=={int(ready)})
unchanged(input)
''')

    def test_only_a_confirmed_pickup_hold_prepares_the_mailbox(self):
        for case in ("pause", "end", "invalid", "pickup"):
            with self.subTest(case=case):
                self.check_lua(f'local case="{case}"\n' + r'''
local visits=0
Reentry={stop=function() end, snapshot=function() end, tick=function() end,
    event=function() end, awaitMailbox=function() visits=visits+1 end}
local input=setup("primary",true)
local run=DB.run
if case~="pause" then S.pickupWait={id=3371,quantity=1,deadline=999} end
key(S.keys.stop)
assert(not S.pickupWait and not S.running and run.runPaused and visits==0)
bits(packet(case=="end" and 1 or 2,"hold-"..case))
if case=="invalid" then key(S.keys.bootstrapZero) end
key(S.keys.bootstrapCommit)
assert(not S.stopPickupRun and visits==(case=="pickup" and 1 or 0),case)
unchanged(input)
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
assert(S.running and S.ack=="previous" and S.bootstrapActive and not S.receiving and originalCalls==5)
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
for _,role in ipairs({"command","diagnostic"}) do
    local clicks=UI.frames[UI.bindings[S.keys[role]]].clicks
    assert(clicks.LeftButtonUp and not clicks.LeftButtonDown)
end
assert(UI.frames[UI.bindings[S.keys.action]].clicks.LeftButtonDown and UI.frames[UI.bindings[S.keys.action]].clicks.LeftButtonUp)
key(S.keys.command)
assert(S.bootstrapActive and not S.receiving)
for i=1,128 do key(S.keys.bootstrapZero) end
key(S.keys.bootstrapCommit)
assert(S.receiving and UI.focus==receiverBox and S.receiverReady)
stopPacket(packet(2,"receiver-stop"))
assert(S.ack=="receiver-stop" and not S.receiving and not S.running and not UI.focus)
assert(DB.run.runPaused and calls.buys==0 and calls.quotes==0)
''')

    def test_focused_normal_bootstrap_acquires_receiver_without_editing_foreign_text(self):
        self.check_lua(r'''
local input=setup()
assert(not snapshot().telemetry.uiBusy and not snapshot().manualBusy)
key(S.keys.command)
assert(S.bootstrapActive and UI.focus==input)
for i=1,128 do key(S.keys.bootstrapZero) end
key(S.keys.bootstrapCommit)
assert(S.receiving and S.receiverReady and UI.focus==receiverBox and not snapshot().telemetry.uiBusy)
assert(input.text=="原有输入 / untouched 123" and input.textWrites==1 and input.textReads==0 and input.focusClears==1)
local wire="WAA1|focus-packet|CHALLENGE|"..string.rep("a",32)
receiverBox:SetText("WAA2CMD|"..S.receiverNonce.."|"..#wire.."|"..adler32(wire).."|"..wire)
receiverBox.scripts.OnEnterPressed(receiverBox)
assert(S.challenge==string.rep("a",32) and not S.receiving and UI.focus==input)
assert(input.text=="原有输入 / untouched 123" and input.textWrites==1 and input.textReads==0)
''')

    def test_receiver_keyup_outside_enumeration_allows_consecutive_config_stop_packets(self):
        self.check_lua(r'''
(function()
    for i=1,8192 do CreateFrame("Frame","FixturePreexisting"..i) end
    local r,clock,calls=startStages()
    buildUI(); SlashCmdList.WAA("primary")
    stopPacket(packet(1,"initial-stop"))
    assert(not S.running and S.ack=="initial-stop")
    local generation=0
    for index,operation in ipairs({"CONFIG|180|0|","STOP","CONFIG|180|0|","STOP"}) do
        key(S.keys.command)
        assert(S.bootstrapActive and #S.bootstrapBuffer==0)
        local nonce=string.rep(index%2==0 and "a" or "5",32)
        for char in nonce:gmatch(".") do
            local digit=tonumber(char,16)
            for shift=3,0,-1 do key(math.floor(digit/2^shift)%2==0 and S.keys.bootstrapZero or S.keys.bootstrapOne) end
        end
        assert(#S.bootstrapBuffer==128 and not S.receiving)
        key(S.keys.bootstrapCommit)
        assert(S.receiving and S.receiverReady and UI.focus==receiverBox and S.receiverNonce==nonce)
        assert(not focusStop.down[S.keys.bootstrapCommit],"receiver consumed commit key-up without releasing dispatch lock")
        assert(S.transportGeneration>generation)
        generation=S.transportGeneration
        local request="repeat-"..index
        local wire="WAA1|"..request.."|"..operation
        receiverBox:SetText("WAA2CMD|"..nonce.."|"..#wire.."|"..adler32(wire).."|"..wire)
        script(receiverBox,"OnEnterPressed")
        assert(S.ack==request and not S.receiving and not S.receiverReady and not UI.focus)
        assert(not S.bootstrapActive and not S.stopBootstrapActive and not S.running)
    end
    key(S.keys.command)
    for i=1,128 do key(S.keys.bootstrapZero) end
    key(S.keys.bootstrapCommit)
    assert(S.receiving and S.receiverReady)
    stopPacket(packet(1,"receiver-immediate-stop"))
    assert(S.ack=="receiver-immediate-stop" and not S.receiving and not S.running)
    assert(calls.buys==0 and calls.quotes==0)
end)()
''')

    def test_closed_nonce_retires_commit_lock_when_focus_change_consumes_keyup(self):
        for mode in ("primary", "fallback"):
            for order in ("before", "after"):
                with self.subTest(mode=mode, order=order):
                    self.check_lua(r'''
(function()
    local r,clock,calls=startStages(); buildUI(); SlashCmdList.WAA("MODE")
    UI.order="ORDER"; stopPacket(packet(1,"initial-stop"))
    -- Every physical key has an up message. When down transfers focus, the
    -- UI consumes that up before either the old binding or new EditBox script.
    local physicalCommitUps=0
    key=function(name)
        local input=UI.focus; local propagate=not input or UI.propagate
        if propagate and UI.order=="before" then binding(name,true) end
        script(input,"OnKeyDown",name)
        if propagate and UI.order=="after" then binding(name,true) end
        if name==S.keys.bootstrapCommit then physicalCommitUps=physicalCommitUps+1 end
        if UI.focus==input then
            script(UI.focus,"OnKeyUp",name)
            if not UI.focus or UI.propagate then binding(name,false) end
        end
    end
    for index=1,8 do
        key(S.keys.command); for i=1,128 do key(S.keys.bootstrapZero) end; key(S.keys.bootstrapCommit)
        assert(S.receiving and S.receiverReady,"closed previous nonce blocked the next complete nonce")
        assert(snapshot().telemetry.bootstrapCommitLocked)
        local generation=S.transportGeneration
        binding(S.keys.bootstrapCommit,true)
        assert(S.transportGeneration==generation and S.receiving)
        local wire="WAA1|read-"..index.."|CONFIG|180|0|"
        receiverBox:SetText("WAA2CMD|"..S.receiverNonce.."|"..#wire.."|"..adler32(wire).."|"..wire)
        script(receiverBox,"OnEnterPressed")
        assert(S.ack=="read-"..index and not S.receiving and not snapshot().telemetry.bootstrapCommitLocked)
        assert(snapshot().telemetry.commitCloseReleases==index)
    end
    assert(physicalCommitUps==8 and calls.buys==0 and calls.quotes==0)
end)()
'''.replace("MODE", mode).replace("ORDER", order))

    def test_receiver_timeout_cancel_and_invalid_packet_release_only_its_commit_lock(self):
        for ending in ("timeout", "cancel", "invalid"):
            with self.subTest(ending=ending):
                self.check_lua(r'''
(function()
    local input,clock,calls=setup()
    key(S.keys.command); for i=1,128 do key(S.keys.bootstrapZero) end
    script(input,"OnKeyDown",S.keys.bootstrapCommit)
    assert(S.receiving and snapshot().telemetry.bootstrapCommitLocked)
    local generation=S.transportGeneration
    binding(S.keys.bootstrapCommit,true); script(receiverBox,"OnKeyDown",S.keys.bootstrapCommit)
    assert(S.receiving and S.transportGeneration==generation)
    if "ENDING"=="timeout" then clock.now=S.receiverDeadline; tick()
    elseif "ENDING"=="cancel" then script(receiverBox,"OnEscapePressed")
    else receiverBox:SetText("invalid fixture packet"); script(receiverBox,"OnEnterPressed") end
    assert(not S.receiving and not snapshot().telemetry.bootstrapCommitLocked and S.commitCloseReleases==1)
    local ack=S.ack
    script(input,"OnKeyUp",S.keys.bootstrapCommit); binding(S.keys.bootstrapCommit,false)
    assert(S.ack==ack and calls.buys==0 and calls.quotes==0)
    assert(S.commitFocusUps>=1 and S.commitBindingUps>=1)
end)()
'''.replace("ENDING", ending))

    def test_delayed_commit_keyup_does_not_release_held_trade_action_or_submit_again(self):
        self.check_lua(r'''
(function()
    local input,clock,calls=setup()
    key(S.keys.command); for i=1,128 do key(S.keys.bootstrapZero) end
    script(input,"OnKeyDown",S.keys.bootstrapCommit)
    closeReceiver("fixture completed nonce",true)
    assert(not snapshot().telemetry.bootstrapCommitLocked)
    arm(); script(input,"OnKeyDown",S.keys.action)
    assert(calls.quotes==1 and focusStop.down[S.keys.action])
    onEvent("COMMODITY_PRICE_UPDATED",8,24); arm()
    script(input,"OnKeyUp",S.keys.bootstrapCommit); binding(S.keys.bootstrapCommit,false)
    assert(focusStop.down[S.keys.action])
    script(input,"OnKeyDown",S.keys.action); binding(S.keys.action,true)
    assert(calls.buys==0)
    script(input,"OnKeyUp",S.keys.action); binding(S.keys.action,false)
    key(S.keys.action); assert(calls.buys==1 and DB.transaction)
    script(input,"OnKeyUp",S.keys.bootstrapCommit); binding(S.keys.bootstrapCommit,false)
    assert(calls.buys==1)
end)()
''')

    def test_bootstrap_diagnostics_keep_partial_timeout_and_completed_counts(self):
        self.check_lua(r'''
(function()
    local r,clock,calls=startStages()
    buildUI(); SlashCmdList.WAA("primary")
    local initial=snapshot().telemetry
    assert(initial.bootstrapBits==0 and initial.stopBootstrapBits==0 and initial.lastBootstrapBits==0 and initial.lastStopBits==0)
    assert(initial.receiverKeyUpInstalled and not initial.bootstrapCommitLocked)
    assert(not initial.modifierDown.shift and not initial.modifierDown.control and not initial.modifierDown.alt)
    key(S.keys.command); for i=1,17 do key(S.keys.bootstrapZero) end
    assert(snapshot().telemetry.bootstrapBits==17 and snapshot().telemetry.lastBootstrapBits==0)
    clock.now=S.bootstrapDeadline; tick()
    local timed=snapshot().telemetry
    assert(timed.bootstrapBits==0 and timed.lastBootstrapBits==17 and timed.reject=="bootstrap_timeout")
    key(S.keys.command); for i=1,128 do key(S.keys.bootstrapZero) end
    key(S.keys.bootstrapCommit)
    local ready=snapshot().telemetry
    assert(ready.receiverReady and ready.bootstrapBits==0 and ready.lastBootstrapBits==128 and not ready.bootstrapCommitLocked)
    local raw=packet(2,"diag-stop")
    stopPacket(raw)
    local stopped=snapshot().telemetry
    assert(stopped.stopBootstrapBits==0 and stopped.lastStopBits==#raw*8 and stopped.lastBootstrapBits==128)
    key(S.keys.stop); bits(packet(2,"partial"),9)
    assert(snapshot().telemetry.stopBootstrapBits==9)
    clock.now=S.stopBootstrapDeadline; tick()
    assert(snapshot().telemetry.stopBootstrapBits==0 and snapshot().telemetry.lastStopBits==9)
    assert(calls.buys==0 and calls.quotes==0)
end)()
''')

    def test_diagnostics_report_commit_lock_and_modifiers_without_changing_routes(self):
        self.check_lua(r'''
(function()
    local input=setup()
    key(S.keys.command)
    for i=1,128 do key(S.keys.bootstrapZero) end
    script(input,"OnKeyDown",S.keys.bootstrapCommit)
    assert(S.receiving and snapshot().telemetry.bootstrapCommitLocked)
    script(receiverBox,"OnKeyUp",S.keys.bootstrapCommit)
    assert(not snapshot().telemetry.bootstrapCommitLocked)
    closeReceiver("fixture diagnostic",true)
    IsShiftKeyDown=function() return true end
    IsControlKeyDown=function() return false end
    IsAltKeyDown=function() return true end
    local value=snapshot().telemetry
    assert(value.modifierDown.shift and not value.modifierDown.control and value.modifierDown.alt)
    local before=S.ack
    key(S.keys.stop)
    assert(S.ack==before and not S.stopBootstrapActive)
    IsShiftKeyDown=function() return false end; IsAltKeyDown=function() return false end
    stopPacket(packet(2,"plain-stop")); assert(S.ack=="plain-stop")
end)()
''')

    def test_consuming_and_propagating_editboxes_route_exact_armed_actions_once(self):
        for propagation in (False, True):
            for order in ("before", "after"):
                with self.subTest(propagation=propagation, order=order):
                    self.check_lua(r'''
(function()
    local input,clock,calls=setup()
    UI.propagate,UI.order=PROPAGATE,"ORDER"
    local pending,notify=S.pending,S.notify
    key(S.keys.action)
    assert(S.pending==pending and S.notify==notify and calls.quotes==0 and calls.buys==0)
    arm(); key(S.keys.action)
    assert(S.op and S.op.kind=="quote" and calls.quotes==1 and calls.buys==0)
    onEvent("COMMODITY_PRICE_UPDATED",8,24)
    local confirmation=S.pending
    assert(confirmation and confirmation.kind=="confirm" and not S.armed)
    notify=S.notify; key(S.keys.action)
    assert(S.pending==confirmation and S.notify==notify and calls.buys==0)
    arm(); key(S.keys.action)
    assert(DB.transaction and DB.transaction.kind=="buy" and calls.quotes==1 and calls.buys==1)
    key(S.keys.action); assert(calls.buys==1)
    unchanged(input)
end)()
'''.replace("PROPAGATE", str(propagation).lower()).replace("ORDER", order))

    def test_action_repeat_down_and_duplicate_up_never_submit_a_second_action(self):
        self.check_lua(r'''
(function()
    local input,clock,calls=setup()
    UI.propagate,UI.order=true,"after"
    arm()
    for i=1,4 do script(input,"OnKeyDown",S.keys.action); binding(S.keys.action,true) end
    assert(calls.quotes==1 and calls.buys==0 and focusStop.down[S.keys.action])
    onEvent("COMMODITY_PRICE_UPDATED",8,24)
    assert(S.pending.kind=="confirm")
    arm()
    script(input,"OnKeyDown",S.keys.action); binding(S.keys.action,true)
    assert(calls.buys==0,"held physical key submitted a freshly armed confirmation")
    script(input,"OnKeyUp",S.keys.action); binding(S.keys.action,false); binding(S.keys.action,false)
    assert(not focusStop.down[S.keys.action] and calls.buys==0)
    key(S.keys.action)
    assert(calls.buys==1 and DB.transaction)
    unchanged(input)
end)()
''')

    def test_action_route_preserves_arm_session_expiry_generation_and_budget_guards(self):
        mutations = ("S.armed=nil", "S.armed='stale-action'", "S.armedSession='old-session'",
                     "S.armedUntil=clock.now-1", "S.pending.generation=S.generation-1",
                     "DB.config.budget=0", "GetMoney=function() return 0 end")
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                self.check_lua(r'''
(function()
    local input,clock,calls=setup()
    arm()
    MUTATION
    key(S.keys.action)
    assert(calls.quotes==0 and calls.buys==0 and not DB.transaction)
    unchanged(input)
end)()
'''.replace("MUTATION", mutation))

    def test_stopped_and_emergency_hold_packets_revoke_focused_action_authority(self):
        for opcode in (1, 2):
            with self.subTest(opcode=opcode):
                self.check_lua(r'''
(function()
    local input,clock,calls=setup()
    arm(); key(S.keys.action); onEvent("COMMODITY_PRICE_UPDATED",8,24)
    arm(); local old=S.pending.actionId
    -- The desktop F12 channel delivers the same stop-only packet as pause.
    stopPacket(packet(OPCODE,"focus-emergency"))
    assert(not S.running and not S.pending and not S.armed and S.ack=="focus-emergency")
    S.armed,S.armedSession,S.armedUntil=old,S.session,clock.now+5
    key(S.keys.action)
    assert(calls.quotes==1 and calls.buys==0 and not DB.transaction)
    assert(UI.bindings.F12==nil)
    unchanged(input)
end)()
'''.replace("OPCODE", str(opcode)))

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
