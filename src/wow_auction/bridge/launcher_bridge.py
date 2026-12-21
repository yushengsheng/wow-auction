"""Bounded, targeted Battle.net UI Automation; no coordinates or global input."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
import subprocess
import time
import uuid
import warnings

from wow_auction.bridge.winbridge import BridgeError, canonical_game_path


class LauncherError(RuntimeError):
    pass


class LauncherCancelled(LauncherError):
    pass


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    creation_time: int
    path: str


@dataclass(frozen=True)
class LauncherStep:
    stage: str
    message: str
    identities: tuple[ProcessIdentity, ...] = ()


@dataclass(frozen=True)
class _Window:
    hwnd: int
    pid: int
    title: str
    class_name: str
    visible: bool
    enabled: bool
    owner: int
    minimized: bool = False


GAME_LABEL = '《魔兽世界》：“无限”'
GAME_TAB_ID = 'game-nav-btn-WoWF'
GAME_WINDOW_CLASSES = frozenset(('GxWindowClass', 'waApplication Window'))
GAME_WINDOW_TITLES = frozenset(('魔兽世界', 'World of Warcraft'))
VERSION_LABEL = '游戏版本 ' + GAME_LABEL
_GAME_VERSION = re.escape(': ' + GAME_LABEL + ', 版本：') + r'[0-9]{1,4}(?:\.[0-9]{1,8}){1,3}'
PLAY_NAME = re.compile('进入游戏' + _GAME_VERSION)
_RUNNING_NAME = re.compile(r'(?:正在运行|游戏运行中)(?:' + _GAME_VERSION + r')?')
_TEMP_IMAGE = re.compile(r'temp_[a-z0-9][a-z0-9_.-]*\.exe', re.IGNORECASE | re.ASCII)
_LAUNCH_RETRY_SECONDS = 240
_WINDOW_RETRY_SECONDS = 30
WARNING_BODY = (
    'World of Warcraft has detected your computer is using an Intel 13th or 14th generation processor '
    'that does not have the proper updates installed to address potential processor instability issues. '
    "It is highly recommended to update the BIOS on your motherboard to the latest version with Intel's "
    'microcode 0x12F or later. See https://support.battlenet.com.cn/help/article/377301 for more information '
    'about updating your motherboard BIOS.'
)
_HARDWARE_FIELD = r'[A-Za-z0-9()@ .+_\-]'
_WARNING = re.compile(
    re.escape(WARNING_BODY) + r' CPU Name: ' + _HARDWARE_FIELD + r'{1,128}?'
    + r' Motherboard Name: ' + _HARDWARE_FIELD + r'{1,192}?'
    + r' BIOS Release Date: [0-9]{1,2}/[0-9]{1,2}/[0-9]{4}'
    + r' Microcode Version: 0x[0-9A-Fa-f]{1,8}'
)


def known_processor_warning(text: str) -> bool:
    """Match the complete observed warning, including only its four variable fields."""
    return len(text) <= 2048 and _WARNING.fullmatch(' '.join(text.split())) is not None


def _path(value: str) -> str:
    return os.path.normcase(os.path.realpath(value))


def _launcher_path(value):
    """Only the stable Battle.net executable can be reused across sessions."""
    if not value:
        return ''
    try:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute() or candidate.name.casefold() != 'battle.net.exe':
            return ''
        resolved = _path(str(candidate))
    except (OSError, RuntimeError, ValueError):
        return ''
    return resolved if Path(resolved).name.casefold() == 'battle.net.exe' else ''


def _is_game_window(window):
    return window.class_name in GAME_WINDOW_CLASSES and window.title in GAME_WINDOW_TITLES and not window.owner


def _valid_process(identity):
    return (isinstance(identity, ProcessIdentity) and isinstance(identity.path, str) and bool(identity.path)
            and type(identity.pid) is int and 1 <= identity.pid <= 0xffffffff
            and type(identity.creation_time) is int and 1 <= identity.creation_time <= 0xffffffffffffffff)


def _pending(submitted_at, timeout, message, *, retry_after=_LAUNCH_RETRY_SECONDS):
    """Keep ambiguous requests latched until another full, rate-limited check."""
    if submitted_at is None:
        return False
    elapsed = time.monotonic() - submitted_at
    if elapsed >= retry_after:
        return False
    if elapsed >= timeout:
        raise LauncherError(message)
    return True


class LauncherBridge:
    """Call from the guardian's single worker; each launch step performs at most one UI action.

    A submitted Play is latched until a verified game appears or a new attempt
    passes the cooldown and all of the original process, window and page checks.
    """

    def __init__(self, game_exe, launcher_exe='', cancelled=lambda: False, *, verified_launcher=False):
        try:
            self.game_exe = canonical_game_path(game_exe)
        except (BridgeError, OSError, ValueError):
            raise LauncherError('必须指定无限版本 _forever_\\Wow.exe 的完整路径') from None
        self.launcher_exe = _launcher_path(launcher_exe)
        if launcher_exe and not self.launcher_exe and not verified_launcher:
            raise LauncherError('战网路径必须指向 Battle.net.exe 的完整路径')
        self.cancelled = cancelled
        self._native = _Win32(self._check_cancelled)
        self._play_submitted_at = None
        # Only the guardian's validated store may authorize a previous observation.
        self._known_launcher_exe = self.launcher_exe if verified_launcher else ''
        self._pinned_launcher = '' if verified_launcher else self.launcher_exe
        self._launcher_submitted_at = None
        self._tab_submitted_at = None
        self._tab_window = None
        self._launcher_restore = None
        self._launcher_main = None

    def _check_cancelled(self):
        if self.cancelled():
            raise LauncherCancelled('游戏守护操作已取消')

    def probe_game(self, *, for_launch=False) -> list[ProcessIdentity]:
        self._check_cancelled()
        # Every same-name process must be readable before an empty result is safe.
        processes = self._native.processes('wow.exe')
        matches = [item for item in processes if item.path == self.game_exe]
        # Battle.net's Play button identifies a product, not its install directory.
        # A different Infinite install is never ours to close or launch again.
        if for_launch and not matches and any(Path(item.path).match('_forever_/Wow.exe') for item in processes):
            raise LauncherError('检测到其他目录的无限客户端正在运行，等待核对游戏路径，未重复启动')
        return matches

    def _check_identity(self, identity):
        self._check_cancelled()
        if not _valid_process(identity) or identity.path != self.game_exe:
            raise LauncherError('游戏进程身份与指定客户端不符')

    def _checked_games(self, identities):
        games = tuple(identities)
        for identity in games:
            self._check_identity(identity)
        if len({item.pid for item in games}) != len(games):
            raise LauncherError('游戏进程身份重复，未执行操作')
        return tuple(sorted(games, key=lambda item: item.pid))

    def _unique_game(self, *, for_launch=False):
        identities = self._checked_games(self.probe_game(for_launch=for_launch))
        if len(identities) > 1:
            raise LauncherError('同一客户端存在多个游戏进程，未执行启动或关闭')
        return identities

    def _active_group(self, known):
        current = self._checked_games(self.probe_game())
        if not current or not set(current).issubset(known):
            raise LauncherError('同路径游戏进程已退出或身份已变化，未继续关闭')
        return current

    def _recheck_games(self, games):
        if not games:
            return self._unique_game(for_launch=True)
        if self._checked_games(self.probe_game()) != games:
            raise LauncherError('预检期间游戏进程已变化，等待重新核验')
        return games

    def _observe_launcher(self, launchers, *, require_window=False, for_restore=False):
        if not launchers:
            raise LauncherError('战网进程已退出，等待重新核验')
        if not all(_valid_process(item) for item in launchers) or len({item.pid for item in launchers}) != len(launchers):
            raise LauncherError('战网进程身份不完整或重复，未确认启动入口')
        # Toolhelp still reports Battle.net.exe for processes renamed by the
        # updater. A live temp image may own the UI but is never a launch path.
        images = set()
        for path in {item.path for item in launchers}:
            image = Path(path)
            try:
                canonical = image.is_absolute() and _path(path) == path
            except (OSError, RuntimeError, ValueError):
                canonical = False
            if not canonical:
                raise LauncherError('战网进程路径无法核验')
            if image.name.casefold() != 'battle.net.exe' and not _TEMP_IMAGE.fullmatch(image.name):
                raise LauncherError('战网进程映像名称不符，未确认启动入口')
            images.add(image)

        windows = self._native.windows(launchers)
        mains = [w for w in windows if w.visible and not w.owner and w.title == '战网']
        if not mains and for_restore and self._launcher_main:
            # A cached executable alone cannot identify a hidden tray window.
            previous, main = self._launcher_main
            hidden = [w for w in windows if not w.owner and w.title == '战网']
            if previous in launchers and hidden == [replace(main, visible=False, minimized=True)]:
                mains = hidden
        if len(mains) > 1 or (require_window and not mains) or (mains and not mains[0].enabled):
            raise LauncherError('未找到唯一可操作的已登录战网主窗口')
        window = mains[0] if mains else None
        if any(w.visible and w != window and (w.owner or w.title or w.class_name in ('#32770', 'TaskDialog'))
                for w in windows):
            raise LauncherError('战网存在其他弹窗，未执行自动确认或启动')
        if window:
            launcher = next((item for item in launchers if item.pid == window.pid), None)
            if launcher is None or window.class_name in ('#32770', 'TaskDialog'):
                raise LauncherError('战网窗口身份无法确认')
            if not window.visible and any(w.class_name in ('#32770', 'TaskDialog')
                    or w.owner == window.hwnd and w.title for w in windows):
                raise LauncherError('战网存在其他弹窗，未恢复隐藏主窗口')
            self._native.verify_window(window, launcher, for_restore=for_restore)
            directory = Path(launcher.path).parent
        else:
            # Background images can delay startup, but cannot authorize it.
            directories = {image.parent for image in images}
            if len(directories) != 1:
                raise LauncherError('缺少唯一战网主窗口，无法从多个安装目录确认入口')
            directory = directories.pop()
            launcher = None
        # A verified main may replace a cache from a previous installation. A
        # caller-supplied path is an explicit constraint, independent of the cache.
        if (self.launcher_exe and directory != Path(self.launcher_exe).parent
                and (self._pinned_launcher or not window)):
            raise LauncherError('运行中的战网路径与已选启动器不符')
        if window and window.visible:
            self._launcher_main = launcher, window
            if Path(launcher.path).name.casefold() == 'battle.net.exe':
                self.launcher_exe = self._known_launcher_exe = launcher.path
        self._launcher_submitted_at = None
        return launcher, window

    def discover_launcher(self) -> str:
        """Learn a reusable path only from a verified main, without restoring or selecting."""
        self._check_cancelled()
        launchers = self._native.processes('battle.net.exe')
        if not launchers:
            return ''
        launcher, _ = self._observe_launcher(launchers, require_window=True)
        return launcher.path if launcher.path == self._known_launcher_exe else ''

    def start_known_launcher(self) -> LauncherStep:
        """Start only a launcher path previously verified from a live process."""
        self._check_cancelled()
        games = self._unique_game(for_launch=True)
        if games:
            return LauncherStep('running', '游戏进程已存在，未重复启动战网', games)
        launchers = self._native.processes('battle.net.exe')
        if launchers:
            self._observe_launcher(launchers)
            return LauncherStep('launcher_loading', '战网进程已存在，等待主窗口加载')
        return self._open_launcher(games)

    def _open_launcher(self, games):
        """Only preflight may start a verified launcher while the same game is open."""
        if not self._known_launcher_exe:
            return LauncherStep('launcher_missing', '未找到已核验战网，请先打开战网并登录无限版本页面')
        if _pending(self._launcher_submitted_at, 90, '战网启动请求超时，等待重新核验进程'):
            return LauncherStep('launcher_loading', '已提交战网启动请求，等待进程出现')
        executable = Path(self._known_launcher_exe)
        if not executable.is_file() or _path(str(executable)) != self._known_launcher_exe:
            raise LauncherError('已核验战网文件不可用，未猜测其他安装路径')
        current = self._recheck_games(games)
        if current and not games:
            return LauncherStep('running', '游戏进程已出现，未重复启动战网', current)
        launchers = self._native.processes('battle.net.exe')
        if launchers:
            self._observe_launcher(launchers)
            return LauncherStep('launcher_loading', '战网进程已出现，未重复启动')
        self._check_cancelled()
        self._launcher_submitted_at = time.monotonic()
        try:
            # Windows Popen releases its process handle when this local object is
            # dropped; the detached GUI continues without an owned background task.
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', ResourceWarning)
                process = subprocess.Popen([str(executable)], shell=False, close_fds=True,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW)
                del process
        except OSError:
            raise LauncherError('战网启动请求未能完成，等待重新核验进程') from None
        return LauncherStep('launcher_start_requested', '已打开已核验战网，等待现有登录状态和无限页面恢复')

    def ensure_started(self) -> LauncherStep:
        self._check_cancelled()
        identities = self._unique_game(for_launch=True)
        if identities:
            if not self._known_launcher_exe:
                try:
                    launchers = self._native.processes('battle.net.exe')
                    if launchers:
                        self._observe_launcher(launchers)
                except LauncherCancelled:
                    raise
                except LauncherError:
                    # Optional discovery cannot authorize a later spawn on error.
                    pass
            self._play_submitted_at = None
            self._tab_submitted_at = None
            self._tab_window = None
            self._launcher_restore = None
            return self.confirm_game_notice(identities[0])
        if _pending(self._play_submitted_at, 90, '战网启动请求尚未发现游戏进程，等待重新核验'):
            return LauncherStep('waiting_game', '已提交启动请求，等待游戏进程出现')
        launchers = self._native.processes('battle.net.exe')
        if not launchers:
            return self._open_launcher(identities)
        return self._launcher_page(launchers, identities, preflight=False)

    def preflight(self) -> bool:
        """Check the exact launch page before shutdown. Never invoke Play or close a game."""
        return self._preflight(self._unique_game(for_launch=True))

    def preflight_group(self, identities) -> bool:
        """Verify the launcher for the still-running members of an identified group."""
        return self._preflight(self._active_group(self._checked_games(identities)))

    def _preflight(self, games):
        launchers = self._native.processes('battle.net.exe')
        if not launchers:
            step = self._open_launcher(games)
            if step.stage == 'launcher_missing':
                raise LauncherError(step.message)
            return False
        return self._launcher_page(launchers, games, preflight=True).stage == 'launcher_ready'

    def _launcher_page(self, launchers, games, *, preflight):
        launcher, window = self._observe_launcher(launchers, require_window=True, for_restore=True)
        target = launcher, window.hwnd
        if window.minimized:
            last = self._launcher_restore
            if not last or last[:2] != target or not _pending(
                    last[2], 15, '已请求恢复战网窗口但仍处于最小化，等待重新核验', retry_after=_WINDOW_RETRY_SECONDS):
                if self._recheck_games(games) != games:
                    raise LauncherError('游戏进程已出现，未恢复战网窗口')
                current = self._native.processes('battle.net.exe')
                if self._observe_launcher(current, require_window=True, for_restore=True) != (launcher, window):
                    raise LauncherError('战网主窗口已变化，未提交恢复请求')
                self._launcher_restore = (*target, time.monotonic())
                self._native.restore_window(window, launcher)
            return LauncherStep('launcher_restoring', '正在恢复最小化的战网主窗口，等待无限页面控件就绪')
        self._launcher_restore = None
        with self._native.lease(launcher), _UIAutomation(self._check_cancelled) as ui:
            self._native.verify_window(window, launcher)
            root = ui.from_window(window.hwnd)
            ui.assert_no_child_windows(root, launcher.pid)
            tabs = ui.find(root, 50019, automation_id=GAME_TAB_ID)
            tabs = [element for element in tabs if element.name() == GAME_LABEL]
            tab = ui.unique(tabs, '未找到唯一无限版本游戏标签')
            ui.assert_actionable(tab, launcher.pid, 50019, GAME_LABEL, GAME_TAB_ID)
            menus = ui.find(root, 50011, name=VERSION_LABEL)
            plays = []
            for element in ui.find(root, 50000):
                name = element.name()
                if PLAY_NAME.fullmatch(name) or (games and _RUNNING_NAME.fullmatch(name)):
                    plays.append((element, name))
            self._check_cancelled()
            current_launchers = self._native.processes('battle.net.exe')
            if self._observe_launcher(current_launchers, require_window=True) != (launcher, window):
                raise LauncherError('战网主窗口已变化，等待重新核验')
            ui.assert_no_child_windows(root, launcher.pid)
            ui.assert_actionable(tab, launcher.pid, 50019, GAME_LABEL, GAME_TAB_ID)
            if len(menus) != 1 or len(plays) != 1:
                if self._tab_window == target and _pending(
                        self._tab_submitted_at, 15, '无限版本页面未完成加载，未点击进入游戏', retry_after=_WINDOW_RETRY_SECONDS):
                    return LauncherStep('launcher_loading', '等待战网无限版本页面加载')
                self._check_cancelled()
                self._tab_window, self._tab_submitted_at = target, time.monotonic()
                ui.select(tab)
                return LauncherStep('selecting_game', '已选择战网无限版本标签，等待页面确认')
            play, play_name = plays[0]
            ui.assert_actionable(menus[0], launcher.pid, 50011, VERSION_LABEL)
            ui.assert_actionable(play, launcher.pid, 50000, play_name, allow_disabled=bool(games))
            self._tab_window = self._tab_submitted_at = None
            # Re-read the complete process set after all page checks, before Play.
            current = self._recheck_games(games)
            self._check_cancelled()
            if preflight:
                if current != games:
                    raise LauncherError('预检期间游戏进程已变化，等待重新核验')
                if games:
                    self._play_submitted_at = None
                return LauncherStep('launcher_ready', '已核验战网无限版本页面')
            if current:
                return LauncherStep('waiting_game', '游戏进程已出现，未重复提交启动')
            self._play_submitted_at = time.monotonic()
            ui.invoke(play)
        return LauncherStep('launch_requested', '已从战网无限版本页面提交一次进入游戏')

    def confirm_game_notice(self, identity):
        self._check_identity(identity)
        with self._native.lease(identity):
            if self._unique_game() != (identity,):
                raise LauncherError('游戏进程身份已变化，未确认提示')
            windows = [w for w in self._native.windows((identity,)) if w.visible]
            dialogs = [w for w in windows if not _is_game_window(w)]
            if not dialogs:
                return LauncherStep('running', '游戏进程已存在，等待角色恢复', (identity,))
            if len(dialogs) != 1 or len(windows) > 2:
                raise LauncherError('游戏存在未知或多个弹窗，未自动确认')
            dialog = dialogs[0]
            if dialog.owner and not any(w.hwnd == dialog.owner and _is_game_window(w) for w in windows):
                raise LauncherError('无法确认提示框所属游戏窗口，未自动确认')
            with self._verified_warning(dialog, identity, allow_notice=True) as (ui, button):
                if (self._unique_game() != (identity,) or
                        set(w for w in self._native.windows((identity,)) if w.visible) != set(windows)):
                    raise LauncherError('游戏提示窗口发生变化，未自动确认')
                self._check_cancelled()
                ui.invoke(button)
            return LauncherStep('warning_confirmed', '已确认游戏的系统提示，继续进入游戏', (identity,))

    @staticmethod
    def _notice_button(ui, root, pid):
        # Windows can expose a single OK button as either 1 or 2. Its
        # caption and the absence of other choices are both required.
        buttons = []
        text = False
        for item in ui.find(root, None):
            if item.offscreen():
                continue
            if item.pid() != pid:
                raise LauncherError('系统提示包含其他进程的控件，未自动确认')
            kind = item.kind()
            if kind == 50000:
                if item.automation_id() != 'Close':
                    buttons.append(item)
            elif kind == 50020:
                text = text or bool(item.name().strip())
            elif kind not in (50006, 50033, 50037):  # Image, pane, title bar
                raise LauncherError('系统提示含有其他操作选项，未自动确认')
        button = ui.unique(buttons, '未确认系统提示只有一个确定按钮')
        name, control = button.name(), button.automation_id()
        if not text or name not in ('确定', '确定(&O)', 'OK') or control not in ('1', '2', 'CommandButton_1'):
            raise LauncherError('系统提示未确认是单一确定按钮，未自动操作')
        ui.assert_actionable(button, pid, 50000, name, control)
        return button

    @contextmanager
    def _verified_warning(self, dialog, identity, *, allow_notice=False):
        valid_title = dialog.title in GAME_WINDOW_TITLES if allow_notice else dialog.title == 'World of Warcraft'
        if (not valid_title
                or dialog.class_name not in ('#32770', 'TaskDialog')
                or not dialog.enabled or dialog.pid != identity.pid):
            raise LauncherError('游戏存在未知弹窗，未自动确认')
        with _UIAutomation(self._check_cancelled) as ui:
            self._native.verify_window(dialog, identity)
            root = ui.from_window(dialog.hwnd)
            contents = ui.find(root, 50033, automation_id='ContentLink')
            if allow_notice and not contents:
                self._notice_button(ui, root, identity.pid)
                self._native.verify_window(dialog, identity)
                button = self._notice_button(ui, root, identity.pid)
                self._check_cancelled()
                yield ui, button
                return
            content = ui.unique(contents, '启动提示正文尚未唯一确认')
            buttons = ui.find(root, 50000)
            button = ui.unique(buttons, '启动提示按钮未唯一确认')
            ui.assert_actionable(content, identity.pid, 50033, automation_id='ContentLink')
            if not known_processor_warning(content.name()):
                raise LauncherError('启动提示不在全文白名单中，未自动确认')
            ui.assert_actionable(button, identity.pid, 50000, '确定', 'CommandButton_1')
            # Reject appended visible paragraphs, controls or security prompts.
            for element in ui.find(root, None):
                if element.offscreen():
                    continue
                if element.pid() != identity.pid:
                    raise LauncherError('启动提示含其他进程内容，未自动确认')
                kind, name = element.kind(), element.name()
                known_icon = kind == 50006 and name == 'MainInstructionIcon' and element.automation_id() == 'MainIcon'
                known_help = kind == 50005 and name == 'https://support.battlenet.com.cn/help/article/377301'
                if not name or name == 'World of Warcraft' or known_icon or known_help or (kind == 50033 and element.automation_id() == 'ContentLink') or (kind == 50000 and name == '确定' and element.automation_id() == 'CommandButton_1'):
                    continue
                raise LauncherError('启动提示含未知内容，未自动确认')
            self._native.verify_window(dialog, identity)
            if not known_processor_warning(content.name()):
                raise LauncherError('启动提示内容已变化，未自动确认')
            ui.assert_actionable(button, identity.pid, 50000, '确定', 'CommandButton_1')
            self._check_cancelled()
            yield ui, button

    def request_close(self, identity: ProcessIdentity) -> LauncherStep:
        self._check_identity(identity)
        with self._native.lease(identity):
            identities = self._unique_game()
            if identities != (identity,):
                raise LauncherError('游戏进程身份已变化，未发送关闭请求')
            windows = [w for w in self._native.windows((identity,)) if w.visible]
            mains = [w for w in windows if _is_game_window(w)]
            if len(mains) != 1 or len(windows) != 1:
                raise LauncherError('未找到唯一无弹窗的游戏主窗口，未发送关闭请求')
            window = mains[0]
            self._native.verify_window(window, identity)
            self._check_cancelled()
            self._native.post_close(window.hwnd)
        return LauncherStep('close_requested', '已向指定游戏主窗口发送正常关闭请求', (identity,))

    def probe_game_windows(self, identity: ProcessIdentity) -> str:
        """Distinguish top-level Windows dialogs from additional game mains."""
        self._check_identity(identity)
        with self._native.lease(identity):
            if self._unique_game() != (identity,):
                raise LauncherError('游戏进程身份已变化，无法确认多窗口')
            visible = [w for w in self._native.windows((identity,)) if w.visible]
            mains = [w for w in visible if _is_game_window(w)]
            if len(mains) < 2:
                return 'dialog' if len(visible) != len(mains) else 'single'
            if len(visible) != len(mains):
                raise LauncherError('游戏存在未知弹窗，未确认多窗口')
            for window in mains:
                self._native.verify_window(window, identity)
            return 'multiple'

    def request_group_close(self, identity: ProcessIdentity, identities) -> LauncherStep:
        """Close one group member, never a new process that appeared during recovery."""
        self._check_identity(identity)
        known = self._checked_games(identities)
        if identity not in self._active_group(known):
            raise LauncherError('目标不在已核验的游戏进程中，未发送关闭请求')
        with self._native.lease(identity):
            visible = [w for w in self._native.windows((identity,)) if w.visible]
            if len(visible) == 1 and not _is_game_window(visible[0]):
                # Dismiss a verified startup warning by closing the window, never by
                # pressing its affirmative button or accepting a different prompt.
                with self._verified_warning(visible[0], identity):
                    self._post_group_close(identity, known, visible, visible[0])
            else:
                if not visible or not all(_is_game_window(w) for w in visible):
                    raise LauncherError('未找到无弹窗的游戏主窗口，未发送关闭请求')
                for window in visible:
                    self._native.verify_window(window, identity)
                for window in visible:
                    self._post_group_close(identity, known, visible, window)
        return LauncherStep('close_requested', '已向指定游戏进程的窗口发送正常关闭请求', (identity,))

    def _post_group_close(self, identity, known, expected, window):
        if identity not in self._active_group(known):
            raise LauncherError('游戏进程已变化，未继续关闭')
        current = [w for w in self._native.windows((identity,)) if w.visible]
        if window not in current or not set(current).issubset(expected):
            raise LauncherError('游戏窗口或弹窗已变化，未继续关闭')
        self._native.verify_window(window, identity)
        self._check_cancelled()
        self._native.post_close(window.hwnd)

    def _health_windows(self, identity, group):
        self._check_identity(identity)
        games = self._unique_game() if group is None else self._active_group(self._checked_games(group))
        if identity not in games:
            raise LauncherError('游戏进程身份已变化，未执行健康守护操作')
        windows = [window for window in self._native.windows((identity,)) if window.visible]
        if not windows or (group is None and len(windows) != 1) or not all(map(_is_game_window, windows)):
            raise LauncherError('无法确认无弹窗的游戏主窗口，未判定无响应')
        for window in windows:
            self._native.verify_window(window, identity)
        return tuple(sorted(windows, key=lambda window: window.hwnd))

    def _still_hung(self, identity, group):
        windows = self._health_windows(identity, group)
        hung = all(self._native.window_unresponsive(window, identity) is True for window in windows)
        self._check_cancelled()
        if self._health_windows(identity, group) != windows:
            raise LauncherError('健康检查期间游戏窗口已变化，本次检查无效')
        return windows[0] if hung else None

    def probe_unresponsive(self, identity: ProcessIdentity, *, group=None) -> bool:
        """Probe only native window health; failures never become hang evidence."""
        self._check_identity(identity)
        with self._native.lease(identity):
            return self._still_hung(identity, group) is not None

    def force_close_hung(self, identity: ProcessIdentity, *, group=None) -> LauncherStep:
        """After caller-side checkpointing, close only this still-hung identity.

        The leased handle includes PROCESS_TERMINATE and remains open through
        the final native hang check and termination. A reused PID can never
        redirect the operation to its replacement process.
        """
        self._check_identity(identity)
        with self._native.lease(identity, terminate=True) as handle:
            window = self._still_hung(identity, group)
            if window is None:
                raise LauncherError('游戏已恢复响应，未执行强制关闭')
            self._check_cancelled()
            self._native.terminate_hung(handle, window, identity)
        return LauncherStep('force_close_requested', '已对持续无响应的指定游戏进程提交关闭，等待进程退出', (identity,))


class _ProcessEntry(ctypes.Structure):
    _fields_ = [('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD), ('th32ProcessID', wintypes.DWORD),
        ('th32DefaultHeapID', ctypes.c_size_t), ('th32ModuleID', wintypes.DWORD), ('cntThreads', wintypes.DWORD),
        ('th32ParentProcessID', wintypes.DWORD), ('pcPriClassBase', wintypes.LONG), ('dwFlags', wintypes.DWORD),
        ('szExeFile', wintypes.WCHAR * 260)]


class _Win32:
    def __init__(self, check):
        if os.name != 'nt':
            raise LauncherError('战网桌面启动仅支持 Windows')
        self.check = check
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.user = ctypes.WinDLL('user32', use_last_error=True)
        self.callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        signatures = (
            (self.kernel.CreateToolhelp32Snapshot, [wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
            (self.kernel.Process32FirstW, [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)], wintypes.BOOL),
            (self.kernel.Process32NextW, [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)], wintypes.BOOL),
            (self.kernel.OpenProcess, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            (self.kernel.QueryFullProcessImageNameW, [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            (self.kernel.GetProcessTimes, [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4, wintypes.BOOL),
            (self.kernel.WaitForSingleObject, [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
            (self.kernel.TerminateProcess, [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            (self.kernel.CloseHandle, [wintypes.HANDLE], wintypes.BOOL),
            (self.user.EnumWindows, [self.callback_type, wintypes.LPARAM], wintypes.BOOL),
            (self.user.GetWindowThreadProcessId, [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
            (self.user.GetWindowTextW, [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            (self.user.GetClassNameW, [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            (self.user.IsWindowVisible, [wintypes.HWND], wintypes.BOOL),
            (self.user.IsWindowEnabled, [wintypes.HWND], wintypes.BOOL),
            (self.user.IsIconic, [wintypes.HWND], wintypes.BOOL),
            (self.user.ShowWindowAsync, [wintypes.HWND, ctypes.c_int], wintypes.BOOL),
            (self.user.IsWindow, [wintypes.HWND], wintypes.BOOL),
            (self.user.IsHungAppWindow, [wintypes.HWND], wintypes.BOOL),
            (self.user.GetWindow, [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            (self.user.PostMessageW, [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM], wintypes.BOOL),
        )
        for function, args, result in signatures:
            function.argtypes, function.restype = args, result

    def _identity(self, handle, pid):
        self.check()
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        times = [wintypes.FILETIME() for _ in range(4)]
        if not self.kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            raise LauncherError('无法核验进程完整路径，未将读取失败视为未运行')
        if not self.kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
            raise LauncherError('无法核验进程创建时间')
        if self.kernel.WaitForSingleObject(handle, 0) != 258:
            raise LauncherError('核验期间进程已退出或状态不可读，请稍后重试')
        created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        if not buffer.value or not created:
            raise LauncherError('进程身份字段不完整')
        return ProcessIdentity(pid, created, _path(buffer.value))

    @contextmanager
    def lease(self, identity, *, terminate=False):
        self.check()
        handle = self.kernel.OpenProcess(0x1000 | 0x100000 | (0x0001 if terminate else 0), False, identity.pid)
        if not handle:
            raise LauncherError('无法核验目标进程，未发送操作')
        try:
            if self._identity(handle, identity.pid) != identity:
                raise LauncherError('目标进程已复用或身份已变化，未发送操作')
            yield handle
        finally:
            self.kernel.CloseHandle(handle)

    def processes(self, name):
        self.check()
        snapshot = self.kernel.CreateToolhelp32Snapshot(2, 0)
        if not snapshot or snapshot == ctypes.c_void_p(-1).value:
            raise LauncherError('无法读取进程快照，未判断为游戏未运行')
        found, scanned = [], 0
        try:
            entry = _ProcessEntry(dwSize=ctypes.sizeof(_ProcessEntry))
            ok = self.kernel.Process32FirstW(snapshot, ctypes.byref(entry))
            while ok:
                self.check()
                scanned += 1
                if scanned > 32768:
                    raise LauncherError('进程快照超出安全上限')
                if entry.szExeFile.casefold() == name.casefold():
                    handle = self.kernel.OpenProcess(0x1000 | 0x100000, False, entry.th32ProcessID)
                    if not handle:
                        raise LauncherError('同名进程身份不可读，未判断为游戏未运行')
                    try:
                        found.append(self._identity(handle, int(entry.th32ProcessID)))
                    finally:
                        self.kernel.CloseHandle(handle)
                ok = self.kernel.Process32NextW(snapshot, ctypes.byref(entry))
            if ctypes.get_last_error() != 18:
                raise LauncherError('进程快照未完整读取，未判断为游戏未运行')
            return found
        finally:
            self.kernel.CloseHandle(snapshot)

    def windows(self, identities):
        self.check()
        pids = {item.pid for item in identities}
        result, errors = [], []

        def visit(hwnd, _):
            try:
                self.check()
                pid = wintypes.DWORD()
                if not self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
                    raise LauncherError('窗口所属进程无法核验')
                if pid.value in pids:
                    title, kind = ctypes.create_unicode_buffer(1024), ctypes.create_unicode_buffer(256)
                    self.user.GetWindowTextW(hwnd, title, len(title))
                    if not self.user.GetClassNameW(hwnd, kind, len(kind)):
                        raise LauncherError('目标窗口类别无法核验')
                    result.append(_Window(int(hwnd), pid.value, title.value, kind.value,
                        bool(self.user.IsWindowVisible(hwnd)), bool(self.user.IsWindowEnabled(hwnd)),
                        int(self.user.GetWindow(hwnd, 4) or 0), bool(self.user.IsIconic(hwnd))))
                return True
            except Exception as error:
                errors.append(error)
                return False

        callback = self.callback_type(visit)
        ok = self.user.EnumWindows(callback, 0)
        if errors:
            raise errors[0]
        if not ok:
            raise LauncherError('窗口列表未完整读取')
        return result

    def verify_window(self, window, identity, *, for_restore=False):
        self.check()
        with self.lease(identity):
            pid = wintypes.DWORD()
            if not self.user.IsWindow(window.hwnd) or not self.user.GetWindowThreadProcessId(window.hwnd, ctypes.byref(pid)) or pid.value != identity.pid:
                raise LauncherError('目标窗口归属已变化，未发送操作')
            visible = bool(self.user.IsWindowVisible(window.hwnd))
            hidden_main = (not visible and for_restore and window.minimized and window.title == '战网'
                           and not window.owner and self.user.IsIconic(window.hwnd))
            if visible != window.visible or not (visible or hidden_main) or not self.user.IsWindowEnabled(window.hwnd):
                raise LauncherError('目标窗口不可见或不可操作')
            title, kind = ctypes.create_unicode_buffer(1024), ctypes.create_unicode_buffer(256)
            self.user.GetWindowTextW(window.hwnd, title, len(title))
            if not self.user.GetClassNameW(window.hwnd, kind, len(kind)):
                raise LauncherError('目标窗口类别无法重新核验')
            if title.value != window.title or kind.value != window.class_name or int(self.user.GetWindow(window.hwnd, 4) or 0) != window.owner:
                raise LauncherError('目标窗口身份已变化，未发送操作')

    def restore_window(self, window, identity):
        with self.lease(identity):
            self.verify_window(window, identity, for_restore=True)
            if not self.user.IsIconic(window.hwnd):
                return
            self.check()
            if not self.user.ShowWindowAsync(window.hwnd, 9):  # SW_RESTORE
                raise LauncherError('恢复已核验战网窗口的请求未能提交')

    def post_close(self, hwnd):
        self.check()
        if not self.user.PostMessageW(hwnd, 0x0010, 0, 0):
            raise LauncherError('正常关闭请求未能提交')

    def window_unresponsive(self, window, identity):
        self.verify_window(window, identity)
        self.check()
        hung = bool(self.user.IsHungAppWindow(window.hwnd))
        self.verify_window(window, identity)
        return hung

    def terminate_hung(self, handle, window, identity):
        if self._identity(handle, identity.pid) != identity:
            raise LauncherError('强制关闭前游戏身份已变化，未执行操作')
        if not _is_game_window(window) or not self.window_unresponsive(window, identity):
            raise LauncherError('游戏主窗口已恢复或身份变化，未执行强制关闭')
        self.check()
        if not self.kernel.TerminateProcess(handle, 1):
            raise LauncherError('指定游戏进程的强制关闭请求未能提交')


class _GUID(ctypes.Structure):
    _fields_ = [('data1', ctypes.c_uint32), ('data2', ctypes.c_uint16), ('data3', ctypes.c_uint16), ('data4', ctypes.c_ubyte * 8)]

    @classmethod
    def parse(cls, value):
        return cls.from_buffer_copy(uuid.UUID(value).bytes_le)


class _VariantRecord(ctypes.Structure):
    _fields_ = [('record', ctypes.c_void_p), ('info', ctypes.c_void_p)]


class _VariantValue(ctypes.Union):
    _fields_ = [('integer', ctypes.c_int32), ('bstr', ctypes.c_void_p), ('record', _VariantRecord)]


class _Variant(ctypes.Structure):
    _anonymous_ = ('value',)
    _fields_ = [('vt', ctypes.c_uint16), ('reserved', ctypes.c_uint16 * 3), ('value', _VariantValue)]


class _Com:
    def __init__(self, owner, pointer):
        self.owner, self.pointer = owner, ctypes.c_void_p(pointer)

    def close(self):
        if self.pointer.value:
            table = ctypes.cast(self.pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table[2])(self.pointer)
            self.pointer = ctypes.c_void_p()

    def call(self, index, types=(), args=(), *, optional=False):
        self.owner.check()
        table = ctypes.cast(self.pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        hr = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *types)(table[index])(self.pointer, *args)
        if hr < 0 and not optional:
            raise LauncherError('Windows 界面读取或操作失败 (0x%08X)' % (hr & 0xFFFFFFFF))
        return hr

    def out(self, index, types=(), args=(), *, optional=False):
        pointer = ctypes.c_void_p()
        adopted = False
        try:
            hr = self.call(index, (*types, ctypes.POINTER(ctypes.c_void_p)), (*args, ctypes.byref(pointer)), optional=optional)
            if hr < 0:
                if optional and (hr & 0xFFFFFFFF) in (0x80004002, 0x80040204):
                    return None
                raise LauncherError('Windows 界面接口读取失败 (0x%08X)' % (hr & 0xFFFFFFFF))
            if not pointer.value:
                if optional:
                    return None
                raise LauncherError('Windows 界面接口未就绪')
            result = self.owner.adopt(pointer.value)
            adopted = True
            return result
        finally:
            if pointer.value and not adopted:
                _Com(self.owner, pointer.value).close()

    def integer(self, index):
        value = ctypes.c_int()
        self.call(index, (ctypes.POINTER(ctypes.c_int),), (ctypes.byref(value),))
        return value.value

    def string(self, index):
        value = ctypes.c_void_p()
        try:
            self.call(index, (ctypes.POINTER(ctypes.c_void_p),), (ctypes.byref(value),))
            if not value.value:
                return ''
            length = self.owner.oleaut.SysStringLen(value)
            if length > 4096:
                raise LauncherError('界面文本超出安全上限')
            return ctypes.wstring_at(value, length)
        finally:
            if value.value:
                self.owner.oleaut.SysFreeString(value)

    def name(self):
        return self.string(23)

    def automation_id(self):
        return self.string(29)

    def pid(self):
        return self.integer(20)

    def kind(self):
        return self.integer(21)

    def offscreen(self):
        return bool(self.integer(38))

    def aria_role(self):
        return self.string(45)

    def aria_properties(self):
        return self.string(46)


class _UIAutomation:
    """The vtable slots and IIDs below follow Windows SDK UIAutomationClient.h.

    CUIAutomation8 / IUIAutomation2 provides bounded provider connections and
    transactions. Everything is created and released on the calling worker.
    """

    def __init__(self, cancelled_check):
        self.cancelled_check = cancelled_check
        self.objects = []
        self.initialized = False
        self.deadline = time.monotonic() + 12

    def check(self):
        self.cancelled_check()
        if time.monotonic() >= self.deadline:
            raise LauncherError('战网界面单步操作超时')

    def adopt(self, pointer):
        value = _Com(self, pointer)
        self.objects.append(value)
        return value

    def __enter__(self):
        self.check()
        self.ole = ctypes.WinDLL('ole32')
        self.oleaut = ctypes.WinDLL('oleaut32')
        self.ole.CoInitializeEx.argtypes, self.ole.CoInitializeEx.restype = [ctypes.c_void_p, wintypes.DWORD], ctypes.c_long
        self.ole.CoUninitialize.argtypes, self.ole.CoUninitialize.restype = [], None
        self.ole.CoCreateInstance.argtypes = [ctypes.POINTER(_GUID), ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
        self.ole.CoCreateInstance.restype = ctypes.c_long
        self.oleaut.SysAllocString.argtypes, self.oleaut.SysAllocString.restype = [wintypes.LPCWSTR], ctypes.c_void_p
        self.oleaut.SysFreeString.argtypes, self.oleaut.SysFreeString.restype = [ctypes.c_void_p], None
        self.oleaut.SysStringLen.argtypes, self.oleaut.SysStringLen.restype = [ctypes.c_void_p], ctypes.c_uint
        hr = self.ole.CoInitializeEx(None, 0)
        if hr < 0:
            raise LauncherError('游戏守护需要独立的 Windows COM 工作线程')
        self.initialized = True
        pointer = ctypes.c_void_p()
        try:
            clsid = _GUID.parse('e22ad333-b25f-460c-83d0-0581107395c9')
            iid = _GUID.parse('34723aff-0c9d-49d0-9896-7ab52df8cd8a')
            hr = self.ole.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(pointer))
            if pointer.value:
                self.automation = self.adopt(pointer.value)
            if hr < 0 or not pointer.value:
                raise LauncherError('Windows UI Automation 2 不可用，未使用坐标或盲键回退')
            self.automation.call(59, (wintypes.BOOL,), (False,))
            self.automation.call(61, (wintypes.DWORD,), (1500,))
            self.automation.call(63, (wintypes.DWORD,), (1500,))
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        try:
            while self.objects:
                self.objects.pop().close()
        finally:
            if self.initialized:
                self.ole.CoUninitialize()
                self.initialized = False

    def from_window(self, hwnd):
        return self.automation.out(6, (wintypes.HWND,), (hwnd,))

    def _condition(self, property_id, value):
        variant = _Variant()
        if isinstance(value, int):
            variant.vt, variant.integer = 3, value
        else:
            variant.vt, variant.bstr = 8, self.oleaut.SysAllocString(value)
            if not variant.bstr:
                raise LauncherError('界面条件文本分配失败')
        try:
            return self.automation.out(23, (ctypes.c_int, _Variant), (property_id, variant))
        finally:
            if variant.vt == 8 and variant.bstr:
                self.oleaut.SysFreeString(variant.bstr)

    def find(self, root, kind, *, name=None, automation_id=None):
        conditions = []
        for property_id, value in ((30003, kind), (30005, name), (30011, automation_id)):
            if value is not None:
                conditions.append(self._condition(property_id, value))
        if conditions:
            condition = conditions[0]
            for other in conditions[1:]:
                condition = self.automation.out(25, (ctypes.c_void_p, ctypes.c_void_p), (condition.pointer, other.pointer))
        else:
            condition = self.automation.out(21)
        array = root.out(6, (ctypes.c_int, ctypes.c_void_p), (4, condition.pointer))
        length = array.integer(3)
        if not 0 <= length <= 512:
            raise LauncherError('界面元素数量超出安全上限')
        return [array.out(4, (ctypes.c_int,), (index,)) for index in range(length)]

    @staticmethod
    def unique(elements, message):
        if len(elements) != 1:
            raise LauncherError(message)
        return elements[0]

    def assert_actionable(self, element, pid, kind, name=None, automation_id=None, *, allow_disabled=False):
        if element.pid() != pid or element.kind() != kind or (name is not None and element.name() != name) or (automation_id is not None and element.automation_id() != automation_id):
            raise LauncherError('界面元素身份不匹配，未发送操作')
        if (not allow_disabled and not element.integer(28)) or element.offscreen():
            raise LauncherError('目标界面元素不可见或不可操作')

    def assert_no_child_windows(self, root, pid=None):
        expected_pid = root.pid() if pid is None else pid
        for element in self.find(root, 50032):
            if element.offscreen():
                continue
            if element.pid() != expected_pid or element.name() or element.aria_role() != 'application':
                raise LauncherError('战网页面存在其他窗口，未发送操作')
            modal = re.search(r'(?:^|;)\s*modal\s*=\s*([^;]*)', element.aria_properties(), re.IGNORECASE)
            if modal and modal.group(1).strip().casefold() != 'false':
                raise LauncherError('战网页面存在模态应用窗口，未发送操作')
            pattern = self._pattern(element, 10009, '0faef453-9208-43ef-bbb2-3b485177864f')
            if pattern is not None and pattern.integer(8):
                raise LauncherError('战网页面存在模态窗口，未发送操作')

    def _pattern(self, element, number, iid):
        identifier = _GUID.parse(iid)
        return element.out(14, (ctypes.c_int, ctypes.POINTER(_GUID)), (number, ctypes.byref(identifier)), optional=True)

    def invoke(self, element):
        pattern = self._pattern(element, 10000, 'fb377fbe-8ea6-46d5-9c73-6499642d3059')
        if pattern is not None:
            # An invocation failure is ambiguous; never attempt a second method.
            pattern.call(3)
            return
        pattern = self._pattern(element, 10018, '828055ad-355b-4435-86d5-3b51c14a9b1b')
        if pattern is None:
            raise LauncherError('界面未提供原生调用模式，未使用坐标或键盘回退')
        pattern.call(4)

    def select(self, element):
        pattern = self._pattern(element, 10010, 'a8efa66a-0fda-421a-9194-38021f3578ea')
        if pattern is not None:
            pattern.call(3)
        else:
            self.invoke(element)
