"""Hot-update boundaries using fake transport and in-memory ledgers only."""
from dataclasses import asdict, replace
import contextlib
import io
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from desktop import Config, Journal, ProtocolClient, Rule, ValidationError, main, parse_snapshot
from test_desktop import FakeBridge, MemoryLedger, snapshot
from winbridge import InputBusy, InputStopped, SnapshotUnavailable
import test_reconcile


def config(price=43, *, cost=None, enabled=True):
    return Config(rules=(Rule(3372, sellBatch=10, maxListed=20, sellMin=price,
                              costCopper=cost, enabled=enabled),), jump_interval=0)


def ready(seq=1, **overrides):
    return snapshot(seq, running=True, phase="ready", pending="sell", actionId="3",
                    intent={"itemId": 3372, "qty": 5, "price": 43, "total": 0}, **overrides)


def applied(seq, bridge, **overrides):
    request = bridge.commands[-1].split("|")[1]
    return snapshot(seq, running=True, phase="scanning", ack=request, configAck=request,
                    configRevision=2, **overrides)


def driver():
    value = test_reconcile.PauseRecheckQueueTests().driver()
    value.config = config(cost=20)
    value._init_config_updates()
    value.active, value.active_generation = True, 0
    value.waiting_ui, value._read_failures = False, 0
    value.client.last_snapshot = None
    value.client.snapshot.return_value = snapshot()
    value.ledger = MemoryLedger()
    value.config_ack = "fixture-config"
    return value


class LocalCostFieldsTests(unittest.TestCase):
    def test_cost_none_zero_and_fee_bounds_do_not_change_wire(self):
        original = Rule(3372)
        for cost in (None, 0, 100000000):
            for fee in (0, 500, 10000):
                changed = Rule.parse({**asdict(original), "costCopper": cost, "feeBps": fee})
                self.assertEqual((changed.costCopper, changed.feeBps), (cost, fee))
                self.assertEqual(changed.wire(), original.wire())
        for change in ({"costCopper": True}, {"costCopper": -1}, {"costCopper": 1.2},
                       {"feeBps": True}, {"feeBps": 10001}, {"feeBps": -1}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                Rule.parse({**asdict(original), **change})


class HotUpdateDriverTests(unittest.TestCase):
    def test_scan_and_config_keep_existing_running_state(self):
        for operation in ("SCAN", "CONFIG"):
            for active in (True, False):
                with self.subTest(operation=operation, active=active):
                    run = driver()
                    run.active = active
                    run.client.snapshot.return_value = snapshot(running=True)
                    result = snapshot(2, running=True, configAck="new", configRevision=2)
                    run.client.command.return_value = run.client.last_snapshot = result
                    run._job("refresh", operation, config(), 0, True)
                    self.assertEqual(run.active, active)
                    self.assertEqual(run.active_generation, 0)
                    run.bridge.action.assert_not_called()

    def test_scan_does_not_resume_after_pause_during_reply(self):
        run = driver()
        run.client.snapshot.return_value = snapshot(running=True)
        def reply(operation, *args, **kwargs):
            if operation == "SCAN":
                run.pause()
            return snapshot(2, running=True, configAck="new", configRevision=2)
        run.client.command.side_effect = reply
        run._job("refresh", "SCAN", config(), 0, True)
        self.assertFalse(run.active)
        self.assertTrue(run.stop.is_set())

    def test_running_refresh_waits_for_submitted_trade_without_resending(self):
        for operation in ("SCAN", "CONFIG"):
            with self.subTest(operation=operation):
                run = driver()
                run.bridge.delay = Mock()
                run.ledger.prepare(ready())
                calls = []
                def observe():
                    calls.append("snapshot")
                    if len(calls) == 1:
                        return snapshot(2, running=True, phase="wait", transaction=True)
                    result = snapshot(3, running=True, lastResult={"actionId": "3", "status": "confirmed"})
                    run.ledger.observe(result)
                    return result
                def command(name, *args, **kwargs):
                    self.assertIsNone(run.ledger.state["pending"])
                    calls.append(name)
                    result = snapshot(4, running=True, configAck="new", configRevision=2)
                    run.client.last_snapshot = result
                    return result
                run.client.snapshot.side_effect, run.client.command.side_effect = observe, command
                run._job("refresh", operation, config(), 0, True)
                self.assertEqual(calls[:3], ["snapshot", "snapshot", "CONFIG"])
                self.assertTrue(run.active)
                run.bridge.action.assert_not_called()

    def test_refresh_failure_keeps_unresolved_trade_and_never_applies_config(self):
        run = driver()
        run.ledger.prepare(ready())
        old = run.ledger.state["pending"].copy()
        run.client.snapshot.return_value = snapshot(2, running=True, phase="error", transaction=True, unknown=True)
        with self.assertRaisesRegex(ValidationError, "结果未知"):
            run._job("refresh", "SCAN", config(), 0, True)
        self.assertTrue(run.active)
        self.assertEqual(run.ledger.state["pending"], old)
        run.client.command.assert_not_called()

    def test_late_start_ack_does_not_undo_stop_generation(self):
        run = driver()
        run.active = False
        def command(name, *args, **kwargs):
            if name == "START":
                run.emergency.cancel_requests()
                run.emergency.latched.set()
            return snapshot(2, running=True, configAck="new", configRevision=2)
        run.client.command.side_effect = command
        with self.assertRaises(InputStopped):
            run._job("start", "START", config(), 0, True)
        self.assertFalse(run.active)
        self.assertTrue(run.stop.is_set())
        self.assertTrue(run.emergency.latched.is_set())

    def test_explicit_start_and_scan_override_older_saved_budget(self):
        for operation in ("START", "SCAN", "CONFIG"):
            with self.subTest(operation=operation):
                run = driver()
                run.pause()
                saved = replace(config(), budget=1000)
                run.update_config(saved)
                submitted = replace(saved, budget=19, interval=300, interval_max=300)
                run.submit(operation, submitted)
                run.client.command.return_value = snapshot(2, configAck="new", configRevision=2, running=True)
                job = run.jobs.get_nowait()
                run.client.command.return_value["runStartRequest"] = job[0]
                run._job(*job)
                self.assertEqual(run.client.command.call_args_list[0].args, ("CONFIG", submitted))
                self.assertEqual(run.config, submitted)

    def test_direct_explicit_job_uses_its_new_budget(self):
        run = driver()
        run.pause()
        saved = replace(config(), budget=1000)
        run.update_config(saved)
        submitted = replace(saved, budget=19, interval=300, interval_max=300)
        run.client.command.return_value = snapshot(2, configAck="new", configRevision=2, running=True)
        run._job("start", "START", submitted, run.emergency.request_token(), True)
        self.assertEqual(run.config, submitted)

    def test_edit_after_start_queued_wins_over_start_form(self):
        run = driver()
        run.pause()
        run.submit("START", replace(config(), budget=1000))
        latest = replace(config(45), budget=19, interval=300, interval_max=300)
        run.update_config(latest)
        run.client.command.return_value = snapshot(2, configAck="new", configRevision=2, running=True)
        job = run.jobs.get_nowait()
        run.client.command.return_value["runStartRequest"] = job[0]
        run._job(*job)
        self.assertEqual(run.client.command.call_args_list[0].args, ("CONFIG", latest))
        self.assertEqual(run.config, latest)

    def test_newer_already_applied_edit_is_not_reverted_by_queued_start(self):
        run = driver()
        run.submit("START", replace(config(), budget=1000))
        latest = replace(config(45), budget=19)
        run.update_config(latest)
        run.client.command.return_value = snapshot(2, configAck="new", configRevision=2, running=True)
        run._apply_pending_config(snapshot(running=True))
        self.assertIsNone(run._pending_config)
        job = run.jobs.get_nowait()
        run.client.command.return_value["runStartRequest"] = job[0]
        run._job(*job)
        self.assertEqual(run.config, latest)
        self.assertTrue(all(call.args[1] == latest for call in run.client.command.call_args_list if call.args[0] == "CONFIG"))

    def test_full_queue_does_not_publish_rejected_config(self):
        run = driver()
        for _ in range(16):
            run.submit("RECHECK")
        previous = run.desired_config, run.desired_revision, run._pending_config
        with self.assertRaises(ValidationError):
            run.submit("START", replace(config(), budget=19))
        self.assertEqual((run.desired_config, run.desired_revision, run._pending_config), previous)

    def test_latest_wins_and_never_stops_active_driver(self):
        run = driver()
        first = run.update_config(config(44))
        latest = run.update_config(config(45))
        run.client.command.return_value = snapshot(2, configAck="new", configRevision=2, running=True)
        self.assertTrue(run._apply_pending_config(snapshot(running=True)))
        run.client.command.assert_called_once_with("CONFIG", config(45), require_config_ack=True)
        self.assertTrue(run.active)
        self.assertEqual(run.config, config(45))
        self.assertEqual(run.applied_revision, run.desired_revision)
        self.assertFalse(run.updating)
        results = []
        while not run.request_results.empty():
            results.append(run.request_results.get_nowait())
        self.assertTrue(any(row["request"] == first and row.get("superseded") for row in results))
        self.assertTrue(any(row["request"] == latest and row.get("applied") for row in results))

    def test_paused_and_f12_updates_only_save_without_resuming(self):
        for f12 in (False, True):
            run = driver()
            run.pause()
            if f12:
                run.emergency.latched.set()
            old = run.config
            run.update_config(config(46))
            self.assertFalse(run.active)
            self.assertFalse(run.updating)
            self.assertTrue(run.stop.is_set())
            self.assertEqual(run.config, old)
            self.assertEqual(run.desired_config, config(46))
            run._apply_pending_config(snapshot(running=True))
            run.client.command.assert_not_called()
            self.assertEqual(run.emergency.latched.is_set(), f12)

    def test_submitted_sell_waits_for_matching_confirmation(self):
        run = driver()
        run.ledger.prepare(ready())
        run.update_config(config(48))
        self.assertFalse(run._apply_pending_config(snapshot(2, running=True, phase="wait", transaction=True)))
        run.client.command.assert_not_called()
        final = snapshot(3, running=True, lastResult={"actionId": "3", "status": "confirmed"})
        run.ledger.observe(final)
        run.client.command.return_value = {**final, "configAck": "new", "configRevision": 2}
        self.assertTrue(run._apply_pending_config(final))
        self.assertEqual(run.config, config(48))

    def test_unknown_transaction_prevents_config_switch(self):
        run = driver()
        run.update_config(config(48))
        with self.assertRaises(ValidationError):
            run._apply_pending_config(snapshot(running=True, unknown=True))
        run.client.command.assert_not_called()
        self.assertNotEqual(run.config, config(48))

    def test_edit_during_config_ack_is_applied_before_any_later_action(self):
        run = driver()
        run.update_config(config(44))
        def first_ack(*args, **kwargs):
            run.update_config(config(45))
            return snapshot(2, configAck="first", configRevision=2, running=True)
        run.client.command.side_effect = first_ack
        run._apply_pending_config(snapshot(running=True))
        self.assertEqual(run.config, config(44))
        self.assertEqual(run.desired_config, config(45))
        self.assertTrue(run.updating)
        self.assertFalse(run._action_ready(ready()))
        run.client.command.side_effect = None
        run.client.command.return_value = snapshot(3, configAck="latest", configRevision=3, running=True)
        run._apply_pending_config(snapshot(2, running=True))
        self.assertEqual(run.config, config(45))
        self.assertFalse(run.updating)

    def test_pause_during_ack_does_not_restart_or_clear_stop(self):
        run = driver()
        run.update_config(config(44))
        def paused_ack(*args, **kwargs):
            run.pause()
            return snapshot(2, configAck="new", configRevision=2, running=True)
        run.client.command.side_effect = paused_ack
        run._apply_pending_config(snapshot(running=True))
        self.assertFalse(run.active)
        self.assertTrue(run.stop.is_set())
        self.assertEqual(run.config, config(44))

    def test_all_rules_disabled_can_apply_while_driver_remains_active(self):
        run = driver()
        disabled = config(enabled=False)
        run.update_config(disabled)
        run.client.command.return_value = snapshot(2, configAck="disabled", configRevision=2, running=True)
        run._apply_pending_config(snapshot(running=True))
        self.assertTrue(run.active)
        self.assertFalse(run.config.rules[0].enabled)


class AuctionHouseWaitingTests(unittest.TestCase):
    def poll_frames(self, frames, prepare=None):
        run = driver()
        bridge = FakeBridge(frames)
        bridge.assert_ready = Mock()
        run.bridge = bridge
        run.client = ProtocolClient(bridge, ledger=run.ledger, on_prepare=prepare)
        return run, bridge

    def test_close_before_step_snapshot_or_arm_baseline_waits_without_sending(self):
        for stage in ("step", "arm"):
            with self.subTest(stage=stage):
                frames = [ready(1)] + ([ready(2)] if stage == "arm" else [])
                frames.append(snapshot(len(frames) + 1, running=True, ah=False, phase="wait"))
                run, bridge = self.poll_frames(frames)
                run._poll()
                self.assertTrue(run.active)
                self.assertTrue(run.waiting_ah)
                self.assertIsNone(run.ledger.state["pending"])
                self.assertFalse(bridge.commands)
                self.assertEqual(bridge.actions, 0)

    def test_close_during_arm_reply_waits_before_any_trade_key(self):
        for receipt in ({}, {"actionId": "3", "status": "not_sent"}):
            with self.subTest(receipt=receipt):
                def closed_ack(bridge):
                    return snapshot(4, running=True, ah=False, phase="wait", lastResult=receipt,
                                    ack=bridge.commands[-1].split("|")[1])
                run, bridge = self.poll_frames([ready(1), ready(2), ready(3), closed_ack])
                run._poll()
                self.assertTrue(run.waiting_ah)
                self.assertTrue(run.active)
                self.assertIsNone(run.ledger.state["pending"])
                self.assertEqual(len(bridge.commands), 1)
                self.assertEqual(bridge.actions, 0)

    def test_close_after_trade_key_requires_matching_server_receipt(self):
        for status in ("confirmed", "not_sent", "missing", "wrong_id", "unknown", "transaction"):
            with self.subTest(status=status):
                receipt = {"actionId": "3", "status": status} if status in {"confirmed", "not_sent"} else {}
                if status == "wrong_id":
                    receipt = {"actionId": "4", "status": "not_sent"}
                changes = {status: True} if status in {"unknown", "transaction"} else {}
                frames = [ready(1), ready(2), ready(3),
                          lambda bridge: ready(4, ack=bridge.commands[-1].split("|")[1]),
                          snapshot(5, running=True, ah=False, phase="wait", lastResult=receipt, **changes)]
                run, bridge = self.poll_frames(frames)
                if status in {"confirmed", "not_sent"}:
                    run._poll()
                    self.assertTrue(run.waiting_ah)
                    self.assertIsNone(run.ledger.state["pending"])
                else:
                    run._poll()
                    self.assertTrue(run.waiting_ah)
                    self.assertIsNotNone(run.ledger.state["pending"])
                self.assertEqual(bridge.actions, 1)
                self.assertEqual(len(bridge.commands), 1)

    def test_closed_arm_keeps_preparation_only_for_unknown_or_transaction(self):
        for changes in ({"unknown": True}, {"transaction": True}, {"error": "uncertain"}, {"running": False}):
            with self.subTest(changes=changes):
                closed = snapshot(3, running=True, ah=False, phase="wait")
                closed.update(changes)
                run, bridge = self.poll_frames([ready(1), ready(2), closed])
                with self.assertRaises(ValidationError):
                    run._poll()
                self.assertEqual(run.ledger.state["pending"] is not None,
                                 bool(changes.get("unknown") or changes.get("transaction")))
                self.assertFalse(bridge.commands)
                self.assertEqual(bridge.actions, 0)

    def test_closed_arm_does_not_clear_unrelated_or_unpersisted_preparation(self):
        for fail_save in (False, True):
            with self.subTest(fail_save=fail_save):
                run, bridge = self.poll_frames([ready(1), ready(2), snapshot(3, running=True, ah=False, phase="wait")])
                if fail_save:
                    original_save = run.ledger._save
                    def save(value):
                        if value["pending"] is None:
                            raise OSError("fixture cannot persist discard")
                        original_save(value)
                    run.ledger._save = save
                else:
                    run.client.on_prepare = lambda _: run.ledger.state["pending"].update(actionId="other")
                with self.assertRaises((ValidationError, OSError)):
                    run._poll()
                self.assertIsNotNone(run.ledger.state["pending"])
                self.assertFalse(run.waiting_ah)
                self.assertEqual(bridge.actions, 0)

    def test_safe_unsent_discard_preserves_budget_high_water_and_new_start_is_not_needed(self):
        def closed(_):
            return snapshot(3, running=True, ah=False, phase="wait", spent=19, buyCount=1)
        run, bridge = self.poll_frames([ready(1), ready(2), closed,
                                      snapshot(4, running=True, phase="scanning", spent=19, buyCount=1)])
        run._poll()
        self.assertTrue(run.waiting_ah)
        self.assertEqual((run.ledger.state["spent"], run.ledger.state["buyCount"]), (19, 1))
        run._poll()
        self.assertTrue(run.active)
        self.assertFalse(run.waiting_ah)
        self.assertFalse(bridge.commands)

    def test_closed_house_keeps_intent_and_polls_without_timeout_or_input(self):
        run = driver()
        run.config = replace(run.config, jump_interval=30)
        run.wait_since = run.scan_since = 1
        run.client.snapshot.return_value = snapshot(running=True, ah=False, phase="wait")
        for now in (100, 1000000, 2000000):
            with patch("desktop.time.monotonic", return_value=now):
                run._poll()
            self.assertTrue(run.active)
            self.assertTrue(run.waiting_ah)
            self.assertEqual(run.next_poll, now + 2)
            self.assertIsNone(run.wait_since)
            self.assertIsNone(run.scan_since)
        run.client.command.assert_not_called()
        run.client.step.assert_not_called()
        run.bridge.action.assert_not_called()
        run.bridge.jump.assert_not_called()
        self.assertEqual(run.notify.call_count, 1)

    def test_reopened_fresh_house_resumes_with_a_new_scan_timeout(self):
        run = driver()
        run.waiting_ah, run.wait_since, run.scan_since = True, 1, 1
        run.client.snapshot.return_value = snapshot(3, running=True, phase="scanning")
        with patch("desktop.time.monotonic", return_value=1000000):
            run._poll()
        self.assertTrue(run.active)
        self.assertFalse(run.waiting_ah)
        self.assertEqual(run.scan_since, 1000000)
        self.assertIsNone(run.wait_since)
        run.client.command.assert_not_called()

    def test_reopened_ready_action_uses_existing_submission_path_once(self):
        run = driver()
        run.waiting_ah = True
        run.client.snapshot.return_value = ready(4)
        run.client.step.return_value = snapshot(5, running=True, phase="wait", transaction=True)
        run._poll()
        run.client.step.assert_called_once_with(expected_action=ready(4))
        self.assertTrue(run.active)
        self.assertFalse(run.waiting_ah)
        self.assertIsNotNone(run.wait_since)

    def test_waiting_still_rejects_replayed_snapshot(self):
        run = driver()
        frame = snapshot(2, running=True, ah=False, phase="wait")
        bridge = FakeBridge([frame, frame])
        bridge.assert_ready = Mock()
        run.bridge = bridge
        run.client = ProtocolClient(bridge, ledger=run.ledger)
        run._poll()
        with self.assertRaises(ValidationError):
            run._poll()
        self.assertEqual(bridge.commands, [])
        self.assertEqual(bridge.actions, 0)

    def test_unknown_or_submitted_close_fails_without_erasing_ledger(self):
        for kind in ("unknown", "transaction", "ledger", "pendingTx"):
            with self.subTest(kind=kind):
                run = driver()
                changes = {"unknown": True} if kind == "unknown" else {"transaction": True} if kind == "transaction" else {}
                if kind == "ledger":
                    run.ledger.prepare(ready())
                if kind == "pendingTx":
                    changes["pendingTx"] = {"actionId": "3"}
                old = run.ledger.state["pending"]
                run.client.snapshot.return_value = snapshot(2, running=True, ah=False, phase="wait", **changes)
                for _ in range(4):
                    run._poll()
                self.assertTrue(run.active and run.waiting_ah)
                self.assertEqual(run.ledger.state["pending"], old)
                run.client.step.assert_not_called()
                run.client.command.assert_not_called()

    def test_confirmed_trade_can_enter_wait_after_ledger_observes_receipt(self):
        run = driver()
        run.ledger.prepare(ready())
        bridge = FakeBridge([snapshot(2, running=True, ah=False, phase="wait",
                                     lastResult={"actionId": "3", "status": "confirmed"})])
        bridge.assert_ready = Mock()
        run.bridge, run.client = bridge, ProtocolClient(bridge, ledger=run.ledger)
        run._poll()
        self.assertTrue(run.waiting_ah)
        self.assertIsNone(run.ledger.state["pending"])
        self.assertEqual(bridge.actions, 0)

    def test_stop_clears_wait_and_reopening_cannot_resume_or_read(self):
        run = driver()
        run.waiting_ah = True
        old = run.submit("START")
        run.pause()
        self.assertFalse(run.active)
        self.assertFalse(run.waiting_ah)
        run.client.snapshot.return_value = ready()
        run._poll()
        run._run_loop()
        run.client.snapshot.assert_not_called()
        run.client.step.assert_not_called()
        run.client.command.assert_not_called()
        self.assertFalse(test_reconcile.PauseRecheckQueueTests.results(run)[old])

    def test_f12_clears_wait_and_does_not_resume_on_reopen(self):
        run = driver()
        run.waiting_ah = True
        run.emergency.cancel_requests()
        run.emergency.latched.set()
        run._run_loop()
        self.assertTrue(run.interrupted.is_set())
        self.assertFalse(run.active)
        self.assertFalse(run.waiting_ah)
        run.client.snapshot.assert_not_called()
        run.client.command.assert_not_called()

    def test_stop_during_closed_or_reopened_snapshot_cannot_restore_wait_or_trade(self):
        for opened in (False, True):
            with self.subTest(opened=opened):
                run = driver()
                run.waiting_ah = True
                def stopped_snapshot():
                    run.pause()
                    return ready(3, ah=opened)
                run.client.snapshot.side_effect = stopped_snapshot
                with self.assertRaises(InputStopped):
                    run._poll()
                self.assertFalse(run.active)
                self.assertFalse(run.waiting_ah)
                run.client.command.assert_not_called()
                run.client.step.assert_not_called()

    def test_start_closed_defers_first_start_until_open_and_stop_cancels_it(self):
        run = driver()
        run.active = False
        run.client.snapshot.return_value = snapshot(ah=False)
        run._job("start", "START", config(), 0, True)
        self.assertTrue(run.active and run.waiting_ah)
        self.assertFalse(run._starting["submitted"])
        run.client.command.assert_not_called()
        run.pause()
        run.client.snapshot.return_value = ready(3)
        run._poll()
        self.assertFalse(run.active or run.waiting_ah)
        run.client.command.assert_not_called()

    def test_never_started_does_not_arm_on_opened_house(self):
        run = driver()
        run.active = False
        run.client.snapshot.return_value = ready()
        run._poll()
        self.assertFalse(run.waiting_ah)
        run.client.snapshot.assert_not_called()
        run.client.step.assert_not_called()

    def test_rule_updates_wait_for_reopen_then_use_latest_config(self):
        run = driver()
        run.update_config(config(44))
        run.update_config(config(45))
        run.client.snapshot.return_value = snapshot(2, running=True, ah=False, phase="wait")
        run._poll()
        run.client.command.assert_not_called()
        self.assertTrue(run.updating)
        run.client.snapshot.return_value = snapshot(3, running=True, phase="scanning")
        run.client.command.return_value = snapshot(4, running=True, configAck="latest", configRevision=4)
        run._poll()
        run.client.command.assert_called_once_with("CONFIG", config(45), require_config_ack=True)
        self.assertEqual(run.config, config(45))
        self.assertFalse(run.waiting_ah)
        run.client.step.assert_not_called()

    def test_explicit_scan_while_waiting_keeps_wait_without_scan_timeout(self):
        run = driver()
        run.waiting_ah = True
        result = snapshot(3, running=True, ah=False, phase="wait", configAck="new", configRevision=2)
        run.client.snapshot.return_value = result
        run.client.command.return_value = result
        run._job("scan", "SCAN", config(), 0, True)
        self.assertTrue(run.active)
        self.assertTrue(run.waiting_ah)
        run.bridge.delay.assert_not_called()


class HotUpdateSubmissionTests(unittest.TestCase):
    def client(self, run, bridge, prepare=None):
        run.client = ProtocolClient(bridge, ledger=run.ledger, action_ready=run._action_ready,
                                    action_gate=run._action_gate, on_prepare=prepare)
        return run.client

    def test_ready_action_is_not_prepared_when_update_already_pending(self):
        run = driver()
        run.update_config(config(44))
        bridge = FakeBridge([ready()])
        self.client(run, bridge).step()
        self.assertIsNone(run.ledger.state["pending"])
        self.assertFalse(bridge.commands)
        self.assertEqual(bridge.actions, 0)

    def test_edit_after_arm_discards_unsent_intent_before_config(self):
        run = driver()
        frozen = []
        def arm_ack(bridge):
            run.update_config(config(44, cost=30))
            return ready(3, ack=bridge.commands[-1].split("|")[1])
        bridge = FakeBridge([ready(1), ready(2), arm_ack, ready(4), ready(5),
                             lambda bridge: applied(6, bridge, lastResult={"actionId": "3", "status": "not_sent"})])
        client = self.client(run, bridge, lambda value: frozen.append((run.ledger.state["pending"], run.config.rules[0].costCopper)))
        current = client.step()
        self.assertEqual(bridge.actions, 0)
        self.assertIsNone(run.ledger.state["pending"])
        self.assertEqual(frozen[0][1], 20)
        self.assertTrue(run._apply_pending_config(current))
        self.assertIsNone(run.ledger.state["pending"])
        self.assertEqual(run.config.rules[0].costCopper, 30)
        self.assertEqual([command.split("|")[2] for command in bridge.commands], ["ARM", "CONFIG"])

    def test_submitted_action_is_not_cancelled_by_edit_during_key_burst(self):
        run = driver()
        bridge = FakeBridge([ready(1), ready(2), lambda bridge: ready(3, ack=bridge.commands[-1].split("|")[1]),
                             snapshot(4, running=True, phase="wait", transaction=True)])
        def send_action():
            bridge.actions += 1
            run.update_config(config(44))
        bridge.action = send_action
        current = self.client(run, bridge).step()
        self.assertEqual(bridge.actions, 1)
        self.assertFalse(run._apply_pending_config(current))
        self.assertEqual(len(bridge.commands), 1)
        self.assertEqual(run.config, config(cost=20))

    def test_old_quote_can_be_cancelled_without_confirming_purchase(self):
        run = driver()
        before = snapshot(1, running=True, pending="buy", actionId="3")
        run.ledger.prepare(before)
        run.update_config(config(44))
        bridge = FakeBridge([snapshot(2, running=True, phase="wait"),
                             lambda bridge: applied(3, bridge, lastResult={"actionId": "3", "status": "not_sent"})])
        self.client(run, bridge)
        self.assertTrue(run._apply_pending_config(snapshot(1, running=True, phase="wait")))
        self.assertIsNone(run.ledger.state["pending"])
        self.assertEqual(bridge.actions, 0)
        self.assertEqual(run.ledger.state["spent"], 0)

    def test_failed_cost_prepare_prevents_even_arm_and_discards_unsent_intent(self):
        run = driver()
        bridge = FakeBridge([ready()])
        prepare = Mock(side_effect=OSError("fixture accounting failure"))
        with self.assertRaises(OSError):
            self.client(run, bridge, prepare).step()
        self.assertIsNone(run.ledger.state["pending"])
        self.assertFalse(bridge.commands)
        self.assertEqual(bridge.actions, 0)

    def test_new_config_requires_exact_persistent_ack_and_new_revision(self):
        for bad in ({"configAck": "wrong", "configRevision": 2},
                    {"configAck": None, "configRevision": 1}):
            def reply(bridge):
                request = bridge.commands[-1].split("|")[1]
                return snapshot(2, ack=request, configAck=bad["configAck"] or request, configRevision=bad["configRevision"])
            bridge = FakeBridge([snapshot(1), reply])
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                ProtocolClient(bridge).command("CONFIG", config(), require_config_ack=True)
            self.assertEqual(bridge.actions, 0)

    def test_old_addon_cannot_start_configure_or_step_new_client(self):
        old = ready(telemetry={**snapshot()["telemetry"], "rulesVersion": 2})
        for operation in ("START", "CONFIG", "SCAN", "ARM", "RECHECK", "RESET", "CANCELNEW", "step"):
            bridge, ledger = FakeBridge([old]), MemoryLedger()
            client = ProtocolClient(bridge, ledger=ledger)
            with self.subTest(operation=operation), self.assertRaises(ValidationError):
                if operation == "step":
                    client.step()
                else:
                    client.command(operation, config(), require_config_ack=True)
            self.assertFalse(bridge.commands)
            self.assertEqual(bridge.actions, 0)
            self.assertIsNone(ledger.state["pending"])

    def test_receipts_and_owned_are_whitelisted_without_player_data(self):
        receipt = {"sourceSession": "session", "actionId": "1", "kind": "buy", "itemId": 3371,
                   "qty": 2, "total": 28, "price": 14, "at": 1000, "auctionId": 0, "status": "confirmed", "player": "omit"}
        own = {"auctionId": 123, "itemId": 3372, "quantity": 5, "unitPrice": 0, "totalPrice": 215, "status": 1, "player": "omit"}
        value = parse_snapshot(json.dumps(snapshot(receipts=[receipt], receiptEvicted=2, owned=[own], ownedComplete=True)))
        self.assertTrue(value["ownedComplete"])
        self.assertEqual(value["receiptEvicted"], 2)
        self.assertEqual(value["receipts"][0]["total"], 28)
        self.assertEqual(value["owned"][0]["totalPrice"], 215)
        self.assertNotIn("omit", json.dumps(value))


class AccountingEntryPointTests(unittest.TestCase):
    def test_journal_observes_applied_rules_before_history_and_closes_store(self):
        order = []
        with patch("market_history.HistoryStore") as history, patch("accounting.AccountingStore") as accounting:
            history.return_value.snapshot.side_effect = lambda value: order.append("history")
            accounting.return_value.observe.side_effect = lambda value, rules: order.append("accounting")
            journal = Journal(Path("unused-fixture"), rules=config(cost=20).rules)
            applied_rules = config(cost=30).rules
            value = snapshot()
            journal.snapshot(value, applied_rules)
            accounting.return_value.observe.assert_called_once_with(value, applied_rules)
            self.assertEqual(order, ["accounting", "history"])
            journal.close()
            accounting.return_value.close.assert_called_once_with()

    def test_cli_config_requires_ack_and_step_freezes_cost_before_input(self):
        for operation in ("CONFIG", "step"):
            current = replace(config(cost=20), game_exe="C:/fixture/Wow.exe")
            client, bridge, journal = Mock(), Mock(), Mock()
            client.command.return_value = client.step.return_value = snapshot()
            with patch("desktop.load_config", return_value=current), patch("desktop.ControllerLock"), \
                 patch("desktop.Ledger", return_value=MemoryLedger()), patch("desktop.Journal", return_value=journal) as ctor, \
                 patch("desktop.WindowsBridge", return_value=bridge), patch("desktop.ProtocolClient", return_value=client) as protocol, \
                 contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--step"] if operation == "step" else ["--command", operation]), 0)
                prepared = ready()
                protocol.call_args.kwargs["on_prepare"](prepared)
                journal.accounting.prepare.assert_called_once_with(prepared, current.rules)
                self.assertEqual(ctor.call_args.kwargs["rules"], current.rules)
            if operation == "CONFIG":
                client.command.assert_called_once_with("CONFIG", current, auction_id=None, require_config_ack=True)
            else:
                client.step.assert_called_once_with()
            journal.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
