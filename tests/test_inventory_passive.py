"""Inventory projections and the real stopped read path; no game, GUI or input."""
import json
import queue
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import wow_auction.desktop as desktop
from tests.test_desktop import FakeBridge, snapshot
import tests.test_transport as transport
from tests.test_transport import frame
from wow_auction.bridge.memory_bridge import MemoryFramePending
from wow_auction.bridge.winbridge import InputStopped, ProcessChanged, SnapshotUnavailable, WindowsBridge
from wow_auction.inventory import empty_inventory, expire_display_sources, retain_sources
from wow_auction.ui import app_ui
from wow_auction.ui.inventory_ui import inventory_rows


def inventory(**changes):
    value = {"identity": "character-a", "marketKey": "market-a", "money": 123,
             "bagAt": 1000, "mailAt": 0, "bankAt": 0,
             "mailKnown": False, "bankKnown": False,
             "items": [{"itemId": 3372, "name": "item", "bag": 5}]}
    value.update(changes)
    return value


class InventoryBridge(FakeBridge):
    def __init__(self, replies):
        super().__init__(replies)
        self.passive_reads = 0

    def read_inventory_snapshot(self, *, cancelled=None):
        self.passive_reads += 1
        if cancelled is not None and cancelled():
            raise InputStopped("cancelled fixture read")
        return self.read_snapshot()


def driver(replies=()):
    run = object.__new__(desktop.Driver)
    run.stop, run.shutdown, run.failed = threading.Event(), threading.Event(), threading.Event()
    run.emergency = SimpleNamespace(generation=7, state_lock=threading.Lock(), latched=threading.Event(),
                                    begin_request=Mock())
    run.jobs, run.notices = queue.Queue(), queue.Queue()
    run.config = desktop.Config()
    run.active, run.active_generation = False, None
    run.bridge = InventoryBridge(replies)
    run.bridge.emergency = run.emergency
    run.client = desktop.ProtocolClient(run.bridge)
    run.ledger, run.journal, run._failure, run.notify = Mock(), Mock(), Mock(), Mock()
    run._ensure_bridge, run._capture_guardian_checkpoint = Mock(), Mock()
    return run


class ManualRefreshTests(unittest.TestCase):
    def test_single_inventory_request_never_queries_prices_or_trades(self):
        run = driver([snapshot(1, inventoryRefresh="")])
        run.thread = Mock()
        run.market_service = SimpleNamespace(scan=None, forced=threading.Event())
        run._inventory_request = None
        run.bridge.send_command = Mock(side_effect=lambda wire: json.dumps(
            snapshot(2, inventoryRefresh=wire.split("|")[1], inventory=inventory())))
        run.request_inventory_refresh()
        run.request_inventory_refresh()
        run._refresh_inventory_now(run._inventory_request)
        run.bridge.send_command.assert_called_once()
        self.assertRegex(run.bridge.send_command.call_args.args[0], r"^WAA1\|[0-9a-f]{32}\|INVENTORY$")
        self.assertEqual(run._inventory_snapshot["money"], 123)
        self.assertEqual(run.notices.get_nowait()[0], "inventory")
        self.assertEqual(run.notices.get_nowait(), ("inventory_refreshed", ""))
        self.assertIsNone(run._inventory_request)
        self.assertFalse(run.ledger.mock_calls)

    def test_stopped_refresh_reads_only_and_rechecks_old_addon_after_reload(self):
        run = driver([snapshot(1), snapshot(2, inventoryRefresh="", inventory=inventory())])
        run.stop.set()
        run._refresh_inventory_now(7)
        self.assertIn("重载", run.notices.get_nowait()[1])
        run._refresh_inventory_now(7)
        self.assertEqual(run._inventory_snapshot["money"], 123)
        self.assertTrue(run.stop.is_set())
        self.assertEqual(run.bridge.packets, [])
        run.emergency.begin_request.assert_not_called()

    def test_incomplete_wallet_or_bag_never_replaces_last_display(self):
        run = driver([snapshot(1, inventoryRefresh="", inventory=inventory()),
                      snapshot(2, inventoryRefresh="", inventory=inventory(incomplete=True, money=789))])
        run.stop.set()
        run._refresh_inventory_now(7)
        run._refresh_inventory_now(7)
        self.assertEqual(run._inventory_snapshot["money"], 123)
        self.assertIn("未完整更新", list(run.notices.queue)[-1][1])


class InventoryProjectionTests(unittest.TestCase):
    def test_new_character_empty_projection_uses_parsed_source_defaults(self):
        parsed = desktop.parse_inventory({"identity": "character-b", "items": []})
        self.assertEqual(empty_inventory("character-b"), {**parsed, "money": None})

    def test_legacy_fields_remain_compatible_and_auction_defaults_unknown(self):
        result = desktop.parse_inventory(inventory())
        self.assertFalse(result["auctionKnown"])
        self.assertEqual(result["auctionAt"], 0)
        self.assertFalse(result["auctionCached"])
        self.assertNotIn("auction", result["items"][0])

    def test_four_sources_preserve_provider_revision_and_unknown_cache_time(self):
        result = desktop.parse_inventory(inventory(version=2, revision=12, provider="Syndicator",
            bankKnown=True, mailKnown=True, auctionKnown=True,
            items=[{"itemId": 3372, "name": "item", "bag": 5, "mail": 2, "bank": 3, "auction": 4}]))
        self.assertEqual((result["version"], result["revision"], result["provider"]), (2, 12, "Syndicator"))
        for source in ("bank", "mail", "auction"):
            self.assertTrue(result[source + "Known"])
            self.assertTrue(result[source + "Cached"])
            self.assertEqual(result[source + "At"], 0)
        self.assertEqual(result["items"][0]["auction"], 4)

    def test_invalid_optional_contract_and_quantities_are_rejected(self):
        for change in ({"version": 1}, {"version": True}, {"revision": 0}, {"revision": True},
                       {"provider": []}, {"provider": "unknown"}, {"auctionKnown": 1},
                       {"mailCached": 1}, {"auctionAt": -1}, {"mailExpiresAt": -1}):
            with self.subTest(change=change), self.assertRaises(desktop.ValidationError):
                desktop.parse_inventory(inventory(**change))
        with self.assertRaises(desktop.ValidationError):
            desktop.parse_inventory(inventory(auctionKnown=True,
                items=[{"itemId": 3372, "name": "item", "bag": 5, "auction": -1}]))

    def test_four_disjoint_source_union_accepts_8000_and_rejects_8001(self):
        rows = [{"itemId": index + 1, "name": "", "bag": 1} for index in range(8000)]
        self.assertEqual(len(desktop.parse_inventory(inventory(items=rows))["items"]), 8000)
        with self.assertRaises(desktop.ValidationError):
            desktop.parse_inventory(inventory(items=rows + [{"itemId": 8001}] ))

    def test_quotes_cover_the_full_inventory_in_one_capture(self):
        store = object.__new__(desktop.AuctionMarketStore)
        with patch.object(store, "_connection") as connection:
            query = connection.return_value.__enter__.return_value.execute
            query.return_value.fetchone.return_value = {"capture_id": 1, "observed_at": 100}
            query.return_value.fetchall.return_value = []
            ids = tuple(range(1, 8001))
            quotes = store.latest_items("market-a", ids)
            self.assertEqual(tuple(quotes), ids)
            self.assertEqual(quotes[8000]["priceStatus"], "empty")
            query.return_value.fetchone.assert_called_once()
            with self.assertRaises(ValueError):
                store.latest_items("market-a", ids + (8001,))

    def test_read_projection_ignores_corrupt_trade_fields(self):
        raw = snapshot(inventory=inventory(), spent="bad", pendingTx="bad", items=None, ack=None,
                       telemetry=None, runId=None, transaction="bad")
        result = desktop.parse_inventory_snapshot(json.dumps(raw))
        self.assertEqual(result["inventory"]["money"], 123)
        self.assertNotIn("transaction", result)
        self.assertNotIn("items", result)
        self.assertFalse(result["stale"])

    def test_missing_deferred_and_invalid_inventory_keep_identity_and_explain_staleness(self):
        for changes in ({}, {"inventoryDeferred": True},
                        {"inventory": {"identity": "character-b", "items": "bad"}}):
            result = desktop.parse_inventory_snapshot(json.dumps(snapshot(**changes)))
            self.assertIsNone(result["inventory"])
            self.assertTrue(result["stale"])
            self.assertIn("error", result)
            self.assertEqual(result["deferred"], changes.get("inventoryDeferred", False))
            if "inventory" in changes:
                self.assertEqual(result["inventoryIdentity"], "character-b")

    def test_source_fallback_is_atomic_keeps_metadata_and_does_not_cross_characters(self):
        old = desktop.parse_inventory(inventory(provider="Syndicator", mailKnown=True, bankKnown=True,
            mailExpiresAt=2 * 10**12, auctionKnown=True,
            items=[{"itemId": 3372, "name": "item", "bag": 5, "mail": 2, "bank": 3, "auction": 4}]))
        current = desktop.parse_inventory(inventory(provider="native"))
        retain_sources(current, old)
        self.assertEqual([current["items"][0][source] for source in ("mail", "bank", "auction")], [2, 3, 4])
        self.assertEqual(current["provider"], "native")
        for source in ("mail", "bank", "auction"):
            self.assertTrue(current[source + "Cached"])
            self.assertEqual(current[source + "At"], 0)
        other = desktop.parse_inventory(inventory(identity="character-b"))
        retain_sources(other, old)
        self.assertFalse(other["auctionKnown"])

    def test_no_fallback_keeps_parsed_rows_independent_and_expires_mail(self):
        raw = inventory(mailKnown=True, mailAt=1000,
                        items=[{"itemId": 3372, "name": "item", "bag": 5, "mail": 2}])
        previous, current = desktop.parse_inventory(raw), desktop.parse_inventory(raw)
        rows = current["items"]
        with patch.object(desktop.time, "time", return_value=1000 + 72 * 3600):
            retain_sources(current, previous)
        self.assertIs(current["items"], rows)
        self.assertFalse(current["mailKnown"])
        self.assertNotIn("mail", rows[0])
        self.assertEqual(previous["items"][0]["mail"], 2)
        self.assertEqual(raw["items"][0]["mail"], 2)

    def test_complete_empty_source_replaces_old_and_expired_mail_does_not_return(self):
        old = desktop.parse_inventory(inventory(mailKnown=True, mailAt=1000, auctionKnown=True, auctionAt=1000,
            items=[{"itemId": 3372, "name": "item", "bag": 5, "mail": 2, "auction": 4}]))
        current = desktop.parse_inventory(inventory(auctionKnown=True, auctionAt=2000,
            items=[{"itemId": 3372, "name": "item", "bag": 5, "auction": 0}]))
        with patch.object(desktop.time, "time", return_value=1000 + 72 * 3600):
            retain_sources(current, old)
        self.assertEqual(current["items"][0]["auction"], 0)
        self.assertFalse(current["mailKnown"])

    def test_unknown_time_mail_requires_a_fixed_unexpired_deadline_for_fallback(self):
        for expires in (0, 200, 300):
            old = desktop.parse_inventory(inventory(mailKnown=True, mailExpiresAt=expires,
                items=[{"itemId": 3372, "name": "item", "bag": 5, "mail": 7}]))
            current = desktop.parse_inventory(inventory(version=2))
            with patch.object(desktop.time, "time", return_value=200):
                retain_sources(current, old)
            self.assertEqual(current["mailKnown"], expires == 300)
            if expires == 300:
                self.assertEqual(current["mailExpiresAt"], 300)

    def test_changed_market_scope_does_not_reuse_old_storage(self):
        old = desktop.parse_inventory(inventory(auctionKnown=True,
            items=[{"itemId": 3372, "name": "item", "bag": 5, "auction": 7}]))
        current = desktop.parse_inventory(inventory(marketKey="market-b"))
        retain_sources(current, old)
        self.assertFalse(current["auctionKnown"])

    def test_source_only_item_gets_zero_for_current_complete_sources(self):
        old = desktop.parse_inventory(inventory(bankKnown=True,
            items=[{"itemId": 99, "name": "bank item", "bag": 0, "bank": 7}]))
        current = desktop.parse_inventory(inventory(auctionKnown=True,
            items=[{"itemId": 3372, "name": "item", "bag": 5, "auction": 0}]))
        retain_sources(current, old)
        bank_item = next(row for row in current["items"] if row["itemId"] == 99)
        self.assertEqual((bank_item["bag"], bank_item["bank"], bank_item["auction"]), (0, 7, 0))

    def test_restored_complete_source_fills_zero_on_current_only_items(self):
        old = desktop.parse_inventory(inventory(bankKnown=True,
            items=[{"itemId": 99, "name": "bank item", "bag": 0, "bank": 7}]))
        current = desktop.parse_inventory(inventory(mailKnown=True, mailExpiresAt=2 * 10**12, auctionKnown=True,
            items=[{"itemId": 3372, "name": "item", "bag": 5, "mail": 0, "auction": 0}]))
        retain_sources(current, old)
        bag_item = next(row for row in current["items"] if row["itemId"] == 3372)
        self.assertTrue(current["bankKnown"])
        self.assertEqual([bag_item[source] for source in ("bag", "mail", "bank", "auction")], [5, 0, 0, 0])

    def test_zero_count_in_old_source_does_not_restore_a_ghost_item(self):
        old = desktop.parse_inventory(inventory(bankKnown=True,
            items=[{"itemId": 99, "name": "old bag item", "bag": 7, "bank": 0}]))
        current = desktop.parse_inventory(inventory(items=[]))
        retain_sources(current, old)
        self.assertTrue(current["bankKnown"])
        self.assertEqual(current["items"], [])

    def test_current_mail_is_bounded_by_read_time_even_with_a_later_deadline(self):
        for now in (999, 1000 + 72 * 3600):
            with self.subTest(now=now), patch.object(desktop.time, "time", return_value=now):
                current = desktop.parse_inventory(inventory(mailKnown=True, mailAt=1000, mailExpiresAt=10**9,
                    items=[{"itemId": 3372, "name": "item", "bag": 5, "mail": 7}]))
                retain_sources(current, None)
                self.assertFalse(current["mailKnown"])
                self.assertNotIn("mail", current["items"][0])

    def test_display_enforces_72_hours_even_if_provider_deadline_is_missing_or_late(self):
        for deadline in (0, 10**9):
            original = desktop.parse_inventory(inventory(mailKnown=True, mailAt=1000, mailExpiresAt=deadline,
                items=[{"itemId": 3372, "name": "item", "bag": 5, "mail": 7}]))
            with self.subTest(deadline=deadline), patch.object(desktop.time, "time", return_value=1000 + 72 * 3600):
                displayed = expire_display_sources(original)
                self.assertNotIn("mail", displayed["items"][0])
                self.assertFalse(displayed["mailKnown"])
                self.assertEqual(original["items"][0]["mail"], 7)

    def test_display_expiry_keeps_the_caller_snapshot_intact(self):
        previous = desktop.parse_inventory(inventory(mailKnown=True, mailExpiresAt=200, bankKnown=True,
            items=[{"itemId": 3372, "name": "item", "bag": 5, "mail": 7, "bank": 9}]))
        with patch.object(desktop.time, "time", return_value=199):
            self.assertIs(expire_display_sources(previous), previous)
        with patch.object(desktop.time, "time", return_value=200):
            displayed = expire_display_sources(previous)
        self.assertFalse(displayed["mailKnown"])
        self.assertFalse(displayed["mailCached"])
        self.assertEqual(displayed["items"], [{"itemId": 3372, "name": "item", "bag": 5, "bank": 9}])
        self.assertTrue(previous["mailKnown"])
        self.assertEqual(previous["items"][0]["mail"], 7)


class InventoryClientTests(unittest.TestCase):
    def test_passive_read_uses_dedicated_transport_without_observing_finances(self):
        bridge = InventoryBridge([snapshot(10), snapshot(1, session="new-session", inventory=inventory())])
        client = desktop.ProtocolClient(bridge)
        previous = client.snapshot()
        client.ledger, client.on_snapshot, client.on_event = Mock(), Mock(), Mock()
        result = client.inventory_snapshot()
        self.assertEqual(result["session"], "new-session")
        self.assertIs(client.last_snapshot, previous)
        self.assertEqual((client.freshness.session, client.freshness.seq), ("test-session", 10))
        client.ledger.observe.assert_not_called()
        client.on_snapshot.assert_not_called()
        client.on_event.assert_not_called()
        self.assertEqual((bridge.commands, bridge.actions, bridge.passive_reads), ([], 0, 1))

    def test_market_read_shares_the_inventory_projection_and_rejects_same_session_replay(self):
        bridge = InventoryBridge([snapshot(1, inventory=inventory()), snapshot(1, inventory=inventory())])
        client = desktop.ProtocolClient(bridge)
        with patch("wow_auction.protocol.json.loads", wraps=json.loads) as decode:
            market = client.market_snapshot()
        self.assertEqual(decode.call_count, 1)
        self.assertNotIn("inventory", market)
        self.assertEqual(client.last_inventory_snapshot["inventory"]["money"], 123)
        self.assertEqual(bridge.passive_reads, 0)
        with self.assertRaises(desktop.ValidationError):
            client.inventory_snapshot()


class InventoryDriverTests(unittest.TestCase):
    def test_cached_inventory_is_independent_of_input_and_both_publications(self):
        run = driver()
        raw = snapshot(inventory=inventory(), ruleProgress={"runId": "fixture-run"})
        source = raw["inventory"]
        run._publish_snapshot(raw)
        source["items"][0]["bag"] = 21
        raw["inventory"]["items"][0]["bag"] = 42
        self.assertEqual(run._last_progress_snapshot["inventory"]["items"][0]["bag"], 5)
        duplicate = run._publish_inventory({"session": raw["session"], "seq": raw["seq"]})
        duplicate["inventory"]["items"].clear()
        self.assertEqual(run._inventory_snapshot["items"][0]["bag"], 5)
        self.assertEqual(run.notices.qsize(), 1)

    def test_cancel_during_inventory_preparation_preserves_cache_and_poll_time(self):
        for change in ("generation", "job", "shutdown"):
            run = driver([snapshot(1, inventory=inventory())])
            run._next_inventory_poll = 0

            def interrupt(projection, previous):
                if change == "generation":
                    run.emergency.generation += 1
                elif change == "job":
                    run.jobs.put(("request",))
                else:
                    run.shutdown.set()
                return projection.copy()

            with patch.object(desktop, "prepare_inventory_update", side_effect=interrupt) as prepare:
                run._service_inventory()
            prepare.assert_called_once()
            self.assertIsNone(run._inventory_snapshot, change)
            self.assertTrue(run.notices.empty(), change)
            self.assertEqual(run._next_inventory_poll, 0, change)

    def test_idle_pause_end_and_f12_remain_stopped_while_reading_inventory(self):
        for state in ("idle", "pause", "end", "F12"):
            run = driver([snapshot(1, inventory=inventory())])
            if state != "idle":
                run.stop.set()
            if state == "F12":
                run.emergency.latched.set()
            run._retained_run = {"generation": 7, "confirmed": True} if state == "pause" else None
            before = run.stop.is_set(), run.emergency.latched.is_set(), run.emergency.generation
            run._service_inventory()
            kind, payload = run.notices.get_nowait()
            self.assertEqual(kind, "inventory")
            self.assertEqual(payload["inventory"]["items"][0]["bag"], 5)
            self.assertEqual((payload["generation"], payload["observation"]), (7, 1))
            self.assertEqual((run.stop.is_set(), run.emergency.latched.is_set(), run.emergency.generation), before)
            run.emergency.begin_request.assert_not_called()
            run.ledger.observe.assert_not_called()
            run.journal.snapshot.assert_not_called()
            run._failure.assert_not_called()
            self.assertEqual((run.bridge.commands, run.bridge.actions), ([], 0))

    def test_active_poll_jobs_and_stop_settlement_have_priority(self):
        for state in ("active", "job", "settlement", "mailbox", "closing"):
            run = driver([snapshot(1, inventory=inventory())])
            if state == "active":
                run.active = True
            elif state == "job":
                run.jobs.put(("request",))
            elif state == "settlement":
                run._game_stop = {"confirmed": False}
            elif state == "mailbox":
                run.mailbox_busy = True
            else:
                run.shutdown.set()
            run._service_inventory()
            self.assertEqual(run.bridge.passive_reads, 0, state)
            self.assertTrue(run.notices.empty(), state)

    def test_market_wait_uses_the_collectors_exact_read_without_another_bridge_read(self):
        run = driver([snapshot(1, inventory=inventory())])
        run.active = True
        run.client.market_snapshot()
        run._service_inventory(market_wait=True)
        kind, payload = run.notices.get_nowait()
        self.assertEqual((kind, payload["seq"]), ("inventory", 1))
        self.assertEqual(run.bridge.passive_reads, 0)
        run.journal.snapshot.assert_not_called()
        run.ledger.observe.assert_not_called()

    def test_generation_change_or_queued_job_during_read_cannot_publish(self):
        for change in ("generation", "job", "shutdown"):
            run = driver()

            def changed(_):
                if change == "generation":
                    run.emergency.generation += 1
                elif change == "job":
                    run.jobs.put(("request",))
                else:
                    run.shutdown.set()
                return snapshot(1, inventory=inventory())

            run.bridge.replies = iter([changed])
            run._service_inventory()
            self.assertTrue(run.notices.empty(), change)
            run._failure.assert_not_called()

    def test_two_second_idle_cadence_and_failures_back_off_to_thirty_seconds(self):
        run = driver([snapshot(1, inventory=inventory()), snapshot(2, inventory=inventory())])
        with patch.object(desktop.time, "monotonic", return_value=10):
            run._service_inventory()
            run._service_inventory()
            self.assertEqual(run.bridge.passive_reads, 1)
            self.assertEqual(run._next_inventory_poll, 12)
        with patch.object(desktop.time, "monotonic", return_value=12):
            run._service_inventory()
        self.assertEqual(run.bridge.passive_reads, 2)
        run.client.inventory_snapshot = Mock(side_effect=SnapshotUnavailable("fixture unavailable"))
        clock = 14
        for expected_delay in (2, 4, 8, 16, 30, 30):
            with patch.object(desktop.time, "monotonic", return_value=clock):
                run._service_inventory()
            self.assertEqual(run._next_inventory_poll - clock, expected_delay)
            clock = run._next_inventory_poll
        self.assertFalse(run.stop.is_set())
        self.assertEqual(run._inventory_snapshot["money"], 123)
        run._failure.assert_not_called()

    def test_deferred_snapshot_preserves_last_inventory_and_marks_stale(self):
        run = driver([snapshot(1, inventory=inventory()), snapshot(2, inventoryDeferred=True)])
        with patch.object(desktop.time, "monotonic", return_value=0):
            run._service_inventory()
        with patch.object(desktop.time, "monotonic", return_value=2):
            run._service_inventory()
        run.notices.get_nowait()
        kind, payload = run.notices.get_nowait()
        self.assertEqual(kind, "inventory")
        self.assertEqual(payload["inventory"]["items"][0]["bag"], 5)
        self.assertTrue(payload["deferred"] and payload["stale"])
        self.assertEqual(run._inventory_snapshot["items"][0]["bag"], 5)

    def test_full_and_passive_observations_share_order_across_sessions_without_duplicate_notice(self):
        run = driver([snapshot(1, session="new-session", inventory=inventory(money=456))])
        complete = snapshot(100, inventory=desktop.parse_inventory(inventory()))
        with patch.object(desktop.time, "monotonic", return_value=10):
            run._publish_snapshot(complete)
            run._service_inventory()
        self.assertEqual(complete["inventoryObservation"], 1)
        self.assertEqual(run.bridge.passive_reads, 0)
        self.assertEqual(run.notices.get_nowait()[0], "snapshot")
        self.assertTrue(run.notices.empty())
        with patch.object(desktop.time, "monotonic", return_value=12):
            run._service_inventory()
        _, notice = run.notices.get_nowait()
        self.assertEqual(notice["observation"], 2)
        self.assertEqual(notice["session"], "new-session")

    def test_old_collector_cache_cannot_replace_a_newer_complete_snapshot(self):
        run = driver([snapshot(1, session="old", inventory=inventory(money=1))])
        run.client.market_snapshot()
        complete = snapshot(1, session="new", inventory=desktop.parse_inventory(inventory(money=2)))
        with patch.object(desktop.time, "monotonic", return_value=10):
            run._publish_snapshot(complete)
            run._service_inventory()
        self.assertEqual(run._inventory_snapshot["money"], 2)
        self.assertEqual(run.notices.qsize(), 1)

    def test_complete_publication_keeps_storage_first_seen_through_passive_read(self):
        run = driver([snapshot(1, inventory=inventory(bankKnown=True,
            items=[{"itemId": 99, "name": "bank item", "bag": 0, "bank": 7}]))])
        run._service_inventory()
        complete = snapshot(2, inventory=desktop.parse_inventory(inventory()))
        run._publish_snapshot(complete)
        self.assertTrue(complete["inventory"]["bankKnown"])
        bank_item = next(row for row in complete["inventory"]["items"] if row["itemId"] == 99)
        self.assertEqual((bank_item["bag"], bank_item["bank"]), (0, 7))
        self.assertEqual(complete["inventoryObservation"], 2)

    def test_newer_passive_bank_supersedes_the_last_trade_snapshot(self):
        def bank(at, count):
            return inventory(bankKnown=True, bankAt=at,
                items=[{"itemId": 3372, "name": "item", "bag": 5, "bank": count}])

        for count in (0, 2):
            with self.subTest(count=count):
                run = driver([snapshot(1, inventory=bank(100, 7)), snapshot(2, inventory=bank(200, count)),
                              snapshot(3, inventory=inventory())])
                run.client.on_snapshot = run._publish_snapshot
                run.client.snapshot()
                run._next_inventory_poll = 0
                run._service_inventory()
                self.assertEqual(run._inventory_snapshot["bankAt"], 200)
                current = run.client.snapshot()["inventory"]
                self.assertEqual((current["bankAt"], current["bankCached"]), (200, True))
                self.assertEqual(current["items"][0]["bank"], count)
                self.assertEqual(inventory_rows(current, {}, str)[0][2], f"≥{5 + count}（部分未读取）")

    def test_deferred_inventory_cannot_relabel_another_markets_quotes(self):
        def frame(seq, market, current, price):
            result = snapshot(seq, inventory=current, inventoryDeferred=current is None,
                              auctionMarket={"version": 1, "status": "idle", "marketKey": market})
            result["items"][0].update(complete=price > 0, at=seq, price=price, rawPrice=price)
            return result

        stock = inventory(bankKnown=True, bankAt=100, items=[{"itemId": 3372, "bag": 0, "bank": 7}])
        run = driver([frame(1, "market-a", stock, 123), frame(2, "market-b", None, 999),
                      frame(3, "market-a", stock, 0)])
        run.client.on_snapshot = run._publish_snapshot
        app = object.__new__(app_ui.App)
        app.update_names, app.inventory_panel = Mock(return_value=False), Mock()
        for seq in (1, 2, 3):
            state = run.client.snapshot()
            app._snapshot(state, render=False)
            app._refresh_inventory()
            current, market = app.inventory_panel.update_snapshot.call_args.args
            self.assertEqual((market, current["items"][0]["bank"]), ("market-a", 7))
            if seq == 1:
                self.assertEqual(app._market_cache[3372]["rawPrice"], 123)
            elif seq == 2:
                self.assertTrue(current["staleIdentity"])
                self.assertNotEqual(market, state["auctionMarket"]["marketKey"])
            else:
                self.assertFalse(state["items"][0]["complete"])
                self.assertNotIn(3372, app._market_cache)

    def test_disconnected_error_publication_removes_expired_mail_from_retained_cache(self):
        run = driver([snapshot(1, inventory=inventory(mailKnown=True, mailExpiresAt=105,
            items=[{"itemId": 3372, "name": "item", "bag": 5, "mail": 7}]))])
        with patch.object(desktop.time, "time", return_value=100), patch.object(desktop.time, "monotonic", return_value=0):
            run._service_inventory()
        run.client.inventory_snapshot = Mock(side_effect=SnapshotUnavailable("disconnected fixture"))
        with patch.object(desktop.time, "time", return_value=105), patch.object(desktop.time, "monotonic", return_value=2):
            run._service_inventory()
        run.notices.get_nowait()
        _, payload = run.notices.get_nowait()
        self.assertTrue(payload["stale"])
        self.assertIn("error", payload)
        self.assertFalse(payload["inventory"]["mailKnown"])
        self.assertNotIn("mail", payload["inventory"]["items"][0])
        self.assertFalse(run._inventory_snapshot["mailKnown"])

    def test_disconnected_unknown_time_mail_without_deadline_is_not_retained_forever(self):
        run = driver([snapshot(1, inventory=inventory(mailKnown=True,
            items=[{"itemId": 3372, "name": "item", "bag": 5, "mail": 7}]))])
        with patch.object(desktop.time, "monotonic", return_value=0):
            run._service_inventory()
        run.client.inventory_snapshot = Mock(side_effect=SnapshotUnavailable("disconnected fixture"))
        with patch.object(desktop.time, "monotonic", return_value=2):
            run._service_inventory()
        run.notices.get_nowait()
        _, payload = run.notices.get_nowait()
        self.assertTrue(payload["stale"])
        self.assertFalse(payload["inventory"]["mailKnown"])

    def test_real_worker_loop_services_idle_inventory_on_its_own_thread(self):
        run = driver()
        run.request_results = queue.Queue()
        run.emergency.pressed = lambda: False
        run._finish_stop_work = run._service_anomaly_resolutions = run._service_anomaly_pages = Mock()
        run._guardian_tick = Mock(return_value=False)
        run.market_service = SimpleNamespace(tick=Mock(return_value=False))
        observed_threads = []

        def reply(_):
            observed_threads.append(threading.get_ident())
            return snapshot(1, inventory=inventory())

        run.bridge.replies = iter([reply])
        service = run._service_inventory

        def finish(**kwargs):
            service(**kwargs)
            run.shutdown.set()

        run._service_inventory = finish
        run._run_loop()
        self.assertEqual(observed_threads, [threading.get_ident()])
        self.assertEqual(run.notices.get_nowait()[0], "inventory")

    def test_real_worker_runs_queued_job_before_inventory(self):
        run = driver()
        run.request_results = queue.Queue()
        run.emergency.pressed = lambda: False
        run._finish_stop_work = run._service_anomaly_resolutions = run._service_anomaly_pages = Mock()
        run._service_inventory = Mock()
        run.jobs.put(("request", "SCAN", None, 7, True, None))

        def job(*_):
            run.shutdown.set()
            return snapshot()

        run._job = job
        run._run_loop()
        self.assertTrue(run.request_results.get_nowait()["ok"])
        run._service_inventory.assert_not_called()


class InventoryBridgeTests(unittest.TestCase):
    def bridge(self):
        bridge = transport.PassiveTransportTests().bridge()
        bridge.stop = threading.Event()
        bridge.stop.set()
        bridge.emergency = SimpleNamespace(pressed=Mock(return_value=True))
        bridge._closed = False
        bridge._check_stop = WindowsBridge._check_stop.__get__(bridge)
        bridge._post = WindowsBridge._post.__get__(bridge)
        bridge._wait_frame = Mock(return_value=frame(2))
        bridge._update_keys = Mock()
        return bridge

    def test_actual_read_path_works_while_stopped_and_restores_stop_checks(self):
        bridge = self.bridge()
        self.assertEqual(bridge.read_inventory_snapshot(), "fixture")
        self.assertTrue(bridge.stop.is_set())
        self.assertIsNone(bridge._inventory_read_guard)
        with self.assertRaises(InputStopped):
            bridge._check_stop()
        self.assertIsNone(bridge._snapshot_budget)

    def test_read_context_blocks_commands_actions_movement_and_direct_post(self):
        bridge = self.bridge()

        def attempt_input(**_):
            for action in (bridge.action, bridge.jump,
                           lambda: bridge.send_command("WAA1|fixture|START"),
                           lambda: bridge._post(1, bridge.WM_KEYDOWN, 1)):
                with self.assertRaises(InputStopped):
                    action()
            return frame(2)

        bridge._wait_frame.side_effect = attempt_input
        self.assertEqual(bridge.read_inventory_snapshot(), "fixture")
        self.assertTrue(bridge.stop.is_set())

    def test_cancellation_and_closed_bridge_cannot_be_bypassed(self):
        bridge = self.bridge()
        with self.assertRaises(InputStopped):
            bridge.read_inventory_snapshot(cancelled=lambda: True)
        bridge._wait_frame.assert_not_called()
        bridge._closed = True
        with self.assertRaises(InputStopped):
            bridge.read_inventory_snapshot()
        self.assertIsNone(bridge._inventory_read_guard)

    def test_passive_read_has_a_two_second_and_128_mib_budget(self):
        bridge = self.bridge()

        def budget(**_):
            self.assertEqual(bridge._snapshot_budget["deadline"], 12)
            self.assertEqual(bridge._snapshot_budget["bytes"], 128 * 1024**2)
            return frame(2)

        bridge._wait_frame.side_effect = budget
        with patch("wow_auction.bridge.winbridge.time.monotonic", return_value=10):
            bridge.read_inventory_snapshot()

    def test_changed_process_releases_only_read_target_and_keeps_stop_latched(self):
        bridge = self.bridge()
        bridge._target = (1, 2)
        bridge._read_snapshot = Mock(side_effect=ProcessChanged("fixture changed process"))
        with self.assertRaises(ProcessChanged):
            bridge.read_inventory_snapshot()
        self.assertIsNone(bridge._target)
        self.assertTrue(bridge.stop.is_set())
        self.assertIsNone(bridge._inventory_read_guard)

    def test_frozen_reload_anchor_cannot_consume_every_passive_read_budget(self):
        bridge = self.bridge()
        bridge._wait_frame = WindowsBridge._wait_frame.__get__(bridge)
        clock, rebound = [10.0], []

        def delay(seconds):
            bridge._check_stop()
            clock[0] += seconds

        def read(challenge=None, **options):
            bridge._reader.last_stats = {"bytes": 64, "regions": 0, "cached": True,
                                         "anchor": True, "status": "frame_pending"}
            if options.get("rebind"):
                rebound.append(True)
                candidate = frame(1)
                candidate["value"]["session"] = "after-reload"
                return candidate
            if rebound:
                current = frame(2)
                current["value"]["session"] = "after-reload"
                return current
            raise MemoryFramePending("frozen old Lua anchor")

        bridge.delay = delay
        bridge._reader.find.side_effect = read
        with patch("wow_auction.bridge.winbridge.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaises(SnapshotUnavailable):
                bridge.read_inventory_snapshot()
            self.assertFalse(rebound)
            self.assertIn("test-session", bridge._stale_sessions)
            self.assertEqual(bridge.read_inventory_snapshot(), "fixture")
        self.assertEqual(len(rebound), 1)
        self.assertEqual(bridge._last_frame["value"]["session"], "after-reload")
        self.assertTrue(bridge.stop.is_set())
        self.assertEqual(bridge._stale_sessions, {})
        self.assertIsNone(bridge._inventory_read_guard)


if __name__ == "__main__":
    unittest.main()
