"""Exercise the deployed settings callbacks without a Discord connection or DB."""
import importlib.util
import sys
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import patch

from i18n_manager import I18nManager
from test_phase2_members import ROOT, fake_discord, interaction


def settings_cog():
    discord = fake_discord()
    discord.Member = SimpleNamespace
    discord.InteractionType = SimpleNamespace(component=3)
    discord.Color = SimpleNamespace(blue=lambda: 1, green=lambda: 2)
    discord.app_commands = SimpleNamespace(command=lambda **kw: lambda callback: callback)
    cog = type("Cog", (), {"listener": staticmethod(lambda: lambda callback: callback)})
    spec = importlib.util.spec_from_file_location("cogs.alliance", ROOT / "cogs/alliance.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {
        "discord": discord,
        "discord.ext": SimpleNamespace(commands=SimpleNamespace(Cog=cog)),
        "cogs.support_operations": None,  # Outside the host's release allowlist.
    }):
        spec.loader.exec_module(module)
    module.print = lambda *args: None
    return object.__new__(module.Alliance)


class SupportNavigationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        language = patch("i18n_manager.i18n", I18nManager("zh_TW"))
        language.start()
        self.addCleanup(language.stop)
        self.alliance = settings_cog()
        self.cogs = {"Alliance": self.alliance}
        self.client = SimpleNamespace(get_cog=self.cogs.get)

    def click(self, uid=7, guild=101, role="Annaway_Manager", private=True):
        i = interaction(uid=uid, guild=guild)
        i.client = self.client
        i.type = 3
        i.message = SimpleNamespace(flags=SimpleNamespace(ephemeral=private))
        i.user.display_name = "Test"
        i.user.roles = [SimpleNamespace(name=role)] if role else []
        return i

    async def menu(self, role="Annaway_Manager"):
        i = self.click(role=role)
        i.message = None
        self.assertTrue(await self.alliance._show_settings_menu(i))
        self.assertTrue(i.last["ephemeral"])
        self.assertEqual(i.last["embed"].title, "Annaway｜設定選單")
        return i.last["view"]

    async def press(self, view, action, click=None):
        i = click or self.click()
        key = "annaway_support:" + action
        button, = [b for b in view.children if b.custom_id == key]
        i.data = {"custom_id": key}
        # The global listener must not look up admin records or defer the view.
        await self.alliance.on_interaction(i)
        self.assertFalse(i.response.is_done())
        await button.callback(i)
        self.assertTrue(i.response.is_done())
        i.followup.send.assert_not_awaited()
        i.edit_original_response.assert_not_awaited()
        return i.last

    async def test_private_round_trip_and_mobile_layout(self):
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

    async def test_inline_help_and_legal_notices(self):
        help_page = await self.press(await self.menu(), "open")
        text = help_page["embed"].description
        self.assertNotIn("https://", text)
        for term in ("Annaway WOS Redeemer", "/player", "登記角色", "申請紀錄", "禮品碼紀錄",
                     "避免重複送出", "/operations", "/gifts", "/members", "/settings", "憑證"):
            self.assertIn(term, text)
        about = await self.press(help_page["view"], "about")
        self.assertIn("Annaway Studio", about["embed"].description)
        for path in ("LICENSE", "ANNAWAY_NOTICE.md"):
            self.assertIn("/annaway-v2-development/" + path, about["embed"].description)

    async def test_recheck_user_server_and_revoked_role_in_both_directions(self):
        menu = await self.menu()
        help_view = (await self.press(menu, "open"))["view"]
        about = (await self.press(help_view, "about"))["view"]
        for view, action in ((menu, "open"), (help_view, "about"), (about, "help"), (about, "back")):
            for change in ({"uid": 9}, {"guild": 202}, {"guild": None}, {"role": "former"}, {"role": None}):
                with self.subTest(action=action, change=change):
                    data = await self.press(view, action, self.click(**change))
                    self.assertTrue(data["ephemeral"])
                    self.assertNotIn("view", data)
                    self.assertNotIn("embed", data)

    async def test_public_source_stays_untouched(self):
        menu = await self.menu()
        for action in ("open", "about", "back"):
            data = await self.press(menu, action, self.click(private=False))
            self.assertTrue(data["ephemeral"])
            menu = data["view"]

    async def test_unloaded_cog_and_acknowledged_click_offer_private_recovery(self):
        menu = await self.menu()
        page = (await self.press(menu, "open"))["view"]
        i = self.click(private=False)
        i.response.done = True
        await page.children[-1].callback(i)
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
        i.edit_original_response.assert_not_awaited()
        del self.cogs["Alliance"]
        for view, action in ((menu, "open"), (page, "back")):
            data = await self.press(view, action)
            self.assertTrue(data["ephemeral"])
            self.assertIn("/settings", data["content"])
            self.assertNotIn("view", data)
