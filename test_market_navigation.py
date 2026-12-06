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

import app_ui
import desktop
from auction_market import AuctionMarketStore
from test_ui_rendering import observation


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
        self.driver = SimpleNamespace(config=self.config, active=False, waiting_ah=False, waiting_ui=False,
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
        self.root.update_idletasks()

    def tearDown(self):
        self.app._closed = True
        self.app.auction_market_page.close()
        self.app.chart_interaction.close()
        deadline = time.monotonic() + 3
        while self.app.auction_market_page.reader_alive and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(self.app.auction_market_page.reader_alive)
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
                "accountingRevision": revision, "items": [{**observation(), "price": price}]}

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

    def test_accounting_token_and_top_navigation_control_actual_reader(self):
        self.app.tabs.select(self.app.accounting_panel)
        self.root.update()
        self.app._snapshot(self.snapshot())
        result = {"available": True, "entries": [], "summary": {}}
        with patch("accounting.load_accounting", return_value=result) as read:
            self.app.load_accounting()
            self.pump(lambda: not self.app._read_busy)
            for _ in range(30):
                self.app._snapshot(self.snapshot())
            self.assertEqual(read.call_count, 1)
            self.app.show_page("market")
            self.app._snapshot(self.snapshot(revision=2))
            self.assertEqual(read.call_count, 1)
            self.app.show_page("assistant")
            self.pump(lambda: not self.app._read_busy)
            self.assertEqual(read.call_count, 2)

    def test_inflight_accounting_result_is_applied_only_after_return(self):
        self.app.tabs.select(self.app.accounting_panel)
        self.root.update()
        self.app._snapshot(self.snapshot())
        entered, release = threading.Event(), threading.Event()
        def read(*args, **kwargs):
            entered.set()
            release.wait(3)
            return {"available": True, "entries": [], "summary": {"purchaseQuantity": 17}}
        try:
            with patch("accounting.load_accounting", side_effect=read), \
                    patch.object(self.app, "_accounting_result", wraps=self.app._accounting_result) as apply:
                self.app.load_accounting()
                self.pump(entered.is_set)
                self.app.show_page("market")
                release.set()
                self.pump(lambda: "accounting" in self.app._deferred_reads)
                apply.assert_not_called()
                self.app.show_page("assistant")
                apply.assert_called_once()
                self.assertIn("已确认买入 17 个", self.app.accounting_summary.get())
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()
