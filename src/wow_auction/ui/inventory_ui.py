"""Read-only inventory projection; missing storage reads stay visibly unknown."""
from __future__ import annotations

from decimal import Decimal
import math
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk
from wow_auction.inventory import MAIL, SOURCES, expire_display_sources
from wow_auction.ui import read_time
from wow_auction.ui.auction_market_ui import default_money


_ROW_FIELDS = ("itemId", "name", *(source.key for source in SOURCES))


def source_time(inventory, source):
    if source.has_status_fields and not source.is_known(inventory):
        return "未读取"
    at = inventory.get(source.at_key)
    if source.is_cached(inventory):
        return "缓存 · " + read_time(at) if at else "插件缓存（时间未知）"
    return read_time(at)


def asset_money(value):
    if value is None:
        return "未读取"
    # Stacked buyouts can be fractional copper. Round only the final display.
    whole, fraction = divmod(round(value * 100), 100)
    gold, rest = divmod(whole, 10000)
    silver, copper = divmod(rest, 100)
    suffix = f".{fraction:02d}".rstrip("0") if fraction else ""
    return f"{gold:,}金{silver}银{copper}{suffix}铜"


def _balances(inventory):
    mail = inventory.get("mailMoney") if MAIL.is_known(inventory) else None
    return tuple(value if type(value) is int and value >= 0 else None for value in (inventory.get("money"), mail))


def _sell_one(quote):
    price = quote.get("rawPrice")
    if (quote.get("complete") is True and quote.get("priceStatus", "ready") == "ready"
            and type(price) in (int, float) and math.isfinite(price) and price > 0):
        return price
    return None


def estimate_assets(inventory, catalog):
    """Compute each line once and sum the unrounded values from the same capture."""
    cash = [value for value in _balances(inventory) if value is not None]
    amount = Decimal(sum(cash)) if cash else None
    known = [source.key for source in SOURCES if source.is_known(inventory)]
    partial = len(cash) < 2 or len(known) != len(SOURCES)
    unpriced = 0
    values = {}
    for item in inventory.get("items", ()):
        count = 0
        incomplete = len(known) != len(SOURCES)
        for key in known:
            value = item.get(key)
            if type(value) is int and value >= 0:
                count += value
            else:
                incomplete = partial = True
        if not count:
            continue
        price = _sell_one(catalog.get(item["itemId"], {}))
        if price is None:
            unpriced += 1
            continue
        subtotal = Decimal(str(price)) * count
        values[item["itemId"]] = ("≥" if incomplete else "") + asset_money(subtotal)
        amount = (amount or 0) + subtotal
    return amount, partial or unpriced > 0, unpriced, values


def inventory_rows(inventory, market, copper_text):
    visible_sources = [not source.has_status_fields or source.is_known(inventory) for source in SOURCES]
    rows = []
    for item in inventory.get("items", ()):
        item_id = item.get("itemId")
        quantities = [item.get(source.key) if visible else None for source, visible in zip(SOURCES, visible_sources)]
        known = [value for value in quantities if type(value) is int and value >= 0]
        total = "未读取"
        if known:
            count = sum(known)
            total = str(count) if len(known) == len(SOURCES) else f"≥{count}（部分未读取）"
        quote = market.get(item_id, {})
        price = _sell_one(quote)
        price_text = ((copper_text(price) if type(price) is int else default_money(price))
                      if price is not None else
                      "暂无挂单" if quote.get("complete") is True and quote.get("priceStatus") == "empty" else "未读取")
        rows.append((item_id, item.get("name") or quote.get("name") or "待游戏读取", total,
                     *(str(value) if type(value) is int and value >= 0 else "未读取" for value in quantities), price_text))
    return rows


class InventoryPage(ttk.Frame):
    def __init__(self, parent, core, market_store=None, *, on_refresh=None):
        super().__init__(parent, padding=8)
        self.core, self._inventory, self._rendered = core, {}, {}
        self._valuation_inputs = self._valuation = None
        self._on_refresh, self._refresh_pending = on_refresh, False
        self._market_store, self._catalog = market_store, {}
        self._wanted_key, self._read_thread = None, None
        self._next_read, self._closed, self._visible = 0, False, False
        self._results, self._read_error, self._after = queue.Queue(), False, None
        self.columnconfigure(0, weight=1)
        self.summary = tk.StringVar(value="预估总资产：未读取")
        self.note = tk.StringVar(value="等待游戏库存快照。")
        header = ttk.Frame(self)
        header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        header.columnconfigure(0, weight=1)
        summary_label = ttk.Label(header, textvariable=self.summary, wraplength=850)
        summary_label.grid(row=0, column=0, sticky="w")
        self.refresh_error = ttk.Label(header, foreground="#b42318", wraplength=850)
        self.refresh_button = ttk.Button(header, text="更新", width=7, command=self._request_refresh,
                                         state="normal" if callable(on_refresh) else "disabled")
        self.refresh_button.grid(row=0, column=1, sticky="ne", padx=(8, 0))
        source_columns = tuple((source.key, source.title, 84 if source.key == "auction" else 68) for source in SOURCES)
        columns = (("id", "物品 ID", 78), ("name", "游戏名称", 150), ("total", "总计", 150),
                   *source_columns, ("price", "卖一市场价 / 个", 142), ("value", "预计总价值", 158))
        self.table = ttk.Treeview(self, columns=[key for key, _, _ in columns], show="headings", height=7)
        for key, title, width in columns:
            self.table.heading(key, text=title)
            self.table.column(key, width=width, minwidth=60, stretch=False)
        self.table.grid(row=1, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(self, orient="vertical", command=self.table.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(self, orient="horizontal", command=self.table.xview)
        horizontal.grid(row=2, column=0, sticky="ew")
        self.table.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
        note_label = ttk.Label(self, textvariable=self.note, style="Muted.TLabel", wraplength=950)
        note_label.grid(row=3, column=0, sticky="w", pady=(6, 0))
        def fit_notes(event):
            width = max(240, event.width - 24)
            summary_label.configure(wraplength=max(160, width - self.refresh_button.winfo_reqwidth()))
            note_label.configure(wraplength=width)
        self.bind("<Configure>", fit_notes)
        self._after = self.after(100, self._poll_catalog)

    def _request_refresh(self):
        if self._closed or self._refresh_pending or not callable(self._on_refresh):
            return
        self._refresh_pending = True
        self.refresh_error.grid_remove()
        self.refresh_button.configure(text="更新中…", state="disabled")
        self._render()
        try:
            self._on_refresh()
        except Exception:
            self.finish_refresh("无法开始更新，请重试。")

    def finish_refresh(self, error=""):
        if self._closed:
            return
        self._refresh_pending = False
        if error:
            self.refresh_error.configure(text=error)
            self.refresh_error.grid(row=1, column=0, columnspan=2, sticky="w")
        else:
            self.refresh_error.grid_remove()
        self.refresh_button.configure(text="更新", state="normal" if callable(self._on_refresh) else "disabled")
        self._reset_catalog_read()
        self._render()
        self._start_catalog_read()

    def _reset_catalog_read(self):
        # The running worker owns the old queue, even if the next market and IDs are identical.
        self._results, self._next_read = queue.Queue(), 0

    def update_snapshot(self, inventory, market_key=None):
        if isinstance(inventory, dict) and isinstance(inventory.get("items"), list):
            self._inventory = inventory
        market_key = self._inventory.get("marketKey") or market_key
        item_ids = tuple(sorted(item["itemId"] for item in self._inventory.get("items", ()) if type(item.get("itemId")) is int))
        key = (market_key, item_ids) if isinstance(market_key, str) and market_key and item_ids else None
        if key != self._wanted_key:
            if key is None or self._wanted_key is None or key[0] != self._wanted_key[0]:
                self._catalog = {}
                self._valuation_inputs = None
                self._read_error = False
            self._wanted_key = key
            self._reset_catalog_read()
        self._render()
        self._start_catalog_read()

    def set_visible(self, visible):
        self._visible = bool(visible)
        if self._visible:
            self._render()
            self._start_catalog_read()

    def _render(self):
        self._expire_sources()
        inventory = self._inventory
        if not inventory:
            self.note.set("等待游戏库存快照。")
            return
        balances = _balances(inventory)
        known = tuple(source.is_known(inventory) for source in SOURCES)
        # Timestamps, cache labels and read errors change independently of the
        # quantities. Keep the last comparison detached from mutable snapshots.
        items = tuple(tuple(map(row.get, _ROW_FIELDS)) for row in inventory.get("items", ()))
        inputs = balances, known, items
        if self._valuation_inputs != inputs:
            amount, partial, unpriced, values = estimate_assets(inventory, self._catalog)
            previous_items = ()
            if self._valuation_inputs is not None:
                _, previous_known, previous_fields = self._valuation_inputs
                if known == previous_known:
                    previous_items = previous_fields
            self._render_rows(inventory, values, items, previous_items)
            self._valuation_inputs = inputs
            self._valuation = amount, partial, unpriced
        amount, partial, unpriced = self._valuation
        coverage = "（部分估值）" if partial and amount is not None else ""
        balance, mail_balance = balances
        mail_money = asset_money(mail_balance)
        mail_at = inventory.get("mailMoneyAt") or inventory.get("mailAt")
        if mail_balance is not None and mail_at != inventory.get("mailAt"):
            mail_money += f"（缓存 · {read_time(mail_at)}）"
        prefix = "上次角色资料（当前角色未确认） · " if inventory.get("staleIdentity") else ""
        times = "   ".join(f"{source.summary_title or source.title}：{source_time(inventory, source)}" for source in SOURCES)
        capture_at = next(iter(self._catalog.values()), {}).get("at")
        self.summary.set(prefix + f"预估总资产：{asset_money(amount)}{coverage}   金币余额：{asset_money(balance)}   邮箱待领金币：{mail_money}"
                         + f"\n{times}   全市场：{read_time(capture_at)}")
        provider = "Syndicator公开接口及游戏原生读取" if inventory.get("provider") == "Syndicator" else "游戏原生读取"
        self.note.set(f"来源：{provider}。卖一价和估值取自行情助手最近一次完整采集。"
                      + (f" {unpriced} 种物品无报价，未计入。" if unpriced else "")
                      + (" 库存未完整更新，保留上次资料。" if inventory.get("readError") else "")
                      + (" 行情暂未读到更新，保留上次价格。" if self._read_error else ""))

    def _render_rows(self, inventory, values, items, previous_items):
        previous = self._rendered
        old_fields = {fields[0]: fields for fields in previous_items}
        rows = {fields[0]: previous.get(fields[0]) for fields in items}
        changed = [row for row, fields in zip(inventory["items"], items) if old_fields.get(row["itemId"]) != fields]
        for row in inventory_rows({**inventory, "items": changed}, self._catalog, self.core.copper_text):
            item_id = row[0]
            value = values.get(item_id, "未读取" if row[2] == "未读取" else "暂无报价")
            rows[item_id] = (*row, value)
        removed = previous.keys() - rows.keys()
        if removed:
            self.table.delete(*map(str, removed))
        for item_id, row in rows.items():
            if item_id not in previous:
                self.table.insert("", "end", iid=str(item_id), values=row)
            elif row != previous[item_id]:
                self.table.item(str(item_id), values=row)
        if previous and rows and tuple(previous) != tuple(rows):
            self.table.set_children("", *map(str, rows))
        self._rendered = rows

    def _expire_sources(self):
        inventory = expire_display_sources(self._inventory)
        if inventory is self._inventory:
            return False
        self._inventory = inventory
        return True

    def _start_catalog_read(self):
        reader = getattr(self._market_store, "latest_items", None)
        if (self._closed or self._refresh_pending or not self._visible or self.reader_alive or self._wanted_key is None
                or not callable(reader) or time.monotonic() < self._next_read):
            return
        key, results = self._wanted_key, self._results
        self._next_read = time.monotonic() + 10

        def worker():
            try:
                result = reader(key[0], key[1])
            except Exception:
                result = None
            results.put((key, result))

        self._read_thread = threading.Thread(target=worker, name="WAA-inventory-reader", daemon=True)
        self._read_thread.start()

    def _poll_catalog(self):
        if self._closed:
            return
        if self._expire_sources() and self._visible:
            self._render()
        try:
            while True:
                key, result = self._results.get_nowait()
                if key != self._wanted_key or self._refresh_pending:
                    continue
                failed = not isinstance(result, dict)
                if not failed and result != self._catalog:
                    self._catalog = result
                    self._valuation_inputs = None
                elif failed == self._read_error:
                    continue
                self._read_error = failed
                if self._visible:
                    self._render()
        except queue.Empty:
            pass
        self._start_catalog_read()
        self._after = self.after(100, self._poll_catalog)

    @property
    def reader_alive(self):
        return self._read_thread is not None and self._read_thread.is_alive()

    def close(self):
        self._closed = True
        if self._after is not None:
            self.after_cancel(self._after)
            self._after = None
