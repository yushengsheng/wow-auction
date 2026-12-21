"""Read-only view invalidation, using synthetic evidence and in-memory SQLite."""
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import Mock, patch
import uuid

from wow_auction.storage.accounting import AccountingError, AccountingStore
from tests.test_accounting import receipt


class AccountingRevisionTests(unittest.TestCase):
    def setUp(self):
        self.uri = "file:view-revision-" + uuid.uuid4().hex + "?mode=memory&cache=shared"
        self.connection = sqlite3.connect(self.uri, uri=True, isolation_level=None)
        with patch('wow_auction.storage.accounting.sqlite3.connect', return_value=self.connection), patch.object(AccountingStore, "flush_exports"):
            self.store = AccountingStore(Path(__file__).parents[1], clock=lambda: 1796350000.25)
        self.store.flush_exports = Mock()
        self.addCleanup(self.store.close)

    def peer(self):
        connection = sqlite3.connect(self.uri, uri=True, isolation_level=None)
        self.addCleanup(connection.close)
        return connection

    @staticmethod
    def state(run="run:revision"):
        return {"runId": run, "ownedComplete": True, "items": []}

    def test_unchanged_read_is_stable_and_has_constant_read_only_sql(self):
        revision = self.store.view_revision()
        statements = []
        self.connection.set_trace_callback(statements.append)
        for _ in range(100):
            self.assertEqual(self.store.view_revision(), revision)
        self.connection.set_trace_callback(None)
        self.assertEqual(statements, ["PRAGMA data_version", "PRAGMA schema_version"] * 100)

    def test_public_progress_lifecycle_does_not_invalidate(self):
        revision = self.store.view_revision()
        state = self.state()
        self.assertNotIn("error", self.store.rule_progress(state))
        self.assertEqual(self.store.view_revision(), revision)
        self.assertNotIn("error", self.store.close_start_progress("start:revision"))
        self.assertEqual(self.store.view_revision(), revision)
        self.assertNotIn("error", self.store.close_run_progress(state["runId"]))
        self.assertEqual(self.store.view_revision(), revision)
        self.store.reopen_run_progress(state["runId"], "start:revision")
        self.assertEqual(self.store.view_revision(), revision)

    def test_reopening_an_ended_run_without_baseline_does_not_invalidate(self):
        revision = self.store.view_revision()
        self.assertNotIn("error", self.store.close_run_progress("run:no-baseline"))
        self.store.reopen_run_progress("run:no-baseline")
        self.assertEqual(self.store.view_revision(), revision)

    def test_public_receipts_notes_and_quarantine_invalidate(self):
        revision = self.store.view_revision()
        for state in ({"receipts": [receipt()]}, {"receiptEvicted": 3}, {"receipts": [None]}):
            self.store.observe(state)
            current = self.store.view_revision()
            self.assertNotEqual(current, revision)
            revision = current
        self.store.observe({"receipts": [None]})
        self.assertEqual(self.store.view_revision(), revision)

    def test_review_resolution_and_same_connection_in_place_changes_invalidate(self):
        self.store.observe({"receipts": [receipt()]})
        revision = self.store.view_revision()
        self.connection.execute("UPDATE entries SET body='null'")
        current = self.store.view_revision()
        self.assertNotEqual(current, revision)
        self.connection.execute("INSERT INTO review_resolutions VALUES('review:test','sale:test')")
        self.assertNotEqual(self.store.view_revision(), current)

    def test_external_in_place_body_update_and_schema_change_invalidate(self):
        self.store.observe({"receipts": [receipt()]})
        peer = self.peer()
        revision = self.store.view_revision()
        peer.execute("UPDATE entries SET body='null'")
        self.assertNotEqual(self.store.view_revision(), revision)
        revision = self.store.view_revision()
        before = self.connection.total_changes
        self.connection.execute("CREATE INDEX synthetic_revision ON entries(kind)")
        self.assertEqual(self.connection.total_changes, before)
        self.assertNotEqual(self.store.view_revision(), revision)

    def test_progress_trigger_side_effects_are_not_discounted(self):
        self.store.observe({"receipts": [receipt()]})
        self.connection.execute("""CREATE TRIGGER synthetic_progress_change AFTER INSERT ON metadata
            WHEN NEW.key LIKE 'rule-progress:%'
            BEGIN UPDATE entries SET body='null'; END""")
        revision = self.store.view_revision()
        self.assertNotIn("error", self.store.rule_progress(self.state()))
        self.assertNotEqual(self.store.view_revision(), revision)
        self.assertEqual(self.connection.execute("SELECT body FROM entries").fetchone()[0], "null")

    def test_rolled_back_progress_counter_does_not_hide_later_evidence(self):
        revision = self.store.view_revision()
        self.connection.execute("BEGIN IMMEDIATE")
        self.store._save_progress(self.store._progress_key("run:rolled-back"), {})
        self.connection.execute("ROLLBACK")
        self.assertEqual(self.store.view_revision(), revision)
        self.store.observe({"receipts": [receipt()]})
        self.assertNotEqual(self.store.view_revision(), revision)

    def test_unknown_progress_sql_is_conservatively_visible(self):
        revision = self.store.view_revision()
        self.connection.execute("INSERT INTO metadata VALUES('rule-progress:unknown','{}')")
        self.assertNotEqual(self.store.view_revision(), revision)

    def test_invalid_revision_types_and_sql_errors_are_not_returned_as_tokens(self):
        database = Mock(total_changes=self.connection.total_changes)
        database.execute.return_value.fetchone.return_value = ("broken",)
        with patch.object(self.store, "_db", database), self.assertRaises(AccountingError):
            self.store.view_revision()
        database.execute.side_effect = sqlite3.DatabaseError("synthetic query failure")
        with patch.object(self.store, "_db", database), self.assertRaises(sqlite3.DatabaseError):
            self.store.view_revision()

    def test_query_only_and_closed_connection_errors_are_not_hidden(self):
        revision = self.store.view_revision()
        self.connection.execute("PRAGMA query_only=ON")
        self.assertEqual(self.store.view_revision(), revision)
        self.connection.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            self.store.view_revision()


if __name__ == "__main__":
    unittest.main()
