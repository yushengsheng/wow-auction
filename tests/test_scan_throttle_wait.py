"""API readiness and legacy cooldown frames stay bounded and cancellable."""
import unittest
from unittest.mock import Mock, patch

from wow_auction import desktop
from tests.test_desktop import snapshot
from tests.test_hot_update import driver


class ScanWaitTests(unittest.TestCase):
    def setUp(self):
        self.now = 0

    def delay(self, seconds):
        self.now += seconds

    def frame(self, phase="scanning", item_id=1, remaining=0):
        return snapshot(phase=phase, execution={"itemId": item_id, "throttleRemaining": remaining})

    def wait(self, read, initial=None, guard=None, ids=(1, 2), notify=None):
        with patch.object(desktop.time, "monotonic", side_effect=lambda: self.now):
            return desktop._wait_scan_result(initial or self.frame(), read, self.delay, ids, guard=guard, notify=notify)

    def test_full_minute_cooldown_does_not_complete_or_consume_query_budget(self):
        def read():
            if self.now < 60:
                return self.frame("throttled", 2, 60 - int(self.now))
            return self.frame("scanning" if self.now < 100 else "idle", 2)
        result = self.wait(read, self.frame("throttled", 2, 60))
        self.assertEqual(result["phase"], "idle")
        self.assertEqual(self.now, 100)

    def test_new_configured_items_allow_a_large_scan_to_finish(self):
        def read():
            return self.frame("idle" if self.now >= 200 else "scanning", min(4, int(self.now // 50) + 1))
        self.assertEqual(self.wait(read, ids=(1, 2, 3, 4))["phase"], "idle")
        self.assertEqual(self.now, 200)

    def test_readiness_wait_does_not_complete_or_consume_the_result_deadline(self):
        def read():
            return self.frame("waiting_api" if self.now < 118 else "scanning" if self.now < 160 else "idle")
        self.assertEqual(self.wait(read, self.frame("waiting_api"), ids=(1,))["phase"], "idle")
        self.assertEqual(self.now, 160)

    def test_frozen_readiness_wait_allows_lua_timeout_and_publication_before_126_seconds(self):
        with self.assertRaisesRegex(desktop.ValidationError, "未就绪|未恢复|没有有效进展"):
            self.wait(lambda: self.frame("waiting_api"), self.frame("waiting_api"))
        self.assertEqual(self.now, 126)

    def test_long_one_shot_wait_has_visible_notice_and_does_not_cancel_at_sixty(self):
        notices = []
        result = self.wait(lambda: self.frame("waiting_api" if self.now < 100 else "idle"),
                           self.frame("waiting_api"), ids=(1,), notify=notices.append)
        self.assertEqual(result["phase"], "idle")
        self.assertEqual(self.now, 100)
        self.assertTrue(any("接口就绪" in notice for notice in notices))
        self.assertNotRegex(" ".join(notices), "60秒.*取消")

    def test_next_item_gets_a_new_readiness_wait_window(self):
        def read():
            return self.frame("waiting_api", 1 if self.now < 100 else 2) if self.now < 200 else self.frame("idle", 2)
        self.assertEqual(self.wait(read, self.frame("waiting_api"), ids=(1, 2))["phase"], "idle")
        self.assertEqual(self.now, 200)

    def test_plugin_readiness_timeout_is_an_error_not_scan_completion(self):
        def read():
            return snapshot(phase="error", error="接口未就绪超时") if self.now >= 120 else self.frame("waiting_api")
        with self.assertRaisesRegex(desktop.ValidationError, "查价失败.*未就绪超时"):
            self.wait(read, self.frame("waiting_api"))
        self.assertEqual(self.now, 120)

    def test_stop_is_checked_during_readiness_wait_before_another_read(self):
        reads = Mock(return_value=self.frame("waiting_api"))
        def guard():
            if self.now:
                raise desktop.InputStopped("F12")
        with self.assertRaises(desktop.InputStopped):
            self.wait(reads, self.frame("waiting_api"), guard=guard)
        reads.assert_not_called()

    def test_frozen_countdown_and_repeated_cooldown_resets_are_bounded(self):
        with self.assertRaises(desktop.ValidationError):
            self.wait(lambda: self.frame("throttled", 1, 60), self.frame("throttled", 1, 60), ids=(1,))
        self.assertLessEqual(self.now, 180)
        self.now = 0
        with self.assertRaises(desktop.ValidationError):
            self.wait(lambda: self.frame("throttled" if int(self.now) % 4 else "scanning", 1, 60), ids=(1,))
        self.assertLessEqual(self.now, 180)

    def test_stop_is_checked_during_cooldown_before_another_read(self):
        reads = Mock(return_value=self.frame("throttled", 1, 58))
        def guard():
            if self.now:
                raise desktop.InputStopped("F12")
        with self.assertRaises(desktop.InputStopped):
            self.wait(reads, self.frame("throttled", 1, 60), guard=guard)
        reads.assert_not_called()

    def test_automatic_wait_does_not_leave_a_stale_status_after_recovery(self):
        run = driver()
        for phase in ("waiting_api", "scanning", "interval"):
            run.client.snapshot.return_value = snapshot(running=True, phase=phase)
            run._poll()
        self.assertTrue(run.active)
        run.notify.assert_not_called()

    def test_closing_house_during_one_shot_scan_is_not_success(self):
        run = driver()
        run.active = False
        run._ensure_bridge = Mock()
        run.client.command.side_effect = [self.frame("idle"), self.frame()]
        run.client.snapshot.return_value = snapshot(ah=False, phase="wait")
        with self.assertRaisesRegex(desktop.ValidationError, "查价中断"):
            run._job("one-shot", "SCAN", run.config, 0, True)
        self.assertFalse(run.active)

    def test_driver_scan_entry_waits_until_idle_while_staying_inactive(self):
        run = driver()
        run.active = False
        run._ensure_bridge = Mock()
        run.bridge.wait_ready = Mock()
        run.bridge.delay.side_effect = self.delay
        def command(operation, *args, **kwargs):
            return self.frame("waiting_api", 3372) if operation == "SCAN" else self.frame("idle", 3372)
        run.client.command.side_effect = command
        run.client.snapshot.side_effect = lambda: self.frame("idle" if self.now >= 100 else "waiting_api", 3372)
        with patch.object(desktop.time, "monotonic", side_effect=lambda: self.now):
            result = run._job("one-shot", "SCAN", run.config, 0, True)
        self.assertEqual(result["phase"], "idle")
        self.assertEqual(self.now, 100)
        self.assertFalse(run.active)
        self.assertTrue(any("接口就绪" in str(call) for call in run.notify.call_args_list))
        self.assertFalse(any("限流" in str(call) for call in run.notify.call_args_list))
