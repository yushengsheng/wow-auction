"""Isolated accounting regression; the root agent cleans owned run artifacts."""
import concurrent.futures
import datetime as dt
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
import uuid

from wow_auction.storage.accounting import AccountingError, AccountingStore, load_accounting


def receipt(action="1", kind="buy", item=3371, qty=3, total=100, price=34, auction=0, **extra):
    return {"sourceSession": "test:session", "actionId": action, "kind": kind,
            "status": "confirmed", "itemId": item, "qty": qty, "total": total,
            "price": price, "auctionId": auction, "at": 1796227198, **extra}


def post(action="2", **extra):
    return receipt(action, "sell", total=0, price=100, auction=101, **extra)


def sale(auction=101, item=3371, qty=3, total=300, **extra):
    return {"auctionId": auction, "itemId": item, "quantity": qty,
            "totalPrice": total, "unitPrice": 0, "status": 1, **extra}


def prepare(store, value, rules=()):
    return store.prepare({"session": value["sourceSession"], "actionId": value["actionId"],
                          "pending": "sell", "intent": {key: value[key] for key in ("itemId", "qty", "total", "price")}}, rules)


class AccountingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = Path(os.environ.get("WAA_ACCOUNTING_TEST_ROOT", Path(__file__).parents[1] /
                    "测试文件夹" / "v04-20261203" / "accounting"))
        cls.root = base / ("run-" + uuid.uuid4().hex)
        cls.root.mkdir(parents=True)
        (cls.root / "OWNER.txt").write_text("test_accounting.py task-owned artifacts\n", encoding="utf-8")
        cls.previous_env = {name: os.environ.get(name) for name in ("TEMP", "TMP")}
        for name in cls.previous_env:
            os.environ[name] = str(cls.root)
        print("ACCOUNTING_TEST_RUN=" + str(cls.root))

    @classmethod
    def tearDownClass(cls):
        for name, value in cls.previous_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def setUp(self):
        self.directory = self.root / self._testMethodName
        self.now = [dt.datetime(2026, 12, 2, 23, 59, 58).timestamp()]
        self.store = AccountingStore(self.directory, clock=lambda: self.now[0])
        self.addCleanup(self.store.close)

    def test_weighted_actual_cost_and_listing_never_count_as_revenue(self):
        self.store.observe({"receipts": [receipt(), receipt("2", qty=2, total=101)]})
        value = post("3")
        rules = [{"itemId": 3371, "costCopper": 9999, "feeBps": 500}]
        prepare(self.store, value, rules)
        self.store.observe({"receipts": [value]}, rules)
        summary = self.store.summary()
        self.assertEqual((summary["purchaseCopper"], summary["saleCount"], summary["grossCopper"]), (201, 0, 0))
        listing = self.store.entries()[0]
        self.assertEqual((listing["costCopper"], listing["netProfitCopper"], listing["costSource"]), (121, 164, "actual_weighted"))
        self.store.observe({"ownedComplete": True, "owned": [sale(qty=2, total=200)]}, rules)
        row = self.store.entries()[0]
        self.assertEqual((row["costCopper"], row["feeCopper"], row["netProfitCopper"]), (80, 10, 110))

    def test_prepare_survives_restart_and_changed_manual_cost(self):
        value = post()
        old = [{"itemId": 3371, "costCopper": 12, "feeBps": 1000}]
        new = [{"itemId": 3371, "costCopper": 999, "feeBps": 5000}]
        self.assertTrue(prepare(self.store, value, old))
        other = AccountingStore(self.directory, clock=lambda: self.now[0])
        try:
            self.assertFalse(prepare(other, value, new))
            other.observe({"receipts": [value], "ownedComplete": True, "owned": [sale()]}, new)
            row = other.entries()[0]
            self.assertEqual((row["costCopper"], row["feeCopper"], row["netProfitCopper"]), (36, 30, 234))
            self.assertEqual(other.summary()["saleCount"], 1)
        finally:
            other.close()

    def test_unknown_cost_never_becomes_zero_or_current_manual_cost(self):
        rules = [{"itemId": 3371, "costCopper": 0}]
        self.store.observe({"receipts": [post()], "ownedComplete": True, "owned": [sale()]}, rules)
        summary = self.store.summary()
        self.assertEqual(summary["grossCopper"], 300)
        self.assertEqual(summary["unknownCostSales"], 1)
        self.assertIsNone(summary["netProfitCopper"])
        self.assertIsNone(self.store.entries()[0]["costCopper"])

    def test_explicit_manual_zero_is_a_known_cost_after_prepare(self):
        rules = [{"itemId": 3371, "costCopper": 0}]
        value = post()
        prepare(self.store, value, rules)
        self.store.observe({"receipts": [value], "ownedComplete": True, "owned": [sale()]}, rules)
        self.assertEqual(self.store.summary()["netProfitCopper"], 285)
        self.assertEqual(self.store.entries()[0]["costSource"], "manual")

    def test_repeated_snapshots_and_new_store_are_idempotent(self):
        value = {"receipts": [receipt(), post()], "ownedComplete": True, "owned": [sale()]}
        self.assertEqual(self.store.observe(value), 3)
        self.assertEqual(self.store.observe(value), 0)
        other = AccountingStore(self.directory, clock=lambda: self.now[0] + 10)
        try:
            self.assertEqual(other.observe(value), 0)
            self.assertEqual(len(other.entries()), 3)
        finally:
            other.close()
        exported = list(self.directory.glob("Logs/*/accounting.v2.jsonl"))
        self.assertEqual(len(exported), 1)
        self.assertEqual(len(exported[0].read_text(encoding="utf-8").splitlines()), 3)

    def test_changed_sale_evidence_is_review_only_and_deduplicated(self):
        self.store.observe({"ownedComplete": True, "owned": [sale(qty=1, total=100)]})
        changed = {"ownedComplete": True, "owned": [sale(qty=2, total=200)]}
        self.assertEqual(self.store.observe(changed), 1)
        self.assertEqual(self.store.observe(changed), 0)
        summary = self.store.summary()
        self.assertEqual((summary["saleCount"], summary["soldQuantity"], summary["grossCopper"], summary["reviewCount"]), (1, 1, 100, 1))
        self.assertIsNone(summary["netProfitCopper"])

    def test_export_failure_recovers_from_committed_database(self):
        with patch('wow_auction.storage.accounting.os.replace', side_effect=OSError("simulated export failure")):
            self.assertEqual(self.store.observe({"receipts": [receipt()]}), 1)
            self.assertIn("导出暂不可用", self.store.warning())
        self.assertEqual(self.store.summary()["purchaseCount"], 1)
        other = AccountingStore(self.directory, clock=lambda: self.now[0])
        try:
            self.assertEqual(other.observe({"receipts": [receipt()]}), 0)
            export = next(self.directory.glob("Logs/*/accounting.v2.jsonl"))
            self.assertEqual(len(export.read_text(encoding="utf-8").splitlines()), 1)
            self.assertEqual(other._db.execute("SELECT COUNT(*) FROM dirty_days").fetchone()[0], 0)
        finally:
            other.close()

    def test_invalid_later_receipt_is_isolated_without_undoing_valid_basis(self):
        self.assertEqual(self.store.observe({"receipts": [receipt(), receipt("2", total=-1)]}), 1)
        self.assertEqual(self.store.summary()["purchaseCount"], 1)
        self.assertEqual(self.store.quote(3371, 1, 100, cost_copper=7)["costSource"], "actual_weighted")
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0], 1)

    def test_receipt_identity_conflict_preserves_original(self):
        self.store.observe({"receipts": [receipt()]})
        self.assertEqual(self.store.observe({"receipts": [receipt(total=101)]}), 0)
        self.assertEqual(self.store.summary()["purchaseCopper"], 100)

    def test_prepare_intent_conflict_keeps_original_and_receipt_has_unknown_cost(self):
        value = post()
        prepare(self.store, value)
        changed = {**value, "qty": 2}
        self.assertFalse(prepare(self.store, changed))
        self.assertEqual(self.store.observe({"receipts": [changed]}), 1)
        self.assertEqual(self.store.summary()["listingCount"], 1)
        self.assertIsNone(self.store.entries()[0]["costCopper"])

    def test_new_buy_and_config_cannot_change_past_sale(self):
        self.store.observe({"receipts": [receipt()]})
        value = post()
        prepare(self.store, value)
        self.store.observe({"receipts": [value], "ownedComplete": True, "owned": [sale()]})
        before = self.store.entries()[0]
        self.store.observe({"receipts": [receipt("3", qty=1, total=9999)]}, [{"itemId": 3371, "costCopper": 8888}])
        after = next(row for row in self.store.entries() if row["kind"] == "sale")
        self.assertEqual(before, after)

    def test_incomplete_owned_and_posted_counter_do_not_create_sales(self):
        self.assertEqual(self.store.observe({"owned": [sale()], "ownedComplete": False,
                                            "items": [{"id": 3371, "sold": 99}]}), 0)
        self.assertEqual(self.store.summary()["saleCount"], 0)

    def test_midnight_uses_discovery_day_and_readonly_filters(self):
        self.store.observe({"receipts": [receipt()]})
        self.now[0] += 4
        self.store.observe({"receipts": [receipt("2", item=3372)]})
        previous = load_accounting(self.directory, day="2026-12-02")
        current = load_accounting(self.directory, day="2026-12-03", item_id=3372)
        self.assertEqual(previous["summary"]["purchaseCount"], 1)
        self.assertEqual(current["summary"]["purchaseCount"], 1)
        self.assertEqual(current["entries"][0]["timeBasis"], "discovered")
        self.assertEqual(len(list(self.directory.glob("Logs/*/accounting.v2.jsonl"))), 2)

    def test_readonly_missing_database_creates_no_files(self):
        missing = self.directory / "not-created"
        result = load_accounting(missing)
        self.assertFalse(result["available"])
        self.assertEqual(result["summary"]["saleCount"], 0)
        self.assertFalse(missing.exists())

    def test_actual_fee_requires_evidence_and_preserves_integer_copper(self):
        self.assertEqual(self.store.observe({"ownedComplete": True, "owned": [sale(feeCopper=3)]}), 0)
        self.store.observe({"ownedComplete": True, "owned": [sale(feeCopper=3, feeEvidenceId="invoice:opaque")]})
        row = self.store.entries()[0]
        self.assertEqual((row["feeCopper"], row["feeSource"]), (3, "actual"))
        self.assertEqual(self.store.summary()["estimatedFeeSales"], 0)

    def test_multiple_listings_for_same_id_do_not_guess_cost_binding(self):
        for action in ("1", "2"):
            value = post(action)
            prepare(self.store, value, [{"itemId": 3371, "costCopper": 5}])
            self.store.observe({"receipts": [value]})
        self.store.observe({"ownedComplete": True, "owned": [sale()]})
        self.assertIsNone(self.store.entries()[0]["costCopper"])

    def test_two_writer_instances_deduplicate_and_export_consistently(self):
        other = AccountingStore(self.directory, clock=lambda: self.now[0])
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(lambda store: store.observe({"receipts": [receipt()]}), (self.store, other)))
            self.assertEqual(sum(outcomes), 1)
            self.assertEqual(self.store.summary()["purchaseCount"], 1)
            export = next(self.directory.glob("Logs/*/accounting.v2.jsonl"))
            self.assertEqual(len(export.read_text(encoding="utf-8").splitlines()), 1)
        finally:
            other.close()

    def test_rounding_large_values_uses_integer_arithmetic(self):
        value = 10**15 - 1
        self.store.observe({"receipts": [receipt(qty=3, total=value)]})
        quote = self.store.quote(3371, 1, value, fee_bps=3333)
        self.assertEqual(quote["costCopper"], value // 3)
        self.assertEqual(quote["feeCopper"], (value * 3333 * 2 + 10000) // 20000)
        self.assertTrue(all(type(quote[key]) is int for key in ("costCopper", "feeCopper", "netProfitCopper")))

    def test_receipt_eviction_notice_is_persistent_and_not_claimed_as_loss(self):
        self.store.observe({"receiptEvicted": 17})
        self.store.observe({"receiptEvicted": 2})
        result = load_accounting(self.directory)
        self.assertTrue(any("淘汰17条" in note and "不等于漏账" in note for note in result["notes"]))
        self.assertEqual(result["summary"]["purchaseCount"], 0)

    def test_review_on_next_day_keeps_previous_day_profit_incomplete(self):
        value = post()
        rules = [{"itemId": 3371, "costCopper": 10}]
        prepare(self.store, value, rules)
        self.store.observe({"receipts": [value], "ownedComplete": True, "owned": [sale(qty=1, total=100)]}, rules)
        self.assertEqual(self.store.summary(day="2026-12-02")["netProfitCopper"], 85)
        self.now[0] += 4
        self.store.observe({"ownedComplete": True, "owned": [sale(qty=2, total=200)]})
        result = load_accounting(self.directory, day="2026-12-02")
        self.assertEqual(result["summary"]["reviewCount"], 0)
        self.assertEqual(result["summary"]["unresolvedReviewCount"], 1)
        self.assertIsNone(result["summary"]["netProfitCopper"])
        self.assertEqual(result["summary"]["knownProfitCopper"], 85)
        self.assertTrue(any("累计有1条待核对" in note for note in result["notes"]))

    def _listing(self, quantity=5, price=41, cost=10):
        value = {**post(), "qty": quantity, "price": price}
        rules = [{"itemId": 3371, "costCopper": cost}]
        prepare(self.store, value, rules)
        self.store.observe({"receipts": [value]}, rules)
        return rules

    def _observe_rows(self, rows):
        return self.store.observe({"ownedComplete": True, "owned": rows})

    def _legacy_multiple_rows(self):
        original = sale(qty=2, total=82)
        review = sale(qty=3, total=123)
        # Faithful v1 fixtures use the former single-row source whitelist.
        for source in (original, review):
            source.pop("unitPrice")
        now, day = self.store._now()
        old = self.store._base("sale:101", "sale", 3371, 2, 101, now, day)
        old.update(schema=1, grossCopper=82, feeCopper=4, feeBps=500, feeSource="estimated")
        self.store._put(old, original)
        pending = self.store._base("sale-review:101:legacy", "sale_review", 3371, 3, 101, now, day)
        pending.update(schema=1, observedGrossCopper=123, reviewReason="v1 single-row mismatch")
        self.store._put(pending, review)
        self.store._db.execute("PRAGMA user_version=1")
        folder = self.directory / "Logs" / day
        folder.mkdir(parents=True, exist_ok=True)
        legacy_export = folder / "accounting.jsonl"
        legacy_export.write_text(json.dumps(old) + "\n" + json.dumps(pending) + "\n", encoding="utf-8")
        return {"ownedComplete": True, "owned": [sale(qty=3, total=123), sale(qty=2, total=82)]}, old, pending, legacy_export

    def test_full_snapshot_aggregates_distinct_sold_rows_and_excludes_active(self):
        self._listing()
        rows = [sale(qty=2, total=82), sale(qty=3, total=123), {**sale(qty=10, total=410), "status": 0}]
        self.assertEqual(self._observe_rows(rows), 1)
        result = self.store.summary()
        self.assertEqual((result["soldQuantity"], result["grossCopper"], result["feeCopper"], result["netProfitCopper"]), (5, 205, 10, 145))
        self.assertEqual(result["unresolvedReviewCount"], 0)
        self.assertEqual(self._observe_rows(list(reversed(rows))), 0)

    def test_identical_sold_rows_retain_multiplicity(self):
        self._listing(quantity=4)
        self._observe_rows([sale(qty=2, total=82), sale(qty=2, total=82)])
        self.assertEqual((self.store.summary()["soldQuantity"], self.store.summary()["grossCopper"]), (4, 164))

    def test_strict_extension_uses_increment_and_cumulative_rounding(self):
        self.store.observe({"receipts": [receipt(qty=3, total=100)]})
        self._listing(quantity=3, price=10)
        one = sale(qty=1, total=10)
        self._observe_rows([one])
        self._observe_rows([one, one])
        self._observe_rows([one, one, one])
        summary = self.store.summary()
        self.assertEqual((summary["soldQuantity"], summary["grossCopper"], summary["feeCopper"], summary["netProfitCopper"]), (3, 30, 2, -72))
        costs = [row["costCopper"] for row in self.store.entries() if row["kind"] == "sale"]
        self.assertEqual(sum(costs), 100)
        self.assertEqual(self._observe_rows([one, one, one]), 0)

    def test_growth_across_restart_is_idempotent(self):
        self._listing()
        first, second = sale(qty=2, total=82), sale(qty=3, total=123)
        self._observe_rows([first])
        other = AccountingStore(self.directory, clock=lambda: self.now[0])
        try:
            self.assertEqual(other.observe({"ownedComplete": True, "owned": [second, first]}), 1)
            self.assertEqual(other.summary()["grossCopper"], 205)
            self.assertEqual(self._observe_rows([first, second]), 0)
        finally:
            other.close()

    def test_decrease_and_reappearance_never_reset_cumulative(self):
        self._listing(quantity=10)
        first, second = sale(qty=2, total=82), sale(qty=3, total=123)
        self._observe_rows([first, second])
        self._observe_rows([first])
        self._observe_rows([first, second, sale(qty=1, total=41)])
        result = self.store.summary()
        self.assertEqual((result["soldQuantity"], result["grossCopper"]), (5, 205))
        self.assertGreater(result["unresolvedReviewCount"], 0)

    def test_missing_partial_sale_blocks_later_increment(self):
        self._listing()
        self._observe_rows([sale(qty=2, total=82)])
        self._observe_rows([])
        self._observe_rows([sale(qty=2, total=82), sale(qty=3, total=123)])
        self.assertEqual(self.store.summary()["grossCopper"], 82)
        self.assertIsNone(self.store.summary()["netProfitCopper"])

    def test_missing_fully_sold_listing_keeps_confirmed_profit(self):
        self._listing()
        self._observe_rows([sale(qty=5, total=205)])
        self._observe_rows([])
        self.assertEqual(self.store.summary()["netProfitCopper"], 145)
        self.assertEqual(self.store.summary()["unresolvedReviewCount"], 0)

    def test_repeated_missing_sales_do_not_rewrite_unchanged_state(self):
        for quantity in (2, 5):
            with self.subTest(quantity=quantity):
                folder = self.directory / str(quantity)
                store = AccountingStore(folder, clock=lambda: self.now[0])
                try:
                    value = {**post(), "qty": 5, "price": 41}
                    prepare(store, value, [{"itemId": 3371, "costCopper": 10}])
                    store.observe({"receipts": [value], "ownedComplete": True,
                                   "owned": [sale(qty=quantity, total=quantity * 41)]})
                    store.observe({"ownedComplete": True, "owned": []})
                    before = store._db.total_changes
                    summary = store.summary()
                    self.assertEqual(store.observe({"ownedComplete": True, "owned": []}), 0)
                    self.assertEqual(store._db.total_changes, before)
                    self.assertEqual(store.summary(), summary)
                finally:
                    store.close()

    def test_unbound_growth_is_review_not_guessed_revenue(self):
        self._observe_rows([sale(qty=2, total=82)])
        self._observe_rows([sale(qty=2, total=82), sale(qty=3, total=123)])
        self.assertEqual(self.store.summary()["grossCopper"], 82)
        self.assertEqual(self.store.summary()["unresolvedReviewCount"], 1)

    def test_growing_replaced_detail_requires_full_listing_total(self):
        self._listing()
        self._observe_rows([sale(qty=2, total=82)])
        self._observe_rows([sale(qty=5, total=205)])
        self.assertEqual(self.store.summary()["grossCopper"], 205)
        self.assertEqual(self.store.summary()["unresolvedReviewCount"], 0)

    def test_growth_exceeding_listing_or_wrong_price_stays_review(self):
        self._listing()
        self._observe_rows([sale(qty=2, total=82)])
        self._observe_rows([sale(qty=2, total=82), sale(qty=4, total=164)])
        self.assertEqual(self.store.summary()["grossCopper"], 82)
        self.assertGreater(self.store.summary()["unresolvedReviewCount"], 0)

    def test_legacy_explicit_repair_appends_and_preserves_unknown_cost_and_logs(self):
        snapshot, old, review, old_export = self._legacy_multiple_rows()
        before = old_export.read_bytes()
        self.assertEqual(self.store.repair_owned(snapshot, evidence_id="live-snapshot", auction_ids=[101]), 1)
        self.assertEqual(self.store.repair_owned(snapshot, evidence_id="live-snapshot", auction_ids=[101]), 0)
        summary = self.store.summary()
        self.assertEqual((summary["soldQuantity"], summary["grossCopper"], summary["feeCopper"]), (5, 205, 10))
        self.assertEqual(summary["unresolvedReviewCount"], 0)
        self.assertIsNone(summary["netProfitCopper"])
        self.assertEqual(old_export.read_bytes(), before)
        self.assertEqual(json.loads(self.store._db.execute("SELECT body FROM entries WHERE event_key='sale:101'").fetchone()[0]), old)
        entries = self.store.entries()
        adjustment = next(row for row in entries if row.get("adjustmentOf"))
        self.assertEqual((adjustment["quantity"], adjustment["grossCopper"], adjustment["feeCopper"]), (3, 123, 6))
        self.assertTrue(next(row for row in entries if row["kind"] == "sale_review")["resolved"])
        self.assertEqual(self.store.observe(snapshot), 0)
        exports = list(self.directory.glob("Logs/*/accounting.v2.jsonl"))
        self.assertEqual(len(exports), 1)
        self.assertEqual(len(exports[0].read_text(encoding="utf-8").splitlines()), 1)

    def test_legacy_repair_rejects_snapshot_without_all_original_parts(self):
        snapshot, *_ = self._legacy_multiple_rows()
        snapshot["owned"] = [sale(qty=5, total=205)]
        with self.assertRaises(AccountingError):
            self.store.repair_owned(snapshot, evidence_id="incomplete-proof", auction_ids=[101])
        self.assertEqual(self.store.summary()["grossCopper"], 82)
        self.assertEqual(self.store.summary()["unresolvedReviewCount"], 1)

    def test_legacy_repair_requires_full_snapshot(self):
        snapshot, *_ = self._legacy_multiple_rows()
        snapshot["ownedComplete"] = False
        with self.assertRaises(AccountingError):
            self.store.repair_owned(snapshot, evidence_id="partial", auction_ids=[101])
        self.assertEqual(self.store.summary()["grossCopper"], 82)

    def test_legacy_without_explicit_repair_never_automatically_increases(self):
        snapshot, old, review, old_export = self._legacy_multiple_rows()
        self.store.observe(snapshot)
        self.assertEqual(self.store.summary()["grossCopper"], 82)

    def test_aggregate_isolates_conflicting_item_identity(self):
        self.assertEqual(self._observe_rows([sale(qty=2, total=82), sale(item=3372, qty=3, total=123)]), 0)
        self.assertEqual(self.store.summary()["saleCount"], 0)

    def test_legacy_repair_export_failure_recovers_without_duplicate_adjustment(self):
        snapshot, old, review, old_export = self._legacy_multiple_rows()
        old_bytes = old_export.read_bytes()
        with patch('wow_auction.storage.accounting.os.replace', side_effect=OSError("simulated repair export failure")):
            with self.assertRaises(OSError):
                self.store.repair_owned(snapshot, evidence_id="retained-snapshot", auction_ids=[101])
        other = AccountingStore(self.directory, clock=lambda: self.now[0] + 10)
        try:
            self.assertEqual(other.repair_owned(snapshot, evidence_id="retained-snapshot", auction_ids=[101]), 0)
            self.assertEqual(other.summary()["grossCopper"], 205)
            self.assertEqual(other.summary()["unresolvedReviewCount"], 0)
            self.assertEqual(old_export.read_bytes(), old_bytes)
            self.assertEqual(len([row for row in other.entries() if row.get("adjustmentOf")]), 1)
        finally:
            other.close()

    def test_legacy_known_cost_repair_uses_frozen_basis(self):
        self._listing()
        snapshot, old, review, old_export = self._legacy_multiple_rows()
        listing = next(row for row in self.store.entries() if row["kind"] == "listing")
        old.update(costCopper=20, costNumerator=10, costDenominator=1, costSource="manual",
                   netProfitCopper=58, listingKey=listing["key"])
        self.store._db.execute("UPDATE entries SET body=? WHERE event_key='sale:101'", (json.dumps(old),))
        self.store.repair_owned(snapshot, evidence_id="known-original-cost", auction_ids=[101])
        self.assertEqual(self.store.summary()["netProfitCopper"], 145)
        self.assertEqual(next(row for row in self.store.entries() if row.get("adjustmentOf"))["costCopper"], 30)

    def test_wrong_unit_price_increment_does_not_enter_revenue(self):
        self._listing()
        self._observe_rows([sale(qty=2, total=82)])
        self._observe_rows([sale(qty=2, total=82), sale(qty=3, total=124)])
        self.assertEqual(self.store.summary()["grossCopper"], 82)
        self.assertEqual(self.store.summary()["unresolvedReviewCount"], 1)

    def test_v1_dirty_export_is_recovered_without_overwriting_old_log(self):
        snapshot, old, review, old_export = self._legacy_multiple_rows()
        old_export.write_text('old retained evidence\n', encoding='utf-8')
        other = AccountingStore(self.directory, clock=lambda: self.now[0])
        try:
            self.assertEqual(old_export.read_text(encoding='utf-8'), 'old retained evidence\n')
            recovered = old_export.with_name('accounting.legacy-recovered.jsonl')
            rows = [json.loads(line) for line in recovered.read_text(encoding='utf-8').splitlines()]
            self.assertEqual({row['key'] for row in rows}, {old['key'], review['key']})
            self.assertEqual(other._db.execute('SELECT COUNT(*) FROM legacy_dirty_days').fetchone()[0], 0)
            self.assertEqual(other._db.execute('SELECT COUNT(*) FROM dirty_days').fetchone()[0], 0)
        finally:
            other.close()

    def test_v1_recovery_failure_keeps_marker_across_schema_upgrade(self):
        snapshot, old, review, old_export = self._legacy_multiple_rows()
        old_bytes = old_export.read_bytes()
        with patch('wow_auction.storage.accounting.os.replace', side_effect=OSError('simulated migration export failure')):
            damaged_export = AccountingStore(self.directory, clock=lambda: self.now[0])
            try:
                self.assertIn("导出暂不可用", damaged_export.warning())
            finally:
                damaged_export.close()
        self.assertEqual(self.store._db.execute('PRAGMA user_version').fetchone()[0], 2)
        self.assertEqual(self.store._db.execute('SELECT COUNT(*) FROM legacy_dirty_days').fetchone()[0], 1)
        other = AccountingStore(self.directory, clock=lambda: self.now[0])
        try:
            recovered = old_export.with_name('accounting.legacy-recovered.jsonl')
            self.assertEqual(len(recovered.read_text(encoding='utf-8').splitlines()), 2)
            self.assertEqual(old_export.read_bytes(), old_bytes)
        finally:
            other.close()

    def test_v1_identical_rows_without_review_refuse_unsupported_repair(self):
        snapshot, old, review, old_export = self._legacy_multiple_rows()
        self.store._db.execute('DELETE FROM entries WHERE event_key=?', (review['key'],))
        snapshot['owned'] = [sale(qty=2, total=82), sale(qty=2, total=82)]
        with self.assertRaisesRegex(AccountingError, '完全相同行'):
            self.store.repair_owned(snapshot, evidence_id='insufficient-legacy-proof', auction_ids=[101])
        self.assertEqual(self.store.summary()['grossCopper'], 82)


if __name__ == "__main__":
    unittest.main()
