"""Focused history tests. Artifacts remain task-owned for the main agent cleanup."""
import datetime as dt
import json
import os
from pathlib import Path
import threading
import unittest

from unittest.mock import patch
import uuid

from wow_auction.storage.market_history import HistoryStore, load_events, load_history, query_identity


class QueryIdentityTests(unittest.TestCase):
    def test_only_completed_queries_advance_identity(self):
        self.assertEqual(query_identity({"scan": 99}, {"scanSeq": 2, "at": 10}), ("seq", 2))
        self.assertIsNone(query_identity({"scan": 99}, {"scanSeq": 2, "at": 0, "price": 10}))
        self.assertEqual(query_identity({}, {"at": 10}), ("at", 10))
        self.assertEqual(query_identity({"scan": 99}, {}), ("scan", 99))
        for item in ({"at": 0}, {"scanSeq": 0}, {"at": None}, {"scanSeq": False}):
            with self.subTest(item=item):
                self.assertIsNone(query_identity({"scan": 99}, item))

    def test_price_bag_and_other_item_queries_do_not_change_identity(self):
        item = {"id": 3371, "scanSeq": 2, "at": 10, "price": 5, "bag": 1}
        identity = query_identity({"scan": 10}, item)
        self.assertEqual(identity, query_identity({"scan": 999}, {**item, "price": 20, "bag": 0}))
        self.assertNotEqual(identity, query_identity({"scan": 10}, {**item, "scanSeq": 3, "at": 11}))


def market(at, seq=1, **changes):
    row = {"id": 3371, "name": "试剂", "at": at, "scanSeq": seq,
           "price": 1000, "rawPrice": 1, "priceStatus": "valid", "priceSellers": 3,
           "priceQuantity": 51, "effectiveLevel": 2, "filteredLevels": 1,
           "minSellers": 2, "minQuantity": 50, "filterEnabled": True,
           "sellerCountKnown": True, "complete": True, "kind": "item"}
    row.update(changes)
    return row


def snapshot(item, session="test", **changes):
    row = {"session": session, "seq": 1, "scan": item["at"], "items": [item], "events": []}
    row.update(changes)
    return row


class MarketHistoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = Path(os.environ.get("WAA_HISTORY_TEST_ROOT", Path(__file__).parents[1] /
                                  "测试文件夹" / "ux-v3-20261203" / "history"))
        cls.root = base / ("run-" + uuid.uuid4().hex)
        cls.root.mkdir(parents=True)
        (cls.root / "OWNER.txt").write_text("test_market_history.py task-owned artifacts\n", encoding="utf-8")
        cls.start = int(dt.datetime(2026, 12, 2, 23, 59, 58).timestamp())

    def setUp(self):
        self.directory = self.root / self._testMethodName
        self.directory.mkdir()
        self.clock = [self.start]
        self.store = HistoryStore(self.directory, clock=lambda: self.clock[0])

    def read(self, **kwargs):
        return load_history(self.directory, 3371, self.start - 5, self.start + 100, **kwargs)

    def path(self, stream="market", at=None):
        day = dt.datetime.fromtimestamp(self.start if at is None else at).date().isoformat()
        result = self.directory / "Logs" / day / f"{stream}.jsonl"
        result.parent.mkdir(parents=True, exist_ok=True)
        return result

    def test_midnight_uses_local_query_day_and_preserves_same_price(self):
        self.store.snapshot(snapshot(market(self.start)))
        self.clock[0] += 4
        self.store.snapshot(snapshot(market(self.start + 4, 2)))
        self.assertTrue(self.path(at=self.start).exists())
        self.assertTrue(self.path(at=self.start + 4).exists())
        points = self.read()["points"]
        self.assertEqual([(row["at"], row["price"]) for row in points],
                         [(self.start, 1000), (self.start + 4, 1000)])

    def test_refresh_and_inventory_change_do_not_create_queries(self):
        first = snapshot(market(self.start))
        self.assertEqual(self.store.snapshot(first), 1)
        self.assertEqual(self.store.snapshot(first), 0)
        self.assertEqual(self.store.snapshot(snapshot(market(self.start, bag=8), seq=99)), 0)
        self.assertEqual(len(self.read()["points"]), 1)

    def test_two_queries_same_second_are_both_kept(self):
        self.assertEqual(self.store.snapshot(snapshot(market(self.start, 1))), 1)
        self.assertEqual(self.store.snapshot(snapshot(market(self.start, 2))), 1)
        self.assertEqual(len(self.read()["points"]), 2)

    def test_restarted_writer_replay_counts_as_one_query(self):
        self.store.snapshot(snapshot(market(self.start)))
        fresh = HistoryStore(self.directory, clock=lambda: self.start + 1)
        fresh.snapshot(snapshot(market(self.start, bag=9), scan=self.start + 1))
        path = self.path()
        before = path.read_bytes()
        result = self.read(max_points=1)
        self.assertEqual(len(result["points"]), 1)
        self.assertFalse(result["truncated"])
        self.assertEqual(path.read_bytes(), before)

    def test_replay_dedup_preserves_sessions_sequences_and_legacy_rows(self):
        self.store.snapshot(snapshot(market(self.start, 1)))
        fresh = HistoryStore(self.directory, clock=lambda: self.start)
        fresh.snapshot(snapshot(market(self.start, 1)))
        fresh.snapshot(snapshot(market(self.start, 2)))
        fresh.snapshot(snapshot(market(self.start, 1), session="reload"))
        legacy = {**market(self.start), "schema": 2, "itemId": 3371}
        legacy.pop("scanSeq")
        with self.path().open("a", encoding="utf-8") as handle:
            handle.write((json.dumps(legacy) + "\n") * 2)
        self.assertEqual(len(self.read()["points"]), 5)

    def test_replay_dedup_keeps_schema_and_item_boundaries(self):
        common = {**market(self.start), "schema": 2, "session": "test", "itemId": 3371}
        records = [common, {**common, "schema": 1},
                   {**common, "id": 3372, "itemId": 3372}, common]
        self.path().write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
        first = self.read()
        self.assertEqual([point["price"] for point in first["points"]], [1000, None])
        second = load_history(self.directory, 3372, self.start - 1, self.start + 1)
        self.assertEqual(len(second["points"]), 1)
        self.assertEqual(second["points"][0]["itemId"], 3372)

    def test_replay_across_segments_does_not_hide_next_real_query(self):
        first = HistoryStore(self.directory, max_file_bytes=1, clock=lambda: self.start)
        first.snapshot(snapshot(market(self.start, 1)))
        fresh = HistoryStore(self.directory, max_file_bytes=1, clock=lambda: self.start + 1)
        fresh.snapshot(snapshot(market(self.start, 1)))
        fresh.snapshot(snapshot(market(self.start + 1, 2)))
        result = self.read(max_points=2)
        self.assertEqual([point["scanSeq"] for point in result["points"]], [1, 2])
        self.assertFalse(result["truncated"])
        limited = self.read(max_points=1)
        self.assertTrue(limited["truncated"])
        self.assertIn("point_limit", limited["issues"])

    def test_legacy_without_sequence_uses_item_at_not_outer_scan(self):
        item = market(self.start)
        item.pop("scanSeq")
        self.assertEqual(self.store.snapshot(snapshot(item)), 1)
        self.assertEqual(self.store.snapshot(snapshot(item, scan=self.start + 1)), 0)
        item["at"] += 1
        self.assertEqual(self.store.snapshot(snapshot(item)), 1)

    def test_fresh_config_with_zero_query_is_not_market(self):
        self.assertEqual(self.store.snapshot(snapshot(market(0, 0), scan=self.start)), 0)
        legacy = market(0, 0)
        legacy.pop("scanSeq")
        self.assertEqual(self.store.snapshot(snapshot(legacy, scan=self.start)), 0)
        self.assertEqual(self.read()["points"], [])

    def test_new_store_skips_invalidated_sequence_without_query_time(self):
        for scan in (0, self.start):
            fresh = HistoryStore(self.directory, clock=lambda: self.start)
            self.assertEqual(fresh.snapshot(snapshot(market(0, 7), scan=scan)), 0)
        self.assertEqual(self.read()["points"], [])

    def test_readded_invalidated_item_waits_for_real_query_including_unknown(self):
        self.assertEqual(self.store.snapshot(snapshot(market(self.start, 1))), 1)
        self.assertEqual(self.store.snapshot(snapshot(market(self.start), items=[])), 0)
        self.assertEqual(self.store.snapshot(snapshot(market(0, 1), scan=self.start)), 0)
        self.assertEqual(len(self.read()["points"]), 1)
        unknown = snapshot(market(self.start + 1, 2, priceStatus="unknown", complete=False))
        self.assertEqual(self.store.snapshot(unknown), 1)
        self.assertEqual(self.store.snapshot(unknown), 0)
        points = self.read()["points"]
        self.assertEqual([point["at"] for point in points], [self.start, self.start + 1])
        self.assertIsNone(points[-1]["price"])
        self.assertEqual(points[-1]["priceStatus"], "unknown")

    def test_new_session_can_restart_sequence(self):
        self.store.snapshot(snapshot(market(self.start, 1)))
        self.store.snapshot(snapshot(market(self.start + 1, 1), session="reload"))
        self.assertEqual(len(self.read()["points"]), 2)

    def test_plot_uses_filtered_price_and_preserves_raw_lowest(self):
        self.store.snapshot(snapshot(market(self.start)))
        row = self.read()["points"][0]
        self.assertEqual(row["price"], 1000)
        self.assertEqual(row["rawPrice"], 1)
        self.assertTrue(row["valid"])

    def test_invalid_states_are_explicit_gaps(self):
        states = ["empty", "filtered", "unknown", "disabled", "unsupported"]
        for seq, state in enumerate(states, 1):
            self.store.snapshot(snapshot(market(self.start + seq, seq, priceStatus=state, price=0)))
        rows = self.read()["points"]
        self.assertEqual([row["priceStatus"] for row in rows], states)
        self.assertTrue(all(row["price"] is None and not row["valid"] for row in rows))

    def test_valid_requires_complete_real_quote_evidence(self):
        changes = [{"complete": False}, {"price": 0}, {"rawPrice": 0}, {"kind": "unknown"},
                   {"price": True}, {"price": 1.5}, {"price": float("nan")}, {"rawPrice": 1001}]
        for seq, change in enumerate(changes, 1):
            self.store.snapshot(snapshot(market(self.start + seq, seq, **change)))
        self.assertTrue(all(row["price"] is None for row in self.read()["points"]))

    def test_equal_thresholds_are_valid(self):
        self.store.snapshot(snapshot(market(self.start, priceSellers=2, priceQuantity=50)))
        self.assertEqual(self.read()["points"][0]["price"], 1000)

    def test_legacy_thresholds_are_optional_information(self):
        self.store.snapshot(snapshot(market(self.start, minSellers=0, minQuantity=0,
                                            priceSellers=1, priceQuantity=1)))
        item = market(self.start + 1, 2)
        item.pop("minSellers")
        self.store.snapshot(snapshot(item))
        self.assertEqual([row["price"] for row in self.read()["points"]], [1000, 1000])

    def test_seller_quantity_and_filter_flags_do_not_hide_a_complete_quote(self):
        changes = [{"priceSellers": 1}, {"priceQuantity": 49}, {"sellerCountKnown": False},
                   {"filterEnabled": False}, {"minSellers": 1000, "minQuantity": 1000}]
        for seq, change in enumerate(changes, 1):
            self.store.snapshot(snapshot(market(self.start + seq, seq, **change)))
        self.assertEqual([row["price"] for row in self.read()["points"]], [1000] * len(changes))

    def test_old_root_files_are_unchanged_and_not_trusted(self):
        contents = b'{"price":1,"items":[{"id":3371,"price":1}]}\n'
        for name in ("history.jsonl", "events.jsonl"):
            (self.directory / name).write_bytes(contents)
        self.store.snapshot(snapshot(market(self.start)))
        self.store.event("test", {"message": "ok"})
        for name in ("history.jsonl", "events.jsonl"):
            self.assertEqual((self.directory / name).read_bytes(), contents)
        self.assertEqual(len(self.read()["points"]), 1)

    def test_old_shape_inside_daily_file_is_unknown(self):
        row = {"at": self.start, "id": 3371, "price": 1}
        self.path().write_text(json.dumps(row) + "\n", encoding="utf-8")
        self.assertIsNone(self.read()["points"][0]["price"])
        self.assertEqual(self.read()["points"][0]["priceStatus"], "unknown")

    def test_malformed_and_partial_lines_do_not_hide_valid_record(self):
        self.store.snapshot(snapshot(market(self.start)))
        with self.path().open("ab") as handle:
            handle.write(b'broken\n{"at":')
        result = self.read()
        self.assertEqual(len(result["points"]), 1)
        self.assertIn("malformed_line", result["issues"])
        self.assertIn("partial_line", result["issues"])

    def test_append_after_partial_line_rolls_forward_without_overwriting(self):
        self.store.snapshot(snapshot(market(self.start)))
        with self.path().open("ab") as handle:
            handle.write(b'{"unfinished":')
        before = self.path().read_bytes()
        self.store.snapshot(snapshot(market(self.start + 1, 2)))
        self.assertEqual(self.path().read_bytes(), before)
        self.assertEqual(len(self.read()["points"]), 2)

    def test_rollover_keeps_all_segments_even_after_writer_restart(self):
        store = HistoryStore(self.directory, max_file_bytes=1, clock=lambda: self.start)
        for seq in range(1, 13):
            store.snapshot(snapshot(market(self.start, seq)))
            store.event("sample", {"number": seq})
        fresh = HistoryStore(self.directory, max_file_bytes=1, clock=lambda: self.start)
        fresh.snapshot(snapshot(market(self.start, 13)))
        fresh.event("sample", {"number": 13})
        self.assertEqual(len(list(self.path().parent.glob("market*.jsonl"))), 13)
        self.assertEqual(len(self.read()["points"]), 13)
        events = load_events(self.directory, self.start - 1, self.start + 1)["events"]
        self.assertEqual([row["number"] for row in events], list(range(1, 14)))

    def test_events_are_date_scoped_paginated_and_timestamp_is_owned(self):
        for number in range(5):
            self.store.event("message", {"number": number, "at": 0, "type": "forged"})
        self.clock[0] += 4
        self.store.event("nextday", {})
        first = load_events(self.directory, self.start - 1, self.start + 1, limit=2)
        second = load_events(self.directory, self.start - 1, self.start + 1, limit=2,
                             offset=first["next_offset"])
        third = load_events(self.directory, self.start - 1, self.start + 1, limit=2,
                            offset=second["next_offset"])
        self.assertEqual([row["number"] for page in (first, second, third) for row in page["events"]],
                         list(range(5)))
        self.assertTrue(all(row["type"] == "message" for row in first["events"]))
        self.assertIsNone(third["next_offset"])
        self.assertFalse(third["truncated"])

    def test_addon_replay_across_segments_is_deduplicated_before_pagination(self):
        store = HistoryStore(self.directory, max_file_bytes=1, clock=lambda: self.start)
        for seq in (1, 2, 1, 2, 3, 3):
            store.event("addon", {"session": "test", "event": {"seq": seq, "message": "相同文字"}})
        files = list(self.path("events").parent.glob("events*.jsonl"))
        before = {path: path.read_bytes() for path in files}
        first = load_events(self.directory, self.start - 1, self.start + 1, limit=2)
        self.assertEqual([row["event"]["seq"] for row in first["events"]], [1, 2])
        self.assertEqual(first["next_offset"], 2)
        second = load_events(self.directory, self.start - 1, self.start + 1,
                             limit=2, offset=first["next_offset"])
        self.assertEqual([row["event"]["seq"] for row in second["events"]], [3])
        self.assertIsNone(second["next_offset"])
        self.assertFalse(second["truncated"])
        full = load_events(self.directory, self.start - 1, self.start + 1, limit=3)
        self.assertFalse(full["truncated"])
        self.assertIsNone(full["next_offset"])
        self.assertEqual({path: path.read_bytes() for path in files}, before)

    def test_event_replay_identity_preserves_sessions_and_desktop_commands(self):
        for session in ("first", "first", "reload", "reload"):
            self.store.event("addon", {"session": session, "event": {"seq": 1, "message": "相同文字"}})
        for _ in range(2):
            self.store.event("send", {"session": "first", "event": {"seq": 1}, "command": "SCAN"})
        result = load_events(self.directory, self.start - 1, self.start + 1)
        self.assertEqual([(row["type"], row["session"]) for row in result["events"]],
                         [("addon", "first"), ("addon", "reload"), ("send", "first"), ("send", "first")])

    def test_event_rows_without_proven_identity_are_not_merged(self):
        base = {"schema": 2, "at": self.start, "type": "addon", "session": "test", "event": {"seq": 1}}
        variants = [{**base, "schema": 1}, {**base, "session": ""}, {**base, "session": []},
                    {**base, "session": "x" * 129}, {**base, "event": {}},
                    {**base, "event": {"seq": 0}}, {**base, "event": {"seq": True}},
                    {**base, "event": []}, {key: value for key, value in base.items() if key != "session"}]
        rows = [row for variant in variants for row in (variant, variant)]
        self.path("events").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        result = load_events(self.directory, self.start - 1, self.start + 1)
        self.assertEqual(result["events"], rows)

    def test_point_byte_and_file_limits_are_explicit(self):
        store = HistoryStore(self.directory, max_file_bytes=1, clock=lambda: self.start)
        for seq in range(1, 5):
            store.snapshot(snapshot(market(self.start, seq)))
        for kwargs, reason in (({"max_points": 2}, "point_limit"),
                               ({"max_scan_bytes": 10}, "byte_limit"),
                               ({"max_files": 2}, "file_limit")):
            result = self.read(**kwargs)
            self.assertTrue(result["truncated"])
            self.assertIn(reason, result["issues"])

    def test_corrupt_structured_status_does_not_crash_reader(self):
        row = {**market(self.start), "schema": 2, "itemId": 3371, "priceStatus": []}
        self.path().write_text(json.dumps(row) + "\n", encoding="utf-8")
        self.assertIsNone(self.read()["points"][0]["price"])

    def test_record_limit_bounds_many_small_rows(self):
        self.path().write_bytes(b"{}\n" * 5)
        with patch('wow_auction.storage.market_history.MAX_SCAN_RECORDS', 3):
            result = self.read()
        self.assertEqual(result["scanned"], 3)
        self.assertTrue(result["truncated"])
        self.assertIn("record_limit", result["issues"])

    def test_exact_file_size_limit_is_not_a_false_truncation(self):
        self.store.snapshot(snapshot(market(self.start)))
        self.assertFalse(self.read(max_scan_bytes=self.path().stat().st_size)["truncated"])

    def test_newest_caps_latest_appends_without_changing_default(self):
        for seq in range(1, 5):
            self.store.snapshot(snapshot(market(self.start, seq, price=seq * 1000)))
        first = self.read(max_points=2)
        newest = self.read(max_points=2, newest=True)
        self.assertEqual([p["price"] for p in first["points"]], [1000, 2000])
        self.assertEqual([p["price"] for p in newest["points"]], [3000, 4000])
        self.assertEqual(newest["issues"], ["point_limit"])

    def test_newest_deduplicates_latest_copy_before_cap_and_preserves_sessions(self):
        self.store.snapshot(snapshot(market(self.start, 1, price=1000)))
        self.store.snapshot(snapshot(market(self.start, 2, price=2000)))
        replay = HistoryStore(self.directory, clock=lambda: self.start)
        replay.snapshot(snapshot(market(self.start, 1, price=3000)))
        replay.snapshot(snapshot(market(self.start, 1, price=4000), session="other"))
        result = self.read(newest=True, max_points=3)
        self.assertFalse(result["truncated"])
        self.assertEqual([p["price"] for p in result["points"]], [2000, 3000, 4000])

    def test_newest_same_second_queries_preserve_candle_open_and_close(self):
        from wow_auction.ui.auction_market_ui import aggregate_candles
        self.store.snapshot(snapshot(market(self.start, 1, price=1000)))
        self.store.snapshot(snapshot(market(self.start, 2, price=2000)))
        for newest in (False, True):
            result = self.read(newest=newest)
            samples = [(point["at"], point["price"]) for point in result["points"] if point["valid"]]
            candles = aggregate_candles(samples, 60)
            self.assertEqual(len(candles), 1)
            self.assertEqual((candles[0]["open"], candles[0]["close"]), (1000, 2000))
            self.assertEqual(candles[0]["count"], 2)

    def test_newest_sorts_timestamps_without_assuming_append_time_order(self):
        for seq, at in enumerate((self.start + 1, self.start, self.start - 1), 1):
            self.store.snapshot(snapshot(market(at, seq)))
        result = self.read(newest=True)
        self.assertEqual([p["at"] for p in result["points"]], [self.start - 1, self.start, self.start + 1])

    def test_newest_skips_partial_and_bad_utf8_tail_without_losing_valid_points(self):
        self.store.snapshot(snapshot(market(self.start)))
        with self.path().open("ab") as handle:
            handle.write(b'\xff\n{broken}\n{"unfinished":')
        before = self.path().read_bytes()
        result = self.read(newest=True)
        self.assertEqual(len(result["points"]), 1)
        self.assertIn("malformed_line", result["issues"])
        self.assertIn("partial_line", result["issues"])
        self.assertEqual(self.path().read_bytes(), before)

    def test_newest_reassembles_multiblock_lines_and_exact_byte_limit(self):
        row = {**market(self.start), "schema": 2, "itemId": 3371, "padding": "界" * 30000}
        encoded = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        self.path().write_bytes(encoded * 2)
        result = self.read(newest=True, max_scan_bytes=len(encoded) * 2)
        self.assertEqual(len(result["points"]), 2)
        self.assertEqual(result["scanned_bytes"], len(encoded) * 2)
        self.assertFalse(result["truncated"])

    def test_newest_byte_limit_never_interprets_cut_prefix_as_complete_record(self):
        row = {**market(self.start), "schema": 2, "itemId": 3371}
        encoded = (json.dumps(row) + "\n").encode()
        self.path().write_bytes(encoded * 3)
        result = self.read(newest=True, max_scan_bytes=len(encoded) + 10)
        self.assertEqual(len(result["points"]), 1)
        self.assertEqual(result["issues"], ["byte_limit"])
        self.assertEqual(result["scanned_bytes"], len(encoded) + 10)

    def test_newest_oversized_line_is_bounded_and_keeps_already_read_newer_rows(self):
        self.store.snapshot(snapshot(market(self.start)))
        encoded = self.path().read_bytes()
        self.path().write_bytes(b"x" * (300 * 1024) + b"\n" + encoded)
        result = self.read(newest=True)
        self.assertEqual(len(result["points"]), 1)
        self.assertIn("line_limit", result["issues"])
        self.assertLessEqual(result["scanned_bytes"], 320 * 1024)

    def test_newest_record_and_file_limits_prioritize_latest_segments_across_midnight(self):
        store = HistoryStore(self.directory, max_file_bytes=1, clock=lambda: self.start)
        for seq in range(1, 6):
            store.snapshot(snapshot(market(self.start + seq, seq)))
        result = self.read(newest=True, max_files=2)
        self.assertEqual([p["scanSeq"] for p in result["points"]], [4, 5])
        self.assertEqual(result["issues"], ["file_limit"])
        with patch('wow_auction.storage.market_history.MAX_SCAN_RECORDS', 3):
            result = self.read(newest=True)
        self.assertEqual([p["scanSeq"] for p in result["points"]], [3, 4, 5])
        self.assertEqual(result["scanned"], 3)
        self.assertIn("record_limit", result["issues"])

    def test_newest_read_error_preserves_other_segments_and_legacy_remains_untrusted(self):
        store = HistoryStore(self.directory, max_file_bytes=1, clock=lambda: self.start)
        store.snapshot(snapshot(market(self.start, 1)))
        store.snapshot(snapshot(market(self.start, 2)))
        original_open = Path.open

        def broken_latest(path, *args, **kwargs):
            if path.name == "market.0001.jsonl":
                raise OSError("synthetic read failure")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", broken_latest):
            result = self.read(newest=True)
        self.assertEqual(len(result["points"]), 1)
        self.assertIn("read_error", result["issues"])
        self.path().write_text(json.dumps({"at": self.start, "id": 3371, "price": 10}) + "\n", encoding="utf-8")
        result = self.read(newest=True)
        self.assertTrue(any(point["price"] is None for point in result["points"]))

    def test_newest_order_requires_boolean(self):
        with self.assertRaises(ValueError):
            self.read(newest=1)

    def test_concurrent_snapshot_calls_deduplicate(self):
        counts = []
        threads = [threading.Thread(target=lambda: counts.append(self.store.snapshot(
                    snapshot(market(self.start))))) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sum(counts), 1)
        self.assertEqual(len(self.read()["points"]), 1)

    def test_window_and_rule_caps(self):
        with self.assertRaises(ValueError):
            load_history(self.directory, 3371, self.start, self.start + 86401)
        with self.assertRaises(ValueError):
            load_history(self.directory, 3371, float("nan"), self.start)
        with self.assertRaises(ValueError):
            self.store.snapshot({"items": [market(self.start)] * 121, "stateComplete": False})

    def test_proven_seller_lower_bound_survives_storage_and_read(self):
        row = market(self.start, sellerCountKnown=False, priceSellers=0,
                     priceSellersLowerBound=2, priceQuantity=50)
        self.store.snapshot(snapshot(row))
        point = self.read()["points"][0]
        self.assertTrue(point["valid"])
        self.assertEqual(point["price"], 1000)
        self.assertFalse(point["sellerCountKnown"])
        self.assertEqual(point["priceSellers"], 0)
        self.assertEqual(point["priceSellersLowerBound"], 2)

    def test_unproven_seller_bounds_do_not_change_real_quote_prices(self):
        from wow_auction.storage.market_history import _point
        for lower in (None, -1, True, 1, 51, "2"):
            with self.subTest(lower=lower):
                row = market(self.start, sellerCountKnown=False, priceSellers=0,
                             priceSellersLowerBound=lower, priceQuantity=50)
                self.assertEqual(_point(row, self.start)["price"], 1000)
        row = market(self.start, priceSellers=3, priceSellersLowerBound=4)
        self.assertEqual(_point(row, self.start)["price"], 1000)
        row = market(self.start, priceSellers=3, priceQuantity=2, priceSellersLowerBound=1,
                     minSellers=1, minQuantity=1)
        self.assertEqual(_point(row, self.start)["price"], 1000)

    def test_unknown_status_never_becomes_price_when_seller_information_changes(self):
        from wow_auction.storage.market_history import _point
        row = market(self.start, sellerCountKnown=False, minSellers=0, priceSellers=0, priceStatus="unknown")
        self.assertFalse(_point(row, self.start)["valid"])
        row["priceSellersLowerBound"] = 0
        self.assertFalse(_point(row, self.start)["valid"])
        row["priceStatus"] = "valid"
        self.assertTrue(_point(row, self.start)["valid"])

    def test_failed_append_is_retryable(self):
        original = self.store._append
        def fail(*args):
            raise OSError("injected write failure")
        self.store._append = fail
        with self.assertRaises(OSError):
            self.store.snapshot(snapshot(market(self.start)))
        self.store._append = original
        self.assertEqual(self.store.snapshot(snapshot(market(self.start))), 1)

    def test_batch_shares_one_writer_per_segment_and_preserves_order_across_days(self):
        rows = [market(self.start, id=n) for n in range(1, 121)]
        rows.extend([market(self.start + 5, id=121), market(self.start, id=122)])
        with patch.object(self.store, "_open_segment", wraps=self.store._open_segment) as opened:
            self.assertEqual(self.store.snapshot(snapshot(rows[0], items=rows)), 122)
            self.assertEqual(opened.call_count, 3)
        self.assertEqual([json.loads(line)["itemId"] for line in self.path().read_bytes().splitlines()],
                         [*range(1, 121), 122])
        self.assertEqual(json.loads(self.path(at=self.start + 5).read_bytes())["itemId"], 121)

    def test_journal_event_batch_is_ordered_and_scoped_without_deduplicating_commands(self):
        from tests.journal_fixtures import make_journal
        journal = make_journal(history=self.store)
        frame = snapshot(market(0), events=[{"seq": i} for i in (3, 1, 2, 2)])
        with patch.object(self.store, "_open_segment", wraps=self.store._open_segment) as opened:
            journal.snapshot(frame)
            journal.snapshot(frame)
            opened.assert_called_once()
        journal.snapshot({**frame, "session": "next", "events": [{"seq": 1}]})
        journal.event("command", {})
        journal.event("command", {})
        rows = [json.loads(line) for line in self.path("events").read_bytes().splitlines()]
        self.assertEqual([(r["session"], r["event"]["seq"]) for r in rows[:4]],
                         [("test", 1), ("test", 2), ("test", 3), ("next", 1)])
        self.assertEqual([r["type"] for r in rows[4:]], ["command", "command"])

    def test_short_write_in_batch_retries_only_unwritten_rows_in_new_segment(self):
        rows = [market(self.start, id=n) for n in (1, 2, 3)]
        value = snapshot(rows[0], items=rows)
        original = self.store._open_segment
        handles = []
        def short_write(*args):
            handle, size = original(*args)
            handles.append(handle)
            write = handle.write
            handle.write = lambda data: write(data[:7] if handle.tell() else data)
            return handle, size
        with patch.object(self.store, "_open_segment", side_effect=short_write):
            with self.assertRaises(OSError):
                self.store.snapshot(value)
        self.assertTrue(handles[0].closed)
        partial = self.path().read_bytes()
        self.assertEqual(json.loads(partial.splitlines()[0])["itemId"], 1)
        self.assertEqual(self.store.snapshot(value), 2)
        self.assertEqual(self.path().read_bytes(), partial)
        remaining = self.path().with_name("market.0001.jsonl").read_bytes()
        self.assertEqual([json.loads(line)["itemId"] for line in remaining.splitlines()], [2, 3])


if __name__ == "__main__":
    unittest.main()
