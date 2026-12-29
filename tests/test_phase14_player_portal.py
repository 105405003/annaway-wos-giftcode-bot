"""Real SQLite, fake Discord: identity review, privacy, durable revocation."""
import importlib.util
import sqlite3
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from test_phase2_members import Fixture, fake_discord, load_hub, interaction
from utils.player_portal import PlayerStore, REQUEST_TTL, MAX_PENDING
from utils.member_management_v2 import RosterError

ROOT=Path(__file__).resolve().parents[1]

class PortalFixture(Fixture):
    def setup_portal(self):
        self.setup_roster()
        self.players=PlayerStore(self.store)
        self.players.ensure()
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.executescript("""CREATE TABLE gift_codes(giftcode TEXT PRIMARY KEY,date TEXT,validation_status TEXT);
              INSERT INTO gift_codes VALUES('TEST','2026-12-29','validated'),('UNKNOWN','2026-12-29','validated'),('OLD','2026-12-29','invalid'),('OTHER','2026-12-29','validated');
              CREATE TABLE gift_redemption_attempts(fid INTEGER,giftcode TEXT,alliance_id INTEGER,kid INTEGER,status TEXT);
              CREATE TABLE annaway_claims(fid INTEGER,giftcode TEXT,status TEXT);
              INSERT INTO annaway_claims VALUES(100,'UNKNOWN','SENDING'),(200,'OTHER','SUCCESS');
              INSERT INTO gift_redemption_attempts VALUES(100,'OLD',2,4531,'SUCCESS');
              INSERT INTO user_giftcodes VALUES(200,'OTHER','SUCCESS');""")
    def apply(self,guild=101,aid=1,actor=11,fid=100,name="Anna",state=4534,now=None):
        self.players.submit(guild,aid,actor,fid,name,state,now)
        return self.players.requests(guild,actor,now)[0]["id"]
    def approve(self,rid,admin=8,guild=101,allowed=None,now=None):
        return self.players.review(guild,rid,admin,allowed,approve=True,verified=True,now=now)
    def bind(self):
        self.approve(self.apply())

class StoreTests(PortalFixture,unittest.TestCase):
    def setUp(self):self.setup_portal()
    def tearDown(self):self.cleanup_roster()
    def test_schema_idempotent(self):
        self.players.ensure()
        with sqlite3.connect("db/users.sqlite") as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'annaway_player_roster_%' AND type='trigger'").fetchone()[0],3)
    def test_unapproved_fid_cannot_read(self):
        self.apply()
        self.assertEqual(self.players.links(101,11),[])
        with self.assertRaises(RosterError):self.players.history(101,11,100)
    def test_approve_and_private_reads(self):
        self.bind()
        mine,rows=self.players.history(101,11,100)
        self.assertEqual(mine["nickname"],"Anna")
        self.assertEqual({r["code"]:r["status"] for r in rows},{"TEST":"SUCCESS","UNKNOWN":"OUTCOME_UNKNOWN","OLD":"SUCCESS","OTHER":"NO_RECORD"})
        for guild,actor,fid in ((101,12,100),(202,11,100),(101,11,200)):
            with self.assertRaises(RosterError):self.players.history(guild,actor,fid)
        self.assertEqual(PlayerStore(self.store).links(101,11)[0]["fid"],100)
    def test_duplicate_request_and_race_preserve_owner(self):
        rid=self.apply()
        self.assertEqual(self.players.submit(101,1,11,100,"Anna",4534),"pending")
        self.assertEqual(len(self.players.requests(101,11)),1)
        other=self.apply(actor=12)
        self.approve(rid)
        with self.assertRaises(RosterError):self.approve(other)
        self.assertEqual(self.players.links(101,12),[])
        self.assertEqual(self.players.links(101,11)[0]["fid"],100)
    def test_target_and_scope_and_self_approval(self):
        rid=self.apply()
        for guild,actor,allowed,verified in ((202,8,None,True),(101,8,{2},True),(101,11,None,True),(101,8,None,False)):
            with self.assertRaises(RosterError):self.players.review(guild,rid,actor,allowed,approve=True,verified=verified)
        self.assertEqual(self.players.review_rows(202),[])
        self.assertEqual(self.players.review_rows(101,{2}),[])
        self.assertEqual(len(self.players.review_rows(101,{1})),1)
    def test_foreign_fid_requests_no_public_discovery_no_move(self):
        rid=self.apply(fid=200,name="Fake")
        self.assertEqual(self.players.requests(101,11)[0]["status"],"pending")
        self.assertNotIn("Other",str(self.players.review_rows(101)))
        with self.assertRaises(RosterError):self.approve(rid)
        self.assertEqual(self.store.members(202,3)[1][0]["nickname"],"Other")
    def test_create_only_on_approval(self):
        rid=self.apply(fid=999,name="New")
        self.assertNotIn(999,[r["fid"] for r in self.store.members(101,1)[1]])
        self.approve(rid)
        self.assertIn(999,[r["fid"] for r in self.store.members(101,1)[1]])
        self.assertEqual(self.players.links(101,11)[0]["fid"],999)
    def test_never_overwrite_existing_nickname_or_state(self):
        self.approve(self.apply(name="Different"))
        self.assertEqual(self.store.members(101,1)[1][0]["nickname"],"Anna")
        self.players.unlink(101,11,100)
        rid=self.apply(state=4531)
        with self.assertRaises(RosterError):self.approve(rid)
        self.assertEqual(self.store.members(101,1)[1][0]["kid"],4534)
    def test_remove_readd_and_move_back_do_not_resurrect(self):
        self.bind()
        self.store.transfer(101,1,2,100)
        self.store.transfer(101,2,1,100)
        self.assertEqual(self.players.links(101,11),[])
        self.approve(self.apply())
        self.store.remove(101,1,100,"100")
        self.store.add(101,1,100,"Anna",4534)
        self.assertEqual(self.players.links(101,11),[])
        with sqlite3.connect("db/giftcode.sqlite") as c:
            self.assertEqual(c.execute("SELECT status FROM user_giftcodes WHERE fid=100 AND giftcode='TEST'").fetchone()[0],"SUCCESS")
    def test_state_change_revokes_and_nickname_does_not(self):
        self.bind()
        self.store.edit(101,1,100,"New",4534)
        self.assertEqual(self.players.links(101,11)[0]["nickname"],"New")
        self.store.edit(101,1,100,"New",4531)
        self.assertEqual(self.players.links(101,11),[])
    def test_legacy_replace_revokes(self):
        self.bind()
        with sqlite3.connect("db/users.sqlite") as c:
            c.execute("INSERT OR REPLACE INTO users(fid,nickname,kid,alliance) VALUES(100,'Anna',4534,'1')")
        self.assertEqual(self.players.links(101,11),[])
    def test_owner_and_admin_unlink_scoped(self):
        self.bind()
        for actor,admin,allowed in ((12,False,None),(8,True,{2})):
            with self.assertRaises(RosterError):self.players.unlink(101,actor,100,admin=admin,allowed=allowed)
        self.assertEqual(self.players.admin_links(101,{2}),[])
        self.assertEqual(self.players.admin_links(202),[])
        self.players.unlink(101,8,100,admin=True,allowed={1})
        self.assertEqual(self.players.links(101,11),[])
        self.assertEqual(len(self.store.members(101,1)[1]),2)
    def test_cancel_and_expiry(self):
        rid=self.apply(now=1000)
        with self.assertRaises(RosterError):self.players.cancel(101,12,rid,1001)
        self.players.cancel(101,11,rid,1002)
        self.assertEqual(self.players.requests(101,11,1003)[0]["status"],"cancelled")
        rid=self.apply(now=1004)
        self.assertEqual(self.players.requests(101,11,1004+REQUEST_TTL)[0]["status"],"expired")
        self.assertEqual(self.players.review_rows(101,now=1004+REQUEST_TTL),[])
        with self.assertRaises(RosterError):self.approve(rid,now=1004+REQUEST_TTL)
        self.apply(now=1005+REQUEST_TTL)
    def test_request_rate_limit(self):
        for n in range(MAX_PENDING):self.apply(fid=400+n,now=1000+n)
        with self.assertRaisesRegex(RosterError,"上限"):self.apply(fid=999,now=1010)
    def test_whole_alliance_guild_reassignment_reapproval(self):
        self.bind()
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.execute("UPDATE alliance_list SET discord_server_id=202 WHERE alliance_id=1")
        self.assertEqual(self.players.links(101,11),[])
        self.assertEqual(self.players.links(202,11),[])
        rid=self.apply(guild=202,aid=1,actor=11)
        self.approve(rid,guild=202)
        self.assertEqual(self.players.links(202,11)[0]["fid"],100)
        self.assertEqual(self.players.links(101,11),[])
    def test_audit_only_current_scope(self):
        rid=self.apply();self.approve(rid)
        foreign=self.apply(guild=202,aid=3,actor=12,fid=200,name="Other",state=5001)
        self.approve(foreign,guild=202)
        rows=self.players.review_history(101,{1})
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["reviewer"],8)
        self.assertEqual(rows[0]["status"],"approved")
        self.assertEqual(self.players.review_history(101,{2}),[])
        self.assertEqual(self.players.review_history(202)[0]["fid"],200)
    def test_history_readonly(self):
        self.bind()
        before={p.name:p.read_bytes() for p in Path("db").glob("*.sqlite")}
        self.players.history(101,11,100);self.players.links(101,11);self.players.review_rows(101)
        self.assertEqual(before,{p.name:p.read_bytes() for p in Path("db").glob("*.sqlite")})

class UITests(PortalFixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_portal()
        self.hub=load_hub()
        spec=importlib.util.spec_from_file_location("cogs.player_hub",ROOT/"cogs/player_hub.py")
        self.ui=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{"discord":fake_discord(),"cogs.member_hub":self.hub}):spec.loader.exec_module(self.ui)
        self.ui.STORE=self.players
    async def asyncTearDown(self):self.cleanup_roster()
    def i(self,uid=11,role="player",guild=101):
        return interaction(uid=uid,role=role,guild=guild,is_component=False)
    async def test_mobile_player_flow_and_private(self):
        i=self.i();s=self.ui.Session(i)
        await s.show(i)
        self.assertTrue(i.last["ephemeral"])
        self.assertIn("尚未綁定",str(i.last["embed"].fields))
        v=i.last["view"];j=self.i();await v.action(j,"tab_join")
        self.assertTrue(j.last["ephemeral"])
        j2=self.i();await j.last["view"].action(j2,"select","1")
        j3=self.i();await j2.last["view"].action(j3,"register")
        modal=j3.modal;modal.fid.value="100";modal.name.value="Anna";modal.state.value="4534"
        j4=self.i();await modal.on_submit(j4)
        self.assertIn("待審核",str(j4.last["embed"].fields))
        self.approve(self.players.requests(101,11)[0]["id"])
        j5=self.i();await j4.last["view"].action(j5,"tab_home")
        j6=self.i();await j5.last["view"].action(j6,"history")
        self.assertTrue(j6.last["ephemeral"])
        self.assertIn("送出結果待確認",str(j6.last["embed"].fields))
        self.assertNotIn("其他玩家",str(j6.last["embed"].fields))
        self.assertIn("曾驗證有效碼已領 1/3",j6.last["embed"].description)
        j7=self.i();await j6.last["view"].action(j7,"hist_open")
        self.assertIn("UNKNOWN",str(j7.last["embed"].fields))
        self.assertNotIn("OLD",str(j7.last["embed"].fields))
        self.assertNotIn("TEST",str(j7.last["embed"].fields))
    async def test_manager_review_and_confirm_modal(self):
        self.apply()
        i=self.i(uid=8,role="admin");s=self.ui.Session(i,admin=True)
        await s.show(i);v=i.last["view"]
        rid=self.players.requests(101,11)[0]["id"]
        j=self.i(uid=8,role="admin");await v.action(j,"select",str(rid))
        self.assertIn("Discord 帳號 ID",str(j.last["embed"].fields))
        m=self.i(uid=8,role="admin");await j.last["view"].action(m,"approve")
        m.modal.confirm.value="100"
        k=self.i(uid=8,role="admin");await m.modal.on_submit(k)
        self.assertEqual(self.players.links(101,11)[0]["fid"],100)
        audit=self.i(uid=8,role="admin");await k.last["view"].action(audit,"tab_audit")
        self.assertIn("已核准",str(audit.last["embed"].fields))
    async def test_foreign_interaction_stale_and_admin_denied(self):
        i=self.i();s=self.ui.Session(i);await s.show(i);v=i.last["view"]
        for j in (self.i(uid=12),self.i(guild=202)):
            self.assertFalse(await v.interaction_check(j))
        await v.action(self.i(),"tab_join")
        self.assertFalse(await v.interaction_check(self.i()))
        with self.assertRaises(RosterError):await self.ui.Session(self.i(),admin=True).show(self.i())
    async def test_admin_right_lost_between_selection_and_submit(self):
        self.apply()
        i=self.i(uid=8,role="admin");s=self.ui.Session(i,admin=True);await s.show(i)
        rid=self.players.requests(101,11)[0]["id"]
        j=self.i(uid=8,role="admin");await i.last["view"].action(j,"select",str(rid))
        m=self.i(uid=8,role="admin");await j.last["view"].action(m,"approve")
        m.modal.confirm.value="100"
        # User 8 is an initial global admin in fixture; revoke membership in DB.
        with sqlite3.connect("db/settings.sqlite") as c:c.execute("DELETE FROM admin WHERE id=8")
        await m.modal.on_submit(self.i(uid=8,role="player"))
        self.assertEqual(self.players.links(101,11),[])

if __name__=="__main__":unittest.main()
