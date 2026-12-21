"""Stable mailbox statistics, confirmed deltas and restart/expiry boundaries."""
import json
import os
from pathlib import Path
import tkinter as tk
import unittest
from unittest.mock import patch
import uuid

from tests.test_mailbox_ui import FakeDriver, snapshot
from wow_auction.storage.mailbox_state import MailboxStateError, RETENTION_SECONDS
from wow_auction.ui.mailbox_ui import MailboxPage


@unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "Isolated UI directory required")
class MailboxRetentionUITests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(os.environ["WAA_UI_TEST_ROOT"]) / ("mail-retained-" + uuid.uuid4().hex)
        self.directory.mkdir()
        self.now = 2_000_000_000.0
        self.root = tk.Tk()
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda kind, value, trace: self.errors.append(str(value))
        self.driver = FakeDriver()
        self.page = MailboxPage(self.root, self.driver, self.directory)
        self.page._clock = lambda: self.now

    def tearDown(self):
        self.page.close()
        self.root.update_idletasks()
        self.root.destroy()
        self.assertEqual(self.errors, [])

    def rule(self, item_id=3371, quantity=10):
        self.page.item_id.set(str(item_id))
        self.page.quantity.set(str(quantity))
        self.page._save_rule()

    def result(self, data, *, ok=True):
        request, operation = self.page._pending
        self.page.handle_result({"request": request, "operation": operation, "ok": ok,
                                 "snapshot": data, "error": "fixture error" if not ok else ""})
        self.root.update_idletasks()

    def capture(self, quantity=10, item_id=3371):
        self.page._scan()
        self.result(snapshot(self.page._pending[0], quantity=quantity, available=quantity, cod=0, item_id=item_id))

    def update(self, received, quantity, *, status="running", item_id=3371):
        value = snapshot(self.page._pending[0], status=status, received=received,
                         quantity=quantity, available=quantity, cod=0, item_id=item_id)
        self.page.on_notice(value)
        return value

    def reopen(self):
        self.page.close()
        self.page.destroy()
        with patch("wow_auction.ui.mailbox_ui.time.time", side_effect=lambda: self.now):
            self.page = MailboxPage(self.root, self.driver, self.directory)
        self.page._clock = lambda: self.now

    def test_waiting_failed_and_incomplete_rescan_keep_previous_values(self):
        self.capture()
        before = self.page.mail_table.item("3371", "values")
        self.page._scan()
        self.page.on_notice(snapshot(self.page._pending[0], quantity=3, available=3, cod=0))
        self.assertEqual(self.page.mail_table.item("3371", "values"), before)
        broken = snapshot(self.page._pending[0], quantity=3, available=3, cod=0)
        del broken["items"][0]["name"]
        broken.pop("message")
        self.result(broken)
        self.assertEqual(self.page.mail_table.item("3371", "values"), before)
        self.assertIn("尚不完整", self.page.status.get())
        self.page._scan()
        self.result(snapshot(self.page._pending[0], quantity=1, available=1, cod=0), ok=False)
        self.assertEqual(self.page.mail_table.item("3371", "values"), before)

    def test_receipts_update_right_detail_without_changing_statistics_or_double_counting(self):
        self.rule()
        self.capture()
        self.page._run()
        self.update(2, 8)
        final = self.update(5, 5, status="done")
        self.result(final)
        self.assertEqual(self.page.mail_table.set("3371", "quantity"), "10")
        self.assertEqual(self.page.mail_table.set("3371", "available"), "10")
        self.assertEqual(self.page.mail_table.set("3371", "taken"), "5")
        self.assertEqual(self.page.rule_table.set("3371", "received"), "5")

    def test_additional_manual_runs_accumulate_until_successful_manual_statistics(self):
        self.rule()
        self.capture()
        self.page._run()
        self.result(self.update(2, 8, status="done"))
        self.page._run()
        self.update(0, 8)
        self.assertEqual(self.page.mail_table.set("3371", "taken"), "2")
        self.result(self.update(3, 5, status="done"))
        self.assertEqual(self.page.mail_table.set("3371", "taken"), "5")
        self.assertEqual(self.page.rule_table.set("3371", "received"), "3")
        self.now += 10
        self.capture(quantity=5)
        self.assertEqual(self.page.mail_table.set("3371", "quantity"), "5")
        self.assertEqual(self.page.mail_table.set("3371", "taken"), "0")

    def test_full_empty_statistics_can_replace_previous_nonempty_data(self):
        self.capture()
        self.page._scan()
        value = snapshot(self.page._pending[0])
        value.update(items=[], loaded=0, total=0)
        self.result(value)
        self.assertEqual(self.page.mail_table.get_children(), ())
        self.assertIn("0 / 0", self.page.summary.get())

    def test_partial_rescan_does_not_replace_previous_complete_statistics(self):
        self.capture()
        self.page._scan()
        value = snapshot(self.page._pending[0], quantity=2, available=2, cod=0)
        value.update(complete=False, loaded=2, total=8)
        self.result(value)
        self.assertEqual(self.page.mail_table.set("3371", "quantity"), "10")
        self.assertIn("3 / 3", self.page.summary.get())
        self.assertIn("尚未完整加载", self.page.status.get())

    def test_taken_item_absent_from_statistics_shows_no_invented_original_quantity(self):
        self.rule(item_id=2770)
        self.capture()
        self.page._run()
        self.result(self.update(2, 0, status="done", item_id=2770))
        self.assertEqual(self.page.mail_table.set("3371", "quantity"), "10")
        self.assertEqual(self.page.mail_table.set("2770", "quantity"), "—")
        self.assertEqual(self.page.mail_table.set("2770", "taken"), "2")

    def test_restart_restores_statistics_and_taken_details_without_querying_game(self):
        self.rule()
        self.capture()
        self.page._run()
        self.result(self.update(4, 6, status="done"))
        self.driver.submit_mailbox.reset_mock()
        self.reopen()
        self.driver.submit_mailbox.assert_not_called()
        self.assertEqual(self.page.mail_table.set("3371", "quantity"), "10")
        self.assertEqual(self.page.mail_table.set("3371", "taken"), "4")
        self.assertEqual(self.page.rule_table.set("3371", "received"), "4")
        self.assertIn("本次已取 4 个", self.page.summary.get())
        self.assertIn("已恢复", self.page.status.get())

    def test_take_progress_does_not_renew_expiry_and_idle_refresh_removes_expired_cache(self):
        self.rule()
        self.capture()
        captured = self.page._captured_at
        self.now += RETENTION_SECONDS - 1
        self.page._run()
        self.result(self.update(1, 9, status="done"))
        self.assertEqual(self.page._captured_at, captured)
        self.assertEqual(json.loads((self.directory / "mailbox-state.json").read_text("utf-8"))["capturedAt"], captured)
        self.now += 1
        self.page.refresh_status()
        self.assertFalse((self.directory / "mailbox-state.json").exists())
        self.assertEqual(self.page.mail_table.get_children(), ())
        self.assertIn("超过 72 小时", self.page.summary.get())
        self.assertTrue(self.page.rule_table.exists("3371"))

    def test_expired_cache_is_not_restored_on_restart(self):
        self.capture()
        self.now += RETENTION_SECONDS
        self.reopen()
        self.assertEqual(self.page.mail_table.get_children(), ())
        self.assertFalse((self.directory / "mailbox-state.json").exists())

    def test_inflight_take_cannot_recreate_expired_statistics_or_extend_ttl(self):
        self.rule()
        self.capture()
        self.page._run()
        self.update(2, 8)
        self.now += RETENTION_SECONDS
        self.page.refresh_status()
        self.assertFalse((self.directory / "mailbox-state.json").exists())
        self.update(3, 7)
        self.result(self.update(4, 6, status="done"))
        self.assertIsNone(self.page._captured_at)
        self.assertIsNone(self.page._statistics)
        self.assertFalse((self.directory / "mailbox-state.json").exists())
        self.assertEqual(self.page.mail_table.set("3371", "quantity"), "—")
        self.assertEqual(self.page.mail_table.set("3371", "taken"), "4")
        self.assertIn("本次已取 4 个", self.page.summary.get())
        self.capture(quantity=6)
        self.assertEqual(self.page._captured_at, self.now)
        self.assertEqual(self.page.mail_table.set("3371", "taken"), "0")

    def test_next_run_after_expiry_replaces_old_details_only_when_new_progress_is_ready(self):
        self.rule()
        self.rule(item_id=2770)
        self.capture()
        self.page._run()
        self.update(4, 6)
        self.now += RETENTION_SECONDS
        self.page.refresh_status()
        self.result(self.update(4, 6, status="done"))
        self.page._run()
        self.assertEqual(self.page.mail_table.set("3371", "taken"), "4")
        self.update(0, 10, item_id=2770)
        self.assertEqual(self.page.mail_table.get_children(), ())
        self.result(self.update(2, 8, status="done", item_id=2770))
        self.assertEqual(self.page.mail_table.get_children(), ("2770",))
        self.assertEqual(self.page.mail_table.set("2770", "taken"), "2")
        self.assertFalse((self.directory / "mailbox-state.json").exists())

    def test_persist_failure_preserves_old_file_but_new_ready_data_is_still_visible(self):
        self.capture()
        before = (self.directory / "mailbox-state.json").read_bytes()
        with patch.object(self.page._state_store, "save", side_effect=OSError("fixture")):
            self.page._scan()
            value = snapshot(self.page._pending[0], quantity=7, available=7, cod=0)
            value["message"] = ""
            self.result(value)
        self.assertEqual(self.page.mail_table.set("3371", "quantity"), "7")
        self.assertEqual((self.directory / "mailbox-state.json").read_bytes(), before)
        self.assertIn("未能保存", self.page.status.get())

    def test_corrupt_cache_is_preserved_and_does_not_disable_manual_mailbox(self):
        path = self.directory / "mailbox-state.json"
        path.write_bytes(b"{broken")
        self.reopen()
        self.assertFalse(self.page.scan_button.instate(["disabled"]))
        self.capture()
        self.assertEqual(self.page.mail_table.set("3371", "quantity"), "10")
        self.assertEqual(path.read_bytes(), b"{broken")

    def test_inconsistent_late_progress_cannot_reduce_confirmed_taken_count(self):
        self.rule()
        self.capture()
        self.page._run()
        self.update(4, 6)
        self.update(2, 8)
        self.assertEqual(self.page.mail_table.set("3371", "taken"), "4")
        self.assertEqual(self.page.rule_table.set("3371", "received"), "4")


if __name__ == "__main__":
    unittest.main()
