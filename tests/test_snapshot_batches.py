"""Consume every snapshot's retained data, render only the final view in one pump."""
import queue
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tests.test_retained_auction_ui import complete_item
from tests.test_ui_rendering import make_app
from wow_auction import desktop
from wow_auction.ui import app_ui


def application():
    app = make_app()
    app.root, app.status = Mock(), Mock()
    app._closed = False
    app._latest_snapshot = {}
    app.rules = []
    app._config_request = app._operation_request = None
    app._rule_state_signature = None
    app.notices = queue.Queue()
    app.driver = SimpleNamespace(request_results=queue.Queue(),generation=1,active=False,
        config=desktop.Config(),stop=threading.Event())
    app._update_controls = Mock()
    app.refresh_rules = Mock()
    app._poll_reads = Mock()
    app._poll_trade_logs = Mock()
    app.auction_market_page = app.mailbox_page = None
    return app


class SnapshotBatchTests(unittest.TestCase):
    def test_inventory_between_quotes_is_applied_without_painting_the_earlier_price(self):
        app = application()
        app.inventory_panel = "inventory"
        app.notices.put(("snapshot", {"inventoryIdentity": "a", "items": [complete_item(price=100)]}))
        app.notices.put(("inventory", {"observation": 2, "inventory": {
            "identity": "a", "bagAt": 10, "items": [{"itemId": 3371, "bag": 22}]}}))
        app.notices.put(("snapshot", {"inventoryIdentity": "a", "items": [complete_item(price=200)]}))
        app.pump()
        self.assertEqual(app._market_cache[3371]["bag"], 22)
        self.assertEqual(app.market.insert.call_count, 1)
        self.assertEqual(app.market.insert.call_args.kwargs["values"][3], desktop.copper_text(200))

    def test_later_notice_failure_preserves_pending_snapshot_for_next_tick(self):
        app = application()
        app._inventory_notice = Mock(side_effect=app_ui.tk.TclError("inventory"))
        app.notices.put(("snapshot", {"items": [complete_item()]}))
        app.notices.put(("inventory", {}))
        with self.assertRaises(app_ui.tk.TclError):
            app.pump()
        app.pump()
        app._refresh_rule_progress.assert_called_once()

    def test_log_draw_error_cannot_strand_the_current_or_next_request(self):
        app = application()
        app._request_result = Mock()
        app._request_log_error = Mock(side_effect=[app_ui.tk.TclError("log"), None])
        first = {"operation": "CONFIG_UPDATE", "request": "first", "ok": False}
        second = {"operation": "SCAN", "request": "second", "ok": True}
        app.driver.request_results.put(first)
        app.driver.request_results.put(second)
        with self.assertRaises(app_ui.tk.TclError):
            app.pump()
        app._request_result.assert_called_once_with(first)
        app.root.after.assert_called_once_with(100, app.pump)
        app.pump()
        self.assertEqual([call.args[0] for call in app._request_result.call_args_list], [first, second])

    def test_interrupted_draw_retries_without_losing_or_replaying_request_results(self):
        app = application()
        app._request_result = Mock()
        app._record_log_error = Mock()
        app._refresh_snapshot_view = Mock(side_effect=[app_ui.tk.TclError("interrupted"), None])
        result = {"request": "r", "operation": "SCAN", "ok": True}
        app.driver.request_results.put(result)
        app.notices.put(("snapshot", {"items": [complete_item()]}))
        app.pump()
        app.root.after.assert_called_once_with(100, app.pump)
        app._request_result.assert_called_once_with(result)
        app._record_log_error.assert_called_once()
        app.pump()
        app.pump()
        self.assertEqual(app._refresh_snapshot_view.call_count, 2)
        app._request_result.assert_called_once_with(result)

    def test_snapshot_burst_retains_intermediate_complete_data_and_renders_once(self):
        app = application()
        for i in range(100):
            item = complete_item(price=150+i, complete=True) if i==40 else complete_item(price=0,complete=False)
            app.notices.put(("snapshot", {"items":[item],"seq":i}))
        app.pump()
        self.assertEqual(app._latest_snapshot["seq"], 99)
        self.assertEqual(app._market_cache[3371]["price"], 190)
        self.assertEqual(app.market.insert.call_count, 1)
        self.assertEqual(app.market.insert.call_args.kwargs["values"][3],desktop.copper_text(190))
        self.assertEqual(app.market.insert.call_args.kwargs["values"][-1],"更新中")
        app._refresh_rule_progress.assert_called_once()
        self.assertEqual(app.update_names.call_count,100)

    def test_snapshot_batch_preserves_other_notices_and_respects_bounded_pump(self):
        app = application()
        mailbox = Mock()
        app.mailbox_page = mailbox
        app.notices.put(("status","first"))
        app.notices.put(("mailbox",{"fixture":1}))
        for i in range(100):
            app.notices.put(("snapshot",{"items":[complete_item()],"seq":i}))
        app.pump()
        app.status.set.assert_called_once_with("first")
        mailbox.on_notice.assert_called_once_with({"fixture":1})
        self.assertEqual(app.notices.qsize(),2)
        self.assertEqual(app._latest_snapshot["seq"],97)
        app.pump()
        self.assertEqual(app._latest_snapshot["seq"],99)
        self.assertEqual(app.notices.qsize(),0)

    def test_direct_snapshot_keeps_immediate_render_contract(self):
        app = application()
        app._snapshot({"items":[complete_item()]})
        app._refresh_rule_progress.assert_called_once()
        self.assertEqual(app.market.insert.call_count,1)

    def test_real_name_updates_preserve_all_names_without_rendering_intermediate_snapshot(self):
        app = application()
        app.item_names = {}
        app.names_path = Mock()
        app.names_path.name = "names.json"
        app.update_names = app_ui.App.update_names.__get__(app)
        app.refresh_rules = app_ui.App.refresh_rules.__get__(app)
        app._refresh_rule_rows = Mock()
        app._refresh_history_choices = Mock()
        app._refresh_budget_hint = Mock()
        with patch.object(app_ui.os, "replace"):
            app._snapshot({"items":[complete_item(name="old",price=100)]})
            app.market.insert.reset_mock()
            app.notices.put(("snapshot",{"items":[complete_item(name="middle",price=200),
                complete_item(item_id=3372,name="retained name",price=50)]}))
            app.notices.put(("snapshot",{"items":[complete_item(name="final",price=300)]}))
            app.pump()
        self.assertEqual(app.market.insert.call_count,1)
        values = app.market.insert.call_args.kwargs["values"]
        self.assertEqual((values[1],values[3]),("final",desktop.copper_text(300)))
        self.assertEqual(app.item_names,{3371:"final",3372:"retained name"})


if __name__ == "__main__":
    unittest.main()
