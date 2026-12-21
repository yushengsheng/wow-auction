"""Task-isolated display statistics; never open the user's accounting store."""
import concurrent.futures
import json
import os
from pathlib import Path
import queue
import threading
import unittest
from unittest.mock import Mock, patch
import uuid

from wow_auction.storage.accounting import AccountingError, AccountingStore
from wow_auction.bridge.winbridge import SnapshotUnavailable
from wow_auction.desktop import Journal, Rule, parse_snapshot
from tests.test_accounting import post, sale
from tests.test_desktop import snapshot
from tests.test_hot_update import driver
from tests.journal_fixtures import make_journal


class RuleProgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = Path(os.environ.get('WAA_ACCOUNTING_TEST_ROOT', Path(__file__).parents[1] /
                    '测试文件夹' / 'v053-20261204' / 'backend'))
        cls.root = base / ('progress-' + uuid.uuid4().hex)
        cls.root.mkdir(parents=True)
        (cls.root / 'OWNER.txt').write_text('test_rule_progress.py isolated regression\n', encoding='utf8')

    def setUp(self):
        self.directory = self.root / self._testMethodName
        self.now = [1796350000.25]
        self.store = AccountingStore(self.directory, clock=lambda: self.now[0])
        self.addCleanup(self.store.close)
        self.rules = (Rule(3371, buyCap=5),)

    def state(self, *, run='run:1', complete=True, owned=(), receipts=(), **changes):
        value = {'runId': run, 'session': 'session', 'ownedComplete': complete,
                 'owned': list(owned), 'receipts': list(receipts), 'items': [
                     {'id': 3371, 'runBought': 2, 'owned': 4, 'sold': 999, 'bought': 19}], **changes}
        return value

    def observe(self, value):
        self.store.observe(value, self.rules)
        return self.store.rule_progress(value, self.rules)

    def values(self, value):
        return self.observe(value)['items']['3371']

    def test_upgrade_waits_for_complete_baseline_without_fake_zero(self):
        pending = self.observe(self.state(complete=False, owned=[sale()]))
        self.assertIsNone(pending['baselineAt'])
        self.assertEqual(pending['items']['3371'], {'bought': 2, 'buyCap': 5,
                         'sold': None, 'listed': None, 'uncertain': False})
        baseline = self.observe(self.state(owned=[sale()]))
        self.assertEqual(baseline['baselineAt'], self.now[0])
        self.assertEqual(baseline['items']['3371']['sold'], 0)
        self.assertEqual(self.store.summary()['soldQuantity'], 3)
        self.assertEqual(baseline['scope'], 'observed_since_baseline')

    def test_posting_counter_and_listing_receipts_never_count_as_actual_sales(self):
        self.observe(self.state())
        value = self.values(self.state(receipts=[post(qty=5)]))
        self.assertEqual(value['sold'], 0)
        self.assertEqual(self.store.summary()['listedQuantity'], 5)

    def test_partial_sale_deltas_count_once_after_baseline(self):
        initial = sale(qty=1, total=100)
        self.observe(self.state(receipts=[post(qty=5)], owned=[initial]))
        value = self.state(receipts=[post(qty=5)], owned=[initial, sale(qty=2, total=200)])
        self.assertEqual(self.values(value)['sold'], 2)
        self.assertEqual(self.values(value)['sold'], 2)
        self.assertEqual(self.store.summary()['soldQuantity'], 3)

    def test_unproven_sale_evidence_is_a_lower_bound_not_extra_sales(self):
        self.observe(self.state(receipts=[post(qty=5)]))
        self.assertEqual(self.values(self.state(owned=[sale(qty=3, total=300)]))['sold'], 3)
        uncertain = self.values(self.state(owned=[sale(qty=4, total=400)]))
        self.assertEqual(uncertain['sold'], 3)
        self.assertTrue(uncertain['uncertain'])
        self.assertEqual(self.store.summary()['soldQuantity'], 3)

    def test_existing_review_marks_baseline_zero_as_lower_bound(self):
        self.store.observe(self.state(owned=[sale(qty=1, total=100)]), self.rules)
        self.store.observe(self.state(owned=[sale(qty=2, total=200)]), self.rules)
        value = self.values(self.state(owned=[sale(qty=2, total=200)]))
        self.assertEqual(value['sold'], 0)
        self.assertTrue(value['uncertain'])

    def test_reload_close_and_reopen_keep_same_run_statistics(self):
        self.observe(self.state())
        self.assertEqual(self.values(self.state(owned=[sale()]))['sold'], 3)
        before = self.store._db.execute("SELECT value FROM metadata WHERE key LIKE 'rule-progress:%'").fetchone()[0]
        closed = self.values(self.state(complete=False, session='new-session'))
        self.assertEqual(closed['sold'], 3)
        self.assertIsNone(closed['listed'])
        self.assertEqual(self.values(self.state(owned=[sale()], session='new-session'))['sold'], 3)
        self.assertEqual(self.store._db.execute("SELECT value FROM metadata WHERE key LIKE 'rule-progress:%'").fetchone()[0], before)
        self.store.close()
        other = AccountingStore(self.directory)
        self.addCleanup(other.close)
        result = other.rule_progress(self.state(complete=False), self.rules)
        self.assertEqual(result['items']['3371']['sold'], 3)
        self.assertEqual(result['baselineAt'], self.now[0])

    def test_new_run_waits_for_new_baseline_and_leaves_previous_metadata(self):
        self.observe(self.state())
        self.values(self.state(owned=[sale()]))
        old = self.store._db.execute("SELECT key,value FROM metadata WHERE key LIKE 'rule-progress:%'").fetchone()
        self.assertIsNone(self.values(self.state(run='run:2', complete=False))['sold'])
        self.now[0] += 100
        self.assertEqual(self.values(self.state(run='run:2', owned=[sale()]))['sold'], 0)
        self.assertEqual(self.values(self.state(run='run:2', owned=[sale(), sale(auction=102, qty=2)]))['sold'], 2)
        self.assertEqual(self.store._db.execute('SELECT value FROM metadata WHERE key=?', (old[0],)).fetchone()[0], old[1])

    def test_missing_run_bought_field_stays_unknown_and_external_progress_is_ignored(self):
        raw = snapshot(runId='run:1', ruleProgress={'items': {'3371': {'sold': 999}}})
        item = raw['items'][0]
        item['id'] = 3371
        clean = parse_snapshot(json.dumps(raw))
        self.assertNotIn('ruleProgress', clean)
        self.assertFalse(clean['items'][0]['runBoughtKnown'])
        self.assertIsNone(self.store.rule_progress(clean, self.rules)['items']['3371']['bought'])
        item['runBought'] = 0
        clean = parse_snapshot(json.dumps(raw))
        self.assertTrue(clean['items'][0]['runBoughtKnown'])
        self.assertEqual(self.store.rule_progress(clean, self.rules)['items']['3371']['bought'], 0)

    def test_idle_progress_reads_only_new_entries_and_does_not_rewrite_metadata(self):
        self.observe(self.state(owned=[sale(auction=100 + i) for i in range(40)]))
        statements = []
        self.store._db.set_trace_callback(statements.append)
        changes = self.store._db.total_changes
        self.store.rule_progress(self.state(complete=False), self.rules)
        self.store._db.set_trace_callback(None)
        reads = [sql for sql in statements if 'FROM entries' in sql]
        self.assertEqual(len(reads), 2)
        self.assertIn('MAX(id)', reads[0])
        self.assertIn('WHERE id>', reads[1])
        self.assertNotIn('SUM(', reads[1])
        self.assertEqual(self.store._db.total_changes, changes)

    def test_two_readers_advance_the_same_run_cursor_without_double_counting(self):
        self.observe(self.state())
        current = self.state(owned=[sale()])
        self.store.observe(current, self.rules)
        other = AccountingStore(self.directory)
        self.addCleanup(other.close)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda store: store.rule_progress(current, self.rules), (self.store, other)))
        self.assertEqual([value['items']['3371']['sold'] for value in results], [3, 3])
        self.assertEqual(self.store.rule_progress(current, self.rules)['items']['3371']['sold'], 3)

    def test_corrupt_display_metadata_remains_unknown_and_is_not_replaced(self):
        self.observe(self.state())
        self.store._db.execute("UPDATE metadata SET value='broken' WHERE key LIKE 'rule-progress:%'")
        result = self.store.rule_progress(self.state(), self.rules)
        self.assertIsNone(result['items']['3371']['sold'])
        self.assertIn('error', result)
        self.assertEqual(self.store._db.execute("SELECT value FROM metadata WHERE key LIKE 'rule-progress:%'").fetchone()[0], 'broken')

    def test_display_query_failure_and_bad_receipt_remain_unknown_without_blocking(self):
        with patch.object(self.store, '_rule_progress', side_effect=AccountingError('display query failed')):
            result = self.store.rule_progress(self.state(), self.rules)
        self.assertIsNone(result['items']['3371']['sold'])
        self.assertEqual(result['items']['3371']['bought'], 2)
        self.assertIn('error', result)
        self.assertEqual(self.store.observe(self.state(receipts=[{'status': 'unknown'}]), self.rules), 0)
        self.assertIn('已隔离', self.store.warning())
        self.assertEqual(self.store.summary()['purchaseCount'], 0)

    def test_journal_publishes_derived_values_after_authoritative_accounting(self):
        journal = make_journal(self.store, rules=self.rules)
        raw = snapshot(ownedComplete=True, owned=[sale()], runId='run:1')
        raw['items'][0].update(id=3371, runBought=5)
        first = parse_snapshot(json.dumps(raw))
        journal.snapshot(first)
        self.assertEqual(first['ruleProgress']['items']['3371']['sold'], 0)
        raw['owned'].append(sale(auction=102, qty=2))
        second = parse_snapshot(json.dumps(raw))
        run = driver()
        run.journal = journal
        run._on_snapshot(second)
        message = run.notices.get_nowait()
        self.assertEqual(message[0], 'snapshot')
        self.assertEqual(message[1]['ruleProgress']['items']['3371']['sold'], 2)
        self.assertEqual(message[1]['ruleProgress']['items']['3371']['bought'], 5)

    def test_display_error_notifies_once_without_stopping_driver(self):
        run = driver()
        value = snapshot(ruleProgress={'error': 'display pending'})
        run._on_snapshot(value)
        run._on_snapshot(value)
        run.notify.assert_called_once_with('display pending')
        self.assertTrue(run.active)
        self.assertFalse(run.stop.is_set())

    def test_fixed_start_and_end_boundaries_exclude_later_sales_but_keep_full_accounting(self):
        baseline = self.observe(self.state())
        start_id = baseline['tradeStartId']
        current = self.observe(self.state(owned=[sale()]))
        self.assertEqual(current['tradeStartId'], start_id)
        self.assertEqual(current['items']['3371']['sold'], 3)
        closed = self.store.close_run_progress('run:1')
        self.assertTrue(closed['ended'])
        self.assertGreater(closed['tradeEndId'], start_id)
        after = self.observe(self.state(owned=[sale(), sale(auction=102, qty=2)]))
        self.assertEqual(after['items']['3371']['sold'], 3)
        self.assertEqual(after['tradeEndId'], closed['tradeEndId'])
        self.assertEqual(self.store.summary()['soldQuantity'], 5)
        self.assertEqual(self.store.close_run_progress('run:1'), closed)
        self.store.close()
        other = AccountingStore(self.directory)
        self.addCleanup(other.close)
        restored = other.rule_progress(self.state(), self.rules)
        self.assertEqual(restored['items']['3371']['sold'], 3)
        self.assertEqual(restored['tradeEndId'], closed['tradeEndId'])

    def test_end_before_first_complete_query_stays_unknown_on_later_scan(self):
        self.assertIsNone(self.observe(self.state(complete=False))['tradeStartId'])
        closed = self.store.close_run_progress('run:1')
        self.assertIsNone(closed['tradeStartId'])
        after = self.observe(self.state(owned=[sale()]))
        self.assertTrue(after['ended'])
        self.assertIsNone(after['baselineAt'])
        self.assertIsNone(after['items']['3371']['sold'])
        self.assertEqual(self.store.summary()['soldQuantity'], 3)
        new = self.observe(self.state(run='run:2', owned=[sale()]))
        self.assertFalse(new['ended'])
        self.assertEqual(new['items']['3371']['sold'], 0)

    def test_legacy_moving_cursor_is_not_fabricated_into_a_log_start(self):
        self.observe(self.state())
        self.observe(self.state(owned=[sale()]))
        key, body = self.store._db.execute("SELECT key,value FROM metadata WHERE key LIKE 'rule-progress:%'").fetchone()
        legacy = json.loads(body)
        legacy['version'] = 1
        for field in ('tradeStartId', 'ended', 'endId'):
            legacy.pop(field, None)
        self.store._db.execute('UPDATE metadata SET value=? WHERE key=?', (json.dumps(legacy), key))
        pending = self.store.rule_progress(self.state(complete=False), self.rules)
        self.assertIsNone(pending['tradeStartId'])
        self.assertIsNone(pending['items']['3371']['sold'])
        renewed = self.store.rule_progress(self.state(), self.rules)
        self.assertEqual(renewed['tradeStartId'], legacy['cursor'])
        self.assertEqual(renewed['items']['3371']['sold'], 0)

    def test_undisplayable_baseline_timestamp_is_unknown_without_mutating_metadata(self):
        self.observe(self.state())
        key, body = self.store._db.execute("SELECT key,value FROM metadata WHERE key LIKE 'rule-progress:%'").fetchone()
        broken = json.loads(body)
        broken['baselineAt'] = 10**15
        text = json.dumps(broken)
        self.store._db.execute('UPDATE metadata SET value=? WHERE key=?', (text, key))
        result = self.store.rule_progress(self.state(), self.rules)
        self.assertIsNone(result['baselineAt'])
        self.assertIsNone(result['items']['3371']['sold'])
        self.assertIn('error', result)
        self.assertEqual(self.store._db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()[0], text)

    def connected_driver(self):
        journal = make_journal(self.store, rules=self.rules)
        run = driver()
        run.accounting, run.journal, run._run_id = self.store, journal, 'run:1'
        raw = snapshot(ownedComplete=True, owned=[], runId='run:1')
        raw['items'][0].update(id=3371, runBought=2)
        run._on_snapshot(parse_snapshot(json.dumps(raw)))
        run.client.stop_automation.return_value = snapshot(2, runActive=False)
        return run, raw

    @staticmethod
    def last_notice_snapshot(run):
        values = []
        while not run.notices.empty():
            kind, value = run.notices.get_nowait()
            if kind == 'snapshot':
                values.append(value)
        return values[-1]

    def test_pause_uses_cached_run_id_and_worker_publishes_frozen_range(self):
        run, raw = self.connected_driver()
        raw['owned'] = [sale()]
        run._on_snapshot(parse_snapshot(json.dumps(raw)))
        run._run_id = ''
        run.pause()
        run._finish_stop_work()
        self.assertFalse(self.store.rule_progress(self.state(), self.rules)['ended'])
        run._service_game_stop()
        stopped = self.last_notice_snapshot(run)
        self.assertTrue(stopped['ruleProgress']['ended'])
        end_id = stopped['ruleProgress']['tradeEndId']
        raw['owned'].append(sale(auction=102, qty=2))
        raw['items'][0]['runBought'] = 5
        run._on_snapshot(parse_snapshot(json.dumps(raw)))
        later = self.last_notice_snapshot(run)
        self.assertEqual(later['ruleProgress']['tradeEndId'], end_id)
        self.assertEqual(later['ruleProgress']['items']['3371']['sold'], 3)
        self.assertEqual(later['ruleProgress']['items']['3371']['bought'], 5)
        self.assertFalse(run.active)
        run.bridge.action.assert_not_called()

    def test_f12_freezes_progress_before_worker_clears_runtime_binding(self):
        run, raw = self.connected_driver()
        raw['owned'] = [sale()]
        run._on_snapshot(parse_snapshot(json.dumps(raw)))
        run.emergency.cancel_requests()
        run.emergency.latched.set()
        run._run_loop()
        frozen = self.last_notice_snapshot(run)['ruleProgress']
        self.assertTrue(frozen['ended'])
        self.assertIsNotNone(frozen['tradeEndId'])
        self.assertEqual(frozen['items']['3371']['sold'], 3)
        run.bridge.action.assert_not_called()

    def test_unresolved_end_is_persistently_marked_for_late_receipt_review(self):
        run, raw = self.connected_driver()
        raw['unknown'], raw['transaction'] = True, True
        run._on_snapshot(parse_snapshot(json.dumps(raw)))
        run.pause()
        run._service_game_stop()
        frozen = self.last_notice_snapshot(run)['ruleProgress']
        self.assertTrue(frozen['ended'] and frozen['tradePending'])
        self.assertTrue(any('晚到回执' in str(call) for call in run.notify.call_args_list))
        later = self.store.rule_progress(self.state(complete=False), self.rules)
        self.assertTrue(later['tradePending'])
        self.assertEqual(later['tradeEndId'], frozen['tradeEndId'])

    def test_pause_returns_during_inflight_publication_then_worker_emits_last_frozen_snapshot(self):
        run, raw = self.connected_driver()
        entered, release = threading.Event(), threading.Event()
        def block(_):
            entered.set()
            self.assertTrue(release.wait(2))
        run.journal.history.snapshot.side_effect = block
        raw['owned'] = [sale()]
        worker = threading.Thread(target=run._on_snapshot, args=(parse_snapshot(json.dumps(raw)),))
        worker.start()
        self.assertTrue(entered.wait(2))
        ender = threading.Thread(target=run.pause)
        ender.start()
        try:
            ender.join(.5)
            self.assertFalse(ender.is_alive())
            self.assertTrue(worker.is_alive())
            self.assertTrue(run.stop.is_set())
        finally:
            release.set()
        worker.join(2)
        ender.join(2)
        self.assertFalse(worker.is_alive() or ender.is_alive())
        run._service_game_stop()
        latest = self.last_notice_snapshot(run)['ruleProgress']
        self.assertTrue(latest['ended'])
        self.assertEqual(latest['items']['3371']['sold'], 3)

    def test_cancelled_start_late_run_cannot_open_a_new_progress_scope(self):
        for stop in ('pause', 'f12'):
            with self.subTest(stop=stop):
                run, raw = self.connected_driver()
                request = 'late-start-' + stop
                run._run_id = ''
                run._starting = {'request': request, 'submitted': True}
                if stop == 'pause':
                    run.pause()
                    self.assertTrue(run.draining)
                    run._service_game_stop()
                else:
                    run.emergency.cancel_requests()
                    run.emergency.latched.set()
                    run._run_loop()
                raw.update(runId='late-run-' + stop, runStartRequest=request, owned=[])
                run._on_snapshot(parse_snapshot(json.dumps(raw)))
                first = self.last_notice_snapshot(run)['ruleProgress']
                self.assertTrue(first['ended'])
                self.assertIsNone(first['tradeStartId'])
                self.assertIsNone(first['items']['3371']['sold'])
                raw['owned'] = [sale(auction=501 if stop == 'pause' else 502)]
                run._on_snapshot(parse_snapshot(json.dumps(raw)))
                later = self.last_notice_snapshot(run)['ruleProgress']
                self.assertTrue(later['ended'])
                self.assertEqual(later['tradeEndId'], first['tradeEndId'])
                self.assertIsNone(later['items']['3371']['sold'])
                self.assertFalse(run.active)
                run.client.command.assert_not_called()
                run.bridge.action.assert_not_called()

    def test_f12_keeps_unconfirmed_start_boundary_through_offline_stop_retries(self):
        run, _ = self.connected_driver()
        run._run_id = ''
        run._starting = {'request': 'offline-start', 'submitted': True}
        run.client.stop_automation.side_effect = SnapshotUnavailable('offline')
        run.emergency.cancel_requests()
        run.emergency.latched.set()
        run._run_loop()
        self.assertTrue(run.draining)
        self.assertIsNone(run._starting)
        for _ in range(2):
            run._game_stop['next'] = 0
            run._service_game_stop()
        self.assertTrue(run.stop_settled_unconfirmed)
        late = self.state(run='late-offline-run', runStartRequest='offline-start')
        progress = self.store.rule_progress(late, self.rules)
        self.assertTrue(progress['ended'])
        self.assertIsNone(progress['tradeStartId'])
        self.assertIsNone(progress['items']['3371']['sold'])

    def test_cancelled_start_marker_survives_reopen_before_late_run_was_seen(self):
        run, raw = self.connected_driver()
        run._run_id = ''
        run._starting = {'request': 'late-after-reopen', 'submitted': True}
        run.pause()
        run._service_game_stop()
        self.store.close()
        reopened = AccountingStore(self.directory)
        self.addCleanup(reopened.close)
        late = self.state(run='late-run-after-reopen', runStartRequest='late-after-reopen', owned=[sale()])
        reopened.observe(late, self.rules)
        progress = reopened.rule_progress(late, self.rules)
        self.assertTrue(progress['ended'])
        self.assertIsNone(progress['tradeStartId'])
        self.assertIsNone(progress['items']['3371']['sold'])
        self.assertEqual(reopened.summary()['soldQuantity'], 3)

    def test_late_cancelled_run_does_not_cancel_a_new_explicit_start_request(self):
        run, raw = self.connected_driver()
        run._run_id = ''
        run._starting = {'request': 'cancelled-start', 'submitted': True}
        run.pause()
        run._service_game_stop()
        run.emergency.begin_request(run.emergency.request_token(), True)
        run.active = True
        run._starting = {'request': 'new-explicit-start', 'submitted': False}
        raw.update(runId='cancelled-late-run', runStartRequest='cancelled-start')
        run._on_snapshot(parse_snapshot(json.dumps(raw)))
        self.assertNotIn('new-explicit-start', run._cancelled_progress_starts)
        raw.update(runId='new-explicit-run', runStartRequest='new-explicit-start')
        run._on_snapshot(parse_snapshot(json.dumps(raw)))
        progress = self.last_notice_snapshot(run)['ruleProgress']
        self.assertFalse(progress['ended'])
        self.assertIsNotNone(progress['tradeStartId'])
        self.assertEqual(progress['items']['3371']['sold'], 0)
        self.assertTrue(run.active)
        run.client.command.assert_not_called()

    def test_cancel_before_submission_evidence_arrives_still_blocks_its_late_run(self):
        run, raw = self.connected_driver()
        # The bridge may be in the character burst before _start_once's finally
        # has copied delivery evidence into this object.
        run._run_id = ''
        run._starting = {'request': 'in-flight-start', 'submitted': False}
        run.pause()
        run._service_game_stop()
        raw.update(runId='in-flight-run', runStartRequest='in-flight-start')
        run._on_snapshot(parse_snapshot(json.dumps(raw)))
        self.assertTrue(self.last_notice_snapshot(run)['ruleProgress']['ended'])
        self.assertFalse(run.active)


if __name__ == '__main__':
    unittest.main()
