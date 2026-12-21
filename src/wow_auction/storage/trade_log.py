"""Read-only, bounded views of confirmed accounting trades and item operations."""
from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path
import sqlite3

from wow_auction.storage.accounting import MAX_VALUE, SCHEMA


MAX_PAGE_SIZE = 1000
MAX_ENTRY_ID = 2**63 - 1


class TradeLogError(ValueError):
    """The trade log cannot be read or contains an invalid confirmed entry."""


def _integer(value, label, minimum=0, maximum=MAX_VALUE):
    if type(value) is not int or not minimum <= value <= maximum:
        raise TradeLogError(f"{label}无效")
    return value


def _day(value):
    if value is None:
        return None
    try:
        if not isinstance(value, str) or dt.date.fromisoformat(value).isoformat() != value:
            raise ValueError
    except ValueError as exc:
        raise TradeLogError("成交日志日期无效") from exc
    return value


def _values(row, include_operations=False):
    kinds = {"purchase", "sale", "listing", "cancel"} if include_operations else {"purchase", "sale"}
    if not isinstance(row, dict) or row.get("kind") not in kinds:
        raise TradeLogError("成交日志条目类型无效")
    item_id = _integer(row.get("itemId"), "成交物品ID", 1, 10_000_000)
    quantity = _integer(row.get("quantity"), "成交数量", 0 if row["kind"] == "cancel" else 1, 10**9)
    total_key = "costCopper" if row["kind"] == "purchase" else "grossCopper"
    total = _integer(row.get(total_key, 0), "成交合计", 0 if row["kind"] == "cancel" else 1)
    at = row.get("at")
    if type(at) not in (int, float) or not 0 < at <= MAX_VALUE or not math.isfinite(at):
        raise TradeLogError("成交发现时间无效")
    try:
        timestamp = dt.datetime.fromtimestamp(at)
    except (OverflowError, OSError, ValueError) as exc:
        raise TradeLogError("成交发现时间无效") from exc
    return item_id, quantity, total, timestamp


def load_trade_log(directory: Path | str, day=None, *, before_id=None, after_id=None,
                   limit=200, min_id=0, max_id=None, include_operations=False):
    """Return ascending rows, read from accounting.sqlite3 without creating it.

    Initial/before pages fetch the latest matching rows. After pages fetch the
    earliest new rows, so a full page never skips unseen entries. ``has_more``
    refers to the requested direction. ``latest_id`` is the greatest returned
    ID, or the after cursor when an incremental page is empty; callers retain
    their existing latest cursor when loading older history. The independent
    scope is min_id < id <= max_id, with no upper bound when max_id is None.
    Equal scope bounds produce an empty page; reversed bounds are invalid.
    include_operations also exposes confirmed listings and cancellations, with
    the same account-entry cursor and run boundaries; diagnostics stay excluded.
    Missing files and
    unsupported database versions are unavailable; corrupt/read failures raise
    TradeLogError. Times are accounting discovery times, not server sale times.
    """
    if type(include_operations) is not bool:
        raise TradeLogError("物品操作筛选无效")
    _day(day)
    _integer(limit, "成交日志条数", 1, MAX_PAGE_SIZE)
    _integer(min_id, "成交范围起点", 0, MAX_ENTRY_ID)
    if max_id is not None:
        _integer(max_id, "成交范围终点", 0, MAX_ENTRY_ID)
        if max_id < min_id:
            raise TradeLogError("成交范围终点不能小于起点")
    if before_id is not None:
        _integer(before_id, "历史游标", 1, MAX_ENTRY_ID)
    if after_id is not None:
        _integer(after_id, "增量游标", 0, MAX_ENTRY_ID)
    if before_id is not None and after_id is not None:
        raise TradeLogError("历史和增量游标不能同时使用")
    empty = {"available": False, "rows": [], "next_before_id": before_id,
             "latest_id": after_id or 0, "has_more": False}
    path = Path(directory) / "accounting.sqlite3"
    connection = None
    try:
        if not path.is_file():
            return empty
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        connection.execute("BEGIN")
        if connection.execute("PRAGMA user_version").fetchone()[0] not in (1, SCHEMA):
            return empty
        kinds = "'purchase','sale','listing','cancel'" if include_operations else "'purchase','sale'"
        clauses, args = ["kind IN (" + kinds + ")", "id>?"], [min_id]
        if max_id is not None:
            clauses.append("id<=?")
            args.append(max_id)
        if day is not None:
            clauses.append("day=?")
            args.append(day)
        if before_id is not None:
            clauses.append("id<?")
            args.append(before_id)
        if after_id is not None:
            clauses.append("id>?")
            args.append(after_id)
        order = "ASC" if after_id is not None else "DESC"
        records = connection.execute(
            "SELECT id,kind,item_id,day,body FROM entries WHERE " + " AND ".join(clauses)
            + " ORDER BY id " + order + " LIMIT ?", (*args, limit + 1)).fetchall()
        rows = []
        for entry_id, kind, item_id, entry_day, body in records[:limit]:
            _integer(entry_id, "成交记录ID", 1, MAX_ENTRY_ID)
            row = json.loads(body)
            _values(row, include_operations)
            if (row["kind"] != kind or row["itemId"] != item_id
                    or row.get("day") != entry_day or _day(entry_day) is None):
                raise TradeLogError("成交日志索引与内容不一致")
            rows.append({**row, "id": entry_id})
        if after_id is None:
            rows.reverse()
        return {"available": True, "rows": rows,
                "next_before_id": rows[0]["id"] if rows else before_id,
                "latest_id": rows[-1]["id"] if rows else after_id or 0,
                "has_more": len(records) > limit}
    except (sqlite3.Error, OSError, json.JSONDecodeError, UnicodeError, TypeError) as exc:
        raise TradeLogError("无法读取成交账本，账本可能损坏或暂时不可访问") from exc
    finally:
        if connection is not None:
            connection.close()


def format_trade_entry(row, names=None, copper_text=None):
    """Format a confirmed row; names may be a mapping or item-ID resolver."""
    return _format_entry(row, names, copper_text, include_operations=False)


def format_operation_entry(row, names=None, copper_text=None):
    """Format confirmed item operations, using receipt time when available."""
    if "evidenceAt" in row:
        row = {**row, "at": row["evidenceAt"]}
    return _format_entry(row, names, copper_text, include_operations=True)


def _format_entry(row, names, copper_text, *, include_operations):
    item_id, quantity, total, timestamp = _values(row, include_operations)
    if callable(names):
        name = names(item_id)
    elif names is not None:
        name = names.get(item_id, names.get(str(item_id)))
    else:
        name = None
    name = " ".join("".join(c if c.isprintable() else " " for c in str(name or "")).split())
    name = name or "未知物品"
    if row["kind"] == "cancel":
        count = f"×{quantity}" if quantity else "数量待核对"
        return f"{timestamp:%Y-%m-%d %H:%M:%S} 撤单 {name}({item_id}) {count}"
    money = copper_text if copper_text is not None else lambda value: f"{value}铜"
    if total % quantity == 0:
        unit = "单价 " + money(total // quantity)
    else:
        hundredths = (total * 200 + quantity) // (quantity * 2)
        unit = f"均价约 {hundredths // 100}.{hundredths % 100:02d}铜"
    action = {"purchase": "买入", "listing": "挂单", "cancel": "撤单", "sale": "卖出"}[row["kind"]]
    return (f"{timestamp:%Y-%m-%d %H:%M:%S} {action} {name}({item_id}) ×{quantity} "
            f"{unit} 合计 {money(total)}")
