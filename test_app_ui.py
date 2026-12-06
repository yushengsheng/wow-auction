"""UI safety checks, plus opt-in transparent Tk layout checks using a fake driver."""
from dataclasses import asdict
from datetime import datetime
from types import SimpleNamespace
from pathlib import Path
import gc
import os
import queue
import threading
import unittest
import weakref
from unittest.mock import Mock, patch

import app_ui
import desktop


class Var:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value


class DisplayTests(unittest.TestCase):
    def test_rule_progress_counts_actual_sales_and_current_limit(self):
        rule = desktop.Rule(3371, buyCap=5)
        snapshot = {"runId": "r1", "ruleProgress": {"runId": "r1", "items": {
            "3371": {"bought": 3, "buyCap": 2, "sold": 8, "listed": 12, "uncertain": False}}},
            "items": [{"id": 3371, "bought": 99, "sold": 500}]}
        self.assertEqual(app_ui.rule_progress_text(rule, snapshot), ("3 / 5", "8 / 12"))
        snapshot["ruleProgress"]["items"]["3371"]["uncertain"] = True
        self.assertEqual(app_ui.rule_progress_text(rule, snapshot)[1], "≥8 / 12")

    def test_rule_progress_does_not_use_old_run_or_unknown_as_zero(self):
        rule = desktop.Rule(3371, buyCap=5)
        self.assertEqual(app_ui.rule_progress_text(rule, {}), ("— / 5", "— / —"))
        snapshot = {"runId": "new", "ruleProgress": {"runId": "old", "items": {
            "3371": {"bought": 3, "sold": 8, "listed": 12}}}}
        self.assertEqual(app_ui.rule_progress_text(rule, snapshot), ("— / 5", "— / —"))
        snapshot["ruleProgress"]["runId"] = "new"
        snapshot["ruleProgress"]["items"]["3371"] = {"bought": True, "sold": None, "listed": 0}
        self.assertEqual(app_ui.rule_progress_text(rule, snapshot), ("— / 5", "— / 0"))

    def test_seller_counts_distinguish_lower_bound_from_exact(self):
        self.assertEqual(app_ui.seller_count_text({"priceSellers": 2, "sellerCountKnown": True}), "2人")
        item = {"priceSellers": 0, "sellerCountKnown": False, "priceSellersLowerBound": 2}
        self.assertEqual(app_ui.seller_count_text(item), "≥2人")
        self.assertFalse(item["sellerCountKnown"])
        self.assertEqual(item["priceSellers"], 0)
        self.assertEqual(app_ui.seller_count_text({"priceSellers": 20, "sellerCountKnown": False}), "待核实")
        self.assertEqual(app_ui.seller_count_text({"priceSellersLowerBound": True}), "待核实")

    def test_market_snapshot_displays_bound_without_changing_precision_flags(self):
        app = object.__new__(app_ui.App)
        app.core = desktop
        app.update_names, app._refresh_metrics, app._refresh_rule_hint, app._fit_columns = Mock(), Mock(), Mock(), Mock()
        app.market, app.tabs = Mock(), Mock()
        app.market.get_children.return_value = []
        app.tabs.select.return_value = "market"
        app.history_panel, app.accounting_panel, app._history_signature = "history", "accounting", None
        item = {"id": 3372, "name": "铅瓶", "price": 60, "rawPrice": 60, "available": 50,
                "owned": 0, "bag": 5, "bought": 0, "sold": 0,
                "priceSellers": 0, "priceSellersLowerBound": 2, "sellerCountKnown": False}
        app._snapshot({"items": [item]})
        self.assertEqual(app.market.insert.call_args.kwargs["values"][4], "≥2人")
        self.assertFalse(app._latest_snapshot["items"][0]["sellerCountKnown"])
        self.assertEqual(app._latest_snapshot["items"][0]["priceSellers"], 0)

    def test_strategy_text_uses_per_round_rule_and_unknown_evidence(self):
        self.assertEqual(app_ui.strategy_rule_text(desktop.Rule(3371)), "☐ 周期跟挂 · 售完补货")
        self.assertEqual(app_ui.strategy_rule_text(desktop.Rule(3372, strategyEnabled=True, strategyThreshold=50)),
                         "✔ 周期跟挂 · 售完补货")
        self.assertEqual(app_ui.ahead_quantity_text({"owned": 18, "aheadQuantity": 0, "aheadQuantityKnown": True}), "0 个")
        self.assertEqual(app_ui.ahead_quantity_text({"owned": 18, "aheadQuantity": 50}), "待核实")
        self.assertEqual(app_ui.ahead_quantity_text({"owned": 0, "aheadQuantityKnown": True}), "无本人挂单")
        self.assertIn("证据不足", app_ui.strategy_state_text({"strategyState": "unknown"}))
        self.assertEqual(app_ui.strategy_state_text({"strategyState": "wait_sellout"}), "当前领先，等待下轮")
        self.assertEqual(app_ui.strategy_state_text({"strategyState": "wait_interval"}), "本轮已挂，等待下次查价")
        self.assertEqual(app_ui.strategy_state_text({"strategyState": "follow_lower"}), "市价降低，跟挂一批")
        self.assertEqual(app_ui.strategy_state_text({"strategyState": "limit"}), "当前条件不允许上架")

    def test_strategy_reason_explains_the_actual_wait_and_keeps_old_snapshots(self):
        self.assertEqual(app_ui.strategy_state_text({"strategyState": "unknown",
                         "strategyReason": "自有数量与市场不同步，稍后补查"}),
                         "自有数量与市场不同步，稍后补查")
        self.assertEqual(app_ui.strategy_state_text({"strategyState": "first_batch",
                         "strategyReason": "已确认售完，准备补一批"}), "已确认售完，准备补一批")
        self.assertIn("证据不足", app_ui.strategy_state_text({"strategyState": "unknown", "strategyReason": ""}))
        self.assertIn("证据不足", app_ui.strategy_state_text({"strategyState": "unknown", "strategyReason": None}))

    def test_buy_conditions_show_disabled_quantity_and_budget_blockers_together(self):
        rule = desktop.Rule(3371, buyEnabled=False, buyMax=20, buyBatch=2, buyCap=2)
        item = {"complete": True, "kind": "commodity", "rawPrice": 19, "bought": 9, "runBought": 2}
        text = app_ui.rule_condition_text(rule, item, 40, 40)
        for reason in ("未勾选买入", "本轮预算为 0 或已用完", "本轮数量已达上限", "已买 2 / 上限 2"):
            self.assertIn(reason, text)
        self.assertEqual(rule.buyCap, 2)
        self.assertEqual(item["bought"], 9)

    def test_historical_purchases_do_not_exhaust_a_new_run(self):
        rule = desktop.Rule(3371, buyEnabled=True, buyMax=20, buyBatch=1, buyCap=2)
        item = {"complete": True, "kind": "commodity", "rawPrice": 19, "bought": 9}
        text = app_ui.rule_condition_text(rule, item, 40)
        self.assertNotIn("本轮数量已达上限", text)
        self.assertNotIn("本轮预算为 0 或已用完", text)
        self.assertIn("等待符合价格、数量与余额的挂单", text)

    def test_rule_conditions_explain_zero_price_and_batch_without_changing_rule(self):
        rule = desktop.Rule(3371)
        text = app_ui.rule_condition_text(rule, None, 100)
        self.assertIn("最高价为 0", text)
        self.assertIn("每批数量为 0", text)
        self.assertTrue(rule.buyEnabled)
        self.assertTrue(rule.sellEnabled)

    def test_rule_conditions_keep_buying_independent_from_effective_price_filter(self):
        rule = desktop.Rule(3371, buyMax=100, sellBatch=10, maxListed=20)
        item = {"complete": True, "kind": "commodity", "rawPrice": 15,
                "priceStatus": "filtered", "bag": 10, "owned": 0}
        text = app_ui.rule_condition_text(rule, item, 1000)
        self.assertIn("买入：等待符合价格", text)
        self.assertIn("卖出：有效市价未确认或被过滤", text)

    def test_rule_conditions_explain_budget_cap_inventory_and_floor(self):
        rule = desktop.Rule(3371, buyMax=20, sellBatch=10, maxListed=20, sellMin=25)
        item = {"complete": True, "kind": "commodity", "rawPrice": 15,
                "priceStatus": "valid", "price": 15, "bag": 10, "owned": 0}
        self.assertIn("本轮预算为 0 或已用完", app_ui.rule_condition_text(rule, item, 100, 100))
        self.assertIn("有效市价低于指定底价", app_ui.rule_condition_text(rule, item, 100))
        self.assertIn("本轮数量已达上限", app_ui.rule_condition_text(rule, {**item, "runBought": 1}, 100))
        self.assertIn("在售数量已达上限", app_ui.rule_condition_text(rule, {**item, "owned": 20}, 100))
        self.assertIn("背包没有此物品", app_ui.rule_condition_text(rule, {**item, "bag": 0}, 100))

    def test_workspace_layout_follows_selected_tab_and_refreshes_scroll_region(self):
        app = object.__new__(app_ui.App)
        app._closed = False
        app.tabs, app.workspace = Mock(), Mock()
        panel = Mock()
        panel.winfo_reqheight.return_value = 240
        app.tabs.nametowidget.return_value = panel
        app.workspace.canvas.bbox.return_value = (0, 0, 720, 840)
        app._sync_workspace_layout()
        app.tabs.configure.assert_called_once_with(height=240)
        app.workspace.canvas.configure.assert_called_once_with(scrollregion=(0, 0, 720, 840))

    def test_positions_do_not_invent_trade_queue_order(self):
        self.assertEqual(app_ui.position_text({}), "待核实")
        self.assertEqual(app_ui.position_text({"owned": 0}), "无在售")
        self.assertEqual(app_ui.position_text({"owned": 1, "ownRowRank": 1}), "待核实")
        self.assertEqual(app_ui.position_text({"owned": 1, "ownRowRankKnown": True, "ownRowRank": 3,
                                              "ownPriceRankKnown": True, "ownPriceRank": 2}),
                         "列表第 3 行 · 第 2 价位")

    def test_money_input_uses_three_integer_units(self):
        money = object.__new__(app_ui.MoneyInput)
        money.core = desktop
        money.values = [Var("12"), Var("34"), Var("56")]
        self.assertEqual(money.get(), 123456)
        money.values[1] = Var("100")
        with self.assertRaises(desktop.ValidationError):
            money.get()


def observation(at, price, **changes):
    return {"at": at, "price": price, "priceStatus": "valid", "valid": True,
            "complete": True, "filterEnabled": True, "sellerCountKnown": True,
            "priceSellers": 2, "minSellers": 2, "priceQuantity": 50, "minQuantity": 50, **changes}


class CandleTests(unittest.TestCase):
    def test_bucket_start_end_and_inclusive_window_end(self):
        points = [observation(0, 10), observation(179.99, 12), observation(180, 20), observation(360, 30)]
        candles = app_ui.build_candles(points, 0, 360, 180)
        self.assertEqual([c["at"] for c in candles], [0, 180, 360])
        self.assertEqual([c["samples"] for c in candles], [2, 1, 1])
        self.assertEqual((candles[0]["open"], candles[0]["close"]), (10, 12))
        self.assertEqual(candles[-1]["firstAt"], 360)

    def test_unsorted_input_has_real_open_high_low_close(self):
        points = [observation(120, 18), observation(20, 15), observation(40, 25), observation(90, 8)]
        candle = app_ui.build_candles(points, 0, 180, 180)[0]
        self.assertEqual((candle["open"], candle["high"], candle["low"], candle["close"]), (15, 25, 8, 18))
        self.assertEqual((candle["firstAt"], candle["lastAt"], candle["samples"]), (20, 120, 4))

    def test_equal_timestamps_preserve_observation_order(self):
        candle = app_ui.build_candles([observation(60, 5), observation(60, 9)], 0, 180, 180)[0]
        self.assertEqual((candle["open"], candle["close"]), (5, 9))

    def test_empty_invalid_bucket_is_a_real_gap(self):
        points = [observation(10, 15), observation(200, None, valid=False), observation(550, 16)]
        candles = app_ui.build_candles(points, 0, 720, 180)
        self.assertEqual([c["at"] for c in candles], [0, 540])
        self.assertEqual(len(candles), 2)

    def test_invalid_sample_in_bucket_does_not_become_zero(self):
        candle = app_ui.build_candles([observation(0, None), observation(20, 15), observation(40, 0)], 0, 180, 180)[0]
        self.assertEqual((candle["open"], candle["high"], candle["low"], candle["close"]), (15, 15, 15, 15))
        self.assertEqual((candle["samples"], candle["rejected"]), (1, 2))

    def test_missing_filter_or_validity_evidence_never_plots(self):
        for field in ("valid", "filterEnabled", "complete", "sellerCountKnown", "priceStatus"):
            with self.subTest(field=field):
                point = observation(10, 15)
                del point[field]
                self.assertEqual(app_ui.build_candles([point], 0, 180, 180), [])
                point[field] = False
                self.assertEqual(app_ui.build_candles([point], 0, 180, 180), [])

    def test_verified_threshold_equality_price_is_plotted(self):
        point = observation(10, 15, minSellers=2, priceSellers=2, minQuantity=50, priceQuantity=50)
        candle = app_ui.build_candles([point], 0, 180, 180)[0]
        self.assertEqual(candle["close"], 15)
        self.assertEqual(candle["samples"], 1)

    def test_reliable_lower_bound_is_valid_without_claiming_exact_count(self):
        point = observation(10, 15, sellerCountKnown=False, priceSellers=0, priceSellersLowerBound=2)
        candle = app_ui.build_candles([point], 0, 180, 180)[0]
        self.assertEqual(candle["close"], 15)
        self.assertFalse(point["sellerCountKnown"])
        self.assertEqual(point["priceSellers"], 0)
        self.assertEqual(point["priceSellersLowerBound"], 2)

    def test_lower_bound_must_meet_both_filters_and_keep_all_validity_evidence(self):
        base = observation(10, 15, sellerCountKnown=False, priceSellers=0, priceSellersLowerBound=2)
        for changes in ({"priceSellersLowerBound": 1}, {"priceQuantity": 49}, {"valid": False},
                        {"complete": False}, {"filterEnabled": False}, {"priceStatus": "unknown"},
                        {"priceSellersLowerBound": True}, {"priceSellersLowerBound": "2"},
                        {"priceSellersLowerBound": -1}, {"priceSellersLowerBound": 2.0}):
            with self.subTest(changes=changes):
                self.assertEqual(app_ui.build_candles([{**base, **changes}], 0, 180, 180), [])
        del base["valid"]
        self.assertEqual(app_ui.build_candles([base], 0, 180, 180), [])

    def test_zero_seller_threshold_still_requires_explicit_bound_evidence(self):
        point = observation(10, 15, sellerCountKnown=False, minSellers=0, priceSellersLowerBound=0)
        self.assertEqual(app_ui.build_candles([point], 0, 180, 180)[0]["close"], 15)
        del point["priceSellersLowerBound"]
        self.assertEqual(app_ui.build_candles([point], 0, 180, 180), [])

    def test_seller_bound_cannot_exceed_quantity_or_known_exact_count(self):
        for evidence in ({"sellerCountKnown": False, "priceSellersLowerBound": 2, "priceQuantity": 1},
                         {"sellerCountKnown": True, "priceSellers": 2, "priceQuantity": 1},
                         {"sellerCountKnown": True, "priceSellers": 2, "priceSellersLowerBound": 3},
                         {"sellerCountKnown": True, "priceSellers": 2, "priceSellersLowerBound": -1}):
            with self.subTest(evidence=evidence):
                point = observation(10, 15, minSellers=0, minQuantity=0, **evidence)
                self.assertEqual(app_ui.build_candles([point], 0, 180, 180), [])

    def test_old_invalid_records_are_not_upgraded_by_new_bound_support(self):
        point = observation(10, 15, sellerCountKnown=False, valid=False)
        self.assertEqual(app_ui.build_candles([point], 0, 180, 180), [])
        point["priceSellersLowerBound"] = 10
        self.assertEqual(app_ui.build_candles([point], 0, 180, 180), [])

    def test_invalid_types_and_nonfinite_timestamps_do_not_plot(self):
        points = [observation(0, price) for price in (True, 0, -1, 1.5, "15", None)]
        points += [observation(at, 15) for at in (float("nan"), float("inf"), True, "12")]
        self.assertEqual(app_ui.build_candles(points, 0, 180, 180), [])

    def test_window_start_and_end_filter_does_not_leak_outside_points(self):
        points = [observation(49.9, 1), observation(50, 10), observation(100, 20), observation(100.1, 999)]
        candle = app_ui.build_candles(points, 50, 100, 180)[0]
        self.assertEqual((candle["open"], candle["close"], candle["low"], candle["high"]), (10, 20, 10, 20))

    def test_empty_and_single_sample_need_no_synthetic_prices(self):
        self.assertEqual(app_ui.build_candles([], 0, 180, 180), [])
        candle = app_ui.build_candles([observation(50, 15)], 0, 180, 180)[0]
        self.assertEqual((candle["open"], candle["high"], candle["low"], candle["close"]), (15, 15, 15, 15))
        self.assertEqual(candle["samples"], 1)

    def test_period_validation(self):
        for value in (0, -1, True, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                app_ui.build_candles([], 0, 180, value)
        with self.assertRaises(ValueError):
            app_ui.build_candles([], 180, 0, 180)

    def test_automatic_period_targets_twenty_to_thirty_real_buckets(self):
        for window in app_ui.WINDOWS.values():
            period = app_ui.candle_period(window)
            self.assertTrue(20 <= window / period <= 30)
        self.assertEqual(app_ui.candle_period(86400, "3 分钟"), 180)

    def test_constant_price_axis_uses_distinct_integer_ticks(self):
        self.assertEqual(app_ui.price_axis_ticks([15, 15]), (14, 15, 16))
        self.assertEqual(app_ui.price_axis_ticks([1]), (0, 1, 2))
        for prices in ([1, 2], [3, 1000], [10**15]):
            ticks = app_ui.price_axis_ticks(prices)
            self.assertEqual(len(set(ticks)), 3)
            self.assertTrue(all(type(tick) is int and 0 <= tick <= 10**15 for tick in ticks))
            self.assertTrue(ticks[0] <= min(prices) <= max(prices) <= ticks[-1])

    def test_cross_day_time_labels_include_date(self):
        start = datetime(2026, 12, 2, 19, 42).timestamp()
        end = datetime(2026, 12, 3, 19, 42).timestamp()
        self.assertEqual(app_ui.chart_time_label(start, start, end), "12-02 19:42")
        self.assertEqual(app_ui.chart_time_label(end, start, end), "12-03 19:42")
        self.assertEqual(app_ui.chart_time_label(start + 1800, start, start + 1800), "20:12")

    def test_constant_price_draws_doji_and_three_distinct_price_labels(self):
        app = object.__new__(app_ui.App)
        app.chart = Mock()
        app.chart.winfo_width.return_value = 1000
        app.chart.winfo_height.return_value = 300
        app._history_range = (0, 1800)
        app.viewport = app_ui.ChartViewport(0, 1800)
        app._candle_cache = {}
        app._history_points = [observation(60, 15)]
        app._history_read_notice = ""
        app.history_window, app.history_period, app.history_info = Var("30 分钟"), Var("3 分钟"), Mock()
        app.core = desktop
        app.draw_chart()
        app.chart.create_rectangle.assert_not_called()
        labels = [call.kwargs.get("text") for call in app.chart.create_text.call_args_list]
        for tick in (14, 15, 16):
            self.assertEqual(labels.count(desktop.copper_text(tick)), 1)
        self.assertEqual(len(app._history_candles), 1)

    def test_view_redraw_uses_cached_candles_and_only_visible_prices_for_axis(self):
        app = object.__new__(app_ui.App)
        app.chart = Mock()
        app.chart.winfo_width.return_value, app.chart.winfo_height.return_value = 1000, 300
        app._history_range = (0, 3600)
        app.viewport = app_ui.ChartViewport(0, 3600)
        app.viewport.start, app.viewport.end = 0, 1800
        app._history_points = [observation(60, 15), observation(3000, 900)]
        app._candle_cache, app._history_read_notice = {}, ""
        app.history_period, app.history_info = Var("3 分钟"), Mock()
        app.core = desktop
        with patch.object(app_ui, "build_candles", wraps=app_ui.build_candles) as build:
            app.draw_chart()
            app.draw_chart()
        build.assert_called_once()
        self.assertEqual(app._plot[6:8], (14, 16))
        self.assertEqual(len(app._history_candles), 1)

    def make_navigation_app(self, points):
        app = object.__new__(app_ui.App)
        app.chart = Mock()
        app.chart.winfo_width.return_value, app.chart.winfo_height.return_value = 900, 300
        app.chart.bbox.return_value = (120, 45, 420, 100)
        app._history_range = (0, 3600)
        app.viewport = app_ui.ChartViewport(0, 3600)
        app._history_points = points
        app._candle_cache, app._history_read_notice = {}, ""
        app.history_period, app.history_info = Var("3 分钟"), Mock()
        app.core = SimpleNamespace(copper_text=Mock(wraps=desktop.copper_text))
        app.load_history = Mock()
        app.chart_interaction = app_ui.ChartInteraction(app.chart, app.viewport, lambda: app._plot, app.draw_chart)
        return app

    def test_zoom_to_empty_interval_can_zoom_out_and_drag_back_to_real_candle(self):
        app = self.make_navigation_app([observation(100, 15)])
        app.viewport.zoom(.9, 4)
        app.draw_chart()
        self.assertEqual(app._history_candles, [])
        self.assertIsNotNone(app._plot)
        before_span = app.viewport.end - app.viewport.start
        app.chart_interaction.wheel(SimpleNamespace(x=500, y=100, delta=-120))
        self.assertGreater(app.viewport.end - app.viewport.start, before_span)
        app.draw_chart()
        app.chart_interaction.press(SimpleNamespace(x=500, y=100))
        self.assertIsNotNone(app.chart_interaction.drag)
        width = app._plot[2] - app._plot[0]
        app.chart_interaction.motion(SimpleNamespace(x=500 + width * 2, y=100))
        app.draw_chart()
        self.assertEqual(app.viewport.start, 0)
        self.assertEqual(len(app._history_candles), 1)
        self.assertEqual(app._history_candles[0]["close"], 15)
        app.load_history.assert_not_called()

    def test_empty_history_hover_preserves_time_navigation_without_fake_price_axis(self):
        app = self.make_navigation_app([])
        app.draw_chart()
        self.assertIsNotNone(app._plot)
        self.assertEqual(app._plot[6:8], (None, None))
        app._chart_hover(SimpleNamespace(x=500, y=100))
        app.core.copper_text.assert_not_called()
        labels = [call.kwargs.get("text", "") for call in app.chart.create_text.call_args_list]
        self.assertTrue(any("此周期没有有效采样" in text for text in labels))
        app.chart_interaction.wheel(SimpleNamespace(x=500, y=100, delta=120))
        self.assertLess(app.viewport.end - app.viewport.start, 3600)
        app.load_history.assert_not_called()


class RuleSafetyTests(unittest.TestCase):
    def make_app(self, rules):
        app = object.__new__(app_ui.App)
        app.core = SimpleNamespace(Config=desktop.Config, Rule=desktop.Rule, ValidationError=desktop.ValidationError, BridgeError=desktop.BridgeError,
                                   save_config=Mock())
        app.config = desktop.Config(rules=tuple(rules))
        app.config_path = "not-written.json"
        app.rules = list(rules)
        app.driver = SimpleNamespace(pause=Mock(), hold=Mock(), retry_pause=Mock(), paused=False, pause_confirmed=False, generation=4,
                                     submit=Mock(return_value="request1"), active=False,
                                     update_config=Mock(return_value="update1"), config=app.config,
                                     ledger=SimpleNamespace(state={"pending": None}))
        app.interval, app.budget, app.jump_enabled, app.jump = Var("180"), Var(12345), Var(False), Var("180")
        app.interval_max, app.jump_max = Var("180"), Var("180")
        app.status, app.table = Mock(), Mock()
        app._append_status = Mock()
        app._config_request = None
        app.refresh_rules = Mock()
        app.root = None
        return app

    def test_toggle_hot_updates_without_pausing_or_resuming(self):
        app = self.make_app([desktop.Rule(3371, buyMax=19)])
        app._toggle_rule(0, "buyEnabled")
        self.assertFalse(app.rules[0].buyEnabled)
        app.driver.pause.assert_not_called()
        app.driver.update_config.assert_called_once_with(app.config)
        app.core.save_config.assert_called_once()
        app.driver.submit.assert_not_called()
        self.assertNotIn("cancelBelow", asdict(app.rules[0]))

    def test_running_start_cannot_queue_again_or_save_draft(self):
        app = self.make_app([desktop.Rule(3371)])
        app.driver.active = True
        app.issue("START")
        app.driver.submit.assert_not_called()
        app.core.save_config.assert_not_called()
        self.assertIn("已经在运行", app.status.set.call_args.args[0])

    def test_request_controls_recover_only_for_matching_result(self):
        app = self.make_app([desktop.Rule(3371)])
        app.start_button, app.scan_button = Mock(), Mock()
        app.issue("SCAN")
        app.issue("START")
        app.issue("SCAN")
        app.driver.submit.assert_called_once()
        self.assertEqual(app._operation_request, ("request1", "SCAN"))
        app.scan_button.configure.assert_called_with(state="disabled")
        app._request_result({"request": "old", "operation": "SCAN", "ok": True})
        self.assertIsNotNone(app._operation_request)
        app._request_result({"request": "request1", "operation": "SCAN", "ok": False})
        self.assertIsNone(app._operation_request)
        app.scan_button.configure.assert_called_with(state="normal")

    def test_pause_does_not_clear_pending_request_or_resume(self):
        app = self.make_app([desktop.Rule(3371)])
        app._operation_request = ("request1", "START")
        app.pause()
        app.driver.pause.assert_called_once()
        app.driver.submit.assert_not_called()
        self.assertEqual(app._operation_request, ("request1", "START"))
        self.assertIn("已结束", app.status.set.call_args.args[0])

    def test_paused_metrics_label_last_snapshot_instead_of_next_scan(self):
        app = self.make_app([])
        app.core = desktop
        app.metrics = Mock()
        app._latest_snapshot = {"ah": True, "spent": 0, "buyCount": 0, "nextScan": 80}
        app._refresh_metrics()
        text = app.metrics.set.call_args.args[0]
        self.assertIn("最近快照", text)
        self.assertNotIn("下次查价", text)
        app.driver.active = True
        app._refresh_metrics()
        self.assertIn("下次查价约 80 秒", app.metrics.set.call_args.args[0])

    def test_invalid_money_budget_names_visible_field(self):
        app = self.make_app([])
        app.budget = Mock()
        app.budget.get.side_effect = desktop.ValidationError("金银铜输入无效")
        with self.assertRaisesRegex(desktop.ValidationError, "本轮买入预算"):
            app.read_config()

    def test_query_and_jump_share_random_range_without_resetting_run(self):
        app = self.make_app([desktop.Rule(3371)])
        app.interval, app.interval_max = Var("150"), Var("210")
        app.jump_enabled, app.jump, app.jump_max = Var(True), Var("155"), Var("205")
        app._latest_snapshot = {"runId": "keep", "runSpent": 20, "runBuyCount": 1}
        config = app.read_config()
        self.assertEqual((config.interval, config.interval_max), (150, 210))
        self.assertEqual((config.jump_interval, config.jump_interval_max), (150, 210))
        self.assertEqual(app._latest_snapshot, {"runId": "keep", "runSpent": 20, "runBuyCount": 1})
        app.driver.submit.assert_not_called()

    def test_invalid_reversed_range_is_not_saved_and_disabled_jump_is_zero(self):
        app = self.make_app([desktop.Rule(3371)])
        app.interval, app.interval_max = Var("210"), Var("150")
        with self.assertRaises(desktop.ValidationError):
            app.read_config()
        app.core.save_config.assert_not_called()
        app.interval_max = Var("210")
        app.jump, app.jump_max = Var("invalid draft"), Var("invalid draft")
        config = app.read_config()
        self.assertEqual((config.jump_interval, config.jump_interval_max), (0, 0))

    def test_pending_scan_and_start_metrics_do_not_claim_temporary_inactivity_is_pause(self):
        app = self.make_app([])
        app.core, app.metrics = desktop, Mock()
        app.driver.stop = threading.Event()
        app.driver.updating = True
        app._latest_snapshot = {"ah": True, "spent": 0, "buyCount": 0, "nextScan": 80}
        for operation, expected in (("SCAN", "正在查价"), ("START", "正在开始运行")):
            with self.subTest(operation=operation):
                app._operation_request = ("request1", operation)
                app._refresh_metrics()
                text = app.metrics.set.call_args.args[0]
                self.assertIn(expected, text)
                self.assertNotIn("已结束", text)
        app._request_result({"request": "request1", "operation": "START", "ok": False})
        self.assertIn("已结束", app.metrics.set.call_args.args[0])

    def test_stop_or_f12_metrics_take_precedence_over_pending_operation_and_active_flag(self):
        app = self.make_app([])
        app.core, app.metrics = desktop, Mock()
        app.driver.stop = threading.Event()
        app.driver.stop.set()
        app._latest_snapshot = {"ah": True, "spent": 0, "buyCount": 0, "nextScan": 80}
        for operation in ("SCAN", "START"):
            for active in (False, True):
                with self.subTest(operation=operation, active=active):
                    app.driver.active = active
                    app._operation_request = ("request1", operation)
                    app._refresh_metrics()
                    text = app.metrics.set.call_args.args[0]
                    self.assertIn("桌面已结束", text)
                    self.assertNotIn("正在", text)
                    self.assertNotIn("下次查价", text)

    def test_save_failure_keeps_original_rule_and_scheduler_untouched(self):
        app = self.make_app([desktop.Rule(3371)])
        app.core.save_config.side_effect = desktop.ValidationError("test write failure")
        with self.assertRaises(desktop.ValidationError):
            app._save_rules([])
        app.driver.pause.assert_not_called()
        app.driver.update_config.assert_not_called()
        self.assertEqual(len(app.rules), 1)
        app.driver.submit.assert_not_called()

    def test_empty_and_unselected_rules_do_not_scan_or_trade(self):
        for rules in ([], [desktop.Rule(3371, enabled=False)]):
            for operation in ("START", "SCAN"):
                with self.subTest(rules=len(rules), operation=operation):
                    app = self.make_app(rules)
                    app.issue(operation)
                    app.driver.pause.assert_called_once()
                    app.driver.submit.assert_not_called()

    def test_delete_cancel_leaves_scheduler_and_configuration_untouched(self):
        app = self.make_app([desktop.Rule(3371)])
        app.table.selection.return_value = ("0",)
        app.item_names = {}
        with patch.object(app_ui.messagebox, "askyesno", return_value=False) as confirmation:
            app.delete_rule()
        confirmation.assert_called_once()
        app.driver.pause.assert_not_called()
        app.driver.update_config.assert_not_called()
        app.core.save_config.assert_not_called()
        self.assertEqual(len(app.rules), 1)

    def test_zero_batch_can_be_saved_without_hidden_change(self):
        app = self.make_app([desktop.Rule(3371, buyMax=19, buyBatch=0)])
        app._save_rules(app.rules)
        self.assertEqual(app.config.rules[0].buyBatch, 0)
        app.driver.submit.assert_not_called()

    def test_confirmed_delete_hot_updates_without_pause(self):
        app = self.make_app([desktop.Rule(3371)])
        app.table.selection.return_value = ("0",)
        app.item_names = {}
        with patch.object(app_ui.messagebox, "askyesno", return_value=True):
            app.delete_rule()
        app.driver.pause.assert_not_called()
        self.assertEqual(app.rules, [])
        app.driver.update_config.assert_called_once_with(app.config)

    def test_saved_while_paused_is_not_reported_as_applied(self):
        app = self.make_app([desktop.Rule(3371)])
        app._config_request = "update1"
        app._request_result({"operation": "CONFIG_UPDATE", "request": "update1", "ok": True, "applied": False})
        self.assertIsNone(app._config_request)
        self.assertIn("下一次开始时应用", app.status.set.call_args.args[0])
        app.driver.submit.assert_not_called()

    def test_superseded_update_result_cannot_clear_newer_request(self):
        app = self.make_app([desktop.Rule(3371)])
        app._config_request = "update2"
        app._request_result({"operation": "CONFIG_UPDATE", "request": "update1", "ok": False, "superseded": True})
        self.assertEqual(app._config_request, "update2")

    def test_rule_state_requires_actual_scheduler_activity(self):
        rule = desktop.Rule(3371)
        self.assertEqual(app_ui.rule_schedule_state(rule, rule, False), "已结束")
        self.assertEqual(app_ui.rule_schedule_state(rule, rule, True), "运行中")
        disabled = desktop.Rule(3371, enabled=False)
        self.assertEqual(app_ui.rule_schedule_state(disabled, disabled, True), "未启用")
        self.assertEqual(app_ui.rule_schedule_state(rule, None, True), "更新中")
        self.assertEqual(app_ui.rule_schedule_state(rule, None, False), "已结束")
        self.assertEqual(app_ui.rule_schedule_state(rule, rule, True, True), "更新中")

    def test_waiting_is_not_running_and_ending_overrides_waiting(self):
        rule = desktop.Rule(3371)
        self.assertEqual(app_ui.rule_schedule_state(rule, rule, True, waiting=True), "等待拍卖行")
        self.assertEqual(app_ui.rule_schedule_state(rule, None, True, updating=True, waiting=True), "等待拍卖行")
        self.assertEqual(app_ui.rule_schedule_state(rule, rule, False, waiting=True), "已结束")
        self.assertEqual(app_ui.rule_schedule_state(rule, rule, False, updating=True, waiting=True), "已结束")
        self.assertEqual(app_ui.rule_schedule_state(rule, rule, True, waiting_ui=True), "等待手动操作结束")
        self.assertEqual(app_ui.rule_schedule_state(rule, rule, False, waiting_ui=True), "已结束")
        self.assertEqual(app_ui.rule_schedule_state(rule, rule, True, recovering=True), "等待恢复")
        self.assertEqual(app_ui.rule_schedule_state(rule, None, True, updating=True, recovering=True), "等待恢复")
        self.assertEqual(app_ui.rule_schedule_state(rule, rule, False, recovering=True), "已结束")

    def test_recovery_metrics_and_start_never_claim_ended_or_start_a_new_run(self):
        app = self.make_app([desktop.Rule(3371)])
        app.driver.active, app.driver.recovering = True, True
        app.core, app.metrics = desktop, Mock()
        app._latest_snapshot = {"ah": True, "running": False, "nextScan": 0,
                                "runId": "keep", "runSpent": 20, "runBuyCount": 1}
        app._refresh_metrics()
        self.assertIn("等待恢复", app.metrics.set.call_args.args[0])
        self.assertNotIn("已结束", app.metrics.set.call_args.args[0])
        app.issue("START")
        app.driver.submit.assert_not_called()
        self.assertIn("等待恢复", app.status.set.call_args.args[0])
        self.assertEqual(app._latest_snapshot["runId"], "keep")

    def test_manual_wait_metrics_and_start_preserve_run_intent(self):
        app = self.make_app([desktop.Rule(3371)])
        app.driver.active, app.driver.waiting_ui = True, True
        app.core, app.metrics = desktop, Mock()
        app._latest_snapshot = {"ah": True, "spent": 137, "buyCount": 9, "nextScan": 80}
        app._refresh_metrics()
        self.assertIn("等待手动操作结束", app.metrics.set.call_args.args[0])
        self.assertNotIn("已结束", app.metrics.set.call_args.args[0])
        app.issue("START")
        app.driver.submit.assert_not_called()
        self.assertIn("等待手动操作结束", app.status.set.call_args.args[0])

    def test_budget_progress_only_reads_run_fields_and_keeps_history(self):
        app = self.make_app([desktop.Rule(3371)])
        app.core, app.budget_hint = desktop, Mock()
        app.config = desktop.Config(budget=40, rules=tuple(app.rules))
        app.driver.ledger.state.update(spent=137, bought={"3371": 9})
        self.assertEqual(app._purchase_progress(3371), (None, 0))
        app._latest_snapshot = {"spent": 137, "items": [{"id": 3371, "bought": 9}]}
        self.assertEqual(app._purchase_progress(3371), (None, 0))
        app._refresh_budget_hint()
        self.assertIn("本轮已花 0金0银0铜", app.budget_hint.set.call_args.args[0])
        self.assertIn("可用 0金0银40铜", app.budget_hint.set.call_args.args[0])
        app._latest_snapshot.update(runId="test-run", runSpent=20, runBuyCount=1)
        app._latest_snapshot["items"][0]["runBought"] = 1
        self.assertEqual(app._purchase_progress(3371), (1, 20))
        app._refresh_budget_hint()
        text = app.budget_hint.set.call_args.args[0]
        self.assertIn("本轮已花 0金0银20铜", text)
        self.assertIn("可用 0金0银20铜", text)
        self.assertNotIn("含历史", text)
        app._latest_snapshot["runSpent"] = 40
        app._refresh_budget_hint()
        self.assertIn("可用 0金0银0铜", app.budget_hint.set.call_args.args[0])
        self.assertEqual(app.driver.ledger.state["bought"], {"3371": 9})
        self.assertEqual(app.driver.ledger.state["spent"], 137)

    def test_footer_uses_run_totals_instead_of_historical_totals(self):
        app = self.make_app([desktop.Rule(3371)])
        app.core, app.metrics = desktop, Mock()
        app._latest_snapshot = {"ah": True, "spent": 137, "buyCount": 9, "nextScan": 80,
                                "runId": "new-run", "runSpent": 20, "runBuyCount": 1}
        app._refresh_metrics()
        text = app.metrics.set.call_args.args[0]
        self.assertIn("本轮已花：0金0银20铜", text)
        self.assertIn("本轮已买：1", text)
        self.assertNotIn("1银37铜", text)

    def test_waiting_metrics_and_start_do_not_schedule_duplicate_work(self):
        app = self.make_app([desktop.Rule(3371)])
        app.driver.active, app.driver.waiting_ah = True, True
        app.core, app.metrics = desktop, Mock()
        app._latest_snapshot = {"ah": False, "spent": 12, "buyCount": 2, "nextScan": 80}
        app._refresh_metrics()
        self.assertIn("等待拍卖行", app.metrics.set.call_args.args[0])
        self.assertIn("重新打开后自动继续", app.metrics.set.call_args.args[0])
        self.assertNotIn("下次查价", app.metrics.set.call_args.args[0])
        app.issue("START")
        app.driver.submit.assert_not_called()
        self.assertIn("等待拍卖行", app.status.set.call_args.args[0])
        app.driver.active = False
        app._refresh_metrics()
        self.assertIn("已结束", app.metrics.set.call_args.args[0])
        self.assertNotIn("自动继续", app.metrics.set.call_args.args[0])

    def test_strategy_toggle_only_updates_selected_item_and_keeps_counters(self):
        app = self.make_app([desktop.Rule(3371), desktop.Rule(3372, strategyThreshold=50)])
        app.driver.ledger.state.update(spent=123, counts={"3371": 5})
        app._toggle_rule(1, "strategyEnabled")
        self.assertFalse(app.rules[0].strategyEnabled)
        self.assertTrue(app.rules[1].strategyEnabled)
        self.assertEqual(app.rules[1].strategyThreshold, 50)
        self.assertEqual(app.driver.ledger.state["spent"], 123)
        self.assertEqual(app.driver.ledger.state["counts"], {"3371": 5})
        app.driver.pause.assert_not_called()
        app.driver.submit.assert_not_called()

    def test_optional_cost_unknown_and_explicit_zero_remain_distinct(self):
        money = object.__new__(app_ui.MoneyInput)
        money.core, money.optional = desktop, True
        money.values = [Var(""), Var(""), Var("")]
        self.assertIsNone(money.get())
        money.values[2] = Var("0")
        self.assertEqual(money.get(), 0)
        money.values[1] = Var("12")
        self.assertEqual(money.get(), 1200)

    def test_fee_percentage_is_exact_and_bounded(self):
        self.assertEqual(app_ui.fee_basis_points("5"), 500)
        self.assertEqual(app_ui.fee_basis_points("5.25"), 525)
        for value in ("NaN", "100.01", "-1", "0.001", ""):
            with self.subTest(value=value), self.assertRaises(ValueError):
                app_ui.fee_basis_points(value)

    def test_removed_manual_recovery_entries_are_absent(self):
        self.assertFalse(hasattr(app_ui.App, "recheck_pending"))
        self.assertFalse(hasattr(app_ui.App, "recover_pending"))


class AccountingViewTests(unittest.TestCase):
    def make_app(self):
        app = object.__new__(app_ui.App)
        app.core = desktop
        app.accounting_summary, app.accounting_note, app.accounting_table = Mock(), Mock(), Mock()
        app.accounting_table.get_children.return_value = []
        app.item_names = {3371: "空瓶"}
        app._fit_columns = Mock()
        app._accounting_filter = (None, None)
        app.accounting_day = Var("全部")
        app.accounting_select = Mock()
        app.accounting_select.current.return_value = 0
        app._history_item_ids = [3371]
        app._read = Mock()
        app.root = None
        return app

    def test_snapshot_refresh_uses_submitted_filter_while_date_is_half_typed(self):
        app = self.make_app()
        app._accounting_requested = True
        app._accounting_filter = ("2026-12-02", 3371)
        app.accounting_day = Var("2026-")
        app.update_names, app.metrics, app.market, app.tabs = Mock(), Mock(), Mock(), Mock()
        app.market.get_children.return_value = []
        app.accounting_panel, app.history_panel = "accounting", "history"
        app.tabs.select.return_value = "accounting"
        app._history_signature = None
        snapshot = {"items": [], "session": "test", "ah": True, "spent": 0, "buyCount": 0, "nextScan": 180}
        with patch.object(app_ui.messagebox, "showerror") as error:
            app._snapshot(snapshot)
            app._snapshot(snapshot)
        error.assert_not_called()
        self.assertEqual(app._read.call_count, 2)
        app._read.assert_called_with("accounting", ("2026-12-02", 3371), automatic=True)
        self.assertEqual(app.accounting_day.get(), "2026-")

    def test_manual_query_invalid_date_reports_once_without_changing_filter(self):
        app = self.make_app()
        app._accounting_filter = ("2026-12-02", 3371)
        app.accounting_day = Var("2026-")
        with patch.object(app_ui.messagebox, "showerror") as error:
            app.load_accounting()
        error.assert_called_once()
        app._read.assert_not_called()
        self.assertEqual(app._accounting_filter, ("2026-12-02", 3371))

    def test_valid_manual_query_becomes_filter_for_later_automatic_refresh(self):
        app = self.make_app()
        app.accounting_day = Var("2026-12-03")
        app.accounting_select.current.return_value = 1
        app.load_accounting()
        self.assertEqual(app._accounting_filter, ("2026-12-03", 3371))
        app.accounting_day = Var("unfinished")
        app.load_accounting(automatic=True)
        app._read.assert_called_with("accounting", ("2026-12-03", 3371), automatic=True)

    def test_resolved_game_name_preserves_accounting_item_by_id(self):
        app = self.make_app()
        app.rules = [desktop.Rule(3371)]
        app.item_names = {3371: "已读取游戏名称"}
        app.history_select, app.history_item = Mock(), Mock()
        app.history_select.current.return_value = 0
        app.accounting_select.current.return_value = 1
        app._accounting_filter = ("2026-12-03", 3371)
        app._refresh_history_choices()
        app.accounting_select.current.assert_called_with(1)
        app.accounting_select.configure.assert_called_with(values=["全部物品", "3371 · 已读取游戏名称"])
        self.assertEqual(app._accounting_filter, ("2026-12-03", 3371))
        app._read.assert_not_called()

    def test_removing_unnamed_rule_resets_missing_filter_without_reading_date_draft(self):
        app = self.make_app()
        app.rules, app.item_names = [], {}
        app.history_select, app.history_item = Mock(), Mock()
        app.history_select.current.return_value = 0
        app.accounting_select.current.return_value = 1
        app._accounting_filter = ("2026-12-03", 3371)
        app.accounting_day = Var("2026-")
        with patch.object(app_ui.messagebox, "showerror") as error:
            app._refresh_history_choices()
        error.assert_not_called()
        app.accounting_select.current.assert_called_with(0)
        self.assertEqual(app._accounting_filter, ("2026-12-03", None))
        app._read.assert_called_once_with("accounting", ("2026-12-03", None), automatic=True)
        self.assertEqual(app.accounting_day.get(), "2026-")

    def test_removing_displayed_history_item_cannot_leave_chart_under_new_item_name(self):
        app = self.make_app()
        app.rules, app.item_names = [desktop.Rule(3372)], {}
        app.history_select, app.history_item = Mock(), Mock()
        app.history_select.current.return_value = 0
        app.accounting_select.current.return_value = 0
        app.tabs, app.load_history = Mock(), Mock()
        app.history_panel = "history"
        app.tabs.select.return_value = "history"
        app._refresh_history_choices()
        self.assertEqual(app._history_item_ids, [3372])
        app.load_history.assert_called_once()

    def test_unknown_cost_profit_is_unknown_and_estimated_fee_is_marked(self):
        app = self.make_app()
        app._accounting_result({"available": True, "summary": {"netProfitCopper": None, "unknownCostSales": 1,
            "knownProfitCopper": 10, "estimatedFeeSales": 1, "soldQuantity": 2, "grossCopper": 100, "feeCopper": 5},
            "notes": ["时间为发现时间"], "entries": [{"at": 100, "itemId": 3371, "kind": "sale", "quantity": 2,
            "grossCopper": 100, "costCopper": None, "feeCopper": 5, "feeSource": "estimated", "netProfitCopper": None, "costSource": "unknown"}]})
        self.assertIn("净利润 未知", app.accounting_summary.set.call_args.args[0])
        values = app.accounting_table.insert.call_args.kwargs["values"]
        self.assertEqual(values[5], "未知")
        self.assertEqual(values[7], "未知")
        self.assertIn("估算", values[6])

    def test_purchase_is_not_rendered_as_sales_income(self):
        app = self.make_app()
        app._accounting_result({"available": True, "summary": {"netProfitCopper": 0}, "entries": [{"at": 100,
            "itemId": 3371, "kind": "purchase", "quantity": 2, "grossCopper": 100, "costCopper": 100,
            "feeCopper": 0, "netProfitCopper": 0, "costSource": "actual_purchase"}]})
        values = app.accounting_table.insert.call_args.kwargs["values"]
        self.assertEqual(values[4], "—")
        self.assertEqual(values[7], "—")
        self.assertEqual(values[8], "已确认买入")

    def test_cross_date_unresolved_review_explains_unknown_profit(self):
        app = self.make_app()
        app._accounting_result({"available": True, "summary": {"netProfitCopper": None,
            "unknownCostSales": 0, "reviewCount": 0, "unresolvedReviewCount": 2}, "entries": []})
        text = app.accounting_summary.set.call_args.args[0]
        self.assertIn("净利润 未知", text)
        self.assertIn("2 笔待核验（含跨日期）", text)

    def test_partial_sale_corrections_and_resolved_reviews_are_labeled(self):
        for extra, expected in (({"kind": "sale", "adjustmentOf": "old"}, "成交补记"),
                                ({"kind": "sale", "incrementOf": "old"}, "分批售出"),
                                ({"kind": "sale_review", "resolved": True}, "已核对")):
            app = self.make_app()
            app._accounting_result({"available": True, "entries": [{"at": 100,
                "itemId": 3372, "quantity": 3, **extra}]})
            self.assertEqual(app.accounting_table.insert.call_args.kwargs["values"][1], expected)

    def test_loss_and_zero_are_distinct_from_unknown(self):
        app = self.make_app()
        self.assertEqual(app._signed_money(None), "未知")
        self.assertEqual(app._signed_money(0), "0金0银0铜")
        self.assertEqual(app._signed_money(-15), "−0金0银15铜")

    def test_long_accounting_notes_remain_available_without_filling_table_area(self):
        app = self.make_app()
        notes = ["需要保留的完整说明" + str(i) for i in range(8)]
        app._accounting_result({"available": True, "summary": {}, "entries": [], "notes": notes})
        for note in notes:
            self.assertIn(note, app._accounting_details)
        self.assertNotIn(notes[0], app.accounting_note.set.call_args.args[0])
        self.assertIn("最近 200 条", app.accounting_note.set.call_args.args[0])

    def test_accounting_failure_preserves_previous_rows_and_marks_them_old(self):
        app = self.make_app()
        app._accounting_result({"error": "读取失败"})
        app.accounting_table.delete.assert_not_called()
        self.assertIn("上次成功查询结果", app.accounting_summary.set.call_args.args[0])


class InstallerPairingTests(unittest.TestCase):
    def setUp(self):
        self.app = app = object.__new__(app_ui.App)
        app.root, app.status = Mock(), Mock()
        app.driver = SimpleNamespace(active=False)
        app._operation_request = app._installer_dialog = None

    def test_wrong_and_empty_codes_do_not_create_installer(self):
        for value in ("wrong", ""):
            with self.subTest(empty=not value), \
                    patch.object(app_ui.simpledialog, "askstring", return_value=value), \
                    patch.object(app_ui.messagebox, "showerror") as error, \
                    patch("installer_ui.InstallerDialog") as installer:
                self.app.install_addon()
                installer.assert_not_called()
                self.assertIsNone(self.app._installer_dialog)
                error.assert_called_once_with("配对失败", "配对码不正确，未开始安装", parent=self.app.root)

    def test_cancel_does_not_create_installer_or_report_error(self):
        with patch.object(app_ui.simpledialog, "askstring", return_value=None), \
                patch.object(app_ui.messagebox, "showerror") as error, \
                patch("installer_ui.InstallerDialog") as installer:
            self.app.install_addon()
        installer.assert_not_called()
        error.assert_not_called()
        self.assertIsNone(self.app._installer_dialog)

    def test_correct_code_opens_installer_with_masked_prompt(self):
        with patch.object(app_ui.simpledialog, "askstring", return_value="in") as prompt, \
                patch.object(app_ui.messagebox, "showerror") as error, \
                patch("installer_ui.InstallerDialog") as installer:
            self.app.install_addon()
        prompt.assert_called_once_with("安装插件", "输入配对码", parent=self.app.root, show="*")
        installer.assert_called_once_with(self.app)
        self.assertIs(self.app._installer_dialog, installer.return_value)
        error.assert_not_called()

    def test_reopening_requires_pairing_again(self):
        with patch.object(app_ui.simpledialog, "askstring", side_effect=("in", None)) as prompt, \
                patch("installer_ui.InstallerDialog") as installer:
            self.app.install_addon()
            self.app._installer_dialog = None
            self.app.install_addon()
        self.assertEqual(prompt.call_count, 2)
        installer.assert_called_once_with(self.app)
        self.assertIsNone(self.app._installer_dialog)

    def test_active_operations_and_existing_dialog_keep_their_guards(self):
        with patch.object(app_ui.simpledialog, "askstring") as prompt, \
                patch("installer_ui.InstallerDialog") as installer:
            for attribute, value in (("active", True), ("paused", True),
                                     ("_operation_request", ("pending", "SCAN"))):
                target = self.app.driver if attribute in {"active", "paused"} else self.app
                setattr(target, attribute, value)
                self.app.install_addon()
                setattr(target, attribute, False if attribute in {"active", "paused"} else None)
            existing = self.app._installer_dialog = Mock()
            self.app.install_addon()
        prompt.assert_not_called()
        installer.assert_not_called()
        existing.window.lift.assert_called_once_with()


class ReadLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.app = app = object.__new__(app_ui.App)
        app.auction_market_page = None
        app._closed, app._read_busy, app._read_active, app._read_thread = False, False, None, None
        app._read_pending = {}
        app._deferred_reads = {}
        app._read_generation = dict.fromkeys(("history", "logs", "accounting"), 0)
        app.read_results = queue.Queue()
        app.core = SimpleNamespace(ROOT=Path("unused-synthetic-root"))
        app._history_result, app._logs_result, app._accounting_result = Mock(), Mock(), Mock()
        self.workers = []

        def deferred_thread(*, target, **kwargs):
            self.workers.append(target)
            thread = Mock()
            thread.is_alive.return_value = False
            return thread

        self.thread_patch = patch("app_ui.threading.Thread", side_effect=deferred_thread)
        self.thread_patch.start()
        self.addCleanup(self.thread_patch.stop)
        self.reader_patch = patch("accounting.load_accounting", return_value={"entries": []})
        self.reader = self.reader_patch.start()
        self.addCleanup(self.reader_patch.stop)

    def complete(self, index):
        self.workers[index]()
        self.app._poll_reads()

    def test_automatic_refresh_publishes_slow_result_and_keeps_one_successor(self):
        app = self.app
        app._read("accounting", (None, None))
        for _ in range(40):
            app._read("accounting", (None, None), automatic=True)
        self.assertEqual(app._read_generation["accounting"], 1)
        self.assertEqual(len(self.workers), 1)
        self.assertEqual(len(app._read_pending), 1)
        self.complete(0)
        app._accounting_result.assert_called_once_with({"entries": []})
        self.assertEqual(len(self.workers), 2)
        self.complete(1)
        self.assertEqual(app._accounting_result.call_count, 2)
        self.assertFalse(app._read_busy)
        self.assertIsNone(app._read_active)

    def test_explicit_filter_change_rejects_old_result_and_auto_keeps_new_request(self):
        app = self.app
        app._read("accounting", (None, None))
        app._read("accounting", ("2026-12-02", 3371))
        for _ in range(10):
            app._read("accounting", ("2026-12-02", 3371), automatic=True)
        self.assertEqual(app._read_generation["accounting"], 2)
        self.complete(0)
        app._accounting_result.assert_not_called()
        self.complete(1)
        app._accounting_result.assert_called_once()
        self.assertEqual(self.reader.call_args.kwargs["day"], "2026-12-02")
        self.assertEqual(self.reader.call_args.kwargs["item_id"], 3371)

    def test_history_rolling_window_coalesces_but_explicit_item_change_invalidates(self):
        app = self.app
        with patch("market_history.load_history", return_value={"points": []}) as reader:
            app._read("history", (3371, 0, 3600))
            app._read("history", (3371, 1, 3601), automatic=True)
            self.complete(0)
            app._history_result.assert_called_once_with((3371, 0, 3600), {"points": []})
            self.assertTrue(reader.call_args.kwargs["newest"])
            app._read("history", (3372, 1, 3601))
            self.complete(1)
            self.assertEqual(app._history_result.call_count, 1)
            self.complete(2)
            self.assertEqual(app._history_result.call_args.args[0][0], 3372)

    def test_failed_read_is_visible_then_pending_refresh_recovers(self):
        app = self.app
        self.reader.side_effect = [OSError("synthetic"), {"entries": [1]}]
        app._read("accounting", (None, None))
        app._read("accounting", (None, None), automatic=True)
        self.complete(0)
        self.assertIn("error", app._accounting_result.call_args.args[0])
        self.complete(1)
        app._accounting_result.assert_called_with({"entries": [1]})

    def test_automatic_backlog_does_not_overtake_other_view(self):
        app = self.app
        app._read("accounting", (None, None))
        app._read("history", (3371, 0, 3600))
        app._read("accounting", (None, None), automatic=True)
        self.complete(0)
        self.assertEqual(app._read_active[0], "history")

    def test_close_drops_pending_reads_and_waits_for_owned_reader(self):
        app = self.app
        app.root, app.driver, app.status, app.chart_interaction = Mock(), Mock(), Mock(), Mock()
        app.driver.thread.is_alive.return_value = False
        app._read("accounting", (None, None))
        app._read("accounting", (None, None), automatic=True)
        app._read_thread.is_alive.return_value = True
        app.close()
        self.assertFalse(app._read_pending)
        app._read("accounting", (None, None))
        self.assertEqual(len(self.workers), 1)
        self.complete(0)
        app._accounting_result.assert_not_called()
        app._finish_close()
        app.root.destroy.assert_not_called()
        app._read_thread.is_alive.return_value = False
        app._finish_close()
        app.root.destroy.assert_called_once()

    def test_reader_does_not_keep_ui_alive_on_worker_thread(self):
        app = self.app
        reference = weakref.ref(app)
        results = app.read_results
        app._read("accounting", (None, None))
        self.app = None
        del app
        gc.collect()
        self.assertIsNone(reference())
        self.workers[0]()
        self.assertEqual(results.get_nowait()[3], {"entries": []})


class ReadRecoveryTests(unittest.TestCase):
    def test_history_error_preserves_previous_points_and_persistent_notice(self):
        app = object.__new__(app_ui.App)
        app._history_points = [observation(60, 15)]
        app._candle_cache = {180: ["cached"]}
        app.draw_chart = Mock()
        app._history_result((3371, 0, 3600), {"error": "读取本地记录失败"})
        self.assertEqual(len(app._history_points), 1)
        self.assertEqual(app._candle_cache, {180: ["cached"]})
        self.assertIn("保留上次结果", app._history_read_notice)
        app.draw_chart.assert_called_once()

    def test_no_history_selection_invalidates_pending_old_item_read(self):
        app = object.__new__(app_ui.App)
        app.history_select = Mock()
        app.history_select.current.return_value = -1
        app._history_item_ids = []
        app._read_generation = {"history": 5}
        app._read_pending = {"history": (5, (3371, 0, 3600))}
        app._history_points, app._candle_cache = [observation(60, 15)], {}
        app.draw_chart, app.history_info = Mock(), Mock()
        app.load_history()
        self.assertEqual(app._read_generation["history"], 6)
        self.assertNotIn("history", app._read_pending)
        self.assertEqual(app._history_points, [])

    def test_log_page_error_restores_retry_without_losing_prior_rows(self):
        app = object.__new__(app_ui.App)
        app.log, app.log_info, app.log_more = Mock(), Mock(), Mock()
        app._logs_result(("ui-test-run", "older", 200, 0, None), {"error": "读取失败"})
        app.log.delete.assert_not_called()
        self.assertEqual(app._log_next_before, 200)
        app.log_more.configure.assert_called_once_with(state="normal")


@unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "set WAA_UI_TEST_ROOT for isolated Tk layout checks")
class HiddenTkLayoutTests(unittest.TestCase):
    """Never construct the real Driver, read account data, or send game input."""
    def setUp(self):
        self.root = app_ui.tk.Tk()
        self.root.withdraw()
        self.root.attributes("-alpha", 0)
        self.callback_errors = []
        self.root.report_callback_exception = lambda exc, value, trace: self.callback_errors.append(str(value))
        self.driver = SimpleNamespace(config=None, active=False, waiting_ah=False, waiting_ui=False, recovering=False, updating=False,
            stop=threading.Event(), notices=queue.Queue(), request_results=queue.Queue(),
            ledger=SimpleNamespace(state={"pending": None, "spent": 123, "bought": {"3371": 9, "3372": 4}}),
            pause=Mock(), submit=Mock(return_value="operation1"), update_config=Mock(return_value="config1"))
        self.core = SimpleNamespace(**{name: getattr(desktop, name) for name in
            ("Rule", "Config", "ValidationError", "BridgeError", "integer", "money_to_copper", "copper_text", "AUCTION_DURATIONS", "MAX_BUY_STAGES")})
        self.core.ROOT = Path(os.environ["WAA_UI_TEST_ROOT"])
        self.core.RESOURCE_ROOT = desktop.RESOURCE_ROOT
        self.core.save_config = Mock()
        self.core.Driver = Mock(return_value=self.driver)
        self.config = desktop.Config(rules=(desktop.Rule(3371), desktop.Rule(3372, strategyThreshold=50)))
        self.driver.config = self.config
        self.app = app_ui.App(self.root, self.config, self.core.ROOT / "unused-config.json", self.core)
        self.app.item_names = {3371: "空瓶", 3372: "铅瓶"}
        self.app._latest_snapshot = {"ah": True, "nextScan": 80, "spent": 123, "buyCount": 13,
                                    "runId": "ui-test-run", "runSpent": 20, "runBuyCount": 1,
                                    "items": [{"id": 3372, "bought": 4, "runBought": 1}]}
        self.app._read = Mock()
        self.root.deiconify()
        self.root.update()

    def tearDown(self):
        self.app._closed = True
        self.app.chart_interaction.close()
        for after in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(after)
        self.root.destroy()
        # Chart callbacks form App cycles. Release destroyed Tk variables on
        # the main thread before later flow tests start allocating in workers.
        self.app = self.root = None
        gc.collect()
        self.assertEqual(self.callback_errors, [], "Tk callback errors must fail the layout check")

    def widgets(self, widget):
        yield widget
        for child in widget.winfo_children():
            yield from self.widgets(child)

    def dialog(self, index=1, *, adding=False):
        if not adding:
            self.app.table.selection_set(str(index))
        original = app_ui.tk.Toplevel
        def hidden(*args, **kwargs):
            result = original(*args, **kwargs)
            result.withdraw()
            result.attributes("-alpha", 0)
            return result
        with patch.object(app_ui.tk, "Toplevel", side_effect=hidden):
            self.app.edit_rule(adding)
        result = next(widget for widget in self.root.winfo_children() if isinstance(widget, original))
        result.deiconify()
        self.root.update()
        return result

    def test_minimum_and_normal_windows_keep_actions_and_save_accessible(self):
        for width, height in ((760, 520), (1120, 760)):
            with self.subTest(size=(width, height)):
                self.root.geometry(f"{width}x{height}")
                self.root.update()
                self.assertGreaterEqual(self.app.table.winfo_height(), 64)
                self.assertGreaterEqual(self.app.tabs.winfo_height(), 125)
                self.assertFalse(any(isinstance(w, app_ui.ttk.Button) and w.cget("text") == "高级设置"
                                     for w in self.widgets(self.root)))
                self.assertFalse(hasattr(self.app, "settings_dialog"))
                self.assertFalse(hasattr(self.app, "reset_counters"))
                for widget in self.widgets(self.root):
                    if isinstance(widget, app_ui.ttk.Button) and widget.cget("text") in ("安装插件", "结束", "开始运行", "保存设置"):
                        self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(), self.root.winfo_rootx() + width)
                        self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(), self.root.winfo_rooty() + height)
                self.assertLess(self.app.install_button.winfo_rootx(), self.app.start_button.winfo_rootx())
                dialog = self.dialog()
                book = next(w for w in self.widgets(dialog) if isinstance(w, app_ui.ttk.Notebook))
                self.assertEqual([book.tab(tab, "text") for tab in book.tabs()], ["买入", "卖出", "成本与利润"])
                sell = book.nametowidget(book.tabs()[1])
                book.select(sell)
                self.root.update()
                labels = [w.cget("text") for w in self.widgets(sell) if isinstance(w, app_ui.ttk.Label)]
                for label in ("指定底价 / 个", "每批上架数量", "上架时长", "无挂单时售价 / 个", "我的在售数量上限",
                              "每个价位：卖家人数 ≥", "每个价位：物品数量 ≥"):
                    self.assertIn(label, labels)
                self.assertFalse(any("阈值" in label for label in labels))
                self.assertLess(sell.canvas.yview()[1], 1)
                sell.canvas.yview_moveto(1)
                self.root.update()
                self.assertAlmostEqual(sell.canvas.yview()[1], 1)
                save = next(w for w in self.widgets(dialog) if isinstance(w, app_ui.ttk.Button) and w.cget("text") == "保存规则")
                self.assertTrue(save.winfo_ismapped())
                self.assertGreater(save.winfo_rooty(), sell.winfo_rooty() + sell.winfo_height())
                self.assertLessEqual(save.winfo_rooty() + save.winfo_height(), dialog.winfo_rooty() + dialog.winfo_height())
                dialog.destroy()

    def test_default_random_range_has_only_two_shared_fields(self):
        self.assertEqual((self.app.interval.get(), self.app.interval_max.get()), ("150", "210"))
        self.assertEqual((self.app.jump.get(), self.app.jump_max.get()), ("150", "210"))
        self.app.jump.set("160")
        self.app.jump_max.set("200")
        self.assertEqual((self.app.interval.get(), self.app.interval_max.get()), ("160", "200"))
        self.root.geometry("760x520")
        self.root.update()
        variables = {str(var) for var in (self.app.interval, self.app.interval_max, self.app.jump, self.app.jump_max)}
        fields = [w for w in self.widgets(self.root) if isinstance(w, app_ui.ttk.Entry)
                  and str(w.cget("textvariable")) in variables]
        self.assertEqual(len(fields), 2)
        for field in fields:
            self.assertLessEqual(field.winfo_rootx() + field.winfo_width(), self.root.winfo_rootx() + 760)
            self.assertTrue(field.winfo_ismapped())

    def test_moving_between_jump_endpoints_does_not_save_half_edited_range(self):
        self.app.save_settings = Mock()
        self.app.jump.set("220")
        longest = next(w for w in self.widgets(self.root) if isinstance(w, app_ui.ttk.Entry)
                       and str(w.cget("textvariable")) == str(self.app.jump_max))
        with patch.object(self.root, "focus_get", return_value=longest):
            self.app._save_jump_if_changed(SimpleNamespace())
        self.app.save_settings.assert_not_called()
        self.app.jump_max.set("240")
        with patch.object(self.root, "focus_get", return_value=None):
            self.app._save_jump_if_changed(SimpleNamespace())
        self.app.save_settings.assert_called_once()

    def test_editor_saves_strategy_for_only_selected_item_without_starting(self):
        dialog = self.dialog()
        widgets = list(self.widgets(dialog))
        strategy = next(w for w in widgets if isinstance(w, app_ui.ttk.Checkbutton) and "开启策略挂单" in w.cget("text"))
        strategy.invoke()
        save = next(w for w in widgets if isinstance(w, app_ui.ttk.Button) and w.cget("text") == "保存规则")
        with patch.object(app_ui.messagebox, "showerror") as error:
            save.invoke()
        error.assert_not_called()
        self.assertFalse(self.app.rules[0].strategyEnabled)
        self.assertTrue(self.app.rules[1].strategyEnabled)
        self.assertEqual(self.app.rules[1].strategyThreshold, 50)
        self.assertEqual(self.driver.ledger.state["spent"], 123)
        self.driver.submit.assert_not_called()
        self.driver.pause.assert_not_called()
        self.driver.update_config.assert_called_once()

    def duration_choice(self, dialog):
        label = next(w for w in self.widgets(dialog)
                     if isinstance(w, app_ui.ttk.Label) and w.cget("text") == "上架时长")
        return next(w for w in label.master.grid_slaves(row=int(label.grid_info()["row"]), column=1)
                    if isinstance(w, app_ui.ttk.Combobox))

    def dialog_button(self, dialog, text):
        return next(w for w in self.widgets(dialog)
                    if isinstance(w, app_ui.ttk.Button) and w.cget("text") == text)

    def test_duration_options_save_and_reopen_each_value_for_selected_item(self):
        for hours in (2, 8, 24):
            with self.subTest(hours=hours):
                dialog = self.dialog()
                choice = self.duration_choice(dialog)
                self.assertEqual(tuple(choice.cget("values")), ("2 小时", "8 小时", "24 小时"))
                self.assertEqual(str(choice.cget("state")), "readonly")
                choice.set(f"{hours} 小时")
                with patch.object(app_ui.messagebox, "showerror") as error:
                    self.dialog_button(dialog, "保存规则").invoke()
                error.assert_not_called()
                self.assertEqual(self.app.rules[1].sellDuration, hours)
                self.assertEqual(self.app.rules[0].sellDuration, 24)
                saved = self.core.save_config.call_args.args[1]
                self.assertEqual(saved.rules[1].sellDuration, hours)
                self.assertEqual(self.app.table.set("1", "sellDuration"), f"{hours} 小时")
                reopened = self.dialog()
                self.assertEqual(self.duration_choice(reopened).get(), f"{hours} 小时")
                reopened.destroy()
        self.assertEqual(self.driver.ledger.state["spent"], 123)
        self.driver.submit.assert_not_called()
        self.driver.pause.assert_not_called()

    def test_duration_choices_are_independent_between_items(self):
        for index, hours in ((0, 8), (1, 24)):
            dialog = self.dialog(index)
            self.duration_choice(dialog).set(f"{hours} 小时")
            with patch.object(app_ui.messagebox, "showerror") as error:
                self.dialog_button(dialog, "保存规则").invoke()
            error.assert_not_called()
        self.assertEqual([rule.sellDuration for rule in self.app.rules], [8, 24])
        for index, hours in ((0, 8), (1, 24)):
            reopened = self.dialog(index)
            self.assertEqual(self.duration_choice(reopened).get(), f"{hours} 小时")
            self.assertEqual(self.app.table.set(str(index), "sellDuration"), f"{hours} 小时")
            reopened.destroy()

    def test_cancelled_duration_edit_keeps_default_and_does_not_save(self):
        dialog = self.dialog()
        self.assertEqual(self.duration_choice(dialog).get(), "24 小时")
        self.duration_choice(dialog).set("2 小时")
        self.dialog_button(dialog, "取消").invoke()
        self.assertEqual(self.app.rules[1].sellDuration, 24)
        self.core.save_config.assert_not_called()
        self.driver.update_config.assert_not_called()
        reopened = self.dialog()
        self.assertEqual(self.duration_choice(reopened).get(), "24 小时")
        reopened.destroy()

    def test_buy_editor_shows_run_and_remaining_quantity_while_editing(self):
        dialog = self.dialog()
        labels = [w for w in self.widgets(dialog) if isinstance(w, app_ui.ttk.Label)]
        progress = next(w for w in labels if w.cget("textvariable") and
                        "本轮已买" in str(self.root.getvar(w.cget("textvariable"))))
        self.assertIn("本轮已买 1 个", self.root.getvar(progress.cget("textvariable")))
        self.assertIn("还可买 0 个", self.root.getvar(progress.cget("textvariable")))
        label = next(w for w in labels if w.cget("text") == "本阶段买入上限")
        entry = next(w for w in label.master.grid_slaves(row=int(label.grid_info()["row"]), column=1)
                     if isinstance(w, app_ui.ttk.Entry))
        entry.delete(0, "end")
        entry.insert(0, "3")
        self.assertIn("还可买 2 个", self.root.getvar(progress.cget("textvariable")))
        self.assertEqual(self.app.rules[1].buyCap, 1)
        self.assertEqual(self.driver.ledger.state["bought"]["3372"], 4)
        self.assertTrue(any("须勾选「允许买入」" in w.cget("text") for w in labels))
        self.assertTrue(any("每次明确点击「开始运行」" in w.cget("text") for w in labels))
        self.assertTrue(any("自动恢复都不会重置" in w.cget("text") for w in labels))

    def test_minimum_window_keeps_three_buy_blockers_and_budget_visible(self):
        self.app.rules[0] = desktop.Rule(3371, buyEnabled=False, buyMax=20, buyBatch=2, buyCap=2)
        self.app.config = desktop.Config(budget=40, rules=tuple(self.app.rules))
        self.app.driver.ledger.state["spent"] = 137
        self.app._latest_snapshot = {**self.app._latest_snapshot, "runId": "ui-test-run", "runSpent": 40, "runBuyCount": 2,
                                    "items": [{"id": 3371, "bought": 9, "runBought": 2}]}
        self.root.geometry("760x520")
        self.app.table.selection_set("0")
        self.app.refresh_rules()
        self.root.update()
        hint = self.app.rule_hint.get()
        for text in ("未勾选买入", "本轮预算为 0 或已用完", "本轮数量已达上限"):
            self.assertIn(text, hint)
        self.assertGreaterEqual(self.app.table.winfo_height(), 64)
        self.assertGreaterEqual(self.app.tabs.winfo_height(), 125)
        budget = next(w for w in self.widgets(self.root) if isinstance(w, app_ui.ttk.Label)
                      and str(w.cget("textvariable")) == str(self.app.budget_hint))
        self.assertLessEqual(budget.winfo_rootx() + budget.winfo_width(), self.root.winfo_rootx() + 760)
        self.assertIn("本轮已花 0金0银40铜", self.app.budget_hint.get())
        self.assertIn("可用 0金0银0铜", self.app.budget_hint.get())

    def test_waiting_rows_have_no_running_color_and_restart_needs_start(self):
        self.driver.active = self.driver.waiting_ah = True
        self.app._latest_snapshot = {**self.app._latest_snapshot, "running": True}
        self.app.refresh_rules()
        for row in self.app.table.get_children():
            self.assertEqual(self.app.table.set(row, "state"), "等待拍卖行")
            self.assertNotIn("running", self.app.table.item(row, "tags"))
        self.driver.waiting_ah = False
        self.driver.waiting_ui = True
        self.app.refresh_rules()
        self.assertEqual(self.app.table.set("0", "state"), "等待手动操作结束")
        self.assertNotIn("running", self.app.table.item("0", "tags"))
        self.driver.waiting_ui = False
        self.driver.recovering = True
        self.app._latest_snapshot["running"] = False
        self.app.refresh_rules()
        self.assertEqual(self.app.table.set("0", "state"), "等待恢复")
        self.assertNotIn("running", self.app.table.item("0", "tags"))
        self.driver.recovering = False
        self.app.refresh_rules()
        self.assertEqual(self.app.table.set("0", "state"), "等待恢复")
        self.app._latest_snapshot["running"] = True
        self.app.refresh_rules()
        self.assertEqual(self.app.table.set("0", "state"), "运行中")
        self.assertIn("running", self.app.table.item("0", "tags"))
        self.driver.stop.set()
        self.app.refresh_rules()
        self.assertEqual(self.app.table.set("0", "state"), "已结束")
        self.assertNotIn("running", self.app.table.item("0", "tags"))
        self.driver.active = False
        self.driver.stop.clear()
        self.app._latest_snapshot["ah"] = True
        self.app.refresh_rules()
        self.assertEqual(self.app.table.set("0", "state"), "已结束")
        self.driver.submit.assert_not_called()

    def test_progress_refresh_updates_cells_without_rebuilding_or_losing_selection(self):
        self.app.table.selection_set("1")
        self.app._latest_snapshot["ruleProgress"] = {"runId": "ui-test-run", "items": {
            "3371": {"bought": 2, "sold": 7, "listed": 10},
            "3372": {"bought": 0, "sold": 3, "listed": 5}}}
        with patch.object(self.app.table, "delete", wraps=self.app.table.delete) as delete:
            self.app._refresh_rule_progress()
            self.assertEqual(self.app.table.set("0", "buyCap"), "2 / 1")
            self.assertEqual(self.app.table.set("0", "sellProgress"), "7 / 10")
            self.app._latest_snapshot["ruleProgress"]["items"]["3371"].update(sold=9, listed=8)
            self.app._refresh_rule_progress()
            self.assertEqual(self.app.table.set("0", "sellProgress"), "9 / 8")
            delete.assert_not_called()
        self.assertEqual(self.app.table.selection(), ("1",))

    def test_duration_and_progress_columns_do_not_shift_strategy_toggle(self):
        self.app._toggle_rule = Mock()
        self.app.edit_rule = Mock()
        event = SimpleNamespace(x=1, y=1)
        columns = tuple(self.app.table["columns"])
        for column in ("sellDuration", "sellProgress"):
            with self.subTest(column=column), \
                    patch.object(self.app.table, "identify_region", return_value="cell"), \
                    patch.object(self.app.table, "identify_row", return_value="0"), \
                    patch.object(self.app.table, "identify_column", return_value=f"#{columns.index(column) + 1}"):
                self.app.toggle_rule(event)
                self.app._toggle_rule.assert_not_called()
                self.app._double_rule(event)
                self.app.edit_rule.assert_called_once()
                self.app.edit_rule.reset_mock()
        with patch.object(self.app.table, "identify_region", return_value="cell"), \
                patch.object(self.app.table, "identify_row", return_value="0"), \
                patch.object(self.app.table, "identify_column", return_value=f"#{columns.index('strategyEnabled') + 1}"):
            self.app.toggle_rule(event)
        self.app._toggle_rule.assert_called_once_with(0, "strategyEnabled")

    def test_second_page_toggle_and_sorted_delete_keep_the_original_rule_identity(self):
        self.app.rules = [desktop.Rule(3371 + index, sellBatch=5, maxListed=20) for index in range(23)]
        self.app.refresh_rules()
        self.app._change_table_page(self.app.table, 1)
        self.app.table.selection_set("12")
        with patch.object(app_ui.messagebox, "showerror", side_effect=AssertionError("unexpected validation dialog")):
            self.app._toggle_rule(12, "sellEnabled")
        self.assertFalse(self.app.rules[12].sellEnabled)
        self.assertTrue(all(rule.sellEnabled for index, rule in enumerate(self.app.rules) if index != 12))
        self.app._sort_table(self.app.table, "itemId")
        self.app._sort_table(self.app.table, "itemId")
        self.assertEqual(self.app.table.selection(), ("12",))
        selected_id = self.app.rules[12].itemId
        with patch.object(app_ui.messagebox, "askyesno", return_value=True):
            self.app.delete_rule()
        self.assertNotIn(selected_id, [rule.itemId for rule in self.app.rules])
        self.assertEqual(len(self.app.rules), 22)
        self.assertIsNone(self.app.table._pager["selected"])

    def rule_click(self, index, state=0, column="itemId"):
        event = SimpleNamespace(x=1, y=1, state=state)
        with patch.object(self.app.table, "identify_region", return_value="cell"), \
                patch.object(self.app.table, "identify_row", return_value=str(index)), \
                patch.object(self.app, "_rule_column", return_value=column):
            return self.app.toggle_rule(event)

    def many_rules(self):
        self.app.rules = [desktop.Rule(3371 + index, sellBatch=5, maxListed=20) for index in range(23)]
        self.app.refresh_rules()

    def test_rule_search_trims_id_substrings_and_finds_rules_beyond_current_page(self):
        self.many_rules()
        rules, config, applied = self.app.rules, self.app.config, self.driver.config
        self.app._change_table_page(self.app.table, 2)
        with patch.object(self.app, "_refresh_history_choices") as history, \
                patch.object(self.app, "_refresh_market") as market:
            self.app.rule_search.set("  3383  ")
        self.assertEqual(self.app.table.get_children(), ("12",))
        self.assertEqual(self.app.table.set("12", "itemId"), "3383")
        self.assertEqual(self.app._rule_row_id("12"), 3383)
        self.assertEqual(self.app.table._pager["page"], 0)
        self.assertIs(self.app.rules, rules)
        self.assertIs(self.app.config, config)
        self.assertIs(self.driver.config, applied)
        self.core.save_config.assert_not_called()
        self.driver.update_config.assert_not_called()
        self.driver.submit.assert_not_called()
        history.assert_not_called()
        market.assert_not_called()
        self.app.rule_search.set("  338  ")
        self.assertEqual([row.identity for row in self.app.table._pager["rows"]], list(range(3380, 3390)))

    def test_rule_search_matches_chinese_and_casefolded_names_and_whitespace_clears(self):
        self.many_rules()
        self.app.item_names = {3372: "空瓶", 3383: "铜质空瓶", 3392: "Silver HERB", 3393: "Straße"}
        for query, expected in ((" 瓶 ", {3372, 3383}), (" herb ", {3392}), (" STRASSE ", {3393})):
            with self.subTest(query=query):
                self.app.rule_search.set(query)
                self.assertEqual({row.identity for row in self.app.table._pager["rows"]}, expected)
        self.app.rule_search.set("   ")
        self.assertEqual(len(self.app.table._pager["rows"]), 23)

    def test_rule_search_empty_result_clears_rows_selection_anchor_and_escape_restores_rules(self):
        self.many_rules()
        self.app._select_all_rules()
        self.app.table._pager["anchor"] = 3371
        self.app.rule_search.set("无匹配名称")
        self.root.update()
        self.assertEqual(self.app.table.get_children(), ())
        self.assertEqual(self.app._selected_rule_ids(), set())
        self.assertIsNone(self.app.table._pager["selected"])
        self.assertIsNone(self.app.table._pager["anchor"])
        self.assertEqual(int(self.app.table.cget("height")), 1)
        self.assertIn("没有匹配", self.app.rule_hint.get())
        self.app.rule_search_entry.focus_force()
        self.app.rule_search_entry.event_generate("<Escape>")
        self.root.update()
        self.assertEqual(self.app.rule_search.get(), "")
        self.assertEqual(len(self.app.table._pager["rows"]), 23)
        self.assertEqual(self.app._selected_rule_ids(), set())

    def test_rule_search_ctrl_a_selects_all_matching_pages_and_drops_hidden_selection(self):
        self.many_rules()
        self.app._select_all_rules()
        self.app.rule_search.set("8")
        matching = {3378, *range(3380, 3390)}
        self.assertEqual(self.app._selected_rule_ids(), matching)
        self.app.table.selection_remove(*self.app.table.selection())
        self.app._select_all_rules()
        self.assertEqual(self.app._selected_rule_ids(), matching)
        self.app._change_table_page(self.app.table, 1)
        self.assertEqual(self.app.table.selection(), ("18",))
        self.assertEqual(int(self.app.table.cget("height")), 1)
        self.app.rule_search.set("3383")
        self.assertEqual(self.app._selected_rule_ids(), {3383})
        self.app._clear_rule_search()
        self.assertEqual(self.app._selected_rule_ids(), {3383})
        self.app._select_all_rules()
        self.assertEqual(len(self.app._selected_rule_ids()), 23)

    def test_rule_search_sort_and_wheel_keep_pagination_and_toggle_original_id(self):
        self.many_rules()
        self.app.rule_search.set("8")
        self.app._sort_table(self.app.table, "itemId")
        self.app._sort_table(self.app.table, "itemId")
        self.assertEqual(self.app.table.get_children()[0], "18")
        self.rule_click(18, column="sellEnabled")
        self.assertFalse(self.app.rules[18].sellEnabled)
        self.assertTrue(all(rule.sellEnabled for n, rule in enumerate(self.app.rules) if n != 18))
        self.app._page_wheel(self.app.table, SimpleNamespace(delta=-120, state=0))
        self.assertEqual(self.app.table._pager["page"], 1)
        self.assertEqual(self.app.table.get_children(), ("7",))
        self.assertEqual(int(self.app.table.cget("height")), 1)
        self.assertEqual(self.app.table._pager["sort"], ("itemId", True))

    def test_rule_search_batch_delete_never_deletes_hidden_previously_selected_rules(self):
        self.many_rules()
        original = list(self.app.rules)
        self.app._select_all_rules()
        self.app.rule_search.set("3383")
        with patch.object(app_ui.messagebox, "askyesno", return_value=True):
            self.app.delete_rule()
        self.assertEqual(self.app.rules, [rule for rule in original if rule.itemId != 3383])
        self.assertEqual(len(self.app.rules), 22)
        self.assertEqual(self.app.table.get_children(), ())
        self.assertEqual(self.app._selected_rule_ids(), set())

    def test_rule_search_name_refresh_rechecks_matches_without_restoring_hidden_selection(self):
        self.many_rules()
        self.app.item_names = {3383: "空瓶"}
        self.app.rule_search.set("空瓶")
        self.app._select_all_rules()
        with patch.object(Path, "write_text"), patch.object(app_ui.os, "replace"):
            self.app.update_names([{"id": 3383, "name": "草药"}, {"id": 3393, "name": "特效空瓶"}])
        self.assertEqual(self.app.table.get_children(), ("22",))
        self.assertEqual(self.app._selected_rule_ids(), set())
        self.core.save_config.assert_not_called()
        self.driver.update_config.assert_not_called()

    def test_rule_search_context_delete_keeps_captured_id_after_filter_change_and_reindex(self):
        self.many_rules()
        self.app.rule_search.set("3383")
        delete = self.context_command(12, 1)
        self.app.rules = self.app.rules[1:]
        self.app.rule_search.set("3372")
        self.app.refresh_rules()
        expected = [rule for rule in self.app.rules if rule.itemId != 3383]
        with patch.object(app_ui.messagebox, "askyesno", return_value=True):
            delete()
        self.assertEqual(self.app.rules, expected)
        self.assertEqual(self.app.table.set("0", "itemId"), "3372")

    def test_rule_search_edit_id_or_add_hidden_rule_does_not_select_wrong_visible_row(self):
        self.many_rules()
        self.app.rule_search.set("3383")
        dialog = self.dialog(12)
        entry = next(w for w in self.widgets(dialog) if isinstance(w, app_ui.ttk.Entry))
        entry.delete(0, "end")
        entry.insert(0, "9900")
        save = next(w for w in self.widgets(dialog) if isinstance(w, app_ui.ttk.Button) and w.cget("text") == "保存规则")
        with patch.object(app_ui.messagebox, "showerror", side_effect=AssertionError("unexpected validation dialog")):
            save.invoke()
        self.assertEqual(self.app.rules[12].itemId, 9900)
        self.assertEqual(self.app.table.get_children(), ())
        self.assertEqual(self.app._selected_rule_ids(), set())
        dialog = self.dialog(adding=True)
        entry = next(w for w in self.widgets(dialog) if isinstance(w, app_ui.ttk.Entry))
        entry.insert(0, "9901")
        save = next(w for w in self.widgets(dialog) if isinstance(w, app_ui.ttk.Button) and w.cget("text") == "保存规则")
        with patch.object(app_ui.messagebox, "showerror", side_effect=AssertionError("unexpected validation dialog")):
            save.invoke()
        self.assertEqual(self.app.rules[-1].itemId, 9901)
        self.assertEqual(self.app.table.get_children(), ())
        self.assertEqual(self.app._selected_rule_ids(), set())
        self.assertEqual(self.app.rule_search.get(), "3383")

    def test_rule_search_controls_and_actions_fit_minimum_window(self):
        self.root.geometry("760x520")
        self.root.update()
        caption = self.app.rule_search_entry.master.master
        for widget in self.widgets(caption):
            if isinstance(widget, (app_ui.ttk.Entry, app_ui.ttk.Button)):
                self.assertGreaterEqual(widget.winfo_rootx(), self.root.winfo_rootx())
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(), self.root.winfo_rootx() + 760)
                self.assertGreater(widget.winfo_width(), 1)
        title = next(w for w in caption.winfo_children() if isinstance(w, app_ui.ttk.Label) and w.cget("text") == "物品规则")
        self.assertLess(title.winfo_rootx(), self.app.rule_search_entry.winfo_rootx())
        self.assertLess(abs(title.winfo_rooty() - self.app.rule_search_entry.winfo_rooty()), 15)

    def context_command(self, index, command):
        with patch.object(self.app.table, "identify_region", return_value="cell"), \
                patch.object(self.app.table, "identify_row", return_value=str(index)), \
                patch.object(app_ui.tk, "Menu") as menu:
            self.app._rule_menu(SimpleNamespace(x=1, y=1, x_root=2, y_root=2))
        return menu.return_value.add_command.call_args_list[command].kwargs["command"]

    def test_ctrl_shift_and_ctrl_a_preserve_identity_across_pages(self):
        self.many_rules()
        self.rule_click(1)
        self.rule_click(3, state=4, column="enabled")
        self.assertTrue(all(rule.enabled for rule in self.app.rules))
        self.app._change_table_page(self.app.table, 1)
        self.rule_click(12, state=4)
        self.assertEqual(self.app._selected_rule_ids(), {3372, 3374, 3383})
        self.app._change_table_page(self.app.table, 0)
        self.assertEqual(self.app.table.selection(), ("1", "3"))
        self.app._change_table_page(self.app.table, 1)
        self.rule_click(15, state=1)
        self.assertEqual(self.app._selected_rule_ids(), set(range(3383, 3387)))
        self.app._select_all_rules()
        self.assertEqual(len(self.app._selected_rule_ids()), 23)
        labels = [widget.cget("text") for widget in self.app.table._pager["frame"].winfo_children()
                  if isinstance(widget, app_ui.ttk.Label)]
        self.assertTrue(any("已选 23 项（跨页保留）" in text for text in labels))
        self.rule_click(11)
        self.assertEqual(self.app._selected_rule_ids(), {3382})

    def test_batch_delete_confirms_once_and_survives_sort_refresh_and_reindex(self):
        self.many_rules()
        self.rule_click(1)
        self.rule_click(3, state=4)
        self.app._change_table_page(self.app.table, 1)
        self.rule_click(12, state=4)
        selected = {3372, 3374, 3383}
        self.app._sort_table(self.app.table, "itemId")
        self.app._sort_table(self.app.table, "itemId")
        # An unrelated removal reuses each render iid; item identities remain selected.
        self.app.rules = self.app.rules[1:]
        self.app.refresh_rules()
        self.app._latest_snapshot["runSpent"] = 99
        self.app._refresh_rule_progress()
        expected = [rule for rule in self.app.rules if rule.itemId not in selected]
        with patch.object(app_ui.messagebox, "askyesno", return_value=True) as confirm:
            self.app.delete_rule()
        confirm.assert_called_once()
        self.assertIn("3 个", confirm.call_args.args[1])
        self.assertEqual(self.app.rules, expected)
        self.assertEqual(self.app._latest_snapshot["runSpent"], 99)
        self.driver.pause.assert_not_called()
        self.assertEqual(self.app._selected_rule_ids(), set())

    def test_cancel_batch_delete_and_multiselect_edit_leave_rules_unchanged(self):
        self.many_rules()
        self.app._select_all_rules()
        original = list(self.app.rules)
        with patch.object(app_ui.messagebox, "askyesno", return_value=False) as confirm:
            self.app.delete_rule()
        confirm.assert_called_once()
        self.core.save_config.assert_not_called()
        with patch.object(app_ui.tk, "Toplevel") as dialog:
            self.app.edit_rule()
        dialog.assert_not_called()
        self.assertIn("只选一个", self.app.status.get())
        self.assertEqual(self.app.rules, original)

    def test_context_delete_only_hits_captured_row_after_sort_and_reindex(self):
        self.many_rules()
        self.rule_click(1)
        self.rule_click(3, state=4)
        self.app._change_table_page(self.app.table, 1)
        delete = self.context_command(12, 1)
        self.app.rules = self.app.rules[1:]
        self.app.refresh_rules()
        self.app._sort_table(self.app.table, "itemId")
        expected = [rule for rule in self.app.rules if rule.itemId != 3383]
        with patch.object(app_ui.messagebox, "askyesno", return_value=True) as confirm:
            delete()
        confirm.assert_called_once()
        self.assertEqual(self.app.rules, expected)
        self.assertEqual(self.app._selected_rule_ids(), {3372, 3374})

    def test_context_edit_captures_id_and_blank_context_does_nothing(self):
        edit = self.context_command(1, 0)
        self.app.rules = self.app.rules[1:]
        self.app.refresh_rules()
        with patch.object(self.app, "edit_rule") as editor:
            edit()
        editor.assert_called_once_with(target_id=3372)
        with patch.object(self.app.table, "identify_region", return_value="nothing"), \
                patch.object(app_ui.tk, "Menu") as menu:
            self.app._rule_menu(SimpleNamespace(x=1, y=500))
        menu.assert_not_called()

    def test_removed_context_target_never_deletes_a_reused_row(self):
        delete = self.context_command(0, 1)
        self.app.rules = self.app.rules[1:]
        self.app.refresh_rules()
        with patch.object(app_ui.messagebox, "askyesno") as confirm:
            delete()
        confirm.assert_not_called()
        self.assertEqual([rule.itemId for rule in self.app.rules], [3372])
        self.core.save_config.assert_not_called()

    def test_open_editor_resolves_original_item_id_when_saving_after_reindex(self):
        dialog = self.dialog(1)
        self.app.rules = self.app.rules[1:]
        self.app.refresh_rules()
        save = next(widget for widget in self.widgets(dialog)
                    if isinstance(widget, app_ui.ttk.Button) and widget.cget("text") == "保存规则")
        with patch.object(app_ui.messagebox, "showerror", side_effect=AssertionError("unexpected validation dialog")):
            save.invoke()
        self.assertEqual([rule.itemId for rule in self.app.rules], [3372])
        self.assertEqual(len(self.core.save_config.call_args_list), 1)

    def test_removed_editor_target_cannot_overwrite_another_rule(self):
        dialog = self.dialog(0)
        self.app.rules = self.app.rules[1:]
        self.app.refresh_rules()
        save = next(widget for widget in self.widgets(dialog)
                    if isinstance(widget, app_ui.ttk.Button) and widget.cget("text") == "保存规则")
        with patch.object(app_ui.messagebox, "showerror") as error:
            save.invoke()
        error.assert_called_once()
        self.assertIn("已删除", error.call_args.args[1])
        self.assertEqual([rule.itemId for rule in self.app.rules], [3372])
        self.core.save_config.assert_not_called()
        dialog.destroy()

    def test_all_checkbuttons_use_checkmark_images_and_keep_ttk_behavior(self):
        dialog = self.dialog(0)
        checks = [widget for widget in self.widgets(self.root) if isinstance(widget, app_ui.ttk.Checkbutton)]
        self.assertEqual(len(checks), 5)  # Jump plus the four existing rule switches.
        style = app_ui.ttk.Style(self.root)
        def elements(layout):
            for name, options in layout:
                yield name
                yield from elements(options.get("children", ()))
        self.assertIn("App.Check.indicator", set(elements(style.layout("TCheckbutton"))))
        self.assertNotIn("Checkbutton.indicator", set(elements(style.layout("TCheckbutton"))))
        for control in checks:
            variable = control.cget("variable")
            before = self.root.getvar(variable)
            control.invoke()
            self.assertNotEqual(self.root.getvar(variable), before)
            control.state(["disabled"])
            current = self.root.getvar(variable)
            control.invoke()
            self.assertEqual(self.root.getvar(variable), current)
        self.assertEqual(app_ui.CHECKED, "✔")
        self.assertNotEqual(self.app._check_images[0].get(6, 11), self.app._check_images[1].get(6, 11))
        dialog.destroy()

    def test_both_main_tables_shrink_to_the_current_page_at_all_count_boundaries(self):
        for count in (0, 1, 9, 10, 11, 20, 21):
            self.app.rules = [desktop.Rule(3371 + index) for index in range(count)]
            self.app._market_display = None
            self.app.refresh_rules()
            items = [{"id": 3371 + index, "name": f"测试物品{index}", "price": 120, "rawPrice": 100,
                      "available": 20, "owned": 3, "bag": 5, "priceStatus": "valid"} for index in range(count)]
            self.app._snapshot({"ah": True, "items": items, "nextScan": 180})
            for page in range(max(1, (count + 9) // 10)):
                with self.subTest(count=count, page=page):
                    for table in (self.app.table, self.app.market):
                        self.app._change_table_page(table, page)
                    self.root.geometry("1120x900")
                    self.root.update()
                    for table in (self.app.table, self.app.market):
                        self.assertEqual(int(table.cget("height")), max(1, min(10, count - page * 10)))
                        self.assertEqual(table.winfo_height(), table.winfo_reqheight())
                        if table.get_children():
                            _, y, _, height = table.bbox(table.get_children()[-1])
                            self.assertGreater(height, 0)
                            self.assertLessEqual(y + height, table.winfo_height())

    def test_small_window_can_scroll_to_both_pagers_while_table_wheel_only_changes_page(self):
        self.app.rules = [desktop.Rule(3371 + index) for index in range(21)]
        self.app.refresh_rules()
        items = [{"id": 3371 + index, "name": f"测试物品{index}", "price": 120, "rawPrice": 100,
                  "available": 20, "owned": 3, "bag": 5, "priceStatus": "valid"} for index in range(21)]
        self.app._snapshot({"ah": True, "items": items, "nextScan": 180})
        self.root.geometry("760x520")
        self.root.update()
        canvas = self.app.workspace.canvas
        for table in (self.app.table, self.app.market):
            pager = table._pager["frame"]
            relative_bottom = pager.winfo_rooty() + pager.winfo_height() - self.app.workspace.content.winfo_rooty()
            canvas.yview_moveto(max(0, relative_bottom - canvas.winfo_height()) / self.app.workspace.content.winfo_height())
            self.root.update()
            self.assertGreaterEqual(pager.winfo_rooty(), canvas.winfo_rooty())
            self.assertLessEqual(pager.winfo_rooty() + pager.winfo_height(), canvas.winfo_rooty() + canvas.winfo_height())
            before = canvas.yview()
            table.event_generate("<MouseWheel>", delta=-120)
            self.assertEqual(table._pager["page"], 1)
            self.assertEqual(canvas.yview(), before)

    def trade_rows(self, start, end):
        return [{"id": i, "kind": "purchase", "itemId": 3371, "quantity": 1,
                 "costCopper": 12, "grossCopper": 0, "at": 1796342400 + i}
                for i in range(start, end + 1)]

    def show_trade_rows(self, start=1, end=200):
        self.app.tabs.select(self.app.log_panel)
        self.app._latest_snapshot["ruleProgress"] = {"runId": "ui-test-run", "tradeStartId": 0, "tradeEndId": None, "items": {}}
        self.app._sync_log_scope()
        self.app._logs_result(("ui-test-run", "latest", None, 0, None), {"available": True,
            "rows": self.trade_rows(start, end), "latest_id": end,
            "next_before_id": start, "has_more": start > 1})
        self.root.update()

    def test_trade_log_default_follows_and_manual_scroll_preserves_position(self):
        self.show_trade_rows()
        self.assertGreater(self.app.log.yview()[1], .99)
        self.app._log_scroll("moveto", 0.2)
        self.assertFalse(self.app._log_follow)
        before = self.app.log.get(self.app.log.index("@0,0"), self.app.log.index("@0,0") + " lineend")
        self.app._logs_result(("ui-test-run", "newer", 200, 0, None), {"available": True,
            "rows": self.trade_rows(201, 202), "latest_id": 202, "has_more": False})
        self.root.update()
        after = self.app.log.get(self.app.log.index("@0,0"), self.app.log.index("@0,0") + " lineend")
        self.assertEqual(before, after)
        self.assertFalse(self.app._log_follow)
        self.app._latest_log_view()
        self.app._logs_result(("ui-test-run", "newer", 202, 0, None), {"available": True,
            "rows": self.trade_rows(203, 203), "latest_id": 203, "has_more": False})
        self.root.update()
        self.assertTrue(self.app._log_follow)
        self.assertGreater(self.app.log.yview()[1], .99)
        self.assertEqual(self.app.log.get("1.0", "end").count("买入"), 203)

    def test_trade_log_older_prepend_and_duplicate_poll_do_not_move_or_repeat(self):
        self.show_trade_rows(101, 200)
        self.app._log_scroll("moveto", 0.3)
        before = self.app.log.get(self.app.log.index("@0,0"), self.app.log.index("@0,0") + " lineend")
        result = {"available": True, "rows": self.trade_rows(1, 100), "latest_id": 100,
                  "next_before_id": None, "has_more": False}
        self.app._logs_result(("ui-test-run", "older", 101, 0, None), result)
        self.root.update()
        self.assertEqual(before, self.app.log.get(self.app.log.index("@0,0"), self.app.log.index("@0,0") + " lineend"))
        self.assertEqual(self.app._log_latest_id, 200)
        self.app._logs_result(("ui-test-run", "newer", 199, 0, None), {
            "available": True, "rows": self.trade_rows(200, 200), "latest_id": 200, "has_more": False})
        self.assertEqual(self.app.log.get("1.0", "end").count("买入"), 200)

    def test_trade_log_selection_pauses_follow_until_cleared_at_bottom(self):
        self.show_trade_rows()
        self.app.log.tag_add("sel", "200.0", "200.5")
        self.app._log_user_view_changed()
        self.assertFalse(self.app._log_follow)
        self.app.log.tag_remove("sel", "1.0", "end")
        self.app._log_scroll("moveto", 1.0)
        self.assertTrue(self.app._log_follow)

    def test_new_run_clears_log_and_invalidates_prior_async_results(self):
        self.show_trade_rows()
        generation = self.app._read_generation["logs"]
        self.app._latest_snapshot.update(runId="new-run", ruleProgress={"runId": "new-run", "items": {}})
        self.app._sync_log_scope()
        self.assertEqual(self.app.log.get("1.0", "end").strip(), "")
        self.assertGreater(self.app._read_generation["logs"], generation)
        self.assertIsNone(self.app._log_scope)
        self.app._read.reset_mock()
        self.app._poll_trade_logs()
        self.app._read.assert_not_called()

    def test_run_log_freezes_scope_after_end_and_crosses_days_without_date_filter(self):
        self.show_trade_rows()
        self.app._latest_snapshot["ruleProgress"]["tradeEndId"] = 200
        self.app._sync_log_scope()
        self.app._read.reset_mock()
        self.app._poll_trade_logs()
        args = self.app._read.call_args.args[1]
        self.assertEqual(args, ("ui-test-run", "newer", 200, 0, 200))
        self.app._logs_result(args, {"available": True, "rows": [], "latest_id": 200, "has_more": False})
        self.app._read.reset_mock()
        self.app._log_next_poll = 0
        self.app._poll_trade_logs()
        self.app._read.assert_not_called()

    def test_rule_hint_tolerates_invalid_statistics_timestamp(self):
        self.app._latest_snapshot["ruleProgress"] = {"runId": "ui-test-run", "baselineAt": 10**15, "items": {}}
        self.app.table.selection_set("0")
        self.app._refresh_rule_hint()
        self.assertIn("起点待核实", self.app.rule_hint.get())

    def test_ended_log_catches_up_all_incremental_pages(self):
        self.show_trade_rows(1, 100)
        self.app._latest_snapshot["ruleProgress"]["tradeEndId"] = 500
        self.app._sync_log_scope()
        self.app._logs_result(("ui-test-run", "newer", 100, 0, 500), {
            "available": True, "rows": self.trade_rows(101, 300), "latest_id": 300, "has_more": True})
        self.app._read.reset_mock()
        self.app._log_next_poll = 0
        self.app._poll_trade_logs()
        self.app._read.assert_called_once_with("logs", ("ui-test-run", "newer", 300, 0, 500))
        self.app._logs_result(("ui-test-run", "newer", 300, 0, 500), {
            "available": True, "rows": self.trade_rows(301, 500), "latest_id": 500, "has_more": False})
        self.assertEqual(len(self.app._log_seen), 500)
        self.app._read.reset_mock()
        self.app._log_next_poll = 0
        self.app._poll_trade_logs()
        self.app._read.assert_not_called()

    def test_accounting_is_only_loaded_after_explicit_query(self):
        self.app.tabs.select(self.app.accounting_panel)
        self.root.update()
        self.app._read.assert_not_called()
        self.app.accounting_day.set(datetime.now().strftime("%Y-%m-%d"))
        self.app.load_accounting()
        self.assertTrue(self.app._accounting_requested)
        self.app._read.assert_called_with("accounting", (datetime.now().strftime("%Y-%m-%d"), None), automatic=False)

    def test_main_market_does_not_show_lifetime_trade_totals(self):
        self.assertNotIn("bought", self.app.market["columns"])
        self.assertNotIn("sold", self.app.market["columns"])


if __name__ == "__main__":
    unittest.main()
