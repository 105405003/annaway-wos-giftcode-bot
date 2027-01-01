"""Security regression for last-grant revocation. No real Discord or game calls."""
import ast
import contextlib
import io
import os
import sys
from datetime import datetime, timezone
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_phase2_members import Fixture, ROOT, View, Modal, Button, fake_discord, interaction, load_hub
from utils.alliance_permissions import explicit_scope, revoke_alliance_grants
from utils.member_management_v2 import RosterError


class ScopeFixture(Fixture):
    def setup_scope(self):
        self.setup_roster()
        # Use the real production grant schema, including its unique constraint.
        with sqlite3.connect("db/settings.sqlite") as db:
            db.executescript("""
                DROP TABLE adminserver;
                CREATE TABLE adminserver (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    admin INTEGER NOT NULL,
                    alliances_id INTEGER NOT NULL,
                    FOREIGN KEY(admin) REFERENCES admin(id),
                    UNIQUE(admin,alliances_id));
                INSERT INTO admin VALUES(7,0),(9,0),(10,0),(11,0);
                INSERT INTO adminserver(admin,alliances_id) VALUES(7,1),(9,1),(9,2),(10,3);
            """)
        with sqlite3.connect("db/alliance.sqlite") as db:
            db.executescript("""
                CREATE TABLE alliancesettings(alliance_id INTEGER PRIMARY KEY,interval INTEGER,channel_id INTEGER);
                INSERT INTO alliancesettings VALUES(1,0,NULL),(2,0,NULL),(3,0,NULL);
            """)
        with sqlite3.connect("db/giftcode.sqlite") as db:
            db.executescript("""
                CREATE TABLE giftcode_channel(alliance_id INTEGER PRIMARY KEY,channel_id INTEGER);
                INSERT INTO giftcode_channel VALUES(1,42),(2,43),(3,44);
            """)

    def connect(self):
        db = sqlite3.connect("db/settings.sqlite", timeout=0.1)
        self.addCleanup(db.close)
        return db

    def scope(self, actor):
        with contextlib.closing(sqlite3.connect("db/settings.sqlite")) as db:
            return explicit_scope(db, actor)


class StoreTests(ScopeFixture, unittest.TestCase):
    def setUp(self):
        self.setup_scope()
        self.addCleanup(self.cleanup_roster)

    def test_last_grant_stays_explicitly_empty_after_reopen_and_regrant(self):
        db = self.connect()
        self.assertIsNone(self.scope(11))
        self.assertEqual(self.scope(7), {1})
        self.assertEqual(revoke_alliance_grants(db, 1, 7), 1)
        self.assertEqual(self.scope(7), set())
        self.assertEqual(revoke_alliance_grants(db, 1, 7), 0)
        self.assertEqual(self.scope(7), set())
        self.assertEqual(db.execute("SELECT alliances_id FROM adminserver WHERE admin=7").fetchall(), [(0,)])
        with db:
            db.execute("INSERT INTO adminserver(admin,alliances_id) VALUES(7,2)")
        self.assertEqual(self.scope(7), {2})
        self.assertEqual(revoke_alliance_grants(db, 2, 7), 1)
        self.assertEqual(self.scope(7), set())
        self.assertIsNone(self.scope(11))

    def test_delete_alliance_revokes_only_affected_grants(self):
        db = self.connect()
        self.assertEqual(revoke_alliance_grants(db, 1), 2)
        self.assertEqual(self.scope(7), set())
        self.assertEqual(self.scope(9), {2})
        self.assertEqual(self.scope(10), {3})
        self.assertIsNone(self.scope(11))
        self.assertEqual(revoke_alliance_grants(db, 2), 1)
        self.assertEqual(self.scope(9), set())
        with self.assertRaises(ValueError):
            revoke_alliance_grants(db, 0)
        self.assertEqual(self.scope(9), set())

    def test_marker_and_revoke_roll_back_together(self):
        db = self.connect()
        with db:
            db.execute("""CREATE TRIGGER fail_revocation BEFORE DELETE ON adminserver
                WHEN OLD.admin=7 BEGIN SELECT RAISE(ABORT,'simulated write failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            revoke_alliance_grants(db, 1, 7)
        self.assertFalse(db.in_transaction)
        self.assertEqual(self.scope(7), {1})
        self.assertEqual(db.execute("SELECT alliances_id FROM adminserver WHERE admin=7").fetchall(), [(1,)])

    def test_revoke_does_not_commit_other_transactions_or_bypass_lock(self):
        db = self.connect()
        db.execute("INSERT INTO adminserver(admin,alliances_id) VALUES(11,2)")
        with self.assertRaises(sqlite3.OperationalError):
            revoke_alliance_grants(db, 1, 7)
        self.assertTrue(db.in_transaction)
        db.rollback()
        other = self.connect()
        db.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(sqlite3.OperationalError):
                revoke_alliance_grants(other, 1, 7)
        finally:
            db.rollback()
        self.assertEqual(self.scope(7), {1})
        self.assertIsNone(self.scope(11))

    def test_marker_cannot_be_a_real_grant_even_with_malformed_legacy_alliance(self):
        db = self.connect()
        revoke_alliance_grants(db, 1, 7)
        with sqlite3.connect("db/alliance.sqlite") as conn:
            conn.execute("INSERT INTO alliance_list VALUES(0,'Invalid legacy row',101)")
        self.assertEqual(self.store.alliances_for(101, self.scope(7)), [])
        with self.assertRaises(RosterError):
            self.store.members(101, 0, self.scope(7))

    def test_production_foreign_key_mode(self):
        db = self.connect()
        db.execute("PRAGMA foreign_keys=ON")
        self.assertEqual(revoke_alliance_grants(db, 1, 7), 1)
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])


def click(uid=8, guild=101, role="Annaway_Admin", aid=None):
    i = interaction(uid=uid, guild=guild, role=role, is_component=False)
    manager = SimpleNamespace(name="Annaway_Manager")
    admin = SimpleNamespace(name="Annaway_Admin")
    i.guild = SimpleNamespace(id=guild, name="Synthetic guild", roles=[manager, admin]) if guild is not None else None
    i.user.name = "Synthetic user"
    i.user.display_name = "Synthetic user"
    i.user.roles = [admin if role == "Annaway_Admin" else manager] if role else []
    i.data = {"values":[str(aid)]} if aid is not None else {}
    return i


def install_offline_discord(test):
    """Only emulate Discord's UI/transport; never stub permissions or SQLite."""
    discord = fake_discord()

    def decorator(**kwargs):
        return lambda fn: fn

    def button(**kwargs):
        def decorate(fn):
            fn._offline_button = kwargs
            return fn
        return decorate

    class DecoratedView(View):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            for cls in reversed(type(self).__mro__):
                for name, fn in vars(cls).items():
                    options = getattr(fn, "_offline_button", None)
                    if options is not None:
                        item = Button(**options)

                        async def callback(interaction, fn=fn, item=item):
                            return await fn(self, interaction, item)

                        item.callback = callback
                        setattr(self, name, item)
                        self.add_item(item)

    class TitledModal(Modal):
        def __init_subclass__(cls, **kwargs):
            super().__init_subclass__()

    class Cog:
        listener = staticmethod(decorator)

    class InteractionResponded(Exception):
        pass

    discord.ui.View = DecoratedView
    discord.ui.Modal = TitledModal
    discord.ui.button = button
    discord.app_commands = SimpleNamespace(command=decorator)
    discord.ext = SimpleNamespace(commands=SimpleNamespace(Cog=Cog))
    discord.Member = discord.User = discord.Guild = discord.TextChannel = discord.Message = object
    discord.InteractionResponded = InteractionResponded
    discord.ButtonStyle.grey = discord.ButtonStyle.secondary
    discord.Color = SimpleNamespace(blue=lambda: 1, green=lambda: 2, red=lambda: 3,
                                    grey=lambda: 4, gold=lambda: 5, purple=lambda: 6, orange=lambda: 7)
    discord.utils.get = lambda items, **attrs: next(
        (item for item in items if all(getattr(item, name) == value for name, value in attrs.items())), None)
    discord.utils.utcnow = lambda: datetime.now(timezone.utc)

    # Restore imports and package attributes on cleanup so other tests retain
    # their own Discord doubles, or the real library when installed.
    modules = ("cogs.alliance", "cogs.permission_management", "cogs.statistics",
               "cogs.changes", "cogs.member_hub", "permission_manager",
               "utils.permissions")
    parents = {name: dict(vars(sys.modules[name])) for name in ("cogs", "utils") if name in sys.modules}
    def restore_parents():
        for name, saved in parents.items():
            namespace = vars(sys.modules[name])
            for key in tuple(namespace):
                if key not in saved:
                    del namespace[key]
            namespace.update(saved)

    test.addCleanup(restore_parents)
    patcher = patch.dict(sys.modules, {"discord": discord, "discord.ext": discord.ext,
                                      "discord.ext.commands": discord.ext.commands})
    patcher.start()
    test.addCleanup(patcher.stop)
    for name in modules:
        sys.modules.pop(name, None)
        parent, _, child = name.rpartition(".")
        if parent in sys.modules:
            vars(sys.modules[parent]).pop(child, None)


class InteractionTests(ScopeFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_scope()
        self.addCleanup(self.cleanup_roster)
        # Use real discord.py when available; the pinned release runner
        # deliberately installs no Discord package. Both paths exercise the
        # same production callbacks with real temporary SQLite databases.
        if os.getenv("WOS_TEST_FAKE_DISCORD") == "1":
            install_offline_discord(self)
        else:
            try:
                import discord
            except ModuleNotFoundError as exc:
                if exc.name != "discord":
                    raise
                install_offline_discord(self)
        from cogs.alliance import Alliance
        from cogs.permission_management import PermissionManagement
        self.alliance = Alliance(None, sqlite3.connect("db/alliance.sqlite"))
        self.perms = PermissionManagement(SimpleNamespace(fetch_user=AsyncMock(return_value=SimpleNamespace(name="Test"))))
        for conn in (self.alliance.conn, self.alliance.conn_users, self.alliance.conn_settings,
                     self.alliance.conn_giftcode, self.perms.conn_settings, self.perms.conn_alliance):
            self.addCleanup(conn.close)

    async def confirm_button(self, aid=1):
        i = click(aid=aid)
        await self.alliance.alliance_delete_callback(i)
        view = i.last["view"]
        self.assertLessEqual(len(view.children), 5)
        return next(b for b in view.children if b.label=="確認")

    async def test_actual_alliance_delete_preserves_empty_scope_and_other_alliances(self):
        b = await self.confirm_button()
        j = click()
        await b.callback(j)
        self.assertIn("✅", j.last["embed"].title)
        self.assertEqual(self.scope(7), set())
        self.assertEqual(self.scope(9), {2})
        self.assertEqual(self.scope(10), {3})
        self.assertIsNone(self.scope(11))
        self.assertEqual([r["alliance_id"] for r in self.store.alliances_for(101)], [2])
        self.assertEqual(self.store.alliances_for(101, self.scope(7)), [])
        self.assertEqual([r["alliance_id"] for r in self.store.alliances_for(202)], [3])
        # Deletion must not touch global redemption history.
        with sqlite3.connect("db/giftcode.sqlite") as db:
            self.assertEqual(db.execute("SELECT status FROM user_giftcodes WHERE fid=100").fetchone(), ("SUCCESS",))

    async def test_old_confirmation_does_not_allow_wrong_user_guild_or_role(self):
        b = await self.confirm_button()
        for j in (click(uid=9), click(guild=202), click(uid=7,role="Annaway_Manager")):
            await b.callback(j)
            self.assertTrue(j.last["ephemeral"])
            self.assertEqual(self.scope(7), {1})
        # A role-only admin has no global DB bypass; revocation while an
        # existing confirmation is open must be honored.
        initial = click(uid=11, aid=1)
        await self.alliance.alliance_delete_callback(initial)
        confirm = next(b for b in initial.last["view"].children if b.label=="確認")
        j = click(uid=11, role="Annaway_Manager")
        await confirm.callback(j)
        self.assertTrue(j.last["ephemeral"])
        self.assertEqual(self.scope(7), {1})
        self.assertEqual([a["alliance_id"] for a in self.store.alliances_for(101)], [2,1])

    async def test_rejected_permission_write_does_not_start_destructive_cleanup(self):
        with self.connect() as db:
            db.execute("""CREATE TRIGGER fail_scope BEFORE DELETE ON adminserver
                BEGIN SELECT RAISE(ABORT,'simulated'); END""")
        b=await self.confirm_button()
        j=click()
        await b.callback(j)
        self.assertIn("未完整完成",j.last["embed"].description)
        self.assertEqual(self.scope(7), {1})
        self.assertEqual(len(self.store.members(101,1)[1]), 2)

    async def test_actual_remove_and_regrant_and_foreign_target(self):
        for aid in (0, 3):
            j=click()
            await self.perms.remove_alliance_from_manager(j, 7, aid)
            self.assertTrue(j.last["ephemeral"])
            self.assertEqual(self.scope(7), {1})
        j=click()
        await self.perms.remove_alliance_from_manager(j, 7, 1)
        self.assertIn("不會自動恢復全部權限", j.last["embed"].description)
        self.assertEqual(self.scope(7), set())
        j=click()
        await self.perms.assign_alliance_to_manager(j, 7, 2)
        self.assertIn("✅", j.last["embed"].title)
        self.assertEqual(self.scope(7), {2})
        j=click()
        await self.perms.assign_alliance_to_manager(j, 7, 3)
        self.assertTrue(j.last["ephemeral"])
        self.assertEqual(self.scope(7), {2})

    async def test_shared_gate_distinguishes_default_admin_and_revoked_manager(self):
        from utils.permissions import check_permission
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(await check_permission(click(uid=11, role="Annaway_Manager")))
            self.assertTrue(await check_permission(click(uid=7, role="Annaway_Manager")))
            self.assertFalse(await check_permission(click(uid=7, guild=202, role="Annaway_Manager")))
            revoke_alliance_grants(self.connect(),1,7)
            self.assertFalse(await check_permission(click(uid=7,role="Annaway_Manager")))
            self.assertFalse(await check_permission(click(uid=7,guild=202,role="Annaway_Manager")))
            self.assertTrue(await check_permission(click(uid=7,role="Annaway_Admin")))
            self.assertTrue(await check_permission(click(uid=8,role="Annaway_Manager"),admin_only=True))

    async def test_stale_member_view_cannot_reselect_or_mutate_after_last_revoke(self):
        hub=load_hub()
        hub.STORE=self.store
        i=interaction(uid=7)
        session=hub.HubSession(i)
        await session.show(i)
        view=i.last["view"]
        revoke_alliance_grants(self.connect(),1,7)
        j=interaction(uid=7)
        await view.action(j,"alliance","2")
        self.assertIn("不在可管理範圍",j.last["content"])
        j=interaction(uid=7)
        await view.action(j,"refresh")
        self.assertIn("沒有你可管理的聯盟",j.last["embed"].description)
        self.assertNotIn("Anna",str(j.last["embed"].fields))

    async def test_legacy_statistics_history_selectors_never_fallback(self):
        from cogs.statistics import Statistics
        from cogs.changes import Changes
        user=SimpleNamespace(roles=[SimpleNamespace(name="Annaway_Manager")])
        bot=SimpleNamespace(get_guild=lambda gid: SimpleNamespace(get_member=lambda uid:user))
        cog=SimpleNamespace(bot=bot)
        for method in (Statistics.get_admin_alliances,Changes.get_admin_alliances):
            self.assertEqual((await method(cog,7,101))[0],[(1,"KOR")])
            self.assertEqual((await method(cog,7,202))[0],[])
        revoke_alliance_grants(self.connect(),1,7)
        for method in (Statistics.get_admin_alliances,Changes.get_admin_alliances):
            self.assertEqual((await method(cog,7,101))[0],[])
            self.assertEqual((await method(cog,11,101))[0],[(2,"ICE"),(1,"KOR")])
            self.assertEqual((await method(cog,8,101))[0],[(2,"ICE"),(1,"KOR")])

    async def test_legacy_gift_selectors_use_restriction_not_server_union(self):
        # Compile only selector methods; importing the actual redemption cog
        # would load unrelated CAPTCHA and network integration modules.
        path=ROOT/"cogs/gift_operations.py"
        tree=ast.parse(path.read_text())
        cls=next(x for x in tree.body if isinstance(x,ast.ClassDef) and x.name=="GiftOperations")
        methods=[x for x in cls.body if getattr(x,"name",None) in
                 {"get_admin_info","get_alliance_names","get_available_alliances"}]
        ns={"discord":SimpleNamespace(Interaction=object),"explicit_scope":explicit_scope}
        exec(compile(ast.Module(body=methods,type_ignores=[]),str(path),"exec"),ns)
        cog=type("GiftSelectors",(),{x.name:ns[x.name] for x in methods})()
        cog.settings_cursor=self.perms.conn_settings.cursor()
        cog.alliance_cursor=self.perms.conn_alliance.cursor()
        j=click(uid=7,role="Annaway_Manager")
        self.assertEqual(await cog.get_available_alliances(j),[(1,"KOR")])
        self.assertEqual(await cog.get_alliance_names(7,guild_id=202),[])
        revoke_alliance_grants(self.connect(),1,7)
        self.assertEqual(await cog.get_available_alliances(j),[])
        self.assertEqual(await cog.get_alliance_names(7,guild_id=101),[])

    async def test_legacy_change_report_is_scoped_to_current_members(self):
        from cogs.statistics import Statistics
        with sqlite3.connect("db/changes.sqlite") as db:
            db.executescript("""
                CREATE TABLE nickname_changes(fid INTEGER,change_date TEXT);
                CREATE TABLE furnace_changes(fid INTEGER,change_date TEXT);
                INSERT INTO nickname_changes VALUES(100,date('now')),(200,date('now'));
                INSERT INTO furnace_changes VALUES(100,date('now')),(200,date('now')),(200,date('now'));
            """)
        user=SimpleNamespace(roles=[SimpleNamespace(name="Annaway_Manager")])
        cog=Statistics(SimpleNamespace(get_guild=lambda gid: SimpleNamespace(get_member=lambda uid:user)))
        for db in (cog.conn_alliance,cog.conn_users,cog.conn_changes):
            self.addCleanup(db.close)
        j=click(uid=7,role="Annaway_Manager")
        await cog.show_changes_statistics(j)
        report=j.last["embed"].description
        self.assertIn("Anna",report)
        self.assertNotIn("Other",report)
        self.assertIn("總變更次數: `2`",report)
        revoke_alliance_grants(self.connect(),1,7)
        j=click(uid=7,role="Annaway_Manager")
        await cog.show_changes_statistics(j)
        self.assertTrue(j.last["ephemeral"])
        self.assertNotIn("embed",j.last)

    async def test_legacy_permission_removal_uses_same_transaction(self):
        from utils.permissions import check_permission
        path=ROOT/"cogs/bot_operations.py"
        tree=ast.parse(path.read_text())
        cls=next(x for x in tree.body if isinstance(x,ast.ClassDef) and x.name=="BotOperations")
        method=next(x for x in cls.body if getattr(x,"name",None)=="confirm_permission_removal")
        ns={"discord":SimpleNamespace(Interaction=object),"check_permission":check_permission,
            "revoke_alliance_grants":revoke_alliance_grants,"sqlite3":sqlite3}
        exec(compile(ast.Module(body=[method],type_ignores=[]),str(path),"exec"),ns)
        cog=SimpleNamespace(settings_db=self.perms.conn_settings,c_alliance=self.perms.conn_alliance.cursor())
        revoke=ns["confirm_permission_removal"]
        self.assertFalse(await revoke(cog,7,3,click()))
        self.assertTrue(await revoke(cog,7,1,click()))
        self.assertEqual(self.scope(7),set())
        self.assertFalse(await revoke(cog,7,0,click()))
        self.assertEqual(self.scope(7),set())

    async def test_history_cached_view_and_arbitrary_fid_are_denied_after_revoke(self):
        from cogs import changes, member_hub
        with patch.object(member_hub,"has_annaway_role",lambda user: True), patch.object(member_hub,"has_admin_role",lambda user: False):
            j=click(uid=7,role="Annaway_Manager")
            self.assertTrue(await changes.history_access(j,fid=100))
            self.assertFalse(await changes.history_access(click(uid=7,role="Annaway_Manager"),fid=200))
            view=changes.RecentChangesView([[(100,1,2,"T")]],{100:"Anna"},{},"KOR",1)
            self.assertTrue(await view.interaction_check(j))
            revoke_alliance_grants(self.connect(),1,7)
            j=click(uid=7,role="Annaway_Manager")
            self.assertFalse(await view.interaction_check(j))
            self.assertTrue(j.last["ephemeral"])


if __name__ == "__main__":
    unittest.main()
