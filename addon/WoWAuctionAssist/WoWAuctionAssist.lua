local ADDON = ...
local VERSION = "0.1.0"
local UI_VERSION = "0.6.0"
local AH = C_AuctionHouse
local ARRAY = {}
local S = {
    session = tostring(GetServerTime()) .. ":" .. tostring(GetTimePreciseSec()) .. ":" .. tostring(math.random(100000, 999999)),
    seq = 0, eventSeq = 0, actionSeq = 0, events = {}, items = {}, owned = {}, ownedByID = {}, lastResult = {},
    armedActions = {}, armedOrder = {},
    ah = false, running = false, phase = "idle", error = "", notify = "启动默认暂停，请先配置。",
    scan = 0, nextScan = 0, generation = 0, queryTimes = {},
    challenge = "", transportCounter = 0, transportGeneration = 0, receiverNonce = "", receiverReady = false,
    receiverDeadline = 0, receiverOpenedAt = 0, receiverReject = "", uiBusy = false, bindings = {},
    keys = { mode = "unverified", action = "F6", command = "F7", diagnostic = "F8", bootstrapZero = "F9", bootstrapOne = "F10", bootstrapCommit = "F11", fallback = { action = "F6", command = "F7", diagnostic = "F8", bootstrapZero = "F9", bootstrapOne = "F10", bootstrapCommit = "F11" } },
    bootstrapNonce = "", bootstrapBuffer = {}, bootstrapActive = false, bootstrapDeadline = 0,
    nameRequests = {}, refreshNeeded = {},
    ownedComplete = false,
}
local telemetryAnchor = { "WAA2_SLOT_BEGIN|" .. S.session, "", 0, "WAA2_SLOT_END|" .. S.session }
local telemetryAnchorAddress = tostring(telemetryAnchor)
_G.WAA_TelemetryAnchor = telemetryAnchor
local DB, panel, statusText, actionButton, exportFrame, exportBox, commandFrame, commandBox
local receiverFrame, receiverBox, bindingOwner
local startScan, startTargetScan, nextItem, completeScan, planAction, requestOwned, finishOwned, tick, executeAction
local publishTelemetry, openReceiver, closeReceiver, requestItemNames
local strategyDecision
local setAuctionHouseVisible
local beginBootstrap, appendBootstrap, finishBootstrap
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
local function syncScanDue()
    local cycle = DB.scanCycle
    if cycle then S.nextScan = monotime() + math.max(0, cycle.nextDue - epoch()) end
end
local function ensureScanCycle(advance)
    local cycle = DB.scanCycle
    if cycle and (not whole(cycle.id, 1, 9007199254740991) or not whole(cycle.delay, 30, 86400)
        or not whole(cycle.nextDue, 1, 9007199254740991) or type(cycle.completed) ~= "boolean") then
        error("持久查价周期不完整，禁止创建替代周期。")
    end
    if not cycle or advance and epoch() >= cycle.nextDue then
        local low, high = DB.config.interval, DB.config.interval_max or DB.config.interval
        if not whole(low, 30, 86400) or not whole(high, low, 86400) then error("随机查价范围不合法。") end
        local delay = low == high and low or math.random(low, high)
        local nextId = cycle and cycle.id + 1 or 1
        local legacy = not cycle and DB.strategyPostAt
        cycle = { id = nextId, delay = delay, nextDue = epoch() + delay, completed = false }
        DB.scanCycle = cycle
        DB.strategyPostCycle = DB.strategyPostCycle or {}
        if legacy then
            for id in pairs(legacy) do DB.strategyPostCycle[id] = nextId end
        end
        S.readRecoveryCount, S.readDeferredUntil, S.readRetryAt = 0, nil, nil
    end
    syncScanDue()
    return cycle
end
local function validRun(run)
    if type(run) ~= "table" or type(run.id) ~= "string" or run.id == "" or #run.id > 160
        or not whole(run.spentBase, 0, DB.spent) or not whole(run.buyCountBase, 0, DB.buyCount)
        or type(run.boughtBase) ~= "table" then return false end
    for id, count in pairs(run.boughtBase) do
        if type(id) ~= "string" or not id:match("^%d+$") or not whole(count, 0, 1000000000000)
            or count > (DB.counts[id] and DB.counts[id].bought or 0) then return false end
    end
    return true
end
local function beginRun(request)
    local baseline = {}
    for id, counts in pairs(DB.counts) do baseline[id] = counts.bought or 0 end
    DB.runNumber = (tonumber(DB.runNumber) or 0) + 1
    DB.run = { id = S.session .. ":run:" .. DB.runNumber, spentBase = DB.spent,
        buyCountBase = DB.buyCount, boughtBase = baseline, runningIntent = true, startRequest = request or "" }
end
local function item(id)
    if not S.items[id] then S.items[id] = { id = id, name = "物品 " .. id, price = 0, rawPrice = 0, priceStatus = "unknown", filteredLevels = 0, effectiveLevel = 0, priceSellers = 0, priceSellersLowerBound = 0, priceQuantity = 0, sellerCountKnown = false, available = 0, owned = 0, bag = 0, at = 0, kind = "unknown", complete = false, levels = {}, ownPriceRank = 0, ownRowRank = 0, ownPrice = 0, ownAtLowest = false, ownPriceRankKnown = false, ownRowRankKnown = false } end
    return S.items[id]
end
local function migrateRule(rule)
    if rule.enabled == nil then rule.enabled = true end
    if rule.buyEnabled == nil then rule.buyEnabled = (tonumber(rule.buyMax) or 0) > 0 and (tonumber(rule.buyBatch) or 0) > 0 end
    if rule.sellEnabled == nil then rule.sellEnabled = (tonumber(rule.sellBatch) or 0) > 0 end
    if rule.sellMode == nil then rule.sellMode = "floor" end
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
local function setPending(p)
    S.actionSeq = S.actionSeq + 1
    p.actionId = tostring(S.actionSeq)
    S.pending, S.armed, S.closedActionId, S.cancelledReadActionId = p, nil, nil, nil
end
local function fail(message, unknown)
    if not DB.transaction then
        local failedId = S.pending and S.pending.itemId or S.op and (S.op.id or S.op.intent and S.op.intent.itemId)
        if failedId then DB.scheduleAfter = failedId end
        if S.pending then resultFor(S.pending.actionId, "not_sent")
        elseif S.op and S.op.kind == "quote" then resultFor(S.op.intent.actionId, "not_sent") end
    end
    S.running, S.phase, S.error, S.notify = false, "error", tostring(message), tostring(message)
    S.pending, S.op, S.scanActive, S.send, S.armed, S.verify, S.closedActionId = nil, nil, false, nil, nil, nil, nil
    if unknown or DB.transaction then
        DB.unknown = true
        S.notify = S.error .. "；交易结果未知，核验后在暂停状态手工重置。"
    end
    event("error", 0, 0, 0, S.notify)
end
local function guarded(fn, ...)
    local ok, err = pcall(fn, ...)
    if not ok then
        if DB then fail("插件错误：" .. tostring(err), DB.transaction ~= nil) end
        print("|cffff5555和平：" .. tostring(err) .. "|r")
    end
    return ok
end
local function ruleByID(id)
    for _, rule in ipairs(DB.config.rules) do if rule.itemId == id then return rule end end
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
    for _, rule in ipairs(DB.config.rules) do
        local it = item(rule.itemId)
        it.bag = bagItems(rule.itemId, false)
        it.owned = ownQuantity(rule.itemId)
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
local function receiptValue(value)
    return { sourceSession = value.sourceSession, actionId = value.actionId, kind = value.kind,
        itemId = value.itemId, qty = value.qty, total = value.total or 0, price = value.price or 0,
        at = value.at, auctionId = value.auctionId or 0, status = "confirmed" }
end
local function snapshot()
    updateBags()
    local focused = type(GetCurrentKeyBoardFocus) == "function" and GetCurrentKeyBoardFocus() or nil
    local rows = arr()
    local receipts, owned = arr(), arr()
    for _, receipt in ipairs(DB.receipts or {}) do receipts[#receipts + 1] = receiptValue(receipt) end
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
            available = it.available, owned = it.owned, bag = it.bag, bought = counts.bought, runBought = runBought(rule.itemId), sold = counts.sold,
            at = it.at, kind = it.kind, complete = it.complete }
    end
    return {
        protocol = "WAA1", version = VERSION, session = S.session, seq = S.seq, ack = S.ack or "",
        configAck = S.configAck or "", configRevision = S.generation,
        ah = S.ah, running = S.running, phase = S.phase, pending = S.pending and S.pending.kind or "",
        manualBusy = monotime() < (S.manualUntil or 0),
        error = S.error, notify = S.notify, scan = S.scan, nextScan = math.max(0, math.ceil(S.nextScan - monotime())),
        spent = DB.spent, buyCount = DB.buyCount, items = rows, events = arr(S.events), unknown = DB.unknown and true or false,
        runId = DB.run and DB.run.id or "", runSpent = runSpent(),
        runActive = DB.run and DB.run.runningIntent ~= false or false, runStartRequest = DB.run and DB.run.startRequest or "",
        cycleId = DB.scanCycle and DB.scanCycle.id or 0, nextScanAt = DB.scanCycle and DB.scanCycle.nextDue or 0,
        scanInterval = DB.scanCycle and DB.scanCycle.delay or 0,
        runBuyCount = DB.run and math.max(0, DB.buyCount - (tonumber(DB.run.buyCountBase) or 0)) or 0,
        actionId = S.pending and S.pending.actionId or "", transaction = DB.transaction ~= nil, lastResult = S.lastResult,
        intent = S.pending and { itemId = S.pending.itemId, qty = S.pending.qty, total = S.pending.total or 0, price = S.pending.price or 0, auctionId = S.pending.auctionId or 0, cancelNew = S.pending.cancelNew and true or false, postActionId = S.pending.postActionId or "" } or {},
        lastPost = S.lastPost or {}, pendingTx = pendingTransaction(), reconciledSell = reconciledSell(),
        receipts = receipts, receiptEvicted = DB.receiptEvicted or 0, owned = owned,
        ownedComplete = S.ownedComplete and #S.owned <= 1000 and true or false,
        telemetry = {
            challenge = S.challenge, publishedAt = S.publishedAt or GetTimePreciseSec(), frameSeq = S.seq,
            transportGeneration = S.transportGeneration, receiverReady = S.receiverReady,
            receiverNonce = S.receiverNonce, receiverOpenedAt = S.receiverOpenedAt,
            receiverRemaining = math.max(0, S.receiverDeadline - monotime()),
            uiBusy = type(GetCurrentKeyBoardFocus) ~= "function" or (focused ~= nil and focused ~= receiverBox), manualBusy = monotime() < (S.manualUntil or 0), reject = S.receiverReject, keys = S.keys, bindings = S.bindings, uiVersion = UI_VERSION,
            rulesVersion = 4, hotConfigVersion = 1, randomIntervalVersion = 1, recoveryVersion = 1, fairSchedulingVersion = 1, focusCheckSupported = type(GetCurrentKeyBoardFocus) == "function",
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
    S.manualUntil = monotime() + 2
    local resume = S.running or S.scanActive or S.op or S.send or S.readResume
    if resume and abandonRead("正在让出拍卖查询，手动浏览结束后自动继续。") then S.readResume = S.running end
end
local function installReadHooks()
    if type(hooksecurefunc) ~= "function" then return end
    for _, name in ipairs({ "SendSearchQuery", "SendSellSearchQuery", "SendBrowseQuery", "QueryOwnedAuctions",
        "RequestMoreCommoditySearchResults", "RequestMoreItemSearchResults", "RequestMoreBrowseResults" }) do
        if not readHooks[name] and type(AH[name]) == "function" then
            local ok = pcall(hooksecurefunc, AH, name, externalQuery)
            if ok then readHooks[name] = true end
        end
    end
end
local function recoverRead(message)
    local read = S.op or S.send and S.send.extra
    local kind = S.op and S.op.kind or S.send and S.send.kind
    if not DB.transaction and not DB.unknown and #DB.config.rules > 1 and S.scanActive and kind == "search" and read and read.id then
        local id = read.id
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
    if failedId then DB.scheduleAfter = failedId end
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
    if not validSellBaseline(tx.baseline) then return end
    local match
    for _, row in ipairs(S.owned) do
        if row.itemId == tx.itemId and row.status == 0 and row.unitPrice == tx.price and (not tx.createdAuctionId or row.auctionId == tx.createdAuctionId) then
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
    if not verify or verify.transaction ~= DB.transaction or verify.attempts >= 3 or monotime() >= verify.deadline then
        fail("有限重查仍未核实新增挂单，保留未决交易等待人工检查。", true)
        return
    end
    verify.nextAttempt = monotime() + 1
    S.phase, S.notify = "wait", "新增挂单暂未出现在完整列表中，等待只读重查；不会再次发布。"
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
                S.running, S.phase, S.error = false, "error", "撤单目标已售出，撤单未确认；已停止。"
                S.notify = S.error
            elseif not remaining or remaining.status ~= 0 then successTransaction("已核实下架目标消失。")
            else fail("下架结果未核实，停止等待人工检查。", true) end
        elseif tx.kind == "sell" then
            local matched = sellEvidence(tx)
            if matched then
                local safe = tx.baseline[tostring(matched.auctionId)] == nil
                tx.receiptAuctionId = safe and matched.auctionId or 0
                if not (S.verify and S.verify.recheck) then
                    local candidates = arr({ { auctionId = matched.auctionId, itemId = matched.itemId, quantity = matched.quantity, unitPrice = matched.unitPrice } })
                    S.lastPost = { session = S.session, actionId = tx.actionId, safe = safe, cancelled = false, sold = false, auctions = safe and candidates or arr() }
                    S.lastPostBaseline = tx.baseline
                end
                local message = safe and "已核实新增挂单，并记录唯一新ID。" or "已核实同价旧挂单数量增量；禁止定向撤回旧ID。"
                if S.verify and S.verify.recheck then message = "只读复核已确认原发布交易；累计额度保留，仍保持暂停。" end
                successTransaction(message)
            else retrySellVerification() end
        end
    elseif op.purpose == "cancelnew" then
        local row = newPostRow(op.auctionId)
        if not row then fail("本次新挂单白名单、数量或在售状态不匹配，未撤单。", false); return end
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
    if not S.scanActive then return end
    if S.scanGeneration ~= S.generation then completeScan(); return end
    S.scanIndex = S.scanIndex + 1
    local rule = S.scanRules[S.scanIndex]
    if not rule then completeScan(); return end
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
    if not DB or DB.unknown or DB.transaction then return end
    if S.op or S.send then S.rescan = true; return end
    if not S.ah then S.phase, S.notify = "wait", "请打开拍卖行。"; return end
    ensureScanCycle(advanceCycle == true)
    clearPending()
    S.error, S.scanActive, S.scanIndex, S.partialScan = "", true, 0, false
    S.scanRules = {}
    for _, rule in ipairs(orderedRules()) do
        if rule.enabled then S.scanRules[#S.scanRules + 1] = rule
        else invalidateMarket(item(rule.itemId), true) end
    end
    S.scanGeneration, S.rescan = S.generation, false
    S.strategyRefreshes = {}
    if #S.scanRules == 0 then completeScan(); return end
    S.notify = "正在读取自己的挂单并依次查价。"
    requestOwned("scan")
end
startTargetScan = function(id)
    if S.op or S.send or DB.transaction or DB.unknown then return end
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
    end
    event("scan", id, available, it.price, commodity and "商品完整行情" or "普通物品行情（交易未支持）")
    S.op = nil
    nextItem()
end
local function buyPlan(rule, it)
    if not rule.enabled or not rule.buyEnabled or rule.buyMax <= 0 or rule.buyBatch <= 0 then return end
    local qty, total = 0, 0
    local left = math.min(rule.buyBatch, rule.buyCap - runBought(rule.itemId))
    local money = math.min(DB.config.budget - runSpent(), GetMoney())
    if left <= 0 or money <= 0 then return end
    for _, level in ipairs(it.levels) do
        if level.price > rule.buyMax then break end
        local take = math.min(left - qty, math.max(0, level.quantity - level.own), math.floor((money - total) / level.price))
        if take > 0 then qty, total = qty + take, total + take * level.price end
        if qty >= left then break end
    end
    if qty > 0 then return { kind = "buy", itemId = rule.itemId, qty = qty, total = total, price = math.ceil(total / qty), generation = S.generation } end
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
    if not S.running or DB.unknown or DB.transaction or not S.ah then return end
    if S.op or S.send or S.scanActive or S.pending and (S.pending.kind == "confirm" or S.pending.cancelNew) then return end
    clearPending()
    updateBags()
    local refresh
    for _, rule in ipairs(orderedRules()) do
        local it = item(rule.itemId)
        local strategyAllowsSell = strategyDecision(rule, it)
        local candidate
        if rule.enabled and it.complete and it.kind == "commodity" then
            candidate = buyPlan(rule, it)
            if not candidate and strategyAllowsSell and rule.sellEnabled and rule.sellBatch > 0 and rule.maxListed > it.owned then
                local price = sellPrice(rule, it)
                if price then
                    local _, location, stack = bagItems(rule.itemId, true)
                    local qty = math.min(rule.sellBatch, rule.maxListed - it.owned, stack)
                    if location and qty > 0 then candidate = { kind = "sell", itemId = rule.itemId, qty = qty, price = price, generation = S.generation } end
                end
            end
        end
        if candidate and epoch() - it.at >= 0 and epoch() - it.at <= 15 then
            S.pending = candidate
            break
        end
        local wantsBuy = rule.buyEnabled and rule.buyMax > 0 and rule.buyBatch > 0 and rule.buyCap > runBought(rule.itemId)
            and DB.config.budget > runSpent()
        local wantsSell = rule.sellEnabled and rule.sellBatch > 0 and rule.maxListed > it.owned and it.bag > 0
            and (not rule.strategyEnabled or it.strategyState == "unknown")
        if not refresh and rule.enabled and it.kind == "commodity" and (candidate or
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
    local p = S.pending
    if not p or not S.running or not S.ah or S.op or S.send or DB.unknown or DB.transaction then return end
    if S.armed == p.actionId and monotime() > (S.armedUntil or 0) then
        if p.cancelNew then fail("定向撤单ARM已过期，动作未提交，已停止。", false)
        else clearPending(); startTargetScan(p.itemId) end
        return
    end
    if S.armed ~= p.actionId then S.notify = "未ARM，请由桌面准备当前动作后执行。"; return end
    if S.armedSession ~= S.session then fail("ARM会话不匹配，动作未提交。", false); return end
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
    if not p.cancelNew then
        if not rule or not rule.enabled or it.kind ~= "commodity" or not it.complete then clearPending(); return end
        if (p.kind == "buy" or p.kind == "confirm") and (not rule.buyEnabled or rule.buyMax <= 0 or rule.buyBatch <= 0) then clearPending(); return end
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
        if p.qty > rule.buyBatch or p.qty + runBought(p.itemId) > rule.buyCap or runSpent() + p.total > DB.config.budget or p.total > GetMoney() or p.total > rule.buyMax * p.qty then
            fail("确认前额度或限价检查失败，未提交购买。", false); return
        end
        markSubmitted({ kind = "buy", itemId = p.itemId, qty = p.qty, total = p.total, price = p.price, at = epoch() }, function()
            AH.ConfirmCommoditiesPurchase(p.itemId, p.qty, nil)
        end)
    elseif p.kind == "sell" then
        it.bag = bagItems(p.itemId, false)
        if not strategyDecision(rule, it) then clearPending(); planAction(); return end
        local _, location, stack = bagItems(p.itemId, true)
        local qty = math.min(p.qty, stack, rule.sellBatch, math.max(0, rule.maxListed - ownQuantity(p.itemId)))
        if not location or qty < 1 then clearPending(); startTargetScan(p.itemId); return end
        if AH.GetItemCommodityStatus(location) ~= Enum.ItemCommodityStatus.Commodity then fail("背包物品未被接口确认是商品，未发布。", false); return end
        local price = sellPrice(rule, it)
        if not price then clearPending(); planAction(); return end
        local deposit = AH.CalculateCommodityDeposit(p.itemId, 1, qty)
        if not deposit or deposit > GetMoney() then fail("发布押金未知或金币不足，未发布。", false); return end
        local baseline = {}
        for _, row in ipairs(S.owned) do if row.itemId == p.itemId and row.status == 0 then baseline[tostring(row.auctionId)] = row.quantity end end
        markSubmitted({ kind = "sell", itemId = p.itemId, qty = qty, price = price, baseline = baseline, at = epoch() }, function()
            AH.PostCommodity(location, 1, qty, price)
        end)
    elseif p.kind == "cancel" then
        if not p.cancelNew then fail("自动撤单已禁用，未执行。", false); return end
        local row = S.ownedByID[p.auctionId]
        if not row or row.status ~= 0 or row.itemId ~= p.itemId then clearPending(); startTargetScan(p.itemId); return end
        local unit = row.unitPrice
        if p.cancelNew then
            if not newPostRow(p.auctionId) or p.postActionId ~= S.lastPost.actionId then fail("定向撤单白名单已失效，未撤单。", false); return end
            if monotime() - p.validatedAt > 15 then fail("定向撤单核验超过15秒，动作未提交，已停止。", false); return end
        end
        local cost = AH.GetCancelCost(p.auctionId)
        if not cost or cost > GetMoney() then fail("下架费用未知或金币不足，未下架。", false); return end
        markSubmitted({ kind = "cancel", cancelNew = p.cancelNew, itemId = p.itemId, qty = row.quantity, price = unit, auctionId = p.auctionId, at = epoch() }, function()
            AH.CancelAuction(p.auctionId)
        end)
    end
end
local function pause()
    if S.op and S.op.kind == "quote" then resultFor(S.op.intent.actionId, "not_sent") end
    clearPending()
    if DB.run then DB.run.runningIntent = false end
    S.running, S.nextScan = false, 0
    if not DB.transaction then S.op, S.send, S.scanActive = nil, nil, false; S.phase = DB.unknown and "error" or "idle" end
    S.notify = DB.unknown and "结果未知，人工核验后才能重置；重置会清除未决标记和额度。" or "已暂停；未提交动作已取消。"
end
local function parseConfig(fields)
    if #fields ~= 6 and #fields ~= 7 then return nil, "CONFIG字段数量错误。" end
    local interval, budget = integer(fields[4], 30, 86400), integer(fields[5], 0, 100000000)
    local intervalMax = interval
    if #fields == 7 then intervalMax = integer(fields[7], 30, 86400) end
    if not interval or not budget or not intervalMax or intervalMax < interval then return nil, "扫描周期或预算不合法。" end
    local raw, rules, seen = fields[6] == "" and {} or split(fields[6], ";"), {}, {}
    if #raw > 30 then return nil, "规则最多30条。" end
    local names = { "itemId", "buyMax", "buyBatch", "buyCap", "sellMin", "sellFallback", "sellBatch", "maxListed", "cancelBelow", "cancelUndercut", "enabled", "buyEnabled", "sellEnabled", "sellMode", "minSellers", "minQuantity", "filterEnabled", "strategyEnabled", "strategyThreshold" }
    for _, text in ipairs(raw) do
        local values, rule = split(text, ","), {}
        if #values ~= 10 and #values ~= 17 and #values ~= 19 then return nil, "每条规则必须为19个整数（兼容旧10/17字段）。" end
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
        if #values == 19 then rule.strategyEnabled = rule.strategyEnabled == 1 end
        migrateRule(rule)
        if seen[rule.itemId] then return nil, "物品ID重复。" end
        seen[rule.itemId], rules[#rules + 1] = true, rule
    end
    return { interval = interval, interval_max = intervalMax, budget = budget, rules = rules }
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
    if request == S.ack then return end
    if action == "ARM" then
        if (background and #fields ~= 6) or (not background and #fields ~= 4 and #fields ~= 6) then S.error = "后台ARM必须包含会话和挑战值。"; return end
    elseif action ~= "CONFIG" and #fields ~= ((action == "CANCELNEW" or action == "RESUME") and 4 or 3) then S.error = "命令字段数量错误。"; return end
    if action == "CONFIG" then
        local config, err = parseConfig(fields)
        if not config then S.error, S.notify = err, err; return end
        if DB.transaction then S.error = "交易结果待确认，配置未变更。"; return end
        if DB.unknown then S.error = "交易结果未知，配置未变更。"; return end
        if S.op and S.op.kind == "quote" then
            resultFor(S.op.intent.actionId, "not_sent")
            S.op = nil
        end
        DB.config = config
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
        if DB.unknown or DB.transaction then S.error = "存在未决交易，须人工核验后在暂停状态重置。"; return end
        if not DB.run or DB.run.startRequest ~= request then
            beginRun(request)
            S.readRecoveryCount, S.readDeferredUntil, S.readRetryAt, S.readResume = 0, nil, nil, nil
            S.running, S.error = true, ""
            startScan(true)
        end
    elseif action == "RESUME" then
        if not validRun(DB.run) or fields[4] ~= DB.run.id or DB.run.runningIntent == false then
            S.error = "恢复轮次不匹配或本轮已明确结束，未重置额度。"; return
        end
        if DB.unknown or DB.transaction then S.error = "未决交易须先只读核验，禁止恢复交易。"; return end
        local recoverError = S.running and S.phase == "error"
        if recoverError then abandonRead("正在恢复未提交查询。") end
        if not S.running or recoverError then
            if S.pending or S.op or S.send or S.scanActive then S.error = "当前操作尚未结束，未恢复。"; return end
            S.running, S.error, DB.run.runningIntent = true, "", true
            S.readResume = false
            startScan(true)
        end
        S.notify = "已恢复原运行轮次；累计买入额度与查询周期保留。"
    elseif action == "PAUSE" then pause()
    elseif action == "SCAN" then
        if DB.unknown or DB.transaction then S.error = "未决交易状态下禁止新扫描。"; return end
        S.readRecoveryCount, S.readDeferredUntil, S.readRetryAt, S.readResume = 0, nil, nil, nil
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
beginBootstrap = function()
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
    if not S.bootstrapActive then return end
    if monotime() >= S.bootstrapDeadline or monotime() >= S.bootstrapMaxUntil then discardBootstrap("bootstrap_timeout"); return end
    local focus, supported = currentInputFocus()
    if not supported or focus then discardBootstrap("bootstrap_focus_busy"); return end
    if #S.bootstrapBuffer >= 128 then discardBootstrap("bootstrap_overflow"); return end
    S.bootstrapBuffer[#S.bootstrapBuffer + 1] = bit
    S.bootstrapDeadline = math.min(S.bootstrapMaxUntil, monotime() + 3)
end
finishBootstrap = function()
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
    local proxies = {}
    for role, callback in pairs({ action = executeAction, command = beginBootstrap, diagnostic = exportData, bootstrapZero = function() appendBootstrap(0) end, bootstrapOne = function() appendBootstrap(1) end, bootstrapCommit = finishBootstrap }) do
        local fn = callback
        local publishAfter = role == "action" or role == "diagnostic"
        local b = CreateFrame("Button", "WAA_Background_" .. role, UIParent)
        b:SetSize(1, 1); b:SetPoint("TOPLEFT", UIParent, "TOPLEFT", -8, 8); b:SetAlpha(0); b:RegisterForClicks("LeftButtonUp")
        b:SetScript("OnClick", function() guarded(fn); if publishAfter then guarded(publishTelemetry) end end)
        proxies[role] = b
    end
    local function configureKeys(fallback)
        ClearOverrideBindings(bindingOwner)
        local map = fallback and S.keys.fallback or { action = "F13", command = "F14", diagnostic = "F15", bootstrapZero = "F16", bootstrapOne = "F17", bootstrapCommit = "F18" }
        local explicitFailure, uncertain = false, false
        for role, key in pairs(map) do
            local ok, result = pcall(SetOverrideBindingClick, bindingOwner, true, key, proxies[role]:GetName(), "LeftButton")
            S.bindings[key] = { callOk = ok, accepted = ok and result == true, returned = not ok and "error" or result == true and "true" or result == false and "false" or "nil", returnType = type(result) }
            if not ok or result == false then explicitFailure = true elseif result ~= true then uncertain = true end
        end
        S.keys.action, S.keys.command, S.keys.diagnostic = map.action, map.command, map.diagnostic
        S.keys.bootstrapZero, S.keys.bootstrapOne, S.keys.bootstrapCommit = map.bootstrapZero, map.bootstrapOne, map.bootstrapCommit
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
    if S.receiving and now >= S.receiverDeadline then closeReceiver("timeout") end
    local falling = IsFalling() and true or false
    if S.wasFalling == false and falling and S.ah and not DB.transaction and not S.op and not S.send and not S.scanActive and not S.pending then
        event("movement_observed", 0, 1, 0, "检测到离地（IsFalling）；拍卖行仍开；epoch=" .. epoch())
    end
    S.wasFalling = falling
    if S.verify then
        local verify = S.verify
        if verify.transaction ~= DB.transaction then S.verify = nil
        elseif now >= verify.deadline then fail("发布后只读核验超过8秒，保留未决交易等待人工检查。", true)
        elseif verify.nextAttempt and now >= verify.nextAttempt and not S.op and not S.send then
            verify.attempts, verify.nextAttempt = verify.attempts + 1, nil
            requestOwned("verify")
        end
    end
    if S.send and now > S.send.untilTime then
        if DB.transaction or not recoverRead("接口节流等待超时，稍后重新只读查价。") then fail("接口节流等待超时，停止本轮。", DB.transaction ~= nil) end
    elseif S.send and not S.op and (DB.transaction or now >= (S.manualUntil or 0)) and canSend() then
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
        if DB.transaction or not readOnly or not recoverRead("等待只读查询结果超时，稍后重新查价。") then
            fail("等待服务器结果超时，已停止；不会自动重发交易。", DB.transaction ~= nil)
        end
    end
    if S.pending and S.pending.kind == "confirm" and (now - S.pending.quotedAt > 15 or not quoteActive()) then
        DB.scheduleAfter = S.pending.itemId
        clearPending(); S.notify = "商品报价已过期，重新只读扫描。"; startScan()
    end
    if S.pending and S.pending.cancelNew and now - S.pending.validatedAt > 15 then fail("定向撤单核验超过15秒，动作未提交，已停止。", false) end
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
    if visible then
        S.closedActionId = nil
        if S.running and not DB.unknown then startScan(true) end
    elseif DB.transaction then fail("交易等待期间拍卖行关闭。", true)
    else
        local closedActionId = S.running and not DB.unknown and S.pending and S.pending.actionId or nil
        if S.op and S.op.kind == "quote" then resultFor(S.op.intent.actionId, "not_sent") end
        clearPending()
        S.closedActionId = closedActionId
        S.ownedComplete = false
        for _, rule in ipairs(DB.config.rules) do invalidateMarket(item(rule.itemId), not rule.enabled) end
        S.op, S.send, S.scanActive, S.phase = nil, nil, false, "wait"; S.notify = S.running and "拍卖行已关闭，等待重新打开；未提交动作已取消。" or "拍卖行已关闭，未提交动作已取消。"
    end
end
local function onEvent(eventName, ...)
    if eventName == "ADDON_LOADED" then
        if ... ~= ADDON then return end
        WoWAuctionAssistDB = type(WoWAuctionAssistDB) == "table" and WoWAuctionAssistDB or {}
        DB = WoWAuctionAssistDB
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
        pruneSaleEvidence()
        if DB.scanCycle then ensureScanCycle(false) end
        if DB.transaction then DB.unknown = true end
        if DB.unknown then S.phase, S.error, S.notify = "error", "上次交易结果未知。", "禁止运行；人工核验后暂停重置会清除未决标记和额度。" end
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
    if eventName == "GET_ITEM_INFO_RECEIVED" then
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
            if not item(p.itemId).complete then
                DB.scheduleAfter = p.itemId
                resultFor(p.actionId, "not_sent")
                S.op = nil
                S.notify = "报价期间自有挂单或配置变化，旧行情已失效；重新只读查价。"
                if S.running then startScan() end
                return
            end
            if not rule or not rule.enabled or not rule.buyEnabled or rule.buyMax <= 0 or rule.buyBatch <= 0 or p.qty > rule.buyBatch or p.generation ~= S.generation or not whole(totalPrice, 1, p.total) or totalPrice > rule.buyMax * p.qty or runSpent() + totalPrice > DB.config.budget or totalPrice > GetMoney() or not whole(unitPrice, 1, rule.buyMax) then
                fail("商品报价超出扫描总价、限价或预算，未购买。", false); return
            end
            if not quoteActive() then fail("商品报价已过期或有效期未知，未购买。", false); return end
            resultFor(p.actionId, "prepared")
            p.kind, p.total, p.price, p.quotedAt = "confirm", totalPrice, math.ceil(totalPrice / p.qty), monotime()
            S.op, S.phase, S.notify = nil, "ready", "商品报价已核对；15秒内等待确认点击。"
            setPending(p)
            event("quote_ready", p.itemId, p.qty, p.price, "总价 " .. totalPrice .. " 铜")
        end
    elseif eventName == "COMMODITY_PRICE_UNAVAILABLE" then
        if S.op and S.op.kind == "quote" then fail("商品报价不可用，未购买。", false) end
    elseif eventName == "COMMODITY_PURCHASE_SUCCEEDED" then
        local id = ...
        if S.op and S.op.kind == "buy" and DB.transaction and (id == nil or id == DB.transaction.itemId) then successTransaction("服务器已确认商品买入。") end
    elseif eventName == "COMMODITY_PURCHASE_FAILED" then
        if S.op and S.op.kind == "buy" then fail("服务器报告商品购买失败，保留现场待核验。", true) end
    elseif eventName == "AUCTION_HOUSE_AUCTION_CREATED" then
        if S.op and S.op.kind == "sell" and DB.transaction then
            local createdId = ...
            if type(createdId) == "number" and createdId > 0 then DB.transaction.createdAuctionId = createdId end
            S.op = nil; beginSellVerification()
        end
    elseif eventName == "AUCTION_CANCELED" then
        if S.op and S.op.kind == "cancel" and DB.transaction then S.op = nil; requestOwned("verify") end
    elseif eventName == "AUCTION_MULTISELL_FAILURE" then
        if DB.transaction then fail("发布接口失败，保留未决标记待核验。", true) end
    elseif eventName == "UI_ERROR_MESSAGE" then
        local code = ...
        if S.op and (S.op.kind == "quote" or DB.transaction) then fail("游戏报告接口错误（代码 " .. tostring(code) .. "）。", DB.transaction ~= nil) end
    end
end
local frame = CreateFrame("Frame")
for _, name in ipairs({ "ADDON_LOADED", "GET_ITEM_INFO_RECEIVED", "AUCTION_HOUSE_SHOW", "AUCTION_HOUSE_CLOSED", "PLAYER_INTERACTION_MANAGER_FRAME_SHOW", "PLAYER_INTERACTION_MANAGER_FRAME_HIDE", "OWNED_AUCTIONS_UPDATED", "COMMODITY_SEARCH_RESULTS_UPDATED", "COMMODITY_SEARCH_RESULTS_ADDED", "ITEM_SEARCH_RESULTS_UPDATED", "ITEM_SEARCH_RESULTS_ADDED", "COMMODITY_PRICE_UPDATED", "COMMODITY_PRICE_UNAVAILABLE", "COMMODITY_PURCHASE_SUCCEEDED", "COMMODITY_PURCHASE_FAILED", "AUCTION_HOUSE_AUCTION_CREATED", "AUCTION_CANCELED", "AUCTION_MULTISELL_FAILURE", "UI_ERROR_MESSAGE" }) do frame:RegisterEvent(name) end
frame:SetScript("OnEvent", function(_, name, ...) guarded(onEvent, name, ...) end)
