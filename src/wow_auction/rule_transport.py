"""Bounded packets for atomic rule/state transfers over the existing WAA1 channel."""
from __future__ import annotations

import uuid
import zlib

MAX_COMMAND = 8192
PAGE_SIZE = 32
ROW_FIELDS = {"CONFIG": 5, "RECOVER": 21, "GUARDIANRESTORE": 22}


def wire_chunks(wire, session, revision, *, transfer=None):
    """Yield bounded commands; only the final packet uses the original request ID."""
    fields = wire.split("|")
    kind = fields[2]
    position = ROW_FIELDS[kind]
    records, fields[position] = fields[position], ""
    header = "|".join(fields)
    if not wire.isascii():
        raise ValueError("批量规则传输仅支持ASCII协议")
    transfer = transfer or uuid.uuid4().hex
    first = f"WAA1|{uuid.uuid4().hex}|BULKBEGIN|{transfer}|{kind}|{session}|{revision}|{header.encode('ascii').hex()}"
    if len(first) > MAX_COMMAND:
        raise ValueError("批量协议固定字段超过传输范围")
    yield first
    # Hex removes delimiter ambiguity, including empty records and legacy fields.
    sequence = 0
    for start in range(0, len(records), 3900):
        sequence += 1
        packet = f"WAA1|{uuid.uuid4().hex}|BULKPART|{transfer}|{sequence}|{records[start:start + 3900].encode('ascii').hex()}"
        if len(packet) > MAX_COMMAND:
            raise ValueError("批量协议分块超过传输范围")
        yield packet
    count = len(records.split(";")) if records else 0
    checksum = f"{zlib.adler32(records.encode('ascii')) & 0xffffffff:08x}"
    yield f"WAA1|{fields[1]}|BULKCOMMIT|{transfer}|{sequence}|{count}|{checksum}"


def parse_page(value, parse_item, parse_guardian):
    if not isinstance(value, dict) or not value:
        return None
    token, offset, total = value.get("token"), value.get("offset"), value.get("total")
    if (not isinstance(token, str) or not token or len(token) > 64
            or type(offset) is not int or type(total) is not int or not 0 <= offset <= total):
        raise ValueError("完整状态分页身份或偏移无效")
    rows = value.get("items")
    if not isinstance(rows, list) or len(rows) != min(PAGE_SIZE, total - offset):
        raise ValueError("完整状态分页条数不匹配")
    result = {"token": token, "offset": offset, "total": total,
              "items": [parse_item(row) for row in rows]}
    if len({row["id"] for row in result["items"]}) != len(rows):
        raise ValueError("完整状态分页物品重复")
    if offset == 0:
        base = value.get("base")
        if not isinstance(base, dict):
            raise ValueError("完整状态分页缺少冻结基线")
        result["base"] = base
    result["guardian"] = parse_guardian(value.get("guardian"))
    return result
