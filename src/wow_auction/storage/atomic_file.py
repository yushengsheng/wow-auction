"""Commit one local state file, retrying only the final Windows rename."""
from __future__ import annotations

import os
from pathlib import Path
import time
import uuid


class FileChangedError(OSError):
    """A newer destination or a replaced staging file must be left untouched."""


def file_version(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def write_atomic(path: Path, payload: bytes, *, expected=...):
    if expected is ...:
        expected = file_version(path)
    temporary = path.with_name("waa-" + uuid.uuid4().hex + ".new")
    owned = staged = None
    try:
        with temporary.open("xb") as stream:
            info = os.fstat(stream.fileno())
            owned = info.st_dev, info.st_ino
            if stream.write(payload) != len(payload):
                raise OSError("临时文件写入不完整")
            stream.flush()
            os.fsync(stream.fileno())
        # Windows finalizes the last-write time when the handle closes.
        staged = file_version(temporary)
        if staged is None or staged[:2] != owned or staged[2] != len(payload):
            owned = None
            raise FileChangedError("临时文件已改变")
        for delay in (.01, .02, .04, None):
            if file_version(path) != expected:
                raise FileChangedError("原文件已改变")
            try:
                os.replace(temporary, path)
                owned = None
                return
            except OSError as exc:
                if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                    raise
            time.sleep(delay)
            if file_version(temporary) != staged:
                owned = None
                raise FileChangedError("临时文件已改变")
    finally:
        if owned is not None:
            try:
                current = file_version(temporary)
                if current and current[:2] == owned and (staged is None or current == staged):
                    temporary.unlink()
            except OSError:
                pass
