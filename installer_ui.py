"""Small modal installer; filesystem discovery and installation stay off Tk's thread."""
from dataclasses import replace
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import addon_installer as installer


class InstallerDialog:
    def __init__(self, app):
        self.app = app
        self.busy = False
        self.clients = []
        self.results = queue.Queue()
        self.window = tk.Toplevel(app.root)
        self.window.title("安装 / 启用和平插件")
        self.window.geometry("680x310")
        self.window.minsize(520, 310)
        self.window.transient(app.root)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        frame = ttk.Frame(self.window, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="请先退出魔兽客户端，再安装或更新插件。", font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w")
        ttk.Label(frame, text="只安装无限版的“和平”；保留其他插件、账号设置和交易历史。", wraplength=620).pack(anchor="w", pady=8)
        self.choice = ttk.Combobox(frame, state="readonly")
        self.choice.pack(fill="x", pady=8)
        bar = ttk.Frame(frame)
        bar.pack(fill="x")
        self.discover_button = ttk.Button(bar, text="重新查找", command=self.discover)
        self.discover_button.pack(side="left")
        self.browse_button = ttk.Button(bar, text="选择游戏目录…", command=self.browse)
        self.browse_button.pack(side="left", padx=8)
        self.install_button = ttk.Button(bar, text="安装并启用", command=self.install)
        self.install_button.pack(side="right")
        self.status = tk.StringVar(value="正在查找无限客户端…")
        self.note = ttk.Label(frame, textvariable=self.status, wraplength=620)
        self.note.pack(anchor="w", fill="x", pady=16)
        frame.bind("<Configure>", lambda e: self.note.configure(wraplength=max(300, e.width - 36)))
        self.window.grab_set()
        self.discover()

    def close(self):
        if self.busy:
            self.status.set("正在处理，请等待完成后关闭。")
            return
        self.window.destroy()
        self.app._installer_dialog = None

    def _work(self, operation, function):
        if self.busy:
            return
        self.busy = True
        for control in (self.discover_button, self.browse_button, self.install_button):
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
        index = self.choice.current()
        if not 0 <= index < len(self.clients):
            self.status.set("请先选择一个已核验的无限客户端。")
            return
        self.selected = self.clients[index]
        self.status.set("正在备份、安装并启用插件…")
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
        for control in (self.discover_button, self.browse_button, self.install_button):
            control.configure(state="normal")
        self.choice.configure(state="readonly")
        if isinstance(result, Exception):
            self.status.set(str(result) if isinstance(result, installer.InstallerError)
                            else "操作未完成。请检查目录权限或关闭游戏后重试。")
            return
        if operation in {"discover", "inspect"}:
            self.clients = result
            self.choice.configure(values=[str(client.root) for client in result])
            self.choice.set("")
            if len(result) == 1:
                self.choice.current(0)
                self.status.set("已找到无限客户端，点击“安装并启用”。")
            else:
                self.status.set("找到多个客户端，请选择需要安装的一个。" if result else
                                "未自动找到。请点击“选择游戏目录”，选择无限版 _forever_ 文件夹。")
            return
        try:
            config = replace(self.app.read_config(), game_exe=str(self.selected.executable))
            self.app.core.save_config(self.app.config_path, config)
            self.app.config = config
            self.app.driver.update_config(config)
        except (ValueError, OSError):
            self.status.set("插件已安装，但助手未能保存游戏路径。请检查助手目录写入权限后重新安装。")
            return
        self.status.set(result.message)
        self.app.status.set("插件安装完成。启动游戏并登录角色后，可先查价核对。")
        messagebox.showinfo("插件安装完成", result.message, parent=self.window)
