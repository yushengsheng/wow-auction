"""Isolated regression tests for complete, independently retained auctions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from wow_auction.storage.auction_market import AuctionMarketStore, MarketWriteCancelled, RETENTION_SECONDS


class AuctionMarketTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root_override = os.environ.get("WAA_MARKET_TEST_ROOT")
        base = Path(root_override) if root_override else Path(__file__).parents[1] / "测试文件夹" / "auction-market"
        cls.root = base / ("run-" + uuid.uuid4().hex)
        cls.root.mkdir(parents=True)
        (cls.root / "OWNER.txt").write_text("test_auction_market.py owned test databases\n", encoding="utf-8")

    def setUp(self):
        self.now = time.time()
        self.path = self.root / (self._testMethodName + ".sqlite3")
        self.store = AuctionMarketStore(self.path)

    def commit(self, scan_id="scan-1", **changes):
        arguments = {"scan_id": scan_id, "market_key": "fixture-realm|alliance",
                     "market_label": "测试服 · 联盟", "observed_at": self.now,
                     "items": [{"itemId": 3371, "name": "空瓶", "price": 103.5}],
                     "row_count": 20, "now": self.now}
        arguments.update(changes)
        return self.store.commit_snapshot(**arguments)

    def test_settings_defaults_persist_and_validate(self):
        self.assertEqual(self.store.settings(), {"enabled": True, "intervalMinutes": 30})
        self.store.set_settings(False, 1)
        self.assertEqual(AuctionMarketStore(self.path).settings(), {"enabled": False, "intervalMinutes": 1})
        for enabled, interval in ((1, 30), (True, 0), (True, 10081), (True, True), (True, 2.5)):
            with self.subTest(enabled=enabled, interval=interval), self.assertRaises(ValueError):
                self.store.set_settings(enabled, interval)
        self.assertEqual(self.store.settings(), {"enabled": False, "intervalMinutes": 1})

    def test_inventory_quotes_use_one_complete_selected_market_capture(self):
        self.commit(items=[{"itemId": 1, "name": "旧物品", "price": 103.5}])
        self.commit("other", market_key="other", items=[{"itemId": 2, "name": "别服物品", "price": 9}])
        self.commit("new", observed_at=self.now + 1, items=[{"itemId": 2, "name": "新物品", "price": 7.5}])
        result = self.store.latest_items("fixture-realm|alliance", [1, 2, 3])
        self.assertEqual(result[1]["priceStatus"], "empty")
        self.assertEqual(result[1]["rawPrice"], 0)
        self.assertEqual(result[2]["rawPrice"], 7.5)
        self.assertEqual(result[2]["at"], self.now + 1)
        self.assertTrue(result[3]["complete"])
        self.assertEqual(self.store.latest_items("unseen", [1]), {})

    def test_inventory_quotes_bound_and_deduplicate_id_batches(self):
        self.commit(items=[{"itemId": 999, "name": "批量报价", "price": 1}])
        result = self.store.latest_items("fixture-realm|alliance", list(range(1, 1001)) + [999])
        self.assertEqual(len(result), 1000)
        self.assertEqual(result[999]["rawPrice"], 1)
        for invalid in ([True], [0], ["1"], list(range(6001))):
            with self.subTest(invalid=type(invalid[0]).__name__), self.assertRaises(ValueError):
                self.store.latest_items("fixture-realm|alliance", invalid)

    def test_markets_latest_per_key_preserves_cutoff_ties_and_late_inserts(self):
        self.store.settings()
        cutoff = self.now - RETENTION_SECONDS
        fixtures = [
            ("one", "s1", self.now - 60), ("two", "s2", self.now - 30),
            ("one", "s3", self.now - 10), ("one", "s4", self.now - 10),
            ("one", "late-old", self.now - 100),
            ("edge", "at-cutoff", cutoff), ("expired", "too-old", cutoff - .001),
        ]
        with closing(sqlite3.connect(self.path)) as connection:
            connection.executemany(
                "INSERT INTO captures(market_key,scan_id,market_label,observed_at,item_count,row_count) "
                "VALUES(?,?,?,?,?,?)",
                [(key, scan, scan, at, 1, 2) for key, scan, at in fixtures])
            connection.commit()
        with patch('wow_auction.storage.auction_market._now', return_value=self.now):
            markets = self.store.markets()
        self.assertEqual([row["marketKey"] for row in markets], ["one", "two", "edge"])
        self.assertEqual([row["marketLabel"] for row in markets], ["s4", "s2", "at-cutoff"])

    def test_favorites_are_global_idempotent_and_keep_cached_names(self):
        self.assertEqual(self.store.favorites(""), {"items": [], "total": 0})
        self.assertFalse(self.store.is_favorite(3371))
        for name in ("空瓶", "空瓶", ""):
            self.assertEqual(self.store.set_favorite(3371, name, True),
                             {"itemId": 3371, "favorite": True})
        self.store.set_favorite(999, "另一收藏", True)
        page = self.store.favorites("", offset=1, limit=1)
        self.assertEqual(page, {"items": [{"itemId": 3371, "name": "空瓶", "price": None,
                                          "at": None, "observedAt": None}], "total": 2})
        reopened = AuctionMarketStore(self.path)
        self.assertTrue(reopened.is_favorite(3371))
        self.assertEqual(reopened.favorites("other-market")["total"], 2)
        for _ in range(2):
            self.assertEqual(reopened.set_favorite(3371, "", False),
                             {"itemId": 3371, "favorite": False})
        self.assertFalse(self.store.is_favorite(3371))
        self.assertEqual(self.store.favorites("", offset=10), {"items": [], "total": 1})
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertEqual(connection.execute("PRAGMA foreign_key_list(favorites)").fetchall(), [])

    def test_favorites_use_only_selected_market_latest_price(self):
        self.commit()
        self.store.set_favorite(3371, "空瓶", True)
        self.store.set_favorite(999, "尚无报价", True)
        self.commit("horde", market_key="fixture-realm|horde", market_label="测试服 · 部落",
                    items=[{"itemId": 3371, "name": "部落空瓶", "price": 7}])
        self.commit("new-price", observed_at=self.now + 1,
                    items=[{"itemId": 3371, "name": "", "price": 80}])
        alliance = self.store.favorites("fixture-realm|alliance")["items"]
        horde = self.store.favorites("fixture-realm|horde")["items"]
        self.assertEqual(alliance[0], {"itemId": 999, "name": "尚无报价", "price": None,
                                      "at": None, "observedAt": None})
        self.assertEqual((alliance[1]["name"], alliance[1]["price"], alliance[1]["at"]),
                         ("空瓶", 80, self.now + 1))
        self.assertEqual((horde[1]["name"], horde[1]["price"], horde[1]["at"]),
                         ("部落空瓶", 7, self.now))
        for key in ("", "unknown-market"):
            with self.subTest(key=key):
                fallback = self.store.favorites(key)["items"][1]
                self.assertEqual((fallback["name"], fallback["price"], fallback["at"]),
                                 ("空瓶", None, None))
        self.assertEqual(self.store.search("fixture-realm|alliance")["total"], 1)

    def test_favorites_survive_expiration_and_prune_without_quotes(self):
        observed = self.now - RETENTION_SECONDS + 1
        self.commit(observed_at=observed)
        self.store.set_favorite(3371, "空瓶", True)
        expired_now = self.now + 2
        with patch('wow_auction.storage.auction_market.time.time', return_value=expired_now):
            row = self.store.favorites("fixture-realm|alliance")["items"][0]
            self.assertEqual((row["name"], row["price"], row["at"]), ("空瓶", None, None))
        self.assertEqual(self.store.prune(now=expired_now)["capturesDeleted"], 1)
        self.assertTrue(AuctionMarketStore(self.path).is_favorite(3371))
        row = self.store.favorites("fixture-realm|alliance")["items"][0]
        self.assertEqual((row["name"], row["price"], row["observedAt"]), ("空瓶", None, None))
        with closing(sqlite3.connect(self.path)) as connection:
            for table in ("captures", "prices", "items"):
                self.assertEqual(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT item_id,name FROM favorites").fetchall(), [(3371, "空瓶")])

    def test_invalid_favorite_input_is_rejected_before_database_creation(self):
        for item_id in (True, 0, -1, 2**31, 1.5, "3371", None):
            with self.subTest(item_id=item_id):
                with self.assertRaises(ValueError):
                    self.store.is_favorite(item_id)
                with self.assertRaises(ValueError):
                    self.store.set_favorite(item_id, "空瓶", True)
        for name in (None, 123, "x" * 513, "空\n瓶", "\ud800"):
            with self.subTest(name=repr(name)), self.assertRaises(ValueError):
                self.store.set_favorite(3371, name, True)
        for enabled in (0, 1, None, "true"):
            with self.subTest(enabled=enabled), self.assertRaises(ValueError):
                self.store.set_favorite(3371, "空瓶", enabled)
        for key in (None, True, "x" * 513, "bad\nmarket", "\ud800"):
            with self.subTest(key=repr(key)), self.assertRaises(ValueError):
                self.store.favorites(key)
        for offset, limit in ((-1, 30), (0, 0), (0, 501), (True, 1), (0, 1.5)):
            with self.subTest(offset=offset, limit=limit), self.assertRaises(ValueError):
                self.store.favorites("", offset, limit)
        self.assertFalse(self.path.exists())

    def _create_version_one_database(self):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.executescript("""
                PRAGMA application_id=1463897393;
                PRAGMA user_version=1;
                CREATE TABLE settings (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
                    interval_minutes INTEGER NOT NULL CHECK(interval_minutes BETWEEN 1 AND 10080));
                CREATE TABLE captures (
                    capture_id INTEGER PRIMARY KEY,
                    market_key TEXT NOT NULL, scan_id TEXT NOT NULL,
                    market_label TEXT NOT NULL, observed_at REAL NOT NULL,
                    item_count INTEGER NOT NULL, row_count INTEGER NOT NULL,
                    UNIQUE(market_key,scan_id));
                CREATE INDEX captures_expiry ON captures(observed_at);
                CREATE INDEX captures_market_time ON captures(market_key,observed_at DESC,capture_id DESC);
                CREATE TABLE prices (
                    capture_id INTEGER NOT NULL REFERENCES captures(capture_id) ON DELETE CASCADE,
                    market_key TEXT NOT NULL, item_id INTEGER NOT NULL,
                    observed_at REAL NOT NULL, price REAL NOT NULL CHECK(price>0),
                    PRIMARY KEY(capture_id,item_id)) WITHOUT ROWID;
                CREATE INDEX prices_history ON prices(market_key,item_id,observed_at,capture_id);
                CREATE TABLE items (
                    market_key TEXT NOT NULL, item_id INTEGER NOT NULL,
                    name TEXT NOT NULL, price REAL NOT NULL CHECK(price>0),
                    observed_at REAL NOT NULL,
                    capture_id INTEGER NOT NULL REFERENCES captures(capture_id) ON DELETE CASCADE,
                    PRIMARY KEY(market_key,item_id)) WITHOUT ROWID;
                CREATE INDEX items_expiry ON items(observed_at);
                CREATE INDEX items_capture ON items(capture_id);
                INSERT INTO settings VALUES (1,0,41);
            """)
            connection.execute("INSERT INTO captures VALUES (1,?,?,?,?,1,23)",
                               ("fixture-realm|alliance", "legacy-scan", "测试服 · 联盟", self.now))
            connection.execute("INSERT INTO prices VALUES (1,'fixture-realm|alliance',3371,?,115)", (self.now,))
            connection.execute("INSERT INTO items VALUES ('fixture-realm|alliance',3371,'旧库空瓶',115,?,1)",
                               (self.now,))
            connection.commit()

    def test_version_one_migration_preserves_settings_and_complete_history(self):
        self._create_version_one_database()
        before = self._stored_market_rows()
        with closing(sqlite3.connect(self.path)) as connection:
            old_indexes = dict(connection.execute("SELECT name,sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"))
        upgraded = {table: [row + ((0,) if table == "captures" else (None,)) for row in rows]
                    for table, rows in before.items()}
        self.assertEqual(self.store.settings(), {"enabled": False, "intervalMinutes": 41})
        self.assertEqual(self._stored_market_rows(), upgraded)
        self.assertEqual(self.store.history("fixture-realm|alliance", 3371, now=self.now),
                         [{"at": self.now, "price": 115}])
        self.store.set_favorite(3371, "旧库空瓶", True)
        self.assertEqual(AuctionMarketStore(self.path).favorites("fixture-realm|alliance")["items"][0]["price"], 115)
        self.assertFalse(self.commit("legacy-scan")["inserted"])
        self.assertEqual(self._stored_market_rows(), upgraded)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            new_indexes = dict(connection.execute("SELECT name,sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"))
            self.assertEqual({name: new_indexes[name] for name in old_indexes}, old_indexes)
            self.assertEqual(connection.execute("SELECT quantity_known FROM captures").fetchall(), [(0,)])

    def test_version_two_migration_backs_up_and_preserves_favorites(self):
        self._create_version_one_database()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.executescript("""CREATE TABLE favorites (
                item_id INTEGER PRIMARY KEY CHECK(item_id BETWEEN 1 AND 2147483647),name TEXT NOT NULL);
                INSERT INTO favorites VALUES(3371,'原有收藏');
                CREATE INDEX fixture_items_name ON items(name);
                CREATE TRIGGER fixture_items_trigger BEFORE UPDATE ON items BEGIN SELECT 1; END;
                PRAGMA user_version=2;""")
        self.assertEqual(self.store.settings(), {"enabled": False, "intervalMinutes": 41})
        page = self.store.leaderboard("fixture-realm|alliance", now=self.now)
        self.assertFalse(page["quantityKnown"])
        self.assertEqual((page["items"][0]["price"], page["items"][0]["quantity"]), (115, None))
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertEqual(connection.execute("SELECT item_id,name FROM favorites").fetchall(), [(3371, "原有收藏")])
            self.assertIsNotNone(connection.execute("SELECT name FROM sqlite_master WHERE name='fixture_items_name'").fetchone())
            self.assertIsNotNone(connection.execute("SELECT name FROM sqlite_master WHERE name='fixture_items_trigger'").fetchone())
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        folders = list((self.root / "备份" / "数据升级").glob(self.path.stem + "-v2-v4-*"))
        self.assertEqual(len(folders), 1)
        with closing(sqlite3.connect(folders[0] / self.path.name)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT * FROM favorites").fetchall(), [(3371, "原有收藏")])
            self.assertNotIn("quantity", {row[1] for row in connection.execute("PRAGMA table_info(items)")})

    def test_upgrade_backup_failure_prevents_schema_changes(self):
        self._create_version_one_database()
        before = self._stored_market_rows()
        with patch("wow_auction.storage.auction_market.backup_before_migration", side_effect=ValueError("fixture backup failure")):
            with self.assertRaises(ValueError):
                self.store.settings()
        self.assertEqual(self._stored_market_rows(), before)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertNotIn("quantity", {row[1] for row in connection.execute("PRAGMA table_info(items)")})

    def test_failed_quantity_migration_rolls_back_all_schema_and_old_rows(self):
        self._create_version_one_database()
        before = self._stored_market_rows()
        with closing(sqlite3.connect(self.path)) as connection:
            schema = connection.execute("SELECT name,sql FROM sqlite_master ORDER BY name").fetchall()
        original = self.store._upgrade_quantities

        def fail_after_rebuild(connection):
            original(connection)
            raise sqlite3.OperationalError("fixture migration failure after rebuild")

        with patch.object(self.store, "_upgrade_quantities", side_effect=fail_after_rebuild):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.settings()
        self.assertEqual(self._stored_market_rows(), before)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT name,sql FROM sqlite_master ORDER BY name").fetchall(), schema)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_unknown_version_and_conflicting_migration_preserve_existing_data(self):
        self._create_version_one_database()
        before = self._stored_market_rows()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("PRAGMA user_version=5")
            connection.commit()
        with self.assertRaises(ValueError):
            self.store.settings()
        self.assertEqual(self._stored_market_rows(), before)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertIsNone(connection.execute("SELECT name FROM sqlite_master WHERE name='favorites'").fetchone())
            connection.execute("PRAGMA user_version=1")
            connection.execute("CREATE TABLE favorites (fixture TEXT)")
            connection.execute("INSERT INTO favorites VALUES ('keep')")
            connection.commit()
        with self.assertRaises(sqlite3.OperationalError):
            self.store.settings()
        self.assertEqual(self._stored_market_rows(), before)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT * FROM favorites").fetchall(), [("keep",)])

    def test_long_valid_market_identity_has_matching_write_and_read_contracts(self):
        key = "fixture|" + "x" * 300
        self.commit(market_key=key)
        self.assertEqual(self.store.search(key)["total"], 1)
        self.assertEqual(len(self.store.history(key, 3371, now=self.now)), 1)
        self.assertEqual(self.store.history_page(key, 3371, now=self.now)["total"], 1)

    def test_empty_status_and_complete_empty_capture(self):
        self.assertEqual(self.store.status(), {"lastCapture": 0, "marketKey": "", "marketLabel": "",
                                               "itemCount": 0, "rowCount": 0})
        self.assertEqual(self.store.markets(), [])
        result = self.commit(items=[], row_count=0)
        self.assertTrue(result["inserted"])
        self.assertEqual(self.store.status()["itemCount"], 0)
        self.assertEqual(self.store.markets()[0]["rowCount"], 0)

    def test_scan_identity_is_idempotent_and_scoped_to_market(self):
        first = self.commit()
        replay = self.commit(items=[{"itemId": 123, "name": "另一物品", "price": 1}], row_count=9)
        self.assertTrue(first["inserted"])
        self.assertFalse(replay.pop("inserted"))
        first.pop("inserted")
        self.assertEqual(replay, first)
        self.assertEqual(len(self.store.history("fixture-realm|alliance", 3371, now=self.now)), 1)
        self.assertEqual(self.store.search("fixture-realm|alliance", "123")["total"], 0)
        self.commit(market_key="fixture-realm|horde", market_label="测试服 · 部落")
        self.assertEqual(len(self.store.markets()), 2)
        self.assertFalse(AuctionMarketStore(self.path).commit_snapshot(
            scan_id="scan-1", market_key="fixture-realm|alliance", market_label="更改名称",
            observed_at=self.now, items=[], now=self.now)["inserted"])

    def test_search_id_chinese_name_literal_wildcards_and_pagination(self):
        self.commit(items=[{"itemId": 3371, "name": "空瓶", "price": 103.5},
                           {"itemId": 13371, "name": "超大空瓶", "price": 12},
                           {"itemId": 999, "name": "材料_%\\", "price": 5}])
        self.assertEqual(self.store.search("fixture-realm|alliance", "3371")["total"], 2)
        self.assertEqual(self.store.search("fixture-realm|alliance", "空瓶")["total"], 2)
        self.assertEqual(self.store.search("fixture-realm|alliance", "料_%\\")["items"][0]["itemId"], 999)
        page = self.store.search("fixture-realm|alliance", offset=1, limit=1)
        self.assertEqual(page["total"], 3)
        self.assertEqual([item["itemId"] for item in page["items"]], [3371])
        self.assertEqual(page["items"][0]["observedAt"], self.now)
        self.assertEqual(self.store.search("other-server", "空瓶")["total"], 0)

    def test_not_currently_listed_items_keep_last_known_price_and_time(self):
        self.commit()
        self.commit("empty", observed_at=self.now + 1, items=[], row_count=0)
        row = self.store.search("fixture-realm|alliance", "空瓶")["items"][0]
        self.assertEqual(row["observedAt"], self.now)
        self.assertEqual(row["price"], 103.5)
        self.assertEqual(self.store.status()["itemCount"], 0)
        self.assertEqual(len(self.store.history("fixture-realm|alliance", 3371, now=self.now)), 1)

    def test_uncached_names_keep_capture_and_preserve_known_names(self):
        self.commit(items=[{"itemId": 3371, "name": "", "price": 1}])
        first = self.store.search("fixture-realm|alliance", "3371")["items"][0]
        self.assertEqual(first["name"], "")
        self.commit("name-loaded", observed_at=self.now + 1)
        self.commit("name-uncached", observed_at=self.now + 2,
                    items=[{"itemId": 3371, "name": "", "price": 2}])
        latest = self.store.search("fixture-realm|alliance", "空瓶")["items"][0]
        self.assertEqual((latest["name"], latest["price"], latest["observedAt"]), ("空瓶", 2, self.now + 2))
        self.assertEqual(len(self.store.history("fixture-realm|alliance", 3371, now=self.now)), 3)

    def test_full_market_is_independent_of_thirty_rule_limit(self):
        self.commit(items=[{"itemId": index, "name": f"物品{index}", "price": index + 0.25}
                           for index in range(1, 102)])
        result = self.store.search("fixture-realm|alliance", offset=100)
        self.assertEqual(result["total"], 101)
        self.assertEqual(result["items"][0]["itemId"], 101)

    def test_out_of_order_capture_cannot_replace_latest_item_or_market(self):
        self.commit()
        self.commit("older", observed_at=self.now - 10,
                    items=[{"itemId": 3371, "name": "旧名称", "price": 1}])
        item = self.store.search("fixture-realm|alliance")["items"][0]
        self.assertEqual((item["name"], item["price"]), ("空瓶", 103.5))
        self.assertEqual(self.store.status()["lastCapture"], self.now)
        self.assertEqual([item["price"] for item in self.store.history("fixture-realm|alliance", 3371, now=self.now)],
                         [1, 103.5])

    def test_full_1440_point_history_and_pagination_never_tail_trim(self):
        market_key = "fixture-realm|alliance"
        first = self.now - 1439 * 1800
        self.commit("latest", items=[{"itemId": 3371, "name": "空瓶", "price": 1440}])
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.executemany(
                "INSERT INTO captures(market_key,scan_id,market_label,observed_at,item_count,row_count) "
                "VALUES (?,?,'测试服 · 联盟',?,1,1)",
                ((market_key, str(index + 1), first + index * 1800) for index in range(1439)),
            )
            connection.execute(
                "INSERT INTO prices(capture_id,market_key,item_id,observed_at,price) "
                "SELECT capture_id,market_key,3371,observed_at,CAST(scan_id AS INTEGER) "
                "FROM captures WHERE market_key=? AND scan_id <> 'latest'", (market_key,),
            )
        points = self.store.history(market_key, 3371, now=self.now)
        self.assertEqual(len(points), 1440)
        self.assertEqual(points[0], {"at": first, "price": 1.0})
        self.assertEqual(points[-1], {"at": self.now, "price": 1440.0})
        page = self.store.history_page(market_key, 3371, offset=1400, limit=50, now=self.now)
        self.assertEqual(page["total"], 1440)
        self.assertEqual(page["items"], points[1400:])
        self.assertEqual(self.store.history_page(market_key, 3371, offset=1500, now=self.now),
                         {"items": [], "total": 1440})

    def test_rolling_boundary_includes_exactly_30_days_and_prunes_metadata(self):
        cutoff = self.now - RETENTION_SECONDS
        self.commit("old", observed_at=cutoff - 1, now=cutoff - 1,
                    items=[{"itemId": 1, "name": "已过期", "price": 1}])
        self.commit("boundary", observed_at=cutoff, now=cutoff)
        self.commit("new", observed_at=self.now, items=[])
        self.assertEqual(self.store.prune(now=self.now)["capturesDeleted"], 0)
        self.assertEqual(self.store.history("fixture-realm|alliance", 3371, now=self.now),
                         [{"at": cutoff, "price": 103.5}])
        self.assertEqual(self.store.search("fixture-realm|alliance", "已过期")["total"], 0)
        self.assertEqual(self.store.prune(now=self.now + 0.01)["capturesDeleted"], 1)
        self.assertEqual(self.store.history("fixture-realm|alliance", 3371, now=self.now + 0.01), [])
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM items").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM prices").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM captures").fetchone()[0], 1)

    def test_expired_markets_disappear_and_database_reuses_incremental_pages(self):
        self.commit()
        self.assertEqual(self.store.prune(now=self.now + RETENTION_SECONDS + 1)["capturesDeleted"], 1)
        self.assertEqual(self.store.markets(), [])
        self.assertEqual(self.store.status()["lastCapture"], 0)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_invalid_complete_snapshot_is_atomically_rejected(self):
        self.commit()
        invalid_items = [[{"itemId": 3371, "name": "空瓶", "price": 5}] * 2,
                         [{"itemId": 2, "name": "前一个有效物品", "price": 1},
                          {"itemId": 3, "name": "后一个无效物品", "price": 0}],
                         [{"itemId": True, "name": "空瓶", "price": 1}],
                         [{"itemId": 2, "name": "空瓶", "price": float("nan")}],
                         [{"itemId": 2, "name": "空瓶", "price": float("inf")}],
                         [{"itemId": 2, "name": "空瓶", "price": True}],
                         [{"itemId": 2, "name": "\ud800", "price": 1}],
                         [{"itemId": 2, "name": "空瓶", "price": 10**400}],
                         [None], {}, [None] * 100001]
        for index, items in enumerate(invalid_items):
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.commit("invalid-" + str(index), items=items)
        self.assertEqual(self.store.search("fixture-realm|alliance")["total"], 1)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM captures").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM prices").fetchone()[0], 1)

    def test_database_failure_rolls_back_the_complete_capture(self):
        self.commit()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("""CREATE TRIGGER fixture_reject BEFORE INSERT ON prices
                               WHEN NEW.item_id=99 BEGIN SELECT RAISE(ABORT,'fixture rejection'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.commit("rollback", items=[{"itemId": 3, "name": "先写入", "price": 2},
                                           {"itemId": 99, "name": "触发失败", "price": 3}])
        self.assertEqual(self.store.search("fixture-realm|alliance")["total"], 1)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM captures").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM prices").fetchone()[0], 1)

    def _stored_market_rows(self):
        with closing(sqlite3.connect(self.path)) as connection:
            return {table: connection.execute(f"SELECT * FROM {table} ORDER BY 1,2").fetchall()
                    for table in ("captures", "prices", "items")}

    def test_cancel_during_validation_does_not_open_database(self):
        checks = 0

        def cancelled():
            nonlocal checks
            checks += 1
            return checks >= 3

        with self.assertRaises(MarketWriteCancelled):
            self.commit(items=[{"itemId": index, "name": "材料", "price": 1}
                               for index in range(1, 601)], cancelled=cancelled)
        self.assertFalse(self.path.exists())

    def test_cancel_during_sql_rolls_back_prices_and_expired_history(self):
        self.commit()
        expired = self.now - RETENTION_SECONDS - 1
        self.commit("expired", observed_at=expired, now=expired,
                    items=[{"itemId": 2, "name": "保留到事务提交的旧记录", "price": 7}])
        before = self._stored_market_rows()
        cancel = threading.Event()
        price_inserts = 0
        original_open = self.store._open

        def traced_open():
            connection = original_open()

            def trace(statement):
                nonlocal price_inserts
                if statement.startswith("INSERT INTO prices("):
                    price_inserts += 1
                    if price_inserts == 2:
                        cancel.set()

            connection.set_trace_callback(trace)
            return connection

        items = [{"itemId": 3371, "name": "新价格", "price": 999}]
        items.extend({"itemId": index, "name": "新物品", "price": index}
                     for index in range(6000, 6300))
        with patch.object(self.store, "_open", side_effect=traced_open):
            with self.assertRaises(MarketWriteCancelled):
                self.commit("cancelled-sql", items=items, cancelled=cancel.is_set)
        self.assertGreaterEqual(price_inserts, 2)
        self.assertLess(price_inserts, len(items))
        self.assertEqual(self._stored_market_rows(), before)
        self.assertEqual(self.store.search("fixture-realm|alliance", "3371")["items"][0]["price"], 103.5)

    def test_cancelled_snapshot_preserves_latest_price(self):
        self.commit()
        before = self._stored_market_rows()
        cancel = threading.Event()
        original_open = self.store._open

        def traced_open():
            connection = original_open()
            connection.set_trace_callback(
                lambda statement: cancel.set() if statement.startswith("INSERT INTO items(") else None)
            return connection

        with patch.object(self.store, "_open", side_effect=traced_open):
            with self.assertRaises(MarketWriteCancelled):
                self.commit("cancelled-latest", observed_at=self.now + 1,
                            items=[{"itemId": 3371, "name": "新价格", "price": 999}],
                            cancelled=cancel.is_set)
        self.assertTrue(cancel.is_set())
        self.assertEqual(self._stored_market_rows(), before)

    def test_cancelled_prune_restores_expired_history(self):
        self.commit()
        before = self._stored_market_rows()
        cancel = threading.Event()
        original_prune = self.store._prune

        def prune_then_cancel(connection, current):
            result = original_prune(connection, current)
            cancel.set()
            return result

        with patch.object(self.store, "_prune", side_effect=prune_then_cancel):
            with self.assertRaises(MarketWriteCancelled):
                self.store.prune(self.now + RETENTION_SECONDS + 1, cancelled=cancel.is_set)
        self.assertEqual(self._stored_market_rows(), before)

    def test_invalid_time_and_pagination_rejected(self):
        for observed in (0, -1, float("nan"), self.now + 301, self.now - RETENTION_SECONDS - 1):
            with self.subTest(observed=observed), self.assertRaises(ValueError):
                self.commit(observed_at=observed)
        for offset, limit in ((-1, 50), (0, 0), (0, 501), (True, 1), (0, 1.5)):
            with self.subTest(offset=offset, limit=limit):
                with self.assertRaises(ValueError):
                    self.store.search("fixture-realm|alliance", offset=offset, limit=limit)
                with self.assertRaises(ValueError):
                    self.store.history_page("fixture-realm|alliance", 3371, offset, limit)

    def test_abnormal_scan_frequency_rejects_without_erasing_history(self):
        self.commit()
        with patch('wow_auction.storage.auction_market.MAX_MARKET_CAPTURES', 1), self.assertRaises(ValueError):
            self.commit("over-limit")
        self.assertEqual(len(self.store.history("fixture-realm|alliance", 3371, now=self.now)), 1)

    def test_same_timestamp_captures_are_distinct_history_points(self):
        self.commit()
        self.commit("same-second")
        self.assertEqual(len(self.store.history("fixture-realm|alliance", 3371, now=self.now)), 2)

    def test_existing_unrelated_database_is_preserved(self):
        other = self.root / "unrelated.sqlite3"
        with closing(sqlite3.connect(other)) as connection:
            connection.execute("CREATE TABLE business_data(value TEXT)")
            connection.execute("INSERT INTO business_data VALUES ('keep')")
            connection.commit()
        before = other.read_bytes()
        with self.assertRaises(ValueError):
            AuctionMarketStore(other).settings()
        self.assertEqual(other.read_bytes(), before)

    def test_constructor_does_not_access_disk_or_open_corrupt_database(self):
        not_created = self.root / "not-created" / "market.sqlite3"
        with patch.object(AuctionMarketStore, "_open", side_effect=AssertionError("opened too early")):
            store = AuctionMarketStore(not_created)
        self.assertFalse(not_created.parent.exists())
        self.assertEqual(store.path, not_created)
        corrupt = self.root / "corrupt.sqlite3"
        corrupt.write_bytes(b"fixture: not a SQLite database")
        store = AuctionMarketStore(corrupt)
        with self.assertRaises(sqlite3.DatabaseError):
            store.settings()
        self.assertEqual(corrupt.read_bytes(), b"fixture: not a SQLite database")

    def test_shared_store_concurrent_readers_and_writers(self):
        start = threading.Barrier(4)

        def writer(prefix):
            start.wait(timeout=10)
            for index in range(30):
                self.commit(f"{prefix}-{index}", observed_at=self.now + index,
                            items=[{"itemId": 3371, "name": "空瓶", "price": index + 1}])

        def reader():
            start.wait(timeout=10)
            for _ in range(30):
                self.store.settings()
                result = self.store.search("fixture-realm|alliance")
                self.assertEqual(len(result["items"]), result["total"])
                page = self.store.history_page("fixture-realm|alliance", 3371, limit=500, now=self.now)
                self.assertEqual(len(page["items"]), page["total"])
                self.store.status()

        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(writer, "a"), executor.submit(writer, "b"),
                       executor.submit(reader), executor.submit(reader)]
            for future in futures:
                future.result(timeout=30)
        self.assertEqual(len(self.store.history("fixture-realm|alliance", 3371, now=self.now)), 60)
        # No long-lived connection: reopening and moving the file need no close().
        moved = self.path.with_suffix(".moved.sqlite3")
        self.path.rename(moved)
        self.assertEqual(len(AuctionMarketStore(moved).history("fixture-realm|alliance", 3371, now=self.now)), 60)


if __name__ == "__main__":
    unittest.main()
