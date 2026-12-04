"""Build an offline Windows x64 bundle from an explicit source/resource allowlist."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile
import importlib.metadata

VERSION = "0.6.0"
ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", type=Path, required=True, help="Task-owned build directory under 测试文件夹")
    parser.add_argument("--output", type=Path, default=ROOT / "发布")
    args = parser.parse_args()
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        parser.error("Release packaging runs only on a fresh GitHub-hosted Windows runner")
    if os.environ.get("GITHUB_REF", "").startswith("refs/tags/") and os.environ.get("GITHUB_REF_NAME") != "v" + VERSION:
        parser.error("Release tag does not match the source version")
    work = args.work.resolve()
    if not work.is_relative_to((ROOT / "测试文件夹").resolve()):
        parser.error("--work must be inside this project's 测试文件夹")
    if os.name != "nt" or sys.maxsize <= 2**32:
        parser.error("Build with 64-bit Python on Windows")
    work.mkdir(parents=True, exist_ok=True)
    target = work / "dist" / "WoWAuctionAssist"
    if target.exists():
        parser.error("Use a fresh build work directory; existing build files are preserved")
    env = dict(os.environ, TEMP=str(work), TMP=str(work), PYTHONDONTWRITEBYTECODE="1",
               PYINSTALLER_CONFIG_DIR=str(work / "pyinstaller-cache"))
    command = [sys.executable, "-B", "-m", "PyInstaller", "--noconfirm", "--onedir", "--windowed",
               "--name", "WoWAuctionAssist", "--distpath", str(work / "dist"),
               "--workpath", str(work / "build"), "--specpath", str(work),
               "--add-data", str(ROOT / "addon") + os.pathsep + "addon",
               "--hidden-import", "installer_ui", "--hidden-import", "package_check",
               str(ROOT / "desktop.py")]
    subprocess.run(command, cwd=ROOT, env=env, check=True, timeout=600)
    for name in ("使用说明.md", "README.md", "THIRD_PARTY_NOTICES.md"):
        shutil.copy2(ROOT / name, target / name)
    shutil.copytree(ROOT / "licenses", target / "licenses")
    metadata = {"version": VERSION, "builder": "GitHub Actions", "runner_environment": "github-hosted",
                "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                "run_id": os.environ["GITHUB_RUN_ID"], "image": os.environ.get("ImageOS", ""),
                "python": sys.version.split()[0], "pyinstaller": importlib.metadata.version("pyinstaller")}
    (target / "BUILD_INFO.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    args.output.mkdir(parents=True, exist_ok=True)
    archive = args.output / f"WoWAuctionAssist-{VERSION}-windows-x64.zip"
    if archive.exists():
        raise FileExistsError("Release already exists; preserve it and choose a fresh output directory")
    with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for path in sorted(target.rglob("*")):
            if path.is_file():
                bundle.write(path, path.relative_to(target.parent))
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    (args.output / (archive.name + ".sha256")).write_text(f"{checksum}  {archive.name}\n", encoding="ascii")
    print(json.dumps({"archive": archive.name, "bytes": archive.stat().st_size, "sha256": checksum}))


if __name__ == "__main__":
    main()
