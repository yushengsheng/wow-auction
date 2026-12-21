"""Mailbox interaction on synthetic addon frames, with no game or system input."""
import json
import math
import threading
import unittest
from unittest.mock import Mock

from tests import test_reentry_lua as lua_fixture
from tests import test_window_recovery as windows_fixture
from wow_auction.bridge.winbridge import InputBusy, InputStopped
from wow_auction.reentry_service import ReentryClient, ReentryError, mailbox_step, pickup_available


def frame(seq, *, ah=False, target=False, search=False, facing=1.67, mailbox=False, opened=False):
    pickup = dict(version=1, auctionShown=ah, searchFocused=search, targetFree=not target, idle=True,
                  mailbox=mailbox, facing=facing, escapeValid=True, interactValid=True,
                  leftValid=True, rightValid=True)
    reentry = dict(version=1, inWorld=True, safePosition=True, alive=True, inCombat=False, focused=search,
                   targetAuctioneer=target, targetInRange=target, interactKeyValid=True, targetBound=False,
                   mapId=1453, x=.614423, y=.705438, pickup=pickup)
    telemetry = dict(mailVersion=1, mailOpen=opened, mailBusy=False, merchantBusy=False, marketBusy=False,
                     manualBusy=False, uiBusy=False, receiverReady=False, receiverNonce="", bootstrapActive=False)
    return dict(session="session", seq=seq, runId="held", ah=ah, runActive=True, automationStopped=True,
                runPaused=True, running=False, phase="idle", pendingTx={}, transaction=False, unknown=False,
                fatalError=False, error="", pending="", actionId="", reentry=reentry, telemetry=telemetry,
                mail={"open": opened}, inventory=dict(identity="fixture", bagAt=1, mailKnown=True,
                    mailExpiresAt=10**12, items=[dict(itemId=3371, bag=0, mail=3)]))


class PickupInteractionTests(unittest.TestCase):
    def client(self, frames, **kwargs):
        bridge = Mock()
        bridge.read_snapshot.side_effect = [json.dumps(v) for v in frames]
        return ReentryClient(bridge, sleep=lambda _: None, **kwargs)

    def actions(self, client):
        return [call.args[1] for call in client.bridge.mailbox_key.call_args_list]

    def test_search_box_then_clear_auctioneer_and_interact_once_without_turn(self):
        deferred = frame(4, mailbox=True)
        deferred.pop("inventory")
        deferred["inventoryDeferred"] = True
        client = self.client([frame(2, ah=True, target=True, search=True), frame(3, target=True, mailbox=True),
                              deferred, frame(5, mailbox=True), frame(6, opened=True)])
        self.assertTrue(client.open_mailbox(frame(1, ah=True), 3371))
        self.assertEqual(self.actions(client), ["search", "clear", "interact"])
        client.bridge.send_command.assert_not_called()

    def test_money_collection_opens_mailbox_without_item_inventory_requirement(self):
        current = frame(1, ah=True)
        current.pop("inventory")
        client = self.client([frame(2, ah=True), frame(3, mailbox=True), frame(4, opened=True)])
        self.assertTrue(client.open_mailbox_for_money(current))
        self.assertEqual(self.actions(client), ["close", "interact"])

    def test_verified_explicit_mailbox_takes_priority_at_any_angle(self):
        target = frame(3, facing=0.1)
        target["reentry"]["pickup"].update(hardMailbox=True, targetFree=False, mailReady=False)
        client = self.client([frame(2, ah=True), target, frame(4, opened=True)])
        self.assertTrue(client.open_mailbox(frame(1, ah=True), 3371))
        self.assertEqual(self.actions(client), ["close", "interact"])

    def test_calibrated_point_aligns_across_zero_waits_for_camera_then_clicks_once(self):
        def aligned(seq, facing, ready):
            item = frame(seq, facing=facing)
            item["reentry"]["pickup"]["point"] = dict(left=.4, top=.55, facing=.12, cameraReady=ready)
            return item
        client = self.client([frame(2, ah=True), aligned(3, 6.2, False), aligned(4, .1, False),
                              aligned(5, .12, False), aligned(6, .12, True), aligned(7, .12, True),
                              frame(8, opened=True)])
        self.assertTrue(client.open_mailbox(frame(1, ah=True), 3371))
        self.assertEqual(self.actions(client), ["close", "left", "point"])
        with self.assertRaises(ReentryError):
            mailbox_step(aligned(2, 1, False), 4)

    def test_turn_direction_shortest_path_and_confirmation_after_release(self):
        for facing, key in ((1.67, "left"), (5.5, "right"), (.02, "right")):
            action, seconds = mailbox_step(frame(1, facing=facing), 1)
            self.assertEqual(action, key)
            self.assertAlmostEqual(seconds * math.pi, abs(math.remainder(3.26 - facing, math.tau)))
            self.assertLessEqual(seconds, 1)
            client = self.client([frame(2, ah=True), frame(3, facing=facing), frame(4, facing=facing),
                                  frame(5, mailbox=True), frame(6, facing=3.26, mailbox=True), frame(7, opened=True)])
            self.assertTrue(client.open_mailbox(frame(1, ah=True), 3371))
            self.assertEqual(self.actions(client), ["close", key, "interact"])

    def test_turn_uses_the_client_speed(self):
        value = frame(1, facing=0)
        value["reentry"]["pickup"].update(turnSpeed=90, point=dict(left=.4, top=.55, facing=math.pi/2))
        self.assertEqual(mailbox_step(value, 0), ("left", 1))

    def test_late_soft_target_does_not_need_a_direction_key(self):
        client = self.client([frame(2, ah=True), frame(3), frame(4, mailbox=True), frame(5, opened=True)])
        self.assertTrue(client.open_mailbox(frame(1, ah=True), 3371))
        self.assertEqual(self.actions(client), ["close", "interact"])

    def test_initial_inventory_must_confirm_both_counts_and_unexpired_mail(self):
        for key, value in (("bagAt", 0), ("mailKnown", False), ("mailExpiresAt", 1),
                           ("items", [dict(itemId=3371, bag=1, mail=5)]),
                           ("items", [dict(itemId=3371, bag=0, mail=0)])):
            current = frame(1, ah=True)
            current["inventory"][key] = value
            self.assertFalse(pickup_available(current, 3371))
            client = self.client([])
            with self.assertRaises(ReentryError):
                client.open_mailbox(current, 3371)
            self.assertEqual(self.actions(client), [])

    def test_new_delivery_can_trigger_a_scan_only_for_the_missing_item(self):
        current = frame(1, ah=True)
        current["inventory"].update(mailKnown=False, items=[])
        current["pickupDeliveryId"] = 3371
        self.assertTrue(pickup_available(current, 3371))
        self.assertFalse(pickup_available(current, 3372))
        current["inventory"]["items"] = [dict(itemId=3371, bag=1)]
        self.assertFalse(pickup_available(current, 3371))

    def test_old_addon_other_ui_binding_position_or_unsafe_state_sends_nothing(self):
        for path, bad in (("reentry.pickup", None), ("reentry.pickup.version", True),
                          ("reentry.focused", True), ("reentry.pickup.escapeValid", False),
                          ("reentry.pickup.interactValid", False), ("reentry.pickup.idle", False),
                          ("reentry.mapId", 84), ("reentry.x", .62), ("reentry.inCombat", True),
                          ("runPaused", False), ("running", True), ("runId", ""),
                          ("transaction", True), ("telemetry.marketBusy", True),
                          ("telemetry.receiverReady", True), ("mail.open", True)):
            current = frame(1, ah=True)
            fields, state = path.split("."), current
            for field in fields[:-1]:
                state = state[field]
            state[fields[-1]] = bad
            client = self.client([])
            with self.subTest(path=path), self.assertRaises(ReentryError):
                client.open_mailbox(current, 3371)
            self.assertEqual(self.actions(client), [])

    def test_changed_run_session_stale_or_cancelled_never_press_f(self):
        for change in ({"runId": "new"}, {"session": "new"}, {"seq": 2}, {"runPaused": False}, {"ack": "new"}):
            client = self.client([frame(2, ah=True), {**frame(3, mailbox=True), **change}])
            with self.assertRaises(ReentryError):
                client.open_mailbox(frame(1, ah=True), 3371)
            self.assertEqual(self.actions(client), ["close"])
        for options in ({"cancelled": lambda: True}, {"clock": Mock(side_effect=[0, 13])}):
            client = self.client([], **options)
            with self.assertRaises(ReentryError):
                client.open_mailbox(frame(1, ah=True), 3371)
            self.assertEqual(self.actions(client), [])

    def test_repeated_or_reopened_auction_house_cannot_trigger_another_escape(self):
        client = self.client([frame(2, ah=True), frame(3, ah=True), frame(4, target=True),
                              frame(5, ah=True, search=True)])
        with self.assertRaises(ReentryError):
            client.open_mailbox(frame(1, ah=True), 3371)
        self.assertEqual(self.actions(client), ["close", "clear"])

    def test_no_soft_target_is_bounded_and_never_interacts(self):
        client = self.client([frame(2, ah=True)] + [frame(i, facing=3.26) for i in range(3, 20)])
        with self.assertRaises(ReentryError):
            client.open_mailbox(frame(1, ah=True), 3371)
        self.assertEqual(self.actions(client), ["close", "left", "right", "left", "right"])


class PickupBridgeTests(unittest.TestCase):
    def bridge(self, current):
        bridge = windows_fixture.WindowRecoveryTests().bridge(reader=Mock())
        bridge.assert_ready = Mock(return_value=10)
        bridge._current_input_frame = Mock(return_value={"value": current})
        bridge.user32.GetForegroundWindow.return_value = 11
        return bridge

    def test_target_appearing_at_dispatch_skips_the_turn(self):
        bridge = self.bridge(frame(3, mailbox=True))
        self.assertIs(bridge.mailbox_key(frame(2), "left", 1, lambda: False), False)
        bridge._post.assert_not_called()

    def test_right_click_requires_two_fresh_hits_in_same_window_and_run(self):
        def sample(seq, hit):
            value = frame(seq)
            value["reentry"]["pickup"]["point"] = dict(left=.4, top=.55, here=True, hit=hit)
            return value
        for case in ("ok", "delayed", "blocked", "covered", "moved", "resize", "changed", "stale"):
            with self.subTest(case=case):
                start = sample(1, False)
                bridge = self.bridge(start)
                latest = [sample(2, False), sample(3, True), sample(4, case != "covered")]
                refresh = case in ("delayed", "blocked")
                if refresh:
                    latest = [sample(i, case == "delayed" and i >= 6) for i in range(2, 8)]
                elif case == "changed":
                    latest[-1]["runId"] = "another"
                elif case == "moved":
                    latest[-1]["reentry"]["pickup"]["point"]["here"] = False
                elif case == "stale":
                    latest[-1]["seq"] = 3
                bridge.read_snapshot = Mock(side_effect=list(map(json.dumps, latest)))
                bridge._current_input_frame.side_effect = [{"value": start}, {"value": latest[-1]}]
                bridge._mailbox_pixel = Mock(side_effect=[100, 110 if case == "resize" else 100, 100])
                def click():
                    bridge.mailbox_key(start, "point", 0, lambda: False)
                success = case in ("ok", "delayed")
                if success:
                    click()
                else:
                    with self.assertRaises(InputBusy):
                        click()
                mouse = [c.args[1] for c in bridge._post.call_args_list if c.args[1] != bridge.WM_ACTIVATEAPP]
                self.assertEqual(mouse, [512] * (2 if refresh else 1) + ([516, 517] if success else []))

    def test_rechecks_target_and_binding_before_key_and_refuses_stop_channel(self):
        for action, latest in (("interact", frame(3, target=True, mailbox=True)),
                               ("close", frame(3)), ("left", frame(3, target=True))):
            bridge = self.bridge(latest)
            with self.assertRaises(InputBusy):
                bridge.mailbox_key(frame(2), action, 1, lambda: False)
            bridge._post.assert_not_called()
        latest = frame(3)
        latest["reentry"]["pickup"]["leftValid"] = False
        bridge = self.bridge(latest)
        with self.assertRaises(ReentryError):
            bridge.mailbox_key(frame(2), "left", 1, lambda: False)
        bridge._stop_thread = threading.get_ident()
        with self.assertRaises(InputStopped):
            bridge.mailbox_key(frame(2), "left", 1, lambda: False)
        bridge._post.assert_not_called()

    def test_f12_during_turn_releases_key_to_same_window_and_restores_guard(self):
        bridge = self.bridge(frame(3))
        def interrupt(_):
            bridge.emergency.pressed.return_value = True
            bridge._check_stop()
        bridge.delay = interrupt
        with self.assertRaises(InputStopped):
            bridge.mailbox_key(frame(2), "left", 1, lambda: False)
        self.assertEqual([c.args[:3] for c in bridge._post.call_args_list if c.args[1] != bridge.WM_ACTIVATEAPP],
                         [(10, bridge.WM_KEYDOWN, 0x25), (10, bridge.WM_KEYUP, 0x25)])
        self.assertIsNone(bridge._mail_cancel_guard)


@unittest.skipUnless(lua_fixture.runtime.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class PickupLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        lua_fixture.ReentryLuaTests.setUpClass.__func__(cls)

    def test_game_object_name_and_id_are_required_even_with_unit_exists_false(self):
        lua_fixture.ReentryLuaTests.check_lua(self, r'''
T.map=1453
AuctionHouseFrame={SearchBar={SearchBox={}}, IsShown=function() return true end}
GetPlayerFacing=function() return 3.26 end
IsShiftKeyDown=function() return false end
IsAltKeyDown=IsShiftKeyDown; IsControlKeyDown=IsShiftKeyDown
UnitIsGameObject=function(unit) return unit=="softinteract" end
GetBindingAction=function(key, override)
    if key=="F" then return "INTERACTTARGET" end
    assert(override)
    return ({ESCAPE="TOGGLEGAMEMENU",LEFT="TURNLEFT",RIGHT="TURNRIGHT"})[key]
end
T.focus=AuctionHouseFrame.SearchBar.SearchBox
T.name="邮箱"; T.guid="GameObject-0-1-2-3-696264-000123"
local p=R.snapshot().pickup
assert(p.searchFocused and p.idle and p.escapeValid and p.leftValid and p.rightValid and p.interactValid)
assert(not UnitExists("softinteract") and p.mailbox and p.targetFree)
T.focus={}; T.name="其他"; assert(not R.snapshot().pickup.searchFocused and not R.snapshot().pickup.mailbox)
T.name="邮箱"; T.guid="GameObject-0-1-2-3-696265-000123"; assert(not R.snapshot().pickup.mailbox)
T.guid="Creature-0-1-2-3-696264-000123"; assert(not R.snapshot().pickup.mailbox)
GetPlayerFacing=nil; assert(not R.snapshot().pickup and T.forbidden==0)
''')
