"""Build an offline Windows x64 bundle from an explicit source/resource allowlist."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import subprocess
import sys
import zipfile
import importlib.metadata

from wow_auction import APP_VERSION as VERSION
ROOT = Path(__file__).resolve().parents[1]
BUNDLE_DIRECTORY = "WoWAuctionAssist"
PORTABLE_LAUNCHER = '''Option Explicit
Dim appShell, fso, folder, executablePath
Set appShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
executablePath = fso.BuildPath(folder, "WoWAuctionAssist.exe")
appShell.CurrentDirectory = folder
If Not fso.FileExists(executablePath) Then
    MsgBox "WoWAuctionAssist.exe is missing. Extract the complete portable package.", 16, "WoW Auction Assist"
    WScript.Quit 1
End If
On Error Resume Next
appShell.Run """" & executablePath & """", 1, False
If Err.Number <> 0 Then
    MsgBox "Cannot start WoWAuctionAssist.exe: " & Err.Description, 16, "WoW Auction Assist"
    WScript.Quit 1
End If
On Error GoTo 0
WScript.Quit 0
'''
_PRIVATE_JSON_STEMS = {"config", "journal", "names", "bridge-cache", "guardian-state", "mailbox", "mailbox-state"}
_PRIVATE_DIRECTORIES = {"logs", "log", "备份", "backup", "backups", "cache", "caches", ".cache",
                        "__pycache__", ".git", "测试文件夹"}


def validate_bundle_members(names):
    """Keep the portable root stable and reject personal files before writing or extracting."""
    seen = set()
    for name in names:
        path = PurePosixPath(name)
        if (not name or "\\" in name or path.is_absolute() or PureWindowsPath(name).drive
                or any(part != part.rstrip(" .") or ":" in part for part in path.parts)
                or ".." in path.parts or len(path.parts) < 2 or path.parts[0] != BUNDLE_DIRECTORY):
            raise ValueError("Release bundle must use the stable WoWAuctionAssist directory")
        parts = tuple(part.casefold() for part in path.parts[1:])
        filename = parts[-1]
        suffixes = set(PurePosixPath(filename).suffixes)
        personal_json = filename.lstrip(".").split(".", 1)[0] in _PRIVATE_JSON_STEMS and ".json" in suffixes
        database = filename.removesuffix("-wal").removesuffix("-shm").removesuffix("-journal")
        if (parts[0] == "data" or set(parts) & _PRIVATE_DIRECTORIES or personal_json
                or (filename.startswith("waa-") and ".new" in suffixes)
                or suffixes & {".jsonl", ".log", ".bak", ".backup", ".cache"}
                or set(PurePosixPath(database).suffixes) & {".sqlite", ".sqlite3", ".db"}
                or database.endswith((".sqlite", ".sqlite3", ".db"))):
            raise ValueError("Release bundle contains personal data, logs, backups, or caches")
        key = "/".join(parts)
        if key in seen:
            raise ValueError("Release bundle contains duplicate Windows paths")
        seen.add(key)
    if not {"wowauctionassist.exe", "启动助手.vbs"} <= seen:
        raise ValueError("Release bundle is missing its portable executable or launcher")


def write_portable_archive(target, archive):
    files = [(path, path.relative_to(target.parent).as_posix())
             for path in sorted(target.rglob("*")) if path.is_file()]
    validate_bundle_members(name for _, name in files)
    with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for path, name in files:
            bundle.write(path, name)


def copy_bundle_documents(target):
    readme = (ROOT / "README.md").read_text(encoding="utf-8-sig")
    (target / "README.md").write_text(readme.replace("(docs/使用说明.md", "(使用说明.md"), encoding="utf-8")
    for name in ("使用说明.md", "THIRD_PARTY_NOTICES.md"):
        shutil.copy2(ROOT / "docs" / name, target / name)
    (target / "docs").mkdir(exist_ok=True)
    shutil.copy2(ROOT / "docs" / "开发说明.md", target / "docs" / "开发说明.md")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", type=Path, required=True, help="Task-owned build directory under 测试文件夹")
    parser.add_argument("--output", type=Path, default=ROOT / "发布")
    parser.add_argument("--local", action="store_true", help="Explicitly build a local test package; never upload or publish")
    args = parser.parse_args()
    if not args.local and (os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        parser.error("Release packaging runs only on a fresh GitHub-hosted Windows runner")
    if not args.local and os.environ.get("GITHUB_REF", "").startswith("refs/tags/") and os.environ.get("GITHUB_REF_NAME") != "v" + VERSION:
        parser.error("Release tag does not match the source version")
    work = args.work.resolve()
    if not work.is_relative_to((ROOT / "测试文件夹").resolve()):
        parser.error("--work must be inside this project's 测试文件夹")
    if os.name != "nt" or sys.maxsize <= 2**32:
        parser.error("Build with 64-bit Python on Windows")
    work.mkdir(parents=True, exist_ok=True)
    target = work / "dist" / BUNDLE_DIRECTORY
    if target.exists():
        parser.error("Use a fresh build work directory; existing build files are preserved")
    env = dict(os.environ, TEMP=str(work), TMP=str(work), PYTHONDONTWRITEBYTECODE="1",
               PYINSTALLER_CONFIG_DIR=str(work / "pyinstaller-cache"))
    runtime = Path(sys.base_prefix)
    env["PATH"] = os.pathsep.join([str(runtime), str(runtime / "Library/bin"), env["PATH"]])
    parts = tuple(int(n) for n in VERSION.split(".")) + (0,)
    version_file = work / "version.txt"
    version_file.write_text(
        f"VSVersionInfo(ffi=FixedFileInfo(filevers={parts},prodvers={parts},mask=63,flags=0,OS=262148,fileType=1,subtype=0,date=(0,0)),"
        f"kids=[StringFileInfo([StringTable('080404B0',[StringStruct('FileDescription','魔兽拍卖助手'),"
        f"StringStruct('ProductName','魔兽拍卖助手'),StringStruct('ProductVersion','{VERSION}'),"
        f"StringStruct('FileVersion','{VERSION}')])]),VarFileInfo([VarStruct('Translation',[2052,1200])])])",
        encoding="utf-8")
    command = [sys.executable, "-B", "-m", "PyInstaller", "--noconfirm", "--onedir", "--windowed",
               "--name", "WoWAuctionAssist", "--distpath", str(work / "dist"),
               "--workpath", str(work / "build"), "--specpath", str(work),
               "--version-file", str(version_file),
               "--add-data", str(ROOT / "addon") + os.pathsep + "addon",
               # No HTTPS or OpenSSL-specific algorithms are used by this offline app.
               # hashlib retains CPython's built-in SHA implementations.
               "--exclude-module", "ssl", "--exclude-module", "_ssl", "--exclude-module", "_hashlib",
               # Interactive console hooks can drag in IronPython and unrelated developer tools.
               "--exclude-module", "pyreadline3", "--exclude-module", "setuptools",
               "--paths", str(ROOT / "src"),
               "--hidden-import", "wow_auction.ui.installer_ui", "--hidden-import", "wow_auction.package_check",
               str(ROOT / "main.py")]
    subprocess.run(command, cwd=ROOT, env=env, check=True, timeout=600)
    copy_bundle_documents(target)
    shutil.copytree(ROOT / "licenses", target / "licenses")
    (target / "启动助手.vbs").write_text(PORTABLE_LAUNCHER, encoding="ascii")
    metadata = {"version": VERSION, "builder": "Local test build" if args.local else "GitHub Actions",
                "runner_environment": "local" if args.local else "github-hosted",
                "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                "run_id": "" if args.local else os.environ["GITHUB_RUN_ID"], "image": "" if args.local else os.environ.get("ImageOS", ""),
                "python": sys.version.split()[0], "pyinstaller": importlib.metadata.version("pyinstaller")}
    if args.local:
        sources = [ROOT / "main.py", *(ROOT / "src").rglob("*.py"), *(ROOT / "tests").rglob("*.py"),
                   *(ROOT / "tools").rglob("*.py"), *(ROOT / "tools/setup").glob("*.cs"),
                   ROOT / "tools/setup/windows.manifest", *(ROOT / "addon").rglob("*.lua"), *(ROOT / "addon").rglob("*.toc")]
        metadata["source_sha256"] = {str(path.relative_to(ROOT)).replace("\\", "/"): hashlib.sha256(path.read_bytes()).hexdigest()
                                     for path in sorted(sources)}
    (target / "BUILD_INFO.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    args.output.mkdir(parents=True, exist_ok=True)
    archive = args.output / f"WoWAuctionAssist-{VERSION}-windows-x64.zip"
    if archive.exists():
        raise FileExistsError("Release already exists; preserve it and choose a fresh output directory")
    write_portable_archive(target, archive)
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    (args.output / (archive.name + ".sha256")).write_text(f"{checksum}  {archive.name}\n", encoding="ascii")
    print(json.dumps({"archive": archive.name, "bytes": archive.stat().st_size, "sha256": checksum}))
    from tools.build_setup import build_installer
    installer = build_installer(archive, work / "setup", args.output)
    print(json.dumps({"installer": installer.name, "bytes": installer.stat().st_size}))


if __name__ == "__main__":
    main()
