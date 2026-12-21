"""Durable exception orders and manual-resolution tombstones, outside trade budgets."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time

from wow_auction.storage.data_upgrade import backup_before_migration


def pending_order(pending, reason, *, item_name="", run_id=""):
    # The buy key requests a quote. Only confirm can submit the purchase.
    if pending["pending"] == "buy":
        return None
    intent = pending["intent"]
    return {"sourceSession": pending["session"], "actionId": pending["actionId"],
            "kind": "buy" if pending["pending"] == "confirm" else pending["pending"],
            **{key: intent[key] for key in ("itemId", "qty", "price", "total")},
            **({"depositCopper": intent["depositCopper"]} if "depositCopper" in intent else {}),
            "itemName": item_name, "at": pending.get("at", int(time.time())),
            "runId": run_id, "reason": reason, "status": "pending"}


class AbnormalOrders:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._accounting_cursor = 0
        self._accounting_retry = {}
        with self._connect() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS abnormal_orders (
                key TEXT PRIMARY KEY, source_session TEXT NOT NULL, action_id TEXT NOT NULL,
                record TEXT NOT NULL, resolution TEXT, cleanup_pending INTEGER NOT NULL DEFAULT 0,
                UNIQUE(source_session, action_id))""")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(abnormal_orders)")}
            if "accounting_pending" not in columns:
                connection.commit()
                if connection.execute("SELECT 1 FROM abnormal_orders LIMIT 1").fetchone():
                    backup_before_migration(connection, self.path, 0, 1)
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("ALTER TABLE abnormal_orders ADD COLUMN accounting_pending INTEGER NOT NULL DEFAULT 0")
                connection.execute("ALTER TABLE abnormal_orders ADD COLUMN accounted_at REAL")
                connection.execute("UPDATE abnormal_orders SET accounting_pending=1 WHERE resolution IS NOT NULL")
                connection.execute("PRAGMA user_version=1")
            connection.execute("CREATE INDEX IF NOT EXISTS abnormal_accounting_pending "
                               "ON abnormal_orders(accounting_pending) WHERE accounting_pending=1")
            connection.execute("CREATE INDEX IF NOT EXISTS abnormal_cleanup_pending "
                               "ON abnormal_orders(cleanup_pending) WHERE cleanup_pending=1")

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=2)
        try:
            connection.execute("PRAGMA synchronous=FULL")
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def key(record):
        identity = json.dumps([record["sourceSession"], record["actionId"]], ensure_ascii=True, separators=(",", ":"))
        return hashlib.sha256(identity.encode("ascii")).hexdigest()

    def ingest(self, records):
        if not records:
            return
        with self._lock, self._connect() as connection:
            for record in records:
                key = self.key(record)
                inserted = connection.execute(
                    "INSERT OR IGNORE INTO abnormal_orders (key, source_session, action_id, record) VALUES (?, ?, ?, ?)",
                    (key, record["sourceSession"], record["actionId"], json.dumps(record, ensure_ascii=False)))
                if inserted.rowcount == 1:
                    continue
                body, resolution, cleanup_pending = connection.execute(
                    "SELECT record,resolution,cleanup_pending FROM abnormal_orders WHERE key=?", (key,)).fetchone()
                previous = json.loads(body)
                updates = {}
                if not previous.get("runId") and record.get("runId"):
                    updates["runId"] = record["runId"]
                if (resolution is None and previous.get("kind") == record.get("kind") == "sell"
                        and previous.get("depositCopper") is None and record.get("depositCopper") is not None
                        and all(previous.get(k) == record.get(k) for k in ("itemId", "qty", "price", "total"))):
                    updates["depositCopper"] = record["depositCopper"]
                if updates:
                    connection.execute("UPDATE abnormal_orders SET record=? WHERE key=?",
                        (json.dumps({**previous, **updates}, ensure_ascii=False), key))
                if resolution is not None and cleanup_pending != 1:
                    connection.execute("UPDATE abnormal_orders SET cleanup_pending=1 WHERE key=?", (key,))

    def identities(self, candidates=None):
        if candidates is None:
            with self._lock, self._connect() as connection:
                return set(connection.execute("SELECT source_session, action_id FROM abnormal_orders"))
        candidates = tuple(set(candidates))
        if not candidates:
            return set()
        found = set()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN")
            for start in range(0, len(candidates), 400):
                batch = candidates[start:start + 400]
                placeholders = ",".join(["(?,?)"] * len(batch))
                found.update(connection.execute(
                    f"WITH candidates(session,action) AS (VALUES {placeholders}) "
                    "SELECT orders.source_session,orders.action_id FROM candidates CROSS JOIN abnormal_orders orders "
                    "WHERE orders.source_session=candidates.session AND orders.action_id=candidates.action",
                    tuple(value for identity in batch for value in identity)))
        return found

    def pending(self):
        with self._lock, self._connect() as connection:
            return [{**json.loads(record), "key": key, "status": "pending"} for key, record in connection.execute(
                "SELECT key, record FROM abnormal_orders WHERE resolution IS NULL ORDER BY rowid DESC")]

    def resolve(self, key, success):
        if type(success) is not bool:
            raise ValueError("人工确认结果必须是布尔值")
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT resolution FROM abnormal_orders WHERE key=?", (key,)).fetchone()
            if row is None:
                raise ValueError("异常记录已不存在")
            if row[0] is None:
                connection.execute("UPDATE abnormal_orders SET resolution=?, cleanup_pending=1,accounting_pending=1 WHERE key=?",
                    ("success" if success else "failure", key))

    def accounting_pending(self, limit=100):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("人工记账批次无效")
        with self._lock, self._connect() as connection:
            return [{**json.loads(record), "key": key, "resolution": resolution} for key, record, resolution in connection.execute(
                "SELECT key,record,resolution FROM abnormal_orders WHERE accounting_pending=1 ORDER BY rowid LIMIT ?", (limit,))]

    def mark_accounted(self, key):
        with self._lock, self._connect() as connection:
            connection.execute("UPDATE abnormal_orders SET accounting_pending=0,accounted_at=? WHERE key=? AND resolution IS NOT NULL",
                (time.time(), key))

    def account_resolutions(self, accounting, cashflow, *, limit=20):
        """Local decisions settle independently of plugin connectivity or rules."""
        done, failures = 0, []
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("人工记账批次无效")
        try:
            with self._lock, self._connect() as connection:
                query = "SELECT rowid,key,record,resolution FROM abnormal_orders WHERE accounting_pending=1 AND rowid>? ORDER BY rowid LIMIT ?"
                rows = connection.execute(query, (self._accounting_cursor, limit)).fetchall()
                if not rows and self._accounting_cursor:
                    self._accounting_cursor = 0
                    rows = connection.execute(query, (0, limit)).fetchall()
        except (OSError, sqlite3.Error, ValueError):
            return {"accounted": 0, "pending": 1, "failedKeys": ["queue-unavailable"]}
        for rowid, key, payload, resolution in rows:
            self._accounting_cursor = rowid
            if time.monotonic() < self._accounting_retry.get(key, 0):
                continue
            try:
                record = {**json.loads(payload), "key": key, "resolution": resolution}
                success = record["resolution"] == "success"
                accounting.record_manual(record, success=success)
                cashflow.record_manual(record, success=success)
                self.mark_accounted(record["key"])
                self._accounting_retry.pop(key, None)
                done += 1
            except Exception:
                # Both stores are idempotent. A crash or failed second write is
                # retried without dropping the user's durable decision.
                failures.append(key)
                if len(self._accounting_retry) >= 1024:
                    self._accounting_retry.pop(next(iter(self._accounting_retry)))
                self._accounting_retry[key] = time.monotonic() + 5
        return {"accounted": done, "pending": len(failures), "failedKeys": failures}

    def cleanup(self):
        with self._lock, self._connect() as connection:
            return [{**json.loads(record), "key": key, "resolution": resolution} for key, record, resolution in connection.execute(
                "SELECT key, record, resolution FROM abnormal_orders WHERE cleanup_pending=1 ORDER BY rowid")]

    def cleaned(self, key):
        with self._lock, self._connect() as connection:
            connection.execute("UPDATE abnormal_orders SET cleanup_pending=0 WHERE key=? AND resolution IS NOT NULL", (key,))
