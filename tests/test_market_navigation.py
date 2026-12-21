"""The real two-page App, with an inert Driver and task-owned storage only."""
import gc
import os
from pathlib import Path
import queue
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import wow_auction.ui.app_ui as app_ui
import wow_auction.desktop as desktop
from wow_auction.storage.auction_market import AuctionMarketStore
from tests.test_ui_rendering import observation


@unittest.skipUnless(os.environ.get("WAA_UI_TEST_ROOT"), "Isolated UI directory required")
class MarketNavigationTests(unittest.TestCase):
    def setUp(self):
        self.root = app_ui.tk.Tk()
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda kind, value, trace: self.errors.append(str(value))
        task = Path(os.environ["WAA_UI_TEST_ROOT"]) / "navigation"
        task.mkdir(exist_ok=True)
        (task / "OWNER.txt").write_text("market navigation fake driver only", encoding="utf-8")
        self.store = AuctionMarketStore(task / "market.sqlite3")
        self.config = desktop.Config(rules=(desktop.Rule(3371),))
        self.driver = SimpleNamespace(config=self.config, active=False, waiting_ah=False,
            recovering=False, updating=False, paused=False, stop=threading.Event(), notices=queue.Queue(),
            request_results=queue.Queue(), market_store=self.store, generation=0,
            ledger=SimpleNamespace(state={"pending": None, "spent": 0, "bought": {}}),
            pause=Mock(), submit=Mock(), update_config=Mock(), close=Mock(), thread=SimpleNamespace(is_alive=lambda: False),
            market_status=Mock(return_value={"state": "waiting_ah", "message": "等待打开拍卖行", "revision": 0}),
            configure_market=Mock(), request_market_scan=Mock(), cancel_market_scan=Mock())
        self.core = SimpleNamespace(**{name: getattr(desktop, name) for name in
            ("Rule", "Config", "ValidationError", "BridgeError", "integer", "money_to_copper", "copper_text", "AUCTION_DURATIONS", "MAX_BUY_STAGES", "APP_VERSION")})
        self.core.ROOT = task
        self.core.RESOURCE_ROOT = desktop.RESOURCE_ROOT
        self.core.save_config = Mock()
        self.core.Driver = Mock(return_value=self.driver)
        self.app = app_ui.App(self.root, self.config, task / "unused-config.json", self.core)
        self.root.title("魔兽拍卖助手 · 导航隔离测试")
        self.root.update_idletasks()

    def tearDown(self):
        self.app._closed = True
        self.app.auction_market_page.close()
        self.app.inventory_panel.close()
        self.app.mailbox_page.close()
        deadline = time.monotonic() + 3
        while (self.app.auction_market_page.reader_alive or self.app.inventory_panel.reader_alive) and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(self.app.auction_market_page.reader_alive)
        self.assertFalse(self.app.inventory_panel.reader_alive)
        for identifier in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(identifier)
        self.root.destroy()
        self.app = self.root = None
        gc.collect()
        self.assertEqual(self.errors, [])

    def test_title_navigation_preserves_helper_rules_and_runtime(self):
        self.assertEqual(self.app.current_page, "assistant")
        for _ in range(3):
            self.app._page_buttons["market"].invoke()
            self.root.update_idletasks()
            self.assertEqual(self.app.current_page, "market")
            self.assertEqual(self.app.assistant_page.grid_info(), {})
            self.assertTrue(self.app.auction_market_page.grid_info())
            self.app._page_buttons["assistant"].invoke()
            self.root.update_idletasks()
            self.assertEqual(self.app.current_page, "assistant")
        self.assertEqual(tuple(self.app.rules), self.config.rules)
        self.driver.submit.assert_not_called()
        self.driver.pause.assert_not_called()

    def test_market_page_controls_route_to_same_driver_without_starting_trades(self):
        page = self.app.auction_market_page
        page._scan()
        self.driver.request_market_scan.assert_called_once_with()
        page._stop()
        self.driver.cancel_market_scan.assert_called_once_with()
        self.app.show_page("market")
        self.app.pause()
        self.driver.pause.assert_called_once_with()
        self.driver.submit.assert_not_called()

    def pump(self, predicate, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return
            time.sleep(.002)
        self.fail("isolated App did not finish the requested UI work")

    @staticmethod
    def snapshot(revision=1, price=120):
        return {"session": "synthetic", "ah": True, "nextScan": 20,
                "items": [{**observation(), "complete": True, "price": price}],
                "inventory": {"identity": "navigation-character", "marketKey": "navigation-market", "money": 1000,
                    "bagAt": 1700000000 + revision, "mailKnown": False, "bankKnown": False,
                    "items": [{"itemId": 3371, "name": "合成物品", "bag": revision}]}}

    def test_hidden_helper_keeps_latest_observation_and_refreshes_once_on_return(self):
        self.app._snapshot(self.snapshot())
        before = self.app.market.item("3371", "values")
        self.app.show_page("market")
        with patch.object(self.app, "_refresh_market", wraps=self.app._refresh_market) as refresh:
            for price in range(130, 150):
                self.app._snapshot(self.snapshot(price=price))
            refresh.assert_not_called()
            self.assertEqual(self.app.market.item("3371", "values"), before)
            self.app.show_page("assistant")
            self.assertEqual(refresh.call_count, 1)
        self.assertEqual(self.app.market.item("3371", "values")[3], desktop.copper_text(149))
        self.driver.submit.assert_not_called()
        self.driver.pause.assert_not_called()

    def test_inventory_batch_reader_only_runs_for_visible_current_market(self):
        self.app._snapshot(self.snapshot())
        page = self.app.inventory_panel
        with patch.object(self.store, "latest_items", wraps=self.store.latest_items) as read:
            read.assert_not_called()
            self.app.tabs.select(page)
            self.pump(lambda: read.call_count == 1 and not page.reader_alive)
            for revision in range(2, 32):
                self.app._snapshot(self.snapshot(revision=revision))
            self.assertEqual(read.call_count, 1)
            self.assertEqual(page.table.set("3371", "bag"), "31")
            self.app.show_page("market")
            changed = self.snapshot(revision=50)
            changed["inventory"]["marketKey"] = "second-market"
            self.app._snapshot(changed)
            self.assertEqual(read.call_count, 1)
            self.app.show_page("assistant")
            self.pump(lambda: read.call_count == 2 and not page.reader_alive)
            self.assertEqual(read.call_args.args, ("second-market", (3371,)))
            self.assertEqual(page.table.set("3371", "bag"), "50")
        self.driver.submit.assert_not_called()
        self.driver.pause.assert_not_called()

    def test_inflight_inventory_price_is_rendered_only_after_return(self):
        self.app._snapshot(self.snapshot())
        page = self.app.inventory_panel
        entered, release = threading.Event(), threading.Event()

        def read(*args):
            entered.set()
            if not release.wait(3):
                raise AssertionError("Inventory read was not released")
            return {3371: {"itemId": 3371, "rawPrice": 170, "complete": True, "at": int(time.time())}}

        try:
            with patch.object(self.store, "latest_items", side_effect=read) as reader:
                self.app.tabs.select(page)
                self.pump(entered.is_set)
                old_price = page.table.set("3371", "price")
                with patch.object(page, "_render", wraps=page._render) as render:
                    self.app.show_page("market")
                    release.set()
                    self.pump(lambda: not page.reader_alive and page._catalog.get(3371, {}).get("rawPrice") == 170)
                    render.assert_not_called()
                    self.assertEqual(page.table.set("3371", "price"), old_price)
                    self.app.show_page("assistant")
                    self.assertEqual(page.table.set("3371", "price"), desktop.copper_text(170))
                    self.assertGreater(render.call_count, 0)
                reader.assert_called_once_with("navigation-market", (3371,))
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()
