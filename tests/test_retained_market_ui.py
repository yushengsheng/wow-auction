"""Retained market views with real withdrawn Tk widgets and an inert reader."""
import os
import queue
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import wow_auction.ui.auction_market_ui as market_ui
from tests.test_auction_market_ui import BASE, FakeController, FakeStore


class FakeReader:
    def __init__(self):
        self.pending = {}
        self.results = queue.Queue()
        self.thread = SimpleNamespace(is_alive=lambda: False)
        self.closed = False

    def submit(self, key, generation, function, *, finish_on_close=False):
        if not self.closed:
            self.pending[key] = generation, function, finish_on_close

    def defer_reads(self):
        deferred = {key: task for key, task in self.pending.items() if not task[2]}
        for key in deferred:
            self.pending.pop(key)
        return deferred

    def close(self):
        self.closed = True
        self.pending = {key: task for key, task in self.pending.items() if task[2]}


class RetainedStore(FakeStore):
    def __init__(self):
        super().__init__()
        self.rows = [{"at": BASE + index * 1800, "price": 10000 + index * 17} for index in range(120)]

    def markets(self):
        return [{"marketKey": "fake-market", "marketLabel": "原市场"},
                {"marketKey": "other-market", "marketLabel": "新市场"}]

    def history(self, market_key, item_id):
        rows = super().history(market_key, item_id)
        return [{**row, "price": row["price"] + (5000 if market_key == "other-market" else 0)} for row in rows]

    def favorites(self, market_key, offset=0, limit=30):
        result = super().favorites(market_key, offset=offset, limit=limit)
        if market_key == "other-market":
            for row in result["items"]:
                row["price"] = (row["price"] or 0) + 5000
        return result


@unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "Isolated Tk test directory required")
class RetainedMarketUITests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        self.root = tk.Tk()
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda *error: self.errors.append(error)
        self.store = RetainedStore()
        self.controller = FakeController(self.store)
        self.reader = FakeReader()
        with patch.object(market_ui, "_Reader", return_value=self.reader):
            self.page = market_ui.AuctionMarketPage(self.root, self.store, self.controller)
        self.page.pack(fill="both", expand=True)
        self.flush()
        self.page._revision = self.controller.status["revision"]
        self.assertEqual(self.page._display_detail, ("fake-market", 1))

    def tearDown(self):
        self.page.close()
        self.root.destroy()
        self.assertEqual(self.errors, [])

    def accept(self, key, task=None, *, payload=None, error=None):
        generation, function, _ = task or self.reader.pending.pop(key)
        if payload is None and error is None:
            try:
                payload = function()
            except Exception as exc:
                error = type(exc).__name__
        self.page._accept_result(key, generation, payload, error)
        self.root.update_idletasks()

    def flush(self):
        for _ in range(40):
            if not self.reader.pending:
                self.root.update_idletasks()
                return
            self.accept(next(iter(self.reader.pending)))
        self.fail("fake reader did not drain")

    @staticmethod
    def rows(table):
        return tuple((iid, table.item(iid, "values")) for iid in table.get_children())

    def detail(self):
        return (self.page.title_var.get(), self.page.stats_var.get(), self.rows(self.page.history_table),
                tuple(self.page.chart.samples), self.page.chart.find_all(), self.page.history_page_var.get())

    def select(self, item_id):
        self.page.catalog.selection_set(str(item_id))
        self.page._item_changed()

    def test_switch_item_retains_old_labels_table_and_paint_until_complete_bundle(self):
        before = self.detail()
        favorite_label = self.page.favorite_var.get()
        self.select(2)
        self.assertEqual(self.detail(), before)
        self.assertEqual(self.page.favorite_var.get(), favorite_label)
        self.assertTrue(self.page.favorite_button.instate(["disabled"]))
        self.assertIn("正在读取", self.page.query_var.get())
        self.accept("favorite")
        self.assertEqual(self.detail(), before)
        self.assertEqual(self.page.favorite_var.get(), favorite_label)
        task = self.reader.pending.pop("history")
        payload = task[1]()
        self.assertEqual(self.detail(), before)
        self.page._accept_result("history", task[0], payload, None)
        self.assertIn("·  2", self.page.title_var.get())
        self.assertEqual(self.page.chart.samples[0][1], 10002)
        self.assertNotEqual(self.page.chart.find_all(), before[4])
        self.assertEqual(len(self.page.history_table.get_children()), market_ui.HISTORY_PAGE_SIZE)
        self.assertTrue(self.page.favorite_button.instate(["!disabled"]))

    def test_refresh_page_failure_keeps_all_old_detail_and_zoom_then_retry_replaces(self):
        self.page.chart.viewport.zoom(.4, 3)
        self.page.chart.redraw()
        before = self.detail()
        viewport = self.page.chart.viewport.start, self.page.chart.viewport.end
        original = self.store.history
        self.store.rows = [{**row, "price": row["price"] + 500} for row in self.store.rows]
        self.store.history = Mock(side_effect=OSError("fixture unavailable"))
        self.page._query_history(reset=False)
        self.assertEqual(self.detail(), before)
        self.accept("history")
        self.assertEqual(self.detail(), before)
        self.assertIn("失败", self.page.feedback_var.get())
        self.store.history = original
        self.page._query_history(reset=False)
        self.accept("history")
        self.assertEqual(self.page.chart.samples[0][1], 10501)
        self.assertEqual((self.page.chart.viewport.start, self.page.chart.viewport.end), viewport)
        self.assertNotEqual(self.rows(self.page.history_table), before[2])

    def test_full_refresh_uses_one_raw_snapshot_and_normalises_once(self):
        self.store.rows.append({**self.store.rows[0], "price": 5})
        with patch.object(self.store, "history_page", side_effect=AssertionError("redundant read")), \
                patch.object(market_ui, "normalise_samples", wraps=market_ui.normalise_samples) as prepare:
            self.page._query_history(reset=True)
            self.accept("history")
        prepare.assert_called_once()
        self.assertEqual(self.page._history_total, len(self.store.rows))
        self.assertEqual(len(self.page.chart.samples), len(self.store.rows) - 1)
        self.assertEqual(self.page.chart.samples[0][1], 6)

    def test_stale_generation_and_wrong_item_identity_cannot_relabel_current_chart(self):
        before = self.detail()
        self.select(2)
        stale = self.reader.pending.pop("history")
        wrong_item = stale[1]()
        self.select(3)
        generation = self.page._generations["history"]
        self.page._accept_result("history", stale[0], wrong_item, None)
        self.page._accept_result("history", stale[0], None, "OSError")
        self.assertEqual(self.detail(), before)
        self.page._accept_result("history", generation, wrong_item, None)
        self.assertEqual(self.detail(), before)
        self.assertIn("history", self.page._reading)
        self.flush()
        self.assertEqual(self.page._display_detail, ("fake-market", 3))
        self.assertIn("·  3", self.page.title_var.get())
        self.assertEqual(self.page.chart.samples[0][1], 10003)

    def test_market_switch_keeps_old_catalog_and_market_title_until_matching_results(self):
        before, catalog = self.detail(), self.rows(self.page.catalog)
        self.page.market_var.set("新市场")
        self.page._market_changed()
        self.assertEqual(self.detail(), before)
        self.assertEqual(self.rows(self.page.catalog), catalog)
        self.page.catalog.selection_set("2")
        self.page._item_changed()
        self.assertIsNone(self.page._selected_id)
        self.accept("catalog")
        self.assertNotEqual(self.rows(self.page.catalog), catalog)
        self.assertEqual(self.detail(), before)
        self.assertEqual(self.page.title_var.get(), "测试物品 1  ·  1")
        self.assertIn("新市场", self.page.board_source_var.get())
        self.flush()
        self.assertEqual(self.page._display_detail, ("other-market", 1))
        self.assertEqual(self.page.title_var.get(), "测试物品 1  ·  1")
        self.assertIn("新市场", self.page.board_source_var.get())
        self.assertEqual(self.page.chart.samples[0][1], 15001)

    def test_catalog_out_of_range_requery_retains_previous_page_and_pager(self):
        self.page._catalog_page(1)
        self.accept("catalog")
        before, pager = self.rows(self.page.catalog), self.page.catalog_page_var.get()
        self.store.favorite_items = {index: str(index) for index in range(1, 11)}
        self.page._catalog_page(1)
        self.accept("catalog")
        self.assertEqual(self.rows(self.page.catalog), before)
        self.assertEqual(self.page.catalog_page_var.get(), pager)
        self.assertEqual(self.page._catalog_offset, 0)
        self.assertIn("catalog", self.reader.pending)
        self.accept("catalog")
        self.assertEqual(self.page.catalog.get_children()[0], "1")
        self.assertEqual(len(self.page.catalog.get_children()), 10)
        self.assertIn("1 / 1", self.page.catalog_page_var.get())

    def test_catalog_page_error_restores_offset_for_retry_without_losing_old_rows(self):
        before = self.rows(self.page.catalog)
        self.page._catalog_page(1)
        self.accept("catalog", error="OSError")
        self.assertEqual(self.rows(self.page.catalog), before)
        self.assertEqual(self.page._catalog_offset, 0)
        self.assertTrue(self.page._catalog_next.instate(["!disabled"]))
        self.page._catalog_page(1)
        self.accept("catalog")
        self.assertEqual(self.page.catalog.get_children()[0], "31")

    def test_history_pagination_retains_old_page_label_until_complete_and_retries_correct_page(self):
        before = self.detail()
        self.page._history_page(1)
        self.assertEqual(self.detail(), before)
        self.accept("history_page", error="OSError")
        self.assertEqual(self.detail(), before)
        self.assertEqual(self.page._history_offset, 0)
        self.page._history_page(1)
        self.accept("history_page")
        self.assertEqual(self.page.chart.find_all(), before[4])
        self.assertEqual(self.page.title_var.get(), before[0])
        self.assertNotEqual(self.rows(self.page.history_table), before[2])
        self.assertIn("2 / 3", self.page.history_page_var.get())

    def test_search_filter_stale_reply_is_ignored_and_explicit_empty_success_replaces(self):
        self.page.search_var.set("1")
        self.page._search_now()
        self.accept("search")
        before, pager = self.rows(self.page.search_results), self.page.search_page_var.get()
        self.page.search_var.set("2")
        self.page._search_now()
        stale = self.reader.pending.pop("search")
        self.page.search_var.set("no-match")
        self.page._search_now()
        self.assertEqual(self.rows(self.page.search_results), before)
        self.assertEqual(self.page.search_page_var.get(), pager)
        self.accept("search", stale)
        self.assertEqual(self.rows(self.page.search_results), before)
        self.accept("search")
        self.assertEqual(self.page.search_results.get_children(), ())
        self.assertIn("0 条", self.page.search_page_var.get())

    def test_incomplete_payloads_never_clear_existing_tables_or_detail(self):
        self.page.search_var.set("1")
        self.page._search_now()
        self.accept("search")
        for key, start, table in (("catalog", self.page._query_catalog, self.page.catalog),
                                 ("search", self.page._query_search, self.page.search_results),
                                 ("history_page", self.page._query_history_page, self.page.history_table),
                                 ("history", self.page._query_history, self.page.history_table)):
            with self.subTest(key=key):
                before, detail = self.rows(table), self.detail()
                start()
                task = self.reader.pending.pop(key)
                payload = task[1]()
                payload["page"]["items"] = []
                self.accept(key, task, payload=payload)
                self.assertEqual(self.rows(table), before)
                self.assertEqual(self.detail(), detail)
                self.assertIn("失败", self.page.feedback_var.get())

    def test_complete_empty_history_replaces_old_chart_and_title_together(self):
        self.store.favorite_items[999] = "无历史的物品"
        self.page._catalog_offset = 60
        self.page._query_catalog()
        self.accept("catalog")
        before = self.detail()
        self.select(999)
        self.assertEqual(self.detail(), before)
        self.flush()
        self.assertEqual(self.page.chart.samples, [])
        self.assertEqual(self.page.history_table.get_children(), ())
        self.assertIn("999", self.page.title_var.get())
        self.assertIn("暂无采样", self.page.stats_var.get())
        texts = [self.page.chart.itemcget(iid, "text") for iid in self.page.chart.find_all()
                 if self.page.chart.type(iid) == "text"]
        self.assertTrue(any("暂无采样" in text for text in texts))

    def test_hidden_superseded_detail_is_not_painted_and_close_rejects_late_results(self):
        before = self.detail()
        self.select(2)
        old = self.reader.pending.pop("history")
        payload = old[1]()
        self.page.set_visible(False)
        self.accept("history", old, payload=payload)
        self.select(3)
        self.assertEqual(self.detail(), before)
        self.page.set_visible(True)
        self.assertEqual(self.detail(), before)
        self.flush()
        self.assertEqual(self.page._display_detail, ("fake-market", 3))
        self.page._query_history()
        late = self.reader.pending.pop("history")
        payload = late[1]()
        self.page.close()
        closed = self.detail()
        self.page._accept_result("history", late[0], payload, None)
        self.assertEqual(self.detail(), closed)

    def test_successful_empty_catalog_replaces_table_but_keeps_selected_item_history(self):
        before = self.detail()
        self.store.favorite_items.clear()
        self.page._query_catalog()
        self.assertTrue(self.page.catalog.get_children())
        self.accept("catalog")
        self.assertEqual(self.page.catalog.get_children(), ())
        self.assertEqual(self.detail(), before)

    def test_metadata_failure_or_incomplete_settings_preserves_existing_market_and_detail(self):
        before = self.detail(), self.rows(self.page.catalog), dict(self.page._market_choices), self.page.market_var.get()
        for payload, error in ((None, "OSError"), ({"markets": []}, None),
                               ({"markets": [], "settings": {"intervalMinutes": "invalid"}}, None)):
            with self.subTest(error=error, payload=payload):
                self.page._load_metadata()
                self.accept("metadata", payload=payload, error=error)
                self.assertEqual((self.detail(), self.rows(self.page.catalog), dict(self.page._market_choices),
                                  self.page.market_var.get()), before)
                self.assertIn("失败", self.page.feedback_var.get())

    def test_wrong_page_offset_with_current_generation_cannot_relabel_any_pager(self):
        self.page.search_var.set("")
        self.page._search_now()
        self.accept("search")
        for key, start, table, variable in (
                ("catalog", lambda: self.page._catalog_page(1), self.page.catalog, self.page.catalog_page_var),
                ("search", lambda: self.page._search_page(1), self.page.search_results, self.page.search_page_var),
                ("history_page", lambda: self.page._history_page(1), self.page.history_table, self.page.history_page_var)):
            with self.subTest(key=key):
                before, pager = self.rows(table), variable.get()
                start()
                task = self.reader.pending.pop(key)
                payload = task[1]()
                wrong = {**payload, "identity": (*payload["identity"][:-1], 0)}
                self.accept(key, task, payload=wrong)
                self.assertEqual(self.rows(table), before)
                self.assertEqual(variable.get(), pager)
                self.assertIn(key, self.page._reading)
                self.accept(key, task, payload=payload)
                self.assertNotEqual(self.rows(table), before)
                self.assertIn("2 /", variable.get())

    def test_settings_success_or_failure_feedback_survives_followup_market_reads(self):
        original = self.controller.configure_market
        for fails in (False, True):
            with self.subTest(fails=fails):
                self.controller.configure_market = Mock(side_effect=OSError("fixture save failed")) if fails else original
                self.page.interval_var.set("60")
                self.page._save_settings()
                self.assertIn("正在保存", self.page.feedback_var.get())
                self.accept("settings")
                message = self.page.feedback_var.get()
                self.assertIn("设置未保存" if fails else "设置已保存", message)
                self.assertIn("正在读取", self.page.query_var.get())
                self.flush()
                self.assertEqual(self.page.feedback_var.get(), message)
                self.assertEqual(self.page.query_var.get(), "")

    def test_hidden_inflight_history_resumes_one_snapshot_without_extra_reads(self):
        original = self.store.history
        before = tuple(self.page.chart.samples), self.page.title_var.get()
        def history_then_hide(key, item_id):
            result = original(key, item_id)
            self.page.set_visible(False)
            return result
        self.store.history = history_then_hide
        self.select(2)
        self.accept("favorite")
        history_before = sum(call[0] == "history" for call in self.store.calls)
        pages_before = sum(call[0] == "history_page" for call in self.store.calls)
        self.accept("history")
        self.assertIn("history", self.page._deferred_results)
        self.assertEqual(sum(call[0] == "history_page" for call in self.store.calls), pages_before)
        self.assertEqual((tuple(self.page.chart.samples), self.page.title_var.get()), before)
        self.store.history = original
        self.page.set_visible(True)
        self.assertEqual(sum(call[0] == "history" for call in self.store.calls), history_before + 1)
        self.assertEqual(sum(call[0] == "history_page" for call in self.store.calls), pages_before)
        self.assertEqual(self.page._display_detail, ("fake-market", 2))


if __name__ == "__main__":
    unittest.main()
