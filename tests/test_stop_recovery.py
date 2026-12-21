"""Stop-only transport and failed-attempt recovery; no game access or real input."""
import json
import threading
import unittest
from unittest.mock import Mock, patch

from wow_auction.desktop import Config, ProtocolClient, ValidationError, parse_snapshot
from tests.test_desktop import FakeBridge, MemoryLedger, snapshot
from tests.test_hot_update import driver, ready
from wow_auction.bridge.winbridge import BridgeError, InputStopped, SnapshotUnavailable, WindowsBridge


def current(seq=1, **changes):
    value = snapshot(seq, **changes)
    value["telemetry"].update(stopVersion=1, autonomousRecoveryVersion=1)
    return value


def stopped(seq=2, **changes):
    def result(bridge):
        return current(seq, ack=bridge.commands[-1].split('|')[1], **changes)
    return result


class StopBridge(FakeBridge):
    stop_snapshot = FakeBridge.read_snapshot
    send_stop = FakeBridge.send_command


class StopChannelTests(unittest.TestCase):
    def bridge(self):
        bridge = object.__new__(WindowsBridge)
        bridge._closed = False
        bridge.stop = threading.Event()
        bridge.stop.set()
        bridge.emergency = Mock()
        bridge.emergency.pressed.return_value = True
        return bridge

    def test_f12_allows_only_stop_handshake_without_unlatching(self):
        bridge = self.bridge()
        events = []
        def send(text):
            bridge._check_stop()
            events.append(text)
            with self.assertRaises(InputStopped):
                bridge.action()
            with self.assertRaises(InputStopped):
                bridge.jump()
        bridge.send_command = send
        bridge.read_snapshot = lambda: bridge._check_stop() or 'fresh-stop-snapshot'
        with self.assertRaises(InputStopped):
            bridge._check_stop()
        self.assertEqual(bridge.stop_snapshot(), 'fresh-stop-snapshot')
        bridge.send_stop('WAA1|request|STOP')
        bridge.send_stop('WAA1|request|PAUSE')
        self.assertEqual(events, ['WAA1|request|STOP', 'WAA1|request|PAUSE'])
        self.assertTrue(bridge.stop.is_set())
        with self.assertRaises(InputStopped):
            bridge._check_stop()
        bridge.emergency.begin_request.assert_not_called()

    def test_channel_rejects_other_commands_and_restores_after_failure(self):
        bridge = self.bridge()
        bridge.send_command = Mock(side_effect=BridgeError('connection'))
        for text in ('WAA1|x|ARM|1', 'WAA1|x|START', 'WAA1|x|STOP|START',
                     'WAA1||STOP', 'WAA1|x\n|STOP', 'WAA1|中|STOP'):
            with self.subTest(text=text), self.assertRaises(BridgeError):
                bridge.send_stop(text)
        bridge.send_command.assert_not_called()
        with self.assertRaises(BridgeError):
            bridge.send_stop('WAA1|x|STOP')
        with self.assertRaises(InputStopped):
            bridge._check_stop()
        with bridge._stop_channel():
            bridge._check_stop()
            failures = []
            def other_thread():
                try:
                    bridge._check_stop()
                except InputStopped:
                    failures.append(True)
            worker = threading.Thread(target=other_thread)
            worker.start()
            worker.join(1)
            self.assertEqual(failures, [True])


class StopConfirmationTests(unittest.TestCase):
    def test_exact_new_ack_stops_even_when_house_closed(self):
        bridge = StopBridge([current(1, ah=False, running=True), stopped(2, ah=False)])
        client = ProtocolClient(bridge)
        result = client.stop_automation('stop-request')
        self.assertFalse(result['running'])
        self.assertEqual(bridge.commands, ['WAA1|stop-request|STOP'])
        self.assertEqual(bridge.actions, 0)

    def test_old_ack_other_session_and_unsettled_state_are_not_success(self):
        cases = [{'ack': 'old'}, {'running': True}, {'transaction': True}, {'unknown': True},
                 {'pending': 'buy'}, {'session': 'other-session'}, {'error': 'failed'}, {'seq': 1}]
        for changes in cases:
            result = current(2, ack='stop-request')
            result.update(changes)
            if changes.get('pending'):
                result = current(2, ack='stop-request', pending='buy')
            bridge = StopBridge([current(), result])
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                ProtocolClient(bridge).stop_automation('stop-request')
            self.assertEqual(bridge.actions, 0)

    def test_old_plugin_is_not_reported_stopped(self):
        value = snapshot()
        value['telemetry'].pop('stopVersion')
        bridge = StopBridge([value, stopped()])
        with self.assertRaisesRegex(ValidationError, '完整停止协议'):
            ProtocolClient(bridge).stop_automation('stop-request')
        self.assertEqual(bridge.commands, ['WAA1|stop-request|PAUSE'])

    def test_old_plugin_can_be_read_but_cannot_receive_active_commands(self):
        for capability in ('stopVersion', 'autonomousRecoveryVersion'):
            for operation in ('CONFIG', 'START', 'RESUME', 'SCAN', 'ARM', 'CANCELNEW', 'RECHECK', 'RESET'):
                value = current()
                value['telemetry'].pop(capability)
                bridge = FakeBridge([value])
                client = ProtocolClient(bridge)
                with self.subTest(operation=operation, capability=capability), self.assertRaisesRegex(ValidationError, '单次异常跳过'):
                    client.command(operation, run_id='fixture-run')
                self.assertEqual((bridge.commands, bridge.actions), ([], 0))

    def test_reload_uses_current_same_process_session_without_old_business_freshness(self):
        bridge = StopBridge([current(3, session='reloaded'), stopped(4, session='reloaded')])
        client = ProtocolClient(bridge)
        client.freshness.session, client.freshness.seq = 'old-session', 999
        result = client.stop_automation('stop-request', expected_session='old-session')
        self.assertEqual(result['session'], 'reloaded')
        self.assertEqual(client.freshness.session, 'reloaded')
        self.assertEqual(bridge.commands, ['WAA1|stop-request|STOP'])

    def test_business_disk_or_callback_failure_never_prevents_stop(self):
        for stage in ('event', 'snapshot', 'ledger'):
            bridge = StopBridge([current(1, running=True), stopped()])
            book = MemoryLedger()
            callback = Mock(side_effect=OSError('disk full'))
            client = ProtocolClient(bridge, ledger=book,
                on_event=callback if stage == 'event' else None,
                on_snapshot=callback if stage == 'snapshot' else None)
            if stage == 'ledger':
                book.observe = callback
            result = client.stop_automation('stop-request')
            with self.subTest(stage=stage):
                self.assertFalse(result['running'])
                self.assertIn('stopAuditError', result)
                self.assertEqual(bridge.commands, ['WAA1|stop-request|STOP'])
                self.assertEqual(bridge.actions, 0)

    def test_invalid_business_data_never_prevents_stop_and_is_reported_after_ack(self):
        baseline = current(1, running=True, items='invalid', receipts='invalid')
        def ack(bridge):
            return current(2, ack='stop-request', failedAttempts='invalid')
        bridge = StopBridge([baseline, ack])
        result = ProtocolClient(bridge).stop_automation('stop-request')
        self.assertEqual(result['ack'], 'stop-request')
        self.assertIn('stopAuditError', result)
        self.assertEqual(bridge.commands, ['WAA1|stop-request|STOP'])

    def test_malformed_pre_stop_state_cannot_block_the_stop_command(self):
        for changes in ({'error': 'x' * 513}, {'pendingTx': 'corrupt'}, {'pending': None}, {'running': 'corrupt'}):
            bridge = StopBridge([current(1, **changes), stopped()])
            result = ProtocolClient(bridge).stop_automation('stop-request')
            with self.subTest(changes=changes):
                self.assertEqual(result['ack'], 'stop-request')
                self.assertFalse(result['running'])
                self.assertEqual(bridge.commands, ['WAA1|stop-request|STOP'])

    def test_end_f12_and_shutdown_preserve_stop_with_bounded_retry(self):
        for trigger in ('end', 'f12', 'shutdown'):
            run = driver()
            run.client.stop_automation.side_effect = SnapshotUnavailable('offline')
            if trigger == 'f12':
                run.emergency.latched.set()
                run.emergency.generation += 1
                run.stop.set()
                run._queue_game_stop(run.emergency.generation)
            else:
                run.pause()
                if trigger == 'shutdown':
                    run.shutdown.set()
            for now in (0, 0.5, 1, 2, 4, 100, 1000):
                with patch('wow_auction.desktop.time.monotonic', return_value=now):
                    run._service_game_stop()
            with self.subTest(trigger=trigger):
                self.assertEqual(run.client.stop_automation.call_count, 3)
                self.assertTrue(run.stop.is_set())
                self.assertFalse(run.active or run._game_stop['confirmed'])
                self.assertEqual(run.emergency.latched.is_set(), trigger == 'f12')
                self.assertIn('游戏侧停止尚未确认', run.notify.call_args.args[0])

    def test_success_and_explicit_new_start_cannot_be_undone_by_stale_retry(self):
        run = driver()
        run.pause()
        run.client.stop_automation.return_value = current(2)
        run._service_game_stop()
        self.assertTrue(run._game_stop['confirmed'])
        self.assertTrue(run.stop.is_set())
        for _ in range(3):
            run._service_game_stop()
        run.client.stop_automation.assert_called_once()
        run._game_stop['confirmed'] = False
        run.emergency.generation += 1
        run._service_game_stop()
        run.client.stop_automation.assert_called_once()

    def test_new_explicit_request_invalidates_previous_confirmed_stop(self):
        run = driver()
        generation = run.pause()
        run.client.stop_automation.return_value = current(2)
        run._service_game_stop()
        self.assertTrue(run._game_stop['confirmed'])
        run.client.command.return_value = run.client.last_snapshot = current(3)
        run._job('explicit-scan', 'SCAN', run.config, generation, True)
        self.assertIsNone(run._game_stop)
        run.active = True
        run._recover_later = Mock(return_value=False)
        run._failure(ValidationError('fatal'))
        run._service_game_stop()
        self.assertEqual(run.client.stop_automation.call_count, 2)
        self.assertTrue(run._game_stop['confirmed'])

    def test_driver_reports_confirmed_stop_when_request_log_cannot_be_written(self):
        run = driver()
        run.client.stop_automation.return_value = current(2)
        run.journal.event.side_effect = OSError('disk full')
        result = run._job('stop-request', 'PAUSE', None, 0, False)
        self.assertTrue(run._game_stop['confirmed'])
        self.assertIn('stopAuditError', result)
        self.assertTrue(run.stop.is_set())


class FailureRecoveryTests(unittest.TestCase):
    def record(self, pending, **changes):
        kind = 'buy' if pending['pending'] in {'buy', 'confirm'} else pending['pending']
        return {'sourceSession': pending['session'], 'actionId': pending['actionId'],
                'kind': kind, 'status': 'unconfirmed', 'at': 1,
                **{key: pending['intent'][key] for key in ('itemId', 'qty', 'price', 'total')}, **changes}

    def test_exact_failure_archives_local_intent_without_counting_success(self):
        for kind in ('confirm', 'sell', 'cancel'):
            book = MemoryLedger()
            book.prepare({**ready(), 'pending': kind})
            pending = book.state['pending'].copy()
            record = self.record(pending)
            events = []
            value = current(2, session='new-session', failedAttempts=[record])
            client = ProtocolClient(FakeBridge([value]), ledger=book,
                on_event=lambda event, data: events.append((event, data)))
            client.snapshot()
            with self.subTest(kind=kind):
                self.assertIsNone(book.state['pending'])
                self.assertEqual((book.state['spent'], book.state['buyCount']), (0, 0))
                self.assertEqual(events[0][0], 'action_failed')
                self.assertEqual(events[0][1]['pending'], pending)
                self.assertFalse(events[0][1]['confirmed'])

    def test_mismatched_or_still_active_failure_never_releases_record(self):
        for change in ({'sourceSession': 'wrong'}, {'actionId': 'other'}, {'qty': 4}, {'kind': 'buy'}):
            book = MemoryLedger()
            book.prepare(ready())
            record = self.record(book.state['pending'], **change)
            book.observe(current(2, failedAttempts=[record]))
            self.assertIsNotNone(book.state['pending'])
        for change in ({'unknown': True}, {'transaction': True}):
            book = MemoryLedger()
            book.prepare(ready())
            record = self.record(book.state['pending'])
            book.observe(current(2, failedAttempts=[record], **change))
            self.assertIsNotNone(book.state['pending'])

    def test_orphan_confirm_recovers_after_two_fresh_quiet_frames(self):
        run = driver()
        run.ledger.prepare({**ready(), 'pending': 'confirm'})
        bridge = FakeBridge([current(2, running=True), current(3, running=True)])
        bridge.assert_ready = Mock()
        run.bridge = bridge
        events = []
        run.client = ProtocolClient(bridge, ledger=run.ledger,
            on_event=lambda event, data: events.append((event, data)))
        run._poll()
        self.assertIsNone(run.ledger.state['pending'])
        self.assertTrue(run.active)
        self.assertEqual((bridge.actions, bridge.commands), (0, []))
        self.assertEqual(events[0][0], 'action_failed')

    def test_failed_archive_write_preserves_local_intent(self):
        book = MemoryLedger()
        book.prepare({**ready(), 'pending': 'confirm'})
        record = self.record(book.state['pending'])
        client = ProtocolClient(FakeBridge([current(2, failedAttempts=[record])]), ledger=book,
            on_event=Mock(side_effect=OSError('disk full')))
        with self.assertRaises(OSError):
            client.snapshot()
        self.assertIsNotNone(book.state['pending'])

    def test_invalid_failure_archive_is_rejected_without_settling_intent(self):
        book = MemoryLedger()
        book.prepare(ready())
        record = self.record(book.state['pending'])
        for changes in ({'qty': 0}, {'kind': 'confirm'}, {'status': 'confirmed'}, {'sourceSession': ''}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                parse_snapshot(json.dumps(current(failedAttempts=[{**record, **changes}])))
        with self.assertRaises(ValidationError):
            parse_snapshot(json.dumps(current(failedAttempts=[record] * 101)))
        self.assertIsNotNone(book.state['pending'])


class SharedIntervalTests(unittest.TestCase):
    def test_explicit_jump_range_is_independent_of_legacy_cycle_fields(self):
        value = Config.parse({'interval': 40, 'interval_max': 80, 'jump_interval': 150,
                              'jump_interval_max': 210, 'budget': 23, 'game_exe': 'C:/fixture/Wow.exe', 'rules': []})
        self.assertEqual((value.jump_interval, value.jump_interval_max), (150, 210))
        self.assertNotIn('interval', value.to_dict())
        self.assertNotIn('interval_max', value.to_dict())
        self.assertEqual((value.budget, value.game_exe, value.rules), (23, 'C:/fixture/Wow.exe', ()))
        self.assertEqual(Config.parse(value.to_dict()), value)
        disabled = Config.parse({'interval': 40, 'interval_max': 80, 'jump_interval': 0})
        self.assertEqual((disabled.jump_interval, disabled.jump_interval_max), (0, 0))


if __name__ == '__main__':
    unittest.main()
