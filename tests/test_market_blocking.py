"""Ranking caps and persistent exclusions use only explicitly isolated stores."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import time
import unittest
from unittest.mock import patch
import uuid

from wow_auction.storage.auction_market import AuctionMarketStore


@unittest.skipUnless(os.environ.get("WAA_MARKET_TEST_ROOT"), "Isolated database directory required")
class MarketBlockingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ["WAA_MARKET_TEST_ROOT"]) / ("blocking-" + uuid.uuid4().hex)
        cls.root.mkdir(parents=True)
        (cls.root / "OWNER.txt").write_text("test_market_blocking.py fixtures\n", encoding="utf-8")

    def setUp(self):
        self.now = time.time()
        self.path = self.root / (self._testMethodName + ".sqlite3")
        self.store = AuctionMarketStore(self.path)

    def capture(self, market, scan, rows, ago=0):
        self.store.commit_snapshot(scan_id=scan, market_key=market, market_label="隔离市场",
            observed_at=self.now - ago, now=self.now, items=rows)

    def prepare(self, count):
        old = [{"itemId": i, "name": f"材料{i}", "price": 100, "quantity": count + 1 - i}
               for i in range(1, count + 1)]
        for market, falling in (("rising", False), ("falling", True)):
            self.capture(market, "old", old, 600)
            self.capture(market, "latest", [{**row, "price": 100 / (row["itemId"] + 1) if falling
                else 100 + row["itemId"]} for row in old])
        with closing(sqlite3.connect(self.path)) as connection:
            connection.executemany("INSERT INTO favorites VALUES (?,?)", ((i, f"材料{i}") for i in range(1, count + 1)))
            connection.commit()

    def board(self, board, offset=0, limit=500):
        return self.store.leaderboard("falling" if board == "losers" else "rising",
            board, offset=offset, limit=limit, now=self.now)

    def test_every_ranking_caps_after_exclusions_and_all_thousand_rows_are_reachable(self):
        self.prepare(1103)
        blocked = {1, 550, 1103}
        for item_id in blocked:
            self.store.set_blocked(item_id, f"材料{item_id}", True)
        for board in ("favorites", "quantity", "volatility", "gainers", "losers"):
            with self.subTest(board=board):
                expected = sorted(set(range(1, 1104)) - blocked,
                                  reverse=board in {"volatility", "gainers", "losers"})[:1000]
                pages = [self.board(board, offset) for offset in (0, 500, 1000)]
                self.assertEqual([page["total"] for page in pages], [1000] * 3)
                self.assertEqual([row["itemId"] for page in pages for row in page["items"]], expected)
                self.assertEqual(len(self.board(board, 990)["items"]), 10)
                self.assertEqual(self.board(board, 1500)["items"], [])

    def test_rankings_below_cap_expose_every_eligible_item(self):
        self.prepare(75)
        self.store.set_blocked(25, "材料25", True)
        for board in ("favorites", "quantity", "volatility", "gainers", "losers"):
            with self.subTest(board=board):
                pages = [self.board(board, offset, 30) for offset in (0, 30, 60)]
                self.assertEqual([page["total"] for page in pages], [74] * 3)
                self.assertEqual({row["itemId"] for page in pages for row in page["items"]}, set(range(1, 76)) - {25})

    def test_blocking_survives_reopen_and_market_switch_without_deleting_history_or_favorite(self):
        self.prepare(2)
        history = self.store.history("rising", 1, now=self.now)
        for name in ("材料1", ""):
            self.assertEqual(self.store.set_blocked(1, name, True), {"itemId": 1, "blocked": True})
        reopened = AuctionMarketStore(self.path)
        self.assertTrue(reopened.is_blocked(1))
        self.assertTrue(reopened.is_favorite(1))
        for market in ("rising", "falling", "", "absent"):
            self.assertEqual(reopened.blocked_items(market)["items"][0]["name"], "材料1")
            self.assertEqual([row["itemId"] for row in reopened.favorites(market)["items"]], [2])
            for board in ("favorites", "volatility", "gainers", "losers", "quantity"):
                self.assertNotIn(1, [row["itemId"] for row in reopened.leaderboard(market, board, now=self.now)["items"]])
        self.assertEqual(reopened.history("rising", 1, now=self.now), history)
        self.assertEqual(reopened.search("rising", "材料1")["total"], 1)
        reopened.prune(now=self.now + 31 * 86400)
        self.assertTrue(reopened.is_blocked(1))
        self.assertEqual(reopened.blocked_items("")["items"][0]["name"], "材料1")
        for _ in range(2):
            self.assertEqual(reopened.set_blocked(1, "", False), {"itemId": 1, "blocked": False})
        self.assertFalse(self.store.is_blocked(1))
        self.assertEqual(reopened.favorites("")["total"], 2)

    def test_unblocking_restores_each_ranking_without_new_capture(self):
        self.prepare(2)
        for board in ("favorites", "volatility", "gainers", "losers", "quantity"):
            before = self.board(board)
            self.store.set_blocked(1, "材料1", True)
            self.assertEqual(self.board(board)["total"], 1)
            self.store.set_blocked(1, "材料1", False)
            self.assertEqual(self.board(board), before)

    def test_blocked_list_is_not_limited_to_top_thousand(self):
        self.store.settings()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.executemany("INSERT INTO blocked_items VALUES (?,?)", ((i, f"材料{i}") for i in range(1, 1006)))
            connection.commit()
        page = self.store.blocked_items("", offset=1000)
        self.assertEqual(page["total"], 1005)
        self.assertEqual([row["itemId"] for row in page["items"]], list(range(1001, 1006)))

    def test_version_three_upgrade_backs_up_complete_history_and_favorites(self):
        self.prepare(2)
        history = self.store.history("rising", 1, now=self.now)
        with closing(sqlite3.connect(self.path)) as connection:
            connection.executescript("DROP TABLE blocked_items; PRAGMA user_version=3;")
        reopened = AuctionMarketStore(self.path)
        self.assertFalse(reopened.is_blocked(1))
        self.assertTrue(reopened.is_favorite(1))
        self.assertEqual(reopened.history("rising", 1, now=self.now), history)
        backups = list((self.root / "备份" / "数据升级").glob(self.path.stem + "-v3-v4-*/" + self.path.name))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM favorites").fetchone()[0], 2)
            self.assertIsNone(connection.execute("SELECT name FROM sqlite_master WHERE name='blocked_items'").fetchone())
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 4)

    def test_version_three_backup_failure_leaves_schema_and_data_untouched(self):
        self.store.set_favorite(1, "保留收藏", True)
        with closing(sqlite3.connect(self.path)) as connection:
            connection.executescript("DROP TABLE blocked_items; PRAGMA user_version=3;")
        with patch("wow_auction.storage.auction_market.backup_before_migration", side_effect=ValueError("fixture backup failure")):
            with self.assertRaises(ValueError):
                AuctionMarketStore(self.path).set_blocked(1, "保留收藏", True)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(connection.execute("SELECT * FROM favorites").fetchall(), [(1, "保留收藏")])
            self.assertIsNone(connection.execute("SELECT name FROM sqlite_master WHERE name='blocked_items'").fetchone())

    def test_invalid_blocking_is_rejected_before_creating_a_database(self):
        for item_id in (0, -1, True, 2**31, "1"):
            with self.subTest(item_id=item_id), self.assertRaises(ValueError):
                self.store.is_blocked(item_id)
            with self.subTest(item_id=item_id), self.assertRaises(ValueError):
                self.store.set_blocked(item_id, "材料", True)
        for enabled in (0, 1, None, "true"):
            with self.subTest(enabled=enabled), self.assertRaises(ValueError):
                self.store.set_blocked(1, "材料", enabled)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
