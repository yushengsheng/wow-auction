"""Mailbox requests, exact whole-attachment planning, and isolated telemetry."""
from bisect import bisect_right
import json
from math import gcd, isfinite
import sqlite3
from pathlib import Path
import time
import uuid

from wow_auction.storage.atomic_file import FileChangedError, file_version, write_atomic
from wow_auction.storage.mailbox_profit import MailProfitError, MAX_COPPER, parse_deposit_receipts


MAX_RULE_FILE_BYTES = 8 * 1024 * 1024
MAX_ROWS = 2000
MAX_QUANTITY = 1_000_000_000
MAX_PLAN_UNITS = 2_000_000
MAX_STALLED_REFRESHES = 4
TAKES_PER_SCAN = 128
_REVERSE = bytes(int(f"{value:08b}"[::-1], 2) for value in range(256))
_MAIL_ERRORS = {
    "busy": "拍卖或邮箱操作尚未结束，请先结束或稍后重试",
    "mailbox_closed": "邮箱已关闭，请重新打开邮箱后统计",
    "mail_command_pending": "游戏正在处理上一封邮件，请稍后重新统计",
    "mailbox_changed": "邮件内容或位置已变化，已停止以免错取，请重新统计",
    "target_changed": "目标附件已变化，未取件，请重新统计",
    "scan_changed": "邮箱统计已更新，本次旧请求未取件，请重新运行",
    "session_changed": "游戏会话已更换，本次请求未取件，请重新统计",
    "target_blocked": "该附件需要付费或受到限制，已保留在邮件中",
    "mailbox_incomplete": "附件信息尚不完整，未取件，请稍后重新统计",
    "rows_truncated": "邮箱附件超过本次处理上限，未按截断数据取件",
    "mail_api_unavailable": "邮箱接口不可用，请更新插件并重新载入游戏界面",
    "scan_check_error": "邮箱刷新暂未完成，请稍后重新统计",
    "scan_timeout": "邮箱数据等待超时，未发送取件，请稍后重新统计",
    "take_timeout": "取件结果尚未确认，已停止且不会重复发送，请刷新核对",
    "take_error": "取件接口未完成，已停止且不会重复发送，请刷新核对",
    "bags_full": "背包已满，已停止取件，剩余附件保留在邮件中",
    "item_limit": "该物品已达持有上限，已停止取件，剩余附件保留",
    "mail_failed": "游戏拒绝取件，已停止，剩余附件保留在邮件中",
    "request_limit": "本次取件已达处理上限，请重新统计后再手动运行",
    "request_conflict": "本次邮箱请求已失效，未取件，请重新统计",
}


class MailboxError(ValueError):
    def __init__(self, message, result=None):
        super().__init__(message)
        self.result = result


class _MailboxRefreshNeeded(MailboxError):
    """The matching command was rejected before TakeInboxItem was called."""


class _MailboxNotSubmitted(MailboxError):
    """Cancellation was observed before calling the command transport."""


def _integer(value, label, low=0, high=MAX_QUANTITY):
    if type(value) is not int or not low <= value <= high:
        raise MailboxError(f"{label}必须为{low}至{high}的整数")
    return value


def _text(value, label, maximum=240, ascii_only=False):
    if (not isinstance(value, str) or len(value) > maximum
            or any(ord(char) < 32 for char in value)
            or ascii_only and not value.isascii()):
        raise MailboxError(f"{label}格式无效")
    return value


def parse_rules(rules):
    if not isinstance(rules, list):
        raise MailboxError("邮箱规则须为列表")
    result, seen = [], set()
    size = len('{"version":1,"rules":[]}\n')
    for row in rules:
        if not isinstance(row, dict) or set(row) != {"itemId", "quantity", "enabled"}:
            raise MailboxError("邮箱规则须包含物品ID、接收数量和启用状态")
        item_id = _integer(row["itemId"], "物品ID", 1)
        quantity = _integer(row["quantity"], "接收数量", 1)
        if type(row["enabled"]) is not bool or item_id in seen:
            raise MailboxError("邮箱规则启用状态无效或物品ID重复")
        # Bound storage/memory by bytes, independently of the number of items.
        size += len(str(item_id)) + len(str(quantity)) + (46 if row["enabled"] else 47)
        if size > MAX_RULE_FILE_BYTES:
            raise MailboxError("邮箱规则文件超过8MiB资源上限，原设置保留")
        seen.add(item_id)
        result.append({"itemId": item_id, "quantity": quantity, "enabled": row["enabled"]})
    return result


def load_rules(path):
    path = Path(path)
    if not path.exists():
        return []
    try:
        if path.stat().st_size > MAX_RULE_FILE_BYTES:
            raise MailboxError("邮箱设置过大，原文件保留")
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1 or set(value) != {"version", "rules"}:
            raise MailboxError("邮箱设置版本或结构无效，原文件保留")
        return parse_rules(value["rules"])
    except MailboxError:
        raise
    except (OSError, ValueError, RecursionError):
        raise MailboxError("邮箱设置无法读取，原文件保留，请检查后重试") from None


def save_rules(path, rules):
    path, rules = Path(path), parse_rules(rules)
    # Never overwrite an invalid/future settings file through an editor action.
    original = file_version(path)
    if original is not None:
        load_rules(path)
    payload = json.dumps({"version": 1, "rules": rules}, ensure_ascii=False, separators=(",", ":"))
    try:
        write_atomic(path, (payload + "\n").encode("utf-8"), expected=original)
    except FileChangedError as exc:
        raise MailboxError("邮箱设置" + str(exc) + "，已取消保存") from None
    except OSError:
        raise MailboxError("邮箱设置保存失败，原设置保留") from None


def _reachable(weights, cap):
    bits, mask = 1, (1 << (cap + 1)) - 1
    for weight in weights:
        if weight <= cap:
            bits = (bits | bits << weight) & mask
    return bits


def _reverse_bits(bits, width):
    length = (width + 7) // 8
    return int.from_bytes(bits.to_bytes(length, "little").translate(_REVERSE), "big") >> (8 * length - width)


def _recover(weights, target, offset=0):
    if not target:
        return []
    if target == sum(weights):
        return list(range(offset, offset + len(weights)))
    if len(weights) == 1:
        raise MailboxError("整附件组合校验失败，未取件")
    middle = len(weights) // 2
    left = _reachable(weights[:middle], target)
    right = _reachable(weights[middle:], target)
    matches = left & _reverse_bits(right, target + 1)
    if not matches:
        raise MailboxError("整附件组合校验失败，未取件")
    first = matches.bit_length() - 1
    return (_recover(weights[:middle], first, offset)
            + _recover(weights[middle:], target - first, offset + middle))


def _large_plan(weights, cap):
    if len(weights) > 32:
        raise MailboxError("本次整附件组合过大，请减少接收数量或规则后重试；未取件")
    middle = len(weights) // 2

    def half(values):
        states = {0: 0}
        for index, value in enumerate(values):
            states.update({total + value: mask | (1 << index)
                           for total, mask in tuple(states.items()) if total + value <= cap})
        return states

    left, right = half(weights[:middle]), half(weights[middle:])
    totals = sorted(right)
    best, selected = -1, (0, 0)
    for first, mask in left.items():
        second = totals[bisect_right(totals, cap - first) - 1]
        if first + second > best:
            best, selected = first + second, (mask, right[second])
    return ([i for i in range(middle) if selected[0] & (1 << i)]
            + [middle + i for i in range(len(weights) - middle) if selected[1] & (1 << i)])


def choose_attachments(rows, limit):
    """Return an exact maximum subset at or below limit, without splitting a row."""
    _integer(limit, "剩余接收数量")
    if len(rows) > MAX_ROWS:
        raise MailboxError("邮箱附件过多，未生成不完整取件计划")
    candidates = [row for row in rows if not row.get("cod") and not row.get("blocked")
                  and _integer(row["quantity"], "附件数量", 1) <= limit]
    if not candidates or not limit:
        return []
    weights = [row["quantity"] for row in candidates]
    if sum(weights) <= limit:
        return candidates
    if weights.count(weights[0]) == len(weights):
        # The exact solver prefers the earliest rows when all stacks tie.
        return candidates[:limit // weights[0]]
    common = 0
    for weight in weights:
        common = gcd(common, weight)
    weights = [weight // common for weight in weights]
    cap = limit // common
    indices = (_large_plan(weights, cap) if cap > MAX_PLAN_UNITS
               else _recover(weights, _reachable(weights, cap).bit_length() - 1))
    return [candidates[index] for index in indices]


def parse_mailbox_snapshot(text, *, paused_run=None):
    try:
        if not isinstance(text, (str, bytes)) or len(text) > 1_000_000:
            raise MailboxError("邮箱数据大小无效")
        value = json.loads(text)
        if not isinstance(value, dict) or value.get("protocol") != "WAA1" or value.get("version") != "0.1.0":
            raise MailboxError("邮箱通信协议不匹配")
        if paused_run is not None and (value.get("runId") != paused_run or value.get("runPaused") is not True
                or value.get("runActive") is not True or value.get("running") is not False
                or value.get("transaction") or value.get("pendingTx")):
            raise MailboxError("原拍卖轮次已改变或未保持暂停，已停止取件")
        session = _text(value.get("session"), "邮箱会话", 128, True)
        sequence = _integer(value.get("seq"), "邮箱数据序号", 1, 2**63 - 1)
        if (not session or not isinstance(value.get("telemetry"), dict)
                or type(value["telemetry"].get("mailVersion")) is not int or value["telemetry"]["mailVersion"] != 1):
            raise MailboxError("请安装更新和平插件并在游戏输入 /reload 后使用邮箱助手")
        mail = value.get("mail")
        if not isinstance(mail, dict) or type(mail.get("version")) is not int or mail["version"] != 1:
            raise MailboxError("邮箱插件数据缺失或版本不匹配")
        for key in ("open", "complete"):
            if type(mail.get(key)) is not bool:
                raise MailboxError("邮箱状态字段无效")
        loaded = _integer(mail.get("loaded"), "已加载邮件", 0, MAX_ROWS)
        total = _integer(mail.get("total"), "邮件总数", loaded, 100_000)
        if mail["complete"] and loaded != total:
            raise MailboxError("邮箱尚有未加载邮件，不能标记为完整统计")
        _integer(mail.get("revision"), "邮箱修订号", 0, 2**53 - 1)
        for key in ("request", "scanId"):
            _text(mail.get(key, ""), "邮箱请求编号", 128, True)
        if mail.get("status") not in {"idle", "loading", "ready", "taking", "error", "stopped"}:
            raise MailboxError("邮箱状态无效")
        _text(mail.get("error", ""), "邮箱错误信息", 500)
        refresh_wait = mail.get("refreshWait", 0)
        if type(refresh_wait) not in (int, float) or not isfinite(refresh_wait) or not 0 <= refresh_wait <= 3600:
            raise MailboxError("邮箱刷新等待时间无效")
        rows, positions = mail.get("rows"), set()
        if not isinstance(rows, list) or len(rows) > MAX_ROWS:
            raise MailboxError("邮箱附件列表无效或过大")
        money_capable = value["telemetry"].get("mailMoneyVersion") == 1
        clean = []
        for row in rows:
            if not isinstance(row, dict):
                raise MailboxError("邮箱附件数据无效")
            location = (_integer(row.get("mail"), "邮件位置", 1, MAX_ROWS),
                        _integer(row.get("slot"), "附件位置", 1, 16))
            if location in positions or location[0] > loaded:
                raise MailboxError("邮箱附件位置重复或越界")
            positions.add(location)
            if type(row.get("cod")) is not bool or type(row.get("blocked")) is not bool:
                raise MailboxError("邮箱附件保护状态无效")
            item = {"mail": location[0], "slot": location[1],
                          "itemId": _integer(row.get("itemId"), "物品ID", 1),
                          "name": _text(row.get("name"), "物品名称"),
                          "quantity": _integer(row.get("quantity"), "附件数量", 1),
                          "cod": row["cod"], "blocked": row["blocked"]}
            if money_capable:
                status = row.get("costStatus")
                if status not in {"known", "unknown", "not_purchase"}:
                    raise MailboxError("邮箱购入成本状态无效")
                item["costStatus"] = status
                item["invoiceType"] = row.get("invoiceType")
                if item["invoiceType"] not in {"buyer", "other", "unknown"}:
                    raise MailboxError("邮箱成交账单类型无效")
                if status != "unknown":
                    item["costCopper"] = _integer(row.get("costCopper"), "邮箱购入总成本", 0, MAX_COPPER)
                    if status == "not_purchase" and item["costCopper"]:
                        raise MailboxError("非购入附件成本必须为零")
            clean.append(item)
        money = None
        if money_capable:
            gold = mail.get("money")
            if not isinstance(gold, dict) or not isinstance(gold.get("rows"), list) or len(gold["rows"]) > MAX_ROWS:
                raise MailboxError("邮箱金币统计无效")
            money_rows, locations = [], set()
            for row in gold["rows"]:
                index = _integer(row.get("mail"), "金币邮件位置", 1, loaded)
                copper = _integer(row.get("copper"), "邮件金币", 1, MAX_COPPER)
                if index in locations or type(row.get("eligible")) is not bool:
                    raise MailboxError("金币邮件位置重复或保护状态无效")
                locations.add(index)
                money_rows.append({"mail": index, "copper": copper, "eligible": row["eligible"]})
            total_copper = _integer(gold.get("totalCopper"), "邮箱金币总额", 0, MAX_COPPER)
            sale_copper = _integer(gold.get("saleCopper"), "售出金币总额", 0, total_copper)
            if (sum(row["copper"] for row in money_rows) != total_copper
                    or sum(row["copper"] for row in money_rows if row["eligible"]) != sale_copper):
                raise MailboxError("邮箱金币汇总与明细不一致")
            money = {"totalCopper": total_copper, "saleCopper": sale_copper, "rows": money_rows}
        receipts = mail.get("receipts")
        if not isinstance(receipts, list) or len(receipts) > (128 if money_capable else 32):
            raise MailboxError("邮箱取件回执无效")
        for receipt in receipts:
            if not isinstance(receipt, dict) or receipt.get("status") not in {"confirmed", "failed", "unknown"}:
                raise MailboxError("邮箱取件回执状态无效")
            _text(receipt.get("request"), "取件回执编号", 128, True)
            kind = receipt.get("kind", "item")
            if kind not in {"item", "money"} or kind == "money" and not money_capable:
                raise MailboxError("取件回执类型无效")
            _integer(receipt.get("itemId"), "回执物品ID", 0 if kind == "money" else 1)
            _integer(receipt.get("quantity"), "回执数量")
            _text(receipt.get("error", ""), "取件回执信息", 500)
            if money_capable:
                _text(receipt.get("session"), "取件回执会话", 128, True)
                _integer(receipt.get("copper"), "金币回执金额", 0, MAX_COPPER)
                if receipt.get("costStatus") not in {"known", "unknown", "not_purchase"}:
                    raise MailboxError("成本回执状态无效")
                if receipt["costStatus"] != "unknown":
                    _integer(receipt.get("costCopper"), "成本回执金额", 0, MAX_COPPER)
        deposits = (parse_deposit_receipts(mail.get("depositReceipts"))
                    if value["telemetry"].get("mailDepositVersion") == 1 else None)
        return {"session": session, "seq": sequence, "ack": value.get("ack", ""),
                "moneyCapable": money_capable,
                "mail": {**mail, "rows": clean, "loaded": loaded, "total": total,
                         "depositReceipts": deposits or [], **({"money": money} if money is not None else {})}}
    except MailboxError:
        raise
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        raise MailboxError("邮箱数据无效，已停止取件，请刷新后重试") from None


def _targets(rules):
    return {rule["itemId"]: rule["quantity"] for rule in rules if rule["enabled"]}


def _project_mail(mail, targets, received, request, status, message, received_copper):
    """Return display data and the next whole attachment for this exact snapshot."""
    groups, attachments = {}, {}
    for row in mail["rows"]:
        item_id = row["itemId"]
        if item_id in targets:
            attachments.setdefault(item_id, []).append(row)
        if item_id not in groups:
            groups[item_id] = {"itemId": item_id, "name": row["name"],
                               "quantity": 0, "available": 0, "cod": 0}
        item = groups[item_id]
        item["quantity"] += row["quantity"]
        if row["cod"]:
            item["cod"] += row["quantity"]
        elif not row["blocked"]:
            item["available"] += row["quantity"]
    for item_id in (targets.keys() | received.keys()) - groups.keys():
        groups[item_id] = {"itemId": item_id, "name": "物品 " + str(item_id),
                           "quantity": 0, "available": 0, "cod": 0}
    choices = []
    for item_id, item in groups.items():
        item["requested"] = targets.get(item_id, 0)
        item["planned"] = item["received"] = received.get(item_id, 0)
        remaining = item["requested"] - item["received"]
        if remaining > 0 and item_id in attachments:
            planned = choose_attachments(attachments[item_id], remaining)
            item["planned"] += sum(row["quantity"] for row in planned)
            choices.extend(planned)
    result = {"request": request, "status": status, "items": sorted(groups.values(), key=lambda row: row["itemId"]),
            "loaded": mail["loaded"], "total": mail["total"], "complete": mail["complete"],
            "message": message, "receivedCount": sum(received.values())}
    if "money" in mail:
        result["money"] = {key: mail["money"][key] for key in ("totalCopper", "saleCopper")}
        result["receivedCopper"] = received_copper
    return result, max(choices, key=lambda row: (row["mail"], row["slot"]), default=None)


def summarize(snapshot, rules=(), received=None, request="", status="ready", message="", received_copper=0):
    return _project_mail(snapshot["mail"], _targets(rules), received or {}, request, status,
                         message, received_copper)[0]


class MailboxClient:
    """One-shot commands; only a confirmed attachment can advance the next step."""
    def __init__(self, bridge, *, cancelled=lambda: False, on_update=lambda value: None, on_taking=None,
                 clock=time.monotonic, timeout=12.0, paused_run=None):
        self.paused_run = paused_run
        self.bridge, self.cancelled, self.on_update = bridge, cancelled, on_update
        self.on_taking = on_taking
        self.clock, self.timeout = clock, timeout
        self.session = None
        self.latest = None
        self.result = None
        self.profit_store = None
        self.run_request = None

    def _profit(self, method, *args):
        if self.profit_store is None:
            return None
        try:
            return getattr(self.profit_store, method)(*args)
        except (MailProfitError, OSError, sqlite3.Error) as exc:
            raise MailboxError("收件账本无法安全读写，已停止后续领取；原账本保留，请核对待确认记录", self.result) from exc

    def read(self, *, confirming=False):
        return self._read_after(0, confirming=confirming)

    def _read_after(self, sequence, *, confirming):
        text = self.bridge.stop_snapshot() if confirming else self.bridge.read_snapshot()
        value = parse_mailbox_snapshot(text, paused_run=self.paused_run)
        if self.session is not None and value["session"] != self.session:
            raise MailboxError("游戏已重载或重新登录，邮箱任务已停止；请刷新核对后重新运行", self.result)
        # The ledger and the displayed take must accept the same post-command frame.
        if value["seq"] <= sequence:
            return None
        self.session = value["session"]
        self.latest = value
        if self.profit_store is not None:
            self._profit("reconcile", value["mail"]["receipts"])
            self._profit("reconcile_deposits", value["mail"].get("depositReceipts", []))
        return value

    def _send(self, request, operation, *fields):
        if self.cancelled():
            raise _MailboxNotSubmitted("已停止本次邮箱任务，未发送后续取件", self.result)
        wire = "|".join(("WAA1", request, operation, *(str(value) for value in fields)))
        guarded = getattr(self.bridge, "send_mail_command", None)
        if callable(guarded):
            guarded(wire, self.cancelled)
        else:
            self.bridge.send_command(wire)

    def scan(self):
        baseline = self.read()
        if not baseline["mail"]["open"]:
            raise MailboxError("请先在游戏里打开邮箱，再手动统计或运行", self.result)
        if self.cancelled():
            raise MailboxError("已停止本次邮箱任务，未发送后续取件", self.result)
        token = uuid.uuid4().hex
        self._send(token, "MAILSCAN")
        deadline = self.clock() + self.timeout
        while self.clock() < deadline:
            current = self.read()
            mail = current["mail"]
            if not mail["open"]:
                raise MailboxError("邮箱已关闭，本次任务停止，剩余邮件保留", self.result)
            if current["seq"] > baseline["seq"] and mail.get("request") == token:
                if mail["status"] == "ready":
                    return current
                if mail["status"] in {"error", "stopped"}:
                    error = mail.get("error", "")
                    raise MailboxError(_MAIL_ERRORS.get(error, error) or "邮箱统计未完成，请重新刷新", self.result)
            if self.cancelled():
                raise MailboxError("已停止本次邮箱任务，未发送后续取件", self.result)
            self.bridge.delay(.1)
        raise MailboxError("邮箱统计确认超时，未自动重发，请刷新后重试", self.result)

    def take(self, row, current, *, money=False):
        mail = current["mail"]
        if not mail["open"] or self.cancelled():
            raise MailboxError("邮箱已关闭或本次任务已停止，未发送后续取件", self.result)
        token = uuid.uuid4().hex
        if self.profit_store is not None:
            if not current.get("moneyCapable"):
                raise MailboxError("请更新游戏插件并重载后取件，以记录真实购入成本", self.result)
            self._profit("prepare", current["session"], token, self.run_request, "money" if money else "item", row)
        try:
            self._send(token, "MAILMONEY" if money else "MAILTAKE", mail["scanId"], mail["revision"], row["mail"],
                       0 if money else row["slot"], 0 if money else row["itemId"],
                       row["copper"] if money else row["quantity"], current["session"])
        except Exception as exc:
            delivery = getattr(self.bridge, "last_command_submission", None)
            known_unsent = (isinstance(exc, _MailboxNotSubmitted) or isinstance(delivery, dict)
                           and delivery.get("submitted") is False
                           and str(delivery.get("text", "")).startswith("WAA1|" + token + "|"))
            if self.profit_store is not None and known_unsent:
                self._profit("reject", token)
            if not (self.paused_run and self.cancelled() and isinstance(delivery, dict)
                    and delivery.get("submitted") is True and str(delivery.get("text", "")).startswith("WAA1|" + token + "|")):
                raise
        # Paused-run mail shares the auction stop latch. Keep only the already
        # submitted attachment's read-only receipt check alive across a pause.
        confirming = self.paused_run is not None
        deadline = self.clock() + self.timeout
        while self.clock() < deadline:
            observed = self._read_after(current["seq"], confirming=confirming)
            if observed is not None:
                for receipt in observed["mail"]["receipts"]:
                    if receipt["request"] != token:
                        continue
                    matched = (receipt.get("kind") == "money" and receipt.get("itemId") == 0
                               and receipt.get("quantity") == 0 and receipt.get("copper") == row["copper"]) if money else (
                        receipt.get("kind", "item") == "item" and receipt["itemId"] == row["itemId"]
                        and receipt["quantity"] == row["quantity"])
                    if receipt["status"] == "confirmed" and matched:
                        return observed
                    error = receipt.get("error", "")
                    raise MailboxError(_MAIL_ERRORS.get(error, error) or "本次附件未确认，已停止后续取件且不会重复发送", self.result)
                if not observed["mail"]["open"]:
                    raise MailboxError("邮箱已关闭；已发出的附件请刷新核对，未发送后续取件", self.result)
                if observed["mail"]["status"] == "error" and observed["mail"].get("request") == token:
                    error = observed["mail"].get("error", "")
                    if self.profit_store is not None and observed.get("ack") == token:
                        self._profit("reject", token)
                    if observed.get("ack") == token and error == "mailbox_changed":
                        raise _MailboxRefreshNeeded("邮件列表已变化，本次附件尚未提交，正在重新统计", self.result)
                    raise MailboxError(_MAIL_ERRORS.get(error, error) or "附件请求被拒绝，未重试", self.result)
            # Cancellation stops subsequent commands. An already submitted take is
            # observed until its bounded receipt so it cannot be silently repeated.
            if confirming:
                time.sleep(.1)
            else:
                self.bridge.delay(.1)
        raise MailboxError("附件取出结果未确认，已停止且不会重复发送；请刷新核对", self.result)

    def execute(self, operation, rules, request):
        targets = _targets(parse_rules(list(rules or [])))
        received = {}
        received_copper = 0
        self.run_request = request
        def project(current, status="running", message=""):
            return _project_mail(current["mail"], targets, received, request, status, message, received_copper)

        def report(current, status="running", message=""):
            return project(current, status, message)[0]
        stalled_refreshes, steps, unsent_refreshes = 0, 0, 0

        def refresh_incomplete(current):
            nonlocal stalled_refreshes, steps
            self.result = report(current, "running", "邮箱尚有未加载邮件，正在等待服务器刷新并继续核对")
            self.on_update(self.result)
            until = self.clock() + max(.5, current["mail"].get("refreshWait", 0))
            while self.clock() < until:
                if self.cancelled():
                    return current
                self.bridge.delay(min(.25, max(0, until - self.clock())))
            if self.cancelled():
                return current
            refreshed = self.scan()
            before, after = current["mail"], refreshed["mail"]
            progress = any(before.get(key) != after.get(key) for key in ("loaded", "total", "rows", "money", "complete"))
            stalled_refreshes = 0 if progress else stalled_refreshes + 1
            steps = 0
            if stalled_refreshes >= MAX_STALLED_REFRESHES:
                raise MailboxError("邮箱仍有未加载邮件，服务器连续刷新未有进展；本次未完成，请稍后重新打开邮箱核对", self.result)
            return refreshed

        try:
            current = self.scan()
            self.result, next_item = project(current, "ready" if operation == "MAILSCAN" else "running")
            planned_snapshot = current
            self.on_update(self.result)
            if operation == "MAILSCAN":
                while not current["mail"]["complete"]:
                    if self.cancelled():
                        self.result = report(current, "stopped", "统计已停止；未加载部分未计为完整统计")
                        return self.result
                    current = refresh_incomplete(current)
                self.result = report(current, "ready")
                return self.result
            if operation not in {"MAILTAKE", "MAILMONEY"} or operation == "MAILTAKE" and not targets:
                raise MailboxError("请先启用至少一条邮箱物品规则", self.result)
            if operation == "MAILMONEY" and not current.get("moneyCapable"):
                raise MailboxError("请更新游戏插件并重载后使用仅收售出金币", self.result)
            if self.profit_store is not None:
                self._profit("begin", request, operation)
            while True:
                if self.cancelled():
                    self.result = report(current, "stopped", "已停止后续领取，剩余邮件保留")
                    return self.result
                if not current["mail"]["open"]:
                    raise MailboxError("邮箱已关闭，本次已确认数量保留，未发送后续取件", self.result)
                if operation == "MAILTAKE" and received == targets:
                    message = "本次取件已达到全部目标数量"
                    if not current["mail"]["complete"]:
                        message += "；邮箱仍有未加载邮件，统计尚不完整"
                    self.result = report(current, "done", message)
                    return self.result
                if steps >= TAKES_PER_SCAN:
                    current = self.scan()
                    steps = 0
                    continue
                if operation == "MAILMONEY":
                    money = current["mail"].get("money", {}).get("rows", [])
                    row = max((entry for entry in money if entry["eligible"]),
                              key=lambda entry: entry["mail"], default=None)
                elif current is planned_snapshot:
                    row = next_item
                else:
                    # A rescan can shift every mail index without taking an item.
                    _, row = project(current)
                if row is None:
                    if not current["mail"]["complete"]:
                        current = refresh_incomplete(current)
                        continue
                    message = ("售出金币收取完成；其他金币、物品和付费邮件保留" if operation == "MAILMONEY" else
                               "本次取件完成；不足一整附件的剩余目标不取，未选物品和金币保留")
                    self.result = report(current, "done", message)
                    return self.result
                if self.on_taking and operation == "MAILTAKE":
                    self.on_taking(row["name"] or f"物品 {row['itemId']}")
                try:
                    current = self.take(row, current, money=operation == "MAILMONEY")
                except _MailboxRefreshNeeded:
                    current = self.latest
                    if self.cancelled():
                        continue
                    if unsent_refreshes >= 3:
                        raise MailboxError("邮件列表持续变化，已停止后续取件；已取数量保留，请稍后重新运行", self.result)
                    unsent_refreshes += 1
                    self.result = report(current, "running", "邮件列表已更新，正在按剩余目标重新统计；未重复领取已取内容")
                    self.on_update(self.result)
                    self.bridge.delay(.15)
                    if self.cancelled():
                        continue
                    current = self.scan()
                    continue
                unsent_refreshes = 0
                stalled_refreshes = 0
                if operation == "MAILMONEY":
                    received_copper += row["copper"]
                else:
                    received[row["itemId"]] = received.get(row["itemId"], 0) + row["quantity"]
                steps += 1
                self.result, next_item = project(current, "running", "已确认领取，正在核对下一项")
                planned_snapshot = current
                self.on_update(self.result)
                self.bridge.delay(.15)
        except MailboxError as exc:
            if self.latest is not None:
                try:
                    self.result = report(self.latest, "error", str(exc))
                except MailboxError:
                    self.result = {**(self.result or {}), "request": request, "status": "error", "message": str(exc)}
            exc.result = self.result
            raise
        except Exception as exc:
            message = ("本次邮箱任务已停止，未提交后续取件；已发出的附件请刷新核对"
                       if self.cancelled() else "邮箱通信已中断，已停止且不会重复发送；已确认数量保留，请刷新核对")
            self.result = {**(self.result or {}), "request": request, "status": "error", "message": message}
            raise MailboxError(message, self.result) from exc
        finally:
            if self.profit_store is not None and operation in {"MAILTAKE", "MAILMONEY"}:
                self._profit("finish", request, (self.result or {}).get("status", "error"))
