"""Guardian checkpoint/restore against real Lua with synthetic character data."""
from pathlib import Path
import unittest

from tests import test_market_lua as runtime


MODULE = Path(__file__).resolve().parents[1] / "addon/WoWAuctionAssist/Guardian.lua"
PRELUDE = r'''
local PLAYER_ID="Player-1-00000001"
UnitGUID=function(unit) assert(unit=="player"); return PLAYER_ID end
C_Container={GetContainerNumSlots=function() return 0 end}
local trades=0
local forbidden=function() trades=trades+1; error("fixture forbids trading") end
C_AuctionHouse.StartCommoditiesPurchase=forbidden
C_AuctionHouse.ConfirmCommoditiesPurchase=forbidden
C_AuctionHouse.PostCommodity=forbidden
C_AuctionHouse.CancelAuction=forbidden
'''

FIXTURE = r'''
local G=_G.WAA_Guardian
S.running=false; S.ah=true; S.configAck="frozen-config"
DB.spent,DB.buyCount,DB.runNumber=80,7,2
DB.config.rules={rule({itemId=3371}),rule({itemId=3372})}
DB.counts={["3371"]={bought=8,sold=3,extra="kept"},["3372"]={bought=5,sold=6},["999"]={bought=99,sold=88}}
DB.run={id="disk-run",startRequest="disk-start",spentBase=40,buyCountBase=2,
    boughtBase={["3371"]=2,["3372"]=1},runningIntent=false,runPaused=true}
DB.scanCycle={id=4,delay=180,nextDue=1100,completed=true}
DB.strategyPostCycle={["3371"]=4,["3372"]=3,["999"]=5}
DB.mail={preserve=true}; DB.history={preserve=true}
local function fields(changes)
    local value={"WAA1","guardian-request","GUARDIANRESTORE",S.session,"disk-run",PLAYER_ID,
        "checkpoint-run","original-start","frozen-config","100","10","25","3","3371","1","0",
        "9","180","1200","0","3","2","3371,10,4,4,9;3372,6,2,1,7"}
    for key,item in pairs(changes or {}) do value[key]=item end
    return value
end
local function send(value) command(table.concat(value,"|"),true,true) end
local function rejected(changes)
    local before=json(DB)
    local value=fields(changes)
    send(value)
    assert(json(DB)==before and S.ack~=value[2] and S.error~="" and not G.receipt())
end
local function sameRun()
    DB.runNumber=3
    DB.run={id="checkpoint-run",startRequest="original-start",spentBase=25,buyCountBase=3,
        boughtBase={["3371"]=4,["3372"]=1},runningIntent=true,runPaused=false,
        cursorItemId=3371,cursorBought=false,cursorSold=false}
    DB.scanCycle={id=9,delay=180,nextDue=1200,completed=false}
    DB.strategyPostCycle["3371"],DB.strategyPostCycle["3372"]=8,7
    assert(G.bind(DB,true)==1)
end
'''


@unittest.skipUnless(runtime.DLL.is_file(), "Existing Lua 5.1 DLL unavailable; set WAA_LUA_DLL")
class GuardianLuaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        runtime.MarketLuaTests.setUpClass.__func__(cls)
        cls.source = PRELUDE + MODULE.read_text(encoding="utf-8-sig") + cls.source

    def check_lua(self, body):
        runtime.MarketLuaTests.check_lua(self, FIXTURE + body)

    def check_reload(self, before, after):
        state = self.lua.luaL_newstate()
        self.assertTrue(state)
        try:
            self.lua.luaL_openlibs(state)
            reload = r'''
S.running=false; S.ah=false; S.generation=0
buildUI=function() end
requestItemNames=function() end
publishTelemetry=function() end
C_Timer.NewTicker=function() end
onEvent("ADDON_LOADED",ADDON)
'''
            chunks = [runtime.PRELUDE + self.source + runtime.FIXTURE + runtime.FRAME_ADAPTER + FIXTURE + before + "\nWoWAuctionAssistDB=DB",
                      runtime.PRELUDE + self.source + runtime.FIXTURE + runtime.FRAME_ADAPTER + reload + after]
            for chunk in chunks:
                result = self.lua.luaL_loadstring(state, chunk.encode("utf-8"))
                if result == 0:
                    result = self.lua.lua_pcall(state, 0, 0, 0)
                if result:
                    error = self.lua.lua_tolstring(state, -1, None)
                    self.fail(error.decode("utf-8", "replace") if error else f"Lua error {result}")
        finally:
            self.lua.lua_close(state)

    def test_metadata_is_ordered_small_and_uses_original_run_baselines(self):
        self.check_lua(r'''
DB.run.startRequest="original-start"; DB.run.runningIntent=true; DB.run.runPaused=false
DB.run.cursorItemId=3372; DB.run.cursorBought=true
assert(G.bind(DB,true)==1)
local before=json(DB)
local value=snapshot()
local meta=value.guardian
assert(meta.version==2 and meta.identity==PLAYER_ID and meta.runNumber==2)
assert(meta.progressRevision==1)
assert(meta.spentBase==40 and meta.buyCountBase==2 and meta.cursorItemId==3372)
assert(meta.cursorBought and not meta.cursorSold and meta.cycleComplete)
assert(#meta.rows==2 and meta.rows[1].id==3371 and meta.rows[2].id==3372)
assert(meta.rows[1].boughtBase==2 and meta.rows[1].postCycle==4)
assert(meta.spent==nil and meta.runId==nil and meta.rows[1].bought==nil)
assert(value.telemetry.guardianRestoreVersion==2 and value.guardianRestore==nil)
assert(json(DB)==before)
''')

    def test_metadata_rejects_missing_run_identity_secret_or_invalid_bounds(self):
        self.check_lua(r'''
assert(G.snapshot(DB,arr,false)==nil)
local guid=UnitGUID; UnitGUID=function() return nil end; assert(snapshot().guardian==nil)
UnitGUID=function() return "not ascii\n" end; assert(snapshot().guardian==nil)
UnitGUID=guid; issecretvalue=function(value) return value==PLAYER_ID end
assert(snapshot().guardian==nil)
issecretvalue=nil; DB.runNumber=0; assert(snapshot().guardian==nil)
DB.runNumber=2; DB.run.cursorItemId=999; assert(snapshot().guardian==nil)
DB.run.cursorItemId=nil; DB.strategyPostCycle["3371"]=5; assert(snapshot().guardian==nil)
DB.strategyPostCycle["3371"]=4; DB.scanCycle=nil; assert(snapshot().guardian==nil)
''')

    def test_revision_changes_only_for_complete_progress_group_changes(self):
        self.check_lua(r'''
DB.config.interval_max=200
local function revision(expected)
    local meta=snapshot().guardian
    assert(meta and meta.version==2 and meta.progressRevision==expected and DB.run.progressRevision==expected)
end
revision(1); revision(1)
DB.spent=81; DB.buyCount=8; DB.counts["3371"].bought=9; revision(1)
DB.scanCycle.id=5; revision(2)
DB.scanCycle.delay=181; revision(3)
DB.scanCycle.nextDue=1101; revision(4)
DB.scanCycle.completed=false; revision(5)
DB.run.cursorItemId=3371; revision(6)
DB.run.cursorBought=true; revision(7)
DB.run.cursorSold=true; revision(8)
DB.strategyPostCycle["3371"]=5; revision(9)
DB.strategyPostCycle["3372"]=4; revision(10); revision(10)
local signature=DB.run.progressSignature
DB.run.cursorItemId=999; assert(snapshot().guardian==nil and DB.run.progressRevision==10 and DB.run.progressSignature==signature)
''')

    def test_saved_revision_signature_mismatch_is_never_repaired_by_snapshot(self):
        self.check_lua(r'''
sameRun()
local copy={}; for key,value in pairs(DB.run) do copy[key]=value end; DB.run=copy
DB.run.progressSignature="corrupt-saved-signature"
assert(G.bind(DB,true)==nil and snapshot().guardian==nil)
assert(DB.run.progressRevision==1 and DB.run.progressSignature=="corrupt-saved-signature")
rejected({[5]="checkpoint-run"})
''')

    def test_restored_revision_is_saved_and_does_not_increment_without_change(self):
        self.check_lua(r'''
send(fields({[22]="7"}))
assert(S.error=="" and DB.run.progressRevision==7 and type(DB.run.progressSignature)=="string")
assert(snapshot().guardian.progressRevision==7 and snapshot().guardian.progressRevision==7)
DB.run.cursorItemId=3372
assert(snapshot().guardian.progressRevision==8)
''')

    def test_same_cycle_different_cursor_is_recovered_using_newer_revision(self):
        self.check_lua(r'''
sameRun(); DB.run.cursorItemId=3372
assert(G.bind(DB,true)==2)
send(fields({[5]="checkpoint-run",[22]="3"}))
assert(S.error=="" and DB.run.cursorItemId==3371 and DB.run.progressRevision==3)
assert(DB.scanCycle.id==9 and DB.run.cursorBought and not DB.run.cursorSold and not S.running and trades==0)
''')

    def test_same_cycle_newer_disk_revision_wins_with_different_cursor(self):
        self.check_lua(r'''
sameRun(); DB.run.cursorItemId=3372; DB.run.cursorBought=true; DB.run.cursorSold=true
assert(G.bind(DB,true)==2)
send(fields({[5]="checkpoint-run",[22]="1"}))
assert(S.error=="" and DB.run.cursorItemId==3372 and DB.run.progressRevision==2)
assert(DB.run.cursorBought and DB.run.cursorSold and DB.strategyPostCycle["3371"]==8 and not S.running and trades==0)
''')

    def test_revision_overflow_never_wraps_or_labels_changed_group_as_valid(self):
        self.check_lua(r'''
sameRun()
local copy={}; for key,value in pairs(DB.run) do copy[key]=value end; DB.run=copy
DB.run.progressRevision=9007199254740991
assert(G.bind(DB,true)==9007199254740991)
local signature=DB.run.progressSignature
DB.run.cursorItemId=3372
assert(snapshot().guardian==nil and DB.run.progressRevision==9007199254740991 and DB.run.progressSignature==signature)
''')

    def test_logout_updates_complete_progress_after_reentry_cleanup(self):
        self.check_lua(r'''
sameRun(); DB.run.cursorItemId=3372
local order=""; Reentry={event=function() end,stop=function() order=order.."R" end}
local bind=G.bind
G.bind=function(...) order=order.."G"; return bind(...) end
UnitGUID=function() return nil end
onEvent("PLAYER_LOGOUT")
assert(order=="RG" and DB.run.progressRevision==2 and not S.running and trades==0)
''')

    def test_real_reload_keeps_revision_and_signature_for_unchanged_progress(self):
        self.check_reload(r'''
sameRun(); DB.run.cursorItemId=3372; DB.run.cursorBought=true; DB.run.cursorSold=true
assert(snapshot().guardian.progressRevision==2)
EXPECTED_REV,EXPECTED_SIG=DB.run.progressRevision,DB.run.progressSignature
''', r'''
assert(DB.run.progressRevision==EXPECTED_REV and DB.run.progressSignature==EXPECTED_SIG)
local meta=snapshot().guardian
assert(meta and meta.version==2 and meta.progressRevision==EXPECTED_REV and meta.cursorItemId==3372)
assert(meta.cursorBought and meta.cursorSold and DB.run.progressSignature==EXPECTED_SIG)
''')

    def test_real_reload_never_trusts_signature_for_different_saved_progress(self):
        self.check_reload(r'''
sameRun(); DB.run.cursorItemId=3372
EXPECTED_SIG=DB.run.progressSignature
''', r'''
assert(DB.run.progressRevision==1 and DB.run.progressSignature==EXPECTED_SIG)
assert(snapshot().guardian==nil and DB.run.progressSignature==EXPECTED_SIG)
''')

    def test_restore_preserves_original_bases_high_waters_and_other_history(self):
        self.check_lua(r'''
local mail,history=DB.mail,DB.history
send(fields())
assert(S.ack=="guardian-request" and S.error=="" and not S.running and trades==0)
assert(DB.run.id=="checkpoint-run" and DB.run.startRequest=="original-start" and DB.runNumber==3)
assert(DB.run.spentBase==25 and DB.run.buyCountBase==3 and DB.run.boughtBase["3371"]==4)
assert(DB.spent==100 and DB.buyCount==10 and DB.counts["3371"].bought==10 and DB.counts["3372"].sold==6)
assert(DB.counts["3371"].extra=="kept" and DB.counts["999"].bought==99)
assert(DB.strategyPostCycle["3371"]==9 and DB.strategyPostCycle["3372"]==7 and DB.strategyPostCycle["999"]==5)
assert(DB.run.runningIntent and not DB.run.runPaused and DB.run.cursorItemId==3371 and DB.run.cursorBought and not DB.run.cursorSold)
assert(DB.scanCycle.id==9 and DB.scanCycle.delay==180 and DB.scanCycle.nextDue==1200 and not DB.scanCycle.completed)
assert(DB.mail==mail and DB.history==history and validRun(DB.run))
local value=snapshot()
assert(value.runSpent==75 and value.runBuyCount==7 and value.guardianRestore.request=="guardian-request")
assert(value.guardianRestore.session==S.session and value.guardianRestore.runId=="checkpoint-run")
assert(value.guardianRestore.startRequest=="original-start")
''')

    def test_input_high_waters_cannot_reduce_existing_totals(self):
        self.check_lua(r'''
send(fields({[10]="50",[11]="5",[23]="3371,6,1,4,2;3372,4,2,1,2"}))
assert(S.error=="" and DB.spent==80 and DB.buyCount==7)
assert(DB.counts["3371"].bought==8 and DB.counts["3371"].sold==3 and DB.counts["3372"].bought==5)
assert(DB.run.spentBase==25 and DB.run.buyCountBase==3 and DB.run.boughtBase["3371"]==4)
assert(not S.running and trades==0)
''')

    def test_wrong_session_identity_current_run_or_config_ack_are_atomic_rejections(self):
        for index, value in ((4, "old-session"), (5, "another-run"), (6, "Player-1-00000002"),
                             (9, "old-config"), (9, ""), (7, ""), (8, "")):
            with self.subTest(field=index):
                self.check_lua(f'rejected({{[{index}]="{value}"}})')

    def test_fixed_field_count_and_ascii_request_are_strict(self):
        self.check_lua(r'''
local value=fields(); value[24]="extra"
local before=json(DB); send(value); assert(json(DB)==before and S.error~="" and not G.receipt())
value=fields(); value[23]=nil; send(value); assert(json(DB)==before and not G.receipt())
value=fields({[2]="bad request"}); send(value); assert(json(DB)==before and not G.receipt())
''')

    def test_busy_current_session_and_manual_stop_never_restore(self):
        self.check_lua(r'''
local blockers={"running","op","send","pending","armed","verify","draining","scanActive","fatalError","metadataRequest","stopMode"}
for _,key in ipairs(blockers) do
    local old=S[key]; S[key]=key=="stopMode" and "pause" or true
    rejected(); S[key]=old
end
S.ah=false; rejected(); S.ah=true
local active = Market.active
Market.active=function() return true end; rejected(); Market.active=active
Mail={busy=function() return true end}; rejected(); Mail=nil
Merchant={busy=function() return true end}; rejected(); Merchant=nil
assert(trades==0)
''')

    def test_same_run_number_requires_same_id_and_newer_run_is_not_overwritten(self):
        self.check_lua(r'''
DB.runNumber=4; rejected()
DB.runNumber=3; rejected()
sameRun()
send(fields({[5]="checkpoint-run"}))
assert(S.error=="" and DB.runNumber==3 and DB.run.id=="checkpoint-run")
''')

    def test_missing_new_database_can_restore_proven_checkpoint_run_number(self):
        self.check_lua(r'''
DB.run,DB.runNumber=nil,nil
send(fields({[5]=""}))
assert(S.error=="" and DB.runNumber==3 and DB.run.id=="checkpoint-run" and not S.running)
''')

    def test_unknown_or_invalid_current_run_number_is_rejected(self):
        self.check_lua(r'''
DB.runNumber=nil; rejected()
DB.runNumber=-1; rejected()
DB.runNumber=0/0; local value=fields(); send(value); assert(not G.receipt())
''')

    def test_older_disk_pause_or_end_does_not_start_automation(self):
        self.check_lua(r'''
assert(DB.run.runPaused and not DB.run.runningIntent)
S.automationStopped=true
send(fields())
assert(DB.run.runningIntent and not DB.run.runPaused and not S.running and S.automationStopped and trades==0)
''')

    def test_same_run_disk_pause_or_end_is_never_reopened_by_restore(self):
        self.check_lua(r'''
sameRun(); DB.run.runPaused=true
rejected({[5]="checkpoint-run"})
DB.run.runPaused=false; DB.run.runningIntent=false
rejected({[5]="checkpoint-run"})
assert(DB.run.runningIntent==false and not S.running and trades==0)
''')

    def test_newer_same_run_disk_progress_is_preserved_as_one_group(self):
        self.check_lua(r'''
sameRun()
DB.scanCycle={id=10,delay=180,nextDue=1400,completed=false}
DB.run.cursorItemId,DB.run.cursorBought,DB.run.cursorSold=3372,true,true
DB.strategyPostCycle["3371"],DB.strategyPostCycle["3372"]=10,2
assert(G.bind(DB,true)==2)
send(fields({[5]="checkpoint-run",[22]="1"}))
assert(S.error=="" and DB.scanCycle.id==10 and DB.scanCycle.nextDue==1400)
assert(DB.run.cursorItemId==3372 and DB.run.cursorBought and DB.run.cursorSold)
assert(DB.strategyPostCycle["3371"]==10 and DB.strategyPostCycle["3372"]==2)
assert(DB.spent==100 and DB.counts["3371"].bought==10 and not S.running and trades==0)
''')

    def test_newer_checkpoint_progress_is_not_polluted_by_older_disk_posts(self):
        self.check_lua(r'''
sameRun(); DB.scanCycle.id=8; DB.scanCycle.nextDue=1100
DB.run.cursorItemId=3372; DB.run.cursorBought=true; DB.run.cursorSold=true
DB.strategyPostCycle["3371"],DB.strategyPostCycle["3372"]=8,8
assert(G.bind(DB,true)==2)
send(fields({[5]="checkpoint-run",[22]="3"}))
assert(S.error=="" and DB.scanCycle.id==9 and DB.scanCycle.nextDue==1200)
assert(DB.run.cursorItemId==3371 and DB.run.cursorBought and not DB.run.cursorSold)
assert(DB.strategyPostCycle["3371"]==9 and DB.strategyPostCycle["3372"]==7)
assert(not S.running and trades==0)
''')

    def test_same_cycle_completed_disk_group_wins_without_mixing_posts(self):
        self.check_lua(r'''
sameRun(); DB.scanCycle.completed=true; DB.run.cursorItemId=nil
DB.run.cursorBought=true; DB.run.cursorSold=true
DB.strategyPostCycle["3371"],DB.strategyPostCycle["3372"]=9,0
assert(G.bind(DB,true)==2)
send(fields({[5]="checkpoint-run",[22]="1"}))
assert(S.error=="" and DB.scanCycle.completed and DB.run.cursorItemId==nil)
assert(DB.run.cursorBought and DB.run.cursorSold and DB.strategyPostCycle["3372"]==0)
''')

    def test_same_cycle_same_cursor_proven_later_phase_wins(self):
        self.check_lua(r'''
sameRun(); DB.run.cursorBought=true; DB.run.cursorSold=true
DB.strategyPostCycle["3371"]=9
assert(G.bind(DB,true)==2)
send(fields({[5]="checkpoint-run",[22]="1"}))
assert(S.error=="" and DB.run.cursorSold and DB.run.cursorBought and DB.scanCycle.id==9)
''')

    def test_same_cycle_incomparable_cursor_or_phase_or_posts_are_atomic_rejections(self):
        self.check_lua(r'''
sameRun(); DB.run.cursorItemId=3372
assert(G.bind(DB,true)==2)
rejected({[5]="checkpoint-run"})
sameRun(); DB.run.cursorBought=false; DB.run.cursorSold=true
DB.strategyPostCycle["3371"]=9
assert(G.bind(DB,true)==2)
rejected({[5]="checkpoint-run"})
sameRun(); DB.run.cursorBought=true; DB.strategyPostCycle["3371"]=9; DB.strategyPostCycle["3372"]=6
assert(G.bind(DB,true)==2)
rejected({[5]="checkpoint-run",[23]="3371,10,4,4,8;3372,6,2,1,7"})
sameRun(); DB.run.cursorBought=true; DB.strategyPostCycle["3371"]=9; DB.scanCycle.nextDue=1201
assert(G.bind(DB,true)==2)
rejected({[5]="checkpoint-run"})
''')

    def test_same_run_original_baselines_and_start_request_must_match(self):
        for field, value in (("spentBase", "26"), ("buyCountBase", "4"), ("startRequest", '"other-start"')):
            with self.subTest(field=field):
                self.check_lua('sameRun(); DB.run.' + field + '=' + value + '; rejected({[5]="checkpoint-run"})')
        self.check_lua(r'''
sameRun(); DB.run.boughtBase["3371"]=3
rejected({[5]="checkpoint-run"})
''')

    def test_same_run_retains_baselines_for_historical_unconfigured_items(self):
        self.check_lua(r'''
sameRun(); DB.run.boughtBase["999"]=99
send(fields({[5]="checkpoint-run"}))
assert(S.error=="" and DB.run.boughtBase["999"]==99 and validRun(DB.run))
''')

    def test_inconsistent_progress_post_cycle_is_never_selected(self):
        self.check_lua(r'''
sameRun(); DB.strategyPostCycle["3371"]=10
rejected({[5]="checkpoint-run"})
sameRun(); rejected({[5]="checkpoint-run",[23]="3371,10,4,4,10;3372,6,2,1,7"})
''')

    def test_new_session_transaction_is_never_archived_or_removed(self):
        self.check_lua(r'''
DB.transaction={sourceSession=S.session,actionId="1",kind="buy",itemId=3371,qty=1,price=5,total=5,at=1000}
DB.unknown=true
rejected()
DB.transaction.sourceSession=nil; rejected()
assert(DB.transaction and DB.unknown and not DB.anomalies and trades==0)
''')

    def test_old_transaction_is_archived_as_anomaly_without_confirming_counts(self):
        self.check_lua(r'''
DB.transaction={sourceSession="old-session",actionId="1",kind="buy",itemId=3371,qty=1,price=5,total=5,at=900}
DB.unknown=true
send(fields())
assert(S.error=="" and not DB.transaction and not DB.unknown and #DB.anomalies==1)
assert(DB.anomalies[1].status=="pending" and DB.anomalies[1].sourceSession=="old-session")
assert(DB.spent==100 and DB.buyCount==10 and DB.counts["3371"].bought==10 and trades==0)
assert(not DB.receipts or #DB.receipts==0)
''')

    def test_all_validation_precedes_old_transaction_archive(self):
        self.check_lua(r'''
DB.transaction={sourceSession="old-session",actionId="1",kind="buy",itemId=3371,qty=1,price=5,total=5,at=900}
DB.unknown=true
rejected({[23]="3371,10,4,4,9"})
assert(DB.transaction and DB.unknown and not DB.anomalies)
''')

    def test_duplicate_request_is_idempotent_and_changed_wire_is_rejected(self):
        self.check_lua(r'''
local value=fields(); send(value)
assert(S.error=="")
local before=json(DB)
S.running=true; S.stopMode="pause"
send(value); assert(S.error=="" and json(DB)==before and S.running)
value[10]="101"; send(value)
assert(S.error~="" and json(DB)==before and DB.spent==100)
''')

    def test_rows_match_exact_config_set_without_order_requirement(self):
        self.check_lua(r'''
send(fields({[23]="3372,6,2,1,7;3371,10,4,4,9"}))
assert(S.error=="" and snapshot().guardian.rows[1].id==3371)
''')

    def test_missing_duplicate_foreign_or_malformed_rows_are_rejected(self):
        for rows in ("", "3371,10,4,4,9", "3371,10,4,4,9;3371,6,2,1,7",
                     "3371,10,4,4,9;999,6,2,1,7", "3371,10,4,4,9,0;3372,6,2,1,7",
                     "3371,10,4,11,9;3372,6,2,1,7", "3371,10,4,4,9;;3372,6,2,1,7"):
            with self.subTest(rows=rows):
                self.check_lua('rejected({[23]="' + rows + '"})')

    def test_numeric_limits_bases_cursor_and_cycle_are_enforced(self):
        for index, value in ((10, "1000000000000001"), (11, "-1"), (12, "101"), (13, "11"),
                             (14, "999"), (15, "2"), (16, "true"), (17, "0"), (18, "86401"),
                             (19, "0"), (20, "2"), (21, "9007199254740992"), (22, "0"), (22, "9007199254740992")):
            with self.subTest(field=index):
                self.check_lua(f'rejected({{[{index}]="{value}"}})')
        self.check_lua(r'''
rejected({[23]="3371,1000000000000000,4,1000000000001,9;3372,6,2,1,7"})
''')

    def test_zero_cursor_and_completed_cycle_keep_exact_checkpoint(self):
        self.check_lua(r'''
send(fields({[14]="0",[15]="0",[16]="0",[20]="1"}))
assert(S.error=="" and DB.run.cursorItemId==nil and not DB.run.cursorBought and not DB.run.cursorSold)
assert(DB.scanCycle.completed and snapshot().guardian.cursorItemId==0 and snapshot().guardian.cycleComplete)
''')

    def test_old_unknown_is_archived_without_fabricating_success(self):
        self.check_lua(r'''
DB.unknown=true
send(fields())
assert(S.error=="" and not DB.unknown and #DB.failureArchive==1)
assert(DB.failureArchive[1].status=="unconfirmed" and not S.running and trades==0)
''')

    def test_count_and_base_maxima_remain_compatible_with_valid_run(self):
        self.check_lua(r'''
send(fields({[10]="1000000000000000",[11]="1000000000000000",
    [12]="1000000000000000",[13]="1000000000000000",
    [23]="3371,1000000000000000,1000000000000000,1000000000000,9;3372,6,2,1,7"}))
assert(S.error=="" and validRun(DB.run) and snapshot().guardian.rows[1].boughtBase==1000000000000)
assert(DB.spent==1000000000000000 and DB.counts["3371"].bought==1000000000000000)
''')

    def test_invalid_existing_counters_or_post_cycle_are_preserved_and_refused(self):
        self.check_lua(r'''
DB.counts["3371"].bought=false; rejected()
DB.counts["3371"].bought=8; DB.strategyPostCycle["3371"]=false; rejected()
assert(G.snapshot(DB,arr,true)==nil)
DB.strategyPostCycle["3371"]=4
issecretvalue=function(value) return value==8 end
send(fields()); assert(not G.receipt())
''')

    def test_more_than_thirty_rules_export_and_incomplete_restore_is_rejected(self):
        self.check_lua(r'''
for index=3,31 do DB.config.rules[index]=rule({itemId=4000+index}) end
assert(#G.snapshot(DB,arr,true).rows==31)
rejected()
''')

    def test_restore_does_not_bypass_normal_explicit_resume(self):
        self.check_lua(r'''
local starts=0; startScan=function() starts=starts+1 end
send(fields()); assert(starts==0 and not S.running)
command("WAA1|resume-restored|RESUME|checkpoint-run",true,true)
assert(S.running and starts==1 and DB.run.id=="checkpoint-run" and DB.runNumber==3)
assert(DB.run.spentBase==25 and DB.run.boughtBase["3371"]==4 and trades==0)
''')
