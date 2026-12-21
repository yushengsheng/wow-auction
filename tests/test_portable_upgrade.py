"""Overlay only synthetic old data; never package or launch the actual application."""
import os
from pathlib import Path
import shutil
import subprocess
import time
import unittest
import uuid
import zipfile

from tools.build_release import BUNDLE_DIRECTORY, PORTABLE_LAUNCHER, validate_bundle_members, write_portable_archive


ROOT = Path(__file__).resolve().parents[1]


class PortableUpgradeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = Path(os.environ.get("WAA_UPGRADE_TEST_ROOT", ROOT / "测试文件夹" / "portable-upgrade"))
        if not base.resolve().is_relative_to((ROOT / "测试文件夹").resolve()):
            raise RuntimeError("Portable fixtures must stay in this project's 测试文件夹")
        cls.root = base / ("package-" + uuid.uuid4().hex)
        cls.root.mkdir(parents=True)
        (cls.root / "OWNER.txt").write_text("test_portable_upgrade.py synthetic fixtures\n", encoding="utf-8")

    def setUp(self):
        self.directory = self.root / self._testMethodName
        self.target = self.directory / "build" / BUNDLE_DIRECTORY
        self.target.mkdir(parents=True)
        (self.target / "WoWAuctionAssist.exe").write_bytes(b"synthetic-new-executable")
        (self.target / "启动助手.vbs").write_text(PORTABLE_LAUNCHER, encoding="ascii")
        (self.target / "_internal").mkdir()
        (self.target / "_internal" / "runtime.bin").write_bytes(b"synthetic-new-runtime")
        self.archive = self.directory / "synthetic-upgrade.zip"

    def overlay(self, destination):
        write_portable_archive(self.target, self.archive)
        with zipfile.ZipFile(self.archive) as bundle:
            validate_bundle_members(bundle.namelist())
            self.assertEqual({name.split("/")[0] for name in bundle.namelist()}, {BUNDLE_DIRECTORY})
            bundle.extractall(destination)

    def test_overlay_preserves_data_and_legacy_files_and_replaces_old_launcher(self):
        destination = self.directory / "中文 空格旧目录"
        previous = destination / BUNDLE_DIRECTORY
        personal = {
            "config.json": b'{"rules":[{"itemId":3371,"buyMax":91}],"budget":123}',
            "names.json": '{"3371":"空瓶"}'.encode("utf-8"),
            "journal.json": b'{"spent":17,"pending":null}',
            "accounting.sqlite3": b"synthetic-existing-ledger",
            "accounting.sqlite3-wal": b"synthetic-existing-ledger-wal",
            "accounting.sqlite3-shm": b"synthetic-existing-ledger-shm",
            "auction-market.sqlite3": b"synthetic-existing-history-settings-favorites",
            "auction-market.sqlite3-wal": b"synthetic-existing-market-wal",
            "auction-market.sqlite3-shm": b"synthetic-existing-market-shm",
            "Logs/2026-01-01/market.jsonl": b'{"price":123}\n',
            "Logs/2026-01-01/events.jsonl": b'{"kind":"synthetic"}\n',
            "history.jsonl": b'{"legacy":true}\n',
            "events.jsonl": b'{"legacy":"event"}\n',
            "备份/config.json": b'{"backup":true}',
            "backups/legacy.json": b'{"backup":"synthetic"}',
            "cache/probe.bin": b"synthetic-cache",
            "bridge-cache.json": b'{"synthetic":true}',
            "guardian-state.json": b'{"synthetic":"guardian"}',
            "abnormal-orders.sqlite3": b"synthetic-orders",
            "mailbox.json": b'{"synthetic":"rules"}',
            "mailbox-state.json": b'{"synthetic":"mailbox"}',
            "mailbox-profit.sqlite3": b"synthetic-mailbox-profit",
            "other/notes.txt": b"synthetic-personal-notes",
        }
        preserved = {
            **{"data/" + name: content for name, content in personal.items()},
            "config.json": b'{"synthetic":"old root configuration"}',
            "journal.json": b'{"synthetic":"old root journal"}',
            "desktop.py": b"raise RuntimeError('Old source must not run')\n",
        }
        for name, data in preserved.items():
            path = previous / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        shutil.copy2(ROOT / "启动助手.vbs", previous / "启动助手.vbs")
        (previous / "WoWAuctionAssist.exe").write_bytes(b"synthetic-old-executable")
        (previous / "_internal").mkdir()
        (previous / "_internal" / "runtime.bin").write_bytes(b"synthetic-old-runtime")
        self.overlay(destination)
        for name, data in preserved.items():
            with self.subTest(name=name):
                self.assertEqual((previous / name).read_bytes(), data)
        self.assertEqual((previous / "WoWAuctionAssist.exe").read_bytes(), b"synthetic-new-executable")
        self.assertEqual((previous / "_internal" / "runtime.bin").read_bytes(), b"synthetic-new-runtime")
        launcher = (previous / "启动助手.vbs").read_text(encoding="ascii")
        self.assertEqual(launcher, PORTABLE_LAUNCHER)
        self.assertIn('executablePath = fso.BuildPath(folder, "WoWAuctionAssist.exe")', launcher)
        self.assertIn('appShell.Run """" & executablePath & """"', launcher)
        self.assertNotIn("desktop.py", launcher)
        self.assertNotIn("python", launcher.lower())

    def test_contamination_is_rejected_before_any_zip_is_written(self):
        (self.target / "auction-market.sqlite3-wal").write_bytes(b"synthetic-private-data")
        with self.assertRaisesRegex(ValueError, "personal data"):
            write_portable_archive(self.target, self.archive)
        self.assertFalse(self.archive.exists())

    def test_data_tree_is_excluded_regardless_of_filename_or_case(self):
        (self.target / "DaTa").mkdir()
        (self.target / "DaTa" / "notes.txt").write_bytes(b"synthetic-private-data")
        with self.assertRaisesRegex(ValueError, "personal data"):
            write_portable_archive(self.target, self.archive)
        self.assertFalse(self.archive.exists())

    @unittest.skipUnless(os.name == "nt" and shutil.which("cscript.exe"), "Windows Script Host is required")
    def test_portable_vbs_ignores_old_source_from_a_different_working_directory(self):
        # The inert Windows utility exits immediately; no application or game is started.
        shutil.copy2(Path(os.environ["SystemRoot"]) / "System32" / "where.exe",
                     self.target / "WoWAuctionAssist.exe")
        (self.target / "desktop.py").write_text(
            "from pathlib import Path\nPath(__file__).with_name('old-source-started').write_text('wrong')\n",
            encoding="utf-8")
        environment = dict(os.environ, TEMP=str(self.directory), TMP=str(self.directory))
        completed = subprocess.run([shutil.which("cscript.exe"), "//nologo", str(self.target / "启动助手.vbs")],
                                   cwd=self.directory, env=environment, capture_output=True, timeout=10,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        executable = self.target / "WoWAuctionAssist.exe"
        deadline = time.monotonic() + 5
        while True:
            try:
                with executable.open("ab"):
                    break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.05)
        self.assertFalse((self.target / "old-source-started").exists())


if __name__ == "__main__":
    unittest.main()
