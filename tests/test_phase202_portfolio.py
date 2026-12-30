"""Local regression tests for mobile workbench filters, scopes and safety."""
import sqlite3
import unittest
from unittest.mock import patch
from pathlib import Path

import test_phase16_18_portfolio as fixtures
import test_phase20_navigation as nav
from test_phase2_members import interaction


class Workbench(fixtures.PortfolioFixture, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.PortfolioUI.asyncSetUp
    asyncTearDown = fixtures.PortfolioUI.asyncTearDown
    i = fixtures.PortfolioUI.i
    item = nav.NavigationTests.item
    click = nav.NavigationTests.click
    check_limits = nav.NavigationTests.check_limits

    async def panel(self):
        i = self.i()
        await self.session.show(i)
        self.check_limits(i.last)
        return i.last

    async def press(self, panel, action, value=None):
        return await self.click(panel, action, value, i=self.i())

    async def test_safety_shortcut_and_stale_recommendation(self):
        panel = await self.panel()
        option = self.item(panel, "code").options[0]
        self.assertIn("結果不明 1", option.description)
        review = await self.press(panel, "urgent")
        self.assertEqual(self.session.filter, "critical")
        self.assertIn("優先安全檢查", review["embed"].description)
        item = self.item(review, "issue")
        issue = review["view"].values[item.options[0].value]
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("DELETE FROM annaway_claims WHERE fid=303")
        changed = await self.press(review, "issue", issue)
        self.assertIn("建議已變更", changed["embed"].description)
        self.assertFalse(any(c.custom_id.endswith(":issue") for c in changed["view"].children))
        self.cog.add_to_validation_queue.assert_not_awaited()

    async def test_missing_people_independent_of_page_and_prior_success(self):
        self.add_codes()
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("INSERT INTO user_giftcodes VALUES(101,'NEXT','SUCCESS')")
        for page in (0, 1):
            d = self.ui.workbench_snapshot(101, {1}, page, None)
            self.assertEqual(d["missing_states"], 1)
            self.assertEqual(d["rows"][0]["missing_people"], 1)
            self.assertGreater(d["rows"][0]["missing"], 1)
            self.assertEqual([r["count"] for r in d["issues"] if r["kind"] == "missing_state"], [1])
        self.assertEqual(self.ui.workbench_snapshot(101, {2}, 0, None)["missing_states"], 0)
        self.assertEqual(self.ui.workbench_snapshot(101, None, 0, 4534)["missing_states"], 0)
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("DELETE FROM gift_codes")
        d = self.ui.workbench_snapshot(101, {1}, 0, None)
        self.assertEqual(d["missing_states"], 1)
        self.assertFalse(self.ui.alliance_groups(d["rows"])["complete"])

    async def test_filters_empty_and_read_only(self):
        def snapshot():
            return {p:p.read_bytes() for p in Path("db").glob("*.sqlite")}
        before = snapshot()
        result = await self.press(await self.panel(), "alliances")
        for group, expected in (("unknown",[1]),("incomplete",[1]),("complete",[2]),
                                ("missing",[1]),("empty",[]),("all",[1,2])):
            result = await self.press(result,"group",group)
            self.check_limits(result)
            selected = [v for k,v in result["view"].values.items() if k.startswith("alliance:")]
            self.assertEqual(selected,expected)
            self.assertEqual(sum(o.default for o in self.item(result,"group").options),1)
            if not expected:
                self.assertIn("沒有符合的聯盟",str(result["embed"].fields))
            self.assertFalse(any(c.custom_id.endswith((":next",":cnext",":clear")) for c in result["view"].children))
        self.assertEqual(snapshot(),before)

    async def test_error_does_not_invalidate_previous_view_or_change_scope(self):
        result = await self.panel()
        with patch.object(self.portfolio,"collect",side_effect=sqlite3.OperationalError("private")):
            denied = await self.press(result,"language")
        self.assertNotIn("private", denied["content"])
        self.assertEqual(self.session.lang,"zh")
        updated = await self.press(result,"refresh")
        self.assertIn("跨聯盟",updated["embed"].title)
        await updated["view"].action(i:=self.i(),"state")
        i.modal.state.value = "#"
        await i.modal.on_submit(j:=self.i())
        self.assertIn("州別無效",j.last["content"])

    async def test_revoked_code_cannot_be_opened_and_collisions_are_distinct(self):
        codes = ["X"*80+"A", "X"*80+"B"]
        with sqlite3.connect("db/giftcode.sqlite") as db:
            db.executemany("INSERT INTO gift_codes VALUES(?,'2026-12-31','validated')",[(c,) for c in codes])
        work = await self.panel()
        opts = self.item(work,"code").options
        self.assertNotEqual(opts[0].label, opts[1].label)
        self.assertTrue(opts[0].label.endswith("A"))
        with sqlite3.connect("db/giftcode.sqlite") as db:
            db.execute("UPDATE gift_codes SET validation_status='invalid' WHERE giftcode=?",(codes[0],))
        rejected = await self.press(work,"code",codes[0])
        self.assertIn("驗證狀態已變更",rejected["content"])
        self.cog.add_to_validation_queue.assert_not_awaited()


class WorkbenchRoutes(nav.home_tests.MonitorFixture, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = nav.NavigationTests.asyncSetUp
    open = nav.NavigationTests.open
    item = nav.NavigationTests.item
    click = nav.NavigationTests.click
    modal = nav.NavigationTests.modal
    check_limits = nav.NavigationTests.check_limits

    async def test_filter_survives_return_both_page_axes_and_language(self):
        with sqlite3.connect("db/giftcode.sqlite") as db:
            db.executemany("INSERT INTO gift_codes VALUES(?,'2026-12-31','validated')",
                           [(f"C{n}",) for n in range(8)])
        with sqlite3.connect("db/alliance.sqlite") as db:
            db.executemany("INSERT INTO alliance_list VALUES(?,?,101)",
                           [(10+n, f"Empty{n}") for n in range(10)])
        panel = await self.click(await self.open(),"portfolio")
        panel = await self.click(panel,"alliances")
        panel = await self.click(panel,"group","empty")
        panel = await self.modal(panel,"state","state","#4534")
        panel = await self.click(panel,"language")
        self.assertEqual(self.item(panel,"resume").label,"Back to home")
        panel = await self.click(panel,"cnext")
        panel = await self.click(panel,"next")
        self.check_limits(panel)
        self.assertIn("No members in scope",panel["embed"].description)
        self.assertIn("Opens all states",self.item(panel,"alliance").options[0].description)
        monitor = await self.click(panel,"monitor")
        back = await self.click(monitor,"resume")
        self.assertEqual(back["embed"].fields,panel["embed"].fields)
        self.assertEqual(back["view"].s.alliance_filter,"empty")
        self.assertEqual((back["view"].s.code_page,back["view"].s.page),(1,1))
