"""Check packaged Windows access before acquiring the controller lock."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import stat
import sys
from tkinter import messagebox

from wow_auction.addon_installer import InstallerError, inspect_client
from wow_auction.bridge.launcher_bridge import LauncherError, _Win32
from wow_auction.bridge.winbridge import BridgeError, canonical_game_path
from wow_auction.config import Config
from wow_auction.guardian_checkpoint import GuardianStore
from wow_auction.validation import ValidationError


_NO_WRITE = "无法写入助手的 data 目录。请将完整程序文件夹移到有写入权限的位置，再启动助手。"


def _access_denied(exc: OSError) -> bool:
    # Python can also map a sharing violation to PermissionError.
    return isinstance(exc, PermissionError) and getattr(exc, "winerror", None) in (None, 5)


def validate_data_dir(directory: Path) -> None:
    """Check the entry itself before reading configuration or creating files."""
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return
    except OSError:
        raise ValidationError("无法检查 data 目录，请检查读取权限。") from None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValidationError("data 目录是链接或目录联接，请改用程序旁的普通文件夹。")
    if not stat.S_ISDIR(info.st_mode):
        raise ValidationError("程序旁的 data 已被文件占用，请先将该文件移到其他位置。")


def requires_admin(directory: Path) -> bool:
    """Request directory creation rights without writing probes into user or game folders."""
    try:
        while True:
            try:
                info = directory.lstat()
                break
            except FileNotFoundError:
                if directory.parent == directory:
                    raise
                directory = directory.parent
        if not stat.S_ISDIR(info.st_mode):
            raise ValidationError("指定位置不是目录，无法检查写入权限。")
        if os.name != "nt":
            return not os.access(directory, os.W_OK | os.X_OK)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.restype = wintypes.BOOL
        # FILE_ADD_FILE | FILE_ADD_SUBDIRECTORY, share all, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS.
        handle = kernel.CreateFileW(str(directory), 0x0002 | 0x0004, 7, None, 3, 0x02000000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle(handle)
        return False
    except OSError as exc:
        if _access_denied(exc):
            return True
        raise ValidationError("无法检查目录写入权限，请确认路径和磁盘可用。") from None


def _token_elevated(handle) -> bool:
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    security.OpenProcessToken.restype = wintypes.BOOL
    security.GetTokenInformation.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD))
    security.GetTokenInformation.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    if not security.OpenProcessToken(handle, 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        value, size = wintypes.DWORD(), wintypes.DWORD()
        if not security.GetTokenInformation(token, 20, ctypes.byref(value), ctypes.sizeof(value),
                                            ctypes.byref(size)):  # TokenElevation
            raise ctypes.WinError(ctypes.get_last_error())
        return bool(value.value)
    finally:
        kernel.CloseHandle(token)


def is_elevated() -> bool:
    try:
        return os.name == "nt" and _token_elevated(wintypes.HANDLE(-1))  # Current process pseudo-handle.
    except OSError:
        raise ValidationError("无法确认助手的运行权限，未请求管理员权限。") from None


def _guardian_requires_admin(directory: Path, config: Config) -> bool:
    """Require an identified running target and a positive elevation check."""
    try:
        native = _Win32(lambda: None)
        games = [game for game in native.processes("wow.exe")
                 if Path(game.path).parent.name.casefold() == "_forever_"]
        if games:
            if len(games) != 1:
                return False
            game = games[0]
            if config.game_exe and canonical_game_path(config.game_exe) != game.path:
                return False
            inspect_client(game.path, for_runtime=True)
            with native.lease(game) as handle:
                if _token_elevated(handle):
                    return True
        launchers = native.processes("battle.net.exe")
        if len({item.path for item in launchers}) != 1:
            return False
        saved = GuardianStore(directory / "guardian-state.json").state["launcher"]
        if saved and (not Path(saved).is_absolute() or os.path.normcase(saved) != launchers[0].path):
            return False
        for launcher in launchers:
            with native.lease(launcher) as handle:
                if _token_elevated(handle):
                    return True
    except (OSError, ValueError, BridgeError, InstallerError, LauncherError):
        # Unavailable or ambiguous process information never authorizes an elevation request.
        return False
    return False


def relaunch_as_admin(*, standby=False) -> bool:
    """Only allow a fixed standby flag, never forward user-supplied arguments."""
    if os.name != "nt" or not getattr(sys, "frozen", False):
        raise ValidationError("仅 Windows 打包版可请求管理员权限。")
    executable = Path(sys.executable)
    if not executable.is_absolute() or executable.suffix.casefold() != ".exe":
        raise ValidationError("无法确认当前助手的程序路径，未请求管理员权限。")
    try:
        shell = ctypes.WinDLL("shell32", use_last_error=True)
        shell.ShellExecuteW.argtypes = (wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                       wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int)
        shell.ShellExecuteW.restype = ctypes.c_ssize_t
        ctypes.set_last_error(0)
        flag = "--installed-start" if standby else None
        result = shell.ShellExecuteW(None, "runas", str(executable), flag, str(executable.parent), 1)
        if result > 32:
            return True
        if result == 5 or ctypes.get_last_error() == 1223:  # Access denied or UAC cancelled.
            return False
    except OSError:
        pass
    raise ValidationError("无法以管理员身份重新启动助手，请检查系统权限。")


def prepare_access(data_dir: Path, config: Config | None, *, standby=False) -> bool:
    """Return False when this process should exit before opening the main window."""
    if not getattr(sys, "frozen", False):
        return True
    validate_data_dir(data_dir)
    try:
        data_dir.mkdir(exist_ok=True)
        validate_data_dir(data_dir)
        blocked = requires_admin(data_dir)
    except OSError as exc:
        if not _access_denied(exc):
            raise ValidationError(_NO_WRITE) from None
        blocked = True
    if not blocked and not (config and config.auto_reentry):
        return True
    if is_elevated():
        if blocked:
            raise ValidationError(_NO_WRITE)
        return True
    if blocked:
        reason = "当前权限无法写入助手的 data 目录。取消后助手将退出。"
    elif _guardian_requires_admin(data_dir, config):
        reason = "游戏守护已开启，游戏或战网正在以管理员身份运行。取消后仍可普通启动，但守护可能无法操作目标窗口。"
    else:
        return True
    if messagebox.askyesno("申请管理员权限", reason + "\n\n是否以管理员身份重新启动助手？",
                           default=messagebox.NO, icon=messagebox.WARNING) and relaunch_as_admin(standby=standby):
        return False
    if blocked:
        messagebox.showerror("助手无法启动", _NO_WRITE)
        return False
    return True
