"""Consistent recovery copies before changing an existing SQLite data format."""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid


class UpgradeBackupError(ValueError):
    pass


def backup_before_migration(connection, path: Path, old_version: int, new_version: int, *, structural_change=False):
    """Keep committed WAL data too; never continue migration without a full copy."""
    if old_version > new_version or (old_version == new_version and not structural_change):
        return None
    databases = connection.execute("PRAGMA database_list").fetchall()
    source = next((row[2] for row in databases if row[1] == "main"), "")
    if not source:  # In-memory stores have no persistent file to preserve.
        return None
    path = Path(path)
    if Path(source).resolve() != path.resolve() or connection.in_transaction:
        raise UpgradeBackupError("升级备份无法确认数据文件，原数据未转换")
    deadline = time.monotonic() + 30

    def check(*_):
        if time.monotonic() >= deadline:
            raise UpgradeBackupError("升级备份超时，原数据未转换")

    folder = path.parent / "备份" / "数据升级"
    destination = None
    try:
        # Refuse redirected backup directories instead of writing outside the app.
        for parent in (path.parent, folder.parent, folder):
            if parent.is_symlink() or (hasattr(parent, "is_junction") and parent.is_junction()):
                raise UpgradeBackupError("升级备份目录是链接，原数据未转换")
        folder = folder / (f"{path.stem}-v{old_version}-v{new_version}-"
                           + datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8])
        folder.mkdir(parents=True, exist_ok=False)
        temporary = folder / (path.name + ".partial")
        destination = sqlite3.connect(temporary, timeout=1.5, isolation_level=None)
        connection.backup(destination, pages=128, progress=check, sleep=.05)
        destination.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        check()
        if destination.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise UpgradeBackupError("升级备份校验未通过，原数据未转换")
        if destination.execute("PRAGMA user_version").fetchone()[0] != old_version:
            raise UpgradeBackupError("升级备份版本不一致，原数据未转换")
        destination.close()
        destination = None
        with temporary.open("rb+") as stream:
            os.fsync(stream.fileno())
        backup = folder / path.name
        os.rename(temporary, backup)
        with (folder / "恢复说明.json").open("x", encoding="utf-8") as stream:
            json.dump({"file": path.name, "fromSchema": old_version,
                       "toSchema": new_version, "structuralAddition": structural_change, "backupComplete": True,
                       "restore": "关闭助手后，将当前数据库及同名-wal、-shm、-journal文件移到另一目录保留，再将此数据库备份复制回原位。原位不可残留旧侧文件，不要在运行中替换数据库。"},
                      stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        return backup
    except UpgradeBackupError:
        raise
    except (OSError, sqlite3.Error):
        raise UpgradeBackupError("升级前备份失败，原数据未转换；请检查程序目录的可写空间和权限") from None
    finally:
        if destination is not None:
            destination.close()
