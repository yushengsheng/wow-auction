"""Checks for the auction worker's single-item mailbox visit."""
from dataclasses import replace
import unittest
from unittest.mock import Mock, patch

from tests.test_mailbox import FakeBridge, attachment, rule
from wow_auction.auto_pickup import pickup_requested, return_to_auction, run_pickup
from wow_auction.bridge.winbridge import BridgeError, InputStopped, SnapshotUnavailable
from wow_auction.config import Config, Rule
from wow_auction.mailbox_service import MailboxClient, MailboxError
from wow_auction.reentry_service import ReentryClient, ReentryError
from wow_auction.validation import ValidationError


class AutoPickupTests(unittest.TestCase):
    def setUp(self):
        self.config = Config(auto_pickup=True, pickup_quantity=3, rules=(Rule(2770),))
        self.current = dict(pickupItemId=2770, execution=dict(itemId=2770, stage="queued"),
            ah=True, running=True, runActive=True, runPaused=False, phase="idle", pending="",
            transaction=False, unknown=False, session="mailbox-fixture", seq=1, items=[])
        self.bridge = FakeBridge([attachment(1, 2), attachment(2, 2), attachment(3, 1, item_id=999)])
        self.bridge.data.update(runId="original", runPaused=True, runActive=True,
                                running=False, transaction=False, pendingTx={})
        self.bridge.data["telemetry"]["mailBusy"] = False
        self.bridge.stop_snapshot = Mock(wraps=self.bridge.read_snapshot)

    def test_wait_for_market_transfer_and_eligible_sell_cursor(self):
        self.assertTrue(pickup_requested(self.config, self.current))
        for change in (dict(auctionMarket=dict(status="complete", queryReleased=True)),
                       dict(phase="ready"), dict(pendingTx={"itemId": 2770}), dict(pickupItemId=999)):
            self.assertFalse(pickup_requested(self.config, dict(self.current, **change)))
        for config in (replace(self.config, auto_pickup=False), replace(self.config, rules=(Rule(2770, sellEnabled=False),))):
            self.assertFalse(pickup_requested(config, self.current))

    def test_user_stop_after_submission_observes_one_receipt_and_no_later_input(self):
        self.bridge.on_take = lambda bridge: setattr(bridge, "cancelled", True)
        client = MailboxClient(self.bridge, paused_run="original", cancelled=lambda: self.bridge.cancelled)
        result = client.execute("MAILTAKE", [rule()], "trip")
        self.assertEqual((result["status"], result["receivedCount"]), ("stopped", 2))
        self.bridge.stop_snapshot.assert_called_once()
        self.assertEqual(len(self.bridge.takes), 1)

    def test_another_run_cannot_read_or_claim_mail(self):
        client = MailboxClient(self.bridge, paused_run="other")
        with self.assertRaises(MailboxError):
            client.execute("MAILTAKE", [rule()], "trip")
        self.assertEqual(self.bridge.commands, [])

    def test_unreadable_mail_after_submission_waits_for_idle_then_resumes_once(self):
        driver = Mock(config=self.config, active_generation=4, active=True, bridge=self.bridge,
                      mailbox_profit=None, _run_id="original")
        driver.client.hold_automation.return_value = dict(self.bridge.data, pauseRunMatched=True)
        driver.client.command.return_value = dict(self.bridge.data, running=True, runPaused=False)
        self.bridge.data["execution"] = self.current["execution"]
        switch = ReentryClient(self.bridge, clock=lambda: self.bridge.now)
        switch.open_mailbox = Mock()
        switch.open_auction = Mock(return_value=True)

        def lose_receipt(bridge):
            bridge.data["mail"] = None
            bridge.data["telemetry"]["mailBusy"] = True
            def tick(seconds):
                bridge.now += seconds
                bridge.data["telemetry"]["mailBusy"] = bridge.now < 8
            bridge.delay = tick

        self.bridge.on_take = lose_receipt
        with patch("wow_auction.auto_pickup.ReentryClient", return_value=switch):
            run_pickup(driver, self.current)
        self.assertEqual(len(self.bridge.takes), 1)
        self.assertGreaterEqual(self.bridge.now, 8)
        driver._guardian.reset_auction_timer.assert_called_once_with()
        switch.open_auction.assert_called_once()
        driver.hold.assert_not_called()
        driver.client.command.assert_called_once_with("RESUME", self.config, run_id="original",
                                                      guard=driver._check_generation, resume_paused=True)
        self.assertEqual(driver._on_event.call_args.args[0], "action_failed")

    def test_mail_wait_times_out_or_stops_on_cancel_and_identity_change(self):
        for case, error in (("busy", ValidationError), ("cancel", ReentryError),
                            ("session", ReentryError), ("runId", ValidationError)):
            with self.subTest(case=case):
                bridge = FakeBridge()
                bridge.data.update(runId="original", runActive=True, runPaused=True, running=False, ah=True)
                bridge.data["telemetry"]["mailBusy"] = True
                switch = ReentryClient(bridge, clock=lambda: bridge.now, cancelled=lambda: bridge.cancelled)
                switch.open_auction = Mock()
                def tick(seconds):
                    bridge.now += seconds
                    if case == "cancel":
                        bridge.cancelled = True
                    elif case != "busy":
                        bridge.data[case] = "changed"
                        bridge.data["telemetry"]["mailBusy"] = False
                bridge.delay = tick
                with self.assertRaises(error):
                    return_to_auction(switch, "original")
                switch.open_auction.assert_not_called()
                self.assertLess(bridge.now, 10.2 if case == "busy" else .2)

    def test_transient_return_read_retries_but_stop_and_connection_loss_propagate(self):
        for error in (BridgeError, InputStopped, SnapshotUnavailable):
            switch = ReentryClient(self.bridge)
            switch.read = Mock(side_effect=[error(), self.bridge.data])
            switch.open_auction = Mock(return_value=True)
            if error is BridgeError:
                return_to_auction(switch, "original")
                switch.open_auction.assert_called_once()
            else:
                with self.assertRaises(error):
                    return_to_auction(switch, "original")
                switch.open_auction.assert_not_called()

    @patch("wow_auction.auto_pickup.ReentryClient")
    @patch("wow_auction.auto_pickup.return_to_auction")
    @patch("wow_auction.auto_pickup._take")
    def test_guardian_retries_return_without_taking_or_pausing_again(self, take, back, entry):
        driver = Mock(config=replace(self.config, auto_reentry=True), active_generation=4,
                      active=True, bridge=self.bridge, _run_id="original")
        driver.client.hold_automation.return_value = dict(self.bridge.data, pauseRunMatched=True)
        driver.client.command.return_value = dict(self.bridge.data, running=True, runPaused=False)
        back.side_effect = [ReentryError("游戏连接中断"), None]
        with self.assertRaises(SnapshotUnavailable):
            run_pickup(driver, self.current)
        self.assertEqual(driver._pickup_return, (4, self.current["session"], "original"))
        driver.hold.assert_not_called()
        run_pickup(driver, dict(self.current, running=False, runPaused=True), returning=True)
        self.assertIsNone(driver._pickup_return)
        take.assert_called_once()
        driver.client.hold_automation.assert_called_once()
        driver.client.command.assert_called_once()

    @patch("wow_auction.auto_pickup.ReentryClient")
    def test_normal_visit_and_recovery_never_repeat_a_take(self, entry):
        driver = Mock(config=self.config, active_generation=4, active=True, bridge=self.bridge,
                      mailbox_profit=None, _run_id="original")
        switch = entry.return_value
        switch.cancelled.return_value = False
        switch.read.return_value = dict(self.bridge.data, execution=self.current["execution"],
                                        inventory=dict(items=[dict(itemId=2770, bag=2)]))
        driver.client.hold_automation.return_value = dict(self.bridge.data, pauseRunMatched=True)
        driver.client.command.return_value = dict(self.bridge.data, running=True, runPaused=False)
        run_pickup(driver, self.current)
        self.assertEqual([row["itemId"] for row in self.bridge.data["mail"]["rows"]], [2770, 999])
        driver.hold.assert_not_called()
        driver.client.command.assert_called_once_with("RESUME", self.config, run_id="original",
                                                      guard=driver._check_generation, resume_paused=True)
        run_pickup(driver, dict(self.current, ah=False, runPaused=True, running=False), returning=True)
        switch.open_mailbox.assert_called_once()
        self.assertEqual(len(self.bridge.takes), 1)
        self.assertEqual(switch.open_auction.call_count, 2)
