"""Session-scoped game transport, command acceptance and action confirmation."""
from __future__ import annotations

import copy
import json
import sqlite3
import time
import uuid

from wow_auction.bridge.winbridge import BridgeError, InputBusy, InputStopped, SnapshotUnavailable
from wow_auction.config import Config
from wow_auction.inventory import retain_sources, snapshot_market_scope
from wow_auction.market_service import MarketSessionChanged
from wow_auction.protocol import (
    ACTION_TIMEOUT, PROTOCOL, SELL_ACTION_TIMEOUT, Freshness, action_wait_timeout,
    check_automation_capabilities, check_config_capabilities, check_trade_capabilities,
    make_command, make_recovery_command, parse_hold_snapshot,
    parse_inventory_snapshot, parse_market_and_inventory, parse_snapshot, parse_stop_snapshot,
)
from wow_auction.rule_transport import wire_chunks
from wow_auction.storage.abnormal_orders import pending_order
from wow_auction.storage.run_ledger import Ledger
from wow_auction.trade_evidence import (
    failed_attempt, recovered_pending, recovery_receipt_matches, recovery_target, sell_record_matches, sell_unconfirmed,
)
from wow_auction.validation import ValidationError, integer


class ActionConsumptionFailed(ValidationError):
    """The original key needs the driver's bounded stop settlement."""

    held = False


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


class ProtocolClient:
    def __init__(self, bridge, on_snapshot=None, on_event=None, ledger: Ledger | None = None,
                 action_ready=None, action_gate=None, on_prepare=None, abnormal_orders=None, on_drain=None):
        self.bridge = bridge
        self.freshness = Freshness()
        self.on_snapshot = on_snapshot or (lambda _: None)
        self.on_event = on_event or (lambda *_: None)
        self.last_snapshot = None
        self.last_command = None
        self.ledger = ledger
        self._reading_full_snapshot = False
        self.action_ready, self.action_gate = action_ready, action_gate
        self.on_prepare = on_prepare
        self._action_in_flight = False
        self._awaiting_action = None
        self.abnormal_orders, self.on_drain = abnormal_orders, on_drain

    def _retain_complete_data(self, result):
        previous = self.last_snapshot or {}
        same_market = snapshot_market_scope(result) == snapshot_market_scope(previous)
        old_items = {row["id"]: row for row in previous.get("items", [])} if same_market else {}
        # Only the current page owns counters and membership. Retain complete quotes by ID.
        merged = {}
        current_fields = {"bag", "bought", "sold", "owned", "runBought", "runBoughtKnown", "reservedBought",
                          "enabled", "running", "configRevision", "strategyState", "strategyReason", "strategyReferencePrice"}
        for row in result["items"]:
            old = old_items.get(row["id"])
            merged[row["id"]] = ({**row, **{key: old[key] for key in old if key not in current_fields}}
                if old and old.get("complete") and (not row.get("complete") or old.get("at", 0) > row.get("at", 0)) else row)
        result["items"] = [merged[row["id"]] for row in result["items"]]
        # Driver publications merge full and passive reads in observation order.
        # Only standalone clients need to fall back to the previous trade frame.
        fallback = None if "inventoryObservation" in previous else previous.get("inventory")
        retain_sources(result.get("inventory"), fallback)

    def snapshot(self, *, recovering=False, stopping=False) -> dict:
        text = (self.bridge.stop_snapshot() if stopping else
                self.bridge.recover_snapshot() if recovering else self.bridge.read_snapshot())
        result = parse_snapshot(text)
        return self._observe_snapshot(result, recovering=recovering)

    def market_snapshot(self) -> dict:
        # Reading market telemetry may follow /reload; it must never rebind the
        # trading session or settle a ledger record on the collector's behalf.
        generation = self._inventory_generation()
        result, inventory = parse_market_and_inventory(self.bridge.read_snapshot())
        freshness = getattr(self, "_market_freshness", None)
        if freshness is None or freshness.session != result["session"]:
            freshness = Freshness()
            self._market_freshness = freshness
        freshness.accept(result)
        self._cache_inventory_projection(inventory, generation)
        return result

    def _inventory_generation(self):
        generation = getattr(getattr(self.bridge, "emergency", None), "generation", None)
        return generation if type(generation) is int else None

    def _cache_inventory_projection(self, result, generation=None):
        freshness = getattr(self, "_inventory_freshness", None)
        if freshness is None or freshness.session != result["session"]:
            freshness = Freshness()
            self._inventory_freshness = freshness
        freshness.accept(result)
        if generation is not None:
            result["generation"] = generation
        self.last_inventory_snapshot = result
        self._inventory_read_serial = getattr(self, "_inventory_read_serial", 0) + 1
        return result

    def inventory_snapshot(self, *, cancelled=None) -> dict:
        generation = self._inventory_generation()
        reader = getattr(self.bridge, "read_inventory_snapshot", None)
        text = reader(cancelled=cancelled) if callable(reader) else self.bridge.read_snapshot()
        return self._cache_inventory_projection(parse_inventory_snapshot(text), generation)

    def refresh_inventory(self, *, read_only, cancelled):
        """Never route inventory through the transaction observer or arm a game action."""
        before = getattr(self, "last_inventory_snapshot", None)
        if read_only or not before or "inventoryRefresh" not in before:
            before = self.inventory_snapshot(cancelled=cancelled)
        if "inventoryRefresh" not in before:
            raise ValidationError("请安装新版和平插件并重载游戏界面后再更新库存。")
        if read_only:
            return before
        if cancelled():
            raise InputStopped("库存更新已取消")
        generation = self._inventory_generation()
        request = uuid.uuid4().hex
        text = self.bridge.send_command(f"{PROTOCOL}|{request}|INVENTORY")
        result = parse_inventory_snapshot(text)
        if result["session"] != before["session"] or result.get("inventoryRefresh") != request:
            raise ValidationError("游戏未确认最新库存，保留上次资料。")
        return self._cache_inventory_projection(result, generation)

    def _observe_snapshot(self, result, *, recovering=False):
        if recovering and result["session"] != self.freshness.session:
            self.freshness = Freshness()
        self.freshness.accept(result)
        self._retain_complete_data(result)
        observed_pending = copy.deepcopy(self.ledger.state["pending"]) if self.ledger is not None else None
        store = self.abnormal_orders
        if store is not None:
            store.ingest(result.get("anomalies", []))
            pending = self.ledger.state["pending"] if self.ledger is not None else None
            failure = failed_attempt(result, pending)
            if pending and (failure and failure.get("status") == "unconfirmed" or sell_unconfirmed(result, pending)):
                self._archive_pending(pending, result, "交易实际变化未确认")
            receipts = result.get("receipts", [])
            receipt = result.get("reconciledSell")
            pending = self.ledger.state["pending"] if self.ledger is not None else None
            candidates = [(row["sourceSession"], row["actionId"]) for row in receipts]
            if receipt:
                candidates.append((receipt["sourceSession"], receipt["actionId"]))
            if pending:
                candidates.append((pending["session"], pending["actionId"]))
            excluded = store.identities(candidates)
            result["receipts"] = [row for row in receipts
                if (row["sourceSession"], row["actionId"]) not in excluded]
            if receipt and (receipt["sourceSession"], receipt["actionId"]) in excluded:
                result["reconciledSell"] = {}
            if self.ledger is not None:
                pending = self.ledger.state["pending"]
                if pending and (pending["session"], pending["actionId"]) in excluded:
                    self.ledger.clear_pending()
        if self.ledger is not None:
            pending = observed_pending
            failure = failed_attempt(result, pending)
            if failure:
                self.on_event("action_failed", {"pending": copy.deepcopy(pending), "record": failure,
                    "status": failure["status"], "reason": "attempt_skipped", "confirmed": False})
            if sell_unconfirmed(result, pending):
                self.on_event("sell_unconfirmed", {"pending": copy.deepcopy(pending),
                    "record": result.get("unconfirmedSell", {}), "status": "unconfirmed"})
            if recovered_pending(result, pending):
                self.on_event("manual_recovery_recorded", {"pending": copy.deepcopy(pending),
                    "record": result["recovery"], "status": "recovered"})
            self.ledger.observe(result)
            if self.ledger.state["pending"] is None:
                self._awaiting_action = None
        self.last_snapshot = result
        self.on_snapshot(result)
        return result

    def _archive_pending(self, pending, snapshot, reason):
        if self.abnormal_orders is None:
            return
        intent = pending["intent"]
        name = next((row.get("name", "") for row in snapshot.get("items", []) if row["id"] == intent["itemId"]), "")
        order = pending_order(pending, reason, item_name=name, run_id=snapshot.get("runId", ""))
        if order is not None:
            self.abnormal_orders.ingest([order])

    def _wait_stop_drain(self, text, baseline):
        if baseline.get("telemetry", {}).get("stopDrainVersion") != 1:
            return text
        deadline = time.monotonic() + SELL_ACTION_TIMEOUT
        for _ in range(201):
            state = parse_stop_snapshot(text)
            if state["session"] != baseline["session"] or state["seq"] <= baseline["seq"]:
                raise ValidationError("收尾期间插件会话或快照身份已改变，未确认停止")
            if not state.get("execution"):
                return text
            draining = bool(state["execution"].get("draining") or state["transaction"] or state.get("pendingTx"))
            if self.on_drain is not None:
                self.on_drain(draining, state.get("execution", {}).get("stage", "confirm") if draining else "")
            if not draining:
                return text
            # Publish and persist each advancing confirmation observation without input.
            try:
                complete = parse_snapshot(text)
            except ValidationError:
                complete = None
            if complete is not None:
                if self.freshness.session != complete["session"]:
                    self.freshness = Freshness()
                if complete["seq"] > self.freshness.seq:
                    self._observe_snapshot(complete)
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
            text = self.bridge.stop_snapshot()
        raise ValidationError("交易只读收尾超过等待上限，保留活动记录并禁止新动作")

    def resolve_anomaly(self, record):
        current = self.snapshot(stopping=True)
        request = uuid.uuid4().hex
        command = make_command("RESOLVEANOMALY", request, session=record["sourceSession"], action_id=record["actionId"], success=record["resolution"] == "success")
        reply = self.bridge.send_anomaly_resolution(command)
        result = self._observe_snapshot(parse_snapshot(reply)) if isinstance(reply, str) else self.snapshot(stopping=True)
        expected = {"request": request, "sourceSession": record["sourceSession"], "actionId": record["actionId"], "status": record["resolution"]}
        if result["session"] != current["session"] or result["ack"] != request or result.get("anomalyResolution") != expected or any(
                row["sourceSession"] == record["sourceSession"] and row["actionId"] == record["actionId"] for row in result.get("anomalies", [])):
            raise ValidationError("插件异常清理尚未确认，将保留本地人工处理结果")
        return result

    def anomaly_page(self, offset):
        current = self.last_snapshot
        if not current:
            return
        request = uuid.uuid4().hex
        command = make_command("ANOMALYPAGE", request, offset=offset)
        reply = self.bridge.send_anomaly_page(command)
        result = self._observe_snapshot(parse_snapshot(reply)) if isinstance(reply, str) else self.snapshot(stopping=True)
        if result["session"] != current["session"] or result["ack"] != request:
            raise ValidationError("异常订单分页回执未匹配本次请求")
        return result

    def _observe_stop_result(self, result):
        for attempt in range(3):
            # The stop handshake already proved this exact advancing frame.
            # Retrying persistence of it must not require a second game receipt.
            self.freshness = Freshness()
            try:
                return self._observe_snapshot(copy.deepcopy(result))
            except (sqlite3.Error, OSError, ValidationError):
                if attempt == 2:
                    raise
                time.sleep(0.1)

    def _stop_parse_needs_settlement(self, text):
        raw = json.loads(text)
        return bool(self.ledger is not None and self.ledger.state["pending"] is not None
                    or any(raw.get(key) for key in ("anomalies", "receipts", "reconciledSell", "pendingTx", "owned")))

    def stop_automation(self, request_id=None, expected_session="") -> dict:
        request_id = request_id or uuid.uuid4().hex
        # The bridge validates the same process/window and advancing memory
        # frames. Stopping its current addon session must survive a /reload,
        # stale business freshness or a failed disk write.
        baseline = parse_stop_snapshot(self.bridge.stop_snapshot(), identity_only=True)
        complete_stop = baseline.get("telemetry", {}).get("stopVersion") == 1
        operation = "STOP" if complete_stop else "PAUSE"
        command = make_command(operation, request_id)
        self.bridge.send_stop(command)
        result_text = self._wait_stop_drain(self.bridge.stop_snapshot(), baseline)
        result = parse_stop_snapshot(result_text)
        if (result["session"] != baseline["session"] or result["ack"] != request_id
                or result["seq"] <= baseline["seq"]
                or complete_stop and result["telemetry"]["stopVersion"] != 1
                or result["running"] or result["pending"] or result["actionId"]
                or result["transaction"] or result.get("pendingTx") or result.get("unknown")
                or result["phase"] != "idle" or result["error"] or result.get("marketBusy") or result.get("mailBusy")):
            raise ValidationError("尚未收到同一会话的完整停止回执，游戏侧停止尚未确认")
        if not complete_stop:
            raise ValidationError("旧版暂停已确认，但插件未加载完整停止协议，无法保证游戏侧全部停止；请更新并 /reload")
        try:
            result = parse_snapshot(result_text)
        except ValidationError:
            if self._stop_parse_needs_settlement(result_text):
                result["localSettlementFailed"] = True
            result["stopAuditError"] = "游戏侧停止已收到；本机完整快照未能校验，原交易记录保留"
            return result
        try:
            result = self._observe_stop_result(result)
        except Exception:
            if "items" in result:
                self.last_snapshot = result
            result["localSettlementFailed"] = True
            result["stopAuditError"] = "游戏侧停止已收到；本机交易结算未可靠保存，保留原记录并禁止新交易"
            return result
        try:
            self.on_event("command_sent", {"operation": "STOP", "request": request_id})
            self.on_event("command_confirmed", {"operation": "STOP", "request": request_id})
        except Exception:
            result["stopAuditError"] = "游戏侧停止已确认；本机停止记录写入失败，请核对原交易日志"
        return result

    def hold_automation(self, request_id, run_id, expected_session="", start_request="") -> dict:
        baseline = parse_hold_snapshot(self.bridge.stop_snapshot(), identity_only=True)
        if baseline["telemetry"]["pauseResumeVersion"] != 1:
            raise ValidationError("游戏插件不支持保留本轮暂停，请更新插件并 /reload；尚未确认暂停")
        if not run_id and start_request and baseline["runStartRequest"] == start_request:
            run_id = baseline["runId"]
        universal = baseline["telemetry"]["universalPauseVersion"] == 1
        if not universal and (not run_id or baseline["runId"] != run_id):
            raise ValidationError("暂停轮次不匹配，未影响其他轮次；尚未确认暂停")
        operation = "HOLDALL" if universal else "HOLD"
        self.bridge.send_stop(make_command(operation, request_id, run_id=run_id))
        result_text = self._wait_stop_drain(self.bridge.stop_snapshot(), baseline)
        result = parse_hold_snapshot(result_text)
        stable_identity = (baseline.get("runIdentityValid", True) and result.get("runIdentityValid", True)
                           and result["runId"] == baseline["runId"]
                           and result["runStartRequest"] == baseline["runStartRequest"]
                           and result["runActive"] == result["runPaused"])
        if (result["session"] != baseline["session"] or result["ack"] != request_id
                or result["seq"] <= baseline["seq"]
                or result["telemetry"]["pauseResumeVersion"] != 1
                or universal and result["telemetry"]["universalPauseVersion"] != 1
                or universal and not result["automationStopped"]
                or not universal and (not stable_identity or not result["runPaused"] or not result["runActive"])
                or result["running"] or result["pending"] or result["actionId"] or result["transaction"]
                or result["pendingTx"] or result["unknown"] or result["phase"] not in {"idle", "paused"} or result["error"] or result.get("marketBusy") or result.get("mailBusy")):
            raise ValidationError("尚未收到同一会话、同一本轮的完整暂停回执，禁止继续")
        result["pauseIdentityValid"] = bool(stable_identity)
        result["pauseRunMatched"] = bool(stable_identity and run_id and result["runId"] == run_id and result["runActive"])
        bind_start = bool(self.ledger is not None and start_request and result["pauseRunMatched"]
                          and result["runStartRequest"] == start_request)
        if bind_start:
            result["startCountersPending"] = True
        try:
            complete = parse_snapshot(result_text)
        except ValidationError:
            if self._stop_parse_needs_settlement(result_text):
                result["localSettlementFailed"] = True
            result["stopAuditError"] = "游戏侧暂停已收到；本机完整快照未能校验，原交易记录保留"
            return result
        try:
            complete = self._observe_stop_result(complete)
            if bind_start:
                self.ledger.accept_start(complete, start_request, paused=True)
                result.pop("startCountersPending")
        except Exception:
            if "complete" in locals():
                self.last_snapshot = complete
            result["localSettlementFailed"] = True
            result["stopAuditError"] = "游戏侧暂停已收到；本机交易结算未可靠保存，保留原记录并禁止新交易"
            return result
        try:
            self.on_event("command_confirmed", {"operation": operation, "request": request_id})
        except Exception:
            result["stopAuditError"] = "游戏侧暂停已确认；本机停止日志写入失败，请核对原交易日志"
        return result

    def release_orphan_sell(self, current: dict) -> dict:
        """Close a historical local sell intent only between actions on fresh quiet state."""
        if self.ledger is None or self._action_in_flight or self.waiting_for_action:
            return current
        pending = copy.deepcopy(self.ledger.state["pending"])
        if not pending or pending["pending"] != "sell":
            return current
        if current.get("telemetry", {}).get("sellContinueVersion") != 1:
            raise ValidationError("旧版和平不支持未确认上架自动继续，请更新插件并 /reload；记录与计数保留")

        def quiet(value):
            return (value.get("telemetry", {}).get("sellContinueVersion") == 1
                    and not value["transaction"] and not value.get("pendingTx") and not value.get("unknown")
                    and not value["pending"] and not value["actionId"] and value["phase"] == "idle" and not value["error"]
                   )

        if not quiet(current):
            return current
        fresh = self.snapshot()
        if fresh["session"] != current["session"]:
            raise ValidationError("上架记录恢复期间会话已改变，原记录保留")
        if self.ledger.state["pending"] is None:
            return fresh
        if self.ledger.state["pending"] != pending:
            raise ValidationError("上架记录恢复期间动作身份已改变，原记录保留")
        if not quiet(fresh) or self._action_in_flight:
            return fresh
        self.on_event("sell_unconfirmed", {"pending": copy.deepcopy(pending), "status": "unconfirmed",
            "reason": "local_intent_without_active_transaction", "observedSession": fresh["session"]})
        self._archive_pending(pending, fresh, "原上架活动已结束，实际变化未确认")
        if self.ledger.state["pending"] != pending or self._action_in_flight:
            raise ValidationError("上架记录归档期间身份已改变，原记录保留")
        self.ledger.clear_pending()
        return fresh

    def release_orphan_action(self, current: dict) -> dict:
        """Archive one local attempt after the addon has fenced it out of live state."""
        if current.get("telemetry", {}).get("autonomousRecoveryVersion") != 1:
            return self.release_orphan_sell(current)
        if self.ledger is None or self._action_in_flight or self.waiting_for_action:
            return current
        pending = copy.deepcopy(self.ledger.state["pending"])
        if not pending:
            return current

        def released(value):
            return (value.get("telemetry", {}).get("autonomousRecoveryVersion") == 1
                    and not value["transaction"] and not value.get("pendingTx") and not value.get("unknown")
                    and not value["error"] and value["phase"] in {"idle", "ready", "scanning", "interval"}
                    and (value["session"] != pending["session"] or value["actionId"] != pending["actionId"])
                   )

        if not released(current):
            return current
        fresh = self.snapshot()
        if fresh["session"] != current["session"]:
            raise ValidationError("失败动作归档期间会话已改变，原记录保留")
        if self.ledger.state["pending"] is None:
            return fresh
        if self.ledger.state["pending"] != pending:
            raise ValidationError("失败动作归档期间身份已改变，原记录保留")
        if not released(fresh) or self._action_in_flight:
            return fresh
        self.on_event("action_failed", {"pending": copy.deepcopy(pending), "status": "unconfirmed",
            "reason": "local_attempt_no_longer_active", "observedSession": fresh["session"], "confirmed": False})
        self._archive_pending(pending, fresh, "原活动交易已结束，实际变化未确认")
        if self.ledger.state["pending"] != pending or self._action_in_flight:
            raise ValidationError("失败动作归档期间身份已改变，原记录保留")
        self.ledger.clear_pending()
        return fresh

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
            if {key: value for key, value in pending.items() if key != "at"} != expected:
                raise ValidationError("未发送动作的本机记录身份已改变，保留记录并停止")
            self.on_event("action_unsubmitted", {"session": before["session"], "actionId": before["actionId"]})
            self.ledger.clear_pending()
            self._awaiting_action = None

    @staticmethod
    def _withdrawn(snapshot, expected):
        return bool(expected and snapshot["session"] == expected["session"] and snapshot["running"]
                    and not snapshot["error"] and snapshot["phase"] != "error"
                    and not snapshot.get("unknown") and not snapshot["transaction"] and not snapshot.get("pendingTx")
                    and snapshot["lastResult"] == {"actionId": expected["actionId"], "status": "not_sent"})

    def _check_arm_target(self, snapshot, expected):
        if expected is None:
            raise ValidationError("ARM 缺少精确动作身份，未发送命令")
        check_automation_capabilities(snapshot)
        check_trade_capabilities(snapshot)
        if self._withdrawn(snapshot, expected):
            raise ActionWithdrawn(snapshot)
        if self._closed_before_action(snapshot, expected):
            raise AuctionHouseClosed(snapshot)
        self._check_action(snapshot, expected)

    def _arm_context(self, baseline, expected):
        self._check_arm_target(baseline, expected)
        challenge = baseline.get("telemetry", {}).get("challenge", "")
        if len(challenge) == 32 and all(c in "0123456789abcdef" for c in challenge):
            return baseline
        challenge = uuid.uuid4().hex
        # Passive reads must remain input-free. Only an explicit action performs
        # this non-financial handshake; CHALLENGE has no ordinary command ack.
        self.bridge.send_command(f"{PROTOCOL}|{uuid.uuid4().hex}|CHALLENGE|{challenge}")
        current = self.snapshot()
        if current["session"] != baseline["session"] or current.get("telemetry", {}).get("challenge") != challenge:
            raise SnapshotUnavailable("本次交易握手尚未获得当前会话的精确确认，未发送 ARM 或交易按键")
        self._check_arm_target(current, expected)
        self.on_event("action_challenge_confirmed", {})
        return current

    def _send_wire(self, wire, baseline, guard=None, *, guardian=False):
        kind = wire.split("|", 3)[2]
        if kind not in {"CONFIG", "RECOVER", "GUARDIANRESTORE"}:
            return self.bridge.send_command(wire)
        if baseline.get("telemetry", {}).get("ruleTransportVersion") != 1:
            raise ValidationError("游戏插件尚不支持完整规则分块传输，请更新插件并 /reload")
        packets = iter(wire_chunks(wire, baseline["session"], baseline["configRevision"]))
        packet = next(packets)
        transfer = packet.split("|")[3]
        try:
            for following in packets:
                self._page_command(packet, baseline["session"], guard)
                packet = following
        except Exception:
            try:
                request = uuid.uuid4().hex
                self._page_command(f"WAA1|{request}|BULKABORT|{transfer}", baseline["session"], guard)
            except (BridgeError, ValidationError):
                pass
            raise
        if guard is not None:
            guard()
        return self.bridge.send_command(packet)

    def _page_command(self, wire, session, guard=None):
        if guard is not None:
            guard()
        reply = self.bridge.send_command(wire)
        request = wire.split("|", 3)[1]
        deadline = time.monotonic() + 5
        while True:
            if guard is not None:
                guard()
            current = self._observe_snapshot(parse_snapshot(reply)) if isinstance(reply, str) else self.snapshot()
            reply = None
            if current["session"] != session:
                raise ValidationError("完整状态传输期间游戏会话已改变，原记录保留")
            if current.get("error"):
                raise ValidationError("插件拒绝完整状态传输：" + current["error"])
            if current["ack"] == request:
                return current
            if time.monotonic() >= deadline:
                raise ValidationError("完整状态分块确认超时，未采用半份数据")
            self.bridge.delay(.15)

    def full_snapshot(self, guard=None):
        if self._reading_full_snapshot:
            raise ValidationError("完整状态分页尚在进行，不能重复开始")
        self._reading_full_snapshot = True
        try:
            return self._read_full_snapshot(guard)
        finally:
            self._reading_full_snapshot = False

    def _read_full_snapshot(self, guard):
        before = self.snapshot()
        if before.get("telemetry", {}).get("itemPageVersion") != 1:
            raise ValidationError("游戏插件尚不支持完整物品状态分页，请更新插件并 /reload")
        token = uuid.uuid4().hex
        complete, seen, offset, total = None, set(), 0, None
        try:
            current = self._page_command(f"WAA1|{token}|STATEBEGIN", before["session"], guard)
            while True:
                page = current.get("statePage")
                if (not page or page["token"] != token or page["offset"] != offset
                        or total is not None and page["total"] != total):
                    raise ValidationError("完整状态分页未匹配冻结版本，原检查点保留")
                total = page["total"]
                if complete is None:
                    complete = parse_snapshot(json.dumps(page["base"], ensure_ascii=True))
                    complete["items"] = []
                    if complete.get("guardian"):
                        complete["guardian"]["rows"] = []
                for row in page["items"]:
                    if row["id"] in seen:
                        raise ValidationError("完整状态分页物品重复")
                    seen.add(row["id"])
                    complete["items"].append(row)
                if complete.get("guardian") is not None:
                    meta = page.get("guardian")
                    if meta is None or any(meta.get(key) != value
                            for key, value in complete["guardian"].items() if key not in {"rows", "complete"}):
                        raise ValidationError("守护分页进度发生变化，原检查点保留")
                    complete["guardian"]["rows"].extend(meta["rows"])
                offset += len(page["items"])
                if offset == total:
                    break
                request = uuid.uuid4().hex
                current = self._page_command(f"WAA1|{request}|STATEPAGE|{token}|{offset}", before["session"], guard)
            complete["stateComplete"], complete["itemTotal"] = True, total
            complete.pop("statePage", None)
            if complete.get("guardian"):
                complete["guardian"]["complete"] = True
            if self.ledger is not None:
                self.ledger.observe(complete)
            return complete
        finally:
            try:
                request = uuid.uuid4().hex
                self._page_command(f"WAA1|{request}|STATEEND|{token}", before["session"], guard)
            except (BridgeError, ValidationError):
                # A stop never authorizes extra input; the immutable lease then expires.
                pass

    def command(self, operation: str, config: Config | None = None, action_id: str = "", auction_id: int | None = None,
                expected_action: dict | None = None, require_config_ack: bool = False,
                request_id: str | None = None, run_id: str = "", guard=None, resume_paused=False) -> dict:
        # Baseline binds the command to a session before any command is sent.
        request_id = request_id or uuid.uuid4().hex
        self.last_command = {"operation": operation, "request": request_id, "submitted": False}
        baseline = self.snapshot()
        if operation in {"CONFIG", "START", "RESUME", "SCAN", "ARM", "CANCELNEW", "RECHECK", "RESET"}:
            check_automation_capabilities(baseline)
        if operation in {"START", "RESUME"}:
            if any(baseline.get("telemetry", {}).get(key) != 1 for key in ("pauseResumeVersion", "universalPauseVersion")):
                raise ValidationError("游戏插件不支持全阶段暂停/继续，请更新插件并 /reload 后再开始")
            baseline = self.release_orphan_action(baseline)
        if operation == "RESUME" and baseline.get("runPaused") and not resume_paused:
            raise ValidationError("本轮已暂停，必须明确点击继续，禁止自动恢复")
        if operation == "SCAN" and baseline.get("runPaused"):
            raise ValidationError("本轮暂停中，请明确点击继续后查价")
        if operation in {"CONFIG", "START", "RESUME"} and not baseline["ah"]:
            raise AuctionHouseClosed(baseline)
        if operation in {"CONFIG", "START", "SCAN", "ARM", "CANCELNEW", "RECHECK", "RESET", "RESUME"} and baseline.get("telemetry", {}).get("rulesVersion") not in {4, 5}:
            raise ValidationError("游戏插件尚未加载新版规则，请先更新插件并 /reload 后重新连接")
        if operation in {"CONFIG", "START", "RESUME"} and config is not None:
            check_config_capabilities(baseline, config)
        if operation == "CONFIG" and (baseline["running"] or baseline["transaction"] or baseline.get("pendingTx")
                or baseline.get("execution", {}).get("draining")):
            raise ValidationError("运行或交易收尾期间不能修改策略，请等待完全暂停或结束")
        if operation == "RESUME":
            if (baseline.get("runId") != run_id or not baseline.get("runActive")
                    or baseline.get("unknown") or baseline["transaction"] or not baseline["ah"]):
                raise ValidationError("本轮身份或未决交易尚不允许恢复，未发送恢复命令")
            if self.ledger is not None:
                self.ledger.check_run(self.full_snapshot(guard) if baseline.get("stateComplete") is False else baseline)
        if operation in {"START", "RESUME"}:
            check_trade_capabilities(baseline)
        if operation == "ARM":
            baseline = self._arm_context(baseline, expected_action)
        if self.ledger is not None:
            if operation == "START":
                self.ledger.check_start(baseline)
            elif operation == "CANCELNEW":
                self.ledger.check_run(baseline)
        if operation == "RESET" and baseline["running"]:
            raise ValidationError("重置计数只允许在插件暂停时执行")
        if operation == "RECHECK":
            self._check_recheck(baseline)
        context = baseline.get("telemetry", {}) if operation == "ARM" else {}
        command = make_command(operation, request_id, config, action_id, auction_id,
                               baseline["session"] if context else "", context.get("challenge", ""), run_id)
        self.on_event("command_sent", {"operation": operation, "request": request_id})
        if guard is not None:
            guard()
        self.last_command["submitted"] = True
        try:
            command_reply = self._send_wire(command, baseline, guard)
        except BridgeError as exc:
            delivery = getattr(self.bridge, "last_command_submission", None)
            if (isinstance(exc, (InputBusy, SnapshotUnavailable)) or
                    isinstance(delivery, dict) and delivery.get("text") == command and delivery.get("submitted") is False):
                self.last_command["submitted"] = False
            raise
        deadline = time.monotonic() + 5
        while True:
            if isinstance(command_reply, str):
                result = parse_snapshot(command_reply)
                command_reply = None
                if result["ack"] != request_id:
                    raise ValidationError("命令直接回执未匹配本次请求，已停止且不会自动重发")
                result = self._observe_snapshot(result)
            else:
                result = self.snapshot()
            if operation == "ARM" and self._withdrawn(result, expected_action):
                raise ActionWithdrawn(result)
            if operation == "ARM" and self._closed_before_action(result, expected_action):
                raise AuctionHouseClosed(result)
            if result["ack"] == request_id:
                if operation == "CANCELNEW":
                    reason = result["cancelNewError"] or result["error"]
                    if reason or result["phase"] == "error":
                        raise ValidationError(f"定向撤单请求未获接受，{reason or '插件处于错误状态'}")
                if operation == "START":
                    if (result["session"] != baseline["session"]
                            or (baseline.get("runStartRequest") != request_id
                                and result.get("runId") == baseline.get("runId"))):
                        raise ValidationError("开始回执的游戏会话或新轮身份不匹配，未允许交易")
                    if self.ledger is not None:
                        self.ledger.accept_start(result, request_id)
                if operation == "RESUME" and (result["session"] != baseline["session"]
                        or result.get("runId") != run_id or result.get("runPaused") or not result["running"]):
                    raise ValidationError("继续回执未匹配原本轮，禁止恢复交易")
                if operation == "RESUME" and not result["error"]:
                    # Reading subsequent pages may replace the last acknowledgement.
                    self.last_command["confirmed"] = True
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
                if operation in {"CONFIG", "START", "RESUME"} and not result.get("stateComplete", True):
                    return self.full_snapshot(guard)
                return result
            if result["phase"] == "error" or result["error"]:
                raise ValidationError("插件未确认命令：" + result["error"])
            if time.monotonic() >= deadline:
                raise ValidationError("命令确认超时，结果不明确；已停止且不会自动重发")
            self.bridge.delay(0.15)

    def market_command(self, operation, *, request_id=None, scan_id="", page=0, expected_session=""):
        if operation not in {"MARKETSTART", "MARKETPAGE", "MARKETEND"}:
            raise ValidationError("全市场命令无效")
        request_id = request_id or uuid.uuid4().hex
        def token(value):
            return isinstance(value, str) and 1 <= len(value) <= 64 and value.isascii() and all(c.isalnum() or c in "_-" for c in value)
        if not token(request_id) or operation != "MARKETSTART" and not token(scan_id):
            raise ValidationError("全市场命令标记无效")
        before = self.market_snapshot()
        if expected_session and before["session"] != expected_session:
            raise MarketSessionChanged("插件会话已更新，已丢弃本次未完成行情")
        check_automation_capabilities(before)
        if before.get("telemetry", {}).get("marketVersion") != 1 or before.get("auctionMarket") is None:
            raise ValidationError("请先更新和平插件并 /reload 后使用全市场行情")
        if operation != "MARKETEND" and before.get("runPaused"):
            raise ValidationError("本轮已暂停，未发送行情查询")
        if operation == "MARKETSTART":
            if not before["ah"]:
                raise AuctionHouseClosed(before)
            text = f"WAA1|{request_id}|MARKETSTART"
        else:
            text = f"WAA1|{request_id}|{operation}|{scan_id}"
            if operation == "MARKETPAGE":
                text += "|" + str(integer(page, "行情分页", 1, 100_000))
        self.bridge.send_command(text)
        deadline = time.monotonic() + 5
        while True:
            current = self.market_snapshot()
            if current["session"] != before["session"]:
                raise MarketSessionChanged("行情回执会话改变，已丢弃本次未完成行情")
            if current["ack"] == request_id:
                if current.get("auctionMarket") is None:
                    raise ValidationError(current.get("marketError", "行情回执数据无效"))
                return current
            if time.monotonic() >= deadline:
                raise ValidationError("行情命令未收到确切回执，本次不写入历史")
            self.bridge.delay(0.05)

    def recover_pending(self, *, guard=None) -> dict:
        """One explicit recovery, with durable identity and no financial action input."""
        check = guard or (lambda: None)
        if self.ledger is None or self._action_in_flight:
            raise ValidationError("当前无法安全恢复交易记录")
        check()
        current = self.snapshot()
        check_automation_capabilities(current)
        if current.get("telemetry", {}).get("manualRecoveryVersion") != 1:
            raise ValidationError("当前和平不支持跳过异常，请更新插件并 /reload；原记录和计数保留")
        if not current["ah"]:
            raise AuctionHouseClosed(current)
        saved = self.ledger.state.get("recovery")
        if saved and current.get("runActive") and recovery_receipt_matches(current, saved):
            check()
            self.ledger.accept_recovery(current, saved)
            return current
        current = self.command("PAUSE", guard=check)
        deadline = time.monotonic() + 5
        while (current["running"] or current["pending"] or current["actionId"] or current["phase"] not in {"idle", "error"}):
            check()
            if time.monotonic() >= deadline:
                raise ValidationError("游戏仍在处理当前动作，尚不能跳过；原记录保留，请稍后重试")
            self.bridge.delay(0.15)
            current = self.snapshot()
        check()
        if (not current["ah"]):
            raise ValidationError("请打开拍卖行并结束手动操作后恢复")
        if bool(current["transaction"]) != bool(current.get("pendingTx")):
            raise ValidationError("游戏未决交易缺少完整身份，原记录保留")
        pending = copy.deepcopy(self.ledger.state["pending"])
        game, local = recovery_target(current.get("pendingTx")), recovery_target(pending, local=True)
        if current.get("stateComplete") is False:
            current = self.full_snapshot(check)
        keys = {str(item["id"]) for item in current["items"]}
        counters = self.ledger.counter_state(current, recovering=True)
        request = {"request": uuid.uuid4().hex, "session": current["session"], "runId": current["runId"],
                   "game": game, "local": local, "spent": counters["spent"],
                   "buyCount": counters["buyCount"],
                   "bought": {key: count for key, count in counters["bought"].items() if key in keys}}
        command = make_recovery_command(request)
        check()
        self.on_event("manual_recovery_requested", {"recovery": request, "pending": pending})
        self.ledger.save_recovery(request)
        # Neither a modal confirmation nor a stale local draft authorizes a changed target.
        latest = self.snapshot()
        if (latest["session"] != current["session"] or latest["runId"] != current["runId"]
                or recovery_target(latest.get("pendingTx")) != game or latest["running"]
                or latest["pending"] or latest["actionId"] or not latest["ah"]
                or latest["phase"] not in {"idle", "error"} or self.ledger.state["pending"] != pending
                or latest.get("telemetry", {}).get("manualRecoveryVersion") != 1):
            raise ValidationError("恢复前交易或会话已改变，未清除其他操作；请检查连接及插件状态，原记录保留")
        check()
        self.last_command = {"operation": "RECOVER", "request": request["request"], "submitted": True}
        self._send_wire(command, latest, check)
        deadline = time.monotonic() + 5
        while True:
            result = self.snapshot()
            check()
            if recovery_receipt_matches(result, request):
                if self.ledger.state["pending"] is not None:
                    raise ValidationError("恢复回执与本机动作不匹配，原记录保留")
                self.ledger.accept_recovery(result, request)
                self.on_event("manual_recovery_confirmed", {"record": result["recovery"]})
                return result
            if result["error"] or result["phase"] == "error":
                raise ValidationError("跳过异常未获确认：" + result["error"])
            if time.monotonic() >= deadline:
                raise ValidationError("恢复确认超时；请求已保留，再次点击可核对回执，不会重发旧交易")
            self.bridge.delay(0.15)

    def _check_recheck(self, snapshot: dict):
        if self.ledger is None:
            raise ValidationError("缺少本机交易记录，禁止复核")
        self._check_paused_recheck(snapshot)
        pending = self.ledger.state["pending"]
        if snapshot["transaction"]:
            transaction = snapshot["pendingTx"]
            if not sell_record_matches(pending, transaction) or not transaction.get("sourceSession") or not transaction.get("baselineComplete"):
                raise ValidationError("未决发布交易与本机来源会话或完整交易内容不一致，未发送复核命令")
        elif (snapshot.get("unknown") or not snapshot["reconciledSell"]
              or (pending is not None and not sell_record_matches(pending, snapshot["reconciledSell"]))):
            raise ValidationError("没有匹配的未决发布交易或已确认回执，未发送复核命令")

    @staticmethod
    def _check_paused_recheck(snapshot):
        if not snapshot["ah"]:
            raise ValidationError("拍卖行未打开，无法核验未完成操作")
        if snapshot["running"]:
            raise ValidationError("插件仍在运行，暂停尚未确认，未核验交易")
        if snapshot["pending"] or snapshot["actionId"]:
            raise ValidationError("插件仍有待执行动作，暂停尚未撤销该动作，保留未结算记录")
        if snapshot["phase"] not in {"idle", "error"}:
            raise ValidationError("插件仍在等待或查询，尚未进入可核验状态，保留未结算记录")

    def recheck_pending(self) -> dict:
        if self.ledger is None:
            raise ValidationError("缺少本机交易记录，禁止核验")
        previous = copy.deepcopy(self.ledger.state["pending"])
        current = self.snapshot()
        if sell_unconfirmed(current, previous):
            return {**current, "recheckOutcome": "sell_unconfirmed", "recheckMessage": "上架已记录为未确认，计数保留；没有认定发布成功。"}
        if not current["ah"]:
            raise ValidationError("拍卖行未打开，无法核验未完成操作")
        pending = self.ledger.state["pending"]
        if pending is not None and pending != previous:
            raise ValidationError("核验期间本机操作身份已改变，保留未结算记录")
        if pending is not None and pending["pending"] == "sell":
            current = self.snapshot()
            if self.ledger.state["pending"] is None:
                unconfirmed = sell_unconfirmed(current, pending)
                return {**current, "recheckOutcome": "sell_unconfirmed" if unconfirmed else "receipt_confirmed",
                    "recheckMessage": "上架已记录为未确认，计数保留；没有认定发布成功。" if unconfirmed else "已按匹配回执核验原操作；交易计数保留"}
            if self.ledger.state["pending"] != pending:
                raise ValidationError("核验期间本机操作身份已改变，保留未结算记录")
            if current.get("telemetry", {}).get("sellContinueVersion") != 1:
                raise ValidationError("旧版和平仍保留未确认上架，请更新插件并 /reload；不再人工复核上架")
            raise ValidationError("上架由新版和平自动记录未确认结果并继续；此按钮只核验其他操作，未重复上架")
        quote_only = pending is not None and pending["pending"] == "buy"
        if quote_only or current["running"] or current["pending"] or current["phase"] not in {"idle", "error"}:
            current = self.command("PAUSE")
            # The command acknowledgement must be followed by a fresh quiet frame.
            current = self.snapshot()
        self._check_paused_recheck(current)
        pending = self.ledger.state["pending"]
        if pending is not None and pending != previous:
            raise ValidationError("核验期间本机操作身份已改变，保留未结算记录")
        if quote_only and pending is not None:
            if (current["transaction"] or current.get("pendingTx") or current.get("unknown")
                    or current["phase"] != "idle" or current["error"]):
                raise ValidationError("报价暂停后仍有未明确交易或异常，保留未结算记录和交易计数")
            # A buy intent only requests a quote. Spending requires a distinct
            # confirm action and a new ledger preparation after this one settles.
            self._discard_unsubmitted(previous)
            return {**current, "recheckOutcome": "quote_closed", "recheckMessage": "已结束未完成报价；未确认买入，交易计数保留"}
        if pending is not None:
            kind = {"buy": "买入报价", "confirm": "买入确认", "cancel": "撤单"}[pending["pending"]]
            raise ValidationError(f"未完成操作为{kind}，尚无匹配的明确回执；挂单复核不适用于此操作，记录及计数保留")
        if current["transaction"] or current.get("pendingTx") or current.get("unknown"):
            raise ValidationError("游戏仍有未明确交易，且缺少匹配的本机操作记录；保留交易状态，无法确认完成")
        return {**current, "recheckOutcome": "receipt_confirmed" if previous is not None else "no_pending",
                "recheckMessage": "已按匹配回执核验原操作；交易计数保留" if previous is not None else "当前没有未完成操作；交易计数保留"}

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
        if self._action_in_flight:
            raise ValidationError("已有动作正在处理，未重复提交")
        self._action_in_flight = True
        try:
            if self.waiting_for_action:
                return self.wait_action_consumption()
            return self._step(expected_action_id, expected_action)
        finally:
            self._action_in_flight = False

    @property
    def waiting_for_action(self):
        return bool(self._awaiting_action is not None and self.ledger is not None and self.ledger.state["pending"] is not None)

    def wait_action_consumption(self, current=None):
        """Observe the queued key once; consumption is not a successful trade."""
        waiting = self._awaiting_action
        if waiting is None:
            return current if current is not None else self.snapshot()
        expected = waiting["expected"]
        for _ in range(256):
            current = self.snapshot() if current is None else current
            if current["session"] != expected["session"] or current.get("runId") != expected["runId"]:
                raise ValidationError("动作消费期间会话或本轮身份改变，原意图保留")
            if current["lastResult"] == {"actionId": expected["actionId"], "status": "target_sold"}:
                raise ValidationError("目标新挂单已售出，撤回未完成；已停止且不会重新挂单")
            pending = self.ledger.state["pending"]
            if pending is None:
                self._awaiting_action = None
                return current
            if any(pending[key] != expected[key] for key in ("session", "actionId", "pending", "intent")):
                raise ValidationError("等待消费的本地动作身份改变，原意图保留")
            if current["transaction"] or current.get("pendingTx"):
                transaction = current.get("pendingTx") or {}
                if transaction and (transaction["sourceSession"] != expected["session"] or transaction["actionId"] != expected["actionId"]):
                    raise ValidationError("动作消费后的交易身份改变，原意图保留")
                self._awaiting_action = None
                return current
            same_ready = current["phase"] == "ready" and current["actionId"] == expected["actionId"]
            if same_ready:
                self._check_action(current, expected)
            elif not waiting["fenceAttempted"]:
                self._awaiting_action = None
                return current
            if waiting["fenceAttempted"]:
                return self._settle_action_consumption(waiting)
            if time.monotonic() >= max(waiting["until"], waiting["retryAt"]):
                waiting["fenceAttempted"] = True
                waiting["fenceAttempts"] += 1
                def exact_target():
                    self._check_action(self.last_snapshot, expected)
                try:
                    current = self.command("SCAN", guard=exact_target)
                except (BridgeError, ValidationError):
                    latest = self.last_snapshot
                    if (latest and latest["session"] == expected["session"] and latest.get("runId") == expected["runId"]
                            and (latest["transaction"] or latest.get("pendingTx") or self.ledger.state["pending"] is None)):
                        current = latest
                        continue
                    delivery = self.last_command or {}
                    if delivery.get("operation") == "SCAN" and delivery.get("submitted") is False:
                        waiting["fenceAttempted"] = False
                        waiting["retryAt"] = time.monotonic() + min(2 ** (waiting["fenceAttempts"] - 1), 4)
                        if waiting["fenceAttempts"] < 3:
                            raise
                    return self._settle_action_consumption(waiting)
                if self.ledger.state["pending"] is not None and not (current["transaction"] or current.get("pendingTx")):
                    return self._settle_action_consumption(waiting)
                continue
            self.bridge.delay(0.1)
            current = None
        raise ActionConsumptionFailed("动作消费观察已达到读取上限，保留原意图并转停止收尾")

    def _settle_action_consumption(self, waiting):
        expected = waiting["expected"]
        if expected["pending"] != "buy" and self.abnormal_orders is None:
            raise ActionConsumptionFailed("原动作撤销缺少 not_sent 证明或异常存储，保留原意图并转停止收尾")
        pending = copy.deepcopy(self.ledger.state["pending"])
        held = False
        try:
            proof = self.hold_automation(uuid.uuid4().hex, expected["runId"], expected["session"])
            if (proof.get("localSettlementFailed") or not proof.get("pauseRunMatched")
                    or proof["session"] != expected["session"] or proof["runId"] != expected["runId"]
                    or proof.get("runStartRequest") != expected["runStartRequest"]):
                raise ValidationError("消费收尾未确认原会话和原轮次暂停")
            if self.ledger.state["pending"] is not None and self.ledger.state["pending"] != pending:
                raise ValidationError("消费收尾期间本地意图身份改变")
            if expected["pending"] != "buy" and self.ledger.state["pending"] is not None:
                self._archive_pending(pending, self.last_snapshot, "动作键消费或撤销未确认，安全暂停后归档")
            if self.ledger.state["pending"] is not None:
                self.ledger.clear_pending()
            self._awaiting_action = None
            held = True
            def continue_original():
                current = self.last_snapshot
                if (current["session"] != expected["session"] or current.get("runId") != expected["runId"]
                        or current.get("runStartRequest") != expected["runStartRequest"]):
                    raise InputStopped("消费收尾后原会话或本轮已改变，不再恢复")
                if self.action_ready is not None and not self.action_ready(current):
                    raise InputStopped("消费收尾后运行意图或配置已改变，不再恢复")
            request = uuid.uuid4().hex
            for attempt in range(3):
                continue_original()
                try:
                    return self.command("RESUME", request_id=request, run_id=expected["runId"],
                                        guard=continue_original, resume_paused=True)
                except InputStopped:
                    raise
                except (BridgeError, ValidationError):
                    if (self.last_command or {}).get("submitted") is not False:
                        for _ in range(3):
                            self.bridge.delay(0.1)
                            current = self.snapshot()
                            continue_original()
                            if (current["ack"] == request and current["running"] and current.get("runActive")
                                    and not current.get("runPaused") and not current["transaction"] and not current.get("unknown")):
                                return current
                        raise
                    if attempt == 2:
                        raise
                    self.bridge.delay(min(2 ** attempt, 2))
        except InputStopped:
            raise
        except (BridgeError, ValidationError, OSError, sqlite3.Error) as exc:
            failure = ActionConsumptionFailed("动作消费收尾或异常保存未可靠确认，保留原记录并转停止收尾")
            failure.held = held
            raise failure from exc

    def _step(self, expected_action_id: str | None = None, expected_action: dict | None = None) -> dict:
        before = self.snapshot()
        # A one-shot cancellation has no polling driver to resume it. Wait only
        # before arming, and keep the original auction and action bound.
        if expected_action and expected_action["intent"].get("cancelNew"):
            deadline = time.monotonic() + 15
            while before["phase"] == "waiting_api":
                if (before["session"] != expected_action["session"] or not before["running"] or not before["ah"]
                        or before["actionId"] != expected_action_id or before["lastPost"] != expected_action["lastPost"]):
                    raise ValidationError("等待接口期间撤单目标或运行状态改变，未发送撤单")
                if time.monotonic() >= deadline:
                    raise ValidationError("等待撤单接口就绪超时，未发送撤单")
                self.bridge.delay(0.2)
                before = self.snapshot()
        check_automation_capabilities(before)
        check_trade_capabilities(before)
        if before["phase"] == "waiting_api":
            return before
        if self.ledger is not None and self._closed_before_action(before, expected_action):
            self.ledger.check_run(before)
            return before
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
        action_attempted = False

        def submit_action():
            nonlocal action_attempted
            # Once inside the bridge, an ordinary failure can mean partial input.
            action_attempted = True
            self._awaiting_action = {"expected": {key: copy.deepcopy(before[key]) for key in
                ("session", "runId", "runStartRequest", "actionId", "pending", "intent", "lastPost")},
                "until": time.monotonic() + action_wait_timeout(before), "fenceAttempted": False,
                "fenceAttempts": 0, "retryAt": 0.0}
            self.bridge.action()

        try:
            if self.on_prepare is not None:
                self.on_prepare(before)
            armed = self.command("ARM", action_id=before["actionId"], expected_action=before)
            if not (armed["actionId"] == before["actionId"] and armed["pending"] == before["pending"]
                    and armed["intent"] == before["intent"] and armed["ah"] and armed["running"]
                    and armed["phase"] == "ready" and self.ledger.state["pending"] is not None):
                raise ValidationError("ARM 后动作发生变化，未按交易键")
            if self.action_gate is not None:
                if not self.action_gate(before, submit_action):
                    if not action_attempted:
                        self._discard_unsubmitted(before)
                    self.on_event("action_deferred", {"actionId": before["actionId"], "pending": before["pending"]})
                    return self.snapshot()
            else:
                submit_action()
        except Exception as exc:
            # ARM, accounting and gate failures precede the trading key. Discard
            # only this invocation's intent; unknown or submitted trades stay held.
            last = self.last_snapshot
            if ((not action_attempted or isinstance(exc, (InputBusy, SnapshotUnavailable)))
                    and not (last and (last.get("transaction") or last.get("pendingTx") or last.get("unknown")))):
                self._discard_unsubmitted(before)
            if not action_attempted and isinstance(exc, (AuctionHouseClosed, ActionWithdrawn)):
                self.on_event("action_not_sent", {"actionId": before["actionId"],
                    "reason": "auction_house_closed" if isinstance(exc, AuctionHouseClosed) else "action_withdrawn"})
                return exc.snapshot
            raise
        self.on_event("action_key_sent", {"pending": before["pending"], "actionId": before["actionId"], "seq": before["seq"]})
        # A sent key is not evidence that a transaction succeeded.
        return self.wait_action_consumption()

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
        if not before["ah"] or not before["running"] or before["phase"] not in {"idle", "interval"}:
            raise ValidationError("撤回新挂单需要拍卖行打开、插件运行且处于 idle；请先停用自动卖出并等待查价结束")

        def check_target(snapshot):
            if (not snapshot["ah"] or not snapshot["running"] or snapshot["runPaused"]
                    or any(snapshot[key] != before[key] for key in ("session", "runId", "runStartRequest", "runActive"))):
                raise ValidationError("核验撤单期间拍卖行、会话或运行轮次已改变，未发送撤单")
            if snapshot["lastPost"] != post:
                raise ValidationError("本次新挂单白名单已失效或改变，未发送撤单")

        current = self.command("CANCELNEW", auction_id=auction_id, guard=lambda: check_target(self.last_snapshot))
        request = current["ack"]
        deadline = time.monotonic() + 20
        while True:
            # The command can be acknowledged before the owned-auction query finishes.
            if current["ack"] != request:
                raise ValidationError("撤单核验请求已被其他命令替换，未发送撤单")
            reason = current["cancelNewError"] or current["error"]
            if reason or current["phase"] == "error":
                raise ValidationError(f"撤单核验失败，{reason or '插件处于错误状态'}")
            check_target(current)
            if current["phase"] == "ready":
                break
            if current["phase"] in {"idle", "interval"} and not current["pending"]:
                raise ValidationError("核验已结束，未获得可安全撤回的新挂单，未发送撤单")
            if time.monotonic() >= deadline:
                raise ValidationError("等待新挂单撤回候选超时，没有按交易键")
            self.bridge.delay(0.2)
            current = self.snapshot()
        intent = current["intent"]
        if not (current["pending"] == "cancel" and intent["itemId"] == target["itemId"]
                and 0 < intent["qty"] <= target["quantity"] and intent["price"] == target["unitPrice"]
                and intent.get("auctionId") == auction_id and intent.get("cancelNew") is True
                and intent.get("postActionId") == post["actionId"]):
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
