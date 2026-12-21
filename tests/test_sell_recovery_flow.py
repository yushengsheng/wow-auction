"""Automatic sell continuation across the real Driver, protocol and native Lua.

Only WoW responses and the OS hook are inert fixtures. Exception orders use
task-owned SQLite files; the trading ledger stays in memory. No game process,
user configuration or production ledger is accessed.
"""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import wow_auction.desktop as desktop
import tests.test_market_lua as lua_base
import tests.test_trade_lua as trade_lua
from tests.test_fair_scheduling import HELPERS
from tests.test_hot_update import driver as driver_fixture
from tests.test_random_recovery_lua import RELOAD
from tests.protocol_packets import logical_operations, logical_wires
from wow_auction.trade_evidence import sell_record_matches
from wow_auction.storage.abnormal_orders import AbnormalOrders


SERVER = r'''
local recoveryMode="created"
local originalAction=TL_action
local submitted
AH.GetCancelCost=function() return 0 end
function AS_mode(mode) recoveryMode=mode end
function AS_state()
    return json({spent=DB.spent,buyCount=DB.buyCount,counts=DB.counts,calls=TRADE_CALLS,
        enabled=ruleByID(3371) and ruleByID(3371).enabled,original=submitted,
        retained=DB.anomalies and DB.anomalies[1],
        cycle=DB.scanCycle and DB.scanCycle.id})
end
function AS_advance(seconds)
    TL_clock.now=TL_clock.now+seconds
    tick()
    if S.op and S.op.kind=="owned" then onEvent("OWNED_AUCTIONS_UPDATED") end
end
function AS_finish() finishReads(TL_clock); planAction() end
function AS_house(open)
    onEvent(open and "AUCTION_HOUSE_SHOW" or "AUCTION_HOUSE_CLOSED")
end
function AS_save() WoWAuctionAssistDB=DB end
-- Historical interrupted state, not a new fatal runtime exception.
function AS_fault(unknown)
    S.running,S.phase,S.error=false,"error","synthetic historical interrupted state"
    S.op,S.send,S.pending,S.scanActive=nil,nil,nil,false
    DB.unknown=unknown or nil
end
function AS_next_cycle()
    TL_clock.now=TL_clock.now+240
    tick()
    finishReads(TL_clock)
    planAction()
end
function TL_action()
    if recoveryMode=="confirmed" then originalAction(); return end
    if S.pending and S.pending.kind=="sell" then
        executeAction()
        submitted=assert(DB.transaction)
        if recoveryMode=="created" then onEvent("AUCTION_HOUSE_AUCTION_CREATED",123) end
    elseif S.pending and (S.pending.kind=="confirm" and recoveryMode=="buy_unknown"
            or S.pending.kind=="buy" and recoveryMode=="quote_unknown") then
        executeAction()
    else
        originalAction()
    end
end
'''


def config():
    return desktop.Config(budget=1000, jump_interval=0, rules=(
        desktop.Rule(3371, buyEnabled=False, sellBatch=5, maxListed=100, filterEnabled=False, sellDuration=2),
        desktop.Rule(3372, buyMax=10, buyBatch=1, buyCap=1, sellEnabled=False, filterEnabled=False, sellDuration=2)))


class RecoveryBridge(trade_lua.LuaTradeBridge):
    stop = None

    def assert_ready(self):
        if self.stop is not None and self.stop.is_set():
            raise desktop.InputStopped("synthetic stopped transport")

    def wait_ready(self, _):
        self.assert_ready()

    def read_snapshot(self):
        self.assert_ready()
        return super().read_snapshot()

    recover_snapshot = read_snapshot

    def stop_snapshot(self):
        # Model server time advancing while the stopped worker only observes.
        self.execute("AS_advance(1)")
        return trade_lua.LuaTradeBridge.read_snapshot(self)

    def send_stop(self, wire):
        if wire.split("|")[2] not in {"STOP", "PAUSE", "HOLD", "HOLDALL"}:
            raise desktop.InputStopped("synthetic stop channel rejected non-stop input")
        return trade_lua.LuaTradeBridge.send_command(self, wire)

    def send_command(self, wire):
        self.assert_ready()
        super().send_command(wire)

    def action(self):
        self.assert_ready()
        super().action()

    def delay(self, seconds):
        self.assert_ready()
        self.execute("AS_advance(" + repr(seconds) + ")")

    def reload(self):
        self.execute("AS_save()")
        self.execute(lua_base.PRELUDE + lua_base.MarketLuaTests.source + lua_base.FIXTURE + lua_base.FRAME_ADAPTER + HELPERS
                     + RELOAD + trade_lua.BRIDGE + "\nTL_clock=verificationClock()\n" + SERVER)


@unittest.skipUnless(lua_base.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class AutomaticSellFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        trade_lua.TradeLuaTests.setUpClass()
        cls.lua = trade_lua.TradeLuaTests.lua

    def connected(self, mode="created"):
        bridge = RecoveryBridge(self, "{buyEnabled=false,sellBatch=5,filterEnabled=false}", setup_extra=SERVER)
        self.addCleanup(bridge.close)
        bridge.execute("AS_mode(" + json.dumps(mode) + ")")
        book = trade_lua.MemoryLedger()
        events = []
        bridge.abnormal_orders = AbnormalOrders(Path(tempfile.mkdtemp(prefix="sell-recovery-")) / "orders.sqlite3")
        client = desktop.ProtocolClient(bridge, ledger=book, abnormal_orders=bridge.abnormal_orders,
            on_event=lambda name, value: events.append((name, copy.deepcopy(value))))
        return client, bridge, book, events

    def state(self, bridge):
        return json.loads(bridge.execute("return AS_state()", True))

    def run_driver(self, client, bridge, book, desired=None):
        run = driver_fixture()
        run.config = run.desired_config = desired or config()
        run._pending_config = None
        run.active = False
        run.accounting = Mock()
        run.accounting.close_run_progress.return_value = {}
        run.accounting.rule_progress.return_value = {}
        run.client, run.bridge, run.ledger = client, bridge, book
        run._abnormal_orders = bridge.abnormal_orders
        bridge.stop = run.stop
        client.action_ready, client.action_gate = run._action_ready, run._action_gate
        client.on_snapshot = run._on_snapshot
        run.submit("START", run.config)
        result = run._job(*run.jobs.get_nowait())
        self.assertTrue(run.active)
        self.assertTrue(result["running"])
        bridge.execute("AS_finish()")
        return run

    def pending_run(self, kind, desired=None):
        mode = {"buy": "buy_unknown", "quote": "quote_unknown", "cancel": "confirmed"}.get(kind, "submitted")
        client, bridge, book, events = self.connected(mode)
        if kind in {"buy", "quote"} and desired is None:
            desired = desktop.Config(budget=100, jump_interval=0, rules=(
                desktop.Rule(3371, buyMax=10, buyBatch=1, buyCap=2, sellEnabled=False, filterEnabled=False),))
        run = self.run_driver(client, bridge, book, desired)
        if kind in {"buy", "quote", "sell", "cancel"}:
            run._poll()
            if kind == "buy":
                run._poll()
                bridge.delay(25)
            elif kind == "quote":
                bridge.delay(25)
            elif kind == "cancel":
                disabled = desktop.Config(rules=(desktop.Rule(3371, enabled=False),))
                self.configure_paused(client, disabled)
                bridge.execute("AS_finish()")
                with self.assertRaises(desktop.ValidationError):
                    client.cancel_new(123)
        else:
            bridge.execute("AS_fault(" + ("true" if kind == "unknown" else "false") + ")")
        return run, client, bridge, book, events

    def queue_recovery(self, run):
        """Exercise the retained legacy backend without recreating its removed UI."""
        generation = run.pause(preserve_run=True, expected_generation=run.generation)
        run.submit("RECOVER", run.config, generation=generation)
        self.assertEqual(run.jobs.qsize(), 1)
        return run.jobs.get_nowait()

    def configure_paused(self, client, desired):
        current = client.snapshot()
        run_id = current["runId"]
        client.hold_automation("test-edit-paused", run_id)
        client.command("CONFIG", desired, require_config_ack=True)
        return client.command("RESUME", desired, run_id=run_id, resume_paused=True)

    def historical_manual_recovery(self, book):
        """A previous journal identity needs its own explicit recovery receipt."""
        pending = copy.deepcopy(book.state["pending"])
        pending.update(session="historical-journal-session", actionId="9001")
        book.state["pending"] = pending

    def next_cycle_buy(self, client, bridge):
        """The explicit resume returns to this item after the serial 1-3s interval."""
        before, actions = client.snapshot(), bridge.actions
        state = self.state(bridge)
        self.assertTrue(before['running'])
        self.assertFalse(before['transaction'])
        bridge.delay(3)
        bridge.execute('AS_finish()')
        ready = client.snapshot()
        self.assertEqual((ready['phase'], ready['pending'], ready['intent']['itemId']), ('ready', 'buy', 3371))
        self.assertEqual((ready['spent'], ready['buyCount']), (before['spent'], before['buyCount']))
        self.assertEqual(self.state(bridge)['calls'], state['calls'])
        self.assertEqual(bridge.actions, actions)
        self.assertEqual((ready['reservedSpent'], ready['reservedBuyCount']), (0, 0))
        return ready

    def assert_unconfirmed(self, value, expected, book):
        self.assertFalse(value["transaction"])
        self.assertFalse(value["unknown"])
        self.assertFalse(value["pendingTx"])
        matches = [record for record in value["anomalies"] if record["sourceSession"] == expected["session"]
                   and record["actionId"] == expected["actionId"]]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["status"], "pending")
        self.assertTrue(sell_record_matches(expected, matches[0]))
        self.assertIsNone(book.state["pending"])
        self.assertFalse(any(row["sourceSession"] == expected["session"] and row["actionId"] == expected["actionId"]
                             for row in value["receipts"]))

    def test_real_driver_timeout_continues_other_item_without_recheck_or_reposting(self):
        client, bridge, book, events = self.connected()
        run = self.run_driver(client, bridge, book)
        run._poll()
        expected = copy.deepcopy(book.state["pending"])
        self.assertEqual(expected["pending"], "sell")
        self.assertEqual(self.state(bridge)["calls"]["posts"], 1)
        for _ in range(55):
            bridge.delay(.2)
        value = client.snapshot()
        self.assert_unconfirmed(value, expected, book)
        self.assertTrue(value["running"] and run.active)
        self.assertTrue(self.state(bridge)["enabled"])
        self.assertEqual(self.state(bridge)["counts"]["3371"]["sold"], 0)
        self.assertTrue(sell_record_matches(expected, self.state(bridge)["retained"]))
        bridge.delay(3)
        bridge.execute("AS_finish()")
        for _ in range(3):
            run._poll()
        self.assertEqual((self.state(bridge)["calls"]["posts"], self.state(bridge)["calls"]["buys"]), (1, 1))
        self.assertIsNone(book.state["pending"])
        operations = [wire.split("|")[2] for wire in bridge.commands]
        self.assertNotIn("RECHECK", operations)
        self.assertNotIn("SKIPSELL", operations)
        self.assertEqual(operations.count("START"), 1)
        self.assertTrue(any(row["actionId"] == expected["actionId"] for row in run.anomalies()))
        before_cycle = self.state(bridge)["cycle"]
        bridge.execute("AS_next_cycle()")
        self.assertNotEqual(self.state(bridge)["cycle"], before_cycle)
        run._poll()
        self.assertEqual(self.state(bridge)["calls"]["posts"], 2)
        self.assertNotEqual(book.state["pending"]["actionId"], expected["actionId"])

    def test_post_timeout_and_auction_close_archive_without_confirming(self):
        for failure in ("timeout", "close"):
            with self.subTest(failure=failure):
                client, bridge, book, _ = self.connected("submitted")
                before = client.snapshot()
                client.step(expected_action=before)
                expected = copy.deepcopy(book.state["pending"])
                if failure == "close":
                    bridge.execute("AS_house(false)")
                    waiting = client.snapshot()
                    self.assertTrue(waiting["transaction"])
                    self.assertEqual(book.state["pending"], expected)
                    bridge.delay(25)
                else:
                    bridge.delay(25)
                result = client.snapshot()
                self.assert_unconfirmed(result, expected, book)
                self.assertTrue(self.state(bridge)["enabled"])
                self.assertEqual(self.state(bridge)["calls"]["posts"], 1)
                self.assertEqual((result["spent"], result["buyCount"]), (0, 0))

    def test_user_pause_and_f12_never_revive_after_unconfirmed_sale(self):
        for stop in ("pause", "f12"):
            with self.subTest(stop=stop):
                client, bridge, book, _ = self.connected()
                run = self.run_driver(client, bridge, book)
                run._poll()
                if stop == "pause":
                    client.command("PAUSE")
                run.pause()
                if stop == "f12":
                    run.emergency.latched.set()
                actions, commands = bridge.actions, len(bridge.commands)
                bridge.execute("AS_advance(25); AS_house(false); AS_house(true)")
                run._poll()
                self.assertFalse(run.active)
                self.assertEqual((bridge.actions, len(bridge.commands)), (actions, commands))
                self.assertTrue(run.stop.is_set())
                if stop == "pause":
                    value = desktop.parse_snapshot(bridge.execute("return TL_snapshot()", True))
                    self.assertFalse(value["running"])

    def test_reload_archives_game_sell_with_or_without_local_journal(self):
        for local_record in (True, False):
            with self.subTest(local_record=local_record):
                client, bridge, book, _ = self.connected("submitted")
                before = client.snapshot()
                client.step(expected_action=before)
                expected = copy.deepcopy(book.state["pending"])
                bridge.reload()
                if not local_record:
                    book = trade_lua.MemoryLedger()
                    client = desktop.ProtocolClient(bridge, ledger=book, abnormal_orders=bridge.abnormal_orders)
                value = client.snapshot(recovering=True)
                self.assertNotEqual(value["session"], before["session"])
                self.assert_unconfirmed(value, expected, book)
                self.assertFalse(value["running"])
                self.assertTrue(self.state(bridge)["enabled"])
                self.assertEqual(self.state(bridge)["calls"]["posts"], 1)
                self.assertEqual(bridge.actions, 1)

    def test_orphan_local_sell_released_only_at_explicit_driver_start(self):
        client, bridge, book, events = self.connected("submitted")
        before = client.snapshot()
        book.prepare(before)
        saved = copy.deepcopy(book.state)
        observer = desktop.ProtocolClient(bridge)
        observer.command("PAUSE")
        book.state = saved
        client = desktop.ProtocolClient(bridge, ledger=book, abnormal_orders=bridge.abnormal_orders, on_event=lambda name, value: events.append((name, value)))
        client.snapshot()
        self.assertIsNotNone(book.state["pending"], "Ordinary snapshots cannot release a prepared ARM intent")
        run = self.run_driver(client, bridge, book)
        self.assertIsNone(book.state["pending"])
        self.assertEqual(self.state(bridge)["calls"]["posts"], 0)
        self.assertTrue(run.active)
        self.assertTrue(any(name == "action_failed" for name, _ in events))

    def test_unconfirmed_order_survives_store_or_ledger_failure_and_reload(self):
        for stage in ('store', 'ledger'):
            with self.subTest(stage=stage):
                client, bridge, book, events = self.connected('submitted')
                client.step(expected_action=client.snapshot())
                saved = copy.deepcopy(book.state)
                bridge.delay(25)
                ingest, save = bridge.abnormal_orders.ingest, book._save
                if stage == 'store':
                    bridge.abnormal_orders.ingest = Mock(side_effect=OSError('synthetic anomaly storage failure'))
                else:
                    book._save = Mock(side_effect=desktop.ValidationError('synthetic ledger failure'))
                with self.assertRaises((OSError, desktop.ValidationError)):
                    client.snapshot()
                self.assertEqual(book.state, saved)
                self.assertEqual(bridge.actions, 1)
                bridge.abnormal_orders.ingest, book._save = ingest, save
                bridge.reload()
                value = client.snapshot(recovering=True)
                self.assert_unconfirmed(value, saved['pending'], book)
                client.snapshot()
                self.assertEqual((self.state(bridge)['calls']['posts'], bridge.actions), (1, 1))
                self.assertEqual((book.state['spent'], book.state['buyCount']), (saved['spent'], saved['buyCount']))
                records = bridge.abnormal_orders.pending()
                self.assertEqual(len(records), 1)
                self.assertTrue(sell_record_matches(saved['pending'], records[0]))

    def test_buy_confirmation_unknown_is_skipped_before_later_driver_actions(self):
        run, client, bridge, book, events = self.pending_run("buy")
        expected = copy.deepcopy(book.state["pending"])
        self.assertEqual(expected["pending"], "confirm")
        current = client.snapshot()
        self.assertFalse(current["transaction"] or current["unknown"])
        self.assertIsNone(book.state["pending"])
        self.assertTrue(any(row["actionId"] == expected["actionId"] and row["sourceSession"] == expected["session"]
                            for row in run.anomalies()))
        self.assertEqual(self.state(bridge)["calls"]["buys"], 1)
        bridge.execute('AS_mode("confirmed"); AS_next_cycle()')
        run._poll()
        run._poll()
        current = client.snapshot()
        self.assertEqual((current["spent"], current["buyCount"]), (10, 1))
        self.assertEqual(self.state(bridge)["calls"]["buys"], 2)
        self.assertTrue(all(row["actionId"] != expected["actionId"] for row in current["receipts"]))

    def test_cancel_unknown_is_not_reclassified_as_an_unconfirmed_sale(self):
        client, bridge, book, _ = self.connected("confirmed")
        result = client.step(expected_action=client.snapshot())
        self.assertTrue(result["lastPost"]["safe"])
        disabled = desktop.Config(rules=(desktop.Rule(3371, enabled=False, sellDuration=2),))
        self.configure_paused(client, disabled)
        bridge.execute("AS_finish()")
        with self.assertRaises(desktop.ValidationError):
            client.cancel_new(123)
        value = client.snapshot()
        self.assertFalse(value["transaction"] or value["unknown"])
        self.assertIsNone(book.state["pending"])
        self.assertEqual(value["failedAttempts"][-1]["kind"], "cancel")
        self.assertEqual(value["failedAttempts"][-1]["status"], "unconfirmed")
        self.assertFalse(value.get("unconfirmedSell"))
        self.assertEqual((self.state(bridge)["calls"]["posts"], self.state(bridge)["calls"]["cancels"]), (1, 1))

    def test_legacy_driver_recovery_resumes_original_run_for_each_unknown_kind(self):
        for kind in ("buy", "quote", "sell", "cancel", "unknown", "read_error"):
            with self.subTest(kind=kind):
                run, client, bridge, book, _ = self.pending_run(kind)
                before = client.snapshot()
                run_id, actions, start = before["runId"], bridge.actions, len(bridge.commands)
                job = self.queue_recovery(run)
                value = run._job(*job)
                self.assertTrue(run.active and value["running"])
                self.assertFalse(value["unknown"] or value["transaction"] or value["pendingTx"])
                self.assertIsNone(book.state["pending"])
                self.assertNotIn("recovery", book.state)
                self.assertEqual(value["runId"], run_id)
                self.assertEqual((value["spent"], value["buyCount"]), (before["spent"], before["buyCount"]))
                self.assertEqual(value["recovery"]["status"], "recovered")
                self.assertEqual(value["reservedSpent"], 0)
                self.assertEqual(value["reservedBuyCount"], 0)
                self.assertEqual(bridge.actions, actions)
                operations = logical_operations(bridge.commands[start:])
                self.assertNotIn("START", operations)
                self.assertEqual(operations.count("RECOVER"), 1)
                self.assertEqual(operations.count("RESUME"), 1)

    def test_unknown_buy_leaves_budget_and_confirmed_stage_available(self):
        for limit in ("budget", "stage"):
            with self.subTest(limit=limit):
                rule = desktop.Rule(3371, buyMax=10, buyBatch=1, buyCap=1 if limit == "stage" else 2,
                    buyStages=(desktop.BuyStage(5, 1, 1),) if limit == "stage" else (),
                    sellEnabled=False, filterEnabled=False)
                desired = desktop.Config(budget=15 if limit == "budget" else 100, jump_interval=0, rules=(rule,))
                run, client, bridge, book, _ = self.pending_run("buy", desired)
                job = self.queue_recovery(run)
                run._job(*job)
                self.next_cycle_buy(client, bridge)
                run._poll()
                value = client.snapshot()
                item = next(row for row in value["items"] if row["id"] == 3371)
                self.assertEqual((value["spent"], value["buyCount"], item["bought"], item["runBought"]), (0, 0, 0, 0))
                self.assertEqual((value["reservedSpent"], value["reservedBuyCount"], item["reservedBought"]), (0, 0, 0))
                self.assertFalse(value["receipts"])
                self.assertEqual(self.state(bridge)["calls"]["buys"], 1)
                self.assertEqual(bridge.actions, 3)
                self.assertEqual(value["pending"], "confirm")
                self.assertEqual(value["intent"]["total"], 10)

    def test_recovered_item_can_buy_and_confirm_again_without_unknown_reserves(self):
        desired = desktop.Config(budget=100, jump_interval=0, rules=(desktop.Rule(
            3371, buyMax=10, buyBatch=1, buyCap=4, sellEnabled=False, filterEnabled=False),))
        run, client, bridge, book, _ = self.pending_run("buy", desired)
        old_pending = copy.deepcopy(book.state["pending"])
        original_run = client.snapshot()["runId"]
        run._poll()
        self.assertIsNone(book.state["pending"])
        self.assertEqual(self.state(bridge)["calls"]["buys"], 1)
        job = self.queue_recovery(run)
        run._job(*job)
        bridge.execute('AS_mode("confirmed")')
        self.next_cycle_buy(client, bridge)
        for confirmed in (1, 2):
            if confirmed == 2:
                bridge.execute("AS_finish()")
                previous_cycle = self.state(bridge)["cycle"]
                bridge.execute("AS_next_cycle()")
                self.assertGreater(self.state(bridge)["cycle"], previous_cycle)
            run._poll()
            run._poll()
            value = client.snapshot()
            item = next(row for row in value["items"] if row["id"] == 3371)
            self.assertTrue(value["running"] and run.active)
            self.assertEqual(value["runId"], original_run)
            self.assertFalse(value["unknown"] or value["transaction"])
            self.assertIsNone(book.state["pending"])
            self.assertEqual((value["spent"], value["runSpent"], value["buyCount"], item["bought"]),
                             (10 * confirmed, 10 * confirmed, confirmed, confirmed))
            self.assertEqual((value["reservedSpent"], value["reservedBuyCount"], item["reservedBought"]), (0, 0, 0))
            self.assertEqual((book.state["spent"], book.state["buyCount"], book.state["bought"]["3371"]),
                             (10 * confirmed, confirmed, confirmed))
            self.assertEqual(len(value["receipts"]), confirmed)
            self.assertTrue(all(receipt["actionId"] != old_pending["actionId"] for receipt in value["receipts"]))
            self.assertEqual(self.state(bridge)["calls"]["buys"], 1 + confirmed)
        self.assertEqual(sum(wire.split("|")[2] == "START" for wire in bridge.commands), 1)

    def test_recovery_keeps_conflicting_failure_and_local_evidence_without_reserves(self):
        for conflict in ("quantity", "item", "identity"):
            with self.subTest(conflict=conflict):
                run, client, bridge, book, events = self.pending_run("buy")
                book.state["pending"]["intent"].update(qty=2, price=10, total=20)
                if conflict == "item":
                    book.state["pending"]["intent"]["itemId"] = 3372
                elif conflict == "identity":
                    book.state["pending"]["actionId"] = "9001"
                local_record = copy.deepcopy(book.state["pending"])
                confirmed = copy.deepcopy(client.last_snapshot)
                confirmed.update(spent=25, buyCount=3)
                next(row for row in confirmed["items"] if row["id"] == 3371)["bought"] = 3
                book.observe(confirmed)
                job = self.queue_recovery(run)
                result = run._job(*job)
                # The original submission is already fenced and archived; recovery
                # only carries a remaining, differently identified local attempt.
                self.assertEqual([target["total"] for target in result["recovery"]["targets"]],
                                 [20] if conflict == "identity" else [])
                self.assertEqual(result["failedAttempts"][-1]["total"], 10)
                if conflict == "identity":
                    self.assertTrue(any(name in {"action_failed", "manual_recovery_recorded"}
                                        and data["pending"] == local_record for name, data in events))
                else:
                    self.assertTrue(any(row["actionId"] == local_record["actionId"] and row["total"] == 10
                                        and row["itemId"] == 3371 and row["qty"] == 1 for row in run.anomalies()))
                self.assertEqual((result["spent"], result["buyCount"]), (25, 3))
                self.assertEqual((result["reservedSpent"], result["reservedBuyCount"]), (0, 0))
                item = next(row for row in result["items"] if row["id"] == 3371)
                self.assertEqual((item["bought"], item["reservedBought"]), (3, 0))
                wire = next(wire for wire in reversed(logical_wires(bridge.commands)) if wire.split("|")[2] == "RECOVER")
                bridge.send_command(wire)
                replay = client.snapshot()
                self.assertEqual((replay["reservedSpent"], replay["reservedBuyCount"]), (0, 0))
                self.assertEqual(replay["recovery"], result["recovery"])
                self.assertEqual(self.state(bridge)["calls"]["buys"], 1)
                if conflict == "quantity":
                    local_record["intent"].update(qty=3, total=30)
                    book.state["pending"] = local_record
                    higher = self.queue_recovery(run)
                    advanced = run._job(*higher)
                    self.assertNotEqual(advanced["recovery"]["request"], result["recovery"]["request"])
                    self.assertEqual((advanced["reservedSpent"], advanced["reservedBuyCount"]), (0, 0))
                    self.assertEqual((advanced["spent"], advanced["buyCount"]), (25, 3))

    def test_f12_after_queue_or_after_recovery_receipt_prevents_resume(self):
        for boundary in ("queued", "receipt"):
            with self.subTest(boundary=boundary):
                run, client, bridge, book, _ = self.pending_run("buy")
                job = self.queue_recovery(run)
                start = len(bridge.commands)
                def stop():
                    run.emergency.generation += 1
                    run.emergency.latched.set()
                    run.stop.set()
                if boundary == "queued":
                    stop()
                else:
                    send = bridge.send_command
                    def send_then_stop(wire):
                        send(wire)
                        if wire.split("|")[2] in {"RECOVER", "BULKCOMMIT"} and logical_operations(bridge.commands)[-1:] == ["RECOVER"]:
                            stop()
                    bridge.send_command = send_then_stop
                with self.assertRaises(desktop.InputStopped):
                    run._job(*job)
                operations = logical_operations(bridge.commands[start:])
                self.assertNotIn("RESUME", operations)
                self.assertNotIn("START", operations)
                self.assertTrue(run.stop.is_set() and run.emergency.latched.is_set())
                self.assertEqual(self.state(bridge)["calls"]["buys"], 1)

    def test_recovery_receipt_retries_after_lost_ack_or_save_failure_and_reload(self):
        for failure in ("ack", "save"):
            with self.subTest(failure=failure):
                run, client, bridge, book, events = self.pending_run("buy")
                self.historical_manual_recovery(book)
                before = copy.deepcopy(book.state["pending"])
                send, save = bridge.send_command, book._save
                if failure == "ack":
                    def lose_ack(wire):
                        send(wire)
                        if wire.split("|")[2] in {"RECOVER", "BULKCOMMIT"} and logical_operations(bridge.commands)[-1:] == ["RECOVER"]:
                            raise desktop.SnapshotUnavailable("synthetic lost recovery ACK")
                    bridge.send_command = lose_ack
                else:
                    def fail_clear(value):
                        if value["pending"] is None:
                            raise desktop.ValidationError("synthetic recovery ledger failure")
                        save(value)
                    book._save = fail_clear
                job = self.queue_recovery(run)
                with self.assertRaises((desktop.BridgeError, desktop.ValidationError)):
                    run._job(*job)
                self.assertEqual(book.state["pending"], before)
                request = copy.deepcopy(book.state["recovery"])
                bridge.send_command, book._save = send, save
                bridge.reload()
                bridge.execute("AS_house(true)")
                client = desktop.ProtocolClient(bridge, ledger=book, abnormal_orders=bridge.abnormal_orders, on_event=lambda name, value: events.append((name, value)))
                run.client = client
                client.on_snapshot = run._on_snapshot
                retry = self.queue_recovery(run)
                result = run._job(*retry)
                self.assertEqual(result["recovery"]["request"], request["request"])
                self.assertEqual(result["runId"], request["runId"])
                self.assertEqual((result["reservedSpent"], result["reservedBuyCount"]), (0, 0))
                self.assertIsNone(book.state["pending"])
                self.assertNotIn("recovery", book.state)
                self.assertEqual(logical_operations(bridge.commands).count("RECOVER"), 1)
                self.assertEqual(self.state(bridge)["calls"]["buys"], 1)

    def test_recovery_refuses_old_addon_before_any_game_command(self):
        run, client, bridge, book, _ = self.pending_run("buy")
        self.historical_manual_recovery(book)
        read = bridge.read_snapshot
        def old_snapshot():
            value = json.loads(read())
            value["telemetry"].pop("manualRecoveryVersion", None)
            value["telemetry"].pop("autonomousRecoveryVersion", None)
            return json.dumps(value)
        bridge.read_snapshot = old_snapshot
        before, commands, actions = copy.deepcopy(book.state), len(bridge.commands), bridge.actions
        job = self.queue_recovery(run)
        with self.assertRaises(desktop.ValidationError):
            run._job(*job)
        self.assertEqual(book.state, before)
        self.assertEqual((len(bridge.commands), bridge.actions), (commands, actions))

    def test_saved_recovery_receipt_after_pause_can_reactivate_original_run_repeatedly(self):
        run, client, bridge, book, _ = self.pending_run("buy")
        recovered = client.recover_pending()
        original_run, previous_request = recovered["runId"], recovered["recovery"]["request"]
        self.assertTrue(recovered["runActive"])
        self.assertEqual(book.state["recovery"]["request"], previous_request)
        self.assertIsNone(book.state["pending"])
        actions = bridge.actions
        for _ in range(2):
            paused = client.command("PAUSE")
            self.assertTrue(paused["runActive"] and paused["runPaused"])
            self.assertEqual(paused["recovery"]["request"], previous_request)
            start = len(bridge.commands)
            retained_request = book.state.get("recovery")
            job = self.queue_recovery(run)
            value = run._job(*job)
            self.assertTrue(run.active and value["running"] and value["runActive"])
            self.assertEqual(value["runId"], original_run)
            if retained_request:
                self.assertEqual(value["recovery"]["request"], previous_request)
            else:
                self.assertNotEqual(value["recovery"]["request"], previous_request)
            previous_request = value["recovery"]["request"]
            self.assertEqual(value["recovery"]["targets"], [])
            self.assertEqual((value["reservedSpent"], value["reservedBuyCount"]), (0, 0))
            self.assertEqual((value["spent"], value["buyCount"]), (0, 0))
            self.assertIsNone(book.state["pending"])
            self.assertNotIn("recovery", book.state)
            self.assertEqual(bridge.actions, actions)
            operations = logical_operations(bridge.commands[start:])
            self.assertEqual(operations.count("RECOVER"), 0 if retained_request else 1)
            self.assertEqual(operations.count("RESUME"), 1)
            self.assertNotIn("START", operations)
        bridge.execute('AS_mode("confirmed")')
        self.next_cycle_buy(client, bridge)
        run._poll()
        run._poll()
        value = client.snapshot()
        self.assertEqual(value["runId"], original_run)
        self.assertEqual((value["spent"], value["buyCount"]), (10, 1))
        self.assertEqual((value["reservedSpent"], value["reservedBuyCount"]), (0, 0))
        self.assertEqual(self.state(bridge)["calls"]["buys"], 2)

    def test_f12_between_driver_pause_and_submit_cannot_be_claimed_by_recovery(self):
        run, client, bridge, book, _ = self.pending_run("buy")
        generation = run.pause(preserve_run=True, expected_generation=run.generation)
        run.emergency.generation += 1
        run.emergency.latched.set()
        run.stop.set()
        commands = len(bridge.commands)
        with self.assertRaises(desktop.InputStopped):
            run.submit("RECOVER", run.config, generation=generation)
        self.assertTrue(run.jobs.empty())
        self.assertTrue(run.stop.is_set() and run.emergency.latched.is_set())
        self.assertEqual(len(bridge.commands), commands)

    def test_f12_before_driver_pause_rejects_stale_recovery_generation(self):
        run, client, bridge, book, _ = self.pending_run("buy")
        generation = run.generation
        run.emergency.generation += 1
        run.emergency.latched.set()
        run.stop.set()
        commands = len(bridge.commands)
        with self.assertRaises(desktop.InputStopped):
            run.pause(preserve_run=True, expected_generation=generation)
        self.assertTrue(run.jobs.empty())
        self.assertTrue(run.stop.is_set() and run.emergency.latched.is_set())
        self.assertEqual(len(bridge.commands), commands)


if __name__ == "__main__":
    unittest.main()
