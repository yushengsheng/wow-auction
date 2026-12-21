"""Guardian checkpoint schema, run identity, wire format and durable storage.

This module can validate a snapshot without importing the Windows launcher.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re

from wow_auction.config import trade_signature
from wow_auction.inventory import snapshot_market_scope
from wow_auction.storage.atomic_file import write_atomic


class GuardianError(ValueError):
    pass


def number(value, high=10**15):
    if type(value) is not int or not 0 <= value <= high:
        raise GuardianError("游戏守护计数或进度无效，原检查点已保留")
    return value


def token(value, limit=128, empty=False):
    if (not isinstance(value, str) or len(value) > limit or not value.isascii()
            or not empty and not value or any(not (c.isalnum() or c in "_:-.") for c in value)):
        raise GuardianError("游戏守护身份无效")
    return value


def parse_guardian(value):
    if value is None:
        return None
    if not isinstance(value, dict) or value.get("version") != 2 or type(value.get("version")) is not int:
        raise GuardianError("游戏插件尚未提供完整的守护检查点")
    result = {"version": 2, "identity": token(value.get("identity"), 128)}
    result["progressRevision"] = number(value.get("progressRevision"), 2**53-1)
    if not result["progressRevision"]:
        raise GuardianError("守护进度版本尚未完整就绪")
    if not result["identity"].startswith("Player-"):
        raise GuardianError("守护检查点缺少准确角色标记")
    for key in ("spentBase", "buyCountBase", "cursorItemId", "runNumber"):
        result[key] = number(value.get(key), 10_000_000 if key == "cursorItemId" else 2**53-1 if key == "runNumber" else 10**15)
    for key in ("cursorBought", "cursorSold", "cycleComplete"):
        if type(value.get(key)) is not bool:
            raise GuardianError("守护检查点状态未完整就绪")
        result[key] = value[key]
    rows = value.get("rows")
    if not isinstance(rows, list):
        raise GuardianError("守护物品进度超过范围")
    result["rows"], seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise GuardianError("守护物品进度无效")
        item_id = number(row.get("id"), 10_000_000)
        if not item_id or item_id in seen:
            raise GuardianError("守护物品身份重复或无效")
        seen.add(item_id)
        entry = {"id": item_id, "boughtBase": number(row.get("boughtBase"), 10**12),
                 "postCycle": number(row.get("postCycle"), 2**53-1)}
        if "bought" in row or "sold" in row:
            entry.update(bought=number(row.get("bought")), sold=number(row.get("sold")),
                         name=str(row.get("name", ""))[:240])
            if entry["bought"] < entry["boughtBase"]:
                raise GuardianError("守护物品累计数低于本轮起点")
            if "owned" in row:
                entry["owned"] = number(row["owned"])
        result["rows"].append(entry)
    if "complete" in value:
        if type(value["complete"]) is not bool:
            raise GuardianError("守护完整状态标志无效")
        result["complete"] = value["complete"]
    return result


def trade_signature_matches(saved, config):
    if saved == trade_signature(config):
        return True
    # An old checkpoint is accepted only after exact validation of its old inputs.
    legacy = [config.interval, config.interval_max, config.budget, config.rule_wires]
    item_range = (config.item_interval_min, config.item_interval_max)
    if item_range != (1, 3):
        legacy.extend(item_range)
    return saved == hashlib.sha256(json.dumps(legacy, separators=(",", ":")).encode("ascii")).hexdigest()


def matches_run(saved, run_id, generation, config):
    return bool(saved and run_id and saved.get("runId") == run_id and saved.get("generation") == generation
                and trade_signature_matches(saved.get("config"), config))


def covers_rules(saved, config):
    return bool(saved and saved.get("complete") is not False
                and {row["id"] for row in saved.get("rows", [])} == {rule.itemId for rule in config.rules})


def matches_process(saved, identity):
    process = (saved or {}).get("process") or {}
    return (identity is not None and process.get("pid") == identity.pid
            and process.get("creation") == identity.creation_time
            and os.path.normcase(process.get("path", "")) == os.path.normcase(identity.path))


def with_confirmed_counters(saved, ledger):
    """Advance only cumulative amounts. The original run baselines stay fixed."""
    scope = ledger.counter_state({"runId": saved["runId"], "runStartRequest": saved["startRequest"]})
    return dict(saved, spent=max(saved["spent"], scope["spent"]), buyCount=max(saved["buyCount"], scope["buyCount"]),
                rows=[dict(row, bought=max(row["bought"], scope["bought"].get(str(row["id"]), 0)))
                      for row in saved["rows"]])


def verify_guardian_scope(snapshot, saved):
    # UI inventory may be retained from a different character while the new one loads.
    identity, market = snapshot_market_scope(snapshot)
    meta = snapshot.get("guardian") or {}
    if (identity != saved["identity"] or market != saved["marketKey"]
            or snapshot.get("inventoryIdentity") not in (None, "", identity)
            or meta.get("identity", identity) != identity):
        raise GuardianError("当前角色或市场尚未匹配原轮，等待核验")


def checkpoint(snapshot, config, ledger, *, allow_paused=False, process=None):
    meta = parse_guardian(snapshot.get("guardian"))
    if (meta is None or not meta.get("complete", True) or not snapshot.get("runId") or not snapshot.get("runStartRequest")
            or not snapshot.get("runActive") or snapshot.get("runPaused") and not allow_paused):
        return None
    identity, market = snapshot_market_scope(snapshot)
    if snapshot.get("inventoryStale") and not (identity and market):
        return None
    if identity != meta["identity"] or not isinstance(market, str) or not 0 < len(market) <= 512:
        raise GuardianError("守护检查点角色或市场身份未就绪")
    rows = {row["id"]: row for row in snapshot["items"]}
    if snapshot.get("stateComplete") is False:
        if not meta.get("complete"):
            return None
        for row in meta["rows"]:
            if "bought" in row:
                rows.setdefault(row["id"], row)
    configured = {rule.itemId for rule in config.rules}
    if configured != {row["id"] for row in meta["rows"]} or not configured <= rows.keys():
        raise GuardianError("守护检查点与本轮物品配置不一致")
    scope = ledger.state.get("counterScope")
    if scope and (scope["runId"] != snapshot["runId"] or scope["startRequest"] != snapshot["runStartRequest"]):
        raise GuardianError("守护检查点尚未绑定原本轮计数")
    high = scope or ledger.state
    result = dict(meta, runId=token(snapshot["runId"]), startRequest=token(snapshot["runStartRequest"], 64),
        sourceSession=token(snapshot["session"]), config=trade_signature(config), marketKey=market,
        spent=max(number(snapshot["spent"]), number(high["spent"])),
        buyCount=max(number(snapshot["buyCount"]), number(high["buyCount"])),
        cycleId=number(snapshot["cycleId"], 2**53-1), cycleDelay=number(snapshot["scanInterval"], 86400),
        cycleNextAt=number(snapshot["nextScanAt"], 2**53-1), names={}, rows=[])
    for row in meta["rows"]:
        item = rows[row["id"]]
        result["rows"].append({"id": row["id"], "postCycle": row["postCycle"], "boughtBase": row["boughtBase"],
            "bought": max(number(item["bought"]), number(high["bought"].get(str(row["id"]), 0))),
            "sold": number(item["sold"])})
        result["names"][str(row["id"])] = str(item.get("name", ""))[:240]
    if result["spentBase"] > result["spent"] or result["buyCountBase"] > result["buyCount"]:
        raise GuardianError("守护检查点本轮基线超过累计计数")
    if any(row["boughtBase"] > row["bought"] for row in result["rows"]):
        raise GuardianError("守护物品本轮基线超过累计计数")
    if process is not None:
        result["process"] = {"pid": process.pid, "creation": process.creation_time, "path": process.path}
    return result


def restore_command(request, current, saved, config_ack):
    revision = number(saved.get("progressRevision"), 2**53-1)
    if not revision:
        raise GuardianError("守护进度版本尚未完整就绪")
    verify_guardian_scope(current, saved)
    rows = ";".join(
        ",".join(str(row[key]) for key in ("id", "bought", "sold", "boughtBase", "postCycle"))
        for row in saved["rows"])
    values = ["WAA1", token(request, 64), "GUARDIANRESTORE", token(current["session"]),
        token(current.get("runId", ""), empty=True), token(saved["identity"]), token(saved["runId"]),
        token(saved["startRequest"], 64), token(config_ack, 64), saved["spent"], saved["buyCount"],
        saved["spentBase"], saved["buyCountBase"], saved["cursorItemId"], int(saved["cursorBought"]),
        int(saved["cursorSold"]), saved["cycleId"], saved["cycleDelay"], saved["cycleNextAt"],
        int(saved["cycleComplete"]), saved["runNumber"], revision, rows]
    wire = "|".join(map(str, values))
    if not wire.isascii():
        raise GuardianError("守护恢复请求超过传输范围")
    return wire


def resumed_run_matches(current, saved, session):
    return (current["session"] == session and current["runId"] == saved["runId"]
            and current["runStartRequest"] == saved["startRequest"] and current.get("runActive")
            and not current.get("runPaused") and current["running"] and not current["error"])


def verify_held_progress(current, saved):
    meta = parse_guardian(current.get("guardian"))
    if (not current.get("runActive") or meta is None
            or any(meta[key] != saved[key] for key in ("spentBase", "buyCountBase", "runNumber"))
            or meta["progressRevision"] < saved["progressRevision"]
            or {row["id"]: row["boughtBase"] for row in meta["rows"]}
            != {row["id"]: row["boughtBase"] for row in saved["rows"]}):
        raise GuardianError("重启后原本轮基线或进度未匹配，未回退或继续交易")


def verify_restore_receipt(current, saved, restore):
    request = restore["request"]
    receipt = current.get("guardianRestore") or {}
    verify_guardian_scope(current, saved)
    if (current["session"] != restore["session"] or current.get("configAck") != restore["configAck"]
            or current["runId"] != saved["runId"] or current["runStartRequest"] != saved["startRequest"]
            or not current.get("runActive") or current.get("runPaused")
            or not restore.get("confirmed") and current["ack"] != request
            or receipt.get("request") != request
            or receipt.get("session") != current["session"] or receipt.get("runId") != saved["runId"]
            or receipt.get("startRequest") != saved["startRequest"] or current["error"]):
        raise GuardianError("守护检查点恢复回执未确认，未启动新轮或交易")


def can_retry_restore(restore, current):
    # Guardian.restore deduplicates the identical request and payload. Never
    # replay RESUME or an order, or overwrite another session's progress.
    return (not restore.get("confirmed") and current["ack"] != restore["request"]
            and not current.get("guardianRestore") and not current.get("runPaused")
            and not current.get("transaction") and not current.get("pendingTx")
            and current["session"] == restore["session"] and current.get("configAck") == restore["configAck"]
            and (current["runId"], current["runStartRequest"]) == restore["priorRun"])


class GuardianStore:
    def __init__(self, path):
        self.path = Path(path)
        self.state = {"version": 1, "lastDaily": "", "checkpoint": None, "launcher": ""}
        if self.path.exists():
            try:
                saved = json.loads(self.path.read_text(encoding="utf-8"))
                payload = saved["payload"]
                if (not isinstance(payload, dict) or set(payload) != set(self.state)
                        or type(payload["version"]) is not int or payload["version"] != 1):
                    raise ValueError()
                digest = hashlib.sha256(self._encoded(payload)).hexdigest()
                if saved["sha256"] != digest:
                    raise ValueError()
                if not isinstance(payload["lastDaily"], str) or payload["lastDaily"] and not re.fullmatch(r"\d{4}-\d\d-\d\d", payload["lastDaily"]):
                    raise ValueError()
                if not isinstance(payload["launcher"], str) or payload["checkpoint"] is not None and not isinstance(payload["checkpoint"], dict):
                    raise ValueError()
                self.state = payload
            except (OSError, UnicodeError, ValueError, TypeError, KeyError):
                raise GuardianError("游戏守护记录无效，原文件已保留；未执行重启") from None

    @staticmethod
    def _encoded(value):
        return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("ascii")

    def update(self, **changes):
        if all(key in self.state and self.state[key] == value for key, value in changes.items()):
            return
        # Hash and write the same canonical bytes. Decode them once to retain
        # exactly the persisted state without aliasing the caller's mutable rows.
        data = self._encoded({**self.state, **changes})
        value = json.loads(data)
        digest = hashlib.sha256(data).hexdigest().encode("ascii")
        try:
            write_atomic(self.path, b'{"payload":' + data + b',"sha256":"' + digest + b'"}')
        except OSError:
            raise GuardianError("无法可靠保存守护检查点，未提交后续操作") from None
        self.state = value
