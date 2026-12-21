"""Fake-clock/native health checks never probe, hang or terminate a real game."""
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from wow_auction.bridge import launcher_bridge as bridge
from wow_auction.game_health import GameHangTimer


GAME_PATH = r'C:\fixture\_forever_\Wow.exe'
IDENTITY = bridge.ProcessIdentity(10, 111, bridge._path(GAME_PATH))


class HangTimerTests(unittest.TestCase):
    def setUp(self):
        self.timer = GameHangTimer()

    def observe(self, now, *, identity=IDENTITY, unresponsive=True, active=True):
        return self.timer.observe(identity, unresponsive, active, now)

    def test_default_five_minute_boundary_triggers_once_without_sleeping(self):
        for now in (0, 1, 60, 180, 299.999):
            self.assertFalse(self.observe(now))
        self.assertTrue(self.observe(300))
        self.assertFalse(self.observe(300))
        self.assertFalse(self.observe(600))
        self.assertEqual(self.timer.started_at, 0)
        self.assertTrue(self.timer.confirmed)
        self.assertFalse(self.observe(601, unresponsive=None))
        self.assertFalse(self.timer.confirmed)

    def test_custom_minutes_require_a_full_interval_after_change(self):
        for minutes in (1, 10, 1440):
            with self.subTest(minutes=minutes):
                self.timer.reset()
                self.assertFalse(self.observe(0))
                for now in (120, 120 + minutes * 60 - .001):
                    self.assertFalse(self.timer.observe(IDENTITY, True, True, now, hang_minutes=minutes))
                self.assertTrue(self.timer.observe(IDENTITY, True, True, 120 + minutes * 60, hang_minutes=minutes))

    def test_invalid_minutes_cancel_the_timer(self):
        for minutes in (True, None, 0, -1, 1.5, 1441):
            with self.subTest(minutes=minutes):
                self.observe(0)
                with self.assertRaises(ValueError):
                    self.timer.observe(IDENTITY, True, True, 180, hang_minutes=minutes)
                self.assertIsNone(self.timer.started_at)

    def test_responsive_inactive_and_unknown_observations_restart_full_interval(self):
        for condition in ({"unresponsive": False}, {"unresponsive": None}, {"active": False}, {"identity": None}):
            with self.subTest(condition=condition):
                self.timer.reset()
                self.observe(10)
                self.assertFalse(self.observe(189, **condition))
                self.assertIsNone(self.timer.started_at)
                self.assertFalse(self.observe(190))
                self.assertFalse(self.observe(489.999))
                self.assertTrue(self.observe(490))

    def test_pid_creation_time_and_path_changes_each_begin_a_fresh_interval(self):
        for identity in (replace(IDENTITY, pid=11), replace(IDENTITY, creation_time=112),
                         replace(IDENTITY, path=bridge._path(r'C:\other\_forever_\Wow.exe'))):
            with self.subTest(identity=identity):
                self.timer.reset()
                self.observe(0)
                self.assertFalse(self.observe(179, identity=identity))
                self.assertFalse(self.observe(180, identity=identity))
                self.assertTrue(self.observe(479, identity=identity))

    def test_cancellation_reset_prevents_carrying_old_hang_into_new_run(self):
        self.observe(0)
        self.timer.reset()
        self.assertFalse(self.observe(180))
        self.assertFalse(self.observe(479))
        self.assertTrue(self.observe(480))

    def test_clock_rollback_starts_over_and_invalid_clock_clears_continuity(self):
        self.observe(100)
        self.assertFalse(self.observe(279))
        self.assertFalse(self.observe(50))
        self.assertFalse(self.observe(349.999))
        self.assertTrue(self.observe(350))
        for now in (True, None, -1, "600", float('nan'), float('inf'), 10**1000):
            with self.subTest(now=repr(now)):
                self.timer.reset()
                self.observe(0)
                with self.assertRaises(ValueError):
                    self.observe(now)
                self.assertIsNone(self.timer.started_at)

    def test_truthy_non_boolean_flags_are_not_hang_evidence(self):
        for condition in ({"unresponsive": 1}, {"unresponsive": "hung"}, {"active": 1}, {"active": "active"}):
            with self.subTest(condition=condition):
                self.assertFalse(self.observe(0, **condition))
                self.assertFalse(self.observe(1000, **condition))
                self.assertIsNone(self.timer.started_at)


class HealthNative:
    def __init__(self):
        self.game = IDENTITY
        self.games = [self.game]
        self.window = bridge._Window(100, self.game.pid, '魔兽世界', 'GxWindowClass', True, True, 0)
        self.window_list = [self.window]
        self.hung = True
        self.reused = False
        self.process_error = False
        self.active_leases = 0
        self.lease_rights = []
        self.closed = []
        self.probe = Mock(side_effect=lambda *_: self.hung)

    def processes(self, name):
        assert name == 'wow.exe'
        if self.process_error:
            raise bridge.LauncherError('fixture process read failed')
        return self.games

    @contextmanager
    def lease(self, identity, *, terminate=False):
        if self.reused or identity != self.game:
            raise bridge.LauncherError('fixture identity changed')
        self.lease_rights.append(terminate)
        self.active_leases += 1
        try:
            yield 123
        finally:
            self.active_leases -= 1

    def windows(self, identities):
        return self.window_list

    def verify_window(self, window, identity):
        if self.reused or identity != self.game or window not in self.window_list or window.pid != identity.pid:
            raise bridge.LauncherError('fixture window changed')

    def window_unresponsive(self, window, identity):
        self.verify_window(window, identity)
        return self.probe(window, identity)

    def terminate_hung(self, handle, window, identity):
        assert handle == 123
        self.verify_window(window, identity)
        if not self.window_unresponsive(window, identity):
            raise bridge.LauncherError('fixture recovered')
        self.closed.append(identity)


class LauncherHealthTests(unittest.TestCase):
    def setUp(self):
        self.native = HealthNative()
        self.cancelled = False
        with patch.object(bridge, '_Win32', return_value=self.native):
            self.launcher = bridge.LauncherBridge(GAME_PATH, cancelled=lambda: self.cancelled)

    def tearDown(self):
        self.assertEqual(self.native.active_leases, 0)

    def test_probe_uses_only_verified_native_window_and_never_modifies_game(self):
        for hung in (True, False):
            self.native.hung = hung
            self.assertIs(self.launcher.probe_unresponsive(IDENTITY), hung)
        self.assertEqual(self.native.closed, [])
        self.assertEqual(self.native.lease_rights, [False, False])
        self.assertEqual(self.native.probe.call_args, call(self.native.window, IDENTITY))

    def test_force_close_rechecks_hung_and_uses_exact_held_process_identity(self):
        step = self.launcher.force_close_hung(IDENTITY)
        self.assertEqual(step.stage, 'force_close_requested')
        self.assertEqual(step.identities, (IDENTITY,))
        self.assertEqual(self.native.closed, [IDENTITY])
        self.assertEqual(self.native.lease_rights, [True])
        self.assertEqual(self.native.probe.call_count, 2)

    def test_responsive_game_is_never_forced_closed(self):
        self.native.hung = False
        with self.assertRaisesRegex(bridge.LauncherError, '恢复响应'):
            self.launcher.force_close_hung(IDENTITY)
        self.assertEqual(self.native.closed, [])

    def test_group_close_requires_the_exact_group_and_every_main_window_hung(self):
        group = (IDENTITY, replace(IDENTITY, pid=11))
        self.native.games = list(group)
        self.native.window_list.append(replace(self.native.window, hwnd=101))
        self.native.probe.side_effect = [True, False]
        self.assertFalse(self.launcher.probe_unresponsive(IDENTITY, group=group))
        self.native.probe.side_effect = [True, False]
        with self.assertRaises(bridge.LauncherError):
            self.launcher.force_close_hung(IDENTITY, group=group)
        self.native.games[1] = replace(group[1], creation_time=999)
        with self.assertRaises(bridge.LauncherError):
            self.launcher.force_close_hung(IDENTITY, group=group)
        self.assertFalse(self.native.closed)
        self.native.games = list(group)
        self.native.probe.side_effect = None
        self.native.probe.return_value = True
        self.launcher.force_close_hung(IDENTITY, group=group)
        self.assertEqual(self.native.closed, [IDENTITY])

    def test_recovery_between_probe_and_final_native_action_prevents_termination(self):
        self.native.probe.side_effect = [True, False]
        with self.assertRaises(bridge.LauncherError):
            self.launcher.force_close_hung(IDENTITY)
        self.assertEqual(self.native.closed, [])

    def test_wrong_path_invalid_identity_pid_reuse_and_creation_change_are_rejected(self):
        for identity in (None, replace(IDENTITY, pid=0), replace(IDENTITY, pid=True),
                         replace(IDENTITY, pid=2**32), replace(IDENTITY, creation_time=0),
                         replace(IDENTITY, creation_time=True), replace(IDENTITY, creation_time=2**64),
                         replace(IDENTITY, creation_time=112),
                         replace(IDENTITY, path=bridge._path(r'C:\other\_forever_\Wow.exe'))):
            with self.subTest(identity=identity):
                for method in (self.launcher.probe_unresponsive, self.launcher.force_close_hung):
                    with self.assertRaises(bridge.LauncherError):
                        method(identity)
        self.assertEqual(self.native.closed, [])
        self.assertEqual(self.native.probe.call_count, 0)

    def test_missing_multiple_or_unreadable_processes_are_not_hang_evidence(self):
        for identities in ([], [IDENTITY, replace(IDENTITY, pid=11)]):
            self.native.games = identities
            for method in (self.launcher.probe_unresponsive, self.launcher.force_close_hung):
                with self.assertRaises(bridge.LauncherError):
                    method(IDENTITY)
        self.native.games, self.native.process_error = [IDENTITY], True
        with self.assertRaises(bridge.LauncherError):
            self.launcher.probe_unresponsive(IDENTITY)
        self.assertEqual(self.native.probe.call_count, 0)
        self.assertEqual(self.native.closed, [])

    def test_missing_duplicate_dialog_or_wrong_main_window_is_rejected(self):
        for windows in ([], [self.native.window, replace(self.native.window, hwnd=101)],
                        [replace(self.native.window, title='Battle.net')],
                        [replace(self.native.window, class_name='Ghost')],
                        [replace(self.native.window, owner=200)],
                        [self.native.window, bridge._Window(101, 10, '提示', '#32770', True, True, 100)]):
            with self.subTest(windows=windows):
                self.native.window_list = windows
                for method in (self.launcher.probe_unresponsive, self.launcher.force_close_hung):
                    with self.assertRaises(bridge.LauncherError):
                        method(IDENTITY)
        self.assertEqual(self.native.probe.call_count, 0)
        self.assertEqual(self.native.closed, [])

    def test_changed_process_after_probe_cannot_produce_hang_result_or_close_replacement(self):
        for method in (self.launcher.probe_unresponsive, self.launcher.force_close_hung):
            self.native.games = [IDENTITY]
            def changed(*_):
                self.native.games = [replace(IDENTITY, creation_time=112)]
                return True
            self.native.probe.side_effect = changed
            with self.assertRaises(bridge.LauncherError):
                method(IDENTITY)
        self.assertEqual(self.native.closed, [])

    def test_f12_pause_or_stop_cancellation_before_and_after_probe_blocks_action(self):
        for method in (self.launcher.probe_unresponsive, self.launcher.force_close_hung):
            self.cancelled = True
            with self.assertRaises(bridge.LauncherCancelled):
                method(IDENTITY)
        self.cancelled = False
        def cancelled_during_probe(*_):
            self.cancelled = True
            return True
        self.native.probe.side_effect = cancelled_during_probe
        with self.assertRaises(bridge.LauncherCancelled):
            self.launcher.force_close_hung(IDENTITY)
        self.assertEqual(self.native.closed, [])


class NativeHealthResourceTests(unittest.TestCase):
    def native(self):
        native = object.__new__(bridge._Win32)
        native.check, native.kernel, native.user = Mock(), Mock(), Mock()
        native.kernel.OpenProcess.return_value = 123
        native.kernel.TerminateProcess.return_value = True
        return native

    def test_health_probe_has_only_native_hung_read_and_revalidates_window(self):
        native = self.native()
        window = HealthNative().window
        for hung in (1, 0):
            native.user.IsHungAppWindow.return_value = hung
            with patch.object(native, 'verify_window') as verify:
                self.assertIs(native.window_unresponsive(window, IDENTITY), bool(hung))
            self.assertEqual(verify.call_args_list, [call(window, IDENTITY)] * 2)
        native.kernel.TerminateProcess.assert_not_called()

    def test_native_termination_uses_leased_handle_and_releases_it(self):
        native, window = self.native(), HealthNative().window
        with patch.object(native, '_identity', return_value=IDENTITY), \
                patch.object(native, 'window_unresponsive', return_value=True):
            with native.lease(IDENTITY, terminate=True) as handle:
                native.terminate_hung(handle, window, IDENTITY)
        native.kernel.OpenProcess.assert_called_once_with(0x1000 | 0x100000 | 0x0001, False, IDENTITY.pid)
        native.kernel.TerminateProcess.assert_called_once_with(123, 1)
        native.kernel.CloseHandle.assert_called_once_with(123)

    def test_native_close_rechecks_identity_hung_and_cancellation_and_closes_handle_on_failure(self):
        for condition in ('reused', 'responsive', 'cancelled', 'failed'):
            with self.subTest(condition=condition):
                native, window = self.native(), HealthNative().window
                checks = 0
                def check():
                    nonlocal checks
                    checks += 1
                    if condition == 'cancelled' and checks >= 2:
                        raise bridge.LauncherCancelled('fixture cancelled')
                native.check = check
                native.kernel.TerminateProcess.return_value = condition != 'failed'
                identities = [IDENTITY, replace(IDENTITY, creation_time=112) if condition == 'reused' else IDENTITY]
                with patch.object(native, '_identity', side_effect=identities), \
                        patch.object(native, 'window_unresponsive', return_value=condition != 'responsive'):
                    with self.assertRaises(bridge.LauncherError):
                        with native.lease(IDENTITY, terminate=True) as handle:
                            native.terminate_hung(handle, window, IDENTITY)
                native.kernel.CloseHandle.assert_called_once_with(123)
                if condition != 'failed':
                    native.kernel.TerminateProcess.assert_not_called()


if __name__ == '__main__':
    unittest.main()
