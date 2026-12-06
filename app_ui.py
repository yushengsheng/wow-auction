"""Responsive desktop UI. Importing this module never starts the game or a window."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import json
import math
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog, font as tkfont
from decimal import Decimal, InvalidOperation
from chart_view import ChartViewport, ChartInteraction
from auction_market_ui import AuctionMarketPage
from market_history import query_identity


WINDOWS = {"30 分钟": 1800, "1 小时": 3600, "4 小时": 14400,
           "8 小时": 28800, "24 小时": 86400}
CANDLE_PERIODS = {"自动": None, "3 分钟": 180, "5 分钟": 300,
                  "15 分钟": 900, "30 分钟": 1800, "1 小时": 3600}
CHECKED, UNCHECKED = "✔", "☐"
RULE_TOGGLES = {"enabled", "buyEnabled", "sellEnabled", "strategyEnabled"}
PAGE_SIZE = 10


@dataclass(frozen=True)
class TableRow:
    iid: str
    values: tuple
    identity: int
    tags: tuple = ()
    sort_values: tuple = ()


def inventory_alert(rule, item):
    """Mirror the addon's sellPrice gate without treating missing stock as zero."""
    if (rule is None or not rule.enabled or not rule.sellEnabled or rule.sellBatch <= 0
            or rule.maxListed <= 0 or item.get("complete") is not True or item.get("kind") != "commodity"
            or type(item.get("bag")) is not int or item["bag"] != 0):
        return False
    status = item.get("priceStatus")
    price = item.get("price") if status == "valid" else rule.sellFallback if status == "empty" else None
    return (type(price) is int and 0 < price <= 10**15
            and (rule.sellMode == "market" or price >= rule.sellMin))


def confirmed_run_bought(snapshot, item_id):
    """Read only counts belonging to the snapshot's current run."""
    if not snapshot.get("runId"):
        return None
    progress = snapshot.get("ruleProgress", {})
    if progress.get("runId") == snapshot["runId"]:
        value = progress.get("items", {}).get(str(item_id), {}).get("bought")
        if type(value) is int and value >= 0:
            return value
    item = next((entry for entry in snapshot.get("items", []) if entry["id"] == item_id), {})
    if item.get("runBoughtKnown") is False:
        return None
    value = item.get("runBought")
    return value if type(value) is int and value >= 0 else None


def rule_buy_price_text(rule, snapshot, core):
    bought, reserved, _ = effective_buy_progress(snapshot, rule.itemId)
    if bought is None and rule.buyStages:
        return "待确认阶段"
    return core.copper_text(rule.buy_progress((bought or 0) + reserved).stage.buyMax)


def effective_buy_progress(snapshot, item_id=None):
    item = next((row for row in snapshot.get("items", []) if row["id"] == item_id), {})
    return (confirmed_run_bought(snapshot, item_id), item.get("reservedBought", 0),
            snapshot.get("runSpent", 0) + snapshot.get("reservedSpent", 0))


def rule_progress_sort(rule, snapshot):
    bought, reserved, _ = effective_buy_progress(snapshot, rule.itemId)
    progress = snapshot.get("ruleProgress", {})
    values = progress.get("items", {}).get(str(rule.itemId), {}) if progress.get("runId") == snapshot.get("runId") else {}
    sold = values.get("sold")
    return (rule.buy_progress((bought or 0) + reserved).stage.buyMax,
            bought if type(bought) is int else -1, sold if type(sold) is int else -1)


def rule_progress_text(rule, snapshot):
    """Display confirmed run counts; missing evidence is not a zero."""
    progress = snapshot.get("ruleProgress", {})
    if not snapshot.get("runId") or progress.get("runId") != snapshot.get("runId"):
        progress = {}
    values = progress.get("items", {}).get(str(rule.itemId), {})

    def count(value):
        return str(value) if type(value) is int and value >= 0 else "—"

    total_bought, reserved, _ = effective_buy_progress(snapshot, rule.itemId)
    bought, sold, listed = count(total_bought), count(values.get("sold")), count(values.get("listed"))
    if sold != "—" and values.get("uncertain"):
        sold = "≥" + sold
    buy = f"{bought} / {rule.buyCap}"
    if rule.buyStages:
        if total_bought is None:
            buy = f"阶段 —/{len(rule.buy_stages)} · 总 —/{sum(stage.buyCap for stage in rule.buy_stages)}"
        else:
            stage = rule.buy_progress(total_bought + reserved)
            occupied = "占用 " if reserved else ""
            buy = f"阶段 {stage.index}/{stage.count} · {occupied}{stage.bought}/{stage.stage.buyCap} · 总 {bought}/{stage.total_cap}"
    if reserved:
        buy += f" · 未确认保留 {reserved}"
    return buy, f"{sold} / {listed}"


def position_text(item):
    """Only describe positions actually provided by the game API."""
    if item.get("owned", item.get("ownQuantity")) == 0:
        return "无在售"
    parts = []
    if item.get("ownRowRankKnown") and item.get("ownRowRank", 0) > 0:
        parts.append(f"列表第 {item['ownRowRank']} 行")
    if item.get("ownPriceRankKnown") and item.get("ownPriceRank", 0) > 0:
        parts.append(f"第 {item['ownPriceRank']} 价位")
    return " · ".join(parts) if parts else "待核实"


def strategy_rule_text(rule):
    mark = CHECKED if rule.strategyEnabled else UNCHECKED
    return f"{mark} 周期跟挂 · 售完补货"


def strategy_state_text(item):
    reason = item.get("strategyReason", "")
    if isinstance(reason, str) and reason.strip():
        return " ".join(reason.split())[:128]
    return {"disabled": "未开启", "first_batch": "等待首批上架",
            "wait_sellout": "当前领先，等待下轮", "append_batch": "前方有别人，跟挂一批",
            "wait_interval": "本轮已挂，等待下次查价", "follow_lower": "市价降低，跟挂一批",
            "limit": "当前条件不允许上架", "unknown": "证据不足，等待核实"}.get(
                item.get("strategyState"), "等待策略快照")


def ahead_quantity_text(item):
    if item.get("owned", item.get("ownQuantity")) == 0:
        return "无本人挂单"
    return f"{item['aheadQuantity']} 个" if item.get("aheadQuantityKnown") else "待核实"


def seller_count_text(item):
    exact = item.get("priceSellers")
    if item.get("sellerCountKnown") is True and type(exact) is int and exact >= 0:
        return f"{exact}人"
    lower = item.get("priceSellersLowerBound", 0)
    return f"≥{lower}人" if type(lower) is int and lower > 0 else "待核实"


def effective_filter_proven(point):
    known = point.get("sellerCountKnown") is True
    if known:
        sellers = point.get("priceSellers")
    elif point.get("sellerCountKnown") is False and "priceSellersLowerBound" in point:
        sellers = point["priceSellersLowerBound"]
    else:
        return False
    minimum, quantity, minimum_quantity = (point.get(key) for key in ("minSellers", "priceQuantity", "minQuantity"))
    lower = point.get("priceSellersLowerBound", sellers if known else 0)
    return (all(type(value) is int and 0 <= value <= 10**15
                for value in (sellers, lower, minimum, quantity, minimum_quantity))
            and minimum <= sellers <= quantity and quantity >= minimum_quantity
            and lower <= quantity and (not known or lower <= sellers))


def candle_period(window_seconds, choice="自动"):
    fixed = CANDLE_PERIODS[choice]
    if fixed is not None:
        return fixed
    return min((60, 180, 300, 600, 900, 1200, 1800, 3600),
               key=lambda seconds: abs(window_seconds / seconds - 24))


def build_candles(points, start, end, seconds):
    """Real observations only; epoch-aligned buckets are [at, at + seconds).

    The requested window includes its last instant, as does the history reader.
    A sample exactly on a bucket boundary belongs to the new bucket. Empty or
    entirely invalid buckets are absent; no carry-forward candle is synthesized.
    """
    if type(seconds) is not int or seconds <= 0:
        raise ValueError("K 线周期必须为正整数秒")
    if not all(type(v) in (int, float) and math.isfinite(v) for v in (start, end)) or end < start:
        raise ValueError("K 线时间范围无效")
    ordered = sorted((p for p in points if type(p.get("at")) in (int, float)
                      and math.isfinite(p["at"]) and start <= p["at"] <= end), key=lambda p: p["at"])
    buckets = {}
    for point in ordered:
        at = math.floor(point["at"] / seconds) * seconds
        bucket = buckets.setdefault(at, {"at": at, "end": at + seconds, "samples": 0, "rejected": 0})
        price = point.get("price")
        valid = (type(price) is int and 0 < price <= 10**15 and point.get("valid") is True
                 and point.get("filterEnabled") is True and point.get("complete") is True
                 and effective_filter_proven(point) and point.get("priceStatus") == "valid")
        if not valid:
            bucket["rejected"] += 1
            continue
        if bucket["samples"] == 0:
            bucket.update(open=price, high=price, low=price, firstAt=point["at"])
        bucket["high"] = max(bucket["high"], price)
        bucket["low"] = min(bucket["low"], price)
        bucket.update(close=price, lastAt=point["at"])
        bucket["samples"] += 1
    return [bucket for bucket in buckets.values() if bucket["samples"]]


def price_axis_ticks(prices):
    """Three different integer-copper ticks, including constant-price series."""
    minimum, maximum = min(prices), max(prices)
    padding = max(1, (maximum - minimum + 7) // 8)
    high = min(10**15, maximum + padding)
    low = max(0, min(minimum - padding, high - 2))
    return low, (low + high) // 2, high


def chart_time_label(at, start, end):
    cross_day = datetime.fromtimestamp(start).date() != datetime.fromtimestamp(end).date()
    return datetime.fromtimestamp(at).strftime("%m-%d %H:%M" if cross_day else "%H:%M")


def fee_basis_points(text):
    try:
        amount = Decimal(text.strip()) * 100
        if not amount.is_finite() or amount != amount.to_integral_value() or not 0 <= amount <= 10000:
            raise ValueError
        return int(amount)
    except (InvalidOperation, ValueError):
        raise ValueError("手续费须为 0 至 100 的百分比，最多两位小数") from None


def rule_schedule_state(rule, applied_rule, active, updating=False, waiting=False, waiting_ui=False, recovering=False,
                        paused=False, pause_confirmed=False):
    if paused:
        return ("暂停中" if pause_confirmed else "暂停待确认") if rule.enabled else "未启用"
    if not active:
        return "已结束" if rule.enabled else "未启用"
    if recovering:
        return "等待恢复" if rule.enabled else "未启用"
    if waiting:
        return "等待拍卖行" if rule.enabled else "未启用"
    if waiting_ui:
        return "等待手动操作结束" if rule.enabled else "未启用"
    if updating:
        return "更新中"
    if applied_rule != rule:
        return "更新中"
    if not rule.enabled:
        return "未启用"
    return "运行中"


def rule_condition_text(rule, item, budget, run_spent=0):
    """Explain known constraints without predicting or authorizing a trade."""
    ready = bool(item and item.get("complete") and item.get("kind") == "commodity")
    bought = (item or {}).get("runBought")
    progress_known = (type(bought) is int and bought >= 0
                      and (item or {}).get("runBoughtKnown") is not False)
    reserved = (item or {}).get("reservedBought", 0)
    progress = rule.buy_progress((bought if progress_known else 0) + reserved)
    stage_known = progress_known or not rule.buyStages
    stage = progress.stage
    blockers = []
    if not rule.buyEnabled:
        blockers.append("未勾选买入")
    if stage_known and stage.buyMax == 0:
        blockers.append("最高价为 0，不买入")
    if stage_known and stage.buyBatch == 0:
        blockers.append("单批数量为 0，不买入")
    if budget <= run_spent:
        blockers.append("本轮预算为 0 或已用完")
    if progress_known and progress.complete:
        blockers.append(f"本轮数量已达上限（已买 {bought} / 上限 {progress.total_cap}）")
    if blockers:
        buy = "、".join(blockers)
    elif not stage_known:
        buy = "等待本轮买入进度"
    elif not ready:
        buy = "等待完整商品行情"
    elif item.get("rawPrice", 0) > stage.buyMax:
        buy = "最低报价高于买入最高价"
    else:
        buy = "等待符合价格、数量与余额的挂单"
    if rule.buyStages and progress_known:
        buy = f"阶段 {progress.index}/{progress.count} · " + buy
    if reserved:
        buy += f" · 未确认保留 {reserved} 个"
    if not rule.sellEnabled:
        sell = "未勾选"
    elif rule.sellBatch == 0:
        sell = "每批数量为 0，不上架"
    elif not ready:
        sell = "等待完整商品行情"
    elif item.get("owned", 0) >= rule.maxListed:
        sell = "在售数量已达上限"
    elif item.get("bag", 0) == 0:
        sell = "背包没有此物品"
    elif item.get("priceStatus") == "empty":
        sell = "无挂单时售价为 0，不上架" if not rule.sellFallback else "无挂单，等待按无单售价核验"
    elif item.get("priceStatus") != "valid":
        sell = "有效市价未确认或被过滤"
    elif rule.sellMode == "floor" and item.get("price", 0) < rule.sellMin:
        sell = "有效市价低于指定底价"
    else:
        sell = "等待上架核验"
    if rule.strategyEnabled and rule.sellEnabled:
        sell += " · 策略：" + strategy_state_text(item or {})
        if item and item.get("owned", 0) > 0:
            sell += "（前方 " + ahead_quantity_text(item) + "）"
    return ("物品未启用 · " if not rule.enabled else "") + f"买入：{buy}；卖出：{sell}"


class MoneyInput(ttk.Frame):
    def __init__(self, parent, core, value=0, optional=False):
        super().__init__(parent)
        self.core = core
        self.optional = optional
        gold, rest = divmod(value or 0, 10000)
        silver, copper = divmod(rest, 100)
        self.values = [tk.StringVar(value="" if optional and value is None else str(v)) for v in (gold, silver, copper)]
        for index, (var, unit) in enumerate(zip(self.values, ("金", "银", "铜"))):
            ttk.Entry(self, textvariable=var, width=6 if index == 0 else 3).pack(side="left")
            ttk.Label(self, text=unit).pack(side="left", padx=(2, 5))

    def get(self):
        values = [var.get().strip() for var in self.values]
        if getattr(self, "optional", False):
            if not any(values):
                return None
            values = [value or "0" for value in values]
        return self.core.money_to_copper(*values)


class BuyStagesInput(ttk.Frame):
    """An ordered draft; editing never changes the live rule or its counters."""
    def __init__(self, parent, core, rule, on_change):
        super().__init__(parent)
        self.core, self.on_change = core, on_change
        self.rows = []
        self.columnconfigure(0, weight=1)
        self.add_button = ttk.Button(self, text="＋ 添加下一阶段", command=self.add_stage)
        for stage in rule.buy_stages:
            self.add_stage(stage)

    def add_stage(self, stage=None):
        if len(self.rows) >= self.core.MAX_BUY_STAGES:
            return
        frame = ttk.LabelFrame(self, padding=10)
        price = MoneyInput(frame, self.core, stage.buyMax if stage else 0)
        cap = tk.StringVar(value=str(stage.buyCap if stage else 100))
        batch = tk.StringVar(value=str(stage.buyBatch if stage else 100))
        for row, (label, widget) in enumerate((
                ("最高买入价 / 个", price),
                ("本阶段买入上限", ttk.Entry(frame, textvariable=cap, width=12)),
                ("单批最多买入数量", ttk.Entry(frame, textvariable=batch, width=12)))):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=5, padx=(0, 14))
            widget.grid(row=row, column=1, sticky="w")
        record = {"frame": frame, "buyMax": price, "buyCap": cap, "buyBatch": batch}
        if self.rows:
            ttk.Button(frame, text="删除本阶段", command=lambda: self.remove_stage(record)).grid(
                row=3, column=0, columnspan=2, sticky="e", pady=(6, 0))
        self.rows.append(record)
        for var in (*price.values, cap, batch):
            var.trace_add("write", self.on_change)
        self._layout()
        self.on_change(structure=True)

    def remove_stage(self, record):
        self.rows.remove(record)
        record["frame"].destroy()
        self._layout()
        self.on_change(structure=True)

    def _layout(self):
        for index, record in enumerate(self.rows, 1):
            record["frame"].configure(text=f"阶段 {index}")
            record["frame"].grid(row=index - 1, column=0, sticky="ew", pady=(0, 10))
        self.add_button.grid(row=len(self.rows), column=0, sticky="w")
        self.add_button.configure(state="disabled" if len(self.rows) >= self.core.MAX_BUY_STAGES else "normal")

    def get(self):
        result = []
        for index, row in enumerate(self.rows, 1):
            try:
                result.append({"buyMax": row["buyMax"].get(), "buyCap": row["buyCap"].get().strip(),
                               "buyBatch": row["buyBatch"].get().strip()})
            except ValueError as exc:
                raise self.core.ValidationError(f"阶段 {index} 最高买入价：{exc}") from None
        return {**result[0], "buyStages": result[1:]}


class ScrollPage(ttk.Frame):
    """Keep action buttons outside scrollable content."""
    def __init__(self, parent, padding=14):
        super().__init__(parent)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(self, highlightthickness=0, background="#f5f5f7", width=560, height=340)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(self, command=self.canvas.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.canvas.configure(yscrollcommand=scrollbar.set)
        self.content = ttk.Frame(self.canvas, padding=padding)
        window = self.canvas.create_window(0, 0, anchor="nw", window=self.content)
        self.canvas.bind("<Configure>", lambda event: self.canvas.itemconfigure(window, width=event.width))
        self.content.bind("<Configure>", lambda event: self.canvas.configure(scrollregion=self.canvas.bbox("all")))

    def bind_scrolling(self, exclude=()):
        def wheel(event):
            if self.content.winfo_reqheight() > self.canvas.winfo_height():
                self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
            return "break"

        def bind(widget):
            if widget in exclude:
                return
            widget.bind("<MouseWheel>", wheel)
            for child in widget.winfo_children():
                bind(child)
        bind(self.canvas)


class App:
    def __init__(self, root, config, config_path, core):
        self.root, self.core, self.config, self.config_path = root, core, config, config_path
        self.rules = list(config.rules)
        self.item_names = {}
        self.names_path = core.ROOT / "names.json"
        self.notices, self.read_results = queue.Queue(), queue.Queue()
        self._closed = False
        self._read_busy = False
        self._read_active = None
        self._read_thread = None
        self._read_pending = {}
        self._deferred_reads = {}
        self._read_generation = {"history": 0, "logs": 0, "accounting": 0}
        self._history_points = []
        self._history_candles = []
        self._history_read_notice = ""
        self._history_range = (time.time() - 3600, time.time())
        self.viewport = ChartViewport(*self._history_range)
        self._candle_cache = {}
        self._config_request = None
        self._rule_state_signature = None
        self._latest_snapshot = {}
        self._market_display = None
        self._market_dirty = False
        self._accounting_filter = (None, None)
        self._accounting_requested = False
        self._accounting_signature = None
        self._history_signature = None
        self._history_read_failed = False
        self._assistant_dirty = False
        self._history_item_ids = []
        self._operation_request = None
        self._log_next_before = None
        self._log_latest_id = 0
        self._log_seen = set()
        self._log_follow = True
        self._log_read_pending = False
        self._log_next_poll = 0.0
        self._log_scope = None
        self._log_scope_key = None
        self._log_loaded_scope = None
        self._log_full = False
        self._load_names()
        self.driver = core.Driver(config, core.ROOT, self.notices)
        self._style()
        root.title(("魔兽拍卖助手 · Infinite · " + getattr(core, "APP_VERSION", "")).rstrip(" ·"))
        root.geometry(f"1120x{min(900, root.winfo_screenheight() - 100)}")
        root.minsize(760, 520)
        root.configure(background="#f5f5f7")
        root.rowconfigure(1, weight=1)
        root.columnconfigure(0, weight=1)
        navigation = ttk.Frame(root, padding=(18, 8, 18, 0))
        navigation.grid(row=0, column=0, sticky="ew")
        self._page_buttons = {}
        for key, title in (("assistant", "拍卖助手"), ("market", "拍卖行情")):
            button = ttk.Button(navigation, text=title, style="Nav.TButton", command=lambda page=key: self.show_page(page))
            button.pack(side="left", padx=(0, 12))
            self._page_buttons[key] = button
        ttk.Label(navigation, text="暂停 / 结束 / F12 同时停止两页采集", style="Muted.TLabel").pack(side="right")
        main = ttk.Frame(root, padding=(18, 6))
        main.grid(row=1, column=0, sticky="nsew")
        self.assistant_page = main
        self.auction_market_page = None
        main.columnconfigure(0, weight=1)
        main.rowconfigure(2, weight=1)

        header = ttk.Frame(main)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="拍卖助手", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(header, text="暂停保留本轮 · 结束 / F12 后重新开始", style="Muted.TLabel").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(2, 0))
        actions = ttk.Frame(header)
        actions.grid(row=0, column=1)
        self.install_button = ttk.Button(actions, text="安装插件", command=self.install_addon)
        self.install_button.pack(side="left", padx=4)
        self.start_button = ttk.Button(actions, text="开始运行", style="Run.TButton", command=self.toggle_run)
        self.start_button.pack(side="left", padx=4)
        ttk.Button(actions, text="结束", command=self.pause).pack(side="left", padx=4)
        self.scan_button = ttk.Button(actions, text="立即查价", command=lambda: self.issue("SCAN"))
        self.scan_button.pack(side="left", padx=4)

        options = ttk.Frame(main)
        options.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        options.columnconfigure(4, weight=1)
        self.interval = tk.StringVar(value=str(config.interval))
        self.interval_max = tk.StringVar(value=str(config.interval_max))
        self.jump, self.jump_max = self.interval, self.interval_max
        self.jump_enabled = tk.BooleanVar(value=bool(config.jump_interval))
        scan_range = ttk.Frame(options)
        scan_range.grid(row=0, column=0, columnspan=2, sticky="w", padx=(0, 12))
        ttk.Label(scan_range, text="共用间隔 / 秒").pack(side="left", padx=(0, 6))
        for label, variable in (("最短", self.interval), ("最长", self.interval_max)):
            ttk.Label(scan_range, text=label).pack(side="left")
            control = ttk.Entry(scan_range, textvariable=variable, width=6)
            control.pack(side="left", padx=(4, 8))
            control.bind("<Return>", lambda event: self.save_settings())
            control.bind("<FocusOut>", self._save_jump_if_changed)
        ttk.Label(options, text="本轮买入预算").grid(row=0, column=2, sticky="w")
        self.budget = MoneyInput(options, core, config.budget)
        self.budget.grid(row=0, column=3, padx=(6, 8))
        ttk.Button(options, text="保存设置", command=self.save_settings).grid(row=0, column=5, padx=4)
        self.budget_hint = tk.StringVar()
        movement = ttk.Frame(options)
        movement.grid(row=1, column=0, columnspan=7, sticky="ew", pady=(6, 0))
        ttk.Checkbutton(movement, text="启用空格跳动（共用上方间隔）", variable=self.jump_enabled, command=self.save_settings).pack(side="left", padx=(0, 6))
        budget_note = ttk.Label(movement, textvariable=self.budget_hint, style="Muted.TLabel", wraplength=400)
        budget_note.pack(side="right", padx=(8, 0))
        movement.bind("<Configure>", lambda event: budget_note.configure(wraplength=max(220, event.width - 250)))

        self.workspace = ScrollPage(main, padding=0)
        self.workspace.grid(row=2, column=0, sticky="nsew")
        content = self.workspace.content
        content.columnconfigure(0, weight=1)
        rule_panel = ttk.Frame(content)
        rule_panel.columnconfigure(0, weight=1)
        rule_panel.grid(row=0, column=0, sticky="ew")
        caption = ttk.Frame(rule_panel)
        caption.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        caption.columnconfigure(1, weight=1)
        ttk.Label(caption, text="物品规则", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        search = ttk.Frame(caption)
        search.grid(row=0, column=1, sticky="w", padx=(12, 8))
        ttk.Label(search, text="搜索ID/名称", style="Muted.TLabel").pack(side="left", padx=(0, 5))
        self.rule_search = tk.StringVar(value="")
        self.rule_search_entry = ttk.Entry(search, textvariable=self.rule_search, width=18)
        self.rule_search_entry.pack(side="left")
        self.rule_search_entry.bind("<Escape>", self._clear_rule_search)
        ttk.Button(search, text="清空", width=4, command=self._clear_rule_search).pack(side="left", padx=(4, 0))
        actions = ttk.Frame(caption)
        actions.grid(row=0, column=2, sticky="e")
        for label, command in (("删除", self.delete_rule), ("编辑", self.edit_rule), ("＋ 添加", lambda: self.edit_rule(True))):
            ttk.Button(actions, text=label, command=command, width=7).pack(side="right", padx=(4, 0))
        ttk.Label(caption, text="勾选即保存并更新；红色为实际运行中", style="Muted.TLabel").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(3, 0))
        columns = (("enabled", "启用", 52), ("itemId", "物品 ID", 78), ("itemName", "游戏名称", 156),
                   ("buyEnabled", "买入", 52), ("buyMax", "买入最高价 / 个", 145), ("buyCap", "本轮已买 / 上限", 145),
                   ("sellEnabled", "卖出", 52), ("sellMin", "卖出价格 / 个", 160), ("sellBatch", "每批上架数量", 104),
                   ("sellDuration", "上架时长", 90),
                   ("sellProgress", "本轮已售 / 在售", 145),
                   ("strategyEnabled", "策略挂单", 180), ("state", "状态", 110))
        self.table = self._table(rule_panel, columns, height=5, paginated=True, multiselect=True)
        self.table.tag_configure("running", foreground="#c83e48", background="#fff2f3")
        self.table.master.grid(row=1, column=0, sticky="ew")
        self.table.bind("<Button-1>", self.toggle_rule)
        self.table.bind("<Double-1>", self._double_rule)
        self.table.bind("<Button-3>", self._rule_menu)
        self.table.bind("<Control-a>", self._select_all_rules)
        self.table.bind("<Control-A>", self._select_all_rules)
        self.table.bind("<Return>", lambda event: self.edit_rule())
        self.table.bind("<space>", self._toggle_selected)
        self.table.bind("<<TreeviewSelect>>", self._refresh_rule_hint, add="+")
        self.rule_hint = tk.StringVar()
        rule_note = ttk.Label(rule_panel, textvariable=self.rule_hint, style="Muted.TLabel", wraplength=1000)
        rule_note.grid(row=2, column=0, sticky="ew", pady=(4, 0))
        rule_panel.bind("<Configure>", lambda e: rule_note.configure(wraplength=max(240, e.width - 12)))
        self.rule_search.trace_add("write", self._search_rules_changed)
        self.tabs = ttk.Notebook(content)
        self.tabs.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self._build_market()
        self._build_history()
        self._build_logs()
        self._build_accounting()
        self.tabs.bind("<<NotebookTabChanged>>", self._tab_changed)
        self._layout_after = None
        self.table.bind("<Configure>", self._schedule_layout)
        self.market.bind("<Configure>", self._schedule_layout)
        self.workspace.bind_scrolling(exclude=(self.table, self.market, self.chart, self.log, self.accounting_table))

        footer = ttk.Frame(main)
        footer.grid(row=3, column=0, sticky="ew", pady=(5, 0))
        footer.columnconfigure(0, weight=1)
        initial = ("存在旧上架记录；新版和平会记录未确认结果并继续，开始运行时自动恢复，计数保留。"
                   if (self.driver.ledger.state["pending"] or {}).get("pending") == "sell" else
                   "存在旧操作记录；开始运行时按现有凭据恢复，未知买入不预留额度，不重复提交旧交易。"
                   if self.driver.ledger.state["pending"] else "尚未开始。点击开始后，关闭拍卖行会等待，重新打开自动继续；结束或 F12 后须重新开始。")
        self.status = tk.StringVar(value=initial)
        status_label = ttk.Label(footer, textvariable=self.status, foreground="#245d99", wraplength=700)
        status_label.grid(row=0, column=0, sticky="ew")
        footer.bind("<Configure>", lambda e: status_label.configure(wraplength=max(400, e.width - 4)))
        self.metrics = tk.StringVar(value="尚未读取游戏快照 · 每次点击开始建立新的本轮买入额度，历史累计保留")
        metrics_label = ttk.Label(footer, textvariable=self.metrics, style="Muted.TLabel", wraplength=1000)
        metrics_label.grid(row=1, column=0, sticky="ew", pady=(3, 0))
        footer.bind("<Configure>", lambda e: metrics_label.configure(wraplength=max(300, e.width - 4)), add="+")
        self.refresh_rules()
        if getattr(self.driver, "market_store", None) is not None:
            self.auction_market_page = AuctionMarketPage(root, self.driver.market_store, self.driver, visible=False)
        self.show_page("assistant")
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(100, self.pump)

    def _style(self):
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure(".", font=("Microsoft YaHei UI", 9), background="#f5f5f7", foreground="#242426")
        style.configure("TFrame", background="#f5f5f7")
        style.configure("TLabel", background="#f5f5f7")
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 19, "bold"))
        style.configure("Section.TLabel", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Muted.TLabel", foreground="#77777d")
        style.configure("TButton", padding=(10, 6), background="#ffffff", borderwidth=1, relief="flat")
        style.map("TButton", background=[("active", "#e8edf4")])
        style.configure("Accent.TButton", background="#1675e8", foreground="white")
        style.map("Accent.TButton", background=[("disabled", "#e3e5e8"), ("active", "#0963cd")],
                  foreground=[("disabled", "#8b9098"), ("active", "white")])
        style.configure("Run.TButton", background="#218449", foreground="white")
        style.map("Run.TButton", background=[("disabled", "#dce8df"), ("pressed", "#166534"), ("active", "#196d3c")],
                  foreground=[("disabled", "#6b7d70"), ("active", "white")])
        style.configure("Page.TButton", padding=(5, 1))
        style.configure("Current.Page.TButton", padding=(5, 1), background="#1675e8", foreground="white")
        style.map("Current.Page.TButton", background=[("active", "#0963cd")], foreground=[("active", "white")])
        style.configure("Treeview", background="#ffffff", fieldbackground="#ffffff", rowheight=29, borderwidth=0)
        style.configure("Treeview.Heading", background="#ebedf1", padding=(4, 7), relief="flat")
        style.map("Treeview", background=[("selected", "#dbeaff")], foreground=[])
        style.configure("TNotebook", background="#f5f5f7", borderwidth=0, tabmargins=(0, 4, 0, 0))
        style.configure("TNotebook.Tab", padding=(15, 7), background="#edeff2", foreground="#66666d", borderwidth=0)
        style.map("TNotebook.Tab", background=[("selected", "#ffffff"), ("active", "#e6edf6")],
                  foreground=[("selected", "#1675e8"), ("active", "#245d99")])
        self._style_checkbuttons(style)
        style.configure("Nav.TButton", font=("Microsoft YaHei UI", 15, "bold"), padding=(12, 6))
        style.configure("Selected.Nav.TButton", font=("Microsoft YaHei UI", 15, "bold"), padding=(12, 6), foreground="#1675e8")

    def show_page(self, page):
        previous = getattr(self, "current_page", None)
        if page == "market" and self.auction_market_page is not None:
            self.assistant_page.grid_remove()
            self.auction_market_page.grid(row=1, column=0, sticky="nsew", padx=18, pady=8)
        else:
            page = "assistant"
            if self.auction_market_page is not None:
                self.auction_market_page.grid_remove()
            self.assistant_page.grid()
        self.current_page = page
        if self.auction_market_page is not None:
            self.auction_market_page.set_visible(page == "market")
        if page == "assistant" and previous != page:
            if self._assistant_dirty:
                self._assistant_dirty = False
                self.refresh_rules()
                if self._latest_snapshot:
                    self._refresh_metrics()
            self._resume_view()
        for key, button in self._page_buttons.items():
            button.configure(style="Selected.Nav.TButton" if key == page else "Nav.TButton")

    def _view_visible(self, kind=None):
        if getattr(self, "current_page", "assistant") != "assistant":
            return False
        panel = getattr(self, f"{'log' if kind == 'logs' else kind}_panel", None) if kind else None
        return panel is None or not hasattr(self, "tabs") or self.tabs.select() == str(panel)

    def _resume_view(self):
        if not self._view_visible():
            return
        if self._view_visible("logs") and hasattr(self, "_log_scope"):
            self._sync_log_scope()
        deferred = getattr(self, "_deferred_reads", {})
        for kind in list(deferred):
            if self._view_visible(kind):
                generation, args, result = deferred.pop(kind)
                if generation == self._read_generation[kind]:
                    self._apply_read(kind, args, result)
        if self._view_visible("history"):
            self.load_history(automatic=True)
        elif self._view_visible("logs"):
            self._log_next_poll = 0
        elif self._view_visible("accounting"):
            self._refresh_accounting()
        elif self._latest_snapshot and getattr(self, "_market_dirty", False):
            self._refresh_market()
        self._start_read()

    def _style_checkbuttons(self, style):
        # Keep ttk's native variable, keyboard and disabled behavior; replace only its indicator.
        self._check_images = []
        for selected, disabled in ((False, False), (True, False), (False, True), (True, True)):
            icon = tk.PhotoImage(master=self.root, width=18, height=18)
            border = "#adb1b8" if disabled else "#747b85"
            icon.put(border, to=(1, 1, 17, 17))
            icon.put("#eeeeef" if disabled else "#ffffff", to=(2, 2, 16, 16))
            if selected:
                color = "#a1a5ac" if disabled else "#1675e8"
                for x, y in ((4, 8), (5, 9), (6, 10), (7, 11), (8, 10),
                             (9, 9), (10, 8), (11, 7), (12, 6), (13, 5)):
                    icon.put(color, to=(x, y, x + 2, y + 3))
            self._check_images.append(icon)
        normal, checked, disabled, disabled_checked = self._check_images
        element = "App.Check.indicator"
        if element not in style.element_names():
            style.element_create(element, "image", normal,
                                 ("disabled", "selected", disabled_checked),
                                 ("disabled", disabled), ("selected", checked), sticky="w")
        def replace_indicator(layout):
            result = []
            for name, options in layout:
                options = dict(options)
                if "children" in options:
                    options["children"] = replace_indicator(options["children"])
                result.append((element if name.endswith(".indicator") else name, options))
            return result
        style.layout("TCheckbutton", replace_indicator(style.layout("TCheckbutton")))

    def _table(self, parent, columns, height=6, paginated=False, multiselect=False):
        frame = ttk.Frame(parent)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=0 if paginated else 1)
        table = ttk.Treeview(frame, columns=tuple(c[0] for c in columns), show="headings",
                             height=1 if paginated else height, selectmode="extended" if multiselect else "browse")
        table._fit_widths = {}
        for key, title, width in columns:
            table.heading(key, text=title)
            table.column(key, width=width, minwidth=35, stretch=False, anchor="center")
        table.grid(row=0, column=0, sticky="ew" if paginated else "nsew")
        if not paginated:
            vertical = ttk.Scrollbar(frame, command=table.yview)
            vertical.grid(row=0, column=1, sticky="ns")
            table.configure(yscrollcommand=vertical.set)
        if paginated:
            pager = ttk.Frame(frame)
            pager.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(1, 0))
            table._pager = {"frame": pager, "page": 0, "rows": (), "selected": None, "sort": None,
                            "signature": None, "rendering": False, "multiselect": multiselect,
                            "selected_ids": set(), "anchor": None}
            table.bind("<MouseWheel>", lambda event: self._page_wheel(table, event))
            table.bind("<Button-4>", lambda event: self._page_wheel(table, event))
            table.bind("<Button-5>", lambda event: self._page_wheel(table, event))
            table.bind("<<TreeviewSelect>>", lambda event: self._remember_table_selection(table))
            for key, _, _ in columns:
                table.heading(key, command=lambda key=key: self._sort_table(table, key))
            self._render_pager(table)
        else:
            horizontal = ttk.Scrollbar(frame, orient="horizontal", command=table.xview)
            horizontal.grid(row=1, column=0, sticky="ew")
            table.configure(xscrollcommand=horizontal.set)
        return table

    def _remember_table_selection(self, table):
        pager = getattr(table, "_pager", None)
        if not isinstance(pager, dict) or pager["rendering"]:
            return
        selected = table.selection()
        if pager.get("multiselect"):
            visible = pager["signature"] or ()
            selected_ids = {row.identity for row in visible if row.iid in selected}
            pager["selected_ids"].difference_update(row.identity for row in visible)
            pager["selected_ids"].update(selected_ids)
            focused = next((row.identity for row in visible if row.iid == table.focus()), None)
            if focused in selected_ids:
                pager["selected"] = focused
            elif pager["selected"] not in pager["selected_ids"]:
                pager["selected"] = next((row.identity for row in pager["rows"]
                                          if row.identity in pager["selected_ids"]), None)
            self._render_pager(table)
            return
        if selected:
            pager["selected"] = next((row.identity for row in pager["rows"] if row.iid == selected[0]), None)

    def _set_table_rows(self, table, rows):
        pager = getattr(table, "_pager", None)
        if not isinstance(pager, dict):
            table.delete(*table.get_children())
            for row in rows:
                table.insert("", "end", iid=row.iid, values=row.values, tags=row.tags)
            self._fit_columns(table)
            return
        self._remember_table_selection(table)
        pager["rows"] = tuple(rows)
        if pager.get("multiselect"):
            pager["selected_ids"].intersection_update(row.identity for row in rows)
            if not any(row.identity == pager.get("anchor") for row in rows):
                pager["anchor"] = None
        if not any(row.identity == pager["selected"] for row in rows):
            pager["selected"] = None
        self._show_table_page(table)

    def _ordered_table_rows(self, table):
        pager = table._pager
        rows = pager["rows"]
        if pager["sort"] is None:
            return rows
        column, reverse = pager["sort"]
        index = tuple(table["columns"]).index(column)
        def key(row):
            value = (row.sort_values or row.values)[index]
            return (0, value) if type(value) in (int, float) else (1, str(value).casefold())
        return sorted(rows, key=key, reverse=reverse)

    def _show_table_page(self, table):
        pager = table._pager
        rows = self._ordered_table_rows(table)
        pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        pager["page"] = min(max(0, pager["page"]), pages - 1)
        first = pager["page"] * PAGE_SIZE
        visible = tuple(rows[first:first + PAGE_SIZE])
        height = max(1, len(visible))
        if pager.get("height") != height:
            table.configure(height=height)
            pager["height"] = height
        if visible != pager["signature"]:
            previous = {row.iid: row for row in pager["signature"] or ()}
            pager["signature"] = None
            pager["rendering"] = True
            try:
                same_rows = tuple(row.iid for row in visible) == tuple(table.get_children())
                if not same_rows:
                    table.delete(*table.get_children())
                elif not pager.get("multiselect") and not any(row.identity == pager["selected"] for row in visible):
                    table.selection_remove(*table.selection())
                    table.focus("")
                changed_columns = set()
                for row in visible:
                    if same_rows:
                        old = previous.get(row.iid)
                        if old is None or (row.values, row.tags) != (old.values, old.tags):
                            table.item(row.iid, values=row.values, tags=row.tags)
                            changed_columns.update(key for index, key in enumerate(table["columns"])
                                if old is None or row.tags != old.tags or row.values[index] != old.values[index])
                    else:
                        table.insert("", "end", iid=row.iid, values=row.values, tags=row.tags)
                    if not pager.get("multiselect") and row.identity == pager["selected"] and (not same_rows or table.selection() != (row.iid,)):
                        table.selection_set(row.iid)
                        table.focus(row.iid)
                if not same_rows:
                    self._fit_columns(table)
                elif changed_columns:
                    self._fit_columns(table, keys=sorted(changed_columns))
                if not same_rows:
                    table.yview_moveto(0)
                pager["signature"] = visible
            finally:
                pager["rendering"] = False
        if pager.get("multiselect"):
            selection = tuple(row.iid for row in visible if row.identity in pager["selected_ids"])
            if table.selection() != selection:
                table.selection_set(selection)
            focused = next((row.iid for row in visible if row.identity == pager["selected"]), "")
            table.focus(focused)
        self._render_pager(table)

    def _render_pager(self, table):
        pager = table._pager
        total = len(pager["rows"])
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        count = len(pager.get("selected_ids", ())) if pager.get("multiselect") else None
        signature = (pager["page"], pages, total, count)
        if signature == pager.get("buttons"):
            return
        for widget in pager["frame"].winfo_children():
            widget.destroy()
        selected_note = f" · 已选 {count} 项（跨页保留）" if count is not None else ""
        ttk.Label(pager["frame"], text=f"共 {total} 项 · 每页 {PAGE_SIZE} 项" + selected_note, style="Muted.TLabel").pack(side="left", padx=(4, 12))
        for page in range(pages):
            ttk.Button(pager["frame"], text=str(page + 1), width=3,
                       style="Current.Page.TButton" if page == pager["page"] else "Page.TButton",
                       command=lambda page=page: self._change_table_page(table, page)).pack(side="left", padx=2)
        ttk.Label(pager["frame"], text="滚轮翻页 · Shift＋滚轮横向查看", style="Muted.TLabel").pack(side="right", padx=4)
        pager["buttons"] = signature

    def _change_table_page(self, table, page):
        self._remember_table_selection(table)
        table._pager["page"] = page
        self._show_table_page(table)
        if table is getattr(self, "table", None):
            self._refresh_rule_hint()

    def _page_wheel(self, table, event):
        direction = -1 if getattr(event, "num", None) == 4 or getattr(event, "delta", 0) > 0 else 1
        if getattr(event, "state", 0) & 1:
            table.xview_scroll(direction * 2, "units")
        else:
            self._change_table_page(table, table._pager["page"] + direction)
        return "break"

    def _sort_table(self, table, column):
        self._remember_table_selection(table)
        pager = table._pager
        reverse = pager["sort"] is not None and pager["sort"] == (column, False)
        pager["sort"] = (column, reverse)
        rows = self._ordered_table_rows(table)
        selected = next((index for index, row in enumerate(rows) if row.identity == pager["selected"]), 0)
        pager["page"] = selected // PAGE_SIZE
        self._show_table_page(table)

    def _schedule_layout(self, event=None):
        if self._layout_after is None:
            self._layout_after = self.root.after_idle(self._sync_workspace_layout)

    def _sync_workspace_layout(self):
        self._layout_after = None
        if self._closed:
            return
        selected = self.tabs.select()
        if selected:
            panel = self.tabs.nametowidget(selected)
            self.tabs.configure(height=panel.winfo_reqheight())
        self.workspace.canvas.configure(scrollregion=self.workspace.canvas.bbox("all"))

    def _fit_columns(self, table, keys=None):
        body_font = tkfont.Font(root=self.root, font=ttk.Style(self.root).lookup("Treeview", "font"))
        heading_font = tkfont.Font(root=self.root, font=ttk.Style(self.root).lookup("Treeview.Heading", "font"))
        body_widths, heading_widths = {}, {}
        rows = table.get_children()
        for key in (table["columns"] if keys is None else keys):
            heading = table.heading(key, "text")
            if heading not in heading_widths:
                heading_widths[heading] = heading_font.measure(heading)
            widths = [heading_widths[heading]]
            for row in rows:
                text = str(table.set(row, key))
                if text not in body_widths:
                    body_widths[text] = body_font.measure(text)
                widths.append(body_widths[text])
            width = max(widths) + 28
            fitted = getattr(table, "_fit_widths", None)
            if not isinstance(fitted, dict) or fitted.get(key) != width:
                table.column(key, width=width, minwidth=35, stretch=False)
                if isinstance(fitted, dict):
                    fitted[key] = width

    def _build_market(self):
        self.market_panel = ttk.Frame(self.tabs, padding=(0, 7, 0, 0))
        self.market_panel.rowconfigure(2, weight=1)
        self.market_panel.columnconfigure(0, weight=1)
        self.tabs.add(self.market_panel, text="当前行情")
        columns = (("id", "ID", 78), ("name", "物品", 135), ("alert", "提醒", 70), ("price", "有效市价 / 个", 145),
                   ("sellers", "有效价卖家人数", 125),
                   ("raw", "原始最低价", 130), ("position", "我的挂单位置", 190), ("available", "市场数量", 88),
                   ("ahead", "首个本人挂单前方", 160), ("owned", "我的在售", 88), ("bag", "背包", 64),
                   ("strategy", "策略状态", 180))
        self.market = self._table(self.market_panel, columns, height=6, paginated=True)
        self.market.tag_configure("alert", background="#fff0a6", foreground="#b77900", font=("Microsoft YaHei UI", 9, "bold"))
        self.market.master.grid(row=0, column=0, sticky="ew")
        note = ttk.Label(self.market_panel, text="黄色警报：售价达标但背包无库存。位置为查询时快照；点击表头排序。Shift＋滚轮横向查看。", style="Muted.TLabel", wraplength=1000)
        note.grid(row=1, column=0, sticky="w", pady=(4, 0))

    def _build_history(self):
        self.history_panel = ttk.Frame(self.tabs, padding=8)
        self.history_panel.columnconfigure(0, weight=1)
        self.history_panel.rowconfigure(2, weight=1)
        self.tabs.add(self.history_panel, text="价格 K 线")
        bar = ttk.Frame(self.history_panel)
        bar.grid(row=0, column=0, sticky="ew")
        ttk.Label(bar, text="物品").pack(side="left")
        self.history_item = tk.StringVar()
        self.history_select = ttk.Combobox(bar, textvariable=self.history_item, state="readonly", width=22)
        self.history_select.pack(side="left", padx=(6, 12))
        self.history_select.bind("<<ComboboxSelected>>", lambda e: self.load_history())
        self.history_window = tk.StringVar(value="1 小时")
        ttk.Label(bar, text="范围").pack(side="left", padx=(0, 5))
        choice = ttk.Combobox(bar, textvariable=self.history_window, values=tuple(WINDOWS), state="readonly", width=8)
        choice.pack(side="left")
        choice.bind("<<ComboboxSelected>>", lambda e: self.load_history())
        ttk.Label(bar, text="周期").pack(side="left", padx=(12, 5))
        self.history_period = tk.StringVar(value="自动")
        period = ttk.Combobox(bar, textvariable=self.history_period, values=tuple(CANDLE_PERIODS), state="readonly", width=8)
        period.pack(side="left")
        period.bind("<<ComboboxSelected>>", lambda e: self.chart_interaction.schedule())
        ttk.Button(bar, text="刷新", command=self.load_history).pack(side="left", padx=8)
        self.chart = tk.Canvas(self.history_panel, background="#ffffff", highlightthickness=0, height=260)
        chart_tools = ttk.Frame(self.history_panel)
        chart_tools.grid(row=1, column=0, sticky="ew", pady=(5, 0))
        ttk.Label(chart_tools, text="滚轮缩放 · 拖动平移 · 当前范围内浏览", style="Muted.TLabel").pack(side="left")
        ttk.Button(chart_tools, text="重置视图", command=self._reset_chart_view).pack(side="right", padx=4)
        ttk.Button(chart_tools, text="回到最新", command=self._latest_chart_view).pack(side="right")
        self.chart.grid(row=2, column=0, sticky="nsew", pady=(8, 4))
        self.chart.configure(cursor="crosshair")
        self.chart_interaction = ChartInteraction(self.chart, self.viewport, lambda: getattr(self, "_plot", None), self.draw_chart,
                                                  lambda event: setattr(self, "_hover_event", event))
        self.chart.bind("<Configure>", lambda e: self.chart_interaction.schedule())
        self.chart.bind("<Motion>", self._chart_hover)
        self.chart.bind("<Leave>", self._chart_leave)
        self.history_info = tk.StringVar(value="有效市价 K 线 · 仅聚合真实查询价格，不代表成交价或成交量。")
        history_note = ttk.Label(self.history_panel, textvariable=self.history_info, style="Muted.TLabel", wraplength=680)
        history_note.grid(row=3, column=0, sticky="w")
        self.history_panel.bind("<Configure>", lambda e: history_note.configure(wraplength=max(300, e.width - 20)))

    def _build_logs(self):
        self.log_panel = ttk.Frame(self.tabs, padding=8)
        self.log_panel.columnconfigure(0, weight=1)
        self.log_panel.rowconfigure(1, weight=1)
        self.tabs.add(self.log_panel, text="运行日志")
        bar = ttk.Frame(self.log_panel)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(bar, text="仅本轮实际成交").pack(side="left", padx=(0, 8))
        ttk.Button(bar, text="刷新", command=self.load_logs).pack(side="left", padx=3)
        self.log_more = ttk.Button(bar, text="更早成交", command=self.more_logs, state="disabled")
        self.log_more.pack(side="left", padx=3)
        ttk.Button(bar, text="回到最新", command=self._latest_log_view).pack(side="left", padx=3)
        ttk.Button(bar, text="历史账单查询", command=self._show_accounting).pack(side="left", padx=3)
        self.log_info = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.log_info, style="Muted.TLabel").pack(side="right")
        self.log = tk.Text(self.log_panel, height=8, state="disabled", wrap="word", background="white", foreground="#393940",
                           relief="flat", borderwidth=0, font=("Microsoft YaHei UI", 9), padx=9, pady=6)
        self.log.grid(row=1, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(self.log_panel, command=self._log_scroll)
        scroll.grid(row=1, column=1, sticky="ns")
        self.log.configure(yscrollcommand=scroll.set)
        self.log.bind("<Configure>", lambda event: self.log.see("end") if self._log_follow else None)
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>", "<KeyRelease-Prior>",
                         "<KeyRelease-Next>", "<KeyRelease-Home>", "<KeyRelease-End>",
                         "<KeyRelease-Up>", "<KeyRelease-Down>", "<B1-Motion>", "<ButtonRelease-1>"):
            self.log.bind(sequence, self._log_manual_view, add="+")

    def _load_names(self):
        try:
            if self.names_path.exists() and self.names_path.stat().st_size <= 256_000:
                names = json.loads(self.names_path.read_text(encoding="utf-8"))
                if isinstance(names, dict):
                    self.item_names = {self.core.integer(k, "名称 ID", 1, 10_000_000): v for k, v in names.items()
                                       if isinstance(v, str) and 0 < len(v) <= 256 and v != f"物品 {k}"}
        except (OSError, ValueError):
            self.item_names = {}

    def _build_accounting(self):
        panel = self.accounting_panel = ttk.Frame(self.tabs, padding=8)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(2, weight=1)
        self.tabs.add(panel, text="利润账单")
        toolbar = ttk.Frame(panel)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(toolbar, text="日期").pack(side="left")
        self.accounting_day = tk.StringVar(value="全部")
        day = ttk.Combobox(toolbar, textvariable=self.accounting_day, values=("全部", datetime.now().strftime("%Y-%m-%d")), width=13)
        day.pack(side="left", padx=(5, 12))
        day.bind("<<ComboboxSelected>>", lambda event: self.load_accounting())
        day.bind("<Return>", lambda event: self.load_accounting())
        ttk.Label(toolbar, text="物品").pack(side="left")
        self.accounting_item = tk.StringVar(value="全部物品")
        self.accounting_select = ttk.Combobox(toolbar, textvariable=self.accounting_item, state="readonly", width=25)
        self.accounting_select.pack(side="left", padx=5)
        self.accounting_select.bind("<<ComboboxSelected>>", lambda event: self.load_accounting())
        ttk.Button(toolbar, text="查询", command=self.load_accounting).pack(side="left", padx=6)
        self.accounting_summary = tk.StringVar(value="仅统计有可靠凭证的交易；尚未读取账单。")
        summary = ttk.Label(panel, textvariable=self.accounting_summary, wraplength=950)
        summary.grid(row=1, column=0, sticky="w", pady=(0, 7))
        self.accounting_table = self._table(panel, (("at", "发现时间", 155), ("kind", "类型", 90), ("name", "物品", 120),
            ("quantity", "数量", 60), ("gross", "收入 / 预计", 130), ("cost", "成本", 130), ("fee", "手续费", 130),
            ("profit", "利润 / 预计", 130), ("source", "成本来源", 100)), height=6)
        self.accounting_table.master.grid(row=2, column=0, sticky="nsew")
        self.accounting_note = tk.StringVar(value="挂单预计不计入已售收入；未知成本不按零处理。仅显示最近 200 条，汇总按所选范围。")
        self._accounting_details = self.accounting_note.get()
        footer = ttk.Frame(panel)
        footer.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        footer.columnconfigure(0, weight=1)
        note = ttk.Label(footer, textvariable=self.accounting_note, style="Muted.TLabel", wraplength=850)
        note.grid(row=0, column=0, sticky="w")
        ttk.Button(footer, text="统计说明", command=lambda: messagebox.showinfo("账单统计说明", self._accounting_details, parent=self.root)).grid(row=0, column=1, padx=(8, 0))
        panel.bind("<Configure>", lambda event: (summary.configure(wraplength=max(300, event.width - 20)), note.configure(wraplength=max(240, event.width - 140))))

    def load_accounting(self, *, automatic=False):
        if not automatic:
            day = self.accounting_day.get().strip()
            if day != "全部":
                try:
                    day = datetime.strptime(day, "%Y-%m-%d").strftime("%Y-%m-%d")
                except ValueError:
                    messagebox.showerror("日期无效", "请填写 YYYY-MM-DD，或选择全部。", parent=self.root)
                    return
            index = self.accounting_select.current()
            item_id = self._history_item_ids[index - 1] if index > 0 and index <= len(self._history_item_ids) else None
            self._accounting_filter = (None if day == "全部" else day, item_id)
            self._accounting_requested = True
        self.accounting_summary.set("正在读取交易凭证…")
        self._accounting_signature = (getattr(self, "_latest_snapshot", {}).get("accountingRevision"), self._accounting_filter)
        self._read("accounting", self._accounting_filter, automatic=automatic)

    def _refresh_accounting(self):
        if not self._view_visible("accounting") or not getattr(self, "_accounting_requested", False):
            return
        snapshot = getattr(self, "_latest_snapshot", {})
        signature = (snapshot.get("accountingRevision"), self._accounting_filter)
        if "accountingRevision" not in snapshot or signature != getattr(self, "_accounting_signature", None):
            self.load_accounting(automatic=True)

    def _signed_money(self, value):
        if value is None:
            return "未知"
        return ("−" if value < 0 else "") + self.core.copper_text(abs(value))

    def _accounting_result(self, result):
        if result.get("error"):
            self._accounting_signature = None
            self.accounting_summary.set(result["error"] + " 下表保留上次成功查询结果；可点击查询重试。")
            return
        summary = result.get("summary", {})
        money = self._signed_money
        profit = summary.get("netProfitCopper")
        profit_text = money(profit)
        if profit is None and summary.get("unknownCostSales", 0):
            profit_text += f"（{summary['unknownCostSales']} 笔成本未知；已知部分 {money(summary.get('knownProfitCopper', 0))}）"
        unresolved = max(summary.get("reviewCount", 0), summary.get("unresolvedReviewCount", 0))
        if unresolved:
            profit_text += f" · {unresolved} 笔待核验（含跨日期）"
        estimated = "（含估算）" if summary.get("estimatedFeeSales", 0) else ""
        self.accounting_summary.set(
            f"已确认买入 {summary.get('purchaseQuantity', 0)} 个 / {money(summary.get('purchaseCopper', 0))}  ·  已发布 {summary.get('listedQuantity', 0)} 个（预计，不计收入）\n"
            f"已确认售出 {summary.get('soldQuantity', 0)} 个  ·  收入 {money(summary.get('grossCopper', 0))}  ·  手续费 {money(summary.get('feeCopper', 0))}{estimated}  ·  净利润 {profit_text}")
        self.accounting_table.delete(*self.accounting_table.get_children())
        labels = {"purchase": "已买入", "listing": "挂单预计", "sale": "已售出", "sale_review": "待核验", "cancel": "已撤回"}
        sources = {"actual_purchase": "已确认买入", "actual_weighted": "已记录买入均价", "manual": "手工成本", "unknown": "未知"}
        for entry in result.get("entries", []):
            kind = entry["kind"]
            label = labels.get(kind, kind)
            if kind == "sale_review" and entry.get("resolved"):
                label = "已核对"
            elif kind == "sale" and entry.get("adjustmentOf"):
                label = "成交补记"
            elif kind == "sale" and entry.get("incrementOf"):
                label = "分批售出"
            priced_sale = kind in {"listing", "sale"}
            fee = (money(entry.get("feeCopper")) + ("（估算）" if entry.get("feeSource") == "estimated" else "")) if priced_sale else "—"
            item_id = entry["itemId"]
            self.accounting_table.insert("", "end", values=(datetime.fromtimestamp(entry["at"]).strftime("%m-%d %H:%M:%S"),
                label, f"{self.item_names.get(item_id, '物品')} ({item_id})", entry["quantity"],
                money(entry.get("grossCopper")) if priced_sale else "—", money(entry.get("costCopper")), fee,
                money(entry.get("netProfitCopper")) if priced_sale else "—", sources.get(entry.get("costSource"), "未知")))
        notes = result.get("notes", [])
        if isinstance(notes, str):
            notes = [notes]
        prefix = "尚无升级后的可靠交易凭证。" if not result.get("available", False) else ""
        self._accounting_details = prefix + "挂单预计不算已售收入；未知成本不按零处理。仅显示最近 200 条，汇总按所选范围。\n\n" + "\n".join(notes)
        self.accounting_note.set(prefix + "挂单不计收入 · 未知成本不按零计 · 费用以标注为准 · 最近 200 条")
        self._fit_columns(self.accounting_table)

    def refresh_rules(self):
        if not self._view_visible():
            self._assistant_dirty = True
            return
        self._refresh_budget_hint()
        self._refresh_rule_rows()
        self._refresh_history_choices()
        if self._market_display is not None and self._view_visible("market"):
            self._refresh_market()
        elif self._market_display is not None:
            self._market_dirty = True

    def _search_rules_changed(self, *_):
        self.table._pager["page"] = 0
        self._refresh_rule_rows()

    def _clear_rule_search(self, event=None):
        self.rule_search.set("")
        return "break"

    def _refresh_rule_rows(self):
        query = self.rule_search.get().strip().casefold() if hasattr(self, "rule_search") else ""
        rows = []
        for index, rule in enumerate(self.rules):
            name = self.item_names.get(rule.itemId, "待游戏读取")
            if query and query not in str(rule.itemId) and query not in name.casefold():
                continue
            sell = "跟随市价" if rule.sellMode == "market" else "底价 " + self.core.copper_text(rule.sellMin)
            applied = next((r for r in self.driver.config.rules if r.itemId == rule.itemId), None)
            stop = getattr(self.driver, "stop", None)
            stopped = stop is not None and stop.is_set()
            waiting = self.driver.active and not stopped and getattr(self.driver, "waiting_ah", False)
            waiting_ui = self.driver.active and not stopped and getattr(self.driver, "waiting_ui", False)
            updating = getattr(self.driver, "updating", False) or (self._config_request is not None and self.driver.active)
            recovering = self.driver.active and not stopped and (getattr(self.driver, "recovering", False)
                or (not waiting and not waiting_ui and not updating and not self._latest_snapshot.get("running", False)))
            active = self.driver.active and not stopped
            state = rule_schedule_state(rule, applied, active, updating, waiting, waiting_ui, recovering,
                                        getattr(self.driver, "paused", False), getattr(self.driver, "pause_confirmed", False))
            buy_progress, sell_progress = rule_progress_text(rule, self._latest_snapshot)
            stage_price, bought, sold = rule_progress_sort(rule, self._latest_snapshot)
            values = (CHECKED if rule.enabled else UNCHECKED, rule.itemId, name,
                      CHECKED if rule.buyEnabled else UNCHECKED, rule_buy_price_text(rule, self._latest_snapshot, self.core), buy_progress,
                      CHECKED if rule.sellEnabled else UNCHECKED, sell, rule.sellBatch, f"{rule.sellDuration} 小时",
                      sell_progress, strategy_rule_text(rule), state)
            sort_values = (int(rule.enabled), rule.itemId, values[2], int(rule.buyEnabled),
                           stage_price, bought, int(rule.sellEnabled),
                           rule.sellMin if rule.sellMode == "floor" else -1, rule.sellBatch,
                           rule.sellDuration, sold, int(rule.strategyEnabled), state)
            rows.append(TableRow(str(index), values, rule.itemId, ("running",) if state == "运行中" else (), sort_values))
        self._set_table_rows(self.table, rows)
        self._refresh_rule_hint()

    def _refresh_rule_progress(self):
        if not hasattr(self, "table"):
            return
        pager = getattr(self.table, "_pager", None)
        if isinstance(pager, dict):
            updated = []
            rules_by_id = {rule.itemId: rule for rule in self.rules}
            for row in pager["rows"]:
                rule = rules_by_id.get(row.identity)
                if rule is None:
                    continue
                values = list(row.values)
                values[5], values[10] = rule_progress_text(rule, self._latest_snapshot)
                values[4] = rule_buy_price_text(rule, self._latest_snapshot, self.core)
                sort_values = list(row.sort_values)
                sort_values[4], sort_values[5], sort_values[10] = rule_progress_sort(rule, self._latest_snapshot)
                updated.append(TableRow(row.iid, tuple(values), row.identity, row.tags, tuple(sort_values)))
            self._set_table_rows(self.table, updated)
            return
        changed = set()
        for index, rule in enumerate(self.rules):
            row = str(index)
            if not self.table.exists(row):
                continue
            values = (*rule_progress_text(rule, self._latest_snapshot), rule_buy_price_text(rule, self._latest_snapshot, self.core))
            for key, value in zip(("buyCap", "sellProgress", "buyMax"), values):
                if self.table.set(row, key) != value:
                    self.table.set(row, key, value)
                    changed.add(key)
        if changed:
            self._fit_columns(self.table, keys=sorted(changed))

    def _refresh_rule_hint(self, event=None):
        if not hasattr(self, "rule_hint"):
            return
        selected = self._selected_rule_ids()
        if not self.rules:
            self.rule_hint.set("尚无物品规则。点击「＋ 添加」填写物品 ID；保存后再开始运行。")
        elif hasattr(self, "rule_search") and self.rule_search.get().strip() and not self.table._pager["rows"]:
            self.rule_hint.set("没有匹配的物品规则；修改搜索或点击「清空」显示全部。")
        elif not selected:
            self.rule_hint.set("Ctrl / Shift 多选，Ctrl+A 全选；跨页保留选中。数量单位为个；— 待查询，≥ 已确认下限。双击或右键可编辑。")
        elif len(selected) > 1:
            self.rule_hint.set(f"已选 {len(selected)} 个物品（跨页保留），顶部「删除」批量删除；编辑请只选一项，或右键指定物品。")
        else:
            rule = next(rule for rule in self.rules if rule.itemId in selected)
            item = next((i for i in self._latest_snapshot.get("items", []) if i["id"] == rule.itemId), None)
            prefix = ("暂停中 · 最近快照 · " if getattr(self.driver, "pause_confirmed", False) else
                      "暂停待确认 · 最近快照 · " if getattr(self.driver, "paused", False) else
                      "最近快照 · " if self.driver.active else "桌面已结束 · 最近快照 · ")
            if self.driver.active and getattr(self.driver, "recovering", False):
                prefix = "等待恢复 · 最近快照 · "
            elif self.driver.active and getattr(self.driver, "waiting_ah", False):
                prefix = "等待拍卖行 · 重开后自动继续 · 最近快照 · "
            elif self.driver.active and getattr(self.driver, "waiting_ui", False):
                prefix = "等待手动操作结束 · 最近快照 · "
            _, spent = self._purchase_progress(rule.itemId)
            bought = confirmed_run_bought(self._latest_snapshot, rule.itemId)
            item = {**(item or {}), "runBought": bought, "runBoughtKnown": bought is not None}
            progress = self._latest_snapshot.get("ruleProgress", {})
            baseline = progress.get("baselineAt") if progress.get("runId") == self._latest_snapshot.get("runId") else None
            try:
                sale_note = "；已售统计自 " + datetime.fromtimestamp(baseline).strftime("%m-%d %H:%M:%S") if baseline else "；已售等待首次完整查询"
            except (ValueError, TypeError, OverflowError, OSError):
                sale_note = "；已售统计起点待核实"
            self.rule_hint.set(prefix + rule_condition_text(rule, item, self.config.budget, spent) + sale_note)

    def _purchase_progress(self, item_id=None):
        snapshot = getattr(self, "_latest_snapshot", {})
        bought, _, spent = effective_buy_progress(snapshot, item_id)
        return bought, spent

    def _refresh_budget_hint(self):
        if not hasattr(self, "budget_hint"):
            return
        snapshot = getattr(self, "_latest_snapshot", {})
        _, _, effective_spent = effective_buy_progress(snapshot)
        spent, reserved = snapshot.get("runSpent", 0), snapshot.get("reservedSpent", 0)
        available = max(0, self.config.budget - effective_spent)
        note = f" · 未确认保留 {self.core.copper_text(reserved)}" if reserved else ""
        self.budget_hint.set(f"本轮已花 {self.core.copper_text(spent)}{note} · 可用 {self.core.copper_text(available)}")

    def _refresh_history_choices(self):
        index = self.history_select.current()
        old_id = self._history_item_ids[index] if 0 <= index < len(self._history_item_ids) else None
        accounting_index = self.accounting_select.current() if hasattr(self, "accounting_select") else 0
        old_accounting_id = self._history_item_ids[accounting_index - 1] if 0 < accounting_index <= len(self._history_item_ids) else None
        ids = list(dict.fromkeys([r.itemId for r in self.rules] + list(self.item_names)))
        self._history_item_ids = ids
        labels = [f"{item_id} · {self.item_names.get(item_id, '待游戏读取')}" for item_id in ids]
        self.history_select.configure(values=labels)
        if ids:
            self.history_select.current(ids.index(old_id) if old_id in ids else 0)
        else:
            self.history_item.set("")
        selected_id = ids[self.history_select.current()] if ids else None
        if old_id != selected_id and hasattr(self, "tabs") and self.tabs.select() == str(self.history_panel):
            self.load_history()
        if hasattr(self, "accounting_select"):
            choices = ["全部物品", *labels]
            self.accounting_select.configure(values=choices)
            self.accounting_select.current(ids.index(old_accounting_id) + 1 if old_accounting_id in ids else 0)
            submitted_day, submitted_id = self._accounting_filter
            if submitted_id is not None and submitted_id not in ids:
                self._accounting_filter = (submitted_day, None)
                self.load_accounting(automatic=True)

    def update_names(self, items):
        changed = False
        for item in items:
            name, item_id = item["name"], item["id"]
            if name and name not in (str(item_id), f"物品 {item_id}") and self.item_names.get(item_id) != name:
                self.item_names[item_id] = name
                changed = True
        if changed:
            self.refresh_rules()
            try:
                temporary = self.names_path.with_name(self.names_path.name + ".new")
                temporary.write_text(json.dumps(self.item_names, ensure_ascii=False), encoding="utf-8")
                os.replace(temporary, self.names_path)
            except OSError:
                self.status.set("名称已显示，但本地名称缓存未能保存")

    def read_config(self, rules=None):
        try:
            budget = self.budget.get()
        except ValueError as exc:
            raise self.core.ValidationError(f"本轮买入预算：{exc}") from None
        return self.core.Config.parse({"interval": self.interval.get().strip(), "interval_max": self.interval_max.get().strip(), "budget": budget,
            "jump_interval": self.interval.get().strip() if self.jump_enabled.get() else 0,
            "jump_interval_max": self.interval_max.get().strip() if self.jump_enabled.get() else 0,
            "game_exe": self.config.game_exe, "rules": [asdict(r) for r in (self.rules if rules is None else rules)]})

    def _save_rules(self, rules):
        config = self.read_config(rules)
        self.core.save_config(self.config_path, config)
        self.config, self.rules = config, list(config.rules)
        self._config_update_failed = False
        try:
            self._config_request = self.driver.update_config(config)
        except Exception:
            self._config_update_failed = True
            self.refresh_rules()
            raise
        self.refresh_rules()
        self.status.set("规则已保存，正在安全更新；当前运行、暂停、等待或结束状态保持不变。")

    def _save_jump_if_changed(self, event=None):
        if event is not None:
            focused = self.root.focus_get()
            if isinstance(focused, ttk.Entry) and str(focused.cget("textvariable")) in {str(self.jump), str(self.jump_max)}:
                return
        expected = (str(self.config.interval), str(self.config.interval_max))
        if (self.jump.get().strip(), self.jump_max.get().strip()) != expected or self.jump_enabled.get() != bool(self.config.jump_interval):
            self.save_settings()

    def save_settings(self):
        try:
            self._save_rules(self.rules)
        except (self.core.ValidationError, OSError) as exc:
            messagebox.showerror("保存或应用失败", str(exc), parent=self.root)

    def toggle_rule(self, event):
        if self.table.identify_region(event.x, event.y) != "cell":
            return
        row, column = self.table.identify_row(event.y), self._rule_column(event.x)
        item_id = self._rule_row_id(row)
        pager = getattr(self.table, "_pager", None)
        if item_id is not None and isinstance(pager, dict) and pager.get("multiselect"):
            self._remember_table_selection(self.table)
            modifiers = getattr(event, "state", 0)
            if modifiers & 5:
                if modifiers & 1:
                    ordered = [row.identity for row in self._ordered_table_rows(self.table)]
                    anchor = pager.get("anchor")
                    anchor = anchor if anchor in ordered else item_id
                    start, end = sorted((ordered.index(anchor), ordered.index(item_id)))
                    selection = set(ordered[start:end + 1])
                    pager["selected_ids"] = pager["selected_ids"] | selection if modifiers & 4 else selection
                else:
                    pager["selected_ids"].symmetric_difference_update({item_id})
                    pager["anchor"] = item_id
                pager["selected"] = item_id if item_id in pager["selected_ids"] else None
                self._show_table_page(self.table)
                self._refresh_rule_hint()
                return "break"
            pager["selected_ids"] = {item_id}
            pager["selected"] = pager["anchor"] = item_id
            self._show_table_page(self.table)
        if row and column in RULE_TOGGLES:
            index = next((n for n, rule in enumerate(self.rules) if rule.itemId == item_id), None)
            if index is not None:
                self._toggle_rule(index, column)
            return "break"

    def _rule_row_id(self, iid):
        pager = getattr(self.table, "_pager", None)
        if isinstance(pager, dict):
            return next((row.identity for row in pager["signature"] or () if row.iid == iid), None)
        try:
            return self.rules[int(iid)].itemId if int(iid) >= 0 else None
        except (ValueError, TypeError, IndexError):
            return None

    def _selected_rule_ids(self):
        pager = getattr(self.table, "_pager", None)
        if isinstance(pager, dict) and pager.get("multiselect"):
            self._remember_table_selection(self.table)
            return {rule.itemId for rule in self.rules if rule.itemId in pager["selected_ids"]}
        return {item_id for iid in self.table.selection() if (item_id := self._rule_row_id(iid)) is not None}

    def _select_all_rules(self, event=None):
        pager = self.table._pager
        pager["selected_ids"] = {row.identity for row in pager["rows"]}
        pager["selected"] = next(iter(pager["selected_ids"]), None)
        self._show_table_page(self.table)
        self._refresh_rule_hint()
        return "break"

    def _rule_menu(self, event):
        if self.table.identify_region(event.x, event.y) != "cell":
            return "break"
        item_id = self._rule_row_id(self.table.identify_row(event.y))
        if item_id is None:
            return "break"
        previous = getattr(self, "_rule_context_menu", None)
        if previous is not None:
            previous.destroy()
        menu = self._rule_context_menu = tk.Menu(self.table, tearoff=False)
        menu.add_command(label="编辑此物品", command=lambda: self.edit_rule(target_id=item_id))
        menu.add_command(label="删除此物品", command=lambda: self.delete_rule(target_ids={item_id}))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def _rule_column(self, x):
        column = self.table.identify_column(x)
        if not column.startswith("#") or not column[1:].isdigit():
            return None
        index = int(column[1:]) - 1
        columns = self.table["columns"]
        return columns[index] if 0 <= index < len(columns) else None

    def _toggle_selected(self, event):
        selected = self._selected_rule_ids()
        if len(selected) == 1:
            index = next(n for n, rule in enumerate(self.rules) if rule.itemId in selected)
            self._toggle_rule(index, "enabled")
        elif selected:
            self.status.set("空格切换启用时请只选一个物品；多选可使用顶部「删除」。")
        return "break"

    def _toggle_rule(self, index, key):
        try:
            values = asdict(self.rules[index])
            values[key] = not values[key]
            rules = list(self.rules)
            rules[index] = self.core.Rule.parse(values)
            self._save_rules(rules)
            self._select_rule(rules[index].itemId, index)
        except (self.core.ValidationError, OSError) as exc:
            messagebox.showerror("规则保存或应用失败", str(exc), parent=self.root)

    def _select_rule(self, item_id, index):
        pager = getattr(self.table, "_pager", None)
        if isinstance(pager, dict):
            ordered = self._ordered_table_rows(self.table)
            position = next((n for n, row in enumerate(ordered) if row.identity == item_id), None)
            pager["selected"] = item_id if position is not None else None
            if pager.get("multiselect"):
                pager["selected_ids"] = {item_id} if position is not None else set()
                pager["anchor"] = item_id if position is not None else None
            if position is not None:
                pager["page"] = position // PAGE_SIZE
            self._show_table_page(self.table)
        else:
            self.table.selection_set(str(index))
        self._refresh_rule_hint()

    def _double_rule(self, event):
        if (self.table.identify_region(event.x, event.y) == "cell"
                and self._rule_column(event.x) not in RULE_TOGGLES):
            item_id = self._rule_row_id(self.table.identify_row(event.y))
            if item_id is not None:
                self.edit_rule(target_id=item_id)
        return "break"

    def edit_rule(self, adding=False, *, target_id=None):
        selection = set() if adding else {target_id} if target_id is not None else self._selected_rule_ids()
        if not adding and not selection:
            self.status.set("请先选中要编辑的物品，或点击「＋ 添加」。")
            return
        if not adding and len(selection) != 1:
            self.status.set("编辑时请只选一个物品，或右键指定要编辑的物品。")
            return
        if adding and len(self.rules) >= 30:
            messagebox.showerror("规则上限", "最多保存 30 个物品。", parent=self.root)
            return
        target_id = None if adding else next(iter(selection))
        index = None if adding else next((n for n, rule in enumerate(self.rules) if rule.itemId == target_id), None)
        if not adding and index is None:
            self.status.set("该物品规则已不存在，请重新选择。")
            return
        rule = self.core.Rule(1) if adding else self.rules[index]
        dialog = tk.Toplevel(self.root)
        dialog.title("添加物品 · 独立规则" if adding else f"编辑物品 · {self.item_names.get(rule.itemId, '待游戏读取')}（{rule.itemId}）")
        dialog.transient(self.root)
        dialog.resizable(True, True)
        width = min(660, dialog.winfo_screenwidth() - 80)
        height = min(660, max(420, self.root.winfo_height() - 40), dialog.winfo_screenheight() - 100)
        dialog.geometry(f"{width}x{height}")
        dialog.minsize(540, 420)
        body = ttk.Frame(dialog, padding=14)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)
        top = ttk.Frame(body)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        ttk.Label(top, text="物品 ID").pack(side="left")
        item_id = tk.StringVar(value="" if adding else str(rule.itemId))
        def update_title(*_):
            text = item_id.get().strip()
            name = self.item_names.get(int(text), "待游戏读取") if text.isascii() and text.isdecimal() else "待填写 ID"
            dialog.title(f"{'添加' if adding else '编辑'}物品 · {name}" + (f"（{text}）" if text else ""))
        item_id.trace_add("write", update_title)
        entry = ttk.Entry(top, textvariable=item_id, width=13)
        entry.pack(side="left", padx=(8, 18))
        variables = {name: tk.BooleanVar(value=getattr(rule, name)) for name in
                     ("enabled", "buyEnabled", "sellEnabled", "filterEnabled", "strategyEnabled")}
        ttk.Checkbutton(top, text="启用此物品", variable=variables["enabled"]).pack(side="left")
        book = ttk.Notebook(body)
        book.grid(row=1, column=0, sticky="nsew")
        pages = [ScrollPage(book) for _ in range(3)]
        buy, sell, costs = (page.content for page in pages)
        for page, title in zip(pages, ("买入", "卖出", "成本与利润")):
            book.add(page, text=title)
        money, numbers = {}, {}

        def amount(frame, row, key, label):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=7, padx=(0, 18))
            money[key] = MoneyInput(frame, self.core, getattr(rule, key))
            money[key].grid(row=row, column=1, sticky="w")

        def number(frame, row, key, label):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=7, padx=(0, 18))
            numbers[key] = tk.StringVar(value=str(getattr(rule, key)))
            ttk.Entry(frame, textvariable=numbers[key], width=12).grid(row=row, column=1, sticky="w")

        ttk.Checkbutton(buy, text="允许买入", variable=variables["buyEnabled"]).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        ttk.Label(buy, text=f"按序买满当前阶段，再执行下一阶段；最多 {self.core.MAX_BUY_STAGES} 阶段。",
                  style="Muted.TLabel", wraplength=430).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 10))
        buy_progress = tk.StringVar()
        buy_stages = None
        def update_buy_progress(*_, structure=False):
            if buy_stages is None:
                return
            if structure:
                pages[0].bind_scrolling()
            raw_id = item_id.get().strip()
            parsed_id = int(raw_id) if raw_id.isascii() and raw_id.isdecimal() else None
            bought, reserved, _ = effective_buy_progress(self._latest_snapshot, parsed_id)
            if parsed_id is None:
                text = "本轮已买：请填写物品 ID"
            else:
                try:
                    draft = self.core.Rule.parse({**asdict(rule), **buy_stages.get()})
                    progress = draft.buy_progress((bought or 0) + reserved)
                    if bought is None:
                        text = f"本轮已买：待查询 · 总上限 {progress.total_cap} 个"
                    elif not draft.buyStages:
                        text = f"本轮已买 {bought} 个 · 按填写上限还可买 {progress.remaining} 个"
                    else:
                        text = (f"本轮已买 {bought} / 总上限 {progress.total_cap} 个 · "
                                f"阶段 {progress.index}/{progress.count} {'占用' if reserved else '已买'} {progress.bought}/{progress.stage.buyCap}，"
                                f"还可买 {progress.remaining} 个")
                except ValueError:
                    text = "本轮已买：待查询" if bought is None else f"本轮已买 {bought} 个"
                    text += " · 请完整填写各阶段条件"
            if reserved:
                text += f" · 未确认保留 {reserved} 个（计入可用额度）"
            buy_progress.set(text)
        buy_stages = BuyStagesInput(buy, self.core, rule, update_buy_progress)
        buy_stages.grid(row=2, column=0, columnspan=2, sticky="ew")
        item_id.trace_add("write", update_buy_progress)
        update_buy_progress()
        ttk.Label(buy, textvariable=buy_progress, style="Muted.TLabel", wraplength=430).grid(row=3, column=0, columnspan=2, sticky="w", pady=(12, 4))
        ttk.Label(buy, text="填写价格和批量后，还须勾选「允许买入」。\n每个阶段的上限单独累计，总上限为各阶段相加。\n当前阶段最高价或单批数量为 0 时停等，不跳过。\n每次明确点击「开始运行」，从阶段 1 重新计算本轮数量和预算。\n修改规则、查价、重开拍卖行或自动恢复都不会重置。\n修改条件后按本轮已买总量重新确定阶段；历史累计与账本保留。", style="Muted.TLabel", wraplength=430).grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 4))
        ttk.Checkbutton(sell, text="允许卖出", variable=variables["sellEnabled"]).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        mode = tk.StringVar(value=rule.sellMode)
        ttk.Radiobutton(sell, text="跟随有效市价", value="market", variable=mode).grid(row=1, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Radiobutton(sell, text="跟随有效市价，但不低于指定底价", value="floor", variable=mode).grid(row=2, column=0, columnspan=2, sticky="w", pady=4)
        amount(sell, 3, "sellMin", "指定底价 / 个")
        number(sell, 4, "sellBatch", "每批上架数量")
        duration_values = {f"{hours} 小时": hours for hours in self.core.AUCTION_DURATIONS}
        duration = tk.StringVar(value=f"{rule.sellDuration} 小时")
        ttk.Label(sell, text="上架时长").grid(row=5, column=0, sticky="w", pady=7, padx=(0, 18))
        ttk.Combobox(sell, textvariable=duration, values=tuple(duration_values), state="readonly", width=12).grid(row=5, column=1, sticky="w")
        amount(sell, 6, "sellFallback", "无挂单时售价 / 个")
        number(sell, 7, "maxListed", "我的在售数量上限")
        ttk.Label(sell, text="每批为 0 时不卖；允许卖出时，在售上限须大于 0。\n无单售价仅在市场完全无挂单时使用；0 表示不挂。", style="Muted.TLabel").grid(row=8, column=0, columnspan=2, sticky="w", pady=(6, 12))
        ttk.Separator(sell).grid(row=9, column=0, columnspan=2, sticky="ew", pady=6)
        ttk.Label(sell, text="有效市价过滤 · 仅此物品", style="Section.TLabel").grid(row=10, column=0, columnspan=2, sticky="w", pady=6)
        number(sell, 11, "minSellers", "每个价位：卖家人数 ≥")
        number(sell, 12, "minQuantity", "每个价位：物品数量 ≥")
        ttk.Label(sell, text="人数与数量都须达标；可靠人数下界达标也可通过。\n「≥N人」表示至少N人，不是精确人数。证据不足时等待。\n行情被过滤时，不使用无单售价，也不影响买入条件。", style="Muted.TLabel", wraplength=460).grid(row=13, column=0, columnspan=2, sticky="w", pady=(6, 12))
        ttk.Separator(sell).grid(row=14, column=0, columnspan=2, sticky="ew", pady=6)
        ttk.Checkbutton(sell, text="开启策略挂单 · 仅此物品", variable=variables["strategyEnabled"]).grid(row=15, column=0, columnspan=2, sticky="w", pady=6)
        ttk.Label(sell, text="有在售时，每个查价间隔最多跟挂 1 批。\n本人领先且有效市价未降低：不追加。\n前方有别人，或有效市价降低：跟挂一批。\n确认全部售完后，重新核价并及时补一批。\n仍须达到底价，不超过在售上限和背包库存。\n证据暂缺会有限补查；撤单或消失不算售完。\n多个物品按批轮流处理，交易逐笔确认。", style="Muted.TLabel", wraplength=460).grid(row=16, column=0, columnspan=2, sticky="w", pady=(6, 10))
        ttk.Label(costs, text="手工成本 / 个（可留空）").grid(row=0, column=0, sticky="w", pady=8, padx=(0, 16))
        money["costCopper"] = MoneyInput(costs, self.core, getattr(rule, "costCopper", None), optional=True)
        money["costCopper"].grid(row=0, column=1, sticky="w")
        ttk.Label(costs, text="估计手续费 / %").grid(row=1, column=0, sticky="w", pady=8)
        fee = tk.StringVar(value=f"{getattr(rule, 'feeBps', 500) / 100:g}")
        ttk.Entry(costs, textvariable=fee, width=12).grid(row=1, column=1, sticky="w")
        ttk.Label(costs, text="有已记录买入凭证时，整批使用数量加权参考均价。\n没有可靠买入凭证时才使用手工成本，不按库存批次混合成本。\n全空表示手工成本未知；明确输入 0 表示零成本。\n手续费只用于估计，不替代游戏实际扣款。", style="Muted.TLabel", wraplength=460).grid(row=2, column=0, columnspan=2, sticky="w", pady=16)

        def save():
            try:
                money_labels = {"buyMax": "最高买入价", "sellMin": "指定底价", "sellFallback": "无挂单时售价", "costCopper": "手工成本"}
                amounts = {}
                for key, widget in money.items():
                    try:
                        amounts[key] = widget.get()
                    except ValueError as exc:
                        raise self.core.ValidationError(f"{money_labels[key]}：{exc}") from None
                value = {**asdict(rule), **buy_stages.get(), "itemId": item_id.get().strip(), "sellMode": mode.get(),
                         "sellDuration": duration_values.get(duration.get()),
                         "feeBps": fee_basis_points(fee.get()),
                         **{key: var.get() for key, var in variables.items()},
                         **amounts,
                         **{key: var.get().strip() for key, var in numbers.items()}}
                parsed = self.core.Rule.parse(value)
                current_index = None if adding else next((n for n, item in enumerate(self.rules) if item.itemId == target_id), None)
                if not adding and current_index is None:
                    raise self.core.ValidationError("该物品规则已删除，未保存；请关闭窗口后重新选择。")
                if any(item.itemId == parsed.itemId for n, item in enumerate(self.rules) if n != current_index):
                    raise self.core.ValidationError("该物品 ID 已存在")
                rules = list(self.rules)
                if adding:
                    if len(rules) >= 30:
                        raise self.core.ValidationError("最多保存 30 个物品。")
                    rules.append(parsed)
                else:
                    rules[current_index] = parsed
                self._save_rules(rules)
                self._select_rule(parsed.itemId, len(rules) - 1 if adding else current_index)
                dialog.destroy()
            except (ValueError, OSError) as exc:
                messagebox.showerror("规则保存或应用失败", str(exc), parent=dialog)

        bar = ttk.Frame(body)
        bar.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(bar, text="内容可滚动 · 保存应用于此物品", style="Muted.TLabel").pack(side="left")
        ttk.Button(bar, text="保存规则", style="Accent.TButton", command=save).pack(side="right")
        ttk.Button(bar, text="取消", command=dialog.destroy).pack(side="right", padx=8)
        for page in pages:
            page.bind_scrolling()
        dialog.grab_set()
        dialog.bind("<Escape>", lambda event: dialog.destroy())
        entry.focus_set()

    def delete_rule(self, *, target_ids=None):
        selected = self._selected_rule_ids() if target_ids is None else set(target_ids)
        selected.intersection_update(rule.itemId for rule in self.rules)
        if not selected:
            self.status.set("请先选中要删除的物品。")
            return
        descriptions = [f"{self.item_names.get(rule.itemId, '未读取名称')}（{rule.itemId}）" for rule in self.rules if rule.itemId in selected]
        prompt = (f"删除 {descriptions[0]} 的规则？" if len(selected) == 1 else
                  f"删除选中的 {len(selected)} 个物品规则（含其他页）？\n" + "、".join(descriptions))
        if messagebox.askyesno("确认删除规则", prompt + "\n\n确认后会安全更新规则，不撤回已有挂单，也不清空交易计数、历史与账本。", parent=self.root):
            try:
                self._save_rules([rule for rule in self.rules if rule.itemId not in selected])
            except (self.core.ValidationError, OSError) as exc:
                messagebox.showerror("删除未保存", str(exc), parent=self.root)

    def install_addon(self):
        if self.driver.active or getattr(self.driver, "paused", False) or getattr(self, "_operation_request", None) is not None:
            self.status.set("请先结束当前操作，再安装插件。")
            return
        if getattr(self, "_installer_dialog", None) is not None:
            self._installer_dialog.window.lift()
            return
        pairing_code = simpledialog.askstring("安装插件", "输入配对码", parent=self.root, show="*")
        if pairing_code is None:
            return
        if pairing_code != "in":
            messagebox.showerror("配对失败", "配对码不正确，未开始安装", parent=self.root)
            return
        from installer_ui import InstallerDialog
        self._installer_dialog = InstallerDialog(self)

    def issue(self, operation):
        if getattr(self, "_installer_dialog", None) is not None:
            self.status.set("请先关闭插件安装窗口。")
            return
        if getattr(self, "_operation_request", None) is not None:
            self.status.set("正在处理上一项操作，请等待完成；结束和 F12 随时可用。")
            return
        if operation == "START" and self.driver.active:
            self.status.set("已开始，正在等待恢复；无需再次开始。" if getattr(self.driver, "recovering", False)
                            else "已开始，正在等待拍卖行；重新打开后自动继续。" if getattr(self.driver, "waiting_ah", False)
                            else "已开始，等待手动操作结束后自动继续。" if getattr(self.driver, "waiting_ui", False)
                            else "已经在运行；修改后点击保存设置即可应用。")
            return
        if getattr(self.driver, "paused", False) and operation != "RESUME":
            self.status.set("本轮已暂停；点击“暂停中”继续，或点击结束后重新开始。")
            return
        try:
            config = self.read_config()
            if operation in {"START", "SCAN"} and not any(r.enabled for r in config.rules):
                self.driver.pause()
                self.status.set("没有启用的物品。已结束，不查价、不交易。")
                return
            self.core.save_config(self.config_path, config)
            self.config = config
            operation_generation = self.driver.generation
            request = (self.driver.submit(operation, config, resume=True, generation=self.driver.generation)
                       if operation == "RESUME" else self.driver.submit(operation, config))
            self._operation_request = (request, operation)
            self._operation_generation = operation_generation
            self.status.set("正在开始运行…" if operation == "START" else "正在继续本轮，等待游戏确认…"
                            if operation == "RESUME" else "正在查询行情…")
            self._update_controls()
        except (self.core.ValidationError, self.core.BridgeError, OSError) as exc:
            self.status.set("操作未执行：" + str(exc))
            messagebox.showerror("操作未执行", str(exc), parent=self.root)

    def toggle_run(self):
        if self._pending_operation() is not None:
            self._hold_run()
            return
        if getattr(self.driver, "paused", False):
            if not self.driver.pause_confirmed:
                try:
                    self.driver.retry_pause()
                    self.status.set("已重试暂停，等待游戏确认；确认前不会继续本轮。")
                except (self.core.ValidationError, self.core.BridgeError, OSError) as exc:
                    self.status.set("暂停仍未确认，可再次点击「重试暂停」；" + str(exc))
                self._update_controls()
                return
            self.issue("RESUME")
        elif self.driver.active and not (getattr(self.driver, "stop", None) is not None and self.driver.stop.is_set()):
            self._hold_run()
        else:
            self.issue("START")

    def _hold_run(self):
        try:
            self.driver.hold()
            # hold advances the driver generation. Its cancelled request may finish later.
            self._operation_request = None
            self.status.set("本地已暂停，等待游戏确认；原开始意图、本轮预算、计数与买入阶段保留。")
        except (self.core.ValidationError, self.core.BridgeError, OSError) as exc:
            self.status.set("暂停未完成：" + str(exc))
            messagebox.showerror("暂停未完成", str(exc), parent=self.root)
        self._update_controls()
        self.refresh_rules()
        self._refresh_metrics()

    def pause(self):
        self.driver.pause()
        self.status.set("桌面操作已结束；重开拍卖行不会恢复。下次开始建立新一轮，历史计数保留。")
        self._update_controls()
        self._refresh_metrics()
        self._refresh_rule_hint()

    def _update_controls(self):
        pending = self._pending_operation()
        busy = pending is not None
        paused = getattr(self.driver, "paused", False)
        confirmed = getattr(self.driver, "pause_confirmed", False)
        stop = getattr(self.driver, "stop", None)
        active = self.driver.active and not (stop is not None and stop.is_set())
        if hasattr(self, "install_button"):
            self.install_button.configure(state="disabled" if busy or active or paused else "normal")
        if hasattr(self, "start_button"):
            pending_text = {"START": "正在开始 · 点击暂停", "SCAN": "正在查价 · 点击暂停",
                            "RESUME": "正在继续 · 点击暂停"}
            text = (pending_text.get(pending[1], "正在处理 · 点击暂停") if pending else "暂停中" if paused and confirmed
                    else "重试暂停" if paused
                    else "运行中" if active else "开始运行")
            self.start_button.configure(text=text, state="normal")
            self.scan_button.configure(state="disabled" if busy or paused else "normal")

    def _request_result(self, result):
        pending = self._pending_operation()
        if pending and (result.get("request"), result.get("operation")) == pending:
            self._operation_request = None
            if pending[1] == "RESUME" and not result.get("ok") and getattr(self.driver, "paused", False):
                error = result.get("error") or "尚未收到继续运行的完整回执"
                self.status.set("继续未完成：" + error)
                messagebox.showerror("继续未完成", error, parent=self.root)
            self._update_controls()
            self._refresh_metrics()
            return
        if result.get("operation") == "CONFIG_UPDATE":
            if result.get("request") != self._config_request:
                return
            self._config_request = None
            if result.get("ok"):
                self._config_update_failed = False
                if getattr(self.driver, "paused", False):
                    message = "设置已保存；本轮保持暂停，继续时应用，预算与计数保留。"
                elif getattr(self.driver, "active", False) and getattr(self.driver, "recovering", False):
                    message = "规则已保存，当前等待恢复；恢复后在下一笔交易前应用。"
                elif getattr(self.driver, "active", False) and getattr(self.driver, "waiting_ah", False):
                    message = "规则已保存，当前等待拍卖行；重新打开后按新规则继续。"
                elif getattr(self.driver, "active", False) and getattr(self.driver, "waiting_ui", False):
                    message = "规则已保存，等待手动操作结束后按新规则继续。"
                else:
                    message = "规则已安全更新，继续按当前调度状态运行。" if result.get("applied") else "设置已保存。当前保持结束，下一次开始时应用。"
            elif result.get("superseded"):
                message = "本次更新已由较新的规则替代。"
            else:
                self._config_update_failed = True
                message = "设置已保存，但更新未完成：" + str(result.get("error", "未收到应用确认"))
            self.status.set(message)
            self.refresh_rules()
            return

    def _pending_operation(self):
        pending = getattr(self, "_operation_request", None)
        generation = getattr(self, "_operation_generation", None)
        if pending and generation is not None and generation != self.driver.generation:
            self._operation_request = None
            return None
        return pending

    def _pause_state(self, data):
        if data.get("generation") != self.driver.generation:
            return
        state = data.get("state")
        if state == "paused" and self.driver.paused and self.driver.pause_confirmed:
            self.status.set("本轮已暂停；点击“暂停中”继续原轮，预算、计数与买入阶段保留。")
        elif state == "unconfirmed" and self.driver.paused:
            self.status.set("本地已暂停，游戏暂停尚未确认；可点击「重试暂停」，或点击结束。" + str(data.get("error", "")))
        elif state == "pending" and self.driver.paused and not self.driver.pause_confirmed:
            self.status.set("本地已暂停，正在等待游戏确认；可点击「重试暂停」。")
        elif state == "running" and self.driver.active and not self.driver.paused:
            self.status.set("已继续本轮运行，预算、计数与买入阶段保留。")
        self._update_controls()

    def _tab_changed(self, event=None):
        if hasattr(self, "workspace"):
            self._schedule_layout()
        self._resume_view()

    def _read(self, kind, args, *, automatic=False):
        if self._closed:
            return
        if automatic:
            active = self._read_active
            prior = self._read_pending.get(kind)
            if prior is None and active is not None and active[0] == kind:
                prior = active[1:]
            if prior is not None and prior[0] == self._read_generation[kind]:
                old_args = prior[1]
                same = (old_args[0] == args[0] and old_args[2] - old_args[1] == args[2] - args[1]
                        if kind == "history" else old_args == args)
                if same:
                    # Keep the in-flight result publishable; retain one latest
                    # refresh instead of invalidating every slow read forever.
                    self._read_pending[kind] = (prior[0], args)
                    return
        self._read_generation[kind] += 1
        self._read_pending[kind] = (self._read_generation[kind], args)
        self._start_read()

    def _start_read(self):
        if self._closed or self._read_busy or not self._read_pending:
            return
        kind = next((kind for kind in self._read_pending if self._view_visible(kind)), None)
        if kind is None:
            return
        generation, args = self._read_pending.pop(kind)
        self._read_busy = True
        self._read_active = (kind, generation, args)
        directory, results = self.core.ROOT, self.read_results

        def worker():
            try:
                from market_history import load_history
                if kind == "history":
                    result = load_history(directory, args[0], args[1], args[2], max_points=1600, newest=True)
                elif kind == "logs":
                    from trade_log import load_trade_log
                    options = {"before_id": args[2]} if args[1] == "older" else {"after_id": args[2]} if args[1] == "newer" else {}
                    result = load_trade_log(directory, min_id=args[3], max_id=args[4], limit=200, **options)
                else:
                    from accounting import load_accounting
                    result = load_accounting(directory, day=args[0], item_id=args[1], limit=200)
            except Exception:
                result = {"error": "读取本地记录失败；文件已保留。"}
            results.put((kind, generation, args, result))

        self._read_thread = threading.Thread(target=worker, name="WAA-history-reader", daemon=True)
        self._read_thread.start()

    def _poll_reads(self):
        if self._closed:
            return
        try:
            while True:
                kind, generation, args, result = self.read_results.get_nowait()
                self._read_busy = False
                self._read_active = None
                if generation == self._read_generation[kind]:
                    if self._view_visible(kind):
                        self._apply_read(kind, args, result)
                    else:
                        self._deferred_reads[kind] = generation, args, result
                self._start_read()
        except queue.Empty:
            pass

    def _apply_read(self, kind, args, result):
        if kind == "history":
            self._history_result(args, result)
        elif kind == "logs":
            self._logs_result(args, result)
        else:
            self._accounting_result(result)

    def _history_dependency(self):
        index = self.history_select.current()
        if not 0 <= index < len(self._history_item_ids):
            return None
        item_id = self._history_item_ids[index]
        snapshot = self._latest_snapshot
        item = next((item for item in snapshot.get("items", ()) if item["id"] == item_id), {})
        identity = query_identity(snapshot, item)
        return (snapshot.get("session"), item_id, identity) if identity is not None else None

    def _roll_history_window(self):
        end = time.time()
        start = end - WINDOWS[self.history_window.get()]
        self._history_range = (start, end)
        self.viewport.update_bounds(start, end)
        self._candle_cache.clear()
        self.chart_interaction.schedule()

    def load_history(self, *, automatic=False):
        index = self.history_select.current()
        if not 0 <= index < len(self._history_item_ids):
            self._read_generation["history"] += 1
            self._read_pending.pop("history", None)
            self._history_request_key = None
            self._history_read_notice = " · 没有可查询的物品"
            self._history_points = []
            self._candle_cache.clear()
            self.draw_chart()
            self.history_info.set("没有可查询的物品。")
            return
        key = (self._history_item_ids[index], self.history_window.get())
        if key != getattr(self, "_history_request_key", None):
            self._history_points = []
            self._history_read_notice = ""
            self._candle_cache.clear()
            self._reset_view_on_read = True
            self.draw_chart()
        self._history_request_key = key
        self._history_signature = self._history_dependency()
        self._history_read_failed = False
        end = time.time()
        start = end - WINDOWS[self.history_window.get()]
        self.history_info.set("正在读取本地查询记录…")
        self._read("history", (self._history_item_ids[index], start, end), automatic=automatic)

    def _history_result(self, args, result):
        if "error" in result:
            self._history_read_failed = True
            self._history_read_notice = " · " + result["error"] + (" 当前保留上次结果。" if self._history_points else "")
            self.draw_chart()
            return
        self._history_read_failed = False
        self._history_range = (args[1], args[2])
        self.viewport.update_bounds(args[1], args[2], reset=getattr(self, "_reset_view_on_read", False))
        self._reset_view_on_read = False
        self._candle_cache.clear()
        self._history_points = sorted(result["points"], key=lambda p: p["at"])
        suffix = " · 读取达到上限" if result.get("truncated") else ""
        if set(result.get("issues", ())) & {"partial_line", "malformed_line", "read_error"}:
            suffix += " · 部分记录不可读"
        self._history_read_notice = suffix
        self.draw_chart()

    def _price_status(self, item):
        status = item.get("priceStatus", "unknown")
        return {"valid": "有效", "empty": "无挂单", "filtered": "已过滤", "unknown": "未确认",
                "incomplete": "查询未完成", "disabled": "已停用", "stale": "行情失效", "unsupported": "接口未支持"}.get(status, "未确认")

    def draw_chart(self):
        if not self._view_visible("history"):
            return
        self.chart.delete("all")
        width, height = self.chart.winfo_width(), self.chart.winfo_height()
        start, end = self.viewport.start, self.viewport.end
        seconds = candle_period(end - start, self.history_period.get())
        if seconds not in self._candle_cache:
            self._candle_cache[seconds] = build_candles(self._history_points, *self._history_range, seconds)
        candles = [c for c in self._candle_cache[seconds] if c["end"] > start and c["at"] <= end]
        self._history_candles = candles
        self._plot = None
        self._candle_boxes = []
        samples = sum(candle["samples"] for candle in candles)
        period_text = f"{seconds // 3600} 小时" if seconds % 3600 == 0 else f"{seconds // 60} 分钟"
        self.history_info.set(f"有效市价 · {period_text}/根 · {len(candles)} 根 / {samples} 次真实采样 · 缺失不补齐 · 非成交价或成交量{self._history_read_notice}")
        if width < 20 or height < 20:
            return
        if width < 240 or height < 95:
            self.chart.create_text(width / 2, height / 2, text="拉高此区域可查看 K 线", fill="#888891")
            return
        ticks = price_axis_ticks([candle[key] for candle in candles for key in ("low", "high")]) if candles else ()
        low, high = (ticks[0], ticks[-1]) if ticks else (None, None)
        left, top, right, bottom = 116, 33, width - 22, height - 31
        half_width = max(1.5, min(10, seconds / max(1, end - start) * (right - left) * .31))

        def price_y(price):
            return bottom - (price - low) / (high - low) * (bottom - top)

        def time_x(at):
            return left + (at - start) / max(1, end - start) * (right - left)

        self._plot = (left, top, right, bottom, start, end, low, high, seconds, half_width)
        self.chart.create_text(left, 14, text="OHLC · 有效市价 / 个", anchor="w", fill="#525966", font=("Microsoft YaHei UI", 9))
        self.chart.create_text(right - 50, 14, text="红涨", anchor="e", fill="#d74f58", font=("Microsoft YaHei UI", 8))
        self.chart.create_text(right, 14, text="绿跌", anchor="e", fill="#279b78", font=("Microsoft YaHei UI", 8))
        for tick in ticks:
            y = price_y(tick)
            self.chart.create_line(left, y, right, y, fill="#edf0f4")
            self.chart.create_text(left - 9, y, text=self.core.copper_text(tick), anchor="e", fill="#7a828f", font=("Microsoft YaHei UI", 8))
        for fraction in (0, .25, .5, .75, 1):
            x = left + fraction * (right - left)
            self.chart.create_line(x, top, x, bottom, fill="#f1f3f6")
        if not candles:
            empty_text = "此时段无有效报价，可滚轮缩放或拖动查看其它时段" if self._history_points else "暂无真实查询记录"
            self.chart.create_text((left + right) / 2, (top + bottom) / 2, text=empty_text,
                                   fill="#888891", font=("Microsoft YaHei UI", 10))
        for candle in candles:
            visible_start, visible_end = max(start, candle["at"]), min(end, candle["end"])
            x = min(right - half_width, max(left + half_width, time_x((visible_start + visible_end) / 2)))
            self._candle_boxes.append((x, candle))
            color = "#d74f58" if candle["close"] > candle["open"] else "#279b78" if candle["close"] < candle["open"] else "#64748b"
            self.chart.create_line(x, price_y(candle["high"]), x, price_y(candle["low"]), fill=color, width=1.4)
            y_open, y_close = price_y(candle["open"]), price_y(candle["close"])
            if candle["open"] == candle["close"]:
                self.chart.create_line(x - half_width, y_open, x + half_width, y_open, fill=color, width=2)
            else:
                y_top, y_bottom = min(y_open, y_close), max(y_open, y_close)
                if y_bottom - y_top < 1:
                    y_top, y_bottom = (y_top + y_bottom) / 2 - .5, (y_top + y_bottom) / 2 + .5
                self.chart.create_rectangle(x - half_width, y_top, x + half_width, y_bottom, fill=color, outline=color)
        for at, x, anchor in ((start, left, "w"), ((start + end) / 2, (left + right) / 2, "center"), (end, right, "e")):
            self.chart.create_text(x, height - 11, text=chart_time_label(at, start, end), anchor=anchor, fill="#7a828f", font=("Microsoft YaHei UI", 8))
        if getattr(self, "_hover_event", None) is not None:
            self._chart_hover(self._hover_event)

    def _reset_chart_view(self):
        self.viewport.reset()
        self.chart_interaction.schedule()

    def _latest_chart_view(self):
        self.viewport.latest()
        self.chart_interaction.schedule()

    def _chart_leave(self, event):
        self._hover_event = None
        self.chart.delete("hover")

    def _chart_hover(self, event):
        self._hover_event = event
        self.chart.delete("hover")
        if not getattr(self, "_plot", None):
            return
        left, top, right, bottom, start, end, low, high, seconds, half_width = self._plot
        if not left <= event.x <= right or not top <= event.y <= bottom:
            return
        at = start + (event.x - left) / max(1, right - left) * (end - start)
        bucket_at = math.floor(at / seconds) * seconds
        chosen = next(((x, candle) for x, candle in self._candle_boxes if candle["at"] == bucket_at), None)
        if chosen is None and self._candle_boxes:
            nearby = min(self._candle_boxes, key=lambda pair: abs(pair[0] - event.x))
            if abs(nearby[0] - event.x) <= half_width + 1:
                chosen = nearby
        x = chosen[0] if chosen else event.x
        self.chart.create_line(x, top, x, bottom, fill="#a2adbb", dash=(3, 3), tags="hover")
        self.chart.create_line(left, event.y, right, event.y, fill="#a2adbb", dash=(3, 3), tags="hover")
        if low is not None and high is not None:
            cursor_price = round(low + (bottom - event.y) / max(1, bottom - top) * (high - low))
            axis = self.chart.create_text(left - 8, event.y, text=self.core.copper_text(cursor_price), anchor="e", fill="#245d99", tags="hover", font=("Microsoft YaHei UI", 8))
            bbox = self.chart.bbox(axis)
            background = self.chart.create_rectangle(bbox[0] - 3, bbox[1] - 2, bbox[2] + 3, bbox[3] + 2, fill="#eaf1fb", outline="", tags="hover")
            self.chart.tag_raise(axis, background)
        if chosen:
            candle = chosen[1]
            bucket_at = candle["at"]
            stamp = datetime.fromtimestamp(bucket_at).strftime("%m-%d %H:%M") + " — " + datetime.fromtimestamp(candle["end"]).strftime("%m-%d %H:%M")
            text = (stamp + "\n"
                    + f"开 {self.core.copper_text(candle['open'])}    收 {self.core.copper_text(candle['close'])}\n"
                    + f"高 {self.core.copper_text(candle['high'])}    低 {self.core.copper_text(candle['low'])}\n"
                    + f"查询样本 {candle['samples']} 次 · 剔除无效 {candle['rejected']} 次\n"
                    + "首 " + datetime.fromtimestamp(candle["firstAt"]).strftime("%H:%M:%S")
                    + " · 末 " + datetime.fromtimestamp(candle["lastAt"]).strftime("%H:%M:%S"))
            if candle["samples"] == 1:
                text += "\n仅 1 次采样，开高低收相同"
        else:
            text = datetime.fromtimestamp(bucket_at).strftime("%m-%d %H:%M") + "\n此周期没有有效采样"
        box_width = min(340, right - left - 18)
        box_x = left + 9 if event.x > (left + right) / 2 else right - box_width - 9
        box_y = top + 8
        label = self.chart.create_text(box_x + 10, box_y + 8, anchor="nw", width=box_width - 20,
                                       text=text, fill="#344054", tags="hover", font=("Microsoft YaHei UI", 9))
        bbox = self.chart.bbox(label)
        box = self.chart.create_rectangle(box_x, box_y, box_x + box_width, bbox[3] + 8,
                                          fill="#f8fafd", outline="#dce4ef", tags="hover")
        self.chart.tag_raise(label, box)

    def _show_accounting(self):
        self.tabs.select(self.accounting_panel)

    def _sync_log_scope(self):
        progress = self._latest_snapshot.get("ruleProgress", {})
        run_id = self._latest_snapshot.get("runId", "")
        start, end = progress.get("tradeStartId"), progress.get("tradeEndId")
        valid = (run_id and progress.get("runId") == run_id and type(start) is int and start >= 0
                 and (end is None or type(end) is int and end >= start))
        scope = (run_id, start, end) if valid else None
        key = (run_id, start if valid else None)
        if key != self._log_scope_key or scope != self._log_scope:
            self._read_generation["logs"] += 1
            self._read_pending.pop("logs", None)
            self._log_read_pending = False
            self._log_next_poll = 0
            if key != self._log_scope_key:
                self.log.configure(state="normal")
                self.log.delete("1.0", "end")
                self.log.configure(state="disabled")
                self._log_seen.clear()
                self._log_latest_id = start if valid else 0
                self._log_next_before = None
                self._log_full = False
                self._log_follow = True
                self._log_loaded_scope = None
            self._log_scope_key, self._log_scope = key, scope
            self._log_view_note()

    def load_logs(self):
        self._sync_log_scope()
        if self._log_scope is None:
            self._log_view_note()
            return
        self._log_follow = True
        self.log_info.set("正在读取本轮成交…")
        self._request_trade_logs("latest")

    def _request_trade_logs(self, mode, cursor=None):
        if self._log_scope is None:
            return
        self._log_read_pending = True
        self._log_next_poll = time.monotonic() + 2
        self.log_more.configure(state="disabled")
        run_id, start, end = self._log_scope
        self._read("logs", (run_id, mode, cursor, start, end))

    def more_logs(self):
        if not self._log_read_pending and self._log_next_before is not None and len(self._log_seen) < 5000:
            self._log_follow = False
            self._request_trade_logs("older", self._log_next_before)

    def _log_scroll(self, *args):
        self.log.yview(*args)
        self._log_user_view_changed()

    def _log_manual_view(self, event=None):
        self._log_follow = False
        self.root.after_idle(self._log_user_view_changed)

    def _log_user_view_changed(self):
        if self._closed:
            return
        self._log_follow = self.log.yview()[1] >= .999 and not self.log.tag_ranges("sel")
        if self._log_follow and self._log_full:
            self.load_logs()
        else:
            self._log_view_note()

    def _latest_log_view(self):
        self._log_follow = True
        self.log.tag_remove("sel", "1.0", "end")
        if self._log_full:
            self.load_logs()
        else:
            self.log.see("end")
            self._log_next_poll = 0
            self._log_view_note()

    def _log_view_note(self):
        if self._log_scope is None:
            note = "等待本轮首次完整查询；历史请查账单"
        elif self._log_full:
            note = "当前显示已达5000条；回到最新可继续更新"
        elif not self._log_seen:
            note = "本轮暂无已确认成交"
        else:
            note = "跟随最新成交" if self._log_follow else "查看历史中 · 回到底部恢复跟随"
        progress = self._latest_snapshot.get("ruleProgress", {})
        if progress.get("tradePending") and progress.get("runId") == self._latest_snapshot.get("runId"):
            note += " · 结束时有未决，晚到回执请查账单"
        self.log_info.set(note)

    def _poll_trade_logs(self):
        if (self._log_read_pending or self._log_full or self._log_scope is None
                or not self._view_visible("logs")
                or time.monotonic() < self._log_next_poll):
            return
        if self._log_loaded_scope is None:
            self._request_trade_logs("latest")
            return
        if self._log_scope[2] is not None and self._log_loaded_scope == self._log_scope:
            return
        self._request_trade_logs("newer", self._log_latest_id)

    def _logs_result(self, args, result):
        self._log_read_pending = False
        if "error" in result:
            self.log_info.set("读取失败，可重试；已显示记录保留。")
            if args[1] == "older":
                self._log_next_before = args[2]
            if self._log_next_before is not None:
                self.log_more.configure(state="normal")
            return
        from trade_log import format_trade_entry
        mode = args[1]
        rows = [row for row in result["rows"] if mode == "latest" or row["id"] not in self._log_seen]
        if mode != "latest" and len(self._log_seen) + len(rows) > 5000 and not self._log_follow:
            self._log_full = True
            self._log_view_note()
            return
        try:
            lines = [format_trade_entry(row, self.item_names, self.core.copper_text) + "\n" for row in rows]
        except (ValueError, TypeError, KeyError, OverflowError, OSError):
            self.log_info.set("成交记录不可读，已显示内容保留。")
            return
        preserve = mode != "latest" and not self._log_follow
        if preserve:
            self.log.mark_set("trade_view", self.log.index("@0,0"))
            self.log.mark_gravity("trade_view", "right")
        self.log.configure(state="normal")
        if mode == "latest":
            self.log.delete("1.0", "end")
            self._log_seen.clear()
            self._log_full = False
        if lines:
            self.log.insert("1.0" if mode == "older" else "end", "".join(lines))
            self._log_seen.update(row["id"] for row in rows)
        if len(self._log_seen) > 5000:
            excess = len(self._log_seen) - 5000
            self.log.delete("1.0", f"{excess + 1}.0")
            self._log_seen = set(sorted(self._log_seen)[excess:])
            self._log_next_before = min(self._log_seen)
        if mode in {"latest", "older"}:
            self._log_next_before = result.get("next_before_id") if result.get("has_more") else None
        if mode != "older":
            self._log_latest_id = max(args[3], result.get("latest_id", self._log_latest_id))
            if mode == "latest" or not result.get("has_more"):
                self._log_loaded_scope = (args[0], args[3], args[4])
        self.log.configure(state="disabled")
        if self._log_follow:
            self.log.see("end")
        elif preserve:
            self.log.yview("trade_view")
            self.log.mark_unset("trade_view")
        self.log_more.configure(state="normal" if self._log_next_before is not None and len(self._log_seen) < 5000 else "disabled")
        self._log_view_note()

    def _snapshot(self, data):
        self._latest_snapshot = data
        self.update_names(data["items"])
        if not self._view_visible():
            self._assistant_dirty = True
            self._market_dirty = True
            return
        self._refresh_rule_progress()
        if self._view_visible("logs") and hasattr(self, "log") and hasattr(self, "_log_scope"):
            self._sync_log_scope()
        self._refresh_metrics()
        self._refresh_rule_hint()
        if self._view_visible("market"):
            self._refresh_market()
        else:
            self._market_dirty = True
        if self._view_visible("history"):
            signature = self._history_dependency()
            if getattr(self, "_history_read_failed", False) or signature is not None and signature != self._history_signature:
                self.load_history(automatic=True)
            else:
                self._roll_history_window()
        self._refresh_accounting()

    def _refresh_market(self):
        data = self._latest_snapshot
        rows = []
        rules = {rule.itemId: rule for rule in getattr(self, "rules", ())}
        for item in data["items"]:
            price, raw = item["price"], item.get("rawPrice", 0)
            alert = inventory_alert(rules.get(item["id"]), item)
            values = (item["id"], item["name"], "警报" if alert else "—", self.core.copper_text(price) if price else self._price_status(item),
                seller_count_text(item), self.core.copper_text(raw) if raw else "—", position_text(item), item["available"],
                ahead_quantity_text(item), item["owned"], item["bag"], strategy_state_text(item))
            sort_values = (item["id"], item["name"], int(alert), price, item.get("priceSellers", 0), raw,
                           item.get("ownRowRank", 0), item["available"], item.get("aheadQuantity", 0),
                           item["owned"], item["bag"], values[-1])
            rows.append(TableRow(str(item["id"]), values, item["id"], ("alert",) if alert else (), sort_values))
        display = tuple(rows)
        if display != getattr(self, "_market_display", None):
            self._market_display = None
            self._set_table_rows(self.market, rows)
            self._market_display = display
        self._market_dirty = False

    def _refresh_metrics(self):
        if not self._view_visible():
            self._assistant_dirty = True
            return
        self._refresh_budget_hint()
        data = getattr(self, "_latest_snapshot", {})
        if not data:
            return
        driver = getattr(self, "driver", None)
        active = getattr(driver, "active", False)
        stop = getattr(driver, "stop", None)
        stopped = stop is not None and stop.is_set()
        pending = getattr(self, "_operation_request", None)
        if pending and pending[1] == "RESUME" and getattr(driver, "paused", False):
            scan = "正在继续本轮 · 等待游戏确认"
        elif getattr(driver, "paused", False):
            scan = ("暂停中 · 点击继续原轮" if getattr(driver, "pause_confirmed", False)
                    else "暂停待确认 · 暂不能继续")
        elif stopped:
            scan = "桌面已结束 · 最近快照"
        elif active and getattr(driver, "recovering", False):
            scan = "等待恢复 · 保留本轮额度"
        elif active and getattr(driver, "waiting_ah", False):
            scan = "等待拍卖行 · 重新打开后自动继续"
        elif active and getattr(driver, "waiting_ui", False):
            scan = "等待手动操作结束 · 结束后自动继续"
        elif pending and pending[1] == "SCAN":
            scan = "正在查价，完成后按原状态继续"
        elif pending and pending[1] == "START":
            scan = "正在开始运行 · 等待游戏确认"
        elif active and data.get("running") is False:
            scan = "等待恢复 · 保留本轮额度"
        else:
            scan = f"下次查价约 {data['nextScan']:.0f} 秒" if active else "桌面已结束 · 最近快照"
        reserve = (f"   未确认保留：{self.core.copper_text(data.get('reservedSpent', 0))} / {data.get('reservedBuyCount', 0)} 个"
                   if data.get("reservedSpent") or data.get("reservedBuyCount") else "")
        self.metrics.set(f"拍卖行：{'已打开' if data['ah'] else '已关闭'}   本轮已花：{self.core.copper_text(data.get('runSpent', 0))}   本轮已买：{data.get('runBuyCount', 0)}{reserve}   {scan}")

    def pump(self):
        if self._closed:
            return
        request_results = []
        for _ in range(200):
            try:
                request_results.append(self.driver.request_results.get_nowait())
            except queue.Empty:
                break
        for _ in range(100):
            try:
                kind, data = self.notices.get_nowait()
            except queue.Empty:
                break
            if kind == "status":
                if isinstance(data, dict):
                    if data.get("generation") != self.driver.generation:
                        continue
                    data = data.get("text", "")
                self.status.set(data)
            elif kind == "snapshot":
                self._snapshot(data)
            elif kind == "pause_state":
                self._pause_state(data)
        for result in request_results:
            self._request_result(result)
        self._update_controls()
        stop = getattr(self.driver, "stop", None)
        state_signature = (self.driver.active, self._latest_snapshot.get("running", False), getattr(self.driver, "updating", False),
                           self._config_request, self.driver.config, self._operation_request, stop is not None and stop.is_set(),
                           getattr(self.driver, "waiting_ah", False), getattr(self.driver, "waiting_ui", False),
                           getattr(self.driver, "recovering", False), getattr(self.driver, "paused", False),
                           getattr(self.driver, "pause_confirmed", False))
        if state_signature != self._rule_state_signature:
            self._rule_state_signature = state_signature
            self.refresh_rules()
            self._refresh_metrics()
        self._poll_reads()
        self._poll_trade_logs()
        if self.auction_market_page is not None:
            self.auction_market_page.refresh_status()
        self.root.after(100, self.pump)

    def close(self):
        dialog = getattr(self, "_installer_dialog", None)
        if dialog is not None:
            if dialog.busy:
                self.status.set("插件正在安装或查找，请等待完成后退出。")
                return
            dialog.close()
        self._closed = True
        if self.auction_market_page is not None:
            self.auction_market_page.close()
        self._read_pending.clear()
        self._deferred_reads.clear()
        self.chart_interaction.close()
        self.driver.close()
        self.status.set("正在停止后台操作并释放监听器…")
        self.root.after(100, self._finish_close)

    def _finish_close(self):
        reader = getattr(self, "_read_thread", None)
        market_reader = self.auction_market_page is not None and self.auction_market_page.reader_alive
        background_alive = getattr(self.driver, "background_alive", False) is True
        if self.driver.thread.is_alive() or reader is not None and reader.is_alive() or market_reader or background_alive:
            self.root.after(100, self._finish_close)
        else:
            self.root.destroy()
