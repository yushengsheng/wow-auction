"""Passive telemetry and input ownership regressions; never access a game process."""
import unittest
import json
import queue
import copy
from unittest.mock import Mock, patch

from desktop import ProtocolClient, ValidationError, parse_snapshot
import test_desktop
from test_desktop import snapshot
from memory_bridge import MemoryBridgeError, MemoryFramePending
import test_market_lua
from test_hot_update import config, driver, ready
from winbridge import BridgeError, BridgeTimeout, InputBusy, SnapshotUnavailable


def frame(seq=1, **telemetry):
    return {"value": snapshot(seq, running=True, telemetry={**snapshot()["telemetry"], **telemetry}),
            "published": float(seq), "text": "fixture"}


class PassiveTransportTests(unittest.TestCase):
    def bridge(self):
        bridge = test_desktop.BridgeBoundaryTests().bridge()
        bridge._reader.anchor = {"session": "test-session"}
        bridge._last_frame = frame()
        bridge._read_totals = None
        return bridge

    def test_connected_snapshot_reads_new_anchor_without_challenge_or_keyboard(self):
        bridge = self.bridge()
        before = bridge._last_frame
        bridge._wait_frame = Mock(return_value=frame(2, uiBusy=True))
        bridge.send_command, bridge._update_keys = Mock(), Mock()
        self.assertEqual(bridge.read_snapshot(), "fixture")
        bridge._wait_frame.assert_called_once_with(minimum=before, require_anchor=True, timeout=2.4)
        bridge.send_command.assert_not_called()
        bridge._post.assert_not_called()
        self.assertEqual(bridge._last_frame["value"]["seq"], 2)

    def test_passive_timeout_can_fail_recovery_without_sending_input(self):
        bridge = self.bridge()
        before = bridge._last_frame
        bridge._wait_frame = Mock(side_effect=BridgeTimeout("fixture no new publication"))
        bridge._recover_frame = Mock(side_effect=SnapshotUnavailable("bounded recovery failed"))
        bridge.send_command = Mock()
        with self.assertRaises(SnapshotUnavailable):
            bridge.read_snapshot()
        self.assertIs(bridge._last_frame, before)
        bridge._recover_frame.assert_called_once_with((before['value']['session'],))
        bridge.send_command.assert_not_called()
        bridge._post.assert_not_called()

    def test_strict_anchor_rejects_same_sequence_without_heap_fallback(self):
        reader, current, budget, _ = test_desktop.MemoryEnvelopeTests().anchor_reader()
        reader.anchor = reader._learn_anchor(current, budget)
        with self.assertRaises(MemoryBridgeError):
            reader.find(require_anchor=True, minimum=current, cache_only=True)
        self.assertEqual(reader.last_stats["regions"], 0)

    def test_invalid_live_anchor_defers_to_explicit_passive_recovery_without_input(self):
        bridge = self.bridge()
        reader, current, budget, _ = test_desktop.MemoryEnvelopeTests().anchor_reader()
        reader.anchor = reader._learn_anchor(current, budget)
        reader._anchor_candidate = Mock(return_value=None)
        reader._candidate = Mock(side_effect=AssertionError('heap fallback forbidden'))
        bridge._reader, bridge._last_frame = reader, current
        bridge._recover_frame = Mock(side_effect=SnapshotUnavailable("bounded recovery failed"))
        bridge.send_command = Mock()
        with self.assertRaises(SnapshotUnavailable):
            bridge.read_snapshot()
        reader._anchor_candidate.assert_called_once()
        bridge._recover_frame.assert_called_once_with()
        reader._candidate.assert_not_called()
        bridge.send_command.assert_not_called()
        bridge._post.assert_not_called()
        self.assertIs(bridge._last_frame, current)
        self.assertEqual(bridge.last_read_stats['status'], 'anchor_unavailable')
        self.assertEqual(bridge.last_read_stats['regions'], 0)

    def test_valid_anchor_waits_for_new_sequence_or_exact_nonce(self):
        for nonce in (None, 'b' * 32):
            with self.subTest(nonce=nonce):
                bridge = self.bridge()
                reader, current, budget, _ = test_desktop.MemoryEnvelopeTests().anchor_reader()
                reader.anchor = reader._learn_anchor(current, budget)
                newer = copy.deepcopy(current)
                newer['value']['seq'] += 1
                newer['published'] += 1
                if nonce:
                    newer['value']['telemetry']['receiverNonce'] = nonce
                reader._anchor_candidate = Mock(side_effect=[current, newer])
                reader._candidate = Mock(side_effect=AssertionError('heap fallback forbidden'))
                bridge._reader, bridge._last_frame = reader, current
                bridge._read_totals = {'bytes': 0, 'regions': 0, 'cached': True, 'anchor': False}
                match = {'receiver_nonce': nonce} if nonce else {'minimum': current}
                result = bridge._wait_frame(require_anchor=True, **match)
                self.assertIs(result, newer)
                self.assertEqual(reader._anchor_candidate.call_count, 2)
                self.assertEqual(bridge._read_totals['pending_frames'], 1)
                reader._candidate.assert_not_called()
                bridge._post.assert_not_called()

    def test_pending_publication_does_not_fail_fast_even_with_stale_status(self):
        bridge = self.bridge()
        pending = BridgeError('publication in progress')
        pending.__cause__ = MemoryFramePending('torn publication')
        bridge.last_read_stats = {'status': 'anchor_unavailable'}
        bridge._find = Mock(side_effect=[pending, frame(2)])
        self.assertEqual(bridge._wait_frame(require_anchor=True)['value']['seq'], 2)
        self.assertEqual(bridge._find.call_count, 2)

    def test_cold_discovery_keeps_bounded_wait_for_initial_anchor(self):
        bridge = self.bridge()
        bridge._last_frame = None
        unavailable = BridgeError('initial discovery')
        unavailable.__cause__ = MemoryBridgeError('anchor not yet established')
        bridge.last_read_stats = {'status': 'anchor_unavailable'}
        bridge._find = Mock(side_effect=[unavailable, frame(2)])
        self.assertEqual(bridge._wait_frame(require_anchor=True)['value']['seq'], 2)
        self.assertEqual(bridge._find.call_count, 2)

    def test_post_character_anchor_loss_remains_submitted_in_protocol_client(self):
        bridge = self.bridge()
        nonce = 'a' * 32
        ready_frame = frame(2, receiverNonce=nonce, bootstrapNonce=nonce, receiverReady=True,
                            uiBusy=False, receiverRemaining=2.9)
        bridge._input_available, bridge._burst = Mock(), Mock()
        def memory_read(*args, **kwargs):
            if bridge._reader.find.call_count == 1:
                bridge._reader.last_stats = {'status': 'ok'}
                return ready_frame
            bridge._reader.last_stats = {'status': 'anchor_unavailable'}
            raise MemoryBridgeError('anchor lost after command characters')
        bridge._reader.find.side_effect = memory_read
        bridge.read_snapshot = Mock(return_value=json.dumps(snapshot()))
        client = ProtocolClient(bridge)
        with patch('winbridge.uuid.uuid4', return_value=Mock(hex=nonce)), self.assertRaises(BridgeError) as error:
            client.command('START', request_id='original-start')
        self.assertNotIsInstance(error.exception, SnapshotUnavailable)
        self.assertTrue(bridge.last_command_submission['submitted'])
        self.assertTrue(client.last_command['submitted'])
        self.assertEqual(bridge._burst.call_count, 2)
        self.assertTrue(any(message == bridge.WM_CHAR for message, _, _ in bridge._burst.call_args.args[0]))
        self.assertEqual(bridge._reader.find.call_count, 2)
        self.assertTrue(bridge._reader.find.call_args.kwargs['require_anchor'])

    def test_user_focus_or_manual_query_prevents_every_kind_of_input(self):
        for flag in ("uiBusy", "manualBusy"):
            for operation in ("command", "action", "jump"):
                with self.subTest(flag=flag, operation=operation):
                    bridge = self.bridge()
                    bridge._find = Mock(return_value=frame(2, **{flag: True}))
                    bridge._burst = Mock()
                    with self.assertRaises(InputBusy):
                        if operation == "command":
                            bridge.send_command("WAA1|req|SCAN")
                        else:
                            getattr(bridge, operation)()
                    bridge._burst.assert_not_called()

    def test_rejected_bootstrap_on_live_anchor_does_not_scan_other_sessions(self):
        bridge = self.bridge()
        bridge._input_available = Mock(side_effect=[None, InputBusy("user took focus")])
        bridge._wait_frame = Mock(side_effect=BridgeTimeout("no nonce"))
        bridge._find, bridge._burst = Mock(), Mock()
        with self.assertRaises(InputBusy):
            bridge.send_command("WAA1|req|ARM|3")
        bridge._find.assert_not_called()
        self.assertEqual(bridge._burst.call_count, 1)
        self.assertFalse(any(message == bridge.WM_CHAR for message, _, _ in bridge._burst.call_args.args[0]))

    def test_input_probe_rejects_rollback_or_session_change(self):
        for changed in (frame(0), frame(2)):
            bridge = self.bridge()
            if changed["value"]["seq"] == 2:
                changed["value"]["session"] = "another-session"
            bridge._find = Mock(return_value=changed)
            bridge._burst = Mock()
            with self.assertRaises(BridgeError):
                bridge.action()
            bridge._burst.assert_not_called()

    def test_unreleased_receiver_never_allows_another_bootstrap_or_action(self):
        for state in ({"receiverReady": True}, {"receiverNonce": "old"}, {"bootstrapActive": True}):
            bridge = self.bridge()
            bridge._find = Mock(return_value=frame(2, **state))
            bridge._burst = Mock()
            with self.assertRaises(InputBusy):
                bridge.send_command("WAA1|req|ARM|3")
            bridge._burst.assert_not_called()


class ManualYieldDriverTests(unittest.TestCase):
    def test_config_update_yields_to_focus_race_then_applies_after_release(self):
        from test_desktop import FakeBridge
        run = driver()
        changed = config(44)
        run.update_config(changed)
        def applied(bridge):
            request = bridge.commands[-1].split("|")[1]
            return snapshot(5, running=True, ack=request, configAck=request, configRevision=2)
        bridge = FakeBridge([snapshot(1, running=True),
            snapshot(2, running=True, telemetry={**snapshot()["telemetry"], "uiBusy": True}),
            snapshot(3, running=True), snapshot(4, running=True), applied])
        bridge.assert_ready = Mock()
        run.bridge, run.client = bridge, ProtocolClient(bridge, ledger=run.ledger)
        with self.assertRaises(InputBusy) as busy:
            run._poll()
        self.assertTrue(run._defer_input(busy.exception, run.active_generation))
        self.assertTrue(run.active and run.waiting_ui and run.updating)
        self.assertNotEqual(run.config, changed)
        self.assertFalse(bridge.commands)
        run._poll()
        self.assertEqual(run.config, changed)
        self.assertFalse(run.waiting_ui or run.updating)
        self.assertEqual([command.split("|")[2] for command in bridge.commands], ["CONFIG"])
        self.assertEqual(bridge.actions, 0)

    def test_scanning_with_long_lived_focus_does_not_consume_scan_timeout(self):
        run = driver()
        run.scan_since = 1
        run.client.snapshot.return_value = snapshot(running=True, phase="scanning",
            telemetry={**snapshot()["telemetry"], "uiBusy": True})
        for now in (100, 1000000):
            with patch("desktop.time.monotonic", return_value=now):
                run._poll()
            self.assertTrue(run.active and run.waiting_ui)
            self.assertIsNone(run.scan_since)
        run.client.snapshot.return_value = snapshot(3, running=True, phase="scanning")
        with patch("desktop.time.monotonic", return_value=1000001):
            run._poll()
        self.assertEqual(run.scan_since, 1000001)
        self.assertFalse(run.waiting_ui)
        run.client.command.assert_not_called()

    def test_late_arm_cancelled_by_manual_search_yields_without_a_trade_key(self):
        from test_desktop import FakeBridge
        for phase in ("idle", "scanning"):
            run = driver()
            def withdrawn(bridge):
                return snapshot(4, running=True, phase=phase, ack=bridge.commands[-1].split("|")[1],
                    lastResult={"actionId": "3", "status": "not_sent"},
                    telemetry={**snapshot()["telemetry"], "manualBusy": True})
            bridge = FakeBridge([ready(1), ready(2), ready(3), withdrawn])
            bridge.assert_ready = Mock()
            run.bridge, run.client = bridge, ProtocolClient(bridge, ledger=run.ledger)
            run._poll()
            self.assertTrue(run.active and run.waiting_ui)
            self.assertIsNone(run.ledger.state["pending"])
            self.assertEqual(bridge.actions, 0)
            self.assertEqual(len(bridge.commands), 1)

    def test_explicit_start_resets_transient_read_failure_budget(self):
        run = driver()
        run.pause()
        run._read_failures = 3
        run.client.command.return_value = snapshot(2, running=True)
        run._job("start", "START", run.config, run.emergency.request_token(), True)
        self.assertTrue(run.active)
        self.assertEqual(run._read_failures, 0)

    def test_worker_recovers_read_failure_and_manual_pause_without_restarting_run(self):
        run = driver()
        busy = snapshot(2, running=True, telemetry={**snapshot()["telemetry"], "manualBusy": True})
        open_frame = snapshot(3, running=True)
        frames = iter([SnapshotUnavailable("fixture transient read"), busy, open_frame])
        def read():
            value = next(frames)
            if isinstance(value, Exception):
                raise value
            run.client.last_snapshot = value
            return value
        run.client.snapshot.side_effect = read
        run.jobs.get = Mock(side_effect=queue.Empty)
        now, polls = [0], [0]
        original = run._poll
        def poll():
            polls[0] += 1
            try:
                original()
            finally:
                if polls[0] == 3:
                    run.shutdown.set()
        run._poll = poll
        def clock():
            now[0] += 3
            return now[0]
        with patch("desktop.time.monotonic", side_effect=clock):
            run._run_loop()
        self.assertEqual(polls[0], 3)
        self.assertFalse(run.failed.is_set())
        self.assertFalse(run.waiting_ui)
        self.assertTrue(run.active)
        run.client.command.assert_not_called()
        run.bridge.action.assert_not_called()

    def test_run_counters_are_whitelisted_without_replacing_historical_totals(self):
        raw = snapshot(spent=137, buyCount=9, runId="fresh-run", runSpent=0, runBuyCount=0)
        raw["items"][0].update(bought=9, runBought=0)
        value = parse_snapshot(json.dumps(raw))
        self.assertEqual((value["spent"], value["buyCount"], value["runSpent"], value["runBuyCount"]), (137, 9, 0, 0))
        self.assertEqual(value["runId"], "fresh-run")
        self.assertEqual((value["items"][0]["bought"], value["items"][0]["runBought"]), (9, 0))
        for key in ("runSpent", "runBuyCount"):
            with self.subTest(key=key), self.assertRaises(ValidationError):
                parse_snapshot(json.dumps({**raw, key: True}))
        raw["items"][0]["runBought"] = -1
        with self.assertRaises(ValidationError):
            parse_snapshot(json.dumps(raw))

    def test_manual_busy_waits_without_timeout_and_fresh_release_resumes(self):
        for flag in ("uiBusy", "manualBusy"):
            with self.subTest(flag=flag):
                run = driver()
                run.client.snapshot.return_value = snapshot(running=True, phase="wait",
                    telemetry={**snapshot()["telemetry"], flag: True})
                run.wait_since = run.scan_since = 1
                for now in (100, 1000000):
                    with patch("desktop.time.monotonic", return_value=now):
                        run._poll()
                    self.assertTrue(run.active and run.waiting_ui)
                    self.assertEqual(run.next_poll, now + 2)
                run.client.step.assert_not_called()
                run.bridge.jump.assert_not_called()
                run.client.snapshot.return_value = snapshot(3, running=True, phase="scanning")
                run._poll()
                self.assertTrue(run.active)
                self.assertFalse(run.waiting_ui)

    def test_manual_yield_rejects_unresolved_or_unknown_trade(self):
        for condition in ("ledger", "unknown", "transaction"):
            run = driver()
            if condition == "ledger":
                run.ledger.prepare(ready())
            changes = {condition: True} if condition != "ledger" else {}
            run.client.snapshot.return_value = snapshot(running=True, phase="wait",
                telemetry={**snapshot()["telemetry"], "uiBusy": True}, **changes)
            run._poll()
            self.assertTrue(run.waiting_ui and run.active and run.recovering)
            run.client.command.assert_not_called()
            run.client.step.assert_not_called()

    def test_stop_cancels_manual_wait_and_stale_generation_cannot_restore_it(self):
        run = driver()
        run.waiting_ui = True
        previous = run.active_generation
        run.pause()
        self.assertFalse(run.active or run.waiting_ui)
        self.assertFalse(run._defer_input(InputBusy("user busy"), previous))
        run._poll()
        run.client.snapshot.assert_not_called()

    def test_passive_read_failures_are_bounded_and_do_not_reset_on_partial_success(self):
        run = driver()
        for expected in (True, True, True, True):
            self.assertEqual(run._defer_input(SnapshotUnavailable("no new frame"), 0), expected)
        run.client.snapshot.return_value = snapshot(2, running=True)
        run._poll()
        self.assertEqual(run._read_failures, 0)
        self.assertTrue(run._defer_input(SnapshotUnavailable("no new frame"), 0))
        run.ledger.prepare(ready())
        self.assertTrue(run._defer_input(SnapshotUnavailable("no new frame"), 0))
        self.assertIsNotNone(run.ledger.state["pending"])

    def test_busy_after_prepare_or_before_action_clears_only_unsent_preparation(self):
        from test_desktop import FakeBridge
        for stage in ("arm", "key"):
            with self.subTest(stage=stage):
                run = driver()
                if stage == "arm":
                    frames = [ready(1), ready(2, telemetry={**snapshot()["telemetry"], "uiBusy": True})]
                else:
                    frames = [ready(1), ready(2), lambda bridge: ready(3, ack=bridge.commands[-1].split("|")[1])]
                bridge = FakeBridge(frames)
                if stage == "key":
                    bridge.action = Mock(side_effect=InputBusy("user focus changed"))
                client = ProtocolClient(bridge, ledger=run.ledger)
                with self.assertRaises(InputBusy):
                    client.step()
                self.assertIsNone(run.ledger.state["pending"])
                self.assertEqual(bridge.actions, 0)

    def test_post_key_read_failure_never_clears_pending(self):
        from test_desktop import FakeBridge
        run = driver()
        def unavailable(_):
            raise SnapshotUnavailable("no post-key receipt")
        bridge = FakeBridge([ready(1), ready(2),
            lambda bridge: ready(3, ack=bridge.commands[-1].split("|")[1]), unavailable])
        run.client = ProtocolClient(bridge, ledger=run.ledger)
        with self.assertRaises(SnapshotUnavailable):
            run.client.step()
        self.assertEqual(bridge.actions, 1)
        self.assertIsNotNone(run.ledger.state["pending"])
        self.assertTrue(run._defer_input(SnapshotUnavailable("missing receipt"), 0))
        self.assertIsNotNone(run.ledger.state["pending"])

    def test_old_v3_plugin_rejected_even_with_complete_telemetry(self):
        from test_desktop import FakeBridge
        bridge = FakeBridge([ready(1, telemetry={**snapshot()["telemetry"], "rulesVersion": 3})])
        with self.assertRaises(ValidationError):
            ProtocolClient(bridge).command("START")
        self.assertFalse(bridge.commands)


@unittest.skipUnless(test_market_lua.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class QueryBackoffIntegrationTests(unittest.TestCase):
    def lua_snapshot(self, body=None):
        runtime = test_market_lua.MarketLuaTests
        runtime.setUpClass()
        lua, state = runtime.lua, runtime.lua.luaL_newstate()
        self.assertTrue(state)
        try:
            lua.luaL_openlibs(state)
            setup = '''
stock(0)
GetCurrentKeyBoardFocus = function() return nil end
S.seq = 1
beginRun("fixture-start")
'''
            if body is None:
                body = '''
DB.config.interval = 180
assert(recoverRead("fixture first query timeout"))
assert(recoverRead("fixture second query timeout"))
assert(recoverRead("fixture third query timeout"))
assert(S.readDeferredUntil == 280 and S.nextScan == 280)
'''
            chunk = (test_market_lua.PRELUDE + runtime.source + test_market_lua.FIXTURE + setup + body + "\nreturn json(snapshot())").encode("utf-8")
            result = lua.luaL_loadstring(state, chunk)
            if result == 0:
                result = lua.lua_pcall(state, 0, 1, 0)
            output = lua.lua_tolstring(state, -1, None)
            self.assertEqual(result, 0, output.decode("utf-8", "replace") if output else "Lua error")
            return json.loads(output.decode("utf-8"))
        finally:
            lua.lua_close(state)

    def bridge_frames(self, run, raw, count):
        run._run_id = raw["runId"]
        frames = []
        for index in range(1, count + 1):
            value = copy.deepcopy(raw)
            value["seq"] = value["telemetry"]["frameSeq"] = index
            value["telemetry"]["publishedAt"] += index
            frames.append(value)
        bridge = test_desktop.FakeBridge(frames)
        bridge.assert_ready = Mock()
        run.bridge, run.client = bridge, ProtocolClient(bridge, ledger=run.ledger)
        return bridge

    def test_real_lua_read_backoff_waits_full_interval_without_desktop_timeout(self):
        raw = self.lua_snapshot()
        self.assertFalse(raw["transaction"] or raw["unknown"] or raw["pendingTx"])
        self.assertFalse(raw["telemetry"]["manualBusy"])
        self.assertFalse(raw["telemetry"]["uiBusy"])
        run = driver()
        times = (0, 16, 61, 179, 180, 181)
        bridge = self.bridge_frames(run, raw, len(times))
        for elapsed in times:
            with patch("desktop.time.monotonic", return_value=1000 + elapsed):
                run._poll()
            self.assertTrue(run.active)
            self.assertFalse(run.failed.is_set())
            self.assertIsNone(run.wait_since)
        self.assertFalse(bridge.commands)
        self.assertEqual(bridge.actions, 0)

    def test_trade_confirmation_keeps_original_short_timeout_and_pending_record(self):
        for kind, timeout in (("confirm", 15), ("sell", 20)):
            with self.subTest(kind=kind):
                raw = self.lua_snapshot()
                raw.update(phase="wait", transaction=True)
                run = driver()
                prepared = {**ready(session=raw["session"]), "pending": kind}
                if kind == "confirm":
                    prepared["intent"] = {"itemId": 3371, "qty": 1, "price": 19, "total": 19}
                run.ledger.prepare(prepared)
                pending = copy.deepcopy(run.ledger.state["pending"])
                bridge = self.bridge_frames(run, raw, 2)
                with patch("desktop.time.monotonic", return_value=1000):
                    run._poll()
                with patch("desktop.time.monotonic", return_value=1000 + timeout + 1), self.assertRaisesRegex(ValidationError, "确认超过"):
                    run._poll()
                self.assertEqual(run.ledger.state["pending"], pending)
                self.assertFalse(bridge.commands)
                self.assertEqual(bridge.actions, 0)

    def test_real_lua_run_totals_reach_ui_without_reusing_historical_spend(self):
        from app_ui import App
        import desktop
        raw = self.lua_snapshot('''
DB.config.rules = {rule({itemId=3371})}
DB.spent, DB.buyCount, DB.counts = 137, 9, {["3371"]={bought=9,sold=0}}
beginRun()
DB.spent, DB.buyCount, counter(3371).bought = 177, 11, 11
invalidateMarket(item(3371), false)
''')
        parsed = parse_snapshot(json.dumps(raw))
        self.assertEqual((parsed["spent"], parsed["runSpent"], parsed["runBuyCount"]), (177, 40, 2))
        self.assertEqual((parsed["items"][0]["bought"], parsed["items"][0]["runBought"]), (11, 2))
        self.assertTrue(parsed["runId"])
        app = object.__new__(App)
        app.core, app.config = desktop, desktop.Config(budget=40)
        app._latest_snapshot, app.budget_hint = parsed, Mock()
        self.assertEqual(app._purchase_progress(3371), (2, 40))
        app._refresh_budget_hint()
        self.assertIn("可用 0金0银0铜", app.budget_hint.set.call_args.args[0])

    def test_real_lua_partial_seller_names_are_accepted_only_by_the_proven_bound(self):
        raw = self.lua_snapshot('''
local it = strategyFixture({row(60,28,1), row(60,18,1,{"player"},18), row(60,7,1)},
    {ownRow(1,60,18)}, {filterEnabled=true,minSellers=1,minQuantity=50})
assert(it.priceStatus == "valid" and not it.sellerCountKnown and it.priceSellersLowerBound == 1)
''')
        item = parse_snapshot(json.dumps(raw))["items"][0]
        self.assertEqual((item["price"], item["priceQuantity"], item["priceSellersLowerBound"]), (60, 53, 1))
        self.assertFalse(item["sellerCountKnown"])
        self.assertEqual(item["priceSellers"], 0)
        self.assertFalse(item["priceLevels"][0]["sellersKnown"])
        self.assertEqual(item["priceLevels"][0]["sellersLowerBound"], 1)


if __name__ == "__main__":
    unittest.main()
