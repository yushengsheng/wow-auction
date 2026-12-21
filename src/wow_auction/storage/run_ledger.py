"""Persist submitted trade intent and confirmed counters across desktop restarts."""
from __future__ import annotations

import json
from pathlib import Path
import time

from wow_auction.storage.atomic_file import write_atomic
from wow_auction.trade_evidence import (
    failed_attempt, parse_intent, recovered_pending, recovery_receipt_matches,
    sell_record_matches, sell_unconfirmed, validate_recovery_request,
)
from wow_auction.validation import ValidationError, integer, snapshot_text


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
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if (not isinstance(value, dict) or value.get("version") != 1
                    or not {"version", "spent", "buyCount", "bought", "pending"} <= set(value)
                    or set(value) - {"version", "spent", "buyCount", "bought", "pending", "recovery", "counterScope"}):
                raise ValueError()
            integer(value["spent"], "本机支出", 0, 10**15)
            integer(value["buyCount"], "本机购买数量", 0, 10**15)
            if not isinstance(value["bought"], dict):
                raise ValueError()
            for key, count in value["bought"].items():
                integer(key, "本机物品 ID", 1, 10_000_000)
                integer(count, "本机物品买入数", 0, 10**15)
            if "counterScope" in value:
                scope = value["counterScope"]
                if (not isinstance(scope, dict)
                        or set(scope) != {"runId", "startRequest", "spent", "buyCount", "bought"}
                        or not snapshot_text(scope["runId"], "本机计数轮次", 128)
                        or not snapshot_text(scope["startRequest"], "本机开始请求", 64)
                        or not isinstance(scope["bought"], dict)):
                    raise ValueError()
                for key in ("spent", "buyCount"):
                    integer(scope[key], "本轮已确认计数", 0, value[key])
                for key, count in scope["bought"].items():
                    integer(key, "本轮物品 ID", 1, 10_000_000)
                    integer(count, "本轮物品计数", 0, value["bought"].get(key, 0))
            pending = value["pending"]
            if pending is not None:
                fields = {"session", "actionId", "pending", "intent", "spent", "buyCount"}
                if not isinstance(pending, dict) or not fields <= set(pending) <= fields | {"at"}:
                    raise ValueError()
                snapshot_text(pending["session"], "本机会话", 128)
                snapshot_text(pending["actionId"], "本机动作 ID", 128)
                if pending["pending"] not in {"buy", "confirm", "sell", "cancel"}:
                    raise ValueError()
                required = {"itemId", "qty", "total", "price"}
                allowed = required | {"auctionId", "cancelNew", "postActionId", "sellDuration", "depositCopper"}
                if not isinstance(pending["intent"], dict) or not required <= set(pending["intent"]) <= allowed:
                    raise ValueError()
                parse_intent(pending["intent"])
                for key in ("spent", "buyCount"):
                    integer(pending[key], "本机动作计数", 0, 10**15)
                if "at" in pending:
                    integer(pending["at"], "本机动作时间", 1, 10**15)
            if value.get("recovery") is not None:
                validate_recovery_request(value["recovery"])
            return value
        except (OSError, UnicodeError, ValueError, KeyError, TypeError):
            raise ValidationError("本机 journal.json 无效，已禁止交易；请保留文件并人工核对") from None

    def _save(self, value: dict):
        try:
            payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            write_atomic(self.path, (payload + "\n").encode("utf-8"))
        except OSError:
            raise ValidationError("无法可靠保存交易记录，已停止输入") from None
        self.state = value

    def clear_pending(self):
        self._save({**self.state, "pending": None})

    def save_recovery(self, request):
        self._save({**self.state, "recovery": request})

    def clear_recovery(self):
        if "recovery" in self.state:
            value = dict(self.state)
            del value["recovery"]
            self._save(value)

    def observe(self, snapshot: dict):
        current = self.state
        value = {**current, "bought": dict(current["bought"])}
        value["spent"] = max(current["spent"], snapshot["spent"])
        value["buyCount"] = max(current["buyCount"], snapshot["buyCount"])
        for item in snapshot["items"]:
            key = str(item["id"])
            if item["bought"]:
                value["bought"][key] = max(value["bought"].get(key, 0), item["bought"])
        scope = current.get("counterScope")
        if scope is not None and self._same_counter_run(scope, snapshot):
            value["counterScope"] = {**scope, "bought": dict(scope["bought"])}
            self._observe_counters(value["counterScope"], snapshot)
        pending, result = current["pending"], snapshot["lastResult"]
        if failed_attempt(snapshot, pending):
            value["pending"] = None
        if sell_unconfirmed(snapshot, pending):
            value["pending"] = None
        if recovered_pending(snapshot, pending):
            value["pending"] = None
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

    @staticmethod
    def _same_counter_run(scope, snapshot):
        return (scope["runId"] == snapshot.get("runId")
                and scope["startRequest"] == snapshot.get("runStartRequest"))

    @staticmethod
    def _observe_counters(value, snapshot):
        for key in ("spent", "buyCount"):
            value[key] = max(value[key], snapshot[key])
        for item in snapshot["items"]:
            key = str(item["id"])
            if item["bought"]:
                value["bought"][key] = max(value["bought"].get(key, 0), item["bought"])

    def counter_state(self, snapshot, *, recovering=False):
        scope = self.state.get("counterScope")
        if scope is not None:
            if not self._same_counter_run(scope, snapshot):
                if recovering:
                    return self.state
                raise ValidationError("游戏本轮记录已更换；请点击结束后重新开始，历史记录保留")
            return scope
        return self.state

    def check_start(self, snapshot: dict):
        if ((self.state["pending"] or {}).get("pending") == "sell"
                and snapshot.get("telemetry", {}).get("sellContinueVersion") != 1):
            raise ValidationError("旧版和平仍保留未确认上架，请更新插件并 /reload 后继续；未重发上架或清空计数")
        if snapshot["transaction"]:
            raise ValidationError("游戏仍有待确认交易，禁止开始新动作")
        if self.state["pending"] is not None:
            raise ValidationError("存在未完成操作，已暂停新交易；请检查连接及插件更新，等待原交易确认或按单次失败归档；记录和计数保留")
        if snapshot.get("unknown") or snapshot.get("pendingTx"):
            raise ValidationError("游戏仍有未知交易，保留记录并等待原交易核对")

    def check_run(self, snapshot: dict):
        self.check_start(snapshot)
        counters = self.counter_state(snapshot)
        if snapshot["spent"] < counters["spent"] or snapshot["buyCount"] < counters["buyCount"]:
            raise ValidationError("游戏本轮计数低于已确认记录，禁止继续旧轮；请点击结束后重新开始，历史记录保留")
        for item in snapshot["items"]:
            if item["bought"] < counters["bought"].get(str(item["id"]), 0):
                raise ValidationError("本轮物品买入计数发生回退，禁止继续旧轮；请点击结束后重新开始，历史记录保留")

    def _bind_counter_scope(self, snapshot):
        scope = {"runId": snapshot["runId"], "startRequest": snapshot["runStartRequest"],
                 "spent": snapshot["spent"], "buyCount": snapshot["buyCount"],
                 "bought": {str(item["id"]): item["bought"] for item in snapshot["items"] if item["bought"]}}
        value = {**self.state, "bought": dict(self.state["bought"]), "counterScope": scope}
        self._observe_counters(value, snapshot)
        self._save(value)

    def accept_start(self, snapshot, request_id, *, paused=False):
        self.check_start(snapshot)
        if (not request_id or snapshot.get("runStartRequest") != request_id or not snapshot.get("runId")
                or not snapshot.get("runActive") or snapshot["running"] is paused
                or snapshot.get("runPaused") is not paused
                or snapshot.get("error") or snapshot.get("phase") == "error"):
            raise ValidationError("开始回执未匹配本次新轮，未重建本轮计数校验")
        scope = self.state.get("counterScope")
        if scope is not None and scope["runId"] == snapshot["runId"] and not self._same_counter_run(scope, snapshot):
            raise ValidationError("新开始请求仍指向旧轮，未重建本轮计数校验")
        if scope is not None and self._same_counter_run(scope, snapshot):
            self.check_run(snapshot)
            self.observe(snapshot)
            return
        self._bind_counter_scope(snapshot)

    def accept_recovery(self, snapshot, request):
        if not recovery_receipt_matches(snapshot, request) or self.state["pending"] is not None:
            raise ValidationError("恢复回执未匹配原记录，未更换计数校验")
        # A verified recovery may create a replacement run, but cannot lower its
        # requested high-water marks or discard the original cumulative evidence.
        if (not snapshot.get("runStartRequest") or snapshot["spent"] < request["spent"]
                or snapshot["buyCount"] < request["buyCount"]
                or any(item["bought"] < request["bought"].get(str(item["id"]), 0) for item in snapshot["items"])):
            raise ValidationError("恢复回执计数低于原记录，未更换计数校验")
        scope = self.state.get("counterScope")
        if scope is not None and self._same_counter_run(scope, snapshot):
            self.check_run(snapshot)
        elif scope is not None:
            self._bind_counter_scope(snapshot)

    def prepare(self, snapshot: dict):
        self.check_run(snapshot)
        pending = {key: snapshot[key] for key in ("session", "actionId", "pending", "intent", "spent", "buyCount")}
        pending["at"] = int(time.time())
        self._save({**self.state, "pending": pending})

    def reset(self):
        self._save(self.empty())
