"""Move only synthetic portable data; never package, launch, or read user data."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time
import unittest
from unittest.mock import patch
import uuid

from wow_auction import desktop, paths
from wow_auction.storage.accounting import AccountingStore
from wow_auction.storage.auction_market import AuctionMarketStore
from wow_auction.desktop import Config, Ledger, ProtocolClient, Rule, ValidationError, load_config, save_config
from tests.test_accounting import receipt
from tests.test_desktop import FakeBridge
from tests.test_run_counter_recovery import HISTORY, current


ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = Path(os.environ.get("WAA_PORTABLE_TEST_ROOT", ROOT / "测试文件夹" / "portable-data-move"))
STALE_GAME_EXE = r"Z:\synthetic-missing-old-pc\Wow.exe"
MARKET_KEY = "synthetic-portable-realm|alliance"


class PortableDataMoveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = Path(os.environ.get("WAA_UPGRADE_TEST_ROOT", FIXTURE_ROOT)).resolve()
        if not base.is_relative_to((ROOT / "测试文件夹").resolve()):
            raise RuntimeError("Migration fixtures must stay inside this project's 测试文件夹")
        for path in (base, *base.parents):
            if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
                raise RuntimeError("Migration fixture root must not be redirected")
            if path == ROOT:
                break
        cls.root = base / ("move-" + uuid.uuid4().hex)
        cls.root.mkdir(parents=True)
        (cls.root / "OWNER.txt").write_text(
            "test_portable_data_move.py synthetic fixtures; no user data; retain for root-agent cleanup\n",
            encoding="utf-8")
        print("PORTABLE_DATA_MOVE_RUN=" + cls.root.name)

    def frozen_data_root(self, directory):
        with patch.object(sys, "frozen", True, create=True), \
                patch.object(sys, "executable", str(directory / "WoWAuctionAssist.exe")):
            root = paths.data_root()
        self.assertEqual(root, directory / "data")
        return root

    def setUp(self):
        self.directory = self.root / self._testMethodName
        self.source = self.frozen_data_root(self.directory / "旧电脑 中文目录" / "拍卖助手")
        self.destination = self.frozen_data_root(self.directory / "新电脑 不同目录" / "拍卖助手")
        self.now = time.time()

    def test_frozen_start_ignores_old_root_and_keeps_two_copies_independent(self):
        portable = self.source.parent
        portable.mkdir(parents=True)
        (portable / "config.json").write_bytes(b"invalid legacy configuration")
        (portable / "journal.json").write_bytes(b"invalid legacy ledger")
        previous = self.tree_bytes(portable)
        installed = self.frozen_data_root(self.directory / "安装目录")
        installed.mkdir(parents=True)
        save_config(installed / "config.json", Config(budget=345))
        Ledger(installed / "journal.json")._save({**Ledger.empty(), "spent": 42})

        for root, spent in ((self.source, 0), (installed, 42)):
            with self.subTest(folder=root.parent.name), patch.object(sys, "frozen", True, create=True), \
                    patch.object(sys, "executable", str(root.parent / "WoWAuctionAssist.exe")), \
                    patch.object(desktop, "ROOT", root), patch.object(desktop, "load_config", wraps=load_config) as load, \
                    redirect_stdout(io.StringIO()) as output:
                self.assertEqual(desktop.main(["--journal-state"]), 0)
                load.assert_called_once_with(root / "config.json")
                self.assertEqual(json.loads(output.getvalue())["spent"], spent)
        self.assertEqual(self.tree_bytes(portable), previous)
        self.assertEqual(load_config(installed / "config.json").budget, 345)

    def tree_bytes(self, directory):
        result = {}
        for path in directory.rglob("*"):
            self.assertFalse(path.is_symlink())
            if hasattr(path, "is_junction"):
                self.assertFalse(path.is_junction())
            if path.is_file():
                result[path.relative_to(directory).as_posix()] = path.read_bytes()
        return result

    def write_source(self, *, with_scope=False):
        self.source.mkdir(parents=True)
        config = Config(game_exe=STALE_GAME_EXE, budget=12345, jump_interval=0,
                        rules=(Rule(3372, buyMax=91, costCopper=41),))
        save_config(self.source / "config.json", config)
        names = {"3372": "合成迁移物品", "3371": "合成保留名称"}
        (self.source / "names.json").write_text(
            json.dumps(names, ensure_ascii=False) + "\n", encoding="utf-8")
        logs = self.source / "Logs" / "2026-12-08"
        logs.mkdir(parents=True)
        (logs / "events.jsonl").write_text(
            '{"kind":"synthetic-portable-event","message":"迁移前日志"}\n', encoding="utf-8")
        (self.source / "history.jsonl").write_text(
            '{"kind":"synthetic-portable-history","itemId":3372,"price":41}\n', encoding="utf-8")
        backup = self.source / "备份"
        backup.mkdir()
        (backup / "config.json").write_bytes((self.source / "config.json").read_bytes())

        book = Ledger(self.source / "journal.json")
        book._save({**Ledger.empty(), **HISTORY, "bought": dict(HISTORY["bought"])})
        if with_scope:
            book.accept_start(current(runId="old-pc-run", runStartRequest="old-pc-start"), "old-pc-start")

        store = AccountingStore(self.source, clock=lambda: self.now)
        try:
            self.assertEqual(store.observe({"receipts": [
                receipt(action="portable-purchase", item=3372, qty=3, total=123, price=41)
            ]}), 1)
            expected_accounting = (store.summary(), store.entries())
        finally:
            store.close()

        market = AuctionMarketStore(self.source / "auction-market.sqlite3")
        market.set_settings(False, 45)
        market.set_favorite(3372, names["3372"], True)
        market.commit_snapshot(scan_id="synthetic-portable-capture", market_key=MARKET_KEY,
                               market_label="合成迁移市场", observed_at=self.now,
                               items=[{"itemId": 3372, "name": names["3372"], "price": 82}],
                               row_count=1, now=self.now)
        expected_market = (market.settings(), market.favorites(MARKET_KEY),
                           market.history(MARKET_KEY, 3372, now=self.now))
        # AuctionMarketStore closes each connection inside its public operations.
        self.assertEqual(list(self.source.rglob("*-wal")), [])
        self.assertEqual(list(self.source.rglob("*-shm")), [])
        return config, expected_accounting, expected_market

    def copy_closed_source(self):
        original = self.tree_bytes(self.source)
        shutil.copytree(self.source, self.destination)
        self.assertEqual(self.tree_bytes(self.destination), original)
        return original

    @staticmethod
    def database_contents(path):
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            return tuple(connection.iterdump())
        finally:
            connection.close()

    def assert_preserved(self, original, accounting_expected, market_expected):
        self.assertEqual(self.tree_bytes(self.source), original)
        moved = self.tree_bytes(self.destination)
        self.assertEqual(set(moved), set(original))
        self.assertEqual({key: value for key, value in moved.items() if key != "journal.json"},
                         {key: value for key, value in original.items() if key != "journal.json"})
        database_names = ("accounting.sqlite3", "auction-market.sqlite3")
        expected_databases = {name: self.database_contents(self.source / name) for name in database_names}

        accounting = AccountingStore(self.destination, clock=lambda: self.now)
        try:
            self.assertEqual((accounting.summary(), accounting.entries()), accounting_expected)
            self.assertEqual(accounting.summary()["purchaseCopper"], 123)
        finally:
            accounting.close()
        market = AuctionMarketStore(self.destination / "auction-market.sqlite3")
        self.assertEqual((market.settings(), market.favorites(MARKET_KEY),
                          market.history(MARKET_KEY, 3372, now=self.now)), market_expected)
        self.assertEqual(self.tree_bytes(self.source), original)
        for name in database_names:
            with self.subTest(database=name):
                self.assertEqual(self.database_contents(self.destination / name), expected_databases[name])
        # Opening existing stores may advance SQLite's file-header change counter.
        allowed_changes = {"journal.json", *database_names}
        self.assertEqual({key: value for key, value in self.tree_bytes(self.destination).items()
                          if key not in allowed_changes},
                         {key: value for key, value in original.items() if key not in allowed_changes})

    def start_from_destination(self, config):
        book = Ledger(self.destination / "journal.json")
        bridge = FakeBridge([
            current(1, running=False, runId="old-game-record", runStartRequest="old-game-start",
                    spent=4, buyCount=1, bought=1, session="new-pc-session"),
            current(2, ack="moved-start", runId="moved-run", runStartRequest="moved-start",
                    spent=4, buyCount=1, bought=1, session="new-pc-session"),
        ])
        result = ProtocolClient(bridge, ledger=book).command("START", config, request_id="moved-start")
        self.assertEqual(bridge.commands, ["WAA1|moved-start|START"])
        self.assertEqual(bridge.actions, 0)
        self.assertEqual({key: book.state[key] for key in HISTORY}, HISTORY)
        self.assertEqual(book.state["counterScope"]["runId"], "moved-run")
        return result

    def test_unscoped_history_moves_and_starts_with_source_bytes_preserved(self):
        expected_config, accounting_expected, market_expected = self.write_source()
        original = self.copy_closed_source()
        moved_config = load_config(self.destination / "config.json")
        self.assertEqual(moved_config, expected_config)
        self.assertEqual(moved_config.game_exe, STALE_GAME_EXE)
        result = self.start_from_destination(moved_config)

        reloaded = Ledger(self.destination / "journal.json")
        reloaded.check_run(result)
        for changes in ({"spent": 3}, {"buyCount": 0}, {"bought": 0}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                reloaded.check_run(current(3, runId="moved-run", runStartRequest="moved-start",
                                           session="new-pc-reloaded-session", **changes))
        self.assert_preserved(original, accounting_expected, market_expected)

    def test_existing_scope_moves_but_requires_new_start_for_lower_game_counters(self):
        expected_config, accounting_expected, market_expected = self.write_source(with_scope=True)
        original = self.copy_closed_source()
        moved = Ledger(self.destination / "journal.json")
        before = (self.destination / "journal.json").read_bytes()
        with self.assertRaises(ValidationError):
            moved.check_run(current(2, runId="old-pc-run", runStartRequest="old-pc-start",
                                    session="new-pc-session", spent=4, buyCount=1, bought=1))
        self.assertEqual((self.destination / "journal.json").read_bytes(), before)

        self.start_from_destination(load_config(self.destination / "config.json"))
        reopened = Ledger(self.destination / "journal.json")
        self.assertEqual(reopened.state["counterScope"]["startRequest"], "moved-start")
        self.assertEqual(load_config(self.destination / "config.json"), expected_config)
        self.assert_preserved(original, accounting_expected, market_expected)

    def test_unmatched_start_receipt_cannot_replace_moved_scope_or_change_existing_files(self):
        _, accounting_expected, market_expected = self.write_source(with_scope=True)
        original = self.copy_closed_source()
        before = (self.destination / "journal.json").read_bytes()
        moved = Ledger(self.destination / "journal.json")
        bridge = FakeBridge([
            current(1, running=False, runId="old-pc-run", runStartRequest="old-pc-start"),
            current(2, ack="moved-start", runId="unrelated-run", runStartRequest="unrelated-start"),
        ])
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge, ledger=moved).command("START", request_id="moved-start")
        self.assertEqual((self.destination / "journal.json").read_bytes(), before)
        self.assertEqual(Ledger(self.destination / "journal.json").state["counterScope"]["runId"], "old-pc-run")
        self.assertEqual((bridge.commands, bridge.actions), (["WAA1|moved-start|START"], 0))
        self.assert_preserved(original, accounting_expected, market_expected)


if __name__ == "__main__":
    unittest.main()
