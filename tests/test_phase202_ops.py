"""20.2 single-code scope, work queues and private member drilldowns."""
import sqlite3
import unittest

import test_phase20_home_ui as home
import test_phase20_navigation as navigation
from test_phase2_members import interaction


class CodeProgress(home.MonitorFixture, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = home.HomeUI.asyncSetUp
    open = home.HomeUI.open
    click = home.HomeUI.click
    item = home.HomeUI.item
    choose = navigation.NavigationTests.choose
    modal = navigation.NavigationTests.modal
    check_limits = navigation.NavigationTests.check_limits

    async def test_precise_member_routes_and_return_without_writes(self):
        before = home.HomeUI.database_bytes()
        page = await self.click(await self.open(), "code", "TEST")
        for category, fid in (("retry",301), ("unknown",303), ("missing_unheld",101), ("new",304)):
            with self.subTest(category=category):
                page = await self.choose(page, "filter", category)
                self.assertEqual([o.value for o in self.item(page, "alliance").options], ["1"])
                result = await self.choose(page, "alliance", "1")
                body = str(result["embed"].fields)
                self.assertIn(f"FID {fid}",body)
                self.assertEqual(body.count("FID "),1)
                self.assertTrue(result["ephemeral"])
                self.check_limits(result)
                page = await self.click(result,"resume")
                self.assertEqual(page["view"].session.filter, category)
                self.check_limits(page)
        self.assertEqual(before,home.HomeUI.database_bytes())

    async def test_do_not_double_count_or_retry_unconfirmed(self):
        self.claim(301,1,4534,"SENDING")
        page = await self.click(await self.open(), "code", "TEST")
        field = page["embed"].fields[0]["value"]
        self.assertIn("送出中或結果不明 2",field)
        self.assertIn("其他待確認 1",field)
        self.assertIn("請勿重送",field)
        self.assertNotIn("暫時失敗",field)
        retry = await self.choose(page, "filter", "retry")
        self.assertFalse(any(c.custom_id.endswith(":alliance") for c in retry["view"].children))
        active = await self.choose(retry,"filter","unknown")
        state = await self.modal(active,"state","state","#4534")
        details = await self.choose(state,"alliance","1")
        self.assertIn("FID 301",str(details["embed"].fields))
        self.assertNotIn("FID 303",str(details["embed"].fields))

    async def test_no_matches_reset_and_unknown_selection(self):
        page = await self.click(await self.open(),"gifts")
        empty = await self.modal(page,"state","state","9999")
        self.assertIn("重設篩選",str(empty["embed"].fields))
        restored = await self.choose(empty,"filter","reset")
        self.assertIsNone(restored["view"].session.state)
        self.assertEqual(restored["view"].session.filter,"all")
        control = self.item(restored,"alliance")
        control.values = ["3"]
        i = interaction()
        await control.callback(i)
        self.assertIn("已失效",i.last["content"])
        self.assertTrue(i.last["ephemeral"])

    async def test_no_scope_after_revocation(self):
        page = await self.click(await self.open(),"code","TEST")
        page = await self.choose(page, "filter","unknown")
        with sqlite3.connect("db/settings.sqlite") as conn:
            conn.execute("INSERT INTO adminserver VALUES(7,2)")
        denial = await self.choose(page,"alliance","1")
        self.assertNotIn("embed",denial)
        self.assertNotIn("FID",str(denial))
        self.assertTrue(denial["ephemeral"])

    async def test_jobs_default_to_current_code_and_support_queued_running(self):
        one = self.enqueue(1,101,"TEST")
        self.queue.start(one)
        self.enqueue(2,101,"OTHER_JOB")
        before = home.HomeUI.database_bytes()
        page = await self.click(await self.open(),"code","TEST")
        jobs = await self.click(page,"jobs")
        self.assertIn("TEST",str(jobs["embed"].fields))
        self.assertNotIn("OTHER_JOB",str(jobs["embed"].fields))
        both = await self.click(jobs,"job_code")
        self.assertIn("OTHER_JOB",str(both["embed"].fields))
        queued = await self.choose(both,"job_filter","queued")
        self.assertNotIn("TEST",str(queued["embed"].fields))
        running = await self.choose(queued,"job_filter","running")
        self.assertIn("TEST",str(running["embed"].fields))
        self.assertNotIn("OTHER_JOB",str(running["embed"].fields))
        for p in (page, jobs, both, queued, running):
            self.check_limits(p)
        self.assertEqual(before,home.HomeUI.database_bytes())

    async def test_home_jobs_and_overview_follow_home_language(self):
        self.enqueue(1,101,"TEST")
        self.enqueue(2,101,"OTHER_JOB")
        top = await self.click(await self.open(),"language")
        jobs = await self.click(top,"jobs")
        self.assertIn("All codes",jobs["embed"].description)
        self.assertIn("OTHER_JOB",str(jobs["embed"].fields))
        self.assertIn("TEST",str(jobs["embed"].fields))
        page = await self.click(jobs,"overview")
        for panel in (jobs,page):
            self.check_limits(panel)
            embed=panel["embed"]
            self.assertNotRegex(str((embed.title,embed.description,embed.fields,embed.footer)),r"[\u4e00-\u9fff]")
        self.assertEqual((await self.click(page,"resume"))["embed"].title,"Operations home")

    async def test_unavailable_queue_has_no_false_zero_badges(self):
        with sqlite3.connect("db/giftcode.sqlite") as db:
            db.execute("DROP TABLE annaway_jobs")
        jobs = await self.click(await self.open(),"jobs")
        self.assertIn("無法讀取",jobs["embed"].description)
        self.assertTrue(all(" · 0" not in opt.label for opt in self.item(jobs,"job_filter").options))

    async def test_multi_page_limits_and_external_code_lands_on_correct_page(self):
        with sqlite3.connect("db/giftcode.sqlite") as db:
            db.executemany("INSERT INTO gift_codes VALUES(?,?,'pending')",
                           [(f"RECENT{i}","2027-01-01") for i in range(23)])
        with sqlite3.connect("db/alliance.sqlite") as db:
            db.executemany("INSERT INTO alliance_list VALUES(?,?,101)",
                           [(aid,"C"*120) for aid in range(4,20)])
        page = await self.click(await self.open(),"code","TEST")
        self.assertTrue(any(o.default and o.value=="TEST" for o in self.item(page,"code").options))
        self.assertEqual(page["view"].session.code_page,1)
        self.check_limits(page)
        first = await self.click(page,"cprev")
        self.assertEqual(first["view"].session.code_page,0)
        self.check_limits(first)
        empty = await self.choose(first,"filter","empty")
        self.check_limits(empty)
        self.assertNotIn("ICE",str(empty["embed"].fields))
