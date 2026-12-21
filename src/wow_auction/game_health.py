"""Game health signals and timing, independent of the launcher."""
from __future__ import annotations

import math


DEFAULT_AUCTION_TIMEOUT_MINUTES = 5
MAX_AUCTION_TIMEOUT_MINUTES = 1440


def mailbox_in_use(frame):
    telemetry = frame.get("telemetry") or {}
    return telemetry.get("mailOpen") is True or telemetry.get("mailBusy") is True


def auction_visible(frame):
    """Only an open auction in the game world can renew the watchdog."""
    if frame.get("ah") is not True:
        return False
    state = frame.get("reentry")
    if not isinstance(state, dict):
        return True  # Older frames only report ah.
    pickup = state.get("pickup")
    return (state.get("inWorld") is not False
            and not (isinstance(pickup, dict) and pickup.get("auctionShown") is False))


class GameHangTimer:
    """Track evidence for safe forced closure, not a separate restart deadline.

    The caller obtains ``unresponsive`` from the native window probe, never
    from auction, network, add-on or memory-reader status. Unknown probes use
    ``None`` and break continuity. ``active=False`` cancels the current timer.
    The identity must include the executable path, PID and creation time.
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.identity = None
        self.started_at = None
        self._hang_minutes = None
        self._last_at = None
        self._triggered = False

    @property
    def confirmed(self) -> bool:
        """Whether the last observation still belongs to a confirmed hang."""
        return self._triggered

    def observe(self, identity, unresponsive, active, now, *, hang_minutes=DEFAULT_AUCTION_TIMEOUT_MINUTES) -> bool:
        if type(hang_minutes) is not int or not 1 <= hang_minutes <= MAX_AUCTION_TIMEOUT_MINUTES:
            self.reset()
            raise ValueError(f"拍卖行超时时间必须是 1 至 {MAX_AUCTION_TIMEOUT_MINUTES} 之间的整数分钟")
        try:
            valid_time = type(now) in (int, float) and math.isfinite(now) and now >= 0
        except OverflowError:
            valid_time = False
        if not valid_time:
            self.reset()
            raise ValueError("游戏健康计时需要有效的单调时钟")
        if active is not True or unresponsive is not True or identity is None:
            self.reset()
            return False
        if (identity != self.identity or self.started_at is None or hang_minutes != self._hang_minutes
                or self._last_at is not None and now < self._last_at):
            self.reset()
            self.identity, self.started_at = identity, now
            self._hang_minutes = hang_minutes
        self._last_at = now
        if not self._triggered and now - self.started_at >= hang_minutes * 60:
            self._triggered = True
            return True
        return False
