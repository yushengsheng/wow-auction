"""Bounded, read-only discovery of this addon's framed telemetry. No raw dumps."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import math
import os
from pathlib import Path
import re
import struct
import time
import zlib


class MemoryBridgeError(RuntimeError):
    pass


class MemoryFramePending(MemoryBridgeError):
    """The current anchor is valid, but its next complete publication is pending."""


class MemoryAnchorInvalid(MemoryBridgeError):
    """A discovered string has no verifiable current anchor; never authorize it."""


MAGIC = b"WAA2_BEGIN|"
HEADER = re.compile(rb"WAA2_BEGIN\|([^|\r\n]{1,128})\|([0-9]{1,15})\|([0-9a-f]{0,32})\|([0-9]{1,7})\|([0-9a-f]{8})\n")
MAX_PAYLOAD = 1_000_000
MAX_FRAME = MAX_PAYLOAD + 512
CHUNK = 1024 * 1024
DISCOVERY_BYTES = 8 * 1024**3
DISCOVERY_SECONDS = 12.0
ANCHOR_FORMAT = 'WAA2_ANCHOR_4'
LAYOUT_BYTES = 32 * 1024


def decode_envelope(data: bytes, challenge: str | None = None):
    match = HEADER.match(data)
    if not match:
        return None
    session, sequence, nonce, length, checksum = match.groups()
    size = int(length)
    if not 0 < size <= MAX_PAYLOAD or (challenge is not None and nonce != challenge.encode("ascii")):
        return None
    end = match.end() + size
    trailer = b"\nWAA2_END|" + session + b"|" + sequence + b"|" + nonce
    if len(data) < end + len(trailer) or data[end:end + len(trailer)] != trailer:
        return None
    payload = data[match.end():end]
    if zlib.adler32(payload) & 0xffffffff != int(checksum, 16):
        return None
    try:
        text = payload.decode("utf-8")
        value = json.loads(text)
        telemetry = value["telemetry"]
        if (value["protocol"] != "WAA1" or value["version"] != "0.1.0"
                or value["session"] != session.decode("ascii") or type(value["seq"]) is not int
                or value["seq"] != int(sequence) or telemetry["frameSeq"] != value["seq"]
                or telemetry["challenge"] != nonce.decode("ascii")
                or type(telemetry["publishedAt"]) not in (int, float)):
            return None
        published = float(telemetry["publishedAt"])
        if not 0 <= published < 10**15:
            return None
        return {"text": text, "value": value, "size": end + len(trailer), "published": published}
    except (ValueError, KeyError, TypeError, UnicodeError, RecursionError, OverflowError):
        return None


class MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", wintypes.DWORD), ("RegionSize", ctypes.c_size_t),
                ("State", wintypes.DWORD), ("Protect", wintypes.DWORD), ("Type", wintypes.DWORD)]


class MemoryReader:
    """Only QUERY_INFORMATION|VM_READ; cache contains addresses, never memory bytes."""

    def __init__(self, pid: int, check_stop, cache_path: Path | None = None):
        self.pid, self.check_stop, self.cache_path = pid, check_stop, cache_path
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k = self.kernel32
        signatures = [
            (k.OpenProcess, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            (k.CloseHandle, [wintypes.HANDLE], wintypes.BOOL),
            (k.ReadProcessMemory, [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)], wintypes.BOOL),
            (k.VirtualQueryEx, [wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(MEMORY_BASIC_INFORMATION), ctypes.c_size_t], ctypes.c_size_t),
            (k.GetExitCodeProcess, [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            (k.GetProcessTimes, [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME)], wintypes.BOOL),
        ]
        for function, args, result in signatures:
            function.argtypes, function.restype = args, result
        self.handle = k.OpenProcess(0x0400 | 0x0010, False, pid)
        if not self.handle:
            raise MemoryBridgeError("无法以只读权限打开游戏进程，后台读取已停止")
        self.addresses = []
        self.regions = []
        self.anchor = None
        self.last_stats = {}
        creation, exit_time, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not k.GetProcessTimes(self.handle, ctypes.byref(creation), ctypes.byref(exit_time), ctypes.byref(kernel), ctypes.byref(user)):
            self.close()
            raise MemoryBridgeError("无法验证游戏进程实例")
        self.identity = f"{pid}:{creation.dwHighDateTime}:{creation.dwLowDateTime}"
        self._load_cache()

    def _load_cache(self):
        try:
            if not self.cache_path or not self.cache_path.exists() or self.cache_path.stat().st_size > 8192:
                return
            value = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or not isinstance(value.get("addresses", []), list) or not isinstance(value.get("regions", []), list):
                return
            if value.get("identity") == self.identity:
                self.addresses = [v for v in value.get("addresses", [])[:12] if type(v) is int and 0 < v < 2**63]
                self.regions = [(b, s) for entry in value.get("regions", [])[:4] if isinstance(entry, list) and len(entry) == 2 for b, s in [entry]
                                if type(b) is int and type(s) is int and 0 < b < 2**63 and 0 < s <= 2**40]
                if self._valid_layout(value.get('anchor')):
                    self.anchor = value['anchor']
        except (OSError, ValueError, TypeError):
            pass

    def _save_cache(self):
        if not self.cache_path:
            return
        now = time.monotonic()
        anchor = getattr(self, 'anchor', None)
        identity = (self.identity, tuple(sorted(anchor.items())) if anchor else None)
        if identity == getattr(self, '_saved_cache_identity', None) and now - getattr(self, '_saved_cache_at', 0) < 30:
            return
        try:
            temp = self.cache_path.with_name(self.cache_path.name + ".new")
            temp.write_text(json.dumps({"identity": self.identity, "addresses": self.addresses[:12], "regions": self.regions[:4],
                                       "anchor": getattr(self, 'anchor', None)}), encoding="utf-8")
            os.replace(temp, self.cache_path)
            self._saved_cache_identity, self._saved_cache_at = identity, now
            self.cache_writes = getattr(self, 'cache_writes', 0) + 1
        except OSError:
            pass  # Cache failure cannot change the verified snapshot or trade state.

    def alive(self):
        code = wintypes.DWORD()
        return bool(self.handle and self.kernel32.GetExitCodeProcess(self.handle, ctypes.byref(code)) and code.value == 259)

    def close(self):
        if self.handle:
            self.kernel32.CloseHandle(self.handle)
            self.handle = None

    def _query(self, address):
        info = MEMORY_BASIC_INFORMATION()
        if not self.kernel32.VirtualQueryEx(self.handle, address, ctypes.byref(info), ctypes.sizeof(info)):
            return None
        return info

    @staticmethod
    def _readable(info):
        return (info.State == 0x1000 and info.Type == 0x20000 and not info.Protect & 0x100
                and info.Protect & 0xff in {0x02, 0x04, 0x08, 0x20, 0x40, 0x80})

    def _read(self, address, size, budget):
        self.check_stop()
        if time.monotonic() >= budget["deadline"] or budget["bytes"] + size > budget["limit"]:
            raise MemoryBridgeError("静默读取达到本轮时间或字节上限，未采用旧快照")
        if not self.alive():
            raise MemoryBridgeError("游戏进程已退出，旧地址已失效")
        budget["bytes"] += size
        buf = ctypes.create_string_buffer(size)
        read = ctypes.c_size_t()
        ok = self.kernel32.ReadProcessMemory(self.handle, address, buf, size, ctypes.byref(read))
        if not ok or not read.value:
            return b""
        return buf.raw[:read.value]

    def _candidate(self, address, budget, challenge):
        info = self._query(address)
        if info is None or not self._readable(info):
            return None
        end = int(info.BaseAddress or 0) + info.RegionSize
        head = self._read(address, min(512, end - address), budget)
        match = HEADER.match(head)
        if not match or (challenge is not None and match.group(3) != challenge.encode("ascii")):
            return None
        size = int(match.group(4))
        if not 0 < size <= MAX_PAYLOAD:
            return None
        total = match.end() + size + len(b"\nWAA2_END|") + len(match.group(1)) + 1 + len(match.group(2)) + 1 + len(match.group(3))
        if address + total > end:
            return None
        first = self._read(address, total, budget)
        frame = decode_envelope(first, challenge)
        if frame is None or self._read(address, total, budget) != first:
            return None
        frame["address"], frame["region"] = address, (int(info.BaseAddress), int(info.RegionSize))
        return frame

    @staticmethod
    def _anchor_hint(frame):
        value = frame['value']
        hint = value.get('telemetry', {}).get('anchor')
        session = value.get('session')
        if (not isinstance(hint, dict) or hint.get('format') != ANCHOR_FORMAT or hint.get('slots') != 4
                or not isinstance(session, str) or not session.isascii() or not 1 <= len(session) <= 128
                or hint.get('beginMarker') != 'WAA2_SLOT_BEGIN|' + session
                or hint.get('endMarker') != 'WAA2_SLOT_END|' + session):
            return None
        text = hint.get('tableAddress')
        match = re.fullmatch(r'table:\s*(?:0x)?([0-9a-fA-F]{8,16})', text) if isinstance(text, str) else None
        address = int(match.group(1), 16) if match else 0
        return (address, session) if 0 < address < 2**47 else None

    @staticmethod
    def _valid_layout(layout):
        if not isinstance(layout, dict):
            return False
        ranges = {'table': (1, 2**47 - 1), 'array_offset': (0, 120), 'stride': (16, 64),
                  'value_offset': (0, 56), 'payload_offset': (16, 96), 'length_offset': (8, 88)}
        if any(type(layout.get(key)) is not int or not low <= layout[key] <= high for key, (low, high) in ranges.items()):
            return False
        session = layout.get('session')
        return (isinstance(session, str) and session.isascii() and 1 <= len(session) <= 128
                and layout['array_offset'] % 8 == 0 and layout['stride'] % 8 == 0
                and layout['value_offset'] % 8 == 0 and layout['value_offset'] + 8 <= layout['stride']
                and layout['length_offset'] % 4 == 0 and layout['length_offset'] + 8 <= layout['payload_offset'])

    def _private_read(self, address, size, budget):
        if not 0 < address < 2**47 or not 0 < size <= MAX_FRAME:
            return None
        info = self._query(address)
        if info is None or not self._readable(info) or address + size > int(info.BaseAddress or 0) + info.RegionSize:
            return None
        data = self._read(address, size, budget)
        return data if len(data) == size else None

    def _anchor_candidate(self, layout, budget, *, strict=False):
        if not self._valid_layout(layout):
            return None
        pointer_address = layout['table'] + layout['array_offset']
        pointer = self._private_read(pointer_address, 8, budget)
        if pointer is None:
            return None
        array = int.from_bytes(pointer, 'little')
        stride, offset = layout['stride'], layout['value_offset']
        slots = self._private_read(array, 4 * stride, budget)
        if slots is None:
            return None

        def unchanged():
            return (self._private_read(pointer_address, 8, budget) == pointer
                    and self._private_read(array, 4 * stride, budget) == slots)

        def invalid():
            # A publication can release an old payload before its reader finishes.
            if strict and not unchanged():
                raise MemoryFramePending('遥测锚点在双读期间变化，本轮未回退旧字符串')
            return None

        def slot_pointer(index):
            return int.from_bytes(slots[index * stride + offset:index * stride + offset + 8], 'little')
        sequence = struct.unpack_from('<d', slots, 2 * stride + offset)[0]
        if not math.isfinite(sequence) or not 1 <= sequence <= 2**53 or sequence != int(sequence):
            return invalid()
        payload_offset, length_offset = layout['payload_offset'], layout['length_offset']
        for index, prefix in ((0, 'WAA2_SLOT_BEGIN|'), (3, 'WAA2_SLOT_END|')):
            expected = (prefix + layout['session']).encode('ascii')
            data = self._private_read(slot_pointer(index), payload_offset + len(expected), budget)
            if (data is None or data[payload_offset:] != expected
                    or struct.unpack_from('<Q', data, length_offset)[0] != len(expected)):
                return invalid()
        body_pointer = slot_pointer(1)
        string_head = self._private_read(body_pointer, payload_offset, budget)
        if string_head is None:
            return invalid()
        string_length = struct.unpack_from('<Q', string_head, length_offset)[0]
        if not 0 < string_length <= MAX_FRAME:
            return invalid()
        frame = self._candidate(body_pointer + payload_offset, budget, None)
        if strict and frame is not None and frame['value']['seq'] != int(sequence):
            raise MemoryFramePending('遥测锚点正在发布新序号，本轮未回退旧字符串')
        if (frame is None or frame['size'] != string_length or frame['value']['seq'] != int(sequence)
                or frame['value']['session'] != layout['session'] or self._anchor_hint(frame) != (layout['table'], layout['session'])):
            return invalid()
        # A publish or GC move between slot and payload reads invalidates the whole observation.
        if not unchanged():
            if strict:
                raise MemoryFramePending('遥测锚点在双读期间变化，本轮未回退旧字符串')
            return None
        return frame

    def _learn_anchor(self, frame, budget):
        hint = self._anchor_hint(frame)
        if hint is None:
            return None
        table, session = hint
        probe = dict(budget, limit=min(budget['limit'], budget['bytes'] + LAYOUT_BYTES))
        candidates = []
        try:
            header = self._private_read(table, 128, probe)
            if header is None:
                return None
            array_cache, string_cache = {}, {}
            for array_offset in range(0, 128, 8):
                array = struct.unpack_from('<Q', header, array_offset)[0]
                if array not in array_cache:
                    array_cache[array] = self._private_read(array, 256, probe)
                slots = array_cache[array]
                if slots is None:
                    continue
                for stride in range(16, 65, 8):
                    for offset in range(0, stride - 7, 8):
                        sequence = struct.unpack_from('<d', slots, 2 * stride + offset)[0]
                        if not math.isfinite(sequence) or not frame['value']['seq'] <= sequence <= 2**53 or sequence != int(sequence):
                            continue
                        pointers = [struct.unpack_from('<Q', slots, index * stride + offset)[0] for index in (0, 3)]
                        heads = []
                        for pointer in pointers:
                            if pointer not in string_cache:
                                string_cache[pointer] = self._private_read(pointer, 256, probe)
                            heads.append(string_cache[pointer])
                        if any(head is None for head in heads):
                            continue
                        markers = [(prefix + session).encode('ascii') for prefix in ('WAA2_SLOT_BEGIN|', 'WAA2_SLOT_END|')]
                        for payload_offset in range(16, 97, 4):
                            if any(head[payload_offset:payload_offset + len(marker)] != marker for head, marker in zip(heads, markers)):
                                continue
                            for length_offset in range(8, payload_offset - 7, 4):
                                if any(struct.unpack_from('<Q', head, length_offset)[0] != len(marker) for head, marker in zip(heads, markers)):
                                    continue
                                candidates.append({'table': table, 'session': session, 'array_offset': array_offset,
                                    'stride': stride, 'value_offset': offset,
                                    'payload_offset': payload_offset, 'length_offset': length_offset})
            if len(candidates) != 1:
                return None
            # The complete string is checked under the caller's normal payload budget.
            budget['bytes'] = probe['bytes']
            return candidates[0] if self._anchor_candidate(candidates[0], budget) is not None else None
        finally:
            budget['bytes'] = max(budget['bytes'], probe['bytes'])

    def find(self, challenge=None, *, receiver_nonce=None, bootstrap_nonce=None, ack=None, closed=False, discover=False, cache_only=False, rebind=False, require_anchor=False, exclude_session=None, exclude_sessions=None, stale_sessions=None,
             minimum=None, ready=False, bootstrap=False, seconds=DISCOVERY_SECONDS, byte_limit=DISCOVERY_BYTES):
        excluded_sessions = set()

        def add_excluded(session):
            if not rebind or not isinstance(session, str) or not session.isascii() or not 1 <= len(session) <= 128:
                raise MemoryBridgeError('仅显式恢复发现允许排除已确认不再发布的旧会话')
            excluded_sessions.add(session)
            if len(excluded_sessions) > 32:
                raise MemoryBridgeError('单轮恢复最多排除 32 个旧会话')

        if exclude_session is not None:
            add_excluded(exclude_session)
        if exclude_sessions is not None:
            if not rebind or isinstance(exclude_sessions, (str, bytes)):
                raise MemoryBridgeError('仅显式恢复发现允许传入有限旧会话集合')
            try:
                for index, session in enumerate(exclude_sessions):
                    if index >= 32:
                        raise MemoryBridgeError('单轮恢复最多排除 32 个旧会话')
                    add_excluded(session)
            except TypeError:
                raise MemoryBridgeError('旧会话集合必须是有限可迭代对象') from None
        watermarks = {}
        if stale_sessions is not None:
            if not rebind or not isinstance(stale_sessions, dict) or len(stale_sessions) > 128:
                raise MemoryBridgeError('仅显式恢复发现允许传入最多 128 个旧会话水位')
            for session, mark in stale_sessions.items():
                if (not isinstance(session, str) or not session.isascii() or not 1 <= len(session) <= 128
                        or not isinstance(mark, (tuple, list)) or len(mark) != 2):
                    raise MemoryBridgeError('旧会话水位格式无效')
                sequence, published = mark
                if (type(sequence) is not int or not 1 <= sequence <= 2**53
                        or type(published) not in (int, float) or not 0 <= published < 10**15
                        or not math.isfinite(published)):
                    raise MemoryBridgeError('旧会话水位序号或发布时间无效')
                watermarks[session] = (sequence, published)
        start = time.monotonic()
        budget = {"deadline": start + seconds, "bytes": 0, "limit": byte_limit, "regions": 0}
        best = None
        visited = set()
        anchor_used = False
        read_status = 'read_error'
        progressive = (rebind and discover and require_anchor and not cache_only and minimum is None
                       and all(value is None for value in (challenge, receiver_nonce, bootstrap_nonce, ack)))
        progress = None

        def matches(frame):
            value, telemetry = frame["value"], frame["value"]["telemetry"]
            if excluded_sessions and (value['session'] in excluded_sessions or self._anchor_hint(frame) is None):
                return False
            mark = watermarks.get(value['session'])
            if mark is not None and (value['seq'] <= mark[0] or frame['published'] <= mark[1]):
                return False
            if challenge is not None and telemetry.get('challenge') != challenge:
                return False
            if receiver_nonce is not None and telemetry.get("receiverNonce") != receiver_nonce:
                return False
            if bootstrap_nonce is not None and telemetry.get("bootstrapNonce") != bootstrap_nonce:
                return False
            if ack is not None and value.get("ack") != ack:
                return False
            if closed and (telemetry.get("receiverReady") is True or telemetry.get("receiverNonce")):
                return False
            if minimum is not None:
                prior = minimum["value"]
                if (value["session"] != prior["session"] or value["seq"] <= prior["seq"]
                        or frame["published"] <= minimum["published"]):
                    return False
            return True

        def consider(address, frame=None):
            nonlocal best
            if address in visited:
                return None
            visited.add(address)
            frame = frame or self._candidate(address, budget, challenge)
            if frame is None or not matches(frame):
                return None
            value = frame['value']
            if best is None or (frame["published"], value["seq"]) > (best["published"], best["value"]["seq"]):
                best = frame
            return frame if challenge is not None or receiver_nonce is not None or bootstrap_nonce is not None or ack is not None or discover else None

        def finish(frame):
            nonlocal anchor_used, read_status
            hint = self._anchor_hint(frame)
            anchor = getattr(self, 'anchor', None)
            if hint is not None and (anchor is None or hint != (anchor['table'], anchor['session'])):
                self.anchor = None
                try:
                    self.anchor = self._learn_anchor(frame, budget)
                except MemoryBridgeError:
                    if progressive:
                        raise
                    pass
                if self.anchor is not None:
                    current = self._anchor_candidate(self.anchor, budget, strict=True)
                    if current is None or not matches(current):
                        raise MemoryBridgeError('新锚点当前状态已变化，未采用发现时的旧回执')
                    frame, anchor_used = current, True
            if require_anchor and not anchor_used:
                raise MemoryAnchorInvalid('尚未建立并读取当前锚点，未授权向接收器发送文字')
            self.addresses = [frame["address"]] + [v for v in self.addresses if v != frame["address"]][:11]
            self.regions = [frame["region"]] + [v for v in self.regions if v != frame["region"]][:3]
            if ready:
                telemetry = frame["value"]["telemetry"]
                if (telemetry.get("receiverReady") is not True or telemetry.get("uiBusy") is not False
                        or not telemetry.get("receiverNonce")
                        or telemetry.get("receiverNonce") == minimum["value"]["telemetry"].get("receiverNonce")):
                    raise MemoryBridgeError("最新遥测未确认本次接收器就绪，未使用较旧 Ready 副本")
            self.last_stats = {"bytes": budget["bytes"], "seconds": round(time.monotonic() - start, 3),
                               "regions": budget["regions"], "cached": bool(cached), "anchor": anchor_used}
            self._save_cache()
            read_status = 'ok'
            saved_progress = getattr(self, '_rebind_progress', None)
            if saved_progress and (minimum is not None or frame['value']['session'] not in saved_progress['key'][1]):
                self._rebind_progress = None
            return frame

        def finish_discovered(frame):
            nonlocal best
            try:
                return finish(frame)
            except MemoryAnchorInvalid:
                if not progressive:
                    raise
                # A complete but obsolete heap string cannot pin discovery forever.
                best = None
                return None

        cached = bool(self.addresses or self.regions)
        try:
            anchor = getattr(self, 'anchor', None)
            if anchor is not None:
                try:
                    frame = self._anchor_candidate(anchor, budget, strict=True)
                except MemoryBridgeError:
                    if not rebind:
                        raise
                    frame = None
                if frame is not None:
                    found = consider(frame['address'], frame)
                    if found is not None or best is frame:
                        anchor_used = True
                        return finish(frame)
                if not rebind:
                    if frame is not None:
                        raise MemoryFramePending('当前锚点有效，等待本次回执或新发布帧；未使用旧数据')
                    read_status = 'anchor_unavailable'
                    raise MemoryBridgeError('当前锚点尚未匹配本次回执，本轮未回退旧字符串')
                # An explicit reload discovery may bind only another session. A
                # valid or partially read current table never authorizes old Ready copies.
                excluded_sessions.add(anchor['session'])
            for address in tuple(self.addresses):
                found = consider(address)
                if found:
                    completed = finish_discovered(found)
                    if completed is not None:
                        return completed
            ranges = []
            for address in self.addresses:
                info = self._query(address)
                if info is not None and self._readable(info):
                    base = int(info.BaseAddress)
                    radius = CHUNK if cache_only else 4 * CHUNK
                    lo, hi = max(base, address - radius), min(base + info.RegionSize, address + radius)
                    ranges.append((lo, hi - lo))
            if cache_only:
                merged = []
                for base, size in sorted(ranges):
                    if merged and base <= merged[-1][0] + merged[-1][1]:
                        prior, length = merged[-1]
                        merged[-1] = (prior, max(prior + length, base + size) - prior)
                    else:
                        merged.append((base, size))
                # Search the newest hit's neighborhood first, even when regions overlap.
                newest = self.addresses[0] if self.addresses else 0
                ranges = sorted(merged, key=lambda pair: not pair[0] <= newest < pair[0] + pair[1])
            else:
                ranges.extend(self.regions)
            if progressive:
                key = (getattr(self, 'identity', None), tuple(sorted(excluded_sessions)), tuple(sorted(watermarks.items())))
                progress = getattr(self, '_rebind_progress', None)
                if not progress or progress['key'] != key:
                    # Preserve only positions, never remote bytes, across bounded attempts.
                    unique_ranges = list(dict.fromkeys(ranges))
                    progress = {'key': key, 'ranges': unique_ranges, 'range_index': 0,
                                'address': 0, 'pos': None, 'offset': 0}
                    self._rebind_progress = progress
                ranges = progress['ranges']
            seen_ranges = set()

            def scan(base, size):
                budget["regions"] += 1
                tail = b""
                pos = progress['pos'] if progress and progress['pos'] is not None else base
                while pos < base + size:
                    if progress is not None:
                        progress['pos'] = pos
                        # Overlap also works when the preceding chunk was read in another attempt.
                        read_at = max(base, pos - (len(MAGIC) - 1))
                        block = self._read(read_at, min(CHUNK, base + size - pos) + pos - read_at, budget)
                        combined, origin = block, read_at
                        offset = progress['offset']
                    else:
                        block = self._read(pos, min(CHUNK, base + size - pos), budget)
                        combined, origin = tail + block, pos - len(tail)
                        offset = 0
                    while True:
                        index = combined.find(MAGIC, offset)
                        if index < 0:
                            break
                        if progress is not None:
                            progress['offset'] = index
                        found = consider(origin + index)
                        if found:
                            if not progressive:
                                return found
                            completed = finish_discovered(found)
                            if completed is not None:
                                return completed
                        offset = index + len(MAGIC)
                        if progress is not None:
                            progress['offset'] = offset
                    tail = combined[-(len(MAGIC) - 1):] if block else b""
                    pos += CHUNK
                    if progress is not None:
                        progress['pos'], progress['offset'] = pos, 0
                return None

            for range_index, (base, size) in enumerate(ranges):
                if progress is not None and range_index < progress['range_index']:
                    seen_ranges.add((base, size))
                    continue
                if (base, size) in seen_ranges:
                    continue
                seen_ranges.add((base, size))
                found = scan(base, size)
                if found:
                    return found if progressive else finish(found)
                if best is not None and challenge is None and not bootstrap:
                    return finish(best)
                if progress is not None:
                    progress['range_index'], progress['pos'], progress['offset'] = range_index + 1, None, 0
            if cache_only:
                raise MemoryBridgeError("缓存附近尚无本次精确回执，等待游戏发布新帧")
            address = progress['address'] if progress is not None else 0
            while address < 0x7fffffffffff:
                self.check_stop()
                if time.monotonic() >= budget["deadline"]:
                    raise MemoryBridgeError("完整初始扫描未在时限内完成，未采用不完整基线")
                info = self._query(address)
                if info is None or not info.RegionSize:
                    break
                base, size = int(info.BaseAddress or 0), int(info.RegionSize)
                address = base + size
                if self._readable(info) and (base, size) not in seen_ranges:
                    found = scan(base, size)
                    if found:
                        return found if progressive else finish(found)
                if progress is not None:
                    progress['address'], progress['pos'], progress['offset'] = address, None, 0
            if progress is not None:
                # The complete address space was inspected; a later attempt starts a new pass.
                self._rebind_progress = None
            if best is not None:
                return finish(best)
        except MemoryBridgeError as exc:
            if isinstance(exc, MemoryFramePending):
                read_status = 'frame_pending'
            if (best is not None and challenge is None and not ready and not bootstrap
                    and getattr(self, 'anchor', None) is None and not require_anchor):
                return finish(best)
            raise
        finally:
            self.last_stats = {"bytes": budget["bytes"], "seconds": round(time.monotonic() - start, 3),
                               "regions": budget["regions"], "cached": bool(cached), "anchor": anchor_used,
                               "status": read_status, "cache_writes": getattr(self, 'cache_writes', 0)}
        raise MemoryBridgeError("在本轮有界读取中未找到匹配的新插件快照")
