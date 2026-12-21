"""Pure validation/client tests. No WindowsBridge instance, UI or real input."""
import contextlib
import ctypes
import copy
import io
from dataclasses import asdict
import json
from pathlib import Path
import queue
import struct
import threading
import zlib
import unittest
from unittest.mock import Mock, patch
from tests.protocol_packets import BulkPeer

from wow_auction.desktop import check_trade_capabilities, App, Config, Driver, Freshness, Ledger, ProtocolClient, Rule, ValidationError, copper_text, main, make_command, parse_snapshot, run_limited
from wow_auction.bridge.winbridge import BridgeError, BridgeTimeout, F12Listener, FocusError, InputStopped, KBDLLHOOKSTRUCT, VK_F12, WindowsBridge
from wow_auction.bridge.memory_bridge import MemoryBridgeError, MemoryReader, decode_envelope


def snapshot(seq=1, **overrides):
    value = {"protocol": "WAA1", "version": "0.1.0", "session": "test-session", "seq": seq,
             "ack": "", "ah": True, "running": False, "phase": "idle", "pending": "",
             "error": "", "scan": 0, "nextScan": 0, "spent": 0, "buyCount": 0,
             "actionId": "", "intent": {}, "transaction": False, "lastResult": {},
             "items": [{"id": 3372, "name": "铅瓶", "price": 100, "available": 5,
                        "owned": 0, "bag": 5, "bought": 0, "sold": 0, "at": 0}],
             "events": [], "configAck": "fixture-config", "configRevision": 1,
             "runId": "fixture-run", "runActive": True, "runPaused": False, "runStartRequest": "start",
             "telemetry": {"ruleTransportVersion": 1, "itemPageVersion": 1, "executionCycleVersion": 2, "rulesVersion": 4, "hotConfigVersion": 1, "recoveryVersion": 1, "randomIntervalVersion": 1, "fairSchedulingVersion": 1, "tradeSafetyVersion": 1, "auctionDurationVersion": 1, "stopVersion": 1, "pauseResumeVersion": 1, "universalPauseVersion": 1, "stopKeyVersion": 1, "autonomousRecoveryVersion": 1,
                           "serialTradeVersion": 1, "deltaConfirmVersion": 1, "exceptionOrderVersion": 1, "stopDrainVersion": 1,
                           "challenge": "a" * 32, "frameSeq": seq, "publishedAt": 0}}
    value.update(overrides)
    if value["pending"]:
        if "actionId" not in overrides:
            value["actionId"] = "1"
        if "intent" not in overrides:
            value["intent"] = {"itemId": 3371, "qty": 1, "total": 19, "price": 19}
    return value


class MemoryLedger(Ledger):
    def __init__(self):
        self.state = self.empty()
        self.saves = []

    def _save(self, state):
        self.saves.append(json.loads(json.dumps(state)))
        self.state = state


def arm_ack(bridge):
    return snapshot(3, running=True, phase="ready", pending="buy", ack=bridge.commands[-1].split("|")[1])


class FakeBridge:
    """Controls only transport observations; client behavior under test is real."""

    def __init__(self, replies):
        self.replies = iter(replies)
        self.commands = []
        self.actions = 0
        self.packets, self.bulk_peer, self.sequence_offset, self.last_frame = [], BulkPeer(), 0, None

    def read_snapshot(self):
        value = next(self.replies)
        if callable(value):
            value = value(self)
        if isinstance(value, str):
            return value
        value = copy.deepcopy(value)
        value["seq"] += self.sequence_offset
        if "frameSeq" in value.get("telemetry", {}):
            value["telemetry"]["frameSeq"] += self.sequence_offset
        self.last_frame = value
        return json.dumps(value)

    def send_command(self, value):
        self.packets.append(value)
        logical = self.bulk_peer.accept(value)
        if logical is not None:
            self.commands.append(logical)
            return None
        if self.last_frame is None:
            raise AssertionError("Bulk packets require the peer's baseline observation")
        self.sequence_offset += 1
        self.last_frame = copy.deepcopy(self.last_frame)
        self.last_frame["seq"] += 1
        self.last_frame["telemetry"]["frameSeq"] = self.last_frame["seq"]
        self.last_frame["ack"] = value.split("|")[1]
        return json.dumps(self.last_frame)

    def action(self):
        self.actions += 1

    def delay(self, _):
        pass


class RuleTests(unittest.TestCase):
    def test_auction_timeout_is_local_and_survives_configuration_roundtrip(self):
        old = Config.parse({"auto_reentry": True})
        self.assertEqual(old.auction_timeout_minutes, 5)
        for minutes in (1, 3, 10, 1440):
            with self.subTest(minutes=minutes):
                selected = Config.parse({"auto_reentry": True, "auction_timeout_minutes": str(minutes)})
                self.assertEqual(selected.auction_timeout_minutes, minutes)
                self.assertEqual(Config.parse(selected.to_dict()), selected)
                self.assertNotIn("hang_minutes", selected.to_dict())
                self.assertEqual(make_command("CONFIG", "abc", selected), make_command("CONFIG", "abc", old))
        for key in ("auction_timeout_minutes", "hang_minutes"):
            for value in (None, True, 0, -1, 1441, 1.5, "1.5", "", "１"):
                with self.subTest(key=key, value=value), self.assertRaises(ValidationError):
                    Config.parse({key: value})

    def test_previous_hang_setting_migrates_to_one_auction_timeout(self):
        for previous, expected in ((3, 5), ("3", 5), (1, 1), (12, 12)):
            migrated = Config.parse({"hang_minutes": previous})
            self.assertEqual(migrated.auction_timeout_minutes, expected)
            self.assertNotIn("hang_minutes", migrated.to_dict())
        explicit = Config.parse({"hang_minutes": 12, "auction_timeout_minutes": 3})
        self.assertEqual(explicit.auction_timeout_minutes, 3)

    def test_item_interval_defaults_roundtrip_and_custom_wire(self):
        old = Config.parse({})
        self.assertEqual((old.item_interval_min, old.item_interval_max), (1, 3))
        selected = Config.parse({"item_interval_min": "4", "item_interval_max": "8"})
        self.assertEqual(Config.parse(selected.to_dict()), selected)
        self.assertTrue(make_command("CONFIG", "abc", selected).endswith("|210|4|8"))
        self.assertEqual(make_command("CONFIG", "abc", old).count("|"), 6)
        self.assertEqual(Config.parse({"item_interval_min": 86400, "item_interval_max": 86400}).item_interval_max, 86400)

    def test_item_interval_rejects_invalid_endpoints_and_reverse_range(self):
        for field in ("item_interval_min", "item_interval_max"):
            for value in (None, True, 0, -1, 86401, 1.5, "1.5", "", "１"):
                with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                    Config.parse({field: value})
        with self.assertRaises(ValidationError):
            Config.parse({"item_interval_min": 5, "item_interval_max": 4})

    def test_custom_interval_requires_addon_support_before_command_is_sent(self):
        from wow_auction.desktop import check_config_capabilities
        custom = Config(item_interval_min=4, item_interval_max=8)
        with self.assertRaisesRegex(ValidationError, "逐物品间隔"):
            check_config_capabilities(parse_snapshot(json.dumps(snapshot())), custom)
        raw = snapshot()
        raw["telemetry"]["itemIntervalVersion"] = 1
        parsed = parse_snapshot(json.dumps(raw))
        self.assertEqual(parsed["telemetry"]["itemIntervalVersion"], 1)
        check_config_capabilities(parsed, custom)
        check_config_capabilities(parse_snapshot(json.dumps(snapshot())), Config())
        bridge = FakeBridge([snapshot()])
        with self.assertRaisesRegex(ValidationError, "逐物品间隔"):
            ProtocolClient(bridge).command("CONFIG", custom)
        self.assertEqual(bridge.commands, [])

    def test_defaults_have_one_small_buy_and_bounded_sell(self):
        config = Config.parse(Config().to_dict())
        self.assertEqual(config.budget, 19)
        self.assertEqual(config.rules[0], Rule(3372, sellMin=46, sellFallback=100, sellBatch=5, maxListed=5))
        self.assertEqual(config.rules[1], Rule(3371, buyMax=19, buyCap=1))

    def test_duplicate_rule_rejected(self):
        with self.assertRaises(ValidationError):
            Config.parse({"rules": [asdict(Rule(3372)), asdict(Rule(3372))]})

    def test_negative_and_bool_prices_rejected(self):
        for value in (-1, True, 1.5, "1.5", "-1", "１", 100_000_001):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                Rule.parse({**asdict(Rule(3372)), "buyMax": value})

    def test_disabled_rules_and_limits(self):
        self.assertEqual(Rule.parse(asdict(Rule(3372))).sellBatch, 0)
        for overrides in ({"sellBatch": 1}, {"sellBatch": 1, "maxListed": 1, "sellMin": 2, "sellFallback": 1}, {"buyCap": 0}):
            with self.subTest(overrides=overrides), self.assertRaises(ValidationError):
                Rule.parse({**asdict(Rule(3372)), **overrides})

    def test_interval_budget_and_jump_boundaries(self):
        for overrides in ({"interval": 29}, {"interval": 86401}, {"budget": -1}, {"jump_interval": 1}, {"jump_interval": 86401}):
            with self.subTest(overrides=overrides), self.assertRaises(ValidationError):
                Config.parse(overrides)
        self.assertEqual(Config.parse({"interval": "300", "jump_interval": 0}).interval, 300)

    def test_copper_conversion_has_no_float_rounding(self):
        self.assertEqual(copper_text(19), "0金0银19铜")
        self.assertEqual(copper_text(10046), "1金0银46铜")
        self.assertEqual(copper_text(100_000_000), "10000金0银0铜")

    def test_wire_command_matches_extended_rule_protocol(self):
        self.assertEqual(make_command("CONFIG", "abc", Config()),
                     "WAA1|abc|CONFIG|150|19|3372,0,1,1,46,100,5,5,0,0,1,1,1,1,2,50,1,0,0,24;3371,19,1,1,0,0,0,0,0,0,1,1,1,1,2,50,1,0,0,24|210")
        self.assertEqual(make_command("PAUSE", "abc"), "WAA1|abc|PAUSE")
        self.assertEqual(make_command("ARM", "abc", action_id="14"), "WAA1|abc|ARM|14")
        self.assertEqual(make_command("CANCELNEW", "abc", auction_id=123), "WAA1|abc|CANCELNEW|123")
        for request in ("x|START", "中文", "", "x\n"):
            with self.assertRaises(ValidationError):
                make_command("START", request)


class SnapshotTests(unittest.TestCase):
    def test_cancel_rejection_only_scopes_the_exact_nonfatal_ack(self):
        rejection = snapshot(ack="declined", cancelNewRejectedRequest="declined", fatalError=False, error="未排队")
        parsed = parse_snapshot(json.dumps(rejection))
        self.assertEqual((parsed["error"], parsed["cancelNewError"]), ("", "未排队"))
        for override in ({"ack": "different"}, {"fatalError": True}, {"fatalError": 0}, {"phase": "error"}):
            with self.subTest(override=override):
                parsed = parse_snapshot(json.dumps({**rejection, **override}))
                self.assertEqual((parsed["error"], parsed["cancelNewError"]), ("未排队", ""))
        for marker in (None, 1, "", "bad|request", "x" * 65):
            with self.subTest(marker=marker), self.assertRaises(ValidationError):
                parse_snapshot(json.dumps({**rejection, "cancelNewRejectedRequest": marker}))
        with self.assertRaises(ValidationError):
            parse_snapshot(json.dumps({**rejection, "error": ""}))

    def test_legacy_snapshot_remains_readable_but_cannot_trade_without_fair_scheduling(self):
        value = snapshot()
        del value["telemetry"]["fairSchedulingVersion"]
        parsed = parse_snapshot(json.dumps(value))
        self.assertEqual(parsed["telemetry"]["fairSchedulingVersion"], 0)
        with self.assertRaisesRegex(ValidationError, "多物品轮转"):
            check_trade_capabilities(parsed)
        check_trade_capabilities(parse_snapshot(json.dumps(snapshot())))

    def test_optional_strategy_reason_keeps_legacy_snapshots_compatible(self):
        value = snapshot()
        self.assertEqual(parse_snapshot(json.dumps(value))["items"][0]["strategyReason"], "")
        value["items"][0]["strategyReason"] = "数量暂未同步，稍后核实"
        self.assertEqual(parse_snapshot(json.dumps(value))["items"][0]["strategyReason"], "数量暂未同步，稍后核实")
        for invalid in (42, "x" * 129):
            value["items"][0]["strategyReason"] = invalid
            with self.assertRaises(ValidationError):
                parse_snapshot(json.dumps(value))

    def test_intent_keeps_optional_auction_identity_without_breaking_ordinary_actions(self):
        ordinary = snapshot(1, pending="buy")
        self.assertEqual(parse_snapshot(json.dumps(ordinary))["intent"], ordinary["intent"])
        new_intent = {**ordinary["intent"], "auctionId": 0, "cancelNew": False, "postActionId": ""}
        self.assertEqual(parse_snapshot(json.dumps({**ordinary, "intent": new_intent}))["intent"], new_intent)
        with self.assertRaises(ValidationError):
            parse_snapshot(json.dumps({**ordinary, "intent": {**new_intent, "cancelNew": 1}}))

    def test_new_post_whitelist_keeps_only_current_contract_fields(self):
        post = {"session": "test-session", "actionId": "7", "safe": True, "cancelled": False,
                "auctions": [{"auctionId": 123, "itemId": 3372, "quantity": 5, "unitPrice": 100, "extra": "omit"}]}
        result = parse_snapshot(json.dumps(snapshot(lastPost=post)))
        self.assertTrue(result["lastPost"]["safe"])
        self.assertEqual(result["lastPost"]["auctions"][0]["auctionId"], 123)
        self.assertNotIn("extra", result["lastPost"]["auctions"][0])
        with self.assertRaises(ValidationError):
            parse_snapshot(json.dumps(snapshot(lastPost={**post, "auctions": []})))

    def test_snapshot_whitelists_fields_and_keeps_market(self):
        result = parse_snapshot(json.dumps({**snapshot(), "unrelatedClipboardField": "do not retain"}))
        self.assertNotIn("unrelatedClipboardField", result)
        self.assertEqual(result["items"][0]["name"], "铅瓶")
        self.assertEqual(result["items"][0]["price"], 100)

    def test_rejects_wrong_protocol_missing_fields_and_bad_types(self):
        for data in ({}, snapshot(protocol="other"), snapshot(version="9"), snapshot(ah=1),
                     snapshot(seq=True), snapshot(nextScan=float("nan")), snapshot(phase="unknown"),
                     snapshot(pending="arbitrary"), snapshot(events=[{"seq": 0, "type": "sent"}])):
            with self.subTest(data=data), self.assertRaises(ValidationError):
                parse_snapshot(json.dumps(data))

    def test_unrelated_clipboard_never_appears_in_error(self):
        private = "secret unrelated text"
        with self.assertRaises(ValidationError) as caught:
            parse_snapshot(private)
        self.assertNotIn(private, str(caught.exception))

    def test_stale_and_changed_session_fail_closed(self):
        for second in (snapshot(1), snapshot(0), snapshot(2, session="reloaded")):
            guard = Freshness()
            guard.accept(snapshot(1))
            with self.assertRaises(ValidationError):
                guard.accept(second)
        guard = Freshness()
        guard.accept(snapshot(1))
        guard.accept(snapshot(2))
        self.assertEqual(guard.seq, 2)


class ClientTests(unittest.TestCase):
    def cancel_scenario(self, stage=None, changes=None, quantity=5, result_post_changes=None, outcome="confirmed"):
        post = {"session": "test-session", "actionId": "7", "safe": True, "cancelled": False,
                "auctions": [{"auctionId": 123, "itemId": 3372, "quantity": 5, "unitPrice": 100}]}
        intent = {"itemId": 3372, "qty": quantity, "total": 0, "price": 100,
                  "auctionId": 123, "cancelNew": True, "postActionId": "7"}
        def ready(seq, ack=""):
            changed = {**intent, **(changes or {})} if seq == stage else intent
            return snapshot(seq, running=True, phase="ready", pending="cancel", actionId="8", lastPost=post,
                            intent=changed, ack=ack)
        def acknowledged(seq):
            return lambda bridge: ready(seq, bridge.commands[-1].split("|")[1])
        def final(seq, running=True, ack=""):
            changes = result_post_changes(seq) if callable(result_post_changes) else result_post_changes
            final_post = {**post, "cancelled": True, **(changes or {})}
            return snapshot(seq, running=running if outcome != "target_sold" else False, ack=ack,
                            phase="error" if outcome == "target_sold" else "idle", lastPost=final_post,
                            lastResult={"actionId": "8", "status": outcome})
        return FakeBridge([snapshot(1, running=True, lastPost=post), snapshot(2, running=True, lastPost=post),
                           acknowledged(3), ready(4), ready(5), acknowledged(6), final(7), final(8),
                           lambda bridge: final(9, False, bridge.commands[-1].split("|")[1])])

    def delayed_cancel_scenario(self, *observations):
        bridge = self.cancel_scenario()
        frames = list(bridge.replies)

        def observe(changes):
            def reply(peer):
                peer.sequence_offset += 1
                request = peer.commands[-1].split("|")[1]
                value = snapshot(2, running=True, phase="scanning", ack=request, lastPost=frames[0]["lastPost"])
                value.update(changes(value) if callable(changes) else changes)
                return value
            return reply

        # The matching ready candidate remains available if a failed check incorrectly keeps polling.
        bridge.replies = iter([*frames[:2], observe({}), *map(observe, observations), *frames[2:]])
        return bridge

    def test_expected_action_change_prevents_all_trade_input(self):
        bridge = FakeBridge([snapshot(1, running=True, phase="ready", pending="cancel", actionId="3")])
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge, ledger=MemoryLedger()).step(expected_action_id="2")
        self.assertEqual(bridge.commands, [])
        self.assertEqual(bridge.actions, 0)

    def test_cancel_new_rejects_old_auction_before_command(self):
        post = {"session": "test-session", "actionId": "7", "safe": True, "cancelled": False,
                "auctions": [{"auctionId": 123, "itemId": 3372, "quantity": 5, "unitPrice": 100}]}
        bridge = FakeBridge([snapshot(1, running=True, lastPost=post)])
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge, ledger=MemoryLedger()).cancel_new(999)
        self.assertEqual(bridge.commands, [])
        self.assertEqual(bridge.actions, 0)

    def test_cancel_new_rejected_ack_stops_before_confirmation_arm_or_retry(self):
        for direct, phase in ((True, "scanning"), (True, "ready"), (False, "ready"), (False, "error")):
            with self.subTest(direct=direct, phase=phase):
                bridge = self.cancel_scenario()
                frames = list(bridge.replies)
                def rejected(peer):
                    # Even an existing ready candidate cannot override this request's rejection.
                    reply = frames[2](peer) if phase == "ready" else snapshot(
                        3, running=True, ack=peer.commands[-1].split("|")[1], phase=phase)
                    reply["error"] = "" if phase == "error" else "定向撤单未排队"
                    if direct:
                        reply.update(cancelNewRejectedRequest=reply["ack"], fatalError=False)
                    return reply
                bridge.replies = iter(frames[:2] if direct else [*frames[:2], rejected])
                if direct:
                    def submit(wire):
                        FakeBridge.send_command(bridge, wire)
                        return json.dumps(rejected(bridge))
                    bridge.send_command = submit
                events, ledger = [], MemoryLedger()
                client = ProtocolClient(bridge, ledger=ledger, on_event=lambda kind, data: events.append(kind))
                with self.assertRaisesRegex(ValidationError, "错误状态" if phase == "error" else "未排队"):
                    client.cancel_new(123)
                self.assertEqual(events, ["command_sent"])
                self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["CANCELNEW"])
                self.assertEqual(bridge.actions, 0)
                self.assertIsNone(ledger.state["pending"])

    def test_cancel_rejection_does_not_block_the_next_independent_step(self):
        refused = dict(ack="declined", cancelNewRejectedRequest="declined", fatalError=False, error="未排队")
        ready = dict(running=True, phase="ready", pending="buy")
        bridge = FakeBridge([
            snapshot(1, running=True, phase="interval"),
            snapshot(2, **ready, **refused),
            snapshot(3, **ready, **refused),
            snapshot(4, **ready, **refused),
            lambda peer: snapshot(5, **ready, ack=peer.commands[-1].split("|")[1]),
            snapshot(6, running=True, phase="ready", pending="confirm", actionId="2",
                     lastResult={"actionId": "1", "status": "prepared"}),
        ])
        client = ProtocolClient(bridge, ledger=MemoryLedger())
        with self.assertRaisesRegex(ValidationError, "未排队"):
            client.command("CANCELNEW", auction_id=123, request_id="declined")
        self.assertEqual(bridge.actions, 0)
        self.assertEqual(client.last_snapshot["error"], "")
        self.assertEqual(client.step()["cancelNewError"], "")
        self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["CANCELNEW", "ARM"])
        self.assertEqual(bridge.actions, 1)

    def test_cancel_new_arms_only_verified_candidate_then_confirms_pause(self):
        bridge = self.cancel_scenario()
        ledger = MemoryLedger()
        result = ProtocolClient(bridge, ledger=ledger).cancel_new(123)
        self.assertFalse(result["running"])
        self.assertTrue(result["lastPost"]["cancelled"])
        self.assertEqual([command.split("|")[2] for command in bridge.commands], ["CANCELNEW", "ARM", "PAUSE"])
        self.assertEqual(bridge.actions, 1)
        self.assertIsNone(ledger.state["pending"])

    def test_cancel_new_waits_for_delayed_candidate_of_original_request(self):
        bridge = self.delayed_cancel_scenario({"phase": "waiting_api"}, {"phase": "scanning"})
        result = ProtocolClient(bridge, ledger=MemoryLedger()).cancel_new(123)
        self.assertTrue(result["lastPost"]["cancelled"])
        self.assertFalse(result["running"])
        self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["CANCELNEW", "ARM", "PAUSE"])
        self.assertEqual(bridge.actions, 1)

    def test_cancel_new_stops_immediately_on_delayed_rejection_or_lost_target(self):
        for changes, reason in (
            (lambda frame: dict(phase="interval", cancelNewRejectedRequest=frame["ack"],
                               error="目标已售出", fatalError=False, lastPost={}), "已售出"),
            ({"error": "自有挂单读取失败"}, "读取失败"),
            ({"phase": "interval", "lastPost": {}}, "白名单"),
            (lambda frame: {"lastPost": {**frame["lastPost"], "actionId": "other"}}, "白名单"),
            ({"phase": "interval"}, "核验已结束"),
            ({"phase": "idle"}, "核验已结束"),
            ({"ack": "replacement"}, "其他命令"),
            ({"session": "new-session"}, "会话"),
            ({"runId": "new-run"}, "轮次"),
            ({"runStartRequest": "new-start"}, "轮次"),
            ({"runActive": False}, "轮次"),
            ({"runPaused": True}, "轮次"),
            ({"running": False}, "轮次"),
            ({"ah": False}, "拍卖行"),
        ):
            with self.subTest(changes=changes):
                bridge = self.delayed_cancel_scenario(changes)
                ledger = MemoryLedger()
                with self.assertRaisesRegex(ValidationError, reason):
                    ProtocolClient(bridge, ledger=ledger).cancel_new(123)
                self.assertEqual(bridge.last_frame["seq"], 4)
                self.assertEqual([wire.split("|")[2] for wire in bridge.commands], ["CANCELNEW"])
                self.assertEqual(bridge.actions, 0)
                self.assertIsNone(ledger.state["pending"])

    def test_cancel_new_rechecks_origin_before_sending_query_and_on_ready_reply(self):
        for stage in ("before", "ready"):
            with self.subTest(stage=stage):
                bridge = self.cancel_scenario()
                frames = list(bridge.replies)
                if stage == "before":
                    frames[1]["lastPost"] = {}
                else:
                    candidate = frames[2]
                    frames[2] = lambda peer: dict(candidate(peer), runStartRequest="different")
                bridge.replies = iter(frames)
                with self.assertRaisesRegex(ValidationError, "白名单" if stage == "before" else "轮次"):
                    ProtocolClient(bridge, ledger=MemoryLedger()).cancel_new(123)
                self.assertEqual(len(bridge.commands), 0 if stage == "before" else 1)
                self.assertEqual(bridge.actions, 0)

    def test_cancel_new_waits_if_interface_becomes_busy_before_arm(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                bridge = self.cancel_scenario()
                frames = list(bridge.replies)
                waiting = dict(frames[3], phase="waiting_api", actionId="9" if changed else "8")
                def resumed(peer):
                    peer.sequence_offset += 1
                    return frames[3]
                bridge.replies = iter(frames[:3] + [waiting, resumed] + frames[4:])
                client = ProtocolClient(bridge, ledger=MemoryLedger())
                if changed:
                    with self.assertRaisesRegex(ValidationError, "撤单目标"):
                        client.cancel_new(123)
                    self.assertEqual(bridge.actions, 0)
                else:
                    self.assertTrue(client.cancel_new(123)["lastPost"]["cancelled"])
                    self.assertEqual(bridge.actions, 1)

    def test_cancel_new_rejects_same_price_old_id_wrong_flag_or_source_without_arm(self):
        for changes in ({"auctionId": 999}, {"cancelNew": False}, {"postActionId": "other"}):
            bridge = self.cancel_scenario(stage=3, changes=changes)
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                ProtocolClient(bridge, ledger=MemoryLedger()).cancel_new(123)
            self.assertEqual([command.split("|")[2] for command in bridge.commands], ["CANCELNEW"])
            self.assertEqual(bridge.actions, 0)

    def test_cancel_new_rechecks_identity_at_step_and_arm_baseline_without_arm(self):
        for stage in (4, 5):
            for changes in ({"auctionId": 999}, {"cancelNew": False}, {"postActionId": "other"}):
                bridge = self.cancel_scenario(stage=stage, changes=changes)
                with self.subTest(stage=stage, changes=changes), self.assertRaises(ValidationError):
                    ProtocolClient(bridge, ledger=MemoryLedger()).cancel_new(123)
                self.assertEqual([command.split("|")[2] for command in bridge.commands], ["CANCELNEW"])
                self.assertEqual(bridge.actions, 0)

    def test_cancel_new_rechecks_identity_after_arm_without_f8(self):
        for changes in ({"auctionId": 999}, {"cancelNew": False}, {"postActionId": "other"}):
            bridge = self.cancel_scenario(stage=6, changes=changes)
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                ProtocolClient(bridge, ledger=MemoryLedger()).cancel_new(123)
            self.assertEqual([command.split("|")[2] for command in bridge.commands], ["CANCELNEW", "ARM"])
            self.assertEqual(bridge.actions, 0)

    def test_cancel_confirmed_requires_exact_post_completion_record(self):
        for changes in ({"cancelled": False}, {"actionId": "other"}, {"session": "other"},
                        {"auctions": [{"auctionId": 999, "itemId": 3372, "quantity": 5, "unitPrice": 100}]}):
            bridge = self.cancel_scenario(result_post_changes=changes)
            ledger = MemoryLedger()
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                ProtocolClient(bridge, ledger=ledger).cancel_new(123)
            self.assertEqual(bridge.actions, 1)
            self.assertEqual([command.split("|")[2] for command in bridge.commands], ["CANCELNEW", "ARM"])
            self.assertIsNotNone(ledger.state["pending"])

    def test_cancel_new_allows_remaining_quantity_to_shrink_but_not_grow(self):
        bridge = self.cancel_scenario(quantity=3)
        result = ProtocolClient(bridge, ledger=MemoryLedger()).cancel_new(123)
        self.assertTrue(result["lastPost"]["cancelled"])
        self.assertEqual(bridge.actions, 1)
        bridge = self.cancel_scenario(quantity=6)
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge, ledger=MemoryLedger()).cancel_new(123)
        self.assertEqual(bridge.actions, 0)
        self.assertEqual([command.split("|")[2] for command in bridge.commands], ["CANCELNEW"])

    def test_cancel_completion_marker_is_rechecked_after_pause(self):
        bridge = self.cancel_scenario(result_post_changes=lambda seq: {"cancelled": False} if seq == 9 else {})
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge, ledger=MemoryLedger()).cancel_new(123)
        self.assertEqual(bridge.actions, 1)
        self.assertEqual([command.split("|")[2] for command in bridge.commands], ["CANCELNEW", "ARM", "PAUSE"])

    def test_sold_target_is_known_failure_not_success_or_unknown_pending(self):
        bridge = self.cancel_scenario(outcome="target_sold", result_post_changes={"cancelled": False, "sold": True})
        ledger = MemoryLedger()
        with self.assertRaisesRegex(ValidationError, "已售出"):
            ProtocolClient(bridge, ledger=ledger).cancel_new(123)
        self.assertIsNone(ledger.state["pending"])
        self.assertEqual(bridge.actions, 1)
        self.assertEqual([command.split("|")[2] for command in bridge.commands], ["CANCELNEW", "ARM"])

    def test_command_requires_matching_ack_without_resending(self):
        def acknowledged(bridge):
            return snapshot(3, ack=bridge.commands[0].split("|")[1])
        bridge = FakeBridge([snapshot(1), snapshot(2, ack="unrelated"), acknowledged])
        client = ProtocolClient(bridge)
        result = client.command("SCAN")
        self.assertEqual(len(bridge.commands), 1)
        self.assertEqual(result["ack"], bridge.commands[0].split("|")[1])
        self.assertEqual(bridge.actions, 0)

    def test_ambiguous_command_timeout_is_not_retried(self):
        bridge = FakeBridge([snapshot(1), snapshot(2)])
        with patch('wow_auction.desktop.time.monotonic', side_effect=[0, 6]), self.assertRaises(ValidationError):
            ProtocolClient(bridge).command("START")
        self.assertEqual(len(bridge.commands), 1)
        self.assertEqual(bridge.actions, 0)

    def test_reset_rejected_while_running(self):
        bridge = FakeBridge([snapshot(1, running=True)])
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge).command("RESET")
        self.assertEqual(bridge.commands, [])

    def test_step_checks_readiness_and_only_presses_once(self):
        bridge = FakeBridge([snapshot(1, running=True, phase="ready", pending="buy"),
                             snapshot(2, running=True, phase="ready", pending="buy"), arm_ack,
                             snapshot(4, running=True, phase="wait", pending="buy", transaction=True)])
        ledger = MemoryLedger()
        result = ProtocolClient(bridge, ledger=ledger).step()
        self.assertEqual(bridge.actions, 1)
        self.assertEqual(result["phase"], "wait")
        self.assertEqual(bridge.commands[0].split("|")[2:], ["ARM", "1", "test-session", "a" * 32])
        self.assertEqual(ledger.state["pending"]["actionId"], "1")

    def test_ready_does_not_repeat_without_state_change(self):
        bridge = FakeBridge([snapshot(1, running=True, phase="ready", pending="buy"),
                             snapshot(2, running=True, phase="ready", pending="buy"), arm_ack,
                             snapshot(4, running=True, phase="ready", pending="buy"),
                             snapshot(5, running=True, phase="interval", lastResult={"actionId": "1", "status": "not_sent"})])
        ledger = MemoryLedger()
        result = ProtocolClient(bridge, ledger=ledger).step()
        self.assertEqual(result["lastResult"], {"actionId": "1", "status": "not_sent"})
        self.assertIsNone(ledger.state["pending"])
        self.assertEqual(bridge.actions, 1)

    def test_no_ready_or_no_auction_house_never_sends_action(self):
        for overrides in ({"ah": False}, {"running": False}, {"pending": ""}, {"phase": "wait"}):
            data = snapshot(1, running=True, phase="ready", pending="buy")
            bridge = FakeBridge([{**data, **overrides}])
            with self.subTest(overrides=overrides), self.assertRaises(ValidationError):
                ProtocolClient(bridge).step()
            self.assertEqual(bridge.actions, 0)

    def test_bad_snapshot_stops_without_trade_input(self):
        bridge = FakeBridge(["not a WAA1 snapshot"])
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge).snapshot()
        self.assertEqual(bridge.actions, 0)

    def test_no_persistent_ledger_means_no_action(self):
        bridge = FakeBridge([snapshot(1, running=True, phase="ready", pending="buy")])
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge).step()
        self.assertEqual(bridge.actions, 0)

    def test_changed_arm_target_never_executes_and_discards_unsent_intent(self):
        def changed(bridge):
            return snapshot(3, running=True, phase="ready", pending="buy", actionId="2", ack=bridge.commands[-1].split("|")[1])
        bridge = FakeBridge([snapshot(1, running=True, phase="ready", pending="buy"),
                             snapshot(2, running=True, phase="ready", pending="buy"), changed])
        ledger = MemoryLedger()
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge, ledger=ledger).step()
        self.assertEqual(bridge.actions, 0)
        self.assertIsNone(ledger.state["pending"])

    def test_failed_journal_write_prevents_even_arm_command(self):
        bridge = FakeBridge([snapshot(1, running=True, phase="ready", pending="buy")])
        ledger = MemoryLedger()
        with patch.object(ledger, "_save", side_effect=ValidationError("write failed")), self.assertRaises(ValidationError):
            ProtocolClient(bridge, ledger=ledger).step()
        self.assertEqual(bridge.commands, [])
        self.assertEqual(bridge.actions, 0)

    def test_reset_only_clears_local_ledger_after_matching_ack(self):
        ledger = MemoryLedger()
        ledger.state["spent"] = 19
        def acknowledged(bridge):
            return snapshot(2, ack=bridge.commands[0].split("|")[1])
        bridge = FakeBridge([snapshot(1), acknowledged])
        ProtocolClient(bridge, ledger=ledger).command("RESET")
        self.assertEqual(ledger.state, Ledger.empty())


class LedgerTests(unittest.TestCase):
    def test_old_and_extended_intents_can_be_loaded_without_filesystem_access(self):
        for extras in ({}, {"auctionId": 123, "cancelNew": True, "postActionId": "7"}):
            state = Ledger.empty()
            current = snapshot(1, pending="cancel", intent={"itemId": 3372, "qty": 3, "total": 0, "price": 100, **extras})
            state["pending"] = {key: current[key] for key in ("session", "actionId", "pending", "intent", "spent", "buyCount")}
            path = Mock()
            path.exists.return_value = True
            path.stat.return_value.st_size = 1000
            path.read_text.return_value = json.dumps(state)
            with self.subTest(extras=extras):
                self.assertEqual(Ledger(path).state["pending"]["intent"], current["intent"])

    def test_target_sold_only_settles_cancel_actions(self):
        for kind in ("buy", "confirm", "sell", "cancel"):
            ledger = MemoryLedger()
            ledger.prepare(snapshot(1, pending=kind))
            ledger.observe(snapshot(2, phase="error", lastResult={"actionId": "1", "status": "target_sold"}))
            with self.subTest(kind=kind):
                self.assertEqual(ledger.state["pending"] is None, kind == "cancel")

    def test_only_matching_session_and_action_result_settles(self):
        ledger = MemoryLedger()
        ledger.prepare(snapshot(1, running=True, phase="ready", pending="confirm"))
        ledger.observe(snapshot(2, lastResult={"actionId": "2", "status": "confirmed"}))
        self.assertIsNotNone(ledger.state["pending"])
        ledger.observe(snapshot(3, session="other", lastResult={"actionId": "1", "status": "confirmed"}))
        self.assertIsNotNone(ledger.state["pending"])
        ledger.observe(snapshot(4, lastResult={"actionId": "1", "status": "confirmed"}, spent=19, buyCount=1))
        self.assertIsNone(ledger.state["pending"])
        self.assertEqual(ledger.state["spent"], 19)

    def test_prepared_settles_quote_but_never_counts_as_purchase(self):
        ledger = MemoryLedger()
        ledger.prepare(snapshot(1, pending="buy"))
        ledger.observe(snapshot(2, pending="confirm", actionId="2", lastResult={"actionId": "1", "status": "prepared"}))
        self.assertIsNone(ledger.state["pending"])
        self.assertEqual(ledger.state["spent"], 0)
        ledger.prepare(snapshot(3, pending="confirm", actionId="2"))
        ledger.observe(snapshot(4, lastResult={"actionId": "2", "status": "prepared"}))
        self.assertIsNotNone(ledger.state["pending"])

    def test_counter_rollback_and_unsettled_actions_block_start(self):
        ledger = MemoryLedger()
        ledger.observe(snapshot(1, spent=19, buyCount=1))
        with self.assertRaises(ValidationError):
            ledger.check_run(snapshot(2, session="new"))
        ledger.prepare(snapshot(3, spent=19, buyCount=1, pending="buy"))
        with self.assertRaises(ValidationError):
            ledger.check_run(snapshot(4, spent=19, buyCount=1))

    def test_confirmed_per_item_count_cannot_roll_back(self):
        ledger = MemoryLedger()
        before = snapshot()
        before["items"][0]["bought"] = 1
        ledger.observe(before)
        with self.assertRaises(ValidationError):
            ledger.check_run(snapshot(2))

    def test_definite_not_sent_can_settle_without_spend(self):
        ledger = MemoryLedger()
        ledger.prepare(snapshot(1, pending="sell"))
        ledger.observe(snapshot(2, lastResult={"actionId": "1", "status": "not_sent"}))
        self.assertIsNone(ledger.state["pending"])
        self.assertEqual(ledger.state["spent"], 0)


class BridgeBoundaryTests(unittest.TestCase):
    def bridge(self):
        bridge = object.__new__(WindowsBridge)
        bridge.assert_ready = Mock(return_value=10)
        bridge._check_stop = Mock()
        bridge._reader = Mock()
        bridge._reader.alive.return_value = True
        bridge._reader.addresses = [1]
        bridge.user32 = Mock(spec=['GetForegroundWindow', 'GetWindowThreadProcessId', 'MapVirtualKeyW'])
        bridge.user32.GetForegroundWindow.return_value = 20
        bridge.user32.GetWindowThreadProcessId.return_value = 30
        bridge.user32.MapVirtualKeyW.return_value = 1
        bridge._post = Mock()
        bridge._last_frame = None
        bridge.action_key, bridge.command_key = bridge.ACTION_KEY, bridge.COMMAND_KEY
        bridge.zero_key, bridge.one_key, bridge.commit_key = bridge.ZERO_KEY, bridge.ONE_KEY, bridge.COMMIT_KEY
        bridge.delay = Mock()
        return bridge

    def test_background_burst_restores_deactivated_state_without_global_input(self):
        bridge = self.bridge()
        bridge._tap(0x7C)
        calls = [call.args for call in bridge._post.call_args_list]
        self.assertEqual(calls[0][:3], (10, bridge.WM_ACTIVATEAPP, 1))
        self.assertEqual(calls[-1][:3], (10, bridge.WM_ACTIVATEAPP, 0))
        self.assertEqual([call[1] for call in calls], [bridge.WM_ACTIVATEAPP, bridge.WM_KEYDOWN, bridge.WM_KEYUP, bridge.WM_ACTIVATEAPP])
        self.assertFalse(hasattr(bridge.user32, 'SendInput'))
        self.assertFalse(hasattr(bridge.user32, 'OpenClipboard'))

    def test_foreground_and_focus_changes_continue_keys_and_restore_actual_activation(self):
        for foreground_before, foreground_after in ((10, 10), (20, 10), (10, 20)):
            with self.subTest(before=foreground_before, after=foreground_after):
                bridge = self.bridge()
                bridge.user32.GetForegroundWindow.side_effect = [foreground_before, foreground_after]
                bridge._tap(0x7C)
                calls = [call.args for call in bridge._post.call_args_list]
                self.assertEqual([call[1] for call in calls],
                                 [bridge.WM_ACTIVATEAPP, bridge.WM_KEYDOWN, bridge.WM_KEYUP, bridge.WM_ACTIVATEAPP])
                self.assertEqual(calls[-1][2], int(foreground_after == 10))

    def test_readiness_accepts_game_in_either_foreground_state(self):
        bridge = self.bridge()
        bridge._target = (10, 123)
        bridge.windows = Mock(return_value=[bridge._target])
        for foreground in (10, 20):
            bridge.user32.GetForegroundWindow.return_value = foreground
            self.assertEqual(WindowsBridge.assert_ready(bridge), 10)

    def test_long_burst_keeps_target_when_foreground_changes(self):
        bridge = self.bridge()
        foreground = [20]
        bridge.user32.GetForegroundWindow.side_effect = lambda: foreground[0]
        posted = []

        def post(hwnd, message, value, flags=0):
            posted.append((hwnd, message, value, flags))
            if len(posted) == 34:
                foreground[0] = 10

        bridge._post.side_effect = post
        messages = [(bridge.WM_CHAR, 65, 0)] * 96
        bridge._burst(messages)
        self.assertEqual(posted[1:-1], [(10, *message) for message in messages])
        self.assertEqual(posted[-1][2], 1)
        self.assertEqual(bridge._reader.alive.call_count, 3)

    def test_process_exit_at_periodic_check_stops_remaining_messages(self):
        bridge = self.bridge()
        bridge._reader.alive.side_effect = [True, False]
        with self.assertRaisesRegex(BridgeError, '游戏进程已退出'):
            bridge._burst([(bridge.WM_CHAR, 65, 0)] * 96)
        calls = [call.args for call in bridge._post.call_args_list]
        self.assertEqual(sum(item[1] == bridge.WM_CHAR for item in calls), 32)
        self.assertTrue(all(item[0] == 10 for item in calls))
        self.assertEqual(calls[-1][1], bridge.WM_ACTIVATEAPP)

    def test_game_exit_still_stops_message_burst(self):
        bridge = self.bridge()
        bridge._reader.alive.return_value = False
        with self.assertRaisesRegex(BridgeError, '游戏进程已退出'):
            bridge._tap(0x7C)
        messages = [call.args[1] for call in bridge._post.call_args_list]
        self.assertEqual(messages, [bridge.WM_ACTIVATEAPP, bridge.WM_ACTIVATEAPP])

    def test_f12_during_burst_releases_posted_down_key_and_restores_state(self):
        bridge = self.bridge()
        bridge._check_stop.side_effect = [None, InputStopped('F12')]
        with self.assertRaises(InputStopped):
            bridge._tap(0x7C)
        messages = [call.args[1] for call in bridge._post.call_args_list]
        self.assertEqual(messages, [bridge.WM_ACTIVATEAPP, bridge.WM_KEYDOWN, bridge.WM_KEYUP, bridge.WM_ACTIVATEAPP])

    def ready(self, nonce, **changes):
        telemetry = {'receiverNonce': nonce, 'bootstrapNonce': nonce, 'receiverReady': True,
                     'uiBusy': False, 'receiverRemaining': 2.9, **changes}
        return {'value': {'session': 'session', 'telemetry': telemetry}}

    def test_exact_random_receiver_precedes_every_text_message_and_packet_is_framed(self):
        bridge = self.bridge()
        nonce = 'a' * 32
        bridge._burst = Mock()
        bridge._wait_frame = Mock(side_effect=[self.ready(nonce), {'value': {'session': 'session', 'ack': 'req', 'telemetry': {'receiverReady': False, 'receiverNonce': ''}}}])
        with patch('wow_auction.bridge.winbridge.uuid.uuid4', return_value=Mock(hex=nonce)):
            bridge.send_command('WAA1|req|SCAN')
        self.assertEqual(bridge._burst.call_count, 2)
        first = bridge._burst.call_args_list[0].args[0]
        self.assertEqual(len(first), 260)
        self.assertTrue(all(message[0] != bridge.WM_CHAR for message in first))
        text = ''.join(chr(value) for message, value, _ in bridge._burst.call_args_list[1].args[0] if message == bridge.WM_CHAR)
        self.assertTrue(text.startswith('WAA2CMD|' + nonce + '|13|'))
        self.assertTrue(text.endswith('|WAA1|req|SCAN'))

    def test_old_nonce_busy_receiver_or_not_ready_never_authorizes_characters(self):
        for changes in ({'receiverNonce': 'b' * 32}, {'bootstrapNonce': 'b' * 32}, {'uiBusy': True}, {'receiverReady': False}):
            bridge = self.bridge()
            bridge._burst = Mock()
            bridge._wait_frame = Mock(return_value=self.ready('a' * 32, **changes))
            with patch('wow_auction.bridge.winbridge.uuid.uuid4', return_value=Mock(hex='a' * 32)), self.subTest(changes=changes), self.assertRaises(BridgeError):
                bridge.send_command('WAA1|req|SCAN')
            self.assertEqual(bridge._burst.call_count, 1)
            self.assertTrue(all(message[0] != bridge.WM_CHAR for message in bridge._burst.call_args.args[0]))

    def test_stale_cache_rediscovery_retries_only_bootstrap_not_business(self):
        bridge = self.bridge()
        bridge._burst = Mock()
        bridge._find = Mock(return_value=self.ready('a' * 32))
        now = [0]
        count = [0]
        def response(**kwargs):
            count[0] += 1
            if count[0] == 1:
                now[0] = 4
                raise BridgeTimeout('stale cache')
            if count[0] == 2:
                self.assertEqual(kwargs.get('bootstrap_nonce'), 'a' * 32)
                self.assertTrue(kwargs.get('closed'))
                self.assertEqual(bridge._burst.call_count, 1)
                return {'value': {'telemetry': {'bootstrapNonce': 'a' * 32, 'receiverReady': False, 'receiverNonce': '',
                                               'transportGeneration': 0, 'bootstrapActive': False, 'uiBusy': False}}}
            if count[0] == 3:
                return self.ready('b' * 32)
            return {'value': {'session': 'session', 'ack': 'req', 'telemetry': {'receiverReady': False, 'receiverNonce': ''}}}
        bridge._wait_frame = response
        with patch('wow_auction.bridge.winbridge.time.monotonic', side_effect=lambda: now[0]), \
             patch('wow_auction.bridge.winbridge.uuid.uuid4', side_effect=[Mock(hex='a' * 32), Mock(hex='b' * 32)]):
            bridge.send_command('WAA1|req|SCAN')
        bridge._find.assert_called_once_with(bootstrap_nonce='a' * 32, rebind=True, require_anchor=True)
        self.assertEqual(bridge._burst.call_count, 3)
        for call in bridge._burst.call_args_list[:2]:
            self.assertTrue(all(message != bridge.WM_CHAR for message, _, _ in call.args[0]))
        text = ''.join(chr(value) for message, value, _ in bridge._burst.call_args_list[2].args[0] if message == bridge.WM_CHAR)
        self.assertTrue(text.startswith('WAA2CMD|' + 'b' * 32 + '|'))

    def test_default_keys_are_verified_low_set_and_leave_f12_free(self):
        bridge = self.bridge()
        self.assertEqual((bridge.action_key, bridge.command_key, bridge.zero_key, bridge.one_key, bridge.commit_key),
                         (0x75, 0x76, 0x78, 0x79, 0x7A))

    def test_wait_polls_cache_after_game_processing_delay(self):
        bridge = self.bridge()
        now = [0.0]
        bridge.delay.side_effect = lambda seconds: now.__setitem__(0, now[0] + seconds)
        missing = BridgeError('not published')
        missing.__cause__ = MemoryBridgeError('not published')
        bridge._find = Mock(side_effect=[missing, self.ready('a' * 32)])
        with patch('wow_auction.bridge.winbridge.time.monotonic', side_effect=lambda: now[0]):
            result = bridge._wait_frame(receiver_nonce='a' * 32)
        self.assertEqual(result['value']['telemetry']['receiverNonce'], 'a' * 32)
        self.assertGreaterEqual(now[0], 0.1)
        self.assertTrue(all(call.kwargs['cache_only'] for call in bridge._find.call_args_list))

    def test_wait_expands_once_then_stops_at_deadline(self):
        bridge = self.bridge()
        now = [0.0]
        bridge.delay.side_effect = lambda seconds: now.__setitem__(0, now[0] + seconds)
        missing = BridgeError('not published')
        missing.__cause__ = MemoryBridgeError('not published')
        bridge._find = Mock(side_effect=missing)
        with patch('wow_auction.bridge.winbridge.time.monotonic', side_effect=lambda: now[0]), self.assertRaises(BridgeTimeout):
            bridge._wait_frame(receiver_nonce='a' * 32, timeout=1)
        expanded = [call for call in bridge._find.call_args_list if not call.kwargs['cache_only']]
        self.assertEqual(len(expanded), 1)
        self.assertEqual(expanded[0].kwargs['byte_limit'], 128 * 1024**2)
        self.assertAlmostEqual(now[0], 1)

    def test_expired_cold_discovery_only_warms_cache_then_uses_new_nonce(self):
        bridge = self.bridge()
        bridge._reader.addresses = []
        bridge._burst = Mock()
        now = [0.0]
        def discover(**kwargs):
            now[0] = 6.0
            bridge._reader.addresses = [1]
            return self.ready('a' * 32)
        bridge._find = Mock(side_effect=discover)
        bridge._wait_frame = Mock(side_effect=[
            {'value': {'session': 'session', 'telemetry': {'bootstrapNonce': 'a' * 32, 'receiverReady': False, 'receiverNonce': '',
                'transportGeneration': 0, 'bootstrapActive': False, 'uiBusy': False}}},
            self.ready('b' * 32),
            {'value': {'session': 'session', 'ack': 'req', 'telemetry': {'receiverReady': False, 'receiverNonce': ''}}}])
        with patch('wow_auction.bridge.winbridge.time.monotonic', side_effect=lambda: now[0]), \
             patch('wow_auction.bridge.winbridge.uuid.uuid4', side_effect=[Mock(hex='a' * 32), Mock(hex='b' * 32)]):
            bridge.send_command('WAA1|req|SCAN')
        bridge.delay.assert_called_once_with(0.05)
        self.assertEqual(bridge._burst.call_count, 3)
        for call in bridge._burst.call_args_list[:2]:
            self.assertTrue(all(message != bridge.WM_CHAR for message, _, _ in call.args[0]))
        text = ''.join(chr(value) for message, value, _ in bridge._burst.call_args_list[2].args[0] if message == bridge.WM_CHAR)
        self.assertTrue(text.startswith('WAA2CMD|' + 'b' * 32 + '|'))
        closed_wait = bridge._wait_frame.call_args_list[0].kwargs
        self.assertEqual(closed_wait['bootstrap_nonce'], 'a' * 32)
        self.assertTrue(closed_wait['closed'])
        self.assertEqual(closed_wait['minimum']['value']['telemetry']['receiverNonce'], 'a' * 32)

    def test_expired_receiver_never_reboots_or_sends_text_before_confirmed_close(self):
        bridge = self.bridge()
        bridge._reader.addresses = []
        bridge._burst = Mock()
        now = [0.0]
        def discover(**kwargs):
            now[0] = 3.04
            bridge._reader.addresses = [1]
            return self.ready('a' * 32)
        bridge._find = Mock(side_effect=discover)
        def still_focused(**kwargs):
            self.assertEqual(bridge._burst.call_count, 1)
            self.assertEqual(kwargs['bootstrap_nonce'], 'a' * 32)
            self.assertTrue(kwargs['closed'])
            raise BridgeTimeout('receiver close unconfirmed')
        bridge._wait_frame = Mock(side_effect=still_focused)
        with patch('wow_auction.bridge.winbridge.time.monotonic', side_effect=lambda: now[0]), \
             patch('wow_auction.bridge.winbridge.uuid.uuid4', return_value=Mock(hex='a' * 32)), self.assertRaises(BridgeTimeout):
            bridge.send_command('WAA1|req|SCAN')
        self.assertEqual(bridge._burst.call_count, 1)
        self.assertTrue(all(message != bridge.WM_CHAR for message, _, _ in bridge._burst.call_args.args[0]))


class MemoryEnvelopeTests(unittest.TestCase):
    def frame(self, seq=1, challenge='a' * 32, receiver='', **overrides):
        value = snapshot(seq, telemetry={'challenge': challenge, 'frameSeq': seq, 'publishedAt': seq,
                                        'receiverNonce': receiver, 'receiverReady': bool(receiver), 'uiBusy': False})
        value.update(overrides)
        payload = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        session = value['session']
        header = f'WAA2_BEGIN|{session}|{seq}|{challenge}|{len(payload)}|{zlib.adler32(payload) & 0xffffffff:08x}\n'.encode('ascii')
        return header + payload + f'\nWAA2_END|{session}|{seq}|{challenge}'.encode('ascii')

    def reader(self):
        reader = object.__new__(MemoryReader)
        reader.addresses = [100, 200]
        reader.regions = []
        reader.check_stop = Mock()
        reader._save_cache = Mock()
        reader.last_stats = {}
        return reader

    def anchor_reader(self, array_offset=24, stride=16, value_offset=0, tag_offset=8, payload_offset=24, length_offset=16):
        reader = self.reader()
        table, array, begin, end, body = 0x1000, 0x2000, 0x3000, 0x4000, 0x5000
        session = 'session-one'
        raw = self.frame(7, session=session)
        value = json.loads(decode_envelope(raw)['text'])
        value['telemetry']['anchor'] = {'format': 'WAA2_ANCHOR_4', 'slots': 4,
            'tableAddress': 'table: 0x00001000', 'beginMarker': 'WAA2_SLOT_BEGIN|' + session,
            'endMarker': 'WAA2_SLOT_END|' + session}
        raw = self.frame(**value)
        def string(data):
            result = bytearray(payload_offset) + data
            struct.pack_into('<Q', result, length_offset, len(data))
            return result + bytearray(max(0, 256 - len(result)))
        header, slots = bytearray(128), bytearray(256)
        struct.pack_into('<Q', header, array_offset, array)
        for index, pointer in ((0, begin), (1, body), (3, end)):
            struct.pack_into('<Q', slots, index * stride + value_offset, pointer)
            struct.pack_into('<I', slots, index * stride + tag_offset, 4)
        struct.pack_into('<d', slots, 2 * stride + value_offset, 7.0)
        struct.pack_into('<I', slots, 2 * stride + tag_offset, 3)
        segments = {table: header, array: slots, begin: string(('WAA2_SLOT_BEGIN|' + session).encode()),
                    end: string(('WAA2_SLOT_END|' + session).encode()), body: string(raw)}
        def read(address, size, budget):
            if budget['bytes'] + size > budget['limit']:
                raise MemoryBridgeError('test budget reached')
            budget['bytes'] += size
            for base, data in segments.items():
                if base <= address and address + size <= base + len(data):
                    return bytes(data[address - base:address - base + size])
            return b''
        reader._read = Mock(side_effect=read)
        reader._query = Mock(return_value=Mock(BaseAddress=0x1000, RegionSize=0x10000,
                                              State=0x1000, Type=0x20000, Protect=0x04))
        frame = decode_envelope(raw)
        frame.update(address=body + payload_offset, region=(0x1000, 0x10000))
        budget = {'bytes': 0, 'limit': 1024 * 1024, 'deadline': float('inf')}
        return reader, frame, budget, segments

    def test_anchor_learns_offsets_and_reads_current_envelope_without_address_scan(self):
        for options in ({}, {'array_offset': 40, 'stride': 24, 'value_offset': 8, 'tag_offset': 0,
                            'payload_offset': 32, 'length_offset': 24}):
            reader, frame, budget, _ = self.anchor_reader(**options)
            with self.subTest(layout=options):
                layout = reader._learn_anchor(frame, budget)
                self.assertIsNotNone(layout)
                for key, expected in options.items():
                    if key != 'tag_offset':
                        self.assertEqual(layout[key], expected)
                reader.anchor = layout
                reader._candidate = Mock(wraps=reader._candidate)
                actual = reader.find('a' * 32, cache_only=True)
                self.assertEqual(actual['value']['seq'], 7)
                self.assertEqual(reader._candidate.call_count, 1)
                self.assertEqual(reader.last_stats['regions'], 0)

    def test_anchor_learning_rejects_ambiguous_array_offsets(self):
        reader, frame, budget, segments = self.anchor_reader()
        struct.pack_into('<Q', segments[0x1000], 32, 0x2000)
        self.assertIsNone(reader._learn_anchor(frame, budget))

    def test_anchor_accepts_verified_opaque_metadata_and_passive_read_returns_current_frame(self):
        reader, frame, budget, segments = self.anchor_reader(array_offset=32, stride=24,
            value_offset=0, tag_offset=8, payload_offset=32, length_offset=24)
        for index in range(4):
            segments[0x2000][index * 24 + 8:index * 24 + 24] = bytes([0x90 + index]) * 16
        reader.anchor = reader._learn_anchor(frame, budget)
        self.assertIsNotNone(reader.anchor)
        self.assertNotIn('tag_offset', reader.anchor)
        result = reader.find(cache_only=True)
        self.assertEqual(result['value']['seq'], 7)
        self.assertTrue(reader.last_stats['anchor'])

    def test_anchor_rejects_slot_pointer_change_and_inconsistent_sequence(self):
        reader, frame, budget, segments = self.anchor_reader()
        layout = reader._learn_anchor(frame, budget)
        struct.pack_into('<Q', segments[0x2000], 16, 0x3000)
        self.assertIsNone(reader._anchor_candidate(layout, budget))
        struct.pack_into('<Q', segments[0x2000], 16, 0x5000)
        struct.pack_into('<d', segments[0x2000], 32, 8.0)
        self.assertIsNone(reader._anchor_candidate(layout, budget))

    def test_anchor_rejects_publish_or_gc_between_first_and_last_slots(self):
        reader, frame, budget, _ = self.anchor_reader()
        layout = reader._learn_anchor(frame, budget)
        original = reader._private_read
        slots_reads = [0]
        def moving(address, size, reading_budget):
            result = original(address, size, reading_budget)
            if address == 0x2000:
                slots_reads[0] += 1
                if slots_reads[0] == 2:
                    return result[:-1] + bytes([result[-1] ^ 1])
            return result
        reader._private_read = moving
        self.assertIsNone(reader._anchor_candidate(layout, budget))

    def test_torn_anchor_does_not_fall_back_to_old_matching_string(self):
        reader, frame, budget, segments = self.anchor_reader()
        reader.anchor = reader._learn_anchor(frame, budget)
        struct.pack_into('<d', segments[0x2000], 32, 8.0)
        reader.addresses = [frame['address']]
        reader._candidate = Mock(wraps=reader._candidate)
        with self.assertRaises(MemoryBridgeError):
            reader.find('a' * 32, cache_only=True)
        self.assertEqual(reader._candidate.call_count, 1)

    def test_closed_or_unreadable_anchor_never_returns_cached_older_ready(self):
        for unreadable in (False, True):
            reader, frame, budget, _ = self.anchor_reader()
            reader.anchor = reader._learn_anchor(frame, budget)
            reader._candidate = Mock(return_value=frame)
            current = decode_envelope(self.frame(8, session='session-one'))
            current['value']['telemetry'].update(bootstrapNonce='a' * 32, uiBusy=True)
            current.update(address=0x6000, region=(0x1000, 0x10000))
            reader._anchor_candidate = Mock(return_value=None if unreadable else current)
            with self.subTest(unreadable=unreadable), self.assertRaises(MemoryBridgeError):
                reader.find(receiver_nonce='a' * 32, cache_only=True)
            reader._candidate.assert_not_called()

    def test_explicit_anchor_rebind_can_only_discover_another_session(self):
        reader, frame, budget, _ = self.anchor_reader()
        reader.anchor = reader._learn_anchor(frame, budget)
        reader._anchor_candidate = Mock(return_value=frame)
        old = decode_envelope(self.frame(8, receiver='b' * 32, session='session-one'))
        old.update(address=100, region=(100, 1000))
        new = decode_envelope(self.frame(1, receiver='b' * 32, session='new-session'))
        new['value']['telemetry']['anchor'] = {'format': 'WAA2_ANCHOR_4', 'slots': 4,
            'tableAddress': 'table: 0x00009000', 'beginMarker': 'WAA2_SLOT_BEGIN|new-session',
            'endMarker': 'WAA2_SLOT_END|new-session'}
        new.update(address=200, region=(100, 1000))
        reader.addresses = [100, 200]
        reader._candidate = lambda address, budget, challenge: {100: old, 200: new}[address]
        reader._learn_anchor = Mock(return_value=None)
        result = reader.find(receiver_nonce='b' * 32, rebind=True)
        self.assertEqual(result['value']['session'], 'new-session')

    def anchor_with_old_ready_copy(self):
        reader, frame, budget, segments = self.anchor_reader()
        token = 'c' * 32
        current = frame['value']
        current['telemetry'].update(bootstrapNonce=token, uiBusy=True)
        old = json.loads(json.dumps(current))
        old.update(seq=6)
        old['telemetry'].update(frameSeq=6, publishedAt=6, receiverNonce=token, receiverReady=True, uiBusy=False)
        for address, value in ((0x5000, current), (0x7000, old)):
            raw = self.frame(**value)
            data = bytearray(24) + raw
            struct.pack_into('<Q', data, 16, len(raw))
            segments[address] = data
        reader.addresses = [0x7000 + 24]
        return reader, token

    def test_first_learning_rechecks_current_anchor_instead_of_returning_old_ready(self):
        reader, token = self.anchor_with_old_ready_copy()
        with self.assertRaises(MemoryBridgeError):
            reader.find(receiver_nonce=token, require_anchor=True, cache_only=True)
        self.assertIsNotNone(reader.anchor)
        current = reader.find(discover=True, cache_only=True)
        self.assertEqual(current['value']['seq'], 7)
        self.assertFalse(current['value']['telemetry']['receiverReady'])
        self.assertTrue(current['value']['telemetry']['uiBusy'])

    def test_default_reader_cannot_resurrect_old_best_after_learning_rejects_current_state(self):
        reader, token = self.anchor_with_old_ready_copy()
        with self.assertRaises(MemoryBridgeError):
            reader.find(receiver_nonce=token, cache_only=True)
        self.assertIsNotNone(reader.anchor)

    def test_first_passive_learning_returns_current_frame_not_discovery_copy(self):
        reader, _ = self.anchor_with_old_ready_copy()
        current = reader.find(discover=True, cache_only=True)
        self.assertEqual(current['value']['seq'], 7)
        self.assertTrue(reader.last_stats['anchor'])

    def test_ready_requires_anchor_when_layout_cannot_be_learned(self):
        reader = self.reader()
        frame = decode_envelope(self.frame(receiver='a' * 32))
        frame.update(address=100, region=(100, 1000))
        reader._candidate = Mock(return_value=frame)
        with self.assertRaises(MemoryBridgeError):
            reader.find(receiver_nonce='a' * 32, require_anchor=True)

    def test_frame_requires_checksum_trailer_and_exact_challenge(self):
        frame = self.frame()
        self.assertEqual(decode_envelope(frame, 'a' * 32)['value']['items'][0]['name'], '铅瓶')
        self.assertIsNone(decode_envelope(frame, 'b' * 32))
        self.assertIsNone(decode_envelope(frame[:-1], 'a' * 32))
        self.assertIsNone(decode_envelope(frame.replace(b'"price":100', b'"price":101'), 'a' * 32))
        self.assertIsNone(decode_envelope(b'other program text'))

    def test_header_and_json_sequence_must_agree(self):
        frame = self.frame(2).replace(b'|2|', b'|3|')
        self.assertIsNone(decode_envelope(frame))

    def test_larger_old_sequence_cannot_beat_exact_new_receiver_nonce(self):
        reader = self.reader()
        old = decode_envelope(self.frame(999, receiver='b' * 32))
        fresh = decode_envelope(self.frame(2, receiver='a' * 32))
        for address, value in ((100, old), (200, fresh)):
            value.update(address=address, region=(100, 1000))
        reader._candidate = lambda address, budget, challenge: {100: old, 200: fresh}[address]
        result = reader.find(receiver_nonce='a' * 32)
        self.assertEqual(result['value']['seq'], 2)
        self.assertEqual(reader.addresses[0], 200)

    def test_exact_challenge_can_locate_new_session_without_stale_session_binding(self):
        reader = self.reader()
        frame = self.frame(1, challenge='b' * 32, session='new-session')
        fresh = decode_envelope(frame, 'b' * 32)
        fresh.update(address=200, region=(100, 1000))
        reader._candidate = lambda address, budget, challenge: fresh if address == 200 else None
        self.assertEqual(reader.find('b' * 32)['value']['session'], 'new-session')

    def test_fresh_receiver_tokens_do_not_accumulate_lifetime_history(self):
        reader = self.reader()
        for sequence in range(1, 50):
            nonce = f'{sequence:032x}'
            frame = decode_envelope(self.frame(sequence, receiver=nonce))
            frame.update(address=100, region=(100, 1000))
            reader._candidate = lambda address, budget, challenge, frame=frame: frame
            self.assertEqual(reader.find(receiver_nonce=nonce)['value']['telemetry']['receiverNonce'], nonce)
        self.assertFalse(hasattr(reader, 'seen_receivers'))
        self.assertLessEqual(len(reader.addresses), 12)
        self.assertLessEqual(len(reader.regions), 4)

    def test_double_read_rejects_mutation_after_valid_first_copy(self):
        reader = self.reader()
        data = self.frame()
        info = Mock(BaseAddress=100, RegionSize=len(data) + 1000, State=0x1000, Type=0x20000, Protect=0x04)
        reader._query = Mock(return_value=info)
        reader._read = Mock(side_effect=[data[:512], data, data[:-1] + b'X'])
        self.assertIsNone(reader._candidate(100, {}, 'a' * 32))
        self.assertEqual(reader._read.call_count, 3)

    def test_non_private_or_guard_pages_are_not_read(self):
        reader = self.reader()
        reader._read = Mock()
        for memory_type, protect in ((0x1000000, 0x04), (0x20000, 0x104), (0x20000, 0x01)):
            reader._query = Mock(return_value=Mock(State=0x1000, Type=memory_type, Protect=protect))
            self.assertIsNone(reader._candidate(100, {}, None))
        reader._read.assert_not_called()

    def test_read_budget_and_stop_are_checked_before_native_read(self):
        reader = self.reader()
        reader.kernel32 = Mock()
        with self.assertRaises(MemoryBridgeError):
            reader._read(100, 100, {'deadline': 0, 'bytes': 0, 'limit': 1000})
        reader.check_stop.side_effect = InputStopped('F12')
        with self.assertRaises(InputStopped):
            reader._read(100, 100, {'deadline': 0, 'bytes': 0, 'limit': 1000})
        reader.kernel32.ReadProcessMemory.assert_not_called()

    def test_non_object_cache_is_ignored_without_native_read(self):
        reader = self.reader()
        reader.cache_path = Mock()
        reader.cache_path.exists.return_value = True
        reader.cache_path.stat.return_value.st_size = 2
        reader.cache_path.read_text.return_value = '[]'
        reader._load_cache()
        self.assertEqual(reader.addresses, [100, 200])

    def test_cache_poll_merges_neighborhoods_without_walking_process_or_whole_region(self):
        reader = self.reader()
        mib = 1024**2
        reader.addresses = [3 * mib, 3 * mib + mib // 2]
        reader.regions = [(mib, 128 * mib)]
        reader._candidate = Mock(return_value=None)
        reader._query = Mock(return_value=Mock(BaseAddress=mib, RegionSize=128 * mib,
                                               State=0x1000, Type=0x20000, Protect=0x04))
        reader._read = Mock(return_value=b'')
        with self.assertRaises(MemoryBridgeError):
            reader.find(receiver_nonce='a' * 32, cache_only=True)
        self.assertEqual(reader._read.call_count, 3)
        self.assertEqual(sum(call.args[1] for call in reader._read.call_args_list), 5 * mib // 2)
        self.assertTrue(all(call.args[0] != 0 for call in reader._query.call_args_list))
        self.assertEqual(reader.last_stats['regions'], 1)

    def test_receiver_close_requires_same_bootstrap_and_newer_publication(self):
        reader = self.reader()
        reader.addresses = [100, 200, 300]
        baseline = decode_envelope(self.frame(2, receiver='a' * 32))
        frames = {}
        for address, seq, token in ((100, 999, 'b' * 32), (200, 1, 'a' * 32), (300, 3, 'a' * 32)):
            frame = decode_envelope(self.frame(seq))
            frame['value']['telemetry']['bootstrapNonce'] = token
            frame.update(address=address, region=(100, 1000))
            frames[address] = frame
        reader._candidate = lambda address, budget, challenge: frames[address]
        result = reader.find(bootstrap_nonce='a' * 32, minimum=baseline, closed=True)
        self.assertEqual(result['value']['seq'], 3)


class RuleNameTests(unittest.TestCase):
    def test_names_come_from_game_and_placeholder_is_not_cached(self):
        app = object.__new__(App)
        app.item_names = {}
        app.rules = list(Config().rules)
        app.table = Mock()
        app.refresh_rules = Mock()
        app.table.exists.return_value = True
        app.names_path = Mock()
        app.names_path.name = "names.json"
        app.status = Mock()
        with patch('wow_auction.ui.app_ui.os.replace'):
            app.update_names([{'id': 3372, 'name': '物品 3372'}, {'id': 3371, 'name': '空瓶'}])
        self.assertEqual(app.item_names, {3371: '空瓶'})
        app.table.delete.assert_not_called()
        self.assertEqual(Config().rules[0].wire(), '3372,0,1,1,46,100,5,5,0,0,1,1,1,1,2,50,1,0,0,24')


class F12ListenerTests(unittest.TestCase):
    def listener(self):
        listener = object.__new__(F12Listener)
        listener.stop = threading.Event()
        listener.latched = threading.Event()
        listener.state_lock = threading.Lock()
        listener.generation = 0
        listener.ready = threading.Event()
        listener.closing = threading.Event()
        listener.error = ""
        listener.hook = 123
        listener.thread_id = 42
        listener.thread = Mock()
        listener.thread.is_alive.return_value = True
        listener.user32 = Mock()
        listener.user32.CallNextHookEx.return_value = 77
        listener.kernel32 = Mock()
        listener.callback = Mock()
        return listener

    def test_short_press_and_release_stays_latched_without_polling(self):
        listener = self.listener()
        key = KBDLLHOOKSTRUCT(vkCode=VK_F12)
        pointer = ctypes.addressof(key)
        self.assertEqual(listener._callback(0, 0x0100, pointer), 77)
        self.assertEqual(listener._callback(0, 0x0101, pointer), 77)
        self.assertTrue(listener.stop.is_set())
        listener.stop.clear()  # A worker's loop cannot erase the key-down latch.
        self.assertTrue(listener.pressed())
        bridge = object.__new__(WindowsBridge)
        bridge.emergency, bridge.stop = listener, listener.stop
        bridge._closed = False
        with self.assertRaisesRegex(InputStopped, "F12"):
            bridge._check_stop()
        self.assertEqual(listener.user32.CallNextHookEx.call_count, 2)

    def test_other_keys_keyup_and_negative_code_always_pass_through(self):
        listener = self.listener()
        other = KBDLLHOOKSTRUCT(vkCode=0x41)
        f12 = KBDLLHOOKSTRUCT(vkCode=VK_F12)
        for code, message, pointer in ((0, 0x0100, ctypes.addressof(other)),
                                       (0, 0x0104, ctypes.addressof(other)),
                                       (0, 0x0101, ctypes.addressof(f12)), (-1, 0x0100, 0)):
            self.assertEqual(listener._callback(code, message, pointer), 77)
        self.assertFalse(listener.latched.is_set())
        self.assertFalse(listener.stop.is_set())
        self.assertEqual(listener.user32.CallNextHookEx.call_count, 4)

    def test_explicit_reset_allows_a_second_independent_f12_press(self):
        listener = self.listener()
        key = KBDLLHOOKSTRUCT(vkCode=VK_F12)
        listener._callback(0, 0x0100, ctypes.addressof(key))
        listener.begin_request(listener.request_token(), resume=True)
        self.assertFalse(listener.pressed())
        listener._callback(0, 0x0104, ctypes.addressof(key))
        self.assertTrue(listener.pressed())
        self.assertTrue(listener.stop.is_set())

    def test_listener_failure_prevents_reset_or_input(self):
        listener = self.listener()
        listener.thread.is_alive.return_value = False
        with self.assertRaises(BridgeError):
            listener.begin_request(0, resume=True)
        self.assertTrue(listener.stop.is_set())

    def test_message_loop_unhooks_on_normal_quit(self):
        listener = self.listener()
        listener.hook = None
        listener.user32.SetWindowsHookExW.return_value = 123
        def quit_message(*_):
            listener.closing.set()
            return 0
        listener.user32.GetMessageW.side_effect = quit_message
        listener._run()
        listener.user32.UnhookWindowsHookEx.assert_called_once_with(123)
        self.assertIsNone(listener.hook)
        self.assertTrue(listener.ready.is_set())
        self.assertEqual(listener.error, "")

    def test_hook_install_failure_fails_closed(self):
        listener = self.listener()
        listener.hook = None
        listener.user32.SetWindowsHookExW.return_value = None
        listener._run()
        self.assertTrue(listener.ready.is_set())
        self.assertTrue(listener.stop.is_set())
        self.assertIn("F12", listener.error)
        listener.user32.UnhookWindowsHookEx.assert_not_called()

    def test_close_posts_quit_and_waits_for_listener(self):
        listener = self.listener()
        listener.thread.is_alive.side_effect = [True, False]
        listener.close()
        listener.user32.PostThreadMessageW.assert_called_once_with(42, F12Listener.WM_QUIT, 0, 0)
        listener.thread.join.assert_called_once_with(timeout=3)
        self.assertTrue(listener.closing.is_set())

    def test_driver_finally_closes_bridge_after_unexpected_exception(self):
        driver = object.__new__(Driver)
        driver._run_loop = Mock(side_effect=RuntimeError("test"))
        driver._cancel_queued = Mock()
        driver.bridge = Mock()
        driver.stop = threading.Event()
        driver.emergency = Mock()
        driver._failure = Mock()
        with self.assertRaises(RuntimeError):
            driver._run()
        driver.bridge.close.assert_called_once_with()
        driver.emergency.close.assert_called_once_with()
        self.assertFalse(driver.active)

    def test_invalid_ledger_releases_journal_before_starting_listener(self):
        journal = Mock()
        with patch('wow_auction.desktop.Journal', return_value=journal), \
             patch('wow_auction.desktop.Ledger', side_effect=ValidationError("invalid ledger")), \
             patch('wow_auction.desktop.F12Listener') as listener:
            with self.assertRaisesRegex(ValidationError, "invalid ledger"):
                Driver(Config(), Path("unused"), queue.Queue())
        journal.close.assert_called_once_with()
        listener.assert_not_called()

    def test_cli_exception_closes_listener_bridge_and_mutex_without_input(self):
        bridge, lock, client = Mock(), Mock(), Mock()
        client.snapshot.side_effect = InputStopped("F12 紧急停止已锁存")
        output = io.StringIO()
        with patch('wow_auction.desktop.load_config', return_value=Config(game_exe="test-only")), \
             patch('wow_auction.desktop.resolve_game_exe', return_value="test-only"), \
             patch('wow_auction.desktop.ControllerLock', return_value=lock), patch('wow_auction.desktop.WindowsBridge', return_value=bridge), \
             patch('wow_auction.desktop.Ledger'), patch('wow_auction.desktop.Journal'), patch('wow_auction.desktop.ProtocolClient', return_value=client), \
             contextlib.redirect_stdout(output):
            result = main(["--probe"])
        self.assertEqual(result, 1)
        self.assertIn("F12", output.getvalue())
        bridge.close.assert_called_once_with()
        lock.close.assert_called_once_with()

    def test_f12_reason_survives_background_read_interruption(self):
        bridge = object.__new__(WindowsBridge)
        bridge._last_frame = None
        bridge._check_stop = Mock(side_effect=InputStopped("F12 紧急停止已锁存"))
        bridge.send_command = Mock()
        with self.assertRaisesRegex(InputStopped, "F12"):
            bridge.read_snapshot()
        bridge.send_command.assert_not_called()

    def test_driver_failure_records_f12_even_if_cleanup_error_wins(self):
        driver = object.__new__(Driver)
        driver.stop = threading.Event()
        driver.failed = threading.Event()
        driver.interrupted = threading.Event()
        driver.bridge = Mock()
        driver.emergency = Mock()
        driver.emergency.pressed.return_value = True
        driver.notify = Mock()
        driver.journal = Mock()
        driver._cancel_queued = Mock()
        driver._failure(BridgeError("clipboard restore interrupted"))
        self.assertIn("F12", driver.failure_message)
        self.assertTrue(driver.interrupted.is_set())
        self.assertFalse(driver.active)

    def test_f12_after_request_submission_rejects_old_job_without_clearing_latch(self):
        listener = self.listener()
        token = listener.request_token()
        key = KBDLLHOOKSTRUCT(vkCode=VK_F12)
        listener._callback(0, 0x0100, ctypes.addressof(key))
        driver = object.__new__(Driver)
        driver.emergency = listener
        driver.active, driver.active_generation, driver.stop = True, token, listener.stop
        driver._ensure_bridge = Mock()
        with self.assertRaisesRegex(InputStopped, "旧请求"):
            driver._job("old-request", "SCAN", None, token, True)
        self.assertTrue(listener.pressed())
        self.assertTrue(listener.stop.is_set())
        driver._ensure_bridge.assert_not_called()

    def test_new_f12_between_health_check_and_atomic_resume_is_not_lost(self):
        listener = self.listener()
        token = listener.request_token()
        key = KBDLLHOOKSTRUCT(vkCode=VK_F12)
        original_pressed = listener.pressed
        def concurrent_press():
            result = original_pressed()
            listener._callback(0, 0x0100, ctypes.addressof(key))
            return result
        with patch.object(listener, "pressed", side_effect=concurrent_press), self.assertRaises(InputStopped):
            listener.begin_request(token, resume=True)
        self.assertTrue(listener.latched.is_set())
        self.assertTrue(listener.stop.is_set())

    def test_automatic_pause_cannot_clear_even_current_generation_f12(self):
        listener = self.listener()
        key = KBDLLHOOKSTRUCT(vkCode=VK_F12)
        listener._callback(0, 0x0100, ctypes.addressof(key))
        token = listener.request_token()
        with self.assertRaisesRegex(InputStopped, "自动收尾"):
            listener.begin_request(token, resume=False)
        self.assertTrue(listener.pressed())

    def test_shared_bridge_close_leaves_driver_listener_alive(self):
        bridge = object.__new__(WindowsBridge)
        bridge._owns_emergency = False
        bridge._reader = None
        bridge.emergency = Mock()
        bridge.stop = threading.Event()
        bridge.close()
        bridge.emergency.close.assert_not_called()
        self.assertFalse(bridge.stop.is_set())
        with self.assertRaisesRegex(InputStopped, "已关闭"):
            bridge._check_stop()


class FiniteRunTests(unittest.TestCase):
    class Clock:
        def __init__(self):
            self.now = 0.0
            self.on_sleep = lambda: None

        def monotonic(self):
            return self.now

        def sleep(self, amount):
            self.now += amount
            self.on_sleep()

    class TransportDriver:
        def __init__(self, config, directory, notices, foreground_wait=30):
            self.notices = notices
            self.active = False
            self.failed = threading.Event()
            self.interrupted = threading.Event()
            self.failure_message = ""
            self.request_results = queue.Queue()
            self.ledger = MemoryLedger()
            self.closed = False
            self.calls = []
            self.resume_flags = []
            self.thread = Mock()
            self.thread.is_alive.side_effect = lambda: not self.closed

        def submit(self, operation, config=None, *, resume=True):
            self.calls.append(operation)
            self.resume_flags.append(resume)
            self.active = operation == "START"
            if operation == "START":
                value = snapshot(1, running=True)
            else:
                value = snapshot(2, spent=19, buyCount=1,
                                 events=[{"seq": 1, "type": "buy_confirmed", "item": 3371,
                                          "qty": 1, "price": 19, "message": "confirmed"}])
            self.notices.put(("snapshot", value))
            request = str(len(self.calls))
            self.request_results.put({"request": request, "operation": operation, "ok": True, "snapshot": value})
            return request

        def close(self):
            self.closed = True
            self.active = False

    def test_finite_run_confirms_pause_and_reports_confirmed_results(self):
        clock, outputs, created = self.Clock(), [], []
        def create(*args, **kwargs):
            driver = self.TransportDriver(*args, **kwargs)
            created.append(driver)
            return driver
        moved = False
        def on_sleep():
            nonlocal moved
            if clock.now >= 15 and not moved:
                moved = True
                created[0].notices.put(("event", {"type": "movement_sent", "key": "space"}))
        clock.on_sleep = on_sleep
        with patch('wow_auction.desktop.Driver', side_effect=create), patch('wow_auction.desktop.time.monotonic', clock.monotonic), patch('wow_auction.desktop.time.sleep', clock.sleep):
            result = run_limited(Config(), Path("unused"), 30, emit=outputs.append)
        self.assertEqual(result, 0)
        self.assertEqual(created[0].calls, ["START", "PAUSE"])
        self.assertEqual(created[0].resume_flags, [True, False])
        self.assertTrue(created[0].closed)
        report = outputs[-1]
        self.assertEqual(report["type"], "result")
        self.assertTrue(report["pause_confirmed"])
        self.assertEqual(report["spent_delta"], 19)
        self.assertEqual(report["confirmed_this_run"]["bought"], 1)
        self.assertEqual(report["movement_count"], 1)
        self.assertEqual(report["elapsed"], 30)

    def test_finite_run_failure_exits_nonzero_without_further_input(self):
        clock, outputs, created = self.Clock(), [], []
        def create(*args, **kwargs):
            driver = self.TransportDriver(*args, **kwargs)
            created.append(driver)
            return driver
        def on_sleep():
            if clock.now >= 5:
                created[0].failure_message = "lost foreground"
                created[0].failed.set()
        clock.on_sleep = on_sleep
        with patch('wow_auction.desktop.Driver', side_effect=create), patch('wow_auction.desktop.time.monotonic', clock.monotonic), patch('wow_auction.desktop.time.sleep', clock.sleep):
            result = run_limited(Config(), Path("unused"), 30, emit=outputs.append)
        self.assertEqual(result, 1)
        self.assertEqual(created[0].calls, ["START"])
        self.assertFalse(outputs[-1]["pause_confirmed"])
        self.assertEqual(outputs[-1]["error"], "lost foreground")
        self.assertTrue(created[0].closed)

    def test_duration_bounds_rejected_before_constructing_driver(self):
        with patch('wow_auction.desktop.Driver') as constructor:
            for seconds in (0, 29, 3601, True):
                with self.assertRaises(ValidationError):
                    run_limited(Config(), Path("unused"), seconds)
        constructor.assert_not_called()

    def test_prepared_quote_is_scheduled_without_two_second_idle(self):
        driver = object.__new__(Driver)
        driver.config = Config()
        driver._run_id = "fixture-run"
        driver.active, driver.waiting_ah = True, False
        driver.emergency = F12ListenerTests().listener()
        driver.stop, driver.shutdown = driver.emergency.stop, threading.Event()
        driver.active_generation = driver.emergency.generation
        driver.bridge = Mock(spec=["assert_ready", "jump"])
        driver.client = Mock()
        driver.ledger = MemoryLedger()
        driver.wait_since = driver.scan_since = None
        driver.client.snapshot.return_value = snapshot(1, running=True, phase="ready", pending="buy")
        driver.client.step.return_value = snapshot(2, running=True, phase="ready", pending="confirm", actionId="2",
                                                  lastResult={"actionId": "1", "status": "prepared"})
        with patch('wow_auction.desktop.time.monotonic', return_value=100):
            driver._poll()
        self.assertAlmostEqual(driver.next_poll, 100.05)
        driver.client.step.assert_called_once()

    def test_normal_end_stops_addon_without_waiting_to_submit_more_actions(self):
        from tests.test_hot_update import driver as make_driver
        driver = make_driver()
        driver.client.stop_automation.return_value = snapshot(2)
        with patch('wow_auction.desktop.time.monotonic', return_value=100):
            result = driver._job("request", "PAUSE", None, 0, False)
        driver.client.stop_automation.assert_called_once_with("request", "")
        driver.client.snapshot.assert_not_called()
        driver.client.command.assert_not_called()
        self.assertFalse(result["running"])
        self.assertFalse(driver.active)
        self.assertTrue(driver.stop.is_set())
        self.assertTrue(driver._game_stop["confirmed"])



if __name__ == "__main__":
    unittest.main()
