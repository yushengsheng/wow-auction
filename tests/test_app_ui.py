"""UI safety checks, plus opt-in transparent Tk layout checks using a fake driver."""
from dataclasses import asdict, replace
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

import wow_auction.ui.app_ui as app_ui
import wow_auction.desktop as desktop


class Var:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value


class DisplayTests(unittest.TestCase):
    def test_paged_widths_follow_font_and_scaling_and_retry_failed_measurements(self):
        table = Mock(_pager={})
        settings = {("font", "actual", "named-font"): ("-size", 9), ("tk", "scaling"): 1.25}
        table.tk.call.side_effect = lambda *args: settings[args]
        font = Mock()
        font.measure.side_effect = [40, 50, 60, app_ui.tk.TclError("interrupted"), 70]
        with patch.object(app_ui.tkfont, "Font", return_value=font):
            def width(role="body"):
                return app_ui._column_measure(table, role, "named-font")("同一物品")

            self.assertEqual(width(), 40)
            self.assertEqual(width(), 40)
            self.assertEqual(width("alert"), 50)
            settings["font", "actual", "named-font"] = ("-size", 14)
            self.assertEqual(width(), 60)
            settings["tk", "scaling"] = 1.5
            with self.assertRaises(app_ui.tk.TclError):
                width()
            self.assertEqual(width(), 70)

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
        self.assertIn("卖出：市价未确认", text)

    def test_rule_conditions_explain_budget_cap_inventory_and_floor(self):
        rule = desktop.Rule(3371, buyMax=20, sellBatch=10, maxListed=20, sellMin=25)
        item = {"complete": True, "kind": "commodity", "rawPrice": 15,
                "priceStatus": "valid", "price": 15, "bag": 10, "owned": 0}
        self.assertIn("本轮预算为 0 或已用完", app_ui.rule_condition_text(rule, item, 100, 100))
        self.assertIn("市价低于指定底价", app_ui.rule_condition_text(rule, item, 100))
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
        app.budget = Var(12345)
        app.status, app.table = Mock(), Mock()
        app._append_status = Mock()
        app._config_request = None
        app.refresh_rules = Mock()
        app.root = None
        return app

    def test_idle_toggle_saves_without_pausing_or_resuming(self):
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

    def test_continue_after_archived_pause_queues_reconfirmation_instead_of_requiring_new_run(self):
        app = self.make_app([desktop.Rule(3371)])
        app.driver.paused = True
        app.driver.pause_confirmed = False
        app.driver.stop_settled_unconfirmed = True
        app._pending_operation = Mock(return_value=None)
        app.issue = Mock()
        app.toggle_run()
        app.issue.assert_called_once_with("RESUME")
        app.driver.retry_pause.assert_not_called()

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

    def test_end_clears_pending_request_without_resuming(self):
        app = self.make_app([desktop.Rule(3371)])
        app._operation_request = ("request1", "START")
        app.pause()
        app.driver.pause.assert_called_once()
        app.driver.submit.assert_not_called()
        self.assertIsNone(app._operation_request)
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
        self.assertIn("逐物品处理", app.metrics.set.call_args.args[0])
        self.assertNotIn("1–3 秒", app.metrics.set.call_args.args[0])

    def test_invalid_money_budget_names_visible_field(self):
        app = self.make_app([])
        app.budget = Mock()
        app.budget.get.side_effect = desktop.ValidationError("金银铜输入无效")
        with self.assertRaisesRegex(desktop.ValidationError, "本轮买入预算"):
            app.read_config()

    def test_jump_range_is_independent_of_legacy_cycle_fields(self):
        app = self.make_app([desktop.Rule(3371)])
        app.config = replace(app.config, interval=180, interval_max=230, jump_interval=155, jump_interval_max=205)
        app._latest_snapshot = {"runId": "keep", "runSpent": 20, "runBuyCount": 1}
        config = app.read_config()
        self.assertEqual((config.interval, config.interval_max), (150, 210))
        self.assertEqual((config.jump_interval, config.jump_interval_max), (155, 205))
        self.assertEqual(app._latest_snapshot, {"runId": "keep", "runSpent": 20, "runBuyCount": 1})
        app.driver.submit.assert_not_called()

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

    def test_idle_confirmed_delete_saves_without_pause(self):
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
        self.assertEqual(app_ui.serial_rule_state(rule, {}), "已结束")
        self.assertEqual(app_ui.serial_rule_state(rule, {}, active=True), "等待中")
        self.assertEqual(app_ui.serial_rule_state(replace(rule, enabled=False), {}, active=True), "未启用")

    def test_current_item_waiting_for_auction_and_ending_overrides_old_execution(self):
        rule = desktop.Rule(3371)
        snapshot = {"execution": {"itemId": 3371, "stage": "wait_ah"}}
        self.assertEqual(app_ui.serial_rule_state(rule, snapshot, active=True), "等待拍卖行")
        self.assertEqual(app_ui.serial_rule_state(rule, snapshot), "已结束")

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

    def test_removed_manual_recovery_entries_are_absent(self):
        self.assertFalse(hasattr(app_ui.App, "recheck_pending"))
        self.assertFalse(hasattr(app_ui.App, "recover_pending"))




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
                    patch('wow_auction.ui.installer_ui.InstallerDialog') as installer:
                self.app.install_addon()
                installer.assert_not_called()
                self.assertIsNone(self.app._installer_dialog)
                error.assert_called_once_with("配对失败", "配对码不正确，未开始安装", parent=self.app.root)

    def test_cancel_does_not_create_installer_or_report_error(self):
        with patch.object(app_ui.simpledialog, "askstring", return_value=None), \
                patch.object(app_ui.messagebox, "showerror") as error, \
                patch('wow_auction.ui.installer_ui.InstallerDialog') as installer:
            self.app.install_addon()
        installer.assert_not_called()
        error.assert_not_called()
        self.assertIsNone(self.app._installer_dialog)

    @patch.object(app_ui, "_INSTALLER_PROMPT_DIGEST", app_ui.hashlib.sha256(b"sample-code").hexdigest())
    def test_correct_code_opens_installer_with_masked_prompt(self):
        with patch.object(app_ui.simpledialog, "askstring", return_value="sample-code") as prompt, \
                patch.object(app_ui.messagebox, "showerror") as error, \
                patch('wow_auction.ui.installer_ui.InstallerDialog') as installer:
            self.app.install_addon()
        prompt.assert_called_once_with("安装插件", "输入配对码", parent=self.app.root, show="*")
        installer.assert_called_once_with(self.app)
        self.assertIs(self.app._installer_dialog, installer.return_value)
        error.assert_not_called()

    @patch.object(app_ui, "_INSTALLER_PROMPT_DIGEST", app_ui.hashlib.sha256(b"sample-code").hexdigest())
    def test_reopening_requires_pairing_again(self):
        with patch.object(app_ui.simpledialog, "askstring", side_effect=("sample-code", None)) as prompt, \
                patch('wow_auction.ui.installer_ui.InstallerDialog') as installer:
            self.app.install_addon()
            self.app._installer_dialog = None
            self.app.install_addon()
        self.assertEqual(prompt.call_count, 2)
        installer.assert_called_once_with(self.app)
        self.assertIsNone(self.app._installer_dialog)

    def test_active_operations_and_existing_dialog_keep_their_guards(self):
        with patch.object(app_ui.simpledialog, "askstring") as prompt, \
                patch('wow_auction.ui.installer_ui.InstallerDialog') as installer:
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
        app._read_generation = dict.fromkeys(("history", "logs", "logs"), 0)
        app.read_results = queue.Queue()
        app.core = SimpleNamespace(ROOT=Path("unused-synthetic-root"))
        app._logs_result = Mock()
        self.workers = []

        def deferred_thread(*, target, **kwargs):
            self.workers.append(target)
            thread = Mock()
            thread.is_alive.return_value = False
            return thread

        self.thread_patch = patch('wow_auction.ui.app_ui.threading.Thread', side_effect=deferred_thread)
        self.thread_patch.start()
        self.addCleanup(self.thread_patch.stop)
        self.reader_patch = patch('wow_auction.storage.trade_log.load_trade_log', return_value={"rows": []})
        self.reader = self.reader_patch.start()
        self.addCleanup(self.reader_patch.stop)

    def complete(self, index):
        self.workers[index]()
        self.app._poll_reads()

    def test_automatic_refresh_publishes_slow_result_and_keeps_one_successor(self):
        app = self.app
        app._read("logs", ("run1", "latest", None, 0, None))
        for _ in range(40):
            app._read("logs", ("run1", "latest", None, 0, None), automatic=True)
        self.assertEqual(app._read_generation["logs"], 1)
        self.assertEqual(len(self.workers), 1)
        self.assertEqual(len(app._read_pending), 1)
        self.complete(0)
        app._logs_result.assert_called_once_with(("run1", "latest", None, 0, None), {"rows": []})
        self.assertEqual(len(self.workers), 2)
        self.complete(1)
        self.assertEqual(app._logs_result.call_count, 2)
        self.assertFalse(app._read_busy)
        self.assertIsNone(app._read_active)

    def test_explicit_filter_change_rejects_old_result_and_auto_keeps_new_request(self):
        app = self.app
        app._read("logs", ("run1", "latest", None, 0, None))
        app._read("logs", ("run2", "latest", None, 100, None))
        for _ in range(10):
            app._read("logs", ("run2", "latest", None, 100, None), automatic=True)
        self.assertEqual(app._read_generation["logs"], 2)
        self.complete(0)
        app._logs_result.assert_not_called()
        self.complete(1)
        app._logs_result.assert_called_once()
        self.assertEqual(self.reader.call_args.kwargs["min_id"], 100)


    def test_failed_read_is_visible_then_pending_refresh_recovers(self):
        app = self.app
        self.reader.side_effect = [OSError("synthetic"), {"rows": [1]}]
        app._read("logs", ("run1", "latest", None, 0, None))
        app._read("logs", ("run1", "latest", None, 0, None), automatic=True)
        self.complete(0)
        self.assertIn("error", app._logs_result.call_args.args[1])
        self.complete(1)
        app._logs_result.assert_called_with(("run1", "latest", None, 0, None), {"rows": [1]})


    def test_close_drops_pending_reads_and_waits_for_owned_reader(self):
        app = self.app
        app.root, app.driver, app.status, app.chart_interaction = Mock(), Mock(), Mock(), Mock()
        app.driver.thread.is_alive.return_value = False
        app._read("logs", ("run1", "latest", None, 0, None))
        app._read("logs", ("run1", "latest", None, 0, None), automatic=True)
        app._read_thread.is_alive.return_value = True
        app.close()
        self.assertFalse(app._read_pending)
        app._read("logs", ("run1", "latest", None, 0, None))
        self.assertEqual(len(self.workers), 1)
        self.complete(0)
        app._logs_result.assert_not_called()
        app._finish_close()
        app.root.destroy.assert_not_called()
        app._read_thread.is_alive.return_value = False
        app._finish_close()
        app.root.destroy.assert_called_once()

    def test_reader_does_not_keep_ui_alive_on_worker_thread(self):
        app = self.app
        reference = weakref.ref(app)
        results = app.read_results
        app._read("logs", ("run1", "latest", None, 0, None))
        self.app = None
        del app
        gc.collect()
        self.assertIsNone(reference())
        self.workers[0]()
        self.assertEqual(results.get_nowait()[3], {"rows": []})


class ReadRecoveryTests(unittest.TestCase):

    def test_expected_cancel_and_pending_are_not_errors_but_actual_failures_are(self):
        app = object.__new__(app_ui.App)
        app._record_log_error = Mock()
        for result in ({"ok": True}, {"ok": False, "error": "请求已取消"},
                       {"ok": False, "error": "行情正在释放", "severity": "info"},
                       {"ok": False, "error": "停止请求已被新操作替代", "severity": "info"}):
            app._request_log_error(result)
        app._record_log_error.assert_not_called()
        app._request_log_error({"ok": False, "error": "接口错误", "request": "test1"})
        app._record_log_error.assert_called_once_with(("request", "test1"), "接口错误")

    def test_unconfirmed_item_operation_is_red_error_input_with_item_and_quantity(self):
        app = object.__new__(app_ui.App)
        app._record_log_error = Mock()
        app._operation_log_error({"type": "sell_unconfirmed", "status": "unconfirmed", "pending": {
            "session": "test", "actionId": "1", "intent": {"itemId": 3371, "qty": 2}}})
        self.assertIn("未确认", app._record_log_error.call_args.args[1])
        self.assertEqual(app._record_log_error.call_args.kwargs, {"item_id": 3371, "quantity": 2})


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
        self.driver = SimpleNamespace(config=None, active=False, waiting_ah=False, recovering=False, updating=False,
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
        self.root.title("魔兽拍卖助手 · UI隔离测试")
        self.app.item_names = {3371: "空瓶", 3372: "铅瓶"}
        self.app._latest_snapshot = {"ah": True, "nextScan": 80, "spent": 123, "buyCount": 13,
                                    "runId": "ui-test-run", "runSpent": 20, "runBuyCount": 1,
                                    "items": [{"id": 3372, "bought": 4, "runBought": 1}]}
        self.app._read = Mock()
        self.root.deiconify()
        self.root.update()

    def tearDown(self):
        self.app._closed = True
        self.app.inventory_panel.close()
        for after in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(after)
        self.root.destroy()
        # Release destroyed Tk variables on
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

    def guardian_dialog(self):
        original = app_ui.tk.Toplevel

        def transparent(*args, **kwargs):
            result = original(*args, **kwargs)
            result.attributes("-alpha", 0)
            return result

        with patch.object(app_ui.tk, "Toplevel", side_effect=transparent):
            self.app.guardian_settings_button.invoke()
        return self.app._guardian_settings.window

    def test_minimum_and_normal_windows_keep_actions_and_save_accessible(self):
        self.app.config = desktop.Config(budget=100000000, rules=tuple(self.app.rules))
        self.app._latest_snapshot.update(runId="layout-run", runSpent=99999999, reservedSpent=1)
        self.app._refresh_budget_hint()
        for width, height in ((760, 520), (1120, 720)):
            with self.subTest(size=(width, height)):
                self.root.geometry(f"{width}x{height}")
                self.root.update()
                self.assertGreaterEqual(self.app.table.winfo_height(), 64)
                self.assertGreaterEqual(self.app.tabs.winfo_height(), 125)
                self.assertFalse(any(isinstance(w, app_ui.ttk.Button) and w.cget("text") == "高级设置"
                                     for w in self.widgets(self.root)))
                self.assertFalse(hasattr(self.app, "settings_dialog"))
                self.assertFalse(hasattr(self.app, "reset_counters"))
                labels = [w for w in self.widgets(self.root) if isinstance(w, app_ui.ttk.Label)]
                guidance = [w for w in labels if "暂停保留本轮" in w.cget("text")]
                self.assertEqual(len(guidance), 1)
                self.assertIn("停止全部自动操作", guidance[0].cget("text"))
                self.assertLessEqual(guidance[0].winfo_rootx() + guidance[0].winfo_width(), self.root.winfo_rootx() + width)
                budget_note = next(w for w in labels if str(w.cget("textvariable")) == str(self.app.budget_hint))
                self.assertGreaterEqual(budget_note.winfo_rootx(), self.app.budget.winfo_rootx() + self.app.budget.winfo_width())
                self.assertLess(budget_note.winfo_rooty(), self.app.budget.winfo_rooty() + self.app.budget.winfo_height())
                self.assertGreater(budget_note.winfo_rooty() + budget_note.winfo_height(), self.app.budget.winfo_rooty())
                self.assertLessEqual(budget_note.winfo_rootx() + budget_note.winfo_width(), self.root.winfo_rootx() + width)
                self.assertLessEqual(budget_note.winfo_reqheight(), budget_note.winfo_height())
                self.assertLessEqual(budget_note.winfo_rootx() + budget_note.winfo_width(),
                    self.app.guardian_settings_button.winfo_rootx() if width == 1120 else self.root.winfo_rootx() + width)
                for widget in self.widgets(self.root):
                    if isinstance(widget, app_ui.ttk.Button) and widget.cget("text") in ("安装插件", "结束", "开始运行", "保存预算", "守护设置", "异常"):
                        self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(), self.root.winfo_rootx() + width)
                        self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(), self.root.winfo_rooty() + height)
                self.assertLess(self.app.install_button.winfo_rootx(), self.app.start_button.winfo_rootx())
                dialog = self.dialog()
                book = next(w for w in self.widgets(dialog) if isinstance(w, app_ui.ttk.Notebook))
                self.assertEqual([book.tab(tab, "text") for tab in book.tabs()], ["买入", "卖出"])
                sell = book.nametowidget(book.tabs()[1])
                book.select(sell)
                self.root.update()
                labels = [w.cget("text") for w in self.widgets(sell) if isinstance(w, app_ui.ttk.Label)]
                for label in ("指定底价 / 个", "每批上架数量", "上架时长", "无挂单时售价 / 个", "我的在售数量上限"):
                    self.assertIn(label, labels)
                self.assertFalse(any("阈值" in label or "每个价位" in label for label in labels))
                self.assertLessEqual(sell.canvas.yview()[1], 1)
                sell.canvas.yview_moveto(1)
                self.root.update()
                self.assertAlmostEqual(sell.canvas.yview()[1], 1)
                save = next(w for w in self.widgets(dialog) if isinstance(w, app_ui.ttk.Button) and w.cget("text") == "保存规则")
                self.assertTrue(save.winfo_ismapped())
                self.assertGreater(save.winfo_rooty(), sell.winfo_rooty() + sell.winfo_height())
                self.assertLessEqual(save.winfo_rooty() + save.winfo_height(), dialog.winfo_rooty() + dialog.winfo_height())
                dialog.destroy()

    def test_default_random_range_has_two_fields_inside_guardian_settings(self):
        self.root.geometry("760x520")
        self.root.update()
        self.assertFalse(any(w.winfo_name() in ("jump_min", "jump_max") for w in self.widgets(self.root)))
        dialog = self.guardian_dialog()
        self.root.update()
        fields = [w for w in self.widgets(dialog) if w.winfo_name() in ('jump_min', 'jump_max')]
        self.assertEqual([field.get() for field in fields], ['150', '210'])
        self.assertTrue(all(field.winfo_ismapped() for field in fields))

    def test_moving_between_jump_endpoints_does_not_save_half_edited_range(self):
        dialog = self.guardian_dialog()
        fields = {w.winfo_name(): w for w in self.widgets(dialog)}
        for name, value in (('jump_min', '220'), ('jump_max', '240')):
            fields[name].delete(0, 'end')
            fields[name].insert(0, value)
            self.core.save_config.assert_not_called()
        save = next(w for w in fields.values() if isinstance(w, app_ui.ttk.Button) and w.cget('text') == '保存设置')
        save.invoke()
        self.core.save_config.assert_called_once()
        self.assertEqual((self.app.config.jump_interval, self.app.config.jump_interval_max), (220, 240))
        fields = {w.winfo_name(): w for w in self.widgets(self.guardian_dialog())}
        self.assertEqual((fields['jump_min'].get(), fields['jump_max'].get()), ('220', '240'))

    def test_guardian_rejects_reversed_range_and_keeps_disabled_jump_inputs(self):
        dialog = self.guardian_dialog()
        widgets = list(self.widgets(dialog))
        fields = {w.winfo_name(): w for w in widgets}
        save = self.dialog_button(dialog, '保存设置')
        for name, value in (('jump_min', '210'), ('jump_max', '150')):
            fields[name].delete(0, 'end')
            fields[name].insert(0, value)
        with patch.object(app_ui.messagebox, 'showerror') as error:
            save.invoke()
        error.assert_called_once()
        self.core.save_config.assert_not_called()
        self.assertTrue(dialog.winfo_exists())
        jump_enabled = next(w for w in widgets if isinstance(w, app_ui.ttk.Checkbutton)
                            and w.cget('text') == '启用空格跳动')
        jump_enabled.invoke()
        fields['jump_min'].delete(0, 'end')
        fields['jump_min'].insert(0, 'invalid draft')
        save.invoke()
        self.core.save_config.assert_called_once()
        self.assertEqual((self.app.config.jump_interval, self.app.config.jump_interval_max), (0, 0))
        fields = {w.winfo_name(): w for w in self.widgets(self.guardian_dialog())}
        self.assertEqual((fields['jump_min'].get(), fields['jump_max'].get()), ('invalid draft', '150'))

    def test_guardian_cancel_discards_all_drafts_and_main_has_no_setting_toggles(self):
        labels = [w.cget('text') for w in self.widgets(self.root) if isinstance(w, (app_ui.ttk.Checkbutton, app_ui.ttk.Button))]
        self.assertNotIn('自动返回拍卖行', labels)
        self.assertNotIn('启用空格跳动', labels)
        self.assertNotIn('测试恢复', labels)
        original = self.app.config
        dialog = self.guardian_dialog()
        widgets = list(self.widgets(dialog))
        hour = next(w for w in widgets if w.winfo_name() == 'restart_hour')
        hour.delete(0, 'end'); hour.insert(0, '07')
        for name in ('item_min', 'item_max', 'auction_timeout_minutes'):
            field = next(w for w in widgets if w.winfo_name() == name)
            field.delete(0, 'end'); field.insert(0, '9')
        for w in widgets:
            if isinstance(w, app_ui.ttk.Checkbutton):
                w.invoke()
        next(w for w in widgets if isinstance(w, app_ui.ttk.Button) and w.cget('text') == '取消').invoke()
        self.assertEqual(self.app.config, original)
        self.assertEqual(self.app.read_config(), original)
        self.core.save_config.assert_not_called()
        self.assertFalse(dialog.winfo_exists())
        field = next(w for w in self.widgets(self.guardian_dialog()) if w.winfo_name() == 'auction_timeout_minutes')
        self.assertEqual(field.get(), str(original.auction_timeout_minutes))

    def test_guardian_item_interval_saves_independently_and_reopens(self):
        self.app.budget.get = Mock(return_value=999)
        original = self.app.config
        dialog = self.guardian_dialog()
        fields = {w.winfo_name(): w for w in self.widgets(dialog)}
        for name, value in (('item_min', '8'), ('item_max', '4')):
            fields[name].delete(0, 'end'); fields[name].insert(0, value)
        save = self.dialog_button(dialog, '保存设置')
        with patch.object(app_ui.messagebox, 'showerror') as error:
            save.invoke()
        error.assert_called_once()
        self.core.save_config.assert_not_called()
        self.assertEqual(self.app.config, original)
        fields['item_max'].delete(0, 'end'); fields['item_max'].insert(0, '8')
        save.invoke()
        self.assertEqual((self.app.config.item_interval_min, self.app.config.item_interval_max), (8, 8))
        self.assertEqual((self.app.config.jump_interval, self.app.config.jump_interval_max), (150, 210))
        self.assertEqual(self.app.config.budget, original.budget)
        self.assertEqual(self.app.budget.get(), 999)
        self.assertEqual(self.app.read_config().item_interval_min, 8)
        dialog = self.guardian_dialog()
        self.root.update()
        fields = {w.winfo_name(): w for w in self.widgets(dialog)}
        self.assertEqual((fields['item_min'].get(), fields['item_max'].get()), ('8', '8'))
        self.assertLessEqual(dialog.winfo_height(), self.root.winfo_screenheight())
        self.assertFalse(any(isinstance(w, app_ui.ttk.Label) and '间隔 1–3' in w.cget('text')
                             for w in self.widgets(self.root)))
        self.driver.submit.assert_not_called()

    def test_guardian_validates_auction_timeout_and_reopens_saved_value(self):
        original = self.app.config
        dialog = self.guardian_dialog()
        self.root.update()
        fields = {w.winfo_name(): w for w in self.widgets(dialog)}
        self.assertNotIn("hang_minutes", fields)
        field = fields["auction_timeout_minutes"]
        self.assertTrue(field.winfo_ismapped())
        self.assertEqual(field.get(), "5")
        save = self.dialog_button(dialog, "保存设置")
        for invalid in ("0", "1441", "1.5"):
            with self.subTest(value=invalid), patch.object(app_ui.messagebox, "showerror") as error:
                field.set(invalid)
                save.invoke()
                error.assert_called_once()
                self.assertTrue(dialog.winfo_exists())
                self.core.save_config.assert_not_called()
                self.driver.update_config.assert_not_called()
                self.assertEqual(self.app.config, original)
        field.set("8")
        save.invoke()
        self.core.save_config.assert_called_once_with(self.app.config_path, self.app.config)
        self.driver.update_config.assert_called_once_with(self.app.config)
        self.assertEqual(self.app.config, replace(original, auction_timeout_minutes=8))
        field = next(w for w in self.widgets(self.guardian_dialog()) if w.winfo_name() == "auction_timeout_minutes")
        self.assertEqual(field.get(), "8")

    def test_guardian_validates_time_then_saves_without_applying_unsaved_budget(self):
        original_budget = self.app.config.budget
        self.app.budget.get = Mock(return_value=999)
        dialog = self.guardian_dialog()
        widgets = list(self.widgets(dialog))
        hour = next(w for w in widgets if w.winfo_name() == 'restart_hour')
        minute = next(w for w in widgets if w.winfo_name() == 'restart_minute')
        save = next(w for w in widgets if isinstance(w, app_ui.ttk.Button) and w.cget('text') == '保存设置')
        hour.delete(0, 'end'); hour.insert(0, '24')
        with patch.object(app_ui.messagebox, 'showerror') as error:
            save.invoke()
        error.assert_called_once()
        self.core.save_config.assert_not_called()
        self.assertTrue(dialog.winfo_exists())
        hour.delete(0, 'end'); hour.insert(0, '7')
        minute.delete(0, 'end'); minute.insert(0, '5')
        save.invoke()
        self.assertEqual(self.app.config.daily_restart_time, '07:05')
        fields = {w.winfo_name(): w for w in self.widgets(self.guardian_dialog())}
        self.assertEqual((fields['restart_hour'].get(), fields['restart_minute'].get()), ('07', '05'))
        self.assertEqual(self.app.config.budget, original_budget)
        self.assertEqual(self.app.budget.get(), 999)
        self.driver.submit.assert_not_called()

    def test_running_guardian_is_readonly_and_controls_release_after_close(self):
        self.driver.active = True
        dialog = self.guardian_dialog()
        widgets = list(self.widgets(dialog))
        for w in widgets:
            if isinstance(w, (app_ui.ttk.Checkbutton, app_ui.ttk.Entry)) or isinstance(w, app_ui.ttk.Button) and w.cget('text') in ('保存设置', '测试恢复', '测试完整重启（不交易）'):
                self.assertTrue(w.instate(['disabled']))
        self.assertFalse(next(w for w in widgets if isinstance(w, app_ui.ttk.Button) and w.cget('text') == '立即重启并继续原轮次').instate(['disabled']))
        next(w for w in widgets if isinstance(w, app_ui.ttk.Button) and w.cget('text') == '取消').invoke()
        self.driver.active = False
        self.app._update_controls()
        self.assertFalse(dialog.winfo_exists())
        self.core.save_config.assert_not_called()

    def test_guardian_actions_close_the_window_without_applying_drafts(self):
        self.driver.submit_reentry = Mock()
        saved = self.app.config
        for label, restart in (("测试恢复", False), ("测试完整重启（不交易）", True)):
            with self.subTest(restart=restart):
                dialog = self.guardian_dialog()
                jump_min = next(w for w in self.widgets(dialog) if w.winfo_name() == "jump_min")
                jump_min.delete(0, "end")
                jump_min.insert(0, "250")
                self.dialog_button(dialog, label).invoke()
                self.assertFalse(dialog.winfo_exists())
                self.driver.submit_reentry.assert_called_with(restart=restart)
        self.assertEqual(self.driver.submit_reentry.call_count, 2)
        self.driver.active = True
        dialog = self.guardian_dialog()
        self.dialog_button(dialog, "立即重启并继续原轮次").invoke()
        self.assertFalse(dialog.winfo_exists())
        self.driver.submit.assert_called_once_with("GUARDIANRESTART")
        self.core.save_config.assert_not_called()
        self.assertEqual(self.app.config, saved)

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

    def test_duration_options_save_and_reopen_independently_for_each_item(self):
        expected = [24, 24]
        for index, hours in ((1, 2), (0, 8), (1, 24)):
            with self.subTest(index=index, hours=hours):
                dialog = self.dialog(index)
                choice = self.duration_choice(dialog)
                self.assertEqual(tuple(choice.cget("values")), ("2 小时", "8 小时", "24 小时"))
                self.assertEqual(str(choice.cget("state")), "readonly")
                self.assertEqual(choice.get(), f"{expected[index]} 小时")
                choice.set(f"{hours} 小时")
                with patch.object(app_ui.messagebox, "showerror") as error:
                    self.dialog_button(dialog, "保存规则").invoke()
                error.assert_not_called()
                expected[index] = hours
                self.assertEqual([rule.sellDuration for rule in self.app.rules], expected)
                saved = self.core.save_config.call_args.args[1]
                self.assertEqual([rule.sellDuration for rule in saved.rules], expected)
                self.assertEqual(self.app.table.set(str(index), "sellDuration"), f"{hours} 小时")
        for index, hours in enumerate(expected):
            reopened = self.dialog(index)
            self.assertEqual(self.duration_choice(reopened).get(), f"{hours} 小时")
            self.assertEqual(self.app.table.set(str(index), "sellDuration"), f"{hours} 小时")
            reopened.destroy()
        self.assertEqual(self.driver.ledger.state["spent"], 123)
        self.driver.submit.assert_not_called()
        self.driver.pause.assert_not_called()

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

    def test_serial_rows_wait_in_red_and_stopped_rows_do_not_claim_running(self):
        self.driver.active = True
        self.app._latest_snapshot["running"] = True
        self.app.refresh_rules()
        for row in self.app.table.get_children():
            self.assertEqual(self.app.table.set(row, "state"), "等待中")
            self.assertIn("running", self.app.table.item(row, "tags"))
        self.driver.stop.set()
        self.app.refresh_rules()
        for row in self.app.table.get_children():
            self.assertEqual(self.app.table.set(row, "state"), "已结束")
            self.assertNotIn("running", self.app.table.item(row, "tags"))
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
        columns = tuple(self.app.table["displaycolumns"])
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

    def test_execution_state_is_visible_before_trade_parameters_at_all_window_sizes(self):
        self.app.item_names[3371] = "很长的游戏物品名称" * 12
        self.app.refresh_rules()
        self.assertEqual(tuple(self.app.table["displaycolumns"])[:4], ("enabled", "itemId", "itemName", "state"))
        for width, height in ((760, 520), (1120, 760), (1680, 900)):
            with self.subTest(size=(width, height)):
                self.root.geometry(f"{width}x{height}")
                self.app.table.xview_moveto(0)
                self.root.update()
                for key in ("enabled", "itemId", "itemName", "state"):
                    box = self.app.table.bbox("0", key)
                    self.assertTrue(box, key)
                    x, y, cell_width, _ = box
                    self.assertLessEqual(x + cell_width, self.app.table.winfo_width())
                    self.assertEqual(self.app._rule_column(x + cell_width // 2), key)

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
        with patch.object(self.app, "_refresh_market") as market:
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
        self.assertEqual(self.app._selected_rule_ids(), set())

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
        guardian = self.guardian_dialog()
        checks = [widget for widget in self.widgets(self.root) if isinstance(widget, app_ui.ttk.Checkbutton)]
        self.assertEqual(len(checks), 10)  # Three guardian, four rule, one auto-pickup and two mailbox switches.
        self.assertIn(self.app.mailbox_page.auto_money_check, checks)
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
        self.dialog_button(guardian, "取消").invoke()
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

    def test_item_operations_and_red_error_are_sorted_and_refresh_keeps_error(self):
        self.show_trade_rows(1, 2)
        row = {"id": 3, "kind": "listing", "itemId": 3372, "quantity": 2,
               "grossCopper": 100, "at": 1796342403}
        self.app._logs_result(("ui-test-run", "newer", 2, 0, None), {
            "available": True, "rows": [row], "latest_id": 3, "has_more": False})
        with patch('wow_auction.ui.app_ui.time.time', return_value=1796342402.5):
            self.app._record_log_error(("test", 1), "购买失败", item_id=3371, quantity=3)
            self.app._record_log_error(("test", 1), "购买失败", item_id=3371, quantity=3)
        text = self.app.log.get("1.0", "end")
        self.assertIn("挂单 铅瓶(3372) ×2", text)
        self.assertEqual(text.count("购买失败"), 1)
        self.assertLess(text.index("购买失败"), text.index("挂单"))
        self.assertEqual(self.app.log.tag_cget("error", "foreground"), "#c62828")
        ranges = self.app.log.tag_ranges("error")
        self.assertEqual(len(ranges), 2)
        self.assertIn("空瓶(3371) ×3", self.app.log.get(*ranges))
        self.app._logs_result(("ui-test-run", "latest", None, 0, None), {
            "available": True, "rows": self.trade_rows(1, 2) + [row], "latest_id": 3, "has_more": False})
        self.assertEqual(self.app.log.get("1.0", "end").count("购买失败"), 1)
        self.assertEqual(len(self.app.log.tag_ranges("error")), 2)

    def test_process_events_are_hidden_and_errors_are_deduplicated(self):
        self.show_trade_rows(1, 2)
        data = {"session": "test-session", "events": [
            {"seq": 1, "type": "scan", "message": "查价完成"},
            {"seq": 2, "type": "loaded", "message": "已加载"},
            {"seq": 3, "type": "error", "message": "接口错误", "item": 3371, "qty": 1}], "error": "接口错误"}
        for _ in range(3):
            self.app._snapshot_log_errors(data)
            self.app._operation_log_error({"type": "command_sent", "message": "命令发送"})
        text = self.app.log.get("1.0", "end")
        self.assertEqual(text.count("接口错误"), 1)
        for hidden in ("查价完成", "已加载", "命令发送"):
            self.assertNotIn(hidden, text)

    def test_error_insertion_preserves_manual_view_and_is_bounded(self):
        self.show_trade_rows()
        self.app._log_scroll("moveto", .2)
        before = self.app.log.get(self.app.log.index("@0,0"), self.app.log.index("@0,0") + " lineend")
        with patch('wow_auction.ui.app_ui.time.time', return_value=1796342400.5):
            self.app._record_log_error("old-error", "较早错误")
        self.root.update()
        self.assertEqual(before, self.app.log.get(self.app.log.index("@0,0"), self.app.log.index("@0,0") + " lineend"))
        for number in range(105):
            self.app._record_log_error(("bounded", number), f"明确报错{number}")
        self.assertEqual(len(self.app._log_errors), 100)
        self.assertEqual(len([e for e in self.app._log_entries if e[3] == "error"]), 100)
        self.assertNotIn("较早错误", self.app.log.get("1.0", "end"))

    def test_new_run_drops_prior_errors_only_when_new_records_are_ready(self):
        self.show_trade_rows(1, 2)
        self.app._record_log_error("prior", "上一轮错误")
        previous = self.app.log.get("1.0", "end")
        self.app._latest_snapshot.update(runId="new-run", ruleProgress={"runId": "new-run", "tradeStartId": 3, "items": {}})
        self.app._sync_log_scope()
        self.assertEqual(previous, self.app.log.get("1.0", "end"))
        self.app._logs_result(("new-run", "latest", None, 3, None), {
            "available": True, "rows": [], "latest_id": 3, "has_more": False})
        self.assertNotIn("上一轮错误", self.app.log.get("1.0", "end"))

    def test_operation_limit_removes_the_oldest_operation_without_deleting_error(self):
        self.show_trade_rows(1, 2)
        with patch('wow_auction.ui.app_ui.time.time', return_value=1796342400):
            self.app._record_log_error("retain-at-limit", "保留的错误")
        self.app._logs_result(("ui-test-run", "newer", 2, 0, None), {
            "available": True, "rows": self.trade_rows(3, 5001), "latest_id": 5001, "has_more": False})
        self.assertEqual(len(self.app._log_seen), 5000)
        self.assertNotIn(("trade", 1), [entry[1] for entry in self.app._log_entries])
        self.assertIn(("trade", 2), [entry[1] for entry in self.app._log_entries])
        self.assertEqual(self.app.log.get("1.0", "end").count("保留的错误"), 1)
        self.assertEqual(len(self.app.log.tag_ranges("error")), 2)

    def test_read_failure_is_red_and_preserves_existing_operations(self):
        self.show_trade_rows(1, 2)
        self.app._logs_result(("ui-test-run", "newer", 2, 0, None), {"error": "读取记录失败"})
        self.assertEqual(self.app.log.get("1.0", "end").count("买入"), 2)
        self.assertIn("读取记录失败", self.app.log.get(*self.app.log.tag_ranges("error")))

    def test_new_run_retains_prior_log_until_success_and_invalidates_prior_async_results(self):
        self.show_trade_rows()
        previous = self.app.log.get("1.0", "end")
        generation = self.app._read_generation["logs"]
        self.app._latest_snapshot.update(runId="new-run", ruleProgress={"runId": "new-run", "items": {}})
        self.app._sync_log_scope()
        self.assertEqual(self.app.log.get("1.0", "end"), previous)
        self.assertIn("上一轮", self.app.log_info.get())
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


    def test_main_market_does_not_show_lifetime_trade_totals(self):
        self.assertNotIn("bought", self.app.market["columns"])
        self.assertNotIn("sold", self.app.market["columns"])


if __name__ == "__main__":
    unittest.main()
