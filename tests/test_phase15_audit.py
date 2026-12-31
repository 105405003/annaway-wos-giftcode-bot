"""Phase 15 real SQLite + Discord doubles: scoped, transactional roster history."""
import importlib.util
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from test_phase2_members import Fixture, fake_discord, load_hub, interaction
from test_phase14_player_portal import PortalFixture
from utils.member_management_v2 import RosterError

ROOT=Path(__file__).resolve().parents[1]

class AuditTests(Fixture,unittest.TestCase):
    def setUp(self):
        self.setup_roster();self.store.ensure_audit()
    def tearDown(self):self.cleanup_roster()
    def history(self,guild=101,aid=1,**kw):
        return self.store.audit_history(guild,aid,**kw)[1]
    def test_add_edit_remove_preserves_claims(self):
        self.store.ensure_audit()
        self.assertEqual(self.history()["total"],0)
        self.store.add(101,1,555,"New",4534,actor=8)
        self.store.edit(101,1,100,"Renamed",4531,actor=8)
        self.store.edit(101,1,100,"Renamed",4531,actor=8)
        self.store.remove(101,1,100,"100",actor=8)
        rows=self.history()["rows"]
        self.assertEqual([r["kind"] for r in rows],["removed","edited","added"])
        self.assertTrue(all(r["actor"]==8 for r in rows))
        self.assertEqual((rows[1]["before_name"],rows[1]["after_name"]),("Anna","Renamed"))
        self.assertEqual((rows[1]["before_state"],rows[1]["after_state"]),("4534","4531"))
        with sqlite3.connect("db/giftcode.sqlite") as c:
            self.assertEqual(c.execute("SELECT status FROM user_giftcodes WHERE fid=100").fetchone()[0],"SUCCESS")
    def test_transfer_scoped_records(self):
        self.store.transfer(101,1,2,100,actor=8)
        old=self.history()["rows"][0];new=self.history(aid=2)["rows"][0]
        self.assertEqual((old["kind"],new["kind"]),("departed","arrived"))
        self.assertIsNone(old["after_name"]);self.assertIsNone(new["before_name"])
        with self.assertRaises(RosterError):self.store.audit_history(101,2,{1})
        with self.assertRaises(RosterError):self.history(202,1)
    def test_cross_guild_review_only_records_local_side(self):
        self.assertEqual(self.store.register(202,3,100,"NewNick",5001,actor=12),"pending")
        rid=self.store.pending_requests(101)[0]["id"]
        self.assertEqual(self.store.review_request(101,rid,actor=8),"waiting")
        self.assertEqual(self.history()["total"],0)
        self.assertEqual(self.history(202,3)["total"],0)
        self.assertEqual(self.store.review_request(202,rid,actor=9),"approved")
        old=self.history()["rows"][0];new=self.history(202,3)["rows"][0]
        self.assertEqual((old["kind"],old["actor"],old["before_name"]),("departed",8,"Anna"))
        self.assertEqual((new["kind"],new["actor"],new["after_name"]),("arrived",9,"NewNick"))
        self.assertNotIn("NewNick",str(old));self.assertNotIn("Anna",str(new))
        self.assertIsNone(old["after_state"]);self.assertIsNone(new["before_state"])
    def test_rejected_no_event(self):
        self.store.register(202,3,100,"New",5001,actor=12)
        rid=self.store.pending_requests(101)[0]["id"]
        self.store.review_request(101,rid,actor=8,approve=False)
        self.assertEqual(self.history()["total"],0)
    def test_audit_rollback_and_move_atomic(self):
        with patch("utils.roster_audit.record",side_effect=sqlite3.OperationalError("test failure")):
            with self.assertRaises(sqlite3.Error):self.store.edit(101,1,100,"No",4534,actor=8)
        self.assertEqual(self.store.members(101,1)[1][0]["nickname"],"Anna")
        from utils import roster_audit
        original=roster_audit._event
        def event(c,created,scope,kind,*args):
            if kind=="arrived":raise sqlite3.OperationalError("test failure")
            return original(c,created,scope,kind,*args)
        with patch("utils.roster_audit._event",side_effect=event):
            with self.assertRaises(sqlite3.Error):self.store.transfer(101,1,2,100,actor=8)
        self.assertEqual(self.history()["total"],0)
        self.assertEqual(self.store.members(101,2)[1],[])
    def test_state_fill_only_unknown(self):
        self.assertEqual(self.store.fill_missing_states(101,1,4534,actor=8),1)
        self.assertEqual(self.store.fill_missing_states(101,1,4534,actor=8),0)
        row=self.history()["rows"][0]
        self.assertEqual((row["fid"],row["kind"],row["source"],row["after_state"]),(101,"edited","state_fill","4534"))
        self.assertIsNone(row["before_state"])
    def test_stale_transfer_remove_protects_new_data(self):
        old=self.store.members(101,1)[1][0]
        self.store.edit(101,1,100,"Changed",4534,actor=8)
        for action in (lambda:self.store.transfer(101,1,2,100,actor=8,expected=old),
                       lambda:self.store.remove(101,1,100,"100",actor=8,expected=old)):
            with self.assertRaises(RosterError):action()
        self.assertEqual(self.history()["total"],1)
    def test_filters_paginate_literal_and_readonly(self):
        for fid in range(600,607):
            self.store.add(101,1,fid,"Test%" if fid==600 else "New",4534,actor=8)
        with sqlite3.connect("db/users.sqlite") as c:
            c.execute("UPDATE annaway_roster_audit SET created=100 WHERE fid=600")
        before={p.name:p.read_bytes() for p in Path("db").glob("*.sqlite")}
        self.assertEqual(self.history(days=None,query="%")["total"],1)
        self.assertEqual(self.history(query="%")["total"],0)
        self.assertEqual(self.history(query="000601")["total"],1)
        self.assertEqual(self.history(query="060")["total"],0)
        self.assertEqual(self.history(days=None,index=99)["page"],1)
        self.assertEqual(self.history(days=None,category="move")["total"],0)
        self.assertEqual(self.history(days=None,category="add")["counts"]["added"],7)
        self.assertEqual(before,{p.name:p.read_bytes() for p in Path("db").glob("*.sqlite")})
    def test_reassigned_alliance_does_not_show_other_guild_history(self):
        self.store.edit(101,1,100,"Changed",4534,actor=8)
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.execute("UPDATE alliance_list SET discord_server_id=202 WHERE alliance_id=1")
        with self.assertRaises(RosterError):self.history()
        self.assertEqual(self.history(202,1)["total"],0)
    def test_legacy_registration_and_public_creation(self):
        self.store.register_legacy(101,1,301,4534,actor=10)
        self.store.register(101,1,302,"Public",4534,actor=11)
        self.assertEqual([r["actor"] for r in self.history()["rows"]],[11,10])

class PlayerAudit(PortalFixture,unittest.TestCase):
    def setUp(self):self.setup_portal();self.store.ensure_audit()
    def tearDown(self):self.cleanup_roster()
    def test_only_actual_creation_from_player_approval(self):
        self.approve(self.apply())
        self.assertEqual(self.store.audit_history(101,1)[1]["total"],0)
        self.approve(self.apply(actor=12,fid=999,name="New"))
        row=self.store.audit_history(101,1)[1]["rows"][0]
        self.assertEqual((row["fid"],row["kind"],row["source"],row["actor"]),(999,"added","player_review",8))

class AuditUI(Fixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_roster();self.store.ensure_audit()
        self.hub=load_hub()
        spec=importlib.util.spec_from_file_location("cogs.member_history_hub",ROOT/"cogs/member_history_hub.py")
        self.ui=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{"discord":fake_discord(),"cogs.member_hub":self.hub}):spec.loader.exec_module(self.ui)
        self.ui.STORE=self.store
        self.store.edit(101,1,100,"NewName",4531,actor=8)
    async def asyncTearDown(self):self.cleanup_roster()
    def i(self,uid=8,role="admin",guild=101):return interaction(uid=uid,role=role,guild=guild,is_component=False)
    async def test_private_scope_filter_stale_modal_and_revocation(self):
        i=self.i();s=self.ui.AuditSession(i,1);await s.show(i)
        self.assertTrue(i.last["ephemeral"])
        self.assertIn("Anna",str(i.last["embed"].fields));self.assertIn("NewName",str(i.last["embed"].fields))
        self.assertIn("4531",str(i.last["embed"].fields))
        v=i.last["view"]
        self.assertFalse(await v.interaction_check(self.i(uid=9)))
        self.assertFalse(await v.interaction_check(self.i(guild=202)))
        j=self.i();await v.action(j,"category","move")
        self.assertIn("尚無符合紀錄",str(j.last["embed"].fields))
        self.assertFalse(await v.interaction_check(self.i()))
        k=self.i();await j.last["view"].action(k,"search")
        self.assertIsNotNone(k.modal)
        r=self.i();await j.last["view"].action(r,"clear")
        stale=self.i();k.modal.query.value="100";await k.modal.on_submit(stale)
        self.assertIn("畫面已更新",stale.last["content"])
        with sqlite3.connect("db/settings.sqlite") as c:c.execute("DELETE FROM admin WHERE id=8")
        self.assertFalse(await r.last["view"].interaction_check(self.i(role="player")))
    async def test_restricted_alliance_no_leak(self):
        with sqlite3.connect("db/settings.sqlite") as c:c.execute("INSERT INTO adminserver VALUES(7,2)")
        i=self.i(uid=7,role="manager");s=self.ui.AuditSession(i,1);await s.show(i)
        self.assertIsNone(s.aid);self.assertNotIn("Anna",str(i.last["embed"].fields))
        select=i.last["view"].children[0]
        self.assertEqual([o.value for o in select.options],["2"])

    async def test_mobile_cards_name_first_and_exact_fid_for_duplicate_names(self):
        self.store.add(101,1,9223372036854775807,"NewName",4534,actor=8)
        self.store.add(101,1,556,"NewName",4531,actor=8)
        i=self.i();await self.ui.AuditSession(i,1).show(i)
        cards=i.last["embed"].fields[1:]
        self.assertEqual([c["name"] for c in cards],
                         ["NewName｜新增","NewName｜新增","NewName｜資料修改"])
        self.assertEqual([c["value"].splitlines()[0] for c in cards],
                         ["FID 556","FID 9223372036854775807","FID 100"])
        self.assertTrue(cards[-1]["value"].startswith("FID 100\n暱稱：Anna → NewName\n州別：#4534 → #4531"))
        self.assertIn("操作者 `8`",cards[-1]["value"])
        self.assertIn("熔爐 未知",cards[0]["value"])
        self.assertTrue(i.last["ephemeral"])

    async def test_mobile_cards_long_and_blank_legacy_names_remain_readable(self):
        names=["🧊"*65+"-END", " "*8, "old\nlegacy"]
        with sqlite3.connect("db/users.sqlite") as c:
            c.executemany("""INSERT INTO annaway_roster_audit
                (created,guild_id,alliance_id,fid,kind,source,before_name,before_state)
                VALUES(strftime('%s','now'),101,1,?,'removed','member_remove',?,'4534')""",
                [(700+j,n) for j,n in enumerate(names)])
        i=self.i();await self.ui.AuditSession(i,1).show(i)
        cards={c["value"].splitlines()[0]:c for c in i.last["embed"].fields[1:]}
        long=cards["FID 700"]
        self.assertIn("…",long["name"])
        self.assertTrue(long["name"].endswith("-END｜移除"))
        self.assertIn(names[0],long["value"])
        self.assertEqual(cards["FID 701"]["name"],"未填暱稱｜移除")
        self.assertEqual(cards["FID 702"]["name"],"old legacy｜移除")
        for c in cards.values():
            for key,limit in (("name",256),("value",1024)):
                self.assertLessEqual(len(c[key].encode("utf-16-le"))//2,limit)

    async def test_mobile_transfer_historical_names_stay_on_local_side(self):
        self.store.register(202,3,100,"Destination only",5001,actor=12)
        rid=self.store.pending_requests(101)[0]["id"]
        self.store.review_request(101,rid,actor=8)
        self.store.review_request(202,rid,actor=9)
        views=[]
        for guild,aid,title,local,foreign in (
                (101,1,"NewName｜轉出","審核者 `8`","Destination only"),
                (202,3,"Destination only｜轉入","審核者 `9`","NewName")):
            i=self.i(guild=guild)
            await self.ui.AuditSession(i,aid).show(i)
            views.append(i.last)
            card=i.last["embed"].fields[1]
            self.assertEqual(card["name"],title)
            self.assertEqual(card["value"].splitlines()[0],"FID 100")
            self.assertIn(local,card["value"])
            self.assertNotIn(foreign,str(card))
            self.assertTrue(i.last["ephemeral"])
        before={p.name:p.read_bytes() for p in Path("db").glob("*.sqlite")}
        for last,guild in zip(views,(101,202)):
            await last["view"].action(self.i(guild=guild),"refresh")
        self.assertEqual(before,{p.name:p.read_bytes() for p in Path("db").glob("*.sqlite")})

if __name__=="__main__":unittest.main()
