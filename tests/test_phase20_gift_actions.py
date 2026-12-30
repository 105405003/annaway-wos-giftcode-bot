"""Follow routed operations callbacks on synthetic data. No live network."""
import asyncio
from types import SimpleNamespace
import sys
import sqlite3
import unittest
from unittest.mock import AsyncMock
import test_phase20_home_ui as fixtures
import test_phase20_navigation as routes
from test_phase2_members import interaction
from test_phase4_health import FakeTextChannel, Item
from utils.progress_reports import ProgressStore


class RoutedGiftTests(fixtures.MonitorFixture, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.HomeUI.asyncSetUp
    item = fixtures.HomeUI.item
    click = fixtures.HomeUI.click
    open = fixtures.HomeUI.open
    choose = routes.NavigationTests.choose
    modal = routes.NavigationTests.modal
    check_limits = routes.NavigationTests.check_limits

    async def gift(self):
        ops = await self.click(await self.open(), "code", "TEST")
        return await self.choose(ops, "alliance", "1")

    async def admin(self, panel, action):
        return await self.click(panel, action, i=interaction(role="admin"))

    async def unknown(self):
        listing = await self.click(await self.open(), "task", "unknown")
        return await self.click(listing, "target", (1,"TEST"), i=interaction(role="admin"))

    async def attest(self, panel, fid, answer, role="admin"):
        i = interaction(role="admin")
        await self.item(panel,"reconcile").callback(i)
        i.modal.fid.value, i.modal.result.value = str(fid), answer
        reply = interaction(role=role)
        await i.modal.on_submit(reply)
        self.assertTrue(reply.last["ephemeral"])
        return reply.last["content"]

    def outcome(self):
        with sqlite3.connect("db/giftcode.sqlite") as db:
            return db.execute("SELECT status FROM annaway_claims WHERE fid=303 AND giftcode='TEST'").fetchone()[0]

    async def test_attestation_rejects_wrong_person_invalid_text_and_demotion(self):
        panel = await self.unknown()
        self.assertIn("範圍", await self.attest(panel,200,"確認已領"))
        self.assertIn("確認文字", await self.attest(panel,303,"可以"))
        self.assertIn("權限", await self.attest(panel,303,"確認已領","manager"))
        self.assertEqual(self.outcome(), "OUTCOME_UNKNOWN")
        self.assertIn("已標記已領", await self.attest(panel,303,"確認已領"))
        self.assertIn("範圍", await self.attest(panel,303,"確認未領"))
        self.assertEqual(self.outcome(),"RECEIVED")
        with sqlite3.connect("db/giftcode.sqlite") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM annaway_claim_review").fetchone()[0], 1)
        listing = await self.click(panel,"resume")
        self.assertIn("沒有待處理",listing["embed"].description)
        home = await self.click(listing,"home")
        self.assertNotIn("unknown",home["view"].values.values())

    async def test_nonreceipt_only_unblocks_without_sending(self):
        self.assertIn("不送出",await self.attest(await self.unknown(),303,"確認未領"))
        self.assertEqual(self.outcome(),"TIMEOUT_RETRY")
        self.assertIn(303,self.gifts.eligible(101,1,"TEST","retry"))
        self.cog.add_to_validation_queue.assert_not_awaited()

    async def test_archive_or_move_between_display_and_review_cannot_be_reconciled(self):
        panel = await self.unknown()
        with sqlite3.connect("db/giftcode.sqlite") as db:
            db.execute("DELETE FROM gift_codes WHERE giftcode='TEST'")
        self.assertIn("範圍",await self.attest(panel,303,"確認未領"))
        panel = await self.admin(panel,"detail_refresh")
        self.assertNotIn("reconcile",[c.custom_id.split(":")[-1] for c in panel["view"].children])
        self.assertEqual(self.outcome(),"OUTCOME_UNKNOWN")

    async def test_cancel_then_double_confirm_only_queues_valid_targets_once(self):
        gift = await self.gift()
        confirm = await self.click(gift,"new")
        self.assertEqual(confirm["view"].fids,{304})
        restored = await self.click(confirm,"home")
        self.assertIn("已取消",restored["embed"].description)
        self.assertFalse(await confirm["view"].interaction_check(interaction()))
        retry = await self.click(restored,"retry")
        self.assertEqual(retry["view"].fids,{301})
        queue = self.cog.add_to_validation_queue = AsyncMock(return_value=True)
        callback = self.item(retry,"confirm").callback
        actors = interaction(),interaction()
        await asyncio.gather(*(callback(i) for i in actors))
        queue.assert_awaited_once()
        self.assertEqual(queue.await_args.kwargs["target_fids"],{301})
        self.assertEqual(queue.await_args.kwargs["expected_guild"],101)
        self.assertEqual(queue.await_args.kwargs["alliance_id"],1)
        done = next(i.last for i in actors if "embed" in i.last)
        self.assertIn("已加入佇列",done["embed"].description)
        await self.click(done,"resume")

    async def test_confirmation_denied_after_role_scope_change(self):
        panel = await self.click(await self.gift(),"new")
        with sqlite3.connect("db/settings.sqlite") as db:
            db.execute("INSERT INTO adminserver VALUES (7,2)")
        i = interaction()
        await self.item(panel,"confirm").callback(i)
        self.assertTrue(i.last["ephemeral"])
        self.assertNotIn("embed",i.last)
        self.cog.add_to_validation_queue.assert_not_awaited()

    async def test_notification_modes_and_confirmed_disable(self):
        store = ProgressStore(self.gifts)
        store.ensure()
        panel = await self.admin(await self.gift(),"settings")
        for mode in ("individual", "shared"):
            panel = await self.admin(panel,"notify_"+mode)
            self.assertEqual(store.mode(101,1),mode)
        ask = await self.admin(panel,"disable")
        panel = await self.admin(ask,"cancel")
        self.assertTrue(self.gifts.overview(101,1)["auto"])
        ask = await self.admin(panel,"disable")
        panel = await self.admin(ask,"disable_confirm")
        self.assertFalse(self.gifts.overview(101,1)["auto"])
        self.assertFalse(await ask["view"].interaction_check(interaction(role="admin")))
        await self.click(await self.click(panel,"home"),"resume")

    async def health(self):
        self.cog.validation_queue_lock = asyncio.Lock()
        self.cog.validation_queue = []
        with sqlite3.connect("db/alliance.sqlite") as db:
            db.executescript("CREATE TABLE alliancesettings(alliance_id INTEGER PRIMARY KEY,channel_id INTEGER,interval INTEGER);"
                             "INSERT INTO alliancesettings VALUES(1,11,30)")
        d = sys.modules["discord"]
        d.TextChannel, d.ChannelType, d.ui.ChannelSelect = FakeTextChannel, SimpleNamespace(text=0), Item
        return await self.choose(await self.click(await self.open(),"health"),"alliance","1")

    async def test_scoped_health_tabs_report_and_return_routes(self):
        health = await self.health()
        health = await self.modal(health,"state","state","#4534")
        for action in ("tab_overview","tab_results","tab_runtime","tab_channels"):
            health = await self.click(health,action)
            self.assertIn("#4534",health["embed"].description)
            self.check_limits(health)
        report = await self.click(health,"report")
        self.assertIn("未送出遊戲兌換請求",report["content"])
        for action in ("members","gifts","ops","monitor"):
            panel = await self.click(health,action)
            self.check_limits(panel)
            if action=="members":
                self.assertEqual(panel["view"].session.query,"#4534")
            if action=="ops":
                self.assertEqual(panel["view"].session.state,4534)
            health = await self.click(panel,"resume")
            self.assertIn("#4534",health["embed"].description)
            self.assertEqual(health["view"].session.tab,"channels")
        health = await self.click(health,"clear_state")
        self.assertIn("全部州別",health["embed"].description)
        self.assertEqual((await self.click(health,"resume"))["embed"].title,"營運首頁")

    async def test_old_channel_save_cannot_apply_new_selection(self):
        async def select(panel, cid):
            menu = next(c for c in panel["view"].children if c.row==0)
            menu.values = [self.bot.get_channel(cid)]
            i = interaction(role="admin")
            await menu.callback(i)
            return i.last
        page = await self.admin(await self.health(),"tab_channels")
        config = await self.admin(page,"progress_config")
        old = await select(config,11)
        save = self.item(old,"save")
        new = await select(old,10)
        self.assertFalse(await old["view"].interaction_check(interaction(role="admin")))
        await save.callback(interaction(role="admin"))
        def current():
            with sqlite3.connect("db/alliance.sqlite") as db:
                return db.execute("SELECT channel_id FROM alliancesettings WHERE alliance_id=1").fetchone()[0]
        self.assertEqual(current(),11)
        await self.admin(new,"save")
        self.assertEqual(current(),10)
        for channel in self.bot.channels.values():
            channel.send.assert_not_awaited()

    async def test_monitor_tabs_preferences_and_switch_off(self):
        panel = await self.click(await self.open(),"monitor")
        for tab in ("schedule","sources","summary","alerts"):
            panel = await self.click(panel,tab)
            self.check_limits(panel)
        self.assertFalse(any(c.custom_id.endswith(":enable") for c in panel["view"].children))
        panel = await self.admin(panel,"refresh")
        old = panel
        panel = await self.admin(panel,"alert_language")
        self.assertEqual(self.monitor.alert_preferences(101).language,"en")
        await self.item(old,"alert_level").callback(interaction(role="admin"))
        self.assertEqual(self.monitor.alert_preferences(101).level,"all")
        panel = await self.admin(panel,"alert_level")
        self.assertEqual(self.monitor.alert_preferences(101).level,"critical")
        self.assertFalse(self.monitor.enabled_alerts())
        i = interaction(role="admin")
        i.channel = self.bot.get_channel(11)
        panel = await self.click(panel,"enable",i=i)
        self.assertTrue(self.monitor.enabled_alerts())
        panel = await self.admin(panel,"disable")
        self.assertFalse(self.monitor.enabled_alerts())
        self.assertEqual((await self.click(panel,"resume"))["embed"].title,"營運首頁")
        for channel in self.bot.channels.values():
            channel.send.assert_not_awaited()

    async def test_confirmation_permission_recheck_after_wait(self):
        gift = await self.gift()
        i = interaction()
        async def revoke(**kw):
            with sqlite3.connect("db/settings.sqlite") as db:
                db.execute("INSERT INTO adminserver VALUES(7,2)")
            i.response.done = True
        i.response.defer = AsyncMock(side_effect=revoke)
        await self.item(gift,"retry").callback(i)
        i.edit_original_response.assert_not_awaited()
        i.followup.send.assert_awaited_once()
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])

    async def test_health_return_keeps_gift_settings(self):
        self.cog.validation_queue_lock = asyncio.Lock()
        self.cog.validation_queue = []
        settings = await self.admin(await self.gift(),"settings")
        diagnostic = await self.admin(settings,"health")
        self.assertEqual(self.item(diagnostic,"resume").label, "返回兌換設定")
        restored = await self.admin(diagnostic,"resume")
        self.assertEqual(restored["embed"].title,settings["embed"].title)
        self.assertFalse(await settings["view"].interaction_check(interaction()))
        await self.click(restored,"home")
