"""Explicit recovery reopens derived run views without editing trade evidence."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wow_auction.storage.accounting import AccountingError, AccountingStore
from wow_auction.desktop import Rule
from tests.test_accounting import post, sale


class RecoveryProgressTests(unittest.TestCase):
    def setUp(self):
        base = Path(os.environ.get("WAA_ACCOUNTING_TEST_ROOT", Path(__file__).parents[1] / "测试文件夹" / "recovery-progress"))
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="resume-", dir=base)
        self.addCleanup(self.temp.cleanup)
        self.store = AccountingStore(Path(self.temp.name), clock=lambda: 1796350000.25)
        self.addCleanup(self.store.close)
        self.rules = (Rule(3371),)

    def state(self, *, complete=True, owned=()):
        return {"runId": "run:1", "runStartRequest": "start1", "session": "session",
                "ownedComplete": complete, "owned": list(owned), "receipts": [post(qty=10)],
                "items": [{"id": 3371, "runBought": 2, "owned": 4}]}

    def observe(self, **changes):
        value = self.state(**changes)
        self.store.observe(value, self.rules)
        return self.store.rule_progress(value, self.rules)

    def evidence(self):
        return self.store._db.execute("SELECT * FROM entries ORDER BY id").fetchall()

    def test_reopen_retains_baseline_and_counts_late_sales_once(self):
        baseline = self.observe()
        self.assertEqual(self.observe(owned=[sale()])["items"]["3371"]["sold"], 3)
        self.store.close_run_progress("run:1", trade_pending=True)
        rows = [sale(), sale(qty=2, total=200)]
        frozen = self.observe(owned=rows)
        self.assertTrue(frozen["ended"])
        self.assertEqual(frozen["items"]["3371"]["sold"], 3)
        evidence = self.evidence()
        for _ in range(2):
            self.store.reopen_run_progress("run:1", "start1")
            resumed = self.store.rule_progress(self.state(owned=rows), self.rules)
            self.assertFalse(resumed["ended"])
            self.assertFalse(resumed["tradePending"])
            self.assertIsNone(resumed["tradeEndId"])
            self.assertEqual(resumed["baselineAt"], baseline["baselineAt"])
            self.assertEqual(resumed["tradeStartId"], baseline["tradeStartId"])
            self.assertEqual(resumed["items"]["3371"]["sold"], 5)
            self.assertEqual(self.evidence(), evidence)

    def test_only_matching_cancelled_start_is_reopened_and_later_stop_still_freezes(self):
        self.observe()
        self.store.close_start_progress("start1")
        self.store.close_start_progress("unrelated")
        self.assertTrue(self.observe()["ended"])
        self.store.reopen_run_progress("run:1", "start1")
        self.assertFalse(self.observe()["ended"])
        self.assertIsNotNone(self.store._db.execute("SELECT value FROM metadata WHERE key=?",
                            (self.store._cancelled_start_key("unrelated"),)).fetchone())
        self.store.close_run_progress("run:1")
        self.assertTrue(self.observe(owned=[sale()])["ended"])

    def test_no_baseline_waits_for_a_complete_observation_after_recovery(self):
        self.store.close_run_progress("run:1")
        self.store.reopen_run_progress("run:1", "start1")
        self.assertIsNone(self.observe(complete=False)["baselineAt"])
        complete = self.observe(owned=[sale()])
        self.assertFalse(complete["ended"])
        self.assertEqual(complete["items"]["3371"]["sold"], 0)
        self.assertEqual(self.store.summary()["soldQuantity"], 3)

    def test_reopen_failure_preserves_closed_metadata_and_accounting(self):
        self.observe(owned=[sale()])
        self.store.close_start_progress("start1")
        self.observe()
        before = self.store._db.execute("SELECT key,value FROM metadata ORDER BY key").fetchall()
        evidence = self.evidence()
        with patch.object(self.store, "_save_progress", side_effect=AccountingError("write failed")):
            with self.assertRaises(AccountingError):
                self.store.reopen_run_progress("run:1", "start1")
        self.assertEqual(self.store._db.execute("SELECT key,value FROM metadata ORDER BY key").fetchall(), before)
        self.assertEqual(self.evidence(), evidence)
