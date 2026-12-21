"""Access checks use synthetic paths, process identities and a mocked UAC request."""
from contextlib import nullcontext
import ctypes
import os
from pathlib import Path
import stat
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

from wow_auction import desktop, windows_access as access
from wow_auction.bridge.launcher_bridge import ProcessIdentity
from wow_auction.config import Config
from wow_auction.validation import ValidationError


class WindowsAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures = Path(__file__).resolve().parents[1] / "测试文件夹"
        base = Path(os.environ.get("WAA_UPGRADE_TEST_ROOT", fixtures)).resolve()
        if not base.is_relative_to(fixtures):
            raise RuntimeError("Access fixtures must stay under 测试文件夹")
        cls.root = base / ("access-" + uuid.uuid4().hex)
        cls.root.mkdir(parents=True)
        (cls.root / "OWNER.txt").write_text("test_windows_access.py synthetic fixtures", encoding="utf-8")
        cls.data = cls.root / "中文 目录" / "data"
        cls.data.parent.mkdir()
        cls.game = ProcessIdentity(12, 34, os.path.normcase(str(cls.root / "_forever_" / "Wow.exe")))
        cls.launcher = ProcessIdentity(56, 78, os.path.normcase(str(cls.root / "Battle.net.exe")))
        cls.guarded = Config(auto_reentry=True, game_exe=cls.game.path)

    def setUp(self):
        self.enterContext(patch.object(sys, "frozen", True, create=True))
        self.ask = self.enterContext(patch.object(access.messagebox, "askyesno", return_value=False))
        self.error = self.enterContext(patch.object(access.messagebox, "showerror"))
        self.restart = self.enterContext(patch.object(access, "relaunch_as_admin", return_value=True))
        self.admin = self.enterContext(patch.object(access, "is_elevated", return_value=False))
        self.processes = self.enterContext(patch.object(access, "_Win32")).return_value
        self.processes.lease.side_effect = lambda item: nullcontext(item.pid)
        self.token = self.enterContext(patch.object(access, "_token_elevated", return_value=True))
        self.verify = self.enterContext(patch.object(access, "inspect_client"))

    def test_writable_data_is_created_without_checking_processes_or_elevation(self):
        directory = self.data.parent / "首次运行"
        self.assertTrue(access.prepare_access(directory, Config()))
        self.assertEqual(list(directory.iterdir()), [])
        self.assertFalse(access.requires_admin(directory / "不存在" / "子目录"))
        self.assertEqual(list(directory.iterdir()), [])
        self.processes.processes.assert_not_called()
        self.admin.assert_not_called()
        self.ask.assert_not_called()

    def test_source_never_creates_packaged_data_or_requests_elevation(self):
        directory = self.data.parent / "源码"
        with patch.object(sys, "frozen", False):
            self.assertTrue(access.prepare_access(directory, self.guarded))
        self.assertFalse(directory.exists())
        self.ask.assert_not_called()

    def test_redirected_data_or_existing_file_stops_before_any_write_or_prompt(self):
        for mode, flags in ((stat.S_IFLNK, 0), (stat.S_IFDIR, 0x400), (stat.S_IFREG, 0)):
            info = SimpleNamespace(st_mode=mode, st_file_attributes=flags)
            with self.subTest(mode=mode, flags=flags), patch.object(Path, "lstat", return_value=info), \
                    patch.object(Path, "mkdir") as mkdir, self.assertRaises(ValidationError):
                access.prepare_access(self.data, None)
            mkdir.assert_not_called()
        self.ask.assert_not_called()

    def test_data_path_rechecked_after_creation(self):
        redirected = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
        with patch.object(Path, "lstat", side_effect=[FileNotFoundError, redirected]), patch.object(Path, "mkdir"), \
                patch.object(access, "requires_admin") as check, self.assertRaises(ValidationError):
            access.prepare_access(self.data, None)
        check.assert_not_called()
        self.ask.assert_not_called()

    def test_denied_directory_creation_offers_relocation_if_confirmation_declined(self):
        with patch.object(Path, "mkdir", side_effect=PermissionError):
            self.assertFalse(access.prepare_access(self.data, None))
        self.ask.assert_called_once()
        self.restart.assert_not_called()
        self.assertIn("移到", self.error.call_args.args[1])

    def test_denied_access_requests_restart_before_lock_and_stops_if_uac_cancelled(self):
        self.ask.return_value = True
        for granted in (True, False):
            self.restart.return_value = granted
            with self.subTest(granted=granted), patch.object(desktop, "ROOT", self.data), \
                    patch.object(desktop, "ControllerLock") as lock, patch.object(desktop, "App") as app, \
                    patch.object(access, "requires_admin", return_value=True):
                desktop.main([])
            lock.assert_not_called()
            app.assert_not_called()
        self.assertEqual(self.restart.call_count, 2)
        self.error.assert_called_once()

    def test_blocked_elevated_process_and_nonpermission_errors_cannot_retry_uac(self):
        self.admin.return_value = True
        with patch.object(access, "requires_admin", return_value=True), self.assertRaises(ValidationError):
            access.prepare_access(self.data, None)
        with patch.object(Path, "mkdir", side_effect=OSError("I/O failure")), self.assertRaises(ValidationError):
            access.prepare_access(self.data, None)
        self.ask.assert_not_called()
        self.restart.assert_not_called()

    def test_elevated_guardian_target_can_be_declined_without_blocking_ordinary_start(self):
        self.processes.processes.return_value = [self.game]
        self.assertTrue(access.prepare_access(self.data, self.guarded))
        self.verify.assert_called_once_with(self.game.path, for_runtime=True)
        self.token.assert_called_once_with(self.game.pid)
        self.ask.assert_called_once()
        self.restart.assert_not_called()
        self.ask.return_value, self.restart.return_value = True, False
        self.assertTrue(access.prepare_access(self.data, self.guarded))
        self.error.assert_not_called()

    def test_confirmed_elevated_launcher_restarts_only_after_confirmation(self):
        self.processes.processes.side_effect = [[], [self.launcher]]
        self.ask.return_value = True
        self.assertFalse(access.prepare_access(self.data, self.guarded))
        self.token.assert_called_once_with(self.launcher.pid)
        self.ask.assert_called_once()
        self.restart.assert_called_once_with(standby=False)

    def test_mismatched_saved_launcher_or_unverified_game_cannot_request_elevation(self):
        self.processes.processes.side_effect = [[], [self.launcher], [self.game]]
        with patch.object(access, "GuardianStore") as store:
            store.return_value.state = {"launcher": str(self.root / "other" / "Battle.net.exe")}
            self.assertTrue(access.prepare_access(self.data, self.guarded))
        self.verify.side_effect = access.InstallerError("wrong version")
        self.assertTrue(access.prepare_access(self.data, self.guarded))
        self.token.assert_not_called()
        self.ask.assert_not_called()

    def test_unrelated_ambiguous_unreadable_and_ordinary_processes_do_not_request_uac(self):
        other = ProcessIdentity(8, 9, os.path.normcase(str(self.root / "other" / "_forever_" / "Wow.exe")))
        other_launcher = ProcessIdentity(9, 10, os.path.normcase(str(self.root / "other" / "Battle.net.exe")))
        retail = ProcessIdentity(9, 11, os.path.normcase(str(self.root / "_retail_" / "Wow.exe")))
        for processes in (([other],), ([self.game, other],), ([retail], []), ([], [self.launcher, other_launcher]),
                          (access.LauncherError("unreadable"),)):
            self.processes.processes.side_effect = processes
            self.assertTrue(access.prepare_access(self.data, self.guarded))
        self.token.assert_not_called()
        self.processes.processes.side_effect = [[self.game], [self.launcher]]
        self.token.return_value = False
        self.assertTrue(access.prepare_access(self.data, self.guarded))
        self.ask.assert_not_called()
        self.restart.assert_not_called()


@unittest.skipUnless(os.name == "nt", "Windows API")
class MockedWindowsApiTests(unittest.TestCase):
    def test_only_this_executable_is_requested_without_arguments(self):
        executable = Path(__file__).resolve().with_name("中文 路径.exe")
        shell = Mock()
        shell.ShellExecuteW.side_effect = [33, 33, 5, 2]
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(executable)), \
                patch.object(ctypes, "WinDLL", return_value=shell):
            self.assertTrue(access.relaunch_as_admin())
            shell.ShellExecuteW.assert_called_once_with(None, "runas", str(executable), None, str(executable.parent), 1)
            self.assertTrue(access.relaunch_as_admin(standby=True))
            shell.ShellExecuteW.assert_called_with(None, "runas", str(executable), "--installed-start", str(executable.parent), 1)
            self.assertFalse(access.relaunch_as_admin())
            with self.assertRaises(ValidationError):
                access.relaunch_as_admin()

    def test_permission_denied_is_distinct_from_missing_drive_or_io_error(self):
        kernel = Mock()
        kernel.CreateFileW.return_value = ctypes.c_void_p(-1).value
        with patch.object(ctypes, "WinDLL", return_value=kernel), \
                patch.object(ctypes, "get_last_error", side_effect=[5, 3, 32]):
            self.assertTrue(access.requires_admin(Path(__file__).parent))
            for error in ("missing", "sharing violation"):
                with self.subTest(error=error), self.assertRaises(ValidationError):
                    access.requires_admin(Path(__file__).parent)
        kernel.CloseHandle.assert_not_called()

    def test_token_query_failure_releases_the_handle(self):
        api = Mock()
        api.GetTokenInformation.return_value = False
        with patch.object(ctypes, "WinDLL", return_value=api), self.assertRaises(OSError):
            access._token_elevated(123)
        api.CloseHandle.assert_called_once()


if __name__ == "__main__":
    unittest.main()
