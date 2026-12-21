"""One private mailbox summary, retained from its capture time for 72 hours."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import stat
import tempfile
import time
import unicodedata


RETENTION_SECONDS = 72 * 3600
MAX_FILE_BYTES = 4 * 1024 * 1024
_MAX_ITEMS = MAX_FILE_BYTES // 64
_MAX_QUANTITY = 2_000_000_000_000
_TOP_FIELDS = {"version", "capturedAt", "statistics", "taken", "progress"}
_ITEM_FIELDS = {"itemId", "name", "quantity", "available", "cod"}
_ROW_FIELDS = {
    "items": _ITEM_FIELDS,
    "taken": {"itemId", "name", "quantity"},
    "progress": _ITEM_FIELDS | {"requested", "planned", "received"},
}


class MailboxStateError(ValueError):
    """The private state is invalid or its file cannot be safely identified."""


def _object(value, fields):
    if type(value) is not dict or value.keys() != fields:
        raise MailboxStateError("邮箱状态字段不完整或包含未允许字段")


def _integer(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise MailboxStateError("邮箱状态整数超出允许范围")
    return value


def _timestamp(value):
    if type(value) not in (int, float):
        raise MailboxStateError("邮箱状态时间必须是有限非负数")
    try:
        valid = math.isfinite(value) and value >= 0
    except (OverflowError, ValueError):
        valid = False
    if not valid:
        raise MailboxStateError("邮箱状态时间必须是有限非负数")
    return value


def _name(value):
    if type(value) is not str or len(value) > 240 or any(
        unicodedata.category(character) in {"Cc", "Cf", "Cs"} for character in value
    ):
        raise MailboxStateError("邮箱物品名称过长或包含控制字符")
    return value


def _rows(value, kind):
    if type(value) is not list or len(value) > _MAX_ITEMS:
        raise MailboxStateError("邮箱状态列表超过允许范围")
    result, seen = [], set()
    for row in value:
        _object(row, _ROW_FIELDS[kind])
        item_id = _integer(row["itemId"], 1, 1_000_000_000)
        if item_id in seen:
            raise MailboxStateError("邮箱状态列表中的物品ID重复")
        seen.add(item_id)
        item = {"itemId": item_id, "name": _name(row["name"]),
                "quantity": _integer(row["quantity"], 0 if kind == "progress" else 1, _MAX_QUANTITY)}
        for key in _ROW_FIELDS[kind] - {"itemId", "name", "quantity"}:
            item[key] = _integer(row[key], 0, _MAX_QUANTITY)
        if kind != "taken" and item["available"] + item["cod"] > item["quantity"]:
            raise MailboxStateError("邮箱可取和付款物品数量超过统计总数")
        result.append(item)
    return result


def _encode(state):
    payload = json.dumps(state, ensure_ascii=False, allow_nan=False,
                         separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(payload) > MAX_FILE_BYTES:
        raise MailboxStateError("邮箱状态文件超过4MiB上限")
    return payload


def validate_state(state, *, now) -> dict:
    """Validate and copy allowed fields without IO or renewing capturedAt."""
    return _validated_payload(state, now)[0]


def _validated_payload(state, now):
    now = _timestamp(now)
    if type(state) is not dict or type(state.get("version")) is not int or state["version"] not in (1, 2):
        raise MailboxStateError("不支持的邮箱状态版本")
    version = state["version"]
    _object(state, _TOP_FIELDS | ({"moneyTaken", "moneyReceived"} if version == 2 else set()))
    captured_at = _timestamp(state["capturedAt"])
    if captured_at > now + 300:
        raise MailboxStateError("邮箱统计时间超出未来容忍范围")
    statistics = state["statistics"]
    _object(statistics, {"loaded", "total", "complete", "items"} | ({"money"} if version == 2 else set()))
    loaded = _integer(statistics["loaded"], 0, 2000)
    total = _integer(statistics["total"], loaded, 100_000)
    complete = statistics["complete"]
    if type(complete) is not bool or complete and loaded != total:
        raise MailboxStateError("邮箱统计完整性标记无效")
    result = {"version": version, "capturedAt": captured_at,
              "statistics": {"loaded": loaded, "total": total, "complete": complete,
                             "items": _rows(statistics["items"], "items")},
              "taken": _rows(state["taken"], "taken"),
              "progress": _rows(state["progress"], "progress")}
    if version == 2:
        money = statistics["money"]
        _object(money, {"totalCopper", "saleCopper"})
        total_money = _integer(money["totalCopper"], 0, 2**53 - 1)
        result["statistics"]["money"] = {"totalCopper": total_money,
            "saleCopper": _integer(money["saleCopper"], 0, total_money)}
        result["moneyTaken"] = _integer(state["moneyTaken"], 0, 2**53 - 1)
        result["moneyReceived"] = _integer(state["moneyReceived"], 0, 2**53 - 1)
    return result, _encode(result)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise MailboxStateError("邮箱状态含有重复字段")
        result[key] = value
    return result


def _invalid_constant(_value):
    raise MailboxStateError("邮箱状态含有非有限数值")


def _reparse(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _regular(info):
    if _reparse(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise MailboxStateError("邮箱状态必须是独立普通文件，不能是链接或重解析点")


def _identity(info):
    # Windows lstat/fstat expose different ctime semantics on recent Python.
    created_or_changed = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, created_or_changed


class MailboxStateStore:
    def __init__(self, path, *, clock=time.time):
        self.path = Path(os.path.abspath(os.fspath(path)))
        self.clock = clock

    def _parents(self):
        for directory in (*reversed(self.path.parent.parents), self.path.parent):
            try:
                info = directory.lstat()
            except FileNotFoundError:
                continue
            if _reparse(info) or not stat.S_ISDIR(info.st_mode):
                raise MailboxStateError("邮箱状态目录不能经过链接或重解析点")

    def _stat(self):
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return None
        _regular(info)
        return info

    def _unchanged(self, expected):
        self._parents()
        info = self._stat()
        actual = _identity(info) if info is not None else None
        if actual != expected:
            raise MailboxStateError("邮箱状态文件已改变，本次操作已取消")

    def _read(self, now, *, validated=None):
        self._parents()
        info = self._stat()
        if info is None:
            return None, None
        if info.st_size > MAX_FILE_BYTES:
            raise MailboxStateError("邮箱状态文件超过4MiB上限")
        expected = _identity(info)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(self.path, flags)
        try:
            opened = os.fstat(descriptor)
            _regular(opened)
            if _identity(opened) != expected:
                raise MailboxStateError("邮箱状态文件已改变，本次读取已取消")
            self._unchanged(expected)
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                payload = stream.read(MAX_FILE_BYTES + 1)
            if len(payload) > MAX_FILE_BYTES or _identity(os.fstat(descriptor)) != expected:
                raise MailboxStateError("邮箱状态文件过大或读取期间发生改变")
        finally:
            os.close(descriptor)
        self._unchanged(expected)
        # Only byte-identical content has already been validated for this save.
        if validated is not None and payload == validated[1]:
            return validated[0], expected
        try:
            value = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object,
                               parse_constant=_invalid_constant)
            return validate_state(value, now=now), expected
        except MailboxStateError:
            raise
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise MailboxStateError("邮箱状态文件损坏，已保留原文件") from exc

    def _remove(self, expected):
        self._unchanged(expected)
        self.path.unlink()

    @staticmethod
    def _expired(state, now):
        return now - state["capturedAt"] >= RETENTION_SECONDS

    def load(self) -> dict | None:
        now = _timestamp(self.clock())
        state, identity = self._read(now)
        if state is not None and self._expired(state, now):
            self._remove(identity)
            return None
        return state

    def expire(self) -> bool:
        now = _timestamp(self.clock())
        state, identity = self._read(now)
        if state is None or not self._expired(state, now):
            return False
        self._remove(identity)
        return True

    def save(self, state) -> bool:
        now = _timestamp(self.clock())
        value, payload = _validated_payload(state, now)
        previous, identity = self._read(now, validated=(value, payload))
        if self._expired(value, now):
            if previous is not None and self._expired(previous, now):
                self._remove(identity)
            return False
        if previous == value:
            self._unchanged(identity)
            return True
        self._parents()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._unchanged(identity)
        descriptor, temporary = tempfile.mkstemp(prefix="." + self.path.name + ".", suffix=".tmp",
                                                dir=self.path.parent)
        temporary = Path(temporary)
        owned = os.fstat(descriptor)
        try:
            try:
                with os.fdopen(descriptor, "wb", closefd=False) as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(descriptor)
            finally:
                os.close(descriptor)
            self._unchanged(identity)
            os.replace(temporary, self.path)
        finally:
            try:
                remaining = temporary.lstat()
            except FileNotFoundError:
                pass
            else:
                _regular(remaining)
                if (remaining.st_dev, remaining.st_ino) != (owned.st_dev, owned.st_ino):
                    raise MailboxStateError("本次临时文件已改变，保留现场")
                temporary.unlink()
        return True
