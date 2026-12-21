"""In-memory launcher regression; never enumerates or operates real windows."""
from contextlib import contextmanager
import ctypes
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from wow_auction.bridge import launcher_bridge as bridge


GAME_PATH = r'C:\fixture\_forever_\Wow.exe'
LAUNCHER_PATH = r'C:\fixture\Battle.net\Battle.net.exe'
WARNING = (bridge.WARNING_BODY + '\n\nCPU Name: 13th Gen Intel(R) Core(TM) i9-13900K\n'
    'Motherboard Name: EXAMPLE Z790-A GAMING WIFI\nBIOS Release Date: 11/29/2024\nMicrocode Version: 0x12B')


class Element:
    def __init__(self, kind, name='', automation_id='', pid=20, *, hidden=False, enabled=True,
            aria_role='', aria_properties='', modal=False, window_pattern=False):
        self.control_type, self.text, self.id, self.process_id = kind, name, automation_id, pid
        self.hidden, self.enabled = hidden, enabled
        self.role, self.properties = aria_role, aria_properties
        self.modal, self.window_pattern = modal, window_pattern

    def name(self):
        return self.text

    def automation_id(self):
        return self.id

    def kind(self):
        return self.control_type

    def pid(self):
        return self.process_id

    def integer(self, slot):
        assert slot == 28
        return int(self.enabled)

    def offscreen(self):
        return self.hidden

    def aria_role(self):
        return self.role

    def aria_properties(self):
        return self.properties


class Native:
    def __init__(self):
        self.game = bridge.ProcessIdentity(10, 111, bridge._path(GAME_PATH))
        self.launcher = bridge.ProcessIdentity(20, 222, bridge._path(LAUNCHER_PATH))
        self.games = []
        self.launchers = [self.launcher]
        self.window_list = [bridge._Window(200, 20, '战网', 'fixture', True, True, 0)]
        self.closed = []
        self.active_leases = 0
        self.reused = False
        self.process_error = False
        self.restored = []
        self.restore_stays_minimized = False

    def processes(self, name):
        if self.process_error:
            raise bridge.LauncherError('fixture unreadable process')
        return self.games if name == 'wow.exe' else self.launchers

    @contextmanager
    def lease(self, identity):
        if self.reused:
            raise bridge.LauncherError('fixture reused pid')
        self.active_leases += 1
        try:
            yield 123
        finally:
            self.active_leases -= 1

    def windows(self, identities):
        pids = {item.pid for item in identities}
        return [window for window in self.window_list if window.pid in pids]

    def verify_window(self, window, identity, *, for_restore=False):
        if (self.reused or window.pid != identity.pid or not window.enabled
                or not (window.visible or for_restore and window.minimized)):
            raise bridge.LauncherError('fixture changed window')

    def post_close(self, hwnd):
        self.closed.append(hwnd)

    def restore_window(self, window, identity):
        with self.lease(identity):
            self.verify_window(window, identity, for_restore=True)
            self.restored.append(window.hwnd)
            if not self.restore_stays_minimized:
                self.window_list = [replace(value, visible=True, minimized=False) if value.hwnd == window.hwnd else value
                                    for value in self.window_list]


class UI:
    unique = staticmethod(bridge._UIAutomation.unique)
    assert_actionable = bridge._UIAutomation.assert_actionable
    assert_no_child_windows = bridge._UIAutomation.assert_no_child_windows

    def __init__(self, check):
        self.check = check
        self.elements = [Element(50019, bridge.GAME_LABEL, bridge.GAME_TAB_ID),
            Element(50011, bridge.VERSION_LABEL), Element(50000, '进入游戏: ' + bridge.GAME_LABEL + ', 版本：1.60.1.71346')]
        self.invoked, self.selected = [], []
        self.exits = 0
        self.invoke_error = False

    def __enter__(self):
        self.check()
        return self

    def __exit__(self, *_):
        self.exits += 1

    def from_window(self, hwnd):
        self.check()
        return object()

    def find(self, root, kind, *, name=None, automation_id=None):
        self.check()
        return [item for item in self.elements if (kind is None or item.kind() == kind)
            and (name is None or item.name() == name) and (automation_id is None or item.automation_id() == automation_id)]

    def invoke(self, element):
        self.check()
        self.invoked.append(element)
        if self.invoke_error:
            raise bridge.LauncherError('fixture ambiguous invocation')

    def select(self, element):
        self.check()
        self.selected.append(element)

    def _pattern(self, element, number, iid):
        assert number == 10009
        assert iid == '0faef453-9208-43ef-bbb2-3b485177864f'
        if not element.window_pattern:
            return None
        return SimpleNamespace(integer=lambda slot: int(element.modal) if slot == 8 else self.fail())


class WarningWhitelistTests(unittest.TestCase):
    def test_complete_observed_warning_and_variable_hardware(self):
        self.assertTrue(bridge.known_processor_warning(WARNING))
        self.assertTrue(bridge.known_processor_warning(WARNING.replace('i9-13900K', 'i7-14700K').replace('0x12B', '0xFF')))
        self.assertTrue(bridge.known_processor_warning(' \n ' + WARNING.replace(' ', '  ') + '\n'))

    def test_unknown_text_truncation_extra_fields_and_unsafe_hardware_rejected(self):
        variants = [WARNING + '\nPlease sign in', 'Sign in\n' + WARNING, WARNING.replace('0x12F', '0x999'),
            WARNING.replace('https://support.battlenet.com.cn', 'https://example.invalid'),
            WARNING.replace('BIOS Release Date:', 'Password:'), WARNING.rsplit('\n', 1)[0],
            WARNING.replace('EXAMPLE', 'EXAMPLE <link>'), WARNING.replace('EXAMPLE', 'X' * 193),
            WARNING.replace('0x12B', '0x123456789'), WARNING.replace('11/29/2024', '2024-11-29')]
        for text in variants:
            with self.subTest(variant=variants.index(text)):
                self.assertFalse(bridge.known_processor_warning(text))


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.native = Native()
        self.cancelled = False
        self.ui = UI(lambda: self.instance._check_cancelled())
        self.patches = [patch.object(bridge, '_Win32', return_value=self.native),
            patch.object(bridge, '_UIAutomation', return_value=self.ui)]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.instance = bridge.LauncherBridge(GAME_PATH, cancelled=lambda: self.cancelled)

    def warning(self):
        self.native.games = [self.native.game]
        self.native.window_list = [bridge._Window(100, 10, 'World of Warcraft', '#32770', True, True, 0)]
        self.ui.elements = [Element(50033, WARNING, 'ContentLink', 10), Element(50000, '确定', 'CommandButton_1', 10)]

    def test_exact_path_probe_and_multiple_instance_gate(self):
        other = replace(self.native.game, pid=11, path=bridge._path(r'C:\different\_forever_\Wow.exe'))
        self.native.games = [other, self.native.game]
        self.assertEqual(self.instance.probe_game(), [self.native.game])
        self.native.games.append(replace(self.native.game, pid=12))
        with self.assertRaises(bridge.LauncherError):
            self.instance.ensure_started()
        self.assertFalse(self.ui.invoked)

    def test_unreadable_process_is_not_zero(self):
        self.native.process_error = True
        with self.assertRaises(bridge.LauncherError):
            self.instance.ensure_started()
        self.assertFalse(self.ui.invoked)

    def test_play_cannot_repeat_for_another_infinite_install_after_cooldown(self):
        other = replace(self.native.game, path=bridge._path(r'D:\另一份游戏\_forever_\Wow.exe'))
        with patch.object(bridge.time, 'monotonic', return_value=100) as clock:
            self.assertEqual(self.instance.ensure_started().stage, 'launch_requested')
            self.native.games = [other]
            self.assertEqual(self.instance.probe_game(), [])
            for clock.return_value in (101, 340, 600):
                with self.assertRaisesRegex(bridge.LauncherError, '其他目录'):
                    self.instance.ensure_started()
            self.assertEqual(len(self.ui.invoked), 1)
            self.assertFalse(self.native.closed)
            self.native.games = [replace(other, path=bridge._path(r'D:\另一份游戏\_retail_\Wow.exe'))]
            self.assertEqual(self.instance.ensure_started().stage, 'launch_requested')
            self.assertEqual(len(self.ui.invoked), 2)

    def test_other_infinite_install_appearing_during_page_read_blocks_play(self):
        other = replace(self.native.game, path=bridge._path(r'D:\other\_forever_\Wow.exe'))
        original = self.ui.from_window
        def read(hwnd):
            self.native.games = [other]
            return original(hwnd)
        with patch.object(self.ui, 'from_window', side_effect=read):
            with self.assertRaisesRegex(bridge.LauncherError, '其他目录'):
                self.instance.ensure_started()
        self.assertFalse(self.ui.invoked or self.native.closed)

    def test_submit_play_exactly_once_until_observed_running(self):
        self.assertEqual(self.instance.ensure_started().stage, 'launch_requested')
        self.assertEqual(self.instance.ensure_started().stage, 'waiting_game')
        self.assertEqual(len(self.ui.invoked), 1)
        self.native.games = [self.native.game]
        self.native.window_list = [bridge._Window(101, 10, '魔兽世界', 'GxWindowClass', True, True, 0)]
        self.assertEqual(self.instance.ensure_started().stage, 'running')
        self.assertEqual(self.native.active_leases, 0)

    def test_ambiguous_invocation_and_timeout_remain_latched(self):
        self.ui.invoke_error = True
        with self.assertRaises(bridge.LauncherError):
            self.instance.ensure_started()
        self.assertEqual(self.instance.ensure_started().stage, 'waiting_game')
        self.instance._play_submitted_at -= 100
        with self.assertRaises(bridge.LauncherError):
            self.instance.ensure_started()
        self.assertEqual(len(self.ui.invoked), 1)
        self.assertEqual(self.ui.exits, 1)
        self.assertEqual(self.native.active_leases, 0)

    def test_play_retry_requires_cooldown_and_fresh_page_and_process_checks(self):
        with patch.object(bridge.time, 'monotonic', return_value=100) as clock:
            self.ui.invoke_error = True
            with self.assertRaises(bridge.LauncherError):
                self.instance.ensure_started()
            self.ui.invoke_error = False
            clock.return_value = 189
            self.assertEqual(self.instance.ensure_started().stage, 'waiting_game')
            for clock.return_value in (190, 339):
                with self.assertRaises(bridge.LauncherError):
                    self.instance.ensure_started()
            clock.return_value = 340
            self.ui.elements[-1].enabled = False
            with self.assertRaises(bridge.LauncherError):
                self.instance.ensure_started()
            self.ui.elements[-1].enabled = True
            with patch.object(self.instance, 'probe_game', side_effect=[[], [self.native.game]]):
                self.assertEqual(self.instance.ensure_started().stage, 'waiting_game')
            self.assertEqual(len(self.ui.invoked), 1)
            self.assertEqual(self.instance.ensure_started().stage, 'launch_requested')
            self.assertEqual(self.instance.ensure_started().stage, 'waiting_game')
            self.assertEqual(len(self.ui.invoked), 2)

    def test_process_appearing_between_page_read_and_play_prevents_play(self):
        original = self.instance.probe_game
        with patch.object(self.instance, 'probe_game', side_effect=[[], [self.native.game]]):
            self.assertEqual(self.instance.ensure_started().stage, 'waiting_game')
        self.assertFalse(self.ui.invoked)
        self.assertEqual(original(), [])

    def test_wrong_game_or_generic_play_never_invoked_and_tab_selected_once(self):
        self.ui.elements[-1].text = '进入游戏'
        self.assertEqual(self.instance.ensure_started().stage, 'selecting_game')
        self.assertEqual(self.instance.ensure_started().stage, 'launcher_loading')
        self.assertEqual(len(self.ui.selected), 1)
        self.assertFalse(self.ui.invoked)

    def test_exact_menuitem_required_and_duplicate_controls_never_play(self):
        for mutation in ('menu', 'play'):
            with self.subTest(mutation=mutation):
                self.instance._tab_submitted_at = None
                self.ui.elements[1].control_type = 50009 if mutation == 'menu' else 50011
                if mutation == 'play':
                    self.ui.elements.append(self.ui.elements[-1])
                self.instance.ensure_started()
                self.assertFalse(self.ui.invoked)

    def test_hidden_or_disabled_play_is_not_invoked(self):
        for attribute in ('hidden', 'enabled'):
            self.ui.elements[-1].hidden = attribute == 'hidden'
            self.ui.elements[-1].enabled = attribute != 'enabled'
            with self.assertRaises(bridge.LauncherError):
                self.instance.ensure_started()
        self.assertFalse(self.ui.invoked)
        self.assertEqual(self.native.active_leases, 0)

    def test_minimized_launcher_restores_before_reading_page_then_plays_once(self):
        self.native.window_list[0] = replace(self.native.window_list[0], minimized=True)
        self.assertEqual(self.instance.ensure_started().stage, 'launcher_restoring')
        self.assertEqual(self.native.restored, [200])
        self.assertEqual(self.ui.exits, 0)
        self.assertFalse(self.ui.invoked)
        self.assertEqual(self.instance.ensure_started().stage, 'launch_requested')
        self.assertEqual(self.instance.ensure_started().stage, 'waiting_game')
        self.assertEqual(len(self.ui.invoked), 1)
        self.assertEqual(self.native.active_leases, 0)

    def test_only_previously_verified_main_can_restore_while_hidden_and_minimized(self):
        main = self.native.window_list[0]
        self.assertEqual(self.instance.discover_launcher(), self.native.launcher.path)
        self.native.window_list = [replace(main, visible=False, minimized=True)]
        with self.assertRaises(bridge.LauncherError):
            self.instance.discover_launcher()
        self.assertEqual(self.instance.ensure_started().stage, 'launcher_restoring')
        self.assertEqual(self.native.restored, [main.hwnd])
        self.assertEqual(self.ui.exits, 0)
        self.assertEqual(self.instance.ensure_started().stage, 'launch_requested')
        self.assertEqual(len(self.ui.invoked), 1)
        self.assertEqual(self.native.active_leases, 0)

    def test_hidden_restore_rejects_cache_alone_changed_identity_modals_or_unknown_main(self):
        main = self.native.window_list[0]
        hidden = replace(main, visible=False, minimized=True)
        self.native.window_list = [hidden]
        cached = bridge.LauncherBridge(GAME_PATH, LAUNCHER_PATH, verified_launcher=True)
        with self.assertRaises(bridge.LauncherError):
            cached.ensure_started()
        self.native.window_list = [main]
        self.instance.discover_launcher()
        for windows in ([replace(hidden, minimized=False)], [replace(hidden, hwnd=210)],
                        [replace(hidden, class_name='other')], [replace(hidden, enabled=False)],
                        [replace(hidden, owner=201)], [hidden, replace(hidden, hwnd=210)],
                        [hidden, replace(main, hwnd=201, title='Sign in', owner=200)],
                        [hidden, replace(hidden, hwnd=201, title='Sign in', owner=200)],
                        [hidden, replace(hidden, hwnd=201, title='', class_name='#32770')]):
            self.native.window_list = windows
            with self.assertRaises(bridge.LauncherError):
                self.instance.ensure_started()
        self.native.window_list = [hidden]
        self.native.launchers = [replace(self.native.launcher, creation_time=333)]
        with self.assertRaises(bridge.LauncherError):
            self.instance.ensure_started()
        self.assertFalse(self.native.restored or self.ui.invoked or self.native.closed)

    def test_popup_before_hidden_restore_blocks_request_until_removed(self):
        self.instance.discover_launcher()
        hidden = replace(self.native.window_list[0], visible=False, minimized=True)
        popup = replace(hidden, hwnd=201, visible=True, title='Sign in', owner=200)
        self.native.games = [self.native.game]
        with patch.object(self.native, 'windows', side_effect=[[hidden], [hidden, popup]]):
            with self.assertRaises(bridge.LauncherError):
                self.instance.preflight()
        self.assertFalse(self.native.restored)
        self.native.window_list = [hidden]
        self.assertFalse(self.instance.preflight())
        self.assertEqual(self.native.restored, [200])
        self.assertTrue(self.instance.preflight())
        self.assertFalse(self.ui.invoked or self.native.closed)

    def test_restore_pending_is_latched_and_times_out_without_repeated_actions(self):
        self.native.window_list[0] = replace(self.native.window_list[0], minimized=True)
        self.native.restore_stays_minimized = True
        with patch.object(bridge.time, 'monotonic', side_effect=[100, 101, 115]):
            self.assertEqual(self.instance.ensure_started().stage, 'launcher_restoring')
            self.assertEqual(self.instance.ensure_started().stage, 'launcher_restoring')
            with self.assertRaisesRegex(bridge.LauncherError, '仍处于最小化'):
                self.instance.ensure_started()
        self.assertEqual(self.native.restored, [200])
        self.assertFalse(self.ui.invoked)
        self.assertEqual(self.ui.exits, 0)

    def test_restore_rechecks_identity_and_rejects_modals_or_cancellation(self):
        self.native.window_list[0] = replace(self.native.window_list[0], minimized=True)
        self.native.reused = True
        with self.assertRaises(bridge.LauncherError):
            self.instance.ensure_started()
        self.native.reused = False
        self.native.window_list.append(bridge._Window(201, 20, 'Sign in', '#32770', True, True, 200))
        with self.assertRaises(bridge.LauncherError):
            self.instance.ensure_started()
        self.native.window_list.pop()
        self.cancelled = True
        with self.assertRaises(bridge.LauncherCancelled):
            self.instance.ensure_started()
        self.assertFalse(self.native.restored)
        self.assertFalse(self.ui.invoked)

    def test_restore_does_not_touch_launcher_when_game_exists(self):
        self.native.window_list[0] = replace(self.native.window_list[0], minimized=True)
        self.native.games = [self.native.game]
        self.assertEqual(self.instance.ensure_started().stage, 'running')
        self.assertFalse(self.native.restored)

    def test_preflight_running_game_may_restore_and_select_but_never_play_or_close(self):
        self.native.games = [self.native.game]
        self.native.window_list[0] = replace(self.native.window_list[0], minimized=True)
        play = self.ui.elements.pop()
        self.assertFalse(self.instance.preflight())
        self.assertEqual(self.native.restored, [200])
        self.assertFalse(self.instance.preflight())
        self.assertFalse(self.instance.preflight())
        self.assertEqual(self.ui.selected, [self.ui.elements[0]])
        self.ui.elements.append(play)
        self.assertTrue(self.instance.preflight())
        play.enabled = False
        for name in (play.name(), '正在运行', '游戏运行中', play.name().replace('进入游戏', '正在运行')):
            with self.subTest(name=name):
                play.text = name
                self.assertTrue(self.instance.preflight())
        self.native.games.clear()
        self.assertEqual(self.instance.ensure_started().stage, 'selecting_game')
        self.assertFalse(self.ui.invoked)
        self.assertFalse(self.native.closed)
        self.assertEqual(self.native.active_leases, 0)

    def test_preflight_disabled_button_needs_matching_game_and_valid_visible_controls(self):
        play = self.ui.elements[-1]
        play.enabled = False
        with self.assertRaises(bridge.LauncherError):
            self.instance.preflight()
        self.native.games = [self.native.game]
        for play.hidden, play.process_id in ((True, 20), (False, 99)):
            with self.assertRaises(bridge.LauncherError):
                self.instance.preflight()
        play.process_id = 20
        with patch.object(self.instance, 'probe_game', side_effect=[[self.native.game], []]):
            with self.assertRaises(bridge.LauncherError):
                self.instance.preflight()
        self.ui.elements.append(Element(50032, 'Sign in', aria_role='dialog'))
        with self.assertRaises(bridge.LauncherError):
            self.instance.preflight()
        self.assertFalse(self.ui.invoked)
        self.assertFalse(self.native.closed)

    def test_preflight_missing_launcher_starts_only_known_path_with_same_game(self):
        self.native.games = [self.native.game]
        self.native.launchers = []
        with patch.object(bridge.Path, 'is_file', return_value=True), patch.object(bridge.subprocess, 'Popen') as spawn:
            with self.assertRaises(bridge.LauncherError):
                self.instance.preflight()
            instance = bridge.LauncherBridge(GAME_PATH, LAUNCHER_PATH, verified_launcher=True)
            self.assertEqual(instance.start_known_launcher().stage, 'running')
            with patch.object(instance, 'probe_game', side_effect=[[self.native.game], []]):
                with self.assertRaises(bridge.LauncherError):
                    instance.preflight()
            spawn.assert_not_called()
            self.assertFalse(instance.preflight())
            self.assertFalse(instance.preflight())
            self.assertEqual(spawn.call_count, 1)
            self.assertEqual(spawn.call_args.args[0], [self.native.launcher.path])
            self.native.launchers = [self.native.launcher]
            self.assertTrue(instance.preflight())
        self.assertFalse(self.ui.invoked)
        self.assertFalse(self.native.closed)

    def test_launcher_window_rechecked_before_preflight_and_play(self):
        main = self.native.window_list[0]
        popup = replace(main, hwnd=201, title='Sign in', owner=main.hwnd)
        for action in (self.instance.preflight, self.instance.ensure_started):
            with patch.object(self.native, 'windows', side_effect=[[main], [main, popup]]):
                with self.assertRaises(bridge.LauncherError):
                    action()
        self.assertFalse(self.ui.invoked)
        self.assertFalse(self.native.closed)
        self.assertEqual(self.native.active_leases, 0)

    def test_restore_and_selection_recover_only_after_cooldown(self):
        self.native.window_list[0] = replace(self.native.window_list[0], minimized=True)
        self.native.restore_stays_minimized = True
        with patch.object(bridge.time, 'monotonic', return_value=100) as clock:
            self.assertFalse(self.instance.preflight())
            clock.return_value = 129
            with self.assertRaises(bridge.LauncherError):
                self.instance.preflight()
            self.assertEqual(self.native.restored, [200])
            self.native.restore_stays_minimized = False
            clock.return_value = 130
            self.assertFalse(self.instance.preflight())
            self.assertEqual(self.native.restored, [200, 200])
            play = self.ui.elements.pop()
            self.assertFalse(self.instance.preflight())
            clock.return_value = 159
            with self.assertRaises(bridge.LauncherError):
                self.instance.preflight()
            self.assertEqual(len(self.ui.selected), 1)
            clock.return_value = 160
            self.assertFalse(self.instance.preflight())
            self.assertEqual(len(self.ui.selected), 2)
            self.ui.elements.append(play)
            self.assertTrue(self.instance.preflight())
        self.assertFalse(self.ui.invoked)

    def test_launcher_modal_or_second_main_in_another_installation_is_rejected(self):
        self.native.window_list.append(bridge._Window(201, 20, 'Sign in', '#32770', True, True, 200))
        with self.assertRaises(bridge.LauncherError):
            self.instance.ensure_started()
        self.native.window_list.pop()
        self.native.launchers.append(replace(self.native.launcher, pid=21, path=bridge._path(r'C:\other\Battle.net.exe')))
        main = self.native.window_list[0]
        for second in (replace(main, hwnd=201, pid=21), replace(main, hwnd=201, pid=21, enabled=False),
                       replace(main, hwnd=201, pid=21, title='Sign in')):
            self.native.window_list = [main, second]
            for action in (self.instance.preflight, self.instance.ensure_started):
                with self.assertRaises(bridge.LauncherError):
                    action()
        self.assertFalse(self.instance.launcher_exe)
        self.assertFalse(self.ui.invoked)

    def test_unique_main_wins_over_background_images_across_installations(self):
        self.native.launchers = [
            replace(self.native.launcher, pid=21, path=bridge._path(r'C:\other\Battle.net.exe')),
            replace(self.native.launcher, pid=22, path=bridge._path(r'C:\fixture\Battle.net\temp_0123-abcd.exe')),
            self.native.launcher,
            replace(self.native.launcher, pid=23, path=bridge._path(r'C:\old\temp_123.exe'))]
        self.native.window_list.append(replace(self.native.window_list[0], hwnd=201, pid=21, visible=False))
        self.assertTrue(self.instance.preflight())
        self.assertEqual(self.instance.launcher_exe, self.native.launcher.path)
        self.assertFalse(self.ui.invoked)
        self.assertEqual(self.instance.ensure_started().stage, 'launch_requested')
        self.assertEqual(len(self.ui.invoked), 1)

    def test_passive_discovery_remembers_only_the_verified_main_without_ui_actions(self):
        self.native.games = [self.native.game]
        self.native.window_list[0] = replace(self.native.window_list[0], minimized=True)
        self.native.launchers.insert(0, replace(self.native.launcher, pid=21, path=bridge._path(r'C:\other\Battle.net.exe')))
        self.assertEqual(self.instance.discover_launcher(), self.native.launcher.path)
        self.assertEqual(self.instance.launcher_exe, self.native.launcher.path)
        self.assertFalse(self.native.restored or self.native.closed or self.ui.selected or self.ui.invoked)
        self.assertEqual(self.ui.exits, 0)
        self.native.games = []
        self.native.launchers = []
        with patch.object(bridge.Path, 'is_file', return_value=True), patch.object(bridge.subprocess, 'Popen') as spawn:
            self.assertEqual(self.instance.discover_launcher(), '')
            self.assertEqual(self.instance.ensure_started().stage, 'launcher_start_requested')
            self.assertEqual(spawn.call_args.args[0], [self.native.launcher.path])

    def test_passive_discovery_does_not_trust_a_reused_pid_or_background_only_image(self):
        self.native.reused = True
        with self.assertRaises(bridge.LauncherError):
            self.instance.discover_launcher()
        self.native.reused = False
        self.native.window_list.clear()
        with self.assertRaises(bridge.LauncherError):
            self.instance.discover_launcher()
        self.assertFalse(self.instance.launcher_exe)
        self.assertFalse(self.native.restored or self.native.closed or self.ui.selected or self.ui.invoked)

    def test_background_image_without_observed_main_never_authorizes_spawn(self):
        self.native.window_list.clear()
        self.native.games = [self.native.game]
        self.assertEqual(self.instance.ensure_started().stage, 'running')
        self.native.games.clear()
        self.assertEqual(self.instance.start_known_launcher().stage, 'launcher_loading')
        self.assertFalse(self.instance.launcher_exe)
        self.native.launchers.clear()
        with patch.object(bridge.subprocess, 'Popen') as spawn:
            self.assertEqual(self.instance.ensure_started().stage, 'launcher_missing')
            spawn.assert_not_called()

    def test_verified_main_updates_moved_cache_but_background_or_temp_cannot(self):
        old = bridge._path(r'C:\old\Battle.net.exe')
        instance = bridge.LauncherBridge(GAME_PATH, old, verified_launcher=True)
        self.native.launchers = [replace(self.native.launcher, path=bridge._path(r'C:\fixture\Battle.net\temp_1.exe'))]
        self.assertEqual(instance.discover_launcher(), '')
        self.assertTrue(instance.preflight())
        self.assertEqual(instance.launcher_exe, old)
        self.native.launchers = [self.native.launcher]
        self.native.window_list[0] = replace(self.native.window_list[0], visible=False)
        with self.assertRaises(bridge.LauncherError):
            instance.start_known_launcher()
        self.assertEqual(instance.launcher_exe, old)
        self.native.window_list[0] = replace(self.native.window_list[0], visible=True)
        self.assertEqual(instance.discover_launcher(), self.native.launcher.path)
        self.assertEqual(instance.launcher_exe, self.native.launcher.path)

    def test_renamed_main_never_learns_a_different_installation(self):
        self.native.launchers = [
            replace(self.native.launcher, path=bridge._path(r'C:\fixture\Battle.net\temp_0123.exe')),
            replace(self.native.launcher, pid=21, path=bridge._path(r'C:\other\Battle.net.exe'))]
        self.assertTrue(self.instance.preflight())
        self.assertFalse(self.instance.launcher_exe)
        self.native.launchers.append(replace(self.native.launcher, pid=22))
        self.assertEqual(self.instance.discover_launcher(), '')
        self.assertFalse(self.instance.launcher_exe)
        self.native.launchers.pop()
        instance = bridge.LauncherBridge(GAME_PATH, LAUNCHER_PATH, verified_launcher=True)
        self.assertEqual(instance.ensure_started().stage, 'launch_requested')
        self.assertEqual(instance.launcher_exe, self.native.launcher.path)

    def test_no_main_and_ambiguous_installations_cannot_authorize_start(self):
        self.native.window_list.clear()
        self.native.launchers.append(replace(self.native.launcher, pid=21, path=bridge._path(r'C:\other\Battle.net.exe')))
        with patch.object(bridge.subprocess, 'Popen') as spawn:
            for action in (self.instance.preflight, self.instance.ensure_started, self.instance.start_known_launcher):
                with self.assertRaises(bridge.LauncherError):
                    action()
            self.native.launchers.clear()
            self.assertEqual(self.instance.start_known_launcher().stage, 'launcher_missing')
            spawn.assert_not_called()
        self.assertFalse(self.instance.launcher_exe)
        self.assertFalse(self.ui.invoked)

    def test_pinned_path_unknown_image_and_invalid_identity_block_launch(self):
        for item in (replace(self.native.launcher, path=bridge._path(r'C:\other\Battle.net.exe')),
                     replace(self.native.launcher, path=bridge._path(r'C:\other\temp_123.exe')),
                     replace(self.native.launcher, path=bridge._path(r'C:\fixture\Battle.net\other.exe')),
                     replace(self.native.launcher, path='temp_123.exe'),
                     replace(self.native.launcher, creation_time=0), replace(self.native.launcher, pid=True)):
            self.native.launchers = [item]
            instance = bridge.LauncherBridge(GAME_PATH, LAUNCHER_PATH)
            with self.assertRaises(bridge.LauncherError):
                instance.preflight()
        self.native.launchers = [self.native.launcher, replace(self.native.launcher, creation_time=333)]
        with self.assertRaises(bridge.LauncherError):
            self.instance.ensure_started()
        self.assertFalse(self.instance.launcher_exe)
        self.assertFalse(self.ui.invoked)

    def test_missing_launcher_never_starts_a_process(self):
        self.native.launchers = []
        with patch.object(bridge.subprocess, 'Popen') as spawn:
            self.assertEqual(self.instance.ensure_started().stage, 'launcher_missing')
        spawn.assert_not_called()
        self.assertFalse(self.ui.invoked)

    def test_cef_application_wrapper_same_pid_empty_name_and_nonmodal_is_allowed(self):
        for window_pattern in (False, True):
            with self.subTest(window_pattern=window_pattern):
                self.instance._play_submitted_at = None
                self.ui.elements = self.ui.elements[:3]
                self.ui.elements.append(Element(50032, aria_role='application', window_pattern=window_pattern))
                self.assertEqual(self.instance.ensure_started().stage, 'launch_requested')
        self.assertEqual(len(self.ui.invoked), 2)

    def test_true_dialog_or_ambiguous_cef_wrapper_is_rejected(self):
        variants = [Element(50032, 'Sign in', aria_role='application'),
            Element(50032, pid=99, aria_role='application'), Element(50032, aria_role='dialog'),
            Element(50032), Element(50032, aria_role='Application'),
            Element(50032, aria_role='application', aria_properties='modal=true'),
            Element(50032, aria_role='application', aria_properties='label=foo;modal=TRUE;other=bar'),
            Element(50032, aria_role='application', modal=True, window_pattern=True)]
        for index, unknown in enumerate(variants):
            with self.subTest(variant=index):
                self.ui.elements = self.ui.elements[:3] + [unknown]
                with self.assertRaises(bridge.LauncherError):
                    self.instance.ensure_started()
                self.assertFalse(self.ui.invoked)
                self.assertEqual(self.native.active_leases, 0)

    def test_cef_modal_read_failure_is_not_treated_as_nonmodal(self):
        self.ui.elements.append(Element(50032, aria_role='application'))
        with patch.object(self.ui, '_pattern', side_effect=bridge.LauncherError('provider unavailable')):
            with self.assertRaises(bridge.LauncherError):
                self.instance.ensure_started()
        self.assertFalse(self.ui.invoked)

    def cache_launcher(self):
        self.native.games = [self.native.game]
        self.native.window_list.append(bridge._Window(101, 10, '魔兽世界', 'GxWindowClass', True, True, 0))
        self.assertEqual(self.instance.ensure_started().stage, 'running')
        self.native.games = []
        self.native.launchers = []
        self.native.window_list = []

    def test_only_observed_launcher_can_auto_start_and_submission_is_latched(self):
        self.cache_launcher()
        with patch.object(bridge.Path, 'is_file', return_value=True), patch.object(bridge.subprocess, 'Popen') as spawn:
            self.assertEqual(self.instance.ensure_started().stage, 'launcher_start_requested')
            self.assertEqual(self.instance.ensure_started().stage, 'launcher_loading')
            spawn.assert_called_once_with([self.native.launcher.path], shell=False, close_fds=True,
                stdin=bridge.subprocess.DEVNULL, stdout=bridge.subprocess.DEVNULL,
                stderr=bridge.subprocess.DEVNULL, creationflags=bridge.subprocess.CREATE_NO_WINDOW)
            self.instance._launcher_submitted_at -= 100
            with self.assertRaises(bridge.LauncherError):
                self.instance.ensure_started()
            self.assertEqual(spawn.call_count, 1)

    def test_supplied_but_unobserved_launcher_path_never_spawns(self):
        self.native.launchers = []
        instance = bridge.LauncherBridge(GAME_PATH, LAUNCHER_PATH)
        with patch.object(bridge.subprocess, 'Popen') as spawn:
            self.assertEqual(instance.start_known_launcher().stage, 'launcher_missing')
        spawn.assert_not_called()

    def test_timed_out_launcher_can_retry_once_after_rechecking_file_and_process(self):
        self.cache_launcher()
        with patch.object(bridge.time, 'monotonic', return_value=100) as clock, \
                patch.object(bridge.Path, 'is_file', return_value=True) as is_file, \
                patch.object(bridge.subprocess, 'Popen') as spawn:
            self.assertEqual(self.instance.ensure_started().stage, 'launcher_start_requested')
            clock.return_value = 339
            with self.assertRaises(bridge.LauncherError):
                self.instance.ensure_started()
            clock.return_value = 340
            is_file.return_value = False
            with self.assertRaises(bridge.LauncherError):
                self.instance.ensure_started()
            is_file.return_value = True
            with patch.object(self.instance, 'probe_game', side_effect=[[], [self.native.game]]):
                self.assertEqual(self.instance.ensure_started().stage, 'running')
            self.assertEqual(spawn.call_count, 1)
            self.assertEqual(self.instance.ensure_started().stage, 'launcher_start_requested')
            self.assertEqual(self.instance.ensure_started().stage, 'launcher_loading')
            self.assertEqual(spawn.call_count, 2)

    def test_renamed_running_launcher_is_never_cached_or_spawned(self):
        temporary = replace(self.native.launcher, path=bridge._path(r'C:\fixture\Battle.net\temp_123.exe'))
        with self.assertRaises(bridge.LauncherError):
            bridge.LauncherBridge(GAME_PATH, temporary.path)
        self.native.launchers = [temporary]
        self.assertEqual(self.instance.start_known_launcher().stage, 'launcher_loading')
        self.assertEqual(self.instance.launcher_exe, '')
        self.native.launchers = []
        with patch.object(bridge.subprocess, 'Popen') as spawn:
            self.assertEqual(self.instance.start_known_launcher().stage, 'launcher_missing')
            spawn.assert_not_called()
        self.native.launchers = [self.native.launcher]
        self.instance.start_known_launcher()
        self.assertEqual(self.instance.launcher_exe, self.native.launcher.path)

    def test_verified_store_path_can_spawn_but_missing_file_cannot(self):
        self.native.launchers = []
        instance = bridge.LauncherBridge(GAME_PATH, LAUNCHER_PATH, verified_launcher=True)
        with patch.object(bridge.Path, 'is_file', return_value=False), patch.object(bridge.subprocess, 'Popen') as spawn:
            with self.assertRaises(bridge.LauncherError):
                instance.start_known_launcher()
            spawn.assert_not_called()
        with patch.object(bridge.Path, 'is_file', return_value=True), patch.object(bridge.subprocess, 'Popen') as spawn:
            self.assertEqual(instance.start_known_launcher().stage, 'launcher_start_requested')
            spawn.assert_called_once()

    def test_launcher_spawn_cancel_zero_game_recheck_and_read_failure_gate(self):
        self.cache_launcher()
        with patch.object(bridge.Path, 'is_file', return_value=True), patch.object(bridge.subprocess, 'Popen') as spawn:
            with patch.object(self.instance, 'probe_game', side_effect=[[], [self.native.game]]):
                self.assertEqual(self.instance.start_known_launcher().stage, 'running')
            self.cancelled = True
            with self.assertRaises(bridge.LauncherCancelled):
                self.instance.start_known_launcher()
            self.cancelled = False
            self.native.process_error = True
            with self.assertRaises(bridge.LauncherError):
                self.instance.start_known_launcher()
        spawn.assert_not_called()

    def test_spawn_failure_remains_latched_and_observed_process_resets_latch(self):
        self.cache_launcher()
        with patch.object(bridge.Path, 'is_file', return_value=True), patch.object(bridge.subprocess, 'Popen', side_effect=OSError('fixture')) as spawn:
            with self.assertRaises(bridge.LauncherError):
                self.instance.start_known_launcher()
            self.assertEqual(self.instance.start_known_launcher().stage, 'launcher_loading')
            self.assertEqual(spawn.call_count, 1)
            self.native.launchers = [self.native.launcher]
            self.assertEqual(self.instance.start_known_launcher().stage, 'launcher_loading')
            self.assertIsNone(self.instance._launcher_submitted_at)
            self.native.launchers = []
            with self.assertRaises(bridge.LauncherError):
                self.instance.start_known_launcher()
            self.assertEqual(spawn.call_count, 2)

    def test_known_warning_only_is_confirmed_for_existing_game(self):
        self.warning()
        self.assertEqual(self.instance.ensure_started().stage, 'warning_confirmed')
        self.assertEqual(self.ui.invoked, [self.ui.elements[-1]])
        self.assertEqual(self.native.active_leases, 0)

    def test_game_owned_windows_notice_invokes_only_the_single_ok_button(self):
        game = self.native.game
        self.native.games = [game]
        main = bridge._Window(101, game.pid, '魔兽世界', 'GxWindowClass', True, False, 0)
        notice = bridge._Window(102, game.pid, '魔兽世界', '#32770', True, True, main.hwnd)
        self.native.window_list = [main, notice]
        ok = Element(50000, '确定', '2', game.pid)
        self.ui.elements = [Element(50020, '游戏提示', pid=game.pid), ok, Element(50000, '关闭', 'Close', game.pid)]
        self.assertEqual(self.instance.probe_game_windows(game), 'dialog')
        self.assertEqual(self.instance.confirm_game_notice(game).stage, 'warning_confirmed')
        self.assertEqual(self.ui.invoked, [ok])
        self.assertFalse(self.native.closed)
        self.native.window_list = [replace(main, enabled=True), replace(notice, pid=99)]
        self.assertEqual(self.instance.probe_game_windows(game), 'single')
        self.assertEqual(self.instance.ensure_started().stage, 'running')
        self.assertEqual(self.ui.invoked, [ok])

    def test_notice_with_choices_foreign_owner_or_changed_identity_is_not_confirmed(self):
        self.warning()
        dialog = self.native.window_list[0]
        for mutation in ('extra', 'edit', 'foreign', 'wrong', 'owner', 'disabled', 'changed'):
            with self.subTest(mutation=mutation):
                self.native.window_list = [dialog]
                ok = Element(50000, '确定', '1', 10)
                self.ui.elements = [Element(50020, '游戏提示', pid=10), ok]
                if mutation == 'extra':
                    self.ui.elements.append(Element(50000, '取消', '2', 10))
                elif mutation == 'edit':
                    self.ui.elements.append(Element(50004, pid=10))
                elif mutation == 'foreign':
                    ok.process_id = 42
                elif mutation == 'wrong':
                    ok.text = '同意'
                elif mutation == 'owner':
                    self.native.window_list = [replace(dialog, owner=77)]
                elif mutation == 'disabled':
                    ok.enabled = False
                elif mutation == 'changed':
                    self.native.reused = True
                with self.assertRaises(bridge.LauncherError):
                    self.instance.confirm_game_notice(self.native.game)
                self.assertFalse(self.ui.invoked or self.native.closed)
                self.assertEqual(self.native.active_leases, 0)

    def test_observed_warning_icon_and_help_link_allowed_without_invoking_them(self):
        self.warning()
        confirm = self.ui.elements[-1]
        self.ui.elements.extend([Element(50006, 'MainInstructionIcon', 'MainIcon', 10),
            Element(50005, 'https://support.battlenet.com.cn/help/article/377301', pid=10)])
        self.assertEqual(self.instance.ensure_started().stage, 'warning_confirmed')
        self.assertEqual(self.ui.invoked, [confirm])
        self.assertEqual(self.native.active_leases, 0)

    def test_other_images_links_or_paragraphs_do_not_match_help_whitelist(self):
        variants = [Element(50006, 'MainInstructionIcon', 'WrongIcon', 10),
            Element(50006, 'OtherIcon', 'MainIcon', 10),
            Element(50006, 'MainInstructionIcon', 'MainIcon', 99),
            Element(50005, 'https://support.battlenet.com.cn/help/article/377301?login=required', pid=10),
            Element(50005, 'https://example.invalid/help/article/377301', pid=10),
            Element(50020, 'https://support.battlenet.com.cn/help/article/377301', pid=10),
            Element(50020, 'Permission required', pid=10)]
        for index, unknown in enumerate(variants):
            with self.subTest(variant=index):
                self.warning()
                self.ui.elements.append(unknown)
                with self.assertRaises(bridge.LauncherError):
                    self.instance.ensure_started()
                self.assertFalse(self.ui.invoked)
                self.assertEqual(self.native.active_leases, 0)

    def test_unknown_dialog_content_or_extra_control_is_rejected(self):
        for mutation in ('title', 'content', 'extra', 'button', 'pid'):
            with self.subTest(mutation=mutation):
                self.warning()
                if mutation == 'title':
                    self.native.window_list[0] = replace(self.native.window_list[0], title='Sign in')
                elif mutation == 'content':
                    self.ui.elements[0].text += '\nPermission required'
                elif mutation == 'extra':
                    self.ui.elements.append(Element(50020, 'Permission required', pid=10))
                elif mutation == 'button':
                    self.ui.elements[-1].id = 'DifferentButton'
                else:
                    self.ui.elements[-1].process_id = 99
                with self.assertRaises(bridge.LauncherError):
                    self.instance.ensure_started()
                self.assertFalse(self.ui.invoked)
                self.assertEqual(self.native.active_leases, 0)

    def test_cancel_before_probe_and_during_page_read_prevents_actions(self):
        self.cancelled = True
        with self.assertRaises(bridge.LauncherCancelled):
            self.instance.ensure_started()
        self.cancelled = False
        original = self.ui.find

        def find(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[1] == 50000:
                self.cancelled = True
            return result

        with patch.object(self.ui, 'find', side_effect=find):
            with self.assertRaises(bridge.LauncherCancelled):
                self.instance.ensure_started()
        self.assertFalse(self.ui.invoked)
        self.assertEqual(self.ui.exits, 1)
        self.assertEqual(self.native.active_leases, 0)

    def test_normal_close_targets_verified_identity_only(self):
        self.native.games = [self.native.game]
        self.native.window_list = [bridge._Window(101, 10, '魔兽世界', 'GxWindowClass', True, True, 0)]
        self.assertEqual(self.instance.request_close(self.native.game).stage, 'close_requested')
        self.assertEqual(self.native.closed, [101])

    def test_group_preflight_and_close_only_the_selected_remaining_member(self):
        first = self.native.game
        second = replace(first, pid=11, creation_time=112)
        other = replace(first, pid=12, path=bridge._path(r'C:\other\_forever_\Wow.exe'))
        known = [first, second]
        self.native.games = [second, other, first]
        main = bridge._Window(101, 10, '魔兽世界', 'GxWindowClass', True, True, 0)
        self.native.window_list.extend([main, replace(main, hwnd=102, pid=11), replace(main, hwnd=103, pid=12)])
        self.ui.elements[-1].enabled = False
        with self.assertRaises(bridge.LauncherError):
            self.instance.preflight()
        self.assertTrue(self.instance.preflight_group(known))
        self.assertEqual(self.instance.request_group_close(first, known).stage, 'close_requested')
        self.assertEqual(self.native.closed, [101])
        self.native.games.remove(first)
        self.assertTrue(self.instance.preflight_group(known))
        self.assertEqual(self.instance.request_group_close(second, known).identities, (second,))
        self.assertEqual(self.native.closed, [101, 102])
        self.assertFalse(self.ui.invoked)
        self.assertEqual(self.native.active_leases, 0)

    def test_group_preflight_only_opens_known_launcher_with_same_live_group(self):
        first = self.native.game
        second = replace(first, pid=11, creation_time=112)
        self.native.games = [second, first]
        self.native.launchers = []
        instance = bridge.LauncherBridge(GAME_PATH, LAUNCHER_PATH, verified_launcher=True)
        with patch.object(bridge.Path, 'is_file', return_value=True), patch.object(bridge.subprocess, 'Popen') as spawn:
            with patch.object(instance, 'probe_game', side_effect=[self.native.games, [first]]):
                with self.assertRaises(bridge.LauncherError):
                    instance.preflight_group([first, second])
            spawn.assert_not_called()
            self.assertFalse(instance.preflight_group([first, second]))
            self.assertFalse(instance.preflight_group([first, second]))
            self.assertEqual(spawn.call_count, 1)
            self.assertEqual(spawn.call_args.args[0], [self.native.launcher.path])
        self.assertFalse(self.ui.invoked or self.native.closed)

    def test_group_rejects_foreign_member_pid_reuse_or_new_process(self):
        first = self.native.game
        second = replace(first, pid=11, creation_time=112)
        self.native.games = [first, second]
        self.native.window_list = [bridge._Window(101, 10, '魔兽世界', 'GxWindowClass', True, True, 0)]
        other = replace(first, pid=12, path=bridge._path(r'C:\other\_forever_\Wow.exe'))
        for known in ([], [first], [first, replace(second, creation_time=113)],
                      [first, second, other], [first, second, first]):
            with self.assertRaises(bridge.LauncherError):
                self.instance.preflight_group(known)
            with self.assertRaises(bridge.LauncherError):
                self.instance.request_group_close(first, known)
        with patch.object(self.instance, 'probe_game', side_effect=[self.native.games, [first, replace(second, pid=15)]]):
            with self.assertRaises(bridge.LauncherError):
                self.instance.request_group_close(first, self.native.games)
        self.assertFalse(self.ui.invoked or self.native.closed)
        self.assertEqual(self.native.active_leases, 0)

    def test_group_rechecks_each_main_of_one_process_and_ignores_hidden_ime(self):
        self.native.games = [self.native.game]
        main = bridge._Window(101, 10, '魔兽世界', 'GxWindowClass', True, True, 0)
        self.native.window_list = [main, replace(main, hwnd=103, title='', class_name='IME', visible=False)]
        self.assertEqual(self.instance.probe_game_windows(self.native.game), 'single')
        self.native.window_list.append(replace(main, hwnd=102, class_name='waApplication Window'))
        self.assertEqual(self.instance.probe_game_windows(self.native.game), 'multiple')
        self.instance.request_group_close(self.native.game, self.native.games)
        self.assertEqual(self.native.closed, [101, 102])
        self.assertEqual(self.native.active_leases, 0)

    def test_group_unknown_popup_before_or_during_close_blocks_further_messages(self):
        self.native.games = [self.native.game]
        main = bridge._Window(101, 10, '魔兽世界', 'GxWindowClass', True, True, 0)
        popup = replace(main, hwnd=103, title='Unknown', class_name='#32770')
        self.native.window_list = [main, replace(main, hwnd=102), popup]
        with self.assertRaises(bridge.LauncherError):
            self.instance.request_group_close(self.native.game, self.native.games)
        self.assertFalse(self.native.closed)
        self.native.window_list.pop()
        original = self.native.post_close

        def popup_after_first(hwnd):
            original(hwnd)
            self.native.window_list.append(popup)

        with patch.object(self.native, 'post_close', side_effect=popup_after_first):
            with self.assertRaises(bridge.LauncherError):
                self.instance.request_group_close(self.native.game, self.native.games)
        self.assertEqual(self.native.closed, [101])
        self.assertEqual(self.native.active_leases, 0)

    def test_group_closes_only_whitelisted_startup_warning_without_confirmation(self):
        self.warning()
        self.native.games.append(replace(self.native.game, pid=11, creation_time=112))
        self.ui.elements[0].text += '\nUnknown message'
        with self.assertRaises(bridge.LauncherError):
            self.instance.request_group_close(self.native.game, self.native.games)
        self.assertFalse(self.native.closed)
        self.ui.elements[0].text = WARNING
        self.instance.request_group_close(self.native.game, self.native.games)
        self.assertEqual(self.native.closed, [100])
        self.assertFalse(self.ui.invoked)
        self.assertEqual(self.native.active_leases, 0)

    def test_observed_wa_application_window_with_hidden_ime_is_main_for_running_and_close(self):
        self.native.games = [self.native.game]
        main = bridge._Window(101, 10, '魔兽世界', 'waApplication Window', True, True, 0)
        self.native.window_list = [main,
            bridge._Window(102, 10, '', 'MSCTFIME UI', False, True, 101),
            bridge._Window(103, 10, '', 'IME', False, True, 101)]
        self.assertEqual(self.instance.ensure_started().stage, 'running')
        self.assertEqual(self.instance.request_close(self.native.game).stage, 'close_requested')
        self.assertEqual(self.native.closed, [101])
        self.assertFalse(self.ui.invoked)

    def test_game_window_class_still_requires_exact_title_and_no_visible_popup(self):
        self.native.games = [self.native.game]
        main = bridge._Window(101, 10, '魔兽世界', 'waApplication Window', True, True, 0)
        for windows in ([replace(main, title='Unknown window')],
                [replace(main, owner=999)], [main, replace(main, hwnd=102, title='Unknown popup', class_name='#32770')]):
            with self.subTest(visible_windows=len(windows)):
                self.native.window_list = windows
                with self.assertRaises(bridge.LauncherError):
                    self.instance.request_close(self.native.game)
                with self.assertRaises(bridge.LauncherError):
                    self.instance.ensure_started()
        self.assertFalse(self.native.closed)
        self.assertFalse(self.ui.invoked)

    def test_reused_pid_multiple_windows_and_unknown_popup_never_close(self):
        self.native.games = [self.native.game]
        main = bridge._Window(101, 10, '魔兽世界', 'GxWindowClass', True, True, 0)
        self.native.window_list = [main]
        self.native.reused = True
        with self.assertRaises(bridge.LauncherError):
            self.instance.request_close(self.native.game)
        self.native.reused = False
        for windows in ([main, replace(main, hwnd=102)], [main, replace(main, hwnd=103, class_name='#32770')], [replace(main, visible=False)]):
            self.native.window_list = windows
            with self.assertRaises(bridge.LauncherError):
                self.instance.request_close(self.native.game)
        self.assertFalse(self.native.closed)
        self.assertEqual(self.native.active_leases, 0)


class ResourceTests(unittest.TestCase):
    def native(self):
        native = object.__new__(bridge._Win32)
        native.check = Mock()
        native.kernel = Mock()
        return native

    def test_process_snapshot_and_handle_close_on_read_failure(self):
        native = self.native()
        native.kernel.CreateToolhelp32Snapshot.return_value = 1
        native.kernel.OpenProcess.return_value = 2

        def first(snapshot, pointer):
            entry = ctypes.cast(pointer, ctypes.POINTER(bridge._ProcessEntry)).contents
            entry.th32ProcessID, entry.szExeFile = 10, 'Wow.exe'
            return True

        native.kernel.Process32FirstW.side_effect = first
        with patch.object(native, '_identity', side_effect=bridge.LauncherError('fixture')):
            with self.assertRaises(bridge.LauncherError):
                native.processes('wow.exe')
        self.assertEqual(native.kernel.CloseHandle.call_args_list, [call(2), call(1)])

    def test_restore_uses_native_async_restore_and_releases_lease(self):
        native = self.native()
        native.user = Mock()
        native.kernel.OpenProcess.return_value = 2
        identity = bridge.ProcessIdentity(20, 222, LAUNCHER_PATH)
        window = bridge._Window(200, 20, '战网', 'fixture', True, True, 0, True)
        with patch.object(native, '_identity', return_value=identity), patch.object(native, 'verify_window') as verify:
            native.restore_window(window, identity)
        verify.assert_called_once_with(window, identity, for_restore=True)
        native.user.ShowWindowAsync.assert_called_once_with(200, 9)
        native.kernel.CloseHandle.assert_called_once_with(2)

    def test_native_hidden_main_requires_explicit_restore_and_live_minimized_flag(self):
        native = self.native()
        native.user = Mock()
        native.kernel.OpenProcess.return_value = 2
        identity = bridge.ProcessIdentity(20, 222, LAUNCHER_PATH)
        window = bridge._Window(200, 20, '战网', 'fixture', False, True, 0, True)

        def get_pid(hwnd, pointer):
            ctypes.cast(pointer, ctypes.POINTER(bridge.wintypes.DWORD)).contents.value = identity.pid
            return 1

        def read_text(text):
            def read(hwnd, buffer, length):
                buffer.value = text
                return len(text)
            return read

        native.user.GetWindowThreadProcessId.side_effect = get_pid
        native.user.GetWindowTextW.side_effect = read_text(window.title)
        native.user.GetClassNameW.side_effect = read_text(window.class_name)
        native.user.GetWindow.return_value = 0
        native.user.IsWindowVisible.return_value = False
        native.user.IsIconic.return_value = True
        with patch.object(native, '_identity', return_value=identity):
            with self.assertRaises(bridge.LauncherError):
                native.verify_window(window, identity)
            native.user.IsIconic.return_value = False
            with self.assertRaises(bridge.LauncherError):
                native.restore_window(window, identity)
            native.user.IsIconic.return_value = True
            native.user.IsWindowVisible.return_value = True
            with self.assertRaises(bridge.LauncherError):
                native.restore_window(window, identity)
            native.user.ShowWindowAsync.assert_not_called()
            native.user.IsWindowVisible.return_value = False
            native.restore_window(window, identity)
        native.user.ShowWindowAsync.assert_called_once_with(200, 9)
        self.assertEqual(native.kernel.OpenProcess.call_count, native.kernel.CloseHandle.call_count)

    def test_restore_rechecks_minimized_flag_and_handles_cancel_failure_or_reuse(self):
        identity = bridge.ProcessIdentity(20, 222, LAUNCHER_PATH)
        window = bridge._Window(200, 20, '战网', 'fixture', True, True, 0, True)
        for condition in ('already_restored', 'cancelled', 'failed', 'reused'):
            with self.subTest(condition=condition):
                native = self.native()
                native.user = Mock()
                native.kernel.OpenProcess.return_value = 2
                native.user.IsIconic.return_value = condition != 'already_restored'
                native.user.ShowWindowAsync.return_value = condition != 'failed'
                def verify(*_, **kwargs):
                    if condition == 'cancelled':
                        native.check.side_effect = bridge.LauncherCancelled('cancelled')
                with patch.object(native, '_identity', return_value=replace(identity, creation_time=223) if condition == 'reused' else identity), patch.object(native, 'verify_window', side_effect=verify):
                    if condition == 'already_restored':
                        native.restore_window(window, identity)
                    else:
                        with self.assertRaises(bridge.LauncherError):
                            native.restore_window(window, identity)
                self.assertEqual(native.user.ShowWindowAsync.call_count, int(condition == 'failed'))
                native.kernel.CloseHandle.assert_called_once_with(2)

    def test_lease_releases_handle_on_reuse_or_body_failure(self):
        native = self.native()
        native.kernel.OpenProcess.return_value = 2
        identity = bridge.ProcessIdentity(10, 111, GAME_PATH)
        with patch.object(native, '_identity', return_value=replace(identity, creation_time=112)):
            with self.assertRaises(bridge.LauncherError):
                with native.lease(identity):
                    self.fail('reused pid must not reach mutation')
        with patch.object(native, '_identity', return_value=identity):
            with self.assertRaisesRegex(RuntimeError, 'fixture'):
                with native.lease(identity):
                    raise RuntimeError('fixture')
        self.assertEqual(native.kernel.CloseHandle.call_args_list, [call(2), call(2)])

    def test_com_initialization_failure_releases_interface_and_uninitializes(self):
        ole, oleaut = Mock(), Mock()
        ole.CoInitializeEx.return_value = 0

        def create(clsid, outer, context, iid, pointer):
            ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p)).contents.value = 123
            return 0

        ole.CoCreateInstance.side_effect = create
        com = Mock()
        com.call.side_effect = bridge.LauncherError('fixture configuration failure')
        with patch.object(ctypes, 'WinDLL', side_effect=[ole, oleaut]), patch.object(bridge, '_Com', return_value=com):
            with self.assertRaises(bridge.LauncherError):
                with bridge._UIAutomation(lambda: None):
                    self.fail('initialization must fail')
        com.close.assert_called_once_with()
        ole.CoUninitialize.assert_called_once_with()

    def test_com_variant_layout_and_timeout_slots_follow_sdk(self):
        self.assertEqual(ctypes.sizeof(bridge._Variant), 24 if ctypes.sizeof(ctypes.c_void_p) == 8 else 16)
        ole, oleaut = Mock(), Mock()
        ole.CoInitializeEx.return_value = 0

        def create(clsid, outer, context, iid, pointer):
            ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p)).contents.value = 123
            expected_class = bridge._GUID.parse('e22ad333-b25f-460c-83d0-0581107395c9')
            expected_interface = bridge._GUID.parse('34723aff-0c9d-49d0-9896-7ab52df8cd8a')
            self.assertEqual(ctypes.string_at(clsid, 16), ctypes.string_at(ctypes.byref(expected_class), 16))
            self.assertEqual(ctypes.string_at(iid, 16), ctypes.string_at(ctypes.byref(expected_interface), 16))
            return 0

        ole.CoCreateInstance.side_effect = create
        com = Mock()
        with patch.object(ctypes, 'WinDLL', side_effect=[ole, oleaut]), patch.object(bridge, '_Com', return_value=com):
            with bridge._UIAutomation(lambda: None):
                pass
        self.assertEqual([entry.args[0] for entry in com.call.call_args_list], [59, 61, 63])
        com.close.assert_called_once_with()
        ole.CoUninitialize.assert_called_once_with()

    def test_bstr_freed_even_when_text_limit_rejected(self):
        storage = ctypes.create_unicode_buffer('fixture')
        owner = SimpleNamespace(oleaut=Mock())
        owner.oleaut.SysStringLen.return_value = 4097
        com = bridge._Com(owner, 123)

        def read(index, types, args):
            ctypes.cast(args[0], ctypes.POINTER(ctypes.c_void_p)).contents.value = ctypes.addressof(storage)

        with patch.object(com, 'call', side_effect=read):
            with self.assertRaises(bridge.LauncherError):
                com.name()
        owner.oleaut.SysFreeString.assert_called_once()

    def test_invoke_failure_never_attempts_legacy_second_action(self):
        ui = bridge._UIAutomation(lambda: None)
        pattern = Mock()
        pattern.call.side_effect = bridge.LauncherError('ambiguous result')
        with patch.object(ui, '_pattern', return_value=pattern) as lookup:
            with self.assertRaises(bridge.LauncherError):
                ui.invoke(object())
        self.assertEqual(lookup.call_count, 1)

    def test_optional_pattern_distinguishes_unavailable_from_unsupported(self):
        owner = bridge._UIAutomation(lambda: None)
        com = bridge._Com(owner, 123)
        for result, unsupported in ((-2147467262, True), (-2147220988, True), (-2147220991, False), (-2146233083, False)):
            with self.subTest(hresult=result), patch.object(com, 'call', return_value=result):
                if unsupported:
                    self.assertIsNone(com.out(14, optional=True))
                else:
                    with self.assertRaises(bridge.LauncherError):
                        com.out(14, optional=True)

    def test_failed_com_output_releases_even_non_null_returned_pointer(self):
        owner = bridge._UIAutomation(lambda: None)
        com = bridge._Com(owner, 123)

        def failed(index, types, args, *, optional):
            ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_void_p)).contents.value = 456
            raise bridge.LauncherError('fixture provider failure')

        with patch.object(com, 'call', side_effect=failed), patch.object(bridge._Com, 'close') as close:
            with self.assertRaises(bridge.LauncherError):
                com.out(14)
        close.assert_called_once_with()

    def test_cancelled_com_exit_still_releases_all_interfaces(self):
        ui = bridge._UIAutomation(lambda: (_ for _ in ()).throw(bridge.LauncherCancelled('fixture')))
        ui.ole = Mock()
        ui.initialized = True
        first, second = Mock(), Mock()
        ui.objects = [first, second]
        ui.__exit__(None, None, None)
        first.close.assert_called_once_with()
        second.close.assert_called_once_with()
        ui.ole.CoUninitialize.assert_called_once_with()
        self.assertFalse(ui.initialized)


if __name__ == '__main__':
    unittest.main()
