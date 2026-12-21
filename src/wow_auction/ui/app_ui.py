"""Responsive desktop UI. Importing this module never starts the game or a window."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from bisect import bisect_right
from datetime import datetime
import hashlib
import json
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog, font as tkfont
from wow_auction.inventory import AUCTION, BAG, empty_inventory, snapshot_market_scope
from wow_auction.ui.auction_market_ui import AuctionMarketPage
from wow_auction.ui.mailbox_ui import MailboxPage
from wow_auction.ui import read_time
from wow_auction.ui.inventory_ui import InventoryPage
from wow_auction.ui.abnormal_ui import AnomalyDialog
from wow_auction.ui.guardian_ui import GuardianSettingsDialog
from wow_auction.ui.transfer_ui import choose_transfer_file, transfer_button
from wow_auction.ui.vial_purchase_ui import VialPurchaseDialog
from wow_auction.ui.run_status import ACTIVE_STAGE_TEXT, WAIT_STAGE_TEXT, MARKET_STAGES, auction_activity
from wow_auction.ui.status_style import RUNNING, WAITING, ERROR, PAUSED, state_colour, update_control


# This only guards the installer prompt. It is not an authorization boundary.
_INSTALLER_PROMPT_DIGEST = "582967534d0f909d196b97f9e6921342777aea87b46fa52df165389db1fb8ccf"
CHECKED, UNCHECKED = "✔", "☐"
RULE_TOGGLES = {"enabled", "buyEnabled", "sellEnabled", "strategyEnabled"}
PAGE_SIZE = 10
UPGRADE_STOP_TIMEOUT = 100  # Leave time for worker teardown before the installer's 120 s limit.
MARKET_DISPLAY_FIELDS = ("id", "name", "price", "rawPrice", "priceStatus", "complete", "kind", "at",
    "available", "owned", "bag", "priceSellers", "priceSellersLowerBound", "sellerCountKnown",
    "ownRowRank", "ownRowRankKnown", "ownPriceRank", "ownPriceRankKnown",
    "aheadQuantity", "aheadQuantityKnown")


def serial_rule_state(rule, snapshot, *, active=False, starting=False, paused=False,
                      pause_confirmed=False, draining=False):
    if not rule.enabled:
        return "未启用"
    if starting:
        return "等待中"
    execution = snapshot.get("execution") or {}
    if (active or draining) and execution.get("itemId") == rule.itemId:
        stage = execution.get("stage")
        if stage in ACTIVE_STAGE_TEXT:
            return ACTIVE_STAGE_TEXT[stage]
        if stage in WAIT_STAGE_TEXT:
            return WAIT_STAGE_TEXT[stage]
    if draining:
        return "等待收尾"
    if paused:
        return "暂停中" if pause_confirmed else "暂停待确认"
    if not active:
        return "已结束"
    return "等待中"


@dataclass(frozen=True)
class TableRow:
    iid: str
    values: tuple
    identity: int
    tags: tuple = ()
    sort_values: tuple = ()


def _set_label(variable, text):
    """Writing unchanged Tk display variables still triggers label layout and repaint."""
    if variable.get() != text:
        variable.set(text)


def _column_measure(table, role, font_spec):
    """Keep a bounded set of text widths per paged table, never the Tk font itself."""
    font = tkfont.Font(root=table, font=font_spec)
    pager = getattr(table, "_pager", None)
    widths = {}
    if font_spec and isinstance(pager, dict):
        metrics = pager.setdefault("font_metrics", {})
        signature = table.tk.call("font", "actual", font_spec), table.tk.call("tk", "scaling")
        previous, widths = metrics.get(role, (None, {}))
        if previous != signature:
            widths = {}
            metrics[role] = signature, widths

    def measure(text):
        if text not in widths:
            if len(widths) >= 512:
                widths.clear()
            widths[text] = font.measure(text)
        return widths[text]

    return measure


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


def _snapshot_item(snapshot, item_id):
    return next((row for row in snapshot.get("items", ()) if row["id"] == item_id), {})


def _rule_counts(snapshot, item_id, item=None):
    """Prefer confirmed run totals, falling back only to a known snapshot count."""
    progress = snapshot.get("ruleProgress", {})
    run_id = snapshot.get("runId")
    counts = progress.get("items", {}).get(str(item_id), {}) if progress.get("runId") == run_id else {}
    if not run_id:
        return None, counts
    value = counts.get("bought")
    if type(value) is int and value >= 0:
        return value, counts
    if item is None:
        item = _snapshot_item(snapshot, item_id)
    value = item.get("runBought")
    if item.get("runBoughtKnown") is False or type(value) is not int or value < 0:
        value = None
    return value, counts


def confirmed_run_bought(snapshot, item_id):
    """Read only counts belonging to the snapshot's current run."""
    if not snapshot.get("runId"):
        return None
    bought, _ = _rule_counts(snapshot, item_id)
    return bought


def _effective_spent(snapshot):
    return snapshot.get("runSpent", 0) + snapshot.get("reservedSpent", 0)


def effective_buy_progress(snapshot, item_id=None):
    item = _snapshot_item(snapshot, item_id)
    bought, _ = _rule_counts(snapshot, item_id, item)
    return bought, item.get("reservedBought", 0), _effective_spent(snapshot)


@dataclass(frozen=True)
class _RuleProgress:
    buy: str
    sell: str
    price: int | None
    sort_values: tuple

    def price_text(self, core):
        return "待确认阶段" if self.price is None else core.copper_text(self.price)


def _rule_progress(rule, snapshot, item=None):
    """Derive display and numeric sort keys from the same run and buy stage."""
    def count(value):
        return str(value) if type(value) is int and value >= 0 else "—"

    if item is None:
        item = _snapshot_item(snapshot, rule.itemId)
    total_bought, values = _rule_counts(snapshot, rule.itemId, item)
    reserved = item.get("reservedBought", 0)
    stage = rule.buy_progress((total_bought or 0) + reserved)
    price = stage.stage.buyMax
    total_sold = values.get("sold")
    sort_values = (price, total_bought if total_bought is not None else -1,
                   total_sold if type(total_sold) is int else -1)
    if not snapshot.get("runId"):
        values = {}
    bought, sold, listed = count(total_bought), count(values.get("sold")), count(values.get("listed"))
    if sold != "—" and values.get("uncertain"):
        sold = "≥" + sold
    buy = f"{bought} / {rule.buyCap}"
    if rule.buyStages:
        if total_bought is None:
            price = None
            buy = f"阶段 —/{stage.count} · 总 —/{stage.total_cap}"
        else:
            occupied = "占用 " if reserved else ""
            buy = f"阶段 {stage.index}/{stage.count} · {occupied}{stage.bought}/{stage.stage.buyCap} · 总 {bought}/{stage.total_cap}"
    if reserved:
        buy += f" · 未确认保留 {reserved}"
    return _RuleProgress(buy, f"{sold} / {listed}", price, sort_values)


def rule_buy_price_text(rule, snapshot, core):
    return _rule_progress(rule, snapshot).price_text(core)


def rule_progress_sort(rule, snapshot):
    return _rule_progress(rule, snapshot).sort_values


def rule_progress_text(rule, snapshot):
    """Display confirmed run counts; missing evidence is not a zero."""
    progress = _rule_progress(rule, snapshot)
    return progress.buy, progress.sell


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
        sell = "市价未确认"
    elif rule.sellMode == "floor" and item.get("price", 0) < rule.sellMin:
        sell = "市价低于指定底价"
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
    def __init__(self, root, config, config_path, core, *, standby=False):
        self.root, self.core, self.config, self.config_path = root, core, config, config_path
        self.rules = list(config.rules)
        self.item_names = {}
        self.names_path = core.ROOT / "names.json"
        self.notices, self.read_results = queue.Queue(), queue.Queue()
        self._closed = False
        self._choosing_transfer = self.transfer_refused = False
        self._pending_transfer = self.transfer_request = None
        self._upgrade_pending = self._upgrade_stopping = False
        self.upgrade_ready = self.upgrade_refused = False
        self._vial_dialog = None
        self._vial_close_pending = False
        self._read_busy = False
        self._read_active = None
        self._read_thread = None
        self._read_pending = {}
        self._deferred_reads = {}
        self._read_generation = {"logs": 0}
        self._config_request = None
        self._rule_state_signature = None
        self._pickup = None
        self._latest_snapshot = {}
        self._market_cache = {}
        self._market_display = None
        self._market_dirty = False
        self._assistant_dirty = False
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
        self._log_display_key = None
        self._log_full = False
        self._log_entries = []
        self._log_errors = []
        self._log_error_serial = 0
        self._load_names()
        self.driver = core.Driver(config, core.ROOT, self.notices, **({"standby": True} if standby else {}))
        self._guardian_settings = GuardianSettingsDialog(root)
        self._style()
        root.title(("魔兽拍卖助手 · Infinite · " + getattr(core, "APP_VERSION", "")).rstrip(" ·"))
        root.geometry(f"1120x{min(720, root.winfo_screenheight() - 100)}")
        root.minsize(760, 520)
        root.configure(background="#f5f5f7")
        root.rowconfigure(1, weight=1)
        root.columnconfigure(0, weight=1)
        navigation = ttk.Frame(root, padding=(18, 8, 18, 0))
        navigation.grid(row=0, column=0, sticky="ew")
        self._page_buttons = {}
        for key, title in (("assistant", "拍卖助手"), ("mailbox", "邮箱助手"), ("market", "行情助手")):
            button = ttk.Button(navigation, text=title, style="Nav.TButton", command=lambda page=key: self.show_page(page))
            button.pack(side="left", padx=(0, 12))
            self._page_buttons[key] = button
        run_guidance = ttk.Label(navigation, text="暂停保留本轮；结束 / F12 停止全部自动操作。\n再次开始时，从首项重新运行。",
            style="Muted.TLabel", justify="right", wraplength=420)
        run_guidance.pack(side="right")
        def fit_guidance(event):
            available = event.width - 36 - sum(button.winfo_reqwidth() + 12 for button in self._page_buttons.values())
            run_guidance.configure(wraplength=max(120, available))
        navigation.bind("<Configure>", fit_guidance)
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
        actions = ttk.Frame(header)
        actions.grid(row=0, column=1)
        self.transfer_button = transfer_button(actions, self.request_transfer)
        self.transfer_button.pack(side="left", padx=4)
        self.install_button = ttk.Button(actions, text="安装插件", command=self.install_addon)
        self.install_button.pack(side="left", padx=4)
        self.start_button = ttk.Button(actions, text="开始运行", style="Run.TButton", command=self.toggle_run)
        self.start_button.pack(side="left", padx=4)
        self.stop_button = ttk.Button(actions, text="结束", command=self.pause)
        self.stop_button.pack(side="left", padx=4)
        self.scan_button = ttk.Button(actions, text="立即查价", command=lambda: self.issue("SCAN"))
        self.scan_button.pack(side="left", padx=4)

        options = ttk.Frame(main)
        options.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        options.columnconfigure(2, weight=1)
        budget_caption = ttk.Label(options, text="本轮买入预算")
        budget_caption.grid(row=0, column=0, sticky="w")
        self.budget = MoneyInput(options, core, config.budget)
        self.budget.grid(row=0, column=1, padx=(6, 8))
        self.budget_hint = tk.StringVar()
        budget_note = ttk.Label(options, textvariable=self.budget_hint, style="Muted.TLabel", wraplength=360)
        budget_note.grid(row=0, column=2, sticky="w", padx=(8, 12))
        setting_actions = ttk.Frame(options)
        setting_actions.grid(row=0, column=3, sticky="e")
        self.auto_pickup = tk.BooleanVar(value=config.auto_pickup)
        self.auto_pickup_check = ttk.Checkbutton(setting_actions, variable=self.auto_pickup,
                                                 command=self._toggle_auto_pickup)
        self.auto_pickup_check.pack(side="left")
        self.auto_pickup_button = ttk.Button(setting_actions, text="自动取件", command=self.show_auto_pickup_settings)
        self.auto_pickup_button.pack(side="left", padx=(0, 4))
        self.guardian_settings_button = ttk.Button(setting_actions, text="守护设置", command=self.show_guardian_settings)
        self.guardian_settings_button.pack(side="left", padx=4)
        self.anomaly_button = ttk.Button(setting_actions, text="异常", style="Danger.TButton", command=self.show_anomalies)
        self.anomaly_button.pack(side="left", padx=4)
        self.save_button = ttk.Button(setting_actions, text="保存预算", command=self.save_settings)
        self.save_button.pack(side="left", padx=4)
        self._setting_widgets = [self.auto_pickup_check, self.auto_pickup_button, self.save_button,
                                 *self.budget.winfo_children()]
        def fit_budget(event):
            budget_width = budget_caption.winfo_reqwidth() + self.budget.winfo_reqwidth() + 14
            actions_width = setting_actions.winfo_reqwidth()
            stacked = event.width < budget_width + actions_width + 240
            setting_actions.grid_configure(row=1 if stacked else 0, column=0 if stacked else 3,
                columnspan=4 if stacked else 1, pady=(4, 0) if stacked else 0)
            budget_note.configure(wraplength=max(120, event.width - budget_width - (0 if stacked else actions_width) - 24))
        options.bind("<Configure>", fit_budget)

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
        self._rule_edit_widgets = []
        for label, command in (("删除", self.delete_rule), ("编辑", self.edit_rule), ("＋ 添加", lambda: self.edit_rule(True))):
            control = ttk.Button(actions, text=label, command=command, width=7)
            control.pack(side="right", padx=(4, 0))
            self._rule_edit_widgets.append(control)
        self.vial_button = ttk.Button(actions, text="购买瓶子", command=self.show_vial_purchase)
        self.vial_button.pack(side="right", padx=(4, 0))
        ttk.Label(caption, text="紫色等待，绿色运行，红色报错，橙色暂停或收尾；暂停或结束后可修改规则与设置", style="Muted.TLabel").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(3, 0))
        columns = (("enabled", "启用", 52), ("itemId", "物品 ID", 78), ("itemName", "游戏名称", 156),
                   ("buyEnabled", "买入", 52), ("buyMax", "买入最高价 / 个", 145), ("buyCap", "本轮已买 / 上限", 145),
                   ("sellEnabled", "卖出", 52), ("sellMin", "卖出价格 / 个", 160), ("sellBatch", "每批上架数量", 104),
                   ("sellDuration", "上架时长", 90),
                   ("sellProgress", "本轮已售 / 在售", 145),
                   ("strategyEnabled", "策略挂单", 180), ("state", "状态", 110))
        self.table = self._table(rule_panel, columns, multiselect=True)
        leading = ("enabled", "itemId", "itemName", "state")
        self.table.configure(displaycolumns=(*leading, *(key for key, _, _ in columns if key not in leading)))
        self.table.tag_configure("running", foreground=WAITING)
        self.table.tag_configure("operating", foreground=RUNNING)
        self.table.tag_configure("paused", foreground=PAUSED)
        self.table.tag_configure("error", foreground=ERROR)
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
        self._build_logs()
        self.inventory_panel = InventoryPage(self.tabs, core, getattr(self.driver, "market_store", None),
                                             on_refresh=lambda: self.driver.request_inventory_refresh())
        self.tabs.add(self.inventory_panel, text="背包详情")
        self.tabs.bind("<<NotebookTabChanged>>", self._tab_changed)
        self._layout_after = None
        self.table.bind("<Configure>", self._schedule_layout)
        self.market.bind("<Configure>", self._schedule_layout)
        self.workspace.bind_scrolling(exclude=(self.table, self.market, self.log, self.inventory_panel.table))

        footer = ttk.Frame(root)
        footer.grid(row=2, column=0, sticky="ew", padx=18, pady=(0, 6))
        footer.columnconfigure(0, weight=1)
        initial = ("存在旧上架记录；新版会记录未确认结果并继续，开始运行时自动恢复，计数保留。"
                   if (self.driver.ledger.state["pending"] or {}).get("pending") == "sell" else
                   "存在旧操作记录；开始运行时按现有凭据恢复，未知买入不预留额度，不重复提交旧交易。"
                   if self.driver.ledger.state["pending"] else "当前空闲")
        self.status = tk.StringVar(value=initial)
        self._activity = tk.StringVar()
        self._activity_display = ("", WAITING)
        status_label = self.status_label = ttk.Label(footer, textvariable=self.status, foreground=WAITING, wraplength=700)
        status_label.grid(row=0, column=0, sticky="ew")
        footer.bind("<Configure>", lambda e: status_label.configure(wraplength=max(400, e.width - 4)))
        self.metrics = tk.StringVar(value="尚未读取游戏快照 · 每次点击开始建立新的本轮买入额度，历史累计保留")
        metrics_label = self.metrics_label = ttk.Label(footer, textvariable=self.metrics, style="Muted.TLabel", wraplength=1000)
        metrics_label.grid(row=1, column=0, sticky="ew", pady=(3, 0))
        footer.bind("<Configure>", lambda e: metrics_label.configure(wraplength=max(300, e.width - 4)), add="+")
        self.refresh_rules()
        if getattr(self.driver, "market_store", None) is not None:
            self.auction_market_page = AuctionMarketPage(root, self.driver.market_store, self.driver, visible=False)
        self.mailbox_page = MailboxPage(root, self.driver, core.ROOT, on_save_config=self._save_mailbox_settings)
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
        style.configure("Danger.TButton", foreground="#c83e48")
        style.map("Danger.TButton", foreground=[("active", "#a82430"), ("disabled", "#b8a0a3")])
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
        mailbox_page = getattr(self, "mailbox_page", None)
        if mailbox_page is not None:
            mailbox_page.grid_remove()
        if page == "market" and self.auction_market_page is not None:
            self.assistant_page.grid_remove()
            self.auction_market_page.grid(row=1, column=0, sticky="nsew", padx=18, pady=8)
        elif page == "mailbox" and mailbox_page is not None:
            self.assistant_page.grid_remove()
            if self.auction_market_page is not None:
                self.auction_market_page.grid_remove()
            mailbox_page.grid(row=1, column=0, sticky="nsew", padx=18, pady=8)
        else:
            page = "assistant"
            if self.auction_market_page is not None:
                self.auction_market_page.grid_remove()
            self.assistant_page.grid()
        self.current_page = page
        if page == "assistant":
            self.metrics_label.grid()
        else:
            self.metrics_label.grid_remove()
        self.inventory_panel.set_visible(page == "assistant" and self._view_visible("inventory"))
        if mailbox_page is not None:
            mailbox_page.set_visible(page == "mailbox")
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
        inventory = getattr(self, "inventory_panel", None)
        if inventory is not None:
            inventory.set_visible(self._view_visible("inventory"))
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
        if self._view_visible("logs"):
            self._log_next_poll = 0
        elif self._view_visible("inventory"):
            self._refresh_inventory()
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

    def _table(self, parent, columns, *, multiselect=False):
        frame = ttk.Frame(parent)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=0)
        table = ttk.Treeview(frame, columns=tuple(c[0] for c in columns), show="headings",
                             height=1, selectmode="extended" if multiselect else "browse")
        for key, title, width in columns:
            table.heading(key, text=title)
            table.column(key, width=width, minwidth=35, stretch=False, anchor="center")
        table.grid(row=0, column=0, sticky="ew")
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
            focused_iid = table.focus()
            focused = next((row.identity for row in visible if row.iid == focused_iid), None)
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
        identities = {row.identity for row in pager["rows"]}
        if pager.get("multiselect"):
            pager["selected_ids"].intersection_update(identities)
            if pager.get("anchor") not in identities:
                pager["anchor"] = None
        if pager["selected"] not in identities:
            pager["selected"] = None
        try:
            self._show_table_page(table)
        except Exception:
            # Rows are already installed. An interrupted draw must remain retryable.
            pager["signature"] = None
            raise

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

    def _show_table_page(self, table, ordered=None):
        pager = table._pager
        rows = self._ordered_table_rows(table) if ordered is None else ordered
        pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        pager["page"] = min(max(0, pager["page"]), pages - 1)
        first = pager["page"] * PAGE_SIZE
        visible = tuple(rows[first:first + PAGE_SIZE])
        height = max(1, len(visible))
        if pager.get("height") != height:
            table.configure(height=height)
            pager["height"] = height
        previous = pager["signature"]
        if visible != previous:
            pager["signature"] = None
            pager["rendering"] = True
            try:
                children = table.get_children()
                same_rows = tuple(row.iid for row in visible) == tuple(children)
                if not same_rows:
                    table.delete(*children)
                elif not pager.get("multiselect") and not any(row.identity == pager["selected"] for row in visible):
                    table.selection_remove(*table.selection())
                    table.focus("")
                for index, row in enumerate(visible):
                    if same_rows:
                        old = previous[index] if previous and index < len(previous) else None
                        if old is None or old.iid != row.iid or (row.values, row.tags) != (old.values, old.tags):
                            table.item(row.iid, values=row.values, tags=row.tags)
                    else:
                        table.insert("", "end", iid=row.iid, values=row.values, tags=row.tags)
                    if not pager.get("multiselect") and row.identity == pager["selected"] and (not same_rows or table.selection() != (row.iid,)):
                        table.selection_set(row.iid)
                        table.focus(row.iid)
                self._fit_page_columns(table, previous, visible)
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

    def _fit_page_columns(self, table, previous, visible):
        # Rule tags only change colour. Market alerts can also change the font.
        if (previous is None or len(visible) != len(previous)
                or (table is not getattr(self, "table", None)
                    and any(old.tags != new.tags for old, new in zip(previous, visible)))):
            self._fit_columns(table)
            return
        keys = [key for i, key in enumerate(table["columns"])
                if any(old.values[i] != new.values[i] for old, new in zip(previous, visible))]
        if keys:
            self._fit_columns(table, keys=keys)

    def _render_pager(self, table):
        pager = table._pager
        total = len(pager["rows"])
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        count = len(pager.get("selected_ids", ())) if pager.get("multiselect") else None
        current = pager["page"]
        signature = (current, total, count)
        previous = pager.get("pager_signature")
        if signature == previous:
            return
        pager["pager_signature"] = None  # Rebuild after a partial Tk update.
        frame = pager["frame"]
        if previous is None:
            for widget in frame.winfo_children():
                widget.destroy()
            pager["summary"] = ttk.Label(frame, style="Muted.TLabel")
            pager["summary"].pack(side="left", padx=(4, 12))
            pager["tip"] = ttk.Label(frame, text="滚轮翻页 · Shift＋滚轮横向查看", style="Muted.TLabel")
            pager["tip"].pack(side="right", padx=4)
            pager["page_buttons"] = []
        if previous is None or previous[1:] != signature[1:]:
            selected_note = f" · 已选 {count} 项（跨页保留）" if count is not None else ""
            pager["summary"].configure(text=f"共 {total} 项 · 每页 {PAGE_SIZE} 项" + selected_note)
        buttons = pager["page_buttons"]
        while len(buttons) > pages:
            buttons.pop().destroy()
        for page in range(len(buttons), pages):
            button = ttk.Button(frame, text=str(page + 1), width=3, style="Page.TButton",
                                command=lambda page=page: self._change_table_page(table, page))
            button.pack(side="left", padx=2, before=pager["tip"])
            buttons.append(button)
        if previous is None or previous[0] != current:
            if previous is not None and previous[0] < pages:
                buttons[previous[0]].configure(style="Page.TButton")
            buttons[current].configure(style="Current.Page.TButton")
        pager["pager_signature"] = signature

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
        self._show_table_page(table, ordered=rows)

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
        style = ttk.Style(self.root)
        body = _column_measure(table, "body", style.lookup("Treeview", "font"))
        heading = _column_measure(table, "heading", style.lookup("Treeview.Heading", "font"))
        rows = table.get_children()
        alerts = set(table.tag_has("alert")) if table is getattr(self, "market", None) else set()
        alert = _column_measure(table, "alert", table.tag_configure("alert", "font")) if alerts else body
        for key in (table["columns"] if keys is None else keys):
            widths = [heading(table.heading(key, "text"))]
            for row in rows:
                measure = alert if row in alerts else body
                widths.append(measure(str(table.set(row, key))))
            width = max(widths) + 28
            if table is getattr(self, "table", None) and key == "itemName":
                width = min(width, 240)
            table.column(key, width=width, minwidth=35, stretch=False)

    def _build_market(self):
        self.market_panel = ttk.Frame(self.tabs, padding=(0, 7, 0, 0))
        self.market_panel.rowconfigure(2, weight=1)
        self.market_panel.columnconfigure(0, weight=1)
        self.tabs.add(self.market_panel, text="当前行情")
        columns = (("id", "ID", 78), ("name", "物品", 135), ("alert", "提醒", 70), ("price", "市价 / 个", 145),
                   ("sellers", "卖一卖家人数", 125),
                   ("position", "我的挂单位置", 190), ("available", "市场数量", 88),
                   ("ahead", "首个本人挂单前方", 160), ("owned", "我的在售", 88), ("bag", "背包", 64),
                   ("strategy", "策略状态", 180))
        self.market = self._table(self.market_panel, columns)
        self.market.tag_configure("alert", background="#fff0a6", foreground="#b77900", font=("Microsoft YaHei UI", 9, "bold"))
        self.market.master.grid(row=0, column=0, sticky="ew")
        note = ttk.Label(self.market_panel, text="黄色警报：售价达标但背包无库存。位置为查询时快照；点击表头排序。Shift＋滚轮横向查看。", style="Muted.TLabel", wraplength=1000)
        note.grid(row=1, column=0, sticky="w", pady=(4, 0))


    def _build_logs(self):
        self.log_panel = ttk.Frame(self.tabs, padding=8)
        self.log_panel.columnconfigure(0, weight=1)
        self.log_panel.rowconfigure(1, weight=1)
        self.tabs.add(self.log_panel, text="运行日志")
        bar = ttk.Frame(self.log_panel)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(bar, text="本轮物品操作与报错").pack(side="left", padx=(0, 8))
        ttk.Button(bar, text="刷新", command=self.load_logs).pack(side="left", padx=3)
        self.log_more = ttk.Button(bar, text="更早记录", command=self.more_logs, state="disabled")
        self.log_more.pack(side="left", padx=3)
        ttk.Button(bar, text="回到最新", command=self._latest_log_view).pack(side="left", padx=3)
        self.log_info = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.log_info, style="Muted.TLabel").pack(side="right")
        self.log = tk.Text(self.log_panel, height=8, state="disabled", wrap="word", background="white", foreground="#393940",
                           relief="flat", borderwidth=0, font=("Microsoft YaHei UI", 9), padx=9, pady=6)
        self.log.grid(row=1, column=0, sticky="nsew")
        self.log.tag_configure("error", foreground=ERROR)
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


    def _prune_market_cache(self):
        if hasattr(self, "_market_cache"):
            allowed = {rule.itemId for rule in self.rules}
            self._market_cache = {key: value for key, value in self._market_cache.items() if key in allowed}

    def refresh_rules(self):
        if not self._view_visible():
            self._assistant_dirty = True
            return
        self._prune_market_cache()
        self._refresh_budget_hint()
        self._refresh_rule_rows()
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

    def _rule_rows(self):
        query = self.rule_search.get().strip().casefold() if hasattr(self, "rule_search") else ""
        snapshot = self._latest_snapshot
        items = {}
        for item in snapshot.get("items", ()):
            # Match the first occurrence, just like a single-item lookup.
            items.setdefault(item["id"], item)
        for index, rule in enumerate(self.rules):
            name = self.item_names.get(rule.itemId, "待游戏读取")
            if query and query not in str(rule.itemId) and query not in name.casefold():
                continue
            sell = "跟随市价" if rule.sellMode == "market" else "底价 " + self.core.copper_text(rule.sellMin)
            state = self._rule_state(rule)
            progress = _rule_progress(rule, snapshot, items.get(rule.itemId, {}))
            stage_price, bought, sold = progress.sort_values
            values = (CHECKED if rule.enabled else UNCHECKED, rule.itemId, name,
                      CHECKED if rule.buyEnabled else UNCHECKED, progress.price_text(self.core), progress.buy,
                      CHECKED if rule.sellEnabled else UNCHECKED, sell, rule.sellBatch, f"{rule.sellDuration} 小时",
                      progress.sell, strategy_rule_text(rule), state)
            sort_values = (int(rule.enabled), rule.itemId, values[2], int(rule.buyEnabled),
                           stage_price, bought, int(rule.sellEnabled),
                           rule.sellMin if rule.sellMode == "floor" else -1, rule.sellBatch,
                           rule.sellDuration, sold, int(rule.strategyEnabled), state)
            yield TableRow(str(index), values, rule.itemId, self._rule_tags(rule, state), sort_values)

    def _refresh_rule_rows(self):
        self._set_table_rows(self.table, tuple(self._rule_rows()))
        self._refresh_rule_hint()

    def _rule_state(self, rule):
        pending = getattr(self, "_operation_request", None)
        stop = getattr(self.driver, "stop", None)
        stopped = stop is not None and stop.is_set()
        pickup = getattr(self, "_pickup", None)
        if (pickup and rule.enabled and rule.itemId == pickup[0] and self.driver.active and not stopped
                and not getattr(self.driver, "paused", False) and not getattr(self.driver, "draining", False)
                and pickup[1] == self.driver.generation):
            return "取件中"
        scanning = bool(pending and pending[1] == "SCAN")
        state = serial_rule_state(rule, {} if pickup else self._latest_snapshot, active=(self.driver.active or scanning) and not stopped,
            starting=bool(pending and pending[1] == "START" and not stopped), paused=getattr(self.driver, "paused", False),
            pause_confirmed=getattr(self.driver, "pause_confirmed", False), draining=getattr(self.driver, "draining", False))
        if (rule.itemId in getattr(self, "_rule_errors", {}) and state in {"等待中", "已结束"}):
            return "操作异常"
        return state

    def _rule_tags(self, rule, state):
        if not rule.enabled or state == "已结束":
            return ()
        if getattr(self.driver, "draining", False) is True or state in {"暂停中", "暂停待确认", "等待收尾"}:
            return ("paused",)
        if state == "操作异常":
            return ("error",)
        return ("operating",) if state == "取件中" or state in ACTIVE_STAGE_TEXT.values() else ("running",)

    def _refresh_rule_progress(self):
        pager = getattr(getattr(self, "table", None), "_pager", None)
        if isinstance(pager, dict):
            rows = tuple(self._rule_rows())
            if rows != pager["rows"] or pager.get("signature") is None:
                self._set_table_rows(self.table, rows)

    def _refresh_rule_hint(self, event=None):
        if not hasattr(self, "rule_hint"):
            return
        selected = self._selected_rule_ids()
        if not self.rules:
            hint = "尚无物品规则。点击「＋ 添加」填写物品 ID；保存后再开始运行。"
        elif hasattr(self, "rule_search") and self.rule_search.get().strip() and not self.table._pager["rows"]:
            hint = "没有匹配的物品规则；修改搜索或点击「清空」显示全部。"
        elif not selected:
            hint = "Ctrl / Shift 多选，Ctrl+A 全选；跨页保留选中。数量单位为个；— 待查询，≥ 已确认下限。双击或右键可编辑。"
        elif len(selected) > 1:
            hint = f"已选 {len(selected)} 个物品（跨页保留），顶部「删除」批量删除；编辑请只选一项，或右键指定物品。"
        else:
            rule = next(rule for rule in self.rules if rule.itemId in selected)
            item = _snapshot_item(self._latest_snapshot, rule.itemId)
            prefix = ("暂停中 · 最近快照 · " if getattr(self.driver, "pause_confirmed", False) else
                      "暂停待确认 · 最近快照 · " if getattr(self.driver, "paused", False) else
                      "最近快照 · " if self.driver.active else "桌面已结束 · 最近快照 · ")
            if self.driver.active and getattr(self.driver, "recovering", False):
                prefix = "等待恢复 · 最近快照 · "
            elif self.driver.active and getattr(self.driver, "waiting_ah", False):
                prefix = "等待拍卖行 · 重开后自动继续 · 最近快照 · "
            spent = _effective_spent(self._latest_snapshot)
            bought, _ = _rule_counts(self._latest_snapshot, rule.itemId, item)
            item = {**item, "runBought": bought, "runBoughtKnown": bought is not None}
            progress = self._latest_snapshot.get("ruleProgress", {})
            baseline = progress.get("baselineAt") if progress.get("runId") == self._latest_snapshot.get("runId") else None
            sale_note = "；已售等待首次完整查询"
            if baseline:
                stamp = read_time(baseline, "")
                sale_note = "；已售统计自 " + stamp if stamp else "；已售统计起点待核实"
            hint = prefix + rule_condition_text(rule, item, self.config.budget, spent) + sale_note
        _set_label(self.rule_hint, hint)

    def _purchase_progress(self, item_id=None):
        snapshot = getattr(self, "_latest_snapshot", {})
        bought, _, spent = effective_buy_progress(snapshot, item_id)
        return bought, spent

    def _refresh_budget_hint(self):
        if not hasattr(self, "budget_hint"):
            return
        snapshot = getattr(self, "_latest_snapshot", {})
        spent, reserved = snapshot.get("runSpent", 0), snapshot.get("reservedSpent", 0)
        available = max(0, self.config.budget - _effective_spent(snapshot))
        note = f" · 未确认保留 {self.core.copper_text(reserved)}" if reserved else ""
        _set_label(self.budget_hint, f"本轮已花 {self.core.copper_text(spent)}{note} · 可用 {self.core.copper_text(available)}")


    def update_names(self, items, *, refresh=True):
        changed = False
        for item in items:
            name, item_id = item["name"], item["id"]
            if name and name not in (str(item_id), f"物品 {item_id}") and self.item_names.get(item_id) != name:
                self.item_names[item_id] = name
                changed = True
        if changed:
            if refresh:
                self.refresh_rules()
            try:
                temporary = self.names_path.with_name(self.names_path.name + ".new")
                temporary.write_text(json.dumps(self.item_names, ensure_ascii=False), encoding="utf-8")
                os.replace(temporary, self.names_path)
            except OSError:
                self.status.set("名称已显示，但本地名称缓存未能保存")
        return changed

    def read_config(self, rules=None, *, settings=None):
        try:
            budget = settings["budget"] if settings is not None and "budget" in settings else self.budget.get()
        except ValueError as exc:
            raise self.core.ValidationError(f"本轮买入预算：{exc}") from None
        value = replace(self.config, budget=budget, rules=tuple(self.rules if rules is None else rules)).to_dict()
        if settings is not None:
            value.update(settings)
        return self.core.Config.parse(value)

    def _save_rules(self, rules, *, settings=None):
        if self._block_editing():
            return False
        config = self.read_config(rules) if settings is None else self.read_config(rules, settings=settings)
        self.core.save_config(self.config_path, config)
        self.config, self.rules = config, list(config.rules)
        try:
            self._config_request = self.driver.update_config(config)
        except Exception:
            self.refresh_rules()
            raise
        self.refresh_rules()
        self.status.set("设置已保存；继续时沿用当前物品，结束后开始建立新一轮。")
        return True

    def _vial_busy(self):
        vial_dialog = getattr(self, "_vial_dialog", None)
        return (getattr(self.driver, "vial_busy", False) is True
                or vial_dialog is not None and vial_dialog.busy
                or getattr(self, "_vial_close_pending", False))

    def _editing_locked(self):
        driver = self.driver
        vial_busy = self._vial_busy()
        explicit = getattr(driver, "editing_locked", None)
        if type(explicit) is bool:
            return (explicit or vial_busy or getattr(driver, "draining", False) is True
                    or bool(getattr(self, "_operation_request", None)))
        return (vial_busy or getattr(driver, "draining", False) is True
                or getattr(driver, "active", False) is True
                or bool(getattr(self, "_operation_request", None))
                or (getattr(driver, "paused", False) is True
                    and getattr(driver, "pause_confirmed", False) is not True))

    def _block_editing(self):
        if not self._editing_locked():
            return False
        self.status.set("正在运行或确认收尾；完全暂停或结束后可修改规则与设置。")
        return True

    def save_settings(self):
        if self._block_editing():
            return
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
        self._select_rule(item_id, next(n for n, rule in enumerate(self.rules) if rule.itemId == item_id))
        row = self.table.identify_row(event.y)
        if row:
            self.table.focus(row)
            self.table.see(row)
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
        try:
            return self.table.column(column, "id")
        except tk.TclError:
            return None

    def _toggle_selected(self, event):
        selected = self._selected_rule_ids()
        if len(selected) == 1:
            index = next(n for n, rule in enumerate(self.rules) if rule.itemId in selected)
            self._toggle_rule(index, "enabled")
        elif selected:
            self.status.set("空格切换启用时请只选一个物品；多选可使用顶部「删除」。")
        return "break"

    def _toggle_rule(self, index, key):
        if self._block_editing():
            return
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
            self._show_table_page(self.table, ordered=ordered)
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
        if self._block_editing():
            return
        selection = set() if adding else {target_id} if target_id is not None else self._selected_rule_ids()
        if not adding and not selection:
            self.status.set("请先选中要编辑的物品，或点击「＋ 添加」。")
            return
        if not adding and len(selection) != 1:
            self.status.set("编辑时请只选一个物品，或右键指定要编辑的物品。")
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
                     ("enabled", "buyEnabled", "sellEnabled", "strategyEnabled")}
        ttk.Checkbutton(top, text="启用此物品", variable=variables["enabled"]).pack(side="left")
        book = ttk.Notebook(body)
        book.grid(row=1, column=0, sticky="nsew")
        pages = [ScrollPage(book) for _ in range(2)]
        buy, sell = (page.content for page in pages)
        for page, title in zip(pages, ("买入", "卖出")):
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
        ttk.Radiobutton(sell, text="跟随市价（卖一）", value="market", variable=mode).grid(row=1, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Radiobutton(sell, text="跟随市价，但不低于指定底价", value="floor", variable=mode).grid(row=2, column=0, columnspan=2, sticky="w", pady=4)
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
        ttk.Checkbutton(sell, text="开启策略挂单 · 仅此物品", variable=variables["strategyEnabled"]).grid(row=10, column=0, columnspan=2, sticky="w", pady=6)
        ttk.Label(sell, text="每遍规则最多跟挂 1 批，与空格轻跳间隔无关。\n本人领先且市价未降低：不追加。\n前方有别人，或市价降低：跟挂一批。\n确认全部售完后，可按策略补一批。\n仍须达到底价，不超过在售上限和背包库存。\n多个物品按顺序处理，交易逐笔确认。", style="Muted.TLabel", wraplength=460).grid(row=11, column=0, columnspan=2, sticky="w", pady=(6, 10))

        def save():
            if self._block_editing():
                return
            try:
                money_labels = {"buyMax": "最高买入价", "sellMin": "指定底价", "sellFallback": "无挂单时售价"}
                amounts = {}
                for key, widget in money.items():
                    try:
                        amounts[key] = widget.get()
                    except ValueError as exc:
                        raise self.core.ValidationError(f"{money_labels[key]}：{exc}") from None
                value = {**asdict(rule), **buy_stages.get(), "itemId": item_id.get().strip(), "sellMode": mode.get(),
                         "sellDuration": duration_values.get(duration.get()),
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
        if self._block_editing():
            return
        selected = self._selected_rule_ids() if target_ids is None else set(target_ids)
        selected.intersection_update(rule.itemId for rule in self.rules)
        if not selected:
            self.status.set("请先选中要删除的物品。")
            return
        descriptions = [f"{self.item_names.get(rule.itemId, '未读取名称')}（{rule.itemId}）" for rule in self.rules if rule.itemId in selected]
        prompt = (f"删除 {descriptions[0]} 的规则？" if len(selected) == 1 else
                  f"删除选中的 {len(selected)} 个物品规则（含其他页）？\n" + "、".join(descriptions))
        if messagebox.askyesno("确认删除规则", prompt + "\n\n已有挂单、交易计数、历史与账本保留。", parent=self.root):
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
        if hashlib.sha256(pairing_code.encode("utf-8")).hexdigest() != _INSTALLER_PROMPT_DIGEST:
            messagebox.showerror("配对失败", "配对码不正确，未开始安装", parent=self.root)
            return
        from wow_auction.ui.installer_ui import InstallerDialog
        self._installer_dialog = InstallerDialog(self)

    def issue(self, operation):
        if getattr(self.driver, "mailbox_busy", False) is True:
            self.status.set("邮箱操作正在进行，请先停止或等待完成。")
            return
        vial_dialog = getattr(self, "_vial_dialog", None)
        if (getattr(self.driver, "vial_busy", False) is True
                or vial_dialog is not None and vial_dialog.busy
                or getattr(self, "_vial_close_pending", False)):
            self.status.set("商店操作正在进行或确认收尾；请先停止购买并等待完成。")
            return
        if getattr(self.driver, "draining", False) is True:
            self.status.set("正在确认已提交操作，请等待收尾完成。")
            return
        if getattr(self, "_installer_dialog", None) is not None:
            self.status.set("请先关闭插件安装窗口。")
            return
        if getattr(self, "_operation_request", None) is not None:
            self.status.set("正在处理上一项操作，请等待完成；结束和 F12 随时可用。")
            return
        if operation == "START" and self.driver.active:
            self.status.set("已开始，正在等待恢复；无需再次开始。" if getattr(self.driver, "recovering", False)
                            else "已开始，正在等待拍卖行；重新打开后自动继续。" if getattr(self.driver, "waiting_ah", False)
                            else "已经在运行；完全暂停或结束后可修改设置。")
            return
        if operation == "SCAN" and self._editing_locked():
            self.status.set("请先结束本轮，再单独查价。")
            return
        if getattr(self.driver, "paused", False) and operation != "RESUME":
            self.status.set("本轮已暂停；点击“继续运行”，或点击结束后重新开始。")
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
        if getattr(self.driver, "draining", False) is True:
            return
        if self._pending_operation() is not None:
            self._hold_run()
            return
        if getattr(self.driver, "paused", False):
            if not self.driver.pause_confirmed:
                if getattr(self.driver, "stop_settled_unconfirmed", False) is True:
                    self.issue("RESUME")
                    return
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
        if getattr(self.driver, "draining", False) is True:
            return
        try:
            self.driver.hold()
            # hold advances the driver generation. Its cancelled request may finish later.
            self._operation_request = None
            self.status.set("正在暂停，等待游戏确认并完成已提交操作；完成后可继续原物品。")
        except (self.core.ValidationError, self.core.BridgeError, OSError) as exc:
            self.status.set("暂停未完成：" + str(exc))
            messagebox.showerror("暂停未完成", str(exc), parent=self.root)
        self._update_controls()
        self.refresh_rules()
        self._refresh_metrics()

    def pause(self):
        if getattr(self.driver, "draining", False) is True:
            return
        self.driver.pause()
        self._operation_request = None
        self.status.set("正在结束并确认已提交操作；收尾后可开始新一轮。" if getattr(self.driver, "draining", False) is True
                        else "操作已结束；下次开始建立新一轮，历史计数保留。")
        self._update_controls()
        self._refresh_metrics()
        self._refresh_rule_hint()

    def _update_controls(self):
        pending = self._pending_operation()
        paused = getattr(self.driver, "paused", False)
        confirmed = getattr(self.driver, "pause_confirmed", False)
        stop = getattr(self.driver, "stop", None)
        active = self.driver.active and not (stop is not None and stop.is_set())
        draining = getattr(self.driver, "draining", False) is True
        pickup = getattr(self, "_pickup", None)
        if pickup and (not active or draining or paused or pickup[1] != self.driver.generation):
            self._set_pickup_status()
        market = self._market_status()
        locked = self._editing_locked()
        for control in (*getattr(self, "_setting_widgets", ()), *getattr(self, "_rule_edit_widgets", ())):
            if isinstance(control, (ttk.Entry, ttk.Button, ttk.Checkbutton, ttk.Combobox)):
                update_control(control, disabled=locked)
        if hasattr(self, "install_button"):
            update_control(self.install_button, disabled=locked or paused)
        if hasattr(self, "vial_button") or hasattr(self, "transfer_button"):
            manual_busy = locked or bool(self._manual_blocked_reason(include_paused=False, market=market))
            if hasattr(self, "vial_button"):
                update_control(self.vial_button, disabled=manual_busy)
            if hasattr(self, "transfer_button"):
                update_control(self.transfer_button, disabled=manual_busy or self._transfer_busy())
        if hasattr(self, "start_button"):
            pending_text = {"START": "正在开始 · 点击暂停", "SCAN": "正在查价 · 点击暂停",
                            "RESUME": "正在继续 · 点击暂停"}
            text = (pending_text.get(pending[1], "正在处理 · 点击暂停") if pending else "继续运行" if paused and confirmed
                    else "继续运行 · 重新确认" if paused and getattr(self.driver, "stop_settled_unconfirmed", False) is True
                    else "重试暂停" if paused
                    else "运行中" if active else "开始运行")
            update_control(self.start_button, text="正在收尾" if draining else text,
                           disabled=draining or self._vial_busy() or getattr(self.driver, "reentry_busy", False) is True
                           or getattr(self.driver, "mailbox_busy", False) is True)
            update_control(self.scan_button, disabled=locked or paused)
        if hasattr(self, "stop_button"):
            update_control(self.stop_button, disabled=draining)
        guardian = getattr(self, "_guardian_settings", None)
        if guardian is not None:
            guardian.update_controls(locked=locked, paused=paused, can_restart=active and not draining)
        if hasattr(self, "root") and isinstance(self.root, tk.Misc):
            self._update_drain_layer(draining or getattr(self, "_upgrade_pending", False))
        if hasattr(self, "status_label"):
            self._show_activity(*self._current_activity(active, paused, draining, pending, market))

    def _show_activity(self, text, colour):
        # Keep ordinary notices underneath the live line, including stop/failure details.
        if self._activity_display == (text, colour):
            return
        self._activity_display = None
        if text:
            self._activity.set(text)
        self.status_label.configure(textvariable=self._activity if text else self.status, foreground=colour)
        self._activity_display = text, colour

    def _current_activity(self, active, paused, draining, pending, market):
        driver = self.driver
        if getattr(driver, "stop_settled_unconfirmed", False) is True:
            return "", ERROR
        if draining:
            return "正在收尾 · " + self._drain_description(), PAUSED
        if paused:
            return "", PAUSED
        if self._pickup:
            item_id, _, message = self._pickup
            name = self.item_names.get(item_id)
            return (f"{name} · 取件中" if name else message), RUNNING
        for page in (self.mailbox_page, self._vial_dialog):
            if page is not None and page._pending:
                return page.activity, PAUSED if page._stopping else RUNNING
        if getattr(driver, "failed", None) and driver.failed.is_set():
            return "", ERROR
        if driver.stop.is_set() and not pending:
            return "", WAITING
        if getattr(driver, "reentry_busy", False) or getattr(driver, "guardian_busy", False):
            retry = getattr(driver, "guardian_retry_status", "")
            return (retry, WAITING) if retry else ("", RUNNING)
        state = market.get("state")
        if state in {"scanning", "transferring"} and not market.get("queryReleased"):
            return MARKET_STAGES[state], RUNNING
        if pending and pending[1] in {"START", "RESUME"}:
            return ("正在开始运行" if pending[1] == "START" else "正在继续本轮"), WAITING
        if active and (getattr(driver, "waiting_ah", False) or getattr(driver, "recovering", False)):
            return "", WAITING
        if active or pending and pending[1] == "SCAN":
            action, action_colour = auction_activity(self._latest_snapshot, self.item_names)
            if action:
                return action, action_colour
        if state in MARKET_STAGES:
            return MARKET_STAGES[state], state_colour(state)
        return "", WAITING

    def _drain_description(self):
        stage = str(getattr(self.driver, "drain_stage", "") or "")
        execution = self._latest_snapshot.get("execution") or {}
        item_id = execution.get("itemId")
        item = f"{self.item_names.get(item_id, '物品')}（{item_id}） · " if item_id else ""
        return item + ACTIVE_STAGE_TEXT.get(stage, {"idle": "确认暂停或结束状态", "paused": "确认暂停状态",
            "interval": "确认当前物品处理结果", "wait_ah": "读取最终余额与数量",
            "archiving": "保存待确认异常订单", "stopping": "确认游戏停止状态"}.get(stage, stage or "正在等待游戏确认"))

    def _update_drain_layer(self, draining):
        layer = getattr(self, "_drain_layer", None)
        if not draining:
            if layer is not None:
                self._drain_progress.stop()
                layer.grab_release()
                layer.destroy()
                self._drain_layer = None
            return
        if layer is None:
            layer = self._drain_layer = tk.Toplevel(self.root)
            layer.title("操作收尾")
            layer.transient(self.root)
            layer.resizable(False, False)
            layer.protocol("WM_DELETE_WINDOW", lambda: None)
            card = ttk.Frame(layer, padding=20)
            card.pack(fill="both", expand=True)
            ttk.Label(card, text="正在确认收尾，请等待", foreground=PAUSED).pack(pady=(0, 14))
            self._drain_text = tk.StringVar()
            ttk.Label(card, textvariable=self._drain_text, wraplength=560).pack(pady=(0, 14))
            self._drain_progress = ttk.Progressbar(card, mode="indeterminate", length=380)
            self._drain_progress.pack()
            ttk.Label(card, text="完成确认或记录异常后自动解除；暂停继续原物品，结束后开始新一轮。",
                      style="Muted.TLabel", wraplength=560).pack(pady=(14, 0))
            layer.update_idletasks()
            width = min(640, max(400, self.root.winfo_width() - 36))
            layer.geometry(f"{width}x260+{max(0, self.root.winfo_rootx() + (self.root.winfo_width() - width) // 2)}+{max(0, self.root.winfo_rooty() + (self.root.winfo_height() - 260) // 2)}")
            layer.lift()
            layer.grab_set()
            layer.focus_set()
            self._drain_progress.start(12)
        if getattr(self, "_upgrade_pending", False):
            _set_label(self._drain_text, "安装程序已请求升级。正在结束任务并等待已提交的操作完成，确认成功后助手将自动退出。")
            return
        _set_label(self._drain_text, self._drain_description())

    def show_anomalies(self):
        dialog = getattr(self, "_anomaly_dialog", None)
        if dialog is not None and dialog.window.winfo_exists():
            dialog.window.lift()
            return
        self._anomaly_dialog = AnomalyDialog(self.root, self.driver, self.core,
            on_close=lambda: setattr(self, "_anomaly_dialog", None), item_names=self.item_names)

    def _market_status(self):
        read = getattr(self.driver, "market_status", None)
        try:
            return (read() or {}) if read else {}
        except Exception:
            return {"state": "unavailable"}

    def _manual_blocked_reason(self, *, include_paused=True, market=None):
        if self._editing_locked() or getattr(self.driver, "active", False) is True:
            return "拍卖或商店操作正在运行、启动或确认收尾，请先停止并等待完成。"
        if include_paused and getattr(self.driver, "paused", False) is True:
            return "拍卖助手本轮暂停中，请先结束本轮再操作。"
        if getattr(self.driver, "mailbox_busy", False) is True:
            return "邮箱操作正在进行，请先停止并等待完成。"
        if getattr(self, "_config_request", None):
            return "设置正在应用，请等待完成后再操作。"
        installer = getattr(self, "_installer_dialog", None)
        if installer is not None:
            return "请先关闭插件安装窗口。"
        state = (self._market_status() if market is None else market).get("state")
        if state in MARKET_STAGES:
            return "行情正在采集，请先停止并等待完成。"
        if state == "unavailable":
            return "行情状态暂不可读，请稍后重试。"
        return ""

    def _transfer_busy(self):
        driver = self.driver
        return (self._closed or self._choosing_transfer or self._upgrade_pending
                or getattr(self, "_reentry_close_pending", False)
                or getattr(driver, "paused", False) is True
                or getattr(driver, "reentry_busy", False) is True
                or getattr(driver, "updating", False) is True
                or getattr(driver, "background_alive", False) is True
                or getattr(driver, "market_requested", False) is True
                or getattr(driver, "stop_failed", False) is True
                or bool(getattr(getattr(driver, "jobs", None), "unfinished_tasks", 0))
                or driver.ledger.state["pending"] is not None)

    def request_transfer(self, action):
        if self._closed:
            return
        if self._transfer_busy() or self._manual_blocked_reason():
            self.status.set("请先结束所有任务并等待收尾，再管理资料。")
            return
        self._choosing_transfer = True
        try:
            path = choose_transfer_file(self.root, action)
        finally:
            self._choosing_transfer = False
        if path is None or self._closed:
            return
        # A native picker runs a nested event loop. A scan may have started meanwhile.
        if self._transfer_busy() or self._manual_blocked_reason():
            self.status.set("当前仍有任务，未执行资料操作。请在所有任务结束后重试。")
            return
        self._pending_transfer = (action, path)
        self.close()
        if not self._closed:
            self._pending_transfer = None

    def show_vial_purchase(self):
        dialog = getattr(self, "_vial_dialog", None)
        if dialog is not None and dialog.window.winfo_exists():
            dialog.window.lift()
            return
        reason = self._manual_blocked_reason(include_paused=False)
        if reason:
            self.status.set(reason)
            return
        self._vial_dialog = VialPurchaseDialog(self.root, self.driver, self.core,
            on_close=lambda: setattr(self, "_vial_dialog", None), blocked_reason=self._manual_blocked_reason)
        self._vial_dialog.scan()
        self._update_controls()

    def _toggle_auto_pickup(self):
        try:
            self._save_rules(self.rules, settings={"auto_pickup": self.auto_pickup.get(), "budget": self.config.budget})
        except (ValueError, self.core.BridgeError, OSError) as exc:
            messagebox.showerror("自动取件保存或应用失败", str(exc), parent=self.root)
        finally:
            self.auto_pickup.set(self.config.auto_pickup)

    def show_auto_pickup_settings(self):
        if self._block_editing():
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("自动取件")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=18)
        body.pack(fill="both", expand=True)
        row = ttk.Frame(body)
        row.pack(anchor="w")
        ttk.Label(row, text="每次取件数量").pack(side="left")
        quantity = ttk.Entry(row, name="pickup_quantity", width=12)
        quantity.insert(0, str(self.config.pickup_quantity))
        quantity.pack(side="left", padx=8)
        ttk.Label(row, text="个").pack(side="left")
        ttk.Label(body, text="仅为已启用卖出的物品补货，所有物品共用同一数量。\n"
                  "只取完整附件，无法凑足时取不超过设定数量的最大组合。\n"
                  "勾选主界面的「自动取件」后生效。\n\n"
                  "暴风城 61.4，70.5 附近自动调整朝向和镜头。\n"
                  "如需自定义视角（会覆盖游戏第 5 个镜头预设）\n"
                  "站定后在游戏里输入 /waa mailview，90 秒内右键邮箱顶部。\n"
                  "成功打开后优先使用这台电脑保存的视角。", style="Muted.TLabel").pack(anchor="w", pady=12)

        def save():
            try:
                settings = {"pickup_quantity": quantity.get().strip(), "budget": self.config.budget}
                if self._save_rules(self.rules, settings=settings):
                    dialog.destroy()
            except (ValueError, self.core.BridgeError, OSError) as exc:
                messagebox.showerror("自动取件保存或应用失败", str(exc), parent=dialog)

        ttk.Button(body, text="保存设置", style="Accent.TButton", command=save).pack(side="right")
        ttk.Button(body, text="取消", command=dialog.destroy).pack(side="right", padx=8)
        dialog.grab_set()
        dialog.bind("<Escape>", lambda event: dialog.destroy())
        quantity.bind("<Return>", lambda event: save())
        quantity.selection_range(0, "end")
        quantity.focus_set()

    def show_guardian_settings(self):
        if getattr(self.driver, "draining", False) is True or getattr(self.driver, "reentry_busy", False) is True:
            self.status.set("请等待当前守护或收尾步骤完成。")
            return
        if self._guardian_settings.show(self.config, on_save=self._save_guardian_settings,
                on_test=self.test_reentry, on_restart=self._restart_guardian_run,
                editing_blocked=self._block_editing, bridge_error=self.core.BridgeError):
            self._update_controls()

    def _save_guardian_settings(self, settings):
        return self._save_rules(self.rules, settings={**settings, "budget": self.config.budget})

    def _save_mailbox_settings(self, settings):
        return self._save_rules(self.rules, settings={**settings, "budget": self.config.budget})

    def _restart_guardian_run(self):
        try:
            self.driver.submit("GUARDIANRESTART")
            self.status.set("已请求保留原轮次重启；先确认已发操作，结束/F12可取消。")
        except (ValueError, self.core.BridgeError) as exc:
            self.status.set(str(exc))

    def test_reentry(self, *, restart=False):
        if self._editing_locked() or getattr(self.driver, "paused", False) is True:
            self.status.set("请先结束其他任务，再测试返回拍卖行。")
            return
        try:
            self.driver.submit_reentry(restart=restart)
            self.status.set("正在测试返回拍卖行；本测试不启动交易，结束/F12可取消。")
        except (ValueError, self.core.BridgeError) as exc:
            self.status.set(str(exc))
        self._update_controls()

    def _request_result(self, result):
        if result.get("operation") == "GUARDIANRESTART":
            self.status.set("守护重启已排队，正在保留原轮次。" if result.get("ok") else str(result.get("error", "重启请求未完成")))
            return
        if result.get("operation") in {"REENTER", "RESTARTGAME"}:
            self.status.set("返回拍卖行测试完成；未启动交易，所有原设置保留。" if result.get("ok") else "返回拍卖行测试未完成：" + str(result.get("error", "")))
            self._update_controls()
            return
        if result.get("operation") in {"VIALSCAN", "VIALBUY"}:
            dialog = getattr(self, "_vial_dialog", None)
            if dialog is not None:
                dialog.handle_result(result)
            return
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
                message = "设置已保存；本轮保持暂停，继续时应用当前规则，原物品与本轮计数保留。" if getattr(self.driver, "paused", False) else "设置已保存；下一次开始时应用。"
            else:
                message = "本地设置已保存，但尚未应用：" + str(result.get("error", "未收到确认"))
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
            self.status.set("本轮已暂停；点击“继续运行”继续原轮，预算、计数与买入阶段保留。")
        elif state == "unconfirmed" and self.driver.paused:
            self.status.set(("收尾异常已归档，游戏侧停止未确认；请点击结束后开始新一轮。"
                             if getattr(self.driver, "stop_settled_unconfirmed", False) is True else
                             "本地已暂停，游戏暂停尚未确认；可点击「重试暂停」，或点击结束。") + str(data.get("error", "")))
        elif state == "pending" and self.driver.paused and not self.driver.pause_confirmed:
            self.status.set("本地已暂停，正在等待游戏确认；可点击「重试暂停」。")
        elif state == "running" and self.driver.active and not self.driver.paused:
            self.status.set("已继续本轮运行，预算、计数与买入阶段保留。")
        self._update_controls()

    def _set_pickup_status(self, data=None):
        generation = self.driver.generation
        if data and data.get("generation", generation) != generation:
            return
        if data and data.get("message"):
            self._pickup = (data["itemId"], generation, data["message"])
        else:
            self._pickup = None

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
                same = old_args == args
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
                from wow_auction.storage.trade_log import load_trade_log
                options = {"before_id": args[2]} if args[1] == "older" else {"after_id": args[2]} if args[1] == "newer" else {}
                result = load_trade_log(directory, min_id=args[3], max_id=args[4], limit=200,
                                        include_operations=True, **options)
            except Exception:
                result = {"error": "读取本地记录失败；文件已保留。"}
            results.put((kind, generation, args, result))

        self._read_thread = threading.Thread(target=worker, name="WAA-trade-log-reader", daemon=True)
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
        if kind == "logs":
            self._logs_result(args, result)

    def _price_status(self, item):
        status = item.get("priceStatus", "unknown")
        return {"valid": "已就绪", "empty": "无挂单", "filtered": "未确认", "unknown": "未确认",
                "incomplete": "查询未完成", "disabled": "已停用", "stale": "行情失效", "unsupported": "接口未支持"}.get(status, "未确认")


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
                if self._log_seen and getattr(self, "_log_display_key", None) is None:
                    self._log_display_key = self._log_scope_key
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
        if getattr(self, "_log_display_key", None) is not None and self._log_display_key != self._log_scope_key:
            self._log_view_note()
        else:
            self.log_info.set("正在读取本轮操作…")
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
        retained = (getattr(self, "_log_display_key", None) is not None
                    and self._log_display_key != self._log_scope_key)
        if retained:
            note = "正在等待读取本轮操作；当前保留上一轮记录"
        elif self._log_scope is None:
            note = "等待本轮首次完整查询"
        elif self._log_full:
            note = "当前显示已达5000条；回到最新可继续更新"
        elif not self._log_seen:
            note = "本轮暂无已确认操作"
        else:
            note = "跟随最新记录" if self._log_follow else "查看历史中 · 回到底部恢复跟随"
        progress = self._latest_snapshot.get("ruleProgress", {})
        if progress.get("tradePending") and progress.get("runId") == self._latest_snapshot.get("runId"):
            note += " · 结束时有未决，请查看异常记录"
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

    def _edit_log_entries(self, entries, *, reset=False, remove=()):
        preserve = not reset and not getattr(self, "_log_follow", True)
        if preserve:
            self.log.mark_set("trade_view", self.log.index("@0,0"))
            self.log.mark_gravity("trade_view", "right")
        self.log.configure(state="normal")
        current = getattr(self, "_log_entries", [])
        if reset:
            self.log.delete("1.0", "end")
            current = []
        for index in range(len(current) - 1, -1, -1):
            if current[index][1] in remove:
                self.log.delete(f"{index + 1}.0", f"{index + 2}.0")
                current.pop(index)
        keys = [entry[0] for entry in current]
        identities = {entry[1] for entry in current}
        for entry in sorted(entries):
            if entry[1] in identities:
                continue
            index = bisect_right(keys, entry[0])
            self.log.insert(f"{index + 1}.0", entry[2], entry[3])
            current.insert(index, entry)
            keys.insert(index, entry[0])
            identities.add(entry[1])
        self._log_entries = current
        self.log.configure(state="disabled")
        if getattr(self, "_log_follow", True):
            self.log.see("end")
        elif preserve:
            self.log.yview("trade_view")
            self.log.mark_unset("trade_view")

    def _record_log_error(self, identity, message, *, item_id=0, quantity=0):
        if not hasattr(self, "log"):
            return
        errors = getattr(self, "_log_errors", [])
        if any(row["identity"] == identity for row in errors):
            return
        message = " ".join("".join(c if c.isprintable() else " " for c in str(message)).split())[:1000]
        if not message:
            return
        self._log_error_serial = getattr(self, "_log_error_serial", 0) + 1
        at = time.time()
        name = getattr(self, "item_names", {}).get(item_id, "未知物品")
        name = " ".join("".join(c if c.isprintable() else " " for c in str(name)).split())
        item = f" {name}({item_id})" if type(item_id) is int and item_id > 0 else ""
        count = f" ×{quantity}" if type(quantity) is int and quantity > 0 else ""
        entry = ((at, 1, self._log_error_serial), ("error", self._log_error_serial),
                 f"{datetime.fromtimestamp(at):%Y-%m-%d %H:%M:%S} 错误{item}{count}：{message}\n", "error")
        errors.append({"identity": identity, "runId": getattr(self, "_latest_snapshot", {}).get("runId", ""),
                       "entry": entry})
        expired = errors[:-100]
        self._log_errors = errors[-100:]
        self._edit_log_entries([entry], remove={row["entry"][1] for row in expired})

    def _snapshot_log_errors(self, data):
        execution = data.get("execution") or {}
        errors = self._rule_errors = dict(getattr(self, "_rule_errors", {}))
        if execution.get("stage") in ACTIVE_STAGE_TEXT:
            errors.pop(execution.get("itemId"), None)
        session = data.get("session", "")
        previous_session, last_event = getattr(self, "_rule_error_event_cursor", (session, 0))
        if previous_session != session:
            last_event = 0
        reported = set()
        for event in data.get("events", []):
            if event.get("type") == "error":
                reported.add(event.get("message", ""))
                if event.get("item") and event.get("seq", 0) > last_event:
                    errors[event["item"]] = event.get("message", "")
                self._record_log_error(("addon", data.get("session"), event.get("seq")), event.get("message", ""),
                                       item_id=event.get("item", 0), quantity=event.get("qty", 0))
        self._rule_error_event_cursor = (session, max([last_event, *[event.get("seq", 0) for event in data.get("events", [])]]))
        if data.get("error") and data["error"] not in reported:
            if execution.get("itemId"):
                errors[execution["itemId"]] = data["error"]
            self._record_log_error(("snapshot", data.get("session"), data["error"]), data["error"],
                                   item_id=(data.get("execution") or {}).get("itemId", 0))

    def _operation_log_error(self, data):
        if data.get("type") not in {"action_failed", "sell_unconfirmed"}:
            return
        pending = data.get("pending") or {}
        intent = pending.get("intent") or pending
        record = data.get("record") or {}
        message = data.get("message") or record.get("reason") or {
            "not_sent": "操作失败，未提交", "unconfirmed": "操作结果未确认，请核对异常记录"
        }.get(data.get("status"), "操作失败，请核对异常记录")
        self._record_log_error(("action", pending.get("session"), pending.get("actionId")), message,
                               item_id=intent.get("itemId", 0), quantity=intent.get("qty", 0))

    def _request_log_error(self, result):
        if (result.get("ok") is False and result.get("severity") != "info"
                and result.get("error") not in {None, "", "请求已取消"}):
            self._record_log_error(("request", result.get("request")), result["error"])

    def _logs_result(self, args, result):
        self._log_read_pending = False
        unavailable = result.get("available") is False and getattr(self, "_log_display_key", None) is not None
        if "error" in result or unavailable:
            retained = (getattr(self, "_log_display_key", None) is not None
                        and self._log_display_key != getattr(self, "_log_scope_key", None))
            self.log_info.set("读取失败，可重试；" + ("上一轮记录保留。" if retained else "已显示记录保留。"))
            self._record_log_error(("log-read", args[0], args[1]), result.get("error") or "本地操作记录暂不可用")
            if args[1] == "older":
                self._log_next_before = args[2]
            if self._log_next_before is not None:
                self.log_more.configure(state="normal")
            return
        from wow_auction.storage.trade_log import format_operation_entry
        mode = args[1]
        rows = [row for row in result["rows"] if mode == "latest" or row["id"] not in self._log_seen]
        if mode != "latest" and len(self._log_seen) + len(rows) > 5000 and not self._log_follow:
            self._log_full = True
            self._log_view_note()
            return
        try:
            lines = [((row.get("evidenceAt", row["at"]), 0, row["id"]), ("trade", row["id"]),
                      format_operation_entry(row, self.item_names, self.core.copper_text) + "\n", "") for row in rows]
        except (ValueError, TypeError, KeyError, OverflowError, OSError):
            self.log_info.set("操作记录不可读，已显示内容保留。")
            self._record_log_error(("log-format", args[0]), "操作记录不可读，已显示内容保留")
            return
        if mode == "latest":
            self._log_seen.clear()
            self._log_full = False
            lines.extend(row["entry"] for row in getattr(self, "_log_errors", []) if row["runId"] == args[0])
        self._log_seen.update(row["id"] for row in rows)
        removed = set()
        if len(self._log_seen) > 5000:
            excess = len(self._log_seen) - 5000
            removed = {("trade", value) for value in sorted(self._log_seen)[:excess]}
            self._log_seen = set(sorted(self._log_seen)[excess:])
            self._log_next_before = min(self._log_seen)
        self._edit_log_entries([line for line in lines if line[1] not in removed], reset=mode == "latest", remove=removed)
        if mode in {"latest", "older"}:
            self._log_next_before = result.get("next_before_id") if result.get("has_more") else None
        if mode != "older":
            self._log_latest_id = max(args[3], result.get("latest_id", self._log_latest_id))
            if mode == "latest" or not result.get("has_more"):
                self._log_loaded_scope = (args[0], args[3], args[4])
        self._log_display_key = (args[0], args[3])
        self.log_more.configure(state="normal" if self._log_next_before is not None and len(self._log_seen) < 5000 else "disabled")
        self._log_view_note()

    def _snapshot(self, data, *, render=True):
        self._latest_snapshot = data
        self._snapshot_log_errors(data)
        inventory = data.get("inventory")
        previous_scope = getattr(self, "_market_scope", ("", ""))
        scope = snapshot_market_scope(data)
        identity = scope[0]
        changed = hasattr(self, "_market_scope") and scope != previous_scope
        self._market_scope = scope
        cache = getattr(self, "_market_cache", {})
        if changed:
            cache = {}
        self._market_cache = dict(cache)
        self._accept_inventory(inventory, observation=data.get("inventoryObservation"),
            identity=identity,
            stale=data.get("inventoryStale", False) or not identity and not isinstance(inventory, dict),
            error=data.get("inventoryError", ""))
        for item in data["items"]:
            if item.get("complete") is True:
                self._market_cache[item["id"]] = {key: item[key] for key in MARKET_DISPLAY_FIELDS if key in item}
            elif item["id"] in cache:
                self._market_cache[item["id"]] = {**cache[item["id"]],
                    **{key: item[key] for key in ("bag", "owned") if key in item}}
        self._overlay_actual_inventory()
        if self.update_names(data["items"], refresh=False) is True:
            self._snapshot_names_changed = True
        if render:
            self._refresh_snapshot_view()

    def _refresh_snapshot_view(self):
        names_changed = getattr(self, "_snapshot_names_changed", False)
        self._snapshot_names_changed = False
        if not self._view_visible():
            self._assistant_dirty = True
            self._market_dirty = True
            return
        if names_changed:
            self._prune_market_cache()
            self._refresh_rule_rows()
        else:
            self._refresh_rule_progress()
            self._refresh_rule_hint()
        if self._view_visible("logs") and hasattr(self, "log") and hasattr(self, "_log_scope"):
            self._sync_log_scope()
        self._refresh_metrics()
        if self._view_visible("market"):
            self._refresh_market()
        else:
            self._market_dirty = True
        inventory_panel = getattr(self, "inventory_panel", None)
        if inventory_panel is not None and self._view_visible("inventory"):
            self._refresh_inventory()

    def _accept_inventory(self, inventory, *, observation=None, identity="", stale=False, error=""):
        previous_observation = getattr(self, "_inventory_observation", None)
        if type(observation) is int:
            if previous_observation is not None and observation <= previous_observation:
                return False
            self._inventory_observation = observation
        elif previous_observation is not None:
            return False
        previous = getattr(self, "_inventory_snapshot", None)
        if isinstance(inventory, dict) and isinstance(inventory.get("items"), list):
            self._inventory_snapshot = dict(inventory)
            self._inventory_snapshot.pop("readError", None)
            self._inventory_snapshot.pop("staleIdentity", None)
            if stale or error:
                self._inventory_snapshot["readError"] = True
                self._inventory_snapshot["staleIdentity"] = bool(stale and not identity)
        elif identity and isinstance(previous, dict) and identity != previous.get("identity"):
            self._inventory_snapshot = {**empty_inventory(identity), "readError": True}
        elif isinstance(previous, dict) and (stale or error):
            self._inventory_snapshot = {**previous, "readError": True,
                "staleIdentity": previous.get("staleIdentity", False) or bool(stale and not identity)}
        return True

    def _inventory_notice(self, data):
        if not isinstance(data, dict):
            return
        if self._accept_inventory(data.get("inventory"), observation=data.get("observation"),
                identity=data.get("inventoryIdentity", ""), stale=data.get("stale", False),
                error=data.get("error", "") or ("deferred" if data.get("deferred") else "")):
            self._overlay_actual_inventory()
            if getattr(self, "_snapshot_draw_pending", False):
                return
            if self._view_visible("inventory"):
                self._refresh_inventory()
            if self._view_visible("market"):
                self._refresh_market()

    def _overlay_actual_inventory(self):
        inventory = getattr(self, "_inventory_snapshot", None)
        if not isinstance(inventory, dict) or inventory.get("readError") or inventory.get("staleIdentity"):
            return
        scope = getattr(self, "_market_scope", None)
        if scope and (scope[0] != inventory.get("identity") or
                inventory.get("marketKey") and scope[1] != inventory["marketKey"]):
            return
        rows = {row["itemId"]: row for row in inventory.get("items", ())}
        bag_known = BAG.is_known(inventory)
        auction_current = AUCTION.is_known(inventory) and not AUCTION.is_cached(inventory)
        for item_id, item in getattr(self, "_market_cache", {}).items():
            row = rows.get(item_id, {})
            if bag_known:
                item["bag"] = row.get(BAG.key, 0)
            if auction_current:
                item["owned"] = row.get(AUCTION.key, 0)

    def _refresh_inventory(self):
        context = self._latest_snapshot.get("auctionMarket") or {}
        inventory = getattr(self, "_inventory_snapshot", None)
        identity = inventory.get("identity", "") if isinstance(inventory, dict) else ""
        market_key = inventory.get("marketKey") if isinstance(inventory, dict) else None
        scope = getattr(self, "_market_scope", None)
        if scope is not None and scope[0] == identity and not (isinstance(inventory, dict) and inventory.get("staleIdentity")):
            market_key = market_key or context.get("marketKey")
        self.inventory_panel.update_snapshot(inventory, market_key)

    def _refresh_market(self):
        data = self._latest_snapshot
        rows = []
        rules = {rule.itemId: rule for rule in getattr(self, "rules", ())}
        items = list(data.get("items", ()))
        seen = {item["id"] for item in items}
        allowed = set(rules) if rules else set(self._market_cache)
        items.extend(item for item_id, item in self._market_cache.items() if item_id not in seen and item_id in allowed)
        if rules and data.get("stateComplete") is False:
            by_id = {item["id"]: item for item in items}
            items = [by_id[item_id] for item_id in rules if item_id in by_id]
        for item in items:
            updating = item.get("complete") is False and item.get("priceStatus") not in {"disabled", "unsupported"}
            retained = getattr(self, "_market_cache", {}).get(item["id"])
            if item.get("complete") is not True and retained is not None:
                item = {**item, **retained, **{key: item[key] for key in ("bag", "owned") if key in item}}
            if retained is not None:
                item = {**item, **{key: retained[key] for key in ("bag", "owned") if key in retained}}
            price = item["price"]
            alert = inventory_alert(rules.get(item["id"]), item)
            values = (item["id"], item["name"], "警报" if alert else "—", self.core.copper_text(price) if price else self._price_status(item),
                seller_count_text(item), position_text(item), item["available"],
                ahead_quantity_text(item), item["owned"], item["bag"], "更新中" if updating else strategy_state_text(item))
            sort_values = (item["id"], item["name"], int(alert), price, item.get("priceSellers", 0),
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
        restoring = getattr(driver, "guardian_busy", False) is True and not stopped
        pending = getattr(self, "_operation_request", None)
        if getattr(driver, "draining", False) is True:
            scan = "正在确认收尾 · " + str(getattr(driver, "drain_stage", "") or "等待游戏确认")
        elif getattr(driver, "stop_settled_unconfirmed", False) is True:
            scan = "收尾异常已归档 · 游戏侧停止未确认"
        elif pending and pending[1] == "RESUME" and getattr(driver, "paused", False):
            scan = "正在继续本轮 · 等待游戏确认"
        elif getattr(driver, "paused", False):
            scan = ("暂停中 · 点击继续原轮" if getattr(driver, "pause_confirmed", False)
                    else "暂停待确认 · 暂不能继续")
        elif stopped:
            scan = "桌面已结束 · 最近快照"
        elif restoring:
            scan = "保留本轮额度" if active else "测试恢复中"
        elif active and getattr(self, "_pickup", None):
            scan = "自动取件"
        elif active and getattr(driver, "recovering", False):
            scan = "等待恢复 · 保留本轮额度"
        elif active and getattr(driver, "waiting_ah", False):
            scan = "等待拍卖行 · 重新打开后自动继续"
        elif data.get("phase") == "waiting_api" and (active or pending and pending[1] == "SCAN"):
            scan = "等待接口就绪 · 就绪后继续当前物品，保留已有行情"
        elif pending and pending[1] == "SCAN" and data.get("phase") == "throttled":
            remaining = (data.get("execution") or {}).get("throttleRemaining", 0)
            scan = f"限流休息中 · 剩余 {remaining} 秒，之后继续查价"
        elif pending and pending[1] == "SCAN":
            scan = "正在查价，完成后按原状态继续"
        elif pending and pending[1] == "START":
            scan = "正在开始运行 · 等待游戏确认"
        elif active and data.get("running") is False:
            scan = "等待恢复 · 保留本轮额度"
        else:
            scan = "逐物品处理" if active else "桌面已结束 · 最近快照"
        reserve = (f"   未确认保留：{self.core.copper_text(data.get('reservedSpent', 0))} / {data.get('reservedBuyCount', 0)} 个"
                   if data.get("reservedSpent") or data.get("reservedBuyCount") else "")
        auction = "保留本轮" if active and getattr(self, "_pickup", None) else ("已打开" if data["ah"] else "已关闭")
        if restoring:
            auction = "等待恢复"
        _set_label(self.metrics, f"拍卖行：{auction}   本轮已花：{self.core.copper_text(data.get('runSpent', 0))}"
                   f"   本轮已买：{data.get('runBuyCount', 0)}{reserve}   {scan}")

    def pump(self):
        if self._closed:
            return
        try:
            self._process_updates()
        finally:
            if not self._closed:
                self.root.after(100, self.pump)

    def _process_updates(self):
        # Keep results queued until delivery. New results wait for their notices
        # on the next tick, just as they did when we drained a batch up front.
        result_count = min(200, self.driver.request_results.qsize())
        snapshot_received = False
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
                self._snapshot(data, render=False)
                snapshot_received = True
                self._snapshot_draw_pending = True
            elif kind == "inventory":
                self._inventory_notice(data)
            elif kind == "inventory_refreshed":
                self._refresh_inventory()
                self.inventory_panel.finish_refresh(data)
            elif kind == "pause_state":
                self._pause_state(data)
            elif kind == "auto_pickup":
                self._set_pickup_status(data)
            elif kind == "auto_mail_money":
                if isinstance(data, dict) and data.get("generation", self.driver.generation) == self.driver.generation:
                    message = data.get("message")
                    if message:
                        self.status.set(message)
            elif kind == "event":
                self._operation_log_error(data)
            elif kind == "mailbox" and getattr(self, "mailbox_page", None) is not None:
                self.mailbox_page.on_notice(data)
            elif kind == "vials" and getattr(self, "_vial_dialog", None) is not None:
                self._vial_dialog.on_notice(data)
        if getattr(self, "_snapshot_draw_pending", False):
            self._snapshot_draw_pending = False
            try:
                self._refresh_snapshot_view()
            except (tk.TclError, RuntimeError) as exc:
                self._snapshot_draw_pending = snapshot_received
                self._record_log_error(("draw", type(exc).__name__), "界面刷新中断，已保留最近数据")
        for _ in range(result_count):
            try:
                result = self.driver.request_results.get_nowait()
            except queue.Empty:
                break
            try:
                self._request_log_error(result)
            finally:
                # A log widget failure must not strand a dequeued request.
                mailbox_page = getattr(self, "mailbox_page", None)
                if mailbox_page is None or not mailbox_page.handle_result(result):
                    self._request_result(result)
        failed = getattr(self.driver, "failed", None)
        if failed is not None and failed.is_set() is True:
            message = getattr(self.driver, "failure_message", "")
            if message and "F12" not in message:
                self._record_log_error(("driver", getattr(self.driver, "generation", None), message), message)
        self._update_controls()
        stop = getattr(self.driver, "stop", None)
        state_signature = (self.driver.active, self._latest_snapshot.get("running", False),
                           self._config_request, self.driver.config, self._operation_request, stop is not None and stop.is_set(),
                           getattr(self.driver, "waiting_ah", False), getattr(self.driver, "draining", False),
                           getattr(self.driver, "recovering", False), getattr(self.driver, "paused", False),
                           getattr(self.driver, "pause_confirmed", False), getattr(self, "_pickup", None),
                           getattr(self.driver, "guardian_busy", False))
        if state_signature != self._rule_state_signature:
            self.refresh_rules()
            self._refresh_metrics()
            self._rule_state_signature = state_signature
        self._poll_reads()
        self._poll_trade_logs()
        if self.auction_market_page is not None:
            self.auction_market_page.refresh_status()
        if getattr(self, "mailbox_page", None) is not None:
            self.mailbox_page.refresh_status()
        vial_dialog = getattr(self, "_vial_dialog", None)
        if vial_dialog is not None:
            vial_dialog.refresh_status()
        if getattr(self, "_upgrade_pending", False):
            self.close()
            return
        if (getattr(self, "_vial_close_pending", False)
                and getattr(self.driver, "vial_busy", False) is not True
                and (getattr(self, "_vial_dialog", None) is None or not self._vial_dialog.busy)
                and getattr(self.driver, "draining", False) is not True):
            self.close()
            if self._closed:
                return
        if (getattr(self, "_reentry_close_pending", False)
                and getattr(self.driver, "reentry_busy", False) is not True
                and getattr(self.driver, "draining", False) is not True):
            self.close()
            if self._closed:
                return

    def request_upgrade_close(self):
        """Called on the Tk thread for each new installer request."""
        if self._upgrade_pending:
            return
        installer = getattr(self, "_installer_dialog", None)
        if (self._closed or self._choosing_transfer or self._pending_transfer
                or self._vial_close_pending or getattr(self, "_reentry_close_pending", False)
                or installer is not None and installer.busy):
            self.upgrade_refused = True
            return
        self.upgrade_refused = self._upgrade_stopping = False
        self._upgrade_pending = True
        self._upgrade_stop_deadline = time.monotonic() + UPGRADE_STOP_TIMEOUT
        self.close()

    def _refuse_upgrade(self, message):
        self._upgrade_pending = False
        self.upgrade_refused = True
        self.status.set(message)

    def _upgrade_stop_ready(self):
        driver = self.driver
        if time.monotonic() >= self._upgrade_stop_deadline:
            self._refuse_upgrade("任务收尾超时，已拒绝升级。请等待任务安全结束后重试。")
            return False
        if driver.stop_failed or not driver.thread.is_alive():
            self._refuse_upgrade("未确认任务已安全结束，已拒绝升级。请检查任务和交易记录。")
            return False
        if driver.draining:
            return False
        busy = (driver.active or driver.paused or driver.reentry_busy or driver.mailbox_busy
                or driver.vial_busy or self._pending_operation() or driver.jobs.unfinished_tasks
                or driver.ledger.state["pending"] is not None)
        # A pause cancels scans. Wait for the stop receipt rather than a stale market status.
        if not self._upgrade_stopping and (busy or driver.market_requested):
            self._upgrade_stopping = True
            try:
                if driver.mailbox_busy:
                    driver.cancel_mailbox()
                driver.pause()
                self._operation_request = None
            except Exception:
                self._refuse_upgrade("停止任务失败，已拒绝升级。请检查任务状态。")
            return False
        vial_dialog = getattr(self, "_vial_dialog", None)
        return not busy and not driver.editing_locked and not (vial_dialog and vial_dialog.busy)

    def close(self):
        if getattr(self, "_closed", False):
            return
        if getattr(self, "_upgrade_pending", False) and not self._upgrade_stop_ready():
            return
        if getattr(self.driver, "reentry_busy", False) is True:
            if not getattr(self, "_reentry_close_pending", False):
                self._reentry_close_pending = True
                self.driver.pause()
            self.status.set("正在停止返回拍卖行测试，收尾后自动退出。")
            self.root.after(200, self.close)
            return
        vial_dialog = getattr(self, "_vial_dialog", None)
        if getattr(self.driver, "vial_busy", False) is True or vial_dialog is not None and vial_dialog.busy:
            if not getattr(self, "_vial_close_pending", False):
                self._vial_close_pending = True
                if vial_dialog is not None:
                    vial_dialog.close()
                else:
                    self.driver.cancel_vials()
            self.status.set("正在停止后续商店购买，确认已发出的操作后自动退出。")
            self._update_controls()
            return
        if getattr(self.driver, "draining", False) is True:
            self.status.set("正在确认已提交操作，收尾完成后可退出。")
            return
        anomaly_dialog = getattr(self, "_anomaly_dialog", None)
        if anomaly_dialog is not None:
            anomaly_dialog.close()
        dialog = getattr(self, "_installer_dialog", None)
        if dialog is not None:
            if dialog.busy:
                self.status.set("插件正在安装或查找，请等待完成后退出。")
                return
            dialog.close()
        self._closed = True
        if vial_dialog is not None:
            vial_dialog.close()
        if getattr(self, "mailbox_page", None) is not None:
            self.mailbox_page.close()
        inventory_panel = getattr(self, "inventory_panel", None)
        if inventory_panel is not None:
            inventory_panel.close()
        if self.auction_market_page is not None:
            self.auction_market_page.close()
        self._read_pending.clear()
        self._deferred_reads.clear()
        if getattr(self, "_pending_transfer", None) or getattr(self, "_upgrade_pending", False):
            self.root.withdraw()
        try:
            self.driver.close()
        except Exception:
            if getattr(self, "_pending_transfer", None):
                self.transfer_refused = True
            elif getattr(self, "_upgrade_pending", False):
                self.upgrade_refused = True
            else:
                raise
        self.status.set("正在停止后台操作并释放监听器…")
        self.root.after(100, self._finish_close)

    def _finish_close(self):
        reader = getattr(self, "_read_thread", None)
        market_reader = self.auction_market_page is not None and self.auction_market_page.reader_alive
        mailbox_reader = getattr(getattr(self, "mailbox_page", None), "reader_alive", False) is True
        inventory_reader = getattr(getattr(self, "inventory_panel", None), "reader_alive", False) is True
        background_alive = getattr(self.driver, "background_alive", False) is True
        if self.driver.thread.is_alive() or reader is not None and reader.is_alive() or market_reader or mailbox_reader or inventory_reader or background_alive:
            self.root.after(100, self._finish_close)
            return
        if getattr(self, "_pending_transfer", None):
            if not self.transfer_refused and self.driver.close_succeeded is True:
                self.transfer_request = self._pending_transfer
            else:
                self.transfer_refused = True
        elif getattr(self, "_upgrade_pending", False):
            self.upgrade_ready = not self.upgrade_refused and self.driver.close_succeeded is True
            self.upgrade_refused = not self.upgrade_ready
        self.root.destroy()
