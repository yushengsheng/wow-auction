"""CI fails if Lua/Tk regressions silently skip; permission-only symlink skips are allowed."""
import gc
import json
import os
from pathlib import Path
import sys
import unittest


class SuiteResult(unittest.TextTestResult):
    _module = None

    def startTest(self, test):
        module = type(test).__module__
        if module != self._module:
            # Reclaim destroyed Tk fixtures on the runner thread before the
            # next module can trigger their finalizers inside a worker.
            gc.collect()
            self._module = module
        super().startTest(test)


if __name__ == "__main__":
    if not Path(os.environ.get("WAA_LUA_DLL", "missing-lua.dll")).is_file():
        raise RuntimeError("A real Lua 5.1 DLL is required in CI")
    if not os.environ.get("WAA_UI_TEST_ROOT"):
        raise RuntimeError("Isolated Tk regression is required in CI")
    root = Path(__file__).resolve().parents[1]
    suite = unittest.defaultTestLoader.discover(str(root / "tests"), pattern="test_*.py", top_level_dir=str(root))
    result = unittest.TextTestRunner(verbosity=2, resultclass=SuiteResult).run(suite)
    skipped = [{"test": test.id(), "reason": reason} for test, reason in result.skipped]
    unexpected = [entry for entry in skipped if not (entry["test"].startswith("tests.test_addon_installer.")
                                                   and "link" in entry["reason"].lower())]
    report = {"tests": result.testsRun, "failures": len(result.failures), "errors": len(result.errors),
              "skipped": skipped, "ok": result.wasSuccessful() and not unexpected}
    Path("测试文件夹/ci/test-results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    sys.exit(0 if report["ok"] else 1)
