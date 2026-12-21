"""Offline guardian contracts; fake drivers/launchers and task-owned storage only."""
import copy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

from wow_auction import guardian_service as guardian
from wow_auction.desktop import ActionConsumptionFailed, Config, Driver, Rule, ValidationError
from wow_auction.bridge.winbridge import BridgeError, InputStopped, ProcessChanged, SnapshotUnavailable
from tests.test_desktop import MemoryLedger


PROCESS = SimpleNamespace(pid=42, creation_time=123456, path=r'C:\fixture\_forever_\Wow.exe')
IDENTITY = 'Player-123-ABC'


def config():
    return Config(rules=(Rule(3372),), budget=1000, jump_interval=0,
                  auto_reentry=True, daily_restart=True)


def snapshot(**changes):
    value = {'session': 'old-session', 'runId': 'original-run', 'runStartRequest': 'original-start',
             'runActive': True, 'runPaused': False, 'running': True, 'ah': True,
             'ack': '', 'error': '', 'transaction': False, 'unknown': False, 'pendingTx': {},
             'spent': 175, 'buyCount': 17, 'cycleId': 12, 'scanInterval': 180, 'nextScanAt': 500,
             'configAck': 'config-request', 'telemetry': {'guardianRestoreVersion': 2},
             'inventory': {'identity': IDENTITY, 'marketKey': 'fixture-realm:horde'},
             'items': [{'id': 3372, 'name': '铅瓶', 'bought': 15, 'sold': 8}],
             'guardian': {'version': 2, 'identity': IDENTITY, 'spentBase': 100,
                          'buyCountBase': 10, 'cursorItemId': 3372, 'cursorBought': True,
                          'cursorSold': False, 'cycleComplete': False, 'runNumber': 7,
                          'progressRevision': 19,
                          'rows': [{'id': 3372, 'boughtBase': 9, 'postCycle': 11}]}}
    value.update(changes)
    return value


def ledger():
    value = MemoryLedger()
    value.state.update(spent=9000, buyCount=900, bought={'3372': 900}, counterScope={
        'runId': 'original-run', 'startRequest': 'original-start',
        'spent': 180, 'buyCount': 18, 'bought': {'3372': 16}})
    return value


def saved_checkpoint():
    saved = guardian.checkpoint(snapshot(), config(), ledger(), process=PROCESS)
    saved['generation'] = 3
    return saved


class MemoryStore:
    def __init__(self, saved=None, events=None):
        self.state = {'version': 1, 'lastDaily': '', 'checkpoint': copy.deepcopy(saved), 'launcher': ''}
        self.events = events if events is not None else []

    def update(self, **changes):
        self.events.append(('save', copy.deepcopy(changes)))
        self.state.update(copy.deepcopy(changes))


class Clock:
    def __init__(self):
        self.instant = datetime(2026, 12, 12, 21, 59, tzinfo=guardian.BEIJING)
        self.elapsed = 0

    def advance(self, seconds):
        self.instant += timedelta(seconds=seconds)
        self.elapsed += seconds


class FakeLauncher:
    def __init__(self, events):
        self.events, self.identities = events, [PROCESS]
        self.launcher_exe = ''
        self.step = SimpleNamespace(stage='running', message='fixture running', identities=(PROCESS,))
        self.probe_error = None

    def probe_game(self):
        if self.probe_error:
            raise self.probe_error
        return list(self.identities)

    def probe_game_windows(self, identity):
        return 'single'

    def discover_launcher(self):
        return ''

    def preflight(self):
        return True

    def preflight_group(self, identities):
        return self.preflight()

    def request_group_close(self, identity, identities):
        self.events.append(('group', identity))

    def probe_unresponsive(self, identity, *, group=None):
        return False

    def request_close(self, identity):
        self.events.append(('close', identity))

    def ensure_started(self):
        self.events.append(('start',))
        return self.step


def fake_driver(events):
    return SimpleNamespace(config=config(), desired_config=config(), active_generation=3,
        _run_id='original-run', emergency=SimpleNamespace(generation=3),
        notify=Mock(), _guardian_cancelled=Mock(return_value=False),
        _guardian_auction_snapshot=Mock(return_value=None),
        _guardian_quiesce=Mock(side_effect=lambda ticket: events.append(('quiesce',))),
        _guardian_process_gone=Mock(side_effect=lambda ticket: events.append(('gone',))),
        _guardian_recover=Mock(side_effect=lambda ticket: events.append(('recover',)) or True))


def real_driver():
    """Construct no Driver dependencies that can touch accounts, windows or disk."""
    value = object.__new__(Driver)
    value.config = value.desired_config = config()
    value.active, value.active_generation = True, 3
    value._run_id, value._starting, value._requested_start = 'original-run', None, None
    value.stop, value.shutdown = threading.Event(), threading.Event()
    value.emergency = SimpleNamespace(generation=3, latched=threading.Event(),
        state_lock=threading.RLock(), pressed=lambda: value.emergency.latched.is_set())
    value._retained_run, value._guardian_manual = None, None
    value._ensure_bridge = Mock()
    value.bridge = Mock(spec=['assert_ready', 'enter_selected_character', 'send_guardian_restore', 'close'])
    value.bridge.enter_selected_character.return_value = False
    value.client = Mock(spec=['command', 'snapshot', 'hold_automation', 'last_snapshot', '_archive_pending', '_send_wire'])
    value.client._send_wire.side_effect = lambda wire, current, guard, **kwargs: value.bridge.send_guardian_restore(wire, value._guardian_cancelled)
    value.ledger, value.notify, value._schedule_jump = ledger(), Mock(), Mock()
    value._guardian_path = Path('fixture-never-opened.json')
    value._guardian = SimpleNamespace(ticket=None, observed=PROCESS, store=MemoryStore(), launcher=Mock())
    return value


class DailyRestartTests(unittest.TestCase):
    def test_old_config_defaults_to_22_and_custom_time_roundtrips(self):
        self.assertEqual(Config.parse({}).daily_restart_time, '22:00')
        selected = Config.parse({'daily_restart_time': '7:5'})
        self.assertEqual(selected.daily_restart_time, '07:05')
        self.assertEqual(Config.parse(selected.to_dict()), selected)
        self.assertEqual(guardian.trade_signature(selected), guardian.trade_signature(Config()))

    def test_invalid_restart_time_is_rejected_by_config_and_clock(self):
        for invalid in (None, True, 2200, '', '24:00', '00:60', '-1:00', '12:30:00', '１２:３０', '100:00'):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValidationError):
                    Config.parse({'daily_restart_time': invalid})
                with self.assertRaises(guardian.GuardianError):
                    guardian.DailyRestart().due('run', True, datetime(2026, 12, 12, tzinfo=guardian.BEIJING), restart_time=invalid)

    def test_custom_time_fires_at_exact_beijing_minute(self):
        schedule = guardian.DailyRestart()
        before = datetime(2026, 12, 12, 4, 34, 59, tzinfo=timezone.utc)
        self.assertIsNone(schedule.due('run', True, before, restart_time='12:35'))
        self.assertEqual(schedule.due('run', True, before + timedelta(seconds=1), restart_time='12:35'), '2026-12-12')
        self.assertIsNone(schedule.due('run', True, before + timedelta(minutes=1), restart_time='12:35'))

    def test_midnight_uses_new_day_and_never_repeats_same_day(self):
        schedule = guardian.DailyRestart()
        before = datetime(2026, 12, 12, 23, 59, 59, tzinfo=guardian.BEIJING)
        self.assertIsNone(schedule.due('run', True, before, restart_time='00:00'))
        self.assertEqual(schedule.due('run', True, before + timedelta(seconds=1), restart_time='00:00'), '2026-12-13')
        self.assertIsNone(schedule.due('new-run', True, before + timedelta(seconds=1), '2026-12-13', '00:01'))
        self.assertIsNone(schedule.due('new-run', True, before + timedelta(seconds=61), '2026-12-13', '00:01'))

    def test_changed_time_rearms_future_instead_of_catching_up(self):
        schedule = guardian.DailyRestart()
        now = datetime(2026, 12, 12, 13, tzinfo=guardian.BEIJING)
        self.assertIsNone(schedule.due('run', True, now, restart_time='14:00'))
        self.assertIsNone(schedule.due('run', True, now, restart_time='12:00'))
        self.assertIsNone(schedule.due('run', True, now + timedelta(hours=1), restart_time='12:00'))
        self.assertEqual(schedule.due('run', True, now + timedelta(hours=23), restart_time='12:00'), '2026-12-13')

    def test_utc_instant_fires_at_beijing_22_only_once(self):
        schedule = guardian.DailyRestart()
        before = datetime(2026, 12, 12, 13, 59, 59, tzinfo=timezone.utc)
        self.assertIsNone(schedule.due('run', True, before))
        self.assertEqual(schedule.due('run', True, before + timedelta(seconds=1)), '2026-12-12')
        self.assertIsNone(schedule.due('run', True, before + timedelta(minutes=5)))

    def test_first_activation_at_or_after_22_waits_for_next_day(self):
        for hour in (22, 23):
            with self.subTest(hour=hour):
                schedule = guardian.DailyRestart()
                self.assertIsNone(schedule.due('run', True, datetime(2026, 12, 12, hour, tzinfo=guardian.BEIJING)))
                self.assertIsNone(schedule.due('run', True, datetime(2026, 12, 13, 21, 59, tzinfo=guardian.BEIJING)))
                self.assertEqual(schedule.due('run', True, datetime(2026, 12, 13, 22, tzinfo=guardian.BEIJING)), '2026-12-13')

    def test_persisted_date_blocks_duplicate_after_clock_rewind(self):
        schedule = guardian.DailyRestart()
        schedule.due('run', True, datetime(2026, 12, 12, 21, tzinfo=guardian.BEIJING))
        self.assertIsNone(schedule.due('run', True, datetime(2026, 12, 12, 22, tzinfo=guardian.BEIJING), '2026-12-12'))
        self.assertEqual(schedule.due('run', True, datetime(2026, 12, 13, 22, tzinfo=guardian.BEIJING), '2026-12-12'), '2026-12-13')

    def test_pause_or_disable_discards_missed_daily_restart(self):
        for paused_token, enabled in ((None, True), ('run', False)):
            with self.subTest(token=paused_token, enabled=enabled):
                schedule = guardian.DailyRestart()
                schedule.due('run', True, datetime(2026, 12, 12, 21, tzinfo=guardian.BEIJING))
                schedule.due(paused_token, enabled, datetime(2026, 12, 12, 21, 59, tzinfo=guardian.BEIJING))
                self.assertIsNone(schedule.due('run', True, datetime(2026, 12, 12, 23, tzinfo=guardian.BEIJING)))
                self.assertEqual(schedule.due('run', True, datetime(2026, 12, 13, 22, tzinfo=guardian.BEIJING)), '2026-12-13')

    def test_new_generation_cannot_inherit_old_deadline(self):
        schedule = guardian.DailyRestart()
        schedule.due((3, 'run'), True, datetime(2026, 12, 12, 21, tzinfo=guardian.BEIJING))
        self.assertIsNone(schedule.due((4, 'run'), True, datetime(2026, 12, 12, 22, tzinfo=guardian.BEIJING)))

    def test_naive_datetime_is_rejected(self):
        with self.assertRaises(guardian.GuardianError):
            guardian.DailyRestart().due('run', True, datetime(2026, 12, 12, 21))


class CheckpointTests(unittest.TestCase):
    def test_parser_returns_detached_complete_metadata(self):
        source = snapshot()['guardian']
        parsed = guardian.parse_guardian(source)
        self.assertEqual(parsed, source)
        parsed['rows'][0]['boughtBase'] = 100
        self.assertEqual(source['rows'][0]['boughtBase'], 9)
        self.assertIsNone(guardian.parse_guardian(None))

    def test_parser_rejects_bad_identity_types_duplicate_rows_and_bounds(self):
        mutations = ({'version': True}, {'version': 1}, {'identity': 'other-player'}, {'identity': 'Player-中文'},
            {'spentBase': True}, {'buyCountBase': -1}, {'cursorItemId': 10_000_001},
            {'runNumber': 2**53}, {'cursorBought': 1}, {'cursorSold': None},
            {'cycleComplete': 'false'}, {'rows': [{'id': 3372, 'boughtBase': 0, 'postCycle': 0}] * 2},
            {'rows': [{'id': 0, 'boughtBase': 0, 'postCycle': 0}]},
            {'rows': [{'id': 3372, 'boughtBase': 10**12 + 1, 'postCycle': 0}]})
        for mutation in mutations:
            with self.subTest(mutation=mutation), self.assertRaises(guardian.GuardianError):
                guardian.parse_guardian({**snapshot()['guardian'], **mutation})

    def test_progress_revision_requires_a_positive_safe_integer(self):
        for invalid in (None, False, True, 0, -1, 1.5, '19', 2**53):
            with self.subTest(revision=invalid), self.assertRaises(guardian.GuardianError):
                guardian.parse_guardian({**snapshot()['guardian'], 'progressRevision': invalid})
        missing = snapshot()['guardian']
        missing.pop('progressRevision')
        with self.assertRaises(guardian.GuardianError):
            guardian.parse_guardian(missing)
        for valid in (1, 2**53 - 1):
            with self.subTest(revision=valid):
                result = guardian.parse_guardian({**snapshot()['guardian'], 'progressRevision': valid})
                self.assertEqual(result['progressRevision'], valid)

    def test_high_water_marks_preserve_original_bases_and_run(self):
        current, book = snapshot(), ledger()
        before = copy.deepcopy((current, book.state))
        saved = guardian.checkpoint(current, config(), book, process=PROCESS)
        self.assertEqual((saved['spent'], saved['buyCount'], saved['rows'][0]['bought']), (180, 18, 16))
        self.assertEqual((saved['spentBase'], saved['buyCountBase'], saved['rows'][0]['boughtBase']), (100, 10, 9))
        self.assertEqual((saved['runId'], saved['startRequest']), ('original-run', 'original-start'))
        self.assertEqual(saved['progressRevision'], 19)
        self.assertEqual(saved['process'], {'pid': 42, 'creation': 123456, 'path': PROCESS.path})
        self.assertEqual((current, book.state), before)

    def test_inactive_unconfirmed_and_paused_runs_do_not_create_checkpoint(self):
        for changes in ({'runActive': False}, {'runId': ''}, {'runStartRequest': ''},
                        {'guardian': None}, {'runPaused': True}):
            with self.subTest(changes=changes):
                self.assertIsNone(guardian.checkpoint(snapshot(**changes), config(), ledger()))
        self.assertIsNotNone(guardian.checkpoint(snapshot(runPaused=True), config(), ledger(), allow_paused=True))

    def test_scope_role_market_and_item_mismatch_never_checkpoint(self):
        for changes in ({'runId': 'other-run'}, {'runStartRequest': 'other-start'},
            {'inventory': {'identity': 'Player-456-DEF', 'marketKey': 'fixture-realm:horde'}},
            {'inventory': {'identity': IDENTITY, 'marketKey': ''}}, {'items': []}):
            with self.subTest(changes=changes), self.assertRaises(guardian.GuardianError):
                guardian.checkpoint(snapshot(**changes), config(), ledger())
        with self.assertRaises(guardian.GuardianError):
            guardian.checkpoint(snapshot(), replace(config(), rules=(Rule(3371),)), ledger())

    def test_bases_above_confirmed_totals_are_not_rebased(self):
        for key, invalid in (('spentBase', 181), ('buyCountBase', 19)):
            current = snapshot()
            current['guardian'][key] = invalid
            with self.subTest(key=key), self.assertRaises(guardian.GuardianError):
                guardian.checkpoint(current, config(), ledger())
        current = snapshot()
        current['guardian']['rows'][0]['boughtBase'] = 17
        with self.assertRaises(guardian.GuardianError):
            guardian.checkpoint(current, config(), ledger())

    def test_trade_signature_changes_only_with_trade_inputs(self):
        original = config()
        self.assertEqual(guardian.trade_signature(original),
                         guardian.trade_signature(replace(original, auction_timeout_minutes=8)))
        for changed in (replace(original, budget=1001),
                        replace(original, item_interval_min=2), replace(original, item_interval_max=4),
                        replace(original, rules=(Rule(3371),))):
            with self.subTest(config=changed):
                self.assertNotEqual(guardian.trade_signature(original), guardian.trade_signature(changed))

    def test_signature_reuses_rule_encoding_only_for_the_same_configuration(self):
        current = config()
        payload = current.to_dict()
        with patch.object(Rule, "wire", autospec=True, side_effect=Rule.wire) as encode:
            first = guardian.trade_signature(current)
            self.assertEqual(first, guardian.trade_signature(current))
            self.assertEqual(encode.call_count, 1)
            changed = replace(current, rules=(replace(current.rules[0], buyCap=9),))
            self.assertNotEqual(first, guardian.trade_signature(changed))
            self.assertEqual(encode.call_count, 2)
        self.assertEqual(current.to_dict(), payload)

    def test_cached_signature_retains_wire_digest_and_rechecks_replaced_config(self):
        current = config()
        expected = hashlib.sha256(json.dumps(["WAA_TRADE_2", current.budget, current.rule_wires],
                                             separators=(",", ":")).encode("ascii")).hexdigest()
        with patch.object(hashlib, "sha256", wraps=hashlib.sha256) as digest:
            self.assertEqual(guardian.trade_signature(current), expected)
            self.assertTrue(guardian.trade_signature_matches(expected, current))
            digest.assert_called_once()
            self.assertNotEqual(guardian.trade_signature(replace(current, budget=123)), expected)
        legacy = SimpleNamespace(budget=current.budget, rule_wires=current.rule_wires)
        self.assertEqual(guardian.trade_signature(legacy), expected)
        legacy.budget += 1
        self.assertNotEqual(guardian.trade_signature(legacy), expected)

    def test_stop_frame_detaches_progress_market_and_guardian_rows(self):
        current = snapshot()
        for name in ("receipts", "events", "anomalies", "failedAttempts", "owned"):
            current[name] = [{"at": 1}]
        current["mail"] = {"depositReceipts": [{"copper": 10}]}
        current['inventory']['items'] = [{'itemId': 3372, 'bag': 10}]
        current['items'][0]['priceLevels'] = [{'price': 4}]
        current['ruleProgress'] = {'items': {'3372': {'sold': 7}}}
        expected = copy.deepcopy(current)
        frozen = Driver._copy_progress_snapshot(current)
        current['inventory']['items'][0]['bag'] = 1
        current['guardian']['rows'][0]['boughtBase'] = 91
        current['items'][0]['bag'] = 33
        current['items'][0]['priceLevels'][0]['price'] = 8
        current['ruleProgress']['items']['3372']['sold'] = 20
        for name in ("receipts", "events", "anomalies", "failedAttempts", "owned"):
            current[name][0]["at"] = 2
        current["mail"]["depositReceipts"][0]["copper"] = 99
        self.assertEqual(frozen, expected)

    def test_restore_wire_has_exactly_23_fields_with_revision_and_original_baselines(self):
        wire = guardian.restore_command('restore-id', snapshot(session='new-session', runId='disk-run'),
                                        saved_checkpoint(), 'new-config')
        self.assertEqual(wire.split('|'), ['WAA1', 'restore-id', 'GUARDIANRESTORE', 'new-session',
            'disk-run', IDENTITY, 'original-run', 'original-start', 'new-config', '180', '18',
            '100', '10', '3372', '1', '0', '12', '180', '500', '0', '7', '19', '3372,16,8,9,11'])
        self.assertTrue(wire.isascii())

    def test_restore_wire_rejects_invalid_progress_revision_in_saved_checkpoint(self):
        for invalid in (None, False, True, 0, -1, 1.5, '19', 2**53):
            saved = saved_checkpoint()
            saved['progressRevision'] = invalid
            with self.subTest(revision=invalid), self.assertRaises(guardian.GuardianError):
                guardian.restore_command('restore-id', snapshot(session='new-session'), saved, 'new-config')
        missing = saved_checkpoint()
        missing['version'] = 1
        missing.pop('progressRevision')
        with self.assertRaises(guardian.GuardianError):
            guardian.restore_command('restore-id', snapshot(session='new-session'), missing, 'new-config')

    def test_restore_wire_rejects_other_role_or_market_and_invalid_tokens(self):
        for changes in ({'inventory': {'identity': 'Player-other', 'marketKey': 'fixture-realm:horde'}},
                        {'inventory': {'identity': IDENTITY, 'marketKey': 'other-market'}},
                        {'session': 'injected|START'}):
            with self.subTest(changes=changes), self.assertRaises(guardian.GuardianError):
                guardian.restore_command('restore-id', snapshot(**changes), saved_checkpoint(), 'new-config')


class GuardianStoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(os.environ.get('WAA_GUARDIAN_TEST_ROOT') or
            Path(__file__).resolve().parents[1] / '测试文件夹' / 'guardian-restart-20261212-01' / 'service')
        cls.directory = root.resolve() / ('OWNER-guardian-service-' + uuid.uuid4().hex)
        cls.directory.mkdir(parents=True, exist_ok=False)
        (cls.directory / 'OWNER').write_text('tests.test_guardian_service\n', encoding='ascii')

    def setUp(self):
        self.path = self.directory / (self._testMethodName + '.json')

    def write_payload(self, payload):
        self.path.write_text(json.dumps({'payload': payload, 'sha256':
            hashlib.sha256(guardian.GuardianStore._encoded(payload)).hexdigest()}), encoding='utf-8')

    def test_start_discards_only_temporary_launcher_from_valid_guardian_store(self):
        store = guardian.GuardianStore(self.path)
        store.update(launcher=r'C:\fixture\Battle.net\temp_0123456789abcdef.exe',
                     checkpoint=saved_checkpoint(), lastDaily='2026-12-12')
        driver = object.__new__(Driver)
        driver.config, driver._guardian_path = config(), self.path
        with patch('wow_auction.desktop.resolve_game_exe', return_value=PROCESS.path), \
                patch('wow_auction.bridge.launcher_bridge._Win32'):
            service = driver._get_guardian()
        self.assertEqual(service.launcher.launcher_exe, '')
        self.assertEqual(guardian.GuardianStore(self.path).state, {**store.state, 'launcher': ''})

    def test_round_trip_uses_sha256_envelope_and_detaches_input(self):
        store = guardian.GuardianStore(self.path)
        saved = saved_checkpoint()
        store.update(checkpoint=saved, lastDaily='2026-12-12')
        saved['spent'] = 999999
        envelope = json.loads(self.path.read_text(encoding='utf-8'))
        encoded = guardian.GuardianStore._encoded(envelope['payload'])
        self.assertEqual(envelope['sha256'], hashlib.sha256(encoded).hexdigest())
        self.assertEqual(guardian.GuardianStore(self.path).state, store.state)
        self.assertEqual(store.state['checkpoint']['spent'], 180)
        self.assertFalse(self.path.with_suffix('.json.new').exists())

    def test_data_is_synced_before_atomic_replacement(self):
        events = []
        sync, replace_file = guardian.os.fsync, guardian.os.replace
        def fsync(fd):
            events.append('fsync')
            sync(fd)
        def replace_atomic(source, target):
            self.assertEqual(events, ['fsync'])
            self.assertEqual(Path(target), self.path)
            self.assertIn('sha256', json.loads(Path(source).read_text(encoding='utf-8')))
            events.append('replace')
            replace_file(source, target)
        with patch.object(guardian.os, 'fsync', side_effect=fsync), \
             patch.object(guardian.os, 'replace', side_effect=replace_atomic):
            guardian.GuardianStore(self.path).update(lastDaily='2026-12-12')
        self.assertEqual(events, ['fsync', 'replace'])

    def test_fsync_failure_keeps_previous_file_and_in_memory_state(self):
        self.assert_failed_write_preserves_original('fsync')

    def test_replace_failure_keeps_previous_file_and_in_memory_state(self):
        self.assert_failed_write_preserves_original('replace')

    def test_transient_windows_lock_only_retries_the_synced_replacement(self):
        store = guardian.GuardianStore(self.path)
        replace = os.replace
        blocked = PermissionError('busy')
        blocked.winerror = 5
        attempts = []

        def replace_on_second_call(source, target):
            attempts.append(source)
            if len(attempts) == 1:
                raise blocked
            replace(source, target)

        with patch.object(os, 'replace', side_effect=replace_on_second_call), \
             patch.object(os, 'fsync', wraps=os.fsync) as sync:
            store.update(lastDaily='2026-12-11')
        self.assertEqual(attempts, [attempts[0]] * 2)
        sync.assert_called_once()
        self.assertEqual(guardian.GuardianStore(self.path).state, store.state)

    def test_continuous_sharing_violation_preserves_last_committed_state(self):
        blocked = PermissionError('busy')
        blocked.winerror = 32
        store = guardian.GuardianStore(self.path)
        store.update(lastDaily='2026-12-11')
        with patch.object(os, 'replace', side_effect=blocked) as replace:
            with self.assertRaises(guardian.GuardianError):
                store.update(lastDaily='2026-12-12')
        self.assertEqual(replace.call_count, 4)
        self.assertEqual(store.state['lastDaily'], '2026-12-11')
        self.assertEqual(guardian.GuardianStore(self.path).state, store.state)
        self.assertFalse(Path(replace.call_args.args[0]).exists())

    def assert_failed_write_preserves_original(self, operation):
        store = guardian.GuardianStore(self.path)
        store.update(lastDaily='2026-12-11', checkpoint=saved_checkpoint())
        previous_state, previous_bytes = copy.deepcopy(store.state), self.path.read_bytes()
        with patch.object(guardian.os, operation, side_effect=OSError('fixture write failure')):
            with self.assertRaises(guardian.GuardianError):
                store.update(lastDaily='2026-12-12', checkpoint=None)
        self.assertEqual(store.state, previous_state)
        self.assertEqual(self.path.read_bytes(), previous_bytes)
        self.assertEqual(guardian.GuardianStore(self.path).state, previous_state)

    def test_tampering_is_rejected_without_rewriting_original_file(self):
        store = guardian.GuardianStore(self.path)
        store.update(lastDaily='2026-12-11')
        envelope = json.loads(self.path.read_text(encoding='utf-8'))
        envelope['payload']['lastDaily'] = '2026-12-12'
        self.path.write_text(json.dumps(envelope), encoding='utf-8')
        original = self.path.read_bytes()
        with self.assertRaises(guardian.GuardianError):
            guardian.GuardianStore(self.path)
        self.assertEqual(self.path.read_bytes(), original)

    def test_invalid_envelope_or_payload_is_rejected_even_with_valid_digest(self):
        initial = guardian.GuardianStore(self.path).state
        for bad in ([], None, {**initial, 'version': True}, {**initial, 'version': 1.0}):
            self.write_payload(bad)
            original = self.path.read_bytes()
            with self.subTest(invalid=bad), self.assertRaises(guardian.GuardianError):
                guardian.GuardianStore(self.path)
            self.assertEqual(self.path.read_bytes(), original)
        for changes in ({'version': 2}, {'lastDaily': 20261212}, {'lastDaily': 'yesterday'},
                        {'checkpoint': []}, {'launcher': None}, {'unknown': True}):
            self.write_payload({**initial, **changes})
            with self.subTest(changes=changes), self.assertRaises(guardian.GuardianError):
                guardian.GuardianStore(self.path)
        self.path.write_text('{broken', encoding='utf-8')
        with self.assertRaises(guardian.GuardianError):
            guardian.GuardianStore(self.path)

    def test_noop_update_does_not_touch_disk(self):
        store = guardian.GuardianStore(self.path)
        with patch.object(guardian.os, 'replace') as replace_file:
            store.update(lastDaily='')
        replace_file.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_large_checkpoint_remains_atomic_and_reopens(self):
        store = guardian.GuardianStore(self.path)
        store.update(checkpoint={'large': 'x' * 250_001})
        self.assertEqual(guardian.GuardianStore(self.path).state['checkpoint'], store.state['checkpoint'])
        self.assertFalse(self.path.with_suffix('.json.new').exists())



class GameGuardianTests(unittest.TestCase):
    def setUp(self):
        self.events, self.clock = [], Clock()
        self.store = MemoryStore(saved_checkpoint(), self.events)
        self.launcher = FakeLauncher(self.events)
        self.driver = fake_driver(self.events)
        self.service = guardian.GameGuardian(self.store, self.launcher,
            now=lambda: self.clock.instant, monotonic=lambda: self.clock.elapsed)

    def start_daily(self):
        self.assertFalse(self.service.tick(self.driver))
        self.clock.advance(60)
        return self.service.tick(self.driver)

    def test_engine_uses_configured_restart_time(self):
        self.driver.config = self.driver.desired_config = replace(config(), daily_restart_time='07:35')
        self.clock.instant = datetime(2026, 12, 12, 7, 34, tzinfo=guardian.BEIJING)
        self.assertTrue(self.start_daily())
        self.assertEqual(self.events, [('quiesce',), ('save', {'lastDaily': '2026-12-12'}), ('close', PROCESS)])

    def test_daily_restart_quiesces_then_saves_date_then_closes_once_before_play(self):
        self.assertTrue(self.start_daily())
        self.assertEqual(self.events, [('quiesce',), ('save', {'lastDaily': '2026-12-12'}), ('close', PROCESS)])
        self.clock.advance(1)
        self.assertTrue(self.service.tick(self.driver))
        self.assertEqual(sum(event[0] == 'close' for event in self.events), 1)
        self.assertFalse(any(event[0] == 'start' for event in self.events))
        self.launcher.identities = []
        self.clock.advance(1)
        self.assertTrue(self.service.tick(self.driver))
        self.assertEqual([event[0] for event in self.events], ['quiesce', 'save', 'close', 'gone', 'start', 'recover'])
        self.assertIsNone(self.service.ticket)
        self.assertEqual(self.store.state['checkpoint']['runId'], 'original-run')

    def test_quiesce_failure_prevents_date_commit_close_and_play(self):
        self.driver._guardian_quiesce.side_effect = guardian.GuardianError('fixture unresolved trade')
        with self.assertRaises(guardian.GuardianError):
            self.start_daily()
        self.assertEqual(self.events, [])
        self.assertEqual(self.store.state['lastDaily'], '')

    def test_date_commit_failure_prevents_close_and_play(self):
        self.store.update = Mock(side_effect=guardian.GuardianError('fixture disk failure'))
        with self.assertRaises(guardian.GuardianError):
            self.start_daily()
        self.assertEqual(self.events, [('quiesce',)])

    def test_unexpected_exit_uses_original_checkpoint_without_new_daily_claim(self):
        self.launcher.identities = []
        self.driver._guardian_recover.side_effect = lambda ticket: self.events.append(('recover',)) or False
        self.assertTrue(self.service.tick(self.driver))
        self.assertEqual([event[0] for event in self.events], ['gone', 'start', 'recover'])
        self.assertEqual(self.service.ticket['mode'], 'exit')
        self.assertEqual(self.service.ticket['checkpoint'], self.store.state['checkpoint'])
        self.assertIsNot(self.service.ticket['checkpoint'], self.store.state['checkpoint'])
        self.assertEqual(self.store.state['lastDaily'], '')

    def test_process_probe_failure_is_not_misread_as_game_exit(self):
        from wow_auction.bridge.launcher_bridge import LauncherError
        self.launcher.probe_error = LauncherError('fixture process enumeration denied')
        with self.assertRaises(LauncherError):
            self.service.tick(self.driver)
        self.assertEqual(self.events, [])
        self.assertIsNone(self.service.ticket)

    def test_multiple_clients_close_all_before_starting_one_and_restore_same_run(self):
        other = SimpleNamespace(pid=43, creation_time=11, path=PROCESS.path)
        self.launcher.identities = [PROCESS, other]
        self.assertTrue(self.service.tick(self.driver))
        self.assertEqual(self.events, [('group', PROCESS), ('group', other)])
        self.launcher.identities = [other]
        self.clock.advance(2)
        self.assertTrue(self.service.tick(self.driver))
        self.assertEqual(len(self.events), 2)
        self.launcher.identities = []
        self.clock.advance(2)
        self.assertTrue(self.service.tick(self.driver))
        self.assertEqual([ev[0] for ev in self.events], ['group', 'group', 'gone', 'start', 'recover'])
        ticket = self.driver._guardian_recover.call_args.args[0]
        self.assertEqual(ticket['checkpoint'], saved_checkpoint())

    def test_two_game_mains_are_handled_even_if_they_share_a_process(self):
        self.launcher.probe_game_windows = Mock(return_value='multiple')
        self.assertTrue(self.service.tick(self.driver))
        self.assertEqual(self.events, [('group', PROCESS)])

    def test_duplicate_cleanup_does_not_close_a_new_single_process(self):
        from wow_auction.bridge.launcher_bridge import LauncherError
        second = SimpleNamespace(pid=43, creation_time=10, path=PROCESS.path)
        self.launcher.identities = [PROCESS, second]
        self.launcher.request_group_close = Mock(side_effect=[LauncherError('弹窗'), None])
        with self.assertRaises(LauncherError):
            self.service.tick(self.driver)
        self.assertEqual(self.launcher.request_group_close.call_count, 2)
        self.launcher.identities = [SimpleNamespace(pid=43, creation_time=20, path=PROCESS.path)]
        self.clock.advance(5)
        self.assertTrue(self.service.tick(self.driver))
        self.assertEqual(self.launcher.request_group_close.call_count, 2)
        self.assertIsNone(self.service.ticket)

    def test_old_run_or_config_checkpoint_cannot_be_claimed_after_exit(self):
        self.launcher.identities = []
        for key, invalid in (('runId', 'old-run'), ('config', 'old-config')):
            original = self.store.state['checkpoint'][key]
            self.store.state['checkpoint'][key] = invalid
            with self.subTest(key=key), self.assertRaises(guardian.GuardianError):
                self.service.tick(self.driver)
            self.assertEqual(self.events, [])
            self.assertIsNone(self.service.ticket)
            self.store.state['checkpoint'][key] = original
            self.clock.advance(1)

    def test_initial_unconfirmed_start_never_claims_checkpoint_of_old_run(self):
        self.driver._run_id = ''
        self.driver._starting = {'request': 'new-start', 'submitted': False}
        self.launcher.identities = []
        self.driver._guardian_recover.return_value = False
        self.driver._guardian_recover.side_effect = None
        self.assertTrue(self.service.tick(self.driver))
        self.assertIsNone(self.service.ticket['checkpoint'])
        self.assertEqual(self.store.state['checkpoint']['runId'], 'original-run')

    def test_missing_checkpoint_never_launches_an_active_original_run(self):
        self.store.state['checkpoint'] = None
        self.launcher.identities = []
        with self.assertRaises(guardian.GuardianError):
            self.service.tick(self.driver)
        self.assertEqual(self.events, [])
        self.assertIsNone(self.service.ticket)

    def test_unconfirmed_start_crossing_22_preserves_start_without_quiescing(self):
        self.driver._run_id = ''
        pending_start = {'request': 'pending-start', 'submitted': True}
        self.driver._starting = pending_start
        self.driver._guardian_quiesce.side_effect = guardian.GuardianError('unconfirmed run must not quiesce')
        self.assertFalse(self.service.tick(self.driver))
        self.clock.advance(60)
        self.assertFalse(self.service.tick(self.driver))
        self.assertIs(self.driver._starting, pending_start)
        self.assertIsNone(self.service.ticket)
        self.assertIsNone(self.service.schedule.token)
        self.assertEqual(self.events, [])
        self.assertEqual(self.store.state['lastDaily'], '')
        self.driver._run_id = 'original-run'
        self.clock.advance(3)
        self.assertFalse(self.service.tick(self.driver))
        self.assertEqual(self.events, [])
        self.driver._guardian_quiesce.assert_not_called()

    def test_cancellation_in_each_stage_prevents_further_actions(self):
        for stage in ('quiescing', 'closing', 'launching', 'recovering'):
            self.service.ticket = {'stage': stage, 'generation': 3}
            self.service.requested_generation = 3
            self.service.schedule.token = 'run'
            self.driver._guardian_cancelled.return_value = True
            with self.subTest(stage=stage):
                self.assertFalse(self.service.tick(self.driver))
                self.assertIsNone(self.service.ticket)
                self.assertIsNone(self.service.requested_generation)
                self.assertIsNone(self.service.schedule.token)
                self.assertEqual(self.events, [])

    def test_disabled_guardian_cancels_existing_ticket(self):
        self.driver.desired_config = replace(config(), auto_reentry=False)
        self.service.ticket = {'stage': 'launching', 'generation': 3}
        self.assertFalse(self.service.tick(self.driver))
        self.assertIsNone(self.service.ticket)
        self.assertEqual(self.events, [])

    def test_preflight_waiting_does_not_close_or_repeat_quiesce(self):
        self.launcher.preflight = Mock(side_effect=[False, True])
        self.assertTrue(self.start_daily())
        self.assertEqual(self.events, [('quiesce',)])
        self.clock.advance(310)
        self.assertTrue(self.service.tick(self.driver))
        self.assertEqual([x[0] for x in self.events], ['quiesce', 'save', 'close'])

    def test_repeated_exit_discards_only_the_previous_process_receipts(self):
        self.launcher.identities = []
        self.driver._guardian_recover.side_effect = [False, True]
        self.assertTrue(self.service.tick(self.driver))
        ticket = self.service.ticket
        ticket.update(resume={'submitted': True}, gone=True)
        self.clock.advance(2)
        self.assertTrue(self.service.tick(self.driver))
        self.assertNotIn('resume', ticket)
        self.assertEqual(ticket['checkpoint'], saved_checkpoint())
        self.assertEqual(self.driver._guardian_process_gone.call_count, 2)

    def test_launcher_retries_without_new_run_until_ready_or_cancelled(self):
        from wow_auction.bridge.launcher_bridge import LauncherError
        run = real_driver()
        run._guardian = self.service
        run._guardian_process_gone = Mock()
        run._guardian_recover = Mock(return_value=True)
        self.launcher.identities = []
        self.launcher.ensure_started = Mock(side_effect=LauncherError('入口未就绪'))
        for _ in range(75):
            self.assertTrue(run._guardian_tick())
            self.assertTrue(run.guardian_busy)
            self.assertIn('5 秒后重试', run.guardian_retry_status)
            self.clock.advance(4)
            self.assertTrue(run._guardian_tick())
            self.assertIn('1 秒后重试', run.guardian_retry_status)
            self.clock.advance(1)
        self.assertEqual(self.launcher.ensure_started.call_count, 75)
        self.launcher.ensure_started.side_effect = None
        self.launcher.ensure_started.return_value = self.launcher.step
        self.assertTrue(run._guardian_tick())
        self.assertFalse(run.guardian_busy)
        self.assertEqual(run._guardian_recover.call_args.args[0]['checkpoint'], saved_checkpoint())
        run._guardian_process_gone.assert_called_once()
        self.clock.advance(3)
        self.launcher.probe_error = LauncherError('读取失败')
        self.assertTrue(run._guardian_tick())
        self.assertTrue(run._guardian_tick())
        run.stop.set()
        self.assertFalse(run._guardian_tick())
        self.assertFalse(run.guardian_busy)
        self.assertEqual(run.guardian_retry_status, '')

    def test_old_ticket_generation_cancels_before_process_probe_or_any_action(self):
        self.launcher.probe_game = Mock(return_value=[PROCESS])
        for manual in (False, True):
            self.service.ticket = {'stage': 'closing', 'generation': 2}
            self.driver._guardian_manual = 3 if manual else None
            with self.subTest(manual=manual):
                self.assertFalse(self.service.tick(self.driver, manual=manual))
                self.assertIsNone(self.service.ticket)
                self.launcher.probe_game.assert_not_called()
                self.assertEqual(self.events, [])

    def test_old_or_missing_checkpoint_generation_never_launches_original_run(self):
        self.launcher.identities = []
        for generation in (2, None):
            saved = saved_checkpoint()
            if generation is None:
                saved.pop('generation')
            else:
                saved['generation'] = generation
            self.store.state['checkpoint'] = saved
            with self.subTest(generation=generation), self.assertRaises(guardian.GuardianError):
                self.service.tick(self.driver)
            self.assertEqual(self.events, [])
            self.assertIsNone(self.service.ticket)
            self.clock.advance(1)

    def test_repeated_ticks_are_throttled_while_launch_is_pending(self):
        self.launcher.identities = []
        self.launcher.step = SimpleNamespace(stage='starting', message='fixture waiting', identities=())
        self.assertTrue(self.service.tick(self.driver))
        first_events = list(self.events)
        self.assertTrue(self.service.tick(self.driver))
        self.assertEqual(self.events, first_events)
        self.driver._guardian_recover.assert_not_called()

    def test_manual_restart_uses_quiesce_without_consuming_daily_date(self):
        self.service.request_restart(3)
        self.assertTrue(self.service.tick(self.driver))
        self.assertEqual([event[0] for event in self.events], ['quiesce', 'close'])
        self.assertEqual(self.store.state['lastDaily'], '')
        self.assertIsNone(self.service.requested_generation)
        with self.assertRaises(guardian.GuardianError):
            self.service.request_restart(3)

    def test_manual_launcher_test_never_restores_old_checkpoint(self):
        self.launcher.identities = []
        self.service.begin_test(self.driver)
        self.assertTrue(self.service.tick(self.driver, manual=True))
        ticket = self.driver._guardian_recover.call_args.args[0]
        self.assertTrue(ticket['manual'])
        self.assertIsNone(ticket['checkpoint'])
        self.assertFalse(any(event[0] in ('quiesce', 'close') for event in self.events))


class DriverGuardianTests(unittest.TestCase):
    def test_pause_end_f12_shutdown_and_generation_change_cancel(self):
        for change in ('pause', 'end', 'stop', 'f12', 'shutdown', 'generation'):
            run = real_driver()
            if change == 'pause':
                run._retained_run = {'generation': 3}
            elif change == 'end':
                run.active = False
            elif change == 'stop':
                run.stop.set()
            elif change == 'f12':
                run.emergency.latched.set()
            elif change == 'shutdown':
                run.shutdown.set()
            else:
                run.emergency.generation += 1
            with self.subTest(change=change):
                self.assertTrue(run._guardian_cancelled())
                with self.assertRaises(InputStopped):
                    run._guardian_recover({'generation': 3, 'manual': False, 'checkpoint': saved_checkpoint()})
                run._ensure_bridge.assert_not_called()

    def test_quiesce_confirms_and_persists_original_paused_run(self):
        run, ticket = real_driver(), {'generation': 3, 'identity': PROCESS}
        paused = snapshot(runPaused=True, running=False, spent=180, buyCount=18)
        paused['items'][0]['bought'] = 16
        run.client.hold_automation.return_value = {'pauseRunMatched': True}
        run.client.last_snapshot = paused
        run._guardian_quiesce(ticket)
        self.assertTrue(ticket['held'])
        self.assertEqual(ticket['checkpoint']['spentBase'], 100)
        self.assertEqual(run._guardian.store.state['checkpoint'], ticket['checkpoint'])
        self.assertEqual(run.client.hold_automation.call_args.args[1], 'original-run')
        run.client.command.assert_not_called()

    def test_unconfirmed_pause_or_failed_settlement_cannot_close(self):
        for result in ({'pauseRunMatched': False}, {'pauseRunMatched': True, 'localSettlementFailed': True},
                       {'pauseRunMatched': True, 'stopAuditError': 'fixture audit failure'}):
            run, ticket = real_driver(), {'generation': 3, 'identity': PROCESS}
            run.client.hold_automation.return_value = result
            with self.subTest(result=result), self.assertRaises(guardian.GuardianError):
                run._guardian_quiesce(ticket)
            self.assertNotIn('held', ticket)
            self.assertEqual(run._guardian.store.events, [])

    def test_stop_arriving_during_quiesce_prevents_checkpoint_commit(self):
        run, ticket = real_driver(), {'generation': 3, 'identity': PROCESS}
        def stopped(*args):
            run.stop.set()
            return {'pauseRunMatched': True}
        run.client.hold_automation.side_effect = stopped
        with self.assertRaises(InputStopped):
            run._guardian_quiesce(ticket)
        self.assertEqual(run._guardian.store.events, [])

    def test_stop_on_final_page_cannot_mark_restart_ready(self):
        run, ticket = real_driver(), {'generation': 3, 'identity': PROCESS}
        run.client.hold_automation.return_value = {'pauseRunMatched': True}
        run.client.last_snapshot = {'stateComplete': False}
        def stopped(guard):
            run.stop.set()
            result = snapshot(runPaused=True, running=False, spent=180, buyCount=18)
            result['items'][0]['bought'] = 16
            return result
        run.client.full_snapshot = Mock(side_effect=stopped)
        with self.assertRaises(InputStopped):
            run._guardian_quiesce(ticket)
        self.assertEqual(run._guardian.store.events, [])
        self.assertNotIn("held", ticket)

    def test_manual_continue_after_game_restart_rebinds_checkpoint_to_current_process(self):
        run = real_driver()
        launcher = FakeLauncher([])
        run._guardian = guardian.GameGuardian(MemoryStore(saved_checkpoint()), launcher)
        run._guardian.observed = PROCESS
        run._guardian.cancel()
        launcher.identities = [SimpleNamespace(pid=43, creation_time=88, path=PROCESS.path)]
        run._capture_guardian_checkpoint(snapshot(session='reopened'))
        saved = run._guardian.store.state['checkpoint']
        self.assertEqual((saved['process']['pid'], saved['process']['creation']), (43, 88))
        self.assertFalse(run._guardian_tick())
        self.assertIsNone(run._guardian.ticket)

    def test_checkpoint_capture_ignores_unconfirmed_start_and_other_run(self):
        run = real_driver()
        for run_id in ('', 'different-run'):
            run._run_id = run_id
            with self.subTest(run_id=run_id):
                run._capture_guardian_checkpoint(snapshot())
                self.assertEqual(run._guardian.store.events, [])
                run._guardian.launcher.probe_game.assert_not_called()

    def test_snapshot_read_failure_waits_without_declaring_process_gone(self):
        run = real_driver()
        run.client.snapshot.side_effect = SnapshotUnavailable('fixture memory unavailable')
        self.assertFalse(run._guardian_recover({'generation': 3, 'manual': False, 'checkpoint': saved_checkpoint()}))
        run.bridge.close.assert_not_called()
        run.bridge.send_guardian_restore.assert_not_called()
        run.client.command.assert_not_called()

    def test_process_gone_releases_bridge_once_and_stops_market(self):
        run, ticket = real_driver(), {}
        old_bridge = run.bridge
        run.market_service = Mock()
        run._guardian_process_gone(ticket)
        run._guardian_process_gone(ticket)
        old_bridge.close.assert_called_once_with()
        run.market_service.stopped.assert_called_once_with()
        self.assertIsNone(run.bridge)
        self.assertIsNone(run.client)

    def test_finish_refuses_changed_config_run_role_market_or_existing_running(self):
        for change in ('config', 'run', 'identity', 'market', 'running'):
            run, current = real_driver(), snapshot(session='new-session', running=False)
            if change == 'config':
                run.config = replace(run.config, budget=1001)
            elif change == 'run':
                run._run_id = 'new-run'
            elif change == 'identity':
                current['inventory']['identity'] = 'Player-other'
            elif change == 'market':
                current['inventory']['marketKey'] = 'other-market'
            else:
                current['running'] = True
            with self.subTest(change=change), self.assertRaises(guardian.GuardianError):
                run._guardian_finish_run({'generation': 3, 'checkpoint': saved_checkpoint()}, current)
            run.client.command.assert_not_called()
            run.bridge.send_guardian_restore.assert_not_called()

    def test_full_restore_raises_totals_to_scope_but_preserves_original_bases(self):
        run, saved = real_driver(), saved_checkpoint()
        run.ledger.state['counterScope'].update(spent=220, buyCount=22, bought={'3372': 20})
        current = snapshot(session='new-session', runId='disk-run', running=False)
        restored = snapshot(session='new-session', running=False, ack='restore-id', spent=220, buyCount=22)
        restored['items'][0]['bought'] = 20
        restored['guardianRestore'] = {'request': 'restore-id', 'session': 'new-session',
            'runId': 'original-run', 'startRequest': 'original-start'}
        resumed = copy.deepcopy(restored)
        resumed['running'] = True
        run.client.command.side_effect = [current, resumed]
        run.client.snapshot.return_value = restored
        with patch('wow_auction.desktop.uuid.uuid4', return_value=SimpleNamespace(hex='restore-id')):
            run._guardian_finish_run({'generation': 3, 'checkpoint': saved}, current)
        fields = run.bridge.send_guardian_restore.call_args.args[0].split('|')
        self.assertEqual(fields[9:13], ['220', '22', '100', '10'])
        self.assertEqual(fields[21:23], ['19', '3372,20,8,9,11'])
        self.assertEqual([call.args[0] for call in run.client.command.call_args_list], ['CONFIG', 'RESUME'])
        self.assertEqual(run.client.command.call_args.kwargs['run_id'], 'original-run')
        self.assertEqual(saved['spent'], 180)
        self.assertEqual(run._run_id, 'original-run')

    def test_scope_mismatch_blocks_restore_and_resume(self):
        run = real_driver()
        run.ledger.state['counterScope']['startRequest'] = 'other-start'
        current = snapshot(session='new-session', runId='disk-run', running=False)
        run.client.command.return_value = current
        with self.assertRaises(ValidationError):
            run._guardian_finish_run({'generation': 3, 'checkpoint': saved_checkpoint()}, current)
        self.assertEqual([call.args[0] for call in run.client.command.call_args_list], ['CONFIG'])
        run.bridge.send_guardian_restore.assert_not_called()

    def test_held_original_run_resumes_without_overwriting_plugin_progress(self):
        run = real_driver()
        current = snapshot(session='new-session', running=False, runPaused=True, spent=180, buyCount=18)
        current['items'][0]['bought'] = 16
        current['telemetry'] = {}
        resumed = copy.deepcopy(current)
        resumed.update(running=True, runPaused=False)
        run.client.command.side_effect = [current, resumed]
        run._guardian_finish_run({'generation': 3, 'checkpoint': saved_checkpoint(), 'held': True}, current)
        run.bridge.send_guardian_restore.assert_not_called()
        run.client.snapshot.assert_not_called()
        self.assertEqual([call.args[0] for call in run.client.command.call_args_list], ['CONFIG', 'RESUME'])
        self.assertTrue(run.client.command.call_args.kwargs['resume_paused'])

    def test_stale_inventory_and_mismatched_character_never_authorize_config_or_resume(self):
        for changes in (dict(inventoryStale=True, inventoryDeferred=True, inventoryIdentity=''),
                        dict(inventoryIdentity='Player-other'),
                        dict(guardian=dict(snapshot()['guardian'], identity='Player-other'))):
            run = real_driver()
            paused = snapshot(session='new', running=False, runPaused=True, **changes)
            with self.subTest(changes=list(changes)), self.assertRaises(guardian.GuardianError):
                run._guardian_finish_run({'generation': 3, 'checkpoint': saved_checkpoint(), 'held': True}, paused)
            run.client.command.assert_not_called()

    def test_pickup_internal_hold_resumes_only_the_trip_that_created_it(self):
        for source in ((3, 'old-session', 'original-run'), (2, 'old-session', 'original-run'),
                       (3, 'unrelated', 'original-run'), (3, 'old-session', 'another-run'), None):
            run = real_driver()
            run._pickup_return = source
            paused = snapshot(session='new', running=False, runPaused=True, spent=180, buyCount=18)
            paused['items'][0]['bought'] = 16
            run.client.command.side_effect = [paused, dict(paused, running=True, runPaused=False)]
            ticket = {'generation': 3, 'checkpoint': saved_checkpoint()}
            if source == (3, 'old-session', 'original-run'):
                run._guardian_finish_run(ticket, paused)
                self.assertEqual(run.client.command.call_args.args, ('RESUME', run.config))
                self.assertTrue(run.client.command.call_args.kwargs['resume_paused'])
                self.assertIsNone(run._pickup_return)
            else:
                with self.assertRaises(guardian.GuardianError):
                    run._guardian_finish_run(ticket, paused)
                self.assertNotIn('RESUME', [c.args[0] for c in run.client.command.call_args_list])
            run.bridge.send_guardian_restore.assert_not_called()

    def test_restore_already_confirmed_before_paging_does_not_require_last_ack_again(self):
        run = real_driver()
        before = snapshot(session='new', runId='disk', running=False)
        receipt = dict(request='restore-id', session='new', runId='original-run', startRequest='original-start')
        restored = snapshot(session='new', ack='restore-id', guardianRestore=receipt, running=False,
                            spent=180, buyCount=18)
        restored['items'][0]['bought'] = 16
        ticket = {'generation': 3, 'checkpoint': saved_checkpoint()}
        run.client.command.side_effect = [before, SnapshotUnavailable('未发送继续，分页中断'), dict(restored, running=True)]
        run.client.snapshot.return_value = restored
        with patch('wow_auction.desktop.uuid.uuid4', return_value=SimpleNamespace(hex='restore-id')), self.assertRaises(SnapshotUnavailable):
            run._guardian_finish_run(ticket, before)
        for change in ({'runPaused': True}, {'runActive': False}, {'runStartRequest': 'other'},
                       {'session': 'another'}, {'guardianRestore': {}}, {'configAck': 'changed'}):
            with self.subTest(change=change), self.assertRaises(guardian.GuardianError):
                run._guardian_finish_run(ticket, dict(restored, ack='state-end', **change))
        run._guardian_finish_run(ticket, dict(restored, ack='state-end'))
        self.assertEqual([call.args[0] for call in run.client.command.call_args_list], ['CONFIG', 'RESUME', 'RESUME'])
        run.bridge.send_guardian_restore.assert_called_once()
        run._schedule_jump.assert_called_once()

    def test_disconnected_action_settlement_keeps_checkpoint_and_pending_for_guardian(self):
        for cause, games, retriable in [(ProcessChanged(), [], True), (BridgeError(), [PROCESS], False),
                                       (OSError(), [], False), (InputStopped(), [], False)]:
            run = real_driver()
            run._guardian.store = MemoryStore(saved_checkpoint())
            run._guardian.launcher.probe_game.return_value = games
            run._guardian.launcher.probe_unresponsive.return_value = False
            run.journal, run.failed = Mock(), threading.Event()
            run.ledger.state['pending'] = {'session': 'old-session', 'actionId': 'pending-order'}
            error = ActionConsumptionFailed('动作收尾中断')
            error.__cause__ = cause
            self.assertIs(run._recover_later(error), retriable)
            self.assertEqual(run.ledger.state['pending']['actionId'], 'pending-order')
            run.client.command.assert_not_called()

    def test_old_plugin_without_restore_capability_cannot_resume_or_start(self):
        for telemetry in ({}, {'guardianRestoreVersion': 1}):
            run = real_driver()
            current = snapshot(session='new-session', runId='disk-run', running=False, telemetry=telemetry)
            run.client.command.return_value = current
            with self.subTest(telemetry=telemetry), self.assertRaises(guardian.GuardianError):
                run._guardian_finish_run({'generation': 3, 'checkpoint': saved_checkpoint()}, current)
            self.assertEqual([call.args[0] for call in run.client.command.call_args_list], ['CONFIG'])
            run.bridge.send_guardian_restore.assert_not_called()

    def test_failed_resume_receipt_is_not_reported_as_recovered(self):
        for changes in ({'running': False}, {'runId': 'other-run'}, {'error': 'fixture resume failed'}):
            run = real_driver()
            current = snapshot(session='new-session', running=False, runPaused=True, spent=180, buyCount=18)
            current['items'][0]['bought'] = 16
            resumed = copy.deepcopy(current)
            resumed.update(running=True, runPaused=False)
            resumed.update(changes)
            run.client.command.side_effect = [current, resumed]
            with self.subTest(changes=changes), self.assertRaises(guardian.GuardianError):
                run._guardian_finish_run({'generation': 3, 'checkpoint': saved_checkpoint(), 'held': True}, current)
            run._schedule_jump.assert_not_called()

    def test_unmatched_restore_receipt_never_resumes_or_starts_new_run(self):
        for mutation in ({'ack': 'old-ack'}, {'guardianRestore': {}}, {'error': 'fixture denied'}):
            run = real_driver()
            current = snapshot(session='new-session', runId='disk-run', running=False)
            run.client.command.return_value = current
            restored = snapshot(session='new-session', running=False, ack='restore-id',
                guardianRestore={'request': 'restore-id', 'session': 'new-session',
                    'runId': 'original-run', 'startRequest': 'original-start'})
            restored.update(mutation)
            run.client.snapshot.return_value = restored
            with self.subTest(mutation=mutation), \
                 patch('wow_auction.desktop.uuid.uuid4', return_value=SimpleNamespace(hex='restore-id')), \
                 self.assertRaises(guardian.GuardianError):
                run._guardian_finish_run({'generation': 3, 'checkpoint': saved_checkpoint()}, current)
            self.assertEqual([call.args[0] for call in run.client.command.call_args_list], ['CONFIG'])

    def test_stop_after_restore_send_prevents_resume(self):
        run = real_driver()
        current = snapshot(session='new-session', runId='disk-run', running=False)
        restored = snapshot(session='new-session', running=False, ack='restore-id', spent=180, buyCount=18,
            guardianRestore={'request': 'restore-id', 'session': 'new-session',
                'runId': 'original-run', 'startRequest': 'original-start'})
        restored['items'][0]['bought'] = 16
        run.client.command.return_value = current
        run.client.snapshot.return_value = restored
        run.bridge.send_guardian_restore.side_effect = lambda *args: run.stop.set()
        with patch('wow_auction.desktop.uuid.uuid4', return_value=SimpleNamespace(hex='restore-id')), \
             self.assertRaises(InputStopped):
            run._guardian_finish_run({'generation': 3, 'checkpoint': saved_checkpoint()}, current)
        self.assertEqual([call.args[0] for call in run.client.command.call_args_list], ['CONFIG'])

    def test_late_restore_receipt_uses_original_request_and_does_not_resend_config(self):
        run = real_driver()
        current = snapshot(session='new-session', runId='disk-run', running=False)
        ticket = {'generation': 3, 'checkpoint': saved_checkpoint()}
        run.client.command.return_value = current
        run.client.snapshot.side_effect = SnapshotUnavailable('暂未收到回执')
        with self.assertRaises(SnapshotUnavailable):
            run._guardian_finish_run(ticket, current)
        request = ticket['restore']['request']
        restored = snapshot(session='new-session', running=False, ack=request, spent=180, buyCount=18,
            guardianRestore={'request': request, 'session': 'new-session',
                'runId': 'original-run', 'startRequest': 'original-start'})
        restored['items'][0]['bought'] = 16
        run.client.command.return_value = dict(restored, running=True)
        run._guardian_finish_run(ticket, restored)
        self.assertEqual([call.args[0] for call in run.client.command.call_args_list], ['CONFIG', 'RESUME'])
        run.bridge.send_guardian_restore.assert_called_once()

    def test_interrupted_restore_reuses_identical_checkpoint_only_in_the_bound_session(self):
        run = real_driver()
        before = snapshot(session='new-session', runId='disk-run', running=False)
        ticket = {'generation': 3, 'checkpoint': saved_checkpoint()}
        run.client.command.return_value = before
        run.client.snapshot.side_effect = SnapshotUnavailable('恢复中断')
        with self.assertRaises(SnapshotUnavailable):
            run._guardian_finish_run(ticket, before)
        original = run.client._send_wire.call_args.args[0]
        for change in ({'session': 'different'}, {'configAck': 'different'}, {'runPaused': True},
                       {'runId': 'other'}, {'guardianRestore': {'request': 'other'}}):
            with self.subTest(change=change), self.assertRaises(guardian.GuardianError):
                run._guardian_finish_run(ticket, dict(before, **change))
        run.client._send_wire.assert_called_once()
        request = ticket['restore']['request']
        restored = snapshot(session='new-session', running=False, ack=request, spent=180, buyCount=18,
            guardianRestore={'request': request, 'session': 'new-session',
                'runId': 'original-run', 'startRequest': 'original-start'})
        restored['items'][0]['bought'] = 16
        run.client.snapshot.side_effect = None
        run.client.snapshot.return_value = restored
        run.client.command.return_value = dict(restored, running=True)
        run._guardian_finish_run(ticket, before)
        self.assertEqual([c.args[0] for c in run.client._send_wire.call_args_list], [original, original])
        self.assertEqual([c.args[0] for c in run.client.command.call_args_list], ['CONFIG', 'RESUME'])

    def submitted_resume(self):
        run = real_driver()
        current = snapshot(session='new-session', running=False, runPaused=True, spent=180, buyCount=18)
        current['items'][0]['bought'] = 16
        ticket = {'generation': 3, 'checkpoint': saved_checkpoint(), 'held': True, 'manual': False}
        def command(operation, *args, **kwargs):
            if operation == 'CONFIG':
                return current
            self.assertEqual(operation, 'RESUME')
            request = kwargs['request_id']
            run.client.last_command = {'operation': operation, 'request': request, 'submitted': True}
            raise SnapshotUnavailable('fixture delivered resume; acknowledgement read unavailable')
        run.client.command.side_effect = command
        with self.assertRaises(BridgeError):
            run._guardian_finish_run(ticket, current)
        self.assertEqual(ticket['resume']['session'], 'new-session')
        self.assertTrue(ticket['resume']['submitted'])
        self.assertTrue(ticket['resume']['request'])
        run._schedule_jump.assert_not_called()
        run.client.command.reset_mock()
        return run, ticket

    def test_delivered_resume_with_lost_read_is_confirmed_from_exact_receipt_only(self):
        run, ticket = self.submitted_resume()
        ticket["recoveringProcess"] = SimpleNamespace(pid=43, creation_time=88, path=PROCESS.path)
        current = snapshot(session='new-session', running=True, runPaused=False, spent=180, buyCount=18,
                           ack=ticket['resume']['request'])
        current['items'][0]['bought'] = 16
        run.client.snapshot.return_value = current
        self.assertTrue(run._guardian_recover(ticket))
        run.client.snapshot.assert_called_once_with(recovering=True)
        run.client.command.assert_not_called()
        run.bridge.send_guardian_restore.assert_not_called()
        run._schedule_jump.assert_called_once_with()
        saved = run._guardian.store.state['checkpoint']
        self.assertEqual((saved['sourceSession'], saved['process']['pid'], saved['generation']),
                         ('new-session', 43, 3))

    def test_submitted_resume_without_matching_ack_waits_without_resending(self):
        run, ticket = self.submitted_resume()
        current = snapshot(session='new-session', running=False, runPaused=True, spent=180, buyCount=18,
                           ack='unrelated-request')
        current['items'][0]['bought'] = 16
        with self.assertRaises(SnapshotUnavailable):
            run._guardian_finish_run(ticket, current)
        self.assertTrue(ticket['resume']['submitted'])
        run.client.command.assert_not_called()
        run.bridge.send_guardian_restore.assert_not_called()
        run._schedule_jump.assert_not_called()

    def test_submitted_resume_cannot_claim_other_running_session_run_or_start(self):
        for changes in ({'ack': 'unrelated-request'}, {'session': 'other-session'},
                        {'runId': 'other-run'}, {'runStartRequest': 'other-start'}):
            run, ticket = self.submitted_resume()
            current = snapshot(session='new-session', running=True, runPaused=False, spent=180, buyCount=18,
                               ack=ticket['resume']['request'])
            current['items'][0]['bought'] = 16
            current.update(changes)
            with self.subTest(changes=changes), self.assertRaises(guardian.GuardianError):
                run._guardian_finish_run(ticket, current)
            run.client.command.assert_not_called()
            run.bridge.send_guardian_restore.assert_not_called()
            run._schedule_jump.assert_not_called()


if __name__ == '__main__':
    unittest.main()
