"""Late guild rebindings and page-scoped manual review on SQLite fixtures."""
import sqlite3
import sys
import unittest
from unittest.mock import patch

from test_phase2_members import interaction
import test_phase20_home_ui as home
import test_phase20_navigation as nav
import test_phase20_gift_actions as actions


class ScopeChecks(home.MonitorFixture, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = home.HomeUI.asyncSetUp
    open = home.HomeUI.open
    click = home.HomeUI.click
    item = home.HomeUI.item
    choose = nav.NavigationTests.choose
    modal = nav.NavigationTests.modal
    attest = actions.RoutedGiftTests.attest
    outcome = actions.RoutedGiftTests.outcome

    async def check_rebinding(self, method, action):
        self.enqueue(1,101,"TEST")
        panel = await self.click(await self.open(), "code", "TEST")
        store = sys.modules["cogs.ops_hub"].STORE
        original = getattr(store,method)
        def rebind(*args):
            result = original(*args)
            with sqlite3.connect("db/alliance.sqlite") as db:
                db.execute("UPDATE alliance_list SET discord_server_id=202 WHERE alliance_id=1")
            return result
        with patch.object(store,method,side_effect=rebind):
            refusal = await self.click(panel,action,i=interaction(role="admin"))
        self.assertTrue(refusal["ephemeral"])
        self.assertIn("管理範圍已變更",refusal["content"])
        self.assertNotIn("embed",refusal)
        self.assertNotIn("KOR",str(refusal))

    async def test_overview_no_access_after_rebinding(self):
        await self.check_rebinding("collect","refresh")

    async def test_jobs_no_access_after_rebinding(self):
        await self.check_rebinding("queue_snapshot","jobs")

    async def details(self, state=None):
        page = await self.click(await self.open(),"code","TEST")
        filtered = await self.choose(page,"filter","unknown")
        if state:
            filtered = await self.modal(filtered,"state","state",str(state))
        control = self.item(filtered,"alliance")
        control.values = ["1"]
        i = interaction(role="admin")
        await control.callback(i)
        return i.last

    async def test_manual_review_respects_selected_state(self):
        self.claim(301,1,4534,"OUTCOME_UNKNOWN")
        panel = await self.details(4534)
        self.assertIn("範圍",await self.attest(panel,303,"確認未領"))
        self.assertEqual(self.outcome(),"OUTCOME_UNKNOWN")
        self.assertIn("已標記已領",await self.attest(panel,301,"確認已領"))

    async def test_manual_review_rejects_moved_sending_and_wrong_state(self):
        self.claim(301,1,4534,"SENDING")
        self.claim(302,2,4534,"OUTCOME_UNKNOWN")
        self.claim(304,1,4534,"OUTCOME_UNKNOWN")
        before = home.HomeUI.database_bytes()
        panel = await self.details()
        self.assertEqual(panel["view"].reviewable, {(303,4531)})
        for fid in (301,302,304):
            self.assertIn("範圍",await self.attest(panel,fid,"確認未領"))
        self.assertEqual(before,home.HomeUI.database_bytes())

    async def test_only_sending_has_no_manual_action(self):
        self.claim(301,1,4534,"SENDING")
        panel = await self.details(4534)
        self.assertIn("請勿重送",str(panel["embed"].fields))
        self.assertFalse(any(c.custom_id.endswith(":reconcile") for c in panel["view"].children))

    async def test_manual_review_rechecks_state_after_render(self):
        panel = await self.details()
        with sqlite3.connect("db/users.sqlite") as db:
            db.execute("UPDATE users SET kid=4567 WHERE fid=303")
        with sqlite3.connect("db/giftcode.sqlite") as db:
            db.execute("UPDATE annaway_claims SET kid=4567 WHERE fid=303")
        self.assertIn("範圍",await self.attest(panel,303,"確認未領"))
        self.assertEqual(self.outcome(),"OUTCOME_UNKNOWN")

    async def test_manual_review_rejects_off_page_fid(self):
        for k in range(9):
            self.store.add(101,1,700+k,f"Later {k}",4534)
            self.claim(700+k,1,4534,"OUTCOME_UNKNOWN")
        first = await self.details()
        self.assertNotIn("FID 708",str(first["embed"].fields))
        self.assertIn("範圍",await self.attest(first,708,"確認未領"))
        next_page = await self.click(first,"dnext",i=interaction(role="admin"))
        self.assertIn("FID 708",str(next_page["embed"].fields))
        self.assertIn("不送出",await self.attest(next_page,708,"確認未領"))
