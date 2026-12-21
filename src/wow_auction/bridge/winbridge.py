"""Targeted Windows background messages and read-only addon telemetry."""
from __future__ import annotations

import contextlib
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid
import zlib

from wow_auction.bridge.memory_bridge import DISCOVERY_BYTES, DISCOVERY_SECONDS, MemoryBridgeError, MemoryFramePending, MemoryReader
from wow_auction.game_health import auction_visible, mailbox_in_use


class BridgeError(RuntimeError):
    pass


class FocusError(BridgeError):
    pass


class ProcessChanged(BridgeError):
    """The previous read-only process handle cannot be reused."""


class BridgeTimeout(BridgeError):
    pass


class InputBusy(BridgeError):
    """User input owns the UI; the requested input has not been sent."""


class SnapshotUnavailable(BridgeError):
    """A bounded passive read did not observe a new authenticated frame."""


class InputStopped(BridgeError):
    pass


class ControllerLock:
    """Only one live desktop controller may own the shared journal and input lane."""

    def __init__(self):
        if os.name != "nt":
            raise BridgeError("桌面控制器仅支持 Windows")
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        self.kernel32.CreateMutexW.restype = wintypes.HANDLE
        self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel32.CloseHandle.restype = wintypes.BOOL
        self.kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        self.kernel32.ReleaseMutex.restype = wintypes.BOOL
        self.handle = self.kernel32.CreateMutexW(None, True, "Local\\WoWAuctionAssistDesktopController_v1")
        if not self.handle:
            raise BridgeError("无法建立桌面控制器互斥锁")
        if ctypes.get_last_error() == 183:
            self.kernel32.CloseHandle(self.handle)
            self.handle = None
            raise BridgeError("已有拍卖助手控制器运行；请先关闭它，再使用 GUI 或 CLI")

    def close(self):
        if self.handle:
            self.kernel32.ReleaseMutex(self.handle)
            self.kernel32.CloseHandle(self.handle)
            self.handle = None


VK_CONTROL, VK_SHIFT = 0x11, 0x10
VK_F8, VK_F9, VK_F10, VK_F12 = 0x77, 0x78, 0x79, 0x7B
VK_C, VK_V, VK_ESCAPE, VK_RETURN, VK_SPACE = 0x43, 0x56, 0x1B, 0x0D, 0x20
CF_UNICODETEXT, GMEM_MOVEABLE = 13, 2
# Windows synthesizes ANSI/OEM text and locale alongside Unicode text.
TEXT_CLIPBOARD_FORMATS = frozenset({1, 7, CF_UNICODETEXT, 16})
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
KEYEVENTF_KEYUP = 2
ULONG_PTR = ctypes.c_size_t


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class F12Listener:
    """Latch only F12 key-down; every keyboard event continues to the next hook."""

    WH_KEYBOARD_LL, WM_KEYDOWN, WM_SYSKEYDOWN, WM_QUIT = 13, 0x0100, 0x0104, 0x0012

    def __init__(self, stop: threading.Event):
        self.stop = stop
        self.latched = threading.Event()
        self.state_lock = threading.Lock()
        self.generation = 0
        self.ready = threading.Event()
        self.closing = threading.Event()
        self.error = ""
        self.thread_id = 0
        self.hook = None
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
        signatures = [
            (self.user32.SetWindowsHookExW, [ctypes.c_int, self.HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD], wintypes.HANDLE),
            (self.user32.CallNextHookEx, [wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM], ctypes.c_ssize_t),
            (self.user32.UnhookWindowsHookEx, [wintypes.HANDLE], wintypes.BOOL),
            (self.user32.PeekMessageW, [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT], wintypes.BOOL),
            (self.user32.GetMessageW, [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT], ctypes.c_int),
            (self.user32.TranslateMessage, [ctypes.POINTER(wintypes.MSG)], wintypes.BOOL),
            (self.user32.DispatchMessageW, [ctypes.POINTER(wintypes.MSG)], ctypes.c_ssize_t),
            (self.user32.PostThreadMessageW, [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM], wintypes.BOOL),
            (self.kernel32.GetCurrentThreadId, [], wintypes.DWORD),
            (self.kernel32.GetModuleHandleW, [wintypes.LPCWSTR], wintypes.HMODULE),
        ]
        for function, args, result in signatures:
            function.argtypes, function.restype = args, result
        self.callback = self.HOOKPROC(self._callback)
        self.thread = threading.Thread(target=self._run, name="WAA-F12-listener", daemon=True)
        self.thread.start()
        if not self.ready.wait(3):
            self.close()
            raise BridgeError("F12 停止监听启动超时，未允许输入")
        if self.error or not self.thread.is_alive():
            self.close()
            raise BridgeError(self.error or "F12 停止监听未能启动，未允许输入")

    def _callback(self, code, message, pointer):
        try:
            if code >= 0 and message in (self.WM_KEYDOWN, self.WM_SYSKEYDOWN):
                key = ctypes.cast(pointer, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents.vkCode
                if key == VK_F12:
                    with self.state_lock:
                        self.generation += 1
                        self.latched.set()
                        self.stop.set()
        except Exception:
            self.error = "F12 停止监听异常，输入已停止"
            self.stop.set()
        # Never suppress, log, or retain any other key.
        return self.user32.CallNextHookEx(self.hook, code, message, pointer)

    def _run(self):
        try:
            self.thread_id = self.kernel32.GetCurrentThreadId()
            message = wintypes.MSG()
            self.user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 0)
            if self.closing.is_set():
                return
            module = self.kernel32.GetModuleHandleW(None)
            self.hook = self.user32.SetWindowsHookExW(self.WH_KEYBOARD_LL, self.callback, module, 0)
            if not self.hook:
                raise BridgeError("无法建立 F12 停止监听，未允许输入")
            self.ready.set()
            while not self.closing.is_set():
                result = self.user32.GetMessageW(ctypes.byref(message), None, 0, 0)
                if result == -1:
                    raise BridgeError("F12 停止监听消息循环失败，输入已停止")
                if result == 0:
                    break
                self.user32.TranslateMessage(ctypes.byref(message))
                self.user32.DispatchMessageW(ctypes.byref(message))
        except Exception as exc:
            self.error = str(exc) if isinstance(exc, BridgeError) else "F12 停止监听异常，输入已停止"
            self.stop.set()
        finally:
            if self.hook:
                if not self.user32.UnhookWindowsHookEx(self.hook):
                    self.error = "F12 停止监听注销失败"
                    self.stop.set()
                self.hook = None
            if not self.closing.is_set():
                self.error = self.error or "F12 停止监听意外退出，输入已停止"
                self.stop.set()
            self.ready.set()

    def pressed(self) -> bool:
        if self.error or not self.thread.is_alive():
            self.stop.set()
            raise BridgeError(self.error or "F12 停止监听已退出，未允许输入")
        return self.latched.is_set()

    def request_token(self) -> int:
        self.pressed()
        with self.state_lock:
            return self.generation

    def begin_request(self, generation: int, resume: bool):
        self.pressed()
        with self.state_lock:
            if generation != self.generation:
                raise InputStopped("请求提交后已停止或修改规则，旧请求已取消")
            if self.latched.is_set() and not resume:
                raise InputStopped("F12 紧急停止已锁存，自动收尾不能恢复输入")
            if resume:
                self.latched.clear()
                self.stop.clear()
            elif self.stop.is_set():
                raise InputStopped("输入已停止，自动收尾不能恢复输入")

    def cancel_requests(self):
        with self.state_lock:
            self.generation += 1
            self.stop.set()

    def close(self):
        self.closing.set()
        if self.thread.is_alive() and self.thread_id:
            self.user32.PostThreadMessageW(self.thread_id, self.WM_QUIT, 0, 0)
        if self.thread is not threading.current_thread():
            self.thread.join(timeout=3)
        if self.thread.is_alive():
            self.stop.set()
            raise BridgeError("F12 停止监听未在退出时限内结束")


def canonical_game_path(value: str | Path) -> str:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise BridgeError("游戏路径必须为绝对路径")
    path = path.resolve()
    tail = tuple(part.casefold() for part in path.parts[-2:])
    if tail != ("_forever_", "wow.exe"):
        raise BridgeError("仅支持无限版本的 _forever_\\Wow.exe")
    return os.path.normcase(str(path))


def find_game_exe() -> str:
    from wow_auction.addon_installer import discover_clients

    found = list(dict.fromkeys(canonical_game_path(client.executable) for client in discover_clients(for_runtime=True)))
    if len(found) != 1:
        raise BridgeError("未找到唯一无限客户端，请在“安装插件”中选择客户端，或用 --game-exe 指定完整路径")
    return found[0]


def resolve_game_exe(saved_path: str | Path = '') -> str:
    """Resolve a default client at connection time, including after a portable move."""
    from wow_auction.addon_installer import InstallerError, _process_paths, inspect_client

    try:
        processes = _process_paths({'wow.exe'}, strict=True)
    except (InstallerError, OSError):
        raise BridgeError('无法可靠检查游戏运行状态或进程归属，请检查读取权限并稍后重试；未选择游戏客户端') from None
    running, seen = set(), set()
    for process in processes:
        try:
            candidate = canonical_game_path(process)
        except BridgeError:
            continue
        if candidate in seen:
            continue
        seen.add(candidate)
        try:
            client = inspect_client(candidate, for_runtime=True)
        except InstallerError as exc:
            raise BridgeError('运行中的无限客户端未通过验证：' + str(exc)) from None
        running.add(canonical_game_path(client.executable))
    if len(running) > 1:
        raise BridgeError('检测到不同目录的多个无限客户端正在运行，请只保留需要连接的一个；未选择游戏客户端')
    if running:
        return next(iter(running))
    if saved_path:
        try:
            return canonical_game_path(inspect_client(saved_path, for_runtime=True).executable)
        except (InstallerError, BridgeError):
            pass
    return find_game_exe()


class WindowsBridge:
    """Background-only messages and framed telemetry; no global input or clipboard."""

    ACTION_KEY, COMMAND_KEY = 0x75, 0x76  # This client's verified F6/F7 mapping.
    ZERO_KEY, ONE_KEY, COMMIT_KEY = 0x78, 0x79, 0x7A  # F9/F10/F11; F12 stays emergency stop.
    WM_ACTIVATEAPP, WM_KEYDOWN, WM_KEYUP, WM_CHAR = 0x001C, 0x0100, 0x0101, 0x0102
    WM_MOUSEMOVE, WM_RBUTTONDOWN, WM_RBUTTONUP = 0x0200, 0x0204, 0x0205

    def __init__(self, game_exe: str, stop: threading.Event | None = None, emergency: F12Listener | None = None,
                 *, use_cache: bool = True):
        if os.name != 'nt':
            raise BridgeError('后台桥仅支持 Windows')
        if type(use_cache) is not bool:
            raise BridgeError('缓存开关必须为布尔值')
        self.use_cache = use_cache
        self.game_exe = canonical_game_path(game_exe)
        if not Path(self.game_exe).is_file():
            raise BridgeError('指定游戏程序不存在')
        from wow_auction.addon_installer import InstallerError, inspect_client
        try:
            inspect_client(self.game_exe, for_runtime=True)
        except InstallerError as exc:
            raise BridgeError(str(exc)) from exc
        self.stop = stop or threading.Event()
        self.user32 = ctypes.WinDLL('user32', use_last_error=True)
        self.kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        self._closed = False
        self._owns_emergency = emergency is None
        self._reader = None
        self._target = None
        self._last_frame = None
        self.last_auction_at = None
        self.last_mailbox_at = None
        self.last_read_stats = {}
        self._read_totals = None
        self._snapshot_budget = None
        self._stale_sessions = {}
        self.action_key, self.command_key = self.ACTION_KEY, self.COMMAND_KEY
        self.zero_key, self.one_key, self.commit_key = self.ZERO_KEY, self.ONE_KEY, self.COMMIT_KEY
        self._bind()
        self.emergency = emergency or F12Listener(self.stop)

    def _bind(self):
        u, k = self.user32, self.kernel32
        self.WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        signatures = [
            (u.EnumWindows, [self.WNDENUMPROC, wintypes.LPARAM], wintypes.BOOL),
            (u.IsWindowVisible, [wintypes.HWND], wintypes.BOOL),
            (u.GetForegroundWindow, [], wintypes.HWND),
            (u.GetClientRect, [wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL),
            (u.GetWindowThreadProcessId, [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
            (u.PostMessageW, [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM], wintypes.BOOL),
            (u.MapVirtualKeyW, [wintypes.UINT, wintypes.UINT], wintypes.UINT),
            (k.OpenProcess, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            (k.QueryFullProcessImageNameW, [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            (k.CloseHandle, [wintypes.HANDLE], wintypes.BOOL),
        ]
        for function, args, result in signatures:
            function.argtypes, function.restype = args, result

    def emergency_pressed(self):
        return self.emergency.pressed()

    def _check_stop(self):
        if self._closed:
            raise InputStopped('后台桥已关闭，未允许输入')
        inventory_read = getattr(self, '_inventory_read_guard', None)
        if inventory_read is not None and inventory_read[0] == threading.get_ident():
            if inventory_read[1] is not None and inventory_read[1]():
                raise InputStopped('库存只读任务已取消')
            return
        if getattr(self, '_stop_thread', None) == threading.get_ident():
            return
        self._check_mail_cancel()
        self._check_vial_cancel()
        guard = getattr(self, '_reentry_cancel_guard', None)
        if guard is not None and guard[0] == threading.get_ident() and guard[1]():
            raise InputStopped('已停止返回拍卖行')
        if self.emergency_pressed():
            self.stop.set()
            raise InputStopped('F12 紧急停止已锁存；请明确点击开始后再恢复')
        if self.stop.is_set():
            raise InputStopped('已停止后台操作')

    def _check_mail_cancel(self):
        guard = getattr(self, '_mail_cancel_guard', None)
        if (guard is not None and guard[0] == threading.get_ident()
                and getattr(self, '_stop_thread', None) != threading.get_ident() and guard[1]()):
            raise InputStopped('本次邮箱任务已停止，未提交后续取件')

    def _check_vial_cancel(self):
        guard = getattr(self, '_vial_cancel_guard', None)
        if (guard is not None and guard[0] == threading.get_ident()
                and getattr(self, '_stop_thread', None) != threading.get_ident() and guard[1]()):
            raise InputStopped('本次买瓶任务已停止，未提交后续购买')

    @contextlib.contextmanager
    def _stop_channel(self):
        # Only this worker may finish a stop handshake; F12 remains latched.
        previous = getattr(self, '_stop_thread', None)
        self._stop_thread = threading.get_ident()
        try:
            yield
        finally:
            self._stop_thread = previous

    def stop_snapshot(self):
        with self._stop_channel():
            return self.read_snapshot()

    def read_inventory_snapshot(self, *, cancelled=None):
        """Read while stopped without granting this context any input permission."""
        if cancelled is not None and not callable(cancelled):
            raise BridgeError('库存取消检查无效')
        previous = getattr(self, '_inventory_read_guard', None)
        self._inventory_read_guard = threading.get_ident(), cancelled
        try:
            return self._read_snapshot(recover=False, seconds=2.0, byte_limit=128 * 1024**2)
        except SnapshotUnavailable:
            if getattr(self, '_last_frame', None) is not None:
                self._remember_stale_frame(self._last_frame)
            raise
        except ProcessChanged:
            self._target = None
            raise
        finally:
            self._inventory_read_guard = previous

    def send_stop(self, text):
        parts = text.split('|') if isinstance(text, str) else []
        hold = len(parts) == 4 and parts[2] == 'HOLD' and bool(parts[3]) and len(parts[3]) <= 128 and parts[3].isascii() and all(33 <= ord(c) <= 126 for c in parts[3])
        if ((not hold and (len(parts) != 3 or parts[2] not in {'STOP', 'PAUSE', 'HOLDALL'})) or parts[0] != 'WAA1'
                or not parts[1] or len(parts[1]) > 64 or not parts[1].isascii()
                or not all(c.isalnum() or c in '_-' for c in parts[1])):
            raise BridgeError('停止通道只允许精确的 STOP/PAUSE/HOLD/HOLDALL 指令')
        self.last_command_submission = {"text": text, "submitted": False}
        with self._stop_channel():
            if not hold and getattr(self, '_last_frame', None) is not None:
                frame = self._current_input_frame(require_anchor=True)
                version = frame['value']['telemetry'].get('stopKeyVersion')
                if type(version) is int and version == 1:
                    self._send_stop_keys(text, parts, frame)
                    return
                if version is not None:
                    raise BridgeError('插件专用停止按键协议不兼容，请升级游戏插件后再试')
            try:
                self.send_command(text)
            except InputBusy as exc:
                if hold:
                    raise
                raise InputBusy(f'{exc}；当前插件缺少专用停止按键协议，请升级游戏插件') from exc

    def _send_stop_keys(self, text, parts, before):
        self._update_keys(before['value'], require_stop=True)
        payload = bytes([2 if parts[2] == 'HOLDALL' else 1]) + parts[1].encode('ascii')
        packet = payload + (zlib.adler32(payload) & 0xffffffff).to_bytes(4, 'little')
        sequence = [self.stop_key]
        sequence.extend(self.one_key if bit == '1' else self.zero_key
                        for byte in packet for bit in f'{byte:08b}')
        sequence.append(self.commit_key)
        messages = []
        for key in sequence:
            messages.extend([(self.WM_KEYDOWN, key, self._key_flags(key)),
                             (self.WM_KEYUP, key, self._key_flags(key, True))])
        # The first stop key already pauses Lua, even when packet delivery fails.
        self.last_command_submission['submitted'] = True
        self._burst(messages)
        try:
            complete = self._wait_frame(ack=parts[1], minimum=before, closed=True,
                                        require_anchor=True, timeout=4)
        except SnapshotUnavailable as exc:
            raise BridgeError('专用停止按键已发送但确认锚点不可用，保留已发送状态并等待原请求回执') from exc
        state = complete['value']['telemetry']
        if (not self._newer_frame(complete, before) or complete['value'].get('ack') != parts[1]
                or state.get('receiverReady') is True or state.get('receiverNonce')
                or state.get('bootstrapActive') is True):
            raise BridgeError('未获得本次专用停止按键的新帧关闭回执，已停止后续输入')
        self._last_frame = complete

    def close(self):
        self._closed = True
        try:
            self._release_reader()
        finally:
            if self._owns_emergency:
                self.stop.set()
                self.emergency.close()

    def _release_reader(self):
        reader, self._reader = self._reader, None
        self._glue_reader = None
        self._last_frame = None
        self.last_auction_at = None
        self.last_mailbox_at = None
        self._stale_sessions = {}
        if reader is not None:
            reader.close()

    def _process_path(self, pid):
        handle = self.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            size = wintypes.DWORD(32768)
            buf = ctypes.create_unicode_buffer(size.value)
            if not self.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return None
            return os.path.normcase(os.path.realpath(buf.value))
        finally:
            self.kernel32.CloseHandle(handle)

    def windows(self):
        found = []
        @self.WNDENUMPROC
        def visit(hwnd, _):
            if self.user32.IsWindowVisible(hwnd):
                pid = wintypes.DWORD()
                self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if self._process_path(pid.value) == self.game_exe:
                    found.append((int(hwnd), pid.value))
            return True
        if not self.user32.EnumWindows(visit, 0):
            raise BridgeError('无法枚举游戏窗口')
        return found

    def assert_ready(self):
        self._check_stop()
        found = self.windows()
        if not found:
            raise FocusError('未找到指定无限客户端的可见游戏窗口，请先打开游戏；未发送输入')
        if len(found) > 1:
            raise FocusError(f'检测到 {len(found)} 个指定无限客户端的游戏窗口，请只保留一个；未发送输入')
        target = found[0]
        if self._target is not None and target != self._target:
            self._release_reader()
            raise ProcessChanged('游戏进程或窗口已更换，等待重新建立只读通道')
        if self._reader is None:
            try:
                cache_path = None
                if getattr(self, 'use_cache', True):
                    from wow_auction.paths import data_root
                    cache_path = data_root() / 'bridge-cache.json'
                self._reader = MemoryReader(target[1], self._check_stop, cache_path)
            except MemoryBridgeError as exc:
                raise BridgeError(str(exc)) from None
            self._stale_sessions = {}
            self._target = target
        if not self._reader.alive():
            self._release_reader()
            raise ProcessChanged('游戏进程已退出或重启，等待重新建立只读通道')
        return target[0]

    def wait_ready(self, seconds=30):
        deadline = time.monotonic() + seconds
        while True:
            try:
                return self.assert_ready()
            except FocusError as exc:
                if time.monotonic() >= deadline:
                    raise FocusError(f'等待唯一游戏窗口超时：{exc}') from None
                self._check_stop()
                time.sleep(0.05)

    def delay(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.assert_ready()
            time.sleep(min(0.025, max(0, deadline - time.monotonic())))

    def _post(self, hwnd, message, value, flags=0):
        inventory_read = getattr(self, '_inventory_read_guard', None)
        if inventory_read is not None and inventory_read[0] == threading.get_ident():
            raise InputStopped('库存只读通道禁止输入')
        if not self.user32.PostMessageW(hwnd, message, value, flags):
            raise BridgeError('后台消息未能入队，已停止；不会改用全局键盘输入')

    def _restore_activation(self, hwnd):
        foreground = self.user32.GetForegroundWindow()
        pid = wintypes.DWORD()
        thread = self.user32.GetWindowThreadProcessId(foreground, ctypes.byref(pid)) if foreground else 0
        self._post(hwnd, self.WM_ACTIVATEAPP, int(foreground == hwnd), thread)

    def _burst(self, messages):
        hwnd = self.assert_ready()
        foreground = self.user32.GetForegroundWindow()
        pid = wintypes.DWORD()
        other_thread = self.user32.GetWindowThreadProcessId(foreground, ctypes.byref(pid)) if foreground else 0
        activated = False
        down = set()
        try:
            self._post(hwnd, self.WM_ACTIVATEAPP, 1, other_thread)
            activated = True
            for index, (message, value, flags) in enumerate(messages):
                self._check_stop()
                if index % 32 == 0:
                    if not self._reader.alive():
                        raise BridgeError('游戏进程已退出，消息已停止')
                self._post(hwnd, message, value, flags)
                if message == self.WM_KEYDOWN:
                    down.add(value)
                elif message == self.WM_KEYUP:
                    down.discard(value)
        finally:
            try:
                for key in down:
                    self._post(hwnd, self.WM_KEYUP, key, self._key_flags(key, True))
            finally:
                if activated:
                    self._restore_activation(hwnd)

    def _key_flags(self, key, up=False):
        scan = self.user32.MapVirtualKeyW(key, 0) & 0xff
        return 1 | (scan << 16) | ((1 << 30) | (1 << 31) if up else 0)

    def _tap(self, key):
        self._burst([(self.WM_KEYDOWN, key, self._key_flags(key)),
                     (self.WM_KEYUP, key, self._key_flags(key, True))])

    def _find(self, challenge=None, **kwargs):
        self.assert_ready()
        budget = getattr(self, '_snapshot_budget', None)
        if budget is not None:
            remaining = self._snapshot_remaining()
            kwargs['seconds'] = min(kwargs.get('seconds', DISCOVERY_SECONDS), remaining)
            kwargs['byte_limit'] = min(kwargs.get('byte_limit', DISCOVERY_BYTES),
                                      budget['bytes'] - self._read_totals['bytes'])
        try:
            frame = self._reader.find(challenge, **kwargs)
        except MemoryBridgeError as exc:
            raise BridgeError(str(exc)) from exc
        finally:
            self.last_read_stats = dict(self._reader.last_stats)
            if self._read_totals is not None:
                for key in ('bytes', 'regions'):
                    self._read_totals[key] += self.last_read_stats.get(key, 0)
                self._read_totals['cached'] = self._read_totals['cached'] and self.last_read_stats.get('cached', False)
                self._read_totals['anchor'] = self._read_totals.get('anchor', False) or self.last_read_stats.get('anchor', False)
                status = self.last_read_stats.get('status', '')
                self._read_totals['status'] = status
                if status == 'frame_pending':
                    self._read_totals['pending_frames'] = self._read_totals.get('pending_frames', 0) + 1
                self._read_totals['cache_writes'] = self.last_read_stats.get('cache_writes', 0)
        return frame

    def _wait_frame(self, *, timeout=2.4, **match):
        start = time.monotonic()
        deadline = start + timeout
        expanded = False
        first_retry_delay = min(0.05, timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BridgeTimeout('等待本次精确随机回执超时，未采用旧副本')
            expand = not expanded and time.monotonic() - start >= 0.5
            expanded = expanded or expand
            try:
                return self._find(seconds=min(0.4 if expand else 0.12, remaining),
                                  byte_limit=(128 if expand else 24) * 1024**2,
                                  cache_only=not expand, **match)
            except BridgeError as exc:
                if not isinstance(exc.__cause__, MemoryBridgeError):
                    raise
                if (match.get('require_anchor') is True and self._has_live_anchor()
                        and self.last_read_stats.get('status') == 'anchor_unavailable'
                        and not isinstance(exc.__cause__, MemoryFramePending)):
                    raise SnapshotUnavailable('当前锚点已不可用，未采用旧快照') from None
                retry_delay = 0.1 if isinstance(exc.__cause__, MemoryFramePending) else 0.05
                # An eager read may already have the exact frame. If it misses,
                # retain the original first retry time and subsequent cadence.
                self.delay(min(retry_delay + first_retry_delay, max(0, deadline - time.monotonic())))
                first_retry_delay = 0.0

    def _update_keys(self, value, *, require_stop=False):
        keys = value['telemetry'].get('keys', {})
        if not isinstance(keys, dict) or keys.get('mode') not in ('primary', 'fallback', 'unverified'):
            raise BridgeError('插件未给出后台按键映射，不能继续')
        def key_code(name):
            if (not isinstance(name, str) or len(name) not in (2, 3) or not name.startswith('F')
                    or not name.isascii() or not name[1:].isdigit() or not 1 <= int(name[1:]) <= 24):
                raise BridgeError('插件后台按键映射无效')
            return 0x6f + int(name[1:])
        codes = [key_code(keys.get(key)) for key in ('action', 'command', 'bootstrapZero', 'bootstrapOne', 'bootstrapCommit')]
        stop_key = None
        if require_stop:
            roles = ('action', 'command', 'diagnostic', 'bootstrapZero',
                     'bootstrapOne', 'bootstrapCommit', 'stop')
            mappings = {'primary': ('F13', 'F14', 'F15', 'F16', 'F17', 'F18', 'F19'),
                        'fallback': ('F6', 'F7', 'F8', 'F9', 'F10', 'F11', 'F5')}
            actual = tuple(keys.get(role) for role in roles)
            # WoW may return nil after installing bindings; its concrete map
            # still has to match one complete, fixed set of stop-safe keys.
            allowed = mappings.values() if keys['mode'] == 'unverified' else (mappings[keys['mode']],)
            if actual not in allowed:
                raise BridgeError('插件专用停止按键映射无效，未发送输入')
            stop_key = key_code(keys['stop'])
        all_codes = codes + ([stop_key] if stop_key is not None else [])
        if VK_F12 in all_codes or len(set(all_codes)) != len(all_codes):
            raise BridgeError('后台按键不能重叠或占用 F12 停止键')
        self.action_key, self.command_key, self.zero_key, self.one_key, self.commit_key = codes
        self.stop_key = stop_key

    def _has_live_anchor(self):
        return self._last_frame is not None and isinstance(getattr(self._reader, 'anchor', None), dict)

    def _current_input_frame(self, *, require_anchor=False):
        if not self._has_live_anchor():
            if require_anchor:
                raise SnapshotUnavailable('专用停止输入需要当前会话锚点，未发送输入')
            return None
        try:
            frame = self._find(require_anchor=True, cache_only=True, seconds=0.12, byte_limit=2 * 1024**2)
        except BridgeError as exc:
            if isinstance(exc.__cause__, MemoryBridgeError):
                raise SnapshotUnavailable('输入前的当前快照暂不可读，未发送输入') from None
            raise
        if frame['value']['session'] != self._last_frame['value']['session']:
            raise BridgeError('插件会话已重载，未发送输入')
        if frame['value']['seq'] < self._last_frame['value']['seq'] or frame['published'] < self._last_frame['published']:
            raise BridgeError('输入前快照发生回退，未发送输入')
        return frame

    def _input_available(self, *, require_ah=False, require_mail=False, market_request=None):
        inventory_read = getattr(self, '_inventory_read_guard', None)
        if inventory_read is not None and inventory_read[0] == threading.get_ident():
            raise InputStopped('库存只读通道禁止输入')
        frame = self._current_input_frame()
        if frame is None:
            if require_mail:
                raise InputBusy('邮箱状态尚未确认，未发送输入')
            if market_request is not None:
                raise InputBusy('行情缓存状态尚未确认，未发送输入')
            return
        state = frame['value']['telemetry']
        if require_ah and frame['value'].get('ah') is not True:
            raise InputBusy('拍卖行已关闭，未发送输入')
        if require_mail and (type(state.get('mailVersion')) is not int or state.get('mailVersion') != 1 or state.get('mailOpen') is not True):
            raise InputBusy('邮箱已关闭或插件未更新，未发送输入')
        if market_request is not None:
            operation, scan_id = market_request
            market = frame['value'].get('auctionMarket')
            if (type(state.get('marketVersion')) is not int or state.get('marketVersion') != 1
                    or not isinstance(market, dict) or type(market.get('version')) is not int
                    or market.get('version') not in (1, 2)):
                raise InputBusy('行情插件缓存尚未确认，未发送输入')
            if operation == 'MARKETPAGE' and (market.get('status') != 'complete'
                    or market.get('queryReleased') is not True or market.get('scanId') != scan_id):
                raise InputBusy('当前行情尚未封存或已切换，未发送分页输入')
        if state.get('receiverReady') is True or state.get('receiverNonce') or state.get('bootstrapActive') is True:
            raise InputBusy('等待上次命令接收器安全释放，暂不发送输入')

    def send_mail_command(self, text, cancelled):
        parts = text.split('|') if isinstance(text, str) else []
        if len(parts) < 3 or parts[2] not in {'MAILSCAN', 'MAILTAKE', 'MAILMONEY'} or not callable(cancelled):
            raise BridgeError('邮箱发送通道只接受明确的邮箱命令')
        self.last_command_submission = {"text": text, "submitted": False}
        previous = getattr(self, '_mail_cancel_guard', None)
        self._mail_cancel_guard = (threading.get_ident(), cancelled)
        try:
            self._check_mail_cancel()
            return self.send_command(text)
        finally:
            self._mail_cancel_guard = previous

    def send_vial_command(self, text, cancelled):
        parts = text.split('|') if isinstance(text, str) else []
        valid = (len(parts) in (3, 9) and parts[0] == 'WAA1' and bool(parts[1])
                 and len(parts[1]) <= 128 and parts[1].isascii()
                 and all(c.isalnum() or c in '_:-.' for c in parts[1])
                 and (len(parts) == 3 and parts[2] == 'VIALSCAN' or len(parts) == 9 and parts[2] == 'VIALBUY'))
        if not valid or not callable(cancelled):
            raise BridgeError('买瓶通道只接受精确商店命令')
        if len(parts) == 9:
            if (not parts[3] or len(parts[3]) > 128 or not parts[3].isascii()
                    or any(not (c.isalnum() or c in '_:-.') for c in parts[3])
                    or any(not field.isascii() or not field.isdecimal() or len(field) > 16 for field in parts[4:])
                    or int(parts[4]) not in {3371, 3372, 8925, 18256}
                    or not 1 <= int(parts[5]) <= 1_000_000 or not 1 <= int(parts[7]) <= 1_000_000
                    or not 1 <= int(parts[6]) <= 10**15 or not 1 <= int(parts[8]) <= 10**15):
                raise BridgeError('买瓶参数无效，未发送')
        self.last_command_submission = {"text": text, "submitted": False}
        previous = getattr(self, '_vial_cancel_guard', None)
        self._vial_cancel_guard = (threading.get_ident(), cancelled)
        try:
            self._check_vial_cancel()
            return self.send_command(text)
        finally:
            self._vial_cancel_guard = previous

    def release_auction_search(self, session, cancelled):
        """Release only the auction search box after a timed-out guardian CONFIG."""
        self._input_available(require_ah=True)
        value = self._current_input_frame(require_anchor=True)['value']
        state = value.get('reentry') or {}
        pickup = state.get('pickup') or {}
        if (value.get('session') != session or not value.get('ah') or value.get('running')
                or not state.get('focused') or pickup.get('searchFocused') is not True
                or pickup.get('escapeValid') is not True or cancelled()):
            return False
        self._tap(VK_ESCAPE)
        return True

    def send_reentry_command(self, text, cancelled):
        parts = text.split('|') if isinstance(text, str) else []
        if (len(parts) != 3 or parts[0] != 'WAA1' or parts[2] != 'REOPENAH'
                or not parts[1] or len(parts[1]) > 64 or not parts[1].isascii()
                or any(not (c.isalnum() or c in '_-') for c in parts[1]) or not callable(cancelled)):
            raise BridgeError('返回拍卖行通道只接受精确的准备命令')
        if getattr(self, '_stop_thread', None) == threading.get_ident():
            raise InputStopped('停止通道不能返回拍卖行')
        previous = getattr(self, '_reentry_cancel_guard', None)
        self._reentry_cancel_guard = (threading.get_ident(), cancelled)
        try:
            if cancelled():
                raise InputStopped('已停止返回拍卖行')
            return self.send_command(text)
        finally:
            self._reentry_cancel_guard = previous

    def enter_selected_character(self, cancelled):
        if getattr(self, '_stop_thread', None) == threading.get_ident() or cancelled():
            raise InputStopped('已停止返回游戏')
        previous = getattr(self, '_reentry_cancel_guard', None)
        self._reentry_cancel_guard = (threading.get_ident(), cancelled)
        try:
            self.assert_ready()
            from wow_auction.bridge.native_glue import GlueUnavailable, NativeGlueReader
            try:
                native = getattr(self, '_glue_reader', None)
                if native is None:
                    native = self._glue_reader = NativeGlueReader(self._reader, self.game_exe)
                first = native.snapshot()
                if not first.get('canEnter') or time.monotonic() < getattr(self, '_next_character_enter', 0):
                    return False
                self.delay(.05)
                if native.snapshot() != first:
                    raise BridgeError('角色选择或界面状态改变，本次未按回车')
                self._check_stop()
                self._next_character_enter = time.monotonic() + 30
                self._tap(VK_RETURN)
                return True
            except (MemoryBridgeError, OSError) as exc:
                raise BridgeError(str(exc)) from None
        finally:
            self._reentry_cancel_guard = previous

    def send_guardian_restore(self, text, cancelled):
        parts = text.split('|') if isinstance(text, str) else []
        if (len(parts) != 23 or parts[0] != 'WAA1' or parts[2] != 'GUARDIANRESTORE'
                or not callable(cancelled) or getattr(self, '_stop_thread', None) == threading.get_ident()):
            raise InputStopped('守护恢复仅允许正常通道的完整请求')
        previous = getattr(self, '_reentry_cancel_guard', None)
        self._reentry_cancel_guard = (threading.get_ident(), cancelled)
        try:
            self._check_stop()
            return self.send_command(text)
        finally:
            self._reentry_cancel_guard = previous

    def _reentry_key(self, request, cancelled, *, interact, retry=False):
        if getattr(self, '_stop_thread', None) == threading.get_ident() or cancelled():
            raise InputStopped('已停止返回拍卖行')
        self._input_available()
        frame = self._current_input_frame(require_anchor=True)
        if frame is None:
            raise InputBusy('返回拍卖行尚未取得当前状态')
        from wow_auction.reentry_service import parse_reentry, safe_to_reopen
        value = dict(frame['value'])
        value['reentry'] = parse_reentry(value.get('reentry'))
        state = value['reentry'] or {}
        if (not safe_to_reopen(value) or state.get('readyRequest') != request
                or state.get('readyRemaining', 0) < 1 or state.get('targetKey') != 'F4'
                or state.get('error')
                or (retry and (not state.get('targetBindingVerified') or state.get('targetAuctioneer')
                               or state.get('targetFree') is not True))
                or (interact and not (state.get('targetAuctioneer') and state.get('targetInRange')))
                or (not interact and not state.get('targetBound'))):
            raise InputBusy('位置、目标或返回拍卖行准备状态已改变，未发送按键')
        previous = getattr(self, '_reentry_cancel_guard', None)
        self._reentry_cancel_guard = (threading.get_ident(), cancelled)
        try:
            if cancelled():
                raise InputStopped('已停止返回拍卖行')
            self._tap(0x46 if interact else 0x73)
            return value['seq']
        finally:
            self._reentry_cancel_guard = previous

    def reentry_target(self, request, cancelled, *, retry=False):
        return self._reentry_key(request, cancelled, interact=False, retry=retry)

    def reentry_interact(self, request, cancelled):
        return self._reentry_key(request, cancelled, interact=True)

    def _mailbox_pixel(self, hwnd, point):
        rect = wintypes.RECT()
        if not self.user32.GetClientRect(hwnd, ctypes.byref(rect)) or not (
                0 < rect.right < 32768 and 0 < rect.bottom < 32768):
            raise InputBusy('无法核对游戏窗口大小，未点击邮箱')
        x, y = round(rect.right * point[0]), round(rect.bottom * point[1])
        return x | (y << 16)

    def _click_mailbox(self, current, turns):
        from wow_auction.reentry_service import mailbox_point, mailbox_step
        hwnd, point = self.assert_ready(), mailbox_point(current)
        pixel = self._mailbox_pixel(hwnd, point)

        def still_over_mailbox(latest):
            if (any(latest.get(k) != current.get(k) for k in ('session', 'runId', 'ack'))
                    or mailbox_step(latest, turns)[0] != 'point' or mailbox_point(latest) != point):
                raise InputBusy('取件状态或校准位置变化，未点击邮箱')
            status = latest['reentry']['pickup']['point']
            return status.get('here') is True and status.get('hit') is True

        # If the game missed the hover while the camera settled, refresh the
        # same point once. Never repeat a click or follow a moving target.
        hits = 0
        for sample in range(6):
            if sample == 0 or (sample == 3 and not hits):
                if sample and self._mailbox_pixel(hwnd, point) != pixel:
                    raise InputBusy('游戏窗口已改变，未点击邮箱')
                self._burst([(self.WM_MOUSEMOVE, 0, pixel)])
            latest = json.loads(self.read_snapshot())
            if latest['seq'] <= current['seq']:
                raise InputBusy('未获得新的邮箱悬停状态，未点击邮箱')
            if still_over_mailbox(latest):
                hits += 1
            elif hits:
                raise InputBusy('鼠标下的邮箱已被遮挡或移开，未点击邮箱')
            current = latest
            if hits == 2:
                break
        if hits != 2:
            raise InputBusy('未确认鼠标下是邮箱，已跳过。若视角已变，请用 /waa mailview 重新校准')
        final = self._current_input_frame(require_anchor=True)['value']
        if (final['seq'] < current['seq'] or not still_over_mailbox(final)
                or self._mailbox_pixel(hwnd, point) != pixel):
            raise InputBusy('点击前游戏状态或窗口已改变，未点击邮箱')
        self._check_stop()
        self._post(hwnd, self.WM_RBUTTONDOWN, 2, pixel)
        self._post(hwnd, self.WM_RBUTTONUP, 0, pixel)
        return True

    def mailbox_key(self, current, action, turns, cancelled):
        from wow_auction.reentry_service import mailbox_step
        keys = {'search': VK_ESCAPE, 'close': VK_ESCAPE, 'clear': VK_ESCAPE,
                'left': 0x25, 'right': 0x27, 'interact': 0x46}
        if (getattr(self, '_stop_thread', None) == threading.get_ident() or not callable(cancelled)
                or cancelled() or action not in (*keys, 'point') or not current.get('runId') or not current.get('session')):
            raise InputStopped('已停止邮箱交互，未发送按键')
        previous = getattr(self, '_mail_cancel_guard', None)
        self._mail_cancel_guard = threading.get_ident(), cancelled
        try:
            self._check_stop()
            frame = self._current_input_frame(require_anchor=True)
            if (frame is None or frame['value'].get('session') != current['session']
                    or frame['value'].get('ack') != current.get('ack')
                    or frame['value'].get('runId') != current['runId'] or frame['value']['seq'] < current['seq']):
                raise InputBusy('本轮或游戏会话已变化，未发送邮箱交互按键')
            expected, seconds = mailbox_step(frame['value'], turns)
            if action in ('left', 'right') and expected in ('interact', 'point', 'camera'):
                return False  # Recheck the new target in the worker without turning.
            if action != expected:
                raise InputBusy('邮箱交互目标、焦点或朝向已变化，未发送按键')
            if action == 'point':
                return self._click_mailbox(frame['value'], turns)
            key = keys[action]
            if not seconds:
                self._tap(key)
                return True

            def turn():
                yield self.WM_KEYDOWN, key, self._key_flags(key)
                # A soft-target event can arrive before the estimated turn ends.
                until = time.monotonic() + seconds
                previous_seq = frame['value']['seq']
                while (remaining := until - time.monotonic()) > 0:
                    self.delay(min(.05, remaining))
                    if time.monotonic() >= until:
                        break
                    latest = self._current_input_frame(require_anchor=True)['value']
                    if (latest.get('session') != current['session'] or latest.get('runId') != current['runId']
                            or latest.get('ack') != current.get('ack') or latest['seq'] < previous_seq):
                        raise InputBusy('转向时轮次已变化，已停止打开邮箱')
                    if latest['seq'] != previous_seq:
                        previous_seq = latest['seq']
                        if mailbox_step(latest, turns)[0] != action:
                            break
                yield self.WM_KEYUP, key, self._key_flags(key, True)

            # _burst releases held keys even if F12 or a cancellation interrupts delay().
            self._burst(turn())
            return True
        finally:
            self._mail_cancel_guard = previous

    def ack_vial_receipt(self, text):
        parts = text.split('|') if isinstance(text, str) else []
        if (len(parts) != 5 or parts[0] != 'WAA1' or parts[2] != 'VIALACK'
                or any(not field or len(field) > 128 or not field.isascii()
                    or any(not (c.isalnum() or c in '_:-.') for c in field)
                    for field in (parts[1], parts[3], parts[4]))):
            raise BridgeError('成本确认通道只接受精确的购买凭证标记')
        previous = getattr(self, '_resolution_command', None)
        self._resolution_command = text
        try:
            with self._stop_channel():
                return self.send_command(text)
        finally:
            self._resolution_command = previous

    def send_anomaly_resolution(self, text):
        parts = text.split('|') if isinstance(text, str) else []
        if (len(parts) != 6 or parts[0] != 'WAA1' or parts[2] != 'RESOLVEANOMALY'
                or not parts[1] or len(parts[1]) > 64 or not parts[1].isascii()
                or not all(c.isalnum() or c in '_-' for c in parts[1])
                or not parts[3] or len(parts[3]) > 128 or not parts[3].isascii() or any(ord(c) < 33 or ord(c) > 126 for c in parts[3])
                or not parts[4] or len(parts[4]) > 128 or not parts[4].isascii() or not parts[4].isdecimal()
                or parts[5] not in {'success', 'failure'}):
            raise BridgeError('异常处理通道只接受精确的人工处理命令')
        previous = getattr(self, '_resolution_command', None)
        self._resolution_command = text
        try:
            with self._stop_channel():
                return self.send_command(text)
        finally:
            self._resolution_command = previous

    def send_anomaly_page(self, text):
        parts = text.split('|') if isinstance(text, str) else []
        if (len(parts) != 4 or parts[0] != 'WAA1' or parts[2] != 'ANOMALYPAGE'
                or not parts[1] or len(parts[1]) > 64 or not parts[1].isascii()
                or not all(c.isalnum() or c in '_-' for c in parts[1])
                or not parts[3] or not parts[3].isascii() or not parts[3].isdecimal() or len(parts[3]) > 10
                or int(parts[3]) > 10**9):
            raise BridgeError('异常分页通道只接受精确的异常页偏移命令')
        previous = getattr(self, '_resolution_command', None)
        self._resolution_command = text
        try:
            with self._stop_channel():
                return self.send_command(text)
        finally:
            self._resolution_command = previous

    def send_command(self, text):
        if getattr(self, '_stop_thread', None) == threading.get_ident():
            parts = text.split('|') if isinstance(text, str) else []
            if text != getattr(self, '_resolution_command', None) and (len(parts) < 3 or parts[0] != 'WAA1' or not (len(parts) == 3 and parts[2] in {'STOP', 'PAUSE', 'HOLDALL'}
                    or len(parts) == 4 and parts[2] == 'HOLD' and parts[3] and len(parts[3]) <= 128
                    and parts[3].isascii() and all(33 <= ord(c) <= 126 for c in parts[3]))):
                raise InputStopped('停止通道禁止发送其他命令')
        self.last_command_submission = {"text": text, "submitted": False}
        if not isinstance(text, str) or not text.isascii() or len(text) > 8192 or any(ord(c) < 32 or ord(c) > 126 for c in text):
            raise BridgeError('后台命令必须是长度受限的 ASCII 文本')
        parts = text.split('|')
        operation = parts[2] if len(parts) >= 3 else ''
        mail_operation = operation in {'MAILSCAN', 'MAILTAKE', 'MAILMONEY'}
        vial_operation = operation in {'VIALSCAN', 'VIALBUY'}
        def market_token(value):
            return 1 <= len(value) <= 64 and all(character.isalnum() or character in '_-' for character in value)
        cached_market = (parts[0] == 'WAA1' and operation in {'MARKETPAGE', 'MARKETEND'}
                         and len(parts) == (5 if operation == 'MARKETPAGE' else 4)
                         and market_token(parts[1]) and market_token(parts[3])
                         and (operation != 'MARKETPAGE' or parts[4].isdigit() and 1 <= int(parts[4]) <= 100_000))
        if cached_market:
            self._input_available(market_request=(operation, parts[3]))
        elif mail_operation:
            self._input_available(require_mail=True)
        elif vial_operation:
            self._input_available()
            frame = self._current_input_frame()
            if (frame is None or frame['value'].get('telemetry', {}).get('merchantVersion') != 1
                    or (frame['value'].get('merchant') or {}).get('open') is not True):
                raise InputBusy('商店已关闭或插件未更新，未发送购买命令')
        else:
            self._input_available(require_ah=operation not in ('CHALLENGE', 'INVENTORY', 'PAUSE', 'STOP', 'HOLD', 'HOLDALL', 'RESOLVEANOMALY', 'ANOMALYPAGE', 'VIALACK', 'REOPENAH', 'STATEBEGIN', 'STATEPAGE', 'STATEEND', 'ITEMPAGE', 'BULKABORT'))
        for attempt in range(2):
            nonce = uuid.uuid4().hex
            sequence = [self.command_key]
            sequence.extend(self.one_key if bit == '1' else self.zero_key for digit in nonce for bit in f'{int(digit, 16):04b}')
            sequence.append(self.commit_key)
            messages = []
            for key in sequence:
                messages.extend([(self.WM_KEYDOWN, key, self._key_flags(key)), (self.WM_KEYUP, key, self._key_flags(key, True))])
            begun = time.monotonic()
            self._burst(messages)
            if attempt == 0 and not self._reader.addresses:
                # An expired first discovery may warm the cache, never authorize text.
                self.delay(0.05)
                ready = self._find(bootstrap_nonce=nonce, rebind=True, require_anchor=True)
            else:
                try:
                    ready = self._wait_frame(receiver_nonce=nonce, require_anchor=True)
                except BridgeTimeout:
                    if attempt != 0:
                        raise
                    # An established anchor cannot be repaired by searching for
                    # this same session's rejected nonce in old heap strings.
                    if self._has_live_anchor():
                        self._input_available()
                        raise SnapshotUnavailable('本次接收回执暂未更新，未发送命令文字') from None
                    ready = self._find(bootstrap_nonce=nonce, rebind=True, require_anchor=True)
            telemetry = ready['value']['telemetry']
            if telemetry.get('uiBusy') is True:
                raise InputBusy('尚未确认专用命令接收器焦点，未发送命令文字')
            remaining = telemetry.get('receiverRemaining', 0)
            if time.monotonic() - begun <= 2.4 and type(remaining) in (float, int) and remaining >= 0.3:
                break
            if attempt == 1:
                raise BridgeError('本次随机接收回执到达过晚，未发送字符')
            # A focused EditBox can consume the next bootstrap bindings. Observe
            # this exact receiver's newer closed frame before sending another key.
            released = self._wait_frame(bootstrap_nonce=nonce, closed=True, minimum=ready, timeout=9)
            state = released['value']['telemetry']
            if (state.get('receiverReady') is not False or state.get('receiverNonce') != ''
                    or state.get('transportGeneration') != 0 or state.get('bootstrapActive') is not False
                   ):
                raise BridgeError('上次接收器尚未安全释放或游戏输入正忙，未重发自举按键')
        if (telemetry.get('receiverNonce') != nonce or telemetry.get('bootstrapNonce') != nonce
                or telemetry.get('receiverReady') is not True or telemetry.get('uiBusy') is not False
                or time.monotonic() - begun > 2.4):
            raise BridgeError('未获得本次随机接收器就绪回执，未发送字符')
        if self._last_frame is not None and ready['value']['session'] != self._last_frame['value']['session']:
            raise BridgeError('插件会话已重载，未发送任何字符；请重新打开助手')
        if type(remaining) not in (float, int) or remaining < 0.3:
            raise BridgeError('命令接收窗口剩余时间不足，未发送字符')
        if not isinstance(nonce, str) or not nonce.isascii() or '|' in nonce or len(nonce) > 128:
            raise BridgeError('命令接收器随机标记无效，未发送字符')
        wrapped = f'WAA2CMD|{nonce}|{len(text)}|{zlib.adler32(text.encode("ascii")) & 0xffffffff:08x}|{text}'
        messages = [(self.WM_CHAR, ord(char), 1) for char in wrapped]
        messages.extend([(self.WM_KEYDOWN, VK_RETURN, self._key_flags(VK_RETURN)),
                         (self.WM_KEYUP, VK_RETURN, self._key_flags(VK_RETURN, True))])
        # Entering the character burst is the ambiguous-delivery boundary.
        # Bootstrap keys and receiver discovery cannot execute a WAA command.
        self._check_mail_cancel()
        self._check_vial_cancel()
        self.last_command_submission["submitted"] = True
        self._burst(messages)
        parts = text.split('|')
        try:
            if len(parts) >= 4 and parts[2] == 'CHALLENGE':
                complete = self._wait_frame(challenge=parts[3], minimum=ready, closed=True, require_anchor=True)
            else:
                complete = self._wait_frame(ack=parts[1], minimum=ready, closed=True, require_anchor=True, timeout=4)
            if complete['value']['telemetry'].get('receiverReady') is True or complete['value']['telemetry'].get('receiverNonce'):
                raise BridgeError('命令接收器尚未确认关闭，已停止后续输入')
            if isinstance(complete.get('text'), str):
                return self._accept_frame(complete)
        except SnapshotUnavailable as exc:
            # Characters may already have executed. Do not expose the pre-input
            # exception type used by ProtocolClient to classify commands as unsent.
            raise BridgeError('命令文字已发送但确认锚点不可用，保留已发送状态并等待原请求回执') from exc
        self._last_frame = complete
        return None

    def _snapshot_remaining(self):
        self._check_stop()
        budget = self._snapshot_budget
        remaining = budget['deadline'] - time.monotonic()
        if remaining <= 0 or self._read_totals['bytes'] >= budget['bytes']:
            raise SnapshotUnavailable('本次连接读取已达到时间或字节上限，未发送输入或采用旧快照')
        return remaining

    @staticmethod
    def _newer_frame(frame, minimum):
        return (frame['value']['session'] == minimum['value']['session']
                and frame['value']['seq'] > minimum['value']['seq']
                and frame['published'] > minimum['published'])

    def _remember_stale_frame(self, frame):
        markers = getattr(self, '_stale_sessions', None)
        if markers is None:
            self._stale_sessions = markers = {}
        session = frame['value']['session']
        previous = markers.pop(session, (0, 0))
        markers[session] = (max(previous[0], frame['value']['seq']), max(previous[1], frame['published']))
        if len(markers) > 128:
            markers.pop(next(iter(markers)))

    def _accept_frame(self, frame):
        previous = self._last_frame
        if (previous is not None and frame['value']['session'] == previous['value']['session']
                and not self._newer_frame(frame, previous)):
            raise SnapshotUnavailable('当前会话快照未前进，未采用旧快照')
        if getattr(self, '_snapshot_budget', None) is not None:
            self._snapshot_remaining()
        else:
            self._check_stop()
        self._update_keys(frame['value'])
        self._last_frame = frame
        # Includes independent market reads while the normal auction poll is suspended.
        if auction_visible(frame['value']):
            self.last_auction_at = time.monotonic()
        if mailbox_in_use(frame['value']):
            self.last_mailbox_at = time.monotonic()
        self._stale_sessions = {}
        return frame['text']

    def _recover_frame(self, excluded=()):
        """Observe a current anchor and its next publication under one read budget."""
        excluded = set(excluded)
        for _ in range(64):
            remaining = self._snapshot_remaining()
            if len(excluded) >= 32:
                break
            options = {}
            if len(excluded) == 1:
                options['exclude_session'] = next(iter(excluded))
            elif excluded:
                options['exclude_sessions'] = tuple(sorted(excluded))
            if getattr(self, '_stale_sessions', None):
                options['stale_sessions'] = dict(self._stale_sessions)
            try:
                candidate = self._find(rebind=True, discover=True, require_anchor=True,
                                       seconds=min(0.8, remaining), byte_limit=128 * 1024**2, **options)
                try:
                    frame = self._wait_frame(minimum=candidate, require_anchor=True,
                                             timeout=min(2.4, self._snapshot_remaining()))
                except BridgeTimeout:
                    # Keep all frozen sessions only for this bounded request;
                    # alternating old heap anchors must not hide a live third one.
                    excluded.add(candidate['value']['session'])
                    self._remember_stale_frame(candidate)
                else:
                    if not self._newer_frame(frame, candidate):
                        raise SnapshotUnavailable('恢复快照未连续前进，未采用旧快照')
                    return frame
            except BridgeError as exc:
                if not isinstance(exc, (SnapshotUnavailable, BridgeTimeout)) and not isinstance(exc.__cause__, MemoryBridgeError):
                    raise
            self.delay(min(0.05, self._snapshot_remaining()))
        raise SnapshotUnavailable('本次连接未取得连续新快照，未发送输入或采用旧快照；可再次查价')

    def _read_snapshot(self, *, recover, seconds=None, byte_limit=None):
        start = time.monotonic()
        self._read_totals = {'bytes': 0, 'regions': 0, 'cached': True, 'anchor': False}
        self._snapshot_budget = {'deadline': start + (DISCOVERY_SECONDS if seconds is None else seconds),
                                 'bytes': DISCOVERY_BYTES if byte_limit is None else byte_limit}
        try:
            self._snapshot_remaining()
            if not recover and self._has_live_anchor() and not getattr(self, '_stale_sessions', None):
                try:
                    frame = self._wait_frame(minimum=self._last_frame, require_anchor=True, timeout=2.4)
                except BridgeTimeout:
                    self._remember_stale_frame(self._last_frame)
                    frame = self._recover_frame((self._last_frame['value']['session'],))
                except SnapshotUnavailable:
                    frame = self._recover_frame()
            else:
                frame = self._recover_frame()
            return self._accept_frame(frame)
        finally:
            self.last_read_stats = {**self._read_totals, 'seconds': round(time.monotonic() - start, 3)}
            self._read_totals = None
            self._snapshot_budget = None

    def read_snapshot(self):
        """Passively connect or recover within this request, without sending keys."""
        return self._read_snapshot(recover=False)

    def recover_snapshot(self):
        """Explicit passive rebinding still requires two advancing same-session frames."""
        return self._read_snapshot(recover=True)

    def action(self):
        if getattr(self, '_stop_thread', None) == threading.get_ident():
            raise InputStopped('停止通道禁止交易输入')
        self._input_available(require_ah=True)
        self._tap(self.action_key)

    def jump(self):
        if getattr(self, '_stop_thread', None) == threading.get_ident():
            raise InputStopped('停止通道禁止移动输入')
        self._input_available(require_ah=True)
        self._tap(VK_SPACE)
