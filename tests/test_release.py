"""Release-specific safety contracts; no real game or account access."""
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import json
import io
import os
import wow_auction.desktop as desktop
import wow_auction.ui.app_ui as app_ui


class ReleaseTests(TestCase):
    def test_upgrade_backup_failure_at_startup_shows_preserved_data_reason(self):
        message = "升级前备份失败，原数据未转换；请检查程序目录的可写空间和权限"
        with patch.object(desktop, "load_config", return_value=desktop.Config(rules=(), budget=0)), \
                patch.object(desktop, "ControllerLock"), patch("tkinter.Tk"), \
                patch("tkinter.messagebox.showerror") as error, \
                patch.object(desktop, "App", side_effect=desktop.AccountingError(message)):
            self.assertEqual(desktop.main([]), 1)
        self.assertEqual(error.call_args.args[1], message)

    def test_lua_builder_default_still_requires_ci_before_download(self):
        import tools.ci_lua as ci_lua
        with patch('tools.ci_lua.os.environ', {**os.environ, "GITHUB_ACTIONS": "false"}), patch.object(ci_lua, "download_source") as download:
            with self.assertRaisesRegex(RuntimeError, "restricted"):
                ci_lua.main(["--work", "unused-test-path"])
        download.assert_not_called()

    def test_local_lua_builder_rejects_github_env_and_outside_paths(self):
        import tools.ci_lua as ci_lua
        with patch.object(ci_lua, "download_source") as download:
            with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
                ci_lua.main(["--local", "--github-env", "--work", "unused-test-path"])
            with self.assertRaisesRegex(RuntimeError, "safe child"):
                ci_lua.main(["--local", "--work", str(ci_lua.REPOSITORY / "unused-outside-fixture")])
        download.assert_not_called()

    def test_local_lua_builder_rejects_cmd_metacharacters_before_io(self):
        import tools.ci_lua as ci_lua
        with patch.object(ci_lua, "download_source") as download, patch.object(ci_lua, "reject_links") as inspect:
            for character in '&|<>^()':
                with self.subTest(character=character), self.assertRaisesRegex(RuntimeError, "safe child"):
                    ci_lua.main(["--local", "--work", str(ci_lua.REPOSITORY / "测试文件夹" / ("fixture" + character + "path"))])
        inspect.assert_not_called()
        download.assert_not_called()

    def test_huge_telemetry_number_is_validation_failure(self):
        from tests.test_desktop import snapshot
        for value in (10**1000, float("nan"), float("inf"), -1):
            with self.subTest(value_type=type(value).__name__):
                with self.assertRaises(desktop.ValidationError):
                    desktop.parse_snapshot(json.dumps(snapshot(scan=value)))

    def test_missing_config_starts_without_trade_rules_or_budget(self):
        path = Mock()
        path.exists.return_value = False
        config = desktop.load_config(path)
        self.assertEqual(config.rules, ())
        self.assertEqual(config.budget, 0)

    def test_existing_config_retains_rules(self):
        original = desktop.Config()
        self.assertEqual(desktop.Config.parse(original.to_dict()), original)

    def test_install_blocked_while_running(self):
        app = object.__new__(app_ui.App)
        app.driver = SimpleNamespace(active=True)
        app.status = Mock()
        with patch('wow_auction.ui.installer_ui.InstallerDialog') as dialog:
            app.install_addon()
        dialog.assert_not_called()

    def test_install_dialog_blocks_trade_submission(self):
        app = object.__new__(app_ui.App)
        app._installer_dialog = Mock()
        app.driver, app.status = Mock(), Mock()
        app.issue("START")
        app.driver.submit.assert_not_called()

    def test_close_cannot_interrupt_install_transaction(self):
        app = object.__new__(app_ui.App)
        app._installer_dialog = SimpleNamespace(busy=True)
        app.driver, app.status = Mock(), Mock()
        app.close()
        app.driver.close.assert_not_called()

    def test_bundle_resource_version_matches_release(self):
        from tools.build_release import VERSION
        self.assertEqual(VERSION, desktop.APP_VERSION)
        toc = (desktop.RESOURCE_ROOT / "addon/WoWAuctionAssist/WoWAuctionAssist.toc").read_text(encoding="utf-8")
        self.assertIn("## Version: " + desktop.APP_VERSION, toc)
        self.assertIn('local UI_VERSION = "' + desktop.APP_VERSION + '"',
                      (desktop.RESOURCE_ROOT / "addon/WoWAuctionAssist/WoWAuctionAssist.lua").read_text(encoding="utf-8"))

    def test_portable_bundle_guard_rejects_personal_data_in_every_directory(self):
        from tools.build_release import BUNDLE_DIRECTORY, validate_bundle_members
        required = [BUNDLE_DIRECTORY + "/WoWAuctionAssist.exe", BUNDLE_DIRECTORY + "/启动助手.vbs"]
        private = ("config.json", "config.验收前备份.json", "config.json.new", "journal.json.new",
                   "journal.json", "names.json", "bridge-cache.json", "mailbox-state.json", "mailbox-state.json.new",
                   ".mailbox-state.json.fixture.tmp", "guardian-state.json", ".guardian-state.json.fixture.tmp",
                   "waa-" + "a" * 32 + ".new", "WAA-" + "0" * 32 + ".NEW",
                   "accounting.sqlite3", "auction-market.sqlite3", "auction-market.sqlite3-wal",
                   "auction-market.sqlite3-shm", "accounting.sqlite3.partial", "accounting.sqlite3-journal",
                   "legacy.db", "legacy.db-wal",
                   "history.jsonl", "events.jsonl", "market.1.jsonl", "debug.log", "config.json.bak",
                   "LOGS/day/output.txt", "备份/config.txt", "BACKUPS/config.txt", "cache/state.bin",
                   ".cache/state.bin", "__pycache__/module.pyc")
        for name in private:
            for directory in ("", "_internal/addon/"):
                with self.subTest(name=name, directory=directory), self.assertRaisesRegex(ValueError, "personal data"):
                    validate_bundle_members([*required, BUNDLE_DIRECTORY + "/" + directory + name])

    def test_portable_bundle_requires_stable_safe_windows_paths_and_both_entry_files(self):
        from tools.build_release import BUNDLE_DIRECTORY, validate_bundle_members
        required = [BUNDLE_DIRECTORY + "/WoWAuctionAssist.exe", BUNDLE_DIRECTORY + "/启动助手.vbs"]
        validate_bundle_members([*required, BUNDLE_DIRECTORY + "/_internal/base_library.zip",
                                 BUNDLE_DIRECTORY + "/_internal/addon/config.lua"])
        invalid = ("", ".", "WoWAuctionAssist-9.9/other.txt", "other.txt", "/other.txt", "C:/other.txt",
                   BUNDLE_DIRECTORY + "/../other.txt", BUNDLE_DIRECTORY + "/CONFIG.JSON.",
                   BUNDLE_DIRECTORY + "/file:stream", BUNDLE_DIRECTORY + "\\config.json")
        for name in invalid:
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_bundle_members([*required, name])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            validate_bundle_members([*required, BUNDLE_DIRECTORY + "/WOWAUCTIONASSIST.EXE"])
        for name in required:
            with self.subTest(missing=name), self.assertRaisesRegex(ValueError, "missing"):
                validate_bundle_members([member for member in required if member != name])

    def test_connection_diagnostic_uses_no_cache_and_reports_no_private_payload(self):
        import wow_auction.package_check as package_check
        from tests.test_desktop import snapshot
        bridge = Mock(last_read_stats={"anchor": True, "bytes": 64})
        bridge.assert_ready = Mock()
        bridge.read_snapshot.side_effect = [json.dumps(snapshot(i)) for i in range(1, 4)]
        report = Mock()
        with patch('wow_auction.bridge.winbridge.WindowsBridge', return_value=bridge) as create_bridge, patch('wow_auction.package_check.Path', return_value=report):
            self.assertEqual(package_check.run_connection_check("report.json", "fixture.exe"), 0)
        create_bridge.assert_called_once_with("fixture.exe", use_cache=False)
        result = json.loads(report.write_text.call_args.args[0])
        self.assertTrue(result["ok"])
        self.assertEqual(result["verified_frames"], 3)
        self.assertFalse(result["cache_used"] or result["input_sent"])
        self.assertNotIn("items", result)
        self.assertNotIn("session", result)
        bridge.close.assert_called_once()

    def test_connection_diagnostic_retries_only_the_first_unavailable_frame_once(self):
        from wow_auction import package_check
        from wow_auction.bridge.winbridge import InputStopped, ProcessChanged, SnapshotUnavailable
        from tests.test_desktop import snapshot
        frames = [json.dumps(snapshot(i)) for i in range(1, 4)]
        for reads, code, retries in (
                ([SnapshotUnavailable(), *frames], 0, 1),
                ([SnapshotUnavailable(), SnapshotUnavailable()], 1, 1),
                ([frames[0], SnapshotUnavailable()], 1, 0),
                ([InputStopped()], 1, 0), ([ProcessChanged()], 1, 0)):
            with self.subTest(code=code, retries=retries, reads=len(reads)):
                bridge = Mock(assert_ready=Mock(), last_read_stats={"anchor": True, "bytes": 64})
                bridge.read_snapshot.side_effect = reads
                report = Mock()
                with patch("wow_auction.bridge.winbridge.WindowsBridge", return_value=bridge), \
                        patch.object(package_check, "Path", return_value=report):
                    self.assertEqual(package_check.run_connection_check("report.json", "fixture.exe"), code)
                self.assertEqual(bridge.read_snapshot.call_count, len(reads))
                result = json.loads(report.write_text.call_args.args[0])
                self.assertEqual(result["initial_retries"], retries)
                self.assertEqual(result.get("verified_frames", 0), 3 if code == 0 else 0)
                bridge.close.assert_called_once()

    def test_connection_diagnostic_blocks_input_and_closes_on_failure(self):
        import wow_auction.package_check as package_check
        bridge = Mock()
        bridge.assert_ready = Mock()
        bridge.read_snapshot.side_effect = lambda: bridge._post(1, 2, 3)
        report = Mock()
        with patch('wow_auction.bridge.winbridge.WindowsBridge', return_value=bridge), patch('wow_auction.package_check.Path', return_value=report):
            self.assertEqual(package_check.run_connection_check("report.json", "fixture.exe"), 1)
        result = json.loads(report.write_text.call_args.args[0])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "BridgeError")
        bridge.close.assert_called_once()
