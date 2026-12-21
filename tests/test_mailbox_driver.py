"""Mailbox driver/input/stop integration uses inert objects and no worker threads."""
import json
import queue
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import wow_auction.desktop as desktop
import tests.test_desktop as desktop_tests
from wow_auction.bridge.winbridge import BridgeError, InputBusy, InputStopped, VK_RETURN, WindowsBridge
from wow_auction.bridge.memory_bridge import MemoryFramePending
from wow_auction.mailbox_service import MailboxClient, MailboxError
from tests.test_desktop import snapshot
from tests.test_hot_update import driver as existing_driver
from tests.test_mailbox import FakeBridge, attachment, rule


def driver():
    value = existing_driver()
    value.active = False
    value._retained_run = None
    value.mailbox_busy = False
    value._mailbox_request = None
    value._mailbox_rules = []
    value._mailbox_cancel = threading.Event()
    value.market_service = SimpleNamespace(scan=None, tick=Mock(return_value=False))
    value.ledger = Mock(spec=desktop.Ledger)
    value.client = Mock(spec=desktop.ProtocolClient)
    value._failure = Mock(side_effect=AssertionError("mailbox error must not poison the input worker"))
    return value


def run_queued(value):
    job = value.jobs.get_nowait()
    try:
        return value._job(*job)
    finally:
        value.jobs.task_done()


def mailbox_factory(bridge, **options):
    return MailboxClient(bridge, clock=lambda: bridge.now, timeout=.35, **options)


def paused_driver():
    value = driver()
    value.ledger.state = {"pending": None}
    value.market_service.cancel = Mock()
    value.bridge = FakeBridge([attachment(1, 3), attachment(2, 4)])
    value.bridge.wait_ready = Mock()
    value.bridge.stop_snapshot = Mock(wraps=value.bridge.read_snapshot)
    value.bridge.data.update(runId=value._run_id, runActive=True, runPaused=True,
                             running=False, transaction=False, pendingTx={})
    value.active = True
    value.hold()
    value.client.hold_automation.return_value = snapshot(2, runPaused=True, runActive=True,
        session=value.bridge.data["session"], automationStopped=True)
    value._service_game_stop()
    return value


class MailboxDriverTests(unittest.TestCase):
    def test_new_stop_between_admission_and_setup_preserves_stop_record(self):
        value = driver()
        value.submit_mailbox("MAILSCAN")
        newer_stop = {"generation": 1}

        def begin_then_stop(*_):
            with value.emergency.state_lock:
                value.emergency.generation = 1
                value.stop.set()
                value._game_stop = newer_stop

        value.emergency.begin_request = begin_then_stop
        with self.assertRaises(InputStopped):
            run_queued(value)
        self.assertIs(value._game_stop, newer_stop)
        value._ensure_bridge.assert_not_called()
        self.assertFalse(value.mailbox_busy)

    def assert_trade_untouched(self, value, config, run_id):
        self.assertIs(value.config, config)
        self.assertIs(value.desired_config, config)
        self.assertEqual(value._run_id, run_id)
        self.assertEqual(value.ledger.mock_calls, [])
        self.assertEqual(value.client.mock_calls, [])

    def test_submit_copies_rules_and_queues_no_auction_config(self):
        value = driver()
        config, run_id = value.config, value._run_id
        rules = [rule(quantity=21)]
        with patch.object(desktop, "MailboxClient") as client:
            request = value.submit_mailbox("MAILTAKE", rules)
            client.assert_not_called()
        rules[0]["quantity"] = 1
        self.assertEqual(value._mailbox_rules, [rule(quantity=21)])
        self.assertTrue(value.mailbox_busy)
        job = value.jobs.queue[0]
        self.assertEqual(job, (request, "MAILTAKE", None, 0, True, None))
        self.assertFalse(value.active)
        value._ensure_bridge.assert_not_called()
        self.assert_trade_untouched(value, config, run_id)
        value._cancel_queued()

    def test_take_job_uses_mailbox_client_and_keeps_auction_state_and_ledger(self):
        value = driver()
        value.bridge = FakeBridge([attachment(1, 20), attachment(2, 10), attachment(3, 5, 999)])
        value.bridge.wait_ready = Mock()
        config, run_id = value.config, value._run_id
        request = value.submit_mailbox("MAILTAKE", [rule(quantity=21)])
        with patch.object(desktop, "MailboxClient", side_effect=mailbox_factory):
            result = run_queued(value)
        self.assertEqual(result["request"], request)
        self.assertEqual(result["receivedCount"], 20)
        self.assertEqual([(row["itemId"], row["quantity"]) for row in value.bridge.takes], [(2770, 20)])
        self.assertFalse(value.mailbox_busy)
        self.assertIsNone(value._mailbox_request)
        self.assertEqual(value._mailbox_rules, [])
        self.assertFalse(value.active)
        self.assert_trade_untouched(value, config, run_id)
        value._ensure_bridge.assert_called_once_with(config)
        value.bridge.wait_ready.assert_called_once_with(value.foreground_wait)
        updates = list(value.notices.queue)
        self.assertTrue(updates)
        self.assertTrue(all(kind == "mailbox" and data["request"] == request for kind, data in updates))
        self.assertEqual([data["taking"] for _, data in updates if "taking" in data], ["测试矿石 2770"])

    def test_scan_job_is_manual_and_cannot_submit_auction_or_attachment_actions(self):
        value = driver()
        value.bridge = FakeBridge([attachment(1, 20)])
        value.bridge.wait_ready = Mock()
        config, run_id = value.config, value._run_id
        value.submit_mailbox("MAILSCAN")
        with patch.object(desktop, "MailboxClient", side_effect=mailbox_factory):
            result = run_queued(value)
        self.assertEqual(result["status"], "ready")
        self.assertEqual([command[2] for command in value.bridge.commands], ["MAILSCAN"])
        self.assertEqual(value.bridge.takes, [])
        self.assert_trade_untouched(value, config, run_id)

    def test_paused_manual_mail_keeps_hold_until_explicit_resume_of_original_run(self):
        value = paused_driver()
        retained, hold, generation = value._retained_run, value._game_stop, value.generation
        self.assertTrue(value.pause_confirmed)
        for operation in ("MAILSCAN", "MAILTAKE"):
            value.submit_mailbox(operation, [rule(quantity=4)])
            with self.assertRaisesRegex(desktop.ValidationError, "邮箱"):
                value.submit("RESUME")
            self.assertNotIn("resume_request", retained)
            result = run_queued(value)
            self.assertIs(value._retained_run, retained)
            self.assertIs(value._game_stop, hold)
            self.assertTrue(value.stop.is_set() and value.pause_confirmed)
            self.assertFalse(value.active or value.mailbox_busy)
            self.assertEqual(value.generation, generation)
            value.client.command.assert_not_called()
            value.client.stop_automation.assert_not_called()
        self.assertEqual(result["receivedCount"], 4)
        self.assertEqual([wire[2] for wire in value.bridge.commands], ["MAILSCAN", "MAILSCAN", "MAILTAKE"])
        value.client.command.return_value = snapshot(4, running=True)
        value.submit("RESUME", generation=generation)
        self.assertEqual(run_queued(value)["runId"], retained["runId"])
        self.assertTrue(value.active)
        self.assertFalse(value.stop.is_set() or value.paused)
        value.client.command.assert_called_once()
        self.assertEqual(value.client.command.call_args.args[0], "RESUME")
        self.assertEqual(value.client.command.call_args.kwargs["run_id"], retained["runId"])

    def test_paused_mail_rechecks_game_identity_and_restores_stop_on_error(self):
        for change in (dict(runId="another"), dict(session="reloaded"), dict(runPaused=False),
                       dict(running=True), dict(transaction=True)):
            value = paused_driver()
            value.submit_mailbox("MAILTAKE", [rule()])
            value.bridge.data.update(change)
            with self.subTest(change=change), self.assertRaises(MailboxError):
                run_queued(value)
            self.assertFalse(value.bridge.commands or value.mailbox_busy)
            self.assertTrue(value.pause_confirmed and value.stop.is_set())
            value.client.command.assert_not_called()

    def test_stop_mail_end_or_f12_after_one_take_never_resumes_or_sends_another(self):
        for action in ("mail", "end", "f12"):
            value = paused_driver()
            def stop(_):
                if action == "mail":
                    value.cancel_mailbox()
                elif action == "end":
                    value.pause()
                else:
                    with value.emergency.state_lock:
                        value.emergency.generation += 1
                        value.emergency.latched.set()
                        value.stop.set()
            value.bridge.on_take = stop
            value.submit_mailbox("MAILTAKE", [rule()])
            with self.subTest(action=action):
                result = run_queued(value)
                self.assertEqual((result["status"], result["receivedCount"]), ("stopped", 4))
                self.assertEqual(len(value.bridge.takes), 1)
                self.assertFalse(value.active or value.mailbox_busy)
                self.assertTrue(value.stop.is_set())
                self.assertEqual(value.paused, action == "mail")
                self.assertEqual(value.emergency.latched.is_set(), action == "f12")
                if action == "end":
                    self.assertEqual(value._game_stop["operation"], "STOP")
                value.client.command.assert_not_called()

    def test_submit_rejects_busy_queue_auction_unconfirmed_pause_market_and_shutdown(self):
        for conflict in ("queue", "mailbox", "auction", "paused", "market", "shutdown"):
            value = driver()
            if conflict == "queue":
                value.jobs.put(("other", "SCAN", None, 0, True, None))
            elif conflict == "mailbox":
                value.mailbox_busy = True
            elif conflict == "auction":
                value.active = True
            elif conflict == "paused":
                value._retained_run = {"generation": 0, "confirmed": False}
                value.stop.set()
            elif conflict == "market":
                value.market_service.scan = {"id": "other-market-scan"}
            else:
                value.shutdown.set()
            before = value.jobs.qsize()
            with self.subTest(conflict=conflict), self.assertRaises(MailboxError):
                value.submit_mailbox("MAILSCAN")
            self.assertEqual(value.jobs.qsize(), before)
            value._ensure_bridge.assert_not_called()

    def test_invalid_operation_rules_and_no_enabled_selection_do_not_queue(self):
        for operation, rules in (("START", []), ("MAILTAKE", []), ("MAILTAKE", [rule(enabled=False)]),
                                 ("MAILTAKE", [rule(quantity=True)]), ("MAILTAKE", [rule(), rule()])):
            value = driver()
            with self.subTest(operation=operation, rules=rules), self.assertRaises(MailboxError):
                value.submit_mailbox(operation, rules)
            self.assertTrue(value.jobs.empty())
            self.assertFalse(value.mailbox_busy)

    def test_queue_full_rolls_back_mailbox_owner_and_busy_flag(self):
        value = driver()
        with patch.object(value.jobs, "put_nowait", side_effect=queue.Full):
            with self.assertRaises(MailboxError):
                value.submit_mailbox("MAILTAKE", [rule()])
        self.assertFalse(value.mailbox_busy)
        self.assertIsNone(value._mailbox_request)
        self.assertEqual(value._mailbox_rules, [])
        self.assertEqual(value.jobs.unfinished_tasks, 0)
        value.submit_mailbox("MAILSCAN")
        value._cancel_queued()

    def test_cancelling_queued_mailbox_job_clears_busy_and_reports_cancellation(self):
        value = driver()
        request = value.submit_mailbox("MAILTAKE", [rule()])
        value._cancel_queued()
        self.assertTrue(value.jobs.empty())
        self.assertEqual(value.jobs.unfinished_tasks, 0)
        self.assertFalse(value.mailbox_busy)
        self.assertIsNone(value._mailbox_request)
        result = value.request_results.get_nowait()
        self.assertEqual((result["request"], result["operation"], result["ok"]), (request, "MAILTAKE", False))
        self.assertEqual(value.ledger.mock_calls, [])

    def test_stop_before_dequeue_sends_no_input_and_releases_mailbox_owner(self):
        value = driver()
        value.submit_mailbox("MAILTAKE", [rule()])
        value.cancel_mailbox()
        with patch.object(desktop, "MailboxClient") as client, self.assertRaises(MailboxError):
            run_queued(value)
        client.assert_not_called()
        value._ensure_bridge.assert_not_called()
        self.assertFalse(value.mailbox_busy)
        self.assertEqual(value.jobs.unfinished_tasks, 0)

    def test_mailbox_job_rechecks_conflicts_without_changing_auction_state(self):
        for conflict in ("auction", "paused", "market"):
            value = driver()
            value.submit_mailbox("MAILSCAN")
            if conflict == "auction":
                value.active = True
            elif conflict == "paused":
                value._retained_run = {"generation": 0, "confirmed": False}
                value.stop.set()
            else:
                value.market_service.scan = {"id": "new-scan"}
            active, paused, run_id = value.active, value.paused, value._run_id
            with self.subTest(conflict=conflict), self.assertRaises(MailboxError):
                run_queued(value)
            self.assertEqual((value.active, value.paused, value._run_id), (active, paused, run_id))
            self.assertFalse(value.mailbox_busy)
            value._ensure_bridge.assert_not_called()

    def test_old_generation_or_owner_cannot_resume_input_or_clear_new_mailbox_owner(self):
        value = driver()
        value.submit_mailbox("MAILSCAN")
        value.emergency.cancel_requests()
        with self.assertRaises(InputStopped):
            run_queued(value)
        self.assertTrue(value.stop.is_set())
        self.assertFalse(value.mailbox_busy)
        value._ensure_bridge.assert_not_called()
        value = driver()
        value.submit_mailbox("MAILSCAN")
        value._mailbox_request = "newer-mailbox-owner"
        with self.assertRaises(MailboxError):
            run_queued(value)
        self.assertTrue(value.mailbox_busy)
        self.assertEqual(value._mailbox_request, "newer-mailbox-owner")

    def test_auction_requests_are_blocked_while_stop_remains_available(self):
        value = driver()
        value.submit_mailbox("MAILSCAN")
        for operation in ("START", "CONFIG", "SCAN", "MARKETONLY"):
            with self.subTest(operation=operation), self.assertRaises(desktop.ValidationError):
                value.submit(operation, value.config)
        self.assertEqual(value.jobs.qsize(), 1)
        value.submit("STOP")
        self.assertEqual(value.jobs.qsize(), 2)
        value._ensure_bridge.assert_not_called()
        value._cancel_queued()

    def test_mailbox_error_reports_partial_result_and_worker_accepts_next_request(self):
        value = driver()
        first_request = value.submit_mailbox("MAILTAKE", [rule()])
        partial = {"request": first_request, "status": "error", "items": [], "receivedCount": 4}
        first = Mock()
        first.execute.side_effect = MailboxError("fixture mailbox full", partial)
        second = Mock()
        second.execute.return_value = {"status": "ready", "items": [], "receivedCount": 0}
        original_done = value.jobs.task_done
        next_requests = []

        def task_done():
            original_done()
            if not next_requests:
                next_requests.append(value.submit_mailbox("MAILSCAN"))

        value.jobs.task_done = task_done
        with patch.object(desktop, "MailboxClient", side_effect=[first, second]):
            value._run_loop()
        results = list(value.request_results.queue)
        self.assertEqual(len(results), 2)
        self.assertEqual((results[0]["request"], results[0]["ok"], results[0]["snapshot"]),
                         (first_request, False, partial))
        self.assertEqual((results[1]["request"], results[1]["operation"], results[1]["ok"]),
                         (next_requests[0], "MAILSCAN", True))
        self.assertFalse(value.failed.is_set())
        self.assertFalse(value.mailbox_busy)
        self.assertEqual(value.jobs.unfinished_tasks, 0)
        value._failure.assert_not_called()
        self.assertEqual(value.ledger.mock_calls, [])
        self.assertEqual(value.client.mock_calls, [])

    def test_second_attachment_bridge_error_preserves_first_confirmed_quantity_without_retry(self):
        class InterruptedBridge(FakeBridge):
            def send_command(self, wire):
                parts = wire.split("|")
                if parts[2] == "MAILTAKE" and self.takes:
                    self.commands.append(parts)
                    raise BridgeError("fixture transport interrupted after first confirmed attachment")
                return super().send_command(wire)

        bridge = InterruptedBridge([attachment(1, 8), attachment(2, 6)])
        updates = []
        client = MailboxClient(bridge, on_update=updates.append, clock=lambda: bridge.now, timeout=.35)
        with self.assertRaises(MailboxError) as caught:
            client.execute("MAILTAKE", [rule(quantity=14)], "job-interrupted")
        self.assertIsInstance(caught.exception.__cause__, BridgeError)
        self.assertIn("通信已中断", str(caught.exception))
        result = caught.exception.result
        self.assertEqual((result["request"], result["status"], result["receivedCount"]),
                         ("job-interrupted", "error", 6))
        self.assertEqual(next(item for item in result["items"] if item["itemId"] == 2770)["received"], 6)
        self.assertEqual([parts[2] for parts in bridge.commands], ["MAILSCAN", "MAILTAKE", "MAILTAKE"])
        self.assertEqual([row["quantity"] for row in bridge.takes], [6])
        self.assertEqual([row["quantity"] for row in bridge.data["mail"]["rows"]], [8])
        self.assertEqual(updates[-1]["receivedCount"], 6)


def input_frame(**telemetry):
    return {"value": {"ah": False, "telemetry": {"mailVersion": 1, "mailOpen": True,
            "uiBusy": False, "manualBusy": False, "receiverReady": False, "receiverNonce": "",
            "bootstrapActive": False, **telemetry}}}


class MailboxInputGuardTests(unittest.TestCase):
    @staticmethod
    def bridge(frame=None):
        value = object.__new__(WindowsBridge)
        value._current_input_frame = Mock(return_value=frame)
        value._burst = Mock(side_effect=AssertionError("input guards must not post any keys"))
        return value

    def test_mailbox_open_and_auction_closed_allows_only_mail_guard(self):
        value = self.bridge(input_frame())
        value._input_available(require_mail=True)
        with self.assertRaises(InputBusy):
            value._input_available(require_ah=True)
        value._burst.assert_not_called()

    def test_missing_closed_or_wrong_capability_mailbox_is_rejected(self):
        for state in (None, input_frame(mailOpen=False), input_frame(mailVersion=0),
                      input_frame(mailVersion=2), input_frame(mailVersion=True), input_frame(mailVersion="1")):
            value = self.bridge(state)
            with self.subTest(state=state), self.assertRaises(InputBusy):
                value._input_available(require_mail=True)
            value._burst.assert_not_called()

    def test_focus_manual_or_unreleased_receiver_protects_mailbox_input(self):
        for flags in ({"receiverReady": True},
                      {"receiverNonce": "old-receiver"}, {"bootstrapActive": True}):
            value = self.bridge(input_frame(**flags))
            with self.subTest(flags=flags), self.assertRaises(InputBusy):
                value._input_available(require_mail=True)
            value._burst.assert_not_called()

    def test_only_explicit_mail_operations_skip_auction_house_guard(self):
        class GuardReached(Exception):
            pass

        for operation, require_ah, require_mail in (("MAILSCAN", False, True), ("MAILTAKE", False, True),
                ("MAILTAKEALL", True, False), ("START", True, False), ("STOP", False, False),
                ("CHALLENGE", False, False)):
            value = self.bridge()
            value._input_available = Mock(side_effect=GuardReached)
            with self.subTest(operation=operation), self.assertRaises(GuardReached):
                value.send_command("WAA1|fixture-request|" + operation)
            value._input_available.assert_called_once()
            guards = value._input_available.call_args.kwargs
            self.assertEqual(guards.get("require_ah", False), require_ah)
            self.assertEqual(guards.get("require_mail", False), require_mail)
            value._burst.assert_not_called()
            self.assertFalse(value.last_command_submission["submitted"])

    def test_stop_only_channel_cannot_send_mailbox_commands(self):
        value = self.bridge(input_frame())
        value._stop_thread = threading.get_ident()
        with self.assertRaises(InputStopped):
            value.send_command("WAA1|fixture-request|MAILSCAN")
        value._current_input_frame.assert_not_called()
        value._burst.assert_not_called()

    def test_cancel_during_bootstrap_ready_wait_never_submits_text_and_guard_is_scoped(self):
        nonce = "a" * 32
        wire = "WAA1|fixture-mail-request|MAILSCAN"
        for phase in ("before_first_read", "waiting_for_ready", "ready_returned"):
            with self.subTest(phase=phase):
                value = desktop_tests.BridgeBoundaryTests().bridge()
                value._closed = False
                value.stop = threading.Event()
                value.emergency = SimpleNamespace(pressed=lambda: False)
                value._check_stop = WindowsBridge._check_stop.__get__(value, WindowsBridge)
                value._current_input_frame = Mock(return_value=input_frame())
                cancelled = threading.Event()
                previous = None if phase == "waiting_for_ready" else (threading.get_ident() + 1000, lambda: False)
                value._mail_cancel_guard = previous
                ready = {"value": {"session": "fixture-mail-session", "telemetry": {
                    "receiverNonce": nonce, "bootstrapNonce": nonce, "receiverReady": True,
                    "uiBusy": False, "manualBusy": False, "receiverRemaining": 2.9}}}

                if phase == "before_first_read":
                    value.assert_ready.side_effect = value._check_stop
                    def cancel_before_find(**kwargs):
                        cancelled.set()
                        return WindowsBridge._find(value, **kwargs)
                    value._find = Mock(side_effect=cancel_before_find)
                elif phase == "waiting_for_ready":
                    pending = BridgeError("fixture receiver not ready")
                    pending.__cause__ = MemoryFramePending("fixture next publication pending")
                    value._find = Mock(side_effect=pending)
                    value.last_read_stats = {}
                    def waiting_delay(seconds):
                        cancelled.set()
                        value._check_stop()
                    value.delay = Mock(side_effect=waiting_delay)
                else:
                    def ready_then_cancel(**kwargs):
                        cancelled.set()
                        return ready
                    value._wait_frame = Mock(side_effect=ready_then_cancel)

                with patch("wow_auction.bridge.winbridge.uuid.uuid4", return_value=Mock(hex=nonce)):
                    with self.assertRaises(InputStopped):
                        value.send_mail_command(wire, cancelled.is_set)
                self.assertEqual(value.last_command_submission, {"text": wire, "submitted": False})
                self.assertIs(value._mail_cancel_guard, previous)
                posted = [call.args for call in value._post.call_args_list]
                self.assertTrue(posted)
                self.assertFalse(any(call[1] == value.WM_CHAR for call in posted))
                keys = [call[2] for call in posted if call[1] == value.WM_KEYDOWN]
                self.assertEqual(len(keys), 130)
                self.assertEqual((keys[0], keys[-1]), (value.command_key, value.commit_key))
                self.assertTrue(set(keys) <= {value.command_key, value.zero_key, value.one_key, value.commit_key})
                self.assertNotIn(VK_RETURN, keys)
                value._reader.find.assert_not_called()
                if phase != "ready_returned":
                    value._find.assert_called_once()
                if phase == "waiting_for_ready":
                    value.delay.assert_called_once()

                owner = threading.get_ident()
                foreign_cancel = Mock(return_value=True)
                value._mail_cancel_guard = (owner, foreign_cancel)
                with patch("wow_auction.bridge.winbridge.threading.get_ident", return_value=owner + 1):
                    value._check_stop()
                foreign_cancel.assert_not_called()
                value.stop.set()
                with value._stop_channel():
                    value._check_stop()
                foreign_cancel.assert_not_called()
                self.assertIsNone(value._stop_thread)
                value._mail_cancel_guard = previous


def stop_packet(seq=1, *, mail_busy=False):
    value = snapshot(seq, runId="", runActive=False, runPaused=False, runStartRequest="", automationStopped=True)
    value["telemetry"].update(mailVersion=1, mailBusy=mail_busy)
    return value


class StopBridge:
    def __init__(self, busy=False, *, omit_busy=False):
        self.before = stop_packet()
        self.after = stop_packet(2, mail_busy=busy)
        if omit_busy:
            self.after["telemetry"].pop("mailBusy")
        self.commands = []

    def stop_snapshot(self):
        return json.dumps(self.after if self.commands else self.before)

    def send_stop(self, wire):
        self.commands.append(wire)
        self.after["ack"] = wire.split("|")[1]


class MailboxStopProofTests(unittest.TestCase):
    def test_stop_projection_includes_mail_busy_and_survives_unrelated_bad_data(self):
        value = stop_packet(mail_busy=True)
        value.update(mail={"broken": "business data"}, items=None)
        self.assertTrue(desktop.parse_stop_snapshot(json.dumps(value))["mailBusy"])
        value["telemetry"]["mailBusy"] = False
        self.assertFalse(desktop.parse_stop_snapshot(json.dumps(value))["mailBusy"])
        value["telemetry"].pop("mailBusy")
        self.assertTrue(desktop.parse_stop_snapshot(json.dumps(value))["mailBusy"])
        value["telemetry"]["mailVersion"] = 0
        self.assertFalse(desktop.parse_stop_snapshot(json.dumps(value))["mailBusy"])

    def test_stop_and_pause_cannot_confirm_while_mailbox_busy_or_state_unknown(self):
        for mode in ("STOP", "HOLDALL"):
            for options in ({"busy": True}, {"omit_busy": True}):
                bridge = StopBridge(**options)
                ledger = Mock(spec=desktop.Ledger)
                client = desktop.ProtocolClient(bridge, ledger=ledger)
                with self.subTest(mode=mode, options=options), self.assertRaises(desktop.ValidationError):
                    if mode == "STOP":
                        client.stop_automation("fixture-stop")
                    else:
                        client.hold_automation("fixture-hold", "")
                self.assertEqual(len(bridge.commands), 1)
                self.assertEqual(ledger.mock_calls, [])

    def test_idle_mailbox_permits_existing_stop_and_universal_pause_proof(self):
        for mode in ("STOP", "HOLDALL"):
            bridge = StopBridge()
            client = desktop.ProtocolClient(bridge)
            if mode == "STOP":
                result = client.stop_automation("fixture-stop")
                self.assertFalse(result["telemetry"]["mailBusy"])
            else:
                result = client.hold_automation("fixture-hold", "")
                self.assertFalse(result["mailBusy"])
            self.assertEqual(len(bridge.commands), 1)
            self.assertIn("|" + mode, bridge.commands[0])


if __name__ == "__main__":
    unittest.main()
