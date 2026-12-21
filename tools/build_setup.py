"""Compile the offline installer and its separate, small uninstaller using Windows' own compiler."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import zipfile

from tools.build_release import VERSION, validate_bundle_members


def build_installer(archive: Path, work: Path, output: Path) -> Path:
    source = Path(__file__).resolve().parent / "setup"
    csc = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not csc.is_file():
        raise RuntimeError("Windows .NET Framework 4.x x64 compiler not found")
    archive, output, work = archive.resolve(), output.resolve(), work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as package:
        validate_bundle_members(package.namelist())
        # Long paths are optional on Windows. Include the temporary stage and UTF-16 lengths.
        names = [name.split("/", 1)[1] for name in package.namelist()]
        def units(text):
            return len(text.encode("utf-16-le")) // 2
        prefix = units("/.wxxxxxxxx.xxx/n/")
        limit = min(178, 259 - prefix - max(map(units, names)),
                    247 - prefix - max(units(n.rpartition("/")[0]) for n in names))
        if package.testzip() is not None:
            raise ValueError("Portable archive checksum mismatch")
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest().upper()
    name = f"WoWAuctionAssist-{VERSION}-setup-x64.exe"
    target = output / name
    if target.exists() or target.with_suffix(".exe.sha256").exists():
        raise FileExistsError("Preserve the previous installer and use a fresh output directory")
    uninstaller = work / "Uninstall.exe"
    for remover in (True, False):
        filename = uninstaller if remover else work / name
        settings = work / "Build.cs"
        settings.write_text('internal static class Build {\n'
                            f' public const string Version = "{VERSION}";\n'
                            f' public const string Sha256 = "{checksum}";\n'
                            f' public const int MaxRoot = {limit};\n'
                            f' public static readonly bool Remover = {str(remover).lower()};\n'
                            '}\n', encoding="utf-8")
        resources = [] if remover else [f"/resource:{archive},payload", f"/resource:{uninstaller},uninstaller"]
        subprocess.run([str(csc), "/nologo", "/target:winexe", "/optimize+", "/platform:x64", "/codepage:65001",
                        "/r:System.IO.Compression.dll", "/r:System.Windows.Forms.dll", "/r:System.Drawing.dll",
                        "/r:Microsoft.CSharp.dll", "/win32manifest:" + str(source / "windows.manifest"),
                        "/out:" + str(filename), *resources, str(settings), str(source / "Program.cs"),
                        str(source / "SetupFiles.cs")], cwd=work, timeout=120, check=True,
                       env=dict(os.environ, TEMP=str(work), TMP=str(work)))
    filename.rename(target)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    target.with_suffix(".exe.sha256").write_text(f"{digest}  {name}\n", encoding="ascii")
    return target
