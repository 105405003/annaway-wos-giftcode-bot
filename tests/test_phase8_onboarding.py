"""Offline onboarding and scoped in-place settings tests (no Discord/game requests)."""
import importlib.util
import sqlite3
import sys
import types
import unittest
from unittest.mock import patch

from test_phase2_members import fake_discord, interaction, Item, load_hub
from test_phase4_health import HealthFixture, FakeTextChannel
from utils.alliance_setup import AllianceSetupStore
from utils.member_management_v2 import RosterError
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]


class SetupFixture(HealthFixture):
    def setup_alliances(self):
        self.setup_health()
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.execute("ALTER TABLE alliance_list ADD COLUMN kid INTEGER")
        self.setup=AllianceSetupStore()

    def query(self,path,sql,args=()):
        with sqlite3.connect("db/"+path+".sqlite") as c:
            return c.execute(sql,args).fetchall()


class SetupStoreTests(SetupFixture,unittest.TestCase):
    def setUp(self): self.setup_alliances()
    def tearDown(self): self.cleanup_roster()

    def test_create_explicit_disabled_no_global_inheritance(self):
        aid=self.setup.create(101,"ARC",4534,None,None,False)
        self.assertEqual(self.setup.load(101,aid),("ARC",None,None,False))
        self.assertEqual(self.query("alliance","SELECT kid FROM alliance_list WHERE alliance_id=?",(aid,)),[(4534,)])
        self.assertEqual(self.query("alliance","SELECT interval FROM alliancesettings WHERE alliance_id=?",(aid,)),[(0,)])

    def test_create_same_channel_enabled(self):
        aid=self.setup.create(101,"ARC",4534,11,11,True)
        self.assertEqual(self.setup.load(101,aid),("ARC",11,11,True))
        self.assertEqual(self.setup.load(101,1),("KOR",10,11,True))

    def test_enable_requires_both(self):
        for a,b in ((None,11),(11,None),(None,None)):
            with self.assertRaises(RosterError):
                self.setup.create(101,"ARC",4534,a,b,True)
        self.assertEqual(self.query("alliance","SELECT name FROM alliance_list WHERE name='ARC'"),[])

    def test_explicit_shared_library_only_requires_progress(self):
        aid=self.setup.create(101,"ARC",4534,None,11,True,shared_only=True)
        self.assertEqual(self.setup.load(101,aid),("ARC",None,11,True))
        self.assertEqual(self.setup.load(101,1),("KOR",10,11,True))
        for intake,progress in ((10,11),(None,None)):
            with self.assertRaises(RosterError):
                self.setup.create(101,"ERR",4534,intake,progress,True,shared_only=True)

    def test_shared_intake_preserves_existing_bindings(self):
        aid=self.setup.create(101,"ARC",4534,10,11,True)
        self.assertEqual(self.setup.load(101,aid),("ARC",10,11,True))
        before=self.setup.load(101,2)
        self.setup.save(101,2,before,10,11,True)
        self.assertEqual(self.setup.load(101,2),("ICE",10,11,True))
        self.assertEqual(self.setup.load(101,1),("KOR",10,11,True))

    def test_sql_error_rolls_back_creation(self):
        with sqlite3.connect("db/giftcode.sqlite") as conn:
            conn.execute("CREATE TRIGGER fail_setup BEFORE INSERT ON giftcode_channel BEGIN SELECT RAISE(ABORT,'injected failure'); END")
        with self.assertRaises(sqlite3.Error):
            self.setup.create(101,"ARC",4534,10,11,True)
        self.assertEqual(self.query("alliance","SELECT name FROM alliance_list WHERE name='ARC'"),[])

    def test_existing_no_member_or_redemption_mutations(self):
        before=self.query("users","SELECT * FROM users")
        cache=self.query("giftcode","SELECT * FROM user_giftcodes")
        old=self.setup.load(101,1)
        self.setup.save(101,1,old,10,12,False)
        self.assertEqual(self.setup.load(101,1),("KOR",10,12,False))
        self.assertEqual(self.query("giftcode","SELECT scan_history FROM giftcode_channel WHERE alliance_id=1"),[(1,)])
        self.assertEqual(self.query("alliance","SELECT interval FROM alliancesettings WHERE alliance_id=1"),[(30,)])
        self.assertEqual(self.query("settings","SELECT global_gift_code_channel FROM botsettings"),[(12,)])
        self.assertEqual(self.query("users","SELECT * FROM users"),before)
        self.assertEqual(self.query("giftcode","SELECT * FROM user_giftcodes"),cache)

    def test_scope_stale_duplicate_and_clear(self):
        before=self.setup.load(101,1)
        for guild,allowed in ((202,None),(101,{2})):
            with self.assertRaises(RosterError):
                self.setup.save(guild,1,before,None,None,False,allowed)
        with self.assertRaises(RosterError):
            self.setup.create(101,"  kor ",None,None,None,False)
        with self.assertRaises(RosterError):
            self.setup.create(101,"ARC",None,None,None,False,{1})
        self.setup.save(101,1,before,None,None,False)
        self.assertEqual(self.setup.load(101,1),("KOR",None,None,False))
        with self.assertRaises(RosterError):
            self.setup.save(101,1,before,10,11,True)


class SetupUITests(SetupFixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_alliances()
        self.hub=load_hub()
        d=fake_discord()
        d.TextChannel=FakeTextChannel
        d.ChannelType=types.SimpleNamespace(text=0)
        d.Color=types.SimpleNamespace(green=lambda:1)
        d.ui.ChannelSelect=Item
        d.ui.View.stop=lambda self:None
        permissions=types.SimpleNamespace(has_admin_role=lambda u:u.role=="admin")
        gs=importlib.util.spec_from_file_location("cogs.gift_hub",ROOT/"cogs/gift_hub.py")
        self.gift=importlib.util.module_from_spec(gs)
        with patch.dict(sys.modules,{"discord":d,"utils.permissions":permissions,"cogs.member_hub":self.hub}):
            gs.loader.exec_module(self.gift)
        spec=importlib.util.spec_from_file_location("cogs.alliance_onboarding",ROOT/"cogs/alliance_onboarding.py")
        self.ui=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{"discord":d,"cogs.gift_hub":self.gift,"cogs.member_hub":self.hub}):
            spec.loader.exec_module(self.ui)
        self.ui.STORE=self.setup

    async def asyncTearDown(self): self.cleanup_roster()

    def inter(self,uid=7,guild=101,role="admin",cid=11):
        i=interaction(uid=uid,guild=guild,role=role)
        i.client=self.bot
        i.channel=self.bot.get_channel(cid)
        return i

    async def test_new_setup_staged_and_saved(self):
        i=self.inter()
        await self.ui.open_alliance_setup(i,name="ARC",kid=4534)
        v=i.last["view"]
        self.assertTrue(i.last["ephemeral"])
        self.assertEqual(self.query("alliance","SELECT name FROM alliance_list WHERE name='ARC'"),[])
        self.assertTrue(next(x for x in v.children if getattr(x,"label",None)=="儲存並啟用").disabled)
        await v.action(self.inter(),"current")
        self.assertEqual((v.intake,v.progress),(11,11))
        self.assertFalse(next(x for x in v.children if getattr(x,"label",None)=="儲存並啟用").disabled)
        await v.action(self.inter(),"enable")
        self.assertEqual(self.setup.load(101,v.aid),("ARC",11,11,True))
        await v.action(self.inter(),"enable")
        self.assertEqual(len(self.query("alliance","SELECT name FROM alliance_list WHERE name='ARC'")),1)

    async def test_shared_library_choice_is_explicit(self):
        i=self.inter()
        await self.ui.open_alliance_setup(i,name="ARC",kid=4534)
        v=i.last["view"]
        await v.action(self.inter(),"progress",11)
        self.assertTrue(next(x for x in v.children if getattr(x,"label",None)=="儲存並啟用").disabled)
        await v.action(self.inter(),"shared")
        self.assertTrue(v.shared_only)
        self.assertFalse(next(x for x in v.children if getattr(x,"label",None)=="儲存並啟用").disabled)
        await v.action(self.inter(),"enable")
        self.assertEqual(self.setup.load(101,v.aid),("ARC",None,11,True))

    async def test_existing_revalidation_and_cancel(self):
        v=self.ui.AllianceSetupView(self.inter(),aid=1)
        await v.show(self.inter(),initial=True)
        old=self.setup.load(101,1)
        for i in (self.inter(uid=9),self.inter(guild=202),self.inter(role="manager")):
            await v.action(i,"disable")
            self.assertEqual(self.setup.load(101,1),old)
        await v.action(self.inter(),"intake",99)
        self.assertEqual(v.intake,old[1])
        await v.action(self.inter(),"clear_progress")
        await v.action(self.inter(),"cancel")
        self.assertEqual(self.setup.load(101,1),old)
