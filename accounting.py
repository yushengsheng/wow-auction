"""Idempotent accounting from confirmed receipts and explicitly sold auctions.

SQLite is authoritative; daily JSONL files are recoverable exports. Cost is the
quantity-weighted price of recorded purchases, not an inventory/FIFO valuation.
Posting freezes that reference price (or the configured manual cost). Listing
projections never count as realized income. No legacy price*quantity inference.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time


SCHEMA = 2
MAX_VALUE = 10**15
NOTES = ("仅统计升级后可靠交易凭证；旧日志不推算实际买价。",
         "成本优先采用已记录实际买入的数量加权均价，作为成本参考；不代表完整库存核算。",
         "手续费默认按5%估计，可逐物品配置；不含未取得凭证的保证金损失。",
         "账单日期和时间为本机发现时间，不是服务器确切成交时间。",
         "同一完整快照的已售明细按挂单合计；累计仅覆盖已观察证据，邮件领取或离线可能留下缺口。",
         "无法绑定发布成本快照的成交利润未知；减少、缺失或无法证明的增量保留待核对，不重复计收。")


class AccountingError(ValueError):
    pass


def _integer(value, label, minimum=0, maximum=MAX_VALUE):
    if type(value) is not int or not minimum <= value <= maximum:
        raise AccountingError(f"{label}无效")
    return value


def _identity(value, label):
    if (not isinstance(value, str) or not 1 <= len(value) <= 128
            or not value.isascii() or any(not (c.isalnum() or c in "_:-.") for c in value)):
        raise AccountingError(f"{label}无效")
    return value


def _dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _receipt_key(session, action, kind):
    return "receipt:" + hashlib.sha256(_dump([session, action, kind]).encode("utf-8")).hexdigest()


def _round_ratio(numerator, denominator):
    """Round nonnegative rational copper half up, with no binary float."""
    return (numerator * 2 + denominator) // (denominator * 2)


def _day(value):
    if value is None:
        return None
    if not isinstance(value, str) or dt.date.fromisoformat(value).isoformat() != value:
        raise AccountingError("账单日期无效")
    return value


def _rule_map(rules):
    if rules is None:
        return {}
    values = rules.values() if isinstance(rules, dict) else rules
    result = {}
    for rule in values:
        get = rule.get if isinstance(rule, dict) else lambda name, default=None: getattr(rule, name, default)
        item_id = _integer(get("itemId"), "物品ID", 1, 10_000_000)
        manual = get("costCopper")
        if manual is not None:
            manual = _integer(manual, "手工成本")
        result[item_id] = {"costCopper": manual, "feeBps": _integer(get("feeBps", 500), "估计费率", 0, 10000)}
    return result


def _receipt(value):
    if not isinstance(value, dict) or value.get("status") != "confirmed":
        raise AccountingError("只接受明确确认的交易凭证")
    kind = value.get("kind")
    if kind not in {"buy", "sell", "cancel"}:
        raise AccountingError("交易凭证类型无效")
    result = {"sourceSession": _identity(value.get("sourceSession"), "交易会话"),
              "actionId": _identity(value.get("actionId"), "交易动作"),
              "kind": kind, "status": "confirmed"}
    for name, low, high in (("itemId", 1, 10_000_000), ("qty", 1, 10**9),
                            ("total", 0, MAX_VALUE), ("price", 0, MAX_VALUE),
                            ("at", 1, MAX_VALUE), ("auctionId", 0, MAX_VALUE)):
        result[name] = _integer(value.get(name), name, low, high)
    if kind == "buy" and result["total"] <= 0:
        raise AccountingError("实际买入总额缺失")
    if kind == "sell" and (result["price"] <= 0 or result["total"] != 0):
        raise AccountingError("发布价格或总额无效")
    return result


def _sold(value):
    if not isinstance(value, dict) or value.get("status") != 1:
        raise AccountingError("缺少明确已售证据")
    result = {"status": 1}
    for name, low, high in (("auctionId", 1, MAX_VALUE), ("itemId", 1, 10_000_000),
                            ("quantity", 1, 10**9), ("totalPrice", 1, MAX_VALUE)):
        result[name] = _integer(value.get(name), name, low, high)
    # Actual fee is accepted only from an explicitly identified independent
    # receipt. The current owned-auction adapter never supplies such a field.
    if value.get("feeCopper") is not None:
        result["feeCopper"] = _integer(value["feeCopper"], "实际手续费", 0, result["totalPrice"])
        result["feeEvidenceId"] = _identity(value.get("feeEvidenceId"), "手续费凭证")
    return result


def _sold_groups(rows):
    """Owned results can contain multiple SOLD rows AND an ACTIVE row per ID."""
    grouped = {}
    for value in rows:
        if not isinstance(value, dict):
            raise AccountingError("自有挂单条目无效")
        if value.get("status") != 1:
            continue
        part = _sold(value)
        grouped.setdefault(part["auctionId"], []).append(part)
    result = {}
    for auction_id, parts in grouped.items():
        parts.sort(key=_dump)
        item_ids = {part["itemId"] for part in parts}
        if len(item_ids) != 1:
            raise AccountingError("同一挂单的已售物品身份冲突")
        quantity = sum(part["quantity"] for part in parts)
        total = sum(part["totalPrice"] for part in parts)
        _integer(quantity, "合计已售数量", 1, 10**9)
        _integer(total, "合计已售金额", 1)
        source = {"auctionId": auction_id, "itemId": parts[0]["itemId"], "status": 1,
                  "quantity": quantity, "totalPrice": total, "parts": parts}
        if all("feeCopper" in part for part in parts):
            source["feeCopper"] = sum(part["feeCopper"] for part in parts)
            source["feeEvidenceId"] = "group:" + hashlib.sha256(_dump(parts).encode()).hexdigest()
        result[auction_id] = source
    return result


def _resolutions(connection):
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_resolutions'").fetchone():
        return set()
    return {row[0] for row in connection.execute("SELECT review_key FROM review_resolutions")}


def _where(day=None, item_id=None):
    clauses, args = [], []
    if day is not None:
        clauses.append("day = ?")
        args.append(_day(day))
    if item_id is not None:
        clauses.append("item_id = ?")
        args.append(_integer(item_id, "物品ID", 1, 10_000_000))
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), args


def _summary(connection, day=None, item_id=None):
    resolved = _resolutions(connection)
    result = {key: 0 for key in ("purchaseCount", "purchaseQuantity", "purchaseCopper",
              "listingCount", "listedQuantity", "saleCount", "soldQuantity", "grossCopper",
              "feeCopper", "knownProfitCopper", "unknownCostSales", "estimatedFeeSales", "reviewCount")}
    where, args = _where(day, item_id)
    for (body,) in connection.execute("SELECT body FROM entries" + where + " ORDER BY id", args):
        row = json.loads(body)
        if row["kind"] == "purchase":
            result["purchaseCount"] += 1
            result["purchaseQuantity"] += row["quantity"]
            result["purchaseCopper"] += row["costCopper"]
        elif row["kind"] == "listing":
            result["listingCount"] += 1
            result["listedQuantity"] += row["quantity"]
        elif row["kind"] == "sale":
            result["saleCount"] += 1
            result["soldQuantity"] += row["quantity"]
            result["grossCopper"] += row["grossCopper"]
            result["feeCopper"] += row["feeCopper"]
            result["estimatedFeeSales"] += row["feeSource"] == "estimated"
            if row["netProfitCopper"] is None:
                result["unknownCostSales"] += 1
            else:
                result["knownProfitCopper"] += row["netProfitCopper"]
        elif row["kind"] == "sale_review" and row["key"] not in resolved:
            result["reviewCount"] += 1
    review_where, review_args = _where(item_id=item_id)
    review_clause = review_where + (" AND " if review_where else " WHERE ") + "kind='sale_review'"
    result["unresolvedReviewCount"] = sum(row[0] not in resolved for row in connection.execute("SELECT event_key FROM entries" + review_clause, review_args))
    result["netProfitCopper"] = None if result["unknownCostSales"] or result["unresolvedReviewCount"] else result["knownProfitCopper"]
    return result


def _notes(connection):
    notes = list(NOTES)
    row = connection.execute("SELECT value FROM metadata WHERE key='receiptEvicted'").fetchone()
    evicted = int(row[0]) if row else 0
    if evicted:
        notes.append(f"插件仅保留最近1000条确认凭证，已观测累计淘汰{evicted}条；淘汰不等于漏账，但离线缺口无法仅凭快照判定。")
    resolved = _resolutions(connection)
    reviews = sum(row[0] not in resolved for row in connection.execute("SELECT event_key FROM entries WHERE kind='sale_review'"))
    if reviews:
        notes.append(f"整个账本累计有{reviews}条待核对已售证据；日期筛选不会解除这些核对事项，汇总仅含已确认的观察范围。")
    return notes


def _entries(connection, day=None, item_id=None, limit=200):
    where, args = _where(day, item_id)
    args.append(_integer(limit, "账单条数", 1, 10000))
    rows = [{"id": row[0], **json.loads(row[1])} for row in connection.execute(
        "SELECT id,body FROM entries" + where + " ORDER BY id DESC LIMIT ?", args)]
    resolved = _resolutions(connection)
    for row in rows:
        if row["kind"] == "sale_review":
            row["resolved"] = row["key"] in resolved
    return rows


def _rule_progress_base(snapshot, rules):
    run_id = snapshot.get("runId", "")
    result = {"runId": run_id, "scope": "observed_since_baseline", "baselineAt": None,
              "tradeStartId": None, "tradeEndId": None, "ended": False, "tradePending": False, "items": {}}
    items = {item["id"]: item for item in snapshot.get("items", [])}
    rule_values = rules.values() if isinstance(rules, dict) else rules
    caps = {}
    for rule in rule_values:
        get = rule.get if isinstance(rule, dict) else lambda name, default=None: getattr(rule, name, default)
        caps[get("itemId")] = get("buyCap", 0)
    for item_id in items.keys() | caps.keys():
        item = items.get(item_id, {})
        bought_known = bool(run_id and item.get("runBoughtKnown", "runBought" in item))
        result["items"][str(item_id)] = {
            "bought": item.get("runBought") if bought_known else None,
            "buyCap": caps.get(item_id, 0), "sold": None,
            "listed": item.get("owned") if snapshot.get("ownedComplete") is True else None,
            "uncertain": False}
    return result


class AccountingStore:
    """Thread-safe writer; a failed export never loses committed accounting.

    Call observe before any action can advance. An exception must be surfaced,
    not ignored: retries are safe and a failed daily export is recoverable.
    """

    def __init__(self, directory: Path | str, *, clock=time.time):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "accounting.sqlite3"
        self.clock = clock
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, timeout=5, isolation_level=None, check_same_thread=False)
        try:
            self._db.execute("PRAGMA synchronous=FULL")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, SCHEMA):
                raise AccountingError("不支持此会计数据库版本，原账本已保留")
            self._db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS entries (
                    id INTEGER PRIMARY KEY, event_key TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL, item_id INTEGER NOT NULL,
                    auction_id INTEGER NOT NULL, day TEXT NOT NULL,
                    source TEXT NOT NULL, body TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS entries_day_item ON entries(day,item_id);
                CREATE INDEX IF NOT EXISTS entries_auction ON entries(auction_id,kind);
                CREATE TABLE IF NOT EXISTS purchase_basis (
                    item_id INTEGER PRIMARY KEY, quantity TEXT NOT NULL, total TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS dirty_days (day TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS prepared (
                    action_key TEXT PRIMARY KEY, source TEXT NOT NULL, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sale_state (auction_id INTEGER PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS review_resolutions (review_key TEXT PRIMARY KEY, resolution_key TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS legacy_dirty_days (day TEXT PRIMARY KEY);
                INSERT OR IGNORE INTO legacy_dirty_days(day)
                    SELECT day FROM dirty_days WHERE (SELECT user_version FROM pragma_user_version)=1;
                PRAGMA user_version=2;
                COMMIT;
            """)
            self.flush_exports()
        except BaseException:
            self._db.close()
            raise

    def close(self):
        with self._lock:
            self._db.close()

    def _now(self):
        now = self.clock()
        if type(now) not in (int, float) or not math.isfinite(now) or now <= 0:
            raise AccountingError("发现时间无效")
        day = dt.datetime.fromtimestamp(now).date().isoformat()
        return now, day

    def _existing(self, key, source):
        row = self._db.execute("SELECT body,source FROM entries WHERE event_key=?", (key,)).fetchone()
        if row:
            if row[1] != _dump(source):
                raise AccountingError("同一交易身份的凭证内容发生冲突，原账本已保留")
            return json.loads(row[0])
        return None

    def _base(self, key, kind, item_id, quantity, auction_id, now, day):
        return {"schema": SCHEMA, "key": key, "kind": kind, "at": now, "day": day,
                "timeBasis": "discovered", "itemId": item_id, "quantity": quantity,
                "auctionId": auction_id, "grossCopper": 0, "costCopper": None,
                "feeCopper": 0, "netProfitCopper": None, "costSource": "unknown",
                "feeSource": "none", "feeBps": None, "costNumerator": None, "costDenominator": None}

    def _put(self, record, source):
        self._db.execute("INSERT INTO entries(event_key,kind,item_id,auction_id,day,source,body) VALUES(?,?,?,?,?,?,?)",
                         (record["key"], record["kind"], record["itemId"], record["auctionId"],
                          record["day"], _dump(source), _dump(record)))
        self._db.execute("INSERT OR IGNORE INTO dirty_days(day) VALUES(?)", (record["day"],))

    def _basis(self, item_id, rule):
        row = self._db.execute("SELECT total,quantity FROM purchase_basis WHERE item_id=?", (item_id,)).fetchone()
        if row:
            return int(row[0]), int(row[1]), "actual_weighted"
        manual = rule.get("costCopper")
        return (manual, 1, "manual") if manual is not None else (None, None, "unknown")

    def _profit(self, row, numerator, denominator, cost_source, fee_bps, actual_fee=None):
        row.update(costNumerator=numerator, costDenominator=denominator, costSource=cost_source,
                   feeBps=fee_bps, feeSource="actual" if actual_fee is not None else "estimated")
        row["feeCopper"] = actual_fee if actual_fee is not None else _round_ratio(row["grossCopper"] * fee_bps, 10000)
        if numerator is not None:
            row["costCopper"] = _round_ratio(numerator * row["quantity"], denominator)
            row["netProfitCopper"] = row["grossCopper"] - row["costCopper"] - row["feeCopper"]

    def _record_receipt(self, value, rules, now, day):
        receipt = _receipt(value)
        key = _receipt_key(receipt["sourceSession"], receipt["actionId"], receipt["kind"])
        if self._existing(key, receipt) is not None:
            return 0
        kind = {"buy": "purchase", "sell": "listing", "cancel": "cancel"}[receipt["kind"]]
        row = self._base(key, kind, receipt["itemId"], receipt["qty"], receipt["auctionId"], now, day)
        row["evidenceAt"] = receipt["at"]
        if kind == "purchase":
            row.update(costCopper=receipt["total"], costSource="actual_purchase",
                       costNumerator=receipt["total"], costDenominator=receipt["qty"])
            prior = self._db.execute("SELECT quantity,total FROM purchase_basis WHERE item_id=?", (row["itemId"],)).fetchone()
            quantity, total = (int(prior[0]), int(prior[1])) if prior else (0, 0)
            self._db.execute("INSERT INTO purchase_basis(item_id,quantity,total) VALUES(?,?,?) "
                             "ON CONFLICT(item_id) DO UPDATE SET quantity=excluded.quantity,total=excluded.total",
                             (row["itemId"], str(quantity + row["quantity"]), str(total + receipt["total"])))
        elif kind == "listing":
            row["grossCopper"] = receipt["price"] * receipt["qty"]
            prepared = self._db.execute("SELECT source,body FROM prepared WHERE action_key=?", (key,)).fetchone()
            if prepared:
                intended = json.loads(prepared[0])
                if any(intended[name] != receipt[name] for name in ("itemId", "qty", "price", "total")):
                    raise AccountingError("发布凭证与已冻结成本的交易意图不匹配")
                frozen = json.loads(prepared[1])
                basis = (frozen["costNumerator"], frozen["costDenominator"], frozen["costSource"])
                bps = frozen["feeBps"]
            else:
                # A receipt replay after restart must not use today's costs for
                # a historical action whose original settings were not saved.
                basis, bps = (None, None, "unknown"), 500
            self._profit(row, *basis, bps)
            row["projection"] = True
        self._put(row, receipt)
        return 1

    def _matching_listing(self, source):
        values = self._db.execute("SELECT body FROM entries WHERE kind='listing' AND auction_id=?", (source["auctionId"],)).fetchall()
        listing = json.loads(values[0][0]) if len(values) == 1 else None
        if (listing and listing["itemId"] == source["itemId"] and source["quantity"] <= listing["quantity"]
                and all(part["totalPrice"] * listing["quantity"] == listing["grossCopper"] * part["quantity"] for part in source["parts"])):
            return listing
        return None

    def _sale_state(self, auction_id):
        value = self._db.execute("SELECT body FROM sale_state WHERE auction_id=?", (auction_id,)).fetchone()
        if value:
            return json.loads(value[0])
        # Version 1 observed a single API row as if it were the entire auction.
        # Never silently repair that interpretation without retained evidence.
        old = self._db.execute("SELECT body,source FROM entries WHERE event_key=?", ("sale:" + str(auction_id),)).fetchone()
        if old:
            body, source = json.loads(old[0]), json.loads(old[1])
            return {"row": body, "parts": source.get("parts", [source]), "blocked": True, "legacy": True}
        return None

    def _save_sale_state(self, state):
        self._db.execute("INSERT INTO sale_state(auction_id,body) VALUES(?,?) ON CONFLICT(auction_id) DO UPDATE SET body=excluded.body "
                         "WHERE sale_state.body<>excluded.body",
                         (state["row"]["auctionId"], _dump(state)))

    def _review_sale(self, source, reason, now, day):
        key = "sale-review:" + str(source["auctionId"]) + ":" + hashlib.sha256(_dump([source, reason]).encode()).hexdigest()[:24]
        if self._existing(key, source) is not None:
            return 0
        row = self._base(key, "sale_review", source["itemId"], source["quantity"], source["auctionId"], now, day)
        row.update(observedGrossCopper=source["totalPrice"], originalSaleKey="sale:" + str(source["auctionId"]), reviewReason=reason)
        self._put(row, source)
        return 1

    def _initial_sale(self, source, rules, now, day):
        row = self._base("sale:" + str(source["auctionId"]), "sale", source["itemId"], source["quantity"], source["auctionId"], now, day)
        row["grossCopper"] = source["totalPrice"]
        listing = self._matching_listing(source)
        if listing:
            row["listingKey"] = listing["key"]
            basis = (listing["costNumerator"], listing["costDenominator"], listing["costSource"])
            bps = listing["feeBps"]
        else:
            basis = (None, None, "unknown")
            bps = rules.get(row["itemId"], {}).get("feeBps", 500)
        self._profit(row, *basis, bps, source.get("feeCopper"))
        if "feeEvidenceId" in source:
            row["feeEvidenceId"] = source["feeEvidenceId"]
        row["observedRows"] = len(source["parts"])
        self._put(row, source)
        self._save_sale_state({"row": row, "parts": source["parts"], "blocked": False, "legacy": False})
        return 1

    def _sale_increment(self, source, state, now, day, *, repair_id=None, reviews=()):
        previous = state["row"]
        cumulative = dict(previous)
        cumulative.update(quantity=source["quantity"], grossCopper=source["totalPrice"])
        self._profit(cumulative, previous["costNumerator"], previous["costDenominator"],
                     previous["costSource"], previous["feeBps"], source.get("feeCopper"))
        if cumulative["feeCopper"] < previous["feeCopper"] or cumulative["feeSource"] != previous["feeSource"]:
            raise AccountingError("增量手续费凭证变化，不能自动改写已记费用")
        key = "sale:" + str(source["auctionId"]) + ":" + str(source["quantity"]) + ":" + str(source["totalPrice"])
        row = self._base(key, "sale", source["itemId"], source["quantity"] - previous["quantity"], source["auctionId"], now, day)
        row.update(grossCopper=source["totalPrice"] - previous["grossCopper"],
                   feeCopper=cumulative["feeCopper"] - previous["feeCopper"], feeBps=previous["feeBps"],
                   feeSource=previous["feeSource"], costSource=previous["costSource"],
                   costNumerator=previous["costNumerator"], costDenominator=previous["costDenominator"],
                   cumulativeQuantity=source["quantity"], cumulativeGrossCopper=source["totalPrice"],
                   observedRows=len(source["parts"]), incrementOf=previous["key"])
        if previous["costCopper"] is not None:
            row["costCopper"] = cumulative["costCopper"] - previous["costCopper"]
            row["netProfitCopper"] = row["grossCopper"] - row["costCopper"] - row["feeCopper"]
        if previous.get("listingKey"):
            row["listingKey"] = previous["listingKey"]
        if repair_id:
            row.update(adjustmentOf=previous["key"], repairEvidenceId=repair_id, resolvedReviewKeys=list(reviews))
        self._put(row, source)
        for review in reviews:
            self._db.execute("INSERT INTO review_resolutions(review_key,resolution_key) VALUES(?,?)", (review, key))
        # The aggregate cost/fee reference remains frozen while new events are
        # append-only differences, so integer rounding is independent of polls.
        cumulative.update(key=previous["key"], at=previous["at"], day=previous["day"])
        self._save_sale_state({"row": cumulative, "parts": source["parts"], "blocked": False, "legacy": False})
        return 1

    def _record_sale(self, source, rules, now, day):
        state = self._sale_state(source["auctionId"])
        if state is None:
            return self._initial_sale(source, rules, now, day)
        previous = state["row"]
        same = (source["itemId"] == previous["itemId"] and source["quantity"] == previous["quantity"]
                and source["totalPrice"] == previous["grossCopper"]
                and Counter(map(_dump, source["parts"])) == Counter(map(_dump, state["parts"])))
        if same:
            return 0
        listing = self._matching_listing(source)
        prior_parts, new_parts = Counter(map(_dump, state["parts"])), Counter(map(_dump, source["parts"]))
        strict_extension = all(new_parts[key] >= count for key, count in prior_parts.items())
        full_quantity = bool(listing and source["quantity"] == listing["quantity"])
        if (not state["blocked"] and listing and previous.get("listingKey") == listing["key"]
                and source["itemId"] == previous["itemId"] and source["quantity"] > previous["quantity"]
                and source["totalPrice"] > previous["grossCopper"] and (strict_extension or full_quantity)
                and ("actual" if "feeCopper" in source else "estimated") == previous["feeSource"]):
            return self._sale_increment(source, state, now, day)
        state["blocked"] = True
        self._save_sale_state(state)
        reason = "旧版逐行已售记录须用保留的完整快照显式核对" if state.get("legacy") else "已售明细减少、变价或无法证明新增；保留累计，不重复计收"
        return self._review_sale(source, reason, now, day)

    def repair_owned(self, snapshot, *, evidence_id, auction_ids=None):
        """Explicit v1 correction using a retained full snapshot; never deletes.

        Every original single-row sale/review must occur simultaneously in the
        supplied multiset, exactly once per recorded occurrence. This narrowly
        repairs the v1 multiple-SOLD-rows bug, not arbitrary historical diffs.
        """
        evidence_id = _identity(evidence_id, "修复证据标识")
        if not isinstance(snapshot, dict) or snapshot.get("ownedComplete") is not True:
            raise AccountingError("修复需要保留的完整自有挂单快照")
        owned = snapshot.get("owned")
        if not isinstance(owned, list) or len(owned) > 10000:
            raise AccountingError("修复快照条目无效")
        groups = _sold_groups(owned)
        ids = set(groups) if auction_ids is None else {_integer(value, "挂单ID", 1) for value in auction_ids}
        with self._lock:
            now, day = self._now()
            self._db.execute("BEGIN IMMEDIATE")
            try:
                written = 0
                resolved = _resolutions(self._db)
                for auction_id in sorted(ids):
                    source, state = groups.get(auction_id), self._sale_state(auction_id)
                    if not source or not state:
                        if auction_ids is not None:
                            raise AccountingError("指定修复挂单缺少原账单或完整快照")
                        continue
                    if not state.get("legacy"):
                        continue
                    records = self._db.execute("SELECT event_key,kind,body,source FROM entries WHERE auction_id=? AND kind IN ('sale','sale_review') ORDER BY id", (auction_id,)).fetchall()
                    legacy = [row for row in records if json.loads(row[2]).get("schema", 1) == 1 and row[0] not in resolved]
                    original_sales = [row for row in legacy if row[1] == "sale"]
                    reviews = [row for row in legacy if row[1] == "sale_review"]
                    if len(original_sales) != 1 or not reviews:
                        if auction_ids is not None:
                            raise AccountingError("旧版缺少独立待核对明细证据；完全相同行的遗漏次数无法从原账本还原，拒绝自动修复")
                        continue
                    expected = Counter(row[3] for row in legacy)
                    actual = Counter(map(_dump, source["parts"]))
                    if expected != actual:
                        raise AccountingError("修复快照未同时精确包含所有原已售及待核对明细")
                    previous = state["row"]
                    if (source["itemId"] != previous["itemId"] or source["quantity"] <= previous["quantity"]
                            or source["totalPrice"] <= previous["grossCopper"]):
                        raise AccountingError("修复累计数量或金额不合法")
                    if previous["costCopper"] is not None and not self._matching_listing(source):
                        raise AccountingError("已知成本修复缺少相同发布的数量和单价证明")
                    # Only reviewed v1 evidence is resolved; unrelated later
                    # warnings remain visible and never disappear silently.
                    written += self._sale_increment(source, state, now, day, repair_id=evidence_id,
                                                    reviews=[row[0] for row in reviews])
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self.flush_exports()
            return written

    def observe(self, snapshot: dict, rules=()) -> int:
        """Persist one validated batch atomically, then recover daily exports.

        Receipts are in confirmed order. Only a complete owned-auction query
        supplies sale evidence. Missing/old fields do not fabricate entries.
        """
        if not isinstance(snapshot, dict):
            raise AccountingError("会计快照无效")
        receipts = snapshot.get("receipts", [])
        owned = snapshot.get("owned", [])
        if not isinstance(receipts, list) or len(receipts) > 1000 or not isinstance(owned, list) or len(owned) > 10000:
            raise AccountingError("会计凭证数量无效")
        rule_map = _rule_map(rules)
        evicted = _integer(snapshot.get("receiptEvicted", 0), "凭证淘汰数量")
        groups = _sold_groups(owned) if snapshot.get("ownedComplete") is True else None
        with self._lock:
            now, day = self._now()
            self._db.execute("BEGIN IMMEDIATE")
            try:
                prior = self._db.execute("SELECT value FROM metadata WHERE key='receiptEvicted'").fetchone()
                if evicted > (int(prior[0]) if prior else 0):
                    self._db.execute("INSERT INTO metadata(key,value) VALUES('receiptEvicted',?) "
                                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(evicted),))
                written = sum(self._record_receipt(receipt, rule_map, now, day) for receipt in receipts)
                if groups is not None:
                    for source in groups.values():
                        written += self._record_sale(source, rule_map, now, day)
                    for (body,) in self._db.execute("SELECT body FROM sale_state").fetchall():
                        state = json.loads(body)
                        row = state["row"]
                        if row["auctionId"] in groups:
                            continue
                        # Clearing mail can remove sold rows. Preserve the
                        # cumulative amount, and never reset a baseline to zero.
                        missing = {"auctionId": row["auctionId"], "itemId": row["itemId"],
                                   "quantity": 0, "totalPrice": 0, "parts": [], "status": 1}
                        listing = self._matching_listing(missing)
                        if listing and row["quantity"] == listing["quantity"]:
                            state["blocked"] = True
                            self._save_sale_state(state)
                        else:
                            written += self._record_sale(missing, rule_map, now, day)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self.flush_exports()
            return written

    def prepare(self, snapshot: dict, rules=()) -> bool:
        """Freeze a sell cost reference durably BEFORE ARM or the trading key.

        Repeat preparation with the same intent returns the original frozen
        settings. An unmatched changed intent is rejected without overwriting.
        Preparation alone is not a listing, expense, or sale.
        """
        if not isinstance(snapshot, dict):
            raise AccountingError("交易准备快照无效")
        if snapshot.get("pending") != "sell":
            return False
        intent = snapshot.get("intent")
        if not isinstance(intent, dict):
            raise AccountingError("发布准备意图缺失")
        source = {"sourceSession": _identity(snapshot.get("session"), "交易会话"),
                  "actionId": _identity(snapshot.get("actionId"), "交易动作")}
        for name, low, high in (("itemId", 1, 10_000_000), ("qty", 1, 10**9),
                                ("price", 1, MAX_VALUE), ("total", 0, 0)):
            source[name] = _integer(intent.get(name), name, low, high)
        key = _receipt_key(source["sourceSession"], source["actionId"], "sell")
        rule = _rule_map(rules).get(source["itemId"], {})
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                prior = self._db.execute("SELECT source FROM prepared WHERE action_key=?", (key,)).fetchone()
                if prior:
                    if prior[0] != _dump(source):
                        raise AccountingError("相同发布动作的准备意图冲突，已保留原成本")
                    self._db.execute("COMMIT")
                    return False
                # Never retroactively create a preparation for a receipt that
                # was already finalized without one.
                if self._db.execute("SELECT 1 FROM entries WHERE event_key=?", (key,)).fetchone():
                    raise AccountingError("发布已入账，不能追溯修改成本快照")
                row = self._base(key, "listing", source["itemId"], source["qty"], 0, *self._now())
                row["grossCopper"] = source["price"] * source["qty"]
                self._profit(row, *self._basis(row["itemId"], rule), rule.get("feeBps", 500))
                self._db.execute("INSERT INTO prepared(action_key,source,body) VALUES(?,?,?)", (key, _dump(source), _dump(row)))
                self._db.execute("COMMIT")
                return True
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def import_receipts(self, receipts, rules=()):
        """Explicit complete confirmed receipts only; ordinary old logs do not qualify."""
        return self.observe({"receipts": receipts}, rules)

    def quote(self, item_id, quantity, gross_copper, *, cost_copper=None, fee_bps=500):
        """Read-only current cost reference; future changes never edit entries."""
        item_id = _integer(item_id, "物品ID", 1, 10_000_000)
        quantity = _integer(quantity, "数量", 1, 10**9)
        gross_copper = _integer(gross_copper, "总价")
        if cost_copper is not None:
            cost_copper = _integer(cost_copper, "手工成本")
        fee_bps = _integer(fee_bps, "估计费率", 0, 10000)
        with self._lock:
            row = self._base("", "listing", item_id, quantity, 0, *self._now())
            row["grossCopper"] = gross_copper
            self._profit(row, *self._basis(item_id, {"costCopper": cost_copper}), fee_bps)
            row["projection"] = True
            return row

    def summary(self, day=None, item_id=None):
        with self._lock:
            return _summary(self._db, day, item_id)

    def rule_progress(self, snapshot: dict, rules=()) -> dict:
        try:
            request, run_id = snapshot.get("runStartRequest"), snapshot.get("runId")
            if request and run_id:
                key = self._cancelled_start_key(request)
                with self._lock:
                    cancelled = self._db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
                if cancelled is not None:
                    if cancelled[0] != request:
                        raise AccountingError("已结束开始请求的展示标记无效")
                    closed = self.close_run_progress(run_id)
                    if closed.get("error"):
                        result = _rule_progress_base(snapshot, rules)
                        result.update(closed)
                        return result
            return self._rule_progress(snapshot, rules)
        except Exception:
            # This is derived display state. Reliable receipt persistence in
            # observe() keeps its original error handling and safety boundary.
            result = _rule_progress_base(snapshot, rules)
            result["error"] = "本轮售出统计暂不可用，显示待核实；原成交账本保留"
            return result

    @staticmethod
    def _cancelled_start_key(request):
        _identity(request, "已取消的开始请求")
        return "cancelled-progress-start:" + hashlib.sha256(request.encode("ascii")).hexdigest()

    def close_start_progress(self, request):
        """Remember a cancelled START whose final run ID may arrive later."""
        try:
            key = self._cancelled_start_key(request)
            with self._lock:
                self._db.execute("INSERT OR IGNORE INTO metadata(key,value) VALUES(?,?)", (key, request))
            return {}
        except Exception:
            return {"error": "已取消开始请求的统计边界待核实；原成交账本保留"}

    @staticmethod
    def _progress_key(run_id):
        _identity(run_id, "本轮运行标记")
        return "rule-progress:" + hashlib.sha256(run_id.encode("ascii")).hexdigest()

    @staticmethod
    def _decode_progress(saved, run_id):
        if saved is None:
            return None
        state = json.loads(saved[0])
        if state["version"] not in (1, 2) or state["runId"] != run_id:
            raise AccountingError("本轮统计基线版本或身份无效")
        _integer(state["cursor"], "本轮账目游标")
        baseline = state["baselineAt"]
        if baseline is not None:
            if type(baseline) not in (int, float) or not math.isfinite(baseline) or baseline <= 0:
                raise AccountingError("本轮统计时间无效")
            dt.datetime.fromtimestamp(baseline)
        for item_id, quantity in state["sold"].items():
            _integer(int(item_id), "物品ID", 1, 10_000_000)
            _integer(quantity, "本轮确认售出数量")
        for review, item_id in state["reviews"].items():
            if not isinstance(review, str) or not review:
                raise AccountingError("待核对记录标记无效")
            _integer(item_id, "待核对物品ID", 1, 10_000_000)
        # v1 kept only the moving cursor. It cannot reconstruct a fixed log
        # boundary, so wait for a new complete baseline instead of inventing one.
        if state["version"] == 1:
            return None
        if type(state["ended"]) is not bool:
            raise AccountingError("本轮结束标记无效")
        if type(state.get("tradePending", False)) is not bool:
            raise AccountingError("本轮未决标记无效")
        if baseline is None:
            if state["tradeStartId"] is not None or not state["ended"] or state["sold"]:
                raise AccountingError("未建立基线的本轮统计无效")
        else:
            _integer(state["tradeStartId"], "本轮账目起点", 0, state["cursor"])
        if state["ended"]:
            _integer(state["endId"], "本轮账目终点", state["cursor"])
        elif state["endId"] is not None:
            raise AccountingError("未结束的本轮已有终点")
        return state

    def _advance_progress(self, state, end_id):
        previous_cursor = state["cursor"]
        for entry_id, kind, item_id, body, event_key in self._db.execute(
                "SELECT id,kind,item_id,body,event_key FROM entries WHERE id>? AND id<=? ORDER BY id",
                (previous_cursor, end_id)):
            if kind == "sale":
                quantity = _integer(json.loads(body)["quantity"], "已确认售出增量")
                item_key = str(item_id)
                state["sold"][item_key] = _integer(state["sold"].get(item_key, 0) + quantity, "本轮确认售出数量")
            elif kind == "sale_review":
                state["reviews"][event_key] = item_id
            state["cursor"] = entry_id
        changed = state["cursor"] != previous_cursor
        if changed:
            reviews = list(state["reviews"])
            for offset in range(0, len(reviews), 500):
                group = reviews[offset:offset + 500]
                placeholders = ",".join("?" for _ in group)
                for (review,) in self._db.execute(
                        "SELECT review_key FROM review_resolutions WHERE review_key IN (" + placeholders + ")", group):
                    state["reviews"].pop(review, None)
        return changed

    def _save_progress(self, key, state):
        self._db.execute("INSERT INTO metadata(key,value) VALUES(?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, _dump(state)))

    def _rule_progress(self, snapshot: dict, rules=()) -> dict:
        """Consume only new confirmed entries until this run's explicit end."""
        result = _rule_progress_base(snapshot, rules)
        run_id = result["runId"]
        if not run_id:
            return result
        key = self._progress_key(run_id)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                saved = self._db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
                state = self._decode_progress(saved, run_id)
                if state is None:
                    if snapshot.get("ownedComplete") is not True:
                        self._db.execute("COMMIT")
                        return result
                    baseline, _ = self._now()
                    dt.datetime.fromtimestamp(baseline)
                    start_id = self._db.execute("SELECT COALESCE(MAX(id),0) FROM entries").fetchone()[0]
                    state = {"version": 2, "runId": run_id, "baselineAt": baseline, "tradeStartId": start_id,
                             "cursor": start_id, "ended": False, "endId": None, "sold": {},
                             "reviews": {row[0]: row[1] for row in self._db.execute(
                                 "SELECT e.event_key,e.item_id FROM entries e LEFT JOIN review_resolutions r "
                                 "ON r.review_key=e.event_key WHERE e.kind='sale_review' AND r.review_key IS NULL")}}
                    changed = True
                elif state["ended"]:
                    changed = False
                else:
                    end_id = self._db.execute("SELECT COALESCE(MAX(id),0) FROM entries").fetchone()[0]
                    changed = self._advance_progress(state, end_id)
                if changed:
                    self._save_progress(key, state)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        result.update(baselineAt=state["baselineAt"], tradeStartId=state["tradeStartId"],
                      tradeEndId=state["endId"], ended=state["ended"], tradePending=state.get("tradePending", False))
        uncertain = set(state["reviews"].values())
        for item_id, values in result["items"].items():
            values["sold"] = state["sold"].get(item_id, 0) if state["baselineAt"] is not None else None
            values["uncertain"] = int(item_id) in uncertain
        return result

    def close_run_progress(self, run_id, *, trade_pending=False):
        """Freeze derived display bounds; authoritative accounting keeps running."""
        try:
            if type(trade_pending) is not bool:
                raise AccountingError("本轮未决标记无效")
            key = self._progress_key(run_id)
            with self._lock:
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    saved = self._db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
                    state = self._decode_progress(saved, run_id)
                    if state is None or not state["ended"]:
                        end_id = self._db.execute("SELECT COALESCE(MAX(id),0) FROM entries").fetchone()[0]
                        if state is None:
                            state = {"version": 2, "runId": run_id, "baselineAt": None, "tradeStartId": None,
                                     "cursor": end_id, "sold": {}, "reviews": {}}
                        else:
                            self._advance_progress(state, end_id)
                        state.update(ended=True, endId=end_id, tradePending=trade_pending)
                        self._save_progress(key, state)
                    elif trade_pending and not state.get("tradePending", False):
                        state["tradePending"] = True
                        self._save_progress(key, state)
                    self._db.execute("COMMIT")
                except BaseException:
                    self._db.execute("ROLLBACK")
                    raise
            return {"runId": run_id, "tradeStartId": state["tradeStartId"], "tradeEndId": state["endId"],
                    "ended": True, "tradePending": state.get("tradePending", False)}
        except Exception:
            return {"runId": run_id, "ended": True, "tradeStartId": None, "tradeEndId": None, "tradePending": trade_pending,
                    "error": "本轮显示统计结束边界待核实；原成交账本保留"}

    def entries(self, day=None, item_id=None, limit=200):
        with self._lock:
            return _entries(self._db, day, item_id, limit)

    def flush_exports(self):
        """Commit dirty markers with entries; clear only after fsynced replacement.

        Holding the SQLite write lock serializes separate writer instances too.
        A crash before marker clearing regenerates the same nonduplicated JSONL.
        """
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                legacy_days = {row[0] for row in self._db.execute("SELECT day FROM legacy_dirty_days")}
                days = [row[0] for row in self._db.execute("SELECT day FROM dirty_days UNION SELECT day FROM legacy_dirty_days ORDER BY day")]
                for day in days:
                    folder = self.directory / "Logs" / _day(day)
                    folder.mkdir(parents=True, exist_ok=True)
                    if day in legacy_days:
                        # A v1 crash may have committed entries but not exported
                        # them. Recover those rows separately; preserving old
                        # evidence must not silently discard its dirty marker.
                        recovered = folder / "accounting.legacy-recovered.jsonl"
                        temporary = recovered.with_name(recovered.name + ".new")
                        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                            for row in self._db.execute("SELECT id,body FROM entries WHERE day=? ORDER BY id", (day,)):
                                body = json.loads(row[1])
                                if body.get("schema", 1) == 1:
                                    handle.write(_dump({"id": row[0], **body}) + "\n")
                            handle.flush()
                            os.fsync(handle.fileno())
                        os.replace(temporary, recovered)
                    # Version 1 exports are historical evidence and stay
                    # untouched, including when a correction is on the same day.
                    target = folder / "accounting.v2.jsonl"
                    temporary = target.with_name(target.name + ".new")
                    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                        for row in self._db.execute("SELECT id,body FROM entries WHERE day=? ORDER BY id", (day,)):
                            body = json.loads(row[1])
                            if body.get("schema", 1) >= 2:
                                handle.write(_dump({"id": row[0], **body}) + "\n")
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temporary, target)
                    self._db.execute("DELETE FROM legacy_dirty_days WHERE day=?", (day,))
                    self._db.execute("DELETE FROM dirty_days WHERE day=?", (day,))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise


def load_accounting(directory: Path | str, day=None, item_id=None, limit=200):
    """Bounded detail query through a read-only connection; never creates a DB."""
    _where(day, item_id)
    _integer(limit, "账单条数", 1, 10000)
    path = Path(directory) / "accounting.sqlite3"
    if not path.exists():
        empty = sqlite3.connect(":memory:")
        try:
            empty.execute("CREATE TABLE entries(id INTEGER, event_key TEXT, kind TEXT, body TEXT, day TEXT, item_id INTEGER)")
            return {"available": False, "summary": _summary(empty, day, item_id), "entries": [], "notes": list(NOTES)}
        finally:
            empty.close()
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        if connection.execute("PRAGMA user_version").fetchone()[0] not in (1, SCHEMA):
            raise AccountingError("会计数据库版本不受支持")
        connection.execute("BEGIN")
        return {"available": True, "summary": _summary(connection, day, item_id),
                "entries": _entries(connection, day, item_id, limit), "notes": _notes(connection)}
    finally:
        connection.close()
