"""Shared validation for local configuration and game observations."""
import math


class ValidationError(ValueError):
    pass


def integer(value, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, str):
        if not value.isascii() or not value.isdecimal():
            raise ValidationError(f"{label}必须是整数")
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValidationError(f"{label}必须在 {minimum} 至 {maximum} 之间")
    return value


def snapshot_text(value, label, maximum=512):
    if not isinstance(value, str) or len(value) > maximum:
        raise ValidationError(f"快照 {label} 无效")
    return value


def snapshot_number(value, label, maximum=10**15):
    if type(value) not in (int, float) or not 0 <= value <= maximum or not math.isfinite(value):
        raise ValidationError(f"快照 {label} 无效")
    return value


def validate_request_id(request_id: str):
    if not request_id or not request_id.isascii() or not all(c.isalnum() or c in "_-" for c in request_id):
        raise ValidationError("请求 ID 无效")
    if len(request_id) > 64:
        raise ValidationError("命令无效")
