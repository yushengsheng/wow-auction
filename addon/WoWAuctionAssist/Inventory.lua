-- Read-only character inventory, with explicit cache provenance for hidden sources.
local Inventory = {}
_G.WAA_Inventory = Inventory
local MAX_ITEMS, MAX_SLOTS, MAX_MAILS, MAIL_TTL = 2000, 200, 2000, 72 * 3600
local MAX_COPPER = 9007199254740991
local SOURCES = {"bag", "mail", "bank", "auction"}
local database, cache
local bankOpen, mailOpen, auctionOpen, ownedReady = false, false, false, false
local pendingBank, bankRetries = nil, 0
local pendingMailBalance
local nativeAuctionPinned = false
local dirty, elapsed = true, 0
local published, publishedRevision, providerRetries = nil, nil, 0
local providerEvents, registered = {}, setmetatable({}, {__mode = "k"})

local function safe(fn, ...)
    if type(fn) ~= "function" then return nil end
    local ok, a, b, c, d = pcall(fn, ...)
    if not ok then return nil end
    return a, b, c, d
end

local function plain(value)
    if type(issecretvalue) ~= "function" then return true end
    local ok, secret = pcall(issecretvalue, value)
    return ok and not secret
end

local function number(value, low, high)
    return plain(value) and type(value) == "number" and value == value
        and value >= low and value <= high and value == math.floor(value)
end

local function text(value)
    return plain(value) and type(value) == "string" and #value <= 720
        and not value:find("[%z\1-\31\127]") and value or nil
end

local function now()
    local value = safe(GetServerTime)
    return number(value, 1, 9007199254740991) and value or 0
end

local function identity()
    local guid = text(safe(UnitGUID, "player"))
    if guid and guid ~= "" then return guid end
    local name, realm = text(safe(UnitName, "player")), text(safe(GetRealmName))
    if name and realm and name ~= "" and realm ~= "" then return name .. "@" .. realm end
end

local function itemName(id, fallback)
    local fn = C_Item and C_Item.GetItemInfo or GetItemInfo
    local name = text(safe(fn, id))
    return name or text(fallback) or ""
end

local function add(rows, id, quantity, name)
    if not number(id, 1, 10000000) or not number(quantity, 1, 2000000000) then return false end
    local key = tostring(id)
    if not rows[key] then
        rows[key] = {itemId = id, name = itemName(id, name), quantity = 0}
    end
    rows[key].quantity = rows[key].quantity + quantity
    return rows[key].quantity <= 2000000000000
end

local function validRows(rows)
    if type(rows) ~= "table" then return false end
    local count = 0
    for key, row in pairs(rows) do
        count = count + 1
        if count > MAX_ITEMS or type(row) ~= "table" or not number(row.itemId, 1, 10000000)
            or tostring(row.itemId) ~= key or not number(row.quantity, 1, 2000000000000)
            or not text(row.name) then return false end
    end
    return true
end

local function containerRows(bags, requireSlots)
    if not C_Container or type(C_Container.GetContainerNumSlots) ~= "function"
        or type(C_Container.GetContainerItemInfo) ~= "function" then return nil end
    local rows, count = {}, 0
    for _, bag in ipairs(bags) do
        local slots = safe(C_Container.GetContainerNumSlots, bag)
        if not number(slots, requireSlots and 1 or 0, MAX_SLOTS) then return nil end
        for slot = 1, slots do
            local ok, row = pcall(C_Container.GetContainerItemInfo, bag, slot)
            if not ok or (row ~= nil and type(row) ~= "table") then return nil end
            if type(C_Container.GetContainerItemID) == "function" then
                local idOK, id = pcall(C_Container.GetContainerItemID, bag, slot)
                if not idOK or (id ~= nil and not number(id, 1, 10000000))
                    or (row and id ~= row.itemID) or (not row and id ~= nil) then return nil end
            end
            if row then
                if not add(rows, row.itemID, row.stackCount, row.itemName) then return nil end
                count = count + 1
                if count > MAX_ITEMS then return nil end
            end
        end
    end
    return rows
end

local function bagIndexes()
    local last = number(NUM_BAG_SLOTS, 0, 8) and NUM_BAG_SLOTS or 4
    local reagent = Constants and Constants.InventoryConstants
        and Constants.InventoryConstants.NumReagentBagSlots
    if number(reagent, 0, 2) then last = last + reagent end
    local values = {}
    for index = 0, last do values[#values + 1] = index end
    return values
end

local function bankIndexes()
    local values = {-1}
    local slots = number(NUM_BANKBAGSLOTS, 0, 12) and NUM_BANKBAGSLOTS or 7
    local first = (number(NUM_BAG_SLOTS, 0, 8) and NUM_BAG_SLOTS or 4) + 1
    local bankBag = Enum and Enum.BagIndex and Enum.BagIndex.BankBag_1
    if number(bankBag, 1, 32) then first = bankBag end
    for index = first, first + slots - 1 do values[#values + 1] = index end
    local reagent = Enum and Enum.BagIndex and (Enum.BagIndex.Reagentbank or Enum.BagIndex.ReagentBank)
    if number(reagent, -10, -2) then values[#values + 1] = reagent end
    return values
end

local function bankRows()
    local indexes = Enum and Enum.BagIndex
    local character = Enum and Enum.BankType and Enum.BankType.Character
    if indexes and number(indexes.CharacterBankTab_1, 0, 100) then
        local tabs = C_Bank and safe(C_Bank.FetchPurchasedBankTabData, character)
        if type(tabs) ~= "table" then return nil end
        local bags, count, last = {}, 0, 0
        for index, tab in pairs(tabs) do
            if not number(index, 1, 9) or type(tab) ~= "table" then return nil end
            local bag = indexes["CharacterBankTab_" .. index]
            if not number(bag, 0, 100) or (tab.ID ~= nil and tab.ID ~= bag) then return nil end
            bags[#bags + 1], count = bag, count + 1
            last = math.max(last, index)
        end
        -- An empty tab list can also mean that the bank has not loaded yet.
        if count == 0 or count ~= last then return nil end
        if C_Bank.FetchNumPurchasedBankTabs and safe(C_Bank.FetchNumPurchasedBankTabs, character) ~= count then return nil end
        return containerRows(bags, true)
    end
    local slots = C_Container and safe(C_Container.GetContainerNumSlots, -1)
    return number(slots, 1, MAX_SLOTS) and containerRows(bankIndexes()) or nil
end

local function captureBank()
    -- The bank can close before the next update. Hold this read until we
    -- can publish it together with the matching backpack quantities.
    local rows, at = bankRows(), now()
    if rows and at > 0 then pendingBank = {rows=rows, at=at} end
    bankRetries = 20
end

local function inboxRows()
    if type(GetInboxNumItems) ~= "function" or type(GetInboxItem) ~= "function"
        or type(GetInboxHeaderInfo) ~= "function" then return nil end
    if C_Mail and C_Mail.IsCommandPending and safe(C_Mail.IsCommandPending) ~= false then return nil end
    local loaded, total = safe(GetInboxNumItems)
    if not number(loaded, 0, MAX_MAILS) or not number(total, loaded, MAX_MAILS)
        or loaded ~= total then return nil end
    local rows, attachments, copper = {}, 0, 0
    local slots = number(ATTACHMENTS_MAX_RECEIVE, 1, 32) and ATTACHMENTS_MAX_RECEIVE or 16
    for mail = 1, loaded do
        local ok, _, _, _, _, money, cod, _, expected = pcall(GetInboxHeaderInfo, mail)
        if not ok or not number(money, 0, MAX_COPPER) or not number(cod, 0, MAX_COPPER)
            or not plain(expected) or expected ~= nil and not number(expected, 0, slots) then return nil end
        if cod == 0 then
            if money > MAX_COPPER - copper then return nil end
            copper = copper + money
        end
        local found = 0
        for slot = 1, slots do
            local ok, name, id, _, quantity = pcall(GetInboxItem, mail, slot)
            if not ok or not plain(id) or not plain(name) then return nil end
            if id ~= nil or name ~= nil then
                if not add(rows, id, quantity, name) then return nil end
                found = found + 1
                attachments = attachments + 1
                if attachments > MAX_ITEMS then return nil end
            end
        end
        if expected and expected ~= found then return nil end
    end
    local finalLoaded, finalTotal = safe(GetInboxNumItems)
    if not plain(finalLoaded) or not plain(finalTotal) or finalLoaded ~= loaded or finalTotal ~= total then return nil end
    return rows, copper
end

local function auctionRows()
    local api = C_AuctionHouse
    local active = Enum and Enum.AuctionStatus and Enum.AuctionStatus.Active
    if not auctionOpen or not ownedReady or not api or not number(active, 0, 10)
        or safe(api.HasFullOwnedAuctionResults) ~= true then return nil end
    local count = safe(api.GetNumOwnedAuctions)
    if not number(count, 0, MAX_ITEMS) then return nil end
    local rows, seen = {}, {}
    for index = 1, count do
        local row = safe(api.GetOwnedAuctionInfo, index)
        if type(row) ~= "table" or not number(row.status, 0, 10) then return nil end
        if row.status == active then
            if not number(row.auctionID, 1, 9007199254740991) or seen[row.auctionID]
                or type(row.itemKey) ~= "table" or not add(rows, row.itemKey.itemID, row.quantity) then return nil end
            seen[row.auctionID] = true
        end
    end
    if safe(api.HasFullOwnedAuctionResults) ~= true or safe(api.GetNumOwnedAuctions) ~= count then return nil end
    return rows
end

local function changed()
    cache.revision = (cache.revision or 0) + 1
    published, publishedRevision = nil, nil
end

local function setValue(key, value)
    if cache[key] ~= value then cache[key] = value; changed() end
end

local function sameRows(a, b)
    if a == b then return true end
    if not a or not b then return false end
    for key, row in pairs(a) do
        local other = b[key]
        if not other or other.quantity ~= row.quantity or other.name ~= row.name then return false end
    end
    for key in pairs(b) do if not a[key] then return false end end
    return true
end

local function commit(source, rows, at, cached)
    if not validRows(rows) then return false end
    if not sameRows(cache[source], rows) then cache[source] = rows; changed() end
    setValue(source .. "At", at)
    if source ~= "bag" then setValue(source .. "Cached", cached) end
    return true
end

local function currentProviderCharacter()
    local name, realm = safe(UnitFullName, "player")
    if safe(RegionalUniqueNamesEnabled) == true then
        local first, surname = safe(UnitName, "player")
        local separator = Constants and Constants.CharacterNameSeparatorConsts
            and Constants.CharacterNameSeparatorConsts.CHARACTERNAME_SURNAME_SEPARATOR
        if not text(first) or not text(surname) or not text(separator) then return nil end
        name = first .. separator .. surname
        local rule = Enum and Enum.GameRule
        local check = C_GameRules and C_GameRules.IsGameRuleActive
        if not rule or type(check) ~= "function" then return nil end
        local pvp, rp, hc = safe(check, rule.PvPRuleset), safe(check, rule.RPRuleset), safe(check, rule.HardcoreRuleset)
        if type(pvp) ~= "boolean" or type(rp) ~= "boolean" or type(hc) ~= "boolean" then return nil end
        realm = pvp and (rp and "RPPvP" or "PvP") or (rp and "RP" or (hc and "HC" or "PvE"))
    else
        name = text(name) or text(safe(UnitName, "player"))
        realm = text(realm) or text(safe(GetNormalizedRealmName))
    end
    if text(name) and text(realm) and name ~= "" and realm ~= "" then return name .. "-" .. realm end
end

local function providerData()
    local provider = Syndicator
    local api = type(provider) == "table" and provider.API
    if type(api) ~= "table" then providerRetries = 0; return nil end
    local registry = provider.CallbackRegistry
    if type(registry) == "table" and type(registry.RegisterCallback) == "function" then
        local subscriptions = registered[registry] or {}
        registered[registry] = subscriptions
        local function callback(source)
            return function(_, character, updates)
                if character ~= currentProviderCharacter() or character ~= safe(api.GetCurrentCharacter) then return end
                if source == "bag" then
                    if type(updates) == "table" and ((type(updates.bank) == "table" and next(updates.bank))
                        or type(updates.containerBags) == "table" and updates.containerBags.bank == true) then
                        providerEvents.bank = true
                    end
                else providerEvents[source] = true end
                dirty, providerRetries = true, 20
            end
        end
        local ok = true
        for _, entry in ipairs({{"BagCacheUpdate", "bag"}, {"MailCacheUpdate", "mail"}, {"AuctionsCacheUpdate", "auction"}}) do
            if not subscriptions[entry[1]] then
                subscriptions[entry[1]] = pcall(registry.RegisterCallback, registry, entry[1], callback(entry[2]), Inventory)
            end
            ok = ok and subscriptions[entry[1]]
        end
        -- Ready is emitted before IsReady flips; reading is deferred to OnUpdate.
        if not subscriptions.Ready then
            subscriptions.Ready = pcall(registry.RegisterCallback, registry, "Ready", function() dirty, providerRetries = true, 20 end, Inventory)
        end
        if not ok then return nil end
    end
    if safe(api.IsReady) ~= true then return nil end
    if safe(api.IsBagEventPending) ~= false then return nil end
    local character = text(safe(api.GetCurrentCharacter))
    if not character or character ~= currentProviderCharacter() then return nil end
    local data = safe(api.GetCharacter, character)
    if type(data) == "table" then providerRetries = 0; return data end
end

-- Public cache records are validated independently of their owner's implementation.
-- No provider function, global data table, hook or transaction is modified here.
local function providerRows(value, mode, at)
    if type(value) ~= "table" then return nil end
    local rows, signature, records, nextExpiry = {}, {}, 0, nil
    local function record(row, emptyAllowed)
        if type(row) ~= "table" then return false end
        if emptyAllowed and next(row) == nil then return true end
        if not number(row.itemID, 1, 10000000) or not number(row.itemCount, 1, 2000000000)
            or row.itemLink ~= nil and not text(row.itemLink)
            or row.expirationTime ~= nil and not number(row.expirationTime, 0, 9007199254740991) then return false end
        records = records + 1
        if records > MAX_ITEMS then return false end
        local expiry = row.expirationTime
        signature[#signature + 1] = row.itemID .. ":" .. row.itemCount .. ":" .. (expiry or "")
        if expiry and expiry <= at then return true end
        if expiry and (not nextExpiry or expiry < nextExpiry) then nextExpiry = expiry end
        local fallback = row.itemLink and row.itemLink:match("%[([^%]]+)%]")
        return add(rows, row.itemID, row.itemCount, fallback)
    end
    local containers, lastContainer = 0, 0
    for key, valueRow in pairs(value) do
        if not number(key, 1, mode == "flat" and MAX_ITEMS or 32) then return nil end
        containers = containers + 1
        lastContainer = math.max(lastContainer, key)
        if mode == "flat" then
            if not record(valueRow, false) then return nil end
        else
            if type(valueRow) ~= "table" then return nil end
            local slots = mode == "tabs" and valueRow.slots or valueRow
            if type(slots) ~= "table" then return nil end
            local count, last = 0, 0
            for slot, row in pairs(slots) do
                if not number(slot, 1, MAX_SLOTS) or not record(row, true) then return nil end
                count, last = count + 1, math.max(last, slot)
            end
            if count ~= last then return nil end
        end
    end
    if containers ~= lastContainer then return nil end
    table.sort(signature)
    return rows, table.concat(signature, ";"), nextExpiry, containers
end

local function importProvider(data, at)
    -- An undated bank history cannot supersede a complete character bank read.
    local sources = (cache.bankAt or 0) > 0 and {"mail", "auction"} or {"bank", "mail", "auction"}
    for _, source in ipairs(sources) do
        local expiryKey = source == "mail" and "mailItemExpiresAt" or source .. "ExpiresAt"
        local value, mode = data[source == "auction" and "auctions" or source], "flat"
        if source == "bank" then
            mode = "bags"
            if data.bankTabs ~= nil and type(data.bankTabs) ~= "table" then value = nil
            elseif type(data.bankTabs) == "table" and next(data.bankTabs) then value, mode = data.bankTabs, "tabs" end
        end
        local rows, signature, expiry, containers = providerRows(value, mode, at)
        -- These sources start as {} even before ever being scanned. An explicit
        -- source callback is required to treat a wholly empty history as known 0.
        if rows and (containers > 0 or providerEvents[source]) and not (source == "mail" and mailOpen and cache.mail) then
            local oldSignature = cache[source .. "ProviderSignature"]
            local observation = oldSignature ~= signature or providerEvents[source]
            local expiredItems = cache[expiryKey] and at >= cache[expiryKey]
            local expiredMail = source == "mail" and cache.mail == nil and not observation
            -- The provider rebuilds owned auctions using asynchronous item loads.
            -- A complete native read remains authoritative until an auction mutation.
            local pinnedAuction = source == "auction" and nativeAuctionPinned and not expiredItems
            if not expiredMail and not pinnedAuction and (observation or expiredItems) then
                local same = sameRows(cache[source], rows)
                local sourceAt = same and (cache[source .. "At"] or 0) or 0
                commit(source, rows, sourceAt, true)
                cache[source .. "ProviderSignature"], cache[expiryKey] = signature, expiry
                if source == "mail" and (observation or not cache.mailImportedAt) then setValue("mailImportedAt", at) end
            end
        end
    end
    providerEvents = {}
end

local function mailDeadline()
    if not cache.mail then return 0 end
    local origin = (cache.mailAt or 0) > 0 and cache.mailAt or cache.mailImportedAt
    return number(origin, 1, 9007199254740991 - MAIL_TTL) and origin + MAIL_TTL or 0
end

local function expireMail(at)
    if at == 0 then return end
    -- Provider callbacks can renew item history, but carry no native cash reading.
    local cashAt = cache.mailMoneyAt
    if not cache.mail or not number(cache.mailMoney, 0, MAX_COPPER)
        or not number(cashAt, 1, 9007199254740991) or at < cashAt or at - cashAt >= MAIL_TTL then
        setValue("mailMoney", nil)
        setValue("mailMoneyAt", nil)
    end
    if not cache.mail then return end
    local origin = (cache.mailAt or 0) > 0 and cache.mailAt or cache.mailImportedAt
    if not number(origin, 1, 9007199254740991) or at - origin >= MAIL_TTL or at < origin then
        cache.mail, cache.mailAt, cache.mailItemExpiresAt = nil, 0, nil
        cache.mailMoney, cache.mailMoneyAt = nil, nil
        changed()
    end
end

-- The auction loop needs only one cached count. Never open or rescan the inbox here.
function Inventory.mailCount(id)
    if not cache or cache.identity ~= identity() then return nil end
    local at = now()
    if at == 0 then return nil end
    expireMail(at)
    if not cache.mail or cache.mailItemExpiresAt and at >= cache.mailItemExpiresAt then return nil end
    local row = cache.mail[tostring(id)]
    return row and row.quantity or 0
end

local function bind()
    if not database then return false end
    local key = identity()
    if not key then return false end
    if not cache or cache.identity ~= key then
        local saved = database.inventory
        if (cache and cache.identity ~= key) or (type(saved) == "table" and saved.identity ~= key) then
            bankOpen, mailOpen, auctionOpen, ownedReady = false, false, false, false
            pendingBank, bankRetries = nil, 0
        end
        pendingMailBalance = nil
        nativeAuctionPinned = false
        if type(saved) ~= "table" or saved.identity ~= key then
            saved = {identity = key, bag = {}, bagAt = 0}
        end
        local normalized = false
        for _, source in ipairs(SOURCES) do
            if not validRows(saved[source]) or not number(saved[source .. "At"], 0, 9007199254740991)
                or source == "bag" and saved.bagAt == 0 then
                normalized = normalized or saved[source] ~= nil
                saved[source], saved[source .. "At"] = nil, 0
            end
            if source ~= "bag" and saved[source] and saved[source .. "Cached"] ~= true then
                saved[source .. "Cached"], normalized = true, true
            end
            local expiryKey = source == "mail" and "mailItemExpiresAt" or source .. "ExpiresAt"
            if saved[expiryKey] ~= nil and not number(saved[expiryKey], 1, 9007199254740991) then
                saved[expiryKey] = nil
            end
        end
        cache, database.inventory = saved, saved
        cache.version = 2
        if not number(cache.revision, 1, 999999999999999) then cache.revision = 1 end
        if normalized then changed() end
        if cache.provider ~= "Syndicator" and cache.provider ~= "native" then setValue("provider", "native") end
        if not number(cache.money, 0, MAX_COPPER) then setValue("money", nil) end
        providerEvents, published, publishedRevision = {}, nil, nil
    end
    return true
end

local function refreshContainers(at)
    local bags = containerRows(bagIndexes())
    local ready = commit("bag", bags, at, false)
    if not bankOpen and not pendingBank then
        if cache.bank then setValue("bankCached", true) end
        return ready
    end
    if not bags and bankRetries > 0 then
        if cache.bank then setValue("bankCached", true) end
        return ready
    end
    if bankOpen and commit("bank", bankRows(), at, false) then
        bankRetries = 0
    elseif pendingBank then
        commit("bank", pendingBank.rows, pendingBank.at, true)
    elseif cache.bank then
        setValue("bankCached", true)
    end
    if not bankOpen then bankRetries = 0 end
    pendingBank = nil
    return ready
end

local function refreshWallet()
    local money = safe(GetMoney)
    if not number(money, 0, MAX_COPPER) then return false end
    -- A transfer can reach the wallet before a complete inbox is available.
    if pendingMailBalance and money > pendingMailBalance then
        setValue("mailMoney", nil)
        setValue("mailMoneyAt", nil)
    end
    if not mailOpen then pendingMailBalance = nil end
    setValue("money", money)
    return true
end

local function refreshMail(at)
    if mailOpen then
        local mail, copper = inboxRows()
        if commit("mail", mail, at, false) then
            pendingMailBalance = nil
            setValue("mailMoney", copper)
            setValue("mailMoneyAt", at)
            Inventory.deliveries = nil
            return true
        end
        if cache.mailMoney and cache.mailMoney > 0 then
            pendingMailBalance = pendingMailBalance or cache.money
        end
    end
    if cache.mail then setValue("mailCached", true) end
    return false
end

function Inventory.refresh()
    if not bind() then return false end
    local at = now()
    if at == 0 then return false end
    -- Some clients hide MailFrame without sending MAIL_CLOSED.
    if _G.WAA_Mailbox then mailOpen = _G.WAA_Mailbox.is_open() end
    expireMail(at)
    local provider = providerData()
    if provider then importProvider(provider, at) end
    setValue("provider", provider and "Syndicator" or (cache.provider or "native"))
    local ready = refreshContainers(at)
    refreshMail(at)
    local auctions = auctionRows()
    if auctions then commit("auction", auctions, at, false); nativeAuctionPinned = true
    elseif cache.auction then setValue("auctionCached", true) end
    local walletReady = refreshWallet()
    setValue("incomplete", not (ready and walletReady))
    expireMail(at)
    return ready and walletReady
end

function Inventory.init(db)
    if type(db) ~= "table" then return end
    database, cache, dirty, published, publishedRevision, providerRetries = db, nil, true, nil, nil, 20
    Inventory.refresh()
end

function Inventory.on_event(event, ...)
    if event == "PLAYER_INTERACTION_MANAGER_FRAME_HIDE" then
        if not Enum or not Enum.PlayerInteractionType or (...) ~= Enum.PlayerInteractionType.MailInfo then return end
        event = "MAIL_CLOSED"
    end
    if event == "BANKFRAME_OPENED" then
        bankOpen = true
        captureBank()
    elseif event == "BANKFRAME_CLOSED" then
        bankOpen = false
        if not pendingBank then bankRetries = 0 end
    elseif bankOpen and (event == "PLAYERBANKSLOTS_CHANGED" or event == "BAG_UPDATE_DELAYED"
        or event == "PLAYERBANKBAGSLOTS_CHANGED" or event == "BANK_TABS_CHANGED" or event == "BANK_TAB_SETTINGS_UPDATED") then
        captureBank()
    elseif event == "MAIL_SHOW" then mailOpen = true
    elseif mailOpen and (event == "MAIL_INBOX_UPDATE" or event == "MAIL_SUCCESS") then
        -- The user may close the mailbox before the next throttled update.
        local at = now()
        if at > 0 and bind() and mailOpen then
            refreshMail(at)
            if not refreshWallet() then setValue("incomplete", true) end
        end
    elseif event == "MAIL_CLOSED" then
        mailOpen = false
        if cache and cache.mail then setValue("mailCached", true) end
    elseif event == "AUCTION_HOUSE_SHOW" then auctionOpen, ownedReady = true, false
    elseif event == "AUCTION_HOUSE_CLOSED" then auctionOpen, ownedReady = false, false
    elseif event == "OWNED_AUCTIONS_UPDATED" then ownedReady = auctionOpen
    elseif event == "AUCTION_HOUSE_AUCTION_CREATED" or event == "AUCTION_CANCELED"
        or event == "AUCTION_HOUSE_AUCTIONS_EXPIRED" or event == "AUCTION_HOUSE_SHOW_FORMATTED_NOTIFICATION" then
        ownedReady, nativeAuctionPinned = false, false
    elseif event == "PLAYER_ENTERING_WORLD" then
        Inventory.deliveries = nil
        bankOpen, mailOpen, auctionOpen, ownedReady, nativeAuctionPinned = false, false, false, false, false
        pendingBank, bankRetries = nil, 0
    end
    if event == "PLAYER_LOGIN" or event == "ADDON_LOADED" or event == "BAG_UPDATE_DELAYED" then providerRetries = 20 end
    dirty = true
end

local function publication(arr)
    local result = {}
    for key, value in pairs(published) do result[key] = value end
    result.items = arr(published.items)
    return result
end

function Inventory.snapshot(arr)
    arr = arr or function(value) return value or {} end
    if not bind() then return nil end
    -- Expiry does not renew merely because the interface republishes a snapshot.
    local at = now()
    expireMail(at)
    if at > 0 and ((cache.mailItemExpiresAt and at >= cache.mailItemExpiresAt)
        or (cache.auctionExpiresAt and at >= cache.auctionExpiresAt)) then
        Inventory.refresh()
        for _, source in ipairs({"mail", "auction"}) do
            local key = source == "mail" and "mailItemExpiresAt" or source .. "ExpiresAt"
            if cache[key] and at >= cache[key] then cache[key] = nil end
        end
    end
    if published and publishedRevision == cache.revision then
        return publication(arr)
    end
    local merged = {}
    for _, source in ipairs(SOURCES) do
        for key, row in pairs(cache[source] or {}) do
            local value = merged[key] or {itemId = row.itemId, name = row.name}
            if value.name == "" then value.name = row.name end
            value[source] = row.quantity
            merged[key] = value
        end
    end
    local items = arr()
    for _, value in pairs(merged) do
        if value.name == "" then value.name = itemName(value.itemId) end
        for _, source in ipairs(SOURCES) do
            if cache[source] then value[source] = value[source] or 0 end
        end
        items[#items + 1] = value
    end
    table.sort(items, function(a, b) return a.itemId < b.itemId end)
    published = {identity = cache.identity, money = cache.money, bagAt = cache.bagAt or 0,
        incomplete = cache.incomplete or nil,
        mailMoney = cache.mailMoney, mailMoneyAt = cache.mailMoneyAt,
        mailAt = cache.mailAt or 0, mailExpiresAt = mailDeadline(), bankAt = cache.bankAt or 0,
        auctionAt = cache.auctionAt or 0, auctionKnown = cache.auction ~= nil,
        mailKnown = cache.mail ~= nil, bankKnown = cache.bank ~= nil,
        mailCached = cache.mail ~= nil and cache.mailCached == true,
        bankCached = cache.bank ~= nil and cache.bankCached == true,
        auctionCached = cache.auction ~= nil and cache.auctionCached == true,
        provider = cache.provider or "native", version = 2, revision = cache.revision, items = items}
    publishedRevision = cache.revision
    return publication(arr)
end

local frame = CreateFrame("Frame")
for _, event in ipairs({"PLAYER_LOGIN", "PLAYER_ENTERING_WORLD", "PLAYER_MONEY", "BAG_UPDATE_DELAYED",
    "BANKFRAME_OPENED", "BANKFRAME_CLOSED", "PLAYERBANKSLOTS_CHANGED", "PLAYERBANKBAGSLOTS_CHANGED",
    "MAIL_SHOW", "MAIL_CLOSED", "MAIL_INBOX_UPDATE", "MAIL_SUCCESS", "PLAYER_INTERACTION_MANAGER_FRAME_HIDE",
    "GET_ITEM_INFO_RECEIVED", "ADDON_LOADED",
    "BANK_TABS_CHANGED", "BANK_TAB_SETTINGS_UPDATED", "AUCTION_HOUSE_SHOW", "AUCTION_HOUSE_CLOSED", "OWNED_AUCTIONS_UPDATED",
    "AUCTION_HOUSE_AUCTION_CREATED", "AUCTION_CANCELED", "AUCTION_HOUSE_AUCTIONS_EXPIRED",
    "AUCTION_HOUSE_SHOW_FORMATTED_NOTIFICATION", "AUCTION_HOUSE_PURCHASE_COMPLETED", "COMMODITY_PURCHASE_SUCCEEDED"}) do
    pcall(frame.RegisterEvent, frame, event)
end
frame:SetScript("OnEvent", function(_, event, ...) Inventory.on_event(event, ...) end)
frame:SetScript("OnUpdate", function(_, delta)
    elapsed = elapsed + delta
    if elapsed < 0.25 then return end
    elapsed = 0
    if dirty or providerRetries > 0 or bankRetries > 0 then
        dirty = false
        bankRetries = math.max(0, bankRetries - 1)
        providerRetries = math.max(0, providerRetries - 1)
        Inventory.refresh()
    end
end)
