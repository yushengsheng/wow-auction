"""Auction dashboard checks use in-memory fakes and opt-in withdrawn Tk only."""
import math
import os
import random
import threading
import weakref
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from wow_auction.ui.auction_market_ui import (AuctionMarketPage, HISTORY_PAGE_SIZE, MarketChart,
                               PAGE_SIZE, _Reader, aggregate_candles, date_text, default_money,
                               normalise_samples, reduce_line)
from wow_auction.ui.chart_view import ChartViewport


BASE = 1796400000


def reference_reduce_line(samples, start, end, width):
    """Keep the original reducer as a differential rendering reference."""
    if len(samples) <= width * 4:
        return samples
    groups = {}
    for sample in samples:
        column = int((sample[0] - start) * width / max(1, end - start))
        groups.setdefault(column, []).append(sample)
    result = []
    for group in groups.values():
        result.extend(sorted(set((group[0], min(group, key=lambda p: p[1]),
                                  max(group, key=lambda p: p[1]), group[-1]))))
    return result


class SampleTests(unittest.TestCase):
    def test_fractional_per_item_copper_remains_visible(self):
        self.assertEqual(default_money(103.5), "1银03.5铜")
        self.assertEqual(default_money(10001), "1金00银01铜")

    def test_missing_quotes_never_create_zero_prices_or_empty_candles(self):
        samples = normalise_samples([
            {"at": BASE, "price": 120}, {"at": BASE + 1800, "price": None},
            {"at": BASE + 3600, "price": 0}, {"at": BASE + 86400, "price": 150},
            {"at": "invalid", "price": 80}, {"at": BASE + 60, "price": float("nan")},
            {"at": BASE + 90, "price": True}])
        self.assertEqual(samples, [(BASE, 120), (BASE + 86400, 150)])
        bars = aggregate_candles(samples, 1800)
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0]["open"], bars[0]["close"])
        self.assertNotIn("volume", bars[0])

    def test_ohlc_comes_from_observed_quotes_in_each_time_bucket(self):
        at = BASE // 3600 * 3600
        bars = aggregate_candles([(at, 100), (at + 600, 70), (at + 1200, 160),
                                  (at + 1800, 110), (at + 10800, 90)], 3600)
        self.assertEqual([(b["open"], b["high"], b["low"], b["close"], b["count"]) for b in bars],
                         [(100, 160, 70, 110, 4), (90, 90, 90, 90, 1)])

    def test_reader_coalesces_pending_requests_and_closes(self):
        reader = _Reader()
        entered, release = threading.Event(), threading.Event()
        def blocked():
            entered.set()
            release.wait(2)
            return "first"
        try:
            reader.submit("history", 1, blocked)
            self.assertTrue(entered.wait(1))
            reader.submit("history", 2, lambda: "obsolete")
            reader.submit("history", 3, lambda: "latest")
            release.set()
            self.assertEqual(reader.results.get(timeout=1)[:3], ("history", 1, "first"))
            self.assertEqual(reader.results.get(timeout=1)[:3], ("history", 3, "latest"))
        finally:
            release.set()
            reader.close()
            reader.thread.join(1)
        self.assertFalse(reader.thread.is_alive())

    def test_idle_reader_releases_completed_task_and_payload(self):
        class Payload:
            pass

        reader = _Reader()
        released = threading.Event()
        def read():
            data = Payload()
            weakref.finalize(data, released.set)
            return data
        try:
            reader.submit("history", 1, read)
            result = reader.results.get(timeout=2)
            self.assertIsInstance(result[2], Payload)
            del result
            self.assertTrue(released.wait(2))
        finally:
            reader.close()
            reader.thread.join(2)

    def test_history_reader_prepares_chart_off_thread_and_preserves_raw_page_rows(self):
        rows = [{"at": BASE + i, "price": i + 1} for i in range(HISTORY_PAGE_SIZE)]
        rows.append({"at": BASE, "price": 200})
        reader = _Reader()
        page = SimpleNamespace(
            store=SimpleNamespace(history=lambda *_: rows), _closed=False, _market_key="fixture",
            _selected_id=1, _selected_name="材料", _history_offset=HISTORY_PAGE_SIZE,
            _history_needs_reset=True, _invalidate=Mock(),
            _submit=lambda key, read: reader.submit(key, 1, read))
        threads = []

        def prepare(raw):
            threads.append(threading.get_ident())
            return normalise_samples(raw)

        try:
            with patch("wow_auction.ui.auction_market_ui.normalise_samples", side_effect=prepare):
                AuctionMarketPage._query_history(page)
                _, _, payload, error = reader.results.get(timeout=2)
            self.assertIsNone(error)
            self.assertEqual(threads, [reader.thread.ident])
            self.assertEqual(payload["samples"], normalise_samples(rows))
            self.assertEqual((payload["low"], payload["high"]), (2, 200))
            self.assertEqual(payload["page"], {"items": rows[-1:], "total": len(rows)})
        finally:
            reader.close()
            reader.thread.join(1)


class LineReductionTests(unittest.TestCase):
    def test_small_inputs_keep_the_original_object_at_the_point_limit(self):
        for count in (0, 1, 11, 12):
            for samples in ([(index, 100) for index in range(count)],
                            tuple((index, 100) for index in range(count))):
                with self.subTest(count=count, kind=type(samples)):
                    self.assertIs(reduce_line(samples, 0, 100, 3), samples)
        samples = [(index, 100) for index in range(13)]
        self.assertIsNot(reduce_line(samples, 0, 100, 3), samples)

    def test_equal_extrema_keep_the_first_observation_and_deduplicate_points(self):
        samples = [(0, 5), (1, 1), (2, 10), (3, 1), (4, 10), (4, 10), (8, 5)]
        self.assertEqual(reduce_line(samples, 0, 100, 1),
                         [(0, 5), (1, 1), (2, 10), (8, 5)])

    def test_adjacent_floats_and_repeated_times_match_original_pixel_assignment(self):
        start, end, width = BASE + .125, BASE + 86400.375, 19
        samples = [(start, 100)]
        for column in range(1, width):
            boundary = start + (end - start) * column / width
            samples.extend(((math.nextafter(boundary, -math.inf), 100 + column),
                            (boundary, 20 + column), (boundary, 200 + column),
                            (boundary, 200 + column),
                            (math.nextafter(boundary, math.inf), 50 + column)))
        samples.append((end, 100))
        self.assertGreater(len(samples), width * 4)
        self.assertEqual(reduce_line(samples, start, end, width),
                         reference_reduce_line(samples, start, end, width))

    def test_dense_inputs_match_original_and_keep_the_pixel_budget(self):
        randomizer = random.Random(31415)
        for count in (1441, 43201):
            samples = [(BASE + randomizer.randrange(count) * 60, randomizer.randrange(1, 200))
                       for _ in range(count)]
            low = (samples[100][0], 0.5)
            high = (samples[200][0], 99999)
            samples[100], samples[200] = low, high
            samples.sort()
            for width in (1, 17, 857):
                with self.subTest(count=count, width=width):
                    start, end = samples[0][0], samples[-1][0]
                    actual = reduce_line(samples, start, end, width)
                    self.assertEqual(actual, reference_reduce_line(samples, start, end, width))
                    self.assertLessEqual(len(actual), width * 4 + 4)
                    self.assertIn(low, actual)
                    self.assertIn(high, actual)
                    self.assertEqual(actual[0], samples[0])
                    self.assertEqual(actual[-1], samples[-1])


class ChartDataTests(unittest.TestCase):
    def chart(self, rows):
        chart = MarketChart.__new__(MarketChart)
        chart.samples, chart._times, chart._bars = [], [], []
        chart._candle_cache, chart._bar_times = {}, []
        chart.mode, chart.period, chart.interval = "蜡烛 K 线", None, 1800
        chart.viewport = ChartViewport(1, 1801)
        chart.schedule_redraw = Mock()
        chart.set_samples(rows)
        return chart

    def test_partial_candles_keep_full_bucket_extrema_and_inclusive_observations(self):
        at = BASE // 1800 * 1800
        chart = self.chart([{"at": at + seconds, "price": price} for seconds, price in
                            ((120, 100), (600, 10), (1200, 170), (1900, 80), (2100, 130), (10800, 95))])
        bars, visible = chart._visible_data(1800, at + 500, at + 1900)
        self.assertEqual([(bar["open"], bar["high"], bar["low"], bar["close"], bar["count"]) for bar in bars],
                         [(100, 170, 10, 170, 3), (80, 130, 80, 130, 2)])
        self.assertEqual(visible, [(at + 600, 10), (at + 1200, 170), (at + 1900, 80)])
        bars, visible = chart._visible_data(1800, at + 1200, at + 1900)
        self.assertEqual(len(bars), 2)
        self.assertEqual(visible, [(at + 1200, 170), (at + 1900, 80)])
        self.assertEqual(chart._visible_data(1800, at + 2200, at + 10799), ([], []))

    def test_line_boundaries_keep_normalisation_and_missing_quote_contract(self):
        chart = self.chart([{"at": BASE + 60, "price": 20}, {"at": BASE, "price": 10},
                            {"at": BASE + 60, "price": 30}, {"at": BASE + 120, "price": None},
                            {"at": BASE + 180, "price": 0}, {"at": BASE + 86400, "price": 40}])
        chart._visible_data(1800, BASE, BASE + 60)
        chart.mode = "折线面积"
        self.assertEqual(chart._visible_data(1800, BASE, BASE + 60), ([], [(BASE, 10), (BASE + 60, 30)]))
        self.assertEqual(chart._bars, [])
        self.assertEqual(chart._visible_data(1800, BASE + 61, BASE + 86399), ([], []))

    def test_period_and_mode_changes_reuse_only_matching_data_and_bound_memory(self):
        chart = self.chart([{"at": BASE + index * 600, "price": 100 + index} for index in range(12)])
        with patch('wow_auction.ui.auction_market_ui.aggregate_candles', wraps=aggregate_candles) as aggregate:
            original, _ = chart._visible_data(1800, BASE, BASE + 7200)
            chart._visible_data(3600, BASE, BASE + 7200)
            chart.mode = "折线面积"
            chart._visible_data(1800, BASE, BASE + 7200)
            chart.mode = "蜡烛 K 线"
            restored, _ = chart._visible_data(1800, BASE, BASE + 7200)
            self.assertEqual(restored, original)
            self.assertEqual(aggregate.call_count, 2)
            for period in (14400, 86400, 60, 120, 240, 480):
                chart._visible_data(period, BASE, BASE + 7200)
                self.assertLessEqual(len(chart._candle_cache), 4)
            chart._visible_data(1800, BASE, BASE + 7200)
            self.assertEqual(sum(bar["count"] for bar in chart._bars), 12)

    def test_replacement_with_same_times_changes_quotes_and_empty_data_clears_bars(self):
        chart = self.chart([{"at": BASE, "price": 100}, {"at": BASE + 60, "price": 200}])
        chart._visible_data(1800, BASE, BASE + 60)
        chart.set_samples([{"at": BASE, "price": 300}, {"at": BASE + 60, "price": 400}])
        bars, _ = chart._visible_data(1800, BASE, BASE + 60)
        self.assertEqual((bars[0]["open"], bars[0]["close"], bars[0]["low"], bars[0]["high"]), (300, 400, 300, 400))
        chart.set_samples([])
        self.assertEqual(chart._bars, [])
        self.assertEqual(chart._bar_times, [])
        self.assertEqual(chart._visible_data(1800, BASE, BASE + 60), ([], []))

    def test_cache_changes_preserve_zoom_and_full_history_reset(self):
        rows = [{"at": BASE + index * 1800, "price": 100 + index} for index in range(1441)]
        chart = self.chart(rows)
        chart.viewport.zoom(.4, 3)
        zoom = chart.viewport.start, chart.viewport.end
        chart._visible_data(1800, *zoom)
        chart.set_samples(rows + [{"at": rows[-1]["at"] + 1800, "price": 5000}], reset=False)
        self.assertEqual((chart.viewport.start, chart.viewport.end), zoom)
        chart.show_range()
        self.assertEqual((chart.viewport.start, chart.viewport.end), chart.viewport.bounds)
        bars, visible = chart._visible_data(1800, *chart.viewport.bounds)
        self.assertEqual(len(visible), 1442)
        self.assertEqual(sum(bar["count"] for bar in bars), 1442)

    def test_dense_line_draw_calls_keep_original_coordinates_and_missing_sample_gaps(self):
        rows = [{"at": BASE + index * 60 + (86400 if index >= 2200 else 0),
                 "price": 100 + index % 101} for index in range(4400)]
        chart = self.chart(rows)
        chart.mode, chart._visible = "折线面积", True
        chart.money = str
        chart.winfo_width, chart.winfo_height = Mock(return_value=300), Mock(return_value=270)
        chart.delete, chart._draw_hover = Mock(), Mock()
        calls = []
        for name in ("create_line", "create_text", "create_polygon", "create_oval", "create_rectangle"):
            setattr(chart, name, lambda *args, _name=name, **kwargs: calls.append((_name, args, kwargs)))
        with patch('wow_auction.ui.auction_market_ui.reduce_line', side_effect=reference_reduce_line):
            chart.redraw()
        expected = list(calls)
        calls.clear()
        with patch('wow_auction.ui.auction_market_ui.reduce_line', wraps=reduce_line) as reducer:
            chart.redraw()
        self.assertEqual(reducer.call_count, 2)
        self.assertEqual(calls, expected)
        self.assertEqual(sum(name == "create_polygon" for name, _, _ in calls), 2)


class FakeStore:
    def __init__(self):
        self.calls, self.threads = [], []
        self.saved_settings = {"enabled": False, "intervalMinutes": 45}
        self.favorite_items = {index: f"测试物品 {index}" for index in range(1, 82)}
        self.rows = [{"at": BASE + index * 1800, "price": 10000 + index * 17 % 3000}
                     for index in range(1440)]

    def _record(self, *args):
        self.calls.append(args)
        self.threads.append(threading.get_ident())

    def markets(self):
        self._record("markets")
        return [{"marketKey": "fake-market", "marketLabel": "测试市场", "lastCapture": BASE}]

    def settings(self):
        self._record("settings")
        return dict(self.saved_settings)

    def search(self, market_key, query="", offset=0, limit=50):
        self._record("search", query, offset, limit)
        rows = [{"itemId": index, "name": f"测试物品 {index}", "price": 10000 + index, "observedAt": BASE}
                for index in range(1, 82)]
        rows = [row for row in rows if query in str(row["itemId"]) or query in row["name"]]
        return {"items": rows[offset:offset + limit], "total": len(rows)}

    def favorites(self, market_key, offset=0, limit=30):
        self._record("favorites", market_key, offset, limit)
        rows = [{"itemId": item_id, "name": name,
                 "price": 10000 + item_id if market_key and item_id <= 81 else None,
                 "at": BASE if market_key and item_id <= 81 else None}
                for item_id, name in sorted(self.favorite_items.items())]
        return {"items": rows[offset:offset + limit], "total": len(rows)}

    def is_favorite(self, item_id):
        self._record("is_favorite", item_id)
        return item_id in self.favorite_items

    def set_favorite(self, item_id, name, enabled):
        self._record("set_favorite", item_id, name, enabled)
        if enabled:
            self.favorite_items[item_id] = name
        else:
            self.favorite_items.pop(item_id, None)
        return {"itemId": item_id, "favorite": enabled}

    def history(self, market_key, item_id):
        self._record("history", item_id)
        if item_id > 81:
            return []
        return [{**row, "price": row["price"] + item_id} for row in self.rows]

    def history_page(self, market_key, item_id, offset=0, limit=50):
        self._record("history_page", item_id, offset, limit)
        if item_id > 81:
            return {"items": [], "total": 0}
        return {"items": [{**row, "price": row["price"] + item_id} for row in self.rows[offset:offset + limit]],
                "total": len(self.rows)}


class FakeController:
    def __init__(self, store=None):
        self.store = store
        self.status = {"state": "ah_closed", "message": "等待打开游戏拍卖行。", "revision": 0}
        self.commands = []

    def market_status(self):
        return dict(self.status)

    def configure_market(self, enabled, interval_minutes):
        self.commands.append(("configure", enabled, interval_minutes))
        if self.store is not None:
            self.store.saved_settings = {"enabled": enabled, "intervalMinutes": interval_minutes}

    def request_market_scan(self):
        self.commands.append(("scan",))

    def cancel_market_scan(self):
        self.commands.append(("stop",))


class StatusTests(unittest.TestCase):
    def render(self, **status):
        controller = FakeController()
        controller.status.update(status)
        page = SimpleNamespace(_closed=False, controller=controller, status_var=Mock(),
                               stop_button=Mock(), scan_button=Mock(), _revision=0, _reload=Mock())
        with patch('wow_auction.ui.auction_market_ui.time.time', return_value=BASE):
            AuctionMarketPage.refresh_status(page)
        page._reload.assert_not_called()
        return page.status_var.set.call_args.args[0]

    def test_first_capture_rejects_epoch_invalid_and_expired_due_times(self):
        for due in (None, 0, 1800, BASE - 1, BASE, True, "bad", float("nan"), float("inf")):
            with self.subTest(nextDue=due):
                text = self.render(state="waiting_ah", lastCapture=0, nextDue=due)
                self.assertIn("等待首次采集", text)
                self.assertNotIn("下次", text)
                self.assertNotIn("01-01 08:30", text)

    def test_future_schedule_and_retry_times_are_displayed(self):
        for state, label in (("complete", "下次"), ("error", "重试"), ("cooldown", "重试")):
            with self.subTest(state=state):
                text = self.render(state=state, lastCapture=BASE - 60, nextDue=BASE + 60)
                self.assertIn(f"最近完整入库 {date_text(BASE - 60)}", text)
                self.assertIn(f"{label} {date_text(BASE + 60)}", text)
        self.assertIn("下次", self.render(state="waiting_ah", nextDue=BASE + 60))

    def test_idle_schedule_does_not_report_a_closed_auction_house(self):
        status = dict(state="idle", message="", lastCapture=BASE - 60, nextDue=BASE + 60)
        self.assertIn("等待下一次采集", self.render(enabled=True, **status))
        self.assertIn("自动采集已关闭", self.render(enabled=False, **status))

    def test_stopped_disabled_paused_and_active_states_hide_schedule(self):
        for state in ("disabled", "stopped", "paused", "queued", "scanning", "transferring", "releasing", "saving"):
            with self.subTest(state=state):
                text = self.render(state=state, lastCapture=0, nextDue=BASE + 60)
                self.assertNotIn("下次", text)
                self.assertNotIn("等待首次采集", text)
        self.assertNotIn("下次", self.render(state="waiting_ah", enabled=False, nextDue=BASE + 60))

    def test_expired_schedule_keeps_previous_capture_without_false_next_time(self):
        text = self.render(state="complete", lastCapture=BASE - 60, nextDue=BASE - 1)
        self.assertIn("最近完整入库", text)
        self.assertNotIn("下次", text)
        self.assertNotIn("等待首次采集", text)


@unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "set WAA_UI_TEST_ROOT for isolated Tk checks")
class HiddenTkTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        self.root = tk.Tk()
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda *error: self.errors.append(error)
        self.store = FakeStore()
        self.controller = FakeController(self.store)
        self.page = AuctionMarketPage(self.root, self.store, self.controller)
        self.page.pack(fill="both", expand=True)
        self.addCleanup(self._close)
        self.pump(lambda: len(self.page.chart.samples) == 1440)

    def _close(self):
        self.page.close()
        self.page._reader.thread.join(2)
        self.root.destroy()
        self.assertFalse(self.page.reader_alive)
        self.assertEqual(self.errors, [])

    def pump(self, predicate, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                self.assertEqual(self.errors, [])
                return
            time.sleep(.01)
        self.fail("asynchronous UI result did not arrive")

    def test_initial_settings_full_history_and_two_real_pagers(self):
        self.assertFalse(self.page.enabled_var.get())
        self.assertEqual(self.page.interval_var.get(), "45")
        self.assertEqual(len(self.page.catalog.get_children()), PAGE_SIZE)
        self.assertEqual(len(self.page.history_table.get_children()), HISTORY_PAGE_SIZE)
        view = self.page.chart.viewport
        self.assertEqual((view.start, view.end), view.bounds)
        self.assertLess(view.start, BASE)
        self.assertGreater(view.end, self.store.rows[-1]["at"])
        self.assertTrue(all(thread != threading.get_ident() for thread in self.store.threads))
        self.page._catalog_page(1)
        self.pump(lambda: self.page.catalog.get_children()[0] == "31")
        self.page._history_page(1)
        self.pump(lambda: self.page.history_table.item("0", "values")[0] == date_text(BASE + 50 * 1800, True))
        self.assertEqual(len(self.page.chart.samples), 1440)
        self.assertEqual(self.page._history_offset, HISTORY_PAGE_SIZE)

    def test_search_uses_id_or_game_name_without_replacing_favorites(self):
        self.page._catalog_page(1)
        self.pump(lambda: self.page.catalog.get_children()[0] == "31")
        favorites = self.page.catalog.get_children()
        self.page.search_var.set("测试物品 81")
        self.page._search_now()
        self.pump(lambda: self.page.search_results.get_children() == ("81",))
        self.assertEqual(self.page._search_total, 1)
        self.assertEqual(self.page.catalog.get_children(), favorites)
        self.assertEqual(self.page._catalog_offset, PAGE_SIZE)
        self.page.search_results.selection_set("81")
        self.page._search_item_changed()
        self.pump(lambda: self.page._selected_id == 81 and self.page.chart.samples and self.page.chart.samples[0][1] == 10081)
        self.assertEqual(self.page.chart.viewport.start, self.page.chart.viewport.bounds[0])

    def test_all_search_results_remain_reachable_through_separate_pager(self):
        self.page._search_now()
        self.pump(lambda: len(self.page.search_results.get_children()) == PAGE_SIZE)
        reached = list(self.page.search_results.get_children())
        for first_id in ("31", "61"):
            self.page._search_page(1)
            self.pump(lambda: self.page.search_results.get_children()[0] == first_id)
            reached.extend(self.page.search_results.get_children())
        self.assertEqual(reached, [str(item_id) for item_id in range(1, 82)])
        self.assertTrue(self.page._search_next.instate(["disabled"]))
        self.assertEqual(self.page._catalog_offset, 0)
        self.page._hide_search()
        self.assertFalse(self.page._search_visible)
        self.assertEqual(self.page._search_panel.grid_info(), {})

    def test_remove_current_favorite_keeps_chart_then_search_can_add_it_back(self):
        self.pump(lambda: self.page._favorite_state is True)
        self.page.chart.viewport.zoom(.4, 3)
        before = self.page.chart.viewport.start, self.page.chart.viewport.end
        samples = list(self.page.chart.samples)
        self.page._toggle_favorite()
        self.page._toggle_favorite()
        self.assertTrue(self.page.favorite_button.instate(["disabled"]))
        self.pump(lambda: self.page._favorite_state is False and "1" not in self.page.catalog.get_children())
        self.assertEqual(self.page._selected_id, 1)
        self.assertEqual(self.page.chart.samples, samples)
        self.assertEqual((self.page.chart.viewport.start, self.page.chart.viewport.end), before)
        self.assertEqual(self.page.favorite_var.get(), "☆ 收藏")
        self.page.search_var.set("测试物品 1")
        self.page._search_now()
        self.pump(lambda: "1" in self.page.search_results.get_children())
        self.page.search_results.selection_set("1")
        self.page._search_item_changed()
        self.page._toggle_favorite()
        self.pump(lambda: self.page._favorite_state is True and "1" in self.page.catalog.get_children())
        self.assertEqual(self.page.favorite_var.get(), "★ 已收藏")
        self.assertEqual([call for call in self.store.calls if call[0] == "set_favorite"],
                         [("set_favorite", 1, "测试物品 1", False), ("set_favorite", 1, "测试物品 1", True)])
        self.assertTrue(all(thread != threading.get_ident() for thread in self.store.threads))

    def test_delayed_favorite_write_and_read_cannot_change_new_item_button(self):
        entered, release = threading.Event(), threading.Event()
        original = self.store.set_favorite
        def blocked(item_id, name, enabled):
            entered.set()
            release.wait(3)
            return original(item_id, name, enabled)
        self.store.set_favorite = blocked
        try:
            self.page._toggle_favorite()
            self.assertTrue(entered.wait(1))
            self.page.catalog.selection_set("2")
            self.page._item_changed()
            self.page._apply_favorite({"itemId": 1, "favorite": False})
            self.assertIsNone(self.page._favorite_state)
            self.root.update()
            self.assertEqual(self.page._selected_id, 2)
            release.set()
            self.pump(lambda: self.page._selected_id == 2 and self.page._favorite_state is True
                      and "1" not in self.page.catalog.get_children())
            self.assertEqual(self.page.favorite_var.get(), "★ 已收藏")
            self.assertTrue(self.page.favorite_button.instate(["!disabled"]))
            self.assertIn(2, self.store.favorite_items)
        finally:
            release.set()

    def test_failed_favorite_write_keeps_saved_state_and_allows_retry(self):
        original = self.store.set_favorite
        self.store.set_favorite = Mock(side_effect=OSError("unavailable"))
        self.page._toggle_favorite()
        self.pump(lambda: not self.page._favorite_pending and self.page._favorite_state is True
                  and self.page.favorite_button.instate(["!disabled"]))
        self.assertIn("收藏未保存", self.page.feedback_var.get())
        self.assertIn(1, self.store.favorite_items)
        self.store.set_favorite = original
        self.page._toggle_favorite()
        self.pump(lambda: self.page._favorite_state is False and "1" not in self.page.catalog.get_children())

    def test_close_drops_queued_reads_but_finishes_favorite_behind_slow_history(self):
        entered, release = threading.Event(), threading.Event()
        original = self.store.history
        queued_read = Mock(return_value={"items": [], "total": 0})
        def blocked(market_key, item_id):
            entered.set()
            release.wait(3)
            return original(market_key, item_id)
        self.store.history = blocked
        try:
            self.page._query_history()
            self.assertTrue(entered.wait(1))
            self.page._submit("history_page", queued_read)
            self.page._toggle_favorite()
            self.assertIn(1, self.store.favorite_items)
            self.page.close()
            self.assertTrue(self.page.reader_alive)
            release.set()
            self.page._reader.thread.join(2)
            self.assertFalse(self.page.reader_alive)
            self.assertNotIn(1, self.store.favorite_items)
            queued_read.assert_not_called()
            self.assertEqual([call for call in self.store.calls if call[0] == "set_favorite"],
                             [("set_favorite", 1, "测试物品 1", False)])
            self.assertTrue(all(thread != threading.get_ident() for thread in self.store.threads))
        finally:
            release.set()

    def _replace_page(self, store):
        self.page.close()
        self.page._reader.thread.join(2)
        self.page.destroy()
        self.store = store
        self.page = AuctionMarketPage(self.root, self.store, self.controller)
        self.page.pack(fill="both", expand=True)
        self.pump(lambda: self.page._metadata_loaded and self.page._generations.get("catalog", 0) > 0
                  and any(call[0] == "favorites" for call in store.calls)
                  and self.page._reader.results.empty())

    def test_empty_favorites_invite_search_and_unknown_history_has_no_price(self):
        store = FakeStore()
        store.favorite_items = {}
        self._replace_page(store)
        self.pump(lambda: bool(self.page._catalog_empty.grid_info()))
        self.assertIsNone(self.page._selected_id)
        self.assertEqual(self.page.chart.samples, [])
        self.assertIn("先搜索", self.page._catalog_empty.cget("text"))
        store.favorite_items[999] = "尚无行情的收藏"
        self.page._query_catalog()
        self.pump(lambda: self.page._selected_id == 999 and "暂无采样" in self.page.stats_var.get())
        self.assertEqual(self.page.catalog.item("999", "values")[2], "暂无行情")
        self.assertEqual(self.page.chart.samples, [])
        self.assertEqual(self.page.history_table.get_children(), ())

    def test_favorites_survive_absence_of_any_market(self):
        store = FakeStore()
        store.favorite_items = {999: "保留的收藏"}
        store.markets = lambda: []
        self._replace_page(store)
        self.pump(lambda: self.page._selected_id == 999 and self.page._favorite_state is True)
        self.assertIn("暂无所选市场行情", self.page.stats_var.get())
        self.assertEqual(self.page.catalog.item("999", "values")[2], "暂无行情")
        self.assertEqual(self.page.chart.samples, [])
        self.page._toggle_favorite()
        self.pump(lambda: self.page._catalog_total == 0 and self.page._favorite_state is False)
        self.assertEqual(self.page._selected_id, 999)

    def test_stale_item_response_cannot_replace_current_chart(self):
        generation = self.page._generations["history"]
        self.page.catalog.selection_set("2")
        self.page._item_changed()
        self.page._reader.results.put(("history", generation, {"rows": [{"at": BASE, "price": 999}], "reset": True}, None))
        self.pump(lambda: len(self.page.chart.samples) == 1440 and self.page.chart.samples[0][1] == 10002)
        self.assertEqual(self.page._selected_id, 2)

    def test_status_poll_is_memory_only_and_revision_refresh_preserves_zoom(self):
        self.page.refresh_status()
        self.pump(lambda: self.page._reader.results.empty())
        time.sleep(.08)
        self.root.update()
        calls = len(self.store.calls)
        for _ in range(30):
            self.page.refresh_status()
        self.root.update()
        self.assertEqual(len(self.store.calls), calls)
        self.assertIn("拍卖行", self.page.status_var.get())
        self.page.chart.viewport.zoom(.4, 3)
        before = self.page.chart.viewport.start, self.page.chart.viewport.end
        self.controller.status.update(revision=1, state="transferring", progress={"page": 2, "totalPages": 10, "rows": 100})
        self.page.refresh_status()
        self.pump(lambda: len(self.store.calls) > calls and self.page._reader.results.empty())
        self.assertEqual((self.page.chart.viewport.start, self.page.chart.viewport.end), before)
        self.assertIn("2 / 10", self.page.status_var.get())

    def test_controls_validate_without_issuing_commands_for_bad_input(self):
        self.page.interval_var.set("0")
        self.page._save_settings()
        self.assertEqual(self.controller.commands, [])
        self.page.interval_var.set("10080")
        self.page.enabled_var.set(True)
        self.page._save_settings()
        self.pump(lambda: self.controller.commands == [("configure", True, 10080)])
        self.page._scan()
        self.page._stop()
        self.assertEqual(self.controller.commands, [("configure", True, 10080), ("scan",), ("stop",)])

    def test_line_candles_hover_zoom_pan_single_point_and_missing_gap(self):
        chart = self.page.chart
        chart.redraw()
        plot = chart._plot
        event = SimpleNamespace(x=(plot[0] + plot[2]) / 2, y=(plot[1] + plot[3]) / 2, delta=120)
        original = chart.viewport.start, chart.viewport.end
        chart.interaction.wheel(event)
        chart.redraw()
        self.assertLess(chart.viewport.end - chart.viewport.start, original[1] - original[0])
        chart.interaction.press(event)
        chart.interaction.motion(SimpleNamespace(x=event.x + 10, y=event.y))
        chart.interaction.release(event)
        chart._hover(event)
        self.assertTrue(chart.find_withtag("hover"))
        self.page.mode_var.set("蜡烛 K 线")
        self.page.period_var.set("4 小时")
        self.page._chart_options()
        chart.redraw()
        self.assertEqual(chart._display_period, 14400)
        self.assertTrue(chart._bars)
        chart.set_samples([{"at": BASE, "price": 12345}])
        chart.redraw()
        self.assertGreater(chart.viewport.end - chart.viewport.start, 0)
        chart.mode = "折线面积"
        chart.set_samples([{"at": BASE, "price": 12345}, {"at": BASE + 86400, "price": 10000}])
        chart.redraw()
        self.assertEqual(sum(chart.type(item) == "polygon" for item in chart.find_all()), 0)

    def test_chart_accepts_integer_only_money_formatter(self):
        def formatter(value):
            self.assertIs(type(value), int)
            self.assertLessEqual(value, 10**15)
            return str(value)
        chart = MarketChart(self.root, formatter)
        try:
            chart.set_samples([{"at": BASE, "price": 10**15}])
            chart.redraw()
            self.assertTrue(chart.find_all())
        finally:
            chart.close()
            chart.destroy()

    def test_cached_candle_hover_finds_quotes_and_reports_empty_buckets(self):
        chart = self.page.chart
        at = BASE // 1800 * 1800
        chart.mode, chart.period = "蜡烛 K 线", 1800
        chart.set_samples([{"at": at + 60, "price": 100}, {"at": at + 3600, "price": 200}])
        chart.redraw()
        middle_y = (chart._plot[1] + chart._plot[3]) / 2
        for seconds, expected in ((60, "1 次采样"), (1900, "此时间段没有采样"), (3600, "1 次采样")):
            chart._hover(SimpleNamespace(x=chart._x(at + seconds), y=middle_y))
            labels = [chart.itemcget(item, "text") for item in chart.find_withtag("hover")
                      if chart.type(item) == "text"]
            self.assertEqual(len(labels), 1)
            self.assertIn(expected, labels[0])
        chart.mode = "折线面积"
        chart.redraw()
        self.assertEqual(chart._bars, [])
        chart.mode = "蜡烛 K 线"
        chart.period = 3600
        chart.redraw()
        chart._hover(SimpleNamespace(x=chart._x(at + 3600), y=middle_y))
        self.assertTrue(chart.find_withtag("hover"))

    def test_chart_close_cancels_both_pending_drawing_callbacks(self):
        chart = MarketChart(self.root)
        chart.set_samples([{"at": BASE, "price": 100}])
        chart.interaction.schedule()
        callbacks = chart._redraw_id, chart.interaction.pending
        self.assertTrue(all(callbacks))
        chart.close()
        scheduled = self.root.tk.call("after", "info")
        self.assertTrue(all(callback not in scheduled for callback in callbacks))
        chart.destroy()
        self.root.update()
        self.assertEqual(self.errors, [])

    def test_small_window_wraps_controls_and_scroll_reaches_bottom(self):
        self.root.attributes("-alpha", 0)
        self.root.deiconify()
        try:
            for width, height in ((1120, 730), (760, 450)):
                self.root.geometry(f"{width}x{height}+0+0")
                self.root.update()
                canvas = self.page._scroll_canvas
                self.assertGreater(self.page.chart.winfo_width(), 250)
                self.assertGreaterEqual(self.page.chart.winfo_height(), 160)
                self.assertEqual(self.page._search_label.grid_info()["row"], 1 if width < 900 else 0)
                canvas.yview_moveto(1)
                self.root.update()
                self.assertLessEqual(self.page._history_next.winfo_rooty() + self.page._history_next.winfo_height(),
                                     canvas.winfo_rooty() + canvas.winfo_height() + 2)
                canvas.yview_moveto(0)
        finally:
            self.root.withdraw()

    def test_scan_and_stop_controls_follow_service_states(self):
        for state in ("queued", "scanning", "transferring", "saving"):
            self.controller.status.update(state=state)
            self.page.refresh_status()
            self.assertTrue(self.page.scan_button.instate(["disabled"]))
            self.assertTrue(self.page.stop_button.instate(["!disabled"]))
        for state in ("waiting_helper", "waiting_ah"):
            self.controller.status.update(state=state)
            self.page.refresh_status()
            self.assertTrue(self.page.stop_button.instate(["!disabled"]))
        self.controller.status.update(state="waiting_ui")
        self.page.refresh_status()
        self.assertTrue(self.page.stop_button.instate(["disabled"]))
        self.controller.status.update(state="releasing")
        self.page.refresh_status()
        self.assertTrue(self.page.scan_button.instate(["disabled"]))
        self.assertTrue(self.page.stop_button.instate(["disabled"]))


if __name__ == "__main__":
    unittest.main()
