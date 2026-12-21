"""Accounting observation reuse with real in-memory SQLite and synthetic evidence."""
import copy
from enum import IntEnum
from pathlib import Path
import sqlite3
import tracemalloc
import unittest
from unittest.mock import Mock, mock_open, patch
import uuid

from wow_auction.storage.accounting import AccountingError, AccountingStore
from tests.test_accounting import post, prepare, receipt, sale


class CommitMutationConnection(sqlite3.Connection):
    after_commit = None

    def execute(self, sql, *args, **kwargs):
        result = super().execute(sql, *args, **kwargs)
        if sql == "COMMIT" and self.after_commit is not None:
            callback, self.after_commit = self.after_commit, None
            callback()
        return result


class ObserveCacheTests(unittest.TestCase):
    def setUp(self):
        self.uri = "file:observe-cache-" + uuid.uuid4().hex + "?mode=memory&cache=shared"
        self.connection = sqlite3.connect(self.uri, uri=True, timeout=0, isolation_level=None,
                                          factory=CommitMutationConnection)
        self.now = 1796350000.25
        with patch('wow_auction.storage.accounting.sqlite3.connect', return_value=self.connection), patch.object(AccountingStore, "flush_exports"):
            self.store = AccountingStore(Path(__file__).parents[1], clock=lambda: self.now)
        self.store.flush_exports = Mock()
        self.addCleanup(self.store.close)

    def peer(self):
        connection = sqlite3.connect(self.uri, uri=True, timeout=0, isolation_level=None)
        self.addCleanup(connection.close)
        return connection

    def warm(self, value=None, rules=()):
        value = value if value is not None else {"receipts": [receipt()]}
        self.store.observe(value, rules)
        self.assertEqual(self.store.observe(copy.deepcopy(value), rules), 0)
        return value

    def test_repeated_receipts_keep_transaction_and_exports_without_record_replay(self):
        value = self.warm()
        statements = []
        self.connection.set_trace_callback(statements.append)
        with patch.object(self.store, "_record_receipt", wraps=self.store._record_receipt) as record:
            before = self.store.flush_exports.call_count
            self.assertEqual(self.store.observe(copy.deepcopy(value)), 0)
            record.assert_not_called()
            self.assertEqual(self.store.flush_exports.call_count, before + 1)
        self.assertIn("BEGIN IMMEDIATE", statements)
        self.assertIn("PRAGMA data_version", statements)
        self.assertIn("COMMIT", statements)
        self.assertFalse(any(sql.startswith("SAVEPOINT") for sql in statements))
        self.assertEqual(self.store.summary()["purchaseCount"], 1)

    def test_zero_records_are_reused_without_suppressing_later_receipt(self):
        self.warm({})
        self.assertEqual(self.store.observe({"receipts": [receipt()]}), 1)
        self.assertEqual(self.store.summary()["purchaseCopper"], 100)

    def test_active_listing_changes_reuse_observation_but_sale_and_damage_are_seen(self):
        active = sale(status=0)
        value = self.warm({"ownedComplete": True, "owned": [active], "receipts": [post()]})
        active["quantity"] += 1
        with patch.object(self.store, "_record_receipt", wraps=self.store._record_receipt) as replay:
            self.store.observe(value)
            replay.assert_not_called()
            value["owned"].append(sale())
            self.store.observe(value)
            replay.assert_called_once()
        self.assertEqual(self.store.summary()["grossCopper"], 300)
        value["owned"] = [None]
        self.store.observe(value)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0], 1)
        self.assertEqual(self.store.summary()["unresolvedReviewCount"], 0)

    def test_mutating_same_input_object_cannot_reuse_the_previous_result(self):
        value = self.warm()
        value["receipts"].append(receipt("next", total=200))
        self.assertEqual(self.store.observe(value), 1)
        self.assertEqual(self.store.summary()["purchaseCopper"], 300)

    def test_receipt_order_and_rules_changes_run_record_validation_again(self):
        value = self.warm({"receipts": [receipt("first"), receipt("second")]})
        with patch.object(self.store, "_record_receipt", wraps=self.store._record_receipt) as record:
            self.store.observe({"receipts": list(reversed(value["receipts"]))})
            self.assertEqual(record.call_count, 2)
            record.reset_mock()
            self.store.observe(value, [{"itemId": 3371, "costCopper": 10}])
            self.assertEqual(record.call_count, 2)
        with self.assertRaises(AccountingError):
            self.store.observe(value, [{"itemId": 3371, "costCopper": -1}])

    def test_receipt_eviction_count_remains_persistent(self):
        value = self.warm()
        self.store.observe({**value, "receiptEvicted": 12})
        self.assertEqual(self.connection.execute("SELECT value FROM metadata WHERE key='receiptEvicted'").fetchone()[0], "12")
        self.assertEqual(self.store.summary()["purchaseCount"], 1)

    def test_current_clock_and_input_validation_still_run_on_identical_evidence(self):
        value = self.warm()
        self.now = float("nan")
        with self.assertRaises(AccountingError):
            self.store.observe(value)
        self.assertIsNone(self.store._observation_cache)
        for invalid in (None, {"receipts": ()}, {"owned": ()}, {"receiptEvicted": True}):
            with self.subTest(invalid=invalid), self.assertRaises(AccountingError):
                self.store.observe(invalid)

    def test_same_connection_corruption_is_detected_and_preserved(self):
        value = self.warm()
        self.connection.execute("UPDATE entries SET body='null'")
        self.assertEqual(self.store.observe(value), 0)
        self.assertEqual(self.connection.execute("SELECT body FROM entries").fetchone()[0], "null")
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0], 1)
        self.assertEqual(self.store.observe({"receipts": [receipt(), receipt("next")]}), 1)

    def test_same_connection_schema_change_cannot_hide_database_failure(self):
        value = self.warm()
        before = self.connection.total_changes
        self.connection.execute("DROP TABLE entries")
        self.assertEqual(self.connection.total_changes, before)
        with self.assertRaises(sqlite3.OperationalError):
            self.store.observe(value)
        self.assertIsNone(self.store._observation_cache)

    def test_int_subclasses_never_bypass_strict_receipt_validation(self):
        class Quantity(IntEnum):
            THREE = 3

        class DerivedInt(int):
            pass

        value = self.warm()
        for quantity in (Quantity.THREE, DerivedInt(3)):
            with self.subTest(quantity_type=type(quantity).__name__):
                self.assertEqual(self.store.observe({"receipts": [receipt(qty=quantity)]}), 0)
                self.assertIsNone(self.store._observation_cache)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0], 1)
        self.assertEqual(self.store.summary()["purchaseQuantity"], 3)

    def test_non_native_containers_scalars_and_keys_disable_fingerprinting(self):
        class DerivedList(list):
            pass

        class DerivedDict(dict):
            pass

        class DerivedString(str):
            pass

        class DerivedFloat(float):
            pass

        variants = (DerivedList(), DerivedDict(), DerivedString("text"), DerivedFloat(1),
                    {1: "ignored"}, {DerivedString("key"): "ignored"})
        for extra in variants:
            with self.subTest(extra_type=type(extra).__name__), patch('wow_auction.storage.accounting._dump') as dump:
                self.assertIsNone(self.store._observation_fingerprint([receipt(extra=extra)], [], {}, {}, 0))
                dump.assert_not_called()

    def test_fingerprint_budgets_reject_oversized_deep_and_cyclic_values_before_encoding(self):
        deep = 0
        for _ in range(1000):
            deep = [deep]
        cyclic = []
        cyclic.append(cyclic)
        for label, extra in (("large-string", "x" * (8 * 1024 * 1024)),
                             ("wide-list", [0] * 100_000), ("large-int", 1 << 3_000_000),
                             ("deep-list", deep), ("cycle", cyclic)):
            with self.subTest(label=label), patch('wow_auction.storage.accounting._dump') as dump, patch('wow_auction.storage.accounting.iter', wraps=iter, create=True) as iterate:
                tracemalloc.start()
                try:
                    self.assertIsNone(self.store._observation_fingerprint([receipt(extra=extra)], [], {}, {}, 0))
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                dump.assert_not_called()
                self.assertLessEqual(iterate.call_count, 32)
                self.assertLess(peak, 64 * 1024)

    def test_large_ignored_extra_keeps_original_record_path_with_bounded_memory(self):
        value = self.warm()
        value = {"receipts": [receipt(extra="x" * (8 * 1024 * 1024))]}
        with patch.object(self.store, "_record_receipt", wraps=self.store._record_receipt) as record:
            tracemalloc.start()
            try:
                self.assertEqual(self.store.observe(value), 0)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            record.assert_called_once()
            self.assertLess(peak, 128 * 1024)
        self.assertEqual(self.store.summary()["purchaseCount"], 1)
        self.assertIsNone(self.store._observation_cache)

    def test_large_rule_map_disables_cache_before_sorting_without_limiting_business_rules(self):
        rules = {item_id: {"itemId": item_id, "costCopper": None, "feeBps": 500}
                 for item_id in range(1, 100_001)}
        with patch('wow_auction.storage.accounting._dump') as dump, patch('wow_auction.storage.accounting.sorted', wraps=sorted, create=True) as sort:
            tracemalloc.start()
            try:
                self.assertIsNone(self.store._observation_fingerprint([], [], {}, rules, 0))
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            dump.assert_not_called()
            sort.assert_not_called()
            self.assertLess(peak, 64 * 1024)
        self.assertEqual(self.store.observe({}, rules), 0)
        self.assertIsNone(self.store._observation_cache)

    def test_external_update_with_unchanged_entry_id_invalidates_observation(self):
        value = self.warm()
        peer = self.peer()
        before = self.connection.total_changes
        peer.execute("UPDATE entries SET body='null'")
        self.assertEqual(self.connection.total_changes, before)
        self.assertEqual(self.store.observe(value), 0)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0], 1)

    def test_new_store_has_a_cold_cache_and_preserves_receipt_idempotence(self):
        value = self.warm()
        connection = self.peer()
        with patch('wow_auction.storage.accounting.sqlite3.connect', return_value=connection), patch.object(AccountingStore, "flush_exports"):
            other = AccountingStore(Path(__file__).parents[1], clock=lambda: self.now)
        other.flush_exports = Mock()
        self.assertIsNone(other._observation_cache)
        with patch.object(other, "_record_receipt", wraps=other._record_receipt) as record:
            self.assertEqual(other.observe(value), 0)
            record.assert_called_once()
        self.assertEqual(self.store.observe(value), 0)
        self.assertEqual(self.store.summary()["purchaseCount"], 1)

    def test_external_commit_between_observation_commit_and_export_is_not_absorbed(self):
        value = self.warm()
        peer = self.peer()
        self.connection.after_commit = lambda: peer.execute("UPDATE entries SET body='null'")
        self.assertEqual(self.store.observe(value), 0)
        self.assertEqual(self.store.observe(value), 0)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0], 1)

    def test_busy_database_does_not_reuse_a_previously_cached_result(self):
        value = self.warm()
        peer = self.peer()
        peer.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(sqlite3.OperationalError):
                self.store.observe(value)
            self.assertIsNone(self.store._observation_cache)
        finally:
            peer.execute("ROLLBACK")
        self.assertEqual(self.store.observe(value), 0)

    def test_record_failure_rolls_back_whole_observation_and_drops_cache(self):
        value = self.warm()
        value = {"receipts": [receipt("new"), receipt("broken")]}
        original = self.store._record_receipt

        def fail_later(row, *args):
            if row["actionId"] == "broken":
                raise sqlite3.OperationalError("synthetic database failure")
            return original(row, *args)

        with patch.object(self.store, "_record_receipt", side_effect=fail_later), self.assertRaises(sqlite3.OperationalError):
            self.store.observe(value)
        self.assertIsNone(self.store._observation_cache)
        self.assertEqual(self.store.summary()["purchaseCount"], 1)
        self.assertEqual(self.store.observe(value), 2)

    def test_quarantined_evidence_is_rechecked_even_after_deduplication(self):
        value = {"receipts": [receipt("bad", total=-1), receipt("good")]}
        self.assertEqual(self.store.observe(value), 1)
        for _ in range(2):
            with patch.object(self.store, "_record_receipt", wraps=self.store._record_receipt) as record:
                self.assertEqual(self.store.observe(value), 0)
                self.assertEqual(record.call_count, 2)
            self.assertIsNone(self.store._observation_cache)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0], 1)

    def test_unencodable_ignored_fields_retain_the_existing_record_path(self):
        cyclic = []
        cyclic.append(cyclic)
        for extra in (b"ignored", cyclic, float("nan"), "\ud800"):
            with self.subTest(extra_type=type(extra).__name__):
                value = {"receipts": [receipt("optional", extra=extra)]}
                self.store.observe(value)
                with patch.object(self.store, "_record_receipt", wraps=self.store._record_receipt) as record:
                    self.assertEqual(self.store.observe(value), 0)
                    record.assert_called_once()
        self.assertEqual(self.store.summary()["purchaseCount"], 1)

    def test_partial_owned_snapshot_cannot_suppress_first_complete_missing_evidence(self):
        listing = {**post(), "qty": 5, "price": 41}
        prepare(self.store, listing, [{"itemId": 3371, "costCopper": 10}])
        partial = sale(qty=2, total=82)
        self.store.observe({"receipts": [listing], "ownedComplete": True, "owned": [partial]})
        self.warm({"ownedComplete": False, "owned": []})
        self.store.observe({"ownedComplete": True, "owned": []})
        self.store.observe({"ownedComplete": True, "owned": [partial, sale(qty=3, total=123)]})
        self.assertEqual(self.store.summary()["grossCopper"], 82)
        self.assertGreater(self.store.summary()["unresolvedReviewCount"], 0)

    def test_fully_sold_missing_state_is_reused_without_changing_confirmed_profit(self):
        listing = {**post(), "qty": 5, "price": 41}
        prepare(self.store, listing, [{"itemId": 3371, "costCopper": 10}])
        self.store.observe({"receipts": [listing], "ownedComplete": True, "owned": [sale(qty=5, total=205)]})
        value = self.warm({"ownedComplete": True, "owned": []})
        with patch.object(self.store, "_matching_listing", wraps=self.store._matching_listing) as match:
            self.store.observe(value)
            match.assert_not_called()
        self.assertEqual(self.store.summary()["netProfitCopper"], 145)
        self.assertEqual(self.store.summary()["unresolvedReviewCount"], 0)

    def test_same_connection_new_corrupt_sale_state_invalidates_empty_snapshot(self):
        value = self.warm({"ownedComplete": True, "owned": []})
        self.connection.execute("INSERT INTO sale_state VALUES(101,'{broken')")
        self.store.observe(value)
        self.assertEqual(self.connection.execute("SELECT body FROM sale_state").fetchone()[0], "{broken")
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0], 1)

    def test_late_listing_is_observed_after_an_identical_owned_snapshot(self):
        value = self.warm({"ownedComplete": True, "owned": [sale(qty=2, total=82)]})
        self.store.observe({**value, "receipts": [{**post(), "qty": 5, "price": 41}]})
        self.assertEqual(self.store.summary()["listingCount"], 1)
        self.assertEqual(self.store.summary()["grossCopper"], 82)
        self.assertEqual(self.store.summary()["unknownCostSales"], 1)

    def test_export_failure_retries_dirty_marker_and_recovers_without_duplicates(self):
        del self.store.flush_exports
        value = {"receipts": [receipt()]}
        with patch("pathlib.Path.mkdir"), patch("pathlib.Path.open", mock_open()), patch('wow_auction.storage.accounting.os.fsync'), patch('wow_auction.storage.accounting.os.replace', side_effect=OSError("synthetic export failure")) as replace:
            self.assertEqual(self.store.observe(value), 1)
            self.assertEqual(self.store.observe(value), 0)
            self.assertEqual(replace.call_count, 2)
        self.assertIsNone(self.store._observation_cache)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM dirty_days").fetchone()[0], 1)
        with patch("pathlib.Path.mkdir"), patch("pathlib.Path.open", mock_open()), patch('wow_auction.storage.accounting.os.fsync'), patch('wow_auction.storage.accounting.os.replace'):
            self.assertEqual(self.store.observe(value), 0)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM dirty_days").fetchone()[0], 0)
        self.assertEqual(self.store.warning(), "")
        self.assertEqual(self.store.summary()["purchaseCount"], 1)

    def test_database_export_failure_surfaces_and_drops_observation_cache(self):
        value = self.warm()
        self.store.flush_exports.side_effect = sqlite3.OperationalError("synthetic export lock")
        with self.assertRaises(sqlite3.OperationalError):
            self.store.observe(value)
        self.assertIsNone(self.store._observation_cache)
        self.store.flush_exports.side_effect = None
        self.assertEqual(self.store.observe(value), 0)
        self.assertEqual(self.store.summary()["purchaseCount"], 1)


if __name__ == "__main__":
    unittest.main()
