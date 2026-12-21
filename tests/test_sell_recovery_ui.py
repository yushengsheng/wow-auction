"""Retained-run pause controls; no real Driver, game input or user files."""
import os
import queue
import threading
import time
import unittest
from unittest.mock import Mock, patch

import wow_auction.ui.app_ui as app_ui
import wow_auction.desktop as desktop
import tests.test_app_ui as fixture


class RetainedPauseUITests(unittest.TestCase):
    def app(self):
        app = fixture.RuleSafetyTests().make_app([desktop.Rule(3372)])
        app.auction_market_page = None
        app.start_button, app.scan_button, app.install_button = Mock(), Mock(), Mock()
        app._refresh_metrics = Mock()
        app.driver.stop = threading.Event()
        return app

    def test_running_click_requests_hold_without_saving_or_resubmitting(self):
        app = self.app()
        app.driver.active = True

        def hold():
            app.driver.paused = True
            app.driver.active = False
            app.driver.stop.set()

        app.driver.hold.side_effect = hold
        app.toggle_run()
        app.driver.hold.assert_called_once_with()
        app.driver.pause.assert_not_called()
        app.driver.submit.assert_not_called()
        app.core.save_config.assert_not_called()
        self.assertIn("等待游戏确认", app.status.set.call_args.args[0])
        app.start_button.configure.assert_called_with(text="重试暂停", state="normal")

    def test_unconfirmed_pause_cannot_resume_and_ack_enables_original_run(self):
        app = self.app()
        app.driver.paused = True
        app.driver.stop.set()
        app.toggle_run()
        app.driver.submit.assert_not_called()
        app.driver.retry_pause.assert_called_once_with()
        self.assertIn("确认前不会继续", app.status.set.call_args.args[0])
        app.driver.pause_confirmed = True
        app._pause_state({"state": "paused", "generation": 4, "runId": "original"})
        app.start_button.configure.assert_called_with(text="继续运行", state="normal")
        self.assertIn("继续原轮", app.status.set.call_args.args[0])
        app.toggle_run()
        app.driver.submit.assert_called_once_with("RESUME", app.config, resume=True, generation=4)
        self.assertEqual(app._operation_request, ("request1", "RESUME"))
        app.start_button.configure.assert_called_with(text="正在继续 · 点击暂停", state="normal")

    def test_inflight_operations_can_be_paused_and_ignore_late_results(self):
        for operation in ("START", "SCAN", "RESUME"):
            with self.subTest(operation=operation):
                app = self.app()
                app._operation_request = ("inflight", operation)
                app.driver.paused = operation == "RESUME"
                app.driver.pause_confirmed = operation == "RESUME"
                app._update_controls()
                self.assertEqual(app.start_button.configure.call_args.kwargs["state"], "normal")

                def hold():
                    app.driver.generation += 1
                    app.driver.paused, app.driver.pause_confirmed, app.driver.active = True, False, False
                    app.driver.stop.set()

                app.driver.hold.side_effect = hold
                app.toggle_run()
                app.driver.hold.assert_called_once_with()
                self.assertIsNone(app._operation_request)
                app.start_button.configure.assert_called_with(text="重试暂停", state="normal")
                status = app.status.set.call_args
                with patch.object(app_ui.messagebox, "showerror") as error:
                    app._request_result({"request": "inflight", "operation": operation, "ok": False, "error": "late cancelled reply"})
                error.assert_not_called()
                self.assertEqual(app.status.set.call_args, status)
                app.driver.submit.assert_not_called()
                app.driver.pause.assert_not_called()

    def test_unconfirmed_ack_and_old_generation_never_report_paused_success(self):
        app = self.app()
        app.driver.paused = True
        app._pause_state({"state": "paused", "generation": 4})
        app.status.set.assert_not_called()
        app.driver.pause_confirmed = True
        app._pause_state({"state": "paused", "generation": 3})
        app.status.set.assert_not_called()
        app.driver.pause_confirmed = False
        app._pause_state({"state": "unconfirmed", "generation": 4, "error": "没有完整回执"})
        self.assertIn("没有完整回执", app.status.set.call_args.args[0])
        app.start_button.configure.assert_called_with(text="重试暂停", state="normal")

    def test_failed_pause_retry_remains_available_without_claiming_server_stopped(self):
        app = self.app()
        app.driver.paused = True
        app.driver.retry_pause.side_effect = desktop.BridgeError("仍在等待拍卖行")
        app.toggle_run()
        self.assertIn("仍未确认", app.status.set.call_args.args[0])
        app.start_button.configure.assert_called_with(text="重试暂停", state="normal")
        app.driver.submit.assert_not_called()
        app._pause_state({"state": "pending", "generation": 4})
        self.assertIn("本地已暂停", app.status.set.call_args.args[0])
        self.assertIn("等待游戏确认", app.status.set.call_args.args[0])
        app.start_button.configure.assert_called_with(text="重试暂停", state="normal")

    def test_end_or_f12_cannot_be_overwritten_by_late_pause_or_resume(self):
        for state in ("paused", "running"):
            app = self.app()
            app.driver.stop.set()
            app._pause_state({"state": state, "generation": 3})
            app.status.set.assert_not_called()
            app.start_button.configure.assert_not_called()
        app = self.app()
        app.pause()
        app.driver.pause.assert_called_once_with()
        self.assertIn("新一轮", app.status.set.call_args.args[0])
        app.start_button.configure.assert_called_with(text="开始运行", state="normal")

    def test_end_or_f12_clears_inflight_ui_generation_without_waiting_for_reply(self):
        for operation in ("START", "SCAN", "RESUME"):
            with self.subTest(operation=operation):
                app = self.app()
                app._operation_request = ("old", operation)
                app._operation_generation = 3
                app.driver.generation = 4
                app.driver.stop.set()
                app._update_controls()
                self.assertIsNone(app._operation_request)
                app.start_button.configure.assert_called_with(text="开始运行", state="normal")
                with patch.object(app_ui.messagebox, "showerror") as error:
                    app._request_result({"request": "old", "operation": operation, "ok": True})
                error.assert_not_called()
                app.driver.submit.assert_not_called()
                self.assertFalse(app.driver.active)

    def test_late_generation_status_cannot_overwrite_pause_and_strings_remain_compatible(self):
        app = self.app()
        app._closed = False
        app.driver.paused = True
        app.driver.request_results = queue.Queue()
        app.notices = queue.Queue()
        app.root = Mock()
        app._latest_snapshot = {}
        app._rule_state_signature = None
        app._operation_request = None
        app._poll_reads = Mock()
        app._poll_trade_logs = Mock()
        app.status.set("本地已暂停，等待游戏确认")
        app.status.set.reset_mock()
        app.notices.put(("status", {"generation": 3, "text": "已继续原本轮"}))
        app.pump()
        app.status.set.assert_not_called()
        app.notices.put(("status", {"generation": 4, "text": "本轮暂停已确认"}))
        app.pump()
        app.status.set.assert_called_once_with("本轮暂停已确认")
        app.notices.put(("status", "旧格式普通状态"))
        app.pump()
        app.status.set.assert_called_with("旧格式普通状态")
        self.assertTrue(app.driver.paused)
        app.driver.submit.assert_not_called()

    def test_failed_resume_keeps_pause_and_reports_error(self):
        app = self.app()
        app.driver.paused = app.driver.pause_confirmed = True
        app._operation_request = ("resume1", "RESUME")
        with patch.object(app_ui.messagebox, "showerror") as error:
            app._request_result({"request": "resume1", "operation": "RESUME", "ok": False, "error": "回执不匹配"})
        error.assert_called_once()
        self.assertIn("回执不匹配", app.status.set.call_args.args[0])
        app.start_button.configure.assert_called_with(text="继续运行", state="normal")
        app.driver.submit.assert_not_called()

    def test_save_settings_during_pause_preserves_pause_in_status(self):
        app = self.app()
        app.driver.paused = True
        app._config_request = "update1"
        app._request_result({"request": "update1", "operation": "CONFIG_UPDATE", "ok": True, "applied": False})
        self.assertIn("保持暂停", app.status.set.call_args.args[0])
        self.assertIn("继续时应用", app.status.set.call_args.args[0])
        self.assertNotIn("已结束", app.status.set.call_args.args[0])
        app.driver.submit.assert_not_called()

    def test_pause_metrics_and_rule_state_keep_run_visible_without_running_color(self):
        app = self.app()
        app.core, app.metrics = desktop, Mock()
        app._refresh_metrics = app_ui.App._refresh_metrics.__get__(app)
        app._latest_snapshot = {"ah": True, "nextScan": 80, "runId": "original", "runSpent": 40, "runBuyCount": 2}
        app.driver.paused = True
        app.driver.stop.set()
        for confirmed, expected in ((False, "暂停待确认"), (True, "暂停中")):
            app.driver.pause_confirmed = confirmed
            app._refresh_metrics()
            self.assertIn(expected, app.metrics.set.call_args.args[0])
            self.assertNotIn("已结束", app.metrics.set.call_args.args[0])
            self.assertIn("本轮已花：0金0银40铜", app.metrics.set.call_args.args[0])
            self.assertEqual(app_ui.serial_rule_state(app.rules[0], {},
                paused=True, pause_confirmed=confirmed), expected)

    @unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "isolated Tk root required")
    def test_actual_green_button_pauses_delayed_start_scan_resume_and_keeps_end_final(self):
        for operation in ("START", "SCAN", "RESUME"):
            with self.subTest(operation=operation):
                case = fixture.HiddenTkLayoutTests()
                case.setUp()
                try:
                    app, driver = case.app, case.driver
                    driver.generation = 4
                    driver.paused = driver.pause_confirmed = operation == "RESUME"
                    delivered = threading.Event()

                    def submit(*args, **kwargs):
                        def reply():
                            app._request_result({"request": "delayed", "operation": operation, "ok": True})
                            app._pause_state({"state": "running", "generation": 4})
                            delivered.set()
                        case.root.after(30, reply)
                        return "delayed"

                    def hold():
                        driver.generation += 1
                        driver.paused, driver.pause_confirmed, driver.active = True, False, False
                        driver.stop.set()

                    def end():
                        driver.generation += 1
                        driver.paused = driver.pause_confirmed = driver.active = False
                        driver.stop.set()

                    driver.submit.side_effect = submit
                    driver.hold = Mock(side_effect=hold)
                    driver.retry_pause = Mock()
                    driver.pause.side_effect = end
                    app.issue(operation)
                    self.assertEqual(app._operation_request, ("delayed", operation))
                    self.assertFalse(app.start_button.instate(("disabled",)))
                    self.assertEqual(app.start_button.cget("style"), "Run.TButton")
                    self.assertIn("点击暂停", app.start_button.cget("text"))
                    app.start_button.invoke()
                    driver.hold.assert_called_once_with()
                    self.assertTrue(driver.paused)
                    self.assertFalse(driver.pause_confirmed)
                    self.assertIsNone(app._operation_request)
                    self.assertEqual(app.start_button.cget("text"), "重试暂停")
                    self.assertFalse(app.start_button.instate(("disabled",)))
                    app.pause()
                    ended = app.status.get()
                    deadline = time.monotonic() + 1
                    while not delivered.is_set() and time.monotonic() < deadline:
                        case.root.update()
                        time.sleep(0.005)
                    self.assertTrue(delivered.is_set())
                    self.assertFalse(driver.active or driver.paused)
                    self.assertEqual(app.status.get(), ended)
                    self.assertEqual(app.start_button.cget("text"), "开始运行")
                    self.assertEqual(driver.submit.call_count, 1)
                finally:
                    case.tearDown()

    @unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "isolated Tk root required")
    def test_green_toggle_visible_and_removed_buttons_absent_in_both_window_sizes(self):
        case = fixture.HiddenTkLayoutTests()
        case.setUp()
        try:
            buttons = [widget for widget in case.widgets(case.root) if isinstance(widget, app_ui.ttk.Button)]
            self.assertFalse(any("核验" in button.cget("text") or "跳过异常" in button.cget("text") for button in buttons))
            labels = [widget.cget("text") for widget in case.widgets(case.root) if isinstance(widget, app_ui.ttk.Label)]
            self.assertFalse(any("未知买入占用额度" in text or "未知买入保留额度" in text for text in labels))
            self.assertFalse(hasattr(case.app, "recover_button"))
            self.assertFalse(hasattr(case.app, "recheck_button"))
            case.driver.paused, case.driver.pause_confirmed = False, False
            style = app_ui.ttk.Style(case.root)
            for size in ("1120x760", "760x520"):
                case.root.geometry(size)
                for paused, text in ((False, "运行中"), (True, "继续运行")):
                    case.driver.active = not paused
                    case.driver.paused = case.driver.pause_confirmed = paused
                    case.app._update_controls()
                    case.root.update()
                    button = case.app.start_button
                    self.assertEqual(button.cget("text"), text)
                    self.assertEqual(button.cget("style"), "Run.TButton")
                    self.assertEqual(style.lookup("Run.TButton", "background"), "#218449")
                    self.assertNotEqual(style.lookup("Run.TButton", "background", ("disabled",)), "#218449")
                    self.assertTrue(button.winfo_ismapped())
                    self.assertGreaterEqual(button.winfo_rootx(), case.root.winfo_rootx())
                    self.assertLessEqual(button.winfo_rootx() + button.winfo_width(), case.root.winfo_rootx() + case.root.winfo_width())
                    self.assertLessEqual(button.winfo_rooty() + button.winfo_height(), case.root.winfo_rooty() + case.root.winfo_height())
        finally:
            case.tearDown()


if __name__ == "__main__":
    unittest.main()
