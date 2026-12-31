"""Phase 19: private navigation, safe confirmation, filter and pagination QA."""
import asyncio
import sqlite3
import types
import unittest
from unittest.mock import AsyncMock

from test_phase2_members import interaction, Select
import test_phase3_centers as center_tests
import test_phase4_health as health_tests
import test_phase9_operations as ops_tests
from utils.discord_panel import defer_private, render_private, visible_lines, fit_text


class PrivateRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_component_defers_new_private_message(self):
        i=interaction()
        i.response.defer=AsyncMock()
        await defer_private(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True,thinking=True)

    async def test_private_component_updates_existing_private_message(self):
        i=interaction()
        i.message=types.SimpleNamespace(flags=types.SimpleNamespace(ephemeral=True))
        i.response.defer=AsyncMock()
        await defer_private(i)
        i.response.defer.assert_awaited_once_with()
        await render_private(i,embed="panel",view=None,allowed_mentions=None)
        self.assertNotIn("ephemeral",i.last)
        self.assertEqual(i.last["embed"],"panel")

    async def test_already_deferred_public_update_never_edits_public_message(self):
        i=interaction()
        i.response.done=True
        i.response.type=types.SimpleNamespace(name="deferred_message_update")
        await render_private(i,embed="sensitive",view=None,allowed_mentions=None)
        i.edit_original_response.assert_not_awaited()
        i.followup.send.assert_awaited_once_with(ephemeral=True,embed="sensitive",view=None,allowed_mentions=None)

    async def test_public_component_no_defer_sends_private(self):
        i=interaction()
        await render_private(i,embed="panel",view=None,allowed_mentions=None)
        self.assertTrue(i.last["ephemeral"])

    def test_bounded_text_does_not_cut_records(self):
        self.assertEqual(len(fit_text("x"*100,30)),30)
        result=visible_lines(["a"*50,"b"*50,"c"*50],105)
        self.assertNotIn("c"*10,result)
        self.assertIn("另有 2 筆",result)
        self.assertLessEqual(len(result),105)


class CenterUXTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await center_tests.CenterUITests.asyncSetUp(self)
    async def asyncTearDown(self):
        await center_tests.CenterUITests.asyncTearDown(self)
    # Reuse the base fixture's helpers without inheriting its tests.
    setup_dashboard=center_tests.CenterUITests.setup_dashboard
    setup_roster=center_tests.CenterUITests.setup_roster
    cleanup_roster=center_tests.CenterUITests.cleanup_roster

    async def test_member_selection_clears_when_paginating(self):
        for k in range(20):
            self.store.add(101,1,1000+k,f"Member {k:02}",4534)
        s=self.hub.HubSession(interaction());s.aid=1
        i=interaction();await s.show(i)
        self.assertTrue(i.last["ephemeral"])
        first=next(x for x in i.last["view"].children if isinstance(x,Select)).options[0].value
        j=interaction();await i.last["view"].action(j,"member",first)
        self.assertIsNotNone(s.selected)
        k=interaction();await j.last["view"].action(k,"next")
        self.assertIsNone(s.selected)
        self.assertNotIn("annaway_member:remove",[x.custom_id for x in k.last["view"].children])

    async def test_gift_state_modal_presets_and_clears(self):
        self.gift.state_filter=4534
        modal=self.gift_hub.StateFilterModal(self.gift)
        self.assertEqual(modal.state.default,"4534")
        modal.state.value=""
        i=interaction();await modal.on_submit(i)
        self.assertIsNone(self.gift.state_filter)
        self.assertTrue(i.last["ephemeral"])

    async def test_confirmation_cannot_be_reused(self):
        i=interaction();await self.gift.confirm(i,"retry")
        v=i.last["view"]
        await v.action(interaction(),"confirm")
        await v.action(interaction(),"confirm")
        self.cog.add_to_validation_queue.assert_awaited_once()

    async def test_superseded_confirmation_cannot_submit(self):
        i=interaction();await self.gift.confirm(i,"retry")
        j=interaction();await self.gift.confirm(j,"retry")
        await i.last["view"].action(interaction(),"confirm")
        self.cog.add_to_validation_queue.assert_not_awaited()
        await j.last["view"].action(interaction(),"confirm")
        self.cog.add_to_validation_queue.assert_awaited_once()

    async def test_cancelled_confirmation_cannot_submit(self):
        i=interaction();await self.gift.confirm(i,"retry")
        v=i.last["view"]
        await v.action(interaction(),"home")
        j=interaction();await v.action(j,"confirm")
        self.cog.add_to_validation_queue.assert_not_awaited()
        self.assertIn("已處理",j.last["content"])

    async def test_disabling_automation_requires_explicit_confirmation(self):
        i=interaction(role="admin")
        await self.gift.settings(i)
        j=interaction(role="admin")
        await i.last["view"].action(j,"disable")
        self.assertTrue(self.gifts.overview(101,1)["auto"])
        self.assertIn("確認停用",j.last["embed"].title)
        await j.last["view"].action(interaction(role="admin"),"cancel")
        self.assertTrue(self.gifts.overview(101,1)["auto"])
        await j.last["view"].action(interaction(role="admin"),"disable_confirm")
        self.assertTrue(self.gifts.overview(101,1)["auto"])
        k=interaction(role="admin");await self.gift.settings(k)
        m=interaction(role="admin");await k.last["view"].action(m,"disable")
        await m.last["view"].action(interaction(role="admin"),"disable_confirm")
        self.assertFalse(self.gifts.overview(101,1)["auto"])

    async def test_no_validated_codes_has_accurate_empty_state(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("UPDATE gift_codes SET validation_status='pending'")
        self.gift.code=None;self.gift.code_filter="validated"
        i=interaction();await self.gift.show(i)
        self.assertIn("沒有符合篩選",str(i.last["embed"].fields))

    async def test_progress_never_rounds_incomplete_to_100(self):
        # Use a controlled snapshot to exercise the numerical edge case.
        original=self.gift_hub.STORE.overview
        def overview(*args,**kw):
            result=original(*args,**kw)
            result["total"]=9999
            result["counts"].clear()
            result["counts"]["SUCCESS"]=9998
            result["counts"]["NO_RECORD"]=1
            return result
        from unittest.mock import patch
        with patch.object(self.gift_hub.STORE,"overview",side_effect=overview):
            i=interaction();await self.gift.show(i)
            self.assertIn("99.9%",str(i.last["embed"].fields))
            self.assertNotIn("100%",str(i.last["embed"].fields))


class HealthUXTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await health_tests.HealthUITests.asyncSetUp(self)
    async def asyncTearDown(self):
        await health_tests.HealthUITests.asyncTearDown(self)
    setup_health=health_tests.HealthUITests.setup_health
    setup_dashboard=health_tests.HealthUITests.setup_dashboard
    setup_roster=health_tests.HealthUITests.setup_roster
    cleanup_roster=health_tests.HealthUITests.cleanup_roster
    cog=health_tests.HealthUITests.cog

    async def test_health_clear_and_stale_modal(self):
        self.session.state=4534
        modal=self.ui.HealthStateModal(self.session)
        self.assertEqual(modal.state.default,"4534")
        modal.state.value=""
        i=interaction();await modal.on_submit(i)
        self.assertIsNone(self.session.state)
        self.assertTrue(i.last["ephemeral"])
        modal=self.ui.HealthStateModal(self.session)
        self.session.aid=2
        modal.state.value="4534"
        i=interaction();await modal.on_submit(i)
        self.assertIn("已切換",i.last["content"])
        self.assertIsNone(self.session.state)


class SettingsUXTests(unittest.IsolatedAsyncioTestCase):
    async def render_menu(self,admin):
        import ast
        from pathlib import Path
        from test_phase2_members import fake_discord
        from utils.discord_panel import render_private
        d=fake_discord()
        class Member:
            id=7
            display_name="Test"
            roles=[]
        d.Member=Member
        all_permissions={"settings_access","member_management","gift_code_management","statistics_view"}
        if admin:
            all_permissions|={"alliance_management","permission_management"}
        p=types.SimpleNamespace(
            get_user_permission_level=lambda _:1,
            get_available_functions=lambda _:list(all_permissions),
            get_permission_level_name=lambda _:"Manager",
            has_permission=lambda _,permission:permission in all_permissions)
        root=Path(__file__).resolve().parents[1]
        node=next(x for x in ast.parse((root/"cogs/alliance.py").read_text()).body if isinstance(x,ast.ClassDef) and x.name=="Alliance")
        method=next(x for x in node.body if isinstance(x,ast.AsyncFunctionDef) and x.name=="_show_settings_menu")
        ns={"discord":d,"permission_manager":p,"_":lambda key,category:key,"render_private":render_private,"print":lambda *args:None}
        exec(compile(ast.Module(body=[method],type_ignores=[]),"<settings-ui>","exec"),ns)
        i=interaction();i.user=Member()
        await ns["_show_settings_menu"](None,i)
        return i.last

    async def test_admin_menu_has_ten_visible_entries_in_five_rows(self):
        result=await self.render_menu(True)
        self.assertTrue(result["ephemeral"])
        children=result["view"].children
        self.assertEqual(len(children),10)
        self.assertEqual(children[-1].custom_id,"annaway_support:open")
        self.assertEqual(max(x.row for x in children),4)
        self.assertIn("annaway_portfolio_entry",[x.custom_id for x in children])
        self.assertIn("annaway_monitor_entry",[x.custom_id for x in children])

    async def test_manager_menu_does_not_show_admin_controls(self):
        result=await self.render_menu(False)
        ids=[x.custom_id for x in result["view"].children]
        self.assertEqual(len(ids),8)
        self.assertIn("annaway_support:open",ids)
        self.assertNotIn("permission_management",ids)
        self.assertNotIn("alliance_operations",ids)
        self.assertIn("annaway_portfolio_entry",ids)
        self.assertIn("annaway_monitor_entry",ids)
