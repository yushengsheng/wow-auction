"""Exercise reentry's real Lua module and addon route with inert API fixtures."""
from pathlib import Path
import unittest

from tests import test_market_lua as runtime


ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "addon/WoWAuctionAssist/Reentry.lua"

PRELUDE = r'''
T = {now=100, map=84, x=0.614, y=0.706, combat=false, dead=false, exists=true,
    target=false, player=false, friendly=true, name="拍卖师测试", guid="Creature-0-1-2-3-8661-000123",
    inRange=true, fAction="INTERACTTARGET", macros={}, account=0, character=0,
    bindings={}, frames={}, created=0, forbidden=0}
MAX_ACCOUNT_MACROS, MAX_CHARACTER_MACROS = 120, 18
GetTime=function() return T.now end
GetTimePreciseSec=GetTime
GetServerTime=function() return 1000 end
GetMoney=function() return 1000000 end
GetCurrentKeyBoardFocus=function() return T.focus end
InCombatLockdown=function() return T.combat end
UnitExists=function(unit) if unit=="player" then return T.exists else return T.target end end
UnitIsDeadOrGhost=function() return T.dead end
UnitIsPlayer=function() return T.player end
UnitIsFriend=function() return T.friendly end
UnitName=function() return T.name end
UnitGUID=function() return T.guid end
CheckInteractDistance=function(_, index) assert(index==3); return T.inRange end
GetBindingAction=function(key, overrides)
    if key=="F" then return T.fAction end
    assert(overrides==true)
    for _,bindings in pairs(T.bindings) do
        if bindings[key] then
            if key=="F4" then return "MACRO "..tostring(bindings[key]) end
            if key=="F12" then return "CLICK "..bindings[key]..":LeftButton" end
        end
    end
    return ""
end
C_Map={GetBestMapForUnit=function() return T.map end,
    GetPlayerMapPosition=function() return {GetXY=function() return T.x,T.y end} end}
C_Container={GetContainerNumSlots=function() return 0 end}
C_AuctionHouse={}
IsFalling=function() return false end
GetNumMacros=function() return T.account,T.character end
GetMacroInfo=function(index)
    local entry=T.macros[index]
    if type(index)=="string" then
        for _,value in pairs(T.macros) do if value.name==index then entry=value; break end end
    end
    if entry then return entry.name,1,entry.body end
end
CreateMacro=function(name, icon, body, character)
    T.created=T.created+1
    local index
    if character then T.character=T.character+1; index=MAX_ACCOUNT_MACROS+T.character
    else T.account=T.account+1; index=T.account end
    T.macros[index]={name=name,body=body}
    return index
end
CreateFrame=function(_,name)
    local frame={name=name,scripts={}}
    function frame:RegisterEvent() end
    function frame:RegisterForClicks() end
    function frame:SetScript(event,fn) self.scripts[event]=fn end
    T.frames[name or "main"]=frame
    return frame
end
SetOverrideBindingMacro=function(owner, priority, key, index)
    assert(priority and key=="F4" and T.macros[index])
    T.bindings[owner]=T.bindings[owner] or {}; T.bindings[owner][key]=index
    return true
end
SetOverrideBindingClick=function(owner, priority, key, button)
    assert(priority and key=="F12" and button=="WAA_ReentryStop")
    T.bindings[owner]=T.bindings[owner] or {}; T.bindings[owner][key]=button
    return true
end
ClearOverrideBindings=function(owner) T.bindings[owner]=nil end
local forbidden=function() T.forbidden=T.forbidden+1; error("fixture forbids interactions and trading") end
InteractUnit,InteractTarget,RunMacroText=forbidden,forbidden,forbidden
C_AuctionHouse.StartCommoditiesPurchase=forbidden
C_AuctionHouse.ConfirmCommoditiesPurchase=forbidden
C_AuctionHouse.PostCommodity=forbidden
C_AuctionHouse.CancelAuction=forbidden
'''

FIXTURE = r'''
local R=_G.WAA_Reentry
R.event("PLAYER_ENTERING_WORLD")
local idle={ah=false,blocked=false}
local function ready(request) assert(R.prepare(request or "recover_1",idle)); return R.snapshot() end
local function bound() return T.bindings[T.frames.WAA_ReentryBindings] end
DB={config={budget=100000,interval=180,rules={}},counts={},spent=17,buyCount=2}
S.ah=false
'''

MAILBOX = r'''
T.map=1453; T.target=false
GetPlayerFacing=function() return 3.26 end
AuctionHouseFrame={IsShown=function() return false end}
IsShiftKeyDown=function() return false end
IsAltKeyDown=IsShiftKeyDown; IsControlKeyDown=IsShiftKeyDown
local paused={ah=false,blocked=false,paused=true}
local settings={SoftTargetInteract="0",SoftTargetInteractArc="0",SoftTargetInteractRange="1"}
local writes={}
C_CVar=nil
GetCVar=function(key) return settings[key] end
SetCVar=function(key,value)
    writes[#writes+1]=key
    if #writes==T.failAt then return false end
    settings[key]=tostring(value)
    return true
end
local function check(mode,arc,range)
    assert(settings.SoftTargetInteract==mode and settings.SoftTargetInteractArc==arc
        and settings.SoftTargetInteractRange==range and T.forbidden==0)
end
'''

MAILBOX_TARGET = MAILBOX + r'''
T.name="邮箱"; T.guid="GameObject-0-1-2-3-696264-000123"
UnitIsGameObject=function(unit) return unit==T.mailUnit end
UnitIsInInteractRange=function(unit) return unit==T.mailUnit and T.inRange end
'''

MAILBOX_CURSOR = MAILBOX + r'''
WoWAuctionAssistDB={}
WorldFrame={}
UIParent={GetEffectiveScale=function() return .8 end, GetWidth=function() return 1600 end,
    GetHeight=function() return 1000 end}
T.cursorX=320; T.frame=WorldFrame
GetCursorPosition=function() return T.cursorX,200 end
GetMouseFoci=function() return {T.frame} end
local exists=UnitExists
UnitExists=function(unit) if unit=="mouseover" then return T.player end; return exists(unit) end
Enum={TooltipDataType={Object=5}}
local mailboxTip={type=Enum.TooltipDataType.Object, lines={{leftText="邮箱"}},
    guid="GameObject-0-1-2-3-696264-000123"}
T.tip=mailboxTip
C_TooltipInfo={GetWorldCursor=function() return T.tip end}
local function rightClick() R.event("GLOBAL_MOUSE_DOWN","RightButton") end
'''


@unittest.skipUnless(runtime.DLL.is_file(), "Existing Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
class ReentryLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        runtime.MarketLuaTests.setUpClass.__func__(cls)
        module = "do\n" + MODULE.read_text(encoding="utf-8-sig") + "\nend\n"
        cls.source = PRELUDE + module + cls.source + runtime.MARKET_STATE_FIXTURE + FIXTURE

    def check_lua(self, body):
        state = self.lua.luaL_newstate()
        self.assertTrue(state, "Lua allocation failed")
        try:
            self.lua.luaL_openlibs(state)
            result = self.lua.luaL_loadstring(state, (self.source + body).encode("utf-8"))
            if result == 0:
                result = self.lua.lua_pcall(state, 0, 0, 0)
            if result:
                error = self.lua.lua_tolstring(state, -1, None)
                self.fail(error.decode("utf-8", "replace") if error else f"Lua error {result}")
        finally:
            self.lua.lua_close(state)

    def test_mailbox_interaction_settings_expire_on_show_stop_or_timeout(self):
        self.check_lua(MAILBOX + r'''
for _,finish in ipairs({
    function() R.event("MAIL_SHOW") end, function() R.stop() end,
    function() T.now=T.now+20; R.tick(T.now,paused) end}) do
    assert(R.prepareMailbox(paused))
    check("3","2","10")
    finish()
    check("0","0","1")
end
''')

    def test_mailbox_wait_only_changes_settings_after_pickup_hold_close_and_clear(self):
        self.check_lua(MAILBOX + r'''
R.tick(T.now,paused)
check("0","0","1")
R.awaitMailbox()
R.tick(T.now,{ah=true,paused=true,blocked=false})
T.target=true; R.tick(T.now,paused)
check("0","0","1")
T.target=false; T.focus={}; R.tick(T.now,paused)
check("0","0","1")
T.focus=nil; R.tick(T.now,paused)
check("3","2","10")
R.event("MAIL_SHOW"); R.tick(T.now,paused)
check("0","0","1")
R.awaitMailbox(); R.stop(); R.tick(T.now,paused)
check("0","0","1")
R.awaitMailbox(); T.now=T.now+14; R.tick(T.now,paused)
check("0","0","1")
''')

    def test_mailbox_preserves_sufficient_range_and_user_changes(self):
        self.check_lua(MAILBOX + r'''
for _,range in ipairs({"10","60"}) do
    settings.SoftTargetInteract="0"; settings.SoftTargetInteractRange=range
    assert(R.prepareMailbox(paused))
    check("3","2",range)
    settings.SoftTargetInteract="1"
    R.stop()
    check("1","0",range)
end
for _,key in ipairs(writes) do assert(key~="SoftTargetInteractRange") end
''')

    def test_mailbox_checks_context_before_writing_and_rolls_back_partial_changes(self):
        self.check_lua(MAILBOX + r'''
assert(not R.prepareMailbox(idle))
assert(not R.prepareMailbox({ah=true,blocked=false,paused=true}))
assert(not R.prepareMailbox({ah=false,blocked=true,paused=true}))
T.target=true; assert(not R.prepareMailbox(paused))
T.target=false; assert(#writes==0)
T.failAt=2
local ok,reason=R.prepareMailbox(paused)
assert(ok==false and reason and #writes>=3)
check("0","0","1")
''')

    def test_mailbox_rolls_back_the_value_the_game_actually_applied(self):
        self.check_lua(MAILBOX + r'''
local write=SetCVar
SetCVar=function(key,value)
    return write(key,value=="10" and "8" or value)
end
assert(not R.prepareMailbox(paused))
check("0","0","1")
''')

    def test_mailbox_hard_target_is_distinct_from_the_soft_target(self):
        self.check_lua(MAILBOX + r'''
T.target=true
UnitIsGameObject=function(unit) return unit=="target" end
T.name="邮箱"; T.guid="GameObject-0-1-2-3-696264-000123"
local p=R.snapshot().pickup
assert(p.hardMailbox and not p.mailbox and not p.targetFree)
T.name="其他"; assert(not R.snapshot().pickup.hardMailbox)
T.name="邮箱"; T.guid="GameObject-0-1-2-3-696265-000123"
assert(not R.snapshot().pickup.hardMailbox)
T.guid="GameObject-0-1-2-3-696264-000123"
UnitIsGameObject=function() return false end
assert(not R.snapshot().pickup.hardMailbox)
''')

    def test_mailbox_only_in_range_is_temporary_even_when_other_settings_are_ready(self):
        self.check_lua(MAILBOX + r'''
settings.SoftTargetInteract="3"; settings.SoftTargetInteractArc="2"; settings.SoftTargetInteractRange="10"
settings.SoftTargetInteractOnlyInRange="0"
for _,finish in ipairs({function() R.event("MAIL_SHOW") end, function() R.stop() end}) do
    R.awaitMailbox(); R.tick(T.now,paused)
    assert(settings.SoftTargetInteractOnlyInRange=="1")
    finish()
    assert(settings.SoftTargetInteractOnlyInRange=="0")
    check("3","2","10")
end
''')

    def test_mailbox_requires_confirmed_range_for_each_target_when_available(self):
        self.check_lua(MAILBOX_TARGET + r'''
for _,unit in ipairs({"softinteract","target"}) do
    T.mailUnit=unit; T.target=unit=="target"
    T.inRange=true
    local p=R.snapshot().pickup
    assert(p.mailbox==(unit=="softinteract") and p.hardMailbox==T.target)
    T.inRange=false; p=R.snapshot().pickup
    assert(not p.mailbox and not p.hardMailbox)
    T.inRange=nil; p=R.snapshot().pickup
    assert(not p.mailbox and not p.hardMailbox)
end
''')

    def test_soft_target_event_only_publishes_mailbox_transitions_during_pickup(self):
        self.check_lua(MAILBOX_TARGET + r'''
local function changed() return R.event("PLAYER_SOFT_INTERACT_CHANGED") end
T.mailUnit="softinteract"; assert(not changed())
T.mailUnit=nil
R.awaitMailbox(); R.tick(T.now,paused)
T.mailUnit="softinteract"; T.inRange=false; assert(not changed())
T.inRange=true; assert(changed()==true)
assert(not changed())
T.mailUnit=nil; assert(changed()==true)
assert(not changed())
R.stop()
T.mailUnit="softinteract"; assert(not changed())
''')

    def test_mailbox_facing_requires_observed_success_and_same_position(self):
        self.check_lua(MAILBOX_TARGET + r'''
R.awaitMailbox(); R.tick(T.now,paused)
R.event("MAIL_SHOW")
assert(not R.snapshot().pickup.preferredFacing)
R.awaitMailbox(); R.tick(T.now,paused)
T.mailUnit="softinteract"; assert(R.snapshot().pickup.mailbox)
R.stop(); R.event("MAIL_SHOW")
assert(not R.snapshot().pickup.preferredFacing)
T.mailUnit=nil
R.awaitMailbox(); R.tick(T.now,paused)
T.mailUnit="softinteract"; assert(R.snapshot().pickup.mailbox)
assert(not R.snapshot().pickup.preferredFacing)
R.event("MAIL_SHOW")
T.mailUnit=nil; GetPlayerFacing=function() return 1.2 end
R.awaitMailbox(); R.tick(T.now,paused)
assert(R.snapshot().pickup.preferredFacing==3.26)
T.x=T.x+0.002
assert(not R.snapshot().pickup.preferredFacing and T.forbidden==0)
''')

    def test_manual_mailbox_click_saves_scaled_point_and_rechecks_after_camera_change(self):
        self.check_lua(MAILBOX_CURSOR + r'''
rightClick()
assert(not WoWAuctionAssistDB.mailboxPoint)
T.tip=nil; R.event("MAIL_SHOW")
local saved=WoWAuctionAssistDB.mailboxPoint
assert(saved.left==.25 and saved.top==.75 and not R.snapshot().pickup.point)
T.tip=mailboxTip
R.awaitMailbox(); R.tick(T.now,paused)
local p=R.snapshot().pickup.point
assert(p.left==.25 and p.top==.75 and p.here and p.hit)
R.stop()
GetPlayerFacing=function() return 1.2 end
T.tip=nil
R.awaitMailbox(); R.tick(T.now,paused)
p=R.snapshot().pickup.point
assert(p.here and not p.hit)
T.tip=mailboxTip; assert(R.snapshot().pickup.point.hit)
T.cursorX=640
p=R.snapshot().pickup.point
assert(not p.here and not p.hit and T.forbidden==0)
''')

    def test_view_requires_explicit_calibration_and_replays_only_after_alignment(self):
        self.check_lua(MAILBOX_CURSOR + r'''
local saved, restored, heading, zoom=0,0,1.6,22
GetPlayerFacing=function() return heading end
GetCameraZoom=function() return zoom end
SaveView=function(slot) assert(slot==5); saved=saved+1 end
SetView=function(slot) assert(slot==5); restored=restored+1; zoom=22 end
print=function() end
rightClick(); R.event("MAIL_SHOW"); assert(saved==0)
R.armMailboxView(); rightClick(); R.event("MAIL_SHOW")
assert(saved==1 and WoWAuctionAssistDB.mailboxPoint.view==5)
heading=.5; zoom=17; T.cursorX=640
rightClick(); R.event("MAIL_SHOW")
assert(saved==1 and WoWAuctionAssistDB.mailboxPoint.left==.25)
UIParent.GetWidth=function() return 2000 end
R.awaitMailbox(); R.tick(T.now,paused); R.tick(T.now,paused)
local p=R.snapshot().pickup.point
assert(restored==0 and p.facing==1.6 and p.top==.75 and math.abs(p.left-.3)<.00001)
heading=1.6; R.tick(T.now,paused)
assert(restored==1 and not R.snapshot().pickup.point.cameraReady)
T.now=T.now+1; R.tick(T.now,paused)
assert(R.snapshot().pickup.point.cameraReady and restored==1 and zoom==22)
R.stop(); assert(not R.snapshot().pickup.point)
''')

    def test_fresh_install_rebuilds_view_without_writing_a_preset_and_stops_tilt(self):
        self.check_lua(MAILBOX_CURSOR + r'''
local zoom, centered, stopped, heading = 14,0,0,2.8
local timers={}
C_Timer={After=function(delay, callback) timers[delay]=callback end}
GetPlayerFacing=function() return heading end
GetCameraZoom=function() return zoom end
CameraZoomOut=function(amount) zoom=zoom+amount end
CenterCamera=function() centered=centered+1 end
SaveView=function() T.forbidden=T.forbidden+1 end
SetView=SaveView
local speed
MoveViewUpStart=function(s) speed=s end
MoveViewUpStop=function() stopped=stopped+1 end
settings.cameraPitchMoveSpeed="45"; settings.TurnSpeed="100"
settings.cameraFov="90"
R.awaitMailbox(); R.tick(T.now,paused)
local p=R.snapshot().pickup
assert(not p.viewSaved and not p.point.cameraReady and p.turnSpeed==100 and centered==0)
heading=p.point.facing
R.tick(T.now,paused)
assert(centered==1 and zoom==22 and not R.snapshot().pickup.point.cameraReady)
T.now=T.now+1; R.tick(T.now,paused); timers[0]()
assert(math.abs(speed*45*1.2-22.853054)<.001)
T.now=T.now+1.2; timers[1.2]()
assert(stopped==1 and not R.snapshot().pickup.point.cameraReady)
T.now=T.now+.3
p=R.snapshot().pickup.point
assert(p.cameraReady and math.abs(p.left-.42317)<.001 and math.abs(p.top-.55263)<.001)
settings.cameraFov="75"
assert(R.snapshot().pickup.point.left<p.left and R.snapshot().pickup.point.top>p.top)
R.stop()
R.awaitMailbox(); R.tick(T.now,paused)
T.now=T.now+1; R.tick(T.now,paused); timers[0]()
R.stop(); timers[1.2]()
assert(stopped==2 and not R.snapshot().pickup.point and not WoWAuctionAssistDB.mailboxPoint)
assert(centered==2 and T.forbidden==0 and #writes==0)
''')

    def test_mailbox_point_rejects_ui_player_missing_or_wrong_object(self):
        self.check_lua(MAILBOX_CURSOR + r'''
local function rejected()
    rightClick(); R.event("MAIL_SHOW")
    assert(not WoWAuctionAssistDB.mailboxPoint)
end
T.frame={}; rejected()
T.frame=WorldFrame; T.player=true; rejected()
T.player=false; T.tip=nil; rejected()
T.tip=mailboxTip; T.tip.guid="GameObject-0-1-2-3-696265-000123"; rejected()
''')

    def test_scaled_small_window_rounding_still_requires_the_world_mailbox(self):
        self.check_lua(MAILBOX_CURSOR + r'''
WoWAuctionAssistDB.mailboxPoint={left=.3717803015,top=.5685907714}
UIParent.GetEffectiveScale=function() return 1 end
UIParent.GetWidth=function() return 959.6041 end
UIParent.GetHeight=function() return 768 end
local y=184.4763
GetCursorPosition=function() return 150/404*959.6041,(1-y/323)*768 end
R.awaitMailbox(); R.tick(T.now,paused)
assert(R.snapshot().pickup.point.hit)
T.player=true; assert(not R.snapshot().pickup.point.hit)
T.player=false; y=y+1
assert(not R.snapshot().pickup.point.here and not R.snapshot().pickup.point.hit)
''')

    def test_unconfirmed_mailbox_click_does_not_replace_saved_point(self):
        self.check_lua(MAILBOX_CURSOR + r'''
rightClick(); R.event("MAIL_SHOW")
T.cursorX=640
R.event("GLOBAL_MOUSE_DOWN","LeftButton"); R.event("MAIL_SHOW")
assert(WoWAuctionAssistDB.mailboxPoint.left==.25)
rightClick(); T.cursorX=800; R.event("MAIL_SHOW")
assert(WoWAuctionAssistDB.mailboxPoint.left==.25)
rightClick()
assert(WoWAuctionAssistDB.mailboxPoint.left==.25)
T.now=T.now+3; R.event("MAIL_SHOW")
assert(WoWAuctionAssistDB.mailboxPoint.left==.25)
''')

    def test_pickup_only_accepts_the_visible_auctionator_search_and_known_empty_target(self):
        self.check_lua(r'''
T.map=1453
GetPlayerFacing=function() return 3.26 end
AuctionHouseFrame={IsShown=function() return true end}
local box={}
AuctionatorShoppingFrame={SearchOptions={SearchString=box},IsVisible=function() return true end}
T.focus=box
assert(R.snapshot().pickup.searchFocused)
T.focus={}; assert(not R.snapshot().pickup.searchFocused)
T.focus=box; AuctionatorShoppingFrame.IsVisible=function() return false end
assert(not R.snapshot().pickup.searchFocused)
T.target=nil; assert(R.snapshot().pickup.targetFree)
T.target=true; assert(not R.snapshot().pickup.targetFree)
UnitExists=function() error("target unavailable") end
assert(not R.snapshot().pickup.targetFree)
''')

    def test_snapshot_requires_world_known_position_and_plain_inputs(self):
        self.check_lua(r'''
local value=R.snapshot()
assert(value.version==1 and value.inWorld and value.safePosition and value.alive)
assert(value.mapId==84 and value.x==0.614 and value.y==0.706 and value.targetKey=="F4")
assert(not value.focused and not value.inCombat and value.interactKeyValid and not value.targetAuctioneer)
T.map=1453; assert(R.snapshot().safePosition)
T.map=85; assert(not R.snapshot().safePosition and not R.prepare("wrongmap",idle))
T.map=84; T.x=0.635; assert(not R.snapshot().safePosition)
T.x=0.624; T.y=0.716; assert(R.snapshot().safePosition)
T.x=0.614; T.y=0.706; T.map=nil; assert(not R.snapshot().safePosition)
T.map=84; T.x=0/0; assert(not R.snapshot().safePosition)
T.x=0.614; T.y=nil; assert(not R.snapshot().safePosition)
T.y=0.706
issecretvalue=function(value) return value==T.x end
assert(not R.snapshot().safePosition and not R.prepare("secret",idle))
issecretvalue=nil
R.event("PLAYER_LEAVING_WORLD"); assert(not R.snapshot().inWorld and not R.prepare("loading",idle))
''')

    def test_target_must_be_friendly_npc_with_auctioneer_name(self):
        self.check_lua(r'''
T.target=true
local value=R.snapshot()
assert(value.targetAuctioneer and value.targetInRange and value.targetNpcId==8661)
T.inRange=nil; assert(R.snapshot().targetAuctioneer and not R.snapshot().targetInRange)
T.inRange=true; T.player=true; assert(not R.snapshot().targetAuctioneer)
T.player=false; T.friendly=false; assert(not R.snapshot().targetAuctioneer)
T.friendly=true; T.name="旅店老板"; assert(not R.snapshot().targetAuctioneer)
T.name="拍卖师测试"; T.guid="Player-1-2"; assert(not R.snapshot().targetAuctioneer)
T.guid=nil; assert(not R.snapshot().targetAuctioneer)
T.guid="Creature-0-1-2-3-8661-000123"
issecretvalue=function(value) return value==T.name end
assert(not R.snapshot().targetAuctioneer)
''')

    def test_prepare_binds_real_exact_macro_and_only_owns_temporary_keys(self):
        self.check_lua(r'''
local unrelated={}; T.bindings[unrelated]={F7="unchanged"}
local value=ready()
assert(value.readyRequest=="recover_1" and value.readyRemaining==8 and value.targetBound)
assert(T.created==1 and T.macros[1].name=="WAA拍卖" and T.macros[1].body=="/tar 拍卖师")
assert(bound().F4==1 and bound().F12=="WAA_ReentryStop" and T.forbidden==0)
assert(T.bindings[unrelated].F7=="unchanged")
R.stop(); assert(not bound() and T.bindings[unrelated].F7=="unchanged")
assert(R.snapshot().readyRequest=="" and R.snapshot().readyRemaining==0)
''')

    def test_target_retry_before_the_auction_ui_loads_needs_verified_absence(self):
        self.check_lua(r'''
T.map=1453
AuctionHouseFrame=nil
T.target=nil
local frame=ready()
assert(not frame.pickup and frame.targetFree and frame.targetBindingVerified)
T.target=true; assert(not R.snapshot().targetFree)
UnitExists=function() error("not available") end
assert(not R.snapshot().targetFree)
''')

    def test_target_binding_is_revalidated_while_waiting_for_the_auctioneer(self):
        self.check_lua(r'''
assert(ready().targetBindingVerified)
local body = T.macros[1].body
T.macros[1].body = "/tar other"
assert(not R.snapshot().targetBound and not R.snapshot().targetBindingVerified)
T.macros[1].body = body
assert(R.snapshot().targetBound)
local getter = GetBindingAction
GetBindingAction = function(key, ...) if key == "F4" then return "MACRO 2" end; return getter(key, ...) end
assert(not R.snapshot().targetBound and not R.snapshot().targetBindingVerified)
''')

    def test_reuses_exact_existing_macro_without_overwriting(self):
        self.check_lua(r'''
T.account=1; T.character=1
T.macros[1]={name="WAA拍卖",body="/say preserve"}
T.macros[121]={name="我的目标",body="/tar 拍卖师"}
ready(); assert(bound().F4==121 and T.created==0 and T.macros[1].body=="/say preserve")
''')

    def test_game_added_trailing_line_endings_are_accepted_and_preserved(self):
        self.check_lua(r'''
local create=CreateMacro
for index,suffix in ipairs({"\n", "\r", "\r\n", "\n\r\n"}) do
    R.stop(); T.macros={}; T.account=0; T.character=0
    CreateMacro=function(...)
        local slot=create(...)
        T.macros[slot].body=T.macros[slot].body..suffix
        return slot
    end
    ready("created_"..index)
    assert(T.macros[1].body=="/tar 拍卖师"..suffix and bound().F4==1)
    R.stop(); local count=T.created
    ready("reused_"..index)
    assert(T.created==count and T.macros[1].body=="/tar 拍卖师"..suffix)
end
assert(T.forbidden==0)
''')

    def test_macro_normalization_rejects_extra_commands_or_other_whitespace(self):
        self.check_lua(r'''
for index,body in ipairs({
    "/tar 拍卖师\n/say extra\n", "/tar 拍卖师\r\n/cast spell\r\n",
    "\n/tar 拍卖师\n", "/tar 拍卖师 \n", "/tar 拍卖师\t\n",
    "/tar 拍卖师\n \n", "/tar 拍卖师\0\n"}) do
    T.macros={[1]={name="WAA拍卖",body=body}}; T.account=1
    assert(not R.prepare("reject_"..index,idle) and not bound())
    assert(T.macros[1].body==body and T.created==0)
end
''')

    def test_name_collision_or_full_slots_refuse_creation(self):
        self.check_lua(r'''
T.account=1; T.macros[1]={name="WAA拍卖",body="/say preserve"}
assert(not R.prepare("collision",idle) and T.created==0 and not bound())
assert(T.macros[1].body=="/say preserve")
MAX_ACCOUNT_MACROS=1; MAX_CHARACTER_MACROS=1; T.character=1
T.macros[1]={name="a",body="/say a"}; T.macros[2]={name="b",body="/say b"}
assert(not R.prepare("full",idle) and T.created==0 and not bound())
''')

    def test_falls_back_to_character_macro_when_account_slots_full(self):
        self.check_lua(r'''
MAX_ACCOUNT_MACROS=1; MAX_CHARACTER_MACROS=1; T.account=1
T.macros[1]={name="a",body="/say a"}
ready(); assert(T.created==1 and T.macros[2].body=="/tar 拍卖师" and bound().F4==2)
''')

    def test_missing_macro_apis_or_invalid_created_body_never_claim_ready(self):
        self.check_lua(r'''
local create=CreateMacro; CreateMacro=nil
assert(not R.prepare("missing",idle) and T.created==0)
CreateMacro=function() return nil end
assert(not R.prepare("nilcreate",idle))
CreateMacro=function() T.macros[1]={name="WAA拍卖",body="/say changed"}; return 1 end
assert(R.prepare("wrongbody",idle) and not bound().F4 and R.snapshot().readyRequest=="")
T.now=101; R.tick(T.now,idle)
assert(not bound() and R.snapshot().preparingRequest=="" and R.snapshot().error~="")
GetMacroInfo=nil; CreateMacro=create
assert(not R.prepare("nogetter",idle) and T.created==0)
assert(R.snapshot().readyRequest=="" and T.forbidden==0)
''')

    def test_binding_false_error_secret_or_unbound_nil_are_not_success(self):
        self.check_lua(r'''
local original=SetOverrideBindingMacro
for _, mode in ipairs({"false","nil_unbound","error","secret"}) do
    SetOverrideBindingMacro=function(owner,...)
        if mode=="nil_unbound" then return nil end
        original(owner,...)
        if mode=="false" then return false
        elseif mode=="error" then error("rejected") else return "hidden" end
    end
    issecretvalue=function(value) return value=="hidden" end
    assert(not R.prepare("bind_"..mode,idle))
    assert(not bound() and R.snapshot().readyRequest=="")
end
issecretvalue=nil; SetOverrideBindingMacro=original; SetOverrideBindingClick=function() return false end
assert(not R.prepare("stopkeyfailed",idle) and not bound())
SetOverrideBindingMacro=nil; assert(not R.prepare("noapi",idle))
''')

    def test_void_binding_return_requires_matching_override_readback(self):
        self.check_lua(r'''
local target,stop=SetOverrideBindingMacro,SetOverrideBindingClick
SetOverrideBindingMacro=function(...) target(...) end
SetOverrideBindingClick=function(...) stop(...) end
ready("void_ok"); assert(bound().F4==1 and R.snapshot().readyRequest=="void_ok")
R.stop()
local getter=GetBindingAction
GetBindingAction=function(key,...) if key=="F4" then return "MACRO 2" end; return getter(key,...) end
assert(not R.prepare("wrongtarget",idle) and not bound())
GetBindingAction=function(key,...) if key=="F12" then return "CLICK OtherButton:LeftButton" end; return getter(key,...) end
assert(not R.prepare("wrongstop",idle) and not bound())
GetBindingAction=function(key,...) if key=="F4" then return "secret-binding" end; return getter(key,...) end
issecretvalue=function(value) return value=="secret-binding" end
assert(not R.prepare("secretbinding",idle) and not bound())
''')

    def test_name_macro_readback_is_only_accepted_for_verified_same_body(self):
        self.check_lua(r'''
local getter=GetBindingAction
GetBindingAction=function(key,...)
    if key=="F4" then return "MACRO WAA拍卖" end
    return getter(key,...)
end
ready("named"); R.stop()
local macroInfo=GetMacroInfo
GetMacroInfo=function(index)
    if index=="WAA拍卖" then return "WAA拍卖",1,"/say unrelated" end
    return macroInfo(index)
end
assert(not R.prepare("ambiguous",idle) and not bound())
''')

    def test_new_macro_waits_for_later_frame_before_target_binding(self):
        self.check_lua(r'''
local getter=GetMacroInfo
GetMacroInfo=function(index)
    if T.now<100.4 then return nil end
    return getter(index)
end
command("WAA1|async|REOPENAH",true,true)
local value=R.snapshot()
assert(S.ack=="async" and S.error=="" and value.error=="" and value.preparingRequest=="async")
assert(value.readyRequest=="" and not value.targetBound and bound().F12 and not bound().F4)
T.now=100.2; R.tick(T.now,idle)
assert(R.snapshot().readyRequest=="" and not bound().F4)
T.now=100.4; R.tick(T.now,idle)
assert(R.snapshot().readyRequest=="async" and R.snapshot().readyRemaining==8 and bound().F4==1)
assert(R.snapshot().preparingRequest=="" and T.created==1 and T.forbidden==0)
''')

    def test_unverified_new_macro_times_out_or_stops_without_target_binding(self):
        self.check_lua(r'''
GetMacroInfo=function() return nil end
local function pending(request)
    T.macros={}; T.account=0; T.character=0
    assert(R.prepare(request,idle) and bound().F12 and not bound().F4)
end
pending("timeout"); T.now=101; R.tick(T.now,idle)
assert(R.snapshot().error~="" and R.snapshot().readyRequest=="" and R.snapshot().preparingRequest=="" and not bound())
pending("f12"); T.frames.WAA_ReentryStop.scripts.OnClick()
assert(R.snapshot().preparingRequest=="" and not bound())
pending("stop"); R.stop(); assert(R.snapshot().preparingRequest=="" and not bound())
pending("leave"); R.event("PLAYER_LEAVING_WORLD")
assert(R.snapshot().preparingRequest=="" and not bound())
R.event("PLAYER_ENTERING_WORLD"); pending("changed")
R.tick(T.now,{ah=false,blocked=true}); assert(not bound() and R.snapshot().readyRequest=="")
assert(T.forbidden==0)
''')

    def test_pending_macro_secret_or_late_match_never_binds_target(self):
        self.check_lua(r'''
local getter=GetMacroInfo
GetMacroInfo=function() return nil end
assert(R.prepare("secret_pending",idle))
GetMacroInfo=function() return "WAA拍卖",1,"secret-body" end
issecretvalue=function(value) return value=="secret-body" end
R.tick(T.now,idle); assert(not bound() and R.snapshot().readyRequest=="" and R.snapshot().error~="")
issecretvalue=nil; T.macros={}; T.account=0
GetMacroInfo=function() return nil end
assert(R.prepare("late",idle))
GetMacroInfo=getter; T.now=101.1; R.tick(T.now,idle)
assert(not bound() and R.snapshot().readyRequest=="" and R.snapshot().error~="")
''')

    def test_rejects_unknown_unsafe_or_focused_state_before_creating_macro(self):
        self.check_lua(r'''
for _, change in ipairs({
    function() T.dead=true end, function() T.combat=true end, function() T.exists=nil end,
    function() T.focus={} end, function() T.fAction="JUMP" end}) do
    change(); assert(not R.prepare("unsafe",idle))
    T.dead=false; T.combat=false; T.exists=true; T.focus=nil; T.fAction="INTERACTTARGET"
end
GetCurrentKeyBoardFocus=nil; assert(not R.prepare("unknownfocus",idle))
assert(not R.prepare("busy",{ah=false,blocked=true}))
assert(not R.prepare("open",{ah=true,blocked=false}))
assert(not R.prepare("badcontext",{}) and not R.prepare("bad request",idle))
assert(T.created==0 and not bound() and T.forbidden==0)
''')

    def test_target_match_restores_keys_but_keeps_request_until_deadline(self):
        self.check_lua(r'''
ready(); T.target=true; R.event("PLAYER_TARGET_CHANGED")
local value=R.snapshot()
assert(not bound() and not value.targetBound and value.readyRequest=="recover_1" and value.readyRemaining==8)
T.now=107.9; R.tick(T.now,idle); assert(R.snapshot().readyRequest=="recover_1")
T.now=108; R.tick(T.now,idle); assert(R.snapshot().readyRequest=="" and not bound())
assert(T.forbidden==0)
''')

    def test_stop_f12_leave_world_and_unsafe_tick_restore_bindings(self):
        self.check_lua(r'''
ready(); T.frames.WAA_ReentryStop.scripts.OnClick()
assert(not bound() and R.snapshot().readyRequest=="")
ready(); R.event("PLAYER_LEAVING_WORLD"); assert(not bound() and not R.snapshot().inWorld)
R.event("PLAYER_ENTERING_WORLD"); ready(); R.tick(T.now,{ah=true,blocked=false}); assert(not bound())
ready(); T.focus={}; R.tick(T.now,idle); assert(not bound() and R.snapshot().readyRequest=="")
T.focus=nil; ready(); T.x=0; R.tick(T.now,idle); assert(not bound())
T.x=0.614; ready(); R.event("PLAYER_REGEN_DISABLED"); assert(not bound())
''')

    def test_failed_binding_restore_is_retried_without_restoring_ready_nonce(self):
        self.check_lua(r'''
ready(); local clear=ClearOverrideBindings
ClearOverrideBindings=function() error("locked") end
assert(not R.stop() and bound() and R.snapshot().readyRequest=="" and R.snapshot().targetBound)
ClearOverrideBindings=clear; R.tick(T.now,idle)
assert(not bound() and not R.snapshot().targetBound)
''')

    def test_command_is_strict_and_preserves_run_money_and_cursor(self):
        self.check_lua(r'''
DB.run={id="kept-run",startRequest="first",runningIntent=true,cursorItemId=3371,spentBase=4}
DB.scanCycle={id=7,nextDue=1200}; S.running=true; S.currentItem=3371
local run,cycle=DB.run,DB.scanCycle
command("WAA1|badfields|REOPENAH|extra",true,true)
assert(T.created==0 and S.ack~="badfields")
command("WAA1|reopen|REOPENAH",true,true)
assert(S.ack=="reopen" and R.snapshot().readyRequest=="reopen" and S.error=="")
assert(DB.run==run and DB.scanCycle==cycle and DB.spent==17 and DB.buyCount==2)
assert(DB.run.cursorItemId==3371 and S.currentItem==3371 and S.running and T.forbidden==0)
local value=snapshot(); assert(value.telemetry.reentryVersion==1 and value.reentry.readyRequest=="reopen")
''')

    def test_command_rejects_transactions_unknown_pending_and_other_modules(self):
        self.check_lua(r'''
local blockers={
    function() DB.transaction={} end, function() DB.unknown=true end,
    function() S.pending={} end, function() S.op={} end, function() S.send={} end,
    function() S.scanActive=true end, function() S.armed="1" end,
    function() marketFixtureState().status="scanning" end,
    function() Mail={busy=function() return true end} end,
    function() Merchant={busy=function() return true end} end}
for index,block in ipairs(blockers) do
    block(); command("WAA1|blocked_"..index.."|REOPENAH",true,true)
    assert(R.snapshot().readyRequest=="" and not bound() and T.created==0)
    DB.transaction=nil; DB.unknown=nil; S.pending=nil; S.op=nil; S.send=nil
    S.scanActive=false; S.armed=nil; marketFixtureState().status="idle"; Mail=nil; Merchant=nil
end
''')

    def test_main_hold_stops_reentry_without_replacing_run(self):
        self.check_lua(r'''
DB.run={id="kept-run",startRequest="first",runningIntent=true,cursorItemId=3371,spentBase=4,
    boughtBase={},buyCountBase=0}
S.running=true
command("WAA1|reopen|REOPENAH",true,true); assert(bound())
command("WAA1|hold|HOLD|kept-run",true,true)
assert(not bound() and R.snapshot().readyRequest=="" and DB.run.id=="kept-run")
assert(DB.run.cursorItemId==3371 and DB.spent==17 and DB.buyCount==2 and DB.run.runPaused)
''')
