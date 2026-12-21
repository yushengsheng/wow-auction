-- Full-market replication owns its request, lease, aggregation, and wire pages.
local PAGE_SIZE = 256
local function epoch() return GetServerTime() end
local function monotime() return GetTime() end

local AuctionMarket = {}
_G.WAA_AuctionMarket = AuctionMarket

function AuctionMarket.new(AH, host, whole, integer, probe, arr)
    local Market = {}
    local state = { status = "idle", scanId = "", rows = {}, page = 1, revision = 0 }
    function Market.active()
        return state.status == "queued" or state.status == "scanning" or state.status == "complete"
    end
    function Market.busy()
        return Market.active() and not state.queryReleased
    end
    function Market.allowsAssistantWork(inFlight)
        -- The queue drains existing assistant work before taking the auction API.
        return not Market.busy() or inFlight and state.status == "queued"
    end
    local function retryAfter()
        local db = host.database()
        local remaining = state.lastRequest and 900 - (monotime() - state.lastRequest) or 0
        if db and whole(db.marketLastRequestAt, 1, epoch()) then
            remaining = math.max(remaining, 900 - math.max(0, epoch() - db.marketLastRequestAt))
        end
        return math.max(0, math.ceil(remaining))
    end
    local function noteRequest()
        state.lastRequest = monotime()
        local db = host.database()
        if db then db.marketLastRequestAt = epoch() end
    end
    local function safe(value)
        if type(issecretvalue) == "function" and issecretvalue(value) then return nil end
        return value
    end
    local function restoreHelper()
        if state.resumeNeeded then host.resume() end
        state.resumeNeeded = nil
    end
    local function release(status, message)
        if Market.busy() then restoreHelper() end
        state.status, state.error, state.work, state.requested, state.scheduled = status, message or "", nil, false, nil
        state.metadata, state.loadQueue, state.loadTimes = nil, nil, nil
        state.readStage, state.queryReleased = "idle", false
        state.revision = state.revision + 1
        state.leaseUntil = nil
        state.rows, state.page, state.resumeNeeded = {}, 1, nil
    end
    function Market.cancel(message)
        if Market.active() then release("cancelled", message) end
    end
    local function foreverClient()
        if type(GetBuildInfo) ~= "function" then return false, false, "missing" end
        local ok, version, _, _, interface = pcall(GetBuildInfo)
        if not ok then return false, true, "error" end
        local safeVersion, safeInterface = probe(function() return version end), probe(function() return interface end)
        return type(safeVersion) == "string" and safeVersion:match("^1%.60%.%d+") ~= nil and safeInterface == 16001,
            true, type(safeVersion)
    end
    function Market.scope()
        local d = { version = 1, realmReady = false, identityReady = false, factionReady = false, mapReady = false, scopeReady = false,
            reason = "realm_unavailable", chosenSources = { realm = "none", faction = "unknown", map = "none" } }
        state.scopeInfo = d
        local realm, normalized, selected, realmId, cvarRealm, faction, mapId, zone, subzone, region, gameMode
        realm, d.realmApi, d.realmType = probe(GetRealmName)
        normalized, d.normalizedRealmApi, d.normalizedRealmType = probe(GetNormalizedRealmName)
        selected, d.selectedRealmApi, d.selectedRealmType = probe(SelectedRealmName)
        realmId, d.realmIdApi, d.realmIdType = probe(GetRealmID)
        cvarRealm, d.cvarRealmApi, d.cvarRealmType = probe(C_CVar and C_CVar.GetCVar or GetCVar, "realmName")
        region, d.regionApi, d.regionType = probe(GetCurrentRegion)
        gameMode, d.gameModeApi, d.gameModeType = probe(C_GameRules and C_GameRules.GetCurrentGameModeRecordID)
        d.selectedRealmReady = type(selected) == "string" and selected ~= "" and #selected <= 256
        d.realmIdReady = whole(realmId, 1, 1000000000)
        d.cvarRealmReady = type(cvarRealm) == "string" and cvarRealm ~= "" and #cvarRealm <= 256
        d.regionReady = whole(region, 1, 100)
        d.gameModeReady = whole(gameMode, 1, 1000000)
        d.foreverClient, d.clientApi, d.clientType = foreverClient()
        faction, d.factionApi, d.factionType = probe(UnitFactionGroup, "player")
        mapId, d.mapApi, d.mapType = probe(C_Map and C_Map.GetBestMapForUnit, "player")
        zone, d.zoneApi, d.zoneType = probe(GetRealZoneText)
        subzone, d.subzoneApi, d.subzoneType = probe(GetSubZoneText)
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
    function Market.scopeDiagnostic()
        local ok = pcall(Market.scope)
        if not ok then
            return { version = 1, realmReady = false, identityReady = false, factionReady = false, mapReady = false, scopeReady = false,
                reason = "probe_error", chosenSources = { realm = "none", faction = "unknown", map = "none" } }
        end
        return state.scopeInfo
    end
    local function scopeError()
        local reason = state.scopeInfo and state.scopeInfo.reason
        if reason == "region_unavailable" then return "游戏地区信息尚未就绪，未开始全市场采集。" end
        if reason == "game_mode_unavailable" then return "当前规则集信息尚未就绪，未开始全市场采集。" end
        if reason == "location_unavailable" then return "拍卖地点无法识别，未采集混合市场。" end
        if reason == "scope_too_long" then return "市场身份或拍卖地点信息超过上限，未开始采集。" end
        return "客户端未提供可靠的市场身份，未开始全市场采集。"
    end
    function Market.snapshot()
        local rows = arr()
        if state.status == "complete" then
            for i = (state.page - 1) * PAGE_SIZE + 1, math.min(state.page * PAGE_SIZE, #state.rows) do rows[#rows + 1] = state.rows[i] end
        end
        return { version = 2, status = state.status, scanId = state.scanId, marketKey = state.marketKey or "", marketLabel = state.marketLabel or "",
            observedAt = state.observedAt or 0, itemCount = state.itemCount or 0, rowCount = state.rowCount or 0,
            page = state.page, pageCount = state.status == "complete" and math.max(1, math.ceil(#state.rows / PAGE_SIZE)) or 0,
            retryAfter = retryAfter(),
            processedRows = state.processedRows or 0, missingRows = state.missingRows or 0, loadRequests = state.loadRequests or 0,
            priceMissing = state.missingRows or 0, metadataMissing = state.metadataMissing or 0,
            nameMissing = state.nameMissing or 0,
            queryReleased = state.queryReleased == true,
            readStage = state.readStage or "idle",
            error = state.error or "", items = rows }
    end
    local function start(request)
        if Market.active() then
            if state.scanId == request then return true end
            return false
        end
        state.scanId, state.rows, state.page, state.error = request, {}, 1, ""
        state.queryReleased = false
        state.marketKey, state.marketLabel, state.observedAt, state.itemCount, state.rowCount = "", "", 0, 0, 0
        state.processedRows, state.missingRows, state.loadRequests, state.readStage = 0, 0, 0, "idle"
        state.metadataMissing, state.lastProgress, state.highIndex, state.highResolved = 0, monotime(), 0, 0
        state.nameMissing = 0
        state.firstDataDeadline, state.sawData = monotime() + 180, false
        state.metadata, state.loadQueue, state.loadTimes = {}, {}, {}
        state.metadataCount, state.loadHead, state.loadTail = 0, 1, 0
        local db = host.database()
        if db.run and db.run.runPaused then state.status, state.error = "error", "本轮已暂停，请先继续后再采集。"; return true end
        if not host.isOpen() then state.status, state.error = "error", "请先打开拍卖行。"; return true end
        if type(AH.ReplicateItems) ~= "function" or type(AH.GetNumReplicateItems) ~= "function"
            or type(AH.GetReplicateItemInfo) ~= "function" then
            state.status, state.error = "error", "客户端未提供全市场采集接口。"; return true
        end
        if not state.replicateHookInstalled then
            state.status, state.error = "error", "全市场请求监测未安装，无法安全区分采集世代。"; return true
        end
        if retryAfter() > 0 then
            state.status, state.error = "cooldown", "全市场接口冷却中，请等待后重试。"; return true
        end
        state.status, state.deadline, state.leaseUntil = "queued", monotime() + 600, monotime() + 600
        state.readStage = "waiting"
        state.requested, state.work, state.quietUntil, state.scheduled = false, nil, nil, nil
        state.revision = state.revision + 1
        state.resumeNeeded = host.queued()
        return true
    end
    local function externalReplicate()
        if state.ownQuery then return end
        noteRequest()
        if Market.busy() then release("cancelled", "其他插件开始了全市场采集，本次结果已取消。") end
    end
    function Market.installHook()
        if state.replicateHookInstalled or type(hooksecurefunc) ~= "function" or type(AH.ReplicateItems) ~= "function" then return end
        local ok = pcall(hooksecurefunc, AH, "ReplicateItems", externalReplicate)
        if ok then state.replicateHookInstalled = true end
    end
    function Market.command(action, request, fields)
        local expected = action == "MARKETPAGE" and 5 or action == "MARKETEND" and 4 or 3
        if #fields ~= expected then state.error = "行情命令字段数量错误。"; return false end
        if action == "MARKETSTART" then
            if not start(request) then return false end
        else
            if fields[4] ~= state.scanId then state.error = "行情采集编号不匹配，未更改当前采集。"; return false end
            if action == "MARKETPAGE" then
                local page = integer(fields[5], 1, math.max(1, math.ceil(#state.rows / PAGE_SIZE)))
                if not page or state.status ~= "complete" or monotime() >= (state.leaseUntil or 0) then
                    state.error = "行情页无效、尚未完成或租约已过期。"; return false
                end
                state.page = page
            elseif Market.active() then release("idle", "") end
        end
        return true
    end
    function Market.updated()
        if state.status ~= "scanning" or not state.requested or not host.isOpen() then return end
        -- GetReplicateItemInfo can emit the same event as individual details are cached.
        -- ReplicateItems requests own the generation; details cannot start a new list.
        if not state.quietUntil then state.quietUntil = monotime() + 2 end
    end
    local function milliseconds()
        if type(debugprofilestop) == "function" then return debugprofilestop() end
        if type(GetTimePreciseSec) == "function" then return GetTimePreciseSec() * 1000 end
        return monotime() * 1000
    end
    local function hasName(name)
        return type(name) == "string" and name ~= "" and #name <= 512
    end
    local function queueMetadata(id, now, priceRequired)
        if not whole(id, 1, 2147483647) then return end
        local metadata = state.metadata[id]
        if not metadata then
            if state.metadataCount >= 100000 then release("error", "待加载物品超过10万项上限，未保存部分结果。"); return end
            metadata = { attempts = 0, nextAt = 0 }
            state.metadata[id], state.metadataCount = metadata, state.metadataCount + 1
        end
        if priceRequired then metadata.priceRequired = true end
        if metadata.queued or metadata.attempts >= 3 or now < metadata.nextAt then return end
        metadata.queued = true
        state.loadTail = state.loadTail + 1
        state.loadQueue[state.loadTail] = id
    end
    local function loadMetadata(now, started)
        if state.status ~= "scanning" or (not state.queryReleased and not host.isOpen()) or now >= state.deadline
            or not (C_Item and type(C_Item.RequestLoadItemDataByID) == "function") then return end
        if state.queryReleased and state.work and now >= state.work.nameDeadline then return end
        while state.loadTimes[1] and now - state.loadTimes[1] >= 1 do table.remove(state.loadTimes, 1) end
        local sent = 0
        for _ = 1, 1000 do
            if sent >= 20 or #state.loadTimes >= 100 or state.loadHead > state.loadTail or milliseconds() - started >= 10 then return end
            local id = state.loadQueue[state.loadHead]
            state.loadQueue[state.loadHead], state.loadHead = nil, state.loadHead + 1
            local metadata = state.metadata[id]
            metadata.queued = false
            local cachedName = probe(C_Item.GetItemNameByID, id)
            if metadata.priceRequired or not metadata.nameKnown and not hasName(cachedName) then
                metadata.attempts, metadata.nextAt = metadata.attempts + 1, now + 2
                state.loadRequests, sent = state.loadRequests + 1, sent + 1
                state.loadTimes[#state.loadTimes + 1] = now
                pcall(C_Item.RequestLoadItemDataByID, id)
            else metadata.nameKnown = true end
            if state.status ~= "scanning" then return end
        end
    end
    local function readRow(w, index, now)
        local name, _, count, _, _, _, _, _, _, buyout, _, _, _, _, _, saleStatus, id, hasAll = AH.GetReplicateItemInfo(index)
        if state.work ~= w then return nil end
        name, count, buyout, id, hasAll, saleStatus = safe(name), safe(count), safe(buyout), safe(id), safe(hasAll), safe(saleStatus)
        if not hasName(name) then name = probe(C_Item and C_Item.GetItemNameByID, id) end
        local priceRequired = id == nil or count == nil or buyout == nil or saleStatus == nil
        if priceRequired or not hasName(name) then queueMetadata(id, now, priceRequired) end
        if hasName(name) and state.metadata[id] then state.metadata[id].nameKnown = true end
        if priceRequired then return false end
        if not whole(id, 1, 2147483647) or not whole(count, 1, 1000000000) or not whole(buyout, 0, 1000000000000000)
            or not whole(saleStatus, 0, 1) then
            release("error", "接口包含无效物品或价量数据，未保存部分结果。"); return nil
        end
        if hasAll ~= true then w.metadataMissing = w.metadataMissing + 1 end
        if saleStatus == 1 then w.soldRows = w.soldRows + 1
        elseif buyout == 0 then w.bidRows = w.bidRows + 1
        else w.sellRows = w.sellRows + 1 end
        if saleStatus == 0 then
            local price, row = buyout > 0 and buyout / count or nil, w.acc[id]
            if not row then
                if #w.ids >= 100000 then release("error", "聚合物品超过10万项上限，未保存部分结果。"); return nil end
                row = { itemId = id, name = "", price = price, quantity = 0 }
                w.acc[id] = row
                local pos = #w.ids + 1
                while pos > 1 do
                    local parent = math.floor(pos / 2)
                    if w.ids[parent] <= id then break end
                    w.ids[pos], pos = w.ids[parent], parent
                end
                w.ids[pos] = id
            elseif price and (not row.price or price < row.price) then row.price = price end
            if not whole(row.quantity + count, 1, 9007199254740991) then
                release("error", "在售物品总数量超过安全上限，未保存部分结果。"); return nil
            end
            row.quantity = row.quantity + count
            if type(name) == "string" and name ~= "" and #name <= 512 then row.name = name end
        end
        return true
    end
    local function finish(w, now)
        if state.work ~= w or w.revision ~= state.revision or not w.priceComplete or not state.queryReleased then return end
        state.rows, state.itemCount, state.rowCount, state.page, state.work = w.result, #w.result, w.n, 1, nil
        state.processedRows, state.missingRows, state.readStage = w.n, 0, "complete"
        state.metadata, state.loadQueue, state.loadTimes = nil, nil, nil
        state.status, state.requested, state.leaseUntil = "complete", false, now + 300
    end
    local function finishNames(w, now, started)
        state.readStage = "loading"
        if now >= w.nameDeadline then finish(w, now); return end
        if w.waitUntil and now < w.waitUntil then return end
        for _ = 1, 1000 do
            if w.nameCursor > #w.names or milliseconds() - started >= 10 then break end
            local index = w.names[w.nameCursor]
            local row = w.result[index]
            local metadata = state.metadata[row.itemId]
            if w.firstNamesPass and metadata then metadata.queued, metadata.priceRequired = false, false end
            local name = probe(C_Item.GetItemNameByID, row.itemId)
            if hasName(name) then
                row.name = name
                state.nameMissing = state.nameMissing - 1
                if metadata then metadata.nameKnown = true end
            else
                w.nextNames[#w.nextNames + 1] = index
                queueMetadata(row.itemId, now, false)
            end
            w.nameCursor = w.nameCursor + 1
        end
        if w.nameCursor <= #w.names then return end
        if #w.nextNames == 0 then finish(w, now); return end
        w.names, w.nextNames, w.nameCursor, w.firstNamesPass, w.waitUntil = w.nextNames, {}, 1, false, now + 0.25
    end
    local function step(started)
        local now = monotime()
        if not Market.active() then return end
        if state.queryReleased then
            if state.work and state.work.phase == "naming" then finishNames(state.work, now, started)
            elseif now >= (state.leaseUntil or 0) then release("cancelled", "采集租约到期，快照已释放。") end
            return
        end
        if not host.isOpen() then release("cancelled", "拍卖行关闭，采集已取消。"); return end
        if now >= (state.leaseUntil or 0) then release("cancelled", "采集租约到期，助手已释放。"); return end
        if state.status == "complete" then return end
        if now >= state.deadline then release("error", "全市场采集超过600秒上限，原历史保留。"); return end
        if not state.sawData and now >= state.firstDataDeadline then release("error", "180秒内未收到可用拍卖列表，原历史保留。"); return end
        if state.sawData and now - state.lastProgress >= 60 then release("error", "价格读取60秒无有效进展，原历史保留。"); return end
        if state.status == "queued" then
            if not host.acquire() then return end
            if type(InCombatLockdown) == "function" and InCombatLockdown()
                or type(UnitAffectingCombat) == "function" and UnitAffectingCombat("player") then return end
            if type(AH.IsThrottledMessageSystemReady) == "function" and AH.IsThrottledMessageSystemReady() ~= true then return end
            local key, label = Market.scope()
            if not key then release("error", scopeError()); return end
            state.marketKey, state.marketLabel = key, label
            state.status, state.requested, state.observedAt = "scanning", true, epoch()
            noteRequest()
            state.ownQuery = true
            local ok = pcall(AH.ReplicateItems)
            state.ownQuery = false
            if not ok then release("error", "全市场接口请求失败，请等待冷却后重试。") end
            return
        end
        local key = Market.scope()
        if not key then release("cancelled", scopeError()); return end
        if key ~= state.marketKey then release("cancelled", "拍卖市场身份或地点已改变，采集已取消。"); return end
        if not state.quietUntil or not state.work and now < state.quietUntil then return end
        local n = safe(AH.GetNumReplicateItems())
        if not whole(n, 0, 2000000) then release("error", "接口列表行数无效或超过200万行上限。"); return end
        if state.work and state.work.n ~= n then
            state.work, state.processedRows, state.missingRows, state.metadataMissing = nil, 0, 0, 0
        end
        if n == 0 then state.rowCount = 0; return end
        if not state.sawData then state.sawData, state.lastProgress = true, now end
        state.rowCount = n
        if not state.work or state.work.n ~= n then
            state.work = { n = n, index = 0, acc = {}, ids = {}, revision = state.revision, pending = {}, nextPending = {},
                cursor = 1, phase = "reading", resolved = 0, missing = 0, metadataMissing = 0,
                sellRows = 0, bidRows = 0, soldRows = 0 }
            state.processedRows, state.missingRows = 0, 0
        end
        local w = state.work
        if w.phase == "building" and w.dirty then state.work = nil; return end
        state.readStage = w.phase == "loading" and "loading" or "reading"
        if w.waitUntil and now < w.waitUntil then return end
        local beforeIndex, beforeResolved = w.index, w.resolved
        local visited = 0
        while visited < 1000 and milliseconds() - started < 10 and w.phase ~= "building" do
            local index = w.phase == "reading" and w.index or w.pending[w.cursor]
            if index == nil or w.phase == "reading" and w.index >= n then break end
            local ready = readRow(w, index, now)
            if state.work ~= w then return end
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
        state.processedRows, state.missingRows = w.resolved, w.missing
        state.metadataMissing = w.metadataMissing
        if w.index > beforeIndex or w.resolved > beforeResolved then
            state.highIndex, state.highResolved, state.lastProgress = math.max(state.highIndex, w.index), math.max(state.highResolved, w.resolved), now
        end
        if w.phase == "reading" then
            if w.index < n then return end
            if #w.pending > 0 then w.phase, state.readStage = "loading", "loading"; return end
        elseif w.phase == "loading" then
            if w.cursor <= #w.pending then return end
            if #w.nextPending > 0 then
                w.pending, w.nextPending, w.cursor, w.waitUntil = w.nextPending, {}, 1, now + 0.5
                return
            end
        end
        if w.dirty or w.revision ~= state.revision then state.work = nil; return end
        if w.resolved ~= n or w.missing ~= 0 or w.sellRows + w.bidRows + w.soldRows ~= n then return end
        if now < state.quietUntil then return end
        if safe(AH.GetNumReplicateItems()) ~= n then state.work, state.quietUntil = nil, now + 2; return end
        if w.phase ~= "building" then w.phase, w.result, w.names = "building", {}, {} end
        local ids, remaining = w.ids, #w.ids
        local beforeSort = remaining
        for _ = 1, 1000 do
            if remaining == 0 or milliseconds() - started >= 10 then break end
            local id, last = ids[1], ids[remaining]
            ids[remaining] = nil
            remaining = remaining - 1
            local source = w.acc[id]
            w.result[#w.result + 1] = { itemId = source.itemId, name = source.name, price = source.price, quantity = source.quantity }
            if not hasName(source.name) then w.names[#w.names + 1] = #w.result end
            if remaining > 0 then
                local pos = 1
                while pos * 2 <= remaining do
                    local child = pos * 2
                    if child < remaining and ids[child + 1] < ids[child] then child = child + 1 end
                    if last <= ids[child] then break end
                    ids[pos], pos = ids[child], child
                end
                ids[pos] = last
            end
        end
        if remaining < beforeSort then state.lastProgress = now end
        if remaining > 0 then return end
        local finalCount = safe(AH.GetNumReplicateItems())
        if w.dirty or w.revision ~= state.revision or finalCount ~= n then state.work = nil; return end
        w.priceComplete = true
        w.acc, w.ids, w.pending, w.nextPending = nil, nil, nil, nil
        state.itemCount = #w.result
        state.queryReleased, state.requested = true, false
        restoreHelper()
        state.nameMissing = #w.names
        if #w.names == 0 or not (C_Item and type(C_Item.GetItemNameByID) == "function"
            and type(C_Item.RequestLoadItemDataByID) == "function") then finish(w, now); return end
        state.loadQueue, state.loadHead, state.loadTail = {}, 1, 0
        w.phase, w.nameDeadline, w.nameCursor = "naming", math.min(now + 30, state.deadline), 1
        w.nextNames, w.firstNamesPass, w.waitUntil = {}, true, nil
        finishNames(w, now, started)
    end
    function Market.tick()
        local started = milliseconds()
        local ok = pcall(function()
            loadMetadata(monotime(), started)
            step(started)
        end)
        if not ok then state.ownQuery = false; release("error", "全市场数据读取异常，原历史保留。") end
        if state.status == "scanning" and state.work and not state.scheduled and not (state.work.waitUntil and monotime() < state.work.waitUntil)
            and C_Timer and type(C_Timer.After) == "function" then
            local token = { revision = state.revision }
            state.scheduled = token
            C_Timer.After(0, function()
                if state.scheduled ~= token then return end
                state.scheduled = nil
                if state.status == "scanning" and state.revision == token.revision then Market.tick() end
            end)
        end
    end
    return Market
end
