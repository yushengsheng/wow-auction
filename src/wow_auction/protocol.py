"""Validate game snapshots and encode game commands without performing input."""
from __future__ import annotations

import json
import time

from wow_auction import APP_VERSION

from wow_auction.config import Config, auction_duration
from wow_auction.guardian_checkpoint import GuardianError, parse_guardian
from wow_auction.inventory import parse_inventory
from wow_auction.market_service import parse_market_export
from wow_auction.reentry_service import ReentryError, parse_reentry
from wow_auction.rule_transport import PAGE_SIZE, parse_page
from wow_auction.storage.mailbox_profit import MailProfitError, parse_deposit_receipts
from wow_auction.trade_evidence import (
    RECOVERY_FIELDS, parse_intent, parse_receipts, parse_recovery, parse_transaction_record, validate_recovery_request,
)
from wow_auction.validation import (
    ValidationError, integer, snapshot_number as _number, snapshot_text as _text, validate_request_id,
)

PROTOCOL = "WAA1"
WIRE_VERSION = "0.1.0"
MAX_SNAPSHOT_CHARS = 1_000_000
POLL_SECONDS = 2.0
ACTION_TIMEOUT = 15.0
SELL_ACTION_TIMEOUT = 20.0
SERIAL_CAPABILITIES = ("serialTradeVersion", "deltaConfirmVersion", "exceptionOrderVersion", "stopDrainVersion")


def parse_market_item(item: dict) -> dict:
    if not isinstance(item, dict):
        raise ValidationError("行情条目无效")
    clean = {"id": integer(item["id"], "物品 ID", 1, 10_000_000),
             "name": _text(item["name"], "name", 256)}
    for key in ("price", "available", "owned", "bag", "bought", "sold", "at"):
        clean[key] = integer(item[key], key, 0, 10**15)
    clean["runBought"] = integer(item.get("runBought", 0), "本轮物品买入数量", 0, 10**15)
    clean["runBoughtKnown"] = "runBought" in item
    clean["reservedBought"] = integer(item.get("reservedBought", 0), "未确认保留数量", 0, 10**15)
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


def make_recovery_command(value):
    validate_recovery_request(value)
    fields = [PROTOCOL, value["request"], "RECOVER", value["session"], value["runId"]]
    for key in ("game", "local"):
        fields.extend(str(value[key][name]) if value[key] else "" for name in RECOVERY_FIELDS)
    fields.extend((str(value["spent"]), str(value["buyCount"]),
                   ";".join(f"{key},{count}" for key, count in sorted(value["bought"].items(), key=lambda row: int(row[0])))))
    return "|".join(fields)


def parse_execution(value):
    if not isinstance(value, dict):
        raise ValidationError("串行执行状态无效")
    if not value:
        return {}
    stage = value.get("stage")
    if stage not in {"queued", "search", "quote", "buy", "sell", "cancel", "confirm", "interval", "wait_ah", "wait_api", "throttled", "paused", "idle"}:
        raise ValidationError("串行执行阶段无效")
    states = value.get("states", {})
    if not isinstance(states, dict) or len(states) > PAGE_SIZE + 2:
        raise ValidationError("串行物品状态无效")
    clean_states = {}
    for key, state in states.items():
        item = str(integer(key, "执行物品 ID", 1, 10000000))
        if state not in {"queued", "waiting"}:
            raise ValidationError("串行物品状态无效")
        clean_states[item] = state
    if value.get("stopMode", "") not in {"", "pause", "stop"} or type(value.get("draining", False)) is not bool:
        raise ValidationError("串行停止状态无效")
    return {"itemId": integer(value.get("itemId", 0), "当前物品 ID", 0, 10000000), "stage": stage,
            "states": clean_states, "stopMode": value.get("stopMode", ""), "draining": value.get("draining", False),
            "throttleRemaining": integer(value.get("throttleRemaining", 0), "限流剩余秒数", 0, 60)}


def parse_anomalies(value):
    if not isinstance(value, list) or len(value) > 1000:
        raise ValidationError("异常订单数量无效")
    result = []
    for row in value:
        if not isinstance(row, dict) or row.get("kind") not in {"buy", "sell", "cancel"} or row.get("status", "pending") != "pending":
            raise ValidationError("异常订单状态无效")
        clean = {key: _text(row.get(key, ""), key, 128 if key != "reason" else 512)
                 for key in ("sourceSession", "actionId", "itemName", "runId", "reason")}
        if (not clean["sourceSession"] or not clean["actionId"] or not clean["actionId"].isascii()
                or not clean["actionId"].isdecimal()):
            raise ValidationError("异常订单身份无效")
        for key, low, high in (("itemId", 1, 10000000), ("qty", 1, 10000), ("price", 0, 10**12),
                               ("total", 0, 10**15), ("at", 0, 10**15), ("depositCopper", 0, 10**15)):
            if key == "depositCopper" and key not in row:
                continue
            clean[key] = integer(row.get(key, 0), key, low, high)
        result.append({**clean, "kind": row["kind"], "status": "pending"})
    return result


def action_wait_timeout(snapshot: dict, pending: dict | None = None) -> float:
    kind = (pending or {}).get("pending") or snapshot.get("pendingTx", {}).get("kind") or snapshot.get("pending")
    return SELL_ACTION_TIMEOUT if kind == "sell" else ACTION_TIMEOUT


def _decode_stop_snapshot(text: str) -> dict:
    if not isinstance(text, str) or len(text) > MAX_SNAPSHOT_CHARS:
        raise ValidationError("停止回执超过大小上限或格式无效")
    try:
        raw = json.loads(text)
    except (ValueError, RecursionError):
        raise ValidationError("未收到有效停止回执；没有记录原始内容") from None
    if (not isinstance(raw, dict) or raw.get("protocol") != PROTOCOL or raw.get("version") != WIRE_VERSION
            or not isinstance(raw.get("telemetry"), dict)):
        raise ValidationError("未收到有效停止回执；没有记录原始内容")
    return raw


def _stop_fields(raw: dict, *, identity_only, retaining) -> dict:
    try:
        result = {"session": _text(raw["session"], "session", 128)}
        result["seq"] = integer(raw["seq"], "停止回执序号", 1, 10**15)
        if not result["session"]:
            raise ValidationError("停止回执身份无效")
        result["telemetry"] = {"stopVersion": integer(raw["telemetry"].get("stopVersion", 0), "停止协议版本", 0, 100)}
        result["telemetry"]["stopDrainVersion"] = integer(raw["telemetry"].get("stopDrainVersion", 0), "收尾协议版本", 0, 100)
        if retaining:
            result["telemetry"]["pauseResumeVersion"] = integer(raw["telemetry"].get("pauseResumeVersion", 0), "暂停协议版本", 0, 100)
            result["telemetry"]["universalPauseVersion"] = integer(raw["telemetry"].get("universalPauseVersion", 0), "全阶段暂停协议版本", 0, 100)
            result["runId"] = _text(raw.get("runId", ""), "本轮运行标记", 128)
            result["runStartRequest"] = _text(raw.get("runStartRequest", ""), "本轮开始请求", 64)
        if identity_only:
            return result
        result["marketBusy"] = raw["telemetry"].get("marketVersion") == 1 and raw["telemetry"].get("marketBusy") is not False
        result["mailBusy"] = raw["telemetry"].get("mailVersion") == 1 and raw["telemetry"].get("mailBusy") is not False
        result.update({key: _text(raw[key], key, 128) for key in ("ack", "phase", "pending", "actionId")})
        result["error"] = _text(raw.get("error", ""), "停止错误")
        for key in (("running", "transaction", "unknown", "runActive", "runPaused") if retaining
                    else ("running", "transaction", "unknown")):
            value = raw.get(key, False) if key in {"unknown", "runActive", "runPaused"} else raw[key]
            if type(value) is not bool:
                raise ValidationError("停止回执状态无效")
            result[key] = value
        if retaining:
            value = raw.get("automationStopped", False)
            if type(value) is not bool:
                raise ValidationError("停止回执状态无效")
            result["automationStopped"] = value
        if not isinstance(raw.get("pendingTx", {}), dict):
            raise ValidationError("停止回执身份无效")
        result["pendingTx"] = bool(raw.get("pendingTx"))
        result["execution"] = parse_execution(raw.get("execution", {}))
        return result
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ValidationError("未收到有效停止回执；没有记录原始内容") from None


def parse_stop_snapshot(text: str, *, identity_only=False, retaining=False) -> dict:
    """Read only the contract needed to stop; market/accounting data may be bad."""
    return _stop_fields(_decode_stop_snapshot(text), identity_only=identity_only, retaining=retaining)


def parse_hold_snapshot(text: str, *, identity_only=False) -> dict:
    """Global stopping needs transport proof even when run bookkeeping is broken."""
    raw = _decode_stop_snapshot(text)
    result = _stop_fields(raw, identity_only=identity_only, retaining=False)
    for key in ("pauseResumeVersion", "universalPauseVersion"):
        result["telemetry"][key] = integer(raw["telemetry"].get(key, 0), key, 0, 100)
    if result["telemetry"]["universalPauseVersion"] != 1:
        return _stop_fields(raw, identity_only=identity_only, retaining=True)
    result.update(runId="", runStartRequest="", runActive=False, runPaused=False, runIdentityValid=False)
    try:
        identity = {"runId": _text(raw.get("runId", ""), "本轮运行标记", 128),
                    "runStartRequest": _text(raw.get("runStartRequest", ""), "本轮开始请求", 64)}
        for key in ("runActive", "runPaused"):
            if type(raw.get(key, False)) is not bool:
                raise ValidationError("本轮状态无效")
            identity[key] = raw.get(key, False)
        result.update(identity, runIdentityValid=True)
    except ValidationError:
        pass
    if not identity_only:
        value = raw.get("automationStopped", False)
        if type(value) is not bool:
            raise ValidationError("停止回执状态无效")
        result["automationStopped"] = value
    return result


def _decode_snapshot(text: str) -> dict:
    if not isinstance(text, str) or len(text) > MAX_SNAPSHOT_CHARS:
        raise ValidationError("快照超过大小上限")
    try:
        raw = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        raise ValidationError("未收到有效的 WAA1 快照；没有记录剪贴板原文") from None
    if not isinstance(raw, dict) or raw.get("protocol") != PROTOCOL or raw.get("version") != WIRE_VERSION:
        raise ValidationError("快照协议或版本不匹配")
    return raw


def _snapshot_identity(raw: dict) -> dict:
    result = {"protocol": PROTOCOL, "version": WIRE_VERSION,
              "session": _text(raw["session"], "session", 128),
              "seq": integer(raw["seq"], "快照序号", 1, 10**15),
              "ack": _text(raw["ack"], "ack", 128)}
    if not result["session"]:
        raise ValidationError("快照会话或状态无效")
    return result


def _telemetry_identity(telemetry: dict) -> dict:
    return {"challenge": _text(telemetry["challenge"], "challenge", 32),
            "frameSeq": integer(telemetry["frameSeq"], "遥测序号", 1, 10**15),
            "publishedAt": _number(telemetry["publishedAt"], "发布时间")}


def _inventory_identity(raw):
    # Even an incomplete inventory can signal a character change.
    value = raw.get("inventory")
    if isinstance(value, dict):
        try:
            return _text(value.get("identity", ""), "库存角色", 256)
        except ValidationError:
            pass
    return ""


def _inventory_projection(raw):
    result = {"session": _text(raw.get("session", ""), "session", 128),
              "seq": integer(raw.get("seq"), "快照序号", 1, 10**15),
              "inventory": None, "inventoryIdentity": _inventory_identity(raw), "deferred": False}
    if not result["session"]:
        raise ValidationError("库存快照会话无效")
    if isinstance(raw.get("inventoryRefresh"), str):
        result["inventoryRefresh"] = raw["inventoryRefresh"]
        telemetry = raw.get("telemetry")
        result["mailOpen"] = isinstance(telemetry, dict) and telemetry.get("mailOpen") is True
    try:
        if type(raw.get("inventoryDeferred", False)) is not bool:
            raise ValidationError("库存延迟状态无效")
        result["deferred"] = raw.get("inventoryDeferred", False)
        result["inventory"] = parse_inventory(raw.get("inventory"))
    except (ValueError, TypeError, KeyError):
        result["error"] = "库存数据未完整读取，保留上次资料"
    if result["inventory"] is None and "error" not in result:
        result["error"] = "库存遥测较大，等待下次完整资料" if result["deferred"] else "库存资料尚未读取，保留上次资料"
    result["stale"] = result["inventory"] is None
    return result


def parse_inventory_snapshot(text: str) -> dict:
    """Inventory reads carry no trading observations or command acknowledgements."""
    return _inventory_projection(_decode_snapshot(text))


def _pending_identity(raw: dict) -> dict:
    pending = _text(raw["pending"], "pending", 32)
    if pending not in {"", "buy", "confirm", "sell", "cancel"}:
        raise ValidationError("快照待执行动作无效")
    action_id = _text(raw["actionId"], "actionId", 128)
    if action_id and (not action_id.isascii() or not action_id.isalnum()):
        raise ValidationError("动作 ID 无效")
    if bool(pending) != bool(action_id):
        raise ValidationError("待执行动作与 ID 不一致")
    return {"pending": pending, "actionId": action_id}


def parse_market_snapshot(text: str) -> dict:
    """Project only market data and its input guards; never a trading observation."""
    return _market_projection(_decode_snapshot(text))


def parse_market_and_inventory(text: str) -> tuple[dict, dict]:
    """Validate one frame, keeping market and passive inventory projections separate."""
    raw = _decode_snapshot(text)
    return _market_projection(raw), _inventory_projection(raw)


def _market_projection(raw):
    try:
        result = _snapshot_identity(raw)
        for key in ("ah", "running", "transaction"):
            if type(raw[key]) is not bool:
                raise ValidationError("行情快照安全状态无效")
            result[key] = raw[key]
        for key in ("unknown", "runPaused"):
            if type(raw.get(key, False)) is not bool:
                raise ValidationError("行情快照安全状态无效")
            result[key] = raw.get(key, False)
        result.update(_pending_identity(raw))
        result["pendingTx"] = parse_transaction_record(raw.get("pendingTx", {}))
        telemetry = raw["telemetry"]
        if not isinstance(telemetry, dict):
            raise ValidationError("静默遥测无效")
        result["telemetry"] = _telemetry_identity(telemetry)
        for key in ("uiBusy", "manualBusy"):
            if type(telemetry.get(key, False)) is not bool:
                raise ValidationError("静默遥测布尔字段无效")
            result["telemetry"][key] = telemetry.get(key, False)
        for key in ("stopVersion", "autonomousRecoveryVersion", "stopKeyVersion", "marketVersion",
                    "ruleTransportVersion", "itemPageVersion", "executionCycleVersion", *SERIAL_CAPABILITIES):
            result["telemetry"][key] = integer(telemetry.get(key, 0), key, 0, 100)
        try:
            result["auctionMarket"] = parse_market_export(raw.get("auctionMarket"))
        except (ValueError, TypeError, OverflowError):
            raise ValidationError("全市场行情数据无效，本次未使用") from None
        return result
    except KeyError:
        raise ValidationError("行情快照缺少必要字段") from None


def parse_snapshot(text: str) -> dict:
    """Whitelist the complete trading observation, including accounting evidence."""
    raw = _decode_snapshot(text)
    try:
        result = _snapshot_identity(raw)
        result.update({"phase": _text(raw["phase"], "phase", 32),
                  "error": _text(raw["error"], "error"),
                  "scan": _number(raw["scan"], "scan"),
                  "nextScan": _number(raw["nextScan"], "nextScan"),
                  "spent": integer(raw["spent"], "已花费", 0, 10**15),
                  "buyCount": integer(raw["buyCount"], "购买数量", 0, 10**15)})
        result["cancelNewError"] = ""
        if "cancelNewRejectedRequest" in raw:
            rejected = _text(raw["cancelNewRejectedRequest"], "定向撤单拒绝请求", 64)
            validate_request_id(rejected)
            if not result["error"]:
                raise ValidationError("定向撤单拒绝回执缺少原因")
            if rejected == result["ack"] and raw.get("fatalError") is False and result["phase"] != "error":
                result["cancelNewError"], result["error"] = result["error"], ""
        result["moneyKnown"] = raw.get("moneyKnown") is True
        result["money"] = integer(raw.get("money", 0), "角色金币", 0, 2**53 - 1)
        for name in ("ah", "running"):
            if type(raw[name]) is not bool:
                raise ValidationError(f"快照 {name} 必须是布尔值")
            result[name] = raw[name]
        if not result["session"] or result["phase"] not in {"idle", "scanning", "ready", "wait", "waiting_api", "error", "interval", "throttled", "paused"}:
            raise ValidationError("快照会话或状态无效")
        result.update(_pending_identity(raw))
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
        if type(raw.get("runPaused", False)) is not bool:
            raise ValidationError("本轮暂停标志必须为布尔值")
        result["runPaused"] = raw.get("runPaused", False)
        for name in ("cycleId", "nextScanAt", "scanInterval"):
            result[name] = integer(raw.get(name, 0), name, 0, 10**15)
        result["runSpent"] = integer(raw.get("runSpent", 0), "本轮支出", 0, 10**15)
        result["runBuyCount"] = integer(raw.get("runBuyCount", 0), "本轮买入数量", 0, 10**15)
        for name in ("reservedSpent", "reservedBuyCount"):
            result[name] = integer(raw.get(name, 0), name, 0, 10**15)
        result["recovery"] = parse_recovery(raw.get("recovery", {}))
        result["configAck"] = _text(raw.get("configAck", ""), "已应用配置请求", 64)
        result["configRevision"] = integer(raw.get("configRevision", 0), "已应用配置版本", 0, 10**15)
        result["pendingTx"] = parse_transaction_record(raw.get("pendingTx", {}))
        result["reconciledSell"] = parse_transaction_record(raw.get("reconciledSell", {}), receipt=True)
        result["unconfirmedSell"] = parse_transaction_record(raw.get("unconfirmedSell", {}), unconfirmed=True)
        result["receipts"] = parse_receipts(raw.get("receipts", []))
        result["execution"] = parse_execution(raw.get("execution", {}))
        result["anomalies"] = parse_anomalies(raw.get("anomalies", []))
        for key in ("anomalyOffset", "anomalyCount", "anomalyNextOffset"):
            result[key] = integer(raw.get(key, 0), key, 0, 10**9)
        if type(raw.get("anomalyHasMore", False)) is not bool:
            raise ValidationError("异常订单分页状态无效")
        result["anomalyHasMore"] = raw.get("anomalyHasMore", False)
        resolution = raw.get("anomalyResolution", {})
        if not isinstance(resolution, dict):
            raise ValidationError("异常处理回执无效")
        result["anomalyResolution"] = {}
        if resolution:
            if resolution.get("status") not in {"success", "failure"}:
                raise ValidationError("异常处理结果无效")
            result["anomalyResolution"] = {key: _text(resolution[key], key, 128)
                                          for key in ("request", "sourceSession", "actionId")}
            result["anomalyResolution"]["status"] = resolution["status"]
        if any(key in raw for key in ("anomalyOffset", "anomalyCount", "anomalyNextOffset", "anomalyHasMore")):
            if (result["anomalyNextOffset"] != result["anomalyOffset"] + len(result["anomalies"])
                    or result["anomalyNextOffset"] > result["anomalyCount"]
                    or result["anomalyHasMore"] != (result["anomalyNextOffset"] < result["anomalyCount"])):
                raise ValidationError("异常订单分页边界无效")
        result["inventoryIdentity"] = _inventory_identity(raw)
        try:
            result["inventory"] = parse_inventory(raw.get("inventory"))
        except (ValueError, TypeError, KeyError):
            result["inventory"] = None
            result["inventoryError"] = "库存数据未完整读取，保留上次资料"
        result["inventoryDeferred"] = raw.get("inventoryDeferred") is True
        result["pickupItemId"] = integer(raw.get("pickupItemId", 0), "取件物品", 0, 10_000_000)
        failures = raw.get("failedAttempts", [])
        if not isinstance(failures, list) or len(failures) > 100:
            raise ValidationError("失败动作摘要数量无效")
        result["failedAttempts"] = []
        for record in failures:
            if (not isinstance(record, dict) or record.get("status") not in {"unconfirmed", "not_sent", "target_sold"}
                    or record.get("kind") not in {"buy", "sell", "cancel"}):
                raise ValidationError("失败动作摘要无效")
            clean = {key: _text(record[key], key, 128) for key in ("sourceSession", "actionId")}
            if not clean["sourceSession"] or not clean["actionId"]:
                raise ValidationError("失败动作摘要身份无效")
            clean.update(kind=record["kind"], status=record["status"])
            for key, low, high in (("itemId", 1, 10000000), ("qty", 1, 10000),
                                   ("price", 0, 10**12), ("total", 0, 10**15), ("at", 0, 10**15)):
                clean[key] = integer(record[key], key, low, high)
            result["failedAttempts"].append(clean)
        result["failureEvicted"] = integer(raw.get("failureEvicted", 0), "淘汰失败摘要数", 0, 10**15)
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
            if not result_id or status not in {"prepared", "confirmed", "not_sent", "target_sold", "unconfirmed", "recovered"}:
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
            result["telemetry"] = _telemetry_identity(telemetry)
            result["telemetry"].update({"receiverNonce": _text(telemetry.get("receiverNonce", ""), "receiverNonce", 128),
                                   "bootstrapNonce": _text(telemetry.get("bootstrapNonce", ""), "bootstrapNonce", 32),
                                   "receiverRemaining": _number(telemetry.get("receiverRemaining", 0), "接收剩余时间"),
                                   "reject": _text(telemetry.get("reject", ""), "接收状态", 128)})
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
            result["telemetry"]["keys"] = {key: _text(keys.get(key, ""), key, 32) for key in ("mode", "action", "command", "diagnostic", "bootstrapZero", "bootstrapOne", "bootstrapCommit", "stop")}
            result["telemetry"]["uiVersion"] = _text(telemetry.get("uiVersion", ""), "UI版本", 64)
            result["telemetry"]["rulesVersion"] = integer(telemetry.get("rulesVersion", 0), "规则版本", 0, 100)
            result["telemetry"]["hotConfigVersion"] = integer(telemetry.get("hotConfigVersion", 0), "热更新版本", 0, 100)
            for key in ("recoveryVersion", "randomIntervalVersion", "itemIntervalVersion", "fairSchedulingVersion", "tradeSafetyVersion", "auctionDurationVersion", "buyStagesVersion", "sellContinueVersion", "manualRecoveryVersion", "stopVersion", "pauseResumeVersion", "universalPauseVersion", "stopKeyVersion", "autonomousRecoveryVersion", *SERIAL_CAPABILITIES):
                result["telemetry"][key] = integer(telemetry.get(key, 0), key, 0, 100)
        # Invalid optional read-only market data cannot invalidate trade telemetry.
        try:
            result["auctionMarket"] = parse_market_export(raw.get("auctionMarket"))
        except (ValueError, TypeError, OverflowError) as exc:
            result["auctionMarket"] = None
            result["marketError"] = "全市场行情数据无效，本次未使用"
        if "telemetry" in result:
            capability = raw.get("telemetry", {}).get("marketVersion", 0)
            result["telemetry"]["marketVersion"] = capability if type(capability) is int and capability == 1 else 0
            result["telemetry"]["marketBusy"] = result["telemetry"]["marketVersion"] == 1 and raw["telemetry"].get("marketBusy") is not False
            capability = raw.get("telemetry", {}).get("mailVersion", 0)
            result["telemetry"]["mailVersion"] = capability if type(capability) is int and capability == 1 else 0
            result["telemetry"]["mailBusy"] = result["telemetry"]["mailVersion"] == 1 and raw["telemetry"].get("mailBusy") is not False
            result["telemetry"]["mailOpen"] = raw["telemetry"].get("mailOpen") is True
            result["telemetry"]["merchantBusy"] = raw["telemetry"].get("merchantBusy") is True
        if not isinstance(raw["items"], list) or len(raw["items"]) > 120:
            raise ValidationError("行情数量无效")
        result["itemTotal"] = integer(raw.get("itemTotal", len(raw["items"])), "规则总数", 0, 10000000)
        result["itemOffset"] = integer(raw.get("itemOffset", 0), "规则分页偏移", 0, result["itemTotal"])
        result["stateComplete"] = raw.get("stateComplete", len(raw["items"]) == result["itemTotal"]) is True
        try:
            result["statePage"] = parse_page(raw.get("statePage"), parse_market_item, parse_guardian)
        except (ValueError, TypeError, KeyError) as exc:
            raise ValidationError("完整状态分页无效：" + str(exc)) from None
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
        if raw.get("telemetry", {}).get("mailDepositVersion") == 1:
            try:
                result["mail"] = {"depositReceipts": parse_deposit_receipts(raw["mail"]["depositReceipts"])}
            except (MailProfitError, TypeError, KeyError):
                raise ValidationError("邮箱押金回执无效，原账本保留") from None
            result["telemetry"]["mailDepositVersion"] = 1
        try:
            result["reentry"] = parse_reentry(raw.get("reentry"))
        except ReentryError:
            result["reentry"] = None
        try:
            result["guardian"] = parse_guardian(raw.get("guardian"))
        except GuardianError:
            result["guardian"] = None
        receipt = raw.get("guardianRestore")
        result["guardianRestore"] = ({key: _text(receipt.get(key, ""), key, 128)
            for key in ("request", "session", "runId", "startRequest")} if isinstance(receipt, dict) else {})
        if "telemetry" in result:
            result["telemetry"]["guardianRestoreVersion"] = 2 if raw.get("telemetry", {}).get("guardianRestoreVersion") == 2 else 0
            for capability in ("ruleTransportVersion", "itemPageVersion", "executionCycleVersion", "autoPickupVersion",
                               "autoMailMoneyVersion"):
                result["telemetry"][capability] = integer(raw.get("telemetry", {}).get(capability, 0), capability, 0, 100)
        return result
    except KeyError:
        raise ValidationError("快照缺少必要字段") from None


def check_auction_duration_support(current):
    if current.get("telemetry", {}).get("auctionDurationVersion") != 1:
        raise ValidationError("当前和平不支持8/24小时上架，请安装更新并 /reload；未发送上架或更改时长")


def check_buy_stages_support(current):
    if current.get("telemetry", {}).get("buyStagesVersion") != 1:
        raise ValidationError("当前和平不支持分阶段买入，请安装更新并 /reload；未发送买入或更改条件")


def check_automation_capabilities(current):
    if any(current.get("telemetry", {}).get(key) != 1 for key in SERIAL_CAPABILITIES):
        raise ValidationError(f"需要 {APP_VERSION} 串行交易、实际变化确认和停止收尾插件，请更新并 /reload；未发送自动操作")
    if any(current.get("telemetry", {}).get(key) != 1 for key in ("stopVersion", "autonomousRecoveryVersion")):
        raise ValidationError("插件尚未加载完整停止及单次异常跳过协议，请更新并 /reload；未发送自动操作")
    if current.get("telemetry", {}).get("stopKeyVersion") != 1:
        raise ValidationError("插件尚未加载无焦点停止通道，请安装更新和平并 /reload；未发送自动操作")
    telemetry = current.get("telemetry", {})
    if telemetry.get("ruleTransportVersion") != 1 or telemetry.get("itemPageVersion") != 1 or telemetry.get("executionCycleVersion") != 2:
        raise ValidationError("插件尚不支持完整规则传输及独立轻跳，请更新插件并 /reload；未发送自动操作")


def check_config_capabilities(current, config):
    if getattr(config, "auto_mail_money", False) and current.get("telemetry", {}).get("autoMailMoneyVersion") != 1:
        raise ValidationError("当前插件不支持定时收金币，请更新和平并 /reload 后再运行")
    if config.auto_pickup and current.get("telemetry", {}).get("autoPickupVersion") != 1:
        raise ValidationError("当前插件不支持自动取件，请安装插件并 /reload 后再运行")
    if ((config.item_interval_min, config.item_interval_max) != (1, 3)
            and current.get("telemetry", {}).get("itemIntervalVersion") != 1):
        raise ValidationError("游戏插件尚不支持自定义逐物品间隔，请更新插件并 /reload 后再运行")
    if any(rule.sellDuration != 2 for rule in config.rules):
        check_auction_duration_support(current)
    if any(rule.buyStages for rule in config.rules):
        check_buy_stages_support(current)


def check_trade_capabilities(current):
    telemetry = current.get("telemetry", {})
    if current.get("pending") == "sell" and current.get("intent", {}).get("sellDuration", 2) != 2:
        check_auction_duration_support(current)
    if telemetry.get("tradeSafetyVersion") != 1:
        raise ValidationError("和平尚未加载本次交易修复，请先结束助手，安装或更新插件后在游戏输入 /reload；未发送交易")
    if (telemetry.get("rulesVersion") not in {4, 5} or any(telemetry.get(key) != 1 for key in
            ("recoveryVersion", "randomIntervalVersion", "fairSchedulingVersion", *SERIAL_CAPABILITIES))):
        raise ValidationError("等待更新并重载游戏插件，需要本轮恢复、随机间隔及多物品轮转支持；未发送交易")


def _wait_scan_result(current, read_snapshot, delay, item_ids, *, guard=None, notify=None):
    """Bound a one-shot scan without charging readiness waits as result time."""
    configured, seen = set(item_ids), set()
    started = time.monotonic()
    deadline = started + 60
    hard_deadline = started + max(1, len(configured)) * 180
    session, revision = current["session"], current.get("configRevision")
    previous_throttle, previous_item, previous_remaining = False, 0, 0
    previous_api_wait, previous_at, api_wait_started = False, started, None
    while True:
        if guard is not None:
            guard()
        if current["session"] != session or current.get("configRevision") != revision:
            raise ValidationError("查价期间游戏会话或配置已改变，未采用不完整结果")
        if current["phase"] == "error" or current["error"]:
            raise ValidationError("查价失败：" + current["error"])
        if not current["ah"] or current["phase"] not in {"scanning", "wait", "waiting_api", "throttled"}:
            return current
        now = time.monotonic()
        execution = current.get("execution") or {}
        item_id = execution.get("itemId", 0)
        if item_id in configured and item_id not in seen:
            seen.add(item_id)
            deadline = min(hard_deadline, max(deadline, now + 60))
        throttled = current["phase"] == "throttled"
        remaining = execution.get("throttleRemaining", 0)
        api_wait = current["phase"] == "waiting_api"
        if api_wait:
            if api_wait_started is None or item_id != previous_item:
                api_wait_started = now
            # Let the addon perform its final readiness check and publish the outcome.
            if now - api_wait_started >= 126:
                raise ValidationError("游戏接口长时间未恢复，本次查价已停止等待，保留上一份完整行情")
        else:
            api_wait_started = None
        if api_wait or previous_api_wait:
            deadline = min(hard_deadline, deadline + max(0, now - previous_at))
        if api_wait and not previous_api_wait and notify is not None:
            notify("只读查价进行中 · 接口就绪后继续当前物品，结束/F12可取消")
        if throttled and remaining > 0 and (not previous_throttle or item_id != previous_item
                or remaining > previous_remaining + POLL_SECONDS * 2):
            deadline = min(hard_deadline, deadline + min(60, remaining))
            if notify is not None:
                notify(f"只读查价进行中 · 接口限流休息 {remaining} 秒；结束/F12 可取消")
        previous_throttle, previous_item, previous_remaining = throttled, item_id, remaining
        previous_api_wait, previous_at = api_wait, now
        if now >= min(deadline, hard_deadline):
            raise ValidationError("本次查价长时间没有有效进展，已停止等待；接口等待与请求结果分别计时")
        delay(POLL_SECONDS)
        if guard is not None:
            guard()
        current = read_snapshot()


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
                 session: str = "", challenge: str = "", run_id: str = "", success: bool | None = None, offset: int = 0) -> str:
    validate_request_id(request_id)
    if operation not in {"CONFIG", "START", "PAUSE", "STOP", "HOLD", "HOLDALL", "SCAN", "RESET", "ARM", "CANCELNEW", "RECHECK", "RESUME", "RESOLVEANOMALY", "ANOMALYPAGE"}:
        raise ValidationError("命令无效")
    command = f"{PROTOCOL}|{request_id}|{operation}"
    if operation == "CONFIG":
        if config is None:
            raise ValidationError("CONFIG 需要规则配置")
        config = Config.parse(config.to_dict())
        command += f"|150|{config.budget}|" + ";".join(config.rule_wires)
        command += "|210"
        if config.auto_pickup or (config.item_interval_min, config.item_interval_max) != (1, 3):
            command += f"|{config.item_interval_min}|{config.item_interval_max}"
        if config.auto_pickup:
            command += "|1"
    if operation in {"RESUME", "HOLD"}:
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
    if operation == "RESOLVEANOMALY":
        if (not session or not session.isascii() or len(session) > 128 or any(ord(c) < 33 or c == "|" for c in session)
                or not action_id or not action_id.isascii() or not action_id.isdecimal() or len(action_id) > 128 or type(success) is not bool):
            raise ValidationError("异常订单处理身份或结果无效")
        command += "|" + session + "|" + action_id + ("|success" if success else "|failure")
    if operation == "ANOMALYPAGE":
        command += "|" + str(integer(offset, "异常订单页偏移", 0, 10**9))
    return command
