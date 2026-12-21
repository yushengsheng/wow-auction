"""Short, read-only descriptions for the live activity line."""
from wow_auction.ui.status_style import RUNNING, WAITING


ACTIVE_STAGE_TEXT = {"search": "查价中", "quote": "查价中", "buy": "购买中", "sell": "挂单中",
                     "cancel": "撤单中", "confirm": "数据确认中"}
WAIT_STAGE_TEXT = {"wait_ah": "等待拍卖行", "wait_api": "等待接口就绪", "throttled": "限流休息中"}
MARKET_STAGES = {"queued": "等待采集全市场行情", "scanning": "正在获取全市场行情",
                 "transferring": "正在接收全市场行情", "saving": "正在保存行情", "releasing": "行情采集收尾中"}


def auction_activity(snapshot, names):
    execution = snapshot.get("execution") or {}
    stage = execution.get("stage")
    transaction = (snapshot.get("pendingTx") or {}) if stage == "confirm" else {}
    item_id = transaction.get("itemId") or execution.get("itemId")
    if not item_id:
        return "", WAITING
    item = names.get(item_id) or f"物品 {item_id}"
    if stage in ACTIVE_STAGE_TEXT:
        action = {"buy": "确认购买中", "sell": "确认挂单中", "cancel": "确认撤单中"}.get(
            transaction.get("kind"), ACTIVE_STAGE_TEXT[stage])
        return f"{item} · {action}", RUNNING
    if stage == "interval":
        # The cursor still points at the previous item during the interval.
        return f"{item} · 等待下一项", WAITING
    if stage in WAIT_STAGE_TEXT or stage == "queued":
        return f"{item} · {WAIT_STAGE_TEXT.get(stage, '等待中')}", WAITING
    return "", WAITING
