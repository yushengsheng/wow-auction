"""Display projection and column sizing regressions without a real Driver."""
import copy
import os
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import wow_auction.ui.app_ui as app_ui
import wow_auction.desktop as desktop


def observation(item_id=3371):
    return {"id": item_id, "name": "合成物品", "price": 120, "rawPrice": 100,
            "available": 20, "owned": 3, "bag": 5, "priceStatus": "valid",
            "priceSellers": 2, "sellerCountKnown": True, "priceSellersLowerBound": 1,
            "ownRowRankKnown": True, "ownRowRank": 2, "ownPriceRankKnown": True, "ownPriceRank": 1,
            "aheadQuantityKnown": True, "aheadQuantity": 7, "strategyState": "wait_sellout",
            "at": 10, "scanSeq": 1}


def make_app():
    app = object.__new__(app_ui.App)
    app.core = desktop
    app.market, app.tabs = Mock(), Mock()
    app.market.get_children.return_value = ()
    app.tabs.select.return_value = "market"
    app.history_panel, app.accounting_panel = "history", "accounting"
    app.log_panel = "logs"
    app.history_select = Mock()
    app.history_select.current.return_value = 0
    app._history_item_ids = [3371]
    app._history_signature, app._market_display = None, None
    app._accounting_requested = True
    app._accounting_filter = (None, None)
    app.log, app._log_scope = Mock(), None
    for name in ("update_names", "_refresh_rule_progress", "_sync_log_scope", "_refresh_metrics",
                 "_refresh_rule_hint", "_fit_columns", "load_history", "load_accounting"):
        setattr(app, name, Mock())
    return app


class MarketRenderingTests(unittest.TestCase):
    def test_inventory_alert_requires_price_and_known_zero_stock(self):
        rule = desktop.Rule(3371, sellBatch=5, maxListed=20, sellMin=100)
        item = {**observation(), "complete": True, "kind": "commodity", "bag": 0}
        self.assertTrue(app_ui.inventory_alert(rule, item))
        self.assertTrue(app_ui.inventory_alert(rule, {**item, "price": 100}))
        for change in ({"bag": 1}, {"bag": None}, {"bag": False}, {"bag": "0"},
                       {"complete": False}, {"complete": None}, {"kind": "item"},
                       {"price": 99}, {"price": 0}, {"price": -1}, {"price": True},
                       {"price": None}, {"priceStatus": "filtered"}, {"priceStatus": "unknown"},
                       {"priceStatus": "stale"}, {"priceStatus": "incomplete"}):
            with self.subTest(change=change):
                self.assertFalse(app_ui.inventory_alert(rule, {**item, **change}))
        self.assertFalse(app_ui.inventory_alert(rule, {key: value for key, value in item.items() if key != "bag"}))
        self.assertFalse(app_ui.inventory_alert(None, item))
        for change in ({"enabled": False}, {"sellEnabled": False}, {"sellBatch": 0}, {"maxListed": 0}):
            with self.subTest(rule=change):
                self.assertFalse(app_ui.inventory_alert(replace(rule, **change), item))
        self.assertTrue(app_ui.inventory_alert(replace(rule, sellMode="market"), {**item, "price": 50}))

    def test_empty_market_uses_only_confirmed_fallback_price(self):
        item = {**observation(), "complete": True, "kind": "commodity", "bag": 0,
                "price": 0, "priceStatus": "empty"}
        rule = desktop.Rule(3371, sellBatch=5, maxListed=20, sellMin=100, sellFallback=150)
        self.assertTrue(app_ui.inventory_alert(rule, item))
        self.assertFalse(app_ui.inventory_alert(replace(rule, sellFallback=0), item))
        self.assertFalse(app_ui.inventory_alert(replace(rule, sellFallback=99), item))
        self.assertFalse(app_ui.inventory_alert(rule, {**item, "priceStatus": "filtered"}))

    def test_alert_changes_projection_and_keeps_strategy_last(self):
        app = make_app()
        app.rules = [desktop.Rule(3371, sellBatch=5, maxListed=20, sellMin=100)]
        data = {"items": [{**observation(), "complete": True, "kind": "commodity", "bag": 0}]}
        app._snapshot(data)
        row = app.market.insert.call_args.kwargs
        self.assertEqual(row["values"][2], "警报")
        self.assertEqual(row["tags"], ("alert",))
        self.assertEqual(row["values"][-1], app_ui.strategy_state_text(data["items"][0]))
        app.rules[0] = replace(app.rules[0], sellMin=200)
        app._refresh_market()
        self.assertEqual(app.market.insert.call_args.kwargs["values"][2], "—")
        self.assertEqual(app.market.insert.call_args.kwargs["tags"], ())

    def test_unchanged_display_keeps_all_other_snapshot_work(self):
        app = make_app()
        first = {"session": "test", "items": [observation()]}
        app.tabs.select.return_value = "history"
        app._snapshot(first)
        second = copy.deepcopy(first)
        second["items"][0].update(at=11, scanSeq=2)
        app._snapshot(second)
        app.tabs.select.return_value = "accounting"
        third = copy.deepcopy(second)
        third.update(nextScan=10, runSpent=100)
        app._snapshot(third)
        self.assertIs(app._latest_snapshot, third)
        self.assertEqual(app.market.delete.call_count, 1)
        self.assertEqual(app.market.insert.call_count, 1)
        app._fit_columns.assert_called_once_with(app.market)
        for name in ("update_names", "_refresh_rule_progress",
                     "_refresh_metrics", "_refresh_rule_hint"):
            self.assertEqual(getattr(app, name).call_count, 3, name)
        app._sync_log_scope.assert_not_called()
        app.load_history.assert_not_called()
        app.load_accounting.assert_not_called()

    def test_every_display_column_updates_without_a_new_scan(self):
        changes = (({"id": 3372}, 0), ({"name": "新物品"}, 1), ({"price": 121}, 3),
                   ({"priceSellers": 3}, 4), ({"sellerCountKnown": False}, 4),
                   ({"ownRowRankKnown": False}, 5),
                   ({"available": 21}, 6), ({"aheadQuantityKnown": False}, 7),
                   ({"strategyState": "follow_lower"}, 10), ({"strategyReason": "等待新的证据"}, 10),
                   ({"owned": 4}, 8), ({"bag": 6}, 9),
                   ({"price": 0, "priceStatus": "filtered"}, 3))
        for change, column in changes:
            with self.subTest(change=change):
                app = make_app()
                data = {"session": "test", "items": [observation()]}
                app._snapshot(data)
                before = app.market.insert.call_args.kwargs["values"]
                # In-place changes must not mutate the saved display projection.
                data["items"][0].update(change)
                app._snapshot(data)
                after = app.market.insert.call_args.kwargs["values"]
                self.assertEqual(app.market.insert.call_count, 2)
                self.assertNotEqual(before[column], after[column])

    def test_reordering_removal_and_empty_market_are_visible(self):
        app = make_app()
        first, second = observation(), observation(3372)
        for items in ([first, second], [second, first], [first], []):
            app.market.insert.reset_mock()
            app._snapshot({"items": items})
            self.assertEqual([call.kwargs["values"][0] for call in app.market.insert.call_args_list],
                             [item["id"] for item in items])
        self.assertEqual(app.market.delete.call_count, 4)
        app._snapshot({"items": []})
        self.assertEqual(app.market.delete.call_count, 4)

    def test_partial_render_never_leaves_a_successful_projection(self):
        app = make_app()
        first = {"items": [observation()]}
        app._snapshot(first)
        changed = copy.deepcopy(first)
        changed["items"][0]["bag"] += 1
        app.market.insert.side_effect = app_ui.tk.TclError("synthetic failure")
        with self.assertRaises(app_ui.tk.TclError):
            app._snapshot(changed)
        app.market.insert.side_effect = None
        app._snapshot(first)
        self.assertEqual(app.market.delete.call_count, 3)
        self.assertEqual(app.market.insert.call_args.kwargs["values"][9], 5)


class ControlRefreshTests(unittest.TestCase):
    def test_poll_skips_unchanged_controls_and_retries_after_failure(self):
        app = object.__new__(app_ui.App)
        app.driver = SimpleNamespace(active=False)
        app.start_button, app.scan_button = Mock(), Mock()
        app._update_controls()
        app._update_controls()
        app.start_button.configure.assert_called_once_with(state="normal", text="开始运行")
        app.scan_button.configure.assert_called_once_with(state="normal")
        app.driver.active = True
        app._update_controls()
        app.start_button.configure.assert_called_with(state="normal", text="运行中")
        app.scan_button.configure.assert_called_with(state="disabled")
        app.driver.reentry_busy = True
        app.start_button.configure.side_effect = [app_ui.tk.TclError("interrupted"), None]
        with self.assertRaises(app_ui.tk.TclError):
            app._update_controls()
        app._update_controls()
        self.assertEqual(app.start_button.configure.call_count, 4)
        app.start_button.configure.assert_called_with(state="disabled", text="运行中")
        self.assertEqual(app.scan_button.configure.call_count, 2)

    def test_failed_colour_update_retries_the_same_activity(self):
        app = object.__new__(app_ui.App)
        app._activity, app.status_label = Mock(), Mock()
        app._activity_display = ("", app_ui.WAITING)
        app.status_label.configure.side_effect = [app_ui.tk.TclError("interrupted"), None]
        with self.assertRaises(app_ui.tk.TclError):
            app._show_activity("空瓶", app_ui.RUNNING)
        app._show_activity("空瓶", app_ui.RUNNING)
        app._show_activity("空瓶", app_ui.RUNNING)
        self.assertEqual(app.status_label.configure.call_count, 2)


class ColumnMeasurementTests(unittest.TestCase):
    def test_measurement_reuse_is_per_font_and_per_call(self):
        app = object.__new__(app_ui.App)
        app.root = None
        table = MagicMock()
        table.__getitem__.return_value = ("first", "second", "ignored")
        table.get_children.return_value = ("row1", "row2")
        table.heading.return_value = "重复"
        table.set.side_effect = lambda row, key: "重复" if row == "row1" else 0
        for body_width, heading_width in ((20, 40), (50, 30)):
            body, heading = Mock(), Mock()
            body.measure.return_value, heading.measure.return_value = body_width, heading_width
            table.column.reset_mock()
            with patch.object(app_ui.tkfont, "Font", side_effect=[body, heading]), patch.object(app_ui.ttk, "Style"):
                app._fit_columns(table, keys=("first", "second"))
            self.assertEqual([call.args[0] for call in body.measure.call_args_list], ["重复", "0"])
            heading.measure.assert_called_once_with("重复")
            self.assertEqual([call.args[0] for call in table.column.call_args_list], ["first", "second"])
            for call in table.column.call_args_list:
                self.assertEqual(call.kwargs, {"width": max(body_width, heading_width) + 28,
                                               "minwidth": 35, "stretch": False})


@unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "set WAA_UI_TEST_ROOT for isolated Tk rendering checks")
class HiddenTkRenderingTests(unittest.TestCase):
    def setUp(self):
        self.root = app_ui.tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)

    def paginated_table(self, *, multiselect=False):
        app = object.__new__(app_ui.App)
        app.root = self.root
        table = app._table(self.root, (("id", "ID", 60), ("name", "物品", 100)), multiselect=multiselect)
        table.master.pack()
        rows = [app_ui.TableRow(str(index), (100 + index, f"物品{index}"), 100 + index)
                for index in range(23)]
        app._set_table_rows(table, rows)
        return app, table, rows

    def test_pager_reuses_buttons_for_selection_page_changes_and_filtering(self):
        app, table, rows = self.paginated_table(multiselect=True)
        frame = table._pager["frame"]

        def buttons():
            return [w for w in frame.winfo_children() if isinstance(w, app_ui.ttk.Button)]

        original = buttons()
        table.selection_set("2")
        app._remember_table_selection(table)
        self.assertEqual(buttons(), original)
        self.assertTrue(any("已选 1 项" in w.cget("text") for w in frame.winfo_children()))
        original[2].invoke()
        self.assertEqual(buttons(), original)
        self.assertEqual(str(original[2].cget("style")), "Current.Page.TButton")
        self.assertEqual(str(original[0].cget("style")), "Page.TButton")
        app._set_table_rows(table, rows[:11])
        self.assertEqual(buttons(), original[:2])
        self.assertEqual(str(original[1].cget("style")), "Current.Page.TButton")
        app._set_table_rows(table, rows)
        self.assertEqual([w.cget("text") for w in buttons()], ["1", "2", "3"])
        buttons()[2].invoke()
        self.assertEqual(table.get_children(), ("20", "21", "22"))
        original[0].invoke()
        self.assertEqual(table.selection(), ("2",))

    def test_failed_page_highlight_is_rebuilt_on_retry(self):
        app, table, _ = self.paginated_table()
        frame = table._pager["frame"]
        buttons = [w for w in frame.winfo_children() if isinstance(w, app_ui.ttk.Button)]
        with patch.object(buttons[1], "configure", side_effect=app_ui.tk.TclError("interrupted")):
            with self.assertRaises(app_ui.tk.TclError):
                app._change_table_page(table, 1)
        app._show_table_page(table)
        buttons = [w for w in frame.winfo_children() if isinstance(w, app_ui.ttk.Button)]
        self.assertEqual([str(w.cget("style")) for w in buttons],
                         ["Page.TButton", "Current.Page.TButton", "Page.TButton"])

    def test_rule_colour_change_only_measures_changed_text_and_market_alert_refits(self):
        app, table, rows = self.paginated_table()
        app.table = table
        with patch.object(app, "_fit_columns", wraps=app._fit_columns) as fit:
            rows[0] = replace(rows[0], tags=("operating",), values=(100, "处理中"))
            app._set_table_rows(table, rows)
            fit.assert_called_once_with(table, keys=["name"])
            fit.reset_mock()
            rows[0] = replace(rows[0], tags=("paused",))
            app._set_table_rows(table, rows)
            fit.assert_not_called()
            self.assertEqual(table.item("0", "tags"), ("paused",))
            app.table, app.market = None, table
            alert_font = app_ui.tkfont.Font(root=self.root, family="Arial", size=14, weight="bold")
            table.tag_configure("alert", font=alert_font)
            label = "Market alert test " * 3
            rows[0] = replace(rows[0], tags=("alert",), values=(100, label))
            app._set_table_rows(table, rows)
            fit.assert_called_once_with(table)
            self.assertEqual(table.column("name", "width"), alert_font.measure(label) + 28)

    def test_page_numbers_wheel_and_last_page_clamp(self):
        app, table, rows = self.paginated_table()
        self.assertEqual(table.get_children(), tuple(str(i) for i in range(10)))
        buttons = [w for w in table._pager["frame"].winfo_children() if isinstance(w, app_ui.ttk.Button)]
        self.assertEqual([w.cget("text") for w in buttons], ["1", "2", "3"])
        buttons[1].invoke()
        self.assertEqual(table.get_children(), tuple(str(i) for i in range(10, 20)))
        app._page_wheel(table, SimpleNamespace(delta=-120, state=0))
        self.assertEqual(table.get_children(), ("20", "21", "22"))
        app._page_wheel(table, SimpleNamespace(delta=-120, state=0))
        self.assertEqual(table._pager["page"], 2)
        app._set_table_rows(table, rows[:11])
        self.assertEqual(table.get_children(), ("10",))
        self.assertEqual(table._pager["page"], 1)
        app._set_table_rows(table, [])
        self.assertEqual(table.get_children(), ())
        self.assertEqual(table._pager["page"], 0)

    def test_page_height_tracks_exact_row_count_without_vertical_stretch(self):
        app, table, _ = self.paginated_table()
        self.root.deiconify()
        self.root.geometry("800x900")
        for count in (0, 1, 9, 10, 11, 20, 21):
            rows = [app_ui.TableRow(str(index), (100 + index, f"物品{index}"), 100 + index)
                    for index in range(count)]
            for page in range(max(1, (count + 9) // 10)):
                with self.subTest(count=count, page=page):
                    app._set_table_rows(table, rows)
                    app._change_table_page(table, page)
                    self.root.update()
                    expected = max(1, min(10, count - page * 10))
                    self.assertEqual(int(table.cget("height")), expected)
                    self.assertEqual(table.winfo_height(), table.winfo_reqheight())
                    if count:
                        last = table.get_children()[-1]
                        _, y, _, height = table.bbox(last)
                        self.assertGreater(height, 0)
                        self.assertLessEqual(y + height, table.winfo_height())

    def test_page_selection_and_sort_use_item_identity(self):
        app, table, rows = self.paginated_table()
        app._change_table_page(table, 1)
        table.selection_set("12")
        app._change_table_page(table, 0)
        app._change_table_page(table, 1)
        self.assertEqual(table.selection(), ("12",))
        app._sort_table(table, "id")
        app._sort_table(table, "id")
        self.assertEqual(table.selection(), ("12",))
        self.assertEqual(table._pager["selected"], 112)
        self.assertEqual(table.get_children(), tuple(str(i) for i in range(12, 2, -1)))
        # Removing an earlier rule reindexes iids, while the selected item stays the same.
        changed = [app_ui.TableRow(str(index), row.values, row.identity) for index, row in enumerate(rows[1:])]
        app._set_table_rows(table, changed)
        self.assertEqual(table._pager["selected"], 112)
        self.assertEqual(table.selection(), ("11",))

    def test_page_refresh_updates_in_place_and_recovers_from_failed_insert(self):
        app, table, rows = self.paginated_table()
        table.selection_set("3")
        rows[3] = replace(rows[3], values=(103, "新名字"))
        with patch.object(table, "delete", wraps=table.delete) as delete:
            app._set_table_rows(table, rows)
            delete.assert_not_called()
        self.assertEqual(table.selection(), ("3",))
        with patch.object(table, "insert", side_effect=app_ui.tk.TclError("synthetic failure")):
            with self.assertRaises(app_ui.tk.TclError):
                app._change_table_page(table, 1)
        self.assertIsNone(table._pager["signature"])
        app._show_table_page(table)
        self.assertEqual(table.get_children(), tuple(str(i) for i in range(10, 20)))

    def test_reindexed_page_does_not_select_another_item_after_deletion(self):
        for selected, removed, page in ((3, 3, 0), (10, 0, 1)):
            with self.subTest(selected=selected):
                app, table, rows = self.paginated_table()
                app._change_table_page(table, page)
                table.selection_set(str(selected))
                retained = [row for index, row in enumerate(rows) if index != removed]
                changed = [replace(row, iid=str(index)) for index, row in enumerate(retained)]
                app._set_table_rows(table, changed)
                self.assertEqual(table.selection(), ())
                self.assertEqual(table.focus(), "")
                app._remember_table_selection(table)
                self.assertEqual(table._pager["selected"], None if selected == removed else 100 + selected)

    def test_identical_market_preserves_rows_selection_focus_and_scroll(self):
        app = make_app()
        app.root = self.root
        app.market = app_ui.ttk.Treeview(self.root, columns=tuple(str(i) for i in range(12)),
                                         show="headings", height=5)
        app.market.pack()
        data = {"items": [observation(3371 + i) for i in range(30)]}
        app._snapshot(data)
        self.root.update_idletasks()
        rows = app.market.get_children()
        app.market.selection_set(rows[12])
        app.market.focus(rows[12])
        app.market.yview_moveto(.5)
        app.market.xview_moveto(.2)
        before = (app.market.get_children(), app.market.selection(), app.market.focus(),
                  app.market.yview(), app.market.xview())
        app._snapshot(copy.deepcopy(data))
        after = (app.market.get_children(), app.market.selection(), app.market.focus(),
                 app.market.yview(), app.market.xview())
        self.assertEqual(after, before)

    def test_column_widths_match_uncached_measurement_including_empty_table(self):
        app = object.__new__(app_ui.App)
        app.root = self.root
        table = app_ui.ttk.Treeview(self.root, columns=("one", "two", "three"), show="headings")
        for key, text in (("one", "重复中文"), ("two", "数量"), ("three", "Untouched")):
            table.heading(key, text=text)
        body = app_ui.tkfont.Font(root=self.root, font=app_ui.ttk.Style(self.root).lookup("Treeview", "font"))
        heading = app_ui.tkfont.Font(root=self.root, font=app_ui.ttk.Style(self.root).lookup("Treeview.Heading", "font"))
        for empty in (False, True):
            with self.subTest(empty=empty):
                table.delete(*table.get_children())
                if not empty:
                    for values in (("重复中文", 0, "keep"), ("重复中文", "较长的中文数量", "keep"), ("", 3, "keep")):
                        table.insert("", "end", values=values)
                expected = {key: max([heading.measure(table.heading(key, "text"))]
                            + [body.measure(str(table.set(row, key))) for row in table.get_children()]) + 28
                            for key in ("one", "two")}
                untouched = table.column("three")
                app._fit_columns(table, keys=("one", "two"))
                self.assertEqual({key: table.column(key, "width") for key in expected}, expected)
                self.assertEqual(table.column("three"), untouched)


if __name__ == "__main__":
    unittest.main()
