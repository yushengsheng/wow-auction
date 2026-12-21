"""Coordinate the running GUI with the installer. No external command or path is accepted."""
import ctypes
from ctypes import wintypes
import os

from wow_auction.validation import ValidationError


class UpgradeEvents:
    """The installer checks the exact executable path before opening these PID-scoped events."""
    def __init__(self, app):
        api = self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        api.CreateEventW.restype = wintypes.HANDLE
        api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        api.WaitForSingleObject.restype = wintypes.DWORD
        api.SetEvent.argtypes = api.CloseHandle.argtypes = [wintypes.HANDLE]
        self.app, self.handles, self.pending = app, {}, False
        for key in ("request", "ready", "refused"):
            handle = api.CreateEventW(None, False, False, f"Local\\WoWAuctionAssist.v1.{os.getpid()}.{key}")
            if not handle:
                self.close()
                raise ValidationError("无法初始化安装程序的安全退出通知")
            self.handles[key] = handle
        app.root.after(300, self.poll)

    def poll(self):
        if not self.pending and self.api.WaitForSingleObject(self.handles["request"], 0) == 0:
            self.pending = True
            self.app.request_upgrade_close()
        if self.pending and self.app.upgrade_refused:
            self.api.SetEvent(self.handles["refused"])
            self.pending = False
        if not self.app._closed:
            self.app.root.after(300, self.poll)

    def close(self):
        if self.pending:
            self.api.SetEvent(self.handles["ready" if self.app.upgrade_ready else "refused"])
        for handle in self.handles.values():
            self.api.CloseHandle(handle)
        self.handles.clear()


def transfer_after_close(directory, request):
    """All readers and writers have closed. The controller lock remains held."""
    from concurrent.futures import ThreadPoolExecutor
    import tkinter as tk
    from tkinter import messagebox, ttk
    from wow_auction.data_transfer import TransferError, export_data, import_data

    window = tk.Tk()
    window.title("资料管理")
    window.resizable(False, False)
    action, path = request or (None, None)
    label = "导出" if action == "export" else "导入"
    ttk.Label(window, text=f"正在{label}资料，请稍候…", padding=(24, 16)).pack()
    progress = ttk.Progressbar(window, mode="indeterminate")
    progress.pack(fill="x", padx=24, pady=(0, 16))
    progress.start()
    window.protocol("WM_DELETE_WINDOW", lambda: None)

    safe_to_reopen = False

    def run():
        if request is None:
            raise TransferError("未确认任务安全结束，未导入或导出资料。")
        if action == "export":
            export_data(directory, path)
        elif action == "import":
            import_data(directory, path)
        else:
            raise TransferError("未知的资料操作")

    def finish():
        nonlocal safe_to_reopen
        if not job.done():
            window.after(100, finish)
            return
        progress.stop()
        try:
            job.result()
            safe_to_reopen = True
            messagebox.showinfo("资料管理", f"资料{label}成功，助手将重新打开。", parent=window)
        except (TransferError, OSError) as exc:
            safe_to_reopen = getattr(exc, "safe_to_reopen", False)
            messagebox.showerror("资料操作未完成", str(exc), parent=window)
        except Exception:
            messagebox.showerror("资料操作未完成", "资料处理遇到未知错误，请先检查资料目录。", parent=window)
        finally:
            window.destroy()

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="data-transfer") as worker:
        job = worker.submit(run)
        window.after(100, finish)
        window.mainloop()
    return safe_to_reopen
