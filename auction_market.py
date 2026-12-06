"""Independent, complete auction captures and their rolling 30-day prices.

Prices are the raw lowest buyout in copper per unit supplied by a completed
capture. This store never reads trading rules, account data, or trade ledgers.
Every operation owns and closes its connection, including on failure.
"""
from __future__ import annotations

from contextlib import contextmanager
import math
from pathlib import Path
import sqlite3
from data_upgrade import backup_before_migration
import threading
import time


RETENTION_SECONDS = 30 * 86400
MAX_SNAPSHOT_ITEMS = 100_000
# More than one capture per minute for the whole retention window. Reject an
# abnormal producer instead of silently dropping history to satisfy a limit.
MAX_MARKET_CAPTURES = RETENTION_SECONDS // 60 + 1
MAX_PAGE_SIZE = 500
MAX_FUTURE_SECONDS = 300
_APPLICATION_ID = 0x57414D31
_SCHEMA_VERSION = 2
_FAVORITES_SCHEMA = """CREATE TABLE favorites (
    item_id INTEGER PRIMARY KEY CHECK(item_id BETWEEN 1 AND 2147483647),
    name TEXT NOT NULL)"""


class MarketWriteCancelled(RuntimeError):
    """A cancelled market write was rolled back before publication."""


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled():
        raise MarketWriteCancelled("行情入库已取消")


def _integer(value, label, minimum=0, maximum=2**63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label}超出允许范围")
    return value


def _number(value, label):
    if type(value) not in (int, float):
        raise ValueError(f"{label}必须为有限正数")
    try:
        result = float(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{label}必须为有限正数") from exc
    if not math.isfinite(result) or result <= 0:
        raise ValueError(f"{label}必须为有限正数")
    return result


def _text(value, label, maximum=256, *, allow_empty=False):
    if not isinstance(value, str) or (not value.strip() and not allow_empty) or len(value) > maximum:
        raise ValueError(f"{label}为空或超过长度上限")
    if any(ord(character) < 32 for character in value):
        raise ValueError(f"{label}含有控制字符")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise ValueError(f"{label}含有无效字符") from exc
    return value.strip()


def _now(value):
    return _number(time.time() if value is None else value, "当前时间")


def _pagination(offset, limit):
    return (_integer(offset, "分页偏移"),
            _integer(limit, "每页数量", 1, MAX_PAGE_SIZE))


def _summary(row):
    if row is None:
        return {"lastCapture": 0, "marketKey": "", "marketLabel": "",
                "itemCount": 0, "rowCount": 0}
    return {"lastCapture": row["observed_at"], "marketKey": row["market_key"],
            "marketLabel": row["market_label"], "itemCount": row["item_count"],
            "rowCount": row["row_count"]}


class AuctionMarketStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._initialized = False
        self._initialization_lock = threading.Lock()

    def _ensure_initialized(self):
        if not self._initialized:
            with self._initialization_lock:
                if not self._initialized:
                    self._initialize()
                    self._initialized = True

    def _open(self):
        connection = sqlite3.connect(self.path, timeout=1.5, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=1500")
            return connection
        except BaseException:
            connection.close()
            raise

    @contextmanager
    def _connection(self, *, write=False, initialize=True, cancelled=None):
        _check_cancelled(cancelled)
        if initialize:
            self._ensure_initialized()
        _check_cancelled(cancelled)
        connection = self._open()
        progress_error = None

        def check_progress():
            nonlocal progress_error
            try:
                _check_cancelled(cancelled)
            except BaseException as exc:
                progress_error = exc
                return 1
            return 0

        try:
            if cancelled is not None:
                connection.set_progress_handler(check_progress, 1000)
            _check_cancelled(cancelled)
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            _check_cancelled(cancelled)
            yield connection
            _check_cancelled(cancelled)
            connection.commit()
        except BaseException as exc:
            # A still-active cancellation callback must not interrupt rollback.
            if cancelled is not None:
                connection.set_progress_handler(None, 0)
            connection.rollback()
            if progress_error is not None:
                raise progress_error from exc
            raise
        finally:
            connection.close()

    def _initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = self._open()
        try:
            application = connection.execute("PRAGMA application_id").fetchone()[0]
            tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if application == _APPLICATION_ID and version == 1:
                backup_before_migration(connection, self.path, version, _SCHEMA_VERSION)
            # This must precede the first schema transaction to take effect.
            if not application and not tables and not version:
                connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
        finally:
            connection.close()
        with self._connection(write=True, initialize=False) as connection:
            application = connection.execute("PRAGMA application_id").fetchone()[0]
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if application == _APPLICATION_ID:
                if version not in (1, _SCHEMA_VERSION):
                    raise ValueError("不支持此版本的拍卖行情数据库")
                if version == 1:
                    connection.execute(_FAVORITES_SCHEMA)
                    connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            elif application or tables or version:
                raise ValueError("指定文件不是独立拍卖行情数据库")
            else:
                for statement in (
                    """CREATE TABLE settings (
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                        enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
                        interval_minutes INTEGER NOT NULL CHECK(interval_minutes BETWEEN 1 AND 10080))""",
                    """CREATE TABLE captures (
                        capture_id INTEGER PRIMARY KEY,
                        market_key TEXT NOT NULL, scan_id TEXT NOT NULL,
                        market_label TEXT NOT NULL, observed_at REAL NOT NULL,
                        item_count INTEGER NOT NULL, row_count INTEGER NOT NULL,
                        UNIQUE(market_key,scan_id))""",
                    "CREATE INDEX captures_expiry ON captures(observed_at)",
                    "CREATE INDEX captures_market_time ON captures(market_key,observed_at DESC,capture_id DESC)",
                    """CREATE TABLE prices (
                        capture_id INTEGER NOT NULL REFERENCES captures(capture_id) ON DELETE CASCADE,
                        market_key TEXT NOT NULL, item_id INTEGER NOT NULL,
                        observed_at REAL NOT NULL, price REAL NOT NULL CHECK(price>0),
                        PRIMARY KEY(capture_id,item_id)) WITHOUT ROWID""",
                    "CREATE INDEX prices_history ON prices(market_key,item_id,observed_at,capture_id)",
                    """CREATE TABLE items (
                        market_key TEXT NOT NULL, item_id INTEGER NOT NULL,
                        name TEXT NOT NULL, price REAL NOT NULL CHECK(price>0),
                        observed_at REAL NOT NULL,
                        capture_id INTEGER NOT NULL REFERENCES captures(capture_id) ON DELETE CASCADE,
                        PRIMARY KEY(market_key,item_id)) WITHOUT ROWID""",
                    "CREATE INDEX items_expiry ON items(observed_at)",
                    "CREATE INDEX items_capture ON items(capture_id)",
                    _FAVORITES_SCHEMA,
                ):
                    connection.execute(statement)
                connection.execute("INSERT INTO settings VALUES (1,1,30)")
                connection.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
        connection = self._open()
        try:
            connection.execute("PRAGMA journal_mode=WAL")
        finally:
            connection.close()

    def settings(self):
        with self._connection() as connection:
            row = connection.execute("SELECT enabled,interval_minutes FROM settings WHERE singleton=1").fetchone()
            return {"enabled": bool(row["enabled"]), "intervalMinutes": row["interval_minutes"]}

    def set_settings(self, enabled, interval_minutes):
        if type(enabled) is not bool:
            raise ValueError("自动采集开关必须为布尔值")
        interval = _integer(interval_minutes, "采集间隔", 1, 10080)
        with self._connection(write=True) as connection:
            connection.execute("UPDATE settings SET enabled=?,interval_minutes=? WHERE singleton=1",
                               (int(enabled), interval))
        return {"enabled": enabled, "intervalMinutes": interval}

    @staticmethod
    def _prune(connection, now):
        cutoff = now - RETENTION_SECONDS
        # FK cascades remove points and obsolete latest-item metadata together.
        count = connection.execute("DELETE FROM captures WHERE observed_at < ?", (cutoff,)).rowcount
        if count:
            # Released pages are also reused by SQLite. Incremental shrinkage is
            # bounded and remains part of the same atomic write transaction.
            connection.execute("PRAGMA incremental_vacuum(64)")
        return {"capturesDeleted": count, "cutoff": cutoff}

    def prune(self, now=None, *, cancelled=None):
        current = _now(now)
        with self._connection(write=True, cancelled=cancelled) as connection:
            result = self._prune(connection, current)
        return result

    def commit_snapshot(self, *, scan_id, market_key, market_label,
                        observed_at, items, row_count=0, now=None, cancelled=None):
        """Atomically accept one complete capture; replay preserves the first.

        ``market_key`` is a server/scope identity from the game, never an
        account identity. An empty item list is a complete empty auction house.
        Invalid, duplicate, over-capacity, or out-of-window captures are rejected.
        ``cancelled``, when supplied, aborts with ``MarketWriteCancelled`` and
        preserves all existing captures, prices, and retention metadata.
        """
        _check_cancelled(cancelled)
        scan_id = _text(scan_id, "采集标识")
        market_key = _text(market_key, "市场标识", 512)
        market_label = _text(market_label, "市场名称", 512)
        current = _now(now)
        observed_at = _number(observed_at, "采集时间")
        if not current - RETENTION_SECONDS <= observed_at <= current + MAX_FUTURE_SECONDS:
            raise ValueError("采集时间不在有效范围内")
        row_count = _integer(row_count, "拍卖行数")
        if not isinstance(items, list) or len(items) > MAX_SNAPSHOT_ITEMS:
            raise ValueError("完整行情最多支持100000种物品")
        normalized, identities = [], set()
        for index, item in enumerate(items):
            if index % 256 == 0:
                _check_cancelled(cancelled)
            if not isinstance(item, dict):
                raise ValueError("行情物品必须为对象")
            item_id = _integer(item.get("itemId"), "物品ID", 1, 2**31 - 1)
            if item_id in identities:
                raise ValueError("完整行情含有重复物品ID")
            identities.add(item_id)
            normalized.append((item_id, _text(item.get("name"), "物品名称", 512, allow_empty=True),
                               _number(item.get("price"), "最低单价")))
        with self._connection(write=True, cancelled=cancelled) as connection:
            existing = connection.execute(
                "SELECT * FROM captures WHERE market_key=? AND scan_id=?", (market_key, scan_id)).fetchone()
            if existing is not None:
                return {**_summary(existing), "inserted": False}
            self._prune(connection, current)
            count = connection.execute("SELECT COUNT(*) FROM captures WHERE market_key=?", (market_key,)).fetchone()[0]
            if count >= MAX_MARKET_CAPTURES:
                raise ValueError("30天采集次数超过安全上限，请检查采集频率")
            capture_id = connection.execute(
                """INSERT INTO captures(market_key,scan_id,market_label,observed_at,item_count,row_count)
                   VALUES (?,?,?,?,?,?)""",
                (market_key, scan_id, market_label, observed_at, len(normalized), row_count)).lastrowid
            connection.executemany(
                "INSERT INTO prices(capture_id,market_key,item_id,observed_at,price) VALUES (?,?,?,?,?)",
                ((capture_id, market_key, item_id, observed_at, price)
                 for item_id, name, price in normalized))
            connection.executemany(
                """INSERT INTO items(market_key,item_id,name,price,observed_at,capture_id) VALUES (?,?,?,?,?,?)
                   ON CONFLICT(market_key,item_id) DO UPDATE SET
                       name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE items.name END,
                       price=excluded.price,
                       observed_at=excluded.observed_at,capture_id=excluded.capture_id
                   WHERE excluded.observed_at >= items.observed_at""",
                ((market_key, item_id, name, price, observed_at, capture_id)
                 for item_id, name, price in normalized))
            result = {"lastCapture": observed_at, "marketKey": market_key, "marketLabel": market_label,
                      "itemCount": len(normalized), "rowCount": row_count, "inserted": True}
        return result

    def markets(self):
        cutoff = _now(None) - RETENTION_SECONDS
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT c.* FROM (SELECT DISTINCT market_key FROM captures) markets
                   JOIN captures c ON c.capture_id=(SELECT latest.capture_id FROM captures latest
                       WHERE latest.market_key=markets.market_key
                       ORDER BY latest.observed_at DESC,latest.capture_id DESC LIMIT 1)
                   WHERE c.observed_at >= ?
                   ORDER BY c.observed_at DESC,c.capture_id DESC""", (cutoff,)).fetchall()
            return [_summary(row) for row in rows]

    def status(self):
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM captures WHERE observed_at >= ? ORDER BY observed_at DESC,capture_id DESC LIMIT 1",
                (_now(None) - RETENTION_SECONDS,)).fetchone()
            return _summary(row)

    def search(self, market_key, query="", offset=0, limit=50):
        market_key = _text(market_key, "市场标识", 512)
        if not isinstance(query, str) or len(query) > 512 or "\x00" in query:
            raise ValueError("搜索内容无效或过长")
        offset, limit = _pagination(offset, limit)
        query = query.strip()
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        clauses = "market_key=? AND observed_at>=?"
        parameters = [market_key, _now(None) - RETENTION_SECONDS]
        if query:
            clauses += " AND (CAST(item_id AS TEXT) LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\')"
            parameters.extend(["%" + escaped + "%"] * 2)
        with self._connection() as connection:
            total = connection.execute(f"SELECT COUNT(*) FROM items WHERE {clauses}", parameters).fetchone()[0]
            rows = connection.execute(
                f"SELECT item_id,name,price,observed_at FROM items WHERE {clauses} ORDER BY item_id LIMIT ? OFFSET ?",
                (*parameters, limit, offset)).fetchall()
            return {"items": [{"itemId": row["item_id"], "name": row["name"], "price": row["price"],
                               "observedAt": row["observed_at"]} for row in rows], "total": total}

    def favorites(self, market_key, offset=0, limit=30):
        market_key = _text(market_key, "市场标识", 512, allow_empty=True)
        offset, limit = _pagination(offset, limit)
        cutoff = _now(None) - RETENTION_SECONDS
        with self._connection() as connection:
            total = connection.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]
            rows = connection.execute(
                """SELECT f.item_id,
                          CASE WHEN i.name<>'' THEN i.name ELSE f.name END AS name,
                          i.price,i.observed_at
                   FROM favorites f LEFT JOIN items i
                       ON i.item_id=f.item_id AND i.market_key=? AND i.observed_at>=?
                   ORDER BY f.item_id LIMIT ? OFFSET ?""",
                (market_key, cutoff, limit, offset)).fetchall()
            return {"items": [{"itemId": row["item_id"], "name": row["name"], "price": row["price"],
                               "at": row["observed_at"], "observedAt": row["observed_at"]}
                              for row in rows], "total": total}

    def is_favorite(self, item_id):
        item_id = _integer(item_id, "物品ID", 1, 2**31 - 1)
        with self._connection() as connection:
            return connection.execute("SELECT 1 FROM favorites WHERE item_id=?", (item_id,)).fetchone() is not None

    def set_favorite(self, item_id, name, enabled):
        item_id = _integer(item_id, "物品ID", 1, 2**31 - 1)
        name = _text(name, "物品名称", 512, allow_empty=True)
        if type(enabled) is not bool:
            raise ValueError("收藏开关必须为布尔值")
        with self._connection(write=True) as connection:
            if enabled:
                connection.execute(
                    """INSERT INTO favorites(item_id,name) VALUES (?,?)
                       ON CONFLICT(item_id) DO UPDATE SET name=excluded.name
                       WHERE excluded.name<>'' AND excluded.name<>favorites.name""", (item_id, name))
            else:
                connection.execute("DELETE FROM favorites WHERE item_id=?", (item_id,))
        return {"itemId": item_id, "favorite": enabled}

    def history(self, market_key, item_id, *, now=None):
        market_key = _text(market_key, "市场标识", 512)
        item_id = _integer(item_id, "物品ID", 1, 2**31 - 1)
        cutoff = _now(now) - RETENTION_SECONDS
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT observed_at,price FROM prices WHERE market_key=? AND item_id=? AND observed_at>=?
                   ORDER BY observed_at,capture_id""", (market_key, item_id, cutoff)).fetchall()
            return [{"at": row["observed_at"], "price": row["price"]} for row in rows]

    def history_page(self, market_key, item_id, offset=0, limit=50, now=None):
        market_key = _text(market_key, "市场标识", 512)
        item_id = _integer(item_id, "物品ID", 1, 2**31 - 1)
        offset, limit = _pagination(offset, limit)
        parameters = (market_key, item_id, _now(now) - RETENTION_SECONDS)
        where = "market_key=? AND item_id=? AND observed_at>=?"
        with self._connection() as connection:
            total = connection.execute(f"SELECT COUNT(*) FROM prices WHERE {where}", parameters).fetchone()[0]
            rows = connection.execute(
                f"SELECT observed_at,price FROM prices WHERE {where} ORDER BY observed_at,capture_id LIMIT ? OFFSET ?",
                (*parameters, limit, offset)).fetchall()
            return {"items": [{"at": row["observed_at"], "price": row["price"]} for row in rows], "total": total}
