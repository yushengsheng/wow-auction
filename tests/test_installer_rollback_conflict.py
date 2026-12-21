"""Rollback conflicts against disposable clients; reuse the existing installer fixture."""
import json
import unittest
from unittest.mock import patch

import wow_auction.addon_installer as installer
from tests import test_addon_installer as fixtures


class InstallerRollbackConflictTests(unittest.TestCase):
    setUp = fixtures.InstallerTests.setUp
    make_client = fixtures.InstallerTests.make_client
    install = fixtures.InstallerTests.install
    old_addon = fixtures.InstallerTests.old_addon
    settings = fixtures.InstallerTests.settings

    def _assert_original_backup(self, old, originals):
        self.assertEqual(installer._tree_digest(self.target), old)
        backups = list(self.backups.iterdir())
        self.assertEqual(len(backups), 1)
        backup = backups[0]
        self.assertEqual(installer._tree_digest(backup / installer.ADDON_NAME), old)
        manifest = json.loads((backup / "restore.json").read_text(encoding="utf-8"))
        saved = {self.client / row["path"]:
                 (backup / row["backup"]).read_bytes() if row["backup"] else None
                 for row in manifest["settings"]}
        self.assertEqual(saved, originals)
        self.assertFalse((self.client / ".WoWAuctionAssist-install.lock").exists())
        self.assertFalse(list(self.client.glob(".WoWAuctionAssist-stage-*")))

    def test_external_edit_after_first_write_is_preserved_when_second_write_fails(self):
        old = self.old_addon()
        account, character = self.settings()
        originals = {path: path.read_bytes() for path in (account, character)}
        external = b"OtherAddon: enabled\nWoWAuctionAssist: enabled\nExternalAddon: enabled\n"
        write = installer._atomic_write

        def fail_character(path, data):
            if path == character:
                account.write_bytes(external)
                raise OSError("synthetic second-setting failure")
            return write(path, data)

        with patch.object(installer, "_atomic_write", side_effect=fail_character):
            with self.assertRaisesRegex(installer.InstallerError, "自动回滚未完整完成") as caught:
                self.install()
        self.assertNotIn("原有数据已恢复", str(caught.exception))
        self.assertEqual(account.read_bytes(), external)
        self.assertEqual(character.read_bytes(), originals[character])
        self._assert_original_backup(old, originals)

    def test_external_edit_to_newly_created_setting_is_not_deleted(self):
        old = self.old_addon()
        account, character = self.settings()
        account.unlink()
        originals = {account: None, character: character.read_bytes()}
        external = b"OtherAddon: enabled\nExternalAddon: enabled\n"
        write = installer._atomic_write

        def fail_character(path, data):
            if path == character:
                account.write_bytes(external)
                raise OSError("synthetic second-setting failure")
            return write(path, data)

        with patch.object(installer, "_atomic_write", side_effect=fail_character):
            with self.assertRaisesRegex(installer.InstallerError, "自动回滚未完整完成"):
                self.install()
        self.assertEqual(account.read_bytes(), external)
        self.assertEqual(character.read_bytes(), originals[character])
        self._assert_original_backup(old, originals)

    def test_external_deletion_after_first_write_is_not_recreated(self):
        old = self.old_addon()
        account, character = self.settings()
        originals = {path: path.read_bytes() for path in (account, character)}
        write = installer._atomic_write

        def fail_character(path, data):
            if path == character:
                account.unlink()
                raise OSError("synthetic second-setting failure")
            return write(path, data)

        with patch.object(installer, "_atomic_write", side_effect=fail_character):
            with self.assertRaisesRegex(installer.InstallerError, "自动回滚未完整完成"):
                self.install()
        self.assertFalse(account.exists())
        self.assertEqual(character.read_bytes(), originals[character])
        self._assert_original_backup(old, originals)

    def test_unchanged_second_setting_and_first_write_roll_back_completely(self):
        old = self.old_addon()
        account, character = self.settings()
        originals = {path: path.read_bytes() for path in (account, character)}
        write = installer._atomic_write

        def fail_character(path, data):
            if path == character:
                raise PermissionError("synthetic denied second-setting write")
            return write(path, data)

        with patch.object(installer, "_atomic_write", side_effect=fail_character) as attempts:
            with self.assertRaisesRegex(installer.InstallerError, "没有写入权限"):
                self.install()
        self.assertEqual([call.args[0] for call in attempts.call_args_list], [account, character, account])
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)
        self._assert_original_backup(old, originals)

    def test_new_setting_is_removed_when_only_installer_bytes_remain(self):
        old = self.old_addon()
        account, character = self.settings()
        account.unlink()
        originals = {account: None, character: character.read_bytes()}
        write = installer._atomic_write

        def fail_character(path, data):
            if path == character:
                raise OSError("synthetic second-setting failure")
            return write(path, data)

        with patch.object(installer, "_atomic_write", side_effect=fail_character):
            with self.assertRaisesRegex(installer.InstallerError, "原有数据已恢复"):
                self.install()
        self.assertFalse(account.exists())
        self.assertEqual(character.read_bytes(), originals[character])
        self._assert_original_backup(old, originals)

    def test_already_restored_setting_is_not_written_again(self):
        old = self.old_addon()
        account, character = self.settings()
        originals = {path: path.read_bytes() for path in (account, character)}
        write = installer._atomic_write

        def fail_character(path, data):
            if path == character:
                account.write_bytes(originals[account])
                raise OSError("synthetic second-setting failure")
            return write(path, data)

        with patch.object(installer, "_atomic_write", side_effect=fail_character) as attempts:
            with self.assertRaisesRegex(installer.InstallerError, "原有数据已恢复"):
                self.install()
        self.assertEqual(attempts.call_count, 2)
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)
        self._assert_original_backup(old, originals)

    def test_failed_restore_keeps_installed_bytes_and_verified_original_backup(self):
        old = self.old_addon()
        account, character = self.settings()
        originals = {path: path.read_bytes() for path in (account, character)}
        write = installer._atomic_write

        def fail_character_and_restore(path, data):
            if path == character or path == account and data == originals[account]:
                raise OSError("synthetic write or restore failure")
            return write(path, data)

        with patch.object(installer, "_atomic_write", side_effect=fail_character_and_restore):
            with self.assertRaisesRegex(installer.InstallerError, "自动回滚未完整完成"):
                self.install()
        self.assertEqual(account.read_bytes(), installer._enable_bytes(originals[account]))
        self.assertEqual(character.read_bytes(), originals[character])
        self._assert_original_backup(old, originals)

    def test_running_game_keeps_settings_outside_install_and_rollback(self):
        old = self.old_addon()
        self.settings()
        before = installer._tree_digest(self.client / "WTF")
        with patch.object(installer, "_process_paths", return_value=[self.client / "Wow.exe"]), \
                patch.object(installer, "_settings_targets", side_effect=AssertionError("must not inspect settings")), \
                patch.object(installer, "_atomic_write", side_effect=AssertionError("must not write settings")):
            result = self.install()
        self.assertTrue(result.activation_deferred)
        self.assertEqual(result.enabled_files, 0)
        self.assertEqual(installer._tree_digest(self.client / "WTF"), before)
        self.assertEqual(installer._tree_digest(result.backup_path / installer.ADDON_NAME), old)
        self.assertEqual(installer._tree_digest(self.target), installer._tree_digest(self.source))


if __name__ == "__main__":
    unittest.main()
