"""Offline checks for schedule/source telemetry, scoped monitoring, alerts and UX."""
import asyncio
import importlib.util
import logging
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,AsyncMock,patch
from test_phase9_operations import OpsFixture
from test_phase4_health import make_bot,make_loop
from test_phase2_members import fake_discord,load_hub,interaction
from test_phase10_progress import render
from utils.system_monitor import MonitorStore,issues,runtime_state,begin_run,end_run,intake_event
from utils.durable_redemption import ensure_claims
from utils.member_management_v2 import RosterError

ROOT=Path(__file__).resolve().parents[1]
class MonitorFixture(OpsFixture):
    def setup_monitor(self):
        self.setup_ops()
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.executescript("CREATE TABLE giftcode_channel(alliance_id INTEGER PRIMARY KEY,channel_id INTEGER);INSERT INTO giftcode_channel VALUES(1,10),(2,10),(3,12)")
            ensure_claims(c)
        with sqlite3.connect("db/settings.sqlite") as c:
            c.executescript("CREATE TABLE botsettings(id INTEGER PRIMARY KEY,global_gift_code_channel INTEGER);INSERT INTO botsettings VALUES(1,12)")
        self.monitor=MonitorStore(self.gifts)
        self.monitor.ensure()
        self.bot=make_bot()
        self.cog=SimpleNamespace(bot=self.bot,monitor_store=self.monitor,logger=Mock(),validation_queue_task=None,
            periodic_validation_loop=make_loop(),auto_retry_redemption_loop=make_loop())
    def claim(self,fid,aid,kid,status,at=None):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("INSERT INTO annaway_claims VALUES(?,?,?,?,?,?)",(fid,"TEST",aid,kid,status,self.now if at is None else at))

class StoreTests(MonitorFixture,unittest.TestCase):
    def setUp(self): self.setup_monitor()
    def tearDown(self): self.cleanup_roster()

    def test_schedule_journal_restart_and_metadata_only(self):
        a=self.monitor.start("recovery","startup",100)
        self.monitor.finish(a,"idle",110)
        b=self.monitor.start("validation","scheduled",115)
        self.monitor.recover(120)
        d=self.monitor.snapshot(101)
        self.assertEqual(d["history"],[("validation","scheduled",115.0,120.0,"interrupted"),("recovery","startup",100.0,110.0,"idle")])
        with self.assertRaises(ValueError): self.monitor.start("arbitrary-code","scheduled")
        with self.assertRaises(ValueError): self.monitor.finish(b,"game-secret")

    def test_scoped_source_and_intake_counts(self):
        self.monitor.record_intake(101,10,True,1000)
        self.monitor.record_intake(101,10,False,1010)
        self.monitor.record_intake(202,12,True,1020)
        d=self.monitor.snapshot(101,{1})
        self.assertEqual(d["sources"],{10:{"alliance_count":1,"activity":(1010.0,1000.0,1,1)}})
        self.assertIsNone(d["global_activity"])
        self.assertEqual(self.monitor.snapshot(101)["sources"][10]["alliance_count"],2)
        self.assertNotIn(12,d["sources"])
        with self.assertRaises(RosterError): self.monitor.snapshot(101,{3})

    def test_current_claim_scope_and_no_fids(self):
        self.claim(100,1,4534,"OUTCOME_UNKNOWN",self.now-100000)
        self.claim(301,1,4534,"SUCCESS")
        self.claim(302,1,4531,"OUTCOME_UNKNOWN") # stale state mismatches
        self.claim(200,3,5001,"OUTCOME_UNKNOWN")
        self.claim(501,2,4534,"SENDING")
        d=self.monitor.snapshot(101,{1})
        self.assertEqual((d["unknown"],d["sending"],dict(d["recent"])),(1,0,{"SUCCESS":1}))
        self.assertNotIn("501",str(d["recent"]))
        self.assertEqual(self.monitor.snapshot(101)["sending"],1)
        self.assertEqual(self.monitor.snapshot(202)["unknown"],1)

    def test_readonly_snapshot_preserves_database(self):
        before={p.name:p.read_bytes() for p in Path("db").glob("*.sqlite")}
        self.monitor.snapshot(101)
        self.assertEqual(before,{p.name:p.read_bytes() for p in Path("db").glob("*.sqlite")})

    def test_alert_reservation_persists_across_restarts_and_config(self):
        self.monitor.configure_alert(101,11)
        self.assertTrue(self.monitor.reserve_alert(101,11,1000))
        new=MonitorStore(self.gifts)
        self.assertFalse(new.reserve_alert(101,11,1001))
        self.monitor.configure_alert(101,None)
        self.monitor.configure_alert(101,10)
        self.assertFalse(new.reserve_alert(101,10,1002))
        self.assertFalse(new.reserve_alert(101,11,100000))
        self.assertTrue(new.reserve_alert(101,10,22600))

    def test_quiet_is_not_error_and_delayed_not_overdue(self):
        self.enqueue(1,101,now=self.now-15)
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("UPDATE annaway_jobs SET due=?",(self.now+1200,))
        data=self.monitor.snapshot(101,now=self.now)
        self.assertEqual(issues(data,runtime_state(self.cog),["ok"]),[])
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("UPDATE annaway_jobs SET due=?",(self.now-1900,))
        d=self.monitor.snapshot(101,now=self.now)
        self.assertTrue(any("逾期" in x for x in issues(d,runtime_state(self.cog),["ok"])))
        self.cog.validation_queue_task=SimpleNamespace(done=lambda:False)
        self.assertFalse(any("逾期" in x for x in issues(d,runtime_state(self.cog),["ok"])))

    def test_telemetry_failure_never_raises_into_worker(self):
        with patch.object(self.monitor,"start",side_effect=sqlite3.OperationalError):
            self.assertIsNone(begin_run(self.cog,"validation","scheduled"))
        with patch.object(self.monitor,"finish",side_effect=sqlite3.OperationalError):
            end_run(self.cog,1,"completed")
        with patch.object(self.monitor,"record_intake",side_effect=sqlite3.OperationalError):
            intake_event(self.cog,101,10,True)

    def test_empty_alliances_separate_from_progress(self):
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.execute("INSERT INTO alliance_list VALUES(4,'EMPTY',101)")
        data=self.ops.collect(101,code="TEST")
        embed=render(data).to_dict()
        self.assertIn("有成員聯盟 1/2",embed["description"])
        self.assertIn("空聯盟 1",embed["description"])
        empty=[x for x in embed["fields"] if "尚無成員" in x["name"]]
        self.assertEqual(len(empty),1)
        self.assertIn("EMPTY",empty[0]["value"])
        self.assertNotIn("EMPTY · 0/0",str(embed))

class UITests(MonitorFixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_monitor()
        self.hub=load_hub()
        d=fake_discord()
        gm=SimpleNamespace(respond=self.respond,full_admin=lambda i:i.user.role=="admin")
        spec=importlib.util.spec_from_file_location("cogs.system_monitor_hub",ROOT/"cogs/system_monitor_hub.py")
        self.ui=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{"discord":d,"cogs.member_hub":self.hub,"cogs.gift_hub":gm}):
            spec.loader.exec_module(self.ui)
        self.ui.STORE=self.monitor
    async def asyncTearDown(self):
        self.cleanup_roster()
    async def respond(self,i,embed,view,private=False):
        i.last={"embed":embed,"view":view}
    async def test_monitor_tabs_and_scoped_source_privacy(self):
        self.monitor.record_intake(101,10,True,self.now)
        self.monitor.record_intake(202,12,True,self.now)
        s=self.ui.MonitorSession(self.cog,interaction(role="admin"))
        i=interaction(role="admin")
        await s.show(i)
        self.assertIn("系統監控中心",i.last["embed"].title)
        self.assertIn("尚無近期紀錄",str(i.last["embed"].fields))
        s.tab="sources"; await s.show(i)
        self.assertIn("channel-10",str(i.last["embed"].fields))
        self.assertNotIn("channel-12",str(i.last["embed"].fields))
        s.tab="schedule"; await s.show(i)
        self.assertIn("08:00／20:00",str(i.last["embed"].fields))
    async def test_manager_cannot_enable_alerts(self):
        i=interaction(role="manager");i.channel=self.bot.channels[11]
        s=self.ui.MonitorSession(self.cog,i); s.tab="alerts"
        await s.show(i)
        self.assertNotIn("使用目前頻道啟用",[x.label for x in i.last["view"].children])
        await i.last["view"].action(i,"enable")
        self.assertFalse(self.monitor.alert_channel(101))
    async def test_admin_sets_alert_and_ambiguous_send_not_retried(self):
        i=interaction(role="admin");i.channel=self.bot.channels[11]
        s=self.ui.MonitorSession(self.cog,i);s.tab="alerts"
        await s.show(i)
        await i.last["view"].action(i,"enable")
        self.assertEqual(self.monitor.alert_channel(101),11)
        # Real uncertain claim, no FID/code in message.
        self.claim(100,1,4534,"OUTCOME_UNKNOWN")
        ch=self.bot.channels[11]
        ch.send.side_effect=TimeoutError()
        await self.ui.send_alerts(self.cog)
        await self.ui.send_alerts(self.cog)
        self.assertEqual(ch.send.await_count,1)
        self.assertEqual(ch.send.call_args.kwargs["embed"].title,"Annaway｜系統異常提醒")
        self.assertIn("禁止自動重送",ch.send.call_args.kwargs["embed"].description)
        self.assertNotIn("TEST",ch.send.call_args.kwargs["embed"].description)
    async def test_no_optin_no_alert_and_cross_guild_blocked(self):
        self.claim(100,1,4534,"OUTCOME_UNKNOWN")
        await self.ui.send_alerts(self.cog)
        self.bot.channels[11].send.assert_not_awaited()
        self.monitor.configure_alert(101,12)
        await self.ui.send_alerts(self.cog)
        self.bot.channels[12].send.assert_not_awaited()
    async def test_healthy_enabled_channel_silent(self):
        self.monitor.configure_alert(101,11)
        await self.ui.send_alerts(self.cog)
        self.bot.channels[11].send.assert_not_awaited()
