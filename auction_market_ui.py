"""Independent auction dashboard; importing it never starts Tk or the game."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import datetime
import math
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk

from chart_view import ChartInteraction, ChartViewport


PERIODS = {"自动": None, "30 分钟": 1800, "1 小时": 3600, "4 小时": 14400, "1 天": 86400}
PAGE_SIZE = 30
HISTORY_PAGE_SIZE = 50
MAX_CACHED_CANDLE_PERIODS = 4


def timestamp(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        try:
            result = datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError, OverflowError):
            return None
    return result if math.isfinite(result) and 0 < result < 253402300000 else None


def normalise_samples(rows):
    """Missing or invalid quotes are absent observations, never zero prices."""
    samples = {}
    for row in rows:
        at, price = timestamp(row.get("at")), row.get("price")
        if at is not None and type(price) in (int, float) and math.isfinite(price) and price > 0:
            samples[at] = price
    return sorted(samples.items())


def aggregate_candles(samples, period):
    """OHLC describes observed listing quotes; no invented bars or trade volume."""
    bars = []
    for at, price in samples:
        bucket = math.floor(at / period) * period
        if bars and bars[-1]["at"] == bucket:
            bar = bars[-1]
            bar["high"], bar["low"], bar["close"] = max(bar["high"], price), min(bar["low"], price), price
            bar["lastAt"], bar["count"] = at, bar["count"] + 1
        else:
            bars.append({"at": bucket, "firstAt": at, "lastAt": at, "open": price,
                         "high": price, "low": price, "close": price, "count": 1})
    return bars


def reduce_line(samples, start, end, width):
    """Bound Canvas vertices while retaining each screen column's true extrema."""
    if len(samples) <= width * 4:
        return samples
    groups = {}
    for sample in samples:
        column = int((sample[0] - start) * width / max(1, end - start))
        group = groups.setdefault(column, [])
        group.append(sample)
    result = []
    for group in groups.values():
        result.extend(sorted(set((group[0], min(group, key=lambda p: p[1]),
                                  max(group, key=lambda p: p[1]), group[-1]))))
    return result


def default_money(value):
    amount = round(max(0, float(value)), 2)
    whole = math.floor(amount)
    gold, remainder = divmod(whole, 10000)
    silver, copper = divmod(remainder, 100)
    copper_text = f"{copper + amount - whole:05.2f}".rstrip("0").rstrip(".")
    return f"{gold:,}金{silver:02d}银{copper_text}铜" if gold else f"{silver}银{copper_text}铜"


def date_text(value, detailed=False):
    at = timestamp(value)
    if at is None:
        return "—"
    try:
        return datetime.fromtimestamp(at).strftime("%Y-%m-%d %H:%M:%S" if detailed else "%m-%d %H:%M")
    except (OSError, ValueError, OverflowError):
        return "—"


class _Reader:
    """One coalesced worker; accepted writes drain on close without calling Tk."""
    def __init__(self):
        self.results = queue.Queue()
        self._pending, self._lock = {}, threading.Lock()
        self._ready, self._closed = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._run, name="auction-market-reader", daemon=True)
        self.thread.start()

    def submit(self, key, generation, function, *, finish_on_close=False):
        with self._lock:
            if not self._closed.is_set():
                self._pending[key] = generation, function, finish_on_close
                self._ready.set()

    def _run(self):
        while True:
            self._ready.wait()
            with self._lock:
                if self._closed.is_set() and not self._pending:
                    return
                if not self._pending:
                    self._ready.clear()
                    continue
                key = next(iter(self._pending))
                generation, function, _ = self._pending.pop(key)
            try:
                payload, error = function(), None
            except Exception as exc:
                payload, error = None, type(exc).__name__
            if not self._closed.is_set():
                self.results.put((key, generation, payload, error))

    def close(self):
        with self._lock:
            self._closed.set()
            self._pending = {key: task for key, task in self._pending.items() if task[2]}
        self._ready.set()

    def defer_reads(self):
        with self._lock:
            deferred = {key: task for key, task in self._pending.items() if not task[2]}
            for key in deferred:
                self._pending.pop(key)
            return deferred


class MarketChart(tk.Canvas):
    def __init__(self, parent, money=None, **kwargs):
        super().__init__(parent, background="white", highlightthickness=0, cursor="crosshair", **kwargs)
        self.money = ((lambda value: money(max(0, min(10**15, int(round(value))))))
                      if money is not None else default_money)
        self.samples, self._times, self._bars = [], [], []
        self._candle_cache, self._bar_times = {}, []
        self.mode, self.period, self.interval = "折线面积", None, 1800
        self.viewport = ChartViewport(1, 1801, minimum_span=60)
        self._plot, self._pointer, self._redraw_id = None, None, None
        self._display_period, self._prices = 1800, (0, 1)
        self._visible, self._redraw_needed = True, False
        self.interaction = ChartInteraction(self, self.viewport, lambda: self._plot,
                                            self.redraw, self._remember_pointer)
        self.bind("<Configure>", lambda event: self.schedule_redraw())
        self.bind("<Motion>", self._hover)
        self.bind("<Leave>", self._leave)

    def set_samples(self, rows, reset=True):
        self.samples = normalise_samples(rows)
        self._times = [sample[0] for sample in self.samples]
        self._candle_cache.clear()
        self._bars, self._bar_times = [], []
        if self.samples:
            first, last = self.samples[0][0], self.samples[-1][0]
            padding = min(self.interval / 2, max(60, (last - first) * .02))
            if first == last:
                padding = max(60, self.interval / 2)
            self.viewport.update_bounds(max(1, first - padding), last + padding, reset=reset)
        self._pointer = None
        self.schedule_redraw()

    def show_range(self, seconds=None):
        self.viewport.reset()
        if seconds is not None:
            self.viewport._set(self.viewport.bounds[1] - seconds, self.viewport.bounds[1])
        self.schedule_redraw()

    def schedule_redraw(self):
        if not self._visible:
            self._redraw_needed = True
            return
        if self._redraw_id is None:
            self._redraw_id = self.after_idle(self._draw_scheduled)

    def set_visible(self, visible):
        self._visible = bool(visible)
        if self._visible:
            if self._redraw_needed:
                self.schedule_redraw()
        else:
            self.close()
            self.interaction.drag = None
            self._redraw_needed = True

    def _draw_scheduled(self):
        self._redraw_id = None
        self.redraw()

    def _remember_pointer(self, event):
        self._pointer = event.x, event.y

    def _leave(self, event=None):
        self._pointer = None
        self.delete("hover")

    def _hover(self, event):
        self._remember_pointer(event)
        self._draw_hover()

    def _x(self, at):
        left, _, right, _ = self._plot
        return left + (at - self.viewport.start) / (self.viewport.end - self.viewport.start) * (right - left)

    def _y(self, value):
        _, top, _, bottom = self._plot
        low, high = self._prices
        return bottom - (value - low) / (high - low) * (bottom - top)

    def _visible_data(self, period, start, end):
        visible = self.samples[bisect_left(self._times, start):bisect_right(self._times, end)]
        if self.mode != "蜡烛 K 线":
            self._bars, self._bar_times = [], []
            return [], visible
        cached = self._candle_cache.get(period)
        if cached is None:
            bars = aggregate_candles(self.samples, period)
            cached = (bars, [bar["at"] for bar in bars],
                      [bar["firstAt"] for bar in bars], [bar["lastAt"] for bar in bars])
            if len(self._candle_cache) >= MAX_CACHED_CANDLE_PERIODS:
                self._candle_cache.pop(next(iter(self._candle_cache)))
            self._candle_cache[period] = cached
        self._bars, self._bar_times, first_times, last_times = cached
        # Partial buckets retain all observed quotes when they cross the viewport.
        first, last = bisect_left(last_times, start), bisect_right(first_times, end)
        return self._bars[first:last], visible

    def redraw(self):
        if not self._visible:
            self._redraw_needed = True
            return
        self._redraw_needed = False
        self.delete("all")
        width, height = max(200, self.winfo_width()), max(160, self.winfo_height())
        self._plot = (18, 25, max(70, width - 125), max(80, height - 45))
        left, top, right, bottom = self._plot
        start, end = self.viewport.start, self.viewport.end
        span = end - start
        if not self.samples:
            self.create_text(width / 2, height / 2, text="暂无采样记录\n启用采集并打开游戏拍卖行后，历史会逐步积累。",
                             fill="#7b8496", justify="center", font=("Microsoft YaHei UI", 10))
            return
        period = self.period or next((p for p in (1800, 3600, 14400, 86400) if span / p <= 85), 86400)
        self._display_period = period
        visible_bars, visible = self._visible_data(period, start, end)
        values = ([p for bar in visible_bars for p in (bar["low"], bar["high"])]
                  if self._bars else [price for _, price in visible])
        if not values:
            values = [self.samples[min(len(self.samples) - 1, bisect_left(self._times, start))][1]]
        low, high = min(values), max(values)
        pad = max(1, (high - low) * .12, high * .005)
        self._prices = max(0, low - pad), high + pad
        for index in range(6):
            y = top + index / 5 * (bottom - top)
            value = self._prices[1] - index / 5 * (self._prices[1] - self._prices[0])
            self.create_line(left, y, right, y, fill="#edf0f5")
            self.create_text(right + 10, y, text=self.money(value), anchor="w", fill="#7b8496", font=("Segoe UI", 9))
        ticks = max(2, min(6, int((right - left) / 125)))
        for index in range(ticks + 1):
            at = start + index / ticks * span
            x = self._x(at)
            self.create_line(x, top, x, bottom, fill="#f2f4f8")
            label = datetime.fromtimestamp(at).strftime("%m-%d\n%H:%M")
            self.create_text(x, bottom + 9, text=label, anchor="n", fill="#7b8496", font=("Segoe UI", 9))
        if self._bars:
            candle_width = max(2, min(18, period / span * (right - left) * .65))
            for bar in visible_bars:
                # A bar is anchored to an actual observation, keeping partial buckets visible.
                at = max(start, min(end, (bar["firstAt"] + bar["lastAt"]) / 2))
                x = self._x(at)
                color = "#16a27a" if bar["close"] >= bar["open"] else "#e25367"
                self.create_line(x, self._y(bar["high"]), x, self._y(bar["low"]), fill=color)
                y1, y2 = self._y(bar["open"]), self._y(bar["close"])
                self.create_rectangle(max(left, x - candle_width / 2), min(y1, y2),
                                      min(right, x + candle_width / 2), max(max(y1, y2), min(y1, y2) + 1),
                                      fill=color, outline=color)
        else:
            segments, segment = [], []
            for sample in visible:
                if segment and sample[0] - segment[-1][0] > max(60, self.interval * 2.5):
                    segments.append(segment)
                    segment = []
                segment.append(sample)
            if segment:
                segments.append(segment)
            for segment in segments:
                points = reduce_line(segment, start, end, max(1, int(right - left)))
                coords = [v for at, price in points for v in (self._x(at), self._y(price))]
                if len(points) > 1:
                    self.create_polygon(coords[0], bottom, *coords, coords[-2], bottom,
                                        fill="#e3f8f0", outline="")
                    self.create_line(*coords, fill="#12a477", width=2)
                else:
                    x, y = coords
                    self.create_oval(x - 3, y - 3, x + 3, y + 3, fill="#12a477", outline="white")
        if not visible and not visible_bars:
            self.create_text((left + right) / 2, (top + bottom) / 2,
                             text="此时间段没有采样", fill="#7b8496")
        self._draw_hover()

    def _draw_hover(self):
        self.delete("hover")
        if not self._pointer or not self.samples or not self._plot:
            return
        x, y = self._pointer
        left, top, right, bottom = self._plot
        if not (left <= x <= right and top <= y <= bottom):
            return
        at = self.viewport.start + (x - left) / (right - left) * (self.viewport.end - self.viewport.start)
        self.create_line(x, top, x, bottom, fill="#a5aebb", dash=(3, 3), tags="hover")
        self.create_line(left, y, right, y, fill="#a5aebb", dash=(3, 3), tags="hover")
        if self._bars:
            bucket = math.floor(at / self._display_period) * self._display_period
            index = bisect_left(self._bar_times, bucket)
            bar = self._bars[index] if index < len(self._bars) and self._bar_times[index] == bucket else None
            if bar is None:
                label = f"{date_text(at)}\n此时间段没有采样"
            else:
                label = (f"{date_text(bar['at'])}  ·  {bar['count']} 次采样\n"
                         f"开 {self.money(bar['open'])}   高 {self.money(bar['high'])}\n"
                         f"低 {self.money(bar['low'])}   收 {self.money(bar['close'])}")
        else:
            index = bisect_left(self._times, at)
            candidates = self.samples[max(0, index - 1):index + 1]
            sample = min(candidates, key=lambda sample: abs(sample[0] - at))
            if abs(sample[0] - at) > self.interval * 1.25:
                label = f"{date_text(at)}\n此时间附近没有采样"
            else:
                label = f"{date_text(sample[0], True)}\n最低买断挂价  {self.money(sample[1])}"
                sx, sy = self._x(sample[0]), self._y(sample[1])
                if left <= sx <= right and top <= sy <= bottom:
                    self.create_oval(sx - 4, sy - 4, sx + 4, sy + 4, fill="#12a477", outline="white", tags="hover")
        box_x, box_y = min(x + 14, max(left, right - 285)), max(top, min(y + 14, bottom - 80))
        text_id = self.create_text(box_x + 10, box_y + 8, text=label, anchor="nw", fill="#25314b",
                                   font=("Microsoft YaHei UI", 9), tags="hover")
        bounds = self.bbox(text_id)
        rect = self.create_rectangle(bounds[0] - 10, bounds[1] - 8, bounds[2] + 10, bounds[3] + 8,
                                     fill="white", outline="#dfe5ee", tags="hover")
        self.tag_lower(rect, text_id)

    def close(self):
        self.interaction.close()
        if self._redraw_id is not None:
            self.after_cancel(self._redraw_id)
            self._redraw_id = None


class AuctionMarketPage(ttk.Frame):
    """Store queries are asynchronous; refresh_status reads controller memory only."""
    def __init__(self, parent, store, controller, money=None, *, visible=True):
        super().__init__(parent, padding=12)
        self.store, self.controller = store, controller
        self.money = ((lambda value: money(max(0, min(10**15, int(round(value))))))
                      if money is not None else default_money)
        self._chart_money = money
        self._closed, self._settings_edited = False, False
        self._visible, self._settings_edits = bool(visible), 0
        self._deferred_queries, self._deferred_results = {}, {}
        self._reader, self._generations = _Reader(), {}
        self._poll_id, self._search_id = None, None
        self._market_key, self._market_choices, self._selected_id = None, {}, None
        self._catalog_offset = self._history_offset = 0
        self._catalog_total = self._history_total = 0
        self._search_offset = self._search_total = 0
        self._search_query, self._search_visible = "", False
        self._favorite_state, self._favorite_pending = None, set()
        self._selected_name, self._revision, self._metadata_loaded = "", None, False
        self._history_needs_reset = True
        self._narrow_filters = self._narrow_chart = None
        self.enabled_var = tk.BooleanVar(self, value=True)
        self.interval_var = tk.StringVar(self, value="30")
        self.market_var, self.search_var = tk.StringVar(self), tk.StringVar(self)
        self.status_var = tk.StringVar(self, value="等待助手连接；采集时需要打开游戏拍卖行。")
        self.feedback_var = tk.StringVar(self)
        self.title_var = tk.StringVar(self, value="选择物品查看行情")
        self.stats_var = tk.StringVar(self, value="历史从启用采集后开始积累，最多保留 30 天。")
        self.catalog_page_var, self.history_page_var = tk.StringVar(self), tk.StringVar(self)
        self.search_page_var = tk.StringVar(self)
        self.favorite_var = tk.StringVar(self, value="☆ 收藏")
        self.mode_var, self.period_var = tk.StringVar(self, value="折线面积"), tk.StringVar(self, value="自动")
        self._build()
        self.chart.set_visible(self._visible)
        self._load_metadata()
        self._poll_id = self.after(60, self._poll)

    def _build(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self._scroll_canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0,
                                        background=ttk.Style(self).lookup("TFrame", "background") or "#f4f6fa")
        self._scroll_canvas.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(self, orient="vertical", command=self._scroll_canvas.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self._scroll_canvas.configure(yscrollcommand=scroll.set)
        content = self._content = ttk.Frame(self._scroll_canvas)
        content.columnconfigure(0, weight=1)
        content.rowconfigure(5, weight=1)
        self._content_window = self._scroll_canvas.create_window(0, 0, window=content, anchor="nw")
        self._scroll_canvas.bind("<Configure>", self._resize_content)
        content.bind("<Configure>", self._resize_content)
        toolbar = ttk.Frame(content)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(toolbar, text="拍卖行情", font=("Microsoft YaHei UI", 16, "bold")).pack(side="left", padx=(0, 20))
        ttk.Checkbutton(toolbar, text="自动采集", variable=self.enabled_var,
                        command=self._edit_settings).pack(side="left")
        ttk.Label(toolbar, text="每").pack(side="left", padx=(12, 3))
        interval = ttk.Entry(toolbar, textvariable=self.interval_var, width=5)
        interval.pack(side="left")
        interval.bind("<KeyRelease>", lambda event: self._edit_settings())
        ttk.Label(toolbar, text="分钟").pack(side="left", padx=(3, 8))
        ttk.Button(toolbar, text="保存设置", command=self._save_settings).pack(side="left")
        self.scan_button = ttk.Button(toolbar, text="立即采集", command=self._scan)
        self.scan_button.pack(side="left", padx=(16, 6))
        self.stop_button = ttk.Button(toolbar, text="停止采集", command=self._stop)
        self.stop_button.pack(side="left")
        status = ttk.Frame(content)
        status.grid(row=1, column=0, sticky="ew")
        self._status_label = ttk.Label(status, textvariable=self.status_var, wraplength=1050)
        self._status_label.pack(anchor="w")
        self._feedback_label = ttk.Label(status, textvariable=self.feedback_var, foreground="#b45309", wraplength=1050)
        self.feedback_var.trace_add("write", self._feedback_changed)
        self._usage_label = ttk.Label(content, text="采集需打开游戏拍卖行。暂停 / 结束 / F12 会同时暂停行情采集；保留轮次暂停后请先继续助手。",
                  foreground="#687386", wraplength=1000)
        self._usage_label.grid(row=2, column=0, sticky="w", pady=(2, 8))
        filters = self._filters = ttk.Frame(content)
        filters.grid(row=3, column=0, sticky="ew", pady=(0, 10))
        self._market_label = ttk.Label(filters, text="市场")
        self.market_box = ttk.Combobox(filters, textvariable=self.market_var, state="readonly", width=25)
        self.market_box.bind("<<ComboboxSelected>>", self._market_changed)
        self._search_label = ttk.Label(filters, text="物品 ID / 游戏名称")
        entry = self._search_entry = ttk.Entry(filters, textvariable=self.search_var, width=27)
        entry.bind("<KeyRelease>", self._search_changed)
        entry.bind("<Return>", lambda event: self._search_now())
        self._search_button = ttk.Button(filters, text="搜索", command=self._search_now)
        self._reload_button = ttk.Button(filters, text="刷新", command=self._reload)
        search_panel = self._search_panel = ttk.Frame(content)
        search_panel.columnconfigure(0, weight=1)
        search_header = ttk.Frame(search_panel)
        search_header.grid(row=0, column=0, sticky="ew", pady=(0, 5))
        ttk.Label(search_header, text="全市场搜索结果", font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        ttk.Button(search_header, text="收起", command=self._hide_search).pack(side="right")
        self.search_results = self._table(search_panel, (("id", "ID", 70), ("name", "游戏名称", 220), ("price", "挂价", 110)), 4)
        self.search_results.master.grid(row=1, column=0, sticky="ew")
        self.search_results.bind("<<TreeviewSelect>>", self._search_item_changed)
        self._search_prev, self._search_next = self._pager(search_panel, 2, self.search_page_var, self._search_page)
        body = ttk.Frame(content)
        body.grid(row=5, column=0, sticky="nsew")
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        catalog = ttk.Frame(body)
        catalog.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        catalog.rowconfigure(1, weight=1)
        catalog.columnconfigure(0, weight=1)
        ttk.Label(catalog, text="收藏 · 最近已知挂价", font=("Microsoft YaHei UI", 10, "bold")).grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.catalog = self._table(catalog, (("id", "ID", 52), ("name", "游戏名称", 112), ("price", "挂价", 90)), 12)
        self.catalog.master.grid(row=1, column=0, sticky="nsew")
        self._catalog_empty = ttk.Label(catalog, text="暂无收藏\n先搜索物品，再点击 ☆ 收藏。", foreground="#687386", justify="center")
        self.catalog.bind("<<TreeviewSelect>>", self._item_changed)
        self._catalog_prev, self._catalog_next = self._pager(catalog, 2, self.catalog_page_var, self._catalog_page)
        detail = ttk.Frame(body)
        detail.grid(row=0, column=1, sticky="nsew")
        detail.columnconfigure(0, weight=1)
        detail.rowconfigure(3, weight=3)
        detail.rowconfigure(6, weight=1)
        title = ttk.Frame(detail)
        title.grid(row=0, column=0, sticky="ew")
        title.columnconfigure(0, weight=1)
        self._item_title = ttk.Label(title, textvariable=self.title_var, font=("Microsoft YaHei UI", 14, "bold"))
        self._item_title.grid(row=0, column=0, sticky="w")
        self.favorite_button = ttk.Button(title, textvariable=self.favorite_var, width=11, command=self._toggle_favorite, state="disabled")
        self.favorite_button.grid(row=0, column=1, sticky="ne", padx=(8, 0))
        self._stats_label = ttk.Label(detail, textvariable=self.stats_var, foreground="#687386")
        self._stats_label.grid(row=1, column=0, sticky="w", pady=(3, 8))
        chart_controls = self._chart_controls = ttk.Frame(detail)
        chart_controls.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        mode = ttk.Combobox(chart_controls, textvariable=self.mode_var, values=("折线面积", "蜡烛 K 线"), state="readonly", width=11)
        mode.grid(row=0, column=0, sticky="w")
        mode.bind("<<ComboboxSelected>>", self._chart_options)
        period = ttk.Combobox(chart_controls, textvariable=self.period_var, values=tuple(PERIODS), state="readonly", width=9)
        period.grid(row=0, column=1, sticky="w", padx=(6, 12))
        period.bind("<<ComboboxSelected>>", self._chart_options)
        self._range_controls = ttk.Frame(chart_controls)
        for label, seconds in (("1 日", 86400), ("7 日", 604800), ("30 日", 2592000), ("全部", None)):
            ttk.Button(self._range_controls, text=label, width=5,
                       command=lambda seconds=seconds: self.chart.show_range(seconds)).pack(side="left", padx=2)
        self.chart = MarketChart(detail, self._chart_money, height=270)
        self.chart.grid(row=3, column=0, sticky="nsew")
        self._chart_hint = ttk.Label(detail, text="滚轮缩放 · 按住左键左右拖动 · 十字浮窗　|　K 线为采样挂价 OHLC，并非成交价；不含成交量。",
                  foreground="#687386", wraplength=780)
        self._chart_hint.grid(row=4, column=0, sticky="w", pady=(5, 8))
        ttk.Label(detail, text="采样历史 · 按时间正序", font=("Microsoft YaHei UI", 10, "bold")).grid(row=5, column=0, sticky="w", pady=(0, 5))
        self.history_table = self._table(detail, (("at", "采样时间", 180), ("price", "最低买断挂价", 200)), 4)
        self.history_table.master.grid(row=6, column=0, sticky="nsew")
        self._history_prev, self._history_next = self._pager(detail, 7, self.history_page_var, self._history_page)
        self._update_pagers()
        self._layout_controls(1000, 600)
        self._bind_scroll(content)

    def _bind_scroll(self, widget):
        if isinstance(widget, (tk.Canvas, ttk.Treeview, ttk.Combobox)):
            return
        widget.bind("<MouseWheel>", self._scroll_wheel, add="+")
        for child in widget.winfo_children():
            self._bind_scroll(child)

    def _scroll_wheel(self, event):
        if self._scroll_canvas.bbox("all")[3] > self._scroll_canvas.winfo_height():
            self._scroll_canvas.yview_scroll(-int(event.delta / 120), "units")
            return "break"

    def _feedback_changed(self, *args):
        if self.feedback_var.get():
            self._feedback_label.pack(anchor="w")
        else:
            self._feedback_label.pack_forget()

    def _resize_content(self, event=None):
        width = max(1, self._scroll_canvas.winfo_width())
        detail_width = max(220, width - 285)
        self._layout_controls(width, detail_width)
        height = max(self._scroll_canvas.winfo_height(), self._content.winfo_reqheight())
        self._scroll_canvas.itemconfigure(self._content_window, width=width, height=height)
        self._scroll_canvas.configure(scrollregion=(0, 0, width, height))

    def _layout_controls(self, width, detail_width):
        narrow = width < 900
        if narrow != self._narrow_filters:
            self._narrow_filters = narrow
            controls = (self._market_label, self.market_box, self._search_label, self._search_entry,
                        self._search_button, self._reload_button)
            for index, control in enumerate(controls):
                row, column = ((0, index) if not narrow else ((0, index) if index < 2 else (1, index - 2)))
                control.grid(row=row, column=column, sticky="w", padx=(0, 6), pady=(0, 3))
        narrow_chart = detail_width < 530
        if narrow_chart != self._narrow_chart:
            self._narrow_chart = narrow_chart
            self._range_controls.grid(row=1 if narrow_chart else 0, column=0 if narrow_chart else 2,
                                      columnspan=2 if narrow_chart else 1, sticky="w", pady=(3, 0))
        self._usage_label.configure(wraplength=max(200, width - 8))
        self._feedback_label.configure(wraplength=max(200, width - 8))
        self._status_label.configure(wraplength=max(200, width - 8))
        self._item_title.configure(wraplength=max(100, detail_width - 110))
        self._stats_label.configure(wraplength=detail_width)
        self._chart_hint.configure(wraplength=detail_width)

    @staticmethod
    def _table(parent, columns, height):
        frame = ttk.Frame(parent)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        tree = ttk.Treeview(frame, columns=tuple(c[0] for c in columns), show="headings", height=height, selectmode="browse")
        for key, label, width in columns:
            tree.heading(key, text=label)
            tree.column(key, width=width, minwidth=45, stretch=key != "id", anchor="w")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        return tree

    @staticmethod
    def _pager(parent, row, variable, callback):
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=0, sticky="ew", pady=(6, 0))
        previous = ttk.Button(frame, text="上一页", width=7, command=lambda: callback(-1))
        previous.pack(side="left")
        ttk.Label(frame, textvariable=variable).pack(side="left", padx=8)
        next_button = ttk.Button(frame, text="下一页", width=7, command=lambda: callback(1))
        next_button.pack(side="left")
        return previous, next_button

    def _submit(self, key, function, *, finish_on_close=False):
        generation = self._generations.get(key, 0) + 1
        self._generations[key] = generation
        self._deferred_results.pop(key, None)
        if not self._visible and not finish_on_close:
            self._deferred_queries[key] = generation, function
            return
        self._deferred_queries.pop(key, None)
        self._reader.submit(key, generation, function, finish_on_close=finish_on_close)

    def set_visible(self, visible):
        if self._closed or self._visible == bool(visible):
            return
        self._visible = bool(visible)
        self.chart.set_visible(self._visible)
        if not self._visible:
            for key, (generation, function, _) in self._reader.defer_reads().items():
                if generation == self._generations.get(key):
                    self._deferred_queries[key] = generation, function
            return
        self.refresh_status()
        deferred, self._deferred_results = self._deferred_results, {}
        for key, (generation, payload, error) in deferred.items():
            self._accept_result(key, generation, payload, error)
        pending, self._deferred_queries = self._deferred_queries, {}
        for key, (generation, function) in pending.items():
            if generation == self._generations.get(key):
                self._reader.submit(key, generation, function)

    def _invalidate(self, *keys):
        for key in keys:
            self._generations[key] = self._generations.get(key, 0) + 1

    def _load_metadata(self):
        store = self.store
        def read():
            markets, settings = store.markets, store.settings
            return {"markets": markets() if callable(markets) else markets,
                    "settings": settings() if callable(settings) else settings}
        self._submit("metadata", read)

    def _apply_metadata(self, payload):
        settings = payload.get("settings") or {}
        if not self._settings_edited:
            self.enabled_var.set(settings.get("enabled", True))
            self.interval_var.set(str(settings.get("intervalMinutes", 30)))
        self.chart.interval = max(60, int(settings.get("intervalMinutes", 30)) * 60)
        choices = {}
        for market in payload.get("markets") or []:
            key = market["marketKey"]
            label = market.get("marketLabel") or key
            if label in choices:
                label = f"{label} ({key})"
            choices[label] = key
        self._market_choices = choices
        self.market_box.configure(values=tuple(choices))
        if self._market_key not in choices.values():
            self.market_var.set(next(iter(choices), "暂无采集市场"))
            self._market_changed()
        else:
            self.market_var.set(next(label for label, key in choices.items() if key == self._market_key))
            self._query_catalog()
            if self._search_visible:
                self._query_search()
        self._metadata_loaded = True

    def _market_changed(self, event=None):
        key = self._market_choices.get(self.market_var.get())
        if key == self._market_key and self._metadata_loaded:
            return
        self._market_key, self._selected_id = key, None
        self._catalog_offset = self._history_offset = 0
        self._catalog_total = self._history_total = 0
        self._search_offset = self._search_total = 0
        self._favorite_state = None
        self._invalidate("catalog", "search", "favorite", "history", "history_page")
        self.catalog.delete(*self.catalog.get_children())
        self.search_results.delete(*self.search_results.get_children())
        self.history_table.delete(*self.history_table.get_children())
        self.chart.set_samples([])
        self.title_var.set("选择物品查看行情")
        self.stats_var.set("历史从启用采集后开始积累，最多保留 30 天。")
        self._update_favorite_button()
        self._update_pagers()
        self._query_catalog()
        if self._search_visible:
            self._query_search()

    def _query_catalog(self):
        store, key, offset = self.store, self._market_key or "", self._catalog_offset
        self._submit("catalog", lambda: store.favorites(key, offset=offset, limit=PAGE_SIZE))

    def _apply_catalog(self, payload):
        self.catalog.delete(*self.catalog.get_children())
        self._catalog_total = payload.get("total", 0)
        if self._catalog_offset and self._catalog_offset >= self._catalog_total:
            self._catalog_offset = max(0, (self._catalog_total - 1) // PAGE_SIZE * PAGE_SIZE)
            self._query_catalog()
            return
        for row in payload.get("items", []):
            self.catalog.insert("", "end", iid=str(row["itemId"]),
                                values=(row["itemId"], row.get("name") or f"物品 {row['itemId']}",
                                        self.money(row["price"]) if row.get("price") else "暂无行情"))
        children = self.catalog.get_children()
        if children:
            self._catalog_empty.grid_remove()
        else:
            self._catalog_empty.grid(row=1, column=0, padx=8, pady=30)
        if self._selected_id is not None and str(self._selected_id) in children:
            self.catalog.selection_set(str(self._selected_id))
        elif self._selected_id is None and children:
            self.catalog.selection_set(children[0])
            self._item_changed()
        self._update_pagers()

    def _item_changed(self, event=None):
        self._select_item(self.catalog)

    def _search_item_changed(self, event=None):
        self._select_item(self.search_results)

    def _select_item(self, tree):
        selection = tree.selection()
        if not selection:
            return
        item_id = int(selection[0])
        if item_id == self._selected_id:
            return
        self._selected_id = item_id
        self._history_needs_reset = True
        self._selected_name = str(tree.item(selection[0], "values")[1])
        self._favorite_state = None
        self._query_favorite()
        self._update_favorite_button()
        self._history_offset = self._history_total = 0
        self.title_var.set(f"{self._selected_name}  ·  {item_id}")
        self.stats_var.set("正在读取完整历史…" if self._market_key else "暂无所选市场行情；采集后可查看历史。")
        self.history_table.delete(*self.history_table.get_children())
        self.chart.set_samples([])
        self._query_history(reset=True)
        self._query_history_page()
        self._update_pagers()

    def _query_favorite(self):
        if self._selected_id is None:
            return
        store, item_id = self.store, self._selected_id
        self._submit("favorite", lambda: {"itemId": item_id, "favorite": store.is_favorite(item_id)})

    def _apply_favorite(self, payload):
        item_id = payload["itemId"]
        if item_id == self._selected_id and item_id not in self._favorite_pending:
            self._favorite_state = bool(payload["favorite"])
            self._update_favorite_button()

    def _update_favorite_button(self):
        self.favorite_var.set("★ 已收藏" if self._favorite_state else "☆ 收藏")
        enabled = (self._selected_id is not None and self._favorite_state is not None
                   and self._selected_id not in self._favorite_pending)
        self.favorite_button.state(["!disabled"] if enabled else ["disabled"])

    def _toggle_favorite(self):
        item_id = self._selected_id
        if item_id is None or self._favorite_state is None or item_id in self._favorite_pending:
            return
        store, name, enabled = self.store, self._selected_name, not self._favorite_state
        self._favorite_pending.add(item_id)
        self._invalidate("favorite")
        self._update_favorite_button()
        self._submit(f"favorite_write:{item_id}",
                     lambda: {"itemId": item_id, "favorite": store.set_favorite(item_id, name, enabled)["favorite"]},
                     finish_on_close=True)

    def _apply_favorite_write(self, payload):
        item_id = payload["itemId"]
        self._favorite_pending.discard(item_id)
        if item_id == self._selected_id:
            self._favorite_state = bool(payload["favorite"])
        self._update_favorite_button()
        self._query_catalog()
        self.feedback_var.set("已加入收藏。" if payload["favorite"] else "已移除收藏。")

    def _hide_search(self):
        self._search_visible = False
        self._search_panel.grid_remove()

    def _query_search(self):
        if not self._market_key:
            self._apply_search({"items": [], "total": 0})
            return
        store, key, query, offset = self.store, self._market_key, self._search_query, self._search_offset
        self._submit("search", lambda: store.search(key, query=query, offset=offset, limit=PAGE_SIZE))

    def _apply_search(self, payload):
        self.search_results.delete(*self.search_results.get_children())
        self._search_total = payload.get("total", 0)
        if self._search_offset and self._search_offset >= self._search_total:
            self._search_offset = max(0, (self._search_total - 1) // PAGE_SIZE * PAGE_SIZE)
            self._query_search()
            return
        for row in payload.get("items", []):
            self.search_results.insert("", "end", iid=str(row["itemId"]),
                                       values=(row["itemId"], row.get("name") or f"物品 {row['itemId']}",
                                               self.money(row["price"]) if row.get("price") else "暂无行情"))
        self._update_pagers()

    def _query_history(self, reset=False):
        if self._selected_id is None or not self._market_key:
            return
        store, key, item_id = self.store, self._market_key, self._selected_id
        reset = reset or self._history_needs_reset
        self._submit("history", lambda: {"rows": store.history(key, item_id), "reset": reset})

    def _apply_history(self, payload):
        self.chart.set_samples(payload["rows"], reset=payload["reset"])
        self._history_needs_reset = False
        samples = self.chart.samples
        if not samples:
            self.stats_var.set("暂无采样；历史从启用后积累，不会自动生成过去 30 天的数据。")
            return
        prices = [price for _, price in samples]
        self.stats_var.set(f"最近 {self.money(prices[-1])}　最低 {self.money(min(prices))}　最高 {self.money(max(prices))}　共 {len(samples):,} 次采样")

    def _query_history_page(self):
        if self._selected_id is None or not self._market_key:
            return
        store, key, item_id, offset = self.store, self._market_key, self._selected_id, self._history_offset
        self._submit("history_page", lambda: store.history_page(key, item_id, offset=offset, limit=HISTORY_PAGE_SIZE))

    def _apply_history_page(self, payload):
        self.history_table.delete(*self.history_table.get_children())
        self._history_total = payload.get("total", 0)
        if self._history_offset and self._history_offset >= self._history_total:
            self._history_offset = max(0, (self._history_total - 1) // HISTORY_PAGE_SIZE * HISTORY_PAGE_SIZE)
            self._query_history_page()
            return
        for index, row in enumerate(payload.get("items", [])):
            self.history_table.insert("", "end", iid=str(index), values=(date_text(row.get("at"), True),
                                                                        self.money(row["price"]) if row.get("price") else "—"))
        self._update_pagers()

    def _update_pagers(self):
        for offset, total, size, variable, previous, next_button in (
                (self._catalog_offset, self._catalog_total, PAGE_SIZE, self.catalog_page_var, self._catalog_prev, self._catalog_next),
                (self._search_offset, self._search_total, PAGE_SIZE, self.search_page_var, self._search_prev, self._search_next),
                (self._history_offset, self._history_total, HISTORY_PAGE_SIZE, self.history_page_var, self._history_prev, self._history_next)):
            variable.set(f"{offset // size + 1} / {max(1, math.ceil(total / size))}  ·  {total:,} 条")
            previous.state(["!disabled"] if offset else ["disabled"])
            next_button.state(["!disabled"] if offset + size < total else ["disabled"])

    def _catalog_page(self, direction):
        offset = self._catalog_offset + direction * PAGE_SIZE
        if 0 <= offset < self._catalog_total:
            self._catalog_offset = offset
            self._query_catalog()

    def _search_page(self, direction):
        offset = self._search_offset + direction * PAGE_SIZE
        if 0 <= offset < self._search_total:
            self._search_offset = offset
            self._query_search()

    def _history_page(self, direction):
        offset = self._history_offset + direction * HISTORY_PAGE_SIZE
        if 0 <= offset < self._history_total:
            self._history_offset = offset
            self._query_history_page()

    def _search_changed(self, event=None):
        if self._search_id is not None:
            self.after_cancel(self._search_id)
        self._search_id = self.after(300, self._search_now)

    def _search_now(self):
        if self._search_id is not None:
            self.after_cancel(self._search_id)
            self._search_id = None
        self._search_offset = 0
        self._search_query = self.search_var.get().strip()
        self._search_visible = True
        self._search_panel.grid(row=4, column=0, sticky="ew", pady=(0, 12))
        self._query_search()

    def _chart_options(self, event=None):
        self.chart.mode, self.chart.period = self.mode_var.get(), PERIODS[self.period_var.get()]
        self.chart.schedule_redraw()

    def _edit_settings(self):
        self._settings_edited = True
        self._settings_edits += 1

    def _save_settings(self):
        try:
            interval = int(self.interval_var.get().strip())
            if not 1 <= interval <= 10080:
                raise ValueError
        except ValueError:
            self.feedback_var.set("采集间隔请输入 1～10080 的整数分钟。")
            return
        enabled, edits = self.enabled_var.get(), self._settings_edits
        controller = self.controller
        self._settings_edited = True
        self._invalidate("metadata")
        def save():
            controller.configure_market(enabled, interval)
            return {"enabled": enabled, "intervalMinutes": interval, "edits": edits}
        self._submit("settings", save, finish_on_close=True)
        self.feedback_var.set("正在保存设置…")

    def _apply_settings(self, payload):
        self._settings_edited = (payload["edits"] != self._settings_edits
                                 or self.enabled_var.get() != payload["enabled"]
                                 or self.interval_var.get().strip() != str(payload["intervalMinutes"]))
        self.chart.interval = payload["intervalMinutes"] * 60
        self.chart.schedule_redraw()
        self.feedback_var.set("设置已保存；当前还有未保存的修改。" if self._settings_edited else
                              "设置已保存；采集时需保持拍卖行开启。")
        self.refresh_status()

    def _scan(self):
        try:
            self.controller.request_market_scan()
        except Exception as exc:
            self.feedback_var.set(f"暂不能开始采集（{type(exc).__name__}）；请检查助手状态和拍卖行。")
            return
        self.feedback_var.set("已请求采集；请保持游戏拍卖行开启。")
        self.refresh_status()

    def _stop(self):
        try:
            self.controller.cancel_market_scan()
        except Exception as exc:
            self.feedback_var.set(f"停止请求未完成（{type(exc).__name__}），请检查助手状态。")
            return
        self.feedback_var.set("已请求停止行情采集。")
        self.refresh_status()

    def _reload(self):
        self._load_metadata()
        self._query_favorite()
        self._query_history(reset=False)
        self._query_history_page()

    def refresh_status(self):
        if self._closed or not getattr(self, "_visible", True):
            return
        try:
            status = self.controller.market_status() or {}
        except Exception:
            self.status_var.set("暂时无法读取助手状态；采集时需要打开游戏拍卖行。")
            return
        state = status.get("state", status.get("status", "waiting"))
        messages = {"waiting": "等待助手连接；需要打开游戏拍卖行。", "disabled": "自动采集已关闭。",
                    "waiting_helper": "等待助手连接；需要打开游戏拍卖行。",
                    "waiting_ah": "游戏拍卖行未打开，等待打开后采集。",
                    "waiting_ui": "等待助手进入可查询状态。", "queued": "全市场采集请求正在等待执行。",
                    "transferring": "全市场采样正在传回助手，完整接收后入库。",
                    "ah_closed": "游戏拍卖行未打开，等待打开后采集。", "cooldown": "等待拍卖行查询冷却。",
                    "paused": "行情采集已暂停；继续助手或立即采集可恢复。", "scanning": "正在采集全市场挂单…",
                    "stopped": "行情采集已停止；保留轮次暂停后请先继续助手。",
                    "complete": "全市场采样已完整入库。", "error": "采集失败；上一份完整采样仍保留。"}
        message = status.get("message") or messages.get(state, "等待下一次采集；请保持游戏拍卖行开启。")
        progress = status.get("progress") or {}
        if state == "transferring" and progress.get("totalPages"):
            message += f"  第 {progress.get('page', 0)} / {progress.get('totalPages', '—')} 页，{progress.get('rows', 0):,} 条挂单"
        captured_at = timestamp(status.get("lastCapture"))
        if captured_at is not None:
            message += f"  |  最近完整入库 {date_text(captured_at)}"
        scheduled = (status.get("enabled", True) and state not in
                     ("queued", "scanning", "transferring", "releasing", "saving", "stopped", "disabled", "paused"))
        due_at = timestamp(status.get("nextDue"))
        due_text = date_text(due_at) if due_at is not None and due_at > time.time() else "—"
        if scheduled and due_text != "—":
            label = "重试" if state in ("error", "cooldown") else "下次"
            message += f"  |  {label} {due_text}"
        elif scheduled and captured_at is None:
            message += "  |  等待首次采集"
        if self.status_var.get() != message:
            self.status_var.set(message)
        active = state in ("queued", "scanning", "transferring", "releasing", "saving")
        cancellable = state in ("queued", "scanning", "transferring", "cooldown", "waiting", "waiting_helper", "waiting_ah", "waiting_ui", "saving")
        self.stop_button.state(["!disabled"] if cancellable else ["disabled"])
        self.scan_button.state(["disabled"] if active else ["!disabled"])
        revision = status.get("revision", status.get("lastCapture"))
        if revision != self._revision:
            self._revision = revision
            self._reload()

    def _poll(self):
        self._poll_id = None
        if self._closed:
            return
        for _ in range(8):
            try:
                key, generation, payload, error = self._reader.results.get_nowait()
            except queue.Empty:
                break
            self._accept_result(key, generation, payload, error)
        self._poll_id = self.after(60, self._poll)

    def _accept_result(self, key, generation, payload, error):
        if generation != self._generations.get(key):
            return
        if not self._visible and key != "settings" and not key.startswith("favorite_write:"):
            self._deferred_results[key] = generation, payload, error
            return
        if key == "settings":
            self._load_metadata()
        if error:
            if key == "settings":
                self.feedback_var.set(f"设置未保存（{error}），请稍后重试。")
            elif key.startswith("favorite_write:"):
                item_id = int(key.partition(":")[2])
                self._favorite_pending.discard(item_id)
                if item_id == self._selected_id:
                    self._favorite_state = None
                    self._query_favorite()
                self._update_favorite_button()
                self.feedback_var.set(f"收藏未保存（{error}）；请稍后重试。")
            else:
                self.feedback_var.set(f"读取行情失败（{error}）；现有显示保留，可点击刷新重试。")
            return
        getattr(self, f"_apply_{key.partition(':')[0]}")(payload)

    def close(self):
        if self._closed:
            return
        self._closed = True
        for identifier in (self._poll_id, self._search_id):
            if identifier is not None:
                self.after_cancel(identifier)
        self._poll_id = self._search_id = None
        self.chart.close()
        self._deferred_queries.clear()
        self._deferred_results.clear()
        self._reader.close()

    @property
    def reader_alive(self):
        """The app may defer final store shutdown until an in-flight read has exited."""
        return self._reader.thread.is_alive()

    def destroy(self):
        self.close()
        super().destroy()
