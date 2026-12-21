"""Merchant vial controls. All game work belongs to the Driver's worker."""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, localcontext
from fractions import Fraction
import tkinter as tk
from tkinter import ttk
from wow_auction.merchant_service import CATALOG_STATES, MAX_QUANTITY, VIALS, cost_ceiling
from wow_auction.ui.status_style import ERROR, PAUSED, RUNNING, WAITING


VIAL_IDS = tuple(VIALS)


def complete_catalog(value):
    """Accept an entire scan together, including a valid empty shop selection."""
    if (not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1
            or value.get("open") is not True or value.get("status") not in CATALOG_STATES
            or not isinstance(value.get("scanId"), str) or not value["scanId"]
            or type(value.get("wallet")) is not int or value["wallet"] < 0
            or not isinstance(value.get("items"), list)):
        return None
    seen = set()
    for item in value["items"]:
        if not isinstance(item, dict):
            return None
        item_id = item.get("itemId")
        if (type(item_id) is not int or item_id not in VIAL_IDS or item_id in seen
                or not isinstance(item.get("name"), str) or not item["name"].strip()
                or any(type(item.get(key)) is not int or item[key] <= 0
                       for key in ("priceCopper", "bundleQuantity", "maxStack"))
                or type(item.get("available")) is not int or item["available"] < -1
                or type(item.get("bag")) is not int or item["bag"] < 0):
            return None
        seen.add(item_id)
    return deepcopy(value)


def unit_price_text(price, quantity):
    value = Fraction(price, quantity)
    denominator = value.denominator
    for factor in (2, 5):
        while denominator % factor == 0:
            denominator //= factor
    if denominator != 1:
        return f"{value.numerator}/{value.denominator}铜 / 个"
    with localcontext() as context:
        context.prec = 40
        amount = format(Decimal(value.numerator) / Decimal(value.denominator), "f")
    if "." in amount:
        amount = amount.rstrip("0").rstrip(".")
    return amount + "铜 / 个"


def parse_quantities(variables):
    rows = []
    for item_id in VIAL_IDS:
        text = variables[item_id].get().strip()
        if (not text or not text.isascii() or not text.isdecimal() or len(text) > 7
                or int(text) > MAX_QUANTITY):
            raise ValueError(f"数量须为 0 至 {MAX_QUANTITY:,} 的整数。")
        quantity = int(text)
        if quantity:
            rows.append({"itemId": item_id, "quantity": quantity})
    return rows


class VialPurchaseDialog:
    def __init__(self, parent, driver, core, *, on_close=None, blocked_reason=None):
        self.driver, self.core = driver, core
        self.on_close, self.blocked_reason = on_close, blocked_reason
        self._pending = None
        self._closed = self._stopping = self._close_pending = False
        self._catalog = None
        self._catalog_current = False
        self._control_signature = None
        self._progress = {}
        self._spent = 0
        self.window = tk.Toplevel(parent)
        self.window.title("购买瓶子 · 系统商店")
        self.window.transient(parent)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        content = ttk.Frame(self.window, padding=16)
        content.pack(fill="both", expand=True)
        content.columnconfigure(1, weight=1)
        ttk.Label(content, text="购买瓶子", style="Title.TLabel").grid(row=0, column=0, columnspan=6, sticky="w")
        ttk.Label(content, text="请先在游戏打开出售瓶子的商店；填写实际个数，0 表示不购买。",
                  style="Muted.TLabel").grid(row=1, column=0, columnspan=6, sticky="w", pady=(5, 14))
        for column, title in enumerate(("物品 ID", "游戏名称", "购买个数", "商店每包价格", "换算单价", "本次实际已购 / 成本")):
            ttk.Label(content, text=title, style="Section.TLabel").grid(row=2, column=column, sticky="w", padx=(0, 16), pady=(0, 8))
        self.quantities, self.entries = {}, {}
        self.names, self.pack_prices, self.unit_prices, self.actuals = {}, {}, {}, {}
        for row, item_id in enumerate(VIAL_IDS, 3):
            ttk.Label(content, text=str(item_id)).grid(row=row, column=0, sticky="w", pady=6)
            for column, mapping, initial in ((1, self.names, "等待游戏读取"), (3, self.pack_prices, "未读取"),
                                             (4, self.unit_prices, "未读取"), (5, self.actuals, "0 个 / 0铜")):
                mapping[item_id] = tk.StringVar(value=initial)
                ttk.Label(content, textvariable=mapping[item_id]).grid(row=row, column=column, sticky="w", padx=(0, 16))
            variable = self.quantities[item_id] = tk.StringVar(value="0")
            entry = self.entries[item_id] = ttk.Entry(content, textvariable=variable, width=10)
            entry.grid(row=row, column=2, sticky="w", padx=(0, 16))
            variable.trace_add("write", lambda *_: self.refresh_status())
        self.estimate = tk.StringVar(value="预计总成本：0铜（估算，实际以游戏扣款为准）")
        ttk.Label(content, textvariable=self.estimate).grid(row=7, column=0, columnspan=6, sticky="w", pady=(12, 4))
        self.actual_total = tk.StringVar(value="本次实际已购：0 个 · 真实成本：0铜")
        ttk.Label(content, textvariable=self.actual_total).grid(row=8, column=0, columnspan=6, sticky="w")
        actions = ttk.Frame(content)
        actions.grid(row=9, column=0, columnspan=6, sticky="ew", pady=(12, 0))
        self.scan_button = ttk.Button(actions, text="读取商店", command=self.scan)
        self.scan_button.pack(side="left", padx=(0, 8))
        self.buy_button = ttk.Button(actions, text="开始购买", style="Run.TButton", command=self.buy)
        self.buy_button.pack(side="left", padx=(0, 8))
        self.stop_button = ttk.Button(actions, text="停止", command=self.stop)
        self.stop_button.pack(side="left")
        self.status = tk.StringVar(value="等待读取商店资料。")
        self.status_label = ttk.Label(content, textvariable=self.status, foreground=WAITING, wraplength=920)
        self.status_label.grid(row=10, column=0, columnspan=6, sticky="ew", pady=(10, 0))
        content.bind("<Configure>", lambda event: self.status_label.configure(wraplength=max(300, event.width - 32)))
        self.refresh_status()
        self.window.update_idletasks()
        # Allow a second line for errors at the narrowest supported width.
        height = max(400, content.winfo_reqheight() + self.status_label.winfo_reqheight())
        self.window.minsize(850, height)
        self.window.geometry(f"980x{height}")

    @property
    def busy(self):
        return self._pending is not None or getattr(self.driver, "vial_busy", False) is True

    def _blocked(self):
        return self.blocked_reason() if self.blocked_reason is not None else ""

    def _selection(self):
        rows = parse_quantities(self.quantities)
        items = {item["itemId"]: item for item in (self._catalog or {}).get("items", [])}
        estimate = 0
        for row in rows:
            item = items.get(row["itemId"])
            if item is None:
                raise ValueError(f"物品 {row['itemId']} 的商店资料未就绪或当前商店无售卖。")
            if item["available"] == 0:
                raise ValueError(f"{item['name']}已售罄，请重新读取商店。")
            estimate += cost_ceiling(item, row["quantity"])
        return rows, estimate

    def refresh_status(self):
        if self._closed:
            return
        busy = self.busy
        if self._close_pending and not busy:
            self._destroy()
            return
        reason = self._blocked()
        try:
            rows, estimate = self._selection()
            message = "预计总成本：" + self.core.copper_text(estimate) + "（按商店包量换算并向上取整；实际以游戏扣款为准）"
            valid = bool(rows) and self._catalog_current
        except ValueError as exc:
            message = "预计总成本：待确认 · " + str(exc)
            valid = False
        disabled = busy or self._close_pending or bool(reason)
        signature = message, valid, busy, disabled, self._stopping, self._close_pending
        if signature == self._control_signature:
            return
        self._control_signature = signature
        self.estimate.set(message)
        for entry in self.entries.values():
            entry.configure(state="disabled" if busy or self._close_pending else "normal")
        self.scan_button.configure(state="disabled" if disabled else "normal")
        self.buy_button.configure(state="normal" if valid and not disabled else "disabled")
        self.stop_button.configure(state="normal" if busy and not self._stopping else "disabled")

    def _submit(self, operation, quantities=None):
        if self._closed or self.busy or self._close_pending:
            return
        reason = self._blocked()
        if reason:
            self.status.set(reason)
            self.status_label.configure(foreground=WAITING)
            return
        try:
            request = (self.driver.submit_vials(operation) if quantities is None
                       else self.driver.submit_vials(operation, quantities=quantities, catalog=self._catalog))
        except (ValueError, OSError, self.core.BridgeError) as exc:
            self.status.set("操作未执行：" + str(exc))
            self.status_label.configure(foreground=ERROR)
            self.refresh_status()
            return
        self._pending = (request, operation)
        self.activity = "正在读取商店" if operation == "VIALSCAN" else "正在购买瓶子"
        self._stopping = False
        if operation == "VIALSCAN":
            self._catalog_current = False
            self.status.set("正在等待读取完整商店资料；保留上次完整资料。")
            self.status_label.configure(foreground=RUNNING)
        else:
            self._progress = {row["itemId"]: {"bought": 0, "costCopper": 0} for row in quantities}
            self._spent = 0
            self._render_progress()
            self.status.set("正在购买；已发出的操作会核对实际入包数量与扣款。")
            self.status_label.configure(foreground=RUNNING)
        self.refresh_status()

    def scan(self):
        self._submit("VIALSCAN")

    def buy(self):
        if not self._catalog_current:
            self.status.set("请先读取当前商店的完整资料。")
            self.status_label.configure(foreground=WAITING)
            return
        try:
            rows, _ = self._selection()
        except ValueError as exc:
            self.status.set(str(exc))
            self.status_label.configure(foreground=ERROR)
            return
        if not rows:
            self.status.set("请至少填写一种瓶子的购买个数。")
            self.status_label.configure(foreground=WAITING)
            return
        self._submit("VIALBUY", rows)

    def stop(self):
        if self._closed or not self.busy or self._stopping:
            return
        self.driver.cancel_vials()
        self._stopping = True
        self.activity = "正在停止购买"
        self.status.set("已停止后续购买，正在确认已发出的操作；保留已确认数量和成本。")
        self.status_label.configure(foreground=PAUSED)
        self.refresh_status()

    def _accept_data(self, data):
        catalog = complete_catalog(data.get("catalog"))
        if catalog is not None:
            self._catalog, self._catalog_current = catalog, True
            items = {item["itemId"]: item for item in catalog["items"]}
            for item_id in VIAL_IDS:
                item = items.get(item_id)
                self.names[item_id].set(item["name"] if item else "当前商店无售卖")
                self.pack_prices[item_id].set(f"{self.core.copper_text(item['priceCopper'])} / {item['bundleQuantity']}个" if item else "无售卖")
                self.unit_prices[item_id].set(unit_price_text(item["priceCopper"], item["bundleQuantity"]) if item else "—")
        rows = data.get("rows")
        if isinstance(rows, list):
            progress = {}
            for row in rows:
                if (not isinstance(row, dict) or type(row.get("itemId")) is not int
                        or row["itemId"] not in VIAL_IDS or row["itemId"] in progress
                        or any(type(row.get(key)) is not int or row[key] < 0 for key in ("bought", "costCopper"))):
                    return
                progress[row["itemId"]] = dict(row)
            spent = data.get("spentCopper")
            if type(spent) is int and spent >= 0 and spent == sum(row["costCopper"] for row in progress.values()):
                # Progress is cumulative for one request; a delayed frame cannot undo a receipt.
                for item_id, row in progress.items():
                    old = self._progress.get(item_id, {})
                    if row["bought"] >= old.get("bought", 0) and row["costCopper"] >= old.get("costCopper", 0):
                        self._progress[item_id] = row
                self._spent = sum(row["costCopper"] for row in self._progress.values())
                self._render_progress()

    def _render_progress(self):
        for item_id in VIAL_IDS:
            row = self._progress.get(item_id, {})
            self.actuals[item_id].set(f"{row.get('bought', 0)} 个 / {self.core.copper_text(row.get('costCopper', 0))}")
        total = sum(row["bought"] for row in self._progress.values())
        self.actual_total.set(f"本次实际已购：{total} 个 · 真实成本：{self.core.copper_text(self._spent)}")

    def on_notice(self, data):
        if self._closed or not isinstance(data, dict) or not self._pending or data.get("request") != self._pending[0]:
            return
        if data.get("currentName") and not self._stopping:
            self.activity = f"{data['currentName']} · 购买中"
        self._accept_data(data)
        if data.get("error"):
            self.status.set(str(data["error"]))
            self.status_label.configure(foreground=ERROR)
        elif not self._stopping and isinstance(data.get("message"), str) and data["message"]:
            self.status.set(data["message"])
            color = PAUSED if data.get("status") == "stopped" else ERROR if data.get("status") == "error" else RUNNING
            self.status_label.configure(foreground=color)
        self.refresh_status()

    def handle_result(self, result):
        if result.get("operation") not in {"VIALSCAN", "VIALBUY"}:
            return False
        if self._closed or (result.get("request"), result.get("operation")) != self._pending:
            return True
        operation = self._pending[1]
        data = result.get("result")
        if isinstance(data, dict):
            self._accept_data(data)
        self._pending = None
        stopped = self._stopping or isinstance(data, dict) and data.get("status") == "stopped"
        if result.get("ok") and not stopped:
            self.status.set("商店资料已就绪，请填写实际购买个数。" if operation == "VIALSCAN" and self._catalog_current
                            else "未收到完整商店资料；保留上次完整资料，请重新读取。" if operation == "VIALSCAN"
                            else "购买结束；实际已购数量和真实成本如上。")
            self.status_label.configure(foreground=WAITING)
        else:
            self._catalog_current = False
            self.status.set(("已停止；保留已确认数量和真实成本。" if stopped else "操作未完成；保留上次完整资料及已确认成本。")
                            + str(result.get("error") or ""))
            self.status_label.configure(foreground=PAUSED if stopped else ERROR)
        self.refresh_status()
        return True

    def close(self):
        if self._closed:
            return
        if self.busy:
            self._close_pending = True
            self.stop()
            return
        self._destroy()

    def _destroy(self):
        self._closed = True
        self.window.destroy()
        if self.on_close is not None:
            self.on_close()
