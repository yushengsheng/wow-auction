"""Installer UI outcome and recovery checks; no Tk window or filesystem writes."""
from dataclasses import dataclass
from pathlib import Path
import queue
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import wow_auction.addon_installer as addon_installer
from wow_auction.ui.installer_ui import InstallerDialog
from wow_auction.bridge.winbridge import BridgeError


@dataclass(frozen=True)
class SavedConfig:
    game_exe: str = "saved-client"
    rules: tuple = ("saved-rule",)
    budget: int = 123


class InstallerUITests(unittest.TestCase):
    def setUp(self):
        self.dialog = object.__new__(InstallerDialog)
        self.dialog.busy = True
        self.dialog.results = queue.Queue()
        self.dialog.status = Mock()
        self.dialog.window = Mock()
        self.dialog._installed_result = self.dialog._installed_executable = None
        for name in ("discover_button", "browse_button", "install_button", "retry_button", "choice"):
            setattr(self.dialog, name, Mock())
        self.dialog.selected = SimpleNamespace(executable=Path("fixture/_forever_/Wow.exe"))
        self.saved = SavedConfig()
        self.dialog.app = SimpleNamespace(config=self.saved, config_path=Path("fixture/config.json"),
            read_config=Mock(side_effect=ValueError("unfinished numeric form value")),
            core=SimpleNamespace(save_config=Mock()), driver=SimpleNamespace(update_config=Mock()), status=Mock())
        self.messages = SimpleNamespace(showerror=Mock(), showwarning=Mock(), showinfo=Mock())
        self.patch = patch('wow_auction.ui.installer_ui.messagebox', self.messages)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def finish(self, result, operation="install"):
        self.dialog.results.put((operation, result))
        self.dialog._poll()

    def test_protected_addon_directory_offers_restart_without_writing_game_files(self):
        dialog = self.dialog
        dialog.busy = False
        dialog.choice.current.return_value = 0
        dialog.clients = [SimpleNamespace(root=Path("fixture/_forever_"))]
        dialog._work = Mock()
        dialog.app.close = Mock()
        dialog.app._closed = True
        self.messages.NO = "no"
        self.messages.askyesno = Mock(return_value=True)
        with patch("sys.frozen", True, create=True), patch("wow_auction.windows_access.is_elevated", return_value=False), \
                patch("wow_auction.windows_access.requires_admin", side_effect=[False, True]) as check:
            dialog.install()
        check.assert_called_with(dialog.clients[0].root / "Interface" / "AddOns")
        dialog.app.close.assert_called_once()
        self.assertTrue(dialog.app.admin_restart)
        dialog._work.assert_not_called()

    @staticmethod
    def installed(deferred=False):
        return addon_installer.InstallResult(Path("fixture/addon"), Path("fixture/backup"),
            0 if deferred else 1, False,
            "插件文件已安装，请启用并重载界面。" if deferred else "插件已安装并已写入启用设置。",
            activation_deferred=deferred)

    def rendered_messages(self):
        values = [args.args[0] for args in self.dialog.status.set.call_args_list]
        values += [args.args[0] for args in self.dialog.app.status.set.call_args_list]
        for function in (self.messages.showerror, self.messages.showwarning, self.messages.showinfo):
            values += [" ".join(args.args) for args in function.call_args_list]
        return "\n".join(values)

    def test_unknown_worker_error_identifies_stage_and_type_without_raw_details(self):
        for operation, stage in (("discover", "查找客户端"), ("inspect", "核验客户端"), ("install", "安装插件")):
            with self.subTest(operation=operation):
                self.finish(RuntimeError("PRIVATE_PATH_SECRET"), operation)
                message = self.dialog.status.set.call_args.args[0]
                self.assertIn(stage, message)
                self.assertIn("RuntimeError", message)
                self.assertNotIn("权限", message)
                self.assertEqual(self.messages.showerror.call_args.args[1], message)
        self.assertNotIn("PRIVATE_PATH_SECRET", self.rendered_messages())
        self.assertFalse(self.dialog.busy)

    def test_known_installer_failure_preserves_specific_safe_reason(self):
        self.finish(addon_installer.InstallerError("客户端版本不受支持"), "inspect")
        self.assertIn("客户端版本不受支持", self.dialog.status.set.call_args.args[0])
        self.messages.showerror.assert_called_once()
        self.dialog.app.core.save_config.assert_not_called()

    def test_success_saves_only_game_path_without_validating_unfinished_form(self):
        result = self.installed()
        self.finish(result)
        config = self.dialog.app.config
        self.assertEqual(config.game_exe, str(self.dialog.selected.executable))
        self.assertEqual((config.rules, config.budget), (self.saved.rules, self.saved.budget))
        self.dialog.app.read_config.assert_not_called()
        self.dialog.app.core.save_config.assert_called_once_with(self.dialog.app.config_path, config)
        self.dialog.app.driver.update_config.assert_called_once_with(config)
        self.messages.showinfo.assert_called_once_with("插件安装完成", result.message, parent=self.dialog.window)
        self.messages.showwarning.assert_not_called()
        self.dialog.retry_button.pack_forget.assert_called_once()

    def test_running_install_never_claims_automatic_activation(self):
        result = self.installed(deferred=True)
        self.finish(result)
        self.messages.showinfo.assert_called_once_with("插件文件安装完成", result.message, parent=self.dialog.window)
        self.assertIn("启用插件并重载", self.dialog.app.status.set.call_args.args[0])
        self.assertNotIn("已启用", self.dialog.app.status.set.call_args.args[0])

    def test_save_failure_preserves_saved_config_and_marks_installed_files(self):
        self.dialog.app.core.save_config.side_effect = PermissionError("PRIVATE_PATH_SECRET")
        self.finish(self.installed(deferred=True))
        self.assertIs(self.dialog.app.config, self.saved)
        self.dialog.app.driver.update_config.assert_not_called()
        message = self.dialog.status.set.call_args.args[0]
        self.assertIn("保存助手游戏路径", message)
        self.assertIn("PermissionError", message)
        self.assertIn("无需重复安装", message)
        self.assertIn("助手配置待重试", self.dialog.app.status.set.call_args.args[0])
        self.assertIn("尚未自动启用", self.dialog.app.status.set.call_args.args[0])
        self.assertNotIn("PRIVATE_PATH_SECRET", self.rendered_messages())
        self.messages.showwarning.assert_called_once()
        self.dialog.retry_button.pack.assert_called_once()

    def test_driver_bridge_failure_is_reported_after_successful_path_save(self):
        self.dialog.app.driver.update_config.side_effect = BridgeError("PRIVATE_PATH_SECRET")
        self.finish(self.installed())
        self.assertEqual(self.dialog.app.config.game_exe, str(self.dialog.selected.executable))
        message = self.dialog.status.set.call_args.args[0]
        self.assertIn("应用助手配置", message)
        self.assertIn("BridgeError", message)
        self.assertIn("插件文件已安装", message)
        self.assertNotIn("PRIVATE_PATH_SECRET", self.rendered_messages())
        self.messages.showwarning.assert_called_once()
        self.messages.showinfo.assert_not_called()

    def test_retry_applies_original_install_path_without_reinstalling_files(self):
        original = self.dialog.selected.executable
        self.dialog.app.driver.update_config.side_effect = [BridgeError("fixture failure"), None]
        with patch('wow_auction.ui.installer_ui.installer.install_addon') as install:
            self.finish(self.installed())
            self.dialog.selected = SimpleNamespace(executable=Path("another-client/_forever_/Wow.exe"))
            self.dialog.retry_config()
        install.assert_not_called()
        self.assertEqual(self.dialog.app.config.game_exe, str(original))
        self.assertEqual(self.dialog.app.driver.update_config.call_count, 2)
        self.messages.showinfo.assert_called_once()
        self.assertIsNone(self.dialog._installed_result)
        self.dialog.retry_button.pack_forget.assert_called_once()

    def test_retry_after_save_failure_preserves_newer_saved_rules(self):
        self.dialog.app.core.save_config.side_effect = [OSError("fixture failure"), None]
        self.finish(self.installed())
        self.dialog.app.config = SavedConfig(rules=("newly-saved-rule",), budget=456)
        self.dialog.retry_config()
        self.assertEqual((self.dialog.app.config.rules, self.dialog.app.config.budget), (("newly-saved-rule",), 456))
        self.dialog.app.driver.update_config.assert_called_once()
        self.dialog.app.read_config.assert_not_called()

    def test_new_install_replaces_previous_clients_pending_config_retry(self):
        self.dialog.app.core.save_config.side_effect = OSError("fixture failure")
        self.finish(self.installed())
        self.assertIsNotNone(self.dialog._installed_result)
        next_client = SimpleNamespace(executable=Path("another-client/_forever_/Wow.exe"))
        self.dialog.clients = [next_client]
        self.dialog.choice.current.return_value = 0
        self.dialog._work = Mock()
        self.dialog.install()
        self.assertIs(self.dialog.selected, next_client)
        self.assertIsNone(self.dialog._installed_result)
        self.assertIsNone(self.dialog._installed_executable)
        self.dialog.retry_button.pack_forget.assert_called_once()
        self.dialog._work.assert_called_once()
        self.finish(addon_installer.InstallerError("fixture next install failed"))
        self.dialog.retry_config()
        self.assertEqual(self.dialog.app.core.save_config.call_count, 1)
        self.dialog.app.driver.update_config.assert_not_called()

    def test_retry_while_worker_busy_does_not_write_config(self):
        self.dialog._installed_result = self.installed()
        self.dialog._installed_executable = self.dialog.selected.executable
        self.dialog.retry_config()
        self.dialog.app.core.save_config.assert_not_called()

    def test_discovery_selection_does_not_write_assistant_settings(self):
        client = SimpleNamespace(root=Path("fixture/_forever_"))
        self.finish([client], "discover")
        self.assertEqual(self.dialog.clients, [client])
        self.dialog.choice.current.assert_called_once_with(0)
        self.dialog.app.core.save_config.assert_not_called()
        self.messages.showinfo.assert_not_called()


class InstallerLayoutTests(unittest.TestCase):
    def setUp(self):
        self.dialog = object.__new__(InstallerDialog)
        self.dialog._closed = False
        self.dialog._fit_after = "pending-fit"
        self.dialog._status_trace = "status-trace"
        self.dialog.busy = False
        self.dialog.window = Mock()
        self.dialog.window.winfo_width.return_value = 720
        self.dialog.window.winfo_height.return_value = 310
        self.dialog.window.winfo_reqheight.return_value = 440
        self.dialog.window.winfo_screenheight.return_value = 1080
        self.dialog.note = Mock()
        self.dialog.note.cget.return_value = 644
        self.dialog.status = Mock()
        self.dialog.app = SimpleNamespace(_installer_dialog=self.dialog)

    def test_long_status_grows_height_without_changing_user_width(self):
        self.dialog._fit_height()
        self.dialog.window.geometry.assert_called_once_with("720x440")

    def test_fit_caps_automatic_growth_and_never_shrinks_user_height(self):
        self.dialog.window.winfo_screenheight.return_value = 480
        self.dialog._fit_height()
        self.dialog.window.geometry.assert_called_once_with("720x400")
        self.dialog.window.geometry.reset_mock()
        self.dialog.window.winfo_height.return_value = 600
        self.dialog._fit_height()
        self.dialog.window.geometry.assert_not_called()

    def test_layout_events_are_coalesced_while_geometry_settles(self):
        self.dialog.window.update_idletasks.side_effect = lambda: self.dialog._layout_changed(SimpleNamespace(width=680))
        self.dialog._schedule_fit()
        self.dialog._fit_height()
        self.dialog.window.after_idle.assert_not_called()
        self.dialog.note.configure.assert_not_called()
        self.dialog._layout_changed(SimpleNamespace(width=700))
        self.dialog._schedule_fit()
        self.dialog.note.configure.assert_called_once_with(wraplength=664)
        self.dialog.window.after_idle.assert_called_once()

    def test_close_cancels_pending_fit_and_removes_status_trace(self):
        self.dialog.close()
        self.dialog.window.after_cancel.assert_called_once_with("pending-fit")
        self.dialog.status.trace_remove.assert_called_once_with("write", "status-trace")
        self.dialog.window.destroy.assert_called_once()
        self.assertIsNone(self.dialog.app._installer_dialog)
        self.dialog._schedule_fit()
        self.dialog._fit_height()
        self.dialog.window.after_idle.assert_not_called()
        self.dialog.window.update_idletasks.assert_not_called()

    def test_destroy_handler_ignores_child_then_cancels_on_parent_destruction(self):
        self.dialog._stop_layout(SimpleNamespace(widget=self.dialog.note))
        self.assertFalse(self.dialog._closed)
        self.dialog._stop_layout(SimpleNamespace(widget=self.dialog.window))
        self.assertTrue(self.dialog._closed)
        self.dialog.window.after_cancel.assert_called_once_with("pending-fit")
        self.dialog.status.trace_remove.assert_called_once_with("write", "status-trace")


if __name__ == "__main__":
    unittest.main()
