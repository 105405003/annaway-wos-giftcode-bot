"""Health center offline tests: safe data access, channels, telemetry and Discord UI."""
import ast
import asyncio
import importlib.util
import logging
import math
import sqlite3
import sys
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from test_phase2_members import load_hub, fake_discord, interaction, Item
from test_phase3_centers import DashboardFixture
from utils.gift_dashboard import record_attempt
from utils.health_monitor import (HealthStore, record_event, inspect_channel,
                                  resolve_progress_channel, runtime_snapshot, recommendations)
from utils.member_management_v2 import RosterError

ROOT=Path(__file__).resolve().parents[1]


class FakeTextChannel:
    def __init__(self,cid,gid,**permissions):
        self.id=cid
        self.guild=types.SimpleNamespace(id=gid,me=object())
        self.name=f"channel-{cid}"
        self.permissions=types.SimpleNamespace(**dict(view_channel=True,send_messages=True,read_message_history=True,embed_links=True,**{}))
        for k,v in permissions.items():
            setattr(self.permissions,k,v)
        self.send=AsyncMock()

    def permissions_for(self,member):
        return self.permissions


def make_bot():
    channels={10:FakeTextChannel(10,101),11:FakeTextChannel(11,101),12:FakeTextChannel(12,202),
              13:FakeTextChannel(13,101,embed_links=False),14:FakeTextChannel(14,101,read_message_history=False)}
    return types.SimpleNamespace(get_channel=lambda cid:channels.get(cid),latency=.037,
        is_ready=lambda:True,intents=types.SimpleNamespace(message_content=True),channels=channels)


def make_loop(running=True,failed=False):
    return types.SimpleNamespace(is_running=lambda:running,failed=lambda:failed,
                                 next_iteration=datetime(2026,12,30,tzinfo=timezone.utc))


class HealthFixture(DashboardFixture):
    def setup_health(self):
        self.setup_dashboard()
        with sqlite3.connect("db/giftcode.sqlite") as conn:
            conn.executescript("CREATE TABLE giftcode_channel(alliance_id INTEGER PRIMARY KEY,channel_id INTEGER,scan_history INTEGER DEFAULT 0);"
                               "INSERT INTO giftcode_channel VALUES(1,10,1)")
        with sqlite3.connect("db/alliance.sqlite") as conn:
            conn.executescript("CREATE TABLE alliancesettings(alliance_id INTEGER PRIMARY KEY,channel_id INTEGER,interval INTEGER);"
                               "INSERT INTO alliancesettings VALUES(1,11,30)")
        with sqlite3.connect("db/settings.sqlite") as conn:
            conn.executescript("CREATE TABLE botsettings(id INTEGER PRIMARY KEY,global_gift_code_channel INTEGER);"
                               "INSERT INTO botsettings VALUES(1,12)")
        self.health=HealthStore()
        self.bot=make_bot()

    def cog(self):
        return types.SimpleNamespace(bot=self.bot,validation_queue_lock=asyncio.Lock(),
            validation_queue=[],active_queue_item=None,validation_queue_task=None,
            health_started_monotonic=time.monotonic()-100,_redemption_not_before=0,
            periodic_validation_loop=make_loop(),auto_retry_redemption_loop=make_loop(),
            add_to_validation_queue=AsyncMock())


class HealthStoreTests(HealthFixture,unittest.TestCase):
    def setUp(self): self.setup_health()
    def tearDown(self): self.cleanup_roster()

    def test_health_readonly_scope_and_counts(self):
        config=self.health.config(101,1,{1})
        self.assertEqual((config["total"],config["missing"],config["states"][4534]),(6,1,3))
        self.assertTrue(config["auto"])
        self.assertEqual(config["intake_id"],10)
        self.assertEqual(config["progress_id"],11)
        self.assertEqual(config["global_id"],12)
        with self.assertRaises(RosterError): self.health.config(101,3)
        with self.assertRaises(RosterError): self.health.observation(101,1,allowed={2})
        self.health.observation(101,1,4534)
        with sqlite3.connect("db/giftcode.sqlite") as conn:
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='ops_health_events'").fetchone())

    def test_current_state_observation_excludes_other_guild_and_old_state(self):
        obs=self.health.observation(101,1,4534,"TEST")
        self.assertEqual(obs["current_known"],3)
        self.assertEqual(dict(obs["counts"]),{"TIMEOUT_RETRY":1,"STATE_MISMATCH":1})
        self.assertEqual(obs["code"]["counts"]["SUCCESS"],1)
        self.assertNotIn("CONNECTION_ERROR",obs["counts"])
        self.store.register(101,2,301,"Moved",4531,actor=7,admin=True)
        obs=self.health.observation(101,1,4534,"TEST")
        self.assertNotIn("TIMEOUT_RETRY",obs["counts"])
        self.assertEqual(obs["current_known"],2)

    def test_24h_and_missing_journal_not_invented(self):
        with sqlite3.connect("db/giftcode.sqlite") as conn:
            conn.execute("UPDATE gift_redemption_attempts SET updated_at='2000-01-01 00:00:00'")
        obs=self.health.observation(101,1,4534)
        self.assertFalse(obs["counts"])
        self.assertIsNone(obs["latest"])
        self.assertTrue(obs["journal_available"])
        with sqlite3.connect("db/giftcode.sqlite") as conn:
            conn.execute("DROP TABLE gift_redemption_attempts")
        self.assertFalse(self.health.observation(101,1)["journal_available"])

    def test_scoped_events_never_include_other_guild(self):
        for kind,reason,gid,aid in [("queued","queued",101,1),("finished","complete",202,3),
                                   ("finished","validated",None,None),("finished","SECRET=not-allowed",101,1)]:
            record_event("db/giftcode.sqlite",kind,reason,gid,aid,now=1000)
        obs=self.health.observation(101,1)
        self.assertEqual([x[2] for x in obs["events"]],["unknown","queued"])
        self.assertEqual([x[2] for x in obs["shared"]],["validated"])
        with self.assertRaises(ValueError):
            record_event("db/giftcode.sqlite","queued","queued",101,None)

    def test_channel_change_preserves_history_interval_and_global(self):
        self.health.save_channel(101,1,11,"intake",{1})
        self.health.save_channel(101,1,10,"progress",{1})
        with sqlite3.connect("db/giftcode.sqlite") as conn:
            self.assertEqual(conn.execute("SELECT channel_id,scan_history FROM giftcode_channel WHERE alliance_id=1").fetchone(),(11,1))
        with sqlite3.connect("db/alliance.sqlite") as conn:
            self.assertEqual(conn.execute("SELECT channel_id,interval FROM alliancesettings WHERE alliance_id=1").fetchone(),(10,30))
        self.assertEqual(self.health.config(101,1)["global_id"],12)
        self.health.save_channel(101,2,11,"intake")
        self.assertEqual(self.health.config(101,2)["intake_id"],11)
        self.assertEqual(self.health.config(101,1)["intake_id"],11)
        with self.assertRaises(RosterError): self.health.save_channel(101,3,10,"progress")
        with self.assertRaises(RosterError): self.health.save_channel(101,2,10,"progress",{1})

    def test_channel_health_and_fallback(self):
        self.assertEqual(inspect_channel(self.bot,12,101,"progress"),{"status":"outside","channel":None})
        self.assertEqual(inspect_channel(self.bot,99,101,"intake")["status"],"uncached")
        self.assertEqual(inspect_channel(self.bot,13,101,"progress")["status"],"no_send")
        self.assertEqual(inspect_channel(self.bot,14,101,"intake")["status"],"no_history")
        self.assertEqual(resolve_progress_channel(self.bot,101,11,10).id,11)
        self.assertEqual(resolve_progress_channel(self.bot,101,13,10).id,10)
        self.assertIsNone(resolve_progress_channel(self.bot,101,13,12))


class HealthRuntimeTests(HealthFixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self): self.setup_health()
    async def asyncTearDown(self): self.cleanup_roster()

    async def test_queue_scope_and_stall_recommendation(self):
        cog=self.cog()
        cog.validation_queue=[{"alliance_id":1,"queued_monotonic":time.monotonic()-320},
                              {"alliance_id":3,"queued_monotonic":time.monotonic()-9999}]
        cog.active_queue_item={"alliance_id":3,"started_monotonic":time.monotonic()-9999}
        runtime=await runtime_snapshot(cog,1)
        self.assertEqual(runtime["waiting"],1)
        self.assertFalse(runtime["active"])
        self.assertIsNone(runtime["active_age"])
        self.assertLess(runtime["oldest_wait"],321)
        self.assertEqual(runtime["latency_ms"],37)
        cfg=self.health.config(101,1)
        obs=self.health.observation(101,1,4534)
        channels=dict(intake=inspect_channel(self.bot,10,101,"intake"),
                      global_intake=inspect_channel(self.bot,12,101,"intake"),
                      progress=resolve_progress_channel(self.bot,101,11,12))
        msgs=recommendations(cfg,obs,runtime,channels,4534)
        self.assertTrue(any("處理器未執行" in m for m in msgs))
        self.assertTrue(any("州別不符" in m for m in msgs))

    async def test_queue_journal_worker_outcome_and_no_secrets(self):
        tree=ast.parse((ROOT/"cogs/gift_operations.py").read_text())
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="GiftOperations")
        node=next(n for n in cls.body if getattr(n,"name",None)=="process_validation_queue")
        from collections import deque
        from utils.durable_redemption import QueueStore
        ns={"asyncio":asyncio,"time":time,"deque":deque,"sqlite3":sqlite3}
        exec(compile(ast.Module(body=[node],type_ignores=[]),"gift_operations.py","exec"),ns)
        cog=self.cog()
        cog.logger=logging.getLogger("health-test")
        cog.validation_in_progress=False
        from collections import deque
        cog.queue_store=QueueStore()
        cog.queue_store.enqueue({"giftcode":"SECRET_NOT_STORED","operation_type":"redemption","alliance_id":1,"expected_guild":101})
        cog._live_jobs={}
        cog.bot.wait_until_ready=AsyncMock()
        cog._process_queue_item=AsyncMock(return_value="review_required")
        cog.notify_queue_attention=AsyncMock()
        with sqlite3.connect("db/alliance.sqlite") as db:
            cog.alliance_cursor=db.cursor()
            with patch("asyncio.sleep",new=AsyncMock()):
                await ns["process_validation_queue"](cog)
        obs=self.health.observation(101,1)
        self.assertEqual([x[2] for x in obs["events"]],["review_required","started"])
        with sqlite3.connect("db/giftcode.sqlite") as conn:
            self.assertNotIn("SECRET_NOT_STORED",str(conn.execute("SELECT * FROM ops_health_events").fetchall()))

    async def test_read_error_and_no_records_not_api_failure(self):
        cfg=self.health.config(101,1)
        obs=self.health.observation(101,1,9999)
        runtime=await runtime_snapshot(self.cog(),1)
        channels={"intake":inspect_channel(self.bot,10,101,"intake"),"global_intake":inspect_channel(self.bot,12,101,"intake"),
                  "progress":resolve_progress_channel(self.bot,101,11,12)}
        msgs=recommendations(cfg,obs,runtime,channels,9999)
        self.assertTrue(any("尚不能判定 API" in m for m in msgs))
        self.assertTrue(any("目前沒有已登記 #9999" in m for m in msgs))


class HealthUITests(HealthFixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_health()
        self.hub=load_hub()
        discord=fake_discord()
        discord.TextChannel=FakeTextChannel
        discord.ChannelType=types.SimpleNamespace(text=0)
        discord.ui.ChannelSelect=Item
        permissions=types.SimpleNamespace(has_admin_role=lambda u:u.role=="admin")
        gift_spec=importlib.util.spec_from_file_location("cogs.gift_hub",ROOT/"cogs/gift_hub.py")
        self.gift=importlib.util.module_from_spec(gift_spec)
        with patch.dict(sys.modules,{"discord":discord,"utils.permissions":permissions,"cogs.member_hub":self.hub}):
            gift_spec.loader.exec_module(self.gift)
        spec=importlib.util.spec_from_file_location("cogs.health_hub",ROOT/"cogs/health_hub.py")
        self.ui=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{"discord":discord,"cogs.gift_hub":self.gift,"cogs.member_hub":self.hub}):
            spec.loader.exec_module(self.ui)
        self.session=self.ui.HealthSession(self.cog(),interaction(),aid=1,code="TEST")

    async def asyncTearDown(self): self.cleanup_roster()

    async def test_mobile_hierarchy_state_filter_and_report(self):
        i=interaction()
        await self.session.show(i)
        self.assertIn("系統健康",i.last["embed"].title)
        view=i.last["view"]
        self.assertTrue(any(x.custom_id=="annaway_health:state" for x in view.children))
        j=interaction()
        await view.action(j,"state")
        j.modal.state.value="4534"
        k=interaction()
        await j.modal.on_submit(k)
        self.assertIn("#4534",k.last["embed"].description)
        self.assertEqual(self.session.state,4534)
        m=interaction()
        await k.last["view"].action(m,"report")
        self.assertIn("診斷摘要",m.last["content"])
        self.assertIn("未送出遊戲兌換請求",m.last["content"])
        self.session.cog.add_to_validation_queue.assert_not_awaited()

    async def test_settings_require_admin_and_two_step_confirmation(self):
        i=interaction(role="manager")
        await self.session.show(i)
        j=interaction(role="manager")
        await i.last["view"].action(j,"intake_config")
        self.assertIn("只有管理員",j.last["content"])
        i=interaction(role="admin")
        view=self.ui.HealthView(self.session)
        await view.action(i,"intake_config")
        channel_view=i.last["view"]
        j=interaction(role="admin")
        await channel_view.action(j,"select_channel",11)
        self.assertEqual(self.health.config(101,1)["intake_id"],10)
        k=interaction(role="admin")
        await channel_view.action(k,"save")
        self.assertEqual(self.health.config(101,1)["intake_id"],10)
        await j.last["view"].action(interaction(role="admin"),"save")
        self.assertEqual(self.health.config(101,1)["intake_id"],11)

    async def test_foreign_channel_and_revoked_admin_rejected(self):
        v=self.ui.ChannelConfigView(self.session,"progress")
        i=interaction(role="admin")
        await v.action(i,"select_channel",12)
        self.assertIn("同一伺服器",i.last["content"])
        j=interaction(role="admin")
        await v.action(j,"select_channel",10)
        k=interaction(role="manager")
        await j.last["view"].action(k,"save")
        self.assertIn("權限",k.last["content"])
        self.assertEqual(self.health.config(101,1)["progress_id"],11)
