"""Single-worker game lifecycle and daily restart clock."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import math
import os
import time

from wow_auction.config import restart_time_parts as parse_restart_time
from wow_auction.game_health import GameHangTimer, auction_visible, mailbox_in_use
# Keep the original import surface for existing diagnostic scripts.
from wow_auction.guardian_checkpoint import (
    GuardianError, GuardianStore, checkpoint, covers_rules, matches_process, matches_run, parse_guardian, restore_command,
    trade_signature, trade_signature_matches, verify_guardian_scope, verify_held_progress,
)
from wow_auction.bridge.launcher_bridge import LauncherCancelled, LauncherError
from wow_auction.validation import ValidationError


BEIJING = timezone(timedelta(hours=8))


def beijing_now():
    return datetime.now(BEIJING)


def restart_time_parts(value):
    try:
        return parse_restart_time(value)
    except ValidationError as exc:
        raise GuardianError(str(exc)) from None


class DailyRestart:
    def __init__(self):
        self.token = self.next_at = self.restart_at = None

    def due(self, token, enabled, now, last_daily="", restart_time="22:00"):
        if token is None or not enabled:
            self.token = self.next_at = self.restart_at = None
            return None
        if now.tzinfo is None:
            raise GuardianError("重启时间必须带时区")
        now = now.astimezone(BEIJING)
        selected = restart_time_parts(restart_time)
        if self.token != token or self.restart_at != selected:
            self.token, self.restart_at = token, selected
            self.next_at = now.replace(hour=selected[0], minute=selected[1], second=0, microsecond=0)
            if self.next_at <= now:
                self.next_at += timedelta(days=1)
            return None
        if now < self.next_at:
            return None
        day = self.next_at.date().isoformat()
        while self.next_at <= now:
            self.next_at += timedelta(days=1)
        return day if day > last_daily else None


class GameGuardian:
    def __init__(self, store, launcher, *, now=beijing_now, monotonic=time.monotonic):
        self.store, self.launcher = store, launcher
        self.now, self.monotonic = now, monotonic
        self.schedule = DailyRestart()
        self.ticket = None
        self.observed = None
        self.interrupted_action = None
        self.next_discovery = self.next_tick = 0
        self.message = ""
        self.retrying = False
        self.requested_generation = None
        self.hang_timer = GameHangTimer()
        self.reset_auction_timer()

    def reset_auction_timer(self):
        self.auction_token = self.auction_since = None

    def notify(self, driver, message):
        if message != self.message:
            self.message = message
            driver.notify(message)

    def cancel(self):
        self.ticket = None
        self.observed = None
        self.interrupted_action = None
        self.retrying = False
        self.next_tick = 0
        self.message = ""
        self.requested_generation = None
        self.schedule.due(None, False, self.now())
        self.hang_timer.reset()
        self.reset_auction_timer()

    def wait_to_retry(self, driver, reason):
        # Preserve the original ticket, including any close or resume already submitted.
        self.retrying = True
        self.next_tick = self.monotonic() + 5
        self.notify(driver, "游戏守护等待：" + reason)

    def retry_status(self):
        if not self.retrying:
            return ""
        seconds = max(0, math.ceil(self.next_tick - self.monotonic()))
        return f"{self.message} · {seconds} 秒后重试" if seconds else "游戏守护 · 正在重试"

    def request_restart(self, generation):
        if self.ticket is not None or self.requested_generation is not None:
            raise GuardianError("游戏守护已经在处理重启")
        self.requested_generation = generation
        self.next_tick = 0

    def begin_test(self, driver, restart=False):
        self.cancel()
        self.ticket = {"generation": driver.emergency.generation, "manual": True, "checkpoint": None,
            "mode": "test", "stage": "inspect" if restart else "launching",
            "identity": None, "requestedClose": False, "daily": None}

    def _remember_launcher(self):
        path = self.launcher.launcher_exe
        if path and path != self.store.state["launcher"]:
            self.store.update(launcher=path)

    def _learn_launcher(self):
        # Discover once while healthy, even on a first run where both apps might exit.
        if self.monotonic() < self.next_discovery:
            return
        self.next_discovery = self.monotonic() + 60
        try:
            if self.launcher.discover_launcher():
                self._remember_launcher()
        except LauncherCancelled:
            raise
        except LauncherError:
            pass  # Unavailable Battle.net must not interrupt a healthy game.

    def _unresponsive(self, identity, minutes):
        """True for a sustained hang, False for a responsive window, None while unproven."""
        try:
            unhealthy = self.launcher.probe_unresponsive(identity) if identity else None
        except LauncherCancelled:
            self.hang_timer.reset()
            raise
        except (OSError, RuntimeError):
            unhealthy = None
        self.hang_timer.observe(identity, unhealthy, True, self.monotonic(), hang_minutes=minutes)
        if unhealthy is False:
            return False
        return True if self.hang_timer.confirmed else None

    def _update_auction_deadline(self, driver, minutes):
        now = self.monotonic()
        token = (driver.active_generation, driver._run_id)
        if token != self.auction_token:
            self.auction_token, self.auction_since = token, now
        bridge = getattr(driver, "bridge", None)
        for seen in (getattr(bridge, "last_auction_at", None), getattr(bridge, "last_mailbox_at", None)):
            if seen is not None and self.auction_since < seen <= now:
                self.auction_since = seen
        return self.auction_since + minutes * 60

    def _begin_recovery(self, driver, config, identity, multiple, overdue):
        hung = self._unresponsive(identity, config.auction_timeout_minutes) if not multiple else False
        due = self.schedule.due((driver.active_generation, driver._run_id) if driver._run_id else None,
            config.daily_restart, self.now(), self.store.state["lastDaily"], config.daily_restart_time)
        forced = self.requested_generation is not None
        changed = bool(identity and self.observed and identity != self.observed and driver._run_id)
        if not (due or forced or overdue):
            # An explicit start may need a client in the first place. During
            # an established run, losing the process does not reset the clock.
            if self.observed and (not identity or multiple or changed):
                self.retrying = True
                self.next_tick = self.monotonic() + 2
                self.notify(driver, f"游戏守护 · 等待拍卖行恢复，连续 {config.auction_timeout_minutes} 分钟未检测到后重启")
                return
            if hung:
                hung = None
        if self.interrupted_action and identity and not (multiple or changed or hung):
            if hung is None:
                raise GuardianError("交易收尾期间连接中断，正在重新核验游戏进程")
            # The original client is still alive. Keep the existing stop settlement.
            raise self.interrupted_action
        if identity and not (multiple or changed or due or forced or overdue):
            self.observed = identity
            self.next_tick = self.monotonic() + 2
            self._learn_launcher()
            return
        saved = copy.deepcopy(self.store.state["checkpoint"]) if driver._run_id else None
        if driver._run_id and not matches_run(saved, driver._run_id, driver.active_generation, driver.config):
            self.hang_timer.reset()
            raise GuardianError("缺少当前轮次的可靠检查点，未重启或认领其他轮次")
        mode, stage = "exit", "launching"
        if multiple:
            mode, stage = "multiple", "closing_multiple"
        elif identity and not changed:
            if hung:
                self._check_hung_target(saved, identity, driver.config)
                mode, stage = "hung", "quiescing_hung"
            else:
                mode, stage = "planned" if due or forced else "auction", "quiescing"
        self.ticket = {"generation": driver.active_generation, "manual": False, "checkpoint": saved,
            "mode": mode, "stage": stage, "identity": identity or self.observed,
            "requestedClose": False, "daily": due}
        if self.interrupted_action:
            self.ticket["held"] = self.interrupted_action.held
            self.interrupted_action = None
        self.requested_generation = None
        if stage == "launching":
            driver._guardian_process_gone(self.ticket)

    def _check_hung_target(self, saved, identity, config):
        if not covers_rules(saved, config) or not matches_process(saved, identity):
            self.hang_timer.reset()
            raise GuardianError("缺少当前无响应进程的可靠完整检查点，未强制关闭游戏")

    def _group_hung(self, driver, ticket, item, identities, minutes):
        # A duplicate has no trading checkpoint of its own. Track it only after
        # a verified normal close, and never apply its state to the original run.
        timers = ticket.setdefault("groupTimers", {})
        key = item.pid, item.creation_time
        timer = timers.setdefault(key, GameHangTimer())
        try:
            unhealthy = self.launcher.probe_unresponsive(item, group=identities)
            timer.observe(item, unhealthy, True, self.monotonic(), hang_minutes=minutes)
            if not timer.confirmed or not self.launcher.preflight_group(identities):
                return False
            saved = ticket["checkpoint"]
            process = saved.get("process") or {}
            if (not process or not covers_rules(saved, driver.config)
                    or os.path.normcase(process.get("path", "")) != os.path.normcase(item.path)):
                raise GuardianError("多开恢复缺少原轮完整检查点，未强制关闭游戏")
            if not self.launcher.probe_unresponsive(item, group=identities):
                timer.reset()
                return False
            if key == (process["pid"], process["creation"]) and not ticket.get("held") and not ticket.get("hungQuiesced"):
                ticket["identity"] = item
                driver._guardian_quiesce_hung(ticket)
            self.launcher.force_close_hung(item, group=identities)
            timer.reset()
            return True
        except (OSError, RuntimeError):
            timer.reset()
            raise

    def _closing_multiple(self, driver, ticket, identities, minutes):
        self.notify(driver, "游戏守护 · 检测到多开，正在关闭全部无限客户端")
        now = self.monotonic()
        keys = {(item.pid, item.creation_time) for item in identities}
        for name in ("closeRequests", "groupTimers"):
            ticket[name] = {key: value for key, value in ticket.get(name, {}).items() if key in keys}
        requested = ticket["closeRequests"]
        pending = []
        failure = None
        for item in identities:
            key = item.pid, item.creation_time
            if requested.get(key) == math.inf:
                continue
            if key in requested and ticket["checkpoint"] and not ticket["manual"]:
                try:
                    if self._group_hung(driver, ticket, item, identities, minutes):
                        requested[key] = math.inf
                        continue
                except LauncherCancelled:
                    raise
                except LauncherError as exc:
                    failure = exc
            if requested.get(key, 0) <= now:
                pending.append(item)
        if not pending:
            if failure:
                raise failure
            return
        if not self.launcher.preflight_group(identities):
            return
        self._remember_launcher()
        for item in pending:
            try:
                self.launcher.request_group_close(item, identities)
                requested[item.pid, item.creation_time] = self.monotonic() + 30
            except LauncherCancelled:
                raise
            except LauncherError as exc:
                failure = exc
        if failure:
            raise failure

    def _close_missing_auction(self, driver, ticket, identity, minutes, *, loading=False):
        """A responsive reconnect or character screen has no add-on to acknowledge HOLD."""
        saved = ticket["checkpoint"]
        current = driver._guardian_auction_snapshot()
        if current and (loading or not ticket.get("holdRequired")):
            starting = driver._starting
            late_start = (not loading and not saved and starting and starting["submitted"]
                          and current["runStartRequest"] == starting["request"] and current["runId"])
            if auction_visible(current) or mailbox_in_use(current) or late_start:
                self.auction_since = self.monotonic()
                if not loading and ticket["mode"] == "auction":
                    self.ticket = None
                return False
        if driver._run_id:
            if (not matches_run(saved, driver._run_id, driver.active_generation, driver.config)
                    or not covers_rules(saved, driver.config)
                    or not loading and not matches_process(saved, identity)
                    or loading and os.path.normcase((saved.get("process") or {}).get("path", "")) != os.path.normcase(identity.path)):
                raise GuardianError("未确认原轮进度或游戏进程，未重启游戏")
        elif not driver._starting or driver._starting["submitted"] or driver.ledger.state["pending"] is not None:
            raise GuardianError("开始回执或原交易尚未确认，未重启游戏")

        if current:
            if saved:
                verify_guardian_scope(current, saved)
            if loading or not saved:
                if (current["running"] or current["transaction"]
                        or current.get("pendingTx") or current.get("unknown")):
                    raise GuardianError("当前客户端还有运行或交易，未重启游戏")
                if current["runActive"]:
                    # HOLD survives logout as an active but paused run on the replacement.
                    if (not saved or not ticket.get("held") or not current.get("runPaused")
                            or current["runId"] != saved["runId"] or current["runStartRequest"] != saved["startRequest"]
                            or current.get("pending") or current.get("execution", {}).get("draining")):
                        raise GuardianError("未确认是守护暂停的原轮，未重启游戏")
                    verify_held_progress(current, saved)
                    driver.ledger.check_run(current)
            elif current["runId"] != saved["runId"] or current["runStartRequest"] != saved["startRequest"]:
                raise GuardianError("当前客户端与原轮不匹配，未重启游戏")

        self.notify(driver, f"游戏守护 · 连续 {minutes} 分钟未检测到拍卖行，核验战网并重启游戏")
        if not self.launcher.preflight():
            return True
        self._remember_launcher()
        if driver._guardian_cancelled():
            self.cancel()
            return False
        if (current or ticket.get("holdRequired")) and saved and not loading:
            # A live add-on must settle normally. Never bypass a failed receipt.
            ticket["holdRequired"] = True
            driver._guardian_quiesce(ticket)
            ticket["stage"] = "closing"
        if driver._guardian_cancelled():
            self.cancel()
            return False
        if not loading and ticket["daily"]:
            self.store.update(lastDaily=ticket["daily"])
        self.launcher.request_close(identity)
        if loading:
            ticket["retryLoadCloseAt"] = self.monotonic() + 30
        else:
            ticket.update(stage="closing", requestedClose=True, retryCloseAt=self.monotonic() + 30)
        return True

    def _close(self, driver, ticket, minutes, overdue):
        identity = ticket["identity"]
        if ticket["stage"] == "closing_hung" and ticket["requestedClose"]:
            return True
        # A planned HOLD can itself be blocked by an unresponsive game.
        hung = not ticket["manual"] and self._unresponsive(identity, minutes)
        if ticket["stage"] in ("quiescing_hung", "closing_hung"):
            if not hung:
                return self._defer_hung_close(driver, ticket, hung)
        elif hung:
            self._check_hung_target(ticket["checkpoint"], identity, driver.config)
            ticket.update(stage="quiescing_hung", requestedClose=False)
        if ticket["stage"] == "closing" and ticket["mode"] == "auction" and not ticket.get("held"):
            if self.monotonic() < ticket.get("retryCloseAt", 0):
                return True
            return self._close_missing_auction(driver, ticket, identity, minutes)
        if ticket["stage"] == "quiescing":
            if ticket["mode"] == "auction" or overdue and hung is False:
                if self._close_missing_auction(driver, ticket, identity, minutes):
                    return True
                if self.ticket is None:
                    return False
            self.notify(driver, "守护重启：正在保留本轮并确认已发出的操作")
            driver._guardian_quiesce(ticket)
            ticket["stage"] = "closing"
        if ticket["requestedClose"] and self.monotonic() < ticket["retryCloseAt"]:
            return True
        self.notify(driver, "游戏守护 · 关闭前核验战网和无限版入口")
        if not self.launcher.preflight():
            return True
        self._remember_launcher()
        if ticket["stage"] == "quiescing_hung":
            if not ticket.get("held") and not ticket.get("hungQuiesced"):
                # Launcher checks can take time. Revalidate before archiving a pending order.
                confirmed = self._unresponsive(identity, minutes)
                if not confirmed:
                    return self._defer_hung_close(driver, ticket, confirmed)
                self.notify(driver, f"游戏持续无响应 {minutes} 分钟 · 正在保留原轮进度")
                driver._guardian_quiesce_hung(ticket)
            ticket["stage"] = "closing_hung"
        if ticket["daily"] and ticket["mode"] == "planned":
            self.store.update(lastDaily=ticket["daily"])
        if hung:
            self.notify(driver, "游戏持续无响应：正在关闭已核验进程，等待其退出")
            confirmed = self._force_if_hung(identity, minutes)
            if not confirmed:
                return self._defer_hung_close(driver, ticket, confirmed)
        else:
            self.notify(driver, "游戏守护：正在正常关闭游戏，等待保存完成")
            self.launcher.request_close(identity)
            ticket["retryCloseAt"] = self.monotonic() + 30
        ticket["requestedClose"] = True
        return True

    def _force_if_hung(self, identity, minutes):
        confirmed = self._unresponsive(identity, minutes)
        if confirmed:
            try:
                self.launcher.force_close_hung(identity)
            except (OSError, RuntimeError):
                # The native final check may have seen recovery or an identity change.
                self.hang_timer.reset()
                raise
        return confirmed

    def _defer_hung_close(self, driver, ticket, confirmed):
        if confirmed is None:
            self.notify(driver, "游戏无响应检测已中断，等待重新确认")
            return True
        self.notify(driver, "游戏已恢复响应，未执行强制关闭")
        if ticket["mode"] in ("planned", "auction"):
            ticket.update(stage="closing" if ticket.get("held") else "quiescing",
                          requestedClose="retryCloseAt" in ticket)
            return True
        self.ticket = None
        self.next_tick = self.monotonic() + 2
        return False

    def _loading_hung(self, driver, ticket, identity, minutes, *, overdue=True):
        # Before RESUME, only the replacement launched by this ticket can be
        # restarted without a checkpoint from its own (not yet loaded) session.
        if not ticket.get("launchedHere") or (ticket.get("resume") or {}).get("submitted"):
            return False
        if ticket.get("closingLoad"):
            return True
        if not self._unresponsive(identity, minutes) or not overdue:
            return False
        self.notify(driver, "游戏加载持续无响应 · 核验战网并重启")
        if self.launcher.preflight():
            self._remember_launcher()
            if self._force_if_hung(identity, minutes):
                ticket["closingLoad"] = True
        return True

    def tick(self, driver, *, manual=False):
        generation = driver.emergency.generation if manual else driver.active_generation
        config = getattr(driver, "desired_config", driver.config)
        if (driver._guardian_cancelled() or not manual and not config.auto_reentry
                or self.ticket is not None and self.ticket.get("generation") != generation):
            self.cancel()
            return False
        if self.requested_generation != generation:
            self.requested_generation = None
        if self.monotonic() < self.next_tick:
            return self.retrying or self.ticket is not None
        self.retrying = False
        self.next_tick = self.monotonic() + .5
        try:
            identities = self.launcher.probe_game()
            identity = identities[0] if len(identities) == 1 else None
            windows = self.launcher.probe_game_windows(identity) if identity else None
            multiple = len(identities) > 1 or windows == "multiple"
        except Exception:
            self.hang_timer.reset()
            if self.ticket is not None:
                self.ticket.pop("groupTimers", None)
            raise
        if driver._guardian_cancelled():
            self.cancel()
            return False
        if windows == "dialog":
            # A game-owned Windows notice is separate from an in-game overlay.
            # Handle it before timeout checks and give the game a fresh deadline.
            self.hang_timer.reset()
            self.reset_auction_timer()
            step = self.launcher.confirm_game_notice(identity)
            self.retrying = True
            self.next_tick = self.monotonic() + 2
            self.notify(driver, "游戏守护：" + step.message)
            return True
        minutes = config.auction_timeout_minutes
        deadline = None if manual else self._update_auction_deadline(driver, minutes)
        overdue = deadline is not None and self.monotonic() >= deadline
        if self.ticket is None:
            self._begin_recovery(driver, config, identity, multiple, overdue)
            if self.ticket is None:
                if deadline is not None and not overdue:
                    self.next_tick = min(self.next_tick, deadline)
                return self.retrying
        ticket = self.ticket
        if multiple:
            self.hang_timer.reset()
            ticket.pop("launchedHere", None)
            ticket["stage"] = "closing_multiple"
            ticket["group"] = tuple(identities)
        if ticket["stage"] == "inspect":
            ticket.update(identity=identity, stage="closing" if identity else "launching")
        if ticket["stage"] == "closing_multiple" and (multiple or identity in ticket["group"]):
            self._closing_multiple(driver, ticket, identities, minutes)
            return True
        if ticket["stage"] != "launching":
            if identity and identity == ticket["identity"]:
                return self._close(driver, ticket, minutes, overdue)
            driver._guardian_process_gone(ticket)
            ticket["stage"] = "launching"
        if ticket.get("recoveringProcess") and identity != ticket["recoveringProcess"]:
            if (not manual and not identity and not overdue and ticket.get("launchedHere")
                    and not ticket.get("closingLoad") and not ticket.get("retryLoadCloseAt")):
                self.notify(driver, "游戏守护 · 加载中游戏已退出，等待拍卖行超时后重新启动")
                return True
            # A second exit invalidates only receipts from that process, never the run.
            for key in ("gone", "recoveringProcess", "resume", "restore", "launchedHere", "closingLoad", "retryLoadCloseAt"):
                ticket.pop(key, None)
            self.hang_timer.reset()
            driver._guardian_process_gone(ticket)
        if identity and ticket.get("recoveringProcess") == identity:
            if self._loading_hung(driver, ticket, identity, minutes, overdue=overdue):
                return True
            if self.monotonic() < ticket.get("retryLoadCloseAt", 0):
                return True
            if (overdue and ticket.get("launchedHere") and not (ticket.get("resume") or {}).get("submitted")
                    and self._close_missing_auction(driver, ticket, identity, minutes, loading=True)):
                return True
            if driver._guardian_cancelled():
                return False
        step = self.launcher.ensure_started()
        self._remember_launcher()
        if step.stage == "launch_requested":
            ticket["launchedHere"] = True
        if step.stage == "launcher_missing":
            self.wait_to_retry(driver, step.message)
            return True
        self.notify(driver, "游戏守护：" + step.message)
        if step.stage != "running":
            return True
        if step.identities[0] != ticket.get("recoveringProcess") and not manual:
            self.reset_auction_timer()
            self._update_auction_deadline(driver, minutes)
        ticket["recoveringProcess"] = step.identities[0]
        if driver._guardian_recover(ticket) and not driver._guardian_cancelled():
            self.observed = step.identities[0]
            self.ticket = None
            self.hang_timer.reset()
            self.reset_auction_timer()
            self.notify(driver, "游戏守护恢复完成；未启动交易" if manual else "游戏守护恢复完成，继续原本轮拍卖")
        return True
