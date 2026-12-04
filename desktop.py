"""WAA1 desktop controller. Startup never sends input or starts trading."""
from __future__ import annotations

import argparse
import copy
from dataclasses import asdict, dataclass, fields
import json
import math
import os
from pathlib import Path
import queue
import random
import sys
import threading
import time
import uuid

from winbridge import BridgeError, ControllerLock, F12Listener, FocusError, InputBusy, InputStopped, ProcessChanged, SnapshotUnavailable, WindowsBridge, find_game_exe


RESOURCE_ROOT = Path(__file__).resolve().parent
ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else RESOURCE_ROOT
APP_VERSION = "0.6.0"
PROTOCOL = "WAA1"
MAX_COPPER = 100_000_000
POLL_SECONDS = 2.0
ACTION_TIMEOUT = 15.0
SELL_ACTION_TIMEOUT = 20.0


class ValidationError(ValueError):
    pass


class RequestCancelled(InputStopped):
    """A queued request was superseded by a newer explicit stop generation."""


class AuctionHouseClosed(ValidationError):
    """An ARM observation closed safely before step could send its action key."""

    def __init__(self, snapshot):
        super().__init__("拍卖行已关闭，当前动作尚未发送交易键")
        self.snapshot = snapshot


class ActionWithdrawn(ValidationError):
    """The addon explicitly cancelled this exact ARM target without submission."""

    def __init__(self, snapshot):
        super().__init__("当前动作已明确取消，等待新行情")
        self.snapshot = snapshot


def integer(value, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, str):
        if not value.isascii() or not value.isdecimal():
            raise ValidationError(f"{label}必须是整数")
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValidationError(f"{label}必须在 {minimum} 至 {maximum} 之间")
    return value


def copper_text(value: int) -> str:
    value = integer(value, "铜币", 0, 10**15)
    gold, rest = divmod(value, 10000)
    silver, copper = divmod(rest, 100)
    return f"{gold}金{silver}银{copper}铜"


def money_to_copper(gold, silver, copper) -> int:
    total = (integer(gold, "金币", 0, MAX_COPPER // 10000) * 10000
             + integer(silver, "银币", 0, 99) * 100
             + integer(copper, "铜币", 0, 99))
    return integer(total, "总价", 0, MAX_COPPER)


@dataclass(frozen=True)
class Rule:
    itemId: int
    buyMax: int = 0
    buyBatch: int = 1
    buyCap: int = 1
    sellMin: int = 0
    sellFallback: int = 0
    sellBatch: int = 0
    maxListed: int = 0
    enabled: bool = True
    buyEnabled: bool = True
    sellEnabled: bool = True
    sellMode: str = "floor"
    minSellers: int = 2
    minQuantity: int = 50
    filterEnabled: bool = True
    costCopper: int | None = None
    feeBps: int = 500
    strategyEnabled: bool = False
    strategyThreshold: int = 100

    @classmethod
    def parse(cls, value: dict) -> "Rule":
        legacy = {"cancelBelow", "cancelUndercut"}
        required = {"itemId", "buyMax", "buyBatch", "buyCap", "sellMin", "sellFallback", "sellBatch", "maxListed"}
        if not isinstance(value, dict) or not required <= set(value) or set(value) - ({f.name for f in fields(cls)} | legacy):
            raise ValidationError("物品规则字段不完整或不受支持")
        limits = {
            "itemId": (1, 10_000_000), "buyMax": (0, MAX_COPPER),
            "buyBatch": (0, 10_000), "buyCap": (1, 10_000),
            "sellMin": (0, MAX_COPPER), "sellFallback": (0, MAX_COPPER),
            "sellBatch": (0, 10_000), "maxListed": (0, 10_000),
            "minSellers": (0, 100_000_000), "minQuantity": (0, 100_000_000),
            "strategyThreshold": (0, 100_000_000),
        }
        labels = {"itemId": "物品 ID", "buyMax": "买入最高单价", "buyBatch": "每次买入数量",
                  "buyCap": "累计买入上限", "sellMin": "卖出最低单价", "sellFallback": "无单兜底价",
                  "sellBatch": "每次卖出数量", "maxListed": "在售数量上限",
                  "minSellers": "最低卖家人数", "minQuantity": "最低市场数量", "strategyThreshold": "前方库存阈值"}
        defaults = {"minSellers": 2, "minQuantity": 50, "strategyThreshold": 100}
        normalized = {key: integer(value.get(key, defaults.get(key)), labels[key], *bounds) for key, bounds in limits.items()}
        for key in ("enabled", "buyEnabled", "sellEnabled", "filterEnabled", "strategyEnabled"):
            default = bool(normalized["buyMax"] and normalized["buyBatch"]) if key == "buyEnabled" else bool(normalized["sellBatch"]) if key == "sellEnabled" else key != "strategyEnabled"
            flag = value.get(key, default)
            if type(flag) is not bool:
                raise ValidationError(f"{key}必须是勾选开关")
            normalized[key] = flag
        mode = value.get("sellMode", "floor")
        if mode not in ("market", "floor"):
            raise ValidationError("卖出模式必须是市价或指定底价")
        normalized["sellMode"] = mode
        cost = value.get("costCopper")
        normalized["costCopper"] = None if cost is None else integer(cost, "手工单位成本", 0, MAX_COPPER)
        normalized["feeBps"] = integer(value.get("feeBps", 500), "估计手续费比例", 0, 10000)
        if normalized["sellEnabled"] and normalized["sellBatch"] and not normalized["maxListed"]:
            raise ValidationError("启用卖出时，在售上限必须大于 0")
        if normalized["sellEnabled"] and normalized["sellBatch"] and mode == "floor" and 0 < normalized["sellFallback"] < normalized["sellMin"]:
            raise ValidationError("无单兜底价不能低于卖出最低价")
        return cls(**normalized)

    def wire(self) -> str:
        values = [self.itemId, self.buyMax, self.buyBatch, self.buyCap, self.sellMin,
                  self.sellFallback, self.sellBatch, self.maxListed, 0, 0,
                  int(self.enabled), int(self.buyEnabled), int(self.sellEnabled),
                  int(self.sellMode == "floor"), self.minSellers, self.minQuantity, int(self.filterEnabled),
                  int(self.strategyEnabled), 0]
        return ",".join(map(str, values))


@dataclass(frozen=True)
class Config:
    interval: int = 150
    budget: int = 19
    jump_interval: int = 150
    game_exe: str = ""
    rules: tuple[Rule, ...] = (
        Rule(3372, sellMin=46, sellFallback=100, sellBatch=5, maxListed=5),
        Rule(3371, buyMax=19, buyBatch=1, buyCap=1),
    )
    interval_max: int | None = None
    jump_interval_max: int | None = None

    def __post_init__(self):
        for name in ("interval", "jump_interval"):
            if getattr(self, name + "_max") is None:
                minimum = getattr(self, name)
                object.__setattr__(self, name + "_max", 210 if minimum == 150 else minimum)

    @classmethod
    def parse(cls, value: dict) -> "Config":
        if not isinstance(value, dict):
            raise ValidationError("配置必须是 JSON 对象")
        if set(value) - {"interval", "interval_max", "budget", "jump_interval", "jump_interval_max", "game_exe", "rules"}:
            raise ValidationError("配置含不支持的字段")
        rules = value.get("rules", [asdict(r) for r in cls().rules])
        if not isinstance(rules, list) or not 0 <= len(rules) <= 30:
            raise ValidationError("最多 30 条物品规则")
        parsed = tuple(Rule.parse(r) for r in rules)
        if len({r.itemId for r in parsed}) != len(parsed):
            raise ValidationError("物品 ID 不能重复")
        interval = integer(value.get("interval", 150), "查价间隔", 30, 86400)
        interval_max = integer(value.get("interval_max", interval if "interval" in value else 210), "查价最大间隔", interval, 86400)
        jump_interval = integer(value.get("jump_interval", 150), "轻微移动间隔", 0, 86400)
        jump_max = integer(value.get("jump_interval_max", jump_interval if "jump_interval" in value else 210), "轻微移动最大间隔", jump_interval, 86400)
        if 0 < jump_interval < 30:
            raise ValidationError("轻微移动间隔至少 30 秒，0 为关闭")
        if jump_interval == 0 and jump_max != 0:
            raise ValidationError("关闭轻微移动时，最小和最大间隔都必须为 0")
        game_exe = value.get("game_exe", "")
        if not isinstance(game_exe, str) or len(game_exe) > 32768:
            raise ValidationError("游戏路径无效")
        return cls(interval,
                   integer(value.get("budget", 19), "全程买入预算", 0, MAX_COPPER),
                   jump_interval, game_exe, parsed, interval_max, jump_max)

    def to_dict(self) -> dict:
        return {"interval": self.interval, "budget": self.budget,
                "jump_interval": self.jump_interval, "game_exe": self.game_exe,
                "rules": [asdict(rule) for rule in self.rules], "interval_max": self.interval_max,
                "jump_interval_max": self.jump_interval_max}


def load_config(path: Path) -> Config:
    if not path.exists():
        return Config(rules=(), budget=0)
    try:
        if path.stat().st_size > 256_000:
            raise ValidationError("配置文件过大")
        return Config.parse(json.loads(path.read_text(encoding="utf-8-sig")))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ValidationError("读取配置失败；原配置已保留") from None


def save_config(path: Path, config: Config):
    # A sibling temporary file lets replace remain atomic on the same volume.
    payload = json.dumps(Config.parse(config.to_dict()).to_dict(), ensure_ascii=False, indent=2)
    temp = path.with_name(path.name + ".new")
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except OSError:
        raise ValidationError("配置保存失败，原配置未被替换") from None


def _text(value, label, maximum=512):
    if not isinstance(value, str) or len(value) > maximum:
        raise ValidationError(f"快照 {label} 无效")
    return value


def _number(value, label, maximum=10**15):
    if type(value) not in (int, float) or not 0 <= value <= maximum or not math.isfinite(value):
        raise ValidationError(f"快照 {label} 无效")
    return value


def parse_intent(value: dict) -> dict:
    if not isinstance(value, dict):
        raise ValidationError("动作意图无效")
    if not value:
        return {}
    clean = {name: integer(value[name], name, 0, 10**15)
             for name in ("itemId", "qty", "total", "price")}
    if clean["itemId"] < 1 or clean["qty"] < 1:
        raise ValidationError("动作意图物品或数量无效")
    if "auctionId" in value:
        clean["auctionId"] = integer(value["auctionId"], "挂单 ID", 0, 10**15)
    if "cancelNew" in value:
        if type(value["cancelNew"]) is not bool:
            raise ValidationError("专用撤回标志无效")
        clean["cancelNew"] = value["cancelNew"]
    if "postActionId" in value:
        clean["postActionId"] = _text(value["postActionId"], "来源上架动作", 128)
        if clean["postActionId"] and (not clean["postActionId"].isascii() or not clean["postActionId"].isalnum()):
            raise ValidationError("来源上架动作 ID 无效")
    return clean


def parse_market_item(item: dict) -> dict:
    if not isinstance(item, dict):
        raise ValidationError("行情条目无效")
    clean = {"id": integer(item["id"], "物品 ID", 1, 10_000_000),
             "name": _text(item["name"], "name", 256)}
    for key in ("price", "available", "owned", "bag", "bought", "sold", "at"):
        clean[key] = integer(item[key], key, 0, 10**15)
    clean["runBought"] = integer(item.get("runBought", 0), "本轮物品买入数量", 0, 10**15)
    clean["runBoughtKnown"] = "runBought" in item
    for key in ("rawPrice", "filteredLevels", "effectiveLevel", "priceSellers", "priceQuantity",
                "minSellers", "minQuantity", "scanSeq", "ownRowRank", "ownPriceRank", "ownPrice",
                "aheadQuantity", "strategyReferencePrice"):
        clean[key] = integer(item.get(key, item["price"] if key == "rawPrice" else 0), key, 0, 10**15)
    for key in ("complete", "sellerCountKnown", "filterEnabled", "ownRowRankKnown",
                "ownPriceRankKnown", "ownAtLowest", "queueRankKnown", "priceLevelsTruncated", "aheadQuantityKnown"):
        value = item.get(key, False)
        if type(value) is not bool:
            raise ValidationError(f"行情 {key} 必须是布尔值")
        clean[key] = value
    seller_bound_present = "priceSellersLowerBound" in item or clean["sellerCountKnown"]
    if clean["sellerCountKnown"] and clean["priceSellers"] > clean["priceQuantity"]:
        raise ValidationError("有效价精确卖家人数超过物品数量")
    seller_bound = item.get("priceSellersLowerBound", clean["priceSellers"] if clean["sellerCountKnown"] else 0)
    if type(seller_bound) is not int:
        raise ValidationError("有效价卖家人数下界必须是整数")
    clean["priceSellersLowerBound"] = integer(
        seller_bound, "有效价卖家人数下界", 0, clean["priceQuantity"])
    if clean["sellerCountKnown"] and clean["priceSellersLowerBound"] > clean["priceSellers"]:
        raise ValidationError("有效价人数下界超过已知精确人数")
    clean["kind"] = _text(item.get("kind", "unknown"), "物品类型", 32)
    status = item.get("priceStatus", "unknown")
    if status not in {"valid", "empty", "filtered", "unknown", "disabled", "unsupported"}:
        raise ValidationError("行情有效价状态无效")
    clean["priceStatus"] = status
    strategy = item.get("strategyState", "unknown")
    if strategy not in {"disabled", "first_batch", "wait_sellout", "append_batch", "wait_interval", "follow_lower", "limit", "unknown"}:
        raise ValidationError("行情策略状态无效")
    clean["strategyState"] = strategy
    clean["strategyReason"] = _text(item.get("strategyReason", ""), "策略等待原因", 128)
    clean["queuePosition"] = _text(item.get("queuePosition", "unknown"), "同价顺位", 32)
    for key in ("enabled", "running"):
        flag = item.get(key, False)
        if type(flag) is not bool:
            raise ValidationError("物品运行状态无效")
        clean[key] = flag
    clean["configRevision"] = integer(item.get("configRevision", 0), "物品配置版本", 0, 10**15)
    if status == "valid" and (not clean["complete"] or clean["price"] <= 0):
        raise ValidationError("有效价缺少完整行情证据")
    if status == "valid" and clean["filterEnabled"] and not (
            ((clean["sellerCountKnown"] and clean["priceSellers"] >= clean["minSellers"])
             or (seller_bound_present and clean["priceSellersLowerBound"] >= clean["minSellers"]))
            and clean["priceQuantity"] >= clean["minQuantity"]):
        raise ValidationError("有效价未通过人数与数量条件")
    levels = item.get("priceLevels", [])
    if not isinstance(levels, list) or len(levels) > 20:
        raise ValidationError("价档摘要数量无效")
    clean["priceLevels"] = []
    for level in levels:
        if not isinstance(level, dict) or type(level.get("sellersKnown")) is not bool:
            raise ValidationError("价档摘要无效")
        row = {key: integer(level.get(key, 0), key, 0, 10**15)
               for key in ("price", "quantity", "sellers", "rowCount", "ownQuantity")}
        row["sellersKnown"] = level["sellersKnown"]
        if row["sellersKnown"] and row["sellers"] > row["quantity"]:
            raise ValidationError("价档精确卖家人数超过物品数量")
        lower_bound = level.get("sellersLowerBound", row["sellers"] if row["sellersKnown"] else 0)
        if type(lower_bound) is not int:
            raise ValidationError("价档卖家人数下界必须是整数")
        row["sellersLowerBound"] = integer(
            lower_bound, "价档卖家人数下界", 0, row["quantity"])
        if row["sellersKnown"] and row["sellersLowerBound"] > row["sellers"]:
            raise ValidationError("价档人数下界超过已知精确人数")
        clean["priceLevels"].append(row)
    return clean


def parse_transaction_record(value: dict, *, receipt: bool = False) -> dict:
    if not isinstance(value, dict):
        raise ValidationError("发布复核记录无效")
    if not value:
        return {}
    clean = {"sourceSession": _text(value["sourceSession"], "原交易会话", 128),
             "actionId": _text(value["actionId"], "原交易动作", 128), "kind": _text(value["kind"], "原交易类型", 32)}
    if (not clean["actionId"] or not clean["actionId"].isascii() or not clean["actionId"].isdecimal()
            or clean["kind"] not in {"buy", "sell", "cancel"}):
        raise ValidationError("原交易身份无效")
    for key, low, high in (("itemId", 1, 10_000_000), ("qty", 1, 10_000),
                           ("price", 0, 10**12), ("total", 0, 10**15),
                           ("at", 1, 10**15), ("createdAuctionId", 0, 2**53 - 1)):
        clean[key] = integer(value[key], key, low, high)
    if clean["kind"] == "sell" and (clean["price"] <= 0 or clean["total"] != 0):
        raise ValidationError("发布交易价格或总额无效")
    if receipt:
        if not clean["sourceSession"] or clean["kind"] != "sell" or value["status"] != "confirmed":
            raise ValidationError("发布复核回执无效")
        clean["status"] = "confirmed"
        clean["verifiedAt"] = integer(value["verifiedAt"], "复核时间", clean["at"], 10**15)
    else:
        baseline = value["baseline"]
        if not isinstance(baseline, list) or len(baseline) > 100 or type(value["baselineComplete"]) is not bool:
            raise ValidationError("发布交易基线无效")
        clean["baseline"], seen = [], set()
        for row in baseline:
            if not isinstance(row, dict):
                raise ValidationError("发布交易基线条目无效")
            auction_id = integer(row["auctionId"], "基线挂单 ID", 1, 2**53 - 1)
            if auction_id in seen:
                raise ValidationError("发布交易基线挂单重复")
            seen.add(auction_id)
            clean["baseline"].append({"auctionId": auction_id, "quantity": integer(row["quantity"], "基线数量", 0, 10**9)})
        clean["baselineComplete"] = value["baselineComplete"]
    return clean


def sell_record_matches(pending: dict | None, record: dict) -> bool:
    return bool(pending and record and pending.get("pending") == "sell" and record.get("kind") == "sell"
                and pending.get("session") == record.get("sourceSession")
                and pending.get("actionId") == record.get("actionId")
                and all(pending["intent"].get(key) == record.get(key) for key in ("itemId", "qty", "price", "total")))


def parse_receipts(value) -> list[dict]:
    if not isinstance(value, list) or len(value) > 1000:
        raise ValidationError("确认交易回执数量无效")
    result = []
    for receipt in value:
        if not isinstance(receipt, dict):
            raise ValidationError("确认交易回执无效")
        clean = {"sourceSession": _text(receipt["sourceSession"], "回执来源会话", 128),
                 "actionId": _text(receipt["actionId"], "回执动作", 128),
                 "kind": _text(receipt["kind"], "回执类型", 32), "status": "confirmed"}
        if (not clean["sourceSession"] or not clean["actionId"] or not clean["actionId"].isascii()
                or not clean["actionId"].isdecimal() or clean["kind"] not in {"buy", "sell", "cancel"}
                or receipt["status"] != "confirmed"):
            raise ValidationError("确认交易回执身份无效")
        for key, low, high in (("itemId", 1, 10000000), ("qty", 1, 10000), ("total", 0, 10**15),
                               ("price", 0, 10**12), ("at", 1, 10**15), ("auctionId", 0, 2**53 - 1)):
            clean[key] = integer(receipt[key], key, low, high)
        if clean["kind"] == "buy" and (clean["total"] <= 0 or clean["price"] <= 0):
            raise ValidationError("买入回执缺少实际成交金额")
        if clean["kind"] == "sell" and (clean["total"] != 0 or clean["price"] <= 0):
            raise ValidationError("发布回执不是实际售出收入")
        result.append(clean)
    return result


def action_wait_timeout(snapshot: dict, pending: dict | None = None) -> float:
    kind = (pending or {}).get("pending") or snapshot.get("pendingTx", {}).get("kind") or snapshot.get("pending")
    return SELL_ACTION_TIMEOUT if kind == "sell" else ACTION_TIMEOUT


def parse_snapshot(text: str) -> dict:
    """Whitelist game-exported values; never return arbitrary clipboard fields."""
    if len(text) > 1_000_000:
        raise ValidationError("快照超过大小上限")
    try:
        raw = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        raise ValidationError("未收到有效的 WAA1 快照；没有记录剪贴板原文") from None
    if not isinstance(raw, dict) or raw.get("protocol") != PROTOCOL or raw.get("version") != "0.1.0":
        raise ValidationError("快照协议或版本不匹配")
    try:
        result = {"protocol": PROTOCOL, "version": "0.1.0",
                  "session": _text(raw["session"], "session", 128),
                  "seq": integer(raw["seq"], "快照序号", 1, 10**15),
                  "ack": _text(raw["ack"], "ack", 128),
                  "phase": _text(raw["phase"], "phase", 32),
                  "pending": _text(raw["pending"], "pending", 32),
                  "error": _text(raw["error"], "error"),
                  "scan": _number(raw["scan"], "scan"),
                  "nextScan": _number(raw["nextScan"], "nextScan"),
                  "spent": integer(raw["spent"], "已花费", 0, 10**15),
                  "buyCount": integer(raw["buyCount"], "购买数量", 0, 10**15)}
        for name in ("ah", "running"):
            if type(raw[name]) is not bool:
                raise ValidationError(f"快照 {name} 必须是布尔值")
            result[name] = raw[name]
        if not result["session"] or result["phase"] not in {"idle", "scanning", "ready", "wait", "error"}:
            raise ValidationError("快照会话或状态无效")
        if result["pending"] not in {"", "buy", "confirm", "sell", "cancel"}:
            raise ValidationError("快照待执行动作无效")
        result["actionId"] = _text(raw["actionId"], "actionId", 128)
        if result["actionId"] and (not result["actionId"].isascii() or not result["actionId"].isalnum()):
            raise ValidationError("动作 ID 无效")
        if bool(result["pending"]) != bool(result["actionId"]):
            raise ValidationError("待执行动作与 ID 不一致")
        if type(raw["transaction"]) is not bool:
            raise ValidationError("交易状态必须为布尔值")
        result["transaction"] = raw["transaction"]
        if type(raw.get("unknown", False)) is not bool:
            raise ValidationError("未决交易标志无效")
        result["unknown"] = raw.get("unknown", False)
        result["runId"] = _text(raw.get("runId", ""), "本轮运行标记", 128)
        result["runStartRequest"] = _text(raw.get("runStartRequest", ""), "本轮开始请求", 64)
        if type(raw.get("runActive", False)) is not bool:
            raise ValidationError("本轮运行意图必须为布尔值")
        result["runActive"] = raw.get("runActive", False)
        for name in ("cycleId", "nextScanAt", "scanInterval"):
            result[name] = integer(raw.get(name, 0), name, 0, 10**15)
        result["runSpent"] = integer(raw.get("runSpent", 0), "本轮支出", 0, 10**15)
        result["runBuyCount"] = integer(raw.get("runBuyCount", 0), "本轮买入数量", 0, 10**15)
        result["configAck"] = _text(raw.get("configAck", ""), "已应用配置请求", 64)
        result["configRevision"] = integer(raw.get("configRevision", 0), "已应用配置版本", 0, 10**15)
        result["pendingTx"] = parse_transaction_record(raw.get("pendingTx", {}))
        result["reconciledSell"] = parse_transaction_record(raw.get("reconciledSell", {}), receipt=True)
        result["receipts"] = parse_receipts(raw.get("receipts", []))
        result["receiptEvicted"] = integer(raw.get("receiptEvicted", 0), "已淘汰历史回执数", 0, 10**15)
        if type(raw.get("ownedComplete", False)) is not bool:
            raise ValidationError("自有挂单完整性无效")
        result["ownedComplete"] = raw.get("ownedComplete", False)
        owned = raw.get("owned", [])
        if not isinstance(owned, list) or len(owned) > 1000:
            raise ValidationError("自有挂单摘要数量无效")
        result["owned"] = []
        for row in owned:
            if not isinstance(row, dict):
                raise ValidationError("自有挂单摘要无效")
            result["owned"].append({key: integer(row[key], key, low, high) for key, low, high in (
                ("auctionId", 1, 2**53 - 1), ("itemId", 1, 10000000), ("quantity", 0, 10**9),
                ("unitPrice", 0, 10**15), ("totalPrice", 0, 10**15), ("status", 0, 10))})
        result["intent"] = parse_intent(raw["intent"])
        if bool(result["pending"]) != bool(result["intent"]):
            raise ValidationError("动作意图缺失或不匹配")
        result["lastResult"] = {}
        if not isinstance(raw["lastResult"], dict):
            raise ValidationError("动作结果无效")
        if raw["lastResult"]:
            result_id = _text(raw["lastResult"]["actionId"], "结果动作 ID", 128)
            status = raw["lastResult"]["status"]
            if not result_id or status not in {"prepared", "confirmed", "not_sent", "target_sold"}:
                raise ValidationError("动作结果无效")
            result["lastResult"] = {"actionId": result_id, "status": status}
        result["lastPost"] = {}
        post = raw.get("lastPost", {})
        if not isinstance(post, dict):
            raise ValidationError("新挂单记录无效")
        if post:
            if type(post["safe"]) is not bool or type(post["cancelled"]) is not bool:
                raise ValidationError("新挂单白名单状态无效")
            auctions = post["auctions"]
            if not isinstance(auctions, list) or len(auctions) > 1 or (post["safe"] and len(auctions) != 1):
                raise ValidationError("新挂单白名单数量无效")
            clean_auctions = []
            for auction in auctions:
                clean_auctions.append({key: integer(auction[key], key, 1 if key != "unitPrice" else 0, 10**15)
                                       for key in ("auctionId", "itemId", "quantity", "unitPrice")})
            result["lastPost"] = {"session": _text(post["session"], "新挂单会话", 128),
                                  "actionId": _text(post["actionId"], "新挂单动作 ID", 128),
                                  "safe": post["safe"], "cancelled": post["cancelled"], "auctions": clean_auctions}
            if "sold" in post:
                if type(post["sold"]) is not bool:
                    raise ValidationError("新挂单已售状态无效")
                result["lastPost"]["sold"] = post["sold"]
        if "telemetry" in raw:
            telemetry = raw["telemetry"]
            if not isinstance(telemetry, dict):
                raise ValidationError("静默遥测无效")
            result["telemetry"] = {"challenge": _text(telemetry["challenge"], "challenge", 32),
                                   "frameSeq": integer(telemetry["frameSeq"], "遥测序号", 1, 10**15),
                                   "publishedAt": _number(telemetry["publishedAt"], "发布时间"),
                                   "receiverNonce": _text(telemetry.get("receiverNonce", ""), "receiverNonce", 128),
                                   "bootstrapNonce": _text(telemetry.get("bootstrapNonce", ""), "bootstrapNonce", 32),
                                   "receiverRemaining": _number(telemetry.get("receiverRemaining", 0), "接收剩余时间"),
                                   "reject": _text(telemetry.get("reject", ""), "接收状态", 128)}
            for key in ("receiverReady", "uiBusy", "manualBusy", "focusCheckSupported"):
                if key in telemetry:
                    if type(telemetry[key]) is not bool:
                        raise ValidationError("静默遥测布尔字段无效")
                    result["telemetry"][key] = telemetry[key]
            for key in ("transportGeneration", "receiverOpenedAt"):
                if key in telemetry:
                    result["telemetry"][key] = _number(telemetry[key], key)
            keys = telemetry.get("keys", {})
            if not isinstance(keys, dict):
                raise ValidationError("后台按键映射无效")
            result["telemetry"]["keys"] = {key: _text(keys.get(key, ""), key, 32) for key in ("mode", "action", "command", "diagnostic", "bootstrapZero", "bootstrapOne", "bootstrapCommit")}
            result["telemetry"]["uiVersion"] = _text(telemetry.get("uiVersion", ""), "UI版本", 64)
            result["telemetry"]["rulesVersion"] = integer(telemetry.get("rulesVersion", 0), "规则版本", 0, 100)
            result["telemetry"]["hotConfigVersion"] = integer(telemetry.get("hotConfigVersion", 0), "热更新版本", 0, 100)
            for key in ("recoveryVersion", "randomIntervalVersion", "fairSchedulingVersion"):
                result["telemetry"][key] = integer(telemetry.get(key, 0), key, 0, 100)
        if not isinstance(raw["items"], list) or len(raw["items"]) > 120:
            raise ValidationError("行情数量无效")
        result["items"] = []
        for item in raw["items"]:
            result["items"].append(parse_market_item(item))
        if not isinstance(raw["events"], list) or len(raw["events"]) > 500:
            raise ValidationError("事件数量无效")
        result["events"] = []
        for event in raw["events"]:
            if not isinstance(event, dict):
                raise ValidationError("事件条目无效")
            clean = {"seq": integer(event["seq"], "事件序号", 1, 10**15),
                     "type": _text(event["type"], "type", 64),
                     "message": _text(event.get("message", ""), "message")}
            for key in ("item", "qty", "price"):
                clean[key] = integer(event.get(key, 0), key, 0, 10**15)
            result["events"].append(clean)
        return result
    except KeyError:
        raise ValidationError("快照缺少必要字段") from None


class Freshness:
    def __init__(self):
        self.session = None
        self.seq = 0

    def accept(self, snapshot: dict):
        if self.session is not None and snapshot["session"] != self.session:
            raise ValidationError("插件会话已改变，需明确重新开始")
        if snapshot["seq"] <= self.seq:
            raise ValidationError("快照未更新，已停止输入")
        self.session, self.seq = snapshot["session"], snapshot["seq"]


def make_command(operation: str, request_id: str, config: Config | None = None, action_id: str = "", auction_id: int | None = None,
                 session: str = "", challenge: str = "", run_id: str = "") -> str:
    if not request_id or not request_id.isascii() or not all(c.isalnum() or c in "_-" for c in request_id):
        raise ValidationError("请求 ID 无效")
    if len(request_id) > 64 or operation not in {"CONFIG", "START", "PAUSE", "SCAN", "RESET", "ARM", "CANCELNEW", "RECHECK", "RESUME"}:
        raise ValidationError("命令无效")
    command = f"{PROTOCOL}|{request_id}|{operation}"
    if operation == "CONFIG":
        if config is None:
            raise ValidationError("CONFIG 需要规则配置")
        config = Config.parse(config.to_dict())
        command += f"|{config.interval}|{config.budget}|" + ";".join(r.wire() for r in config.rules)
        command += f"|{config.interval_max}"
    if operation == "RESUME":
        if not run_id or len(run_id) > 128 or not run_id.isascii() or any(ord(c) < 33 or ord(c) > 126 or c == "|" for c in run_id):
            raise ValidationError("恢复运行需要精确的本轮标记")
        command += "|" + run_id
    if operation == "ARM":
        if not action_id or len(action_id) > 128 or not action_id.isascii() or not action_id.isalnum():
            raise ValidationError("ARM 动作 ID 无效")
        command += "|" + action_id
        if session or challenge:
            if not session or not session.isascii() or "|" in session or len(session) > 128 or len(challenge) != 32 or any(c not in "0123456789abcdef" for c in challenge):
                raise ValidationError("后台 ARM 会话或挑战值无效")
            command += "|" + session + "|" + challenge
    if operation == "CANCELNEW":
        command += "|" + str(integer(auction_id, "新挂单 ID", 1, 10**12 - 1))
    return command


class Ledger:
    """Durable write-ahead intent and confirmed counter high-water marks."""

    def __init__(self, path: Path):
        self.path = path
        self.state = self._load()

    @staticmethod
    def empty() -> dict:
        return {"version": 1, "spent": 0, "buyCount": 0, "bought": {}, "pending": None}

    def _load(self):
        if not self.path.exists():
            return self.empty()
        try:
            if self.path.stat().st_size > 256_000:
                raise ValidationError("本机交易记录过大，需人工核对")
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or value.get("version") != 1 or set(value) != {"version", "spent", "buyCount", "bought", "pending"}:
                raise ValueError()
            integer(value["spent"], "本机支出", 0, 10**15)
            integer(value["buyCount"], "本机购买数量", 0, 10**15)
            if not isinstance(value["bought"], dict) or len(value["bought"]) > 10000:
                raise ValueError()
            for key, count in value["bought"].items():
                integer(key, "本机物品 ID", 1, 10_000_000)
                integer(count, "本机物品买入数", 0, 10**15)
            pending = value["pending"]
            if pending is not None:
                if not isinstance(pending, dict) or set(pending) != {"session", "actionId", "pending", "intent", "spent", "buyCount"}:
                    raise ValueError()
                _text(pending["session"], "本机会话", 128)
                _text(pending["actionId"], "本机动作 ID", 128)
                if pending["pending"] not in {"buy", "confirm", "sell", "cancel"}:
                    raise ValueError()
                required = {"itemId", "qty", "total", "price"}
                allowed = required | {"auctionId", "cancelNew", "postActionId"}
                if not isinstance(pending["intent"], dict) or not required <= set(pending["intent"]) <= allowed:
                    raise ValueError()
                parse_intent(pending["intent"])
                for key in ("spent", "buyCount"):
                    integer(pending[key], "本机动作计数", 0, 10**15)
            return value
        except (OSError, UnicodeError, ValueError, KeyError, TypeError):
            raise ValidationError("本机 journal.json 无效，已禁止交易；请保留文件并人工核对") from None

    def _save(self, value: dict):
        temp = self.path.with_name(self.path.name + ".new")
        try:
            with temp.open("w", encoding="utf-8", newline="\n") as handle:
                json.dump(value, handle, ensure_ascii=False, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
        except OSError:
            raise ValidationError("无法可靠保存交易记录，已停止输入") from None
        self.state = value

    def observe(self, snapshot: dict):
        current = self.state
        value = {**current, "bought": dict(current["bought"])}
        value["spent"] = max(current["spent"], snapshot["spent"])
        value["buyCount"] = max(current["buyCount"], snapshot["buyCount"])
        for item in snapshot["items"]:
            key = str(item["id"])
            if item["bought"]:
                value["bought"][key] = max(value["bought"].get(key, 0), item["bought"])
        pending, result = current["pending"], snapshot["lastResult"]
        receipt = snapshot.get("reconciledSell", {})
        if (not snapshot["transaction"] and not snapshot["running"] and not snapshot.get("unknown", False)
                and receipt.get("status") == "confirmed" and sell_record_matches(pending, receipt)):
            value["pending"] = None
        if (pending and pending["pending"] in {"confirm", "sell"} and not snapshot["transaction"]
                and not snapshot.get("pendingTx") and not snapshot.get("unknown", False)):
            receipts = [receipt for receipt in snapshot.get("receipts", [])
                        if receipt.get("sourceSession") == pending["session"]
                        and receipt.get("actionId") == pending["actionId"]]
            kind = "buy" if pending["pending"] == "confirm" else "sell"
            if receipts and all(receipt.get("status") == "confirmed" and receipt.get("kind") == kind
                    and all(receipt.get(key) == pending["intent"].get(key) for key in ("itemId", "qty", "price", "total"))
                    and receipt == receipts[0] for receipt in receipts):
                # Durable receipts survive a reload; quote preparations and
                # cancel-new actions still require their separate exact proofs.
                value["pending"] = None
        if (pending and result and not snapshot["transaction"] and pending["session"] == snapshot["session"]
                and pending["actionId"] == result["actionId"]):
            settled = (result["status"] in {"confirmed", "not_sent"}
                       or (result["status"] == "prepared" and pending["pending"] == "buy")
                       or (result["status"] == "target_sold" and pending["pending"] == "cancel"))
            intent = pending["intent"]
            if result["status"] == "confirmed" and pending["pending"] == "cancel" and intent.get("cancelNew") is True:
                post = snapshot["lastPost"]
                settled = bool(post and post["safe"] and post["cancelled"] is True
                               and not post.get("sold", False) and post["session"] == pending["session"]
                               and post["actionId"] == intent.get("postActionId")
                               and any(auction["auctionId"] == intent.get("auctionId")
                                       and auction["itemId"] == intent["itemId"]
                                       and auction["unitPrice"] == intent["price"]
                                       and auction["quantity"] >= intent["qty"] for auction in post["auctions"]))
            if settled:
                value["pending"] = None
        if value != current:
            self._save(value)

    def check_run(self, snapshot: dict):
        if snapshot["transaction"]:
            raise ValidationError("游戏仍有待确认交易，禁止开始新动作")
        if self.state["pending"] is not None:
            raise ValidationError("存在未结算动作，禁止继续交易；请人工核对拍卖/背包/邮件后使用重置计数解除")
        if snapshot["spent"] < self.state["spent"] or snapshot["buyCount"] < self.state["buyCount"]:
            raise ValidationError("游戏计数低于本机已确认记录，禁止交易；请人工核对后明确重置计数")
        for item in snapshot["items"]:
            if item["bought"] < self.state["bought"].get(str(item["id"]), 0):
                raise ValidationError("物品买入计数发生回退，禁止交易；请人工核对后明确重置计数")

    def prepare(self, snapshot: dict):
        self.check_run(snapshot)
        pending = {key: snapshot[key] for key in ("session", "actionId", "pending", "intent", "spent", "buyCount")}
        self._save({**self.state, "pending": pending})

    def reset(self):
        self._save(self.empty())


class ProtocolClient:
    def __init__(self, bridge, on_snapshot=None, on_event=None, ledger: Ledger | None = None,
                 action_ready=None, action_gate=None, on_prepare=None):
        self.bridge = bridge
        self.freshness = Freshness()
        self.on_snapshot = on_snapshot or (lambda _: None)
        self.on_event = on_event or (lambda *_: None)
        self.last_snapshot = None
        self.last_command = None
        self.ledger = ledger
        self.action_ready, self.action_gate = action_ready, action_gate
        self.on_prepare = on_prepare

    def snapshot(self, *, recovering=False) -> dict:
        text = self.bridge.recover_snapshot() if recovering else self.bridge.read_snapshot()
        result = parse_snapshot(text)
        if recovering and result["session"] != self.freshness.session:
            self.freshness = Freshness()
        self.freshness.accept(result)
        if self.ledger is not None:
            self.ledger.observe(result)
        self.last_snapshot = result
        self.on_snapshot(result)
        return result

    @staticmethod
    def _check_action(snapshot: dict, expected: dict):
        if not (snapshot["ah"] and snapshot["running"] and snapshot["phase"] == "ready"
                and not snapshot["transaction"] and not snapshot.get("unknown") and not snapshot["error"]
                and snapshot["session"] == expected["session"] and snapshot.get("runId") == expected.get("runId")
                and snapshot["actionId"] == expected["actionId"]
                and snapshot["pending"] == expected["pending"] and snapshot["intent"] == expected["intent"]):
            raise ValidationError("待执行动作身份已改变，没有发送交易按键")
        if expected["intent"].get("cancelNew") is True and snapshot["lastPost"] != expected["lastPost"]:
            raise ValidationError("新挂单白名单来源已改变，没有发送交易按键")

    @staticmethod
    def _closed_before_action(snapshot: dict, expected: dict | None = None) -> bool:
        return bool(not snapshot["ah"] and snapshot["running"] and snapshot["phase"] in {"idle", "wait"}
                    and not snapshot["error"] and not snapshot.get("unknown") and not snapshot["transaction"]
                    and not snapshot.get("pendingTx") and not snapshot["pending"] and not snapshot["actionId"]
                    and (expected is None or snapshot["session"] == expected["session"]))

    def _discard_unsubmitted(self, before):
        pending = self.ledger.state["pending"]
        if pending is not None:
            expected = {key: before[key] for key in ("session", "actionId", "pending", "intent", "spent", "buyCount")}
            if pending != expected:
                raise ValidationError("未发送动作的本机记录身份已改变，保留记录并停止")
            self.ledger._save({**self.ledger.state, "pending": None})

    @staticmethod
    def _withdrawn(snapshot, expected):
        return bool(expected and snapshot["session"] == expected["session"] and snapshot["running"]
                    and not snapshot["error"] and snapshot["phase"] != "error"
                    and not snapshot.get("unknown") and not snapshot["transaction"] and not snapshot.get("pendingTx")
                    and snapshot["lastResult"] == {"actionId": expected["actionId"], "status": "not_sent"})

    def command(self, operation: str, config: Config | None = None, action_id: str = "", auction_id: int | None = None,
                expected_action: dict | None = None, require_config_ack: bool = False,
                request_id: str | None = None, run_id: str = "") -> dict:
        # Baseline binds the command to a session before any command is sent.
        request_id = request_id or uuid.uuid4().hex
        self.last_command = {"operation": operation, "request": request_id, "submitted": False}
        baseline = self.snapshot()
        if operation in {"CONFIG", "START", "RESUME"} and not baseline["ah"]:
            raise AuctionHouseClosed(baseline)
        if operation in {"CONFIG", "START", "SCAN", "ARM", "CANCELNEW", "RECHECK", "RESET", "RESUME"} and baseline.get("telemetry", {}).get("rulesVersion") != 4:
            raise ValidationError("游戏插件尚未加载新版规则，请先更新插件并 /reload 后重新连接")
        if baseline.get("telemetry", {}).get("uiBusy") or baseline.get("telemetry", {}).get("manualBusy"):
            raise InputBusy("正在手动操作拍卖行，未发送命令")
        if operation == "START" and baseline.get("telemetry", {}).get("hotConfigVersion") != 1:
            raise ValidationError("游戏插件尚未加载新版规则及交易凭证协议，未开始运行")
        if operation == "RESUME":
            if (baseline.get("runId") != run_id or not baseline.get("runActive")
                    or baseline.get("unknown") or baseline["transaction"] or not baseline["ah"]):
                raise ValidationError("本轮身份或未决交易尚不允许恢复，未发送恢复命令")
            if self.ledger is not None:
                self.ledger.check_run(baseline)
        if operation in {"START", "RESUME", "ARM"}:
            Driver._check_capabilities(baseline)
        if operation == "ARM":
            if expected_action is None:
                raise ValidationError("ARM 缺少精确动作身份，未发送命令")
            if self._withdrawn(baseline, expected_action):
                raise ActionWithdrawn(baseline)
            if self._closed_before_action(baseline, expected_action):
                raise AuctionHouseClosed(baseline)
            self._check_action(baseline, expected_action)
        if operation in {"START", "CANCELNEW"} and self.ledger is not None:
            self.ledger.check_run(baseline)
        if operation == "RESET" and baseline["running"]:
            raise ValidationError("重置计数只允许在插件暂停时执行")
        if operation == "RECHECK":
            self._check_recheck(baseline)
        if operation == "CONFIG" and require_config_ack and baseline.get("telemetry", {}).get("hotConfigVersion") != 1:
            raise ValidationError("插件未加载运行中规则更新协议，请更新插件并重新连接")
        context = baseline.get("telemetry", {}) if operation == "ARM" else {}
        command = make_command(operation, request_id, config, action_id, auction_id,
                               baseline["session"] if context else "", context.get("challenge", ""), run_id)
        self.on_event("command_sent", {"operation": operation, "request": request_id})
        self.last_command["submitted"] = True
        try:
            self.bridge.send_command(command)
        except BridgeError as exc:
            delivery = getattr(self.bridge, "last_command_submission", None)
            if (isinstance(exc, (InputBusy, SnapshotUnavailable)) or
                    isinstance(delivery, dict) and delivery.get("text") == command and delivery.get("submitted") is False):
                self.last_command["submitted"] = False
            raise
        deadline = time.monotonic() + 5
        while True:
            result = self.snapshot()
            if operation == "ARM" and self._withdrawn(result, expected_action):
                raise ActionWithdrawn(result)
            if operation == "ARM" and self._closed_before_action(result, expected_action):
                raise AuctionHouseClosed(result)
            if result["ack"] == request_id:
                if operation == "CONFIG" and require_config_ack and not (
                        result["configAck"] == request_id and result["configRevision"] > baseline["configRevision"]):
                    raise ValidationError("配置响应缺少新的应用版本，未确认规则生效")
                if operation == "ARM":
                    self._check_action(result, expected_action)
                if operation == "RESET" and self.ledger is not None:
                    if result["running"] or result["transaction"] or result["spent"] or result["buyCount"]:
                        raise ValidationError("重置已响应但状态未清零，保留本机记录")
                    self.ledger.reset()
                self.on_event("command_confirmed", {"operation": operation, "request": request_id})
                return result
            if result["phase"] == "error" or result["error"]:
                raise ValidationError("插件未确认命令：" + result["error"])
            if time.monotonic() >= deadline:
                raise ValidationError("命令确认超时，结果不明确；已停止且不会自动重发")
            self.bridge.delay(0.15)

    def _check_recheck(self, snapshot: dict):
        if self.ledger is None:
            raise ValidationError("缺少本机交易记录，禁止复核")
        if snapshot["running"] or not snapshot["ah"] or snapshot["pending"] or snapshot["phase"] not in {"idle", "error"}:
            raise ValidationError("复核要求插件已暂停、拍卖行打开且没有正在执行的操作")
        pending = self.ledger.state["pending"]
        if snapshot["transaction"]:
            transaction = snapshot["pendingTx"]
            if not sell_record_matches(pending, transaction) or not transaction.get("sourceSession") or not transaction.get("baselineComplete"):
                raise ValidationError("未决发布交易与本机来源会话或完整交易内容不一致，未发送复核命令")
        elif (snapshot.get("unknown") or not snapshot["reconciledSell"]
              or (pending is not None and not sell_record_matches(pending, snapshot["reconciledSell"]))):
            raise ValidationError("没有匹配的未决发布交易或已确认回执，未发送复核命令")

    def recheck_sell(self) -> dict:
        if self.ledger is None:
            raise ValidationError("缺少本机交易记录，禁止复核")
        expected = self.ledger.state["pending"]
        before = self.snapshot()
        self._check_recheck(before)
        if expected is None:
            receipt = before["reconciledSell"]
            expected = {"session": receipt["sourceSession"], "actionId": receipt["actionId"], "pending": "sell",
                        "intent": {key: receipt[key] for key in ("itemId", "qty", "price", "total")}}
        current = self.command("RECHECK")
        deadline = time.monotonic() + 10
        while True:
            if current["running"]:
                raise ValidationError("复核期间插件意外进入运行状态，保留未结算记录")
            if not current["transaction"]:
                if (not current.get("unknown") and current["reconciledSell"].get("status") == "confirmed"
                        and sell_record_matches(expected, current["reconciledSell"]) and self.ledger.state["pending"] is None):
                    self.on_event("sell_recheck_confirmed", {"actionId": expected["actionId"], "itemId": expected["intent"]["itemId"]})
                    return current
                raise ValidationError("发布复核未返回匹配的原交易确认回执，保留未结算记录")
            if not sell_record_matches(expected, current["pendingTx"]):
                raise ValidationError("复核期间原交易身份改变，保留未结算记录")
            if current["error"] or current["phase"] == "error":
                raise ValidationError("只读复核仍未确认发布，保留未决记录：" + current["error"])
            if time.monotonic() >= deadline:
                raise ValidationError("只读复核确认超时，保留未决记录；不会自动重试或重新发布")
            self.bridge.delay(0.2)
            current = self.snapshot()

    def step(self, expected_action_id: str | None = None, expected_action: dict | None = None) -> dict:
        before = self.snapshot()
        if before.get("telemetry", {}).get("rulesVersion") != 4 or before.get("telemetry", {}).get("hotConfigVersion") != 1:
            raise ValidationError("游戏插件尚未加载新版规则，未准备或执行交易")
        Driver._check_capabilities(before)
        if self.ledger is not None and self._closed_before_action(before, expected_action):
            self.ledger.check_run(before)
            return before
        if before.get("telemetry", {}).get("uiBusy") or before.get("telemetry", {}).get("manualBusy"):
            raise InputBusy("正在手动操作拍卖行，尚未准备交易")
        if not (before["ah"] and before["running"] and before["phase"] == "ready" and before["pending"]):
            raise ValidationError("当前没有可执行的就绪动作")
        if expected_action_id is not None and before["actionId"] != expected_action_id:
            raise ValidationError("待执行动作 ID 已改变，没有发送交易按键")
        if expected_action is not None:
            self._check_action(before, expected_action)
        if self.ledger is None:
            raise ValidationError("缺少持久交易记录，禁止执行动作")
        if self.action_ready is not None and not self.action_ready(before):
            return before
        self.ledger.prepare(before)
        if self.on_prepare is not None:
            self.on_prepare(before)
        try:
            armed = self.command("ARM", action_id=before["actionId"], expected_action=before)
        except (AuctionHouseClosed, ActionWithdrawn) as deferred:
            # This catch cannot run after bridge.action. Only this invocation's
            # durable preparation can be discarded without a server receipt.
            self._discard_unsubmitted(before)
            self.on_event("action_not_sent", {"actionId": before["actionId"],
                "reason": "auction_house_closed" if isinstance(deferred, AuctionHouseClosed) else "action_withdrawn"})
            return deferred.snapshot
        except (InputBusy, SnapshotUnavailable):
            self._discard_unsubmitted(before)
            raise
        except BridgeError:
            # ARM only authorizes a later key; this invocation has not called
            # bridge.action, even if its acknowledgement was lost.
            last = self.last_snapshot
            if not last or not (last.get("transaction") or last.get("unknown")):
                self._discard_unsubmitted(before)
            raise
        if not (armed["actionId"] == before["actionId"] and armed["pending"] == before["pending"]
                and armed["intent"] == before["intent"] and armed["ah"] and armed["running"]
                and armed["phase"] == "ready" and self.ledger.state["pending"] is not None):
            raise ValidationError("ARM 后动作发生变化，未按交易键；请核对未结算记录")
        try:
            if self.action_gate is not None:
                if not self.action_gate(before, self.bridge.action):
                    self.on_event("action_deferred", {"actionId": before["actionId"], "pending": before["pending"]})
                    return self.snapshot()
            else:
                self.bridge.action()
        except (InputBusy, SnapshotUnavailable):
            self._discard_unsubmitted(before)
            raise
        self.on_event("action_key_sent", {"pending": before["pending"], "actionId": before["actionId"], "seq": before["seq"]})
        # A sent key is not evidence that a transaction succeeded.
        after = self.snapshot()
        if after["lastResult"] == {"actionId": before["actionId"], "status": "target_sold"}:
            raise ValidationError("目标新挂单已售出，撤回未完成；已停止且不会重新挂单")
        if after["phase"] == "ready" and after["actionId"] == before["actionId"]:
            raise ValidationError("动作后仍为同一就绪状态，结果不明确；未重复按键")
        return after

    def cancel_new(self, auction_id: int) -> dict:
        auction_id = integer(auction_id, "新挂单 ID", 1, 10**12 - 1)
        before = self.snapshot()
        if self.ledger is None:
            raise ValidationError("缺少持久交易记录，禁止撤单")
        self.ledger.check_run(before)
        post = before["lastPost"]
        if not (post and post["safe"] and not post["cancelled"] and not post.get("sold", False)
                and post["session"] == before["session"]):
            raise ValidationError("当前会话没有可安全撤回的新挂单白名单")
        target = next((item for item in post["auctions"] if item["auctionId"] == auction_id), None)
        if target is None:
            raise ValidationError("指定挂单不在本次新挂单白名单，未执行")
        if not before["ah"] or not before["running"] or before["phase"] != "idle":
            raise ValidationError("撤回新挂单需要拍卖行打开、插件运行且处于 idle；请先停用自动卖出并等待查价结束")
        current = self.command("CANCELNEW", auction_id=auction_id)
        deadline = time.monotonic() + 20
        while current["phase"] != "ready":
            if current["error"] or current["phase"] == "error":
                raise ValidationError("撤单候选失败：" + current["error"])
            if time.monotonic() >= deadline:
                raise ValidationError("等待新挂单撤回候选超时，没有按交易键")
            self.bridge.delay(0.2)
            current = self.snapshot()
        intent = current["intent"]
        if not (current["pending"] == "cancel" and intent["itemId"] == target["itemId"]
                and 0 < intent["qty"] <= target["quantity"] and intent["price"] == target["unitPrice"]
                and intent.get("auctionId") == auction_id and intent.get("cancelNew") is True
                and intent.get("postActionId") == post["actionId"] and current["lastPost"] == post):
            raise ValidationError("撤单候选与指定新挂单不一致，没有按交易键")
        action_id = current["actionId"]
        current = self.step(expected_action_id=action_id, expected_action=current)

        def check_cancelled(snapshot):
            result_post = snapshot["lastPost"]
            if not (result_post and result_post["safe"] and result_post["cancelled"] is True
                    and not result_post.get("sold", False) and result_post["session"] == post["session"]
                    and result_post["actionId"] == post["actionId"] and target in result_post["auctions"]):
                raise ValidationError("撤单响应与指定新挂单的完成标记不一致，不能报告撤回成功")

        deadline = time.monotonic() + ACTION_TIMEOUT
        while True:
            result = current["lastResult"]
            if result and result["actionId"] == action_id:
                if result["status"] == "confirmed":
                    check_cancelled(current)
                    paused = self.command("PAUSE")
                    if paused["running"]:
                        raise ValidationError("撤回已确认，但插件暂停未确认")
                    check_cancelled(paused)
                    self.ledger.check_run(paused)
                    return paused
                if result["status"] == "not_sent":
                    raise ValidationError("新挂单撤回确定未提交，没有重复执行")
                if result["status"] == "target_sold":
                    raise ValidationError("目标新挂单已售出，撤回未完成；已停止且不会重新挂单")
            if current["error"] or current["phase"] == "error":
                raise ValidationError("撤单结果尚未确认，保留未决记录：" + current["error"])
            if time.monotonic() >= deadline:
                raise ValidationError("新挂单撤回确认超时，保留未决记录且不重试")
            self.bridge.delay(0.2)
            current = self.snapshot()


class Journal:
    def __init__(self, directory: Path, max_bytes: int = 4 * 1024 * 1024, backups: int = 3, rules=()):
        from market_history import HistoryStore
        from accounting import AccountingStore
        self.history = HistoryStore(directory, max_file_bytes=max_bytes)
        self.accounting = AccountingStore(directory)
        self.rules = tuple(rules)
        self.session = None
        self.event_seq = 0

    def event(self, kind: str, data: dict):
        self.history.event(kind, data)

    def snapshot(self, snapshot: dict, rules=None):
        if rules is not None:
            self.rules = tuple(rules)
        self.accounting.observe(snapshot, self.rules)
        snapshot["ruleProgress"] = self.accounting.rule_progress(snapshot, self.rules)
        if snapshot["session"] != self.session:
            self.session, self.event_seq = snapshot["session"], 0
        for event in sorted(snapshot["events"], key=lambda value: value["seq"]):
            if event["seq"] > self.event_seq:
                self.event("addon", {"session": self.session, "event": event})
                self.event_seq = event["seq"]
        self.history.snapshot(snapshot)

    def close(self):
        self.accounting.close()


class Driver:
    """One worker serializes requests, snapshots, and action keys."""

    def __init__(self, config: Config, directory: Path, notices: queue.Queue, foreground_wait: float = 30):
        self.config, self.notices = config, notices
        self._init_config_updates()
        self.foreground_wait = foreground_wait
        self.stop = threading.Event()
        self.shutdown = threading.Event()
        self.failed = threading.Event()
        self.interrupted = threading.Event()
        self.failure_message = ""
        self._emergency_reported = False
        self._reported_stop_generation = None
        self.jobs = queue.Queue(maxsize=16)
        self.jobs_lock = threading.Lock()
        self.request_results = queue.Queue()
        self.active = False
        self.waiting_ah = False
        self.waiting_ui = False
        self._read_failures = 0
        self.recovering, self.recovery_reason = False, ""
        self._recovery_attempts = 0
        self._run_id = ""
        self._starting = None
        self._progress_lock = threading.RLock()
        self.next_jump = None
        self.active_generation: int | None = None
        self.journal = Journal(directory, rules=config.rules)
        try:
            self.ledger = Ledger(directory / "journal.json")
        except Exception:
            self.journal.close()
            raise
        self.accounting = self.journal.accounting
        self.bridge = None
        self.client = None
        self.last_jump = time.monotonic()
        self.next_poll = 0.0
        self.wait_since = None
        self.scan_since = None
        try:
            self.emergency = F12Listener(self.stop)
        except Exception:
            self.journal.close()
            raise
        self.thread = threading.Thread(target=self._run, name="WAA-desktop-worker", daemon=True)
        try:
            self.thread.start()
        except Exception:
            try:
                self.journal.close()
            finally:
                self.emergency.close()
            raise

    def notify(self, text: str):
        self.notices.put(("status", text))

    def _init_config_updates(self):
        if hasattr(self, "config_lock"):
            return
        self.config_lock = threading.RLock()
        self.desired_config = self.config
        self.desired_revision = self.applied_revision = 0
        self.updating = False
        self.config_ack = ""
        self._pending_config = None
        self._unsent_action = None

    def _config_notice(self, update, state, **extra):
        self.notices.put(("config_state", {"request": update["request"], "revision": update["revision"],
            "state": state, "configAck": self.config_ack,
            "enabledItemIds": [rule.itemId for rule in update["config"].rules if rule.enabled], **extra}))

    def update_config(self, config: Config) -> str:
        config = Config.parse(config.to_dict())
        if self.shutdown.is_set():
            raise ValidationError("驱动正在退出")
        self._init_config_updates()
        generation = self.emergency.request_token()
        with self.config_lock:
            if self.active and config.game_exe != self.config.game_exe:
                raise ValidationError("运行中不能更换游戏路径，请先结束")
            update = self._stage_config(config, generation, uuid.uuid4().hex)
        return update["request"]

    def _stage_config(self, config, generation, request=""):
        # Called under config_lock by both explicit requests and live edits.
        previous = self._pending_config
        self.desired_revision += 1
        update = {"request": request, "revision": self.desired_revision,
                  "config": config, "generation": generation}
        self.desired_config, self._pending_config = config, update
        self.updating = bool(self.active and not self.stop.is_set())
        if previous is not None and previous["request"]:
            self.request_results.put({"request": previous["request"], "operation": "CONFIG_UPDATE", "ok": False,
                                      "superseded": True, "error": "已由更新的规则替代"})
        self._config_notice(update, "queued" if self.updating else "saved")
        if request and not self.updating:
            self.request_results.put({"request": request, "operation": "CONFIG_UPDATE", "ok": True, "applied": False})
        self.next_poll = 0.0
        return update

    def _defer_config_update(self):
        if not hasattr(self, "config_lock"):
            return
        with self.config_lock:
            if self._pending_config is not None and self.updating:
                self.updating = False
                self._config_notice(self._pending_config, "saved")

    def _action_ready(self, before):
        with self.config_lock:
            if self.stop.is_set() or not self.active:
                raise InputStopped("运行已结束，未准备交易")
            return self._pending_config is None and self.desired_revision == self.applied_revision

    def _action_gate(self, before, send):
        # Rule edits and the short action-key burst have one submission boundary.
        with self.config_lock:
            if self.stop.is_set() or not self.active:
                raise InputStopped("运行已结束，未发送交易按键")
            if self._pending_config is not None or self.desired_revision != self.applied_revision:
                self._unsent_action = {key: before[key] for key in ("session", "actionId", "pending", "intent")}
                return False
            send()
            return True

    def _record_config_applied(self, update, result):
        with self.config_lock:
            self.config, self.applied_revision, self.config_ack = update["config"], update["revision"], result["configAck"]
            if self._pending_config is update:
                self._pending_config = None
            self.updating = bool(self._pending_config is not None and self.active and not self.stop.is_set())
            self._unsent_action = None
            self._config_notice(update, "applied")
            if update["request"]:
                self.request_results.put({"request": update["request"], "operation": "CONFIG_UPDATE", "ok": True,
                                          "applied": True, "snapshot": result})
        self._schedule_jump()

    def _schedule_jump(self):
        self.last_jump = time.monotonic()
        self.next_jump = (self.last_jump + random.randint(self.config.jump_interval, self.config.jump_interval_max)
                          if self.config.jump_interval else None)

    def _pending_needs_confirmation(self, current):
        pending = self.ledger.state["pending"]
        unsent = self._unsent_action
        cancellable = pending is not None and ((pending["pending"] == "buy" and pending["session"] == current["session"])
            or (unsent and all(pending[key] == unsent[key] for key in ("session", "actionId", "pending", "intent"))))
        return current["transaction"] or (pending is not None and not cancellable)

    def _apply_pending_config(self, current):
        update = getattr(self, "_pending_config", None)
        if update is None:
            return False
        if self.stop.is_set() or not self.active or update["generation"] != self.active_generation:
            self._defer_config_update()
            return True
        if current.get("unknown") or current["phase"] == "error":
            raise ValidationError("交易结果未知，未切换规则，已停止输入")
        if not current["ah"]:
            return False
        if self._pending_needs_confirmation(current):
            return False
        with self.config_lock:
            update = self._pending_config
            if update is None:
                return False
            self._config_notice(update, "updating")
        result = self.client.command("CONFIG", update["config"], require_config_ack=True)
        if self.ledger.state["pending"] is not None:
            raise ValidationError("配置响应后旧动作仍未明确取消，保留未结算记录并停止")
        self._record_config_applied(update, result)
        self.wait_since, self.scan_since, self.next_poll = None, None, 0.0
        return True

    def submit(self, operation: str, config: Config | None = None, *, resume: bool = True):
        if self.shutdown.is_set():
            raise ValidationError("驱动正在退出")
        request = uuid.uuid4().hex
        generation = self.emergency.request_token()
        self._init_config_updates()
        changes_config = config is not None and operation in {"START", "CONFIG", "SCAN"}
        if changes_config:
            config = Config.parse(config.to_dict())
        try:
            with self.jobs_lock:
                with self.config_lock:
                    revision = self.desired_revision + 1 if changes_config else self.desired_revision
                    self.jobs.put_nowait((request, operation, config, generation, resume, revision))
                    if changes_config:
                        self._stage_config(config, generation)
        except queue.Full:
            raise ValidationError("操作队列已满，请等待前一请求完成") from None
        self.notify("请求已排队，游戏前台或后台均可运行；F12 可立即停止")
        return request

    def pause(self):
        self.emergency.cancel_requests()
        self.stop.set()
        self.active = False
        self._freeze_run_progress()
        self.waiting_ah = False
        self.waiting_ui = False
        self.recovering, self.recovery_reason = False, ""
        self._run_id, self._starting = "", None
        self.wait_since = self.scan_since = None
        self._defer_config_update()
        notice = "桌面自动运行已结束；重开拍卖行不会恢复，需再次点击开始"
        self.notify(notice + ("；" + self._progress_end_notice if getattr(self, "_progress_end_notice", "") else ""))

    def _progress_guard(self):
        if not hasattr(self, "_progress_lock"):
            self._progress_lock = threading.RLock()
        return self._progress_lock

    def _freeze_run_progress(self, run_id=None):
        with self._progress_guard():
            self._freeze_run_progress_locked(run_id)

    def _freeze_run_progress_locked(self, run_id=None, *, remember_start=True):
        if remember_start:
            self._remember_cancelled_start_progress(getattr(self, "_starting", None))
        run_id = run_id or getattr(self, "_run_id", "") or getattr(self, "_last_progress_run_id", "")
        accounting = getattr(self, "accounting", None)
        if not run_id or accounting is None or run_id == getattr(self, "_closed_progress_run_id", None):
            return
        try:
            previous = getattr(self, "_last_progress_snapshot", None)
            pending = self.ledger.state["pending"] is not None or bool(previous and (
                previous.get("transaction") or previous.get("pendingTx") or previous.get("unknown")))
            closed = accounting.close_run_progress(run_id, trade_pending=pending)
            self._closed_progress_run_id = run_id
            self._closed_progress_boundary = closed
            self._progress_end_notice = closed.get("error", "") or (
                "结束时存在未决，本轮日志截至结束；晚到回执请查历史账单" if closed.get("tradePending") else "")
            if previous and previous.get("runId") == run_id:
                frozen = copy.deepcopy(previous)
                frozen["ruleProgress"] = accounting.rule_progress(frozen, self.config.rules)
                if closed.get("error"):
                    frozen["ruleProgress"].update(closed)
                    for item in frozen["ruleProgress"]["items"].values():
                        item["sold"] = None
                self._last_progress_snapshot = frozen
                self.notices.put(("snapshot", copy.deepcopy(frozen)))
            if self._progress_end_notice:
                self.notify(self._progress_end_notice)
        except Exception:
            self.notify("本轮显示统计结束边界待核实；原成交账本保留")

    def _remember_cancelled_start_progress(self, start):
        if not isinstance(start, dict) or not start.get("request"):
            return
        request = start["request"]
        cancelled = getattr(self, "_cancelled_progress_starts", None)
        if cancelled is None:
            self._cancelled_progress_starts = cancelled = set()
        if request in cancelled:
            return
        cancelled.add(request)
        accounting = getattr(self, "accounting", None)
        if accounting is not None:
            try:
                result = accounting.close_start_progress(request)
                if result.get("error"):
                    self.notify(result["error"])
            except Exception:
                self.notify("已取消开始请求的统计边界待核实；原成交账本保留")

    def close(self):
        self.shutdown.set()
        self.pause()

    def _cancel_queued(self, keep_from_generation: int | None = None):
        cancelled, retained = [], []
        with self.jobs_lock:
            while True:
                try:
                    job = self.jobs.get_nowait()
                except queue.Empty:
                    break
                if keep_from_generation is not None and job[3] >= keep_from_generation and job[4] is True:
                    retained.append(job)
                else:
                    cancelled.append(job)
                    self.jobs.task_done()
            for job in retained:
                self.jobs.put_nowait(job)
                self.jobs.task_done()
        for request, operation, *_ in cancelled:
            self.notify(f"排队请求已明确取消：{operation}")
            self.request_results.put({"request": request, "operation": operation, "ok": False, "error": "请求已取消"})
            try:
                self.journal.event("request_cancelled", {"request": request, "operation": operation})
            except OSError:
                pass

    def _failure(self, exc):
        if self._recover_later(exc):
            return
        failed_update = self._pending_config if getattr(self, "updating", False) else None
        self.stop.set()
        self.active = False
        self.waiting_ah = False
        self.waiting_ui = False
        self.recovering, self.recovery_reason = False, ""
        self._defer_config_update()
        # Only known exceptions have safe user-facing text; unexpected errors omit details.
        message = str(exc) if isinstance(exc, (BridgeError, ValidationError)) else "内部或日志错误，输入已停止"
        try:
            f12 = self.emergency.pressed()
        except BridgeError:
            f12 = False
        if f12:
            self.interrupted.set()
            self._freeze_run_progress()
            if "F12" not in message:
                message = "F12 紧急停止已锁存；" + message
        self.failure_message = message
        self.failed.set()
        if failed_update is not None:
            self.request_results.put({"request": failed_update["request"], "operation": "CONFIG_UPDATE", "ok": False, "error": message})
        self.notify(message)
        try:
            self.journal.event("driver_stopped", {"message": message})
        except OSError:
            pass
        self._cancel_queued()

    def _recover_later(self, exc):
        if not getattr(self, "active", False):
            return False
        if isinstance(exc, AuctionHouseClosed):
            return self._wait_for_ah(exc.snapshot)
        with self.emergency.state_lock:
            if (not self.active or self.stop.is_set() or self.shutdown.is_set()
                    or self.emergency.latched.is_set() or self.active_generation != self.emergency.generation):
                return False
            message = str(exc) if isinstance(exc, (BridgeError, ValidationError)) else "读取或日志暂不可用，保留本轮运行意图"
            changed = not getattr(self, "recovering", False) or self.recovery_reason != message
            self.recovering, self.recovery_reason = True, message
            self._recovery_attempts = min(getattr(self, "_recovery_attempts", 0) + 1, 5)
            self.next_poll = time.monotonic() + min(30, 2 ** self._recovery_attempts)
        self.wait_since = self.scan_since = None
        self.failed.clear()
        self.failure_message = ""
        if isinstance(exc, ProcessChanged):
            if self.bridge is not None:
                self.bridge.close()
            self.bridge = self.client = None
            self._read_failures = 3
        if changed:
            self.notify("等待恢复：" + message + "；结束/F12 可取消")
            try:
                self.journal.event("driver_recovering", {"message": message})
            except Exception:
                pass
        return True

    @staticmethod
    def _check_capabilities(current):
        telemetry = current.get("telemetry", {})
        if (telemetry.get("rulesVersion") != 4 or any(telemetry.get(key) != 1 for key in
                ("hotConfigVersion", "recoveryVersion", "randomIntervalVersion", "fairSchedulingVersion"))):
            raise ValidationError("等待更新并重载游戏插件，需要本轮恢复、随机间隔及多物品轮转支持；未发送交易")

    def _check_generation(self):
        with self.emergency.state_lock:
            if (not self.active or self.stop.is_set() or self.emergency.latched.is_set()
                    or self.active_generation != self.emergency.generation or self.shutdown.is_set()):
                self.active = self.waiting_ah = self.waiting_ui = False
                self.recovering, self.recovery_reason = False, ""
                raise InputStopped("自动运行已结束，不再处理行情")

    def _start_once(self, current):
        start = self._starting
        if start is None:
            raise ValidationError("当前没有明确开始请求，不认领已有运行")
        if start["submitted"]:
            if current.get("runStartRequest") != start["request"] or not current.get("runId"):
                raise ValidationError("开始请求已发送，等待同一请求的本轮回执；不会重复开始或刷新额度")
            self._check_generation()
            self._run_id, self._starting = current["runId"], None
            return current
        self.ledger.check_run(current)
        if current.get("unknown") or current.get("pendingTx"):
            raise ValidationError("开始前仍有未知交易，保留记录并等待核对")
        self._apply_pending_config(current)
        self._check_generation()
        try:
            current = self.client.command("START", request_id=start["request"])
        finally:
            command = self.client.last_command
            if isinstance(command, dict) and command.get("request") == start["request"]:
                start["submitted"] = command["submitted"]
        if current.get("runStartRequest") != start["request"] or not current.get("runId"):
            raise ValidationError("开始响应缺少匹配本轮标记，等待明确回执；不会重复开始")
        self._check_generation()
        self._run_id, self._starting = current["runId"], None
        self._schedule_jump()
        return current

    def _recover_state(self, current):
        if getattr(self, "_starting", None) is not None:
            current = self._start_once(current)
        if not getattr(self, "_run_id", "") or current.get("runId") != self._run_id:
            raise ValidationError("等待原本轮运行标记恢复，未认领其他运行或重新开始")
        pending = self.ledger.state["pending"]
        if current.get("unknown") or current["transaction"] or pending is not None:
            # Only a matching persisted sell record permits the existing read-only
            # recheck protocol. Other unresolved submissions remain observation-only.
            if (not current["running"] and current["transaction"] and pending is not None
                    and sell_record_matches(pending, current.get("pendingTx", {}))
                    and current.get("pendingTx", {}).get("baselineComplete")):
                current = self.client.recheck_sell()
            else:
                raise ValidationError("等待原交易的明确回执，保留未决记录且不重复提交")
        self.ledger.check_run(current)
        if not current["running"] or current["error"] or current["phase"] == "error":
            current = self.client.command("RESUME", run_id=self._run_id)
            self._check_generation()
            if (current.get("runId") != self._run_id or not current["running"] or current.get("unknown")
                    or current["transaction"] or current["error"] or current["phase"] == "error"):
                raise ValidationError("原本轮恢复尚未确认，继续等待且不重新开始")
        self._check_generation()
        self.recovering, self.recovery_reason = False, ""
        self._recovery_attempts, self._read_failures = 0, 0
        return current

    def _on_snapshot(self, snapshot):
        with self._progress_guard():
            self._publish_snapshot(snapshot)

    def _publish_snapshot(self, snapshot):
        if (snapshot.get("runId") and snapshot.get("runStartRequest")
                in getattr(self, "_cancelled_progress_starts", ())):
            self._freeze_run_progress_locked(snapshot["runId"], remember_start=False)
        self.journal.snapshot(snapshot, self.config.rules)
        closed = getattr(self, "_closed_progress_boundary", None)
        if closed and closed["runId"] == snapshot.get("runId"):
            snapshot["ruleProgress"].update(closed)
            if closed.get("error"):
                for item in snapshot["ruleProgress"]["items"].values():
                    item["sold"] = None
        progress_error = snapshot.get("ruleProgress", {}).get("error", "")
        if progress_error and progress_error != getattr(self, "_progress_error", ""):
            self.notify(progress_error)
        self._progress_error = progress_error
        if snapshot.get("ruleProgress", {}).get("runId"):
            self._last_progress_run_id = snapshot["ruleProgress"]["runId"]
            self._last_progress_snapshot = copy.deepcopy(snapshot)
        self.notices.put(("snapshot", snapshot))

    def _on_event(self, kind, data):
        self.journal.event(kind, data)
        self.notices.put(("event", {"type": kind, **data}))

    def _ensure_bridge(self, config):
        game_exe = config.game_exe or find_game_exe()
        if self.bridge is None or os.path.normcase(game_exe) != self.bridge.game_exe:
            if self.bridge is not None:
                self.bridge.close()
            self.bridge = WindowsBridge(game_exe, self.stop, self.emergency)
            self.client = ProtocolClient(self.bridge, self._on_snapshot, self._on_event, self.ledger,
                self._action_ready, self._action_gate, lambda snapshot: self.accounting.prepare(snapshot, self.config.rules))

    def _job(self, request, operation, config, generation, resume, config_revision=None):
        previous_start = getattr(self, "_starting", None)
        keep_running = (operation in {"SCAN", "CONFIG"} and self.active and not self.stop.is_set()
                        and self.active_generation == generation)
        self.active = keep_running
        if not keep_running:
            self.recovering, self.recovery_reason = False, ""
            self._run_id, self._starting = "", None
        self.waiting_ah = False
        self.waiting_ui = False
        try:
            self.emergency.begin_request(generation, resume)
        except InputStopped:
            if generation != self.emergency.request_token():
                raise RequestCancelled("请求代际已过期，旧请求已取消；保留较新的明确请求") from None
            raise
        if operation == "PAUSE":
            self._remember_cancelled_start_progress(previous_start)
            self._freeze_run_progress()
        self._init_config_updates()
        self.failed.clear()
        self.interrupted.clear()
        self.failure_message = ""
        self._emergency_reported = False
        if self.shutdown.is_set():
            raise InputStopped("驱动正在退出")
        with self.config_lock:
            if config_revision is None and config is not None and operation in {"START", "CONFIG", "SCAN"}:
                self._stage_config(Config.parse(config.to_dict()), generation)
            current = (self.desired_config if operation in {"START", "CONFIG", "SCAN"} or self._pending_config is not None
                       else config or self.desired_config)
            if self._pending_config is None:
                self.desired_config = current
            update = self._pending_config or {"request": "", "revision": self.desired_revision,
                                             "config": current, "generation": generation}
        if operation == "START":
            with self.emergency.state_lock:
                if (generation != self.emergency.generation or self.stop.is_set()
                        or self.emergency.latched.is_set() or self.shutdown.is_set()):
                    raise InputStopped("开始请求已结束，不再启动")
                self.active, self.active_generation = True, generation
                self._run_id, self._starting = "", {"request": request, "submitted": False}
                self.recovering, self.recovery_reason = False, ""
                self._recovery_attempts, self._read_failures = 0, 0
            with self.config_lock:
                if self._pending_config is None:
                    self._stage_config(current, generation)
            self._ensure_bridge(current)
            self.bridge.wait_ready(self.foreground_wait)
            self.client.freshness = Freshness()
            result = self.client.snapshot()
            self._check_generation()
            if not self._wait_for_ah(result):
                self._check_capabilities(result)
                if not self._wait_for_ui(result):
                    result = self._recover_state(result)
            self.next_poll = time.monotonic() + POLL_SECONDS
            self.journal.event("request_done", {"request": request, "operation": operation})
            self.notify("等待拍卖行打开后开始；结束/F12 可取消" if self.waiting_ah else
                        "等待手动操作结束后开始" if self.waiting_ui else "自动运行中；结束/F12 可停止")
            return result
        self._ensure_bridge(current)
        if operation == "PAUSE":
            self.bridge.assert_ready()
        else:
            self.bridge.wait_ready(self.foreground_wait)
        # An explicit user request permits establishing the current reload/session.
        self.client.freshness = Freshness()
        if operation == "PAUSE":
            # A timed run stops scheduling new actions first, but a submitted
            # action must get its bounded confirmation window before exit.
            result = self.client.snapshot()
            deadline = time.monotonic() + action_wait_timeout(result, self.ledger.state["pending"])
            while self.ledger.state["pending"] is not None or result["transaction"]:
                if result["error"] or result["phase"] == "error":
                    raise ValidationError("结束时仍有未确认动作，保留交易记录并停止输入")
                if time.monotonic() >= deadline:
                    raise ValidationError("结束时交易确认超时，保留未决记录并停止输入")
                self.bridge.delay(0.2)
                result = self.client.snapshot()
        if operation == "RESET":
            self.client.command("PAUSE")
        if keep_running:
            state = self.client.snapshot()
            deadline = time.monotonic() + action_wait_timeout(state, self.ledger.state["pending"])
            while True:
                if state.get("unknown") or state["phase"] == "error" or state["error"]:
                    raise ValidationError("交易结果未知，未执行刷新；保留未决记录并停止输入")
                if not self._pending_needs_confirmation(state):
                    break
                if time.monotonic() >= deadline:
                    raise ValidationError("刷新前交易确认超时，保留未决记录并停止输入")
                self.bridge.delay(0.2)
                state = self.client.snapshot()
        if operation in {"START", "CONFIG", "SCAN"}:
            applied = self.client.command("CONFIG", current, require_config_ack=True)
            if keep_running and self.ledger.state["pending"] is not None:
                raise ValidationError("刷新配置后旧动作仍未明确结算，保留未决记录并停止输入")
            self._record_config_applied(update, applied)
        if operation == "RECHECK":
            result = self.client.recheck_sell()
        elif operation != "CONFIG":
            result = self.client.command(operation)
        else:
            result = self.client.last_snapshot
        if operation == "START":
            if not result["running"] or result["phase"] == "error" or result.get("unknown"):
                raise ValidationError("开始未进入可运行状态；请检查插件与未决交易")
        if operation == "SCAN":
            deadline = time.monotonic() + 60
            while result["ah"] and result["phase"] in {"scanning", "wait"}:
                if time.monotonic() >= deadline:
                    raise ValidationError("本次查价超过 60 秒，已停止等待")
                self.bridge.delay(POLL_SECONDS)
                result = self.client.snapshot()
                if result["phase"] == "error" or result["error"]:
                    raise ValidationError("查价失败：" + result["error"])
        if operation == "START" or keep_running:
            if not result["running"] or result["phase"] == "error" or result["error"] or result.get("unknown"):
                raise ValidationError("插件已停止或交易结果未知，桌面未恢复自动执行")
            if not result["ah"]:
                self._check_ah_wait_safe(result)
            # Activation shares the stop-generation lock, so a late acknowledgement cannot undo F12.
            with self.emergency.state_lock:
                if (generation == self.emergency.generation and not self.stop.is_set()
                        and not self.emergency.latched.is_set() and not self.shutdown.is_set()):
                    self.active_generation, self.active = generation, True
                    self.waiting_ah = not result["ah"]
                    self._read_failures = 0
            with self.config_lock:
                if self._pending_config is not None and self.active:
                    self._pending_config["generation"] = generation
                    self.updating = True
            self.next_poll = time.monotonic() + POLL_SECONDS
            self.last_jump = time.monotonic()
            self.wait_since = self.scan_since = None
        self.journal.event("request_done", {"request": request, "operation": operation})
        self.notify("等待拍卖行打开；打开后自动继续，结束/F12 可取消" if self.waiting_ah else
                    "自动运行中；切回游戏继续运行，F12 立即停止" if self.active else "命令已确认；桌面自动执行保持结束")
        return result

    def _check_ah_wait_safe(self, current):
        if (current.get("unknown") or current["transaction"] or current.get("pendingTx")
                or self.ledger.state["pending"] is not None):
            raise ValidationError("拍卖行关闭时仍有未决交易，保留记录并停止；重开不会恢复")

    def _wait_for_ah(self, current):
        if current["ah"]:
            return False
        with self.emergency.state_lock:
            if (not self.active or self.stop.is_set() or self.emergency.latched.is_set()
                    or self.active_generation != self.emergency.generation or self.shutdown.is_set()):
                raise InputStopped("自动运行已结束，不再等待拍卖行")
            changed, self.waiting_ah = not self.waiting_ah, True
            self.waiting_ui = False
            self.recovering, self.recovery_reason = False, ""
            self._recovery_attempts = 0
            self._read_failures = 0
        self.wait_since = self.scan_since = None
        self.next_poll = time.monotonic() + POLL_SECONDS
        if changed:
            self.notify("等待拍卖行打开；打开后自动继续，结束/F12 可取消")
        return True

    def _poll(self):
        if not self.active or self.stop.is_set():
            self.waiting_ah = False
            self.waiting_ui = False
            self.recovering, self.recovery_reason = False, ""
            if self.stop.is_set():
                self.active = False
                self._run_id, self._starting = "", None
            return
        if self.bridge is None:
            self._ensure_bridge(self.config)
        self.bridge.assert_ready()
        passive_rebind = getattr(self, "_read_failures", 0) >= 3 and hasattr(self.bridge, "recover_snapshot")
        try:
            current = self.client.snapshot(recovering=True) if passive_rebind else self.client.snapshot()
        except (BridgeError, ValidationError):
            self._read_failures = getattr(self, "_read_failures", 0) + 1
            raise
        self._check_generation()
        self._read_failures = 0
        if self._wait_for_ah(current):
            return
        self._check_capabilities(current)
        if self._wait_for_ui(current):
            return
        if (getattr(self, "recovering", False) or getattr(self, "_starting", None) is not None
                or not current["running"] or current.get("unknown") or current["error"] or current["phase"] == "error"):
            current = self._recover_state(current)
        elif current.get("runId") != getattr(self, "_run_id", "") or not getattr(self, "_run_id", ""):
            raise ValidationError("本轮运行标记改变，等待原本轮恢复且不重复开始")
        if self.waiting_ui:
            self.waiting_ui = False
            self.wait_since = self.scan_since = None
            self._schedule_jump()
            self.notify("手动操作已结束，继续自动运行")
        if self.waiting_ah:
            self.waiting_ah = False
            self.wait_since = self.scan_since = None
            self._schedule_jump()
            self.notify("拍卖行已打开，继续自动运行；结束/F12 可停止")
        if self._apply_pending_config(current):
            self._read_failures = 0
            return
        if self.ledger.state["pending"] is not None and current["phase"] not in {"wait", "scanning"}:
            raise ValidationError("上次动作尚未明确结算，已停止；请核对后手工重置")
        if current["phase"] == "scanning":
            self.scan_since = self.scan_since or time.monotonic()
            if time.monotonic() - self.scan_since > max(60, len(self.config.rules) * 12):
                raise ValidationError("行情扫描超过等待上限，已停止输入")
        else:
            self.scan_since = None
        if current["phase"] == "wait":
            self.wait_since = self.wait_since or time.monotonic()
            timeout = action_wait_timeout(current, self.ledger.state["pending"])
            if time.monotonic() - self.wait_since > timeout:
                raise ValidationError(f"动作确认超过 {timeout:g} 秒，结果不明确；未重复执行")
        else:
            self.wait_since = None
        if current["phase"] == "ready":
            current = self.client.step(expected_action=current)
            if self._wait_for_ah(current):
                return
            if self._wait_for_ui(current):
                return
            if self._apply_pending_config(current):
                self._read_failures = 0
                return
            if current["phase"] == "wait":
                self.wait_since = time.monotonic()
            if current["phase"] == "error" or current["error"]:
                raise ValidationError("动作后插件报告错误：" + current["error"])
        elif (self.config.jump_interval and current["phase"] == "idle" and not current["pending"]
              and not current["transaction"] and self.ledger.state["pending"] is None
              and getattr(self, "next_jump", None) is not None and time.monotonic() >= self.next_jump):
            self.bridge.jump()
            self._schedule_jump()
            self._on_event("movement_sent", {"key": "space"})
        # A quoted buy has a short lease. Do not spend two seconds idling before
        # confirming a fresh quote; step() still performs fresh export + ARM.
        quick_confirm = (current["phase"] == "ready" and current["pending"] == "confirm"
                         and self.ledger.state["pending"] is None)
        self.next_poll = time.monotonic() + (0.05 if quick_confirm else POLL_SECONDS)
        self._read_failures = 0

    def _wait_for_ui(self, current):
        if not (current.get("telemetry", {}).get("uiBusy") or current.get("telemetry", {}).get("manualBusy")):
            return False
        if (current["transaction"] or current.get("pendingTx") or current.get("unknown")
                or self.ledger.state["pending"] is not None):
            self._recover_later(ValidationError("等待手动操作结束及原交易明确回执，未重复提交"))
            self.waiting_ui = True
            return True
        self._defer_input(InputBusy("正在手动操作拍卖行，等待操作结束后自动继续"), self.active_generation)
        return True

    def _defer_input(self, exc, generation):
        if not isinstance(exc, (InputBusy, SnapshotUnavailable)):
            return False
        if isinstance(exc, SnapshotUnavailable) or self.ledger.state["pending"] is not None:
            return self._recover_later(exc)
        with self.emergency.state_lock:
            if (not self.active or self.stop.is_set() or self.shutdown.is_set() or self.emergency.latched.is_set()
                    or generation != self.emergency.generation):
                return False
            changed = not self.waiting_ui
            self.waiting_ui = True
            self._read_failures = 0
        self.wait_since = self.scan_since = None
        self.next_poll = time.monotonic() + POLL_SECONDS
        if changed or isinstance(exc, SnapshotUnavailable):
            self.notify(str(exc))
        return True

    def _run(self):
        try:
            self._run_loop()
        finally:
            self._freeze_run_progress()
            self.active = False
            self.waiting_ah = False
            self.waiting_ui = False
            self.recovering, self.recovery_reason = False, ""
            self.stop.set()
            try:
                self._cancel_queued()
            finally:
                try:
                    if self.bridge is not None:
                        self.bridge.close()
                finally:
                    try:
                        if hasattr(self, "accounting"):
                            self.journal.close()
                    except Exception as exc:
                        self._failure(exc)
                    finally:
                        try:
                            self.emergency.close()
                        except Exception as exc:
                            self._failure(exc)

    def _run_loop(self):
        while not self.shutdown.is_set():
            operation_generation, job = None, None
            try:
                pressed = bool(not self.failed.is_set() and self.emergency.pressed())
                if pressed and not self._emergency_reported:
                    self._emergency_reported = True
                    self.interrupted.set()
                    self.stop.set()
                    self._on_event("emergency_stop", {"key": "F12"})
                if self.stop.is_set() and not self.failed.is_set():
                    self._freeze_run_progress()
                    self.active = False
                    self.waiting_ah = False
                    self.waiting_ui = False
                    self.recovering, self.recovery_reason = False, ""
                    self._run_id, self._starting = "", None
                    self._defer_config_update()
                    generation = self.emergency.request_token()
                    self._cancel_queued(keep_from_generation=generation)
                    # Only begin_request may clear stop while holding the generation lock.
                    if self._reported_stop_generation != generation:
                        self._reported_stop_generation = generation
                        notice = "F12 紧急停止已锁存；等待新的明确请求" if pressed else "已结束，等待新的明确请求"
                        self.notify(notice + ("；" + self._progress_end_notice if getattr(self, "_progress_end_notice", "") else ""))
                try:
                    job = self.jobs.get(timeout=0.05)
                except queue.Empty:
                    job = None
                if job:
                    operation_generation = job[3]
                    try:
                        result = self._job(*job)
                        self.request_results.put({"request": job[0], "operation": job[1], "ok": True, "snapshot": result})
                    except RequestCancelled as exc:
                        self.request_results.put({"request": job[0], "operation": job[1], "ok": False, "error": str(exc)})
                        self.journal.event("request_cancelled", {"request": job[0], "operation": job[1]})
                        self.notify(str(exc))
                    except Exception as exc:
                        message = str(exc) if isinstance(exc, (BridgeError, ValidationError)) else "内部或日志错误，输入已停止"
                        self.request_results.put({"request": job[0], "operation": job[1], "ok": False, "error": message})
                        raise
                    finally:
                        self.jobs.task_done()
                elif self.active:
                    # Stopping never changes the owner of an already-entered poll.
                    operation_generation = self.active_generation
                    if operation_generation is None:
                        raise ValidationError("后台运行缺少来源请求代际，已停止输入")
                    if time.monotonic() >= self.next_poll:
                        self._poll()
            except Exception as exc:
                if job is None and self._defer_input(exc, operation_generation):
                    continue
                if isinstance(exc, InputStopped) and operation_generation is not None:
                    try:
                        superseded = operation_generation != self.emergency.request_token()
                    except BridgeError:
                        superseded = False
                    if superseded:
                        self.active = False
                        self.waiting_ah = False
                        self.waiting_ui = False
                        try:
                            self.journal.event("request_cancelled" if job else "poll_cancelled",
                                               {"request": job[0], "operation": job[1]} if job else {})
                            self.notify("旧代际操作已停止；保留较新的明确请求")
                        except Exception as log_error:
                            self._failure(log_error)
                        continue
                self._failure(exc)


from app_ui import App


def emit_json(value: dict):
    print(json.dumps(value, ensure_ascii=False), flush=True)


def run_limited(config: Config, directory: Path, seconds: int, foreground_wait=30, emit=emit_json) -> int:
    """Run the same driver used by the GUI, then confirm PAUSE before success."""
    seconds = integer(seconds, "运行秒数", 30, 3600)
    notices = queue.Queue()
    driver = Driver(config, directory, notices, foreground_wait=foreground_wait)
    baseline = latest = None
    started = stopped = None
    last_state = None
    movement_times = []
    confirmed = {"bought": 0, "posted": 0, "cancelled": 0}
    seen_events = set()
    paused = False
    error = ""

    def drain():
        nonlocal baseline, latest, last_state
        while True:
            try:
                kind, data = notices.get_nowait()
            except queue.Empty:
                return
            if kind == "snapshot":
                first = baseline is None
                if first:
                    baseline = data
                latest = data
                for event in data["events"]:
                    key = (data["session"], event["seq"])
                    if key in seen_events:
                        continue
                    seen_events.add(key)
                    target = {"buy_confirmed": "bought", "sell_confirmed": "posted", "cancel_confirmed": "cancelled"}.get(event["type"])
                    if not first and target:
                        confirmed[target] += event["qty"]
                state = (data["phase"], data["pending"], data["spent"], data["buyCount"], data["scan"])
                if started is not None and state != last_state:
                    emit({"type": "state", "elapsed": round(time.monotonic() - started, 1),
                          "phase": data["phase"], "pending": data["pending"],
                          "spent": data["spent"], "buyCount": data["buyCount"], "scan": data["scan"]})
                last_state = state
            elif kind == "event" and data["type"] == "movement_sent":
                elapsed = round(time.monotonic() - started, 1) if started is not None else 0
                movement_times.append(elapsed)
                emit({"type": "movement", "elapsed": elapsed, "key": "space"})

    def check_worker():
        if driver.failed.is_set():
            raise ValidationError(driver.failure_message or "后台驱动已停止")
        if driver.interrupted.is_set():
            raise InputStopped("F12 已停止输入，限时运行提前结束")
        if not driver.thread.is_alive():
            raise ValidationError("后台驱动提前退出")

    def wait_request(request, deadline):
        while True:
            drain()
            check_worker()
            try:
                result = driver.request_results.get_nowait()
            except queue.Empty:
                result = None
            if result and result["request"] == request:
                if not result["ok"]:
                    raise ValidationError(result["error"])
                return result["snapshot"]
            if time.monotonic() >= deadline:
                raise ValidationError("等待后台请求确认超时，已停止输入")
            time.sleep(0.05)

    try:
        request = driver.submit("START", config)
        baseline = wait_request(request, time.monotonic() + foreground_wait + 45)
        latest = baseline
        confirmed = {"bought": 0, "posted": 0, "cancelled": 0}
        seen_events = {(baseline["session"], event["seq"]) for event in baseline["events"]}
        started = time.monotonic()
        emit({"type": "started", "seconds": seconds, "interval": config.interval,
              "budget": config.budget, "movement_interval": config.jump_interval,
              "spent": latest["spent"], "buyCount": latest["buyCount"]})
        deadline = started + seconds
        while time.monotonic() < deadline:
            drain()
            check_worker()
            if not driver.active:
                raise InputStopped("桌面驱动提前暂停，限时运行未完成")
            time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        stopped = time.monotonic()
        # Finish the current bounded operation, then service PAUSE before another poll.
        driver.active = False
        request = driver.submit("PAUSE", resume=False)
        latest = wait_request(request, time.monotonic() + 45)
        if latest["running"]:
            raise ValidationError("PAUSE 已响应但插件仍在运行")
        paused = True
        driver.ledger.check_run(latest)
    except KeyboardInterrupt:
        error = "用户中断，已停止输入"
    except Exception as exc:
        error = str(exc) if isinstance(exc, (BridgeError, ValidationError)) else "限时运行内部错误，已停止输入"
    finally:
        driver.close()
        driver.thread.join(timeout=10)
        drain()
        if driver.thread.is_alive():
            error = error or "驱动线程未在退出时限内结束"
    initial_items = {item["id"]: item for item in baseline["items"]} if baseline else {}
    items = []
    if latest:
        for item in latest["items"]:
            initial = initial_items.get(item["id"], {"bought": 0, "sold": 0})
            items.append({"id": item["id"], "name": item["name"], "price": item["price"],
                          "owned": item["owned"], "bag": item["bag"], "bought": item["bought"],
                          "posted": item["sold"], "bought_delta": item["bought"] - initial["bought"],
                          "posted_delta": item["sold"] - initial["sold"]})
    elapsed = round((stopped or time.monotonic()) - started, 1) if started is not None else 0
    emit({"type": "result", "ok": not error and paused, "seconds_requested": seconds,
          "elapsed": elapsed, "pause_confirmed": paused, "error": error,
          "unresolved": driver.ledger.state["pending"] is not None,
          "spent": latest["spent"] if latest else None,
          "spent_delta": latest["spent"] - baseline["spent"] if latest and baseline else None,
          "buyCount": latest["buyCount"] if latest else None,
          "confirmed_this_run": confirmed, "items": items,
          "movements": movement_times, "movement_count": len(movement_times)})
    return 0 if not error and paused else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="魔兽拍卖助手；不指定操作时仅打开已停止的 GUI")
    parser.add_argument("--game-exe", help="指定 _forever_\\Wow.exe 完整路径")
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--self-check", type=Path, metavar="REPORT", help="离线检查运行库、界面和插件资源，写入报告；不连接游戏")
    parser.add_argument("--wait-ready", type=float, default=30, help="等待唯一游戏窗口的秒数（0..60）")
    parser.add_argument("--auction-id", type=int, help="仅供 --command CANCELNEW 指定当前会话新挂单 ID")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--probe", action="store_true", help="仅导出已验证快照，不执行交易")
    actions.add_argument("--step", action="store_true", help="明确执行一次 ready 动作并重新导出")
    actions.add_argument("--journal-state", action="store_true", help="只读本机未结算记录及计数，不操作游戏")
    actions.add_argument("--run-seconds", type=int, help="按配置持续运行 30..3600 秒，然后确认暂停并退出")
    actions.add_argument("--cancel-new", type=int, help="撤回指定的本次新挂单，确认后暂停；旧挂单不接受")
    actions.add_argument("--command", choices=("CONFIG", "START", "PAUSE", "SCAN", "RESET", "CANCELNEW", "RECHECK"))
    args = parser.parse_args(argv)
    if args.self_check:
        from package_check import run_self_check
        return run_self_check(args.self_check)
    cli = args.probe or args.step or args.command or args.journal_state or args.run_seconds is not None or args.cancel_new is not None
    controller_lock = None
    bridge = None
    journal = None
    try:
        if not math.isfinite(args.wait_ready) or not 0 <= args.wait_ready <= 60:
            raise ValidationError("等待游戏窗口时间必须为 0 至 60 秒")
        if args.run_seconds is not None:
            integer(args.run_seconds, "运行秒数", 30, 3600)
        if args.command == "CANCELNEW":
            integer(args.auction_id, "新挂单 ID", 1, 10**12 - 1)
        elif args.auction_id is not None:
            raise ValidationError("--auction-id 只适用于 --command CANCELNEW")
        config = load_config(args.config)
        if args.game_exe:
            config = Config.parse({**config.to_dict(), "game_exe": args.game_exe})
        if not args.journal_state:
            controller_lock = ControllerLock()
        if cli:
            if args.run_seconds is not None:
                return run_limited(config, ROOT, args.run_seconds, args.wait_ready)
            ledger = Ledger(ROOT / "journal.json")
            if args.journal_state:
                print(json.dumps(ledger.state, ensure_ascii=False))
                return 0
            bridge = WindowsBridge(config.game_exe or find_game_exe())
            bridge.wait_ready(args.wait_ready)
            journal = Journal(ROOT, rules=config.rules)
            client = ProtocolClient(bridge, journal.snapshot, journal.event, ledger,
                                    on_prepare=lambda snapshot: journal.accounting.prepare(snapshot, config.rules))
            if args.probe:
                result = client.snapshot()
            elif args.step:
                result = client.step()
            elif args.cancel_new is not None:
                result = client.cancel_new(args.cancel_new)
            elif args.command == "RECHECK":
                result = client.recheck_sell()
            else:
                result = client.command(args.command, config, auction_id=args.auction_id,
                                        require_config_ack=args.command == "CONFIG")
            print(json.dumps(result, ensure_ascii=False))
        else:
            import tkinter as tk
            root = tk.Tk()
            App(root, config, args.config, sys.modules[__name__])
            root.mainloop()
        return 0
    except Exception as exc:
        message = str(exc) if isinstance(exc, (BridgeError, ValidationError)) else "程序错误，已停止输入；没有输出剪贴板或系统私密信息"
        if cli:
            print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
        else:
            import tkinter as tk
            from tkinter import messagebox
            box = tk.Tk()
            box.withdraw()
            messagebox.showerror("魔兽拍卖助手", message, parent=box)
            box.destroy()
        return 1
    finally:
        try:
            try:
                if bridge is not None:
                    bridge.close()
            finally:
                if journal is not None:
                    journal.close()
        finally:
            if controller_lock is not None:
                controller_lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
