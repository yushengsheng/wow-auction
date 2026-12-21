"""Installer fault injection; all clients and data are disposable local fixtures."""
from __future__ import annotations

import json
import os
from pathlib import Path
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

import wow_auction.addon_installer as installer


def process_kernel(*, first_error=None, next_error=18):
    kernel = Mock()
    kernel.CreateToolhelp32Snapshot.return_value = 123
    kernel.CloseHandle.return_value = 1

    def first(snapshot, entry):
        if first_error is not None:
            installer.ctypes.set_last_error(first_error)
            return 0
        entry._obj.szExeFile = "unrelated.exe"
        return 1

    def next_process(snapshot, entry):
        if next_error is not None:
            installer.ctypes.set_last_error(next_error)
        return 0

    kernel.Process32FirstW.side_effect = first
    kernel.Process32NextW.side_effect = next_process
    return kernel


@unittest.skipUnless(os.name == "nt", "Windows process enumeration required")
class ProcessEnumerationTests(unittest.TestCase):
    def test_normal_empty_or_completed_snapshot_is_accepted(self):
        for first_error in (18, None):
            kernel = process_kernel(first_error=first_error)
            with self.subTest(first_error=first_error), patch.object(installer.ctypes, "WinDLL", return_value=kernel):
                self.assertEqual(installer._process_paths({"wow.exe"}, strict=True), [])
            kernel.CloseHandle.assert_called_once_with(123)

    def test_first_failure_and_incomplete_snapshot_are_not_game_closed(self):
        for stage in ("first", "next"):
            for error in (0, 5, 6):
                kernel = process_kernel(**{stage + "_error": error})
                with self.subTest(stage=stage, error=error), patch.object(installer.ctypes, "WinDLL", return_value=kernel):
                    with self.assertRaises(installer.InstallerError):
                        installer._process_paths({"wow.exe"}, strict=True)
                kernel.CloseHandle.assert_called_once_with(123)

    def test_missing_error_does_not_reuse_stale_end_of_list_code(self):
        kernel = process_kernel(next_error=None)
        def first(snapshot, entry):
            entry._obj.szExeFile = "unrelated.exe"
            installer.ctypes.set_last_error(18)
            return 1
        kernel.Process32FirstW.side_effect = first
        with patch.object(installer.ctypes, "WinDLL", return_value=kernel):
            with self.assertRaises(installer.InstallerError):
                installer._process_paths({"wow.exe"}, strict=True)
        kernel.CloseHandle.assert_called_once_with(123)


class InstallerTests(unittest.TestCase):
    def setUp(self):
        default_root = Path(__file__).resolve().parents[1] / "测试文件夹" / "release-060" / "installer"
        test_root = Path(os.environ.get("WAA_INSTALLER_TEST_ROOT", default_root))
        self.directory = test_root / uuid.uuid4().hex
        self.directory.mkdir(parents=True)
        (self.directory / "OWNER.txt").write_text("test_addon_installer.py fixture", encoding="utf-8")
        self.client = self.make_client("game")
        self.source = self.directory / "source" / installer.ADDON_NAME
        self.source.mkdir(parents=True)
        (self.source / "WoWAuctionAssist.toc").write_text(
            "## Interface: 16001\n## Title: 和平\n## Notes: 和平万岁\n## Version: test\nWoWAuctionAssist.lua\n", encoding="utf-8")
        (self.source / "WoWAuctionAssist.lua").write_bytes(b"-- new addon\n")
        self.backups = self.directory / "backups"
        self.target = self.client / "Interface" / "AddOns" / installer.ADDON_NAME
        self.version_patch = patch.object(installer, "_executable_version", return_value=(1, 60, 1, 71139))
        self.process_patch = patch.object(installer, "_process_paths", return_value=[])
        self.version_patch.start()
        self.process_patch.start()
        self.addCleanup(self.version_patch.stop)
        self.addCleanup(self.process_patch.stop)

    def make_client(self, name):
        root = self.directory / name / "_forever_"
        root.mkdir(parents=True)
        header = bytearray(136)
        header[:2] = b"MZ"
        struct.pack_into("<I", header, 60, 128)
        header[128:134] = b"PE\0\0\x64\x86"
        (root / "Wow.exe").write_bytes(header)
        (root / ".flavor.info").write_text("Product Flavor!STRING:0\nwowf\n", encoding="utf-8")
        return root

    def install(self):
        return installer.install_addon(self.client, source_dir=self.source, backup_root=self.backups)

    def old_addon(self):
        self.target.mkdir(parents=True)
        (self.target / "old.lua").write_bytes(b"-- original\n")
        return installer._tree_digest(self.target)

    def settings(self):
        account = self.client / "WTF" / "Account" / "fixture-account"
        character = account / "fixture-realm" / "fixture-character"
        character.mkdir(parents=True)
        one = account / "AddOns.txt"
        two = character / "AddOns.txt"
        one.write_bytes(b"OtherAddon: disabled\r\nWoWAuctionAssist: disabled\r\n")
        two.write_bytes(b"# fixture\nOtherAddon: enabled\nWoWAuctionAssist: disabled\n")
        return one, two

    def test_inspect_accepts_exe_directory_and_parent(self):
        for value in (self.client, self.client.parent, self.client / "Wow.exe"):
            self.assertEqual(installer.inspect_client(value).executable, (self.client / "Wow.exe").resolve())

    def test_missing_inventory_module_preserves_installed_addon(self):
        original = self.old_addon()
        toc = self.source / "WoWAuctionAssist.toc"
        toc.write_text(toc.read_text(encoding="utf-8") + "Inventory.lua\n", encoding="utf-8")
        with self.assertRaisesRegex(installer.InstallerError, "背包插件资源缺失"):
            self.install()
        self.assertEqual(installer._tree_digest(self.target), original)

    def test_missing_merchant_module_preserves_installed_addon(self):
        original = self.old_addon()
        toc = self.source / "WoWAuctionAssist.toc"
        toc.write_text(toc.read_text(encoding="utf-8") + "Merchant.lua\n", encoding="utf-8")
        with self.assertRaisesRegex(installer.InstallerError, "商店插件资源缺失"):
            self.install()
        self.assertEqual(installer._tree_digest(self.target), original)

    def test_missing_market_module_preserves_installed_addon(self):
        original = self.old_addon()
        toc = self.source / "WoWAuctionAssist.toc"
        contents = toc.read_text(encoding="utf-8")
        toc.write_text(contents.replace("WoWAuctionAssist.lua", "AuctionMarket.lua\nWoWAuctionAssist.lua"), encoding="utf-8")
        with self.assertRaisesRegex(installer.InstallerError, "全市场插件资源缺失"):
            self.install()
        self.assertEqual(installer._tree_digest(self.target), original)

    def test_market_module_load_order_preserves_installed_addon(self):
        original = self.old_addon()
        (self.source / "AuctionMarket.lua").write_text("-- fixture", encoding="utf-8")
        toc = self.source / "WoWAuctionAssist.toc"
        contents = toc.read_text(encoding="utf-8")
        for declaration in ("", "AuctionMarket.lua\n"):
            with self.subTest(declaration=declaration):
                toc.write_text(contents + declaration, encoding="utf-8")
                with self.assertRaisesRegex(installer.InstallerError, "全市场插件须在主模块之前加载"):
                    self.install()
        self.assertEqual(installer._tree_digest(self.target), original)

    def test_new_main_without_market_dependency_preserves_installed_addon(self):
        original = self.old_addon()
        (self.source / "WoWAuctionAssist.lua").write_text("local Market = _G.WAA_AuctionMarket.new()\n", encoding="utf-8")
        with self.assertRaisesRegex(installer.InstallerError, "全市场插件须在主模块之前加载"):
            self.install()
        self.assertEqual(installer._tree_digest(self.target), original)

    def test_rejects_unverified_version_and_conflicting_flavor(self):
        with patch.object(installer, "_executable_version", return_value=(1, 15, 7, 12345)):
            with self.assertRaises(installer.ClientValidationError):
                installer.inspect_client(self.client)
        (self.client / ".flavor.info").write_text("Product Flavor!STRING:0\nwow_classic\n", encoding="utf-8")
        with self.assertRaises(installer.ClientValidationError):
            installer.inspect_client(self.client)

    def test_runtime_accepts_matching_product_after_update_without_authorizing_install(self):
        manifest = self.client.parent / ".build.info"
        header = "Version!STRING:0|Active!DEC:1|Product!STRING:0\n"
        active = "1.61.2.99999|1|wowf\n"
        with patch.object(installer, "_executable_version", return_value=(1, 61, 2, 99999)):
            manifest.write_text(header + active, encoding="utf-8")
            verified = installer.inspect_client(self.client, for_runtime=True)
            self.assertEqual(verified.executable, (self.client / "Wow.exe").resolve())
            with self.assertRaises(installer.ClientValidationError):
                installer.install_addon(verified, source_dir=self.source)
            self.assertFalse(self.target.exists())
            for data in ("", header + "1.61.2.99999|1|wow\n", header + "1.61.2.99999|0|wowf\n",
                         header + "1.61.2.12345|1|wowf\n", header + active + "1.61.2.12345|1|wowf\n"):
                manifest.write_text(data, encoding="utf-8")
                with self.assertRaises(installer.ClientValidationError):
                    installer.inspect_client(self.client, for_runtime=True)
            manifest.write_text(header + active, encoding="utf-8")
            (self.client / ".flavor.info").write_text("Product Flavor!STRING:0\nwow_classic\n", encoding="utf-8")
            with self.assertRaises(installer.ClientValidationError):
                installer.inspect_client(self.client, for_runtime=True)

    def test_rejects_non_executable_and_wrong_folder(self):
        (self.client / "Wow.exe").write_text("not an executable", encoding="utf-8")
        with self.assertRaises(installer.ClientValidationError):
            installer.inspect_client(self.client)
        wrong = self.directory / "_retail_"
        wrong.mkdir()
        (wrong / "Wow.exe").write_bytes(b"MZ")
        with self.assertRaises(installer.ClientValidationError):
            installer.inspect_client(wrong / "Wow.exe")

    def test_discovery_deduplicates_but_preserves_multiple_clients(self):
        second = self.make_client("second")
        # Replacing the mapping leaves the native Windows environment intact;
        # clearing/restoring it drops inherited empty values used by child tools.
        with patch.object(installer, "_registry_roots", return_value=[]), patch.object(installer, "_newbeebox_roots", return_value=[]), patch.object(installer.os, "environ", {}):
            clients = installer.discover_clients([self.client, self.client / "Wow.exe", second])
        self.assertEqual(len(clients), 2)
        self.assertEqual({client.root for client in clients}, {self.client.resolve(), second.resolve()})

    def test_newbeebox_reads_game_path_without_inspecting_credentials(self):
        roaming = self.directory / "roaming"
        box = roaming / "NewBeeBox"
        box.mkdir(parents=True)
        (box / "db.json").write_text(json.dumps({"localGameInfoStorage": [{"localGameUrl": str(self.client.parent)}], "token": {"path": str(self.directory / "credential")}}), encoding="utf-8")
        with patch.object(installer.os, "environ", {"APPDATA": str(roaming)}):
            self.assertEqual(installer._newbeebox_roots(), [self.client.parent])

    def test_fresh_install_without_account_reports_first_login(self):
        result = self.install()
        self.assertFalse(result.activation_deferred)
        self.assertTrue(result.first_login)
        self.assertEqual(result.enabled_files, 0)
        self.assertIn("首次登录", result.message)
        self.assertEqual(installer._tree_digest(self.source), installer._tree_digest(self.target))
        self.assertFalse((self.client / "WTF").exists())

    def test_upgrade_preserves_old_addon_settings_and_saved_variables(self):
        old = self.old_addon()
        account, character = self.settings()
        saved = account.parent / "SavedVariables" / "WoWAuctionAssist.lua"
        saved.parent.mkdir()
        saved.write_bytes(b"user data\x00\xff")
        other = self.target.parent / "OtherAddon"
        other.mkdir()
        (other / "data.lua").write_bytes(b"other addon")
        result = self.install()
        self.assertFalse(result.activation_deferred)
        self.assertEqual(result.enabled_files, 2)
        self.assertFalse(result.first_login)
        self.assertEqual(installer._tree_digest(result.backup_path / installer.ADDON_NAME), old)
        self.assertEqual(account.read_bytes(), b"OtherAddon: disabled\r\nWoWAuctionAssist: enabled\r\n")
        self.assertEqual(character.read_bytes(), b"# fixture\nOtherAddon: enabled\nWoWAuctionAssist: enabled\n")
        self.assertEqual(saved.read_bytes(), b"user data\x00\xff")
        self.assertEqual((other / "data.lua").read_bytes(), b"other addon")
        self.assertEqual((result.backup_path / "settings-0.bin").read_bytes(), b"OtherAddon: disabled\r\nWoWAuctionAssist: disabled\r\n")

    def test_missing_account_setting_is_created_without_touching_character(self):
        account, character = self.settings()
        account.unlink()
        result = self.install()
        self.assertEqual(account.read_bytes(), b"WoWAuctionAssist: enabled\r\n")
        manifest = json.loads((result.backup_path / "restore.json").read_text(encoding="utf-8"))
        self.assertIsNone(manifest["settings"][0]["backup"])

    def test_enable_preserves_other_bytes_and_utf16(self):
        for data in (b"Other: disabled\r\n\xff\xfe-comment\r\n", b"Other: enabled", b"", b"\xef\xbb\xbf# addons\r\n"):
            result = installer._enable_bytes(data)
            self.assertTrue(result.startswith(data))
            self.assertIn(b"WoWAuctionAssist: enabled", result)
            self.assertEqual(installer._enable_bytes(result), result)
        for encoding, bom in (("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff")):
            data = bom + "Other: disabled\r\nWoWAuctionAssist: disabled\r\n".encode(encoding)
            self.assertEqual(installer._enable_bytes(data), bom + "Other: disabled\r\nWoWAuctionAssist: enabled\r\n".encode(encoding))

    def test_utf8_bom_first_addon_line_is_updated_once(self):
        data = b"\xef\xbb\xbfWoWAuctionAssist: disabled\r\nOther: disabled\r\n"
        result = installer._enable_bytes(data)
        self.assertEqual(result, b"\xef\xbb\xbfWoWAuctionAssist: enabled\r\nOther: disabled\r\n")
        self.assertEqual(result.count(b"WoWAuctionAssist:"), 1)

    def test_windows_reparse_attribute_is_rejected(self):
        original = Path.lstat

        def reparse_stat(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            if path == self.client:
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
            return info

        with patch.object(Path, "lstat", reparse_stat):
            with self.assertRaisesRegex(installer.InstallerError, "目录联接"):
                installer.inspect_client(self.client)

    def test_running_game_installs_files_without_accessing_settings(self):
        old = self.old_addon()
        settings = self.settings()
        before = [path.read_bytes() for path in settings]
        with patch.object(installer, "_process_paths", return_value=[self.client / "Wow.exe"]), patch.object(installer, "_settings_targets", side_effect=AssertionError("Running install must not inspect WTF")), patch.object(installer, "_atomic_write", side_effect=AssertionError("Running install must not write settings")):
            result = self.install()
        self.assertTrue(result.activation_deferred)
        self.assertFalse(result.first_login)
        self.assertEqual(result.enabled_files, 0)
        self.assertIn("重载界面", result.message)
        self.assertIn("重启游戏", result.message)
        self.assertNotIn("已写入启用", result.message)
        self.assertEqual(installer._tree_digest(self.target), installer._tree_digest(self.source))
        self.assertEqual(installer._tree_digest(result.backup_path / installer.ADDON_NAME), old)
        self.assertEqual([path.read_bytes() for path in settings], before)

    def test_unknown_process_state_defers_activation_and_skips_wtf(self):
        for failure in (installer.InstallerError("fixture unknown process"), OSError("fixture process query failure")):
            with self.subTest(failure=type(failure).__name__), patch.object(installer, "_process_paths", side_effect=failure), patch.object(installer, "_settings_targets", side_effect=AssertionError("Unknown state must not inspect WTF")):
                result = self.install()
            self.assertTrue(result.activation_deferred)
            self.assertEqual(result.enabled_files, 0)
            self.assertFalse((self.client / "WTF").exists())
            self.assertEqual(installer._tree_digest(self.target), installer._tree_digest(self.source))

    @unittest.skipUnless(os.name == "nt", "Windows process enumeration required")
    def test_incomplete_native_snapshot_installs_files_without_touching_wtf(self):
        old = self.old_addon()
        self.settings()
        before = installer._tree_digest(self.client / "WTF")
        self.process_patch.stop()
        kernel = process_kernel(next_error=5)
        with patch.object(installer.ctypes, "WinDLL", return_value=kernel), patch.object(installer, "_settings_targets", side_effect=AssertionError("Incomplete process list must not inspect WTF")), patch.object(installer, "_atomic_write", side_effect=AssertionError("Incomplete process list must not write settings")):
            result = self.install()
        self.assertTrue(result.activation_deferred)
        self.assertEqual(result.enabled_files, 0)
        self.assertEqual(installer._tree_digest(self.target), installer._tree_digest(self.source))
        self.assertEqual(installer._tree_digest(result.backup_path / installer.ADDON_NAME), old)
        self.assertEqual(installer._tree_digest(self.client / "WTF"), before)
        kernel.CloseHandle.assert_called_once_with(123)

    def test_invalid_bundled_resource_does_not_modify_client(self):
        (self.source / "WoWAuctionAssist.toc").write_text("## Interface: 11507\n", encoding="utf-8")
        with self.assertRaisesRegex(installer.InstallerError, "内置插件"):
            self.install()
        self.assertFalse(self.target.exists())
        self.assertFalse(self.backups.exists())

    def test_existing_install_lock_is_preserved(self):
        lock = self.client / ".WoWAuctionAssist-install.lock"
        lock.write_text("fixture", encoding="ascii")
        with self.assertRaisesRegex(installer.InstallerError, "安装锁"):
            self.install()
        self.assertEqual(lock.read_text(encoding="ascii"), "fixture")

    def test_failed_new_lock_write_or_close_does_not_leave_stale_lock(self):
        lock = self.client / ".WoWAuctionAssist-install.lock"
        original_open = Path.open

        for failure in ("write", "close"):
            class BrokenLock:
                def __init__(self, stream):
                    self.stream = stream

                def __enter__(self):
                    return self

                def write(self, data):
                    if failure == "write":
                        raise OSError("fixture lock write failure")
                    return self.stream.write(data)

                def __exit__(self, *args):
                    self.stream.close()
                    if failure == "close":
                        raise OSError("fixture lock close failure")

            def fail_lock(path, *args, **kwargs):
                stream = original_open(path, *args, **kwargs)
                return BrokenLock(stream) if path == lock else stream

            with self.subTest(failure=failure), patch.object(Path, "open", fail_lock):
                with self.assertRaises(installer.InstallerError):
                    self.install()
            self.assertFalse(lock.exists())
            self.assertFalse(self.target.exists())
        self.assertFalse(self.install().activation_deferred)

    def test_unchanged_denied_setting_is_not_reported_as_failed_rollback(self):
        old = self.old_addon()
        settings = self.settings()
        before = [path.read_bytes() for path in settings]
        with patch.object(installer, "_atomic_write", side_effect=PermissionError("fixture read-only settings")) as write:
            with self.assertRaisesRegex(installer.InstallerError, "没有写入权限") as caught:
                self.install()
        self.assertNotIn("回滚未完整完成", str(caught.exception))
        self.assertEqual(write.call_count, 1)
        self.assertEqual([path.read_bytes() for path in settings], before)
        self.assertEqual(installer._tree_digest(self.target), old)

    def test_backup_inside_target_is_rejected(self):
        old = self.old_addon()
        with self.assertRaisesRegex(installer.InstallerError, "备份目录"):
            installer.install_addon(self.client, source_dir=self.source, backup_root=self.target / "backups")
        self.assertEqual(installer._tree_digest(self.target), old)

    def test_setting_write_failure_restores_all_changed_settings_and_addon(self):
        old = self.old_addon()
        settings = self.settings()
        before = {path: path.read_bytes() for path in settings}
        write = installer._atomic_write
        attempts = []

        def fail_second(path, data):
            attempts.append(path)
            if len(attempts) == 2:
                raise OSError("fixture write failure")
            write(path, data)

        with patch.object(installer, "_atomic_write", side_effect=fail_second):
            with self.assertRaises(installer.InstallerError):
                self.install()
        self.assertEqual(installer._tree_digest(self.target), old)
        for path in settings:
            self.assertEqual(path.read_bytes(), before[path])

    def test_rename_failure_restores_old_addon(self):
        old = self.old_addon()
        replace = os.replace

        def fail_promotion(source, target):
            if Path(source).name.startswith(".WoWAuctionAssist-stage-"):
                raise OSError("fixture promotion failure")
            return replace(source, target)

        with patch.object(installer.os, "replace", side_effect=fail_promotion):
            with self.assertRaises(installer.InstallerError):
                self.install()
        self.assertEqual(installer._tree_digest(self.target), old)

    def test_temporary_windows_directory_lock_retries_after_rechecking_target(self):
        replace = os.replace
        calls = []
        def transient(source, target):
            calls.append(target)
            if len(calls) == 1:
                error = PermissionError("temporary sharing violation")
                error.winerror = 32
                raise error
            return replace(source, target)
        with patch.object(installer.os, "replace", side_effect=transient):
            result = self.install()
        self.assertTrue(result.first_login)
        self.assertEqual(calls, [self.target, self.target])
        self.assertEqual(installer._tree_digest(self.target), installer._tree_digest(self.source))

    def test_replacement_retry_does_not_overwrite_an_external_install(self):
        def changed(source, target):
            self.old_addon()
            error = PermissionError("temporary access denied")
            error.winerror = 5
            raise error
        with patch.object(installer.os, "replace", side_effect=changed) as replace:
            with self.assertRaisesRegex(installer.InstallerError, "发生变化"):
                self.install()
        self.assertEqual(replace.call_count, 1)
        self.assertEqual((self.target / "old.lua").read_bytes(), b"-- original\n")

    def test_stage_copy_failure_leaves_old_addon_and_settings(self):
        old = self.old_addon()
        settings = self.settings()
        before = [path.read_bytes() for path in settings]
        copy = installer.shutil.copytree

        def fail_stage(source, target, *args, **kwargs):
            if Path(source) == self.source:
                raise OSError("fixture staging failure")
            return copy(source, target, *args, **kwargs)

        with patch.object(installer.shutil, "copytree", side_effect=fail_stage):
            with self.assertRaises(installer.InstallerError):
                self.install()
        self.assertEqual(installer._tree_digest(self.target), old)
        self.assertEqual([path.read_bytes() for path in settings], before)

    def test_game_start_during_staging_stops_before_replacement(self):
        old = self.old_addon()
        with patch.object(installer, "_ensure_game_closed", side_effect=[None, installer.InstallerError("fixture game started")]):
            with self.assertRaisesRegex(installer.InstallerError, "安装期间无法继续确认游戏已关闭"):
                self.install()
        self.assertEqual(installer._tree_digest(self.target), old)

    def test_game_start_after_first_setting_write_rolls_back_install(self):
        old = self.old_addon()
        settings = self.settings()
        before = [path.read_bytes() for path in settings]
        checks = [None, None, None, installer.InstallerError("fixture game started")]
        with patch.object(installer, "_ensure_game_closed", side_effect=checks):
            with self.assertRaisesRegex(installer.InstallerError, "请重新安装"):
                self.install()
        self.assertEqual(installer._tree_digest(self.target), old)
        self.assertEqual([path.read_bytes() for path in settings], before)

    def test_rollback_removes_account_setting_created_by_failed_install(self):
        old = self.old_addon()
        account, character = self.settings()
        account.unlink()
        original = installer._atomic_write

        def fail_character(path, data):
            if path == character and b"WoWAuctionAssist: enabled" in data:
                raise OSError("fixture character write failure")
            return original(path, data)

        with patch.object(installer, "_atomic_write", side_effect=fail_character):
            with self.assertRaises(installer.InstallerError):
                self.install()
        self.assertFalse(account.exists())
        self.assertEqual(installer._tree_digest(self.target), old)

    def test_incomplete_settings_rollback_reports_and_keeps_verified_backup(self):
        old = self.old_addon()
        account, character = self.settings()
        original = installer._atomic_write

        def fail_install_and_one_restore(path, data):
            if path == character:
                if b"WoWAuctionAssist: enabled" in data:
                    original(path, data)
                raise installer.InstallerError("fixture inaccessible settings")
            return original(path, data)

        with patch.object(installer, "_atomic_write", side_effect=fail_install_and_one_restore):
            with self.assertRaisesRegex(installer.InstallerError, "自动回滚未完整完成"):
                self.install()
        self.assertEqual(installer._tree_digest(self.target), old)
        backups = list(self.backups.iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual(installer._tree_digest(backups[0] / installer.ADDON_NAME), old)

    def test_unsupported_settings_encoding_stops_without_mutation(self):
        old = self.old_addon()
        account, character = self.settings()
        account.write_bytes(b"binary\0settings")
        with self.assertRaisesRegex(installer.InstallerError, "编码无法安全识别"):
            self.install()
        self.assertEqual(account.read_bytes(), b"binary\0settings")
        self.assertEqual(installer._tree_digest(self.target), old)
        self.assertFalse(self.backups.exists())

    def test_readback_failure_rolls_back_addon_and_settings(self):
        old = self.old_addon()
        settings = self.settings()
        before = [path.read_bytes() for path in settings]
        digest = installer._tree_digest

        def corrupt_readback(path):
            result = digest(path)
            if Path(path) == self.target and "WoWAuctionAssist.lua" in result:
                result["WoWAuctionAssist.lua"] = "fixture-corrupt"
            return result

        with patch.object(installer, "_tree_digest", side_effect=corrupt_readback):
            with self.assertRaisesRegex(installer.InstallerError, "回读不一致"):
                self.install()
        self.assertEqual(installer._tree_digest(self.target), old)
        self.assertEqual([path.read_bytes() for path in settings], before)

    def test_settings_changed_during_install_are_not_overwritten(self):
        old = self.old_addon()
        account, character = self.settings()
        copy = installer.shutil.copytree

        def external_change(source, target, *args, **kwargs):
            result = copy(source, target, *args, **kwargs)
            if Path(source) == self.source:
                account.write_bytes(b"Other: external change\n")
            return result

        with patch.object(installer.shutil, "copytree", side_effect=external_change):
            with self.assertRaisesRegex(installer.InstallerError, "设置发生变化"):
                self.install()
        self.assertEqual(account.read_bytes(), b"Other: external change\n")
        self.assertEqual(installer._tree_digest(self.target), old)

    def test_partial_old_copy_cleanup_failure_keeps_successful_install(self):
        old = self.old_addon()
        remove = installer.shutil.rmtree

        def partially_remove(path, *args, **kwargs):
            if Path(path).name.startswith(".WoWAuctionAssist-old-"):
                (Path(path) / "old.lua").unlink()
                raise PermissionError("fixture partial cleanup")
            return remove(path, *args, **kwargs)

        with patch.object(installer.shutil, "rmtree", side_effect=partially_remove):
            result = self.install()
        self.assertEqual(installer._tree_digest(self.target), installer._tree_digest(self.source))
        self.assertEqual(installer._tree_digest(result.backup_path / installer.ADDON_NAME), old)
        self.assertIn("未能清理", result.message)

    def test_symbolic_link_in_destination_is_rejected(self):
        outside = self.directory / "outside"
        outside.mkdir()
        try:
            (self.client / "Interface").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("Windows symlink creation is unavailable")
        with self.assertRaisesRegex(installer.InstallerError, "符号链接"):
            self.install()
        self.assertEqual(list(outside.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
