"""Exercise the CLI and real command protocol against an in-memory auction house."""
import contextlib
import io
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from tests.test_desktop import FakeBridge, MemoryLedger, snapshot
from wow_auction import desktop


class CliScanTests(unittest.TestCase):
    def scan(self, *, explicit=True, initial=None, final=None, stale=None, disabled=None, bad_ack=False, count=5):
        config = desktop.Config(game_exe="fixture", rules=tuple(
            desktop.Rule(i, enabled=i != disabled, buyEnabled=False, sellEnabled=False) for i in range(1, count + 1)))

        def frames():
            scanning = False
            for seq in range(1, 20):
                commands = {wire.split("|")[2]: wire.split("|")[1] for wire in bridge.commands}
                last = bridge.commands[-1].split("|") if bridge.commands else ["", "", ""]
                applied = "CONFIG" in commands
                finished = scanning
                scanning = "SCAN" in commands
                items = []
                for i in range(1, count + 1 if applied else 5):
                    enabled = i != disabled
                    fresh = finished and enabled and i != stale
                    items.append(dict(snapshot()["items"][0], id=i, enabled=enabled,
                                      complete=enabled, at=100, scanSeq=8 if fresh else 7))
                data = snapshot(seq, items=items, runActive=False, configRevision=2 if applied else 1,
                                configAck="" if bad_ack else commands.get("CONFIG", ""),
                                ack=last[1],
                                phase="scanning" if scanning and not finished else "idle")
                data.update((final if finished else initial) or {})
                if len(items) > 32:
                    data.update(stateComplete=False, itemTotal=len(items), items=items[:32])
                    if last[2] in {"STATEBEGIN", "STATEPAGE"}:
                        offset = 0 if last[2] == "STATEBEGIN" else int(last[4])
                        data["statePage"] = dict(token=commands["STATEBEGIN"], offset=offset, total=len(items),
                                                 items=items[offset:offset+32], base={**data, "items": []})
                yield data

        bridge = FakeBridge(frames())
        bridge.wait_ready, bridge.close = Mock(), Mock()
        args = ["--command", "SCAN"]
        if explicit:
            args.extend(["--config", str(Path(__file__))])
        output = io.StringIO()
        with patch.object(desktop, "load_config", return_value=config), patch.object(desktop, "ControllerLock"), \
                patch.object(desktop, "resolve_game_exe", return_value="fixture"), \
                patch.object(desktop, "WindowsBridge", return_value=bridge), patch.object(desktop, "Journal"), \
                patch.object(desktop, "Ledger", return_value=MemoryLedger()), contextlib.redirect_stdout(output):
            status = desktop.main(args)
        self.assertEqual(bridge.actions, 0)
        bridge.close.assert_called_once()
        return status, json.loads(output.getvalue()), [wire.split("|")[2] for wire in bridge.commands]

    def test_explicit_config_is_confirmed_before_all_five_items_are_scanned(self):
        status, result, operations = self.scan()
        self.assertEqual((status, operations), (0, ["CONFIG", "SCAN"]))
        self.assertEqual([row["id"] for row in result["items"]], [1, 2, 3, 4, 5])

    def test_config_not_acknowledged_cannot_fall_back_to_existing_items(self):
        status, result, operations = self.scan(bad_ack=True)
        self.assertEqual((status, result["ok"], operations), (1, False, ["CONFIG"]))

    def test_no_config_keeps_game_rules_and_disabled_items_need_no_quote(self):
        status, result, operations = self.scan(explicit=False, disabled=2)
        self.assertEqual((status, operations, len(result["items"])), (0, ["SCAN"], 4))
        self.assertEqual(self.scan(disabled=5)[0], 0)

    def test_paged_scan_checks_the_hidden_item_and_exports_all_rows(self):
        status, result, operations = self.scan(count=33)
        self.assertEqual((status, len(result["items"]), operations.count("STATEPAGE")), (0, 33, 2))
        self.assertEqual(self.scan(count=33, stale=33)[0], 1)

    def test_active_scan_without_config_preserves_the_running_strategy(self):
        status, result, operations = self.scan(explicit=False, initial={"running": True},
                                               final={"running": True, "phase": "ready"})
        self.assertEqual((status, result["running"], operations), (0, True, ["SCAN"]))

    def test_interruption_or_a_retained_complete_quote_is_not_success(self):
        for explicit in (True, False):
            for case in ({"stale": 3}, {"final": {"ah": False}}, {"final": {"phase": "paused"}},
                         {"final": {"items": []}}):
                with self.subTest(explicit=explicit, case=case):
                    status, result, _ = self.scan(explicit=explicit, **case)
                    self.assertEqual((status, result["ok"]), (1, False))

    def test_explicit_scan_does_not_reconfigure_an_active_or_paused_run(self):
        for state in ({"running": True}, {"runPaused": True}, {"runActive": True}):
            with self.subTest(state=state):
                status, result, operations = self.scan(initial=state)
                self.assertEqual((status, result["ok"], operations), (1, False, []))
