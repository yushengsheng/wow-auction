"""Manual, exact-count vendor purchases on the existing input worker."""
from __future__ import annotations

import json
import hashlib
import time
import uuid


VIALS = {3371: "空瓶", 3372: "铅瓶", 8925: "水晶瓶", 18256: "灌魔之瓶"}
MAX_QUANTITY = 1_000_000
MAX_COPPER = 10**15
CATALOG_STATES = {"ready", "done", "complete"}


class VialError(ValueError):
    def __init__(self, message, result=None):
        super().__init__(message)
        self.result = result


def integer(value, label, low=0, high=MAX_COPPER):
    if type(value) is not int or not low <= value <= high:
        raise VialError(label + "无效")
    return value


def text(value, label, limit=240, token=False):
    if (not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value)
            or token and (not value.isascii() or any(not (c.isalnum() or c in "_:-.") for c in value))):
        raise VialError(label + "无效")
    return value


def parse_quantities(values):
    if not isinstance(values, list) or len(values) > len(VIALS):
        raise VialError("请选择要购买的瓶子及数量")
    result, seen = [], set()
    for row in values:
        if not isinstance(row, dict) or set(row) != {"itemId", "quantity"}:
            raise VialError("购买数量格式无效")
        item_id = integer(row["itemId"], "瓶子ID", 1)
        quantity = integer(row["quantity"], "购买数量", 0, MAX_QUANTITY)
        if item_id not in VIALS or item_id in seen:
            raise VialError("只能选择四种瓶子且不能重复添加")
        seen.add(item_id)
        if quantity:
            result.append({"itemId": item_id, "quantity": quantity})
    return result


def purchase_quote(catalog):
    prices = {item["itemId"]: (item["priceCopper"], item["bundleQuantity"])
              for item in catalog["items"] if item["available"] != 0}
    return catalog.get("session"), catalog.get("merchantKey"), prices


def cost_ceiling(item, quantity):
    """Upper bound in whole copper for the actual number of vials."""
    bundle = item["bundleQuantity"]
    return (item["priceCopper"] * quantity + bundle - 1) // bundle


def parse_snapshot(raw):
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(value, dict):
            raise VialError("商店快照格式无效")
        session = text(value.get("session"), "游戏会话", 128, True)
        if not session:
            raise VialError("游戏会话缺失")
        seq = integer(value.get("seq"), "快照序号", 1)
        source = value.get("merchant")
        if not isinstance(source, dict) or type(source.get("version")) is not int or source["version"] != 1:
            raise VialError("请安装新版和平插件并重载后使用购买瓶子")
        if type(source.get("open")) is not bool:
            raise VialError("商店开启状态无效")
        status = text(source.get("status", "idle"), "商店状态", 40)
        if status not in {"idle", "ready", "working", "pending", "buying", "confirming", "complete", "done", "error", "stopped", "unknown"}:
            raise VialError("商店状态无效")
        merchant = {"version": 1, "session": session, "open": source["open"], "status": status,
                    "merchantKey": text(source.get("merchantKey", ""), "商人标记", 128, True),
                    "scanId": text(source.get("scanId", ""), "商店读取标记", 128, True),
                    "request": text(source.get("request", ""), "商店请求", 128, True),
                    "revision": integer(source.get("revision", 0), "商店版本"),
                    "wallet": integer(source.get("wallet", 0), "钱包余额"),
                    "error": text(source.get("error", ""), "商店错误", 1024), "items": [], "receipts": []}
        items, receipts = source.get("items", []), source.get("receipts", [])
        if not isinstance(items, list) or len(items) > 4 or not isinstance(receipts, list) or len(receipts) > 1024:
            raise VialError("商店数据超过上限")
        seen = set()
        for item in items:
            item_id = integer(item.get("itemId"), "瓶子ID", 1)
            if item_id not in VIALS or item_id in seen:
                raise VialError("商店物品无效或重复")
            seen.add(item_id)
            merchant["items"].append({"itemId": item_id, "name": text(item.get("name", ""), "游戏名称"),
                "priceCopper": integer(item.get("priceCopper"), "整包价格", 1),
                "bundleQuantity": integer(item.get("bundleQuantity"), "每包数量", 1, MAX_QUANTITY),
                "maxStack": integer(item.get("maxStack"), "单次购买上限", 1, MAX_QUANTITY),
                "available": integer(item.get("available"), "商店库存", -1, MAX_QUANTITY),
                "bag": integer(item.get("bag", 0), "背包数量", 0, 10**12)})
        seen = set()
        for row in receipts:
            receipt = {"request": text(row.get("request"), "购买凭证", 128, True),
                "sourceSession": text(row.get("sourceSession"), "凭证会话", 128, True),
                "itemId": integer(row.get("itemId"), "凭证物品", 1),
                "name": text(row.get("name", ""), "凭证名称"),
                "qty": integer(row.get("qty"), "凭证数量", 1, MAX_QUANTITY),
                "costCopper": integer(row.get("costCopper", 0), "实际成本"),
                "at": integer(row.get("at"), "购买时间", 1),
                "status": text(row.get("status"), "购买结果", 32)}
            if (receipt["itemId"] not in VIALS or not receipt["request"] or not receipt["sourceSession"]
                    or receipt["status"] not in {"confirmed", "unknown"}):
                raise VialError("购买凭证无效")
            key = (receipt["sourceSession"], receipt["request"])
            if key in seen:
                raise VialError("购买凭证重复")
            seen.add(key)
            merchant["receipts"].append(receipt)
        return {"session": session, "seq": seq, "ack": value.get("ack", ""), "merchant": merchant}
    except VialError:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
        raise VialError("商店数据未完整就绪，原数据显示保留") from exc


def cost_receipts(receipts):
    """Reuse the confirmed purchase ledger without touching auction run counters."""
    return [{"sourceSession": row["sourceSession"], "actionId": "vial-" + hashlib.sha256(row["request"].encode("ascii")).hexdigest(),
             "kind": "buy", "status": "confirmed", "itemId": row["itemId"], "qty": row["qty"],
             "total": row["costCopper"], "price": row["costCopper"] // row["qty"],
             "at": row["at"], "auctionId": 0}
            for row in receipts if row["status"] == "confirmed"]


class VialClient:
    def __init__(self, bridge, *, cancelled=lambda: False, on_update=lambda result: None,
                 accounting=None, cashflow=None, clock=time.monotonic, sleep=time.sleep, timeout=12):
        self.bridge, self.cancelled, self.on_update, self.accounting = bridge, cancelled, on_update, accounting
        self.clock, self.sleep, self.timeout = clock, sleep, timeout
        self.cashflow = cashflow
        self.session = self.latest = self.result = None
        self.continuation_blocked = False

    def read(self):
        reader = getattr(self.bridge, "stop_snapshot", None) or self.bridge.read_snapshot
        value = parse_snapshot(reader())
        if self.session is not None and value["session"] != self.session:
            self.continuation_blocked = True
            raise VialError("游戏会话已改变，已停止且不会重复购买", self.result)
        if self.latest is not None and value["seq"] < self.latest["seq"]:
            self.continuation_blocked = True
            raise VialError("商店快照发生回退，未继续购买", self.result)
        self.session, self.latest = value["session"], value
        return value

    def persist(self, receipts):
        if self.accounting is not None:
            try:
                records = cost_receipts(receipts)
                if not records:
                    self.accounting.import_receipts([], verify=True)
                for offset in range(0, len(records), 500):
                    self.accounting.import_receipts(records[offset:offset + 500], verify=True)
                    if self.cashflow is not None:
                        self.cashflow.record_purchases(records[offset:offset + 500], verify=True)
            except Exception as exc:
                raise VialError("实际扣款已保留，成本账本尚未可靠保存，停止后续购买；重新读取商店可核对", self.result) from exc
            # Acknowledgement only releases already durable, confirmed receipts.
            # Failure is harmless: the next scan imports and acknowledges again.
            acknowledge = getattr(self.bridge, "ack_vial_receipt", None)
            if acknowledge is not None and not self.cancelled():
                begun, acknowledged = self.clock(), 0
                for receipt in receipts:
                    if self.cancelled() or acknowledged >= 4 or self.clock() - begun >= 3:
                        break
                    if receipt["status"] != "confirmed":
                        continue
                    try:
                        acknowledge("|".join(("WAA1", uuid.uuid4().hex, "VIALACK",
                            receipt["sourceSession"], receipt["request"])))
                        acknowledged += 1
                    except Exception:
                        break

    def send(self, token, operation, *fields):
        if self.cancelled():
            raise VialError("本次购买已停止，未发送后续请求", self.result)
        wire = "|".join(("WAA1", token, operation, *(str(field) for field in fields)))
        self.bridge.send_vial_command(wire, self.cancelled)

    def scan(self):
        baseline = self.read()
        self.persist(baseline["merchant"]["receipts"])
        if not baseline["merchant"]["open"]:
            raise VialError("请先在游戏里打开售卖瓶子的系统商店", self.result)
        token = uuid.uuid4().hex
        self.send(token, "VIALSCAN")
        deadline = self.clock() + self.timeout
        for _ in range(160):
            current = self.read()
            shop = current["merchant"]
            if current["seq"] > baseline["seq"] and current["ack"] == token and shop["request"] == token:
                if (shop["status"] in CATALOG_STATES and shop["open"]
                        and shop["scanId"] and shop["merchantKey"]):
                    return current
                if shop["status"] == "error":
                    raise VialError("商店读取被拒绝：" + shop["error"], self.result)
            if self.cancelled() or self.clock() >= deadline:
                break
            self.sleep(.1)
        raise VialError("商店读取未确认，未发送购买", self.result)

    def buy(self, current, item, quantity):
        token = current["merchant"]["scanId"]
        price, bundle = item["priceCopper"], item["bundleQuantity"]
        ceiling = cost_ceiling(item, quantity)
        if price < bundle:
            raise VialError("该商店单件计价不足1铜，暂不自动购买", self.result)
        if current["merchant"]["wallet"] < ceiling:
            raise VialError("金币不足，未发送后续购买", self.result)
        if self.cancelled():
            raise VialError("本次购买已停止，未发送后续请求", self.result)
        try:
            self.send(token, "VIALBUY", current["merchant"]["scanId"], item["itemId"], quantity, price, bundle, ceiling)
        except VialError:
            raise
        except Exception:
            delivery = getattr(self.bridge, "last_command_submission", None)
            if (isinstance(delivery, dict) and delivery.get("submitted") is False
                    and str(delivery.get("text", "")).startswith("WAA1|" + token + "|")):
                raise
            # An ambiguous delivery is observed once, never resubmitted.
        deadline = self.clock() + self.timeout
        for _ in range(160):
            try:
                observed = self.read()
            except Exception:
                # Once submitted, keep the worker occupied while the game may
                # still settle. Transient reads never authorize another buy.
                if self.clock() >= deadline:
                    break
                self.sleep(.1)
                continue
            shop = observed["merchant"]
            for receipt in shop["receipts"]:
                if receipt["sourceSession"] != current["session"] or receipt["request"] != token:
                    continue
                if (receipt["status"] == "confirmed" and receipt["itemId"] == item["itemId"]
                        and receipt["qty"] == quantity and price * quantity // bundle <= receipt["costCopper"] <= ceiling):
                    return observed, receipt
                raise VialError("本次购买未准确确认，已停止且不会重复购买，请核对背包和余额", self.result)
            if observed["ack"] == token and shop["request"] == token and shop["status"] == "error":
                raise VialError("购买被拒绝：" + shop["error"], self.result)
            if self.clock() >= deadline:
                break
            self.sleep(.1)
        raise VialError("购买结果待核对，已停止且不会重复发送，请核对背包和余额", self.result)

    def execute(self, operation, quantities, request, *, preview=None):
        quantities = parse_quantities(list(quantities or []))
        rows = [{"itemId": row["itemId"], "name": VIALS[row["itemId"]], "target": row["quantity"],
                 "bought": 0, "costCopper": 0} for row in quantities]
        self.result = {"request": request, "status": "running", "catalog": None, "rows": rows, "spentCopper": 0, "message": "正在读取商店"}
        try:
            current = self.scan()
            self.result["catalog"] = current["merchant"]
            if operation == "VIALSCAN":
                self.result.update(status="ready", message="商店资料已读取；数量单位为个")
                self.on_update(self.result)
                return self.result
            if operation != "VIALBUY" or not rows:
                raise VialError("请至少填写一种瓶子的正整数购买数量", self.result)
            session, merchant_key, quotes = purchase_quote(current["merchant"])
            if preview is not None:
                shown_session, shown_key, shown_quotes = preview
                if session != shown_session or merchant_key != shown_key:
                    raise VialError("游戏会话或商人已改变，未发送购买，请重新读取商店", self.result)
                for row in rows:
                    item_id = row["itemId"]
                    if item_id not in quotes:
                        raise VialError(row["name"] + "已停售或售罄，未发送购买，请重新读取商店", self.result)
                    if quotes[item_id] != shown_quotes.get(item_id):
                        raise VialError(row["name"] + "报价已改变，未发送购买，请重新读取商店", self.result)
            started, steps = self.clock(), 0
            for row in rows:
                while row["bought"] < row["target"]:
                    if self.cancelled():
                        self.result.update(status="stopped", message="已停止后续购买；已确认数量及成本保留")
                        return self.result
                    if steps >= 4096 or self.clock() - started > 300:
                        raise VialError("本次购买达到处理上限；剩余数量未购买", self.result)
                    item = next((item for item in current["merchant"]["items"] if item["itemId"] == row["itemId"]), None)
                    if item is None:
                        raise VialError("当前商店未售卖" + row["name"], self.result)
                    if (current["merchant"]["merchantKey"] != merchant_key
                            or quotes.get(item["itemId"]) != (item["priceCopper"], item["bundleQuantity"])):
                        raise VialError("商人或价格已改变，已停止后续购买；请重新读取商店", self.result)
                    quantity = min(row["target"] - row["bought"], item["maxStack"])
                    if item["available"] >= 0:
                        quantity = min(quantity, item["available"])
                    if quantity < 1:
                        raise VialError(row["name"] + "已售罄；剩余数量未购买", self.result)
                    self.result["currentName"] = row["name"]
                    self.result["message"] = "正在购买" + row["name"] + f" {quantity}个，等待入包及扣款确认"
                    self.on_update(self.result)
                    current, receipt = self.buy(current, item, quantity)
                    self.result["catalog"] = current["merchant"]
                    row["name"] = receipt["name"] or row["name"]
                    row["bought"] += receipt["qty"]
                    row["costCopper"] += receipt["costCopper"]
                    self.result["spentCopper"] += receipt["costCopper"]
                    self.on_update(self.result)
                    self.persist([receipt])
                    steps += 1
                    if self.continuation_blocked:
                        raise VialError("游戏会话或快照曾发生变化，已保存确认成本并停止后续购买", self.result)
                    if self.cancelled():
                        self.result.update(status="stopped", message="已停止后续购买；已确认数量及成本保留")
                        return self.result
                    if row["bought"] < row["target"] or row is not rows[-1]:
                        current = self.scan()
                        self.result["catalog"] = current["merchant"]
            self.result.update(status="done", message="已按实际个数完成购买，成本按真实扣款记录")
            return self.result
        except Exception as exc:
            self.result.update(status="error", message=str(exc) if isinstance(exc, VialError) else "购买通信或成本存储中断；已停止且不会重复购买")
            raise VialError(self.result["message"], self.result) from exc
        finally:
            self.on_update(self.result)
