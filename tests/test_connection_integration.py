"""Real Lua publisher and real Windows read-only process transport, without a game.

The Lua runtime is a test dependency only. Tests never inspect a game, user
configuration, character data, or a production cache. A differing Lua ABI is
reported explicitly rather than weakening the production layout verifier.
"""
import ctypes
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
import unittest
import zlib

from wow_auction.bridge.memory_bridge import MemoryBridgeError, MemoryReader
from wow_auction.bridge.winbridge import WindowsBridge
from tests.test_market_lua import core_addon_source


ROOT = Path(__file__).resolve().parents[1]
DLL = Path(os.environ.get("WAA_LUA_DLL", str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) /
                                          "obs-studio/bin/64bit/lua51.dll")))
WORK = Path(os.environ.get("WAA_CONNECTION_TEST_ROOT", str(ROOT / "测试文件夹" / "connection-integration")))

PRELUDE = r'''
IT = {now=100, frames={}, bindings={}, timers={}, deferred={}, trades=0, focus=nil}
GetServerTime=function() return 1700000000+math.floor(IT.now) end
GetTime=function() return IT.now end
GetTimePreciseSec=GetTime
GetMoney=function() return 0 end
GetCurrentKeyBoardFocus=function() return IT.focus end
IsFalling=function() return false end
UIParent={}
SlashCmdList={}
C_Item={GetItemInfo=function() return "fixture",nil,nil,nil,nil,nil,nil,20 end}
C_Container={GetContainerNumSlots=function() return 0 end}
C_AuctionHouse={}
for _,name in ipairs({"StartCommoditiesPurchase","ConfirmCommoditiesPurchase","PostCommodity","CancelAuction"}) do
    C_AuctionHouse[name]=function() IT.trades=IT.trades+1; error("fixture forbids trading") end
end
C_Timer={After=function(delay, fn)
    IT.deferred[#IT.deferred+1]={at=IT.now+delay, fn=fn}
end, NewTicker=function(interval, fn)
    IT.timers[#IT.timers+1]={interval=interval, next=IT.now+interval, fn=fn}
end}
local noop=function() end
local methods={}
function methods:SetScript(name, fn) self.scripts[name]=fn end
function methods:GetName() return self.name end
function methods:SetText(text) self.text=text end
function methods:GetText() return self.text or "" end
function methods:Show() self.shown=true end
function methods:Hide()
    self.shown=false
    if self.scripts.OnHide then self.scripts.OnHide(self) end
end
function methods:IsShown() return self.shown end
function methods:SetFocus() IT.focus=self end
function methods:HasFocus() return IT.focus==self end
function methods:ClearFocus()
    local owned=IT.focus==self
    if owned then IT.focus=nil end
    if owned and self.scripts.OnEditFocusLost then self.scripts.OnEditFocusLost(self) end
end
function CreateFrame(kind,name,parent)
    local value=setmetatable({name=name, scripts={}, shown=true}, {__index=function(_,key) return methods[key] or noop end})
    if name then IT.frames[name]=value end
    return value
end
function methods:CreateFontString() return CreateFrame("Font") end
ClearOverrideBindings=function() IT.bindings={} end
SetOverrideBindingClick=function(_,_,key,name) IT.bindings[key]=name; return true end
function IT_key(key)
    local frame=IT.frames[IT.bindings[key]]
    if frame and frame.scripts.OnClick then frame.scripts.OnClick(frame) end
end
function IT_enter(text)
    local receiver=IT.frames.WAA_BackgroundReceiver
    receiver:SetText(text)
    receiver.scripts.OnEnterPressed(receiver)
end
function IT_pulse(delta)
    IT.now=IT.now+delta
    local callbacks=IT.deferred
    IT.deferred={}
    for _,entry in ipairs(callbacks) do
        if IT.now>=entry.at then entry.fn()
        else IT.deferred[#IT.deferred+1]=entry end
    end
    for _,timer in ipairs(IT.timers) do
        if IT.now>=timer.next then timer.next=IT.now+timer.interval; timer.fn() end
    end
end
'''

FOOTER = r'''
onEvent("ADDON_LOADED",ADDON)
function IT_mode(mode) SlashCmdList.WAA(mode) end
function IT_auction(visible) setAuctionHouseVisible(visible); publishTelemetry() end
function IT_publish() publishTelemetry() end
function IT_status()
    return json({runtime=jit and jit.version or _VERSION, mode=S.keys.mode,
        command=S.keys.command, bootstrapActive=S.bootstrapActive,
        ready=S.receiverReady, trades=IT.trades, running=S.running})
end
'''


class LuaProcess:
    def __init__(self):
        self.api = ctypes.CDLL(str(DLL))
        self.api.luaL_newstate.restype = ctypes.c_void_p
        for name, args, result in (
            ("luaL_openlibs", [ctypes.c_void_p], None),
            ("luaL_loadstring", [ctypes.c_void_p, ctypes.c_char_p], ctypes.c_int),
            ("lua_pcall", [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int], ctypes.c_int),
            ("lua_tolstring", [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p], ctypes.c_char_p),
            ("lua_settop", [ctypes.c_void_p, ctypes.c_int], None),
            ("lua_close", [ctypes.c_void_p], None),
        ):
            function = getattr(self.api, name)
            function.argtypes, function.restype = args, result
        self.state = self.api.luaL_newstate()
        if not self.state:
            raise RuntimeError("Lua fixture allocation failed")
        self.api.luaL_openlibs(self.state)
        self.source = core_addon_source()
        self.reload()

    def execute(self, text, returns=False):
        self.api.lua_settop(self.state, 0)
        status = self.api.luaL_loadstring(self.state, text.encode("utf-8"))
        if not status:
            status = self.api.lua_pcall(self.state, 0, 1 if returns else 0, 0)
        if status:
            error = self.api.lua_tolstring(self.state, -1, None)
            raise RuntimeError(error.decode("utf-8", "replace") if error else "Lua fixture failed")
        if returns:
            return self.api.lua_tolstring(self.state, -1, None).decode("utf-8")

    def reload(self):
        self.execute(PRELUDE + self.source + FOOTER)

    def close(self):
        self.api.lua_close(self.state)


def child_main(runtime_factory=LuaProcess):
    commands = queue.Queue()
    def receive():
        for line in sys.stdin:
            commands.put(json.loads(line))
        commands.put({"op": "stop"})
    runtime = runtime_factory()
    threading.Thread(target=receive, daemon=True).start()
    print(runtime.execute("return IT_status()", True), flush=True)
    last = time.monotonic()
    try:
        while True:
            now = time.monotonic()
            runtime.execute("IT_pulse(" + repr(now - last) + ")")
            last = now
            try:
                command = commands.get(timeout=.02)
            except queue.Empty:
                continue
            if command["op"] == "stop":
                break
            if command["op"] == "reload":
                runtime.reload()
            else:
                runtime.execute(command["lua"])
            print(runtime.execute("return IT_status()", True), flush=True)
    finally:
        runtime.close()


class Publisher:
    def __init__(self, child_script=None, work=None):
        work = Path(work) if work is not None else WORK
        work.mkdir(parents=True, exist_ok=True)
        environment = dict(os.environ, TEMP=str(work), TMP=str(work), PYTHONDONTWRITEBYTECODE="1",
                           PYTHONIOENCODING="utf-8")
        module = "tests." + Path(child_script or __file__).stem
        self.process = subprocess.Popen([sys.executable, "-B", "-m", module, "--publisher"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", env=environment, cwd=ROOT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.responses = queue.Queue()
        def receive():
            for line in self.process.stdout:
                try:
                    self.responses.put(json.loads(line))
                except ValueError:
                    self.responses.put(RuntimeError("unexpected fixture output"))
            self.responses.put(RuntimeError("publisher exited"))
        threading.Thread(target=receive, daemon=True).start()
        try:
            self.status = self.receive()
            self.reader = MemoryReader(self.process.pid, lambda: None, cache_path=None)
        except BaseException:
            self.close()
            raise

    def receive(self):
        value = self.responses.get(timeout=10)
        if isinstance(value, Exception):
            raise value
        return value

    def send(self, lua=None, operation="eval"):
        self.process.stdin.write(json.dumps({"op": operation, "lua": lua}) + "\n")
        self.process.stdin.flush()
        self.status = self.receive()
        return self.status

    def close(self):
        if hasattr(self, "reader"):
            self.reader.close()
        if self.process.poll() is None:
            try:
                self.process.stdin.write('{"op":"stop"}\n')
                self.process.stdin.flush()
                self.process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                self.process.terminate()
                self.process.wait(timeout=5)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            stream.close()

    def find(self, **options):
        return self.reader.find(seconds=3, byte_limit=512 * 1024**2, discover=True, **options)


@unittest.skipUnless(os.name == "nt" and DLL.is_file(), "Requires Windows and an existing test Lua DLL")
class ConnectionIntegrationTests(unittest.TestCase):
    def publisher(self):
        publisher = Publisher()
        def release():
            publisher.close()
            self.assertEqual(publisher.process.returncode, 0, "Fixture subprocess did not exit normally")
            self.assertIsNone(publisher.reader.handle, "Read-only process handle was not released")
        self.addCleanup(release)
        return publisher

    def test_real_lua_cold_envelope_and_default_fallback_binding(self):
        publisher = self.publisher()
        frame = publisher.find()
        toc = (ROOT / "addon/WoWAuctionAssist/WoWAuctionAssist.toc").read_text(encoding="utf-8-sig")
        self.assertEqual(frame["value"]["telemetry"]["uiVersion"],
                         re.search(r"(?m)^## Version: ([^\r\n]+)", toc).group(1))
        self.assertEqual(frame["value"]["telemetry"]["keys"]["command"], "F7")
        self.assertFalse(frame["value"]["running"])
        self.assertEqual(frame["value"]["items"], [])
        self.assertEqual(publisher.status["trades"], 0)
        budget = {"deadline": time.monotonic()+2, "bytes": 0, "limit": 2*1024**2, "regions": 0}
        learned = publisher.reader._learn_anchor(frame, budget)
        print(json.dumps({"runtime": publisher.status["runtime"], "cold_envelope": True,
            "anchor_supported": learned is not None, "read_bytes": publisher.reader.last_stats["bytes"],
            "trade_calls": 0}), flush=True)

    def test_real_bridge_cold_primary_connection_and_reload_without_input(self):
        publisher = self.publisher()
        frame = publisher.find()
        budget = {"deadline": time.monotonic()+2, "bytes": 0, "limit": 2*1024**2, "regions": 0}
        if publisher.reader._learn_anchor(frame, budget) is None:
            self.skipTest("Test Lua DLL ABI unsupported; cold envelope passed but strict anchor/bridge remains unverified")
        publisher.send('IT_mode("primary")')
        publisher.reader.close()
        publisher.reader = MemoryReader(publisher.process.pid, lambda: None, cache_path=None)
        bridge = object.__new__(WindowsBridge)
        bridge._reader, bridge._last_frame, bridge._read_totals = publisher.reader, None, None
        bridge._closed, bridge.stop = False, threading.Event()
        bridge.emergency_pressed = lambda: False
        publisher.reader.check_stop = bridge._check_stop
        bridge.last_read_stats = {}
        bridge.command_key, bridge.action_key = 0x76, 0x75
        bridge.zero_key, bridge.one_key, bridge.commit_key = 0x78, 0x79, 0x7A
        bridge.assert_ready = lambda: self.assertTrue(publisher.reader.alive())
        bridge.delay = time.sleep
        def forbid_input(*args, **kwargs):
            self.fail("Cold discovery or reload recovery attempted input")
        bridge._burst = forbid_input
        first = json.loads(bridge.read_snapshot())
        self.assertEqual(first["telemetry"]["keys"]["command"], "F14")
        self.assertEqual(bridge.command_key, 0x7D)
        self.assertTrue(bridge.last_read_stats["anchor"])
        self.assertFalse(first["ah"])
        publisher.send('IT_auction(true)')
        newer = json.loads(bridge.read_snapshot())
        self.assertGreater(newer["seq"], first["seq"])
        self.assertTrue(newer["ah"])
        publisher.send(operation="reload")
        recovered = json.loads(bridge.recover_snapshot())
        self.assertNotEqual(recovered["session"], newer["session"])
        self.assertEqual(recovered["telemetry"]["keys"]["command"], "F7")
        self.assertEqual(bridge.command_key, 0x76)
        self.assertFalse(recovered["running"])
        publisher.send(operation="reload")
        automatic = json.loads(bridge.read_snapshot())
        self.assertNotEqual(automatic["session"], recovered["session"])
        self.assertFalse(automatic["running"])
        self.assertEqual(publisher.status["trades"], 0)
        print(json.dumps({"strict_anchor": True, "passive_cold_start": True,
                          "reload_recovered": True, "normal_read_recovers_reload": True,
                          "trade_calls": 0, "input_calls": 0}), flush=True)

    def test_actual_primary_binding_needs_f14_not_default_f7(self):
        publisher = self.publisher()
        self.assertEqual(publisher.send('IT_mode("primary")')["command"], "F14")
        self.assertFalse(publisher.send('IT_key("F7")')["bootstrapActive"])
        self.assertTrue(publisher.send('IT_key("F14")')["bootstrapActive"])
        nonce = "a" * 32
        bits = "".join(f"{int(digit, 16):04b}" for digit in nonce)
        script = ";".join('IT_key("' + ("F17" if bit == "1" else "F16") + '")' for bit in bits)
        self.assertTrue(publisher.send(script + ';IT_key("F18")')["ready"])
        ready = publisher.find(receiver_nonce=nonce, bootstrap_nonce=nonce)
        self.assertEqual(ready["value"]["telemetry"]["keys"]["command"], "F14")
        wire = "WAA1|integration|CHALLENGE|" + "b" * 32
        packet = f"WAA2CMD|{nonce}|{len(wire)}|{zlib.adler32(wire.encode()):08x}|{wire}"
        self.assertFalse(publisher.send('IT_enter("' + packet + '")')["ready"])
        complete = publisher.find(challenge="b"*32, closed=True)
        self.assertFalse(complete["value"]["running"])
        self.assertEqual(publisher.status["trades"], 0)


if __name__ == "__main__":
    if "--publisher" in sys.argv:
        child_main()
    else:
        unittest.main()
