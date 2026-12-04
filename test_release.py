"""Release-specific safety contracts; no real game or account access."""
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import json
import desktop
import app_ui


class ReleaseTests(TestCase):
    def test_huge_telemetry_number_is_validation_failure(self):
        from test_desktop import snapshot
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
        with patch("installer_ui.InstallerDialog") as dialog:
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
        toc = (desktop.RESOURCE_ROOT / "addon/WoWAuctionAssist/WoWAuctionAssist.toc").read_text(encoding="utf-8")
        self.assertIn("## Version: " + desktop.APP_VERSION, toc)
        self.assertIn('local UI_VERSION = "' + desktop.APP_VERSION + '"',
                      (desktop.RESOURCE_ROOT / "addon/WoWAuctionAssist/WoWAuctionAssist.lua").read_text(encoding="utf-8"))
