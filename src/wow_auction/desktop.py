"""Desktop entry points and the single worker that coordinates game operations."""
from __future__ import annotations

import argparse
import copy
import errno
import json
import math
import os
from pathlib import Path
import queue
import random
import sqlite3
import sys
import threading
import time
import uuid

from wow_auction import APP_VERSION
from wow_auction.auto_pickup import pickup_requested, return_to_auction, run_money_collection, run_pickup
from wow_auction.bridge.winbridge import (
    BridgeError, BridgeTimeout, ControllerLock, F12Listener, FocusError, InputBusy, InputStopped, ProcessChanged,
    SnapshotUnavailable, WindowsBridge, find_game_exe, resolve_game_exe,
)
from wow_auction.config import (
    AUCTION_DURATIONS, MAX_BUY_STAGES, MAX_COPPER, BuyStage, BuyStageProgress, Config, Rule,
    auction_duration, copper_text, load_config, money_to_copper, save_config,
)
from wow_auction.guardian_checkpoint import (
    GuardianError, GuardianStore, can_retry_restore, checkpoint, covers_rules, matches_process, matches_run,
    restore_command, resumed_run_matches, verify_guardian_scope, verify_held_progress, verify_restore_receipt,
    with_confirmed_counters,
)
from wow_auction.guardian_service import GameGuardian, restart_time_parts
from wow_auction.game_health import auction_visible, mailbox_in_use
from wow_auction.inventory import copy_inventory, parse_inventory, prepare_inventory_update
from wow_auction.mailbox_service import MailboxClient, MailboxError, parse_rules as parse_mailbox_rules
from wow_auction.market_service import MarketPending, MarketService, MarketSessionChanged
from wow_auction.merchant_service import (
    VialClient, VialError, parse_quantities as parse_vial_quantities, purchase_quote as vial_purchase_quote,
)
from wow_auction.paths import RESOURCE_ROOT, ROOT
from wow_auction.protocol import (
    ACTION_TIMEOUT, POLL_SECONDS, PROTOCOL, SELL_ACTION_TIMEOUT, SERIAL_CAPABILITIES, Freshness,
    _wait_scan_result, action_wait_timeout, check_automation_capabilities, check_config_capabilities,
    check_trade_capabilities, make_command, make_recovery_command, parse_anomalies,
    parse_hold_snapshot, parse_intent, parse_inventory_snapshot, parse_market_item, parse_market_snapshot,
    parse_recovery, parse_snapshot, parse_stop_snapshot, parse_transaction_record, validate_recovery_request,
)
from wow_auction.protocol_client import ActionConsumptionFailed, ActionWithdrawn, AuctionHouseClosed, ProtocolClient
from wow_auction.reentry_service import ReentryClient, ReentryError
from wow_auction.storage.abnormal_orders import AbnormalOrders, pending_order
from wow_auction.storage.accounting import AccountingError
from wow_auction.storage.auction_market import AuctionMarketStore
from wow_auction.storage.mailbox_profit import MailProfitStore, MailProfitError
from wow_auction.storage.run_ledger import Ledger
from wow_auction.trade_evidence import failed_attempt
from wow_auction.validation import ValidationError, integer


class RequestCancelled(InputStopped):
    """A queued request was superseded by a newer explicit stop generation."""


class Journal:
    def __init__(self, directory: Path, max_bytes: int = 4 * 1024 * 1024, backups: int = 3, rules=()):
        from wow_auction.storage.market_history import HistoryStore
        from wow_auction.storage.accounting import AccountingStore
        self.history = HistoryStore(directory, max_file_bytes=max_bytes)
        self.accounting = AccountingStore(directory, actual_only=True)
        try:
            self.mailbox_profit = MailProfitStore(directory / "mailbox-profit.sqlite3")
            self.mailbox_profit.import_accounting_purchases(directory)
        except BaseException:
            self.accounting.close()
            raise
        self.rules = tuple(rules)

    def event(self, kind: str, data: dict):
        if kind == "action_unsubmitted":
            self.mailbox_profit.reject_listing(data["session"], data["actionId"])
        elif kind == "action_failed" and data.get("status") == "not_sent":
            pending, record = data.get("pending") or {}, data.get("record") or {}
            if (pending.get("pending") == "sell" and record.get("kind") == "sell"
                    and record.get("status") == "not_sent"
                    and record.get("sourceSession") == pending.get("session")
                    and record.get("actionId") == pending.get("actionId")):
                self.mailbox_profit.reject_listing(pending["session"], pending["actionId"])
        self.history.event(kind, data)

    def prepare(self, snapshot, rules=()):
        self.accounting.prepare(snapshot, rules)
        self.mailbox_profit.prepare_listing(snapshot)

    def snapshot(self, snapshot: dict, rules=None):
        if rules is not None:
            self.rules = tuple(rules)
        last_result = snapshot.get("lastResult") or {}
        if last_result.get("status") == "not_sent":
            self.mailbox_profit.reject_listing(snapshot["session"], last_result["actionId"])
        self.accounting.observe(snapshot, self.rules)
        self.mailbox_profit.record_purchases(snapshot.get("receipts", []))
        mail = snapshot.get("mail")
        if isinstance(mail, dict) and snapshot.get("telemetry", {}).get("mailDepositVersion") == 1:
            self.mailbox_profit.reconcile_deposits(mail.get("depositReceipts", []))
        snapshot["ruleProgress"] = self.accounting.rule_progress(snapshot, self.rules)
        snapshot["accountingWarning"] = "；".join(filter(None, (self.accounting.warning(), self.mailbox_profit.warning())))
        try:
            snapshot["accountingRevision"] = self.accounting.view_revision()
        except Exception:
            snapshot.pop("accountingRevision", None)
            warning = "账单显示版本暂不可用；已有账本保留"
            snapshot["accountingWarning"] = "；".join(filter(None, (snapshot["accountingWarning"], warning)))
        self.history.addon_events(snapshot["session"], snapshot["events"])
        self.history.snapshot(snapshot)

    def close(self):
        self.accounting.close()


class Driver:
    """One worker serializes requests, snapshots, and action keys."""

    def __init__(self, config: Config, directory: Path, notices: queue.Queue, foreground_wait: float = 30, *, standby=False):
        self._install_standby = standby
        self.config, self.notices = config, notices
        self._init_config_updates()
        self.foreground_wait = foreground_wait
        self.stop = threading.Event()
        self.shutdown = threading.Event()
        self.close_succeeded = False
        self._close_needs_confirmation = False
        self.failed = threading.Event()
        self.interrupted = threading.Event()
        self.failure_message = ""
        self._emergency_reported = False
        self._reported_stop_generation = None
        self.jobs = queue.Queue(maxsize=16)
        self.jobs_lock = threading.Lock()
        self.mailbox_busy = False
        self.vial_busy = False
        self.reentry_busy = False
        self._reentry_request = None
        self._reentry_next = 0
        self._vial_request, self._vial_quantities, self._vial_preview = None, [], None
        self._vial_cancel = threading.Event()
        self._mailbox_request = None
        self._mailbox_rules = []
        self._mailbox_cancel = threading.Event()
        self.request_results = queue.Queue()
        self.active = False
        self.waiting_ah = False
        self._read_failures = 0
        self.recovering, self.recovery_reason = False, ""
        self._recovery_attempts = 0
        self._run_id = ""
        self._starting = None
        self._requested_start = None
        self._retained_run = None
        self._pickup_return = None
        self._progress_lock = threading.RLock()
        self._pending_stop_work = []
        self.next_jump = None
        self.active_generation: int | None = None
        self.journal = Journal(directory, rules=config.rules)
        self._guardian_path = directory / "guardian-state.json"
        self._guardian = None
        self._guardian_manual = None
        self.mailbox_profit = self.journal.mailbox_profit
        self._reset_auto_mail_money_timer(self.config)
        try:
            self.ledger = Ledger(directory / "journal.json")
            self._abnormal_orders = AbnormalOrders(directory / "abnormal-orders.sqlite3")
            pending = self.ledger.state["pending"]
            if pending:
                self._archive_local_intent(pending, "桌面异常退出，原活动交易结果待人工确认")
                self.ledger.clear_pending()
        except Exception:
            self.journal.close()
            raise
        self.accounting = self.journal.accounting
        self._draining, self._drain_stage = False, ""
        self._anomaly_cleanup_attempts = {}
        self.market_store = AuctionMarketStore(directory / "auction-market.sqlite3")
        self.market_service = MarketService(self.market_store)
        self.bridge = None
        self.client = None
        self._next_inventory_poll, self._inventory_failures = 0.0, 0
        self._inventory_cached_token, self._inventory_payload = None, None
        self._inventory_request = None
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

    def notify(self, text: str, *, generation=None):
        if generation is None:
            self.notices.put(("status", text))
            return
        with self.emergency.state_lock:
            if generation == self.emergency.generation:
                self.notices.put(("status", {"generation": generation, "text": text}))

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

    def configure_market(self, enabled, interval_minutes):
        self.market_service.configure(enabled, interval_minutes)
        if enabled:
            self._install_standby = False

    def _reset_auto_mail_money_timer(self, config):
        self._auto_mail_money_notice = False
        self._auto_mail_money_due = (time.monotonic() + config.mail_money_interval_minutes * 60
                                     if getattr(config, "auto_mail_money", False) else None)

    def _auto_mail_money_safe(self, current):
        service = getattr(self, "market_service", None)
        market = current.get("auctionMarket") or {}
        telemetry = current.get("telemetry") or {}
        return (self.active and not self.paused and not self.stop.is_set()
                and not self.draining and not getattr(self, "mailbox_busy", False)
                and not getattr(self, "vial_busy", False) and not getattr(self, "reentry_busy", False)
                and not self.guardian_busy
                and getattr(self, "_pending_config", None) is None
                and self.ledger.state["pending"] is None
                and current.get("ah") is True and current.get("running") is True
                and current.get("runActive") is True and not current.get("runPaused")
                and current.get("phase") in {"idle", "interval"} and not current.get("pending")
                and not current.get("pickupItemId") and not current.get("marketError")
                and not current.get("transaction") and not current.get("pendingTx")
                and not current.get("unknown") and not current.get("error")
                and not mailbox_in_use(current)
                and not any(telemetry.get(key) for key in ("marketBusy", "mailBusy", "merchantBusy",
                                                           "manualBusy", "uiBusy"))
                and market.get("status") not in {"queued", "scanning", "complete"}
                and not (service is not None and service.collection_in_progress))

    def _run_auto_mail_money(self, current):
        due = getattr(self, "_auto_mail_money_due", None)
        if due is None or time.monotonic() < due:
            return False
        if not self._auto_mail_money_safe(current):
            if not self._auto_mail_money_notice:
                self._auto_mail_money_notice = True
                self.notify("定时收金币已到点，等待当前操作完成后执行", generation=self.active_generation)
            return False
        self._auto_mail_money_notice = False
        success = run_money_collection(self, current)
        if success:
            self._reset_auto_mail_money_timer(self.desired_config)
        else:
            # Back off the mailbox only. Trading must keep its normal polling cadence.
            self._auto_mail_money_due = time.monotonic() + 60
        return True

    def market_status(self):
        return self.market_service.status()

    @property
    def guardian_busy(self):
        guardian = getattr(self, "_guardian", None)
        return guardian is not None and (guardian.ticket is not None or guardian.retrying)

    @property
    def guardian_retry_status(self):
        guardian = getattr(self, "_guardian", None)
        return guardian.retry_status() if guardian else ""

    def request_market_scan(self):
        return self.submit("MARKETONLY")

    def _check_mailbox_access(self, service):
        if self.active or service is not None and service.scan is not None:
            raise MailboxError("请先暂停或结束拍卖，并等待行情采集停止")
        if self.draining or getattr(self, "_settlement_finishing", False):
            raise MailboxError("请等待拍卖操作收尾后再使用邮箱助手")
        retained = getattr(self, "_retained_run", None)
        if retained is not None:
            if not self.pause_confirmed or not self.stop.is_set() or retained.get("resume_request"):
                raise MailboxError("请等待拍卖助手确认暂停后再使用邮箱")
            if retained.get("resumeBlocked"):
                raise MailboxError(retained["resumeBlocked"])
        return retained

    def submit_mailbox(self, operation, rules=None):
        if operation not in {"MAILSCAN", "MAILTAKE", "MAILMONEY"}:
            raise MailboxError("邮箱操作无效")
        rules = parse_mailbox_rules(list(rules or []))
        if operation == "MAILTAKE" and not any(rule["enabled"] for rule in rules):
            raise MailboxError("请先启用至少一条邮箱物品规则")
        with self.jobs_lock:
            service = getattr(self, "market_service", None)
            if self.shutdown.is_set():
                raise MailboxError("程序正在退出")
            if self.mailbox_busy or getattr(self, "vial_busy", False) or self.jobs.unfinished_tasks:
                raise MailboxError("请等待当前操作完成后再使用邮箱助手")
            generation = self.emergency.request_token()
            self._check_mailbox_access(service)
            request = uuid.uuid4().hex
            self._mailbox_request, self._mailbox_rules = request, rules
            self._mailbox_cancel.clear()
            self.mailbox_busy = True
            try:
                self.jobs.put_nowait((request, operation, None, generation, True, None))
            except queue.Full:
                self.mailbox_busy, self._mailbox_request = False, None
                self._mailbox_rules = []
                raise MailboxError("操作队列已满，请稍后重试") from None
        return request

    def cancel_mailbox(self):
        self._mailbox_cancel.set()

    def submit_vials(self, operation, quantities=None, *, catalog=None):
        if operation not in {"VIALSCAN", "VIALBUY"}:
            raise VialError("买瓶操作无效")
        quantities = parse_vial_quantities(list(quantities or []))
        if operation == "VIALBUY" and not quantities:
            raise VialError("请填写要购买的瓶子数量")
        preview = vial_purchase_quote(catalog) if operation == "VIALBUY" and catalog is not None else None
        with self.jobs_lock:
            service = getattr(self, "market_service", None)
            if self.shutdown.is_set():
                raise VialError("程序正在退出")
            if (self.active or self.paused or self.editing_locked or self.jobs.unfinished_tasks
                    or getattr(self, "mailbox_busy", False) or getattr(self, "vial_busy", False)
                    or service is not None and service.scan is not None
                    or self.ledger.state["pending"] is not None):
                raise VialError("请先结束拍卖运行、邮箱和行情采集，再使用购买瓶子")
            request = uuid.uuid4().hex
            self._vial_request, self._vial_quantities, self._vial_preview = request, quantities, preview
            self._vial_cancel.clear()
            self.vial_busy = True
            try:
                self.jobs.put_nowait((request, operation, None, self.emergency.request_token(), True, None))
            except queue.Full:
                self.vial_busy, self._vial_request = False, None
                self._vial_quantities, self._vial_preview = [], None
                raise VialError("操作队列已满，请稍后重试") from None
        return request

    def cancel_vials(self):
        cancelled = getattr(self, "_vial_cancel", None)
        if cancelled is not None:
            cancelled.set()

    def submit_reentry(self, *, restart=False):
        with self.jobs_lock:
            service = getattr(self, "market_service", None)
            if (self.shutdown.is_set() or self.active or self.paused or self.editing_locked
                    or self.jobs.unfinished_tasks or getattr(self, "mailbox_busy", False)
                    or getattr(self, "vial_busy", False) or self.ledger.state["pending"] is not None
                    or service is not None and service.scan is not None):
                raise ReentryError("请先结束其他任务，再测试返回拍卖行")
            generation = self.emergency.request_token()
            request = uuid.uuid4().hex
            self.reentry_busy, self._reentry_request = True, request
            try:
                self.jobs.put_nowait((request, "RESTARTGAME" if restart else "REENTER", None, generation, True, None))
            except queue.Full:
                self.reentry_busy, self._reentry_request = False, None
                raise ReentryError("操作队列已满") from None
        return request

    def _finish_vials(self, request):
        with self.jobs_lock:
            if getattr(self, "_vial_request", None) == request:
                self.vial_busy, self._vial_request = False, None
                self._vial_quantities, self._vial_preview = [], None

    def _finish_mailbox(self, request):
        with self.jobs_lock:
            if self._mailbox_request == request:
                self.mailbox_busy, self._mailbox_request = False, None
                self._mailbox_rules = []

    def cancel_market_scan(self):
        self.market_service.cancel()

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
            if self.editing_locked:
                raise ValidationError("运行、启动或收尾期间不能修改策略，请等待完全暂停或结束")
            update = self._stage_config(config, generation, uuid.uuid4().hex)
        return update["request"]

    def _stage_config(self, config, generation, request=""):
        # Called under config_lock by explicit requests and saved paused edits.
        previous = self._pending_config
        previous_config = self.desired_config
        self.desired_revision += 1
        update = {"request": request, "revision": self.desired_revision,
                  "config": config, "generation": generation}
        self.desired_config, self._pending_config = config, update
        if (getattr(previous_config, "auto_mail_money", False) != config.auto_mail_money
                or getattr(previous_config, "mail_money_interval_minutes", 60) != config.mail_money_interval_minutes):
            self._reset_auto_mail_money_timer(config)
        self.updating = bool(self.active and not self.stop.is_set())
        if previous is not None and previous["request"]:
            self.request_results.put({"request": previous["request"], "operation": "CONFIG_UPDATE", "ok": False,
                                      "superseded": True, "severity": "info", "error": "已由更新的规则替代"})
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
            check_config_capabilities(before, self.config)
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


    def submit(self, operation: str, config: Config | None = None, *, resume: bool = True, generation=None):
        if self.shutdown.is_set():
            raise ValidationError("驱动正在退出")
        if operation in {"START", "CONFIG"} and self.editing_locked:
            raise ValidationError("运行、启动或收尾尚未结束，未更改策略或开始新轮")
        if config is not None and operation == "SCAN" and config != getattr(self, "desired_config", self.config) and self.editing_locked:
            raise ValidationError("运行中不能修改策略，请等待完全暂停或结束")
        if getattr(self, "mailbox_busy", False) and operation not in {"STOP", "PAUSE"}:
            raise ValidationError("邮箱任务进行中，请先停止或等待完成")
        if getattr(self, "vial_busy", False) and operation not in {"STOP", "PAUSE"}:
            raise ValidationError("买瓶任务进行中，请先停止或等待完成")
        if getattr(self, "reentry_busy", False) and operation not in {"STOP", "PAUSE"}:
            raise ValidationError("返回拍卖行测试进行中，请先停止或等待完成")
        request = uuid.uuid4().hex
        current_generation = self.emergency.request_token()
        if generation is not None and generation != current_generation:
            raise InputStopped("请求提交前已停止，恢复已取消")
        generation = current_generation if generation is None else generation
        if self.paused and operation not in {"STOP", "PAUSE", "RESUME"}:
            raise ValidationError("本轮暂停中，请先继续或结束本轮")
        self._init_config_updates()
        changes_config = config is not None and operation in {"START", "CONFIG", "SCAN", "RECOVER"} and not (operation == "SCAN" and self.active)
        if changes_config:
            config = Config.parse(config.to_dict())
        try:
            with self.jobs_lock:
                if getattr(self, "mailbox_busy", False) and operation not in {"STOP", "PAUSE"}:
                    raise ValidationError("邮箱任务进行中，请先停止或等待完成")
                if getattr(self, "vial_busy", False) and operation not in {"STOP", "PAUSE"}:
                    raise ValidationError("买瓶任务进行中，请先停止或等待完成")
                if getattr(self, "reentry_busy", False) and operation not in {"STOP", "PAUSE"}:
                    raise ValidationError("返回拍卖行测试进行中，请先停止或等待完成")
                if operation == "RESUME":
                    with self.emergency.state_lock:
                        if (generation != self.emergency.generation or not (self.pause_confirmed or self.pause_reconfirmable)
                                or self._retained_run.get("resume_request")):
                            raise ValidationError("本轮暂停尚未确认或正在继续，未发送恢复命令")
                        self._retained_run["resume_request"] = request
                with self.config_lock:
                    revision = self.desired_revision + 1 if changes_config else self.desired_revision
                    self.jobs.put_nowait((request, operation, config, generation, resume, revision))
                    if operation == "START":
                        self._requested_start = {"request": request, "submitted": False}
                    if changes_config:
                        self._stage_config(config, generation)
        except queue.Full:
            if operation == "RESUME" and self.paused:
                self._retained_run.pop("resume_request", None)
            raise ValidationError("操作队列已满，请等待前一请求完成") from None
        self.notify("请求已排队，游戏前台或后台均可运行；F12 可立即停止", generation=generation)
        return request

    @property
    def generation(self):
        return self.emergency.generation

    @property
    def draining(self):
        pending = getattr(self, "_game_stop", None)
        return bool(getattr(self, "_draining", False) or pending and not pending.get("confirmed") and not pending.get("settled"))

    @property
    def drain_stage(self):
        return getattr(self, "_drain_stage", "") or ("confirm" if self.draining else "")

    @property
    def stop_settled_unconfirmed(self):
        pending = getattr(self, "_game_stop", None)
        return bool(pending and pending.get("settled") and not pending.get("confirmed"))

    @property
    def market_requested(self):
        return self.market_service.scan is not None or self.market_service.forced.is_set()

    @property
    def stop_failed(self):
        pending = getattr(self, "_game_stop", None) or {}
        return bool(self.stop_settled_unconfirmed or
                    (pending.get("storageFailed") and pending.get("attempts", 0) >= 3))

    @property
    def editing_locked(self):
        return bool(getattr(self, "active", False) or getattr(self, "_starting", None)
                    or getattr(self, "reentry_busy", False)
                    or getattr(self, "vial_busy", False)
                    or getattr(self, "_requested_start", None) or self.draining or getattr(self, "_settlement_finishing", False)
                    or self.paused and (not self.pause_confirmed and not self._retained_run.get("settled") or self._retained_run.get("resume_request")))

    def _set_drain(self, draining, stage=""):
        self._draining, self._drain_stage = draining, stage

    def _archive_local_intent(self, pending, reason):
        order = pending_order(pending, reason)
        if order is not None:
            self._abnormal_orders.ingest([order])

    def anomalies(self):
        store = getattr(self, "_abnormal_orders", None)
        return store.pending() if store is not None else []

    def resolve_anomaly(self, key, success):
        self._abnormal_orders.resolve(key, success)
        self.notices.put(("anomalies", self.anomalies()))

    def _service_anomaly_resolutions(self):
        store = getattr(self, "_abnormal_orders", None)
        if store is not None:
            result = store.account_resolutions(self.journal.accounting, self.journal.mailbox_profit, limit=20)
            if result.get("failedKeys"):
                self.notify("人工处理结果已保存；账本暂未写入，将自动重试，规则继续运行")
        if (store is None or self.client is None or self.draining
                or self.stop.is_set() and not (getattr(self, "_game_stop", None) or {}).get("settled")):
            return
        current = self.client.last_snapshot
        session = current.get("session") if isinstance(current, dict) else None
        if session and session != getattr(self, "_anomaly_cleanup_session", None):
            self._anomaly_cleanup_session = session
            self._anomaly_cleanup_attempts = {}
        if (isinstance(current, dict) and (current.get("transaction") or current.get("pending"))
                or self.ledger.state["pending"] is not None or self.jobs.unfinished_tasks
                or self.active and time.monotonic() >= self.next_poll):
            return
        attempts = getattr(self, "_anomaly_cleanup_attempts", {})
        self._anomaly_cleanup_attempts = attempts
        for record in store.cleanup():
            state = attempts.get(record["key"], (0, 0))
            if state[0] >= 3 or time.monotonic() < state[1]:
                continue
            attempts[record["key"]] = (state[0] + 1, time.monotonic() + 5)
            try:
                self.client.resolve_anomaly(record)
                store.cleaned(record["key"])
            except Exception:
                if state[0] == 2:
                    self.notify("人工处理结果已保存；插件异常清理未确认，将在下次连接后重试")
            break

    def _service_anomaly_pages(self):
        if (getattr(self, "_abnormal_orders", None) is None or self.client is None or self.draining
                or self.stop.is_set() and not (getattr(self, "_game_stop", None) or {}).get("settled")):
            return
        current = self.client.last_snapshot
        if not isinstance(current, dict) or current.get("anomalyCount", 0) <= 1000:
            return
        if (current.get("transaction") or current.get("pending") or self.ledger.state["pending"] is not None
                or self.jobs.unfinished_tasks or self.active and time.monotonic() >= self.next_poll
                or time.monotonic() < getattr(self, "_next_anomaly_page", 0)):
            return
        offset = current["anomalyNextOffset"] if current.get("anomalyHasMore") else 0
        self._next_anomaly_page = time.monotonic() + (0.5 if offset else 5)
        try:
            self.client.anomaly_page(offset)
            self._anomaly_page_failures = 0
        except Exception:
            failures = getattr(self, "_anomaly_page_failures", 0) + 1
            self._anomaly_page_failures = failures
            self._next_anomaly_page = time.monotonic() + min(30, 2 ** min(failures, 5))

    @property
    def paused(self):
        retained = getattr(self, "_retained_run", None)
        return bool(retained and retained["generation"] == self.emergency.generation
                    and not self.emergency.latched.is_set() and not self.shutdown.is_set())

    @property
    def pause_confirmed(self):
        return bool(self.paused and self._retained_run.get("confirmed"))

    @property
    def pause_reconfirmable(self):
        retained = getattr(self, "_retained_run", None) or {}
        stopped = getattr(self, "_game_stop", None) or {}
        return bool(self.paused and retained.get("settled") and stopped.get("settled")
                    and stopped.get("generation") == retained.get("generation")
                    and self.ledger.state["pending"] is None and not self.draining)

    def _pause_notice(self, state, *, expected_generation=None, **extra):
        with self.emergency.state_lock:
            if expected_generation is not None and expected_generation != self.emergency.generation:
                return
            retained = getattr(self, "_retained_run", None) or {}
            self.notices.put(("pause_state", {"state": state, "generation": self.emergency.generation,
                "runId": retained.get("runId", ""), "retryable": bool(self.paused and not retained.get("confirmed")),
                "resumeBlocked": retained.get("resumeBlocked", ""), **extra}))

    def retry_pause(self):
        if not self.paused:
            return self.hold()
        with self.emergency.state_lock:
            if not self.paused:
                raise InputStopped("暂停状态已改变，请重新操作")
            generation = self.emergency.generation
            pending = getattr(self, "_game_stop", None)
            if self.pause_confirmed or pending and pending["attempts"] < 3:
                return generation
            self._queue_game_stop(generation, operation="HOLD", force=True)
        self._pause_notice("pending", expected_generation=generation)
        self.notify("桌面保持暂停，正在重新确认游戏侧暂停", generation=generation)
        return generation

    def hold(self):
        self.cancel_vials()
        if getattr(self, "_guardian", None) is not None:
            self._guardian.cancel()
        if self.paused and not self._retained_run.get("resume_request"):
            return self.retry_pause()
        with self.emergency.state_lock:
            if self.paused and not self._retained_run.get("resume_request"):
                return self.emergency.generation
            if self.shutdown.is_set() or self.emergency.latched.is_set():
                raise InputStopped("本轮已结束，不能保留暂停")
            run_id = getattr(self, "_run_id", "")
            starting = getattr(self, "_starting", None) or (getattr(self, "_requested_start", None) if not run_id else None)
            self.emergency.generation += 1
            generation = self.emergency.generation
            self.stop.set()
            self._retained_run = {"generation": generation, "runId": run_id, "confirmed": False,
                                  "startRequest": starting["request"] if starting else "", "starting": starting,
                                  "config": getattr(self, "desired_config", self.config) if starting else self.config}
            trip = getattr(self, "_pickup_return", None)
            if trip and trip[0] == generation - 1 and trip[2] == run_id:
                self._retained_run["pickupSession"] = trip[1]
            self._pickup_return = None
            self._queue_stop_work_locked()
            self._queue_game_stop(generation, operation="HOLD")
            self.active = self.waiting_ah = False
            self.recovering, self.recovery_reason = False, ""
        self._cancel_market_task()
        self._pause_notice("pending", expected_generation=generation)
        self.notify("桌面输入已暂停，正在确认游戏侧完整暂停；本轮进度与额度保留", generation=generation)
        return generation

    def _accept_pause_result(self, retained, result):
        expected = retained["runId"]
        valid_identity = result.get("pauseIdentityValid", True)
        matched = bool(valid_identity and result.get("runActive") and (expected and result["runId"] == expected
            or not expected and retained.get("startRequest") and result.get("runStartRequest") == retained["startRequest"]))
        if matched and result.get("startCountersPending"):
            raise ValidationError("游戏侧已暂停；新轮计数记录尚未可靠保存，请检查存储后重试暂停；未恢复交易")
        retained.update(confirmed=True, session=result["session"])
        if matched:
            retained.update(runId=result["runId"], starting=None, resumeBlocked="")
            self._run_id, self._starting = result["runId"], None
            self._requested_start = None
        elif not valid_identity or expected or (retained.get("starting") or {}).get("submitted"):
            retained["resumeBlocked"] = "游戏侧暂停已确认，但原本轮身份无法恢复；请结束本轮后重新开始"
        else:
            # No START was delivered. Keep only the local intent, never adopt another run.
            retained["resumeBlocked"] = ""

    def pause(self, *, preserve_run=False, expected_generation=None):
        self.cancel_vials()
        with self.emergency.state_lock:
            if expected_generation is not None and expected_generation != self.emergency.generation:
                raise InputStopped("点击恢复后已停止，恢复请求已取消")
            if getattr(self, "_guardian", None) is not None:
                self._guardian.cancel()
            self.emergency.generation += 1
            self._retained_run = None
            self.stop.set()
            self._pickup_return = None
            generation = self.emergency.generation
            self._manual_recovery_generation = generation if preserve_run else None
            self._queue_stop_work_locked(end_progress=not preserve_run)
            self._queue_game_stop(generation)
            self.active = self.waiting_ah = False
            self.recovering, self.recovery_reason = False, ""
            self._run_id, self._starting, self._requested_start = "", None, None
            self.wait_since = self.scan_since = None
        self._cancel_market_task()
        notice = "桌面输入已停止，正在确认游戏侧查询和定时动作停止"
        self.notify(notice, generation=generation)
        self._pause_notice("ended", expected_generation=generation)
        return generation

    def _queue_stop_work_locked(self, *, end_progress=False):
        pending = getattr(self, "_pending_stop_work", None)
        if pending is None:
            self._pending_stop_work = pending = []
        start = getattr(self, "_starting", None) or getattr(self, "_requested_start", None)
        boundary = {
            "runId": (getattr(self, "_run_id", "") or getattr(self, "_last_progress_run_id", "")) if end_progress else "",
            "startRequest": start.get("request", "") if end_progress and isinstance(start, dict) else "",
        }
        if boundary not in pending:
            pending.append(boundary)

    def _finish_stop_work(self, boundaries=None):
        if boundaries is None and not getattr(self, "_pending_stop_work", None):
            return
        # Only the existing worker drains these boundaries. In-flight publication
        # finishes first; stop receipts and newer jobs must follow durable closure.
        with self._progress_guard():
            if boundaries is None:
                with self.emergency.state_lock:
                    boundaries, self._pending_stop_work = self._pending_stop_work, []
            if not boundaries:
                return
            for boundary in boundaries:
                if self.draining and (boundary["runId"] or boundary["startRequest"]):
                    with self.emergency.state_lock:
                        if boundary not in self._pending_stop_work:
                            self._pending_stop_work.append(boundary)
                    continue
                if boundary["startRequest"]:
                    self._remember_cancelled_start_progress({"request": boundary["startRequest"]})
                if boundary["runId"]:
                    self._freeze_run_progress_locked(boundary["runId"], remember_start=False)
            self._defer_config_update()

    def _cancel_market_task(self):
        service = getattr(self, "market_service", None)
        if service is not None:
            service.cancel()

    def _queue_game_stop(self, generation, operation="STOP", force=False):
        previous = getattr(self, "_game_stop", None)
        if previous is not None and previous["generation"] == generation and not force:
            return
        if operation == "STOP" and not self.paused:
            self._retained_run = None
        last = getattr(getattr(self, "client", None), "last_snapshot", None)
        session = last.get("session", "") if isinstance(last, dict) else ""
        self._game_stop = {"generation": generation, "request": uuid.uuid4().hex,
                           "session": session, "attempts": 0, "next": 0.0, "confirmed": False, "operation": operation}
        self._set_drain(True, "confirm" if last and last.get("transaction") else "idle")

    def _service_game_stop(self, *, final=False, expected_stop=None, config=None, raise_errors=False):
        with self._progress_guard():
            with self.emergency.state_lock:
                pending = getattr(self, "_game_stop", None)
                if expected_stop is not None and pending is not expected_stop:
                    return
                boundaries = getattr(self, "_pending_stop_work", [])
                self._pending_stop_work = []
            # Bind this finite closure batch to its stop request. A newer stop
            # queued during persistence must wait for its own batch next time.
            self._finish_stop_work(boundaries)
        if (pending is None or pending["confirmed"] or pending.get("settled") or pending["attempts"] >= 3
                or not final and time.monotonic() < pending["next"]):
            return
        # Requests from before a newer explicit start may never stop its new run.
        with self.emergency.state_lock:
            if pending is not self._game_stop or pending["generation"] != self.emergency.generation:
                return
        self.active = False
        pending["attempts"] += 1
        holding = pending.get("operation") == "HOLD" and self.paused
        try:
            if config is not None or self.bridge is None:
                self._ensure_bridge(config or (self._retained_run.get("config", self.config) if holding else self.config))
            with self.emergency.state_lock:
                if pending is not self._game_stop or pending["generation"] != self.emergency.generation:
                    return
            if holding:
                retained = self._retained_run
                result = self.client.hold_automation(pending["request"], retained["runId"], pending["session"], retained["startRequest"])
            else:
                result = self.client.stop_automation(pending["request"], pending["session"])
            if result.get("localSettlementFailed"):
                pending["gameStopAcknowledged"] = True
                pending["storageFailed"] = True
                raise ValidationError(result.get("stopAuditError") or "本地交易结算尚未可靠保存，保留原记录")
            local = self.ledger.state["pending"]
            if local is not None:
                pending["gameStopAcknowledged"] = True
                try:
                    if local["pending"] != "buy":
                        if getattr(self, "_abnormal_orders", None) is None:
                            raise ValidationError("缺少异常存储，原交易记录保留")
                        self._archive_local_intent(local, "游戏停止已确认，原动作缺少匹配结果，归入待核验异常")
                    self.ledger.clear_pending()
                    self.client._awaiting_action = None
                except Exception:
                    pending["storageFailed"] = True
                    raise
            with self.emergency.state_lock:
                if pending is not self._game_stop or pending["generation"] != self.emergency.generation:
                    return
                if holding:
                    self._accept_pause_result(retained, result)
                pending["confirmed"] = True
                pending["settled"] = True
                pending.pop("storageFailed", None)
                self._set_drain(False)
                self._settlement_finishing = True
            try:
                closing = bool(getattr(self, "_pending_stop_work", None))
                self._finish_stop_work()
                if not holding and not closing:
                    self._freeze_run_progress()
            finally:
                self._settlement_finishing = False
            with self.emergency.state_lock:
                if pending is not self._game_stop or pending["generation"] != self.emergency.generation:
                    return
            if holding:
                self._pause_notice("paused", expected_generation=pending["generation"])
                self.notify(retained.get("resumeBlocked") or ("本轮暂停已确认；继续后沿用当前阶段与已确认额度" if retained["runId"]
                    else "游戏侧暂停已确认；点击继续后才会开始原待执行请求" if retained.get("starting") else "游戏侧暂停已确认"), generation=pending["generation"])
            else:
                self.notify("已确认游戏侧自动查询和定时动作全部停止；再次点击开始才会运行", generation=pending["generation"])
            if result.get("stopAuditError"):
                self.notify(result["stopAuditError"], generation=pending["generation"])
            try:
                self._on_event("game_stop_confirmed", {"request": pending["request"], "session": result["session"]})
            except Exception:
                result["stopAuditError"] = result.get("stopAuditError") or "游戏侧停止已确认；本机停止日志写入失败"
                self.notify(result["stopAuditError"], generation=pending["generation"])
            return result
        except Exception as exc:
            if isinstance(exc, ProcessChanged):
                self._release_changed_bridge()
            pending["next"] = time.monotonic() + (1 if pending["attempts"] == 1 else 3)
            message = str(exc) if isinstance(exc, (BridgeError, ValidationError)) else "停止通道暂不可用"
            exhausted = pending["attempts"] >= 3 or final
            if exhausted and not pending.get("storageFailed"):
                self._settle_unconfirmed_stop(pending, message)
            if pending.get("operation") == "HOLD" and self.paused:
                self._pause_notice("unconfirmed", expected_generation=pending["generation"], error=message)
            self.notify("桌面输入已停止；游戏侧停止尚未确认：" + message
                        + ("；请检查游戏连接后点击重试暂停" if exhausted and holding else
                           "；自动停止重试已结束，请检查游戏连接" if exhausted else "；将有限重试"), generation=pending["generation"])
            try:
                self._on_event("game_stop_unconfirmed", {"request": pending["request"],
                    "attempt": pending["attempts"], "error": message, "retrying": not exhausted})
            except Exception:
                pass
            if raise_errors:
                raise

    def _settle_unconfirmed_stop(self, pending, message):
        local = self.ledger.state["pending"]
        store = getattr(self, "_abnormal_orders", None)
        reason = "停止收尾无法确认：" + message
        order = pending_order(local, reason) if local else None
        if order is not None and store is None:
            return
        last = getattr(self.client, "last_snapshot", None)
        records = []
        if isinstance(last, dict):
            records.extend(last.get("anomalies", []))
            tx = last.get("pendingTx") or {}
            if tx and tx.get("sourceSession") and tx.get("actionId"):
                records.append({**tx, "status": "pending", "itemName": "",
                    "runId": last.get("runId", ""), "reason": reason})
        if order is not None:
            records.append(order)
        if store is not None:
            store.ingest(records)
        if local is not None:
            self.ledger.clear_pending()
        pending.update(settled=True, gameStopAcknowledged=False)
        self._settlement_finishing = True
        self._set_drain(False)
        self._starting = self._requested_start = None
        if self.paused:
            self._retained_run.update(settled=True, confirmed=False,
                resumeBlocked="游戏侧暂停未确认；异常已归档，请重试暂停或结束后重新开始")
        try:
            closing = bool(getattr(self, "_pending_stop_work", None))
            self._finish_stop_work()
            if not closing:
                self._freeze_run_progress()
            self.notices.put(("anomalies", self.anomalies()))
        finally:
            self._settlement_finishing = False

    def _progress_guard(self):
        if not hasattr(self, "_progress_lock"):
            self._progress_lock = threading.RLock()
        return self._progress_lock

    def _freeze_run_progress(self, run_id=None):
        if self.draining:
            return
        if self.paused:
            return
        if (getattr(self, "_manual_recovery_generation", None) is not None
                and self._manual_recovery_generation == self.emergency.generation
                and not self.emergency.latched.is_set() and not self.shutdown.is_set()):
            return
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
                frozen = self._copy_progress_snapshot(previous)
                frozen["ruleProgress"] = accounting.rule_progress(frozen, self.config.rules)
                if closed.get("error"):
                    frozen["ruleProgress"].update(closed)
                    for item in frozen["ruleProgress"]["items"].values():
                        item["sold"] = None
                self._last_progress_snapshot = frozen
                self.notices.put(("snapshot", self._copy_progress_snapshot(frozen)))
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
        # An offline data transfer has no game-side operation to acknowledge.
        self._close_needs_confirmation = bool(self.active or self.paused or self.draining or
            self.stop_failed or self.vial_busy or self.mailbox_busy or self.reentry_busy or
            self._requested_start or self._starting or self.ledger.state["pending"] or self.market_service.scan)
        self.shutdown.set()
        try:
            self.pause()
        finally:
            service = getattr(self, "market_service", None)
            if service is not None:
                service.request_close()

    @property
    def background_alive(self):
        service = getattr(self, "market_service", None)
        return bool(service is not None and service.storage_alive)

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
            if operation in {"MAILSCAN", "MAILTAKE", "MAILMONEY"} and hasattr(self, "_mailbox_request"):
                self._finish_mailbox(request)
            if operation in {"VIALSCAN", "VIALBUY"}:
                self._finish_vials(request)
            if operation in {"REENTER", "RESTARTGAME"}:
                self.reentry_busy, self._reentry_request = False, None
            self.notify(f"排队请求已明确取消：{operation}")
            self.request_results.put({"request": request, "operation": operation, "ok": False,
                                      "error": "请求已取消", "severity": "info"})
            try:
                self.journal.event("request_cancelled", {"request": request, "operation": operation})
            except Exception:
                pass

    @staticmethod
    def _failure_text(exc):
        if isinstance(exc, (BridgeError, ValidationError, GuardianError)):
            return str(exc)
        if isinstance(exc, (sqlite3.Error, AccountingError, MailProfitError)):
            return "会计账本无法安全读写，原数据已保留，输入已停止；请检查存储后再继续"
        if isinstance(exc, OSError):
            return "本机交易记录或日志无法保存，原数据已保留，输入已停止；请检查存储后再继续"
        # Keep the innermost project frame, never exception values, paths or locals.
        location = ""
        trace = exc.__traceback__
        while trace:
            module = trace.tb_frame.f_globals.get("__name__", "")
            if module.startswith("wow_auction."):
                location = f" · {module.rsplit('.', 1)[-1]}.py:{trace.tb_lineno}"
            trace = trace.tb_next
        return f"内部错误，输入已停止（{type(exc).__name__}{location}）"

    def _failure(self, exc):
        self._manual_recovery_generation = None
        if self._recover_later(exc):
            return
        if isinstance(exc, ProcessChanged):
            self._release_changed_bridge()
        failed_update = self._pending_config if getattr(self, "updating", False) else None
        self.stop.set()
        self._cancel_market_task()
        self._queue_game_stop(self.emergency.generation)
        self.active = False
        self.waiting_ah = False
        self.recovering, self.recovery_reason = False, ""
        self._defer_config_update()
        # Only known exceptions have safe user-facing text; unexpected errors omit details.
        message = self._failure_text(exc)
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
        except Exception:
            pass
        self._cancel_queued()

    def _guard_interrupted_action(self, failure):
        """Keep the original pending order until a verified exit or hang is handled."""
        from wow_auction.bridge.launcher_bridge import LauncherCancelled, LauncherError
        guardian = getattr(self, "_guardian", None)
        cause = failure.__cause__
        if (not isinstance(cause, BridgeError) or isinstance(cause, InputStopped)
                or not guardian or not self.config.auto_reentry or self._guardian_cancelled()):
            return False
        saved = guardian.store.state["checkpoint"]
        if not guardian.observed or not matches_run(saved, self._run_id, self.active_generation, self.config):
            return False
        try:
            if (guardian.launcher.probe_game() == [guardian.observed]
                    and guardian.launcher.probe_unresponsive(guardian.observed) is False):
                return False
        except LauncherCancelled:
            return False
        except LauncherError:
            # A process exiting during enumeration is not proof of either exit or success.
            pass
        guardian.interrupted_action = ActionConsumptionFailed("交易收尾未确认，保留原订单并停止输入")
        guardian.interrupted_action.held = failure.held
        guardian.next_tick = 0
        return True

    def _recover_later(self, exc):
        if not getattr(self, "active", False):
            return False
        if isinstance(exc, ActionConsumptionFailed):
            if not self._guard_interrupted_action(exc):
                return False
            exc = SnapshotUnavailable("游戏连接在交易收尾时中断，保留原订单并等待守护核验")
        if isinstance(exc, AuctionHouseClosed):
            return self._wait_for_ah(exc.snapshot)
        storage_retry = ((isinstance(exc, sqlite3.Error)
                          and getattr(exc, "sqlite_errorcode", 0) & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))
                         or (isinstance(exc, OSError) and (getattr(exc, "winerror", None) in (32, 33)
                             or exc.errno in (errno.EAGAIN, errno.EBUSY, errno.ETXTBSY))))
        if not isinstance(exc, (BridgeError, ValidationError)) and not storage_retry:
            return False
        with self.emergency.state_lock:
            if (not self.active or self.stop.is_set() or self.shutdown.is_set()
                    or self.emergency.latched.is_set() or self.active_generation != self.emergency.generation):
                return False
            if storage_retry:
                self._storage_failures = getattr(self, "_storage_failures", 0) + 1
                if self._storage_failures > 3:
                    return False
            message = str(exc) if isinstance(exc, (BridgeError, ValidationError)) else "存储暂被占用，保留本轮运行意图，正在有限重试"
            changed = not getattr(self, "recovering", False) or self.recovery_reason != message
            generation = self.active_generation
            self.recovering, self.recovery_reason = True, message
            self._recovery_attempts = min(getattr(self, "_recovery_attempts", 0) + 1, 5)
            self.next_poll = time.monotonic() + min(30, 2 ** self._recovery_attempts)
        self.wait_since = self.scan_since = None
        self.failed.clear()
        self.failure_message = ""
        if isinstance(exc, ProcessChanged):
            self._release_changed_bridge()
        if changed:
            self.notify("等待恢复：" + message + "；结束/F12 可取消", generation=generation)
            try:
                self.journal.event("driver_recovering", {"message": message})
            except Exception:
                pass
        return True

    def _release_changed_bridge(self):
        try:
            if self.bridge is not None:
                self.bridge.close()
        finally:
            self.bridge = self.client = None
            self._read_failures = 3

    def _check_generation(self):
        with self.emergency.state_lock:
            if (not self.active or self.stop.is_set() or self.emergency.latched.is_set()
                    or self.active_generation != self.emergency.generation or self.shutdown.is_set()):
                self.active = self.waiting_ah = False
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
            self.ledger.accept_start(current, start["request"])
            self._run_id, self._starting = current["runId"], None
            self._requested_start = None
            self._capture_guardian_checkpoint(current)
            return current
        if self.ledger.state["pending"] is not None:
            current = self.client.release_orphan_action(current)
        self.ledger.check_start(current)
        if current.get("unknown") or current.get("pendingTx"):
            raise ValidationError("开始前仍有未知交易，保留记录并等待核对")
        update = getattr(self, "_pending_config", None)
        if update is not None:
            if current["running"]:
                current = self.client.stop_automation()
                self._check_generation()
            current = self.client.command("CONFIG", update["config"], require_config_ack=True)
            self._record_config_applied(update, current)
        self._check_generation()
        try:
            current = self.client.command("START", self.config, request_id=start["request"])
        finally:
            command = self.client.last_command
            if isinstance(command, dict) and command.get("request") == start["request"]:
                start["submitted"] = command["submitted"]
        if current.get("runStartRequest") != start["request"] or not current.get("runId"):
            raise ValidationError("开始响应缺少匹配本轮标记，等待明确回执；不会重复开始")
        self._check_generation()
        self._run_id, self._starting = current["runId"], None
        self._requested_start = None
        self._schedule_jump()
        self._capture_guardian_checkpoint(current)
        return current

    def _recover_state(self, current):
        if getattr(self, "_starting", None) is not None:
            current = self._start_once(current)
        if current.get("runPaused"):
            raise ValidationError("本轮已暂停，等待明确点击继续；不会自动恢复")
        if not getattr(self, "_run_id", "") or current.get("runId") != self._run_id:
            raise ValidationError("等待原本轮运行标记恢复，未认领其他运行或重新开始")
        if self.ledger.state["pending"] is not None:
            current = self.client.release_orphan_action(current)
        pending = self.ledger.state["pending"]
        if current.get("unknown") or current["transaction"] or pending is not None:
            raise ValidationError("等待插件更新原交易状态，保留记录且不重复提交")
        self.ledger.check_run(current)
        check_config_capabilities(current, self.config)
        if not current["running"] or current["error"] or current["phase"] == "error":
            current = self.client.command("RESUME", self.config, run_id=self._run_id)
            self._check_generation()
            if (current.get("runId") != self._run_id or not current["running"] or current.get("unknown")
                    or current["transaction"] or current["error"] or current["phase"] == "error"):
                raise ValidationError("原本轮恢复尚未确认，继续等待且不重新开始")
        self._check_generation()
        self.recovering, self.recovery_reason = False, ""
        self._recovery_attempts, self._read_failures = 0, 0
        return current

    @staticmethod
    def _copy_progress_snapshot(snapshot):
        # The stop boundary owns an independent frame. Normalized guardian and
        # progress rows are scalar records. Quotes additionally own price levels.
        inventory = snapshot.get("inventory")
        memo = {id(inventory): copy_inventory(inventory)} if inventory is not None else {}
        # Protocol whitelists these lists as flat scalar rows. Keep nested payloads
        # on the deep-copy path so a later UI edit cannot change stop evidence.
        for rows in ((snapshot.get("guardian") or {}).get("rows"), snapshot.get("owned"),
                     snapshot.get("receipts"), snapshot.get("failedAttempts"), snapshot.get("anomalies"),
                     snapshot.get("events"), (snapshot.get("mail") or {}).get("depositReceipts")):
            if rows:
                memo[id(rows)] = [row.copy() for row in rows]
        progress = (snapshot.get("ruleProgress") or {}).get("items")
        if progress:
            memo[id(progress)] = {key: row.copy() for key, row in progress.items()}
        quotes = snapshot.get("items")
        if quotes:
            copied = [row.copy() for row in quotes]
            for row in copied:
                if "priceLevels" in row:
                    row["priceLevels"] = [level.copy() for level in row["priceLevels"]]
            memo[id(quotes)] = copied
        return copy.deepcopy(snapshot, memo)

    @property
    def _inventory_snapshot(self):
        return (getattr(self, "_inventory_payload", None) or {}).get("inventory")

    def _publish_inventory(self, projection, *, expected_generation=None, publish=True):
        # The serial worker is the only writer. Prepare both private and display
        # rows outside the F12 lock, then check the stop generation at publication.
        emergency = getattr(self, "emergency", None)
        if expected_generation is not None and self._inventory_cancelled(expected_generation):
            return None
        previous = getattr(self, "_inventory_payload", None)
        if previous and projection.get("session", "") == previous["session"]:
            seq = projection.get("seq", 0)
            if seq < previous["seq"]:
                return None
            if seq == previous["seq"] and not (projection.get("inventory") is None and projection.get("error")):
                return {**previous, "inventory": copy_inventory(previous["inventory"])}
        cached = prepare_inventory_update(projection, self._inventory_snapshot)
        cached["observation"] = previous["observation"] + 1 if previous else 1
        display = copy_inventory(cached["inventory"])
        lock = getattr(emergency, "state_lock", None)
        if lock is None or not hasattr(lock, "__enter__"):
            lock = self._progress_guard()
        with lock:
            generation = getattr(emergency, "generation", None)
            if expected_generation is not None and self._inventory_cancelled(expected_generation):
                return None
            if type(generation) is int:
                cached["generation"] = generation
            self._inventory_payload = cached
            payload = {**cached, "inventory": display}
            if publish:
                self.notices.put(("inventory", payload))
            return payload

    def _inventory_cancelled(self, generation):
        shutdown = getattr(self, "shutdown", None)
        jobs = getattr(self, "jobs", None)
        return bool(shutdown is not None and shutdown.is_set()
                    or generation != getattr(getattr(self, "emergency", None), "generation", None)
                    or jobs is not None and jobs.unfinished_tasks
                    or self.draining)

    def request_inventory_refresh(self):
        if self.shutdown.is_set() or not self.thread.is_alive():
            raise ValidationError("助手已退出，无法更新库存。")
        if self._inventory_request is None:
            self._inventory_request = self.emergency.generation

    def _refresh_inventory_now(self, generation):
        error = ""
        try:
            def cancelled():
                return self._inventory_cancelled(generation)
            if cancelled():
                raise InputStopped("更新已取消")
            self._ensure_bridge(self.config)
            # While another workflow owns input, read its current game snapshot only.
            read_only = self.stop.is_set() or self.active or self.paused or self.market_requested
            projection = self.client.refresh_inventory(read_only=read_only, cancelled=cancelled)
            self._inventory_cached_token = id(self.client), self.client._inventory_read_serial
            result = self._publish_inventory(projection, expected_generation=generation)
            if (not result or result.get("stale") or not result["inventory"].get("bagAt")
                    or result["inventory"].get("money") is None):
                error = "库存暂未完整更新，保留上次资料。"
            elif result.get("mailOpen") and (result["inventory"].get("mailCached") or
                                              result["inventory"].get("mailMoney") is None):
                error = "邮箱尚未完整加载，请稍后再更新。"
            else:
                self._next_inventory_poll, self._inventory_failures = time.monotonic() + 2, 0
        except InputStopped:
            error = "更新已取消，保留上次资料。"
        except ValidationError as exc:
            error = str(exc)
        except Exception:
            error = "暂未读到游戏库存，请确认角色已进入游戏、插件已重载。"
        finally:
            self._inventory_request = None
            self.notices.put(("inventory_refreshed", error))

    def _service_inventory(self, *, market_wait=False):
        generation = getattr(getattr(self, "emergency", None), "generation", None)
        if (type(generation) is not int or self._inventory_cancelled(generation)
                or getattr(self, "active", False) and not market_wait
                or any(getattr(self, key, False) for key in ("mailbox_busy", "vial_busy", "reentry_busy"))):
            return
        now = time.monotonic()
        client = getattr(self, "client", None)
        cached = getattr(client, "last_inventory_snapshot", None)
        token = id(client), getattr(client, "_inventory_read_serial", 0)
        projection = None
        if isinstance(cached, dict) and token != getattr(self, "_inventory_cached_token", None):
            self._inventory_cached_token = token
            if cached.get("generation", generation) == generation:
                projection = cached
        if projection is None and now < getattr(self, "_next_inventory_poll", 0):
            return
        try:
            if projection is None:
                config = getattr(self, "config", None)
                if config is None:
                    return
                self._ensure_bridge(config)
                reader = getattr(self.client, "inventory_snapshot", None)
                if not callable(reader):
                    return
                projection = reader(cancelled=lambda: self._inventory_cancelled(generation))
                self._inventory_cached_token = id(self.client), getattr(self.client, "_inventory_read_serial", 0)
            if not isinstance(projection, dict):
                raise ValidationError("库存快照无效")
            self._publish_inventory(projection, expected_generation=generation)
            failures = 0 if isinstance(projection.get("inventory"), dict) else getattr(self, "_inventory_failures", 0) + 1
        except Exception:
            if self._inventory_cancelled(generation):
                return
            failures = getattr(self, "_inventory_failures", 0) + 1
            previous = getattr(self, "_inventory_payload", None) or {}
            self._publish_inventory({"session": previous.get("session", ""), "seq": previous.get("seq", 0), "inventory": None,
                "inventoryIdentity": "", "error": "库存暂未更新，保留上次资料", "stale": True},
                expected_generation=generation)
        if self._inventory_cancelled(generation):
            return
        self._inventory_failures = min(failures, 5)
        self._next_inventory_poll = time.monotonic() + (min(30, 2 ** self._inventory_failures) if failures else 2)

    def _on_snapshot(self, snapshot):
        with self._progress_guard():
            self._finish_stop_work()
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
        accounting_warning = snapshot.get("accountingWarning", "")
        if accounting_warning and accounting_warning != getattr(self, "_accounting_warning", ""):
            self.notify(accounting_warning)
        self._accounting_warning = accounting_warning
        if snapshot.get("ruleProgress", {}).get("runId"):
            self._last_progress_run_id = snapshot["ruleProgress"]["runId"]
            self._last_progress_snapshot = self._copy_progress_snapshot(snapshot)
        inventory_payload = self._publish_inventory({"session": snapshot.get("session", ""), "seq": snapshot.get("seq", 0),
            "inventory": snapshot.get("inventory"), "inventoryIdentity": snapshot.get("inventoryIdentity", ""),
            "deferred": snapshot.get("inventoryDeferred", False),
            **({"error": snapshot["inventoryError"]} if snapshot.get("inventoryError") else {})}, publish=False)
        if inventory_payload is not None:
            snapshot["inventoryObservation"] = inventory_payload["observation"]
            snapshot["inventory"] = inventory_payload["inventory"]
            snapshot["inventoryIdentity"] = inventory_payload.get("inventoryIdentity", "")
            snapshot["inventoryStale"] = inventory_payload["stale"]
        self._next_inventory_poll = time.monotonic() + 2
        client = getattr(self, "client", None)
        self._inventory_cached_token = id(client), getattr(client, "_inventory_read_serial", 0)
        self.notices.put(("snapshot", snapshot))
        # A paged checkpoint can publish newer observations before returning.
        self._capture_guardian_checkpoint(snapshot)

    def _on_event(self, kind, data):
        self.journal.event(kind, data)
        self.notices.put(("event", {"type": kind, **data}))

    def _ensure_bridge(self, config):
        configured = config.game_exe
        selected = getattr(self, "_bridge_game_hint", None)
        if self.bridge is None or selected != configured:
            game_exe = resolve_game_exe(configured)
            if self.bridge is not None:
                self.bridge.close()
            self.bridge = WindowsBridge(game_exe, self.stop, self.emergency)
            self._anomaly_cleanup_attempts = {}
            self._bridge_game_hint = configured
            self.client = ProtocolClient(self.bridge, self._on_snapshot, self._on_event, self.ledger,
                self._action_ready, self._action_gate, self._prepare_transaction,
                getattr(self, "_abnormal_orders", None), self._set_drain)

    def _prepare_transaction(self, snapshot):
        self._capture_guardian_checkpoint(snapshot)
        self.accounting.prepare(snapshot, self.config.rules)
        store = getattr(self, "mailbox_profit", None)
        if store is not None:
            store.prepare_listing(snapshot)

    def _job(self, request, operation, config, generation, resume, config_revision=None):
        result = self._job_once(request, operation, config, generation, resume, config_revision)
        self._storage_failures = 0
        return result

    def _begin_auxiliary_request(self, generation, resume):
        """Accept the request and retire the previous stop under the F12 lock."""
        self.emergency.begin_request(generation, resume)
        with self.emergency.state_lock:
            if generation != self.emergency.generation or self.stop.is_set():
                raise InputStopped("请求已结束，未开始后续操作")
            self._game_stop = None
            self.failed.clear()
            self.interrupted.clear()
            self._emergency_reported = False

    def _connect_auxiliary_request(self, generation, resume):
        self._begin_auxiliary_request(generation, resume)
        self._ensure_bridge(self.config)
        self.bridge.wait_ready(self.foreground_wait)

    def _request_guardian_restart(self, generation):
        self._check_generation()
        if generation != self.active_generation or not getattr(self.desired_config, "auto_reentry", False):
            raise RequestCancelled("游戏守护未在当前轮次启用，未执行重启")
        guardian = self._get_guardian()
        saved = guardian.store.state["checkpoint"]
        if not saved or saved["runId"] != self._run_id:
            raise RequestCancelled("原本轮检查点尚未完整就绪，请等待下一次完整读取")
        guardian.request_restart(generation)
        return {"guardianRequested": True}

    def _test_game_reentry(self, request, operation, generation, resume):
        try:
            if (getattr(self, "_reentry_request", None) != request or self.active or self.paused
                    or self.ledger.state["pending"] is not None):
                raise ReentryError("恢复请求已取消或存在待确认操作")
            self.emergency.begin_request(generation, resume)
            with self.emergency.state_lock:
                if (generation == self.emergency.generation and not self.stop.is_set()
                        and not self.emergency.latched.is_set()):
                    self._game_stop = None
            self.failed.clear()
            self.interrupted.clear()
            self._guardian_manual = generation
            guardian = self._get_guardian()
            guardian.begin_test(self, restart=operation == "RESTARTGAME")
            cancelled = lambda: (self.stop.is_set() or self.shutdown.is_set()
                or self.emergency.pressed() or generation != self.emergency.generation)
            while True:
                if cancelled():
                    raise ReentryError("已停止测试恢复")
                self._guardian_tick(manual=True)
                if cancelled():
                    raise ReentryError("已停止测试恢复")
                if guardian.ticket is None:
                    return {"reentryRestored": True}
                self.stop.wait(.2)
        finally:
            self._guardian_manual = None
            if getattr(self, "_guardian", None) is not None:
                self._guardian.cancel()
            with self.jobs_lock:
                if getattr(self, "_reentry_request", None) == request:
                    self.reentry_busy, self._reentry_request = False, None

    def _run_vial_job(self, request, operation, generation, resume, service):
        try:
            if (self._vial_request != request or self.active or self.paused
                    or self._vial_cancel.is_set() or service is not None and service.scan is not None):
                raise VialError("买瓶请求已取消或其他操作占用，未发送购买")
            self._connect_auxiliary_request(generation, resume)
            cancelled = lambda: (self._vial_cancel.is_set() or self.stop.is_set()
                or self.shutdown.is_set() or self.emergency.pressed()
                or generation != self.emergency.generation)
            def notify_vials(value):
                self.notices.put(("vials", copy.deepcopy(value)))
            buyer = VialClient(self.bridge, cancelled=cancelled, on_update=notify_vials,
                accounting=self.accounting, cashflow=self.journal.mailbox_profit)
            result = buyer.execute(operation, self._vial_quantities, request, preview=self._vial_preview)
            if self.client is not None:
                try:
                    self.client.snapshot(stopping=True)
                except (BridgeError, ValidationError):
                    self.notices.put(("log", "购买结果已保存，背包详情待下次完整读取刷新"))
            return result
        finally:
            self._finish_vials(request)

    def _run_mailbox_job(self, request, operation, generation, resume, service):
        retained = None
        try:
            if self._mailbox_request != request:
                raise MailboxError("邮箱请求已取消或其他操作占用中，未取件")
            if self._mailbox_cancel.is_set():
                raise MailboxError("本次邮箱请求已停止，未发送取件")
            retained = self._check_mailbox_access(service)
            if retained is None:
                self._connect_auxiliary_request(generation, resume)
            else:
                # Only this worker uses the bridge. Keep the confirmed HOLD and
                # its original game connection until the user explicitly resumes.
                self.emergency.begin_request(generation, resume)
                if self.bridge is None:
                    self._ensure_bridge(retained.get("config", self.config))
                self.bridge.wait_ready(self.foreground_wait)

            def cancelled():
                return (self._mailbox_cancel.is_set() or self.stop.is_set() or self.shutdown.is_set()
                        or generation != self.emergency.generation)

            mailbox = MailboxClient(self.bridge, cancelled=cancelled,
                paused_run=(retained or {}).get("runId") or None,
                on_update=lambda result: self.notices.put(("mailbox", result)),
                on_taking=lambda name: self.notices.put(("mailbox", {"request": request, "taking": name})))
            if retained is not None:
                mailbox.session = retained.get("session")
            mailbox.profit_store = getattr(self, "mailbox_profit", None)
            return mailbox.execute(operation, self._mailbox_rules, request)
        finally:
            if retained is not None:
                with self.emergency.state_lock:
                    if self._retained_run is retained and generation == self.emergency.generation:
                        self.stop.set()
            self._finish_mailbox(request)

    def _request_market_job(self, generation, resume, service):
        if self.paused:
            raise RequestCancelled("本轮暂停中，请先继续助手再采集行情")
        self._begin_auxiliary_request(generation, resume)
        if service.scan is not None:
            service.before_job(self)
        service.trigger()
        return {"marketRequested": True}

    def _request_stop_job(self, request, operation, config, generation):
        if generation != self.emergency.request_token():
            raise RequestCancelled("停止请求代际已过期，未影响较新的运行")
        stop_generation = self.pause(expected_generation=generation)
        with self.emergency.state_lock:
            pending = self._game_stop
            if pending["generation"] != stop_generation or stop_generation != self.emergency.generation:
                raise RequestCancelled("停止请求已被较新的明确操作替代，未认领新的停止请求")
            pending["request"] = request
        result = self._service_game_stop(expected_stop=pending, config=config or self.config, raise_errors=True)
        if result is None:
            raise RequestCancelled("停止请求已被较新的明确操作替代，未认领新的停止请求")
        try:
            self.journal.event("request_done", {"request": request, "operation": operation})
        except Exception:
            result["stopAuditError"] = "游戏侧停止已确认；本机停止记录写入失败，请核对原交易日志"
            self.notify(result["stopAuditError"], generation=stop_generation)
        return result

    def _start_auction_run(self, request, current, generation):
        with self.emergency.state_lock:
            if (generation != self.emergency.generation or self.stop.is_set()
                    or self.emergency.latched.is_set() or self.shutdown.is_set()):
                raise InputStopped("开始请求已结束，不再启动")
            self.active, self.active_generation = True, generation
            starting = getattr(self, "_requested_start", None)
            self._run_id, self._starting = "", (starting if starting and starting["request"] == request
                else {"request": request, "submitted": False})
            self.recovering, self.recovery_reason = False, ""
            self._recovery_attempts, self._read_failures = 0, 0
            self._reentry_next = 0
        with self.config_lock:
            if self._pending_config is None:
                self._stage_config(current, generation)
        self._ensure_bridge(current)
        if current.auto_reentry and hasattr(self, "_guardian_path") and self._guardian_tick():
            self.next_poll = time.monotonic() + POLL_SECONDS
            return None
        self.bridge.wait_ready(self.foreground_wait)
        self.client.freshness = Freshness()
        try:
            result = self.client.snapshot()
        except BridgeError:
            if not current.auto_reentry:
                raise
            self._auto_reentry(None)
            self.next_poll = time.monotonic() + POLL_SECONDS
            self.notify("等待返回游戏并打开拍卖行；暂停/结束/F12可取消")
            return None
        self._check_generation()
        if not self._wait_for_ah(result):
            check_trade_capabilities(result)
            result = self._recover_state(result)
        self.next_poll = time.monotonic() + POLL_SECONDS
        self.journal.event("request_done", {"request": request, "operation": "START"})
        self.notify("等待拍卖行打开后开始；结束/F12 可取消" if self.waiting_ah else
                    "自动运行中；结束/F12 可停止", generation=generation)
        return result

    def _recover_and_resume(self, request, current, generation, update):
        def check_request():
            with self.emergency.state_lock:
                if (generation != self.emergency.generation or self.stop.is_set()
                        or self.emergency.latched.is_set() or self.shutdown.is_set()):
                    raise InputStopped("恢复请求已取消，未重新开始运行")
        try:
            check_request()
            result = self.client.recover_pending(guard=check_request)
            check_request()
            run_id = result["recovery"]["resultRunId"]
            self.ledger.check_run(result)
            with self.config_lock:
                update = self._pending_config or update
                current = self.desired_config
            applied = self.client.command("CONFIG", current, require_config_ack=True, guard=check_request)
            check_request()
            self._record_config_applied(update, applied)
            result = self.client.command("RESUME", current, run_id=run_id, guard=check_request, resume_paused=True)
            check_request()
            if (result["runId"] != run_id or not result["running"] or result["transaction"]
                    or result.get("unknown") or result["error"]):
                raise ValidationError("异常已归档，但原本轮恢复尚未确认；没有重置预算")
            with self._progress_guard():
                check_request()
                self.accounting.reopen_run_progress(run_id, result.get("runStartRequest", ""))
                if getattr(self, "_closed_progress_run_id", None) == run_id:
                    self._closed_progress_run_id = None
                    self._closed_progress_boundary = None
                    self._progress_end_notice = ""
                starts = getattr(self, "_cancelled_progress_starts", None)
                if starts is not None:
                    starts.discard(result.get("runStartRequest"))
                check_request()
                self._on_snapshot(result)
            self.ledger.clear_recovery()
            with self.emergency.state_lock:
                if (generation != self.emergency.generation or self.stop.is_set()
                        or self.emergency.latched.is_set() or self.shutdown.is_set()):
                    raise InputStopped("恢复请求已取消，未重新开始运行")
                self._run_id, self._starting = run_id, None
                self.active, self.active_generation = True, generation
                self.waiting_ah = self.recovering = False
                self.recovery_reason = ""
            self._schedule_jump()
            self.next_poll = time.monotonic() + POLL_SECONDS
            self.wait_since = self.scan_since = None
            self.journal.event("request_done", {"request": request, "operation": "RECOVER"})
            self.notify("异常已归档并恢复运行；仅保留已确认计数，未确认动作按失败跳过", generation=generation)
            return result
        finally:
            self._manual_recovery_generation = None

    def _job_once(self, request, operation, config, generation, resume, config_revision=None):
        self._finish_stop_work()
        if operation == "GUARDIANRESTART":
            return self._request_guardian_restart(generation)
        if operation in {"REENTER", "RESTARTGAME"}:
            return self._test_game_reentry(request, operation, generation, resume)
        if operation == "CONFIG" and self.editing_locked:
            raise RequestCancelled("运行、启动或收尾期间不能修改策略，请等待完全暂停或结束")
        if operation == "SCAN" and self.active and config is not None and config != getattr(self, "desired_config", self.config):
            raise RequestCancelled("运行中不能修改策略，请等待完全暂停或结束")
        service = getattr(self, "market_service", None)
        if operation in {"VIALSCAN", "VIALBUY"}:
            return self._run_vial_job(request, operation, generation, resume, service)
        if operation in {"MAILSCAN", "MAILTAKE", "MAILMONEY"}:
            return self._run_mailbox_job(request, operation, generation, resume, service)
        if operation == "MARKETONLY":
            return self._request_market_job(generation, resume, service)
        if service is not None and service.scan is not None and operation not in {"STOP", "PAUSE", "RESUME"}:
            self.emergency.begin_request(generation, resume)
            service.before_job(self)
        if operation == "RESUME":
            return self._resume_retained_run(request, config, generation)
        if self.paused and operation not in {"STOP", "PAUSE"}:
            raise RequestCancelled("本轮暂停中，未执行其他命令")
        if operation in {"STOP", "PAUSE"}:
            return self._request_stop_job(request, operation, config, generation)
        keep_running = (operation in {"SCAN", "CONFIG"} and self.active and not self.stop.is_set()
                        and self.active_generation == generation)
        self.active = keep_running
        if not keep_running:
            self.recovering, self.recovery_reason = False, ""
            self._run_id, self._starting = "", None
            if operation != "START":
                self._requested_start = None
        self.waiting_ah = False
        try:
            self.emergency.begin_request(generation, resume)
        except InputStopped:
            if generation != self.emergency.request_token():
                raise RequestCancelled("请求代际已过期，旧请求已取消；保留较新的明确请求") from None
            raise
        if resume and getattr(self, "_game_stop", None) is not None:
            with self.emergency.state_lock:
                if (generation == self.emergency.generation and not self.stop.is_set()
                        and not self.emergency.latched.is_set()):
                    self._game_stop = None
        self._init_config_updates()
        self.failed.clear()
        self.interrupted.clear()
        self.failure_message = ""
        self._emergency_reported = False
        if self.shutdown.is_set():
            raise InputStopped("驱动正在退出")
        with self.config_lock:
            if config_revision is None and config is not None and operation in {"START", "CONFIG", "SCAN", "RECOVER"} and not keep_running:
                self._stage_config(Config.parse(config.to_dict()), generation)
            current = (self.desired_config if operation in {"START", "CONFIG", "SCAN", "RECOVER"} or self._pending_config is not None
                       else config or self.desired_config)
            if self._pending_config is None:
                self.desired_config = current
            update = self._pending_config or {"request": "", "revision": self.desired_revision,
                                             "config": current, "generation": generation}
        if operation == "START":
            return self._start_auction_run(request, current, generation)
        self._ensure_bridge(current)
        self.bridge.wait_ready(self.foreground_wait)
        # An explicit user request permits establishing the current reload/session.
        self.client.freshness = Freshness()
        if operation == "RECOVER":
            return self._recover_and_resume(request, current, generation, update)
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
        if operation in {"CONFIG", "SCAN"} and not keep_running:
            applied = self.client.command("CONFIG", current, require_config_ack=True)
            self._record_config_applied(update, applied)
        if operation == "RECHECK":
            result = self.client.recheck_pending()
        elif operation != "CONFIG":
            result = self.client.command(operation)
        else:
            result = self.client.last_snapshot
        if operation == "SCAN":
            def check_scan_request():
                with self.emergency.state_lock:
                    if (generation != self.emergency.generation or self.stop.is_set()
                            or self.emergency.latched.is_set() or self.shutdown.is_set()):
                        raise InputStopped("查价请求已取消，未继续读取或执行")
            result = _wait_scan_result(result, self.client.snapshot, self.bridge.delay,
                (rule.itemId for rule in current.rules), guard=check_scan_request,
                notify=lambda message: self.notify(message, generation=generation))
            if not keep_running and (not result["ah"] or result["phase"] != "idle"):
                raise ValidationError("本次查价中断，请打开拍卖行后重新查价")
        if keep_running:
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
                    "自动运行中；切回游戏继续运行，F12 立即停止" if self.active else "命令已确认；桌面自动执行保持结束", generation=generation)
        return result

    def _resume_retained_run(self, request, config, generation):
        def check_request():
            retained = getattr(self, "_retained_run", None)
            if (not (self.pause_confirmed or self.pause_reconfirmable) or generation != self.emergency.generation
                    or (retained or {}).get("resume_request") not in {None, request}):
                raise InputStopped("继续请求已取消或暂停尚未确认，未恢复运行")
            return retained

        retained = check_request()
        run_id = retained["runId"]
        pause_acknowledged = self.pause_confirmed
        self._pause_notice("resuming", expected_generation=generation)
        try:
            if self.bridge is None:
                self._ensure_bridge(retained.get("config", self.config))
            check_request()
            # Reconfirm the current session after /reload or a disconnection,
            # while the stop latch still prevents all ordinary input.
            result = self.client.hold_automation(uuid.uuid4().hex, run_id, retained.get("session", ""), retained.get("startRequest", ""))
            check_request()
            self._accept_pause_result(retained, result)
            pause_acknowledged = self.pause_confirmed
            if retained.get("resumeBlocked"):
                raise ValidationError(retained["resumeBlocked"])
            run_id = retained["runId"]
            starting = retained.get("starting")
            if not run_id and not starting:
                with self.emergency.state_lock:
                    check_request()
                    self._retained_run = None
                self._pause_notice("running", expected_generation=generation)
                self.notify("暂停已解除，当前没有待执行的开始请求", generation=generation)
                return result
            self.emergency.begin_request(generation, True)
            self.client.freshness = Freshness()
            self._init_config_updates()
            with self.config_lock:
                if config is not None:
                    candidate = Config.parse(config.to_dict())
                    if candidate != self.desired_config:
                        self._stage_config(candidate, generation)
                update = self._pending_config
                current = self.desired_config
            if not run_id:
                with self.emergency.state_lock:
                    check_request()
                    self.active, self.active_generation = True, generation
                    self._run_id, self._starting = "", starting
                with self.config_lock:
                    if self._pending_config is not None:
                        self._pending_config["generation"] = generation
                        self.updating = True
                self.client.freshness = Freshness()
                result = self.client.snapshot()
                check_request()
                check_automation_capabilities(result)
                check_trade_capabilities(result)
                if result.get("telemetry", {}).get("universalPauseVersion") != 1:
                    raise ValidationError("游戏插件不支持全阶段暂停，请更新插件并 /reload")
                if not self._wait_for_ah(result):
                    result = self._recover_state(result)
                with self.emergency.state_lock:
                    check_request()
                    self._retained_run = self._game_stop = None
                self.failed.clear()
                self.interrupted.clear()
                self.failure_message = ""
                self.next_poll = time.monotonic() + POLL_SECONDS
                self._pause_notice("running", expected_generation=generation)
                self.notify("已继续待开始请求，等待拍卖行打开" if self.waiting_ah else
                            "已开始原待执行请求", generation=generation)
                return result
            if retained.get("pickupSession") and retained["pickupSession"] == result["session"]:
                switch = ReentryClient(self.bridge, notify=self.notify, cancelled=lambda: (
                    generation != self.emergency.generation or self.shutdown.is_set() or self.emergency.pressed()))
                switch.session, switch.latest_seq = result["session"], result["seq"]
                return_to_auction(switch, run_id)
                check_request()
            if update is not None:
                result = self.client.command("CONFIG", current, require_config_ack=True, guard=check_request)
                check_request()
                self._record_config_applied(update, result)
            result = self.client.command("RESUME", current, run_id=run_id, guard=check_request, resume_paused=True)
            check_request()
            if (result.get("runId") != run_id or result.get("runPaused") or not result["running"]
                    or result["transaction"] or result.get("unknown") or result["error"]):
                raise ValidationError("继续回执未匹配原本轮，未恢复交易")
            with self.emergency.state_lock:
                check_request()
                self._run_id, self._starting = run_id, None
                self.active, self.active_generation = True, generation
                self._retained_run = self._game_stop = None
                self.waiting_ah = self.recovering = False
                self.recovery_reason = ""
            self.failed.clear()
            self.interrupted.clear()
            self.failure_message = ""
            self._recovery_attempts = self._read_failures = 0
            self._schedule_jump()
            self.next_poll = time.monotonic() + POLL_SECONDS
            self.wait_since = self.scan_since = None
            self._capture_guardian_checkpoint(result)
            self._pause_notice("running", expected_generation=generation, runId=run_id)
            self.notify("已继续原本轮；阶段进度、已确认额度和策略状态保留", generation=generation)
            return result
        except Exception as exc:
            with self.emergency.state_lock:
                if generation == self.emergency.generation and self.paused:
                    self.stop.set()
                    self.active = self.waiting_ah = False
                    retained["confirmed"] = pause_acknowledged and bool(retained.get("resumeBlocked"))
                    retained.pop("resume_request", None)
                    if not retained["confirmed"]:
                        self._queue_game_stop(generation, operation="HOLD", force=True)
            if self.pause_confirmed:
                self._pause_notice("paused", expected_generation=generation)
            if isinstance(exc, ProcessChanged):
                self._release_changed_bridge()
            raise

    def _check_ah_wait_safe(self, current):
        if (current.get("unknown") or current["transaction"] or current.get("pendingTx")
                or self.ledger.state["pending"] is not None):
            raise ValidationError("拍卖行关闭时仍有未决交易，保留记录并停止；重开不会恢复")

    def _guardian_cancelled(self):
        generation = getattr(self, "_guardian_manual", None)
        manual = generation is not None
        generation = generation if manual else self.active_generation
        guardian = getattr(self, "_guardian", None)
        ticket = guardian.ticket if guardian is not None else None
        return (self.stop.is_set() or self.shutdown.is_set() or self.emergency.pressed()
            or generation != self.emergency.generation or ticket is not None and ticket.get("generation") != generation
            or not manual and (not self.active or self.paused or getattr(self, "mailbox_busy", False)))

    def _get_guardian(self):
        value = getattr(self, "_guardian", None)
        game_hint = getattr(self, "desired_config", self.config).game_exe
        if value is not None and getattr(self, "_guardian_game_hint", game_hint) != game_hint:
            value.cancel()
            value = self._guardian = None
        if value is None:
            from wow_auction.bridge.launcher_bridge import LauncherBridge
            game_exe = resolve_game_exe(game_hint)
            store = GuardianStore(self._guardian_path)
            launcher = LauncherBridge(game_exe, store.state["launcher"], self._guardian_cancelled,
                verified_launcher=bool(store.state["launcher"]))
            if store.state["launcher"] and not launcher.launcher_exe:
                store.update(launcher="")
            value = self._guardian = GameGuardian(store, launcher)
            self._guardian_game_hint = game_hint
        return value

    def _capture_guardian_checkpoint(self, current):
        if (not getattr(self.config, "auto_reentry", False) or not self.active or self.stop.is_set()
                or not getattr(self, "_run_id", "") or current.get("runId") != self._run_id
                or not current.get("guardian") or not hasattr(self, "_guardian_path")):
            return
        # The baseline and page acknowledgements still publish observations during a transfer.
        if getattr(getattr(self, "client", None), "_reading_full_snapshot", False) is True:
            return
        guardian = self._get_guardian()
        if guardian.ticket is not None:
            return
        if guardian.observed is None:
            identities = guardian.launcher.probe_game()
            if len(identities) != 1:
                raise GuardianError("无法确认检查点所属的唯一游戏进程")
            guardian.observed = identities[0]
        self._save_guardian_checkpoint(guardian, current, guardian.observed)

    def _save_guardian_checkpoint(self, guardian, current, process):
        if current.get("stateComplete") is False and not (current.get("guardian") or {}).get("complete"):
            complete = self.client.full_snapshot(self._check_generation)
            self._check_generation()
            if any(complete[key] != current[key] for key in ("session", "runId", "runStartRequest")):
                raise GuardianError("守护分页时会话或轮次已变化，保留原进度")
            current = complete
        saved = checkpoint(current, self.config, self.ledger, process=process)
        if saved is not None:
            self._check_generation()
            saved["generation"] = self.active_generation
            guardian.store.update(checkpoint=saved)
        return saved

    def _guardian_process_gone(self, ticket):
        if ticket.get("gone"):
            return
        if self._guardian_cancelled():
            raise InputStopped("守护启动已取消")
        self._release_changed_bridge()
        service = getattr(self, "market_service", None)
        if service is not None:
            service.stopped()
        ticket["gone"] = True
        self._reentry_next = 0

    def _archive_guardian_order(self, pending, saved, reason):
        if pending["pending"] != "buy":
            item_id = pending["intent"]["itemId"]
            item = {"id": item_id, "name": saved["names"].get(str(item_id), "")}
            self.client._archive_pending(pending, {"items": [item], "runId": saved["runId"]}, reason)
            key = (pending["session"], pending["actionId"])
            if key not in self._abnormal_orders.identities([key]):
                raise GuardianError("原操作尚未可靠记录到异常订单，未继续恢复")
        self._check_generation()
        if self.ledger.state["pending"] != pending:
            raise GuardianError("归档期间本机操作身份已改变，未继续恢复")
        self.ledger.clear_pending()

    def _guardian_quiesce_hung(self, ticket):
        """Preserve a proven checkpoint without waiting on an unresponsive game."""
        self._check_generation()
        saved = ticket.get("checkpoint")
        if (not matches_run(saved, self._run_id, self.active_generation, self.config)
                or not covers_rules(saved, self.config) or not matches_process(saved, ticket.get("identity"))):
            raise GuardianError("缺少当前无响应进程的可靠完整检查点，未关闭游戏")
        pending = self.ledger.state["pending"]
        if pending is not None:
            self._archive_guardian_order(pending, saved, "游戏持续无响应，原操作没有确切结果，按本次失败归档")
        saved = with_confirmed_counters(saved, self.ledger)
        self._check_generation()
        self._get_guardian().store.update(checkpoint=saved)
        ticket["checkpoint"], ticket["held"], ticket["hungQuiesced"] = saved, False, True

    def _guardian_auction_snapshot(self):
        """Recheck the live window without sending commands or settling the ledger."""
        self._check_generation()
        self._ensure_bridge(self.config)
        try:
            text = self.bridge.read_snapshot()
        except (SnapshotUnavailable, BridgeTimeout, FocusError):
            self._check_generation()
            return None
        self._check_generation()
        return parse_snapshot(text)

    def _guardian_quiesce(self, ticket):
        self._check_generation()
        if not self._run_id:
            raise GuardianError("本轮开始尚未确认，未关闭游戏")
        self._ensure_bridge(self.config)
        try:
            result = self.client.hold_automation(uuid.uuid4().hex, self._run_id)
        finally:
            self._set_drain(False)
        self._check_generation()
        if not result.get("pauseRunMatched") or result.get("localSettlementFailed") or result.get("stopAuditError"):
            raise GuardianError("重启前本轮确认或本机结算尚未完成，未关闭游戏")
        complete = self.client.last_snapshot
        if complete.get("stateComplete") is False:
            complete = self.client.full_snapshot(self._check_generation)
            self._check_generation()
        self.ledger.check_run(complete)
        saved = checkpoint(complete, self.config, self.ledger, allow_paused=True, process=ticket["identity"])
        if saved is None or saved["runId"] != self._run_id:
            raise GuardianError("重启前检查点未完整就绪，未关闭游戏")
        saved["generation"] = ticket["generation"]
        self._check_generation()
        self._get_guardian().store.update(checkpoint=saved)
        ticket["checkpoint"] = saved
        ticket["held"] = True

    def _guardian_finish_run(self, ticket, current):
        saved = ticket["checkpoint"]
        self._check_generation()
        if (ticket["generation"] != self.active_generation
                or not matches_run(saved, self._run_id, self.active_generation, self.config)):
            raise GuardianError("守护配置或本轮身份已改变，未继续交易")
        verify_guardian_scope(current, saved)
        resume = ticket.get("resume") or {}
        resumed_here = (resume.get("submitted") is True
            and (current["ack"] == resume.get("request") or resume.get("confirmed") is True)
            and resumed_run_matches(current, saved, resume.get("session")))
        if resumed_here:
            self._guardian_run_confirmed(ticket, current)
            return
        if current["running"]:
            raise GuardianError("新客户端已有运行，守护未认领或覆盖")
        if resume.get("submitted") is True:
            if current["session"] != resume["session"] or current["ack"] == resume["request"] and current["error"]:
                raise GuardianError("守护继续请求的会话或状态改变，未重复恢复")
            raise SnapshotUnavailable("守护继续请求已发送，等待同一请求的明确状态；未重复发送")
        # Existing startup recovery records unresolved attempts as durable,
        # nonblocking anomalies. Preserve the same rule after a game exit.
        pending = self.ledger.state["pending"]
        if pending is not None:
            if pending["session"] == current["session"]:
                raise GuardianError("新会话存在待确认交易，未恢复运行")
            self._archive_guardian_order(pending, saved, "游戏进程退出，原操作结果待人工确认")
        if ticket.get("restore"):
            self._restore_guardian_progress(ticket, current, ticket["restore"])
            return

        session = current["session"]
        try:
            current = self.client.command("CONFIG", self.config, require_config_ack=True, guard=self._check_generation)
        except BridgeTimeout:
            if self.bridge.release_auction_search(current["session"], self._guardian_cancelled):
                raise GuardianError("配置确认超时，已退出拍卖行搜索框") from None
            raise
        verify_guardian_scope(current, saved)
        if current["session"] != session:
            raise GuardianError("核验配置时游戏会话已变化，等待重新核验")
        same_run = current["runId"] == saved["runId"] and current["runStartRequest"] == saved["startRequest"]
        pickup_hold = getattr(self, "_pickup_return", None) == (
            self.active_generation, saved["sourceSession"], saved["runId"])
        if same_run and (ticket.get("held") or pickup_hold):
            verify_held_progress(current, saved)
            self.ledger.check_run(current)
            self._resume_guardian_run(ticket, session, resume_paused=True)
            return
        if same_run and (current.get("runPaused") or not current.get("runActive")):
            raise GuardianError("原本轮已暂停或结束，守护等待明确继续，不覆盖停止状态")
        if current.get("telemetry", {}).get("guardianRestoreVersion") != 2:
            raise GuardianError("游戏插件未支持守护检查点恢复，请更新并重载")
        saved = with_confirmed_counters(saved, self.ledger)
        request = uuid.uuid4().hex
        restore = {"request": request, "session": session, "configAck": current["configAck"],
                   "priorRun": (current["runId"], current["runStartRequest"]),
                   "wire": restore_command(request, current, saved, current["configAck"])}
        self._restore_guardian_progress(ticket, current, restore)

    def _restore_guardian_progress(self, ticket, current, restore):
        if not ticket.get("restore") or can_retry_restore(restore, current):
            request = restore["request"]
            try:
                reply = self.client._send_wire(restore["wire"], current, self._check_generation, guardian=True)
            except BridgeError:
                delivery = getattr(self.bridge, "last_command_submission", None)
                if (delivery and delivery["submitted"]
                        and delivery["text"].startswith(f"WAA1|{request}|BULKCOMMIT|")):
                    ticket["restore"] = restore
                raise
            ticket["restore"] = restore
            current = (self.client._observe_snapshot(parse_snapshot(reply), recovering=True)
                       if isinstance(reply, str) else self.client.snapshot(recovering=True))
        verify_restore_receipt(current, ticket["checkpoint"], restore)
        # A later STATEEND may replace the last ack while RESUME is still unsent.
        restore["confirmed"] = True
        restore.pop("wire", None)
        self.ledger.check_run(current)
        self._resume_guardian_run(ticket, current["session"], resume_paused=False)

    def _resume_guardian_run(self, ticket, session, *, resume_paused):
        saved = ticket["checkpoint"]
        self._check_generation()
        request = uuid.uuid4().hex
        ticket["resume"] = {"request": request, "session": session, "submitted": False}
        try:
            current = self.client.command("RESUME", self.config, run_id=self._run_id, request_id=request,
                guard=self._check_generation, resume_paused=resume_paused)
            ticket["resume"]["submitted"] = True
        finally:
            command = getattr(self.client, "last_command", None)
            if isinstance(command, dict) and command.get("request") == request:
                ticket["resume"]["submitted"] = command["submitted"]
                ticket["resume"]["confirmed"] = command.get("confirmed") is True
        self._check_generation()
        verify_guardian_scope(current, saved)
        if not resumed_run_matches(current, saved, session):
            raise GuardianError("原本轮继续运行尚未确认，未重新开始")
        self._guardian_run_confirmed(ticket, current)

    def _guardian_run_confirmed(self, ticket, current):
        self.ledger.check_run(current)
        ticket["resume"]["confirmed"] = True
        # The normal snapshot callback skips an open recovery ticket. Bind the
        # confirmed run here, before another exit or hang can interrupt polling.
        process = ticket.get("recoveringProcess")
        if process and not self._save_guardian_checkpoint(self._get_guardian(), current, process):
            raise SnapshotUnavailable("原轮已继续，等待完整进度后确认守护恢复")
        self._pickup_return = None
        self.recovering, self.waiting_ah, self.recovery_reason = False, False, ""
        self._read_failures = self._recovery_attempts = 0
        self._schedule_jump()
        self.next_poll = time.monotonic() + POLL_SECONDS

    def _guardian_recover(self, ticket):
        if self._guardian_cancelled():
            raise InputStopped("游戏守护恢复已取消")
        self._ensure_bridge(self.config)
        try:
            self.bridge.assert_ready()
            try:
                if self.bridge.enter_selected_character(self._guardian_cancelled):
                    self.notify("游戏守护：已进入当前角色，等待世界加载")
            except (SnapshotUnavailable, BridgeError):
                if self._guardian_cancelled():
                    raise InputStopped("游戏守护恢复已取消")
            current = self.client.snapshot(recovering=True)
        except ProcessChanged:
            self._release_changed_bridge()
            return False
        except BridgeError:
            if self._guardian_cancelled():
                raise InputStopped("游戏守护恢复已取消")
            return False
        if ticket.get("checkpoint") and not ticket["manual"]:
            verify_guardian_scope(current, ticket["checkpoint"])
        if mailbox_in_use(current):
            return False
        if not auction_visible(current):
            if current["ah"]:
                return False
            ReentryClient(self.bridge, cancelled=self._guardian_cancelled, notify=self.notify).open_auction(current)
            return False
        if not ticket["manual"] and ticket["checkpoint"] is not None:
            self._guardian_finish_run(ticket, current)
        return True

    def _guardian_tick(self, *, manual=False):
        config = getattr(self, "desired_config", self.config)
        if not manual and (not hasattr(self, "_guardian_path") or not getattr(config, "auto_reentry", False)
                or not self.active or self.paused or self.stop.is_set() or getattr(self, "mailbox_busy", False)):
            if getattr(self, "_guardian", None) is not None:
                self._guardian.cancel()
            return False
        from wow_auction.bridge.launcher_bridge import LauncherCancelled, LauncherError
        guardian = self._get_guardian()
        try:
            return guardian.tick(self, manual=manual)
        except LauncherCancelled:
            raise InputStopped("游戏守护已取消") from None
        except (InputStopped, ActionConsumptionFailed):
            raise
        except (LauncherError, ReentryError, GuardianError, BridgeError, ValidationError) as exc:
            if self._guardian_cancelled():
                raise InputStopped("游戏守护已取消") from None
            if isinstance(exc, ProcessChanged):
                self._release_changed_bridge()
            guardian.wait_to_retry(self, str(exc))
            return True

    def _auto_reentry(self, current):
        if not getattr(getattr(self, "desired_config", self.config), "auto_reentry", False):
            return False
        generation = self.active_generation
        def cancelled():
            return (not self.active or self.stop.is_set() or self.shutdown.is_set()
                or self.emergency.pressed() or generation != self.emergency.generation or self.paused)
        if cancelled() or self.ledger.state["pending"] is not None or time.monotonic() < getattr(self, "_reentry_next", 0):
            return False
        last = current or getattr(self.client, "last_snapshot", None) or {}
        if any(last.get(key) for key in ("unknown", "transaction", "pendingTx")) or current and mailbox_in_use(current):
            return False
        self._reentry_next = time.monotonic() + 10
        try:
            if current is None:
                entered = self.bridge.enter_selected_character(cancelled)
                if entered:
                    self.notify("自动返回：已确认人物选择页，正在进入当前角色")
                return entered
            return ReentryClient(self.bridge, cancelled=cancelled, notify=self.notify).open_auction(current)
        except (BridgeError, ReentryError):
            self.notify("自动返回暂未完成，保留原本轮等待后续核对；暂停/结束/F12可取消")
            return False

    def _wait_for_ah(self, current):
        if current["ah"]:
            return False
        with self.emergency.state_lock:
            if (not self.active or self.stop.is_set() or self.emergency.latched.is_set()
                    or self.active_generation != self.emergency.generation or self.shutdown.is_set()):
                raise InputStopped("自动运行已结束，不再等待拍卖行")
            changed, self.waiting_ah = not self.waiting_ah, True
            generation = self.active_generation
            self.recovering, self.recovery_reason = False, ""
            self._recovery_attempts = 0
            self._read_failures = 0
        self.wait_since = self.scan_since = None
        self.next_poll = time.monotonic() + POLL_SECONDS
        if changed:
            self.notify("等待拍卖行打开；打开后自动继续，结束/F12 可取消", generation=generation)
        self._auto_reentry(current)
        return True

    def _poll(self):
        self._poll_once()
        self._storage_failures = 0

    def _poll_once(self):
        if not self.active or self.stop.is_set():
            self.waiting_ah = False
            self.recovering, self.recovery_reason = False, ""
            if self.stop.is_set():
                self.active = False
                if not self.paused:
                    self._run_id, self._starting, self._requested_start = "", None, None
            return
        if self.bridge is None:
            self._ensure_bridge(self.config)
        self.bridge.assert_ready()
        passive_rebind = getattr(self, "_read_failures", 0) >= 3 and hasattr(self.bridge, "recover_snapshot")
        try:
            current = self.client.snapshot(recovering=True) if passive_rebind else self.client.snapshot()
        except (BridgeError, ValidationError):
            self._read_failures = getattr(self, "_read_failures", 0) + 1
            self._auto_reentry(None)
            raise
        self._check_generation()
        self._read_failures = 0
        market = current.get("auctionMarket") or {}
        if (current.get("telemetry", {}).get("marketBusy") or
                market.get("status") in {"queued", "scanning", "complete"} and not market.get("queryReleased", False)):
            if current.get("pending") != "confirm":
                self.next_poll = time.monotonic() + 0.5
                return
        trip = getattr(self, "_pickup_return", None)
        if trip and current.get("runPaused") and trip == (self.active_generation, current["session"], current["runId"]):
            run_pickup(self, current, returning=True)
            return
        self._pickup_return = None
        if self._wait_for_ah(current):
            return
        check_trade_capabilities(current)
        if getattr(self.client, "waiting_for_action", False) is True:
            current = self.client.wait_action_consumption(current)
            self._check_generation()
        if self.ledger.state["pending"] is not None:
            current = self.client.release_orphan_action(current)
        active_confirmation = bool((current["transaction"] or current.get("pendingTx")) and self.ledger.state["pending"] is not None)
        was_recovering = getattr(self, "recovering", False)
        if (was_recovering or getattr(self, "_starting", None) is not None
                or not current["running"] or current.get("unknown") or current["error"] or current["phase"] == "error") and not active_confirmation:
            current = self._recover_state(current)
        elif current.get("runId") != getattr(self, "_run_id", "") or not getattr(self, "_run_id", ""):
            raise ValidationError("本轮运行标记改变，等待原本轮恢复且不重复开始")
        if self.waiting_ah:
            self.waiting_ah = False
            self.wait_since = self.scan_since = None
            self._schedule_jump()
            self.notify("拍卖行已打开，继续自动运行；结束/F12 可停止", generation=self.active_generation)
        elif was_recovering and not self.recovering:
            self.notify("已恢复本轮运行，继续逐物品处理", generation=self.active_generation)
        if self.ledger.state["pending"] is not None and current["phase"] not in {"wait", "scanning", "waiting_api"}:
            raise ValidationError("上次操作尚未明确结算；请检查连接及插件更新，等待原交易确认或按单次失败归档；不会重复提交或清空历史")
        if self.ledger.state["pending"] is None and pickup_requested(self.config, current):
            run_pickup(self, current)
            return
        if self._run_auto_mail_money(current):
            return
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
            if current["phase"] == "wait":
                self.wait_since = time.monotonic()
            if (current["phase"] == "error" or current["error"]) and not (current["transaction"] or current.get("pendingTx")):
                raise ValidationError("动作后插件报告错误：" + current["error"])
        elif (self.config.jump_interval and current["phase"] in {"idle", "interval"} and not current["pending"]
              and not current["transaction"] and self.ledger.state["pending"] is None
              and getattr(self, "next_jump", None) is not None and time.monotonic() >= self.next_jump):
            self.bridge.jump()
            self._schedule_jump()
            self._on_event("movement_sent", {"key": "space"})
        # A quoted buy has a short lease. Do not spend two seconds idling before
        # confirming a fresh quote; step() still performs fresh export + ARM.
        quick_confirm = (current["phase"] == "ready" and current["pending"] == "confirm"
                         and self.ledger.state["pending"] is None)
        now = time.monotonic()
        due = getattr(self, "_auto_mail_money_due", None)
        delay = 0.05 if quick_confirm else POLL_SECONDS
        if due is not None and due <= now and current["phase"] == "scanning":
            # The shortest between-item interval is one second, less than POLL_SECONDS.
            delay = min(delay, .5)
        self.next_poll = now + delay
        self._read_failures = 0


    def _defer_input(self, exc, generation):
        if not isinstance(exc, (InputBusy, SnapshotUnavailable)):
            return False
        return self._recover_later(exc)

    def _run(self):
        clean = False
        try:
            self._run_loop()
            clean = True
        finally:
            self._retained_run = None
            self._finish_stop_work()
            self._freeze_run_progress()
            self.active = False
            self.waiting_ah = False
            self.recovering, self.recovery_reason = False, ""
            self.stop.set()
            try:
                if not getattr(self, "_install_standby", False) or self._close_needs_confirmation:
                    self._queue_game_stop(self.emergency.generation, force=True)
                    self._service_game_stop(final=True)
            except Exception:
                # Teardown must still release the process reader and F12 hook.
                clean = False
                self.failure_message = "桌面输入已停止；退出时游戏侧停止尚未确认"
            try:
                self._cancel_queued()
            finally:
                try:
                    service = getattr(self, "market_service", None)
                    if service is not None:
                        service.close()
                finally:
                    try:
                        if self.bridge is not None:
                            self.bridge.close()
                    finally:
                        try:
                            if hasattr(self, "accounting"):
                                self.journal.close()
                        except Exception as exc:
                            clean = False
                            self._failure(exc)
                        finally:
                            try:
                                self.emergency.close()
                            except Exception as exc:
                                clean = False
                                self._failure(exc)
            stopped = getattr(self, "_game_stop", None) or {}
            self.close_succeeded = bool(clean and not stopped.get("storageFailed")
                and not self.ledger.state["pending"]
                and (not self._close_needs_confirmation or stopped.get("confirmed")))

    def _run_loop(self):
        while not self.shutdown.is_set():
            operation_generation, job = None, None
            try:
                self._finish_stop_work()
                self._service_anomaly_resolutions()
                self._service_anomaly_pages()
                pressed = bool(not self.failed.is_set() and self.emergency.pressed())
                if pressed and not self._emergency_reported:
                    self._emergency_reported = True
                    self.interrupted.set()
                    self.stop.set()
                    self._queue_game_stop(self.emergency.generation)
                    self._on_event("emergency_stop", {"key": "F12"})
                if self.stop.is_set():
                    if self.emergency.latched.is_set() and self._starting:
                        # Preserve only the in-flight START, never a new request queued after F12.
                        with self.emergency.state_lock:
                            self._queue_stop_work_locked(end_progress=True)
                    self._freeze_run_progress()
                    self._defer_config_update()
                    service = getattr(self, "market_service", None)
                    if service is not None:
                        service.stopped()
                    self._queue_game_stop(self.emergency.generation)
                    self._service_game_stop()
                    self.active = False
                    self.waiting_ah = False
                    self.recovering, self.recovery_reason = False, ""
                    if not self.paused:
                        self._run_id, self._starting, self._requested_start = "", None, None
                    generation = self.emergency.request_token()
                    self._cancel_queued(keep_from_generation=generation)
                    # Only begin_request may clear stop while holding the generation lock.
                    if self._reported_stop_generation != generation:
                        self._reported_stop_generation = generation
                        confirmed = getattr(self, "_game_stop", {}).get("confirmed", False)
                        notice = ("F12 紧急停止已锁存；" if pressed else "") + (
                            "游戏侧停止已确认，等待新的明确请求" if confirmed else "桌面输入已停止，游戏侧停止尚待确认")
                        self.notify(notice + ("；" + self._progress_end_notice if getattr(self, "_progress_end_notice", "") else ""), generation=generation)
                try:
                    job = self.jobs.get(timeout=0.05)
                except queue.Empty:
                    job = None
                if job:
                    operation_generation = job[3]
                    try:
                        if job[1] not in {"CONFIG", "STOP", "PAUSE"}:
                            self._install_standby = False
                        result = self._job(*job)
                        answer = {"request": job[0], "operation": job[1], "ok": True, "snapshot": result}
                        if job[1] in {"VIALSCAN", "VIALBUY"}:
                            answer["result"] = result
                        self.request_results.put(answer)
                    except RequestCancelled as exc:
                        self.request_results.put({"request": job[0], "operation": job[1], "ok": False,
                                                  "error": str(exc), "severity": "info"})
                        self.journal.event("request_cancelled", {"request": job[0], "operation": job[1]})
                        self.notify(str(exc))
                    except MarketPending as exc:
                        self.request_results.put({"request": job[0], "operation": job[1], "ok": False,
                                                  "error": str(exc), "severity": "info"})
                        self.notify(str(exc))
                    except (ReentryError, GuardianError) as exc:
                        self.request_results.put({"request": job[0], "operation": job[1], "ok": False, "error": str(exc)})
                        self.notify(str(exc))
                    except VialError as exc:
                        self.request_results.put({"request": job[0], "operation": job[1], "ok": False,
                            "error": str(exc), "snapshot": exc.result, "result": exc.result})
                        self.notify(str(exc))
                    except MailboxError as exc:
                        self.request_results.put({"request": job[0], "operation": job[1], "ok": False,
                                                  "error": str(exc), "snapshot": exc.result})
                        self.notify(str(exc))
                    except Exception as exc:
                        message = self._failure_text(exc)
                        self.request_results.put({"request": job[0], "operation": job[1], "ok": False, "error": message})
                        raise
                    finally:
                        self.jobs.task_done()
                else:
                    refresh = getattr(self, "_inventory_request", None)
                    if refresh is not None:
                        self._refresh_inventory_now(refresh)
                    if getattr(self, "_install_standby", False):
                        continue
                    if self._guardian_tick():
                        continue
                    service = getattr(self, "market_service", None)
                    market_wait = service.tick(self) if service is not None else False
                    if not self.active or market_wait:
                        self._service_inventory(market_wait=market_wait)
                        continue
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
                        try:
                            self.journal.event("request_cancelled" if job else "poll_cancelled",
                                               {"request": job[0], "operation": job[1]} if job else {})
                            self.notify("旧代际操作已停止；保留较新的明确请求")
                        except Exception as log_error:
                            self._failure(log_error)
                        continue
                self._failure(exc)


from wow_auction.ui.app_ui import App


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
        emit({"type": "started", "seconds": seconds,
              "item_interval_min": config.item_interval_min, "item_interval_max": config.item_interval_max,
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
        close_deadline = time.monotonic() + 10
        driver.thread.join(timeout=10)
        while (not driver.thread.is_alive() and getattr(driver, "background_alive", False)
               and time.monotonic() < close_deadline):
            time.sleep(min(0.05, max(0, close_deadline - time.monotonic())))
        drain()
        if driver.thread.is_alive():
            error = error or "驱动线程未在退出时限内结束"
        elif getattr(driver, "background_alive", False):
            error = error or "行情存储任务未在退出时限内结束，资源释放尚未确认"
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
    parser.add_argument("--config", type=Path, help="指定配置文件；SCAN 显式指定时先同步规则，否则沿用游戏内规则")
    parser.add_argument("--installed-start", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--self-check", type=Path, metavar="REPORT", help="离线检查运行库、界面和插件资源，写入报告；不连接游戏")
    parser.add_argument("--check-connection", type=Path, metavar="REPORT", help="无缓存只读验证游戏连接，报告不含角色资料；不发送按键或执行交易")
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
        from wow_auction.package_check import run_self_check
        return run_self_check(args.self_check)
    if args.check_connection:
        from wow_auction.package_check import run_connection_check
        return run_connection_check(args.check_connection, args.game_exe)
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
        scan_config = args.command == "SCAN" and args.config is not None
        if scan_config and not args.config.is_file():
            raise ValidationError("指定的查价配置文件不存在，未更改游戏规则")
        default_gui = not cli and not args.config and not args.game_exe and args.wait_ready == 30
        args.config = args.config or ROOT / "config.json"
        frozen = getattr(sys, "frozen", False)
        if frozen:
            from wow_auction.windows_access import prepare_access, validate_data_dir
            validate_data_dir(ROOT)
            if not default_gui and not args.journal_state:
                ROOT.mkdir(exist_ok=True)
        config = load_config(args.config)
        if frozen and default_gui and not prepare_access(ROOT, config, standby=args.installed_start):
            return 1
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
            bridge = WindowsBridge(args.game_exe or resolve_game_exe(config.game_exe))
            bridge.wait_ready(args.wait_ready)
            journal = Journal(ROOT, rules=config.rules)

            def action_ready(snapshot):
                check_config_capabilities(snapshot, config)
                return True

            client = ProtocolClient(bridge, journal.snapshot, journal.event, ledger,
                                    action_ready=action_ready,
                                    on_prepare=lambda snapshot: journal.prepare(snapshot, config.rules))
            if args.probe:
                result = client.snapshot()
            elif args.step:
                result = client.step()
            elif args.cancel_new is not None:
                result = client.cancel_new(args.cancel_new)
            elif args.command == "RECHECK":
                result = client.recheck_pending()
            elif args.command == "SCAN":
                if scan_config:
                    def require_idle():
                        state = client.last_snapshot
                        if (state["running"] or state["runActive"] or state["runPaused"] or state["pending"]
                                or state["unknown"] or state["telemetry"]["marketBusy"] or state["telemetry"]["mailBusy"]
                                or state["phase"] not in {"idle", "wait", "error"}):
                            raise ValidationError("当前操作或本轮尚未结束，未开始查价")

                    before = client.command("CONFIG", config, require_config_ack=True, guard=require_idle)
                else:
                    before = client.snapshot()
                    if not before["running"] and not before["stateComplete"]:
                        before = client.full_snapshot()
                rules = {row["id"]: row["enabled"] for row in before["items"]}
                if scan_config and rules != {rule.itemId: rule.enabled for rule in config.rules}:
                    raise ValidationError("游戏已应用的规则与指定查价配置不一致，未开始查价")
                previous = {row["id"]: row["scanSeq"] for row in before["items"] if row["enabled"]}
                result = client.command("SCAN", guard=require_idle if scan_config else None)
                result = _wait_scan_result(result, client.snapshot, bridge.delay, previous)
                if not before["running"] and result["ah"] and not result["stateComplete"]:
                    result = client.full_snapshot()
                if (not result["ah"] or result["running"] != before["running"] or result["runPaused"]
                        or result["configRevision"] != before["configRevision"]):
                    raise ValidationError("查价期间拍卖行、运行状态或配置已改变，未采用不完整结果")
                if not before["running"]:
                    # A previous complete quote can remain visible after an interrupted read.
                    fresh = {row["id"] for row in result["items"] if row["enabled"] and row["complete"]
                             and row["scanSeq"] > previous.get(row["id"], 0)}
                    if (result["phase"] != "idle" or not result["stateComplete"] or fresh != previous.keys()
                            or result["itemTotal"] != len(rules) or len(result["items"]) != len(rules)
                            or {row["id"]: row["enabled"] for row in result["items"]} != rules):
                        raise ValidationError("本次查价未完成全部启用的物品，未采用旧行情")
            else:
                result = client.command(args.command, config, auction_id=args.auction_id,
                                        require_config_ack=args.command == "CONFIG")
            print(json.dumps(result, ensure_ascii=False))
        else:
            import tkinter as tk
            from wow_auction.release_session import UpgradeEvents, transfer_after_close
            standby = args.installed_start
            while True:
                root = tk.Tk()
                app = App(root, config, args.config, sys.modules[__name__], standby=standby)
                events = UpgradeEvents(app) if frozen else None
                try:
                    root.mainloop()
                finally:
                    if events:
                        events.close()
                if getattr(app, "admin_restart", False):
                    if not app.driver.close_succeeded:
                        raise ValidationError("助手未能确认安全退出，未申请管理员权限。")
                    from wow_auction.windows_access import relaunch_as_admin
                    controller_lock.close()
                    controller_lock = None
                    return 0 if relaunch_as_admin(standby=True) else 1
                if not app.transfer_request and not app.transfer_refused:
                    break
                if not transfer_after_close(ROOT, app.transfer_request):
                    return 1
                config = load_config(args.config)
                standby = True
        return 0
    except Exception as exc:
        message = str(exc) if isinstance(exc, (BridgeError, ValidationError, AccountingError)) else "程序错误，已停止输入；没有输出剪贴板或系统私密信息"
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
