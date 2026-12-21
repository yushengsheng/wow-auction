"""Isolated trade-log fixtures; never opens the live accounting database."""
import datetime as dt
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch
import uuid

from wow_auction.storage.accounting import AccountingStore
from wow_auction.storage.trade_log import TradeLogError, format_trade_entry, format_operation_entry, load_trade_log


NOW = dt.datetime(2026, 12, 4, 12, 30, 45).timestamp()
DAY = "2026-12-04"


def entry(kind="purchase", quantity=2, total=40, **extra):
    return {"schema": 2, "kind": kind, "at": NOW, "day": DAY, "itemId": 3371,
            "quantity": quantity, "costCopper": total if kind == "purchase" else None,
            "grossCopper": total if kind == "sale" else 0, **extra}


class TradeLogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = Path(os.environ.get("WAA_TRADE_LOG_TEST_ROOT", Path(__file__).parents[1] /
                    "测试文件夹" / "v053-20261204" / "tradelog"))
        cls.root = base / ("run-" + uuid.uuid4().hex)
        cls.root.mkdir(parents=True)
        (cls.root / "OWNER.txt").write_text("test_trade_log.py task-owned fixtures\n", encoding="utf-8")
        print("TRADE_LOG_TEST_RUN=" + str(cls.root))

    def setUp(self):
        self.directory = self.root / self._testMethodName

    def database(self, rows=(), version=2):
        self.directory.mkdir()
        connection = sqlite3.connect(self.directory / "accounting.sqlite3")
        connection.execute("CREATE TABLE entries(id INTEGER PRIMARY KEY, kind TEXT, item_id INTEGER, day TEXT, body TEXT)")
        connection.execute(f"PRAGMA user_version={version}")
        for row in rows:
            self.insert(connection, row)
        connection.commit()
        connection.close()

    @staticmethod
    def insert(connection, row):
        connection.execute("INSERT INTO entries(kind,item_id,day,body) VALUES(?,?,?,?)",
                           (row["kind"], row["itemId"], row["day"], json.dumps(row)))

    def test_missing_database_does_not_create_directory(self):
        page = load_trade_log(self.directory)
        self.assertEqual(page, {"available": False, "rows": [], "next_before_id": None,
                                "latest_id": 0, "has_more": False})
        self.assertFalse(self.directory.exists())

    def test_unknown_schema_is_unavailable_without_change(self):
        self.database([entry()], version=999)
        path = self.directory / "accounting.sqlite3"
        before = path.read_bytes()
        self.assertFalse(load_trade_log(self.directory)["available"])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual([p.name for p in self.directory.iterdir()], ["accounting.sqlite3"])

    def test_old_supported_schema_is_readable(self):
        self.database([entry(schema=1)], version=1)
        self.assertEqual(load_trade_log(self.directory)["rows"][0]["schema"], 1)

    def test_empty_supported_database_is_available(self):
        self.database()
        page = load_trade_log(self.directory, after_id=0)
        self.assertTrue(page["available"])
        self.assertEqual((page["rows"], page["latest_id"], page["has_more"]), ([], 0, False))

    def test_latest_page_filters_nontrades_and_returns_ascending_ids(self):
        self.database([entry("purchase"), entry("listing"), entry("sale"),
                       entry("sale_review"), entry("cancel"), entry("diagnostic"), entry("purchase")])
        page = load_trade_log(self.directory, DAY, limit=2)
        self.assertEqual([row["id"] for row in page["rows"]], [3, 7])
        self.assertEqual((page["next_before_id"], page["latest_id"], page["has_more"]), (3, 7, True))

    def test_older_pages_have_no_duplicates_or_omissions(self):
        self.database([entry() for _ in range(7)])
        pages, cursor = [], None
        while True:
            page = load_trade_log(self.directory, before_id=cursor, limit=3)
            pages.append([row["id"] for row in page["rows"]])
            cursor = page["next_before_id"]
            if not page["has_more"]:
                break
        self.assertEqual(pages, [[5, 6, 7], [2, 3, 4], [1]])

    def test_incremental_backlog_advances_only_to_delivered_id(self):
        self.database([entry() for _ in range(8)])
        cursor, seen = 1, []
        while True:
            page = load_trade_log(self.directory, after_id=cursor, limit=3)
            seen.extend(row["id"] for row in page["rows"])
            cursor = page["latest_id"]
            if not page["has_more"]:
                break
        self.assertEqual(seen, list(range(2, 9)))
        empty = load_trade_log(self.directory, after_id=cursor)
        self.assertEqual((empty["rows"], empty["latest_id"], empty["has_more"]), ([], 8, False))

    def test_date_filter_applies_to_both_cursor_directions(self):
        self.database([entry(day="2026-12-03"), entry(), entry(day="2026-12-03"), entry()])
        self.assertEqual([r["id"] for r in load_trade_log(self.directory, DAY)["rows"]], [2, 4])
        self.assertEqual([r["id"] for r in load_trade_log(self.directory, DAY, before_id=4)["rows"]], [2])
        self.assertEqual([r["id"] for r in load_trade_log(self.directory, DAY, after_id=2)["rows"]], [4])
        self.assertEqual(load_trade_log(self.directory, "2026-12-01")["rows"], [])

    def test_default_latest_page_is_bounded_to_200(self):
        self.database([entry() for _ in range(205)])
        page = load_trade_log(self.directory)
        self.assertEqual(len(page["rows"]), 200)
        self.assertEqual((page["rows"][0]["id"], page["latest_id"], page["has_more"]), (6, 205, True))

    def test_run_scope_excludes_start_and_includes_end(self):
        self.database([entry() for _ in range(7)])
        page = load_trade_log(self.directory, min_id=2, max_id=5)
        self.assertEqual([row["id"] for row in page["rows"]], [3, 4, 5])
        self.assertEqual((page["next_before_id"], page["latest_id"], page["has_more"]), (3, 5, False))
        self.assertEqual([row["id"] for row in load_trade_log(self.directory, min_id=5)["rows"]], [6, 7])

    def test_run_scope_stays_fixed_while_paging_older_and_newer(self):
        self.database([entry() for _ in range(9)])
        older, before = [], None
        while True:
            page = load_trade_log(self.directory, min_id=2, max_id=7, before_id=before, limit=2)
            older.append([row["id"] for row in page["rows"]])
            before = page["next_before_id"]
            if not page["has_more"]:
                break
        self.assertEqual(older, [[6, 7], [4, 5], [3]])
        newer, after = [], 0
        while True:
            page = load_trade_log(self.directory, min_id=2, max_id=7, after_id=after, limit=2)
            newer.extend(row["id"] for row in page["rows"])
            after = page["latest_id"]
            if not page["has_more"]:
                break
        self.assertEqual(newer, [3, 4, 5, 6, 7])
        empty = load_trade_log(self.directory, min_id=2, max_id=7, after_id=after)
        self.assertEqual((empty["rows"], empty["latest_id"], empty["has_more"]), ([], 7, False))

    def test_scope_intersects_date_and_cursors_outside_it(self):
        self.database([entry(), entry(), entry(day="2026-12-03"), entry(), entry()])
        page = load_trade_log(self.directory, DAY, min_id=1, max_id=4, before_id=99)
        self.assertEqual([row["id"] for row in page["rows"]], [2, 4])
        self.assertFalse(page["has_more"])
        self.assertEqual(load_trade_log(self.directory, min_id=2, max_id=4, before_id=2)["rows"], [])
        self.assertEqual(load_trade_log(self.directory, min_id=2, max_id=4, after_id=99)["rows"], [])

    def test_equal_scope_bounds_are_available_empty(self):
        self.database([entry()])
        for boundary in (0, 1, 2**63 - 1):
            with self.subTest(boundary=boundary):
                page = load_trade_log(self.directory, min_id=boundary, max_id=boundary)
                self.assertTrue(page["available"])
                self.assertEqual(page["rows"], [])
                self.assertFalse(page["has_more"])

    def test_invalid_parameters_are_rejected_before_read(self):
        cases = [{"limit": value} for value in (0, -1, 1001, True, 1.5, "2")]
        cases += [{"before_id": value} for value in (0, -1, True, 2**63, "2")]
        cases += [{"after_id": value} for value in (-1, True, 2**63, 1.5)]
        cases += [{"min_id": value} for value in (-1, True, 2**63, 1.5, "0", None)]
        cases += [{"max_id": value} for value in (-1, True, 2**63, 1.5, "2 OR 1=1")]
        cases += [{"min_id": 3, "max_id": 2}]
        cases += [{"day": value} for value in ("20261204", "2026-12-32", "2026-12-04' OR 1=1", 5)]
        cases += [{"before_id": 2, "after_id": 0}]
        for parameters in cases:
            with self.subTest(parameters=parameters), self.assertRaises(TradeLogError):
                load_trade_log(self.directory, **parameters)
        self.assertFalse(self.directory.exists())

    def test_read_only_connection_cannot_mutate_database(self):
        self.database([entry()])
        original = sqlite3.connect
        calls = []

        def connect(*args, **kwargs):
            calls.append((args, kwargs))
            connection = original(*args, **kwargs)
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("DELETE FROM entries")
            connection.rollback()
            return connection

        before = (self.directory / "accounting.sqlite3").read_bytes()
        with patch('wow_auction.storage.trade_log.sqlite3.connect', side_effect=connect):
            self.assertEqual(len(load_trade_log(self.directory)["rows"]), 1)
        self.assertIn("?mode=ro", calls[0][0][0])
        self.assertTrue(calls[0][1]["uri"])
        self.assertEqual((self.directory / "accounting.sqlite3").read_bytes(), before)

    def test_corrupt_database_raises_distinct_error(self):
        self.directory.mkdir()
        (self.directory / "accounting.sqlite3").write_bytes(b"not a database")
        with self.assertRaises(TradeLogError):
            load_trade_log(self.directory)

    def test_missing_entries_in_supported_database_is_error(self):
        self.directory.mkdir()
        with closing(sqlite3.connect(self.directory / "accounting.sqlite3")) as connection:
            connection.execute("PRAGMA user_version=2")
        with self.assertRaises(TradeLogError):
            load_trade_log(self.directory)

    def test_invalid_json_or_mismatched_body_is_error(self):
        self.database([entry()])
        variants = ["broken", "[]", json.dumps(entry("sale")), json.dumps(entry(itemId=99)),
                    json.dumps(entry(day="2026-12-03")), json.dumps(entry(quantity=0)),
                    json.dumps(entry(costCopper=None)), json.dumps(entry(at=float("nan")))]
        for body in variants:
            with self.subTest(body=body):
                with closing(sqlite3.connect(self.directory / "accounting.sqlite3")) as connection:
                    connection.execute("UPDATE entries SET body=?", (body,))
                    connection.commit()
                with self.assertRaises(TradeLogError):
                    load_trade_log(self.directory)

    def test_canonical_database_id_cannot_be_overridden_by_body(self):
        self.database([entry(id=999)])
        self.assertEqual(load_trade_log(self.directory)["rows"][0]["id"], 1)

    def test_real_accounting_receipts_only_emit_purchase_and_confirmed_sale(self):
        store = AccountingStore(self.directory, clock=lambda: NOW)
        try:
            receipt = {"sourceSession": "test:log", "actionId": "buy1", "kind": "buy",
                       "status": "confirmed", "itemId": 3371, "qty": 3, "total": 100,
                       "price": 34, "auctionId": 0, "at": int(NOW)}
            listing = {**receipt, "actionId": "post1", "kind": "sell", "total": 0,
                       "price": 60, "auctionId": 123}
            store.observe({"receipts": [receipt, listing]})
            self.assertEqual([r["kind"] for r in load_trade_log(self.directory)["rows"]], ["purchase"])
            store.observe({"ownedComplete": True, "owned": [{"auctionId": 123, "itemId": 3371,
                          "quantity": 2, "totalPrice": 120, "status": 1}]})
            rows = load_trade_log(self.directory)["rows"]
            self.assertEqual([r["kind"] for r in rows], ["purchase", "sale"])
            self.assertIn("均价约 33.33铜 合计 100铜", format_trade_entry(rows[0]))
            self.assertIn("×2 单价 60铜 合计 120铜", format_trade_entry(rows[1]))
        finally:
            store.close()

    def test_operation_view_includes_listing_and_cancel_but_excludes_diagnostics(self):
        self.database([entry("purchase"), entry("listing", grossCopper=40), entry("diagnostic"), entry("cancel"),
                       entry("sale_review"), entry("sale")])
        before = (self.directory / "accounting.sqlite3").read_bytes()
        page = load_trade_log(self.directory, include_operations=True, limit=2)
        self.assertEqual([r["id"] for r in page["rows"]], [4, 6])
        older = load_trade_log(self.directory, include_operations=True, before_id=4, limit=2)
        self.assertEqual([r["kind"] for r in older["rows"]], ["purchase", "listing"])
        newer = load_trade_log(self.directory, include_operations=True, after_id=2, min_id=1, max_id=4)
        self.assertEqual([r["id"] for r in newer["rows"]], [4])
        self.assertEqual((self.directory / "accounting.sqlite3").read_bytes(), before)

    def test_real_confirmed_listing_is_visible_without_waiting_for_sale(self):
        store = AccountingStore(self.directory, clock=lambda: NOW + 10)
        receipt = {"sourceSession": "test:operation", "actionId": "post1", "kind": "sell", "status": "confirmed",
                   "itemId": 3371, "qty": 3, "total": 0, "price": 60, "auctionId": 123, "at": int(NOW)}
        try:
            store.observe({"receipts": [receipt]})
            store.observe({"receipts": [receipt]})
            rows = load_trade_log(self.directory, include_operations=True)["rows"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(format_operation_entry(rows[0], {3371: "空瓶"}),
                "2026-12-04 12:30:45 挂单 空瓶(3371) ×3 单价 60铜 合计 180铜")
        finally:
            store.close()


class TradeLogFormatTests(unittest.TestCase):
    def test_operation_cancel_has_no_invented_price_and_unknown_quantity_is_explicit(self):
        text = format_operation_entry(entry("cancel", quantity=2), {3371: "空瓶"})
        self.assertEqual(text, "2026-12-04 12:30:45 撤单 空瓶(3371) ×2")
        self.assertIn("数量待核对", format_operation_entry(entry("cancel", quantity=0)))

    def test_operation_view_rejects_diagnostics_and_invalid_receipt_time(self):
        for row in (entry("diagnostic"), entry("sale_review"), entry("listing", evidenceAt=0)):
            with self.subTest(row=row), self.assertRaises(TradeLogError):
                format_operation_entry(row)
    def test_integral_purchase_price_and_exact_total(self):
        self.assertEqual(format_trade_entry(entry(), {3371: "空瓶"}),
                         "2026-12-04 12:30:45 买入 空瓶(3371) ×2 单价 20铜 合计 40铜")

    def test_sale_uses_gross_not_cost_or_net_income(self):
        row = entry("sale", 3, 12345, costCopper=9000, netProfitCopper=2728, feeCopper=617)
        text = format_trade_entry(row, {"3371": "空瓶"}, lambda value: f"{value}c")
        self.assertIn("卖出 空瓶(3371) ×3 单价 4115c 合计 12345c", text)

    def test_nonintegral_average_never_claims_rounded_integer_unit_price(self):
        text = format_trade_entry(entry(quantity=3, total=100))
        self.assertIn("均价约 33.33铜 合计 100铜", text)
        self.assertNotIn("单价", text)

    def test_fractional_average_rounds_half_up_without_float(self):
        self.assertIn("均价约 1.13铜", format_trade_entry(entry(quantity=8, total=9)))
        self.assertIn("均价约 333333333333333.33铜 合计 1000000000000000铜",
                      format_trade_entry(entry(quantity=3, total=10**15)))

    def test_resolver_unknown_name_and_newlines(self):
        self.assertIn("空 瓶(3371)", format_trade_entry(entry(), lambda item: "空\n瓶"))
        self.assertIn("未知物品(3371)", format_trade_entry(entry(), {}))
        text = format_trade_entry(entry(), {3371: "空\x00\x1b\r\n\t\u202e瓶"})
        self.assertIn("空 瓶(3371)", text)
        self.assertTrue(all(c.isprintable() for c in text))

    def test_invalid_or_nontrade_entry_does_not_format(self):
        for row in (entry("listing"), entry("cancel"), entry("sale_review"),
                    entry(quantity=True), entry(quantity=0), entry(costCopper=1.5),
                    entry(costCopper=0), entry(at=True), entry(at=10**15), entry(at=10**999)):
            with self.subTest(row=row), self.assertRaises(TradeLogError):
                format_trade_entry(row)


if __name__ == "__main__":
    unittest.main()
