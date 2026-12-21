"""Automatic unknown-sell continuation; no game, filesystem, or financial input."""
import copy
import json
import unittest
from unittest.mock import Mock

import wow_auction.desktop as desktop
from wow_auction.trade_evidence import normalized_recovery_target, recovery_target
import tests.test_hot_update as hot
import tests.test_reconcile as records
import tests.test_trade_recovery as trade
from tests.test_desktop import FakeBridge, snapshot
from tests.protocol_packets import BulkPeer


class RecoveryTransport:
    def __init__(self, book, *, capable=True):
        self.book, self.commands, self.actions = book, [], 0
        self.value = quiet(runId="same-run", runActive=True)
        self.value["telemetry"]["manualRecoveryVersion"] = int(capable)
        self.value["items"][0]["bought"] = book.state["bought"].get("3372", 0)
        self.before_send = lambda command: None
        self.peer, self.packets = BulkPeer(), []

    def read_snapshot(self):
        self.value["seq"] += 1
        return json.dumps(self.value)

    def send_command(self, command):
        self.packets.append(command)
        self.value["ack"] = command.split("|")[1]
        command = self.peer.accept(command)
        self.last_logical_command = command
        if command is None:
            return None
        self.before_send(command)
        self.commands.append(command)
        parts = command.split("|")
        request, operation = parts[1:3]
        self.value["ack"] = request
        if operation == "PAUSE":
            self.value.update(running=False, runActive=False, pending="", actionId="", intent={}, phase="idle")
        elif operation == "RECOVER":
            saved = self.book.state["recovery"]
            assert saved["request"] == request
            targets = [target for target in (saved["game"], normalized_recovery_target(saved["local"], local=True)) if target]
            targets = [target for n, target in enumerate(targets) if target not in targets[:n]]
            self.value.update(transaction=False, pendingTx={}, unknown=False, error="", phase="idle", runActive=True,
                recovery={"request": request, "session": saved["session"], "runId": saved["runId"],
                          "resultRunId": "same-run", "status": "recovered", "targets": targets, "at": 1010})
        elif operation == "CONFIG":
            self.value["configAck"] = request
            self.value["configRevision"] += 1
        elif operation == "RESUME":
            self.value["running"] = True

    def delay(self, _):
        pass

    def wait_ready(self, _):
        pass


class ManualRecoveryTests(unittest.TestCase):
    def client(self, *, capable=True):
        book = records.ledger()
        book.state["pending"]["pending"] = "confirm"
        book.state["pending"]["intent"]["total"] = 215
        bridge = RecoveryTransport(book, capable=capable)
        return desktop.ProtocolClient(bridge, ledger=book), book, bridge

    def test_request_persisted_before_command_and_receipt_clears_only_pending(self):
        client, book, bridge = self.client()
        before = copy.deepcopy(book.state)
        result = client.recover_pending()
        self.assertEqual([c.split("|")[2] for c in bridge.commands], ["PAUSE", "RECOVER"])
        self.assertEqual(len(bridge.commands[-1].split("|")), 22)
        self.assertEqual(result["recovery"]["targets"][0]["kind"], "buy")
        self.assertIsNone(book.state["pending"])
        self.assertEqual({key: book.state[key] for key in ("spent", "buyCount", "bought")},
                         {key: before[key] for key in ("spent", "buyCount", "bought")})
        self.assertEqual(bridge.actions, 0)

    def test_unknown_quote_is_not_paid_buy_and_conflicts_remain_separate(self):
        client, book, bridge = self.client()
        book.state["pending"]["pending"] = "buy"
        tx = records.transaction(kind="buy", total=430, qty=10)
        bridge.value.update(transaction=True, pendingTx=tx, unknown=True)
        result = client.recover_pending()
        self.assertEqual({row["kind"] for row in result["recovery"]["targets"]}, {"buy", "quote"})
        self.assertEqual(len(result["recovery"]["targets"]), 2)

    def test_old_plugin_and_inflight_action_reject_before_any_command(self):
        client, _, bridge = self.client(capable=False)
        with self.assertRaisesRegex(desktop.ValidationError, "更新"):
            client.recover_pending()
        self.assertEqual(bridge.commands, [])
        client._action_in_flight = True
        with self.assertRaises(desktop.ValidationError):
            client.recover_pending()

    def test_durable_request_save_failure_sends_no_recover(self):
        client, book, bridge = self.client()
        original = book._save
        def fail(value):
            if "recovery" in value:
                raise desktop.ValidationError("save unavailable")
            original(value)
        book._save = fail
        with self.assertRaises(desktop.ValidationError):
            client.recover_pending()
        self.assertEqual([c.split("|")[2] for c in bridge.commands], ["PAUSE"])
        self.assertIsNotNone(book.state["pending"])

    def test_lost_local_save_retries_receipt_without_recover_resend(self):
        client, book, bridge = self.client()
        original = book._save
        def fail_clear(value):
            if value["pending"] is None:
                raise desktop.ValidationError("save unavailable")
            original(value)
        book._save = fail_clear
        with self.assertRaises(desktop.ValidationError):
            client.recover_pending()
        sent = list(bridge.commands)
        book._save = original
        retry = desktop.ProtocolClient(bridge, ledger=book)
        retry.recover_pending()
        self.assertEqual(bridge.commands, sent)
        self.assertIsNone(book.state["pending"])

    def test_receipt_retry_after_later_pause_reactivates_same_run_without_old_targets(self):
        client, book, bridge = self.client()
        original = copy.deepcopy(book.state)
        client.recover_pending()
        first_request = book.state["recovery"]["request"]
        for _ in range(2):
            client.command("PAUSE")
            current = client.recover_pending()
            self.assertTrue(current["runActive"])
            self.assertEqual(current["runId"], "same-run")
            self.assertEqual(current["recovery"]["targets"], [])
            self.assertNotEqual(book.state["recovery"]["request"], first_request)
            for key in ("spent", "buyCount", "bought"):
                self.assertEqual(book.state[key], original[key])
        self.assertEqual(sum(c.split("|")[2] == "RECOVER" for c in bridge.commands), 3)
        self.assertNotIn("START", [c.split("|")[2] for c in bridge.commands])
        self.assertEqual(bridge.actions, 0)

    def test_log_failure_preserves_pending_for_receipt_retry(self):
        client, book, bridge = self.client()
        def log(kind, _):
            if kind == "manual_recovery_recorded":
                raise OSError("journal unavailable")
        client.on_event = log
        with self.assertRaises(OSError):
            client.recover_pending()
        self.assertIsNotNone(book.state["pending"])
        sent = list(bridge.commands)
        desktop.ProtocolClient(bridge, ledger=book).recover_pending()
        self.assertEqual(bridge.commands, sent)

    def test_wrong_receipt_never_releases_pending(self):
        client, book, bridge = self.client()
        target = normalized_recovery_target(recovery_target(book.state["pending"], local=True), local=True)
        frame = bridge.value
        frame["recovery"] = {"request": "r", "session": frame["session"], "runId": "same-run", "resultRunId": "same-run",
                             "status": "recovered", "targets": [{**target, "qty": target["qty"] + 1}], "at": 1}
        client.snapshot()
        self.assertIsNotNone(book.state["pending"])

    def test_guard_after_pause_blocks_recovery_submission(self):
        client, book, bridge = self.client()
        def guard():
            if bridge.commands:
                raise desktop.InputStopped("F12")
        with self.assertRaises(desktop.InputStopped):
            client.recover_pending(guard=guard)
        self.assertEqual([c.split("|")[2] for c in bridge.commands], ["PAUSE"])
        self.assertIsNotNone(book.state["pending"])

    def test_driver_real_job_resumes_original_run_and_removes_temporary_journal_field(self):
        client, book, bridge = self.client()
        run = hot.driver()
        run.client, run.ledger, run.bridge = client, book, bridge
        run._ensure_bridge = Mock()
        run.accounting = Mock()
        run._schedule_jump = Mock()
        run.active = False
        request = run.submit("RECOVER", run.config)
        result = run._job(*run.jobs.get_nowait())
        self.assertTrue(run.active)
        self.assertEqual(run._run_id, "same-run")
        self.assertEqual([c.split("|")[2] for c in bridge.commands], ["PAUSE", "RECOVER", "CONFIG", "RESUME"])
        self.assertEqual(result["runId"], "same-run")
        self.assertNotIn("recovery", book.state)
        run.accounting.reopen_run_progress.assert_called_once()

    def test_driver_f12_after_receipt_does_not_resume(self):
        client, book, bridge = self.client()
        run = hot.driver()
        run.client, run.ledger, run.bridge = client, book, bridge
        run._ensure_bridge = Mock()
        def stop_after_receipt(kind, _):
            if kind == "manual_recovery_recorded":
                run.emergency.cancel_requests()
        client.on_event = stop_after_receipt
        run.submit("RECOVER", run.config)
        with self.assertRaises(desktop.InputStopped):
            run._job(*run.jobs.get_nowait())
        self.assertFalse(run.active)
        self.assertNotIn("RESUME", [c.split("|")[2] for c in bridge.commands])

    def test_parser_keeps_reserve_separate_and_rejects_invalid_numbers(self):
        value = quiet(reservedSpent=215, reservedBuyCount=5)
        value["items"][0]["reservedBought"] = 5
        parsed = desktop.parse_snapshot(json.dumps(value))
        self.assertEqual((parsed["spent"], parsed["reservedSpent"], parsed["items"][0]["bought"], parsed["items"][0]["reservedBought"]), (107, 215, 0, 5))
        value["reservedSpent"] = -1
        with self.assertRaises(desktop.ValidationError):
            desktop.parse_snapshot(json.dumps(value))


def quiet(seq=1, **changes):
    value = snapshot(seq, spent=107, buyCount=7, **changes)
    value["telemetry"]["sellContinueVersion"] = 1
    return value


def unconfirmed(seq=1, **changes):
    value = quiet(seq, **changes)
    record = records.receipt(status="unconfirmed")
    record["recordedAt"] = record.pop("verifiedAt")
    record["scanCycleId"] = 3
    value["unconfirmedSell"] = record
    return value


class SellContinueTests(unittest.TestCase):
    def test_parsing_preserves_unconfirmed_without_exporting_original_transaction(self):
        value = unconfirmed(lastResult={"actionId": "3", "status": "unconfirmed"})
        value["unconfirmedSell"]["transaction"] = {"private": "not telemetry"}
        parsed = desktop.parse_snapshot(json.dumps(value))
        self.assertEqual(parsed["unconfirmedSell"]["status"], "unconfirmed")
        self.assertNotIn("transaction", parsed["unconfirmedSell"])
        self.assertEqual(parsed["lastResult"]["status"], "unconfirmed")
        for key, bad in (("status", "confirmed"), ("kind", "buy"), ("qty", 0), ("price", 0), ("recordedAt", 0)):
            invalid = copy.deepcopy(value)
            invalid["unconfirmedSell"][key] = bad
            with self.subTest(key=key), self.assertRaises(desktop.ValidationError):
                desktop.parse_snapshot(json.dumps(invalid))

    def test_exact_summary_releases_running_sell_without_changing_counters(self):
        book = records.ledger()
        before = copy.deepcopy(book.state)
        book.observe(unconfirmed(running=True))
        self.assertEqual(book.state, {**before, "pending": None})
        saves = len(book.saves)
        book.observe(unconfirmed(2, running=True))
        self.assertEqual(len(book.saves), saves)

    def test_other_trades_and_mismatched_or_unsafe_summary_remain_pending(self):
        for kind in ("buy", "confirm", "cancel"):
            book = records.ledger()
            book.state["pending"]["pending"] = kind
            book.observe(unconfirmed())
            self.assertIsNotNone(book.state["pending"])
        for key, value in (("sourceSession", "other"), ("actionId", "4"), ("itemId", 3371),
                           ("qty", 4), ("price", 42), ("total", 1)):
            book = records.ledger()
            frame = unconfirmed(session="old-session", lastResult={"actionId": "3", "status": "unconfirmed"})
            frame["unconfirmedSell"][key] = value
            book.observe(frame)
            self.assertIsNotNone(book.state["pending"])
        for changes in ({"transaction": True}, {"unknown": True}, {"pendingTx": records.transaction()}):
            book = records.ledger()
            frame = unconfirmed()
            frame.update(changes)
            book.observe(frame)
            self.assertIsNotNone(book.state["pending"])

    def test_last_result_fallback_requires_same_session_sell_and_new_capability(self):
        for session, capable, automatic, clear in (("old-session", 1, 0, True), ("other", 1, 1, False),
                                                  ("old-session", 0, 0, False), ("old-session", 0, 1, True)):
            book = records.ledger()
            frame = quiet(session=session, lastResult={"actionId": "3", "status": "unconfirmed"})
            frame["telemetry"]["sellContinueVersion"] = capable
            frame["telemetry"]["autonomousRecoveryVersion"] = automatic
            book.observe(frame)
            self.assertEqual(book.state["pending"] is None, clear)

    def test_missing_legacy_identity_is_visible_but_not_matching_proof(self):
        book = records.ledger()
        frame = unconfirmed()
        frame["unconfirmedSell"].update(sourceSession="", at=0)
        frame = desktop.parse_snapshot(json.dumps(frame))
        book.observe(frame)
        self.assertIsNotNone(book.state["pending"])

    def test_snapshot_records_original_intent_before_releasing_it(self):
        book = records.ledger()
        pending = copy.deepcopy(book.state["pending"])
        events = []
        def event(kind, data):
            self.assertEqual(book.state["pending"], pending)
            events.append((kind, data))
        client = desktop.ProtocolClient(FakeBridge([unconfirmed()]), ledger=book, on_event=event)
        client.snapshot()
        self.assertIsNone(book.state["pending"])
        self.assertEqual(events[0][0], "sell_unconfirmed")
        self.assertEqual(events[0][1]["pending"], pending)

    def test_logging_or_ledger_write_failure_preserves_pending_for_retry(self):
        for stage in ("log", "ledger"):
            book = records.ledger()
            before = copy.deepcopy(book.state)
            events = Mock(side_effect=OSError("synthetic log failure")) if stage == "log" else None
            if stage == "ledger":
                book._save = Mock(side_effect=desktop.ValidationError("synthetic ledger failure"))
            client = desktop.ProtocolClient(FakeBridge([unconfirmed()]), ledger=book, on_event=events)
            with self.subTest(stage=stage), self.assertRaises((OSError, desktop.ValidationError)):
                client.snapshot()
            self.assertEqual(book.state, before)

    def test_local_orphan_releases_only_after_two_fresh_quiet_frames(self):
        book = records.ledger()
        before = copy.deepcopy(book.state)
        events = Mock()
        bridge = FakeBridge([quiet(1), quiet(2)])
        client = desktop.ProtocolClient(bridge, ledger=book, on_event=events)
        current = client.snapshot()
        client.release_orphan_sell(current)
        self.assertEqual(book.state, {**before, "pending": None})
        self.assertEqual(events.call_args.args[1]["reason"], "local_intent_without_active_transaction")
        self.assertEqual((bridge.commands, bridge.actions), ([], 0))

    def test_orphan_does_not_clear_arm_preparation_or_changed_state(self):
        for changes in ({"pending": "sell", "actionId": "3", "phase": "ready"},
                        {"transaction": True}, {"unknown": True}, {"phase": "wait"},
                        {"error": "still executing"}):
            book = records.ledger()
            current = quiet()
            current.update(changes)
            client = desktop.ProtocolClient(FakeBridge([]), ledger=book)
            self.assertIs(client.release_orphan_sell(current), current)
            self.assertIsNotNone(book.state["pending"])
        book = records.ledger()
        client = desktop.ProtocolClient(FakeBridge([quiet(1), quiet(2, transaction=True)]), ledger=book)
        client.release_orphan_sell(client.snapshot())
        self.assertIsNotNone(book.state["pending"])

    def test_step_in_flight_blocks_orphan_release(self):
        book = records.ledger()
        client = desktop.ProtocolClient(FakeBridge([]), ledger=book)
        client._action_in_flight = True
        client.release_orphan_sell(quiet())
        self.assertIsNotNone(book.state["pending"])
        client._action_in_flight = False
        empty_book = trade.MemoryLedger()
        bridge = FakeBridge([trade.ready(kind="sell")])
        client = desktop.ProtocolClient(bridge, ledger=empty_book)
        def preparing(_):
            self.assertTrue(client._action_in_flight)
            client.release_orphan_sell(quiet())
            self.assertIsNotNone(empty_book.state["pending"])
            raise OSError("synthetic pre-key stop")
        client.on_prepare = preparing
        with self.assertRaises(OSError):
            client.step()
        self.assertFalse(client._action_in_flight)
        self.assertEqual(bridge.actions, 0)

    def test_orphan_refuses_different_session_identity_and_old_plugin(self):
        book = records.ledger()
        client = desktop.ProtocolClient(FakeBridge([quiet(1), quiet(2, session="other")]), ledger=book)
        with self.assertRaises(desktop.ValidationError):
            client.release_orphan_sell(client.snapshot())
        self.assertIsNotNone(book.state["pending"])
        old = quiet()
        old["telemetry"]["sellContinueVersion"] = 0
        with self.assertRaisesRegex(desktop.ValidationError, "更新插件"):
            client.release_orphan_sell(old)

    def test_manual_sell_recheck_never_sends_pause_recheck_or_reset(self):
        book = records.ledger()
        first, second = records.state(1), records.state(2)
        first["telemetry"]["sellContinueVersion"] = second["telemetry"]["sellContinueVersion"] = 1
        bridge = FakeBridge([first, second])
        with self.assertRaisesRegex(desktop.ValidationError, "自动记录"):
            desktop.ProtocolClient(bridge, ledger=book).recheck_pending()
        self.assertEqual((bridge.commands, bridge.actions), ([], 0))


if __name__ == "__main__":
    unittest.main()
