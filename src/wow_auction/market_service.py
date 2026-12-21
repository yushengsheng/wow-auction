"""Bounded full-market transport, owned by the existing desktop worker."""
from __future__ import annotations

import copy
import math
import threading
import time
import uuid

from wow_auction.storage.auction_market import MarketWriteCancelled
from wow_auction.bridge.winbridge import InputBusy, SnapshotUnavailable, BridgeTimeout


PAGE_SIZE = 256
STATES = {"idle", "queued", "scanning", "complete", "error", "cancelled", "cooldown"}


class MarketPending(RuntimeError):
    """A helper request must wait for the optional market lease to release."""


class MarketSessionChanged(ValueError):
    """A read-only capture crossed a plugin reload and must be restarted."""


class _StorageTask:
    def __init__(self, kind, function, stop_events=()):
        self.kind, self.function = kind, function
        self.stop_events = stop_events
        self.cancelled, self.done = threading.Event(), threading.Event()
        self.result = self.error = None
        self.deadline = time.monotonic() + 30
        self.thread = threading.Thread(target=self._run, name="auction-market-storage", daemon=True)

    def is_cancelled(self):
        if any(event.is_set() for event in self.stop_events):
            self.cancelled.set()
        return self.cancelled.is_set() or time.monotonic() >= self.deadline

    def _run(self):
        try:
            self.result = self.function(self.is_cancelled)
        except BaseException as exc:
            self.error = exc
        finally:
            self.done.set()


def parse_market_export(value):
    """Validate the optional market lane independently of trading telemetry."""
    if value is None:
        return None
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] not in (1, 2):
        raise ValueError("全市场行情协议版本无效")
    status = value.get("status")
    if not isinstance(status, str) or status not in STATES:
        raise ValueError("全市场行情状态无效")
    result = {"version": value["version"], "status": status}
    released = value.get("queryReleased", False)
    if type(released) is not bool:
        raise ValueError("全市场查询释放标记无效")
    result["queryReleased"] = released
    for key, limit in (("scanId", 64), ("marketKey", 512), ("marketLabel", 512), ("error", 1024)):
        text = value.get(key, "")
        if not isinstance(text, str) or len(text) > limit or any(ord(c) < 32 for c in text):
            raise ValueError("全市场行情标记无效")
        result[key] = text
    if result["scanId"] and (not result["scanId"].isascii() or not all(c.isalnum() or c in "_-" for c in result["scanId"])):
        raise ValueError("全市场采集标记无效")
    for key, maximum in (("observedAt", 10**12), ("itemCount", 100_000), ("rowCount", 2_000_000),
                         ("page", 100_000), ("pageCount", 100_000)):
        number = value.get(key, 0)
        if type(number) is not int or not 0 <= number <= maximum:
            raise ValueError("全市场行情计数无效")
        result[key] = number
    retry = value.get("retryAfter", 0)
    if type(retry) not in (int, float) or not 0 <= retry <= 86400 or not math.isfinite(retry):
        raise ValueError("全市场冷却时间无效")
    result["retryAfter"] = retry
    for key, maximum in (("processedRows", 2_000_000), ("missingRows", 2_000_000), ("loadRequests", 300_000),
                         ("nameMissing", 100_000)):
        count = value.get(key, 0)
        if type(count) is not int or not 0 <= count <= maximum:
            raise ValueError("全市场读取进度无效")
        result[key] = count
    stage = value.get("readStage", "")
    if not isinstance(stage, str) or stage not in {"", "idle", "waiting", "reading", "loading", "complete"}:
        raise ValueError("全市场读取阶段无效")
    result["readStage"] = stage
    items = value.get("items", [])
    if not isinstance(items, list) or len(items) > PAGE_SIZE:
        raise ValueError("全市场传输分页超过上限")
    result["items"] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("全市场物品无效")
        item_id, name, price = item.get("itemId"), item.get("name", ""), item.get("price")
        if (type(item_id) is not int or not 1 <= item_id <= 2**31 - 1 or not isinstance(name, str)
                or len(name) > 512 or any(ord(c) < 32 for c in name)
                or price is None and value["version"] == 1
                or price is not None and (type(price) not in (int, float)
                    or not 0 < price <= 10**15 or not math.isfinite(price))):
            raise ValueError("全市场物品价格或名称无效")
        row = {"itemId": item_id, "name": name, "price": price}
        if value["version"] == 2:
            quantity = item.get("quantity")
            if type(quantity) is not int or not 1 <= quantity <= 2**53 - 1:
                raise ValueError("全市场在售数量无效")
            row["quantity"] = quantity
        result["items"].append(row)
    if status == "complete":
        count = result["itemCount"]
        pages = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
        if (not result["scanId"] or not result["marketKey"] or result["observedAt"] <= 0
                or result["pageCount"] != pages or result["page"] > pages):
            raise ValueError("全市场完整快照清单无效")
        expected = min(PAGE_SIZE, count - (result["page"] - 1) * PAGE_SIZE) if result["page"] else 0
        if len(result["items"]) != expected:
            raise ValueError("全市场分页条目不完整")
    elif result["items"]:
        raise ValueError("未完成采集不得携带行情结果")
    return result


class MarketService:
    """One existing input worker and at most one cancellable storage task."""

    def __init__(self, store, *, clock=time.time, monotonic=time.monotonic):
        self.store, self.clock, self.monotonic = store, clock, monotonic
        self.lock = threading.RLock()
        self.cancelled = threading.Event()
        self.forced = threading.Event()
        self.scan = None
        self._storage = self._pending_commit = None
        self._closed = False
        self._stop_events = ()
        self.releasing = False
        self.next_poll = self.next_attempt = self.next_prune = 0.0
        self._suspended = False
        self._settings_ready = False
        self._revision = 0
        self._session_retries = 0
        self._status = {"state": "idle", "message": "", "enabled": True,
                        "intervalMinutes": 30, "lastCapture": 0, "nextDue": 0, "marketKey": "",
                        "marketLabel": "", "progress": {}, "revision": 0}
        try:
            self._status.update(store.settings())
            self._status.update(store.status())
            self._settings_ready = True
        except Exception:
            self._status.update(enabled=False, state="error", message="行情设置尚未读到，自动采集等待；助手交易继续运行")
            self.next_attempt = self.monotonic() + 30
        self._due()

    def _due(self):
        captured = self._status.get("lastCapture", 0)
        self._status["nextDue"] = captured + self._status["intervalMinutes"] * 60 if captured else 0

    def status(self):
        with self.lock:
            status = copy.deepcopy(self._status)
            remaining = self.next_attempt - self.monotonic()
            if status["state"] == "stopped" or not status["enabled"] and not self.forced.is_set():
                status["nextDue"] = 0
            elif remaining > 0:
                status["nextDue"] = max(status["nextDue"], self.clock() + remaining)
            return status

    def _set(self, state, message, **extra):
        with self.lock:
            self._status.update(state=state, message=message,
                                queryReleased=bool(self.scan and self.scan.get("queryReleased")), **extra)

    def _issue(self, driver, kind, code, error=None):
        scan = self.scan or {}
        detail = {"reason": code, "errorType": type(error).__name__ if error is not None else "",
                  "stage": self._status.get("state", ""), "page": scan.get("page", 0),
                  "retry": scan.get("transferRetries", 0), "queryReleased": bool(scan.get("queryReleased")),
                  "at": self.clock()}
        with self.lock:
            self._status["lastIssue"] = dict(detail)
        event = getattr(driver, "_on_event", None)
        if callable(event):
            try:
                event(kind, detail)
            except Exception:
                pass  # Optional diagnostics must not stop the trading worker.

    def _defer_transfer(self, driver, error, monotonic):
        scan = self.scan
        if (not isinstance(error, (InputBusy, SnapshotUnavailable, BridgeTimeout)) or scan is None
                or not scan.get("signature") or not scan.get("queryReleased") or self.releasing
                or scan.get("received") or self._pending_commit is not None
                or scan.get("cancelled") or self.cancelled.is_set() or driver.stop.is_set()
                or driver.shutdown.is_set() or driver.paused or self._closed
                or monotonic - scan["started"] >= 900):
            return False
        consecutive, total = scan.get("pageRetries", 0), scan.get("transferRetries", 0)
        if consecutive >= 3 or total >= 6:
            return False
        scan["pageRetries"], scan["transferRetries"] = consecutive + 1, total + 1
        self.next_poll = monotonic + min(4, 2**consecutive)
        self._set("transferring", f"行情已完整封存；传输暂时等待，稍后重读第 {scan['page']} 页（{consecutive + 1}/3）",
                  transferRetries=total + 1, progress={})
        if not consecutive:
            self._issue(driver, "market_transfer_wait", "transient_cached_page", error)
        return True

    def configure(self, enabled, interval_minutes):
        self.store.set_settings(enabled, interval_minutes)
        with self.lock:
            if self._closed:
                return
            self._status.update(enabled=bool(enabled), intervalMinutes=int(interval_minutes))
            self._settings_ready = True
            self._due()
            if not enabled:
                self.cancelled.set()
                self._cancel_storage()
            self.next_attempt = 0

    def trigger(self):
        with self.lock:
            if self._closed:
                return
            self.cancelled.clear()
            self.forced.set()
            self.next_attempt = self.next_poll = 0
            self._session_retries = 0

    def cancel(self):
        self.cancelled.set()
        self.forced.clear()
        self._cancel_storage()

    def _cancel_storage(self):
        with self.lock:
            self._pending_commit = None
            if self.scan is not None:
                self.scan["cancelled"] = True
            if self._storage is not None:
                self._storage.cancelled.set()

    def request_close(self):
        """Cancel immediately; the resource owner waits outside the Tk thread."""
        with self.lock:
            self._closed = True
            self.cancel()

    @property
    def collection_in_progress(self):
        """A released auction query may still have pages or a pending database write."""
        with self.lock:
            return (self.scan is not None or self._pending_commit is not None
                    or self._storage is not None and self._storage.kind == "commit")

    @property
    def storage_alive(self):
        with self.lock:
            return self._storage is not None and self._storage.thread.is_alive()

    def close(self):
        self.request_close()
        with self.lock:
            task = self._storage
        if task is not None:
            task.thread.join(3)

    def _start_storage(self, kind, function):
        with self.lock:
            if self._closed or self._storage is not None or self.cancelled.is_set() or self._suspended:
                return False
            task = _StorageTask(kind, function, self._stop_events)
            self._storage = task
            task.thread.start()
            return True

    def _collect_storage(self, driver):
        with self.lock:
            task = self._storage
            if task is None or not task.done.is_set():
                return
            self._storage = None
            # A stop can arrive after SQLite committed but before this worker polls.
            if task.kind == "commit" and task.error is None:
                self._revision += 1
                self._status.update(task.result, revision=self._revision)
                self._due()
            if (task.cancelled.is_set() or self.cancelled.is_set() or self._closed or driver.stop.is_set() or driver.shutdown.is_set()
                    or driver.paused or self._suspended):
                return
            if task.error is not None:
                if not isinstance(task.error, MarketWriteCancelled):
                    self._issue(driver, "market_storage_error", "storage_" + task.kind, task.error)
                if isinstance(task.error, MarketWriteCancelled):
                    message = "行情存储已取消或超过等待上限；历史保留，助手继续运行"
                else:
                    message = "行情历史维护暂未完成；助手继续运行" if task.kind == "prune" else "行情入库失败；已有历史保留，助手继续运行"
                if task.kind != "prune" or self.scan is None:
                    self._set("error", message, progress={})
                if task.kind == "prune":
                    return
                self.next_attempt = self.monotonic() + max(60, self._status["intervalMinutes"] * 60)
                self.forced.clear()
            elif task.kind == "commit":
                self._session_retries = 0
                message = "完整行情已保存；助手已在快照生成后恢复运行"
                if self._status.get("transferRetries", 0):
                    message += f"；本轮传输已自动恢复 {self._status['transferRetries']} 次"
                self._set("complete", message, progress={})
                self.next_attempt = self.monotonic() + 1
                self.forced.clear()

    def _start_pending_commit(self):
        with self.lock:
            payload = self._pending_commit
            if payload is None:
                return
            if self._start_storage("commit", lambda cancelled: self.store.commit_snapshot(**payload, cancelled=cancelled)):
                self._pending_commit = None
                self._set("saving", "完整行情正在后台入库；助手正常运行", progress={})

    def stopped(self):
        self._cancel_storage()
        self.scan = None
        self.releasing = False
        self.forced.clear()
        self.cancelled.clear()
        self._suspended = True
        self._set("stopped", "暂停／结束／F12 已停止自动行情；继续助手或明确点击立即采集后恢复", progress={})

    def _release(self, driver):
        if self.scan is None:
            return
        scan = self.scan
        current = driver.client.market_snapshot()
        if current["session"] == scan["session"]:
            exported = current.get("auctionMarket") or {}
            if exported.get("scanId") == scan["id"] and exported.get("status") in {"queued", "scanning", "complete"}:
                driver.client.market_command("MARKETEND", scan_id=scan["id"], expected_session=scan["session"])
        self.scan = None

    def before_job(self, driver):
        if self.scan and self.scan.get("queryReleased") and not self.scan.get("cancelled"):
            return
        if self.scan:
            try:
                current = driver.client.market_snapshot()
                exported = current.get("auctionMarket") or {}
                if (current["session"] == self.scan["session"] and exported.get("scanId") == self.scan["id"]
                        and exported.get("queryReleased") and not self.scan.get("cancelled")):
                    self.scan["queryReleased"] = True
                    return
                self._release(driver)
                self.releasing = False
            except Exception as exc:
                self.releasing = True
                self.next_poll = self.monotonic() + 1
                self._set("releasing", "行情释放尚待确认；已取消本次助手请求，原策略保留")
                raise MarketPending("行情正在释放，请稍后重试本次操作；原助手轮次保持") from exc

    def _finish(self, driver, exported):
        scan = self.scan
        count, pages = exported["itemCount"], exported["pageCount"]
        signature = tuple(exported[key] for key in ("version", "marketKey", "marketLabel", "observedAt", "itemCount", "rowCount", "pageCount"))
        if scan.get("signature") not in (None, signature):
            raise ValueError("全市场清单在分页传输中改变，已丢弃本次结果")
        scan["signature"] = signature
        page = scan["page"]
        if page <= pages:
            result = driver.client.market_command("MARKETPAGE", scan_id=scan["id"], page=page, expected_session=scan["session"])
            if result["session"] != scan["session"]:
                raise MarketSessionChanged("游戏会话改变，已丢弃未完成行情")
            data = result.get("auctionMarket") or {}
            if (data.get("status") != "complete" or data.get("scanId") != scan["id"] or data.get("page") != page
                    or tuple(data.get(key) for key in ("version", "marketKey", "marketLabel", "observedAt", "itemCount", "rowCount", "pageCount")) != signature):
                raise ValueError("全市场分页未匹配完整清单，已丢弃本次结果")
            for item in data["items"]:
                if item["itemId"] in scan["ids"]:
                    raise ValueError("全市场分页包含重复物品，已丢弃本次结果")
                scan["ids"].add(item["itemId"])
            scan["items"].extend(data["items"])
            if scan.get("pageRetries"):
                self._issue(driver, "market_transfer_recovered", "cached_page_received")
                scan["pageRetries"] = 0
            scan["page"] += 1
            self._set("transferring", "正在接收全市场数据", progress={"page": page, "totalPages": pages, "rows": exported["rowCount"]})
            if page < pages:
                return not scan.get("queryReleased", False)
        if len(scan["items"]) != count:
            raise ValueError("全市场条目数未齐，未写入历史")
        with self.lock:
            if (self.cancelled.is_set() or self._closed or self._suspended
                    or driver.stop.is_set() or driver.shutdown.is_set() or driver.paused):
                scan["cancelled"] = True
                return False
            self._pending_commit = dict(scan_id=scan["id"], market_key=exported["marketKey"],
                market_label=exported["marketLabel"], observed_at=exported["observedAt"],
                items=scan["items"], row_count=exported["rowCount"])
            if exported["version"] >= 2:
                self._pending_commit["quantity_known"] = True
        scan["received"] = True
        self.forced.clear()
        self._release(driver)
        self._start_pending_commit()
        return False

    def _advance(self, driver):
        now, monotonic = self.clock(), self.monotonic()
        if driver.stop.is_set() or driver.shutdown.is_set() or driver.paused:
            self.stopped()
            return False
        if self._closed:
            return False
        if self._suspended:
            self._suspended = False
            self.next_attempt = 0
        if self.cancelled.is_set() or self.scan and self.scan.get("cancelled") and not self.releasing:
            self._cancel_storage()
            self.cancelled.clear()
            try:
                self._release(driver)
            except Exception:
                self.releasing = self.scan is not None
                self.next_poll = monotonic + 3
                self._set("releasing", "本次行情已取消，正在确认缓存释放；原策略保留", progress={})
                return bool(self.scan and not self.scan.get("queryReleased"))
            self.releasing = False
            self.next_attempt = monotonic if self.forced.is_set() else monotonic + self._status["intervalMinutes"] * 60
            self._set("cancelled", "本次行情采集已取消；助手继续原策略", progress={})
            return False
        if self.releasing and self.scan:
            if monotonic < self.next_poll:
                return not self.scan.get("queryReleased", False)
            self.next_poll = monotonic + 3
            try:
                self._release(driver)
            except Exception:
                if monotonic - self.scan["started"] < 905:
                    self._set("releasing", "正在等候行情通道释放；手动输入结束后继续，游戏侧有超时保护")
                    return not self.scan.get("queryReleased", False)
                self.scan = None
            self.releasing = False
            if self._pending_commit is not None:
                self._start_pending_commit()
                return False
            self.next_attempt = monotonic if self.forced.is_set() else monotonic + max(60, self._status["intervalMinutes"] * 60)
            self._set("cancelled", "本次行情已跳过，通道释放后助手重新核价继续", progress={})
            return False
        if self._pending_commit is not None:
            self._start_pending_commit()
            return False
        if self._storage is not None and self._storage.kind == "commit":
            return False
        if not self._settings_ready and not self.forced.is_set():
            if monotonic < self.next_attempt:
                return False
            try:
                settings, status = self.store.settings(), self.store.status()
            except Exception:
                self.next_attempt = monotonic + 30
                self._set("error", "行情设置仍未读到，自动采集等待；助手交易继续运行")
                return False
            with self.lock:
                self._status.update(settings)
                self._status.update(status)
                self._settings_ready = True
                self._due()
        if not self.scan:
            if not self.forced.is_set() and (not self._status["enabled"] or now < self._status["nextDue"]):
                return False
            if monotonic < self.next_attempt:
                return False
        elif monotonic - self.scan["started"] > 900:
            raise ValueError("全市场采集与传输超过等待上限，未完成数据不入库")
        if monotonic < self.next_poll:
            return bool(self.scan and not self.scan.get("queryReleased") and self._status["state"] != "queued")
        self.next_poll = monotonic + 0.5
        driver._ensure_bridge(driver.config)
        driver.bridge.assert_ready()
        current = driver.client.market_snapshot()
        if self.scan and current["session"] != self.scan["session"]:
            self.scan = None
            raise MarketSessionChanged("游戏会话改变，已丢弃未完成行情")
        exported = current.get("auctionMarket")
        if exported is None or current.get("telemetry", {}).get("marketVersion") != 1:
            self._set("upgrade", "全市场行情需要更新和平插件并 /reload；现有助手不受影响")
            self.next_attempt = monotonic + 30
            self.forced.clear()
            return False
        if self.scan and exported.get("queryReleased"):
            self.scan["queryReleased"] = True
        released = bool(self.scan and self.scan.get("queryReleased"))
        if current.get("runPaused"):
            self._set("stopped", "本轮已暂停，请先继续助手；不会自动恢复查询")
            self.next_attempt = monotonic + 5
            return False
        if not current["ah"] and not released:
            if self.scan:
                self._release(driver)
            self._set("waiting_ah", "等待打开拍卖行；关闭期间不采集，历史仍可查看")
            self.next_attempt = monotonic + 3
            return False
        if not self.scan:
            if current.get("transaction") or current.get("unknown") or current.get("pending") == "confirm" or driver.ledger.state.get("pending"):
                self._set("waiting_helper", "等待助手当前交易确认完毕，再独占采集全市场")
                return False
            if exported.get("status") in {"queued", "scanning", "complete"}:
                self._set("waiting_helper", "游戏侧已有全市场任务，等待通道释放")
                self.next_attempt = monotonic + 3
                return not exported.get("queryReleased", False)
            token = uuid.uuid4().hex
            self.scan = {"id": token, "session": current["session"], "started": monotonic, "page": 1, "items": [], "ids": set()}
            with self.lock:
                self._status["transferRetries"] = 0
            self._set("scanning", "正在请求全市场行情", progress={})
            result = driver.client.market_command("MARKETSTART", request_id=token, expected_session=current["session"])
            if result["session"] != self.scan["session"]:
                raise MarketSessionChanged("采集请求回执来自其他游戏会话")
            exported = result.get("auctionMarket") or {}
        if exported.get("scanId") != self.scan["id"]:
            raise ValueError("全市场采集回执不匹配，已丢弃本次结果")
        state = exported.get("status")
        if state == "complete":
            return self._finish(driver, exported)
        if state == "cooldown":
            retry = max(15, exported.get("retryAfter", 900))
            self.scan = None
            self.forced.clear()
            self.next_attempt = monotonic + retry
            self._set("cooldown", f"全市场接口冷却中，约 {math.ceil(retry / 60)} 分钟后重试", nextDue=now + retry)
            return False
        if state in {"error", "cancelled", "idle"}:
            raise ValueError(exported.get("error") or "本次全市场采集未完成，保留已有历史")
        rows, processed, missing = (exported.get(key, 0) for key in ("rowCount", "processedRows", "missingRows"))
        message = "等待助手已发请求结束后采集"
        if state != "queued":
            if exported.get("nameMissing", 0) and exported.get("readStage") == "loading" and not missing:
                message = f"价格已读取完整，正在补齐 {exported['nameMissing']:,} 种物品名称；助手暂候"
            elif exported.get("readStage") == "loading":
                message = f"正在补齐挂单价格数据：已读取 {processed:,}/{rows:,} 条，待补 {missing:,} 条；助手暂候"
            elif rows:
                message = f"正在读取全市场 {processed:,}/{rows:,} 条挂单；助手暂候"
            else:
                message = "正在等待服务器全市场数据；助手暂候"
        if released:
            message = (f"价格快照已生成，后台补齐 {exported.get('nameMissing', 0):,} 种物品名称；助手正常运行"
                       if exported.get("nameMissing") else "完整价格快照已生成；助手正常运行")
        self._set(state, message, progress={"rows": rows, "processedRows": processed, "missingRows": missing,
                  "loadRequests": exported.get("loadRequests", 0), "nameMissing": exported.get("nameMissing", 0),
                  "readStage": exported.get("readStage", "")})
        return not released and (state != "queued" or current.get("pending") != "confirm")

    def tick(self, driver):
        monotonic = self.monotonic()
        self._stop_events = (driver.stop, driver.shutdown)
        self._collect_storage(driver)
        if (monotonic >= self.next_prune and self._storage is None and self._pending_commit is None
                and not driver.stop.is_set() and not driver.shutdown.is_set() and not driver.paused):
            self.next_prune = monotonic + 3600
            self._start_storage("prune", lambda cancelled: self.store.prune(cancelled=cancelled))
        try:
            return self._advance(driver)
        except Exception as exc:
            if self._defer_transfer(driver, exc, monotonic):
                return False
            self._issue(driver, "market_capture_error", "sealed_release_pending" if self._pending_commit is not None else "capture_abandoned", exc)
            if isinstance(exc, MarketSessionChanged):
                self.scan = None
                self.releasing = False
                self._session_retries += 1
                retry = 3 if self._session_retries <= 3 else max(60, self._status["intervalMinutes"] * 60)
                if self._session_retries > 3:
                    self.forced.clear()
                self.next_attempt = monotonic + retry
                self._set("error", "插件会话已更新，未完成行情已丢弃；等待稳定后重新采集", progress={})
                return False
            # Keep the collection failure out of Driver._failure/recovery.
            try:
                self._release(driver)
            except Exception:
                self.releasing = self.scan is not None
            self.forced.clear()
            self.next_attempt = monotonic + max(60, self._status["intervalMinutes"] * 60)
            message = str(exc) if isinstance(exc, ValueError) else "连接或行情存储暂不可用"
            if self._pending_commit is not None:
                message = "完整行情已接收；正在释放传输缓存后后台入库，助手继续运行"
            else:
                message += ("；本次跳过，保留历史，等待通道释放" if self.releasing else "；本次跳过，保留历史，助手继续运行")
            self._set("releasing" if self.releasing else "error", message, progress={})
            return bool(self.releasing and self.scan and not self.scan.get("queryReleased"))
