"""Market board controls with real withdrawn Tk and a deterministic fake reader."""
import os
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

import wow_auction.ui.auction_market_ui as market_ui
from tests.test_auction_market_ui import BASE, FakeController, FakeStore
from tests.test_retained_market_ui import FakeReader, RetainedStore


class BoardStore(RetainedStore):
    def __init__(self):
        super().__init__()
        self.quantity_known = True
        self.as_of = BASE + 120 * 1800
        self.fail_boards = set()
        self.empty_boards = set()
        self.blocked = {}

    def is_blocked(self, item_id):
        return item_id in self.blocked

    def set_blocked(self, item_id, name, enabled):
        self._record("set_blocked", item_id, name, enabled)
        if enabled:
            self.blocked[item_id] = name
        else:
            self.blocked.pop(item_id, None)
        return {"itemId": item_id, "blocked": enabled}

    def blocked_items(self, market_key, offset=0, limit=30):
        rows = [{"itemId": item_id, "name": name, "price": 10000 + item_id}
                for item_id, name in sorted(self.blocked.items())]
        return {"items": rows[offset:offset + limit], "total": len(rows)}

    def leaderboard(self, market_key, board="favorites", window_seconds=3600, offset=0, limit=30):
        self._record("leaderboard", market_key, board, window_seconds, offset, limit)
        if board in self.fail_boards:
            raise OSError("fixture board unavailable")
        ids = sorted(self.favorite_items) if board == "favorites" else list(range(1, 82))
        ids = [item_id for item_id in ids if item_id not in self.blocked]
        rows = [{"itemId": item_id, "name": f"测试物品 {item_id}", "price": 10000 + item_id,
                 "observedAt": self.as_of, "quantity": 1000 + item_id if self.quantity_known else None,
                 "changePct": (item_id - 40) / 4 * window_seconds / 3600 if item_id != 1 else None,
                 "volatilityPct": (item_id % 10 + 1) * 3.0 if item_id != 1 else None,
                 "sampleCount": 1 if item_id == 1 else 2} for item_id in ids]
        if board == "volatility":
            rows = sorted((row for row in rows if row["volatilityPct"] is not None),
                          key=lambda row: (-row["volatilityPct"], row["itemId"]))
        elif board == "gainers":
            rows = sorted((row for row in rows if row["changePct"] is not None and row["changePct"] > 0),
                          key=lambda row: -row["changePct"])
        elif board == "losers":
            rows = sorted((row for row in rows if row["changePct"] is not None and row["changePct"] < 0),
                          key=lambda row: row["changePct"])
        elif board == "quantity":
            rows = sorted(rows, key=lambda row: -row["quantity"]) if self.quantity_known else []
        if board in self.empty_boards:
            rows = []
        return {"items": rows[offset:offset + limit], "total": len(rows), "asOf": self.as_of,
                "windowSeconds": window_seconds, "board": board, "marketKey": market_key,
                "quantityKnown": self.quantity_known}


@unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "Isolated Tk directory required")
class MarketBoardUITests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        self.root = tk.Tk()
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda *error: self.errors.append(error)
        self.store = BoardStore()
        self.controller = FakeController(self.store)
        self.reader = FakeReader()
        self.create_page()
        self.flush()
        self.page._revision = self.controller.status["revision"]

    def create_page(self):
        with patch.object(market_ui, "_Reader", return_value=self.reader):
            self.page = market_ui.AuctionMarketPage(self.root, self.store, self.controller)
        self.page.pack(fill="both", expand=True)

    def tearDown(self):
        self.page.close()
        self.root.destroy()
        self.assertEqual(self.errors, [])

    def accept(self, key="catalog", task=None, payload=None, error=None):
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
        self.fail("fake board reader did not drain")

    def switch(self, board, window=None):
        if window is not None:
            self.page.board_window_var.set(window)
        self.page.board_var.set(board)
        self.page._board_changed()

    def displayed(self):
        return (tuple((iid, self.page.catalog.item(iid, "values")) for iid in self.page.catalog.get_children()),
                self.page.catalog.heading("change", "text"), self.page.board_source_var.get(),
                self.page.catalog_page_var.get())

    def detail(self):
        return self.page.title_var.get(), tuple(self.page.chart.samples)

    def right_click(self, tree, iid):
        event = SimpleNamespace(y=7, x_root=20, y_root=30)
        with patch.object(tree, "identify_row", return_value=str(iid)), \
                patch.object(self.page._context_menu, "tk_popup") as popup, \
                patch.object(self.page._context_menu, "grab_release"):
            self.assertEqual(self.page._show_item_menu(event, tree), "break")
        popup.assert_called_once_with(20, 30)

    def test_defaults_show_five_boards_one_hour_and_explicit_capture_source(self):
        self.assertEqual(list(self.page.board_buttons), ["favorites", "volatility", "gainers", "losers", "quantity", "blocked"])
        self.assertEqual(self.page.board_window_var.get(), "1 小时")
        self.assertEqual(tuple(self.page.board_window_box["values"]), tuple(market_ui.BOARD_WINDOWS))
        self.assertEqual(tuple(self.page.catalog["columns"]), ("id", "name", "price", "change", "quantity"))
        self.assertEqual(self.page.catalog.set("1", "change"), "—")
        self.assertEqual(self.page.catalog.set("1", "quantity"), "1,001")
        self.assertIn("%", self.page.catalog.set("2", "change"))
        self.assertIn("收藏 · 1 小时", self.page.board_source_var.get())
        self.assertIn(market_ui.date_text(self.store.as_of, True), self.page.board_source_var.get())
        self.assertIn("至少两个", self.page.board_note_var.get())
        self.assertEqual(self.controller.commands, [])

    def test_each_board_waits_for_complete_result_then_changes_header_and_source_together(self):
        detail = self.detail()
        for board in ("volatility", "gainers", "losers", "quantity", "favorites"):
            before = self.displayed()
            self.page.board_buttons[board].invoke()
            self.assertEqual(self.displayed(), before)
            task = self.reader.pending.pop("catalog")
            payload = task[1]()
            self.assertEqual(payload["identity"], ("fake-market", board, 3600, 0))
            self.accept(task=task, payload=payload)
            self.assertEqual(self.page.catalog.heading("change", "text"), "振幅%" if board == "volatility" else "涨跌%")
            self.assertIn(market_ui.BOARDS[board], self.page.board_source_var.get())
            self.assertEqual(self.detail(), detail)
        self.assertEqual(self.controller.commands, [])

    def test_window_changes_metrics_but_not_latest_quantity_or_collection_interval(self):
        self.switch("quantity")
        self.accept()
        interval, chart_interval = self.page.interval_var.get(), self.page.chart.interval
        seen = set()
        for label, seconds in market_ui.BOARD_WINDOWS.items():
            self.switch("quantity", label)
            if "catalog" in self.reader.pending:
                self.accept()
            self.assertEqual(self.page.catalog.set("81", "quantity"), "1,081")
            seen.add(self.page.catalog.set("81", "change"))
            self.assertEqual(self.page._catalog_view[2], seconds)
            self.assertIn(label, self.page.board_source_var.get())
        self.assertGreater(len(seen), 1)
        self.assertEqual((self.page.interval_var.get(), self.page.chart.interval), (interval, chart_interval))
        self.assertEqual(self.controller.commands, [])

    def test_board_failure_keeps_old_rows_source_header_and_detail_until_retry(self):
        before, detail = self.displayed(), self.detail()
        self.store.fail_boards.add("volatility")
        self.switch("volatility", "4 小时")
        self.accept()
        self.assertEqual(self.displayed(), before)
        self.assertEqual(self.detail(), detail)
        self.assertIn("失败", self.page.feedback_var.get())
        self.assertTrue(self.page._catalog_next.instate(["disabled"]))
        self.store.fail_boards.clear()
        self.page._query_catalog()
        self.accept()
        self.assertIn("波动榜 · 4 小时", self.page.board_source_var.get())
        self.assertEqual(self.page.catalog.heading("change", "text"), "振幅%")

    def test_stale_board_window_and_mismatched_api_identity_cannot_replace_current_rows(self):
        before = self.displayed()
        self.switch("volatility")
        old = self.reader.pending.pop("catalog")
        old_payload = old[1]()
        self.switch("gainers", "4 小时")
        current = self.reader.pending.pop("catalog")
        payload = current[1]()
        self.accept(task=old, payload=old_payload)
        self.assertEqual(self.displayed(), before)
        self.accept(task=current, payload=old_payload)
        self.assertEqual(self.displayed(), before)
        for change in ({"marketKey": "another-market"}, {"board": "losers"}, {"windowSeconds": 3600}):
            self.accept(task=current, payload={**payload, "page": {**payload["page"], **change}})
            self.assertEqual(self.displayed(), before)
            self.assertIn("catalog", self.page._reading)
        self.accept(task=current, payload=payload)
        self.assertIn("涨幅榜 · 4 小时", self.page.board_source_var.get())

    def test_pagination_identity_includes_board_window_and_offset_and_period_resets_page(self):
        self.switch("quantity")
        self.accept()
        before = self.displayed()
        self.page._catalog_page(1)
        task = self.reader.pending.pop("catalog")
        payload = task[1]()
        self.assertEqual(payload["identity"], ("fake-market", "quantity", 3600, 30))
        self.assertEqual(self.displayed(), before)
        self.accept(task=task, payload=payload)
        self.assertEqual(self.page.catalog.get_children()[0], "51")
        self.assertIn("2 / 3", self.page.catalog_page_var.get())
        before = self.displayed()
        self.switch("quantity", "8 小时")
        self.assertEqual(self.displayed(), before)
        self.assertEqual(self.page._catalog_offset, 0)
        self.accept()
        self.assertEqual(self.page.catalog.get_children()[0], "81")
        self.assertIn("1 / 3", self.page.catalog_page_var.get())

    def test_old_unknown_quantity_is_dash_and_quantity_board_is_empty_with_new_capture_hint(self):
        self.store.quantity_known = False
        before = self.displayed()
        self.switch("quantity")
        self.assertEqual(self.displayed(), before)
        self.accept()
        self.assertEqual(self.page.catalog.get_children(), ())
        self.assertIn("新采集", self.page._catalog_empty.cget("text"))
        self.assertIn("旧数量未知", self.page.board_note_var.get())
        self.switch("favorites")
        self.accept()
        self.assertEqual(self.page.catalog.set("2", "quantity"), "—")
        self.assertNotEqual(self.page.catalog.set("2", "price"), "暂无行情")
        self.assertEqual(self.controller.commands, [])

    def test_empty_board_success_replaces_left_rows_without_clearing_selected_detail(self):
        detail = self.detail()
        self.store.empty_boards.add("volatility")
        self.switch("volatility")
        self.assertTrue(self.page.catalog.get_children())
        self.accept()
        self.assertEqual(self.page.catalog.get_children(), ())
        self.assertEqual(self.detail(), detail)
        self.assertIn("两个不同时间", self.page._catalog_empty.cget("text"))

    def test_board_row_keeps_detail_selection_and_favorite_write_on_same_board(self):
        self.store.favorite_items.pop(81)
        self.switch("quantity")
        self.accept()
        self.page.catalog.selection_set("81")
        self.page._item_changed()
        self.flush()
        self.assertEqual(self.page._display_detail, ("fake-market", 81))
        self.assertEqual(self.page.favorite_var.get(), "☆ 收藏")
        self.page._toggle_favorite()
        self.flush()
        self.assertIn(81, self.store.favorite_items)
        self.assertEqual(self.page._board, "quantity")
        self.assertEqual(self.page.favorite_var.get(), "★ 已收藏")

    def test_hidden_switch_coalesces_latest_board_and_window_without_reading_or_painting(self):
        before, calls = self.displayed(), len(self.store.calls)
        self.page.set_visible(False)
        self.switch("volatility", "4 小时")
        self.switch("gainers", "24 小时")
        self.assertEqual(len(self.store.calls), calls)
        self.assertNotIn("catalog", self.reader.pending)
        self.assertEqual(self.displayed(), before)
        self.page.set_visible(True)
        self.assertEqual(self.displayed(), before)
        self.accept()
        self.assertIn("涨幅榜 · 24 小时", self.page.board_source_var.get())
        queries = [call for call in self.store.calls[calls:] if call[0] == "leaderboard"]
        self.assertEqual(queries, [("leaderboard", "fake-market", "gainers", 86400, 0, 30)])

    def test_malformed_metrics_or_partial_pages_preserve_previous_complete_board(self):
        before = self.displayed()
        for changes in ({"quantity": True}, {"sampleCount": False}, {"changePct": float("nan")}):
            self.page._query_catalog()
            task = self.reader.pending.pop("catalog")
            payload = task[1]()
            payload["page"]["items"][1].update(changes)
            self.accept(task=task, payload=payload)
            self.assertEqual(self.displayed(), before)
            self.assertIn("失败", self.page.feedback_var.get())
        self.page._query_catalog()
        task = self.reader.pending.pop("catalog")
        payload = task[1]()
        payload["page"]["items"] = []
        self.accept(task=task, payload=payload)
        self.assertEqual(self.displayed(), before)

    def test_successful_settings_feedback_is_not_overwritten_by_board_queries(self):
        self.page.interval_var.set("60")
        self.page._save_settings()
        self.accept("settings")
        self.flush()
        message = self.page.feedback_var.get()
        self.assertIn("设置已保存", message)
        self.switch("volatility", "30 分钟")
        self.accept()
        self.assertEqual(self.page.feedback_var.get(), message)
        self.assertEqual(self.controller.commands, [("configure", False, 60)])

    def test_legacy_favorite_store_has_unknown_metrics_and_does_not_fake_other_boards(self):
        self.page.close()
        self.page.destroy()
        self.store, self.reader = FakeStore(), FakeReader()
        self.controller = FakeController(self.store)
        self.create_page()
        self.flush()
        self.assertEqual(self.page.catalog.item("1", "values")[-2:], ("—", "—"))
        before = self.displayed()
        self.switch("quantity")
        self.accept()
        self.assertEqual(self.displayed(), before)
        self.assertIn("失败", self.page.feedback_var.get())

    def test_real_store_contract_drives_five_boards_and_counts_bid_only_items(self):
        from wow_auction.storage.auction_market import AuctionMarketStore
        directory = Path(os.environ["WAA_UI_TEST_ROOT"]) / ("board-store-" + uuid.uuid4().hex)
        directory.mkdir()
        (directory / "OWNER.txt").write_text("market board real store fixture", encoding="utf-8")
        store = AuctionMarketStore(directory / "market.sqlite3")
        now = time.time()
        for scan_id, at, bottle, ore in (("old", now - 1200, 100, 100), ("latest", now - 60, 110, 90)):
            store.commit_snapshot(scan_id=scan_id, market_key="board-ui-market", market_label="真实接口测试市场",
                observed_at=at, items=[{"itemId": 3371, "name": "空瓶", "price": bottle, "quantity": 200},
                    {"itemId": 2770, "name": "铜矿石", "price": ore, "quantity": 100},
                    {"itemId": 1234, "name": "仅竞价物品", "price": None, "quantity": 300}],
                row_count=6, quantity_known=True, now=now)
        store.set_favorite(3371, "空瓶", True)
        self.page.close()
        self.page.destroy()
        self.store, self.reader = store, FakeReader()
        self.controller = FakeController(store)
        self.create_page()
        self.flush()
        self.assertEqual(self.page.catalog.set("3371", "quantity"), "200")
        self.assertEqual(self.page.catalog.set("3371", "change"), "+10.00%")
        self.switch("quantity")
        self.accept()
        self.assertEqual(self.page.catalog.get_children()[0], "1234")
        self.assertEqual(self.page.catalog.set("1234", "quantity"), "300")
        self.assertEqual(self.page.catalog.set("1234", "price"), "—")
        self.assertEqual(self.page.catalog.set("1234", "change"), "—")
        for board, item_id, percentage in (("volatility", "2770", "11.11%"),
                                            ("gainers", "3371", "+10.00%"), ("losers", "2770", "-10.00%")):
            self.switch(board)
            self.accept()
            self.assertEqual(self.page.catalog.get_children()[0], item_id)
            self.assertEqual(self.page.catalog.set(item_id, "change"), percentage)
        self.assertIn(market_ui.date_text(now - 60, True), self.page.board_source_var.get())
        self.assertEqual(self.controller.commands, [])

    def test_large_price_percentage_and_quantity_are_not_clipped(self):
        self.switch("gainers")
        task = self.reader.pending.pop("catalog")
        payload = task[1]()
        payload["page"]["items"][0].update(price=1980000, changePct=100000.0, quantity=9007199254740991)
        self.accept(task=task, payload=payload)
        row = self.page.catalog.get_children()[0]
        font = market_ui.ttk.Style(self.page).lookup("Treeview", "font") or "TkDefaultFont"
        for key in ("price", "change", "quantity"):
            text = self.page.catalog.set(row, key)
            self.assertGreaterEqual(self.page.catalog.column(key, "width"),
                                    int(self.page.tk.call("font", "measure", font, text)) + 8)

    def test_right_click_selects_focuses_and_scrolls_target_before_menu_and_keeps_light_blue_selection(self):
        with patch.object(self.page.catalog, "see", wraps=self.page.catalog.see) as see:
            self.right_click(self.page.catalog, 2)
        self.assertEqual(self.page.catalog.selection(), ("2",))
        self.assertEqual(self.page.catalog.focus(), "2")
        self.assertEqual(self.page._selected_id, 2)
        see.assert_called_with("2")
        style = market_ui.ttk.Style(self.page)
        self.assertEqual(style.lookup("Market.Treeview", "background", ("selected",)), "#dbeafe")
        self.flush()
        self.assertEqual(self.page._context_menu.entrycget(0, "label"), "取消收藏")
        self.assertEqual(self.page._context_menu.entrycget(1, "label"), "屏蔽")
        self.assertEqual(self.page._display_detail, ("fake-market", 2))
        self.assertEqual(self.page.title_var.get(), "测试物品 2  ·  2")

    def test_search_right_click_can_favorite_and_block_then_blocked_list_unblocks_without_losing_history(self):
        self.store.favorite_items.pop(81)
        self.page.search_var.set("81")
        self.page._search_now()
        self.flush()
        self.right_click(self.page.search_results, 81)
        self.flush()
        self.assertEqual(self.page.search_results.selection(), ("81",))
        self.assertEqual(self.page._context_menu.entrycget(0, "label"), "收藏")
        self.page._context_menu.invoke(0)
        self.flush()
        self.assertIn(81, self.store.favorite_items)
        self.assertEqual(self.page._context_menu.entrycget(0, "label"), "取消收藏")
        detail = self.detail()
        self.page._context_menu.invoke(1)
        self.flush()
        self.assertIn(81, self.store.blocked)
        self.assertIn(81, self.store.favorite_items)
        self.assertEqual(self.detail(), detail)
        self.switch("blocked")
        self.flush()
        self.assertEqual(self.page.catalog.get_children(), ("81",))
        self.right_click(self.page.catalog, 81)
        self.flush()
        self.assertEqual(self.page._context_menu.entrycget(1, "label"), "取消屏蔽")
        self.page._context_menu.invoke(1)
        self.flush()
        self.assertEqual(self.page.catalog.get_children(), ())
        self.assertEqual(self.detail(), detail)
        self.switch("favorites")
        self.flush()
        self.page._catalog_offset = 60
        self.page._query_catalog()
        self.flush()
        self.assertIn("81", self.page.catalog.get_children())
        self.assertEqual(self.controller.commands, [])

    def test_stale_context_result_cannot_change_new_target_menu(self):
        self.right_click(self.page.catalog, 2)
        old = self.reader.pending.pop("context")
        old_payload = old[1]()
        self.store.blocked[3] = "测试物品 3"
        self.right_click(self.page.catalog, 3)
        current = self.reader.pending.pop("context")
        self.accept("context", task=old, payload=old_payload)
        self.assertEqual(self.page._context_menu.entrycget(1, "state"), "disabled")
        self.accept("context", task=current)
        self.assertEqual(self.page._context_menu.entrycget(1, "label"), "取消屏蔽")
        self.page._context_menu.invoke(1)
        self.flush()
        self.assertNotIn(3, self.store.blocked)
        self.assertEqual(self.page._selected_id, 3)

    def test_failed_block_write_preserves_rows_and_saved_state_and_allows_retry(self):
        self.right_click(self.page.catalog, 2)
        self.flush()
        before, detail = self.displayed(), self.detail()
        with patch.object(self.store, "set_blocked", side_effect=OSError("fixture unavailable")):
            self.page._context_menu.invoke(1)
            self.flush()
        self.assertEqual(self.displayed(), before)
        self.assertEqual(self.detail(), detail)
        self.assertNotIn(2, self.store.blocked)
        self.assertFalse(self.page._blocked_pending)
        self.assertEqual(self.page._context_menu.entrycget(1, "state"), "normal")
        self.assertIn("未保存", self.page.feedback_var.get())
        self.assertEqual(str(self.page._feedback_label.cget("foreground")), market_ui.ERROR)
        self.page._context_menu.invoke(1)
        self.flush()
        self.assertNotIn("2", self.page.catalog.get_children())
        self.assertIn(2, self.store.blocked)
        self.assertEqual(self.detail(), detail)

    def test_block_write_is_marked_to_finish_on_close_and_does_not_mutate_game(self):
        self.page._set_blocked(2, "测试物品 2", True)
        self.assertTrue(self.reader.pending["blocked_write:2"][2])
        self.flush()
        self.assertTrue(self.store.is_blocked(2))
        self.assertEqual(self.controller.commands, [])

    def test_status_colors_follow_running_waiting_error_and_paused_semantics(self):
        for state, color in (("scanning", market_ui.RUNNING), ("transferring", market_ui.RUNNING),
                ("queued", market_ui.WAITING), ("waiting_ah", market_ui.WAITING), ("cooldown", market_ui.WAITING),
                ("error", market_ui.ERROR), ("paused", market_ui.PAUSED), ("stopped", market_ui.PAUSED)):
            self.controller.status["state"] = state
            self.page.refresh_status()
            self.assertEqual(str(self.page._status_label.cget("foreground")), color)

    def test_real_store_pager_reaches_every_top_thousand_item_and_stops_at_last_ten(self):
        from wow_auction.storage.auction_market import AuctionMarketStore
        directory = Path(os.environ["WAA_UI_TEST_ROOT"]) / ("board-cap-" + uuid.uuid4().hex)
        directory.mkdir()
        (directory / "OWNER.txt").write_text("market top thousand UI fixture", encoding="utf-8")
        store = AuctionMarketStore(directory / "market.sqlite3")
        now = time.time()
        store.commit_snapshot(scan_id="cap", market_key="cap-market", market_label="榜单隔离市场",
            observed_at=now, now=now, items=[{"itemId": i, "name": f"物品{i}", "price": 100,
                "quantity": 1100 - i} for i in range(1, 1006)])
        store.set_blocked(1, "物品1", True)
        self.page.close()
        self.page.destroy()
        self.store, self.reader = store, FakeReader()
        self.controller = FakeController(store)
        self.create_page()
        self.flush()
        self.switch("quantity")
        self.flush()
        seen = set(self.page.catalog.get_children())
        for _ in range(33):
            self.page._catalog_next.invoke()
            self.flush()
            seen.update(self.page.catalog.get_children())
        self.assertEqual(self.page._catalog_offset, 990)
        self.assertEqual(self.page._catalog_total, 1000)
        self.assertEqual(len(self.page.catalog.get_children()), 10)
        self.assertEqual(seen, {str(i) for i in range(2, 1002)})
        self.assertIn("34 / 34", self.page.catalog_page_var.get())
        self.assertTrue(self.page._catalog_next.instate(["disabled"]))

    def test_board_controls_and_chart_fit_760_1120_1200_pixel_windows(self):
        self.root.attributes("-alpha", 0)
        if os.name == "nt":
            self.root.attributes("-disabled", True)
        self.root.overrideredirect(True)
        self.root.deiconify()
        for width in (760, 1120, 1200):
            self.root.geometry(f"{width}x730+20000+20000")
            self.root.update()
            panel = self.page._board_panel
            self.assertGreaterEqual(panel.winfo_width(), 300)
            self.assertLessEqual(panel.winfo_width(), 450)
            self.assertGreater(self.page.chart.winfo_width(), 250)
            for button in self.page.board_buttons.values():
                self.assertEqual(button.grid_info()["row"], 0)
                self.assertLessEqual(button.winfo_rootx() + button.winfo_width(), panel.winfo_rootx() + panel.winfo_width() + 1)
            self.assertTrue(self.page.catalog.cget("xscrollcommand"))
            if width >= 1120:
                self.assertLessEqual(sum(self.page.catalog.column(key, "width") for key in self.page.catalog["columns"]),
                                     self.page.catalog.winfo_width())


if __name__ == "__main__":
    unittest.main()
