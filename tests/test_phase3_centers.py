"""Real SQLite transactions, mocked Discord and queue (no live API)."""
import asyncio
import ast
import logging
import time
from datetime import datetime
import importlib.util
import sqlite3
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock

from test_phase2_members import Fixture, load_hub, fake_discord, interaction, Select
from utils.member_management_v2 import RosterError
from utils.gift_dashboard import GiftDashboardStore, record_attempt, eligible_status

ROOT=Path(__file__).resolve().parents[1]


class RegistrationTests(Fixture,unittest.TestCase):
    def setUp(self): self.setup_roster()
    def tearDown(self): self.cleanup_roster()

    def test_authorized_auto_move_only_one_fid_and_history(self):
        result=self.store.register(101,2,100,"AnnaNew",4531,actor=7,admin=True,allowed={1,2})
        self.assertEqual(result,"moved")
        self.assertEqual([m["fid"] for m in self.store.members(101,1)[1]],[101])
        self.assertEqual(self.store.members(101,2)[1][0],dict(fid=100,nickname="AnnaNew",kid=4531,furnace_lv=35))
        with sqlite3.connect("db/giftcode.sqlite") as conn:
            self.assertEqual(conn.execute("SELECT status FROM user_giftcodes WHERE fid=100").fetchone()[0],"SUCCESS")
        self.assertEqual(self.store.register(101,2,100,"Anna",4534,actor=7,admin=True),"updated")

    def test_public_existing_requires_approval_and_no_overwrite(self):
        self.assertEqual(self.store.register(101,2,100,"Applicant",4531,actor=99),"pending")
        self.assertEqual(self.store.register(101,2,100,"Other",4534,actor=98),"already_pending")
        self.assertEqual(self.store.members(101,1)[1][0]["nickname"],"Anna")
        row=self.store.pending_requests(101,{2})[0]
        self.assertNotIn("snapshot",row)
        self.assertNotIn("source_guild",row)
        self.assertEqual(row["sides"],["target"])
        self.assertEqual(self.store.review_request(101,row["id"],actor=7,allowed={1,2}),"approved")
        self.assertEqual(self.store.members(101,2)[1][0]["nickname"],"Applicant")

    def test_public_new_fid_registers_immediately(self):
        self.assertEqual(self.store.register(101,1,999,"New",4534,actor=99),"created")
        self.assertEqual(len(self.store.pending_requests(101)),0)

    def test_cross_guild_dual_approval(self):
        self.assertEqual(self.store.register(202,3,100,"AnnaMoved",5001,actor=8,admin=True),"pending")
        row=self.store.pending_requests(202)[0]
        self.assertEqual(row["sides"],["target"])
        self.assertEqual(self.store.pending_requests(303),[])
        with self.assertRaises(RosterError):
            self.store.review_request(303,row["id"],actor=8)
        self.assertEqual(self.store.review_request(202,row["id"],actor=8),"waiting")
        self.assertEqual(self.store.members(101,1)[1][0]["fid"],100)
        self.assertEqual(self.store.review_request(101,row["id"],actor=7),"approved")
        self.assertIn(100,[r["fid"] for r in self.store.members(202,3)[1]])
        self.assertEqual(self.store.pending_requests(101),[])
        self.assertEqual(self.store.pending_requests(202),[])

    def test_restricted_manager_cannot_move_uncontrolled_source(self):
        self.assertEqual(self.store.register(101,2,100,"New",4531,actor=7,admin=True,allowed={2}),"pending")
        row=self.store.pending_requests(101,{2})[0]
        self.assertEqual(self.store.review_request(101,row["id"],actor=7,allowed={2}),"waiting")
        self.assertEqual(self.store.review_request(101,row["id"],actor=8,allowed={1}),"approved")
        with self.assertRaises(RosterError):
            self.store.register(101,2,888,"No",4534,actor=7,admin=True,allowed={1})

    def test_reject_or_stale_request_preserves_roster(self):
        self.store.register(101,2,100,"x",4531,actor=99)
        row=self.store.pending_requests(101)[0]
        self.assertEqual(self.store.review_request(101,row["id"],actor=7,approve=False),"rejected")
        self.store.register(101,2,100,"y",4531,actor=99)
        row=self.store.pending_requests(101)[0]
        self.store.edit(101,1,100,"Newest",4534)
        self.assertFalse(self.store.pending_requests(101))
        with self.assertRaises(RosterError):
            self.store.review_request(101,row["id"],actor=7)
        self.assertEqual(self.store.members(101,1)[1][0]["nickname"],"Newest")


class DashboardFixture(Fixture):
    def setup_dashboard(self):
        self.setup_roster()
        with sqlite3.connect("db/giftcode.sqlite") as conn:
            conn.executescript("CREATE TABLE gift_codes(giftcode TEXT PRIMARY KEY,date TEXT,validation_status TEXT);"
                               "INSERT INTO gift_codes VALUES('TEST','2026-12-29','validated'),('OLD','2026-12-28','invalid'),('WAIT','2026-12-29','pending');")
        for fid,name,state in [(301,"Retry",4534),(302,"Wrong state",4534),(303,"New",4531),(304,"Other state",4531)]:
            self.store.add(101,1,fid,name,state)
        with sqlite3.connect("db/giftcode.sqlite") as conn:
            record_attempt(conn,301,"TEST",1,4534,"TIMEOUT_RETRY")
            record_attempt(conn,302,"TEST",1,4534,"STATE_MISMATCH")
            record_attempt(conn,304,"TEST",1,4534,"TIMEOUT_RETRY")
            record_attempt(conn,200,"TEST",3,5001,"CONNECTION_ERROR")
        self.gifts=GiftDashboardStore()


class DashboardTests(DashboardFixture,unittest.TestCase):
    def setUp(self): self.setup_dashboard()
    def tearDown(self): self.cleanup_roster()

    def test_counts_and_failure_reasons(self):
        result=self.gifts.overview(101,1,"TEST")
        self.assertEqual(result["total"],6)
        self.assertEqual(dict(result["counts"]),{"SUCCESS":1,"NO_STATE":1,"TIMEOUT_RETRY":1,"STATE_MISMATCH":1,"NO_RECORD":2})
        self.assertEqual(result["states"][4534]["SUCCESS"],1)
        self.assertNotIn(200,[r["fid"] for r in result["details"]])
        self.assertIsNotNone(result["last"])

    def test_eligible_sets_no_permanent_errors_or_missing_state(self):
        self.assertEqual(self.gifts.eligible(101,1,"TEST","retry"),[301])
        self.assertEqual(set(self.gifts.eligible(101,1,"TEST","new")),{303,304})
        self.assertEqual(set(self.gifts.eligible(101,1,"TEST","recover")),{301,303,304})
        self.assertEqual(self.gifts.eligible(101,1,"OLD","recover"),[])
        self.assertEqual(self.gifts.eligible(101,1,"WAIT","new"),[])
        with self.assertRaises(RosterError): self.gifts.overview(101,3,"TEST")
        with self.assertRaises(RosterError): self.gifts.eligible(101,1,"TEST","retry",{2})

    def test_history_follows_fid_current_failures_do_not_leak(self):
        self.store.register(101,2,100,"Anna",4531,actor=7,admin=True)
        self.assertEqual(self.gifts.overview(101,2,"TEST")["counts"]["SUCCESS"],1)
        self.store.register(101,2,301,"Retry moved",4531,actor=7,admin=True)
        self.assertEqual(self.gifts.overview(101,2,"TEST")["counts"]["NO_RECORD"],1)
        self.assertNotIn(301,self.gifts.eligible(101,1,"TEST","retry"))

    def test_record_preserves_success_and_legacy_read(self):
        with sqlite3.connect("db/giftcode.sqlite") as conn:
            record_attempt(conn,301,"TEST",1,4534,"SUCCESS")
            record_attempt(conn,301,"TEST",1,4534,"TIMEOUT_RETRY")
            self.assertEqual(conn.execute("SELECT status FROM gift_redemption_attempts WHERE fid=301 AND kid=4534").fetchone()[0],"SUCCESS")
            conn.execute("INSERT INTO user_giftcodes VALUES(303,'TEST','TIMEOUT_RETRY')")
        self.assertEqual(self.gifts.overview(101,1,"TEST")["counts"]["LEGACY_REVIEW"],1)
        self.assertEqual(self.gifts.eligible(101,1,"TEST","retry"),[])
        self.assertNotIn(303,self.gifts.eligible(101,1,"TEST","new"))

    def test_toggle_is_scoped(self):
        self.gifts.set_auto(101,1,False,{1})
        self.assertFalse(self.gifts.overview(101,1)["auto"])
        with self.assertRaises(RosterError): self.gifts.set_auto(101,3,True)
        with self.assertRaises(RosterError): self.gifts.set_auto(101,2,True,{1})


class CenterUITests(DashboardFixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_dashboard()
        self.hub=load_hub()
        permissions=types.SimpleNamespace(has_admin_role=lambda u:u.role=="admin")
        spec=importlib.util.spec_from_file_location("cogs.gift_hub",ROOT/"cogs/gift_hub.py")
        self.gift_hub=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{"discord":fake_discord(),"utils.permissions":permissions,"cogs.member_hub":self.hub}):
            spec.loader.exec_module(self.gift_hub)
        self.cog=types.SimpleNamespace(validation_queue_lock=asyncio.Lock(),validation_queue=[],active_queue_item=None,
                                       add_to_validation_queue=AsyncMock(return_value=True),clean_gift_code=lambda x:x)
        self.gift=self.gift_hub.GiftSession(self.cog,interaction())
        self.gift.aid=1
        self.gift.code="TEST"

    async def asyncTearDown(self): self.cleanup_roster()

    async def test_member_button_hierarchy(self):
        session=self.hub.HubSession(interaction());session.aid=1
        i=interaction();await session.show(i)
        children=i.last["view"].children
        rows={x.custom_id.split(":")[-1]:x.row for x in children}
        self.assertLess(rows["add"],rows["search"])
        self.assertLess(rows["filter"],rows["member"])
        self.assertNotIn("edit",rows)
        session.selected=100
        j=interaction();await session.show(j)
        self.assertEqual(next(x.row for x in j.last["view"].children if x.custom_id.endswith(":edit")),3)

    async def test_dashboard_and_retry_confirmation(self):
        i=interaction();await self.gift.show(i)
        self.assertTrue(any(f["name"]=="州別成效" for f in i.last["embed"].fields))
        self.assertIn("失敗／待確認 2",str(i.last["embed"].fields))
        j=interaction();await i.last["view"].action(j,"retry")
        self.cog.add_to_validation_queue.assert_not_awaited()
        k=interaction();await j.last["view"].action(k,"confirm")
        self.assertEqual(self.cog.add_to_validation_queue.await_args.kwargs["target_fids"],{301})
        self.assertEqual(self.cog.add_to_validation_queue.await_args.kwargs["expected_guild"],101)

    async def test_recheck_confirmation_after_move(self):
        i=interaction();await self.gift.confirm(i,"retry")
        self.store.transfer(101,1,2,301)
        j=interaction();await i.last["view"].action(j,"confirm")
        self.cog.add_to_validation_queue.assert_not_awaited()
        self.assertIn("變更",j.last["content"])

    async def test_manager_cannot_change_auto_or_cross_guild(self):
        i=interaction();await self.gift.show(i)
        j=interaction();await i.last["view"].action(j,"disable")
        self.assertIn("管理員",j.last["content"])
        self.assertTrue(self.gifts.overview(101,1)["auto"])
        k=interaction(guild=202);await i.last["view"].action(k,"refresh")
        self.assertIn("原本",k.last["content"])

class QueueTests(DashboardFixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_dashboard()
        self.hub=load_hub()
        tree=ast.parse((ROOT/"cogs/gift_operations.py").read_text())
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="GiftOperations")
        from collections import deque
        from utils.gift_redemption_v2 import SUCCESS_STATUSES
        from utils.durable_redemption import QueueStore
        ns={"__package__":"cogs","sqlite3":sqlite3,"asyncio":asyncio,"datetime":datetime,"time":time,"deque":deque,"SUCCESS_STATUSES":SUCCESS_STATUSES}
        for n in cls.body:
            if getattr(n,"name",None) in {"_process_queue_item","add_to_validation_queue"}:
                exec(compile(ast.Module(body=[n],type_ignores=[]),"gift_operations.py","exec"),ns)
        self.db=sqlite3.connect("db/alliance.sqlite")
        self.gdb=sqlite3.connect("db/giftcode.sqlite")
        self.member=types.SimpleNamespace(id=7,role="manager")
        self.cog=types.SimpleNamespace(logger=logging.getLogger("queue-test"),alliance_cursor=self.db.cursor(),cursor=self.gdb.cursor(),
            bot=types.SimpleNamespace(get_guild=lambda gid:types.SimpleNamespace(get_member=lambda uid:self.member)),
            use_giftcode_for_alliance=AsyncMock(return_value=True),
            queue_store=QueueStore(),_live_jobs={},validation_queue_lock=asyncio.Lock(),validation_queue=[],active_queue_item=None,
            validation_queue_task=types.SimpleNamespace(done=lambda:False))
        for name in ("_process_queue_item","add_to_validation_queue"):
            setattr(self.cog,name,types.MethodType(ns[name],self.cog))

    async def asyncTearDown(self):
        self.db.close();self.gdb.close();self.cleanup_roster()

    async def test_queue_scope_and_current_eligibility(self):
        item=dict(giftcode="TEST",source="dashboard",operation_type="dashboard_redemption",alliance_id=1,
                  interaction=interaction(),expected_guild=101,target_mode="retry",target_fids=[301,302,303])
        with patch.dict(sys.modules,{"cogs.member_hub":self.hub}):
            await self.cog._process_queue_item(item)
            self.assertEqual(self.cog.use_giftcode_for_alliance.await_args.kwargs["target_fids"],{301})
            self.cog.use_giftcode_for_alliance.reset_mock()
            self.member.role="ordinary"
            await self.cog._process_queue_item(item)
            self.cog.use_giftcode_for_alliance.assert_not_awaited()

    async def test_restored_manual_actor_and_confirmed_fids(self):
        item=dict(giftcode="TEST",source="dashboard",operation_type="dashboard_redemption",alliance_id=1,
                  expected_guild=101,actor_id=7,interaction=None,target_mode="new",target_fids=[301,303],resumed=True)
        with patch.dict(sys.modules,{"cogs.member_hub":self.hub}):
            await self.cog._process_queue_item(item)
            self.assertEqual(self.cog.use_giftcode_for_alliance.await_args.kwargs["target_fids"],{301,303})
            self.assertEqual(self.cog.use_giftcode_for_alliance.await_args.kwargs["target_mode"],"recover")
            self.cog.use_giftcode_for_alliance.reset_mock()
            self.member.role="ordinary"
            await self.cog._process_queue_item(item)
            self.cog.use_giftcode_for_alliance.assert_not_awaited()

    async def test_queue_deduplicates_active_and_waiting(self):
        self.assertTrue(await self.cog.add_to_validation_queue("TEST","dash",operation_type="dashboard_redemption",alliance_id=1,target_mode="retry",target_fids={301},expected_guild=101))
        self.assertFalse(await self.cog.add_to_validation_queue("TEST","auto",operation_type="redemption",alliance_id=1))
        self.cog.active_queue_item=self.cog.validation_queue.pop()
        self.cog.queue_store.start(self.cog.active_queue_item["job_id"])
        self.assertFalse(await self.cog.add_to_validation_queue("TEST","dash",operation_type="dashboard_redemption",alliance_id=1))
        self.assertTrue(await self.cog.add_to_validation_queue("TEST","dash",operation_type="dashboard_redemption",alliance_id=2))
