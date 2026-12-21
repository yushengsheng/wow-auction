"""In-memory accounting isolation and worker recovery; no user data or game."""
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import Mock, mock_open, patch

from wow_auction.storage.accounting import AccountingError, AccountingStore
from wow_auction.desktop import Journal, ProtocolClient
from tests.test_accounting import post, prepare, receipt, sale
from tests.test_desktop import FakeBridge, MemoryLedger, snapshot
from tests.test_hot_update import driver, ready
from tests.journal_fixtures import make_journal
from wow_auction.bridge.winbridge import SnapshotUnavailable


class RecordIsolationTests(unittest.TestCase):
    def setUp(self):
        connection = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        with patch('wow_auction.storage.accounting.sqlite3.connect', return_value=connection), patch.object(AccountingStore, "flush_exports"):
            self.store = AccountingStore(Path(__file__).parents[1], clock=lambda: 1796350000.25)
        self.store.flush_exports = Mock()
        self.addCleanup(self.store.close)

    def quarantined(self):
        return self.store._db.execute("SELECT stage,record_key,source,reason FROM quarantine ORDER BY rowid").fetchall()

    def test_bad_receipt_does_not_undo_or_block_valid_receipts_and_replays(self):
        bad = receipt("bad", total=-1)
        values = [receipt("first"), bad, receipt("last", total=200)]
        self.assertEqual(self.store.observe({"receipts": values}), 2)
        self.assertEqual(self.store.summary()["purchaseCopper"], 300)
        self.assertEqual(json.loads(self.quarantined()[0][2]), bad)
        self.assertEqual(self.store.observe({"receipts": values}), 0)
        self.assertEqual(len(self.quarantined()), 1)
        self.assertEqual(self.store.quote(3371, 1, 100)["costCopper"], 50)

    def test_conflicting_receipt_keeps_original_and_later_new_receipt(self):
        self.store.observe({"receipts": [receipt()]})
        original = self.store._db.execute("SELECT source,body FROM entries").fetchone()
        self.store.observe({"receipts": [receipt(total=999), receipt("next")]})
        self.assertEqual(self.store.summary()["purchaseCopper"], 200)
        self.assertEqual(self.store._db.execute("SELECT source,body FROM entries ORDER BY id LIMIT 1").fetchone(), original)
        self.assertEqual(len(self.quarantined()), 1)

    def test_corrupt_receipt_eviction_metadata_is_preserved_without_blocking(self):
        self.store._db.execute("INSERT INTO metadata VALUES('receiptEvicted','bad')")
        self.assertEqual(self.store.observe({"receipts": [receipt()], "receiptEvicted": 5}), 1)
        self.assertEqual(self.store.observe({"receipts": [receipt("next")], "receiptEvicted": 6}), 1)
        self.assertEqual(self.store._db.execute("SELECT value FROM metadata WHERE key='receiptEvicted'").fetchone()[0], "bad")
        self.assertEqual(self.store.summary()["purchaseCount"], 2)
        self.assertEqual(len(self.quarantined()), 1)

    def test_existing_null_body_is_not_reinserted_and_does_not_block_next_receipt(self):
        self.store.observe({"receipts": [receipt()]})
        self.store._db.execute("UPDATE entries SET body='null'")
        self.assertEqual(self.store.observe({"receipts": [receipt(), receipt("next")]}), 1)
        self.assertEqual(self.store._db.execute("SELECT body FROM entries ORDER BY id LIMIT 1").fetchone()[0], "null")
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM entries").fetchone()[0], 2)
        self.assertEqual(len(self.quarantined()), 1)

    def test_bad_auction_group_does_not_create_missing_or_partial_sale(self):
        self.store.observe({"ownedComplete": True, "owned": [sale()]})
        original = self.store._db.execute("SELECT body FROM sale_state WHERE auction_id=101").fetchone()
        values = [sale(qty=1), sale(item=3372), sale(auction=102, item=3372)]
        self.assertEqual(self.store.observe({"ownedComplete": True, "owned": values}), 1)
        self.assertEqual(self.store.summary()["saleCount"], 2)
        self.assertEqual(self.store.summary()["reviewCount"], 0)
        self.assertEqual(self.store._db.execute("SELECT body FROM sale_state WHERE auction_id=101").fetchone(), original)

    def test_unidentifiable_owned_row_prevents_false_missing_inference(self):
        self.store.observe({"ownedComplete": True, "owned": [sale()]})
        self.store.observe({"ownedComplete": True, "owned": [None, sale(auction=102)]})
        self.assertEqual(self.store.summary()["saleCount"], 2)
        self.assertEqual(self.store.summary()["reviewCount"], 0)

    def test_corrupt_sale_state_is_preserved_without_blocking_other_auctions(self):
        self.store._db.execute("INSERT INTO sale_state VALUES(101,'{broken')")
        self.store.observe({"ownedComplete": True, "owned": [sale(), sale(auction=102)]})
        self.assertEqual(self.store.summary()["saleCount"], 1)
        self.assertEqual(self.store._db.execute("SELECT body FROM sale_state WHERE auction_id=101").fetchone()[0], "{broken")
        self.assertEqual(len(self.quarantined()), 1)

    def test_legacy_sale_nonobject_source_does_not_roll_back_valid_new_evidence(self):
        now, day = self.store._now()
        body = self.store._base("sale:101", "sale", 3371, 1, 101, now, day)
        self.store._db.execute("INSERT INTO entries(event_key,kind,item_id,auction_id,day,source,body) VALUES(?,?,?,?,?,?,?)",
            ("sale:101", "sale", 3371, 101, day, "[]", json.dumps(body)))
        self.assertEqual(self.store.observe({"receipts": [receipt()], "ownedComplete": True,
            "owned": [sale(), sale(auction=102)]}), 2)
        self.assertEqual(self.store._db.execute("SELECT source FROM entries WHERE event_key='sale:101'").fetchone()[0], "[]")
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM entries WHERE event_key='sale:102'").fetchone()[0], 1)
        self.assertEqual(len(self.quarantined()), 1)

    def test_conflicting_prepare_preserves_original_and_uses_unknown_cost(self):
        value = post()
        prepare(self.store, value, [{"itemId": 3371, "costCopper": 7}])
        original = self.store._db.execute("SELECT source,body FROM prepared").fetchone()
        changed = dict(value, qty=2)
        self.assertFalse(prepare(self.store, changed))
        self.store.observe({"receipts": [changed], "ownedComplete": True, "owned": [sale(qty=2, total=200)]})
        self.assertEqual(self.store._db.execute("SELECT source,body FROM prepared").fetchone(), original)
        self.assertEqual(self.store.summary()["listingCount"], 1)
        self.assertEqual(self.store.summary()["soldQuantity"], 2)
        self.assertIsNone(self.store.summary()["netProfitCopper"])
        for row in self.store.entries():
            self.assertIsNone(row["costCopper"])
            self.assertEqual(row["costSource"], "unknown")

    def test_corrupt_frozen_cost_does_not_block_prepare_or_later_listing(self):
        value = post()
        prepare(self.store, value)
        self.store._db.execute("UPDATE prepared SET body='{bad'")
        self.assertFalse(prepare(self.store, value))
        self.store.observe({"receipts": [value]})
        self.assertEqual(self.store.summary()["listingCount"], 1)
        self.assertIsNone(self.store.entries()[0]["costCopper"])
        self.assertEqual(self.store._db.execute("SELECT body FROM prepared").fetchone()[0], "{bad")

    def test_corrupt_purchase_basis_does_not_discard_future_valid_buys(self):
        self.store._db.execute("INSERT INTO purchase_basis VALUES(3371,'bad','123')")
        self.store.observe({"receipts": [receipt(), receipt("next")]})
        self.assertEqual(self.store.summary()["purchaseCopper"], 200)
        self.assertEqual(self.store._db.execute("SELECT quantity,total FROM purchase_basis").fetchone(), ("bad", "123"))
        self.assertEqual(len(self.quarantined()), 1)
        prepare(self.store, post())
        self.store.observe({"receipts": [post()]})
        self.assertIsNone(self.store.entries()[0]["costCopper"])

    def test_blob_in_old_cost_records_is_bounded_preserved_and_deduplicated(self):
        damaged = b"\xff\x00bad" * 1000
        value = post()
        prepare(self.store, value)
        self.store._db.execute("UPDATE prepared SET body=?", (damaged,))
        self.store._db.execute("INSERT INTO purchase_basis VALUES(3371,?,?)", (damaged, b"bad"))
        for _ in range(2):
            prepare(self.store, value)
            self.store.observe({"receipts": [receipt(), receipt("next"), value]})
        self.assertEqual(self.store.summary()["purchaseCount"], 2)
        self.assertEqual(self.store.summary()["listingCount"], 1)
        self.assertEqual(self.store._db.execute("SELECT body FROM prepared").fetchone()[0], damaged)
        self.assertEqual(len(self.quarantined()), 3)
        prepared = next(row for row in self.quarantined() if row[0] == "prepare")
        raw = json.loads(prepared[2])["preparedBody"]
        self.assertTrue(raw["truncated"])
        self.assertEqual(raw["type"], "bytes")
        self.assertEqual(raw["originalBytes"], len(damaged))

    def test_corrupt_listing_cost_still_records_valid_sale_as_unknown(self):
        self.store.observe({"receipts": [post()]})
        self.store._db.execute("UPDATE entries SET body='{bad' WHERE kind='listing'")
        self.store.observe({"ownedComplete": True, "owned": [sale()]})
        body = self.store._db.execute("SELECT body FROM entries WHERE kind='sale'").fetchone()[0]
        self.assertIsNone(json.loads(body)["netProfitCopper"])
        self.assertEqual(len(self.quarantined()), 1)

    def test_listing_missing_identity_does_not_discard_valid_sale(self):
        self.store.observe({"receipts": [post()]})
        body = self.store.entries()[0]
        body.pop("key")
        self.store._db.execute("UPDATE entries SET body=?", (json.dumps(body),))
        self.store.observe({"ownedComplete": True, "owned": [sale()]})
        row = json.loads(self.store._db.execute("SELECT body FROM entries WHERE kind='sale'").fetchone()[0])
        self.assertIsNone(row["costCopper"])
        self.assertEqual(row["quantity"], 3)

    def test_failed_derived_export_keeps_authoritative_entry_and_dirty_marker(self):
        self.store.flush_exports.side_effect = OSError("private path must not appear in warning")
        self.assertEqual(self.store.observe({"receipts": [receipt()]}), 1)
        self.assertEqual(self.store.summary()["purchaseCount"], 1)
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM dirty_days").fetchone()[0], 1)
        self.assertIn("账单导出暂不可用", self.store.warning())
        self.assertNotIn("private", self.store.warning())
        self.store.flush_exports.side_effect = None
        self.store.observe({})
        self.assertEqual(self.store.warning(), "")

    def test_nonobject_dirty_export_warns_after_valid_receipt_commits(self):
        now, day = self.store._now()
        self.store._db.execute("INSERT INTO entries(event_key,kind,item_id,auction_id,day,source,body) VALUES(?,?,?,?,?,?,?)",
            ("bad", "purchase", 3371, 0, day, "{}", "[]"))
        self.store._db.execute("INSERT INTO dirty_days VALUES(?)", (day,))
        self.store.flush_exports = AccountingStore.flush_exports.__get__(self.store)
        with patch('wow_auction.storage.accounting.Path.mkdir'), patch('wow_auction.storage.accounting.Path.open', mock_open()), patch('wow_auction.storage.accounting.os.fsync'), patch('wow_auction.storage.accounting.os.replace'):
            self.assertEqual(self.store.observe({"receipts": [receipt()]}), 1)
        self.assertIn("导出暂不可用", self.store.warning())
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM dirty_days").fetchone()[0], 1)
        self.assertEqual(self.store._db.execute("SELECT body FROM entries WHERE event_key='bad'").fetchone()[0], "[]")

    def test_quarantine_is_bounded_deduplicated_and_large_source_is_labelled(self):
        with patch('wow_auction.storage.accounting.QUARANTINE_LIMIT', 2), patch('wow_auction.storage.accounting.QUARANTINE_BYTES', 1024):
            for index in range(3):
                self.store.observe({"receipts": [{"bad": index, "detail": "x" * 5000}]})
            records = self.quarantined()
            self.assertEqual(len(records), 2)
            self.assertEqual(self.store._db.execute("SELECT value FROM metadata WHERE key='quarantineEvicted'").fetchone()[0], "1")
            self.assertTrue(json.loads(records[-1][2])["truncated"])
            self.assertLessEqual(len(records[-1][2].encode()), 1024)
            self.store.observe({"receipts": [{"bad": 2, "detail": "x" * 5000}]})
            self.assertEqual(len(self.quarantined()), 2)
            self.assertEqual(self.store._db.execute("SELECT value FROM metadata WHERE key='quarantineEvicted'").fetchone()[0], "1")

    def test_entire_database_write_failure_is_not_claimed_as_quarantined(self):
        self.store._db.execute("PRAGMA query_only=ON")
        with self.assertRaises(sqlite3.OperationalError):
            self.store.observe({"receipts": [receipt()]})
        self.assertEqual(self.quarantined(), [])

    def test_corrupt_progress_is_unknown_without_blocking_observation(self):
        current = snapshot(running=True)
        current["ownedComplete"] = True
        self.store._db.execute("INSERT INTO metadata VALUES(?,?)", (self.store._progress_key(current["runId"]), "{bad"))
        self.store.observe({"receipts": [receipt()]})
        result = self.store.rule_progress(current)
        self.assertIn("待核实", result["error"])
        self.assertTrue(all(item["sold"] is None for item in result["items"].values()))

    def test_normal_protocol_entry_sends_action_with_bad_accounting_cost(self):
        value = ready()
        self.store._db.execute("INSERT INTO purchase_basis VALUES(3372,'bad','100')")
        journal = make_journal(self.store)
        bridge = FakeBridge([value, ready(2), lambda b: ready(3, ack=b.commands[-1].split("|")[1]),
                             snapshot(4, running=True, phase="wait", transaction=True)])
        ledger = MemoryLedger()
        client = ProtocolClient(bridge, on_snapshot=journal.snapshot, ledger=ledger,
                                on_prepare=lambda state: self.store.prepare(state))
        client.step()
        self.assertEqual(bridge.actions, 1)
        self.assertEqual(ledger.state["pending"]["actionId"], value["actionId"])
        self.assertEqual(self.store.summary()["saleCount"], 0)


class StorageRecoveryTests(unittest.TestCase):
    def test_busy_storage_retries_three_times_then_stops_with_safe_reason(self):
        run = driver()
        error = sqlite3.OperationalError("private database path")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        for _ in range(3):
            run._failure(error)
            self.assertTrue(run.active and run.recovering)
        run.journal.event.side_effect = ValueError("log also corrupt")
        run._failure(error)
        self.assertTrue(run.stop.is_set() and run.failed.is_set())
        self.assertFalse(run.active)
        self.assertIn("会计账本", run.failure_message)
        self.assertNotIn("private", run.failure_message)

    def test_corrupt_database_and_internal_errors_do_not_wait_forever(self):
        for error in (sqlite3.DatabaseError("private corruption"), AccountingError("bad global envelope"), RuntimeError("bug")):
            with self.subTest(error=type(error).__name__):
                run = driver()
                run._failure(error)
                self.assertTrue(run.failed.is_set() and run.stop.is_set())
                self.assertFalse(run.active or run.recovering)

    def test_storage_budget_only_resets_after_complete_poll_or_job(self):
        run = driver()
        run._storage_failures = 2
        with patch.object(run, "_poll_once", side_effect=sqlite3.OperationalError("later prepare failed")):
            with self.assertRaises(sqlite3.OperationalError):
                run._poll()
        self.assertEqual(run._storage_failures, 2)
        with patch.object(run, "_poll_once"):
            run._poll()
        self.assertEqual(run._storage_failures, 0)
        run._storage_failures = 2
        with patch.object(run, "_job_once", return_value={"ok": True}):
            self.assertEqual(run._job("request", "SCAN", run.config, 0, True), {"ok": True})
        self.assertEqual(run._storage_failures, 0)

    def test_snapshot_recovery_does_not_reset_storage_failure_budget(self):
        run = driver()
        run._storage_failures = 2
        run._recover_state(snapshot(running=True))
        self.assertEqual(run._storage_failures, 2)

    def test_bridge_recovery_remains_unbounded_with_capped_backoff(self):
        run = driver()
        for _ in range(8):
            run._failure(SnapshotUnavailable("temporary read"))
        self.assertTrue(run.active and run.recovering)
        self.assertFalse(run.failed.is_set())

    def test_accounting_warning_does_not_repeat_on_every_snapshot(self):
        run = driver()
        current = snapshot(running=True)
        current["accountingWarning"] = "异常会计证据已隔离，策略继续；相关成本或统计待核实"
        for _ in range(4):
            run._publish_snapshot(dict(current))
        self.assertEqual(run.notify.call_count, 1)


if __name__ == "__main__":
    unittest.main()
