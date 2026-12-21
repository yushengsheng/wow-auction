"""Inventory source fields and cache rules for desktop snapshots and views."""
from __future__ import annotations

from dataclasses import dataclass
import time

from wow_auction.validation import ValidationError, integer, snapshot_text


MAX_INVENTORY_ITEMS = 8000


@dataclass(frozen=True)
class InventorySource:
    key: str
    title: str
    has_status_fields: bool = True
    max_age: int | None = None
    summary_title: str = ""
    total_title: str = ""

    @property
    def at_key(self):
        return self.key + "At"

    @property
    def known_key(self):
        return self.key + "Known"

    @property
    def cached_key(self):
        return self.key + "Cached"

    @property
    def expires_key(self):
        return self.key + "ExpiresAt"

    def default_fields(self):
        fields = {self.at_key: 0}
        if self.has_status_fields:
            fields.update({self.known_key: False, self.cached_key: False})
        if self.max_age is not None:
            fields[self.expires_key] = 0
        return fields

    def is_known(self, inventory):
        if self.has_status_fields:
            return bool(inventory.get(self.known_key))
        return inventory.get(self.at_key, 0) > 0

    def is_cached(self, inventory):
        return self.has_status_fields and bool(inventory.get(self.cached_key))


BAG = InventorySource("bag", "背包", has_status_fields=False)
MAIL = InventorySource("mail", "邮箱", max_age=72 * 3600)
AUCTION = InventorySource("auction", "拍卖在售", summary_title="拍卖", total_title="本人拍卖在售")
SOURCES = (BAG, MAIL, InventorySource("bank", "银行"), AUCTION)
_SOURCE_DEFAULTS = {key: default for source in SOURCES for key, default in source.default_fields().items()}
_EXPIRING_SOURCES = tuple(source for source in SOURCES if source.max_age is not None)


def empty_inventory(identity):
    return {"identity": identity, "items": [], "money": None, **_SOURCE_DEFAULTS}


def snapshot_market_scope(snapshot):
    """Only the current observation can identify the character and market of its quotes."""
    inventory = snapshot.get("inventory")
    if snapshot.get("inventoryStale") or not isinstance(inventory, dict):
        inventory = {}
    market = snapshot.get("auctionMarket") or {}
    return (inventory.get("identity") or snapshot.get("inventoryIdentity") or "",
            inventory.get("marketKey") or market.get("marketKey") or "")


def copy_inventory(inventory):
    """Parsed inventory contains scalar fields and a list of flat, mutable rows."""
    if inventory is None:
        return None
    return {**inventory, "items": [row.copy() for row in inventory.get("items", ())]}


def prepare_inventory_update(projection, previous):
    """Stage a private inventory cache without changing the incoming or prior observation."""
    identity = projection.get("inventoryIdentity", "")
    if identity and previous and previous["identity"] != identity:
        previous = None
    current = projection.get("inventory")
    stale = current is None or projection.get("stale", False)
    if current is None:
        inventory = copy_inventory(previous)
        expire_sources(inventory, retained=True)
    else:
        inventory = copy_inventory(current)
        retain_sources(inventory, previous)
        if not stale:
            identity = inventory["identity"]
    return {**projection, "inventory": inventory, "inventoryIdentity": identity,
            "stale": stale, "deferred": projection.get("deferred", False)}


def parse_inventory(value):
    if value is None:
        return None
    if not isinstance(value, dict) or not isinstance(value.get("items"), list) or len(value["items"]) > MAX_INVENTORY_ITEMS:
        raise ValidationError("库存快照无效")
    if value.get("incomplete"):
        raise ValidationError("背包或钱包尚未完整读取")
    clean = {"identity": snapshot_text(value.get("identity", ""), "库存角色", 256),
             "money": integer(value["money"], "实际余额", 0, 10**15) if "money" in value else None}
    if not clean["identity"]:
        raise ValidationError("库存角色身份缺失")
    if value.get("marketKey"):
        clean["marketKey"] = snapshot_text(value["marketKey"], "库存市场标识", 512)
    if "version" in value:
        if type(value["version"]) is not int or value["version"] != 2:
            raise ValidationError("库存版本无效")
        clean["version"] = 2
    if "revision" in value:
        clean["revision"] = integer(value["revision"], "库存版本序号", 1, 10**15)
    if "provider" in value:
        if not isinstance(value["provider"], str) or value["provider"] not in {"native", "Syndicator"}:
            raise ValidationError("库存来源无效")
        clean["provider"] = value["provider"]
    for key, default in _SOURCE_DEFAULTS.items():
        field = value.get(key, default)
        if type(default) is bool:
            if type(field) is not bool:
                raise ValidationError("库存读取状态无效")
            clean[key] = field
        else:
            clean[key] = integer(field, key, 0, 10**15)
    known_sources = [source for source in SOURCES if source.is_known(clean)]
    for source in known_sources:
        if source.has_status_fields and not clean[source.at_key]:
            clean[source.cached_key] = True
    if "mailMoney" in value:
        amount = integer(value["mailMoney"], "邮箱待领金币", 0, 2**53 - 1)
        at = integer(value.get("mailMoneyAt", clean["mailAt"]), "邮箱金币读取时间", 0, 10**15)
        if clean["mailKnown"] and at:
            clean.update(mailMoney=amount, mailMoneyAt=at)
    clean["items"], seen = [], set()
    for row in value["items"]:
        if not isinstance(row, dict):
            raise ValidationError("库存物品无效")
        item_id = integer(row.get("itemId"), "库存物品 ID", 1, 10000000)
        if item_id in seen:
            raise ValidationError("库存物品重复")
        seen.add(item_id)
        item = {"itemId": item_id, "name": snapshot_text(row.get("name", ""), "库存物品名称", 240)}
        for source in known_sources:
            if row.get(source.key) is not None:
                item[source.key] = integer(row[source.key], "库存数量", 0, 10**12)
        clean["items"].append(item)
    return clean


def _source_expired(inventory, source, *, retained):
    at, expires = inventory.get(source.at_key, 0), inventory.get(source.expires_key, 0)
    now = time.time()
    if at and (now < at or now >= at + source.max_age):
        return True
    if expires:
        return now >= expires
    return retained and not at


def _mail_money_expired(inventory):
    # A later item-only cache from the provider cannot extend the native cash reading.
    if "mailMoney" not in inventory:
        return False
    at = inventory.get("mailMoneyAt", inventory.get("mailAt"))
    return type(at) is not int or not at or not at <= time.time() < at + MAIL.max_age


def _clear_sources(inventory, sources):
    if MAIL in sources or _mail_money_expired(inventory):
        inventory.pop("mailMoney", None)
        inventory.pop("mailMoneyAt", None)
    for source in sources:
        inventory.update(source.default_fields())
        for row in inventory["items"]:
            row.pop(source.key, None)


def _expired_sources(inventory, *, retained=False):
    return [source for source in _EXPIRING_SOURCES if source.is_known(inventory)
            and _source_expired(inventory, source, retained=retained)]


def expire_sources(inventory, *, retained=False):
    if isinstance(inventory, dict):
        _clear_sources(inventory, _expired_sources(inventory, retained=retained))


def expire_display_sources(inventory):
    """Apply the same expiry limits to a displayed copy and the live feed."""
    expired = _expired_sources(inventory)
    if not expired and not _mail_money_expired(inventory):
        return inventory
    updated = copy_inventory(inventory)
    _clear_sources(updated, expired)
    return updated


def retain_sources(inventory, previous):
    expire_sources(inventory)
    if not isinstance(inventory, dict) or not isinstance(previous, dict) or inventory["identity"] != previous["identity"]:
        return
    if inventory.get("marketKey") and previous.get("marketKey") and inventory["marketKey"] != previous["marketKey"]:
        return
    restored_sources = []
    for source in SOURCES:
        if source.is_known(inventory) or not source.is_known(previous):
            continue
        if source.max_age is not None and _source_expired(previous, source, retained=True):
            continue
        restored_sources.append(source)
    if not restored_sources:
        return
    rows = {row["itemId"]: dict(row) for row in inventory["items"]}
    current_ids = set(rows)
    for source in restored_sources:
        inventory[source.at_key] = previous.get(source.at_key, 0)
        if source.has_status_fields:
            inventory[source.known_key], inventory[source.cached_key] = True, True
        if source.max_age is not None:
            inventory[source.expires_key] = previous.get(source.expires_key, 0)
        if source is MAIL and "mailMoney" in previous and not _mail_money_expired(previous):
            inventory.update(mailMoney=previous["mailMoney"], mailMoneyAt=previous.get("mailMoneyAt", inventory["mailAt"]))
        for row in previous["items"]:
            if row.get(source.key, 0) > 0:
                rows.setdefault(row["itemId"], {"itemId": row["itemId"], "name": row["name"]})[source.key] = row[source.key]
    for row in rows.values():
        for source in restored_sources:
            row.setdefault(source.key, 0)
    known_sources = [source.key for source in SOURCES if source.is_known(inventory)]
    for item_id in rows.keys() - current_ids:
        for source in known_sources:
            rows[item_id].setdefault(source, 0)
    inventory["items"] = list(rows.values())
