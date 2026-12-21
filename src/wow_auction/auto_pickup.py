"""One auction cursor, one mailbox visit. All input stays on the auction worker."""
import time
import uuid

from wow_auction.bridge.winbridge import BridgeError, FocusError, InputStopped, ProcessChanged, SnapshotUnavailable
from wow_auction.mailbox_service import MailboxClient, MailboxError
from wow_auction.reentry_service import ReentryClient, ReentryError
from wow_auction.validation import ValidationError


def pickup_requested(config, current):
    item_id = current.get("pickupItemId")
    if not item_id or not config.auto_pickup:
        return False
    execution = current["execution"]
    return (current["ah"] and current["running"] and current["runActive"] and not current["runPaused"]
            and (current.get("auctionMarket") or {}).get("status") not in {"queued", "scanning", "complete"}
            and current["phase"] == "idle" and not current["pending"] and not current["transaction"]
            and not current.get("pendingTx") and not current["unknown"]
            and execution["itemId"] == item_id and execution["stage"] == "queued"
            and any(r.itemId == item_id and r.enabled and r.sellEnabled for r in config.rules))


def _take(driver, switch, run_id, item_id, request):
    frame = switch.read()
    if frame.get("runId") != run_id or frame["execution"]["itemId"] != item_id:
        raise ReentryError("当前物品或轮次已变化，未取件")
    switch.open_mailbox(frame, item_id)
    quantity = driver.config.pickup_quantity
    switch.notify("核对邮箱附件")
    mail = MailboxClient(driver.bridge, cancelled=switch.cancelled, paused_run=run_id,
        on_update=lambda result: switch.notify(f"已取 {result['receivedCount']} / {quantity}"))
    mail.session, mail.profit_store = switch.session, driver.mailbox_profit
    rule = {"enabled": True, "itemId": item_id, "quantity": quantity}
    result = mail.execute("MAILTAKE", [rule], request)
    driver._check_generation()
    count = result["receivedCount"]
    driver._on_event("auto_pickup", {"itemId": item_id, "quantity": count, "target": quantity})
    if not count:
        switch.notify("没有可按数量领取的整附件")
        return
    switch.notify(f"已取 {count}，正在核对背包")
    for _ in range(6):
        inventory = switch.read().get("inventory") or {}
        if any(row["itemId"] == item_id and row["bag"] >= count for row in inventory.get("items", ())):
            return
    raise MailboxError("邮箱已确认领取，背包尚未刷新，请核对库存")


def _return_frame(switch, run_id):
    # Mailbox.lua can still be scanning or confirming for 8 s after a read fails.
    # Observe only the task flag, independent of the unreadable inbox payload.
    deadline = None
    while True:
        frame = switch.read()
        if (frame.get("runId") != run_id or frame.get("runPaused") is not True
                or frame.get("runActive") is not True or frame.get("running") is not False):
            raise ValidationError("取件期间原轮次已变化，未恢复交易")
        telemetry = frame.get("telemetry")
        if isinstance(telemetry, dict) and telemetry.get("mailBusy") is False:
            return frame
        if deadline is None:
            deadline = switch.clock() + 10
            switch.notify("等待邮箱处理结束，随后返回拍卖行")
        if switch.clock() >= deadline:
            raise ValidationError("未确认邮箱任务已结束，已保留原轮进度")
        switch.bridge.delay(.1)


def return_to_auction(switch, run_id):
    # Retry the return trip only. Never replay a take on a lost receipt.
    for attempt in range(2):
        try:
            frame = _return_frame(switch, run_id)
            try:
                if switch.open_auction(frame):
                    return
            except ReentryError:
                if attempt:
                    raise
        except (InputStopped, ProcessChanged, FocusError, SnapshotUnavailable):
            raise
        except BridgeError:
            if attempt:
                raise
        if not attempt:
            switch.bridge.delay(.5)
    raise ReentryError("无法确认返回拍卖行，请打开拍卖行后点击继续")


def run_pickup(driver, current, *, returning=False):
    generation, run_id, session = driver.active_generation, driver._run_id, current["session"]
    item_id = current["execution"]["itemId"]
    name = next((i["name"] for i in current["items"] if i["id"] == item_id), "") or str(item_id)
    request = uuid.uuid4().hex

    def cancelled():
        return (not driver.active or driver.stop.is_set() or driver.shutdown.is_set()
                or generation != driver.emergency.generation or driver.emergency.pressed())

    def report(message):
        driver.notices.put(("auto_pickup", {"itemId": item_id, "generation": generation,
                            "message": f"取件中 · {name} · {message}" if message else ""}))

    def error(message):
        driver._on_event("action_failed", {"pending": {"session": session, "actionId": request,
                         "itemId": item_id}, "message": "自动取件：" + message})

    driver._check_generation()
    report("返回拍卖行" if returning else "保留本轮进度")
    try:
        switch = ReentryClient(driver.bridge, cancelled=cancelled, notify=report)
        switch.session, switch.latest_seq = session, current["seq"]
        if not returning:
            hold = driver.client.hold_automation(request, run_id, session)
            driver._check_generation()
            if (hold["session"] != session or not hold.get("pauseRunMatched") or not hold["runPaused"]
                    or hold.get("localSettlementFailed") or hold.get("stopAuditError")):
                raise ValidationError("未确认原轮次已安全暂停，未取件")
            switch.latest_seq = hold["seq"]
            driver._pickup_return = (generation, session, run_id)
            try:
                _take(driver, switch, run_id, item_id, request)
            except (MailboxError, ReentryError, BridgeError) as exc:
                driver._check_generation()
                error(str(exc))
            finally:
                # The worker can spend minutes here without a guardian tick.
                guardian = getattr(driver, "_guardian", None)
                if guardian is not None:
                    guardian.reset_auction_timer()
        return_to_auction(switch, run_id)
        driver._check_generation()
        report("恢复原拍卖进度")
        resumed = driver.client.command("RESUME", driver.config, run_id=run_id,
                                        guard=driver._check_generation, resume_paused=True)
        driver._check_generation()
        if resumed["session"] != session or resumed["runId"] != run_id or not resumed["running"]:
            raise ValidationError("未确认原轮次已恢复")
        driver._pickup_return = None
        driver.recovering, driver.recovery_reason = False, ""
        driver.wait_since = driver.scan_since = None
        driver._schedule_jump()
        driver.next_poll = time.monotonic() + .1
        driver.notify("已返回拍卖行，继续本轮交易", generation=generation)
    except (InputStopped, ProcessChanged, FocusError, SnapshotUnavailable):
        raise
    except (ValidationError, ReentryError, BridgeError) as exc:
        driver._check_generation()
        error(str(exc))
        if (driver.config.auto_reentry and isinstance(exc, (BridgeError, ReentryError))
                and getattr(driver, "_pickup_return", None) == (generation, session, run_id)):
            raise SnapshotUnavailable("取件后返回拍卖行中断，保留原轮重试返回") from exc
        driver.hold()
    finally:
        report("")


def run_money_collection(driver, current):
    """Pause the current run, collect only sale proceeds, and resume it."""
    generation, run_id, session = driver.active_generation, driver._run_id, current["session"]
    request = "gold_" + uuid.uuid4().hex
    mailbox_error = None
    held = False
    collected = False

    def cancelled():
        return (not driver.active or driver.stop.is_set() or driver.shutdown.is_set()
                or generation != driver.emergency.generation or driver.emergency.pressed())

    def report(message):
        driver.notices.put(("auto_mail_money", {"generation": generation, "message": message}))

    driver._check_generation()
    report("定时收金币 · 正在安全暂停当前任务")
    switch = ReentryClient(driver.bridge, cancelled=cancelled, notify=report)
    switch.session, switch.latest_seq = session, current["seq"]
    try:
        hold = driver.client.hold_automation(request, run_id, session)
        driver._check_generation()
        if (hold["session"] != session or not hold.get("pauseRunMatched") or not hold["runPaused"]
                or hold.get("localSettlementFailed") or hold.get("stopAuditError")):
            raise ValidationError("定时收金币未确认安全暂停，保留待收任务")
        held = True
        driver._pickup_return = (generation, session, run_id)
        switch.latest_seq = hold["seq"]
        report("定时收金币 · 正在打开邮箱")
        try:
            frame = switch.read()
            if frame.get("runId") != run_id or frame.get("runPaused") is not True:
                raise ReentryError("当前轮次已变化，未打开邮箱")
            if frame.get("ack") != request or (frame.get("telemetry") or {}).get("moneyHoldReady") is not True:
                raise ReentryError("当前操作已变化，未确认邮箱交互准备就绪")
            switch.open_mailbox_for_money(frame)
            report("定时收金币 · 正在收取售出金币")
            mail = MailboxClient(driver.bridge, cancelled=cancelled, paused_run=run_id,
                on_update=lambda result: report("定时收金币 · " + result.get("message", "正在核对邮件")))
            mail.session, mail.profit_store = switch.session, driver.mailbox_profit
            result = mail.execute("MAILMONEY", [], request)
            driver._check_generation()
            if result.get("status") != "done":
                raise MailboxError(result.get("message") or "未确认收件完成", result)
            collected = True
            report(result.get("message", "售出金币收取完成"))
        except (MailboxError, ReentryError, BridgeError) as exc:
            mailbox_error = str(exc)
            driver._check_generation()
            report("定时收金币暂未完成：" + mailbox_error)
        finally:
            guardian = getattr(driver, "_guardian", None)
            if guardian is not None:
                guardian.reset_auction_timer()

        report("定时收金币 · 正在返回拍卖行")
        return_to_auction(switch, run_id)
        driver._check_generation()
        resumed = driver.client.command("RESUME", driver.config, run_id=run_id,
                                        guard=driver._check_generation, resume_paused=True)
        driver._check_generation()
        if resumed["session"] != session or resumed["runId"] != run_id or not resumed["running"]:
            raise ValidationError("未确认原轮次已恢复")
        driver._pickup_return = None
        driver.recovering, driver.recovery_reason = False, ""
        driver.wait_since = driver.scan_since = None
        driver._schedule_jump()
        driver.next_poll = time.monotonic() + .1
        report("定时收金币 · 已返回拍卖行并继续原任务" if mailbox_error is None
               else "定时收金币 · 已返回拍卖行，待收任务保留并等待下次安全点")
        return mailbox_error is None
    except (InputStopped, ProcessChanged, FocusError, SnapshotUnavailable):
        raise
    except (ValidationError, ReentryError, BridgeError) as exc:
        driver._check_generation()
        driver.hold()
        driver.notify(("定时收金币返回失败：" if held else "定时收金币暂停失败：") + str(exc))
        return False
    finally:
        # A lost return frame must not cause another immediate mailbox visit.
        driver._reset_auto_mail_money_timer(driver.desired_config, retry=not collected)
