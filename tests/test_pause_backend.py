"""Retained-run pause contracts and generation races, without game access."""
import threading
import unittest
from unittest.mock import Mock

import wow_auction.desktop as desktop
from tests.test_desktop import FakeBridge, snapshot
from tests.test_hot_update import driver
from tests.test_stop_recovery import StopBridge
from wow_auction.bridge.winbridge import BridgeError, InputStopped, ProcessChanged, SnapshotUnavailable, WindowsBridge


def paused(seq=1, **changes):
    return snapshot(seq, runPaused=True, runActive=True, automationStopped=True, **changes)


class PauseProtocolTests(unittest.TestCase):
    def test_stop_still_ignores_corrupt_retained_run_business_fields(self):
        before = snapshot(runId=None, runStartRequest=None, runActive="invalid", runPaused="invalid")
        after = snapshot(2, ack="stop-request", runId=None, runPaused="invalid")
        before["telemetry"]["pauseResumeVersion"] = "invalid"
        after["telemetry"]["pauseResumeVersion"] = "invalid"
        bridge = StopBridge([before, after])
        result = desktop.ProtocolClient(bridge).stop_automation("stop-request")
        self.assertEqual(bridge.commands, ["WAA1|stop-request|STOP"])
        self.assertIn("stopAuditError", result)

    def test_hold_is_exact_and_keeps_confirmed_totals(self):
        bridge = StopBridge([snapshot(1, running=True, spent=40, buyCount=4),
                             paused(2, ack="hold-request", spent=40, buyCount=4)])
        result = desktop.ProtocolClient(bridge).hold_automation("hold-request", "fixture-run")
        self.assertEqual(bridge.commands, ["WAA1|hold-request|HOLDALL"])
        self.assertEqual((result["runId"], result["runActive"], result["runPaused"]), ("fixture-run", True, True))
        self.assertEqual(bridge.actions, 0)

    def test_hold_rejects_wrong_ack_session_run_and_any_unfinished_work(self):
        for changes in ({"ack": "other"}, {"session": "other"}, {"seq": 1},
                        {"running": True}, {"transaction": True},
                        {"unknown": True}, {"phase": "scanning"}, {"error": "failed"}, {"pending": "buy"},
                        {"automationStopped": False}):
            value = paused(2, ack="hold-request")
            value.update(changes)
            bridge = StopBridge([snapshot(1, running=True), value])
            with self.subTest(changes=changes), self.assertRaises(desktop.ValidationError):
                desktop.ProtocolClient(bridge).hold_automation("hold-request", "fixture-run")

    def test_old_plugin_and_wrong_run_receive_no_legacy_hold(self):
        for value in (snapshot(), snapshot(runId="other")):
            value["telemetry"]["pauseResumeVersion"] = 0 if value["runId"] == "fixture-run" else 1
            value["telemetry"].pop("universalPauseVersion")
            bridge = StopBridge([value])
            with self.assertRaises(desktop.ValidationError):
                desktop.ProtocolClient(bridge).hold_automation("hold-request", "fixture-run")
            self.assertEqual(bridge.commands, [])

    def test_pending_start_can_only_adopt_its_exact_start_receipt(self):
        bridge = StopBridge([snapshot(runStartRequest="start-request"), paused(2, ack="hold-request", runStartRequest="start-request")])
        result = desktop.ProtocolClient(bridge).hold_automation("hold-request", "", start_request="start-request")
        self.assertEqual(result["runId"], "fixture-run")
        bridge = StopBridge([snapshot(runStartRequest="other"), paused(2, ack="hold-request", runStartRequest="other")])
        result = desktop.ProtocolClient(bridge).hold_automation("hold-request", "", start_request="start-request")
        self.assertFalse(result["pauseRunMatched"])
        self.assertEqual(bridge.commands, ["WAA1|hold-request|HOLDALL"])

    def test_paused_run_rejects_automatic_resume_and_scan(self):
        for operation in ("RESUME", "SCAN"):
            bridge = FakeBridge([paused()])
            with self.subTest(operation=operation), self.assertRaisesRegex(desktop.ValidationError, "暂停"):
                desktop.ProtocolClient(bridge).command(operation, run_id="fixture-run")
            self.assertEqual(bridge.commands, [])

    def test_old_pause_capability_cannot_start_or_resume(self):
        for operation in ("START", "RESUME"):
            value = snapshot()
            value["telemetry"].pop("pauseResumeVersion")
            bridge = FakeBridge([value])
            with self.subTest(operation=operation), self.assertRaisesRegex(desktop.ValidationError, "更新插件"):
                desktop.ProtocolClient(bridge).command(operation, run_id="fixture-run", resume_paused=True)
            self.assertEqual(bridge.commands, [])

    def test_stop_channel_only_adds_bound_hold_and_stays_latched(self):
        bridge = object.__new__(WindowsBridge)
        bridge.stop = threading.Event()
        bridge.stop.set()
        bridge.send_command = Mock()
        bridge.send_stop("WAA1|pause|HOLD|fixture:run:1")
        for command in ("WAA1|pause|HOLD", "WAA1|pause|HOLD|", "WAA1|pause|HOLD|run|extra",
                        "WAA1|pause|RESUME|run", "WAA1|pause|HOLD|bad\nrun", "WAA1|pause|ARM|1"):
            with self.subTest(command=command), self.assertRaises(BridgeError):
                bridge.send_stop(command)
        bridge.send_command.assert_called_once_with("WAA1|pause|HOLD|fixture:run:1")
        self.assertTrue(bridge.stop.is_set())

    def test_universal_pause_stops_without_creating_or_claiming_a_run(self):
        for run_id, active in (("", False), ("old-ended", False), ("other-running", True)):
            before = snapshot(runId=run_id, runActive=active, runStartRequest="other")
            after = snapshot(2, runId=run_id, runStartRequest="other", ack="universal",
                             runActive=active, runPaused=active, automationStopped=True)
            bridge = StopBridge([before, after])
            with self.subTest(run_id=run_id):
                result = desktop.ProtocolClient(bridge).hold_automation("universal", "expected-run")
                self.assertFalse(result["pauseRunMatched"])
                self.assertEqual(bridge.commands, ["WAA1|universal|HOLDALL"])
                self.assertEqual(bridge.actions, 0)

    def test_legacy_matching_run_still_uses_bound_hold(self):
        before, after = snapshot(), paused(2, ack="legacy")
        for value in (before, after):
            value["telemetry"].pop("universalPauseVersion")
        bridge = StopBridge([before, after])
        self.assertTrue(desktop.ProtocolClient(bridge).hold_automation("legacy", "fixture-run")["runPaused"])
        self.assertEqual(bridge.commands, ["WAA1|legacy|HOLD|fixture-run"])

    def test_corrupt_run_fields_never_block_global_stop_but_forbid_claiming_or_continue(self):
        for changes in ({"runId": None}, {"runStartRequest": 7}, {"runActive": "invalid"},
                        {"runPaused": []}, {"runId": "different"}, {"runPaused": False}):
            before, after = snapshot(), paused(2, ack="corrupt-pause")
            if changes.get("runId") == "different" or changes.get("runPaused") is False:
                after.update(changes)
            else:
                before.update(changes)
                after.update(changes)
            bridge = StopBridge([before, after])
            with self.subTest(changes=changes):
                result = desktop.ProtocolClient(bridge).hold_automation("corrupt-pause", "fixture-run")
                self.assertEqual(bridge.commands, ["WAA1|corrupt-pause|HOLDALL"])
                self.assertFalse(result["pauseIdentityValid"] or result["pauseRunMatched"])
                self.assertTrue(result["automationStopped"])
                run = driver()
                run.hold()
                run.client.hold_automation.return_value = result
                run._service_game_stop()
                self.assertTrue(run.pause_confirmed and run._retained_run["resumeBlocked"])
                run.submit("RESUME", generation=run.generation)
                with self.assertRaisesRegex(desktop.ValidationError, "身份无法恢复"):
                    run._job(*run.jobs.get_nowait())
                run.client.command.assert_not_called()

    def test_legacy_hold_still_rejects_corrupt_run_identity_before_input(self):
        for changes in ({"runId": None}, {"runStartRequest": 7}):
            before = snapshot(**changes)
            before["telemetry"].pop("universalPauseVersion")
            bridge = StopBridge([before])
            with self.subTest(changes=changes), self.assertRaises(desktop.ValidationError):
                desktop.ProtocolClient(bridge).hold_automation("legacy", "fixture-run")
            self.assertEqual(bridge.commands, [])

    def test_universal_pause_capability_is_required_for_new_start_or_resume(self):
        for operation in ("START", "RESUME"):
            value = snapshot()
            value["telemetry"].pop("universalPauseVersion")
            bridge = FakeBridge([value])
            with self.subTest(operation=operation), self.assertRaisesRegex(desktop.ValidationError, "全阶段"):
                desktop.ProtocolClient(bridge).command(operation, run_id="fixture-run", resume_paused=True)
            self.assertEqual(bridge.commands, [])

    def test_universal_stop_channel_rejects_extra_fields_and_preserves_latch(self):
        bridge = object.__new__(WindowsBridge)
        bridge.stop = threading.Event()
        bridge.stop.set()
        bridge.send_command = Mock()
        bridge.send_stop("WAA1|pause|HOLDALL")
        bridge.send_command.assert_called_once_with("WAA1|pause|HOLDALL")
        for command in ("WAA1|pause|HOLDALL|run", "WAA1|pause|HOLDALL|", "WAA1|pause|RESUME"):
            with self.subTest(command=command), self.assertRaises(BridgeError):
                bridge.send_stop(command)
        self.assertTrue(bridge.stop.is_set())


class PauseDriverTests(unittest.TestCase):
    def held(self, confirmed=True):
        run = driver()
        generation = run.hold()
        if confirmed:
            run.client.hold_automation.return_value = paused(2)
            run._service_game_stop()
        return run, generation

    def test_hold_keeps_run_and_progress_and_repeated_click_is_idempotent(self):
        run, generation = self.held()
        run.accounting = Mock()
        self.assertEqual(run.hold(), generation)
        run._freeze_run_progress()
        run.accounting.close_run_progress.assert_not_called()
        self.assertTrue(run.paused and run.pause_confirmed and run.stop.is_set())
        self.assertFalse(run.active)
        self.assertEqual(run._run_id, "fixture-run")
        run.client.stop_automation.assert_not_called()

    def test_waiting_for_auction_without_run_retains_only_local_start_intent(self):
        run = driver()
        run._run_id = ""
        run._starting = {"request": "waiting-start", "submitted": False}
        generation = run.hold()
        no_run = snapshot(2, runId="", runStartRequest="", runActive=False, automationStopped=True, ah=False)
        run.client.hold_automation.return_value = no_run
        run._service_game_stop()
        self.assertTrue(run.pause_confirmed and run.stop.is_set() and not run.active)
        self.assertEqual(run._retained_run["runId"], "")
        run.client.command.assert_not_called()
        run.client.snapshot.return_value = no_run
        run.submit("RESUME", generation=generation)
        run._job(*run.jobs.get_nowait())
        self.assertTrue(run.active and run.waiting_ah and not run.paused and not run.stop.is_set())
        self.assertEqual(run._starting["request"], "waiting-start")
        run.client.command.assert_not_called()

    def test_queued_start_before_worker_can_pause_and_only_explicit_continue_starts(self):
        run = driver()
        run._run_id, run._starting = "", None
        run.active = False
        request = run.submit("START", run.config)
        generation = run.hold()
        self.assertEqual(run._retained_run["starting"]["request"], request)
        run._cancel_queued(keep_from_generation=generation)
        run.client.hold_automation.return_value = snapshot(2, runId="", runActive=False, runStartRequest="")
        run._service_game_stop()
        run.client.snapshot.return_value = snapshot(3, runId="", runActive=False, runStartRequest="")
        def started(name, *args, **kwargs):
            if name == "CONFIG":
                return snapshot(4, configAck="config", runId="", runActive=False)
            self.assertEqual(name, "START")
            return snapshot(5, running=True, runId="new-run", runStartRequest=request)
        run.client.command.side_effect = started
        run.submit("RESUME", generation=generation)
        run._job(*run.jobs.get_nowait())
        self.assertTrue(run.active and not run.paused)
        self.assertEqual(run._run_id, "new-run")
        self.assertEqual([call.args[0] for call in run.client.command.call_args_list], ["CONFIG", "START"])

    def test_submitted_start_is_recognized_by_its_receipt_then_resumes_same_run(self):
        run = driver()
        run._run_id = ""
        start = run._starting = {"request": "in-flight-start", "submitted": False}
        generation = run.hold()
        start["submitted"] = True  # START finished submission after the local pause click.
        run.client.hold_automation.return_value = paused(2, runStartRequest="in-flight-start")
        run._service_game_stop()
        self.assertTrue(run.pause_confirmed)
        self.assertEqual(run._run_id, "fixture-run")
        run.client.command.return_value = snapshot(4, running=True)
        run.submit("RESUME", generation=generation)
        run._job(*run.jobs.get_nowait())
        self.assertEqual(run.client.command.call_args.args[0], "RESUME")

    def test_unmatched_run_is_paused_but_never_claimed_and_can_be_ended(self):
        for submitted in (False, True):
            run = driver()
            expected = "fixture-run" if not submitted else ""
            run._run_id = expected
            if submitted:
                run._starting = {"request": "submitted", "submitted": True}
            generation = run.hold()
            run.client.hold_automation.return_value = paused(2, runId="other-run", runStartRequest="other")
            run._service_game_stop()
            self.assertTrue(run.pause_confirmed and run._retained_run["resumeBlocked"])
            self.assertEqual(run._run_id, expected)
            run.submit("RESUME", generation=generation)
            with self.assertRaisesRegex(desktop.ValidationError, "身份无法恢复"):
                run._job(*run.jobs.get_nowait())
            self.assertTrue(run.pause_confirmed and run.stop.is_set())
            run.client.command.assert_not_called()
            run.pause()
            self.assertFalse(run.paused)

    def test_exhausted_offline_pause_can_be_retried_without_releasing_stop(self):
        run, generation = self.held(False)
        run.client.hold_automation.side_effect = SnapshotUnavailable("offline")
        for _ in range(3):
            run._game_stop["next"] = 0
            run._service_game_stop()
        self.assertEqual(run._game_stop["attempts"], 3)
        self.assertTrue(run.paused and not run.pause_confirmed and run.stop.is_set())
        self.assertEqual(run.retry_pause(), generation)
        self.assertEqual(run._game_stop["attempts"], 0)
        request = run._game_stop["request"]
        self.assertEqual(run.retry_pause(), generation)
        self.assertEqual(run._game_stop["request"], request)
        run.client.hold_automation.side_effect = None
        run.client.hold_automation.return_value = paused(3)
        run._service_game_stop()
        self.assertTrue(run.pause_confirmed and run.stop.is_set())
        run.client.command.assert_not_called()

    def settled_offline_pause(self):
        run, generation = self.held(False)
        run.client.hold_automation.side_effect = SnapshotUnavailable("offline")
        for _ in range(3):
            run._game_stop["next"] = 0
            run._service_game_stop()
        self.assertTrue(run.stop_settled_unconfirmed and run.pause_reconfirmable)
        run.client.hold_automation.side_effect = None
        return run, generation

    def test_archived_pause_continue_reconfirms_hold_before_releasing_stop_and_preserves_run(self):
        run, generation = self.settled_offline_pause()
        run.ledger.state.update(spent=7, buyCount=2, bought={"3372": 2})
        def held_again(*_):
            self.assertTrue(run.stop.is_set())
            self.assertFalse(run.pause_confirmed)
            run.client.command.assert_not_called()
            return paused(4)
        run.client.hold_automation.side_effect = held_again
        run.client.command.return_value = snapshot(5, running=True, spent=7, buyCount=2)
        run.submit("RESUME", generation=generation)
        result = run._job(*run.jobs.get_nowait())
        self.assertTrue(run.active and not run.paused and not run.stop.is_set())
        self.assertEqual((run._run_id, result["runId"]), ("fixture-run", "fixture-run"))
        self.assertEqual((run.ledger.state["spent"], run.ledger.state["buyCount"]), (7, 2))
        self.assertEqual(run.ledger.state["bought"], {"3372": 2})
        self.assertEqual([entry.args[0] for entry in run.client.command.call_args_list], ["RESUME"])

    def test_archived_pause_does_not_forge_ack_when_reconfirmation_fails(self):
        run, generation = self.settled_offline_pause()
        run.client.hold_automation.side_effect = SnapshotUnavailable("still offline")
        run.submit("RESUME", generation=generation)
        with self.assertRaises(SnapshotUnavailable):
            run._job(*run.jobs.get_nowait())
        self.assertTrue(run.paused and run.stop.is_set())
        self.assertFalse(run.pause_confirmed or run.active)
        self.assertFalse(run._retained_run.get("resume_request"))
        run.client.command.assert_not_called()

    def test_archived_pause_cannot_resume_with_wrong_run_or_new_stop_during_hold(self):
        for change in ("other-run", "f12", "end"):
            with self.subTest(change=change):
                run, generation = self.settled_offline_pause()
                def held_again(*_):
                    if change == "f12":
                        run.emergency.cancel_requests()
                        run.emergency.latched.set()
                    elif change == "end":
                        run.pause()
                    return paused(4, runId="other" if change == "other-run" else "fixture-run")
                run.client.hold_automation.side_effect = held_again
                run.submit("RESUME", generation=generation)
                with self.assertRaises((desktop.ValidationError, InputStopped)):
                    run._job(*run.jobs.get_nowait())
                self.assertFalse(run.active)
                self.assertTrue(run.stop.is_set())
                run.client.command.assert_not_called()

    def test_unarchived_local_intent_keeps_archived_pause_resume_locked(self):
        run, generation = self.settled_offline_pause()
        run.ledger.state["pending"] = {"pending": "sell", "actionId": "unarchived"}
        self.assertFalse(run.pause_reconfirmable)
        with self.assertRaises(desktop.ValidationError):
            run.submit("RESUME", generation=generation)
        run.client.command.assert_not_called()

    def test_scan_in_flight_can_pause_then_continue_stays_idle_without_start_or_resume(self):
        run = driver()
        run.active = False
        run._requested_start = {"request": "already-completed-old-start", "submitted": True}
        def scanned(name, *args, **kwargs):
            if name == "SCAN":
                run.hold()
            return snapshot(2)
        run.client.command.side_effect = scanned
        with self.assertRaises(InputStopped):
            run._job("scan", "SCAN", None, 0, True)
        self.assertTrue(run.paused and run.stop.is_set())
        self.assertIsNone(run._retained_run["starting"])
        generation = run.generation
        run.client.hold_automation.return_value = paused(3, runId="other-run")
        run._service_game_stop()
        self.assertTrue(run.pause_confirmed)
        run.client.command.reset_mock()
        run.submit("RESUME", generation=generation)
        run._job(*run.jobs.get_nowait())
        self.assertFalse(run.active or run.paused)
        self.assertTrue(run.stop.is_set())
        run.client.command.assert_not_called()

    def test_pause_and_continue_keep_existing_bridge_even_before_start_config_was_applied(self):
        run = driver()
        run._run_id = ""
        run._starting = {"request": "chosen-game", "submitted": False}
        original = run.bridge
        generation = run.hold()
        run.client.hold_automation.return_value = snapshot(2, runId="", runStartRequest="", runActive=False)
        run._service_game_stop()
        run._ensure_bridge.assert_not_called()
        self.assertIs(run.bridge, original)
        run.client.snapshot.return_value = snapshot(3, runId="", runStartRequest="", runActive=False, ah=False)
        run.submit("RESUME", generation=generation)
        run._job(*run.jobs.get_nowait())
        run._ensure_bridge.assert_not_called()
        self.assertIs(run.bridge, original)

    def test_pause_reconnects_to_retained_start_config_and_rechecks_stop_generation(self):
        from dataclasses import replace
        run = driver()
        run._run_id = ""
        run._starting = {"request": "chosen-game", "submitted": False}
        selected = replace(run.config, game_exe="C:/selected/Wow.exe")
        run.desired_config = selected
        run.hold()
        run.desired_config = replace(run.config, game_exe="C:/later-edit/Wow.exe")
        run.bridge = None
        run.client.hold_automation.return_value = snapshot(2, runId="", runStartRequest="", runActive=False)
        run._service_game_stop()
        run._ensure_bridge.assert_called_once_with(selected)
        self.assertTrue(run.pause_confirmed)
        run = driver()
        run.hold()
        run.bridge = None
        run._ensure_bridge.side_effect = lambda config: run.pause()
        run._service_game_stop()
        run.client.hold_automation.assert_not_called()

    def test_old_pause_or_continue_notice_cannot_overwrite_a_newer_pause(self):
        run, generation = self.held()
        run._retained_run["resume_request"] = "in-flight-continue"
        newer = run.hold()
        self.assertGreater(newer, generation)
        while not run.notices.empty():
            run.notices.get_nowait()
        run._pause_notice("running", expected_generation=generation)
        run._pause_notice("paused", expected_generation=generation)
        self.assertTrue(run.notices.empty())
        self.assertTrue(run.paused and not run.pause_confirmed)

    def test_generation_status_keeps_legacy_text_and_filters_stale_notifications(self):
        run = driver()
        run.notify = desktop.Driver.notify.__get__(run, desktop.Driver)
        run.notify("legacy status")
        self.assertEqual(run.notices.get_nowait(), ("status", "legacy status"))
        run.notify("current status", generation=run.generation)
        self.assertEqual(run.notices.get_nowait(), ("status", {"generation": run.generation, "text": "current status"}))
        run.notify("stale continue", generation=run.generation - 1)
        self.assertTrue(run.notices.empty())

    def test_pause_during_resume_schedule_never_emits_late_running_status(self):
        run, generation = self.held()
        run.notify = desktop.Driver.notify.__get__(run, desktop.Driver)
        run.client.command.return_value = snapshot(4, running=True)
        run._schedule_jump = Mock(side_effect=run.hold)
        run.submit("RESUME", generation=generation)
        while not run.notices.empty():
            run.notices.get_nowait()
        run._job(*run.jobs.get_nowait())
        self.assertTrue(run.paused and not run.pause_confirmed and run.stop.is_set())
        self.assertGreater(run.generation, generation)
        statuses = []
        while not run.notices.empty():
            kind, value = run.notices.get_nowait()
            if kind == "status":
                statuses.append(value)
        self.assertTrue(statuses)
        self.assertTrue(all(value["generation"] == run.generation for value in statuses))
        self.assertTrue(any("正在确认游戏侧完整暂停" in value["text"] for value in statuses))
        self.assertFalse(any("已继续" in value["text"] for value in statuses))

    def test_new_pause_between_hold_notice_and_status_discards_old_confirmation_text(self):
        run, generation = self.held(False)
        run.notify = desktop.Driver.notify.__get__(run, desktop.Driver)
        run.client.hold_automation.return_value = paused(2)
        original = run._pause_notice
        def repause_after_notice(state, **kwargs):
            original(state, **kwargs)
            if state == "paused":
                run.submit("RESUME", generation=generation)
                run.hold()
        run._pause_notice = repause_after_notice
        while not run.notices.empty():
            run.notices.get_nowait()
        run._service_game_stop()
        self.assertTrue(run.paused and not run.pause_confirmed)
        statuses = []
        while not run.notices.empty():
            kind, value = run.notices.get_nowait()
            if kind == "status":
                statuses.append(value)
        self.assertFalse(any("本轮暂停已确认" in value["text"] for value in statuses))
        self.assertEqual(statuses[-1]["generation"], run.generation)

    def test_explicit_new_start_can_replace_persistent_paused_run(self):
        run = driver()
        run._starting = {"request": "fresh-start", "submitted": False}
        run._start_once = Mock(return_value=snapshot(2, running=True, runId="fresh-run"))
        run._run_id = "fresh-run"
        result = run._recover_state(paused())
        self.assertEqual(result["runId"], "fresh-run")
        run._start_once.assert_called_once()
        run.client.command.assert_not_called()

    def test_no_continue_before_exact_pause_ack_or_after_offline(self):
        run, generation = self.held(False)
        run.client.hold_automation.side_effect = SnapshotUnavailable("offline")
        run._service_game_stop()
        with self.assertRaises(desktop.ValidationError):
            run.submit("RESUME", generation=generation)
        self.assertTrue(run.paused)
        self.assertFalse(run.pause_confirmed)
        run.client.command.assert_not_called()

    def test_only_explicit_resume_unlatches_and_preserves_run(self):
        run, generation = self.held()
        run.client.command.return_value = snapshot(4, running=True)
        request = run.submit("RESUME", generation=generation)
        result = run._job(*run.jobs.get_nowait())
        self.assertTrue(run.active)
        self.assertFalse(run.stop.is_set() or run.paused)
        self.assertEqual((result["runId"], run._run_id), ("fixture-run", "fixture-run"))
        run.client.command.assert_called_once()
        self.assertEqual(run.client.command.call_args.args[0], "RESUME")
        self.assertTrue(run.client.command.call_args.kwargs["resume_paused"])
        self.assertEqual(run.client.hold_automation.call_count, 2)

    def test_double_continue_and_queued_scan_are_rejected(self):
        run, generation = self.held()
        run.submit("RESUME", generation=generation)
        for operation in ("RESUME", "SCAN", "START"):
            with self.subTest(operation=operation), self.assertRaises(desktop.ValidationError):
                run.submit(operation, generation=generation)
        run.client.command.assert_not_called()

    def test_stop_or_repause_during_resume_never_activates_late_ack(self):
        for action in ("stop", "pause"):
            run, generation = self.held()
            run.submit("RESUME", generation=generation)
            job = run.jobs.get_nowait()
            def late_ack(*args, **kwargs):
                run.pause() if action == "stop" else run.hold()
                return snapshot(4, running=True)
            run.client.command.side_effect = late_ack
            with self.subTest(action=action), self.assertRaises(InputStopped):
                run._job(*job)
            self.assertFalse(run.active)
            self.assertTrue(run.stop.is_set())
            self.assertEqual(run._game_stop["operation"], "STOP" if action == "stop" else "HOLD")
            self.assertEqual(run.paused, action == "pause")

    def test_end_or_f12_turns_hold_into_complete_stop(self):
        for action in ("end", "f12"):
            run, generation = self.held()
            if action == "end":
                run.pause()
            else:
                run.emergency.latched.set()
                run.emergency.generation += 1
                run._queue_game_stop(run.generation)
            run.client.stop_automation.return_value = snapshot(3, runActive=False)
            run._service_game_stop()
            self.assertFalse(run.paused or run.pause_confirmed)
            run.client.stop_automation.assert_called_once()
            self.assertEqual(run._game_stop["operation"], "STOP")

    def test_process_change_while_holding_rebuilds_only_the_stop_channel(self):
        run, generation = self.held(False)
        old_bridge, old_client = run.bridge, run.client
        old_bridge.close = Mock()
        old_client.hold_automation.side_effect = ProcessChanged("process replaced")
        run._service_game_stop()
        old_bridge.close.assert_called_once()
        self.assertIsNone(run.bridge)
        self.assertIsNone(run.client)
        self.assertTrue(run.paused and run.stop.is_set())
        self.assertEqual(run._run_id, "fixture-run")
        new_bridge, new_client = Mock(), Mock()
        new_client.hold_automation.return_value = paused(3, session="restarted")
        def reconnect(config):
            run.bridge, run.client = new_bridge, new_client
        run._ensure_bridge.side_effect = reconnect
        run._game_stop["next"] = 0
        run._service_game_stop()
        self.assertTrue(run.pause_confirmed and not run.active and run.stop.is_set())
        new_client.command.assert_not_called()
        old_client.command.assert_not_called()

    def test_process_change_during_continue_keeps_run_and_needs_another_explicit_click(self):
        run, generation = self.held()
        old_bridge, old_client = run.bridge, run.client
        old_bridge.close = Mock()
        old_client.hold_automation.side_effect = ProcessChanged("process replaced")
        run.submit("RESUME", generation=generation)
        with self.assertRaises(ProcessChanged):
            run._job(*run.jobs.get_nowait())
        old_bridge.close.assert_called_once()
        self.assertTrue(run.paused and not run.pause_confirmed and run.stop.is_set())
        self.assertIsNone(run.client)
        self.assertEqual(run._game_stop["operation"], "HOLD")
        self.assertEqual(run._run_id, "fixture-run")
        new_bridge, new_client = Mock(), Mock()
        new_client.hold_automation.return_value = paused(3, session="restarted")
        new_client.command.return_value = snapshot(4, session="restarted", running=True)
        def reconnect(config):
            run.bridge, run.client = new_bridge, new_client
        run._ensure_bridge.side_effect = reconnect
        run._service_game_stop()
        self.assertTrue(run.pause_confirmed and run.stop.is_set() and not run.active)
        new_client.command.assert_not_called()
        run.submit("RESUME", generation=generation)
        run._job(*run.jobs.get_nowait())
        self.assertTrue(run.active and not run.paused and not run.stop.is_set())
        new_client.command.assert_called_once()


if __name__ == "__main__":
    unittest.main()
