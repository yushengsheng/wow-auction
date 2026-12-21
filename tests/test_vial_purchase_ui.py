"""Merchant controls against a fake Driver; never connects to or inputs into a game."""
from copy import deepcopy
import os
from pathlib import Path
import queue
import threading
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from wow_auction import desktop
from wow_auction.ui import app_ui
from wow_auction.ui.vial_purchase_ui import (
    VIAL_IDS, VialPurchaseDialog, complete_catalog, parse_quantities, unit_price_text,
)


def catalog(**changes):
    return {"version": 1, "open": True, "status": "ready", "scanId": "scan-1", "wallet": 100,
            "items": [{"itemId": 3371, "name": "游戏空瓶", "priceCopper": 18, "bundleQuantity": 5,
                       "maxStack": 20, "available": -1, "bag": 0},
                      {"itemId": 3372, "name": "游戏铅瓶", "priceCopper": 90, "bundleQuantity": 5,
                       "maxStack": 20, "available": -1, "bag": 2}], **changes}


class ProjectionTests(unittest.TestCase):
    def test_idle_refresh_skips_duplicate_widget_writes_and_applies_busy_transition(self):
        dialog = object.__new__(VialPurchaseDialog)
        dialog._closed = dialog._close_pending = dialog._stopping = False
        dialog._pending = dialog._control_signature = None
        dialog.driver = SimpleNamespace(vial_busy=False)
        dialog.core = desktop
        dialog._catalog, dialog._catalog_current = catalog(), True
        dialog.estimate, dialog.entries = Mock(), {3371: Mock()}
        dialog.quantities = {i: SimpleNamespace(get=lambda: "0") for i in VIAL_IDS}
        dialog.quantities[3371] = SimpleNamespace(get=lambda: "1")
        dialog.blocked_reason = None
        dialog.scan_button, dialog.buy_button, dialog.stop_button = Mock(), Mock(), Mock()
        dialog.refresh_status()
        dialog.refresh_status()
        dialog.buy_button.configure.assert_called_once_with(state="normal")
        dialog.entries[3371].configure.assert_called_once_with(state="normal")
        dialog.estimate.set.assert_called_once()
        self.assertIn(desktop.copper_text(4), dialog.estimate.set.call_args.args[0])
        dialog.driver.vial_busy = True
        dialog.refresh_status()
        dialog.buy_button.configure.assert_called_with(state="disabled")
        dialog.stop_button.configure.assert_called_with(state="normal")

    def test_bundle_price_preserves_fractional_copper_and_rational_price(self):
        self.assertEqual(unit_price_text(18, 5), "3.6铜 / 个")
        self.assertEqual(unit_price_text(90, 5), "18铜 / 个")
        self.assertEqual(unit_price_text(1, 3), "1/3铜 / 个")

    def test_catalog_is_atomic_and_detached_and_absent_items_are_not_free(self):
        source = catalog()
        accepted = complete_catalog(source)
        source["items"][0]["priceCopper"] = 100
        self.assertEqual(accepted["items"][0]["priceCopper"], 18)
        self.assertEqual(complete_catalog(catalog(items=[]))["items"], [])
        for changes in ({"status": "scanning"}, {"open": False}, {"scanId": ""}, {"items": None},
                        {"version": True}, {"wallet": None}):
            with self.subTest(changes=changes):
                self.assertIsNone(complete_catalog(catalog(**changes)))
        for changes in ({"priceCopper": 0}, {"bundleQuantity": True}, {"maxStack": 0},
                        {"available": -2}, {"bag": None}, {"name": ""}, {"itemId": 42}):
            source = catalog()
            source["items"][1].update(changes)
            with self.subTest(changes=changes):
                self.assertIsNone(complete_catalog(source))
        self.assertIsNone(complete_catalog(catalog(items=[catalog()["items"][0]] * 2)))

    def test_quantities_are_actual_counts_and_invalid_inputs_are_rejected(self):
        variables = {item_id: SimpleNamespace(get=lambda: "0") for item_id in VIAL_IDS}
        self.assertEqual(parse_quantities(variables), [])
        variables[3371] = SimpleNamespace(get=lambda: "1")
        self.assertEqual(parse_quantities(variables), [{"itemId": 3371, "quantity": 1}])
        for value in ("", "-1", "1.5", "１", "1000001", "1e2"):
            variables[3371] = SimpleNamespace(get=lambda: value)
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_quantities(variables)


@unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "task-owned UI directory required")
class VialDialogTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda *args: self.errors.append(args)
        self.driver = SimpleNamespace(vial_busy=False, cancel_vials=Mock())
        self.counter = 0

        def submit(operation, **kwargs):
            self.counter += 1
            self.driver.vial_busy = True
            return "vial-" + str(self.counter)

        self.driver.submit_vials = Mock(side_effect=submit)
        self.dialog = VialPurchaseDialog(self.root, self.driver, desktop)

    def tearDown(self):
        self.driver.vial_busy = False
        self.dialog._pending = None
        self.dialog.close()
        self.root.destroy()
        self.assertEqual(self.errors, [])

    def finish(self, *, ok=True, data=None, error=""):
        request, operation = self.dialog._pending
        self.driver.vial_busy = False
        self.dialog.handle_result({"request": request, "operation": operation, "ok": ok,
                                   "result": data, "error": error})

    def scan(self):
        self.dialog.scan()
        self.finish(data={"catalog": catalog(), "rows": [], "spentCopper": 0, "status": "ready"})

    def test_initial_zero_counts_no_implicit_purchase_and_four_game_names(self):
        self.assertEqual([var.get() for var in self.dialog.quantities.values()], ["0"] * 4)
        self.driver.submit_vials.assert_not_called()
        self.assertEqual(str(self.dialog.buy_button["state"]), "disabled")
        self.scan()
        self.assertEqual(self.dialog.names[3371].get(), "游戏空瓶")
        self.assertEqual(self.dialog.names[8925].get(), "当前商店无售卖")
        self.assertEqual(self.dialog.pack_prices[3371].get(), "0金0银18铜 / 5个")
        self.assertEqual(self.dialog.unit_prices[3371].get(), "3.6铜 / 个")

    def test_estimate_uses_bundle_ratio_and_submit_preserves_one_actual_vial(self):
        self.scan()
        self.dialog.quantities[3371].set("1")
        self.assertIn(desktop.copper_text(4), self.dialog.estimate.get())
        self.dialog.quantities[3371].set("5")
        self.assertIn(desktop.copper_text(18), self.dialog.estimate.get())
        self.dialog.quantities[3371].set("1")
        self.dialog.buy()
        self.driver.submit_vials.assert_called_with("VIALBUY", quantities=[{"itemId": 3371, "quantity": 1}],
                                                    catalog=catalog())
        self.assertTrue(all(str(entry["state"]) == "disabled" for entry in self.dialog.entries.values()))
        self.assertEqual(str(self.dialog.scan_button["state"]), "disabled")
        self.assertEqual(str(self.dialog.stop_button["state"]), "normal")
        self.dialog.buy()
        self.assertEqual(self.driver.submit_vials.call_count, 2)

    def test_failed_or_partial_scan_keeps_entire_last_catalog_and_blocks_stale_buy(self):
        self.scan()
        old = deepcopy(self.dialog._catalog)
        self.dialog.scan()
        request = self.dialog._pending[0]
        partial = catalog(status="scanning", items=[catalog()["items"][0]])
        self.dialog.on_notice({"request": request, "catalog": partial})
        self.assertEqual(self.dialog._catalog, old)
        self.finish(ok=False, data={"catalog": partial}, error="商店已关闭")
        self.assertEqual(self.dialog._catalog, old)
        self.assertEqual(self.dialog.names[3372].get(), "游戏铅瓶")
        self.dialog.quantities[3371].set("1")
        self.assertEqual(str(self.dialog.buy_button["state"]), "disabled")
        self.assertIn("商店已关闭", self.dialog.status.get())

    def test_unknown_item_or_invalid_count_cannot_purchase(self):
        self.scan()
        for item_id, value in ((8925, "1"), (3371, "-1"), (3371, "1.1")):
            for variable in self.dialog.quantities.values():
                variable.set("0")
            self.dialog.quantities[item_id].set(value)
            self.dialog.buy()
            self.assertEqual(str(self.dialog.buy_button["state"]), "disabled")
        self.assertEqual(self.driver.submit_vials.call_count, 1)

    def test_sold_out_selection_blocks_submission_until_refreshed(self):
        source = catalog()
        source["items"][1]["available"] = 0
        self.dialog.scan()
        self.finish(data={"catalog": source})
        self.dialog.quantities[3371].set("1")
        self.assertEqual(str(self.dialog.buy_button["state"]), "normal")
        self.dialog.quantities[3372].set("1")
        self.dialog.buy()
        self.assertEqual(self.driver.submit_vials.call_count, 1)
        self.assertEqual(str(self.dialog.buy_button["state"]), "disabled")
        self.assertIn("售罄", self.dialog.estimate.get())
        self.scan()
        self.assertEqual(str(self.dialog.buy_button["state"]), "normal")

    def test_matching_progress_is_idempotent_and_stop_preserves_actual_cost(self):
        self.scan()
        self.dialog.quantities[3371].set("2")
        self.dialog.buy()
        request = self.dialog._pending[0]
        progress = {"request": request, "rows": [{"itemId": 3371, "target": 2, "bought": 1, "costCopper": 3}],
                    "spentCopper": 3, "status": "running"}
        self.dialog.on_notice({**progress, "request": "old-request"})
        self.assertEqual(self.dialog._spent, 0)
        self.dialog.on_notice(progress)
        self.dialog.on_notice(progress)
        self.assertEqual(self.dialog._spent, 3)
        self.assertIn("1 个", self.dialog.actual_total.get())
        self.dialog.stop()
        self.dialog.stop()
        self.driver.cancel_vials.assert_called_once()
        self.assertEqual(str(self.dialog.status_label.cget("foreground")), "#d97706")
        self.finish(ok=False, data={**progress, "status": "stopped"}, error="已取消")
        self.assertEqual(self.dialog._spent, 3)
        self.assertEqual(self.dialog._progress[3371]["bought"], 1)
        self.assertIn("真实成本", self.dialog.actual_total.get())
        self.assertEqual(str(self.dialog.entries[3371]["state"]), "normal")

    def test_old_results_and_decreasing_frames_cannot_unlock_or_erase_progress(self):
        self.scan()
        self.dialog.quantities[3371].set("2")
        self.dialog.buy()
        request = self.dialog._pending[0]
        self.dialog.handle_result({"request": "old", "operation": "VIALBUY", "ok": True})
        self.assertTrue(self.dialog.busy)
        for bought, cost in ((1, 4), (0, 0)):
            self.dialog.on_notice({"request": request, "rows": [{"itemId": 3371, "bought": bought, "costCopper": cost}],
                                   "spentCopper": cost})
        self.assertEqual(self.dialog._spent, 4)
        self.assertEqual(self.dialog._progress[3371]["bought"], 1)

    def test_service_stage_messages_display_without_overwriting_stop(self):
        self.scan()
        self.dialog.quantities[3371].set("1")
        self.dialog.buy()
        data = {"request": self.dialog._pending[0], "status": "running", "message": "等待实际扣款确认"}
        self.dialog.on_notice(data)
        self.assertEqual(self.dialog.status.get(), "等待实际扣款确认")
        self.assertEqual(str(self.dialog.status_label.cget("foreground")), "#16803a")
        self.dialog.stop()
        self.dialog.on_notice(data)
        self.assertIn("已停止后续购买", self.dialog.status.get())

    def test_busy_dialog_close_cancels_then_waits_for_result_without_thread(self):
        self.scan()
        self.dialog.quantities[3371].set("1")
        self.dialog.buy()
        self.dialog.close()
        self.assertTrue(self.dialog.window.winfo_exists())
        self.driver.cancel_vials.assert_called_once()
        self.driver.vial_busy = False
        self.dialog.refresh_status()
        self.assertTrue(self.dialog.window.winfo_exists())
        self.finish(ok=False, data={"rows": [], "spentCopper": 0, "status": "stopped"})
        self.assertTrue(self.dialog._closed)


@unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "task-owned UI directory required")
class AppVialIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.config = desktop.Config(rules=(desktop.Rule(3371),))
        self.driver = SimpleNamespace(config=self.config, active=False, paused=False, pause_confirmed=False,
            draining=False, editing_locked=False, generation=1, stop=threading.Event(), vial_busy=False,
            mailbox_busy=False, ledger=SimpleNamespace(state={"pending": None}), request_results=queue.Queue(),
            update_config=Mock(return_value="config-1"), submit=Mock(return_value="request-1"),
            submit_vials=Mock(return_value="vial-1"), cancel_vials=Mock(), close=Mock(),
            thread=SimpleNamespace(is_alive=lambda: False))
        self.core = SimpleNamespace(**{name: getattr(desktop, name) for name in
            ("APP_VERSION", "Rule", "Config", "integer", "copper_text", "money_to_copper", "ValidationError", "BridgeError")})
        self.core.ROOT = Path(os.environ["WAA_UI_TEST_ROOT"])
        self.core.Driver = lambda *args: self.driver
        self.core.save_config = Mock()
        with patch.object(app_ui, "MailboxPage", Mock(return_value=None)):
            self.app = app_ui.App(self.root, self.config, self.core.ROOT / "not-written.json", self.core)

    def tearDown(self):
        self.app._closed = True
        self.driver.vial_busy = False
        if self.app._vial_dialog is not None:
            self.app._vial_dialog._pending = None
            self.app._vial_dialog.close()
        self.app.inventory_panel.close()
        self.app._update_drain_layer(False)
        for callback in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(callback)
        self.root.destroy()

    def test_button_precedes_add_and_preserves_three_tabs_and_single_dialog(self):
        siblings = self.app.vial_button.master.pack_slaves()
        self.assertEqual([widget.cget("text") for widget in reversed(siblings)], ["购买瓶子", "＋ 添加", "编辑", "删除"])
        self.assertEqual([self.app.tabs.tab(tab, "text") for tab in self.app.tabs.tabs()], ["当前行情", "运行日志", "背包详情"])
        self.app.show_vial_purchase()
        dialog = self.app._vial_dialog
        self.app.show_vial_purchase()
        self.assertIs(self.app._vial_dialog, dialog)
        self.driver.submit_vials.assert_called_once_with("VIALSCAN")

    def test_running_startup_draining_and_mailbox_block_open_but_fully_paused_can_inspect(self):
        for key in ("active", "editing_locked", "draining", "mailbox_busy"):
            setattr(self.driver, key, True)
            self.app.show_vial_purchase()
            self.assertIsNone(self.app._vial_dialog, key)
            setattr(self.driver, key, False)
        self.app._operation_request = ("auction-1", "START")
        self.app.show_vial_purchase()
        self.assertIsNone(self.app._vial_dialog)
        self.app._operation_request = None
        self.driver.paused = self.driver.pause_confirmed = True
        self.app.show_vial_purchase()
        self.assertIsNotNone(self.app._vial_dialog)
        self.driver.submit_vials.assert_not_called()
        self.assertIn("请先结束本轮", self.app._vial_dialog.status.get())

    def test_pump_routes_notices_and_results_and_locks_auction_until_finished(self):
        self.app.show_vial_purchase()
        self.driver.vial_busy = True
        self.app._update_controls()
        self.assertTrue(self.app._editing_locked())
        self.assertEqual(str(self.app.start_button["state"]), "disabled")
        self.app.issue("START")
        self.core.save_config.assert_not_called()
        self.driver.submit.assert_not_called()
        self.app.notices.put(("vials", {"request": "vial-1", "catalog": catalog(), "rows": [], "spentCopper": 0}))
        self.driver.request_results.put({"request": "vial-1", "operation": "VIALSCAN", "ok": True,
                                        "result": {"catalog": catalog()}})
        self.driver.vial_busy = False
        self.app.pump()
        self.assertIsNone(self.app._vial_dialog._pending)
        self.assertEqual(self.app._vial_dialog.names[3371].get(), "游戏空瓶")
        self.assertFalse(self.app._editing_locked())

    def test_app_close_waits_for_vial_confirmation_and_then_uses_original_shutdown(self):
        self.app.show_vial_purchase()
        self.driver.vial_busy = True
        self.app.close()
        self.assertFalse(self.app._closed)
        self.assertTrue(self.app._vial_close_pending)
        self.driver.cancel_vials.assert_called_once()
        self.driver.close.assert_not_called()
        self.app.close()
        self.driver.cancel_vials.assert_called_once()
        self.driver.vial_busy = False
        self.app.pump()
        self.assertFalse(self.app._closed)
        self.driver.request_results.put({"request": "vial-1", "operation": "VIALSCAN", "ok": False,
                                        "result": {"status": "stopped"}, "error": "已取消"})
        self.app.pump()
        self.assertTrue(self.app._closed)
        self.driver.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
