import copy
import json
import unittest
from unittest.mock import Mock, patch

import tests.test_desktop as test_desktop
from tests.test_desktop import FakeBridge, MemoryLedger, snapshot
from wow_auction.desktop import ProtocolClient, ValidationError
from wow_auction.bridge.memory_bridge import MemoryBridgeError
from wow_auction.bridge.winbridge import BridgeError, BridgeTimeout, InputStopped, SnapshotUnavailable, WindowsBridge


def frame(seq, **changes):
    value = snapshot(seq, **changes)
    value['telemetry'].update(publishedAt=float(seq), frameSeq=seq)
    return {'value': value, 'published': float(seq), 'text': json.dumps(value)}


class DirectBridge(FakeBridge):
    def __init__(self, replies, command_reply):
        super().__init__(replies)
        self.command_reply = command_reply
        self.read_snapshot = Mock(wraps=self.read_snapshot)

    def send_command(self, command):
        super().send_command(command)
        value = self.command_reply(self) if callable(self.command_reply) else self.command_reply
        return json.dumps(value) if isinstance(value, dict) else value


class CommandReplyTests(unittest.TestCase):
    def test_exact_reply_is_observed_once_without_waiting_for_another_publication(self):
        bridge = DirectBridge([snapshot(1), snapshot(3)], snapshot(2, ack='request'))
        ledger, observed, events = MemoryLedger(), [], []
        ledger.observe = Mock(wraps=ledger.observe)
        client = ProtocolClient(bridge, on_snapshot=observed.append,
                                on_event=lambda *event: events.append(event), ledger=ledger)
        result = client.command('SCAN', request_id='request')
        self.assertEqual(result['seq'], 2)
        self.assertEqual(bridge.read_snapshot.call_count, 1)
        self.assertEqual([value['seq'] for value in observed], [1, 2])
        self.assertEqual(ledger.observe.call_count, 2)
        self.assertIs(client.last_snapshot, result)
        self.assertEqual(client.freshness.seq, 2)
        self.assertEqual([event[0] for event in events], ['command_sent', 'command_confirmed'])
        self.assertEqual(client.snapshot()['seq'], 3)
        self.assertEqual(bridge.read_snapshot.call_count, 2)
        self.assertEqual(len(bridge.commands), 1)

    def test_none_from_legacy_bridge_keeps_fresh_snapshot_fallback(self):
        bridge = DirectBridge([snapshot(1), snapshot(2, ack='request')], None)
        result = ProtocolClient(bridge).command('SCAN', request_id='request')
        self.assertEqual(result['seq'], 2)
        self.assertEqual(bridge.read_snapshot.call_count, 2)
        self.assertEqual(len(bridge.commands), 1)

    def test_malformed_stale_other_session_or_other_request_reply_never_confirms(self):
        for reply in ('invalid-json', snapshot(1, ack='request'),
                      snapshot(2, ack='request', session='reloaded'), snapshot(2, ack='other')):
            with self.subTest(reply=reply):
                bridge = DirectBridge([snapshot(1)], reply)
                confirmed = []
                client = ProtocolClient(bridge, on_event=lambda *event: confirmed.append(event[0]))
                with self.assertRaises(ValidationError):
                    client.command('SCAN', request_id='request')
                self.assertEqual(confirmed, ['command_sent'])
                self.assertEqual(bridge.read_snapshot.call_count, 1)
                self.assertEqual(len(bridge.commands), 1)
                self.assertTrue(client.last_command['submitted'])
                self.assertEqual(bridge.actions, 0)

    def test_direct_reply_does_not_relax_the_next_passive_read(self):
        bridge = DirectBridge([snapshot(1), snapshot(2, ack='request')], snapshot(2, ack='request'))
        client = ProtocolClient(bridge)
        client.command('SCAN', request_id='request')
        with self.assertRaisesRegex(ValidationError, '快照未更新'):
            client.snapshot()

    @staticmethod
    def ready(seq, **changes):
        return snapshot(seq, running=True, phase='ready', pending='buy', **changes)

    def test_arm_keeps_preparation_fresh_baseline_gate_input_probe_and_post_action_read(self):
        bridge = DirectBridge([self.ready(1), self.ready(2),
                               snapshot(4, running=True, phase='wait', pending='buy', transaction=True)],
                              lambda b: self.ready(3, ack=b.commands[-1].split('|')[1]))
        ledger, observed, boundaries = MemoryLedger(), [], []
        bridge.action_key = 0x75
        bridge._input_available = Mock(side_effect=lambda **_: boundaries.append('input_probe'))
        bridge._tap = Mock(side_effect=lambda _: boundaries.append('key'))
        bridge.action = WindowsBridge.action.__get__(bridge)
        def prepare(value):
            self.assertEqual(ledger.state['pending']['actionId'], value['actionId'])
            boundaries.append('durable_prepare')
        def gate(value, send):
            self.assertIsNotNone(ledger.state['pending'])
            boundaries.append('gate')
            send()
            return True
        client = ProtocolClient(bridge, ledger=ledger, on_prepare=prepare,
                                action_gate=gate, on_snapshot=lambda value: observed.append(value['seq']))
        result = client.step()
        self.assertEqual(result['phase'], 'wait')
        self.assertEqual(bridge.read_snapshot.call_count, 3)
        self.assertEqual(observed, [1, 2, 3, 4])
        self.assertEqual(boundaries, ['durable_prepare', 'gate', 'input_probe', 'key'])
        bridge._input_available.assert_called_once_with(require_ah=True)
        bridge._tap.assert_called_once_with(bridge.action_key)
        self.assertEqual(len(bridge.commands), 1)

    def test_arm_reply_changed_action_or_intent_never_reaches_key(self):
        for changes in ({'actionId': 'other'}, {'runId': 'other'}, {'ah': False},
                        {'intent': {'itemId': 3371, 'qty': 2, 'total': 38, 'price': 19}}):
            with self.subTest(changes=changes):
                bridge = DirectBridge([self.ready(1), self.ready(2)],
                    lambda b: self.ready(3, ack=b.commands[-1].split('|')[1], **changes))
                ledger = MemoryLedger()
                client = ProtocolClient(bridge, ledger=ledger)
                with self.assertRaises(ValidationError):
                    client.step()
                self.assertEqual(bridge.actions, 0)
                self.assertIsNone(ledger.state['pending'])


class BridgeReplyTests(unittest.TestCase):
    def test_send_returns_only_the_exact_closed_reply_newer_than_its_receiver(self):
        bridge = test_desktop.BridgeBoundaryTests().bridge()
        nonce = 'a' * 32
        ready = frame(2)
        ready['value']['telemetry'].update(receiverNonce=nonce, bootstrapNonce=nonce,
            receiverReady=True, uiBusy=False, receiverRemaining=2.9)
        complete = frame(3, ack='request')
        bridge._input_available, bridge._burst = Mock(), Mock()
        bridge._update_keys = Mock()
        bridge._wait_frame = Mock(side_effect=[ready, complete])
        with patch('wow_auction.bridge.winbridge.uuid.uuid4', return_value=Mock(hex=nonce)):
            result = bridge.send_command('WAA1|request|SCAN')
        self.assertEqual(result, complete['text'])
        self.assertIs(bridge._last_frame, complete)
        bridge._update_keys.assert_called_once_with(complete['value'])
        self.assertEqual(bridge._wait_frame.call_args.kwargs,
            {'ack': 'request', 'minimum': ready, 'closed': True, 'require_anchor': True, 'timeout': 4})
        self.assertTrue(bridge.last_command_submission['submitted'])

    def test_incompatible_key_mapping_in_direct_reply_fails_after_submission(self):
        bridge = test_desktop.BridgeBoundaryTests().bridge()
        nonce = 'a' * 32
        ready = frame(2)
        ready['value']['telemetry'].update(receiverNonce=nonce, bootstrapNonce=nonce,
            receiverReady=True, uiBusy=False, receiverRemaining=2.9)
        complete = frame(3, ack='request')
        complete['value']['telemetry']['keys'] = {'mode': 'incompatible'}
        bridge._input_available, bridge._burst = Mock(), Mock()
        bridge._wait_frame = Mock(side_effect=[ready, complete])
        with patch('wow_auction.bridge.winbridge.uuid.uuid4', return_value=Mock(hex=nonce)):
            with self.assertRaises(BridgeError):
                bridge.send_command('WAA1|request|SCAN')
        self.assertTrue(bridge.last_command_submission['submitted'])
        self.assertEqual(bridge._burst.call_count, 2)

    def test_stop_after_exact_ack_read_is_checked_before_exposing_the_reply(self):
        bridge = test_desktop.BridgeBoundaryTests().bridge()
        nonce = 'a' * 32
        ready = frame(2)
        ready['value']['telemetry'].update(receiverNonce=nonce, bootstrapNonce=nonce,
            receiverReady=True, uiBusy=False, receiverRemaining=2.9)
        bridge._input_available, bridge._burst, bridge._update_keys = Mock(), Mock(), Mock()
        bridge._wait_frame = Mock(side_effect=[ready, frame(3, ack='request')])
        bridge._check_stop.side_effect = InputStopped('fixture stop after ack read')
        with patch('wow_auction.bridge.winbridge.uuid.uuid4', return_value=Mock(hex=nonce)):
            with self.assertRaises(InputStopped):
                bridge.send_command('WAA1|request|SCAN')
        self.assertTrue(bridge.last_command_submission['submitted'])
        bridge._update_keys.assert_not_called()

    def test_post_send_acceptance_failure_stays_submitted_and_keeps_existing_preparation(self):
        for failure in ('stale', 'replaced', 'injected'):
            with self.subTest(failure=failure):
                bridge = test_desktop.BridgeBoundaryTests().bridge()
                before = snapshot(1, running=True, phase='ready', pending='buy')
                bridge.read_snapshot = Mock(return_value=json.dumps(before))
                bridge._last_frame = frame(1)
                bridge._input_available, bridge._burst, bridge.action = Mock(), Mock(), Mock()
                nonce = 'a' * 32
                ready = frame(2)
                ready['value']['telemetry'].update(receiverNonce=nonce, bootstrapNonce=nonce,
                    receiverReady=True, uiBusy=False, receiverRemaining=2.9)
                complete = frame(3, ack='arm-request', running=True, phase='ready', pending='buy')
                def wait(**match):
                    if 'receiver_nonce' in match:
                        return ready
                    if failure != 'injected':
                        bridge._last_frame = complete if failure == 'stale' else frame(4)
                    return complete
                bridge._wait_frame = Mock(side_effect=wait)
                if failure == 'injected':
                    bridge._accept_frame = Mock(side_effect=SnapshotUnavailable('fixture late acceptance failure'))
                ledger = MemoryLedger()
                ledger.prepare(before)
                prepared = copy.deepcopy(ledger.state['pending'])
                client = ProtocolClient(bridge, ledger=ledger)
                with patch('wow_auction.bridge.winbridge.uuid.uuid4', return_value=Mock(hex=nonce)):
                    with self.assertRaises(BridgeError) as error:
                        client.command('ARM', action_id=before['actionId'], expected_action=before,
                                       request_id='arm-request')
                self.assertNotIsInstance(error.exception, SnapshotUnavailable)
                self.assertIsInstance(error.exception.__cause__, SnapshotUnavailable)
                self.assertTrue(bridge.last_command_submission['submitted'])
                self.assertTrue(client.last_command['submitted'])
                self.assertEqual(ledger.state['pending'], prepared)
                self.assertEqual(bridge._burst.call_count, 2)
                bridge.action.assert_not_called()
                bridge.read_snapshot.assert_called_once_with()

    def test_passive_acceptance_failure_keeps_snapshot_unavailable_classification(self):
        bridge = test_desktop.BridgeBoundaryTests().bridge()
        before = frame(1)
        bridge._reader.anchor = {'session': 'test-session'}
        bridge._last_frame, bridge._read_totals = before, None
        bridge._snapshot_budget = None
        bridge._wait_frame = Mock(return_value=before)
        bridge._update_keys = Mock()
        with self.assertRaises(SnapshotUnavailable):
            bridge.read_snapshot()
        self.assertIs(bridge._last_frame, before)
        self.assertIsNone(bridge._snapshot_budget)
        self.assertIsNone(bridge._read_totals)
        bridge._update_keys.assert_not_called()
        bridge._post.assert_not_called()

    def test_shared_acceptance_keeps_budget_key_checks_watermark_and_stale_session_cleanup(self):
        for active_budget in (False, True):
            with self.subTest(active_budget=active_budget):
                bridge = test_desktop.BridgeBoundaryTests().bridge()
                bridge._last_frame, bridge._stale_sessions = frame(1), {'old': (3, 3)}
                bridge._snapshot_budget = {'deadline': 100} if active_budget else None
                bridge._snapshot_remaining, bridge._update_keys = Mock(), Mock()
                complete = frame(2)
                self.assertEqual(bridge._accept_frame(complete), complete['text'])
                self.assertIs(bridge._last_frame, complete)
                self.assertEqual(bridge._stale_sessions, {})
                bridge._update_keys.assert_called_once_with(complete['value'])
                if active_budget:
                    bridge._snapshot_remaining.assert_called_once_with()
                else:
                    bridge._check_stop.assert_called_once_with()
                with self.assertRaises(SnapshotUnavailable):
                    bridge._accept_frame(complete)

    def test_real_memory_match_rejects_replayed_changed_session_and_unclosed_acks(self):
        for change in ('sequence', 'published', 'session', 'ack', 'receiver'):
            with self.subTest(change=change):
                bridge = test_desktop.BridgeBoundaryTests().bridge()
                reader, before, budget, _ = test_desktop.MemoryEnvelopeTests().anchor_reader()
                reader.anchor = reader._learn_anchor(before, budget)
                before = copy.deepcopy(before)
                before['value']['ack'] = 'request'
                newer = copy.deepcopy(before)
                newer['value']['seq'] += 1
                newer['published'] += 1
                stale = copy.deepcopy(newer)
                if change == 'sequence':
                    stale['value']['seq'] = before['value']['seq']
                elif change == 'published':
                    stale['published'] = before['published']
                elif change == 'session':
                    stale['value']['session'] = 'reloaded'
                elif change == 'ack':
                    stale['value']['ack'] = 'other'
                else:
                    stale['value']['telemetry']['receiverReady'] = True
                reader._anchor_candidate = Mock(side_effect=[stale, newer])
                reader._candidate = Mock(side_effect=AssertionError('heap fallback forbidden'))
                bridge._reader, bridge._last_frame, bridge._read_totals = reader, before, None
                bridge._snapshot_budget = None
                result = bridge._wait_frame(ack='request', minimum=before, closed=True, require_anchor=True)
                self.assertIs(result, newer)
                self.assertEqual(reader._anchor_candidate.call_count, 2)
                reader._candidate.assert_not_called()
                bridge._post.assert_not_called()


class EagerFrameTests(unittest.TestCase):
    def clock_bridge(self):
        bridge = test_desktop.BridgeBoundaryTests().bridge()
        now = [0.0]
        bridge.delay.side_effect = lambda seconds: now.__setitem__(0, now[0] + seconds)
        return bridge, now

    def test_available_exact_frame_returns_without_any_delay(self):
        bridge, now = self.clock_bridge()
        current = frame(2, ack='request')
        bridge._find = Mock(return_value=current)
        with patch('wow_auction.bridge.winbridge.time.monotonic', side_effect=lambda: now[0]):
            result = bridge._wait_frame(ack='request', closed=True, require_anchor=True)
        self.assertIs(result, current)
        self.assertEqual(now[0], 0)
        bridge.delay.assert_not_called()
        self.assertEqual(bridge._find.call_count, 1)

    def test_missing_frame_retains_original_first_retry_and_bounded_expansion(self):
        bridge, now = self.clock_bridge()
        missing = BridgeError('not published')
        missing.__cause__ = MemoryBridgeError('not published')
        bridge._find = Mock(side_effect=missing)
        with patch('wow_auction.bridge.winbridge.time.monotonic', side_effect=lambda: now[0]):
            with self.assertRaises(BridgeTimeout):
                bridge._wait_frame(ack='request', timeout=1)
        self.assertEqual(bridge.delay.call_args_list[0].args, (0.1,))
        self.assertAlmostEqual(now[0], 1)
        expanded = [call for call in bridge._find.call_args_list if not call.kwargs['cache_only']]
        self.assertEqual(len(expanded), 1)

    def test_stop_is_not_delayed_by_the_eager_probe(self):
        bridge, now = self.clock_bridge()
        bridge._find = Mock(side_effect=InputStopped('fixture stop'))
        with patch('wow_auction.bridge.winbridge.time.monotonic', side_effect=lambda: now[0]):
            with self.assertRaises(InputStopped):
                bridge._wait_frame(ack='request')
        bridge.delay.assert_not_called()


if __name__ == '__main__':
    unittest.main()
