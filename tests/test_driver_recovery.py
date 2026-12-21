"""Run identity, bounded passive recovery and random deadlines; no game access."""
from dataclasses import replace
import json
import unittest
from unittest.mock import Mock, patch

from wow_auction.desktop import Config, ProtocolClient, ValidationError, make_command, parse_snapshot
from tests.test_desktop import FakeBridge, MemoryLedger, snapshot
from tests.test_hot_update import driver, ready
from tests.test_transport import frame
import tests.test_transport as transport
from wow_auction.bridge.winbridge import BridgeError, BridgeTimeout, InputStopped, ProcessChanged, SnapshotUnavailable


def attach(run, frames):
    bridge = FakeBridge(frames)
    bridge.assert_ready = bridge.wait_ready = Mock()
    bridge.recover_snapshot = bridge.read_snapshot
    run.bridge = bridge
    run.client = ProtocolClient(bridge, ledger=run.ledger)
    return bridge


def config_ack(seq):
    def value(bridge):
        request = bridge.commands[-1].split('|')[1]
        return snapshot(seq, ack=request, configAck=request, configRevision=2)
    return value


def start_ack(seq, **changes):
    def value(bridge):
        request = bridge.commands[-1].split('|')[1]
        return snapshot(seq, ack=request, runId='new-run', runStartRequest=request, running=True, **changes)
    return value


class RandomIntervalTests(unittest.TestCase):
    def test_defaults_legacy_fixed_values_and_positional_constructor(self):
        new = Config()
        self.assertEqual((new.interval, new.interval_max, new.jump_interval, new.jump_interval_max), (150, 210, 150, 210))
        old = Config.parse({'interval': 150, 'jump_interval': 180})
        self.assertEqual((old.interval_max, old.jump_interval_max), (150, 180))
        self.assertEqual(Config(300, 19, 0, '', ()).interval_max, 300)
        self.assertEqual(Config.parse({'jump_interval': 0}).jump_interval_max, 0)
        self.assertEqual(len(make_command('CONFIG', 'request', new).split('|')), 7)
        self.assertEqual(make_command('RESUME', 'request', run_id='session:run:2'), 'WAA1|request|RESUME|session:run:2')
        for fields in ({'interval': 200, 'interval_max': 199}, {'jump_interval': 0, 'jump_interval_max': 210},
                       {'interval_max': True}, {'jump_interval': 150, 'jump_interval_max': 90000}):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                Config.parse(fields)

    def test_jump_samples_one_deadline_then_resamples_after_success_or_edit(self):
        run = driver()
        run.config = Config(rules=(), jump_interval=150, jump_interval_max=210)
        run.client.snapshot.return_value = snapshot(running=True)
        with patch('wow_auction.desktop.time.monotonic', return_value=100), patch('wow_auction.desktop.random.randint', return_value=173) as choose:
            run._schedule_jump()
            self.assertEqual(run.next_jump, 273)
            for _ in range(5):
                run._poll()
            choose.assert_called_once_with(150, 210)
        run.bridge.jump.assert_not_called()
        with patch('wow_auction.desktop.time.monotonic', return_value=273), patch('wow_auction.desktop.random.randint', return_value=201) as choose:
            run._poll()
            self.assertEqual(run.next_jump, 474)
            choose.assert_called_once_with(150, 210)
        run.bridge.jump.assert_called_once()
        changed = replace(run.config, interval=30, interval_max=60)
        run.active = False
        run.update_config(changed)
        run.client.command.return_value = snapshot(2, running=True)
        with patch('wow_auction.desktop.time.monotonic', return_value=280), patch('wow_auction.desktop.random.randint', return_value=50):
            run._record_config_applied(run._pending_config, snapshot(configAck="new", configRevision=2))
        self.assertEqual(run.next_jump, 330)


class RunRecoveryTests(unittest.TestCase):
    def test_unexpected_failure_records_code_location_without_private_values(self):
        run = driver()
        run._ensure_bridge.side_effect = RuntimeError("private-test-value")
        try:
            run._start_auction_run("fixture", run.config, run.active_generation)
        except RuntimeError as exc:
            run._failure(exc)
        self.assertTrue(run.failed.is_set())
        self.assertRegex(run.failure_message, r"RuntimeError · desktop\.py:\d+")
        self.assertNotIn("private-test-value", run.failure_message)
        run.journal.event.assert_any_call("driver_stopped", {"message": run.failure_message})

    def test_recovery_replaces_wait_notice_once_for_the_same_run(self):
        run = driver()
        run.notify = Mock()
        run._failure(SnapshotUnavailable("temporary read"))
        self.assertIn("等待恢复", run.notify.call_args.args[0])
        run.notify.reset_mock()
        run.client.snapshot.return_value = snapshot(running=True)
        run._poll()
        run._poll()
        self.assertFalse(run.recovering)
        run.notify.assert_called_once_with("已恢复本轮运行，继续逐物品处理", generation=run.active_generation)
        run.client.command.assert_not_called()

    def test_transient_errors_keep_intent_with_capped_backoff(self):
        run = driver()
        with patch('wow_auction.desktop.time.monotonic', return_value=100):
            for delay in (2, 4, 8, 16, 30, 30):
                run._failure(SnapshotUnavailable('temporary read'))
                self.assertEqual(run.next_poll, 100 + delay)
                self.assertTrue(run.active and run.recovering)
                self.assertFalse(run.stop.is_set() or run.failed.is_set())
        self.assertEqual(run._run_id, 'fixture-run')
        run.client.command.assert_not_called()

    def test_closed_house_waits_without_commands_even_with_unresolved_record(self):
        run = driver()
        run.ledger.prepare(ready())
        pending = run.ledger.state['pending'].copy()
        bridge = attach(run, [snapshot(n, ah=False, unknown=True, transaction=True, running=False) for n in range(1, 7)])
        for now in (0, 30, 180, 3600, 86400, 999999):
            with patch('wow_auction.desktop.time.monotonic', return_value=now):
                run._poll()
            self.assertTrue(run.active and run.waiting_ah)
        self.assertEqual(run.ledger.state['pending'], pending)
        self.assertEqual((bridge.commands, bridge.actions), ([], 0))

    def test_start_closed_sends_first_start_only_after_open(self):
        run = driver()
        run.active = False
        bridge = attach(run, [snapshot(1, ah=False), snapshot(2, ah=False), snapshot(3),
            snapshot(4), config_ack(5), snapshot(6), start_ack(7)])
        run._job('explicit-start', 'START', run.config, 0, True)
        self.assertTrue(run.waiting_ah and run.active)
        self.assertEqual(bridge.commands, [])
        run._poll()
        self.assertEqual(bridge.commands, [])
        run._poll()
        self.assertEqual([value.split('|')[2] for value in bridge.commands], ['CONFIG', 'START'])
        self.assertEqual(run._run_id, 'new-run')
        self.assertFalse(run.waiting_ah or run.recovering)

    def test_start_ack_lost_adopts_exact_request_without_second_start(self):
        run = driver()
        run.active = False
        bridge = attach(run, [snapshot(1), snapshot(2), config_ack(3), snapshot(4),
            snapshot(5, running=True, runStartRequest='explicit-start', runId='new-run')])
        original = bridge.send_command
        def send(text):
            reply = original(text)
            if text.split('|')[2] == 'START':
                raise BridgeTimeout('ack lost after characters')
            return reply
        bridge.send_command = send
        with self.assertRaises(BridgeTimeout) as error:
            run._job('explicit-start', 'START', run.config, 0, True)
        run._failure(error.exception)
        self.assertTrue(run._starting['submitted'])
        run._poll()
        self.assertEqual(run._run_id, 'new-run')
        self.assertFalse(run.recovering)
        self.assertEqual([value.split('|')[2] for value in bridge.commands], ['CONFIG', 'START'])

    def test_unmatched_start_receipt_never_retries_start_or_adopts_old_run(self):
        run = driver()
        run._starting, run._run_id = {'request': 'new-start', 'submitted': True}, ''
        bridge = attach(run, [snapshot(n, running=True, runStartRequest='old-start') for n in range(1, 5)])
        for _ in range(4):
            with self.assertRaisesRegex(ValidationError, '不会重复开始') as error:
                run._poll()
            run._failure(error.exception)
        self.assertTrue(run.active and run.recovering)
        self.assertEqual((run._run_id, bridge.commands, bridge.actions), ('', [], 0))

    def test_start_proven_before_characters_retries_same_request_once(self):
        run = driver()
        run.active = False
        bridge = attach(run, [snapshot(1), snapshot(2), config_ack(3), snapshot(4),
            snapshot(5), snapshot(6), start_ack(7)])
        original, attempts = bridge.send_command, []
        def send(text):
            if text.split('|')[2] == 'START':
                attempts.append(text)
                if len(attempts) == 1:
                    bridge.last_command_submission = {'text': text, 'submitted': False}
                    raise BridgeError('bootstrap discovery failed before characters')
            return original(text)
        bridge.send_command = send
        with self.assertRaises(BridgeError) as error:
            run._job('explicit-start', 'START', run.config, 0, True)
        self.assertFalse(run._starting['submitted'])
        run._failure(error.exception)
        run._poll()
        self.assertEqual(attempts, ['WAA1|explicit-start|START'] * 2)
        self.assertEqual([value.split('|')[2] for value in bridge.commands], ['CONFIG', 'START'])
        self.assertFalse(run.recovering)

    def test_confirmed_persistent_receipt_settles_across_reload_before_resume(self):
        for pending_kind, receipt_kind in (('confirm', 'buy'), ('sell', 'sell')):
            with self.subTest(kind=pending_kind):
                run = driver()
                intent = {'itemId': 3372, 'qty': 5, 'price': 43, 'total': 215 if pending_kind == 'confirm' else 0}
                run.ledger.prepare({**ready(), 'pending': pending_kind, 'intent': intent})
                receipt = {'sourceSession': 'test-session', 'actionId': '3', 'kind': receipt_kind,
                    'status': 'confirmed', **intent, 'at': 10, 'auctionId': 0}
                run._read_failures, run.recovering = 3, True
                states = {'session': 'after-reload', 'receipts': [receipt]}
                bridge = attach(run, [snapshot(1, **states), snapshot(2, **states),
                    lambda b: snapshot(3, running=True, ack=b.commands[-1].split('|')[1], **states)])
                run.client.freshness.session, run.client.freshness.seq = 'test-session', 99
                run._poll()
                self.assertIsNone(run.ledger.state['pending'])
                self.assertFalse(run.recovering)
                self.assertEqual([value.split('|')[2] for value in bridge.commands], ['RESUME'])
                self.assertEqual(bridge.actions, 0)

    def test_partial_conflicting_unconfirmed_or_unknown_receipt_preserves_record(self):
        original = {'sourceSession': 'test-session', 'actionId': '3', 'kind': 'sell', 'status': 'confirmed',
                    'itemId': 3372, 'qty': 5, 'price': 43, 'total': 0, 'at': 10, 'auctionId': 0}
        cases = [([dict(original, **{key: value})], {}) for key, value in
                 (('sourceSession', 'other'), ('actionId', '4'), ('kind', 'buy'), ('itemId', 3371),
                  ('qty', 4), ('price', 44), ('total', 215), ('status', 'not_sent'))]
        cases += [([original, dict(original, qty=4)], {}), ([original], {'unknown': True}),
                  ([original], {'transaction': True}), ([original], {'pendingTx': {'actionId': '3'}})]
        for receipts, changes in cases:
            with self.subTest(receipts=receipts, changes=changes):
                book = MemoryLedger()
                book.prepare(ready())
                pending = book.state['pending'].copy()
                book.observe(snapshot(2, session='after-reload', receipts=receipts, **changes))
                self.assertEqual(book.state['pending'], pending)

    def test_quote_and_cancel_new_do_not_settle_from_generic_durable_receipt(self):
        for pending_kind, receipt_kind in (('buy', 'buy'), ('cancel', 'cancel')):
            book = MemoryLedger()
            intent = {'itemId': 3372, 'qty': 5, 'price': 43, 'total': 215}
            if pending_kind == 'cancel':
                intent.update(cancelNew=True, auctionId=12, postActionId='2')
            book.prepare({**ready(), 'pending': pending_kind, 'intent': intent})
            receipt = {'sourceSession': 'test-session', 'actionId': '3', 'kind': receipt_kind,
                       'status': 'confirmed', **intent, 'at': 10, 'auctionId': 12}
            book.observe(snapshot(2, session='after-reload', receipts=[receipt]))
            self.assertIsNotNone(book.state['pending'])

    def test_identical_duplicate_receipts_are_idempotent_but_metadata_conflicts_block(self):
        receipt = {'sourceSession': 'test-session', 'actionId': '3', 'kind': 'sell', 'status': 'confirmed',
                   'itemId': 3372, 'qty': 5, 'price': 43, 'total': 0, 'at': 10, 'auctionId': 12}
        for changes in ({}, {'at': 11}, {'auctionId': 13}):
            with self.subTest(changes=changes):
                book = MemoryLedger()
                book.prepare(ready())
                book.observe(snapshot(2, session='after-reload', receipts=[receipt, dict(receipt, **changes)]))
                self.assertEqual(book.state['pending'] is None, not changes)

    def test_reload_resumes_same_run_only_and_preserves_history_and_run_spend(self):
        run = driver()
        run._read_failures, run.recovering = 3, True
        def state(seq, **changes):
            return snapshot(seq, session='reloaded', spent=163, buyCount=11, runSpent=26, runBuyCount=2, **changes)
        bridge = attach(run, [state(1), state(2),
            lambda b: state(3, running=True, ack=b.commands[-1].split('|')[1])])
        run.client.freshness.session, run.client.freshness.seq = 'test-session', 99
        run._poll()
        self.assertEqual([value.split('|')[2:] for value in bridge.commands], [['RESUME', 'fixture-run']])
        self.assertEqual(run.ledger.state['spent'], 163)
        self.assertEqual(run.client.last_snapshot['runSpent'], 26)
        self.assertTrue(run.active)
        self.assertFalse(run.recovering)

    def test_wrong_run_or_missing_capability_waits_without_trading(self):
        for change in ({'runId': 'other-run'}, {'telemetry': {**snapshot()['telemetry'], 'recoveryVersion': 0}},
                       {'telemetry': {**snapshot()['telemetry'], 'randomIntervalVersion': 0}},
                       {'telemetry': {**snapshot()['telemetry'], 'fairSchedulingVersion': 0}}):
            run = driver()
            bridge = attach(run, [snapshot(running=True, **change)])
            with self.assertRaises(ValidationError) as error:
                run._poll()
            run._failure(error.exception)
            self.assertTrue(run.active and run.recovering)
            self.assertEqual((bridge.commands, bridge.actions), ([], 0))

    def test_pending_record_waits_for_exact_late_receipt_then_recovers(self):
        run = driver()
        run.ledger.prepare(ready())
        legacy = {**snapshot()['telemetry'], 'autonomousRecoveryVersion': 0}
        bridge = attach(run, [snapshot(2, running=True, unknown=True),
            snapshot(3, running=True, lastResult={'actionId': '4', 'status': 'confirmed'}, telemetry=legacy),
            snapshot(4, running=True, lastResult={'actionId': '3', 'status': 'confirmed'})])
        for _ in range(2):
            with self.assertRaises(ValidationError) as error:
                run._poll()
            run._failure(error.exception)
            self.assertIsNotNone(run.ledger.state['pending'])
        run._poll()
        self.assertIsNone(run.ledger.state['pending'])
        self.assertFalse(run.recovering)
        self.assertEqual((bridge.commands, bridge.actions), ([], 0))

    def test_running_with_temporary_error_uses_idempotent_resume(self):
        run = driver()
        bridge = attach(run, [snapshot(1, running=True, error='temporary query failure'),
            snapshot(2, running=True, error='temporary query failure'),
            lambda b: snapshot(3, running=True, ack=b.commands[-1].split('|')[1])])
        run._poll()
        self.assertFalse(run.recovering)
        self.assertEqual(bridge.commands[0].split('|')[2:], ['RESUME', 'fixture-run'])

    def test_process_replacement_closes_old_handle_without_erasing_identity(self):
        run = driver()
        old = Mock()
        run.bridge = old
        run._failure(ProcessChanged('process replaced'))
        old.close.assert_called_once()
        self.assertIsNone(run.bridge)
        self.assertEqual(run._read_failures, 3)
        self.assertEqual(run._run_id, 'fixture-run')
        self.assertTrue(run.active and run.recovering)

    def test_end_or_f12_cannot_be_undone_by_recovery_or_late_resume(self):
        for f12 in (False, True):
            run = driver()
            run._failure(SnapshotUnavailable('temporary'))
            if f12:
                run.emergency.cancel_requests()
                run.emergency.latched.set()
            else:
                run.pause()
            run.client.snapshot.return_value = snapshot(running=False)
            run._poll()
            self.assertFalse(run.active and not run.stop.is_set())
            run.client.command.assert_not_called()
        run = driver()
        run.client.snapshot.return_value = snapshot(running=False)
        def late(*args, **kwargs):
            run.pause()
            return snapshot(2, running=True)
        run.client.command.side_effect = late
        with self.assertRaises(InputStopped):
            run._poll()
        self.assertFalse(run.active or run.recovering)


class PassiveRecoveryTests(unittest.TestCase):
    def test_frozen_anchor_is_excluded_only_after_fresh_frame_timeout(self):
        bridge = transport.PassiveTransportTests().bridge()
        old, new, current = frame(2), frame(1), frame(2)
        new['value']['session'] = current['value']['session'] = 'new-session'
        bridge._find = Mock(side_effect=[old, new])
        bridge._wait_frame = Mock(side_effect=[BridgeTimeout('frozen old anchor'), current])
        bridge._update_keys, bridge.send_command = Mock(), Mock()
        self.assertEqual(bridge.recover_snapshot(), 'fixture')
        self.assertNotIn('exclude_session', bridge._find.call_args_list[0].kwargs)
        self.assertEqual(bridge._find.call_args_list[1].kwargs['exclude_session'], 'test-session')
        self.assertEqual(bridge._wait_frame.call_args_list[1].kwargs['minimum'], new)
        bridge.send_command.assert_not_called()
        bridge._post.assert_not_called()

    def test_candidate_without_second_fresh_frame_never_replaces_last_frame(self):
        bridge = transport.PassiveTransportTests().bridge()
        before = bridge._last_frame
        bridge._find = Mock(return_value=frame(2))
        bridge._wait_frame = Mock(side_effect=BridgeTimeout('not progressing'))
        bridge.send_command = Mock()
        with self.assertRaises(SnapshotUnavailable):
            bridge.recover_snapshot()
        self.assertIs(bridge._last_frame, before)
        bridge.send_command.assert_not_called()

    def test_command_stage_distinguishes_bootstrap_failure_from_text_delivery(self):
        for submitted in (False, True):
            bridge = FakeBridge([snapshot()])
            def send(text):
                bridge.last_command_submission = {'text': text, 'submitted': submitted}
                raise BridgeTimeout('fixture bounded timeout')
            bridge.send_command = send
            client = ProtocolClient(bridge, ledger=MemoryLedger())
            with self.assertRaises(BridgeTimeout):
                client.command('START', request_id='one-request')
            self.assertEqual(client.last_command['submitted'], submitted)

    def test_windows_bootstrap_failure_records_no_command_characters_sent(self):
        bridge = transport.PassiveTransportTests().bridge()
        bridge._input_available = Mock()
        bridge._burst = Mock(side_effect=BridgeError('bootstrap interrupted'))
        with self.assertRaises(BridgeError):
            bridge.send_command('WAA1|request|START')
        self.assertEqual(bridge.last_command_submission, {'text': 'WAA1|request|START', 'submitted': False})
        self.assertFalse(any(message == bridge.WM_CHAR for message, _, _ in bridge._burst.call_args.args[0]))

    def test_input_cannot_start_when_ah_closed_between_snapshot_and_key(self):
        for name in ('action', 'jump', 'send_command'):
            bridge = transport.PassiveTransportTests().bridge()
            closed = frame(2)
            closed['value']['ah'] = False
            bridge._find = Mock(return_value=closed)
            bridge._burst = Mock()
            with self.assertRaises(BridgeError):
                getattr(bridge, name)(*(['WAA1|request|START'] if name == 'send_command' else []))
            bridge._burst.assert_not_called()


if __name__ == '__main__':
    unittest.main()
