"""Distinguish normal publication waits from broken anchors; bounded cache I/O."""
import copy
import struct
import unittest
from unittest.mock import Mock, patch

import tests.test_desktop as test_desktop
from wow_auction.bridge.memory_bridge import MemoryBridgeError, MemoryFramePending, MemoryReader


class PublicationStateTests(unittest.TestCase):
    def reader(self):
        reader, frame, budget, segments = test_desktop.MemoryEnvelopeTests().anchor_reader()
        reader.anchor = reader._learn_anchor(frame, budget)
        return reader, frame, segments

    def test_same_frame_is_waiting_not_an_unreadable_anchor(self):
        reader, frame, _ = self.reader()
        with self.assertRaises(MemoryFramePending):
            reader.find(require_anchor=True, minimum=frame, cache_only=True)
        self.assertEqual(reader.last_stats['status'], 'frame_pending')
        self.assertEqual(reader.last_stats['regions'], 0)

    def test_publish_in_progress_never_accepts_previous_payload(self):
        reader, _, segments = self.reader()
        struct.pack_into('<d', segments[0x2000], 32, 8.0)
        with self.assertRaises(MemoryFramePending):
            reader.find(require_anchor=True, cache_only=True)
        self.assertEqual(reader.last_stats['status'], 'frame_pending')

    def test_unreadable_anchor_is_not_normal_publication_wait(self):
        reader, _, segments = self.reader()
        segments.pop(0x1000)
        with self.assertRaises(MemoryBridgeError) as raised:
            reader.find(require_anchor=True, cache_only=True)
        self.assertNotIsInstance(raised.exception, MemoryFramePending)
        self.assertEqual(reader.last_stats['status'], 'anchor_unavailable')

    def test_reclaimed_payload_during_publication_waits_for_current_frame(self):
        for stage in ('string_header', 'envelope'):
            with self.subTest(stage=stage):
                reader, frame, segments = self.reader()
                reader.addresses = [frame['address']]
                value = copy.deepcopy(frame['value'])
                value['seq'] += 1
                value['telemetry']['frameSeq'] += 1
                value['telemetry']['publishedAt'] += 1
                raw = test_desktop.MemoryEnvelopeTests().frame(**value)
                body = bytearray(24) + raw
                struct.pack_into('<Q', body, 16, len(raw))
                original_read = reader._read
                trigger = 0x5000 if stage == 'string_header' else frame['address']
                switched = False

                def publish_then_collect(address, size, budget):
                    nonlocal switched
                    if address == trigger and not switched:
                        switched = True
                        segments[0x7000] = body
                        struct.pack_into('<Q', segments[0x2000], 16, 0x7000)
                        struct.pack_into('<d', segments[0x2000], 32, float(value['seq']))
                        del segments[0x5000]
                    return original_read(address, size, budget)

                reader._read = publish_then_collect
                reader._candidate = Mock(wraps=reader._candidate)
                with self.assertRaises(MemoryFramePending):
                    reader.find(require_anchor=True, minimum=frame, cache_only=True)
                self.assertEqual(reader.last_stats['status'], 'frame_pending')
                self.assertEqual(reader.last_stats['regions'], 0)
                self.assertEqual(reader._candidate.call_count, 0 if stage == 'string_header' else 1)
                reader._save_cache.assert_not_called()
                current = reader.find(require_anchor=True, minimum=frame, cache_only=True)
                self.assertEqual(current['value']['seq'], value['seq'])
                self.assertEqual(current['address'], 0x7000 + 24)
                self.assertTrue(reader.last_stats['anchor'])

    def test_stable_invalid_payload_remains_unavailable_without_heap_fallback(self):
        for damage in ('pointer', 'envelope'):
            with self.subTest(damage=damage):
                reader, frame, segments = self.reader()
                reader.addresses = [frame['address']]
                if damage == 'pointer':
                    struct.pack_into('<Q', segments[0x2000], 16, 0x9000)
                else:
                    segments[0x5000][24] ^= 1
                reader._candidate = Mock(wraps=reader._candidate)
                with self.assertRaises(MemoryBridgeError) as raised:
                    reader.find(require_anchor=True, cache_only=True)
                self.assertNotIsInstance(raised.exception, MemoryFramePending)
                self.assertEqual(reader.last_stats['status'], 'anchor_unavailable')
                self.assertEqual(reader.last_stats['regions'], 0)
                self.assertEqual(reader._candidate.call_count, 0 if damage == 'pointer' else 1)
                reader._save_cache.assert_not_called()

    def test_wrong_nonce_remains_pending_and_never_falls_back_to_cached_string(self):
        reader, _, _ = self.reader()
        with self.assertRaises(MemoryFramePending):
            reader.find(require_anchor=True, receiver_nonce='b'*32, cache_only=True)
        self.assertEqual(reader.last_stats['regions'], 0)

    def test_passive_rebind_can_exclude_valid_but_frozen_old_session(self):
        reader, frame, _ = self.reader()
        fresh = dict(frame, address=9000, value={**frame['value'], 'session': 'new-session'})
        fresh['value']['telemetry'] = {**frame['value']['telemetry'], 'anchor': {
            'format': 'WAA2_ANCHOR_4', 'slots': 4, 'tableAddress': 'table: 0x00009000',
            'beginMarker': 'WAA2_SLOT_BEGIN|new-session', 'endMarker': 'WAA2_SLOT_END|new-session'}}
        reader.addresses = [frame['address'], 9000]
        reader._anchor_candidate = Mock(return_value=frame)
        reader._candidate = Mock(side_effect=lambda address, *args: fresh if address == 9000 else frame)
        reader._learn_anchor = Mock(return_value=None)
        # Finding a new-session copy alone is insufficient: require its current anchor.
        with self.assertRaises(MemoryBridgeError):
            reader.find(rebind=True, exclude_session=frame['value']['session'], discover=True, require_anchor=True)
        reader._learn_anchor.assert_called_once_with(fresh, unittest.mock.ANY)

    def test_normal_read_cannot_exclude_its_current_session(self):
        reader, frame, _ = self.reader()
        with self.assertRaises(MemoryBridgeError):
            reader.find(exclude_session=frame['value']['session'])


class CachePersistenceTests(unittest.TestCase):
    def reader(self):
        reader = object.__new__(MemoryReader)
        reader.cache_path = Mock()
        reader.cache_path.name = 'cache.json'
        reader.identity = 'verified-process-instance'
        reader.anchor = {'session': 'one', 'table': 4096}
        reader.addresses, reader.regions = [8192], [(8192, 4096)]
        return reader

    def test_payload_rotation_does_not_write_cache_every_poll(self):
        reader = self.reader()
        with patch('wow_auction.bridge.memory_bridge.time.monotonic', return_value=100), patch('wow_auction.bridge.memory_bridge.os.replace') as replace:
            reader._save_cache()
            for address in range(100):
                reader.addresses = [address]
                reader._save_cache()
            self.assertEqual(replace.call_count, 1)
        with patch('wow_auction.bridge.memory_bridge.time.monotonic', return_value=130), patch('wow_auction.bridge.memory_bridge.os.replace') as replace:
            reader._save_cache()
            replace.assert_called_once()
        self.assertEqual(reader.cache_writes, 2)

    def test_new_anchor_saves_immediately_despite_recent_save(self):
        reader = self.reader()
        with patch('wow_auction.bridge.memory_bridge.time.monotonic', return_value=100), patch('wow_auction.bridge.memory_bridge.os.replace') as replace:
            reader._save_cache()
            reader.anchor = {'session': 'two', 'table': 12288}
            reader._save_cache()
            self.assertEqual(replace.call_count, 2)

    def test_failed_optional_cache_write_does_not_mark_success(self):
        reader = self.reader()
        with patch('wow_auction.bridge.memory_bridge.os.replace', side_effect=OSError('fixture')):
            reader._save_cache()
        self.assertFalse(hasattr(reader, '_saved_cache_identity'))
        self.assertFalse(hasattr(reader, 'cache_writes'))


if __name__ == '__main__':
    unittest.main()
