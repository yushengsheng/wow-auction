"""Small modal installer; filesystem discovery and installation stay off Tk's thread."""
from dataclasses import replace
from pathlib import Path
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import wow_auction.addon_installer as installer


class InstallerDialog:
    def __init__(self, app):
        self.app = app
        self.busy = False
        self.clients = []
        self._installed_result = None
        self._installed_executable = None
        self._closed = False
        self._fit_after = None
        self.results = queue.Queue()
        self.window = tk.Toplevel(app.root)
        self.window.title("安装 / 启用和平插件")
        self.window.geometry("680x310")
        self.window.minsize(520, 310)
        self.window.transient(app.root)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        frame = ttk.Frame(self.window, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="游戏运行中也可安装或更新插件文件。", font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w")
        ttk.Label(frame, text="运行中安装后按提示启用并重载界面；游戏关闭时自动写入启用设置。只安装无限版“和平”，保留其他插件和已有数据。", wraplength=620).pack(anchor="w", pady=8)
        self.choice = ttk.Combobox(frame, state="readonly")
        self.choice.pack(fill="x", pady=8)
        bar = ttk.Frame(frame)
        bar.pack(fill="x")
        self.discover_button = ttk.Button(bar, text="重新查找", command=self.discover)
        self.discover_button.pack(side="left")
        self.browse_button = ttk.Button(bar, text="选择游戏目录…", command=self.browse)
        self.browse_button.pack(side="left", padx=8)
        self.install_button = ttk.Button(bar, text="安装 / 更新", command=self.install)
        self.install_button.pack(side="right")
        self.retry_button = ttk.Button(bar, text="重试助手配置", command=self.retry_config)
        self.status = tk.StringVar(value="正在查找无限客户端…")
        self.note = ttk.Label(frame, textvariable=self.status, wraplength=620)
        self.note.pack(anchor="w", fill="x", pady=16)
        frame.bind("<Configure>", self._layout_changed)
        self._status_trace = self.status.trace_add("write", self._schedule_fit)
        self.window.bind("<Destroy>", self._stop_layout, add="+")
        self.window.grab_set()
        self.discover()

    def _layout_changed(self, event):
        wrap = max(300, event.width - 36)
        if int(self.note.cget("wraplength")) != wrap:
            self.note.configure(wraplength=wrap)
        self._schedule_fit()

    def _schedule_fit(self, *args):
        if not self._closed and self._fit_after is None:
            self._fit_after = self.window.after_idle(self._fit_height)

    def _fit_height(self):
        try:
            if self._closed:
                return
            # Keep the pending token while Tk settles geometry, coalescing its
            # Configure events instead of recursively scheduling more fits.
            self.window.update_idletasks()
            if self._closed:
                return
            height = min(self.window.winfo_reqheight(), max(310, self.window.winfo_screenheight() - 80))
            if height > self.window.winfo_height():
                self.window.geometry(f"{self.window.winfo_width()}x{height}")
        except tk.TclError:
            pass
        finally:
            self._fit_after = None

    def _stop_layout(self, event=None):
        if self._closed or (event is not None and event.widget is not self.window):
            return
        self._closed = True
        if self._fit_after is not None:
            self.window.after_cancel(self._fit_after)
            self._fit_after = None
        self.status.trace_remove("write", self._status_trace)

    def close(self):
        if self.busy:
            self.status.set("正在处理，请等待完成后关闭。")
            return
        self._stop_layout()
        self.window.destroy()
        self.app._installer_dialog = None

    def _work(self, operation, function):
        if self.busy:
            return
        self.busy = True
        for control in (self.discover_button, self.browse_button, self.install_button, self.retry_button):
            control.configure(state="disabled")
        self.choice.configure(state="disabled")
        def run():
            try:
                result = function()
            except Exception as exc:
                result = exc
            self.results.put((operation, result))
        # Do not exit the process halfway through backup/replace/rollback.
        threading.Thread(target=run, name="addon-installer", daemon=False).start()
        self.window.after(100, self._poll)

    def discover(self):
        self.status.set("正在查找无限客户端…")
        self._work("discover", lambda: installer.discover_clients(hints=(self.app.config.game_exe,)))

    def browse(self):
        path = filedialog.askdirectory(title="选择无限客户端 _forever_ 目录", parent=self.window)
        if path:
            self.status.set("正在核验客户端版本…")
            self._work("inspect", lambda: [installer.inspect_client(Path(path))])

    def install(self):
        if self.busy:
            return
        index = self.choice.current()
        if not 0 <= index < len(self.clients):
            self.status.set("请先选择一个已核验的无限客户端。")
            return
        self.selected = self.clients[index]
        if getattr(sys, "frozen", False):
            from wow_auction.windows_access import requires_admin, is_elevated, ValidationError
            root = self.selected.root
            try:
                protected = requires_admin(root) or requires_admin(root / "Interface" / "AddOns")
            except ValidationError as exc:
                self.status.set(str(exc))
                return
            if protected and not is_elevated():
                if messagebox.askyesno("申请管理员权限", "游戏目录需要管理员权限。是否退出并以管理员身份重新打开助手？"
                                       "\n重开后请再次点击安装插件。", parent=self.window, default=messagebox.NO):
                    self.app.admin_restart = True
                    self.app.close()
                    if not self.app._closed:
                        self.app.admin_restart = False
                return
        self._installed_result = self._installed_executable = None
        self.retry_button.pack_forget()
        self.status.set("正在备份并安装插件；将按游戏状态处理启用设置…")
        self._work("install", lambda: installer.install_addon(self.selected,
            source_dir=self.app.core.RESOURCE_ROOT / "addon" / "WoWAuctionAssist",
            backup_root=self.app.core.ROOT / "备份" / "插件安装"))

    def _poll(self):
        try:
            operation, result = self.results.get_nowait()
        except queue.Empty:
            self.window.after(100, self._poll)
            return
        self.busy = False
        for control in (self.discover_button, self.browse_button, self.install_button, self.retry_button):
            control.configure(state="normal")
        self.choice.configure(state="readonly")
        if isinstance(result, Exception):
            stage = {"discover": "查找客户端", "inspect": "核验客户端", "install": "安装插件"}.get(operation, "操作")
            message = self._error_message(stage, result)
            self.status.set(message)
            messagebox.showerror(stage + "未完成", message, parent=self.window)
            return
        if operation in {"discover", "inspect"}:
            self.clients = result
            self.choice.configure(values=[str(client.root) for client in result])
            self.choice.set("")
            if len(result) == 1:
                self.choice.current(0)
                self.status.set("已找到无限客户端，点击“安装 / 更新”。")
            else:
                self.status.set("找到多个客户端，请选择需要安装的一个。" if result else
                                "未自动找到。请点击“选择游戏目录”，选择无限版 _forever_ 文件夹。")
            return
        self._installed_result = result
        self._installed_executable = self.selected.executable
        self.retry_config()

    @staticmethod
    def _error_message(stage, error):
        if isinstance(error, installer.InstallerError):
            return stage + "未完成：" + str(error)
        return f"{stage}未完成（{type(error).__name__}）。请保留此提示以便定位。"

    def retry_config(self):
        if self.busy or self._installed_result is None:
            return
        result = self._installed_result
        deferred = getattr(result, "activation_deferred", False)
        title = "插件文件安装完成" if deferred else "插件安装完成"
        warning = ""
        try:
            # Only persist the selected path; unfinished form edits stay in the UI.
            config = replace(self.app.config, game_exe=str(self._installed_executable))
            self.app.core.save_config(self.app.config_path, config)
            self.app.config = config
        except Exception as exc:
            warning = self._error_message("保存助手游戏路径", exc)
        if not warning:
            try:
                self.app.driver.update_config(config)
            except Exception as exc:
                warning = self._error_message("应用助手配置", exc)
        if warning:
            message = (result.message + "\n\n" + warning
                       + " 插件文件已安装，无需重复安装；可点击“重试助手配置”。")
            self.status.set(message)
            self.app.status.set(title + "；助手配置待重试。" + ("尚未自动启用插件。" if deferred else ""))
            self.retry_button.pack(side="right", padx=8)
            messagebox.showwarning(title, message, parent=self.window)
            return
        self._installed_result = self._installed_executable = None
        self.retry_button.pack_forget()
        self.status.set(result.message)
        self.app.status.set(title + ("；请按提示启用插件并重载界面。" if deferred else "；可按提示进入游戏后查价核对。"))
        messagebox.showinfo(title, result.message, parent=self.window)
