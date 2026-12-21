"""Paused START and cross-run recovery contracts; in-memory transports only."""
import copy
import itertools
import unittest
from unittest.mock import patch

from wow_auction.desktop import ProtocolClient, ValidationError, parse_snapshot
from tests.test_desktop import snapshot
from tests.test_hot_update import driver
from tests.test_reconcile import transaction
from tests.test_run_counter_recovery import (
    HISTORY, historical_book, history_of, pending_intent, scoped_book,
)
from tests.test_sell_recovery import RecoveryTransport
from tests.test_stop_recovery import StopBridge


def started(seq=1, **changes):
    fields = {"running": True, "runId": "new-run", "runStartRequest": "in-flight-start",
              "spent": 20, "buyCount": 2, "unknown": False, "pendingTx": {}}
    fields.update(changes)
    value = snapshot(seq, **fields)
    value["items"][0]["bought"] = 2
    return value


def held(seq, **changes):
    return started(seq, running=False, runPaused=True, automationStopped=True, **changes)


def hold_ack(seq):
    return lambda bridge: held(seq, ack=bridge.commands[-1].split("|")[1])


def resume_ack(seq):
    return lambda bridge: started(seq, ack=bridge.commands[-1].split("|")[1])


def pending_start(book, frames):
    run = driver()
    run.ledger = book
    run._run_id = ""
    run._starting = {"request": "in-flight-start", "submitted": True}
    run.bridge = StopBridge(frames)
    run.client = ProtocolClient(run.bridge, ledger=book)
    generation = run.hold()
    return run, generation


class PausedStartCounterTests(unittest.TestCase):
    def test_delivered_start_pauses_then_resumes_with_its_saved_scope(self):
        for make_book in (historical_book, scoped_book):
            with self.subTest(previous_scope=make_book.__name__):
                book = make_book()
                run, generation = pending_start(book, [
                    started(1), hold_ack(2),
                    held(3), hold_ack(4),
                    held(5), resume_ack(6),
                ])
                run._service_game_stop()
                self.assertTrue(run.pause_confirmed and run.stop.is_set())
                self.assertTrue(run._game_stop["confirmed"])
                self.assertIsNone(run._starting)
                self.assertEqual(book.state["counterScope"]["runId"], "new-run")
                self.assertEqual(history_of(book), HISTORY)

                result = run._resume_retained_run("continue-request", None, generation)
                self.assertTrue(result["running"] and run.active)
                self.assertFalse(run.paused or run.stop.is_set())
                self.assertEqual(run._run_id, "new-run")
                self.assertEqual([wire.split("|")[2] for wire in run.bridge.commands],
                                 ["HOLDALL", "HOLDALL", "RESUME"])
                self.assertEqual(run.bridge.actions, 0)
                self.assertEqual(history_of(book), HISTORY)

    def test_scope_save_failure_keeps_start_intent_until_pause_retry_saves_it(self):
        book = scoped_book()
        before = copy.deepcopy(book.state)
        run, generation = pending_start(book, [
            started(1), hold_ack(2),
            held(3), hold_ack(4),
            held(5), hold_ack(6),
            held(7), resume_ack(8),
        ])
        intent = run._starting
        with patch.object(book, "_save", side_effect=ValidationError("save unavailable")):
            run._service_game_stop()
        self.assertEqual(book.state, before)
        self.assertIs(run._starting, intent)
        self.assertIs(run._retained_run["starting"], intent)
        self.assertFalse(run._game_stop["confirmed"] or run.pause_confirmed)
        self.assertTrue(run.stop.is_set())
        self.assertEqual(run._run_id, "")

        run._game_stop["next"] = 0
        run._service_game_stop()
        self.assertTrue(run.pause_confirmed and run._game_stop["confirmed"])
        self.assertIsNone(run._starting)
        self.assertEqual(book.state["counterScope"]["runId"], "new-run")
        run._resume_retained_run("continue-request", None, generation)
        self.assertTrue(run.active and not run.stop.is_set())
        self.assertEqual([wire.split("|")[2] for wire in run.bridge.commands],
                         ["HOLDALL", "HOLDALL", "HOLDALL", "RESUME"])
        self.assertEqual(history_of(book), HISTORY)
        self.assertEqual(run.bridge.actions, 0)

    def test_another_starts_pause_receipt_neither_binds_nor_adopts_its_run(self):
        book = scoped_book()
        before = copy.deepcopy(book.state)
        run, _ = pending_start(book, [
            started(1, runStartRequest="other-start"),
            lambda bridge: held(2, ack=bridge.commands[-1].split("|")[1],
                                runStartRequest="other-start"),
        ])
        intent = run._starting
        run._service_game_stop()
        self.assertTrue(run.pause_confirmed)
        self.assertTrue(run._retained_run["resumeBlocked"])
        self.assertIs(run._starting, intent)
        self.assertEqual(run._run_id, "")
        self.assertEqual(book.state, before)
        self.assertEqual(run.bridge.actions, 0)

    def test_bad_or_unknown_pause_receipt_never_confirms_or_rebinds(self):
        for changes in ({"ack": "wrong"}, {"session": "other-session"},
                        {"unknown": True}, {"transaction": True}):
            with self.subTest(changes=changes):
                book = scoped_book()
                before = copy.deepcopy(book.state)
                def bad_ack(bridge):
                    fields = {"ack": bridge.commands[-1].split("|")[1], **changes}
                    return held(2, **fields)
                run, _ = pending_start(book, [started(1), bad_ack])
                intent = run._starting
                run._service_game_stop()
                self.assertFalse(run.pause_confirmed or run._game_stop["confirmed"])
                self.assertIs(run._starting, intent)
                self.assertEqual(book.state, before)
                self.assertTrue(run.stop.is_set())
                self.assertEqual(run.bridge.actions, 0)


class CrossRunRecoveryTransport(RecoveryTransport):
    def __init__(self, book, mutate=lambda value: None):
        super().__init__(book)
        self.value.update(runId="moved-run", runStartRequest="moved-start", spent=20,
                          buyCount=2, transaction=True, unknown=True,
                          pendingTx=transaction(kind="buy", qty=10, total=430))
        self.value["items"][0]["bought"] = 2
        self.mutate = mutate

    def send_command(self, command):
        super().send_command(command)
        command = self.last_logical_command
        if command is None or command.split("|")[2] != "RECOVER":
            return
        saved = self.book.state["recovery"]
        for key in ("spent", "buyCount"):
            self.value[key] = max(self.value[key], saved[key])
        for item in self.value["items"]:
            item["bought"] = max(item["bought"], saved["bought"].get(str(item["id"]), 0))
        self.value["recovery"]["resultRunId"] = self.value["runId"]
        self.mutate(self.value)


class CrossRunCounterRecoveryTests(unittest.TestCase):
    def test_explicit_recovery_uses_historical_floor_then_resumes_exact_new_scope(self):
        book = scoped_book()
        book.state["pending"] = pending_intent()
        bridge = CrossRunRecoveryTransport(book)
        old_scope = copy.deepcopy(book.state["counterScope"])
        observed_scopes = []
        bridge.before_send = lambda wire: observed_scopes.append(copy.deepcopy(book.state["counterScope"]))
        client = ProtocolClient(bridge, ledger=book)
        result = client.recover_pending()
        request = book.state["recovery"]
        self.assertEqual((request["spent"], request["buyCount"], request["bought"]),
                         (900, 90, {"3372": 90}))
        self.assertEqual(request["runId"], "moved-run")
        self.assertEqual(observed_scopes, [old_scope, old_scope])
        self.assertIsNone(book.state["pending"])
        self.assertEqual(book.state["counterScope"]["runId"], result["runId"])
        self.assertEqual(book.state["counterScope"]["startRequest"], "moved-start")
        book.check_run(result)
        resumed = client.command("RESUME", run_id=result["runId"])
        self.assertTrue(resumed["running"])
        self.assertEqual([wire.split("|")[2] for wire in bridge.commands],
                         ["PAUSE", "RECOVER", "RESUME"])
        self.assertEqual(history_of(book), HISTORY)
        self.assertEqual(bridge.actions, 0)
        regressed = copy.deepcopy(resumed)
        regressed["spent"] -= 1
        with self.assertRaises(ValidationError):
            book.check_run(regressed)

    def test_wrong_recovery_identity_or_unknown_state_cannot_migrate_scope(self):
        mutations = [(field, lambda value, field=field: value["recovery"].update({field: "wrong"}))
                     for field in ("request", "session", "runId", "resultRunId")]
        mutations.extend([
            ("targets", lambda value: value["recovery"].update(targets=[])),
            ("unknown", lambda value: value.update(unknown=True)),
        ])
        for label, mutate in mutations:
            with self.subTest(mutation=label):
                book = scoped_book()
                book.state["pending"] = pending_intent()
                scope = copy.deepcopy(book.state["counterScope"])
                bridge = CrossRunRecoveryTransport(book, mutate)
                with patch('wow_auction.desktop.time.monotonic', side_effect=itertools.count()):
                    with self.assertRaises(ValidationError):
                        ProtocolClient(bridge, ledger=book).recover_pending()
                self.assertEqual(book.state["counterScope"], scope)
                self.assertEqual(history_of(book), HISTORY)
                self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["PAUSE", "RECOVER"])
                self.assertEqual(bridge.actions, 0)
                with self.assertRaises(ValidationError):
                    book.check_run(parse_snapshot(bridge.read_snapshot()))

    def test_matched_recovery_receipt_below_requested_floor_cannot_migrate_scope(self):
        mutations = [
            ("spent", lambda value: value.update(spent=899)),
            ("buyCount", lambda value: value.update(buyCount=89)),
            ("bought", lambda value: value["items"][0].update(bought=89)),
        ]
        for label, mutate in mutations:
            with self.subTest(counter=label):
                book = scoped_book()
                scope = copy.deepcopy(book.state["counterScope"])
                bridge = CrossRunRecoveryTransport(book, mutate)
                with self.assertRaises(ValidationError):
                    ProtocolClient(bridge, ledger=book).recover_pending()
                self.assertEqual(book.state["counterScope"], scope)
                self.assertEqual(history_of(book), HISTORY)
                self.assertEqual(bridge.actions, 0)


if __name__ == "__main__":
    unittest.main()
