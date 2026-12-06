"""Real-file upgrade regressions using synthetic, task-owned application data."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from accounting import AccountingError, AccountingStore
from auction_market import AuctionMarketStore
from data_upgrade import backup_before_migration
from desktop import Ledger, load_config
import test_accounting as _accounting_fixtures
import test_auction_market as _market_fixtures


ROOT = Path(__file__).resolve().parent


class DataUpgradeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = Path(os.environ.get("WAA_UPGRADE_TEST_ROOT", ROOT / "测试文件夹" / "data-upgrade"))
        if not base.resolve().is_relative_to((ROOT / "测试文件夹").resolve()):
            raise RuntimeError("Upgrade fixtures must stay in this project's 测试文件夹")
        cls.root = base / ("data-" + uuid.uuid4().hex)
        cls.root.mkdir(parents=True)
        (cls.root / "OWNER.txt").write_text("test_data_upgrade.py synthetic fixtures\n", encoding="utf-8")
        environment = patch.dict(os.environ, TEMP=str(cls.root), TMP=str(cls.root))
        environment.start()
        cls.addClassCleanup(environment.stop)
        print("DATA_UPGRADE_TEST_RUN=" + str(cls.root))

    def setUp(self):
        self.directory = self.root / self._testMethodName
        self.directory.mkdir()
        self.now = time.time()

    def _market_v1(self, directory=None):
        directory = directory or self.directory
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "auction-market.sqlite3"
        fixture = SimpleNamespace(path=path, now=self.now)
        _market_fixtures.AuctionMarketTests._create_version_one_database(fixture)
        return path

    def _accounting_v1(self, directory=None, version=1):
        directory = directory or self.directory
        store = AccountingStore(directory, clock=lambda: self.now)
        try:
            store.observe({"receipts": [_accounting_fixtures.receipt(total=107, qty=3)]})
            for entry_id, body in store._db.execute("SELECT id,body FROM entries").fetchall():
                value = json.loads(body)
                value["schema"] = 1
                store._db.execute("UPDATE entries SET body=? WHERE id=?",
                                  (json.dumps(value, ensure_ascii=False), entry_id))
            for table in ("sale_state", "review_resolutions", "legacy_dirty_days", "quarantine"):
                store._db.execute(f"DROP TABLE {table}")
            store._db.execute(f"PRAGMA user_version={version}")
        finally:
            store.close()
        return directory / "accounting.sqlite3"

    def _snapshot(self, path):
        with closing(sqlite3.connect(path)) as connection:
            schema = connection.execute("SELECT name,sql FROM sqlite_master ORDER BY name").fetchall()
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            rows = {name: connection.execute('SELECT * FROM "' + name.replace('"', '""') + '"').fetchall()
                    for (name,) in tables}
            return connection.execute("PRAGMA user_version").fetchone()[0], schema, rows

    def _backups(self, path):
        return sorted((path.parent / "备份" / "数据升级").glob("*/" + path.name))

    def _assert_backup(self, path, before):
        backups = self._backups(path)
        self.assertEqual(len(backups), 1)
        backup = backups[0]
        self.assertEqual(self._snapshot(backup), before)
        with closing(sqlite3.connect(backup)) as connection:
            self.assertEqual(connection.execute("PRAGMA quick_check").fetchall(), [("ok",)])
        note = json.loads((backup.parent / "恢复说明.json").read_text(encoding="utf-8"))
        self.assertEqual((note["file"], note["fromSchema"], note["toSchema"], note["backupComplete"]),
                         (path.name, before[0], 2, True))
        self.assertIn("关闭助手", note["restore"])
        self.assertFalse(list(backup.parent.glob("*.partial")))
        return backup

    def test_backup_includes_committed_wal_rows_and_keeps_original_version(self):
        path = self.directory / "wal-fixture.sqlite3"
        with closing(sqlite3.connect(path, isolation_level=None)) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute("CREATE TABLE evidence (value TEXT NOT NULL)")
            connection.execute("PRAGMA user_version=1")
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("INSERT INTO evidence VALUES ('已提交且尚未checkpoint')")
            self.assertGreater(path.with_name(path.name + "-wal").stat().st_size, 0)
            raw_copy = self.directory / "main-file-only.sqlite3"
            raw_copy.write_bytes(path.read_bytes())
            with closing(sqlite3.connect(raw_copy)) as raw:
                self.assertEqual(raw.execute("SELECT * FROM evidence").fetchall(), [])
            before = self._snapshot(path)
            backup = backup_before_migration(connection, path, 1, 2)
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(self._assert_backup(path, before), backup)
            with closing(sqlite3.connect(backup)) as saved:
                self.assertEqual(saved.execute("SELECT * FROM evidence").fetchall(),
                                 [("已提交且尚未checkpoint",)])

    def test_accounting_v1_upgrade_keeps_history_cost_basis_and_old_exports(self):
        path = self._accounting_v1()
        old_log = self.directory / "Logs" / "2026-01-01" / "accounting.jsonl"
        old_log.parent.mkdir(parents=True)
        old_log.write_bytes(b"synthetic retained historical ledger\n")
        before = self._snapshot(path)
        original_log = old_log.read_bytes()
        store = AccountingStore(self.directory, clock=lambda: self.now)
        try:
            self.assertEqual(store.summary()["purchaseCopper"], 107)
            self.assertEqual(store.entries()[0]["quantity"], 3)
            after = self._snapshot(path)
            self.assertEqual(after[0], 2)
            for table, rows in before[2].items():
                with self.subTest(table=table):
                    self.assertEqual(after[2][table], rows)
            self.assertEqual(store.observe({"receipts": [_accounting_fixtures.receipt(total=107, qty=3)]}), 0)
            self.assertEqual(store.summary()["purchaseCount"], 1)
        finally:
            store.close()
        self.assertEqual(old_log.read_bytes(), original_log)
        self._assert_backup(path, before)
        reopened = AccountingStore(self.directory, clock=lambda: self.now)
        try:
            self.assertEqual(reopened.summary()["purchaseCopper"], 107)
        finally:
            reopened.close()
        self.assertEqual(len(self._backups(path)), 1)

    def test_accounting_unversioned_existing_tables_are_backed_up_before_upgrade(self):
        path = self._accounting_v1(version=0)
        before = self._snapshot(path)
        store = AccountingStore(self.directory, clock=lambda: self.now)
        try:
            self.assertEqual(store.summary()["purchaseCopper"], 107)
            self.assertEqual(store._db.execute("PRAGMA user_version").fetchone()[0], 2)
        finally:
            store.close()
        self._assert_backup(path, before)

    def test_market_v1_upgrade_keeps_settings_history_and_new_favorite_after_restart(self):
        path = self._market_v1()
        before = self._snapshot(path)
        store = AuctionMarketStore(path)
        self.assertEqual(store.settings(), {"enabled": False, "intervalMinutes": 41})
        self.assertEqual(store.history("fixture-realm|alliance", 3371, now=self.now),
                         [{"at": self.now, "price": 115}])
        after = self._snapshot(path)
        self.assertEqual(after[0], 2)
        for table, rows in before[2].items():
            with self.subTest(table=table):
                self.assertEqual(after[2][table], rows)
        store.set_favorite(3371, "旧库空瓶", True)
        reopened = AuctionMarketStore(path)
        self.assertTrue(reopened.is_favorite(3371))
        favorite = reopened.favorites("fixture-realm|alliance")["items"][0]
        self.assertEqual((favorite["itemId"], favorite["name"], favorite["price"]), (3371, "旧库空瓶", 115))
        self.assertEqual(reopened.settings(), {"enabled": False, "intervalMinutes": 41})
        self._assert_backup(path, before)
        self.assertEqual(len(self._backups(path)), 1)

    def test_backup_publication_failure_blocks_both_migrations_without_schema_changes(self):
        for kind in ("accounting", "market"):
            with self.subTest(store=kind):
                directory = self.directory / kind
                path = self._accounting_v1(directory) if kind == "accounting" else self._market_v1(directory)
                before = self._snapshot(path)
                with patch("data_upgrade.os.rename", side_effect=OSError("synthetic backup publication failure")):
                    with self.assertRaisesRegex(ValueError, "原数据未转换"):
                        if kind == "accounting":
                            AccountingStore(directory, clock=lambda: self.now)
                        else:
                            AuctionMarketStore(path).settings()
                self.assertEqual(self._snapshot(path), before)
                self.assertEqual(self._backups(path), [])

    def test_accounting_sql_migration_failure_rolls_back_and_retains_complete_backup(self):
        path = self._accounting_v1()
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE legacy_dirty_days (marker TEXT)")
            connection.execute("INSERT INTO legacy_dirty_days VALUES ('keep-conflicting-original')")
            connection.commit()
        before = self._snapshot(path)
        with self.assertRaises(sqlite3.OperationalError):
            AccountingStore(self.directory, clock=lambda: self.now)
        self.assertEqual(self._snapshot(path), before)
        self._assert_backup(path, before)

    def test_market_sql_migration_failure_rolls_back_and_retains_complete_backup(self):
        path = self._market_v1()
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE favorites (marker TEXT)")
            connection.execute("INSERT INTO favorites VALUES ('keep-conflicting-original')")
            connection.commit()
        before = self._snapshot(path)
        with self.assertRaises(sqlite3.OperationalError):
            AuctionMarketStore(path).settings()
        self.assertEqual(self._snapshot(path), before)
        self._assert_backup(path, before)

    def test_future_versions_are_preserved_without_backup_or_reset(self):
        for kind in ("accounting", "market"):
            with self.subTest(store=kind):
                directory = self.directory / kind
                path = self._accounting_v1(directory) if kind == "accounting" else self._market_v1(directory)
                with closing(sqlite3.connect(path)) as connection:
                    connection.execute("PRAGMA user_version=999")
                    connection.commit()
                before = self._snapshot(path)
                with self.assertRaises(ValueError):
                    if kind == "accounting":
                        AccountingStore(directory, clock=lambda: self.now)
                    else:
                        AuctionMarketStore(path).settings()
                self.assertEqual(self._snapshot(path), before)
                self.assertEqual(self._backups(path), [])

    def test_new_and_current_databases_do_not_create_upgrade_backups(self):
        accounting_directory = self.directory / "accounting"
        store = AccountingStore(accounting_directory, clock=lambda: self.now)
        try:
            store.observe({"receipts": [_accounting_fixtures.receipt(total=107)]})
        finally:
            store.close()
        path = accounting_directory / "accounting.sqlite3"
        before = self._snapshot(path)
        for _ in range(2):
            reopened = AccountingStore(accounting_directory, clock=lambda: self.now)
            try:
                self.assertEqual(reopened.summary()["purchaseCopper"], 107)
            finally:
                reopened.close()
        self.assertEqual(self._snapshot(path), before)
        self.assertEqual(self._backups(path), [])
        market_path = self.directory / "auction-market.sqlite3"
        market = AuctionMarketStore(market_path)
        market.set_settings(False, 17)
        market.set_favorite(3371, "空瓶", True)
        before = self._snapshot(market_path)
        for _ in range(2):
            reopened = AuctionMarketStore(market_path)
            self.assertEqual(reopened.settings(), {"enabled": False, "intervalMinutes": 17})
            self.assertTrue(reopened.is_favorite(3371))
        self.assertEqual(self._snapshot(market_path), before)
        self.assertEqual(self._backups(market_path), [])

    def test_legacy_config_defaults_do_not_rewrite_rules_or_adjacent_personal_files(self):
        config_path = self.directory / "config.json"
        legacy = {"interval": 57, "budget": 761, "jump_interval": 0,
                  "game_exe": "synthetic/Wow.exe", "rules": [
                      {"itemId": 3371, "buyMax": 91, "buyBatch": 2, "buyCap": 9,
                       "sellMin": 111, "sellFallback": 150, "sellBatch": 3, "maxListed": 6,
                       "enabled": False, "cancelBelow": 17, "cancelUndercut": True}]}
        config_path.write_text(json.dumps(legacy, ensure_ascii=False, indent=3) + "\n", encoding="utf-8-sig")
        journal = {"version": 1, "spent": 17, "buyCount": 2, "bought": {"3371": 2}, "pending": None}
        personal = {
            "names.json": '{"3371":"保留的物品名称"}\n'.encode("utf-8"),
            "journal.json": json.dumps(journal).encode("utf-8"),
            "Logs/2026-01-01/market.jsonl": b'{"price":123}\n',
            "Logs/2026-01-01/events.jsonl": b'{"kind":"synthetic"}\n',
            "history.jsonl": b'{"legacy":true}\n',
        }
        for name, contents in personal.items():
            path = self.directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents)
        before = {name: (self.directory / name).read_bytes() for name in ("config.json", *personal)}
        config = load_config(config_path)
        self.assertEqual((config.interval, config.interval_max, config.budget, config.jump_interval), (57, 57, 761, 0))
        rule = config.rules[0]
        self.assertEqual((rule.itemId, rule.buyMax, rule.buyBatch, rule.buyCap, rule.sellMin,
                          rule.sellFallback, rule.sellBatch, rule.maxListed, rule.enabled),
                         (3371, 91, 2, 9, 111, 150, 3, 6, False))
        self.assertEqual((rule.sellDuration, rule.feeBps, rule.costCopper, rule.buyStages), (24, 500, None, ()))
        self.assertEqual(Ledger(self.directory / "journal.json").state, journal)
        accounting = AccountingStore(self.directory, clock=lambda: self.now)
        try:
            self.assertEqual(accounting.summary()["purchaseCount"], 0)
        finally:
            accounting.close()
        self.assertEqual(AuctionMarketStore(self.directory / "auction-market.sqlite3").settings(),
                         {"enabled": True, "intervalMinutes": 30})
        for name, contents in before.items():
            with self.subTest(file=name):
                self.assertEqual((self.directory / name).read_bytes(), contents)
        self.assertFalse(config_path.with_name("config.json.new").exists())

    def _accounting_v2_without_quarantine(self):
        store = AccountingStore(self.directory, clock=lambda: self.now)
        try:
            store.observe({"receipts": [_accounting_fixtures.receipt(total=107, qty=3)]})
        finally:
            store.close()
        path = self.directory / "accounting.sqlite3"
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("DROP TABLE quarantine")
            connection.commit()
        return path

    def test_legacy_v2_missing_quarantine_is_backed_up_before_structural_upgrade(self):
        path = self._accounting_v2_without_quarantine()
        before = self._snapshot(path)
        self.assertEqual(before[0], 2)
        self.assertNotIn("quarantine", before[2])
        store = AccountingStore(self.directory, clock=lambda: self.now)
        try:
            self.assertEqual(store.summary()["purchaseCopper"], 107)
            after = self._snapshot(path)
            self.assertEqual(after[0], 2)
            self.assertEqual(after[2]["quarantine"], [])
            self.assertEqual({name: rows for name, rows in after[2].items() if name != "quarantine"}, before[2])
            self.assertEqual([row for row in after[1] if row[0] not in
                              {"quarantine", "sqlite_autoindex_quarantine_1"}], before[1])
        finally:
            store.close()
        self._assert_backup(path, before)
        reopened = AccountingStore(self.directory, clock=lambda: self.now)
        try:
            self.assertEqual(reopened.summary()["purchaseCopper"], 107)
        finally:
            reopened.close()
        self.assertEqual(self._snapshot(path), after)
        self.assertEqual(len(self._backups(path)), 1)

    def test_legacy_v2_backup_failure_keeps_missing_table_and_original_records(self):
        path = self._accounting_v2_without_quarantine()
        before = self._snapshot(path)
        with patch("data_upgrade.os.rename", side_effect=OSError("synthetic same-version backup failure")):
            with self.assertRaisesRegex(AccountingError, "原数据未转换"):
                AccountingStore(self.directory, clock=lambda: self.now)
        self.assertEqual(self._snapshot(path), before)
        self.assertNotIn("quarantine", before[2])
        self.assertEqual(self._backups(path), [])


if __name__ == "__main__":
    unittest.main()
