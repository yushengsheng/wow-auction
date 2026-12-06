"""Distribution checks; optional connection verification never sends game input."""
import json
import hashlib
from pathlib import Path
import platform
import sqlite3
import sys


def run_self_check(report_path):
    result = {"ok": False, "version": "", "python": platform.python_version(),
              "frozen": bool(getattr(sys, "frozen", False)), "bits": 64 if sys.maxsize > 2**32 else 32}
    root = None
    try:
        import tkinter as tk
        import desktop
        result["version"] = desktop.APP_VERSION
        import app_ui
        import addon_installer
        import accounting, market_history, memory_bridge, winbridge, trade_log, chart_view
        root = tk.Tk()
        root.withdraw()
        root.update_idletasks()
        result["tk"] = root.tk.call("info", "patchlevel")
        with sqlite3.connect(":memory:") as connection:
            result["sqlite"] = connection.execute("select sqlite_version()").fetchone()[0]
        assert hashlib.sha256(b"abc").hexdigest() == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        assert "%23" in Path("offline # check.sqlite3").resolve().as_uri()
        result.update(sha256=True, file_uri=True)
        source = desktop.RESOURCE_ROOT / "addon" / "WoWAuctionAssist"
        toc = (source / "WoWAuctionAssist.toc").read_text(encoding="utf-8-sig")
        assert "## Interface: 16001" in toc and "## Version: " + desktop.APP_VERSION in toc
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


def run_connection_check(report_path, game_exe=None):
    """Exercise the real cold connection without saved addresses or private output."""
    from desktop import Freshness, parse_snapshot
    from winbridge import BridgeError, WindowsBridge, find_game_exe

    result = {"ok": False, "frozen": bool(getattr(sys, "frozen", False)),
              "input_sent": False, "cache_used": False}
    bridge = None
    try:
        bridge = WindowsBridge(game_exe or find_game_exe(), use_cache=False)

        def reject_input(*args):
            raise BridgeError("只读连接检测禁止发送游戏输入")

        bridge._post = reject_input
        bridge.assert_ready()
        freshness = Freshness()
        samples = []
        for _ in range(3):
            value = parse_snapshot(bridge.read_snapshot())
            freshness.accept(value)
            samples.append(dict(bridge.last_read_stats))
        result.update(ok=True, verified_frames=len(samples), read_stats=samples,
                      addon_version=value["telemetry"].get("uiVersion", "unknown"),
                      addon_update_required=value["telemetry"].get("tradeSafetyVersion", 0) != 1,
                      key_mode=value["telemetry"].get("keys", {}).get("mode", "unknown"))
    except Exception as exc:
        result["error"] = type(exc).__name__
    finally:
        if bridge is not None:
            try:
                bridge.close()
            except Exception as exc:
                result.update(ok=False, close_error=type(exc).__name__)
    Path(report_path).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if result["ok"] else 1
