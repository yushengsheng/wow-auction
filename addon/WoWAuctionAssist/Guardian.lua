-- Restore a desktop-verified checkpoint without starting or submitting a trade.
local Guardian = {}
_G.WAA_Guardian = Guardian
local MAX_COUNT, MAX_BASE, MAX_INTEGER = 1000000000000000, 1000000000000, 9007199254740991
local requests, requestCount, receipt = {}, 0, nil
local observed = setmetatable({}, {__mode="k"})

local function plain(value)
    if type(issecretvalue) ~= "function" then return true end
    local ok, secret = pcall(issecretvalue, value)
    return ok and secret == false
end
local function integer(value, low, high)
    return plain(value) and type(value) == "number" and value == value
        and value >= low and value <= high and value == math.floor(value)
end
local function text(value, limit, token)
    return plain(value) and type(value) == "string" and #value > 0 and #value <= limit
        and not value:find("[^ -~]") and not value:find("|", 1, true)
        and (not token or value:match("^[A-Za-z0-9_-]+$")) and value or nil
end
local function number(value, low, high)
    if not plain(value) or type(value) ~= "string" or #value > 16 or not value:match("^%d+$") then return nil end
    local result = tonumber(value)
    return integer(result, low, high) and result or nil
end
local function split(value, separator)
    local values, from = {}, 1
    while true do
        local at = value:find(separator, from, true)
        if not at then values[#values + 1] = value:sub(from); return values end
        values[#values + 1], from = value:sub(from, at - 1), at + #separator
    end
end
local function identity()
    if type(UnitGUID) ~= "function" then return nil end
    local ok, value = pcall(UnitGUID, "player")
    return ok and text(value, 96, true) or nil
end
local function rules(database)
    local values = database.config and database.config.rules
    if type(values) ~= "table" then return nil end
    local seen, count = {}, 0
    for index, rule in pairs(values) do
        count = count + 1
        if not integer(index, 1, #values) or type(rule) ~= "table"
            or not integer(rule.itemId, 1, 10000000) or seen[rule.itemId] then return nil end
        seen[rule.itemId] = true
    end
    if count ~= #values then return nil end
    return values, seen
end
local function counts(database, id)
    local value = database.counts and database.counts[tostring(id)]
    if value ~= nil and type(value) ~= "table" then return nil end
    local bought, sold = value and value.bought, value and value.sold
    if not plain(bought) or not plain(sold) then return nil end
    if bought == nil then bought = 0 end
    if sold == nil then sold = 0 end
    if not integer(bought, 0, MAX_COUNT) or not integer(sold, 0, MAX_COUNT) then return nil end
    return bought, sold
end
local function postCycle(database, id)
    if database.strategyPostCycle ~= nil and type(database.strategyPostCycle) ~= "table" then return nil end
    local value = database.strategyPostCycle and database.strategyPostCycle[tostring(id)]
    if not plain(value) then return nil end
    if value == nil then value = 0 end
    return integer(value, 0, MAX_INTEGER) and value or nil
end

local function progressSignature(cycle, cursor, bought, sold, rows)
    local parts = {"WAA_GUARDIAN_PROGRESS_2", string.format("%.0f", cycle.id), tostring(cycle.delay),
        string.format("%.0f", cycle.nextDue), cycle.completed and "1" or "0", tostring(cursor), bought and "1" or "0", sold and "1" or "0"}
    for _, row in ipairs(rows) do
        parts[#parts + 1] = tostring(row.id) .. "," .. string.format("%.0f", row.postCycle)
    end
    return table.concat(parts, ";")
end

local function databaseProgress(database)
    if type(database) ~= "table" or type(database.run) ~= "table" then return nil end
    local run, cycle = database.run, database.scanCycle
    local configured, seen = rules(database)
    if not configured or type(cycle) ~= "table" or not integer(cycle.id, 1, MAX_INTEGER)
        or not integer(cycle.delay, 0, 86400) or not integer(cycle.nextDue, 1, MAX_INTEGER)
        or not plain(cycle.completed) or type(cycle.completed) ~= "boolean"
        or not plain(run.cursorItemId) or not plain(run.cursorBought) or not plain(run.cursorSold) then return nil end
    local cursor = run.cursorItemId or 0
    if not integer(cursor, 0, 10000000) or cursor ~= 0 and not seen[cursor]
        or run.cursorBought ~= nil and type(run.cursorBought) ~= "boolean"
        or run.cursorSold ~= nil and type(run.cursorSold) ~= "boolean" then return nil end
    local rows = {}
    for _, rule in ipairs(configured) do
        local posted = postCycle(database, rule.itemId)
        if posted == nil or posted > cycle.id then return nil end
        rows[#rows + 1] = {id=rule.itemId, postCycle=posted}
    end
    return progressSignature(cycle, cursor, run.cursorBought == true, run.cursorSold == true, rows)
end

local function observe(run, signature)
    local revision, previous = run.progressRevision, run.progressSignature
    if not plain(revision) or not plain(previous) then return nil end
    local known = observed[run]
    if known then
        if not integer(revision, 1, MAX_INTEGER) or not plain(previous)
            or revision ~= known.revision or previous ~= known.signature then return nil end
        if signature ~= previous then
            if revision == MAX_INTEGER then return nil end
            revision = revision + 1
        end
    elseif revision == nil and previous == nil then revision = 1
    elseif not integer(revision, 1, MAX_INTEGER) or not plain(previous) or previous ~= signature then return nil end
    run.progressRevision, run.progressSignature = revision, signature
    observed[run] = {revision=revision, signature=signature}
    return revision
end

function Guardian.bind(database, validRun)
    if not validRun then return nil end
    local signature = databaseProgress(database)
    return signature and observe(database.run, signature) or nil
end

function Guardian.snapshot(database, array, validRun, selected, items)
    if not validRun or type(database) ~= "table" or type(database.run) ~= "table"
        or not integer(database.spent, 0, MAX_COUNT) or not integer(database.buyCount, 0, MAX_COUNT)
        or type(database.counts) ~= "table" then return nil end
    local run, cycle = database.run, database.scanCycle
    local guid, configured, seen = identity(), rules(database)
    if not guid or not configured or not text(run.id, 160) or not text(run.startRequest, 64, true)
        or not integer(database.runNumber, 1, MAX_INTEGER) or not integer(run.spentBase, 0, database.spent)
        or not integer(run.buyCountBase, 0, database.buyCount) or type(run.boughtBase) ~= "table"
        or type(cycle) ~= "table" or not integer(cycle.id, 1, MAX_INTEGER)
        or not integer(cycle.delay, 0, 86400) or not integer(cycle.nextDue, 1, MAX_INTEGER)
        or not plain(cycle.completed) or type(cycle.completed) ~= "boolean" then return nil end
    local cursor = run.cursorItemId or 0
    if not integer(cursor, 0, 10000000) or cursor ~= 0 and not seen[cursor]
        or not plain(run.cursorBought) or not plain(run.cursorSold)
        or run.cursorBought ~= nil and type(run.cursorBought) ~= "boolean"
        or run.cursorSold ~= nil and type(run.cursorSold) ~= "boolean" then return nil end
    local rows = {}
    -- Keep recovery counters in the same frame as the action. Larger exports
    -- still use frozen pages to respect the bridge payload budget.
    local compact = selected and items and #configured <= 1024
    for _, rule in ipairs(configured) do
        local id = rule.itemId
        local bought, sold = counts(database, id)
        local base, posted = run.boughtBase[tostring(id)] or 0, postCycle(database, id)
        if not bought or not sold or not integer(base, 0, math.min(MAX_BASE, bought)) or posted == nil or posted > cycle.id then return nil end
        local row = {id=id, boughtBase=base, postCycle=posted}
        if compact and not selected[id] then
            row.bought, row.sold, row.name = bought, sold, items[id] and items[id].name or ""
            row.owned = items[id] and items[id].owned
        end
        rows[#rows + 1] = row
    end
    local signature = progressSignature(cycle, cursor, run.cursorBought == true, run.cursorSold == true, rows)
    local revision = observe(run, signature)
    if not revision then return nil end
    local total = #rows
    if selected and not compact then
        local window = {}
        for _, row in ipairs(rows) do if selected[row.id] then window[#window+1] = row end end
        rows = window
    end
    return {complete=#rows == total, totalRows=total, version=2, identity=guid, runNumber=database.runNumber, progressRevision=revision, spentBase=run.spentBase,
        buyCountBase=run.buyCountBase, cursorItemId=cursor, cursorBought=run.cursorBought == true,
        cursorSold=run.cursorSold == true, cycleComplete=cycle.completed,
        rows=array and array(rows) or rows}
end

function Guardian.receipt()
    if not receipt then return nil end
    return {request=receipt.request, session=receipt.session, runId=receipt.runId, startRequest=receipt.startRequest}
end

local function selectProgress(db, value, seen)
    if not db.run or db.run.id ~= value.runId then return true end
    local run, cycle = db.run, db.scanCycle
    if not plain(run.runPaused) or not plain(run.runningIntent) or run.runPaused == true or run.runningIntent == false then
        return nil, "同轮次已暂停或结束，守护恢复不得解除；请明确继续。"
    end
    if db.runNumber ~= value.runNumber or not text(run.startRequest, 64, true) or run.startRequest ~= value.startRequest
        or not integer(run.spentBase, 0, MAX_COUNT) or not integer(run.buyCountBase, 0, MAX_COUNT)
        or run.spentBase ~= value.spentBase or run.buyCountBase ~= value.buyCountBase
        or type(run.boughtBase) ~= "table" then return nil, "同轮次原始基线不一致，未恢复。" end
    if type(cycle) ~= "table" or not integer(cycle.id, 1, MAX_INTEGER)
        or not integer(cycle.delay, 0, 86400)
        or not integer(cycle.nextDue, 1, MAX_INTEGER) or not plain(cycle.completed)
        or type(cycle.completed) ~= "boolean" then return nil, "同轮次盘态进度无效，未恢复。" end
    local cursor = run.cursorItemId or 0
    if not integer(cursor, 0, 10000000) or cursor ~= 0 and not seen[cursor]
        or not plain(run.cursorBought) or not plain(run.cursorSold)
        or run.cursorBought ~= nil and type(run.cursorBought) ~= "boolean"
        or run.cursorSold ~= nil and type(run.cursorSold) ~= "boolean" then
        return nil, "同轮次盘态阶段无效，未恢复。"
    end
    for _, rule in ipairs(value.configured) do
        local row = value.rows[rule.itemId]
        local base = run.boughtBase[tostring(rule.itemId)]
        if not plain(base) then return nil, "同轮次原始基线无法核验，未恢复。" end
        if base == nil then base = 0 end
        if not integer(base, 0, MAX_BASE) or base ~= row.base or row.oldPost > cycle.id then
            return nil, "同轮次原始基线或发布周期不一致，未恢复。"
        end
    end
    local signature = databaseProgress(db)
    if not signature or not integer(run.progressRevision, 1, MAX_INTEGER) or not plain(run.progressSignature)
        or run.progressSignature ~= signature then return nil, "同轮次盘态进度版本与完整进度不匹配，未恢复。" end
    if run.progressRevision == value.progressRevision and signature ~= value.signature then
        return nil, "同轮次相同进度版本对应不同进度，未恢复。"
    end
    local disk = run.progressRevision >= value.progressRevision
    if disk then
        value.cursor, value.bought, value.sold = cursor, run.cursorBought == true, run.cursorSold == true
        value.cycle = {id=cycle.id, delay=cycle.delay, nextDue=cycle.nextDue, completed=cycle.completed}
        value.progressRevision, value.signature = run.progressRevision, signature
        for _, rule in ipairs(value.configured) do
            local row = value.rows[rule.itemId]
            row.posted = row.oldPost
        end
    end
    return true
end

local function plan(fields, context)
    local db = context.db
    if #fields ~= 23 then return nil, "守护恢复命令字段数量错误。" end
    if fields[4] ~= context.session or fields[5] ~= (db.run and db.run.id or "") then
        return nil, "守护恢复会话或当前轮次已改变。"
    end
    local guid = identity()
    if not guid or fields[6] ~= guid then return nil, "守护恢复角色身份不匹配。" end
    if not text(fields[7], 160) or not text(fields[8], 64, true)
        or not text(fields[9], 64, true) or fields[9] ~= context.configAck then
        return nil, "守护恢复轮次或配置确认无效。"
    end
    if context.ah ~= true or context.blocked ~= false then return nil, "守护恢复需要拍卖行打开且当前会话完全空闲。" end
    local currentNumber = db.runNumber
    if currentNumber == nil and db.run == nil then currentNumber = 0 end
    local runNumber = number(fields[21], 1, MAX_INTEGER)
    if not integer(currentNumber, 0, MAX_INTEGER) or not runNumber or currentNumber > runNumber
        or currentNumber == runNumber and (not db.run or db.run.id ~= fields[7]) then
        return nil, "守护检查点不能覆盖更新或身份不同的轮次。"
    end
    if db.transaction then
        if type(db.transaction) ~= "table" or not text(db.transaction.sourceSession, 128)
            or db.transaction.sourceSession == context.session then return nil, "当前会话的交易尚未结束，禁止守护恢复。" end
    end
    if type(db.counts) ~= "table" or not integer(db.spent, 0, MAX_COUNT) or not integer(db.buyCount, 0, MAX_COUNT) then
        return nil, "原累计计数无效，未修改。"
    end
    local configured, seen = rules(db)
    if not configured then return nil, "当前规则集合无效。" end
    local spent, buyCount = number(fields[10], 0, MAX_COUNT), number(fields[11], 0, MAX_COUNT)
    local spentBase, buyCountBase = number(fields[12], 0, MAX_COUNT), number(fields[13], 0, MAX_COUNT)
    local cursor = number(fields[14], 0, 10000000)
    local bought, sold = number(fields[15], 0, 1), number(fields[16], 0, 1)
    local cycleId, delay = number(fields[17], 1, MAX_INTEGER), number(fields[18], 0, 86400)
    local nextAt, completed = number(fields[19], 1, MAX_INTEGER), number(fields[20], 0, 1)
    local revision = number(fields[22], 1, MAX_INTEGER)
    if not spent or not buyCount or not spentBase or not buyCountBase or not cursor or not bought or not sold
        or not cycleId or not delay or not nextAt or not completed or not revision or cursor ~= 0 and not seen[cursor]
        or spentBase > math.max(spent, db.spent) or buyCountBase > math.max(buyCount, db.buyCount)
 then
        return nil, "守护恢复基线、游标或查价周期无效。"
    end
    local rows, incoming = {}, fields[23] == "" and {} or split(fields[23], ";")
    if #incoming ~= #configured then return nil, "守护恢复规则集合不匹配。" end
    for _, entry in ipairs(incoming) do
        local values = split(entry, ",")
        local id = number(values[1], 1, 10000000)
        local buy, sell = number(values[2], 0, MAX_COUNT), number(values[3], 0, MAX_COUNT)
        local base, posted = number(values[4], 0, MAX_BASE), number(values[5], 0, MAX_INTEGER)
        if #values ~= 5 or not id or not seen[id] or rows[id] or not buy or not sell or not base or not posted then
            return nil, "守护恢复物品计数无效或重复。"
        end
        local oldBuy, oldSell = counts(db, id)
        local oldPost = postCycle(db, id)
        if not oldBuy or not oldSell or oldPost == nil or base > math.max(buy, oldBuy) or posted > cycleId then
            return nil, "守护恢复物品基线超过累计高水位。"
        end
        rows[id] = {bought=math.max(buy, oldBuy), sold=math.max(sell, oldSell), base=base, posted=posted, oldPost=oldPost}
    end
    if type(context.settle) ~= "function" then return nil, "旧会话异常归档接口不可用。" end
    local value = {spent=math.max(spent, db.spent), buyCount=math.max(buyCount, db.buyCount), spentBase=spentBase,
        buyCountBase=buyCountBase, cursor=cursor, bought=bought == 1, sold=sold == 1,
        cycle={id=cycleId, delay=delay, nextDue=nextAt, completed=completed == 1}, rows=rows,
        runId=fields[7], startRequest=fields[8], runNumber=runNumber, configured=configured, progressRevision=revision}
    local progressRows = {}
    for _, rule in ipairs(configured) do progressRows[#progressRows + 1] = {id=rule.itemId, postCycle=rows[rule.itemId].posted} end
    value.signature = progressSignature(value.cycle, value.cursor, value.bought, value.sold, progressRows)
    local selected, progressError = selectProgress(db, value, seen)
    if not selected then return nil, progressError end
    return value
end

function Guardian.restore(fields, wire, context)
    local request = fields[2]
    if not text(request, 64, true) then return false, "守护恢复请求编号无效。" end
    local previous = requests[request]
    if previous then
        if previous.wire ~= wire then return false, "守护恢复请求ID已用于不同内容。" end
        receipt = previous.receipt
        return true, Guardian.receipt(), true
    end
    if requestCount >= 128 then return false, "本会话守护恢复请求已达上限。" end
    local value, err = plan(fields, context)
    if not value then return false, err end
    local db = context.db
    -- All checkpoint validation precedes the existing old-attempt archive path.
    context.settle("守护重启时旧交易没有确切反馈，按单次失败归档")
    local run = {}
    if db.run and db.run.id == value.runId then for key, item in pairs(db.run) do run[key] = item end end
    run.id, run.startRequest, run.spentBase, run.buyCountBase = value.runId, value.startRequest, value.spentBase, value.buyCountBase
    local baseline = {}
    if type(run.boughtBase) == "table" then for id, amount in pairs(run.boughtBase) do baseline[id] = amount end end
    run.boughtBase, run.runningIntent, run.runPaused, run.pauseRemaining = baseline, true, false, nil
    run.cursorItemId, run.cursorBought, run.cursorSold = value.cursor > 0 and value.cursor or nil, value.bought, value.sold
    run.progressRevision, run.progressSignature = value.progressRevision, value.signature
    run.reservedSpent, run.reservedBoughtByItem, run.recoveredActions = 0, {}, {}
    db.strategyPostCycle = db.strategyPostCycle or {}
    for _, rule in ipairs(value.configured) do
        local id, row = tostring(rule.itemId), value.rows[rule.itemId]
        local count = db.counts[id] or {}
        count.bought, count.sold = row.bought, row.sold
        db.counts[id], run.boughtBase[id], db.strategyPostCycle[id] = count, row.base, row.posted
    end
    db.spent, db.buyCount, db.run, db.runNumber, db.scanCycle = value.spent, value.buyCount, run, value.runNumber, value.cycle
    observed[run] = {revision=value.progressRevision, signature=value.signature}
    receipt = {request=request, session=context.session, runId=value.runId, startRequest=value.startRequest}
    requests[request], requestCount = {wire=wire, receipt=receipt}, requestCount + 1
    return true, Guardian.receipt(), false
end
