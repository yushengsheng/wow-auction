-- Bounded polling and rescanning adapted from Postage v1.5.25 (MIT),
-- https://github.com/DrKlampz/Postage/tree/30c71cbbeddb40b90748dff0509cd9a51933cf35
-- Copyright (c) 2026 David. See the accompanying Postage MIT notice.
-- Only an accepted MAILTAKE/MAILMONEY command may submit one retrieval.
local Mail = {}
_G.WAA_Mailbox = Mail

local MAX_ROWS, MAX_MAILS, MAX_TAKE_REQUESTS, MAX_SCAN_REQUESTS = 2000, 2000, 4096, 32
local MAX_COPPER, MAX_RECEIPTS = 9007199254740991, 128
local TIMEOUT, POLL = 8, 0.1
local state = {status="idle", request="", scanId="", revision=0, loaded=0,
    total=0, complete=false, rows={}, error="", receipts={},
    money={totalCopper=0, saleCopper=0, rows={}}}
local generation, scanNumber, seenCount = 0, 0, 0
local scanning, pending, current, opened, scanSession
local ready = false
local seen = {}
local scans, scanOrder = {}, {}
local database
local deposits = {}

local function integer(value, minimum, maximum)
    return type(value) == "number" and value == value and value >= minimum
        and value <= maximum and value == math.floor(value)
end

local function validTime(value)
    return type(value) == "number" and value == value and value >= 0 and value < 9007199254740991
end

local function numberField(value, minimum, maximum)
    if type(value) ~= "string" or not value:match("^%d+$") then return nil end
    local n = tonumber(value)
    return integer(n, minimum, maximum) and n or nil
end

local function secret(value)
    if type(issecretvalue) ~= "function" then return false end
    local ok, result = pcall(issecretvalue, value)
    return not ok or result == true
end

function Mail.is_open()
    if opened == false then return false end
    local frame = _G.MailFrame
    if frame and type(frame.IsShown) == "function" then
        local ok, shown = pcall(frame.IsShown, frame)
        return ok and shown == true
    end
    return opened == true
end

function Mail.busy() return scanning ~= nil or pending ~= nil end

local function commandPending()
    if not C_Mail or type(C_Mail.IsCommandPending) ~= "function" then return nil end
    local ok, value = pcall(C_Mail.IsCommandPending)
    if ok and type(value) == "boolean" then return value end
end

local function readHeader(index)
    local _, _, _, _, money, cod, _, count, _, _, _, _, gm = GetInboxHeaderInfo(index)
    local valid = not secret(money) and integer(money, 0, MAX_COPPER)
        and not secret(cod) and not secret(count)
        and not secret(gm) and integer(cod, 0, 9007199254740991)
        and (gm == nil or type(gm) == "boolean")
        and (count == nil or integer(count, 0, 16))
    if not valid then return false, false, true, 0, 0, false end
    return true, cod > 0, gm == true, count or 0, money, gm == false
end

local function readInvoice(index)
    if type(GetInboxInvoiceInfo) ~= "function" then return "unknown" end
    local ok, kind, _, _, bid, _, _, _, _, _, _, count = pcall(GetInboxInvoiceInfo, index)
    if not ok or secret(kind) or (kind ~= nil and type(kind) ~= "string") then return "unknown" end
    if kind == "buyer" then
        if secret(bid) or secret(count) or not integer(bid, 1, MAX_COPPER)
            or not integer(count, 1, 1000000000) then return kind end
        return kind, bid, count
    end
    return kind == "seller" and "seller" or "other"
end

local function wallet()
    if type(GetMoney) ~= "function" then return nil end
    local ok, value = pcall(GetMoney)
    if ok and not secret(value) and integer(value, 0, MAX_COPPER) then return value end
end

local function readInbox()
    local result = {rows={}, headers={}, totals={}, loaded=0, total=0, valid=true, truncated=false,
        money={totalCopper=0, saleCopper=0, rows={}}}
    if type(GetInboxNumItems) ~= "function" or type(GetInboxHeaderInfo) ~= "function"
        or type(GetInboxItem) ~= "function" or type(GetInboxItemLink) ~= "function" then
        result.valid = false
        return result
    end
    local ok, loaded, total = pcall(GetInboxNumItems)
    if not ok or secret(loaded) or secret(total) or not integer(loaded, 0, 1000000)
        or not integer(total, loaded, 1000000) then
        result.valid = false
        return result
    end
    result.loaded, result.total = loaded, total
    if loaded > MAX_MAILS then result.truncated = true end
    for mailIndex = 1, math.min(loaded, MAX_MAILS) do
        local headerOK, valid, cod, gm, count, copper, gmKnown = pcall(readHeader, mailIndex)
        if not headerOK or not valid then result.valid = false end
        cod, gm = cod == true, gm == true
        copper = headerOK and valid and copper or 0
        local invoice, bid, invoiceCount = readInvoice(mailIndex)
        result.headers[mailIndex] = {cod=cod, gm=gm, count=headerOK and count or 0,
            copper=copper, invoiceType=invoice, gmKnown=gmKnown == true}
        if copper > 0 then
            local eligible = invoice == "seller" and not cod and not gm and gmKnown == true and count == 0
            result.money.rows[#result.money.rows + 1] = {mail=mailIndex, copper=copper,
                eligible=eligible, invoiceType=invoice, cod=cod, gm=gm}
            if result.money.totalCopper > MAX_COPPER - copper then result.valid = false
            else result.money.totalCopper = result.money.totalCopper + copper end
            if eligible then
                if result.money.saleCopper > MAX_COPPER - copper then result.valid = false
                else result.money.saleCopper = result.money.saleCopper + copper end
            end
        end
        local found = 0
        for slot = 1, 16 do
            local itemOK, name, id, _, quantity, _, _, currency = pcall(GetInboxItem, mailIndex, slot)
            if not itemOK then result.valid = false
            elseif not secret(id) and id ~= nil then
                found = found + 1
                if secret(name) or secret(quantity) or secret(currency)
                    or not integer(id, 1, 2147483647) or not integer(quantity, 1, 1000000000)
                    or type(name) ~= "string" or #name > 1024 then
                    result.valid = false
                else
                    local linkOK, link = pcall(GetInboxItemLink, mailIndex, slot)
                    if not linkOK or secret(link) or type(link) ~= "string" or #link == 0 or #link > 4096 then
                        link = ""
                        if currency ~= true then result.valid = false end
                    end
                    if #result.rows >= MAX_ROWS then result.truncated = true
                    else
                        local purchase = invoice == "buyer"
                        local costKnown = purchase and count == 1 and invoiceCount == quantity and bid ~= nil
                        local costStatus = costKnown and "known" or (purchase or invoice == "unknown") and "unknown" or "not_purchase"
                        result.rows[#result.rows + 1] = {mail=mailIndex, slot=slot, itemId=id,
                            name=name, quantity=quantity, cod=cod,
                            blocked=cod or gm or currency == true or link == "", link=link,
                            invoiceType=purchase and "buyer" or invoice == "unknown" and "unknown" or "other",
                            costStatus=costStatus,
                            costCopper=costKnown and bid or costStatus == "not_purchase" and 0 or nil}
                        result.totals[id] = (result.totals[id] or 0) + quantity
                    end
                end
            elseif secret(id) then result.valid = false end
        end
        if headerOK and integer(count, 0, 16) and count ~= found then result.valid = false end
    end
    result.complete = result.valid and not result.truncated and loaded == total
    return result
end

local function sameRows(a, b)
    if not a or not b or a.loaded ~= b.loaded or a.total ~= b.total
        or a.valid ~= b.valid or a.truncated ~= b.truncated or #a.rows ~= #b.rows then return false end
    for i, row in ipairs(a.rows) do
        local other = b.rows[i]
        for _, key in ipairs({"mail", "slot", "itemId", "name", "quantity", "cod", "blocked", "link", "invoiceType", "costStatus", "costCopper"}) do
            if row[key] ~= other[key] then return false end
        end
    end
    for i, header in ipairs(a.headers) do
        local other = b.headers[i]
        if not other or header.cod ~= other.cod or header.gm ~= other.gm or header.count ~= other.count
            or header.copper ~= other.copper or header.invoiceType ~= other.invoiceType
            or header.gmKnown ~= other.gmKnown then return false end
    end
    return true
end

local function apply(value)
    if not sameRows(current, value) then state.revision = state.revision + 1 end
    current = value
    state.rows, state.loaded, state.total = value.rows, value.loaded, value.total
    state.complete = value.complete == true
    state.money = value.money
end

local function receipt(tx, status, error)
    for _, old in ipairs(state.receipts) do if old.request == tx.request then return end end
    state.receipts[#state.receipts + 1] = {request=tx.request, status=status,
        session=tx.session, kind=tx.kind, itemId=tx.itemId, quantity=tx.quantity,
        copper=status == "confirmed" and tx.copper or 0, costStatus=tx.costStatus,
        costCopper=tx.costCopper, error=error or "", fingerprint=tx.fingerprint}
    if #state.receipts > (database and MAX_RECEIPTS or 32) then table.remove(state.receipts, 1) end
    if database then database.mailPending = nil end
end

function Mail.bind(value)
    if type(value) ~= "table" then error("mail_database_invalid") end
    if value.mailReceipts ~= nil and type(value.mailReceipts) ~= "table" then error("mail_receipts_invalid") end
    if value.mailDeposits ~= nil and type(value.mailDeposits) ~= "table" then error("mail_deposits_invalid") end
    local retained = value.mailReceipts or {}
    for _, old in ipairs(retained) do
        if type(old) ~= "table" or type(old.request) ~= "string" or type(old.session) ~= "string"
            or (old.status ~= "confirmed" and old.status ~= "failed" and old.status ~= "unknown")
            or (old.kind ~= "item" and old.kind ~= "money") then error("mail_receipts_invalid") end
    end
    local retainedDeposits = value.mailDeposits or {}
    for _, old in ipairs(retainedDeposits) do
        if type(old) ~= "table" or type(old.request) ~= "string" or type(old.session) ~= "string"
            or not integer(old.itemId, 1, 2147483647) or not integer(old.quantity, 1, 1000000000)
            or not integer(old.copper, 0, MAX_COPPER)
            or not integer(old.at, 0, MAX_COPPER)
            or (old.status ~= "confirmed" and old.status ~= "unknown")
            or old.status == "unknown" and old.copper ~= 0 then error("mail_deposits_invalid") end
    end
    database, state.receipts, deposits = value, retained, retainedDeposits
    database.mailReceipts = retained
    database.mailDeposits = deposits
    while #retained > MAX_RECEIPTS do table.remove(retained, 1) end
    while #deposits > MAX_RECEIPTS do table.remove(deposits, 1) end
    if database.mailPending then
        local old = database.mailPending
        if type(old) ~= "table" or type(old.request) ~= "string" or type(old.session) ~= "string"
            or (old.kind ~= "item" and old.kind ~= "money") then error("mail_pending_invalid") end
        receipt(old, "unknown", "session_changed")
        database.mailPending = nil
    end
end

function Mail.observe_deposit(tx, session)
    if type(tx) ~= "table" or tx.kind ~= "sell" or tx.sourceSession ~= session
        or not integer(tx.depositCopper, 0, MAX_COPPER)
        or not integer(tx.depositMoneyBefore, tx.depositCopper, MAX_COPPER) then return end
    local after = wallet()
    if after ~= nil and tx.depositMoneyBefore - after == tx.depositCopper then tx.depositPaid = true end
end

function Mail.record_deposit(tx, confirmed, session, now)
    if type(tx) ~= "table" or tx.kind ~= "sell" or type(tx.sourceSession) ~= "string"
        or #tx.sourceSession == 0 or #tx.sourceSession > 128 or type(tx.actionId) ~= "string"
        or #tx.actionId == 0 or #tx.actionId > 128 or not integer(tx.itemId, 1, 2147483647)
        or not integer(tx.qty, 1, 1000000000) then return end
    Mail.observe_deposit(tx, session)
    local known = confirmed == true and tx.depositPaid == true
        and integer(tx.depositCopper, 0, MAX_COPPER)
        and integer(tx.depositMoneyBefore, tx.depositCopper, MAX_COPPER)
    local status, copper = known and "confirmed" or "unknown", known and tx.depositCopper or 0
    now = integer(now, 0, MAX_COPPER) and now or integer(tx.at, 0, MAX_COPPER) and tx.at or 0
    for _, old in ipairs(deposits) do
        if old.session == tx.sourceSession and old.request == tx.actionId then
            if old.itemId ~= tx.itemId or old.quantity ~= tx.qty then
                tx.depositStatus, tx.depositActualCopper = "unknown", nil
                return old
            end
            if old.status ~= "confirmed" and known then
                old.status, old.copper = status, copper
            end
            tx.depositStatus, tx.depositActualCopper = old.status, old.status == "confirmed" and old.copper or nil
            return old
        end
    end
    local receipt = {request=tx.actionId, session=tx.sourceSession, itemId=tx.itemId,
        quantity=tx.qty, copper=copper, status=status, at=now}
    deposits[#deposits + 1] = receipt
    if #deposits > MAX_RECEIPTS then table.remove(deposits, 1) end
    tx.depositStatus, tx.depositActualCopper = status, known and copper or nil
    return receipt
end

local function finish(status, error, value)
    local tx = pending
    pending, scanning = nil, nil
    generation = generation + 1
    if value then apply(value) end
    if tx then state.request = tx.request; receipt(tx, status, error) end
    ready = status == "confirmed"
    state.status = status == "confirmed" and "ready" or "stopped"
    state.error = error or ""
end

function Mail.stop(reason)
    finish("unknown", type(reason) == "string" and reason or "stopped")
end

local function rowKey(row)
    return row.itemId .. ":" .. row.quantity .. ":" .. #row.link .. ":" .. row.link
        .. ":" .. tostring(row.cod) .. ":" .. tostring(row.blocked)
        .. ":" .. tostring(row.invoiceType) .. ":" .. tostring(row.costStatus)
        .. ":" .. (row.costCopper and string.format("%.0f", row.costCopper) or "unknown")
end

local function moneyKey(row)
    return string.format("%.0f", row.copper) .. ":" .. row.invoiceType
        .. ":" .. tostring(row.cod) .. ":" .. tostring(row.gm)
end

local function sameMoney(before, after, removed)
    local counts = {}
    for _, row in ipairs(before.money.rows) do local key = moneyKey(row); counts[key] = (counts[key] or 0) + 1 end
    if removed then local key = moneyKey(removed); counts[key] = (counts[key] or 0) - 1 end
    for _, row in ipairs(after.money.rows) do local key = moneyKey(row); counts[key] = (counts[key] or 0) - 1 end
    for _, count in pairs(counts) do if count ~= 0 then return false end end
    return true
end

local function confirmed(tx, after)
    local before = tx.before
    if not after.valid or after.truncated or after.loaded > before.loaded
        or after.loaded < before.loaded - 1 or after.total > before.total
        or after.total < before.total - 1 then return false end
    if tx.kind == "money" then
        local balance = wallet()
        if balance == nil or balance - tx.wallet ~= tx.copper
            or before.money.totalCopper - after.money.totalCopper ~= tx.copper
            or not sameMoney(before, after, tx.row) then return false end
    elseif (before.totals[tx.itemId] or 0) - (after.totals[tx.itemId] or 0) ~= tx.quantity
        or not sameMoney(before, after) then return false end
    local counts = {}
    for _, row in ipairs(before.rows) do local key = rowKey(row); counts[key] = (counts[key] or 0) + 1 end
    if tx.kind == "item" then
        local target = rowKey(tx.row)
        counts[target] = (counts[target] or 0) - 1
    end
    for _, row in ipairs(after.rows) do local key = rowKey(row); counts[key] = (counts[key] or 0) - 1 end
    for _, count in pairs(counts) do if count ~= 0 then return false end end
    return true
end

local function rejectCommand(error, request)
    if type(request) == "string" and #request > 0 and #request <= 128 then state.request = request end
    state.status, state.error = "error", error
    return false
end

local function remember(request, fingerprint)
    seen[request] = fingerprint
    seenCount = seenCount + 1
end

local function rememberScan(request, fingerprint)
    scans[request] = fingerprint
    scanOrder[#scanOrder + 1] = request
    if #scanOrder > MAX_SCAN_REQUESTS then scans[table.remove(scanOrder, 1)] = nil end
    seen, seenCount = {}, 0
end

function Mail.command(request, action, fields, context)
    local function reject(error) return rejectCommand(error, request) end
    if type(request) ~= "string" or #request == 0 or #request > 128
        or type(fields) ~= "table" or type(context) ~= "table"
        or not validTime(context.now)
        or type(context.session) ~= "string" or context.session == "" then return reject("invalid_command") end
    if fields[1] ~= "WAA1" or fields[2] ~= request or fields[3] ~= action
        or (action ~= "MAILSCAN" and action ~= "MAILTAKE" and action ~= "MAILMONEY")
        or #fields ~= (action == "MAILSCAN" and 3 or 10) then return reject("invalid_command") end
    for _, field in ipairs(fields) do if type(field) ~= "string" then return reject("invalid_command") end end
    local fingerprint = context.session .. "|" .. table.concat(fields, "|")
    if database then
        for _, old in ipairs(state.receipts) do
            if old.request == request then
                if old.fingerprint == fingerprint then return true end
                return reject("request_conflict")
            end
        end
    end
    local previous = action == "MAILSCAN" and scans[request] or seen[request]
    if previous then
        if previous == fingerprint then return true end
        return reject("request_conflict")
    end
    if action == "MAILSCAN" and seen[request] or action ~= "MAILSCAN" and scans[request] then
        return reject("request_conflict")
    end
    if context.blocked then return reject("busy") end
    if not Mail.is_open() then return reject("mailbox_closed") end
    if Mail.busy() then return reject("busy") end
    if action == "MAILSCAN" then
        rememberScan(request, fingerprint)
        generation, scanNumber = generation + 1, scanNumber + 1
        scanSession = context.session
        ready = false
        state.request, state.scanId = request, context.session .. ":mail:" .. scanNumber
        state.status, state.error, state.complete = "loading", "", false
        scanning = {request=request, generation=generation, deadline=context.now + TIMEOUT, next=context.now}
        Mail.tick(context.now)
        return true
    end
    local revision = numberField(fields[5], 0, 9007199254740991)
    local takingMoney = action == "MAILMONEY"
    local mailIndex = numberField(fields[6], 1, MAX_MAILS)
    local slot = numberField(fields[7], takingMoney and 0 or 1, takingMoney and 0 or 16)
    local id = numberField(fields[8], takingMoney and 0 or 1, takingMoney and 0 or 2147483647)
    local quantity = numberField(fields[9], 1, takingMoney and MAX_COPPER or 1000000000)
    if fields[10] ~= context.session or scanSession ~= context.session then return reject("session_changed") end
    if not ready or fields[4] ~= state.scanId or not revision
        or revision ~= state.revision then return reject("scan_changed") end
    if seenCount >= MAX_TAKE_REQUESTS then return reject("request_limit") end
    for _, old in ipairs(state.receipts) do
        if old.request == request then return reject("request_conflict") end
    end
    if not mailIndex or not slot or not id or not quantity then return reject("invalid_target") end
    if commandPending() ~= false then return reject("mail_command_pending") end
    local takeFunction = takingMoney and TakeInboxMoney or nil
    if not takingMoney then takeFunction = TakeInboxItem end
    if type(takeFunction) ~= "function" then return reject("mail_api_unavailable") end
    local fresh = readInbox()
    if not sameRows(current, fresh) then
        apply(fresh)
        return reject("mailbox_changed")
    end
    if not fresh.valid or fresh.truncated then return reject("mailbox_incomplete") end
    local target
    for _, row in ipairs(takingMoney and fresh.money.rows or fresh.rows) do
        if row.mail == mailIndex and (takingMoney or row.slot == slot) then target = row; break end
    end
    if not target or (takingMoney and target.copper ~= quantity)
        or (not takingMoney and (target.itemId ~= id or target.quantity ~= quantity)) then return reject("target_changed") end
    if takingMoney then
        if not target.eligible then return reject("target_blocked") end
    elseif target.cod or target.blocked or target.link == "" then return reject("target_blocked") end
    local balance = takingMoney and wallet() or nil
    if takingMoney and balance == nil then return reject("mail_api_unavailable") end
    remember(request, fingerprint)
    generation = generation + 1
    ready = false
    state.request, state.status, state.error = request, "taking", ""
    pending = {request=request, session=context.session, fingerprint=fingerprint,
        kind=takingMoney and "money" or "item", itemId=id, quantity=takingMoney and 0 or quantity,
        copper=takingMoney and quantity or 0, wallet=balance, row=target, before=fresh,
        costStatus=takingMoney and "not_purchase" or target.costStatus, costCopper=takingMoney and 0 or target.costCopper,
        generation=generation, deadline=context.now + TIMEOUT, next=context.now + POLL}
    if database then
        database.mailPending = {request=request, session=context.session, fingerprint=fingerprint,
            kind=pending.kind, itemId=id, quantity=pending.quantity, copper=pending.copper,
            costStatus=pending.costStatus, costCopper=pending.costCopper}
    end
    local ok
    if takingMoney then ok = pcall(takeFunction, mailIndex)
    else ok = pcall(takeFunction, mailIndex, slot) end
    if not ok and pending then finish("unknown", "take_error") end
    return true
end

function Mail.tick(now)
    if type(now) ~= "number" or now ~= now then return end
    local work = pending or scanning
    if not work or work.generation ~= generation then return end
    if not Mail.is_open() then Mail.stop("mailbox_closed"); return end
    if now >= work.deadline then
        if pending then finish("unknown", "take_timeout", readInbox())
        else finish("unknown", "scan_timeout") end
        return
    end
    if now < work.next then return end
    work.next = now + POLL
    if pending then
        if commandPending() ~= false then return end
        local fresh = readInbox()
        if confirmed(pending, fresh) then finish("confirmed", "", fresh) end
        return
    end
    if not work.checked then
        if not C_Mail or type(C_Mail.CanCheckInbox) ~= "function" then
            finish("unknown", "mail_api_unavailable"); return
        end
        if commandPending() ~= false then return end
        local ok, canCheck = pcall(C_Mail.CanCheckInbox)
        if not ok then finish("unknown", "scan_check_error"); return end
        if canCheck == false then
            work.checked, work.readAfter = true, now
        elseif canCheck == true then
            if type(CheckInbox) ~= "function" then finish("unknown", "mail_api_unavailable"); return end
            work.checked, work.readAfter = true, now + 0.25
            local sent = pcall(CheckInbox)
            if not sent and scanning == work then finish("unknown", "scan_check_error") end
            return
        else
            finish("unknown", "scan_check_error"); return
        end
    end
    if not work.awakened and now < work.readAfter then return end
    local fresh = readInbox()
    if not fresh.valid then return end
    apply(fresh)
    scanning = nil
    ready = true
    state.status, state.error = "ready", fresh.truncated and "rows_truncated" or ""
end

function Mail.on_event(name, ...)
    if name == "MAIL_SHOW" then opened = true; return end
    if name == "MAIL_CLOSED" or name == "PLAYER_LEAVING_WORLD" then
        opened = false
        if Mail.busy() or ready then Mail.stop("mailbox_closed") end
        return
    end
    if name == "PLAYER_INTERACTION_MANAGER_FRAME_SHOW" or name == "PLAYER_INTERACTION_MANAGER_FRAME_HIDE" then
        local kind = ...
        if Enum and Enum.PlayerInteractionType and kind == Enum.PlayerInteractionType.MailInfo then
            if name == "PLAYER_INTERACTION_MANAGER_FRAME_SHOW" then opened = true
            else opened = false; Mail.stop("mailbox_closed") end
        end
        return
    end
    if not Mail.busy() then return end
    if name == "MAIL_OPEN_ALL_CANCELED" then Mail.stop("mail_canceled"); return end
    if name == "UI_ERROR_MESSAGE" then
        local kind, text = ...
        local message = type(kind) == "string" and kind or text
        if ERR_INV_FULL and message == ERR_INV_FULL then finish("failed", "bags_full")
        elseif ERR_ITEM_MAX_COUNT and message == ERR_ITEM_MAX_COUNT then finish("failed", "item_limit") end
        return
    end
    if name == "MAIL_FAILED" and pending then
        local id = ...
        if id == nil or id == pending.itemId then finish(id and "failed" or "unknown", "mail_failed") end
        return
    end
    if name == "MAIL_INBOX_UPDATE" or name == "MAIL_SUCCESS" then
        local work = pending or scanning
        if work then work.awakened = true end
    end
end

function Mail.snapshot(arr)
    local rows, receipts, moneyRows, depositReceipts = arr(), arr(), arr(), arr()
    for _, row in ipairs(state.rows) do
        rows[#rows + 1] = {mail=row.mail, slot=row.slot, itemId=row.itemId, name=row.name,
            quantity=row.quantity, cod=row.cod, blocked=row.blocked,
            invoiceType=row.invoiceType, costStatus=row.costStatus, costCopper=row.costCopper}
    end
    for _, value in ipairs(state.receipts) do
        receipts[#receipts + 1] = {request=value.request, status=value.status,
            session=value.session, kind=value.kind, itemId=value.itemId, quantity=value.quantity,
            copper=value.copper, costStatus=value.costStatus, costCopper=value.costCopper, error=value.error}
    end
    for _, row in ipairs(state.money.rows) do
        moneyRows[#moneyRows + 1] = {mail=row.mail, copper=row.copper, eligible=row.eligible}
    end
    for _, row in ipairs(deposits) do
        depositReceipts[#depositReceipts + 1] = {request=row.request, session=row.session,
            itemId=row.itemId, quantity=row.quantity, copper=row.copper, status=row.status, at=row.at}
    end
    local value = {version=1, open=Mail.is_open(), status=state.status, request=state.request,
        scanId=state.scanId, revision=state.revision, loaded=state.loaded, total=state.total,
        complete=state.complete, rows=rows, error=state.error, receipts=receipts, depositReceipts=depositReceipts,
        money={totalCopper=state.money.totalCopper, saleCopper=state.money.saleCopper, rows=moneyRows}}
    if C_Mail and type(C_Mail.CanCheckInbox) == "function" then
        local ok, canCheck, wait = pcall(C_Mail.CanCheckInbox)
        if ok and canCheck == false and validTime(wait) and wait <= 3600 then value.refreshWait = wait end
    end
    if pending then value.pending = {request=pending.request, session=pending.session, kind=pending.kind,
        itemId=pending.itemId, quantity=pending.quantity, copper=pending.copper} end
    return value
end
