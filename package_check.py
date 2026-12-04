"""Offline distribution check. Never creates a controller or connects to WoW."""
import json
from pathlib import Path
import platform
import sqlite3
import sys


def run_self_check(report_path):
    result = {"ok": False, "version": "0.6.0", "python": platform.python_version(),
              "frozen": bool(getattr(sys, "frozen", False)), "bits": 64 if sys.maxsize > 2**32 else 32}
    root = None
    try:
        import tkinter as tk
        import desktop
        import app_ui
        import addon_installer
        import accounting, market_history, memory_bridge, winbridge, trade_log, chart_view
        root = tk.Tk()
        root.withdraw()
        root.update_idletasks()
        result["tk"] = root.tk.call("info", "patchlevel")
        with sqlite3.connect(":memory:") as connection:
            result["sqlite"] = connection.execute("select sqlite_version()").fetchone()[0]
        source = desktop.RESOURCE_ROOT / "addon" / "WoWAuctionAssist"
        toc = (source / "WoWAuctionAssist.toc").read_text(encoding="utf-8-sig")
        assert "## Interface: 16001" in toc and "## Version: 0.6.0" in toc
        assert (source / "WoWAuctionAssist.lua").stat().st_size > 1000
        assert desktop.ROOT == (Path(sys.executable).resolve().parent if result["frozen"] else Path(__file__).resolve().parent)
        result.update(ok=True, addon=True, portable_data_path=True)
    except Exception as exc:
        result["error"] = type(exc).__name__
    finally:
        if root is not None:
            root.destroy()
    Path(report_path).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if result["ok"] else 1
