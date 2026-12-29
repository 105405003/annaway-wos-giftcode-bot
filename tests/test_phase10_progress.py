"""SQLite and simulated Discord channel tests; no network or game requests."""
import sqlite3
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from test_phase9_operations import OpsFixture
from utils.progress_reports import ProgressStore
from utils.member_management_v2 import RosterError
import importlib.util
import sys
from pathlib import Path
from test_phase2_members import fake_discord, Embed
class ReportEmbed(Embed):
    def to_dict(self):
        return dict(self.__dict__)
d=fake_discord()
d.Embed=ReportEmbed
d.Color=SimpleNamespace(blue=lambda:1,green=lambda:2,orange=lambda:3)
spec=importlib.util.spec_from_file_location("cogs.progress_reporter",Path(__file__).resolve().parents[1]/"cogs/progress_reporter.py")
report_module=importlib.util.module_from_spec(spec)
with patch.dict(sys.modules,{"discord":d}):
    spec.loader.exec_module(report_module)
ProgressReporter,publish_progress,render=report_module.ProgressReporter,report_module.publish_progress,report_module.render

class Channel:
    def __init__(self,cid,guild):
        self.id=cid
        self.guild=SimpleNamespace(id=guild,me=object())
        self.allowed=True
        self.send=AsyncMock(return_value=SimpleNamespace(id=987654))
        self.edit=AsyncMock()
        self.get_partial_message=Mock(return_value=SimpleNamespace(edit=self.edit))
    def permissions_for(self,member):
        return SimpleNamespace(view_channel=self.allowed,send_messages=self.allowed,embed_links=self.allowed)

class ProgressTests(OpsFixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_ops()
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.executescript("CREATE TABLE alliancesettings(alliance_id INTEGER,channel_id INTEGER); INSERT INTO alliancesettings VALUES(1,11),(2,11),(3,22)")
        with sqlite3.connect("db/settings.sqlite") as c:
            c.executescript("CREATE TABLE botsettings(id INTEGER,global_gift_code_channel INTEGER);INSERT INTO botsettings VALUES(1,NULL)")
        self.channels={11:Channel(11,101),22:Channel(22,202),33:Channel(33,101)}
        self.bot=SimpleNamespace(get_channel=self.channels.get)
        self.progress=ProgressStore(self.gifts)
        self.progress.ensure()
        self.reporter=ProgressReporter(self.bot,self.progress)
    async def asyncTearDown(self):
        self.cleanup_roster()

    async def test_group_one_send_and_restart_edits(self):
        a=self.enqueue(1,101); self.enqueue(2,101)
        self.queue.start(a)
        self.assertTrue(await self.reporter.publish(101,1,"TEST"))
        channel=self.channels[11]
        channel.send.assert_awaited_once()
        args=channel.send.call_args.kwargs
        embed=args["embed"].to_dict()
        self.assertIn("2/7",embed["description"])
        self.assertIn("KOR",str(embed)); self.assertIn("ICE",str(embed))
        self.assertNotIn("OTHER",str(embed)); self.assertNotIn("987654321",str(embed))
        self.queue.finish(a,"complete")
        # Recreate reporter/store exactly as a process restart would.
        again=ProgressReporter(self.bot,ProgressStore(self.gifts))
        self.assertTrue(await again.publish(101,2,"TEST",force=True))
        channel.send.assert_awaited_once()
        channel.get_partial_message.assert_called_once_with(987654)
        channel.edit.assert_awaited_once()
        self.assertIn("等待 1｜執行 0",str(channel.edit.call_args.kwargs["embed"].to_dict()))

    async def test_scope_channel_mode_and_guild(self):
        self.progress.set_mode(101,2,"individual",{2})
        await self.reporter.publish(101,1,"TEST",force=True)
        await self.reporter.publish(101,2,"TEST",force=True)
        channel=self.channels[11]
        self.assertEqual(channel.send.await_count,2)
        a,b=[x.kwargs["embed"].to_dict() for x in channel.send.await_args_list]
        self.assertIn("KOR",str(a)); self.assertNotIn("ICE",str(a))
        self.assertIn("ICE",str(b)); self.assertNotIn("KOR",str(b))
        with self.assertRaises(RosterError): self.progress.set_mode(101,3,"individual")
        with self.assertRaises(RosterError): self.progress.set_mode(101,2,"shared",{1})
        with self.assertRaises(RosterError): self.progress.set_mode(101,2,"unknown")
        await self.reporter.publish(101,3,"TEST",force=True)
        self.channels[22].send.assert_not_awaited()

    async def test_foreign_channel_and_permission(self):
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.execute("UPDATE alliancesettings SET channel_id=22 WHERE alliance_id=1")
        await self.reporter.publish(101,1,"TEST")
        self.channels[22].send.assert_not_awaited()
        self.channels[11].allowed=False
        await self.reporter.publish(101,2,"TEST")
        self.channels[11].send.assert_not_awaited()

    async def test_different_channel_and_code_get_own_message(self):
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.execute("UPDATE alliancesettings SET channel_id=33 WHERE alliance_id=2")
        for aid,code in [(1,"TEST"),(2,"TEST"),(1,"OLD")]:
            await self.reporter.publish(101,aid,code,force=True)
        self.assertEqual(self.channels[11].send.await_count,2)
        self.channels[33].send.assert_awaited_once()
        self.assertNotIn("ICE",str(self.channels[11].send.await_args_list[0].kwargs["embed"].to_dict()))
        self.assertIn("無效",str(self.channels[11].send.await_args_list[1].kwargs["embed"].to_dict()))

    async def test_ambiguous_send_is_not_replayed(self):
        channel=self.channels[11]
        channel.send.side_effect=TimeoutError()
        cog=SimpleNamespace(progress_reporter=self.reporter,logger=Mock())
        self.assertFalse(await publish_progress(cog,101,1,"TEST",force=True))
        self.assertEqual(self.progress.reference((101,11,"TEST",0)),(True,None))
        again=ProgressReporter(self.bot,ProgressStore(self.gifts))
        self.assertFalse(await again.publish(101,2,"TEST",force=True))
        channel.send.assert_awaited_once()

    async def test_deleted_message_does_not_create_duplicate(self):
        channel=self.channels[11]
        await self.reporter.publish(101,1,"TEST")
        channel.edit.side_effect=RuntimeError("deleted or unreachable")
        cog=SimpleNamespace(progress_reporter=self.reporter,logger=Mock())
        self.assertFalse(await publish_progress(cog,101,2,"TEST",force=True))
        channel.send.assert_awaited_once()

    async def test_throttle_and_snapshot_scope_recheck(self):
        await self.reporter.publish(101,1,"TEST")
        await self.reporter.publish(101,2,"TEST")
        self.channels[11].edit.assert_not_awaited()
        origin=self.progress.snapshot
        def changed(*args):
            r=origin(*args)
            with sqlite3.connect("db/alliance.sqlite") as c:
                c.execute("UPDATE alliancesettings SET channel_id=33 WHERE alliance_id=2")
            return r
        with patch.object(self.progress,"snapshot",side_effect=changed):
            self.assertFalse(await self.reporter.publish(101,1,"TEST",force=True))
        self.channels[11].edit.assert_not_awaited()

    async def test_report_only_changes_report_tables(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            before=c.execute("SELECT * FROM user_giftcodes").fetchall()
            jobs=c.execute("SELECT * FROM annaway_jobs").fetchall()
        await self.reporter.publish(101,1,"TEST")
        self.progress.set_mode(101,2,"individual")
        with sqlite3.connect("db/giftcode.sqlite") as c:
            self.assertEqual(c.execute("SELECT * FROM user_giftcodes").fetchall(),before)
            self.assertEqual(c.execute("SELECT * FROM annaway_jobs").fetchall(),jobs)

    async def test_unknown_code_no_substitution_and_no_send(self):
        cog=SimpleNamespace(progress_reporter=self.reporter,logger=Mock())
        self.assertFalse(await publish_progress(cog,101,1,"not-present",force=True))
        self.channels[11].send.assert_not_awaited()

    async def test_empty_or_incomplete_not_falsely_complete(self):
        data=self.progress.snapshot(101,{1,2},"TEST")
        embed=render(data).to_dict()
        self.assertIn("2/7",embed["description"])
        self.assertIn("空佇列不等於人人已領",embed["footer"]["text"])
