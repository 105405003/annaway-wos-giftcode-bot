"""Offline Phase 12 coverage: scoped diagnostics, private rendering and preview."""
import asyncio
import contextlib
import importlib.util
import io
import sqlite3
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from test_phase2_members import load_hub, fake_discord, interaction, Select
from test_phase3_centers import DashboardFixture
from utils.durable_redemption import ensure_claims
from utils.gift_dashboard import record_attempt
from utils.redemption_diagnostics import REASONS, select_rows, reason_counts, next_step
from utils.banner import print_startup_banner

ROOT=Path(__file__).resolve().parents[1]

class PureTests(unittest.TestCase):
    def test_limits_and_unknown_status_bucket(self):
        rows=[dict(fid=i,nickname="X",state=4534,status=k) for i,k in enumerate(REASONS)]
        rows.append(dict(fid=998,nickname="X",state=4534,status="SECRET FROM API"))
        counts=dict(reason_counts(rows))
        self.assertLessEqual(len(counts),25)
        self.assertEqual(counts["OTHER_STATUS"],2)
        self.assertNotIn("SECRET FROM API",counts)
        self.assertNotIn("OTHER_STATUS",{r["status"] for r in select_rows(rows,"retry")})
        self.assertIn("禁止自動重送",next_step("OUTCOME_UNKNOWN"))

    def test_search_combines_state_and_mode(self):
        rows=[dict(fid=11,nickname="Anna",state=4534,status="SUCCESS"),
              dict(fid=22,nickname="ANNA 2",state=4534,status="NO_RECORD"),
              dict(fid=33,nickname="Anna 3",state=4531,status="OUTCOME_UNKNOWN")]
        self.assertEqual([r["fid"] for r in select_rows(rows,"unheld",4534,"anNa")],[22])
        self.assertEqual([r["fid"] for r in select_rows(rows,"all",None,"#4531")],[33])
        self.assertEqual([r["fid"] for r in select_rows(rows,"all",None,"11")],[11])
        self.assertEqual(select_rows(rows,"retry"),[])

class UITests(DashboardFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_dashboard()
        self.hub=load_hub()
        permissions=types.SimpleNamespace(has_admin_role=lambda u:u.role=="admin")
        spec=importlib.util.spec_from_file_location("cogs.gift_hub",ROOT/"cogs/gift_hub.py")
        self.module=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{"discord":fake_discord(),"utils.permissions":permissions,"cogs.member_hub":self.hub}):
            spec.loader.exec_module(self.module)
        self.cog=types.SimpleNamespace(add_to_validation_queue=AsyncMock(return_value=True))
        self.session=self.module.GiftSession(self.cog,interaction())
        self.session.aid=1
        self.session.code="TEST"

    async def asyncTearDown(self):
        self.cleanup_roster()

    async def open_details(self,action="diagnostics",i=None):
        i=i or interaction()
        await self.module.GiftView(self.session).action(i,action)
        return i.last

    async def test_private_grouped_names_and_empty_filter(self):
        data=await self.open_details()
        self.assertTrue(data["ephemeral"])
        fields=data["embed"].fields
        self.assertIn("Retry · FID 301",str(fields))
        self.assertIn("州別不符",str(fields))
        self.assertNotIn("FID 100",str(fields))
        self.assertNotIn("FID 200",str(fields))
        options=next(c.options for c in data["view"].children if isinstance(c,Select))
        self.assertIn("STATE_MISMATCH",[x.value for x in options])
        j=interaction(); await data["view"].action(j,"detail_reason","STATE_MISMATCH")
        self.assertIn("Wrong state · FID 302",str(j.last["embed"].fields))
        self.assertNotIn("Retry · FID 301",str(j.last["embed"].fields))
        self.cog.add_to_validation_queue.assert_not_awaited()

    async def test_search_and_clear_filters(self):
        d=await self.open_details()
        i=interaction(); await d["view"].action(i,"detail_search")
        i.modal.query.value="Retry"
        j=interaction(); await i.modal.on_submit(j)
        self.assertIn("FID 301",str(j.last["embed"].fields))
        self.assertNotIn("FID 302",str(j.last["embed"].fields))
        k=interaction(); await j.last["view"].action(k,"detail_clear")
        self.assertIn("FID 302",str(k.last["embed"].fields))

    async def test_stale_search_modal_does_not_change_session(self):
        d=await self.open_details()
        i=interaction(); await d["view"].action(i,"detail_search")
        i.modal.query.value="Retry"; self.session.code="WAIT"
        j=interaction(); await i.modal.on_submit(j)
        self.assertIn("已變更",j.last["content"])
        self.assertEqual(self.session.detail_query,"")

    async def test_cross_guild_and_revoked_alliance_denied(self):
        i=interaction(guild=202)
        d=await self.open_details(i=i)
        self.assertNotIn("embed",d)
        # Restrict manager to alliance 2 after session creation.
        with sqlite3.connect("db/settings.sqlite") as c:
            c.execute("DELETE FROM adminserver WHERE admin=7")
            c.execute("INSERT INTO adminserver(admin,alliances_id) VALUES(7,2)")
        j=interaction();d=await self.open_details(i=j)
        self.assertNotIn("embed",d)

    async def test_unknown_fence_never_retry_or_first(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            ensure_claims(c)
            c.execute("INSERT INTO annaway_claims VALUES(303,'TEST',1,4531,'OUTCOME_UNKNOWN',0)")
        d=await self.open_details()
        self.assertIn("禁止自動重送",str(d["embed"].fields))
        self.assertIn("FID 303",str(d["embed"].fields))
        j=interaction();await d["view"].action(j,"detail_retry")
        self.assertNotIn("FID 303",str(j.last["embed"].fields))
        k=interaction(); await self.session.confirm(k,"new")
        self.assertTrue(k.last["ephemeral"])
        self.assertNotIn("FID 303",str(k.last["embed"].fields))
        self.assertIn("FID 304",str(k.last["embed"].fields))
        self.cog.add_to_validation_queue.assert_not_awaited()

    async def test_confirm_names_and_scope_stay_same(self):
        self.session.state_filter=4531
        self.session.detail_query="irrelevant"
        i=interaction();await self.session.confirm(i,"retry")
        self.assertTrue(i.last["ephemeral"])
        self.assertIn("FID 301",str(i.last["embed"].fields))
        self.assertIn("不受明細搜尋或州別篩選影響",str(i.last["embed"].fields))
        self.cog.add_to_validation_queue.assert_not_awaited()

    async def test_public_origin_defers_private(self):
        i=interaction()
        async def defer(**kwargs):
            i.deferred=kwargs;i.response.done=True
        i.response.defer=defer
        await self.module.GiftView(self.session).action(i,"diagnostics")
        self.assertEqual(i.deferred,{"ephemeral":True,"thinking":True})
        i.edit_original_response.assert_awaited_once()

    async def test_private_existing_message_updates_in_place(self):
        i=interaction()
        i.message=types.SimpleNamespace(flags=types.SimpleNamespace(ephemeral=True))
        d=await self.open_details(i=i)
        self.assertNotIn("ephemeral",d)
        self.assertIn("embed",d)

class BrandTests(unittest.TestCase):
    def test_startup_brand_and_notice(self):
        with contextlib.redirect_stdout(io.StringIO()) as out: print_startup_banner("12")
        self.assertIn("Annaway Studio",out.getvalue())
        self.assertIn("License and third-party notices",out.getvalue())
        self.assertNotIn("Reloisback",out.getvalue())

    def test_support_keeps_license_and_third_party_links(self):
        source=(ROOT/"cogs/support_operations.py").read_text()
        self.assertIn("Annaway WOS Redeemer",source)
        self.assertIn("/LICENSE",source)
        self.assertIn("/ANNAWAY_NOTICE.md",source)
        self.assertNotIn("whiteout-project/bot",source)
        self.assertNotIn("interaction.user.send",source)

if __name__=="__main__": unittest.main()
