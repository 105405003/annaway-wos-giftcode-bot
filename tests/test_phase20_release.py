"""Startup evidence and stale task behaviour for the deployable release."""
import ast
import asyncio
from collections import deque
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch
import test_phase20_home_ui as fixtures
from test_phase2_members import interaction


class ReleaseChecks(fixtures.MonitorFixture, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.HomeUI.asyncSetUp
    open = fixtures.HomeUI.open
    item = fixtures.HomeUI.item
    click = fixtures.HomeUI.click

    def ready(self, missing=None):
        path=Path(__file__).resolve().parents[1]/"cogs"/"gift_operations.py"
        cls=next(x for x in ast.parse(path.read_text()).body if isinstance(x,ast.ClassDef) and x.name=="GiftOperations")
        method=next(x for x in cls.body if getattr(x,"name",None)=="on_ready")
        method.decorator_list=[]
        env={"__package__":"cogs","asyncio":asyncio,"deque":deque,"os":os,"sqlite3":sqlite3}
        exec(compile(ast.Module(body=[method],type_ignores=[]),str(path),"exec"),env)
        c=self.cog
        c.cursor=Mock()
        c.cursor.fetchall.return_value=[]
        c.validation_queue_lock=asyncio.Lock()
        c.queue_store=Mock()
        c.queue_store.queued.return_value=[]
        c.progress_reporter=object()
        c.bot.tree=Mock()
        c.bot.tree.get_command.side_effect=lambda name: None if name == missing else object()
        alliance=SimpleNamespace(_show_settings_menu=Mock(), _show_support_menu=Mock())
        if missing in ("_show_settings_menu","_show_support_menu"):
            delattr(alliance,missing)
        c.bot.get_cog=Mock(return_value=None if missing == "Alliance" else alliance)
        for loop in ("periodic_validation_loop","auto_retry_redemption_loop","system_monitor_loop"):
            task=Mock()
            task.is_running.return_value=False
            setattr(c,loop,task)
        return env["on_ready"]

    async def test_real_ready_handler_emits_current_pid_after_startup(self):
        ready=self.ready()
        await ready(self.cog)
        self.cog.logger.exception.assert_not_called()
        self.cog.bot.get_cog.assert_called_once_with("Alliance")
        self.assertEqual(self.cog.bot.tree.get_command.call_args_list,[call("operations"),call("settings")])
        self.cog.logger.info.assert_any_call("GiftOps: Phase 20.1 operations home ready / PID %s",os.getpid())
        self.cog.logger.info.assert_any_call("GiftOps: operations home v%s ready / PID %s","20.2.1",os.getpid())
        calls=[a.args[0] for a in self.cog.logger.info.call_args_list]
        self.assertLess(calls.index("GiftOps: Phase 11 monitoring ready"),calls.index("GiftOps: Phase 20.1 operations home ready / PID %s"))
        self.cog.auto_retry_redemption_loop.start.assert_called_once()

    def assert_not_ready(self):
        self.cog.logger.exception.assert_not_called()
        self.cog.logger.error.assert_called_once()
        self.assertFalse(any("ready / PID" in a.args[0] for a in self.cog.logger.info.call_args_list))
        for loop in ("periodic_validation_loop","auto_retry_redemption_loop","system_monitor_loop"):
            getattr(self.cog,loop).start.assert_called_once()

    async def test_missing_local_command_or_support_handler_has_no_ready_marker(self):
        for missing in ("operations","settings","Alliance","_show_settings_menu","_show_support_menu"):
            with self.subTest(missing=missing):
                self.cog.logger.reset_mock()
                await self.ready(missing)(self.cog)
                self.assert_not_ready()

    async def test_mismatched_module_cannot_claim_new_ui(self):
        ready=self.ready()
        with patch.object(sys.modules["cogs.operations_home"],"HOME_VERSION","20.2"):
            await ready(self.cog)
        self.assert_not_ready()

    async def test_current_version_and_waiting_side_visible_in_both_languages(self):
        with sqlite3.connect("db/settings.sqlite") as db:
            db.execute("INSERT INTO adminserver VALUES(7,1)")
        rid=self.store.pending_requests(101,{1})[0]["id"]
        self.store.review_request(101,rid,actor=7,allowed={1})
        home=await self.open()
        self.assertIn("v20.2.1 ·",home["embed"].footer["text"])
        self.assertIn("等待對方",str(home["embed"].fields))
        self.assertTrue(any("等待對方" in x.label for x in self.item(home,"task").options))
        en=await self.click(home,"language")
        self.assertIn("v20.2.1 ·",en["embed"].footer["text"])
        self.assertIn("waiting on the other side",str(en["embed"].fields))

    async def test_another_reviewer_resolves_task_before_open(self):
        home=await self.open()
        request=self.players.requests(101,44)[0]["id"]
        self.players.review(101,request,99,{1},approve=False)
        panel=await self.click(home,"task","players")
        self.assertIn("待辦已處理",panel["embed"].description)
        self.assertEqual(panel["embed"].title,"營運首頁")
        self.assertNotIn("players",panel["view"].values.values())
        self.assertNotIn("Private player",str(panel["embed"].fields))

    async def test_unavailable_is_not_reported_as_no_work(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("DELETE FROM annaway_claims")
        with sqlite3.connect("db/users.sqlite") as c:
            c.executescript("UPDATE users SET kid=4534 WHERE kid IS NULL; DELETE FROM member_move_requests; DELETE FROM annaway_player_requests;")
        panel=await self.open()
        self.assertIn("目前沒有需要人工處理",panel["embed"].description)
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("DROP TABLE annaway_claims")
        refreshed=await self.click(panel,"refresh")
        self.assertNotIn("目前沒有需要人工處理",refreshed["embed"].description)
        self.assertIn("無法讀取",str(refreshed["embed"].fields))

    async def test_back_from_player_review_restores_selected_transfer(self):
        page=await self.click(await self.open(),"task","moves")
        request=self.item(page,"request")
        i=interaction()
        request.values=[request.options[0].value]
        await request.callback(i)
        selected=i.last
        review=await self.click(selected,"player_review")
        self.assertEqual(self.item(review,"resume").label,"返回移轉審核")
        restored=await self.click(review,"resume")
        self.assertEqual(restored["embed"].title,"登記／移轉審核")
        self.assertTrue(self.item(restored,"request").options[0].default)
        self.assertFalse(await selected["view"].interaction_check(interaction()))
        self.assertEqual((await self.click(restored,"resume"))["embed"].title,"營運首頁")

    async def test_resolved_transfer_cannot_be_approved_after_return(self):
        page=await self.click(await self.open(),"task","moves")
        request=self.item(page,"request")
        i=interaction()
        request.values=[request.options[0].value]
        await request.callback(i)
        review=await self.click(i.last,"player_review")
        self.store.review_request(101,int(request.values[0]),actor=21,approve=False)
        restored=await self.click(review,"resume")
        self.assertTrue(self.item(restored,"approve").disabled)
        self.assertNotIn("Transfer name",str(restored["embed"].fields))
