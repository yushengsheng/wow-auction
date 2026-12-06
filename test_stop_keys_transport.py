"""Dedicated stop-key transport; all processes, windows and memory are in-memory fakes."""
import copy
import threading
import unittest
import zlib
from unittest.mock import Mock

import test_desktop
from memory_bridge import MemoryBridgeError
from test_desktop import snapshot
from winbridge import (BridgeError, BridgeTimeout, InputBusy, InputStopped,
                       ProcessChanged, SnapshotUnavailable, WindowsBridge)


def frame(seq=1, *, mode='primary', **changes):
    keys = ({'action': 'F13', 'command': 'F14', 'diagnostic': 'F15', 'bootstrapZero': 'F16',
             'bootstrapOne': 'F17', 'bootstrapCommit': 'F18', 'stop': 'F19'}
            if mode == 'primary' else
            {'action': 'F6', 'command': 'F7', 'diagnostic': 'F8', 'bootstrapZero': 'F9',
             'bootstrapOne': 'F10', 'bootstrapCommit': 'F11', 'stop': 'F5'})
    value = snapshot(seq)
    value['telemetry'].update(stopKeyVersion=1, keys={'mode': mode, **keys},
                              receiverReady=False, receiverNonce='', bootstrapActive=False,
                              uiBusy=False, manualBusy=False)
    value.update(changes)
    return {'value': value, 'published': float(seq), 'text': 'fixture'}


class StopKeysTransportTests(unittest.TestCase):
    def bridge(self, *, mode='primary'):
        bridge = object.__new__(WindowsBridge)
        bridge._closed = False
        bridge.stop = threading.Event()
        bridge.stop.set()
        bridge.emergency = Mock()
        bridge.emergency.pressed.return_value = True
        bridge._target = (10, 123)
        bridge.windows = Mock(return_value=[bridge._target])
        bridge._reader = Mock()
        bridge._reader.alive.return_value = True
        bridge._reader.anchor = {'session': 'test-session'}
        bridge._reader.addresses = [1]
        bridge._reader.last_stats = {'status': 'ok'}
        bridge._last_frame = frame(mode=mode)
        bridge._reader.find.return_value = frame(2, mode=mode)
        bridge._read_totals = bridge._snapshot_budget = None
        bridge.last_read_stats = {}
        bridge.user32 = Mock(spec=['GetForegroundWindow', 'GetWindowThreadProcessId', 'MapVirtualKeyW'])
        bridge.user32.GetForegroundWindow.return_value = 20
        bridge.user32.GetWindowThreadProcessId.return_value = 30
        bridge.user32.MapVirtualKeyW.return_value = 1
        bridge._post = Mock()
        bridge.delay = Mock()
        bridge._update_keys(bridge._last_frame['value'])
        bridge._wait_frame = Mock(return_value=frame(3, mode=mode, ack='request'))
        return bridge

    def posted_keys(self, bridge):
        calls = [call.args for call in bridge._post.call_args_list]
        self.assertTrue(all(call[0] == 10 for call in calls))
        self.assertTrue(all(call[1] in (bridge.WM_KEYDOWN, bridge.WM_KEYUP,
                                       bridge.WM_ACTIVATEAPP) for call in calls))
        messages = [call[1:] for call in calls if call[1] != bridge.WM_ACTIVATEAPP]
        self.assertEqual(len(messages) % 2, 0)
        for down, up in zip(messages[::2], messages[1::2]):
            self.assertEqual(down[0], bridge.WM_KEYDOWN)
            self.assertEqual(up[0], bridge.WM_KEYUP)
            self.assertEqual(down[1], up[1])
        return [message[1] for message in messages[::2]]

    def test_exact_operations_encode_bounded_packet_with_checksum_without_text(self):
        for mode in ('primary', 'fallback'):
            for operation in ('STOP', 'PAUSE', 'HOLDALL'):
                for request in ('x', 'A_z-09' * 10 + '_END'):
                    with self.subTest(mode=mode, operation=operation, length=len(request)):
                        bridge = self.bridge(mode=mode)
                        before = bridge._reader.find.return_value
                        complete = bridge._wait_frame.return_value
                        complete['value']['ack'] = request
                        bridge.send_stop(f'WAA1|{request}|{operation}')
                        keys = self.posted_keys(bridge)
                        self.assertEqual(keys[0], 0x82 if mode == 'primary' else 0x74)
                        self.assertEqual(keys[-1], bridge.commit_key)
                        self.assertTrue(all(key in (bridge.zero_key, bridge.one_key) for key in keys[1:-1]))
                        bits = ''.join('1' if key == bridge.one_key else '0' for key in keys[1:-1])
                        self.assertIn(len(bits), (48, 552))
                        packet = bytes(int(bits[pos:pos + 8], 2) for pos in range(0, len(bits), 8))
                        payload = bytes([2 if operation == 'HOLDALL' else 1]) + request.encode('ascii')
                        self.assertEqual(packet[:-4], payload)
                        self.assertEqual(int.from_bytes(packet[-4:], 'little'), zlib.adler32(payload) & 0xffffffff)
                        bridge._wait_frame.assert_called_once_with(ack=request, minimum=before,
                            closed=True, require_anchor=True, timeout=4)
                        self.assertIs(bridge._last_frame, complete)
                        self.assertTrue(bridge.last_command_submission['submitted'])
                        self.assertTrue(bridge.stop.is_set())
                        bridge.emergency.begin_request.assert_not_called()
                        with self.assertRaises(InputStopped):
                            bridge._check_stop()

    def test_busy_ah_closed_and_foreign_foreground_cannot_block_stop_keys(self):
        for busy in ({'uiBusy': True}, {'manualBusy': True}, {'receiverReady': True},
                     {'receiverNonce': 'old'}, {'bootstrapActive': True}):
            for ah in (False, True):
                for foreground in (10, 20):
                    with self.subTest(busy=busy, ah=ah, foreground=foreground):
                        bridge = self.bridge()
                        bridge._reader.find.return_value['value']['telemetry'].update(busy)
                        bridge._reader.find.return_value['value']['ah'] = ah
                        bridge._wait_frame.return_value['value']['telemetry'].update(uiBusy=True, manualBusy=True)
                        bridge.user32.GetForegroundWindow.return_value = foreground
                        bridge.send_stop('WAA1|request|STOP')
                        self.assertGreater(len(self.posted_keys(bridge)), 48)
                        self.assertEqual(bridge.user32.GetForegroundWindow.call_count, 2)

    def test_unverified_complete_maps_stop_across_auction_visibility_changes(self):
        for mode in ('primary', 'fallback'):
            for operation in ('STOP', 'HOLDALL'):
                for before, after in ((False, False), (True, True), (False, True), (True, False)):
                    with self.subTest(mode=mode, operation=operation, before=before, after=after):
                        bridge = self.bridge(mode=mode)
                        for publication in (bridge._last_frame, bridge._reader.find.return_value,
                                            bridge._wait_frame.return_value):
                            value = publication['value']
                            value['ah'] = after if publication is bridge._wait_frame.return_value else before
                            value['telemetry']['keys']['mode'] = 'unverified'
                            value['telemetry'].update(uiBusy=True, manualBusy=True)
                        bridge.send_stop(f'WAA1|request|{operation}')
                        keys = self.posted_keys(bridge)
                        self.assertEqual(keys[0], 0x82 if mode == 'primary' else 0x74)
                        self.assertTrue(set(keys).issubset({bridge.stop_key, bridge.zero_key,
                                                           bridge.one_key, bridge.commit_key}))
                        bridge._wait_frame.assert_called_once()
                        self.assertTrue(bridge.stop.is_set())

    def test_unverified_maps_still_reject_mixed_or_forged_role_keys(self):
        for mode in ('primary', 'fallback'):
            for change in ({'bootstrapZero': 'F24'}, {'stop': 'F12'},
                           {'action': 'F20', 'bootstrapZero': 'F13'},
                           {'bootstrapOne': 'F16' if mode == 'primary' else 'F9'}):
                with self.subTest(mode=mode, change=change):
                    bridge = self.bridge(mode=mode)
                    bridge._reader.find.return_value['value']['telemetry']['keys'].update(
                        mode='unverified', **change)
                    with self.assertRaises(BridgeError):
                        bridge.send_stop('WAA1|request|HOLDALL')
                    bridge._post.assert_not_called()
                    self.assertFalse(bridge.last_command_submission['submitted'])

    def test_ordinary_command_action_and_jump_still_yield_to_user_input(self):
        for busy in ({'uiBusy': True}, {'manualBusy': True}, {'receiverReady': True},
                     {'receiverNonce': 'old'}, {'bootstrapActive': True}):
            for operation in ('command', 'action', 'jump'):
                with self.subTest(busy=busy, operation=operation):
                    bridge = self.bridge()
                    bridge.stop.clear()
                    bridge.emergency.pressed.return_value = False
                    bridge._reader.find.return_value['value']['telemetry'].update(busy)
                    with self.assertRaises(InputBusy):
                        if operation == 'command':
                            bridge.send_command('WAA1|request|HOLDALL')
                        else:
                            getattr(bridge, operation)()
                    bridge._post.assert_not_called()

    def test_no_anchor_or_current_anchor_failure_never_sends_stop_keys(self):
        for failure in ('no-anchor', 'unavailable', 'session', 'seq', 'publication'):
            with self.subTest(failure=failure):
                bridge = self.bridge()
                current = bridge._reader.find.return_value
                if failure == 'no-anchor':
                    bridge._reader.anchor = None
                elif failure == 'unavailable':
                    bridge._reader.find.side_effect = MemoryBridgeError('anchor unavailable')
                elif failure == 'session':
                    current['value']['session'] = 'reloaded'
                elif failure == 'seq':
                    current['value']['seq'] = 0
                else:
                    current['published'] = 0
                with self.assertRaises(BridgeError):
                    bridge.send_stop('WAA1|request|STOP')
                bridge._post.assert_not_called()
                self.assertTrue(bridge.stop.is_set())

    def test_window_process_reload_or_exit_never_sends_stop_keys(self):
        for failure in ('window', 'process', 'exited', 'before-burst'):
            with self.subTest(failure=failure):
                bridge = self.bridge()
                if failure == 'window':
                    bridge.windows.return_value = [(11, 123)]
                elif failure == 'process':
                    bridge.windows.return_value = [(10, 456)]
                elif failure == 'exited':
                    bridge._reader.alive.return_value = False
                else:
                    bridge.windows.side_effect = [[bridge._target], [(11, 456)]]
                with self.assertRaises(ProcessChanged):
                    bridge.send_stop('WAA1|request|STOP')
                bridge._post.assert_not_called()

    def test_invalid_or_forged_stop_keymap_never_sends_input(self):
        for mode, change in (('primary', {'stop': 'F5'}), ('fallback', {'stop': 'F19'}),
                             ('primary', {'stop': 'F12'}), ('primary', {'stop': None}),
                             ('primary', {'bootstrapOne': 'F19'}), ('primary', {'action': 'F12'}),
                             ('primary', {'bootstrapZero': 'F17'}), ('primary', {'command': 'Return'}),
                             ('primary', {'mode': 'unsupported'}), ('primary', {'mode': 'forged'})):
            with self.subTest(mode=mode, change=change):
                bridge = self.bridge(mode=mode)
                bridge._reader.find.return_value['value']['telemetry']['keys'].update(change)
                with self.assertRaises(BridgeError):
                    bridge.send_stop('WAA1|request|STOP')
                bridge._post.assert_not_called()
                self.assertFalse(bridge.last_command_submission['submitted'])

    def test_full_role_map_rejects_diagnostic_action_or_swapped_bit_keys_before_burst(self):
        changes = [('primary', {'bootstrapZero': 'F15', 'diagnostic': 'F20'}),
                   ('primary', {'bootstrapZero': 'F13', 'action': 'F20'}),
                   ('fallback', {'bootstrapZero': 'F6', 'action': 'F20'}),
                   ('primary', {'bootstrapZero': 'F17', 'bootstrapOne': 'F16'}),
                   ('fallback', {'bootstrapZero': 'F10', 'bootstrapOne': 'F9'})]
        for mode in ('primary', 'fallback'):
            for role in ('action', 'command', 'diagnostic', 'bootstrapZero',
                         'bootstrapOne', 'bootstrapCommit', 'stop'):
                changes.append((mode, {role: 'F24'}))
        for mode, change in changes:
            with self.subTest(mode=mode, change=change):
                bridge = self.bridge(mode=mode)
                bridge._reader.find.return_value['value']['telemetry']['keys'].update(change)
                bridge._burst = Mock()
                with self.assertRaises(BridgeError):
                    bridge.send_stop('WAA1|request|STOP')
                bridge._burst.assert_not_called()
                bridge._post.assert_not_called()
                self.assertFalse(bridge.last_command_submission['submitted'])

    def test_only_exact_stop_commands_can_use_the_channel(self):
        bridge = self.bridge()
        for text in (None, '', 'WAA1|request|START', 'WAA1|request|STOP|extra',
                     'WAA1|request|HOLDALL|extra', 'WAA1||STOP', 'WAA1|x' + 'x' * 64 + '|STOP',
                     'WAA1|x\n|STOP', 'WAA1|中文|STOP', 'WAA1|x.y|STOP', 'WAA1|x|pause'):
            with self.subTest(text=text), self.assertRaises(BridgeError):
                bridge.send_stop(text)
        bridge._post.assert_not_called()
        bridge._reader.find.assert_not_called()
        self.assertIsNone(getattr(bridge, '_stop_thread', None))

    def test_old_addon_preserves_busy_guard_and_requests_upgrade(self):
        for flag in ('uiBusy', 'manualBusy'):
            bridge = self.bridge()
            bridge._reader.find.return_value['value']['telemetry'].pop('stopKeyVersion')
            bridge._reader.find.return_value['value']['telemetry'][flag] = True
            for attempt in range(25):
                with self.assertRaisesRegex(InputBusy, '升级游戏插件'):
                    bridge.send_stop(f'WAA1|request-{attempt}|HOLDALL')
            bridge._post.assert_not_called()

    def test_legacy_stop_and_hold_keep_the_original_command_path(self):
        for operation in ('STOP', 'PAUSE', 'HOLDALL', 'HOLD|old-action'):
            bridge = self.bridge()
            bridge._reader.find.return_value['value']['telemetry'].pop('stopKeyVersion')
            bridge.send_command = Mock()
            text = f'WAA1|request|{operation}'
            bridge.send_stop(text)
            bridge.send_command.assert_called_once_with(text)
        bridge = self.bridge()
        bridge._reader.find.return_value['value']['telemetry'].update(uiBusy=True)
        with self.assertRaises(InputBusy):
            bridge.send_stop('WAA1|request|HOLD|old-action')
        bridge._post.assert_not_called()

    def test_unsupported_capability_is_rejected_before_input(self):
        for version in (True, '1', 0, 2):
            bridge = self.bridge()
            bridge._reader.find.return_value['value']['telemetry']['stopKeyVersion'] = version
            with self.subTest(version=version), self.assertRaisesRegex(BridgeError, '升级游戏插件'):
                bridge.send_stop('WAA1|request|STOP')
            bridge._post.assert_not_called()

    def test_ack_must_match_request_and_advance_same_session_with_closed_receiver(self):
        for failure in ('request', 'session', 'seq', 'publication', 'receiverReady',
                        'receiverNonce', 'bootstrapActive'):
            bridge = self.bridge()
            ack = bridge._wait_frame.return_value
            if failure == 'request':
                ack['value']['ack'] = 'other'
            elif failure == 'session':
                ack['value']['session'] = 'new'
            elif failure == 'seq':
                ack['value']['seq'] = 2
            elif failure == 'publication':
                ack['published'] = 2
            else:
                ack['value']['telemetry'][failure] = 'active' if failure == 'receiverNonce' else True
            with self.subTest(failure=failure), self.assertRaises(BridgeError):
                bridge.send_stop('WAA1|request|STOP')
            self.assertEqual(bridge._last_frame['value']['seq'], 1)
            self.assertTrue(bridge.last_command_submission['submitted'])

    def test_lost_ack_or_anchor_never_retries_or_claims_unsent(self):
        for error in (BridgeTimeout('ack lost'), SnapshotUnavailable('anchor lost')):
            bridge = self.bridge()
            bridge._wait_frame.side_effect = error
            with self.subTest(error=type(error).__name__), self.assertRaises(BridgeError) as raised:
                bridge.send_stop('WAA1|request|STOP')
            self.assertNotIsInstance(raised.exception, SnapshotUnavailable)
            self.assertEqual(bridge._wait_frame.call_count, 1)
            self.assertEqual(bridge._reader.find.call_count, 1)
            self.assertEqual(len([call for call in bridge._post.call_args_list
                                  if call.args[1:3] == (bridge.WM_KEYDOWN, bridge.stop_key)]), 1)
            self.assertTrue(bridge.last_command_submission['submitted'])
            self.assertIsNone(getattr(bridge, '_stop_thread', None))

    def test_real_wait_and_reader_ignore_old_wrong_session_or_open_receiver_ack(self):
        bridge = self.bridge()
        reader, baseline, budget, _ = test_desktop.MemoryEnvelopeTests().anchor_reader()
        reader.anchor = reader._learn_anchor(baseline, budget)
        reader.alive = Mock(return_value=True)
        reader.check_stop = bridge._check_stop
        baseline['value']['telemetry'].update(frame()['value']['telemetry'])
        def publication(seq, **changes):
            result = copy.deepcopy(baseline)
            result['value'].update(seq=seq, **changes)
            result['published'] = float(seq)
            return result
        before = publication(8)
        before['value']['telemetry'].update(uiBusy=True, manualBusy=True)
        same = publication(8, ack='request')
        wrong = publication(9, ack='other')
        other_session = publication(10, session='reloaded', ack='request')
        opened = publication(11, ack='request')
        opened['value']['telemetry'].update(receiverReady=True, receiverNonce='old')
        complete = publication(12, ack='request')
        reader._anchor_candidate = Mock(side_effect=[before, same, wrong, other_session, opened, complete])
        reader._candidate = Mock(side_effect=AssertionError('stop handshake must never scan heap copies'))
        bridge._reader, bridge._last_frame = reader, baseline
        bridge._wait_frame = WindowsBridge._wait_frame.__get__(bridge)
        bridge.send_stop('WAA1|request|STOP')
        self.assertIs(bridge._last_frame, complete)
        self.assertEqual(reader._anchor_candidate.call_count, 6)
        reader._candidate.assert_not_called()
        self.assertTrue(bridge.stop.is_set())

    def test_process_exit_mid_packet_releases_keys_and_keeps_stop_latched(self):
        bridge = self.bridge()
        bridge._reader.alive.side_effect = [True, True, True, False]
        with self.assertRaisesRegex(BridgeError, '游戏进程已退出'):
            bridge.send_stop('WAA1|request|STOP')
        self.assertEqual(len(self.posted_keys(bridge)), 16)
        bridge._wait_frame.assert_not_called()
        self.assertTrue(bridge.last_command_submission['submitted'])
        self.assertIsNone(getattr(bridge, '_stop_thread', None))
        self.assertTrue(bridge.stop.is_set())

    def test_stop_channel_cannot_authorize_other_thread_or_trade_commands(self):
        bridge = self.bridge()
        failures = []
        with bridge._stop_channel():
            for operation in (lambda: bridge.send_command('WAA1|request|START'), bridge.action, bridge.jump):
                with self.assertRaises(InputStopped):
                    operation()
            def other_thread():
                try:
                    bridge.action()
                except InputStopped:
                    failures.append(True)
            worker = threading.Thread(target=other_thread)
            worker.start()
            worker.join(1)
        self.assertEqual(failures, [True])
        bridge._post.assert_not_called()
        self.assertTrue(bridge.stop.is_set())


if __name__ == '__main__':
    unittest.main()
