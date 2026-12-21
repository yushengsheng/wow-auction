"""Actual stock and execution colours remain independent of retained prices."""
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import Mock

from wow_auction import desktop
from wow_auction.ui import app_ui, status_style
from tests.test_ui_rendering import make_app, observation


class AnnotationDisplayTests(unittest.TestCase):
    def test_readiness_wait_is_purple_and_cannot_override_pause_or_drain(self):
        app = object.__new__(app_ui.App)
        app.driver = SimpleNamespace(active=True, paused=False, pause_confirmed=False,
                                     draining=False, stop=threading.Event())
        app._pending_operation = Mock(return_value=None)
        app._editing_locked = Mock(return_value=True)
        app.status_label = Mock()
        app.status, app._activity = Mock(), Mock()
        app._activity_display = ("", status_style.WAITING)
        app._pickup = app.mailbox_page = app._vial_dialog = None
        app.item_names = {3371: "空瓶"}
        app._latest_snapshot = {"phase": "waiting_api", "execution": {"itemId": 3371, "stage": "wait_api"}}
        self.assertEqual(app._rule_state(desktop.Rule(3371)), "等待接口就绪")
        app._update_controls()
        app._activity.set.assert_called_with("空瓶 · 等待接口就绪")
        app.status_label.configure.assert_called_with(textvariable=app._activity, foreground=status_style.WAITING)
        for state in ("paused", "draining"):
            setattr(app.driver, state, True)
            app._update_controls()
            line = app.status if state == "paused" else app._activity
            app.status_label.configure.assert_called_with(textvariable=line, foreground=status_style.PAUSED)
            setattr(app.driver, state, False)

    def test_one_shot_scan_keeps_current_rule_active_and_reports_throttle_wait(self):
        app = object.__new__(app_ui.App)
        app.driver = SimpleNamespace(active=False, paused=False, pause_confirmed=False, draining=False, stop=threading.Event())
        app._operation_request = ('scan', 'SCAN')
        app._latest_snapshot = {'phase': 'throttled', 'execution': {'itemId': 3371, 'stage': 'throttled', 'throttleRemaining': 42}}
        self.assertEqual(app._rule_state(desktop.Rule(3371)), '限流休息中')
        self.assertEqual(app._rule_state(desktop.Rule(3372)), '等待中')
        self.assertEqual(app._rule_tags(desktop.Rule(3371), '限流休息中'), ('running',))

    def test_manual_stock_changes_replace_counts_while_quote_is_updating(self):
        app = make_app()
        app._snapshot({"items": [{**observation(), "complete": True}]})
        app._snapshot({"items": [{**observation(), "complete": False, "price": 0, "bag": 17, "owned": 8}]})
        values = app.market.insert.call_args.kwargs["values"]
        self.assertEqual(values[3], desktop.copper_text(120))
        self.assertEqual(values[8:10], (8, 17))
        self.assertEqual(values[-1], "更新中")

    def test_complete_native_inventory_updates_even_items_outside_live_rule_window(self):
        app = make_app()
        app._market_scope = ("character", "market")
        app._market_cache = {3371: observation(), 3372: observation(3372)}
        app._inventory_snapshot = {"identity": "character", "marketKey": "market", "bagAt": 20,
            "auctionKnown": True, "auctionCached": False, "items": [{"itemId": 3371, "bag": 19, "auction": 4}]}
        app._overlay_actual_inventory()
        self.assertEqual((app._market_cache[3371]["bag"], app._market_cache[3371]["owned"]), (19, 4))
        self.assertEqual((app._market_cache[3372]["bag"], app._market_cache[3372]["owned"]), (0, 0))
        self.assertEqual(app._market_cache[3371]["price"], 120)

    def test_unknown_or_other_character_stock_does_not_zero_last_known_counts(self):
        app = make_app()
        app._market_scope = ("character", "market")
        app._market_cache = {3371: observation()}
        for changes in ({"readError": True}, {"identity": "other"}, {"bagAt": 0, "auctionKnown": False}):
            app._inventory_snapshot = {"identity": "character", "marketKey": "market", "bagAt": 20,
                "auctionKnown": True, "items": [], **changes}
            app._overlay_actual_inventory()
            self.assertEqual((app._market_cache[3371]["bag"], app._market_cache[3371]["owned"]), (5, 3))

    def test_cached_auction_inventory_does_not_replace_live_market_owned_count(self):
        app = make_app()
        app._market_scope = ("character", "market")
        app._market_cache = {3371: observation()}
        app._inventory_snapshot = {"identity": "character", "marketKey": "market", "bagAt": 20,
            "auctionKnown": True, "auctionCached": True, "items": [{"itemId": 3371, "bag": 19, "auction": 4}]}
        app._overlay_actual_inventory()
        self.assertEqual((app._market_cache[3371]["bag"], app._market_cache[3371]["owned"]), (19, 3))

    def test_draining_current_item_uses_pause_colour_instead_of_running_colour(self):
        app = object.__new__(app_ui.App)
        app.driver = SimpleNamespace(draining=True)
        self.assertEqual(app._rule_tags(desktop.Rule(3371), "数据确认中"), ("paused",))
        self.assertEqual(status_style.state_colour("waiting"), status_style.WAITING)
        self.assertEqual(status_style.state_colour("confirming"), status_style.RUNNING)
        self.assertEqual(status_style.state_colour("draining"), status_style.PAUSED)
        self.assertEqual(status_style.state_colour("failed"), status_style.ERROR)

    def test_new_processing_attempt_clears_prior_rule_error_without_blocking_it(self):
        app = object.__new__(app_ui.App)
        app._record_log_error = Mock()
        app._snapshot_log_errors({"session": "s", "execution": {"itemId": 3371}, "error": "故障"})
        self.assertIn(3371, app._rule_errors)
        app._snapshot_log_errors({"execution": {"itemId": 3371, "stage": "search"}})
        self.assertNotIn(3371, app._rule_errors)

    def test_retained_error_events_cannot_repaint_the_next_attempt_red(self):
        app = object.__new__(app_ui.App)
        app._record_log_error = Mock()
        old = {"type": "error", "item": 3371, "seq": 1, "message": "旧故障"}
        app._snapshot_log_errors({"session": "s", "events": [old]})
        self.assertIn(3371, app._rule_errors)
        app._snapshot_log_errors({"session": "s", "events": [old], "execution": {"itemId": 3371, "stage": "search"}})
        self.assertNotIn(3371, app._rule_errors)
        app._snapshot_log_errors({"session": "s", "events": [old], "execution": {"itemId": 3371, "stage": "interval"}})
        self.assertNotIn(3371, app._rule_errors)
        app._snapshot_log_errors({"session": "s", "events": [old, {**old, "seq": 2}]})
        self.assertIn(3371, app._rule_errors)
