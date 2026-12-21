"""Single-file transfers between stopped, independent 1.x data directories."""
from __future__ import annotations

from contextlib import closing, contextmanager
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
import time
import zipfile
import zlib

from wow_auction.config import Config
from wow_auction.mailbox_service import MAX_RULE_FILE_BYTES, load_rules
from wow_auction.storage.abnormal_orders import AbnormalOrders
from wow_auction.storage.accounting import AccountingStore
from wow_auction.storage.auction_market import AuctionMarketStore
from wow_auction.storage.mailbox_profit import MailProfitStore
from wow_auction.storage.run_ledger import Ledger
from wow_auction.validation import integer


class TransferError(ValueError):
    """An error safe to display without revealing paths or file contents."""

    def __init__(self, message, *, safe_to_reopen=True):
        super().__init__(message)
        self.safe_to_reopen = safe_to_reopen


_FORMAT = "wow-auction-data/1"
_DATABASES = ("accounting.sqlite3", "mailbox-profit.sqlite3", "abnormal-orders.sqlite3",
              "auction-market.sqlite3")
_LIMIT = 16 * 1024**3
_SIZES = {"config.json": 32 * 1024**2, "mailbox.json": MAX_RULE_FILE_BYTES,
          "journal.json": 32 * 1024**2, "names.json": 256_000,
          **{name: _LIMIT for name in _DATABASES}}
_SIDECARS = tuple(name + suffix for name in _DATABASES for suffix in ("-wal", "-shm", "-journal"))
_RESET = ("guardian-state.json", "bridge-cache.json", "mailbox-state.json")


@contextmanager
def _errors():
    try:
        yield
    except TransferError:
        raise
    except (OSError, sqlite3.Error, zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error,
            ValueError, TypeError, OverflowError, RuntimeError, EOFError, KeyError):
        raise TransferError("资料读写或校验失败，请检查文件格式、磁盘空间和文件占用。") from None


def _linked(info):
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400


def _folder(path):
    path = Path(os.path.abspath(path))
    for parent in (*reversed(path.parents), path):
        info = parent.lstat()
        if _linked(info) or not stat.S_ISDIR(info.st_mode):
            raise TransferError("资料目录不能是链接或重定向目录。")
    return path


def _identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise TransferError("资料文件不能是链接或非普通文件。")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _archive_path(path):
    path = Path(path)
    if path.suffix.lower() != ".zip" or ":" in path.name:
        raise TransferError("请选择助手导出的 .zip 资料文件。")
    return _folder(path.parent) / path.name


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise TransferError("资料含有重复字段。")
    return value


def _json(data):
    return json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique)


def _write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
                    encoding="utf-8")


def _local_game(path):
    # A damaged configuration must not prevent a restore from a valid archive.
    if path.stat().st_size <= _SIZES["config.json"]:
        try:
            value = _json(path.read_bytes())
            if isinstance(value, dict):
                return Config.parse({"game_exe": value.get("game_exe", "")}).game_exe
        except (ValueError, RecursionError):
            pass
    return ""


def _schema(db):
    return (db.execute("PRAGMA application_id").fetchone(),
            db.execute("PRAGMA user_version").fetchone(),
            db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall())


@lru_cache(maxsize=len(_DATABASES))
def _expected_schema(name):
    # Derive the allowed tables, indexes and constraints from the real store
    # initializers, without ever running migration code on imported files.
    with tempfile.TemporaryDirectory(prefix="wow-schema-") as folder:
        path = Path(folder) / name
        if name == "accounting.sqlite3":
            AccountingStore(path.parent).close()
        elif name == "mailbox-profit.sqlite3":
            with MailProfitStore(path)._open(create=True):
                pass
        elif name == "abnormal-orders.sqlite3":
            AbnormalOrders(path)
        elif name == "auction-market.sqlite3":
            AuctionMarketStore(path).settings()
        with closing(sqlite3.connect(path)) as db:
            return _schema(db)


def _snapshot(source, target):
    # Use SQLite's backup API to include committed WAL pages. With no sidecars
    # a stopped WAL database can be read without creating any source files.
    uri = source.as_uri() + "?mode=ro"
    if not any(_identity(source.with_name(source.name + suffix)) for suffix in ("-wal", "-journal")):
        uri += "&immutable=1"
    deadline = time.monotonic() + 300

    def check(*_):
        if time.monotonic() >= deadline:
            raise TransferError("数据库读取超时，请关闭其他助手后重试。")

    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db, closing(sqlite3.connect(target)) as copy:
        db.backup(copy, pages=512, progress=check, sleep=.05)


def _validate(path):
    if not 0 < path.stat().st_size <= _SIZES[path.name]:
        raise TransferError(f"{path.name} 为空或超出大小限制。")
    if path.name in _DATABASES:
        expected = _expected_schema(path.name)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            deadline = time.monotonic() + 600
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10_000)
            if (_schema(db) != expected or db.execute("PRAGMA integrity_check").fetchone() != ("ok",)
                    or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
                raise TransferError(f"{path.name} 结构或完整性校验失败。")
            if path.name == "auction-market.sqlite3" and not db.execute("SELECT 1 FROM settings").fetchone():
                raise TransferError("行情设置缺失。")
        return
    value = _json(path.read_bytes())
    if not isinstance(value, dict):
        raise TransferError(f"{path.name} 内容无效。")
    if path.name == "config.json":
        if not {"rules", "budget"} <= value.keys() or Config.parse(value).game_exe:
            raise TransferError("资料缺少交易设置或包含本机游戏路径。")
    elif path.name == "journal.json":
        Ledger(path)
    elif path.name == "mailbox.json":
        load_rules(path)
    elif path.name == "names.json":
        for key, name in value.items():
            integer(key, "物品 ID", 1, 10_000_000)
            if not isinstance(name, str) or not 0 < len(name) <= 256:
                raise TransferError("物品名称无效。")


def _copy(source, target):
    digest = hashlib.sha256()
    for chunk in iter(lambda: source.read(1024 * 1024), b""):
        digest.update(chunk)
        target.write(chunk)
    return digest.hexdigest()


def export_data(directory: Path, destination: Path):
    """Publish a complete archive only after all snapshots and CRCs validate."""
    with _errors():
        directory, destination = _folder(directory), _archive_path(destination)
        if destination.parent.resolve().is_relative_to(directory.resolve()):
            raise TransferError("请将资料文件保存到助手的 data 目录以外，避免卸载清理时一并删除。")
        previous = _identity(destination)
        original = {name: _identity(directory / name) for name in (*_SIZES, *_SIDECARS)}
        with tempfile.TemporaryDirectory(prefix=".wow-export-", dir=destination.parent) as folder:
            stage = Path(folder)
            archive = stage / "data.zip"
            files = {}
            total = 0
            with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED, compresslevel=3) as output:
                for name, limit in _SIZES.items():
                    source, target = directory / name, stage / name
                    if original[name] and original[name][2] > limit:
                        raise TransferError(f"{name} 超出大小限制。")
                    if name == "config.json":
                        config = Config.parse(_json(source.read_bytes())) if original[name] else Config(rules=(), budget=0)
                        settings = config.to_dict()
                        settings.pop("game_exe")
                        _write_json(target, settings)
                    elif not original[name]:
                        if name in _DATABASES and any(original[name + suffix] for suffix in ("-wal", "-journal")):
                            raise TransferError(f"{name} 主文件缺失，请检查原资料。")
                        continue
                    elif name in _DATABASES:
                        _snapshot(source, target)
                    else:
                        shutil.copyfile(source, target)
                    _validate(target)
                    total += target.stat().st_size
                    if total > _LIMIT:
                        raise TransferError("资料总大小超过 16 GiB。")
                    with target.open("rb") as reader, output.open(name, "w", force_zip64=True) as writer:
                        files[name] = _copy(reader, writer)
                output.writestr("manifest.json", json.dumps({"format": _FORMAT, "files": files}))
            with archive.open("rb+") as handle:
                os.fsync(handle.fileno())
            with zipfile.ZipFile(archive) as check:
                if check.testzip() is not None:
                    raise TransferError("导出文件校验失败。")
            if _identity(destination) != previous or any(
                    _identity(directory / name) != identity for name, identity in original.items()
                    if not name.endswith("-shm")):
                raise TransferError("导出期间文件发生变化，请重试。")
            os.replace(archive, destination)


def _unpack(archive, stage):
    archive = _archive_path(archive)
    if not _identity(archive):
        raise TransferError("资料文件不存在。")
    with zipfile.ZipFile(archive) as package:
        names = set()
        total = 0
        for entry in package.infolist():
            name = entry.filename
            size_limit = 4096 if name == "manifest.json" else _SIZES.get(name, 0)
            if (entry.orig_filename != name or name in names or not 0 < entry.file_size <= size_limit
                    or entry.flag_bits & 1 or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)):
                raise TransferError("资料文件包含重复、未知、超限或不安全的内容。")
            names.add(name)
            if name != "manifest.json":
                total += entry.file_size
        if not {"manifest.json", "config.json"} <= names or total > _LIMIT:
            raise TransferError("资料缺少必要文件或总大小超过 16 GiB。")
        manifest = _json(package.read("manifest.json"))
        if (not isinstance(manifest, dict) or manifest.get("format") != _FORMAT
                or not isinstance(manifest.get("files"), dict)
                or manifest["files"].keys() != names - {"manifest.json"}):
            raise TransferError("资料清单不完整或版本不受支持。")
        if shutil.disk_usage(stage).free < total:
            raise TransferError("可用空间不足，无法完整校验资料。")
        for name, expected in manifest["files"].items():
            path = stage / name
            with package.open(name) as reader, path.open("xb") as writer:
                if _copy(reader, writer) != expected or writer.tell() != package.getinfo(name).file_size:
                    raise TransferError(f"{name} 完整性校验失败。")
            _validate(path)


def validate_archive(archive: Path):
    """Check the actual contents in isolation before prompting for replacement."""
    with _errors(), tempfile.TemporaryDirectory(prefix="wow-check-") as folder:
        _unpack(archive, Path(folder))


def import_data(directory: Path, archive: Path):
    """Recheck the selected file, then replace only the known data and runtime files."""
    with _errors():
        directory = Path(os.path.abspath(directory))
        _folder(directory.parent)
        directory.mkdir(exist_ok=True)
        _folder(directory)
        stage = Path(tempfile.mkdtemp(prefix=".wow-import-", dir=directory))
        old = stage / "old"
        keep = False
        committed = False
        try:
            _unpack(archive, stage)
            original = {name: _identity(directory / name) for name in (*_SIZES, *_SIDECARS, *_RESET)}
            if original["config.json"]:
                game = _local_game(directory / "config.json")
                config = stage / "config.json"
                _write_json(config, {**_json(config.read_bytes()), "game_exe": game})
            for name in _SIZES:
                if (stage / name).exists():
                    with (stage / name).open("rb+") as handle:
                        os.fsync(handle.fileno())
            _folder(directory)
            old.mkdir()
            undo = []
            try:
                for name, identity in original.items():
                    if _identity(directory / name) != identity:
                        raise TransferError("本机资料发生变化，请关闭其他助手后重试。")
                    if identity:
                        if not (directory / name).lstat().st_mode & stat.S_IWRITE:
                            raise TransferError(f"{name} 为只读文件，未覆盖原资料。")
                        os.replace(directory / name, old / name)
                        undo.append((old / name, directory / name))
                for name in _SIZES:
                    if (stage / name).exists():
                        os.replace(stage / name, directory / name)
                        if not original[name]:
                            undo.append((directory / name, stage / name))
                committed = True
            except BaseException:
                # Even an interruption of the recovery must leave old files intact.
                keep = True
                failed = False
                for source, target in reversed(undo):
                    try:
                        os.replace(source, target)
                    except OSError:
                        failed = True
                if failed:
                    raise TransferError(f"恢复原资料时文件被占用，请勿启动助手。请保留 {stage.name} 目录。",
                                        safe_to_reopen=False) from None
                keep = False
                raise
        finally:
            if not keep:
                try:
                    shutil.rmtree(stage)
                except OSError:
                    if committed:
                        raise TransferError(f"资料已导入，但临时目录 {stage.name} 未能清理，请关闭助手后检查。") from None
                    raise
