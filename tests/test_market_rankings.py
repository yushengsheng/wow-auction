"""Five market boards, quantity compatibility and bounded SQL queries."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import time
import unittest
from unittest.mock import patch
import uuid

from wow_auction.storage import auction_market as storage
from wow_auction.storage.auction_market import AuctionMarketStore, MAX_QUANTITY, RETENTION_SECONDS


MARKET = "fixture-market|alliance"


def item(item_id, price, quantity=10):
    return {"itemId": item_id, "name": "测试材料" + str(item_id), "price": price, "quantity": quantity}


@unittest.skipUnless(os.environ.get("WAA_MARKET_TEST_ROOT"), "set WAA_MARKET_TEST_ROOT for isolated databases")
class MarketRankingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ["WAA_MARKET_TEST_ROOT"]) / ("rankings-" + uuid.uuid4().hex)
        cls.root.mkdir(parents=True)
        (cls.root / "OWNER.txt").write_text("test_market_rankings.py owned databases\n", encoding="utf-8")
        cls.environment = {key: os.environ.get(key) for key in ("TEMP", "TMP")}
        for key in cls.environment:
            os.environ[key] = str(cls.root)

    @classmethod
    def tearDownClass(cls):
        for key, value in cls.environment.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def setUp(self):
        self.now = time.time()
        self.path = self.root / (self._testMethodName + ".sqlite3")
        self.store = AuctionMarketStore(self.path)

    def commit(self, scan, rows, *, ago=0, market=MARKET, known=None):
        return self.store.commit_snapshot(scan_id=scan, market_key=market, market_label="隔离测试市场",
                                          observed_at=self.now - ago, now=self.now, items=rows,
                                          quantity_known=known)

    def board(self, name="favorites", window=3600, offset=0, limit=30, market=MARKET):
        return self.store.leaderboard(market, name, window, offset, limit, now=self.now)

    def test_no_capture_unknown_empty_and_explicit_known_empty_are_distinct(self):
        empty = self.board()
        self.assertEqual(empty, {"items": [], "total": 0, "asOf": None, "windowSeconds": 3600,
                                 "board": "favorites", "marketKey": MARKET, "quantityKnown": False})
        self.store.set_favorite(2770, "铜矿石", True)
        self.commit("legacy-empty", [])
        row = self.board()["items"][0]
        self.assertEqual((row["price"], row["quantity"], row["observedAt"], row["sampleCount"]), (None, None, None, 0))
        self.now += 1
        self.commit("known-empty", [], known=True)
        page = self.board()
        self.assertTrue(page["quantityKnown"])
        self.assertEqual((page["asOf"], page["items"][0]["quantity"]), (self.now, 0))
        for board in ("quantity", "gainers", "losers", "volatility"):
            self.assertEqual(self.board(board)["total"], 0)

    def test_change_volatility_sign_filters_and_quantity_order(self):
        self.commit("first", [item(i, p) for i, p in enumerate((100, 100, 100, 10), 1)], ago=3600)
        self.commit("middle", [item(i, p) for i, p in enumerate((120, 80, 100, 50), 1)], ago=1800)
        self.commit("last", [item(i, p, q) for i, (p, q) in enumerate(((110, 7), (90, 200), (100, 7), (20, 7), (5, 500)), 1)])
        for i in range(1, 6):
            self.store.set_favorite(i, "收藏" + str(i), True)
        favorites = {row["itemId"]: row for row in self.board()["items"]}
        self.assertAlmostEqual(favorites[1]["changePct"], 10)
        self.assertAlmostEqual(favorites[1]["volatilityPct"], 20)
        self.assertAlmostEqual(favorites[2]["changePct"], -10)
        self.assertAlmostEqual(favorites[2]["volatilityPct"], 25)
        self.assertEqual((favorites[3]["changePct"], favorites[3]["volatilityPct"]), (0, 0))
        self.assertEqual((favorites[5]["sampleCount"], favorites[5]["changePct"], favorites[5]["volatilityPct"]), (1, None, None))
        for name, expected in (("volatility", [4, 2, 1, 3]), ("gainers", [4, 1]),
                               ("losers", [2]), ("quantity", [5, 2, 1, 3, 4])):
            page = self.board(name)
            self.assertEqual([row["itemId"] for row in page["items"]], expected)
            self.assertEqual(page["total"], len(expected))

    def test_all_five_windows_are_inclusive_and_quantity_order_is_window_independent(self):
        ages = (86400, 28800, 14400, 3600, 1800, 0)
        for index, (ago, price) in enumerate(zip(ages, (1, 2, 4, 8, 10, 20))):
            self.commit(str(index), [item(1, price, 300), item(2, 10, 500)], ago=ago)
        for window, count, change in ((1800, 2, 100), (3600, 3, 150), (14400, 4, 400),
                                       (28800, 5, 900), (86400, 6, 1900)):
            with self.subTest(window=window):
                page = self.board("quantity", window)
                self.assertEqual([row["itemId"] for row in page["items"]], [2, 1])
                row = page["items"][1]
                self.assertEqual((row["quantity"], row["sampleCount"], row["observedAt"]), (300, count, self.now))
                self.assertAlmostEqual(row["changePct"], change)
                self.assertEqual(page["asOf"], self.now)

    def test_same_time_capture_prices_deduplicate_to_latest_and_do_not_create_two_samples(self):
        self.commit("first", [item(1, 100)], ago=10)
        self.commit("same-time", [item(1, 120)], ago=10)
        self.store.set_favorite(1, "", True)
        row = self.board()["items"][0]
        self.assertEqual((row["sampleCount"], row["changePct"]), (1, None))
        self.commit("next-time", [item(1, 120)])
        row = self.board()["items"][0]
        self.assertEqual((row["sampleCount"], row["changePct"], row["volatilityPct"]), (2, 0, 0))
        self.assertEqual(len(self.store.history(MARKET, 1, now=self.now)), 3)

    def test_price_boards_rank_and_display_the_same_latest_valid_price_per_timestamp(self):
        self.commit("old-first", [item(1, 1000), item(2, 1), item(3, 30)], ago=120)
        self.commit("first", [item(1, 40), item(2, 60), item(3, 10)], ago=120)
        self.commit("old-last", [item(1, 1), item(2, 2000), item(3, 20)])
        self.commit("last", [item(1, 60), item(2, 30), item(3, None)])
        expected = {1: (60, 50, 50), 2: (30, -50, 100), 3: (None, 100, 100)}
        for board, order in (("gainers", [3, 1]), ("losers", [2]), ("volatility", [2, 3, 1])):
            for offset, item_id in enumerate(order):
                with self.subTest(board=board, offset=offset):
                    page = self.board(board, offset=offset, limit=1)
                    row, = page["items"]
                    self.assertEqual((page["total"], row["itemId"], row["sampleCount"]), (len(order), item_id, 2))
                    self.assertEqual((row["price"], row["changePct"], row["volatilityPct"]), expected[item_id])

    def test_no_buyout_has_real_quantity_and_never_records_zero_or_old_current_price(self):
        self.commit("first", [item(1, 20)], ago=100)
        self.commit("middle", [item(1, 30)], ago=50)
        self.commit("bid-only", [item(1, None, 300)])
        self.store.set_favorite(1, "", True)
        row = self.board("quantity")["items"][0]
        self.assertEqual((row["price"], row["quantity"], row["observedAt"], row["sampleCount"]), (None, 300, self.now, 2))
        self.assertAlmostEqual(row["changePct"], 50)
        self.assertEqual(self.board()["items"][0]["price"], None)
        self.assertEqual([point["price"] for point in self.store.history(MARKET, 1, now=self.now)], [20, 30])
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT price,quantity FROM items").fetchall(), [(None, 300)])
            self.assertEqual(connection.execute("SELECT price,quantity FROM prices ORDER BY observed_at").fetchall(), [(20, 10), (30, 10)])

    def test_quantity_validation_is_whole_capture_atomic_and_legacy_compatible(self):
        self.commit("baseline", [item(1, 10)])
        invalid = [[item(2, 1, quantity)] for quantity in (0, -1, True, 1.5, "3", None, MAX_QUANTITY + 1)]
        invalid += [[item(2, 1), {"itemId": 3, "name": "旧格式", "price": 1}],
                    [item(2, 1, MAX_QUANTITY), item(3, 1, 1)],
                    [{"itemId": 2, "name": "缺数量", "price": None}],
                    [item(2, 0)], [item(2, float("nan"))], [item(2, float("inf"))]]
        for index, rows in enumerate(invalid):
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.commit("invalid" + str(index), rows)
        for flag, rows in ((True, [{"itemId": 2, "name": "旧格式", "price": 1}]),
                           (False, [item(2, 1)]), (1, []), ("true", [])):
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                self.commit("flag" + str(flag), rows, known=flag)
        self.assertEqual(self.board("quantity")["total"], 1)
        self.now += 1
        self.commit("maximum", [item(2, 1, MAX_QUANTITY - 1), item(3, None, 1)], known=True)
        self.assertEqual([row["quantity"] for row in self.board("quantity")["items"]], [MAX_QUANTITY - 1, 1])
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM captures").fetchone()[0], 2)

    def test_unknown_newer_snapshot_cannot_reuse_old_quantity_or_absent_price(self):
        self.commit("known", [item(1, 5, 99)], ago=2)
        self.store.set_favorite(1, "收藏名称", True)
        self.commit("legacy", [{"itemId": 1, "name": "旧格式", "price": 6}], ago=1)
        row = self.board()["items"][0]
        self.assertEqual((row["price"], row["quantity"]), (6, None))
        self.assertFalse(self.board("quantity")["quantityKnown"])
        self.assertEqual(self.board("quantity")["total"], 0)
        self.commit("legacy-empty", [])
        row = self.board()["items"][0]
        self.assertEqual((row["price"], row["quantity"], row["observedAt"]), (None, None, None))
        self.assertEqual(self.store.search(MARKET)["items"][0]["price"], 6)

    def test_absent_items_and_other_markets_never_enter_nonfavorite_boards(self):
        self.commit("first", [item(1, 1), item(2, 100)], ago=100)
        self.commit("middle", [item(1, 1000), item(2, 200)], ago=50)
        self.commit("last", [item(2, 150), item(3, None, 300)])
        self.commit("other-market", [item(1, 9999, 9999)], market="fixture-market|horde")
        self.store.set_favorite(1, "离市收藏", True)
        self.store.set_favorite(999, "从未在售", True)
        for board in ("quantity", "gainers", "losers", "volatility"):
            self.assertNotIn(1, [row["itemId"] for row in self.board(board)["items"]])
        for row in self.board()["items"]:
            self.assertEqual((row["price"], row["observedAt"], row["quantity"]), (None, None, 0))

    def test_ties_are_id_stable_with_real_total_past_the_last_page(self):
        self.commit("first", [item(i, 100) for i in range(99, 0, -1)], ago=10)
        self.commit("last", [item(i, 120) for i in range(99, 0, -1)])
        for board in ("gainers", "volatility", "quantity"):
            page = self.board(board, offset=30, limit=30)
            self.assertEqual([row["itemId"] for row in page["items"]], list(range(31, 61)))
            self.assertEqual(page["total"], 99)
            beyond = self.board(board, offset=1000)
            self.assertEqual((beyond["items"], beyond["total"]), ([], 99))

    def test_out_of_order_captures_do_not_change_current_candidates_or_quantity(self):
        self.commit("latest", [item(1, 2, 7)])
        self.commit("older", [item(1, 1, 99), item(2, 10, 1000)], ago=10)
        page = self.board("quantity")
        self.assertEqual([(row["itemId"], row["quantity"]) for row in page["items"]], [(1, 7)])
        self.assertAlmostEqual(page["items"][0]["changePct"], 100)
        self.commit("same-time-later-id", [item(1, 3, 5)])
        row = self.board("quantity")["items"][0]
        self.assertEqual((row["quantity"], row["price"], row["sampleCount"]), (5, 3, 2))

    def test_capture_age_uses_thirty_day_boundary_without_mutating_history(self):
        self.commit("edge", [item(1, 2)], ago=RETENTION_SECONDS)
        self.assertEqual(self.board("quantity")["total"], 1)
        self.store.set_favorite(1, "收藏", True)
        self.now += .001
        page = self.board()
        self.assertEqual((page["asOf"], page["quantityKnown"]), (None, False))
        self.assertEqual((page["items"][0]["price"], page["items"][0]["quantity"]), (None, None))
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM captures").fetchone()[0], 1)

    def test_invalid_board_window_pagination_and_time_do_not_create_database(self):
        for board in ("unknown", None, True, []):
            with self.subTest(board=board), self.assertRaises(ValueError):
                self.board(board)
        for window in (True, 3600.0, "3600", 0, 1801, 86401):
            with self.subTest(window=window), self.assertRaises(ValueError):
                self.board(window=window)
        for offset, limit in ((-1, 30), (True, 30), (0, 0), (0, 501), (0, 1.5)):
            with self.subTest(offset=offset, limit=limit), self.assertRaises(ValueError):
                self.board(offset=offset, limit=limit)
        for now in (0, float("nan"), float("inf"), True):
            with self.subTest(now=now), self.assertRaises(ValueError):
                self.store.leaderboard(MARKET, now=now)
        self.assertFalse(self.path.exists())

    def test_query_deadline_preserves_database_and_releases_connection(self):
        self.commit("first", [item(1, 1)])
        with patch.object(storage, "LEADERBOARD_TIMEOUT_SECONDS", 0):
            with self.assertRaises(TimeoutError):
                self.board("quantity")
        self.assertEqual(self.board("quantity")["total"], 1)
        moved = self.path.with_suffix(".moved.sqlite3")
        self.path.rename(moved)
        self.assertEqual(AuctionMarketStore(moved).leaderboard(MARKET, "quantity", now=self.now)["total"], 1)

    def test_one_read_transaction_keeps_asof_rows_and_totals_consistent(self):
        self.commit("first", [item(1, 1, 10)])
        self.store.set_favorite(1, "收藏", True)
        writer = AuctionMarketStore(self.path)
        writer.settings()
        original_open, statements = self.store._open, []
        changed = False

        def opened():
            connection = original_open()

            def trace(statement):
                nonlocal changed
                if statement.lstrip().startswith(("SELECT", "WITH")):
                    statements.append(statement)
                if statement.startswith("WITH base") and not changed:
                    changed = True
                    writer.commit_snapshot(scan_id="concurrent", market_key=MARKET, market_label="并行夹具",
                                           observed_at=self.now + 1, now=self.now,
                                           items=[item(1, 9, 99), item(2, 3, 30)])

            connection.set_trace_callback(trace)
            return connection

        with patch.object(self.store, "_open", side_effect=opened):
            page = self.board()
        self.assertTrue(changed)
        self.assertEqual((page["asOf"], page["total"], page["items"][0]["quantity"], page["items"][0]["price"]),
                         (self.now, 1, 10, 1))
        self.assertEqual(len(statements), 2)
        self.assertEqual(self.board()["items"][0]["quantity"], 99)

    def test_nonfinite_legacy_prices_cannot_create_infinite_percentages(self):
        self.commit("first", [item(1, 1e-300)], ago=100)
        self.commit("second", [item(1, 1e300)])
        self.store.set_favorite(1, "", True)
        row = self.board()["items"][0]
        self.assertEqual((row["changePct"], row["volatilityPct"]), (None, None))
        self.assertEqual(self.board("gainers")["total"], 0)
        self.assertEqual(self.board("volatility")["total"], 0)

    def test_all_boards_use_two_reads_and_respect_the_pagination_limit(self):
        count, captures = 1001, 3
        for step in range(captures):
            rows = [item(i, (i % 40 + 1) * (1 + step / 100), (i % 91 + 1) * 10 + step)
                    for i in range(1, count + 1)]
            self.commit("large-" + str(step), rows, ago=(captures - 1 - step) * 1800)
        self.store.set_favorite(1, "收藏", True)
        original_open, statements = self.store._open, []

        def opened():
            connection = original_open()
            connection.set_trace_callback(lambda text: statements.append(text)
                                          if text.lstrip().startswith(("SELECT", "WITH")) else None)
            return connection

        with patch.object(self.store, "_open", side_effect=opened):
            for board, total in (("favorites", 1), ("quantity", 1000), ("volatility", 1000),
                                 ("gainers", 1000), ("losers", 0)):
                with self.subTest(board=board):
                    statements.clear()
                    page = self.board(board, 86400)
                    self.assertEqual(len(statements), 2)
                    self.assertEqual(len(page["items"]), min(total, 30))
                    self.assertEqual(page["total"], total)
                    for row in page["items"]:
                        self.assertEqual(row["sampleCount"], captures)


if __name__ == "__main__":
    unittest.main()
