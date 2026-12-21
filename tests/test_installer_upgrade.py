"""Install actual tagged addon files into disposable clients, never a real game."""
import os
from pathlib import Path
import struct
import unittest
from unittest.mock import patch
import uuid

import wow_auction.addon_installer as installer
from wow_auction.desktop import APP_VERSION
import tests.test_upgrade_lua as upgrade
from tests.test_market_lua import core_addon_source


class InstallerUpgradeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old_files = {name: upgrade.historical_addon_file(name)
                         for name in ("WoWAuctionAssist.lua", "WoWAuctionAssist.toc")}
        if b"## Version: 0.6.0" not in cls.old_files["WoWAuctionAssist.toc"]:
            raise RuntimeError("Historical tag does not describe the expected 0.6.0 addon")

    def setUp(self):
        repository = Path(__file__).resolve().parents[1]
        default_root = repository / "测试文件夹" / "trade-063" / "upgrade"
        task_root = Path(os.environ.get("WAA_INSTALLER_TEST_ROOT", default_root))
        installer._no_links(task_root)
        if not task_root.resolve().is_relative_to(repository / "测试文件夹"):
            raise RuntimeError("Upgrade fixture output must stay in this project's 测试文件夹")
        self.directory = task_root / "filesystem" / uuid.uuid4().hex
        self.directory.mkdir(parents=True)
        (self.directory / "OWNER.txt").write_text("test_installer_upgrade.py disposable fixture\n", encoding="utf-8")
        self.client = self.directory / "client" / "_forever_"
        self.target = self.client / "Interface" / "AddOns" / installer.ADDON_NAME
        self.target.mkdir(parents=True)
        header = bytearray(136)
        header[:2] = b"MZ"
        struct.pack_into("<I", header, 60, 128)
        header[128:134] = b"PE\0\0\x64\x86"
        (self.client / "Wow.exe").write_bytes(header)
        (self.client / ".flavor.info").write_text("Product Flavor!STRING:0\nwowf\n", encoding="utf-8")
        for name, data in self.old_files.items():
            (self.target / name).write_bytes(data)
        (self.target / "obsolete-v060.lua").write_text("-- obsolete fixture file\n", encoding="utf-8")
        account = self.client / "WTF" / "Account" / "fixture-account"
        character = account / "fixture-realm" / "fixture-character"
        character.mkdir(parents=True)
        settings = b"OtherAddon: disabled\r\nWoWAuctionAssist: enabled\r\n"
        (account / "AddOns.txt").write_bytes(settings)
        (character / "AddOns.txt").write_bytes(settings)
        self.saved = account / "SavedVariables" / "WoWAuctionAssist.lua"
        self.saved.parent.mkdir()
        self.saved.write_bytes(b'WoWAuctionAssistDB={spent=137,buyCount=9,unknown=true,transaction={actionId="77"}}\n')
        self.saved.with_suffix(".lua.bak").write_bytes(b"-- existing synthetic saved-variable backup\n")
        (self.saved.parent / "OtherAddon.lua").write_bytes(b"-- other addon settings\n")
        other = self.target.parent / "OtherAddon"
        other.mkdir()
        (other / "OtherAddon.lua").write_bytes(b"-- untouched other addon\n")
        self.wtf = self.client / "WTF"
        self.source = repository / "addon" / installer.ADDON_NAME
        self.backups = self.directory / "backups"
        version = patch.object(installer, "_executable_version", return_value=(1, 60, 1, 71139))
        processes = patch.object(installer, "_process_paths", return_value=[self.client / "Wow.exe"])
        version.start()
        self.processes = processes.start()
        self.addCleanup(version.stop)
        self.addCleanup(processes.stop)

    def install(self):
        return installer.install_addon(self.client, source_dir=self.source, backup_root=self.backups)

    def test_running_upgrade_overwrites_actual_old_files_without_touching_wtf(self):
        old = installer._tree_digest(self.target)
        saved = installer._tree_digest(self.wtf)
        with patch.object(installer, "_settings_targets", side_effect=AssertionError("Running upgrade cannot inspect WTF")):
            result = self.install()
        self.assertTrue(result.activation_deferred)
        self.assertEqual(result.enabled_files, 0)
        self.assertEqual(installer._tree_digest(self.target), installer._tree_digest(self.source))
        self.assertEqual(installer._tree_digest(result.backup_path / installer.ADDON_NAME), old)
        self.assertEqual(installer._tree_digest(self.wtf), saved)
        self.assertFalse((self.target / "obsolete-v060.lua").exists())
        self.assertIn("## Version: " + APP_VERSION, (self.target / "WoWAuctionAssist.toc").read_text(encoding="utf-8-sig"))
        self.assertEqual((self.target.parent / "OtherAddon" / "OtherAddon.lua").read_bytes(), b"-- untouched other addon\n")

    def test_closed_upgrade_preserves_already_enabled_settings_and_saved_variables(self):
        self.processes.return_value = []
        saved = installer._tree_digest(self.wtf)
        with patch.object(installer, "_atomic_write", side_effect=AssertionError("Already enabled settings must not be rewritten")):
            result = self.install()
        self.assertFalse(result.activation_deferred)
        self.assertEqual(result.enabled_files, 2)
        self.assertEqual(installer._tree_digest(self.wtf), saved)
        self.assertEqual(installer._tree_digest(self.target), installer._tree_digest(self.source))

    def test_failed_running_upgrade_restores_old_files_and_saved_state(self):
        old = installer._tree_digest(self.target)
        saved = installer._tree_digest(self.wtf)
        replace = os.replace

        def fail_promotion(source, target):
            if Path(source).name.startswith(".WoWAuctionAssist-stage-"):
                raise OSError("synthetic failed promotion")
            return replace(source, target)

        with patch.object(installer.os, "replace", side_effect=fail_promotion), patch.object(installer, "_settings_targets", side_effect=AssertionError("Running upgrade cannot inspect WTF")):
            with self.assertRaises(installer.InstallerError):
                self.install()
        self.assertEqual(installer._tree_digest(self.target), old)
        self.assertEqual(installer._tree_digest(self.wtf), saved)
        backups = list(self.backups.iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual(installer._tree_digest(backups[0] / installer.ADDON_NAME), old)

    @unittest.skipUnless(upgrade.base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
    def test_installed_files_reload_old_saved_state_without_clearing_pending_evidence(self):
        upgrade.UpgradeLuaTests.setUpClass()
        harness = upgrade.UpgradeLuaTests()
        before = upgrade.OLD_STATE + r'''
DB.transaction={sourceSession="fixture-pending",actionId="77",kind="sell",itemId=3371,
    qty=2,price=100,total=0,at=999,createdAuctionId=88,baseline={["88"]=5}}
DB.unknown=true
''' + upgrade.SERIALIZE + upgrade.SAVE_DB
        old_source = (self.target / "WoWAuctionAssist.lua").read_text(encoding="utf-8-sig")
        self.saved.write_text(harness.evaluate_and_save(old_source, "", before), encoding="utf-8")
        saved = installer._tree_digest(self.wtf)
        with patch.object(installer, "_settings_targets", side_effect=AssertionError("Running upgrade cannot inspect WTF")):
            result = self.install()
        self.assertTrue(result.activation_deferred)
        self.assertEqual(installer._tree_digest(self.wtf), saved)
        installed = core_addon_source(self.target / "WoWAuctionAssist.lua")
        after = upgrade.NEW_STATE + r'''
assert(not DB.unknown and not DB.transaction)
assert(saveValue(DB.anomalies[1].transaction)==saveValue(UpgradeExpected.transaction))
assert(DB.anomalies[1].status=="pending" and DB.anomalies[1].actionId=="77")
executeAction()
tick()
assert(not S.running and not S.op and not S.send and not DB.transaction)
assert(#DB.receipts==2 and tradeCalls==0 and clock.queries==0)
''' + upgrade.SAVE_DB
        harness.evaluate_and_save(installed, self.saved.read_text(encoding="utf-8"), after)


if __name__ == "__main__":
    unittest.main()
