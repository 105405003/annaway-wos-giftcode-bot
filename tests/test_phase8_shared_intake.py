"""Shared local/global intake routes exactly once; real SQLite job dedup."""
import ast
import logging
import os
import re
import sqlite3
import traceback
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

from test_phase4_health import HealthFixture
from utils.durable_redemption import QueueStore

ROOT=Path(__file__).resolve().parents[1]


class SharedIntakeTests(HealthFixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_health()
        self.g=sqlite3.connect("db/giftcode.sqlite")
        self.a=sqlite3.connect("db/alliance.sqlite")
        self.s=sqlite3.connect("db/settings.sqlite")
        self.g.execute("INSERT INTO giftcode_channel(alliance_id,channel_id) VALUES(2,10),(3,10)")
        self.g.commit()
        tree=ast.parse((ROOT/"cogs/gift_operations.py").read_text())
        cog=next(x for x in tree.body if isinstance(x,ast.ClassDef) and x.name=="GiftOperations")
        ns=dict(globals(),discord=types.SimpleNamespace(Message=object))
        self.cog=types.SimpleNamespace(cursor=self.g.cursor(),alliance_cursor=self.a.cursor(),settings_cursor=self.s.cursor(),
            log_directory=".",logger=logging.getLogger("test_intake"),giftlog=logging.getLogger("test_intake"),
            add_to_validation_queue=AsyncMock())
        for name in ("on_message","clean_gift_code","_process_auto_use"):
            node=next(x for x in cog.body if getattr(x,"name",None)==name)
            node.decorator_list=[]
            exec(compile(ast.Module(body=[node],type_ignores=[]),"shared_intake","exec"),ns)
            setattr(self.cog,name,types.MethodType(ns[name],self.cog))

    async def asyncTearDown(self):
        self.g.close()
        self.a.close()
        self.s.close()
        self.cleanup_roster()

    def msg(self,cid=10,gid=101,content="Code: WOS2027",bot=False):
        return types.SimpleNamespace(id=987,author=types.SimpleNamespace(bot=bot),
            guild=types.SimpleNamespace(id=gid) if gid else None,channel=types.SimpleNamespace(id=cid),content=content)

    async def test_one_job_for_many_alliances(self):
        m=self.msg()
        await self.cog.on_message(m)
        self.cog.add_to_validation_queue.assert_awaited_once_with("WOS2027","channel",m,m.channel)

    async def test_global_overlap_uses_single_listener(self):
        self.s.execute("UPDATE botsettings SET global_gift_code_channel=10")
        self.s.commit()
        m=self.msg()
        await self.cog.on_message(m)
        self.cog.add_to_validation_queue.assert_awaited_once_with("WOS2027","global_channel",m,m.channel)
        tree=ast.parse((ROOT/"cogs/alliance.py").read_text())
        cog=next(x for x in tree.body if isinstance(x,ast.ClassDef) and x.name=="Alliance")
        self.assertFalse(any(getattr(x,"name",None)=="on_message" for x in cog.body))

    async def test_stale_first_mapping_does_not_block_valid(self):
        # First entry belongs to foreign guild; a second is correctly bound.
        self.a.execute("UPDATE alliance_list SET discord_server_id=202 WHERE alliance_id=1")
        self.a.commit()
        m=self.msg()
        await self.cog.on_message(m)
        self.cog.add_to_validation_queue.assert_awaited_once_with("WOS2027","channel",m,m.channel)

    async def test_ignore_foreign_dm_bot_and_global_only_plain(self):
        for m in (self.msg(gid=999),self.msg(gid=None),self.msg(bot=True),
                  self.msg(cid=12,gid=202,content="WOS2027"),self.msg(cid=888)):
            await self.cog.on_message(m)
        self.cog.add_to_validation_queue.assert_not_awaited()
        m=self.msg(cid=12,gid=202)
        await self.cog.on_message(m)
        self.cog.add_to_validation_queue.assert_awaited_once_with("WOS2027","global_channel",m,m.channel)

    async def test_enabled_alliances_once_and_active_job_dedup(self):
        self.g.execute("INSERT INTO giftcodecontrol(alliance_id,status) VALUES(2,1),(3,0)")
        self.g.commit()
        await self.cog._process_auto_use("WOS2027")
        calls=self.cog.add_to_validation_queue.await_args_list
        self.assertEqual([x.kwargs["alliance_id"] for x in calls],[1,2])
        store=QueueStore()
        shared={"giftcode":"WOS2027","operation_type":"automatic","source":"channel","alliance_id":None,"expected_guild":None}
        self.assertIsNotNone(store.enqueue(shared))
        self.assertIsNone(store.enqueue(dict(shared,source="global_channel")))
        one=dict(shared,alliance_id=1,expected_guild=101,operation_type="recovery")
        two=dict(one,alliance_id=2)
        self.assertIsNotNone(store.enqueue(one))
        self.assertIsNone(store.enqueue(one))
        self.assertIsNotNone(store.enqueue(two))
