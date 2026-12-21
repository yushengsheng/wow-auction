"""Auction timeout through the desktop guardian, with an offline clock and launcher."""
from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from wow_auction.bridge.winbridge import SnapshotUnavailable
from wow_auction.guardian_service import GameGuardian
from tests.test_desktop import snapshot as wire_snapshot
from tests.test_guardian_service import (
    Clock, FakeLauncher, MemoryStore, PROCESS, real_driver, saved_checkpoint, snapshot,
)


def auction_frame(visible):
    current = snapshot()
    return json.dumps(wire_snapshot(ah=visible, running=True, session=current["session"],
        runId=current["runId"], runStartRequest=current["runStartRequest"],
        inventory=dict(current["inventory"], items=[])))


class AuctionTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.events, self.clock = [], Clock()
        self.launcher = FakeLauncher(self.events)
        self.store = MemoryStore(saved_checkpoint(), self.events)
        self.driver = real_driver()
        self.driver.config = self.driver.desired_config = replace(
            self.driver.config, daily_restart=False, auction_timeout_minutes=3)
        self.driver._guardian = GameGuardian(self.store, self.launcher,
            now=lambda: self.clock.instant, monotonic=lambda: self.clock.elapsed)
        self.bridge, self.client = self.driver.bridge, self.driver.client
        self.bridge.read_snapshot = Mock(side_effect=SnapshotUnavailable("reconnecting"))

    def tick(self, seconds=0):
        self.clock.advance(seconds)
        return self.driver._guardian_tick()

    def test_default_and_custom_deadlines_are_shared_by_first_and_replacement_processes(self):
        for minutes, seconds in ((None, 300), (1, 60), (8, 480)):
            with self.subTest(minutes=minutes):
                self.setUp()
                data = self.driver.config.to_dict()
                if minutes is None:
                    data.pop("auction_timeout_minutes")
                else:
                    data["auction_timeout_minutes"] = minutes
                self.driver.desired_config = self.driver.config.parse(data)
                self.tick()
                self.tick(seconds - 1)
                self.assertEqual(self.events, [])
                self.tick(1)
                self.assertEqual(self.events, [("close", PROCESS)])
                self.assertIn(f"{seconds // 60} 分钟", self.driver._guardian.message)
                self.launcher.identities = []
                self.launcher.step.stage = "launch_requested"
                self.tick(2)
                replacement = SimpleNamespace(pid=43, creation_time=789, path=PROCESS.path)
                self.launcher.identities = [replacement]
                self.launcher.step = SimpleNamespace(stage="running", message="loading", identities=(replacement,))
                self.driver._guardian_recover = Mock(return_value=False)
                self.driver._guardian_auction_snapshot = Mock(return_value=None)
                self.tick(20)
                self.tick(seconds - 1)
                self.assertNotIn(("close", replacement), self.events)
                self.tick(1)
                self.assertEqual(self.events[-1], ("close", replacement))

    def test_reconnect_closes_normally_without_hold_then_waits_for_exit(self):
        self.tick()
        self.tick(178)
        self.assertEqual(self.events, [])
        self.tick(2)
        self.tick(2)
        self.assertEqual(self.events, [("close", PROCESS)])
        self.client.hold_automation.assert_not_called()
        self.bridge.close.assert_not_called()
        self.launcher.identities = []
        self.launcher.step.stage = "launch_requested"
        self.tick(2)
        self.bridge.close.assert_called_once()
        self.assertEqual(self.events, [("close", PROCESS), ("start",)])
        self.assertEqual(self.store.state["checkpoint"], saved_checkpoint())

    def test_game_exit_during_running_waits_for_the_same_three_minute_deadline(self):
        self.tick()
        self.launcher.identities = []
        self.launcher.step.stage = "launch_requested"
        self.tick(2)
        self.tick(177)
        self.assertEqual(self.events, [])
        self.tick(1)
        self.assertEqual(self.events, [("start",)])
        self.bridge.close.assert_called_once()

    def test_windows_notice_at_timeout_is_confirmed_without_restarting_game(self):
        self.tick()
        self.launcher.probe_game_windows = Mock(return_value="dialog")
        self.launcher.confirm_game_notice = Mock(return_value=SimpleNamespace(message="ok"))
        self.tick(180)
        self.launcher.confirm_game_notice.assert_called_once_with(PROCESS)
        self.assertEqual(self.events, [])
        self.launcher.probe_game_windows.return_value = "single"
        self.tick(2)
        self.tick(178)
        self.assertEqual(self.events, [])
        self.tick(2)
        self.assertEqual(self.events, [("close", PROCESS)])

    def test_paused_or_ended_driver_never_confirms_a_system_notice(self):
        self.launcher.probe_game_windows = Mock(return_value="dialog")
        self.launcher.confirm_game_notice = Mock()
        for name, value in (("_retained_run", {"generation": 3}), ("active", False)):
            with patch.object(self.driver, name, value):
                self.tick(180)
        self.launcher.confirm_game_notice.assert_not_called()
        self.assertEqual(self.events, [])

    def test_startup_notice_then_in_game_popup_retries_on_each_new_process(self):
        self.tick()
        self.launcher.identities = []
        self.launcher.step.stage = "launch_requested"
        self.tick(180)
        self.driver._guardian_recover = Mock(return_value=False)
        self.driver._guardian_auction_snapshot = Mock(return_value=None)
        self.launcher.probe_game_windows = Mock()
        self.launcher.confirm_game_notice = Mock(return_value=SimpleNamespace(message="ok"))
        for pid in (43, 44):
            replacement = SimpleNamespace(pid=pid, creation_time=pid + 1, path=PROCESS.path)
            self.launcher.identities = [replacement]
            self.launcher.probe_game_windows.return_value = "dialog"
            self.tick(2)
            self.launcher.confirm_game_notice.assert_called_with(replacement)
            self.launcher.probe_game_windows.return_value = "single"
            self.launcher.step = SimpleNamespace(stage="running", message="loading", identities=(replacement,))
            self.tick(2)
            self.tick(178)
            self.assertNotIn(("close", replacement), self.events)
            self.tick(2)
            self.assertEqual(self.events.count(("close", replacement)), 1)
            self.launcher.identities = []
            self.launcher.step.stage = "launch_requested"
            self.tick(2)
        self.assertEqual(self.events[-1], ("start",))
        self.assertEqual(self.launcher.confirm_game_notice.call_count, 2)

    def test_old_hold_cannot_hide_mailbox_on_replacement(self):
        self.tick()
        self.tick(180)
        self.driver._guardian.ticket["holdRequired"] = True
        self.launcher.identities = []
        self.launcher.step.stage = "launch_requested"
        self.tick(2)
        replacement = SimpleNamespace(pid=43, creation_time=789, path=PROCESS.path)
        self.launcher.identities = [replacement]
        self.launcher.step = SimpleNamespace(stage="running", message="loading", identities=(replacement,))
        self.driver._guardian_recover = Mock(return_value=False)
        self.driver._guardian_auction_snapshot = Mock(return_value={"telemetry": {"mailOpen": True}})
        self.tick(2)
        self.tick(180)
        self.assertEqual(self.driver._guardian.auction_since, self.clock.elapsed)
        self.assertNotIn(("close", replacement), self.events)

    def test_retrying_normal_close_rechecks_for_recovered_auction(self):
        self.bridge.read_snapshot.side_effect = [SnapshotUnavailable("offline"), auction_frame(True)]
        self.tick()
        self.tick(180)
        self.tick(30)
        self.assertEqual(self.events, [("close", PROCESS)])
        self.assertIsNone(self.driver._guardian.ticket)

    def test_late_start_receipt_hands_control_back_to_normal_poll(self):
        self.driver._run_id = ""
        self.driver._starting = {"request": snapshot()["runStartRequest"], "submitted": True}
        self.tick()
        self.tick(180)
        self.assertEqual(self.events, [])
        self.bridge.read_snapshot = Mock(return_value=auction_frame(False))
        self.assertFalse(self.tick(5))
        self.assertIsNone(self.driver._guardian.ticket)
        self.assertEqual(self.events, [])

    def test_hung_window_cannot_restart_while_auction_frames_still_arrive(self):
        self.driver.desired_config = replace(self.driver.config, auction_timeout_minutes=1)
        self.launcher.probe_unresponsive = Mock(return_value=True)
        self.launcher.force_close_hung = Mock()
        self.tick()
        self.bridge.last_auction_at = 60
        self.tick(60)
        self.tick(58)
        self.assertEqual(self.events, [])
        self.launcher.force_close_hung.assert_not_called()
        self.tick(2)
        self.launcher.force_close_hung.assert_called_once_with(PROCESS)

    def test_open_mailbox_exempts_long_visit_then_starts_new_deadline(self):
        current = json.loads(auction_frame(False))
        current["telemetry"].update(mailVersion=1, mailOpen=True, mailBusy=False)
        self.bridge.read_snapshot.side_effect = [json.dumps(current), SnapshotUnavailable("offline")]
        self.tick()
        self.bridge.last_mailbox_at = 290
        self.tick(300)
        self.tick(170)
        self.tick(178)
        self.assertEqual(self.events, [])
        self.assertIsNone(self.driver._guardian.ticket)
        self.tick(2)
        self.assertEqual(self.events, [("close", PROCESS)])

    def test_last_auction_observation_renews_deadline_from_frame_time(self):
        self.tick()
        self.clock.advance(90)
        self.bridge.last_auction_at = self.clock.elapsed
        self.tick(90)
        self.tick(88)
        self.assertEqual(self.events, [])
        self.tick(2)
        self.assertEqual(self.events, [("close", PROCESS)])

    def test_open_auction_on_final_read_restarts_the_full_timer(self):
        self.bridge.read_snapshot.side_effect = [auction_frame(True), SnapshotUnavailable("offline")]
        self.tick()
        self.tick(180)
        self.assertIsNone(self.driver._guardian.ticket)
        self.tick(178)
        self.assertEqual(self.events, [])
        self.tick(2)
        self.assertEqual(self.events, [("close", PROCESS)])

    def test_live_addon_requires_confirmed_hold_and_checkpoint_before_close(self):
        self.bridge.read_snapshot = Mock(return_value=auction_frame(False))
        self.client.hold_automation.return_value = {"pauseRunMatched": False}
        self.tick()
        self.tick(180)
        self.client.hold_automation.assert_called_once()
        self.assertEqual(self.events, [])
        self.bridge.read_snapshot.side_effect = SnapshotUnavailable("offline")
        self.client.hold_automation.side_effect = SnapshotUnavailable("still awaiting confirmation")
        self.tick(5)
        self.assertEqual(self.events, [])
        self.bridge.read_snapshot.side_effect = self.client.hold_automation.side_effect = None
        paused = snapshot(ah=False, runPaused=True, running=False, spent=180, buyCount=18)
        paused["items"][0]["bought"] = 16
        self.client.last_snapshot = paused
        self.client.hold_automation.return_value = {"pauseRunMatched": True}
        self.tick(5)
        self.assertEqual([event[0] for event in self.events], ["save", "close"])
        self.assertEqual(self.client.hold_automation.call_args.args[1], self.driver._run_id)
        self.client.command.assert_not_called()

    def test_replacement_stuck_at_character_selection_gets_its_own_deadline(self):
        self.tick()
        self.tick(180)
        self.launcher.identities = []
        self.launcher.step.stage = "launch_requested"
        self.tick(2)
        replacement = SimpleNamespace(pid=43, creation_time=789, path=PROCESS.path)
        self.launcher.identities = [replacement]
        self.launcher.step = SimpleNamespace(stage="running", message="loading", identities=(replacement,))
        fresh = real_driver()
        self.driver.bridge, self.driver.client = fresh.bridge, fresh.client
        fresh.bridge.read_snapshot = Mock(side_effect=SnapshotUnavailable("character selection"))
        fresh.client.snapshot.side_effect = SnapshotUnavailable("character selection")
        self.tick(2)
        self.tick(178)
        self.assertNotIn(("close", replacement), self.events)
        self.tick(2)
        self.tick(2)
        self.assertEqual([e[1] for e in self.events if e[0] == "close"], [PROCESS, replacement])
        fresh.client.hold_automation.assert_not_called()
        fresh.client.command.assert_not_called()

    def test_replacement_in_world_can_retry_only_its_own_confirmed_hold(self):
        paused = snapshot(ah=False, running=False, runPaused=True, spent=180, buyCount=18)
        paused["items"][0]["bought"] = 16
        self.driver._guardian_auction_snapshot = Mock(return_value=snapshot(ah=False))
        self.client.hold_automation.return_value = {"pauseRunMatched": True}
        self.client.last_snapshot = paused
        self.tick()
        self.tick(180)
        self.assertTrue(self.driver._guardian.ticket["held"])
        self.launcher.identities = []
        self.launcher.step.stage = "launch_requested"
        self.tick(2)
        replacement = SimpleNamespace(pid=43, creation_time=789, path=PROCESS.path)
        self.launcher.identities = [replacement]
        self.launcher.step = SimpleNamespace(stage="running", message="loading", identities=(replacement,))
        self.driver._guardian_recover = Mock(return_value=False)
        current = dict(paused, session="new-session")
        self.driver._guardian_auction_snapshot.return_value = current
        self.tick(2)
        self.tick(179)
        self.assertNotIn(("close", replacement), self.events)
        with patch.dict(self.driver._guardian.ticket, held=False):
            self.tick(1)
            self.assertNotIn(("close", replacement), self.events)
        for change in (dict(runId="other"), dict(runStartRequest="other"), dict(runPaused=False),
                       dict(inventory=dict(current["inventory"], identity="Player-other")),
                       dict(guardian=dict(current["guardian"], progressRevision=1)), dict(spent=179),
                       dict(running=True), dict(transaction=True), dict(unknown=True),
                       dict(pendingTx={"kind": "buy"}), dict(execution={"draining": True})):
            with self.subTest(change=change):
                self.driver._guardian_auction_snapshot.return_value = dict(current, **change)
                self.tick(5)
                self.assertNotIn(("close", replacement), self.events)
        self.driver._guardian_auction_snapshot.return_value = current
        with patch.dict(self.driver.ledger.state, pending={"pending": "confirm"}):
            self.tick(5)
            self.assertNotIn(("close", replacement), self.events)
        self.tick(5)
        self.assertEqual(self.events[-1], ("close", replacement))
        self.assertEqual(self.client.hold_automation.call_count, 1)
        self.client.command.assert_not_called()

    def test_new_generation_does_not_inherit_elapsed_time(self):
        self.tick()
        self.driver.active_generation = self.driver.emergency.generation = 4
        self.store.state["checkpoint"]["generation"] = 4
        self.tick(180)
        self.tick(178)
        self.assertEqual(self.events, [])
        self.tick(2)
        self.assertEqual(self.events, [("close", PROCESS)])

    def test_unexpected_exit_during_loading_does_not_bypass_timeout(self):
        self.tick()
        self.launcher.identities = []
        self.launcher.step.stage = "launch_requested"
        self.tick(180)
        replacement = SimpleNamespace(pid=44, creation_time=789, path=PROCESS.path)
        self.launcher.identities = [replacement]
        self.launcher.step = SimpleNamespace(stage="running", message="loading", identities=(replacement,))
        self.driver._guardian_recover = Mock(return_value=False)
        self.tick(2)
        self.launcher.identities = []
        self.launcher.step.stage = "launch_requested"
        self.tick(178)
        self.assertEqual(self.events.count(("start",)), 2)
        self.tick(2)
        self.assertEqual(self.events.count(("start",)), 3)

    def test_pause_end_and_mailbox_discard_elapsed_time(self):
        self.tick()
        for name, value in (("_retained_run", {"generation": 3}), ("active", False), ("mailbox_busy", True)):
            with self.subTest(name=name):
                with patch.object(self.driver, name, value, create=True):
                    self.tick(180)
                self.tick(2)
                self.assertEqual(self.events, [])
        self.tick(180)
        self.assertEqual(self.events, [("close", PROCESS)])

    def test_f12_during_launcher_verification_cancels_close(self):
        def cancel():
            self.driver.emergency.latched.set()
            return True

        self.launcher.preflight = Mock(side_effect=cancel)
        self.tick()
        self.tick(180)
        self.launcher.preflight.assert_called_once()
        self.assertEqual(self.events, [])
        self.client.hold_automation.assert_not_called()

    def test_wrong_generation_process_or_incomplete_checkpoint_never_closes(self):
        saved = saved_checkpoint()
        for change in ({"generation": 2}, {"process": dict(saved["process"], creation=99)}, {"rows": []}):
            with self.subTest(field=next(iter(change))):
                self.driver._guardian.cancel()
                self.store.state["checkpoint"] = dict(saved, **change)
                self.tick()
                self.tick(180)
                self.assertEqual(self.events, [])
                self.client.hold_automation.assert_not_called()
