"""Nonfinancial re-entry steps. The existing worker and stop generation own them."""
from __future__ import annotations

import json
import math
import time
import uuid

from wow_auction.bridge.winbridge import BridgeError
from wow_auction.inventory import expire_sources, parse_inventory


class ReentryError(ValueError):
    pass


def parse_reentry(value):
    if value is None:
        return None
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1:
        raise ReentryError("返回拍卖行数据版本无效")
    clean = {"version": 1}
    for key in ("inWorld", "safePosition", "inCombat", "alive", "focused", "targetAuctioneer",
                "targetInRange", "interactKeyValid", "targetBound"):
        if type(value.get(key)) is not bool:
            raise ReentryError("返回拍卖行状态未完整就绪")
        clean[key] = value[key]
    for key in ("x", "y", "readyRemaining"):
        number = value.get(key, 0)
        high = 1 if key in ("x", "y") else 10
        if type(number) not in (int, float) or not math.isfinite(number) or not 0 <= number <= high:
            raise ReentryError("返回拍卖行位置或期限无效")
        clean[key] = number
    map_id = value.get("mapId", 0)
    if type(map_id) is not int or not 0 <= map_id <= 1000000:
        raise ReentryError("返回拍卖行地图无效")
    clean["mapId"] = map_id
    for key in ("readyRequest", "targetKey"):
        text = value.get(key, "")
        if (not isinstance(text, str) or len(text) > 128 or not text.isascii()
                or any(not (c.isalnum() or c in "_:-.") for c in text)):
            raise ReentryError("返回拍卖行准备标记无效")
        clean[key] = text
    error = value.get("error", "")
    if not isinstance(error, str) or len(error) > 200 or any(ord(c) < 32 for c in error):
        raise ReentryError("返回拍卖行错误信息无效")
    clean["error"] = error
    clean["targetBindingVerified"] = value.get("targetBindingVerified") is True
    pickup = value.get("pickup")
    if (isinstance(pickup, dict) and type(pickup.get("version")) is int and pickup["version"] == 1
            and all(type(pickup.get(key)) is bool for key in ("auctionShown", "searchFocused",
                "targetFree", "mailbox", "idle", "escapeValid", "interactValid", "leftValid", "rightValid"))
            and type(pickup.get("facing")) in (int, float) and 0 <= pickup["facing"] <= math.tau):
        clean["pickup"] = pickup
    # The first world-entry frames may have no auction UI or mailbox state yet.
    clean["targetFree"] = value.get("targetFree", (clean.get("pickup") or {}).get("targetFree")) is True
    if clean.get("pickup") and not clean["pickup"]["targetFree"]:
        clean["targetFree"] = False
    return clean


def pickup_available(current, item_id):
    if type(item_id) is not int or current.get("inventoryDeferred") or current.get("inventoryStale"):
        return False
    try:
        inventory = parse_inventory(current.get("inventory"))
    except ValueError:
        return False
    expire_sources(inventory)
    if not inventory or not inventory["bagAt"]:
        return False
    row = next((row for row in inventory["items"] if row["itemId"] == item_id), None)
    if row and row.get("bag") != 0:
        return False
    if current.get("pickupDeliveryId") == item_id:
        return True
    return bool(row and inventory["mailKnown"] and row.get("mail", 0) > 0)


_MAIL_ANGLES = (3.26, 3.48, 3.04, 3.70, 2.82)


def _mailbox_headings(pickup):
    preferred = pickup.get("preferredFacing")
    if type(preferred) not in (int, float) or not 0 <= preferred <= math.tau:
        return _MAIL_ANGLES
    return (preferred,) + tuple(angle for angle in _MAIL_ANGLES if abs(angle - preferred) >= .05)


def mailbox_point(value):
    point = value["reentry"]["pickup"].get("point")
    if not isinstance(point, dict):
        return None
    left, top = point.get("left"), point.get("top")
    if not all(type(x) in (int, float) and .001 <= x <= .999 for x in (left, top)):
        return None
    return left, top


def mailbox_step(value, turns, *, observing=False):
    """Select one permitted key from the current frame, also checked at dispatch."""
    state = parse_reentry(value.get("reentry")) or {}
    pickup = state.get("pickup")
    if not pickup:
        raise ReentryError("未取得邮箱交互状态，请更新游戏插件并重新加载")
    telemetry, mail = value.get("telemetry"), value.get("mail")
    if (not isinstance(telemetry, dict) or not isinstance(mail, dict)
            or type(telemetry.get("mailVersion")) is not int or telemetry["mailVersion"] != 1
            or type(mail.get("open")) is not bool or telemetry.get("mailOpen") is not mail["open"]
            or value.get("runActive") is not True or value.get("runPaused") is not True
            or value.get("running") is not False or value.get("automationStopped") is not True
            or value.get("phase") not in ("idle", "paused") or value.get("pendingTx") != {}
            or any(value.get(key) is not False for key in ("unknown", "transaction", "fatalError"))
            or any(value.get(key) != "" for key in ("error", "pending", "actionId"))
            or any(telemetry.get(key) is not False for key in ("marketBusy", "mailBusy", "merchantBusy",
                "manualBusy", "uiBusy", "receiverReady", "bootstrapActive"))
            or telemetry.get("receiverNonce") != "" or not pickup["idle"]
            or state["targetBound"] or state["readyRequest"] or state["readyRemaining"]):
        raise ReentryError("本轮未安全暂停或其他操作正在进行，已停止打开邮箱")
    if (state["mapId"] != 1453 or math.hypot(state["x"] - .614423, state["y"] - .705438) > .004
            or not state["inWorld"] or not state["safePosition"] or not state["alive"] or state["inCombat"]):
        raise ReentryError("请在暴风城拍卖师与邮箱都能交互的位置站定")
    if value.get("ah") is not pickup["auctionShown"] or (value["ah"] and mail["open"]):
        raise ReentryError("拍卖行或邮箱界面状态不一致，已停止交互")
    if mail["open"]:
        return "opened", 0
    if observing:
        return "wait", 0
    if not state["interactKeyValid"] or not pickup["interactValid"]:
        raise ReentryError("请确认 F 键绑定为与目标互动")
    if state["focused"] and not (value["ah"] and pickup["searchFocused"]):
        raise ReentryError("其他输入框正在使用，已停止打开邮箱")
    hard_mailbox = pickup.get("hardMailbox") is True and not state["targetAuctioneer"]
    if not hard_mailbox and pickup["targetFree"] == state["targetAuctioneer"]:
        raise ReentryError("无法确认当前目标为空或为拍卖师，已停止打开邮箱")
    if value["ah"] or state["targetAuctioneer"]:
        if not pickup["escapeValid"]:
            raise ReentryError("无法确认 Esc 键绑定，未关闭拍卖行或清除目标")
        if value["ah"]:
            return ("search" if state["focused"] else "close"), 0
        return "clear", 0
    if not hard_mailbox and (pickup.get("point") is not None or pickup.get("viewSaved") is True):
        if not mailbox_point(value):
            raise ReentryError("邮箱位置超出当前画面，请重新校准")
        point = pickup["point"]
        facing = point.get("facing")
        if type(facing) in (int, float) and 0 <= facing <= math.tau:
            delta = math.remainder(facing - pickup["facing"], math.tau)
            if abs(delta) > .04:
                if turns >= 4:
                    raise ReentryError("人物方向未能校准，未点击邮箱")
                return _turn(pickup, delta)
        if point.get("cameraReady") is False:
            return "camera", 0
        return "point", 0
    if hard_mailbox or pickup["mailbox"]:
        return "interact", 0
    angles = _mailbox_headings(pickup)
    if type(turns) is not int or not 0 <= turns <= len(angles):
        if pickup.get("mailReady") is False:
            raise ReentryError("游戏未确认邮箱交互设置，请更新插件并检查交互键。")
        raise ReentryError("游戏没有选中附近的邮箱，未按 F。请确认邮箱在交互范围内。")
    if turns == 0:
        # Let the game's interaction target refresh after clearing the auctioneer.
        return "wait", 0
    delta = math.remainder(angles[turns - 1] - pickup["facing"], math.tau)
    if abs(delta) < .05:
        return "wait", 0
    return _turn(pickup, delta)


def _turn(pickup, delta):
    direction = "left" if delta > 0 else "right"
    if not pickup[direction + "Valid"]:
        raise ReentryError("方向键未绑定为对应的原地转向，已停止打开邮箱")
    speed = pickup.get("turnSpeed")
    if type(speed) not in (int, float) or not 1 <= speed <= 720:
        speed = 180
    return direction, min(1.5, abs(delta) / math.radians(speed))


def safe_to_reopen(snapshot):
    state = snapshot.get("reentry") or {}
    telemetry = snapshot.get("telemetry") or {}
    return bool(state.get("version") == 1 and state.get("inWorld") is True
        and state.get("safePosition") is True and state.get("alive") is True
        and state.get("inCombat") is False and state.get("focused") is False
        and state.get("interactKeyValid") is True and not snapshot.get("ah")
        and not any(snapshot.get(key) for key in ("unknown", "transaction", "pendingTx"))
        and not any(telemetry.get(key) for key in ("marketBusy", "mailBusy", "merchantBusy",
            "receiverReady", "receiverNonce", "bootstrapActive")))


class ReentryClient:
    def __init__(self, bridge, *, cancelled=lambda: False, notify=lambda text: None,
                 clock=time.monotonic, sleep=time.sleep):
        self.bridge, self.cancelled, self.notify = bridge, cancelled, notify
        self.clock, self.sleep = clock, sleep
        self.session = self.latest_seq = None

    def check(self):
        if self.cancelled():
            raise ReentryError("已停止返回拍卖行")

    def read(self):
        self.check()
        value = json.loads(self.bridge.read_snapshot())
        if not isinstance(value, dict) or not isinstance(value.get("session"), str) or type(value.get("seq")) is not int:
            raise ReentryError("未取得完整游戏状态")
        if self.session is not None and (value["session"] != self.session or value["seq"] < self.latest_seq):
            raise ReentryError("游戏会话已改变，停止本次交互并重新核对")
        self.session, self.latest_seq = value["session"], value["seq"]
        value["reentry"] = parse_reentry(value.get("reentry"))
        return value

    def open_mailbox(self, current, item_id):
        """Only leave the auction house during an acknowledged hold of this run."""
        try:
            return self._open_mailbox(current, item_id)
        except ReentryError:
            raise
        except (BridgeError, ValueError, TypeError, OverflowError) as exc:
            raise ReentryError("已停止打开邮箱：" + str(exc)) from exc

    def open_mailbox_for_money(self, current):
        """Open the calibrated mailbox without requiring an item pickup candidate."""
        try:
            return self._open_mailbox(current, None)
        except ReentryError:
            raise
        except (BridgeError, ValueError, TypeError, OverflowError) as exc:
            raise ReentryError("已停止打开邮箱：" + str(exc)) from exc

    def _open_mailbox(self, current, item_id):
        if self.cancelled() or not isinstance(current, dict):
            raise ReentryError("已停止打开邮箱或未取得游戏状态")
        session, run_id, seq = current.get("session"), current.get("runId"), current.get("seq")
        if (not isinstance(session, str) or not session or not isinstance(run_id, str) or not run_id
                or type(seq) is not int or seq < 1 or self.session is not None
                and (self.session != session or self.latest_seq != seq)):
            raise ReentryError("未取得同一会话的当前轮次，未打开邮箱")
        self.session, self.latest_seq = session, seq
        initial, _ = mailbox_step(current, 0)
        if initial == "opened":
            return True
        if not current["ah"] or item_id is not None and not pickup_available(current, item_id):
            raise ReentryError("拍卖行、背包缺货或邮箱库存未确认，未打开邮箱")
        deadline = self.clock() + 12
        cancelled = lambda: self.cancelled() or self.clock() >= deadline
        # An Esc is only allowed once per observed UI transition, in this order.
        stages = {"search": 1, "close": 2, "clear": 3, "left": 4, "right": 4,
                  "wait": 4, "camera": 4, "interact": 5, "point": 5}
        stage, turns, settling = 0, 0, False
        self.notify("取件前正在核对拍卖行和邮箱位置")
        for _ in range(36):
            if cancelled():
                break
            value = self.read()
            if (cancelled() or value.get("runId") != run_id or value["seq"] <= seq
                    or value.get("ack") != current.get("ack")):
                raise ReentryError("打开邮箱已停止、超时或本轮状态已改变")
            seq = value["seq"]
            action, _ = mailbox_step(value, turns, observing=settling or stage == stages["interact"])
            if action == "opened":
                return True
            if stage == stages["interact"]:
                # Never repeat a click or key while awaiting MAIL_SHOW.
                self.sleep(.05)
                continue
            if settling:
                # A frame published while the direction key was down can still be current.
                settling = False
                continue
            if stages[action] < stage:
                raise ReentryError("拍卖行或目标已切换，已停止打开邮箱")
            if stages[action] == stage and action in ("search", "close", "clear"):
                self.sleep(.05)
                continue
            if item_id is not None and "inventory" in value and not pickup_available(value, item_id):
                raise ReentryError("取件前库存已变化，已停止打开邮箱")
            if action == "camera":
                self.notify("取件中，恢复邮箱镜头")
                stage = stages[action]
                continue
            if action == "point":
                self.notify("取件中，核对邮箱顶部落点")
            elif action in ("left", "right"):
                self.notify("取件中，校准人物朝向")
            if action != "wait" and self.bridge.mailbox_key(value, action, turns, cancelled) is False:
                continue  # The mailbox became available before a turn was sent.
            stage = stages[action]
            if action in ("left", "right", "wait"):
                turns += 1
                settling = action != "wait"
            self.sleep(.05)
        raise ReentryError("打开邮箱已停止或超时，未确认邮箱已打开")

    def open_auction(self, current):
        self.check()
        if current.get("ah"):
            return True
        if not safe_to_reopen(current):
            return False
        self.session, self.latest_seq = current["session"], current["seq"]
        request = uuid.uuid4().hex
        self.notify("返回拍卖行：准备选中拍卖师")
        self.bridge.send_reentry_command("WAA1|" + request + "|REOPENAH", self.cancelled)
        deadline = self.clock() + 8
        target_seq = retry_at = None
        interacted = False
        for _ in range(100):
            self.check()
            value = self.read()
            state = value.get("reentry") or {}
            if value.get("ah"):
                self.notify("拍卖行已打开，正在核对原本轮状态")
                return True
            if not safe_to_reopen(value):
                raise ReentryError("位置、目标或输入状态改变，已停止本次交互")
            if state.get("error"):
                raise ReentryError(state["error"])
            if state.get("readyRequest") == request and state.get("readyRemaining", 0) >= 1:
                if not interacted and state.get("targetAuctioneer") is True and state.get("targetInRange") is True:
                    self.bridge.reentry_interact(request, self.cancelled)
                    interacted = True
                    self.notify("返回拍卖行：已按F，等待拍卖行打开")
                elif not interacted and not state.get("targetAuctioneer") and state.get("targetBound") is True:
                    # The auctioneer can load after the first macro on world entry.
                    if target_seq is None:
                        checked = self.bridge.reentry_target(request, self.cancelled)
                        target_seq = max(value["seq"], checked) if type(checked) is int else value["seq"]
                        retry_at = self.clock() + 2
                        self.notify("返回拍卖行：等待确认拍卖师目标")
                    elif (retry_at is not None and retry_at <= self.clock() < deadline
                          and value["seq"] > target_seq and state.get("targetBindingVerified")
                          and state.get("targetFree") is True):
                        self.bridge.reentry_target(request, self.cancelled, retry=True)
                        retry_at = None
                        self.notify("返回拍卖行：尚无目标，已重新选取一次拍卖师")
            if self.clock() >= deadline:
                break
            self.sleep(.1)
        raise ReentryError("本次打开拍卖行未确认，等待重试")
