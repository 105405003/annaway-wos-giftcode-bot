"""Offline catalogue publication state machine and source-monitor regression."""
import ast
import asyncio
import logging
import sqlite3
import tempfile
import time
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import aiohttp
from utils.distribution_backoff import DistributionGuard,summary,WAIT_SECONDS
from utils.gift_redemption_v2 import retry_after_seconds

ROOT=Path(__file__).resolve().parents[1]

class Response:
    def __init__(self,status=200,body=None,headers=None,hook=None):
        self.status=status;self.body=body;self.headers=headers or {};self.hook=hook
    async def __aenter__(self):
        if self.hook: await self.hook()
        return self
    async def __aexit__(self,*args): pass
    async def json(self):
        if isinstance(self.body,Exception): raise self.body
        return self.body

class Session:
    def __init__(self,check=None,post=None):
        self.check=check or Response(body={"exists":False})
        self.result=post or Response(body={"success":True})
        self.gets=[];self.posts=[]
    def get(self,*a,**kw): self.gets.append(kw);return self.check
    def post(self,*a,**kw): self.posts.append(kw);return self.result

class Fixture:
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"giftcode.sqlite"
        with sqlite3.connect(self.path) as c:
            c.executescript("CREATE TABLE gift_codes(giftcode TEXT PRIMARY KEY,date TEXT,validation_status TEXT);INSERT INTO gift_codes VALUES('A','2026-12-29','validated'),('B','2026-12-29','validated'),('P','2026-12-29','pending'),('I','2026-12-29','invalid');")
        self.guard=DistributionGuard(self.path)
    def row(self,code):
        with sqlite3.connect(self.path) as c:
            return c.execute("SELECT status,reason,next_at FROM annaway_distribution_push WHERE giftcode=?",(code,)).fetchone()
    def validity(self,code):
        with sqlite3.connect(self.path) as c:return c.execute("SELECT validation_status FROM gift_codes WHERE giftcode=?",(code,)).fetchone()[0]

class StoreTests(Fixture,unittest.TestCase):
    def test_reservation_survives_restart(self):
        token,_=self.guard.reserve("A",now=100)
        new=DistributionGuard(self.path)
        self.assertIsNone(new.reserve("A",now=3699))
        self.assertTrue(new.still_valid("A",token,now=3699))
        other,_=new.reserve("A",now=3700)
        self.assertNotEqual(token,other)
        self.assertFalse(new.finish("A",token,"confirmed","published",now=3701))
        self.assertTrue(new.finish("A",other,"confirmed","remote_present",now=3701))
    def test_gate_survives_restart_and_expires(self):
        token,_=self.guard.reserve("A",now=100)
        other,_=self.guard.reserve("B",now=100)
        self.guard.finish("A",token,"deferred","rate_limit",7200,now=101)
        new=DistributionGuard(self.path)
        self.assertFalse(new.still_valid("B",other,now=102))
        self.assertIsNone(new.reserve("B",now=3699))
        self.assertEqual(summary(self.path,now=103)["pause"],7301)
        self.assertIsNotNone(new.reserve("B",now=7301))
    def test_summary_read_only_and_pending_untouched(self):
        self.assertIsNone(self.guard.reserve("P",now=100))
        self.assertIsNone(self.guard.reserve("I",now=100))
        new,_=self.guard.reserve("A",now=100)
        self.guard.finish("A",new,"deferred","check_uncertain",now=100)
        before=self.path.read_bytes()
        self.assertEqual(summary(self.path,now=200),{"pause":None,"waiting":1,"uncertain":0,"confirmed":0,"next":3700})
        self.assertEqual(before,self.path.read_bytes())
        self.assertEqual(self.validity("A"),"validated")
    def test_missing_table_read_only(self):
        path=Path(self.temp.name)/"old.sqlite"
        with sqlite3.connect(path) as c:c.execute("CREATE TABLE gift_codes(x)")
        self.assertIsNone(summary(path))

class PublicationTests(Fixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Load exact production methods without installing Discord or connecting.
        tree=ast.parse((ROOT/"cogs/gift_operationsapi.py").read_text())
        klass=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="GiftCodeAPI")
        ns=dict(globals())
        self.api=types.SimpleNamespace(distribution_guard=self.guard,api_url="https://example.invalid",
            logger=logging.getLogger("phase13-test"),_wait_for_rate_limit=AsyncMock())
        for name in ("_publish_distribution_code","add_giftcode"):
            node=next(n for n in klass.body if getattr(n,"name",None)==name)
            exec(compile(ast.Module(body=[node],type_ignores=[]),"production_catalogue_method","exec"),ns)
            setattr(self.api,name,types.MethodType(ns[name],self.api))
    async def publish(self,s,code="A"):
        return await self.api._publish_distribution_code(s,{},code)
    async def test_success_and_recent_confirmation_no_request(self):
        s=Session()
        self.assertTrue(await self.publish(s))
        self.assertEqual(len(s.posts),1)
        self.assertEqual(s.posts[0]["json"],{"code":"A","date":"29.12.2026"})
        self.assertFalse(await self.publish(s))
        self.assertEqual(len(s.gets),1)
        self.assertEqual(self.row("A")[:2],("confirmed","published"))
    async def test_remote_exists_no_post(self):
        s=Session(Response(body={"exists":True}))
        self.assertTrue(await self.publish(s))
        self.assertEqual(s.posts,[])
    async def test_failed_lookup_no_post(self):
        s=Session(Response(status=503,body={"exists":False}))
        self.assertFalse(await self.publish(s))
        self.assertEqual(s.posts,[])
        self.assertEqual(self.validity("A"),"validated")
    async def test_missing_boolean_and_error_no_post(self):
        for code,body in [("A",{"exists":0}),("B",{"exists":False,"error":"oops"})]:
            s=Session(Response(body=body))
            self.assertFalse(await self.publish(s,code));self.assertEqual(s.posts,[])
    async def test_external_rejection_not_game_invalid(self):
        s=Session(post=Response(400,{"error":"invalid"}))
        self.assertFalse(await self.publish(s));self.assertEqual(len(s.posts),1)
        self.assertEqual(self.validity("A"),"validated")
        self.assertEqual(self.row("A")[:2],("deferred","rejected"))
    async def test_http_409_is_uncertain_not_success(self):
        s=Session(post=Response(409,{"error":"conflict"}))
        self.assertFalse(await self.publish(s))
        self.assertEqual(self.row("A")[:2],("deferred","push_uncertain"))
    async def test_rate_limit_freezes_other_outbound_codes(self):
        s=Session(post=Response(429,{},{"Retry-After":"7200"}))
        self.assertFalse(await self.publish(s));self.assertGreaterEqual(self.row("A")[2],time.time()+7199)
        other=Session()
        self.api.distribution_guard=DistributionGuard(self.path)
        self.assertFalse(await self.publish(other,"B"));self.assertEqual(other.gets,[])
    async def test_local_status_changed_during_check(self):
        async def invalidate():
            with sqlite3.connect(self.path) as c:c.execute("UPDATE gift_codes SET validation_status='invalid' WHERE giftcode='A'")
        s=Session(Response(body={"exists":False},hook=invalidate))
        self.assertFalse(await self.publish(s));self.assertEqual(s.posts,[])
    async def test_pending_invalid_absent_never_request(self):
        s=Session()
        for code in ("P","I","Z"):self.assertFalse(await self.publish(s,code))
        self.assertEqual(s.gets,[])
    async def test_concurrent_reservation(self):
        entered=asyncio.Event();resume=asyncio.Event()
        async def wait():entered.set();await resume.wait()
        s=Session(Response(body={"exists":False},hook=wait))
        first=asyncio.create_task(self.publish(s));await entered.wait()
        self.assertFalse(await self.publish(s));resume.set();self.assertTrue(await first)
        self.assertEqual(len(s.posts),1)
    async def test_cancelled_post_rechecks_after_hold(self):
        entered=asyncio.Event()
        async def wait():entered.set();await asyncio.Event().wait()
        s=Session(post=Response(hook=wait))
        task=asyncio.create_task(self.publish(s));await entered.wait();task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertEqual(self.row("A")[0],"reserved")
        self.api.distribution_guard=DistributionGuard(self.path)
        other=Session(Response(body={"exists":True}))
        self.assertFalse(await self.publish(other));self.assertEqual(other.gets,[])
        # Advance test-only durable clock by expiring the lease.
        with sqlite3.connect(self.path) as c:c.execute("UPDATE annaway_distribution_push SET next_at=0")
        self.assertTrue(await self.publish(other));self.assertEqual(other.posts,[])
    async def test_bad_success_object_is_uncertain(self):
        s=Session(post=Response(body={"success":"true"}))
        self.assertFalse(await self.publish(s))
        self.assertEqual(self.row("A")[0],"deferred")

if __name__=="__main__":unittest.main()
