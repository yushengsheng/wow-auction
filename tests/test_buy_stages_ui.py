"""Stage editor and display regression using only the isolated fake-driver UI."""
from dataclasses import asdict, replace
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import wow_auction.ui.app_ui as app_ui
import wow_auction.desktop as desktop
import tests.test_app_ui as ui_fixtures
import tests.test_desktop as protocol_fixtures


def staged_rule():
    return desktop.Rule(3371, buyMax=200, buyCap=100, buyBatch=100,
                        buyStages=(desktop.BuyStage(150, 100, 100),))


def run_snapshot(bought):
    return {"ah": True, "nextScan": 80, "runSpent": 0, "runId": "stage-run", "ruleProgress": {"runId": "stage-run", "items": {
        "3371": {"bought": bought, "sold": 0, "listed": 0}}}}


def parsed_run_snapshot(bought=None):
    raw = protocol_fixtures.snapshot()
    raw["items"][0]["id"] = 3371
    if bought is not None:
        raw["items"][0]["runBought"] = bought
    return desktop.parse_snapshot(json.dumps(raw))


class StageDisplayTests(unittest.TestCase):
    def test_real_snapshot_parser_keeps_absent_count_distinct_from_confirmed_zero(self):
        rule = staged_rule()
        for bought, expected in ((None, "阶段 —/2 · 总 —/200"),
                                 (0, "阶段 1/2 · 0/100 · 总 0/200"),
                                 (100, "阶段 2/2 · 0/100 · 总 100/200")):
            with self.subTest(bought=bought):
                snapshot = parsed_run_snapshot(bought)
                self.assertEqual(snapshot["items"][0]["runBoughtKnown"], bought is not None)
                self.assertEqual(app_ui.confirmed_run_bought(snapshot, 3371), bought)
                self.assertEqual(app_ui.rule_progress_text(rule, snapshot)[0], expected)
                app = object.__new__(app_ui.App)
                app._latest_snapshot = snapshot
                self.assertEqual(app._purchase_progress(3371), (bought, 0))
                if bought is None:
                    self.assertEqual(app_ui.rule_buy_price_text(rule, snapshot, desktop), "待确认阶段")
                    self.assertIn("等待本轮买入进度", app_ui.rule_condition_text(rule, snapshot["items"][0], 1000))

    def test_explicit_unknown_item_count_is_rejected_but_confirmed_progress_takes_priority(self):
        snapshot = parsed_run_snapshot(100)
        snapshot["items"][0]["runBoughtKnown"] = False
        self.assertIsNone(app_ui.confirmed_run_bought(snapshot, 3371))
        snapshot["ruleProgress"] = {"runId": snapshot["runId"], "items": {"3371": {"bought": 100}}}
        self.assertEqual(app_ui.confirmed_run_bought(snapshot, 3371), 100)
        self.assertIn("阶段 2/2", app_ui.rule_progress_text(staged_rule(), snapshot)[0])

    def test_each_stage_uses_only_its_share_of_confirmed_buys(self):
        rule = staged_rule()
        for bought, expected, price in (
                (0, "阶段 1/2 · 0/100 · 总 0/200", 200),
                (99, "阶段 1/2 · 99/100 · 总 99/200", 200),
                (100, "阶段 2/2 · 0/100 · 总 100/200", 150),
                (140, "阶段 2/2 · 40/100 · 总 140/200", 150),
                (200, "阶段 2/2 · 100/100 · 总 200/200", 150)):
            with self.subTest(bought=bought):
                snapshot = run_snapshot(bought)
                self.assertEqual(app_ui.rule_progress_text(rule, snapshot)[0], expected)
                self.assertEqual(app_ui.rule_buy_price_text(rule, snapshot, desktop), desktop.copper_text(price))

    def test_missing_or_stale_counts_never_claim_stage_one_or_zero_bought(self):
        rule = staged_rule()
        self.assertIsNone(app_ui.confirmed_run_bought({"ruleProgress": None}, 3371))
        for snapshot in ({}, {"items": [{"id": 3371, "runBought": 100, "bought": 800}]},
                         {"runId": "new", "ruleProgress": {"runId": "old", "items": {
                             "3371": {"bought": 100}}}, "items": [{"id": 3371, "bought": 800}]}):
            self.assertEqual(app_ui.rule_progress_text(rule, snapshot)[0], "阶段 —/2 · 总 —/200")
            self.assertEqual(app_ui.rule_buy_price_text(rule, snapshot, desktop), "待确认阶段")
        self.assertIn("等待本轮买入进度", app_ui.rule_condition_text(rule, {"bought": 800}, 1000))

    def test_current_run_snapshot_can_supply_counts_before_rule_progress_arrives(self):
        snapshot = {"runId": "stage-run", "items": [{"id": 3371, "runBought": 100, "bought": 800}]}
        self.assertEqual(app_ui.confirmed_run_bought(snapshot, 3371), 100)
        self.assertIn("阶段 2/2", app_ui.rule_progress_text(staged_rule(), snapshot)[0])
        snapshot["items"][0]["runBought"] = True
        self.assertIsNone(app_ui.confirmed_run_bought(snapshot, 3371))

    def test_status_uses_current_stage_price_batch_and_total_limit(self):
        rule = staged_rule()
        item = {"complete": True, "kind": "commodity", "rawPrice": 180, "runBought": 100}
        text = app_ui.rule_condition_text(rule, item, 100000)
        self.assertIn("阶段 2/2", text)
        self.assertIn("最低报价高于买入最高价", text)
        self.assertNotIn("本轮数量已达上限", text)
        text = app_ui.rule_condition_text(rule, {**item, "runBought": 200}, 100000)
        self.assertIn("已买 200 / 上限 200", text)
        for last, reason in ((desktop.BuyStage(0, 100, 100), "最高价为 0"),
                             (desktop.BuyStage(150, 0, 100), "单批数量为 0")):
            changed = desktop.Rule.parse({**asdict(rule), "buyStages": [asdict(last)]})
            self.assertIn(reason, app_ui.rule_condition_text(changed, item, 100000))

    def test_hot_edit_recalculates_stage_from_same_confirmed_total(self):
        rule = staged_rule()
        snapshot = run_snapshot(100)
        changed = desktop.Rule.parse({**asdict(rule), "buyCap": 150})
        self.assertIn("阶段 1/2 · 100/150 · 总 100/250", app_ui.rule_progress_text(changed, snapshot)[0])
        self.assertEqual(app_ui.rule_buy_price_text(changed, snapshot, desktop), desktop.copper_text(200))


class RuleRefreshTests(unittest.TestCase):
    def setUp(self):
        app = self.app = object.__new__(app_ui.App)
        app.core, app.driver = desktop, SimpleNamespace(active=True)
        app.rules, app.item_names = [staged_rule()], {}
        app.table = SimpleNamespace(_pager={"rows": (), "signature": None})
        app._latest_snapshot = run_snapshot(99)

        def apply_rows(table, rows):
            table._pager.update(rows=tuple(rows), signature=tuple(rows[:app_ui.PAGE_SIZE]))

        app._set_table_rows = Mock(side_effect=apply_rows)

    def test_each_refresh_reads_items_once_and_computes_one_stage_per_rule(self):
        class Items(list):
            passes = 0

            def __iter__(self):
                self.passes += 1
                return super().__iter__()

        app = self.app
        app.rules = [replace(staged_rule(), itemId=i) for i in range(1, 101)]
        items = Items({"id": i, "runBought": i} for i in range(1, 121, 2))
        app._latest_snapshot = {"runId": "r", "items": items}
        for refresh in (app._refresh_rule_rows, app._refresh_rule_progress):
            items.passes = 0
            with patch.object(desktop.Rule, "buy_progress", autospec=True,
                              side_effect=desktop.Rule.buy_progress) as stages:
                refresh()
            self.assertEqual(items.passes, 1)
            self.assertEqual(stages.call_count, len(app.rules))
        app._set_table_rows.assert_called_once()

    def test_draw_failure_before_painting_retries_identical_rows(self):
        app = self.app
        del app._set_table_rows
        app._remember_table_selection = Mock()
        app._fit_columns, app._render_pager = Mock(), Mock()
        app.table = Mock()
        app.table._pager = dict(rows=(), signature=(), page=0, sort=None, selected=None)
        app.table.configure.side_effect = [RuntimeError("interrupted draw"), None]
        app.table.get_children.return_value = ()
        with self.assertRaisesRegex(RuntimeError, "interrupted draw"):
            app._refresh_rule_progress()
        app._refresh_rule_progress()
        app.table.insert.assert_called_once()
        self.assertEqual(app.table._pager["signature"], app.table._pager["rows"])

    def test_display_and_sort_follow_first_match_reservations_and_run_changes(self):
        app = self.app
        first = {"id": 3371, "runBought": 0, "reservedBought": 1}
        app._latest_snapshot["items"] = [first, {"id": 3371, "runBought": 100}]
        app._latest_snapshot["ruleProgress"]["items"]["3371"].update(sold=4, listed=6, uncertain=True)
        app._refresh_rule_rows()
        row, = app.table._pager["rows"]
        self.assertEqual(row.values[4], desktop.copper_text(150))
        self.assertIn("阶段 2/2 · 占用 0/100 · 总 99/200 · 未确认保留 1", row.values[5])
        self.assertEqual(row.values[10], "≥4 / 6")
        self.assertEqual((row.sort_values[4:6], row.sort_values[10]), ((150, 99), 4))
        app._latest_snapshot["runId"] = "new"
        app._refresh_rule_progress()
        row, = app.table._pager["rows"]
        self.assertEqual((row.sort_values[4:6], row.sort_values[10]), ((200, 0), -1))
        first["runBoughtKnown"] = False
        app._refresh_rule_progress()
        row, = app.table._pager["rows"]
        self.assertEqual((row.values[4], row.values[10]), ("待确认阶段", "— / —"))
        self.assertEqual(row.sort_values[4:6], (200, -1))

    def test_name_change_projects_each_visible_table_only_once(self):
        app = self.app
        app._snapshot_names_changed, app._market_display = True, ()
        app._refresh_market, app._refresh_metrics, app._refresh_rule_hint = Mock(), Mock(), Mock()
        with patch.object(app, "_rule_rows", wraps=app._rule_rows) as rows:
            app._refresh_snapshot_view()
        rows.assert_called_once()
        app._refresh_rule_hint.assert_called_once()
        app._refresh_market.assert_called_once()


@unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "set WAA_UI_TEST_ROOT for isolated stage editor checks")
class StageEditorTests(unittest.TestCase):
    setUp = ui_fixtures.HiddenTkLayoutTests.setUp
    tearDown = ui_fixtures.HiddenTkLayoutTests.tearDown
    widgets = ui_fixtures.HiddenTkLayoutTests.widgets
    dialog = ui_fixtures.HiddenTkLayoutTests.dialog
    dialog_button = ui_fixtures.HiddenTkLayoutTests.dialog_button

    def editor(self, dialog):
        return next(widget for widget in self.widgets(dialog) if isinstance(widget, app_ui.BuyStagesInput))

    def configure_two_stages(self):
        self.app.rules[0] = staged_rule()
        self.app._latest_snapshot = run_snapshot(100)
        self.app.refresh_rules()

    def test_save_reopen_four_stages_and_cancel_preserves_draft_boundary(self):
        self.configure_two_stages()
        dialog = self.dialog(0)
        editor = self.editor(dialog)
        editor.add_stage(desktop.BuyStage(125, 50, 100))
        editor.add_stage(desktop.BuyStage(110, 30, 200))
        with patch.object(app_ui.messagebox, "showerror") as error:
            self.dialog_button(dialog, "保存规则").invoke()
            error.assert_not_called()
        self.assertEqual(self.app.rules[0].buy_stages,
                         (*staged_rule().buy_stages, desktop.BuyStage(125, 50, 100), desktop.BuyStage(110, 30, 200)))
        self.assertEqual(self.app.rules[1].buyStages, ())
        saved = self.app.rules[0]
        reopened = self.dialog(0)
        editor = self.editor(reopened)
        self.assertEqual([row["buyMax"].get() for row in editor.rows], [200, 150, 125, 110])
        editor.remove_stage(editor.rows[1])
        self.assertEqual([row["frame"].cget("text") for row in editor.rows], ["阶段 1", "阶段 2", "阶段 3"])
        self.dialog_button(reopened, "取消").invoke()
        self.assertEqual(self.app.rules[0], saved)
        self.assertEqual(self.driver.ledger.state["bought"]["3371"], 9)
        self.assertEqual(app_ui.confirmed_run_bought(self.app._latest_snapshot, 3371), 100)

    def test_delete_middle_stage_persists_remaining_order(self):
        self.configure_two_stages()
        dialog = self.dialog(0)
        editor = self.editor(dialog)
        editor.add_stage(desktop.BuyStage(250, 5, 60))
        editor.remove_stage(editor.rows[1])
        with patch.object(app_ui.messagebox, "showerror") as error:
            self.dialog_button(dialog, "保存规则").invoke()
            error.assert_not_called()
        self.assertEqual(self.app.rules[0].buyStages, (desktop.BuyStage(250, 5, 60),))
        self.assertIn("阶段 2/2 · 0/60 · 总 100/160", self.app.table.set("0", "buyCap"))
        self.assertEqual(self.app.table.set("0", "buyMax"), desktop.copper_text(250))

    def test_stage_limit_and_small_window_keep_controls_reachable(self):
        self.configure_two_stages()
        dialog = self.dialog(0)
        editor = self.editor(dialog)
        for _ in range(12):
            editor.add_stage(desktop.BuyStage(100, 10, 100))
        dialog.geometry("540x420")
        self.root.update()
        self.assertEqual(len(editor.rows), desktop.MAX_BUY_STAGES)
        self.assertEqual(str(editor.add_button.cget("state")), "disabled")
        book = next(widget for widget in self.widgets(dialog) if isinstance(widget, app_ui.ttk.Notebook))
        page = book.nametowidget(book.tabs()[0])
        self.assertLess(page.canvas.yview()[1], 1)
        page.canvas.yview_moveto(1)
        self.root.update()
        self.assertAlmostEqual(page.canvas.yview()[1], 1)
        save = self.dialog_button(dialog, "保存规则")
        self.assertTrue(save.winfo_ismapped())
        self.assertLessEqual(save.winfo_rooty() + save.winfo_height(), dialog.winfo_rooty() + dialog.winfo_height())
        for row in editor.rows:
            self.assertTrue(row["buyMax"].bind("<MouseWheel>"))
            for widget in row["frame"].winfo_children():
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(),
                                     dialog.winfo_rootx() + dialog.winfo_width())
        editor.remove_stage(editor.rows[-1])
        self.assertEqual(str(editor.add_button.cget("state")), "normal")
        self.dialog_button(dialog, "取消").invoke()

    def test_invalid_additional_stage_does_not_save(self):
        self.configure_two_stages()
        before = tuple(self.app.rules)
        dialog = self.dialog(0)
        editor = self.editor(dialog)
        editor.rows[1]["buyCap"].set("0")
        with patch.object(app_ui.messagebox, "showerror") as error:
            self.dialog_button(dialog, "保存规则").invoke()
            error.assert_called_once()
        self.assertEqual(tuple(self.app.rules), before)
        self.core.save_config.assert_not_called()
        self.assertTrue(dialog.winfo_exists())
        self.dialog_button(dialog, "取消").invoke()

    def test_snapshot_refresh_updates_stage_and_price_without_rebuilding_table(self):
        self.configure_two_stages()
        self.root.geometry("760x520")
        self.app._latest_snapshot = run_snapshot(99)
        self.app.refresh_rules()
        self.app.table.selection_set("0")
        with patch.object(self.app.table, "delete", wraps=self.app.table.delete) as delete:
            self.app._latest_snapshot = run_snapshot(100)
            self.app._refresh_rule_progress()
            delete.assert_not_called()
        self.assertEqual(self.app.table.selection(), ("0",))
        self.assertEqual(self.app.table.set("0", "buyCap"), "阶段 2/2 · 0/100 · 总 100/200")
        self.assertEqual(self.app.table.set("0", "buyMax"), desktop.copper_text(150))
        self.root.update()
        font = app_ui.tkfont.Font(root=self.root, font=app_ui.ttk.Style(self.root).lookup("Treeview", "font"))
        self.assertGreaterEqual(self.app.table.column("buyCap", "width"),
                                font.measure(self.app.table.set("0", "buyCap")) + 28)
        self.app.table.xview_moveto(1)
        self.assertAlmostEqual(self.app.table.xview()[1], 1)
        self.assertGreaterEqual(self.app.table.winfo_height(), 64)

    def test_editor_unknown_progress_does_not_claim_zero_purchases(self):
        self.configure_two_stages()
        self.app._latest_snapshot = parsed_run_snapshot()
        self.app.table.selection_set("0")
        self.app.refresh_rules()
        self.assertEqual(self.app.table.set("0", "buyCap"), "阶段 —/2 · 总 —/200")
        self.assertEqual(self.app.table.set("0", "buyMax"), "待确认阶段")
        self.assertIn("等待本轮买入进度", self.app.rule_hint.get())
        dialog = self.dialog(0)
        texts = [str(self.root.getvar(widget.cget("textvariable"))) for widget in self.widgets(dialog)
                 if isinstance(widget, app_ui.ttk.Label) and widget.cget("textvariable")]
        self.assertIn("本轮已买：待查询 · 总上限 200 个", texts)
        self.assertFalse(any("本轮已买 0" in text for text in texts))
        self.dialog_button(dialog, "取消").invoke()

    def test_rule_hint_uses_confirmed_progress_even_when_item_count_is_unknown(self):
        self.configure_two_stages()
        self.app._latest_snapshot = parsed_run_snapshot()
        self.app._latest_snapshot["ruleProgress"] = {
            "runId": self.app._latest_snapshot["runId"], "items": {"3371": {"bought": 100}}}
        self.app.table.selection_set("0")
        self.app.refresh_rules()
        self.assertIn("阶段 2/2", self.app.rule_hint.get())
        self.assertNotIn("等待本轮买入进度", self.app.rule_hint.get())


if __name__ == "__main__":
    unittest.main()
