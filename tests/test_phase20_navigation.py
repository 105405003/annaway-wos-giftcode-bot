"""Cross-centre routes use the bot's actual callbacks and isolated SQLite state."""
import ast
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_phase2_members import interaction, Select
import test_phase20_home_ui as home_tests
from utils.discord_panel import defer_private

ROOT = Path(__file__).resolve().parents[1]


class NavigationTests(home_tests.MonitorFixture, unittest.IsolatedAsyncioTestCase):
    asyncSetUp = home_tests.HomeUI.asyncSetUp
    open = home_tests.HomeUI.open
    click = home_tests.HomeUI.click
    item = home_tests.HomeUI.item

    async def choose(self, panel, action, value):
        i = interaction()
        item = self.item(panel, action)
        self.assertTrue(any(o.value == value for o in item.options))
        item.values = [value]
        self.assertTrue(await panel["view"].interaction_check(i))
        await item.callback(i)
        return i.last

    async def modal(self, panel, action, field, value):
        i = interaction()
        self.assertTrue(await panel["view"].interaction_check(i))
        await self.item(panel, action).callback(i)
        setattr(getattr(i.modal, field), "value", value)
        j = interaction()
        await i.modal.on_submit(j)
        return j.last

    def check_limits(self, panel):
        view = panel["view"]
        ids = [c.custom_id for c in view.children]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(0 < len(k) <= 100 for k in ids))
        self.assertTrue(all(0 <= item.row < 5 for item in view.children))
        for row in range(5):
            controls = [item for item in view.children if item.row == row]
            self.assertLessEqual(sum(5 if isinstance(c, Select) else 1 for c in controls), 5)
        for item in view.children:
            if isinstance(item, Select):
                self.assertTrue(1 <= len(item.options) <= 25)
                self.assertTrue(all(0 < len(o.label) <= 100 and 0 < len(o.value) <= 100 for o in item.options))
                self.assertLessEqual(sum(bool(getattr(o,'default',False)) for o in item.options),1)
            else:
                self.assertTrue(0 < len(item.label) <= 80)
        e = panel["embed"]
        self.assertLessEqual(len(e.fields), 25)
        self.assertTrue(all(len(f["name"]) <= 256 and 0 < len(f["value"]) <= 1024 for f in e.fields))
        self.assertLessEqual(len(e.title) + len(e.description or "") + len(getattr(e, "footer", {}).get("text",""))
                             + sum(len(f["name"]) + len(f["value"]) for f in e.fields), 6000)

    async def test_workbench_state_page_language_and_filter_return(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.executemany("INSERT INTO gift_codes VALUES(?,?,'validated')", [
                ("EXTRA"+str(n),f"2026-12-0{n}") for n in range(1,9)])
        home = await self.open()
        work = await self.click(home, "portfolio")
        work = await self.click(work, "language")
        work = await self.modal(work, "state", "state", "#4531")
        work = await self.click(work, "cnext")
        work = await self.click(work, "review")
        work = await self.click(work, "filter", "routine")
        self.assertIn("Codes 2/2", work["embed"].footer["text"])
        monitor = await self.click(work, "monitor")
        self.assertFalse(await work["view"].interaction_check(interaction()))
        restored = await self.click(monitor, "resume")
        self.assertEqual(restored["embed"].description, work["embed"].description)
        self.assertEqual(restored["embed"].fields, work["embed"].fields)
        self.assertEqual(restored["view"].s.filter, "routine")
        self.assertIn("#4531", restored["embed"].description)
        self.assertIn("Codes 2/2", restored["embed"].footer["text"])
        home2 = await self.click(restored, "resume")
        self.assertEqual(home2["embed"].title, "Operations home")
        for p in (home, work, monitor, restored, home2):
            self.check_limits(p)

    async def test_gifts_alliance_return_keeps_state_code_and_filter(self):
        ops = await self.click(await self.open(), "code", "TEST")
        ops = await self.modal(ops, "state", "state", "4534")
        ops = await self.choose(ops, "filter", "incomplete")
        gift = await self.choose(ops, "alliance", "1")
        self.assertIn("全部州別", gift["embed"].description)
        self.assertIn("KOR", gift["embed"].title)
        back = await self.click(gift, "resume")
        self.assertIn("TEST", str(back["embed"].fields))
        self.assertEqual(back["view"].session.state, 4534)
        self.assertEqual(back["view"].session.filter, "incomplete")
        self.assertEqual(back["embed"].fields, ops["embed"].fields)
        self.assertEqual((await self.click(back, "resume"))["embed"].title, "營運首頁")
        for panel in (ops, gift, back):
            self.check_limits(panel)

    async def test_old_form_cannot_change_state_after_navigation_round_trip(self):
        ops = await self.click(await self.open(), "gifts")
        i = interaction()
        await self.item(ops, "state").callback(i)
        i.modal.state.value = "4531"
        monitor = await self.click(ops, "monitor")
        current = await self.click(monitor, "resume")
        j = interaction()
        await i.modal.on_submit(j)
        self.assertIn("已更新", j.last["content"])
        self.assertIsNone(current["view"].session.state)
        self.assertFalse(await ops["view"].interaction_check(interaction()))

    async def test_old_member_edit_modal_after_refresh_does_not_write(self):
        listing = await self.click(await self.open(), "task", "missing")
        member = await self.click(listing, "target", (1, None))
        member = await self.choose(member, "member", "101")
        i = interaction()
        await self.item(member, "edit").callback(i)
        i.modal.name.value = "Stale"
        i.modal.state.value = "4534"
        await self.click(member, "refresh")
        j = interaction()
        await i.modal.on_submit(j)
        self.assertIn("已更新", j.last["content"])
        self.assertEqual(next(r["nickname"] for r in self.store.members(101,1)[1] if r["fid"]==101), "Snow")

    async def test_member_search_selection_and_history_round_trip(self):
        home_tests.load("member_history_hub")
        self.store.ensure_audit()
        members = await self.click(await self.open(), "members")
        members = await self.choose(members, "alliance", "1")
        members = await self.modal(members, "search", "query", "Anna")
        selected = await self.choose(members, "member", "100")
        audit = await self.click(selected, "history")
        restored = await self.click(audit, "resume")
        self.assertIn("搜尋：Anna", str(restored["embed"].fields))
        self.assertEqual(restored["view"].session.selected, 100)
        self.assertEqual(restored["view"].session.aid, 1)
        self.assertFalse(await selected["view"].interaction_check(interaction()))
        self.check_limits(restored)

    async def test_archive_unknown_has_no_write_actions(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("DELETE FROM gift_codes WHERE giftcode='TEST'")
        listing = await self.click(await self.open(), "task", "unknown")
        detail = await self.click(listing, "target", (1, "TEST"))
        self.assertIn("歷史紀錄", str(detail["embed"].fields))
        self.assertIn("FID 303", str(detail["embed"].fields))
        self.assertFalse(any(x.custom_id.endswith((":retry",":home",":new",":reconcile")) for x in detail["view"].children))
        self.check_limits(detail)
        await self.click(detail, "resume")

    async def test_return_rereads_manager_scope(self):
        listing = await self.click(await self.open(), "task", "unknown")
        detail = await self.click(listing, "target", (1, "TEST"))
        with sqlite3.connect("db/settings.sqlite") as c:
            c.execute("INSERT INTO adminserver VALUES(7,2)")
        result = await self.click(detail, "resume")
        self.assertIn("沒有待處理", result["embed"].description)
        self.assertNotIn("KOR", str(result["embed"].fields))
        self.assertFalse(await detail["view"].interaction_check(interaction()))

    async def test_review_priority_schedule_worker_and_quiet_queue(self):
        self.enqueue(1,101,"TEST",self.now - 2000)
        self.cog.periodic_validation_loop.failed = lambda: True
        panel = await self.open()
        self.assertIn("處理器未運行", str(panel["embed"].fields))
        self.assertIn("驗證排程已停止", str(panel["embed"].fields))
        self.assertIn("monitor", panel["view"].values.values())
        self.cog.bot.is_ready = lambda: False
        panel = await self.click(panel, "refresh")
        self.assertNotIn("處理器未運行", str(panel["embed"].fields))
        self.assertNotIn("驗證排程已停止", str(panel["embed"].fields))

    async def test_menu_and_slash_handlers_dispatch_only_once(self):
        def load_method(module, cls, method, ns):
            source = (ROOT / "cogs" / (module + ".py")).read_text()
            node = next(x for x in ast.parse(source).body if isinstance(x,ast.ClassDef) and x.name==cls)
            func = next(x for x in node.body if getattr(x, "name",None)==method)
            func.decorator_list = []
            exec(compile(ast.Module(body=[func], type_ignores=[]),module,"exec"),ns)
            return ns[method]
        discord = sys.modules["discord"]
        discord.InteractionType = SimpleNamespace(component=3)
        ns = {"discord":discord, "__package__":"cogs", "check_permission":AsyncMock(return_value=True),
              "defer_private":defer_private}
        slash = load_method("gift_operations","GiftOperations","operations_command",ns)
        listener = load_method("alliance","Alliance","on_interaction",ns)
        cursor = SimpleNamespace(execute=lambda *a:None, fetchone=lambda:None)
        alliance = SimpleNamespace(c_settings=cursor, bot=SimpleNamespace(get_cog=lambda name:self.cog))
        i = interaction(is_component=False)
        await slash(self.cog, i)
        self.assertEqual(i.last["embed"].title, "營運首頁")
        j = interaction()
        j.type, j.data = 3, {"custom_id":"annaway_portfolio_entry"}
        await listener(alliance, j)
        self.assertEqual(j.last["embed"].title, "營運首頁")
        k = interaction()
        k.type, k.data = 3, {"custom_id": self.item(j.last, "refresh").custom_id}
        await listener(alliance, k)
        self.assertFalse(k.response.is_done())
        ns["check_permission"].assert_awaited_once()

    async def test_back_chain_bounded_and_keeps_home(self):
        panel = await self.click(await self.open(), "gifts")
        for _ in range(5):
            panel = await self.click(panel, "portfolio")
            panel = await self.click(panel, "back")
        self.assertLessEqual(len(panel["view"].session.navigation.history), 6)
        for _ in range(6):
            panel = await self.click(panel, "resume")
        self.assertEqual(panel["embed"].title, "營運首頁")

    async def test_return_when_code_removed_goes_home_without_selecting_replacement(self):
        overview = await self.click(await self.open(), "code", "TEST")
        monitor = await self.click(overview, "monitor")
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("DELETE FROM gift_codes WHERE giftcode='TEST'")
            c.execute("INSERT INTO gift_codes VALUES('NEWONE','2026-12-29','validated')")
        panel = await self.click(monitor, "resume")
        self.assertEqual(panel["embed"].title, "營運首頁")
        self.assertIn("已無法查看", panel["embed"].description)
        self.assertEqual(panel["view"].s.navigation.history, [])
        self.assertFalse(await overview["view"].interaction_check(interaction()))
        self.assertIn("NEWONE", panel["view"].values.values())

    async def test_return_to_revoked_alliance_does_not_switch_to_another(self):
        home_tests.load("member_history_hub")
        self.store.ensure_audit()
        members = await self.click(await self.open(), "members")
        members = await self.choose(members, "alliance", "1")
        audit = await self.click(members, "history")
        with sqlite3.connect("db/settings.sqlite") as c:
            c.execute("INSERT INTO adminserver VALUES(7,2)")
        panel = await self.click(audit, "resume")
        self.assertEqual(panel["embed"].title, "營運首頁")
        self.assertIn("已無法查看", panel["embed"].description)
        self.assertNotIn("KOR", str(panel["embed"].fields))
        self.assertFalse(await members["view"].interaction_check(interaction()))

    async def test_compact_actions_on_one_page_only(self):
        home = await self.open()
        for action in ("portfolio", "gifts", "jobs"):
            panel = await self.click(home, action)
            self.check_limits(panel)
            keys = {c.custom_id.rsplit(":",1)[-1] for c in panel["view"].children}
            self.assertFalse(keys & {"cprev", "cnext", "prev", "next", "job_code", "job_prev", "job_next"})
            home = await self.click(panel, "resume")

    async def test_transfer_already_approved_shows_waiting_side(self):
        with sqlite3.connect("db/settings.sqlite") as c:
            c.execute("INSERT INTO adminserver VALUES(7,1)")
        rid = self.store.pending_requests(101,{1})[0]["id"]
        self.assertEqual(self.store.review_request(101,rid,actor=7,allowed={1}), "waiting")
        review = await self.click(await self.open(), "task", "moves")
        self.assertIn("需我方核准 0 筆", review["embed"].description)
        selected = await self.choose(review,"request",str(rid))
        self.assertTrue(self.item(selected,"approve").disabled)
        self.assertIn("我方已核准", str(selected["embed"].fields))
        await self.click(selected,"resume")

    async def test_minimal_os_without_timezone_database(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        from zoneinfo import ZoneInfoNotFoundError
        from utils.discord_panel import taipei_time
        with patch("utils.discord_panel.ZoneInfo", side_effect=ZoneInfoNotFoundError):
            t = datetime(2026, 12, 30, 16, 5, tzinfo=timezone.utc).astimezone(taipei_time())
        self.assertEqual(t.strftime("%m/%d %H:%M"), "12/31 00:05")
