"""Manual mailbox page checks with a fake driver and task-owned storage only."""
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

from wow_auction.mailbox_service import load_rules
from wow_auction.ui.mailbox_ui import MailboxPage


class FakeDriver:
    def __init__(self):
        self.active = self.paused = self.mailbox_busy = False
        self.market_state = "idle"
        self.submit_mailbox = Mock(side_effect=lambda *args, **kwargs: "mail" + str(self.submit_mailbox.call_count))
        self.cancel_mailbox = Mock()

    def market_status(self):
        return {"state": self.market_state}


def snapshot(request, *, status="ready", received=0, name="测试矿石", item_id=3371,
             quantity=18, available=15, cod=3):
    return {"request": request, "status": status, "loaded": 3, "total": 3, "complete": True,
            "receivedCount": received, "message": "邮箱统计已更新。", "items": [
                {"itemId": item_id, "name": name, "quantity": quantity, "available": available, "cod": cod,
                 "requested": 10, "planned": 8, "received": received}]}


class MailboxLayoutTests(unittest.TestCase):
    def test_width_includes_rows_waiting_for_insert_and_measures_each_text_once(self):
        table = Mock()
        table._mailbox_target = [(str(i), ("矿石", 1, 1)) for i in range(200)]
        table._mailbox_target.append(("200", ("矿石", 123456789, 1)))
        specs = (("name", "物品", 90, 70), ("quantity", "总数", 70, 40), ("taken", "已取", 70, 40))
        with patch("wow_auction.ui.mailbox_ui.tkfont.nametofont") as font:
            font.return_value.measure.side_effect = lambda value: len(value) * 10
            MailboxPage._fit_columns(table, specs, 500)
            self.assertEqual(font.return_value.measure.call_count, 2)
        table.column.assert_any_call("quantity", width=102)
        table.set.assert_not_called()
        table.get_children.assert_not_called()


@unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "Isolated UI directory required")
class MailboxUITests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        self.directory = Path(os.environ["WAA_UI_TEST_ROOT"]) / ("mailbox-ui-" + uuid.uuid4().hex)
        self.directory.mkdir()
        (self.directory / "OWNER.txt").write_text("mailbox page fake driver only", encoding="utf-8")
        self.root = tk.Tk()
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda kind, value, trace: self.errors.append(str(value))
        self.driver = FakeDriver()
        self.page = MailboxPage(self.root, self.driver, self.directory)
        self.page.pack(fill="both", expand=True)
        self.root.update_idletasks()

    def tearDown(self):
        self.page.close()
        self.root.update_idletasks()
        self.root.destroy()
        self.assertEqual(self.errors, [])

    def add_rule(self, item_id=3371, quantity=10, enabled=True):
        self.page.item_id.set(str(item_id))
        self.page.quantity.set(str(quantity))
        self.page.enabled.set(enabled)
        self.page.save_button.invoke()
        self.root.update()

    def deliver(self, *, ok=True, data=None, error=""):
        request, operation = self.page._pending
        handled = self.page.handle_result({"request": request, "operation": operation,
                                           "ok": ok, "snapshot": data, "error": error})
        self.root.update()
        return handled

    def select(self, table, item_id):
        table.selection_set(str(item_id))
        self.root.update()

    def test_visibility_and_status_refresh_do_not_query_game_or_disk(self):
        with patch("wow_auction.ui.mailbox_ui.load_rules") as read, patch("wow_auction.ui.mailbox_ui.save_rules") as write:
            for _ in range(4):
                self.page.set_visible(True)
                self.page.refresh_status()
                self.page.set_visible(False)
            read.assert_not_called()
            write.assert_not_called()
        self.driver.submit_mailbox.assert_not_called()
        self.driver.cancel_mailbox.assert_not_called()
        self.assertFalse((self.directory / "mailbox.json").exists())

    def test_manual_scan_submits_once_and_displays_game_values(self):
        self.page.scan_button.invoke()
        self.driver.submit_mailbox.assert_called_once_with("MAILSCAN")
        request = self.page._pending[0]
        self.assertTrue(self.deliver(data=snapshot(request)))
        values = self.page.mail_table.item("3371", "values")
        self.assertEqual(values, ("3371", "测试矿石", "18", "15", "3", "0"))
        self.assertEqual(self.page.rule_table.get_children(), ())
        self.assertIn("3 / 3", self.page.summary.get())
        self.assertIsNone(self.page._pending)
        self.assertTrue(self.page.run_button.instate(["disabled"]))

    def test_rule_quantity_enable_and_duplicate_update_are_persisted(self):
        self.add_rule()
        self.add_rule(quantity=12, enabled=False)
        expected = [{"itemId": 3371, "quantity": 12, "enabled": False}]
        self.assertEqual(self.page.rules, expected)
        self.assertEqual(load_rules(self.directory / "mailbox.json"), expected)
        self.page.rule_table.selection_set("3371")
        self.page._select_rule()
        self.assertEqual(self.page.quantity.get(), "12")
        self.assertFalse(self.page.enabled.get())
        self.assertTrue(self.page.run_button.instate(["disabled"]))
        self.page.enabled.set(True)
        self.page.save_button.invoke()
        self.page.run_button.invoke()
        self.driver.submit_mailbox.assert_called_once_with(
            "MAILTAKE", [{"itemId": 3371, "quantity": 12, "enabled": True}])

    def test_saved_rules_and_actual_mail_contents_never_share_placeholder_rows(self):
        self.add_rule(item_id=3371, quantity=10)
        self.assertEqual(self.page.rule_table.get_children(), ("3371",))
        self.assertEqual(self.page.mail_table.get_children(), ())
        self.page._scan()
        request = self.page._pending[0]
        data = snapshot(request, item_id=2770, name="铜矿石")
        data["items"].extend(snapshot(request, item_id=3371, quantity=0, available=0, cod=0)["items"])
        self.deliver(data=data)
        self.assertEqual(self.page.rule_table.get_children(), ("3371",))
        self.assertEqual(self.page.rule_table.set("3371", "requested"), "10")
        self.assertEqual(self.page.mail_table.get_children(), ("2770",))
        self.assertEqual(self.page.mail_table.set("2770", "name"), "铜矿石")

    def test_mail_selection_only_prefills_id_without_adding_enabling_or_deleting_rules(self):
        self.add_rule(quantity=12, enabled=False)
        self.page._scan()
        request = self.page._pending[0]
        self.deliver(data=snapshot(request, item_id=2770))
        self.select(self.page.rule_table, 3371)
        previous = (self.directory / "mailbox.json").read_bytes()
        self.select(self.page.mail_table, 2770)
        self.assertEqual((self.page.item_id.get(), self.page.quantity.get(), self.page.enabled.get()),
                         ("2770", "12", False))
        self.assertEqual(self.page.rule_table.selection(), ())
        self.assertTrue(self.page.delete_button.instate(["disabled"]))
        self.page._delete_rule()
        self.assertEqual((self.directory / "mailbox.json").read_bytes(), previous)
        self.assertEqual(self.page.rules, [{"itemId": 3371, "quantity": 12, "enabled": False}])
        self.driver.submit_mailbox.assert_called_once_with("MAILSCAN")

    def test_edit_and_delete_always_apply_to_the_selected_left_rule(self):
        self.add_rule(item_id=3371, quantity=12)
        self.page._scan()
        request = self.page._pending[0]
        self.deliver(data=snapshot(request, item_id=2770))
        self.select(self.page.mail_table, 2770)
        self.page.quantity.set("3")
        self.page.save_button.invoke()
        self.root.update()
        self.select(self.page.rule_table, 3371)
        self.page.quantity.set("20")
        self.page.save_button.invoke()
        self.root.update()
        self.select(self.page.mail_table, 2770)
        self.page._delete_rule()
        self.assertEqual(load_rules(self.directory / "mailbox.json"), [
            {"itemId": 3371, "quantity": 20, "enabled": True},
            {"itemId": 2770, "quantity": 3, "enabled": True}])
        self.select(self.page.rule_table, 2770)
        self.page.delete_button.invoke()
        self.assertEqual(load_rules(self.directory / "mailbox.json"), [
            {"itemId": 3371, "quantity": 20, "enabled": True}])
        self.assertFalse(self.page.rule_table.exists("2770"))
        self.assertTrue(self.page.mail_table.exists("2770"))

    def test_mail_selection_of_existing_rule_does_not_copy_quantity_or_checkbox(self):
        self.add_rule()
        self.page._scan()
        self.deliver(data=snapshot(self.page._pending[0]))
        self.page.quantity.set("77")
        self.page.enabled.set(False)
        self.select(self.page.mail_table, 3371)
        self.assertEqual((self.page.item_id.get(), self.page.quantity.get(), self.page.enabled.get()),
                         ("3371", "77", False))
        self.assertEqual(load_rules(self.directory / "mailbox.json"), [
            {"itemId": 3371, "quantity": 10, "enabled": True}])

    def test_taken_out_item_retains_statistics_and_realtime_confirmed_count(self):
        self.add_rule()
        self.page._scan()
        self.deliver(data=snapshot(self.page._pending[0], name="游戏矿石"))
        self.page._run()
        data = snapshot(self.page._pending[0], status="done", received=10,
                        name="物品 3371", quantity=0, available=0, cod=0)
        data.update(loaded=0, total=0)
        data["items"][0]["planned"] = 10
        self.page.on_notice(data)
        self.deliver(data=data)
        self.assertEqual(self.page.mail_table.get_children(), ("3371",))
        self.assertEqual(self.page.mail_table.set("3371", "quantity"), "18")
        self.assertEqual(self.page.mail_table.set("3371", "taken"), "10")
        self.assertEqual(self.page.rule_table.get_children(), ("3371",))
        self.assertEqual(self.page.rule_table.set("3371", "name"), "游戏矿石")
        self.assertEqual(self.page.rule_table.set("3371", "received"), "10")
        self.assertEqual(self.page.rule_table.set("3371", "requested"), "10")

    def test_busy_selection_cannot_edit_or_toggle_either_rule(self):
        self.add_rule()
        self.page._scan()
        self.deliver(data=snapshot(self.page._pending[0], item_id=2770))
        previous = (self.directory / "mailbox.json").read_bytes()
        before = (self.page.item_id.get(), self.page.quantity.get(), self.page.enabled.get())
        self.driver.mailbox_busy = True
        self.page.refresh_status()
        self.select(self.page.mail_table, 2770)
        self.select(self.page.rule_table, 3371)
        with patch.object(self.page.rule_table, "identify_region", return_value="cell"), \
                patch.object(self.page.rule_table, "identify_column", return_value="#1"), \
                patch.object(self.page.rule_table, "identify_row", return_value="3371"):
            self.page._click_rule(SimpleNamespace(x=1, y=1))
        self.assertEqual((self.page.item_id.get(), self.page.quantity.get(), self.page.enabled.get()), before)
        self.assertEqual((self.directory / "mailbox.json").read_bytes(), previous)
        self.assertTrue(self.page.delete_button.instate(["disabled"]))
        self.assertEqual(self.page.rule_table.selection(), ())
        self.assertEqual(self.page.mail_table.selection(), ())
        self.driver.mailbox_busy = False
        self.page.refresh_status()
        self.assertTrue(self.page.delete_button.instate(["disabled"]))

    def test_partial_failure_keeps_unreported_mail_and_confirmed_left_progress(self):
        self.add_rule()
        self.page._scan()
        request = self.page._pending[0]
        data = snapshot(request, quantity=4, available=4, cod=0)
        data["items"].extend(snapshot(request, item_id=2770, name="铜矿石")["items"])
        self.deliver(data=data)
        self.page._run()
        request = self.page._pending[0]
        partial = snapshot(request, status="error", received=4, quantity=0, available=0, cod=0)
        partial.update(complete=False, total=8)
        self.page.on_notice(partial)
        self.deliver(ok=False, data=partial, error="邮箱已关闭")
        self.assertEqual(self.page.rule_table.get_children(), ("3371",))
        self.assertEqual(self.page.rule_table.set("3371", "received"), "4")
        self.assertEqual(self.page.mail_table.get_children(), ("2770", "3371"))
        self.assertEqual(self.page.mail_table.set("2770", "name"), "铜矿石")
        self.assertEqual(self.page.mail_table.set("3371", "quantity"), "4")
        self.assertEqual(self.page.mail_table.set("3371", "taken"), "4")
        self.assertIn("3 / 3", self.page.summary.get())
        self.assertIn("邮箱已关闭", self.page.status.get())
        self.assertIsNone(self.page._pending)

    def test_equal_width_panels_fit_narrow_window_and_scroll_independently(self):
        rules = [{"itemId": index, "quantity": 10, "enabled": True} for index in range(1, 33)]
        self.assertTrue(self.page._commit_rules(rules))
        self.page._scan()
        request = self.page._pending[0]
        data = snapshot(request)
        data["items"] = [snapshot(request, item_id=index)["items"][0] for index in range(1, 33)]
        self.deliver(data=data)
        self.page.pack_forget()
        self.page.place(x=0, y=0, width=760, height=650)
        self.root.attributes("-alpha", 0)
        if os.name == "nt":
            self.root.attributes("-disabled", True)
        self.root.overrideredirect(True)
        self.root.geometry("760x650+20000+20000")
        self.root.deiconify()
        self.root.update()
        self.assertLessEqual(abs(self.page.rule_panel.winfo_width() - self.page.mail_panel.winfo_width()), 1)
        self.assertEqual(self.page.rule_table.heading("requested", "text"), "目标")
        self.assertGreaterEqual(self.page.rule_table.column("name", "width"), 76)
        self.assertGreaterEqual(self.page.mail_table.column("name", "width"), 80)
        right_before = self.page.mail_table.yview()
        self.page.rule_table.yview_moveto(1)
        self.assertEqual(self.page.mail_table.yview(), right_before)
        self.assertGreater(self.page.rule_table.yview()[0], 0)
        left_before = self.page.rule_table.yview()
        self.page.mail_table.yview_moveto(1)
        self.assertEqual(self.page.rule_table.yview(), left_before)
        self.assertNotEqual(self.page.rule_table.cget("yscrollcommand"), self.page.mail_table.cget("yscrollcommand"))
        self.assertNotEqual(self.page.rule_table.cget("xscrollcommand"), self.page.mail_table.cget("xscrollcommand"))
        for width in (1000, 1120, 1200):
            self.page.place_configure(width=width, height=650)
            self.root.update_idletasks()
            self.assertLessEqual(abs(self.page.rule_panel.winfo_width() - self.page.mail_panel.winfo_width()), 1)
            self.assertEqual(self.page.rule_table.heading("requested", "text"), "目标数量")
            for table in (self.page.rule_table, self.page.mail_table):
                total = sum(table.column(key, "width") for key in table["columns"])
                self.assertLessEqual(total, table.winfo_width())

    def test_run_passes_selected_and_unselected_rules_without_editing_them(self):
        self.add_rule()
        self.add_rule(item_id=2770, quantity=3, enabled=False)
        before = [dict(rule) for rule in self.page.rules]
        self.page.run_button.invoke()
        self.driver.submit_mailbox.assert_called_once_with("MAILTAKE", before)
        submitted = self.driver.submit_mailbox.call_args.args[1]
        self.assertIsNot(submitted, self.page.rules)
        self.assertIsNot(submitted[0], self.page.rules[0])
        self.assertEqual(load_rules(self.directory / "mailbox.json"), before)

    def test_more_than_thirty_two_rules_allow_new_ids_and_existing_id_updates(self):
        for item_id in range(1, 34):
            self.add_rule(item_id=item_id)
            self.assertEqual(len(self.page.rules), item_id, f"添加 ID {item_id} 时失败：{self.page.status.get()}")
            self.assertEqual(self.page.rules[-1]["itemId"], item_id)
        self.assertEqual(load_rules(self.directory / "mailbox.json"), self.page.rules)
        self.add_rule(item_id=1, quantity=20)
        self.assertEqual(len(self.page.rules), 33)
        self.assertEqual(next(rule for rule in self.page.rules if rule["itemId"] == 1)["quantity"], 20)

    def test_transient_windows_replace_failure_saves_one_rule_once(self):
        self.add_rule(item_id=10)
        replace = os.replace
        busy = PermissionError()
        busy.winerror = 5

        def replace_after_denial(source, destination):
            if attempted.call_count == 1:
                raise busy
            return replace(source, destination)

        with patch("wow_auction.storage.atomic_file.os.replace", side_effect=replace_after_denial) as attempted:
            self.add_rule(item_id=11)
        self.assertGreaterEqual(attempted.call_count, 2)
        self.assertEqual([rule["itemId"] for rule in self.page.rules], [10, 11])
        self.assertEqual(load_rules(self.page.rules_path), self.page.rules)

    def test_replace_retry_is_bounded_and_stops_if_settings_change(self):
        self.add_rule(item_id=10)
        path = self.page.rules_path
        original = path.read_bytes()
        busy = PermissionError()
        busy.winerror = 5
        with patch("wow_auction.storage.atomic_file.os.replace", side_effect=busy) as attempted, \
                patch("wow_auction.storage.atomic_file.time.sleep") as wait:
            self.add_rule(item_id=11)
            self.assertEqual(attempted.call_count, 4)
            self.assertEqual(path.read_bytes(), original)
            self.assertIn("未保存", self.page.status.get())
            attempted.reset_mock()
            wait.side_effect = lambda _: path.write_bytes(original + b" ")
            self.add_rule(item_id=11)
            attempted.assert_called_once()
        self.assertEqual(path.read_bytes(), original + b" ")
        self.assertEqual([rule["itemId"] for rule in self.page.rules], [10])
        self.assertFalse(list(self.directory.glob("*.new")))

    def test_large_rule_table_renders_in_batches_and_new_last_item_can_be_selected(self):
        rules = [{"itemId": index + 1, "quantity": 10, "enabled": True} for index in range(4096)]
        self.assertTrue(self.page._commit_rules(rules))
        self.assertLess(len(self.page.rule_table.get_children()), len(rules))
        self.root.update()
        self.assertEqual(len(self.page.rule_table.get_children()), len(rules))
        self.add_rule(item_id=5000, quantity=12)
        self.assertEqual(self.page.rule_table.selection(), ("5000",))
        self.assertEqual(load_rules(self.directory / "mailbox.json")[-1]["itemId"], 5000)

    def test_receipt_refresh_updates_one_row_and_survives_interrupted_redraw(self):
        table = self.page.mail_table
        rows = [(str(i), (i, "矿石", 5, 5, 0, 0)) for i in range(300)]
        self.page._set_rows(table, rows)
        self.root.update_idletasks()
        table.selection_set("299")
        updated = [*rows[:-1], ("299", (299, "矿石", 5, 5, 0, 2))]
        with patch.object(table, "item", wraps=table.item) as write, patch.object(table, "move") as move:
            self.page._set_rows(table, updated)
            self.root.update_idletasks()
            write.assert_called_once_with("299", values=updated[-1][1])
            move.assert_not_called()
        self.assertEqual(table.selection(), ("299",))
        self.page._set_rows(table, list(reversed(updated)))
        self.page._set_rows(table, rows)
        self.root.update_idletasks()
        self.assertEqual(table.get_children(), tuple(iid for iid, _ in rows))
        self.assertEqual(table.item("299", "values")[-1], "0")

    def test_mailbox_status_colours_follow_running_stopped_and_error_states(self):
        from wow_auction.ui.status_style import ERROR, PAUSED, RUNNING, WAITING
        self.assertEqual(str(self.page.status_label.cget("foreground")), WAITING)
        self.page.scan_button.invoke()
        self.assertEqual(str(self.page.status_label.cget("foreground")), RUNNING)
        self.page.stop_button.invoke()
        self.assertEqual(str(self.page.status_label.cget("foreground")), PAUSED)
        self.deliver(ok=False, error="fixture incomplete")
        self.assertEqual(str(self.page.status_label.cget("foreground")), ERROR)

    def test_rule_checkbox_saves_only_known_rules_and_delete_removes_selection(self):
        self.add_rule()
        with patch.object(self.page.rule_table, "identify_region", return_value="cell"), \
                patch.object(self.page.rule_table, "identify_column", return_value="#1"), \
                patch.object(self.page.rule_table, "identify_row", return_value="3371"):
            self.page._click_rule(SimpleNamespace(x=1, y=1))
        self.assertFalse(load_rules(self.directory / "mailbox.json")[0]["enabled"])
        self.page._select_rule()
        self.page.delete_button.invoke()
        self.assertEqual(load_rules(self.directory / "mailbox.json"), [])
        self.assertFalse(self.page.rule_table.exists("3371"))
        self.assertTrue(self.page.run_button.instate(["disabled"]))

    def test_invalid_input_and_failed_save_preserve_rules_and_file(self):
        self.add_rule()
        previous = (self.directory / "mailbox.json").read_bytes()
        for value in ("0", "-1", "1.5", "abc", "１２"):
            with self.subTest(value=value):
                self.page.quantity.set(value)
                self.page.save_button.invoke()
                self.assertEqual((self.directory / "mailbox.json").read_bytes(), previous)
        self.page.quantity.set("20")
        with patch("wow_auction.ui.mailbox_ui.save_rules", side_effect=OSError("fixture write failure")):
            self.page.save_button.invoke()
        self.assertEqual(self.page.rules, [{"itemId": 3371, "quantity": 10, "enabled": True}])
        self.assertEqual((self.directory / "mailbox.json").read_bytes(), previous)
        self.assertIn("保留原规则", self.page.status.get())

    def test_corrupt_rules_are_preserved_and_cannot_be_overwritten(self):
        self.page.close()
        self.page.destroy()
        content = b"{broken-rules"
        (self.directory / "mailbox.json").write_bytes(content)
        self.page = MailboxPage(self.root, self.driver, self.directory)
        self.assertIn("原文件已保留", self.page.status.get())
        self.assertTrue(self.page.save_button.instate(["disabled"]))
        self.assertTrue(self.page.run_button.instate(["disabled"]))
        self.page.item_id.set("3371")
        self.page.quantity.set("10")
        self.page._save_rule()
        self.assertEqual((self.directory / "mailbox.json").read_bytes(), content)
        self.page.scan_button.invoke()
        self.driver.submit_mailbox.assert_called_once_with("MAILSCAN")

    def test_confirmed_pause_enables_manual_mail_only_after_settlement(self):
        self.add_rule()
        self.driver.paused = self.driver.pause_confirmed = True
        self.driver.draining = True
        self.page.refresh_status()
        for button in (self.page.scan_button, self.page.run_button, self.page.money_button):
            self.assertTrue(button.instate(["disabled"]))
        self.driver.draining = False
        self.page.refresh_status()
        for button in (self.page.scan_button, self.page.run_button, self.page.money_button):
            self.assertTrue(button.instate(["!disabled"]))
        self.driver.submit_mailbox.assert_not_called()
        self.page.run_button.invoke()
        self.driver.submit_mailbox.assert_called_once_with("MAILTAKE", self.page.rules)

    def test_busy_helper_unconfirmed_pause_and_market_disable_requests_with_explanation(self):
        self.add_rule()
        for attr, value, reason in (("mailbox_busy", True, "邮箱操作"), ("active", True, "拍卖助手"),
                                    ("paused", True, "暂停"), ("market_state", "scanning", "行情采集")):
            with self.subTest(attr=attr):
                old = getattr(self.driver, attr)
                setattr(self.driver, attr, value)
                self.page.refresh_status()
                self.assertTrue(self.page.run_button.instate(["disabled"]))
                self.assertTrue(self.page.scan_button.instate(["disabled"]))
                self.assertIn(reason, self.page.availability.get())
                self.page._run()
                self.driver.submit_mailbox.assert_not_called()
                setattr(self.driver, attr, old)
        self.page.refresh_status()
        self.assertTrue(self.page.run_button.instate(["!disabled"]))

    def test_current_attachment_is_displayed_without_counting_it_as_received(self):
        self.add_rule()
        self.page._run()
        request = self.page._pending[0]
        before = self.page.summary.get()
        self.page.on_notice({"request": "old", "taking": "铅瓶"})
        self.assertNotIn("铅瓶", self.page.status.get())
        self.page.on_notice({"request": request, "taking": "空瓶"})
        self.assertEqual(self.page.status.get(), "空瓶 · 取件中")
        self.assertEqual(self.page.summary.get(), before)
        self.page._stop()
        stopping = self.page.status.get()
        self.page.on_notice({"request": request, "taking": "铅瓶"})
        self.assertEqual(self.page.status.get(), stopping)

    def test_failed_result_keeps_previous_and_confirmed_partial_values(self):
        self.page._scan()
        request = self.page._pending[0]
        self.deliver(data=snapshot(request))
        before = self.page.mail_table.item("3371", "values")
        self.page._scan()
        self.deliver(ok=False, error="邮箱已关闭")
        self.assertEqual(self.page.mail_table.item("3371", "values"), before)
        self.add_rule()
        self.page._run()
        request = self.page._pending[0]
        self.page.on_notice(snapshot(request, status="running", received=4))
        self.deliver(ok=False, data=snapshot(request, status="error", received=4), error="背包已满")
        self.assertEqual(self.page.rule_table.set("3371", "received"), "4")
        self.assertIn("背包已满", self.page.status.get())
        self.assertIn("本次已取 4 个", self.page.summary.get())

    def test_unrelated_results_and_notices_cannot_replace_current_data(self):
        self.page._scan()
        request = self.page._pending[0]
        self.assertFalse(self.page.handle_result({"request": "other", "operation": "MAILSCAN", "ok": True,
                                                   "snapshot": snapshot("other")}))
        self.page.on_notice(snapshot("other"))
        self.assertEqual(self.page.mail_table.get_children(), ())
        self.assertEqual(self.page.rule_table.get_children(), ())
        self.page.on_notice(snapshot(request, status="running", received=2))
        self.assertEqual(self.page.mail_table.get_children(), ())
        self.assertIn("尚未统计", self.page.summary.get())
        self.assertEqual(self.page.rule_table.get_children(), ())
        self.deliver(data=snapshot(request))
        self.page.on_notice(snapshot(request, status="running", name="stale"))
        self.assertEqual(self.page.mail_table.set("3371", "name"), "测试矿石")

    def test_cancel_waits_for_final_result_and_close_cancels_only_own_work(self):
        self.add_rule()
        self.page.run_button.invoke()
        request = self.page._pending[0]
        self.page.stop_button.invoke()
        self.driver.cancel_mailbox.assert_called_once_with()
        self.assertTrue(self.page.stop_button.instate(["disabled"]))
        self.assertIsNotNone(self.page._pending)
        self.deliver(data=snapshot(request, status="stopped", received=4))
        self.assertIsNone(self.page._pending)
        self.page.close()
        self.driver.cancel_mailbox.assert_called_once_with()

    def test_close_pending_scan_releases_driver_and_cancels_once(self):
        self.page._scan()
        self.page.close()
        self.page.close()
        self.driver.cancel_mailbox.assert_called_once_with()
        self.assertIsNone(self.page.driver)
        self.page.refresh_status()
        self.assertFalse(self.page.handle_result({"request": "mail1", "operation": "MAILSCAN", "ok": True}))


if __name__ == "__main__":
    unittest.main()
