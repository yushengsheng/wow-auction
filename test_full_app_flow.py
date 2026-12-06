"""Continuous UI/worker/storage lifecycle; only the game and OS hook are fake.

No WindowsBridge, real keyboard hook, client files, or real trades are permitted.
All persistent files belong to the isolated WAA_UI_TEST_ROOT fixture.
"""
import ctypes
import gc
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

import app_ui
import desktop
import test_desktop as fixtures
from auction_market import AuctionMarketStore
from test_desktop import snapshot
from test_market_history import market
from winbridge import KBDLLHOOKSTRUCT, VK_F12


class ReadOnlyGameFixture:
    """Synthetic protocol peer, not a replacement for the real Lua tests."""
    def __init__(self, game_exe, stop, emergency):
        self.game_exe = os.path.normcase(game_exe)
        self.closed = False
        self.commands = []
        self.jumps = 0
        self.seq = 0
        self.scan = 0
        self.ids = []
        self.lock = threading.RLock()
        self.state = snapshot(items=[], runId="", runActive=False, runStartRequest="", ownedComplete=True)
        self.state["telemetry"]["buyStagesVersion"] = 1

    def wait_ready(self, _):
        self.assert_ready()

    def assert_ready(self):
        if self.closed:
            raise AssertionError("fixture transport was already closed")

    def read_snapshot(self):
        with self.lock:
            self.assert_ready()
            self.seq += 1
            self.state["seq"] = self.seq
            self.state["telemetry"]["frameSeq"] = self.seq
            return json.dumps(self.state)

    def stop_snapshot(self):
        return self.read_snapshot()

    def send_stop(self, command):
        self.send_command(command)

    def send_command(self, command):
        with self.lock:
            self.assert_ready()
            parts = command.split("|")
            _, request, operation = parts[:3]
            if operation not in {"CONFIG", "SCAN", "START", "RESUME", "PAUSE", "HOLD", "HOLDALL", "STOP"}:
                raise AssertionError("A non-trading UI fixture must never prepare transactions")
            self.commands.append(operation)
            self.state["ack"] = request
            if operation == "CONFIG":
                self.ids = [int(rule.split(",")[0]) for rule in parts[5].split(";") if rule]
                self.state["configAck"] = request
                self.state["configRevision"] += 1
            if operation in {"SCAN", "START"}:
                self.scan += 1
                now = int(time.time())
                previous = {item["id"]: item for item in self.state["items"]}
                self.state["items"] = [market(now, self.scan, id=item_id, name=f"测试物品 {item_id}",
                    available=51, owned=0, bag=1, bought=previous.get(item_id, {}).get("bought", 0), sold=0,
                    runBought=0 if operation == "START" else previous.get(item_id, {}).get("runBought", 0))
                    for item_id in self.ids]
                self.state["scan"] = now
            if operation == "START":
                self.state.update(running=True, runActive=True, runPaused=False, automationStopped=False, runId="run-" + request,
                                  runStartRequest=request, runSpent=0, runBuyCount=0)
            elif operation == "RESUME":
                if parts[3] != self.state["runId"]:
                    raise AssertionError("RESUME must retain the exact existing run")
                self.state.update(running=True, runPaused=False, automationStopped=False)
            elif operation == "HOLD":
                if parts[3] != self.state["runId"]:
                    raise AssertionError("HOLD must target the exact existing run")
                self.state.update(running=False, runPaused=True)
            elif operation == "HOLDALL":
                self.state.update(running=False, runPaused=bool(self.state["runActive"]), automationStopped=True)
            elif operation == "STOP":
                self.state.update(running=False, runActive=False, runPaused=False, automationStopped=True)
            elif operation == "PAUSE":
                self.state["running"] = False

    def action(self):
        raise AssertionError("Trading is forbidden in full UI lifecycle tests")

    def publish_synthetic_receipt(self):
        with self.lock:
            self.state["receipts"] = [{"sourceSession": self.state["session"], "actionId": "1",
                "kind": "buy", "status": "confirmed", "itemId": 3371, "qty": 2, "total": 40,
                "price": 20, "auctionId": 0, "at": int(time.time())}]
            self.state.update(spent=40, buyCount=2, runSpent=40, runBuyCount=2)
            self.state["items"][0].update(bought=2, runBought=2)

    def jump(self):
        self.jumps += 1

    def delay(self, seconds):
        time.sleep(min(seconds, 0.01))

    def close(self):
        self.closed = True


@unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "set WAA_UI_TEST_ROOT for isolated Tk flow checks")
class FullAppFlowTests(unittest.TestCase):
    def setUp(self):
        repository = Path(__file__).resolve().parent
        root = Path(os.environ["WAA_UI_TEST_ROOT"]).resolve()
        if not root.is_relative_to(repository / "测试文件夹"):
            raise RuntimeError("UI lifecycle fixtures must stay under this project's 测试文件夹")
        from addon_installer import _no_links
        _no_links(root)
        self.directory = root / ("full-flow-" + uuid.uuid4().hex)
        self.directory.mkdir(parents=True)
        (self.directory / "OWNER.txt").write_text("test_full_app_flow.py disposable fixture\n", encoding="utf-8")
        # This fixture exercises explicit trading lifecycle commands; automatic
        # market connections have their own isolated service and UI coverage.
        AuctionMarketStore(self.directory / "auction-market.sqlite3").set_settings(False, 30)
        self.config_path = self.directory / "config.json"
        self.callbacks, self.bridges, self.listeners = [], [], []
        self.apps = []
        self.core = SimpleNamespace(**{name: getattr(desktop, name) for name in (
            "Rule", "Config", "AUCTION_DURATIONS", "MAX_BUY_STAGES", "ValidationError", "BridgeError", "integer", "money_to_copper", "copper_text", "save_config", "Driver")})
        self.core.ROOT, self.core.RESOURCE_ROOT = self.directory, desktop.RESOURCE_ROOT
        self.errors = Mock()

        def listener(stop):
            value = fixtures.F12ListenerTests().listener()
            value.stop = stop
            value.close = Mock()
            self.listeners.append(value)
            return value

        def bridge(*args):
            value = ReadOnlyGameFixture(*args)
            self.bridges.append(value)
            return value

        for patcher in (patch.object(desktop, "F12Listener", side_effect=listener),
                        patch.object(desktop, "WindowsBridge", side_effect=bridge),
                        patch.object(desktop, "find_game_exe", return_value=str(self.directory / "_forever_" / "Wow.exe")),
                        patch.object(app_ui.messagebox, "showerror", self.errors),
                        patch.object(app_ui.messagebox, "askyesno", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.finish_apps)

    def open_app(self):
        root = app_ui.tk.Tk()
        root.withdraw()
        root.attributes("-alpha", 0)
        root.report_callback_exception = lambda exc, value, tb: self.callbacks.append(str(value))
        app = app_ui.App(root, desktop.load_config(self.config_path), self.config_path, self.core)
        self.apps.append(app)
        root.update()
        return app

    def wait(self, app, predicate, timeout=4):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            app.root.update()
            if predicate():
                self.assertEqual(self.callbacks, [])
                self.errors.assert_not_called()
                return
            time.sleep(0.01)
        self.fail(f"UI flow did not finish: {app.status.get()} / {app.driver.failure_message}")

    def close_app(self, app):
        self.wait(app, lambda: not app._read_busy and not app._read_pending)
        app.close()
        app.driver.thread.join(timeout=3)
        self.assertFalse(app.driver.thread.is_alive())
        self.join_readers(app)
        # Both UI instances share Tcl's event queue; the production process exits
        # after destroy, whereas this fixture deliberately opens another window.
        for pending in app.root.tk.splitlist(app.root.tk.call("after", "info")):
            app.root.after_cancel(pending)
        app._finish_close()
        self.assertTrue(app.driver.shutdown.is_set())
        self.assertTrue(app.driver.stop.is_set())
        app.driver.emergency.close.assert_called_once_with()
        with self.assertRaises(sqlite3.ProgrammingError):
            app.driver.accounting._db.execute("SELECT 1")
        if app.driver.bridge:
            self.assertTrue(app.driver.bridge.closed)
        self.apps.remove(app)

    def join_readers(self, app):
        readers = [getattr(app, "_read_thread", None)]
        if app.auction_market_page is not None:
            readers.append(app.auction_market_page._reader.thread)
        for reader in readers:
            if reader is not None:
                reader.join(timeout=3)
                self.assertFalse(reader.is_alive())

    def finish_apps(self):
        for app in self.apps:
            app.close()
            app.driver.thread.join(timeout=3)
            self.assertFalse(app.driver.thread.is_alive())
            self.join_readers(app)
            try:
                for pending in app.root.tk.splitlist(app.root.tk.call("after", "info")):
                    app.root.after_cancel(pending)
                app.root.destroy()
            except app_ui.tk.TclError:
                pass
        self.apps.clear()
        # Release destroyed Tk variables on their owning thread before the next
        # lifecycle fixture starts allocating objects in background workers.
        app = None
        gc.collect()

    def widgets(self, parent):
        yield parent
        for child in parent.winfo_children():
            yield from self.widgets(child)

    def edit(self, app, *, add=False, item_id=None, buy_cap=None, buy_stages=None):
        app.edit_rule(add)
        dialog = next(child for child in app.root.winfo_children() if isinstance(child, app_ui.tk.Toplevel))
        dialog.withdraw()
        all_widgets = list(self.widgets(dialog))
        if item_id is not None:
            label = next(widget for widget in all_widgets if isinstance(widget, app_ui.ttk.Label)
                         and widget.cget("text") == "物品 ID")
            entries = [widget for widget in label.master.winfo_children() if isinstance(widget, app_ui.ttk.Entry)]
            self.assertEqual(len(entries), 1, "The item ID label must identify exactly one input")
            entry = entries[0]
            entry.delete(0, "end")
            entry.insert(0, str(item_id))
        if buy_cap is not None:
            label = next(widget for widget in all_widgets if isinstance(widget, app_ui.ttk.Label)
                         and widget.cget("text") == "本阶段买入上限")
            row = int(label.grid_info()["row"])
            control = next(widget for widget in label.master.winfo_children()
                           if isinstance(widget, app_ui.ttk.Entry) and int(widget.grid_info().get("row", -1)) == row)
            control.delete(0, "end")
            control.insert(0, str(buy_cap))
        if buy_stages is not None:
            editor = next(widget for widget in all_widgets if isinstance(widget, app_ui.BuyStagesInput))
            first = buy_stages[0]
            gold, rest = divmod(first.buyMax, 10000)
            silver, copper = divmod(rest, 100)
            for var, value in zip(editor.rows[0]["buyMax"].values, (gold, silver, copper)):
                var.set(str(value))
            editor.rows[0]["buyCap"].set(str(first.buyCap))
            editor.rows[0]["buyBatch"].set(str(first.buyBatch))
            for row in list(editor.rows[1:]):
                editor.remove_stage(row)
            for stage in buy_stages[1:]:
                editor.add_stage(stage)
        for widget in all_widgets:
            if isinstance(widget, app_ui.ttk.Checkbutton) and widget.cget("text") in {"允许买入", "允许卖出"}:
                dialog.setvar(widget.cget("variable"), False)
        next(widget for widget in all_widgets if isinstance(widget, app_ui.ttk.Button)
             and widget.cget("text") == "保存规则").invoke()
        self.assertFalse(dialog.winfo_exists())
        self.wait(app, lambda: app._config_request is None)

    def test_pending_start_can_pause_before_connection_and_resume_original_intent_once(self):
        app = self.open_app()
        self.edit(app, add=True, item_id=3371)
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        ensure_bridge = app.driver._ensure_bridge

        def delayed_connection(config):
            if not entered.is_set():
                entered.set()
                if not release.wait(2):
                    raise AssertionError("Synthetic connection delay was not released")
            return ensure_bridge(config)

        with patch.object(app.driver, "_ensure_bridge", side_effect=delayed_connection):
            app.start_button.invoke()
            self.wait(app, entered.is_set)
            request = app._operation_request
            self.assertIsNotNone(request)
            self.assertEqual(request[1], "START")
            self.assertFalse(app.start_button.instate(("disabled",)))
            self.assertIn("点击暂停", app.start_button.cget("text"))
            app.start_button.invoke()
            self.assertTrue(app.driver.paused)
            self.assertFalse(app.driver.active)
            self.assertFalse(app.driver.pause_confirmed)
            self.assertIsNone(app._operation_request)
            self.assertEqual(app.driver._retained_run["startRequest"], request[0])
            release.set()
            self.wait(app, lambda: app.driver.pause_confirmed and app.start_button.cget("text") == "暂停中")
            self.assertFalse(app.driver.active)
            self.assertFalse(app.driver._run_id)
            self.assertEqual(self.bridges[-1].commands.count("START"), 0)
            self.assertIn("HOLDALL", self.bridges[-1].commands)
            # The completed, cancelled START reply must not resurrect the old request.
            app._request_result({"request": request[0], "operation": "START", "ok": True})
            self.assertIsNone(app._operation_request)
            self.assertTrue(app.driver.pause_confirmed)
            self.assertEqual(app.start_button.cget("text"), "暂停中")
            app.start_button.invoke()
            self.wait(app, lambda: app._operation_request is None and app.driver.active
                      and bool(app.driver._run_id) and app.start_button.cget("text") == "运行中")
            self.assertEqual(self.bridges[-1].commands.count("START"), 1)
            self.assertEqual(self.bridges[-1].commands.count("RESUME"), 0)
            self.assertFalse(app.driver.paused)
        self.close_app(app)

    def test_stages_save_hot_update_new_round_and_reopen(self):
        app = self.open_app()
        stages = (desktop.BuyStage(200, 2, 2), desktop.BuyStage(150, 100, 100),
                  desktop.BuyStage(100, 50, 100), desktop.BuyStage(80, 50, 100))
        self.edit(app, add=True, item_id=3371, buy_stages=stages)
        self.assertEqual(desktop.load_config(self.config_path).rules[0].buy_stages, stages)
        app.start_button.invoke()
        self.wait(app, lambda: app._operation_request is None and bool(app.driver._run_id))
        run_id = app.driver._run_id
        self.bridges[-1].publish_synthetic_receipt()
        app.driver.next_poll = 0
        self.wait(app, lambda: "阶段 2/4" in app.table.set("0", "buyCap"))
        self.assertEqual(app.table.set("0", "buyMax"), desktop.copper_text(150))

        app.start_button.invoke()
        self.wait(app, lambda: app.driver.pause_confirmed and str(app.start_button.cget("text")) == "暂停中"
                  and app.table.set("0", "state") == "暂停中")
        self.assertEqual(app.driver._run_id, run_id)
        self.assertEqual(self.bridges[-1].state["runSpent"], 40)
        self.assertIn("阶段 2/4 · 0/100", app.table.set("0", "buyCap"))
        self.assertEqual(app.table.set("0", "state"), "暂停中")
        self.assertNotIn("running", app.table.item("0", "tags"))
        self.assertEqual(str(app.scan_button.cget("state")), "disabled")
        app.start_button.invoke()
        self.wait(app, lambda: app._operation_request is None and app.driver.active
                  and str(app.start_button.cget("text")) == "运行中")
        self.assertEqual(app.driver._run_id, run_id)
        self.assertEqual(self.bridges[-1].state["runSpent"], 40)
        self.assertIn("阶段 2/4 · 0/100", app.table.set("0", "buyCap"))
        self.assertEqual(self.bridges[-1].commands.count("START"), 1)
        self.assertEqual(self.bridges[-1].commands.count("RESUME"), 1)

        app.table.selection_set("0")
        self.edit(app, buy_cap=4)
        self.assertEqual(app.driver._run_id, run_id)
        self.assertIn("阶段 1/4 · 2/4", app.table.set("0", "buyCap"))
        self.edit(app, buy_cap=2)
        self.assertEqual(app.driver._run_id, run_id)
        self.assertIn("阶段 2/4 · 0/100", app.table.set("0", "buyCap"))

        app.pause()
        self.wait(app, lambda: not app.driver.active and app.driver._game_stop["confirmed"])
        app.start_button.invoke()
        self.wait(app, lambda: app._operation_request is None and app.driver._run_id != run_id)
        self.wait(app, lambda: "阶段 1/4 · 0/2" in app.table.set("0", "buyCap"))
        self.close_app(app)
        reopened = self.open_app()
        self.assertEqual(reopened.rules[0].buy_stages, stages)
        self.assertFalse(reopened.driver.active)
        self.assertEqual(reopened.driver.ledger.state["spent"], 40)
        self.close_app(reopened)

    def test_empty_install_rule_edits_queries_stop_persistence_and_reopen(self):
        app = self.open_app()
        self.assertEqual(app.rules, [])
        self.assertEqual(app.config.budget, 0)
        self.assertFalse(self.config_path.exists())
        self.assertFalse(self.bridges)
        self.assertFalse(app.driver.active)
        self.edit(app, add=True, item_id=3371)
        self.edit(app, add=True, item_id=3372)
        app.table.selection_set("0")
        self.edit(app, buy_cap=7)
        app.table.selection_set("1")
        app.delete_rule()
        self.wait(app, lambda: app._config_request is None)
        self.assertEqual([rule.itemId for rule in app.rules], [3371])
        self.assertEqual(app.rules[0].buyCap, 7)
        self.assertEqual(desktop.load_config(self.config_path), app.config)
        self.assertEqual(app.driver.desired_config, app.config)
        self.assertFalse(self.bridges, "Saving rules while stopped must not contact a game")

        app.scan_button.invoke()
        self.wait(app, lambda: app._operation_request is None and bool(app.market.get_children()))
        self.assertFalse(app.driver.active)
        self.assertEqual(app.driver.config, app.config)
        self.assertEqual(self.bridges[-1].commands, ["CONFIG", "SCAN"])
        app.tabs.select(app.history_panel)
        self.wait(app, lambda: bool(app._history_points) and not app._read_busy)
        self.assertTrue(app._history_candles)
        app.tabs.select(app.accounting_panel)
        app.load_accounting()
        self.wait(app, lambda: "已确认买入" in app.accounting_summary.get())
        self.assertFalse(app.accounting_table.get_children())

        app.start_button.invoke()
        self.wait(app, lambda: app._operation_request is None and bool(app.driver._run_id))
        run_id = app.driver._run_id
        self.bridges[-1].publish_synthetic_receipt()
        app.driver.next_poll = 0
        self.wait(app, lambda: app.driver.ledger.state["spent"] == 40)
        app.tabs.select(app.log_panel)
        self.wait(app, lambda: "×2" in app.log.get("1.0", "end"))
        self.assertIn("40铜", app.log.get("1.0", "end"))
        app.tabs.select(app.accounting_panel)
        app.load_accounting()
        self.wait(app, lambda: len(app.accounting_table.get_children()) == 1)
        self.assertIn("已确认买入 2 个", app.accounting_summary.get())
        app.interval.set("160")
        app.interval_max.set("200")
        app.save_settings()
        self.wait(app, lambda: app.driver.applied_revision == app.driver.desired_revision and app._config_request is None)
        self.assertEqual(app.driver._run_id, run_id)
        self.assertEqual(app.driver.config.interval, 160)
        app.driver.next_jump = time.monotonic() - 1
        app.driver.next_poll = 0
        self.wait(app, lambda: self.bridges[-1].jumps == 1)
        app.pause()
        self.wait(app, lambda: not app.driver.active and app.driver._game_stop["confirmed"])
        self.assertTrue(app.driver.stop.is_set())
        self.assertEqual(self.bridges[-1].commands[-1], "STOP")

        app.start_button.invoke()
        self.wait(app, lambda: app._operation_request is None and bool(app.driver._run_id))
        self.assertNotEqual(app.driver._run_id, run_id)
        key = KBDLLHOOKSTRUCT(vkCode=VK_F12)
        app.driver.emergency._callback(0, 0x0100, ctypes.addressof(key))
        self.wait(app, lambda: app.driver.interrupted.is_set() and not app.driver.active)
        self.assertTrue(app.driver.stop.is_set())
        app.tabs.select(app.log_panel)
        self.wait(app, lambda: not app._read_busy and not app._read_pending)
        final_config = desktop.load_config(self.config_path)
        self.close_app(app)

        reopened = self.open_app()
        self.assertEqual(reopened.config, final_config)
        self.assertEqual(reopened.rules[0].buyCap, 7)
        self.assertEqual(reopened.driver.ledger.state["spent"], 40)
        self.assertFalse(reopened.driver.active)
        self.assertIsNone(reopened.driver.bridge)
        self.assertIn(3371, reopened.item_names)
        reopened.tabs.select(reopened.history_panel)
        self.wait(reopened, lambda: bool(reopened._history_points) and not reopened._read_busy)
        reopened.tabs.select(reopened.accounting_panel)
        reopened.load_accounting()
        self.wait(reopened, lambda: "已确认买入 2 个" in reopened.accounting_summary.get())
        self.assertEqual(len(reopened.accounting_table.get_children()), 1)
        self.close_app(reopened)
        self.assertEqual(self.callbacks, [])
        self.errors.assert_not_called()
