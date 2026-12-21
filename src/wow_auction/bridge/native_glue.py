"""Read-only character selection controls in the verified Infinite client."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import mmap
import os
from pathlib import Path
import re
import struct
import time
from typing import NamedTuple

from wow_auction.bridge.memory_bridge import MemoryBridgeError


class GlueUnavailable(MemoryBridgeError):
    pass


class GlueLayout(NamedTuple):
    lua_state: int
    visible: int
    enabled: int


def _unique(values):
    choices = set(values)
    if len(choices) != 1:
        raise GlueUnavailable("无法唯一核验角色选择控件，未发送进入按键")
    return choices.pop()


def _relative(code, start, displacement):
    return start + displacement + 4 + struct.unpack_from("<i", code, displacement)[0]


def _sections(image, size):
    pe = struct.unpack_from("<I", image, 60)[0]
    machine, count = struct.unpack_from("<HH", image, pe + 4)
    optional = struct.unpack_from("<H", image, pe + 20)[0]
    if (image[:2] != b"MZ" or image[pe:pe+4] != b"PE\0\0" or machine != 0x8664
            or count > 96 or optional < 64 or struct.unpack_from("<H", image, pe + 24)[0] != 0x20B
            or struct.unpack_from("<I", image, pe + 80)[0] != size):
        raise GlueUnavailable("游戏模块与磁盘映像不匹配")
    sections = {}
    for i in range(count):
        name, length, rva, raw, offset = struct.unpack_from("<8sIIII", image, pe + 24 + optional + 40*i)
        name = name.rstrip(b"\0")
        if name in (b".text", b".rdata", b".data"):
            if name in sections or not length or rva + length > size or offset + raw > len(image):
                raise GlueUnavailable("游戏模块区段范围无效")
            sections[name] = (rva, length, offset, raw)
    if len(sections) != 3:
        raise GlueUnavailable("无法识别游戏模块区段")
    return struct.unpack_from("<Q", image, pe + 48)[0], sections


def _resolve_layout(image, base, size, read):
    """Resolve named UI bindings once per process. Never search the private heap."""
    preferred, sections = _sections(image, size)
    text, length, _, _ = sections[b".text"]
    strings, _, string_file, string_size = sections[b".rdata"]
    data, data_size, data_file, raw_size = sections[b".data"]

    def symbol(name):
        key = b"\0" + name + b"\0"
        offset = image.find(key, string_file, string_file + string_size)
        if offset < 0 or image.find(key, offset + 1, string_file + string_size) >= 0:
            raise GlueUnavailable("未找到唯一的角色界面名称")
        rva = strings + offset + 1 - string_file
        if read(rva, len(name) + 1) != name + b"\0":
            raise GlueUnavailable("界面名称与运行中的游戏不匹配")
        return rva

    def methods(name):
        key = symbol(name)
        pointer = struct.pack("<Q", preferred + key)
        start, end = data_file, data_file + raw_size
        while (offset := image.find(pointer, start, end)) >= 0:
            start = offset + 8
            if offset + 16 > end:
                break
            handler = struct.unpack_from("<Q", image, offset + 8)[0] - preferred
            if not text <= handler <= text + length - 256:
                continue
            if read(data + offset - data_file, 16) == struct.pack("<QQ", base + key, base + handler):
                yield handler, read(handler, 256)

    def field(name, pattern):
        offsets = (struct.unpack("<I", m[1])[0] for _, code in methods(name)
                   for m in re.finditer(pattern, code, re.S))
        return _unique(offset for offset in offsets if 0 < offset < 4096)

    # IsShown can remain set while a parent hides the button. IsVisible
    # accounts for the whole frame hierarchy, including during loading.
    visible = field(b"IsVisible", rb"\x8b\x83(.{4})\xd1\xe8\x40\x22\xc7")
    enabled = field(b"IsEnabled", rb"\xf6\x83(.{4})\x0f\x0f\x95")
    parent = symbol(b"GlueParent")
    # The GlueParent lookup loads its Lua state and the named field together.
    candidates = set()
    chunk = 1024 * 1024
    for start in range(text, text + length, chunk):
        block = read(start, min(chunk + 13, text + length - start))
        for match in re.finditer(rb"[\x48\x4c]\x8b[\x05\x0d\x15\x1d\x25\x2d\x35\x3d].{4}\x48\x8d\x15", block, re.S):
            pos = match.start()
            if pos + 14 <= len(block) and _relative(block, start, pos + 10) == parent:
                candidates.add(_relative(block, start, pos + 3))
    state = _unique(candidates)
    if visible == enabled or not data <= state <= data + data_size - 8 or state % 8:
        raise GlueUnavailable("原生界面绑定位置未通过检查")
    return GlueLayout(state, visible, enabled)


class ModuleEntry(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("th32ModuleID", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("GlblcntUsage", wintypes.DWORD),
        ("ProccntUsage", wintypes.DWORD), ("modBaseAddr", ctypes.c_void_p),
        ("modBaseSize", wintypes.DWORD), ("hModule", wintypes.HMODULE),
        ("szModule", wintypes.WCHAR * 256), ("szExePath", wintypes.WCHAR * 260)]


def lua_hash(text: bytes):
    value, step = len(text), (len(text) >> 5) + 1
    for index in range(len(text), step - 1, -step):
        value = (value ^ ((value << 5) + (value >> 2) + text[index - 1])) & 0xFFFFFFFF
    return value


class NativeGlueReader:
    def __init__(self, reader, executable):
        self.reader = reader
        path = Path(executable)
        kernel = reader.kernel32
        for function, args, result in (
            (kernel.CreateToolhelp32Snapshot, [wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
            (kernel.Module32FirstW, [wintypes.HANDLE, ctypes.POINTER(ModuleEntry)], wintypes.BOOL),
            (kernel.Module32NextW, [wintypes.HANDLE, ctypes.POINTER(ModuleEntry)], wintypes.BOOL),
        ):
            function.argtypes, function.restype = args, result
        handle = kernel.CreateToolhelp32Snapshot(0x18, reader.pid)
        if handle == ctypes.c_void_p(-1).value:
            raise GlueUnavailable("无法核验客户端原生模块")
        try:
            entry = ModuleEntry(dwSize=ctypes.sizeof(ModuleEntry))
            found = kernel.Module32FirstW(handle, ctypes.byref(entry))
            while found:
                if os.path.normcase(os.path.realpath(entry.szExePath)) == os.path.normcase(str(path.resolve())):
                    self.base, self.size = entry.modBaseAddr, entry.modBaseSize
                    break
                found = kernel.Module32NextW(handle, ctypes.byref(entry))
            else:
                raise GlueUnavailable("指定游戏模块未匹配，未读取其他程序")
        finally:
            kernel.CloseHandle(handle)
        self.budget = {"deadline": time.monotonic() + 5, "limit": 128 * 1024**2, "bytes": 0}
        try:
            with path.open("rb") as source, mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as image:
                self.layout = _resolve_layout(image, self.base, self.size, self._module_read)
        except (struct.error, ValueError, OverflowError) as exc:
            raise GlueUnavailable("无法核验当前游戏界面布局，未发送进入按键") from exc

    def _module_read(self, offset, size):
        if offset < 0 or offset + size > self.size or not 0 < size <= 1024 * 1024 + 13:
            raise GlueUnavailable("界面绑定超出游戏模块")
        result = self.reader._read(self.base + offset, size, self.budget)
        if len(result) != size:
            raise GlueUnavailable("界面绑定尚未完整加载")
        return result

    def _read(self, address, size):
        if not 0x10000 <= address < 2**47 or not 0 < size <= 4096:
            raise GlueUnavailable("原生界面字段地址无效")
        data = self.reader._read(address, size, self.budget)
        if len(data) != size:
            raise GlueUnavailable("原生界面字段尚未完整就绪")
        return data

    def _global(self, offset, size):
        if not 0 <= offset <= self.size - size:
            raise GlueUnavailable("原生界面字段超出当前模块")
        return self._read(self.base + offset, size)

    def _u64(self, address):
        return struct.unpack("<Q", self._read(address, 8))[0]

    def _field(self, table, name):
        key = name.encode("ascii") if isinstance(name, str) else None
        header = self._read(table, 48)
        if header[0x10] != 5 or header[0x13] > 18:
            raise GlueUnavailable("原生界面表结构未匹配")
        count = 1 << header[0x13]
        nodes = struct.unpack_from("<Q", header, 0x28)[0]
        address = nodes + ((lua_hash(key) if key is not None else 0) & (count - 1)) * 56
        visited = set()
        for _ in range(64):
            if address in visited or not nodes <= address < nodes + count * 56 or (address - nodes) % 56:
                raise GlueUnavailable("原生界面字段链无效")
            visited.add(address)
            node = self._read(address, 56)
            matches = key is None and node[0x20] == 3 and struct.unpack_from("<d", node, 0x18)[0] == 0
            if key is not None and node[0x20] == 4:
                pointer = struct.unpack_from("<Q", node, 0x18)[0]
                text = self._read(pointer, 32)
                if (text[0x10] == 4 and struct.unpack_from("<Q", text, 0x18)[0] == len(key)
                        and self._read(pointer + 32, len(key)) == key):
                    matches = True
            if matches:
                if self._read(table, 48) != header or self._read(address, 56) != node:
                    raise GlueUnavailable("原生界面字段正在变化")
                return node[:24]
            address = struct.unpack_from("<Q", node, 0x30)[0]
            if not address:
                if self._read(table, 48) != header:
                    raise GlueUnavailable("原生界面表正在变化")
                return bytes(24)
        raise GlueUnavailable("原生界面字段达到读取上限")

    def _table(self, value):
        if value[8] != 5:
            raise GlueUnavailable("原生界面对象尚未就绪")
        return struct.unpack_from("<Q", value)[0]

    def _frame(self, globals_table, name):
        value = self._field(globals_table, name)
        if value[8] == 0:
            return None
        handle = self._field(self._table(value), 0)
        if handle[8] != 2:
            raise GlueUnavailable("原生界面控件句柄未匹配")
        pointer = struct.unpack_from("<Q", handle)[0]
        flags = struct.unpack("<H", self._read(pointer + 0x10, 2))[0]
        if not flags & 0x20 or flags & 8:
            raise GlueUnavailable("原生界面控件尚未有效")
        return pointer

    def _visible(self, frame):
        return bool(frame is not None and self._read(frame + self.layout.visible, 1)[0] & 2)

    def _modal(self, globals_table):
        parent = self._field(globals_table, "GlueParent")
        if parent[8] == 5 and self._field(self._table(parent), "secondaryScreen")[8] != 0:
            return True
        return any(self._visible(self._frame(globals_table, name)) for name in (
            "GlueDialog", "CharacterDeleteDialog", "GlueMenuFrame", "AccountStoreFrame",
            "CharSelectServicesFlowFrame", "AccountReactivationInProgressDialog",
            "GoldReactivateConfirmationDialog", "TokenReactivateConfirmationDialog",
            "StaticPopup1", "StaticPopup2", "StaticPopup3", "StaticPopup4"))

    def _observe(self):
        state = struct.unpack("<Q", self._global(self.layout.lua_state, 8))[0]
        globals_table = self._table(self._read(state + 0x90, 24))
        button = self._frame(globals_table, "CharSelectEnterWorldButton")
        visible = self._visible(button)
        enabled = visible and bool(self._read(button + self.layout.enabled, 1)[0] & 15)
        # A modal can receive Return even when the button behind it is enabled.
        modal = enabled and self._modal(globals_table)
        return {"enterVisible": visible, "enterEnabled": enabled, "modal": modal,
                "canEnter": enabled and not modal}

    def snapshot(self):
        self.budget = {"deadline": time.monotonic() + .75, "limit": 256 * 1024, "bytes": 0}
        first = self._observe()
        if first != self._observe():
            raise GlueUnavailable("原生界面正在切换，未发送进入按键")
        return first
