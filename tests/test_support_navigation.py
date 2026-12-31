"""Exercise the real settings menu, listener and private support callbacks offline."""
import ast
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import patch

from i18n_manager import I18nManager
from test_annaway_brand import load_cog
from test_phase2_members import ROOT, interaction


def settings_cog(support):
    # Extract only the UI methods so no Discord client or databases are started.
    tree = ast.parse((ROOT / "cogs/alliance.py").read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Alliance")
    scope = {"discord": support.discord, "_": support._, "permission_manager": support.permission_manager,
             "print": lambda *args: None}
    if (ROOT / "utils/discord_panel.py").exists():
        from utils.discord_panel import render_private
        scope["render_private"] = render_private
    methods = {}
    for name in ("_show_settings_menu", "on_interaction"):
        method = next(n for n in cls.body if getattr(n, "name", "") == name)
        method.decorator_list = []
        exec(compile(ast.Module(body=[method], type_ignores=[]), "alliance.py", "exec"), scope)
        methods[name] = scope[name]
    return type("Settings", (), methods)()


class SupportNavigationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        language = patch("i18n_manager.i18n", I18nManager("zh_TW"))
        language.start()
        self.addCleanup(language.stop)
        support = load_cog("support_operations")
        support.discord.InteractionType = SimpleNamespace(component=3)
        self.cogs = {"Alliance": settings_cog(support)}
        self.client = SimpleNamespace(get_cog=self.cogs.get)
        self.cogs["SupportOperations"] = support.SupportOperations(self.client)

    def click(self, uid=7, guild=101, role="Annaway_Manager", private=True):
        i = interaction(uid=uid, guild=guild)
        i.client = self.client
        i.type = 3
        i.message = SimpleNamespace(flags=SimpleNamespace(ephemeral=private))
        i.user.display_name = "Example"
        i.user.roles = [SimpleNamespace(name=role)]
        return i

    async def menu(self, role="Annaway_Manager"):
        i = self.click(role=role, private=False)
        i.message = None
        await self.cogs["Alliance"]._show_settings_menu(i)
        self.assertTrue(i.last["ephemeral"])
        return i.last["view"]

    async def press(self, view, action, click=None):
        i = click or self.click()
        custom_id = "annaway_support:" + action
        button, = [b for b in view.children if b.custom_id == custom_id]
        i.data = {"custom_id": custom_id}
        # The legacy listener must neither query admin records nor acknowledge this click.
        if "Alliance" in self.cogs:
            await self.cogs["Alliance"].on_interaction(i)
        self.assertFalse(i.response.is_done())
        await button.callback(i)
        self.assertTrue(i.response.is_done())
        i.followup.send.assert_not_awaited()
        return i.last

    async def test_round_trip_on_same_private_message_and_mobile_rows(self):
        for role in ("Annaway_Manager", "Annaway_Admin"):
            with self.subTest(role=role):
                menu = await self.menu(role)
                initial = [b.custom_id for b in menu.children]
                self.assertEqual(len(initial), len(set(initial)))
                self.assertEqual("permission_management" in initial, role == "Annaway_Admin")
                self.assertLessEqual(max(Counter(b.row for b in menu.children).values()), 2)
                self.assertLessEqual(max(b.row for b in menu.children), 4)
                self.assertEqual(menu.children[-1].label, "使用支援")
                page = menu
                for action, title in (("open", "使用支援"), ("about", "關於 Annaway"),
                                      ("help", "使用支援"), ("back", "設定選單")):
                    data = await self.press(page, action, self.click(role=role))
                    self.assertNotIn("ephemeral", data)
                    self.assertIn(title, data["embed"].title)
                    page = data["view"]
                    if action != "back":
                        self.assertEqual(len(page.children), 2)
                        self.assertLessEqual(len(data["embed"].description), 4096)
                        for b in page.children:
                            self.assertTrue(b.custom_id.startswith("annaway_support:"))
                            self.assertLessEqual(len(b.custom_id), 100)
                            self.assertLessEqual(len(b.label), 80)
                self.assertEqual([b.custom_id for b in page.children], initial)

    async def test_recheck_user_server_and_revoked_role_in_both_directions(self):
        menu = await self.menu()
        help_view = (await self.press(menu, "open"))["view"]
        about = (await self.press(help_view, "about"))["view"]
        for view, action in ((menu, "open"), (help_view, "about"), (about, "help"), (about, "back")):
            for change in ({"uid": 9}, {"guild": 202}, {"guild": None}, {"role": "former"}):
                with self.subTest(action=action, change=change):
                    data = await self.press(view, action, self.click(**change))
                    self.assertTrue(data["ephemeral"])
                    self.assertNotIn("view", data)
                    self.assertNotIn("embed", data)

    async def test_public_source_stays_untouched(self):
        menu = await self.menu()
        for action in ("open", "about", "back"):
            i = self.click(private=False)
            data = await self.press(menu, action, i)
            self.assertTrue(data["ephemeral"])
            i.edit_original_response.assert_not_awaited()
            menu = data["view"]

    async def test_unavailable_components_give_private_recovery(self):
        menu = await self.menu()
        page = (await self.press(menu, "open"))["view"]
        del self.cogs["SupportOperations"]
        error = await self.press(menu, "open")
        self.assertTrue(error["ephemeral"])
        self.assertIn("稍後再試", error["content"])
        del self.cogs["Alliance"]
        error = await self.press(page, "back")
        self.assertTrue(error["ephemeral"])
        self.assertIn("/settings", error["content"])
