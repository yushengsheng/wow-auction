"""Display-only retention and exact listing highlights; no Driver, game, or file I/O."""
import copy
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import wow_auction.desktop as desktop
from wow_auction.ui import app_ui
from tests.test_ui_rendering import make_app, observation


def complete_item(item_id=3371, **changes):
    return {**observation(item_id), "complete": True, "kind": "commodity", **changes}


def rule_app():
    app = object.__new__(app_ui.App)
    app.core = desktop
    app.rules = [desktop.Rule(3371), desktop.Rule(3372)]
    app.driver = SimpleNamespace(config=desktop.Config(rules=tuple(app.rules)), active=True,
                                 stop=threading.Event())
    app._config_request = None
    app._latest_snapshot = {"session": "current-session", "running": True, "ah": True, "phase": "idle"}
    app.item_names = {}
    app.table = Mock()
    app.rule_search = Mock()
    app.rule_search.get.return_value = ""
    app._refresh_rule_hint = Mock()
    app._set_table_rows = Mock(side_effect=lambda table, rows: setattr(table, "_pager", {"rows": list(rows)}))
    return app


class RetainedMarketTests(unittest.TestCase):
    def rows(self, app, packet):
        app._snapshot(packet)
        return app.market.insert.call_args.kwargs["values"]

    def test_moving_snapshot_window_preserves_rule_order_and_previous_quotes(self):
        app = make_app()
        app.rules = [desktop.Rule(i) for i in range(1, 101)]
        for first in (1, 25, 48, 69, 1):
            app._snapshot({"stateComplete": False,
                           "items": [complete_item(i, price=i) for i in range(first, first + 32)]})
        self.assertEqual([row.identity for row in app._market_display], list(range(1, 101)))
        self.assertEqual(app._market_display[-1].values[3], desktop.copper_text(100))

    def test_incomplete_snapshot_keeps_complete_values_without_mutating_raw_snapshot(self):
        app = make_app()
        first = {"items": [complete_item()]}
        before = self.rows(app, first)
        partial = {"items": [complete_item(price=0, rawPrice=0, available=0, owned=0, bag=0,
                            complete=False, priceStatus="unknown", sellerCountKnown=False,
                            ownRowRankKnown=False, ownPriceRankKnown=False, aheadQuantityKnown=False)]}
        original = copy.deepcopy(partial)
        after = self.rows(app, partial)
        self.assertEqual(after[:5], before[:5])
        self.assertEqual((after[8], after[9]), (0, 0))
        self.assertEqual(after[-1], "更新中")
        self.assertEqual(partial, original)
        self.assertIs(app._latest_snapshot, partial)
        self.assertEqual(first["items"][0]["price"], 120)

    def test_complete_empty_result_replaces_old_price_sellers_and_inventory_with_zero(self):
        app = make_app()
        self.rows(app, {"items": [complete_item()]})
        empty = complete_item(price=0, rawPrice=0, available=0, owned=0, bag=0,
                              priceStatus="empty", priceSellers=0, sellerCountKnown=True)
        values = self.rows(app, {"items": [empty]})
        self.assertEqual(values[3], "无挂单")
        self.assertEqual(values[4], "0人")
        self.assertEqual((values[6], values[8], values[9]), (0, 0, 0))
        self.assertNotEqual(values[-1], "更新中")

    def test_identity_reordering_and_new_item_never_borrow_another_items_cache(self):
        app = make_app()
        self.rows(app, {"items": [complete_item(3371, price=101), complete_item(3372, price=202)]})
        app.market.insert.reset_mock()
        self.rows(app, {"items": [complete_item(3372, complete=False, price=0, priceStatus="unknown"),
                                   complete_item(3371, complete=False, price=0, priceStatus="unknown"),
                                   complete_item(999, complete=False, price=0, priceStatus="unknown")]})
        values = [call.kwargs["values"] for call in app.market.insert.call_args_list]
        self.assertEqual([row[0] for row in values], [3372, 3371, 999])
        self.assertEqual([row[3] for row in values], [desktop.copper_text(202), desktop.copper_text(101), "未确认"])

    def test_hidden_snapshots_update_cache_and_later_complete_values_replace_retained_values(self):
        app = make_app()
        app.current_page = "mailbox"
        app._snapshot({"items": [complete_item(price=123)]})
        app._snapshot({"items": [complete_item(price=0, complete=False)]})
        app.market.insert.assert_not_called()
        app.current_page = "assistant"
        app._refresh_market()
        self.assertEqual(app.market.insert.call_args.kwargs["values"][3], desktop.copper_text(123))
        values = self.rows(app, {"items": [complete_item(price=456, bag=9)]})
        self.assertEqual((values[3], values[9]), (desktop.copper_text(456), 9))




class RetainedLocalReadsTests(unittest.TestCase):



    def log_app(self):
        app = object.__new__(app_ui.App)
        app._latest_snapshot = {"runId": "new", "ruleProgress": {"runId": "new", "tradeStartId": 100, "tradeEndId": None}}
        app._read_generation, app._read_pending = {"logs": 1}, {}
        app._log_scope, app._log_scope_key, app._log_display_key = ("old", 0, None), ("old", 0), ("old", 0)
        app._log_seen, app._log_latest_id, app._log_next_before = {1}, 1, None
        app._log_loaded_scope, app._log_full, app._log_follow = ("old", 0, None), False, True
        app.log, app.log_info, app.log_more = Mock(), Mock(), Mock()
        return app

    def test_new_log_scope_keeps_previous_round_until_successful_empty_result(self):
        app = self.log_app()
        app._sync_log_scope()
        app.log.delete.assert_not_called()
        self.assertIn("上一轮", app.log_info.set.call_args.args[0])
        self.assertEqual(app._read_generation["logs"], 2)
        app._logs_result(("new", "latest", None, 100, None), {"error": "failed"})
        app.log.delete.assert_not_called()
        self.assertIn("上一轮", app.log_info.set.call_args.args[0])
        app._logs_result(("new", "latest", None, 100, None), {"available": False, "rows": []})
        app.log.delete.assert_not_called()
        app._logs_result(("new", "latest", None, 100, None), {"available": True, "rows": [], "latest_id": 100, "has_more": False})
        app.log.delete.assert_called_once_with("1.0", "end")
        self.assertEqual(app._log_display_key, ("new", 100))
        self.assertNotIn("上一轮", app.log_info.set.call_args.args[0])



if __name__ == "__main__":
    unittest.main()
