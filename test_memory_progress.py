"""Bounded reload discovery must make progress without trusting heap copies."""
import struct
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from memory_bridge import MemoryBridgeError, MemoryReader, decode_envelope
import test_desktop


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
        self.patch = patch("memory_bridge.CHUNK", VirtualMemory.chunk)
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
            self.assertEqual(old_candidate["value"]["session"], "old-session")
            result, _ = self.attempt(memory, exclude_session="old-session")
            if result is not None:
                self.assertEqual(result["address"], fresh["address"])
                return
        self.fail("the frozen old-frame probe repeatedly erased passive recovery progress")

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
