local ADDON = ...
local VERSION = "0.1.0"
local UI_VERSION = "1.0.7"
local AH = C_AuctionHouse
local ARRAY = {}
local SELL_DURATION_CODES = { [2] = 1, [8] = 2, [24] = 3 }
local DEFAULT_SELL_DURATION = 24
local S = {
    session = tostring(GetServerTime()) .. ":" .. tostring(GetTimePreciseSec()) .. ":" .. tostring(math.random(100000, 999999)),
    seq = 0, eventSeq = 0, actionSeq = 0, events = {}, items = {}, owned = {}, ownedByID = {}, lastResult = {},
    armedActions = {}, armedOrder = {},
    ah = false, running = false, phase = "idle", error = "", notify = "启动默认暂停，请先配置。",
    scan = 0, nextScan = 0, generation = 0,
    challenge = "", transportCounter = 0, transportGeneration = 0, receiverNonce = "", receiverReady = false,
    receiverDeadline = 0, receiverOpenedAt = 0, receiverReject = "", uiBusy = false, bindings = {},
    keys = { mode = "unverified", action = "F6", command = "F7", diagnostic = "F8", bootstrapZero = "F9", bootstrapOne = "F10", bootstrapCommit = "F11", stop = "F5", fallback = { action = "F6", command = "F7", diagnostic = "F8", bootstrapZero = "F9", bootstrapOne = "F10", bootstrapCommit = "F11", stop = "F5" } },
    bootstrapNonce = "", bootstrapBuffer = {}, bootstrapActive = false, bootstrapDeadline = 0,
    stopBootstrapBuffer = {}, stopBootstrapActive = false, stopBootstrapDeadline = 0,
    lastBootstrapBits = 0, lastStopBits = 0, receiverKeyUpInstalled = false,
    commitReceiverUps = 0, commitFocusUps = 0, commitBindingUps = 0, commitCloseReleases = 0,
    nameRequests = {}, refreshNeeded = {}, pickupRetry = {},
    ownedComplete = false,
}
local Mail = _G.WAA_Mailbox
local Merchant = _G.WAA_Merchant
local Reentry = _G.WAA_Reentry
local Guardian = _G.WAA_Guardian
S.inventory = _G.WAA_Inventory
local telemetryAnchor = { "WAA2_SLOT_BEGIN|" .. S.session, "", 0, "WAA2_SLOT_END|" .. S.session }
local telemetryAnchorAddress = tostring(telemetryAnchor)
_G.WAA_TelemetryAnchor = telemetryAnchor
local DB, panel, statusText, actionButton, exportFrame, exportBox, commandFrame, commandBox
local receiverFrame, receiverBox, bindingOwner
local startScan, startTargetScan, nextItem, completeScan, planAction, requestOwned, finishOwned, tick, executeAction
local publishTelemetry, openReceiver, closeReceiver, requestItemNames
local strategyDecision, itemMetadata
local setAuctionHouseVisible
local beginBootstrap, appendBootstrap, finishBootstrap, beginStopBootstrap
local skipAttempt
local serialFinish, finishStop, confirmDelta, rememberUnconfirmedSellAuction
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
-- Adjacent rows usually have identical fields. Reuse their order only after
-- checking the complete key set, never their values or a previous frame.
local function objectKeys(value, shape)
    if shape and shape.keys then
        local count = 0
        for key in pairs(value) do
            if not shape.fields[key] then count = -1; break end
            count = count + 1
        end
        if count == #shape.keys then return shape.keys end
    end
    local keys, fields = {}, shape and {}
    for key in pairs(value) do
        keys[#keys + 1] = key
        if fields then
            if type(key) == "string" then fields[key] = true else fields = nil end
        end
    end
    table.sort(keys)
    if fields then shape.keys, shape.fields = keys, fields end
    return keys
end
local function json(value, keyCache, shape)
    local kind = type(value)
    if kind == "nil" then return "null" end
    if kind == "boolean" then return value and "true" or "false" end
    if kind == "number" then
        if value ~= value or value == math.huge or value == -math.huge then return "null" end
        if value == math.floor(value) then
            -- Keep signed zero and larger exact integers on the floating-point formatter.
            if value > 0 and value <= 2147483647 then return string.format("%d", value) end
            if math.abs(value) <= 9007199254740991 then return string.format("%.0f", value) end
        end
        return tostring(value)
    end
    if kind == "string" then
        return '"' .. value:gsub('[%z\1-\31\\"]', function(c)
            if c == '"' then return '\\"' end
            if c == '\\' then return '\\\\' end
            return string.format("\\u%04x", string.byte(c))
        end) .. '"'
    end
    keyCache = keyCache or {}
    local parts = {}
    if getmetatable(value) == ARRAY then
        local rowShape = #value > 1 and {}
        for i = 1, #value do parts[i] = json(value[i], keyCache, rowShape) end
        return "[" .. table.concat(parts, ",") .. "]"
    end
    local keys = objectKeys(value, shape)
    for index, key in ipairs(keys) do
        local encoded = keyCache[key]
        if not encoded then
            local text = type(key) == "string" and key or tostring(key)
            encoded = keyCache[text] or json(text, keyCache) .. ":"
            keyCache[text] = encoded
        end
        parts[index] = encoded .. json(value[key], keyCache)
    end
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
local function committedSpent() return runSpent() end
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
    local bought, ceiling = runBought(rule.itemId), 0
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
    DB.unconfirmedSellCycles = {}
end
local function ensureScanCycle(advance, restart)
    local cycle = DB.scanCycle
    if cycle and (not whole(cycle.id, 1, 9007199254740991) or not whole(cycle.delay, 0, 86400)
        or not whole(cycle.nextDue, 1, 9007199254740991) or type(cycle.completed) ~= "boolean") then
        error("持久查价周期不完整，禁止创建替代周期。")
    end
    if not cycle or restart or advance and cycle.completed then
        local delay = 0 -- Cycles represent complete rule passes, independent of movement.
        local nextId = cycle and cycle.id + 1 or 1
        local legacy = not cycle and DB.strategyPostAt
        cycle = { id = nextId, delay = delay, nextDue = epoch() + delay, completed = false }
        DB.scanCycle = cycle
        DB.unconfirmedSellCycles = {}
        DB.strategyPostCycle = DB.strategyPostCycle or {}
        if legacy then
            for id in pairs(legacy) do DB.strategyPostCycle[id] = nextId end
        end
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
    S.pickupWait, S.pickupRetry = nil, {}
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
function S.probe(fn, argument)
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
function S.restoreMarketReads()
    if not S.running or S.automationStopped then return end
    for _, rule in ipairs(DB.config.rules) do S.refreshNeeded[rule.itemId] = true end
    S.ownedComplete, S.readResume, S.marketRecheck = false, true, true
    S.notify = "全市场采集已释放，正在重新核实助手行情后继续原轮次。"
end
local Market = _G.WAA_AuctionMarket.new(AH, {
    database = function() return DB end,
    isOpen = function() return S.ah end,
    queued = function()
        local running = S.running and not S.automationStopped
        S.pickupWait = nil
        if S.pending and S.pending.kind ~= "confirm" then clearPending() end
        return running
    end,
    acquire = function()
        if DB.transaction or DB.unknown or S.verify or S.op or S.send or S.pending and S.pending.kind == "confirm" then return false end
        S.scanActive = false
        if S.pending then clearPending() end
        return true
    end,
    resume = S.restoreMarketReads,
}, whole, integer, S.probe, arr)
function S.marketAllowsAction()
    return Market.allowsAssistantWork(S.pending and S.pending.kind == "confirm")
end
local function ruleByID(id)
    for _, rule in ipairs(DB.config.rules) do if rule.itemId == id then return rule end end
end
local function setPending(p)
    p.ownedRevision = item(p.itemId).ownedRevision or 0
    if p.kind == "sell" and p.sellDuration == nil then
        local rule = ruleByID(p.itemId)
        p.sellDuration = rule and rule.sellDuration or DEFAULT_SELL_DURATION
    end
    local serial = tonumber(DB.actionNumber) or 0
    for _, old in ipairs(DB.anomalies or {}) do serial = math.max(serial, tonumber(old.actionId) or 0) end
    for _, old in ipairs(DB.receipts or {}) do serial = math.max(serial, tonumber(old.actionId) or 0) end
    if not whole(serial, 0, 9007199254740990) then error("交易动作编号无效，原记录保留。") end
    DB.actionNumber = serial + 1
    S.actionSeq, p.actionId = DB.actionNumber, string.format("%.0f", DB.actionNumber)
    S.pending, S.armed, S.closedActionId, S.cancelledReadActionId = p, nil, nil, nil
end
local function fail(message, unknown)
    S.readTiming, S.pickupWait = nil, nil
    Market.cancel("助手错误停止，采集已取消。")
    if not DB.transaction then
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
function S.recordAnomaly(tx, message)
    if type(DB.anomalies) ~= "table" then
        if DB.anomalies ~= nil then error("异常订单存储损坏，原交易保留。") end
        DB.anomalies = {}
    end
    if type(tx.sourceSession) ~= "string" or tx.sourceSession == "" then tx.sourceSession = S.session end
    if type(tx.actionId) ~= "string" or not tx.actionId:match("^%d+$") then
        DB.actionNumber = (tonumber(DB.actionNumber) or 0) + 1
        tx.actionId = string.format("%.0f", DB.actionNumber)
        tx.legacyIdentityMissing = true
    end
    for _, old in ipairs(DB.anomalies) do
        if old.sourceSession == tx.sourceSession and old.actionId == tx.actionId then return end
    end
    -- SavedVariables is assigned before releasing the active transaction. Never reserve its budget.
    DB.anomalies[#DB.anomalies + 1] = { sourceSession = tx.sourceSession or S.session,
        actionId = tx.actionId or "", itemId = tx.itemId, itemName = item(tx.itemId).name,
        kind = tx.kind, qty = tx.qty, price = tx.price or 0, total = tx.total or 0,
        depositCopper = tx.depositCopper or 0, at = tx.at or epoch(), runId = tx.runId or "",
        reason = message, status = "pending", transaction = tx }
    if tx.kind == "sell" then rememberUnconfirmedSellAuction(tx) end
end
skipAttempt = function(message, unknown)
    S.readTiming = nil
    local tx = DB.transaction
    local read = S.op or S.send and S.send.extra
    if not tx and not unknown and read and read.cancelRequest and not S.pending then
        -- A failed preflight belongs to this request, not to the current rule or a submitted order.
        S.op, S.send, S.apiWaiting, S.apiWaitStarted = nil, nil, false, nil
        if S.lastPost == read.cancelPost then S.lastPost, S.lastPostBaseline = nil, nil end
        S.cancelNewRejection = { request = read.cancelRequest, message = message }
        S.phase, S.notify = S.intervalUntil and "interval" or "idle", message
        event("attempt_skipped", read.cancelPost.auctions[1].itemId, 0, 0, message)
        return
    end
    local intent = tx or S.pending or S.op and S.op.intent
    local id = intent and intent.itemId or S.op and S.op.id or S.send and S.send.extra and S.send.extra.id or S.currentItem
    cancelOwnQuote()
    if tx then
        S.recordAnomaly(tx, message)
        if tx.kind == "sell" and Mail then Mail.record_deposit(tx, false, S.session, epoch()) end
    end
    archiveFailure(intent, tx and "unconfirmed" or "not_sent", message)
    if intent then resultFor(intent.actionId, tx and "unconfirmed" or "not_sent") end
    DB.transaction, DB.unknown = nil, nil
    S.pending, S.op, S.send, S.armed, S.verify, S.closedActionId = nil, nil, nil, nil, nil, nil
    S.scanActive, S.readResume = false, false
    S.apiWaiting, S.apiWaitStarted, S.apiResumeItem, S.apiResumeAuction = false, nil, nil, nil
    S.lastPost, S.lastPostBaseline = nil, nil
    S.error, S.notify = "", message .. (tx and "；已记录异常订单，后续继续。" or "；本次未提交，后续继续。")
    event("attempt_skipped", id, 0, 0, S.notify)
    if S.stopMode then finishStop() elseif S.running then serialFinish() else S.phase = "idle" end
end
local function guarded(fn, ...)
    local ok, err = pcall(fn, ...)
    if not ok then
        if DB then fail("插件错误：" .. tostring(err), DB.transaction ~= nil) end
        print("|cffff5555和平：" .. tostring(err) .. "|r")
    end
    return ok
end
rememberUnconfirmedSellAuction = function(receipt)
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
    if type(DB.transaction) ~= "table" or DB.transaction.kind ~= "sell" then return false end
    skipAttempt(message, true)
    return true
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
local function ownedRowsByItem()
    local groups = {}
    -- Partial sales can have several rows for one auction. Preserve every row in order.
    for _, row in ipairs(S.owned) do
        local rows = groups[row.itemId]
        if not rows then rows = {}; groups[row.itemId] = rows end
        rows[#rows + 1] = row
    end
    return groups
end
local function refreshSaleEvidence()
    pruneSaleEvidence()
    -- The exception needs complete, bounded, exact auction identities. Overflow
    -- disables only this evidence; ordinary cycle limits remain in force.
    if #S.owned > 1000 then DB.strategySales = {}; return end
    local groups
    for _, rule in ipairs(DB.config.rules) do
        if rule.enabled and rule.strategyEnabled then
            groups = groups or ownedRowsByItem()
            local key, active, sold = tostring(rule.itemId), {}, {}
            for _, row in ipairs(groups[rule.itemId] or {}) do
                local id = tostring(row.auctionId)
                if row.status == 0 and row.quantity > 0 then active[id] = row
                elseif row.status == 1 then
                    local sum = sold[id] or { qty = 0, total = 0 }
                    sum.qty, sum.total = sum.qty + row.quantity, sum.total + row.totalPrice
                    sold[id] = sum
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
local function bagItems(id, choose, strict)
    local total, location, count = 0, nil, 0
    local extra = Constants and Constants.InventoryConstants and Constants.InventoryConstants.NumReagentBagSlots or 0
    for bag = 0, (NUM_BAG_SLOTS or 4) + extra do
        local slots = C_Container.GetContainerNumSlots(bag)
        if strict and not whole(slots, 0, 200) then return nil end
        for slot = 1, (slots or 0) do
            local info = C_Container.GetContainerItemInfo(bag, slot)
            if strict and info and (not whole(info.itemID, 1, 10000000) or not whole(info.stackCount, 0, 2000000000)) then return nil end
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
        if counts.bag > 0 then S.pickupRetry[rule.itemId] = nil end
    end
end
-- A purchase can reach the inbox before the inventory provider has seen it.
-- It permits an inbox check, never a synthetic stock count or a take.
function S.deliveryPending(id)
    local deliveries = S.inventory and S.inventory.deliveries
    local bought = id and deliveries and deliveries[id]
    if not bought then return false end
    local elapsed = monotime() - bought
    if elapsed > 72*3600 then deliveries[id] = nil; return false end
    return elapsed >= 2
end
function S.pickupItemId()
    local wait = S.pickupWait
    if not wait or monotime() >= wait.deadline or item(wait.id).bag > 0
        or ((S.inventory.mailCount(wait.id) or 0) <= 0 and not S.deliveryPending(wait.id)) then return 0 end
    return wait.id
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
        total = tx.total or 0, at = tx.at or 0, createdAuctionId = tx.createdAuctionId or 0, depositCopper = tx.depositCopper or 0,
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
    local receipt = { sourceSession = value.sourceSession, actionId = value.actionId, kind = value.kind,
        itemId = value.itemId, qty = value.qty, total = value.total or 0, price = value.price or 0,
        at = value.at, auctionId = value.auctionId or 0, status = "confirmed" }
    if value.kind == "sell" then
        receipt.depositStatus = value.depositStatus == "confirmed" and "confirmed" or "unknown"
        receipt.depositCopper = receipt.depositStatus == "confirmed" and (value.depositActualCopper or value.depositCopper) or nil
    end
    return receipt
end
function S.executionSnapshot(selected)
    local states = {}
    for _, rule in ipairs(DB.config.rules) do
        if rule.enabled and (not selected or selected[rule.itemId]) then states[tostring(rule.itemId)] = rule.itemId == S.currentItem and "waiting" or "queued" end
    end
    local stage = "idle"
    if DB.transaction then stage = "confirm"
    elseif S.stopMode == "pause" then stage = "paused"
    elseif S.running and not S.ah then stage = "wait_ah"
    elseif S.apiWaiting then stage = "wait_api"
    elseif S.intervalUntil then stage = "interval"
    elseif S.pickupWait then stage = "queued"
    elseif S.op then stage = S.op.kind == "quote" and "quote" or "search"
    elseif S.send or S.scanActive then stage = "search"
    elseif S.pending then stage = S.pending.kind == "confirm" and "buy" or S.pending.kind
    elseif S.running then stage = "queued" end
    return {itemId=S.currentItem or 0,stage=stage,states=states,stopMode=S.stopMode or "",draining=S.draining == true,
        throttleRemaining=0}
end
function S.anomalySnapshot()
    local values = arr()
    local count, offset = #(DB.anomalies or {}), S.anomalyOffset or 0
    if not whole(offset, 0, math.max(0, count - 1)) then offset = 0 end
    S.anomalyOffset = offset
    for index = offset + 1, math.min(offset + 1000, count) do
        local value = DB.anomalies[index]
        values[#values + 1] = {sourceSession=value.sourceSession,actionId=value.actionId,itemId=value.itemId,
            itemName=value.itemName,kind=value.kind,qty=value.qty,price=value.price,total=value.total,
            depositCopper=value.depositCopper,at=value.at,runId=value.runId,reason=value.reason,status="pending"}
    end
    return values, offset
end
local function snapshot(full)
    if S.ah and S.refreshOwnedCache and type(AH.GetNumOwnedAuctions) == "function"
        and type(AH.GetOwnedAuctionInfo) == "function" then S.refreshOwnedCache(true) end
    updateBags()
    local money = S.probe(GetMoney)
    local moneyKnown = whole(money, 0, 9007199254740991)
    local rows, selected = arr(), {}
    local offset = full and 0 or math.min(S.itemOffset or 0, math.max(0, #DB.config.rules - 1))
    if not full then
        -- Keep recent results visible when a desktop poll spans several items.
        if not S.itemOffset and S.currentItem and #DB.config.rules > 32 then
            for index, rule in ipairs(DB.config.rules) do
                if rule.itemId == S.currentItem then offset = math.max(0, index - 32); break end
            end
        end
        for index = offset + 1, math.min(offset + 32, #DB.config.rules) do selected[DB.config.rules[index].itemId] = true end
        if S.currentItem then selected[S.currentItem] = true end
        if S.pending then selected[S.pending.itemId] = true end
    end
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
        if full or selected[rule.itemId] then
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
            reservedBought = 0, sold = counts.sold,
            at = it.at, kind = it.kind, complete = it.complete }
    end
    end
    local anomalies, anomalyOffset = S.anomalySnapshot()
    local inventory = S.inventory and S.inventory.snapshot(arr) or nil
    if inventory then
        local ok, marketKey = pcall(Market.scope)
        if ok and type(marketKey) == "string" then inventory.marketKey = marketKey end
    end
    local intent = S.pending and { itemId = S.pending.itemId, qty = S.pending.qty, total = S.pending.total or 0, price = S.pending.price or 0, auctionId = S.pending.auctionId or 0, cancelNew = S.pending.cancelNew and true or false, postActionId = S.pending.postActionId or "" } or {}
    if S.pending and S.pending.kind == "sell" and S.pending.sellDuration ~= 2 then intent.sellDuration = S.pending.sellDuration end
    -- Older clients read refusals from error. Only annotate a frame with no independent error.
    local rejection = S.cancelNewRejection
    if rejection and (rejection.request ~= S.ack or S.error ~= "" or S.fatalError or S.phase == "error") then
        rejection = nil
    end
    return {
        protocol = "WAA1", version = VERSION, session = S.session, seq = S.seq, ack = S.ack or "",
        cancelNewRejectedRequest = rejection and rejection.request,
        configAck = S.configAck or "", configRevision = S.generation,
        ah = S.ah, running = S.running, automationStopped = S.automationStopped == true, phase = S.phase, pending = S.pending and S.pending.kind or "",
        pickupItemId = S.pickupItemId(),
        pickupDeliveryId = S.deliveryPending(S.currentItem) and S.currentItem or 0,
        manualBusy = false, marketBusy = Market.busy(),
        error = rejection and rejection.message or S.error, notify = S.notify, fatalError = S.fatalError and true or false, scan = S.scan, nextScan = math.max(0, math.ceil(S.nextScan - monotime())),
        money = moneyKnown and money or 0, moneyKnown = moneyKnown,
        spent = DB.spent, buyCount = DB.buyCount, items = rows, itemTotal = #DB.config.rules, itemOffset = offset,
        stateComplete = full or #rows == #DB.config.rules, statePage = not full and S.statePage and S.statePage() or nil, events = arr(S.events), unknown = DB.unknown and true or false,
        reservedSpent = 0, reservedBuyCount = 0, recovery = recoveryReceipt(),
        runId = DB.run and DB.run.id or "", runSpent = runSpent(),
        runActive = DB.run and DB.run.runningIntent ~= false or false, runStartRequest = DB.run and DB.run.startRequest or "",
        runPaused = DB.run and DB.run.runPaused == true or false,
        cycleId = DB.scanCycle and DB.scanCycle.id or 0, nextScanAt = DB.scanCycle and DB.scanCycle.nextDue or 0,
        scanInterval = DB.scanCycle and DB.scanCycle.delay or 0,
        runBuyCount = DB.run and math.max(0, DB.buyCount - (tonumber(DB.run.buyCountBase) or 0)) or 0,
        actionId = S.pending and S.pending.actionId or "", transaction = DB.transaction ~= nil, lastResult = S.lastResult,
        intent = intent, auctionMarket = Market.snapshot(),
        lastPost = S.lastPost or {}, pendingTx = pendingTransaction(), reconciledSell = reconciledSell(),
        unconfirmedSell = unconfirmedSell(),
        receipts = receipts, receiptEvicted = DB.receiptEvicted or 0, failedAttempts = failures, failureEvicted = DB.failureEvicted or 0, owned = owned,
        ownedComplete = S.ownedComplete and #S.owned <= 1000 and true or false,
        mail = Mail and Mail.snapshot(arr) or nil,
        merchant = Merchant and Merchant.snapshot(arr) or nil,
        reentry = Reentry and Reentry.snapshot() or nil,
        guardian = Guardian and Guardian.snapshot(DB, arr, validRun(DB.run), not full and selected or nil, S.items) or nil,
        guardianRestore = Guardian and Guardian.receipt() or nil,
        inventory = inventory, inventoryRefresh = S.inventoryRefresh or "",
        execution = S.executionSnapshot(not full and selected or nil), anomalies = anomalies, anomalyCount = #(DB.anomalies or {}),
        anomalyOffset = anomalyOffset, anomalyNextOffset = anomalyOffset + #anomalies,
        anomalyHasMore = anomalyOffset + #anomalies < #(DB.anomalies or {}),
        anomalyResolution = DB.anomalyResolution or {},
        telemetry = {
            mailVersion = Mail and 1 or 0, mailMoneyVersion = Mail and 1 or 0, mailDepositVersion = Mail and 1 or 0,
            autoPickupVersion = 1, autoMailMoneyVersion = Mail and Reentry and 1 or 0,
            moneyHoldReady = S.moneyHold ~= nil and S.moneyHold == S.ack,
            mailBusy = Mail and Mail.busy() or false, mailOpen = Mail and Mail.is_open() or false,
            merchantVersion = Merchant and 1 or 0, merchantBusy = Merchant and Merchant.busy() or false,
            reentryVersion = Reentry and 1 or 0,
            guardianRestoreVersion = Guardian and 2 or 0,
            challenge = S.challenge, publishedAt = S.publishedAt or GetTimePreciseSec(), frameSeq = S.seq,
            transportGeneration = S.transportGeneration, receiverReady = S.receiverReady,
            receiverNonce = S.receiverNonce, receiverOpenedAt = S.receiverOpenedAt,
            receiverRemaining = math.max(0, S.receiverDeadline - monotime()),
            uiBusy = S.uiBusy == true, manualBusy = false, marketBusy = Market.busy(), marketScopeDiag = Market.scopeDiagnostic(), reject = S.receiverReject, keys = S.keys, bindings = S.bindings, uiVersion = UI_VERSION,
            ruleTransportVersion = 1, itemPageVersion = 1, executionCycleVersion = 2,
            serialTradeVersion = 1, deltaConfirmVersion = 1, exceptionOrderVersion = 1, stopDrainVersion = 1, rulesVersion = #DB.config.rules > 30 and 5 or 4, hotConfigVersion = 0, randomIntervalVersion = 1, itemIntervalVersion = 1, recoveryVersion = 1, fairSchedulingVersion = 1, tradeSafetyVersion = 1, auctionDurationVersion = 1, buyStagesVersion = 1, sellContinueVersion = 1, manualRecoveryVersion = 1, stopVersion = 1, stopKeyVersion = 1, pauseResumeVersion = 1, universalPauseVersion = 1, autonomousRecoveryVersion = 1, marketVersion = 1, focusCheckSupported = type(GetCurrentKeyBoardFocus) == "function",
            bootstrapNonce = S.bootstrapNonce, bootstrapActive = S.bootstrapActive,
            bootstrapBits = #S.bootstrapBuffer, bootstrapRemaining = math.max(0, S.bootstrapDeadline - monotime()),
            stopBootstrapBits = #S.stopBootstrapBuffer, lastBootstrapBits = S.lastBootstrapBits,
            lastStopBits = S.lastStopBits, receiverKeyUpInstalled = S.receiverKeyUpInstalled == true,
            bootstrapCommitLocked = S.bootstrapCommitLocked and S.bootstrapCommitLocked() or false,
            commitKeyUps = {receiver = S.commitReceiverUps, focus = S.commitFocusUps, binding = S.commitBindingUps},
            commitCloseReleases = S.commitCloseReleases,
            modifierDown = {shift = S.probe(IsShiftKeyDown) == true, control = S.probe(IsControlKeyDown) == true,
                alt = S.probe(IsAltKeyDown) == true},
            anchor = { format = "WAA2_ANCHOR_4", tableAddress = telemetryAnchorAddress, beginMarker = telemetryAnchor[1], endMarker = telemetryAnchor[4], slots = 4 },
        },
    }
end
local function adler32(text)
    local a, b = 1, 0
    local byte = string.byte
    -- Bound each block's sums before reduction, including all-255 byte input.
    for offset = 1, #text, 5552 do
        local index, last = offset, math.min(offset + 5551, #text)
        -- Read eight bytes per Lua API call while retaining the exact rolling sums.
        while index + 7 <= last do
            local x1, x2, x3, x4, x5, x6, x7, x8 = byte(text, index, index + 7)
            a = a + x1; b = b + a
            a = a + x2; b = b + a
            a = a + x3; b = b + a
            a = a + x4; b = b + a
            a = a + x5; b = b + a
            a = a + x6; b = b + a
            a = a + x7; b = b + a
            a = a + x8; b = b + a
            index = index + 8
        end
        for tail = index, last do
            a = a + byte(text, tail)
            b = b + a
        end
        a, b = a % 65521, b % 65521
    end
    return string.format("%04x%04x", b, a)
end
publishTelemetry = function()
    if not DB then return end
    S.seq, S.publishedAt = S.seq + 1, GetTimePreciseSec()
    local value = snapshot()
    local payload = json(value)
    if #payload > 900000 and value.inventory then
        value.inventory, value.inventoryDeferred = nil, true
        payload = json(value)
    end
    if #payload > 900000 then value.events = arr(); payload = json(value) end
    while #payload > 900000 and #value.anomalies > 1 do
        local keep = math.max(1, math.floor(#value.anomalies / 2))
        while #value.anomalies > keep do table.remove(value.anomalies) end
        value.anomalyNextOffset = value.anomalyOffset + #value.anomalies
        value.anomalyHasMore = true
        payload = json(value)
    end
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
local function expireApiWait(now)
    local limit = S.send and 120 or 60
    if DB.transaction or not S.apiWaitStarted or now - S.apiWaitStarted < limit then return false end
    if S.running and S.scanIndex == 0 and S.scanRules and S.scanRules[1] then
        S.scanIndex, S.currentItem = 1, S.scanRules[1].itemId
    end
    local id = S.currentItem or 0
    local message = "游戏接口持续未就绪（" .. limit .. "秒），本次未发送请求已取消。"
    skipAttempt(message, false)
    event("error", id, 0, 0, message)
    if not S.running then S.phase, S.error = "error", message end
    return true
end
local function canSend()
    -- Readiness does not expose quota exhaustion, its cause, or a cooldown.
    local ready = type(AH.IsThrottledMessageSystemReady) ~= "function"
        or S.probe(AH.IsThrottledMessageSystemReady) == true
    if not ready then
        local now = monotime()
        S.apiWaitStarted = S.apiWaitStarted or now
        if expireApiWait(now) then return false end
        S.apiWaiting = true
        S.phase = "waiting_api"
        S.notify = S.send and not DB.transaction and now - S.apiWaitStarted >= 60
            and "游戏接口等待较久，仍在核对就绪状态，保留当前物品和已有行情。"
            or "接口暂未就绪，等待就绪后继续；未发送新请求。"
        return false
    end
    if S.apiWaiting then
        S.apiWaiting, S.apiWaitStarted = false, nil
        S.phase = S.pending and "ready" or (S.send or S.scanActive) and "scanning" or S.intervalUntil and "interval" or "idle"
        S.notify = "接口已就绪，继续处理。"
    end
    return true
end
local function quoteActive()
    local remaining = AH.GetQuoteDurationRemaining()
    return type(remaining) == "number" and remaining > 0 and remaining < math.huge
end
local function abandonRead(message)
    if DB.transaction or DB.unknown then return false end
    S.readTiming = nil
    S.apiWaiting, S.apiWaitStarted = false, nil
    local actionId = S.pending and S.pending.actionId or S.op and S.op.kind == "quote" and S.op.intent.actionId
    clearPending()
    if actionId then
        S.cancelledReadActionId = actionId
        S.lastResult = { actionId = actionId, status = "not_sent" }
    end
    S.op, S.send, S.scanActive, S.ownedComplete = nil, nil, false, false
    for _, rule in ipairs(DB.config.rules) do invalidateMarket(item(rule.itemId), not rule.enabled) end
    S.error, S.phase, S.notify = "", "idle", message
    return true
end
local function recoverRead(message)
    if DB.transaction then return false end
    skipAttempt(message, false)
    return true
end
local function expireReadQueue(now)
    local send = S.send
    if not send then return false end
    if send.extra.cancelDeadline and now >= send.extra.cancelDeadline then
        skipAttempt("等待新挂单列表超时，未撤单。", false)
        return true
    end
    local submitted = DB.transaction ~= nil
    if S.apiWaiting and not submitted then return false end
    if now <= send.untilTime then return false end
    local message = submitted and "已提交操作的接口确认等待超时。" or "只读请求排队等待超时。"
    skipAttempt(message, submitted)
    if not submitted and not S.running and not S.stopMode then S.phase, S.error = "error", message end
    return true
end
local wakeRead
local function dispatchRead(send)
    local tx = DB.transaction
    if send.transaction ~= tx or not S.ah or S.op or not Market.allowsAssistantWork(true) then return end
    if tx then
        if tx.kind ~= "cancel" or send.kind ~= "owned" or send.extra.purpose ~= "verify" then return end
    elseif S.automationStopped or S.stopMode or DB.unknown or S.pending or S.verify
        or S.intervalUntil and send.extra.purpose ~= "cancelnew" then return end
    local now = monotime()
    if expireReadQueue(now) then return end
    if not canSend() then
        send.readyAt = nil
        if S.send == send and not send.checkScheduled then
            -- A lost READY event must not strand a live request. Recheck the same queue entry.
            send.checkScheduled = true
            local session = S.session
            C_Timer.After(2, function()
                send.checkScheduled = nil
                if S.send == send and S.session == session then wakeRead() end
            end)
        end
        return
    end
    S.send = nil
    S.op = send.extra
    S.op.kind, S.op.deadline = send.kind, S.op.cancelDeadline or now + 10
    S.op.readTiming, S.op.queuedAt, S.op.readyAt = send.readTiming, send.queuedAt, send.readyAt
    local ok = pcall(send.fn)
    if not ok then skipAttempt("只读接口调用失败。", tx ~= nil) end
end
wakeRead = function()
    local send = S.send
    if not send or S.readWake == send then return end
    S.readWake = send
    local session = S.session
    -- Ready and result events can fire inside the native call. Dispatch on the next frame.
    C_Timer.After(0, function()
        if S.readWake ~= send then return end
        S.readWake = nil
        if S.session ~= session or S.send ~= send then return end
        guarded(dispatchRead, send)
    end)
end
function S.recordReadCall(kind)
    local op, timing = S.op, S.readTiming
    if not timing or not op or op.readTiming ~= timing then return end
    local now = monotime()
    op.sentAt = now
    timing[kind] = (timing[kind] or 0) + 1
    timing.queue = timing.queue + now - op.queuedAt
    if op.readyAt then
        timing.wakes = timing.wakes + 1
        timing.wake = timing.wake + now - op.readyAt
    end
end
function S.recordReadReply()
    local op, timing = S.op, S.readTiming
    if not timing or not op or op.readTiming ~= timing or not op.sentAt then return end
    timing.reply = timing.reply + monotime() - op.sentAt
    op.sentAt = nil
end
local function readRequest(kind, send, extra)
    local tx = DB.transaction
    if not Market.allowsAssistantWork(tx) then return end
    if S.automationStopped and not tx then return end
    local cancelVerification = tx and tx.kind == "cancel" and kind == "owned" and extra and extra.purpose == "verify"
    if not S.ah and not cancelVerification then S.phase, S.notify = "wait", "请打开拍卖行。"; return end
    S.readResume = false
    local now = monotime()
    S.send = { kind = kind, fn = send, extra = extra or {}, untilTime = now + 15, transaction = tx,
        readTiming = S.readTiming, queuedAt = S.readTiming and now or nil }
    S.phase = S.ah and "scanning" or "wait"
    if S.ah then wakeRead() end
end
finishStop = function()
    if DB.transaction then S.draining, S.phase = true, "wait"; return end
    S.draining = false
    S.op, S.send, S.scanActive, S.verify, S.pending, S.intervalUntil = nil, nil, false, nil, nil, nil
    if S.stopMode == "stop" then
        S.currentItem, S.scanRules, S.scanIndex, S.itemBought, S.itemSold = nil, nil, 0, nil, nil
        if DB.run then DB.run.cursorItemId = nil end
    end
    S.phase = "idle"
    S.notify = S.stopMode == "pause" and "已暂停；继续时从当前物品重新核实。" or "已结束；下次开始从首条规则处理。"
end
serialFinish = function()
    if S.stopMode then finishStop(); return end
    S.scanActive, S.op, S.send, S.verify, S.metadataRequest = false, nil, nil, nil, nil
    if not S.running then S.phase = "idle"; return end
    local low, high = DB.config.item_interval_min or 1, DB.config.item_interval_max or 3
    local delay = low == high and low or math.random(low, high)
    S.intervalUntil = monotime() + delay
    S.phase, S.notify = "interval", "本物品处理结束，等待" .. delay .. "秒后处理下一物品。"
end
local function finishCompletedItem(id)
    if not S.running or S.currentItem ~= id or not (S.itemBought or S.itemSold or S.intervalUntil) then return false end
    S.marketRecheck = nil
    if S.intervalUntil then
        S.scanActive, S.phase = false, "interval"
    else
        serialFinish()
    end
    return true
end
function S.sellDebit(tx, delta)
    if tx.depositAmbiguous or delta == nil then return nil end
    local expected = tx.depositCopper
    if not whole(expected, 0, 9007199254740991) then return nil end
    -- The actual charge may differ from the quote. A debit above both the
    -- quote and the entire listing, or a reversal, breaks wallet attribution.
    if delta < 0 or delta > expected and (expected == 0 or not whole(tx.price, 1, 1000000000000)
        or not whole(tx.qty, 1, 10000) or delta > tx.price * tx.qty) then
        tx.depositAmbiguous = true
        return nil
    end
    return delta
end
function S.invalidateDepositObservations()
    for _, old in ipairs(type(DB.pendingDepositObservations) == "table" and DB.pendingDepositObservations or {}) do
        old.depositAmbiguous = true
    end
end
function S.observePendingDeposits()
    local pending = DB.pendingDepositObservations
    if type(pending) ~= "table" or not Mail then return end
    local money, now, eligible = S.probe(GetMoney), epoch(), nil
    if not whole(money, 0, 9007199254740991) then return end
    for _, tx in ipairs(pending) do
        if type(tx) == "table" and not tx.depositAmbiguous and tx.sourceSession == S.session
            and whole(tx.depositObserveUntil, now, 9007199254740991) then
            if eligible then eligible.depositAmbiguous, tx.depositAmbiguous = true, true
            else eligible = tx end
        end
    end
    if not eligible or eligible.depositAmbiguous then return end
    local tx = eligible
    if not whole(tx.depositMoneyBefore, 0, 9007199254740991) then return end
    local actual = S.sellDebit(tx, tx.depositMoneyBefore - money)
    if not whole(actual, 1, 9007199254740991) then return end
    tx.depositCopper, tx.depositActualCopper, tx.depositPaid, tx.depositStatus = actual, actual, true, "confirmed"
    Mail.record_deposit(tx, true, S.session, tx.at)
    if tx.depositStatus == "confirmed" then
        for _, receipt in ipairs(DB.receipts or {}) do
            if receipt.sourceSession == tx.sourceSession and receipt.actionId == tx.actionId then
                receipt.depositCopper, receipt.depositActualCopper, receipt.depositStatus = actual, actual, "confirmed"
            end
        end
        for index, value in ipairs(pending) do if value == tx then table.remove(pending, index); break end end
    end
end
function S.recordSellDeposit(tx)
    if tx.depositStatus == "confirmed" and whole(tx.depositActualCopper, 0, 9007199254740991) then
        tx.depositExpectedCopper = tx.depositExpectedCopper or tx.depositCopper
        tx.depositCopper, tx.depositPaid = tx.depositActualCopper, true
    end
    Mail.record_deposit(tx, not tx.depositAmbiguous, S.session, tx.at or epoch())
    if tx.depositStatus == "confirmed" or tx.depositAmbiguous then return end
    if DB.pendingDepositObservations == nil then DB.pendingDepositObservations = {} end
    if type(DB.pendingDepositObservations) ~= "table" then error("押金待观察记录损坏，原记录保留。") end
    for _, old in ipairs(DB.pendingDepositObservations) do
        if old.sourceSession == tx.sourceSession and old.actionId == tx.actionId then return end
    end
    DB.pendingDepositObservations[#DB.pendingDepositObservations + 1] = {
        kind="sell", sourceSession=tx.sourceSession, actionId=tx.actionId, itemId=tx.itemId, qty=tx.qty,
        at=tx.at or epoch(), price=tx.price, depositCopper=tx.depositCopper, depositMoneyBefore=tx.depositMoneyBefore,
        depositObserveUntil=epoch()+10, depositStatus="unknown"}
    if #DB.pendingDepositObservations > 128 then table.remove(DB.pendingDepositObservations, 1) end
end
S.accountTransaction = function(tx, manual)
    DB.confirmedActions = DB.confirmedActions or {}
    local identity = (tx.sourceSession or S.session) .. ":" .. tostring(tx.actionId)
    if DB.confirmedActions[identity] then return false end
    for _, receipt in ipairs(DB.receipts or {}) do
        if receipt.sourceSession == tx.sourceSession and receipt.actionId == tx.actionId then
            DB.confirmedActions[identity] = true
            return false
        end
    end
    if manual and tx.kind == "sell" and not whole(tx.createdAuctionId, 1, 9007199254740991) then
        DB.ambiguousSellItems = DB.ambiguousSellItems or {}
        DB.ambiguousSellItems[tostring(tx.itemId)] = true
    end
    if tx.kind == "sell" and Mail then S.recordSellDeposit(tx) end
    local counts = counter(tx.itemId)
    if tx.kind == "buy" then
        counts.bought = counts.bought + tx.qty
        DB.spent, DB.buyCount = DB.spent + tx.total, DB.buyCount + tx.qty
        if manual and DB.run and tx.runId ~= DB.run.id then
            DB.run.spentBase, DB.run.buyCountBase = DB.run.spentBase + tx.total, DB.run.buyCountBase + tx.qty
            local key = tostring(tx.itemId)
            DB.run.boughtBase[key] = (DB.run.boughtBase[key] or 0) + tx.qty
        end
    elseif tx.kind == "sell" then counts.sold = counts.sold + tx.qty
    elseif tx.kind == "cancel" and tx.cancelNew and S.lastPost then S.lastPost.cancelled = true end
    DB.receipts = DB.receipts or {}
    local receipt = receiptValue(tx)
    receipt.at = epoch()
    receipt.auctionId = tx.kind == "sell" and (tx.receiptAuctionId or 0) or (tx.auctionId or 0)
    DB.receipts[#DB.receipts + 1] = receipt
    if #DB.receipts > 1000 then table.remove(DB.receipts, 1); DB.receiptEvicted = (DB.receiptEvicted or 0) + 1 end
    DB.confirmedActions[identity] = true
    return true
end
local function successTransaction(message)
    local tx = DB.transaction
    if not tx then return end
    S.accountTransaction(tx)
    event(tx.kind .. "_confirmed", tx.itemId, tx.qty, tx.price or 0, message)
    resultFor(tx.actionId, "confirmed")
    DB.transaction, DB.unknown, S.op, S.pending, S.verify, S.send = nil, nil, nil, nil, nil, nil
    S.error, S.notify = "", message
    if tx.kind == "buy" then
        S.itemBought = true
        if S.inventory then
            S.inventory.deliveries = S.inventory.deliveries or {}
            S.inventory.deliveries[tx.itemId] = monotime()
        end
        if DB.run then DB.run.cursorBought = true end
    elseif tx.kind == "sell" then
        S.itemSold = true
        if DB.run then DB.run.cursorSold = true end
    end
    if S.stopMode then finishStop(); return end
    serialFinish()
end
function S.cancelIdentitySafe(id)
    if DB.ambiguousSellItems and DB.ambiguousSellItems[tostring(id)] then return false end
    for _, value in ipairs(DB.anomalies or {}) do
        local tx = value.transaction or value
        if value.kind == "sell" and value.itemId == id and not whole(tx.createdAuctionId, 1, 9007199254740991) then return false end
    end
    return true
end
confirmDelta = function()
    local tx = DB.transaction
    if not tx or tx.kind ~= "buy" and tx.kind ~= "sell" then return false end
    local money = S.probe(GetMoney)
    local walletKnown = whole(money, 0, 9007199254740991) and whole(tx.moneyBefore, 0, 9007199254740991)
    if tx.kind == "buy" then
        if not walletKnown then return false end
        if tx.sourceSession ~= S.session then return false end
        if tx.moneyBefore - money ~= tx.total then return false end
        successTransaction("已按实际钱包扣款确认买入。")
    else
        local bag = S.probe(function() return bagItems(tx.itemId, false) end)
        local actual = S.sellDebit(tx, tx.sourceSession == S.session and walletKnown and tx.moneyBefore - money or nil)
        if whole(actual, 1, 9007199254740991) then
            tx.moneyDeltaConfirmed, tx.depositPaid = true, true
            tx.depositActualCopper, tx.depositStatus = actual, "confirmed"
        end
        if whole(bag, 0, 9007199254740991) and whole(tx.bagBefore, tx.qty, 9007199254740991)
            and tx.bagBefore - bag == tx.qty then tx.bagDeltaConfirmed = true end
        if not tx.bagDeltaConfirmed and not tx.moneyDeltaConfirmed then return false end
        if tx.bagDeltaConfirmed and tx.depositCopper == 0 and actual == 0 then
            tx.depositActualCopper, tx.depositStatus, tx.depositPaid = 0, "confirmed", true
        elseif not tx.moneyDeltaConfirmed then
            tx.depositPaid, tx.depositStatus, tx.depositActualCopper = false, "unknown", nil
        end
        if tx.createdAuctionId and S.cancelIdentitySafe(tx.itemId) and not DB.unconfirmedSellIdOverflow
            and not (DB.unconfirmedSellAuctionIds and DB.unconfirmedSellAuctionIds[tostring(tx.createdAuctionId)])
            and not (tx.baseline and tx.baseline[tostring(tx.createdAuctionId)]) then
            tx.receiptAuctionId = tx.createdAuctionId
            S.lastPost = {session=S.session, actionId=tx.actionId, safe=true, cancelled=false, sold=false,
                auctions=arr({{auctionId=tx.createdAuctionId,itemId=tx.itemId,quantity=tx.qty,unitPrice=tx.price}})}
            S.lastPostBaseline = tx.baseline
        end
        successTransaction("已按实际押金扣款或背包扣量确认上架。")
    end
    return true
end
requestOwned = function(purpose, auctionId, check)
    if not Market.allowsAssistantWork(DB.transaction) then return end
    S.ownedComplete = false
    readRequest("owned", function()
        S.recordReadCall("owned")
        AH.QueryOwnedAuctions({ { sortOrder = Enum.AuctionHouseSortOrder.Name, reverseSort = false } })
    end, check or { purpose = purpose, auctionId = auctionId })
end
local function beginSellVerification(recheck)
    S.verify = { transaction = DB.transaction, deadline = monotime() + 8, recheck = recheck == true }
    requestOwned("verify")
end
local function retrySellVerification()
    local verify = S.verify
    if not verify or verify.transaction ~= DB.transaction then
        fail("发布核验身份异常，已停止。", true)
        return
    end
    if monotime() >= verify.deadline then recordUnconfirmedSell("上架结果未在核验窗口内确认"); return end
    S.phase, S.notify = "wait", "挂单列表不能代替实际变化，等待钱包与背包确认；不会再次发布。"
end
local function finishSellVerification()
    return confirmDelta()
end

local function refreshOwnedCache(skipBagUpdate)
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
    local remaining = 0
    for id in pairs(affected) do
        local it = S.items[id]
        if it then
            it.ownedRevision = (it.ownedRevision or 0) + 1
            remaining = remaining + 1
        end
    end
    if remaining > 0 then
        -- Match the first rule for each changed item in one pass.
        for _, rule in ipairs(DB.config.rules) do
            local id = rule.itemId
            if affected[id] and S.items[id] then
                if rule.enabled then S.refreshNeeded[id] = true end
                affected[id] = nil
                remaining = remaining - 1
                if remaining == 0 then break end
            end
        end
    end
    if not skipBagUpdate then updateBags() end
    return true, changed
end
S.refreshOwnedCache = refreshOwnedCache
local function newPostRow(auctionId)
    local post = S.lastPost
    if not post or post.session ~= S.session or not post.safe or post.cancelled or post.sold or #post.auctions ~= 1 then return nil end
    local expected = post.auctions[1]
    if not S.cancelIdentitySafe(expected.itemId) then return nil end
    if expected.auctionId ~= auctionId or not S.lastPostBaseline or S.lastPostBaseline[tostring(auctionId)] ~= nil then return nil end
    local row = S.ownedByID[auctionId]
    if not row or row.status ~= 0 or row.itemId ~= expected.itemId or row.quantity < 1 or row.quantity > expected.quantity or row.unitPrice ~= expected.unitPrice then return nil end
    return row, expected
end
finishOwned = function()
    local op = S.op
    if not op or not refreshOwnedCache() then return end
    S.recordReadReply()
    if op.cancelRequest then
        if op.cancelPost ~= S.lastPost or op.cancelRequest ~= S.ack or not S.running or monotime() >= op.cancelDeadline then
            skipAttempt("撤单请求已变化或超时，未撤单。", false)
            return
        end
        -- The creation receipt can precede the first owned list. Give a missing ID one
        -- more read, never a second CANCELNEW or a replacement listing at the same price.
        if not S.ownedByID[op.auctionId] and not op.rechecked then
            op.recheckAt = op.recheckAt or monotime() + 2
            S.notify = "新挂单尚未出现在列表中，等待再次核对原编号。"
            return
        end
    end
    local row = op.purpose == "cancelnew" and newPostRow(op.auctionId)
    if op.purpose == "cancelnew" and not row then
        skipAttempt("新挂单编号、数量、价格或在售状态未核实，未撤单。", false)
        return
    end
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
                archiveFailure(tx, "target_sold", "撤单目标已售出，撤单未确认。")
                S.phase, S.error, S.notify = "idle", "", "撤单目标已售出，本次跳过，原规则继续。"
                if S.running then planAction() end
            elseif not remaining or remaining.status ~= 0 then successTransaction("已核实下架目标消失。")
            else skipAttempt("下架结果未核实", true) end
        elseif tx.kind == "sell" then
            if not finishSellVerification() then retrySellVerification() end
        end
    elseif op.purpose == "cancelnew" then
        setPending({ kind = "cancel", cancelNew = true, itemId = row.itemId, auctionId = row.auctionId, qty = row.quantity, price = row.unitPrice, generation = S.generation, validatedAt = monotime(), postActionId = S.lastPost.actionId })
        S.phase, S.notify = "ready", "本次新挂单已核实；等待ARM和真实按键，仅撤此新ID。"
    elseif op.purpose == "replan" then
        if S.running and #DB.config.rules > 0 then planAction() else S.phase = "idle" end
    elseif S.scanActive and op.purpose == "target" then
        S.queueItemSearch(S.currentItem)
    elseif S.scanActive then nextItem()
    else S.phase = "idle" end
end
itemMetadata = function(id)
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
S.queueItemSearch = function(id)
    local it, key = itemMetadata(id), AH.MakeItemKey(id, 0, 0, 0)
    if type(AH.GetItemKeyInfo) == "function" then
        local ok, info = pcall(AH.GetItemKeyInfo, key)
        if not ok or type(info) ~= "table" then
            local pending = S.metadataRequest
            if not pending or pending.id ~= id then S.metadataRequest = {id=id, deadline=monotime()+5} end
            S.phase, S.notify = "scanning", "等待当前物品基础资料加载。"
            return
        end
    end
    S.metadataRequest = nil
    readRequest("search", function()
        local age = S.ownedAt and epoch() - S.ownedAt
        if not S.ownedComplete or not age or age < 0 or age > 15 then
            S.op = nil
            requestOwned("target")
            return
        end
        -- Bind the first page at dispatch. Owned listings can change while waiting for the API.
        S.op.ownedRevision = it.ownedRevision or 0
        S.recordReadCall("search")
        if it.kind == "item" then AH.SendSellSearchQuery(key, {}, true)
        else AH.SendSearchQuery(key, {}, true) end
    end, {id=id,key=key,pages=0,resultKind=it.kind == "item" and "item" or "commodity"})
end
function S.deferPickup(rule)
    if DB.config.autoPickup ~= true or not S.running or not S.ah or not rule.enabled or rule.sellEnabled ~= true
        or not S.inventory or not S.inventory.mailCount or DB.unknown or DB.transaction or Market.active() then return false end
    local id = rule.itemId
    local quantity = S.inventory.mailCount(id) or 0
    if (quantity <= 0 and not S.deliveryPending(id)) or S.probe(function() return bagItems(id, false, true) end) ~= 0 then
        S.pickupRetry[id] = nil
        return false
    end
    local now, retry = monotime(), S.pickupRetry[id]
    if retry and retry.quantity == quantity then
        -- A mailbox trip can take longer than the cooldown. Count from the resumed check.
        retry.retryAt = retry.retryAt or now + 60
        if now < retry.retryAt then return false end
    end
    item(id).bag, S.pickupRetry[id] = 0, nil
    S.pickupWait = {id=id, quantity=quantity, deadline=now+10}
    S.phase, S.notify = "idle", "背包无库存，等待桌面取件。"
    return true
end
function S.searchCurrent()
    local age = S.ownedAt and epoch() - S.ownedAt
    if S.ownedComplete and age and age >= 0 and age <= 15 then S.queueItemSearch(S.currentItem)
    else requestOwned("target") end
end
nextItem = function()
    if Market.busy() or S.automationStopped or S.stopMode or S.pickupWait or not S.scanActive then return end
    if type(S.scanRules) ~= "table" or not whole(S.scanIndex, 0, #S.scanRules) then
        S.scanActive = false
        startScan()
        return
    end
    S.scanIndex = S.scanIndex + 1
    local rule = S.scanRules[S.scanIndex]
    if not rule then completeScan(); return end
    local same = DB.run and DB.run.cursorItemId == rule.itemId
    S.currentItem = rule.itemId
    S.itemBought, S.itemSold = same and DB.run.cursorBought == true or false, same and DB.run.cursorSold == true or false
    if DB.run and S.running then
        DB.run.cursorItemId, DB.run.cursorBought, DB.run.cursorSold = rule.itemId, S.itemBought, S.itemSold
    end
    if finishCompletedItem(rule.itemId) or S.deferPickup(rule) then return end
    S.searchCurrent()
end
startScan = function(advanceCycle)
    if Market.busy() or not DB or S.automationStopped or S.stopMode or DB.unknown or DB.transaction then return end
    if S.op or S.send or S.pickupWait then return end
    if not S.ah then S.phase, S.notify = "wait", "请打开拍卖行。"; return end
    S.marketRecheck = nil
    ensureScanCycle(advanceCycle == true)
    clearPending()
    S.error, S.scanActive, S.scanIndex, S.intervalUntil = "", true, 0, nil
    S.scanRules = {}
    local cursor = S.running and DB.run and DB.run.cursorItemId
    local first = 1
    for index, rule in ipairs(DB.config.rules) do if rule.itemId == cursor then first = index; break end end
    for index = first, #DB.config.rules do
        local rule = DB.config.rules[index]
        if rule.enabled then S.scanRules[#S.scanRules + 1] = rule end
    end
    S.scanGeneration = S.generation
    if #S.scanRules == 0 then completeScan(); return end
    S.notify = "正在读取自有挂单，随后逐物品查价并执行策略。"
    requestOwned("scan")
end
startTargetScan = function(id)
    if Market.busy() or S.automationStopped or S.stopMode or S.op or S.send or DB.transaction or DB.unknown then return end
    local rule = ruleByID(id)
    if not rule or not rule.enabled then serialFinish(); return end
    S.marketRecheck = nil
    if finishCompletedItem(id) then return end
    clearPending()
    S.currentItem, S.scanActive = id, true
    S.scanGeneration = S.generation
    S.notify = "正在重新核实当前物品 " .. item(id).name .. "。"
    requestOwned("target")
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
                level = { price = price, quantity = 0, own = 0, rowCount = 0, sellers = 0, sellersKnown = false, sellersLowerBound = 0 }
                byPrice[price], levels[#levels + 1] = level, level
            end
            local sellers = row.totalNumberOfOwners
            local sellersKnown = whole(sellers, 1, quantity)
            if sellersKnown then level.sellersLowerBound = math.max(level.sellersLowerBound, sellers) end
            level.rowCount = level.rowCount + 1
            level.quantity, level.own = level.quantity + quantity, level.own + own
            available = available + quantity - own
            if level.rowCount == 1 then
                -- A single row's official seller count is exact even when names are truncated.
                level.sellers, level.sellersKnown, level.firstOwnerRow = sellersKnown and sellers or 0, sellersKnown, row
            else
                local first = level.firstOwnerRow
                local ownerRow, rowSellers, rowSellersKnown = row, sellers, sellersKnown
                if first then
                    level.ownerSet, level.ownersComplete, level.firstOwnerRow = {}, true, nil
                    ownerRow, rowSellers = first, first.totalNumberOfOwners
                    rowSellersKnown = whole(rowSellers, 1, first.quantity)
                end
                repeat
                    local ownerSet, ownerCount = {}, 0
                    local completeOwners = rowSellersKnown and type(ownerRow.owners) == "table"
                    if completeOwners then
                        for _, owner in ipairs(ownerRow.owners) do
                            if type(owner) ~= "string" or owner == "" then completeOwners = false; break end
                            if not ownerSet[owner] then ownerSet[owner], ownerCount = true, ownerCount + 1 end
                        end
                        completeOwners = completeOwners and ownerCount == rowSellers and #ownerRow.owners == rowSellers
                    end
                    level.ownersComplete = level.ownersComplete and completeOwners
                    if completeOwners then for owner in pairs(ownerSet) do level.ownerSet[owner] = true end end
                    if not first then break end
                    first, ownerRow, rowSellers, rowSellersKnown = nil, row, sellers, sellersKnown
                until false
            end
        end
    end
    table.sort(levels, function(a, b) return a.price < b.price end)
    for _, level in ipairs(levels) do
        if level.rowCount > 1 then
            local ownerCount = 0
            for _ in pairs(level.ownerSet) do ownerCount = ownerCount + 1 end
            level.sellersLowerBound = math.max(level.sellersLowerBound, ownerCount)
            level.sellers, level.sellersKnown = 0, level.ownersComplete
            if level.sellersKnown then level.sellers = ownerCount end
        end
        -- Seller identities are only used transiently for same-price deduplication.
        level.ownerSet, level.ownersComplete, level.firstOwnerRow = nil, nil, nil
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
    local level = levels[1]
    if level then
        it.price, it.priceStatus, it.effectiveLevel = level.price, "valid", 1
        it.priceSellers, it.priceSellersLowerBound, it.priceQuantity, it.sellerCountKnown = level.sellers, level.sellersLowerBound or 0, level.quantity, level.sellersKnown
    else it.priceStatus = "unknown" end
end
local function readSearch(kind)
    local op = S.op
    if not op or op.kind ~= "search" or op.resultKind and op.resultKind ~= kind then return end
    local id, key = op.id, op.key
    if S.scanGeneration ~= S.generation then
        S.readTiming = nil
        S.op = nil
        if S.scanActive then completeScan() end
        return
    end
    if (op.ownedRevision or 0) ~= (item(id).ownedRevision or 0) then
        -- A query begun before an owned-listing change cannot restore current ranking or prices.
        S.refreshNeeded[id] = true
        recoverRead("查价期间自有挂单已变化，本次旧查询跳过。")
        return
    end
    local commodity = kind == "commodity"
    S.recordReadReply()
    local full = commodity and AH.HasFullCommoditySearchResults(id) or (not commodity and AH.HasFullItemSearchResults(key))
    if not full then
        if op.pages >= 100 then recoverRead("本物品查询分页超限，暂时跳过。") return end
        readRequest("search", function()
            S.recordReadCall("page")
            if commodity then AH.RequestMoreCommoditySearchResults(id) else AH.RequestMoreItemSearchResults(key) end
        end, { id = id, key = key, pages = op.pages + 1, ownedRevision = op.ownedRevision or 0, resultKind = kind })
        S.op = nil
        return
    end
    local it = itemMetadata(id)
    local rows, missing = {}, false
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
    if missing or malformed then recoverRead("本物品行情不完整，保留上次完整行情并跳过。") return end
    local rule = ruleByID(id)
    if rule and rule.enabled and S.scanGeneration == S.generation then
        invalidateMarket(it, false)
        it.kind, it.levels, it.available, it.complete = kind, levels, available, true
        it.marketRows, it.at, it.scanSeq = marketRows, epoch(), (it.scanSeq or 0) + 1
        applyMarket(rule, it, levels, false, count == 0, ownRowRank)
        S.refreshNeeded[id] = nil
    end
    event("scan", id, available, it.price, commodity and "商品完整行情" or "普通物品行情（交易未支持）")
    S.op = nil
    if S.running then S.scanActive = false; planAction() else nextItem() end
end

local function buyPlan(rule, it)
    if not rule.enabled or not rule.buyEnabled then return end
    local stage, index, remaining = currentBuyStage(rule)
    if not stage or stage.buyMax <= 0 or stage.buyBatch <= 0 then return end
    local qty, total = 0, 0
    local left = math.min(stage.buyBatch, remaining)
    local money = math.min(DB.config.budget - committedSpent(), GetMoney())
    if left <= 0 or money <= 0 then return end
    local level = it.levels[1]
    if level and level.price == it.price and level.price <= stage.buyMax then
        qty = math.min(left, math.max(0, level.quantity - level.own), math.floor(money / level.price))
        total = qty * level.price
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
        if target and target < reference then it.strategyState, it.strategyReason = "follow_lower", "卖一价格下降，按新价格跟挂一批"
        elseif target and target == reference then
            local sameAhead = 0
            for _, row in ipairs(it.marketRows) do
                if row.price == reference and row.own > 0 then break end
                if row.price == reference then sameAhead = sameAhead + row.quantity end
            end
            it.strategyState = sameAhead > 0 and "append_batch" or "wait_sellout"
            it.strategyReason = sameAhead > 0 and "同价有人排在前方，准备追加一批" or "本人位于卖一价前方，等待全部售完"
        else it.strategyState, it.strategyReason = "wait_sellout", "当前没有合适跟挂价，等待全部售完" end
    end
    if total >= rule.maxListed or (it.bag or 0) <= 0 or not sellPrice(rule, it) then
        it.strategyState = "limit"
        it.strategyReason = total >= rule.maxListed and "已达在售上限" or (it.bag or 0) <= 0 and "背包没有可售库存"
            or "卖一售价未确认或低于设置底价"
        return false
    end
    return it.strategyState ~= "wait_sellout"
end
planAction = function()
    if Market.busy() or S.marketRecheck or not S.running or S.stopMode or S.automationStopped or DB.unknown or DB.transaction or not S.ah then return end
    if S.op or S.send or S.scanActive or S.intervalUntil or S.pending then return end
    updateBags()
    local id = S.currentItem
    if not id then
        -- Normal entry always searches the current item before choosing an action.
        startScan(); return
    end
    if finishCompletedItem(id) then return end
    local rule, it = ruleByID(id), item(id)
    if not rule or not rule.enabled or not it.complete or it.kind ~= "commodity" then serialFinish(); return end
    if epoch() - it.at < 0 or epoch() - it.at > 15 or S.refreshNeeded[id] or not S.ownedAt or epoch() - S.ownedAt > 15 then startTargetScan(id); return end
    local candidate = not S.itemBought and buyPlan(rule, it) or nil
    if not candidate and not S.itemSold and strategyDecision(rule, it) and rule.sellEnabled and rule.sellBatch > 0 and rule.maxListed > it.owned then
        local price = sellPrice(rule, it)
        if price then
            local _, location, stack = bagItems(id, true)
            local qty = math.min(rule.sellBatch, rule.maxListed - it.owned, stack)
            if location and qty > 0 then candidate = {kind="sell",itemId=id,qty=qty,price=price,
                sellDuration=rule.sellDuration or DEFAULT_SELL_DURATION,generation=S.generation} end
        end
    end
    if candidate then setPending(candidate); S.phase, S.notify = "ready", "当前物品条件满足，等待绑定按键执行。"
    else serialFinish() end
end
completeScan = function()
    local hadRules = S.scanRules and #S.scanRules > 0
    S.scanActive, S.op, S.send = false, nil, nil
    S.scan = epoch()
    if S.running then
        if DB.run then DB.run.cursorItemId = nil end
        S.currentItem, S.scanRules, S.scanIndex = nil, nil, 0
        ensureScanCycle(false, true)
        -- The previous item's configured interval already elapsed before reaching here.
        if hadRules then startScan() else S.phase, S.nextScan = "idle", monotime() + 3 end
    else
        S.currentItem, S.phase, S.notify = nil, "idle", "只读查价完成；当前暂停。"
    end
    local timing = S.readTiming
    if timing then
        S.readTiming = nil
        event("read_timing", 0, 0, 0, string.format(
            "owned=%d search=%d pages=%d queue_ms=%.1f reply_ms=%.1f wakes=%d wake_ms=%.1f total_ms=%.1f completed_at=%.6f",
            timing.owned or 0, timing.search or 0, timing.page or 0, timing.queue * 1000, timing.reply * 1000,
            timing.wakes, timing.wake * 1000, (monotime() - timing.started) * 1000, GetTimePreciseSec()))
    end
end
local function markSubmitted(tx, call)
    S.observePendingDeposits()
    local cycle = tx.kind == "sell" and ensureScanCycle(false) or nil
    tx.actionId = S.pending.actionId
    tx.sourceSession, tx.runId = S.session, DB.run and DB.run.id or ""
    tx.moneyBefore, tx.bagBefore = GetMoney(), tx.kind == "cancel" and 0 or bagItems(tx.itemId, false)
    if not whole(tx.moneyBefore, 0, 9007199254740991) or not whole(tx.bagBefore, 0, 9007199254740991) then
        skipAttempt("交易前钱包或背包数量无效，未提交。", false); return
    end
    S.invalidateDepositObservations()
    if tx.kind == "sell" then tx.depositMoneyBefore = tx.moneyBefore end
    tx.confirmUntil = monotime() + 10
    DB.transaction = tx
    if tx.kind == "sell" then
        DB.strategyPostCycle = DB.strategyPostCycle or {}
        DB.strategyPostCycle[tostring(tx.itemId)] = cycle.id
        local evidence = DB.strategySales and DB.strategySales[tostring(tx.itemId)]
        if evidence then evidence.ready = false end
    end
    S.pending, S.armed, S.op, S.phase = nil, nil, { kind = tx.kind, deadline = monotime() + 10 }, "wait"
    event(tx.kind .. "_sent", tx.itemId, tx.qty, tx.price, "已提交，等待服务器确认。")
    local ok = pcall(call)
    if not ok then tx.serverError = "提交接口异常，等待实际变化确认" end
    if tx.kind == "sell" and Mail then Mail.observe_deposit(tx, S.session) end
    confirmDelta()
end
executeAction = function()
    if not S.marketAllowsAction() then return end
    local p = S.pending
    if not p or not S.running or S.stopMode or S.automationStopped or not S.ah or S.op or S.send or DB.unknown or DB.transaction then return end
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
    if not canSend() then
        if S.pending ~= p then return end
        cancelOwnQuote()
        resultFor(p.actionId, "not_sent")
        clearPending()
        S.apiResumeItem, S.apiResumeAuction = p.itemId, p.cancelNew and p.auctionId or nil
        return
    end
    if p.generation ~= S.generation then clearPending(); startScan(); return end
    local rule, it = ruleByID(p.itemId), item(p.itemId)
    local stage, remaining
    if not p.cancelNew then
        if not rule or not rule.enabled or it.kind ~= "commodity" or not it.complete then clearPending(); return end
        if S.refreshNeeded[p.itemId] or (p.ownedRevision or 0) ~= (it.ownedRevision or 0) then
            cancelOwnQuote(); clearPending(); startTargetScan(p.itemId); return
        end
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
        fresh.ownedRevision = p.ownedRevision
        S.pending, S.op, S.phase = nil, { kind = "quote", intent = fresh, deadline = monotime() + 10 }, "wait"
        event("quote_sent", fresh.itemId, fresh.qty, fresh.price, "已请求商品报价。")
        AH.StartCommoditiesPurchase(fresh.itemId, fresh.qty, fresh.price)
    elseif p.kind == "confirm" then
        if not quoteActive() or monotime() - p.quotedAt > 15 then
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
        local deposit = S.probe(function() return AH.CalculateCommodityDeposit(p.itemId, duration, qty) end)
        local depositMoneyBefore = S.probe(GetMoney)
        if not whole(deposit, 0, 9007199254740991) or not whole(depositMoneyBefore, 0, 9007199254740991)
            or deposit > depositMoneyBefore then skipAttempt("发布押金未知或金币不足，未发布。", false); return end
        local baseline = {}
        for _, row in ipairs(S.owned) do if row.itemId == p.itemId and row.status == 0 then baseline[tostring(row.auctionId)] = row.quantity end end
        markSubmitted({ kind = "sell", itemId = p.itemId, qty = qty, price = price, sellDuration = p.sellDuration,
            depositCopper = deposit, depositMoneyBefore = depositMoneyBefore, baseline = baseline, at = epoch() }, function()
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
    S.readTiming = nil
    if not preserveRun then S.pickupRetry = {}
    elseif S.pickupWait then S.pickupRetry[S.pickupWait.id] = S.pickupWait end
    S.pickupWait = nil
    if Reentry then Reentry.stop() end
    if Mail then Mail.stop("用户停止或暂停，剩余物品保留。") end
    if Merchant then Merchant.stop("stopped") end
    Market.cancel("用户停止或暂停，采集已取消。")
    S.running, S.automationStopped, S.nextScan = false, true, 0
    S.apiWaiting, S.apiWaitStarted, S.apiResumeItem, S.apiResumeAuction = false, nil, nil, nil
    if S.stopMode ~= "stop" then S.stopMode = preserveRun and "pause" or "stop" end
    cancelOwnQuote()
    if S.op and S.op.kind == "quote" then resultFor(S.op.intent.actionId, "not_sent") end
    clearPending()
    if DB.run then
        DB.run.runningIntent, DB.run.runPaused = preserveRun == true, preserveRun == true
        DB.run.pauseRemaining = nil
        if not preserveRun then DB.run.cursorItemId = nil end
    end
    S.scanActive, S.readResume, S.intervalUntil, S.metadataRequest = false, false, nil, nil
    S.closedActionId, S.cancelledReadActionId, S.armed = nil, nil, nil
    if DB.transaction then
        S.draining, S.phase, S.notify = true, "wait", "正在收尾已提交订单；确认或记录异常后停止。"
        confirmDelta()
    else
        S.op, S.send, S.verify = nil, nil, nil
        DB.unknown = nil
        finishStop()
    end
end
function S.reentryContext()
    return {ah=S.ah, paused=S.automationStopped and not S.running and DB.run and DB.run.runPaused == true,
        blocked=not not (S.fatalError or S.op or S.send or S.scanActive or S.pending
        or S.armed or S.verify or S.draining or DB.unknown or DB.transaction or Market.active()
        or Mail and Mail.busy() or Merchant and Merchant.busy())}
end
local function parseConfig(fields)
    if #fields ~= 6 and #fields ~= 7 and #fields ~= 9 and #fields ~= 10 then return nil, "CONFIG字段数量错误。" end
    if #fields == 10 and fields[10] ~= "0" and fields[10] ~= "1" then return nil, "自动取件开关无效。" end
    local interval, budget = integer(fields[4], 30, 86400), integer(fields[5], 0, 100000000)
    local intervalMax = interval
    if #fields >= 7 then intervalMax = integer(fields[7], 30, 86400) end
    if not interval or not budget or not intervalMax or intervalMax < interval then return nil, "扫描周期或预算不合法。" end
    local itemMin, itemMax = 1, 3
    if #fields >= 9 then
        itemMin, itemMax = integer(fields[8], 1, 86400), integer(fields[9], 1, 86400)
        if not itemMin or not itemMax or itemMax < itemMin then return nil, "逐物品间隔须为1至86400秒的整数，最长不能小于最短。" end
    end
    local raw, rules, seen = fields[6] == "" and {} or split(fields[6], ";"), {}, {}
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
    return { budget = budget, rules = rules, autoPickup = fields[10] == "1",
        item_interval_min = itemMin, item_interval_max = itemMax }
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
    S.lastPost, S.lastPostBaseline, S.running, S.scanActive = nil, nil, false, false
    S.readResume = false
    S.generation, S.ownedComplete, S.error, S.phase = S.generation + 1, false, "", "idle"
    S.refreshNeeded = {}
    for _, rule in ipairs(DB.config.rules) do invalidateMarket(item(rule.itemId), not rule.enabled) end
    S.notify = "已归档并解除异常；未知买入按本次失败处理，不占用额度，已确认计数保留。"
    return true
end
function S.unhex(value)
    if type(value) ~= "string" or #value % 2 ~= 0 or value:find("[^0-9a-f]") then return nil end
    return (value:gsub("..", function(pair) return string.char(tonumber(pair, 16)) end))
end
function S.bulkCommand(fields, wire)
    local request, action, transfer = fields[2], fields[3], fields[4]
    local function reject(message) S.error = message; return nil end
    if #wire > 8192 or not transfer or #transfer > 64 or not transfer:match("^[%w_-]+$") then
        return reject("分块传输包超过范围或编号无效。")
    end
    if S.bulkStage and monotime() > S.bulkStage.expires then S.bulkStage = nil end
    if action == "BULKBEGIN" then
        local positions = {CONFIG=6, RECOVER=22, GUARDIANRESTORE=23}
        local position, revision, header = positions[fields[5]], integer(fields[7], 0, 9007199254740991), S.unhex(fields[8])
        if #fields ~= 8 or not position or not revision or fields[6] ~= S.session or revision ~= S.generation
            or not header or header:find("[^ -~]") then return reject("分块传输会话、版本或字段无效。") end
        local values = split(header, "|")
        if values[1] ~= "WAA1" or values[3] ~= fields[5] or values[position] ~= ""
            or not values[2] or #values[2] > 64 or not values[2]:match("^[%w_-]+$") then
            return reject("分块传输目标命令无效。")
        end
        if S.running or S.draining then return reject("运行或收尾期间禁止准备规则或恢复数据。") end
        if S.bulkStage then return reject("已有未完成分块传输，请先取消或等待过期。") end
        S.bulkStage = {id=transfer, session=S.session, revision=revision, fields=values, position=position,
            chunks={}, sequence=0, expires=monotime()+60}
    elseif action == "BULKABORT" then
        if #fields ~= 4 then return reject("分块取消字段无效。") end
        if S.bulkStage and S.bulkStage.id == transfer then S.bulkStage = nil end
    else
        local stage = S.bulkStage
        if not stage or stage.id ~= transfer or stage.session ~= S.session or stage.revision ~= S.generation then
            return reject("分块传输已失效，原配置未变更。")
        end
        if action == "BULKPART" then
            local sequence, value = integer(fields[5], 1, 9007199254740991), S.unhex(fields[6])
            if #fields ~= 6 or not sequence or not value or value:find("[^ -~]") then return reject("分块内容无效。") end
            if sequence == stage.sequence then
                if value ~= stage.last then return reject("同一分块序号对应不同内容。") end
            elseif sequence == stage.sequence + 1 then
                stage.chunks[#stage.chunks+1], stage.sequence, stage.last = value, sequence, value
            else return reject("分块顺序不完整，未提交配置。") end
            stage.expires = monotime()+60
        elseif action == "BULKCOMMIT" then
            local parts, count = integer(fields[5], 0, 9007199254740991), integer(fields[6], 0, 10000000)
            if #fields ~= 7 or not parts or not count or parts ~= stage.sequence or request ~= stage.fields[2] then
                return reject("分块提交编号或总数无效。")
            end
            local value = table.concat(stage.chunks)
            local actual = value == "" and 0 or #split(value, ";")
            if actual ~= count or adler32(value) ~= fields[7] then return reject("分块内容不完整，原配置未变更。") end
            stage.fields[stage.position] = value
            S.bulkStage = nil
            return table.concat(stage.fields, "|")
        else return reject("未知分块命令。") end
    end
    S.ack, S.error = request, ""
end
function S.statePage()
    local export = S.stateExport
    if not export then return nil end
    if export.session ~= S.session or export.revision ~= S.generation or monotime() > export.expires then
        S.stateExport = nil; return nil
    end
    local frozen, offset, rows = export.value, export.offset, arr()
    for index=offset+1,math.min(offset+32,#frozen.items) do rows[#rows+1]=frozen.items[index] end
    local value = {token=export.token, offset=offset, total=#frozen.items, items=rows}
    if frozen.guardian then
        local meta = {}
        for key, entry in pairs(frozen.guardian) do if key ~= "rows" then meta[key]=entry end end
        meta.rows, meta.complete = arr(), false
        for index=offset+1,math.min(offset+32,#frozen.guardian.rows) do meta.rows[#meta.rows+1]=frozen.guardian.rows[index] end
        value.guardian = meta
    end
    if offset == 0 then
        local base = {}
        for key, entry in pairs(frozen) do if key ~= "items" and key ~= "guardian" and key ~= "execution" then base[key]=entry end end
        base.items, base.stateComplete = arr(), false
        base.execution = {itemId=frozen.execution.itemId, stage=frozen.execution.stage, states={},
            stopMode=frozen.execution.stopMode, draining=frozen.execution.draining}
        if value.guardian then
            base.guardian = {}
            for key, entry in pairs(value.guardian) do base.guardian[key]=entry end
            base.guardian.rows = arr()
        end
        value.base = base
    end
    return value
end
local function command(text, background, normalized, assembled)
    if (not assembled and #text > 16000) or text:find("[^ -~]") then S.error = "命令必须是长度受限的ASCII文本。"; return end
    if not normalized then text = text:gsub("||", "|") end
    local fields = split(text, "|")
    local requestLimit = (fields[3] == "VIALBUY" or fields[3] == "VIALACK") and 128 or 64
    if fields[1] ~= "WAA1" or not fields[2] or #fields[2] > requestLimit or not fields[2]:match("^[%w_-]+$") then S.error = "协议或请求ID错误。"; return end
    local request, action = fields[2], fields[3]
    if action and action:match("^BULK") then
        local wire = S.bulkCommand(fields, text)
        if wire then command(wire, background, true, true) end
        return
    end
    if S.bulkStage and monotime() > S.bulkStage.expires then S.bulkStage = nil end
    if action == "STOP" or action == "PAUSE" or action == "HOLDALL" then
        S.bulkStage, S.stateExport = nil, nil
    elseif (action == "START" or action == "RESUME" or action == "CONFIG") and S.bulkStage then
        S.error = "配置分块尚未完整提交，禁止执行半份规则。"; return
    end
    if action == "ITEMPAGE" then
        local offset = #fields == 4 and integer(fields[4], 0, math.max(0, #DB.config.rules - 1))
        if not offset then S.error = "物品分页偏移无效。"; return end
        S.itemOffset, S.ack, S.error = offset, request, ""; return
    end
    if action == "STATEBEGIN" then
        if #fields ~= 3 then S.error = "完整状态导出字段数量无效。"; return end
        local value = snapshot(true)
        S.stateExport = {token=request, session=S.session, revision=S.generation, value=value, offset=0, expires=monotime()+60}
        S.ack, S.error = request, ""; return
    elseif action == "STATEPAGE" or action == "STATEEND" then
        local value = S.stateExport
        if not value or fields[4] ~= value.token or value.session ~= S.session or value.revision ~= S.generation
            or monotime() > value.expires then S.error = "完整状态导出已失效，请重新读取。"; return end
        if action == "STATEEND" and #fields == 4 then S.stateExport = nil
        elseif action == "STATEPAGE" and #fields == 5 then
            local offset = integer(fields[5], 0, math.max(0, #value.value.items - 1))
            if not offset or offset % 32 ~= 0 then S.error = "完整状态分页偏移无效。"; return end
            value.offset, value.expires = offset, monotime()+60
        else S.error = "完整状态分页字段无效。"; return end
        S.ack, S.error = request, ""; return
    end
    if action == "CHALLENGE" then
        if #fields ~= 4 or #fields[4] ~= 32 or not fields[4]:match("^[0-9a-f]+$") then S.receiverReject = "invalid_challenge"; return end
        S.challenge = fields[4]
        return
    end
    if request == S.ack and action ~= "RECOVER" and action ~= "GUARDIANRESTORE" then return end
    if action == "INVENTORY" and #fields == 3 then
        local ok, updated = pcall(S.inventory and S.inventory.refresh)
        S.inventoryRefresh = ok and updated and request or ""
        S.ack = request
        return
    end
    if action == "GUARDIANRESTORE" then
        if not Guardian then S.error = "守护恢复模块不可用，请更新插件并重载。"; return end
        local blocked = not not (S.running or S.fatalError or S.stopMode or S.op or S.send or S.scanActive
            or S.pending or S.armed or S.verify or S.draining or S.metadataRequest or Market.active()
            or Mail and Mail.busy() or Merchant and Merchant.busy())
        local ok, value, duplicate = Guardian.restore(fields, text, {db=DB, session=S.session,
            configAck=S.configAck, ah=S.ah, blocked=blocked, settle=settleOldAttempt})
        if not ok then S.error = value; return end
        if not duplicate then
            if Reentry then Reentry.stop() end
            S.running, S.scanActive, S.readResume, S.ownedComplete = false, false, false, false
            S.currentItem, S.itemBought, S.itemSold = DB.run.cursorItemId, DB.run.cursorBought, DB.run.cursorSold
            S.scanRules, S.scanIndex, S.intervalUntil, S.lastPost, S.lastPostBaseline = nil, 0, nil, nil, nil
            S.closedActionId, S.cancelledReadActionId, S.refreshNeeded, S.phase = nil, nil, {}, "idle"
            for _, rule in ipairs(DB.config.rules) do invalidateMarket(item(rule.itemId), not rule.enabled) end
            syncScanDue()
        end
        S.ack, S.error, S.notify = request, "", "守护检查点已恢复；原轮次、额度与进度保留，等待桌面校验后继续。"
        return
    end
    if action == "REOPENAH" then
        if #fields ~= 3 then S.error = "恢复拍卖行命令字段数量错误。"; return end
        if not Reentry then S.error = "恢复拍卖行模块不可用，请更新插件并重载。"; return end
        local ok, err = Reentry.prepare(request, S.reentryContext())
        local waiting = Reentry.snapshot().preparingRequest == request
        S.error, S.notify = ok and "" or err, ok and (waiting and "正在等待游戏核验新建目标宏。" or "临时目标键已准备，等待选择拍卖师。") or err
        S.ack = request
        return
    end
    if action == "ANOMALYPAGE" then
        local offset = #fields == 4 and integer(fields[4], 0, 100000000000) or nil
        if not offset then S.error = "异常分页偏移无效。"; return end
        S.anomalyOffset = offset < #(DB.anomalies or {}) and offset or 0
        S.ack, S.error = request, ""
        return
    end
    if action == "VIALSCAN" or action == "VIALBUY" or action == "VIALACK" then
        if not Merchant then S.notify = "请安装更新和平插件并重载后使用商店买瓶。"; return end
        local blocked = not not (S.running or S.op or S.send or S.scanActive or S.pending or S.armed
            or Market.active() or DB.transaction or DB.unknown or Mail and Mail.busy())
        Merchant.command(request, action, fields, {now=monotime(), session=S.session, blocked=blocked})
        S.ack = request
        return
    end
    if action == "MAILSCAN" or action == "MAILTAKE" or action == "MAILMONEY" then
        if not Mail then S.notify = "请安装更新和平插件并重载后使用邮箱助手。"; return end
        local blocked = not not (S.running or S.op or S.pending or S.armed or Market.active() or DB.transaction or DB.unknown
            or Merchant and Merchant.busy())
        Mail.command(request, action, fields, {now=monotime(), session=S.session, blocked=blocked})
        -- Transport acknowledgement means handled; mailbox receipts decide success.
        S.ack = request
        return
    end
    local function reject(message)
        if action == "CANCELNEW" then
            -- Bind the refusal to its request. Global errors would also block the next unrelated ARM.
            S.ack = request
            S.cancelNewRejection = {request=request, message=message}
        else
            S.notify = message
        end
    end
    if Mail and Mail.busy() and action ~= "STOP" and action ~= "PAUSE" and action ~= "HOLD" and action ~= "HOLDALL" then
        return reject("邮箱操作尚未完成，请等待或停止后再操作拍卖。")
    end
    if Merchant and Merchant.busy() and action ~= "STOP" and action ~= "PAUSE" and action ~= "HOLD" and action ~= "HOLDALL" then
        return reject("商店购买尚未确认，请等待或停止后再操作。")
    end
    if action == "MARKETSTART" or action == "MARKETPAGE" or action == "MARKETEND" then
        if Market.command(action, request, fields) then S.ack = request end
        return
    end
    if Market.busy() and action ~= "STOP" and action ~= "PAUSE" and action ~= "HOLD" and action ~= "HOLDALL"
        and not (action == "ARM" and S.marketAllowsAction()) then
        return reject("全市场采集占用中，请先结束采集再更改助手操作。")
    end
    if action == "CANCELNEW" then
        if #fields ~= 4 then return reject("定向撤单命令字段数量错误。") end
    elseif action == "ARM" then
        if (background and #fields ~= 6) or (not background and #fields ~= 4 and #fields ~= 6) then S.error = "后台ARM必须包含会话和挑战值。"; return end
    elseif action == "RECOVER" then
        if #fields ~= 22 then S.error = "恢复命令字段数量错误。"; return end
    elseif action == "RESOLVEANOMALY" then
        if #fields ~= 6 then S.error = "异常处理命令字段数量错误。"; return end
    elseif action ~= "CONFIG" and #fields ~= ((action == "RESUME" or action == "HOLD") and 4 or 3) then S.error = "命令字段数量错误。"; return end
    if action == "RECOVER" then
        if not recoverState(fields, request, text) then return end
    elseif action == "RESOLVEANOMALY" then
        local source, id, resolution = fields[4], fields[5], fields[6]
        if source == "" or #source > 128 or not id:match("^%d+$") or (resolution ~= "success" and resolution ~= "failure") then
            S.error = "异常处理参数无效。"; return
        end
        local found
        for index, value in ipairs(DB.anomalies or {}) do
            if value.sourceSession == source and value.actionId == id then
                if found then S.error = "异常订单身份重复，未修改。"; return end
                found = index
            end
        end
        local identity = source .. ":" .. id
        DB.resolvedAnomalies = DB.resolvedAnomalies or {}
        if found then
            local value = DB.anomalies[found]
            local original = value.transaction or value
            if value.kind == "sell" and not whole(original.createdAuctionId, 1, 9007199254740991) then
                DB.ambiguousSellItems = DB.ambiguousSellItems or {}
                DB.ambiguousSellItems[tostring(value.itemId)] = true
            end
            if resolution == "success" then S.accountTransaction(value.transaction or value, true) end
            DB.resolvedAnomalies[identity] = resolution
            table.remove(DB.anomalies, found)
            event("anomaly_resolved", value.itemId, value.qty, value.price, resolution)
        elseif not DB.resolvedAnomalies[identity] then
            S.error = "找不到指定身份的异常订单，未更改其他订单。"; return
        end
        DB.anomalyResolution = {request=request,sourceSession=source,actionId=id,status=DB.resolvedAnomalies[identity]}
    elseif action == "CONFIG" then
        if S.running or S.draining or DB.transaction then S.error = "运行或收尾期间禁止修改规则，请暂停后编辑。"; return end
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
        if not S.op and not S.send then S.phase = "idle" end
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
        if not textId or not textId:match("^%d+$") or #textId > 16 or not auctionId or auctionId < 1 or auctionId > 9007199254740991 or auctionId ~= math.floor(auctionId) then return reject("拍卖ID不合法。") end
        if not S.running or not S.ah or S.automationStopped or S.stopMode or S.verify or DB.unknown or DB.transaction then
            return reject("定向撤单需要拍卖行打开、助手运行且没有未决交易。")
        end
        if S.pending or S.op or S.send or S.scanActive or (S.phase ~= "idle" and S.phase ~= "interval") then
            return reject("助手正在查询或已有待执行动作，定向撤单未排队。")
        end
        local post = S.lastPost
        if not post or post.session ~= S.session or not post.safe or post.cancelled or post.sold or #post.auctions ~= 1 or post.auctions[1].auctionId ~= auctionId or not S.lastPostBaseline or S.lastPostBaseline[tostring(auctionId)] ~= nil then return reject("该ID不在本次会话的唯一新增挂单白名单。") end
        S.cancelNewRejection = nil
        S.notify = "正在刷新自己的挂单，验证定向撤单目标。"
        requestOwned("cancelnew", auctionId, { purpose = "cancelnew", auctionId = auctionId,
            cancelRequest = request, cancelPost = post, cancelDeadline = monotime() + 10 })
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
        if S.draining or DB.transaction then S.error = "已提交交易正在收尾，请稍后。"; return end
        if DB.unknown or DB.transaction then settleOldAttempt("开始前将旧未决按单次失败归档") end
        if not DB.run or DB.run.startRequest ~= request then
            beginRun(request)
            S.stopMode, S.draining, S.currentItem, S.scanRules, S.itemBought, S.itemSold = nil, false, nil, nil, false, false
            ensureScanCycle(false, true)
            S.readResume = nil
            S.running, S.error, S.automationStopped = true, "", false
            startScan()
        end
    elseif action == "RESUME" then
        if S.fatalError then S.error = "插件发生致命错误，请排除资源或持久化问题后重载。"; return end
        if not validRun(DB.run) or fields[4] ~= DB.run.id or DB.run.runningIntent == false then
            S.error = "恢复轮次不匹配或本轮已明确结束，未重置额度。"; return
        end
        if S.draining or DB.transaction then S.error = "已提交交易正在收尾，请稍后。"; return end
        if DB.unknown or DB.transaction then settleOldAttempt("恢复前将旧未决按单次失败归档") end
        local recoverError = S.running and S.phase == "error"
        if recoverError then abandonRead("正在恢复未提交查询。") end
        if not S.running or recoverError then
            if S.pending or S.op or S.send or S.scanActive then S.error = "当前操作尚未结束，未恢复。"; return end
            local wasPaused = DB.run.runPaused == true
            if wasPaused and DB.scanCycle and whole(DB.run.pauseRemaining, 0, 86400) then
                DB.scanCycle.nextDue = epoch() + DB.run.pauseRemaining
            end
            S.stopMode, S.draining = nil, false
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
    elseif action == "PAUSE" then pause(validRun(DB.run) and DB.run.runningIntent ~= false)
    elseif action == "STOP" then S.stopMode = "stop"; pause()
    elseif action == "SCAN" then
        if DB.run and DB.run.runPaused then S.error = "本轮暂停中，请明确点击继续后查价。"; return end
        if DB.unknown or DB.transaction then S.error = "未决交易状态下禁止新扫描。"; return end
        S.readResume = nil
        S.automationStopped, S.stopMode = false, nil
        if S.ah and not S.running and not Market.busy() and not S.op and not S.send then
            S.readTiming = { started = monotime(), queue = 0, reply = 0, wakes = 0, wake = 0 }
        end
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
function S.bootstrapCommitLocked()
    return focusStop.down[S.keys.bootstrapCommit] == true
end
function focusStop.dispatch(key, callback)
    if focusStop.down[key] then return end
    focusStop.down[key] = true
    guarded(callback)
end
function focusStop.release(key, source)
    focusStop.down[key] = nil
    if key == S.keys.bootstrapCommit then
        if source == "receiver" then S.commitReceiverUps = math.min(1000000, S.commitReceiverUps + 1)
        elseif source == "focus" then S.commitFocusUps = math.min(1000000, S.commitFocusUps + 1)
        elseif source == "binding" then S.commitBindingUps = math.min(1000000, S.commitBindingUps + 1) end
    end
end
function focusStop.action()
    if S.pending and S.armed == S.pending.actionId then
        executeAction()
        publishTelemetry()
    end
end
function focusStop.onKeyDown(self, key)
    if not focusStop.hooks[self] then return end
    if (type(IsShiftKeyDown) == "function" and IsShiftKeyDown())
        or (type(IsControlKeyDown) == "function" and IsControlKeyDown())
        or (type(IsAltKeyDown) == "function" and IsAltKeyDown()) then return end
    -- The original EditBox script may already have moved focus. Route this
    -- event once; its binding proxy shares the same down/up ownership.
    if key == S.keys.stop then focusStop.dispatch(key, beginStopBootstrap)
    elseif key == S.keys.command then focusStop.dispatch(key, beginBootstrap)
    elseif key == S.keys.action then focusStop.dispatch(key, focusStop.action)
    elseif S.stopBootstrapActive or S.bootstrapActive then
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
    local up = pcall(box.HookScript, box, "OnKeyUp", function(_, key) focusStop.release(key, "focus") end)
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
    local hadReceiver = S.receiving or S.receiverReady or S.receiverNonce ~= ""
    S.receiving, S.receiverReady = false, false
    S.transportGeneration, S.receiverNonce, S.receiverDeadline, S.receiverOpenedAt = 0, "", 0, 0
    -- Key-up can be consumed when commit changed keyboard focus. Its lock
    -- belongs to this completed nonce; bit and trading-action locks stay owned.
    if hadReceiver then
        if focusStop.down[S.keys.bootstrapCommit] then S.commitCloseReleases = math.min(1000000, S.commitCloseReleases + 1) end
        focusStop.down[S.keys.bootstrapCommit] = nil
    end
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
    if supported and focus and focus ~= receiverBox and type(focus.ClearFocus) == "function" then
        pcall(focus.ClearFocus, focus)
    end
    local after, verified = currentInputFocus()
    if not supported or not verified or (after and after ~= receiverBox) then
        S.uiBusy, S.receiverReady = true, false
        S.transportGeneration, S.receiverNonce, S.receiverDeadline, S.receiverOpenedAt = 0, "", 0, 0
        S.receiverReject = supported and "receiver_focus_busy" or "focus_api_unavailable"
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
    local focusedOK = pcall(receiverBox.SetFocus, receiverBox)
    local current, focusSupported = currentInputFocus()
    S.receiverReady = focusedOK and focusSupported and current == receiverBox and receiverBox:HasFocus() and true or false
    if not S.receiverReady then S.uiBusy = true; closeReceiver("focus_failed", true) end
    publishTelemetry()
end
local function discardBootstrap(reason)
    S.lastBootstrapBits = #S.bootstrapBuffer
    S.bootstrapActive, S.bootstrapBuffer, S.bootstrapDeadline = false, {}, 0
    S.receiverReject = reason
    publishTelemetry()
end
local function discardStopBootstrap(reason)
    S.stopPickupRun, S.stopMoneyRun = nil, nil
    S.lastStopBits = #S.stopBootstrapBuffer
    S.stopBootstrapActive, S.stopBootstrapBuffer, S.stopBootstrapDeadline = false, {}, 0
    S.receiverReject = reason
    publishTelemetry()
end
beginStopBootstrap = function()
    -- This binding can only stop. Neither its first key nor a malformed packet
    -- may leave automatic work running while a focused game input blocks text.
    -- The first key and the validated HOLDALL both pause. The first clears pickupWait.
    S.stopPickupRun = S.running and S.ah and S.pickupWait and not DB.transaction and DB.run or nil
    -- The first stop key clears the phase. Remember whether a timed visit was
    -- safe at this instant, even if a new query started since the desktop read.
    S.moneyHold = nil
    S.stopMoneyRun = S.running and S.ah and not S.pickupWait
        and (S.phase == "interval" or S.phase == "idle") and not S.reentryContext().blocked and DB.run or nil
    pause(validRun(DB.run) and DB.run.runningIntent ~= false)
    if S.receiving then closeReceiver("stop_bootstrap", true) end
    if S.bootstrapActive then S.lastBootstrapBits = #S.bootstrapBuffer end
    if S.stopBootstrapActive then S.lastStopBits = #S.stopBootstrapBuffer end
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
    S.lastStopBits = #S.stopBootstrapBuffer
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
    local money = request:match("^gold_") and S.stopMoneyRun
    local pickup = money or S.stopPickupRun
    S.stopPickupRun, S.stopMoneyRun = nil, nil
    command("WAA1|" .. request .. (opcode == 1 and "|STOP" or "|HOLDALL"), true, true)
    if opcode == 2 and pickup and pickup == DB.run and pickup.runPaused and S.ack == request and Reentry then
        if money then S.moneyHold = request end
        Reentry.awaitMailbox()
    end
    publishTelemetry()
end
beginBootstrap = function()
    S.stopPickupRun, S.stopMoneyRun = nil, nil
    if S.bootstrapActive then S.lastBootstrapBits = #S.bootstrapBuffer end
    if S.stopBootstrapActive then S.lastStopBits = #S.stopBootstrapBuffer end
    S.stopBootstrapActive, S.stopBootstrapBuffer, S.stopBootstrapDeadline = false, {}, 0
    if S.receiving then closeReceiver("bootstrap_begin", true) end
    S.bootstrapNonce, S.bootstrapBuffer, S.bootstrapActive, S.bootstrapDeadline = "", {}, false, 0
    S.receiverReject, S.uiBusy = "", false
    S.bootstrapActive = true
    S.bootstrapDeadline, S.bootstrapMaxUntil = monotime() + 3, monotime() + 15
    publishTelemetry()
end
appendBootstrap = function(bit)
    if S.stopBootstrapActive then appendStopBootstrap(bit); return end
    if not S.bootstrapActive then return end
    if monotime() >= S.bootstrapDeadline or monotime() >= S.bootstrapMaxUntil then discardBootstrap("bootstrap_timeout"); return end
    if #S.bootstrapBuffer >= 128 then discardBootstrap("bootstrap_overflow"); return end
    S.bootstrapBuffer[#S.bootstrapBuffer + 1] = bit
    S.bootstrapDeadline = math.min(S.bootstrapMaxUntil, monotime() + 3)
end
finishBootstrap = function()
    if S.stopBootstrapActive then finishStopBootstrap(); return end
    if not S.bootstrapActive then return end
    S.lastBootstrapBits = #S.bootstrapBuffer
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
    -- The nonce commit changes focus during key-down, so this box must own
    -- its matching key-up even when the bounded frame enumeration misses it.
    receiverBox:SetScript("OnKeyUp", function(_, key) focusStop.release(key, "receiver") end)
    S.receiverKeyUpInstalled = true
    focusStop.install(receiverBox)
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
    for role, callback in pairs({ action = focusStop.action, command = beginBootstrap, stop = beginStopBootstrap, diagnostic = exportData, bootstrapZero = function() appendBootstrap(0) end, bootstrapOne = function() appendBootstrap(1) end, bootstrapCommit = finishBootstrap }) do
        local fn = callback
        local publishAfter = role == "diagnostic"
        local stopRole = role == "action" or role == "stop" or role == "bootstrapZero" or role == "bootstrapOne" or role == "bootstrapCommit"
        local keyRole = role
        local b = CreateFrame("Button", "WAA_Background_" .. role, UIParent)
        b:SetSize(1, 1); b:SetPoint("TOPLEFT", UIParent, "TOPLEFT", -8, 8); b:SetAlpha(0)
        if stopRole then b:RegisterForClicks("LeftButtonDown", "LeftButtonUp") else b:RegisterForClicks("LeftButtonUp") end
        b:SetScript("OnClick", function(_, _, down)
            if stopRole and down ~= nil then
                local key = S.keys[keyRole]
                if down then focusStop.dispatch(key, fn) else focusStop.release(key, "binding") end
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
        elseif text == "mailview" and Reentry then guarded(Reentry.armMailboxView)
        else panel:Show() end
    end
    panel:Hide()
end
tick = function()
    if not DB then return end
    local now = monotime()
    if Reentry then Reentry.tick(now, S.reentryContext()) end
    if Mail then Mail.tick(now) end
    if Merchant then Merchant.tick(now) end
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
    Market.tick()
    confirmDelta()
    S.observePendingDeposits()
    if not S.send and not DB.transaction and not S.automationStopped and not S.stopMode
        and (S.apiWaiting or S.pending) then
        if canSend() and S.apiResumeItem and not Market.busy() then
            local id, auction = S.apiResumeItem, S.apiResumeAuction
            S.apiResumeItem, S.apiResumeAuction = nil, nil
            if auction then requestOwned("cancelnew", auction) else startTargetScan(id) end
        end
    end
    if S.metadataRequest and not S.automationStopped and not S.stopMode and S.ah then
        if now >= S.metadataRequest.deadline then skipAttempt("物品基础资料5秒内未就绪，跳过本次物品。", false)
        else S.queueItemSearch(S.metadataRequest.id) end
    end
    if DB.transaction and DB.transaction.kind ~= "cancel" then
        if now >= (DB.transaction.confirmUntil or now) then skipAttempt("实际钱包或背包变化未在10秒内确认。", true) end
    else
        expireReadQueue(now)
        if S.op and now > S.op.deadline then skipAttempt("等待服务器结果超时。", DB.transaction ~= nil)
        elseif S.op and S.op.recheckAt and now >= S.op.recheckAt then
            local op = S.op
            if op.cancelRequest ~= S.ack or op.cancelPost ~= S.lastPost or not S.running or S.automationStopped
                or S.stopMode or DB.transaction or DB.unknown or not S.ah or Market.busy() then
                skipAttempt("撤单核验条件已变化，未撤单。", false)
            else
                S.op, op.recheckAt, op.rechecked = nil, nil, true
                requestOwned("cancelnew", op.auctionId, op)
            end
        end
    end
    if S.pending and S.pending.kind == "confirm" and (now - S.pending.quotedAt > 15 or not quoteActive()) then
        skipAttempt("商品报价已过期，动作未提交。", false)
    end
    if S.pending and S.pending.cancelNew and now - S.pending.validatedAt > 15 then skipAttempt("定向撤单核验超过15秒，动作未提交。", false) end
    if S.running and not S.stopMode and not S.automationStopped and S.ah and not Market.busy()
        and not S.op and not S.send and not S.pending and not DB.transaction then
        if S.readResume then
            S.readResume = false
            if S.currentItem then startTargetScan(S.currentItem) else startScan() end
        elseif S.pickupWait and S.pickupItemId() == 0 then
            local wait = S.pickupWait
            S.pickupWait = nil
            if now >= wait.deadline then
                wait.retryAt = now + 60
                S.pickupRetry[wait.id] = wait
            end
            S.notify = "继续核实当前物品行情。"
            S.searchCurrent()
        elseif S.intervalUntil and now >= S.intervalUntil then
            S.intervalUntil, S.scanActive = nil, true
            nextItem()
        elseif not S.intervalUntil and not S.scanActive and not S.currentItem and now >= S.nextScan then startScan() end
    end
    if statusText then
        local names = { idle = "等待", scanning = "查价中", ready = "待执行", wait = "等待服务器", waiting_api = "等待接口就绪", error = "已停止" }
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
    if not visible then S.readTiming, S.pickupWait = nil, nil end
    if not visible then S.apiWaiting, S.apiWaitStarted, S.apiResumeItem, S.apiResumeAuction = false, nil, nil, nil end
    if not visible and Market.busy() then Market.cancel("拍卖行关闭，采集已取消。") end
    if not visible and not S.running then S.readResume = false end
    if visible then
        wakeRead()
        S.closedActionId = nil
        if S.running and not DB.unknown and not DB.transaction then
            if S.currentItem then startTargetScan(S.currentItem) else startScan() end
        end
    elseif DB.transaction then
        S.notify = "拍卖行已关闭，继续核实已提交订单的实际变化。"
        confirmDelta()
    else
        local closedActionId = S.running and not DB.unknown and S.pending and S.pending.actionId or nil
        if S.op and S.op.kind == "quote" then resultFor(S.op.intent.actionId, "not_sent") end
        clearPending()
        S.closedActionId = closedActionId
        S.ownedComplete = false
        S.op, S.send, S.scanActive, S.phase = nil, nil, false, S.automationStopped and S.phase or "wait"; S.notify = S.running and "拍卖行已关闭，等待重新打开；未提交动作已取消。" or "拍卖行已关闭，未提交动作已取消。"
    end
end
local function onEvent(eventName, ...)
    if Reentry and Reentry.event(eventName, ...) then publishTelemetry() end
    if eventName == "PLAYER_SOFT_INTERACT_CHANGED" or eventName == "GLOBAL_MOUSE_DOWN" then return end
    if eventName == "ADDON_LOADED" then
        if ... ~= ADDON then return end
        WoWAuctionAssistDB = type(WoWAuctionAssistDB) == "table" and WoWAuctionAssistDB or {}
        DB = WoWAuctionAssistDB
        if Mail then Mail.bind(DB) end
        if Merchant then Merchant.bind(DB) end
        if S.inventory then S.inventory.init(DB) end
        if type(DB.config) == "table" then
            for _, rule in ipairs(DB.config.rules) do
                if not validBuyStages(rule.buyStages) then error("追加买入阶段配置损坏，原配置已保留。") end
            end
        end
        DB.config = type(DB.config) == "table" and DB.config or { budget = 0, rules = {} }
        DB.config.interval, DB.config.interval_max = nil, nil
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
        if Guardian then Guardian.bind(DB, validRun(DB.run)) end
        Market.installHook()
        buildUI()
        requestItemNames()
        C_Timer.NewTicker(0.2, function() guarded(tick) end)
        C_Timer.NewTicker(0.5, function() guarded(publishTelemetry) end)
        event("loaded", 0, 0, 0, DB.run and "已加载，等待桌面校验原轮次后恢复。" or "已加载，默认暂停。")
        publishTelemetry()
        return
    end
    if not DB then return end
    if eventName == "PLAYER_LOGOUT" then
        if Reentry then Reentry.stop() end
        if Guardian then Guardian.bind(DB, validRun(DB.run)) end
        return
    end
    if Mail then Mail.on_event(eventName, ...) end
    if Merchant then Merchant.on_event(eventName, ...) end
    if eventName == "AUCTION_HOUSE_THROTTLED_SYSTEM_READY" then
        if S.send and S.send.readTiming and not S.send.readyAt then S.send.readyAt = monotime() end
        wakeRead()
    elseif eventName == "REPLICATE_ITEM_LIST_UPDATE" then Market.updated()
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
        if S.op and S.op.kind == "owned" then finishOwned()
        else
            local complete, changed = refreshOwnedCache()
            if complete and S.verify and S.verify.transaction == DB.transaction and not S.op and not S.send
                and monotime() < S.verify.deadline and finishSellVerification() then return end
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
            if not item(p.itemId).complete or S.refreshNeeded[p.itemId]
                or (p.ownedRevision or 0) ~= (item(p.itemId).ownedRevision or 0) then
                    resultFor(p.actionId, "not_sent")
                S.op = nil
                S.notify = "报价期间自有挂单或配置变化，旧行情已失效；重新只读查价。"
                if S.running then startScan() end
                return
            end
            if not stage or not whole(unitPrice, 1, stage.buyMax) then
                skipAttempt("商品报价单价超过当前阶段买入上限，未购买。", false); return
            end
            if DB.unknown or DB.transaction or p.qty > stage.buyBatch or p.qty > remaining or p.generation ~= S.generation or not whole(totalPrice, 1, p.total) or totalPrice > stage.buyMax * p.qty or committedSpent() + totalPrice > DB.config.budget or totalPrice > GetMoney() then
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
    elseif eventName == "PLAYER_MONEY" or eventName == "BAG_UPDATE_DELAYED" then
        S.observePendingDeposits()
        confirmDelta()

    elseif eventName == "AUCTION_HOUSE_AUCTION_CREATED" then
        local tx, createdId = DB.transaction, ...
        if tx and tx.kind == "sell" then
            if whole(createdId, 1, 9007199254740991)
                and not (DB.unconfirmedSellAuctionIds and DB.unconfirmedSellAuctionIds[tostring(createdId)]) then
                local known = S.ownedByID[createdId]
                if not known or known.itemId == tx.itemId then tx.createdAuctionId = createdId end
            end
            tx.serverReceipt = eventName
            confirmDelta()
        end
    elseif eventName == "AUCTION_CANCELED" then
        if S.op and S.op.kind == "cancel" and DB.transaction then S.op = nil; requestOwned("verify") end
    elseif eventName == "AUCTION_MULTISELL_FAILURE" or eventName == "UI_ERROR_MESSAGE" then
        if eventName == "AUCTION_MULTISELL_FAILURE" then
            S.invalidateDepositObservations()
            if DB.transaction and DB.transaction.kind == "sell" then DB.transaction.depositAmbiguous = true end
        end
        if DB.transaction then
            DB.transaction.serverError = eventName
            confirmDelta()
        elseif S.op and S.op.kind == "quote" then skipAttempt("游戏报告商品报价错误，未提交购买。", false) end
    end
end
local frame = CreateFrame("Frame")
for _, name in ipairs({ "ADDON_LOADED", "PLAYER_LOGOUT", "PLAYER_MONEY", "BAG_UPDATE_DELAYED", "GET_ITEM_INFO_RECEIVED", "AUCTION_HOUSE_SHOW", "AUCTION_HOUSE_CLOSED", "REPLICATE_ITEM_LIST_UPDATE", "AUCTION_HOUSE_THROTTLED_SYSTEM_READY", "PLAYER_INTERACTION_MANAGER_FRAME_SHOW", "PLAYER_INTERACTION_MANAGER_FRAME_HIDE", "OWNED_AUCTIONS_UPDATED", "COMMODITY_SEARCH_RESULTS_UPDATED", "COMMODITY_SEARCH_RESULTS_ADDED", "ITEM_SEARCH_RESULTS_UPDATED", "ITEM_SEARCH_RESULTS_ADDED", "COMMODITY_PRICE_UPDATED", "COMMODITY_PRICE_UNAVAILABLE", "AUCTION_HOUSE_AUCTION_CREATED", "AUCTION_CANCELED", "AUCTION_MULTISELL_FAILURE", "UI_ERROR_MESSAGE", "MAIL_SHOW", "MAIL_CLOSED", "MAIL_INBOX_UPDATE", "MAIL_SUCCESS", "MAIL_FAILED", "MAIL_OPEN_ALL_CANCELED", "MERCHANT_SHOW", "MERCHANT_CLOSED", "MERCHANT_UPDATE", "PLAYER_ENTERING_WORLD", "PLAYER_LEAVING_WORLD", "PLAYER_TARGET_CHANGED", "PLAYER_REGEN_DISABLED", "PLAYER_DEAD" }) do frame:RegisterEvent(name) end
frame:RegisterEvent("PLAYER_SOFT_INTERACT_CHANGED")
frame:RegisterEvent("GLOBAL_MOUSE_DOWN")
frame:SetScript("OnEvent", function(_, name, ...) guarded(onEvent, name, ...) end)
