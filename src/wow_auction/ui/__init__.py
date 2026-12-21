"""Tk application pages, dialogs, and chart presentation."""

from datetime import datetime


def read_time(value, unknown="未读取"):
    try:
        return datetime.fromtimestamp(value).strftime("%m-%d %H:%M:%S") if value else unknown
    except (TypeError, ValueError, OSError, OverflowError):
        return unknown
