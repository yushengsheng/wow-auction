"""Transfer only synthetic, isolated application stores."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
import warnings
import zipfile

from tests.test_accounting import receipt
from wow_auction.config import Config, load_config, save_config
from wow_auction.data_transfer import TransferError, export_data, import_data, validate_archive
from wow_auction.mailbox_service import load_rules, save_rules
from wow_auction.storage.abnormal_orders import AbnormalOrders
from wow_auction.storage.accounting import AccountingStore
from wow_auction.storage.auction_market import AuctionMarketStore
from wow_auction.storage.mailbox_profit import MailProfitStore
from wow_auction.storage.run_ledger import Ledger


class DataTransferTests(unittest.TestCase):
    def setUp(self):
        base = Path(os.environ.get("WAA_TRANSFER_TEST_ROOT") or os.environ.get("WAA_UPGRADE_TEST_ROOT")
                    or Path(__file__).resolve().parents[1] / "测试文件夹" / "data-transfer")
        base.mkdir(parents=True, exist_ok=True)
        folder = tempfile.TemporaryDirectory(prefix="transfer-", dir=base)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "OWNER.txt").write_text("test_data_transfer.py synthetic fixtures", encoding="utf-8")
        temporary = patch.object(tempfile, "tempdir", str(self.root))
        temporary.start()
        self.addCleanup(temporary.stop)
        self.source = self.root / "便携版 #1" / "data"
        self.target = self.root / "安装版" / "data"
        self.archive = self.root / "资料 副本.zip"
        self.source.mkdir(parents=True)
        self.target.mkdir(parents=True)

    def test_round_trip_business_data_and_machine_local_settings(self):
        config = Config(budget=121, game_exe="source-game.exe", daily_restart=True, auto_reentry=True,
                        daily_restart_time="05:25", auto_pickup=True, pickup_quantity=42)
        save_config(self.source / "config.json", config)
        rules = [{"itemId": 3371, "quantity": 7, "enabled": True}]
        save_rules(self.source / "mailbox.json", rules)
        ledger = dict(Ledger.empty(), spent=100, buyCount=3, bought={"3371": 3})
        (self.source / "journal.json").write_text(json.dumps(ledger), encoding="utf-8")
        (self.source / "names.json").write_text('{"3371": "空瓶"}', encoding="utf-8")
        with closing(AccountingStore(self.source)) as store:
            store.observe({"receipts": [receipt()]})
        MailProfitStore(self.source / "mailbox-profit.sqlite3").record_purchases([receipt()])
        AbnormalOrders(self.source / "abnormal-orders.sqlite3").ingest([receipt(action="unresolved")])
        market = AuctionMarketStore(self.source / "auction-market.sqlite3")
        market.set_settings(False, 47)
        market.set_favorite(3371, "空瓶", True)
        market.set_blocked(3372, "铅瓶", True)
        market.commit_snapshot(scan_id="s1", market_key="sample", market_label="模拟", observed_at=time.time(),
                               items=[{"itemId": 3371, "name": "空瓶", "price": 19}], row_count=1)
        save_config(self.target / "config.json", Config(game_exe="local-game.exe"))
        caches = ("guardian-state.json", "bridge-cache.json", "mailbox-state.json")
        for directory in (self.source, self.target):
            for name in caches:
                (directory / name).write_bytes(b"runtime data")
            (directory / "Logs").mkdir(exist_ok=True)
            (directory / "Logs" / "trace").write_bytes(b"log")
            (directory / "unknown").write_bytes(b"extra")
        export_data(self.source, self.archive)
        with zipfile.ZipFile(self.archive) as archive:
            self.assertEqual(set(archive.namelist()),
                {"manifest.json", "config.json", "journal.json", "names.json", "mailbox.json",
                 "accounting.sqlite3", "mailbox-profit.sqlite3", "abnormal-orders.sqlite3", "auction-market.sqlite3"})
            self.assertNotIn("game_exe", json.loads(archive.read("config.json")))
        validate_archive(self.archive)
        import_data(self.target, self.archive)
        self.assertEqual(load_config(self.target / "config.json").to_dict(),
                         {**config.to_dict(), "game_exe": "local-game.exe"})
        self.assertEqual(load_config(self.source / "config.json"), config)
        self.assertEqual(load_rules(self.target / "mailbox.json"), rules)
        self.assertEqual(Ledger(self.target / "journal.json").state, ledger)
        self.assertEqual((self.source / "names.json").read_bytes(), (self.target / "names.json").read_bytes())
        with closing(AccountingStore(self.target)) as store:
            self.assertEqual(store.summary()["purchaseCopper"], 100)
        self.assertEqual(MailProfitStore(self.target / "mailbox-profit.sqlite3").summary()["profitCopper"], -100)
        self.assertEqual(AbnormalOrders(self.target / "abnormal-orders.sqlite3").pending()[0]["actionId"], "unresolved")
        market = AuctionMarketStore(self.target / "auction-market.sqlite3")
        self.assertTrue(market.is_favorite(3371))
        self.assertTrue(market.is_blocked(3372))
        self.assertEqual(market.settings(), {"enabled": False, "intervalMinutes": 47})
        self.assertEqual(market.favorites("sample")["items"][0]["price"], 19)
        self.assertTrue(all(not (self.target / name).exists() for name in caches))
        self.assertEqual((self.target / "unknown").read_bytes(), b"extra")
        self.assertEqual((self.target / "Logs" / "trace").read_bytes(), b"log")
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_committed_wal_page_is_included_without_sidecars(self):
        path = self.source / "auction-market.sqlite3"
        AuctionMarketStore(path).settings()
        with closing(sqlite3.connect(path, isolation_level=None)) as writer:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            writer.execute("INSERT INTO favorites VALUES (42, '样本')")
            self.assertGreater((self.source / (path.name + "-wal")).stat().st_size, 0)
            export_data(self.source, self.archive)
        import_data(self.target, self.archive)
        self.assertTrue(AuctionMarketStore(self.target / path.name).is_favorite(42))
        with zipfile.ZipFile(self.archive) as archive:
            self.assertEqual(set(archive.namelist()), {"manifest.json", "config.json", path.name})

    def test_missing_settings_export_empty_rules_and_replace_absent_stores(self):
        save_config(self.target / "config.json", Config())
        for name in ("accounting.sqlite3", "accounting.sqlite3-wal", "accounting.sqlite3-shm",
                     "accounting.sqlite3-journal", "journal.json", "mailbox.json"):
            (self.target / name).write_bytes(b"stale")
        export_data(self.source, self.archive)
        import_data(self.target, self.archive)
        self.assertEqual(load_config(self.target / "config.json"), Config(rules=(), budget=0))
        self.assertEqual(list(self.target.iterdir()), [self.target / "config.json"])
        self.assertEqual(list(self.source.iterdir()), [])

    def test_only_stage_inside_data_without_touching_old_temporary_directories(self):
        old = self.target / ".wow-import-other"
        old.mkdir()
        (old / "keep").write_bytes(b"unrelated")
        (self.target / "config.json").write_bytes(b"broken")
        save_config(self.source / "config.json", Config(budget=234))
        export_data(self.source, self.archive)
        with patch("wow_auction.data_transfer.tempfile.mkdtemp", wraps=tempfile.mkdtemp) as temporary:
            import_data(self.target, self.archive)
        self.assertEqual(temporary.call_args.kwargs["dir"], self.target)
        self.assertEqual({path.name for path in self.target.iterdir()}, {"config.json", old.name})
        self.assertEqual((old / "keep").read_bytes(), b"unrelated")
        self.assertEqual(load_config(self.target / "config.json"), Config(budget=234))
        for destination in (self.target / "export.zip", old / "export.zip"):
            with self.assertRaises(TransferError):
                export_data(self.target, destination)
            self.assertFalse(destination.exists())

    def _alter(self, name, data, *, checksum=True):
        export_data(self.source, self.archive)
        with zipfile.ZipFile(self.archive) as archive:
            values = {name: archive.read(name) for name in archive.namelist()}
        values[name] = data
        if checksum:
            manifest = json.loads(values["manifest.json"])
            manifest["files"][name] = hashlib.sha256(data).hexdigest()
            values["manifest.json"] = json.dumps(manifest)
        with zipfile.ZipFile(self.archive, "w") as archive:
            for name, value in values.items():
                archive.writestr(name, value)

    def _assert_rejected(self):
        before = {path.name: path.read_bytes() for path in self.target.iterdir()}
        with self.assertRaises(TransferError):
            validate_archive(self.archive)
        with self.assertRaises(TransferError):
            import_data(self.target, self.archive)
        self.assertEqual({path.name: path.read_bytes() for path in self.target.iterdir()}, before)
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_reject_unknown_paths_duplicates_and_malformed_payloads_before_overwrite(self):
        save_config(self.target / "config.json", Config(budget=38))
        for name, data in (("../escape", b"outside"), ("sub/name", b"outside"), ("config.json:stream", b"x"),
                           ("guardian-state.json", b"{}"), ("names.json", b'{"1":"a","1":"b"}'),
                           ("journal.json", b"{}"), ("mailbox.json", b"{}"),
                           ("config.json", b'{"budget":1,"rules":[],"game_exe":"external.exe"}'),
                           ("abnormal-orders.sqlite3", b"invalid")):
            with self.subTest(name=name):
                self._alter(name, data)
                self._assert_rejected()
        self.assertFalse((self.target.parent / "escape").exists())
        self._alter("config.json", b'{"budget":5,"rules":[]}', checksum=False)
        self._assert_rejected()
        export_data(self.source, self.archive)
        with warnings.catch_warnings(), zipfile.ZipFile(self.archive, "a") as archive:
            warnings.simplefilter("ignore", UserWarning)
            archive.writestr("config.json", b"{}")
        self._assert_rejected()
        self.archive.write_bytes(b"incomplete")
        self._assert_rejected()

    def test_reject_modified_database_schema_and_inconsistent_rows_even_with_valid_checksum(self):
        fixture = self.root / "fixture.sqlite3"
        AuctionMarketStore(fixture).settings()
        with closing(sqlite3.connect(fixture, isolation_level=None)) as db:
            db.execute("CREATE TRIGGER extra AFTER INSERT ON favorites BEGIN DELETE FROM settings; END")
        self._alter("auction-market.sqlite3", fixture.read_bytes())
        self._assert_rejected()
        with closing(sqlite3.connect(fixture, isolation_level=None)) as db:
            db.execute("DROP TRIGGER extra")
            db.execute("INSERT INTO prices VALUES (123, 'sample', 1, 1, 50, 2)")
        self._alter("auction-market.sqlite3", fixture.read_bytes())
        self._assert_rejected()

    def test_export_failure_preserves_existing_archive_and_rejects_hardlinks(self):
        self.archive.write_bytes(b"previous")
        (self.source / "accounting.sqlite3-wal").write_bytes(b"orphan")
        with self.assertRaises(TransferError):
            export_data(self.source, self.archive)
        self.assertEqual(self.archive.read_bytes(), b"previous")
        (self.source / "accounting.sqlite3-wal").rename(self.source / "orphan")
        (self.source / "mailbox.json").write_bytes(b"invalid")
        with self.assertRaises(TransferError):
            export_data(self.source, self.archive)
        self.assertEqual(self.archive.read_bytes(), b"previous")
        (self.source / "mailbox.json").write_bytes(b'{"version":1,"rules":[]}')
        export_data(self.source, self.archive)
        external = self.root / "external"
        external.write_bytes(b"external")
        os.link(external, self.target / "mailbox.json")
        with self.assertRaises(TransferError):
            import_data(self.target, self.archive)
        self.assertEqual(external.read_bytes(), b"external")
        self.assertEqual(list(self.target.iterdir()), [self.target / "mailbox.json"])

    def test_install_failure_rolls_back_all_files_and_caches(self):
        save_rules(self.source / "mailbox.json", [])
        save_config(self.source / "config.json", Config(budget=999))
        save_config(self.target / "config.json", Config(budget=55))
        for name in ("journal.json", "bridge-cache.json", "accounting.sqlite3", "accounting.sqlite3-wal"):
            (self.target / name).write_bytes(b"old")
        before = {path.name: path.read_bytes() for path in self.target.iterdir()}
        export_data(self.source, self.archive)
        replace = os.replace

        def fail(source, destination):
            if destination == self.target / "mailbox.json":
                raise PermissionError()
            replace(source, destination)

        with patch("wow_auction.data_transfer.os.replace", side_effect=fail), self.assertRaises(TransferError) as error:
            import_data(self.target, self.archive)
        self.assertTrue(error.exception.safe_to_reopen)
        self.assertEqual({path.name: path.read_bytes() for path in self.target.iterdir()}, before)
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_interrupted_rollback_preserves_the_last_original(self):
        save_rules(self.source / "mailbox.json", [])
        save_config(self.target / "config.json", Config(budget=123))
        export_data(self.source, self.archive)
        replace = os.replace

        def locked(source, destination):
            if destination == self.target / "mailbox.json" or source.parent.name == "old":
                raise PermissionError()
            replace(source, destination)

        with patch("wow_auction.data_transfer.os.replace", side_effect=locked), \
                self.assertRaisesRegex(TransferError, "请保留") as error:
            import_data(self.target, self.archive)
        self.assertFalse(error.exception.safe_to_reopen)
        recovery, = self.target.glob(".wow-import-*/old/config.json")
        self.assertEqual(load_config(recovery), Config(budget=123))
