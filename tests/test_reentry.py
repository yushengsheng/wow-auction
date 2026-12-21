"""Recovery state and input ordering without a live client or transactions."""
import json
import struct
import threading
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from wow_auction.desktop import Config, ValidationError, parse_snapshot
from wow_auction.reentry_service import ReentryClient, ReentryError, parse_reentry, safe_to_reopen
from wow_auction.bridge.winbridge import WindowsBridge, InputStopped, BridgeError
from wow_auction.bridge.native_glue import NativeGlueReader, GlueUnavailable, GlueLayout, _resolve_layout, lua_hash
from tests.test_desktop import snapshot
from tests.test_hot_update import driver


def state(**changes):
    return dict(version=1, inWorld=True, safePosition=True, inCombat=False, alive=True,
        focused=False, targetAuctioneer=False, targetInRange=False, interactKeyValid=True,
        targetBound=True, readyRequest="request", readyRemaining=7, targetKey="F4", **changes)


def frame(seq=1, **changes):
    return dict(session="test", seq=seq, ah=False, reentry=state(), **changes)


class ReentryClientTests(unittest.TestCase):
    def test_optional_module_and_strict_fields(self):
        self.assertIsNone(parse_reentry(None))
        self.assertEqual(parse_reentry(state())["version"], 1)
        for key, bad in (("version", True), ("alive", 1), ("x", float("nan")),
                         ("targetKey", "F4\n"), ("readyRemaining", 11)):
            value = state(); value[key] = bad
            with self.subTest(key=key), self.assertRaises(ReentryError):
                parse_reentry(value)

    def test_unresolved_or_busy_or_unsafe_has_no_commands(self):
        for change in ({"unknown": True}, {"transaction": True}, {"pendingTx": {} | {"id": 1}},
                       {"telemetry": {"receiverReady": True}}, {"telemetry": {"marketBusy": True}},
                       {"reentry": {**state(), "safePosition": False}},
                       {"reentry": {**state(), "interactKeyValid": False}}):
            bridge = Mock()
            self.assertFalse(ReentryClient(bridge).open_auction({**frame(), **change}))
            bridge.send_reentry_command.assert_not_called()

    def execute(self, values, *, cancelled=lambda: False):
        bridge = Mock()
        def sent(text, _):
            request = text.split("|")[1]
            for value in values:
                value["reentry"]["readyRequest"] = request
        bridge.send_reentry_command.side_effect = sent
        iterator = iter(values)
        bridge.read_snapshot.side_effect = lambda: json.dumps(next(iterator))
        client = ReentryClient(bridge, cancelled=cancelled, sleep=lambda _: None)
        return bridge, client

    def test_target_then_f_then_ah_never_starts_a_run(self):
        values = [frame(2), frame(3), frame(4)]
        values[1]["reentry"].update(targetAuctioneer=True, targetInRange=True, targetBound=False)
        values[2]["ah"] = True
        bridge, client = self.execute(values)
        self.assertTrue(client.open_auction(frame()))
        self.assertEqual([c[0] for c in bridge.method_calls],
            ["send_reentry_command", "read_snapshot", "reentry_target", "read_snapshot",
             "reentry_interact", "read_snapshot"])
        self.assertEqual(bridge.send_reentry_command.call_args.args[0].split("|")[2], "REOPENAH")

    def test_already_targeted_does_not_require_released_target_binding(self):
        values = [frame(2), frame(3)]
        values[0]["reentry"].update(targetAuctioneer=True, targetInRange=True, targetBound=False)
        values[1]["ah"] = True
        bridge, client = self.execute(values)
        self.assertTrue(client.open_auction(frame()))
        bridge.reentry_target.assert_not_called()
        bridge.reentry_interact.assert_called_once()

    def test_world_load_retargets_only_once_with_new_empty_target_evidence(self):
        for free, seq, verified, expected in ((True, 4, True, 2), (False, 4, True, 1),
                                             (True, 3, True, 1), (True, 4, False, 1)):
            with self.subTest(free=free, seq=seq, verified=verified):
                values = [frame(2), frame(seq), frame(seq), frame(seq), frame(4), frame(5), frame(6)]
                values[-1]["ah"] = True
                for value in values:
                    if verified:
                        value["reentry"]["targetBindingVerified"] = True
                    value["reentry"]["pickup"] = dict(version=1, facing=0, targetFree=free,
                        auctionShown=False, searchFocused=False, mailbox=False, idle=True,
                        escapeValid=True, interactValid=True, leftValid=True, rightValid=True)
                for value in values[4:6]:
                    value["reentry"].update(targetAuctioneer=True, targetInRange=True, targetBound=False)
                bridge, client = self.execute(values)
                bridge.reentry_target.return_value = 3
                now = 0.0
                client.clock = lambda: now

                def advance(_):
                    nonlocal now
                    now += 1

                client.sleep = advance
                self.assertTrue(client.open_auction(frame()))
                self.assertEqual(bridge.reentry_target.call_count, expected)
                if expected == 2:
                    self.assertTrue(bridge.reentry_target.call_args.kwargs["retry"])
                bridge.reentry_interact.assert_called_once()

    def test_early_login_target_without_mailbox_ui(self):
        for marker, expected in ((True, 2), (False, 1), (1, 1), (None, 1)):
            with self.subTest(marker=marker):
                values = [frame(2), frame(3), frame(4), frame(5)]
                for value in values:
                    value["reentry"].update(targetBindingVerified=True, targetFree=marker)
                values[-1]["ah"] = True
                bridge, client = self.execute(values)
                client.clock = Mock(side_effect=range(12))
                self.assertTrue(client.open_auction(frame()))
                self.assertEqual(bridge.reentry_target.call_count, expected)
                bridge.reentry_interact.assert_not_called()

    def test_session_changed_and_cancelled_prohibit_f(self):
        for values in ([{**frame(2), "session": "new"}], [frame(0)]):
            bridge, client = self.execute(values)
            with self.assertRaises(ReentryError): client.open_auction(frame())
            bridge.reentry_target.assert_not_called()
            bridge.reentry_interact.assert_not_called()
        bridge, client = self.execute([], cancelled=lambda: True)
        with self.assertRaises(ReentryError): client.open_auction(frame())
        bridge.send_reentry_command.assert_not_called()

    def test_plugin_error_is_reported(self):
        value = frame(2); value["reentry"]["error"] = "宏槽已满"
        bridge, client = self.execute([value])
        with self.assertRaisesRegex(ReentryError, "宏槽已满"):
            client.open_auction(frame())
        bridge.reentry_target.assert_not_called()


class ReentryDriverTests(unittest.TestCase):
    def test_config_local_only_default_and_roundtrip(self):
        self.assertFalse(Config.parse({}).auto_reentry)
        value = Config.parse({"auto_reentry": True})
        self.assertTrue(Config.parse(value.to_dict()).auto_reentry)
        for bad in (1, "true", None):
            with self.assertRaises(ValidationError): Config.parse({"auto_reentry": bad})

    def test_auto_no_input_when_disabled_paused_stopped_or_pending(self):
        for blocked in ("disabled", "paused", "stopped", "pending"):
            run = driver(); run.config = replace(run.config, auto_reentry=blocked != "disabled")
            run.desired_config = run.config
            run.bridge.enter_selected_character = Mock()
            if blocked == "paused": run._retained_run = {"generation": run.emergency.generation}
            if blocked == "stopped": run.stop.set()
            if blocked == "pending": run.ledger.prepare(snapshot(pending="buy", actionId="3"))
            run._auto_reentry(None)
            run.bridge.enter_selected_character.assert_not_called()

    def test_auto_character_entry_preserves_run_and_budget_without_start(self):
        run = driver(); run.config = replace(run.config, auto_reentry=True)
        run.desired_config = run.config
        run.bridge.enter_selected_character = Mock(return_value=True)
        before = run._run_id
        with patch("wow_auction.desktop.time.monotonic", return_value=100):
            run._auto_reentry(None)
            run._auto_reentry(None)
        run.bridge.enter_selected_character.assert_called_once()
        self.assertEqual(run._run_id, before)
        run.client.command.assert_not_called()

    def test_new_local_switch_takes_effect_before_auction_config_ack(self):
        run = driver(); run.desired_config = replace(run.config, auto_reentry=True)
        run.bridge.enter_selected_character = Mock(return_value=True)
        run._auto_reentry(None)
        run.bridge.enter_selected_character.assert_called_once()
        self.assertFalse(run.config.auto_reentry)
        run.client.command.assert_not_called()

    def test_token_failure_does_not_leave_test_busy(self):
        run = driver(); run.active = False
        with patch.object(run.emergency, "request_token", side_effect=RuntimeError("fixture listener failed")):
            with self.assertRaises(RuntimeError): run.submit_reentry()
        self.assertFalse(getattr(run, "reentry_busy", False))
        self.assertEqual(run.jobs.unfinished_tasks, 0)


class LayoutDiscoveryTests(unittest.TestCase):
    def image(self, shift, *, duplicate=False, bad_binding=False):
        # A tiny synthetic image with unrelated file offsets, RVAs and load base.
        image = bytearray(0x3000)
        live = bytearray(0x8000)
        preferred, base = 0x140000000, 0x180000000
        image[:2] = b"MZ"
        struct.pack_into("<I", image, 60, 0x80)
        struct.pack_into("<4sHH", image, 0x80, b"PE\0\0", 0x8664, 3)
        struct.pack_into("<HHH", image, 0x94, 240, 0, 0x20b)
        struct.pack_into("<Q", image, 0xb0, preferred)
        struct.pack_into("<I", image, 0xd0, len(live))
        for i, name in enumerate((b".text", b".rdata", b".data")):
            struct.pack_into("<8sIIII", image, 0x188 + i*40, name, 0x1000, 0x1000 + i*0x2000,
                             0x1000, i*0x1000)
        state = 0x5500 + shift
        for i, name in enumerate((b"IsVisible", b"IsEnabled", b"GlueParent")):
            pos = 0x1100 + i*0x40 + shift
            image[pos:pos+len(name)] = name
            live[pos+0x2000:pos+0x2000+len(name)] = name
            entry = 0x1100 + i*0x100
            if name == b"GlueParent":
                for address in ([entry, entry+64] if duplicate else [entry]):
                    struct.pack_into("<3si3si", live, address, b"\x48\x8b\x3d", state-address-7+(address-entry),
                                     b"\x48\x8d\x15", pos+0x2000-address-14)
                break
            struct.pack_into("<QQ", image, 0x2000 + i*16, preferred+pos+0x2000, preferred+entry)
            struct.pack_into("<QQ", live, 0x5000 + i*16, base+pos+0x2000, base+entry+int(bad_binding))
            code = (b"\x8b\x83" + struct.pack("<I", 312+shift) + b"\xd1\xe8\x40\x22\xc7",
                    b"\xf6\x83" + struct.pack("<I", 760+shift) + b"\x0f\x0f\x95")[i]
            live[entry:entry+len(code)] = code
        return _resolve_layout(image, base, len(live), lambda addr, n: live[addr:addr+n])

    def test_changed_control_and_module_offsets_are_resolved_per_client(self):
        for shift in (0, 128):
            self.assertEqual(self.image(shift), GlueLayout(0x5500+shift, 312+shift, 760+shift))

    def test_mismatched_registration_or_ambiguous_screen_never_authorizes_input(self):
        for change in (dict(duplicate=True), dict(bad_binding=True)):
            with self.subTest(change=change), self.assertRaises(GlueUnavailable):
                self.image(0, **change)


class NativeEntryTests(unittest.TestCase):
    def bridge(self, states):
        from tests.test_window_recovery import WindowRecoveryTests
        value = WindowRecoveryTests().bridge(reader=Mock())
        value.assert_ready = Mock(return_value=10)
        value.delay, value._tap = Mock(), Mock()
        value._glue_reader = Mock()
        value._glue_reader.snapshot.side_effect = states
        return value

    def test_guardian_can_release_only_the_inactive_same_session_auction_search(self):
        bridge = self.bridge([])
        bridge._input_available = Mock()
        pickup = {"searchFocused": True, "escapeValid": True}
        current = {"session": "known", "ah": True, "running": False,
                   "reentry": {"focused": True, "pickup": pickup}}
        bridge._current_input_frame = Mock(return_value={"value": current})
        self.assertFalse(bridge.release_auction_search("other", lambda: False))
        self.assertFalse(bridge.release_auction_search("known", lambda: True))
        for obj, key in ((pickup, "escapeValid"), (pickup, "searchFocused"), (current, "running"), (current, "ah")):
            obj[key] = not obj[key]
            self.assertFalse(bridge.release_auction_search("known", lambda: False))
            obj[key] = not obj[key]
        self.assertTrue(bridge.release_auction_search("known", lambda: False))
        bridge._tap.assert_called_once_with(27)

    def test_native_entry_needs_two_unchanged_ready_states_and_is_throttled(self):
        ready = {"canEnter": True, "enterVisible": True, "enterEnabled": True}
        bridge = self.bridge([ready, ready, ready])
        self.assertTrue(bridge.enter_selected_character(lambda: False))
        self.assertFalse(bridge.enter_selected_character(lambda: False))
        bridge._tap.assert_called_once_with(13)

    def test_modal_unready_changed_button_and_cancellation_never_press_return(self):
        for states in ([{"canEnter": False}], [{"canEnter": True}, {"canEnter": False, "modal": True}]):
            bridge = self.bridge(states)
            try: bridge.enter_selected_character(lambda: False)
            except BridgeError: pass
            bridge._tap.assert_not_called()
        bridge = self.bridge([{"canEnter": True}] * 2)
        cancelled = threading.Event()
        bridge.delay.side_effect = lambda _: cancelled.set()
        with self.assertRaises(InputStopped): bridge.enter_selected_character(cancelled.is_set)
        bridge._tap.assert_not_called()

    def test_native_snapshot_rejects_mid_read_screen_change(self):
        native = object.__new__(NativeGlueReader)
        native._observe = Mock(side_effect=[{"canEnter": False}, {"canEnter": True}])
        with self.assertRaises(GlueUnavailable): native.snapshot()

    def test_only_effectively_visible_enabled_button_is_needed_unless_blocked_by_popup(self):
        native = object.__new__(NativeGlueReader)
        native.layout = GlueLayout(8, 24, 32)
        native._global = Mock(return_value=bytes(8))
        native._table = Mock(return_value=1)
        frames = {}
        native._frame = lambda table, name: frames.get(name)
        values = {"GlueParent": bytes(24)}
        native._field = lambda table, name: values[name]
        flags = {124: 1, 132: 1, 224: 2}
        native._read = lambda address, size: bytes([flags[address]]) if size == 1 else bytes(size)
        self.assertFalse(native.snapshot()["canEnter"])
        frames["CharSelectEnterWorldButton"] = 100
        self.assertFalse(native.snapshot()["canEnter"])  # Locally shown, but hidden by a parent.
        flags[124], flags[132] = 3, 0
        self.assertFalse(native.snapshot()["canEnter"])
        flags[132] = 1
        self.assertTrue(native.snapshot()["canEnter"])
        for name in ("GlueDialog", "GlueMenuFrame", "StaticPopup1"):
            frames[name] = 200
            self.assertFalse(native.snapshot()["canEnter"])
            del frames[name]
        values.update(GlueParent=struct.pack("<QB", 1, 5), secondaryScreen=struct.pack("<QB", 1, 4))
        self.assertFalse(native.snapshot()["canEnter"])

    def test_native_frame_rejects_wrong_userdata_and_destroyed_object(self):
        table = bytearray(24); table[8] = 5; struct.pack_into("<Q", table, 0, 0x10000)
        handle = bytearray(24); handle[8] = 2; struct.pack_into("<Q", handle, 0, 0x20000)
        for data, flags in ((bytes(24), b"\x20\x00"), (bytes(handle), b"\x28\x00"),
                            (bytes(handle), b"\x00\x00")):
            native = object.__new__(NativeGlueReader)
            native._field = Mock(side_effect=[bytes(table), data])
            native._read = Mock(return_value=flags)
            with self.assertRaises(GlueUnavailable): native._frame(0x10000, "GlueDialog")

    def test_stop_channel_cannot_enter_or_prepare(self):
        bridge = self.bridge([])
        bridge._stop_thread = threading.get_ident()
        with self.assertRaises(InputStopped): bridge.enter_selected_character(lambda: False)
        with self.assertRaises(InputStopped): bridge.send_reentry_command("WAA1|test|REOPENAH", lambda: False)
        bridge._tap.assert_not_called()


if __name__ == "__main__":
    unittest.main()
