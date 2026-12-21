"""Guardian settings draft and action controls."""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from wow_auction.game_health import MAX_AUCTION_TIMEOUT_MINUTES
from wow_auction.ui.status_style import update_control


class GuardianSettingsDialog:
    def __init__(self, parent):
        self.parent = parent
        self._jump_range = ("150", "210")
        self._editing_controls = []
        self._test_buttons = ()
        self._restart_button = None
        self.window = None

    def show(self, config, *, on_save, on_test, on_restart, editing_blocked, bridge_error):
        if self.window is not None and self.window.winfo_exists():
            self.window.lift()
            return False
        self._editing_controls.clear()
        dialog = self.window = tk.Toplevel(self.parent)
        dialog.title("守护设置")
        dialog.transient(self.parent)
        dialog.resizable(False, False)
        content = ttk.Frame(dialog, padding=(20, 12))
        content.pack(fill="both", expand=True)
        ttk.Label(content, text="守护设置", style="Title.TLabel").pack(anchor="w")

        processing = ttk.LabelFrame(content, text="逐物品处理", padding=(10, 8))
        processing.pack(fill="x", pady=(8, 0))
        item_min, item_max = self._interval_fields(processing, "处理间隔 / 秒", "item",
            (config.item_interval_min, config.item_interval_max))
        ttk.Label(processing, text="每个物品处理完成后随机等待；相同数值为固定间隔。\n范围1～86400秒，默认1～3秒，与轻跳间隔独立。",
            style="Muted.TLabel", wraplength=430).pack(anchor="w", pady=(6, 0))

        recovery = ttk.LabelFrame(content, text="自动恢复", padding=(10, 8))
        recovery.pack(fill="x", pady=(10, 0))
        draft_auto = tk.BooleanVar(dialog, value=config.auto_reentry)
        auto_control = ttk.Checkbutton(recovery, text="自动返回拍卖行", variable=draft_auto)
        auto_control.grid(row=0, column=0, sticky="w")
        self._editing_controls.append(auto_control)
        auction_fields = ttk.Frame(recovery)
        auction_fields.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(auction_fields, text="未检测到拍卖行界面").pack(side="left")
        draft_auction = tk.StringVar(dialog, value=str(config.auction_timeout_minutes))
        auction_control = ttk.Spinbox(auction_fields, name="auction_timeout_minutes", textvariable=draft_auction,
                                      from_=1, to=MAX_AUCTION_TIMEOUT_MINUTES, width=5)
        auction_control.pack(side="left", padx=6)
        self._editing_controls.append(auction_control)
        ttk.Label(auction_fields, text="分钟后重启游戏").pack(side="left")
        ttk.Label(auction_fields, text=f"（1～{MAX_AUCTION_TIMEOUT_MINUTES}）", style="Muted.TLabel").pack(side="left")
        ttk.Label(recovery, text="仅在运行时守护，暂停或结束后停止。使用邮箱期间不计入拍卖行超时。重启后继续原轮次。",
            style="Muted.TLabel", wraplength=430).grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))

        jumping = ttk.LabelFrame(content, text="空格跳动", padding=(10, 8))
        jumping.pack(fill="x", pady=(10, 0))
        draft_jump = tk.BooleanVar(dialog, value=bool(config.jump_interval))
        jump_control = ttk.Checkbutton(jumping, text="启用空格跳动", variable=draft_jump)
        jump_control.pack(anchor="w")
        self._editing_controls.append(jump_control)
        jump_min, jump_max = self._interval_fields(jumping, "轻跳间隔 / 秒", "jump",
            (config.jump_interval, config.jump_interval_max) if config.jump_interval else self._jump_range,
            pady=(6, 0))

        restart = ttk.LabelFrame(content, text="每日重启", padding=(10, 8))
        restart.pack(fill="x", pady=(10, 0))
        draft_daily = tk.BooleanVar(dialog, value=config.daily_restart)
        daily_control = ttk.Checkbutton(restart, text="启用每日重启", variable=draft_daily)
        daily_control.pack(anchor="w")
        self._editing_controls.append(daily_control)
        time_fields = ttk.Frame(restart)
        time_fields.pack(anchor="w", pady=(6, 0))
        ttk.Label(time_fields, text="每天").pack(side="left", padx=(0, 8))
        hour, minute = config.daily_restart_time.split(":")
        draft_hour = tk.StringVar(dialog, value=hour)
        draft_minute = tk.StringVar(dialog, value=minute)
        for label, variable, name, maximum in (("时", draft_hour, "restart_hour", 23),
                                                ("分", draft_minute, "restart_minute", 59)):
            control = ttk.Spinbox(time_fields, name=name, textvariable=variable,
                values=tuple(f"{value:02d}" for value in range(maximum + 1)), width=3, wrap=True)
            control.pack(side="left")
            ttk.Label(time_fields, text=label).pack(side="left", padx=(4, 8))
            self._editing_controls.append(control)
        ttk.Label(time_fields, text="（北京时间）", style="Muted.TLabel").pack(side="left")
        ttk.Label(content, text="暂停、结束和F12优先；运行中只可查看设置。\n保存后生效，测试使用已保存设置。",
            style="Muted.TLabel", wraplength=450).pack(anchor="w", pady=(12, 10))

        def save():
            if editing_blocked():
                return
            # Retain the entered endpoints when the saved configuration turns jumping off.
            self._jump_range = (jump_min.get(), jump_max.get())
            minimum, maximum = (value.strip() for value in self._jump_range) if draft_jump.get() else (0, 0)
            values = {
                "jump_interval": minimum,
                "jump_interval_max": maximum,
                "auto_reentry": draft_auto.get(),
                "auction_timeout_minutes": draft_auction.get().strip(),
                "daily_restart": draft_daily.get(),
                "daily_restart_time": f"{draft_hour.get().strip()}:{draft_minute.get().strip()}",
                "item_interval_min": item_min.get().strip(),
                "item_interval_max": item_max.get().strip(),
            }
            try:
                if on_save(values) is not False:
                    self.close()
            except (ValueError, bridge_error, OSError) as exc:
                messagebox.showerror("保存或应用失败", str(exc), parent=dialog)

        def test(*, restart=False):
            self.close()
            on_test(restart=restart)

        def restart_running():
            self.close()
            on_restart()

        reentry_test = ttk.Button(recovery, text="测试恢复", command=test)
        reentry_test.grid(row=0, column=1, sticky="e", padx=(16, 0))
        recovery.columnconfigure(0, weight=1)
        tests = ttk.Frame(content)
        tests.pack(fill="x")
        test_button = ttk.Button(tests, text="测试完整重启（不交易）", command=lambda: test(restart=True))
        test_button.pack(side="left")
        self._restart_button = ttk.Button(tests, text="立即重启并继续原轮次", command=restart_running)
        self._restart_button.pack(side="right", padx=(8, 0))
        self._test_buttons = (reentry_test, test_button)
        buttons = ttk.Frame(content)
        buttons.pack(fill="x", pady=(8, 0))
        save_button = ttk.Button(buttons, text="保存设置", style="Accent.TButton", command=save)
        save_button.pack(side="right")
        self._editing_controls.append(save_button)
        ttk.Button(buttons, text="取消", command=self.close).pack(side="right", padx=(0, 8))
        dialog.protocol("WM_DELETE_WINDOW", self.close)
        dialog.bind("<Escape>", lambda event: self.close())
        dialog.update_idletasks()
        x = max(0, self.parent.winfo_rootx() + (self.parent.winfo_width() - dialog.winfo_reqwidth()) // 2)
        y = max(0, self.parent.winfo_rooty() + (self.parent.winfo_height() - dialog.winfo_reqheight()) // 2)
        dialog.geometry(f"+{x}+{y}")
        dialog.grab_set()
        return True

    def _interval_fields(self, parent, caption, prefix, values, *, pady=(0, 0)):
        row = ttk.Frame(parent)
        row.pack(anchor="w", pady=pady)
        ttk.Label(row, text=caption).pack(side="left", padx=(0, 10))
        variables = []
        for label, name, value in zip(("最短", "最长"), ("min", "max"), values):
            ttk.Label(row, text=label).pack(side="left")
            variable = tk.StringVar(self.window, value=str(value))
            control = ttk.Entry(row, name=f"{prefix}_{name}", textvariable=variable, width=5)
            control.pack(side="left", padx=(4, 8))
            self._editing_controls.append(control)
            variables.append(variable)
        return variables

    def update_controls(self, *, locked, paused, can_restart):
        if self.window is None:
            return
        for control in self._editing_controls:
            update_control(control, disabled=locked)
        for button in self._test_buttons:
            update_control(button, disabled=locked or paused)
        update_control(self._restart_button, disabled=not can_restart)

    def close(self):
        dialog = self.window
        if dialog is None:
            return
        self.window = None
        self._editing_controls.clear()
        self._test_buttons = ()
        self._restart_button = None
        if dialog.winfo_exists():
            dialog.grab_release()
            dialog.destroy()
