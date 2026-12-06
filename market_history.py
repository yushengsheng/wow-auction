"""Daily append-only market observations and bounded, read-only GUI queries.

Only observations carrying explicit filter evidence may have a chart price.
The old root history.jsonl/events.jsonl are deliberately neither read nor written.
Readers are synchronous and should run in the GUI's own background worker.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import threading
import time


SCHEMA = 2
MAX_WINDOW_SECONDS = 24 * 60 * 60
MAX_LINE_BYTES = 256 * 1024
MAX_SCAN_RECORDS = 200_000
MAX_ITEMS = 30
PRICE_STATUSES = {"valid", "empty", "filtered", "unknown", "disabled", "unsupported"}
_INTEGER_FIELDS = ("priceSellers", "priceSellersLowerBound", "priceQuantity", "effectiveLevel", "filteredLevels",
                   "minSellers", "minQuantity", "available", "owned", "bag", "bought", "sold")


def _number(value, default=0):
    if type(value) not in (int, float):
        return default
    try:
        return value if math.isfinite(value) else default
    except OverflowError:
        return default


def _integer(value, default=0):
    return value if type(value) is int and 0 <= value <= 10**15 else default


def _point(item: dict, at: float) -> dict:
    """Normalize for storage and revalidate on reading; zero is never a price."""
    status = item.get("priceStatus", "unknown")
    if not isinstance(status, str) or status not in PRICE_STATUSES:
        status = "unknown"
    point = {"at": at, "itemId": _integer(item.get("itemId", item.get("id"))),
             "name": str(item.get("name", ""))[:256], "price": None,
             "rawPrice": _integer(item.get("rawPrice")), "priceStatus": status,
             "kind": str(item.get("kind", "unknown"))[:32],
             "filterEnabled": item.get("filterEnabled") is True,
             "sellerCountKnown": item.get("sellerCountKnown") is True,
             "complete": item.get("complete") is True}
    point.update({key: _integer(item.get(key)) for key in _INTEGER_FIELDS})
    lower = item.get("priceSellersLowerBound", item.get("priceSellers") if point["sellerCountKnown"] else None)
    point["priceSellersLowerBound"] = _integer(lower)
    price = _integer(item.get("price"))
    if status == "valid":
        proof_fields = ("price", "rawPrice", "priceSellers", "priceQuantity", "effectiveLevel",
                        "minSellers", "minQuantity")
        lower_valid = (type(lower) is int and 0 <= lower <= point["priceQuantity"]
                       and (not point["sellerCountKnown"] or lower <= point["priceSellers"]))
        seller_proof = (point["sellerCountKnown"] and point["minSellers"] <= point["priceSellers"] <= point["priceQuantity"]
                        or lower_valid and point["minSellers"] <= lower)
        proven = (all(type(item.get(key)) is int and 0 <= item[key] <= 10**15 for key in proof_fields)
                  and price > 0 and 0 < point["rawPrice"] <= price
                  and point["filterEnabled"] and lower_valid and seller_proof and point["complete"]
                  and (not point["sellerCountKnown"] or point["priceSellers"] <= point["priceQuantity"])
                  and point["kind"] in {"commodity", "item"}
                  and point["minQuantity"] <= point["priceQuantity"]
                  and point["effectiveLevel"] >= 1)
        if proven:
            point["price"] = price
        else:
            point["priceStatus"] = "unknown"
    point["valid"] = point["price"] is not None
    for key in ("scan", "scanSeq", "recordedAt"):
        if key in item:
            point[key] = _number(item[key])
    return point


def query_identity(snapshot: dict, item: dict):
    """A completed query key, scoped by the caller to session and item ID."""
    seq = _integer(item.get("scanSeq"))
    item_at = _number(item.get("at"))
    if seq > 0:
        return ("seq", seq) if item_at > 0 else None
    if item_at > 0:
        return ("at", item_at)
    scan = _number(snapshot.get("scan"))
    if scan > 0 and "scanSeq" not in item and "at" not in item:
        return ("scan", scan)
    return None


class HistoryStore:
    """One process's thread-safe writer. Rolls forward without replacing segments."""

    def __init__(self, directory: Path | str, *, max_file_bytes: int = 4 * 1024 * 1024,
                 clock=time.time):
        if type(max_file_bytes) is not int or max_file_bytes < 1:
            raise ValueError("日志分段大小必须为正整数")
        self.directory = Path(directory)
        self.max_file_bytes = max_file_bytes
        self.clock = clock
        self._lock = threading.RLock()
        self._session = None
        self._queries = {}
        self._segments = {}

    def _append(self, stream: str, record: dict):
        day = dt.datetime.fromtimestamp(record["at"]).date().isoformat()
        folder = self.directory / "Logs" / day
        folder.mkdir(parents=True, exist_ok=True)
        encoded = (json.dumps(record, ensure_ascii=False, separators=(",", ":"),
                              allow_nan=False) + "\n").encode("utf-8")
        if len(encoded) > MAX_LINE_BYTES:
            raise ValueError("单条日志超过大小上限")
        cache_key = (day, stream)
        index = self._segments.get(cache_key)
        if index is None:
            pattern = re.compile(rf"^{stream}(?:\.(\d+))?\.jsonl$")
            index = 0
            with os.scandir(folder) as entries:
                for entry in entries:
                    match = pattern.fullmatch(entry.name)
                    if match and entry.is_file(follow_symlinks=False):
                        index = max(index, int(match.group(1) or 0))
        while True:
            filename = f"{stream}.jsonl" if index == 0 else f"{stream}.{index:04d}.jsonl"
            path = folder / filename
            size = path.stat().st_size if path.exists() else 0
            # A crashed partial final line stays intact in its old segment.
            partial = False
            if size:
                with path.open("rb") as handle:
                    handle.seek(-1, os.SEEK_END)
                    partial = handle.read(1) != b"\n"
            if size and (partial or size + len(encoded) > self.max_file_bytes):
                index += 1
                continue
            with path.open("ab") as handle:
                handle.write(encoded)
            self._segments = {key: value for key, value in self._segments.items() if key[0] == day}
            self._segments[cache_key] = index
            return

    def event(self, kind: str, data: dict):
        if not isinstance(data, dict):
            raise ValueError("事件数据必须为对象")
        with self._lock:
            record = {**data, "schema": SCHEMA, "at": self.clock(), "type": str(kind)[:64]}
            self._append("events", record)

    def snapshot(self, snapshot: dict) -> int:
        """Write each completed query once; changing price/bag alone is not a query.

        scanSeq is per-item, scoped to the addon session. For older addons we
        prefer item.at, then snapshot.scan; snapshot.seq is only a refresh token.
        Event extraction remains the caller Journal's responsibility.
        """
        items = snapshot.get("items", [])
        if not isinstance(items, list) or len(items) > MAX_ITEMS:
            raise ValueError("行情物品最多支持30条")
        with self._lock:
            session = str(snapshot.get("session", ""))[:128]
            if session != self._session:
                self._session, self._queries = session, {}
            written = 0
            present = set()
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_id = _integer(item.get("id"))
                if not item_id:
                    continue
                present.add(item_id)
                key = query_identity(snapshot, item)
                if key is None:
                    continue
                seq = _integer(item.get("scanSeq"))
                item_at = _number(item.get("at"))
                scan = _number(snapshot.get("scan"))
                if self._queries.get(item_id) == key:
                    continue
                received = self.clock()
                at = item_at if item_at > 0 else (scan if scan > 0 else received)
                point = _point(item, at)
                record = {**point, "schema": SCHEMA, "session": session,
                          "recordedAt": received, "scan": scan, "scanSeq": seq}
                self._append("market", record)
                self._queries[item_id] = key
                written += 1
            self._queries = {key: value for key, value in self._queries.items() if key in present}
            return written


def _window(start, end):
    start, end = _number(start, None), _number(end, None)
    if start is None or end is None or start < 0 or end < start or end - start > MAX_WINDOW_SECONDS:
        raise ValueError("历史查询需指定有效时间范围，最长24小时")
    try:
        dt.datetime.fromtimestamp(start)
        dt.datetime.fromtimestamp(end)
    except (ValueError, OSError, OverflowError):
        raise ValueError("历史查询时间超出有效范围") from None
    return start, end


def _positive_limit(value, name, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"{name}超出允许范围")
    return value


def _issue(result, reason):
    if reason not in result["issues"]:
        result["issues"].append(reason)


def _paths(directory, stream, start, end, max_files, result):
    first = dt.datetime.fromtimestamp(start).date()
    last = dt.datetime.fromtimestamp(end).date()
    pattern = re.compile(rf"^{stream}(?:\.(\d+))?\.jsonl$")
    paths, count = [], 0
    day = first
    while day <= last:
        folder = Path(directory) / "Logs" / day.isoformat()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    count += 1
                    if count > max(1024, max_files * 4):
                        result["truncated"] = True
                        _issue(result, "directory_limit")
                        break
                    match = pattern.fullmatch(entry.name)
                    if match and entry.is_file(follow_symlinks=False):
                        paths.append((day, int(match.group(1) or 0), Path(entry.path)))
        except FileNotFoundError:
            pass
        except OSError:
            _issue(result, "read_error")
        if count > max(1024, max_files * 4):
            break
        day += dt.timedelta(days=1)
    paths.sort(key=lambda row: (row[0], row[1]))
    if len(paths) > max_files:
        result["truncated"] = True
        _issue(result, "file_limit")
        paths = paths[-max_files:]
    return [row[2] for row in paths]


def _forward_lines(handle, max_scan_bytes, result):
    while True:
        remaining = max_scan_bytes - result["scanned_bytes"]
        if remaining <= 0:
            if handle.read(1):
                result["truncated"] = True
                _issue(result, "byte_limit")
            return
        line = handle.readline(min(MAX_LINE_BYTES, remaining) + 1)
        if not line:
            return
        result["scanned_bytes"] += len(line)
        if len(line) > remaining:
            result["truncated"] = True
            _issue(result, "byte_limit")
            return
        yield line


def _reverse_lines(handle, max_scan_bytes, result):
    """Read complete append records backwards with at most one bounded carry."""
    position = handle.seek(0, os.SEEK_END)
    carry, tail = b"", True
    while position:
        remaining = max_scan_bytes - result["scanned_bytes"]
        if remaining <= 0:
            result["truncated"] = True
            _issue(result, "byte_limit")
            return
        size = min(position, remaining, 64 * 1024)
        position -= size
        handle.seek(position)
        block = handle.read(size)
        if len(block) != size:
            _issue(result, "read_error")
            return
        result["scanned_bytes"] += len(block)
        parts = (block + carry).split(b"\n")
        carry = parts[0]
        for part in reversed(parts[1:]):
            if tail:
                tail = False
                if part:
                    _issue(result, "partial_line")
                    if len(part) > MAX_LINE_BYTES:
                        result["truncated"] = True
                        _issue(result, "line_limit")
                        return
                continue
            yield part + b"\n"
        if len(carry) >= MAX_LINE_BYTES:
            result["truncated"] = True
            _issue(result, "line_limit")
            if tail:
                _issue(result, "partial_line")
            return
    if tail:
        if carry:
            _issue(result, "partial_line")
    else:
        yield carry + b"\n"


def _read(directory, stream, start, end, max_files, max_scan_bytes, result, *, newest=False):
    paths = _paths(directory, stream, start, end, max_files, result)
    for path in reversed(paths) if newest else paths:
        try:
            with path.open("rb") as handle:
                lines = _reverse_lines if newest else _forward_lines
                for line in lines(handle, max_scan_bytes, result):
                    if result["scanned"] >= MAX_SCAN_RECORDS:
                        result["truncated"] = True
                        _issue(result, "record_limit")
                        return
                    if len(line) > MAX_LINE_BYTES:
                        result["truncated"] = True
                        _issue(result, "line_limit")
                        break
                    if not line.endswith(b"\n"):
                        _issue(result, "partial_line")
                        break
                    result["scanned"] += 1
                    try:
                        row = json.loads(line)
                    except (ValueError, UnicodeError, RecursionError):
                        _issue(result, "malformed_line")
                        continue
                    if not isinstance(row, dict):
                        _issue(result, "malformed_line")
                        continue
                    at = _number(row.get("at"), None)
                    if at is not None and start <= at <= end:
                        yield row
                if "byte_limit" in result["issues"]:
                    return
        except OSError:
            _issue(result, "read_error")


def _result():
    return {"truncated": False, "issues": [], "scanned": 0, "scanned_bytes": 0}


def load_history(directory: Path | str, item_id: int, start: float, end: float, *,
                 max_points: int = 5000, max_scan_bytes: int = 32 * 1024 * 1024,
                 max_files: int = 128, newest: bool = False) -> dict:
    """Return time-sorted points; price=None means an explicit chart gap.

    At most 24 hours are read. When capped, truncated and issues identify the
    incomplete result; the GUI must not imply that an incomplete plot is full.
    newest=True prioritizes the latest append records within the same limits.
    The first encountered copy of a query wins (latest copy in newest mode).
    Append order is not assumed to be timestamp order; returned points are sorted.
    """
    start, end = _window(start, end)
    _positive_limit(item_id, "物品ID", 10_000_000)
    _positive_limit(max_points, "数据点上限", 100_000)
    _positive_limit(max_files, "文件上限", 4096)
    _positive_limit(max_scan_bytes, "扫描字节上限", 128 * 1024 * 1024)
    if type(newest) is not bool:
        raise ValueError("历史查询顺序无效")
    result = _result()
    points, seen_queries = [], set()
    for row in _read(directory, "market", start, end, max_files, max_scan_bytes, result, newest=newest):
        if row.get("itemId", row.get("id")) != item_id:
            continue
        session, sequence = row.get("session"), _integer(row.get("scanSeq"))
        if row.get("schema") == SCHEMA and isinstance(session, str) and 0 < len(session) <= 128 and sequence:
            # Restarting the desktop can append the addon's last completed
            # query again. Count its durable identity once, before the cap.
            query = (session, item_id, sequence)
            if query in seen_queries:
                continue
            seen_queries.add(query)
        if len(points) >= max_points:
            result["truncated"] = True
            _issue(result, "point_limit")
            break
        point = _point(row, row["at"])
        if row.get("schema") != SCHEMA:
            point.update(price=None, valid=False, priceStatus="unknown")
        points.append(point)
    if newest:
        points.reverse()
    points.sort(key=lambda point: point["at"])
    result["points"] = points
    return result


def load_events(directory: Path | str, start: float, end: float, *, limit: int = 200,
                offset: int = 0, max_scan_bytes: int = 8 * 1024 * 1024,
                max_files: int = 128) -> dict:
    """Read one bounded page in chronological append order within a date window.

    next_offset is present only when another row has actually been observed.
    Scanning limits can terminate the available pages; inspect issues as well.
    """
    start, end = _window(start, end)
    _positive_limit(limit, "日志页大小", 1000)
    if type(offset) is not int or not 0 <= offset <= 100_000:
        raise ValueError("日志页偏移超出允许范围")
    _positive_limit(max_files, "文件上限", 4096)
    _positive_limit(max_scan_bytes, "扫描字节上限", 128 * 1024 * 1024)
    result = _result()
    events, matched, more = [], 0, False
    seen_events = set()
    for row in _read(directory, "events", start, end, max_files, max_scan_bytes, result):
        session, event = row.get("session"), row.get("event")
        sequence = _integer(event.get("seq")) if isinstance(event, dict) else 0
        if (row.get("schema") == SCHEMA and row.get("type") == "addon"
                and isinstance(session, str) and 0 < len(session) <= 128 and sequence):
            # The addon replays its bounded event buffer after desktop restart.
            # Offset and page size count distinct proven events, not replays.
            identity = (session, sequence)
            if identity in seen_events:
                continue
            seen_events.add(identity)
        if matched >= offset:
            if len(events) >= limit:
                more = True
                break
            events.append(row)
        matched += 1
    if more:
        result["truncated"] = True
        _issue(result, "page_limit")
    result.update(events=events, next_offset=(offset + len(events) if more else None))
    return result
