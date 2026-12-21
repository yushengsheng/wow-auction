"""Choose a single archive on Tk's thread. The desktop owns all file I/O."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk


def transfer_button(parent, command):
    button = ttk.Menubutton(parent, text="资料管理", padding=(8, 6))
    menu = tk.Menu(button, tearoff=False)
    menu.add_command(label="导出资料…", command=lambda: command("export"))
    menu.add_command(label="导入资料…", command=lambda: command("import"))
    button.configure(menu=menu)
    return button


def choose_transfer_file(parent, action):
    options = dict(parent=parent, filetypes=(("魔兽拍卖助手资料", "*.zip"),), defaultextension=".zip")
    if action == "export":
        filename = filedialog.asksaveasfilename(
            title="导出已保存的资料（完成后助手会重新打开）",
            initialfile=f"魔兽拍卖助手资料-{datetime.now():%Y%m%d-%H%M%S}.zip", **options)
    elif action == "import":
        filename = filedialog.askopenfilename(title="选择要导入的资料包", **options)
        if filename and not messagebox.askyesno(
                "确认覆盖资料",
                f"将用「{Path(filename).name}」覆盖本机全部有效业务资料，包括设置、规则、账本和行情等，"
                "不另留备份。运行缓存和游戏路径不会随包导入。\n\n导入后助手会重新打开。确定继续吗？",
                parent=parent, icon="warning", default="no"):
            return None
    else:
        raise ValueError("未知的资料操作")
    return Path(filename) if filename else None
