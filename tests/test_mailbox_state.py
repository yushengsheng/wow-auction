"""Private mailbox retention uses owned files and an injected clock."""
from copy import deepcopy
import json
import math
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from wow_auction.storage import mailbox_state as storage
from wow_auction.storage.mailbox_state import (
    MailboxStateError, MailboxStateStore, MAX_FILE_BYTES, RETENTION_SECONDS, validate_state,
)


_ROOT = os.environ.get("WAA_MAILBOX_STATE_TEST_ROOT") or os.environ.get("WAA_UI_TEST_ROOT")


def captured(at=1_000_000):
    item = {"itemId": 2770, "name": "铜矿石", "quantity": 30, "available": 20, "cod": 10}
    return {"version": 1, "capturedAt": at,
            "statistics": {"loaded": 2, "total": 2, "complete": True, "items": [item]},
            "taken": [{"itemId": 2770, "name": "铜矿石", "quantity": 20}],
            "progress": [{**item, "requested": 21, "planned": 20, "received": 20}]}


@unittest.skipUnless(_ROOT, "set WAA_MAILBOX_STATE_TEST_ROOT or WAA_UI_TEST_ROOT for isolated files")
class MailboxStateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(_ROOT) / ("mailbox-state-" + uuid.uuid4().hex)
        cls.root.mkdir(parents=True)
        (cls.root / "OWNER.txt").write_text("test_mailbox_state.py owned fixtures\n", encoding="utf-8")
        cls.environment = {key: os.environ.get(key) for key in ("TEMP", "TMP")}
        for key in cls.environment:
            os.environ[key] = str(cls.root)

    @classmethod
    def tearDownClass(cls):
        for key, value in cls.environment.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def setUp(self):
        self.directory = self.root / self._testMethodName
        self.directory.mkdir()
        self.path = self.directory / "mailbox-state.json"
        self.now = 1_000_000.0
        self.store = MailboxStateStore(self.path, clock=lambda: self.now)

    def write(self, state):
        self.path.write_text(json.dumps(state, ensure_ascii=False, allow_nan=True), encoding="utf-8")

    def test_missing_file_is_inert_and_save_overwrites_one_private_file(self):
        self.assertIsNone(self.store.load())
        self.assertFalse(self.store.expire())
        self.assertEqual(list(self.directory.iterdir()), [])
        state = captured(self.now)
        self.assertTrue(self.store.save(state))
        state["taken"][0]["quantity"] = 10
        self.assertTrue(self.store.save(state))
        self.assertEqual(self.store.load(), state)
        self.assertEqual([path.name for path in self.directory.iterdir()], ["mailbox-state.json"])

    def test_load_expires_exactly_at_72_hours_and_does_not_touch_neighbors(self):
        self.assertEqual(RETENTION_SECONDS, 72 * 3600)
        state = captured(self.now)
        self.store.save(state)
        neighbor = self.directory / "other-state.json"
        neighbor.write_bytes(b"unrelated fixture")
        self.now += RETENTION_SECONDS - .01
        self.assertEqual(self.store.load(), state)
        self.now += .01
        self.assertIsNone(self.store.load())
        self.assertFalse(self.path.exists())
        self.assertEqual(neighbor.read_bytes(), b"unrelated fixture")

    def test_repeated_save_reuses_only_identical_validated_bytes(self):
        state = captured(self.now)
        self.store.save(state)
        with patch.object(storage.json, "loads", wraps=json.loads) as parse, \
                patch.object(storage.os, "replace", side_effect=AssertionError("no replacement")):
            self.assertTrue(self.store.save(state))
            parse.assert_not_called()
            damaged = self.path.read_bytes()[:-1] + b"!"
            self.path.write_bytes(damaged)
            with self.assertRaises(MailboxStateError):
                self.store.save(state)
            self.assertEqual(self.path.read_bytes(), damaged)

    def test_resaving_progress_never_renews_capture_ttl(self):
        state = captured(self.now)
        self.store.save(state)
        self.now += RETENTION_SECONDS - 1
        state["progress"][0]["received"] = 21
        self.assertTrue(self.store.save(state))
        self.assertEqual(self.store.load()["capturedAt"], 1_000_000)
        self.now += 1
        self.assertIsNone(self.store.load())
        self.assertFalse(self.path.exists())

    def test_expired_save_skips_write_and_only_removes_an_expired_valid_file(self):
        expired = captured(self.now - RETENTION_SECONDS)
        with patch.object(storage.os, "replace", side_effect=AssertionError("no expired write")):
            self.assertFalse(self.store.save(expired))
        self.assertFalse(self.path.exists())
        fresh = captured(self.now)
        self.store.save(fresh)
        original = self.path.read_bytes()
        self.assertFalse(self.store.save(expired))
        self.assertEqual(self.path.read_bytes(), original)
        self.now += RETENTION_SECONDS
        self.assertFalse(self.store.save(expired))
        self.assertFalse(self.path.exists())

    def test_expire_only_deletes_after_validated_deadline(self):
        self.store.save(captured(self.now))
        self.assertFalse(self.store.expire())
        self.now += RETENTION_SECONDS
        self.assertTrue(self.store.expire())
        self.assertFalse(self.store.expire())

    def test_validate_is_pure_and_returns_independent_nested_lists(self):
        state = captured(123.25)
        before = deepcopy(state)
        with patch.object(storage.os, "open", side_effect=AssertionError("no file IO")):
            copied = validate_state(state, now=1_000_000)
        self.assertEqual(state, before)
        self.assertEqual(copied, state)
        self.assertIsNot(copied, state)
        copied["statistics"]["items"][0]["quantity"] = 1
        copied["taken"].clear()
        copied["progress"][0]["received"] = 0
        self.assertEqual(state, before)
        loaded = self.store
        loaded.save(captured(self.now))
        returned = loaded.load()
        returned["statistics"]["items"].clear()
        self.assertEqual(len(loaded.load()["statistics"]["items"]), 1)

    def test_future_tolerance_and_nonfinite_or_boolean_times(self):
        self.assertEqual(validate_state(captured(self.now + 300), now=self.now)["capturedAt"], self.now + 300)
        for value in (self.now + 300.001, math.nan, math.inf, -math.inf, True, "1000000", -1, 10**1000):
            with self.subTest(value=repr(value)[:40]), self.assertRaises(MailboxStateError):
                validate_state(captured(value), now=self.now)
        for now in (math.nan, math.inf, True, -1):
            with self.subTest(now=now), self.assertRaises(MailboxStateError):
                validate_state(captured(), now=now)

    def test_exact_whitelists_reject_sensitive_fields_at_every_level(self):
        for target in ("top", "statistics", "items", "taken", "progress"):
            for key in ("request", "session", "account", "sender", "subject"):
                value = captured(self.now)
                destination = value if target == "top" else value["statistics"] if target == "statistics" else (
                    value["statistics"]["items"][0] if target == "items" else value[target][0])
                destination[key] = "private-fixture-value"
                with self.subTest(target=target, key=key), self.assertRaises(MailboxStateError) as error:
                    self.store.save(value)
                self.assertNotIn("private-fixture-value", str(error.exception))
        self.assertFalse(self.path.exists())

    def test_quantity_item_id_name_and_counter_boundaries(self):
        value = captured(self.now)
        value["statistics"].update(loaded=2000, total=100_000, complete=False)
        for target in (value["statistics"]["items"][0], value["taken"][0], value["progress"][0]):
            target["itemId"], target["name"], target["quantity"] = 1_000_000_000, "矿" * 240, 2_000_000_000_000
        for row in (value["statistics"]["items"][0], value["progress"][0]):
            row["available"], row["cod"] = 0, 2_000_000_000_000
        value["progress"][0]["quantity"] = 0
        value["progress"][0]["available"], value["progress"][0]["cod"] = 0, 0
        self.assertTrue(self.store.save(value))
        self.assertEqual(self.store.load(), value)
        for kind in ("items", "taken", "progress"):
            for key, invalid in (("itemId", 0), ("itemId", 1_000_000_001), ("itemId", True),
                                 ("quantity", -1), ("quantity", 2_000_000_000_001),
                                 ("quantity", True), ("quantity", 1.0), ("name", "x" * 241),
                                 ("name", "a\n"), ("name", "a\x7f"), ("name", "a\x85"),
                                 ("name", "a\u202e"), ("name", "\ud800")):
                invalid_state = captured(self.now)
                row = invalid_state["statistics"]["items"][0] if kind == "items" else invalid_state[kind][0]
                row[key] = invalid
                with self.subTest(kind=kind, key=key, invalid=repr(invalid)), self.assertRaises(MailboxStateError):
                    validate_state(invalid_state, now=self.now)
        for kind in ("items", "taken"):
            invalid_state = captured(self.now)
            row = invalid_state["statistics"]["items"][0] if kind == "items" else invalid_state[kind][0]
            row["quantity"] = 0
            with self.assertRaises(MailboxStateError):
                validate_state(invalid_state, now=self.now)

    def test_boolean_complete_loaded_total_and_duplicate_ids_are_strict(self):
        for updates in ({"loaded": True}, {"loaded": 2001}, {"loaded": -1}, {"total": 1},
                        {"total": 100_001}, {"total": 3}, {"complete": 1}, {"complete": "true"}):
            value = captured(self.now)
            value["statistics"].update(updates)
            with self.subTest(updates=updates), self.assertRaises(MailboxStateError):
                validate_state(value, now=self.now)

    def test_available_and_cod_must_fit_quantity_but_blocked_items_may_remain(self):
        for kind in ("items", "progress"):
            value = captured(self.now)
            row = value["statistics"]["items"][0] if kind == "items" else value[kind][0]
            row["available"], row["cod"] = 19, 10
            self.assertEqual(validate_state(value, now=self.now), value)
            row["cod"] = 12
            with self.assertRaises(MailboxStateError):
                validate_state(value, now=self.now)
            self.write(value)
            original = self.path.read_bytes()
            for operation in (self.store.load, self.store.expire, lambda: self.store.save(captured(self.now))):
                with self.assertRaises(MailboxStateError):
                    operation()
                self.assertEqual(self.path.read_bytes(), original)
        for kind in ("items", "taken", "progress"):
            value = captured(self.now)
            rows = value["statistics"]["items"] if kind == "items" else value[kind]
            rows.append(deepcopy(rows[0]))
            with self.subTest(kind=kind), self.assertRaises(MailboxStateError):
                validate_state(value, now=self.now)

    def test_empty_lists_and_more_than_two_thousand_rule_progress_rows(self):
        value = captured(self.now)
        value["statistics"].update(loaded=0, total=0, complete=True, items=[])
        value["taken"], value["progress"] = [], []
        self.assertTrue(self.store.save(value))
        self.assertEqual(self.store.load(), value)
        for kind in ("items", "taken", "progress"):
            value = captured(self.now)
            row = deepcopy(value["statistics"]["items"][0] if kind == "items" else value[kind][0])
            rows = [{**row, "itemId": index + 1} for index in range(2000)]
            if kind == "items":
                value["statistics"]["items"] = rows
            else:
                value[kind] = rows
            self.assertEqual(len(validate_state(value, now=self.now)["statistics"]["items"] if kind == "items"
                                 else validate_state(value, now=self.now)[kind]), 2000)
            rows.append({**row, "itemId": 2001})
            self.assertEqual(len(validate_state(value, now=self.now)["statistics"]["items"] if kind == "items"
                                 else validate_state(value, now=self.now)[kind]), 2001)

    def test_corrupt_unknown_future_or_duplicate_json_is_preserved_for_all_operations(self):
        invalid_version = captured(self.now - RETENTION_SECONDS)
        invalid_version["version"] = 2
        invalid_extra = captured(self.now - RETENTION_SECONDS)
        invalid_extra["sender"] = "synthetic-private-value"
        cases = [b"not-json", b"\xff", b"[]", b'{"version":1,"version":1}',
                 json.dumps(invalid_version).encode(), json.dumps(invalid_extra).encode(),
                 json.dumps(captured(self.now + 301)).encode(),
                 json.dumps(captured(math.nan)).encode()]
        for payload in cases:
            self.path.write_bytes(payload)
            for operation in (self.store.load, self.store.expire, lambda: self.store.save(captured(self.now))):
                with self.subTest(payload=payload[:30], operation=operation), self.assertRaises(MailboxStateError):
                    operation()
                self.assertEqual(self.path.read_bytes(), payload)

    def test_atomic_replace_failure_preserves_old_file_and_cleans_only_owned_temp(self):
        self.store.save(captured(self.now))
        original = self.path.read_bytes()
        unrelated = self.directory / "unrelated.tmp"
        unrelated.write_bytes(b"keep")
        newer = captured(self.now + 1)
        with patch.object(storage.os, "replace", side_effect=OSError("replace fixture failure")):
            with self.assertRaises(OSError):
                self.store.save(newer)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(unrelated.read_bytes(), b"keep")
        self.assertEqual(list(self.directory.glob(".mailbox-state.json.*.tmp")), [])

    def test_flush_failure_keeps_even_an_expired_old_file(self):
        old = captured(self.now)
        self.store.save(old)
        original = self.path.read_bytes()
        self.now += RETENTION_SECONDS
        with patch.object(storage.os, "fsync", side_effect=OSError("fsync fixture failure")):
            with self.assertRaises(OSError):
                self.store.save(captured(self.now))
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.directory.glob(".mailbox-state.json.*.tmp")), [])

    def test_changed_destination_is_not_overwritten_after_temp_creation(self):
        self.store.save(captured(self.now))
        real = storage.tempfile.mkstemp

        def changed(*args, **kwargs):
            result = real(*args, **kwargs)
            self.path.write_bytes(b"changed-unknown-file")
            return result

        with patch.object(storage.tempfile, "mkstemp", side_effect=changed):
            with self.assertRaises(MailboxStateError):
                self.store.save(captured(self.now + 1))
        self.assertEqual(self.path.read_bytes(), b"changed-unknown-file")
        self.assertEqual(list(self.directory.glob(".mailbox-state.json.*.tmp")), [])

    def test_hard_link_is_refused_without_read_write_or_expiry_of_its_target(self):
        target = self.directory / "other.json"
        target.write_text(json.dumps(captured(self.now - RETENTION_SECONDS)), encoding="utf-8")
        os.link(target, self.path)
        original = target.read_bytes()
        for operation in (self.store.load, self.store.expire, lambda: self.store.save(captured(self.now))):
            with self.assertRaises(MailboxStateError):
                operation()
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(self.path.read_bytes(), original)

    def test_reparse_file_and_parent_metadata_are_refused(self):
        self.store.save(captured(self.now))
        original = self.path.read_bytes()
        real = Path.lstat
        for selected in (self.path, self.directory):
            def reparse(path, *, selected=selected):
                info = real(path)
                if path == selected:
                    return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
                return info

            with patch.object(Path, "lstat", reparse):
                for operation in (self.store.load, self.store.expire, lambda: self.store.save(captured(self.now))):
                    with self.assertRaises(MailboxStateError):
                        operation()
            self.assertEqual(self.path.read_bytes(), original)

    def test_file_size_limits_are_checked_before_read_and_before_overwrite(self):
        oversized = b" " * (MAX_FILE_BYTES + 1)
        self.path.write_bytes(oversized)
        with patch.object(storage.os, "open", side_effect=AssertionError("oversized file must not open")):
            for operation in (self.store.load, self.store.expire, lambda: self.store.save(captured(self.now))):
                with self.assertRaises(MailboxStateError):
                    operation()
        self.assertEqual(self.path.stat().st_size, MAX_FILE_BYTES + 1)
        value = captured(self.now)
        for kind in ("items", "taken", "progress"):
            row = deepcopy(value["statistics"]["items"][0] if kind == "items" else value[kind][0])
            rows = [{**row, "itemId": index + 1, "name": "\U0001f600" * 240} for index in range(2000)]
            if kind == "items":
                value["statistics"]["items"] = rows
            else:
                value[kind] = rows
        with self.assertRaises(MailboxStateError):
            validate_state(value, now=self.now)
        with self.assertRaises(MailboxStateError):
            self.store.save(value)
        self.assertEqual(self.path.stat().st_size, MAX_FILE_BYTES + 1)


if __name__ == "__main__":
    unittest.main()
