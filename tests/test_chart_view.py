"""Headless chart navigation boundaries; no files or Tk windows."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from wow_auction.ui.chart_view import ChartViewport, ChartInteraction


class ViewportTests(unittest.TestCase):
    def test_zoom_keeps_mouse_time_anchor(self):
        view = ChartViewport(0, 3600)
        anchor = 3600 * .3
        view.zoom(.3, 2)
        self.assertAlmostEqual(view.start + .3 * (view.end - view.start), anchor)
        self.assertFalse(view.follow_latest)

    def test_pan_uses_drag_start_and_clamps_loaded_bounds(self):
        view = ChartViewport(0, 3600)
        view.zoom(.5, 2)
        initial = view.start, view.end
        view.pan(initial, .1)
        first = view.start
        view.pan(initial, .1)
        self.assertEqual(view.start, first)
        view.pan(initial, 100)
        self.assertEqual(view.start, 0)
        view.pan(initial, -100)
        self.assertEqual(view.end, 3600)

    def test_latest_keeps_zoom_while_reset_returns_entire_window(self):
        view = ChartViewport(0, 3600)
        view.zoom(.2, 3)
        span = view.end - view.start
        view.latest()
        self.assertEqual(view.end, 3600)
        self.assertAlmostEqual(view.end - view.start, span)
        view.update_bounds(60, 3660)
        self.assertEqual(view.end, 3660)
        view.reset()
        self.assertEqual((view.start, view.end), (60, 3660))

    def test_new_samples_do_not_move_user_panned_view(self):
        view = ChartViewport(0, 3600)
        view.zoom(.5, 2)
        before = view.start, view.end
        view.update_bounds(60, 3660)
        self.assertEqual((view.start, view.end), before)

    def test_extreme_zoom_stays_bounded(self):
        view = ChartViewport(0, 1800)
        for _ in range(100):
            view.zoom(.5, 10)
        self.assertGreaterEqual(view.end - view.start, 60)
        for _ in range(100):
            view.zoom(.5, -10)
        self.assertEqual((view.start, view.end), (0, 1800))

    def test_gestures_coalesce_redraw_and_do_not_fetch_data(self):
        canvas, redraw = Mock(), Mock()
        canvas.after.return_value = "timer1"
        view = ChartViewport(0, 3600)
        interaction = ChartInteraction(canvas, view, lambda: (100, 20, 900, 300), redraw)
        event = SimpleNamespace(x=500, y=150, delta=120)
        for _ in range(10):
            interaction.wheel(event)
        canvas.after.assert_called_once()
        redraw.assert_not_called()
        callback = canvas.after.call_args.args[1]
        callback()
        redraw.assert_called_once()
        canvas.event_generate.assert_not_called()

    def test_wheel_outside_plot_does_not_accidentally_zoom(self):
        canvas, redraw = Mock(), Mock()
        view = ChartViewport(0, 3600)
        interaction = ChartInteraction(canvas, view, lambda: (100, 20, 900, 300), redraw)
        for x, y in ((99, 100), (901, 100), (500, 19), (500, 301)):
            interaction.wheel(SimpleNamespace(x=x, y=y, delta=120))
        self.assertEqual((view.start, view.end), (0, 3600))
        canvas.after.assert_not_called()


if __name__ == "__main__":
    unittest.main()
