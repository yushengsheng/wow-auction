"""Exercise the real mailbox module in inert, in-memory Lua 5.1 fixtures."""
import ctypes
import os
from pathlib import Path
import unittest


SOURCE = Path(__file__).parents[1] / "addon" / "WoWAuctionAssist" / "Mailbox.lua"
DLL = Path(os.environ.get("WAA_LUA_DLL", str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "obs-studio/bin/64bit/lua51.dll")))

PRELUDE = r'''
local clock = 100
local shown, nativePending = false, false
local mail, totalOverride = {}, nil
local calls, checks, callbacks = {}, 0, 0
local checkAllowed, checkWait = true, 0
local onTake, onCheck
MailFrame = {IsShown=function() return shown end}
Enum = {PlayerInteractionType={MailInfo=17}}
ERR_INV_FULL, ERR_ITEM_MAX_COUNT = "inventory-full", "unique-limit"
C_Timer = {After=function() callbacks = callbacks + 1 end}
C_Mail = {
    IsCommandPending=function() return nativePending end,
    CanCheckInbox=function() return checkAllowed, checkWait end,
}
GetInboxNumItems = function() return #mail, totalOverride or #mail end
GetInboxHeaderInfo = function(index)
    local m = mail[index]
    if not m then return end
    local count = 0
    for slot=1,16 do if m[slot] then count=count+1 end end
    return 1, 1, "private-sender", "private-subject", m.money or 0,
        m.cod or 0, 29, count, false, false, false, false, m.gm or false
end
GetInboxItem = function(index, slot)
    local a = mail[index] and mail[index][slot]
    if a then return a.name or "Material", a.id, 1, a.qty, 1, true, a.currency or false end
end
GetInboxItemLink = function(index, slot)
    local a = mail[index] and mail[index][slot]
    if a then return a.link end
end
CheckInbox = function()
    checks=checks+1
    if onCheck then onCheck() end
end
TakeInboxItem = function(index, slot)
    calls[#calls+1] = {mail=index,slot=slot,id=mail[index][slot].id,qty=mail[index][slot].qty}
    if onTake then onTake(index, slot) end
end
AutoLootMailItem=function() error("must not collect whole mail") end
TakeInboxMoney=function() error("must not take gold") end
DeleteInboxItem=function() error("must not delete mail") end
ReturnInboxItem=function() error("must not return mail") end
GetInboxText=function() error("must not read mail text") end
'''

FIXTURE = r'''
local M = WAA_Mailbox
local function arr(t) return setmetatable(t or {}, {array=true}) end
local function snap() return M.snapshot(arr) end
local function item(id, qty, variant)
    return {id=id,qty=qty,link="|Hitem:"..id..":"..(variant or "0").."|h[Material]|h"}
end
local function open()
    shown=true
    M.on_event("MAIL_SHOW")
end
local function context(blocked, session)
    return {now=clock,session=session or "session-a",blocked=blocked or false}
end
local function advance(t)
    clock=t
    M.tick(clock)
end
local function scan(request)
    request=request or "scan"
    assert(M.command(request,"MAILSCAN",{"WAA1",request,"MAILSCAN"},context()))
    advance(clock+0.3)
    assert(snap().status=="ready", snap().error)
    return snap()
end
local function fields(request, mailIndex, slot, id, qty, value)
    value=value or snap()
    return {"WAA1",request,"MAILTAKE",value.scanId,tostring(value.revision),
        tostring(mailIndex),tostring(slot),tostring(id),tostring(qty),"session-a"}
end
local function take(request, mailIndex, slot, id, qty, value)
    return M.command(request,"MAILTAKE",fields(request,mailIndex,slot,id,qty,value),context())
end
local function removed(index,slot)
    mail[index][slot]=nil
    local keep = mail[index].money and mail[index].money>0
    for i=1,16 do if mail[index][i] then keep=true end end
    if not keep then table.remove(mail,index) end
end
local function confirmed(request)
    local value=snap()
    assert(not M.busy() and value.status=="ready")
    assert(value.receipts[#value.receipts].request==request)
    assert(value.receipts[#value.receipts].status=="confirmed")
end
'''


@unittest.skipUnless(DLL.is_file(), "Existing Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
class MailboxLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lua = ctypes.CDLL(str(DLL))
        cls.lua.luaL_newstate.restype = ctypes.c_void_p
        cls.lua.luaL_openlibs.argtypes = [ctypes.c_void_p]
        cls.lua.luaL_loadstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        cls.lua.luaL_loadstring.restype = ctypes.c_int
        cls.lua.lua_pcall.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        cls.lua.lua_pcall.restype = ctypes.c_int
        cls.lua.lua_tolstring.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_size_t)]
        cls.lua.lua_tolstring.restype = ctypes.c_char_p
        cls.lua.lua_close.argtypes = [ctypes.c_void_p]
        cls.source = SOURCE.read_text(encoding="utf-8-sig")

    def check_lua(self, body):
        state = self.lua.luaL_newstate()
        self.assertTrue(state, "Lua allocation failed")
        try:
            self.lua.luaL_openlibs(state)
            chunk = (PRELUDE + self.source + FIXTURE + body).encode("utf-8")
            result = self.lua.luaL_loadstring(state, chunk)
            if result == 0:
                result = self.lua.lua_pcall(state, 0, 0, 0)
            if result:
                error = self.lua.lua_tolstring(state, -1, None)
                self.fail(error.decode("utf-8", "replace") if error else f"Lua error {result}")
        finally:
            self.lua.lua_close(state)

    def test_load_is_inert_and_empty_snapshots_are_independent_arrays(self):
        self.check_lua('''
assert(checks==0 and #calls==0 and callbacks==0 and not M.busy())
local a,b=snap(),snap()
assert(not a.open and a.version==1 and a.status=="idle")
assert(getmetatable(a.rows).array and getmetatable(a.receipts).array)
a.rows[1]={itemId=9}; a.receipts[1]={request="fake"}
assert(#b.rows==0 and #snap().receipts==0)
advance(1000); M.on_event("MAIL_SUCCESS",3371); M.on_event("MAIL_INBOX_UPDATE")
assert(checks==0 and #calls==0)
''')

    def test_manual_scan_refreshes_once_and_reports_partial_loaded_count(self):
        self.check_lua('''
open(); mail={{item(3371,20)}}; totalOverride=130
local value=scan()
assert(checks==1 and value.loaded==1 and value.total==130 and not value.complete)
for i=1,20 do M.on_event("MAIL_INBOX_UPDATE"); advance(clock+1) end
assert(checks==1 and #calls==0)
assert(M.command("scan","MAILSCAN",{"WAA1","scan","MAILSCAN"},context()))
assert(checks==1)
''')

    def test_scan_reads_loaded_data_during_refresh_cooldown_and_bounds_invalid_data(self):
        self.check_lua('''
open(); checkAllowed=false; checkWait=100; mail={{item(3371,20)}}
assert(M.command("scan","MAILSCAN",{"WAA1","scan","MAILSCAN"},context()))
assert(checks==0 and not M.busy() and snap().status=="ready" and snap().complete)
mail[1][1].link=nil
assert(M.command("scan2","MAILSCAN",{"WAA1","scan2","MAILSCAN"},context()))
assert(M.busy()); advance(109)
assert(checks==0 and not M.busy() and snap().error=="scan_timeout")
''')

    def test_cooldown_scan_waits_for_native_pending_then_can_take_loaded_attachment(self):
        self.check_lua('''
open(); checkAllowed=false; checkWait=100; nativePending=true
mail={{item(3371,20)}}; totalOverride=2
assert(M.command("scan","MAILSCAN",{"WAA1","scan","MAILSCAN"},context()))
advance(100.2); assert(M.busy() and checks==0 and #calls==0)
nativePending=false; advance(100.4)
local value=snap()
assert(not M.busy() and value.status=="ready" and value.loaded==1 and value.total==2 and not value.complete)
assert(checks==0 and #value.rows==1 and value.rows[1].quantity==20)
assert(take("take",1,1,3371,20,value)); removed(1,1); totalOverride=1
advance(100.6); confirmed("take")
assert(checks==0 and #calls==1 and snap().loaded==0 and snap().total==1 and not snap().complete)
''')

    def test_whole_attachment_only_for_21_or_30_from_twenty_plus_ten(self):
        self.check_lua('''
open(); mail={{item(3371,20),item(3371,10),item(3372,7),money=12345}}
local value=scan()
assert(not take("wrong21",1,1,3371,21,value))
assert(snap().request=="wrong21" and snap().status=="error" and snap().error=="target_changed")
assert(not take("wrong30",1,1,3371,30,value))
assert(#calls==0)
assert(take("twenty",1,1,3371,20,value))
assert(#calls==1 and calls[1].qty==20 and snap().status=="taking")
M.on_event("MAIL_SUCCESS",3371); advance(clock+0.2)
assert(M.busy() and #snap().receipts==0)
removed(1,1); M.on_event("MAIL_INBOX_UPDATE"); advance(clock+0.2)
confirmed("twenty")
assert(mail[1][2].qty==10 and mail[1][3].id==3372 and mail[1].money==12345)
assert(#calls==1 and callbacks==0 and snap().revision>value.revision)
advance(clock+20); assert(#calls==1)
''')

    def test_duplicate_same_id_and_quantity_confirm_after_mail_index_shift(self):
        self.check_lua('''
open(); mail={{item(3371,20)},{item(3371,20)},{item(3372,9)}}
local old=scan()
assert(take("first",1,1,3371,20,old)); removed(1,1)
M.on_event("MAIL_INBOX_UPDATE"); advance(clock+0.2); confirmed("first")
local value=snap()
assert(value.rows[1].mail==1 and value.rows[2].mail==2)
assert(not take("stale",2,1,3371,20,old))
assert(not take("shifted",2,1,3371,20,value))
assert(#calls==1)
assert(take("second",1,1,3371,20,value)); removed(1,1)
advance(clock+0.2); confirmed("second")
assert(#calls==2 and #mail==1 and mail[1][1].id==3372)
''')

    def test_cod_gm_currency_and_unselected_targets_are_never_collected(self):
        self.check_lua('''
open(); mail={{item(3371,20),cod=1},{item(3371,20),gm=true},
    {{id=100,qty=3,currency=true,link="currency:100"}},{item(3372,10)}}
local value=scan()
assert(value.rows[1].cod and value.rows[1].blocked and value.rows[2].blocked and value.rows[3].blocked)
assert(not take("cod",1,1,3371,20,value))
assert(not take("gm",2,1,3371,20,value))
assert(not take("currency",3,1,100,3,value))
assert(not take("unselected",4,1,3371,10,value))
assert(not take("slot",4,2,3372,10,value))
assert(#calls==0)
''')

    def test_session_revision_protocol_and_busy_guards(self):
        self.check_lua('''
open(); mail={{item(3371,20)}}; local value=scan()
for _,change in ipairs({{1,"WAA2"},{4,"old-scan"},{5,"0"},{5,"1.5"},
    {6,"0"},{7,"17"},{8,"3372"},{9,"19"},{10,"other-session"}}) do
    local f=fields("bad"..change[1]..change[2],1,1,3371,20,value)
    f[change[1]]=change[2]
    assert(not M.command(f[2],"MAILTAKE",f,context()))
end
local f=fields("extra",1,1,3371,20,value); f[11]="extra"
assert(not M.command("extra","MAILTAKE",f,context()))
f=fields("blocked",1,1,3371,20,value)
assert(not M.command("blocked","MAILTAKE",f,context(true)))
nativePending=true; assert(not take("nativebusy",1,1,3371,20,value))
nativePending=false; assert(take("valid",1,1,3371,20,value))
assert(not take("parallel",1,1,3371,20,value))
assert(#calls==1)
''')

    def test_full_link_or_index_drift_invalidates_revision_before_submission(self):
        self.check_lua('''
open(); mail={{item(3371,20)},{item(3372,10)}}; local value=scan()
mail[1][1].link="|Hitem:3371:random-suffix|h[Material]|h"
assert(not take("changed-link",1,1,3371,20,value))
assert(snap().revision>value.revision and #calls==0)
value=snap(); table.insert(mail,1,{item(3373,1)})
assert(not take("changed-index",1,1,3371,20,value))
assert(#calls==0 and snap().rows[1].itemId==3373)
''')

    def test_request_retry_is_idempotent_even_after_receipt_eviction(self):
        self.check_lua('''
open(); for i=1,34 do mail[i]={item(3371,20)} end
local value=scan()
local first=fields("first",1,1,3371,20,value)
assert(M.command("first","MAILTAKE",first,context()))
assert(M.command("first","MAILTAKE",first,context()))
assert(#calls==1)
removed(1,1); advance(clock+0.2); confirmed("first")
assert(M.command("first","MAILTAKE",first,context()) and #calls==1)
for i=1,33 do
    assert(take("take"..i,1,1,3371,20)); removed(1,1); advance(clock+0.2)
end
assert(#snap().receipts==32 and snap().receipts[1].request=="take2")
assert(M.command("first","MAILTAKE",first,context()) and #calls==34)
first[9]="10"; assert(not M.command("first","MAILTAKE",first,context()))
first[9]="20"
mail={{item(3371,20)}}; scan("new-scan")
assert(not M.command("first","MAILTAKE",first,context()))
assert(snap().error=="scan_changed" and #calls==34)
''')

    def test_new_manual_scans_reset_take_idempotency_cache_without_permanent_limit(self):
        self.check_lua('''
open(); checkAllowed=false; checkWait=100
local oldest
for i=1,4100 do
    mail={{item(3371,20)}}
    local value=scan("scan"..i)
    local f=fields("take"..i,1,1,3371,20,value)
    if i==1 then oldest=f end
    assert(M.command(f[2],"MAILTAKE",f,context()))
    removed(1,1); advance(clock+0.2)
    assert(snap().receipts[#snap().receipts].status=="confirmed")
end
assert(#calls==4100 and checks==0 and #snap().receipts==32)
mail={{item(3371,20)}}; scan("latest-scan")
assert(not M.command("take1","MAILTAKE",oldest,context()))
assert(snap().error=="scan_changed" and #calls==4100)
local f={"WAA1","latest-scan","MAILSCAN"}
assert(M.command("latest-scan","MAILSCAN",f,context()))
assert(checks==0 and #calls==4100)
assert(take("latest-take",1,1,3371,20) and #calls==4101)
''')

    def test_close_stop_timeout_and_late_events_never_resubmit_or_confirm_next(self):
        self.check_lua('''
open(); mail={{item(3371,20)}}; local value=scan()
assert(take("closed",1,1,3371,20,value)); shown=false; M.on_event("MAIL_CLOSED")
assert(not M.busy() and snap().receipts[1].status=="unknown")
M.on_event("MAIL_SUCCESS",3371); M.on_event("MAIL_INBOX_UPDATE"); advance(clock+20)
assert(#calls==1 and snap().receipts[1].status=="unknown")
open(); value=scan("scan2"); assert(take("stopped",1,1,3371,20,value))
M.stop("user_stop"); advance(clock+20)
assert(#calls==2 and snap().receipts[2].error=="user_stop")
value=scan("scan3"); assert(take("timeout",1,1,3371,20,value))
M.on_event("MAIL_SUCCESS",3371); advance(clock+0.2)
assert(M.busy() and #snap().receipts==2)
advance(clock+9); assert(not M.busy() and snap().receipts[3].status=="unknown")
assert(snap().receipts[3].error=="take_timeout" and #calls==3)
M.on_event("MAIL_SUCCESS",3371); removed(1,1); advance(clock+1)
assert(snap().receipts[3].status=="unknown" and #calls==3)
''')

    def test_mail_failed_bag_full_and_unique_limit_stop_without_retry(self):
        for event in ('M.on_event("MAIL_FAILED",3371)',
                      'M.on_event("MAIL_FAILED")',
                      'M.on_event("UI_ERROR_MESSAGE",17,ERR_INV_FULL)',
                      'M.on_event("UI_ERROR_MESSAGE",ERR_ITEM_MAX_COUNT)'):
            with self.subTest(event=event):
                self.check_lua('''
open(); mail={{item(3371,20)}}; local value=scan()
assert(take("take",1,1,3371,20,value))
''' + event + '''
assert(not M.busy() and snap().status=="stopped")
assert(snap().receipts[1].status~="confirmed")
M.on_event("MAIL_SUCCESS",3371); advance(clock+10)
assert(#calls==1 and #snap().receipts==1)
''')

    def test_confirmation_requires_exact_item_delta_and_native_completion(self):
        self.check_lua('''
open(); mail={{item(3371,20),item(3371,10),item(3372,3)}}; local value=scan()
assert(take("take",1,1,3371,20,value))
mail[1][1].qty=1; M.on_event("MAIL_SUCCESS",3371); advance(clock+0.2)
assert(M.busy() and #snap().receipts==0)
mail[1][1]=nil; nativePending=true; advance(clock+0.2)
assert(M.busy())
nativePending=false; advance(clock+0.2); confirmed("take")
assert(#calls==1 and mail[1][2].qty==10 and mail[1][3].qty==3)
''')

    def test_unrelated_attachment_change_is_not_confirmation(self):
        self.check_lua('''
open(); mail={{item(3371,20),item(3372,3)}}; local value=scan()
assert(take("take",1,1,3371,20,value))
mail[1][1]=nil; mail[1][2].qty=2
M.on_event("MAIL_SUCCESS",3371); advance(clock+0.2)
assert(M.busy() and #snap().receipts==0)
advance(clock+9); assert(snap().receipts[1].status=="unknown" and #calls==1)
''')

    def test_row_bound_and_missing_metadata_never_claim_complete(self):
        self.check_lua('''
open()
for i=1,126 do mail[i]={}; for slot=1,16 do mail[i][slot]=item(3371,1) end end
local value=scan()
assert(#value.rows==2000 and not value.complete and value.error=="rows_truncated")
assert(not take("truncated",1,1,3371,1,value) and #calls==0)
mail={{item(3371,20)}}; mail[1][1].link=nil
assert(M.command("missing","MAILSCAN",{"WAA1","missing","MAILSCAN"},context()))
advance(clock+9)
assert(not snap().complete and not M.busy() and snap().error=="scan_timeout")
''')

    def test_scan_cancel_and_synchronous_take_events_are_safe(self):
        self.check_lua('''
open(); checkAllowed=false; checkWait=2; nativePending=true
assert(M.command("cancel","MAILSCAN",{"WAA1","cancel","MAILSCAN"},context()))
M.stop("cancel_scan"); checkAllowed=true; nativePending=false; advance(clock+3)
assert(checks==0 and #calls==0)
mail={{item(3371,20)}}; local value=scan("scan2")
onTake=function(index,slot) removed(index,slot); M.on_event("MAIL_SUCCESS",3371) end
assert(take("take",1,1,3371,20,value)); advance(clock+0.2)
confirmed("take"); assert(#calls==1 and callbacks==0)
''')


if __name__ == "__main__":
    unittest.main()
