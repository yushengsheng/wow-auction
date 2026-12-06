"""Driver exit ownership and optional display projections, without real resources."""
from pathlib import Path
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import Mock, patch

import desktop
import test_desktop
from test_desktop import snapshot


class DriverLifecycleTests(unittest.TestCase):
    def test_close_only_requests_storage_cancellation_on_calling_thread(self):
        run = object.__new__(desktop.Driver)
        run.shutdown, run.pause, run.market_service = threading.Event(), Mock(), Mock()
        run.close()
        self.assertTrue(run.shutdown.is_set())
        run.pause.assert_called_once_with()
        run.market_service.request_close.assert_called_once_with()
        run.market_service.close.assert_not_called()

    def test_close_requests_storage_cancellation_even_when_pause_fails(self):
        run = object.__new__(desktop.Driver)
        run.shutdown = threading.Event()
        run.pause = Mock(side_effect=RuntimeError("fixture pause failure"))
        run.market_service = Mock()
        with self.assertRaises(RuntimeError):
            run.close()
        run.market_service.request_close.assert_called_once_with()
        run.market_service.close.assert_not_called()

    def test_background_alive_reports_storage_not_just_worker_lifetime(self):
        run = object.__new__(desktop.Driver)
        self.assertIs(run.background_alive, False)
        run.market_service = SimpleNamespace(storage_alive=True)
        self.assertIs(run.background_alive, True)
        run.market_service.storage_alive = False
        self.assertIs(run.background_alive, False)

    def worker_fixture(self):
        run = object.__new__(desktop.Driver)
        run._run_loop, run._freeze_run_progress = Mock(), Mock()
        run.stop, run.shutdown = threading.Event(), threading.Event()
        run.emergency = Mock(generation=0)
        run._queue_game_stop, run._service_game_stop, run._cancel_queued = Mock(), Mock(), Mock()
        run.bridge, run.journal, run.market_service = Mock(), Mock(), Mock()
        run.accounting, run._failure = object(), Mock()
        return run

    def test_worker_owns_the_bounded_storage_join_and_releases_other_resources(self):
        run, calls = self.worker_fixture(), []
        run.market_service.close.side_effect = lambda: calls.append(threading.get_ident())
        thread = threading.Thread(target=run._run, name="fixture-driver-exit")
        thread.start()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(calls, [thread.ident])
        self.assertNotEqual(calls[0], threading.get_ident())
        run.bridge.close.assert_called_once_with()
        run.journal.close.assert_called_once_with()
        run.emergency.close.assert_called_once_with()

    def test_storage_close_error_cannot_skip_bridge_journal_or_listener_release(self):
        run = self.worker_fixture()
        run.market_service.close.side_effect = RuntimeError("fixture close failure")
        with self.assertRaises(RuntimeError):
            run._run()
        run.bridge.close.assert_called_once_with()
        run.journal.close.assert_called_once_with()
        run.emergency.close.assert_called_once_with()

    def finite_run(self, *, stuck):
        clock, outputs, created = test_desktop.FiniteRunTests.Clock(), [], []

        class StorageDriver(test_desktop.FiniteRunTests.TransportDriver):
            def close(self):
                super().close()
                self.closed_at = clock.now

            @property
            def background_alive(self):
                return stuck or clock.now < self.closed_at + 0.2

        def create(*args, **kwargs):
            run = StorageDriver(*args, **kwargs)
            created.append(run)
            return run

        with patch("desktop.Driver", side_effect=create), \
             patch("desktop.time.monotonic", clock.monotonic), patch("desktop.time.sleep", clock.sleep):
            result = desktop.run_limited(desktop.Config(), Path("unused"), 30, emit=outputs.append)
        return result, outputs[-1], clock.now - created[0].closed_at

    def test_finite_cli_waits_for_storage_after_worker_has_exited(self):
        result, report, waited = self.finite_run(stuck=False)
        self.assertEqual(result, 0)
        self.assertTrue(report["ok"])
        self.assertGreaterEqual(waited, 0.2)

    def test_finite_cli_cannot_report_success_while_storage_remains_alive(self):
        result, report, waited = self.finite_run(stuck=True)
        self.assertEqual(result, 1)
        self.assertFalse(report["ok"])
        self.assertIn("行情存储任务", report["error"])
        self.assertGreaterEqual(waited, 10)


class JournalProjectionTests(unittest.TestCase):
    def journal(self):
        journal = object.__new__(desktop.Journal)
        journal.rules, journal.session, journal.event_seq = (), None, 0
        journal.accounting, journal.history = Mock(), Mock()
        journal.accounting.rule_progress.return_value = {}
        journal.accounting.warning.return_value = ""
        journal.accounting.view_revision.return_value = ("fixture-store", 1, 2, 3)
        return journal

    def test_revision_is_published_after_authoritative_accounting(self):
        journal, order = self.journal(), []
        journal.accounting.observe.side_effect = lambda *args: order.append("observe")
        journal.accounting.rule_progress.side_effect = lambda *args: order.append("progress") or {}
        journal.accounting.view_revision.side_effect = lambda: order.append("revision") or ("fixture", 1)
        value = snapshot()
        journal.snapshot(value)
        self.assertEqual(order, ["observe", "progress", "revision"])
        self.assertEqual(value["accountingRevision"], ("fixture", 1))
        journal.history.snapshot.assert_called_once_with(value)

    def test_revision_failure_warns_and_removes_stale_token_without_stopping_observation(self):
        journal = self.journal()
        journal.accounting.view_revision.side_effect = desktop.AccountingError("fixture display failure")
        journal.accounting.warning.return_value = "已有成本待核实"
        value = snapshot(accountingRevision=("stale", 0))
        journal.snapshot(value)
        self.assertNotIn("accountingRevision", value)
        self.assertIn("已有成本待核实", value["accountingWarning"])
        self.assertIn("账单显示版本暂不可用", value["accountingWarning"])
        journal.history.snapshot.assert_called_once_with(value)

    def test_authoritative_write_failure_still_propagates_before_revision_or_history(self):
        journal = self.journal()
        journal.accounting.observe.side_effect = desktop.AccountingError("fixture write failure")
        with self.assertRaises(desktop.AccountingError):
            journal.snapshot(snapshot())
        journal.accounting.view_revision.assert_not_called()
        journal.history.snapshot.assert_not_called()


if __name__ == "__main__":
    unittest.main()
