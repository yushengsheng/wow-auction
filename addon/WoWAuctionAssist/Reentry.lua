-- Auctioneer targeting, verified mailbox interaction and camera calibration.
local Reentry = {}
_G.WAA_Reentry = Reentry
local TARGET_KEY, MACRO_NAME, MACRO_BODY = "F4", "WAA拍卖", "/tar 拍卖师"
local DURATION = 8
local state = {inWorld=false, request="", untilTime=0, error="", bound=false}
local owner, stopButton

local function plain(value)
    if type(issecretvalue) ~= "function" then return true end
    local ok, hidden = pcall(issecretvalue, value)
    return ok and hidden == false
end

local function safe(fn, ...)
    if type(fn) ~= "function" then return nil end
    local ok, a, b, c = pcall(fn, ...)
    if ok then return a, b, c end
end

local function number(value, low, high)
    return plain(value) and type(value) == "number" and value == value
        and value >= low and value <= high
end

local function integer(value, low, high)
    return number(value, low, high) and value == math.floor(value)
end

local function truth(value, expected)
    return plain(value) and type(value) == "boolean" and value == expected
end

local function position()
    if type(C_Map) ~= "table" then return nil end
    local mapId = safe(C_Map.GetBestMapForUnit, "player")
    if not integer(mapId, 1, 1000000) then return nil end
    local point = safe(C_Map.GetPlayerMapPosition, mapId, "player")
    if not plain(point) or type(point) ~= "table" or type(point.GetXY) ~= "function" then return mapId end
    local x, y = safe(point.GetXY, point)
    if not number(x, 0, 1) or not number(y, 0, 1) then return mapId end
    return mapId, x, y
end

local function target()
    if not truth(safe(UnitExists, "target"), true) or not truth(safe(UnitIsPlayer, "target"), false)
        or not truth(safe(UnitIsFriend, "player", "target"), true) then return false, false end
    local name, guid = safe(UnitName, "target"), safe(UnitGUID, "target")
    if not plain(name) or type(name) ~= "string" or not name:find("拍卖师", 1, true)
        or not plain(guid) or type(guid) ~= "string" or not guid:match("^Creature%-") then return false, false end
    local id = tonumber(guid:match("^Creature%-%d+%-%d+%-%d+%-%d+%-(%d+)%-"))
    if not integer(id, 1, 2147483647) then id = nil end
    return true, truth(safe(CheckInteractDistance, "target", 3), true), id
end

local function mailboxGuid(guid)
    return plain(guid) and type(guid) == "string"
        and guid:match("^GameObject%-%d+%-%d+%-%d+%-%d+%-696264%-") ~= nil
end

local function mailboxTarget(unit)
    -- A game object can be the soft target while UnitExists("softinteract") is false.
    if not truth(safe(UnitIsGameObject, unit), true) then return false end
    local name, guid = safe(UnitName, unit), safe(UnitGUID, unit)
    return plain(name) and name == "邮箱" and mailboxGuid(guid)
        and (not UnitIsInInteractRange or truth(safe(UnitIsInInteractRange, unit), true))
end

local mailSettings, mailDeadline, mailSearch, lastMailbox
local pendingPoint, saveViewUntil
-- Stormwind mailbox top in the reference viewport. Other installations need
-- neither this account's SavedVariables nor a populated camera slot.
local stormwindView = {left=.40168371, top=.55263155, aspect=1.250376,
    facing=1.59630668, zoom=22, pitch=37.853054, fov=90}

local function setting(key)
    local value = safe(C_CVar and C_CVar.GetCVar or GetCVar, key)
    if plain(value) and type(value) == "string" then return tonumber(value) end
end

function Reentry.armMailboxView()
    if mailSearch or not state.inWorld or safe(InCombatLockdown) ~= false then return end
    saveViewUntil = GetTime() + 90
    print("请在90秒内右键打开邮箱顶部，成功后将保存为第5镜头。")
end

-- A manual right click is a calibration only if the game actually opens mail.
-- Use client-area ratios, never desktop pixels or the position of a floating label.
local function cursorPoint()
    local x, y = safe(GetCursorPosition)
    local scale = safe(UIParent and UIParent.GetEffectiveScale, UIParent)
    local width = safe(UIParent and UIParent.GetWidth, UIParent)
    local height = safe(UIParent and UIParent.GetHeight, UIParent)
    if not number(scale, .05, 10) or not number(width, 1, 100000) or not number(height, 1, 100000)
        or not number(x, 0, width*scale) or not number(y, 0, height*scale) then return end
    return x/(width*scale), 1-y/(height*scale), width/height, width*scale, height*scale
end

local function atPoint(x, y, left, top, width, height)
    -- A 404 x 323 client can report a 960 x 768 UI. Allow for rounding in
    -- both spaces, capped at three UI pixels even on a large display.
    return left and math.abs(left-x) <= math.min(.004, 3/width)
        and math.abs(top-y) <= math.min(.004, 3/height)
end

local function overMailbox()
    local frames = safe(GetMouseFoci)
    if type(frames) ~= "table" or frames[1] and frames[1] ~= WorldFrame then return false end
    local ok, unit = pcall(UnitExists, "mouseover")
    if not ok or not plain(unit) or unit and not mailboxTarget("mouseover") then return false end
    local tip = safe(C_TooltipInfo and C_TooltipInfo.GetWorldCursor)
    if not tip or not plain(tip.type) or tip.type ~= Enum.TooltipDataType.Object then return false end
    local first = tip.lines and tip.lines[1]
    if not first or not plain(first.leftText) or first.leftText ~= "邮箱" then return false end
    if not plain(tip.guid) then return false end
    return not tip.guid or mailboxGuid(tip.guid)
end

local function observeClick(button)
    pendingPoint = nil
    if button ~= "RightButton" or mailSearch or not state.inWorld then return end
    local map, x, y = position()
    if map ~= 1453 or not x or (x-.614423)^2 + (y-.705438)^2 > .004^2 then return end
    local left, top, aspect = cursorPoint()
    if left then pendingPoint = {left=left, top=top, aspect=aspect, at=safe(GetTime), hit=overMailbox()} end
end

local function confirmClick(now)
    local point = pendingPoint
    pendingPoint = nil
    if not point or not point.at or not now or now < point.at or now-point.at > 2 or not WoWAuctionAssistDB then return end
    local left, top, _, width, height = cursorPoint()
    if atPoint(point.left, point.top, left, top, width, height) and (point.hit or overMailbox()) then
        local facing, zoom = safe(GetPlayerFacing), safe(GetCameraZoom)
        local old = WoWAuctionAssistDB.mailboxPoint
        local save = saveViewUntil and now <= saveViewUntil
        if not save and type(old) == "table" and old.view == 5 then return end
        if save then
            saveViewUntil = nil
            if not number(facing,0,math.pi*2) or not number(zoom,0,100) or safe(InCombatLockdown) ~= false then return end
            local ok, result = pcall(SaveView, 5)
            if not ok or result == false then print("游戏未能保存邮箱镜头。"); return end
            print("邮箱位置及第5镜头已记录。")
        end
        WoWAuctionAssistDB.mailboxPoint = {left=point.left, top=point.top, aspect=point.aspect,
            facing=number(facing,0,math.pi*2) and facing or nil, zoom=number(zoom,0,100) and zoom or nil,
            view=save and 5 or nil, fov=setting("cameraFov")}
    end
end

local function savedPoint()
    local point = WoWAuctionAssistDB and WoWAuctionAssistDB.mailboxPoint
    if (type(point) ~= "table" or point.view ~= 5) and type(CenterCamera) == "function"
        and type(GetCameraZoom) == "function" and type(MoveViewUpStart) == "function"
        and type(MoveViewUpStop) == "function" and C_Timer and C_Timer.After then
        return stormwindView
    end
    if type(point) ~= "table" or not number(point.left, .001, .999) or not number(point.top, .001, .999) then return end
    return point
end

local function mailboxPoint()
    local point = savedPoint()
    if not point then return end
    local left, top, aspect, width, height = cursorPoint()
    -- Preserve distance from the optical centre in units of viewport height.
    local scale, fov = 1, setting("cameraFov")
    if number(point.fov, 30, 150) and number(fov, 30, 150) then
        scale = math.tan(math.rad(point.fov/2)) / math.tan(math.rad(fov/2))
    end
    local horizontal = aspect and number(point.aspect, .2, 8) and point.aspect/aspect or 1
    local x, y = .5 + (point.left-.5)*scale*horizontal, .5 + (point.top-.5)*scale
    local here = atPoint(x, y, left, top, width, height)
    local zoom = safe(GetCameraZoom)
    local zoomOK = not number(point.zoom,0,100) or number(zoom,0,100) and math.abs(zoom-point.zoom) <= .1
    local restored = point.view ~= 5 and point ~= stormwindView
        or mailSearch and mailSearch.viewReadyAt and GetTime() >= mailSearch.viewReadyAt
    return {left=x, top=y, here=here==true, hit=here and overMailbox() or false,
        facing=point.facing, zoom=zoom, desiredZoom=point.zoom, cameraReady=zoomOK and restored == true}
end

local function stopTilt()
    if mailSearch and mailSearch.tilting then
        safe(MoveViewUpStop)
        mailSearch.tilting = nil
    end
end

-- CenterCamera settles at 15 degrees on Infinite. Prime the input at zero
-- before rotating so an old frame interval cannot be applied to the first turn.
local function restoreStormwindView(search, now)
    local speed = setting("cameraPitchMoveSpeed")
    search.viewReadyAt = math.huge
    if not number(speed, 1, 720) or not pcall(CenterCamera) then return end
    search.centeredAt = now + .8
    search.speed = (stormwindView.pitch-15) / (1.2*speed)
end

local function tiltCamera(search)
    search.centeredAt = nil
    if not pcall(MoveViewUpStart, 0) then return end
    search.tilting = true
    C_Timer.After(0, function()
        if search ~= mailSearch or not search.tilting then return end
        C_Timer.After(1.2, function()
            if search ~= mailSearch or not search.tilting then return end
            stopTilt()
            search.viewReadyAt = GetTime() + .25
        end)
        MoveViewUpStart(search.speed)
    end)
end

local function restoreCamera(now)
    local point = savedPoint()
    if not point or not number(point.zoom,0,100) then return end
    local facing = safe(GetPlayerFacing)
    if number(point.facing,0,math.pi*2) and (not number(facing,0,math.pi*2)
        or math.abs((point.facing-facing+math.pi)%(math.pi*2)-math.pi) > .04) then return end
    if point == stormwindView then
        if not mailSearch.viewReadyAt then restoreStormwindView(mailSearch, now) end
        if mailSearch.centeredAt and now >= mailSearch.centeredAt then tiltCamera(mailSearch) end
    elseif point.view == 5 and not mailSearch.viewReadyAt then
        local ok, result = pcall(SetView, 5)
        if not ok or result == false then
            state.error = "游戏未能恢复第5镜头。"
            mailSearch.viewReadyAt = math.huge
            return
        end
        mailSearch.viewReadyAt = now + .8
        mailSearch.nextZoom = mailSearch.viewReadyAt
        return
    end
    if mailSearch.nextZoom and now < mailSearch.nextZoom then return end
    local zoom = safe(GetCameraZoom)
    if not number(zoom,0,100) or math.abs(zoom-point.zoom) <= .1 then return end
    if (mailSearch.zoomTries or 0) >= 2 then return end
    mailSearch.zoomTries = (mailSearch.zoomTries or 0) + 1
    mailSearch.nextZoom = now + 1.5
    safe(zoom < point.zoom and CameraZoomOut or CameraZoomIn, math.abs(zoom-point.zoom))
end

local function setSetting(key, value)
    safe(C_CVar and C_CVar.SetCVar or SetCVar, key, tostring(value))
    return setting(key)
end

local function restoreMailbox()
    stopTilt()
    mailSearch = nil
    if not mailSettings then return true end
    for key, change in pairs(mailSettings) do
        local current = setting(key)
        -- Do not undo a setting the player changed while we were waiting.
        if current and (current ~= change.applied or setSetting(key, change.original) == change.original) then
            mailSettings[key] = nil
        end
    end
    if next(mailSettings) then return false end
    mailSettings, mailDeadline = nil, nil
    return true
end

local function boundTo(key, expected)
    local action = safe(GetBindingAction, key, true)
    return plain(action) and action == expected
end

local function auctionSearchFocused(auction, focus)
    if focus == nil then return false end
    if auction.SearchBar and focus == auction.SearchBar.SearchBox then return true end
    -- Auctionator focuses its unnamed search box when the Shopping tab opens.
    local shopping = _G.AuctionatorShoppingFrame
    local options = shopping and shopping.SearchOptions
    return options ~= nil and focus == options.SearchString and truth(safe(shopping.IsVisible, shopping), true)
end

local function targetFree()
    -- UnitExists can return nil for an empty target. API failures are not an empty target.
    local ok, exists = pcall(UnitExists, "target")
    return ok and plain(exists) and (exists == false or exists == nil)
end

local function pickupState(focus, x, y)
    local auction = _G.AuctionHouseFrame
    local facing = safe(GetPlayerFacing)
    local shown = auction and safe(auction.IsShown, auction)
    if not number(facing, 0, 2 * math.pi) or not plain(shown) or type(shown) ~= "boolean" then return nil end
    local mode, arc, range = setting("SoftTargetInteract"), setting("SoftTargetInteractArc"), setting("SoftTargetInteractRange")
    local onlyInRange = setting("SoftTargetInteractOnlyInRange")
    local free, soft, hard = targetFree(), mailboxTarget("softinteract"), mailboxTarget("target")
    local preferred
    if lastMailbox and (x-lastMailbox.x)^2 + (y-lastMailbox.y)^2 <= 0.0003^2 then
        preferred = lastMailbox.facing
    end
    local calibrated = savedPoint()
    if mailSearch and not shown and not focus and free and soft and not calibrated then
        mailSearch.candidate = {x=x, y=y, facing=facing, at=safe(GetTime)}
    end
    return {version=1, facing=facing, auctionShown=shown,
        searchFocused=shown and auctionSearchFocused(auction, focus),
        targetFree=free, mailbox=soft, hardMailbox=hard, preferredFacing=preferred,
        viewSaved=calibrated and calibrated.view == 5 or false,
        point=mailSearch and not shown and safe(mailboxPoint) or nil,
        turnSpeed=mailSearch and setting("TurnSpeed") or nil,
        softMode=mode, softArc=arc, softRange=range, onlyInRange=onlyInRange,
        mailReady=mode == 3 and arc == 2 and range ~= nil and range >= 10 and (onlyInRange == nil or onlyInRange == 1),
        idle=not state.bound and not state.preparing and state.request == ""
            and truth(safe(IsShiftKeyDown), false) and truth(safe(IsAltKeyDown), false)
            and truth(safe(IsControlKeyDown), false),
        escapeValid=boundTo("ESCAPE", "TOGGLEGAMEMENU"),
        interactValid=boundTo("F", "INTERACTTARGET"),
        leftValid=boundTo("LEFT", "TURNLEFT"), rightValid=boundTo("RIGHT", "TURNRIGHT")}
end

local function targetMacro(body)
    -- GetMacroInfo may append line endings even when CreateMacro received none.
    return plain(body) and type(body) == "string" and body:gsub("[\r\n]+$", "") == MACRO_BODY
end

local function targetBindingValid(index)
    if not index then return false end
    local action = safe(GetBindingAction, TARGET_KEY, true)
    local name, _, body = safe(GetMacroInfo, index)
    if not plain(action) or not plain(name) or type(name) ~= "string" or not targetMacro(body) then return false end
    if action == "MACRO " .. tostring(index) then return true end
    if action ~= "MACRO " .. name then return false end
    local _, _, namedBody = safe(GetMacroInfo, name)
    return targetMacro(namedBody)
end

function Reentry.snapshot()
    local mapId, x, y = position()
    local safePosition = (mapId == 84 or mapId == 1453) and x ~= nil and y ~= nil
        and (x - 0.614)^2 + (y - 0.706)^2 <= 0.02^2 or false
    local focus, focusKnown
    if type(GetCurrentKeyBoardFocus) == "function" then
        local ok, value = pcall(GetCurrentKeyBoardFocus)
        focusKnown, focus = ok and plain(value), value
    end
    local auctioneer, inRange, npcId = target()
    local pickup
    if mapId == 1453 and safePosition and focusKnown then pickup = safe(pickupState, focus, x, y) end
    local action = safe(GetBindingAction, "F")
    local now = safe(GetTime)
    local remaining = number(now, 0, math.huge) and math.max(0, state.untilTime - now) or 0
    local bound = targetBindingValid(state.targetIndex)
    -- The auction UI can be loaded on demand after the first interaction.
    local free = bound and not auctioneer and targetFree()
    return {version=1, inWorld=state.inWorld == true, safePosition=safePosition,
        mapId=mapId or 0, x=x, y=y, pickup=pickup,
        inCombat=not truth(safe(InCombatLockdown), false),
        alive=truth(safe(UnitExists, "player"), true) and truth(safe(UnitIsDeadOrGhost, "player"), false),
        focused=not focusKnown or focus ~= nil,
        targetAuctioneer=auctioneer, targetInRange=inRange, targetNpcId=npcId,
        interactKeyValid=plain(action) and action == "INTERACTTARGET" or false,
        readyRequest=remaining > 0 and state.request or "", readyRemaining=remaining, targetBound=bound,
        targetBindingVerified=bound, targetFree=free,
        preparingRequest=state.preparing and state.preparing.request or "",
        targetKey=TARGET_KEY, error=state.error}
end

local function release()
    if not state.bound then return true end
    if not owner or type(ClearOverrideBindings) ~= "function" then
        state.error = "临时目标按键恢复接口不可用。"; return false
    end
    local ok, result = pcall(ClearOverrideBindings, owner)
    if not ok or not plain(result) or result == false then state.error = "临时目标按键恢复失败。"; return false end
    state.bound, state.targetIndex = false, nil
    return true
end

function Reentry.stop(reason)
    state.request, state.untilTime, state.preparing = "", 0, nil
    local restored = restoreMailbox()
    if not release() then return false end
    if not restored then state.error = "邮箱交互设置尚未恢复。"; return false end
    if reason then state.error = reason end
    return true
end

local function macro()
    if type(GetNumMacros) ~= "function" or type(GetMacroInfo) ~= "function" then
        return nil, "游戏宏接口不可用。"
    end
    local accountLimit = integer(MAX_ACCOUNT_MACROS, 1, 1000) and MAX_ACCOUNT_MACROS or 120
    local characterLimit = integer(MAX_CHARACTER_MACROS, 1, 1000) and MAX_CHARACTER_MACROS or 18
    local account, character = safe(GetNumMacros)
    if not integer(account, 0, accountLimit) or not integer(character, 0, characterLimit) then
        return nil, "游戏宏数量无法核验。"
    end
    local collision = false
    for _, range in ipairs({{1, account}, {accountLimit + 1, accountLimit + character}}) do
        for index = range[1], range[2] do
            local name, _, body = safe(GetMacroInfo, index)
            if not plain(name) or not plain(body) or type(name) ~= "string" or type(body) ~= "string" then
                return nil, "游戏宏内容无法核验。"
            end
            if targetMacro(body) then return index end
            if name == MACRO_NAME then collision = true end
        end
    end
    if collision then return nil, "同名目标宏已有其他内容，请保留并另行处理。" end
    if account == accountLimit and character == characterLimit then return nil, "游戏宏槽已满，未覆盖已有宏。" end
    if type(CreateMacro) ~= "function" then return nil, "创建游戏宏接口不可用。" end
    local index = safe(CreateMacro, MACRO_NAME, "INV_Misc_QuestionMark", MACRO_BODY, account == accountLimit)
    if not integer(index, 1, accountLimit + characterLimit) then return nil, "创建目标宏失败。" end
    local name, _, body = safe(GetMacroInfo, index)
    if not plain(name) or not plain(body) then return nil, "新建目标宏内容无法核验。" end
    return index, nil, name ~= MACRO_NAME or not targetMacro(body)
end

local function reject(message) state.error = message; return false, message end

local function bindingOwner()
    if not owner then owner = safe(CreateFrame, "Frame", "WAA_ReentryBindings", UIParent) end
    if not owner then return reject("临时目标按键无法创建。") end
    if not stopButton then
        stopButton = safe(CreateFrame, "Button", "WAA_ReentryStop", UIParent)
        if not stopButton or type(stopButton.SetScript) ~= "function" or type(stopButton.RegisterForClicks) ~= "function" then
            return reject("临时停止按键无法创建。")
        end
        stopButton:RegisterForClicks("AnyUp")
        stopButton:SetScript("OnClick", function() Reentry.stop() end)
    end
    return true
end

local function bindStop()
    state.bound = true
    local ok, accepted = pcall(SetOverrideBindingClick, owner, true, "F12", "WAA_ReentryStop", "LeftButton")
    local action = safe(GetBindingAction, "F12", true)
    if not ok or not plain(accepted) or accepted == false
        or not plain(action) or action ~= "CLICK WAA_ReentryStop:LeftButton" then
        local restored = Reentry.stop()
        return reject(restored and "临时停止按键未获游戏确认。" or state.error)
    end
    return true
end

local function bind(request, index, now)
    if not bindingOwner() then return false, state.error end
    state.bound = true
    local ok, accepted = pcall(SetOverrideBindingMacro, owner, true, TARGET_KEY, index)
    if not ok or not plain(accepted) or accepted == false or not targetBindingValid(index) then
        local restored = Reentry.stop()
        return reject(restored and "临时目标按键未获游戏确认。" or state.error)
    end
    state.targetIndex = index
    if not bindStop() then return false, state.error end
    state.request, state.untilTime, state.error = request, now + DURATION, ""
    return true
end

local function eligible(value, context)
    return value.inWorld and value.alive and not value.inCombat and value.safePosition
        and not value.focused and value.interactKeyValid
        and (context == nil or plain(context) and type(context) == "table"
            and truth(context.ah, false) and truth(context.blocked, false))
end

-- The existing auction hold identifies a pickup visit, including older desktop clients.
function Reentry.awaitMailbox()
    local now = safe(GetTime)
    if number(now, 0, math.huge) then
        mailSearch = {untilTime=now + 12, selected=false, waiting=true}
    end
end

function Reentry.prepareMailbox(context)
    local value, now = Reentry.snapshot(), safe(GetTime)
    local pickup = value.pickup
    if not context or not context.paused or not eligible(value, context) or not pickup or not pickup.idle
        or not pickup.targetFree or pickup.auctionShown or mailSettings or not number(now, 0, math.huge) then
        return false, "取件状态已变化，未调整交互设置。"
    end
    if pickup.point or pickup.mailbox or pickup.hardMailbox or pickup.mailReady then return true end
    if not pickup.softMode or not pickup.softArc or not pickup.softRange then
        return false, "游戏未提供完整的交互键设置。"
    end
    mailSettings, mailDeadline = {}, now + 12
    local function apply(key, old, desired)
        if old == desired then return true end
        local applied = setSetting(key, desired)
        if applied ~= old then mailSettings[key] = {original=old, applied=applied or desired} end
        return applied == desired
    end
    if not apply("SoftTargetInteract", pickup.softMode, 3)
        or not apply("SoftTargetInteractArc", pickup.softArc, 2)
        or pickup.onlyInRange ~= nil and not apply("SoftTargetInteractOnlyInRange", pickup.onlyInRange, 1)
        or not apply("SoftTargetInteractRange", pickup.softRange, math.max(10, pickup.softRange)) then
        restoreMailbox()
        return false, "交互设置未生效，请检查游戏中的交互键设置。"
    end
    return true
end

function Reentry.prepare(request, context)
    if not Reentry.stop() then return false, state.error end
    if not plain(request) or type(request) ~= "string" or #request > 64 or not request:match("^[A-Za-z0-9_-]+$") then
        return reject("恢复请求编号无效。")
    end
    if not context or not eligible(Reentry.snapshot(), context) then
        return reject("拍卖操作、角色位置、生命、战斗、F键或输入焦点不满足恢复条件。")
    end
    if type(CreateFrame) ~= "function" or type(SetOverrideBindingMacro) ~= "function" or type(SetOverrideBindingClick) ~= "function"
        or type(ClearOverrideBindings) ~= "function" then return reject("临时目标按键接口不可用。") end
    local now = safe(GetTime)
    if not number(now, 0, math.huge) or now == math.huge then return reject("游戏时间不可用。") end
    local index, err, waiting = macro()
    if not index then return reject(err) end
    if waiting then
        if not bindingOwner() or not bindStop() then return false, state.error end
        state.preparing, state.error = {request=request, index=index, untilTime=now + 1}, ""
        return true
    end
    return bind(request, index, now)
end

function Reentry.tick(_, context)
    if mailSearch and context then
        local now = safe(GetTime)
        if not now or now >= mailSearch.untilTime or not context.paused or context.blocked then
            restoreMailbox()
        elseif not context.ah and targetFree() and safe(GetCurrentKeyBoardFocus) == nil
            and safe(AuctionHouseFrame and AuctionHouseFrame.IsShown, AuctionHouseFrame) == false then
            if mailSearch.waiting then
                mailSearch.waiting = false
                local ok, reason = Reentry.prepareMailbox(context)
                if not ok then state.error = reason; restoreMailbox(); return end
            end
            if mailSearch and savedPoint() and safe(InCombatLockdown) == false then restoreCamera(now) end
        end
    end
    if mailSettings then
        local now = safe(GetTime)
        if not now or now >= mailDeadline or context and (context.ah or context.blocked or not context.paused) then
            restoreMailbox()
        end
    end
    if state.preparing then
        local pending, value = state.preparing, Reentry.snapshot()
        local now = safe(GetTime)
        if not eligible(value, context) or not number(now, 0, math.huge) or now == math.huge then
            Reentry.stop("目标宏准备期间角色状态或操作状态已变化。")
        elseif type(GetMacroInfo) ~= "function" then Reentry.stop("游戏宏接口不可用。")
        else
            local name, _, body = safe(GetMacroInfo, pending.index)
            if not plain(name) or not plain(body) then Reentry.stop("新建目标宏内容无法核验。")
            elseif now > pending.untilTime then Reentry.stop("新建目标宏内容未在1秒内完成核验。")
            elseif name == MACRO_NAME and targetMacro(body) then
                state.preparing = nil
                bind(pending.request, pending.index, now)
            elseif now >= pending.untilTime then Reentry.stop("新建目标宏内容未在1秒内完成核验。") end
        end
        return
    end
    if state.request == "" then
        if state.bound then release() end
        return
    end
    local value = Reentry.snapshot()
    if value.readyRemaining <= 0 or not value.inWorld or not value.alive or value.inCombat
        or not value.safePosition or value.focused or not value.interactKeyValid
        or context and (context.ah or context.blocked) then Reentry.stop()
    elseif value.targetAuctioneer then release() end
end

function Reentry.event(name, kind)
    if name == "GLOBAL_MOUSE_DOWN" then
        safe(observeClick, kind)
    elseif name == "PLAYER_SOFT_INTERACT_CHANGED" then
        if not mailSearch then return end
        local selected = targetFree() and mailboxTarget("softinteract")
        if selected == mailSearch.selected then return end
        mailSearch.selected = selected
        return true
    elseif name == "MAIL_SHOW" or name == "PLAYER_INTERACTION_MANAGER_FRAME_SHOW"
        and Enum and Enum.PlayerInteractionType and kind == Enum.PlayerInteractionType.MailInfo then
        local candidate, now = mailSearch and mailSearch.candidate, safe(GetTime)
        if not mailSearch then safe(confirmClick, now) end
        if candidate and candidate.at and now and now >= candidate.at and now - candidate.at <= 2.5 then
            lastMailbox = candidate
        end
        restoreMailbox()
    elseif name == "PLAYER_LOGOUT" then restoreMailbox()
    elseif name == "PLAYER_LEAVING_WORLD" then lastMailbox, pendingPoint, saveViewUntil = nil, nil, nil; state.inWorld = false; Reentry.stop()
    elseif name == "PLAYER_ENTERING_WORLD" then state.inWorld = true
    elseif name == "AUCTION_HOUSE_SHOW" or name == "PLAYER_REGEN_DISABLED" or name == "PLAYER_DEAD" then Reentry.stop()
    elseif name == "PLAYER_TARGET_CHANGED" and not state.preparing then Reentry.tick() end
end
