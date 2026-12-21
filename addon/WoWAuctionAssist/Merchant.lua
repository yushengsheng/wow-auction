-- One explicit request submits one quantity; all subsequent work only observes.
local Merchant = {}
_G.WAA_Merchant = Merchant
local IDS = {[3371]=true, [3372]=true, [8925]=true, [18256]=true}
local MAX_COPPER, MAX_REQUESTS, MAX_RECEIPTS = 9007199254740991, 4096, 1024
local TIMEOUT, POLL = 8, 0.1
local state = {status="idle", request="", scanId="", revision=0, wallet=0,
    items={}, receipts={}, error=""}
local database, pending, scanned, scanSession, scanMerchant
local opened, generation, scanNumber = nil, 0, 0
local requests, requestOrder = {}, {}

local function plain(value)
    if type(issecretvalue) ~= "function" then return true end
    local ok, hidden = pcall(issecretvalue, value)
    return ok and not hidden
end

local function integer(value, low, high)
    return plain(value) and type(value) == "number" and value == value
        and value >= low and value <= high and value == math.floor(value)
end

local function text(value, limit)
    return plain(value) and type(value) == "string" and #value > 0 and #value <= limit
        and not value:find("[%z\1-\31\127]") and value or nil
end

local function safe(fn, ...)
    if type(fn) ~= "function" then return nil end
    local ok, a, b, c, d, e, f, g = pcall(fn, ...)
    if ok then return a, b, c, d, e, f, g end
end

local function numberField(value, low, high)
    if type(value) ~= "string" or #value > 16 or not value:match("^%d+$") then return nil end
    local n = tonumber(value)
    return integer(n, low, high) and n or nil
end

function Merchant.is_open()
    if opened == false then return false end
    local frame = _G.MerchantFrame
    if frame and type(frame.IsShown) == "function" then
        return safe(frame.IsShown, frame) == true
    end
    return opened == true
end

function Merchant.busy() return pending ~= nil end

local function identity()
    if not Merchant.is_open() then return nil end
    local guid = text(safe(UnitGUID, "npc"), 96)
    if guid and guid:match("^[%w_-]+$") then return tostring(generation) .. ":" .. guid end
end

local function wallet()
    local money = safe(GetMoney)
    return integer(money, 0, MAX_COPPER) and money or nil
end

local function serverTime()
    local at = safe(GetServerTime)
    return integer(at, 1, 10^15) and at or nil
end

local function inventory()
    if not C_Container or type(C_Container.GetContainerNumSlots) ~= "function"
        or type(C_Container.GetContainerItemInfo) ~= "function" then return nil end
    local last = integer(NUM_BAG_SLOTS, 0, 8) and NUM_BAG_SLOTS or 4
    local extra = Constants and Constants.InventoryConstants and Constants.InventoryConstants.NumReagentBagSlots
    if integer(extra, 0, 2) then last = last + extra end
    local result = {counts={}, stacks={}, empty=0}
    for bag = 0, last do
        local slots = safe(C_Container.GetContainerNumSlots, bag)
        if not integer(slots, 0, 200) then return nil end
        local free, family = safe(C_Container.GetContainerNumFreeSlots, bag)
        local empty = 0
        for slot = 1, slots do
            local ok, item = pcall(C_Container.GetContainerItemInfo, bag, slot)
            if not ok or not plain(item) or (item ~= nil and type(item) ~= "table") then return nil end
            if type(C_Container.GetContainerItemID) == "function" then
                local idOK, id = pcall(C_Container.GetContainerItemID, bag, slot)
                if not idOK or not plain(id) or (item and not plain(item.itemID))
                    or id ~= (item and item.itemID) then return nil end
            end
            if item then
                local id, count = item.itemID, item.stackCount
                if not integer(id, 1, 2147483647) or not integer(count, 1, 1000000000)
                    or not plain(item.isLocked) or type(item.isLocked) ~= "boolean" then return nil end
                result.counts[id] = (result.counts[id] or 0) + count
                if IDS[id] and not item.isLocked then
                    result.stacks[id] = result.stacks[id] or {}
                    result.stacks[id][#result.stacks[id] + 1] = count
                end
            else empty = empty + 1 end
        end
        if integer(free, 0, slots) and integer(family, 0, 2147483647) and family == 0 then
            result.empty = result.empty + math.min(free, empty)
        end
    end
    return result
end

local function capacity(bags, id, maxStack)
    local count = bags.empty * maxStack
    for _, size in ipairs(bags.stacks[id] or {}) do count = count + math.max(0, maxStack - size) end
    return count
end

local function merchantItemInfo(slot)
    if C_MerchantFrame and type(C_MerchantFrame.GetItemInfo) == "function" then
        local value = safe(C_MerchantFrame.GetItemInfo, slot)
        if not plain(value) or type(value) ~= "table" then return nil end
        return value.name, value.price, value.stackCount, value.numAvailable, value.hasExtendedCost
    end
    local name, _, price, quantity, available, _, extended = safe(GetMerchantItemInfo, slot)
    return name, price, quantity, available, extended
end

local function readCatalog()
    local owner, money, bags = identity(), wallet(), inventory()
    if not owner or money == nil or not bags then return nil, "merchant_api_unavailable" end
    local total = safe(GetMerchantNumItems)
    if not integer(total, 0, 1000) then return nil, "merchant_api_unavailable" end
    local rows, found = {}, {}
    for slot = 1, total do
        local link = text(safe(GetMerchantItemLink, slot), 4096)
        local id = link and tonumber(link:match("item:(%d+)"))
        if id and IDS[id] then
            local name, price, quantity, available, extended = merchantItemInfo(slot)
            if not plain(extended) then return nil, "merchant_item_unavailable" end
            if extended ~= true then
                local maxStack = safe(GetMerchantItemMaxStack, slot)
                if not text(name, 1024) or not integer(price, 1, 1000000000000)
                    or not integer(quantity, 1, 1000000) or not integer(available, -1, 1000000000)
                    or not integer(maxStack, 1, 1000000) then return nil, "merchant_item_unavailable" end
                if extended ~= false then return nil, "merchant_currency_unknown" end
                if found[id] then return nil, "merchant_item_ambiguous" end
                found[id] = true
                rows[#rows + 1] = {itemId=id, name=name, priceCopper=price, bundleQuantity=quantity,
                    maxStack=maxStack, available=available, bag=bags.counts[id] or 0, slot=slot}
            end
        end
    end
    if owner ~= identity() then return nil, "merchant_changed" end
    return {owner=owner, wallet=money, items=rows, bags=bags}
end

local function apply(value)
    state.items, state.wallet = value.items, value.wallet
    state.revision = state.revision + 1
end

local function receipt(tx, status, cost, reason)
    for _, old in ipairs(state.receipts) do if old.request == tx.request then return end end
    -- Older interrupted purchases have no submission time. Keep the pending
    -- record until the server can timestamp their unknown outcome.
    local at = tx.at or serverTime()
    if not at then return end
    state.receipts[#state.receipts + 1] = {request=tx.request, sourceSession=tx.sourceSession,
        itemId=tx.itemId, name=tx.name, qty=tx.qty, costCopper=cost or 0,
        at=at,
        status=status, error=reason or "", fingerprint=tx.fingerprint}
    if database then database.merchantPending = nil end
end

function Merchant.bind(value)
    if type(value) ~= "table" then error("merchant_database_invalid") end
    local saved, remembered = value.merchantReceipts or {}, value.merchantRequests or {}
    if type(saved) ~= "table" or #saved > MAX_RECEIPTS or type(remembered) ~= "table" then
        error("merchant_receipts_invalid")
    end
    local unique = {}
    for _, old in ipairs(saved) do
        if type(old) ~= "table" or not text(old.request, 128) or unique[old.request]
            or not text(old.sourceSession, 128) or not IDS[old.itemId]
            or not text(old.name, 1024) or not integer(old.qty, 1, 1000000)
            or not integer(old.costCopper, 0, MAX_COPPER) or not integer(old.at, 0, MAX_COPPER)
            or (old.status ~= "confirmed" and old.status ~= "unknown")
            or old.status == "unknown" and old.costCopper ~= 0 then error("merchant_receipts_invalid") end
        unique[old.request] = true
    end
    local count = 0
    for request, record in pairs(remembered) do
        count = count + 1
        if count > MAX_REQUESTS or not text(request, 128) or type(record) ~= "table"
            or not text(record.fingerprint, 2048) or type(record.ok) ~= "boolean"
            or type(record.error) ~= "string" then error("merchant_requests_invalid") end
    end
    local order, ordered = value.merchantRequestOrder or {}, {}
    if type(order) ~= "table" or #order > MAX_REQUESTS then error("merchant_requests_invalid") end
    for _, request in ipairs(order) do
        if type(request) ~= "string" or not remembered[request] or ordered[request] then
            error("merchant_requests_invalid")
        end
        ordered[request] = true
    end
    if value.merchantRequestOrder == nil then
        for request in pairs(remembered) do order[#order + 1] = request end
        table.sort(order)
    elseif #order ~= count then error("merchant_requests_invalid") end
    local serial = value.merchantScanNumber or 0
    if not integer(serial, 0, MAX_COPPER - 1) then error("merchant_scan_number_invalid") end
    database, state.receipts, requests, requestOrder, scanNumber = value, saved, remembered, order, serial
    value.merchantReceipts, value.merchantRequests, value.merchantRequestOrder = saved, remembered, order
    if value.merchantPending then
        local old = value.merchantPending
        if type(old) ~= "table" or not text(old.request, 128) or not text(old.sourceSession, 128)
            or not IDS[old.itemId] or not text(old.name, 1024) or not integer(old.qty, 1, 1000000)
            or (old.at ~= nil and not integer(old.at, 1, 10^15))
            or #saved >= MAX_RECEIPTS then error("merchant_pending_invalid") end
        receipt(old, "unknown", 0, "session_changed")
    end
end

local function finish(status, cost, reason, money, bags)
    local tx = pending
    if not tx then return end
    pending = nil
    receipt(tx, status, cost, reason)
    state.request, state.error = tx.request, reason or ""
    scanned = false
    state.status = status == "confirmed" and "complete" or "unknown"
    if money then state.wallet = money end
    if bags then for _, row in ipairs(state.items) do row.bag = bags.counts[row.itemId] or 0 end end
    state.revision = state.revision + 1
end

function Merchant.stop(reason)
    scanned = false
    if pending then pending.stopped = true; pending.stopReason = text(reason, 1024) or "stopped"
    else state.status, state.error = "stopped", text(reason, 1024) or "stopped" end
end

function Merchant.command(request, action, fields, context)
    local record
    local requestLimit = (action == "VIALBUY" or action == "VIALACK") and 128 or 64
    local function reject(reason)
        if record then record.ok, record.error = false, reason end
        if not pending then state.request, state.status = text(request, requestLimit) or "", "error" end
        state.error = reason
        return false
    end
    if not text(request, requestLimit) or not request:match("^[%w_-]+$")
        or type(fields) ~= "table" or type(context) ~= "table"
        or not integer(context.now, 0, MAX_COPPER) and not (type(context.now) == "number"
            and context.now == context.now and context.now >= 0 and context.now < MAX_COPPER)
        or not text(context.session, 128) then return reject("invalid_command") end
    if fields[1] ~= "WAA1" or fields[2] ~= request or fields[3] ~= action
        or (action ~= "VIALSCAN" and action ~= "VIALBUY" and action ~= "VIALACK")
        or #fields ~= (action == "VIALSCAN" and 3 or action == "VIALACK" and 5 or 9) then return reject("invalid_command") end
    for _, field in ipairs(fields) do if type(field) ~= "string" or #field > 256 then return reject("invalid_command") end end
    local fingerprint = context.session .. "|" .. table.concat(fields, "|")
    for _, old in ipairs(state.receipts) do
        if old.request == request then
            if old.fingerprint ~= fingerprint then return reject("request_conflict") end
            return true
        end
    end
    local previous = requests[request]
    if previous then
        if previous.fingerprint ~= fingerprint then return reject("request_conflict") end
        if not previous.ok then return reject(previous.error) end
        return true
    end
    record = {fingerprint=fingerprint, ok=false, error="not_sent"}
    requests[request] = record
    requestOrder[#requestOrder + 1] = request
    if #requestOrder > MAX_REQUESTS then requests[table.remove(requestOrder, 1)] = nil end
    if action == "VIALACK" then
        if not text(fields[4], 128) or fields[4]:find("[^ -~]")
            or not text(fields[5], 128) or not fields[5]:match("^[%w_-]+$") then return reject("invalid_command") end
        for index, old in ipairs(state.receipts) do
            if old.sourceSession == fields[4] and old.request == fields[5] then
                if old.status ~= "confirmed" then return reject("receipt_unconfirmed") end
                table.remove(state.receipts, index)
                state.revision = state.revision + 1
                break
            end
        end
        record.ok, record.error = true, ""
        return true
    end
    if context.blocked or pending then return reject("busy") end
    if database and database.merchantPending then
        receipt(database.merchantPending, "unknown", 0, "session_changed")
        if database.merchantPending then return reject("merchant_api_unavailable") end
    end
    if not Merchant.is_open() then return reject("merchant_closed") end
    local fresh, err = readCatalog()
    if not fresh then return reject(err) end
    if action == "VIALSCAN" then
        if #context.session > 55 then return reject("session_too_long") end
        if scanNumber >= MAX_COPPER - 1 then return reject("scan_number_exhausted") end
        scanNumber = scanNumber + 1
        if database then database.merchantScanNumber = scanNumber end
        scanSession, scanMerchant, scanned = context.session, fresh.owner, true
        local sessionKey = context.session:gsub(".", function(c) return string.format("%02x", string.byte(c)) end)
        state.request, state.scanId = request, "v" .. sessionKey .. "_" .. string.format("%.0f", scanNumber)
        state.status, state.error = "ready", ""
        apply(fresh)
        record.ok, record.error = true, ""
        return true
    end
    local id, qty = numberField(fields[5], 1, 2147483647), numberField(fields[6], 1, 1000000)
    local price, bundle = numberField(fields[7], 1, 1000000000000), numberField(fields[8], 1, 1000000)
    local maxCost = numberField(fields[9], 0, MAX_COPPER)
    if request ~= fields[4] then return reject("request_scan_mismatch") end
    if not scanned or fields[4] ~= state.scanId or scanSession ~= context.session then return reject("scan_changed") end
    if fresh.owner ~= scanMerchant then scanned = false; return reject("merchant_changed") end
    if not id or not IDS[id] or not qty or not price or not bundle or not maxCost then return reject("invalid_target") end
    local target, original
    for _, row in ipairs(fresh.items) do if row.itemId == id then target = row end end
    for _, row in ipairs(state.items) do if row.itemId == id then original = row end end
    if not target or not original or target.priceCopper ~= price or target.bundleQuantity ~= bundle
        or original.priceCopper ~= price or original.bundleQuantity ~= bundle
        or original.slot ~= target.slot or original.maxStack ~= target.maxStack then return reject("merchant_item_changed") end
    if qty > target.maxStack then return reject("quantity_exceeds_stack") end
    if target.available ~= -1 and target.available < qty then return reject("insufficient_stock") end
    local numerator = price * qty
    if not integer(numerator, 1, MAX_COPPER) then return reject("cost_overflow") end
    local low, high = math.floor(numerator / bundle), math.ceil(numerator / bundle)
    if high > maxCost then return reject("max_cost_exceeded") end
    if fresh.wallet < high then return reject("insufficient_money") end
    if capacity(fresh.bags, id, target.maxStack) < qty then return reject("bags_full") end
    if type(BuyMerchantItem) ~= "function" then return reject("merchant_buy_api_unavailable") end
    if #state.receipts >= MAX_RECEIPTS then return reject("receipt_limit") end
    if identity() ~= scanMerchant then scanned = false; return reject("merchant_changed") end
    local at = serverTime()
    if not at then return reject("merchant_api_unavailable") end
    scanned = false
    pending = {request=request, sourceSession=context.session, fingerprint=fingerprint, owner=fresh.owner, at=at,
        itemId=id, name=target.name, qty=qty, beforeBag=fresh.bags.counts[id] or 0,
        beforeMoney=fresh.wallet, minCost=low, maxCost=high, deadline=context.now + TIMEOUT, next=context.now}
    if database then
        database.merchantPending = {request=request, sourceSession=context.session, fingerprint=fingerprint,
            itemId=id, name=target.name, qty=qty, at=at}
    end
    apply(fresh)
    state.request, state.status, state.error = request, "buying", ""
    record.ok, record.error = true, ""
    local ok = pcall(BuyMerchantItem, target.slot, qty)
    if not ok then pending.stopped, pending.stopReason = true, "merchant_buy_error" end
    return true
end

function Merchant.tick(now)
    local tx = pending
    if not tx or type(now) ~= "number" or now ~= now or now < tx.next then return end
    tx.next = now + POLL
    local money, bags = wallet(), inventory()
    if money ~= nil and bags then
        local gained, paid = (bags.counts[tx.itemId] or 0) - tx.beforeBag, tx.beforeMoney - money
        if gained == tx.qty and paid >= tx.minCost and paid <= tx.maxCost then
            finish("confirmed", paid, "", money, bags); return
        end
    end
    if now >= tx.deadline then finish("unknown", 0, tx.stopReason or "purchase_timeout", money, bags) end
end

function Merchant.on_event(event, ...)
    if event == "MERCHANT_SHOW" then
        generation, opened, scanned = generation + 1, true, false
        if pending then pending.stopped, pending.stopReason = true, "merchant_changed" end
    elseif event == "MERCHANT_CLOSED" or event == "PLAYER_LEAVING_WORLD" then
        opened = false
        Merchant.stop("merchant_closed")
    elseif event == "PLAYER_MONEY" or event == "BAG_UPDATE_DELAYED" or event == "BAG_UPDATE"
        or event == "MERCHANT_UPDATE" or event == "UI_ERROR_MESSAGE" then
        if pending then pending.next = 0 end
    end
end

function Merchant.snapshot(arr)
    local rows, receipts = arr(), arr()
    for _, row in ipairs(state.items) do
        rows[#rows + 1] = {itemId=row.itemId, name=row.name, priceCopper=row.priceCopper,
            bundleQuantity=row.bundleQuantity, maxStack=row.maxStack, available=row.available, bag=row.bag}
    end
    for _, old in ipairs(state.receipts) do
        receipts[#receipts + 1] = {request=old.request, sourceSession=old.sourceSession, itemId=old.itemId,
            name=old.name, qty=old.qty, costCopper=old.costCopper, at=old.at, status=old.status, error=old.error}
    end
    return {version=1, open=Merchant.is_open(), status=state.status, request=state.request,
        scanId=state.scanId, merchantKey=scanMerchant or "", revision=state.revision,
        wallet=state.wallet, items=rows, receipts=receipts, error=state.error}
end
