"""Pending transaction review independent of the running trade queue."""
from __future__ import annotations

import sqlite3
import tkinter as tk
from tkinter import ttk, messagebox

from wow_auction.ui import read_time
from wow_auction.ui.status_style import ERROR, PAUSED, RUNNING, WAITING


class AnomalyDialog:
    def __init__(self, parent, driver, core, on_close=None, item_names=None):
        self.driver, self.core, self.on_close = driver, core, on_close
        self.item_names = item_names if item_names is not None else {}
        self.window = tk.Toplevel(parent)
        self.window.title("异常 · 待确认交易")
        self.window.geometry("1100x390")
        self.window.minsize(760, 300)
        self.window.transient(parent)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(1, weight=1)
        ttk.Label(self.window, text="核对金额后点击「待确认」：成功按原动作正式记账，失败不计账；自动运行继续。", padding=10).grid(row=0, column=0, sticky="w")
        columns = (("id", "物品 ID", 80), ("name", "游戏名称", 180), ("kind", "操作", 65),
                   ("qty", "数量", 65), ("amount", "货值 / 钱包扣款", 350), ("at", "时间", 155), ("status", "确认状态", 100))
        self.table = ttk.Treeview(self.window, columns=[key for key, _, _ in columns], show="headings", height=9)
        for key, label, width in columns:
            self.table.heading(key, text=label)
            self.table.column(key, width=width, minwidth=55, stretch=False)
        self.table.grid(row=1, column=0, sticky="nsew", padx=(10, 0))
        scroll = ttk.Scrollbar(self.window, command=self.table.yview)
        scroll.grid(row=1, column=1, sticky="ns", padx=(0, 10))
        horizontal = ttk.Scrollbar(self.window, orient="horizontal", command=self.table.xview)
        horizontal.grid(row=2, column=0, sticky="ew", padx=(10, 0))
        self.table.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
        self.table.tag_configure("pending", foreground=ERROR)
        self.table.bind("<ButtonRelease-1>", self.choose)
        self.table.bind("<Return>", self.choose)
        self.info = tk.StringVar(value="")
        self.info_label = ttk.Label(self.window, textvariable=self.info, padding=10, foreground=WAITING)
        self.info_label.grid(row=3, column=0, sticky="w")
        self._rows, self._signature, self._after = {}, None, None
        self.refresh()

    def refresh(self):
        if not self.window.winfo_exists():
            return
        try:
            records = self.driver.anomalies()
            signature = tuple(tuple(sorted(row.items())) for row in records)
            if signature != self._signature:
                self._signature = signature
                self._rows = {str(index): row for index, row in enumerate(records)}
                self.table.delete(*self.table.get_children())
                for iid, row in self._rows.items():
                    amount = self.core.copper_text(row.get("total", 0))
                    if row.get("kind") == "sell":
                        price, quantity = row.get("price"), row.get("qty")
                        if type(price) is int and price > 0 and type(quantity) is int and quantity > 0:
                            amount = self.core.copper_text(price * quantity)
                        deposit = row.get("depositCopper")
                        deposit_text = self.core.copper_text(deposit) if type(deposit) is int and deposit >= 0 else "未记录"
                        amount = f"货值 {amount} · 押金扣款 {deposit_text}"
                    elif row.get("kind") == "buy":
                        amount = "总扣款 " + amount
                    self.table.insert("", "end", iid=iid, tags=("pending",), values=(row.get("itemId"),
                        row.get("itemName") or self.item_names.get(row.get("itemId"), "待游戏读取"), {"buy": "买入", "sell": "上架", "cancel": "撤单"}.get(row.get("kind"), row.get("kind", "")),
                        row.get("qty", 0), amount, read_time(row.get("at")), "待确认"))
                self.info.set(f"待确认 {len(records)} 笔" if records else "暂无待确认交易。")
                self.info_label.configure(foreground=ERROR if records else WAITING)
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.info.set("读取异常记录失败：" + str(exc))
            self.info_label.configure(foreground=ERROR)
        self._after = self.window.after(500, self.refresh)

    def choose(self, event):
        if getattr(event, "keysym", "") == "Return":
            selected = self.table.selection()
            iid = selected[0] if selected else ""
        else:
            if self.table.identify_region(event.x, event.y) != "cell" or self.table.identify_column(event.x) != "#7":
                return
            iid = self.table.identify_row(event.y)
        row = self._rows.get(iid)
        if row is None:
            return
        menu = tk.Menu(self.window, tearoff=False)
        menu.add_command(label="成功", command=lambda: self.resolve(row["key"], True))
        menu.add_command(label="失败", command=lambda: self.resolve(row["key"], False))
        try:
            menu.tk_popup(getattr(event, "x_root", self.window.winfo_rootx() + 30),
                          getattr(event, "y_root", self.window.winfo_rooty() + 80))
        finally:
            menu.grab_release()

    def resolve(self, key, success):
        try:
            self.info.set("正在保存人工处理决定…")
            self.info_label.configure(foreground=RUNNING)
            self.driver.resolve_anomaly(key, success)
            self._signature = None
            if self._after is not None:
                self.window.after_cancel(self._after)
                self._after = None
            self.refresh()
            self.info.set("人工决定已保存，后台核对入账；自动运行继续。")
            self.info_label.configure(foreground=WAITING)
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.info.set("人工决定尚未保存，请重试。")
            self.info_label.configure(foreground=ERROR)
            messagebox.showerror("确认未保存", str(exc), parent=self.window)

    def close(self):
        self.info_label.configure(foreground=PAUSED)
        if self._after is not None:
            self.window.after_cancel(self._after)
            self._after = None
        self.window.destroy()
        if self.on_close:
            self.on_close()
