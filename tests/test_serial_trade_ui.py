"""Serial trade UI contracts using synthetic snapshots and a local fake Driver."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import os
import queue
import sqlite3
import threading
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

from wow_auction import desktop
from wow_auction.ui import app_ui
from wow_auction.ui.abnormal_ui import AnomalyDialog
from wow_auction.ui.inventory_ui import inventory_rows


def market_item(item_id=3371, **changes):
    return {"id": item_id, "name": "测试空瓶", "complete": True, "kind": "commodity", "priceStatus": "valid",
            "price": 12, "rawPrice": 10, "bag": 3, "owned": 0, "available": 5, **changes}


class SerialStateTests(unittest.TestCase):
    def test_complete_quote_cache_is_retained_only_inside_same_character_and_market(self):
        app = object.__new__(app_ui.App)
        app.update_names = Mock(return_value=False)
        app._market_cache = {}
        def publish(identity, market, complete):
            app._snapshot({"items": [market_item(complete=complete)],
                           "inventory": {"identity": identity, "marketKey": market, "items": []}}, render=False)
        publish("actor-a", "market-a", True)
        publish("actor-a", "market-a", False)
        self.assertEqual(app._market_cache[3371]["rawPrice"], 10)
        publish("actor-a", "market-b", False)
        self.assertEqual(app._market_cache, {})
        publish("actor-a", "market-b", True)
        publish("actor-b", "market-b", False)
        self.assertEqual(app._market_cache, {})

    def test_invalid_new_character_inventory_cannot_keep_previous_bank_counts(self):
        app = object.__new__(app_ui.App)
        app.update_names = Mock(return_value=False)
        app._snapshot({"items": [], "inventory": {"identity": "actor-a", "items": [
            {"itemId": 1, "bank": 999}], "bankKnown": True}}, render=False)
        app._snapshot({"items": []}, render=False)
        self.assertTrue(app._inventory_snapshot["staleIdentity"])
        app._snapshot({"items": [], "inventory": None, "inventoryError": True,
                       "inventoryIdentity": "actor-b"}, render=False)
        self.assertEqual(app._inventory_snapshot["identity"], "actor-b")
        self.assertEqual(app._inventory_snapshot["items"], [])
        self.assertIsNone(app._inventory_snapshot["money"])

    def test_last_character_inventory_does_not_merge_current_market_prices(self):
        app = object.__new__(app_ui.App)
        app._latest_snapshot = {"auctionMarket": {"marketKey": "market-b"}}
        app._inventory_snapshot = {"identity": "actor-a", "marketKey": "market-a", "items": [], "staleIdentity": True}
        app._market_scope = ("actor-b", "market-b")
        app._market_cache = {3371: market_item(rawPrice=999)}
        app.inventory_panel = Mock()
        app._refresh_inventory()
        args = app.inventory_panel.update_snapshot.call_args.args
        self.assertEqual(args[1:], ("market-a",))

    def test_start_queues_every_enabled_rule_without_borrowing_old_cursor(self):
        snapshot = {"execution": {"itemId": 3371, "stage": "sell", "states": {"3372": "waiting"}}}
        for item_id in (3371, 3372):
            self.assertEqual(app_ui.serial_rule_state(desktop.Rule(item_id), snapshot, starting=True), "等待中")
        self.assertEqual(app_ui.serial_rule_state(desktop.Rule(3371, enabled=False), snapshot, starting=True), "未启用")

    def test_only_active_item_claims_each_stage_and_done_items_wait(self):
        for stage, text in app_ui.ACTIVE_STAGE_TEXT.items():
            snapshot = {"execution": {"itemId": 3372, "stage": stage, "states": {"3371": "waiting", "3373": "queued"}}}
            self.assertEqual(app_ui.serial_rule_state(desktop.Rule(3372), snapshot, active=True), text)
            self.assertEqual(app_ui.serial_rule_state(desktop.Rule(3371), snapshot, active=True), "等待中")
            self.assertEqual(app_ui.serial_rule_state(desktop.Rule(3373), snapshot, active=True), "等待中")
        self.assertEqual(app_ui.serial_rule_state(desktop.Rule(3371), {}, paused=True, pause_confirmed=True), "暂停中")
        self.assertEqual(app_ui.serial_rule_state(desktop.Rule(3371), {"execution": {
            "itemId": 3371, "stage": "interval", "states": {"3371": "waiting"}}}, active=True), "等待中")

    def test_mutation_entry_points_cannot_save_or_open_editor_until_pause_confirmed(self):
        app = object.__new__(app_ui.App)
        app.driver = SimpleNamespace(active=False, draining=False, paused=False, pause_confirmed=False)
        app.status, app.read_config = Mock(), Mock()
        app.rules, app.core = [desktop.Rule(3371)], desktop
        for state in ({"active": True}, {"draining": True}, {"paused": True, "pause_confirmed": False}, {"editing_locked": True}):
            for key, value in state.items():
                setattr(app.driver, key, value)
            for action in (lambda: app._save_rules(app.rules), app.save_settings,
                           lambda: app._toggle_rule(0, "enabled"), app.edit_rule, app.delete_rule):
                action()
            app.read_config.assert_not_called()
            for key in state:
                if key == "editing_locked":
                    delattr(app.driver, key)
                else:
                    setattr(app.driver, key, False)
        app._operation_request = ("request", "START")
        self.assertTrue(app._editing_locked())
        app._operation_request = None
        app.driver.paused, app.driver.pause_confirmed = True, True
        self.assertFalse(app._editing_locked())


class InventoryProjectionTests(unittest.TestCase):
    def test_unknown_storage_is_not_zero_and_total_is_a_known_lower_bound(self):
        inventory = {"mailKnown": False, "bankKnown": False, "items": [{"itemId": 3371, "name": "空瓶", "bag": 3, "mail": 99, "bank": 99}]}
        row = inventory_rows(inventory, {3371: market_item(priceStatus="ready")}, desktop.copper_text)[0]
        self.assertEqual(row[:6], (3371, "空瓶", "≥3（部分未读取）", "3", "未读取", "未读取"))
        self.assertEqual(row[-1], desktop.copper_text(10))
        inventory.update(mailKnown=True, bankKnown=True, auctionKnown=True)
        inventory['items'][0]['auction'] = 5
        self.assertEqual(inventory_rows(inventory, {}, desktop.copper_text)[0][2], "206")

    def test_missing_price_and_unknown_bag_do_not_claim_a_market_value(self):
        inventory = {"items": [{"itemId": 1, "name": "测试"}]}
        self.assertEqual(inventory_rows(inventory, {}, desktop.copper_text)[0][2:], ("未读取", "未读取", "未读取", "未读取", "未读取", "未读取"))

    def test_catalog_fractional_copper_is_not_truncated(self):
        row = inventory_rows({"items": [{"itemId": 1, "bag": 1}]},
                             {1: {"rawPrice": 103.5, "complete": True}}, desktop.copper_text)[0]
        self.assertIn("3.5铜", row[-1])


class IsolatedTkSerialTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.root.withdraw()
        self.config = desktop.Config(interval=150, interval_max=210, jump_interval=150, jump_interval_max=210,
                                     rules=(desktop.Rule(3371), desktop.Rule(3372)))
        self.driver = SimpleNamespace(config=self.config, active=False, paused=False, pause_confirmed=False,
            draining=False, drain_stage="", editing_locked=False, generation=1, stop=threading.Event(),
            ledger=SimpleNamespace(state={"pending": None}), request_results=queue.Queue(),
            update_config=Mock(return_value="config1"), submit=Mock(return_value="request1"),
            anomalies=Mock(return_value=[]), resolve_anomaly=Mock(), pause=Mock(), hold=Mock())
        self.core = SimpleNamespace(**{name: getattr(desktop, name) for name in
            ("APP_VERSION", "Rule", "Config", "integer", "copper_text", "money_to_copper", "ValidationError", "BridgeError")})
        self.core.ROOT = Path(os.environ.get("TEMP", "."))
        self.core.Driver = lambda *args: self.driver
        self.core.save_config = Mock()
        with patch.object(app_ui, "MailboxPage", Mock(return_value=None)):
            self.app = app_ui.App(self.root, self.config, self.core.ROOT / "ui-config.json", self.core)

    def tearDown(self):
        if hasattr(self, "app"):
            self.app._closed = True
            self.app.inventory_panel.close()
            dialog = getattr(self.app, "_anomaly_dialog", None)
            if dialog is not None:
                dialog.close()
            layer = getattr(self.app, "_drain_layer", None)
            if layer is not None:
                self.app._update_drain_layer(False)
        if hasattr(self, "root"):
            for callback in self.root.tk.splitlist(self.root.tk.call("after", "info")):
                self.root.after_cancel(callback)
            self.root.destroy()

    def test_bottom_tabs_and_jump_range_and_edit_lock(self):
        self.assertEqual([self.app.tabs.tab(tab, "text") for tab in self.app.tabs.tabs()], ["当前行情", "运行日志", "背包详情"])
        self.assertEqual((self.app.config.jump_interval, self.app.config.jump_interval_max), (150, 210))
        self.driver.active = self.driver.editing_locked = True
        self.app._update_controls()
        self.assertEqual(str(self.app.save_button.cget("state")), "disabled")
        self.assertEqual(str(self.app.scan_button.cget("state")), "disabled")
        for widget in self.app._rule_edit_widgets:
            self.assertEqual(str(widget.cget("state")), "disabled")
        self.app._toggle_rule(0, "enabled")
        self.core.save_config.assert_not_called()
        self.driver.active = self.driver.editing_locked = False
        self.driver.paused = self.driver.pause_confirmed = True
        self.app._update_controls()
        self.assertEqual(str(self.app.save_button.cget("state")), "normal")
        self.app.save_settings()
        self.core.save_config.assert_called_once()
        self.assertEqual(self.app.config.jump_interval_max, 210)

    def activity(self):
        self.app._process_updates()
        label = self.app.status_label
        return self.root.getvar(label.cget("textvariable")), str(label.cget("foreground"))

    def test_guardian_wait_replaces_stale_open_auction_and_clears_on_success(self):
        self.driver.active = self.driver.guardian_busy = True
        self.driver.guardian_retry_status = "游戏守护等待：战网未就绪 · 5 秒后重试"
        self.app.notices.put(("snapshot", {"ah": True, "running": True, "items": []}))
        self.assertEqual(self.activity(), (self.driver.guardian_retry_status, app_ui.WAITING))
        self.assertIn("拍卖行：等待恢复", self.app.metrics.get())
        self.driver.guardian_busy = False
        self.activity()
        self.assertIn("拍卖行：已打开", self.app.metrics.get())

    def test_live_activity_follows_item_then_releases_stop_notice(self):
        self.driver.active = True
        self.app.item_names = {3371: "空瓶", 3372: "铅瓶"}
        for item, stage, text in ((3371, "search", "空瓶 · 查价中"), (3372, "buy", "铅瓶 · 购买中"),
                                  (3371, "sell", "空瓶 · 挂单中"), (1234, "search", "物品 1234 · 查价中")):
            self.app.notices.put(("snapshot", {"ah": True, "running": True, "items": [],
                "execution": {"stage": stage, "itemId": item}}))
            self.assertEqual(self.activity(), (text, app_ui.RUNNING))
        self.driver.stop.set()
        self.app.notices.put(("status", "已结束"))
        self.assertEqual(self.activity(), ("已结束", app_ui.WAITING))

    def test_market_uses_one_line_and_hands_it_back_to_auction(self):
        self.driver.active = True
        self.driver.market_status = Mock(return_value={"state": "scanning"})
        self.app._latest_snapshot = {"ah": True, "running": True, "items": [],
                                     "execution": {"itemId": 3371, "stage": "search"}}
        self.app.item_names = {3371: "空瓶"}
        self.assertEqual(self.activity(), ("正在获取全市场行情", app_ui.RUNNING))
        self.driver.market_status.return_value = {"state": "transferring", "queryReleased": True}
        self.assertEqual(self.activity(), ("空瓶 · 查价中", app_ui.RUNNING))
        self.driver.recovering = True
        self.app.notices.put(("status", "等待恢复"))
        self.assertEqual(self.activity(), ("等待恢复", app_ui.WAITING))

    def test_snapshot_changes_state_color_and_preserves_complete_market(self):
        self.driver.active = True
        self.app.refresh_rules()
        self.app._snapshot({"ah": True, "running": True, "items": [market_item(), market_item(3372)],
            "execution": {"itemId": 3372, "stage": "buy", "states": {"3371": "waiting", "3372": "queued"}}})
        self.assertEqual(self.app.table.set("0", "state"), "等待中")
        self.assertEqual(self.app.table.item("0", "tags"), ("running",))
        self.assertEqual(self.app.table.set("1", "state"), "购买中")
        self.assertEqual(self.app.table.item("1", "tags"), ("operating",))
        self.app._snapshot({"ah": True, "running": True, "items": [market_item(complete=False, price=0, rawPrice=0)]})
        self.assertEqual(self.app.market.set("3371", "price"), desktop.copper_text(12))
        self.assertTrue(self.app.market.exists("3372"))

    def test_paused_rows_use_distinct_color_and_resume_returns_waiting(self):
        self.driver.active = False
        self.driver.paused = True
        for confirmed, label in ((False, "暂停待确认"), (True, "暂停中")):
            self.driver.pause_confirmed = confirmed
            self.app.refresh_rules()
            self.assertEqual(self.app.table.set("0", "state"), label)
            self.assertEqual(self.app.table.item("0", "tags"), ("paused",))
        paused_color = self.app.table.tag_configure("paused", "foreground")
        for tag in ("running", "operating"):
            self.assertNotEqual(paused_color, self.app.table.tag_configure(tag, "foreground"))
        self.driver.paused, self.driver.active = False, True
        self.app.refresh_rules()
        self.assertEqual(self.app.table.set("0", "state"), "等待中")
        self.assertEqual(self.app.table.item("0", "tags"), ("running",))

    def test_drain_layer_blocks_actions_then_automatically_releases(self):
        self.driver.draining, self.driver.drain_stage = True, "数据确认中：等待余额与背包变化"
        self.app._update_controls()
        self.assertIs(self.root.grab_current(), self.app._drain_layer)
        self.assertIn("数据确认中", self.app._drain_text.get())
        self.assertEqual(str(self.app.start_button.cget("state")), "disabled")
        self.app.issue("START")
        self.app.pause()
        self.driver.submit.assert_not_called()
        self.driver.pause.assert_not_called()
        self.driver.draining = False
        self.app._update_controls()
        self.assertIsNone(self.app._drain_layer)
        self.assertIsNone(self.root.grab_current())

    def test_settled_unconfirmed_stop_releases_editing_and_reconfirms_on_continue(self):
        self.driver.paused, self.driver.pause_confirmed = True, False
        self.driver.stop_settled_unconfirmed, self.driver.editing_locked = True, False
        self.app._update_controls()
        self.assertEqual(str(self.app.save_button.cget("state")), "normal")
        self.assertEqual(self.app.start_button.cget("text"), "继续运行 · 重新确认")
        self.app.toggle_run()
        self.assertEqual(self.driver.submit.call_args.args[0], "RESUME")
        self.assertIn("正在继续本轮", self.app.status.get())
        self.assertFalse(self.driver.active)
        self.assertFalse(self.driver.pause_confirmed)

    def test_anomaly_success_and_failure_both_remove_without_mutating_run(self):
        records = [{"key": "a", "itemId": 3371, "itemName": "", "qty": 1, "total": 10, "at": 1700000000, "kind": "buy"},
                   {"key": "b", "itemId": 3372, "itemName": "铅瓶", "qty": 2, "total": 20, "at": 1700000001, "kind": "sell"}]
        self.driver.active = True
        self.app.item_names[3371] = "缓存空瓶"
        self.driver.anomalies.side_effect = lambda: list(records)
        self.driver.resolve_anomaly.side_effect = lambda key, success: records.__setitem__(slice(None), [row for row in records if row["key"] != key])
        self.app.show_anomalies()
        dialog = self.app._anomaly_dialog
        self.assertEqual(len(dialog.table.get_children()), 2)
        self.assertEqual(dialog.table.set("0", "name"), "缓存空瓶")
        for key, success in (("a", True), ("b", False)):
            dialog.resolve(key, success)
        self.assertEqual(dialog.table.get_children(), ())
        self.assertTrue(self.driver.active)
        self.driver.pause.assert_not_called()
        self.driver.submit.assert_not_called()

    def test_anomaly_sqlite_failure_keeps_refreshing_and_does_not_clear_order(self):
        self.driver.anomalies.side_effect = sqlite3.OperationalError("fixture locked")
        self.app.show_anomalies()
        dialog = self.app._anomaly_dialog
        self.assertIsNotNone(dialog._after)
        self.assertIn("读取异常记录失败", dialog.info.get())
        self.driver.resolve_anomaly.side_effect = sqlite3.OperationalError("fixture locked")
        with patch("wow_auction.ui.abnormal_ui.messagebox.showerror") as error:
            dialog.resolve("fixture-key", True)
        error.assert_called_once()
        self.assertEqual(error.call_args.args[0], "确认未保存")
        self.assertIsNotNone(dialog._after)

    def test_anomaly_amount_distinguishes_deposit_and_preserves_pending_actions(self):
        self.driver.anomalies.return_value = [
            {"key": "buy", "itemId": 3371, "kind": "buy", "qty": 2, "total": 40},
            {"key": "sell", "itemId": 3372, "kind": "sell", "qty": 3, "price": 50, "total": 0, "depositCopper": 7},
            {"key": "free-deposit", "itemId": 3373, "kind": "sell", "qty": 1, "price": 100, "total": 0, "depositCopper": 0},
            {"key": "cancel", "itemId": 3374, "kind": "cancel", "qty": 1, "total": 20},
            {"key": "missing-deposit", "itemId": 3375, "kind": "sell", "qty": 1, "total": 30}]
        self.app.show_anomalies()
        dialog = self.app._anomaly_dialog
        dialog.window.withdraw()
        money = desktop.copper_text
        self.assertEqual(dialog.table.set("0", "amount"), "总扣款 " + money(40))
        self.assertEqual(dialog.table.set("1", "amount"), f"货值 {money(150)} · 押金扣款 {money(7)}")
        self.assertEqual(dialog.table.set("2", "amount"), f"货值 {money(100)} · 押金扣款 {money(0)}")
        self.assertEqual(dialog.table.set("3", "amount"), money(20))
        self.assertEqual(dialog.table.set("4", "amount"), f"货值 {money(30)} · 押金扣款 未记录")
        font = app_ui.tkfont.Font(root=dialog.window, font=app_ui.ttk.Style(dialog.window).lookup("Treeview", "font"))
        self.assertLessEqual(font.measure(dialog.table.set("1", "amount")) + 20, int(dialog.table.column("amount", "width")))
        self.assertEqual(dialog.table.column("#7", "id"), "status")
        self.assertTrue(dialog.table.cget("xscrollcommand"))
        dialog.resolve = Mock()
        with patch("wow_auction.ui.abnormal_ui.tk.Menu") as menu, \
                patch.object(dialog.table, "identify_region", return_value="cell"), \
                patch.object(dialog.table, "identify_row", return_value="1"), \
                patch.object(dialog.table, "identify_column", return_value="#7"):
            dialog.choose(SimpleNamespace(x=1, y=1, x_root=1, y_root=1))
            choices = {call.kwargs["label"]: call.kwargs["command"] for call in menu.return_value.add_command.call_args_list}
            self.assertEqual(set(choices), {"成功", "失败"})
            choices["成功"]()
            choices["失败"]()
            self.assertEqual([call.args for call in dialog.resolve.call_args_list], [("sell", True), ("sell", False)])
            menu.return_value.tk_popup.assert_called_once()

    def test_inventory_cache_survives_hidden_view_and_missing_later_payload(self):
        inventory = {"money": 123, "bagAt": 1700000000, "mailKnown": False, "bankKnown": True,
            "bankAt": 1699999999, "items": [{"itemId": 3371, "name": "空瓶", "bag": 2, "bank": 5}]}
        self.app._snapshot({"ah": True, "items": [market_item()], "inventory": inventory})
        self.app._snapshot({"ah": True, "items": [market_item(complete=False, price=0)]})
        self.app.tabs.select(self.app.inventory_panel)
        self.app._resume_view()
        self.assertEqual(self.app.inventory_panel.table.set("3371", "mail"), "未读取")
        self.assertEqual(self.app.inventory_panel.table.set("3371", "bank"), "5")
        self.assertIn("邮箱：未读取", self.app.inventory_panel.summary.get())
        self.assertIn("银行：", self.app.inventory_panel.summary.get())

    def test_passive_inventory_notice_updates_four_sources_without_touching_trade_state(self):
        page = self.app.inventory_panel
        self.app.tabs.select(page)
        self.app._resume_view()
        original = self.app._latest_snapshot
        self.app.driver.submit = Mock()
        inventory = {"identity": "current-role", "provider": "Syndicator", "money": 100,
            "bagAt": 10, "mailKnown": True, "mailAt": 0, "mailCached": True,
            "bankKnown": True, "bankAt": 0, "bankCached": True, "auctionKnown": True, "auctionAt": 12,
            "items": [{"itemId": 3371, "name": "空瓶", "bag": 35, "bank": 20, "auction": 5, "mail": 0}]}
        self.app._inventory_notice({"observation": 2, "inventory": inventory, "inventoryIdentity": "current-role"})
        self.assertIs(self.app._latest_snapshot, original)
        self.assertEqual(page.table.set("3371", "total"), "60")
        self.assertEqual(page.table.set("3371", "auction"), "5")
        self.assertIn("插件缓存（时间未知）", page.summary.get())
        self.assertIn("Syndicator", page.note.get())
        self.app._inventory_notice({"observation": 1, "inventory": {**inventory, "items": []}})
        self.assertTrue(page.table.exists("3371"))
        self.app._inventory_notice({"observation": 3, "stale": True, "error": "disconnected"})
        self.assertTrue(page.table.exists("3371"))
        self.assertIn("保留上次资料", page.note.get())
        self.app._inventory_notice({"observation": 4, "inventory": inventory, "stale": True, "error": "offline"})
        self.assertIn("当前角色未确认", page.summary.get())
        self.assertIn("保留上次资料", page.note.get())
        self.app.driver.submit.assert_not_called()

    def test_passive_character_without_market_key_cannot_use_previous_market(self):
        page = self.app.inventory_panel
        self.app.tabs.select(page)
        self.app._resume_view()
        self.app._latest_snapshot = {"auctionMarket": {"marketKey": "old-market"}}
        self.app._market_scope = ("old-role", "old-market")
        page._market_store = SimpleNamespace(latest_items=Mock())
        self.app._inventory_notice({"observation": 1, "inventory": {"identity": "new-role", "money": 0,
            "bagAt": 10, "items": [{"itemId": 3371, "name": "空瓶", "bag": 1}]}})
        self.assertIsNone(page._wanted_key)
        page._market_store.latest_items.assert_not_called()

    def test_inventory_mail_expiry_updates_even_without_another_game_snapshot(self):
        page = self.app.inventory_panel
        self.app.tabs.select(page)
        self.app._resume_view()
        inventory = {"identity": "role", "money": 50, "bagAt": 10, "mailKnown": True,
            "mailAt": 0, "mailCached": True, "mailExpiresAt": 100,
            "items": [{"itemId": 3371, "name": "空瓶", "bag": 2, "mail": 4}]}
        with patch('wow_auction.ui.inventory_ui.time.time', return_value=99):
            self.app._inventory_notice({"observation": 10, "inventory": inventory})
        self.assertEqual(page.table.set("3371", "mail"), "4")
        with patch('wow_auction.ui.inventory_ui.time.time', return_value=100):
            page.after_cancel(page._after)
            page._poll_catalog()
        self.assertEqual(page.table.set("3371", "mail"), "未读取")
        self.assertFalse(page._inventory['mailKnown'])
        self.assertNotIn('mail', page._inventory['items'][0])

    def test_inventory_quantity_changes_keep_unaffected_rows_and_selection(self):
        page = self.app.inventory_panel
        self.app.tabs.select(page)
        self.app._resume_view()
        items = [{"itemId": 3371, "bag": 2}, {"itemId": 3372, "bag": 4}]
        self.app._inventory_notice({"observation": 10, "inventory": {"items": items}})
        page.table.selection_set("3372")
        page.table.focus("3372")
        updated = [dict(items[0], bag=3), items[1]]
        with patch.object(page.table, "item", wraps=page.table.item) as write, \
                patch.object(page.table, "delete", wraps=page.table.delete) as delete:
            self.app._inventory_notice({"observation": 11, "inventory": {"items": updated}})
        self.assertEqual(write.call_args.args, ("3371",))
        write.assert_called_once()
        delete.assert_not_called()
        self.assertEqual(page.table.set("3371", "bag"), "3")
        self.assertEqual(page.table.selection(), ("3372",))
        self.assertEqual(page.table.focus(), "3372")

    def test_old_trade_snapshot_cannot_replace_a_newer_inventory_character(self):
        inventory = {"identity": "new-role", "money": 50, "bagAt": 10,
            "items": [{"itemId": 3371, "name": "空瓶", "bag": 3}]}
        self.app._inventory_notice({"observation": 4, "inventory": inventory})
        self.app._snapshot({"session": "old-session", "seq": 1, "ah": True, "items": [],
            "inventoryObservation": 3, "inventoryIdentity": "old-role"}, render=False)
        self.assertEqual(self.app._inventory_snapshot["identity"], "new-role")
        self.app._inventory_notice({"observation": 5, "inventoryIdentity": "other-role"})
        self.assertEqual(self.app._inventory_snapshot["identity"], "other-role")
        self.assertEqual(self.app._inventory_snapshot["items"], [])

    def test_inventory_catalog_is_batched_async_and_ignores_newer_single_quotes(self):
        page = self.app.inventory_panel
        store = page._market_store = SimpleNamespace(latest_items=Mock(return_value={
            999: {"itemId": 999, "name": "额外物品", "rawPrice": 103.5, "complete": True, "at": 10},
            3371: {"itemId": 3371, "rawPrice": 99, "complete": True, "at": 10}}))
        inventory = {"bagAt": 10, "items": [{"itemId": 999, "bag": 1}, {"itemId": 3371, "bag": 2}]}
        self.app._snapshot({"ah": True, "items": [market_item(at=20)], "inventory": inventory,
                            "auctionMarket": {"marketKey": "test-market"}})
        store.latest_items.assert_not_called()
        self.app.tabs.select(page)
        self.app._resume_view()
        page._read_thread.join(2)
        page.after_cancel(page._after)
        page._poll_catalog()
        store.latest_items.assert_called_once_with("test-market", (999, 3371))
        self.assertIn("3.5铜", page.table.set("999", "price"))
        self.assertEqual(page.table.set("3371", "price"), desktop.copper_text(99))
        self.assertEqual(page.table.set("3371", "value"), "≥0金1银98铜")
        self.assertFalse(page.reader_alive)

    def test_inventory_catalog_ignores_old_market_result_and_retries_failure_without_clearing(self):
        page = self.app.inventory_panel
        page._visible = True
        page._wanted_key = ("market-b", (999,))
        page._catalog = {999: {"rawPrice": 123, "complete": True}}
        page._inventory = {"items": [{"itemId": 999, "bag": 1}]}
        page._results.put((("market-a", (999,)), {999: {"rawPrice": 999}}))
        page._results.put((("market-b", (999,)), None))
        page.after_cancel(page._after)
        page._poll_catalog()
        self.assertEqual(page.table.set("999", "price"), desktop.copper_text(123))
        self.assertIn("保留上次价格", page.note.get())


if __name__ == "__main__":
    unittest.main()
