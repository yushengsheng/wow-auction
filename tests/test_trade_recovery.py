"""Trade submission and recovery boundaries; fake transport and memory only."""
import copy
import json
import unittest
from unittest.mock import Mock, patch

from wow_auction.desktop import check_trade_capabilities, Driver, ProtocolClient, ValidationError, parse_snapshot
from tests.test_desktop import FakeBridge, MemoryLedger, snapshot
from wow_auction.bridge.winbridge import BridgeError, InputBusy, InputStopped, SnapshotUnavailable


def ready(seq=1, kind="buy", **changes):
    return snapshot(seq, running=True, phase="ready", pending=kind, **changes)


def ack(bridge):
    return ready(3, ack=bridge.commands[-1].split("|")[1])


class UnsubmittedIntentTests(unittest.TestCase):
    def test_pre_key_failures_clear_only_this_preparation(self):
        for stage in ("accounting", "arm_identity", "arm_error", "arm_timeout", "arm_stale", "gate_stop"):
            with self.subTest(stage=stage):
                book = MemoryLedger()
                options = {}
                frames = [ready(1), ready(2), ack]
                if stage == "accounting":
                    options["on_prepare"] = Mock(side_effect=OSError("fixture accounting failure"))
                elif stage == "arm_identity":
                    frames[2] = lambda b: ready(3, actionId="different", ack=b.commands[-1].split("|")[1])
                elif stage == "arm_error":
                    frames[2] = snapshot(3, phase="error", error="fixture rejected arm")
                elif stage == "arm_timeout":
                    frames[2] = ready(3)
                elif stage == "arm_stale":
                    frames[2] = ready(2)
                else:
                    options["action_gate"] = Mock(side_effect=InputStopped("fixture stop before key"))
                bridge = FakeBridge(frames)
                with patch('wow_auction.desktop.time.monotonic', side_effect=[0, 6]), self.assertRaises(Exception):
                    ProtocolClient(bridge, ledger=book, **options).step()
                self.assertEqual(bridge.actions, 0)
                self.assertIsNone(book.state["pending"])

    def test_deferred_gate_clears_before_followup_read_failure(self):
        def unavailable(_):
            raise SnapshotUnavailable("fixture disconnected after gate")
        book = MemoryLedger()
        bridge = FakeBridge([ready(1), ready(2), ack, unavailable])
        with self.assertRaises(SnapshotUnavailable):
            ProtocolClient(bridge, ledger=book, action_gate=lambda *_: False).step()
        self.assertIsNone(book.state["pending"])
        self.assertEqual(bridge.actions, 0)

    def test_bridge_entry_and_later_failures_keep_uncertain_trade(self):
        for stage in ("inside_bridge", "after_key", "same_ready", "event_failure"):
            with self.subTest(stage=stage):
                book = MemoryLedger()
                def unavailable(_):
                    raise SnapshotUnavailable("fixture post-key disconnect")
                bridge = FakeBridge([ready(1), ready(2), ack, ready(4) if stage == "same_ready" else unavailable])
                options = {}
                if stage == "inside_bridge":
                    bridge.action = Mock(side_effect=BridgeError("fixture partial key input"))
                elif stage == "event_failure":
                    def event(name, _):
                        if name == "action_key_sent":
                            raise OSError("fixture event write failure")
                    options["on_event"] = event
                with self.assertRaises(Exception):
                    ProtocolClient(bridge, ledger=book, **options).step()
                self.assertIsNotNone(book.state["pending"])
                if stage == "inside_bridge":
                    bridge.action.assert_called_once_with()
                else:
                    self.assertEqual(bridge.actions, 1)

    def test_bridge_proven_unsent_exception_still_clears(self):
        for exc in (InputBusy("fixture manual input"), SnapshotUnavailable("fixture pre-key read")):
            book = MemoryLedger()
            bridge = FakeBridge([ready(1), ready(2), ack])
            bridge.action = Mock(side_effect=exc)
            with self.assertRaises(type(exc)):
                ProtocolClient(bridge, ledger=book).step()
            self.assertIsNone(book.state["pending"])

    def test_conflicting_transaction_or_changed_ledger_is_not_cleared(self):
        for condition in ("transaction", "unknown", "identity", "save_failure"):
            book = MemoryLedger()
            options = {}
            if condition in {"transaction", "unknown"}:
                frames = [ready(1), ready(2, **{condition: True})]
            else:
                frames = [ready(1)]
                def prepare(_, condition=condition):
                    if condition == "identity":
                        book.state["pending"]["actionId"] = "other"
                    else:
                        book._save = Mock(side_effect=ValidationError("fixture save refused"))
                    raise OSError("fixture preparation aborted")
                options["on_prepare"] = prepare
            bridge = FakeBridge(frames)
            with self.assertRaises(Exception):
                ProtocolClient(bridge, ledger=book, **options).step()
            self.assertIsNotNone(book.state["pending"])
            self.assertEqual(bridge.actions, 0)


class PendingRecheckTests(unittest.TestCase):
    def book(self, kind="buy", session="old-session"):
        book = MemoryLedger()
        book.state.update(spent=73, buyCount=4, bought={"3371": 4})
        book.prepare(ready(kind=kind, session=session, spent=73, buyCount=4,
                           items=[{**snapshot()["items"][0], "id": 3371, "bought": 4}]))
        return book

    def quiet(self, seq, **changes):
        return snapshot(seq, session="new-session", spent=73, buyCount=4, **changes)

    def pause_frames(self, final=None, first=None):
        return [first or self.quiet(1), self.quiet(2),
                lambda b: self.quiet(3, ack=b.commands[-1].split("|")[1]), final or self.quiet(4)]

    def test_old_quote_after_reload_closes_only_after_pause_and_fresh_quiet_frame(self):
        book = self.book()
        bridge = FakeBridge(self.pause_frames())
        result = ProtocolClient(bridge, ledger=book).recheck_pending()
        self.assertEqual(result["recheckOutcome"], "quote_closed")
        self.assertIsNone(book.state["pending"])
        self.assertEqual((book.state["spent"], book.state["buyCount"], book.state["bought"]), (73, 4, {"3371": 4}))
        self.assertEqual([c.split("|")[2] for c in bridge.commands], ["PAUSE"])
        self.assertEqual(bridge.actions, 0)

    def test_pause_is_not_proof_when_fresh_state_is_unsafe(self):
        for changes in ({"running": True}, {"pending": "confirm"}, {"phase": "wait"},
                        {"transaction": True}, {"unknown": True}, {"error": "fixture unresolved"}):
            with self.subTest(changes=changes):
                book = self.book()
                before = copy.deepcopy(book.state)
                bridge = FakeBridge(self.pause_frames(final=self.quiet(4, **changes)))
                with self.assertRaises(ValidationError):
                    ProtocolClient(bridge, ledger=book).recheck_pending()
                self.assertEqual(book.state, before)
                self.assertEqual(bridge.actions, 0)

    def test_no_pause_ack_or_no_fresh_frame_preserves_quote(self):
        for stage in ("ack", "fresh"):
            book = self.book()
            frames = self.pause_frames()
            if stage == "ack":
                frames[2] = self.quiet(3)
            else:
                def unavailable(_):
                    raise SnapshotUnavailable("fixture no fresh paused state")
                frames[3] = unavailable
            with patch('wow_auction.desktop.time.monotonic', side_effect=[0, 6]), self.assertRaises((ValidationError, SnapshotUnavailable)):
                ProtocolClient(FakeBridge(frames), ledger=book).recheck_pending()
            self.assertIsNotNone(book.state["pending"])

    def test_changed_local_identity_is_preserved(self):
        book = self.book()
        def changed(_):
            book.state["pending"]["actionId"] = "other"
            return self.quiet(4)
        with self.assertRaisesRegex(ValidationError, "身份已改变"):
            ProtocolClient(FakeBridge(self.pause_frames(final=changed)), ledger=book).recheck_pending()
        self.assertEqual(book.state["pending"]["actionId"], "other")

    def test_confirmation_sell_and_cancel_never_use_quote_release(self):
        for kind in ("confirm", "sell", "cancel"):
            book = self.book(kind)
            before = copy.deepcopy(book.state)
            frames = self.pause_frames(first=self.quiet(1, running=True)) + [self.quiet(5)]
            bridge = FakeBridge(frames)
            with self.assertRaises(ValidationError):
                ProtocolClient(bridge, ledger=book).recheck_pending()
            self.assertEqual(book.state, before)
            self.assertEqual([c.split("|")[2] for c in bridge.commands], [] if kind == "sell" else ["PAUSE"])
            self.assertEqual(bridge.actions, 0)

    def test_exact_receipt_is_observed_before_type_rejection(self):
        book = self.book("confirm", "new-session")
        bridge = FakeBridge([self.quiet(1, lastResult={"actionId": "1", "status": "confirmed"})])
        result = ProtocolClient(bridge, ledger=book).recheck_pending()
        self.assertEqual(result["recheckOutcome"], "receipt_confirmed")
        self.assertIsNone(book.state["pending"])
        self.assertFalse(bridge.commands)

    def test_empty_state_is_not_reported_as_a_confirmed_listing(self):
        bridge = FakeBridge([snapshot()])
        result = ProtocolClient(bridge, ledger=MemoryLedger()).recheck_pending()
        self.assertEqual(result["recheckOutcome"], "no_pending")
        self.assertFalse(bridge.commands)

    def test_late_sell_receipt_settles_without_an_unnecessary_recheck_command(self):
        book = self.book("sell", "new-session")
        bridge = FakeBridge([self.quiet(1), self.quiet(2, lastResult={"actionId": "1", "status": "confirmed"})])
        result = ProtocolClient(bridge, ledger=book).recheck_pending()
        self.assertEqual(result["recheckOutcome"], "receipt_confirmed")
        self.assertIsNone(book.state["pending"])
        self.assertFalse(bridge.commands)

    def test_paused_recheck_errors_identify_the_actual_state(self):
        for changes, message in (({"ah": False}, "拍卖行未打开"), ({"running": True}, "仍在运行"),
                                 ({"pending": "buy"}, "待执行动作"), ({"phase": "wait"}, "等待或查询")):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValidationError, message):
                ProtocolClient._check_paused_recheck(snapshot(**changes))


class TradeSafetyCapabilityTests(unittest.TestCase):
    def old(self, seq=1):
        value = ready(seq)
        value["telemetry"].pop("tradeSafetyVersion")
        return value

    def test_old_plugin_is_readable_but_cannot_start_arm_or_step(self):
        parsed = parse_snapshot(json.dumps(self.old()))
        self.assertEqual(parsed["telemetry"]["tradeSafetyVersion"], 0)
        for operation in ("START", "ARM", "step"):
            book = MemoryLedger()
            bridge = FakeBridge([self.old()])
            client = ProtocolClient(bridge, ledger=book)
            with self.assertRaisesRegex(ValidationError, "本次交易修复"):
                if operation == "step":
                    client.step()
                else:
                    client.command(operation, action_id="1", expected_action=self.old())
            self.assertIsNone(book.state["pending"])
            self.assertFalse(bridge.commands)
            self.assertEqual(bridge.actions, 0)

    def test_current_plugin_capability_is_accepted(self):
        check_trade_capabilities(parse_snapshot(json.dumps(ready())))


class CompleteClientTradeTests(unittest.TestCase):
    def test_quote_and_distinct_confirmation_commit_one_buy(self):
        def confirmation(seq, **changes):
            return ready(seq, kind="confirm", actionId="2", **changes)
        book = MemoryLedger()
        bridge = FakeBridge([ready(1), ready(2), ack,
            confirmation(4, lastResult={"actionId": "1", "status": "prepared"}),
            confirmation(5), confirmation(6),
            lambda b: confirmation(7, ack=b.commands[-1].split("|")[1]),
            snapshot(8, spent=19, buyCount=1, lastResult={"actionId": "2", "status": "confirmed"},
                     items=[{**snapshot()["items"][0], "id": 3371, "bought": 1}])])
        client = ProtocolClient(bridge, ledger=book)
        quoted = client.step()
        self.assertEqual((quoted["pending"], quoted["actionId"]), ("confirm", "2"))
        self.assertIsNone(book.state["pending"])
        self.assertEqual(book.state["spent"], 0)
        client.step(expected_action=quoted)
        self.assertIsNone(book.state["pending"])
        self.assertEqual((book.state["spent"], book.state["buyCount"], book.state["bought"]), (19, 1, {"3371": 1}))
        self.assertEqual(bridge.actions, 2)
        self.assertEqual([c.split("|")[2:4] for c in bridge.commands], [["ARM", "1"], ["ARM", "2"]])

    def test_sell_waits_for_matching_receipt_without_resetting_buy_counts(self):
        def listing(seq, **changes):
            return ready(seq, kind="sell", intent={"itemId": 3372, "qty": 5, "price": 43, "total": 0},
                         spent=19, buyCount=1, **changes)
        book = MemoryLedger()
        bridge = FakeBridge([listing(1), listing(2),
            lambda b: listing(3, ack=b.commands[-1].split("|")[1]),
            snapshot(4, running=True, phase="wait", transaction=True, spent=19, buyCount=1),
            snapshot(5, spent=19, buyCount=1, lastResult={"actionId": "1", "status": "confirmed"})])
        client = ProtocolClient(bridge, ledger=book)
        client.step()
        self.assertIsNotNone(book.state["pending"])
        client.snapshot()
        self.assertIsNone(book.state["pending"])
        self.assertEqual((book.state["spent"], book.state["buyCount"]), (19, 1))
        self.assertEqual(bridge.actions, 1)
        self.assertEqual([c.split("|")[2] for c in bridge.commands], ["ARM"])


if __name__ == "__main__":
    unittest.main()
