"""Native health results drive restart state transitions without live game access."""
import copy
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from wow_auction.guardian_service import GameGuardian, GuardianError
from wow_auction.bridge.launcher_bridge import LauncherError
from wow_auction.bridge.winbridge import InputStopped
from tests.test_guardian_service import Clock, FakeLauncher, MemoryStore, PROCESS, fake_driver, real_driver, saved_checkpoint


class HungLauncher(FakeLauncher):
    def __init__(self, events):
        super().__init__(events)
        self.unresponsive = True
        self.health_error = None

    def probe_unresponsive(self, identity, *, group=None):
        self.events.append(("health", identity))
        if self.health_error:
            raise self.health_error
        return self.unresponsive

    def force_close_hung(self, identity, *, group=None):
        self.events.append(("force", identity))
        return SimpleNamespace(stage="force_close_requested")


class HealthRestartIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.events, self.clock = [], Clock()
        self.launcher = HungLauncher(self.events)
        self.store = MemoryStore(saved_checkpoint(), self.events)
        self.driver = fake_driver(self.events)
        self.driver.config = self.driver.desired_config = replace(
            self.driver.config, daily_restart=False, auction_timeout_minutes=3)
        self.driver._guardian_quiesce_hung = Mock(side_effect=lambda ticket: self.events.append(("quiesce_hung",)))
        self.guardian = GameGuardian(self.store, self.launcher,
            now=lambda: self.clock.instant, monotonic=lambda: self.clock.elapsed)

    def observe_for(self, seconds):
        for _ in range(seconds // 2):
            self.guardian.tick(self.driver)
            self.clock.advance(2)

    def test_hung_duplicate_left_after_original_exits_does_not_block_restart(self):
        other = SimpleNamespace(pid=43, creation_time=11, path=PROCESS.path)
        self.launcher.identities = [PROCESS, other]
        self.guardian.tick(self.driver)
        self.launcher.identities = [other]
        self.clock.advance(2)
        self.observe_for(180)
        self.assertNotIn(("force", other), self.events)
        self.guardian.tick(self.driver)
        self.assertIn(("force", other), self.events)
        self.driver._guardian_quiesce_hung.assert_not_called()
        self.launcher.identities = []
        self.clock.advance(2)
        self.guardian.tick(self.driver)
        self.driver._guardian_recover.assert_called_once()

    def test_two_hung_clients_recheck_independently_before_closing(self):
        other = SimpleNamespace(pid=43, creation_time=11, path=PROCESS.path)
        self.launcher.identities = [PROCESS, other]
        self.guardian.tick(self.driver)
        self.clock.advance(2)
        self.observe_for(180)
        self.launcher.probe_unresponsive = Mock(side_effect=lambda item, **kw: item == PROCESS)
        self.guardian.tick(self.driver)
        self.assertEqual([e for e in self.events if e[0] == "force"], [("force", PROCESS)])
        self.driver._guardian_quiesce_hung.assert_called_once()
        self.driver._guardian_recover.assert_not_called()

    def test_180_seconds_quiesce_then_force_once_and_wait_old_process_gone(self):
        self.observe_for(180)
        self.assertFalse(any(event[0] == "force" for event in self.events))
        self.assertTrue(self.guardian.tick(self.driver))
        actions = [event[0] for event in self.events if event[0] != "health"]
        self.assertEqual(actions, ["quiesce_hung", "force"])
        self.driver._guardian_quiesce.assert_not_called()
        self.driver._guardian_recover.assert_not_called()
        self.clock.advance(2)
        self.guardian.tick(self.driver)
        self.assertEqual(sum(event[0] == "force" for event in self.events), 1)
        self.launcher.identities = []
        self.clock.advance(2)
        self.guardian.tick(self.driver)
        self.assertEqual([event[0] for event in self.events if event[0] != "health"],
                         ["quiesce_hung", "force", "gone", "start", "recover"])
        self.assertIsNone(self.guardian.ticket)
        self.assertIsNone(self.guardian.hang_timer.started_at)

    def test_configured_minutes_control_the_live_threshold(self):
        self.driver.desired_config = replace(self.driver.config, auction_timeout_minutes=5)
        self.observe_for(300)
        self.assertFalse(any(event[0] == "force" for event in self.events))
        self.assertTrue(self.guardian.tick(self.driver))
        self.assertEqual(sum(event[0] == "force" for event in self.events), 1)

    def test_daily_restart_with_blocked_hold_still_detects_the_original_hang(self):
        run = real_driver()
        run._guardian = self.guardian
        run._guardian_quiesce = Mock(side_effect=GuardianError("hold unavailable"))
        run._guardian_quiesce_hung = self.driver._guardian_quiesce_hung
        self.assertFalse(run._guardian_tick())
        self.clock.advance(60)  # 22:00, one minute into the hang
        for _ in range(48):  # Four more minutes to reach the default five-minute threshold.
            self.assertTrue(run._guardian_tick())
            self.clock.advance(5)
        self.assertTrue(run._guardian_quiesce.called)
        self.assertFalse(any(e[0] == "force" for e in self.events))
        self.assertTrue(run._guardian_tick())
        run._guardian_quiesce_hung.assert_called_once()
        self.assertEqual([e[0] for e in self.events if e[0] != "health"], ["quiesce_hung", "save", "force"])
        self.assertEqual(self.store.state["lastDaily"], self.clock.instant.date().isoformat())

    def test_recovery_while_planned_close_is_pending_preserves_the_confirmed_hold(self):
        self.driver._guardian_quiesce.side_effect = lambda ticket: ticket.update(held=True)
        self.launcher.preflight = Mock(side_effect=[False, False, True])
        self.guardian.request_restart(self.driver.active_generation)
        self.assertTrue(self.guardian.tick(self.driver))
        ticket = self.guardian.ticket
        self.clock.advance(180)
        self.assertTrue(self.guardian.tick(self.driver))
        self.launcher.unresponsive = False
        self.clock.advance(2)
        self.assertTrue(self.guardian.tick(self.driver))
        self.clock.advance(2)
        self.assertTrue(self.guardian.tick(self.driver))
        self.assertIs(self.guardian.ticket, ticket)
        self.assertTrue(ticket["held"])
        self.driver._guardian_quiesce.assert_called_once()
        self.driver._guardian_quiesce_hung.assert_not_called()
        self.assertEqual([e[0] for e in self.events if e[0] != "health"], ["close"])

    def test_interrupted_probe_after_threshold_restarts_the_full_timer_without_rearchiving(self):
        for phase in ("preflight", "archived", "native"):
            with self.subTest(phase=phase):
                self.setUp()
                self.observe_for(180)
                error = LauncherError("window unavailable")
                if phase == "preflight":
                    self.launcher.preflight = Mock(side_effect=[False, True])
                    self.guardian.tick(self.driver)
                    self.launcher.health_error = error
                    self.clock.advance(2)
                    self.guardian.tick(self.driver)
                elif phase == "archived":
                    self.driver._guardian_quiesce_hung.side_effect = lambda ticket: setattr(
                        self.launcher, "health_error", error)
                    self.guardian.tick(self.driver)
                else:
                    with patch.object(self.launcher, "force_close_hung", side_effect=error):
                        with self.assertRaises(LauncherError):
                            self.guardian.tick(self.driver)
                ticket = self.guardian.ticket
                self.assertIsNotNone(ticket)
                self.launcher.health_error = None
                self.clock.advance(2)
                self.observe_for(180)
                self.assertFalse(any(e[0] == "force" for e in self.events))
                self.guardian.tick(self.driver)
                self.assertIs(self.guardian.ticket, ticket)
                self.driver._guardian_quiesce_hung.assert_called_once()
                self.assertEqual(self.events[-1], ("force", PROCESS))

    def test_loading_probe_interrupted_during_preflight_cannot_force_on_next_tick(self):
        ticket = {"launchedHere": True}
        self.launcher.preflight = Mock(side_effect=[False, True])
        self.assertFalse(self.guardian._loading_hung(self.driver, ticket, PROCESS, 1))
        self.clock.advance(60)
        self.assertTrue(self.guardian._loading_hung(self.driver, ticket, PROCESS, 1))
        self.launcher.health_error = LauncherError("probe unavailable")
        self.clock.advance(2)
        self.assertFalse(self.guardian._loading_hung(self.driver, ticket, PROCESS, 1))
        self.launcher.health_error = None
        self.clock.advance(2)
        self.assertFalse(self.guardian._loading_hung(self.driver, ticket, PROCESS, 1))
        self.assertFalse(any(e[0] == "force" for e in self.events))
        self.clock.advance(60)
        self.assertTrue(self.guardian._loading_hung(self.driver, ticket, PROCESS, 1))
        self.assertEqual(self.events[-1], ("force", PROCESS))

    def test_hang_while_loading_a_replacement_before_resume_restarts_same_ticket(self):
        original = self.launcher.identities
        running = self.launcher.step
        self.launcher.identities = []
        self.launcher.step = SimpleNamespace(stage="launch_requested", message="已提交启动")
        self.assertTrue(self.guardian.tick(self.driver))
        ticket = self.guardian.ticket
        self.launcher.identities = original
        self.launcher.step = running
        self.driver._guardian_recover.side_effect = [False, False, True]
        self.clock.advance(2)
        self.assertTrue(self.guardian.tick(self.driver))
        self.clock.advance(2)
        self.assertTrue(self.guardian.tick(self.driver))
        self.clock.advance(180)
        self.assertTrue(self.guardian.tick(self.driver))
        self.assertEqual(sum(event[0] == "force" for event in self.events), 1)
        self.launcher.identities = []
        self.clock.advance(2)
        self.assertTrue(self.guardian.tick(self.driver))
        self.assertIsNone(self.guardian.ticket)
        self.assertIs(self.driver._guardian_recover.call_args.args[0], ticket)

    def test_healthy_unknown_identity_or_pause_breaks_continuity(self):
        for change in ("healthy", "unknown", "identity", "pause"):
            with self.subTest(change=change):
                self.setUp()
                self.observe_for(178)
                if change == "healthy":
                    self.launcher.unresponsive = False
                elif change == "unknown":
                    self.launcher.health_error = RuntimeError("native window unavailable")
                elif change == "identity":
                    self.launcher.identities = [SimpleNamespace(pid=43, creation_time=123457, path=PROCESS.path)]
                else:
                    self.driver._guardian_cancelled.return_value = True
                self.guardian.tick(self.driver)
                self.launcher.unresponsive, self.launcher.health_error = True, None
                self.driver._guardian_cancelled.return_value = False
                self.clock.advance(2)
                self.guardian.tick(self.driver)
                self.assertFalse(any(event[0] == "force" for event in self.events))

    def test_missing_partial_or_wrong_process_checkpoint_never_force_closes(self):
        for mutation in ("missing", "partial", "process", "generation", "rules"):
            with self.subTest(mutation=mutation):
                self.setUp()
                self.observe_for(180)
                saved = self.store.state["checkpoint"]
                if mutation == "missing":
                    self.store.state["checkpoint"] = None
                elif mutation == "partial":
                    saved["complete"] = False
                elif mutation == "process":
                    saved["process"]["creation"] += 1
                elif mutation == "generation":
                    saved["generation"] += 1
                else:
                    saved["rows"] = []
                with self.assertRaises(GuardianError):
                    self.guardian.tick(self.driver)
                self.assertFalse(any(event[0] == "force" for event in self.events))

    def test_recovered_native_window_between_checkpoint_and_force_is_not_killed(self):
        self.observe_for(180)
        self.driver._guardian_quiesce_hung.side_effect = lambda ticket: setattr(self.launcher, "unresponsive", False)
        self.assertFalse(self.guardian.tick(self.driver))
        self.assertFalse(any(event[0] == "force" for event in self.events))
        self.assertIsNone(self.guardian.ticket)

    def test_recovery_during_launcher_checks_does_not_archive_pending_orders(self):
        self.observe_for(180)
        self.launcher.preflight = Mock(side_effect=lambda: setattr(self.launcher, "unresponsive", False) or True)
        self.assertFalse(self.guardian.tick(self.driver))
        self.driver._guardian_quiesce_hung.assert_not_called()
        self.assertFalse(any(event[0] == "force" for event in self.events))

    def test_archive_failure_or_stop_prevents_force_close(self):
        for error in (GuardianError("archive unavailable"), InputStopped("F12")):
            with self.subTest(error=error):
                self.setUp()
                self.observe_for(180)
                self.driver._guardian_quiesce_hung.side_effect = error
                with self.assertRaises(type(error)):
                    self.guardian.tick(self.driver)
                self.assertFalse(any(event[0] == "force" for event in self.events))

    def test_force_close_wait_keeps_checking_after_four_minutes_without_second_termination(self):
        self.observe_for(180)
        self.guardian.tick(self.driver)
        self.clock.advance(240)
        self.assertTrue(self.guardian.tick(self.driver))
        self.assertIsNotNone(self.guardian.ticket)
        self.assertEqual(sum(event[0] == "force" for event in self.events), 1)


class HungCheckpointTests(unittest.TestCase):
    def test_unpaid_quote_clears_without_an_order_or_counter_change(self):
        run = real_driver()
        run.ledger.state["pending"] = dict(session="old-session", actionId="7", pending="buy",
            intent=dict(itemId=3372, qty=2, total=20, price=10))
        run._abnormal_orders = Mock()
        run._guardian_quiesce_hung(dict(identity=PROCESS, generation=3, checkpoint=saved_checkpoint()))
        run.client._archive_pending.assert_not_called()
        run._abnormal_orders.identities.assert_not_called()
        self.assertIsNone(run.ledger.state["pending"])

    def test_pending_is_durably_archived_and_checkpoint_keeps_original_baselines(self):
        run, saved = real_driver(), saved_checkpoint()
        pending = dict(session="old-session", actionId="7", pending="confirm",
                       intent=dict(itemId=3372, qty=2, total=20, price=10))
        run.ledger.state["pending"] = copy.deepcopy(pending)
        run.ledger.state["counterScope"].update(spent=200, buyCount=20, bought={"3372": 18})
        run._abnormal_orders = Mock()
        run._abnormal_orders.identities.return_value = {(pending["session"], pending["actionId"])}
        ticket = dict(identity=PROCESS, generation=3, checkpoint=saved)
        run._guardian_quiesce_hung(ticket)
        run.client.hold_automation.assert_not_called()
        run.client.snapshot.assert_not_called()
        run.client._archive_pending.assert_called_once()
        self.assertIsNone(run.ledger.state["pending"])
        complete = ticket["checkpoint"]
        self.assertEqual((complete["spent"], complete["buyCount"], complete["rows"][0]["bought"]), (200, 20, 18))
        self.assertEqual((complete["spentBase"], complete["buyCountBase"], complete["rows"][0]["boughtBase"]), (100, 10, 9))
        self.assertFalse(ticket["held"])
        self.assertTrue(ticket["hungQuiesced"])
        self.assertEqual(run._guardian.store.state["checkpoint"], complete)

    def test_missing_archive_receipt_preserves_pending_and_does_not_save_checkpoint(self):
        run = real_driver()
        pending = dict(session="old-session", actionId="7", pending="confirm",
                       intent=dict(itemId=3372, qty=2, total=20, price=10))
        run.ledger.state["pending"] = copy.deepcopy(pending)
        run._abnormal_orders = Mock()
        run._abnormal_orders.identities.return_value = set()
        with self.assertRaises(GuardianError):
            run._guardian_quiesce_hung(dict(identity=PROCESS, generation=3, checkpoint=saved_checkpoint()))
        self.assertEqual(run.ledger.state["pending"], pending)
        self.assertEqual(run._guardian.store.events, [])

    def test_f12_prevents_any_archive_or_checkpoint_change(self):
        run = real_driver()
        run.emergency.latched.set()
        with self.assertRaises(InputStopped):
            run._guardian_quiesce_hung(dict(identity=PROCESS, generation=3, checkpoint=saved_checkpoint()))
        run.client._archive_pending.assert_not_called()
        self.assertEqual(run._guardian.store.events, [])


if __name__ == "__main__":
    unittest.main()
