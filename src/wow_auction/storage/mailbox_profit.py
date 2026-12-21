"""Actual assistant cash income, purchases and auction deposits.

The expiring inbox display is separate. Collecting a purchased item never charges
its cost again; expenses are booked when the actual order has been confirmed.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from pathlib import Path
import sqlite3
import stat
import time
import datetime as dt
import json
import math

from wow_auction.storage.data_upgrade import backup_before_migration, UpgradeBackupError


MAX_COPPER = 2**53 - 1
APPLICATION_ID = 0x57414D50
SCHEMA = 3
_AUCTION_SOURCES = ("auction", "manual_auction")
_MERCHANT_SOURCES = ("merchant", "manual_merchant")
_PURCHASE_SOURCES = frozenset(_AUCTION_SOURCES + _MERCHANT_SOURCES)


class MailProfitError(ValueError):
    pass


def _integer(value, minimum=0, maximum=MAX_COPPER):
    if type(value) is not int or not minimum <= value <= maximum:
        raise MailProfitError("收件账本数值无效")
    return value


def _receipt_totals(db, source, minimum):
    # SUM alone accepts floats, coerces text and skips NULL. Validate every
    # confirmed amount, even when its detail has fallen off the latest page.
    try:
        total, unresolved, invalid = db.execute(f"""
            SELECT SUM(copper) FILTER (WHERE status='confirmed'),
                   COUNT(*) FILTER (WHERE status IN ('pending','unknown')),
                   COUNT(*) FILTER (WHERE status='confirmed' AND
                       (typeof(copper)!='integer' OR copper NOT BETWEEN ? AND ?))
            FROM {source}""", (minimum, MAX_COPPER)).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) != "integer overflow":
            raise
        # A lifetime total can exceed SQLite's signed 64-bit accumulator.
        total = unresolved = 0
        for status, copper in db.execute(f"SELECT status,copper FROM {source}"):
            if status == "confirmed":
                total += _integer(copper, minimum)
            elif status in {"pending", "unknown"}:
                unresolved += 1
        return total, unresolved
    if invalid:
        raise MailProfitError("收件账本数值无效")
    return total or 0, unresolved


def _purchase_totals(db):
    try:
        auction, merchant, invalid, bad_source = db.execute("""
            SELECT SUM(copper) FILTER (WHERE source IN (?,?)),
                   SUM(copper) FILTER (WHERE source IN (?,?)),
                   COUNT(*) FILTER (WHERE typeof(copper)!='integer' OR copper NOT BETWEEN 1 AND ?),
                   COUNT(*) FILTER (WHERE source IS NULL OR source NOT IN (?,?,?,?))
            FROM purchases""",
            (*_AUCTION_SOURCES, *_MERCHANT_SOURCES, MAX_COPPER, *_PURCHASE_SOURCES)).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) != "integer overflow":
            raise
        auction = merchant = 0
        for copper, source in db.execute("SELECT copper,source FROM purchases"):
            value = _integer(copper, 1)
            if source in _AUCTION_SOURCES:
                auction += value
            elif source in _MERCHANT_SOURCES:
                merchant += value
            else:
                raise MailProfitError("采购现金来源损坏，保留原账本")
        return auction, merchant
    if invalid:
        raise MailProfitError("收件账本数值无效")
    if bad_source:
        raise MailProfitError("采购现金来源损坏，保留原账本")
    return auction or 0, merchant or 0


def _token(value):
    if (type(value) is not str or not 1 <= len(value) <= 128 or not value.isascii()
            or any(not (c.isalnum() or c in "_:-.") for c in value)):
        raise MailProfitError("收件账本请求身份无效")
    return value


def _session(value):
    return hashlib.sha256(_token(value).encode("ascii")).hexdigest()


def _timestamp(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= MAX_COPPER:
        raise MailProfitError("现金流水原始时间无效")
    try:
        dt.datetime.fromtimestamp(value)
    except (ValueError, OSError, OverflowError):
        raise MailProfitError("现金流水原始时间无效") from None
    return value


def _action(kind, row):
    if kind not in {"item", "money"}:
        raise MailProfitError("收件记账类型无效")
    if kind == "money":
        return (kind, 0, "售出金币", 0, _integer(row["copper"], 1), "not_purchase", 0)
    item_id = _integer(row["itemId"], 1, 1_000_000_000)
    quantity = _integer(row["quantity"], 1, 1_000_000_000)
    name = row["name"]
    if type(name) is not str or len(name) > 240 or any(ord(c) < 32 for c in name):
        raise MailProfitError("收件记账物品名称无效")
    cost_status = row.get("costStatus", "unknown")
    if cost_status not in {"known", "unknown", "not_purchase"}:
        raise MailProfitError("购买成本确认状态无效")
    cost = None if cost_status == "unknown" else _integer(row.get("costCopper"))
    if cost_status == "not_purchase" and cost:
        raise MailProfitError("非购买附件不能计入购入成本")
    return kind, item_id, name, quantity, 0, cost_status, cost


def parse_deposit_receipts(receipts):
    if type(receipts) is not list or len(receipts) > 128:
        raise MailProfitError("上架押金回执列表无效")
    clean = []
    for row in receipts:
        if type(row) is not dict or row.get("status") not in {"confirmed", "unknown"}:
            raise MailProfitError("上架押金确认状态无效")
        at = row.get("at")
        if type(at) not in (int, float) or not 0 <= at <= 2**53 - 1:
            raise MailProfitError("上架押金回执时间无效")
        clean.append({"session": _token(row["session"]), "request": _token(row["request"]),
                      "itemId": _integer(row["itemId"], 1, 1_000_000_000),
                      "quantity": _integer(row["quantity"], 1, 1_000_000_000),
                      "copper": _integer(row["copper"]), "status": row["status"], "at": at,
                      **({"evidenceSource": "manual"} if row.get("evidenceSource") == "manual" else {})})
    return clean


class MailProfitStore:
    def __init__(self, path, *, clock=time.time):
        self.path, self.clock = Path(path).absolute(), clock

    def _check_path(self):
        for path in (*reversed(self.path.parents), self.path):
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                    or path == self.path and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
                raise MailProfitError("收件账本不能使用链接或非普通文件，原资料已保留")

    @contextmanager
    def _open(self, *, create=False):
        self._check_path()
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path.as_uri() + ("?mode=rwc" if create else "?mode=rw"),
                                     uri=True, timeout=0.3)
        connection.row_factory = sqlite3.Row
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            application = connection.execute("PRAGMA application_id").fetchone()[0]
            new_database = version == 0 and application == 0
            if version == 0 and application == 0 and create:
                if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                    raise MailProfitError("收件账本身份无效，原文件已保留")
                with connection:
                    connection.executescript("""
                        BEGIN IMMEDIATE;
                        CREATE TABLE runs (
                            id TEXT PRIMARY KEY, operation TEXT NOT NULL,
                            started REAL NOT NULL, finished REAL, status TEXT NOT NULL);
                        CREATE TABLE actions (
                            token TEXT PRIMARY KEY, session_hash TEXT NOT NULL,
                            run_id TEXT NOT NULL REFERENCES runs(id), kind TEXT NOT NULL,
                            item_id INTEGER NOT NULL, name TEXT NOT NULL, quantity INTEGER NOT NULL,
                            copper INTEGER NOT NULL, cost_status TEXT NOT NULL, cost_copper INTEGER,
                            status TEXT NOT NULL, at REAL NOT NULL, confirmed_at REAL);
                        CREATE INDEX actions_recent ON actions(at DESC, token);
                    """)
                    connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
                    connection.execute("PRAGMA user_version=1")
                version = 1
            elif version not in (1, 2, SCHEMA) or application != APPLICATION_ID:
                raise MailProfitError("收件账本版本无效，原文件已保留")
            if create and version < SCHEMA:
                if not new_database:
                    try:
                        backup_before_migration(connection, self.path, version, SCHEMA)
                    except UpgradeBackupError as exc:
                        raise MailProfitError(str(exc)) from None
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute("""CREATE TABLE IF NOT EXISTS purchases (
                        session_hash TEXT NOT NULL, action_id TEXT NOT NULL,
                        item_id INTEGER NOT NULL, quantity INTEGER NOT NULL,
                        copper INTEGER NOT NULL, at REAL NOT NULL, source TEXT NOT NULL,
                        PRIMARY KEY(session_hash,action_id))""")
                    connection.execute("CREATE INDEX IF NOT EXISTS purchases_recent ON purchases(at,action_id)")
                    connection.execute("""CREATE TABLE IF NOT EXISTS deposits (
                        session_hash TEXT NOT NULL, action_id TEXT NOT NULL, item_id INTEGER NOT NULL,
                        quantity INTEGER NOT NULL, copper INTEGER, status TEXT NOT NULL, at REAL NOT NULL,
                        PRIMARY KEY(session_hash,action_id))""")
                    if "evidence_source" not in {row[1] for row in connection.execute("PRAGMA table_info(deposits)")}:
                        connection.execute("ALTER TABLE deposits ADD COLUMN evidence_source TEXT NOT NULL DEFAULT 'observed'")
                    connection.execute("CREATE TABLE IF NOT EXISTS cash_metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
                    connection.execute("""CREATE TABLE IF NOT EXISTS cash_quarantine (
                        digest TEXT PRIMARY KEY, source TEXT NOT NULL, reason TEXT NOT NULL, at REAL NOT NULL)""")
                    connection.execute(f"PRAGMA user_version={SCHEMA}")
            yield connection
        finally:
            connection.close()

    def _quarantine(self, db, row, reason):
        payload = json.dumps(row, ensure_ascii=True, sort_keys=True, default=lambda value: type(value).__name__)
        digest = hashlib.sha256(payload.encode("ascii")).hexdigest()
        if db.execute("SELECT 1 FROM cash_quarantine WHERE digest=?", (digest,)).fetchone():
            return
        if db.execute("SELECT COUNT(*) FROM cash_quarantine").fetchone()[0] >= 1000:
            db.execute("DELETE FROM cash_quarantine WHERE rowid=(SELECT rowid FROM cash_quarantine ORDER BY at,rowid LIMIT 1)")
        db.execute("INSERT OR IGNORE INTO cash_quarantine VALUES (?,?,?,?)",
            (digest, payload[:128*1024], str(reason)[:240], self.clock()))

    @staticmethod
    def _purchase(row):
        if type(row) is not dict or row.get("kind") != "buy" or row.get("status") != "confirmed":
            raise MailProfitError("仅允许实际确认的采购凭证")
        action = _token(row["actionId"])
        source = row.get("purchaseSource", "merchant" if action.startswith("vial-") else "auction")
        if source not in _PURCHASE_SOURCES:
            raise MailProfitError("采购支出来源无效")
        total = _integer(row.get("actualTotalCopper", row.get("total")), 1)
        if "actualTotalCopper" in row and row.get("total") != total:
            raise MailProfitError("采购凭证实际金额不一致")
        return (_session(row["sourceSession"]), action,
            _integer(row["itemId"], 1, 1_000_000_000), _integer(row["qty"], 1, 1_000_000_000),
            total, _timestamp(row.get("at")), source)

    def record_purchases(self, receipts, *, verify=False):
        """Idempotent cash expense at the confirmed order's original time."""
        if type(receipts) is not list or len(receipts) > 1000:
            raise MailProfitError("采购凭证批次无效")
        rows = [row for row in receipts if type(row) is not dict or row.get("kind") == "buy"]
        if not rows:
            return 0
        rejected = recorded = 0
        with self._open(create=True) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for source in rows:
                try:
                    row = self._purchase(source)
                    previous = db.execute("SELECT item_id,quantity,copper,at,source FROM purchases WHERE session_hash=? AND action_id=?", row[:2]).fetchone()
                    if previous is not None:
                        if tuple(previous)[:4] != row[2:6] or previous["source"].removeprefix("manual_") != row[6].removeprefix("manual_"):
                            raise MailProfitError("同一采购动作的实际支出发生冲突，原账本保留")
                        continue
                    db.execute("INSERT INTO purchases VALUES (?,?,?,?,?,?,?)", row)
                    recorded += 1
                except (MailProfitError, ValueError, TypeError, KeyError, OverflowError) as exc:
                    self._quarantine(db, source, exc)
                    rejected += 1
        if verify and rejected:
            raise MailProfitError("采购支出尚未可靠入账，凭证已保留待重试")
        return recorded

    def import_accounting_purchases(self, directory):
        """Backfill proven purchases, never invoice estimates or inventory value."""
        source = Path(directory) / "accounting.sqlite3"
        if not source.is_file():
            return
        identity = hashlib.sha256(str(source.absolute()).casefold().encode("utf-8")).hexdigest()
        key = "accounting-import:" + identity
        info = source.stat()
        file_identity = [info.st_dev, info.st_ino]
        db = sqlite3.connect(source.absolute().as_uri() + "?mode=ro", uri=True, timeout=1.5)
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (1, 2):
                raise MailProfitError("历史采购账本版本不受支持")
            cursor = 0
            with self._open(create=True) as cash:
                saved = cash.execute("SELECT value FROM cash_metadata WHERE key=?", (key,)).fetchone()
                maximum = db.execute("SELECT COALESCE(MAX(id),0) FROM entries").fetchone()[0]
                if saved:
                    previous = json.loads(saved[0])
                    if previous.get("identity") == file_identity and 0 <= previous.get("cursor", -1) <= maximum:
                        cursor = previous["cursor"]
            examined = 0
            while True:
                batch = db.execute("SELECT id,event_key,kind,item_id,source,body FROM entries WHERE id>? ORDER BY id LIMIT 200", (cursor,)).fetchall()
                if not batch:
                    break
                receipts = []
                invalid = []
                for entry_id, event_key, kind, item_id, text, body in batch:
                    if kind != "purchase":
                        continue
                    try:
                        row = json.loads(text)
                        from wow_auction.storage.accounting import _receipt, _receipt_key
                        row = _receipt(row)
                        entry = json.loads(body)
                        if (row["kind"] != "buy" or item_id != row["itemId"] or entry.get("key") != event_key
                                or event_key != _receipt_key(row["sourceSession"], row["actionId"], "buy")
                                or entry.get("kind") != "purchase" or entry.get("quantity") != row["qty"]
                                or entry.get("itemId") != item_id or entry.get("costCopper") != row["total"]):
                            raise MailProfitError("历史采购正文与原始凭证不一致")
                        if entry.get("evidenceSource") == "manual":
                            row["purchaseSource"] = "manual_merchant" if row["actionId"].startswith("vial-") else "manual_auction"
                        receipts.append(row)
                    except (ValueError, AttributeError, TypeError, KeyError, OverflowError) as exc:
                        invalid.append(({"entryId": entry_id, "source": text}, exc))
                self.record_purchases(receipts)
                cursor = batch[-1][0]
                examined += len(batch)
                with self._open(create=True) as cash, cash:
                    cash.execute("BEGIN IMMEDIATE")
                    for row, reason in invalid:
                        self._quarantine(cash, row, reason)
                    cash.execute("INSERT INTO cash_metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, json.dumps({"identity": file_identity, "cursor": cursor})))
            return examined
        finally:
            db.close()

    def begin(self, run_id, operation):
        _token(run_id)
        if operation not in {"MAILTAKE", "MAILMONEY"}:
            raise MailProfitError("收件账本操作无效")
        with self._open(create=True) as db, db:
            previous = db.execute("SELECT operation FROM runs WHERE id=?", (run_id,)).fetchone()
            if previous and previous[0] != operation:
                raise MailProfitError("收件轮次冲突，未领取")
            db.execute("INSERT OR IGNORE INTO runs VALUES (?,?,?,NULL,'running')",
                       (run_id, operation, self.clock()))

    def prepare(self, session, token, run_id, kind, row):
        values = (_token(token), _session(session), _token(run_id), *_action(kind, row))
        with self._open(create=True) as db, db:
            if not db.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone():
                raise MailProfitError("收件轮次尚未持久保存，未领取")
            if db.execute("SELECT 1 FROM actions WHERE token=?", (token,)).fetchone():
                raise MailProfitError("收件请求已存在，未重复领取")
            db.execute("INSERT INTO actions VALUES (?,?,?,?,?,?,?,?,?,?,'pending',?,NULL)",
                       (*values, self.clock()))

    def reject(self, token):
        with self._open() as db, db:
            db.execute("UPDATE actions SET status='failed' WHERE token=? AND status='pending'", (_token(token),))

    def reconcile(self, receipts):
        if not self.path.exists():
            return
        with self._open() as db, db:
            # A replay can contain 128 receipts with no writes. Pin a single
            # snapshot from the first lookup, including any later updates.
            db.execute("BEGIN")
            for receipt in receipts:
                token = _token(receipt["request"])
                before = db.execute("SELECT * FROM actions WHERE token=?", (token,)).fetchone()
                if before is None:
                    continue
                if before["session_hash"] != _session(receipt.get("session", "")):
                    raise MailProfitError("收件回执会话不匹配，原账本保留")
                status = receipt["status"]
                if status not in {"confirmed", "failed", "unknown"}:
                    raise MailProfitError("收件回执状态无效")
                if status == "confirmed":
                    expected = (before["kind"], before["item_id"], before["quantity"], before["copper"],
                                before["cost_status"], before["cost_copper"])
                    actual = (receipt.get("kind"), receipt.get("itemId"), receipt.get("quantity"),
                              receipt.get("copper"), receipt.get("costStatus"), receipt.get("costCopper"))
                    if actual != expected:
                        raise MailProfitError("收件回执金额或物品不匹配，未计入利润")
                if before["status"] == "confirmed":
                    if status != "confirmed":
                        raise MailProfitError("已确认收件回执冲突，原账本保留")
                    continue
                db.execute("UPDATE actions SET status=?,confirmed_at=? WHERE token=?",
                           (status, self.clock() if status == "confirmed" else None, token))

    def finish(self, run_id, status):
        if not self.path.exists():
            return
        with self._open() as db, db:
            db.execute("UPDATE runs SET status=?,finished=? WHERE id=?", (status, self.clock(), _token(run_id)))

    def prepare_listing(self, snapshot):
        if snapshot.get("pending") != "sell":
            return
        session, action_id = _session(snapshot["session"]), _token(snapshot["actionId"])
        intent = snapshot["intent"]
        values = (session, action_id, _integer(intent["itemId"], 1), _integer(intent["qty"], 1))
        with self._open(create=True) as db, db:
            previous = db.execute("SELECT item_id,quantity FROM deposits WHERE session_hash=? AND action_id=?",
                                  (session, action_id)).fetchone()
            if previous and tuple(previous) != values[2:]:
                raise MailProfitError("上架押金准备身份冲突，未发布")
            db.execute("INSERT OR IGNORE INTO deposits(session_hash,action_id,item_id,quantity,copper,status,at) VALUES (?,?,?,?,NULL,'pending',?)", (*values, self.clock()))
            db.execute("""UPDATE deposits SET status='pending',copper=NULL
                WHERE session_hash=? AND action_id=? AND status='failed' AND evidence_source!='manual'""",
                       (session, action_id))

    def reject_listing(self, session, action_id):
        if not self.path.exists():
            return
        with self._open(create=True) as db, db:
            db.execute("UPDATE deposits SET status='failed' WHERE session_hash=? AND action_id=? AND status='pending'",
                       (_session(session), _token(action_id)))

    def _reject_manual_listing(self, record):
        # The first unknown receipt can arrive after the user's decision.
        session, action_id = _session(record["sourceSession"]), _token(record["actionId"])
        item_id, quantity = _integer(record["itemId"], 1), _integer(record["qty"], 1)
        with self._open(create=True) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT item_id,quantity FROM deposits WHERE session_hash=? AND action_id=?",
                                  (session, action_id)).fetchone()
            if previous and tuple(previous) != (item_id, quantity):
                raise MailProfitError("人工核对上架押金物品不匹配")
            db.execute("""INSERT INTO deposits(session_hash,action_id,item_id,quantity,copper,status,at,evidence_source)
                VALUES (?,?,?,?,NULL,'failed',?,'manual')
                ON CONFLICT(session_hash,action_id) DO UPDATE SET status='failed',copper=NULL,evidence_source='manual'
                WHERE deposits.status!='confirmed'""", (session, action_id, item_id, quantity, _integer(record["at"])))

    def reconcile_deposits(self, receipts, *, verify=False):
        if not receipts:
            return
        if type(receipts) is not list or len(receipts) > 128:
            raise MailProfitError("上架押金回执列表无效")
        clean, invalid = [], []
        for row in receipts:
            try:
                clean.extend(parse_deposit_receipts([row]))
            except (MailProfitError, ValueError, TypeError, KeyError, OverflowError) as exc:
                invalid.append((row, exc))
        rejected = len(invalid)
        with self._open(create=True) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for row, error in invalid:
                self._quarantine(db, row, error)
            sessions = {}
            for row in clean:
                session = _session(row["session"])
                sessions.setdefault(session, set()).add(row["request"])
            existing = {}
            for session, requests in sessions.items():
                placeholders = ",".join("?" for _ in requests)
                for saved in db.execute(
                        f"SELECT * FROM deposits WHERE session_hash=? AND action_id IN ({placeholders})",
                        (session, *requests)):
                    existing[(session, saved["action_id"])] = dict(saved)
            for row in clean:
                try:
                    session, action_id = _session(row["session"]), _token(row["request"])
                    item_id, quantity = _integer(row["itemId"], 1), _integer(row["quantity"], 1)
                    status = row["status"]
                    copper = _integer(row["copper"]) if status == "confirmed" else None
                    previous = existing.get((session, action_id))
                    if previous and (previous["item_id"], previous["quantity"]) != (item_id, quantity):
                        raise MailProfitError("上架押金回执物品不匹配")
                    if (previous and previous["status"] == "failed" and previous["evidence_source"] == "manual"
                            and status == "unknown"):
                        continue
                    if previous and previous["status"] == "confirmed":
                        if status == "unknown":
                            continue
                        if previous["copper"] != copper:
                            raise MailProfitError("已确认上架押金回执冲突")
                        continue
                    at = row["at"]
                    if previous and previous["status"] == status and previous["copper"] == copper:
                        continue
                    if previous and previous["status"] == "unknown":
                        at = previous["at"]
                    db.execute("""INSERT INTO deposits(session_hash,action_id,item_id,quantity,copper,status,at,evidence_source) VALUES (?,?,?,?,?,?,?,?)
                        ON CONFLICT(session_hash,action_id) DO UPDATE SET copper=excluded.copper,status=excluded.status,at=excluded.at,evidence_source=excluded.evidence_source""",
                               (session, action_id, item_id, quantity, copper, status, at, row.get("evidenceSource", "observed")))
                    existing[(session, action_id)] = {"item_id": item_id, "quantity": quantity,
                        "status": status, "copper": copper, "at": at}
                except (MailProfitError, ValueError, TypeError, KeyError, OverflowError) as exc:
                    self._quarantine(db, row, exc)
                    rejected += 1
        if verify and rejected:
            raise MailProfitError("上架押金尚未可靠入账，原记录保留待核对")

    def record_manual(self, record, *, success=True):
        """A user's success decision keeps the normal transaction identity."""
        if not success:
            if record.get("kind") == "sell":
                self._reject_manual_listing(record)
            return
        if record["kind"] == "buy":
            source = "manual_merchant" if record["actionId"].startswith("vial-") else "manual_auction"
            self.record_purchases([{**record, "status": "confirmed", "purchaseSource": source}], verify=True)
        elif record["kind"] == "sell":
            deposit = record.get("depositCopper")
            self.reconcile_deposits([{"session": record["sourceSession"], "request": record["actionId"],
                "itemId": record["itemId"], "quantity": record["qty"], "at": _timestamp(record["at"]),
                "status": "unknown" if deposit is None else "confirmed",
                "copper": 0 if deposit is None else _integer(deposit), "evidenceSource": "manual"}], verify=True)

    def warning(self):
        if not self.path.exists():
            return ""
        with self._open() as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE name='cash_quarantine'").fetchone()
            count = db.execute("SELECT COUNT(*) FROM cash_quarantine").fetchone()[0] if table else 0
        return f"{count}笔现金凭证异常已隔离；策略继续，相关收支待核实" if count else ""

    def summary(self):
        empty = {"incomeCopper": 0, "costCopper": 0, "auctionPurchaseCopper": 0, "merchantPurchaseCopper": 0,
                 "depositCopper": 0, "knownDifferenceCopper": 0, "profitCopper": 0,
                 "unknownCostCount": 0, "unresolvedCount": 0, "unknownDepositCount": 0, "quarantineCount": 0, "rows": []}
        if not self.path.exists():
            return empty
        with self._open() as db:
            db.execute("BEGIN")
            tables = {row[0] for row in db.execute("""SELECT name FROM sqlite_master
                WHERE (type='table' AND name IN ('purchases','deposits')) OR name='cash_quarantine'""")}
            income, unresolved = _receipt_totals(db, "actions WHERE kind='money'", 1)
            # Let SQLite scan actions_recent and sort only ties on the token.
            rows = [dict(row) for row in db.execute("""SELECT a.*,r.operation FROM actions a
                JOIN runs r ON r.id=a.run_id WHERE likely(a.kind='money') AND a.status!='failed'
                ORDER BY a.at DESC,a.token DESC LIMIT 200""")]
            auction_cost = merchant_cost = 0
            if "purchases" in tables:
                auction_cost, merchant_cost = _purchase_totals(db)
                for row in db.execute("SELECT * FROM purchases ORDER BY at DESC,action_id DESC LIMIT 200"):
                    rows.append({"token": "purchase:" + row["session_hash"] + ":" + row["action_id"],
                        "run_id": "—", "operation": "实际采购", "kind": "purchase", "item_id": row["item_id"],
                        "name": "商店采购" if row["source"].removeprefix("manual_") == "merchant" else "拍卖采购", "quantity": row["quantity"],
                        "copper": row["copper"], "cost_copper": row["copper"], "cost_status": "known",
                        "status": "confirmed", "at": row["at"],
                        "evidence_source": "manual" if row["source"].startswith("manual_") else "observed",
                        "purchase_source": row["source"].removeprefix("manual_")})
            deposit = missing_deposit = 0
            if "deposits" in tables:
                deposit, missing_deposit = _receipt_totals(db, "deposits", 0)
                # There is no time index on deposits. Sort only the key and
                # timestamp, then read full detail for the selected rows.
                for row in db.execute("""SELECT * FROM deposits WHERE rowid IN (
                        SELECT rowid FROM deposits WHERE status!='failed' ORDER BY at DESC LIMIT 200)"""):
                    rows.append({"token": "deposit:" + row["session_hash"] + ":" + row["action_id"],
                        "run_id": "—", "kind": "deposit", "item_id": row["item_id"], "name": "上架押金",
                        "quantity": row["quantity"], "cost_status": "not_purchase", "cost_copper": 0,
                        "copper": row["copper"] or 0, "status": row["status"], "at": row["at"],
                        "evidence_source": row["evidence_source"] if "evidence_source" in row.keys() else "observed"})
            quarantine = (db.execute("SELECT COUNT(*) FROM cash_quarantine").fetchone()[0]
                          if "cash_quarantine" in tables else 0)
        rows.sort(key=lambda row: (row["at"], row["token"]), reverse=True)
        cost = auction_cost + merchant_cost
        difference = income - cost - deposit
        return {"incomeCopper": income, "costCopper": cost, "auctionPurchaseCopper": auction_cost,
                "merchantPurchaseCopper": merchant_cost, "depositCopper": deposit,
                "knownDifferenceCopper": difference,
                "profitCopper": None if unresolved or missing_deposit or quarantine else difference,
                "unknownCostCount": 0, "unresolvedCount": unresolved, "unknownDepositCount": missing_deposit, "quarantineCount": quarantine,
                "rows": rows[:200]}
