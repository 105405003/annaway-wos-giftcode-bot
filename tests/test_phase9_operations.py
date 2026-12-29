"""Offline operations-center coverage, scopes, read-only jobs and Discord navigation."""
import asyncio
import importlib.util
import sqlite3
import sys
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock

from test_phase2_members import fake_discord, interaction, load_hub, Select
from test_phase3_centers import DashboardFixture
from utils.ops_dashboard import OpsDashboardStore, filter_alliances
from utils.durable_redemption import QueueStore
from utils.member_management_v2 import RosterError

ROOT=Path(__file__).resolve().parents[1]


class OpsFixture(DashboardFixture):
    def setup_ops(self):
        self.setup_dashboard()
        self.store.add(101,2,501,"New ally",4534)
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("INSERT INTO user_giftcodes VALUES(501,'TEST','RECEIVED')")
        self.ops=OpsDashboardStore(self.gifts)
        self.queue=QueueStore()
        self.now=time.time()

    def enqueue(self,aid,guild,code="TEST",now=None):
        return self.queue.enqueue({"giftcode":code,"source":"test","operation_type":"recovery",
                                  "alliance_id":aid,"expected_guild":guild,"target_fids":[987654321]},
                                  now=self.now if now is None else now)


class OpsStoreTests(OpsFixture,unittest.TestCase):
    def setUp(self): self.setup_ops()
    def tearDown(self): self.cleanup_roster()

    def test_coverage_and_filters(self):
        d=self.ops.collect(101,code="TEST")
        self.assertEqual((d["total"],d["held"],d["complete"],d["auto"],d["new"],d["retry"],d["missing_unheld"],d["other"]),(7,2,1,1,2,1,1,1))
        for mode,expected in (("incomplete",{1}),("disabled",{2}),("complete",{2}),("all",{1,2})):
            self.assertEqual({r["aid"] for r in filter_alliances(d["rows"],mode)},expected)
        self.assertEqual(self.ops.collect(101,code="OLD")["validation"],"invalid")
        self.assertEqual(self.ops.collect(101,code="absent")["code"],"TEST")

    def test_state_scope_and_totals(self):
        d=self.ops.collect(101,code="TEST",state=4534)
        self.assertEqual((d["total"],d["held"],d["missing"],d["retry"],d["other"]),(4,2,0,1,1))
        d=self.ops.collect(101,code="TEST",state=4531)
        self.assertEqual((d["total"],d["held"],len(d["rows"])),(2,0,1))
        self.assertEqual(self.ops.collect(101,code="TEST",state=9999)["total"],0)
        with self.assertRaises(RosterError): self.ops.collect(101,state=0)

    def test_no_scope_leak_and_empty_not_complete(self):
        d=self.ops.collect(101,{2},code="TEST")
        self.assertEqual((d["total"],d["held"]),(1,1))
        self.assertEqual([r["aid"] for r in d["rows"]],[2])
        self.assertEqual(self.ops.collect(101,{3})["codes"],[])
        self.assertEqual(self.ops.collect(101,set())["codes"],[])
        with sqlite3.connect("db/users.sqlite") as c:
            c.execute("DELETE FROM users WHERE fid=501")
        self.assertFalse(self.ops.collect(101,{2},code="TEST")["rows"][0]["complete"])

    def test_no_codes_state_and_unknown_queue(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("DELETE FROM gift_codes")
            c.execute("DROP TABLE annaway_jobs")
        d=self.ops.collect(101,state=4534)
        self.assertIsNone(d["code"])
        self.assertEqual(d["total"],4)
        self.assertFalse(d["queue"]["available"])
        self.assertIsNone(d["rows"][0]["queued"])

    def test_queue_durable_scope_and_history(self):
        a=self.enqueue(1,101); self.enqueue(2,101)
        self.enqueue(3,202);self.enqueue(None,None)
        old=self.enqueue(1,101,"OLD",now=self.now-90000)
        self.queue.start(old,now=self.now-90000);self.queue.finish(old,"review_required",now=self.now-90000)
        recent=self.enqueue(1,101,"WAIT")
        self.queue.start(recent,now=self.now);self.queue.finish(recent,"review_required",now=self.now)
        self.queue.start(a,now=self.now)
        q=self.ops.queue_snapshot(101,{1},now=self.now)
        self.assertEqual(dict(q["counts"]),{"running":1,"attention":1})
        self.assertEqual([x["id"] for x in q["jobs"]],[a,recent])
        self.assertNotIn("987654321",str(q))
        self.assertEqual(dict(self.ops.queue_snapshot(101,None,"TEST",self.now)["counts"]),{"running":1,"queued":1})
        self.assertEqual(self.ops.queue_snapshot(101,{3})["jobs"],[])
        d=self.ops.collect(101,code="TEST",state=4531)
        self.assertEqual(dict(d["queue"]["counts"]),{"running":1})

    def test_durable_malformed_kept_in_all_codes(self):
        jid=self.enqueue(1,101)
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("UPDATE annaway_jobs SET payload='not json' WHERE id=?",(jid,))
        q=self.ops.queue_snapshot(101,{1})
        self.assertEqual(q["unreadable"],1)
        self.assertEqual(q["counts"]["queued"],1)
        self.assertIsNone(q["jobs"][0]["code"])
        self.assertEqual(self.ops.queue_snapshot(101,{1},"TEST")["jobs"],[])

    def test_read_only_checks(self):
        self.enqueue(1,101)
        before={p.name:p.read_bytes() for p in Path("db").glob("*.sqlite")}
        self.ops.collect(101);self.ops.queue_snapshot(101);self.ops.collect(101,state=4534)
        self.assertEqual(before,{p.name:p.read_bytes() for p in Path("db").glob("*.sqlite")})


class OpsUITests(OpsFixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_ops()
        self.hub=load_hub()
        d=fake_discord()
        permissions=types.SimpleNamespace(has_admin_role=lambda u:u.role=="admin")
        gs=importlib.util.spec_from_file_location("cogs.gift_hub",ROOT/"cogs/gift_hub.py")
        self.gift=importlib.util.module_from_spec(gs)
        with patch.dict(sys.modules,{"discord":d,"utils.permissions":permissions,"cogs.member_hub":self.hub}):
            gs.loader.exec_module(self.gift)
        spec=importlib.util.spec_from_file_location("cogs.ops_hub",ROOT/"cogs/ops_hub.py")
        self.ui=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{"discord":d,"cogs.gift_hub":self.gift,"cogs.member_hub":self.hub}):
            spec.loader.exec_module(self.ui)
        self.cog=types.SimpleNamespace(validation_queue_lock=asyncio.Lock(),validation_queue=[],active_queue_item=None,add_to_validation_queue=AsyncMock())
        self.session=self.ui.OpsSession(self.cog,interaction())

    async def asyncTearDown(self): self.cleanup_roster()

    async def test_render_and_navigation_durable(self):
        self.enqueue(1,101)
        i=interaction();await self.session.show(i)
        self.assertIn("聯盟營運總覽",i.last["embed"].title)
        self.assertIn("已領 2/7",str(i.last["embed"].fields))
        self.assertIn("等待 1",str(i.last["embed"].fields))
        j=interaction();await i.last["view"].action(j,"alliance","1")
        self.assertIn("KOR",j.last["embed"].title)
        self.assertIn("1 等待",j.last["embed"].description)
        self.cog.add_to_validation_queue.assert_not_awaited()

    async def test_filters_state_and_jobs(self):
        self.enqueue(1,101)
        i=interaction();await self.session.show(i)
        j=interaction();await i.last["view"].action(j,"filter","complete")
        self.assertIn("ICE",str(j.last["embed"].fields))
        self.assertNotIn("KOR",str(j.last["embed"].fields))
        k=interaction();await j.last["view"].action(k,"state")
        k.modal.state.value="#4534"
        x=interaction();await k.modal.on_submit(x)
        self.assertIn("#4534",x.last["embed"].description)
        y=interaction();await x.last["view"].action(y,"jobs")
        self.assertIn("任務中心",y.last["embed"].title)
        self.assertIn("KOR",str(y.last["embed"].fields))
        self.assertNotIn("987654321",str(y.last["embed"].fields))
        z=interaction();await y.last["view"].action(z,"job_filter","attention")
        self.assertIn("沒有符合",str(z.last["embed"].fields))
        self.cog.add_to_validation_queue.assert_not_awaited()

    async def test_permission_recheck_scalar_scope(self):
        i=interaction();await self.session.show(i)
        with sqlite3.connect("db/settings.sqlite") as c:c.execute("INSERT INTO adminserver VALUES(7,2)")
        j=interaction();await i.last["view"].action(j,"alliance","1")
        self.assertIn("無法存取",j.last["content"])
        k=interaction();await i.last["view"].action(k,"refresh")
        self.assertNotIn("KOR",str(k.last["embed"].fields))
        cross=interaction(guild=202);await k.last["view"].action(cross,"refresh")
        self.assertIn("原本",cross.last["content"])

    async def test_pagination_14_alliances_many_codes(self):
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.executemany("INSERT INTO alliance_list VALUES(?,?,101)",[(aid,f"Alliance {aid:02d}") for aid in range(4,16)])
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.executemany("INSERT INTO gift_codes VALUES(?,?,'validated')",[(f"CODE{i}",'2026-12-28') for i in range(25)])
        i=interaction();await self.session.show(i)
        self.assertIn("聯盟 14 個",i.last["embed"].description)
        self.assertIn("聯盟 1/3 頁",i.last["embed"].footer["text"])
        j=interaction();await i.last["view"].action(j,"next")
        self.assertIn("聯盟 2/3 頁",j.last["embed"].footer["text"])
        k=interaction();await j.last["view"].action(k,"cnext")
        self.assertIn("碼庫 2/2 頁",k.last["embed"].footer["text"])
        for item in k.last["view"].children:
            if isinstance(item,Select):
                self.assertLessEqual(len(item.options),25)

    async def test_invalid_code_option_and_no_access(self):
        with sqlite3.connect("db/settings.sqlite") as c:c.execute("INSERT INTO adminserver VALUES(7,3)")
        i=interaction();await self.session.show(i)
        self.assertNotIn("TEST",str(i.last["embed"].fields))
        j=interaction();await i.last["view"].action(j,"code","TEST")
        self.assertIn("不存在",j.last["content"])

if __name__=="__main__":unittest.main()
