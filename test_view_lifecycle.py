"""Visibility and asynchronous settings contracts, with inert controllers only."""
import os
import queue
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import app_ui
from auction_market_ui import AuctionMarketPage
from test_auction_market_ui import FakeController, FakeStore
import test_app_ui as ui_fixtures
from test_app_ui import Var, observation


def assistant_view(selected="history"):
    app = object.__new__(app_ui.App)
    app.current_page = "assistant"
    app.tabs = Mock()
    app.tabs.select.return_value = selected
    app.history_panel, app.accounting_panel = "history", "accounting"
    app.market_panel, app.log_panel = "market", "logs"
    app.history_select = Mock()
    app.history_select.current.return_value = 0
    app._history_item_ids = [1, 2]
    app.history_window = Var("1 小时")
    app._history_signature, app._history_request_key = None, None
    app._history_read_failed = False
    app._history_points, app._history_read_notice = [], ""
    app._candle_cache = {}
    app._history_range = (400, 4000)
    app.viewport = app_ui.ChartViewport(400, 4000)
    app.chart_interaction = Mock()
    app._latest_snapshot = {}
    app.history_info = Mock()
    app._accounting_requested = False
    app._accounting_signature, app._accounting_filter = None, (None, None)
    app.accounting_day = Var("全部")
    app.accounting_select = Mock()
    app.accounting_select.current.return_value = 0
    app.accounting_summary = Mock()
    app._read_generation = dict.fromkeys(("history", "logs", "accounting"), 0)
    app._deferred_reads, app._read_pending = {}, {}
    for name in ("update_names", "_refresh_rule_progress", "_refresh_metrics", "_refresh_rule_hint",
                 "_refresh_market", "draw_chart", "_read", "_start_read"):
        setattr(app, name, Mock())
    return app


class AssistantVisibilityTests(unittest.TestCase):
    def snapshot(self, selected_sequence=1, other_sequence=1, **extra):
        return {"session": "synthetic", "items": [
            {"id": 1, "at": selected_sequence, "scanSeq": selected_sequence, "price": 100},
            {"id": 2, "at": other_sequence, "scanSeq": other_sequence, "price": 200}], **extra}

    def test_only_selected_completed_query_triggers_history_disk_read(self):
        app = assistant_view()
        with patch("app_ui.time.time", return_value=4000):
            for sequence in range(1, 31):
                app._snapshot(self.snapshot(other_sequence=sequence))
            self.assertEqual(app._read.call_count, 1)
            changed_price = self.snapshot(other_sequence=31)
            changed_price["items"][0]["price"] = 999
            app._snapshot(changed_price)
            self.assertEqual(app._read.call_count, 1)
            invalidated = self.snapshot(2, 32)
            invalidated["items"][0]["at"] = 0
            app._snapshot(invalidated)
            self.assertEqual(app._read.call_count, 1)
            app._snapshot(self.snapshot(2, 33))
            self.assertEqual(app._read.call_count, 2)
            app._snapshot(self.snapshot(2, 34, session="next-session"))
            self.assertEqual(app._read.call_count, 3)

    def test_history_error_retries_same_query_and_manual_refresh_always_reads(self):
        app = assistant_view()
        app._snapshot(self.snapshot())
        app._history_result((1, 400, 4000), {"error": "synthetic failure"})
        app._snapshot(self.snapshot())
        self.assertEqual(app._read.call_count, 2)
        app._history_result((1, 400, 4000), {"points": [], "issues": ["partial_line"], "truncated": True})
        app._snapshot(self.snapshot())
        self.assertEqual(app._read.call_count, 2)
        app.load_history()
        app.load_history()
        self.assertEqual(app._read.call_count, 4)
        self.assertIn("达到上限", app._history_read_notice)
        self.assertIn("不可读", app._history_read_notice)

    def test_rolling_window_expires_old_points_and_retains_pan_and_diagnostics(self):
        app = ui_fixtures.CandleTests().make_navigation_app([observation(500, 10), observation(3000, 20)])
        app.history_window = Var("1 小时")
        app._history_read_notice = " · 读取达到上限 · 部分记录不可读"
        app.viewport = app_ui.ChartViewport(400, 4000)
        app.viewport.zoom(.8, 2)
        before = app.viewport.start, app.viewport.end
        with patch("app_ui.time.time", return_value=4200):
            app._roll_history_window()
        app.draw_chart()
        self.assertEqual(app._history_range, (600, 4200))
        self.assertEqual((app.viewport.start, app.viewport.end), before)
        self.assertEqual(sum(candle["samples"] for candle in app._history_candles), 1)
        self.assertEqual(app._history_candles[0]["close"], 20)
        self.assertIn("不可读", app.history_info.set.call_args.args[0])
        app.load_history.assert_not_called()

    def test_accounting_revision_controls_automatic_reads_and_manual_query_is_unconditional(self):
        app = assistant_view("accounting")
        app._accounting_requested = True
        app._accounting_filter = ("2026-12-02", 1)
        app.accounting_day = Var("2026-")
        for _ in range(30):
            app._snapshot(self.snapshot(accountingRevision=(1, 3)))
        self.assertEqual(app._read.call_count, 1)
        app._snapshot(self.snapshot(accountingRevision=(1, 4)))
        self.assertEqual(app._read.call_count, 2)
        self.assertEqual(app.accounting_day.get(), "2026-")
        app.accounting_day = Var("全部")
        app.load_accounting()
        app.load_accounting()
        self.assertEqual(app._read.call_count, 4)

    def test_accounting_error_retries_and_missing_revision_preserves_compatibility(self):
        app = assistant_view("accounting")
        app._accounting_requested = True
        app._snapshot(self.snapshot(accountingRevision=1))
        app._accounting_result({"error": "synthetic failure"})
        app._snapshot(self.snapshot(accountingRevision=1))
        app._snapshot(self.snapshot())
        app._snapshot(self.snapshot())
        self.assertEqual(app._read.call_count, 4)

    def test_hidden_assistant_defers_projection_and_reads_until_latest_resume(self):
        app = assistant_view("accounting")
        app._accounting_requested = True
        app.current_page = "market"
        for revision in range(30):
            app._snapshot(self.snapshot(accountingRevision=revision))
        app._read.assert_not_called()
        app._refresh_rule_progress.assert_not_called()
        app._refresh_market.assert_not_called()
        self.assertEqual(app._latest_snapshot["accountingRevision"], 29)
        app.current_page = "assistant"
        app._resume_view()
        app._read.assert_called_once_with("accounting", (None, None), automatic=True)
        self.assertEqual(app._accounting_signature, (29, (None, None)))

    def test_hidden_subtab_has_no_reads_or_chart_work(self):
        app = assistant_view("market")
        app._accounting_requested = True
        for sequence in range(30):
            app._snapshot(self.snapshot(sequence + 1, sequence + 1, accountingRevision=sequence))
        app._read.assert_not_called()
        app.draw_chart.assert_not_called()
        app.tabs.select.return_value = "accounting"
        app._resume_view()
        app._read.assert_called_once()

    def test_deferred_read_is_applied_only_when_its_view_and_generation_match(self):
        app = assistant_view("market")
        app._closed = False
        app._read_busy, app._read_active = True, ("accounting", 1, (None, None))
        app._read_generation["accounting"] = 1
        app.read_results = queue.Queue()
        app._accounting_result = Mock()
        payload = {"entries": []}
        app.read_results.put(("accounting", 1, (None, None), payload))
        app._poll_reads()
        app._accounting_result.assert_not_called()
        self.assertEqual(len(app._deferred_reads), 1)
        app.tabs.select.return_value = "accounting"
        app._resume_view()
        app._accounting_result.assert_called_once_with(payload)
        self.assertFalse(app._deferred_reads)
        app._deferred_reads["accounting"] = (1, (None, None), {"entries": ["old"]})
        app._read_generation["accounting"] = 2
        app._resume_view()
        self.assertEqual(app._accounting_result.call_count, 1)

    def test_close_waits_for_storage_after_driver_and_readers_exit(self):
        app = object.__new__(app_ui.App)
        app.root = Mock()
        app._read_thread, app.auction_market_page = None, None
        app.driver = SimpleNamespace(thread=SimpleNamespace(is_alive=lambda: False), background_alive=True)
        app._finish_close()
        app.root.destroy.assert_not_called()
        app.root.after.assert_called_once_with(100, app._finish_close)
        app.driver.background_alive = False
        app._finish_close()
        app.root.destroy.assert_called_once()


@unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "isolated Tk directory required")
class DashboardLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.root = app_ui.tk.Tk()
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda *error: self.errors.append(error)
        self.store = FakeStore()
        self.controller = FakeController(self.store)
        self.page = AuctionMarketPage(self.root, self.store, self.controller)
        self.page.pack()
        self.releases = []
        self.pump(lambda: len(self.page.chart.samples) == 1440)
        self.page.refresh_status()
        self.settle()

    def tearDown(self):
        for event in self.releases:
            event.set()
        self.page.close()
        self.page._reader.thread.join(3)
        self.root.destroy()
        self.assertFalse(self.page.reader_alive)
        self.assertEqual(self.errors, [])

    def pump(self, predicate, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return
            time.sleep(.002)
        self.fail("synthetic UI task timed out")

    def settle(self):
        deadline = time.monotonic() + .15
        while time.monotonic() < deadline:
            self.root.update()
            time.sleep(.002)

    def block_save(self):
        entered, release = threading.Event(), threading.Event()
        self.releases.append(release)
        original = self.controller.configure_market
        def save(enabled, interval):
            entered.set()
            if not release.wait(3):
                raise TimeoutError("synthetic test deadline")
            original(enabled, interval)
        self.controller.configure_market = save
        return entered, release

    def test_save_is_async_and_success_waits_for_disk_completion(self):
        entered, release = self.block_save()
        heartbeat = []
        self.root.after(10, lambda: heartbeat.append(True))
        self.page.interval_var.set("60")
        self.page._save_settings()
        self.pump(lambda: entered.is_set() and heartbeat)
        self.assertIn("正在保存", self.page.feedback_var.get())
        self.assertEqual(self.controller.commands, [])
        release.set()
        self.pump(lambda: "设置已保存" in self.page.feedback_var.get())
        self.assertEqual(self.controller.commands, [("configure", False, 60)])
        self.assertEqual(self.page.chart.interval, 3600)

    def test_newer_submit_suppresses_old_error_and_pending_saves_coalesce(self):
        entered, release = threading.Event(), threading.Event()
        next_entered, next_release = threading.Event(), threading.Event()
        self.releases.extend((release, next_release))
        calls = []
        original = self.controller.configure_market
        def save(enabled, interval):
            calls.append(interval)
            if interval == 50:
                entered.set()
                release.wait(3)
                raise OSError("synthetic")
            next_entered.set()
            next_release.wait(3)
            original(enabled, interval)
        self.controller.configure_market = save
        self.page.interval_var.set("50")
        self.page._save_settings()
        self.pump(entered.is_set)
        for interval in (60, 70, 80):
            self.page.interval_var.set(str(interval))
            self.page._save_settings()
        release.set()
        self.pump(next_entered.is_set)
        self.settle()
        self.assertEqual(calls, [50, 80])
        self.assertIn("正在保存", self.page.feedback_var.get())
        self.assertNotIn("OSError", self.page.feedback_var.get())
        next_release.set()
        self.pump(lambda: "设置已保存" in self.page.feedback_var.get())
        self.assertEqual(self.page.chart.interval, 80 * 60)

    def test_edits_during_save_remain_unsaved_and_hidden_success_is_retained(self):
        entered, release = self.block_save()
        self.page.interval_var.set("60")
        self.page._save_settings()
        self.pump(entered.is_set)
        self.page.interval_var.set("75")
        self.page._edit_settings()
        self.page.set_visible(False)
        release.set()
        self.pump(lambda: "设置已保存" in self.page.feedback_var.get())
        self.assertTrue(self.page._settings_edited)
        self.assertEqual(self.page.interval_var.get(), "75")
        self.assertIn("未保存", self.page.feedback_var.get())
        self.page.set_visible(True)
        self.settle()
        self.assertEqual(self.page.interval_var.get(), "75")

    def test_failed_save_keeps_form_and_chart_then_retry_succeeds(self):
        old_interval = self.page.chart.interval
        self.controller.configure_market = Mock(side_effect=OSError("synthetic"))
        self.page.interval_var.set("60")
        self.page._save_settings()
        self.pump(lambda: "设置未保存" in self.page.feedback_var.get())
        self.assertEqual(self.page.chart.interval, old_interval)
        self.assertEqual(self.page.interval_var.get(), "60")
        self.controller.configure_market = FakeController.configure_market.__get__(self.controller)
        self.page._save_settings()
        self.pump(lambda: "设置已保存" in self.page.feedback_var.get())
        self.assertEqual(self.page.chart.interval, 3600)

    def test_hidden_revision_defers_all_queries_and_drawing_then_restores_view(self):
        page = self.page
        page._catalog_page(1)
        self.pump(lambda: page.catalog.get_children()[0] == "31")
        page.catalog.selection_set("31")
        page._item_changed()
        self.pump(lambda: page.chart.samples and page.chart.samples[0][1] == 10031)
        page.search_var.set("8")
        page._search_now()
        page._history_page(1)
        self.settle()
        page.chart.viewport.zoom(.4, 2)
        before = (page._selected_id, page._catalog_offset, page._history_offset,
                  page._search_query, page.chart.viewport.start, page.chart.viewport.end)
        page.set_visible(False)
        count = len(self.store.calls)
        with patch.object(page.chart, "redraw", wraps=page.chart.redraw) as redraw:
            for revision in range(1, 21):
                self.controller.status["revision"] = revision
                page.refresh_status()
                self.root.update()
            self.settle()
            self.assertEqual(len(self.store.calls), count)
            redraw.assert_not_called()
        page.set_visible(True)
        self.pump(lambda: len(self.store.calls) > count and not page._reader.results.qsize())
        self.settle()
        self.assertEqual(before, (page._selected_id, page._catalog_offset, page._history_offset,
                                 page._search_query, page.chart.viewport.start, page.chart.viewport.end))
        self.assertEqual(page._revision, 20)
        self.assertTrue(page._search_visible)

    def test_inflight_hidden_history_does_not_paint_and_latest_selection_wins(self):
        entered, release = threading.Event(), threading.Event()
        self.releases.append(release)
        original = self.store.history
        def slow_history(key, item_id):
            if item_id == 2:
                entered.set()
                release.wait(3)
            return original(key, item_id)
        self.store.history = slow_history
        self.page.catalog.selection_set("2")
        self.page._item_changed()
        self.pump(entered.is_set)
        page_reads = sum(call[0] == "history_page" for call in self.store.calls)
        self.page.set_visible(False)
        with patch.object(self.page.chart, "set_samples", wraps=self.page.chart.set_samples) as samples:
            release.set()
            self.pump(lambda: "history" in self.page._deferred_results)
            self.settle()
            samples.assert_not_called()
            self.assertEqual(sum(call[0] == "history_page" for call in self.store.calls), page_reads)
        self.page.set_visible(True)
        self.pump(lambda: self.page.chart.samples and self.page.chart.samples[0][1] == 10002)
        self.assertEqual(self.page._selected_id, 2)

    def test_close_drains_latest_settings_and_favorite_without_joining_on_tk(self):
        entered, release = threading.Event(), threading.Event()
        self.releases.append(release)
        original = self.store.history
        def slow_history(key, item_id):
            entered.set()
            release.wait(3)
            return original(key, item_id)
        self.store.history = slow_history
        self.page._query_history()
        self.pump(entered.is_set)
        self.page._toggle_favorite()
        for interval in (60, 70):
            self.page.interval_var.set(str(interval))
            self.page._save_settings()
        with patch.object(self.page._reader.thread, "join", wraps=self.page._reader.thread.join) as join:
            self.page.close()
            join.assert_not_called()
        self.assertTrue(self.page.reader_alive)
        release.set()
        self.page._reader.thread.join(3)
        self.assertFalse(self.page.reader_alive)
        self.assertEqual(self.controller.commands, [("configure", False, 70)])
        self.assertNotIn(1, self.store.favorite_items)

    def test_first_metadata_interrupted_by_save_recovers_on_success_and_failure(self):
        for fails in (False, True):
            with self.subTest(save_fails=fails):
                self.page.close()
                self.page._reader.thread.join(3)
                self.page.destroy()
                self.store = FakeStore()
                self.controller = FakeController(self.store)
                if fails:
                    self.controller.configure_market = Mock(side_effect=OSError("synthetic"))
                entered, release = threading.Event(), threading.Event()
                self.releases.append(release)
                original = self.store.markets
                def slow_markets():
                    entered.set()
                    release.wait(3)
                    return original()
                self.store.markets = slow_markets
                self.page = AuctionMarketPage(self.root, self.store, self.controller)
                self.page.pack()
                self.page.refresh_status()
                self.pump(entered.is_set)
                self.page.interval_var.set("60")
                self.page.enabled_var.set(True)
                self.page._save_settings()
                release.set()
                self.pump(lambda: self.page._metadata_loaded and bool(self.page.catalog.get_children()))
                self.assertEqual(len(self.page._market_choices), 1)
                self.assertEqual(self.page.interval_var.get(), "60")
                self.assertIn("设置未保存" if fails else "设置已保存", self.page.feedback_var.get())
                self.assertEqual(self.page.chart.interval, (45 if fails else 60) * 60)


if __name__ == "__main__":
    unittest.main()
