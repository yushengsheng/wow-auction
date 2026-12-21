"""Passive first connection and same-request recovery; no game, files or input."""
import json
import os
import unittest
from tests.protocol_packets import BulkPeer
from unittest.mock import Mock, patch

from wow_auction.desktop import ProtocolClient, ValidationError
from wow_auction.bridge.memory_bridge import MemoryBridgeError, MemoryReader
import tests.test_desktop as test_desktop
from tests.test_desktop import MemoryLedger, snapshot
from tests.test_hot_update import driver, ready
from wow_auction.bridge.winbridge import BridgeError, BridgeTimeout, InputStopped, ProcessChanged, SnapshotUnavailable, WindowsBridge


def frame(seq, session="test-session", **changes):
    value = snapshot(seq, session=session, **changes)
    value["telemetry"] = {**value["telemetry"], "publishedAt": float(seq), "keys": {
        "mode": "primary", "action": "F13", "command": "F14", "bootstrapZero": "F16",
        "bootstrapOne": "F17", "bootstrapCommit": "F18"}}
    return {"value": value, "published": float(seq), "text": json.dumps(value)}


class ConnectionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.clock = patch('wow_auction.bridge.winbridge.time.monotonic', side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.bridge = test_desktop.BridgeBoundaryTests().bridge()
        self.bridge._reader.anchor = None
        self.bridge._reader.last_stats = {}
        self.bridge._read_totals = None
        self.bridge.send_command = Mock()
        self.bridge._burst = Mock()
        self.bridge.delay.side_effect = self.delay

    def delay(self, seconds):
        self.bridge._check_stop()
        self.now += seconds

    def keys(self):
        return tuple(getattr(self.bridge, key) for key in
                     ("action_key", "command_key", "zero_key", "one_key", "commit_key"))

    def connected(self):
        before = frame(1)
        self.bridge._last_frame = before
        self.bridge._reader.anchor = {"session": before["value"]["session"]}
        return before

    def no_input(self):
        self.bridge.send_command.assert_not_called()
        self.bridge._post.assert_not_called()
        self.bridge._burst.assert_not_called()

    def test_only_live_open_auction_or_mail_frames_renew_their_own_clock(self):
        self.bridge._accept_frame(frame(1, ah=True))
        self.assertEqual(self.bridge.last_auction_at, 100)
        self.now += 30
        with self.assertRaises(SnapshotUnavailable):
            self.bridge._accept_frame(frame(1, ah=True))
        self.bridge._accept_frame(frame(2, ah=True, reentry={"inWorld": False}))
        self.bridge._accept_frame(frame(3, ah=True, reentry={"pickup": {"auctionShown": False}}))
        mail = frame(4, ah=False)
        mail["value"]["telemetry"]["mailOpen"] = True
        self.bridge._accept_frame(mail)
        self.assertEqual(self.bridge.last_auction_at, 100)
        self.assertEqual(self.bridge.last_mailbox_at, 130)

    def test_cold_connection_uses_two_frames_and_primary_keys_without_bootstrap(self):
        candidate, current = frame(1), frame(2)
        self.bridge._find = Mock(return_value=candidate)
        self.bridge._wait_frame = Mock(return_value=current)
        self.assertEqual(self.bridge.read_snapshot(), current["text"])
        self.bridge._find.assert_called_once_with(rebind=True, discover=True, require_anchor=True,
                                                  seconds=0.8, byte_limit=128 * 1024**2)
        self.bridge._wait_frame.assert_called_once_with(minimum=candidate, require_anchor=True, timeout=2.4)
        self.assertEqual(self.keys(), (0x7C, 0x7D, 0x7F, 0x80, 0x81))
        self.assertIs(self.bridge._last_frame, current)
        self.no_input()

    def test_invalid_existing_anchor_recovers_in_same_read(self):
        self.connected()
        candidate, current = frame(2), frame(3)
        self.bridge._find = Mock(return_value=candidate)
        self.bridge._wait_frame = Mock(side_effect=[SnapshotUnavailable("unavailable"), current])
        self.assertEqual(self.bridge.read_snapshot(), current["text"])
        self.assertIsNone(self.bridge._snapshot_budget)
        self.assertIsNone(self.bridge._read_totals)
        self.no_input()

    def test_frozen_old_read_excludes_that_session_then_accepts_new_pair(self):
        self.connected()
        candidate, current = frame(1, "new-session"), frame(2, "new-session")
        self.bridge._find = Mock(return_value=candidate)
        self.bridge._wait_frame = Mock(side_effect=[BridgeTimeout("frozen"), current])
        self.assertEqual(self.bridge.read_snapshot(), current["text"])
        self.assertEqual(self.bridge._find.call_args.kwargs["exclude_session"], "test-session")
        self.no_input()

    def test_all_frozen_sessions_are_excluded_before_discovering_third_live_one(self):
        first, second, live, current = frame(1, "old-a"), frame(1, "old-b"), frame(1, "live"), frame(2, "live")
        self.bridge._find = Mock(side_effect=[first, second, live])
        self.bridge._wait_frame = Mock(side_effect=[BridgeTimeout("a"), BridgeTimeout("b"), current])
        self.assertEqual(self.bridge.recover_snapshot(), current["text"])
        calls = self.bridge._find.call_args_list
        self.assertNotIn("exclude_session", calls[0].kwargs)
        self.assertEqual(calls[1].kwargs["exclude_session"], "old-a")
        self.assertEqual(calls[2].kwargs["exclude_sessions"], ("old-a", "old-b"))
        self.no_input()

    def test_frozen_exclusions_are_not_retained_between_requests(self):
        self.bridge._find = Mock(side_effect=[frame(1, "old"), InputStopped("F12")])
        self.bridge._wait_frame = Mock(side_effect=BridgeTimeout("frozen"))
        with self.assertRaises(InputStopped):
            self.bridge.recover_snapshot()
        self.bridge._find = Mock(return_value=frame(2, "old"))
        self.bridge._wait_frame = Mock(return_value=frame(3, "old"))
        self.bridge.recover_snapshot()
        self.assertNotIn("exclude_session", self.bridge._find.call_args.kwargs)
        self.assertNotIn("exclude_sessions", self.bridge._find.call_args.kwargs)
        self.assertEqual(self.bridge._find.call_args.kwargs["stale_sessions"], {"old": (1, 1.0)})
        self.assertEqual(self.bridge._stale_sessions, {})

    def test_five_frozen_sessions_make_progress_across_timed_requests(self):
        candidates = [frame(1, f"old-{index}") for index in range(5)] + [frame(1, "live")]
        waited = []
        def discover(**options):
            excluded = set(options.get("exclude_sessions", ()))
            excluded.add(options.get("exclude_session"))
            stale = options.get("stale_sessions", {})
            for candidate in candidates:
                session = candidate["value"]["session"]
                if session in excluded:
                    continue
                minimum = stale.get(session)
                if minimum and (candidate["value"]["seq"] <= minimum[0] or candidate["published"] <= minimum[1]):
                    continue
                return candidate
            raise AssertionError("live candidate must remain eligible")
        def wait(**options):
            session = options["minimum"]["value"]["session"]
            waited.append(session)
            if session != "live":
                self.now += options["timeout"]
                raise BridgeTimeout("frozen publication")
            self.now += min(0.1, options["timeout"])
            return frame(2, "live")
        self.bridge._find = Mock(side_effect=discover)
        self.bridge._wait_frame = Mock(side_effect=wait)
        for attempt in range(3):
            started = self.now
            try:
                result = self.bridge.read_snapshot()
                break
            except SnapshotUnavailable:
                self.assertLessEqual(self.now - started, 12.000001)
        else:
            self.fail("repeated bounded reads never reached the live session")
        self.assertEqual(json.loads(result)["session"], "live")
        self.assertGreater(attempt, 0)
        self.assertEqual(waited, [f"old-{index}" for index in range(5)] + ["live"])
        self.assertEqual(self.bridge._stale_sessions, {})
        self.no_input()

    def test_stale_watermark_skips_failed_candidate_until_same_session_advances(self):
        previous = self.connected()
        self.bridge._last_frame = frame(1)
        self.bridge._remember_stale_frame(frame(5))
        candidate, current = frame(6), frame(7)
        self.bridge._find = Mock(return_value=candidate)
        self.bridge._wait_frame = Mock(return_value=current)
        self.assertEqual(self.bridge.read_snapshot(), current["text"])
        self.bridge._find.assert_called_once()
        self.assertEqual(self.bridge._find.call_args.kwargs["stale_sessions"], {"test-session": (5, 5.0)})
        # The leftover anchor from a failed recovery cannot use the older last frame as its baseline.
        self.bridge._wait_frame.assert_called_once_with(minimum=candidate, require_anchor=True, timeout=2.4)
        self.assertIsNot(self.bridge._last_frame, previous)
        self.assertEqual(self.bridge._stale_sessions, {})
        self.no_input()

    def test_stale_metadata_is_bounded_and_holds_only_watermarks(self):
        for index in range(140):
            self.bridge._remember_stale_frame(frame(index + 1, f"session-{index}"))
        self.assertEqual(len(self.bridge._stale_sessions), 128)
        self.assertNotIn("session-0", self.bridge._stale_sessions)
        self.assertTrue(all(type(seq) is int and type(published) is float
                            for seq, published in self.bridge._stale_sessions.values()))

    def test_process_identity_change_discards_stale_metadata(self):
        self.bridge._remember_stale_frame(frame(5))
        self.bridge._target = (10, 22)
        self.bridge.windows = Mock(return_value=[(10, 23)])
        with self.assertRaises(ProcessChanged):
            WindowsBridge.assert_ready(self.bridge)
        self.assertEqual(self.bridge._stale_sessions, {})

    @unittest.skipUnless(os.name == "nt", "Windows bridge")
    def test_cache_is_disabled_before_reader_construction(self):
        with patch('wow_auction.bridge.winbridge.canonical_game_path', return_value="fixture-client"), \
                patch('wow_auction.bridge.winbridge.Path.is_file', return_value=True), patch('wow_auction.addon_installer.inspect_client'), \
                patch('wow_auction.bridge.winbridge.ctypes.WinDLL'), patch.object(WindowsBridge, "_bind"):
            bridge = WindowsBridge("fixture-client", emergency=Mock(), use_cache=False)
        bridge._check_stop = Mock()
        bridge.windows = Mock(return_value=[(10, 22)])
        def reader_factory(pid, check_stop, cache_path):
            self.assertIsNone(cache_path)
            reader = object.__new__(MemoryReader)
            reader.cache_path = cache_path
            with patch('wow_auction.bridge.memory_bridge.Path.read_text') as read:
                reader._load_cache()
            read.assert_not_called()
            reader.alive = Mock(return_value=True)
            return reader
        with patch('wow_auction.bridge.winbridge.Path') as path, patch('wow_auction.bridge.winbridge.MemoryReader', side_effect=reader_factory) as reader:
            self.assertEqual(bridge.assert_ready(), 10)
        path.assert_not_called()
        reader.assert_called_once_with(22, bridge._check_stop, None)

    def test_missing_newer_frame_preserves_previous_frame_and_keys(self):
        before = self.connected()
        keys = self.keys()
        self.bridge._find = Mock(return_value=frame(2))
        self.bridge._wait_frame = Mock(side_effect=BridgeTimeout("no newer frame"))
        with self.assertRaises(SnapshotUnavailable):
            self.bridge.read_snapshot()
        self.assertIs(self.bridge._last_frame, before)
        self.assertEqual(self.keys(), keys)
        self.assertLessEqual(self.bridge._find.call_count, 64)
        self.no_input()

    def test_pair_cannot_accept_same_sequence_time_or_another_session(self):
        for current in (frame(2), {**frame(3), "published": 2.0}, frame(3, "different")):
            with self.subTest(current=current["value"]["session"], sequence=current["value"]["seq"]):
                before = self.connected()
                self.bridge._find = Mock(return_value=frame(2))
                self.bridge._wait_frame = Mock(return_value=current)
                with self.assertRaises(SnapshotUnavailable):
                    self.bridge.recover_snapshot()
                self.assertIs(self.bridge._last_frame, before)
        self.no_input()

    def test_new_pair_cannot_roll_back_existing_session_high_water_mark(self):
        before = frame(100)
        self.bridge._last_frame = before
        self.bridge._find = Mock(return_value=frame(2))
        self.bridge._wait_frame = Mock(return_value=frame(3))
        with self.assertRaises(SnapshotUnavailable):
            self.bridge.recover_snapshot()
        self.assertIs(self.bridge._last_frame, before)

    def test_invalid_new_key_map_does_not_commit_snapshot_or_partial_keys(self):
        before = self.connected()
        keys = self.keys()
        current = frame(3)
        current["value"]["telemetry"]["keys"]["bootstrapCommit"] = "F12"
        self.bridge._find = Mock(return_value=frame(2))
        self.bridge._wait_frame = Mock(return_value=current)
        with self.assertRaises(BridgeError):
            self.bridge.recover_snapshot()
        self.assertIs(self.bridge._last_frame, before)
        self.assertEqual(self.keys(), keys)
        self.no_input()

    def test_malformed_key_mapping_is_a_recoverable_bridge_error(self):
        before = self.connected()
        keys = self.keys()
        for bad in ([], None, {"mode": "primary", "action": "F²"}, {"mode": "primary", "action": "F" + "2" * 5000}):
            current = frame(3)
            current["value"]["telemetry"]["keys"] = bad
            with self.assertRaises(BridgeError):
                self.bridge._accept_frame(current)
            self.assertIs(self.bridge._last_frame, before)
            self.assertEqual(self.keys(), keys)
        self.no_input()

    def test_f12_and_process_replacement_propagate_without_retry_or_input(self):
        for error in (InputStopped("F12"), ProcessChanged("fixture process changed")):
            with self.subTest(error=type(error).__name__):
                before = self.connected()
                self.bridge._find = Mock(side_effect=error)
                with self.assertRaises(type(error)):
                    self.bridge.recover_snapshot()
                self.bridge._find.assert_called_once()
                self.assertIs(self.bridge._last_frame, before)
                self.assertIsNone(self.bridge._read_totals)
        self.no_input()

    def test_time_budget_is_shared_across_discovery_retries(self):
        def unavailable(challenge, **options):
            self.now += options["seconds"]
            self.bridge._reader.last_stats = {"bytes": 4096, "regions": 1, "cached": False}
            raise MemoryBridgeError("not found")
        self.bridge._reader.find.side_effect = unavailable
        with self.assertRaises(SnapshotUnavailable):
            self.bridge.read_snapshot()
        self.assertAlmostEqual(self.now, 112.0)
        calls = self.bridge._reader.find.call_args_list
        self.assertGreater(len(calls), 1)
        self.assertTrue(all(call.kwargs["seconds"] <= 0.8 for call in calls))
        self.assertTrue(all(call.kwargs["byte_limit"] <= 128 * 1024**2 for call in calls))
        self.assertEqual(self.bridge.last_read_stats["bytes"], len(calls) * 4096)
        self.no_input()

    def test_byte_budget_is_shared_and_not_reset_by_each_discovery(self):
        def unavailable(challenge, **options):
            self.bridge._reader.last_stats = {"bytes": options["byte_limit"], "regions": 1, "cached": False}
            raise MemoryBridgeError("not found")
        self.bridge._reader.find.side_effect = unavailable
        with patch('wow_auction.bridge.winbridge.DISCOVERY_BYTES', 130 * 1024**2), self.assertRaises(SnapshotUnavailable):
            self.bridge.read_snapshot()
        calls = self.bridge._reader.find.call_args_list
        self.assertEqual([call.kwargs["byte_limit"] for call in calls], [128 * 1024**2, 2 * 1024**2])
        self.assertEqual(self.bridge.last_read_stats["bytes"], 130 * 1024**2)
        self.no_input()

    def test_live_wait_and_fallback_share_the_same_time_budget(self):
        before = self.connected()
        def timeout(**options):
            self.now += options["timeout"]
            raise BridgeTimeout("frozen")
        self.bridge._wait_frame = Mock(side_effect=timeout)
        def unavailable(challenge, **options):
            self.now += options["seconds"]
            self.bridge._reader.last_stats = {"bytes": 1, "regions": 1}
            raise MemoryBridgeError("not found")
        self.bridge._reader.find.side_effect = unavailable
        with self.assertRaises(SnapshotUnavailable):
            self.bridge.read_snapshot()
        self.assertAlmostEqual(self.now, 112.0)
        self.assertIs(self.bridge._last_frame, before)
        self.no_input()

    def test_protocol_still_rejects_session_change_with_unresolved_transaction(self):
        before = self.connected()
        book = MemoryLedger()
        book.prepare(ready())
        pending = book.state["pending"]
        client = ProtocolClient(self.bridge, ledger=book)
        client.freshness.accept(before["value"])
        self.bridge._find = Mock(return_value=frame(1, "reloaded"))
        self.bridge._wait_frame = Mock(side_effect=[SnapshotUnavailable("lost"), frame(2, "reloaded")])
        with self.assertRaisesRegex(ValidationError, "会话已改变"):
            client.snapshot()
        self.assertIs(book.state["pending"], pending)
        self.no_input()

    def test_unknown_transaction_survives_recovery_without_action_or_command(self):
        self.connected()
        book = MemoryLedger()
        book.prepare(ready())
        pending = book.state["pending"]
        client = ProtocolClient(self.bridge, ledger=book)
        current = frame(3, unknown=True, transaction=True)
        self.bridge._find = Mock(return_value=frame(2))
        self.bridge._wait_frame = Mock(side_effect=[SnapshotUnavailable("lost"), current])
        self.assertTrue(client.snapshot()["unknown"])
        self.assertIs(book.state["pending"], pending)
        self.no_input()

    def test_inactive_scan_recovers_before_config_and_sends_each_command_once(self):
        self.connected()
        state = {"seq": 1, "request": "", "config": "fixture-config", "revision": 1}
        reads = []
        def read(challenge, **options):
            reads.append(options)
            self.bridge._reader.last_stats = {"bytes": 256, "regions": 0, "cached": True, "status": "ok"}
            if len(reads) == 1:
                self.bridge._reader.last_stats["status"] = "anchor_unavailable"
                raise MemoryBridgeError("invalid anchor")
            state["seq"] += 1
            return frame(state["seq"], ack=state["request"], configAck=state["config"], configRevision=state["revision"])
        self.bridge._reader.find.side_effect = read
        commands = []
        peer = BulkPeer()
        def send(text):
            _, request, operation, *_ = text.split("|")
            state["request"] = request
            logical = peer.accept(text)
            if logical is None:
                return
            _, request, operation, *_ = logical.split("|")
            commands.append(operation)
            if operation == "CONFIG":
                state["config"], state["revision"] = request, state["revision"] + 1
        self.bridge.send_command.side_effect = send
        run = driver()
        run.active = False
        run.bridge = self.bridge
        run.client = ProtocolClient(self.bridge, ledger=run.ledger)
        result = run._job("explicit-scan", "SCAN", run.config, 0, True)
        self.assertEqual(commands, ["CONFIG", "SCAN"])
        self.assertTrue(any(options.get("rebind") for options in reads))
        self.assertFalse(run.active or run.stop.is_set() or run.failed.is_set())
        self.assertEqual(result["phase"], "idle")
        self.bridge._post.assert_not_called()
        self.bridge._burst.assert_not_called()


if __name__ == "__main__":
    unittest.main()
