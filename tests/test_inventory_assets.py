"""Inventory valuation uses local full-market captures only. No game or account access."""
from decimal import Decimal
import threading
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from wow_auction import config
from wow_auction.inventory import MAIL
from wow_auction.ui.inventory_ui import InventoryPage, asset_money, estimate_assets, read_time


def inventory(**changes):
    now = int(time.time())
    value = {"marketKey": "fixture", "money": 100, "mailMoney": 17, "mailMoneyAt": now - 60,
             "bagAt": now, "mailKnown": True, "mailAt": now, "mailCached": True,
             "bankKnown": True, "bankAt": now, "bankCached": True,
             "auctionKnown": True, "auctionAt": now, "auctionCached": True,
             "items": [{"itemId": 9, "bag": 1, "mail": 2, "bank": 3, "auction": 4}]}
    value.update(changes)
    return value


def capture(price=1.25, at=100):
    return {9: {"complete": True, "rawPrice": price, "at": at, "priceStatus": "ready" if price else "empty"}}


class InventoryAssetTests(unittest.TestCase):
    def test_timestamp_only_refresh_reuses_prices_and_item_changes_update_only_affected_rows(self):
        page = object.__new__(InventoryPage)
        page.core, page.table = config, Mock()
        page.note, page.summary = Mock(), Mock()
        page._rendered, page._read_error = {}, False
        page._valuation_inputs = None
        page._inventory, page._catalog = inventory(), capture()
        with patch("wow_auction.ui.inventory_ui.estimate_assets", wraps=estimate_assets) as estimate:
            page._render()
            page._inventory.update(bagAt=100, readError=True)
            page._render()
            estimate.assert_called_once()
            self.assertIn(read_time(100), page.summary.set.call_args.args[0])
            self.assertIn("保留上次资料", page.note.set.call_args.args[0])
            page.table.reset_mock()
            page._inventory["items"].insert(0, {"itemId": 2, "name": "new", "bag": 2})
            page._render()
            page.table.insert.assert_called_once()
            page.table.set_children.assert_called_once_with("", "2", "9")
            page.table.delete.assert_not_called()
            page.table.item.assert_not_called()
            page._inventory["items"].pop(0)
            page._inventory["items"][0]["mail"] = 0
            page._render()
            page.table.delete.assert_called_once_with("2")
            self.assertEqual(page.table.item.call_args.kwargs["values"][-1], "0金0银10铜")
            page._inventory["bankKnown"] = False
            page._render()
            self.assertEqual(page.table.item.call_args.kwargs["values"][-1], "≥0金0银6.25铜")

    def test_all_four_sources_and_two_balances_preserve_fractional_copper(self):
        result = estimate_assets(inventory(), capture())
        self.assertEqual(result, (Decimal("129.5"), False, 0, {9: "0金0银12.5铜"}))
        self.assertEqual(asset_money(result[0]), "0金1银29.5铜")
        self.assertEqual(estimate_assets(inventory(), capture(0.006))[0], Decimal("117.06"))

    def test_unknown_sources_and_missing_counts_never_contribute(self):
        data = inventory(money=None, mailKnown=False, bankKnown=False)
        self.assertEqual(estimate_assets(data, capture(2)), (10, True, 0, {9: "≥0金0银10铜"}))
        del data["items"][0]["auction"]
        self.assertEqual(estimate_assets(data, capture(2)), (2, True, 0, {9: "≥0金0银2铜"}))

    def test_unknown_cash_and_confirmed_zero_remain_distinct(self):
        data = inventory(money=0, mailMoney=0, items=[])
        self.assertEqual(estimate_assets(data, {}), (0, False, 0, {}))
        del data["mailMoney"]
        self.assertEqual(estimate_assets(data, {}), (0, True, 0, {}))
        del data["money"]
        self.assertEqual(estimate_assets(data, {}), (None, True, 0, {}))
        self.assertEqual(asset_money(None), "未读取")

    def test_invalid_or_absent_prices_skip_only_the_affected_item(self):
        data = inventory()
        data["items"].append({"itemId": 10, "bag": 2, "mail": 0, "bank": 0, "auction": 0})
        for invalid in ({}, {"complete": False, "rawPrice": 99}, {"complete": True, "price": 99},
                        {"complete": True, "priceStatus": "empty", "rawPrice": 99},
                        capture(0)[9], capture(float("inf"))[9], capture(float("nan"))[9]):
            with self.subTest(quote=invalid):
                self.assertEqual(estimate_assets(data, {**capture(2), 10: invalid}), (137, True, 1, {9: "0金0银20铜"}))


class InventoryRefreshTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.root.withdraw()
        self.store = SimpleNamespace(latest_items=Mock(return_value=capture()))
        self.refresh = Mock()
        self.page = InventoryPage(self.root, config, self.store, on_refresh=self.refresh)
        self.page.set_visible(True)

    def tearDown(self):
        self.page.close()
        if self.page.reader_alive:
            self.page._read_thread.join(2)
        self.root.destroy()

    def poll_result(self):
        self.page._read_thread.join(2)
        self.assertFalse(self.page.reader_alive)
        self.page.after_cancel(self.page._after)
        self.page._poll_catalog()

    def test_same_local_capture_skips_revaluation_and_clears_prior_read_error(self):
        page = self.page
        page.update_snapshot(inventory())
        self.poll_result()
        with patch("wow_auction.ui.inventory_ui.estimate_assets", wraps=estimate_assets) as estimate:
            for result in (capture(), None, capture()):
                page._results.put((page._wanted_key, result))
                self.poll_result()
                self.assertEqual("行情暂未读到更新" in page.note.get(), result is None)
            estimate.assert_not_called()
            page._results.put((page._wanted_key, capture(2)))
            self.poll_result()
            estimate.assert_called_once()
            self.assertEqual(page.table.set("9", "value"), "0金0银20铜")

    def test_price_and_totals_share_capture_and_new_empty_capture_removes_old_price(self):
        data = inventory()
        page = self.page
        page.update_snapshot(data)
        self.poll_result()
        self.store.latest_items.assert_called_once_with("fixture", (9,))
        self.assertIn("1.25铜", page.table.set("9", "price"))
        self.assertEqual(page.table.set("9", "value"), "0金0银12.5铜")
        self.assertIn("预估总资产：0金1银29.5铜", page.summary.get())
        self.assertIn(read_time(data["mailMoneyAt"]), page.summary.get())
        self.assertIn("全市场：" + read_time(100), page.summary.get())
        before = page.summary.get()
        page.refresh_button.invoke()
        page.refresh_button.invoke()
        self.refresh.assert_called_once_with()
        self.assertTrue(page.refresh_button.instate(["disabled"]))
        self.assertEqual(page.summary.get(), before)
        self.store.latest_items.return_value = capture(0, at=200)
        page.finish_refresh()
        self.poll_result()
        self.assertEqual(self.store.latest_items.call_count, 2)
        self.assertTrue(page.refresh_button.instate(["!disabled"]))
        self.assertIn("预估总资产：0金1银17铜（部分估值）", page.summary.get())
        self.assertIn("1 种物品无报价", page.note.get())
        self.assertEqual(page.table.set("9", "value"), "暂无报价")
        self.assertIn("全市场：" + read_time(200), page.summary.get())

    def test_error_retains_previous_price_but_absent_capture_and_market_change_clear_it(self):
        page = self.page
        self.store.latest_items.side_effect = [capture(), OSError(), {}, capture()]
        page.update_snapshot(inventory())
        self.poll_result()
        before = page.summary.get()
        page.refresh_button.invoke()
        page.finish_refresh(error="库存读取超时。")
        self.poll_result()
        self.assertEqual(page.summary.get(), before)
        self.assertIn("库存读取超时", page.refresh_error.cget("text"))
        self.assertIn("保留上次价格", page.note.get())
        page.refresh_button.invoke()
        page.finish_refresh()
        self.poll_result()
        self.assertIn("预估总资产：0金1银17铜（部分估值）", page.summary.get())
        self.assertFalse(page.refresh_error.grid_info())
        page.refresh_button.invoke()
        page.finish_refresh()
        self.poll_result()
        self.assertEqual(page.summary.get(), before)
        page.update_snapshot(inventory(marketKey=""))
        self.assertIn("全市场：未读取", page.summary.get())
        self.assertIn("预估总资产：0金1银17铜（部分估值）", page.summary.get())

    def test_expired_mail_cash_leaves_the_item_cache_and_original_snapshot_intact(self):
        now = int(time.time())
        data = inventory(mailMoneyAt=now - MAIL.max_age + 1)
        with patch("wow_auction.inventory.time.time", return_value=now):
            self.page.update_snapshot(data)
            self.poll_result()
            self.assertIn("预估总资产：0金1银29.5铜", self.page.summary.get())
        with patch("wow_auction.inventory.time.time", return_value=now + 1):
            self.poll_result()
        self.assertIn("预估总资产：0金1银12.5铜（部分估值）", self.page.summary.get())
        self.assertIn("邮箱待领金币：未读取", self.page.summary.get())
        self.assertEqual(self.page.table.set("9", "mail"), "2")
        self.assertEqual(data["mailMoney"], 17)

    def test_pre_refresh_reader_cannot_publish_late_or_run_in_parallel(self):
        started, release = threading.Event(), threading.Event()

        def read(market, ids):
            if not started.is_set():
                started.set()
                release.wait(3)
                return capture(999)
            return capture(2)

        self.store.latest_items.side_effect = read
        page = self.page
        page.update_snapshot(inventory())
        try:
            self.assertTrue(started.wait(2))
            page.refresh_button.invoke()
            page.update_snapshot(inventory(money=200))
            page.finish_refresh()
            self.assertEqual(self.store.latest_items.call_count, 1)
        finally:
            release.set()
        self.poll_result()
        self.assertEqual(page._catalog, {})
        self.poll_result()
        self.assertEqual(self.store.latest_items.call_count, 2)
        self.assertIn("预估总资产：0金2银37铜", page.summary.get())


if __name__ == "__main__":
    unittest.main()
