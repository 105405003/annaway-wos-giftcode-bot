"""End-to-end operations-home component navigation using local SQLite fixtures."""
import ast
import importlib.util
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from test_phase2_members import fake_discord, interaction
from test_phase11_system_monitor import MonitorFixture
from utils.discord_panel import render_private
from utils.player_portal import PlayerStore


ROOT = Path(__file__).resolve().parents[1]


def load(name):
    key = "cogs." + name
    spec = importlib.util.spec_from_file_location(key, ROOT / "cogs" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


class HomeUI(MonitorFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_monitor()
        self.addCleanup(self.cleanup_roster)
        self.cog.add_to_validation_queue = AsyncMock()
        self.addCleanup(self.cog.add_to_validation_queue.assert_not_awaited)
        self.claim(303, 1, 4531, "OUTCOME_UNKNOWN")
        self.claim(200, 3, 5001, "OUTCOME_UNKNOWN")
        self.players = PlayerStore(self.store)
        self.players.ensure()
        self.players.submit(101, 1, 44, 900, "Private player", 4534)
        self.store.register(101, 2, 100, "Transfer name", 4534, actor=45)
        self.permissions = SimpleNamespace(
            has_admin_role=lambda u: u.role == "admin",
            has_annaway_role=lambda u: u.role in {"admin", "manager"})
        modules = patch.dict(sys.modules, {"discord": fake_discord(), "utils.permissions": self.permissions})
        modules.start()
        self.addCleanup(modules.stop)
        for module in ("member_hub", "gift_hub", "player_hub", "health_hub", "portfolio_hub",
                       "ops_hub", "system_monitor_hub"):
            load(module)
        self.ui = load("operations_home")

    def item(self, panel, action):
        found = [child for child in panel["view"].children if child.custom_id.endswith(":" + action)]
        self.assertEqual(len(found), 1, (action, [c.custom_id for c in panel["view"].children]))
        return found[0]

    async def open(self):
        i = interaction(is_component=False)
        await self.ui.open_operations_home(self.cog, i)
        self.assertTrue(i.last["ephemeral"])
        self.assertEqual(i.last["embed"].title, "營運首頁")
        return i.last

    async def click(self, panel, action, choice=None, i=None):
        i = i or interaction()
        item = self.item(panel, action)
        self.assertFalse(getattr(item, "disabled", False))
        if choice is not None:
            item.values = [next(o.value for o in item.options if panel["view"].values[o.value] == choice)]
        self.assertTrue(await panel["view"].interaction_check(i))
        await item.callback(i)
        if i.edit_original_response.await_count:
            return i.edit_original_response.await_args.kwargs
        return i.last

    @staticmethod
    def database_bytes():
        return {p.name: p.read_bytes() for p in Path("db").glob("*.sqlite")}

    @staticmethod
    def settings_click(uid=7, role="manager"):
        """Exercise the real settings handler and role map without starting a bot."""
        discord = sys.modules["discord"]
        discord.Member = SimpleNamespace
        translations = SimpleNamespace(i18n=None, _=lambda key, category: key)
        with patch.dict(sys.modules, {"i18n_manager": translations}):
            from permission_manager import permission_manager

        source = ast.parse((ROOT / "cogs/alliance.py").read_text(encoding="utf-8"))
        cog = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == "Alliance")
        method = next(n for n in cog.body if getattr(n, "name", None) == "_show_settings_menu")
        scope = {"discord": discord, "permission_manager": permission_manager, "_": translations._,
                 "render_private": render_private, "print": lambda *args: None}
        exec(compile(ast.Module(body=[method], type_ignores=[]), "alliance.py", "exec"), scope)
        alliance = type("Alliance", (), {method.name: scope[method.name]})()
        i = interaction(uid=uid, role=role)
        i.user.display_name = "Tester"
        i.user.roles = [SimpleNamespace(name="Annaway_Manager")] if role == "manager" else []
        i.message = SimpleNamespace(flags=SimpleNamespace(ephemeral=True))
        i.client = SimpleNamespace(get_cog=lambda name: alliance if name == "Alliance" else None)
        return i

    async def test_settings_denial_preserves_home_for_database_admin(self):
        start = interaction(uid=8, role="ordinary", is_component=False)
        await self.ui.open_operations_home(self.cog, start)
        denied = await self.click(start.last, "settings", i=self.settings_click(8, "ordinary"))
        self.assertTrue(denied["ephemeral"])
        self.assertIn("沒有開啟設定的權限", denied["content"])
        self.assertNotIn("view", denied)
        refreshed = await self.click(start.last, "refresh", i=interaction(uid=8, role="ordinary"))
        self.assertEqual(refreshed["embed"].title, "營運首頁")

    async def test_settings_failure_and_unloaded_cog_keep_home_usable(self):
        home = await self.open()
        for missing in (False, True):
            with self.subTest(missing=missing):
                i = self.settings_click()
                if missing:
                    i.client.get_cog = lambda name: None
                else:
                    i.response.edit_message = AsyncMock(side_effect=RuntimeError("10062"))
                failed = await self.click(home, "settings", i=i)
                self.assertTrue(failed["ephemeral"])
                self.assertIn("暫時無法開啟", failed["content"])
                home = await self.click(home, "refresh")
                self.assertEqual(home["embed"].title, "營運首頁")

    async def test_settings_success_replaces_home_and_invalidates_old_controls(self):
        home = await self.open()
        settings = await self.click(home, "settings", i=self.settings_click())
        labels = {item.custom_id: item.label for item in settings["view"].children}
        self.assertEqual(labels["annaway_portfolio_entry"], "營運首頁")
        self.assertEqual(labels["gift_code_operations"], "禮品碼中心")
        self.assertIn("/operations", settings["embed"].description)
        self.assertIn("/player", settings["embed"].description)
        self.assertFalse(await home["view"].interaction_check(interaction()))

    async def test_open_centres_and_resume_are_read_only(self):
        before = self.database_bytes()
        home = await self.open()
        for action, title in (("members", "成員中心"), ("portfolio", "跨聯盟營運工作台"),
                              ("gifts", "聯盟營運總覽"), ("health", "系統健康中心"),
                              ("monitor", "系統監控中心"), ("jobs", "聯盟任務中心")):
            with self.subTest(action=action):
                child = await self.click(home, action)
                self.assertIn(title, child["embed"].title)
                self.assertTrue(child["ephemeral"])
                home = await self.click(child, "resume")
                self.assertEqual(home["embed"].title, "營運首頁")
        self.assertEqual(self.database_bytes(), before)

    async def test_review_shortcuts_are_private_and_independent(self):
        before = self.database_bytes()
        home = await self.open()
        for choice, title, name in (("players", "玩家審核中心", "Private player"),
                                    ("moves", "登記／移轉審核", "Transfer name")):
            with self.subTest(choice=choice):
                self.assertNotIn(name, str(home["embed"].fields))
                child = await self.click(home, "task", choice)
                self.assertTrue(child["ephemeral"])
                self.assertIn(title, child["embed"].title)
                self.assertIn(name, str(child["embed"].fields))
                home = await self.click(child, "resume")
                self.assertEqual(home["embed"].title, "營運首頁")
        self.assertEqual(self.database_bytes(), before)

    async def test_unknown_drill_down_does_not_include_sending_or_wrong_scope(self):
        self.claim(301, 1, 4534, "SENDING")
        self.claim(302, 1, 4999, "OUTCOME_UNKNOWN")
        self.claim(304, 3, 4531, "OUTCOME_UNKNOWN")
        before = self.database_bytes()
        listing = await self.click(await self.open(), "task", "unknown")
        self.assertIn("送出結果不明", listing["embed"].title)
        self.assertNotIn("FID", str(listing["embed"].fields))
        self.assertNotIn("OTHER", str(listing["embed"].fields))
        detail = await self.click(listing, "target", (1, "TEST"))
        self.assertTrue(detail["ephemeral"])
        fields = str(detail["embed"].fields)
        self.assertIn("FID 303", fields)
        for other in ("200", "301", "302", "304"):
            self.assertNotIn("FID " + other, fields)
        restored = await self.click(detail, "resume")
        self.assertEqual(restored["embed"].title, listing["embed"].title)
        home = await self.click(restored, "home")
        self.assertEqual(home["embed"].title, "營運首頁")
        self.assertEqual(self.database_bytes(), before)

    async def test_missing_state_drill_down_and_return_use_current_data(self):
        listing = await self.click(await self.open(), "task", "missing")
        self.assertIn("待補州別", listing["embed"].title)
        detail = await self.click(listing, "target", (1, None))
        self.assertIn("KOR", detail["embed"].title)
        self.assertIn("Snow", str(detail["embed"].fields))
        self.assertNotIn("Anna", str(detail["embed"].fields))
        self.store.edit(101, 1, 101, "Snow", 4534)
        updated = await self.click(detail, "resume")
        self.assertEqual(updated["embed"].title, listing["embed"].title)
        self.assertIn("沒有待處理", updated["embed"].description)
        self.assertFalse(any(item.custom_id.endswith(":target") for item in updated["view"].children))

    async def test_latest_code_and_recent_attention_use_specific_filters(self):
        jid = self.enqueue(1, 101, "TEST")
        self.queue.start(jid)
        self.queue.finish(jid, "review_required")
        self.enqueue(2, 101, "OTHER_JOB")
        before = self.database_bytes()
        detail = await self.click(await self.open(), "code", "TEST")
        self.assertIn("TEST", str(detail["embed"].fields))
        home = await self.click(detail, "resume")
        jobs = await self.click(home, "task", "attention")
        self.assertIn("保留待確認", str(jobs["embed"].fields))
        self.assertNotIn("OTHER_JOB", str(jobs["embed"].fields))
        self.assertEqual(self.database_bytes(), before)

    async def test_removed_code_and_resolved_list_item_are_not_retargeted(self):
        home = await self.open()
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("UPDATE gift_codes SET validation_status='invalid' WHERE giftcode='TEST'")
        result = await self.click(home, "code", "TEST")
        self.assertIn("碼庫已更新", result["embed"].description)
        listing = await self.click(result, "task", "unknown")
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.execute("UPDATE annaway_claims SET status='RECEIVED' WHERE fid=303")
        result = await self.click(listing, "target", (1, "TEST"))
        self.assertIn("項目已變更", result["embed"].description)
        self.assertNotIn("FID", str(result["embed"].fields))

    async def test_private_and_public_component_defer_and_stale_view(self):
        home = await self.open()
        for private in (False, True):
            with self.subTest(private=private):
                i = interaction()
                i.message = SimpleNamespace(flags=SimpleNamespace(ephemeral=private))

                async def defer(**kwargs):
                    i.response.done = True
                    i.response.type = SimpleNamespace(
                        name="deferred_channel_message" if kwargs.get("thinking") else "deferred_message_update")

                i.response.defer = AsyncMock(side_effect=defer)
                updated = await self.click(home, "refresh", i=i)
                i.response.defer.assert_awaited_once_with(**({} if private else {"ephemeral": True, "thinking": True}))
                i.edit_original_response.assert_awaited_once()
                self.assertEqual(updated["embed"].title, "營運首頁")
                self.assertNotEqual(self.item(home, "task").custom_id, self.item(updated, "task").custom_id)
                self.assertFalse(await home["view"].interaction_check(interaction()))
                home = updated
        stale = interaction()
        await home["view"].action(stale, "task", "code:0")
        self.assertIn("失效", stale.last["content"])
        self.assertTrue(stale.last["ephemeral"])

    async def test_foreign_owner_guild_and_role_revocation_have_no_data(self):
        home = await self.open()
        for i in (interaction(uid=8), interaction(guild=202), interaction(role="ordinary")):
            self.assertFalse(await home["view"].interaction_check(i))
            self.assertTrue(i.last["ephemeral"])
            self.assertNotIn("embed", i.last)
        with sqlite3.connect("db/settings.sqlite") as c:
            c.execute("INSERT INTO adminserver VALUES(7,3)")
        result = await self.click(home, "refresh")
        self.assertIn("沒有可管理", result["embed"].description)
        self.assertEqual(result["embed"].fields, [])
        self.assertFalse(any(item.custom_id.endswith((":task", ":code")) for item in result["view"].children))

    async def test_scope_change_during_read_discards_snapshot(self):
        collect = self.ui.STORE.collect

        def revoke(guild, allowed):
            data = collect(guild, allowed)
            with sqlite3.connect("db/settings.sqlite") as c:
                c.execute("INSERT INTO adminserver VALUES(7,2)")
            return data

        i = interaction(is_component=False)
        with patch.object(self.ui.STORE, "collect", side_effect=revoke):
            await self.ui.open_operations_home(self.cog, i)
        self.assertTrue(i.last["ephemeral"])
        self.assertIn("權限已變更", i.last["content"])
        self.assertNotIn("embed", i.last)

    async def test_unavailable_secondary_data_does_not_hide_other_routes(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.executescript("DROP TABLE gift_codes; DROP TABLE annaway_claims; DROP TABLE annaway_jobs;")
        home = await self.open()
        self.assertIn("無法讀取", str(home["embed"].fields))
        self.assertFalse(any(c.custom_id.endswith(":code") for c in home["view"].children))
        self.assertIn("players", home["view"].values.values())
        self.assertNotIn("unknown", home["view"].values.values())
        en = await self.click(home, "language")
        self.assertEqual(en["embed"].title, "Operations home")
        self.assertIn("unavailable", str(en["embed"].fields).lower())
        self.assertNotIn("Private player", str(en["embed"].fields))

    async def test_failed_required_read_does_not_expose_error_details(self):
        with patch.object(self.ui.STORE, "collect", side_effect=sqlite3.OperationalError("private DB path")):
            i = interaction(is_component=False)
            await self.ui.open_operations_home(self.cog, i)
        self.assertTrue(i.last["ephemeral"])
        self.assertNotIn("private DB path", i.last["content"])
        self.assertNotIn("embed", i.last)

    async def test_long_list_page_and_language_survive_round_trip(self):
        with sqlite3.connect("db/alliance.sqlite") as c:
            c.executemany("INSERT INTO alliance_list VALUES(?,?,101)",
                          [(a, "A" + str(a) + "界" * 110) for a in range(10, 18)])
        with sqlite3.connect("db/users.sqlite") as c:
            c.executemany("INSERT INTO users(fid,nickname,alliance) VALUES(?,?,?)",
                          [(1500 + a, "Awaiting", str(a)) for a in range(10, 18)])
        english = await self.click(await self.open(), "language")
        first = await self.click(english, "task", "missing")
        self.assertEqual(first["embed"].title, "Missing states")
        second = await self.click(first, "next")
        self.assertIn("2/2", second["embed"].description)
        self.assertTrue(self.item(second, "next").disabled)
        self.assertTrue(all(len(o.label) <= 100 for o in self.item(second, "target").options))
        target = second["view"].values[self.item(second, "target").options[0].value]
        detail = await self.click(second, "target", target)
        restored = await self.click(detail, "resume")
        self.assertEqual(restored["embed"].title, "Missing states")
        self.assertEqual(restored["embed"].fields, second["embed"].fields)
        self.assertIn("2/2", restored["embed"].description)

    async def test_no_pending_actions_keeps_centres_without_empty_select(self):
        with sqlite3.connect("db/giftcode.sqlite") as c:
            c.executescript("DELETE FROM annaway_claims; DELETE FROM gift_codes;")
        with sqlite3.connect("db/users.sqlite") as c:
            c.executescript("UPDATE users SET kid=4534 WHERE kid IS NULL;"
                            "DELETE FROM member_move_requests; DELETE FROM annaway_player_requests;")
        home = await self.open()
        self.assertFalse(any(item.custom_id.endswith((":task", ":code")) for item in home["view"].children))
        self.assertIn("尚無曾驗證", str(home["embed"].fields))
        for action in ("members", "gifts", "portfolio", "monitor", "jobs", "health"):
            self.assertFalse(self.item(home, action).disabled)

    async def test_failed_destination_rolls_back_to_active_home(self):
        home = await self.open()
        with patch.object(sys.modules["cogs.ops_hub"].STORE, "collect",
                          side_effect=sqlite3.OperationalError("private path")):
            failed = await self.click(home, "gifts")
        self.assertTrue(failed["ephemeral"])
        self.assertNotIn("private path", failed["content"])
        restored = await self.click(home, "refresh")
        self.assertEqual(restored["embed"].title, "營運首頁")
