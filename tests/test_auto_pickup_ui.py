"""Auction auto-pickup settings and status with the isolated Tk driver."""
import unittest
from unittest.mock import Mock, patch

from tests import test_serial_trade_ui as fixture
from wow_auction.config import Config, MAX_PICKUP_QUANTITY, ValidationError
from wow_auction.ui import app_ui


class AutoPickupConfigTests(unittest.TestCase):
    def test_legacy_defaults_and_shared_quantity_round_trip(self):
        legacy = Config.parse({"budget": 42})
        self.assertFalse(legacy.auto_pickup)
        self.assertEqual(legacy.pickup_quantity, 20)
        for quantity in (1, MAX_PICKUP_QUANTITY):
            config = Config.parse({**legacy.to_dict(), "auto_pickup": True, "pickup_quantity": str(quantity)})
            self.assertTrue(config.auto_pickup)
            self.assertEqual(config.pickup_quantity, quantity)
            self.assertEqual(Config.parse(config.to_dict()), config)
            self.assertTrue(all("pickup_quantity" not in rule for rule in config.to_dict()["rules"]))

    def test_invalid_toggle_or_quantity_cannot_be_saved_even_when_disabled(self):
        for key, values in (("auto_pickup", (0, 1, "true", None)),
                            ("pickup_quantity", (True, None, 0, -1, 1.5, "1.5", MAX_PICKUP_QUANTITY + 1))):
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValidationError):
                    Config.parse({key: value})


class AutoPickupUiTests(unittest.TestCase):
    def setUp(self):
        case = fixture.IsolatedTkSerialTests()
        with patch.object(app_ui.App, "_load_names"):
            case.setUp()
        self.addCleanup(case.tearDown)
        self.app, self.driver, self.root = case.app, case.driver, case.root

    def test_settings_save_independently_and_respect_edit_lock(self):
        app = self.app
        actions = app.guardian_settings_button.master.pack_slaves()
        self.assertEqual(actions[:3], [app.auto_pickup_check, app.auto_pickup_button, app.guardian_settings_button])
        self.assertEqual(app.auto_pickup_button.cget("text"), "自动取件")
        budget = app.config.budget
        app.budget.get = Mock(return_value=999)
        app.auto_pickup_button.invoke()
        dialog = next(w for w in self.root.winfo_children() if isinstance(w, app_ui.tk.Toplevel))
        body = dialog.winfo_children()[0]
        field = body.winfo_children()[0].children["pickup_quantity"]
        save = next(w for w in body.winfo_children() if isinstance(w, app_ui.ttk.Button) and w.cget("text") == "保存设置")
        self.assertEqual(field.get(), "20")
        field.delete(0, "end")
        field.insert(0, "0")
        with patch.object(app_ui.messagebox, "showerror") as error:
            save.invoke()
        error.assert_called_once()
        app.core.save_config.assert_not_called()
        field.delete(0, "end")
        field.insert(0, "37")
        save.invoke()
        self.assertFalse(dialog.winfo_exists())
        self.assertFalse(app.config.auto_pickup)
        app.auto_pickup_check.invoke()
        self.assertTrue(app.config.auto_pickup)
        self.assertEqual((app.config.budget, app.config.pickup_quantity), (budget, 37))
        app.core.save_config.assert_called_with(app.config_path, app.config)
        self.driver.update_config.assert_called_with(app.config)
        app.budget.get.assert_not_called()
        self.driver.active = self.driver.editing_locked = True
        app._update_controls()
        for control in (app.auto_pickup_button, app.auto_pickup_check):
            self.assertTrue(control.instate(("disabled",)))
        self.driver.active = self.driver.editing_locked = False
        self.driver.paused = self.driver.pause_confirmed = True
        app._update_controls()
        app.auto_pickup_check.invoke()
        self.assertFalse(app.config.auto_pickup)
        self.assertEqual(app.config.pickup_quantity, 37)
        app.core.save_config.side_effect = OSError("保存失败")
        with patch.object(app_ui.messagebox, "showerror") as error:
            app.auto_pickup_check.invoke()
        error.assert_called_once()
        self.assertFalse(app.auto_pickup.get())

    def test_status_overrides_idle_snapshots_until_finish_pause_or_stop(self):
        app = self.app
        self.driver.active = self.driver.editing_locked = True
        app._record_log_error = Mock()
        notice = {"generation": self.driver.generation, "itemId": 3371, "message": "取件中 · 3371"}
        app.notices.put(("auto_pickup", notice))
        for stage in ("interval", "idle"):
            app.notices.put(("snapshot", {"items": [], "ah": False, "running": True,
                                          "execution": {"stage": stage, "itemId": 3372}}))
            app.notices.put(("status", "等待拍卖行"))
            app._process_updates()
            self.assertEqual(self.root.getvar(app.status_label.cget("textvariable")), notice["message"])
            self.assertEqual(str(app.status_label.cget("foreground")), app_ui.RUNNING)
            self.assertEqual(app.table.set("0", "state"), "取件中")
            self.assertEqual(app.table.item("0", "tags"), ("operating",))
            self.assertEqual(app.table.set("1", "state"), "等待中")
        app.notices.put(("auto_pickup", {**notice, "message": ""}))
        app._process_updates()
        self.assertEqual(self.root.getvar(app.status_label.cget("textvariable")), "等待拍卖行")
        self.assertEqual(app.table.set("0", "state"), "等待中")
        for state in ("pause", "stop"):
            self.driver.paused = False
            self.driver.stop.clear()
            app.notices.put(("auto_pickup", {**notice, "generation": self.driver.generation}))
            app._process_updates()
            self.driver.generation += 1
            if state == "pause":
                self.driver.paused = self.driver.pause_confirmed = True
            else:
                self.driver.stop.set()
            app.notices.put(("auto_pickup", notice))
            app._process_updates()
            self.assertEqual(app.table.set("0", "state"), "暂停中" if state == "pause" else "已结束")
            self.assertEqual(str(app.status_label.cget("textvariable")), str(app.status))
        app._record_log_error.assert_not_called()
