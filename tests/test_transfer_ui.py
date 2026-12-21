"""Data transfers and installer shutdown with a simulated driver, no windows or files."""
from pathlib import Path
import queue
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from wow_auction.ui import app_ui, transfer_ui


class TransferPickerTests(unittest.TestCase):
    def test_menu_dispatches_one_archive_at_a_time(self):
        command = Mock()
        with patch.object(transfer_ui.ttk, "Menubutton") as button, patch.object(transfer_ui.tk, "Menu") as menu:
            self.assertIs(transfer_ui.transfer_button(Mock(), command), button.return_value)
        self.assertEqual(button.call_args.kwargs["text"], "资料管理")
        entries = menu.return_value.add_command.call_args_list
        self.assertEqual([entry.kwargs["label"] for entry in entries], ["导出资料…", "导入资料…"])
        for entry in entries:
            entry.kwargs["command"]()
        self.assertEqual([entry.args for entry in command.call_args_list], [("export",), ("import",)])

    def test_export_suggests_timestamped_zip_and_accepts_cancel(self):
        with patch.object(transfer_ui.filedialog, "asksaveasfilename", side_effect=["", "saved.zip"]) as save:
            self.assertIsNone(transfer_ui.choose_transfer_file(None, "export"))
            self.assertEqual(transfer_ui.choose_transfer_file(None, "export"), Path("saved.zip"))
        self.assertRegex(save.call_args.kwargs["initialfile"], r"^魔兽拍卖助手资料-\d{8}-\d{6}\.zip$")
        self.assertEqual(save.call_args.kwargs["defaultextension"], ".zip")

    def test_import_requires_explicit_overwrite_confirmation(self):
        with patch.object(transfer_ui.filedialog, "askopenfilename", side_effect=["", "saved.zip", "saved.zip"]), \
                patch.object(transfer_ui.messagebox, "askyesno", side_effect=[False, True]) as confirm:
            self.assertIsNone(transfer_ui.choose_transfer_file(None, "import"))
            confirm.assert_not_called()
            self.assertIsNone(transfer_ui.choose_transfer_file(None, "import"))
            self.assertEqual(transfer_ui.choose_transfer_file(None, "import"), Path("saved.zip"))
        self.assertEqual(confirm.call_args.kwargs["default"], "no")
        for term in ("saved.zip", "覆盖", "不另留备份", "运行缓存", "游戏路径"):
            self.assertIn(term, confirm.call_args.args[1])


class TransferLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.app = app = object.__new__(app_ui.App)
        app.root, app.status, app.transfer_button = Mock(), Mock(), Mock()
        app._closed = app._vial_close_pending = app._choosing_transfer = False
        app._upgrade_pending = app._upgrade_stopping = app.upgrade_ready = app.upgrade_refused = False
        app.transfer_refused = False
        app._pending_transfer = app.transfer_request = app._operation_request = None
        app._read_pending, app._deferred_reads = {}, {}
        app._read_thread = Mock()
        app._read_thread.is_alive.return_value = False
        app.mailbox_page, app.inventory_panel, app.auction_market_page = (Mock(reader_alive=False) for _ in range(3))
        self.driver = app.driver = SimpleNamespace(
            active=False, paused=False, editing_locked=False, draining=False, stop_failed=False,
            reentry_busy=False, vial_busy=False, mailbox_busy=False, background_alive=False, market_requested=False,
            jobs=SimpleNamespace(unfinished_tasks=0), ledger=SimpleNamespace(state={"pending": None}),
            market_status=Mock(return_value={"state": "idle"}), cancel_mailbox=Mock(), pause=Mock(),
            thread=Mock(), close=Mock(), close_succeeded=True)
        self.driver.thread.is_alive.return_value = True
        picker = patch.object(app_ui, "choose_transfer_file", return_value=Path("saved.zip"))
        self.picker = picker.start()
        self.addCleanup(picker.stop)

    def test_manual_operations_require_idle_including_pause_and_queued_tasks(self):
        app, driver = self.app, self.driver
        for obj, key, value in (
                (driver, "active", True), (driver, "paused", True), (driver, "editing_locked", True),
                (driver, "draining", True), (driver, "stop_failed", True), (driver, "mailbox_busy", True),
                (driver, "reentry_busy", True), (driver, "vial_busy", True), (driver, "background_alive", True),
                (driver, "market_requested", True),
                (driver.jobs, "unfinished_tasks", 1), (app, "_operation_request", ("one", "SCAN")),
                (app, "_config_request", "two"), (app, "_installer_dialog", Mock(busy=True)),
                (app, "_upgrade_pending", True), (driver.ledger, "state", {"pending": {"pending": "sell"}}),
                (driver, "market_status", lambda: {"state": "saving"})):
            with self.subTest(key=key), patch.object(obj, key, value, create=True):
                app._update_controls()
                app.transfer_button.configure.assert_called_with(state="disabled")
                app.request_transfer("export")
                app.request_transfer("import")
        app._update_controls()
        app.transfer_button.configure.assert_called_with(state="normal")
        self.picker.assert_not_called()
        driver.close.assert_not_called()

    def test_cancel_or_new_market_scan_during_picker_keeps_app_open(self):
        self.picker.return_value = None
        self.app.request_transfer("export")

        def choose(*_):
            self.driver.market_status.return_value = {"state": "scanning"}
            return Path("saved.zip")

        self.picker.side_effect = choose
        self.app.request_transfer("import")
        self.assertFalse(self.app._closed)
        self.assertIsNone(self.app.transfer_request)
        self.driver.close.assert_not_called()

    def test_transfer_publishes_only_after_driver_storage_and_readers_exit(self):
        app, driver = self.app, self.driver
        app.request_transfer("import")
        driver.close.assert_called_once_with()
        app._finish_close()
        self.assertIsNone(app.transfer_request)
        driver.thread.is_alive.return_value = False
        app._read_thread.is_alive.return_value = True
        app._finish_close()
        app.root.destroy.assert_not_called()
        app._read_thread.is_alive.return_value = False
        for owner, key in ((app.mailbox_page, "reader_alive"),
                           (app.inventory_panel, "reader_alive"), (app.auction_market_page, "reader_alive"),
                           (driver, "background_alive")):
            with self.subTest(key=key), patch.object(owner, key, True):
                app._finish_close()
                app.root.destroy.assert_not_called()
                self.assertIsNone(app.transfer_request)
        app._finish_close()
        app.root.destroy.assert_called_once_with()
        self.assertEqual(app.transfer_request, ("import", Path("saved.zip")))

    def test_close_failure_never_publishes_transfer(self):
        self.driver.close_succeeded = False
        self.app.request_transfer("export")
        self.driver.thread.is_alive.return_value = False
        self.app._finish_close()
        self.assertTrue(self.app.transfer_refused)
        self.assertIsNone(self.app.transfer_request)

    def test_exception_starting_close_cannot_be_overridden_by_worker_success(self):
        self.driver.close.side_effect = RuntimeError()
        self.app.request_transfer("export")
        self.driver.thread.is_alive.return_value = False
        self.app._finish_close()
        self.assertTrue(self.app.transfer_refused)
        self.assertIsNone(self.app.transfer_request)

    def test_upgrade_ends_busy_work_once_and_waits_for_settlement_and_storage(self):
        app, driver = self.app, self.driver
        driver.mailbox_busy = True
        app.request_upgrade_close()
        app.request_upgrade_close()
        driver.cancel_mailbox.assert_called_once_with()
        driver.pause.assert_called_once_with()
        driver.mailbox_busy, driver.draining = False, True
        app.close()
        driver.close.assert_not_called()
        driver.draining = False
        app.close()
        driver.close.assert_called_once_with()
        driver.thread.is_alive.return_value = False
        driver.background_alive = True
        app._finish_close()
        self.assertFalse(app.upgrade_ready)
        driver.background_alive = False
        app._finish_close()
        self.assertTrue(app.upgrade_ready)
        self.assertFalse(app.upgrade_refused)
        app.root.destroy.assert_called_once_with()

    def test_upgrade_pump_cancels_market_once_even_with_stale_scan_status(self):
        app, driver = self.app, self.driver
        driver.market_requested = True
        driver.market_status.return_value = {"state": "scanning"}
        driver.request_results, app.notices = queue.Queue(), queue.Queue()
        driver.config = app._config_request = app._rule_state_signature = None
        app._latest_snapshot = {}
        app.refresh_rules, app._refresh_metrics = Mock(), Mock()
        app._poll_reads, app._poll_trade_logs = Mock(), Mock()
        app.request_upgrade_close()
        driver.draining = True
        app.pump()
        driver.close.assert_not_called()
        driver.draining = driver.market_requested = False
        app.pump()
        driver.pause.assert_called_once_with()
        driver.close.assert_called_once_with()
        self.assertFalse(app.upgrade_ready)

    def test_upgrade_timeout_does_not_exit_later_without_a_new_request(self):
        self.driver.draining = True
        self.app.request_upgrade_close()
        with patch.object(app_ui.time, "monotonic", return_value=self.app._upgrade_stop_deadline):
            self.app.close()
        self.assertTrue(self.app.upgrade_refused)
        self.assertFalse(self.app._upgrade_pending)
        self.assertFalse(self.app.upgrade_ready)
        self.driver.close.assert_not_called()
        self.app.root.destroy.assert_not_called()

    def test_upgrade_does_not_restart_existing_drain_or_exit_on_failure(self):
        app, driver = self.app, self.driver
        driver.draining = True
        app.request_upgrade_close()
        driver.pause.assert_not_called()
        driver.stop_failed = True
        app.close()
        self.assertTrue(app.upgrade_refused)
        self.assertFalse(app.upgrade_ready)
        driver.close.assert_not_called()
        app.root.destroy.assert_not_called()
        driver.draining = driver.stop_failed = False
        app.request_upgrade_close()
        self.assertFalse(app.upgrade_refused)
        driver.close.assert_called_once_with()

    def test_upgrade_rejects_failed_worker_teardown(self):
        self.app.request_upgrade_close()
        self.driver.pause.assert_not_called()
        self.driver.close_succeeded = False
        self.driver.thread.is_alive.return_value = False
        self.app._finish_close()
        self.assertTrue(self.app.upgrade_refused)
        self.assertFalse(self.app.upgrade_ready)

    def test_upgrade_refuses_competing_file_dialog_and_pause_exception(self):
        self.app._choosing_transfer = True
        self.app.request_upgrade_close()
        self.assertTrue(self.app.upgrade_refused)
        self.app._choosing_transfer = False
        self.driver.active = True
        self.driver.pause.side_effect = RuntimeError()
        self.app.request_upgrade_close()
        self.driver.pause.assert_called_once_with()
        self.assertTrue(self.app.upgrade_refused)
        self.driver.close.assert_not_called()
