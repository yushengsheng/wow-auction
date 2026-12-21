"""Read-only recovery contract tests: fake transport and in-memory ledger only."""
import contextlib
import io
import json
import queue
import threading
import unittest
from unittest.mock import Mock, patch

from wow_auction.desktop import (Config, Driver, ProtocolClient, ValidationError, action_wait_timeout,
                     main, make_command, parse_snapshot)
from tests.test_desktop import FakeBridge, MemoryLedger, snapshot
from wow_auction.bridge.winbridge import F12Listener, InputStopped


def transaction(**changes):
    value = {"sourceSession": "old-session", "actionId": "3", "kind": "sell", "itemId": 3372,
             "qty": 5, "price": 43, "total": 0, "at": 1000, "createdAuctionId": 123,
             "baseline": [{"auctionId": 99, "quantity": 20}], "baselineComplete": True}
    value.update(changes)
    return value


def receipt(**changes):
    value = transaction()
    value.pop("baseline")
    value.pop("baselineComplete")
    value.update(status="confirmed", verifiedAt=1010)
    value.update(changes)
    return value


def state(seq=1, **changes):
    value = snapshot(seq, session="new-session", spent=107, buyCount=7, unknown=True,
                     transaction=True, phase="error", pendingTx=transaction(), reconciledSell={})
    value.update(changes)
    return value


def confirmed(seq=1, **changes):
    return state(seq, transaction=False, unknown=False, phase="idle", pendingTx={},
                 reconciledSell=receipt(), **changes)


def ledger():
    value = MemoryLedger()
    value.state.update(spent=107, buyCount=7, bought={"3371": 7}, pending={
        "session": "old-session", "actionId": "3", "pending": "sell", "spent": 107, "buyCount": 7,
        "intent": {"itemId": 3372, "qty": 5, "price": 43, "total": 0,
                   "auctionId": 0, "cancelNew": False, "postActionId": ""}})
    return value


class ReconciliationParsingTests(unittest.TestCase):
    def test_records_are_whitelisted_and_unknown_is_retained(self):
        raw = state(pendingTx=transaction(private="never export"), reconciledSell=receipt(private="never export"))
        raw["pendingTx"]["baseline"][0]["private"] = "never export"
        parsed = parse_snapshot(json.dumps(raw))
        self.assertEqual(parsed["pendingTx"], transaction())
        self.assertEqual(parsed["reconciledSell"], receipt())
        self.assertTrue(parsed["unknown"])
        self.assertNotIn("never export", json.dumps(parsed))

    def test_pending_legacy_source_is_visible_but_receipt_requires_source(self):
        parsed = parse_snapshot(json.dumps(state(pendingTx=transaction(sourceSession=""))))
        self.assertEqual(parsed["pendingTx"]["sourceSession"], "")
        with self.assertRaises(ValidationError):
            parse_snapshot(json.dumps(state(reconciledSell=receipt(sourceSession=""))))

    def test_invalid_recovery_fields_are_rejected(self):
        for key, value in (("sourceSession", None), ("actionId", ""), ("actionId", "٣"),
                           ("kind", []), ("kind", "confirm"), ("qty", True), ("qty", 0),
                           ("price", -1), ("total", 1), ("at", 0), ("baselineComplete", 1),
                           ("createdAuctionId", 2**53)):
            with self.subTest(key=key, value=value), self.assertRaises(ValidationError):
                parse_snapshot(json.dumps(state(pendingTx=transaction(**{key: value}))))
        for change in ({"verifiedAt": 999}, {"status": "pending"}, {"kind": "cancel"}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                parse_snapshot(json.dumps(state(reconciledSell=receipt(**change))))

    def test_baseline_is_bounded_unique_and_required(self):
        for baseline in ([{"auctionId": n + 1, "quantity": 1} for n in range(101)],
                         [{"auctionId": 1, "quantity": 1}] * 2, [{}], "invalid"):
            with self.subTest(baseline=type(baseline).__name__), self.assertRaises(ValidationError):
                parse_snapshot(json.dumps(state(pendingTx=transaction(baseline=baseline))))
        raw = transaction()
        del raw["baseline"]
        with self.assertRaises(ValidationError):
            parse_snapshot(json.dumps(state(pendingTx=raw)))


class ReconciliationLedgerTests(unittest.TestCase):
    def test_exact_cross_session_receipt_clears_pending_preserving_counters(self):
        book = ledger()
        book.observe(parse_snapshot(json.dumps(confirmed())))
        self.assertIsNone(book.state["pending"])
        self.assertEqual((book.state["spent"], book.state["buyCount"], book.state["bought"]), (107, 7, {"3371": 7}))

    def test_mismatched_identity_never_clears_pending(self):
        for key, value in (("sourceSession", "other-session"), ("actionId", "4"), ("kind", "buy"),
                           ("itemId", 3371), ("qty", 4), ("price", 44), ("total", 215)):
            book = ledger()
            value_snapshot = confirmed()
            value_snapshot["reconciledSell"][key] = value
            with self.subTest(key=key):
                book.observe(value_snapshot)
                self.assertIsNotNone(book.state["pending"])

    def test_live_transaction_running_or_unknown_cannot_settle_receipt(self):
        for changes in ({"running": True}, {"transaction": True}, {"unknown": True}):
            book = ledger()
            value = confirmed()
            value.update(changes)
            book.observe(value)
            with self.subTest(changes=changes):
                self.assertIsNotNone(book.state["pending"])

    def test_repeated_receipt_is_idempotent_and_counters_do_not_roll_back(self):
        book = ledger()
        value = confirmed()
        value["spent"], value["buyCount"] = 0, 0
        book.observe(value)
        saves = len(book.saves)
        book.observe(value)
        self.assertEqual(len(book.saves), saves)
        self.assertIsNone(book.state["pending"])
        self.assertEqual((book.state["spent"], book.state["buyCount"]), (107, 7))

    def test_receipt_never_settles_other_operation_types(self):
        for kind in ("buy", "confirm", "cancel"):
            book = ledger()
            book.state["pending"]["pending"] = kind
            book.observe(confirmed())
            self.assertIsNotNone(book.state["pending"])

    def test_ordinary_cross_session_result_remains_rejected(self):
        book = ledger()
        value = confirmed()
        value["reconciledSell"] = {}
        value["lastResult"] = {"actionId": "3", "status": "confirmed"}
        book.observe(value)
        self.assertIsNotNone(book.state["pending"])
        value["session"] = "old-session"
        book.observe(value)
        self.assertIsNone(book.state["pending"])


class ReconciliationClientTests(unittest.TestCase):
    def test_recheck_only_sends_one_readonly_command_and_stays_paused(self):
        def acknowledged(bridge):
            return state(3, phase="scanning", error="", ack=bridge.commands[-1].split("|")[1])
        bridge = FakeBridge([state(1), state(2), acknowledged, confirmed(4)])
        book = ledger()
        client = ProtocolClient(bridge, ledger=book)
        result = client.recheck_sell()
        self.assertFalse(result["running"])
        self.assertIsNone(book.state["pending"])
        self.assertEqual([cmd.split("|")[2] for cmd in bridge.commands], ["RECHECK"])
        self.assertEqual(bridge.actions, 0)

    def test_already_confirmed_receipt_can_be_requested_again_without_new_trade(self):
        def acknowledged(bridge):
            return confirmed(3, ack=bridge.commands[-1].split("|")[1])
        bridge = FakeBridge([confirmed(1), confirmed(2), acknowledged])
        book = ledger()
        result = ProtocolClient(bridge, ledger=book).recheck_sell()
        self.assertIsNone(book.state["pending"])
        self.assertEqual(result["reconciledSell"], receipt())
        self.assertEqual(bridge.actions, 0)

    def test_mismatch_legacy_incomplete_or_running_rejected_before_command(self):
        cases = [state(pendingTx=transaction(sourceSession="")), state(pendingTx=transaction(qty=4)),
                 state(pendingTx=transaction(baselineComplete=False)), state(running=True),
                 state(ah=False), state(phase="wait")]
        for value in cases:
            bridge = FakeBridge([value])
            book = ledger()
            with self.subTest(value=value["phase"]), self.assertRaises(ValidationError):
                ProtocolClient(bridge, ledger=book).recheck_sell()
            self.assertFalse(bridge.commands)
            self.assertEqual(bridge.actions, 0)
            self.assertIsNotNone(book.state["pending"])

    def test_identity_change_at_command_baseline_does_not_send(self):
        bridge = FakeBridge([state(1), state(2, pendingTx=transaction(price=44))])
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge, ledger=ledger()).recheck_sell()
        self.assertFalse(bridge.commands)

    def test_wrong_receipt_preserves_pending_without_retries(self):
        def acknowledged(bridge):
            return state(3, phase="scanning", ack=bridge.commands[-1].split("|")[1])
        bad = confirmed(4)
        bad["reconciledSell"]["price"] = 44
        bridge = FakeBridge([state(1), state(2), acknowledged, bad])
        book = ledger()
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge, ledger=book).recheck_sell()
        self.assertIsNotNone(book.state["pending"])
        self.assertEqual(len(bridge.commands), 1)
        self.assertEqual(bridge.actions, 0)

    def test_addon_recheck_failure_preserves_pending(self):
        def acknowledged(bridge):
            return state(3, phase="scanning", ack=bridge.commands[-1].split("|")[1])
        bridge = FakeBridge([state(1), state(2), acknowledged, state(4, error="verification timeout")])
        book = ledger()
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge, ledger=book).recheck_sell()
        self.assertIsNotNone(book.state["pending"])
        self.assertEqual(len(bridge.commands), 1)

    def test_recheck_timeout_is_bounded_and_does_not_resend(self):
        clock = [0.0]
        def replies():
            yield state(1)
            yield state(2)
            yield lambda bridge: state(3, phase="scanning", ack=bridge.commands[-1].split("|")[1])
            seq = 4
            while True:
                yield state(seq, phase="wait")
                seq += 1
        bridge = FakeBridge(replies())
        bridge.delay = lambda delay: clock.__setitem__(0, clock[0] + delay)
        book = ledger()
        with patch('wow_auction.desktop.time.monotonic', side_effect=lambda: clock[0]), self.assertRaisesRegex(ValidationError, "复核确认超时"):
            ProtocolClient(bridge, ledger=book).recheck_sell()
        self.assertLessEqual(clock[0], 10.3)
        self.assertEqual(len(bridge.commands), 1)
        self.assertEqual(bridge.actions, 0)
        self.assertIsNotNone(book.state["pending"])

    def test_reload_during_recheck_does_not_accept_another_current_session(self):
        def acknowledged(bridge):
            return state(3, phase="scanning", ack=bridge.commands[-1].split("|")[1])
        changed = confirmed(4)
        changed["session"] = "third-session"
        bridge = FakeBridge([state(1), state(2), acknowledged, changed])
        book = ledger()
        with self.assertRaisesRegex(ValidationError, "会话已改变"):
            ProtocolClient(bridge, ledger=book).recheck_sell()
        self.assertIsNotNone(book.state["pending"])
        self.assertEqual(len(bridge.commands), 1)


class ReconciliationEntryPointTests(unittest.TestCase):
    def test_wire_and_wait_limits(self):
        self.assertEqual(make_command("RECHECK", "request"), "WAA1|request|RECHECK")
        self.assertEqual(action_wait_timeout(state(), ledger().state["pending"]), 20)
        self.assertEqual(action_wait_timeout(state()), 20)
        for kind in ("buy", "confirm", "cancel"):
            self.assertEqual(action_wait_timeout(snapshot(pending=kind), {"pending": kind}), 15)

    def test_driver_dispatches_recheck_without_config_start_or_action(self):
        driver = object.__new__(Driver)
        driver.config, driver.active, driver.foreground_wait = Config(), True, 30
        driver.shutdown, driver.failed, driver.interrupted = threading.Event(), threading.Event(), threading.Event()
        driver.emergency, driver.bridge, driver.client = Mock(), Mock(), Mock()
        driver.ledger, driver._ensure_bridge, driver.journal, driver.notify = ledger(), Mock(), Mock(), Mock()
        driver.client.recheck_pending.return_value = confirmed()
        driver.client.snapshot.return_value = snapshot()
        result = driver._job("request", "RECHECK", None, 7, True)
        self.assertEqual(result["reconciledSell"], receipt())
        driver.client.recheck_pending.assert_called_once_with()
        driver.client.command.assert_not_called()
        driver.bridge.action.assert_not_called()
        driver.emergency.begin_request.assert_called_once_with(7, True)
        self.assertFalse(driver.active)

    def test_cli_recheck_calls_full_recovery_method(self):
        client, bridge = Mock(), Mock()
        client.recheck_pending.return_value = confirmed()
        with patch('wow_auction.desktop.load_config', return_value=Config(game_exe="C:/fixture/Wow.exe")), \
             patch('wow_auction.desktop.resolve_game_exe', return_value="C:/fixture/Wow.exe"), \
             patch('wow_auction.desktop.ControllerLock'), patch('wow_auction.desktop.Ledger', return_value=ledger()), \
             patch('wow_auction.desktop.Journal'), patch('wow_auction.desktop.WindowsBridge', return_value=bridge), \
             patch('wow_auction.desktop.ProtocolClient', return_value=client), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--command", "RECHECK"]), 0)
        client.recheck_pending.assert_called_once_with()
        client.command.assert_not_called()
        bridge.action.assert_not_called()


class PauseRecheckQueueTests(unittest.TestCase):
    def driver(self):
        driver = object.__new__(Driver)
        driver.config, driver.active, driver.foreground_wait = Config(), False, 30
        driver.active_generation = 0
        driver.waiting_ah = False
        driver.recovering, driver.recovery_reason = False, ""
        driver._run_id, driver._starting = "fixture-run", None
        driver._recovery_attempts, driver._read_failures = 0, 0
        driver.next_jump = 150
        driver.last_jump, driver.next_poll = 0, 0
        driver.wait_since = driver.scan_since = None
        driver.stop, driver.shutdown = threading.Event(), threading.Event()
        driver.failed, driver.interrupted = threading.Event(), threading.Event()
        driver._emergency_reported, driver._reported_stop_generation = False, None
        driver.jobs_lock = threading.Lock()
        driver.notices, driver.request_results = queue.Queue(), queue.Queue()
        driver.bridge, driver.client = Mock(spec=["assert_ready", "wait_ready", "action", "jump", "delay"]), Mock()
        driver.client.recheck_pending.return_value = confirmed()
        driver.client.snapshot.return_value = snapshot()
        driver._ensure_bridge, driver.journal, driver.notify = Mock(), Mock(), Mock()
        driver.ledger = ledger()
        listener = object.__new__(F12Listener)
        listener.stop, listener.latched = driver.stop, threading.Event()
        listener.state_lock, listener.generation, listener.error = threading.Lock(), 0, ""
        listener.thread = Mock()
        listener.thread.is_alive.return_value = True
        driver.emergency = listener
        class QueueUntilEmpty(queue.Queue):
            def get(self, block=True, timeout=None):
                if timeout is not None:
                    if self.empty():
                        driver.shutdown.set()
                        raise queue.Empty
                    return super().get(block=False)
                return super().get(block=block)
        driver.jobs = QueueUntilEmpty(maxsize=16)
        return driver

    @staticmethod
    def results(driver):
        result = {}
        while not driver.request_results.empty():
            value = driver.request_results.get_nowait()
            result[value["request"]] = value["ok"]
        return result

    def test_pause_then_recheck_cancels_old_start_and_executes_new_request_once(self):
        driver = self.driver()
        old = driver.submit("START")
        driver.pause()
        new = driver.submit("RECHECK")
        driver._run_loop()
        self.assertEqual(self.results(driver), {old: False, new: True})
        driver.client.recheck_pending.assert_called_once_with()
        driver.client.command.assert_not_called()
        self.assertFalse(driver.failed.is_set())
        self.assertFalse(driver.active)
        self.assertEqual(driver.jobs.unfinished_tasks, 0)

    def test_new_f12_before_consumption_cancels_both_generations(self):
        driver = self.driver()
        old = driver.submit("START")
        driver.pause()
        new = driver.submit("RECHECK")
        with driver.emergency.state_lock:
            driver.emergency.generation += 1
            driver.emergency.latched.set()
            driver.stop.set()
        driver._run_loop()
        self.assertEqual(self.results(driver), {old: False, new: False})
        driver.client.recheck_pending.assert_not_called()
        self.assertTrue(driver.stop.is_set())
        self.assertTrue(driver.emergency.latched.is_set())

    def test_second_pause_after_filter_retains_latest_explicit_request(self):
        driver = self.driver()
        driver.pause()
        superseded = driver.submit("RECHECK")
        original = driver._cancel_queued
        latest = []
        def cancel_then_pause(*args, **kwargs):
            original(*args, **kwargs)
            if kwargs and not latest:
                driver.pause()
                latest.append(driver.submit("RECHECK"))
        driver._cancel_queued = cancel_then_pause
        driver._run_loop()
        self.assertEqual(self.results(driver), {superseded: False, latest[0]: True})
        driver.client.recheck_pending.assert_called_once_with()
        self.assertFalse(driver.failed.is_set())
        self.assertEqual(driver.jobs.unfinished_tasks, 0)

    def test_filtered_queue_preserves_order_and_rejects_automatic_resume(self):
        driver = self.driver()
        old = driver.submit("START")
        driver.pause()
        first = driver.submit("RECHECK")
        automatic = driver.submit("PAUSE", resume=False)
        second = driver.submit("RECHECK")
        driver._cancel_queued(keep_from_generation=driver.emergency.request_token())
        self.assertEqual(self.results(driver), {old: False, automatic: False})
        retained = [driver.jobs.get_nowait(), driver.jobs.get_nowait()]
        self.assertEqual([job[0] for job in retained], [first, second])
        for _ in retained:
            driver.jobs.task_done()
        self.assertEqual(driver.jobs.unfinished_tasks, 0)

    def test_pause_during_old_job_preserves_new_recheck(self):
        driver = self.driver()
        old = driver.submit("RECHECK")
        newest = []
        def interrupted_recheck():
            if not newest:
                driver.pause()
                newest.append(driver.submit("RECHECK"))
                raise InputStopped("old request interrupted")
            return confirmed()
        driver.client.recheck_pending.side_effect = interrupted_recheck
        driver._run_loop()
        self.assertEqual(self.results(driver), {old: False, newest[0]: True})
        self.assertEqual(driver.client.recheck_pending.call_count, 2)
        self.assertFalse(driver.failed.is_set())
        driver.client.command.assert_not_called()
        driver.bridge.action.assert_not_called()

    def test_pause_during_poll_preserves_new_recheck_without_clearing_stop(self):
        driver = self.driver()
        original_get = driver.jobs.get
        first_empty = [True]
        def get_without_initial_shutdown(block=True, timeout=None):
            if timeout is not None and first_empty[0]:
                first_empty[0] = False
                raise queue.Empty
            return original_get(block, timeout)
        driver.jobs.get = get_without_initial_shutdown
        driver.active, driver.next_poll = True, 0
        newest = []
        def interrupted_poll():
            driver.pause()
            newest.append(driver.submit("RECHECK"))
            self.assertTrue(driver.stop.is_set())
            raise InputStopped("old poll interrupted")
        driver._poll = interrupted_poll
        driver._run_loop()
        self.assertTrue(newest)
        self.assertEqual(self.results(driver), {newest[0]: True})
        driver.client.recheck_pending.assert_called_once_with()
        self.assertFalse(driver.failed.is_set())

    def test_same_generation_input_failure_still_cancels_everything(self):
        driver = self.driver()
        first, second = driver.submit("RECHECK"), driver.submit("RECHECK")
        driver.client.recheck_pending.side_effect = InputStopped("same-generation failure")
        driver._run_loop()
        self.assertEqual(self.results(driver), {first: False, second: False})
        self.assertTrue(driver.failed.is_set())
        driver.client.recheck_pending.assert_called_once_with()

    def test_start_sets_authoritative_generation_which_pause_does_not_replace(self):
        driver = self.driver()
        driver.active_generation = None
        driver.ledger = MemoryLedger()
        driver.client.command.return_value = snapshot(running=True)
        generation = driver.emergency.request_token()
        driver._job("start", "START", None, generation, True)
        self.assertTrue(driver.active)
        self.assertEqual(driver.active_generation, generation)
        driver.pause()
        self.assertNotEqual(driver.emergency.request_token(), generation)
        self.assertEqual(driver.active_generation, generation)

    def test_pause_between_active_check_and_poll_owner_read_keeps_new_recheck(self):
        driver = self.driver()
        original_get = driver.jobs.get
        first_empty, newest = [True], []
        def get_without_initial_shutdown(block=True, timeout=None):
            if timeout is not None and first_empty[0]:
                first_empty[0] = False
                raise queue.Empty
            return original_get(block, timeout)
        driver.jobs.get = get_without_initial_shutdown
        class PauseAfterActiveRead:
            def __bool__(self):
                driver.pause()
                newest.append(driver.submit("RECHECK"))
                return True
        driver.active, driver.next_poll = PauseAfterActiveRead(), 0
        driver.bridge.assert_ready.side_effect = InputStopped("poll stopped after active check")
        driver._run_loop()
        self.assertEqual(self.results(driver), {newest[0]: True})
        driver.client.recheck_pending.assert_called_once_with()
        self.assertEqual(driver.active_generation, 0)
        self.assertFalse(driver.failed.is_set())
        self.assertEqual(driver.jobs.unfinished_tasks, 0)

    def test_real_failure_and_shutdown_cleanup_still_cancel_all(self):
        driver = self.driver()
        first, second = driver.submit("RECHECK"), driver.submit("RECHECK")
        driver.client.recheck_pending.side_effect = ValidationError("actual failure")
        driver._run_loop()
        self.assertEqual(self.results(driver), {first: False, second: False})
        self.assertTrue(driver.failed.is_set())
        driver.client.recheck_pending.assert_called_once_with()
        driver = self.driver()
        request = driver.submit("RECHECK")
        driver.shutdown.set()
        driver._cancel_queued()
        self.assertEqual(self.results(driver), {request: False})


if __name__ == "__main__":
    unittest.main()
