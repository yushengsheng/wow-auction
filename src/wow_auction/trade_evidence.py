"""Trade evidence shared by the snapshot parser, session and durable journal."""
from __future__ import annotations

from wow_auction.config import auction_duration
from wow_auction.validation import ValidationError, integer, snapshot_text as _text, validate_request_id



def parse_intent(value: dict) -> dict:
    if not isinstance(value, dict):
        raise ValidationError("动作意图无效")
    if not value:
        return {}
    clean = {name: integer(value[name], name, 0, 10**15)
             for name in ("itemId", "qty", "total", "price")}
    if clean["itemId"] < 1 or clean["qty"] < 1:
        raise ValidationError("动作意图物品或数量无效")
    if "sellDuration" in value:
        clean["sellDuration"] = auction_duration(value["sellDuration"])
    if "depositCopper" in value:
        clean["depositCopper"] = integer(value["depositCopper"], "上架押金", 0, 10**15)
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


def parse_transaction_record(value: dict, *, receipt: bool = False, unconfirmed: bool = False) -> dict:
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
                           ("at", 0 if unconfirmed else 1, 10**15), ("createdAuctionId", 0, 2**53 - 1)):
        clean[key] = integer(value[key], key, low, high)
    if clean["kind"] == "sell" and (clean["price"] <= 0 or clean["total"] != 0):
        raise ValidationError("发布交易价格或总额无效")
    if "depositCopper" in value:
        clean["depositCopper"] = integer(value["depositCopper"], "上架押金", 0, 10**15)
    if receipt or unconfirmed:
        status = "unconfirmed" if unconfirmed else "confirmed"
        if (not unconfirmed and not clean["sourceSession"]) or clean["kind"] != "sell" or value["status"] != status:
            raise ValidationError("发布复核回执无效")
        clean["status"] = status
        time_key = "recordedAt" if unconfirmed else "verifiedAt"
        clean[time_key] = integer(value[time_key], "记录时间", clean["at"], 10**15)
        if unconfirmed and "scanCycleId" in value:
            clean["scanCycleId"] = integer(value["scanCycleId"], "扫描周期", 0, 10**15)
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


def sell_unconfirmed(snapshot: dict, pending: dict | None) -> bool:
    if (not pending or pending.get("pending") != "sell"
            or snapshot.get("telemetry", {}).get("sellContinueVersion") != 1
            or snapshot["transaction"] or snapshot.get("pendingTx") or snapshot.get("unknown")):
        return False
    record = snapshot.get("unconfirmedSell", {})
    if record:
        return record.get("status") == "unconfirmed" and sell_record_matches(pending, record)
    return (snapshot["session"] == pending["session"]
            and snapshot["lastResult"] == {"actionId": pending["actionId"], "status": "unconfirmed"})


def failed_attempt(snapshot, pending):
    if (not pending or snapshot.get("telemetry", {}).get("autonomousRecoveryVersion") != 1
            or snapshot["transaction"] or snapshot.get("pendingTx") or snapshot.get("unknown")):
        return None
    kind = "buy" if pending["pending"] in {"buy", "confirm"} else pending["pending"]
    for record in snapshot.get("failedAttempts", []):
        if (record["sourceSession"] == pending["session"] and record["actionId"] == pending["actionId"]
                and record["kind"] == kind
                and all(record[key] == pending["intent"][key] for key in ("itemId", "qty", "price", "total"))):
            return record
    if (snapshot["session"] == pending["session"] and snapshot["lastResult"] == {
            "actionId": pending["actionId"], "status": "unconfirmed"}
            and not snapshot.get("unconfirmedSell")):
        return {"sourceSession": pending["session"], "actionId": pending["actionId"],
                "kind": kind, "status": "unconfirmed", **pending["intent"]}
    return None


RECOVERY_FIELDS = ("sourceSession", "actionId", "kind", "itemId", "qty", "price", "total")


def recovery_target(value, *, local=False):
    if not value:
        return {}
    if not isinstance(value, dict):
        raise ValidationError("恢复交易身份无效")
    intent = value.get("intent", {}) if local else value
    result = {"sourceSession": value.get("session") if local else value.get("sourceSession"),
              "actionId": value.get("actionId"), "kind": value.get("pending") if local else value.get("kind")}
    for key in ("sourceSession", "actionId"):
        text = _text(result[key], "恢复交易身份", 128)
        if not text or not text.isascii() or any(ord(c) < 33 or c == "|" for c in text):
            raise ValidationError("恢复交易身份缺失或无效，原记录保留")
    if result["kind"] not in ({"buy", "confirm", "sell", "cancel"} if local else {"buy", "quote", "sell", "cancel"}):
        raise ValidationError("恢复交易类型无效")
    for key, low, high in (("itemId", 1, 10000000), ("qty", 1, 10000), ("price", 0, 10**12), ("total", 0, 10**15)):
        result[key] = integer(intent.get(key), key, low, high)
    if result["kind"] in ({"confirm"} if local else {"buy"}) and (result["price"] <= 0 or result["total"] <= 0):
        raise ValidationError("未知买入缺少完整金额，未清除记录")
    if result["kind"] == "sell" and (result["price"] <= 0 or result["total"] != 0):
        raise ValidationError("未知上架身份无效")
    return result


def normalized_recovery_target(target, *, local=False):
    return {**target, "kind": {"buy": "quote", "confirm": "buy"}.get(target["kind"], target["kind"])} if local and target else target


def parse_recovery(value):
    if not value:
        return {}
    if not isinstance(value, dict) or value.get("status") != "recovered":
        raise ValidationError("异常恢复回执无效")
    result = {key: _text(value[key], key, 128) for key in ("request", "session", "runId", "resultRunId")}
    if not result["request"] or not result["session"] or not result["resultRunId"]:
        raise ValidationError("异常恢复回执身份缺失")
    targets = value["targets"]
    if not isinstance(targets, list) or len(targets) > 2:
        raise ValidationError("异常恢复目标数量无效")
    result.update(status="recovered", at=integer(value["at"], "恢复时间", 0, 10**15),
                  targets=[recovery_target(target) for target in targets])
    return result


def recovered_pending(snapshot, pending):
    receipt = snapshot.get("recovery", {})
    if (not pending or not receipt or receipt.get("status") != "recovered"
            or snapshot.get("telemetry", {}).get("manualRecoveryVersion") != 1
            or snapshot["transaction"] or snapshot.get("pendingTx") or snapshot.get("unknown")
            or snapshot["pending"] or snapshot["actionId"]):
        return False
    target = normalized_recovery_target(recovery_target(pending, local=True), local=True)
    return target in receipt["targets"]


def recovery_receipt_matches(snapshot, request):
    receipt = snapshot.get("recovery", {})
    targets = [value for value in (request["game"], normalized_recovery_target(request["local"], local=True)) if value]
    targets = [value for index, value in enumerate(targets) if value not in targets[:index]]
    return bool(receipt and receipt.get("status") == "recovered"
                and all(receipt.get(key) == request[key] for key in ("request", "session", "runId"))
                and len(receipt["targets"]) == len(targets) and all(value in receipt["targets"] for value in targets)
                and snapshot.get("runId") == receipt["resultRunId"] and not snapshot["transaction"]
                and not snapshot.get("pendingTx") and not snapshot.get("unknown")
                and not snapshot["pending"] and not snapshot["actionId"])


def validate_recovery_request(value):
    if not isinstance(value, dict) or set(value) != {"request", "session", "runId", "game", "local", "spent", "buyCount", "bought"}:
        raise ValidationError("本机恢复请求无效，原记录保留")
    for key in ("request", "session", "runId"):
        token = _text(value[key], key, 128)
        if (not token and key != "runId") or any(c in token for c in "|\r\n"):
            raise ValidationError("本机恢复身份无效")
    validate_request_id(value["request"])
    for name in ("game", "local"):
        target = value[name]
        if target:
            if set(target) != set(RECOVERY_FIELDS):
                raise ValidationError("本机恢复交易字段无效")
            parsed = recovery_target({"session": target["sourceSession"], "actionId": target["actionId"],
                "pending": target["kind"], "intent": target}, local=True) if name == "local" else recovery_target(target)
            if parsed != target:
                raise ValidationError("本机恢复交易值无效")
    for key in ("spent", "buyCount"):
        integer(value[key], key, 0, 10**15)
    if not isinstance(value["bought"], dict):
        raise ValidationError("本机恢复物品计数无效")
    for key, count in value["bought"].items():
        integer(key, "物品ID", 1, 10000000)
        integer(count, "已确认买入", 0, 10**15)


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
