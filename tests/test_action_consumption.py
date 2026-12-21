"""Queued action-key consumption is separate from actual transaction confirmation."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from wow_auction import desktop, protocol_client
from wow_auction.bridge.winbridge import BridgeError, InputBusy, InputStopped, SnapshotUnavailable
from wow_auction.storage.abnormal_orders import AbnormalOrders
from tests.test_desktop import FakeBridge, MemoryLedger, snapshot
from tests.test_hot_update import driver
import tests.test_market_lua as native
import tests.test_trade_lua as trade_lua


INTENT = {"itemId": 5997, "qty": 1, "price": 5, "total": 0}


def ready(seq, **changes):
    return snapshot(seq, running=True, phase="ready", pending="sell", actionId="3", intent=INTENT, **changes)


def arm_reply(seq):
    return lambda bridge: ready(seq, ack=bridge.commands[-1].split("|")[1])


def receipt(seq, **changes):
    row = {"sourceSession": "test-session", "actionId": "3", "kind": "sell", "status": "confirmed",
           **INTENT, "at": 10, "auctionId": 123}
    return snapshot(seq, running=True, receipts=[row], lastResult={"actionId": "3", "status": "confirmed"}, **changes)


class Clock:
    now = 0.0

    def delay(self, seconds):
        self.now += seconds


class ActionConsumptionTests(unittest.TestCase):
    def client(self, frames):
        bridge = FakeBridge(frames)
        clock = Clock()
        bridge.delay = clock.delay
        bridge.assert_ready = Mock()
        return desktop.ProtocolClient(bridge, ledger=MemoryLedger()), bridge, clock

    def test_advancing_same_ready_frame_waits_for_consumption_without_repeating_key(self):
        client, bridge, clock = self.client([ready(1), ready(2), arm_reply(3), ready(4),
            snapshot(5, running=True, phase="wait", transaction=True), receipt(6)])
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now):
            state = client.step()
        self.assertEqual((state["phase"], state["transaction"]), ("wait", True))
        self.assertIsNotNone(client.ledger.state["pending"])
        self.assertEqual(bridge.actions, 1)
        self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["ARM"])
        self.assertEqual(client.snapshot()["receipts"][0]["qty"], 1)
        self.assertIsNone(client.ledger.state["pending"])

    def test_retrying_step_after_read_failure_only_observes_the_original_action(self):
        def unavailable(_):
            raise SnapshotUnavailable("synthetic frame not published")
        client, bridge, clock = self.client([ready(1), ready(2), arm_reply(3), unavailable, ready(5),
            snapshot(6, running=True, phase="wait", transaction=True)])
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now):
            with self.assertRaises(SnapshotUnavailable):
                client.step()
            state = client.step()
        self.assertTrue(state["transaction"])
        self.assertEqual(bridge.actions, 1)
        self.assertEqual(len(bridge.commands), 1)

    def test_driver_poll_does_not_rearm_or_orphan_an_action_waiting_for_consumption(self):
        def unavailable(_):
            raise SnapshotUnavailable("synthetic first post-key read unavailable")
        run = driver()
        client, bridge, clock = self.client([ready(1), ready(2), ready(3), arm_reply(4), unavailable,
            ready(6), ready(7), snapshot(8, running=True, phase="wait", transaction=True), receipt(9)])
        run.client, run.bridge, run.ledger = client, bridge, client.ledger
        client.action_ready, client.action_gate = run._action_ready, run._action_gate
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now):
            with self.assertRaises(SnapshotUnavailable):
                run._poll()
            run._poll()
            self.assertIsNotNone(run.ledger.state["pending"])
            run._poll()
        self.assertTrue(run.active)
        self.assertIsNone(run.ledger.state["pending"])
        self.assertEqual((bridge.actions, len(bridge.commands)), (1, 1))

    def test_unconsumed_timeout_requires_exact_not_sent_proof_before_releasing_intent(self):
        def withdrawn(bridge):
            return snapshot(7, running=True, phase="scanning", ack=bridge.commands[-1].split("|")[1],
                            lastResult={"actionId": "3", "status": "not_sent"})
        client, bridge, clock = self.client([ready(1), ready(2), arm_reply(3), ready(4), ready(5), ready(6), withdrawn])
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(protocol_client, "action_wait_timeout", return_value=0.1):
            state = client.step()
        self.assertEqual(state["lastResult"], {"actionId": "3", "status": "not_sent"})
        self.assertIsNone(client.ledger.state["pending"])
        self.assertEqual((client.ledger.state["spent"], client.ledger.state["buyCount"]), (0, 0))
        self.assertEqual(bridge.actions, 1)
        self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["ARM", "SCAN"])

    def test_scan_ack_without_withdrawal_proof_keeps_the_original_pending_locked(self):
        def ack_only(bridge):
            return snapshot(7, running=True, phase="scanning", ack=bridge.commands[-1].split("|")[1])
        client, bridge, clock = self.client([ready(1), ready(2), arm_reply(3), ready(4), ready(5), ready(6), ack_only])
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(protocol_client, "action_wait_timeout", return_value=0.1):
            with self.assertRaisesRegex(desktop.ValidationError, "撤销|not_sent"):
                client.step()
        self.assertIsNotNone(client.ledger.state["pending"])
        self.assertEqual(bridge.actions, 1)
        self.assertEqual((client.ledger.state["spent"], client.ledger.state["buyCount"]), (0, 0))

    def test_transaction_observed_during_expiry_guard_prevents_scan_and_keeps_delta_wait(self):
        client, bridge, clock = self.client([ready(1), ready(2), arm_reply(3), ready(4), ready(5),
            snapshot(6, running=True, phase="wait", transaction=True), receipt(7)])
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(protocol_client, "action_wait_timeout", return_value=0.1):
            state = client.step()
        self.assertTrue(state["transaction"])
        self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["ARM"])
        self.assertIsNotNone(client.ledger.state["pending"])
        client.snapshot()
        self.assertIsNone(client.ledger.state["pending"])

    def test_scan_rejected_after_action_consumed_keeps_original_delta_confirmation(self):
        rejected = snapshot(7, running=True, phase="wait", transaction=True, error="未决交易状态下禁止新扫描。")
        client, bridge, clock = self.client([ready(1), ready(2), arm_reply(3), ready(4), ready(5), ready(6), rejected, receipt(8)])
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(protocol_client, "action_wait_timeout", return_value=0.1):
            state = client.step()
        self.assertTrue(state["transaction"])
        self.assertIsNotNone(client.ledger.state["pending"])
        self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["ARM", "SCAN"])
        self.assertEqual(bridge.actions, 1)
        client.snapshot()
        self.assertIsNone(client.ledger.state["pending"])

    def test_waiting_action_cannot_be_released_as_an_orphan_before_consumption_proof(self):
        def unavailable(_):
            raise SnapshotUnavailable("synthetic read interruption")
        client, bridge, clock = self.client([ready(1), ready(2), arm_reply(3), unavailable])
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now):
            with self.assertRaises(SnapshotUnavailable):
                client.step()
        pending = dict(client.ledger.state["pending"])
        quiet = snapshot(5, running=True)
        self.assertIs(client.release_orphan_action(quiet), quiet)
        self.assertEqual(client.ledger.state["pending"], pending)
        self.assertEqual(bridge.actions, 1)

    def fenced_client(self, *, failures=1, ambiguous=False, pending="sell"):
        bridge = FakeBridge([])
        clock, sequence, scans = Clock(), [0], [0]
        original_send = bridge.send_command
        def read():
            sequence[0] += 1
            fields = bridge.commands[-1].split("|") if bridge.commands else []
            operation = fields[2] if fields else ""
            if operation == "HOLDALL":
                value = snapshot(sequence[0], ack=fields[1], runPaused=True, automationStopped=True)
            elif operation == "RESUME":
                value = snapshot(sequence[0], ack=fields[1], running=True, phase="scanning")
            elif operation == "STOP":
                value = snapshot(sequence[0], ack=fields[1], runActive=False)
            elif operation == "SCAN" and not ambiguous:
                value = snapshot(sequence[0], ack=fields[1], running=True, phase="scanning",
                                 lastResult={"actionId": "3", "status": "not_sent"})
            else:
                value = ready(sequence[0], ack=fields[1] if fields else "")
                value["pending"] = pending
            return json.dumps(value)
        def send(wire):
            if wire.split("|")[2] == "SCAN":
                scans[0] += 1
                if scans[0] <= failures:
                    bridge.last_command_submission = {"text": wire, "submitted": ambiguous}
                    if ambiguous:
                        original_send(wire)
                        raise BridgeError("synthetic ambiguous SCAN delivery")
                    raise InputBusy("synthetic receiver unavailable before characters")
            original_send(wire)
        bridge.read_snapshot = bridge.stop_snapshot = read
        bridge.send_command, bridge.send_stop = send, original_send
        bridge.delay, bridge.assert_ready = clock.delay, Mock()
        store = AbnormalOrders(Path(tempfile.mkdtemp(prefix="consumption-fence-")) / "orders.sqlite3")
        return desktop.ProtocolClient(bridge, ledger=MemoryLedger(), abnormal_orders=store), bridge, clock, scans

    def test_proven_unsent_scan_retries_with_backoff_without_repeating_action_key(self):
        client, bridge, clock, scans = self.fenced_client(failures=1)
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(protocol_client, "action_wait_timeout", return_value=0.1):
            with self.assertRaises(InputBusy):
                client.step()
            state = client.step()
        self.assertEqual(state["lastResult"], {"actionId": "3", "status": "not_sent"})
        self.assertGreaterEqual(clock.now, 1)
        self.assertEqual((bridge.actions, scans[0]), (1, 2))
        self.assertIsNone(client.ledger.state["pending"])

    def test_unsent_scan_retry_limit_holds_archives_and_resumes_same_run_without_start(self):
        client, bridge, clock, scans = self.fenced_client(failures=99)
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(protocol_client, "action_wait_timeout", return_value=0.1):
            for _ in range(2):
                with self.assertRaises(InputBusy):
                    client.step()
            state = client.step()
        self.assertTrue(state["running"])
        self.assertEqual(state["runId"], "fixture-run")
        self.assertEqual((state["spent"], state["buyCount"]), (0, 0))
        self.assertEqual((bridge.actions, scans[0]), (1, 3))
        self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["ARM", "HOLDALL", "RESUME"])
        self.assertEqual(len(client.abnormal_orders.pending()), 1)
        self.assertIsNone(client.ledger.state["pending"])
        self.assertFalse(client.waiting_for_action)

    def test_ambiguous_scan_is_not_repeated_and_internal_hold_cannot_resume_after_user_end(self):
        client, bridge, clock, scans = self.fenced_client(failures=99, ambiguous=True)
        run = driver()
        run.client, run.bridge, run.ledger, run._abnormal_orders = client, bridge, client.ledger, client.abnormal_orders
        client.action_ready = run._action_ready
        stop = bridge.send_stop
        def hold_then_end(wire):
            stop(wire)
            run.pause()
        bridge.send_stop = hold_then_end
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(protocol_client, "action_wait_timeout", return_value=0.1):
            with self.assertRaises(InputStopped):
                client.step()
        self.assertTrue(run.stop.is_set())
        self.assertFalse(run.active)
        self.assertEqual((bridge.actions, scans[0]), (1, 1))
        self.assertNotIn("RESUME", [wire.split("|")[2] for wire in bridge.commands])
        self.assertEqual(len(client.abnormal_orders.pending()), 1)

    def test_late_actual_confirmation_during_internal_hold_is_not_reclassified_as_anomaly(self):
        client, bridge, clock, scans = self.fenced_client(failures=1, ambiguous=True)
        read = bridge.stop_snapshot
        def confirming_hold():
            state = json.loads(read())
            if bridge.commands and bridge.commands[-1].split("|")[2] == "HOLDALL":
                state.update(receipts=receipt(state["seq"])["receipts"], lastResult={"actionId": "3", "status": "confirmed"})
            return json.dumps(state)
        bridge.stop_snapshot = confirming_hold
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(protocol_client, "action_wait_timeout", return_value=0.1):
            state = client.step()
        self.assertTrue(state["running"])
        self.assertEqual(client.abnormal_orders.pending(), [])
        self.assertIsNone(client.ledger.state["pending"])
        self.assertEqual((bridge.actions, scans[0]), (1, 1))

    def test_quote_only_control_timeout_does_not_create_a_purchase_anomaly(self):
        client, bridge, clock, scans = self.fenced_client(failures=1, ambiguous=True, pending="buy")
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(protocol_client, "action_wait_timeout", return_value=0.1):
            state = client.step()
        self.assertTrue(state["running"])
        self.assertEqual(client.abnormal_orders.pending(), [])
        self.assertEqual((state["spent"], state["buyCount"]), (0, 0))
        self.assertEqual((bridge.actions, scans[0]), (1, 1))

    def test_proven_unsent_internal_resume_retries_same_request_without_resetting_run(self):
        client, bridge, clock, scans = self.fenced_client(failures=1, ambiguous=True)
        send, resumes, requests = bridge.send_command, [0], []
        def retry_resume(wire):
            if wire.split("|")[2] == "RESUME":
                resumes[0] += 1
                requests.append(wire.split("|")[1])
                if resumes[0] == 1:
                    bridge.last_command_submission = {"text": wire, "submitted": False}
                    raise InputBusy("synthetic resume receiver temporarily unavailable")
            return send(wire)
        bridge.send_command = retry_resume
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(protocol_client, "action_wait_timeout", return_value=0.1):
            state = client.step()
        self.assertTrue(state["running"])
        self.assertEqual(state["runId"], "fixture-run")
        self.assertEqual(resumes[0], 2)
        self.assertEqual(len(set(requests)), 1)
        self.assertEqual(bridge.actions, 1)
        self.assertNotIn("START", [wire.split("|")[2] for wire in bridge.commands])

    def test_ambiguous_resume_is_observed_by_exact_ack_without_a_second_resume(self):
        client, bridge, clock, scans = self.fenced_client(failures=1, ambiguous=True)
        send, resumes = bridge.send_command, [0]
        def lose_resume_ack(wire):
            if wire.split("|")[2] == "RESUME":
                resumes[0] += 1
                send(wire)
                bridge.last_command_submission = {"text": wire, "submitted": True}
                raise BridgeError("synthetic resume ack unavailable after characters")
            return send(wire)
        bridge.send_command = lose_resume_ack
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(protocol_client, "action_wait_timeout", return_value=0.1):
            state = client.step()
        self.assertTrue(state["running"])
        self.assertEqual((resumes[0], bridge.actions), (1, 1))

    def test_user_pause_during_internal_resume_backoff_prevents_any_resume_replay(self):
        client, bridge, clock, scans = self.fenced_client(failures=1, ambiguous=True)
        run = driver()
        run.client, run.bridge, run.ledger = client, bridge, client.ledger
        client.action_ready = run._action_ready
        send, delay, resumes = bridge.send_command, bridge.delay, [0]
        def busy_resume(wire):
            if wire.split("|")[2] == "RESUME":
                resumes[0] += 1
                bridge.last_command_submission = {"text": wire, "submitted": False}
                raise InputBusy("synthetic resume receiver unavailable")
            return send(wire)
        def pause_during_backoff(seconds):
            delay(seconds)
            if seconds >= 1:
                run.hold()
        bridge.send_command, bridge.delay = busy_resume, pause_during_backoff
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(protocol_client, "action_wait_timeout", return_value=0.1):
            with self.assertRaises(InputStopped):
                client.step()
        self.assertTrue(run.paused and run.stop.is_set())
        self.assertEqual((resumes[0], bridge.actions), (1, 1))

    def test_failed_internal_hold_uses_bounded_driver_stop_and_durably_releases_pending(self):
        client, bridge, clock, scans = self.fenced_client(failures=99)
        run = driver()
        run.client, run.bridge, run.ledger, run._abnormal_orders = client, bridge, client.ledger, client.abnormal_orders
        client.action_ready, client.action_gate = run._action_ready, run._action_gate
        stop = bridge.send_stop
        def unavailable_hold(wire):
            if wire.split("|")[2] == "HOLDALL":
                raise BridgeError("synthetic internal HOLD unavailable")
            return stop(wire)
        bridge.send_stop = unavailable_hold
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now), \
                patch.object(protocol_client, "action_wait_timeout", return_value=0.1):
            for attempt in range(3):
                if attempt:
                    clock.now = max(clock.now, run.next_poll)
                with self.assertRaises(InputBusy if attempt < 2 else desktop.ActionConsumptionFailed) as error:
                    run._poll()
                run._failure(error.exception)
            self.assertTrue(run.stop.is_set() and run.draining)
            self.assertIsNotNone(run.ledger.state["pending"])
            run._service_game_stop()
        self.assertTrue(run._game_stop["confirmed"])
        self.assertIsNone(run.ledger.state["pending"])
        self.assertFalse(client.waiting_for_action)
        self.assertEqual(len(run.anomalies()), 1)
        self.assertFalse(run.editing_locked)
        self.assertEqual((bridge.actions, scans[0]), (1, 3))
        self.assertNotIn("RESUME", [wire.split("|")[2] for wire in bridge.commands])

    def test_changed_same_action_amount_never_rearms_or_replaces_original_intent(self):
        changed = ready(5)
        changed["intent"] = {**INTENT, "qty": 2}
        client, bridge, clock = self.client([ready(1), ready(2), arm_reply(3), ready(4), changed])
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now):
            with self.assertRaisesRegex(desktop.ValidationError, "身份"):
                client.step()
        self.assertEqual(client.ledger.state["pending"]["intent"], INTENT)
        self.assertEqual(bridge.actions, 1)

    def test_pause_and_stop_can_fence_an_unconsumed_key_without_repeating_it(self):
        for holding in (False, True):
            with self.subTest(holding=holding):
                run = driver()
                def stopped(bridge):
                    return snapshot(5, ack=bridge.commands[-1].split("|")[1], runActive=holding,
                        runPaused=holding, automationStopped=True, lastResult={"actionId": "3", "status": "not_sent"})
                client, bridge, clock = self.client([ready(1), ready(2), arm_reply(3), ready(4), stopped])
                read = bridge.read_snapshot
                bridge.stop_snapshot = read
                bridge.send_stop = bridge.send_command
                def guarded_read():
                    if run.stop.is_set():
                        raise InputStopped("synthetic stop interrupts ordinary reads")
                    return read()
                bridge.read_snapshot = guarded_read
                def action():
                    bridge.actions += 1
                    run.hold() if holding else run.pause()
                bridge.action = action
                run.client, run.bridge, run.ledger = client, bridge, client.ledger
                client.on_drain = run._set_drain
                with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now):
                    with self.assertRaises(InputStopped):
                        client.step()
                    self.assertIsNotNone(run.ledger.state["pending"])
                    run._service_game_stop()
                self.assertTrue(run._game_stop["confirmed"])
                self.assertIsNone(run.ledger.state["pending"])
                self.assertEqual(bridge.actions, 1)
                self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["ARM", "HOLDALL" if holding else "STOP"])

    def test_submitted_timeout_archives_without_money_or_quantity_and_allows_next_poll(self):
        run = driver()
        record = {"sourceSession": "test-session", "actionId": "3", "kind": "sell", **INTENT,
                  "itemName": "合成测试物品", "at": 10, "runId": "fixture-run", "reason": "delta_not_confirmed",
                  "depositCopper": 1, "status": "pending"}
        client, bridge, clock = self.client([ready(1), ready(2), ready(3), arm_reply(4), ready(5),
            snapshot(6, running=True, phase="wait", transaction=True),
            snapshot(7, running=True, phase="interval", anomalies=[record], lastResult={"actionId": "3", "status": "unconfirmed"})])
        store = AbnormalOrders(Path(tempfile.mkdtemp(prefix="consumption-timeout-")) / "orders.sqlite3")
        client.abnormal_orders = store
        run.client, run.bridge, run.ledger, run._abnormal_orders = client, bridge, client.ledger, store
        client.action_ready, client.action_gate = run._action_ready, run._action_gate
        with patch.object(desktop.time, "monotonic", side_effect=lambda: clock.now):
            run._poll()
            self.assertIsNotNone(run.ledger.state["pending"])
            clock.now += 11
            run._poll()
        self.assertTrue(run.active)
        self.assertIsNone(run.ledger.state["pending"])
        self.assertEqual((run.ledger.state["spent"], run.ledger.state["buyCount"]), (0, 0))
        self.assertEqual(len(run.anomalies()), 1)
        self.assertEqual((bridge.actions, len(bridge.commands)), (1, 1))


@unittest.skipUnless(native.DLL.is_file(), "Existing native Lua test runtime unavailable")
class NativeActionConsumptionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        trade_lua.TradeLuaTests.setUpClass()
        cls.lua = trade_lua.TradeLuaTests.lua

    def connected(self):
        bridge = trade_lua.LuaTradeBridge(self, "{buyEnabled=false,sellBatch=1,filterEnabled=false}", setup_extra=r'''
function AC_advance(seconds) TL_clock.now=TL_clock.now+seconds; tick() end
function AC_seed_counters() DB.spent=7; DB.buyCount=2 end
function AC_posts() return TRADE_CALLS.posts end
''')
        self.addCleanup(bridge.close)
        bridge.delay = lambda seconds: bridge.execute("AC_advance(" + repr(seconds) + ")")
        client = desktop.ProtocolClient(bridge, ledger=MemoryLedger())
        return client, bridge

    def test_delayed_real_lua_action_is_consumed_once_and_confirms_actual_delta(self):
        client, bridge = self.connected()
        queued = [False, 0]
        original_read = bridge.read_snapshot
        def action():
            bridge.actions += 1
            queued[0] = True
        def read():
            if queued[0]:
                queued[1] += 1
                if queued[1] == 2:
                    bridge.execute("TL_action()")
                    queued[0] = False
            return original_read()
        bridge.action, bridge.read_snapshot = action, read
        state = client.step()
        self.assertEqual(state["receipts"][0]["kind"], "sell")
        self.assertIsNone(client.ledger.state["pending"])
        self.assertEqual(bridge.actions, 1)
        self.assertEqual(int(bridge.execute("return AC_posts()", True)), 1)

    def test_unconsumed_real_lua_key_is_fenced_by_scan_without_new_run_or_budget_reset(self):
        client, bridge = self.connected()
        initial = client.snapshot()
        bridge.execute("AC_seed_counters()")
        def unsent_key():
            bridge.actions += 1
        bridge.action = unsent_key
        with patch.object(desktop.time, "monotonic", side_effect=lambda: float(bridge.execute("return GetTime()", True))):
            state = client.step()
        self.assertEqual(state["lastResult"]["status"], "not_sent")
        self.assertEqual(state["runId"], initial["runId"])
        self.assertEqual((state["spent"], state["buyCount"]), (7, 2))
        self.assertIsNone(client.ledger.state["pending"])
        self.assertEqual(bridge.actions, 1)
        self.assertEqual(int(bridge.execute("return AC_posts()", True)), 0)
        operations = [wire.split("|")[2] for wire in bridge.commands]
        self.assertEqual(operations.count("SCAN"), 1)
        self.assertNotIn("START", operations)


if __name__ == "__main__":
    unittest.main()
