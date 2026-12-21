"""Idle persistence performs no writes; receipt batches remain ordered and atomic."""
from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch
import uuid

from tests.test_mailbox_state import captured
from wow_auction.config import Config, load_config, save_config
from wow_auction.storage import atomic_file
from wow_auction.storage.run_ledger import Ledger
from wow_auction.validation import ValidationError
from wow_auction.storage.accounting import AccountingStore
from wow_auction.storage.mailbox_profit import MailProfitStore, MailProfitError
from wow_auction.storage.mailbox_state import MailboxStateStore, MailboxStateError, RETENTION_SECONDS


@unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "task-owned persistence directory required")
class IdleStorageTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(os.environ["WAA_UI_TEST_ROOT"]) / ("idle-store-" + uuid.uuid4().hex)
        self.directory.mkdir()
        self.now = 1_000_000

    def test_atomic_saves_preserve_other_staging_files_and_sync_only_once_on_retry(self):
        for name in ("config.json", "journal.json"):
            path = self.directory / name
            previous = path.with_name(name + ".new")
            previous.write_bytes(b"prior attempt")
            replace = os.replace
            def temporarily_busy(source, target):
                if attempts.call_count == 1:
                    error = PermissionError("sharing violation")
                    error.winerror = 32
                    raise error
                replace(source, target)
            with self.subTest(name=name), patch.object(os, "replace", side_effect=temporarily_busy) as attempts, \
                    patch.object(os, "fsync", wraps=os.fsync) as sync:
                if name == "config.json":
                    save_config(path, Config(budget=500))
                    self.assertEqual(load_config(path).budget, 500)
                else:
                    ledger = Ledger(path)
                    ledger._save({**ledger.state, "spent": 15})
                    self.assertEqual(Ledger(path).state["spent"], 15)
                sync.assert_called_once()
                self.assertEqual(attempts.call_count, 2)
                self.assertEqual(previous.read_bytes(), b"prior attempt")
                self.assertEqual(list(self.directory.glob("waa-*.new")), [])

    def test_atomic_save_leaves_staging_modified_before_first_check(self):
        path = self.directory / "original.json"
        path.write_bytes(b"old")
        version = atomic_file.file_version
        changed = []

        def change_on_close(candidate):
            if candidate != path and not changed:
                candidate.write_bytes(b"other writer")
                changed.append(candidate)
            return version(candidate)

        with patch.object(atomic_file, "file_version", side_effect=change_on_close):
            with self.assertRaises(atomic_file.FileChangedError):
                atomic_file.write_atomic(path, b"new")
        self.assertEqual(path.read_bytes(), b"old")
        self.assertEqual(changed[0].read_bytes(), b"other writer")

    def test_ledger_never_commits_over_changed_file_or_replaced_staging(self):
        for replace_stage in (False, True):
            path = self.directory / f"ledger-{replace_stage}.json"
            ledger = Ledger(path)
            ledger.reset()
            before = path.read_bytes()
            def changed(source, target):
                modified = source if replace_stage else target
                modified.write_bytes(b"other writer")
                error = PermissionError("sharing violation")
                error.winerror = 5
                raise error
            with self.subTest(stage=replace_stage), patch.object(os, "replace", side_effect=changed) as attempted:
                with self.assertRaises(ValidationError):
                    ledger._save({**ledger.state, "spent": 23})
                attempted.assert_called_once()
                self.assertEqual(ledger.state["spent"], 0)
                self.assertEqual(path.read_bytes(), before if replace_stage else b"other writer")
                temporary = attempted.call_args.args[0]
                if replace_stage:
                    self.assertEqual(temporary.read_bytes(), b"other writer")
                else:
                    self.assertFalse(temporary.exists())

    def test_current_accounting_reopen_does_not_change_database_bytes(self):
        store = AccountingStore(self.directory)
        store.close()
        path = self.directory / "accounting.sqlite3"
        before = hashlib.sha256(path.read_bytes()).digest()
        store = AccountingStore(self.directory)
        store.close()
        self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), before)

    def test_existing_schema_still_repairs_missing_index(self):
        store = AccountingStore(self.directory)
        store.close()
        with closing(sqlite3.connect(self.directory / "accounting.sqlite3")) as db, db:
            db.execute("DROP INDEX entries_auction")
        store = AccountingStore(self.directory)
        try:
            self.assertIsNotNone(store._db.execute("SELECT 1 FROM sqlite_master WHERE name='entries_auction'").fetchone())
        finally:
            store.close()

    def test_identical_mailbox_state_skips_replace_but_changed_state_is_durable(self):
        store = MailboxStateStore(self.directory / "state.json", clock=lambda: self.now)
        value = captured(self.now)
        store.save(value)
        before = store.path.stat().st_mtime_ns, store.path.read_bytes()
        with patch("wow_auction.storage.mailbox_state.tempfile.mkstemp", side_effect=AssertionError("unnecessary write")):
            self.assertTrue(store.save(value))
        self.assertEqual((store.path.stat().st_mtime_ns, store.path.read_bytes()), before)
        changed = deepcopy(value)
        changed["progress"][0]["received"] = 21
        self.assertTrue(store.save(changed))
        self.assertEqual(store.load(), changed)

    def test_identical_mailbox_state_still_checks_replacement_and_expiry(self):
        store = MailboxStateStore(self.directory / "state.json", clock=lambda: self.now)
        value = captured(self.now)
        store.save(value)
        with patch.object(store, "_unchanged", side_effect=MailboxStateError("fixture replaced")):
            with self.assertRaises(MailboxStateError):
                store.save(value)
        self.now += RETENTION_SECONDS
        self.assertFalse(store.save(value))
        self.assertFalse(store.path.exists())

    def receipt(self, token="post", status="confirmed", copper=2, session="test-session"):
        return {"session": session, "request": token, "itemId": 3030, "quantity": 20,
                "status": status, "copper": copper, "at": self.now}

    def test_deposit_replay_reads_one_indexed_batch_per_session_without_rewrites(self):
        store = MailProfitStore(self.directory / "profit.sqlite3")
        receipts = [self.receipt(str(i), "unknown", session="s" + str(i % 2)) for i in range(128)]
        store.reconcile_deposits(receipts)
        before = store.path.read_bytes()
        original, statements = store._open, []
        @contextmanager
        def traced(**kwargs):
            with original(**kwargs) as db:
                db.set_trace_callback(statements.append)
                yield db
        with patch.object(store, "_open", traced):
            store.reconcile_deposits(receipts)
        self.assertEqual(len([s for s in statements if s.startswith("SELECT * FROM deposits")]), 2)
        self.assertFalse(any(s.startswith("INSERT INTO deposits") for s in statements))
        self.assertEqual(store.path.read_bytes(), before)
        self.assertEqual(store.summary()["unknownDepositCount"], 128)

    def test_duplicate_batch_receipts_keep_valid_rows_and_quarantine_conflicts(self):
        store = MailProfitStore(self.directory / "profit.sqlite3")
        store.reconcile_deposits([self.receipt(status="unknown"), self.receipt()])
        self.assertEqual(store.summary()["depositCopper"], 2)
        store.reconcile_deposits([self.receipt("other"), self.receipt(status="unknown")])
        self.assertEqual(len(store.summary()["rows"]), 2)
        self.assertEqual(store.summary()["depositCopper"], 4)
        store.reconcile_deposits([self.receipt("new"), self.receipt("new", copper=3)])
        result = store.summary()
        self.assertEqual(len(result["rows"]), 3)
        self.assertEqual(result["depositCopper"], 6)
        self.assertEqual(result["quarantineCount"], 1)
        self.assertIsNone(result["profitCopper"])
        store.reconcile_deposits([self.receipt("new", copper=3)])
        self.assertEqual(store.summary()["quarantineCount"], 1)
        with closing(sqlite3.connect(store.path)) as db:
            self.assertEqual(db.execute("SELECT copper FROM deposits WHERE action_id='new'").fetchone()[0], 2)
            self.assertIn('"copper": 3', db.execute("SELECT source FROM cash_quarantine").fetchone()[0])

    def test_deposit_prefetch_and_reconcile_hold_one_transaction_against_peer_writer(self):
        store = MailProfitStore(self.directory / "profit.sqlite3")
        store.reconcile_deposits([self.receipt()])
        original, outcomes = store._open, []
        with closing(sqlite3.connect(store.path, timeout=0)) as peer:
            @contextmanager
            def with_peer(**kwargs):
                with original(**kwargs) as db:
                    def trace(sql):
                        if sql.startswith("SELECT * FROM deposits"):
                            try:
                                peer.execute("UPDATE deposits SET copper=3")
                                peer.commit()
                            except sqlite3.OperationalError:
                                outcomes.append("locked")
                                peer.rollback()
                            else:
                                outcomes.append("changed")
                    db.set_trace_callback(trace)
                    yield db
            with patch.object(store, "_open", with_peer):
                store.reconcile_deposits([self.receipt()])
        self.assertEqual(outcomes, ["locked"])
        self.assertEqual(store.summary()["depositCopper"], 2)


if __name__ == "__main__":
    unittest.main()
