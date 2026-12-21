"""Unified actual cash ledger and durable manual decisions; no game or user DB."""
from contextlib import closing
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import unittest
import uuid
from unittest.mock import Mock, patch

from wow_auction.storage.accounting import AccountingStore, _receipt_key
from wow_auction.storage.abnormal_orders import AbnormalOrders
from wow_auction.storage.mailbox_profit import APPLICATION_ID, MAX_COPPER, MailProfitError, MailProfitStore
from wow_auction.merchant_service import VialClient, VialError
from tests.test_vial_service import receipt as vial_receipt


ROOT = os.environ.get("WAA_CASH_TEST_ROOT") or os.environ.get("WAA_UI_TEST_ROOT")


def purchase(action="buy1", **changes):
    return {"sourceSession": "cash-session", "actionId": action, "kind": "buy", "status": "confirmed",
        "itemId": 3371, "qty": 3, "price": 4, "total": 10, "at": 1796227198, "auctionId": 0, **changes}


@unittest.skipUnless(ROOT, "Task-owned cash directory required")
class CashflowAnnotationsTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(ROOT) / ("cashflow-" + uuid.uuid4().hex)
        self.directory.mkdir()
        self.cash = MailProfitStore(self.directory / "mailbox-profit.sqlite3")
        self.account = AccountingStore(self.directory, actual_only=True)
        self.addCleanup(self.account.close)

    def test_auction_and_merchant_actual_expenses_are_separate_and_idempotent(self):
        records = [purchase(), purchase("vial-bottles", total=11)]
        self.cash.record_purchases(records, verify=True)
        self.cash.record_purchases(records, verify=True)
        data = self.cash.summary()
        self.assertEqual((data["auctionPurchaseCopper"], data["merchantPurchaseCopper"], data["profitCopper"]), (10, 11, -21))
        self.assertEqual(len(data["rows"]), 2)
        self.assertEqual(data["rows"][0]["at"], records[0]["at"])

    def test_bad_single_purchase_is_isolated_and_other_confirmed_cash_is_saved(self):
        self.cash.record_purchases([purchase("bad", total=True), purchase("good", total=12)])
        data = self.cash.summary()
        self.assertEqual(data["costCopper"], 12)
        self.assertEqual(data["quarantineCount"], 1)
        self.assertIsNone(data["profitCopper"])
        with self.assertRaises(MailProfitError):
            self.cash.record_purchases([purchase("good", total=13)], verify=True)
        self.assertEqual(self.cash.summary()["costCopper"], 12)

    def test_replayed_invalid_purchase_cannot_evict_another_record_at_capacity(self):
        invalid = [purchase(str(i), total=True) for i in range(1000)]
        self.cash.record_purchases(invalid)
        with self.cash._open() as db:
            def entries():
                return db.execute("SELECT digest,at FROM cash_quarantine ORDER BY at,rowid").fetchall()

            full = entries()
            self.assertEqual(len(full), 1000)
            self.cash.record_purchases([invalid[-1]])
            self.assertEqual(entries(), full)
            self.cash.record_purchases([purchase("another", total=True)])
            self.assertEqual(entries()[:-1], full[1:])

    def test_cumulative_purchase_totals_use_exact_python_integers(self):
        self.cash.record_purchases([purchase("p" + str(i), total=MAX_COPPER) for i in range(1000)])
        self.cash.record_purchases([purchase("extra" + str(i), total=MAX_COPPER) for i in range(25)])
        self.cash.record_manual(purchase("vial-manual", total=7))
        result = self.cash.summary()
        self.assertEqual(result["auctionPurchaseCopper"], MAX_COPPER * 1025)
        self.assertEqual(result["merchantPurchaseCopper"], 7)
        self.assertEqual(result["costCopper"], MAX_COPPER * 1025 + 7)

    def test_summary_rejects_invalid_purchase_outside_the_detail_page(self):
        self.cash.record_purchases([purchase("old", at=1)] +
                                   [purchase("new" + str(i)) for i in range(200)])
        for copper, source in ((0, "auction"), (1.5, "merchant"), ("bad", "auction"),
                               (MAX_COPPER + 1, "manual_auction"), (1, "other")):
            with self.subTest(copper=copper, source=source):
                with self.cash._open() as db, db:
                    db.execute("UPDATE purchases SET copper=?,source=? WHERE action_id='old'", (copper, source))
                with self.assertRaises(MailProfitError):
                    self.cash.summary()

    def test_historical_account_import_is_incremental_and_preserves_original_receipt_time(self):
        self.account.import_receipts([purchase()], verify=True)
        self.assertEqual(self.cash.import_accounting_purchases(self.directory), 1)
        self.assertEqual(self.cash.import_accounting_purchases(self.directory), 0)
        self.account.import_receipts([purchase("buy2", total=12)], verify=True)
        self.assertEqual(self.cash.import_accounting_purchases(self.directory), 1)
        data = self.cash.summary()
        self.assertEqual((data["costCopper"], len(data["rows"])), (22, 2))
        self.assertEqual({row["at"] for row in data["rows"]}, {purchase()["at"]})

    def test_backfill_rejects_forged_source_that_disagrees_with_authoritative_entry(self):
        self.account.import_receipts([purchase()], verify=True)
        forged = purchase(total=5000)
        self.account._db.execute("UPDATE entries SET source=?", (json.dumps(forged, sort_keys=True, separators=(",", ":")),))
        self.cash.import_accounting_purchases(self.directory)
        self.assertEqual(self.cash.summary()["costCopper"], 0)
        self.assertEqual(self.cash.summary()["quarantineCount"], 1)

    def test_manual_success_is_formal_account_and_cash_with_original_day_and_normal_identity(self):
        store = AbnormalOrders(self.directory / "abnormal.sqlite3")
        record = purchase(status="pending")
        store.ingest([record])
        key = store.pending()[0]["key"]
        store.resolve(key, True)
        self.assertEqual(store.account_resolutions(self.account, self.cash)["accounted"], 1)
        self.assertEqual(store.accounting_pending(), [])
        row = self.account.entries()[0]
        self.assertEqual((row["at"], row["day"], row["evidenceSource"]),
            (record["at"], dt.datetime.fromtimestamp(record["at"]).date().isoformat(), "manual"))
        self.assertEqual(row["key"], _receipt_key(record["sourceSession"], record["actionId"], "buy"))
        self.account.import_receipts([purchase()], verify=True)
        self.cash.record_purchases([purchase()], verify=True)
        self.assertEqual(self.cash.summary()["costCopper"], 10)
        self.assertEqual(len(self.account.entries()), 1)

    def test_manual_identity_accepts_late_normal_receipt_with_newly_known_auction_id(self):
        self.account.record_manual(purchase())
        self.account.import_receipts([purchase(auctionId=101)], verify=True)
        self.assertEqual(len(self.account.entries()), 1)
        self.assertEqual(self.account.warning(), "")

    def test_manual_failure_has_no_expense_and_cleanup_does_not_drop_account_retry(self):
        store = AbnormalOrders(self.directory / "abnormal.sqlite3")
        store.ingest([purchase(status="pending")])
        key = store.pending()[0]["key"]
        store.resolve(key, False)
        store.cleaned(key)
        self.assertEqual(len(store.accounting_pending()), 1)
        store.account_resolutions(self.account, self.cash)
        self.assertEqual(self.cash.summary()["costCopper"], 0)
        self.assertEqual(self.account.entries(), [])

    def test_second_store_write_failure_is_retried_after_restart_without_double_accounting(self):
        store = AbnormalOrders(self.directory / "abnormal.sqlite3")
        store.ingest([purchase(status="pending")])
        key = store.pending()[0]["key"]
        store.resolve(key, True)
        with patch.object(self.cash, "record_manual", side_effect=OSError("fixture cash write failure")):
            self.assertEqual(store.account_resolutions(self.account, self.cash)["pending"], 1)
        self.assertEqual(len(self.account.entries()), 1)
        reopened = AbnormalOrders(store.path)
        self.assertEqual(reopened.account_resolutions(self.account, self.cash)["accounted"], 1)
        self.assertEqual(len(self.account.entries()), 1)
        self.assertEqual(self.cash.summary()["costCopper"], 10)

    def test_bad_manual_decisions_do_not_starve_later_items_in_the_queue(self):
        store = AbnormalOrders(self.directory / "abnormal.sqlite3")
        store.ingest([purchase("bad" + str(i), status="pending", total=0) for i in range(20)]
            + [purchase("valid", status="pending", total=12)])
        for row in store.pending():
            store.resolve(row["key"], True)
        self.assertEqual(store.account_resolutions(self.account, self.cash, limit=20)["pending"], 20)
        self.assertEqual(store.account_resolutions(self.account, self.cash, limit=20)["accounted"], 1)
        self.assertEqual(self.cash.summary()["costCopper"], 12)

    def test_local_manual_queue_read_failure_returns_retry_state_without_interrupting_rules(self):
        store = AbnormalOrders(self.directory / "abnormal.sqlite3")
        with patch.object(store, "_connect", side_effect=sqlite3.OperationalError("fixture locked queue")):
            result = store.account_resolutions(self.account, self.cash)
        self.assertEqual(result["accounted"], 0)
        self.assertEqual(result["pending"], 1)
        self.assertTrue(result["failedKeys"])

    def test_old_resolved_exception_migrates_to_retryable_account_queue_with_full_backup(self):
        path = self.directory / "abnormal.sqlite3"
        record = purchase(status="pending")
        key = AbnormalOrders.key(record)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE abnormal_orders (key TEXT PRIMARY KEY,source_session TEXT NOT NULL,
                action_id TEXT NOT NULL,record TEXT NOT NULL,resolution TEXT,cleanup_pending INTEGER NOT NULL DEFAULT 0,
                UNIQUE(source_session,action_id))""")
            db.execute("INSERT INTO abnormal_orders VALUES (?,?,?,?,?,0)",
                (key, record["sourceSession"], record["actionId"], json.dumps(record), "success"))
        store = AbnormalOrders(path)
        self.assertEqual(len(store.accounting_pending()), 1)
        self.assertEqual(store.account_resolutions(self.account, self.cash)["accounted"], 1)
        self.assertEqual(self.cash.summary()["costCopper"], 10)
        backups = list((self.directory / "备份" / "数据升级").glob("*/abnormal.sqlite3"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT resolution,cleanup_pending FROM abnormal_orders").fetchone(), ("success", 0))

    def test_unknown_deposit_is_not_an_estimate_and_later_real_debit_is_counted_once(self):
        row = {"session": "cash-session", "request": "post1", "itemId": 3371,
            "quantity": 3, "status": "unknown", "copper": 0, "at": purchase()["at"]}
        self.cash.reconcile_deposits([row])
        result = self.cash.summary()
        self.assertEqual((result["depositCopper"], result["unknownDepositCount"], result["profitCopper"]), (0, 1, None))
        self.cash.reconcile_deposits([{**row, "status": "confirmed", "copper": 7, "at": row["at"] + 86400}])
        self.cash.reconcile_deposits([row])
        result = self.cash.summary()
        self.assertEqual((result["depositCopper"], result["unknownDepositCount"], result["profitCopper"]), (7, 0, -7))
        self.assertEqual(result["rows"][0]["at"], row["at"])

    def test_manual_listing_deposit_is_explicit_manual_cash(self):
        row = purchase("post1", kind="sell", total=0, price=20, depositCopper=7)
        self.account.record_manual(row)
        self.cash.record_manual(row)
        self.cash.record_manual(row)
        data = self.cash.summary()
        self.assertEqual(data["depositCopper"], 7)
        self.assertEqual(data["rows"][0]["evidence_source"], "manual")
        self.assertEqual(self.account.entries()[0]["kind"], "listing")

    def test_manual_failed_listing_closes_unknown_even_after_replay_without_erasing_real_debit(self):
        store = AbnormalOrders(self.directory / "abnormal.sqlite3")
        listing = purchase("post1", kind="sell", total=0, price=20, status="pending")
        unknown = {"session": listing["sourceSession"], "request": listing["actionId"],
            "itemId": listing["itemId"], "quantity": listing["qty"], "status": "unknown",
            "copper": 0, "at": listing["at"]}
        self.cash.prepare_listing({"session": "cash-session", "actionId": "post1", "pending": "sell", "intent": listing})
        self.cash.reconcile_deposits([unknown])
        self.assertIsNone(self.cash.summary()["profitCopper"])
        store.ingest([listing])
        store.resolve(store.key(listing), False)
        self.assertEqual(store.account_resolutions(self.account, self.cash)["accounted"], 1)
        reopened = MailProfitStore(self.cash.path)
        reopened.reconcile_deposits([unknown])
        self.assertEqual(reopened.summary()["profitCopper"], 0)
        reopened.reconcile_deposits([{**unknown, "status": "confirmed", "copper": 7}])
        reopened.record_manual(listing, success=False)
        self.assertEqual(reopened.summary()["profitCopper"], -7)

    def test_late_unknown_after_manual_failure_cannot_create_a_new_expense(self):
        self.cash.record_manual(purchase("post1", kind="sell", total=0), success=False)
        self.cash.reconcile_deposits([{"session": "cash-session", "request": "post1", "itemId": 3371,
            "quantity": 3, "status": "unknown", "copper": 0, "at": purchase()["at"]}])
        self.assertEqual(self.cash.summary()["unknownDepositCount"], 0)

    def test_manual_listing_without_deposit_keeps_cost_unknown_until_real_receipt(self):
        store = AbnormalOrders(self.directory / "abnormal.sqlite3")
        listing = purchase("post1", kind="sell", total=0, price=20, status="pending")
        store.ingest([listing])
        store.resolve(store.key(listing), True)
        self.assertEqual(store.account_resolutions(self.account, self.cash)["accounted"], 1)
        self.assertIsNone(self.cash.summary()["profitCopper"])
        self.cash.reconcile_deposits([{"session": "cash-session", "request": "post1", "itemId": 3371,
            "quantity": 3, "status": "confirmed", "copper": 7, "at": listing["at"]}])
        self.assertEqual(self.cash.summary()["profitCopper"], -7)

    def test_first_schema_failure_rolls_back_and_allows_retry(self):
        connect = sqlite3.connect
        def fail_second_table(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_authorizer(lambda op, name, *_: sqlite3.SQLITE_DENY
                if op == sqlite3.SQLITE_CREATE_TABLE and name == "actions" else sqlite3.SQLITE_OK)
            return db
        with patch.object(sqlite3, "connect", side_effect=fail_second_table):
            with self.assertRaises(sqlite3.DatabaseError):
                self.cash.begin("run1", "MAILTAKE")
        with closing(connect(self.cash.path)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])
        self.cash.begin("run1", "MAILTAKE")
        self.assertEqual(self.cash.summary()["profitCopper"], 0)

    def test_actual_account_path_never_freezes_or_calculates_estimated_profit(self):
        value = purchase("sell1", kind="sell", total=0, price=20)
        with patch.object(self.account, "_profit", side_effect=AssertionError("must not calculate estimates")):
            self.assertFalse(self.account.prepare({"pending": "sell"}))
            self.account.import_receipts([purchase(), value], verify=True)
            self.account.observe({"ownedComplete": True, "owned": [{"status": 1, "auctionId": 10,
                "itemId": 3371, "quantity": 1, "totalPrice": 20}]})
            self.account.observe({"ownedComplete": True, "owned": [{"status": 1, "auctionId": 10,
                "itemId": 3371, "quantity": 2, "totalPrice": 40}]})
        self.assertEqual(self.account._db.execute("SELECT COUNT(*) FROM prepared").fetchone()[0], 0)
        listing = next(row for row in self.account.entries() if row["kind"] == "listing")
        self.assertIsNone(listing["netProfitCopper"])
        self.assertEqual(listing["feeSource"], "none")

    def test_cash_listing_sold_in_parts_then_removed_needs_no_frozen_rate(self):
        posting = purchase("sell1", kind="sell", total=0, price=20, auctionId=10)
        sold = {"status": 1, "auctionId": 10, "itemId": 3371, "quantity": 1, "totalPrice": 20}
        self.account.import_receipts([posting], verify=True)
        with patch.object(self.account, "_profit", side_effect=AssertionError("cash only")):
            for rows in ([sold], [sold, sold], [sold] * 3, [], []):
                self.account.observe({"ownedComplete": True, "owned": rows})
        summary = self.account.summary()
        self.assertEqual((summary["soldQuantity"], summary["grossCopper"]), (3, 60))
        self.assertEqual(summary["unresolvedReviewCount"], 0)
        self.assertEqual(self.account.warning(), "")
        self.assertTrue(all(row["feeSource"] == "none" for row in self.account.entries()))

    def test_cash_listing_disappearance_still_reviews_incomplete_or_conflicting_sale(self):
        for auction, qty, total in ((10, 1, 20), (11, 3, 59)):
            posting = purchase(str(auction), kind="sell", total=0, price=20, auctionId=auction)
            sold = {"status": 1, "auctionId": auction, "itemId": 3371, "quantity": qty, "totalPrice": total}
            self.account.observe({"receipts": [posting], "ownedComplete": True, "owned": [sold]})
            self.account.observe({"ownedComplete": True, "owned": []})
        self.assertEqual(self.account.summary()["unresolvedReviewCount"], 2)
        self.assertEqual(self.account._db.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0], 0)

    def test_vial_ack_waits_for_both_account_and_cash_and_can_retry_safely(self):
        bridge = Mock()
        client = VialClient(bridge, accounting=self.account, cashflow=self.cash)
        with patch.object(self.cash, "record_purchases", side_effect=OSError("fixture cash unavailable")):
            with self.assertRaises(VialError):
                client.persist([vial_receipt()])
        bridge.ack_vial_receipt.assert_not_called()
        client.persist([vial_receipt()])
        bridge.ack_vial_receipt.assert_called_once()
        self.assertEqual(self.cash.summary()["merchantPurchaseCopper"], 3)
        self.assertEqual(len(self.account.entries()), 1)

    def test_existing_v2_cash_schema_is_backed_up_before_v3(self):
        self.cash.record_purchases([purchase()])
        with closing(sqlite3.connect(self.cash.path)) as db, db:
            db.execute("DROP TABLE cash_metadata")
            db.execute("DROP TABLE cash_quarantine")
            db.execute("ALTER TABLE deposits DROP COLUMN evidence_source")
            db.execute("PRAGMA user_version=2")
        self.cash.record_purchases([purchase("new")])
        backups = list((self.directory / "备份" / "数据升级").glob("*/mailbox-profit.sqlite3"))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM purchases").fetchone()[0], 1)
            self.assertNotIn("cash_metadata", {row[0] for row in db.execute("SELECT name FROM sqlite_master")})

    def test_cash_migration_failure_rolls_back_without_losing_original_and_keeps_backup(self):
        self.cash.record_purchases([purchase()])
        with closing(sqlite3.connect(self.cash.path)) as db, db:
            db.execute("DROP TABLE purchases")
            db.execute("CREATE TABLE purchases (original TEXT)")
            db.execute("INSERT INTO purchases VALUES ('keep')")
            db.execute("PRAGMA user_version=2")
        with self.assertRaises(sqlite3.Error):
            self.cash.record_purchases([purchase("new")])
        with closing(sqlite3.connect(self.cash.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT * FROM purchases").fetchall(), [("keep",)])
        self.assertEqual(len(list((self.directory / "备份" / "数据升级").glob("*/mailbox-profit.sqlite3"))), 1)

    def test_v1_mail_item_history_is_preserved_but_never_charged_again(self):
        self.cash.begin("items", "MAILTAKE")
        self.cash.prepare("cash-session", "old-item", "items", "item", {"itemId": 3371,
            "name": "材料", "quantity": 3, "costStatus": "known", "costCopper": 10})
        self.cash.reconcile([{"session": "cash-session", "request": "old-item", "kind": "item", "status": "confirmed",
            "itemId": 3371, "quantity": 3, "copper": 0, "costStatus": "known", "costCopper": 10}])
        with closing(sqlite3.connect(self.cash.path)) as db, db:
            db.execute("DROP TABLE purchases")
            db.execute("DROP TABLE cash_metadata")
            db.execute("DROP TABLE cash_quarantine")
            db.execute("ALTER TABLE deposits DROP COLUMN evidence_source")
            db.execute("PRAGMA user_version=1")
        self.cash.record_purchases([purchase()])
        self.assertEqual(self.cash.summary()["costCopper"], 10)
        with closing(sqlite3.connect(self.cash.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM actions").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
        backups = list((self.directory / "备份" / "数据升级").glob("*/mailbox-profit.sqlite3"))
        with closing(sqlite3.connect(backups[0])) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT cost_copper FROM actions").fetchone()[0], 10)


if __name__ == "__main__":
    unittest.main()
