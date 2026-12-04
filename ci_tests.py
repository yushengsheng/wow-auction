"""CI fails if Lua/Tk regressions silently skip; permission-only symlink skips are allowed."""
import json
import os
from pathlib import Path
import sys
import unittest


if __name__ == "__main__":
    if not Path(os.environ.get("WAA_LUA_DLL", "missing-lua.dll")).is_file():
        raise RuntimeError("A real Lua 5.1 DLL is required in CI")
    if not os.environ.get("WAA_UI_TEST_ROOT"):
        raise RuntimeError("Isolated Tk regression is required in CI")
    suite = unittest.defaultTestLoader.discover(str(Path(__file__).parent), pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    skipped = [{"test": test.id(), "reason": reason} for test, reason in result.skipped]
    unexpected = [entry for entry in skipped if not (entry["test"].startswith("test_addon_installer.")
                                                   and "link" in entry["reason"].lower())]
    report = {"tests": result.testsRun, "failures": len(result.failures), "errors": len(result.errors),
              "skipped": skipped, "ok": result.wasSuccessful() and not unexpected}
    Path("测试文件夹/ci/test-results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    sys.exit(0 if report["ok"] else 1)
