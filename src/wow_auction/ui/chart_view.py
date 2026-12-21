"""Bounded time viewport and coalesced Tk chart gestures; no disk access."""
from __future__ import annotations


class ChartViewport:
    def __init__(self, start, end, minimum_span=60):
        self.minimum_span = minimum_span
        self.bounds = (start, end)
        self.start, self.end, self.follow_latest = start, end, True

    def _set(self, start, end):
        lower, upper = self.bounds
        span = min(max(self.minimum_span, end - start), upper - lower)
        self.start = max(lower, min(start, upper - span))
        self.end = self.start + span

    def update_bounds(self, start, end, reset=False):
        span = self.end - self.start
        self.bounds = (start, end)
        if reset:
            self.reset()
        elif self.follow_latest:
            self._set(end - span, end)
        else:
            self._set(self.start, self.end)

    def zoom(self, fraction, steps):
        fraction = max(0, min(1, fraction))
        old_span = self.end - self.start
        anchor = self.start + fraction * old_span
        span = max(self.minimum_span, min(self.bounds[1] - self.bounds[0], old_span * .8 ** max(-10, min(10, steps))))
        self._set(anchor - fraction * span, anchor + (1 - fraction) * span)
        self.follow_latest = False

    def pan(self, original_range, fraction):
        start, end = original_range
        shift = fraction * (end - start)
        self._set(start - shift, end - shift)
        self.follow_latest = False

    def latest(self):
        self._set(self.bounds[1] - (self.end - self.start), self.bounds[1])
        self.follow_latest = True

    def reset(self):
        self.start, self.end = self.bounds
        self.follow_latest = True


class ChartInteraction:
    def __init__(self, canvas, viewport, plot, redraw, pointer=None):
        self.canvas, self.viewport, self.plot, self.redraw = canvas, viewport, plot, redraw
        self.pending = None
        self.drag = None
        self.pointer = pointer or (lambda event: None)
        canvas.bind("<MouseWheel>", self.wheel)
        canvas.bind("<Button-4>", lambda event: self.wheel(event, 1))
        canvas.bind("<Button-5>", lambda event: self.wheel(event, -1))
        canvas.bind("<ButtonPress-1>", self.press)
        canvas.bind("<B1-Motion>", self.motion)
        canvas.bind("<ButtonRelease-1>", self.release)

    def schedule(self):
        if self.pending is None:
            self.pending = self.canvas.after(16, self._flush)

    def _flush(self):
        self.pending = None
        self.redraw()

    def wheel(self, event, steps=None):
        plot = self.plot()
        if not plot or not (plot[0] <= event.x <= plot[2] and plot[1] <= event.y <= plot[3]):
            return
        steps = steps if steps is not None else event.delta / 120
        self.pointer(event)
        self.viewport.zoom((event.x - plot[0]) / max(1, plot[2] - plot[0]), steps)
        self.schedule()
        return "break"

    def press(self, event):
        plot = self.plot()
        if plot and plot[0] <= event.x <= plot[2] and plot[1] <= event.y <= plot[3]:
            self.drag = (event.x, self.viewport.start, self.viewport.end, plot[2] - plot[0])
            self.canvas.configure(cursor="fleur")

    def motion(self, event):
        if self.drag:
            self.pointer(event)
            x, start, end, width = self.drag
            self.viewport.pan((start, end), (event.x - x) / max(1, width))
            self.schedule()
            return "break"

    def release(self, event):
        self.drag = None
        self.canvas.configure(cursor="crosshair")

    def close(self):
        if self.pending is not None:
            self.canvas.after_cancel(self.pending)
            self.pending = None
