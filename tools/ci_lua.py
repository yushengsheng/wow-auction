"""Build the Lua test runtime on Windows x64; local checks require --local.

Official archive and SHA256: https://www.lua.org/ftp/ (verified 2026-12-04).
This DLL is a CI test dependency, not part of the application release.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request


LUA_URL = "https://www.lua.org/ftp/lua-5.1.5.tar.gz"
LUA_SHA256 = "2640fc56a795f29d28ef15e13c34a47e223960b0240e8cb0a82d9b0738695333"
LUA_SIZE = 221213
REPOSITORY = Path(__file__).resolve().parents[1]


def reject_links(path: Path) -> None:
    for item in (*reversed(path.parents), path):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise RuntimeError("CI build paths must not contain symlinks or junctions")


def download_source() -> bytes:
    last_error = None
    for attempt in range(3):
        try:
            deadline = time.monotonic() + 45
            request = urllib.request.Request(LUA_URL, headers={"User-Agent": "WoWAuctionAssist-CI/1"})
            with urllib.request.urlopen(request, timeout=15) as response:
                if response.geturl() != LUA_URL:
                    raise RuntimeError("Unexpected Lua download redirect")
                pieces, size = [], 0
                while True:
                    block = response.read(65536)
                    if not block:
                        break
                    size += len(block)
                    if size > LUA_SIZE or time.monotonic() > deadline:
                        raise RuntimeError("Lua archive exceeded its size or download time limit")
                    pieces.append(block)
            data = b"".join(pieces)
            if len(data) != LUA_SIZE or hashlib.sha256(data).hexdigest() != LUA_SHA256:
                raise RuntimeError("Lua 5.1.5 official SHA256 verification failed")
            return data
        except (OSError, urllib.error.URLError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(attempt + 1)
    raise RuntimeError("Could not download official Lua source after three attempts") from last_error


def extract_source(data: bytes, destination: Path) -> list[Path]:
    """Write only regular src/*.c and src/*.h; never call extract/extractall."""
    destination.mkdir()
    names, sources, total = set(), [], 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for index, member in enumerate(archive):
            if index >= 2000:
                raise RuntimeError("Unexpected number of archive members")
            path = PurePosixPath(member.name)
            if len(path.parts) != 3 or path.parts[:2] != ("lua-5.1.5", "src"):
                continue
            if not re.fullmatch(r"[A-Za-z0-9_]+\.[ch]", path.name):
                continue
            if not member.isfile() or member.name in names or not 0 <= member.size <= 1024 * 1024:
                raise RuntimeError("Invalid or duplicate Lua source archive member")
            names.add(member.name)
            total += member.size
            if total > 8 * 1024 * 1024:
                raise RuntimeError("Extracted Lua source exceeds size limit")
            stream = archive.extractfile(member)
            if stream is None:
                raise RuntimeError("Could not read Lua source archive member")
            with stream:
                content = stream.read(member.size + 1)
            if len(content) != member.size:
                raise RuntimeError("Truncated Lua source archive member")
            output = destination / path.name
            with output.open("xb") as file:
                file.write(content)
            if output.suffix == ".c" and output.name not in {"lua.c", "luac.c", "print.c"}:
                sources.append(output)
    if not {"lua.h", "luaconf.h", "lauxlib.h", "lualib.h", "lapi.c", "lauxlib.c", "linit.c"}.issubset({Path(name).name for name in names}):
        raise RuntimeError("Required Lua sources are missing")
    return sorted(sources)


def run(command: list[str], *, cwd: Path, environment: dict[str, str], timeout: int) -> subprocess.CompletedProcess:
    process = subprocess.Popen(command, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # These are solely the subprocesses created by this script on the CI runner.
        taskkill = str(Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe")
        try:
            subprocess.run([taskkill, "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=15, check=False, creationflags=subprocess.CREATE_NO_WINDOW)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)
        raise RuntimeError("CI compiler subprocess exceeded its time limit") from None
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def compiler_environment(work: Path, environment: dict[str, str]) -> dict[str, str]:
    where = shutil.which("vswhere.exe")
    if not where:
        base = os.environ.get("ProgramFiles(x86)")
        if not base:
            raise RuntimeError("ProgramFiles(x86) is unavailable on this Windows runner")
        where = str(Path(base) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe")
    if not Path(where).is_file():
        raise RuntimeError("The runner's Visual Studio vswhere.exe was not found")
    result = run([where, "-latest", "-products", "*", "-requires",
                  "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationPath", "-utf8"],
                 cwd=work, environment=environment, timeout=30)
    installations = result.stdout.decode("utf-8-sig").strip().splitlines()
    if result.returncode or len(installations) != 1:
        raise RuntimeError("Could not discover one installed Visual Studio C++ toolchain")
    vcvars = Path(installations[0]) / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
    if not vcvars.is_file() or any(character in str(vcvars) for character in '\r\n"%!'):
        raise RuntimeError("Invalid Visual Studio vcvars64.bat path")
    environment = {**environment, "WAA_CI_VCVARS64": str(vcvars)}
    script = work / "compiler-environment.cmd"
    script.write_text('@echo off\ncall "%WAA_CI_VCVARS64%" >nul\nif errorlevel 1 exit /b %errorlevel%\nset\n', encoding="ascii")
    cmd = str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe")
    result = run([cmd, "/d", "/u", "/c", str(script)], cwd=work, environment=environment, timeout=60)
    if result.returncode:
        raise RuntimeError("Visual Studio x64 environment initialization failed")
    # Never print or save `set` output: the CI environment can contain credentials.
    compiler = {}
    for line in result.stdout.decode("utf-16-le").splitlines():
        name, separator, value = line.partition("=")
        if name and separator:
            compiler[name] = value
    if compiler.get("VSCMD_ARG_TGT_ARCH", "").lower() != "x64":
        raise RuntimeError("Visual Studio did not activate the x64 target")
    return compiler


def verify_dll(path: Path) -> None:
    with path.open("rb") as stream:
        header = stream.read(64)
        if len(header) != 64 or header[:2] != b"MZ":
            raise RuntimeError("Built Lua DLL is not a PE file")
        stream.seek(struct.unpack_from("<I", header, 60)[0])
        if stream.read(6) != b"PE\0\0\x64\x86":
            raise RuntimeError("Built Lua DLL is not x64")
    library = ctypes.CDLL(str(path))
    for name in ("luaL_newstate", "luaL_openlibs", "luaL_loadstring", "lua_pcall", "lua_tolstring", "lua_close"):
        getattr(library, name)
    library.luaL_newstate.restype = ctypes.c_void_p
    library.luaL_openlibs.argtypes = [ctypes.c_void_p]
    library.luaL_loadstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    library.luaL_loadstring.restype = ctypes.c_int
    library.lua_pcall.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    library.lua_pcall.restype = ctypes.c_int
    library.lua_close.argtypes = [ctypes.c_void_p]
    state = library.luaL_newstate()
    if not state:
        raise RuntimeError("Built Lua DLL could not create a state")
    try:
        library.luaL_openlibs(state)
        if library.luaL_loadstring(state, b"assert(_VERSION == 'Lua 5.1')") or library.lua_pcall(state, 0, 0, 0):
            raise RuntimeError("Built Lua DLL failed its version smoke test")
    finally:
        library.lua_close(state)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", "--work-dir", dest="work", required=True, help="New directory below this repository's 测试文件夹")
    parser.add_argument("--github-env", action="store_true", help="Append verified WAA_LUA_DLL to the runner's GITHUB_ENV")
    parser.add_argument("--local", action="store_true", help="Explicit local test-runtime build; never changes GitHub environment")
    args = parser.parse_args(argv)
    if os.name != "nt" or ctypes.sizeof(ctypes.c_void_p) != 8 or (not args.local and os.environ.get("GITHUB_ACTIONS") != "true"):
        raise RuntimeError("Lua compilation is restricted to GitHub Actions Windows x64 runners")
    if args.local and args.github_env:
        parser.error("--github-env cannot be used for a local test-runtime build")
    requested = Path(args.work)
    work = Path(os.path.abspath(requested if requested.is_absolute() else REPOSITORY / requested))
    boundary = REPOSITORY / "测试文件夹"
    if not work.is_relative_to(boundary) or work == boundary or any(character in str(work) for character in '\r\n"%!&|<>^()'):
        raise RuntimeError("Build directory must be a safe child of this repository's 测试文件夹")
    reject_links(work)
    work.mkdir(parents=True, exist_ok=False)
    (work / "OWNER.txt").write_text("ci_lua.py Lua 5.1.5 " + ("local test" if args.local else "CI") + " build; retain on failure\n", encoding="utf-8")
    temporary = work / "temp"
    temporary.mkdir()
    environment = {**os.environ, "TEMP": str(temporary), "TMP": str(temporary)}
    source = download_source()
    (work / "lua-5.1.5.tar.gz").write_bytes(source)
    sources = extract_source(source, work / "src")
    environment = compiler_environment(work, environment)
    search_path = next((value for key, value in environment.items() if key.casefold() == "path"), "")
    compiler = shutil.which("cl.exe", path=search_path)
    if not compiler:
        raise RuntimeError("Visual Studio cl.exe was not found after environment setup")
    dll = work / "lua51.dll"
    result = run([compiler, "/nologo", "/O2", "/MD", "/LD", "/DLUA_BUILD_AS_DLL",
                  "/D_CRT_SECURE_NO_WARNINGS", "/Fe:" + str(dll), *map(str, sources),
                  "/link", "/MACHINE:X64", "/INCREMENTAL:NO", "/IMPLIB:" + str(work / "lua51.lib")],
                 cwd=work, environment=environment, timeout=180)
    (work / "compiler.log").write_bytes(result.stdout + result.stderr)
    if result.returncode:
        raise RuntimeError("Lua compilation failed; see compiler.log in the build directory")
    verify_dll(dll)
    if args.github_env:
        github_env = os.environ.get("GITHUB_ENV")
        if not github_env:
            raise RuntimeError("GITHUB_ENV was not provided by the runner")
        with Path(github_env).open("a", encoding="utf-8") as stream:
            stream.write("WAA_LUA_DLL=" + str(dll) + "\n")
    print(dll)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, OSError, ValueError, tarfile.TarError, AttributeError) as exc:
        print("Lua CI build failed: " + str(exc), file=sys.stderr)
        raise SystemExit(1)
