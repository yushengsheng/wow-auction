"""Run counter recovery uses memory ledgers and fake transport; no game or files."""
import copy
import json
import unittest
from unittest.mock import Mock, patch

from wow_auction.desktop import Ledger, ProtocolClient, ValidationError, parse_snapshot
from tests.test_desktop import FakeBridge, MemoryLedger, snapshot
from tests.test_driver_recovery import attach
from tests.test_hot_update import driver
from tests.test_sell_recovery import RecoveryTransport
from wow_auction.bridge.winbridge import BridgeTimeout


HISTORY = {"spent": 900, "buyCount": 90, "bought": {"3372": 90, "3371": 7}}


def current(seq=1, *, bought=2, **changes):
    fields = {"running": True, "runId": "current-run", "runStartRequest": "current-start",
              "spent": 20, "buyCount": 2, "unknown": False, "pendingTx": {}}
    fields.update(changes)
    value = snapshot(seq, **fields)
    value["items"][0]["bought"] = bought
    return parse_snapshot(json.dumps(value))


def historical_book():
    book = MemoryLedger()
    book.state.update(copy.deepcopy(HISTORY))
    return book


def scoped_book():
    book = historical_book()
    book.accept_start(current(), "current-start")
    return book


def pending_intent():
    return {"session": "test-session", "actionId": "7", "pending": "confirm",
            "intent": {"itemId": 3372, "qty": 1, "total": 19, "price": 19},
            "spent": 20, "buyCount": 2}


def history_of(book):
    return {key: book.state[key] for key in HISTORY}


class RunCounterLedgerTests(unittest.TestCase):
    def test_explicit_start_accepts_lower_cumulative_counts_and_preserves_history(self):
        book = historical_book()
        before = copy.deepcopy(book.state)
        baseline = current(running=False, runId="old-run", runStartRequest="old-start")
        book.check_start(baseline)
        self.assertEqual(book.state, before)

        result = current(2, ack="current-start")
        book.accept_start(result, "current-start")
        self.assertEqual(history_of(book), HISTORY)
        self.assertEqual(book.state["counterScope"], {
            "runId": "current-run", "startRequest": "current-start", "spent": 20,
            "buyCount": 2, "bought": {"3372": 2}})
        book.check_run(result)

    def test_same_run_counter_regressions_are_blocked_after_reload(self):
        for session in ("test-session", "reloaded-session"):
            for changes in ({"spent": 19}, {"buyCount": 1}, {"bought": 1}):
                with self.subTest(session=session, changes=changes):
                    book = scoped_book()
                    with self.assertRaises(ValidationError):
                        book.check_run(current(2, session=session, **changes))
                    self.assertEqual(history_of(book), HISTORY)

    def test_reload_without_regression_keeps_same_scope(self):
        book = scoped_book()
        reloaded = current(2, session="reloaded-session")
        book.observe(reloaded)
        book.check_run(reloaded)
        self.assertEqual(book.state["counterScope"]["runId"], "current-run")
        self.assertEqual(book.state["counterScope"]["startRequest"], "current-start")
        self.assertEqual(history_of(book), HISTORY)

    def test_observation_cannot_replace_scope_or_pollute_its_high_water_marks(self):
        book = scoped_book()
        scope = copy.deepcopy(book.state["counterScope"])
        for changes in ({"runId": "other-run"}, {"runStartRequest": "other-start"}):
            with self.subTest(changes=changes):
                alien = current(2, spent=1000, buyCount=100, bought=100, **changes)
                book.observe(alien)
                self.assertEqual(book.state["counterScope"], scope)
                with self.assertRaises(ValidationError):
                    book.check_run(alien)
        book.check_run(current(3))

    def test_current_scope_advances_independently_below_historical_maximum(self):
        book = scoped_book()
        advanced = current(2, spent=50, buyCount=5, bought=5)
        book.observe(advanced)
        self.assertEqual(history_of(book), HISTORY)
        self.assertEqual(book.counter_state(advanced)["spent"], 50)
        self.assertEqual(book.counter_state(advanced)["buyCount"], 5)
        self.assertEqual(book.counter_state(advanced)["bought"], {"3372": 5})
        with self.assertRaises(ValidationError):
            book.check_run(current(3))

    def test_repeated_start_receipt_cannot_lower_same_scope(self):
        book = scoped_book()
        book.observe(current(2, spent=50, buyCount=5, bought=5))
        before = copy.deepcopy(book.state)
        with self.assertRaises(ValidationError):
            book.accept_start(current(3), "current-start")
        self.assertEqual(book.state, before)

    def test_changed_start_request_cannot_rebase_an_existing_run_id(self):
        book = scoped_book()
        before = copy.deepcopy(book.state)
        with self.assertRaises(ValidationError):
            book.accept_start(current(2, runStartRequest="other-start", spent=3,
                                      buyCount=1, bought=1), "other-start")
        self.assertEqual(book.state, before)

    def test_new_explicit_start_replaces_scope_and_keeps_historical_evidence(self):
        book = scoped_book()
        second = current(2, runId="second-run", runStartRequest="second-start",
                         spent=3, buyCount=1, bought=1)
        book.accept_start(second, "second-start")
        book.check_run(second)
        self.assertEqual(book.state["counterScope"]["runId"], "second-run")
        self.assertEqual(book.state["counterScope"]["spent"], 3)
        self.assertEqual(history_of(book), HISTORY)

    def test_invalid_start_identity_or_unresolved_trade_never_binds(self):
        for changes in ({"runStartRequest": "other-request"}, {"runId": ""},
                        {"runActive": False}, {"runPaused": True}, {"running": False},
                        {"unknown": True}, {"transaction": True}, {"error": "declined"}):
            with self.subTest(changes=changes):
                book = historical_book()
                before = copy.deepcopy(book.state)
                with self.assertRaises(ValidationError):
                    book.accept_start(current(2, **changes), "current-start")
                self.assertEqual(book.state, before)

    def test_start_check_and_binding_preserve_unresolved_local_intent(self):
        book = historical_book()
        book.state["pending"] = pending_intent()
        before = copy.deepcopy(book.state)
        for method in (lambda: book.check_start(current()),
                       lambda: book.accept_start(current(), "current-start")):
            with self.subTest(method=method), self.assertRaises(ValidationError):
                method()
            self.assertEqual(book.state, before)

    def test_scope_save_failure_does_not_change_live_state(self):
        book = historical_book()
        before = copy.deepcopy(book.state)
        with patch.object(book, "_save", side_effect=ValidationError("save unavailable")):
            with self.assertRaises(ValidationError):
                book.accept_start(current(), "current-start")
        self.assertEqual(book.state, before)

    def test_scope_survives_durable_reload_without_using_real_files(self):
        book = scoped_book()
        path = Mock()
        path.exists.return_value = True
        path.stat.return_value.st_size = 1000
        path.read_text.return_value = json.dumps(book.state)
        restored = Ledger(path)
        self.assertEqual(restored.state, book.state)
        restored.check_run(current(2, session="after-app-restart"))
        with self.assertRaises(ValidationError):
            restored.check_run(current(3, session="after-app-restart", spent=19))

    def test_legacy_ledger_still_blocks_regression_until_an_explicit_new_start(self):
        book = historical_book()
        book.observe(current())
        with self.assertRaises(ValidationError):
            book.check_run(current(2, session="new-session"))
        self.assertEqual(history_of(book), HISTORY)


class RunCounterClientTests(unittest.TestCase):
    def test_start_command_binds_confirmed_new_run_below_old_global_counts(self):
        book = historical_book()
        bridge = FakeBridge([
            current(1, running=False, runId="old-run", runStartRequest="old-start"),
            current(2, ack="current-start"),
        ])
        result = ProtocolClient(bridge, ledger=book).command("START", request_id="current-start")
        self.assertEqual(bridge.commands, ["WAA1|current-start|START"])
        self.assertEqual(bridge.actions, 0)
        self.assertEqual(book.state["counterScope"]["runId"], result["runId"])
        self.assertEqual(history_of(book), HISTORY)

    def test_matching_ack_without_matching_start_receipt_never_binds(self):
        book = historical_book()
        bridge = FakeBridge([
            current(1, running=False, runId="old-run", runStartRequest="old-start"),
            current(2, ack="current-start", runStartRequest="unrelated-start"),
        ])
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge, ledger=book).command("START", request_id="current-start")
        self.assertIsNone(book.state.get("counterScope"))
        self.assertEqual(history_of(book), HISTORY)
        self.assertEqual(bridge.actions, 0)

    def test_unresolved_game_trade_blocks_start_before_sending(self):
        for changes in ({"unknown": True}, {"transaction": True}):
            with self.subTest(changes=changes):
                book = historical_book()
                bridge = FakeBridge([current(running=False, **changes)])
                with self.assertRaises(ValidationError):
                    ProtocolClient(bridge, ledger=book).command("START", request_id="current-start")
                self.assertEqual((bridge.commands, bridge.actions), ([], 0))
                self.assertIsNone(book.state.get("counterScope"))
                self.assertEqual(history_of(book), HISTORY)

    def test_active_local_intent_blocks_start_without_clearing_it(self):
        book = historical_book()
        book.state["pending"] = pending_intent()
        before = copy.deepcopy(book.state["pending"])
        bridge = FakeBridge([current(running=False, phase="ready", pending="confirm", actionId="7")])
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge, ledger=book).command("START", request_id="current-start")
        self.assertEqual(book.state["pending"], before)
        self.assertEqual((bridge.commands, bridge.actions), ([], 0))
        self.assertIsNone(book.state.get("counterScope"))

    def test_resume_never_adopts_other_run_or_rebases_a_regressed_same_run(self):
        for changes in ({"runId": "other-run"}, {"spent": 19}, {"buyCount": 1}, {"bought": 1}):
            with self.subTest(changes=changes):
                book = scoped_book()
                scope = copy.deepcopy(book.state["counterScope"])
                bridge = FakeBridge([current(2, running=False, session="reloaded-session", **changes)])
                with self.assertRaises(ValidationError):
                    ProtocolClient(bridge, ledger=book).command("RESUME", run_id="current-run")
                self.assertEqual((bridge.commands, bridge.actions), ([], 0))
                self.assertEqual(book.state["counterScope"], scope)

    def test_matching_resume_after_reload_preserves_current_scope(self):
        book = scoped_book()
        bridge = FakeBridge([
            current(2, running=False, session="reloaded-session"),
            current(3, ack="continue-request", session="reloaded-session"),
        ])
        ProtocolClient(bridge, ledger=book).command(
            "RESUME", request_id="continue-request", run_id="current-run")
        self.assertEqual(bridge.commands, ["WAA1|continue-request|RESUME|current-run"])
        self.assertEqual(book.state["counterScope"]["spent"], 20)
        self.assertEqual(history_of(book), HISTORY)


class RunCounterDriverTests(unittest.TestCase):
    def test_lost_start_ack_adopts_original_request_and_binds_without_resending(self):
        run = driver()
        run.ledger = historical_book()
        run._starting, run._run_id = {"request": "current-start", "submitted": False}, ""
        run._apply_pending_config = Mock()
        bridge = attach(run, [
            current(1, running=False, runId="old-run", runStartRequest="old-start"),
        ])
        send = bridge.send_command

        def lost_ack(command):
            send(command)
            raise BridgeTimeout("ack lost after submission")

        bridge.send_command = lost_ack
        with self.assertRaises(BridgeTimeout):
            run._start_once(current(running=False, runId="old-run", runStartRequest="old-start"))
        self.assertTrue(run._starting["submitted"])
        self.assertIsNone(run.ledger.state.get("counterScope"))

        result = run._recover_state(current(2))
        self.assertEqual(result["runId"], "current-run")
        self.assertEqual(run._run_id, "current-run")
        self.assertEqual(run.ledger.state["counterScope"]["runId"], "current-run")
        self.assertEqual(bridge.commands, ["WAA1|current-start|START"])
        self.assertEqual(history_of(run.ledger), HISTORY)

    def test_submitted_start_cannot_adopt_someone_elses_receipt(self):
        run = driver()
        run.ledger = historical_book()
        run._starting, run._run_id = {"request": "current-start", "submitted": True}, ""
        bridge = attach(run, [])
        with self.assertRaises(ValidationError):
            run._recover_state(current(runStartRequest="other-start"))
        self.assertIsNone(run.ledger.state.get("counterScope"))
        self.assertEqual((run._run_id, bridge.commands, bridge.actions), ("", [], 0))

    def test_scope_save_failure_can_finish_original_start_without_a_second_start(self):
        run = driver()
        run.ledger = historical_book()
        run._starting, run._run_id = {"request": "current-start", "submitted": True}, ""
        bridge = attach(run, [])
        with patch.object(run.ledger, "_save", side_effect=ValidationError("save unavailable")):
            with self.assertRaises(ValidationError):
                run._recover_state(current())
        self.assertEqual(run._run_id, "")
        self.assertTrue(run._starting["submitted"])
        self.assertIsNone(run.ledger.state.get("counterScope"))

        run._recover_state(current(2))
        self.assertEqual(run._run_id, "current-run")
        self.assertEqual(run.ledger.state["counterScope"]["spent"], 20)
        self.assertEqual((bridge.commands, bridge.actions), ([], 0))


class RunCounterManualRecoveryTests(unittest.TestCase):
    @staticmethod
    def replacement_receipt(book, **changes):
        scope = book.state["counterScope"]
        request = {"request": "recover-request", "session": "test-session", "runId": scope["runId"],
                   "game": None, "local": None, "spent": scope["spent"], "buyCount": scope["buyCount"],
                   "bought": dict(scope["bought"])}
        result = current(2, runId="replacement-run", runStartRequest="recover-request", **changes)
        result["telemetry"]["manualRecoveryVersion"] = 1
        result["recovery"] = {"request": request["request"], "session": request["session"],
                              "runId": request["runId"], "resultRunId": result["runId"],
                              "status": "recovered", "targets": [], "at": 1010}
        return request, result

    def test_manual_recovery_uses_current_scope_floor_and_preserves_history(self):
        book = historical_book()
        book.accept_start(current(runId="same-run"), "current-start")
        bridge = RecoveryTransport(book)
        bridge.value.update(runStartRequest="current-start", spent=20, buyCount=2)
        bridge.value["items"][0]["bought"] = 2
        result = ProtocolClient(bridge, ledger=book).recover_pending()

        request = book.state["recovery"]
        self.assertEqual((request["spent"], request["buyCount"], request["bought"]),
                         (20, 2, {"3372": 2}))
        self.assertEqual([command.split("|")[2] for command in bridge.commands], ["PAUSE", "RECOVER"])
        self.assertEqual(history_of(book), HISTORY)
        self.assertEqual(book.state["counterScope"]["runId"], result["runId"])
        self.assertEqual(bridge.actions, 0)

    def test_exact_recovery_receipt_can_bind_replacement_run_without_clearing_history(self):
        book = scoped_book()
        request, result = self.replacement_receipt(book)
        book.accept_recovery(result, request)
        self.assertEqual(book.state["counterScope"]["runId"], "replacement-run")
        self.assertEqual(history_of(book), HISTORY)
        book.check_run(result)
        with self.assertRaises(ValidationError):
            book.check_run(current(3, runId="replacement-run", runStartRequest="recover-request", spent=19))

    def test_wrong_or_regressed_recovery_receipt_cannot_replace_scope(self):
        for changes in ({"spent": 19}, {"buyCount": 1}, {"bought": 1}):
            with self.subTest(changes=changes):
                book = scoped_book()
                request, result = self.replacement_receipt(book, **changes)
                before = copy.deepcopy(book.state)
                with self.assertRaises(ValidationError):
                    book.accept_recovery(result, request)
                self.assertEqual(book.state, before)
        for field in ("request", "session", "runId", "resultRunId"):
            with self.subTest(field=field):
                book = scoped_book()
                request, result = self.replacement_receipt(book)
                result["recovery"][field] = "unrelated"
                before = copy.deepcopy(book.state)
                with self.assertRaises(ValidationError):
                    book.accept_recovery(result, request)
                self.assertEqual(book.state, before)

    def test_replacement_scope_save_failure_keeps_original_scope(self):
        book = scoped_book()
        request, result = self.replacement_receipt(book)
        before = copy.deepcopy(book.state)
        with patch.object(book, "_save", side_effect=ValidationError("save unavailable")):
            with self.assertRaises(ValidationError):
                book.accept_recovery(result, request)
        self.assertEqual(book.state, before)

    def test_recovery_receipt_retry_finishes_scope_save_without_resending_recovery(self):
        book = historical_book()
        book.accept_start(current(runId="same-run"), "current-start")
        bridge = RecoveryTransport(book)
        bridge.value.update(runStartRequest="current-start", spent=20, buyCount=2)
        bridge.value["items"][0]["bought"] = 2
        send = bridge.send_command

        def replace_run(command):
            send(command)
            logical = bridge.last_logical_command
            if logical is not None and logical.split("|")[2] == "RECOVER":
                command = logical
                bridge.value.update(runId="replacement-run", runStartRequest=command.split("|")[1])
                bridge.value["recovery"]["resultRunId"] = "replacement-run"

        bridge.send_command = replace_run
        save = book._save

        def fail_new_scope(value):
            if value.get("counterScope", {}).get("runId") == "replacement-run":
                raise ValidationError("save unavailable")
            save(value)

        with patch.object(book, "_save", side_effect=fail_new_scope):
            with self.assertRaises(ValidationError):
                ProtocolClient(bridge, ledger=book).recover_pending()
        self.assertEqual(book.state["counterScope"]["runId"], "same-run")
        sent = list(bridge.commands)
        ProtocolClient(bridge, ledger=book).recover_pending()
        self.assertEqual(bridge.commands, sent)
        self.assertEqual(book.state["counterScope"]["runId"], "replacement-run")
        self.assertEqual(history_of(book), HISTORY)
        self.assertEqual(bridge.actions, 0)


if __name__ == "__main__":
    unittest.main()
