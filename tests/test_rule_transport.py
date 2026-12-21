"""Large rules use real Lua, bounded packets and immutable state pages; no game IO."""
import ctypes
from dataclasses import asdict, replace
import json
import re
from pathlib import Path
import queue
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from wow_auction.bridge.winbridge import BridgeError, InputStopped
from wow_auction.desktop import Config, Driver, ProtocolClient, Rule, ValidationError, make_command, make_recovery_command, parse_snapshot
from wow_auction.guardian_service import trade_signature, restore_command
from wow_auction.rule_transport import MAX_COMMAND, PAGE_SIZE, wire_chunks
from tests import test_market_lua as runtime
from tests.test_desktop import MemoryLedger
from tests.test_serial_trade_lua import FIXTURE as SERIAL


class LuaBridge:
    def __init__(self):
        runtime.MarketLuaTests.setUpClass()
        self.lua = runtime.MarketLuaTests.lua
        self.lua.lua_getfield.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p]
        self.lua.lua_settop.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.state = self.lua.luaL_newstate()
        self.lua.luaL_openlibs(self.state)
        guardian = (runtime.SOURCE.parent / "Guardian.lua").read_text(encoding="utf-8-sig")
        fixture = runtime.MarketLuaTests.source + runtime.FIXTURE
        names = set(re.findall(r"^local function (\w+)", fixture, re.M)) | {"S", "DB", "AH", "M"}
        for declaration in re.findall(r"^local ([A-Za-z_]\w*(?:,\s*[A-Za-z_]\w*)*)$", fixture, re.M):
            names.update(name.strip() for name in declaration.split(","))
        exports = "\n".join(f"_G.{name}={name}" for name in sorted(names))
        self.evaluate(runtime.PRELUDE + '\nUnitGUID=function() return "Player-1-00000001" end\n'
                      + guardian + runtime.MarketLuaTests.source + runtime.FIXTURE + runtime.FRAME_ADAPTER + '''
S.running=false; S.ah=true; S.seq=1; S.generation=1
requestItemNames=function() end
C_Container={GetContainerNumSlots=function() return 0 end}
''' + exports, output=False)
        self.commands = []

    def close(self):
        self.lua.lua_close(self.state)

    def evaluate(self, code, *, output=True):
        result = self.lua.luaL_loadstring(self.state, code.encode("utf-8"))
        if result == 0:
            result = self.lua.lua_pcall(self.state, 0, 0, 0)
        if result:
            error = self.lua.lua_tolstring(self.state, -1, None)
            raise AssertionError(error.decode("utf-8", "replace") if error else "Lua failure")
        if output:
            self.lua.lua_getfield(self.state, -10002, b"OUT")
            value = self.lua.lua_tolstring(self.state, -1, None)
            text = value.decode("utf-8")
            self.lua.lua_settop(self.state, 0)
            return text

    def send_command(self, wire):
        if len(wire) > MAX_COMMAND:
            raise AssertionError("single command exceeded transport bound")
        self.commands.append(wire)
        return self.evaluate('command(' + json.dumps(wire) + ',true,true);S.seq=S.seq+1;OUT=json(snapshot())')

    def read_snapshot(self):
        return self.evaluate('S.seq=S.seq+1;OUT=json(snapshot())')

    def recover_snapshot(self):
        return self.read_snapshot()

    def delay(self, _):
        pass


class RuleConfigurationTests(unittest.TestCase):
    def test_no_count_or_wire_limit_and_independent_jump(self):
        for count in (31, 121, 1000):
            config = Config.parse({"rules": [asdict(Rule(itemId=index+1)) for index in range(count)],
                                   "interval": 30, "interval_max": 60,
                                   "jump_interval": 150, "jump_interval_max": 210})
            self.assertEqual(len(config.rules), count)
            self.assertEqual((config.jump_interval, config.jump_interval_max), (150, 210))
            self.assertNotIn("interval", config.to_dict())
            self.assertEqual(trade_signature(config), trade_signature(replace(config, interval=700, interval_max=800)))
            self.assertEqual(trade_signature(config), trade_signature(replace(config, jump_interval=200, jump_interval_max=300)))
            wire = make_command("CONFIG", "final", config)
            packets = list(wire_chunks(wire, "fixture-session", 1, transfer="transfer"))
            self.assertTrue(all(len(packet) <= MAX_COMMAND for packet in packets))
            self.assertEqual(packets[-1].split("|")[1], "final")
        self.assertGreater(len(wire), MAX_COMMAND)

    def test_bounded_guardian_restore_packets_do_not_limit_rows(self):
        saved = dict(progressRevision=1, identity="Player-1-00000001", marketKey="fixture-market",
                     runId="saved", startRequest="original", spent=1000, buyCount=1000,
                     spentBase=0, buyCountBase=0, cursorItemId=1, cursorBought=False, cursorSold=False,
                     cycleId=1, cycleDelay=0, cycleNextAt=1000, cycleComplete=False, runNumber=1,
                     rows=[dict(id=i+1, bought=1, sold=0, boughtBase=0, postCycle=0) for i in range(1000)])
        current = {"session": "session", "runId": "", "inventory": {"identity": saved["identity"], "marketKey": saved["marketKey"]}}
        wire = restore_command("restore", current, saved, "config")
        self.assertGreater(len(wire), MAX_COMMAND)
        self.assertTrue(all(len(row) <= MAX_COMMAND for row in wire_chunks(wire, "session", 1)))


@unittest.skipUnless(runtime.DLL.is_file(), "Existing Lua 5.1 DLL unavailable")
class RuleTransportLuaTests(unittest.TestCase):
    def setUp(self):
        self.bridge = LuaBridge()

    def tearDown(self):
        self.bridge.close()

    def config(self, count=1000):
        return Config(rules=tuple(Rule(itemId=index+1, buyMax=0, sellEnabled=False) for index in range(count)),
                      budget=1000, item_interval_min=5, item_interval_max=5)

    def guardian_driver(self, count=65, *, legacy=False):
        config = replace(self.config(count), auto_reentry=True)
        if legacy:
            self.bridge.evaluate("""
                local original=WAA_Guardian.snapshot
                WAA_Guardian.snapshot=function(db,array,valid,selected)
                    return original(db,array,valid,selected)
                end
            """, output=False)
        ProtocolClient(self.bridge).command("CONFIG", config, require_config_ack=True)
        run_id = self.bridge.evaluate("""
            beginRun("original-start")
            DB.scanCycle={id=1,delay=0,nextDue=1000,completed=false}
            S.inventory={snapshot=function(array)
                return {identity=UnitGUID("player"),marketKey="fixture-market",items=array()}
            end}
            OUT=DB.run.id
        """)
        driver = object.__new__(Driver)
        driver.config, driver._run_id = config, run_id
        driver.active, driver.active_generation = True, 3
        driver.stop, driver.shutdown = threading.Event(), threading.Event()
        driver.emergency = SimpleNamespace(generation=3, latched=threading.Event(), state_lock=threading.RLock())
        driver.notices, driver.journal = queue.Queue(), Mock()
        driver._guardian_path = Path("fixture-never-opened.json")
        driver._guardian = SimpleNamespace(ticket=None,
            observed=SimpleNamespace(pid=42, creation_time=1234, path="fixture-game"),
            store=Mock())
        driver.ledger = MemoryLedger()
        driver.client = ProtocolClient(self.bridge, on_snapshot=driver._on_snapshot, ledger=driver.ledger)
        self.bridge.commands.clear()
        return driver

    def test_large_run_passive_checkpoint_needs_no_commands_and_includes_hidden_counters(self):
        from wow_auction.storage.accounting import _rule_progress_base

        driver = self.guardian_driver(100)
        self.bridge.evaluate('S.currentItem=100; DB.counts["2"]={bought=3,sold=4}', output=False)
        current = driver.client.snapshot()
        self.assertFalse(current["stateComplete"])
        self.assertEqual([row["id"] for row in current["items"]], list(range(69, 101)))
        self.assertTrue(current["guardian"]["complete"])
        saved = driver._guardian.store.update.call_args.kwargs["checkpoint"]
        self.assertEqual(len(saved["rows"]), 100)
        self.assertEqual((saved["rows"][1]["bought"], saved["rows"][1]["sold"]), (3, 4))
        self.assertEqual(_rule_progress_base(current, driver.config.rules)["items"]["2"]["bought"], 3)
        self.assertEqual(self.bridge.commands, [])

    def test_paged_guardian_checkpoint_captures_once_through_snapshot_callbacks(self):
        driver = self.guardian_driver(legacy=True)
        visible = driver.client.snapshot()
        self.assertFalse(visible["stateComplete"])
        self.assertEqual([wire.split("|")[2] for wire in self.bridge.commands],
                         ["STATEBEGIN", "STATEPAGE", "STATEPAGE", "STATEEND"])
        self.assertEqual(driver.journal.snapshot.call_count, 6)
        published = [driver.notices.get_nowait()[1]["seq"] for _ in range(6)]
        self.assertEqual(published, sorted(set(published)))
        store = driver._guardian.store
        store.update.assert_called_once()
        saved = store.update.call_args.kwargs["checkpoint"]
        self.assertEqual(saved["runId"], driver._run_id)
        self.assertEqual(saved["generation"], 3)
        self.assertEqual([row["id"] for row in saved["rows"]], list(range(1, 66)))

    def test_paged_guardian_checkpoint_can_retry_after_transfer_failure_and_reload(self):
        driver = self.guardian_driver(legacy=True)
        send_command = self.bridge.send_command

        def fail_page(wire):
            if wire.split("|")[2] == "STATEPAGE":
                raise BridgeError("fixture page failure")
            return send_command(wire)

        with patch.object(self.bridge, "send_command", side_effect=fail_page):
            with self.assertRaisesRegex(BridgeError, "fixture page failure"):
                driver.client.snapshot()
        self.assertEqual([wire.split("|")[2] for wire in self.bridge.commands], ["STATEBEGIN", "STATEEND"])
        store = driver._guardian.store
        store.update.assert_not_called()
        self.bridge.evaluate('S.session="fixture-reloaded";OUT="ok"')
        driver.client.snapshot(recovering=True)
        store.update.assert_called_once()
        self.assertEqual(store.update.call_args.kwargs["checkpoint"]["sourceSession"], "fixture-reloaded")

    def test_paged_guardian_checkpoint_cancellation_blocks_persistence(self):
        driver = self.guardian_driver(legacy=True)
        send_command = self.bridge.send_command

        def stop_during_page_cleanup(wire):
            reply = send_command(wire)
            if wire.split("|")[2] == "STATEEND":
                driver.stop.set()
            return reply

        with patch.object(self.bridge, "send_command", side_effect=stop_during_page_cleanup):
            with self.assertRaises(InputStopped):
                driver.client.snapshot()
        driver._guardian.store.update.assert_not_called()

    def test_atomic_config_and_complete_frozen_pages_for_1000_rules(self):
        config = self.config()
        baseline = parse_snapshot(self.bridge.read_snapshot())
        packets = list(wire_chunks(make_command("CONFIG", "configured", config), baseline["session"], 1, transfer="config"))
        for packet in packets[:-1]:
            current = parse_snapshot(self.bridge.send_command(packet))
            self.assertEqual(current["configRevision"], 1)
            self.assertEqual(current["itemTotal"], 0)
        current = parse_snapshot(self.bridge.send_command(packets[-1]))
        self.assertEqual((current["configAck"], current["itemTotal"]), ("configured", 1000))
        self.assertLessEqual(len(current["items"]), PAGE_SIZE + 2)
        client = ProtocolClient(self.bridge)
        complete = client.full_snapshot()
        self.assertTrue(complete["stateComplete"])
        self.assertEqual([row["id"] for row in complete["items"]], list(range(1, 1001)))
        self.assertTrue(all(len(packet) <= MAX_COMMAND for packet in self.bridge.commands))
        # Freeze once, then mutate the live source between pages; frozen values stay exact.
        current = parse_snapshot(self.bridge.send_command("WAA1|frozen|STATEBEGIN"))
        self.bridge.evaluate('DB.counts["50"]={bought=900,sold=800};OUT="ok"')
        page = parse_snapshot(self.bridge.send_command("WAA1|second|STATEPAGE|frozen|32"))["statePage"]
        self.assertEqual(next(row["bought"] for row in page["items"] if row["id"] == 50), 0)

    def test_incomplete_mismatched_duplicate_and_stop_never_apply_partial_config(self):
        base = parse_snapshot(self.bridge.read_snapshot())
        packets = list(wire_chunks(make_command("CONFIG", "commit", self.config(121)), base["session"], 1, transfer="t"))
        self.bridge.send_command(packets[0])
        self.bridge.send_command(packets[1])
        # An exact retransmission is harmless; changing its contents is rejected.
        self.assertFalse(parse_snapshot(self.bridge.send_command(packets[1]))["error"])
        changed = packets[1][:-2] + ("30" if packets[1][-2:] != "30" else "31")
        self.assertTrue(parse_snapshot(self.bridge.send_command(changed))["error"])
        self.assertEqual(parse_snapshot(self.bridge.send_command(packets[-1]))["configRevision"], 1)
        self.assertTrue(parse_snapshot(self.bridge.send_command("WAA1|start|START"))["error"])
        self.bridge.send_command("WAA1|stop|STOP")
        self.bridge.evaluate('assert(not S.bulkStage and #DB.config.rules==0);OUT="ok"')

    def test_current_item_always_exported_and_cached_rows_are_not_live(self):
        client = ProtocolClient(self.bridge)
        client.command("CONFIG", self.config(121), require_config_ack=True)
        self.bridge.evaluate('S.currentItem=121;OUT="ok"')
        current = client.snapshot()
        self.assertIn(121, {row["id"] for row in current["items"]})
        self.assertLessEqual(len(current["items"]), PAGE_SIZE + 2)
        self.bridge.send_command("WAA1|page|ITEMPAGE|64")
        current = client.snapshot()
        self.assertNotIn(1, {row["id"] for row in current["items"]})
        self.assertIn(121, {row["id"] for row in current["items"]})

    def test_1000_guardian_rows_restore_atomically_then_resume_same_run(self):
        client = ProtocolClient(self.bridge)
        current = client.command("CONFIG", self.config(), require_config_ack=True)
        saved = dict(progressRevision=1, identity="Player-1-00000001", marketKey="fixture-market",
                     runId="saved-run", startRequest="original-start", spent=1000, buyCount=1000,
                     spentBase=0, buyCountBase=0, cursorItemId=500, cursorBought=False, cursorSold=False,
                     cycleId=2, cycleDelay=0, cycleNextAt=1000, cycleComplete=False, runNumber=1,
                     rows=[dict(id=i+1, bought=1, sold=0, boughtBase=0, postCycle=0) for i in range(1000)])
        current["inventory"] = {"identity": saved["identity"], "marketKey": saved["marketKey"]}
        packets = list(wire_chunks(restore_command("restored", current, saved, current["configAck"]),
                                   current["session"], current["configRevision"], transfer="restore"))
        for packet in packets[:-1]:
            observed = parse_snapshot(self.bridge.send_command(packet))
            self.assertEqual(observed["spent"], 0)
            self.assertEqual(observed["runId"], "")
        observed = parse_snapshot(self.bridge.send_command(packets[-1]))
        self.assertEqual(observed["guardianRestore"]["runId"], "saved-run")
        self.assertEqual((observed["spent"], observed["buyCount"]), (1000, 1000))
        complete = client.full_snapshot()
        self.assertTrue(complete["guardian"]["complete"])
        self.assertEqual(len(complete["guardian"]["rows"]), 1000)
        self.assertTrue(all(row["bought"] == 1 for row in complete["items"]))
        resumed = client.command("RESUME", self.config(), run_id="saved-run")
        self.assertTrue(resumed["running"])
        self.assertEqual(resumed["runStartRequest"], "original-start")
        self.assertEqual(resumed["guardian"]["cursorItemId"], 500)
        self.assertEqual(resumed["spent"], 1000)

    def test_1000_manual_recovery_high_waters_are_not_limited_to_live_page(self):
        client = ProtocolClient(self.bridge)
        current = client.command("CONFIG", self.config(), require_config_ack=True)
        request = dict(request="recovered", session=current["session"], runId="", game=None, local=None,
                       spent=1000, buyCount=1000, bought={str(i+1): 1 for i in range(1000)})
        packets = list(wire_chunks(make_recovery_command(request), current["session"], current["configRevision"]))
        for packet in packets[:-1]:
            self.assertEqual(parse_snapshot(self.bridge.send_command(packet))["spent"], 0)
        observed = parse_snapshot(self.bridge.send_command(packets[-1]))
        self.assertEqual(observed["recovery"]["request"], "recovered")
        complete = client.full_snapshot()
        self.assertEqual(len(complete["items"]), 1000)
        self.assertTrue(all(row["bought"] == 1 for row in complete["items"]))
        self.assertEqual(complete["spent"], 1000)

    def test_duplicate_rule_across_packets_never_replaces_previous_config(self):
        client = ProtocolClient(self.bridge)
        current = client.command("CONFIG", self.config(31), require_config_ack=True)
        original = self.bridge.evaluate('OUT=json(DB.config)')
        fields = make_command("CONFIG", "invalid", self.config(121)).split("|")
        fields[5] += ";" + fields[5].split(";", 1)[0]
        packets = list(wire_chunks("|".join(fields), current["session"], current["configRevision"]))
        for packet in packets:
            result = parse_snapshot(self.bridge.send_command(packet))
        self.assertTrue(result["error"])
        self.assertEqual(self.bridge.evaluate('OUT=json(DB.config)'), original)
        self.assertEqual(result["configAck"], current["configAck"])

    def test_1000_rules_repeat_cycles_with_item_interval_and_pause_resume(self):
        self.bridge.evaluate(SERIAL + r'''
local rules={}
for id=1,1000 do rules[#rules+1]=rule({itemId=id,buyMax=0,sellEnabled=false}) end
local clock=serial(rules)
S.running=true
DB.config.item_interval_min,DB.config.item_interval_max=5,5
beginSerial(clock)
for turn=1,2000 do
    local expected=(turn-1)%1000+1
    assert(S.currentItem==expected and S.intervalUntil, "rule was skipped at "..turn.." current="..tostring(S.currentItem).." interval="..tostring(S.intervalUntil))
    if turn==500 then
        local run=DB.run.id
        command("WAA1|pause|PAUSE",true,true)
        assert(not S.running and DB.run.runPaused and DB.run.id==run)
        command("WAA1|resume|RESUME|"..run,true,true)
        reads(clock)
        assert(S.running and DB.run.id==run and S.currentItem==expected)
    end
    assert(DB.scanCycle.delay==0)
    local ok,err=pcall(advance,clock)
    assert(ok, "turn "..turn..": "..tostring(err))
end
assert(S.currentItem==1 and DB.scanCycle.id>=3 and clock.buys==0 and clock.posts==0)
OUT="ok"
''')


if __name__ == "__main__":
    unittest.main()
