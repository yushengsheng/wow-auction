"""Cold ARM handshake boundaries. Memory-only peer; no game or real input."""
import json
import unittest

from wow_auction.desktop import ProtocolClient, ValidationError
from tests.test_desktop import MemoryLedger
from tests.test_trade_recovery import ready
from wow_auction.bridge.winbridge import BridgeError, InputBusy, InputStopped, SnapshotUnavailable


class ColdPeer:
    def __init__(self, kind="sell", after_challenge=None, failure=None):
        self.value = ready(kind=kind)
        self.value["telemetry"]["challenge"] = ""
        self.commands, self.actions = [], 0
        self.after_challenge, self.failure = after_challenge, failure

    def read_snapshot(self):
        self.value["seq"] += 1
        self.value["telemetry"]["frameSeq"] = self.value["seq"]
        self.value["telemetry"]["publishedAt"] = self.value["seq"]
        return json.dumps(self.value)

    def send_command(self, wire):
        self.commands.append(wire)
        fields = wire.split("|")
        if fields[2] == "CHALLENGE":
            if self.failure:
                raise self.failure
            self.value["telemetry"]["challenge"] = fields[3]
            if self.after_challenge:
                self.after_challenge(self.value)
        elif fields[2] == "ARM":
            assert fields[4] == self.value["session"]
            assert fields[5] == self.value["telemetry"]["challenge"]
            self.value["ack"] = fields[1]
        else:
            raise AssertionError("Unexpected command")

    def action(self):
        self.actions += 1
        self.value["lastResult"] = {"actionId": self.value["actionId"], "status": "not_sent"}
        self.value.update(phase="idle", pending="", actionId="", intent={})


class ArmHandshakeTests(unittest.TestCase):
    def test_cold_buy_confirm_sell_and_cancel_negotiate_before_arm(self):
        for kind in ("buy", "confirm", "sell", "cancel"):
            with self.subTest(kind=kind):
                peer, ledger = ColdPeer(kind), MemoryLedger()
                ProtocolClient(peer, ledger=ledger).step()
                self.assertEqual([c.split("|")[2] for c in peer.commands], ["CHALLENGE", "ARM"])
                self.assertEqual(peer.actions, 1)
                self.assertIsNone(ledger.state["pending"])
                self.assertEqual(len(peer.value["telemetry"]["challenge"]), 32)

    def test_passive_snapshot_does_not_negotiate_or_send_input(self):
        peer = ColdPeer()
        value = ProtocolClient(peer).snapshot()
        self.assertEqual(value["telemetry"]["challenge"], "")
        self.assertEqual((peer.commands, peer.actions), ([], 0))

    def test_established_challenge_does_not_repeat_handshake(self):
        peer = ColdPeer()
        peer.value["telemetry"]["challenge"] = "a" * 32
        ProtocolClient(peer, ledger=MemoryLedger()).step()
        self.assertEqual([c.split("|")[2] for c in peer.commands], ["ARM"])

    def test_failed_exchange_keeps_arm_unsent_and_discards_only_own_preparation(self):
        for failure in (InputStopped("fixture F12"), InputBusy("fixture manual input"),
                        SnapshotUnavailable("fixture lost anchor"), BridgeError("fixture ambiguous handshake")):
            with self.subTest(failure=type(failure).__name__):
                peer, ledger = ColdPeer(failure=failure), MemoryLedger()
                client = ProtocolClient(peer, ledger=ledger)
                with self.assertRaises(type(failure)):
                    client.step()
                self.assertEqual(peer.actions, 0)
                self.assertIsNone(ledger.state["pending"])
                self.assertFalse(client.last_command["submitted"])
                self.assertEqual(len(peer.commands), 1)

    def test_changed_session_challenge_action_or_capability_never_arms(self):
        changes = (
            lambda v: v.update(session="reloaded-session"),
            lambda v: v["telemetry"].update(challenge="b" * 32),
            lambda v: v.update(actionId="changed"),
            lambda v: v.update(runId="changed-run"),
            lambda v: v.update(seq=0),
            lambda v: v["intent"].update(qty=2),
            lambda v: v["telemetry"].update(tradeSafetyVersion=0),
        )
        for index, change in enumerate(changes):
            with self.subTest(change=index):
                peer, ledger = ColdPeer(after_challenge=change), MemoryLedger()
                with self.assertRaises((ValidationError, BridgeError)):
                    ProtocolClient(peer, ledger=ledger).step()
                self.assertEqual(peer.actions, 0)
                self.assertIsNone(ledger.state["pending"])
                self.assertEqual([c.split("|")[2] for c in peer.commands], ["CHALLENGE"])

    def test_legacy_occupancy_flags_do_not_replace_verified_action_identity(self):
        for flag in ("manualBusy", "uiBusy"):
            with self.subTest(flag=flag):
                peer = ColdPeer(after_challenge=lambda value: value["telemetry"].update({flag: True}))
                ledger = MemoryLedger()
                result = ProtocolClient(peer, ledger=ledger).step()
                self.assertEqual([wire.split("|")[2] for wire in peer.commands], ["CHALLENGE", "ARM"])
                self.assertEqual(peer.actions, 1)
                self.assertEqual(result["lastResult"]["status"], "not_sent")
                self.assertIsNone(ledger.state["pending"])

    def test_house_closing_during_exchange_returns_unsent_wait(self):
        def closed(value):
            value.update(ah=False, pending="", actionId="", phase="wait", intent={})
        peer, ledger = ColdPeer(after_challenge=closed), MemoryLedger()
        value = ProtocolClient(peer, ledger=ledger).step()
        self.assertFalse(value["ah"])
        self.assertEqual(peer.actions, 0)
        self.assertIsNone(ledger.state["pending"])

    def test_new_conflicting_transaction_remains_unresolved(self):
        peer = ColdPeer(after_challenge=lambda value: value.update(transaction=True))
        ledger = MemoryLedger()
        with self.assertRaises(ValidationError):
            ProtocolClient(peer, ledger=ledger).step()
        self.assertEqual(peer.actions, 0)
        self.assertIsNotNone(ledger.state["pending"])


if __name__ == "__main__":
    unittest.main()
