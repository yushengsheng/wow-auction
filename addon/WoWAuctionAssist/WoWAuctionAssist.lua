local ADDON = ...
local VERSION = "0.1.0"
local UI_VERSION = "0.6.14"
local AH = C_AuctionHouse
local ARRAY = {}
local SELL_DURATION_CODES = { [2] = 1, [8] = 2, [24] = 3 }
local DEFAULT_SELL_DURATION = 24
local S = {
    session = tostring(GetServerTime()) .. ":" .. tostring(GetTimePreciseSec()) .. ":" .. tostring(math.random(100000, 999999)),
    seq = 0, eventSeq = 0, actionSeq = 0, events = {}, items = {}, owned = {}, ownedByID = {}, lastResult = {},
    armedActions = {}, armedOrder = {},
    ah = false, running = false, phase = "idle", error = "", notify = "启动默认暂停，请先配置。",
    scan = 0, nextScan = 0, generation = 0, queryTimes = {},
    challenge = "", transportCounter = 0, transportGeneration = 0, receiverNonce = "", receiverReady = false,
    receiverDeadline = 0, receiverOpenedAt = 0, receiverReject = "", uiBusy = false, bindings = {},
    keys = { mode = "unverified", action = "F6", command = "F7", diagnostic = "F8", bootstrapZero = "F9", bootstrapOne = "F10", bootstrapCommit = "F11", stop = "F5", fallback = { action = "F6", command = "F7", diagnostic = "F8", bootstrapZero = "F9", bootstrapOne = "F10", bootstrapCommit = "F11", stop = "F5" } },
    bootstrapNonce = "", bootstrapBuffer = {}, bootstrapActive = false, bootstrapDeadline = 0,
    stopBootstrapBuffer = {}, stopBootstrapActive = false, stopBootstrapDeadline = 0,
    nameRequests = {}, refreshNeeded = {},
    ownedComplete = false,
}
local M = { status = "idle", scanId = "", rows = {}, page = 1, lastRequest = nil, revision = 0 }
local telemetryAnchor = { "WAA2_SLOT_BEGIN|" .. S.session, "", 0, "WAA2_SLOT_END|" .. S.session }
local telemetryAnchorAddress = tostring(telemetryAnchor)
_G.WAA_TelemetryAnchor = telemetryAnchor
local DB, panel, statusText, actionButton, exportFrame, exportBox, commandFrame, commandBox
local receiverFrame, receiverBox, bindingOwner
local startScan, startTargetScan, nextItem, completeScan, planAction, requestOwned, finishOwned, tick, executeAction
local publishTelemetry, openReceiver, closeReceiver, requestItemNames
local strategyDecision
local setAuctionHouseVisible
local beginBootstrap, appendBootstrap, finishBootstrap, beginStopBootstrap
local skipAttempt
local function epoch() return GetServerTime() end
local function monotime() return GetTime() end
local function arr(t) return setmetatable(t or {}, ARRAY) end
local function split(text, sep)
    local result, from = {}, 1
    while true do
        local at = string.find(text, sep, from, true)
        if not at then result[#result + 1] = string.sub(text, from); return result end
        result[#result + 1] = string.sub(text, from, at - 1)
        from = at + #sep
    end
end
local function integer(text, low, high)
    if type(text) ~= "string" or not text:match("^%d+$") or #text > 12 then return nil end
    local n = tonumber(text)
    if not n or n < low or n > high or n ~= math.floor(n) then return nil end
    return n
end
local function whole(value, low, high)
    return type(value) == "number" and value == value and value >= low and value <= high and value == math.floor(value)
end
local function json(value)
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
        for i = 1, #value do parts[#parts + 1] = json(value[i]) end
        return "[" .. table.concat(parts, ",") .. "]"
    end
    local keys = {}
    for key in pairs(value) do keys[#keys + 1] = key end
    table.sort(keys)
    for _, key in ipairs(keys) do parts[#parts + 1] = json(tostring(key)) .. ":" .. json(value[key]) end
    return "{" .. table.concat(parts, ",") .. "}"
end
local function event(kind, id, qty, price, message)
    S.eventSeq = S.eventSeq + 1
    S.events[#S.events + 1] = { seq = S.eventSeq, type = kind, item = id or 0, qty = qty or 0, price = price or 0, message = message or "" }
    if #S.events > 80 then table.remove(S.events, 1) end
end
local function counter(id)
    local key = tostring(id)
    DB.counts[key] = DB.counts[key] or { bought = 0, sold = 0 }
    return DB.counts[key]
end
local function runSpent()
    return DB.run and math.max(0, DB.spent - (tonumber(DB.run.spentBase) or 0)) or 0
end
local function runBought(id)
    local baseline = DB.run and type(DB.run.boughtBase) == "table" and DB.run.boughtBase[tostring(id)]
    return DB.run and math.max(0, counter(id).bought - (tonumber(baseline) or 0)) or 0
end
local function reservedSpent()
    local value = DB.run and DB.run.reservedSpent or 0
    if not whole(value, 0, 1000000000000000) then error("买入预留金额损坏，原记录已保留。") end
    return value
end
local function reservedBought(id)
    local values = DB.run and DB.run.reservedBoughtByItem
    if values ~= nil and type(values) ~= "table" then error("买入预留数量损坏，原记录已保留。") end
    local value = values and values[tostring(id)] or 0
    if not whole(value, 0, 1000000000000000) then error("买入预留数量损坏，原记录已保留。") end
    return value
end
local function reservedBuyCount()
    local total, count = 0, 0
    for id in pairs(DB.run and DB.run.reservedBoughtByItem or {}) do
        count, total = count + 1, total + reservedBought(id)
        if count > 1000 or not whole(total, 0, 1000000000000000) then error("买入预留数量超过安全范围。") end
    end
    return total
end
local function committedSpent() return runSpent() + reservedSpent() end
local function validBuyStages(stages)
    if stages == nil then return true end
    if type(stages) ~= "table" or getmetatable(stages) ~= nil then return false end
    local count = 0
    for index, stage in pairs(stages) do
        count = count + 1
        if not whole(index, 1, 9) or type(stage) ~= "table" or getmetatable(stage) ~= nil
            or not whole(stage.buyMax, 0, 100000000) or not whole(stage.buyBatch, 0, 10000)
            or not whole(stage.buyCap, 1, 10000) then return false end
        for key in pairs(stage) do
            if key ~= "buyMax" and key ~= "buyBatch" and key ~= "buyCap" then return false end
        end
    end
    for index = 1, count do if stages[index] == nil then return false end end
    return true
end
local function buyStagesSignature(rule)
    local values = { rule.buyMax, rule.buyBatch, rule.buyCap }
    for _, stage in ipairs(rule.buyStages or {}) do
        values[#values + 1], values[#values + 2], values[#values + 3] = stage.buyMax, stage.buyBatch, stage.buyCap
    end
    return table.concat(values, ",")
end
local function currentBuyStage(rule)
    local bought, ceiling = runBought(rule.itemId) + reservedBought(rule.itemId), 0
    for index = 1, 1 + #(rule.buyStages or {}) do
        local stage = index == 1 and rule or rule.buyStages[index - 1]
        ceiling = ceiling + stage.buyCap
        if bought < ceiling then return stage, index, ceiling - bought end
    end
end
local function matchingBuyStage(rule, pending)
    if not rule or not rule.enabled or not rule.buyEnabled or not validBuyStages(rule.buyStages) then return end
    local stage, index, remaining = currentBuyStage(rule)
    if stage and stage.buyMax > 0 and stage.buyBatch > 0 and index == pending.buyStage
        and pending.buyStagesSignature == buyStagesSignature(rule) then return stage, remaining end
end
local function syncScanDue()
    local cycle = DB.scanCycle
    if cycle then S.nextScan = monotime() + math.max(0, cycle.nextDue - epoch()) end
end
local function pruneUnconfirmedSellCycles()
    local previous, retained = DB.unconfirmedSellCycles, {}
    local cycle, receipt = DB.scanCycle, DB.unconfirmedSell
    if cycle then
        for index, rule in ipairs(DB.config.rules) do
            if index > 30 then break end
            local key = tostring(rule.itemId)
            if type(previous) == "table" and previous[key] == cycle.id
                or type(receipt) == "table" and not receipt.released and receipt.status == "unconfirmed" and receipt.kind == "sell"
                    and receipt.itemId == rule.itemId and receipt.scanCycleId == cycle.id then retained[key] = cycle.id end
        end
    end
    DB.unconfirmedSellCycles = retained
end
local function ensureScanCycle(advance, restart)
    local cycle = DB.scanCycle
    if cycle and (not whole(cycle.id, 1, 9007199254740991) or not whole(cycle.delay, 30, 86400)
        or not whole(cycle.nextDue, 1, 9007199254740991) or type(cycle.completed) ~= "boolean") then
        error("持久查价周期不完整，禁止创建替代周期。")
    end
    if not cycle or restart or advance and epoch() >= cycle.nextDue then
        local low, high = DB.config.interval, DB.config.interval_max or DB.config.interval
        if not whole(low, 30, 86400) or not whole(high, low, 86400) then error("随机查价范围不合法。") end
        local delay = low == high and low or math.random(low, high)
        local nextId = cycle and cycle.id + 1 or 1
        local legacy = not cycle and DB.strategyPostAt
        cycle = { id = nextId, delay = delay, nextDue = epoch() + delay, completed = false }
        DB.scanCycle = cycle
        DB.unconfirmedSellCycles = {}
        DB.strategyPostCycle = DB.strategyPostCycle or {}
        if legacy then
            for id in pairs(legacy) do DB.strategyPostCycle[id] = nextId end
        end
        S.readRecoveryCount, S.readDeferredUntil, S.readRetryAt = 0, nil, nil
    end
    pruneUnconfirmedSellCycles()
    syncScanDue()
    return cycle
end
local function validRun(run, spent, buyCount, boughtHigh)
    if type(run) ~= "table" or type(run.id) ~= "string" or run.id == "" or #run.id > 160
        or not whole(run.spentBase, 0, spent or DB.spent) or not whole(run.buyCountBase, 0, buyCount or DB.buyCount)
        or type(run.boughtBase) ~= "table" then return false end
    for id, count in pairs(run.boughtBase) do
        if type(id) ~= "string" or not id:match("^%d+$") or not whole(count, 0, 1000000000000)
            or count > math.max(DB.counts[id] and DB.counts[id].bought or 0, boughtHigh and boughtHigh[id] or 0) then return false end
    end
    return true
end
local function beginRun(request)
    local baseline = {}
    for id, counts in pairs(DB.counts) do baseline[id] = counts.bought or 0 end
    DB.runNumber = (tonumber(DB.runNumber) or 0) + 1
    DB.run = { id = S.session .. ":run:" .. DB.runNumber, spentBase = DB.spent,
        buyCountBase = DB.buyCount, boughtBase = baseline, runningIntent = true, runPaused = false, startRequest = request or "" }
end
local function item(id)
    if not S.items[id] then S.items[id] = { id = id, name = "物品 " .. id, price = 0, rawPrice = 0, priceStatus = "unknown", filteredLevels = 0, effectiveLevel = 0, priceSellers = 0, priceSellersLowerBound = 0, priceQuantity = 0, sellerCountKnown = false, available = 0, owned = 0, bag = 0, at = 0, kind = "unknown", complete = false, levels = {}, ownPriceRank = 0, ownRowRank = 0, ownPrice = 0, ownAtLowest = false, ownPriceRankKnown = false, ownRowRankKnown = false } end
    return S.items[id]
end
local function migrateRule(rule)
    if not validBuyStages(rule.buyStages) then error("追加买入阶段配置损坏，原配置已保留。") end
    if rule.enabled == nil then rule.enabled = true end
    if rule.buyEnabled == nil then rule.buyEnabled = (tonumber(rule.buyMax) or 0) > 0 and (tonumber(rule.buyBatch) or 0) > 0 end
    if rule.sellEnabled == nil then rule.sellEnabled = (tonumber(rule.sellBatch) or 0) > 0 end
    if rule.sellMode == nil then rule.sellMode = "floor" end
    if rule.sellDuration == nil then rule.sellDuration = DEFAULT_SELL_DURATION end
    if not SELL_DURATION_CODES[rule.sellDuration] then error("上架时长必须为2、8或24小时，原配置已保留。") end
    if rule.minSellers == nil then rule.minSellers = 2 end
    if rule.minQuantity == nil then rule.minQuantity = 50 end
    if rule.filterEnabled == nil then rule.filterEnabled = true end
    if rule.strategyEnabled == nil then rule.strategyEnabled = false end
    if rule.strategyThreshold == nil then rule.strategyThreshold = 100 end
    rule.cancelBelow, rule.cancelUndercut = nil, nil
    return rule
end
local function invalidateMarket(it, disabled)
    it.price, it.rawPrice, it.available, it.complete, it.levels, it.at = 0, 0, 0, false, {}, 0
    it.priceStatus, it.filteredLevels, it.effectiveLevel = disabled and "disabled" or "unknown", 0, 0
    it.priceSellers, it.priceSellersLowerBound, it.priceQuantity, it.sellerCountKnown = 0, 0, 0, false
    it.ownPrice, it.ownPriceRank, it.ownRowRank, it.ownAtLowest = 0, 0, 0, false
    it.ownPriceRankKnown, it.ownRowRankKnown = false, false
    it.marketRows = nil
    it.aheadQuantity, it.aheadQuantityKnown, it.strategyReferencePrice, it.strategyState = 0, false, 0, "unknown"
end
local function resultFor(id, status)
    if id and S.armedActions[id] then S.lastResult = { actionId = id, status = status } end
end
local function clearPending()
    if S.pending then resultFor(S.pending.actionId, "not_sent") end
    S.pending, S.armed, S.closedActionId = nil, nil, nil
end
function M.active()
    return M.status == "queued" or M.status == "scanning" or M.status == "complete"
end
function M.busy()
    return M.active() and not M.queryReleased
end
function M.allowAction()
    return not M.busy() or M.status == "queued" and S.pending and S.pending.kind == "confirm"
end
function M.retryAfter()
    local remaining = M.lastRequest and 900 - (monotime() - M.lastRequest) or 0
    if DB and whole(DB.marketLastRequestAt, 1, epoch()) then
        remaining = math.max(remaining, 900 - math.max(0, epoch() - DB.marketLastRequestAt))
    end
    return math.max(0, math.ceil(remaining))
end
function M.noteRequest()
    M.lastRequest = monotime()
    if DB then DB.marketLastRequestAt = epoch() end
end
function M.safe(value)
    if type(issecretvalue) == "function" and issecretvalue(value) then return nil end
    return value
end
function M.restoreHelper()
    if M.resumeNeeded and S.running and not S.automationStopped then
        for _, rule in ipairs(DB.config.rules) do invalidateMarket(item(rule.itemId), not rule.enabled) end
        S.ownedComplete, S.readResume = false, true
        M.recheck = true
        S.notify = "全市场采集已释放，正在重新核实助手行情后继续原轮次。"
    end
    M.resumeNeeded = nil
end
function M.release(status, message)
    if M.busy() then M.restoreHelper() end
    M.status, M.error, M.work, M.requested, M.scheduled = status, message or "", nil, false, nil
    M.metadata, M.loadQueue, M.loadTimes = nil, nil, nil
    M.readStage, M.queryReleased = "idle", false
    M.revision = M.revision + 1
    M.leaseUntil = nil
    M.rows, M.page, M.resumeNeeded = {}, 1, nil
end
function M.probe(fn, argument)
    if type(fn) ~= "function" then return nil, false, "missing" end
    local ok, value
    if argument == nil then ok, value = pcall(fn) else ok, value = pcall(fn, argument) end
    if not ok then return nil, true, "error" end
    if type(issecretvalue) == "function" then
        local checked, secret = pcall(issecretvalue, value)
        if not checked then return nil, true, "error" end
        if secret then return nil, true, "secret" end
    end
    return value, true, type(value)
end
function M.foreverClient()
    if type(GetBuildInfo) ~= "function" then return false, false, "missing" end
    local ok, version, _, _, interface = pcall(GetBuildInfo)
    if not ok then return false, true, "error" end
    local safeVersion, safeInterface = M.probe(function() return version end), M.probe(function() return interface end)
    return type(safeVersion) == "string" and safeVersion:match("^1%.60%.%d+") ~= nil and safeInterface == 16001,
        true, type(safeVersion)
end
function M.scope()
    local d = { version = 1, realmReady = false, identityReady = false, factionReady = false, mapReady = false, scopeReady = false,
        reason = "realm_unavailable", chosenSources = { realm = "none", faction = "unknown", map = "none" } }
    M.scopeInfo = d
    local realm, normalized, selected, realmId, cvarRealm, faction, mapId, zone, subzone, region, gameMode
    realm, d.realmApi, d.realmType = M.probe(GetRealmName)
    normalized, d.normalizedRealmApi, d.normalizedRealmType = M.probe(GetNormalizedRealmName)
    selected, d.selectedRealmApi, d.selectedRealmType = M.probe(SelectedRealmName)
    realmId, d.realmIdApi, d.realmIdType = M.probe(GetRealmID)
    cvarRealm, d.cvarRealmApi, d.cvarRealmType = M.probe(C_CVar and C_CVar.GetCVar or GetCVar, "realmName")
    region, d.regionApi, d.regionType = M.probe(GetCurrentRegion)
    gameMode, d.gameModeApi, d.gameModeType = M.probe(C_GameRules and C_GameRules.GetCurrentGameModeRecordID)
    d.selectedRealmReady = type(selected) == "string" and selected ~= "" and #selected <= 256
    d.realmIdReady = whole(realmId, 1, 1000000000)
    d.cvarRealmReady = type(cvarRealm) == "string" and cvarRealm ~= "" and #cvarRealm <= 256
    d.regionReady = whole(region, 1, 100)
    d.gameModeReady = whole(gameMode, 1, 1000000)
    d.foreverClient, d.clientApi, d.clientType = M.foreverClient()
    faction, d.factionApi, d.factionType = M.probe(UnitFactionGroup, "player")
    mapId, d.mapApi, d.mapType = M.probe(C_Map and C_Map.GetBestMapForUnit, "player")
    zone, d.zoneApi, d.zoneType = M.probe(GetRealZoneText)
    subzone, d.subzoneApi, d.subzoneType = M.probe(GetSubZoneText)
    d.factionReady = faction == "Horde" or faction == "Alliance" or faction == "Neutral"
    if d.factionReady then d.chosenSources.faction = "unit_faction_group" else faction = "unknown" end
    d.mapReady = whole(mapId, 1, 1000000)
    if d.mapReady then d.chosenSources.map = "best_map_for_unit" else mapId = 0 end
    if type(realm) == "string" and realm ~= "" and #realm <= 256 then
        d.realmReady, d.chosenSources.realm = true, "get_realm_name"
    elseif type(normalized) == "string" and normalized ~= "" and #normalized <= 240 then
        realm = "normalized:" .. normalized
        d.realmReady, d.chosenSources.realm = true, "normalized_realm_name"
    end
    if d.foreverClient then
        -- Forever's public identity is its region and ruleset, not a physical realm/layer.
        d.chosenSources.realm = "forever_region_game_mode"
        d.reason = d.regionReady and "game_mode_unavailable" or "region_unavailable"
        if not d.regionReady or not d.gameModeReady then return nil end
        realm = "forever:region:" .. region .. ":gameMode:" .. gameMode
        d.identityReady = true
    else d.identityReady = d.realmReady end
    if not d.identityReady then return nil end
    d.reason = "location_unavailable"
    if zone == nil then zone = "" end
    if subzone == nil then subzone = "" end
    if type(zone) ~= "string" or type(subzone) ~= "string" or #zone > 256 or #subzone > 256 then return nil end
    if mapId == 0 and zone == "" and subzone == "" then return nil end
    -- Only city maps identify a faction house. Other locations stay isolated as unknown.
    local cities = { [84] = "Alliance", [85] = "Horde", [87] = "Alliance", [88] = "Horde", [89] = "Alliance", [90] = "Horde" }
    local factionHouse = cities[mapId] == faction
    local scope = factionHouse and "faction" or "unknown:" .. mapId .. ":" .. zone .. ":" .. subzone
    local key = realm .. "|" .. faction .. "|" .. scope
    local identityLabel = d.foreverClient and "无限 · 地区 " .. region .. " · 规则集 " .. gameMode or realm
    local label = identityLabel .. " · " .. faction .. " · " .. (factionHouse and "阵营拍卖行" or "未识别市场（独立记录）")
        .. " · " .. zone .. (subzone ~= "" and "/" .. subzone or "") .. " [" .. mapId .. "]"
    d.reason = "scope_too_long"
    if #key > 512 or #label > 512 then return nil end
    d.scopeReady, d.reason = true, "ready"
    return key, label
end
function M.scopeDiagnostic()
    local ok = pcall(M.scope)
    if not ok then
        return { version = 1, realmReady = false, identityReady = false, factionReady = false, mapReady = false, scopeReady = false,
            reason = "probe_error", chosenSources = { realm = "none", faction = "unknown", map = "none" } }
    end
    return M.scopeInfo
end
function M.scopeError()
    local reason = M.scopeInfo and M.scopeInfo.reason
    if reason == "region_unavailable" then return "游戏地区信息尚未就绪，未开始全市场采集。" end
    if reason == "game_mode_unavailable" then return "当前规则集信息尚未就绪，未开始全市场采集。" end
    if reason == "location_unavailable" then return "拍卖地点无法识别，未采集混合市场。" end
    if reason == "scope_too_long" then return "市场身份或拍卖地点信息超过上限，未开始采集。" end
    return "客户端未提供可靠的市场身份，未开始全市场采集。"
end
function M.snapshot()
    local rows = arr()
    if M.status == "complete" then
        for i = (M.page - 1) * 256 + 1, math.min(M.page * 256, #M.rows) do rows[#rows + 1] = M.rows[i] end
    end
    return { version = 1, status = M.status, scanId = M.scanId, marketKey = M.marketKey or "", marketLabel = M.marketLabel or "",
        observedAt = M.observedAt or 0, itemCount = M.itemCount or 0, rowCount = M.rowCount or 0,
        page = M.page, pageCount = M.status == "complete" and math.max(1, math.ceil(#M.rows / 256)) or 0,
        retryAfter = M.retryAfter(),
        processedRows = M.processedRows or 0, missingRows = M.missingRows or 0, loadRequests = M.loadRequests or 0,
        priceMissing = M.missingRows or 0, metadataMissing = M.metadataMissing or 0,
        nameMissing = M.nameMissing or 0,
        queryReleased = M.queryReleased == true,
        readStage = M.readStage or "idle",
        error = M.error or "", items = rows }
end
function M.start(request)
    if M.active() then
        if M.scanId == request then return true end
        return false
    end
    M.scanId, M.rows, M.page, M.error = request, {}, 1, ""
    M.queryReleased = false
    M.marketKey, M.marketLabel, M.observedAt, M.itemCount, M.rowCount = "", "", 0, 0, 0
    M.processedRows, M.missingRows, M.loadRequests, M.readStage = 0, 0, 0, "idle"
    M.metadataMissing, M.lastProgress, M.highIndex, M.highResolved = 0, monotime(), 0, 0
    M.nameMissing = 0
    M.firstDataDeadline, M.sawData = monotime() + 180, false
    M.metadata, M.loadQueue, M.loadTimes = {}, {}, {}
    M.metadataCount, M.loadHead, M.loadTail = 0, 1, 0
    if DB.run and DB.run.runPaused then M.status, M.error = "error", "本轮已暂停，请先继续后再采集。"; return true end
    if not S.ah then M.status, M.error = "error", "请先打开拍卖行。"; return true end
    if type(AH.ReplicateItems) ~= "function" or type(AH.GetNumReplicateItems) ~= "function"
        or type(AH.GetReplicateItemInfo) ~= "function" then
        M.status, M.error = "error", "客户端未提供全市场采集接口。"; return true
    end
    if not M.replicateHookInstalled then
        M.status, M.error = "error", "全市场请求监测未安装，无法安全区分采集世代。"; return true
    end
    if M.retryAfter() > 0 then
        M.status, M.error = "cooldown", "全市场接口冷却中，请等待后重试。"; return true
    end
    M.status, M.deadline, M.leaseUntil = "queued", monotime() + 600, monotime() + 600
    M.readStage = "waiting"
    M.resumeNeeded = S.running and not S.automationStopped
    M.requested, M.work, M.quietUntil, M.scheduled = false, nil, nil, nil
    M.revision = M.revision + 1
    if S.pending and S.pending.kind ~= "confirm" then clearPending() end
    return true
end
function M.externalReplicate()
    if M.ownQuery then return end
    M.noteRequest()
    if M.busy() then M.release("cancelled", "其他插件开始了全市场采集，本次结果已取消。") end
end
function M.updated()
    if M.status ~= "scanning" or not M.requested or not S.ah then return end
    -- GetReplicateItemInfo can emit the same event as individual details are cached.
    -- ReplicateItems requests own the generation; details cannot start a new list.
    if not M.quietUntil then M.quietUntil = monotime() + 2 end
end
function M.milliseconds()
    if type(debugprofilestop) == "function" then return debugprofilestop() end
    if type(GetTimePreciseSec) == "function" then return GetTimePreciseSec() * 1000 end
    return monotime() * 1000
end
function M.hasName(name)
    return type(name) == "string" and name ~= "" and #name <= 512
end
function M.queueMetadata(id, now, priceRequired)
    if not whole(id, 1, 2147483647) then return end
    local state = M.metadata[id]
    if not state then
        if M.metadataCount >= 100000 then M.release("error", "待加载物品超过10万项上限，未保存部分结果。"); return end
        state = { attempts = 0, nextAt = 0 }
        M.metadata[id], M.metadataCount = state, M.metadataCount + 1
    end
    if priceRequired then state.priceRequired = true end
    if state.queued or state.attempts >= 3 or now < state.nextAt then return end
    state.queued = true
    M.loadTail = M.loadTail + 1
    M.loadQueue[M.loadTail] = id
end
function M.loadMetadata(now, started)
    if M.status ~= "scanning" or (not M.queryReleased and not S.ah) or now >= M.deadline
        or not (C_Item and type(C_Item.RequestLoadItemDataByID) == "function") then return end
    if M.queryReleased and M.work and now >= M.work.nameDeadline then return end
    while M.loadTimes[1] and now - M.loadTimes[1] >= 1 do table.remove(M.loadTimes, 1) end
    local sent = 0
    for _ = 1, 1000 do
        if sent >= 20 or #M.loadTimes >= 100 or M.loadHead > M.loadTail or M.milliseconds() - started >= 10 then return end
        local id = M.loadQueue[M.loadHead]
        M.loadQueue[M.loadHead], M.loadHead = nil, M.loadHead + 1
        local state = M.metadata[id]
        state.queued = false
        local cachedName = M.probe(C_Item.GetItemNameByID, id)
        if state.priceRequired or not state.nameKnown and not M.hasName(cachedName) then
            state.attempts, state.nextAt = state.attempts + 1, now + 2
            M.loadRequests, sent = M.loadRequests + 1, sent + 1
            M.loadTimes[#M.loadTimes + 1] = now
            pcall(C_Item.RequestLoadItemDataByID, id)
        else state.nameKnown = true end
        if M.status ~= "scanning" then return end
    end
end
function M.readRow(w, index, now)
    local name, _, count, _, _, _, _, _, _, buyout, _, _, _, _, _, saleStatus, id, hasAll = AH.GetReplicateItemInfo(index)
    if M.work ~= w then return nil end
    name, count, buyout, id, hasAll, saleStatus = M.safe(name), M.safe(count), M.safe(buyout), M.safe(id), M.safe(hasAll), M.safe(saleStatus)
    if not M.hasName(name) then name = M.probe(C_Item and C_Item.GetItemNameByID, id) end
    local priceRequired = id == nil or count == nil or buyout == nil or saleStatus == nil
    if priceRequired or not M.hasName(name) then M.queueMetadata(id, now, priceRequired) end
    if M.hasName(name) and M.metadata[id] then M.metadata[id].nameKnown = true end
    if priceRequired then return false end
    if not whole(id, 1, 2147483647) or not whole(count, 1, 1000000000) or not whole(buyout, 0, 1000000000000000)
        or not whole(saleStatus, 0, 1) then
        M.release("error", "接口包含无效物品或价量数据，未保存部分结果。"); return nil
    end
    if hasAll ~= true then w.metadataMissing = w.metadataMissing + 1 end
    if saleStatus == 1 then w.soldRows = w.soldRows + 1
    elseif buyout == 0 then w.bidRows = w.bidRows + 1
    else w.sellRows = w.sellRows + 1 end
    if buyout > 0 and saleStatus == 0 then
        local price, row = buyout / count, w.acc[id]
        if not row then
            if #w.ids >= 100000 then M.release("error", "聚合物品超过10万项上限，未保存部分结果。"); return nil end
            row = { itemId = id, name = "", price = price }
            w.acc[id] = row
            local pos = #w.ids + 1
            while pos > 1 do
                local parent = math.floor(pos / 2)
                if w.ids[parent] <= id then break end
                w.ids[pos], pos = w.ids[parent], parent
            end
            w.ids[pos] = id
        elseif price < row.price then row.price = price end
        if type(name) == "string" and name ~= "" and #name <= 512 then row.name = name end
    end
    return true
end
function M.finish(w, now)
    if M.work ~= w or w.revision ~= M.revision or not w.priceComplete or not M.queryReleased then return end
    M.rows, M.itemCount, M.rowCount, M.page, M.work = w.result, #w.result, w.n, 1, nil
    M.processedRows, M.missingRows, M.readStage = w.n, 0, "complete"
    M.metadata, M.loadQueue, M.loadTimes = nil, nil, nil
    M.status, M.requested, M.leaseUntil = "complete", false, now + 300
end
function M.finishNames(w, now, started)
    M.readStage = "loading"
    if now >= w.nameDeadline then M.finish(w, now); return end
    if w.waitUntil and now < w.waitUntil then return end
    for _ = 1, 1000 do
        if w.nameCursor > #w.names or M.milliseconds() - started >= 10 then break end
        local index = w.names[w.nameCursor]
        local row = w.result[index]
        local state = M.metadata[row.itemId]
        if w.firstNamesPass and state then state.queued, state.priceRequired = false, false end
        local name = M.probe(C_Item.GetItemNameByID, row.itemId)
        if M.hasName(name) then
            row.name = name
            M.nameMissing = M.nameMissing - 1
            if state then state.nameKnown = true end
        else
            w.nextNames[#w.nextNames + 1] = index
            M.queueMetadata(row.itemId, now, false)
        end
        w.nameCursor = w.nameCursor + 1
    end
    if w.nameCursor <= #w.names then return end
    if #w.nextNames == 0 then M.finish(w, now); return end
    w.names, w.nextNames, w.nameCursor, w.firstNamesPass, w.waitUntil = w.nextNames, {}, 1, false, now + 0.25
end
function M.step(started)
    local now = monotime()
    if not M.active() then return end
    if M.queryReleased then
        if M.work and M.work.phase == "naming" then M.finishNames(M.work, now, started)
        elseif now >= (M.leaseUntil or 0) then M.release("cancelled", "采集租约到期，快照已释放。") end
        return
    end
    if not S.ah then M.release("cancelled", "拍卖行关闭，采集已取消。"); return end
    if now >= (M.leaseUntil or 0) then M.release("cancelled", "采集租约到期，助手已释放。"); return end
    if M.status == "complete" then return end
    if now >= M.deadline then M.release("error", "全市场采集超过600秒上限，原历史保留。"); return end
    if not M.sawData and now >= M.firstDataDeadline then M.release("error", "180秒内未收到可用拍卖列表，原历史保留。"); return end
    if M.sawData and now - M.lastProgress >= 60 then M.release("error", "价格读取60秒无有效进展，原历史保留。"); return end
    if M.status == "queued" then
        if DB.transaction or DB.unknown or S.verify or S.op or S.send or S.pending and S.pending.kind == "confirm" then return end
        S.scanActive, S.rescan = false, false
        if S.pending then clearPending() end
        if now < (S.manualUntil or 0) or type(InCombatLockdown) == "function" and InCombatLockdown()
            or type(UnitAffectingCombat) == "function" and UnitAffectingCombat("player") then return end
        if type(AH.IsThrottledMessageSystemReady) == "function" and AH.IsThrottledMessageSystemReady() ~= true then return end
        local key, label = M.scope()
        if not key then M.release("error", M.scopeError()); return end
        M.marketKey, M.marketLabel = key, label
        M.status, M.requested, M.observedAt = "scanning", true, epoch()
        M.noteRequest()
        M.ownQuery = true
        local ok = pcall(AH.ReplicateItems)
        M.ownQuery = false
        if not ok then M.release("error", "全市场接口请求失败，请等待冷却后重试。") end
        return
    end
    local key = M.scope()
    if not key then M.release("cancelled", M.scopeError()); return end
    if key ~= M.marketKey then M.release("cancelled", "拍卖市场身份或地点已改变，采集已取消。"); return end
    if not M.quietUntil or not M.work and now < M.quietUntil then return end
    local n = M.safe(AH.GetNumReplicateItems())
    if not whole(n, 0, 2000000) then M.release("error", "接口列表行数无效或超过200万行上限。"); return end
    if M.work and M.work.n ~= n then
        M.work, M.processedRows, M.missingRows, M.metadataMissing = nil, 0, 0, 0
    end
    if n == 0 then M.rowCount = 0; return end
    if not M.sawData then M.sawData, M.lastProgress = true, now end
    M.rowCount = n
    if not M.work or M.work.n ~= n then
        M.work = { n = n, index = 0, acc = {}, ids = {}, revision = M.revision, pending = {}, nextPending = {},
            cursor = 1, phase = "reading", resolved = 0, missing = 0, metadataMissing = 0,
            sellRows = 0, bidRows = 0, soldRows = 0 }
        M.processedRows, M.missingRows = 0, 0
    end
    local w = M.work
    if w.phase == "building" and w.dirty then M.work = nil; return end
    M.readStage = w.phase == "loading" and "loading" or "reading"
    if w.waitUntil and now < w.waitUntil then return end
    local beforeIndex, beforeResolved = w.index, w.resolved
    local visited = 0
    while visited < 1000 and M.milliseconds() - started < 10 and w.phase ~= "building" do
        local index = w.phase == "reading" and w.index or w.pending[w.cursor]
        if index == nil or w.phase == "reading" and w.index >= n then break end
        local ready = M.readRow(w, index, now)
        if M.work ~= w then return end
        if w.phase == "reading" then
            w.index = w.index + 1
            if not ready then w.pending[#w.pending + 1], w.missing = index, w.missing + 1 end
        else
            w.cursor = w.cursor + 1
            if not ready then w.nextPending[#w.nextPending + 1] = index else w.missing = w.missing - 1 end
        end
        if ready then w.resolved = w.resolved + 1 end
        visited = visited + 1
    end
    M.processedRows, M.missingRows = w.resolved, w.missing
    M.metadataMissing = w.metadataMissing
    if w.index > beforeIndex or w.resolved > beforeResolved then
        M.highIndex, M.highResolved, M.lastProgress = math.max(M.highIndex, w.index), math.max(M.highResolved, w.resolved), now
    end
    if w.phase == "reading" then
        if w.index < n then return end
        if #w.pending > 0 then w.phase, M.readStage = "loading", "loading"; return end
    elseif w.phase == "loading" then
        if w.cursor <= #w.pending then return end
        if #w.nextPending > 0 then
            w.pending, w.nextPending, w.cursor, w.waitUntil = w.nextPending, {}, 1, now + 0.5
            return
        end
    end
    if w.dirty or w.revision ~= M.revision then M.work = nil; return end
    if w.resolved ~= n or w.missing ~= 0 or w.sellRows + w.bidRows + w.soldRows ~= n then return end
    if now < M.quietUntil then return end
    if M.safe(AH.GetNumReplicateItems()) ~= n then M.work, M.quietUntil = nil, now + 2; return end
    if w.phase ~= "building" then w.phase, w.result, w.names = "building", {}, {} end
    for _ = 1, 1000 do
        if #w.ids == 0 or M.milliseconds() - started >= 10 then break end
        local id, last = w.ids[1], table.remove(w.ids)
        local source = w.acc[id]
        w.result[#w.result + 1] = { itemId = source.itemId, name = source.name, price = source.price }
        if not M.hasName(source.name) then w.names[#w.names + 1] = #w.result end
        if #w.ids > 0 then
            local pos = 1
            while pos * 2 <= #w.ids do
                local child = pos * 2
                if child + 1 <= #w.ids and w.ids[child + 1] < w.ids[child] then child = child + 1 end
                if last <= w.ids[child] then break end
                w.ids[pos], pos = w.ids[child], child
            end
            w.ids[pos] = last
        end
    end
    if #w.ids > 0 then return end
    local finalCount = M.safe(AH.GetNumReplicateItems())
    if w.dirty or w.revision ~= M.revision or finalCount ~= n then M.work = nil; return end
    w.priceComplete = true
    w.acc, w.ids, w.pending, w.nextPending = nil, nil, nil, nil
    M.itemCount = #w.result
    M.queryReleased, M.requested = true, false
    M.restoreHelper()
    M.nameMissing = #w.names
    if #w.names == 0 or not (C_Item and type(C_Item.GetItemNameByID) == "function"
        and type(C_Item.RequestLoadItemDataByID) == "function") then M.finish(w, now); return end
    M.loadQueue, M.loadHead, M.loadTail = {}, 1, 0
    w.phase, w.nameDeadline, w.nameCursor = "naming", math.min(now + 30, M.deadline), 1
    w.nextNames, w.firstNamesPass, w.waitUntil = {}, true, nil
    M.finishNames(w, now, started)
end
function M.tick()
    local started = M.milliseconds()
    local ok = pcall(function()
        M.loadMetadata(monotime(), started)
        M.step(started)
    end)
    if not ok then M.ownQuery = false; M.release("error", "全市场数据读取异常，原历史保留。") end
    if M.status == "scanning" and M.work and not M.scheduled and not (M.work.waitUntil and monotime() < M.work.waitUntil)
        and C_Timer and type(C_Timer.After) == "function" then
        local token = { revision = M.revision }
        M.scheduled = token
        C_Timer.After(0, function()
            if M.scheduled ~= token then return end
            M.scheduled = nil
            if M.status == "scanning" and M.revision == token.revision then M.tick() end
        end)
    end
end
local function ruleByID(id)
    for _, rule in ipairs(DB.config.rules) do if rule.itemId == id then return rule end end
end
local function setPending(p)
    if p.kind == "sell" and p.sellDuration == nil then
        local rule = ruleByID(p.itemId)
        p.sellDuration = rule and rule.sellDuration or DEFAULT_SELL_DURATION
    end
    S.actionSeq = S.actionSeq + 1
    p.actionId = tostring(S.actionSeq)
    S.pending, S.armed, S.closedActionId, S.cancelledReadActionId = p, nil, nil, nil
end
local function fail(message, unknown)
    if M.active() then M.release("cancelled", "助手错误停止，采集已取消。") end
    if not DB.transaction then
        local failedId = S.pending and S.pending.itemId or S.op and (S.op.id or S.op.intent and S.op.intent.itemId)
        if failedId then DB.scheduleAfter = failedId end
        if S.pending then resultFor(S.pending.actionId, "not_sent")
        elseif S.op and S.op.kind == "quote" then resultFor(S.op.intent.actionId, "not_sent") end
    end
    S.running, S.phase, S.error, S.notify, S.fatalError = false, "error", tostring(message), tostring(message), true
    S.pending, S.op, S.scanActive, S.send, S.armed, S.verify, S.closedActionId = nil, nil, false, nil, nil, nil, nil
    if unknown or DB.transaction then
        DB.unknown = true
        S.notify = S.error .. "；交易结果未知，核验后在暂停状态手工重置。"
    end
    event("error", 0, 0, 0, S.notify)
end
local function cancelOwnQuote()
    if (S.op and S.op.kind == "quote" or S.pending and S.pending.kind == "confirm")
        and type(AH.CancelCommoditiesPurchase) == "function" then pcall(AH.CancelCommoditiesPurchase) end
end
local function deferItem(id)
    if not id then return end
    S.attemptFailures, S.attemptAfter = S.attemptFailures or {}, S.attemptAfter or {}
    local failures = math.min(5, (S.attemptFailures[id] or 0) + 1)
    S.attemptFailures[id] = failures
    local retryAt = monotime() + math.min(30, 2 ^ failures)
    S.attemptAfter[id] = retryAt
    S.attemptRetryAt = math.min(S.attemptRetryAt or retryAt, retryAt)
    DB.scheduleAfter = id
end
local function itemReady(id)
    return monotime() >= (S.attemptAfter and S.attemptAfter[id] or 0)
end
local function archiveFailure(tx, status, message)
    if DB.failureArchive ~= nil and type(DB.failureArchive) ~= "table" then error("单次失败归档损坏，原记录已保留。") end
    DB.failureArchive = DB.failureArchive or {}
    if #DB.failureArchive > 1000 then error("单次失败归档超过安全范围，原记录已保留。") end
    if #DB.failureArchive == 1000 then
        table.remove(DB.failureArchive, 1)
        DB.failureEvicted = (DB.failureEvicted or 0) + 1
    end
    DB.failureArchive[#DB.failureArchive + 1] = { at = epoch(), status = status, message = message,
        sourceSession = tx and tx.sourceSession or S.session, actionId = tx and tx.actionId or "",
        kind = tx and tx.kind or "read", itemId = tx and tx.itemId or 0, transaction = tx }
end
skipAttempt = function(message, unknown)
    local tx = DB.transaction
    local intent = tx or S.pending or S.op and S.op.intent
    local id = intent and intent.itemId or S.op and S.op.id or S.send and S.send.extra and S.send.extra.id
    cancelOwnQuote()
    archiveFailure(intent, (tx or unknown) and "unconfirmed" or "not_sent", message)
    if intent then resultFor(intent.actionId, tx and "unconfirmed" or "not_sent") end
    deferItem(id)
    DB.transaction, DB.unknown = nil, nil
    S.pending, S.op, S.send, S.armed, S.verify, S.closedActionId = nil, nil, nil, nil, nil, nil
    S.scanActive, S.rescan, S.readResume = false, false, false
    S.lastPost, S.lastPostBaseline = nil, nil
    if id then invalidateMarket(item(id), false); S.refreshNeeded[id] = true end
    S.error, S.phase, S.notify = "", S.ah and "idle" or "wait", message .. "；本次按失败跳过，后续按原规则继续。"
    event("attempt_skipped", id, 0, 0, S.notify)
    if S.running and S.ah then planAction() end
end
local function guarded(fn, ...)
    local ok, err = pcall(fn, ...)
    if not ok then
        if DB then fail("插件错误：" .. tostring(err), DB.transaction ~= nil) end
        print("|cffff5555和平：" .. tostring(err) .. "|r")
    end
    return ok
end
local function rememberUnconfirmedSellAuction(receipt)
    local previous, retained, count, inspected = DB.unconfirmedSellAuctionIds, {}, 0, 0
    if type(previous) == "table" then
        for key, id in pairs(previous) do
            inspected = inspected + 1
            if inspected > 1000 then DB.unconfirmedSellIdOverflow = true; break end
            if type(key) == "string" and key:match("^[1-9]%d*$") and #key <= 16
                and whole(tonumber(key), 1, 9007199254740991) and whole(id, 1, 10000000) then
                retained[key], count = id, count + 1
            else DB.unconfirmedSellIdOverflow = true end
        end
    elseif previous ~= nil then DB.unconfirmedSellIdOverflow = true end
    if type(receipt) == "table" and whole(receipt.createdAuctionId, 1, 9007199254740991)
        and whole(receipt.itemId, 1, 10000000) then
        local key = tostring(receipt.createdAuctionId)
        if retained[key] and retained[key] ~= receipt.itemId then DB.unconfirmedSellIdOverflow = true
        elseif retained[key] or count < 1000 then retained[key] = receipt.itemId
        else DB.unconfirmedSellIdOverflow = true end
    end
    DB.unconfirmedSellAuctionIds = retained
end
local function recordUnconfirmedSell(message)
    local tx = DB.transaction
    if type(tx) ~= "table" or tx.kind ~= "sell" then return false end
    local cycle = ensureScanCycle(false)
    archiveFailure(tx, "unconfirmed", message)
    deferItem(tx.itemId)
    DB.unconfirmedSell = { sourceSession = tx.sourceSession or "", actionId = tx.actionId, kind = "sell",
        itemId = tx.itemId, qty = tx.qty, price = tx.price, total = 0, at = tx.at or 0,
        createdAuctionId = tx.createdAuctionId or 0, recordedAt = epoch(), status = "unconfirmed",
        scanCycleId = cycle.id, transaction = tx }
    rememberUnconfirmedSellAuction(DB.unconfirmedSell)
    if ruleByID(tx.itemId) then DB.unconfirmedSellCycles[tostring(tx.itemId)] = cycle.id end
    resultFor(tx.actionId, "unconfirmed")
    DB.transaction, DB.unknown = nil, nil
    DB.scheduleAfter = tx.itemId
    S.op, S.send, S.pending, S.armed, S.verify, S.closedActionId = nil, nil, nil, nil, nil, nil
    S.lastPost, S.lastPostBaseline, S.scanActive, S.rescan = nil, nil, false, false
    S.error, S.phase = "", S.running and not S.ah and "wait" or "idle"
    invalidateMarket(item(tx.itemId), false)
    S.refreshNeeded[tx.itemId] = true
    event("sell_unconfirmed", tx.itemId, tx.qty, tx.price, message)
    if S.running and S.ah then planAction() end
    S.notify = message .. "；已记录为未确认，本周期不再发布该物品。" .. (S.running and "其他条件照常处理。" or "仍保持暂停。")
    return true
end
local function orderedRules()
    local rules, ordered, first = DB.config.rules, {}, 1
    for index, rule in ipairs(rules) do
        if rule.itemId == DB.scheduleAfter then first = index % #rules + 1; break end
    end
    for offset = 0, #rules - 1 do ordered[#ordered + 1] = rules[(first + offset - 1) % #rules + 1] end
    return ordered
end
local function validSaleEvidence(value)
    if type(value) ~= "table" or type(value.rows) ~= "table" or type(value.ready) ~= "boolean"
        or type(value.tainted) ~= "boolean" then return false end
    local count = 0
    for id, row in pairs(value.rows) do
        count = count + 1
        if count > 1000 or type(id) ~= "string" or not id:match("^%d+$") or type(row) ~= "table"
            or not whole(row.qty, 1, 1000000000) or not whole(row.price, 1, 1000000000000)
            or not whole(row.sold, 0, 1000000000) or not whole(row.total, 0, 1000000000000000) then return false end
    end
    return true
end
local function pruneSaleEvidence()
    local previous, retained = type(DB.strategySales) == "table" and DB.strategySales or {}, {}
    for _, rule in ipairs(DB.config.rules) do
        local key = tostring(rule.itemId)
        if rule.enabled and rule.strategyEnabled and validSaleEvidence(previous[key]) then retained[key] = previous[key] end
    end
    DB.strategySales = retained
end
local function refreshSaleEvidence()
    pruneSaleEvidence()
    -- The exception needs complete, bounded, exact auction identities. Overflow
    -- disables only this evidence; ordinary cycle limits remain in force.
    if #S.owned > 1000 then DB.strategySales = {}; return end
    for _, rule in ipairs(DB.config.rules) do
        if rule.enabled and rule.strategyEnabled then
            local key, active, sold = tostring(rule.itemId), {}, {}
            for _, row in ipairs(S.owned) do
                if row.itemId == rule.itemId then
                    local id = tostring(row.auctionId)
                    if row.status == 0 and row.quantity > 0 then active[id] = row
                    elseif row.status == 1 then
                        local sum = sold[id] or { qty = 0, total = 0 }
                        sum.qty, sum.total = sum.qty + row.quantity, sum.total + row.totalPrice
                        sold[id] = sum
                    end
                end
            end
            local prior = DB.strategySales[key]
            local hadActive, tainted = prior and next(prior.rows) ~= nil, prior and prior.tainted or false
            if hadActive then
                for id, old in pairs(prior.rows) do
                    local current, sale = active[id], sold[id] or { qty = 0, total = 0 }
                    local left = current and current.quantity or 0
                    local delta = old.qty - left
                    if current and current.unitPrice ~= old.price or sale.qty < old.sold or sale.total < old.total
                        or delta > 0 and (sale.qty - old.sold ~= delta or sale.total - old.total ~= delta * old.price) then
                        tainted = true
                    end
                end
            end
            local rows = {}
            for id, row in pairs(active) do
                local sale = sold[id] or { qty = 0, total = 0 }
                rows[id] = { qty = row.quantity, price = row.unitPrice, sold = sale.qty, total = sale.total }
            end
            local empty = next(rows) == nil
            local ready = empty and (hadActive and not tainted or not hadActive and prior and prior.ready) or false
            DB.strategySales[key] = { rows = rows, ready = ready == true, tainted = not empty and tainted or false }
        end
    end
end
local function soldOutReady(id)
    local value = DB.strategySales and DB.strategySales[tostring(id)]
    return validSaleEvidence(value) and value.ready and next(value.rows) == nil
end
local function bagItems(id, choose)
    local total, location, count = 0, nil, 0
    local extra = Constants and Constants.InventoryConstants and Constants.InventoryConstants.NumReagentBagSlots or 0
    for bag = 0, (NUM_BAG_SLOTS or 4) + extra do
        for slot = 1, (C_Container.GetContainerNumSlots(bag) or 0) do
            local info = C_Container.GetContainerItemInfo(bag, slot)
            if info and info.itemID == id then
                total = total + (info.stackCount or 0)
                if choose and (info.stackCount or 0) > count and not info.isLocked and not info.isBound then
                    local loc = ItemLocation:CreateFromBagAndSlot(bag, slot)
                    if AH.IsSellItemValid(loc, false) then location, count = loc, info.stackCount or 0 end
                end
            end
        end
    end
    return total, location, count
end
local function ownQuantity(id)
    local n = 0
    for _, row in ipairs(S.owned) do if row.itemId == id and row.status == 0 then n = n + row.quantity end end
    return n
end
local function updateBags()
    local totals = {}
    for _, rule in ipairs(DB.config.rules) do totals[rule.itemId] = { bag = 0, owned = 0 } end
    if not next(totals) then return end
    local extra = Constants and Constants.InventoryConstants and Constants.InventoryConstants.NumReagentBagSlots or 0
    for bag = 0, (NUM_BAG_SLOTS or 4) + extra do
        for slot = 1, (C_Container.GetContainerNumSlots(bag) or 0) do
            local info = C_Container.GetContainerItemInfo(bag, slot)
            local counts = info and totals[info.itemID]
            if counts then counts.bag = counts.bag + (info.stackCount or 0) end
        end
    end
    for _, row in ipairs(S.owned) do
        local counts = totals[row.itemId]
        if counts and row.status == 0 then counts.owned = counts.owned + row.quantity end
    end
    for _, rule in ipairs(DB.config.rules) do
        local it, counts = item(rule.itemId), totals[rule.itemId]
        it.bag, it.owned = counts.bag, counts.owned
    end
end
local function baselineAuctionID(key, quantity)
    local id = type(key) == "string" and key:match("^[1-9]%d*$") and tonumber(key)
    if whole(id, 1, 9007199254740991) and whole(quantity, 0, 1000000000) then return id end
end
local function validSellBaseline(baseline)
    if type(baseline) ~= "table" then return false end
    for key, quantity in pairs(baseline) do
        if not baselineAuctionID(key, quantity) then return false end
    end
    return true
end
local function pendingTransaction()
    local tx = DB.transaction
    if not tx then return {} end
    local baseline, baselineCount, baselineComplete = arr(), 0, type(tx.baseline) == "table"
    if baselineComplete then
        for auctionId, quantity in pairs(tx.baseline) do
            baselineCount = baselineCount + 1
            local id = baselineAuctionID(auctionId, quantity)
            if not id then
                baselineComplete = false
            elseif #baseline < 100 then baseline[#baseline + 1] = { auctionId = id, quantity = quantity }
            end
        end
    end
    table.sort(baseline, function(a, b) return a.auctionId < b.auctionId end)
    return { sourceSession = tx.sourceSession or "",
        actionId = tx.actionId, kind = tx.kind, itemId = tx.itemId, qty = tx.qty, price = tx.price or 0,
        total = tx.total or 0, at = tx.at or 0, createdAuctionId = tx.createdAuctionId or 0,
        baseline = baseline, baselineComplete = baselineComplete and baselineCount <= 100 }
end
local function reconciledSell()
    local receipt = DB.reconciledSell
    if type(receipt) ~= "table" then return {} end
    return { sourceSession = receipt.sourceSession, actionId = receipt.actionId, kind = receipt.kind,
        itemId = receipt.itemId, qty = receipt.qty, price = receipt.price, total = receipt.total,
        at = receipt.at, createdAuctionId = receipt.createdAuctionId, verifiedAt = receipt.verifiedAt, status = receipt.status }
end
local function unconfirmedSell()
    local receipt = DB.unconfirmedSell
    if type(receipt) ~= "table" then return {} end
    return { sourceSession = receipt.sourceSession, actionId = receipt.actionId, kind = receipt.kind,
        itemId = receipt.itemId, qty = receipt.qty, price = receipt.price, total = receipt.total,
        at = receipt.at, createdAuctionId = receipt.createdAuctionId, recordedAt = receipt.recordedAt,
        status = receipt.status, scanCycleId = receipt.scanCycleId }
end
local function recoveryReceipt()
    local value = DB.recovery
    if type(value) ~= "table" then return {} end
    return { request = value.request, session = value.session, runId = value.runId, resultRunId = value.resultRunId,
        status = value.status, targets = arr(value.targets), at = value.at }
end
local function receiptValue(value)
    return { sourceSession = value.sourceSession, actionId = value.actionId, kind = value.kind,
        itemId = value.itemId, qty = value.qty, total = value.total or 0, price = value.price or 0,
        at = value.at, auctionId = value.auctionId or 0, status = "confirmed" }
end
local function snapshot()
    updateBags()
    local focused = type(GetCurrentKeyBoardFocus) == "function" and GetCurrentKeyBoardFocus() or nil
    local rows = arr()
    local receipts, owned, failures = arr(), arr(), arr()
    for _, receipt in ipairs(DB.receipts or {}) do receipts[#receipts + 1] = receiptValue(receipt) end
    for index = math.max(1, #(DB.failureArchive or {}) - 99), #(DB.failureArchive or {}) do
        local failure = DB.failureArchive[index]
        local tx = type(failure) == "table" and failure.transaction
        if type(tx) == "table" and (tx.kind == "buy" or tx.kind == "confirm" or tx.kind == "sell" or tx.kind == "cancel")
            and type(failure.sourceSession) == "string" and #failure.sourceSession > 0 and #failure.sourceSession <= 128
            and type(failure.actionId) == "string" and #failure.actionId > 0 and #failure.actionId <= 128
            and (failure.status == "unconfirmed" or failure.status == "not_sent" or failure.status == "target_sold")
            and whole(tx.itemId, 1, 10000000) and whole(tx.qty, 1, 10000)
            and whole(tx.price or 0, 0, 1000000000000) and whole(tx.total or 0, 0, 1000000000000000)
            and whole(failure.at, 0, 1000000000000000) then
            failures[#failures + 1] = { sourceSession = failure.sourceSession, actionId = failure.actionId,
                kind = tx.kind == "confirm" and "buy" or tx.kind, itemId = tx.itemId, qty = tx.qty,
                price = tx.price or 0, total = tx.total or 0, at = failure.at, status = failure.status }
        end
    end
    for index = 1, math.min(1000, #S.owned) do
        local row = S.owned[index]
        owned[#owned + 1] = { auctionId = row.auctionId, itemId = row.itemId, quantity = row.quantity,
            unitPrice = row.unitPrice, totalPrice = row.totalPrice, status = row.status }
    end
    for _, rule in ipairs(DB.config.rules) do
        local it, counts = item(rule.itemId), counter(rule.itemId)
        strategyDecision(rule, it)
        local priceLevels = arr()
        for index = 1, math.min(20, #it.levels) do
            local level = it.levels[index]
            priceLevels[#priceLevels + 1] = { price = level.price, quantity = level.quantity, sellers = level.sellers,
                sellersKnown = level.sellersKnown, sellersLowerBound = level.sellersLowerBound or 0, rowCount = level.rowCount, ownQuantity = level.own }
        end
        rows[#rows + 1] = { id = it.id, name = it.name, price = it.price, rawPrice = it.rawPrice,
            enabled = rule.enabled, running = S.running and rule.enabled and not DB.unknown and true or false, configRevision = S.generation,
            priceStatus = it.priceStatus, filteredLevels = it.filteredLevels, effectiveLevel = it.effectiveLevel,
            priceSellers = it.priceSellers, priceSellersLowerBound = it.priceSellersLowerBound, priceQuantity = it.priceQuantity, sellerCountKnown = it.sellerCountKnown,
            minSellers = rule.minSellers, minQuantity = rule.minQuantity, filterEnabled = rule.filterEnabled,
            ownPriceRank = it.ownPriceRank, ownRowRank = it.ownRowRank, ownPrice = it.ownPrice, ownAtLowest = it.ownAtLowest,
            ownPriceRankKnown = it.ownPriceRankKnown, ownRowRankKnown = it.ownRowRankKnown,
            strategyEnabled = rule.strategyEnabled, strategyThreshold = rule.strategyThreshold,
            aheadQuantity = it.aheadQuantity, aheadQuantityKnown = it.aheadQuantityKnown,
            strategyReferencePrice = it.strategyReferencePrice, strategyState = it.strategyState, strategyReason = it.strategyReason or "",
            queueRankKnown = false, queuePosition = "unknown",
            scanSeq = it.scanSeq or 0, priceLevels = priceLevels, priceLevelsTruncated = #it.levels > 20,
            available = it.available, owned = it.owned, bag = it.bag, bought = counts.bought, runBought = runBought(rule.itemId),
            reservedBought = reservedBought(rule.itemId), sold = counts.sold,
            at = it.at, kind = it.kind, complete = it.complete }
    end
    local intent = S.pending and { itemId = S.pending.itemId, qty = S.pending.qty, total = S.pending.total or 0, price = S.pending.price or 0, auctionId = S.pending.auctionId or 0, cancelNew = S.pending.cancelNew and true or false, postActionId = S.pending.postActionId or "" } or {}
    if S.pending and S.pending.kind == "sell" and S.pending.sellDuration ~= 2 then intent.sellDuration = S.pending.sellDuration end
    return {
        protocol = "WAA1", version = VERSION, session = S.session, seq = S.seq, ack = S.ack or "",
        configAck = S.configAck or "", configRevision = S.generation,
        ah = S.ah, running = S.running, automationStopped = S.automationStopped == true, phase = S.phase, pending = S.pending and S.pending.kind or "",
        manualBusy = monotime() < (S.manualUntil or 0), marketBusy = M.busy(),
        error = S.error, notify = S.notify, fatalError = S.fatalError and true or false, scan = S.scan, nextScan = math.max(0, math.ceil(S.nextScan - monotime())),
        spent = DB.spent, buyCount = DB.buyCount, items = rows, events = arr(S.events), unknown = DB.unknown and true or false,
        reservedSpent = reservedSpent(), reservedBuyCount = reservedBuyCount(), recovery = recoveryReceipt(),
        runId = DB.run and DB.run.id or "", runSpent = runSpent(),
        runActive = DB.run and DB.run.runningIntent ~= false or false, runStartRequest = DB.run and DB.run.startRequest or "",
        runPaused = DB.run and DB.run.runPaused == true or false,
        cycleId = DB.scanCycle and DB.scanCycle.id or 0, nextScanAt = DB.scanCycle and DB.scanCycle.nextDue or 0,
        scanInterval = DB.scanCycle and DB.scanCycle.delay or 0,
        runBuyCount = DB.run and math.max(0, DB.buyCount - (tonumber(DB.run.buyCountBase) or 0)) or 0,
        actionId = S.pending and S.pending.actionId or "", transaction = DB.transaction ~= nil, lastResult = S.lastResult,
        intent = intent, auctionMarket = M.snapshot(),
        lastPost = S.lastPost or {}, pendingTx = pendingTransaction(), reconciledSell = reconciledSell(),
        unconfirmedSell = unconfirmedSell(),
        receipts = receipts, receiptEvicted = DB.receiptEvicted or 0, failedAttempts = failures, failureEvicted = DB.failureEvicted or 0, owned = owned,
        ownedComplete = S.ownedComplete and #S.owned <= 1000 and true or false,
        telemetry = {
            challenge = S.challenge, publishedAt = S.publishedAt or GetTimePreciseSec(), frameSeq = S.seq,
            transportGeneration = S.transportGeneration, receiverReady = S.receiverReady,
            receiverNonce = S.receiverNonce, receiverOpenedAt = S.receiverOpenedAt,
            receiverRemaining = math.max(0, S.receiverDeadline - monotime()),
            uiBusy = type(GetCurrentKeyBoardFocus) ~= "function" or (focused ~= nil and focused ~= receiverBox), manualBusy = monotime() < (S.manualUntil or 0), marketBusy = M.busy(), marketScopeDiag = M.scopeDiagnostic(), reject = S.receiverReject, keys = S.keys, bindings = S.bindings, uiVersion = UI_VERSION,
            rulesVersion = 4, hotConfigVersion = 1, randomIntervalVersion = 1, recoveryVersion = 1, fairSchedulingVersion = 1, tradeSafetyVersion = 1, auctionDurationVersion = 1, buyStagesVersion = 1, sellContinueVersion = 1, manualRecoveryVersion = 1, stopVersion = 1, stopKeyVersion = 1, pauseResumeVersion = 1, universalPauseVersion = 1, autonomousRecoveryVersion = 1, marketVersion = 1, focusCheckSupported = type(GetCurrentKeyBoardFocus) == "function",
            bootstrapNonce = S.bootstrapNonce, bootstrapActive = S.bootstrapActive,
            bootstrapBits = #S.bootstrapBuffer, bootstrapRemaining = math.max(0, S.bootstrapDeadline - monotime()),
            anchor = { format = "WAA2_ANCHOR_4", tableAddress = telemetryAnchorAddress, beginMarker = telemetryAnchor[1], endMarker = telemetryAnchor[4], slots = 4 },
        },
    }
end
local function adler32(text)
    local a, b = 1, 0
    for index = 1, #text do a = (a + string.byte(text, index)) % 65521; b = (b + a) % 65521 end
    return string.format("%04x%04x", b, a)
end
publishTelemetry = function()
    if not DB then return end
    S.seq, S.publishedAt = S.seq + 1, GetTimePreciseSec()
    local value = snapshot()
    local payload = json(value)
    if #payload > 900000 then value.events = arr(); payload = json(value) end
    if #payload > 900000 then return end
    local identity = S.session .. "|" .. S.seq .. "|" .. S.challenge
    local envelope = "WAA2_BEGIN|" .. identity .. "|" .. #payload .. "|" .. adler32(payload) .. "\n" .. payload .. "\nWAA2_END|" .. identity
    _G.WAA_TelemetryEnvelope = envelope
    telemetryAnchor[2] = envelope
    telemetryAnchor[3] = S.seq
end
local function exportData()
    if not DB then return end
    if closeReceiver then closeReceiver("diagnostic", true) end
    commandBox:ClearFocus(); commandFrame:Hide()
    S.seq = S.seq + 1
    exportFrame:Show()
    exportBox:SetText(json(snapshot()))
    exportBox:SetFocus()
    exportBox:HighlightText()
end
local function showCommand()
    if closeReceiver then closeReceiver("diagnostic", true) end
    exportBox:ClearFocus(); exportFrame:Hide()
    commandFrame:Show(); commandBox:SetText(""); commandBox:SetFocus()
end
local function canSend()
    local now = monotime()
    while S.queryTimes[1] and now - S.queryTimes[1] >= 60 do table.remove(S.queryTimes, 1) end
    if #S.queryTimes >= 90 then return false end
    if type(AH.IsThrottledMessageSystemReady) == "function" and not AH.IsThrottledMessageSystemReady() then return false end
    return true
end
local function quoteActive()
    local remaining = AH.GetQuoteDurationRemaining()
    return type(remaining) == "number" and remaining > 0 and remaining < math.huge
end
local ownRead, readHooks = false, {}
local function abandonRead(message)
    if DB.transaction or DB.unknown then return false end
    local actionId = S.pending and S.pending.actionId or S.op and S.op.kind == "quote" and S.op.intent.actionId
    clearPending()
    if actionId then
        S.cancelledReadActionId = actionId
        S.lastResult = { actionId = actionId, status = "not_sent" }
    end
    S.op, S.send, S.scanActive, S.rescan, S.ownedComplete = nil, nil, false, false, false
    for _, rule in ipairs(DB.config.rules) do invalidateMarket(item(rule.itemId), not rule.enabled) end
    S.error, S.phase, S.notify = "", "idle", message
    return true
end
local function externalQuery()
    if ownRead or not DB or not S.ah then return end
    if M.busy() then M.release("cancelled", "手动拍卖查询开始，本次采集已取消。") end
    S.manualUntil = monotime() + 2
    local resume = S.running or S.scanActive or S.op or S.send or S.readResume
    if resume and abandonRead("正在让出拍卖查询，手动浏览结束后自动继续。") then S.readResume = S.running end
end
local function installReadHooks()
    if type(hooksecurefunc) ~= "function" then return end
    for _, name in ipairs({ "SendSearchQuery", "SendSellSearchQuery", "SendBrowseQuery", "QueryOwnedAuctions",
        "RequestMoreCommoditySearchResults", "RequestMoreItemSearchResults", "RequestMoreBrowseResults",
        "RefreshCommoditySearchResults", "RefreshItemSearchResults", "SearchForItemKeys", "SearchForFavorites" }) do
        if not readHooks[name] and type(AH[name]) == "function" then
            local ok = pcall(hooksecurefunc, AH, name, externalQuery)
            if ok then readHooks[name] = true end
        end
    end
    if not readHooks.ReplicateItems and type(AH.ReplicateItems) == "function" then
        local ok = pcall(hooksecurefunc, AH, "ReplicateItems", M.externalReplicate)
        if ok then readHooks.ReplicateItems = true end
    end
    M.replicateHookInstalled = readHooks.ReplicateItems == true
end
local function recoverRead(message)
    local read = S.op or S.send and S.send.extra
    local kind = S.op and S.op.kind or S.send and S.send.kind
    if not DB.transaction and not DB.unknown and #DB.config.rules > 1 and S.scanActive and kind == "search" and read and read.id then
        local id = read.id
        archiveFailure({kind="read", itemId=id}, "not_sent", message)
        deferItem(id)
        DB.scheduleAfter = id
        invalidateMarket(item(id), false)
        S.refreshNeeded[id] = true
        S.strategyRefreshes = S.strategyRefreshes or {}
        S.strategyRefreshes[id] = true
        S.op, S.send = nil, nil
        event("read_skipped", id, 0, 0, message)
        nextItem()
        return true
    end
    local failedId = S.op and S.op.intent and S.op.intent.itemId
    if failedId then deferItem(failedId) end
    cancelOwnQuote()
    if not abandonRead(message) then return false end
    ensureScanCycle(false)
    S.readRecoveryCount = (S.readRecoveryCount or 0) + 1
    if S.readRecoveryCount <= 2 then
        S.readResume, S.readRetryAt = S.running, monotime() + 2
        event("read_retry", 0, S.readRecoveryCount, 0, message)
    else
        S.readResume, S.readRetryAt = false, nil
        ensureScanCycle(false)
        S.readDeferredUntil = math.max(monotime() + 2, S.nextScan)
        S.notify = "本轮只读查询重试已达上限，等待下轮自动查价。"
        event("read_deferred", 0, S.readRecoveryCount, 0, S.notify)
    end
    return true
end
local function readRequest(kind, send, extra)
    if M.busy() and not (M.status == "queued" and DB.transaction) then return end
    if S.automationStopped then return end
    if not S.ah then S.phase, S.notify = "wait", "请打开拍卖行。"; return end
    if not DB.transaction and (monotime() < (S.manualUntil or 0) or monotime() < (S.readDeferredUntil or 0)) then
        S.scanActive, S.readResume, S.phase = false, S.running, "idle"
        return
    end
    S.readResume = false
    S.send = { kind = kind, fn = send, extra = extra or {}, untilTime = monotime() + 15 }
    S.phase = "scanning"
end
local function successTransaction(message)
    local tx = DB.transaction
    if not tx then return end
    local recheck = S.verify and S.verify.recheck
    if recheck then
        DB.reconciledSell = { sourceSession = tx.sourceSession, actionId = tx.actionId, kind = "sell",
            itemId = tx.itemId, qty = tx.qty, price = tx.price, total = tx.total or 0,
            at = tx.at, createdAuctionId = tx.createdAuctionId or 0, verifiedAt = epoch(), status = "confirmed" }
    end
    local counts = counter(tx.itemId)
    if tx.kind == "buy" then
        counts.bought = counts.bought + tx.qty
        DB.spent, DB.buyCount = DB.spent + tx.total, DB.buyCount + tx.qty
    elseif tx.kind == "sell" then counts.sold = counts.sold + tx.qty
    elseif tx.kind == "cancel" and tx.cancelNew and S.lastPost then S.lastPost.cancelled = true end
    if tx.sourceSession and tx.sourceSession ~= "" then
        DB.receipts = DB.receipts or {}
        local receipt = receiptValue(tx)
        receipt.at = epoch()
        receipt.auctionId = tx.kind == "sell" and (tx.receiptAuctionId or 0) or (tx.auctionId or 0)
        DB.receipts[#DB.receipts + 1] = receipt
        if #DB.receipts > 1000 then
            table.remove(DB.receipts, 1)
            DB.receiptEvicted = (DB.receiptEvicted or 0) + 1
        end
    end
    event(tx.kind .. "_confirmed", tx.itemId, tx.qty, tx.price or 0, message)
    resultFor(tx.actionId, "confirmed")
    if S.attemptFailures then S.attemptFailures[tx.itemId] = nil end
    if S.attemptAfter then S.attemptAfter[tx.itemId] = nil end
    DB.transaction, DB.unknown, S.op, S.pending, S.verify = nil, nil, nil, nil, nil
    S.error, S.notify = "", message
    DB.scheduleAfter = tx.itemId
    invalidateMarket(item(tx.itemId), false)
    S.refreshNeeded[tx.itemId] = true
    if S.strategyRefreshes then S.strategyRefreshes[tx.itemId] = nil end
    if recheck then
        S.running, S.phase, S.lastPost, S.lastPostBaseline = false, "idle", nil, nil
    elseif S.ah then planAction() else S.phase = "wait" end
end
requestOwned = function(purpose, auctionId)
    if M.busy() and not (M.status == "queued" and DB.transaction) then return end
    S.ownedComplete = false
    readRequest("owned", function()
        AH.QueryOwnedAuctions({ { sortOrder = Enum.AuctionHouseSortOrder.Name, reverseSort = false } })
    end, { purpose = purpose, auctionId = auctionId })
end
local function beginSellVerification(recheck)
    S.verify = { transaction = DB.transaction, attempts = 1, deadline = monotime() + 8, recheck = recheck == true }
    requestOwned("verify")
end
local function sellEvidence(tx)
    if not validSellBaseline(tx.baseline) or DB.unconfirmedSellIdOverflow then return end
    local previousIds = DB.unconfirmedSellAuctionIds or {}
    if tx.createdAuctionId and previousIds[tostring(tx.createdAuctionId)] then return end
    if tx.createdAuctionId and tx.baseline[tostring(tx.createdAuctionId)] == nil then
        local active, sold, found = 0, 0, false
        for _, row in ipairs(S.owned) do
            if row.auctionId == tx.createdAuctionId then
                if row.itemId ~= tx.itemId then return end
                if row.status == 0 and row.unitPrice == tx.price then active = active + row.quantity
                elseif row.status == 1 and row.totalPrice == row.quantity * tx.price then sold = sold + row.quantity
                else return end
                found = true
            end
        end
        if found and active + sold == tx.qty then
            return { auctionId = tx.createdAuctionId, itemId = tx.itemId, quantity = tx.qty,
                unitPrice = tx.price, activeQuantity = active }
        end
        return
    end
    local match
    for _, row in ipairs(S.owned) do
        if row.itemId == tx.itemId and row.status == 0 and row.unitPrice == tx.price and (not tx.createdAuctionId or row.auctionId == tx.createdAuctionId)
            and not previousIds[tostring(row.auctionId)] then
            local previous = tx.baseline[tostring(row.auctionId)] or 0
            if type(previous) == "number" and previous >= 0 and previous == math.floor(previous) and row.quantity - previous == tx.qty then
                if match then return end
                match = row
            end
        end
    end
    return match
end
local function retrySellVerification()
    local verify = S.verify
    if not verify or verify.transaction ~= DB.transaction then
        fail("发布核验身份异常，已停止。", true)
        return
    end
    if monotime() >= verify.deadline then recordUnconfirmedSell("上架结果未在核验窗口内确认"); return end
    verify.nextAttempt = verify.attempts < 3 and monotime() + 1 or nil
    S.phase, S.notify = "wait", "新增挂单暂未出现在完整列表中，等待只读重查；不会再次发布。"
end
local function finishSellVerification()
    local tx = DB.transaction
    local matched = tx and tx.kind == "sell" and sellEvidence(tx)
    if not matched then return false end
    local new = tx.baseline[tostring(matched.auctionId)] == nil
    local sold = matched.activeQuantity == 0
    local safe = new and not sold
    tx.receiptAuctionId = new and matched.auctionId or 0
    if not (S.verify and S.verify.recheck) then
        local candidates = arr({ { auctionId = matched.auctionId, itemId = matched.itemId,
            quantity = matched.quantity, unitPrice = matched.unitPrice } })
        S.lastPost = { session = S.session, actionId = tx.actionId, safe = safe, cancelled = false,
            sold = sold, auctions = safe and candidates or arr() }
        S.lastPostBaseline = tx.baseline
    end
    local message = new and "已按完整挂单及成交证据核实发布。" or "已核实同价旧挂单数量增量；禁止定向撤回旧ID。"
    if S.verify and S.verify.recheck then message = "只读复核已确认原发布交易；累计额度保留，仍保持暂停。" end
    successTransaction(message)
    return true
end
local function refreshOwnedCache()
    S.ownedComplete = false
    if AH.HasFullOwnedAuctionResults and not AH.HasFullOwnedAuctionResults() then return false end
    local rows, byID = {}, {}
    local count = AH.GetNumOwnedAuctions()
    if not whole(count, 0, 100000) then return false end
    for index = 1, count do
        local row = AH.GetOwnedAuctionInfo(index)
        if type(row) == "table" and type(row.itemKey) == "table" and whole(row.auctionID, 1, 9007199254740991)
            and whole(row.itemKey.itemID, 1, 10000000) and whole(row.quantity, 0, 1000000000)
            and whole(row.buyoutAmount or row.bidAmount or 0, 0, 1000000000000000) and whole(row.status, 0, 10) then
            local quantity, rawPrice = row.quantity or 0, row.buyoutAmount or row.bidAmount or 0
            local value = { auctionId = row.auctionID, itemId = row.itemKey.itemID, quantity = quantity, unitPrice = row.status == 0 and rawPrice or 0, totalPrice = row.status == 0 and rawPrice * quantity or rawPrice, status = row.status }
            local previous = byID[value.auctionId]
            if previous and (previous.itemId ~= value.itemId or previous.status == 0 and value.status == 0) then return false end
            rows[#rows + 1] = value
            -- Partial sales may return active and sold rows under the same auction ID.
            -- Keep every row as evidence, but never hide an active remainder behind a sold row.
            if not previous or value.status == 0 or previous.status ~= 0 and value.status == 1 then
                byID[value.auctionId] = value
            end
        else return false end
    end
    local changed, affected = false, {}
    for auctionId, row in pairs(byID) do
        local previous = S.ownedByID[auctionId]
        if not previous or previous.itemId ~= row.itemId or previous.quantity ~= row.quantity or previous.unitPrice ~= row.unitPrice or previous.totalPrice ~= row.totalPrice or previous.status ~= row.status then
            changed, affected[row.itemId] = true, true
            if previous then affected[previous.itemId] = true end
        end
    end
    for auctionId, previous in pairs(S.ownedByID) do
        if not byID[auctionId] then changed, affected[previous.itemId] = true, true end
    end
    S.owned, S.ownedByID = rows, byID
    S.ownedComplete = true
    S.ownedAt = type(AH.HasFullOwnedAuctionResults) == "function" and epoch() or nil
    if S.ownedAt then refreshSaleEvidence() end
    for id in pairs(affected) do
        local it, rule = S.items[id], ruleByID(id)
        if it then
            it.ownedRevision = (it.ownedRevision or 0) + 1
            invalidateMarket(it, rule and not rule.enabled)
            if rule and rule.enabled then
                S.refreshNeeded[id] = true
                if soldOutReady(id) and S.strategyRefreshes then S.strategyRefreshes[id] = nil end
            end
        end
    end
    updateBags()
    return true, changed
end
local function newPostRow(auctionId)
    local post = S.lastPost
    if not post or post.session ~= S.session or not post.safe or post.cancelled or post.sold or #post.auctions ~= 1 then return nil end
    local expected = post.auctions[1]
    if expected.auctionId ~= auctionId or not S.lastPostBaseline or S.lastPostBaseline[tostring(auctionId)] ~= nil then return nil end
    local row = S.ownedByID[auctionId]
    if not row or row.status ~= 0 or row.itemId ~= expected.itemId or row.quantity < 1 or row.quantity > expected.quantity or row.unitPrice ~= expected.unitPrice then return nil end
    return row, expected
end
finishOwned = function()
    local op = S.op
    if not op or not refreshOwnedCache() then return end
    S.op = nil
    if op.purpose == "verify" then
        local tx = DB.transaction
        if not tx then fail("缺少交易核验记录。", true); return end
        if tx.kind == "cancel" then
            local remaining = S.ownedByID[tx.auctionId]
            if remaining and remaining.status == 1 then
                resultFor(tx.actionId, "target_sold")
                event("cancel_target_sold", tx.itemId, tx.qty, tx.price, "撤单目标已售出，不能记为撤单成功。")
                if tx.cancelNew and S.lastPost then S.lastPost.sold = true end
                DB.transaction, DB.unknown, S.op, S.pending, S.armed = nil, nil, nil, nil, nil
                deferItem(tx.itemId)
                archiveFailure(tx, "target_sold", "撤单目标已售出，撤单未确认。")
                S.phase, S.error, S.notify = "idle", "", "撤单目标已售出，本次跳过，原规则继续。"
                if S.running then planAction() end
            elseif not remaining or remaining.status ~= 0 then successTransaction("已核实下架目标消失。")
            else skipAttempt("下架结果未核实", true) end
        elseif tx.kind == "sell" then
            if not finishSellVerification() then retrySellVerification() end
        end
    elseif op.purpose == "cancelnew" then
        local row = newPostRow(op.auctionId)
        if not row then skipAttempt("本次新挂单白名单、数量或在售状态不匹配，未撤单。", false); return end
        setPending({ kind = "cancel", cancelNew = true, itemId = row.itemId, auctionId = row.auctionId, qty = row.quantity, price = row.unitPrice, generation = S.generation, validatedAt = monotime(), postActionId = S.lastPost.actionId })
        S.phase, S.notify = "ready", "本次新挂单已核实；等待ARM和真实按键，仅撤此新ID。"
    elseif op.purpose == "replan" then
        if S.running and #DB.config.rules > 0 then planAction() else S.phase = "idle" end
    elseif S.scanActive then nextItem()
    else S.phase = "idle" end
end
local function itemMetadata(id)
    local name, _, _, _, _, _, _, maxStack = C_Item.GetItemInfo(id)
    local it = item(id)
    if name then it.name = name end
    if maxStack then it.kind = maxStack > 1 and "commodity" or "item" end
    return it
end
requestItemNames = function()
    for _, rule in ipairs(DB.config.rules) do
        local id = rule.itemId
        itemMetadata(id)
        if not S.nameRequests[id] and type(C_Item.RequestLoadItemDataByID) == "function" then
            S.nameRequests[id] = true
            C_Item.RequestLoadItemDataByID(id)
        end
    end
end
nextItem = function()
    if M.busy() then S.scanActive = false; return end
    if S.automationStopped or not S.scanActive then return end
    if S.scanGeneration ~= S.generation then completeScan(); return end
    S.scanIndex = S.scanIndex + 1
    local rule = S.scanRules[S.scanIndex]
    if not rule then completeScan(); return end
    if not itemReady(rule.itemId) then nextItem(); return end
    local id = rule.itemId
    local it = itemMetadata(id)
    invalidateMarket(it, false)
    local key = AH.MakeItemKey(id, 0, 0, 0)
    readRequest("search", function()
        if it.kind == "item" then AH.SendSellSearchQuery(key, {}, true)
        else AH.SendSearchQuery(key, {}, true) end
        S.queryTimes[#S.queryTimes + 1] = monotime()
    end, { id = id, key = key, pages = 0, ownedRevision = it.ownedRevision or 0, resultKind = it.kind == "item" and "item" or "commodity" })
end
startScan = function(advanceCycle)
    if M.busy() then return end
    if not DB or S.automationStopped or DB.unknown or DB.transaction then return end
    if S.op or S.send then S.rescan = true; return end
    if not S.ah then S.phase, S.notify = "wait", "请打开拍卖行。"; return end
    M.recheck = nil
    ensureScanCycle(advanceCycle == true)
    clearPending()
    S.error, S.scanActive, S.scanIndex, S.partialScan = "", true, 0, false
    S.scanRules = {}
    for _, rule in ipairs(orderedRules()) do
        if rule.enabled and itemReady(rule.itemId) then S.scanRules[#S.scanRules + 1] = rule
        elseif not rule.enabled then invalidateMarket(item(rule.itemId), true) end
    end
    S.scanGeneration, S.rescan = S.generation, false
    S.strategyRefreshes = {}
    if #S.scanRules == 0 then completeScan(); return end
    S.notify = "正在读取自己的挂单并依次查价。"
    requestOwned("scan")
end
startTargetScan = function(id)
    if M.busy() then return end
    if M.recheck then startScan(); return end
    if S.automationStopped or not itemReady(id) or S.op or S.send or DB.transaction or DB.unknown then return end
    local rule = ruleByID(id)
    if not rule or not rule.enabled then return end
    clearPending()
    S.scanActive, S.scanIndex, S.partialScan = true, 0, true
    S.scanRules, S.scanGeneration, S.rescan = { rule }, S.generation, false
    S.notify = "目标行情超过15秒，正在重新核实 " .. item(id).name .. "。"
    event("refresh", id, 0, 0, S.notify)
    requestOwned("scan")
end
local function collectMarket(rows, commodity)
    local byPrice, levels, available, malformed, ownRowRank = {}, {}, 0, false, 0
    local marketRows = {}
    for index, row in ipairs(rows) do
        local price
        if commodity then price = row.unitPrice else price = row.buyoutAmount end
        local quantity = row.quantity
        local hasOwn = row.containsOwnerItem == true or (type(row.owners) == "table" and row.owners[1] == "player")
        local own
        if commodity then
            own = row.numOwnerItems
            if own == nil and not hasOwn then own = 0 end
        else own = row.containsAccountItem and quantity or 0 end
        marketRows[index] = { price = price, quantity = quantity, own = own,
            ownKnown = commodity and whole(quantity, 1, 1000000000) and whole(row.numOwnerItems, 0, quantity)
                and (not hasOwn or row.numOwnerItems > 0) or not commodity }
        if not whole(price, 1, 1000000000000) or not whole(quantity, 1, 1000000000) or not whole(own, 0, quantity or 0) then
            malformed = true
        else
            if (hasOwn or own > 0) and ownRowRank == 0 then ownRowRank = index end
            local level = byPrice[price]
            if not level then
                level = { price = price, quantity = 0, own = 0, rowCount = 0, sellers = 0, sellersKnown = false, sellersLowerBound = 0,
                    ownerSet = {}, ownersComplete = true }
                byPrice[price], levels[#levels + 1] = level, level
            end
            local sellers = row.totalNumberOfOwners
            local sellersKnown = whole(sellers, 1, quantity)
            if sellersKnown then level.sellersLowerBound = math.max(level.sellersLowerBound, sellers) end
            level.rowCount = level.rowCount + 1
            level.quantity, level.own = level.quantity + quantity, level.own + own
            available = available + quantity - own
            if level.rowCount == 1 then level.sellers, level.sellersKnown = sellersKnown and sellers or 0, sellersKnown end
            local ownerSet, ownerCount, completeOwners = {}, 0, sellersKnown and type(row.owners) == "table"
            if completeOwners then
                for _, owner in ipairs(row.owners) do
                    if type(owner) ~= "string" or owner == "" then completeOwners = false; break end
                    if not ownerSet[owner] then ownerSet[owner], ownerCount = true, ownerCount + 1 end
                end
                completeOwners = completeOwners and ownerCount == sellers and #row.owners == sellers
            end
            level.ownersComplete = level.ownersComplete and completeOwners
            if completeOwners then for owner in pairs(ownerSet) do level.ownerSet[owner] = true end end
        end
    end
    table.sort(levels, function(a, b) return a.price < b.price end)
    for _, level in ipairs(levels) do
        local ownerCount = 0
        for _ in pairs(level.ownerSet) do ownerCount = ownerCount + 1 end
        level.sellersLowerBound = math.max(level.sellersLowerBound, ownerCount)
        if level.rowCount > 1 then
            level.sellers, level.sellersKnown = 0, level.ownersComplete
            if level.sellersKnown then level.sellers = ownerCount end
        end
        -- Seller identities are only used transiently for same-price deduplication.
        level.ownerSet, level.ownersComplete = nil, nil
    end
    return levels, available, malformed, ownRowRank, marketRows
end
local function applyMarket(rule, it, levels, malformed, empty, ownRowRank)
    it.rawPrice = levels[1] and levels[1].price or 0
    if it.kind ~= "commodity" then it.priceStatus = "unsupported"; return end
    if malformed then it.priceStatus = "unknown"; return end
    if ownRowRank > 0 then it.ownRowRank, it.ownRowRankKnown = ownRowRank, true end
    for index, level in ipairs(levels) do
        if level.own > 0 then
            it.ownPrice, it.ownPriceRank, it.ownPriceRankKnown, it.ownAtLowest = level.price, index, true, index == 1
            break
        end
    end
    if empty then it.priceStatus = "empty"; return end
    for index, level in ipairs(levels) do
        local enoughQuantity = level.quantity >= rule.minQuantity
        local enoughSellers = (level.sellersKnown and level.sellers or level.sellersLowerBound or 0) >= rule.minSellers
        if rule.filterEnabled and enoughQuantity and not enoughSellers and not level.sellersKnown then it.priceStatus = "unknown"; return end
        if not rule.filterEnabled or (enoughSellers and enoughQuantity) then
            it.price, it.priceStatus, it.effectiveLevel = level.price, "valid", index
            it.priceSellers, it.priceSellersLowerBound, it.priceQuantity, it.sellerCountKnown = level.sellers, level.sellersLowerBound or 0, level.quantity, level.sellersKnown
            return
        end
        it.filteredLevels = it.filteredLevels + 1
    end
    it.priceStatus = #levels > 0 and "filtered" or "unknown"
end
local function readSearch(kind)
    local op = S.op
    if not op or op.kind ~= "search" or op.resultKind and op.resultKind ~= kind then return end
    local id, key = op.id, op.key
    if S.scanGeneration ~= S.generation then
        S.op = nil
        if S.scanActive then completeScan() end
        return
    end
    if (op.ownedRevision or 0) ~= (item(id).ownedRevision or 0) then
        -- A query begun before an owned-listing change cannot restore current ranking or prices.
        S.op = nil
        S.refreshNeeded[id] = true
        if S.scanActive then S.rescan = true; completeScan() end
        return
    end
    local commodity = kind == "commodity"
    local full = commodity and AH.HasFullCommoditySearchResults(id) or (not commodity and AH.HasFullItemSearchResults(key))
    if not full then
        if op.pages >= 100 then recoverRead("本物品查询分页超限，暂时跳过。") return end
        readRequest("search", function()
            if commodity then AH.RequestMoreCommoditySearchResults(id) else AH.RequestMoreItemSearchResults(key) end
        end, { id = id, key = key, pages = op.pages + 1, ownedRevision = op.ownedRevision or 0, resultKind = kind })
        S.op = nil
        return
    end
    local it = itemMetadata(id)
    local rows, missing = {}, false
    it.kind = kind
    local count = commodity and AH.GetNumCommoditySearchResults(id) or AH.GetNumItemSearchResults(key)
    if not whole(count, 0, 100000) then recoverRead("本物品行情数量不合法，暂时跳过。") return end
    for index = 1, count do
        local row
        if commodity then row = AH.GetCommoditySearchResultInfo(id, index)
        else row = AH.GetItemSearchResultInfo(key, index) end
        if type(row) ~= "table" then missing = true; row = {} end
        rows[index] = row
    end
    local levels, available, malformed, ownRowRank, marketRows = collectMarket(rows, commodity)
    local rule = ruleByID(id)
    invalidateMarket(it, not rule or not rule.enabled)
    it.at, it.scanSeq = epoch(), (it.scanSeq or 0) + 1
    if rule and rule.enabled and S.scanGeneration == S.generation then
        it.levels, it.available, it.complete = levels, available, not (missing or malformed)
        it.marketRows = marketRows
        applyMarket(rule, it, levels, missing or malformed, count == 0, ownRowRank)
        S.refreshNeeded[id] = not it.complete or nil
        if not it.complete then deferItem(id); event("read_skipped", id, 0, 0, "行情不完整，本次跳过。") end
    end
    event("scan", id, available, it.price, commodity and "商品完整行情" or "普通物品行情（交易未支持）")
    S.op = nil
    nextItem()
end
local function buyPlan(rule, it)
    if not rule.enabled or not rule.buyEnabled then return end
    local stage, index, remaining = currentBuyStage(rule)
    if not stage or stage.buyMax <= 0 or stage.buyBatch <= 0 then return end
    local qty, total = 0, 0
    local left = math.min(stage.buyBatch, remaining)
    local money = math.min(DB.config.budget - committedSpent(), GetMoney())
    if left <= 0 or money <= 0 then return end
    for _, level in ipairs(it.levels) do
        if level.price > stage.buyMax then break end
        local take = math.min(left - qty, math.max(0, level.quantity - level.own), math.floor((money - total) / level.price))
        if take > 0 then qty, total = qty + take, total + take * level.price end
        if qty >= left then break end
    end
    if qty > 0 then return { kind = "buy", itemId = rule.itemId, qty = qty, total = total, price = math.ceil(total / qty),
        generation = S.generation, buyStage = index, buyStagesSignature = buyStagesSignature(rule) } end
end
local function sellPrice(rule, it)
    if not rule.enabled or not rule.sellEnabled then return end
    local price
    if it.priceStatus == "valid" then price = it.price
    elseif it.priceStatus == "empty" then price = rule.sellFallback end
    if price and price > 0 and (rule.sellMode == "market" or price >= rule.sellMin) then return price end
end
strategyDecision = function(rule, it)
    it.aheadQuantity, it.aheadQuantityKnown, it.strategyReferencePrice = 0, false, 0
    it.strategyState = rule.strategyEnabled and "unknown" or "disabled"
    it.strategyReason = rule.strategyEnabled and "等待完整、新鲜且一致的行情与自有挂单" or "未启用策略挂单"
    if DB.scanCycle and type(DB.unconfirmedSellCycles) == "table"
        and DB.unconfirmedSellCycles[tostring(rule.itemId)] == DB.scanCycle.id then
        it.strategyState, it.strategyReason = "wait_interval", "本周期已有未确认上架，等待下个正常查价周期"
        return false
    end
    if not rule.strategyEnabled then return true end
    if not rule.enabled or not rule.sellEnabled or rule.sellBatch <= 0 or rule.maxListed <= 0 then
        it.strategyState, it.strategyReason = "limit", "卖出未启用或批量、在售上限为零"; return false
    end
    local postedCycle = DB.strategyPostCycle and DB.strategyPostCycle[tostring(rule.itemId)]
    local restock = soldOutReady(rule.itemId)
    if DB.scanCycle and postedCycle == DB.scanCycle.id and not restock then
        it.strategyState, it.strategyReason = "wait_interval", "本周期已挂一批；等待下周期或确认全部售完"
        return false
    end
    local now = epoch()
    if not it.complete or it.kind ~= "commodity" or not it.marketRows or not S.ownedComplete
        or not S.ownedAt or now - S.ownedAt < 0 or now - S.ownedAt > 15
        or not it.at or now - it.at < 0 or now - it.at > 15 then return false end
    local ownedByPrice, marketOwn, total, reference = {}, {}, 0, nil
    for _, row in ipairs(S.owned) do
        if row.itemId == rule.itemId and row.status == 0 and row.quantity > 0 then
            if not whole(row.unitPrice, 1, 1000000000000) then return false end
            total = total + row.quantity
            ownedByPrice[row.unitPrice] = (ownedByPrice[row.unitPrice] or 0) + row.quantity
            reference = not reference and row.unitPrice or math.min(reference, row.unitPrice)
        end
    end
    local previousPrice = 0
    for _, row in ipairs(it.marketRows) do
        if not row.ownKnown or not whole(row.price, 1, 1000000000000)
            or not whole(row.quantity, 1, 1000000000) or not whole(row.own, 0, row.quantity)
            or row.price < previousPrice then return false end
        previousPrice = row.price
        if row.own > 0 then marketOwn[row.price] = (marketOwn[row.price] or 0) + row.own end
    end
    -- Both complete views must agree at every owned price before absence means sold out.
    for price, quantity in pairs(ownedByPrice) do if marketOwn[price] ~= quantity then return false end end
    for price, quantity in pairs(marketOwn) do if ownedByPrice[price] ~= quantity then return false end end
    if total == 0 then
        it.aheadQuantityKnown, it.strategyState = true, "first_batch"
        it.strategyReason = restock and "已确认全部售完；重新核价后补一批" or "完整查询确认无在售，准备首批"
    else
        local ahead, found = 0, false
        for _, row in ipairs(it.marketRows) do
            if row.price == reference and row.own > 0 then
                -- A mixed row cannot establish the position of this player's items within it.
                if row.quantity ~= row.own then return false end
                found = true; break
            end
            if row.price > reference then return false end
            ahead = ahead + row.quantity - row.own
        end
        if not found then return false end
        it.aheadQuantity, it.aheadQuantityKnown, it.strategyReferencePrice = ahead, true, reference
        local target = sellPrice(rule, it)
        if target and target < reference then it.strategyState, it.strategyReason = "follow_lower", "有效市价下降，按新价格跟挂一批"
        elseif target and target == reference then
            local sameAhead = 0
            for _, row in ipairs(it.marketRows) do
                if row.price == reference and row.own > 0 then break end
                if row.price == reference then sameAhead = sameAhead + row.quantity end
            end
            it.strategyState = sameAhead > 0 and "append_batch" or "wait_sellout"
            it.strategyReason = sameAhead > 0 and "同价有人排在前方，准备追加一批" or "本人位于有效价前方，等待全部售完"
        else it.strategyState, it.strategyReason = "wait_sellout", "当前没有合适跟挂价，等待全部售完" end
    end
    if total >= rule.maxListed or (it.bag or 0) <= 0 or not sellPrice(rule, it) then
        it.strategyState = "limit"
        it.strategyReason = total >= rule.maxListed and "已达在售上限" or (it.bag or 0) <= 0 and "背包没有可售库存"
            or "有效售价未确认或低于设置底价"
        return false
    end
    return it.strategyState ~= "wait_sellout"
end
planAction = function()
    if M.busy() or M.recheck then return end
    if not S.running or DB.unknown or DB.transaction or not S.ah then return end
    if S.op or S.send or S.scanActive or S.pending and (S.pending.kind == "confirm" or S.pending.cancelNew) then return end
    clearPending()
    updateBags()
    local refresh
    for _, rule in ipairs(orderedRules()) do
        local it = item(rule.itemId)
        local strategyAllowsSell = strategyDecision(rule, it)
        local candidate
        if rule.enabled and itemReady(rule.itemId) and it.complete and it.kind == "commodity" then
            candidate = buyPlan(rule, it)
            if not candidate and strategyAllowsSell and rule.sellEnabled and rule.sellBatch > 0 and rule.maxListed > it.owned then
                local price = sellPrice(rule, it)
                if price then
                    local _, location, stack = bagItems(rule.itemId, true)
                    local qty = math.min(rule.sellBatch, rule.maxListed - it.owned, stack)
                    if location and qty > 0 then candidate = { kind = "sell", itemId = rule.itemId, qty = qty, price = price, sellDuration = rule.sellDuration or DEFAULT_SELL_DURATION, generation = S.generation } end
                end
            end
        end
        if candidate and epoch() - it.at >= 0 and epoch() - it.at <= 15 then
            S.pending = candidate
            break
        end
        local stage = currentBuyStage(rule)
        local wantsBuy = rule.buyEnabled and stage and stage.buyMax > 0 and stage.buyBatch > 0
            and DB.config.budget > committedSpent()
        local wantsSell = rule.sellEnabled and rule.sellBatch > 0 and rule.maxListed > it.owned and it.bag > 0
            and not (DB.scanCycle and type(DB.unconfirmedSellCycles) == "table" and DB.unconfirmedSellCycles[tostring(rule.itemId)] == DB.scanCycle.id)
            and (not rule.strategyEnabled or it.strategyState == "unknown")
        if not refresh and rule.enabled and itemReady(rule.itemId) and it.kind == "commodity" and (candidate or
            (wantsBuy or wantsSell) and (S.refreshNeeded[rule.itemId] or it.complete and
                (epoch() - it.at > 15 or S.ownedAt and epoch() - S.ownedAt > 15)))
            and not (S.strategyRefreshes and S.strategyRefreshes[rule.itemId]) then refresh = rule.itemId end
    end
    if not S.pending and refresh then
        S.strategyRefreshes = S.strategyRefreshes or {}
        S.strategyRefreshes[refresh] = true
        startTargetScan(refresh); return
    end
    if S.pending then setPending(S.pending) end
    S.phase = S.pending and "ready" or "idle"
    S.notify = S.pending and "条件满足，等待绑定按键执行。" or "查价完成，等待下次扫描；普通物品只显示行情。"
end
completeScan = function()
    S.scanActive, S.op, S.send = false, nil, nil
    if not S.partialScan then
        local cycle = ensureScanCycle(false)
        S.scan = epoch()
        if not cycle.completed then cycle.completed, cycle.nextDue = true, epoch() + cycle.delay end
        syncScanDue()
    end
    if S.rescan or S.scanGeneration ~= S.generation then S.rescan = false; startScan(); return end
    if S.running then planAction() else S.phase, S.notify = "idle", "只读查价完成；当前暂停。" end
end
local function markSubmitted(tx, call)
    local cycle = tx.kind == "sell" and ensureScanCycle(false) or nil
    tx.actionId = S.pending.actionId
    tx.sourceSession = S.session
    DB.transaction = tx
    if tx.kind == "sell" then
        DB.strategyPostCycle = DB.strategyPostCycle or {}
        DB.strategyPostCycle[tostring(tx.itemId)] = cycle.id
        local evidence = DB.strategySales and DB.strategySales[tostring(tx.itemId)]
        if evidence then evidence.ready = false end
    end
    S.pending, S.armed, S.op, S.phase = nil, nil, { kind = tx.kind, deadline = monotime() + 10 }, "wait"
    event(tx.kind .. "_sent", tx.itemId, tx.qty, tx.price, "已提交，等待服务器确认。")
    call()
end
executeAction = function()
    if not M.allowAction() then return end
    local p = S.pending
    if not p or not S.running or not S.ah or S.op or S.send or DB.unknown or DB.transaction then return end
    if S.armed == p.actionId and monotime() > (S.armedUntil or 0) then
        if p.cancelNew then skipAttempt("定向撤单ARM已过期，动作未提交。", false)
        else clearPending(); startTargetScan(p.itemId) end
        return
    end
    if S.armed ~= p.actionId then S.notify = "未ARM，请由桌面准备当前动作后执行。"; return end
    if S.armedSession ~= S.session then skipAttempt("ARM会话不匹配，动作未提交。", false); return end
    S.armed = nil
    if (p.kind == "sell" or p.kind == "cancel") and not S.ownedComplete then
        clearPending()
        if p.cancelNew then requestOwned("cancelnew", p.auctionId) else startScan() end
        S.notify = "自有挂单信息尚未完整，旧动作未提交；正在重新核实。"
        return
    end
    if not canSend() then clearPending(); S.notify = "接口正在节流，动作确定未提交。"; startTargetScan(p.itemId); return end
    if p.generation ~= S.generation then clearPending(); startScan(); return end
    local rule, it = ruleByID(p.itemId), item(p.itemId)
    local stage, remaining
    if not p.cancelNew then
        if not rule or not rule.enabled or it.kind ~= "commodity" or not it.complete then clearPending(); return end
        if p.kind == "buy" or p.kind == "confirm" then
            stage, remaining = matchingBuyStage(rule, p)
            if not stage then clearPending(); S.notify = "买入阶段或配置已变化，旧动作未提交。"; return end
        end
        if p.kind == "sell" and not rule.sellEnabled then clearPending(); return end
        if p.kind ~= "confirm" and epoch() - it.at > 15 then startTargetScan(p.itemId); return end
    end
    if p.kind == "buy" then
        local fresh = buyPlan(rule, it)
        if not fresh then clearPending(); planAction(); return end
        fresh.actionId = p.actionId
        S.pending, S.op, S.phase = nil, { kind = "quote", intent = fresh, deadline = monotime() + 10 }, "wait"
        event("quote_sent", fresh.itemId, fresh.qty, fresh.price, "已请求商品报价。")
        AH.StartCommoditiesPurchase(fresh.itemId, fresh.qty, fresh.price)
    elseif p.kind == "confirm" then
        if not quoteActive() or monotime() - p.quotedAt > 15 then
            DB.scheduleAfter = p.itemId
            clearPending(); startTargetScan(p.itemId); return
        end
        if p.qty > stage.buyBatch or p.qty > remaining or committedSpent() + p.total > DB.config.budget or p.total > GetMoney() or p.total > stage.buyMax * p.qty then
            skipAttempt("确认前额度或限价检查失败，未提交购买。", false); return
        end
        markSubmitted({ kind = "buy", itemId = p.itemId, qty = p.qty, total = p.total, price = p.price, at = epoch() }, function()
            AH.ConfirmCommoditiesPurchase(p.itemId, p.qty, nil)
        end)
    elseif p.kind == "sell" then
        local duration = SELL_DURATION_CODES[p.sellDuration]
        if not duration or (rule.sellDuration or DEFAULT_SELL_DURATION) ~= p.sellDuration then
            clearPending(); startTargetScan(p.itemId)
            S.notify = "发布前上架时长已改变或无效，原动作未提交；重新查价后准备新动作。"
            return
        end
        it.bag = bagItems(p.itemId, false)
        if not strategyDecision(rule, it) then clearPending(); planAction(); return end
        local _, location, stack = bagItems(p.itemId, true)
        local qty = math.min(p.qty, stack, rule.sellBatch, math.max(0, rule.maxListed - ownQuantity(p.itemId)))
        if not location or qty < 1 then clearPending(); startTargetScan(p.itemId); return end
        if AH.GetItemCommodityStatus(location) ~= Enum.ItemCommodityStatus.Commodity then skipAttempt("背包物品未被接口确认是商品，未发布。", false); return end
        local price = sellPrice(rule, it)
        if not price then clearPending(); planAction(); return end
        if qty ~= p.qty or price ~= p.price then
            clearPending(); startTargetScan(p.itemId)
            S.notify = "发布前数量或价格已改变，原动作未提交；重新查价后准备新动作。"
            return
        end
        local deposit = AH.CalculateCommodityDeposit(p.itemId, duration, qty)
        if not deposit or deposit > GetMoney() then skipAttempt("发布押金未知或金币不足，未发布。", false); return end
        local baseline = {}
        for _, row in ipairs(S.owned) do if row.itemId == p.itemId and row.status == 0 then baseline[tostring(row.auctionId)] = row.quantity end end
        markSubmitted({ kind = "sell", itemId = p.itemId, qty = qty, price = price, sellDuration = p.sellDuration, baseline = baseline, at = epoch() }, function()
            AH.PostCommodity(location, duration, qty, price)
        end)
    elseif p.kind == "cancel" then
        if not p.cancelNew then skipAttempt("自动撤单已禁用，未执行。", false); return end
        local row = S.ownedByID[p.auctionId]
        if not row or row.status ~= 0 or row.itemId ~= p.itemId then clearPending(); startTargetScan(p.itemId); return end
        local unit = row.unitPrice
        if p.cancelNew then
            if not newPostRow(p.auctionId) or p.postActionId ~= S.lastPost.actionId then skipAttempt("定向撤单白名单已失效，未撤单。", false); return end
            if monotime() - p.validatedAt > 15 then skipAttempt("定向撤单核验超过15秒，动作未提交。", false); return end
        end
        local cost = AH.GetCancelCost(p.auctionId)
        if not cost or cost > GetMoney() then skipAttempt("下架费用未知或金币不足，未下架。", false); return end
        markSubmitted({ kind = "cancel", cancelNew = p.cancelNew, itemId = p.itemId, qty = row.quantity, price = unit, auctionId = p.auctionId, at = epoch() }, function()
            AH.CancelAuction(p.auctionId)
        end)
    end
end
local function pause(preserveRun)
    if M.active() then M.release("cancelled", "用户停止或暂停，采集已取消。") end
    S.running, S.automationStopped, S.nextScan = false, true, 0
    cancelOwnQuote()
    if S.op and S.op.kind == "quote" then resultFor(S.op.intent.actionId, "not_sent") end
    clearPending()
    if DB.run then
        if preserveRun and not DB.run.runPaused then
            DB.run.pauseRemaining = DB.scanCycle and math.max(0, DB.scanCycle.nextDue - epoch()) or nil
        end
        if not preserveRun then DB.run.pauseRemaining = nil end
        DB.run.runningIntent = preserveRun == true
        DB.run.runPaused = preserveRun == true
    end
    if DB.transaction then
        if not recordUnconfirmedSell("停止时交易尚无确切反馈") then skipAttempt("停止时交易尚无确切反馈", true) end
    elseif DB.unknown and not S.fatalError then
        archiveFailure(nil, "unconfirmed", "停止时旧未决标记按单次失败归档")
        DB.unknown = nil
    end
    S.op, S.send, S.scanActive, S.verify, S.rescan = nil, nil, false, nil, false
    S.readResume, S.readRetryAt, S.readDeferredUntil, S.attemptRetryAt = false, nil, nil, nil
    S.closedActionId, S.cancelledReadActionId, S.armed = nil, nil, nil
    S.phase = DB.unknown and "error" or "idle"
    S.notify = preserveRun and "本轮已暂停；进度与额度保留，自动查价、分页、交易准备和重试均已取消。"
        or "已停止；自动查价、分页、交易准备和重试均已取消。"
end
local function parseConfig(fields)
    if #fields ~= 6 and #fields ~= 7 then return nil, "CONFIG字段数量错误。" end
    local interval, budget = integer(fields[4], 30, 86400), integer(fields[5], 0, 100000000)
    local intervalMax = interval
    if #fields == 7 then intervalMax = integer(fields[7], 30, 86400) end
    if not interval or not budget or not intervalMax or intervalMax < interval then return nil, "扫描周期或预算不合法。" end
    local raw, rules, seen = fields[6] == "" and {} or split(fields[6], ";"), {}, {}
    if #raw > 30 then return nil, "规则最多30条。" end
    local names = { "itemId", "buyMax", "buyBatch", "buyCap", "sellMin", "sellFallback", "sellBatch", "maxListed", "cancelBelow", "cancelUndercut", "enabled", "buyEnabled", "sellEnabled", "sellMode", "minSellers", "minQuantity", "filterEnabled", "strategyEnabled", "strategyThreshold", "sellDuration" }
    for _, text in ipairs(raw) do
        local values, rule = split(text, ","), {}
        local extraCount
        if #values ~= 10 and #values ~= 17 and #values ~= 19 and #values ~= 20 then
            extraCount = integer(values[21], 1, 9)
            if not extraCount or #values ~= 21 + 3 * extraCount then return nil, "买入阶段数量或规则字段数量错误。" end
        end
        for index, name in ipairs(names) do
            if index > #values then break end
            local low, high = 0, 100000000
            if index == 1 then low, high = 1, 10000000
            elseif index == 3 then low, high = 0, 10000
            elseif index == 4 then low, high = 1, 10000
            elseif index == 7 or index == 8 then low, high = 0, 10000
            elseif index == 10 or index >= 11 and index <= 14 or index == 17 or index == 18 then low, high = 0, 1 end
            rule[name] = integer(values[index], low, high)
            if not rule[name] then return nil, "规则整数越界：" .. name end
        end
        if #values >= 17 then
            rule.enabled, rule.buyEnabled, rule.sellEnabled = rule.enabled == 1, rule.buyEnabled == 1, rule.sellEnabled == 1
            rule.sellMode, rule.filterEnabled = rule.sellMode == 0 and "market" or "floor", rule.filterEnabled == 1
        end
        if #values >= 19 then rule.strategyEnabled = rule.strategyEnabled == 1 end
        if #values >= 20 then
            if not SELL_DURATION_CODES[rule.sellDuration] then return nil, "上架时长必须为2、8或24小时。" end
        else rule.sellDuration = 2 end
        if extraCount then
            rule.buyStages = {}
            for index = 1, extraCount do
                local offset = 21 + (index - 1) * 3
                local stage = { buyMax = integer(values[offset + 1], 0, 100000000),
                    buyBatch = integer(values[offset + 2], 0, 10000), buyCap = integer(values[offset + 3], 1, 10000) }
                if not stage.buyMax or not stage.buyBatch or not stage.buyCap then return nil, "追加买入阶段整数越界。" end
                rule.buyStages[index] = stage
            end
        end
        migrateRule(rule)
        if seen[rule.itemId] then return nil, "物品ID重复。" end
        seen[rule.itemId], rules[#rules + 1] = true, rule
    end
    return { interval = interval, interval_max = intervalMax, budget = budget, rules = rules }
end
local function recoveryNumber(text, low, high)
    if type(text) ~= "string" or #text > 16 or not text:match("^%d+$") then return end
    local value = tonumber(text)
    if whole(value, low, high) then return value end
end
local function recoveryTarget(fields, first, localIntent)
    local empty = true
    for index = first, first + 6 do if fields[index] ~= "" then empty = false end end
    if empty then return nil end
    local source, action, kind = fields[first], fields[first + 1], fields[first + 2]
    if source == "" or #source > 128 or source:find("[^!-~]") or #action > 128 or not action:match("^%w+$") then return nil, "恢复交易身份无效。" end
    if localIntent then
        if kind == "buy" then kind = "quote" elseif kind == "confirm" then kind = "buy"
        elseif kind ~= "sell" and kind ~= "cancel" then return nil, "本机恢复类型无效。" end
    elseif kind ~= "buy" and kind ~= "sell" and kind ~= "cancel" then return nil, "游戏恢复类型无效。" end
    local id = recoveryNumber(fields[first + 3], 1, 10000000)
    local qty = recoveryNumber(fields[first + 4], 1, 10000)
    local price = recoveryNumber(fields[first + 5], 0, 1000000000000000)
    local total = recoveryNumber(fields[first + 6], 0, 1000000000000000)
    if not id or not qty or not price or not total or kind == "buy" and total < 1
        or (kind == "sell" or kind == "cancel") and total ~= 0 then return nil, "恢复交易数值无效。" end
    return { sourceSession = source, actionId = action, kind = kind, itemId = id, qty = qty, price = price, total = total }
end
local function sameRecoveryTarget(left, right)
    if not left or not right then return left == right end
    for _, key in ipairs({"sourceSession", "actionId", "kind", "itemId", "qty", "price", "total"}) do
        if (left[key] or (key == "total" and 0)) ~= right[key] then return false end
    end
    return true
end
local function recoveryReserves(run, targets)
    local previous, actions, groups, entries = run and run.recoveredActions or {}, {}, 0, 0
    if type(previous) ~= "table" then return nil, "本轮恢复去重记录损坏。" end
    for key, value in pairs(previous) do
        groups = groups + 1
        if groups > 1000 or type(key) ~= "string" or #key > 257 or type(value) ~= "table"
            or not whole(value.spent, 0, 1000000000000000) or type(value.bought) ~= "table" then return nil, "本轮买入预留记录损坏或过多。" end
        local copy = { spent = value.spent, bought = {} }
        for id, qty in pairs(value.bought) do
            entries = entries + 1
            if entries > 1000 or not recoveryNumber(id, 1, 10000000) or not whole(qty, 0, 1000000000000000) then return nil, "本轮买入预留数量损坏或过多。" end
            copy.bought[id] = qty
        end
        actions[key] = copy
    end
    local oldSpent, oldBought = 0, {}
    for _, value in pairs(actions) do
        oldSpent = oldSpent + value.spent
        for id, qty in pairs(value.bought) do oldBought[id] = (oldBought[id] or 0) + qty end
    end
    if run then
        if oldSpent ~= (run.reservedSpent or 0) or type(run.reservedBoughtByItem or {}) ~= "table" then return nil, "本轮预留汇总与原记录不一致。" end
        for id, qty in pairs(run.reservedBoughtByItem or {}) do if qty ~= (oldBought[id] or 0) then return nil, "本轮预留数量汇总不一致。" end end
        for id, qty in pairs(oldBought) do if qty ~= (run.reservedBoughtByItem and run.reservedBoughtByItem[id] or 0) then return nil, "本轮预留数量汇总不一致。" end end
    end
    for _, target in ipairs(targets) do
        local confirmed = false
        for _, receipt in ipairs(DB.receipts or {}) do
            if receipt.status == "confirmed" and sameRecoveryTarget(receipt, target) then confirmed = true; break end
        end
        if target.kind == "buy" and not confirmed then
            local key, id = target.sourceSession .. "|" .. target.actionId, tostring(target.itemId)
            local value = actions[key]
            if not value then
                groups = groups + 1
                if groups > 1000 then return nil, "本轮买入预留已达1000笔，原记录保留。" end
                value = { spent = 0, bought = {} }; actions[key] = value
            end
            if value.bought[id] == nil then
                entries = entries + 1
                if entries > 1000 then return nil, "本轮买入预留明细已达1000项，原记录保留。" end
            end
            value.spent = math.max(value.spent, target.total)
            value.bought[id] = math.max(value.bought[id] or 0, target.qty)
        end
    end
    local spent, bought = 0, {}
    for _, value in pairs(actions) do
        spent = spent + value.spent
        if not whole(spent, 0, 1000000000000000) then return nil, "买入预留总额超出安全范围。" end
        for id, qty in pairs(value.bought) do
            bought[id] = (bought[id] or 0) + qty
            if not whole(bought[id], 0, 1000000000000000) then return nil, "买入预留数量超出安全范围。" end
        end
    end
    return { actions = {}, spent = 0, bought = {}, released = { actions = actions, spent = spent, bought = bought } }
end
local function releaseLegacyReserves()
    if not DB.run then return end
    if DB.run.reservedSpent == nil and DB.run.reservedBoughtByItem == nil and DB.run.recoveredActions == nil then return end
    local reserves, err = recoveryReserves(DB.run, {})
    if not reserves then error(err) end
    if reserves.released.spent > 0 or next(reserves.released.bought) then
        archiveFailure({ kind = "buy_reserves", reservations = reserves.released }, "unconfirmed", "旧版未知买入预留已归档并释放，已确认计数保持不变。")
    end
    DB.run.reservedSpent, DB.run.reservedBoughtByItem, DB.run.recoveredActions = 0, {}, {}
end
local function settleOldAttempt(message)
    if DB.transaction then
        if not recordUnconfirmedSell(message) then skipAttempt(message, true) end
    elseif DB.unknown then
        archiveFailure(nil, "unconfirmed", message)
        DB.unknown, S.error, S.phase = nil, "", "idle"
    end
    releaseLegacyReserves()
end
local function recoverState(fields, request, wire)
    local function reject(message) S.error = message; return false end
    if type(DB.recovery) == "table" and DB.recovery.request == request then
        if DB.recovery.wire ~= wire then return reject("恢复请求ID已用于不同内容，原记录保留。") end
        return true
    end
    if fields[4] ~= S.session or fields[5] ~= (DB.run and DB.run.id or "") then return reject("恢复会话或原轮次已改变，请重新读取状态。") end
    if S.running or not S.ah or S.op or S.send or S.scanActive or S.pending or S.verify
        or (S.phase ~= "idle" and S.phase ~= "error") then return reject("恢复需要先暂停并等当前操作结束，拍卖行须打开。") end
    local game, gameError = recoveryTarget(fields, 6, false)
    local localIntent, localError = recoveryTarget(fields, 13, true)
    if gameError or localError then return reject(gameError or localError) end
    if not sameRecoveryTarget(DB.transaction, game) then return reject("游戏未决交易已改变，未解除其他操作。") end
    local spentHigh, buyCountHigh = recoveryNumber(fields[20], 0, 1000000000000000), recoveryNumber(fields[21], 0, 1000000000000000)
    if not spentHigh or not buyCountHigh then return reject("恢复累计高水位无效。") end
    local boughtHigh = {}
    if fields[22] ~= "" then
        local entries = split(fields[22], ";")
        if #entries > 30 then return reject("恢复物品计数超过30项。") end
        for _, entry in ipairs(entries) do
            local pair = split(entry, ",")
            local id, qty = recoveryNumber(pair[1], 1, 10000000), recoveryNumber(pair[2], 0, 1000000000000000)
            if #pair ~= 2 or not id or not qty or boughtHigh[tostring(id)] ~= nil then return reject("恢复物品累计高水位无效。") end
            boughtHigh[tostring(id)] = qty
        end
    end
    local targets = {}
    if game then targets[#targets + 1] = game end
    if localIntent and not sameRecoveryTarget(game, localIntent) then targets[#targets + 1] = localIntent end
    local spent, buyCount = math.max(DB.spent, spentHigh), math.max(DB.buyCount, buyCountHigh)
    local keepRun = validRun(DB.run, spent, buyCount, boughtHigh)
    local reserves, reserveError = recoveryReserves(type(DB.run) == "table" and DB.run or nil, targets)
    if not reserves then return reject(reserveError) end
    if DB.recoveryArchive ~= nil and (type(DB.recoveryArchive) ~= "table" or #DB.recoveryArchive > 100) then return reject("恢复归档损坏，原记录保留。") end
    ensureScanCycle(false)
    local originalTx, originalRun = DB.transaction, DB.run
    DB.spent, DB.buyCount = spent, buyCount
    for id, qty in pairs(boughtHigh) do local value = counter(tonumber(id)); value.bought = math.max(value.bought or 0, qty) end
    if not keepRun then beginRun(request) end
    DB.run.reservedSpent, DB.run.reservedBoughtByItem, DB.run.recoveredActions = reserves.spent, reserves.bought, reserves.actions
    DB.run.runningIntent = true
    DB.recovery = { request = request, session = S.session, runId = fields[5], resultRunId = DB.run.id,
        status = "recovered", targets = targets, at = epoch(), wire = wire }
    DB.recoveryArchive = DB.recoveryArchive or {}
    if #DB.recoveryArchive == 100 then table.remove(DB.recoveryArchive, 1) end
    DB.recoveryArchive[#DB.recoveryArchive + 1] = { request = request, at = epoch(), targets = targets,
        transaction = originalTx, localIntent = localIntent, previousRun = not keepRun and originalRun or nil,
        releasedReserves = reserves.released }
    if originalTx and originalTx.kind == "sell" then rememberUnconfirmedSellAuction(originalTx) end
    if originalTx then resultFor(originalTx.actionId, "recovered") end
    DB.transaction, DB.unknown, DB.unconfirmedSellCycles = nil, nil, {}
    if DB.unconfirmedSell then DB.unconfirmedSell.released = true end
    S.op, S.send, S.pending, S.armed, S.verify, S.closedActionId, S.cancelledReadActionId = nil, nil, nil, nil, nil, nil, nil
    S.lastPost, S.lastPostBaseline, S.running, S.scanActive, S.rescan = nil, nil, false, false, false
    S.readRecoveryCount, S.readDeferredUntil, S.readRetryAt, S.readResume, S.manualUntil = 0, nil, nil, false, nil
    S.generation, S.ownedComplete, S.error, S.phase = S.generation + 1, false, "", "idle"
    S.refreshNeeded, S.strategyRefreshes = {}, {}
    for _, rule in ipairs(DB.config.rules) do invalidateMarket(item(rule.itemId), not rule.enabled) end
    S.notify = "已归档并解除异常；未知买入按本次失败处理，不占用额度，已确认计数保留。"
    return true
end
local function command(text, background, normalized)
    if #text > 16000 or text:find("[^ -~]") then S.error = "命令必须是长度受限的ASCII文本。"; return end
    if not normalized then text = text:gsub("||", "|") end
    local fields = split(text, "|")
    if fields[1] ~= "WAA1" or not fields[2] or #fields[2] > 64 or not fields[2]:match("^[%w_-]+$") then S.error = "协议或请求ID错误。"; return end
    local request, action = fields[2], fields[3]
    if action == "CHALLENGE" then
        if #fields ~= 4 or #fields[4] ~= 32 or not fields[4]:match("^[0-9a-f]+$") then S.receiverReject = "invalid_challenge"; return end
        S.challenge = fields[4]
        return
    end
    if request == S.ack and action ~= "RECOVER" then return end
    if action == "MARKETSTART" or action == "MARKETPAGE" or action == "MARKETEND" then
        local expected = action == "MARKETPAGE" and 5 or action == "MARKETEND" and 4 or 3
        if #fields ~= expected then M.error = "行情命令字段数量错误。"; return end
        if action == "MARKETSTART" then
            if not M.start(request) then return end
        else
            if fields[4] ~= M.scanId then M.error = "行情采集编号不匹配，未更改当前采集。"; return end
            if action == "MARKETPAGE" then
                local page = integer(fields[5], 1, math.max(1, math.ceil(#M.rows / 256)))
                if not page or M.status ~= "complete" or monotime() >= (M.leaseUntil or 0) then
                    M.error = "行情页无效、尚未完成或租约已过期。"; return
                end
                M.page = page
            elseif M.active() then M.release("idle", "") end
        end
        S.ack = request
        return
    end
    if M.busy() and action ~= "STOP" and action ~= "PAUSE" and action ~= "HOLD" and action ~= "HOLDALL"
        and not (action == "ARM" and M.allowAction()) then
        S.notify = "全市场采集占用中，请先结束采集再更改助手操作。"; return
    end
    if action == "ARM" then
        if (background and #fields ~= 6) or (not background and #fields ~= 4 and #fields ~= 6) then S.error = "后台ARM必须包含会话和挑战值。"; return end
    elseif action == "RECOVER" then
        if #fields ~= 22 then S.error = "恢复命令字段数量错误。"; return end
    elseif action ~= "CONFIG" and #fields ~= ((action == "CANCELNEW" or action == "RESUME" or action == "HOLD") and 4 or 3) then S.error = "命令字段数量错误。"; return end
    if action == "RECOVER" then
        if not recoverState(fields, request, text) then return end
    elseif action == "CONFIG" then
        local config, err = parseConfig(fields)
        if not config then S.error, S.notify = err, err; return end
        if DB.transaction then S.error = "交易结果待确认，配置未变更。"; return end
        if DB.unknown then S.error = "交易结果未知，配置未变更。"; return end
        if S.op and S.op.kind == "quote" then
            resultFor(S.op.intent.actionId, "not_sent")
            S.op = nil
        end
        DB.config = config
        pruneUnconfirmedSellCycles()
        pruneSaleEvidence()
        S.refreshNeeded = {}
        for _, rule in ipairs(config.rules) do invalidateMarket(item(rule.itemId), not rule.enabled) end
        requestItemNames()
        clearPending()
        S.cancelledReadActionId = nil
        S.generation = S.generation + 1
        S.configAck = request
        S.notify = "规则已完整验证并应用；预算计数保留。"
        if S.running then
            if S.op or S.send then S.rescan = true else startScan() end
        elseif not S.op and not S.send then S.phase = "idle" end
    elseif action == "RECHECK" then
        if S.running or not S.ah or S.op or S.send or S.scanActive or S.pending then S.error = "复核仅允许暂停、拍卖行已打开且无正在执行的操作。"; return end
        local tx = DB.transaction
        if not tx then
            if DB.unknown or type(DB.reconciledSell) ~= "table" or DB.reconciledSell.status ~= "confirmed" then S.error = "没有可复核的发布交易或已确认回执。"; return end
            S.notify = "返回已有发布复核回执；未增加计数。"
        else
            if tx.kind ~= "sell" or type(tx.sourceSession) ~= "string" or tx.sourceSession == "" or #tx.sourceSession > 128 or type(tx.actionId) ~= "string" or not tx.actionId:match("^%d+$") or not whole(tx.itemId, 1, 10000000) or not whole(tx.qty, 1, 10000) or not whole(tx.price, 1, 1000000000000) or not whole(tx.at, 1, 9007199254740991) or (tx.total or 0) ~= 0 or not validSellBaseline(tx.baseline) or (tx.createdAuctionId and not whole(tx.createdAuctionId, 1, 9007199254740991)) then
                S.error = "未决发布交易的来源会话或身份不完整，拒绝复核；未修改账本。"; return
            end
            S.notify = "正在只读复核原发布交易；不会发布、购买、撤单或清空累计额度。"
            S.automationStopped = false
            beginSellVerification(true)
        end
    elseif action == "CANCELNEW" then
        local textId = fields[4]
        local auctionId = textId and tonumber(textId)
        if not textId or not textId:match("^%d+$") or #textId > 16 or not auctionId or auctionId < 1 or auctionId > 9007199254740991 or auctionId ~= math.floor(auctionId) then S.error = "拍卖ID不合法。"; return end
        if not S.running or not S.ah or S.phase ~= "idle" or S.pending or S.op or S.send or S.scanActive or DB.unknown or DB.transaction then S.error = "定向撤单仅允许运行且空闲时排队。"; return end
        local post = S.lastPost
        if not post or post.session ~= S.session or not post.safe or post.cancelled or post.sold or #post.auctions ~= 1 or post.auctions[1].auctionId ~= auctionId or not S.lastPostBaseline or S.lastPostBaseline[tostring(auctionId)] ~= nil then S.error = "该ID不在本次会话的唯一新增挂单白名单。"; return end
        S.notify = "正在刷新自己的挂单，验证定向撤单目标。"
        requestOwned("cancelnew", auctionId)
    elseif action == "ARM" then
        local id = fields[4]
        if #fields == 6 and (fields[5] ~= S.session or fields[6] ~= S.challenge or #fields[6] ~= 32) then S.error = "ARM会话或挑战值已失效。"; return end
        if S.running and not DB.unknown and not DB.transaction and not S.pending and id == S.cancelledReadActionId then
            S.lastResult = { actionId = id, status = "not_sent" }
            S.notify = "手动查询前的动作未提交，等待新行情。"
        elseif not S.ah and S.running and not DB.unknown and not DB.transaction and not S.pending and not S.op and not S.send
            and not S.scanActive and id == S.closedActionId then
            -- Only the exact pending action discarded by this AH close can settle a late ARM.
            S.lastResult = { actionId = id, status = "not_sent" }
            S.phase, S.notify = "wait", "拍卖行关闭前的动作未提交，等待重新打开。"
        else
            if not S.running or not S.ah or S.phase ~= "ready" or not S.pending or S.pending.actionId ~= id or S.op or S.send or DB.unknown or DB.transaction then S.error = "ARM动作已变化或当前不可执行。"; return end
            if not S.armedActions[id] then
                S.armedActions[id] = true
                S.armedOrder[#S.armedOrder + 1] = id
                if #S.armedOrder > 128 then S.armedActions[table.remove(S.armedOrder, 1)] = nil end
            end
            S.armed, S.armedUntil = id, monotime() + 5
            S.armedSession = S.session
            S.notify = "桌面已准备当前动作；5秒内可执行一次。"
        end
    elseif action == "START" then
        if S.fatalError then S.error = "插件发生致命错误，请排除资源或持久化问题后重载。"; return end
        if S.running and DB.transaction and not DB.unknown then S.error = "当前交易仍在等待本次反馈，请稍后。"; return end
        if DB.unknown or DB.transaction then settleOldAttempt("开始前将旧未决按单次失败归档") end
        if not DB.run or DB.run.startRequest ~= request then
            beginRun(request)
            ensureScanCycle(false, true)
            S.readRecoveryCount, S.readDeferredUntil, S.readRetryAt, S.readResume = 0, nil, nil, nil
            S.running, S.error, S.automationStopped = true, "", false
            startScan()
        end
    elseif action == "RESUME" then
        if S.fatalError then S.error = "插件发生致命错误，请排除资源或持久化问题后重载。"; return end
        if not validRun(DB.run) or fields[4] ~= DB.run.id or DB.run.runningIntent == false then
            S.error = "恢复轮次不匹配或本轮已明确结束，未重置额度。"; return
        end
        if S.running and DB.transaction and not DB.unknown then S.error = "当前交易仍在等待本次反馈，请稍后。"; return end
        if DB.unknown or DB.transaction then settleOldAttempt("恢复前将旧未决按单次失败归档") end
        local recoverError = S.running and S.phase == "error"
        if recoverError then abandonRead("正在恢复未提交查询。") end
        if not S.running or recoverError then
            if S.pending or S.op or S.send or S.scanActive then S.error = "当前操作尚未结束，未恢复。"; return end
            local wasPaused = DB.run.runPaused == true
            if wasPaused and DB.scanCycle and whole(DB.run.pauseRemaining, 0, 86400) then
                DB.scanCycle.nextDue = epoch() + DB.run.pauseRemaining
            end
            S.running, S.error, DB.run.runningIntent, S.automationStopped = true, "", true, false
            DB.run.runPaused, DB.run.pauseRemaining = false, nil
            S.readResume = false
            startScan(not wasPaused)
        end
        S.notify = "已恢复原运行轮次；累计买入额度与查询周期保留。"
    elseif action == "HOLD" then
        if not validRun(DB.run) or fields[4] ~= DB.run.id or DB.run.runningIntent == false then
            S.error = "暂停轮次不匹配或本轮已结束，未暂停其他轮次。"; return
        end
        pause(true)
    elseif action == "HOLDALL" then
        -- Stopping automation is independent of owning a resumable trade run.
        pause(validRun(DB.run) and DB.run.runningIntent ~= false)
    elseif action == "PAUSE" or action == "STOP" then pause()
    elseif action == "SCAN" then
        if DB.run and DB.run.runPaused then S.error = "本轮暂停中，请明确点击继续后查价。"; return end
        if DB.unknown or DB.transaction then S.error = "未决交易状态下禁止新扫描。"; return end
        S.readRecoveryCount, S.readDeferredUntil, S.readRetryAt, S.readResume = 0, nil, nil, nil
        S.automationStopped = false
        startScan()
    elseif action == "RESET" then
        if S.running or DB.transaction and not DB.unknown then S.error = "仅允许暂停且已人工核验后重置。"; return end
        DB.spent, DB.buyCount, DB.counts, DB.transaction, DB.unknown, DB.run = 0, 0, {}, nil, nil, nil
        S.op, S.send, S.pending, S.scanActive, S.error, S.phase = nil, nil, nil, false, "", "idle"
        S.notify = "已手工重置额度与未决标记；仍保持暂停。"
        event("reset", 0, 0, 0, S.notify)
    else S.error = "不支持的命令。"; return end
    S.ack, S.error = request, ""
    event("command", 0, 0, 0, action)
end
local function currentInputFocus()
    if type(GetCurrentKeyBoardFocus) ~= "function" then return nil, false end
    return GetCurrentKeyBoardFocus(), true
end
local focusStop = { hooks = setmetatable({}, { __mode = "k" }), down = {} }
function focusStop.dispatch(key, callback)
    if focusStop.down[key] then return end
    focusStop.down[key] = true
    guarded(callback)
end
function focusStop.onKeyDown(self, key)
    if not focusStop.hooks[self] then return end
    if (type(IsShiftKeyDown) == "function" and IsShiftKeyDown())
        or (type(IsControlKeyDown) == "function" and IsControlKeyDown())
        or (type(IsAltKeyDown) == "function" and IsAltKeyDown()) then return end
    -- The original EditBox script may already have moved focus. Route this
    -- event once; its binding proxy shares the same down/up ownership.
    if key == S.keys.stop then focusStop.dispatch(key, beginStopBootstrap)
    elseif S.stopBootstrapActive then
        if key == S.keys.bootstrapZero then focusStop.dispatch(key, function() appendBootstrap(0) end)
        elseif key == S.keys.bootstrapOne then focusStop.dispatch(key, function() appendBootstrap(1) end)
        elseif key == S.keys.bootstrapCommit then focusStop.dispatch(key, finishBootstrap) end
    end
    focusStop.observe()
end
function focusStop.install(box)
    if not box or focusStop.hooks[box] ~= nil or type(box.HookScript) ~= "function" then return end
    focusStop.hooks[box] = false
    local down = pcall(box.HookScript, box, "OnKeyDown", function(self, key) guarded(focusStop.onKeyDown, self, key) end)
    local up = pcall(box.HookScript, box, "OnKeyUp", function(_, key) focusStop.down[key] = nil end)
    focusStop.hooks[box] = down and up
end
function focusStop.observe()
    focusStop.install(currentInputFocus())
end
local function decodeReceiverPacket(raw, nonce)
    if #raw > 32768 or raw:find("[^ -~]") then return nil, "invalid_packet_ascii_or_length" end
    local text = raw:gsub("||", "|")
    local fields, from = {}, 1
    for index = 1, 4 do
        local at = text:find("|", from, true)
        if not at then return nil, "incomplete_packet" end
        fields[index], from = text:sub(from, at - 1), at + 1
    end
    if fields[1] ~= "WAA2CMD" or fields[2] ~= nonce or nonce == "" then return nil, "receiver_nonce_mismatch" end
    local wire, expectedLength = text:sub(from), integer(fields[3], 1, 16000)
    if not expectedLength or #wire ~= expectedLength then return nil, "packet_length_mismatch" end
    if #fields[4] ~= 8 or not fields[4]:match("^[0-9a-f]+$") or adler32(wire) ~= fields[4] then return nil, "packet_checksum_mismatch" end
    return wire
end
closeReceiver = function(reason, quiet)
    if not receiverBox then return end
    local ownedFocus = receiverBox:HasFocus()
    S.receiving, S.receiverReady = false, false
    S.transportGeneration, S.receiverNonce, S.receiverDeadline, S.receiverOpenedAt = 0, "", 0, 0
    if reason ~= "done" and reason ~= "diagnostic" then S.receiverReject = reason or "closed" end
    if ownedFocus then receiverBox:ClearFocus() end
    receiverFrame:Hide()
    local previous = S.receiverPreviousFocus
    S.receiverPreviousFocus = nil
    if ownedFocus and previous and previous ~= receiverBox and previous.IsShown and previous:IsShown() and previous.SetFocus then previous:SetFocus() end
    if not quiet then publishTelemetry() end
end
openReceiver = function()
    local nonce = S.bootstrapNonce
    if type(nonce) ~= "string" or #nonce ~= 32 or not nonce:match("^[0-9a-f]+$") then S.receiverReject = "bootstrap_required"; publishTelemetry(); return end
    if S.receiving then closeReceiver("reopened", true) end
    local focus, supported = currentInputFocus()
    S.transportCounter = S.transportCounter + 1
    S.receiverReject, S.uiBusy = "", false
    if not supported or (focus and focus ~= receiverBox) then
        S.uiBusy, S.receiverReady = true, false
        S.transportGeneration, S.receiverNonce, S.receiverDeadline, S.receiverOpenedAt = 0, "", 0, 0
        S.receiverReject = supported and "game_input_busy" or "focus_api_unavailable"
        publishTelemetry()
        return
    end
    S.receiving, S.receiverPreviousFocus, S.receiverInvalid = true, focus, false
    S.transportGeneration = S.transportCounter
    S.receiverNonce = nonce
    S.receiverOpenedAt = GetTimePreciseSec()
    S.receiverMaxUntil, S.receiverDeadline = monotime() + 8, monotime() + 3
    receiverBox:SetText("")
    receiverFrame:Show()
    receiverBox:SetFocus()
    S.receiverReady = receiverBox:HasFocus() and true or false
    if not S.receiverReady then closeReceiver("focus_failed", true) end
    publishTelemetry()
end
local function discardBootstrap(reason)
    S.bootstrapActive, S.bootstrapBuffer, S.bootstrapDeadline = false, {}, 0
    S.receiverReject = reason
    publishTelemetry()
end
local function discardStopBootstrap(reason)
    S.stopBootstrapActive, S.stopBootstrapBuffer, S.stopBootstrapDeadline = false, {}, 0
    S.receiverReject = reason
    publishTelemetry()
end
beginStopBootstrap = function()
    -- This binding can only stop. Neither its first key nor a malformed packet
    -- may leave automatic work running while a focused game input blocks text.
    pause(validRun(DB.run) and DB.run.runningIntent ~= false)
    if S.receiving then closeReceiver("stop_bootstrap", true) end
    S.bootstrapNonce, S.bootstrapBuffer, S.bootstrapActive, S.bootstrapDeadline = "", {}, false, 0
    S.stopBootstrapBuffer, S.stopBootstrapActive = {}, true
    S.stopBootstrapDeadline, S.stopBootstrapMaxUntil = monotime() + 3, monotime() + 15
    S.receiverReject = ""
    publishTelemetry()
end
local function appendStopBootstrap(bit)
    if monotime() >= S.stopBootstrapDeadline or monotime() >= S.stopBootstrapMaxUntil then discardStopBootstrap("stop_bootstrap_timeout"); return end
    if #S.stopBootstrapBuffer >= 552 then discardStopBootstrap("stop_bootstrap_overflow"); return end
    S.stopBootstrapBuffer[#S.stopBootstrapBuffer + 1] = bit
    S.stopBootstrapDeadline = math.min(S.stopBootstrapMaxUntil, monotime() + 3)
end
local function finishStopBootstrap()
    if monotime() >= S.stopBootstrapDeadline or monotime() >= S.stopBootstrapMaxUntil then discardStopBootstrap("stop_bootstrap_timeout"); return end
    local bits, bytes = S.stopBootstrapBuffer, {}
    if #bits < 48 or #bits > 552 or #bits % 8 ~= 0 then discardStopBootstrap("stop_bootstrap_length_mismatch"); return end
    for index = 1, #bits, 8 do
        local byte = 0
        for offset = 0, 7 do byte = byte * 2 + bits[index + offset] end
        bytes[#bytes + 1] = string.char(byte)
    end
    local packet = table.concat(bytes)
    local payload, request = packet:sub(1, -5), packet:sub(2, -5)
    local a, b, c, d = packet:byte(-4, -1)
    local checksum = string.format("%02x%02x%02x%02x", d, c, b, a)
    local opcode = packet:byte(1)
    if (opcode ~= 1 and opcode ~= 2) or #request < 1 or #request > 64 or not request:match("^[A-Za-z0-9_-]+$")
        or adler32(payload) ~= checksum then discardStopBootstrap("stop_bootstrap_invalid_packet"); return end
    S.stopBootstrapActive, S.stopBootstrapBuffer, S.stopBootstrapDeadline = false, {}, 0
    command("WAA1|" .. request .. (opcode == 1 and "|STOP" or "|HOLDALL"), true, true)
    publishTelemetry()
end
beginBootstrap = function()
    S.stopBootstrapActive, S.stopBootstrapBuffer, S.stopBootstrapDeadline = false, {}, 0
    if S.receiving then closeReceiver("bootstrap_begin", true) end
    S.bootstrapNonce, S.bootstrapBuffer, S.bootstrapActive, S.bootstrapDeadline = "", {}, false, 0
    S.receiverReject, S.uiBusy = "", false
    local focus, supported = currentInputFocus()
    if not supported or focus then
        S.uiBusy = true
        S.receiverReject = supported and "game_input_busy" or "focus_api_unavailable"
        publishTelemetry()
        return
    end
    S.bootstrapActive = true
    S.bootstrapDeadline, S.bootstrapMaxUntil = monotime() + 3, monotime() + 15
    publishTelemetry()
end
appendBootstrap = function(bit)
    if S.stopBootstrapActive then appendStopBootstrap(bit); return end
    if not S.bootstrapActive then return end
    if monotime() >= S.bootstrapDeadline or monotime() >= S.bootstrapMaxUntil then discardBootstrap("bootstrap_timeout"); return end
    local focus, supported = currentInputFocus()
    if not supported or focus then discardBootstrap("bootstrap_focus_busy"); return end
    if #S.bootstrapBuffer >= 128 then discardBootstrap("bootstrap_overflow"); return end
    S.bootstrapBuffer[#S.bootstrapBuffer + 1] = bit
    S.bootstrapDeadline = math.min(S.bootstrapMaxUntil, monotime() + 3)
end
finishBootstrap = function()
    if S.stopBootstrapActive then finishStopBootstrap(); return end
    if not S.bootstrapActive then return end
    if monotime() >= S.bootstrapDeadline or monotime() >= S.bootstrapMaxUntil then discardBootstrap("bootstrap_timeout"); return end
    if #S.bootstrapBuffer ~= 128 then discardBootstrap("bootstrap_length_mismatch"); return end
    local parts = {}
    for index = 1, 128, 4 do
        local bits = S.bootstrapBuffer
        parts[#parts + 1] = string.format("%x", bits[index] * 8 + bits[index + 1] * 4 + bits[index + 2] * 2 + bits[index + 3])
    end
    S.bootstrapNonce = table.concat(parts)
    S.bootstrapActive, S.bootstrapBuffer, S.bootstrapDeadline = false, {}, 0
    openReceiver()
end
local function buildUI()
    panel = CreateFrame("Frame", "WAA_MainPanel", UIParent, "BackdropTemplate")
    panel:SetSize(330, 174); panel:SetPoint("TOPRIGHT", UIParent, "TOPRIGHT", -30, -180)
    panel:SetBackdrop({ bgFile = "Interface/Tooltips/UI-Tooltip-Background", edgeFile = "Interface/Tooltips/UI-Tooltip-Border", tile = true, tileSize = 16, edgeSize = 12, insets = { left = 3, right = 3, top = 3, bottom = 3 } })
    panel:SetBackdropColor(0.06, 0.07, 0.10, 0.96); panel:SetFrameStrata("DIALOG")
    panel:SetMovable(true); panel:EnableMouse(true); panel:RegisterForDrag("LeftButton")
    panel:SetScript("OnDragStart", panel.StartMoving); panel:SetScript("OnDragStop", panel.StopMovingOrSizing)
    local title = panel:CreateFontString(nil, "OVERLAY", "GameFontNormal")
    title:SetPoint("TOPLEFT", 12, -12); title:SetText("和平 " .. UI_VERSION)
    statusText = panel:CreateFontString(nil, "OVERLAY", "GameFontHighlightSmall")
    statusText:SetPoint("TOPLEFT", 12, -36); statusText:SetSize(306, 84); statusText:SetJustifyH("LEFT"); statusText:SetJustifyV("TOP")
    local function button(name, label, x, width, fn)
        local b = CreateFrame("Button", name, panel, "UIPanelButtonTemplate")
        b:SetSize(width, 24); b:SetPoint("BOTTOMLEFT", x, 14); b:SetText(label); b:RegisterForClicks("LeftButtonUp")
        b:SetScript("OnClick", function() guarded(fn) end)
        return b
    end
    button(nil, "暂停", 10, 55, pause)
    actionButton = button("WAA_ActionButton", "桌面执行", 68, 86, executeAction)
    button(nil, "导出 F9", 157, 82, exportData)
    button(nil, "命令", 242, 76, showCommand)
    local function editor(name, height, heading)
        local frame = CreateFrame("Frame", name, UIParent, "BackdropTemplate")
        frame:SetSize(640, height); frame:SetPoint("CENTER"); frame:SetFrameStrata("FULLSCREEN_DIALOG")
        frame:SetBackdrop({ bgFile = "Interface/Tooltips/UI-Tooltip-Background", edgeFile = "Interface/Tooltips/UI-Tooltip-Border", tile = true, tileSize = 16, edgeSize = 12 })
        frame:SetBackdropColor(0.04, 0.04, 0.06, 1); frame:EnableMouse(true)
        local text = frame:CreateFontString(nil, "OVERLAY", "GameFontNormal")
        text:SetPoint("TOPLEFT", 14, -14); text:SetText(heading)
        local scroll = CreateFrame("ScrollFrame", nil, frame, "UIPanelScrollFrameTemplate")
        scroll:SetPoint("TOPLEFT", 14, -43); scroll:SetPoint("BOTTOMRIGHT", -33, 16)
        local box = CreateFrame("EditBox", nil, scroll)
        box:SetMultiLine(true); box:SetFontObject(ChatFontNormal); box:SetWidth(584); box:SetHeight(height - 65); box:SetAutoFocus(false); box:SetMaxLetters(0)
        scroll:SetScrollChild(box)
        box:SetScript("OnEscapePressed", function(self) self:ClearFocus(); frame:Hide() end)
        frame:SetScript("OnHide", function() box:ClearFocus() end)
        frame:Hide()
        return frame, box
    end
    exportFrame, exportBox = editor("WAA_ExportFrame", 390, "导出已选中JSON：Ctrl+C复制；Esc仅关闭此框")
    commandFrame, commandBox = editor("WAA_CommandFrame", 145, "粘贴WAA1命令后按Enter；Esc取消")
    commandBox:SetMultiLine(false)
    commandBox:SetScript("OnEnterPressed", function(self)
        local text = self:GetText(); self:ClearFocus(); commandFrame:Hide(); guarded(command, text, false); guarded(publishTelemetry)
    end)
    receiverFrame = CreateFrame("Frame", "WAA_BackgroundReceiverFrame", UIParent)
    receiverFrame:SetSize(1, 1); receiverFrame:SetPoint("TOPLEFT", UIParent, "TOPLEFT", -8, 8); receiverFrame:SetAlpha(0)
    receiverBox = CreateFrame("EditBox", "WAA_BackgroundReceiver", receiverFrame)
    receiverBox:SetSize(1, 1); receiverBox:SetPoint("TOPLEFT"); receiverBox:SetFontObject(ChatFontNormal)
    receiverBox:SetMultiLine(false); receiverBox:SetAutoFocus(false); receiverBox:SetMaxLetters(32768); receiverBox:EnableKeyboard(true)
    receiverBox:SetScript("OnChar", function(self, char)
        guarded(function()
            if not S.receiving then return end
            if char:find("[^ -~]") or #self:GetText() >= 32768 then S.receiverInvalid = true end
            S.receiverDeadline = math.min(S.receiverMaxUntil, monotime() + 3)
        end)
    end)
    receiverBox:SetScript("OnEnterPressed", function(self)
        guarded(function()
            if not S.receiving then return end
            local wire, reject = decodeReceiverPacket(self:GetText(), S.receiverNonce)
            local invalid = S.receiverInvalid
            closeReceiver("done", true)
            if invalid then S.receiverReject = "invalid_ascii_or_length"
            elseif not wire then S.receiverReject = reject
            else command(wire, true, true) end
            publishTelemetry()
        end)
    end)
    receiverBox:SetScript("OnEscapePressed", function() guarded(closeReceiver, "cancelled") end)
    receiverBox:SetScript("OnEditFocusLost", function()
        if S.receiving then guarded(closeReceiver, "focus_lost") end
    end)
    receiverFrame:Hide()
    bindingOwner = CreateFrame("Frame", "WAA_BackgroundBindings", UIParent)
    local focusWatcher = CreateFrame("Frame", "WAA_FocusedStopKeys", UIParent)
    focusWatcher:SetScript("OnUpdate", function() guarded(focusStop.observe) end)
    -- Existing inputs cover immediate focus changes before the first frame;
    -- newly created chat editors are observed at chat activation as well.
    if type(EnumerateFrames) == "function" then
        local existing = EnumerateFrames()
        for _ = 1, 8192 do
            if not existing then break end
            if type(existing.GetObjectType) == "function" and existing:GetObjectType() == "EditBox" then focusStop.install(existing) end
            existing = EnumerateFrames(existing)
        end
    end
    if type(hooksecurefunc) == "function" and type(ChatEdit_ActivateChat) == "function" then
        pcall(hooksecurefunc, "ChatEdit_ActivateChat", function() guarded(focusStop.observe) end)
    end
    focusStop.observe()
    local proxies = {}
    for role, callback in pairs({ action = executeAction, command = beginBootstrap, stop = beginStopBootstrap, diagnostic = exportData, bootstrapZero = function() appendBootstrap(0) end, bootstrapOne = function() appendBootstrap(1) end, bootstrapCommit = finishBootstrap }) do
        local fn = callback
        local publishAfter = role == "action" or role == "diagnostic"
        local stopRole = role == "stop" or role == "bootstrapZero" or role == "bootstrapOne" or role == "bootstrapCommit"
        local keyRole = role
        local b = CreateFrame("Button", "WAA_Background_" .. role, UIParent)
        b:SetSize(1, 1); b:SetPoint("TOPLEFT", UIParent, "TOPLEFT", -8, 8); b:SetAlpha(0)
        if stopRole then b:RegisterForClicks("LeftButtonDown", "LeftButtonUp") else b:RegisterForClicks("LeftButtonUp") end
        b:SetScript("OnClick", function(_, _, down)
            if stopRole and down ~= nil then
                local key = S.keys[keyRole]
                if down then focusStop.dispatch(key, fn) else focusStop.down[key] = nil end
            else guarded(fn) end
            if publishAfter then guarded(publishTelemetry) end
        end)
        proxies[role] = b
    end
    local function configureKeys(fallback)
        ClearOverrideBindings(bindingOwner)
        focusStop.down = {}
        local map = fallback and S.keys.fallback or { action = "F13", command = "F14", diagnostic = "F15", bootstrapZero = "F16", bootstrapOne = "F17", bootstrapCommit = "F18", stop = "F19" }
        local explicitFailure, uncertain = false, false
        for role, key in pairs(map) do
            local ok, result = pcall(SetOverrideBindingClick, bindingOwner, true, key, proxies[role]:GetName(), "LeftButton")
            S.bindings[key] = { callOk = ok, accepted = ok and result == true, returned = not ok and "error" or result == true and "true" or result == false and "false" or "nil", returnType = type(result) }
            if not ok or result == false then explicitFailure = true elseif result ~= true then uncertain = true end
        end
        S.keys.action, S.keys.command, S.keys.diagnostic = map.action, map.command, map.diagnostic
        S.keys.bootstrapZero, S.keys.bootstrapOne, S.keys.bootstrapCommit = map.bootstrapZero, map.bootstrapOne, map.bootstrapCommit
        S.keys.stop = map.stop
        S.keys.mode = explicitFailure and "unsupported" or uncertain and "unverified" or fallback and "fallback" or "primary"
    end
    configureKeys(true)
    SLASH_WAA1 = "/waa"
    SlashCmdList.WAA = function(text)
        if text == "fallback" then guarded(configureKeys, true); publishTelemetry()
        elseif text == "primary" then guarded(configureKeys, false); publishTelemetry()
        else panel:Show() end
    end
    panel:Hide()
end
tick = function()
    if not DB then return end
    local now = monotime()
    local auctionFrame = _G.AuctionHouseFrame
    if auctionFrame and type(auctionFrame.IsShown) == "function" then
        local ok, visible = pcall(auctionFrame.IsShown, auctionFrame)
        if ok and type(visible) == "boolean" and visible ~= S.ah then
            if S.frameVisibleCandidate ~= visible then S.frameVisibleCandidate, S.frameVisibleSince = visible, now
            elseif now - S.frameVisibleSince >= 0.4 then setAuctionHouseVisible(visible) end
        else S.frameVisibleCandidate, S.frameVisibleSince = nil, nil end
    end
    if not S.ah and (S.op or S.send or S.scanActive or S.pending or S.verify) then setAuctionHouseVisible(false, true) end
    if S.bootstrapActive and (now >= S.bootstrapDeadline or now >= S.bootstrapMaxUntil) then discardBootstrap("bootstrap_timeout") end
    if S.stopBootstrapActive and (now >= S.stopBootstrapDeadline or now >= S.stopBootstrapMaxUntil) then discardStopBootstrap("stop_bootstrap_timeout") end
    if S.receiving and now >= S.receiverDeadline then closeReceiver("timeout") end
    local falling = IsFalling() and true or false
    if S.wasFalling == false and falling and S.ah and not DB.transaction and not S.op and not S.send and not S.scanActive and not S.pending then
        event("movement_observed", 0, 1, 0, "检测到离地（IsFalling）；拍卖行仍开；epoch=" .. epoch())
    end
    S.wasFalling = falling
    M.tick()
    if S.verify then
        local verify = S.verify
        if verify.transaction ~= DB.transaction then S.verify = nil
        elseif now >= verify.deadline then recordUnconfirmedSell("上架后八秒内未取得完整确认")
        elseif verify.nextAttempt and now >= verify.nextAttempt and not S.op and not S.send then
            verify.attempts, verify.nextAttempt = verify.attempts + 1, nil
            requestOwned("verify")
        end
    end
    if S.send and now > S.send.untilTime then
        if not recordUnconfirmedSell("上架后的只读核验节流等待超时")
            and (DB.transaction or not recoverRead("接口节流等待超时，稍后重新只读查价。")) then skipAttempt("接口节流等待超时。", DB.transaction ~= nil) end
    elseif S.send and not S.op and (not M.busy() or M.status == "queued") and (DB.transaction or now >= (S.manualUntil or 0)) and canSend() then
        local send = S.send
        S.send = nil
        S.op = send.extra; S.op.kind, S.op.deadline = send.kind, now + 10
        ownRead = true
        local ok, err = pcall(send.fn)
        ownRead = false
        if not ok then error(err) end
    end
    if S.op and now > S.op.deadline then
        local readOnly = S.op.kind == "search" or S.op.kind == "owned" or S.op.kind == "quote"
        if not recordUnconfirmedSell("上架提交后的服务器响应超时")
            and (DB.transaction or not readOnly or not recoverRead("等待只读查询结果超时，稍后重新查价。")) then
            skipAttempt("等待服务器结果超时，本次提交结果未确认。", DB.transaction ~= nil)
        end
    end
    if S.pending and S.pending.kind == "confirm" and (now - S.pending.quotedAt > 15 or not quoteActive()) then
        DB.scheduleAfter = S.pending.itemId
        clearPending(); S.notify = "商品报价已过期，重新只读扫描。"; startScan()
    end
    if S.pending and S.pending.cancelNew and now - S.pending.validatedAt > 15 then skipAttempt("定向撤单核验超过15秒，动作未提交。", false) end
    if S.attemptRetryAt and now >= S.attemptRetryAt and S.running and not S.automationStopped
        and S.ah and not S.op and not S.send and not S.scanActive and not S.pending and not DB.transaction then
        S.attemptRetryAt = nil
        for _, due in pairs(S.attemptAfter or {}) do
            if due > now then S.attemptRetryAt = math.min(S.attemptRetryAt or due, due) end
        end
        planAction()
    end
    local readReady = now >= (S.manualUntil or 0) and now >= (S.readRetryAt or 0) and now >= (S.readDeferredUntil or 0)
    if S.readResume and S.running and S.ah and not S.op and not S.send and not S.scanActive and not DB.unknown and not DB.transaction and readReady then
        S.readResume, S.readRetryAt = false, nil
        local nextCycle = S.readDeferredUntil ~= nil
        if nextCycle then S.readRecoveryCount, S.readDeferredUntil = 0, nil end
        startScan(nextCycle)
    elseif S.running and S.ah and not S.op and not S.send and not S.scanActive and now >= S.nextScan and readReady and not DB.unknown and (not S.pending or S.pending.kind ~= "confirm" and not S.pending.cancelNew) then
        S.readRecoveryCount, S.readDeferredUntil = 0, nil
        startScan(true)
    end
    if statusText then
        local names = { idle = "等待", scanning = "查价中", ready = "待执行", wait = "等待服务器", error = "已停止" }
        local actions = { buy = "准备买入", confirm = "确认买入", sell = "发布商品", cancel = "下架挂单" }
        local action = S.pending and (actions[S.pending.kind] .. " " .. item(S.pending.itemId).name .. " ×" .. S.pending.qty) or "无待执行动作"
        statusText:SetText((S.running and "运行" or "暂停") .. " · " .. (S.ah and "拍卖行已打开" or "拍卖行未打开") .. " · " .. (names[S.phase] or S.phase) .. "\n" .. action .. "\n" .. S.notify .. "\n已花费 " .. DB.spent .. " 铜；买入 " .. DB.buyCount .. " 件")
        actionButton:SetText(S.pending and (actions[S.pending.kind] .. " F8") or "桌面执行")
        if S.pending and S.running and not S.op and not S.send then actionButton:Enable() else actionButton:Disable() end
    end
end
setAuctionHouseVisible = function(visible, force)
    if S.ah == visible and not force then return end
    S.ah = visible
    if not visible and M.busy() then M.release("cancelled", "拍卖行关闭，采集已取消。") end
    if visible then
        S.closedActionId = nil
        if S.running and not DB.unknown then startScan(true) end
    elseif DB.transaction then
        if not recordUnconfirmedSell("上架等待期间拍卖行关闭") then skipAttempt("交易等待期间拍卖行关闭。", true) end
    else
        local closedActionId = S.running and not DB.unknown and S.pending and S.pending.actionId or nil
        if S.op and S.op.kind == "quote" then resultFor(S.op.intent.actionId, "not_sent") end
        clearPending()
        S.closedActionId = closedActionId
        S.ownedComplete = false
        for _, rule in ipairs(DB.config.rules) do invalidateMarket(item(rule.itemId), not rule.enabled) end
        S.op, S.send, S.scanActive, S.phase = nil, nil, false, S.automationStopped and S.phase or "wait"; S.notify = S.running and "拍卖行已关闭，等待重新打开；未提交动作已取消。" or "拍卖行已关闭，未提交动作已取消。"
    end
end
local function onEvent(eventName, ...)
    if eventName == "ADDON_LOADED" then
        if ... ~= ADDON then return end
        WoWAuctionAssistDB = type(WoWAuctionAssistDB) == "table" and WoWAuctionAssistDB or {}
        DB = WoWAuctionAssistDB
        if type(DB.config) == "table" then
            for _, rule in ipairs(DB.config.rules) do
                if not validBuyStages(rule.buyStages) then error("追加买入阶段配置损坏，原配置已保留。") end
            end
        end
        DB.config = type(DB.config) == "table" and DB.config or { interval = 150, interval_max = 210, budget = 0, rules = {} }
        if DB.config.interval_max == nil then DB.config.interval_max = DB.config.interval end
        for _, rule in ipairs(DB.config.rules) do
            migrateRule(rule)
            invalidateMarket(item(rule.itemId), not rule.enabled)
        end
        DB.counts = type(DB.counts) == "table" and DB.counts or {}
        DB.receipts = type(DB.receipts) == "table" and DB.receipts or {}
        DB.receiptEvicted = whole(DB.receiptEvicted, 0, 1000000000000000) and DB.receiptEvicted or 0
        if #DB.receipts > 1000 then
            local retained = {}
            for index = #DB.receipts - 999, #DB.receipts do retained[#retained + 1] = DB.receipts[index] end
            DB.receiptEvicted = DB.receiptEvicted + #DB.receipts - #retained
            DB.receipts = retained
        end
        DB.spent, DB.buyCount = tonumber(DB.spent) or 0, tonumber(DB.buyCount) or 0
        rememberUnconfirmedSellAuction(DB.unconfirmedSell)
        pruneSaleEvidence()
        if DB.scanCycle then ensureScanCycle(false) end
        S.automationStopped = DB.run and DB.run.runPaused == true or false
        settleOldAttempt("重载时旧交易没有确切反馈，按单次失败归档")
        installReadHooks()
        buildUI()
        requestItemNames()
        C_Timer.NewTicker(0.2, function() guarded(tick) end)
        C_Timer.NewTicker(0.5, function() guarded(publishTelemetry) end)
        event("loaded", 0, 0, 0, DB.run and "已加载，等待桌面校验原轮次后恢复。" or "已加载，默认暂停。")
        publishTelemetry()
        return
    end
    if not DB then return end
    if eventName == "REPLICATE_ITEM_LIST_UPDATE" then M.updated()
    elseif eventName == "GET_ITEM_INFO_RECEIVED" then
        local id, success = ...
        if ruleByID(id) then
            S.nameRequests[id] = nil
            if success then itemMetadata(id); publishTelemetry() end
        end
    elseif eventName == "AUCTION_HOUSE_SHOW" then setAuctionHouseVisible(true)
    elseif eventName == "AUCTION_HOUSE_CLOSED" then setAuctionHouseVisible(false)
    elseif eventName == "PLAYER_INTERACTION_MANAGER_FRAME_SHOW" or eventName == "PLAYER_INTERACTION_MANAGER_FRAME_HIDE" then
        local frameType = ...
        if frameType == Enum.PlayerInteractionType.Auctioneer then setAuctionHouseVisible(eventName == "PLAYER_INTERACTION_MANAGER_FRAME_SHOW") end
    elseif eventName == "OWNED_AUCTIONS_UPDATED" then
        if not S.ah then return end
        if not DB.transaction and monotime() < (S.manualUntil or 0) then return end
        if S.op and S.op.kind == "owned" then finishOwned()
        else
            local complete, changed = refreshOwnedCache()
            if complete and S.verify and S.verify.transaction == DB.transaction and not S.op and not S.send
                and monotime() < S.verify.deadline and finishSellVerification() then return end
            if complete and changed and S.scanActive and S.op and S.op.kind == "search"
                and (S.op.ownedRevision or 0) ~= (item(S.op.id).ownedRevision or 0) then S.rescan = true end
            if not DB.transaction and not S.scanActive and not S.op and not S.send and (S.phase == "ready" or S.phase == "idle") then
                if complete and changed and S.running and #DB.config.rules > 0 then
                    local cancelId = S.pending and S.pending.cancelNew and S.pending.auctionId
                    clearPending()
                    S.notify = "自有挂单变化，旧行情与排名已失效；正在重新核实数量。"
                    if cancelId then requestOwned("cancelnew", cancelId) else planAction() end
                elseif not S.running then S.phase = "idle" end
            end
        end
    elseif eventName == "COMMODITY_SEARCH_RESULTS_UPDATED" or eventName == "COMMODITY_SEARCH_RESULTS_ADDED" then
        if not S.ah then return end
        local id = ...
        if S.op and S.op.kind == "search" and S.op.id == id then readSearch("commodity") end
    elseif eventName == "ITEM_SEARCH_RESULTS_UPDATED" or eventName == "ITEM_SEARCH_RESULTS_ADDED" then
        if not S.ah then return end
        local key = ...
        if S.op and S.op.kind == "search" and type(key) == "table" and key.itemID == S.op.id then
            local expected = S.op.key
            if type(expected) ~= "table" then return end
            for _, field in ipairs({ "itemID", "itemLevel", "itemSuffix", "battlePetSpeciesID" }) do
                if (key[field] or 0) ~= (expected[field] or 0) then return end
            end
            readSearch("item")
        end
    elseif eventName == "COMMODITY_PRICE_UPDATED" then
        local unitPrice, totalPrice = ...
        if S.op and S.op.kind == "quote" then
            local p = S.op.intent
            local rule = ruleByID(p.itemId)
            local stage, remaining = matchingBuyStage(rule, p)
            if not item(p.itemId).complete then
                DB.scheduleAfter = p.itemId
                resultFor(p.actionId, "not_sent")
                S.op = nil
                S.notify = "报价期间自有挂单或配置变化，旧行情已失效；重新只读查价。"
                if S.running then startScan() end
                return
            end
            if DB.unknown or DB.transaction or not stage or p.qty > stage.buyBatch or p.qty > remaining or p.generation ~= S.generation or not whole(totalPrice, 1, p.total) or totalPrice > stage.buyMax * p.qty or committedSpent() + totalPrice > DB.config.budget or totalPrice > GetMoney() or not whole(unitPrice, 1, stage.buyMax) then
                skipAttempt("商品报价超出扫描总价、限价或预算，未购买。", false); return
            end
            if not quoteActive() then skipAttempt("商品报价已过期或有效期未知，未购买。", false); return end
            resultFor(p.actionId, "prepared")
            p.kind, p.total, p.price, p.quotedAt = "confirm", totalPrice, math.ceil(totalPrice / p.qty), monotime()
            S.op, S.phase, S.notify = nil, "ready", "商品报价已核对；15秒内等待确认点击。"
            setPending(p)
            event("quote_ready", p.itemId, p.qty, p.price, "总价 " .. totalPrice .. " 铜")
        end
    elseif eventName == "COMMODITY_PRICE_UNAVAILABLE" then
        if S.op and S.op.kind == "quote" then skipAttempt("商品报价不可用，未购买。", false) end
    elseif eventName == "COMMODITY_PURCHASE_SUCCEEDED" then
        local id = ...
        if S.op and S.op.kind == "buy" and DB.transaction and (id == nil or id == DB.transaction.itemId) then
            successTransaction("服务器已确认商品买入。")
        end
    elseif eventName == "COMMODITY_PURCHASE_FAILED" then
        if S.op and S.op.kind == "buy" then skipAttempt("服务器报告商品购买失败。", true) end
    elseif eventName == "AUCTION_HOUSE_AUCTION_CREATED" then
        if S.op and S.op.kind == "sell" and DB.transaction then
            local createdId = ...
            if type(createdId) == "number" and createdId > 0 then
                local known = S.ownedByID[createdId]
                local previousItem = DB.unconfirmedSellAuctionIds and DB.unconfirmedSellAuctionIds[tostring(createdId)]
                if known and known.itemId ~= DB.transaction.itemId
                    or previousItem and previousItem ~= DB.transaction.itemId then return end
                DB.transaction.createdAuctionId = createdId
            end
            S.op = nil; beginSellVerification()
        end
    elseif eventName == "AUCTION_CANCELED" then
        if S.op and S.op.kind == "cancel" and DB.transaction then S.op = nil; requestOwned("verify") end
    elseif eventName == "AUCTION_MULTISELL_FAILURE" then
        if DB.transaction and not recordUnconfirmedSell("发布接口报告失败，结果未确认") then skipAttempt("发布接口失败，结果未确认。", true) end
    elseif eventName == "UI_ERROR_MESSAGE" then
        local code = ...
        if S.op and (S.op.kind == "quote" or DB.transaction)
            and not recordUnconfirmedSell("上架期间游戏报告接口错误（代码 " .. tostring(code) .. "）") then
            skipAttempt("游戏报告接口错误（代码 " .. tostring(code) .. "）。", DB.transaction ~= nil)
        end
    end
end
local frame = CreateFrame("Frame")
for _, name in ipairs({ "ADDON_LOADED", "GET_ITEM_INFO_RECEIVED", "AUCTION_HOUSE_SHOW", "AUCTION_HOUSE_CLOSED", "REPLICATE_ITEM_LIST_UPDATE", "PLAYER_INTERACTION_MANAGER_FRAME_SHOW", "PLAYER_INTERACTION_MANAGER_FRAME_HIDE", "OWNED_AUCTIONS_UPDATED", "COMMODITY_SEARCH_RESULTS_UPDATED", "COMMODITY_SEARCH_RESULTS_ADDED", "ITEM_SEARCH_RESULTS_UPDATED", "ITEM_SEARCH_RESULTS_ADDED", "COMMODITY_PRICE_UPDATED", "COMMODITY_PRICE_UNAVAILABLE", "COMMODITY_PURCHASE_SUCCEEDED", "COMMODITY_PURCHASE_FAILED", "AUCTION_HOUSE_AUCTION_CREATED", "AUCTION_CANCELED", "AUCTION_MULTISELL_FAILURE", "UI_ERROR_MESSAGE" }) do frame:RegisterEvent(name) end
frame:SetScript("OnEvent", function(_, name, ...) guarded(onEvent, name, ...) end)
