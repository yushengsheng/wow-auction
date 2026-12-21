"""Large mailboxes use all loaded indices and resume server overflow safely."""
import copy
import json
import os
from pathlib import Path
import unittest
import uuid
from unittest.mock import Mock

from tests import test_mailbox as backend
from tests import test_mailbox_integration as core
from tests import test_market_lua as lua
from wow_auction import mailbox_service as mailbox


class RollingMoneyBridge:
    """One loaded sale at a time; hidden mail appears only on a fresh scan."""
    def __init__(self, count, *, stalled=False, refresh_wait=0):
        self.data = backend.packet()
        self.data["telemetry"]["mailMoneyVersion"] = 1
        self.data["mail"].update(loaded=0, total=count, complete=False,
            refreshWait=refresh_wait, money={"totalCopper": 0, "saleCopper": 0, "rows": []})
        self.now = 0.
        self.remaining = count
        self.commands = []
        self.stalled = stalled
        self.cancelled = False
        self.on_delay = None

    def read_snapshot(self):
        self.data["seq"] += 1
        return json.dumps(self.data)

    def delay(self, seconds):
        self.now += seconds
        if self.on_delay:
            self.on_delay(self)

    def send_command(self, wire):
        fields = wire.split("|")
        self.commands.append(fields)
        request, operation = fields[1:3]
        data = self.data["mail"]
        data.update(request=request, status="ready", error="")
        if operation == "MAILSCAN":
            data["scanId"] = request
            if self.remaining and not self.stalled:
                data["loaded"] = 1
                data["money"] = {"totalCopper": 1, "saleCopper": 1,
                    "rows": [{"mail": 1, "copper": 1, "eligible": True}]}
        elif operation == "MAILMONEY":
            self.remaining -= 1
            data.update(loaded=0, total=self.remaining,
                money={"totalCopper": 0, "saleCopper": 0, "rows": []})
            data["receipts"] = [{"request": request, "status": "confirmed", "kind": "money",
                "session": self.data["session"], "itemId": 0, "quantity": 0, "copper": 1,
                "costStatus": "not_purchase", "costCopper": 0, "error": ""}]
        else:
            raise AssertionError(operation)
        data["complete"] = data["loaded"] == self.remaining
        data["revision"] += 1


class LargeMailboxClientTests(unittest.TestCase):
    def client(self, bridge, updates=None):
        return mailbox.MailboxClient(bridge, clock=lambda: bridge.now,
            cancelled=lambda: bridge.cancelled, on_update=(updates.append if updates is not None else lambda _: None))

    def test_over_two_thousand_confirmed_sales_continue_past_five_minutes(self):
        bridge = RollingMoneyBridge(2105)
        result = self.client(bridge).execute("MAILMONEY", [], "large-run")
        self.assertEqual(result["status"], "done")
        self.assertTrue(result["complete"])
        self.assertEqual(result["receivedCopper"], 2105)
        self.assertGreater(bridge.now, 300)
        takes = [row for row in bridge.commands if row[2] == "MAILMONEY"]
        self.assertEqual(len(takes), 2105)
        self.assertEqual(len({row[1] for row in takes}), 2105)

    def test_partial_statistic_never_becomes_a_success_on_no_progress(self):
        bridge = RollingMoneyBridge(70, stalled=True)
        with self.assertRaises(mailbox.MailboxError) as caught:
            self.client(bridge).execute("MAILSCAN", [], "scan-all")
        self.assertFalse(caught.exception.result["complete"])
        self.assertEqual(caught.exception.result["status"], "error")
        self.assertTrue(all(row[2] == "MAILSCAN" for row in bridge.commands))
        self.assertEqual(len(bridge.commands), 1 + mailbox.MAX_STALLED_REFRESHES)

    def test_refresh_wait_obeys_cooldown_and_cancellation_sends_no_new_command(self):
        bridge = RollingMoneyBridge(70, stalled=True, refresh_wait=100)
        bridge.on_delay = lambda value: setattr(value, "cancelled", value.now >= .5)
        result = self.client(bridge).execute("MAILMONEY", [], "cancel-wait")
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(len(bridge.commands), 1)
        self.assertLessEqual(bridge.now, .75)

    def test_scan_keeps_refreshing_when_mail_loading_makes_progress(self):
        bridge = backend.FakeBridge([backend.attachment(1, 1)])
        bridge.data["mail"].update(total=4, complete=False)
        original = bridge.send_command
        def send(wire):
            original(wire)
            if wire.split("|")[2] == "MAILSCAN" and len(bridge.commands) > 1:
                data = bridge.data["mail"]
                data["loaded"] += 1
                data["rows"].append(backend.attachment(data["loaded"], 1))
                data["complete"] = data["loaded"] == data["total"]
        bridge.send_command = send
        result = self.client(bridge).execute("MAILSCAN", [], "progress-scan")
        self.assertEqual(result["status"], "ready")
        self.assertEqual((result["loaded"], result["total"]), (4, 4))
        self.assertEqual(result["items"][0]["quantity"], 4)
        self.assertEqual(bridge.takes, [])

    def test_cancel_between_prepare_and_send_rejects_known_unsent_ledger_action(self):
        bridge = RollingMoneyBridge(1)
        client = self.client(bridge)
        current = client.scan()
        client.profit_store = Mock()
        client.profit_store.prepare.side_effect = lambda *args: setattr(bridge, "cancelled", True)
        with self.assertRaises(mailbox.MailboxError):
            client.take({"mail": 1, "copper": 1}, current, money=True)
        self.assertEqual(len(bridge.commands), 1)
        client.profit_store.reject.assert_called_once()


@unittest.skipUnless(lua.DLL.is_file(), "Existing Lua 5.1 DLL required")
class WholeMailboxLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        core.MailboxCoreIntegrationTests.setUpClass.__func__(cls)

    def test_seventy_sales_in_ten_ui_pages_collect_all_server_batches(self):
        setup = r'''
MBT.wallet=1000; MBT.goldCalls=0; MBT.hidden={}
GetMoney=function() return MBT.wallet end
GetInboxInvoiceInfo=function(index) return MBT.rows[index].invoice end
GetInboxNumItems=function() return #MBT.rows,#MBT.rows+#MBT.hidden end
CheckInbox=function()
 MBT.checks=MBT.checks+1
 while #MBT.rows<50 and #MBT.hidden>0 do
  MBT.rows[#MBT.rows+1]=table.remove(MBT.hidden,1)
 end
end
TakeInboxMoney=function(index)
 local value=MBT.rows[index]
 assert(value.invoice=="seller" and not value.cod and not value[1])
 MBT.goldCalls=MBT.goldCalls+1; MBT.wallet=MBT.wallet+value.money
 table.remove(MBT.rows,index)
 WAA_Mailbox.on_event("MAIL_SUCCESS")
end
for i=1,70 do MBT.hidden[#MBT.hidden+1]={money=i,invoice="seller"} end
'''
        bridge = core.CoreMailBridge(self, setup)
        self.addCleanup(bridge.close)
        client = mailbox.MailboxClient(bridge, clock=lambda: float(bridge.execute("return tostring(MBT.now)", True)))
        result = client.execute("MAILMONEY", [], "seventy-sales")
        self.assertEqual(result["status"], "done")
        self.assertTrue(result["complete"])
        self.assertEqual(result["receivedCopper"], sum(range(1, 71)))
        bridge.execute("assert(MBT.goldCalls==70 and #MBT.rows==0 and #MBT.hidden==0 and #MBT.calls==0)")


TEST_ROOT = os.environ.get("WAA_MAILBOX_TEST_ROOT") or os.environ.get("WAA_UI_TEST_ROOT")


@unittest.skipUnless(TEST_ROOT, "Task-owned test directory required")
class LargeRuleFileTests(unittest.TestCase):
    def test_thousands_of_rules_roundtrip_beyond_the_old_byte_and_count_limits(self):
        directory = Path(TEST_ROOT) / ("many-rules-" + uuid.uuid4().hex)
        directory.mkdir()
        path = directory / "mailbox.json"
        rules = [backend.rule(index + 1, quantity=index + 2, enabled=index % 3 != 0) for index in range(4096)]
        before = copy.deepcopy(rules)
        mailbox.save_rules(path, rules)
        self.assertGreater(path.stat().st_size, 64 * 1024)
        self.assertEqual(mailbox.load_rules(path), before)
        self.assertEqual(mailbox.parse_rules(rules), before)
        self.assertEqual(rules, before)


if __name__ == "__main__":
    unittest.main()
