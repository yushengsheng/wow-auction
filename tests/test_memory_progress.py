"""Bounded reload discovery must make progress without trusting heap copies."""
import struct
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wow_auction.bridge.memory_bridge import MemoryBridgeError, MemoryReader, decode_envelope
import tests.test_desktop as test_desktop


class VirtualMemory:
    chunk = 4096
    base = 0x10000

    def __init__(self, chunks=32):
        self.data = bytearray(chunks * self.chunk)
        self.reads = []
        self.budget_failures = 0
        self.reader = object.__new__(MemoryReader)
        self.reader.identity = "fixture-process-one"
        self.reader.addresses, self.reader.regions = [], []
        self.reader.anchor, self.reader.last_stats = None, {}
        self.reader.check_stop, self.reader._save_cache = Mock(), Mock()
        self.reader._query, self.reader._read = self.query, self.read

    def query(self, address):
        if address < self.base:
            return SimpleNamespace(BaseAddress=0, RegionSize=self.base, State=0, Type=0, Protect=0)
        if address < self.base + len(self.data):
            return SimpleNamespace(BaseAddress=self.base, RegionSize=len(self.data),
                                   State=0x1000, Type=0x20000, Protect=0x04)
        return None

    def read(self, address, size, budget):
        if time.monotonic() >= budget["deadline"] or budget["bytes"] + size > budget["limit"]:
            self.budget_failures += 1
            raise MemoryBridgeError("fixture bounded read")
        budget["bytes"] += size
        self.reads.append((address, size))
        offset = address - self.base
        if offset < 0 or offset + size > len(self.data):
            return b""
        return bytes(self.data[offset:offset + size])

    def put(self, address, data):
        offset = address - self.base
        self.data[offset:offset + len(data)] = data

    def frame(self, session, index, *, seq=7, body_address=None):
        start = self.base + index * self.chunk
        table, array, begin, end = start + 128, start + 256, start + 512, start + 768
        body = start + 1024 if body_address is None else body_address - 24
        value = test_desktop.snapshot(seq, session=session)
        value["telemetry"].update(publishedAt=seq, anchor={
            "format": "WAA2_ANCHOR_4", "slots": 4, "tableAddress": f"table: 0x{table:08x}",
            "beginMarker": "WAA2_SLOT_BEGIN|" + session, "endMarker": "WAA2_SLOT_END|" + session})
        raw = test_desktop.MemoryEnvelopeTests().frame(**value)
        header, slots = bytearray(128), bytearray(256)
        struct.pack_into("<Q", header, 24, array)
        for slot, pointer in ((0, begin), (1, body), (3, end)):
            struct.pack_into("<Q", slots, slot * 16, pointer)
            struct.pack_into("<I", slots, slot * 16 + 8, 4)
        struct.pack_into("<d", slots, 32, float(seq))
        struct.pack_into("<I", slots, 40, 3)
        self.put(table, header)
        self.put(array, slots)
        for pointer, content in ((begin, ("WAA2_SLOT_BEGIN|" + session).encode()),
                                 (end, ("WAA2_SLOT_END|" + session).encode()), (body, raw)):
            string = bytearray(24) + content
            struct.pack_into("<Q", string, 16, len(content))
            self.put(pointer, string)
        frame = decode_envelope(raw)
        frame.update(address=body + 24, region=(self.base, len(self.data)))
        return frame

    def bind(self, frame):
        budget = {"bytes": 0, "limit": 1024 * 1024, "deadline": float("inf")}
        self.reader.anchor = self.reader._learn_anchor(frame, budget)
        if self.reader.anchor is None:
            raise AssertionError("virtual anchor fixture is invalid")
        self.reader.addresses = [frame["address"]]
        self.reader.regions = [frame["region"]]
        self.reads.clear()


class PassiveDiscoveryProgressTests(unittest.TestCase):
    def setUp(self):
        self.patch = patch('wow_auction.bridge.memory_bridge.CHUNK', VirtualMemory.chunk)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def attempt(self, memory, **kwargs):
        options = {"rebind": True, "discover": True, "require_anchor": True,
                   "seconds": 1, "byte_limit": 4 * memory.chunk, **kwargs}
        memory.reads.clear()
        try:
            result = memory.reader.find(**options)
        except MemoryBridgeError:
            result = None
        self.assertLessEqual(memory.reader.last_stats["bytes"], options["byte_limit"])
        return result, [address for address, size in memory.reads if size >= memory.chunk]

    def eventually_find(self, memory, **kwargs):
        all_scans = []
        for _ in range(24):
            result, scanned = self.attempt(memory, **kwargs)
            all_scans.extend(scanned)
            if result is not None:
                self.assertTrue(memory.reader.last_stats["anchor"])
                return result, all_scans
        self.fail(f"bounded recovery never reached a valid later anchor; scanned {len(set(all_scans))} chunks")

    def test_full_discovery_advances_past_each_small_budget(self):
        memory = VirtualMemory()
        fresh = memory.frame("new-session", 23)
        result, scans = self.eventually_find(memory)
        self.assertEqual(result["address"], fresh["address"])
        self.assertGreater(len(set(scans)), 4)

    def test_frozen_anchor_cached_region_also_advances_past_its_prefix(self):
        memory = VirtualMemory()
        old = memory.frame("old-session", 0)
        fresh = memory.frame("new-session", 23)
        memory.bind(old)
        result, scans = self.eventually_find(memory, exclude_session="old-session")
        self.assertEqual(result["value"]["session"], "new-session")
        self.assertEqual(result["address"], fresh["address"])
        self.assertGreater(len(set(scans)), 4)

    def test_frame_magic_split_at_budget_boundary_is_not_skipped(self):
        memory = VirtualMemory()
        fresh = memory.frame("split-session", 23, body_address=memory.base + 4 * memory.chunk - 5)
        result, _ = self.eventually_find(memory)
        self.assertEqual(result["address"], fresh["address"])
        self.assertEqual(result["value"]["session"], "split-session")

    def test_budget_exhausted_during_candidate_validation_retries_that_candidate(self):
        memory = VirtualMemory()
        fresh = memory.frame("new-session", 2)
        result, _ = self.attempt(memory)
        self.assertIsNone(result)
        self.assertGreater(memory.budget_failures, 0)
        result, _ = self.eventually_find(memory)
        self.assertEqual(result["address"], fresh["address"])

    def test_found_heap_copy_cannot_bypass_current_anchor_validation(self):
        memory = VirtualMemory()
        fresh = memory.frame("new-session", 23)
        table = memory.reader._anchor_hint(fresh)[0]
        memory.put(table + 24, bytes(8))
        for _ in range(24):
            result, _ = self.attempt(memory)
            self.assertIsNone(result)

    def test_unbindable_heap_copy_does_not_pin_cursor_before_live_session(self):
        memory = VirtualMemory()
        stale = memory.frame("stale-session", 5)
        stale_table = memory.reader._anchor_hint(stale)[0]
        memory.put(stale_table + 24, bytes(8))
        fresh = memory.frame("new-session", 23)
        result, _ = self.eventually_find(memory)
        self.assertEqual(result["address"], fresh["address"])

    def test_frozen_candidate_probe_between_attempts_does_not_erase_progress(self):
        memory = VirtualMemory()
        old = memory.frame("old-session", 0)
        fresh = memory.frame("new-session", 23)
        memory.bind(old)
        for _ in range(24):
            old_candidate, _ = self.attempt(memory)
            # A probe may itself complete passive recovery as frame sizes and
            # candidate-validation costs change; only a verified live anchor wins.
            if old_candidate is not None and old_candidate["value"]["session"] == "new-session":
                self.assertEqual(old_candidate["address"], fresh["address"])
                self.assertTrue(memory.reader.last_stats["anchor"])
                return
            self.assertEqual(old_candidate["value"]["session"], "old-session")
            result, _ = self.attempt(memory, exclude_session="old-session")
            if result is not None:
                self.assertEqual(result["address"], fresh["address"])
                return
        self.fail("the frozen old-frame probe repeatedly erased passive recovery progress")

    def test_multiple_frozen_sessions_do_not_hide_a_later_live_anchor(self):
        memory = VirtualMemory()
        old = memory.frame("frozen-a", 0)
        memory.frame("frozen-b", 2)
        fresh = memory.frame("live-session", 23)
        memory.bind(old)
        candidate, _ = self.eventually_find(memory, exclude_session="frozen-a")
        self.assertEqual(candidate["value"]["session"], "frozen-b")
        # Two cached frames plus the live anchor need room for full envelope
        # validation; each pass still covers far less than the 32-chunk map.
        result, _ = self.eventually_find(memory, exclude_sessions={"frozen-a", "frozen-b"},
                                       byte_limit=5 * memory.chunk)
        self.assertEqual(result["address"], fresh["address"])

    def test_explicit_exclusions_are_combined_with_unreadable_current_anchor(self):
        memory = VirtualMemory()
        old_a = memory.frame("frozen-a", 0)
        old_b = memory.frame("frozen-b", 2)
        current = memory.frame("unreadable-current", 4)
        fresh = memory.frame("live-session", 23)
        memory.bind(current)
        memory.reader.addresses.extend([old_a["address"], old_b["address"]])
        memory.put(memory.reader.anchor["table"] + 24, bytes(8))
        result, _ = self.eventually_find(memory, exclude_session="frozen-a", exclude_sessions=("frozen-b",),
                                         byte_limit=8 * memory.chunk)
        self.assertEqual(result["address"], fresh["address"])

    def test_exclusion_order_does_not_restart_bounded_scan_progress(self):
        memory = VirtualMemory()
        fresh = memory.frame("live-session", 23)
        all_scans = []
        for attempt in range(24):
            sessions = ("frozen-a", "frozen-b") if attempt % 2 else ("frozen-b", "frozen-a")
            result, scans = self.attempt(memory, exclude_sessions=sessions)
            all_scans.extend(scans)
            if result is not None:
                self.assertEqual(result["address"], fresh["address"])
                self.assertGreater(len(set(all_scans)), 4)
                break
        else:
            self.fail("reordered exclusions restarted discovery before the live session")

    def test_exclusion_collection_is_validated_before_reading(self):
        cases = (
            {"exclude_sessions": "old"}, {"exclude_sessions": b"old"},
            {"exclude_sessions": 3}, {"exclude_sessions": [None]},
            {"exclude_sessions": [""]}, {"exclude_sessions": ["x" * 129]},
            {"exclude_sessions": ["旧会话"]}, {"exclude_session": "旧会话"},
            {"exclude_sessions": [str(value) for value in range(33)]},
            {"exclude_sessions": ("old" for _ in range(33))},
            {"exclude_session": "extra", "exclude_sessions": [str(value) for value in range(32)]},
            {"exclude_sessions": (), "rebind": False},
        )
        for index, options in enumerate(cases):
            with self.subTest(case=index):
                memory = VirtualMemory()
                with self.assertRaises(MemoryBridgeError):
                    memory.reader.find(**{"rebind": True, **options})
                self.assertEqual(memory.reads, [])

    def test_valid_bounded_iterables_do_not_persist_exclusions(self):
        for collection in (list, tuple, set, frozenset, iter):
            with self.subTest(collection=collection.__name__):
                memory = VirtualMemory()
                expected = memory.frame("live-session", 0)
                sessions = [str(value) for value in range(32)]
                result = memory.reader.find(rebind=True, discover=True, require_anchor=True,
                                            exclude_sessions=collection(sessions))
                self.assertEqual(result["address"], expected["address"])
                self.assertFalse(hasattr(memory.reader, "exclude_sessions"))

    def test_stale_watermarks_reach_live_anchor_across_bounded_requests(self):
        memory = VirtualMemory(chunks=128)
        frozen = [memory.frame(f"frozen-{index}", index * 2) for index in range(6)]
        fresh = memory.frame("live-session", 100)
        memory.bind(frozen[0])
        watermarks, seen, all_scans = {}, [], []
        for request in range(32):
            excluded = set()
            for _ in range(2):
                result, scans = self.attempt(memory, stale_sessions=dict(watermarks),
                    exclude_sessions=excluded, byte_limit=16 * memory.chunk)
                all_scans.extend(scans)
                if result is None:
                    continue
                session = result['value']['session']
                if session == 'live-session':
                    self.assertEqual(result['address'], fresh['address'])
                    self.assertEqual(len(watermarks), 6)
                    self.assertGreater(request, 0)
                    self.assertGreater(len(set(all_scans)), 16)
                    return
                self.assertNotIn(session, seen)
                seen.append(session)
                # The bridge records this after a bounded wait finds no newer frame.
                watermarks[session] = (result['value']['seq'], result['published'])
                excluded.add(session)
        self.fail('cross-request recovery did not reach the later live anchor')

    def test_stale_session_can_publish_past_its_watermark_and_reconnect(self):
        memory = VirtualMemory()
        before = memory.frame('temporarily-paused', 0)
        memory.bind(before)
        options = {'rebind': True, 'discover': True, 'require_anchor': True, 'cache_only': True,
                   'stale_sessions': {'temporarily-paused': (before['value']['seq'], before['published'])}}
        with self.assertRaises(MemoryBridgeError):
            memory.reader.find(**options)
        current = memory.frame('temporarily-paused', 0, seq=8)
        result = memory.reader.find(**options)
        self.assertEqual(result['value']['seq'], current['value']['seq'])
        self.assertTrue(memory.reader.last_stats['anchor'])

    def test_stale_watermark_requires_both_sequence_and_time_to_advance(self):
        for mark in ((8, 7), (7, 8)):
            with self.subTest(mark=mark):
                memory = VirtualMemory()
                current = memory.frame('paused-session', 0, seq=8)
                memory.bind(current)
                with self.assertRaises(MemoryBridgeError):
                    memory.reader.find(rebind=True, discover=True, require_anchor=True, cache_only=True,
                                       stale_sessions={'paused-session': mark})

    def test_stale_watermarks_validate_bounds_before_reading(self):
        invalid = [[], 'session', {'': (1, 1)}, {'旧会话': (1, 1)}, {'x' * 129: (1, 1)},
                   {1: (1, 1)}, {'session': 1}, {'session': (1,)}, {'session': (1, 1, 1)},
                   {str(index): (1, 1) for index in range(129)}]
        invalid.extend({'session': (seq, 1)} for seq in (True, 0, -1, 1.0, 2**53 + 1))
        invalid.extend({'session': (1, published)} for published in
                       (True, -1, float('nan'), float('inf'), 10**15, 10**1000, '1'))
        for index, marks in enumerate(invalid):
            with self.subTest(case=index):
                memory = VirtualMemory()
                with self.assertRaises(MemoryBridgeError):
                    memory.reader.find(rebind=True, stale_sessions=marks)
                self.assertEqual(memory.reads, [])
        memory = VirtualMemory()
        with self.assertRaises(MemoryBridgeError):
            memory.reader.find(stale_sessions={})
        expected = memory.frame('live-session', 0)
        result = memory.reader.find(rebind=True, discover=True, require_anchor=True,
                                    stale_sessions={str(index): [2**53, 0] for index in range(128)})
        self.assertEqual(result['address'], expected['address'])

    def test_stale_watermark_order_preserves_progress_and_changes_reset_it(self):
        memory = VirtualMemory()
        marks = {'first': (7, 7), 'second': (8, 8)}
        _, first = self.attempt(memory, stale_sessions=marks)
        _, second = self.attempt(memory, stale_sessions=dict(reversed(tuple(marks.items()))))
        self.assertNotEqual(first[0], second[0])
        marks['first'] = (8, 8)
        _, restarted = self.attempt(memory, stale_sessions=marks)
        self.assertEqual(restarted[0], first[0])

    def test_process_identity_or_excluded_session_change_restarts_progress(self):
        for change in ("identity", "exclude_session"):
            with self.subTest(change=change):
                memory = VirtualMemory()
                options = {"exclude_session": "old-one"}
                _, first = self.attempt(memory, **options)
                _, second = self.attempt(memory, **options)
                self.assertNotEqual(first[0], second[0])
                if change == "identity":
                    memory.reader.identity = "fixture-process-two"
                else:
                    options["exclude_session"] = "old-two"
                _, restarted = self.attempt(memory, **options)
                self.assertEqual(restarted[0], first[0])

    def test_nonce_command_lookup_does_not_inherit_passive_scan_progress(self):
        memory = VirtualMemory()
        self.attempt(memory)
        _, first = self.attempt(memory, receiver_nonce="b" * 32)
        _, second = self.attempt(memory, receiver_nonce="b" * 32)
        self.assertEqual(first, second)
        self.assertEqual(first[0], memory.base)


if __name__ == "__main__":
    unittest.main()
