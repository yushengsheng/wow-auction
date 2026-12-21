"""Mailbox planning and protocol checks use inert snapshots, never a game client."""
import copy
import itertools
import json
import os
from pathlib import Path
import random
import unittest
from unittest.mock import patch
import uuid

from wow_auction import mailbox_service as mailbox
from wow_auction.storage.mailbox_profit import MailProfitStore


TEST_ROOT = os.environ.get("WAA_MAILBOX_TEST_ROOT") or os.environ.get("WAA_UI_TEST_ROOT")


def attachment(mail, quantity, item_id=2770, *, slot=1, cod=False, blocked=False):
    return {"mail": mail, "slot": slot, "itemId": item_id, "name": "测试矿石 " + str(item_id),
            "quantity": quantity, "cod": cod, "blocked": blocked}


def packet(rows=None):
    rows = copy.deepcopy(rows or [])
    loaded = max((row["mail"] for row in rows), default=0)
    return {"protocol": "WAA1", "version": "0.1.0", "session": "mailbox-fixture", "seq": 1, "ack": "",
            "telemetry": {"mailVersion": 1},
            "mail": {"version": 1, "open": True, "complete": True, "loaded": loaded, "total": loaded,
                     "revision": 1, "request": "", "scanId": "fixture-scan", "status": "idle", "error": "",
                     "rows": rows, "receipts": []},
            "transaction": "invalid-trade-field", "spent": {"invalid": "trade-value"},
            "items": None, "pendingTx": "unrelated-bad-trade-data"}


def rule(item_id=2770, quantity=10, enabled=True):
    return {"itemId": item_id, "quantity": quantity, "enabled": enabled}


class AttachmentPlanningTests(unittest.TestCase):
    def assert_plan(self, quantities, limit, expected):
        rows = [attachment(index + 1, quantity) for index, quantity in enumerate(quantities)]
        selected = mailbox.choose_attachments(rows, limit)
        self.assertEqual(sum(row["quantity"] for row in selected), expected)
        self.assertLessEqual(expected, limit)
        self.assertEqual(len({id(row) for row in selected}), len(selected))
        self.assertTrue(all(any(row is candidate for candidate in rows) for row in selected))
        return selected

    def test_whole_attachments_round_down_and_do_not_split(self):
        selected = self.assert_plan([20, 10], 21, 20)
        self.assertEqual([row["quantity"] for row in selected], [20])
        self.assert_plan([20], 19, 0)
        self.assert_plan([20, 10], 0, 0)

    def test_optimum_can_require_skipping_the_largest_attachment(self):
        selected = self.assert_plan([6, 4, 4], 8, 8)
        self.assertEqual([row["quantity"] for row in selected], [4, 4])

    def test_equal_stacks_keep_the_earliest_eligible_rows(self):
        selected = self.assert_plan([20] * 9, 99, 80)
        self.assertEqual([row["mail"] for row in selected], [1, 2, 3, 4])

    def test_target_above_total_takes_all_eligible_attachments(self):
        self.assert_plan([3, 8, 11], 100, 22)
        self.assert_plan([], 100, 0)

    def test_cod_and_blocked_attachments_are_never_selected(self):
        rows = [attachment(1, 6), attachment(2, 4, cod=True), attachment(3, 4, blocked=True)]
        before = copy.deepcopy(rows)
        self.assertEqual(mailbox.choose_attachments(rows, 20), [rows[0]])
        self.assertEqual(rows, before)

    def test_small_random_sets_match_exhaustive_subsets(self):
        randomizer = random.Random(20261210)
        for _ in range(160):
            rows = [attachment(index + 1, randomizer.randrange(1, 40),
                               cod=randomizer.randrange(8) == 0, blocked=randomizer.randrange(9) == 0)
                    for index in range(randomizer.randrange(12))]
            limit = randomizer.randrange(sum(row["quantity"] for row in rows) + 21)
            eligible = [row for row in rows if not row["cod"] and not row["blocked"]]
            best = max((sum(row["quantity"] for row, chosen in zip(eligible, mask) if chosen)
                        for mask in itertools.product((False, True), repeat=len(eligible))
                        if sum(row["quantity"] for row, chosen in zip(eligible, mask) if chosen) <= limit), default=0)
            with self.subTest(quantities=[row["quantity"] for row in rows], limit=limit):
                selected = mailbox.choose_attachments(rows, limit)
                self.assertEqual(sum(row["quantity"] for row in selected), best)
                self.assertEqual(len({id(row) for row in selected}), len(selected))
                self.assertTrue(all(any(row is candidate for candidate in eligible) for row in selected))

    def test_large_target_exact_solver_preserves_optimality(self):
        unit = mailbox.MAX_PLAN_UNITS + 1
        self.assert_plan([unit, unit + 2, unit + 17], unit * 2 + 2, unit * 2 + 2)
        self.assert_plan([unit, unit + 2, unit + 17], unit * 2 + 1, unit + 17)

    def test_large_plans_fail_closed_instead_of_returning_approximate_subset(self):
        unit = mailbox.MAX_PLAN_UNITS + 1
        rows = [attachment(index + 1, unit + index) for index in range(33)]
        with self.assertRaises(mailbox.MailboxError):
            mailbox.choose_attachments(rows, unit + 40)
        with self.assertRaises(mailbox.MailboxError):
            mailbox.choose_attachments([attachment(1, 1)] * (mailbox.MAX_ROWS + 1), 10)

    def test_invalid_quantities_and_targets_are_rejected(self):
        for value in (True, -1, 1.5, "10", mailbox.MAX_QUANTITY + 1):
            with self.subTest(limit=value), self.assertRaises(mailbox.MailboxError):
                mailbox.choose_attachments([], value)
        for value in (False, -1, 0, 1.5, "10"):
            with self.subTest(quantity=value), self.assertRaises(mailbox.MailboxError):
                mailbox.choose_attachments([attachment(1, value)], 100)


class MailboxSnapshotTests(unittest.TestCase):
    @staticmethod
    def parse(value):
        return mailbox.parse_mailbox_snapshot(json.dumps(value, ensure_ascii=False))

    def test_only_mailbox_contract_is_parsed_when_trade_fields_are_broken(self):
        value = packet([attachment(1, 20)])
        value["mail"]["rows"][0]["sender"] = "fixture-private-sender"
        result = self.parse(value)
        self.assertEqual(result["session"], "mailbox-fixture")
        self.assertEqual(result["mail"]["rows"][0]["quantity"], 20)
        self.assertNotIn("sender", result["mail"]["rows"][0])
        self.assertNotIn("transaction", result)

    def test_root_protocol_is_string_version_and_capability_is_strict_integer_one(self):
        for value in (1, True, "0.1.1", None):
            data = packet()
            data["version"] = value
            with self.subTest(version=value), self.assertRaises(mailbox.MailboxError):
                self.parse(data)
        for value in (0, 2, True, "1", None):
            data = packet()
            data["telemetry"]["mailVersion"] = value
            with self.subTest(capability=value), self.assertRaises(mailbox.MailboxError):
                self.parse(data)
        for value in (0, 2, True, "1", None):
            data = packet()
            data["mail"]["version"] = value
            with self.subTest(mail_version=value), self.assertRaises(mailbox.MailboxError):
                self.parse(data)

    def test_incomplete_mail_is_reported_without_being_marked_complete(self):
        data = packet([attachment(1, 10)])
        data["mail"].update(total=4, complete=False)
        result = self.parse(data)
        self.assertFalse(result["mail"]["complete"])
        self.assertEqual((result["mail"]["loaded"], result["mail"]["total"]), (1, 4))
        data["mail"]["complete"] = True
        with self.assertRaises(mailbox.MailboxError):
            self.parse(data)

    def test_duplicate_and_out_of_range_row_positions_are_rejected(self):
        changes = ({"mail": 0}, {"mail": 2}, {"mail": True}, {"slot": 0}, {"slot": 17}, {"slot": True})
        for change in changes:
            data = packet([attachment(1, 10)])
            data["mail"]["rows"][0].update(change)
            with self.subTest(change=change), self.assertRaises(mailbox.MailboxError):
                self.parse(data)
        data = packet([attachment(1, 10), attachment(1, 5)])
        with self.assertRaises(mailbox.MailboxError):
            self.parse(data)

    def test_missing_invalid_and_oversized_mail_fields_fail_closed(self):
        changes = ({"open": 1}, {"complete": 1}, {"loaded": -1}, {"total": -1}, {"total": 0},
                   {"revision": -1}, {"revision": True}, {"status": "unknown-state"}, {"rows": None},
                   {"rows": [None]}, {"rows": [attachment(1, 1)] * (mailbox.MAX_ROWS + 1)},
                   {"receipts": None}, {"receipts": [{}]}, {"error": "bad\nmessage"})
        for change in changes:
            data = packet([attachment(1, 10)])
            data["mail"].update(change)
            with self.subTest(keys=list(change)), self.assertRaises(mailbox.MailboxError):
                self.parse(data)
        for change in ({"cod": 1}, {"blocked": 0}, {"itemId": True}, {"quantity": 0}, {"name": None}):
            data = packet([attachment(1, 10)])
            data["mail"]["rows"][0].update(change)
            with self.subTest(row=change), self.assertRaises(mailbox.MailboxError):
                self.parse(data)
        for value in (None, 1, "{broken-json", "x" * 1_000_001):
            with self.subTest(kind=type(value).__name__), self.assertRaises(mailbox.MailboxError):
                mailbox.parse_mailbox_snapshot(value)

    def test_snapshot_identity_and_sequence_must_be_valid(self):
        for change in ({"protocol": "other"}, {"session": ""}, {"session": "bad\nvalue"},
                       {"seq": 0}, {"seq": True}, {"telemetry": []}, {"mail": None}):
            data = packet()
            data.update(change)
            with self.subTest(change=change), self.assertRaises(mailbox.MailboxError):
                self.parse(data)


class FakeBridge:
    """An inert mailbox server with a virtual clock and configurable receipts."""
    def __init__(self, rows=(), *, outcomes=(), scan_outcome="ready"):
        self.data = packet(rows)
        self.commands = []
        self.takes = []
        self.outcomes = list(outcomes)
        self.scan_outcome = scan_outcome
        self.now = 0.0
        self.cancelled = False
        self.freeze_sequence = False
        self.on_take = None

    def read_snapshot(self):
        if not self.freeze_sequence:
            self.data["seq"] += 1
        return json.dumps(self.data, ensure_ascii=False)

    def delay(self, seconds):
        self.now += seconds

    def _remove(self, chosen):
        mail = self.data["mail"]
        old_mail = chosen["mail"]
        mail["rows"].remove(chosen)
        if not any(row["mail"] == old_mail for row in mail["rows"]):
            for row in mail["rows"]:
                if row["mail"] > old_mail:
                    row["mail"] -= 1
            mail["loaded"] -= 1
            mail["total"] -= 1
        mail["revision"] += 1

    def send_command(self, wire):
        parts = wire.split("|")
        self.commands.append(parts)
        protocol, token, operation = parts[:3]
        if protocol != "WAA1":
            raise AssertionError("unexpected protocol")
        mail = self.data["mail"]
        self.data["ack"] = mail["request"] = token
        if operation == "MAILSCAN":
            if len(parts) != 3:
                raise AssertionError("MAILSCAN must not carry a mutation")
            mail["status"] = self.scan_outcome
            if self.scan_outcome == "error":
                mail["error"] = "fixture scan failed"
            return
        if operation != "MAILTAKE" or len(parts) != 10:
            raise AssertionError("unexpected mailbox operation")
        scan_id, revision, index, slot, item_id, quantity, session = parts[3:]
        if scan_id != mail["scanId"] or int(revision) != mail["revision"] or session != self.data["session"]:
            raise AssertionError("attachment request used stale mailbox identity")
        row = next(row for row in mail["rows"] if row["mail"] == int(index) and row["slot"] == int(slot))
        if row["itemId"] != int(item_id) or row["quantity"] != int(quantity):
            raise AssertionError("attachment request did not match current position")
        self.takes.append(copy.deepcopy(row))
        outcome = self.outcomes.pop(0) if self.outcomes else "confirmed"
        receipt = {"request": token, "status": "confirmed", "itemId": int(item_id),
                   "quantity": int(quantity), "error": ""}
        mail["status"] = "taking"
        if outcome in {"confirmed", "confirm_and_close"}:
            self._remove(row)
            mail["receipts"].append(receipt)
            mail["status"] = "ready"
            if outcome == "confirm_and_close":
                mail["open"] = False
        elif outcome == "timeout":
            pass
        elif outcome == "session_change":
            self.data["session"] = "fixture-reloaded-session"
        elif outcome == "close":
            mail["open"] = False
        elif outcome == "stale_sequence":
            mail["receipts"].append(receipt)
            self.freeze_sequence = True
        elif outcome in {"failed", "unknown"}:
            receipt.update(status=outcome, error="fixture attachment not confirmed")
            mail["receipts"].append(receipt)
        elif outcome == "wrong_quantity":
            receipt["quantity"] += 1
            mail["receipts"].append(receipt)
        elif outcome == "wrong_item":
            receipt["itemId"] += 1
            mail["receipts"].append(receipt)
        elif outcome == "other_receipt":
            receipt["request"] = "not-this-command"
            mail["receipts"].append(receipt)
        elif outcome == "reject":
            mail.update(status="error", error="fixture rejected stale attachment")
        else:
            raise AssertionError("unknown fixture outcome")
        if self.on_take is not None:
            self.on_take(self)


class MailboxClientTests(unittest.TestCase):
    @staticmethod
    def client(bridge, updates=None):
        return mailbox.MailboxClient(bridge, clock=lambda: bridge.now, timeout=.35,
                                     cancelled=lambda: bridge.cancelled,
                                     on_update=(updates.append if updates is not None else lambda data: None))

    def test_manual_scan_is_read_only_even_with_enabled_rules(self):
        bridge = FakeBridge([attachment(1, 10)])
        before = copy.deepcopy(bridge.data["mail"]["rows"])
        result = self.client(bridge).execute("MAILSCAN", [rule()], "job-scan")
        self.assertEqual([parts[2] for parts in bridge.commands], ["MAILSCAN"])
        self.assertEqual(bridge.data["mail"]["rows"], before)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["request"], "job-scan")
        self.assertEqual(result["receivedCount"], 0)

    def test_execute_selects_only_enabled_ids_and_preserves_protected_rows(self):
        rows = [attachment(1, 20), attachment(2, 10), attachment(3, 99, 999),
                attachment(4, 5, cod=True), attachment(5, 3, blocked=True), attachment(6, 7, 888)]
        bridge = FakeBridge(rows)
        result = self.client(bridge).execute("MAILTAKE", [rule(quantity=21), rule(888, 7, False)], "job-take")
        self.assertEqual([(row["itemId"], row["quantity"]) for row in bridge.takes], [(2770, 20)])
        self.assertEqual(result["receivedCount"], 20)
        self.assertEqual(result["status"], "done")
        retained = bridge.data["mail"]["rows"]
        self.assertTrue(any(row["itemId"] == 999 for row in retained))
        self.assertTrue(any(row["itemId"] == 888 for row in retained))
        self.assertTrue(any(row["cod"] for row in retained))
        self.assertTrue(any(row["blocked"] for row in retained))

    def test_execute_uses_optimal_subset_and_revalidates_shifted_mail_positions(self):
        bridge = FakeBridge([attachment(1, 6), attachment(2, 4), attachment(3, 4)])
        result = self.client(bridge).execute("MAILTAKE", [rule(quantity=8)], "job-optimal")
        self.assertEqual([row["quantity"] for row in bridge.takes], [4, 4])
        self.assertEqual(result["receivedCount"], 8)
        self.assertEqual([row["quantity"] for row in bridge.data["mail"]["rows"]], [6])

    def test_rescan_replans_even_with_identical_loaded_count_and_changes_next_target(self):
        bridge = FakeBridge([attachment(1, 10), attachment(2, 20), attachment(3, 5)])
        send = bridge.send_command

        def shift(wire):
            send(wire)
            if wire.split("|")[2] == "MAILSCAN" and len(bridge.takes) == 1:
                bridge.data["mail"]["rows"] = [attachment(1, 20), attachment(2, 10, cod=True)]

        bridge.send_command = shift
        with patch.object(mailbox, "TAKES_PER_SCAN", 1):
            result = self.client(bridge).execute("MAILTAKE", [rule(quantity=35)], "job-rescan")
        self.assertEqual([(r["mail"], r["quantity"]) for r in bridge.takes], [(3, 5), (1, 20)])
        self.assertEqual(result["receivedCount"], 25)

    def test_target_above_total_confirms_every_eligible_attachment_once(self):
        bridge = FakeBridge([attachment(1, 3), attachment(2, 8), attachment(3, 11)])
        updates = []
        result = self.client(bridge, updates).execute("MAILTAKE", [rule(quantity=100)], "job-all")
        self.assertEqual(result["receivedCount"], 22)
        self.assertEqual(len(bridge.takes), 3)
        self.assertEqual(bridge.data["mail"]["rows"], [])
        self.assertTrue(all(update["request"] == "job-all" for update in updates))

    def test_failed_unknown_mismatched_and_missing_receipts_are_never_retried(self):
        for outcome in ("failed", "unknown", "wrong_quantity", "wrong_item", "timeout", "other_receipt", "reject", "stale_sequence"):
            bridge = FakeBridge([attachment(1, 5), attachment(2, 5)], outcomes=[outcome])
            with self.subTest(outcome=outcome), self.assertRaises(mailbox.MailboxError) as caught:
                self.client(bridge).execute("MAILTAKE", [rule(quantity=10)], "job-failed")
            self.assertEqual(len(bridge.takes), 1)
            self.assertEqual([parts[2] for parts in bridge.commands], ["MAILSCAN", "MAILTAKE"])
            self.assertEqual(caught.exception.result["receivedCount"], 0)
            self.assertEqual(caught.exception.result["status"], "error")

    @unittest.skipUnless(TEST_ROOT, "Task-owned mailbox test directory required")
    def test_stale_money_receipt_stays_pending_until_fresh_scan_and_replays_once(self):
        from tests.test_mailbox_annotation_regressions import RollingMoneyBridge

        bridge = RollingMoneyBridge(1)
        store = MailProfitStore(Path(TEST_ROOT) / ("mailbox-stale-" + uuid.uuid4().hex) / "profit.sqlite3")
        client = self.client(bridge)
        client.profit_store = store
        read = bridge.read_snapshot

        def freeze_after_submit():
            return read() if bridge.remaining else json.dumps(bridge.data)

        with patch.object(bridge, "read_snapshot", freeze_after_submit), self.assertRaises(mailbox.MailboxError) as caught:
            client.execute("MAILMONEY", [], "job-money")
        self.assertEqual(caught.exception.result["receivedCopper"], 0)
        pending = store.summary()
        self.assertEqual((pending["incomeCopper"], pending["unresolvedCount"]), (0, 1))
        self.assertIsNone(pending["profitCopper"])

        recovery = self.client(bridge)
        recovery.profit_store = store
        for request in ("recover", "replay"):
            recovery.execute("MAILSCAN", [], request)
            summary = store.summary()
            self.assertEqual((summary["incomeCopper"], summary["unresolvedCount"]), (1, 0))
        self.assertEqual([command[2] for command in bridge.commands], ["MAILSCAN", "MAILMONEY", "MAILSCAN", "MAILSCAN"])

    def test_failure_after_one_confirmation_preserves_only_confirmed_count(self):
        bridge = FakeBridge([attachment(1, 8), attachment(2, 6)], outcomes=["confirmed", "failed"])
        with self.assertRaises(mailbox.MailboxError) as caught:
            self.client(bridge).execute("MAILTAKE", [rule(quantity=14)], "job-partial")
        self.assertEqual(len(bridge.takes), 2)
        self.assertEqual(caught.exception.result["receivedCount"], 6)
        item = next(item for item in caught.exception.result["items"] if item["itemId"] == 2770)
        self.assertEqual(item["received"], 6)

    def test_changed_session_stops_without_rebinding_or_another_take(self):
        bridge = FakeBridge([attachment(1, 5), attachment(2, 5)], outcomes=["session_change"])
        with self.assertRaises(mailbox.MailboxError) as caught:
            self.client(bridge).execute("MAILTAKE", [rule(quantity=10)], "job-reload")
        self.assertEqual(len(bridge.takes), 1)
        self.assertIn("重载", str(caught.exception))
        self.assertEqual(caught.exception.result["receivedCount"], 0)

    def test_cancel_after_submission_observes_confirmation_and_sends_no_next_take(self):
        bridge = FakeBridge([attachment(1, 5), attachment(2, 5)])
        bridge.on_take = lambda value: setattr(value, "cancelled", True)
        result = self.client(bridge).execute("MAILTAKE", [rule(quantity=10)], "job-cancel")
        self.assertEqual(len(bridge.takes), 1)
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(result["receivedCount"], 5)
        self.assertEqual(len(bridge.data["mail"]["rows"]), 1)

    def test_mailbox_closing_with_a_confirmation_stops_subsequent_takes(self):
        bridge = FakeBridge([attachment(1, 5), attachment(2, 5)], outcomes=["confirm_and_close"])
        with self.assertRaises(mailbox.MailboxError) as caught:
            self.client(bridge).execute("MAILTAKE", [rule(quantity=10)], "job-closed")
        self.assertEqual(len(bridge.takes), 1)
        self.assertEqual(caught.exception.result["receivedCount"], 5)

    def test_mailbox_must_be_open_before_scan_and_scan_timeout_is_not_retried(self):
        bridge = FakeBridge([attachment(1, 5)])
        bridge.data["mail"]["open"] = False
        with self.assertRaises(mailbox.MailboxError):
            self.client(bridge).execute("MAILSCAN", [], "job-closed-scan")
        self.assertEqual(bridge.commands, [])
        bridge = FakeBridge([attachment(1, 5)], scan_outcome="loading")
        with self.assertRaises(mailbox.MailboxError):
            self.client(bridge).execute("MAILSCAN", [], "job-timeout-scan")
        self.assertEqual([parts[2] for parts in bridge.commands], ["MAILSCAN"])

    def test_scan_error_and_unconfirmed_take_on_mailbox_close_send_no_followup(self):
        bridge = FakeBridge([attachment(1, 5)], scan_outcome="error")
        with self.assertRaises(mailbox.MailboxError):
            self.client(bridge).execute("MAILSCAN", [], "job-scan-error")
        self.assertEqual([parts[2] for parts in bridge.commands], ["MAILSCAN"])
        bridge = FakeBridge([attachment(1, 5), attachment(2, 5)], outcomes=["close"])
        with self.assertRaises(mailbox.MailboxError) as caught:
            self.client(bridge).execute("MAILTAKE", [rule(quantity=10)], "job-close-before-confirm")
        self.assertEqual(len(bridge.takes), 1)
        self.assertEqual(caught.exception.result["receivedCount"], 0)

    def test_unloaded_mail_is_not_reported_as_a_complete_scan(self):
        bridge = FakeBridge([attachment(1, 20)])
        bridge.data["mail"].update(total=4, complete=False)
        with self.assertRaises(mailbox.MailboxError) as caught:
            self.client(bridge).execute("MAILTAKE", [rule(quantity=5)], "job-partial-load")
        result = caught.exception.result
        self.assertEqual(bridge.takes, [])
        self.assertFalse(result["complete"])
        self.assertEqual(result["receivedCount"], 0)
        self.assertIn("未加载", result["message"])
        self.assertEqual(result["status"], "error")
        self.assertEqual(len(bridge.commands), 1 + mailbox.MAX_STALLED_REFRESHES)

    def test_met_item_targets_finish_without_waiting_for_unloaded_mail(self):
        bridge = FakeBridge([attachment(1, 20), attachment(2, 3, 999)])
        bridge.data["mail"].update(total=4, complete=False, refreshWait=60)
        bridge.data.update(runId="original", runActive=True, runPaused=True, running=False,
                           transaction=False, pendingTx={})
        bridge.stop_snapshot = bridge.read_snapshot
        client = mailbox.MailboxClient(bridge, clock=lambda: bridge.now, paused_run="original")
        with patch.object(mailbox, "TAKES_PER_SCAN", 2):
            result = client.execute("MAILTAKE", [rule(quantity=20), rule(999, 3)], "job-met")
        self.assertEqual((result["status"], result["receivedCount"]), ("done", 23))
        self.assertFalse(result["complete"])
        self.assertIn("未加载", result["message"])
        self.assertEqual([parts[2] for parts in bridge.commands], ["MAILSCAN", "MAILTAKE", "MAILTAKE"])
        self.assertLess(bridge.now, 1)

    def test_unmet_item_target_still_waits_for_unloaded_mail(self):
        bridge = FakeBridge([attachment(1, 20)])
        bridge.data["mail"].update(total=4, complete=False)
        with self.assertRaises(mailbox.MailboxError) as caught:
            self.client(bridge).execute("MAILTAKE", [rule(quantity=21)], "job-unmet")
        self.assertEqual(caught.exception.result["receivedCount"], 20)
        self.assertEqual([parts[2] for parts in bridge.commands],
                         ["MAILSCAN", "MAILTAKE"] + ["MAILSCAN"] * mailbox.MAX_STALLED_REFRESHES)


@unittest.skipUnless(TEST_ROOT, "Task-owned mailbox test directory required")
class MailboxRulesIOTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(TEST_ROOT) / ("mailbox-backend-" + uuid.uuid4().hex)
        self.directory.mkdir()
        (self.directory / "OWNER.txt").write_text("mailbox service isolated rule fixtures", encoding="utf-8")
        self.path = self.directory / "mailbox.json"

    def test_missing_file_is_empty_without_creating_settings(self):
        self.assertEqual(mailbox.load_rules(self.path), [])
        self.assertFalse(self.path.exists())

    def test_roundtrip_preserves_quantities_and_disabled_selection(self):
        rules = [rule(quantity=21), rule(999, 50, False)]
        mailbox.save_rules(self.path, rules)
        self.assertEqual(mailbox.load_rules(self.path), rules)
        rules[0]["quantity"] = 1
        self.assertEqual(mailbox.load_rules(self.path)[0]["quantity"], 21)
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()), ["OWNER.txt", "mailbox.json"])

    def test_bad_or_future_file_is_preserved_by_both_load_and_save(self):
        for raw in (b"{broken-json", b'{"version":2,"rules":[]}', b'{"version":true,"rules":[]}',
                    b'{"version":1,"rules":[],"future":true}', b"x" * (64 * 1024 + 1)):
            self.path.write_bytes(raw)
            with self.subTest(size=len(raw)):
                with self.assertRaises(mailbox.MailboxError):
                    mailbox.load_rules(self.path)
                with self.assertRaises(mailbox.MailboxError):
                    mailbox.save_rules(self.path, [rule()])
                self.assertEqual(self.path.read_bytes(), raw)

    def test_bad_rules_never_replace_previously_saved_configuration(self):
        mailbox.save_rules(self.path, [rule()])
        before = self.path.read_bytes()
        values = ([rule(), rule()], [rule(quantity=0)], [rule(quantity=True)], [rule(enabled=1)],
                  [rule(item_id=0)], [{**rule(), "unexpected": 1}])
        for rules in values:
            with self.subTest(rules=len(rules)), self.assertRaises(mailbox.MailboxError):
                mailbox.save_rules(self.path, rules)
            self.assertEqual(self.path.read_bytes(), before)

    def test_failed_atomic_replace_preserves_original_and_discards_own_staging_file(self):
        mailbox.save_rules(self.path, [rule()])
        before = self.path.read_bytes()
        with patch("wow_auction.storage.atomic_file.os.replace", side_effect=OSError("fixture replace failure")):
            with self.assertRaises(mailbox.MailboxError):
                mailbox.save_rules(self.path, [rule(quantity=21)])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()), ["OWNER.txt", "mailbox.json"])


if __name__ == "__main__":
    unittest.main()
