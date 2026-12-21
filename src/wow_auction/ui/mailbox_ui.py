"""Manual mailbox controls; visibility and refresh never query the game."""
from __future__ import annotations

from pathlib import Path
import queue
import time
from datetime import datetime
import tkinter as tk
from tkinter import ttk
from tkinter import font as tkfont

from wow_auction.mailbox_service import MailboxError, load_rules, save_rules
from wow_auction.storage.mailbox_state import (
    MailboxStateError, MailboxStateStore, RETENTION_SECONDS, validate_state,
)
from wow_auction.storage.mailbox_profit import MailProfitStore
from wow_auction.ui import read_time
from wow_auction.ui.background import BackgroundReader
from wow_auction.ui.status_style import ERROR, PAUSED, RUNNING, WAITING


RENDER_BATCH = 128
MARKET_ACTIVE_STATES = {"queued", "scanning", "transferring", "releasing", "saving"}


def money_text(value):
    sign = "−" if value < 0 else ""
    gold, rest = divmod(abs(value), 10000)
    silver, copper = divmod(rest, 100)
    return f"{sign}{gold:,}金{silver}银{copper}铜"


class MailboxPage(ttk.Frame):
    def __init__(self, parent, driver, directory, *, on_save_config=None):
        super().__init__(parent)
        self.driver = driver
        self._on_save_config = on_save_config
        self.rules_path = Path(directory) / "mailbox.json"
        self.rules = []
        self._rules_error = ""
        self._pending = None
        self._stopping = False
        self._closed = False
        self._visible = False
        self._items = {}
        self._rule_names = {}
        self._editor_source = None
        self._last_snapshot = {}
        self._statistics = None
        self._captured_at = None
        self._taken = {}
        self._run_received_seen = {}
        self._money_taken = 0
        self._run_money_seen = 0
        self._new_take_run = False
        self._initial_capture_allowed = True
        self._statistics_expired = False
        self._clock = lambda: time.time()
        self._state_store = MailboxStateStore(Path(directory) / "mailbox-state.json", clock=lambda: self._clock())
        self._cache_error = ""
        self._profit_store = MailProfitStore(Path(directory) / "mailbox-profit.sqlite3")
        self._profit_display = None
        self._profit_reader = None
        self._profit_busy = False
        self._profit_dirty = True
        self._profit_deferred = None
        self._control_signature = None
        self.columnconfigure(0, weight=1)
        self.rowconfigure(5, weight=1)

        header = ttk.Frame(self)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="邮箱助手", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        actions = ttk.Frame(header)
        actions.grid(row=0, column=1, sticky="e")
        self.scan_button = ttk.Button(actions, text="统计邮箱", command=self._scan)
        self.scan_button.pack(side="left", padx=4)
        self.run_button = ttk.Button(actions, text="运行取件", style="Run.TButton", command=self._run)
        self.run_button.pack(side="left", padx=4)
        self.money_button = ttk.Button(actions, text="仅收售出金币", command=self._run_money)
        self.money_button.pack(side="left", padx=4)
        self.stop_button = ttk.Button(actions, text="停止", command=self._stop)
        self.stop_button.pack(side="left", padx=4)

        self.instructions = ttk.Label(self, style="Muted.TLabel", justify="left", text=(
            "仅取左侧已启用的物品，按整附件组合取不超过目标的最大数量。"
            "金币单独点击「仅收售出金币」领取；其他金币和付费邮件保留。"))
        self.instructions.grid(row=1, column=0, sticky="ew", pady=(0, 6))

        auto_money = ttk.LabelFrame(self, text="定时收取售出金币", padding=(8, 6))
        auto_money.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        self.auto_money_enabled = tk.BooleanVar(value=self._auto_money_config()[0])
        self.auto_money_interval = tk.StringVar(value=str(self._auto_money_config()[1]))
        self.auto_money_check = ttk.Checkbutton(auto_money, text="启用", variable=self.auto_money_enabled)
        self.auto_money_check.grid(row=0, column=0, sticky="w")
        ttk.Label(auto_money, text="每").grid(row=0, column=1, sticky="w", padx=(10, 3))
        self.auto_money_interval_entry = ttk.Entry(auto_money, textvariable=self.auto_money_interval, width=8)
        self.auto_money_interval_entry.grid(row=0, column=2, sticky="w")
        ttk.Label(auto_money, text="分钟收一次").grid(row=0, column=3, sticky="w", padx=(3, 10))
        self.auto_money_save_button = ttk.Button(auto_money, text="保存设置", command=self._save_auto_money)
        self.auto_money_save_button.grid(row=0, column=4, sticky="w")
        ttk.Label(auto_money, text="到点后会等待当前采集、挂单或购买安全完成，只收金币并继续原任务。",
                  style="Muted.TLabel").grid(row=1, column=0, columnspan=5, sticky="w", pady=(5, 0))
        self.bind("<Configure>", self._fit_layout)

        editor = ttk.LabelFrame(self, text="取件规则", padding=10)
        editor.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        self.item_id = tk.StringVar()
        self.quantity = tk.StringVar()
        self.enabled = tk.BooleanVar(value=True)
        ttk.Label(editor, text="物品 ID").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.id_entry = ttk.Entry(editor, textvariable=self.item_id, width=12)
        self.id_entry.grid(row=0, column=1, sticky="w", padx=(0, 12))
        ttk.Label(editor, text="接收数量").grid(row=0, column=2, sticky="w", padx=(0, 6))
        self.quantity_entry = ttk.Entry(editor, textvariable=self.quantity, width=12)
        self.quantity_entry.grid(row=0, column=3, sticky="w", padx=(0, 12))
        self.enabled_button = ttk.Checkbutton(editor, text="启用取件", variable=self.enabled)
        self.enabled_button.grid(row=0, column=4, sticky="w")
        buttons = ttk.Frame(editor)
        buttons.grid(row=1, column=0, columnspan=5, sticky="ew", pady=(10, 0))
        self.save_button = ttk.Button(buttons, text="添加 / 更新", command=self._save_rule)
        self.save_button.pack(side="left", padx=(0, 6))
        self.delete_button = ttk.Button(buttons, text="删除规则", command=self._delete_rule)
        self.delete_button.pack(side="left")
        ttk.Label(buttons, text="左侧勾选取件，右侧选择物品填写 ID", style="Muted.TLabel").pack(side="left", padx=12)
        self.id_entry.bind("<Return>", lambda event: self._save_rule())
        self.quantity_entry.bind("<Return>", lambda event: self._save_rule())

        self.availability = tk.StringVar()
        self.availability_label = ttk.Label(self, textvariable=self.availability, style="Muted.TLabel")
        self.availability_label.grid(row=4, column=0, sticky="ew", pady=(0, 6))
        tables = ttk.Frame(self)
        tables.grid(row=5, column=0, sticky="nsew")
        tables.columnconfigure((0, 1), weight=1, uniform="mailbox-halves")
        tables.rowconfigure(0, weight=1)
        self.rule_panel = ttk.LabelFrame(tables, text="取件清单", padding=(6, 4))
        self.rule_panel.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        self.mail_panel = ttk.Frame(tables, padding=(6, 4))
        self.mail_panel.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
        self.mail_panel.columnconfigure(0, weight=1)
        self.mail_panel.rowconfigure(0, weight=1)
        self.right_tabs = ttk.Notebook(self.mail_panel)
        self.right_tabs.grid(row=0, column=0, sticky="nsew")
        self.mail_content = ttk.Frame(self.right_tabs)
        self.profit_content = ttk.Frame(self.right_tabs)
        self.right_tabs.add(self.mail_content, text="邮件内容")
        self.right_tabs.add(self.profit_content, text="净利润")
        self.rule_table = self._build_table(self.rule_panel, (
            ("enabled", "启用", 34, 30), ("itemId", "物品 ID", 68, 56),
            ("name", "游戏名称", 120, 76), ("requested", "目标数量", 68, 44),
            ("planned", "本次可取", 76, 48), ("received", "本次已取", 76, 48)))
        self.mail_table = self._build_table(self.mail_content, (
            ("itemId", "物品 ID", 68, 56), ("name", "游戏名称", 130, 80),
            ("quantity", "统计数量", 70, 48), ("available", "可取数量", 70, 48),
            ("cod", "付费数量", 70, 48), ("taken", "统计后已取", 84, 60)))
        self._build_profit()
        self.rule_table.bind("<<TreeviewSelect>>", self._select_rule)
        self.rule_table.bind("<Button-1>", self._click_rule)
        self.mail_table.bind("<<TreeviewSelect>>", self._select_mail)
        self.summary = tk.StringVar(value="尚未统计邮箱。统计保留 72 小时；邮件数量在下次统计成功后更新。")
        self.summary_label = ttk.Label(self, textvariable=self.summary, style="Muted.TLabel")
        self.summary_label.grid(row=6, column=0, sticky="ew", pady=(8, 4))
        self.status = tk.StringVar(value="请先打开游戏邮箱，再点击统计邮箱。")
        self.status_label = ttk.Label(self, textvariable=self.status, wraplength=900, justify="left", foreground=WAITING)
        self.status_label.grid(row=7, column=0, sticky="ew")
        try:
            self.rules = [dict(rule) for rule in load_rules(self.rules_path)]
        except (MailboxError, OSError, ValueError) as exc:
            self._rules_error = str(exc)
            self._set_status("取件规则读取失败：" + self._rules_error + "；原文件已保留，未覆盖。", ERROR)
        try:
            had_state = self._state_store.path.exists()
            state = self._state_store.load()
            if state is not None:
                self._initial_capture_allowed = False
                self._statistics = state["statistics"]
                self._captured_at = state["capturedAt"]
                self._taken = {row["itemId"]: row for row in state["taken"]}
                self._money_taken = state.get("moneyTaken", 0)
                self._run_money_seen = state.get("moneyReceived", 0)
                self._items = {row["itemId"]: row for row in state["progress"]}
                self._last_snapshot = {"receivedCount": sum(row["received"] for row in state["progress"])}
                self._update_summary()
                if not self._rules_error:
                    self._set_status("已恢复最近一次邮箱统计；点击统计邮箱获取新数据，领取详情实时更新。")
            elif had_state:
                self._initial_capture_allowed = False
                self._statistics_expired = True
                self._update_summary()
        except (MailboxStateError, OSError, ValueError):
            self._cache_error = "统计缓存无法读取，原文件已保留；仍可手动统计和取件。"
            if not self._rules_error:
                self._set_status(self._cache_error, ERROR)
        self._render_items()
        self._refresh_profit()
        self.refresh_status()

    def _set_status(self, message, colour=WAITING):
        self.status.set(message)
        self.status_label.configure(foreground=colour)

    def _auto_money_config(self):
        config = getattr(self.driver, "desired_config", None) or getattr(self.driver, "config", None)
        return (bool(getattr(config, "auto_mail_money", False)),
                int(getattr(config, "mail_money_interval_minutes", 60)))

    def _save_auto_money(self):
        if self._closed:
            return
        try:
            interval = self._positive_integer(self.auto_money_interval.get(), "自动收金币间隔")
            if interval > 1440:
                raise MailboxError("自动收金币间隔不能超过1440分钟。")
            settings = {"auto_mail_money": bool(self.auto_money_enabled.get()),
                        "mail_money_interval_minutes": interval}
            if not callable(self._on_save_config):
                raise MailboxError("当前界面未连接配置保存入口，未修改设置。")
            if self._on_save_config(settings):
                self._set_status(("定时收金币已启用，每 %d 分钟检查一次。" % interval)
                                 if settings["auto_mail_money"] else "定时收金币已停用。")
        except (MailboxError, ValueError, OSError) as exc:
            self._set_status("定时收金币设置未保存：" + str(exc), ERROR)
            enabled, old_interval = self._auto_money_config()
            self.auto_money_enabled.set(enabled)
            self.auto_money_interval.set(str(old_interval))

    def _build_profit(self):
        panel = self.profit_content
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(2, weight=1)
        self.profit_summary = tk.StringVar(value="正在读取收件账本…")
        ttk.Label(panel, textvariable=self.profit_summary, justify="left", padding=(6, 8)).grid(row=0, column=0, sticky="ew")
        self.profit_notice = tk.StringVar(value="售出邮件实收 − 拍卖采购 − 商店采购 − 实际上架押金。")
        ttk.Label(panel, textvariable=self.profit_notice, style="Muted.TLabel", wraplength=430,
                  padding=(6, 2)).grid(row=1, column=0, sticky="ew")
        table_panel = ttk.Frame(panel)
        table_panel.grid(row=2, column=0, sticky="nsew")
        self.profit_table = self._build_table(table_panel, (
            ("at", "发生时间", 126, 110), ("name", "现金类型 / 物品", 150, 100),
            ("income", "实际收入", 116, 96), ("cost", "实际支出", 116, 96),
            ("quantity", "数量", 48, 40), ("state", "凭证状态", 90, 70)))

    def _refresh_profit(self):
        if self._closed:
            return
        self._profit_dirty = True
        self._start_profit_read()

    def _start_profit_read(self):
        if self._closed or not self._visible or self._profit_busy or not self._profit_dirty:
            return
        if self._profit_reader is None:
            self._profit_reader = BackgroundReader("mailbox-profit-reader")
        self._profit_dirty, self._profit_busy = False, True
        self._profit_reader.submit("profit", 0, self._profit_store.summary)

    def _poll_profit(self):
        if self._closed:
            return
        if self._profit_reader is not None:
            try:
                _, _, data, error = self._profit_reader.results.get_nowait()
            except queue.Empty:
                pass
            else:
                self._profit_busy = False
                self._profit_deferred = data, error
        if self._visible and self._profit_deferred is not None:
            data, error = self._profit_deferred
            self._profit_deferred = None
            if error:
                self.profit_notice.set("收件账本暂不可读；保留上次显示，未用零代替未知数据。")
            else:
                self._apply_profit(data)
        self._start_profit_read()

    def _apply_profit(self, data):
        self._profit_display = data
        profit = "待核验" if data["profitCopper"] is None else money_text(data["profitCopper"])
        self.profit_summary.set(f"售出邮件实际收入  {money_text(data['incomeCopper'])}\n"
            f"拍卖实际采购  {money_text(data.get('auctionPurchaseCopper', data['costCopper']))}\n"
            f"商店实际采购  {money_text(data.get('merchantPurchaseCopper', 0))}\n"
            f"实际上架押金  {money_text(data['depositCopper'])}\n净利润  {profit}")
        notice = ("仅累计助手已保存的实际收支及人工确认；历史或未观察到的操作不补算。\n"
                  "不重复扣领物成本，不估手续费、押金退回或库存价值。流水永久保留，显示最近200条。")
        if data["unresolvedCount"] or data["unknownDepositCount"] or data.get("quarantineCount", 0):
            notice += (f"\n{data['unresolvedCount']}笔收入、{data['unknownDepositCount']}笔押金待核，"
                       f"{data.get('quarantineCount', 0)}笔凭证异常；已知收支差额 {money_text(data['knownDifferenceCopper'])}。")
        self.profit_notice.set(notice)
        rows = []
        for row in data["rows"]:
            status = row["status"]
            is_deposit = row["kind"] == "deposit"
            confirmed = status == "confirmed"
            expense = row["copper"] if is_deposit else row["cost_copper"] if row["kind"] == "purchase" else None
            name = row["name"] + (f"（{row['item_id']}）" if row["item_id"] else "")
            rows.append((row["token"], (read_time(row["at"], "时间未知"),
                name, (money_text(row["copper"]) if confirmed else "待核验") if row["kind"] == "money" else "—",
                (money_text(expense) if confirmed else "待核验") if expense is not None else "—",
                row["quantity"] or "—", "人工确认" if row.get("evidence_source") == "manual" else "已确认" if confirmed else "待核验")))
        self._set_rows(self.profit_table, rows)
        self._fit_columns(self.profit_table, self.profit_table._mailbox_specs, self.profit_table.winfo_width())

    def _fit_layout(self, event):
        for label in (self.instructions, self.availability_label, self.summary_label, self.status_label):
            label.configure(wraplength=max(260, event.width - 8))

    def _build_table(self, parent, specs):
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        table = ttk.Treeview(parent, columns=tuple(row[0] for row in specs),
                             show="headings", selectmode="browse", height=12)
        table._mailbox_specs = specs
        for key, title, width, minimum in specs:
            table.heading(key, text=title)
            table.column(key, width=width, minwidth=minimum, stretch=False,
                         anchor="w" if key == "name" else "center")
        table.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(parent, orient="vertical", command=table.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(parent, orient="horizontal", command=table.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        table.bind("<Configure>", lambda event: self._fit_columns(table, specs, event.width))
        return table

    @staticmethod
    def _fit_columns(table, specs, width):
        compact = width < 440
        widths = {key: minimum if compact else preferred for key, _, preferred, minimum in specs}
        font = tkfont.nametofont("TkDefaultFont")
        # Size the complete target even while its Treeview inserts are batched.
        rows = getattr(table, "_mailbox_target", ())
        measured = {}
        for index, (key, *_) in enumerate(specs):
            if key not in {"quantity", "available", "taken", "unit", "cost", "deposit", "income"}:
                continue
            for text in {str(values[index]) for _, values in rows}:
                if text not in measured:
                    measured[text] = font.measure(text) + 12
                widths[key] = max(widths[key], measured[text])
        name_minimum = next(minimum for key, _, _, minimum in specs if key == "name")
        widths["name"] = max(name_minimum, width - 4 - sum(value for key, value in widths.items() if key != "name"))
        short = {"requested": "目标", "planned": "可取", "received": "已取",
                 "quantity": "统计数", "available": "可取数", "cod": "付费数", "taken": "统计后取"}
        for key, title, _, _ in specs:
            table.column(key, width=widths[key])
            table.heading(key, text=short.get(key, title) if compact else title)

    def set_visible(self, visible):
        if not self._closed:
            self._visible = bool(visible)
            if visible:
                self._refresh_profit()
            self.refresh_status()

    def _busy(self):
        return self._pending is not None or bool(getattr(self.driver, "mailbox_busy", False))

    def _blocked_reason(self):
        if self._busy():
            return "邮箱操作进行中，请等待完成或点击停止。"
        if bool(getattr(self.driver, "active", False)):
            return "拍卖助手正在运行，请先暂停或结束拍卖再使用邮箱。"
        if getattr(self.driver, "paused", False) and not getattr(self.driver, "pause_confirmed", False):
            return "请等待拍卖助手确认暂停后再使用邮箱。"
        if getattr(self.driver, "draining", False) or getattr(self.driver, "editing_locked", False):
            return "请等待当前操作完成后再使用邮箱。"
        market_status = getattr(self.driver, "market_status", None)
        if callable(market_status):
            try:
                state = market_status() or {}
            except Exception:
                return "行情状态暂不可读，请稍后重试。"
            if state.get("state") in MARKET_ACTIVE_STATES:
                return "行情采集中，请先停止行情采集再使用邮箱。"
        return ""

    def refresh_status(self):
        if self._closed:
            return
        self._poll_profit()
        self._expire_statistics()
        reason = self._blocked_reason()
        busy = self._busy()
        editing = not busy and not self._rules_error
        selected = self.rule_table.selection()
        selected_rule = self._editor_source == "rules" and bool(selected)
        signature = (reason, busy, editing, selected_rule, bool(self._rules_error),
                     any(rule["enabled"] for rule in self.rules), self._stopping,
                     self.auto_money_enabled.get(), self.auto_money_interval.get())
        if signature == self._control_signature:
            return
        self._control_signature = signature
        idle_note = ("规则文件需要修复后重启助手；仍可手动统计邮箱。" if self._rules_error
                     else "统计和取件均由按钮手动触发；F12 可紧急停止。" if any(rule["enabled"] for rule in self.rules)
                     else "请添加并启用需要接收的物品后运行；统计邮箱可单独使用。")
        self.availability.set(reason or idle_note)
        self.availability_label.configure(foreground=RUNNING if busy and not self._stopping else PAUSED if self._stopping else WAITING)
        self.scan_button.configure(state="disabled" if reason else "normal")
        self.run_button.configure(state="normal" if not reason and not self._rules_error
                                  and any(rule["enabled"] for rule in self.rules) else "disabled")
        self.money_button.configure(state="disabled" if reason else "normal")
        self.stop_button.configure(state="normal" if busy and not self._stopping else "disabled")
        auto_editing = not reason and not self._rules_error and not busy
        for widget in (self.auto_money_check, self.auto_money_interval_entry, self.auto_money_save_button):
            widget.configure(state="normal" if auto_editing else "disabled")
        for widget in (self.id_entry, self.quantity_entry, self.enabled_button, self.save_button):
            widget.configure(state="normal" if editing else "disabled")
        self.delete_button.configure(state="normal" if editing and selected_rule else "disabled")

    @staticmethod
    def _positive_integer(value, label):
        value = value.strip()
        if not value or not value.isascii() or not value.isdecimal() or len(value) > 20 or int(value) <= 0:
            raise MailboxError(label + "必须是正整数。")
        return int(value)

    def _commit_rules(self, rules):
        try:
            save_rules(self.rules_path, rules)
        except (MailboxError, OSError, ValueError) as exc:
            self._set_status("规则未保存：" + str(exc) + "；保留原规则。", ERROR)
            return False
        self.rules = [dict(rule) for rule in rules]
        self._render_items()
        self.refresh_status()
        return True

    def _save_rule(self):
        if self._closed or self._busy() or self._rules_error:
            return
        try:
            item_id = self._positive_integer(self.item_id.get(), "物品 ID")
            quantity = self._positive_integer(self.quantity.get(), "接收数量")
            rule = {"itemId": item_id, "quantity": quantity, "enabled": bool(self.enabled.get())}
            rules = [dict(existing) for existing in self.rules]
            index = next((index for index, existing in enumerate(rules) if existing["itemId"] == item_id), None)
            if index is None:
                rules.append(rule)
            else:
                rules[index] = rule
            if self._commit_rules(rules):
                self.rule_table.selection_set(str(item_id))
                self.rule_table.see(str(item_id))
                self._select_rule()
                self._set_status("取件规则已保存；点击运行后应用。")
        except (MailboxError, ValueError) as exc:
            self._set_status(str(exc), ERROR)

    def _delete_rule(self):
        if self._closed or self._busy() or self._rules_error:
            return
        selected = self.rule_table.selection()
        if not selected or self._editor_source != "rules":
            return
        rules = [dict(rule) for rule in self.rules if str(rule["itemId"]) != selected[0]]
        if len(rules) != len(self.rules) and self._commit_rules(rules):
            self._set_status("规则已删除；该物品不会取件。")

    def _click_rule(self, event):
        if self.rule_table.identify_region(event.x, event.y) != "cell" or self.rule_table.identify_column(event.x) != "#1":
            return
        iid = self.rule_table.identify_row(event.y)
        if not iid or self._closed or self._busy() or self._rules_error:
            return "break"
        self.rule_table.selection_set(iid)
        rules = [dict(rule) for rule in self.rules]
        rule = next((rule for rule in rules if str(rule["itemId"]) == iid), None)
        if rule is not None:
            rule["enabled"] = not rule["enabled"]
            if self._commit_rules(rules):
                self._select_rule()
                self._set_status("取件选择已保存。")
        return "break"

    def _select_rule(self, event=None):
        selected = self.rule_table.selection()
        if selected and self._busy():
            self._editor_source = None
            self.rule_table.selection_remove(*selected)
            self.mail_table.selection_remove(*self.mail_table.selection())
        if selected and not self._busy():
            rule = next((rule for rule in self.rules if str(rule["itemId"]) == selected[0]), None)
            if rule is not None:
                self._editor_source = "rules"
                self.mail_table.selection_remove(*self.mail_table.selection())
                self.item_id.set(selected[0])
                self.quantity.set(str(rule["quantity"]))
                self.enabled.set(rule["enabled"])
        self.refresh_status()

    def _select_mail(self, event=None):
        selected = self.mail_table.selection()
        if selected and selected[0] == "gold":
            self.mail_table.selection_remove(*selected)
            return
        if selected and self._busy():
            self._editor_source = None
            self.mail_table.selection_remove(*selected)
            self.rule_table.selection_remove(*self.rule_table.selection())
        if selected and not self._busy():
            self._editor_source = "mail"
            self.rule_table.selection_remove(*self.rule_table.selection())
            self.item_id.set(selected[0])
        self.refresh_status()

    @staticmethod
    def _set_rows(table, rows, priority=""):
        target = tuple(rows)
        completed = getattr(table, "_mailbox_rendered", None)
        if completed == target:
            return
        table._mailbox_target = target
        previous = getattr(table, "_mailbox_render_after", None)
        if previous is not None:
            table.after_cancel(previous)
            table._mailbox_render_after = None
        generation = getattr(table, "_mailbox_render_generation", 0) + 1
        table._mailbox_render_generation = generation
        table._mailbox_rendered = None
        children = table.get_children()
        ordered = tuple(iid for iid, _ in rows) == children
        removed = []
        if ordered:
            if completed is not None and len(completed) == len(target):
                rows = [row for old, row in zip(completed, target) if old != row]
        else:
            wanted = {iid for iid, _ in rows}
            removed = [iid for iid in children if iid not in wanted]
            if priority in wanted and not table.exists(priority):
                values = next(values for iid, values in rows if iid == priority)
                table.insert("", "end", iid=priority, values=values)

        def render(start=0):
            table._mailbox_render_after = None
            if not table.winfo_exists() or table._mailbox_render_generation != generation:
                return
            end = min(start + RENDER_BATCH, len(removed) + len(rows))
            for index in range(start, end):
                if index < len(removed):
                    table.delete(removed[index])
                    continue
                position = index - len(removed)
                iid, values = rows[position]
                if ordered:
                    table.item(iid, values=values)
                elif table.exists(iid):
                    table.item(iid, values=values)
                    table.move(iid, "", position)
                else:
                    table.insert("", position, iid=iid, values=values)
            if end < len(removed) + len(rows):
                table._mailbox_render_after = table.after_idle(render, end)
            else:
                # Only a completed render can serve as the next diff's baseline.
                table._mailbox_rendered = target

        render()

    def _render_items(self):
        rules = {rule["itemId"]: rule for rule in self.rules}
        statistics = {row["itemId"]: row for row in (self._statistics or {}).get("items", ())}
        self._rule_names = {item_id: name for item_id, name in self._rule_names.items() if item_id in rules}
        left, right = [], []
        for item_id, rule in sorted(rules.items()):
            item = self._items.get(item_id, {})
            name = statistics.get(item_id, {}).get("name") or item.get("name")
            quantity = item.get("quantity", 0)
            if name and (type(quantity) is int and quantity > 0 or item_id not in self._rule_names):
                self._rule_names[item_id] = name
            enabled = rule["enabled"]
            planned = (item.get("planned", "—") if enabled and item.get("requested") == rule["quantity"]
                       else "待运行" if enabled else "—")
            left.append((str(item_id), ("✔" if enabled else "☐", item_id, self._rule_names.get(item_id, "待统计"),
                                       rule["quantity"], planned, item.get("received", "—"))))
        for item_id in sorted(statistics.keys() | self._taken.keys()):
            item, taken = statistics.get(item_id, {}), self._taken.get(item_id, {})
            right.append((str(item_id), (item_id, item.get("name") or taken.get("name") or "待游戏提供",
                                        item.get("quantity", "—"), item.get("available", "—"),
                                        item.get("cod", "—"), taken.get("quantity", 0))))
        money = (self._statistics or {}).get("money")
        if money is not None:
            right.insert(0, ("gold", ("—", "金币", money_text(money["totalCopper"]),
                money_text(money["saleCopper"]), "—", money_text(self._money_taken))))
        self._set_rows(self.rule_table, left, self.item_id.get().strip())
        self._set_rows(self.mail_table, right)
        for table in (self.rule_table, self.mail_table):
            specs = getattr(table, "_mailbox_specs", None)
            if specs:
                self._fit_columns(table, specs, table.winfo_width())

    def _submit(self, operation):
        if self._closed:
            return
        reason = self._blocked_reason()
        if reason:
            self._set_status(reason, WAITING)
            self.refresh_status()
            return
        if operation == "MAILTAKE" and (self._rules_error or not any(rule["enabled"] for rule in self.rules)):
            self._set_status("请先保存并启用至少一条有效取件规则。", WAITING)
            return
        try:
            request = (self.driver.submit_mailbox(operation, [dict(rule) for rule in self.rules])
                       if operation == "MAILTAKE" else self.driver.submit_mailbox(operation))
        except Exception as exc:
            self._set_status("操作未执行：" + str(exc), ERROR)
            self.refresh_status()
            return
        self._pending = (request, operation)
        self.activity = {"MAILSCAN": "正在统计邮箱", "MAILTAKE": "正在取件", "MAILMONEY": "正在收取售出金币"}[operation]
        if operation in {"MAILTAKE", "MAILMONEY"}:
            self._run_received_seen = {}
            self._run_money_seen = 0
            self._new_take_run = True
        self._stopping = False
        self.status.set("正在统计邮箱…" if operation == "MAILSCAN" else
                        "正在仅收取拍卖售出金币…" if operation == "MAILMONEY" else "正在按已启用规则取件…")
        self.status_label.configure(foreground=RUNNING)
        self.refresh_status()

    def _scan(self):
        self._submit("MAILSCAN")

    def _run(self):
        self._submit("MAILTAKE")

    def _run_money(self):
        self._submit("MAILMONEY")

    def _stop(self):
        if self._closed or not self._busy() or self._stopping:
            return
        try:
            self.driver.cancel_mailbox()
        except Exception as exc:
            self._set_status("停止未完成：" + str(exc), ERROR)
            return
        self._stopping = True
        self.activity = "正在停止取件"
        self.status.set("正在停止后续取件，等待当前附件确认。")
        self.status_label.configure(foreground=PAUSED)
        self.refresh_status()

    def _project_snapshot(self, data):
        if (not isinstance(data, dict) or not isinstance(data.get("items"), list)
                or data.get("status") not in {"ready", "running", "done", "stopped", "error"}):
            return None
        fields = ("itemId", "name", "quantity", "available", "cod", "requested", "planned", "received")
        statistic_fields = fields[:5]
        try:
            rows = [{key: row.get(key) for key in fields} for row in data["items"]]
            money = data.get("money")
            version = 2 if money is not None else 1
            state = validate_state({"version": version, "capturedAt": self._clock(),
                "statistics": {"loaded": data.get("loaded"), "total": data.get("total"),
                    "complete": data.get("complete"), "items": [
                        {key: row[key] for key in statistic_fields}
                        for row in rows if type(row["quantity"]) is int and row["quantity"] > 0],
                    **({"money": money} if version == 2 else {})},
                "taken": [], "progress": rows, **({"moneyTaken": 0, "moneyReceived": 0} if version == 2 else {})}, now=self._clock())
            if (type(data.get("receivedCount")) is not int
                    or data["receivedCount"] != sum(row["received"] for row in state["progress"])):
                return None
            if money is not None and (type(data.get("receivedCopper")) is not int
                                      or not 0 <= data["receivedCopper"] <= 2**53 - 1):
                return None
            return state
        except (MailboxStateError, AttributeError, TypeError, ValueError):
            return None

    def _update_summary(self):
        if self._statistics is None:
            if self._statistics_expired:
                self.summary.set("上次统计已超过 72 小时，已过期；请点击统计邮箱。"
                                 f"本次已取 {sum(self._run_received_seen.values())} 个。")
            return
        data = self._statistics
        stamp = datetime.fromtimestamp(self._captured_at).strftime("%m-%d %H:%M")
        note = "" if data["complete"] else " · 邮箱尚未完整加载"
        self.summary.set(f"统计于 {stamp} · 已加载 {data['loaded']} / {data['total']} 封 · "
                         f"本次已取 {self._last_snapshot.get('receivedCount', 0)} 个 · "
                         f"统计后已取 {sum(row['quantity'] for row in self._taken.values())} 个 · 保留 72 小时" + note)
        if "money" in data:
            self.summary.set(self.summary.get() + f"\n本次收到金币 {money_text(self._run_money_seen)} · "
                             f"统计后收到金币 {money_text(self._money_taken)}")

    def _persist_statistics(self):
        if self._statistics is None:
            return
        rule_ids = {rule["itemId"] for rule in self.rules}
        has_money = "money" in self._statistics
        state = {"version": 2 if has_money else 1, "capturedAt": self._captured_at, "statistics": self._statistics,
                 "taken": list(self._taken.values()), "progress": [
                     row for item_id, row in self._items.items() if item_id in rule_ids or row.get("received", 0)],
                 **({"moneyTaken": self._money_taken, "moneyReceived": self._run_money_seen} if has_money else {})}
        try:
            if self._state_store.save(state):
                self._cache_error = ""
            else:
                self._expire_statistics()
        except (MailboxStateError, OSError, ValueError):
            self._cache_error = "统计缓存未能保存，旧文件保留；当前数据仍显示在界面上。"

    def _expire_statistics(self):
        if self._captured_at is None or self._clock() - self._captured_at < RETENTION_SECONDS:
            return
        try:
            self._state_store.expire()
        except (MailboxStateError, OSError, ValueError):
            self._cache_error = "过期统计缓存暂未清理，原文件保留。"
        self._statistics, self._captured_at = None, None
        self._initial_capture_allowed = False
        self._statistics_expired = True
        active_take = self._pending is not None and self._pending[1] in {"MAILTAKE", "MAILMONEY"}
        self._money_taken = self._run_money_seen if active_take else 0
        if active_take:
            self._taken = {item_id: {"itemId": item_id, "name": self._items[item_id]["name"], "quantity": quantity}
                           for item_id, quantity in self._run_received_seen.items() if quantity > 0 and item_id in self._items}
        else:
            self._taken.clear()
            self._items.clear()
            self._last_snapshot.clear()
            self._run_received_seen.clear()
            self._run_money_seen = 0
        self._render_items()
        self._update_summary()

    def _apply_snapshot(self, data, *, capture=False):
        prepared = self._project_snapshot(data)
        if prepared is None:
            return False
        if capture or self._statistics is None and self._initial_capture_allowed:
            self._statistics = prepared["statistics"]
            self._captured_at = prepared["capturedAt"]
            self._initial_capture_allowed = False
            self._statistics_expired = False
            self._taken = {}
            self._run_received_seen = {}
            self._money_taken = self._run_money_seen = 0
        rule_ids = {rule["itemId"] for rule in self.rules}
        items = {} if capture else {item_id: row for item_id, row in self._items.items() if item_id in rule_ids}
        if not capture and self._new_take_run:
            items = {item_id: {**row, "received": 0} for item_id, row in items.items()}
            if self._statistics is None:
                self._taken = {}
            self._new_take_run = False
        for item in prepared["progress"]:
            item_id = item["itemId"]
            previous = self._run_received_seen.get(item_id, 0)
            if not capture:
                item["received"] = max(previous, item["received"])
                difference = item["received"] - previous
                if difference:
                    taken = self._taken.setdefault(item_id, {"itemId": item_id, "name": item["name"], "quantity": 0})
                    if self._statistics is None:
                        taken["quantity"] = item["received"]
                    else:
                        taken["quantity"] += difference
                self._run_received_seen[item_id] = item["received"]
            items[item_id] = item
        self._items = items
        if not capture:
            received_money = max(self._run_money_seen, data.get("receivedCopper", 0))
            self._money_taken += received_money - self._run_money_seen
            self._run_money_seen = received_money
        self._last_snapshot = dict(data)
        if not capture:
            self._last_snapshot["receivedCount"] = sum(self._run_received_seen.values())
        self._render_items()
        self._update_summary()
        self._persist_statistics()
        self._refresh_profit()
        if data.get("message"):
            self.status.set(str(data["message"]))
        self.status_label.configure(foreground={"running": RUNNING, "error": ERROR, "stopped": PAUSED}.get(data["status"], WAITING))
        if self._cache_error:
            self.status.set(self.status.get() + "；" + self._cache_error)
        return True

    def handle_result(self, result):
        if self._closed or self._pending is None or not isinstance(result, dict):
            return False
        if (result.get("request"), result.get("operation")) != self._pending:
            return False
        data = result.get("snapshot")
        if not isinstance(data, dict) or data.get("request") != self._pending[0]:
            data = None
        applied, pending_message = False, ""
        if isinstance(data, dict):
            if self._pending[1] == "MAILSCAN":
                if result.get("ok") and data.get("status") == "ready":
                    if self._statistics is not None and self._statistics["complete"] and data.get("complete") is not True:
                        pending_message = "新统计尚未完整加载，继续显示上次完整统计；请稍后重新统计。"
                    else:
                        applied = self._apply_snapshot(data, capture=True)
                if result.get("ok") and not applied and not pending_message:
                    pending_message = "新统计数据尚不完整；保留上次统计，请稍后重试。"
            else:
                applied = self._apply_snapshot(data)
        if not result.get("ok"):
            error = str(result.get("error") or (data or {}).get("message") or "未收到完整取件确认")
            self.status.set("操作未完成：" + error + "；保留已确认的统计。")
            self.status_label.configure(foreground=ERROR)
        elif not applied:
            self.status.set(pending_message or "尚未收到完整新数据，保留上次显示；请稍后核对。")
            self.status_label.configure(foreground=WAITING)
        elif not data.get("message"):
            self.status.set("邮箱统计完成。" if self._pending[1] == "MAILSCAN" else "本次取件完成。")
        if self._cache_error and self._cache_error not in self.status.get():
            self.status.set(self.status.get() + "；" + self._cache_error)
        self._pending = None
        self._stopping = False
        self._refresh_profit()
        self.refresh_status()
        return True

    def on_notice(self, data):
        if (self._closed or self._pending is None or not isinstance(data, dict)
                or data.get("request") != self._pending[0]):
            return
        if self._pending[1] == "MAILSCAN":
            return
        if "taking" in data:
            if not self._stopping:
                self.activity = f"{data['taking']} · 取件中"
                self._set_status(self.activity, RUNNING)
            return
        if self._pending[1] == "MAILTAKE" and not self._stopping:
            self.activity = "正在核对邮件"
        self._apply_snapshot(data)
        self.refresh_status()

    def close(self):
        if self._closed:
            return
        if self._pending is not None:
            try:
                self.driver.cancel_mailbox()
            except Exception:
                pass
        self._closed = True
        for table in (self.rule_table, self.mail_table, self.profit_table):
            scheduled = getattr(table, "_mailbox_render_after", None)
            if scheduled is not None:
                table.after_cancel(scheduled)
                table._mailbox_render_after = None
        if self._profit_reader is not None:
            self._profit_reader.close()
        self._profit_deferred = None
        self._pending = None
        self.driver = None
        self._items.clear()
        self._rule_names.clear()
        self._last_snapshot.clear()

    @property
    def reader_alive(self):
        return self._profit_reader is not None and self._profit_reader.thread.is_alive()

    def destroy(self):
        self.close()
        super().destroy()
