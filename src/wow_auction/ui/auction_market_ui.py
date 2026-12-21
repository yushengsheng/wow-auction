"""Independent auction dashboard; importing it never starts Tk or the game."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import datetime
import math
import queue
import time
import tkinter as tk
from tkinter import ttk

from wow_auction.ui.chart_view import ChartInteraction, ChartViewport
from wow_auction.ui.background import BackgroundReader as _Reader
from wow_auction.ui.status_style import ERROR, PAUSED, RUNNING, WAITING


PERIODS = {"自动": None, "30 分钟": 1800, "1 小时": 3600, "4 小时": 14400, "1 天": 86400}
PAGE_SIZE = 30
HISTORY_PAGE_SIZE = 50
MAX_CACHED_CANDLE_PERIODS = 4
BOARDS = {"favorites": "收藏", "volatility": "波动榜", "gainers": "涨幅榜", "losers": "跌幅榜", "quantity": "数量榜", "blocked": "屏蔽"}
BOARD_WINDOWS = {"30 分钟": 1800, "1 小时": 3600, "4 小时": 14400, "8 小时": 28800, "24 小时": 86400}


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
    span = max(1, end - start)
    for sample in samples:
        column = int((sample[0] - start) * width / span)
        group = groups.get(column)
        if group is None:
            groups[column] = [sample, sample, sample, sample]
        else:
            if sample[1] < group[1][1]:
                group[1] = sample
            if sample[1] > group[2][1]:
                group[2] = sample
            group[3] = sample
    result = []
    for group in groups.values():
        result.extend(sorted(set(group)))
    return result


def _line_segments(visible, start, end, width, interval):
    """Split at missing observations before reducing each continuous line."""
    gap = max(60, interval * 2.5)
    first = 0
    for index in range(1, len(visible)):
        if visible[index][0] - visible[index - 1][0] > gap:
            yield reduce_line(visible[first:index], start, end, width)
            first = index
    if visible:
        yield reduce_line(visible[first:] if first else visible, start, end, width)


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

    def set_samples(self, rows, reset=True, *, immediate=False):
        self._set_samples(normalise_samples(rows), reset, immediate=immediate)

    def _set_samples(self, samples, reset=True, *, immediate=False):
        self.samples = samples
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
        if immediate:
            if self._redraw_id is not None:
                self.after_cancel(self._redraw_id)
                self._redraw_id = None
            self.redraw()
        else:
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
        if self._bars:
            values = [p for bar in visible_bars for p in (bar["low"], bar["high"])]
        else:
            segments = list(_line_segments(visible, start, end, max(1, int(right - left)), self.interval))
            # Reduction retains the actual extrema, so the axis uses the same points as the line.
            values = [price for points in segments for _, price in points]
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
            for points in segments:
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
        self._reading = {}
        self._catalog_view, self._search_view = (None, "favorites", 3600, 0), (None, "", 0)
        self._board, self._board_window, self._board_width = "favorites", 3600, None
        self._display_detail, self._display_history_offset = None, 0
        self._poll_id, self._search_id = None, None
        self._market_key, self._market_choices, self._selected_id = None, {}, None
        self._catalog_offset = self._history_offset = 0
        self._catalog_total = self._history_total = 0
        self._search_offset = self._search_total = 0
        self._search_query, self._search_visible = "", False
        self._favorite_state, self._favorite_pending = None, set()
        self._blocked_pending, self._context_item = set(), None
        self._selected_name, self._revision, self._metadata_loaded = "", None, False
        self._history_needs_reset = True
        self._narrow_filters = self._narrow_chart = None
        self.enabled_var = tk.BooleanVar(self, value=True)
        self.interval_var = tk.StringVar(self, value="30")
        self.market_var, self.search_var = tk.StringVar(self), tk.StringVar(self)
        self.status_var = tk.StringVar(self, value="等待助手连接；采集时需要打开游戏拍卖行。")
        self.query_var = tk.StringVar(self)
        self.feedback_var = tk.StringVar(self)
        self.title_var = tk.StringVar(self, value="选择物品查看行情")
        self.stats_var = tk.StringVar(self, value="历史从启用采集后开始积累，最多保留 30 天。")
        self.catalog_page_var, self.history_page_var = tk.StringVar(self), tk.StringVar(self)
        self.board_var = tk.StringVar(self, value="favorites")
        self.board_window_var = tk.StringVar(self, value="1 小时")
        self.board_source_var = tk.StringVar(self, value="尚未载入榜单。")
        self.board_note_var = tk.StringVar(self, value="至少两个不同时间的采样才计算涨跌与振幅；旧采样数量未知时显示 —。")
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
        ttk.Label(toolbar, text="行情助手", font=("Microsoft YaHei UI", 16, "bold")).pack(side="left", padx=(0, 20))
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
        self._status_label = ttk.Label(status, textvariable=self.status_var, foreground=WAITING, wraplength=1050)
        self._status_label.pack(anchor="w")
        self._query_label = ttk.Label(status, textvariable=self.query_var, foreground=RUNNING, wraplength=1050)
        self.query_var.trace_add("write", self._query_changed)
        self._feedback_label = ttk.Label(status, textvariable=self.feedback_var, foreground=WAITING, wraplength=1050)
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
        self.search_results.bind("<Button-3>", lambda event: self._show_item_menu(event, self.search_results))
        self._search_prev, self._search_next = self._pager(search_panel, 2, self.search_page_var, self._search_page)
        body = ttk.Frame(content)
        body.grid(row=5, column=0, sticky="nsew")
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        catalog = self._board_panel = ttk.Frame(body, width=440)
        catalog.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        catalog.grid_propagate(False)
        catalog.rowconfigure(3, weight=1)
        catalog.columnconfigure(0, weight=1)
        board_tabs = ttk.Frame(catalog)
        board_tabs.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        self.board_buttons = {}
        for column, (key, label) in enumerate(BOARDS.items()):
            board_tabs.columnconfigure(column, weight=1, uniform="market-boards")
            button = ttk.Radiobutton(board_tabs, text=label, variable=self.board_var, value=key,
                                     style="Toolbutton", command=self._board_changed)
            button.grid(row=0, column=column, sticky="ew")
            self.board_buttons[key] = button
        board_controls = ttk.Frame(catalog)
        board_controls.grid(row=1, column=0, sticky="ew", pady=(0, 5))
        ttk.Label(board_controls, text="统计周期").pack(side="left", padx=(0, 6))
        self.board_window_box = ttk.Combobox(board_controls, textvariable=self.board_window_var,
            values=tuple(BOARD_WINDOWS), state="readonly", width=9)
        self.board_window_box.pack(side="left")
        self.board_window_box.bind("<<ComboboxSelected>>", self._board_changed)
        self._board_source_label = ttk.Label(catalog, textvariable=self.board_source_var, foreground="#687386", wraplength=380)
        self._board_source_label.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        self.catalog = self._table(catalog, (("id", "ID", 52), ("name", "游戏名称", 112),
            ("price", "挂价", 88), ("change", "涨跌%", 62), ("quantity", "在售数量", 66)), 12)
        self.catalog.master.grid(row=3, column=0, sticky="nsew")
        horizontal = ttk.Scrollbar(self.catalog.master, orient="horizontal", command=self.catalog.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.catalog.configure(xscrollcommand=horizontal.set)
        self.catalog.bind("<Configure>", self._fit_catalog_columns)
        self._catalog_empty = ttk.Label(catalog, text="暂无收藏\n先搜索物品，再点击 ☆ 收藏。", foreground="#687386", justify="center")
        self.catalog.bind("<<TreeviewSelect>>", self._item_changed)
        self.catalog.bind("<Button-3>", lambda event: self._show_item_menu(event, self.catalog))
        self._context_menu = tk.Menu(self, tearoff=False)
        self._context_menu.add_command(label="收藏", state="disabled")
        self._context_menu.add_command(label="屏蔽", state="disabled")
        self._board_note_label = ttk.Label(catalog, textvariable=self.board_note_var, foreground="#687386", wraplength=380)
        self._board_note_label.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        self._catalog_prev, self._catalog_next = self._pager(catalog, 5, self.catalog_page_var, self._catalog_page)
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
        message = self.feedback_var.get()
        if message:
            color = (ERROR if any(word in message for word in ("失败", "未保存", "未完成", "暂不能", "请输入")) else
                     PAUSED if "停止" in message else RUNNING if message.startswith(("正在", "已")) or "已保存" in message else WAITING)
            self._feedback_label.configure(foreground=color)
            self._feedback_label.pack(anchor="w")
        else:
            self._feedback_label.pack_forget()

    def _query_changed(self, *args):
        if self.query_var.get():
            self._query_label.pack(anchor="w", after=self._status_label)
        else:
            self._query_label.pack_forget()

    def _resize_content(self, event=None):
        width = max(1, self._scroll_canvas.winfo_width())
        board_width = max(300, min(440, int(width * .44)))
        if board_width != self._board_width:
            self._board_width = board_width
            self._board_panel.configure(width=board_width)
            self._board_source_label.configure(wraplength=board_width - 12)
            self._board_note_label.configure(wraplength=board_width - 12)
            self._catalog_empty.configure(wraplength=board_width - 20)
        detail_width = max(220, width - board_width - 12)
        self._layout_controls(width, detail_width)
        height = max(self._scroll_canvas.winfo_height(), self._content.winfo_reqheight())
        self._scroll_canvas.itemconfigure(self._content_window, width=width, height=height)
        self._scroll_canvas.configure(scrollregion=(0, 0, width, height))

    def _fit_catalog_columns(self, event=None):
        available = event.width if event is not None else self.catalog.winfo_width()
        widths = {"id": 52, "price": 88, "change": 62, "quantity": 66}
        font = ttk.Style(self).lookup("Treeview", "font") or "TkDefaultFont"
        for key in widths:
            values = {self.catalog.set(item, key) for item in self.catalog.get_children()}
            widths[key] = max(widths[key], max((int(self.tk.call("font", "measure", font, value)) + 12
                                               for value in values), default=0))
        widths["name"] = max(76, available - 4 - sum(widths.values()))
        for key, width in widths.items():
            self.catalog.column(key, width=width, stretch=False)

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
        self._query_label.configure(wraplength=max(200, width - 8))
        self._status_label.configure(wraplength=max(200, width - 8))
        self._item_title.configure(wraplength=max(100, detail_width - 110))
        self._stats_label.configure(wraplength=detail_width)
        self._chart_hint.configure(wraplength=detail_width)

    @staticmethod
    def _table(parent, columns, height):
        frame = ttk.Frame(parent)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        ttk.Style(parent).map("Market.Treeview", background=[("selected", "#dbeafe")],
                              foreground=[("selected", "#172033")])
        tree = ttk.Treeview(frame, columns=tuple(c[0] for c in columns), show="headings", height=height,
                            selectmode="browse", style="Market.Treeview")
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
        if key in {"metadata", "catalog", "search", "history", "history_page"}:
            self._reading[key] = generation
            self.query_var.set("正在读取行情；新数据准备好前保留现有内容。")
            self._update_pagers()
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
            self._dismiss_item_menu()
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
            self._reading.pop(key, None)

    def _finish_read(self, key, generation):
        if self._reading.get(key) == generation:
            self._reading.pop(key)
        self._update_pagers()
        if not self._reading:
            self.query_var.set("")

    def _restore_page_offset(self, key):
        market = self._market_key or ""
        if key == "catalog" and self._catalog_view[:3] == (market, self._board, self._board_window):
            self._catalog_offset = self._catalog_view[3]
        elif key == "search" and self._search_view[:2] == (market, self._search_query):
            self._search_offset = self._search_view[2]
        elif key in {"history", "history_page"} and self._display_detail == (market, self._selected_id):
            self._history_offset = self._display_history_offset

    def _load_metadata(self):
        store = self.store
        def read():
            markets, settings = store.markets, store.settings
            return {"markets": markets() if callable(markets) else markets,
                    "settings": settings() if callable(settings) else settings}
        self._submit("metadata", read)

    def _apply_metadata(self, payload):
        if not isinstance(payload, dict) or not isinstance(payload.get("markets"), list) or not isinstance(payload.get("settings"), dict):
            raise ValueError("incomplete market metadata")
        settings = payload["settings"]
        interval = max(60, int(settings.get("intervalMinutes", 30)) * 60)
        choices = {}
        for market in payload["markets"]:
            key = market["marketKey"]
            label = market.get("marketLabel") or key
            if label in choices:
                label = f"{label} ({key})"
            choices[label] = key
        if not self._settings_edited:
            self.enabled_var.set(settings.get("enabled", True))
            self.interval_var.set(str(settings.get("intervalMinutes", 30)))
        self.chart.interval = interval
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
        self._search_offset = 0
        self._favorite_state = None
        self._dismiss_item_menu()
        self._invalidate("catalog", "search", "favorite", "history", "history_page")
        self._update_favorite_button()
        self._update_pagers()
        self._query_catalog()
        if self._search_visible:
            self._query_search()

    def _query_catalog(self):
        store = self.store
        identity = (self._market_key or "", self._board, self._board_window, self._catalog_offset)
        key, board, window, offset = identity
        def read():
            leaderboard = getattr(store, "leaderboard", None)
            if board == "blocked":
                page = store.blocked_items(key, offset=offset, limit=PAGE_SIZE)
                page = {**page, "items": [{**row, "quantity": None, "changePct": None,
                    "volatilityPct": None, "sampleCount": 0} for row in page["items"]],
                    "asOf": None, "board": board, "marketKey": key, "windowSeconds": window, "quantityKnown": False}
            elif callable(leaderboard):
                page = leaderboard(key, board=board, window_seconds=window, offset=offset, limit=PAGE_SIZE)
            elif board == "favorites":
                page = store.favorites(key, offset=offset, limit=PAGE_SIZE)
                page = {**page, "items": [{**row, "quantity": None, "changePct": None,
                    "volatilityPct": None, "sampleCount": 0} for row in page["items"]],
                    "asOf": None, "board": board, "marketKey": key, "windowSeconds": window, "quantityKnown": False}
            else:
                raise ValueError("market board data is unavailable")
            return {"identity": identity, "page": page}
        self._submit("catalog", read)

    def _board_changed(self, event=None):
        board, window = self.board_var.get(), BOARD_WINDOWS.get(self.board_window_var.get())
        if board not in BOARDS or window is None or (board, window) == (self._board, self._board_window):
            return
        self._board, self._board_window, self._catalog_offset = board, window, 0
        self._dismiss_item_menu()
        self._query_catalog()

    @staticmethod
    def _board_percent(value, volatility=False):
        if value is None:
            return "—"
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("invalid market percentage")
        return f"{value:.2f}%" if volatility else f"{value:+.2f}%"

    def _prepare_page(self, payload, offset, size, *, history=False):
        if (not isinstance(payload, dict) or not isinstance(payload.get("items"), list)
                or type(payload.get("total")) is not int or payload["total"] < 0
                or len(payload["items"]) != min(size, max(0, payload["total"] - offset))):
            raise ValueError("incomplete market page")
        rows, seen = [], set()
        for index, row in enumerate(payload["items"]):
            if not isinstance(row, dict):
                raise ValueError("invalid market row")
            if history:
                iid = str(index)
                values = (date_text(row.get("at"), True), self.money(row["price"]) if row.get("price") else "—")
            else:
                item_id = row["itemId"]
                if type(item_id) is not int or item_id <= 0 or item_id in seen:
                    raise ValueError("invalid item identity")
                seen.add(item_id)
                iid = str(item_id)
                values = (item_id, row.get("name") or f"物品 {item_id}",
                          self.money(row["price"]) if row.get("price") else "暂无行情")
            rows.append((iid, values))
        return rows, payload["total"]

    @staticmethod
    def _replace_rows(tree, rows):
        children = tree.get_children()
        if children:
            tree.delete(*children)
        for iid, values in rows:
            tree.insert("", "end", iid=iid, values=values)

    def _apply_catalog(self, payload):
        identity = (self._market_key or "", self._board, self._board_window, self._catalog_offset)
        if payload["identity"] != identity:
            return False
        page = payload["page"]
        if (page.get("marketKey"), page.get("board"), page.get("windowSeconds")) != identity[:3]:
            return False
        if type(page.get("quantityKnown")) is not bool or "asOf" not in page:
            raise ValueError("incomplete market board")
        if page["asOf"] is not None and timestamp(page["asOf"]) is None:
            raise ValueError("invalid board capture time")
        rows, total = self._prepare_page(page, self._catalog_offset, PAGE_SIZE)
        if self._catalog_offset and self._catalog_offset >= total:
            self._catalog_offset = max(0, (total - 1) // PAGE_SIZE * PAGE_SIZE)
            self._query_catalog()
            return
        volatility = self._board == "volatility"
        prepared = []
        for (iid, values), row in zip(rows, page["items"]):
            if self._board not in {"favorites", "blocked"} and row.get("price") is None:
                values = (*values[:2], "—")
            quantity = row.get("quantity")
            if quantity is not None and (type(quantity) is not int or quantity < 0):
                raise ValueError("invalid listed quantity")
            samples = row.get("sampleCount")
            if type(samples) is not int or samples < 0:
                raise ValueError("invalid board sample count")
            change = self._board_percent(row.get("volatilityPct") if volatility else row.get("changePct"), volatility) if samples >= 2 else "—"
            prepared.append((iid, (*values, change, "—" if quantity is None else f"{quantity:,}")))
        window_label = next(label for label, seconds in BOARD_WINDOWS.items() if seconds == self._board_window)
        market_label = next((label for label, key in self._market_choices.items() if key == self._market_key), "暂无市场")
        source = f"当前显示：{market_label} · {BOARDS[self._board]} · {window_label}\n截止最新完整采集：{date_text(page['asOf'], True) if page['asOf'] is not None else '尚无记录'}"
        note = "至少两个不同时间的有效采样才计算涨跌和振幅；在售数量取最新完整采集。"
        if not page["quantityKnown"]:
            note += "旧数量未知，显示 —；数量榜需完成一次新版采集。"
        if self._board == "blocked":
            source = "屏蔽物品 · 所有市场共享\n右键物品可取消屏蔽。"
            note = "屏蔽仅隐藏各排行榜中的物品，保留收藏和采样历史。"
        else:
            note += "各榜单最多显示前 1000 项，可翻页查看。"
        self._replace_rows(self.catalog, prepared)
        self._fit_catalog_columns()
        self._catalog_total, self._catalog_view = total, payload["identity"]
        self.catalog.heading("change", text="振幅%" if volatility else "涨跌%")
        self.board_source_var.set(source)
        self.board_note_var.set(note)
        children = self.catalog.get_children()
        if children:
            self._catalog_empty.grid_remove()
        else:
            empty = ("暂无收藏\n先搜索物品，再点击 ☆ 收藏。" if self._board == "favorites" else
                     "暂无屏蔽物品\n右键物品可选择屏蔽。" if self._board == "blocked" else
                     "暂无可用数量\n请使用新版插件完成一次新采集。" if self._board == "quantity" and not page["quantityKnown"] else
                     "最新完整采集暂无在售物品。" if self._board == "quantity" else
                     "暂无可比较的采样\n至少需要两个不同时间的有效价格。")
            self._catalog_empty.configure(text=empty)
            self._catalog_empty.grid(row=3, column=0, padx=8, pady=30)
        if self._selected_id is not None and str(self._selected_id) in children:
            self.catalog.selection_set(str(self._selected_id))
        elif self._selected_id is None and children:
            self.catalog.selection_set(children[0])
            self._item_changed()
        elif self._selected_id is None:
            self.chart.set_samples([], immediate=True)
            self._replace_rows(self.history_table, [])
            self._history_total = self._display_history_offset = 0
            self._display_detail = (self._market_key or "", None)
            self.title_var.set("选择物品查看行情")
            self.stats_var.set("历史从启用采集后开始积累，最多保留 30 天。")
        self._update_pagers()

    def _item_changed(self, event=None):
        self._select_item(self.catalog)

    def _search_item_changed(self, event=None):
        self._select_item(self.search_results)

    def _select_item(self, tree):
        selection = tree.selection()
        if not selection:
            return
        view = self._catalog_view if tree is self.catalog else self._search_view
        if (view[0] != (self._market_key or "") or tree is self.catalog
                and view != (self._market_key or "", self._board, self._board_window, self._catalog_offset)):
            self.query_var.set("正在切换行情来源；新数据准备好前保留现有内容。")
            return
        item_id = int(selection[0])
        if item_id == self._selected_id:
            return
        self._dismiss_item_menu()
        self._selected_id = item_id
        self._history_needs_reset = True
        self._selected_name = str(tree.item(selection[0], "values")[1])
        self._favorite_state = None
        self._query_favorite()
        self._update_favorite_button()
        self._history_offset = 0
        self._query_history(reset=True)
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
        if self._display_detail != (self._market_key or "", self._selected_id):
            self.favorite_button.state(["disabled"])
            return
        self.favorite_var.set("★ 已收藏" if self._favorite_state else "☆ 收藏")
        enabled = (self._selected_id is not None and self._favorite_state is not None
                   and self._selected_id not in self._favorite_pending)
        self.favorite_button.state(["!disabled"] if enabled else ["disabled"])

    def _toggle_favorite(self):
        item_id = self._selected_id
        if (item_id is None or self._favorite_state is None or item_id in self._favorite_pending
                or self._display_detail != (self._market_key or "", item_id)):
            return
        self._set_favorite(item_id, self._selected_name, not self._favorite_state)

    def _set_favorite(self, item_id, name, enabled):
        if item_id in self._favorite_pending:
            return
        store = self.store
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
        self._refresh_item_menu(item_id)
        self.feedback_var.set("已加入收藏。" if payload["favorite"] else "已移除收藏。")

    def _dismiss_item_menu(self):
        self._context_item = None
        self._invalidate("context")
        self._context_menu.unpost()

    def _show_item_menu(self, event, tree):
        iid = tree.identify_row(event.y)
        if not iid:
            return
        tree.selection_set(iid)
        tree.focus(iid)
        tree.see(iid)
        tree.focus_set()
        self._select_item(tree)
        if self._selected_id != int(iid):
            return
        self._context_item = (int(iid), str(tree.item(iid, "values")[1]))
        self._refresh_item_menu(int(iid))
        try:
            self._context_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._context_menu.grab_release()
        return "break"

    def _refresh_item_menu(self, item_id):
        if self._context_item is None or self._context_item[0] != item_id:
            return
        self._context_menu.entryconfigure(0, label="正在读取收藏…", state="disabled")
        self._context_menu.entryconfigure(1, label="正在读取屏蔽…", state="disabled")
        store, identity = self.store, self._context_item
        def read():
            blocked = getattr(store, "is_blocked", None)
            return {"identity": identity, "favorite": store.is_favorite(item_id),
                    "blocked": blocked(item_id) if callable(blocked) else None}
        self._submit("context", read)

    def _apply_context(self, payload):
        if payload["identity"] != self._context_item:
            return False
        item_id, name = self._context_item
        favorite, blocked = payload["favorite"], payload["blocked"]
        self._context_menu.entryconfigure(0, label="取消收藏" if favorite else "收藏",
            state="disabled" if item_id in self._favorite_pending else "normal",
            command=lambda: self._set_favorite(item_id, name, not favorite))
        self._context_menu.entryconfigure(1, label="取消屏蔽" if blocked else "屏蔽",
            state="disabled" if blocked is None or item_id in self._blocked_pending else "normal",
            command=lambda: self._set_blocked(item_id, name, not blocked))

    def _set_blocked(self, item_id, name, enabled):
        if item_id in self._blocked_pending:
            return
        store = self.store
        self._blocked_pending.add(item_id)
        self._invalidate("context")
        self._context_menu.entryconfigure(1, state="disabled")
        self._submit(f"blocked_write:{item_id}", lambda: store.set_blocked(item_id, name, enabled),
                     finish_on_close=True)

    def _apply_blocked_write(self, payload):
        item_id = payload["itemId"]
        self._blocked_pending.discard(item_id)
        self._query_catalog()
        self._refresh_item_menu(item_id)
        self.feedback_var.set("已屏蔽物品；收藏和历史保留。" if payload["blocked"] else "已取消屏蔽。")

    def _hide_search(self):
        self._search_visible = False
        self._search_panel.grid_remove()

    def _query_search(self):
        if not self._market_key:
            self._invalidate("search")
            self._apply_search({"identity": ("", self._search_query, self._search_offset), "page": {"items": [], "total": 0}})
            return
        store, key, query, offset = self.store, self._market_key, self._search_query, self._search_offset
        self._submit("search", lambda: {"identity": (key, query, offset),
            "page": store.search(key, query=query, offset=offset, limit=PAGE_SIZE)})

    def _apply_search(self, payload):
        if payload["identity"] != (self._market_key or "", self._search_query, self._search_offset):
            return False
        rows, total = self._prepare_page(payload["page"], self._search_offset, PAGE_SIZE)
        if self._search_offset and self._search_offset >= total:
            self._search_offset = max(0, (total - 1) // PAGE_SIZE * PAGE_SIZE)
            self._query_search()
            return
        self._replace_rows(self.search_results, rows)
        self._search_total, self._search_view = total, payload["identity"]
        self._update_pagers()

    def _query_history(self, reset=False):
        if self._selected_id is None:
            return
        store, key, item_id, offset = self.store, self._market_key or "", self._selected_id, self._history_offset
        reset = reset or self._history_needs_reset
        name = self._selected_name
        self._invalidate("history_page")

        def read():
            rows = store.history(key, item_id) if key else []
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ValueError("incomplete market history")
            samples = normalise_samples(rows)
            prices = [price for _, price in samples]
            return {"identity": (key, item_id, offset), "name": name, "samples": samples,
                    "low": min(prices, default=None), "high": max(prices, default=None),
                    "page": {"items": rows[offset:offset + HISTORY_PAGE_SIZE], "total": len(rows)},
                    "reset": reset}

        self._submit("history", read)

    def _apply_history(self, payload):
        if payload["identity"] != (self._market_key or "", self._selected_id, self._history_offset):
            return False
        rows, total = self._prepare_page(payload["page"], self._history_offset, HISTORY_PAGE_SIZE, history=True)
        if self._history_offset and self._history_offset >= total:
            self._history_offset = max(0, (total - 1) // HISTORY_PAGE_SIZE * HISTORY_PAGE_SIZE)
            self._query_history(reset=payload["reset"])
            return
        samples = payload["samples"]
        if not samples:
            stats = ("暂无采样；历史从启用后积累，不会自动生成过去 30 天的数据。" if self._market_key
                     else "暂无所选市场行情；采集后可查看历史。")
        else:
            stats = (f"最近 {self.money(samples[-1][1])}　最低 {self.money(payload['low'])}　"
                     f"最高 {self.money(payload['high'])}　共 {len(samples):,} 次采样")
        title = f"{payload['name']}  ·  {self._selected_id}"
        self.chart._set_samples(samples, reset=payload["reset"], immediate=True)
        self._replace_rows(self.history_table, rows)
        self.title_var.set(title)
        self.stats_var.set(stats)
        self._display_detail = (self._market_key or "", self._selected_id)
        self._history_total, self._display_history_offset = total, self._history_offset
        self._history_needs_reset = False
        self._update_favorite_button()
        self._update_pagers()

    def _query_history_page(self):
        if self._selected_id is None or not self._market_key or "history" in self._reading:
            return
        store, key, item_id, offset = self.store, self._market_key, self._selected_id, self._history_offset
        self._submit("history_page", lambda: {"identity": (key, item_id, offset),
            "page": store.history_page(key, item_id, offset=offset, limit=HISTORY_PAGE_SIZE)})

    def _apply_history_page(self, payload):
        if (payload["identity"] != (self._market_key, self._selected_id, self._history_offset)
                or self._display_detail != (self._market_key, self._selected_id)):
            return False
        rows, total = self._prepare_page(payload["page"], self._history_offset, HISTORY_PAGE_SIZE, history=True)
        if self._history_offset and self._history_offset >= total:
            self._history_offset = max(0, (total - 1) // HISTORY_PAGE_SIZE * HISTORY_PAGE_SIZE)
            self._query_history_page()
            return
        self._replace_rows(self.history_table, rows)
        self._history_total, self._display_history_offset = total, self._history_offset
        self._update_pagers()

    def _update_pagers(self):
        for key, offset, total, size, variable, previous, next_button in (
                ("catalog", self._catalog_view[3], self._catalog_total, PAGE_SIZE, self.catalog_page_var, self._catalog_prev, self._catalog_next),
                ("search", self._search_view[2], self._search_total, PAGE_SIZE, self.search_page_var, self._search_prev, self._search_next),
                ("history_page", self._display_history_offset, self._history_total, HISTORY_PAGE_SIZE, self.history_page_var, self._history_prev, self._history_next)):
            variable.set(f"{offset // size + 1} / {max(1, math.ceil(total / size))}  ·  {total:,} 条")
            busy = key in self._reading or key == "history_page" and ("history" in self._reading
                or self._display_detail != (self._market_key or "", self._selected_id))
            if key == "catalog" and self._catalog_view[:3] != (self._market_key or "", self._board, self._board_window):
                busy = True
            previous.state(["!disabled"] if offset and not busy else ["disabled"])
            next_button.state(["!disabled"] if offset + size < total and not busy else ["disabled"])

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
        self.feedback_var.set("已请求采集；进度和结果见上方状态。")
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

    def refresh_status(self):
        if self._closed or not getattr(self, "_visible", True):
            return
        try:
            status = self.controller.market_status() or {}
        except Exception:
            self.status_var.set("暂时无法读取助手状态；采集时需要打开游戏拍卖行。")
            if hasattr(self, "_status_label"):
                self._status_label.configure(foreground=ERROR)
            return
        state = status.get("state", status.get("status", "waiting"))
        if state == "idle" and not status.get("enabled", True):
            state = "disabled"
        messages = {"waiting": "等待助手连接；需要打开游戏拍卖行。", "disabled": "自动采集已关闭。",
                    "waiting_helper": "等待助手连接；需要打开游戏拍卖行。",
                    "waiting_ah": "游戏拍卖行未打开，等待打开后采集。",
                    "queued": "全市场采集请求正在等待执行。",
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
        if hasattr(self, "_status_label"):
            color = (ERROR if state == "error" else PAUSED if state in {"paused", "stopped", "disabled"} else
                     RUNNING if state in {"scanning", "transferring", "releasing", "saving", "complete"} else WAITING)
            self._status_label.configure(foreground=color)
        active = state in ("queued", "scanning", "transferring", "releasing", "saving")
        cancellable = state in ("queued", "scanning", "transferring", "cooldown", "waiting", "waiting_helper", "waiting_ah", "saving")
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
        if self._closed or generation != self._generations.get(key):
            return
        if not self._visible and key != "settings" and not key.startswith(("favorite_write:", "blocked_write:")):
            self._deferred_results[key] = generation, payload, error
            return
        if key == "settings":
            self._load_metadata()
        if error:
            self._restore_page_offset(key)
            self._finish_read(key, generation)
            if key == "settings":
                self.feedback_var.set(f"设置未保存（{error}），请稍后重试。")
            elif key.startswith("favorite_write:"):
                item_id = int(key.partition(":")[2])
                self._favorite_pending.discard(item_id)
                if item_id == self._selected_id:
                    self._favorite_state = None
                    self._query_favorite()
                self._update_favorite_button()
                self._refresh_item_menu(item_id)
                self.feedback_var.set(f"收藏未保存（{error}）；请稍后重试。")
            elif key.startswith("blocked_write:"):
                item_id = int(key.partition(":")[2])
                self._blocked_pending.discard(item_id)
                self._refresh_item_menu(item_id)
                self.feedback_var.set(f"屏蔽未保存（{error}）；请稍后重试。")
            elif key == "context":
                self.feedback_var.set(f"读取物品菜单失败（{error}）；请重新右键重试。")
            else:
                self.feedback_var.set(f"读取行情失败（{error}）；现有显示保留，可点击刷新重试。")
            return
        try:
            if getattr(self, f"_apply_{key.partition(':')[0]}")(payload) is False:
                return
        except Exception as exc:
            self._restore_page_offset(key)
            self.feedback_var.set(f"读取行情失败（{type(exc).__name__}）；现有显示保留，可点击刷新重试。")
        self._finish_read(key, generation)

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
