"""UI stop callbacks stay input-only; the existing worker owns durable closure."""
import copy
import json
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import Mock, patch
import uuid

import tests.test_rule_progress as progress_tests
from tests.test_accounting import sale
from tests.test_desktop import snapshot
from wow_auction.desktop import RequestCancelled, parse_snapshot
from wow_auction.bridge.winbridge import BridgeError
from wow_auction.storage.accounting import AccountingStore


class StopResponsivenessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = Path(os.environ.get('WAA_ACCOUNTING_TEST_ROOT', Path(__file__).parents[1] /
                    '测试文件夹' / 'stop-responsiveness'))
        cls.root = base / ('stop-' + uuid.uuid4().hex)
        cls.root.mkdir(parents=True)
        (cls.root / 'OWNER.txt').write_text('test_stop_responsiveness.py isolated regression\n', encoding='utf8')

    def setUp(self):
        fixture = progress_tests.RuleProgressTests()
        fixture.root, fixture._testMethodName = self.root, self._testMethodName
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture, self.store = fixture, fixture.store
        self.run, self.raw = fixture.connected_driver()

    def worker(self, function):
        errors = []
        def execute():
            try:
                function()
            except BaseException as exc:
                errors.append(exc)
        thread = threading.Thread(target=execute)
        thread.start()
        return thread, errors

    def join_worker(self, thread, errors):
        thread.join(3)
        self.assertFalse(thread.is_alive())
        if errors:
            raise errors[0]

    def assert_callback_returns(self, callback):
        thread, errors = self.worker(callback)
        thread.join(.5)
        self.assertFalse(thread.is_alive(), 'UI callback waited for worker-owned persistence or a configuration lock')
        if errors:
            raise errors[0]
        self.assertTrue(self.run.stop.is_set())

    def state(self):
        return parse_snapshot(json.dumps(self.raw))

    def test_stop_returns_while_real_accounting_observation_is_slow_and_seals_after_it(self):
        entered, release = threading.Event(), threading.Event()
        observe = self.store.observe
        def slow_observe(*args):
            entered.set()
            self.assertTrue(release.wait(3))
            return observe(*args)
        self.raw['owned'] = [sale()]
        def publish_then_seal():
            self.run._on_snapshot(self.state())
            self.run._finish_stop_work()
        with patch.object(self.store, 'observe', side_effect=slow_observe):
            worker, errors = self.worker(publish_then_seal)
            try:
                self.assertTrue(entered.wait(2))
                self.assert_callback_returns(self.run.pause)
                self.assertTrue(worker.is_alive())
            finally:
                release.set()
            self.join_worker(worker, errors)
        frozen = self.fixture.last_notice_snapshot(self.run)['ruleProgress']
        self.assertFalse(frozen['ended'])
        self.run.client.stop_automation.return_value = snapshot(3)
        self.run._service_game_stop()
        frozen = self.fixture.last_notice_snapshot(self.run)['ruleProgress']
        self.assertTrue(frozen['ended'])
        self.assertEqual(frozen['items']['3371']['sold'], 3)
        end_id = frozen['tradeEndId']
        self.raw['owned'].append(sale(auction=102))
        self.run._on_snapshot(self.state())
        late = self.fixture.last_notice_snapshot(self.run)['ruleProgress']
        self.assertEqual(late['tradeEndId'], end_id)
        self.assertEqual(late['items']['3371']['sold'], 3)

    def test_stop_handshake_finishes_before_durable_run_closure(self):
        close_run = self.store.close_run_progress
        calls = []
        def close(*args, **kwargs):
            calls.append('durable_close')
            self.assertTrue(self.run._game_stop['confirmed'])
            self.assertTrue(self.run.editing_locked)
            return close_run(*args, **kwargs)
        self.run.client.stop_automation.side_effect = lambda *_: (calls.append('game_stop'), snapshot(2))[1]
        with patch.object(self.store, 'close_run_progress', side_effect=close):
            self.assert_callback_returns(self.run.pause)
            self.run._service_game_stop()
        self.assertEqual(calls, ['game_stop', 'durable_close'])
        self.assertFalse(self.run.editing_locked)

    def test_stop_batch_cannot_confirm_a_newer_stop_created_during_closure(self):
        close_run = self.store.close_run_progress
        def close(*args, **kwargs):
            self.run.pause()
            return close_run(*args, **kwargs)
        self.run.pause()
        original = self.run._game_stop
        self.run.client.stop_automation.return_value = snapshot(3)
        with patch.object(self.store, 'close_run_progress', side_effect=close):
            self.assertIsNone(self.run._service_game_stop())
        self.assertIsNot(self.run._game_stop, original)
        self.assertFalse(self.run._game_stop['confirmed'])
        self.assertTrue(self.run.draining)

    def test_explicit_stop_job_cannot_confirm_new_stop_created_during_closure(self):
        close_run = self.store.close_run_progress
        def close(*args, **kwargs):
            self.run.pause()
            return close_run(*args, **kwargs)
        self.run.client.stop_automation.return_value = snapshot(3)
        with patch.object(self.store, 'close_run_progress', side_effect=close):
            with self.assertRaises(RequestCancelled):
                self.run._job('explicit-stop-A', 'STOP', None, 0, False)
        self.assertNotEqual(self.run._game_stop['request'], 'explicit-stop-A')
        self.assertFalse(self.run._game_stop['confirmed'])

    def test_expired_stop_job_is_cancelled_before_pausing_or_claiming_current_stop(self):
        self.run.pause()
        latest = self.run._game_stop
        generation = self.run.generation
        with patch.object(self.run, 'pause', wraps=self.run.pause) as pause:
            with self.assertRaises(RequestCancelled):
                self.run._job('expired-stop', 'STOP', None, 0, False)
        pause.assert_not_called()
        self.assertEqual(self.run.generation, generation)
        self.assertIs(self.run._game_stop, latest)
        self.run.client.stop_automation.assert_not_called()

    def test_explicit_stop_invalidated_during_bridge_setup_does_not_send_new_stop(self):
        self.run._ensure_bridge.side_effect = lambda _: self.run.pause()
        with self.assertRaises(RequestCancelled):
            self.run._job('explicit-stop', 'STOP', None, 0, False)
        self.assertNotEqual(self.run._game_stop['request'], 'explicit-stop')
        self.assertFalse(self.run._game_stop['confirmed'])
        self.run.client.stop_automation.assert_not_called()

    def test_late_explicit_stop_receipt_does_not_confirm_the_newer_stop(self):
        def late_receipt(*_):
            self.run.pause()
            return snapshot(3)
        self.run.client.stop_automation.side_effect = late_receipt
        with self.assertRaises(RequestCancelled):
            self.run._job('explicit-stop', 'PAUSE', None, 0, False)
        latest = self.run._game_stop
        self.assertFalse(latest['confirmed'])
        self.run.client.stop_automation.side_effect = None
        self.run.client.stop_automation.return_value = snapshot(4)
        self.run._service_game_stop()
        self.assertTrue(latest['confirmed'])

    def test_explicit_stop_failure_is_reported_as_failure_and_keeps_bounded_retries(self):
        self.run.client.stop_automation.side_effect = BridgeError('fixture unavailable stop channel')
        self.run.jobs.put(('explicit-stop', 'STOP', None, 0, False, None))
        with patch('wow_auction.desktop.time.monotonic', return_value=0):
            self.run._run_loop()
        results = []
        while not self.run.request_results.empty():
            results.append(self.run.request_results.get_nowait())
        result = next(value for value in results if value['request'] == 'explicit-stop')
        self.assertFalse(result['ok'])
        self.assertFalse(self.run._game_stop['confirmed'])
        self.assertEqual(self.run._game_stop['request'], 'explicit-stop')
        self.assertEqual(self.run._game_stop['attempts'], 1)
        for now in (.5, 1, 2, 4, 100):
            with patch('wow_auction.desktop.time.monotonic', return_value=now):
                self.run._service_game_stop()
        self.assertEqual(self.run.client.stop_automation.call_count, 3)
        self.assertEqual(self.run._game_stop['attempts'], 3)

    def test_explicit_stop_and_pause_return_their_own_snapshot(self):
        for operation in ('STOP', 'PAUSE'):
            with self.subTest(operation=operation):
                result = snapshot(3)
                self.run.client.stop_automation.return_value = result
                request = 'explicit-' + operation.lower()
                actual = self.run._job(request, operation, None, self.run.generation, False)
                self.assertIs(actual, result)
                self.assertEqual(self.run._game_stop['request'], request)
                self.assertTrue(self.run._game_stop['confirmed'])

    def test_repeated_stops_coalesce_and_reject_new_start_until_settled(self):
        from wow_auction.desktop import ValidationError
        for _ in range(1000):
            self.run.pause()
        self.assertEqual(len(self.run._pending_stop_work), 1)
        with self.assertRaises(ValidationError):
            self.run.submit('START', self.run.config)
        self.run.client.stop_automation.return_value = snapshot(3)
        self.run._service_game_stop()
        request = self.run.submit('START', self.run.config)
        self.assertEqual(self.run._requested_start['request'], request)

    def test_coalescing_preserves_every_distinct_start_closure(self):
        starts = {'start-' + str(index) for index in range(5)}
        for request in sorted(starts):
            self.run._starting = {'request': request, 'submitted': False}
            self.run.pause()
            self.run.pause()
        self.assertEqual(len(self.run._pending_stop_work), len(starts) + 1)
        with patch.object(self.store, 'close_start_progress', wraps=self.store.close_start_progress) as close:
            self.run.client.stop_automation.return_value = snapshot(3)
            self.run._service_game_stop()
        self.assertEqual({call.args[0] for call in close.call_args_list}, starts)
        self.assertEqual(close.call_count, len(starts))

    def test_stop_and_hold_return_without_waiting_for_action_configuration_lock(self):
        for operation in ('pause', 'hold'):
            with self.subTest(operation=operation):
                self.run.active, self.run._retained_run = True, None
                self.run.stop.clear()
                entered, release = threading.Event(), threading.Event()
                def slow_input_probe():
                    entered.set()
                    self.assertTrue(release.wait(3))
                worker, errors = self.worker(lambda: self.run._action_gate(self.state(), slow_input_probe))
                try:
                    self.assertTrue(entered.wait(2))
                    self.assert_callback_returns(getattr(self.run, operation))
                    self.assertTrue(worker.is_alive())
                finally:
                    release.set()
                self.join_worker(worker, errors)
                self.run._finish_stop_work()
        self.assertTrue(self.run.paused)

    def test_captured_start_closes_after_stop_before_new_start_is_accepted(self):
        self.run._run_id = ''
        self.run._starting = {'request': 'cancelled-start', 'submitted': False}
        self.run.pause()
        self.assertNotIn('cancelled-start', getattr(self.run, '_cancelled_progress_starts', ()))
        self.run.client.stop_automation.return_value = snapshot(3)
        self.run._service_game_stop()
        self.assertIn('cancelled-start', self.run._cancelled_progress_starts)
        newer = self.run.submit('START', self.run.config)
        self.assertNotIn(newer, self.run._cancelled_progress_starts)

    def test_new_start_is_rejected_until_game_stop_and_local_closure_finish(self):
        from wow_auction.desktop import ValidationError
        calls = []
        close_run = self.store.close_run_progress
        def close(*args, **kwargs):
            calls.append('durable_close')
            with self.assertRaises(ValidationError):
                self.run.submit('START', self.run.config)
            return close_run(*args, **kwargs)
        self.run.pause()
        self.run.client.stop_automation.side_effect = lambda *_: (calls.append('game_stop'), snapshot(2))[1]
        with patch.object(self.store, 'close_run_progress', side_effect=close):
            self.run._service_game_stop()
        self.assertEqual(calls, ['game_stop', 'durable_close'])
        self.run.submit('START', self.run.config)

    def test_close_returns_during_slow_observation_and_worker_persists_before_resources_close(self):
        entered, release = threading.Event(), threading.Event()
        observe = self.store.observe
        def slow_observe(*args):
            entered.set()
            self.assertTrue(release.wait(3))
            return observe(*args)
        self.run._run_loop = lambda: self.run._on_snapshot(self.state())
        self.run.emergency.close = Mock()
        self.run.bridge.close = Mock()
        self.run.client.stop_automation.return_value = snapshot(2)
        with patch.object(self.store, 'observe', side_effect=slow_observe):
            worker, errors = self.worker(self.run._run)
            try:
                self.assertTrue(entered.wait(2))
                self.assert_callback_returns(self.run.close)
                self.assertTrue(self.run.shutdown.is_set())
            finally:
                release.set()
            self.join_worker(worker, errors)
        reopened = AccountingStore(self.fixture.directory)
        self.addCleanup(reopened.close)
        self.assertTrue(reopened.rule_progress(self.state(), self.run.config.rules)['ended'])
        self.run.emergency.close.assert_called_once()

    def test_f12_includes_final_confirmed_sales_before_closing_run(self):
        self.raw['owned'] = [sale()]
        self.run._on_snapshot(self.state())
        late = copy.deepcopy(self.raw)
        late['owned'].append(sale(auction=102))
        def stop(*_):
            self.run._on_snapshot(parse_snapshot(json.dumps(late)))
            return snapshot(3)
        self.run.client.stop_automation.side_effect = stop
        self.run.emergency.cancel_requests()
        self.run.emergency.latched.set()
        self.run._run_loop()
        final = self.fixture.last_notice_snapshot(self.run)['ruleProgress']
        self.assertTrue(final['ended'])
        self.assertEqual(final['items']['3371']['sold'], 6)
        self.assertTrue(self.run.stop.is_set() and self.run.emergency.latched.is_set())

    def test_failed_seal_still_attempts_emergency_stop_and_reports_uncertainty(self):
        with patch.object(self.store, 'close_run_progress', side_effect=OSError('fixture disk busy')) as close:
            self.assert_callback_returns(self.run.pause)
            self.run.client.stop_automation.return_value = snapshot(2)
            self.run._service_game_stop()
        close.assert_called_once()
        self.run.client.stop_automation.assert_called_once()
        self.assertTrue(any('待核实' in str(call) for call in self.run.notify.call_args_list))
        self.assertTrue(self.run.stop.is_set())


if __name__ == '__main__':
    unittest.main()
