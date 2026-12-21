"""Exact cash/invoice accounting in task-owned databases, never live accounts."""
import copy
from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
import unittest
import uuid

from wow_auction.storage.mailbox_profit import MailProfitError, MailProfitStore, MAX_COPPER


ROOT = os.environ.get("WAA_MAIL_PROFIT_TEST_ROOT") or os.environ.get("WAA_UI_TEST_ROOT")


def item(total=21, status="known"):
    row = {"itemId": 3030, "quantity": 20, "name": "锐锋箭", "costStatus": status}
    if status != "unknown":
        row["costCopper"] = total
    return row


def receipt(token="buy1", *, kind="item", status="confirmed", cost=21, cost_status="known", copper=0):
    result = {"request": token, "session": "test-session", "kind": kind, "status": status,
              "itemId": 3030 if kind == "item" else 0, "quantity": 20 if kind == "item" else 0,
              "copper": copper, "costStatus": cost_status}
    if cost_status != "unknown":
        result["costCopper"] = cost
    return result


@unittest.skipUnless(ROOT, "task-owned storage directory required")
class MailProfitTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(ROOT) / ("mail-profit-" + uuid.uuid4().hex)
        self.directory.mkdir()
        self.now = 2_000_000_000
        self.store = MailProfitStore(self.directory / "profit.sqlite3", clock=lambda: self.now)

    def begin(self, token="buy1", row=None):
        self.store.begin("run", "MAILTAKE")
        self.store.prepare("test-session", token, "run", "item", row or item())

    def test_empty_read_does_not_create_database_or_guess_historical_cost(self):
        self.assertEqual(self.store.summary()["profitCopper"], 0)
        self.assertFalse(self.store.path.exists())

    def test_summary_totals_and_details_share_one_read_snapshot_during_commit(self):
        self.store.record_purchases([{"sourceSession": "test-session", "actionId": "purchase1", "kind": "buy",
            "status": "confirmed", "itemId": 3030, "qty": 20, "total": 21, "at": self.now}])
        self.begin()
        self.store.reconcile([receipt()])
        with closing(sqlite3.connect(self.store.path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            original = self.store._open
            committed = []
            class ConcurrentRead:
                def __init__(self, connection):
                    self.connection = connection
                def execute(self, sql, *args):
                    cursor = self.connection.execute(sql, *args)
                    if "FROM purchases" in sql and not committed:
                        writer.execute("UPDATE purchases SET copper=100 WHERE action_id='purchase1'")
                        writer.commit()
                        committed.append(True)
                    return cursor
            @contextmanager
            def read_with_commit(**kwargs):
                with original(**kwargs) as connection:
                    yield ConcurrentRead(connection)
            self.store._open = read_with_commit
            try:
                data = self.store.summary()
            finally:
                self.store._open = original
            self.assertEqual(committed, [True])
            self.assertEqual(data["costCopper"], 21)
            self.assertEqual(data["rows"][0]["cost_copper"], 21)
            self.assertEqual(self.store.summary()["costCopper"], 100)

    def test_exact_invoice_total_and_actual_received_cash_survive_restart_and_replay(self):
        self.store.record_purchases([{"sourceSession": "test-session", "actionId": "purchase1", "kind": "buy",
            "status": "confirmed", "itemId": 3030, "qty": 20, "total": 21, "at": self.now}])
        self.begin()
        self.store.reconcile([receipt()])
        self.store.begin("sale", "MAILMONEY")
        self.store.prepare("test-session", "gold1", "sale", "money", {"copper": 105})
        gold = receipt("gold1", kind="money", cost=0, cost_status="not_purchase", copper=105)
        self.store.reconcile([gold, receipt()])
        reopened = MailProfitStore(self.store.path)
        reopened.reconcile([gold, receipt()])
        result = reopened.summary()
        self.assertEqual((result["incomeCopper"], result["costCopper"], result["profitCopper"]), (105, 21, 84))
        self.assertEqual(len(result["rows"]), 2)
        self.assertEqual(next(row for row in result["rows"] if row["kind"] == "purchase")["quantity"], 20)

    def test_item_receipts_never_add_cash_cost_or_cash_uncertainty(self):
        self.begin()
        self.assertEqual(self.store.summary()["profitCopper"], 0)
        self.store.reconcile([receipt(status="unknown")])
        result = self.store.summary()
        self.assertEqual((result["unresolvedCount"], result["costCopper"]), (0, 0))
        self.assertEqual(result["profitCopper"], 0)
        self.store.reconcile([receipt()])
        self.assertEqual(self.store.summary()["profitCopper"], 0)

    def test_unknown_purchase_cost_is_explicit(self):
        self.begin(row=item(status="unknown"))
        self.store.reconcile([receipt(cost_status="unknown")])
        result = self.store.summary()
        self.assertEqual(result["profitCopper"], 0)
        self.assertEqual(result["unknownCostCount"], 0)

    def test_returned_or_gift_attachment_has_no_new_purchase_cost(self):
        self.begin(row=item(0, "not_purchase"))
        self.store.reconcile([receipt(cost=0, cost_status="not_purchase")])
        self.assertEqual(self.store.summary()["profitCopper"], 0)

    def test_duplicate_request_cannot_submit_again(self):
        self.begin()
        with self.assertRaises(MailProfitError):
            self.store.prepare("test-session", "buy1", "run", "item", item())
        self.assertEqual(self.store.summary()["unresolvedCount"], 0)

    def test_conflicting_receipt_keeps_original_and_prevents_partial_transaction(self):
        self.begin()
        self.begin("buy2")
        for change in ({"session": "wrong"}, {"quantity": 19}, {"costCopper": 22}, {"kind": "money"}):
            with self.subTest(change=change), self.assertRaises(MailProfitError):
                self.store.reconcile([receipt(), {**receipt("buy2"), **change}])
            with closing(sqlite3.connect(self.store.path)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM actions WHERE status='pending'").fetchone()[0], 2)

    def test_replayed_receipts_share_one_snapshot_and_next_read_detects_changes(self):
        self.begin()
        self.begin("buy2")
        self.store.reconcile([receipt(), receipt("buy2")])
        with closing(sqlite3.connect(self.store.path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")

            def replay():
                yield receipt()
                writer.execute("UPDATE actions SET quantity=19 WHERE token='buy2'")
                writer.commit()
                yield receipt("buy2")

            self.store.reconcile(replay())
            with self.assertRaises(MailProfitError):
                self.store.reconcile([receipt("buy2")])

    def test_rejected_before_submission_does_not_create_phantom_cost(self):
        self.begin()
        self.store.reject("buy1")
        self.assertEqual(self.store.summary()["profitCopper"], 0)
        self.assertEqual(self.store.summary()["rows"], [])

    def test_unrelated_receipts_and_other_session_tokens_do_not_import_old_income(self):
        self.begin()
        self.store.reconcile([receipt("old-token", kind="money", copper=999, cost=0, cost_status="not_purchase")])
        self.assertEqual(self.store.summary()["incomeCopper"], 0)

    def test_detail_page_is_bounded_but_totals_do_not_expire_with_inbox_cache(self):
        self.store.begin("run", "MAILMONEY")
        for index in range(205):
            token = "g" + str(index)
            self.store.prepare("test-session", token, "run", "money", {"copper": 1})
            self.store.reconcile([receipt(token, kind="money", cost=0, cost_status="not_purchase", copper=1)])
        self.now += 73 * 3600
        result = self.store.summary()
        self.assertEqual(result["incomeCopper"], 205)
        expected = sorted((f"g{i}" for i in range(205)), reverse=True)[:200]
        self.assertEqual([row["token"] for row in result["rows"]], expected)

    def test_invalid_or_foreign_database_is_preserved(self):
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("CREATE TABLE unrelated (value TEXT)")
            db.execute("INSERT INTO unrelated VALUES ('keep')")
        before = self.store.path.read_bytes()
        with self.assertRaises(MailProfitError):
            self.store.begin("run", "MAILTAKE")
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_known_cost_requires_an_explicit_amount(self):
        row = item()
        del row["costCopper"]
        self.store.begin("run", "MAILTAKE")
        with self.assertRaises(MailProfitError):
            self.store.prepare("test-session", "buy1", "run", "item", row)

    def test_cumulative_exact_totals_exceed_sqlite_sum_range_without_overflow(self):
        self.store.begin("run", "MAILMONEY")
        self.store.prepare("test-session", "g0", "run", "money", {"copper": MAX_COPPER})
        self.store.reconcile([receipt("g0", kind="money", cost=0, cost_status="not_purchase", copper=MAX_COPPER)])
        with closing(sqlite3.connect(self.store.path)) as db, db:
            row = db.execute("SELECT * FROM actions").fetchone()
            db.executemany("INSERT INTO actions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           [("g" + str(i), *row[1:]) for i in range(1, 1025)])
        result = self.store.summary()
        self.assertEqual(result["incomeCopper"], MAX_COPPER * 1025)
        self.assertEqual(result["profitCopper"], MAX_COPPER * 1025)

    def listing(self):
        return {"session": "test-session", "actionId": "post1", "pending": "sell",
                "intent": {"itemId": 3030, "qty": 20}}

    def deposit(self, status="confirmed", copper=1):
        return {"session": "test-session", "request": "post1", "itemId": 3030,
                "quantity": 20, "status": status, "copper": copper, "at": self.now}

    def test_only_confirmed_deposits_require_valid_amounts_including_zero(self):
        self.store.prepare_listing(self.listing())
        self.assertEqual(self.store.summary()["unknownDepositCount"], 1)
        self.store.reconcile_deposits([self.deposit(copper=0)])
        self.assertEqual(self.store.summary()["profitCopper"], 0)
        for amount in (None, -1, 1.5, "bad", MAX_COPPER + 1):
            with self.subTest(amount=amount):
                with self.store._open() as db, db:
                    db.execute("UPDATE deposits SET copper=?", (amount,))
                with self.assertRaises(MailProfitError):
                    self.store.summary()

    def test_paid_deposit_is_expense_even_after_expiry_or_cancellation(self):
        self.store.prepare_listing(self.listing())
        self.assertIsNone(self.store.summary()["profitCopper"])
        self.store.reconcile_deposits([self.deposit()])
        self.now += 31 * 86400
        self.store.reconcile_deposits([self.deposit()])
        result = self.store.summary()
        self.assertEqual((result["depositCopper"], result["profitCopper"]), (1, -1))
        self.assertEqual(len(result["rows"]), 1)

    def test_deposit_return_is_counted_once_inside_actual_received_money(self):
        self.store.record_purchases([{"sourceSession": "test-session", "actionId": "purchase1", "kind": "buy",
            "status": "confirmed", "itemId": 3030, "qty": 20, "total": 21, "at": self.now}])
        self.begin()
        self.store.reconcile([receipt()])
        self.store.reconcile_deposits([self.deposit()])
        self.store.begin("income", "MAILMONEY")
        self.store.prepare("test-session", "gold", "income", "money", {"copper": 22})
        self.store.reconcile([receipt("gold", kind="money", cost=0, cost_status="not_purchase", copper=22)])
        self.assertEqual(self.store.summary()["profitCopper"], 0)

    def test_definitely_unsubmitted_listing_has_no_deposit_expense(self):
        self.store.prepare_listing(self.listing())
        self.store.reject_listing("test-session", "post1")
        result = self.store.summary()
        self.assertEqual((result["depositCopper"], result["profitCopper"]), (0, 0))

    def test_trade_snapshot_whitelist_preserves_deposits_for_journal_without_mailbox(self):
        import json
        from tests.test_desktop import snapshot
        from wow_auction.desktop import Journal, parse_snapshot
        value = snapshot(mail={"depositReceipts": [self.deposit()]})
        value["telemetry"]["mailDepositVersion"] = 1
        parsed = parse_snapshot(json.dumps(value))
        self.assertEqual(parsed["mail"]["depositReceipts"][0]["copper"], 1)
        journal = Journal(self.directory)
        try:
            journal.snapshot(parsed)
            result = journal.mailbox_profit.summary()
            self.assertEqual(result["depositCopper"], 1)
            self.assertEqual(result["profitCopper"], -1)
        finally:
            journal.close()

    def test_late_not_sent_proof_releases_deposit_but_unknown_does_not(self):
        import json
        from tests.test_desktop import snapshot
        from wow_auction.desktop import Journal, parse_snapshot
        journal = Journal(self.directory)
        try:
            journal.mailbox_profit.prepare_listing(self.listing())
            event = {"pending": {"session": "test-session", "actionId": "post1", "pending": "sell"},
                     "status": "unconfirmed", "record": {"sourceSession": "test-session", "actionId": "post1",
                                                          "kind": "sell", "status": "unconfirmed"}}
            journal.event("action_failed", event)
            self.assertIsNone(journal.mailbox_profit.summary()["profitCopper"])
            event["status"] = event["record"]["status"] = "not_sent"
            journal.event("action_failed", event)
            self.assertEqual(journal.mailbox_profit.summary()["profitCopper"], 0)
            journal.mailbox_profit.prepare_listing({**self.listing(), "actionId": "post2"})
            parsed = parse_snapshot(json.dumps(snapshot(lastResult={"actionId": "post2", "status": "not_sent"})))
            journal.snapshot(parsed)
            self.assertEqual(journal.mailbox_profit.summary()["profitCopper"], 0)
        finally:
            journal.close()

    def test_unsubmitted_accounting_failure_preserves_original_trade_intent(self):
        from unittest.mock import Mock
        from tests.test_desktop import snapshot, MemoryLedger
        from wow_auction.desktop import ProtocolClient
        before = snapshot(running=True, phase="ready", pending="sell", actionId="post1",
                          intent={"itemId": 3030, "qty": 20, "price": 2, "total": 0})
        pending = {key: before[key] for key in ("session", "actionId", "pending", "intent", "spent", "buyCount")}
        ledger = MemoryLedger()
        ledger.state["pending"] = pending
        client = ProtocolClient(Mock(), on_event=Mock(side_effect=OSError("fixture write failed")), ledger=ledger)
        with self.assertRaises(OSError):
            client._discard_unsubmitted(before)
        self.assertEqual(ledger.state["pending"], pending)

    def test_same_definitely_unsent_action_retry_reopens_deposit_pending(self):
        self.store.prepare_listing(self.listing())
        self.store.reject_listing("test-session", "post1")
        self.assertEqual(self.store.summary()["profitCopper"], 0)
        self.store.prepare_listing(self.listing())
        self.assertIsNone(self.store.summary()["profitCopper"])
        self.assertEqual(self.store.summary()["unknownDepositCount"], 1)
        self.store.reconcile_deposits([self.deposit()])
        self.store.prepare_listing(self.listing())
        self.assertEqual(self.store.summary()["profitCopper"], -1)


if __name__ == "__main__":
    unittest.main()
