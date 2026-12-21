"""Only the full-market lane: fake transport, memory data, no game access."""
import copy
import json
from types import SimpleNamespace
import threading
import time
import unittest
from unittest.mock import Mock

import wow_auction.desktop as desktop
from wow_auction.market_service import MarketPending, MarketService, MarketSessionChanged, parse_market_export
from wow_auction.storage.auction_market import MarketWriteCancelled
from tests.test_desktop import FakeBridge, snapshot
from tests.test_hot_update import driver as helper_driver


def export(**changes):
    value = {"version": 1, "status": "idle", "scanId": "", "marketKey": "", "marketLabel": "",
             "observedAt": 0, "itemCount": 0, "rowCount": 0, "page": 1, "pageCount": 0,
             "retryAfter": 0, "error": "", "items": []}
    value.update(changes)
    return value


class MemoryStore:
    def __init__(self):
        self.saved = []
        self.enabled = True
        self.interval = 30

    def settings(self):
        return {"enabled": self.enabled, "intervalMinutes": self.interval}

    def status(self):
        return {"lastCapture": 0}

    def set_settings(self, enabled, interval):
        self.enabled, self.interval = enabled, interval

    def prune(self, *, cancelled=None):
        return {}

    def commit_snapshot(self, *, cancelled=None, **data):
        if cancelled is not None and cancelled():
            raise MarketWriteCancelled("fixture cancelled")
        self.saved.append(copy.deepcopy(data))
        return {"lastCapture": data["observed_at"], "marketKey": data["market_key"],
                "marketLabel": data["market_label"], "itemCount": len(data["items"]), "rowCount": data["row_count"], "inserted": True}


class MarketClient:
    def __init__(self):
        self.current = snapshot(10)
        self.current["telemetry"]["marketVersion"] = 1
        self.current["auctionMarket"] = export()
        self.commands = []
        self.items = [{"itemId": i + 1, "name": "测试" + str(i), "price": 100 + i / 10} for i in range(257)]

    def snapshot(self):
        return copy.deepcopy(self.current)

    def market_snapshot(self):
        return self.snapshot()

    def complete(self):
        token = self.current["auctionMarket"]["scanId"]
        self.current["auctionMarket"] = export(status="complete", scanId=token, marketKey="fixture|Alliance|faction",
            marketLabel="测试服 · 阵营", observedAt=100_000, itemCount=len(self.items), rowCount=500,
            page=1, pageCount=max(1, (len(self.items) + 255) // 256), items=self.items[:256])

    def market_command(self, operation, *, request_id=None, scan_id="", page=0, expected_session=""):
        if expected_session and self.current["session"] != expected_session:
            raise MarketSessionChanged("fixture session changed")
        self.commands.append((operation, request_id, scan_id, page))
        if operation == "MARKETSTART":
            self.current["auctionMarket"] = export(status="queued", scanId=request_id)
        elif operation == "MARKETPAGE":
            self.current["auctionMarket"].update(page=page, items=self.items[(page-1)*256:page*256])
        else:
            self.current["auctionMarket"] = export(status="idle", scanId=scan_id)
        return self.snapshot()


class MarketServiceTests(unittest.TestCase):
    def setUp(self):
        self.at = 100_000.0
        self.store = MemoryStore()
        self.service = MarketService(self.store, clock=lambda: self.at, monotonic=lambda: self.at)
        self.addCleanup(self.service.close)
        self.client = MarketClient()
        self.run = SimpleNamespace(stop=threading.Event(), shutdown=threading.Event(), paused=False,
            _ensure_bridge=Mock(), bridge=SimpleNamespace(assert_ready=Mock()), config=None, client=self.client,
            ledger=SimpleNamespace(state={"pending": None}))

    def tick(self, wait_storage=True):
        self.at += 1
        result = self.service.tick(self.run)
        task = self.service._storage
        if task is not None and wait_storage:
            self.assertTrue(task.done.wait(1))
            self.service._collect_storage(self.run)
        return result

    def test_complete_pages_only_commit_after_every_item_and_release(self):
        self.assertTrue(self.tick())
        self.client.complete()
        self.assertTrue(self.tick())
        self.assertEqual(self.store.saved, [])
        self.assertFalse(self.tick())
        self.assertEqual(len(self.store.saved[0]["items"]), 257)
        self.assertEqual(self.client.commands[-1][0], "MARKETEND")
        self.assertIsNone(self.service.scan)
        self.assertFalse(self.tick())

    def test_duplicate_page_or_manifest_change_never_commits(self):
        for change in ("duplicate", "count", "session"):
            with self.subTest(change=change):
                self.setUp()
                self.tick()
                self.client.complete()
                self.tick()
                if change == "duplicate":
                    self.client.items[-1]["itemId"] = 1
                elif change == "count":
                    self.client.current["auctionMarket"]["rowCount"] += 1
                else:
                    self.client.current["session"] = "changed"
                self.assertFalse(self.tick())
                self.assertEqual(self.store.saved, [])
                self.assertEqual(self.service.status()["state"], "error")

    def test_pause_f12_and_shutdown_drop_partial_without_new_input(self):
        for target in ("stop", "shutdown", "paused"):
            with self.subTest(target=target):
                self.setUp()
                self.tick()
                before = list(self.client.commands)
                if target == "paused":
                    self.run.paused = True
                else:
                    getattr(self.run, target).set()
                self.assertFalse(self.tick())
                self.assertEqual(self.client.commands, before)
                self.assertEqual(self.store.saved, [])
                self.assertEqual(self.service.status()["state"], "stopped")

    def test_stop_after_commit_keeps_capture_without_restarting_collection(self):
        for action in ("stop", "cancel"):
            with self.subTest(action=action):
                self.setUp()
                self.tick()
                self.client.complete()
                self.tick()
                self.tick(wait_storage=False)
                self.assertTrue(self.service._storage.done.wait(1))
                self.assertEqual(len(self.store.saved), 1)
                before = list(self.client.commands)
                if action == "stop":
                    self.run.stop.set()
                    self.service.stopped()
                else:
                    self.service.cancel()
                self.assertFalse(self.tick())
                status = self.service.status()
                self.assertEqual(status["state"], "stopped" if action == "stop" else "cancelled")
                self.assertEqual((status["lastCapture"], status["revision"]), (100_000, 1))
                self.run.stop.clear()
                self.assertFalse(self.tick())
                self.assertEqual(self.client.commands, before)
                self.assertEqual(self.service.status()["revision"], 1)

    def test_closed_house_and_committed_trade_wait(self):
        for changes in ({"ah": False}, {"transaction": True}, {"unknown": True}, {"pending": "confirm"}):
            with self.subTest(changes=changes):
                self.setUp()
                self.client.current.update(changes)
                self.assertFalse(self.tick())
                self.assertEqual(self.client.commands, [])

    def test_input_activity_does_not_suspend_capture_or_transfer(self):
        for flag in ("uiBusy", "manualBusy"):
            with self.subTest(flag=flag):
                self.setUp()
                self.client.current["telemetry"][flag] = True
                self.assertTrue(self.tick())
                self.assertEqual(self.client.commands[-1][0], "MARKETSTART")
                self.client.complete()
                self.assertTrue(self.tick())
                self.assertFalse(self.tick())
                self.assertEqual(len(self.store.saved[0]["items"]), 257)

    def test_local_unsettled_ledger_waits_and_queued_confirm_can_finish(self):
        self.run.ledger.state["pending"] = {"actionId": "old"}
        self.assertFalse(self.tick())
        self.assertEqual(self.client.commands, [])
        self.run.ledger.state["pending"] = None
        self.tick()
        self.client.current["pending"] = "confirm"
        self.assertFalse(self.tick())
        self.assertEqual(self.service.status()["state"], "queued")

    def test_own_cancel_releases_without_global_stop(self):
        self.tick()
        self.service.cancel()
        self.assertFalse(self.tick())
        self.assertEqual(self.client.commands[-1][0], "MARKETEND")
        self.assertFalse(self.run.stop.is_set())
        self.assertEqual(self.store.saved, [])

    def test_database_failure_and_timeout_are_bounded_and_isolated(self):
        self.tick()
        self.client.items = []
        self.client.complete()
        self.store.commit_snapshot = Mock(side_effect=OSError("synthetic"))
        self.assertFalse(self.tick())
        self.assertFalse(self.run.stop.is_set())
        commands = len(self.client.commands)
        for _ in range(10):
            self.tick()
        self.assertEqual(len(self.client.commands), commands)
        self.setUp()
        self.tick()
        self.at += 901
        self.assertFalse(self.tick())
        self.assertEqual(self.store.saved, [])

    def test_old_plugin_does_not_affect_helper_or_send_commands(self):
        self.client.current["telemetry"]["marketVersion"] = 0
        self.assertFalse(self.tick())
        self.assertEqual(self.client.commands, [])
        self.assertEqual(self.service.status()["state"], "upgrade")

    def test_failed_initial_settings_never_enables_a_persistently_disabled_collector(self):
        self.store.enabled, self.store.interval = False, 240
        original = self.store.settings
        self.store.settings = Mock(side_effect=OSError("synthetic"))
        self.service = MarketService(self.store, clock=lambda: self.at, monotonic=lambda: self.at)
        self.assertFalse(self.service.status()["enabled"])
        self.assertFalse(self.tick())
        self.store.settings = original
        self.at += 31
        self.assertFalse(self.tick())
        self.assertEqual(self.client.commands, [])
        self.assertEqual(self.service.status()["intervalMinutes"], 240)
        self.assertFalse(self.service.status()["enabled"])

    def test_actual_interface_cooldown_wins_over_short_configured_interval(self):
        self.service.configure(True, 1)
        original = self.client.market_command
        def command(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[0] == "MARKETSTART":
                self.client.current["auctionMarket"].update(status="cooldown", retryAfter=880)
                result = self.client.snapshot()
            return result
        self.client.market_command = command
        self.assertFalse(self.tick())
        self.assertGreater(self.service.next_attempt, self.at + 800)
        self.assertEqual(self.service.status()["state"], "cooldown")

    def test_release_retry_keeps_lease_identity_and_does_not_repeat_commit(self):
        self.tick()
        self.client.items = []
        self.client.complete()
        original = self.client.market_command
        def command(operation, **kwargs):
            if operation == "MARKETEND":
                raise desktop.InputBusy("synthetic manual input")
            return original(operation, **kwargs)
        self.client.market_command = command
        self.assertTrue(self.tick())
        self.assertTrue(self.service.releasing)
        self.assertIsNotNone(self.service.scan)
        self.assertEqual(len(self.store.saved), 0)
        self.assertIn("已接收", self.service.status()["message"])
        self.client.market_command = original
        self.at += 4
        self.assertFalse(self.tick())
        self.assertIsNone(self.service.scan)
        self.assertEqual(len(self.store.saved), 1)
        self.assertFalse(self.run.stop.is_set())

    def test_failed_release_before_helper_job_keeps_original_helper_state(self):
        self.tick()
        run = helper_driver()
        run.market_service = self.service
        self.service._release = Mock(side_effect=desktop.InputBusy("synthetic"))
        original_run = run._run_id
        with self.assertRaises(MarketPending):
            run._job("query", "SCAN", None, 0, True)
        self.assertTrue(run.active)
        self.assertFalse(run.recovering)
        self.assertEqual(run._run_id, original_run)
        self.assertTrue(self.service.releasing)
        run.client.command.assert_not_called()

    def test_reload_during_partial_transfer_discards_then_restarts_in_new_session(self):
        self.tick()
        self.client.complete()
        self.tick()
        self.assertEqual(len(self.service.scan["items"]), 256)
        self.client.current["session"] = "fixture-reloaded"
        self.client.current["auctionMarket"] = export()
        before = len(self.client.commands)
        self.assertFalse(self.tick())
        self.assertEqual(self.store.saved, [])
        self.assertIsNone(self.service.scan)
        self.assertEqual(len(self.client.commands), before)
        self.assertAlmostEqual(self.service.status()["nextDue"], self.at + 3)
        self.at += 3
        self.assertTrue(self.tick())
        self.assertEqual(self.service.scan["session"], "fixture-reloaded")
        self.client.complete()
        self.tick()
        self.tick()
        self.assertEqual(len(self.store.saved), 1)
        self.assertEqual(len(self.store.saved[0]["items"]), 257)

    def test_stop_between_reload_and_retry_never_restarts_capture(self):
        self.tick()
        self.client.current["session"] = "fixture-reloaded"
        self.client.current["auctionMarket"] = export()
        self.tick()
        before = len(self.client.commands)
        self.run.stop.set()
        self.at += 60
        self.assertFalse(self.tick())
        self.assertEqual(len(self.client.commands), before)
        self.assertEqual(self.service.status()["nextDue"], 0)

    def test_repeated_session_changes_have_bounded_fast_retries(self):
        self.service.configure(False, 30)
        self.service.trigger()
        for index in range(4):
            self.assertTrue(self.tick())
            self.client.current.update(session=f"fixture-reload-{index}", auctionMarket=export())
            self.assertFalse(self.tick())
            self.at += 3
        self.assertFalse(self.service.forced.is_set())
        self.assertGreater(self.service.next_attempt - self.at, 1700)
        before = len(self.client.commands)
        self.at += 1801
        self.assertFalse(self.tick())
        self.assertEqual(len(self.client.commands), before)

    def test_initial_due_is_immediate_and_backoff_has_a_real_future_time(self):
        self.assertEqual(self.service.status()["nextDue"], 0)
        self.assertTrue(self.tick())
        self.service.next_attempt = self.at + 60
        self.assertAlmostEqual(self.service.status()["nextDue"], self.at + 60)
        self.service.stopped()
        self.assertEqual(self.service.status()["nextDue"], 0)

    def test_large_capture_reports_loading_progress_without_partial_commit(self):
        self.tick()
        self.client.current["auctionMarket"].update(status="scanning", readStage="loading", rowCount=256988,
            processedRows=256988, missingRows=2359, loadRequests=800)
        self.assertTrue(self.tick())
        self.assertIn("256,988", self.service.status()["message"])
        self.assertEqual(self.service.status()["progress"]["missingRows"], 2359)
        self.assertEqual(self.store.saved, [])

    def test_complete_prices_with_missing_names_report_naming_without_partial_commit(self):
        self.tick()
        self.client.current["auctionMarket"].update(status="scanning", readStage="loading", rowCount=266644,
            processedRows=266644, missingRows=0, nameMissing=1370)
        self.assertTrue(self.tick())
        status = self.service.status()
        self.assertIn("价格已读取完整", status["message"])
        self.assertIn("1,370", status["message"])
        self.assertEqual(status["progress"]["nameMissing"], 1370)
        self.assertEqual(self.store.saved, [])

    def test_released_snapshot_allows_helper_jobs_and_pages_after_house_closes(self):
        self.tick()
        self.client.complete()
        self.client.current["auctionMarket"]["queryReleased"] = True
        self.client.current["ah"] = False
        self.assertFalse(self.tick())
        self.assertTrue(self.service.status()["queryReleased"])
        retained = self.service.scan
        before = list(self.client.commands)
        self.service.before_job(self.run)
        self.assertIs(self.service.scan, retained)
        self.assertEqual(self.client.commands, before)
        self.assertFalse(self.tick())
        self.assertEqual(len(self.store.saved), 1)
        self.assertEqual(len(self.store.saved[0]["items"]), 257)

    def _block_commit(self):
        entered = threading.Event()
        def commit(*, cancelled, **payload):
            entered.set()
            while not cancelled():
                time.sleep(.005)
            raise MarketWriteCancelled("fixture cancellation before commit")
        self.store.commit_snapshot = commit
        self.tick()
        self.client.complete()
        self.client.current["auctionMarket"]["queryReleased"] = True
        self.assertFalse(self.tick(wait_storage=False))
        self.assertFalse(self.tick(wait_storage=False))
        self.assertTrue(entered.wait(1))
        return self.service._storage

    def test_slow_store_does_not_block_helper_or_start_a_second_capture_and_cancel_wins(self):
        task = self._block_commit()
        self.assertNotEqual(task.thread.ident, threading.get_ident())
        self.assertEqual(self.client.commands[-1][0], "MARKETEND")
        before = len(self.client.commands)
        self.service.trigger()
        started = time.monotonic()
        for _ in range(4):
            self.assertFalse(self.tick(wait_storage=False))
        self.assertLess(time.monotonic() - started, .25)
        self.assertEqual(len(self.client.commands), before)
        self.service.cancel()
        self.assertFalse(self.tick(wait_storage=False))
        self.assertTrue(task.done.wait(1))
        self.tick()
        self.assertEqual(self.service.status()["state"], "cancelled")
        self.assertEqual(self.store.saved, [])
        task.thread.join(1)
        self.assertFalse(task.thread.is_alive())

    def test_close_cancels_and_joins_the_single_writer(self):
        task = self._block_commit()
        self.service.close()
        self.assertFalse(task.thread.is_alive())
        self.assertEqual(self.store.saved, [])
        self.assertFalse(self.tick(wait_storage=False))

    def test_f12_stop_event_cancels_writer_without_waiting_for_another_worker_tick(self):
        task = self._block_commit()
        self.run.stop.set()
        self.assertTrue(task.done.wait(1))
        task.thread.join(1)
        self.assertTrue(task.cancelled.is_set())
        self.assertEqual(self.store.saved, [])

    def test_cancel_during_last_page_drops_old_payload_and_cannot_revive_on_trigger(self):
        self.tick()
        self.client.complete()
        self.client.current["auctionMarket"]["queryReleased"] = True
        self.tick()
        original = self.client.market_command
        def command(operation, **kwargs):
            result = original(operation, **kwargs)
            if operation == "MARKETPAGE":
                self.service.cancel()
            return result
        self.client.market_command = command
        self.assertFalse(self.tick())
        self.assertIsNone(self.service._pending_commit)
        self.assertFalse(self.tick())
        self.assertEqual(self.service.status()["state"], "cancelled")
        self.service.trigger()
        self.tick()
        self.assertEqual(self.store.saved, [])

    def test_immediate_market_job_after_last_page_cancel_cannot_commit_old_snapshot(self):
        self.tick()
        self.client.complete()
        self.client.current["auctionMarket"]["queryReleased"] = True
        self.tick()
        original = self.client.market_command
        def command(operation, **kwargs):
            result = original(operation, **kwargs)
            if operation == "MARKETPAGE":
                self.service.cancel()
            return result
        self.client.market_command = command
        self.assertFalse(self.tick())
        run = helper_driver()
        run.market_service, run.client = self.service, self.client
        run._job("explicit-after-cancel", "MARKETONLY", None, 0, True)
        self.assertIsNone(self.service.scan)
        self.tick()
        self.assertEqual(self.store.saved, [])

    def test_cancelled_release_failures_keep_bounded_retry_timing(self):
        self.tick()
        original = self.client.market_command
        attempts = []
        def command(operation, **kwargs):
            if operation == "MARKETEND":
                attempts.append(self.at)
                raise desktop.InputBusy("fixture release blocked")
            return original(operation, **kwargs)
        self.client.market_command = command
        self.service.cancel()
        self.assertTrue(self.tick())
        self.assertEqual(len(attempts), 1)
        self.assertFalse(self.service.cancelled.is_set())
        self.assertTrue(self.tick())
        self.assertTrue(self.tick())
        self.assertEqual(len(attempts), 1)
        self.at += 4
        self.tick()
        self.assertEqual(len(attempts), 2)
        self.at += 906
        self.assertFalse(self.tick())
        self.assertIsNone(self.service.scan)
        self.assertFalse(self.service.releasing)

    def test_helper_job_observes_fresh_release_before_next_market_poll(self):
        self.tick()
        self.client.current["auctionMarket"]["queryReleased"] = True
        before = list(self.client.commands)
        self.service.before_job(self.run)
        self.assertTrue(self.service.scan["queryReleased"])
        self.assertEqual(self.client.commands, before)

    def test_slow_hourly_prune_does_not_block_the_input_worker(self):
        entered = threading.Event()
        self.store.enabled = False
        def prune(*, cancelled):
            entered.set()
            while not cancelled():
                time.sleep(.005)
            raise MarketWriteCancelled("fixture prune cancelled")
        self.store.prune = prune
        self.service = MarketService(self.store, clock=lambda: self.at, monotonic=lambda: self.at)
        self.addCleanup(self.service.close)
        self.assertFalse(self.tick(wait_storage=False))
        self.assertTrue(entered.wait(1))
        started = time.monotonic()
        self.assertFalse(self.tick(wait_storage=False))
        self.assertLess(time.monotonic() - started, .25)
        self.assertEqual(self.client.commands, [])
        task = self.service._storage
        self.service.close()
        self.assertFalse(task.thread.is_alive())


class MarketProtocolTests(unittest.TestCase):
    def test_invalid_optional_market_data_does_not_break_trading_parser(self):
        value = snapshot()
        value["auctionMarket"] = export(items=[{"itemId": 1, "name": "x", "price": float("nan")}])
        parsed = desktop.parse_snapshot(json.dumps(value))
        self.assertIsNone(parsed["auctionMarket"])
        self.assertEqual(parsed["runId"], value["runId"])
        self.assertIn("marketError", parsed)

    def test_unhashable_status_and_huge_numbers_are_optional_lane_errors(self):
        for data in (export(status=[]), export(status={}), export(retryAfter=10**1000),
                     export(items=[{"itemId": 1, "name": "x", "price": 10**1000}])):
            value = snapshot()
            value["auctionMarket"] = data
            parsed = desktop.parse_snapshot(json.dumps(value))
            self.assertIsNone(parsed["auctionMarket"])
            self.assertEqual(parsed["runId"], value["runId"])

    def test_export_rejects_partial_page_and_nonfinite_or_duplicate_type(self):
        for changes in ({"version": True}, {"status": "bogus"}, {"retryAfter": float("inf")},
                        {"processedRows": -1}, {"missingRows": True}, {"loadRequests": 300001}, {"readStage": []},
                        {"nameMissing": True}, {"nameMissing": 100001}, {"queryReleased": 1}, {"queryReleased": None},
                        {"status": "complete", "scanId": "s", "marketKey": "m", "observedAt": 3,
                         "itemCount": 1, "pageCount": 1, "page": 1}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                parse_market_export(export(**changes))

    def test_command_is_session_and_exact_ack_bound_and_never_action_key(self):
        before = snapshot()
        before["telemetry"]["marketVersion"] = 1
        before["auctionMarket"] = export()
        after = copy.deepcopy(before)
        after.update(seq=2, ack="market-test")
        after["auctionMarket"] = export(status="queued", scanId="market-test")
        bridge = FakeBridge([before, after])
        desktop.ProtocolClient(bridge).market_command("MARKETSTART", request_id="market-test")
        self.assertEqual(bridge.commands, ["WAA1|market-test|MARKETSTART"])
        self.assertEqual(bridge.actions, 0)
        after["session"] = "other-session"
        bridge = FakeBridge([before, after])
        with self.assertRaises(MarketSessionChanged):
            desktop.ProtocolClient(bridge).market_command("MARKETSTART", request_id="market-test")

    def test_market_reconnect_does_not_rebind_trading_or_observe_ledger(self):
        before = snapshot(100, session="fixture-old")
        changed = snapshot(1, session="fixture-new")
        changed["telemetry"]["marketVersion"] = 1
        changed["auctionMarket"] = export()
        baseline = copy.deepcopy(changed)
        baseline["seq"] = 2
        reply = copy.deepcopy(changed)
        reply.update(seq=3, ack="market-reconnect")
        reply["auctionMarket"] = export(status="queued", scanId="market-reconnect")
        later = copy.deepcopy(changed)
        later["seq"] = 4
        bridge = FakeBridge([before, changed, baseline, reply, later])
        client = desktop.ProtocolClient(bridge)
        client.snapshot()
        client.ledger = Mock()
        client.on_snapshot = Mock()
        self.assertEqual(client.market_snapshot()["session"], "fixture-new")
        client.market_command("MARKETSTART", request_id="market-reconnect", expected_session="fixture-new")
        self.assertEqual(client.freshness.session, "fixture-old")
        self.assertEqual(client.freshness.seq, 100)
        client.ledger.observe.assert_not_called()
        client.on_snapshot.assert_not_called()
        with self.assertRaisesRegex(desktop.ValidationError, "会话已改变"):
            client.snapshot()
        self.assertEqual(bridge.actions, 0)

    def test_market_read_still_rejects_replayed_frame_in_same_session(self):
        bridge = FakeBridge([snapshot(1), snapshot(1)])
        client = desktop.ProtocolClient(bridge)
        client.market_snapshot()
        with self.assertRaisesRegex(desktop.ValidationError, "快照未更新"):
            client.market_snapshot()

    def test_unpaused_helper_poll_does_not_trade_while_market_occupies(self):
        run = helper_driver()
        value = snapshot(running=True, phase="ready", pending="buy", actionId="2")
        value["auctionMarket"] = export(status="scanning", scanId="s")
        run.client.snapshot.return_value = value
        run._poll()
        run.client.step.assert_not_called()
        run.bridge.jump.assert_not_called()
        self.assertTrue(run.active)

    def test_helper_poll_continues_while_released_snapshot_is_still_transferring(self):
        run = helper_driver()
        value = snapshot(running=True, phase="ready", pending="buy", actionId="2")
        value["auctionMarket"] = export(status="complete", scanId="s", queryReleased=True)
        value["telemetry"]["marketBusy"] = False
        run.client.snapshot.return_value = value
        run._wait_for_ah = Mock(return_value=True)
        run._poll()
        run._wait_for_ah.assert_called_once_with(value)
        run.client.step.assert_not_called()

    def test_end_and_retained_pause_cancel_storage_at_the_actual_entry_points(self):
        for operation in ("pause", "hold"):
            with self.subTest(operation=operation):
                run = helper_driver()
                run.market_service = Mock()
                getattr(run, operation)()
                run.market_service.cancel.assert_called_once_with()

    def test_explicit_market_only_does_not_reset_or_start_helper_run(self):
        run = helper_driver()
        run.market_service = Mock()
        previous_run = run._run_id
        run._job("explicit-market", "MARKETONLY", None, 0, True)
        run.market_service.trigger.assert_called_once_with()
        self.assertEqual(run._run_id, previous_run)
        run.client.command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
