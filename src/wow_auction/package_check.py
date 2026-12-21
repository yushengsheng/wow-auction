"""Distribution checks; optional connection verification never sends game input."""
from contextlib import closing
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
        import wow_auction.desktop as desktop
        result["version"] = desktop.APP_VERSION
        import wow_auction.ui.app_ui as app_ui
        import wow_auction.addon_installer as addon_installer
        from wow_auction import data_transfer, release_session, windows_access
        from wow_auction.bridge import memory_bridge, winbridge
        from wow_auction.storage import accounting, market_history, trade_log
        from wow_auction.ui import chart_view
        root = tk.Tk()
        root.withdraw()
        root.update_idletasks()
        result["tk"] = root.tk.call("info", "patchlevel")
        with closing(sqlite3.connect(":memory:")) as connection:
            result["sqlite"] = connection.execute("select sqlite_version()").fetchone()[0]
        if (hashlib.sha256(b"abc").hexdigest() != "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
                or "%23" not in Path("offline # check.sqlite3").resolve().as_uri()):
            raise RuntimeError("运行库自检失败")
        result.update(sha256=True, file_uri=True)
        addon = addon_installer.ADDON_NAME
        source = desktop.RESOURCE_ROOT / "addon" / addon
        toc = (source / (addon + ".toc")).read_text(encoding="utf-8-sig")
        load_files = addon_installer.addon_load_files(toc)
        headers = set(toc.splitlines())
        before_main = load_files[:load_files.index(addon + ".lua")]
        if (f"## Interface: {addon_installer.INTERFACE_VERSION}" not in headers
                or f"## Version: {desktop.APP_VERSION}" not in headers
                or addon_installer.ADDON_MODULES.keys() - set(before_main)
                or any((source / filename).stat().st_size <= 1000 for filename in load_files if filename.endswith(".lua"))):
            raise RuntimeError("插件版本、模块内容或加载次序无效")
        expected_root = (Path(sys.executable).resolve().parent / "data" if result["frozen"]
                         else Path(__file__).resolve().parents[2])
        if desktop.ROOT != expected_root:
            raise RuntimeError("数据目录自检失败")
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
    from wow_auction.bridge.winbridge import BridgeError, SnapshotUnavailable, WindowsBridge, resolve_game_exe
    from wow_auction.protocol import Freshness, parse_snapshot

    result = {"ok": False, "frozen": bool(getattr(sys, "frozen", False)),
              "input_sent": False, "cache_used": False, "initial_retries": 0}
    bridge = None
    try:
        bridge = WindowsBridge(game_exe or resolve_game_exe(), use_cache=False)

        def reject_input(*args):
            raise BridgeError("只读连接检测禁止发送游戏输入")

        bridge._post = reject_input
        bridge.assert_ready()
        freshness = Freshness()
        samples = []
        while len(samples) < 3:
            try:
                text = bridge.read_snapshot()
            except SnapshotUnavailable:
                # Allow one cold discovery retry. All three samples must still be consecutive.
                if samples or result["initial_retries"]:
                    raise
                result["initial_retries"] = 1
                bridge.delay(.25)
                bridge.assert_ready()
                continue
            value = parse_snapshot(text)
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
