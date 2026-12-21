"""Bounded Infinite client discovery and transactional installation of the bundled addon."""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import sys
import time
import uuid

from wow_auction.paths import RESOURCE_ROOT


ADDON_NAME = "WoWAuctionAssist"
INTERFACE_VERSION = 16001
ADDON_MODULES = {
    "Mailbox.lua": "邮箱", "Inventory.lua": "背包", "Merchant.lua": "商店",
    "Reentry.lua": "返回拍卖行", "Guardian.lua": "游戏守护", "AuctionMarket.lua": "全市场",
}
MAX_SETTINGS_BYTES = 2 * 1024 * 1024


class InstallerError(RuntimeError):
    """A user-facing error; messages deliberately omit account and character paths."""


class ClientValidationError(InstallerError):
    pass


@dataclass(frozen=True)
class ClientInstall:
    root: Path
    executable: Path
    interface_version: int | None = INTERFACE_VERSION
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class InstallResult:
    addon_path: Path
    backup_path: Path
    enabled_files: int
    first_login: bool
    message: str
    activation_deferred: bool = False


def _no_links(path: Path) -> None:
    """Check every existing component before resolving, including Windows junctions."""
    path = Path(os.path.abspath(path))
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise InstallerError("检测到符号链接或目录联接，已停止操作；请选择实际游戏目录。")


def _read_limited(path: Path, limit: int = MAX_SETTINGS_BYTES) -> bytes:
    _no_links(path)
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise InstallerError("文件大小超出安全检查上限，未继续安装。")
    return data


def _is_pe(path: Path) -> bool:
    with path.open("rb") as stream:
        header = stream.read(64)
        if len(header) != 64 or header[:2] != b"MZ":
            return False
        offset = struct.unpack_from("<I", header, 60)[0]
        if not 64 <= offset <= 1024 * 1024:
            return False
        stream.seek(offset)
        signature = stream.read(6)
    return len(signature) == 6 and signature[:4] == b"PE\0\0" and signature[4:] in (b"\x64\x86", b"\x4c\x01")


def _executable_version(path: Path) -> tuple[int, int, int, int] | None:
    if os.name != "nt":
        return None
    version = ctypes.WinDLL("version", use_last_error=True)
    version.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    version.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    version.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID]
    version.GetFileVersionInfoW.restype = wintypes.BOOL
    version.VerQueryValueW.argtypes = [wintypes.LPCVOID, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT)]
    version.VerQueryValueW.restype = wintypes.BOOL
    ignored = wintypes.DWORD()
    size = version.GetFileVersionInfoSizeW(str(path), ctypes.byref(ignored))
    if not size or size > MAX_SETTINGS_BYTES:
        return None
    buffer = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(str(path), 0, size, buffer):
        return None
    pointer, length = ctypes.c_void_p(), wintypes.UINT()
    if not version.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)) or length.value < 16:
        return None
    values = ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD))
    if values[0] != 0xFEEF04BD:
        return None
    # Infinite's fixed version is packed differently (160.1.7113.9 for 1.60.1.71139).
    # Use the publisher's display FileVersion and product identity in the same PE.
    if not version.VerQueryValueW(buffer, "\\VarFileInfo\\Translation", ctypes.byref(pointer), ctypes.byref(length)):
        return None
    translations = ctypes.string_at(pointer, min(length.value, 128))
    for offset in range(0, len(translations) - 3, 4):
        language, charset = struct.unpack_from("<HH", translations, offset)
        prefix = "\\StringFileInfo\\%04x%04x\\" % (language, charset)
        fields = {}
        for name in ("FileVersion", "ProductName"):
            if version.VerQueryValueW(buffer, prefix + name, ctypes.byref(pointer), ctypes.byref(length)):
                fields[name] = ctypes.wstring_at(pointer, min(length.value, 512)).rstrip("\0").strip()
        match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)\.(\d+)", fields.get("FileVersion", ""))
        if match and fields.get("ProductName") == "World of Warcraft":
            return tuple(map(int, match.groups()))
    return None


def _active_infinite_build(root: Path, version: str) -> bool:
    """Match the executable to Battle.net's active wowf installation, not another product."""
    manifest = root.parent / ".build.info"
    lines = _read_limited(manifest, 256 * 1024).decode("utf-8-sig").splitlines()
    if not lines:
        return False
    columns = [field.partition("!")[0] for field in lines[0].split("|")]
    names = ("Product", "Active", "Version")
    if any(columns.count(name) != 1 for name in names):
        return False
    product, active, build = map(columns.index, names)
    versions = set()
    for line in lines[1:]:
        fields = line.split("|")
        if len(fields) == len(columns) and fields[product] == "wowf" and fields[active] == "1":
            versions.add(fields[build])
    return versions == {version}


def inspect_client(path: str | Path, *, for_runtime=False) -> ClientInstall:
    """Accept an executable, its _forever_ directory, or its immediate parent."""
    try:
        candidate = Path(path).expanduser()
        _no_links(candidate)
        if candidate.is_dir():
            candidate = candidate / "Wow.exe" if candidate.name.lower() == "_forever_" else candidate / "_forever_" / "Wow.exe"
        _no_links(candidate)
        if candidate.name.lower() != "wow.exe" or candidate.parent.name.lower() != "_forever_":
            raise ClientValidationError("仅支持无限客户端 _forever_\\Wow.exe，请选择对应游戏目录或程序。")
        if not candidate.is_file() or not _is_pe(candidate):
            raise ClientValidationError("没有找到有效的无限客户端 Wow.exe。")
        version = _executable_version(candidate)
        if version is None:
            raise ClientValidationError("无法核验魔兽世界程序的产品名称和版本。")
        version_text = ".".join(map(str, version))
        root = candidate.parent.resolve()
        flavor = root / ".flavor.info"
        has_flavor = flavor.exists()
        if has_flavor:
            lines = _read_limited(flavor, 4096).decode("utf-8-sig").splitlines()
            if len(lines) < 2 or lines[1].strip() != "wowf":
                raise ClientValidationError("客户端产品标识不是无限 wowf，已停止操作。")
        evidence = ("_forever_/Wow.exe", "程序版本 " + version_text)
        # Runtime identity comes from the product and active Battle.net build.
        # Keep the former interface check for legacy installs without metadata
        # and whenever we might install files.
        if for_runtime and has_flavor and (root.parent / ".build.info").is_file():
            if not _active_infinite_build(root, version_text):
                raise ClientValidationError("无法从战网安装记录核实当前无限客户端，未连接游戏。")
            return ClientInstall(root, candidate.resolve(), interface_version=None, evidence=(*evidence, "战网产品 wowf"))
        if version[:3] != (1, 60, 1):
            if for_runtime:
                raise ClientValidationError("缺少可核验的无限客户端安装记录，未连接游戏。")
            raise ClientValidationError("程序版本不是已验证的无限 1.60.1（接口 16001），已停止以免装入其他版本。")
        return ClientInstall(root, candidate.resolve(), evidence=(*evidence, "接口 16001"))
    except InstallerError:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        raise ClientValidationError("无法读取或验证游戏目录，请检查路径和读取权限。") from exc


def _process_paths(names: set[str], *, strict: bool = False) -> list[Path]:
    if os.name != "nt":
        if strict:
            raise InstallerError("安装功能需要 Windows 才能可靠检查游戏进程。")
        return []

    class ProcessEntry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel.Process32FirstW.restype = kernel.Process32NextW.restype = wintypes.BOOL
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        if strict:
            raise InstallerError("无法检查游戏运行状态，请稍后重试。")
        return []
    paths = []
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        ctypes.set_last_error(0)
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        if not more and strict and ctypes.get_last_error() != 18:
            raise InstallerError("无法枚举游戏进程，请稍后重试。")
        while more:
            if entry.szExeFile.lower() in names:
                process = kernel.OpenProcess(0x1000, False, entry.th32ProcessID)
                try:
                    buffer, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
                    if not process or not kernel.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(size)):
                        if strict:
                            raise InstallerError("检测到无法确认归属的游戏进程，请关闭游戏后重试。")
                    else:
                        paths.append(Path(buffer.value))
                finally:
                    if process:
                        kernel.CloseHandle(process)
            ctypes.set_last_error(0)
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
            if not more and strict and ctypes.get_last_error() != 18:
                raise InstallerError("无法完整枚举游戏进程，请稍后重试。")
    finally:
        kernel.CloseHandle(snapshot)
    return paths


def _ensure_game_closed(client: ClientInstall) -> None:
    target = os.path.normcase(str(client.executable))
    for process in _process_paths({"wow.exe"}, strict=True):
        if os.path.normcase(str(process.resolve())) == target:
            raise InstallerError("请先完全退出这个无限客户端，再安装并启用插件，避免游戏退出时覆盖设置。")


def _registry_roots() -> list[Path]:
    if os.name != "nt":
        return []
    import winreg
    roots = []
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for access in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                with winreg.OpenKey(hive, r"Software\Microsoft\Windows\CurrentVersion\Uninstall", 0, winreg.KEY_READ | access) as key:
                    for index in range(min(winreg.QueryInfoKey(key)[0], 4096)):
                        try:
                            with winreg.OpenKey(key, winreg.EnumKey(key, index)) as child:
                                name = str(winreg.QueryValueEx(child, "DisplayName")[0]).lower()
                                if not any(word in name for word in ("newbeebox", "world of warcraft", "魔兽世界")):
                                    continue
                                for value in ("InstallLocation", "DisplayIcon"):
                                    try:
                                        raw = str(winreg.QueryValueEx(child, value)[0]).strip().strip('"')
                                        raw = re.sub(r",-?\d+$", "", raw).strip('"')
                                        path = Path(os.path.expandvars(raw))
                                        roots.append(path.parent if path.suffix.lower() == ".exe" else path)
                                    except OSError:
                                        pass
                        except OSError:
                            continue
            except OSError:
                continue
    return roots


def _newbeebox_roots() -> list[Path]:
    roots = []
    roaming = os.environ.get("APPDATA")
    if not roaming:
        return roots
    for filename in ("db.json", "downloaderTask.json", "boxConfig.json"):
        file = Path(roaming) / "NewBeeBox" / filename
        try:
            value = json.loads(_read_limited(file, 8 * 1024 * 1024).decode("utf-8-sig"))
        except (InstallerError, OSError, ValueError, UnicodeError):
            continue
        remaining = [4000]

        def visit(item, depth=0):
            remaining[0] -= 1
            if depth > 9 or remaining[0] <= 0:
                return
            if isinstance(item, dict):
                for key, child in list(item.items())[:1000]:
                    if re.search(r"token|account|secret|password|cookie|auth", key, re.I):
                        continue
                    if isinstance(child, str) and re.search(r"path|dir|folder|location|localGameUrl", key, re.I):
                        if len(child) < 32768 and Path(child).is_absolute():
                            roots.append(Path(child))
                    elif isinstance(child, (dict, list)):
                        visit(child, depth + 1)
            elif isinstance(item, list):
                for child in item[:1000]:
                    visit(child, depth + 1)
        visit(value)
    return roots


def discover_clients(hints=(), *, for_runtime=False) -> list[ClientInstall]:
    """Only explicit hints, processes, registry and fixed NewBeeBox/common locations."""
    if isinstance(hints, (str, Path)):
        hints = (hints,)
    roots = [Path(hint) for hint in hints if hint]
    roots.extend(_process_paths({"wow.exe", "newbeebox.exe"}))
    roots.extend(_registry_roots())
    roots.extend(_newbeebox_roots())
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if os.environ.get(variable):
            base = Path(os.environ[variable])
            roots.extend((base / "World of Warcraft", base / "NewBeeBox"))
    found, seen = {}, set()
    for root in roots[:2048]:
        if root.suffix.lower() == ".exe" and root.name.lower() != "wow.exe":
            root = root.parent
        candidates = (root, root / "World of Warcraft", root / "NewBeeBox" / "World of Warcraft", root.parent / "World of Warcraft")
        for candidate in candidates:
            identity = os.path.normcase(os.path.abspath(candidate))
            if identity in seen:
                continue
            seen.add(identity)
            try:
                client = inspect_client(candidate, for_runtime=for_runtime)
                found[os.path.normcase(str(client.executable))] = client
            except InstallerError:
                continue
    return sorted(found.values(), key=lambda client: str(client.executable).casefold())


def _tree_digest(root: Path) -> dict[str, str]:
    _no_links(root)
    hashes, total, directories = {}, 0, 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        directories += 1
        if directories > 4096:
            raise InstallerError("插件目录超出安全备份上限，未继续安装。")
        for name in dirs:
            _no_links(Path(directory) / name)
        for name in files:
            path = Path(directory) / name
            data = _read_limited(path, 16 * 1024 * 1024)
            total += len(data)
            if len(hashes) >= 4096 or total > 128 * 1024 * 1024:
                raise InstallerError("插件目录超出安全备份上限，未继续安装。")
            hashes[path.relative_to(root).as_posix()] = hashlib.sha256(data).hexdigest()
    return hashes


def addon_load_files(toc: str) -> tuple[str, ...]:
    return tuple(PurePosixPath(line.strip().replace("\\", "/")).as_posix()
                 for line in toc.splitlines() if line.strip() and not line.lstrip().startswith("#"))


def _enable_bytes(data: bytes) -> bytes:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[:3] + _enable_bytes(data[3:])
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16-le" if data[:2] == b"\xff\xfe" else "utf-16-be"
        text = data[2:].decode(encoding)
        return data[:2] + _enable_bytes(text.encode("utf-8")).decode("utf-8").encode(encoding)
    if b"\0" in data:
        raise InstallerError("插件启用设置编码无法安全识别，未修改。")
    pattern = rb"(?im)^([ \t]*WoWAuctionAssist[ \t]*:[ \t]*)[^\r\n]*"
    if re.search(pattern, data):
        return re.sub(pattern, lambda match: match[1] + b"enabled", data)
    newline = b"\r\n" if b"\r\n" in data or not data else b"\n"
    return data + (newline if data and not data.endswith((b"\n", b"\r")) else b"") + b"WoWAuctionAssist: enabled" + newline


def _settings_targets(root: Path) -> list[Path]:
    account_root = root / "WTF" / "Account"
    _no_links(account_root)
    if not account_root.exists():
        return []
    targets, count = [], 0

    def children(path):
        nonlocal count
        entries = list(path.iterdir())
        count += len(entries)
        if count > 10000:
            raise InstallerError("游戏配置目录超出安全检查上限，未继续安装。")
        result = []
        for entry in entries:
            if entry.name.lower() == "savedvariables":
                continue
            _no_links(entry)
            if entry.is_dir():
                result.append(entry)
        return result

    for account in children(account_root):
        targets.append(account / "AddOns.txt")
        for realm in children(account):
            for character in children(realm):
                target = character / "AddOns.txt"
                if target.exists():
                    targets.append(target)
    for target in targets:
        _no_links(target)
    return targets


def _atomic_write(path: Path, data: bytes) -> None:
    _no_links(path)
    temporary = path.with_name(path.name + ".waa-" + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        _no_links(path)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _move_addon(source, target, expected):
    """Allow a brief Windows sharing conflict without replacing a changed directory."""
    for delay in (0.05, 0.15, None):
        try:
            os.replace(source, target)
            return
        except OSError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
        time.sleep(delay)
        _no_links(target)
        if target.exists() or _tree_digest(source) != expected:
            raise InstallerError("安装期间插件目录发生变化，已停止替换。")


def install_addon(client: ClientInstall | str | Path, *, source_dir: str | Path | None = None,
                  backup_root: str | Path | None = None) -> InstallResult:
    """Revalidate client, preserve backups, and roll back addon/settings on any failure."""
    verified = inspect_client(client.executable if isinstance(client, ClientInstall) else client)
    activation_deferred = False
    try:
        _ensure_game_closed(verified)
    except (InstallerError, OSError):
        activation_deferred = True

    def check_activation_safe():
        if not activation_deferred:
            try:
                _ensure_game_closed(verified)
            except (InstallerError, OSError):
                raise InstallerError("安装期间无法继续确认游戏已关闭，已停止并回滚。请重新安装；游戏运行时将只安装插件文件。") from None

    bundled_source = RESOURCE_ROOT / "addon" / ADDON_NAME
    source = Path(source_dir) if source_dir is not None else bundled_source
    target = verified.root / "Interface" / "AddOns" / ADDON_NAME
    backup_base = Path(backup_root) if backup_root is not None else verified.root / ".WoWAuctionAssist-backups"
    lock = verified.root / ".WoWAuctionAssist-install.lock"
    stage = verified.root / (".WoWAuctionAssist-stage-" + uuid.uuid4().hex)
    old = verified.root / (".WoWAuctionAssist-old-" + uuid.uuid4().hex)
    original_settings, changed_settings = {}, []
    backup = None
    locked = replaced = moved_old = False
    cleanup_warning = False
    try:
        for path in (source, target, backup_base, lock):
            _no_links(path)
        source_hashes = _tree_digest(source)
        toc = _read_limited(source / (ADDON_NAME + ".toc")).decode("utf-8-sig")
        load_files = addon_load_files(toc)
        metadata = dict(re.findall(r"(?m)^##\s*([^:\r\n]+):\s*([^\r\n]*)", toc))
        if (metadata.get("Interface", "").strip() != str(INTERFACE_VERSION)
                or metadata.get("Title", "").strip() != "和平"
                or metadata.get("Notes", "").strip() != "和平万岁"
                or ADDON_NAME + ".lua" not in load_files
                or ADDON_NAME + ".lua" not in source_hashes):
            raise InstallerError("内置插件资源不完整或版本不符，请重新下载完整发布包。")
        market_module = "AuctionMarket.lua"
        main_index = load_files.index(ADDON_NAME + ".lua")
        if market_module not in load_files[:main_index]:
            uses_market = (source.resolve() == bundled_source.resolve()
                           or market_module in source_hashes or market_module in load_files
                           or b"WAA_AuctionMarket.new" in _read_limited(source / (ADDON_NAME + ".lua")))
            if uses_market:
                raise InstallerError("全市场插件须在主模块之前加载，请保留原插件并重新获取完整源码。")
        for filename in load_files:
            if filename not in source_hashes:
                module = ADDON_MODULES.get(filename, "")
                raise InstallerError(f"内置{module}插件资源缺失，请保留原插件并重新获取完整源码。")
        # The backup and staging locations must never be inside the trees they preserve.
        resolved_backup = backup_base.resolve()
        if resolved_backup == target.resolve() or target.resolve() in resolved_backup.parents or resolved_backup == source.resolve() or source.resolve() in resolved_backup.parents:
            raise InstallerError("备份目录不能放在插件资源或已安装插件目录内。")
        settings = [] if activation_deferred else _settings_targets(verified.root)
        for setting in settings:
            before = _read_limited(setting) if setting.exists() else None
            after = _enable_bytes(before or b"")
            if before != after:
                original_settings[setting] = (before, after)
        old_hashes = _tree_digest(target) if target.exists() else None
        try:
            with lock.open("x", encoding="ascii") as stream:
                locked = True
                stream.write(str(os.getpid()))
        except FileExistsError as exc:
            raise InstallerError("另一个安装操作正在进行，或上次异常中断留下了安装锁；请先检查备份和安装状态。") from exc
        backup = backup_base / (datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8])
        backup.mkdir(parents=True, exist_ok=False)
        if old_hashes is not None:
            shutil.copytree(target, backup / ADDON_NAME)
            if _tree_digest(backup / ADDON_NAME) != old_hashes:
                raise InstallerError("旧插件备份回读不一致，未替换插件。")
        manifest = []
        for index, (setting, (before, after)) in enumerate(original_settings.items()):
            filename = "settings-" + str(index) + ".bin"
            if before is not None:
                (backup / filename).write_bytes(before)
                if _read_limited(backup / filename) != before:
                    raise InstallerError("配置备份回读不一致，未继续安装。")
            manifest.append({"path": str(setting.relative_to(verified.root)), "backup": filename if before is not None else None})
        (backup / "restore.json").write_text(json.dumps({"client": str(verified.root), "addon_existed": old_hashes is not None, "settings": manifest}, ensure_ascii=False, indent=2), encoding="utf-8")
        shutil.copytree(source, stage)
        if _tree_digest(stage) != source_hashes:
            raise InstallerError("插件暂存回读不一致，未替换插件。")
        check_activation_safe()
        _no_links(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if (_tree_digest(target) if target.exists() else None) != old_hashes:
            raise InstallerError("安装期间旧插件发生变化，已停止替换。")
        if target.exists():
            _move_addon(target, old, old_hashes)
            moved_old = True
        _move_addon(stage, target, source_hashes)
        replaced = True
        for setting, (before, after) in original_settings.items():
            check_activation_safe()
            if (_read_limited(setting) if setting.exists() else None) != before:
                raise InstallerError("安装期间插件启用设置发生变化，已停止并回滚。")
            changed_settings.append(setting)
            _atomic_write(setting, after)
            if _read_limited(setting) != after:
                raise InstallerError("插件启用设置回读不一致，已停止并回滚。")
        if _tree_digest(target) != source_hashes:
            raise InstallerError("已安装插件回读不一致，已停止并回滚。")
        check_activation_safe()
        # Transaction is complete. A failure to remove the redundant old copy must
        # never roll back the verified new addon from a partially removed directory.
        if moved_old:
            try:
                _no_links(old)
                shutil.rmtree(old)
            except (OSError, InstallerError):
                cleanup_warning = True
        first_login = not activation_deferred and not settings
        count = len(settings)
        upgrade_note = "旧版和平已自动备份并覆盖升级，原有设置和交易记录保留。" if old_hashes is not None else ""
        if activation_deferred:
            message = "插件文件已安装。" + upgrade_note + "已启用和平的，输入 /reload 重载界面即可加载新版；尚未启用的，请先在游戏插件列表勾选。若首次安装的新插件目录未被识别，请重启游戏。尚未修改正在使用的启用设置。"
        else:
            message = ("插件已安装。尚无账号配置；首次登录时请在角色选择界面的“插件”中确认勾选“和平”。"
                       if first_login else "插件已安装并已写入启用设置；下次进入角色选择界面可确认“和平”已勾选。")
            message += upgrade_note
        if cleanup_warning:
            message += " 多余的旧插件暂存副本未能清理，完整备份已保留，不影响本次安装。"
        return InstallResult(target, backup, count, first_login, message, activation_deferred)
    except Exception as exc:
        rollback_errors = []
        for setting in reversed(changed_settings):
            try:
                before, after = original_settings[setting]
                current = _read_limited(setting) if setting.exists() else None
                if current == before:
                    continue
                if current != after:
                    raise InstallerError("设置发生外部变化，已保留且未覆盖")
                if before is None:
                    _no_links(setting)
                    setting.unlink(missing_ok=True)
                else:
                    _atomic_write(setting, before)
                if (_read_limited(setting) if setting.exists() else None) != before:
                    raise InstallerError("设置回滚校验失败")
            except (OSError, InstallerError):
                rollback_errors.append("设置")
        try:
            if replaced:
                _no_links(target)
                shutil.rmtree(target)
            if moved_old and old.exists():
                _move_addon(old, target, old_hashes)
                if _tree_digest(target) != old_hashes:
                    raise InstallerError("插件回滚校验失败")
        except (OSError, InstallerError):
            rollback_errors.append("插件")
        if rollback_errors:
            raise InstallerError("安装失败且自动回滚未完整完成；原始备份已保留，请勿继续启动游戏，先检查安装备份。") from None
        if isinstance(exc, InstallerError):
            raise
        if isinstance(exc, PermissionError):
            raise InstallerError("游戏目录或备份目录没有写入权限；请关闭游戏并以具有该目录写权限的身份重试。原有数据已恢复。") from None
        raise InstallerError("安装失败，原有数据已恢复；请检查插件资源、磁盘空间和目录权限。") from None
    finally:
        if stage.exists():
            try:
                _no_links(stage)
                shutil.rmtree(stage)
            except (OSError, InstallerError):
                pass
        if locked:
            try:
                lock.unlink()
            except OSError:
                pass


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="无限 16001 客户端插件发现、安装与启用")
    commands = parser.add_subparsers(dest="command", required=True)
    discover = commands.add_parser("discover", help="只读发现所有符合版本的客户端")
    discover.add_argument("--hint", action="append", default=[])
    inspect = commands.add_parser("inspect", help="只读验证手动选择的客户端")
    inspect.add_argument("path")
    install = commands.add_parser("install", help="安装内置插件，并保留旧插件和启用设置备份")
    install.add_argument("path", help="明确指定 _forever_ 目录或 Wow.exe，不自动选择多个客户端")
    install.add_argument("--source-dir")
    install.add_argument("--backup-root")
    args = parser.parse_args(argv)
    try:
        if args.command == "discover":
            print(json.dumps([{"executable": str(client.executable), "interface": client.interface_version, "evidence": client.evidence} for client in discover_clients(args.hint)], ensure_ascii=False, indent=2))
        elif args.command == "inspect":
            client = inspect_client(args.path)
            print(json.dumps({"executable": str(client.executable), "interface": client.interface_version, "evidence": client.evidence}, ensure_ascii=False, indent=2))
        else:
            result = install_addon(args.path, source_dir=args.source_dir, backup_root=args.backup_root)
            print(result.message)
            print("备份目录：" + str(result.backup_path))
        return 0
    except InstallerError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
