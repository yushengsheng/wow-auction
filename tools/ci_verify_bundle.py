"""Verify the downloaded-style ZIP on the clean build runner, without contacting a game."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import zipfile
from tools.build_release import BUNDLE_DIRECTORY, PORTABLE_LAUNCHER, VERSION, validate_bundle_members
from wow_auction import APP_VERSION


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    task = root / "测试文件夹" / "ci"
    archive = root / "发布" / f"WoWAuctionAssist-{VERSION}-windows-x64.zip"
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert archive.with_suffix(".zip.sha256").read_text().split()[0] == digest
    setup = root / "发布" / f"WoWAuctionAssist-{VERSION}-setup-x64.exe"
    payload = setup.read_bytes()
    assert payload.startswith(b"MZ") and archive.read_bytes() in payload
    assert setup.with_suffix(".exe.sha256").read_text().split()[0] == hashlib.sha256(payload).hexdigest()
    destination = task / "中文 空格解压"
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.testzip() is None
        validate_bundle_members(bundle.namelist())
        bundle.extractall(destination)
    app = destination / BUNDLE_DIRECTORY
    assert (app / "启动助手.vbs").read_text(encoding="ascii") == PORTABLE_LAUNCHER
    metadata = json.loads((app / "BUILD_INFO.json").read_text())
    assert metadata["version"] == VERSION == APP_VERSION
    assert metadata["commit"] == os.environ["GITHUB_SHA"]
    assert metadata["run_id"] == os.environ["GITHUB_RUN_ID"]
    assert metadata["builder"] == "GitHub Actions"
    env = dict(os.environ, PATH=str(Path(os.environ["SystemRoot"]) / "System32"))
    for name in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "TCL_LIBRARY", "TK_LIBRARY"):
        env.pop(name, None)
    report_path = task / "bundle-check.json"
    completed = subprocess.run([str(app / "WoWAuctionAssist.exe"), "--self-check", str(report_path)],
                               env=env, cwd=task, timeout=45)
    assert completed.returncode == 0
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["ok"] and report["frozen"] and report["addon"]
    report.update(sha256=digest, provenance=metadata, no_user_data=True)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("Installer payload, ZIP and offline runtime verification passed")
