"""Real Lua core + Python mailbox client + durable finance ledger, no game IO."""
import copy
from contextlib import contextmanager
import json
import os
from pathlib import Path
import unittest
import uuid
from unittest.mock import Mock

from tests import test_mailbox_integration as core
from tests import test_market_lua as lua
from wow_auction.mailbox_service import MailboxClient, MailboxError, parse_mailbox_snapshot
from wow_auction.storage.mailbox_profit import MailProfitStore
from wow_auction.bridge.winbridge import WindowsBridge, InputStopped


ROOT = os.environ.get("WAA_MAIL_PROFIT_TEST_ROOT") or os.environ.get("WAA_UI_TEST_ROOT")
MONEY_API = r'''
MBT.wallet=1000; MBT.moneyCalls=0
GetMoney=function() return MBT.wallet end
GetInboxInvoiceInfo=function(index)
 local m=MBT.rows[index]
 return m.invoice,"Material","private-player",m.bid,m.buyout,1,0,0,0,0,m.count
end
TakeInboxMoney=function(index)
 MBT.moneyCalls=MBT.moneyCalls+1
 local amount=MBT.rows[index].money
 if MBT.ignoreMoney then return end
 MBT.wallet=MBT.wallet+amount
 MBT.rows[index].money=0
 table.remove(MBT.rows,index)
 WAA_Mailbox.on_event("MAIL_SUCCESS")
end
WAA_Mailbox.bind(DB)
'''


@unittest.skipUnless(ROOT and lua.DLL.is_file(), "task directory and Lua runtime required")
class MailboxMoneyFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        core.MailboxCoreIntegrationTests.setUpClass.__func__(cls)

    def setUp(self):
        self.directory = Path(ROOT) / ("money-flow-" + uuid.uuid4().hex)
        self.directory.mkdir()
        self.store = MailProfitStore(self.directory / "profit.sqlite3")

    def client(self, bridge):
        client = MailboxClient(bridge, clock=lambda: float(bridge.execute("return tostring(MBT.now)", True)), timeout=.8)
        client.profit_store = self.store
        return client

    @contextmanager
    def bridge(self, setup):
        bridge = core.CoreMailBridge(self, setup)
        try:
            yield bridge
        finally:
            bridge.close()

    def test_manual_items_and_sale_gold_keep_paused_run_and_budget(self):
        with self.bridge(MONEY_API + r'''
MBT.rows={{{id=3030,qty=3},invoice="buyer",bid=21,count=3},{money=105,invoice="seller"}}
beginRun("fixture-start")
DB.spent,DB.buyCount = 77,3
command("WAA1|fixture-hold|HOLDALL",true,true)
''') as bridge:
            def read_receipt():
                bridge.delay(.2)
                return bridge.read_snapshot()

            bridge.stop_snapshot = read_receipt
            held = json.loads(bridge.read_snapshot())
            self.assertTrue(held["runPaused"])
            for operation, key, amount in (("MAILTAKE", "receivedCount", 3), ("MAILMONEY", "receivedCopper", 105)):
                client = self.client(bridge)
                client.paused_run = held["runId"]
                result = client.execute(operation, [{"itemId": 3030, "quantity": 3, "enabled": True}], operation)
                self.assertEqual(result[key], amount)
                state = json.loads(bridge.read_snapshot())
                self.assertTrue(state["runPaused"] and state["automationStopped"] and not state["running"])
            bridge.send_command("WAA1|fixture-continue|RESUME|" + held["runId"])
            resumed = json.loads(bridge.read_snapshot())
            self.assertTrue(resumed["running"] and not resumed["runPaused"])
            self.assertEqual((resumed["runId"], resumed["runSpent"], resumed["runBuyCount"]), (held["runId"], 77, 3))

    def test_seller_only_collection_and_buyer_cost_are_exact_and_replay_safe(self):
        with self.bridge(MONEY_API + r'''
MBT.rows={{{id=3030,qty=20},invoice="buyer",bid=21,buyout=99,count=20},
 {money=105,invoice="seller"},{money=17},
 {money=12,invoice="seller",cod=1}}
''') as bridge:
            client = self.client(bridge)
            before = client.execute("MAILSCAN", [], "scan")
            self.assertEqual(before["money"], {"totalCopper": 134, "saleCopper": 105})
            self.assertFalse(self.store.path.exists())
            first = client.execute("MAILTAKE", [{"itemId": 3030, "quantity": 20, "enabled": True}], "buy")
            self.assertEqual(first["receivedCount"], 20)
            self.assertEqual(first["receivedCopper"], 0)
            self.assertEqual(self.store.summary()["profitCopper"], 0)
            result = client.execute("MAILMONEY", [], "money")
            self.assertEqual(result["receivedCopper"], 105)
            self.assertEqual(result["money"], {"totalCopper": 29, "saleCopper": 0})
            self.assertEqual(self.store.summary()["profitCopper"], 105)
            self.assertEqual(bridge.execute("return tostring(MBT.moneyCalls)", True), "1")
            reopened = self.client(bridge)
            reopened.execute("MAILSCAN", [], "rescan")
            self.assertEqual(self.store.summary()["profitCopper"], 105)
            reopened.execute("MAILMONEY", [], "nothing-left")
            self.assertEqual(bridge.execute("return tostring(MBT.moneyCalls)", True), "1")

    def test_unknown_gold_result_does_not_retry_or_book_income(self):
        with self.bridge(MONEY_API + 'MBT.rows={{money=105,invoice="seller"}};MBT.ignoreMoney=true') as bridge:
            client = self.client(bridge)
            with self.assertRaises(MailboxError):
                client.execute("MAILMONEY", [], "money")
            self.assertEqual(bridge.execute("return tostring(MBT.moneyCalls)", True), "1")
            result = self.store.summary()
            self.assertEqual(result["incomeCopper"], 0)
            self.assertEqual(result["unresolvedCount"], 1)
            self.assertIsNone(result["profitCopper"])

    def test_unknown_invoice_cost_is_visible_without_inventing_zero(self):
        with self.bridge(MONEY_API + 'MBT.rows={{{id=3030,qty=3},invoice="buyer",bid=21,count=4}}') as bridge:
            client = self.client(bridge)
            client.execute("MAILTAKE", [{"itemId": 3030, "quantity": 3, "enabled": True}], "buy")
            result = self.store.summary()
            self.assertEqual(result["unknownCostCount"], 0)
            self.assertEqual(result["profitCopper"], 0)

    def test_receipt_recovery_after_client_failed_before_local_commit(self):
        with self.bridge(MONEY_API + 'MBT.rows={{money=105,invoice="seller"}}') as bridge:
            client = self.client(bridge)
            original = self.store.reconcile
            def interrupt(receipts):
                if any(r["status"] == "confirmed" for r in receipts):
                    raise OSError("fixture lost local write")
                return original(receipts)
            self.store.reconcile = interrupt
            with self.assertRaises(MailboxError):
                client.execute("MAILMONEY", [], "money")
            self.assertEqual(self.store.summary()["unresolvedCount"], 1)
            self.store.reconcile = original
            self.client(bridge).execute("MAILSCAN", [], "recover")
            self.assertEqual(self.store.summary()["profitCopper"], 105)

    def test_cancel_at_input_guard_rejects_prepared_action_without_phantom_cost(self):
        bridge = WindowsBridge.__new__(WindowsBridge)
        bridge._check_mail_cancel = Mock(side_effect=InputStopped("fixture cancelled"))
        bridge.send_command = Mock()
        bridge.last_command_submission = {"text": "WAA1|old|MAILSCAN", "submitted": False}
        client = MailboxClient(bridge)
        client.profit_store = self.store
        client.run_request = "money"
        self.store.begin("money", "MAILMONEY")
        current = {"session": "test-session", "moneyCapable": True,
                   "mail": {"open": True, "scanId": "scan", "revision": 1}}
        with self.assertRaises(InputStopped):
            client.take({"mail": 1, "copper": 10}, current, money=True)
        bridge.send_command.assert_not_called()
        self.assertEqual(self.store.summary()["profitCopper"], 0)
        self.assertEqual(self.store.summary()["unresolvedCount"], 0)


if __name__ == "__main__":
    unittest.main()
