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
from wow_auction.inventory import MAX_INVENTORY_ITEMS
from wow_auction.storage.data_upgrade import backup_before_migration
import threading
import time


RETENTION_SECONDS = 30 * 86400
MAX_SNAPSHOT_ITEMS = 100_000
# More than one capture per minute for the whole retention window. Reject an
# abnormal producer instead of silently dropping history to satisfy a limit.
MAX_MARKET_CAPTURES = RETENTION_SECONDS // 60 + 1
MAX_PAGE_SIZE = 500
MAX_LEADERBOARD_ITEMS = 1000
MAX_FUTURE_SECONDS = 300
_APPLICATION_ID = 0x57414D31
_SCHEMA_VERSION = 4
MAX_QUANTITY = 2**53 - 1
LEADERBOARD_TIMEOUT_SECONDS = 5.0
_WINDOWS = {1800, 3600, 14400, 28800, 86400}
_BOARDS = {"favorites", "volatility", "gainers", "losers", "quantity"}
_MAX_REAL = 1.7976931348623157e308
_QUANTITY_SQL = f"quantity INTEGER CHECK(quantity IS NULL OR (typeof(quantity)='integer' AND quantity BETWEEN 1 AND {MAX_QUANTITY}))"
_ITEMS_SCHEMA = f"""CREATE TABLE {{table}} (
    market_key TEXT NOT NULL, item_id INTEGER NOT NULL,
    name TEXT NOT NULL, price REAL CHECK(price IS NULL OR (price>0 AND price<={_MAX_REAL})),
    observed_at REAL NOT NULL,
    capture_id INTEGER NOT NULL REFERENCES captures(capture_id) ON DELETE CASCADE,
    {_QUANTITY_SQL},
    CHECK(price IS NOT NULL OR quantity IS NOT NULL),
    PRIMARY KEY(market_key,item_id)) WITHOUT ROWID"""
_FAVORITES_SCHEMA = """CREATE TABLE favorites (
    item_id INTEGER PRIMARY KEY CHECK(item_id BETWEEN 1 AND 2147483647),
    name TEXT NOT NULL)"""
_BLOCKED_SCHEMA = """CREATE TABLE blocked_items (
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


def _leaderboard_sql(board):
    """Rank by one metric, then load only the requested page in the same statement."""
    valid_price = "i.price>0 AND i.price<=:max_real"
    valid_quantity = "typeof(i.quantity)='integer' AND i.quantity BETWEEN 1 AND :max_quantity"
    if board == "favorites":
        base = """SELECT f.item_id, f.name AS fallback_name
                  FROM favorites f WHERE NOT EXISTS (
                      SELECT 1 FROM blocked_items b WHERE b.item_id=f.item_id)"""
    else:
        valid_item = (f":known=1 AND {valid_quantity}" if board == "quantity" else
                      f"({valid_price}) OR ({valid_quantity})")
        base = f"""SELECT i.item_id, i.quantity FROM items i
                   WHERE i.market_key=:market AND i.capture_id=:capture AND ({valid_item})
                     AND NOT EXISTS (SELECT 1 FROM blocked_items b WHERE b.item_id=i.item_id)"""

    history = """FROM prices p INDEXED BY prices_history
                 WHERE p.market_key=:market AND p.item_id=c.item_id
                   AND p.observed_at BETWEEN :cutoff AND :as_of
                   AND p.price>0 AND p.price<=:max_real"""

    # SQLite takes the price from the unique row with MAX(capture_id).
    points = f"SELECT p.price, MAX(p.capture_id) {history} GROUP BY p.observed_at"
    first = f"(SELECT price FROM ({points} ORDER BY p.observed_at LIMIT 1))"
    last = f"(SELECT p.price {history} ORDER BY p.observed_at DESC, p.capture_id DESC LIMIT 1)"
    change = f"({last}/{first}-1.0)*100.0"
    volatility = f"""(SELECT ((MAX(price)-MIN(price))/MIN(price))*100.0
                      FROM ({points}) HAVING COUNT(*)>=2)"""

    source = "base"
    scores = ""
    if board == "favorites":
        order = "item_id"
    elif board == "quantity":
        order = "quantity DESC, item_id"
    else:
        # A single timestamp gives zero change, excluded by both sign filters.
        metric = volatility if board == "volatility" else change
        scores = f"scored AS MATERIALIZED (SELECT c.item_id, {metric} AS score FROM base c),"
        eligible = {"gainers": "score>0", "losers": "score<0", "volatility": "score>=0"}[board]
        source = f"scored WHERE {eligible} AND ABS(score)<=:max_real"
        order = "score ASC, item_id" if board == "losers" else "score DESC, item_id"
        if board == "volatility":
            volatility = "c.score"
        else:
            change = "c.score"

    name = "CASE WHEN i.name<>'' THEN i.name ELSE c.fallback_name END" if board == "favorites" else "i.name"
    return f"""WITH base AS NOT MATERIALIZED ({base}),
        {scores}
        ranked AS MATERIALIZED (SELECT * FROM {source} ORDER BY {order} LIMIT :max_items),
        totals AS (SELECT COUNT(*) AS total FROM ranked),
        page AS MATERIALIZED (SELECT * FROM ranked ORDER BY {order} LIMIT :limit OFFSET :offset),
        details AS MATERIALIZED (
            SELECT c.*, {name} AS display_name,
                CASE WHEN i.capture_id=:capture AND {valid_price} THEN i.price END AS price,
                CASE WHEN i.capture_id=:capture THEN i.observed_at END AS observed_at,
                CASE WHEN :known=0 THEN NULL
                     WHEN i.capture_id=:capture THEN CASE WHEN {valid_quantity} THEN i.quantity END
                     ELSE 0 END AS display_quantity,
                (SELECT COUNT(DISTINCT p.observed_at) {history}) AS sample_count,
                {change} AS change_raw,
                {volatility} AS volatility_raw
            FROM page c LEFT JOIN items i ON i.market_key=:market AND i.item_id=c.item_id
                AND i.observed_at BETWEEN :retention AND :as_of)
        SELECT item_id, display_name AS name, price, observed_at, display_quantity AS quantity,
               sample_count, total,
               CASE WHEN sample_count>=2 AND ABS(change_raw)<=:max_real THEN change_raw END AS change_pct,
               CASE WHEN sample_count>=2 AND ABS(volatility_raw)<=:max_real THEN volatility_raw END AS volatility_pct
        FROM totals LEFT JOIN details ON 1 ORDER BY {order}"""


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
            if application == _APPLICATION_ID and version in (1, 2, 3):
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
                if version not in (1, 2, 3, _SCHEMA_VERSION):
                    raise ValueError("不支持此版本的拍卖行情数据库")
                if version == 1:
                    connection.execute(_FAVORITES_SCHEMA)
                if version in (1, 2):
                    self._upgrade_quantities(connection)
                if version in (1, 2, 3):
                    connection.execute(_BLOCKED_SCHEMA)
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
                        quantity_known INTEGER NOT NULL DEFAULT 0 CHECK(quantity_known IN (0,1)),
                        UNIQUE(market_key,scan_id))""",
                    "CREATE INDEX captures_expiry ON captures(observed_at)",
                    "CREATE INDEX captures_market_time ON captures(market_key,observed_at DESC,capture_id DESC)",
                    f"""CREATE TABLE prices (
                        capture_id INTEGER NOT NULL REFERENCES captures(capture_id) ON DELETE CASCADE,
                        market_key TEXT NOT NULL, item_id INTEGER NOT NULL,
                        observed_at REAL NOT NULL, price REAL NOT NULL CHECK(price>0),
                        {_QUANTITY_SQL},
                        PRIMARY KEY(capture_id,item_id)) WITHOUT ROWID""",
                    "CREATE INDEX prices_history ON prices(market_key,item_id,observed_at,capture_id)",
                    _ITEMS_SCHEMA.format(table="items"),
                    "CREATE INDEX items_expiry ON items(observed_at)",
                    "CREATE INDEX items_capture ON items(capture_id)",
                    "CREATE INDEX items_capture_quantity ON items(capture_id,quantity DESC,item_id)",
                    _FAVORITES_SCHEMA,
                    _BLOCKED_SCHEMA,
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

    @staticmethod
    def _upgrade_quantities(connection):
        connection.execute("ALTER TABLE captures ADD COLUMN quantity_known INTEGER NOT NULL DEFAULT 0 CHECK(quantity_known IN (0,1))")
        connection.execute(f"ALTER TABLE prices ADD COLUMN {_QUANTITY_SQL}")
        schema_objects = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type IN ('index','trigger') AND tbl_name='items' AND sql IS NOT NULL"
        ).fetchall()
        connection.execute(_ITEMS_SCHEMA.format(table="items_v3"))
        connection.execute("""INSERT INTO items_v3(market_key,item_id,name,price,observed_at,capture_id)
                              SELECT market_key,item_id,name,price,observed_at,capture_id FROM items""")
        connection.execute("DROP TABLE items")
        connection.execute("ALTER TABLE items_v3 RENAME TO items")
        for schema_object in schema_objects:
            connection.execute(schema_object["sql"])
        connection.execute("CREATE INDEX items_capture_quantity ON items(capture_id,quantity DESC,item_id)")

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
                        observed_at, items, row_count=0, now=None, cancelled=None, quantity_known=None):
        """Atomically accept one complete capture; replay preserves the first.

        ``market_key`` is a server/scope identity from the game, never an
        account identity. An empty item list is a complete empty auction house.
        Invalid, duplicate, over-capacity, or out-of-window captures are rejected.
        ``cancelled``, when supplied, aborts with ``MarketWriteCancelled`` and
        preserves all existing captures, prices, and retention metadata.
        Quantity captures supply positive integer quantities for every item;
        an explicitly known empty capture records zero current supply.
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
        if quantity_known is not None and type(quantity_known) is not bool:
            raise ValueError("数量完整性标记必须为布尔值")
        normalized, identities = [], set()
        quantity_rows, quantity_total = 0, 0
        for index, item in enumerate(items):
            if index % 256 == 0:
                _check_cancelled(cancelled)
            if not isinstance(item, dict):
                raise ValueError("行情物品必须为对象")
            item_id = _integer(item.get("itemId"), "物品ID", 1, 2**31 - 1)
            if item_id in identities:
                raise ValueError("完整行情含有重复物品ID")
            identities.add(item_id)
            quantity = None
            if "quantity" in item:
                quantity = _integer(item["quantity"], "在售数量", 1, MAX_QUANTITY)
                quantity_rows += 1
                quantity_total += quantity
                if quantity_total > MAX_QUANTITY:
                    raise ValueError("完整行情在售总数量超过安全上限")
            raw_price = item.get("price")
            price = None if raw_price is None and quantity is not None else _number(raw_price, "最低单价")
            normalized.append((item_id, _text(item.get("name"), "物品名称", 512, allow_empty=True),
                               price, quantity))
        if quantity_rows not in (0, len(items)):
            raise ValueError("完整行情的物品数量字段必须一致")
        inferred_known = bool(items) and quantity_rows == len(items)
        if quantity_known is None:
            quantity_known = inferred_known
        elif items and quantity_known != inferred_known:
            raise ValueError("数量完整性标记与物品数量字段不一致")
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
                """INSERT INTO captures(market_key,scan_id,market_label,observed_at,item_count,row_count,quantity_known)
                   VALUES (?,?,?,?,?,?,?)""",
                (market_key, scan_id, market_label, observed_at, len(normalized), row_count, int(quantity_known))).lastrowid
            connection.executemany(
                "INSERT INTO prices(capture_id,market_key,item_id,observed_at,price,quantity) VALUES (?,?,?,?,?,?)",
                ((capture_id, market_key, item_id, observed_at, price, quantity)
                 for item_id, name, price, quantity in normalized if price is not None))
            connection.executemany(
                """INSERT INTO items(market_key,item_id,name,price,observed_at,capture_id,quantity) VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(market_key,item_id) DO UPDATE SET
                       name=CASE WHEN excluded.name<>'' THEN excluded.name ELSE items.name END,
                       price=excluded.price,
                       quantity=excluded.quantity,
                       observed_at=excluded.observed_at,capture_id=excluded.capture_id
                   WHERE excluded.observed_at >= items.observed_at""",
                ((market_key, item_id, name, price, observed_at, capture_id, quantity)
                 for item_id, name, price, quantity in normalized))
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
            pattern = "%" + escaped + "%"
            if query.isascii() and query.isdigit():
                clauses += " AND (CAST(item_id AS TEXT) LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\')"
                parameters.extend((pattern, pattern))
            else:
                clauses += " AND name LIKE ? ESCAPE '\\'"
                parameters.append(pattern)
        with self._connection() as connection:
            total = connection.execute(f"SELECT COUNT(*) FROM items WHERE {clauses}", parameters).fetchone()[0]
            rows = connection.execute(
                f"SELECT item_id,name,price,observed_at FROM items WHERE {clauses} ORDER BY item_id LIMIT ? OFFSET ?",
                (*parameters, limit, offset)).fetchall()
            return {"items": [{"itemId": row["item_id"], "name": row["name"], "price": row["price"],
                               "observedAt": row["observed_at"]} for row in rows], "total": total}

    def latest_items(self, market_key, item_ids):
        """Batch sell-one quotes from one complete capture in the selected market."""
        market_key = _text(market_key, "市场标识", 512)
        if not isinstance(item_ids, (list, tuple, set)) or len(item_ids) > MAX_INVENTORY_ITEMS:
            raise ValueError("库存报价物品数量无效")
        ids = sorted({_integer(value, "物品ID", 1, 2147483647) for value in item_ids})
        if not ids:
            return {}
        with self._connection() as connection:
            capture = connection.execute(
                "SELECT capture_id,observed_at FROM captures WHERE market_key=? AND observed_at>=? "
                "ORDER BY observed_at DESC,capture_id DESC LIMIT 1",
                (market_key, _now(None) - RETENTION_SECONDS)).fetchone()
            if capture is None:
                return {}
            result = {item_id: {"itemId": item_id, "name": "", "rawPrice": 0,
                                "at": capture["observed_at"], "complete": True, "priceStatus": "empty"}
                      for item_id in ids}
            for start in range(0, len(ids), 400):
                batch = ids[start:start + 400]
                placeholders = ",".join("?" for _ in batch)
                rows = connection.execute(
                    f"SELECT i.item_id,i.name,p.price FROM items i LEFT JOIN prices p "
                    f"ON p.capture_id=? AND p.item_id=i.item_id "
                    f"WHERE i.market_key=? AND i.item_id IN ({placeholders})",
                    (capture["capture_id"], market_key, *batch)).fetchall()
                for row in rows:
                    quote = result[row["item_id"]]
                    quote["name"] = row["name"]
                    if row["price"] is not None:
                        quote.update(rawPrice=row["price"], priceStatus="ready")
            return result

    def favorites(self, market_key, offset=0, limit=30):
        return self._preference_items("favorites", market_key, offset, limit)

    def blocked_items(self, market_key, offset=0, limit=30):
        """Global blocked IDs remain reachable even without market history."""
        return self._preference_items("blocked_items", market_key, offset, limit)

    def _preference_items(self, table, market_key, offset, limit):
        market_key = _text(market_key, "市场标识", 512, allow_empty=True)
        offset, limit = _pagination(offset, limit)
        cutoff = _now(None) - RETENTION_SECONDS
        excluded = ("WHERE NOT EXISTS (SELECT 1 FROM blocked_items b WHERE b.item_id=f.item_id)"
                    if table == "favorites" else "")
        with self._connection() as connection:
            total = connection.execute(f"SELECT COUNT(*) FROM {table} f {excluded}").fetchone()[0]
            if table == "favorites":
                total = min(total, MAX_LEADERBOARD_ITEMS)
            rows = connection.execute(
                f"""SELECT f.item_id,
                          CASE WHEN i.name<>'' THEN i.name ELSE f.name END AS name,
                          i.price,i.observed_at
                   FROM {table} f LEFT JOIN items i
                       ON i.item_id=f.item_id AND i.market_key=? AND i.observed_at>=?
                   {excluded} ORDER BY f.item_id LIMIT ? OFFSET ?""",
                (market_key, cutoff, min(limit, max(0, total - offset)), offset)).fetchall()
            return {"items": [{"itemId": row["item_id"], "name": row["name"], "price": row["price"],
                               "at": row["observed_at"], "observedAt": row["observed_at"]}
                              for row in rows], "total": total}

    def leaderboard(self, market_key, board="favorites", window_seconds=3600, offset=0, limit=30, *, now=None):
        """Rank one complete market capture against prices inside its window.

        Favorites and quantity pages select their rows before scanning history.
        All boards exclude globally blocked IDs and expose at most 1000 rows.
        Price boards rank currently listed candidates by their requested metric.
        Only the page needs all metrics. Both reads share one SQLite snapshot.
        """
        market_key = _text(market_key, "市场标识", 512, allow_empty=True)
        if type(board) is not str or board not in _BOARDS:
            raise ValueError("不支持的行情榜单")
        if type(window_seconds) is not int or window_seconds not in _WINDOWS:
            raise ValueError("不支持的行情统计周期")
        offset, limit = _pagination(offset, limit)
        current = _now(now)
        with self._connection() as connection:
            deadline = time.monotonic() + LEADERBOARD_TIMEOUT_SECONDS

            def interrupted():
                return int(time.monotonic() >= deadline)

            connection.set_progress_handler(interrupted, 1000)
            try:
                if interrupted():
                    raise TimeoutError("行情榜单查询超时，请缩短统计周期后重试")
                latest = connection.execute(
                    """SELECT capture_id,observed_at,quantity_known FROM captures
                       WHERE market_key=? AND observed_at>=? AND observed_at<=?
                       ORDER BY observed_at DESC,capture_id DESC LIMIT 1""",
                    (market_key, current - RETENTION_SECONDS, current + MAX_FUTURE_SECONDS)).fetchone()
                as_of = latest["observed_at"] if latest is not None else None
                known = bool(latest["quantity_known"]) if latest is not None else False
                parameters = {"market": market_key, "capture": latest["capture_id"] if latest else -1,
                              "as_of": as_of, "known": int(known),
                              "limit": limit, "offset": offset, "max_items": MAX_LEADERBOARD_ITEMS,
                              "retention": current - RETENTION_SECONDS,
                              "cutoff": max(current - RETENTION_SECONDS, as_of - window_seconds) if as_of is not None else None,
                              "max_real": _MAX_REAL, "max_quantity": MAX_QUANTITY}
                rows = connection.execute(_leaderboard_sql(board), parameters).fetchall()
                result = {"items": [{"itemId": row["item_id"], "name": row["name"],
                                     "price": row["price"], "observedAt": row["observed_at"],
                                     "quantity": row["quantity"], "changePct": row["change_pct"],
                                     "volatilityPct": row["volatility_pct"], "sampleCount": row["sample_count"]}
                                    for row in rows if row["item_id"] is not None],
                          "total": rows[0]["total"], "asOf": as_of, "windowSeconds": window_seconds,
                          "board": board, "marketKey": market_key, "quantityKnown": known}
                if interrupted():
                    raise TimeoutError("行情榜单查询超时，请缩短统计周期后重试")
                return result
            except sqlite3.OperationalError as exc:
                if interrupted():
                    raise TimeoutError("行情榜单查询超时，请缩短统计周期后重试") from exc
                raise
            finally:
                connection.set_progress_handler(None, 0)

    def is_favorite(self, item_id):
        item_id = _integer(item_id, "物品ID", 1, 2**31 - 1)
        with self._connection() as connection:
            return connection.execute("SELECT 1 FROM favorites WHERE item_id=?", (item_id,)).fetchone() is not None

    def set_favorite(self, item_id, name, enabled):
        return self._set_preference("favorites", "favorite", item_id, name, enabled)

    def is_blocked(self, item_id):
        item_id = _integer(item_id, "物品ID", 1, 2**31 - 1)
        with self._connection() as connection:
            return connection.execute("SELECT 1 FROM blocked_items WHERE item_id=?", (item_id,)).fetchone() is not None

    def set_blocked(self, item_id, name, enabled):
        return self._set_preference("blocked_items", "blocked", item_id, name, enabled)

    def _set_preference(self, table, key, item_id, name, enabled):
        item_id = _integer(item_id, "物品ID", 1, 2**31 - 1)
        name = _text(name, "物品名称", 512, allow_empty=True)
        if type(enabled) is not bool:
            raise ValueError(("收藏" if key == "favorite" else "屏蔽") + "开关必须为布尔值")
        with self._connection(write=True) as connection:
            if enabled:
                connection.execute(
                    f"""INSERT INTO {table}(item_id,name) VALUES (?,?)
                       ON CONFLICT(item_id) DO UPDATE SET name=excluded.name
                       WHERE excluded.name<>'' AND excluded.name<>{table}.name""", (item_id, name))
            else:
                connection.execute(f"DELETE FROM {table} WHERE item_id=?", (item_id,))
        return {"itemId": item_id, key: enabled}

    def history(self, market_key, item_id, *, now=None):
        market_key = _text(market_key, "市场标识", 512)
        item_id = _integer(item_id, "物品ID", 1, 2**31 - 1)
        cutoff = _now(now) - RETENTION_SECONDS
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT observed_at,price FROM prices WHERE market_key=? AND item_id=? AND observed_at>=?
                   ORDER BY observed_at,capture_id""", (market_key, item_id, cutoff))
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
