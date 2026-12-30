"""Production paths, private interactions, temporary databases. No live bot calls."""
import sqlite3
import unittest
from unittest.mock import patch, AsyncMock

import test_phase20_home_ui as fixtures
import test_phase20_navigation as navigation
from test_phase2_members import interaction
from utils.gift_dashboard import record_attempt
from utils.operations_home import OperationsHomeStore


class Home202(fixtures.MonitorFixture, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.HomeUI.asyncSetUp
    item = fixtures.HomeUI.item
    click = fixtures.HomeUI.click
    open = fixtures.HomeUI.open
    choose = navigation.NavigationTests.choose
    limits = navigation.NavigationTests.check_limits

    def single_request(self):
        with sqlite3.connect("db/users.sqlite") as c:
            c.executescript("UPDATE users SET kid=4534 WHERE kid IS NULL; DELETE FROM member_move_requests;")
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("DELETE FROM annaway_claims")

    async def select_player(self):
        home = await self.open()
        review = await self.click(home, "task", "players")
        rid = self.players.requests(101,44)[0]["id"]
        return await self.choose(review, "select", str(rid))

    async def test_home_one_tap_and_english_roundtrip(self):
        self.single_request()
        home = await self.open()
        self.limits(home)
        self.assertEqual(home["view"].shortcut, "players")
        self.assertIn("審核玩家身分",self.item(home,"quick").label)
        self.assertFalse(any(x.custom_id.endswith(":task") for x in home["view"].children))
        en = await self.click(home,"language")
        review = await self.click(en,"quick")
        self.assertEqual(review["embed"].title,"Identity reviews")
        self.assertFalse(any(x.custom_id.endswith((":prev",":next",":reject")) for x in review["view"].children))
        self.assertIn("Operations home",(await self.click(review,"resume"))["embed"].title)

    async def test_old_shortcut_does_not_open_replacement(self):
        self.single_request()
        home = await self.open()
        rid = self.players.requests(101,44)[0]["id"]
        self.players.review(101,rid,99,{1},approve=False)
        self.claim(303,1,4531,"OUTCOME_UNKNOWN")
        newer = await self.click(home,"quick")
        self.assertIn("已處理",newer["embed"].description)
        self.assertEqual(newer["view"].shortcut,"unknown")
        self.assertNotIn("Private player",str(newer["embed"].fields))
        self.assertFalse(await home["view"].interaction_check(interaction()))

    async def test_old_shortcut_unavailable_is_not_resolved(self):
        self.single_request()
        home = await self.open()
        with sqlite3.connect("db/users.sqlite") as c:
            c.execute("DROP TABLE annaway_player_requests")
        panel = await self.click(home,"quick")
        self.assertIn("無法讀取",panel["embed"].description)
        self.assertNotIn("已處理",panel["embed"].description)

    async def test_home_and_detail_agree_scoped_distinct_no_attempt_data(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            record_attempt(c,301,"TEST",2,9999,"RECEIVED")
            c.executemany("INSERT INTO user_giftcodes VALUES(?,?,?)",
                          [(100,"TEST","SUCCESS"),(200,"TEST","RECEIVED"),(101,"TEST","SAME TYPE EXCHANGE")])
        self.claim(100,1,4534,"RECEIVED")
        self.claim(302,1,4534,"SENDING")
        store = OperationsHomeStore()
        for scope, held in [(None,4),({1},3),({2},1)]:
            info = store.collect(101,scope)
            self.assertEqual(info["coverage"], {"TEST":held})
            self.assertEqual(info["coverage"]["TEST"],store.ops.collect(101,scope,"TEST")["held"])
        home = await self.open()
        self.assertIn("4/7",str(home["embed"].fields))
        self.assertIn("4/7",self.item(home,"code").options[0].description)
        self.assertIn("2026-12-29",self.item(home,"code").options[0].description)
        self.assertNotIn("Private player",str(home["embed"].fields))

    async def test_multi_batch_coverage_without_n_plus_one(self):
        with sqlite3.connect("db/users.sqlite") as c:
            c.executemany("INSERT INTO users(fid,alliance,kid) VALUES(?,'1',4534)",[(n,) for n in range(2000,2601)])
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.executemany("INSERT INTO user_giftcodes VALUES(?,'TEST','SUCCESS')",[(n,) for n in range(2000,2601)])
            c.execute("INSERT INTO gift_codes VALUES('ZERO','2026-12-30','validated')")
        d=OperationsHomeStore().collect(101,{1})
        self.assertEqual(d["coverage"],{"TEST":602,"ZERO":0})
        self.assertEqual(d["members"],607)

    async def test_failure_reading_holders_keeps_catalogue_without_false_zero(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("DROP TABLE user_giftcodes")
        panel = await self.open()
        self.assertIn("進度無法讀取",str(panel["embed"].fields))
        self.assertNotIn("0/7",str(panel["embed"].fields))
        self.assertEqual(self.item(panel,"code").options[0].label,"TEST")

    async def test_old_running_jobs_shortcut_excludes_queued(self):
        jid = self.enqueue(1,101,"LONG_RUN",self.now-7450)
        self.queue.start(jid,now=self.now-7400)
        self.enqueue(1,101,"NOT_STARTED")
        result = await self.click(await self.open(),"task","running")
        self.assertIn("LONG_RUN",str(result["embed"].fields))
        self.assertNotIn("NOT_STARTED",str(result["embed"].fields))

    async def test_rejection_cancel_confirmation_and_stale_control(self):
        selected = await self.select_player()
        unarmed = interaction()
        await selected["view"].action(unarmed,"confirm_reject")
        self.assertTrue(unarmed.last["ephemeral"])
        confirmation = await self.click(selected,"reject")
        self.assertIn("900",str(confirmation["embed"].fields))
        self.assertNotIn("approve", [c.custom_id.split(":")[-1] for c in confirmation["view"].children])
        kept = await self.click(confirmation,"keep")
        self.assertIn("取消拒絕",kept["embed"].description)
        self.assertFalse(await confirmation["view"].interaction_check(interaction()))
        await self.item(confirmation,"confirm_reject").callback(interaction())
        self.assertEqual(self.players.requests(101,44)[0]["status"],"pending")

    async def test_revoke_before_final_rejection_keeps_pending(self):
        confirm = await self.click(await self.select_player(),"reject")
        with sqlite3.connect("db/settings.sqlite") as c:
            c.execute("INSERT INTO adminserver VALUES(7,2)")
        i = interaction()
        await self.item(confirm,"confirm_reject").callback(i)
        self.assertTrue(i.last["ephemeral"])
        self.assertEqual(self.players.requests(101,44)[0]["status"],"pending")

    async def test_failed_render_keeps_original_page_language(self):
        panel=await self.open()
        with patch.object(self.ui,"render_private",AsyncMock(side_effect=RuntimeError("offline"))):
            with self.assertRaises(RuntimeError):
                await self.click(panel,"language")
        refreshed=await self.click(panel,"refresh")
        self.assertEqual(refreshed["embed"].title,"營運首頁")
