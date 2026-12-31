"""Offline checks for the product name in Discord and exported reports."""
import ast
import importlib.util
import re
import sqlite3
import sys
import unicodedata
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from i18n_manager import I18nManager
from test_phase2_members import Fixture, ROOT, fake_discord, interaction


def load_cog(name):
    discord = fake_discord()
    discord.Member = object
    discord.Color = SimpleNamespace(blue=lambda: 1, green=lambda: 2, orange=lambda: 3, red=lambda: 4)
    discord.File = lambda stream, filename: stream
    discord.ui.button = discord.ui.select = lambda **kwargs: lambda callback: callback
    cog = type("Cog", (), {"listener": staticmethod(lambda: lambda callback: callback)})
    modules = {
        "discord": discord,
        "discord.ext": SimpleNamespace(commands=SimpleNamespace(Cog=cog)),
        "cogs.attendance": SimpleNamespace(SessionSelectView=object),
        "matplotlib": None,
    }
    spec = importlib.util.spec_from_file_location("cogs." + name, ROOT / "cogs" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module


class BrandTests(Fixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tw = I18nManager("zh_TW")
        language = patch("i18n_manager.i18n", self.tw)
        language.start()
        self.addCleanup(language.stop)

    def assert_product_copy(self, text):
        self.assertNotRegex(
            unicodedata.normalize("NFKC", text),
            r"(?i)WOSLand|Reloisback|Whiteout (Survival )?Discord Bot|whiteout-project/bot|"
            r"WOS Discord Bot|WOS Gift ?Code Bot|Custom Fork|\[(BOT_STATUS|SUPPORT_OPS|MENU|SETTINGS)\.")

    async def test_support_and_about_are_private_with_notice_access(self):
        support = load_cog("support_operations")
        menu = interaction()
        menu.user.roles = [SimpleNamespace(name="Annaway_Manager")]
        await support.SupportOperations(None).show_support_menu(
            menu, owner_id=menu.user.id, guild_id=menu.guild_id)
        self.assertTrue(menu.last["ephemeral"])
        self.assertIn("Annaway", menu.last["embed"].title)
        self.assert_product_copy(menu.last["embed"].description)
        for key, value in self.tw.translations["SUPPORT_OPS"].items():
            with self.subTest(key=key):
                self.assert_product_copy(value)

        docs = "https://github.com/105405003/annaway-wos-giftcode-bot/blob/annaway-v2-development/"
        request = menu
        for action in ("about", "help"):
            view = request.last["view"]
            button = next(b for b in view.children if b.custom_id == "annaway_support:" + action)
            request = interaction()
            request.user.roles = menu.user.roles
            await button.callback(request)
            self.assertTrue(request.last["ephemeral"])
            embed = request.last["embed"]
            self.assertIn("Annaway", embed.title)
            self.assert_product_copy(embed.description)
            links = re.findall(r"https?://[^\s)]+", embed.description)
            if action == "about":
                self.assertEqual(links, [docs + "LICENSE", docs + "ANNAWAY_NOTICE.md"])
            else:
                self.assertEqual(links, [])
                for label in ("/player", "登記角色", "申請紀錄", "禮品碼紀錄", "/settings", "憑證"):
                    self.assertIn(label, embed.description)

    def test_localized_settings_titles(self):
        self.assertEqual(self.tw.get("settings_menu", "SETTINGS"), "設定選單")
        self.assertEqual(self.tw.get("other_features", "SETTINGS"), "Annaway｜其他功能")

    def test_shared_discord_footers(self):
        discord = fake_discord()
        discord.Guild = object
        discord.abc = SimpleNamespace(User=object)
        spec = importlib.util.spec_from_file_location("brand_embeds", ROOT / "utils/embeds.py")
        embeds = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"discord": discord}):
            spec.loader.exec_module(embeds)
        for build, args in (
            (embeds.build_admin_log_embed, ("Log", "Details")),
            (embeds.build_success_embed, ("OK", "Details")),
            (embeds.build_warning_embed, ("Warning", "Details")),
            (embeds.build_error_embed, ("Error", "Details")),
            (embeds.build_info_embed, ("Info", "Details")),
            (embeds.build_member_operation_embed, ("Add", "Example", 1, "ICE")),
            (embeds.build_gift_operation_embed, ("Check", "TEST")),
            (embeds.build_attendance_embed, ("ICE", "2026-12-31", 1, 1, 2)),
        ):
            with self.subTest(template=build.__name__):
                self.assertEqual(build(*args).footer["text"], "Annaway WOS Redeemer")

    def test_no_legacy_product_labels_in_runtime_strings(self):
        # Runtime copy only. Source credits and API configuration aren't product labels.
        paths = [ROOT / name for name in ("main.py", "permission_manager.py", "i18n_manager.py")]
        for folder in ("cogs", "utils", "i18n"):
            paths.extend((ROOT / folder).rglob("*.py"))
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            excluded = set()
            if ast.get_docstring(tree, clean=False) is not None:
                excluded.add(tree.body[0].value)
            if path.name == "bot_operations.py":
                for node in ast.walk(tree):
                    if isinstance(node, ast.Assign) and any(
                        isinstance(t, ast.Name) and t.id == "latest_release_url" for t in node.targets
                    ):
                        excluded.add(node.value)
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in excluded:
                    try:
                        self.assert_product_copy(node.value)
                    except AssertionError:
                        self.fail(f"Check product copy in {path.name}:{node.lineno}")

    async def startup(self, enabled):
        welcome = load_cog("wel")
        self.setup_roster()
        self.addCleanup(self.cleanup_roster)
        with sqlite3.connect("db/settings.sqlite") as db:
            db.execute("CREATE TABLE auto(value INTEGER)")
            db.execute("INSERT INTO auto VALUES (?)", (int(enabled),))
        with sqlite3.connect("db/alliance.sqlite") as db:
            db.execute("CREATE TABLE alliancesettings(alliance_id,channel_id,interval)")
            db.execute("INSERT INTO alliancesettings VALUES(1,42,15)")
            db.execute("INSERT INTO alliancesettings VALUES(2,NULL,0)")
            if not enabled:
                db.execute("DELETE FROM alliance_list")
        with sqlite3.connect("db/giftcode.sqlite") as db:
            db.execute("CREATE TABLE giftcode_channel(alliance_id,channel_id)")
            db.execute("INSERT INTO giftcode_channel VALUES(1,43)")

        admin = SimpleNamespace(send=AsyncMock())
        bot = SimpleNamespace(fetch_user=AsyncMock(return_value=admin), get_cog=lambda name: enabled)
        cog = welcome.GNCommands(bot)
        self.addCleanup(cog.cog_unload)
        await cog.on_ready()
        bot.fetch_user.assert_awaited_once_with(8)
        messages = [call.kwargs["embed"] for call in admin.send.await_args_list]
        self.assertEqual(len(messages), 2)
        self.assertIn("Annaway WOS Redeemer", messages[0].title)
        for embed in messages:
            self.assert_product_copy(str(vars(embed)))
            self.assertLessEqual(len(embed.title), 256)
            self.assertLessEqual(len(embed.description), 4096)
        return messages

    async def test_startup_distinguishes_loading_from_api_verification(self):
        status, alliances = await self.startup(True)
        self.assertIn("尚未驗證官方 API", status.description)
        self.assertIn("1／1", alliances.title)
        self.assertIn("15 分鐘", alliances.description)
        self.assertIn("<#43>", alliances.description)

    async def test_missing_core_and_empty_roster_are_readable(self):
        status, alliances = await self.startup(False)
        self.assertIn("核心未載入", status.description)
        self.assertIn("已關閉", status.description)
        self.assertIn("尚未登記聯盟", alliances.description)

    async def test_html_export_footer(self):
        report = load_cog("attendance_report").AttendanceReport(None)
        info = dict(alliance_name="ICE", session_name="Test", total_players=0, present_count=0, absent_count=0)
        html = (await report.generate_html_export([], info)).getvalue().decode()
        self.assertIn("Generated by Annaway WOS Redeemer", html)
        self.assert_product_copy(html)

    def test_bootstrap_and_documentation_entry_points(self):
        self.assert_product_copy((ROOT / "docker/bootstrap.sh").read_text())
        for page in ("README.md", "README_ANNAWAY.md", "ANNAWAY_REFACTORING.md"):
            intro = (ROOT / page).read_text().split("## 📄 Credits & License", 1)[0]
            self.assertIn("Annaway WOS Redeemer", intro)
            self.assert_product_copy(intro)
