"""Right-hand money/profit views and retained statistics through real Tk."""
import copy
import os
from pathlib import Path
import threading
import time
import tkinter as tk
import unittest
import uuid
from unittest.mock import patch

from tests.test_mailbox_ui import FakeDriver, snapshot
from tests.test_mailbox_profit import item, receipt
from wow_auction.ui.mailbox_ui import MailboxPage, money_text
from wow_auction.storage.mailbox_state import RETENTION_SECONDS


ROOT = os.environ.get("WAA_UI_TEST_ROOT")


@unittest.skipUnless(ROOT, "task-owned UI directory required")
class MailboxMoneyUITests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(ROOT) / ("money-ui-" + uuid.uuid4().hex)
        self.directory.mkdir()
        self.root = tk.Tk()
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda *args: self.errors.append(args)
        self.driver = FakeDriver()
        self.now = 2_000_000_000
        self.page = MailboxPage(self.root, self.driver, self.directory)
        self.page._clock = lambda: self.now

    def tearDown(self):
        self.page.close()
        if self.page._profit_reader is not None:
            self.page._profit_reader.thread.join(3)
            self.assertFalse(self.page.reader_alive)
        self.root.update_idletasks()
        self.root.destroy()
        self.assertEqual(self.errors, [])

    def pump_profit(self, condition=None):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            self.page.refresh_status()
            self.root.update()
            if condition() if condition else not self.page._profit_busy and not self.page._profit_dirty:
                return
            time.sleep(.005)
        self.fail("background profit read did not settle")

    def refresh_profit(self):
        self.page.set_visible(True)
        self.page._refresh_profit()
        self.pump_profit()

    def data(self, money=105, received=0, status="ready"):
        value = snapshot(self.page._pending[0], status=status)
        value.update(money={"totalCopper": money, "saleCopper": money}, receivedCopper=received)
        return value

    def finish(self, data):
        request, operation = self.page._pending
        self.page.handle_result({"request": request, "operation": operation, "ok": True, "snapshot": data})
        self.root.update_idletasks()

    def capture(self, money=105):
        self.page._scan()
        self.finish(self.data(money))

    def test_two_tabs_are_right_only_and_switching_never_queries_game(self):
        self.assertEqual([self.page.right_tabs.tab(tab, "text") for tab in self.page.right_tabs.tabs()],
                         ["邮件内容", "净利润"])
        self.page.right_tabs.select(self.page.profit_content)
        self.page.right_tabs.select(self.page.mail_content)
        self.root.update_idletasks()
        self.driver.submit_mailbox.assert_not_called()

    def test_money_action_does_not_require_or_submit_item_rules(self):
        self.page.money_button.invoke()
        self.driver.submit_mailbox.assert_called_once_with("MAILMONEY")
        self.assertEqual(self.page._pending[1], "MAILMONEY")
        self.assertEqual(str(self.page.run_button["state"]), "disabled")
        self.assertEqual(str(self.page.money_button["state"]), "disabled")
        self.assertEqual(str(self.page.stop_button["state"]), "normal")

    def test_gold_statistics_and_taken_amount_are_separate_and_idempotent(self):
        self.capture()
        self.page._run_money()
        update = self.data(0, 105, "done")
        self.page.on_notice(update)
        self.finish(update)
        self.assertEqual(self.page.mail_table.set("gold", "quantity"), money_text(105))
        self.assertEqual(self.page.mail_table.set("gold", "taken"), money_text(105))
        self.assertEqual(self.page._run_money_seen, 105)
        self.assertEqual(self.page._money_taken, 105)
        self.page._run_money()
        self.finish(self.data(0, 0, "done"))
        self.assertEqual(self.page._money_taken, 105)

    def test_only_complete_next_statistics_replaces_gold_snapshot(self):
        self.capture()
        self.page._scan()
        incomplete = self.data(0)
        incomplete.update(complete=False, total=4)
        self.finish(incomplete)
        self.assertEqual(self.page.mail_table.set("gold", "quantity"), money_text(105))
        self.page._scan()
        self.finish(self.data(0))
        self.assertEqual(self.page.mail_table.set("gold", "quantity"), money_text(0))

    def test_money_cache_survives_restart_and_expires_without_erasing_finance(self):
        self.capture()
        self.page._run_money()
        self.finish(self.data(0, 105, "done"))
        store = self.page._profit_store
        store.begin("income", "MAILMONEY")
        store.prepare("test-session", "gold", "income", "money", {"copper": 105})
        store.reconcile([receipt("gold", kind="money", cost=0, cost_status="not_purchase", copper=105)])
        self.page.close()
        self.page.destroy()
        with patch("wow_auction.ui.mailbox_ui.time.time", side_effect=lambda: self.now):
            self.page = MailboxPage(self.root, self.driver, self.directory)
        self.page._clock = lambda: self.now
        self.assertEqual(self.page.mail_table.set("gold", "taken"), money_text(105))
        self.refresh_profit()
        self.assertIn(money_text(105), self.page.profit_summary.get())
        self.now += RETENTION_SECONDS
        self.page.refresh_status()
        self.assertFalse(self.page.mail_table.exists("gold"))
        self.assertEqual(store.summary()["incomeCopper"], 105)

    def test_profit_uses_actual_purchase_and_never_recharges_item_receipt(self):
        store = self.page._profit_store
        store.record_purchases([{"sourceSession": "test-session", "actionId": "purchase1", "kind": "buy",
            "status": "confirmed", "itemId": 3030, "qty": 20, "total": 21, "at": self.now}])
        store.begin("purchase", "MAILTAKE")
        store.prepare("test-session", "buy1", "purchase", "item", item())
        store.reconcile([receipt()])
        store.reconcile_deposits([{"session": "test-session", "request": "post1", "itemId": 3030,
                                  "quantity": 20, "copper": 1, "status": "confirmed", "at": self.now}])
        self.refresh_profit()
        self.assertIn(money_text(-22), self.page.profit_summary.get())
        self.assertIn("实际上架押金", self.page.profit_summary.get())
        self.assertFalse(self.page.profit_table.exists("buy1"))
        self.assertEqual(len(self.page.profit_table.get_children()), 2)

    def test_unrepresentable_deposit_time_keeps_the_expense_visible(self):
        self.page._profit_store.reconcile_deposits([{"session": "test-session", "request": "post1",
            "itemId": 3030, "quantity": 20, "copper": 5, "status": "confirmed", "at": 2**53 - 1}])
        self.refresh_profit()
        table = self.page.profit_table
        row, = table.get_children()
        self.assertEqual(table.item(row, "values")[0], "时间未知")
        self.assertIn(money_text(-5), self.page.profit_summary.get())

    def test_unknown_cost_does_not_look_like_exact_profit_and_failed_read_keeps_old(self):
        store = self.page._profit_store
        store.begin("purchase", "MAILTAKE")
        store.prepare("test-session", "buy1", "purchase", "item", item(status="unknown"))
        store.reconcile([receipt(cost_status="unknown")])
        self.refresh_profit()
        self.assertIn("净利润  " + money_text(0), self.page.profit_summary.get())
        before = self.page.profit_summary.get()
        with patch.object(store, "summary", side_effect=OSError("fixture")):
            self.refresh_profit()
        self.assertEqual(self.page.profit_summary.get(), before)
        self.assertIn("暂不可读", self.page.profit_notice.get())
        self.refresh_profit()
        self.assertNotIn("暂不可读", self.page.profit_notice.get())

    def test_hidden_profit_is_lazy_and_show_resumes_without_game_query(self):
        with patch.object(self.page._profit_store, "summary", wraps=self.page._profit_store.summary) as read:
            self.page._refresh_profit()
            self.page.refresh_status()
            read.assert_not_called()
            self.assertIsNone(self.page._profit_reader)
            self.refresh_profit()
            self.assertIsNotNone(self.page._profit_display)
            before = read.call_count
            self.page.set_visible(False)
            self.page._refresh_profit()
            self.page._refresh_profit()
            self.page.refresh_status()
            self.assertEqual(read.call_count, before)
            self.page.set_visible(True)
            self.pump_profit()
            self.assertEqual(read.call_count, before + 1)
            self.driver.submit_mailbox.assert_not_called()

    def test_slow_profit_read_does_not_block_heartbeat_stop_or_mail_progress(self):
        entered, release = threading.Event(), threading.Event()
        original = self.page._profit_store.summary
        ui_thread = threading.get_ident()
        threads = []
        def slow():
            threads.append(threading.get_ident())
            entered.set()
            release.wait(3)
            return original()
        try:
            with patch.object(self.page._profit_store, "summary", side_effect=slow):
                self.page.set_visible(True)
                self.assertTrue(entered.wait(1))
                heartbeat = []
                self.root.after(0, lambda: heartbeat.append(True))
                self.page._run_money()
                self.page.on_notice(self.data(105, 5, "running"))
                self.root.update()
                self.assertEqual(heartbeat, [True])
                self.assertEqual(self.page.mail_table.set("gold", "taken"), money_text(5))
                self.page.stop_button.invoke()
                self.driver.cancel_mailbox.assert_called_once()
                self.assertNotIn(ui_thread, threads)
                release.set()
                self.pump_profit()
        finally:
            release.set()

    def test_refresh_burst_keeps_inflight_result_and_one_final_successor(self):
        entered, first, second = threading.Event(), threading.Event(), threading.Event()
        empty = self.page._profit_store.summary()
        calls = []
        def slow():
            number = len(calls) + 1
            calls.append(number)
            entered.set()
            (first if number == 1 else second).wait(3)
            return {**empty, "incomeCopper": number, "profitCopper": number}
        try:
            with patch.object(self.page._profit_store, "summary", side_effect=slow):
                self.page.set_visible(True)
                self.assertTrue(entered.wait(1))
                for _ in range(150):
                    self.page._refresh_profit()
                first.set()
                self.pump_profit(lambda: self.page._profit_display is not None)
                self.assertEqual(self.page._profit_display["incomeCopper"], 1)
                second.set()
                self.pump_profit()
                self.assertEqual(calls, [1, 2])
                self.assertEqual(self.page._profit_display["incomeCopper"], 2)
        finally:
            first.set()
            second.set()

    def test_destroy_releases_inflight_reader_and_rejects_late_results(self):
        entered, release = threading.Event(), threading.Event()
        empty = self.page._profit_store.summary()
        def slow():
            entered.set()
            release.wait(3)
            return empty
        try:
            with patch.object(self.page._profit_store, "summary", side_effect=slow):
                self.page.set_visible(True)
                self.assertTrue(entered.wait(1))
                self.page.destroy()
                self.assertTrue(self.page.reader_alive)
                release.set()
                self.page._profit_reader.thread.join(3)
                self.assertFalse(self.page.reader_alive)
                self.page._poll_profit()
        finally:
            release.set()

    def test_hidden_inflight_result_waits_for_show_and_failure_keeps_prior_display(self):
        self.refresh_profit()
        updated = {**self.page._profit_display, "incomeCopper": 7, "profitCopper": 7}
        for fails in (False, True):
            before = self.page.profit_summary.get()
            entered, release, shown = threading.Event(), threading.Event(), threading.Event()
            calls = []
            def slow():
                calls.append(True)
                entered.set()
                (release if len(calls) == 1 else shown).wait(3)
                if fails:
                    raise OSError("fixture")
                return updated
            try:
                with patch.object(self.page._profit_store, "summary", side_effect=slow):
                    self.page._refresh_profit()
                    self.assertTrue(entered.wait(1))
                    self.page.set_visible(False)
                    release.set()
                    self.pump_profit(lambda: not self.page._profit_busy)
                    self.assertIsNotNone(self.page._profit_deferred)
                    self.assertEqual(self.page.profit_summary.get(), before)
                    self.page.set_visible(True)
                    if fails:
                        self.assertEqual(self.page.profit_summary.get(), before)
                        self.assertIn("暂不可读", self.page.profit_notice.get())
                    else:
                        self.assertNotEqual(self.page.profit_summary.get(), before)
                        self.assertEqual(self.page._profit_display["incomeCopper"], 7)
                    shown.set()
                    self.pump_profit()
            finally:
                release.set()
                shown.set()

    def test_main_window_waits_when_only_mailbox_reader_is_alive(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from wow_auction.ui.app_ui import App
        root, driver = Mock(), Mock()
        driver.thread.is_alive.return_value = False
        driver.background_alive = False
        mailbox = SimpleNamespace(reader_alive=True)
        shell = SimpleNamespace(root=root, driver=driver, mailbox_page=mailbox,
                                auction_market_page=None, _read_thread=None, _finish_close=Mock())
        App._finish_close(shell)
        root.after.assert_called_once_with(100, shell._finish_close)
        root.destroy.assert_not_called()
        mailbox.reader_alive = False
        App._finish_close(shell)
        root.destroy.assert_called_once_with()

    def test_money_row_never_becomes_an_item_rule(self):
        self.capture()
        self.page.mail_table.selection_set("gold")
        self.page._select_mail()
        self.assertEqual(self.page.item_id.get(), "")


if __name__ == "__main__":
    unittest.main()
