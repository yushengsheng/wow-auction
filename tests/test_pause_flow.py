"""Stage-preserving pause/resume through real Lua and the production transport."""
import os
import unittest

import wow_auction.desktop as desktop
import tests.test_stop_flow as stop_flow
from tests.test_cold_trade_transport import DLL
from tests.test_hot_update import driver


@unittest.skipUnless(os.name == "nt" and DLL.is_file(), "Requires Windows and native Lua")
class NativePauseFlowTests(unittest.TestCase):
    connected = stop_flow.NativeStopFlowTests.connected

    def test_driver_waiting_for_auction_pauses_without_run_then_explicit_continue_starts_once(self):
        peer, bridge, client = self.connected()
        run = driver()
        run.bridge, run.client, run.ledger = bridge, client, client.ledger
        run.active = False
        run.stop = run.emergency.stop = bridge.stop
        config = desktop.Config(interval=30, interval_max=30, budget=1000, jump_interval=0,
                                rules=(desktop.Rule(3371, buyEnabled=False, sellEnabled=False),))
        start = run.submit("START", config)
        run._job(*run.jobs.get_nowait())
        self.assertTrue(run.active and run.waiting_ah)
        self.assertEqual(run._run_id, "")
        generation = run.hold()
        run._service_game_stop()
        self.assertTrue(run.pause_confirmed and run.stop.is_set() and not run.active)
        self.assertEqual(client.last_snapshot["runId"], "")
        self.assertEqual(peer.send("")["buys"], 0)
        run.submit("RESUME", generation=generation)
        run._job(*run.jobs.get_nowait())
        self.assertTrue(run.active and run.waiting_ah and not run.paused)
        self.assertEqual(run._run_id, "")
        peer.send("CT_auction(true)")
        run._poll()
        self.assertTrue(run.active and bool(run._run_id))
        self.assertEqual(client.last_snapshot["runStartRequest"], start)
        packets = peer.send("")["packets"]
        self.assertEqual(sum("|START" in packet for packet in packets), 1)
        self.assertEqual(peer.send("")["buys"], 0)

    def test_pause_before_first_start_has_real_ack_and_no_trade_run(self):
        peer, bridge, client = self.connected()
        before = client.snapshot()
        self.assertEqual(before["runId"], "")
        peer.send("STOP_prepare()")
        bridge.stop.set()
        proof = client.hold_automation("pause-before-run", "", start_request="not-yet-submitted")
        self.assertEqual(proof["ack"], "pause-before-run")
        self.assertFalse(proof["runActive"] or proof["runPaused"] or proof["pauseRunMatched"])
        self.assertTrue(proof["automationStopped"])
        self.assertEqual(proof["runId"], "")
        peer.send("STOP_late_events()")
        status = peer.send("")
        self.assertEqual(status["buys"], 0)
        self.assertIn("F5", status["keys"])
        self.assertTrue(all("|HOLDALL" not in packet for packet in status["packets"]))

    def test_lost_start_ack_can_pause_exact_receipt_without_starting_again(self):
        peer, bridge, client = self.connected()
        peer.send("CT_auction(true)")
        client.command("CONFIG", desktop.Config(rules=(desktop.Rule(3371, buyEnabled=False, sellEnabled=False),)))
        started = client.command("START", request_id="delivered-start")
        bridge.stop.set()
        proof = client.hold_automation("pause-start-receipt", "", start_request="delivered-start")
        self.assertTrue(proof["pauseRunMatched"] and proof["runPaused"])
        self.assertEqual(proof["runId"], started["runId"])
        self.assertEqual(sum("|START" in packet for packet in peer.send("")["packets"]), 1)

    def test_mismatched_desktop_marker_stops_current_plugin_without_claiming_run(self):
        peer, bridge, client = self.connected()
        peer.send("CT_auction(true)")
        client.command("CONFIG", desktop.Config(rules=(desktop.Rule(3371, buyEnabled=False, sellEnabled=False),)))
        started = client.command("START")
        peer.send("STOP_prepare()")
        bridge.stop.set()
        proof = client.hold_automation("pause-stale-marker", "old-desktop-run")
        self.assertTrue(proof["runPaused"] and proof["runActive"] and proof["automationStopped"])
        self.assertFalse(proof["pauseRunMatched"])
        self.assertEqual(proof["runId"], started["runId"])
        self.assertFalse(proof["running"])
        peer.send("STOP_late_events()")
        self.assertEqual(peer.send("")["buys"], 0)

    def wait_until(self, client, predicate, limit=30):
        for _ in range(limit):
            current = client.snapshot()
            if predicate(current):
                return current
        self.fail("Native Lua did not reach the expected bounded state")

    def buy_to(self, client, total):
        for _ in range(30):
            current = client.snapshot()
            if current["runBuyCount"] == total:
                return current
            self.assertLess(current["runBuyCount"], total)
            if current["phase"] == "ready" and current["pending"]:
                client.step(expected_action=current)
            elif current["phase"] == "interval":
                client.bridge.user32.publisher.send("IT_pulse(3)")
        self.fail("Confirmed purchase count did not reach the expected stage")

    def test_stage_two_half_done_pauses_then_continues_and_end_starts_stage_one(self):
        peer, bridge, client = self.connected()
        peer.send("CT_auction(true)")
        rule = desktop.Rule(3371, buyMax=15, buyBatch=1, buyCap=2, sellEnabled=False,
                            filterEnabled=False, buyStages=(desktop.BuyStage(10, 1, 4),))
        config = desktop.Config(interval=30, interval_max=30, budget=1000,
                                jump_interval=0, rules=(rule,))
        client.command("CONFIG", config=config)
        client.command("START")
        halfway = self.buy_to(client, 4)
        progress = rule.buy_progress(halfway["items"][0]["runBought"])
        self.assertEqual((progress.index, progress.bought, progress.remaining), (2, 2, 2))
        run_id = halfway["runId"]
        peer.send("STOP_prepare()")
        bridge.stop.set()
        proof = client.hold_automation("pause-stage-two", run_id)
        self.assertEqual(proof["ack"], "pause-stage-two")
        paused = client.snapshot(stopping=True)
        self.assertTrue(paused["runActive"] and paused["runPaused"])
        self.assertFalse(paused["running"])
        self.assertEqual((paused["runId"], paused["runBuyCount"], paused["runSpent"]), (run_id, 4, 40))
        peer.send("STOP_late_events()")
        still_paused = client.snapshot(stopping=True)
        self.assertTrue(still_paused["runPaused"])
        self.assertEqual(still_paused["runBuyCount"], 4)
        self.assertEqual(peer.send("")["buys"], 4)

        bridge.stop.clear()  # The next action represents an explicit user Continue.
        resumed = client.command("RESUME", config=config, run_id=run_id, resume_paused=True)
        self.assertEqual(resumed["runId"], run_id)
        self.assertFalse(resumed["runPaused"])
        done = self.buy_to(client, 6)
        self.assertEqual((done["runSpent"], done["runBuyCount"]), (60, 6))
        self.assertTrue(rule.buy_progress(done["items"][0]["runBought"]).complete)
        self.assertEqual(peer.send("")["buys"], 6)

        bridge.stop.set()
        ended = client.stop_automation("end-stage-run")
        self.assertFalse(ended["runActive"])
        self.assertFalse(ended["runPaused"])
        bridge.stop.clear()  # A new explicit Start is allowed to create a new round.
        client.command("START")
        new = self.wait_until(client, lambda value: value["pending"] == "buy")
        self.assertNotEqual(new["runId"], run_id)
        self.assertEqual((new["runBuyCount"], new["runSpent"]), (0, 0))
        self.assertEqual(rule.buy_progress(new["items"][0]["runBought"]).index, 1)
        self.assertEqual((new["spent"], new["buyCount"]), (60, 6))


if __name__ == "__main__":
    unittest.main()
