"""Window selection and reader ownership; in-memory fakes only, no game or input."""
import threading
import unittest
from pathlib import PureWindowsPath
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wow_auction.addon_installer import ClientValidationError, InstallerError
from wow_auction.bridge.winbridge import BridgeError, FocusError, InputStopped, ProcessChanged, WindowsBridge, resolve_game_exe


class DriverWindowRecoveryTests(unittest.TestCase):
    def test_idle_process_change_releases_bridge_and_next_connection_resolves_new_path(self):
        from wow_auction.desktop import Driver
        from tests.test_hot_update import driver

        run = driver()
        run.active = False
        run.bridge.close = Mock()
        previous = run.bridge
        run._failure(ProcessChanged('fixture game restarted'))
        previous.close.assert_called_once_with()
        self.assertIsNone(run.bridge)
        self.assertIsNone(run.client)

        replacement = Mock(game_exe='new-client-path')
        with patch('wow_auction.desktop.resolve_game_exe', return_value='new-client-path') as resolve, \
                patch('wow_auction.desktop.WindowsBridge', return_value=replacement) as create:
            Driver._ensure_bridge(run, run.config)
            Driver._ensure_bridge(run, run.config)
        resolve.assert_called_once_with(run.config.game_exe)
        create.assert_called_once_with('new-client-path', run.stop, run.emergency)
        self.assertIs(run.bridge, replacement)
        self.assertIs(run.client.bridge, replacement)


class WindowRecoveryTests(unittest.TestCase):
    def bridge(self, *, target=None, reader=None):
        bridge = object.__new__(WindowsBridge)
        bridge._closed = False
        bridge._owns_emergency = False
        bridge.use_cache = False
        bridge.stop = threading.Event()
        bridge.emergency = Mock()
        bridge.emergency.pressed.return_value = False
        bridge._target, bridge._reader = target, reader
        bridge._last_frame = None
        bridge._stale_sessions = {}
        bridge.windows = Mock(return_value=[])
        bridge.user32 = Mock(spec=['GetForegroundWindow', 'GetWindowThreadProcessId', 'MapVirtualKeyW'])
        bridge.user32.MapVirtualKeyW.return_value = 1
        bridge._post = Mock()
        bridge.action_key = bridge.ACTION_KEY
        return bridge

    def reader(self, *, alive=True):
        reader = Mock()
        reader.alive.return_value = alive
        reader.anchor = None
        return reader

    def test_no_window_and_multiple_windows_give_distinct_reasons_without_binding(self):
        for windows, reason in (([], '未找到'), ([(10, 22), (11, 23)], '检测到 2 个')):
            with self.subTest(count=len(windows)):
                bridge = self.bridge()
                bridge.windows.return_value = windows
                with patch('wow_auction.bridge.winbridge.MemoryReader') as create_reader:
                    with self.assertRaisesRegex(FocusError, reason):
                        bridge.assert_ready()
                create_reader.assert_not_called()
                self.assertIsNone(bridge._target)
                bridge._post.assert_not_called()
                self.assertFalse(bridge.stop.is_set())

    def test_single_window_binds_only_its_pid_and_reuses_live_reader(self):
        bridge = self.bridge()
        bridge.windows.return_value = [(10, 22)]
        reader = self.reader()
        with patch('wow_auction.bridge.winbridge.MemoryReader', return_value=reader) as create_reader, patch('wow_auction.bridge.winbridge.Path') as path:
            self.assertEqual(bridge.assert_ready(), 10)
            self.assertEqual(bridge.assert_ready(), 10)
        create_reader.assert_called_once_with(22, bridge._check_stop, None)
        path.assert_not_called()
        self.assertIs(bridge._reader, reader)
        self.assertEqual(bridge._target, (10, 22))
        reader.close.assert_not_called()
        bridge._post.assert_not_called()

    def test_two_then_zero_then_one_window_can_connect_without_restarting_bridge(self):
        bridge = self.bridge()
        bridge.windows.side_effect = [[(10, 22), (11, 23)], [], [(12, 24)]]
        reader = self.reader()
        with patch('wow_auction.bridge.winbridge.MemoryReader', return_value=reader) as create_reader:
            for reason in ('检测到 2 个', '未找到'):
                with self.assertRaisesRegex(FocusError, reason):
                    bridge.wait_ready(0)
            self.assertEqual(bridge.wait_ready(0), 12)
        create_reader.assert_called_once_with(24, bridge._check_stop, None)
        self.assertFalse(bridge.stop.is_set())
        bridge.emergency.begin_request.assert_not_called()
        bridge._post.assert_not_called()

    def test_wait_timeout_keeps_the_actual_window_problem(self):
        bridge = self.bridge()
        bridge.windows.return_value = [(10, 22), (11, 23)]
        with self.assertRaisesRegex(FocusError, '等待唯一游戏窗口超时.*检测到 2 个.*只保留一个'):
            bridge.wait_ready(0)
        bridge._post.assert_not_called()

    def test_replaced_pid_or_window_closes_old_reader_before_owner_reconnects(self):
        for replacement in ((10, 23), (11, 22), (11, 23)):
            with self.subTest(replacement=replacement):
                reader = self.reader()
                bridge = self.bridge(target=(10, 22), reader=reader)
                bridge._last_frame = {'value': {'session': 'old-session'}}
                bridge._stale_sessions = {'old-session': (9, 9.0)}
                bridge.windows.return_value = [replacement]
                with patch('wow_auction.bridge.winbridge.MemoryReader') as create_reader:
                    with self.assertRaises(ProcessChanged):
                        bridge.assert_ready()
                reader.close.assert_called_once()
                create_reader.assert_not_called()
                self.assertIsNone(bridge._reader)
                self.assertIsNone(bridge._last_frame)
                self.assertEqual(bridge._stale_sessions, {})
                self.assertEqual(bridge._target, (10, 22))
                bridge._post.assert_not_called()
                bridge.close()
                reader.close.assert_called_once()

    def test_dead_reader_is_reclaimed_even_if_windows_reuses_same_pid_and_handle(self):
        reader = self.reader(alive=False)
        bridge = self.bridge(target=(10, 22), reader=reader)
        bridge._last_frame = {'value': {'session': 'old-session'}}
        bridge.windows.return_value = [(10, 22)]
        with patch('wow_auction.bridge.winbridge.MemoryReader') as create_reader:
            with self.assertRaises(ProcessChanged):
                bridge.assert_ready()
        reader.close.assert_called_once()
        create_reader.assert_not_called()
        self.assertIsNone(bridge._reader)
        self.assertIsNone(bridge._last_frame)
        bridge._post.assert_not_called()

    def test_bound_two_then_zero_then_replacement_never_reuses_old_reader(self):
        reader = self.reader()
        bridge = self.bridge(target=(10, 22), reader=reader)
        bridge.windows.side_effect = [[(10, 22), (11, 23)], [], [(12, 24)]]
        with patch('wow_auction.bridge.winbridge.MemoryReader') as create_reader:
            for _ in range(2):
                with self.assertRaises(FocusError):
                    bridge.assert_ready()
            with self.assertRaises(ProcessChanged):
                bridge.assert_ready()
        reader.close.assert_called_once()
        reader.find.assert_not_called()
        create_reader.assert_not_called()
        bridge._post.assert_not_called()

    def test_f12_prevents_window_recovery_and_trade_input(self):
        bridge = self.bridge()
        bridge.emergency.pressed.return_value = True
        bridge.windows.return_value = [(10, 22)]
        with patch('wow_auction.bridge.winbridge.MemoryReader') as create_reader:
            for operation in (bridge.assert_ready, bridge.action):
                with self.assertRaisesRegex(InputStopped, 'F12'):
                    operation()
        create_reader.assert_not_called()
        bridge.windows.assert_not_called()
        bridge._post.assert_not_called()
        self.assertTrue(bridge.stop.is_set())


class WindowEnumerationTests(unittest.TestCase):
    def test_only_visible_windows_from_exact_configured_executable_are_candidates(self):
        bridge = object.__new__(WindowsBridge)
        bridge.game_exe = 'configured-infinite-client'
        bridge.WNDENUMPROC = lambda callback: callback
        bridge.user32 = Mock()
        bridge.user32.IsWindowVisible.side_effect = lambda hwnd: hwnd != 20
        pids = {10: 100, 20: 200, 30: 300, 40: 400}

        def process_id(hwnd, pointer):
            pointer._obj.value = pids[hwnd]
            return 1

        def enumerate_windows(callback, data):
            for hwnd in pids:
                self.assertTrue(callback(hwnd, data))
            return True

        bridge.user32.GetWindowThreadProcessId.side_effect = process_id
        bridge.user32.EnumWindows.side_effect = enumerate_windows
        bridge._process_path = Mock(side_effect=lambda pid: {
            100: bridge.game_exe, 300: 'other-game-version', 400: None}[pid])
        self.assertEqual(bridge.windows(), [(10, 100)])
        self.assertEqual([call.args[0] for call in bridge._process_path.call_args_list], [100, 300, 400])


class GamePathResolutionTests(unittest.TestCase):
    OLD = r'C:\PreviousComputer\_forever_\Wow.exe'
    MOVED = r'D:\MovedClient\_forever_\Wow.exe'

    def setUp(self):
        self.processes = self.patch('wow_auction.addon_installer._process_paths', return_value=[])
        self.inspect = self.patch('wow_auction.addon_installer.inspect_client', side_effect=lambda path, **kw: SimpleNamespace(executable=path))
        self.discover = self.patch('wow_auction.bridge.winbridge.find_game_exe', return_value='discovered-client')
        self.patch('wow_auction.bridge.winbridge.canonical_game_path', side_effect=self.canonical)

    def patch(self, name, **kwargs):
        patcher = patch(name, **kwargs)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    @staticmethod
    def canonical(value):
        path = PureWindowsPath(value)
        if tuple(part.casefold() for part in path.parts[-2:]) != ('_forever_', 'wow.exe'):
            raise BridgeError('仅支持无限客户端')
        return str(path).casefold()

    def test_running_moved_client_takes_priority_over_stale_saved_path(self):
        self.processes.return_value = [self.MOVED]
        def inspect(path, *, for_runtime):
            self.assertTrue(for_runtime)
            if path == self.OLD:
                raise ClientValidationError('保存的客户端已不存在')
            return SimpleNamespace(executable=path)
        self.inspect.side_effect = inspect
        self.assertEqual(resolve_game_exe(self.OLD), self.canonical(self.MOVED))
        self.processes.assert_called_once_with({'wow.exe'}, strict=True)
        self.inspect.assert_called_once_with(self.canonical(self.MOVED), for_runtime=True)
        self.discover.assert_not_called()

    def test_saved_existing_client_does_not_override_another_running_client(self):
        self.processes.return_value = [self.MOVED]
        self.assertEqual(resolve_game_exe(self.OLD), self.canonical(self.MOVED))
        self.assertNotIn(self.OLD, [call.args[0] for call in self.inspect.call_args_list])

    def test_distinct_running_clients_are_rejected_even_when_one_matches_saved_path(self):
        self.processes.return_value = [self.OLD, self.MOVED]
        with self.assertRaisesRegex(BridgeError, '不同目录.*多个.*只保留'):
            resolve_game_exe(self.OLD)
        self.assertEqual(self.inspect.call_count, 2)
        self.discover.assert_not_called()

    def test_same_running_path_is_deduplicated_before_validation(self):
        self.processes.return_value = [self.MOVED, self.MOVED.upper()]
        self.assertEqual(resolve_game_exe(), self.canonical(self.MOVED))
        self.inspect.assert_called_once_with(self.canonical(self.MOVED), for_runtime=True)
        self.discover.assert_not_called()

    def test_other_game_versions_do_not_replace_a_verified_saved_client(self):
        self.processes.return_value = [r'D:\DifferentGame\_retail_\Wow.exe']
        self.assertEqual(resolve_game_exe(self.OLD), self.canonical(self.OLD))
        self.inspect.assert_called_once_with(self.OLD, for_runtime=True)
        self.discover.assert_not_called()

    def test_no_running_client_uses_verified_saved_path_before_install_discovery(self):
        self.assertEqual(resolve_game_exe(self.OLD), self.canonical(self.OLD))
        self.inspect.assert_called_once_with(self.OLD, for_runtime=True)
        self.discover.assert_not_called()

    def test_invalid_saved_path_falls_back_to_existing_install_discovery(self):
        self.inspect.side_effect = ClientValidationError('保存的客户端已不存在')
        self.assertEqual(resolve_game_exe(self.OLD), 'discovered-client')
        self.discover.assert_called_once_with()

    def test_without_running_or_saved_client_keeps_existing_install_discovery(self):
        self.assertEqual(resolve_game_exe(), 'discovered-client')
        self.inspect.assert_not_called()
        self.discover.assert_called_once_with()

    def test_rejected_running_infinite_client_never_falls_back_to_another_install(self):
        self.processes.return_value = [self.MOVED]
        self.inspect.side_effect = ClientValidationError('程序版本不是已验证的无限客户端')
        with self.assertRaisesRegex(BridgeError, '运行中的无限客户端未通过验证.*程序版本'):
            resolve_game_exe(self.OLD)
        self.inspect.assert_called_once_with(self.canonical(self.MOVED), for_runtime=True)
        self.discover.assert_not_called()

    def test_running_client_read_failure_is_explicit_and_never_uses_saved_path(self):
        self.processes.return_value = [self.MOVED]
        self.inspect.side_effect = InstallerError('无法读取或验证游戏目录，请检查读取权限')
        with self.assertRaisesRegex(BridgeError, '运行中的无限客户端未通过验证.*读取权限'):
            resolve_game_exe(self.OLD)
        self.discover.assert_not_called()

    def test_process_enumeration_or_ownership_failure_never_silently_uses_saved_path(self):
        for error in (InstallerError('无法完整枚举游戏进程'), InstallerError('无法确认游戏进程归属'),
                      PermissionError('process query denied')):
            with self.subTest(error=type(error).__name__):
                self.processes.side_effect = error
                with self.assertRaisesRegex(BridgeError, '运行状态或进程归属.*读取权限'):
                    resolve_game_exe(self.OLD)
        self.assertEqual(self.processes.call_count, 3)
        self.inspect.assert_not_called()
        self.discover.assert_not_called()


if __name__ == '__main__':
    unittest.main()
