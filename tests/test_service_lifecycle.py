"""Storage shutdown and accepted settings writes; no game or user data."""
import threading
import time
import unittest

from wow_auction.market_service import MarketService
from tests.test_market_service import MemoryStore


class StorageLifecycleTests(unittest.TestCase):
    def test_request_close_returns_while_storage_is_alive_then_owner_waits(self):
        service = MarketService(MemoryStore())
        entered, release = threading.Event(), threading.Event()

        def blocked(cancelled):
            entered.set()
            release.wait(2)
            return {}

        self.assertTrue(service._start_storage("prune", blocked))
        task = service._storage
        self.addCleanup(lambda: task.thread.join(3))
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(1))
        started = time.monotonic()
        service.request_close()
        self.assertLess(time.monotonic() - started, .1)
        self.assertTrue(task.cancelled.is_set())
        self.assertTrue(service.storage_alive)
        self.assertFalse(service.forced.is_set())
        self.assertFalse(service._start_storage("prune", blocked))
        release.set()
        service.close()
        self.assertFalse(service.storage_alive)
        service.request_close()
        service.close()

    def test_accepted_setting_can_persist_after_close_without_restarting(self):
        store = MemoryStore()
        entered, release = threading.Event(), threading.Event()
        original = store.set_settings

        def delayed(enabled, interval):
            entered.set()
            release.wait(2)
            original(enabled, interval)

        store.set_settings = delayed
        service = MarketService(store)
        prior = service.status()
        writer = threading.Thread(target=service.configure, args=(True, 9))
        self.addCleanup(lambda: writer.join(3))
        self.addCleanup(release.set)
        writer.start()
        self.assertTrue(entered.wait(1))
        service.request_close()
        release.set()
        writer.join(1)
        self.assertFalse(writer.is_alive())
        self.assertEqual(store.settings(), {"enabled": True, "intervalMinutes": 9})
        self.assertEqual(service.status()["intervalMinutes"], prior["intervalMinutes"])
        service.trigger()
        self.assertFalse(service.forced.is_set())
        self.assertTrue(service.cancelled.is_set())
        self.assertFalse(service.storage_alive)
