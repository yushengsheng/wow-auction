"""Verify the downloaded-style ZIP on the clean build runner, without contacting a game."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import zipfile
from build_release import VERSION
from desktop import APP_VERSION


if __name__ == "__main__":
    root = Path(__file__).resolve().parent
    task = root / "测试文件夹" / "ci"
    archive = root / "发布" / f"WoWAuctionAssist-{VERSION}-windows-x64.zip"
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert archive.with_suffix(".zip.sha256").read_text().split()[0] == digest
    destination = task / "中文 空格解压"
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.testzip() is None
        for member in bundle.infolist():
            path = Path(member.filename)
            assert not path.is_absolute() and ".." not in path.parts
            assert path.name.lower() not in {"config.json", "journal.json", "accounting.sqlite3", "bridge-cache.json", "names.json"}
            assert not set(path.parts) & {"Logs", "备份", ".git", "测试文件夹"}
        bundle.extractall(destination)
    app = destination / "WoWAuctionAssist"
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
    print("Clean runner ZIP and runtime verification passed")
