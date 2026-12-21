"""Timer and safe-point tests for automatic sale-money collection."""
import queue
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wow_auction.auto_pickup import run_money_collection
from wow_auction.bridge.winbridge import SnapshotUnavailable
from wow_auction.config import Config
from wow_auction.desktop import Driver, ValidationError
from wow_auction.market_service import MarketService
from wow_auction.protocol import check_config_capabilities
from wow_auction.reentry_service import ReentryError


class AutoMailMoneyConfigTests(unittest.TestCase):
    def test_default_and_round_trip(self):
        config = Config.parse({})
        self.assertFalse(config.auto_mail_money)
        self.assertEqual(config.mail_money_interval_minutes, 60)
        enabled = Config.parse({**config.to_dict(), "auto_mail_money": True,
                                "mail_money_interval_minutes": "120"})
        self.assertTrue(enabled.auto_mail_money)
        self.assertEqual(enabled.mail_money_interval_minutes, 120)
        self.assertEqual(Config.parse(enabled.to_dict()), enabled)

    def test_invalid_setting_is_rejected(self):
        for key, values in (("auto_mail_money", (1, "true", None)),
                            ("mail_money_interval_minutes", (0, -1, 1441, True, "1.5"))):
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValidationError):
                    Config.parse({key: value})

    def test_old_addon_only_requires_update_when_timer_enabled(self):
        check_config_capabilities({}, Config(rules=()))
        with self.assertRaisesRegex(ValidationError, "定时收金币"):
            check_config_capabilities({}, Config(rules=(), auto_mail_money=True))


class AutoMailMoneyFlowTests(unittest.TestCase):
    def setUp(self):
        self.driver = SimpleNamespace(
            config=Config(auto_mail_money=True), active_generation=4, active=True,
            stop=threading.Event(), shutdown=threading.Event(), _run_id="run-1",
            bridge=Mock(assert_ready=Mock()), client=Mock(), mailbox_profit=Mock(), notices=queue.Queue(),
            emergency=SimpleNamespace(generation=4, pressed=lambda: False),
            _check_generation=Mock(), _schedule_jump=Mock(), wait_since=None, scan_since=None,
            recovering=False, recovery_reason="", next_poll=0, hold=Mock(), notify=Mock(),
        )
        self.driver.client.hold_automation.return_value = {
            "session": "session-1", "seq": 2, "runId": "run-1", "runPaused": True,
            "runActive": True, "running": False, "pauseRunMatched": True,
        }
        self.driver.client.command.return_value = {
            "session": "session-1", "seq": 9, "runId": "run-1", "running": True,
        }
        self.current = {"session": "session-1", "seq": 1, "runId": "run-1"}
        self.driver.desired_config = self.driver.config
        self.driver._reset_auto_mail_money_timer = Driver._reset_auto_mail_money_timer.__get__(self.driver)

    def held_frame(self):
        request = self.driver.client.hold_automation.call_args.args[0]
        return {**self.current, "seq": 3, "runPaused": True, "ack": request,
                "telemetry": {"moneyHoldReady": True}}

    @patch("wow_auction.auto_pickup.MailboxClient")
    @patch("wow_auction.auto_pickup.return_to_auction")
    @patch("wow_auction.auto_pickup.ReentryClient")
    def test_pauses_collects_only_money_returns_and_resumes(self, entry, back, mailbox):
        switch = entry.return_value
        switch.read.side_effect = self.held_frame
        mailbox.return_value.execute.return_value = {"status": "done", "message": "售出金币收取完成"}
        self.assertTrue(run_money_collection(self.driver, self.current))
        self.driver.client.hold_automation.assert_called_once()
        hold_args = self.driver.client.hold_automation.call_args.args
        self.assertTrue(hold_args[0].startswith("gold_"))
        self.assertEqual(hold_args[1:], ("run-1", "session-1"))
        switch.open_mailbox_for_money.assert_called_once()
        mailbox.return_value.execute.assert_called_once()
        self.assertEqual(mailbox.return_value.execute.call_args.args[:2], ("MAILMONEY", []))
        self.assertTrue(mailbox.return_value.execute.call_args.args[2])
        back.assert_called_once_with(switch, "run-1")
        self.driver.client.command.assert_called_once_with("RESUME", self.driver.config, run_id="run-1",
                                                            guard=self.driver._check_generation, resume_paused=True)
        self.assertIsNone(self.driver._pickup_return)

    @patch("wow_auction.auto_pickup.MailboxClient")
    @patch("wow_auction.auto_pickup.return_to_auction", side_effect=[SnapshotUnavailable(), None])
    @patch("wow_auction.auto_pickup.ReentryClient")
    def test_lost_return_frame_only_retries_return_and_preserves_next_due(self, entry, back, mailbox):
        entry.return_value.read.side_effect = self.held_frame
        mailbox.return_value.execute.return_value = {"status": "done"}
        with patch("wow_auction.desktop.time.monotonic", return_value=100):
            with self.assertRaises(SnapshotUnavailable):
                run_money_collection(self.driver, self.current)
        self.assertEqual(self.driver._pickup_return, (4, "session-1", "run-1"))
        self.assertEqual(self.driver._auto_mail_money_due, 3700)
        self.driver.client.snapshot.return_value = dict(self.held_frame(), execution={"itemId": 3371}, items=[])
        Driver._poll_once(self.driver)
        self.assertIsNone(self.driver._pickup_return)
        self.assertEqual(back.call_count, 2)
        self.driver.client.command.assert_called_once()
        self.driver.client.hold_automation.assert_called_once()
        mailbox.return_value.execute.assert_called_once()

    @patch("wow_auction.auto_pickup.return_to_auction", side_effect=ReentryError("return failed"))
    @patch("wow_auction.auto_pickup.MailboxClient")
    @patch("wow_auction.auto_pickup.ReentryClient")
    def test_return_failure_keeps_run_paused(self, entry, mailbox, back):
        switch = entry.return_value
        switch.read.side_effect = self.held_frame
        mailbox.return_value.execute.return_value = {"status": "done", "message": "done"}
        with patch("wow_auction.desktop.time.monotonic", return_value=100):
            self.assertFalse(run_money_collection(self.driver, self.current))
        self.assertEqual(self.driver._auto_mail_money_due, 3700)
        self.driver.hold.assert_called_once_with()
        self.driver.client.command.assert_not_called()

    @patch("wow_auction.auto_pickup.MailboxClient")
    @patch("wow_auction.auto_pickup.return_to_auction")
    @patch("wow_auction.auto_pickup.ReentryClient")
    def test_changed_phase_before_hold_does_not_open_mail(self, entry, back, mailbox):
        switch = entry.return_value
        switch.read.side_effect = lambda: {**self.held_frame(), "telemetry": {"moneyHoldReady": False}}
        with patch("wow_auction.desktop.time.monotonic", return_value=100):
            self.assertFalse(run_money_collection(self.driver, self.current))
        self.assertEqual(self.driver._auto_mail_money_due, 160)
        switch.open_mailbox_for_money.assert_not_called()
        mailbox.assert_not_called()
        back.assert_called_once()


class AutoMailMoneySafePointTests(unittest.TestCase):
    def driver(self):
        value = object.__new__(Driver)
        value.active = True
        value.stop = threading.Event()
        value._retained_run = None
        value._draining = False
        value._game_stop = None
        value.mailbox_busy = value.vial_busy = value.reentry_busy = False
        value._guardian = None
        value._pending_config = None
        value.ledger = SimpleNamespace(state={"pending": None})
        value.market_service = MarketService(Mock(settings=lambda: {}, status=lambda: {}))
        value.active_generation = 1
        value.desired_config = Config(auto_mail_money=True, mail_money_interval_minutes=60)
        value.config = value.desired_config
        value._auto_mail_money_notice = False
        value.notices = queue.Queue()
        value.notify = Mock()
        value._auto_mail_money_due = 0
        return value

    def frame(self, **changes):
        value = {"ah": True, "running": True, "runActive": True, "runPaused": False,
                 "phase": "idle", "pending": "", "transaction": False, "pendingTx": {},
                 "unknown": False, "error": "", "telemetry": {}, "auctionMarket": {}}
        value.update(changes)
        return value

    def test_waits_for_market_busy_and_runs_at_idle(self):
        driver = self.driver()
        with patch("wow_auction.desktop.run_money_collection", return_value=True) as collect:
            self.assertFalse(Driver._run_auto_mail_money(driver, self.frame(telemetry={"marketBusy": True})))
            collect.assert_not_called()
            self.assertTrue(Driver._run_auto_mail_money(driver, self.frame()))
            collect.assert_called_once()

    @patch("wow_auction.desktop.run_money_collection", return_value=True)
    def test_timer_waits_through_transfer_save_and_trade_then_runs_in_interval(self, collect):
        driver = self.driver()
        collect.side_effect = lambda worker, frame: worker._reset_auto_mail_money_timer(worker.config)
        with patch("wow_auction.desktop.time.monotonic", return_value=10):
            driver._reset_auto_mail_money_timer(driver.config)
            self.assertFalse(driver._run_auto_mail_money(self.frame()))
        with patch("wow_auction.desktop.time.monotonic", return_value=3610):
            for change in ({"phase": "ready"}, {"phase": "scanning"}, {"pending": "confirm"},
                           {"transaction": True}, {"pendingTx": {"kind": "sell"}},
                           {"auctionMarket": {"status": "complete", "queryReleased": True}}):
                self.assertFalse(driver._run_auto_mail_money(self.frame(**change)))
            frame = self.frame(phase="interval")
            for field, value in (("scan", {}), ("_pending_commit", {}), ("_storage", SimpleNamespace(kind="commit"))):
                setattr(driver.market_service, field, value)
                self.assertFalse(driver._run_auto_mail_money(frame))
                setattr(driver.market_service, field, None)
            collect.assert_not_called()
            self.assertTrue(driver._run_auto_mail_money(frame))
            self.assertEqual(driver._auto_mail_money_due, 7210)
            self.assertFalse(driver._run_auto_mail_money(frame))
            collect.assert_called_once()
