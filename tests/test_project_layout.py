"""Keep source data paths and the explicitly invoked build interface stable."""
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import build_release
from wow_auction import addon_installer, desktop


ROOT = Path(__file__).resolve().parents[1]


class ProjectLayoutTests(unittest.TestCase):
    def test_all_loaded_addon_sources_are_in_the_repository_allowlist(self):
        addon = addon_installer.ADDON_NAME
        toc = ROOT / "addon" / addon / (addon + ".toc")
        allowed = set((ROOT / ".gitignore").read_text(encoding="utf-8").splitlines())
        for name in addon_installer.addon_load_files(toc.read_text(encoding="utf-8-sig")):
            self.assertIn(f"!/addon/{addon}/{name}", allowed)
            self.assertTrue((toc.parent / name).is_file())

    def test_source_startup_still_uses_config_beside_root_launcher(self):
        with patch.object(desktop, "ControllerLock"), \
                patch.object(desktop, "load_config", side_effect=desktop.ValidationError("fixture stop")) as load, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(desktop.main(["--journal-state"]), 1)
        load.assert_called_once_with(ROOT / "config.json")
        self.assertEqual(desktop.RESOURCE_ROOT / "addon", ROOT / "addon")

    def test_build_command_targets_source_package_without_running_packager(self):
        base = Path(os.environ.get("WAA_UPGRADE_TEST_ROOT", ROOT / "测试文件夹" / "layout"))
        base.mkdir(parents=True, exist_ok=True)

        class BuildIntercepted(Exception):
            pass

        with tempfile.TemporaryDirectory(prefix="layout-", dir=base) as folder:
            argv = ["build_release", "--local", "--work", str(Path(folder) / "build")]
            with patch.object(sys, "argv", argv), \
                    patch.object(build_release.subprocess, "run", side_effect=BuildIntercepted) as run:
                with self.assertRaises(BuildIntercepted):
                    build_release.main()
            command = run.call_args.args[0]
            self.assertEqual(command[-1], str(ROOT / "main.py"))
            self.assertEqual(command[command.index("--paths") + 1], str(ROOT / "src"))
            self.assertIn("wow_auction.ui.installer_ui", command)
            self.assertIn("wow_auction.package_check", command)
            self.assertEqual(run.call_args.kwargs["cwd"], ROOT)
            target = Path(folder) / "document-fixture"
            target.mkdir()
            build_release.copy_bundle_documents(target)
            readme = (target / "README.md").read_text(encoding="utf-8")
            self.assertIn("(使用说明.md)", readme)
            self.assertNotIn("(docs/使用说明.md)", readme)
            self.assertTrue((target / "使用说明.md").is_file())
            self.assertTrue((target / "docs" / "开发说明.md").is_file())


if __name__ == "__main__":
    unittest.main()
