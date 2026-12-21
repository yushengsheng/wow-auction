"""Execution-state colours and the controls that follow those states."""

RUNNING = "#16803a"
WAITING = "#7c3aed"
ERROR = "#c62828"
PAUSED = "#d97706"


def update_control(control, *, disabled, text=None):
    """Only for widgets whose state and optional label are owned by the status refresh."""
    state = "disabled" if disabled else "normal"
    if getattr(control, "_last_status", None) == (state, text):
        return
    control._last_status = None  # A failed configure must be retried, even on a state reversal.
    if text is None:
        control.configure(state=state)
    else:
        control.configure(state=state, text=text)
    control._last_status = state, text


def state_colour(state):
    if state in {"error", "failed", "unknown", "unconfirmed"}:
        return ERROR
    if state in {"paused", "pausing", "stopping", "draining", "cancelled"}:
        return PAUSED
    if state in {"running", "scanning", "transferring", "saving", "buying", "taking", "confirming", "restarting"}:
        return RUNNING
    return WAITING
